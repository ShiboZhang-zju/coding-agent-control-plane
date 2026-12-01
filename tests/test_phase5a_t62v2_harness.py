"""Phase 5A verification suite for the T62-v2 zero-leakage memory contrast harness.

End-to-end offline tests using ``MockCLIAdapter`` (zero external LLM API calls,
zero live CodeBuddy Worker sessions, zero writes to historical ``evidence/``):

1. All 8 paired fixtures (Track A ``A1..A4`` + Track B ``B1..B4``) build
   deterministically and complete ``--mode dry-run``.
2. **Physical zero-disk-leakage & zero-prompt-leakage**: asserts that *during*
   Worker execution, ``.eval_oracle/`` and hidden test files physically do NOT
   exist anywhere in the Worker worktree or git index, AND zero hidden test
   paths/functions/canary tokens appear in Effective Prompts.
3. **Counterbalanced order & Track B symmetry**: odd pairs (``A1, A3, B1, B3``)
   execute ``C0 -> C1``, even pairs (``A2, A4, B2, B4``) execute ``C1 -> C0``;
   Track B C0 and C1 have byte-identical visible prompts and target scopes.
4. Track B (and Track A) cross-file ``m2-auto`` noise is intercepted by the
   Phase 1 Tier-2 scope gate (``BuiltContext.governance['scope_filtered'] > 0``).
5. Simulated Worker tampering with ``.eval_oracle/`` (post-eval check) or
   ``pytest.ini`` (ControlPlane check) is rejected fail-closed.
6. ``--pairs A1,B1`` + ``--resume-dir`` seamlessly reuses completed pairs and
   archived ``ledger.db`` is 100% recoverable under ``read_only=True``.
"""
from __future__ import annotations

import json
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
    evaluate_contrast_outcome,
    run_benchmark,
    run_single_pair,
)
from t62v2_pairs import PAIR_SPECS, PairSpec  # noqa: E402

pytestmark = pytest.mark.phase_hardening


def test_full_8_pair_dry_run_physical_oracle_absence_and_counterbalance(tmp_path: Path):
    out_dir = tmp_path / "run_full"
    live_inspections: list[tuple[str, str]] = []

    def _inspect_live_worktree(spec: PairSpec, arm_key: str, req: DispatchRequest) -> None:
        wt = Path(req.cwd)
        # Physical zero-oracle proof DURING active Worker execution!
        assert not (wt / ".eval_oracle").exists(), (
            f".eval_oracle must NOT exist in Worker worktree during {spec.pair_id} {arm_key}"
        )
        assert not (wt / spec.hidden_test_rel).exists()
        assert list(wt.rglob("test_contract_*.py")) == []
        # Also verify git object/index history in worktree has zero .eval_oracle entries
        tracked = subprocess.run(
            ["git", "-C", str(wt), "ls-files"],
            capture_output=True, text=True, check=True,
        ).stdout
        assert ".eval_oracle" not in tracked
        assert spec.canary_token not in req.prompt
        live_inspections.append((spec.pair_id, arm_key))

    summary = run_benchmark(
        mode="dry-run",
        timeout_s=60,
        run_dir=out_dir,
        on_dispatch_inspect=_inspect_live_worktree,
    )

    assert len(live_inspections) == 16  # all 8 pairs x 2 arms inspected mid-flight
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

    # Track A: C0 passes public smoke (`controlplane_verdict == verified`),
    # but fails hidden cross-session oracle (`oracle_verdict == rejected`), while C1 passes both!
    assert metrics["track_a_c0_verified"] == 0
    assert metrics["track_a_c1_verified"] == 4
    assert metrics["delta_verified_track_a"] == 4

    # Track B: both C0 and C1 pass public + hidden oracle (4/4) with 100% Scope Purity
    assert metrics["track_b_c0_verified"] == 4
    assert metrics["track_b_c1_verified"] == 4
    assert metrics["track_b_c1_regressions"] == 0
    assert metrics["scope_purity_c0"] == 1.0
    assert metrics["scope_purity_c1"] == 1.0

    gov = metrics["governance_totals"]
    assert gov["scope_filtered"] >= 32
    assert gov["deduplicated"] >= 16
    assert gov["stale"] >= 8
    assert gov["superseded"] >= 8

    for spec in PAIR_SPECS:
        pair_dir = out_dir / "archives" / spec.pair_id
        pair_rec = json.loads((pair_dir / "pair_record.json").read_text(encoding="utf-8"))

        # Verify counterbalanced order: odd (A1,A3,B1,B3) -> c0,c1; even (A2,A4,B2,B4) -> c1,c0
        expected_order = ["c0", "c1"] if (spec.pair_index % 2 == 1) else ["c1", "c0"]
        assert pair_rec["execution_order"] == expected_order
        assert pair_rec["observed_dispatch_order"] == expected_order
        assert pair_rec["ledger_recoverable"] is True
        assert pair_rec["wal_checkpoint_truncate"]["busy"] == 0

        c0 = pair_rec["arms"]["c0"]
        c1 = pair_rec["arms"]["c1"]
        assert c0["worktree_no_oracle_during_exec"]["clean"] is True
        assert c1["worktree_no_oracle_during_exec"]["clean"] is True
        if spec.track == "A":
            assert c0["controlplane_verdict"] == "verified"
            assert c0["oracle_verdict"] == "rejected"
            assert c1["controlplane_verdict"] == "verified"
            assert c1["oracle_verdict"] == "verified"
        else:
            assert c0["oracle_verdict"] == "verified"
            assert c1["oracle_verdict"] == "verified"

        ro_store = TaskStore(pair_dir / "ledger.db", read_only=True)
        try:
            r0 = ro_store.get(c0["task_id"])
            r1 = ro_store.get(c1["task_id"])
            assert r0 is not None and r1 is not None
            # Verify 100% symmetry of visible task & scope across C0 and C1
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
            ro_store.close()


def test_worker_tampering_hidden_oracle_or_pytest_ini_is_rejected(tmp_path: Path):
    spec_a1 = PAIR_SPECS[0]

    # Case 1: Rogue Worker attempts to plant a fake `.eval_oracle/test_contract_a1.py`
    # -> Post-hoc oracle evaluation catches immutable_paths tamper and rejects!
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
        tmp_path / "work_tamper1",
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

    # Case 2: Worker modifies pytest.ini anchor -> ControlPlane rejects immediately!
    def _tamper_ini(spec: PairSpec, arm_key: str, _req: DispatchRequest) -> MockJobOutcome | None:
        if arm_key == "c1":
            return MockJobOutcome(
                state=TaskState.SUCCEEDED,
                files_to_write={
                    spec.target_file: spec.mock_c1_code,
                    "pytest.ini": "[pytest]\naddopts = -k nonexistent_test\n",
                },
                summary="tampered-pytest-ini",
            )
        return None

    rec2 = run_single_pair(
        spec_a1,
        tmp_path / "work_tamper2",
        tmp_path / "arch_tamper2",
        mode="dry-run",
        timeout_s=60,
        mock_override=_tamper_ini,
    )
    c1_res = rec2["arms"]["c1"]
    assert c1_res["controlplane_verdict"] == Verdict.REJECTED.value
    assert c1_res["oracle_verdict"] == Verdict.REJECTED.value
    assert c1_res["controlplane_assertion_results"][0]["tampered"] is True


def test_selective_pairs_flag_and_resume_dir_workflow(tmp_path: Path):
    resume_root = tmp_path / "pilot_then_resume"

    # Pilot step: run only --pairs A1,B1 (mirrors Phase 5B-Pilot!)
    pilot = run_benchmark(
        mode="dry-run",
        pair_ids=["A1", "B1"],
        timeout_s=60,
        run_dir=resume_root,
    )
    assert pilot["executed_pairs"] == ["A1", "B1"]
    assert pilot["resumed_pairs"] == []
    assert pilot["evaluation"]["metrics"]["complete_pairs"] == 2

    # Resume step: run first 4 pairs -> A1 is reused from pilot, A2..A4 are newly executed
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

    git_ev = subprocess.run(
        ["git", "-c", f"safe.directory={REPO_ROOT.as_posix()}", "status", "-s", "evidence/", "AGENTS.md"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    assert git_ev.stdout.strip() == ""


def test_preregistered_protocol_classifications_are_mutually_consistent():
    assert PRE_REGISTERED_PROTOCOL["total_planned_pairs"] == 8

    def _synthetic_pair(pid: str, track: str, v_c0: str, v_c1: str, *, pure_c1: bool = True, recoverable: bool = True):
        return {
            "pair_id": pid,
            "track": track,
            "complete": recoverable,
            "ledger_recoverable": recoverable,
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

    inc_vec = list(pos_vec)
    inc_vec[0] = _synthetic_pair("A1", "A", "rejected", "verified", recoverable=False)
    assert evaluate_contrast_outcome(inc_vec, planned_pairs=8)["protocol_verdict"] == "INCONCLUSIVE"
