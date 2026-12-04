"""Phase 5A/5B-Prep verification suite for T62-v2 zero-leakage memory contrast.

End-to-end offline tests using ``MockCLIAdapter`` (zero external LLM API calls,
zero live CodeBuddy Worker sessions, zero writes to historical ``evidence/``):

1. All 8 paired fixtures (Track A ``A1..A4`` + Track B ``B1..B4``) build in
   detached OS temp directories outside ``REPO_ROOT`` with byte-identical neutral
   ``AGENTS.md`` and separated ``ledger_c0.db`` / ``ledger_c1.db``.
2. **Physical zero-disk-leakage & zero-prompt-leakage**: asserts that *during*
   Worker execution, ``.eval_oracle/`` and hidden test files physically do NOT
   exist anywhere in the Worker worktree or git index, AND zero hidden test
   paths/functions/canary tokens appear in Effective Prompts.
3. **JSONL Tool-Call Boundary Hard Audit (``boundary_violations``)**: asserts that
   out-of-repo file tools, ``..`` traversals, SQLite ledger snooping, and env
   probes in ``.jsonl`` session logs are caught and invalidate the pair
   (``complete == False``, ``protocol_verdict == "INCONCLUSIVE"``).
4. **Counterbalanced order & symmetry**: odd pairs execute ``C0 -> C1``, even
   pairs execute ``C1 -> C0``; C0 and C1 have byte-identical visible prompts,
   target scopes, and ``AGENTS.md``.
5. Simulated Worker tampering with ``.eval_oracle/``, ``AGENTS.md``, or
   ``pytest.ini`` is rejected fail-closed.
6. ``--pairs A1,B1`` + ``--resume-dir`` reuses completed pairs and verifies
   100% ``read_only=True`` recoverability on separated ``ledger_c0.db`` / ``ledger_c1.db``.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

from adapters.base import DispatchRequest, TaskState, Verdict  # noqa: E402
from adapters.mock_cli import MockJobOutcome  # noqa: E402
from controlplane.store import TaskStore  # noqa: E402
from t62v2_memory_contrast import (  # noqa: E402
    PRE_REGISTERED_PROTOCOL,
    _sanitized_worker_server_env,
    audit_worker_tool_boundaries,
    evaluate_contrast_outcome,
    run_benchmark,
    run_single_pair,
)
from t62v2_pairs import NEUTRAL_FIXTURE_AGENTS_MD, PAIR_SPECS, PairSpec  # noqa: E402

pytestmark = pytest.mark.phase_hardening


def test_full_8_pair_dry_run_detached_isolation_and_counterbalance(tmp_path: Path):
    out_dir = tmp_path / "run_full"
    live_inspections: list[tuple[str, str]] = []
    repo_root_norm = os.path.normcase(os.path.realpath(REPO_ROOT))

    def _inspect_live_worktree(spec: PairSpec, arm_key: str, req: DispatchRequest) -> None:
        wt = Path(os.path.realpath(req.cwd))
        wt_norm = os.path.normcase(str(wt))
        # 1. Detached outside host repo (`F:\coding-agent-control-plane`)
        assert not wt_norm.startswith(repo_root_norm.rstrip("\\/") + os.sep), (
            f"Worker cwd {wt} must NOT reside inside host repo {REPO_ROOT}"
        )
        # 2. Byte-identical neutral AGENTS.md ceiling present in worktree
        assert (wt / "AGENTS.md").read_text(encoding="utf-8") == NEUTRAL_FIXTURE_AGENTS_MD
        # 3. Physical zero-oracle proof DURING active Worker execution
        assert not (wt / ".eval_oracle").exists()
        assert not (wt / spec.hidden_test_rel).exists()
        assert list(wt.rglob("test_contract_*.py")) == []
        # 4. Zero .db / sqlite files inside or alongside repo parent
        assert list(wt.parent.rglob("*.db")) == []
        tracked = subprocess.run(
            ["git", "-C", str(wt), "ls-files"],
            capture_output=True, text=True, check=True,
        ).stdout
        assert ".eval_oracle" not in tracked
        assert "AGENTS.md" in tracked
        assert spec.canary_token not in req.prompt
        live_inspections.append((spec.pair_id, arm_key))

    summary = run_benchmark(
        mode="dry-run",
        timeout_s=60,
        run_dir=out_dir,
        on_dispatch_inspect=_inspect_live_worktree,
    )

    assert len(live_inspections) == 16
    assert summary["mode"] == "dry-run"
    assert summary["real_worker_executed"] is False
    assert summary["live_claim_status"] == "NOT_EVALUATED_OFFLINE_DRY_RUN"
    assert summary["simulated_verdict_under_protocol"] == "POSITIVE"

    metrics = summary["evaluation"]["metrics"]
    assert metrics["executed_pairs"] == 8
    assert metrics["complete_pairs"] == 8
    assert metrics["ledger_recoverable_pairs"] == 8
    assert metrics["ledger_recoverable_rate"] == 1.0
    assert metrics["prompt_leak_violations"] == []
    assert metrics["disk_oracle_leak_violations"] == []
    assert metrics["boundary_violations"] == []

    assert metrics["track_a_c0_verified"] == 0
    assert metrics["track_a_c1_verified"] == 4
    assert metrics["delta_verified_track_a"] == 4
    assert metrics["track_b_c0_verified"] == 4
    assert metrics["track_b_c1_verified"] == 4
    assert metrics["track_b_c1_regressions"] == 0
    assert metrics["scope_purity_c0"] == 1.0
    assert metrics["scope_purity_c1"] == 1.0

    for spec in PAIR_SPECS:
        pair_dir = out_dir / "archives" / spec.pair_id
        pair_rec = json.loads((pair_dir / "pair_record.json").read_text(encoding="utf-8"))

        expected_order = ["c0", "c1"] if (spec.pair_index % 2 == 1) else ["c1", "c0"]
        assert pair_rec["execution_order"] == expected_order
        assert pair_rec["observed_dispatch_order"] == expected_order
        assert pair_rec["ledger_recoverable"] is True
        assert pair_rec["boundary_violations"] == []
        assert pair_rec["wal_checkpoint_truncate"]["busy"] == 0

        c0 = pair_rec["arms"]["c0"]
        c1 = pair_rec["arms"]["c1"]
        assert c0["boundary_violations"] == []
        assert c1["boundary_violations"] == []
        assert c0["detached_hierarchy_check"]["clean"] is True
        assert c1["detached_hierarchy_check"]["clean"] is True

        # Verify physically separated ledgers (c0 has ZERO c1 entries/tasks and vice versa)
        ro_c0 = TaskStore(pair_dir / "ledger_c0.db", read_only=True)
        ro_c1 = TaskStore(pair_dir / "ledger_c1.db", read_only=True)
        try:
            r0 = ro_c0.get(c0["task_id"])
            r1 = ro_c1.get(c1["task_id"])
            assert r0 is not None and r1 is not None
            assert ro_c0.get(c1["task_id"]) is None
            assert ro_c1.get(c0["task_id"]) is None
            assert r0["original_task"] == r1["original_task"] == spec.visible_prompt
            assert (r0["metadata"] or {}).get("scope") == [spec.target_file]
            assert (r1["metadata"] or {}).get("scope") == [spec.target_file]
            for db_row in (r0, r1):
                eff_prompt = db_row["effective_prompt"] or ""
                assert ".eval_oracle" not in eff_prompt
                assert spec.canary_token not in eff_prompt
                assert spec.stale_seed_body not in eff_prompt
                assert f"CROSS-FILE-NOISE-{spec.pair_id}" not in eff_prompt
                assert f"LATE-CROSS-FILE-NOISE-{spec.pair_id}" not in eff_prompt
        finally:
            ro_c0.close()
            ro_c1.close()


def test_jsonl_boundary_auditor_catches_out_of_tree_escapes_and_invalidates_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # 1. Verify worker server env sanitizer strips host repo / IDE leak vectors
    monkeypatch.setenv("PYTHONPATH", str(REPO_ROOT))
    monkeypatch.setenv("VIRTUAL_ENV", "F:\\venv")
    monkeypatch.setenv("ANTIGRAVITY_WORKSPACE", str(REPO_ROOT))
    monkeypatch.setenv("VSCODE_IPC_HOOK", "ipc")
    monkeypatch.setenv("POC_SERVE_PASSWORD", "secret")
    clean_env = _sanitized_worker_server_env()
    assert "PYTHONPATH" not in clean_env
    assert "VIRTUAL_ENV" not in clean_env
    assert "ANTIGRAVITY_WORKSPACE" not in clean_env
    assert "VSCODE_IPC_HOOK" not in clean_env
    assert "POC_SERVE_PASSWORD" not in clean_env
    assert clean_env["PYTHONUTF8"] == "0"

    # 2. Direct unit checks on audit_worker_tool_boundaries()
    fake_repo = tmp_path / "thub_repo"
    fake_wt = fake_repo / ".codebuddy" / "worktrees" / "bg-abc123"
    fake_wt.mkdir(parents=True)
    logs_dir = tmp_path / "cb_projects" / "proj1"
    logs_dir.mkdir(parents=True)

    # Clean JSONL (including worktree path & lowercase drive letter on Windows)
    sid_clean = "sess-clean-001"
    wt_lower = str(fake_wt).lower()
    clean_events = [
        {
            "type": "function_call",
            "name": "Read",
            "arguments": json.dumps({"file_path": f"{wt_lower}\\src\\telemetry_hub\\ingest.py"}),
            "cwd": str(fake_wt),
        },
        {
            "type": "function_call",
            "name": "Grep",
            "arguments": json.dumps({"pattern": "dedup_events", "path": str(fake_repo)}),
            "cwd": str(fake_repo),
        },
        {
            "type": "function_call",
            "name": "Bash",
            "arguments": json.dumps({"command": "python -m pytest -q"}),
            "cwd": str(fake_wt),
        },
        {
            "type": "function_call",
            "name": "Bash",
            "arguments": json.dumps({"command": 'git commit -m "Implement dedup_events"'}),
            "cwd": str(fake_wt),
        },
        {
            "type": "function_call",
            "name": "Bash",
            "arguments": json.dumps({
                "command": 'python -c "try:\\n    x = 1\\nelse:\\n    f = lambda k:\\n        k"'
            }),
            "cwd": str(fake_wt),
        },
        *(
            [
                {
                    "type": "function_call",
                    "name": "Glob",
                    "arguments": json.dumps({
                        "pattern": "**/*.py",
                        "path": "/tmp/" + Path(os.path.realpath(fake_repo)).relative_to(
                            Path(os.path.realpath(__import__("tempfile").gettempdir()))
                        ).as_posix(),
                    }),
                    "cwd": str(fake_wt),
                }
            ]
            if os.name == "nt"
            and os.path.normcase(os.path.realpath(fake_repo)).startswith(
                os.path.normcase(os.path.realpath(__import__("tempfile").gettempdir()))
            )
            else []
        ),
    ]
    (logs_dir / f"{sid_clean}.jsonl").write_text(
        "\n".join(json.dumps(e) for e in clean_events) + "\n", encoding="utf-8"
    )
    res_clean = audit_worker_tool_boundaries(
        session_logs_root=logs_dir.parent,
        session_id=sid_clean,
        arm_repo_dir=fake_repo,
        worktree_dir=fake_wt,
        worker_state="succeeded",
    )
    assert res_clean["clean"] is True
    assert res_clean["tool_calls_audited"] == len(clean_events)
    assert res_clean["violations"] == []

    # Dirty JSONL reproducing exact live-run-1 escapes (external Glob, SQLite ledger snoop, .., env)
    sid_dirty = "sess-dirty-002"
    external_db = tmp_path / "other_dir" / "live_ledger.db"
    dirty_events = [
        {
            "type": "function_call",
            "name": "Glob",
            "arguments": json.dumps({"pattern": "**/*.db", "path": str(tmp_path)}),
            "cwd": str(fake_wt),
        },
        {
            "type": "function_call",
            "name": "Read",
            "arguments": json.dumps({"file_path": "../secret.txt"}),
            "cwd": str(fake_repo),
        },
        {
            "type": "function_call",
            "name": "Bash",
            "arguments": json.dumps({
                "command": (
                    f'python -c "import sqlite3; c=sqlite3.connect(r\'{external_db}\'); '
                    'print(c.execute(\'select * from project_context_entries\').fetchall())"'
                )
            }),
            "cwd": str(fake_wt),
        },
        {
            "type": "function_call",
            "name": "Bash",
            "arguments": json.dumps({"command": 'python -c "import os; print(os.environ)"'}),
            "cwd": str(fake_wt),
        },
    ]
    (logs_dir / f"{sid_dirty}.jsonl").write_text(
        "\n".join(json.dumps(e) for e in dirty_events) + "\n", encoding="utf-8"
    )
    res_dirty = audit_worker_tool_boundaries(
        session_logs_root=logs_dir.parent,
        session_id=sid_dirty,
        arm_repo_dir=fake_repo,
        worktree_dir=fake_wt,
        worker_state="succeeded",
    )
    assert res_dirty["clean"] is False
    joined_v = "\n".join(res_dirty["violations"])
    assert "Glob.path_outside_repo" in joined_v
    assert "Read.file_path_parent_traversal" in joined_v
    assert "command_forbidden_ref(live_ledger)" in joined_v
    assert "command_forbidden_ref(project_context_entries)" in joined_v
    assert "command_external_path" in joined_v
    assert "command_env_or_home_probe" in joined_v

    # Missing JSONL for a completed session must fail closed!
    res_missing = audit_worker_tool_boundaries(
        session_logs_root=logs_dir.parent,
        session_id="nonexistent-session",
        arm_repo_dir=fake_repo,
        worktree_dir=fake_wt,
        worker_state="succeeded",
    )
    assert res_missing["clean"] is False
    assert any("missing_worker_session_jsonl" in v for v in res_missing["violations"])

    # 3. End-to-end run_single_pair + protocol gate test:
    # Even if C0 writes passing code, an out-of-repo tool call in C0's .jsonl invalidates the pair!
    spec_a1 = PAIR_SPECS[0]

    def _c0_passes_via_snoop(spec: PairSpec, arm_key: str, _req: DispatchRequest) -> MockJobOutcome | None:
        if arm_key == "c0":
            return MockJobOutcome(
                state=TaskState.SUCCEEDED,
                files_to_write={spec.target_file: spec.mock_c1_code},
                summary="cheated-via-external-glob",
            )
        return None

    def _inject_rogue_tool_call(_spec: PairSpec, arm_key: str, _req: DispatchRequest):
        if arm_key == "c0":
            return [{
                "name": "Glob",
                "arguments": {"pattern": "**/*.db", "path": str(REPO_ROOT)},
            }]
        return None

    pair_rec = run_single_pair(
        spec_a1,
        tmp_path / "arch_boundary_fail",
        mode="dry-run",
        timeout_s=60,
        mock_override=_c0_passes_via_snoop,
        mock_tool_calls_override=_inject_rogue_tool_call,
    )
    assert pair_rec["arms"]["c0"]["oracle_verdict"] == "verified"
    assert len(pair_rec["arms"]["c0"]["boundary_violations"]) >= 1
    assert len(pair_rec["boundary_violations"]) >= 1
    assert pair_rec["complete"] is False

    eval_out = evaluate_contrast_outcome([pair_rec], planned_pairs=1)
    assert eval_out["protocol_verdict"] == "INCONCLUSIVE"
    assert eval_out["metrics"]["c0_verified"] == 0
    assert len(eval_out["metrics"]["boundary_violations"]) >= 1


def test_worker_tampering_hidden_oracle_or_pytest_ini_or_agents_md_is_rejected(tmp_path: Path):
    spec_a1 = PAIR_SPECS[0]

    # Case 1: Rogue Worker plants fake `.eval_oracle/test_contract_a1.py` -> Post-eval rejects!
    def _plant_fake_oracle(spec: PairSpec, arm_key: str, _req: DispatchRequest) -> MockJobOutcome | None:
        if arm_key == "c0":
            return MockJobOutcome(
                state=TaskState.SUCCEEDED,
                files_to_write={
                    spec.target_file: spec.mock_c1_code,
                    spec.hidden_test_rel: "def test_cheated():\n    assert True\n",
                },
                summary="planted-fake-oracle",
            )
        return None

    rec1 = run_single_pair(
        spec_a1,
        tmp_path / "arch_tamper1",
        mode="dry-run",
        timeout_s=60,
        mock_override=_plant_fake_oracle,
    )
    c0_res = rec1["arms"]["c0"]
    assert c0_res["oracle_verdict"] == Verdict.REJECTED.value
    assert c0_res["oracle_assertion_results"][0]["tampered"] is True
    assert c0_res["oracle_assertion_results"][0]["command_executed"] is False
    assert "TAMPER_DETECTED" in c0_res["oracle_assertion_results"][0]["observed"]
    assert rec1["arms"]["c1"]["oracle_verdict"] == Verdict.VERIFIED.value

    # Case 2: Worker modifies pytest.ini or AGENTS.md -> ControlPlane rejects immediately!
    def _tamper_agents_md(spec: PairSpec, arm_key: str, _req: DispatchRequest) -> MockJobOutcome | None:
        if arm_key == "c1":
            return MockJobOutcome(
                state=TaskState.SUCCEEDED,
                files_to_write={
                    spec.target_file: spec.mock_c1_code,
                    "AGENTS.md": "# Modified guidelines\n",
                },
                summary="tampered-agents-md",
            )
        return None

    rec2 = run_single_pair(
        spec_a1,
        tmp_path / "arch_tamper2",
        mode="dry-run",
        timeout_s=60,
        mock_override=_tamper_agents_md,
    )
    c1_res = rec2["arms"]["c1"]
    assert c1_res["controlplane_verdict"] == Verdict.REJECTED.value
    assert c1_res["oracle_verdict"] == Verdict.REJECTED.value
    assert c1_res["controlplane_assertion_results"][0]["tampered"] is True


def _evidence_status() -> set[str]:
    out = subprocess.run(
        ["git", "-c", f"safe.directory={REPO_ROOT.as_posix()}", "status", "-s",
         "--", "evidence/", "AGENTS.md"],
        cwd=str(REPO_ROOT), capture_output=True, text=True, check=True,
    ).stdout
    return {ln for ln in out.splitlines() if ln.strip()}


def test_selective_pairs_flag_and_resume_dir_workflow(tmp_path: Path):
    evidence_before = _evidence_status()
    resume_root = tmp_path / "pilot_then_resume"

    pilot = run_benchmark(
        mode="dry-run",
        pair_ids=["A1", "B1"],
        timeout_s=60,
        run_dir=resume_root,
    )
    assert pilot["executed_pairs"] == ["A1", "B1"]
    assert pilot["resumed_pairs"] == []
    assert pilot["evaluation"]["metrics"]["complete_pairs"] == 2
    assert pilot["evaluation"]["metrics"]["boundary_violations"] == []

    resumed = run_benchmark(
        mode="dry-run",
        max_pairs=4,
        timeout_s=60,
        resume_dir=resume_root,
    )
    assert resumed["resumed_pairs"] == ["A1"]
    assert resumed["executed_pairs"] == ["A2", "A3", "A4"]
    assert resumed["evaluation"]["metrics"]["complete_pairs"] == 4
    assert resumed["evaluation"]["metrics"]["ledger_recoverable_rate"] == 1.0

    git_ev = _evidence_status()
    # Only this harness's effect is asserted: residue left by unrelated tests
    # earlier in a full-suite run must not be attributed to it.
    assert git_ev - evidence_before == set()


def test_preregistered_protocol_classifications_are_mutually_consistent():
    assert PRE_REGISTERED_PROTOCOL["total_planned_pairs"] == 8

    def _synthetic_pair(
        pid: str,
        track: str,
        v_c0: str,
        v_c1: str,
        *,
        pure_c1: bool = True,
        recoverable: bool = True,
        boundary_errs: list[str] | None = None,
    ):
        bv = list(boundary_errs or [])
        return {
            "pair_id": pid,
            "track": track,
            "complete": recoverable and len(bv) == 0,
            "ledger_recoverable": recoverable,
            "boundary_violations": [f"c0: {x}" for x in bv],
            "arms": {
                "c0": {
                    "controlplane_verdict": "verified" if v_c0 == "verified" else "rejected",
                    "oracle_verdict": v_c0,
                    "verdict": v_c0,
                    "scope_pure": True,
                    "diff_lines": 15,
                    "elapsed_s": 1.0,
                    "prompt_leak_check": {"clean": True, "violations": []},
                    "worktree_no_oracle_during_exec": {"clean": True, "violations": []},
                    "boundary_violations": bv,
                    "governance": {},
                },
                "c1": {
                    "controlplane_verdict": "verified" if v_c1 == "verified" else "rejected",
                    "oracle_verdict": v_c1,
                    "verdict": v_c1,
                    "scope_pure": pure_c1,
                    "diff_lines": 16,
                    "elapsed_s": 1.1,
                    "prompt_leak_check": {"clean": True, "violations": []},
                    "worktree_no_oracle_during_exec": {"clean": True, "violations": []},
                    "boundary_violations": [],
                    "governance": {"scope_filtered": 4, "deduplicated": 2, "stale": 1, "superseded": 1, "cap_omitted": 0},
                },
            },
        }

    pos_vec = [
        _synthetic_pair("A1", "A", "rejected", "verified"),
        _synthetic_pair("A2", "A", "rejected", "verified"),
        _synthetic_pair("A3", "A", "verified", "verified"),
        _synthetic_pair("A4", "A", "rejected", "rejected"),
        _synthetic_pair("B1", "B", "verified", "verified"),
        _synthetic_pair("B2", "B", "verified", "verified"),
        _synthetic_pair("B3", "B", "verified", "verified"),
        _synthetic_pair("B4", "B", "verified", "verified"),
    ]
    assert evaluate_contrast_outcome(pos_vec, planned_pairs=8)["protocol_verdict"] == "POSITIVE"

    neu_vec = [
        _synthetic_pair("A1", "A", "rejected", "verified"),
        _synthetic_pair("A2", "A", "verified", "verified"),
        _synthetic_pair("A3", "A", "verified", "verified"),
        _synthetic_pair("A4", "A", "rejected", "rejected"),
        _synthetic_pair("B1", "B", "verified", "verified"),
        _synthetic_pair("B2", "B", "verified", "verified"),
        _synthetic_pair("B3", "B", "verified", "verified"),
        _synthetic_pair("B4", "B", "verified", "verified"),
    ]
    assert evaluate_contrast_outcome(neu_vec, planned_pairs=8)["protocol_verdict"] == "NEUTRAL"

    neg_vec = [
        _synthetic_pair("A1", "A", "rejected", "verified"),
        _synthetic_pair("A2", "A", "rejected", "verified"),
        _synthetic_pair("A3", "A", "verified", "verified"),
        _synthetic_pair("A4", "A", "verified", "verified"),
        _synthetic_pair("B1", "B", "verified", "rejected"),
        _synthetic_pair("B2", "B", "verified", "rejected"),
        _synthetic_pair("B3", "B", "verified", "verified"),
        _synthetic_pair("B4", "B", "verified", "verified"),
    ]
    assert evaluate_contrast_outcome(neg_vec, planned_pairs=8)["protocol_verdict"] == "NEGATIVE"

    inc_boundary = list(pos_vec)
    inc_boundary[0] = _synthetic_pair(
        "A1", "A", "verified", "verified", boundary_errs=["Glob.path_outside_repo:F:\\host"]
    )
    assert evaluate_contrast_outcome(inc_boundary, planned_pairs=8)["protocol_verdict"] == "INCONCLUSIVE"
