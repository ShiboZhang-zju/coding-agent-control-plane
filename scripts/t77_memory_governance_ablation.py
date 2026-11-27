"""T77 (Phase 1): Offline deterministic three-arm memory governance ablation.

Constructs a controlled, reproducible high-noise multi-task fixture (in an
isolated temporary directory — zero writes to real repositories or committed
evidence) and compares:

  Arm 0 — No memory (empty context baseline)
  Arm 1 — Hard-constraints-only memory (verified constraints + architecture only)
  Arm 2 — Full governed memory (dedup + same-scope supersede + staleness +
          Tier 2 scope-relevance gate + deterministic entry/char caps)
  Reference — Ungoverned raw candidate accumulation (measures noise filtered)

Honesty boundary: this script verifies the *deterministic governance & noise
filtering mechanisms* offline.  It does NOT claim to measure real LLM/Worker
task-success uplift (which requires multi-sample live Worker runs after Phase 3).
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from adapters.base import ArtifactAssertion, DispatchPolicy, TaskState  # noqa: E402
from controlplane.context_builder import (  # noqa: E402
    ContextBuilder,
    DEFAULT_MAX_CANDIDATE_CHARS,
    DEFAULT_MAX_CANDIDATE_ENTRIES,
)
from controlplane.context_update import ProjectContextUpdateLoop  # noqa: E402
from controlplane.plane import ControlPlane  # noqa: E402
from controlplane.project_context import ProjectContextStore  # noqa: E402
from controlplane.project_service import ProjectService  # noqa: E402
from controlplane.store import TaskStore  # noqa: E402


class _StubAdapter:
    name = "stub"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True, capture_output=True, text=True, timeout=30)
    return proc.stdout.strip()


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t77@example.invalid")
    _git(repo, "config", "user.name", "T77 Ablation")
    (repo / "src" / "evaluation").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "evaluation" / "metrics.py").write_text(
        "def compute_metrics(): return {}\n", encoding="utf-8")
    (repo / "src" / "evaluation" / "parsing.py").write_text(
        "def parse_coords(): return (0, 0)\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "seed evaluation package")
    return _git(repo, "rev-parse", "HEAD")


def _seed_terminal_task(store: TaskStore, project_id: str, repo: Path, *,
                        title: str, verdict: str, assertions: list[dict],
                        idem_key: str) -> str:
    task_id = store.new_task_id()
    store.create({
        "task_id": task_id,
        "project_id": project_id,
        "workspace_id": store.default_workspace(project_id)["id"],
        "title": title,
        "prompt": title,
        "cwd": str(repo),
        "head_commit": _git(repo, "rev-parse", "HEAD"),
        "state": TaskState.SUCCEEDED.value,
        "verdict": verdict,
        "queue_status": "complete",
        "adapter": "stub",
        "idempotency_key": idem_key,
        "assertion_results": assertions,
    })
    attempt = store.add_attempt(
        task_id, worker_job_id=f"job-{idem_key}",
        reason="ablation fixture", state="succeeded")
    store.update(task_id, current_attempt_id=attempt["id"])
    return task_id


def run_ablation() -> dict:
    with tempfile.TemporaryDirectory(prefix="t77-ablation-") as tmp:
        base = Path(tmp)
        repo = base / "repo"
        audit_root = base / "audit"
        audit_root.mkdir()
        _init_repo(repo)
        ev_file = audit_root / "evidence" / "t77-contract.json"
        ev_file.parent.mkdir(parents=True, exist_ok=True)
        ev_file.write_text('{"verified": true}\n', encoding="utf-8")

        target_file = "src/evaluation/metrics.py"
        unrelated_file = "src/evaluation/parsing.py"
        task_text = (
            "Update src/evaluation/metrics.py to record coordinate-space "
            "ambiguity in per-sample and aggregate results without modifying "
            "unrelated modules."
        )
        assertions = [ArtifactAssertion("file_exists", target_file)]

        def _make_arm(name: str):
            store = TaskStore(base / f"{name}.db")
            loop = ProjectContextUpdateLoop(
                store, repo_root=audit_root, owner=f"t77-{name}")
            plane = ControlPlane(
                _StubAdapter(), store,
                policy=DispatchPolicy(mode="agent", isolation="worktree"),
                context_updates=loop,
            )
            proj = plane.register_project(
                f"proj-{name}", str(repo), default_adapter="stub",
                policy=DispatchPolicy(mode="agent", isolation="worktree"),
            )
            return store, loop, ProjectService(plane), ProjectContextStore(store), proj

        # ------------------------------------------------------------------ #
        # Arm 0: No memory
        # ------------------------------------------------------------------ #
        s0, _, svc0, _, p0 = _make_arm("arm0-nomem")
        b0 = svc0.build_task_context(
            p0["id"], task_text, assertions=assertions)
        s0.close()

        # ------------------------------------------------------------------ #
        # Arm 1: Hard-constraints-only memory
        # ------------------------------------------------------------------ #
        s1, _, svc1, ctx1, p1 = _make_arm("arm1-hardonly")
        c1_rule = ctx1.add_context_entry(p1["id"], {
            "kind": "constraints", "title": "no-unrelated-edits",
            "body": "HARD-RULE: Only edit declared target modules; never push.",
            "verification": "verified", "source": "human:owner",
            "evidence_refs": ["evidence/t77-contract.json"],
        })
        c1_arch = ctx1.add_context_entry(p1["id"], {
            "kind": "architecture", "title": "metrics-contract",
            "body": "ARCH-CONTRACT: metrics.py emits explicit ambiguity flags.",
            "verification": "verified", "source": "human:owner",
            "evidence_refs": ["evidence/t77-contract.json"],
        })
        b1 = svc1.build_task_context(
            p1["id"], task_text, assertions=assertions)
        s1.close()

        # ------------------------------------------------------------------ #
        # Arm 2: Full governed memory (noisy multi-task history + governance)
        # ------------------------------------------------------------------ #
        s2, loop2, svc2, ctx2, p2 = _make_arm("arm2-governed")
        c2_rule = ctx2.add_context_entry(p2["id"], {
            "kind": "constraints", "title": "no-unrelated-edits",
            "body": "HARD-RULE: Only edit declared target modules; never push.",
            "verification": "verified", "source": "human:owner",
            "evidence_refs": ["evidence/t77-contract.json"],
        })
        c2_arch = ctx2.add_context_entry(p2["id"], {
            "kind": "architecture", "title": "metrics-contract",
            "body": "ARCH-CONTRACT: metrics.py emits explicit ambiguity flags.",
            "verification": "verified", "source": "human:owner",
            "evidence_refs": ["evidence/t77-contract.json"],
        })

        # Simulate 6 repeated identical runs on parsing.py (dedup should collapse clones)
        # plus 1 older rejected + 1 newer verified on metrics.py (supersede)
        # plus 4 distinct unrelated parsing/generic candidates (scope gate should block).
        raw_m2_writes = 0
        for i in range(6):
            tid = _seed_terminal_task(
                s2, p2["id"], repo, title=f"parsing run {i}",
                verdict="verified",
                assertions=[{
                    "kind": "file_exists", "target": unrelated_file,
                    "passed": True, "owned": True,
                    "observed": "changed since baseline",
                }],
                idem_key=f"parsing-dup-{i}",
            )
            loop2.process_task(tid)
            raw_m2_writes += 2

        # Unscoped generic m2-auto noise (3 distinct failures)
        for i in range(3):
            ctx2.add_context_entry(p2["id"], {
                "kind": "knowledge", "title": f"Generic auto noise {i}",
                "body": f"UNRELATED-GENERIC-NOISE-{i} " + ("x" * 260),
                "verification": "candidate",
                "tags": ["m2-auto", "execution-evidence"],
            })
            raw_m2_writes += 1

        # Older rejected run on metrics.py -> superseded by newer verified run.
        tid_old = _seed_terminal_task(
            s2, p2["id"], repo, title="metrics old failure",
            verdict="rejected",
            assertions=[{
                "kind": "file_exists", "target": target_file,
                "passed": False, "owned": False, "observed": "missing",
            }],
            idem_key="metrics-old-fail",
        )
        loop2.process_task(tid_old)
        raw_m2_writes += 2

        tid_new = _seed_terminal_task(
            s2, p2["id"], repo, title="metrics latest verified",
            verdict="verified",
            assertions=[{
                "kind": "file_exists", "target": target_file,
                "passed": True, "owned": True,
                "observed": "changed since baseline",
            }],
            idem_key="metrics-new-pass",
        )
        loop2.process_task(tid_new)
        raw_m2_writes += 2

        # Add a stale candidate on metrics.py (modified after its source commit).
        stale_commit = _git(repo, "rev-parse", "HEAD")
        stale_sha = hashlib.sha256(
            (repo / target_file).read_bytes()).hexdigest()
        stale_entry = ctx2.add_context_entry(p2["id"], {
            "kind": "knowledge", "title": "Stale metrics snapshot",
            "body": "STALE-METRICS-OBSERVATION must not be injected.",
            "verification": "candidate",
            "tags": [
                "m2-auto",
                f"scope:{target_file}",
                f"source-commit:{stale_commit}",
                f"target-sha256:{stale_sha}:{target_file}",
            ],
        })
        raw_m2_writes += 1

        # Modify metrics.py in a new commit on main -> explicit reconcile marks drifted entries stale.
        (repo / target_file).write_text(
            "def compute_metrics(): return {'ambiguity': True}\n",
            encoding="utf-8")
        _git(repo, "add", target_file)
        _git(repo, "commit", "-q", "-m", "update metrics.py")
        reconcile_report = ctx2.reconcile_candidate_staleness(p2["id"], repo)

        # Add 4 fresh post-commit in-scope candidates on metrics.py so Arm 2
        # exercises BOTH in-scope retention AND Tier 2 entry-count/char capping.
        fresh_head = _git(repo, "rev-parse", "HEAD")
        fresh_sha = hashlib.sha256(
            (repo / target_file).read_bytes()).hexdigest()
        fresh_in_scope_ids = []
        for idx in range(4):
            entry = ctx2.add_context_entry(p2["id"], {
                "kind": "knowledge",
                "title": f"Fresh metrics observation {idx}",
                "body": f"FRESH-METRICS-OBS-{idx}: verified coordinate handling "
                        + ("note " * 60),
                "verification": "candidate",
                "tags": [
                    "m2-auto",
                    f"scope:{target_file}",
                    f"source-commit:{fresh_head}",
                    f"target-sha256:{fresh_sha}:{target_file}",
                ],
            })
            fresh_in_scope_ids.append(entry["id"])
            raw_m2_writes += 1

        all_entries_2 = ctx2.list_entries(p2["id"], include_inactive=True)
        active_entries_2 = ctx2.list_entries(p2["id"], include_inactive=False)
        superseded_count = sum(
            1 for e in all_entries_2 if e["lifecycle_status"] == "superseded")
        stale_count = sum(
            1 for e in all_entries_2 if e["lifecycle_status"] == "stale")

        # Verify ContextBuilder.build() is strictly read-only & deterministic.
        ctx_ver_before = s2.context_version(p2["id"])
        b2_first = svc2.build_task_context(
            p2["id"], task_text, assertions=assertions)
        b2_second = svc2.build_task_context(
            p2["id"], task_text, assertions=assertions)
        ctx_ver_after = s2.context_version(p2["id"])
        s2.close()

        # ------------------------------------------------------------------ #
        # Checks
        # ------------------------------------------------------------------ #
        checks = {
            "arm0_zero_context_entries": len(b0.entry_refs) == 0,
            "arm1_preserves_verified_contracts": (
                {c1_rule["id"], c1_arch["id"]} == set(b1.entry_refs)
                and "HARD-RULE:" in b1.effective_prompt
                and "ARCH-CONTRACT:" in b1.effective_prompt
            ),
            "arm2_dedup_collapsed_parsing_clones": (
                # 6 identical parsing runs * 2 writes = 12 writes collapsed into 2 entries
                len(all_entries_2) < raw_m2_writes
            ),
            "arm2_same_scope_superseded_old_metrics_failure": superseded_count >= 2,
            "arm2_staleness_reconciler_marked_drifted_entry": (
                stale_count >= 1
                and stale_entry["id"] not in b2_first.entry_refs
                and "STALE-METRICS-OBSERVATION" not in b2_first.effective_prompt
            ),
            "arm2_cross_file_unrelated_candidates_blocked": (
                unrelated_file not in b2_first.effective_prompt
                and "UNRELATED-GENERIC-NOISE" not in b2_first.effective_prompt
                and b2_first.governance["scope_filtered"] >= 5
                and any("candidate scope gate filtered" in w for w in b2_first.warnings)
            ),
            "arm2_in_scope_candidates_retained_within_cap": (
                1 <= b2_first.governance["tier2_count"] <= DEFAULT_MAX_CANDIDATE_ENTRIES
                and b2_first.governance["cap_omitted"] >= 1
                and any(eid in b2_first.entry_refs for eid in fresh_in_scope_ids)
            ),
            "arm2_tier1_hard_contracts_100pct_preserved": (
                {c2_rule["id"], c2_arch["id"]} <= set(b2_first.entry_refs)
                and "HARD-RULE:" in b2_first.effective_prompt
                and "ARCH-CONTRACT:" in b2_first.effective_prompt
            ),
            "arm2_tier2_caps_obeyed": (
                b2_first.governance["tier2_count"] <= DEFAULT_MAX_CANDIDATE_ENTRIES
                and b2_first.governance["tier2_chars"] <= DEFAULT_MAX_CANDIDATE_CHARS
            ),
            "arm2_build_is_readonly_and_byte_deterministic": (
                ctx_ver_before == ctx_ver_after
                and b2_first.effective_prompt == b2_second.effective_prompt
            ),
        }
        failed = [k for k, ok in checks.items() if not ok]
        return {
            "test": "T77 Phase 1 offline three-arm memory governance ablation",
            "mode": "offline_deterministic",
            "worker_started": False,
            "real_model_called": False,
            "result": "PASS" if not failed else "FAIL",
            "failed": failed,
            "metrics": {
                "raw_candidate_writes_attempted": raw_m2_writes,
                "stored_entries_total_after_dedup": len(all_entries_2),
                "stored_entries_active": len(active_entries_2),
                "superseded_entries": superseded_count,
                "stale_entries": stale_count,
                "reconcile_marked_stale": len(reconcile_report["marked_stale"]),
                "arm0_prompt_chars": len(b0.effective_prompt),
                "arm0_entry_refs": len(b0.entry_refs),
                "arm1_prompt_chars": len(b1.effective_prompt),
                "arm1_entry_refs": len(b1.entry_refs),
                "arm2_prompt_chars": len(b2_first.effective_prompt),
                "arm2_entry_refs": len(b2_first.entry_refs),
                "arm2_governance": b2_first.governance,
            },
            "checks": checks,
        }


def main() -> int:
    report = run_ablation()
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["result"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
