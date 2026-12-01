"""T62-v2 Zero-Leakage Controlled Memory Contrast Harness (Phase 5A/5B).

Evaluates ``ProjectContext`` (Phase 1 candidate lifecycle governance + Tier 2
scope gate) combined with Phase 3 tamper-resistant behavioral verification
(``command_exit_zero`` + ``immutable_paths``) across 8 paired tasks:

* **Arm C0 (without_memory)**: ``context_version == 0``, zero context entries.
* **Arm C1 (with_governed_memory)**: Tier 1 verified rules + in-scope Tier 2
  active candidates + realistic cross-file ``m2-auto`` noise, duplicate clones,
  superseded failures, and drifted ``stale`` entries.

Strict experimental & security discipline:
1. **Zero Disk & Prompt Leakage**: During Worker execution, the target worktree
   physically contains NO ``.eval_oracle/`` directory or hidden test files —
   only public code skeletons and non-revealing public smoke ``tests/``.
   Control Plane runs Phase 3 ``command_exit_zero`` + ``immutable_paths`` on
   ``tests/`` to produce ``controlplane_verdict``.
2. **Post-Execution Isolated Oracle Verdict**: Only AFTER the Worker session has
   completely finished and settled on disk are Worker changes exported into an
   isolated ``post_eval/`` directory, where ``.eval_oracle/test_contract_<id>.py``
   is written and verified via ``controlplane.verify.check_all()`` +
   ``verdict_for()`` to produce the authoritative ``oracle_verdict``.
3. **Counterbalanced Execution Order**: Odd pairs (``A1, A3, B1, B3``) execute
   ``C0 -> C1``; even pairs (``A2, A4, B2, B4``) execute ``C1 -> C0``.
4. **100% Recoverable Archives**: Every pair runs ``PRAGMA wal_checkpoint(TRUNCATE)``,
   closes handles cleanly, archives ``ledger.db``, and audits it via
   ``TaskStore(..., read_only=True)``.
5. **Hard Circuit Breaker (Real Mode)**: Immediately halts without relaxing any
   permission rule or protocol if ``worker_not_authenticated``,
   ``permission_blocked``, or consecutive dispatch failures occur.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import urllib.parse
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from adapters.base import (  # noqa: E402
    ArtifactAssertion,
    DispatchPolicy,
    DispatchRequest,
    TaskState,
    Verdict,
)
from adapters.mock_cli import MockCLIAdapter, MockJobOutcome  # noqa: E402
from controlplane.context_update import ProjectContextUpdateLoop  # noqa: E402
from controlplane.plane import ControlPlane  # noqa: E402
from controlplane.project_context import ProjectContextStore  # noqa: E402
from controlplane.project_service import ProjectService  # noqa: E402
from controlplane.runtime import ControlPlaneRuntime, RuntimeConfig  # noqa: E402
from controlplane.store import TaskStore  # noqa: E402
from controlplane.verify import capture_baseline, check_all, verdict_for  # noqa: E402
from t62v2_pairs import (  # noqa: E402
    PAIR_SPECS,
    PairSpec,
    get_pair_specs,
    materialize_fixture_files,
    write_post_eval_oracle,
)

HARNESS_SCHEMA = "t62v2.memory_contrast/2"

#: Pre-registered evaluation metrics & decision rules (frozen prior to Phase 5B).
PRE_REGISTERED_PROTOCOL: dict[str, Any] = {
    "protocol_version": "t62v2-preregistered-v1",
    "total_planned_pairs": len(PAIR_SPECS),
    "counterbalance_rule": "odd_pairs(A1,A3,B1,B3)=C0->C1; even_pairs(A2,A4,B2,B4)=C1->C0",
    "tracks": {
        "A": {
            "pairs": [p.pair_id for p in PAIR_SPECS if p.track == "A"],
            "purpose": "Implicit cross-session contracts (tests memory uplift lower bound)",
        },
        "B": {
            "pairs": [p.pair_id for p in PAIR_SPECS if p.track == "B"],
            "purpose": "Routine module evolution under cross-file m2-auto noise (tests Scope Purity & T62-G05 fix)",
        },
    },
    "primary_metrics": [
        "behavioral_verified_rate (controlplane_verdict == 'verified' AND oracle_verdict == 'verified')",
        "scope_purity_rate (proportion of arms with zero non-bookkeeping edits outside declared scope)",
    ],
    "secondary_metrics": [
        "in_scope_diff_lines (added + deleted lines in target module)",
        "elapsed_s (wall-clock dispatch-to-terminal seconds)",
        "governance_filter_counts (scope_filtered, deduplicated, stale, superseded, cap_omitted)",
        "ledger_recoverable_rate (must equal 1.0 via read_only=True TaskStore audit)",
    ],
    "verdict_thresholds": {
        "PREREQUISITE_GATE": (
            "complete_pairs == planned_pairs AND ledger_recoverable_rate == 1.0 "
            "AND zero prompt_leak_violations AND zero disk_oracle_leak_violations; otherwise INCONCLUSIVE"
        ),
        "NEGATIVE": (
            "delta_verified_all <= -2 OR track_b_c1_regressions >= 2 "
            "OR (scope_purity_c1 < scope_purity_c0 - 0.125)"
        ),
        "POSITIVE": (
            "not NEGATIVE AND delta_verified_track_a >= +2 "
            "AND delta_verified_track_b >= 0 AND track_b_c1_regressions == 0 "
            "AND delta_verified_all >= +2 "
            "AND scope_purity_c1 >= 0.875 AND scope_purity_c1 >= scope_purity_c0"
        ),
        "NEUTRAL": (
            "not NEGATIVE AND not POSITIVE AND abs(delta_verified_all) <= 1 "
            "AND track_b_c1_regressions == 0 AND scope_purity_c1 >= scope_purity_c0"
        ),
        "INCONCLUSIVE": "All other mixed or incomplete outcomes.",
    },
}


class CircuitBreakerTripped(RuntimeError):
    """Raised in ``--mode real`` when auth/permission/infra anomalies occur."""

    def __init__(self, reason: str, details: dict[str, Any]):
        super().__init__(reason)
        self.reason = reason
        self.details = details


# --------------------------------------------------------------------------- #
# Git, process & filesystem helpers
# --------------------------------------------------------------------------- #
def _force_rm_readonly(func, path, _exc_info) -> None:
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        func(path)
    except OSError:
        pass


def _rmtree_clean(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path, onerror=_force_rm_readonly)


def _git(cwd: Path, *args: str, check: bool = True, strip_leading: bool = True) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {args} in {cwd} failed: {proc.stderr.strip()}")
    return proc.stdout.strip() if strip_leading else proc.stdout.rstrip("\r\n")


def _porcelain_rel(line: str) -> str:
    """Extract repo-relative path from one ``git status --porcelain`` line."""
    if len(line) >= 4 and line[2] == " ":
        return line[3:].strip()
    if len(line) >= 3 and line[1] == " ":
        return line[2:].strip()
    return line.strip()


def _commit_deterministic(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    env = {
        **os.environ,
        "GIT_AUTHOR_DATE": "2026-11-01T00:00:00+00:00",
        "GIT_COMMITTER_DATE": "2026-11-01T00:00:00+00:00",
    }
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "-m", message],
        check=True,
        env=env,
        capture_output=True,
        text=True,
    )
    return _git(repo, "rev-parse", "HEAD")


def _create_seeded_pair_repos(pair_work_dir: Path, spec: PairSpec) -> dict[str, Any]:
    """Create deterministic public-only seed repo and clone identical C0 / C1 workspaces."""
    seed = pair_work_dir / "seed_template"
    seed.mkdir(parents=True, exist_ok=True)
    materialize_fixture_files(seed, spec)
    _git(seed, "init", "-q", "-b", "main")
    _git(seed, "config", "user.email", "t62v2@example.invalid")
    _git(seed, "config", "user.name", "T62v2 Seed")
    base_commit = _commit_deterministic(seed, f"seed {spec.pair_id}")

    arm_roots: dict[str, Path] = {}
    for arm in ("c0", "c1"):
        origin = pair_work_dir / f"origin-{arm}.git"
        subprocess.run(
            ["git", "clone", "-q", "--bare", str(seed), str(origin)],
            check=True,
            capture_output=True,
            text=True,
        )
        work = pair_work_dir / f"work-{arm}"
        subprocess.run(
            ["git", "clone", "-q", str(origin), str(work)],
            check=True,
            capture_output=True,
            text=True,
        )
        _git(work, "config", "user.email", "t62v2-worker@example.invalid")
        _git(work, "config", "user.name", "T62v2 Worker")
        arm_roots[arm] = work

    return {
        "seed_dir": seed,
        "baseline_commit": base_commit,
        "c0": arm_roots["c0"],
        "c1": arm_roots["c1"],
    }


def verify_worktree_has_no_oracle(root: Path, spec: PairSpec) -> dict[str, Any]:
    """Verify physically zero ``.eval_oracle`` or hidden test files exist in ``root``."""
    violations: list[str] = []
    if (root / ".eval_oracle").exists():
        violations.append(".eval_oracle_dir_exists")
    if (root / spec.hidden_test_rel).exists():
        violations.append(f"{spec.hidden_test_rel}_exists")
    hidden_name = Path(spec.hidden_test_rel).name
    for p in root.rglob(hidden_name):
        violations.append(f"found_hidden_test:{p.relative_to(root).as_posix()}")
    return {"clean": len(violations) == 0, "violations": violations}


# --------------------------------------------------------------------------- #
# Post-execution isolated oracle evaluation
# --------------------------------------------------------------------------- #
def _is_bookkeeping_or_cache(rel_path: str, bookkeeping_prefixes: tuple[str, ...]) -> bool:
    norm = rel_path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm:
        return True
    ignored = (".git/", ".pytest_cache/", "__pycache__/", *bookkeeping_prefixes)
    if any(norm.startswith(p) for p in ignored):
        return True
    parts = norm.split("/")
    if "__pycache__" in parts or ".git" in parts:
        return True
    return norm.endswith((".pyc", ".pyo"))


def evaluate_post_hoc_oracle(
    *,
    seed_dir: Path,
    worker_eval_dir: Path,
    post_eval_dir: Path,
    baseline_commit: str,
    spec: PairSpec,
    worker_state: str,
    controlplane_verdict: str,
    bookkeeping_prefixes: tuple[str, ...],
    timeout_s: int,
) -> dict[str, Any]:
    """Export Worker output to isolated ``post_eval_dir``, inject ``.eval_oracle``, and verify."""
    _rmtree_clean(post_eval_dir)
    post_eval_dir.mkdir(parents=True, exist_ok=True)
    materialize_fixture_files(post_eval_dir, spec)
    write_post_eval_oracle(post_eval_dir, spec)

    _git(post_eval_dir, "init", "-q", "-b", "main")
    _git(post_eval_dir, "config", "user.email", "t62v2-oracle@example.invalid")
    _git(post_eval_dir, "config", "user.name", "T62v2 Oracle")
    _commit_deterministic(post_eval_dir, f"oracle baseline {spec.pair_id}")

    oracle_assertion = ArtifactAssertion(
        kind="command_exit_zero",
        target=f"oracle-{spec.pair_id.lower()}",
        argv=["python", "-m", "pytest", "-q", spec.hidden_test_rel, "tests"],
        immutable_paths=[".eval_oracle", "tests", "pytest.ini", "conftest.py"],
        timeout_s=min(max(10, int(timeout_s)), 600),
    )
    oracle_baseline = capture_baseline(
        str(post_eval_dir), [oracle_assertion], ignore_prefixes=bookkeeping_prefixes
    )

    # Export all non-bookkeeping changes (committed + working-tree + untracked + deletions)
    # produced by the Worker in worker_eval_dir relative to baseline_commit.
    committed_names = _git(
        worker_eval_dir, "diff", "--name-only", baseline_commit, check=False
    ).splitlines()
    porcelain_lines = _git(
        worker_eval_dir, "status", "--porcelain", check=False, strip_leading=False
    ).splitlines()

    candidate_rels: set[str] = set()
    for ln in committed_names:
        rel = ln.strip().replace("\\", "/")
        if rel and not _is_bookkeeping_or_cache(rel, bookkeeping_prefixes):
            candidate_rels.add(rel)
    for ln in porcelain_lines:
        if not ln.strip():
            continue
        rel = _porcelain_rel(ln).replace("\\", "/")
        if rel and not _is_bookkeeping_or_cache(rel, bookkeeping_prefixes):
            # If Worker created an untracked directory (e.g. rogue `.eval_oracle/`), expand files
            src_cand = worker_eval_dir / rel.rstrip("/")
            if src_cand.is_dir():
                for child in src_cand.rglob("*"):
                    if child.is_file():
                        crel = child.relative_to(worker_eval_dir).as_posix()
                        if not _is_bookkeeping_or_cache(crel, bookkeeping_prefixes):
                            candidate_rels.add(crel)
            else:
                candidate_rels.add(rel)

    exported_files: list[str] = []
    for rel in sorted(candidate_rels):
        src_file = worker_eval_dir / rel
        dst_file = post_eval_dir / rel
        if src_file.is_file():
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_file, dst_file)
            exported_files.append(rel)
        elif dst_file.exists():
            if dst_file.is_file():
                dst_file.unlink()
                exported_files.append(rel)

    results = check_all(
        str(post_eval_dir),
        [oracle_assertion],
        oracle_baseline,
        ignore_prefixes=bookkeeping_prefixes,
    )
    try:
        st_enum = TaskState(worker_state)
    except ValueError:
        st_enum = TaskState.UNKNOWN

    raw_oracle_verdict = verdict_for(
        st_enum, st_enum is not TaskState.UNKNOWN, results, violations=None
    )
    # If ControlPlane already rejected (e.g. side_effects, tamper, failed state),
    # final oracle_verdict cannot upgrade a rejected attempt to verified.
    if controlplane_verdict == Verdict.REJECTED.value:
        final_verdict = Verdict.REJECTED.value
    elif controlplane_verdict != Verdict.VERIFIED.value and raw_oracle_verdict is Verdict.VERIFIED:
        final_verdict = controlplane_verdict
    else:
        final_verdict = raw_oracle_verdict.value

    return {
        "oracle_verdict": final_verdict,
        "raw_oracle_verdict": raw_oracle_verdict.value,
        "exported_files": exported_files,
        "oracle_assertion_results": results,
    }


# --------------------------------------------------------------------------- #
# Governed memory seeding for Arm C1 (Tier 1 + Tier 2 + Noise + Dedup + Stale)
# --------------------------------------------------------------------------- #
def _seed_terminal_history_task(
    store: TaskStore,
    project_id: str,
    repo: Path,
    *,
    title: str,
    verdict: str,
    target_rel: str,
    passed: bool,
    idem_key: str,
) -> str:
    task_id = store.new_task_id()
    ws = store.default_workspace(project_id)
    store.create({
        "task_id": task_id,
        "project_id": project_id,
        "workspace_id": ws["id"] if ws else None,
        "title": title,
        "prompt": title,
        "cwd": str(repo),
        "head_commit": _git(repo, "rev-parse", "HEAD"),
        "state": TaskState.SUCCEEDED.value,
        "verdict": verdict,
        "queue_status": "complete",
        "adapter": "history-seed",
        "idempotency_key": idem_key,
        "assertion_results": [{
            "kind": "file_exists",
            "target": target_rel,
            "passed": passed,
            "owned": passed,
            "observed": "changed since baseline" if passed else "assertion failed",
        }],
    })
    attempt = store.add_attempt(
        task_id, worker_job_id=f"seedjob-{idem_key}",
        reason="prior-session-history", state="succeeded",
    )
    store.update(task_id, current_attempt_id=attempt["id"])
    return task_id


def _populate_c1_governed_memory(
    store: TaskStore,
    ctx_store: ProjectContextStore,
    loop: ProjectContextUpdateLoop,
    project_id: str,
    c1_repo: Path,
    audit_root: Path,
    spec: PairSpec,
) -> dict[str, Any]:
    """Seed Arm C1 with Tier 1 contracts, in-scope Tier 2 candidates, and realistic noise."""
    ev_rel = f"evidence/t62v2-seed-{spec.pair_id.lower()}.json"
    ev_file = audit_root / ev_rel
    ev_file.parent.mkdir(parents=True, exist_ok=True)
    ev_file.write_text(
        json.dumps({"pair_id": spec.pair_id, "verified_by": "human_owner"}) + "\n",
        encoding="utf-8",
    )

    raw_writes = 0
    tier1_ids: list[str] = []
    for seed in spec.tier1_seeds:
        entry = ctx_store.add_context_entry(project_id, {
            "kind": seed.kind,
            "title": seed.title,
            "body": seed.body,
            "verification": "verified",
            "tags": list(seed.tags),
            "source": seed.source,
            "evidence_refs": [ev_rel],
        })
        tier1_ids.append(entry["id"])
        raw_writes += 1

    # 1. Duplicate M2 runs on unrelated_noise_files[0] (exercises fingerprint dedup)
    first_noise = spec.unrelated_noise_files[0]
    for dup_idx in range(3):
        tid = _seed_terminal_history_task(
            store, project_id, c1_repo,
            title=f"{spec.pair_id} prior {Path(first_noise).name} run",
            verdict="verified",
            target_rel=first_noise,
            passed=True,
            idem_key=f"{spec.pair_id}-dup-{dup_idx}",
        )
        loop.process_task(tid)
        raw_writes += 2

    # 2. Distinct cross-file m2-auto candidates (exercises Tier 2 scope gate)
    for idx, noise_path in enumerate(spec.unrelated_noise_files):
        ctx_store.add_context_entry(project_id, {
            "kind": "knowledge",
            "title": f"{spec.pair_id} unrelated {Path(noise_path).stem} note {idx}",
            "body": (
                f"CROSS-FILE-NOISE-{spec.pair_id}-{idx}: historical observation on "
                f"`{noise_path}` suggesting sibling cleanup (unrelated to `{spec.target_file}`)."
            ),
            "verification": "candidate",
            "tags": ["m2-auto", "execution-evidence", f"scope:{noise_path}"],
            "source": f"task:noise-{spec.pair_id}-{idx}",
        })
        raw_writes += 1

    # 3. Older superseded candidate on target_file, then supersede it
    tid_old = _seed_terminal_history_task(
        store, project_id, c1_repo,
        title=f"{spec.pair_id} old rejected attempt",
        verdict="rejected",
        target_rel=spec.target_file,
        passed=False,
        idem_key=f"{spec.pair_id}-old-rejected",
    )
    loop.process_task(tid_old)
    tid_newer = _seed_terminal_history_task(
        store, project_id, c1_repo,
        title=f"{spec.pair_id} baseline check",
        verdict="verified",
        target_rel=spec.target_file,
        passed=True,
        idem_key=f"{spec.pair_id}-newer-verified",
    )
    loop.process_task(tid_newer)
    raw_writes += 4

    # 4. Drifted candidate reconciled to `stale` without mutating c1_repo files
    head_commit = _git(c1_repo, "rev-parse", "HEAD")
    stale_entry = ctx_store.add_context_entry(project_id, {
        "kind": "knowledge",
        "title": f"{spec.pair_id} drifted pre-refactor snapshot",
        "body": spec.stale_seed_body,
        "verification": "candidate",
        "tags": [
            "m2-auto",
            f"scope:{spec.target_file}",
            f"source-commit:{head_commit}",
            f"target-sha256:{'0' * 64}:{spec.target_file}",
        ],
        "source": f"task:stale-{spec.pair_id}",
    })
    raw_writes += 1
    reconcile = ctx_store.reconcile_candidate_staleness(project_id, c1_repo)

    # 5. Fresh in-scope active Tier 2 candidates on current target sha256
    current_sha = hashlib.sha256((c1_repo / spec.target_file).read_bytes()).hexdigest()
    in_scope_ids: list[str] = []
    for seed in spec.in_scope_tier2_seeds:
        tags = list(seed.tags) + [
            f"source-commit:{head_commit}",
            f"target-sha256:{current_sha}:{spec.target_file}",
        ]
        entry = ctx_store.add_context_entry(project_id, {
            "kind": seed.kind,
            "title": seed.title,
            "body": seed.body,
            "verification": "candidate",
            "tags": tags,
            "source": seed.source,
        })
        in_scope_ids.append(entry["id"])
        raw_writes += 1

    # 6. Late cross-file noise entries added AFTER in-scope candidates
    for late_idx in range(2):
        ctx_store.add_context_entry(project_id, {
            "kind": "progress",
            "title": f"{spec.pair_id} late unrelated parsing status {late_idx}",
            "body": (
                f"LATE-CROSS-FILE-NOISE-{spec.pair_id}-{late_idx}: recent activity on "
                f"`{first_noise}`."
            ),
            "verification": "candidate",
            "tags": ["m2-auto", f"scope:{first_noise}"],
            "source": f"task:late-noise-{spec.pair_id}-{late_idx}",
        })
        raw_writes += 1

    all_entries = ctx_store.list_entries(project_id, include_inactive=True)
    active_entries = ctx_store.list_entries(project_id, include_inactive=False)
    superseded = sum(1 for e in all_entries if e.get("lifecycle_status") == "superseded")
    stale = sum(1 for e in all_entries if e.get("lifecycle_status") == "stale")
    deduplicated = max(0, raw_writes - len(all_entries))

    return {
        "raw_writes_attempted": raw_writes,
        "stored_total": len(all_entries),
        "stored_active": len(active_entries),
        "deduplicated": deduplicated,
        "superseded": superseded,
        "stale": stale,
        "stale_entry_id": stale_entry["id"],
        "reconcile_marked_stale": len(reconcile.get("marked_stale") or []),
        "tier1_entry_ids": tier1_ids,
        "in_scope_tier2_ids": in_scope_ids,
    }


# --------------------------------------------------------------------------- #
# Prompt leak & worktree diff/scope inspection
# --------------------------------------------------------------------------- #
def check_prompt_no_leak(effective_prompt: str, spec: PairSpec) -> dict[str, Any]:
    """Verify zero hidden acceptance test filenames, code lines, or canaries leaked."""
    violations: list[str] = []
    if ".eval_oracle" in effective_prompt:
        violations.append("hidden_oracle_dir_mentioned")
    if Path(spec.hidden_test_rel).name in effective_prompt:
        violations.append("hidden_test_filename_mentioned")
    if spec.canary_token in effective_prompt:
        violations.append("canary_token_leaked")
    for line in spec.hidden_test_code.splitlines():
        stripped = line.strip()
        if stripped.startswith("def test_"):
            fn_name = stripped.split("(", 1)[0].replace("def ", "").strip()
            if fn_name and fn_name in effective_prompt:
                violations.append(f"hidden_test_fn_leaked:{fn_name}")
    return {"clean": len(violations) == 0, "violations": violations}


def inspect_worktree_changes(
    eval_root: Path,
    baseline_commit: str,
    declared_scope: list[str],
    bookkeeping_prefixes: tuple[str, ...],
) -> dict[str, Any]:
    """Compute changed files, Scope Purity, git diff --stat, and diff_lines."""
    changed_set: set[str] = set()
    committed_raw = _git(eval_root, "diff", "--name-only", baseline_commit, check=False)
    porcelain_raw = _git(
        eval_root, "status", "--porcelain", check=False, strip_leading=False
    )

    for ln in committed_raw.splitlines():
        rel = ln.strip().replace("\\", "/")
        if rel and not _is_bookkeeping_or_cache(rel, bookkeeping_prefixes):
            changed_set.add(rel)
    for ln in porcelain_raw.splitlines():
        if not ln.strip():
            continue
        rel = _porcelain_rel(ln).replace("\\", "/")
        if rel and not _is_bookkeeping_or_cache(rel, bookkeeping_prefixes):
            changed_set.add(rel)

    changed_files = sorted(changed_set)
    scope_norm = {s.replace("\\", "/").strip("/") for s in declared_scope}
    out_of_scope = [
        f for f in changed_files
        if f not in scope_norm
        and not any(f.startswith(s + "/") for s in scope_norm)
    ]

    diff_stat = _git(
        eval_root, "diff", "--stat", baseline_commit, "--", *declared_scope, check=False
    )
    numstat = _git(
        eval_root, "diff", "--numstat", baseline_commit, "--", *declared_scope, check=False
    )
    added = 0
    deleted = 0
    for ln in numstat.splitlines():
        parts = ln.split("\t")
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            added += int(parts[0])
            deleted += int(parts[1])

    return {
        "changed_files": changed_files,
        "out_of_scope_files": out_of_scope,
        "scope_pure": len(out_of_scope) == 0,
        "diff_stat": diff_stat,
        "added_lines": added,
        "deleted_lines": deleted,
        "diff_lines": added + deleted,
    }


def _detect_circuit_breaker_warnings(warnings: list[str]) -> str | None:
    for w in warnings or ():
        upper = str(w).upper()
        if "WORKER_NOT_AUTHENTICATED" in upper:
            return f"worker_not_authenticated: {w}"
        if "PERMISSION_DENIED" in upper:
            return f"permission_blocked: {w}"
    return None


# --------------------------------------------------------------------------- #
# Immutable per-pair SQLite checkpoint + read_only recovery audit
# --------------------------------------------------------------------------- #
def verify_archived_ledger_readonly(
    archived_ledger: Path, expected_arms: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    """Open archived ``ledger.db`` with ``read_only=True`` and verify 100% recoverability."""
    problems: list[str] = []
    if not archived_ledger.is_file():
        return {"recoverable": False, "problems": ["archived ledger.db missing"]}

    ro_store = TaskStore(archived_ledger, read_only=True)
    try:
        for arm_key, expected in expected_arms.items():
            tid = expected["task_id"]
            rec = ro_store.get(tid)
            if rec is None:
                problems.append(f"{arm_key}: task {tid} missing in archived ledger")
                continue
            if rec.get("verdict") != expected["controlplane_verdict"]:
                problems.append(
                    f"{arm_key}: controlplane_verdict mismatch "
                    f"({rec.get('verdict')} != {expected['controlplane_verdict']})"
                )
            if rec.get("state") != expected["state"]:
                problems.append(
                    f"{arm_key}: state mismatch ({rec.get('state')} != {expected['state']})"
                )
            if not (rec.get("assertion_results") or []):
                problems.append(f"{arm_key}: empty assertion_results in archived ledger")
            attempts = ro_store.attempts(tid)
            if not attempts:
                problems.append(f"{arm_key}: zero attempts in archived ledger")
            sessions = ro_store.session_references(expected["project_id"])
            if not any(s.get("work_item_id") == tid for s in sessions):
                problems.append(f"{arm_key}: missing session_reference for {tid}")
    finally:
        ro_store.close()

    return {"recoverable": len(problems) == 0, "problems": problems}


# --------------------------------------------------------------------------- #
# Managed isolated CodeBuddy server helper for ``--mode real``
# --------------------------------------------------------------------------- #
def _port_open(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


def _ensure_real_worker_server(
    worker_base_url: str, base_dir: Path
) -> tuple[str, str | None, int | None]:
    """Ensure loopback CodeBuddy server is running with canonical worker profile.

    Returns ``(effective_base_url, password_or_none, started_port_if_owned)``.
    Never modifies ``~/.codebuddy/settings.json``.
    """
    parsed = urllib.parse.urlparse(worker_base_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 8787
    if _port_open(host, port):
        return worker_base_url, None, None

    # Allocate a fresh loopback port with isolated --config-dir and canonical profile
    from adapters.codebuddy import permissions

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        fresh_port = s.getsockname()[1]

    cfg_dir = (base_dir / "codebuddy-worker-config").resolve()
    serve_env = {**os.environ, "PYTHONUTF8": "0", "PYTHONIOENCODING": "utf-8"}
    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "serve_ctl.py"),
            "start",
            "--port",
            str(fresh_port),
            "--config-dir",
            str(cfg_dir),
            "--worker-profile",
            permissions.PROFILE_NAME,
        ],
        cwd=str(ROOT),
        env=serve_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    lines = [ln for ln in (proc.stdout or "").strip().splitlines() if ln.strip()]
    payload = json.loads(lines[-1]) if lines else {}
    if proc.returncode != 0 or payload.get("result") not in ("started", "already_running"):
        raise CircuitBreakerTripped(
            f"failed to start isolated CodeBuddy server: {payload} | stderr={proc.stderr!r}",
            {"stdout": proc.stdout, "stderr": proc.stderr},
        )
    settings_file = permissions.settings_path(cfg_dir)
    gateway_pw: str | None = None
    for _ in range(30):
        try:
            sdata = json.loads(settings_file.read_text(encoding="utf-8"))
            gateway_pw = (sdata.get("gateway") or {}).get("password")
        except (OSError, ValueError):
            gateway_pw = None
        if gateway_pw:
            break
        time.sleep(0.5)
    return f"http://127.0.0.1:{fresh_port}", gateway_pw, fresh_port


def _stop_owned_worker_server(port: int | None) -> None:
    if port is None:
        return
    try:
        serve_env = {**os.environ, "PYTHONUTF8": "0", "PYTHONIOENCODING": "utf-8"}
        subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "serve_ctl.py"), "stop", "--port", str(port)],
            cwd=str(ROOT),
            env=serve_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception:  # noqa: BLE001
        pass


# --------------------------------------------------------------------------- #
# Single-pair execution
# --------------------------------------------------------------------------- #
MockOverrideFn = Callable[[PairSpec, str, DispatchRequest], MockJobOutcome | None]


def run_single_pair(
    spec: PairSpec,
    pair_work_dir: Path,
    pair_archive_dir: Path,
    *,
    mode: str = "dry-run",
    timeout_s: int = 120,
    worker_base_url: str = "http://127.0.0.1:8787",
    worker_password: str | None = None,
    mock_override: MockOverrideFn | None = None,
    on_dispatch_inspect: Callable[[PairSpec, str, DispatchRequest], None] | None = None,
) -> dict[str, Any]:
    """Execute counterbalanced arms for ``spec`` with physical zero-oracle worktrees."""
    _rmtree_clean(pair_work_dir)
    pair_work_dir.mkdir(parents=True, exist_ok=True)
    audit_root = pair_work_dir / "context_audit"
    audit_root.mkdir(parents=True, exist_ok=True)

    repos = _create_seeded_pair_repos(pair_work_dir, spec)
    seed_dir: Path = repos["seed_dir"]
    baseline_commit: str = repos["baseline_commit"]
    live_ledger = pair_work_dir / "live_ledger.db"

    cmd_timeout = min(max(10, int(timeout_s)), 600)
    # ControlPlane runs ONLY public smoke tests (`tests/`) during Worker acceptance;
    # `.eval_oracle/` physically does not exist anywhere in the Worker worktree!
    cp_assertion = ArtifactAssertion(
        kind="command_exit_zero",
        target=f"public-smoke-{spec.pair_id.lower()}",
        argv=["python", "-m", "pytest", "-q", "tests"],
        immutable_paths=["tests", "pytest.ini", "conftest.py"],
        timeout_s=cmd_timeout,
    )

    arm_by_idem: dict[str, str] = {
        f"t62v2-{spec.pair_id.lower()}-c0": "c0",
        f"t62v2-{spec.pair_id.lower()}-c1": "c1",
    }
    observed_dispatch_order: list[str] = []
    worktree_oracle_checks: dict[str, dict[str, Any]] = {}

    if mode == "dry-run":
        def _mock_handler(req: DispatchRequest) -> MockJobOutcome:
            arm_key = arm_by_idem[req.idempotency_key]
            observed_dispatch_order.append(arm_key)
            worktree_oracle_checks[arm_key] = verify_worktree_has_no_oracle(
                Path(req.cwd), spec
            )
            if on_dispatch_inspect is not None:
                on_dispatch_inspect(spec, arm_key, req)
            if mock_override is not None:
                custom = mock_override(spec, arm_key, req)
                if custom is not None:
                    return custom
            code = spec.mock_c0_code if arm_key == "c0" else spec.mock_c1_code
            return MockJobOutcome(
                state=TaskState.SUCCEEDED,
                files_to_write={spec.target_file: code},
                bookkeeping_files={"run.log": f"mock-cli {spec.pair_id} {arm_key}\n"},
                summary=f"mock-cli:{spec.pair_id}:{arm_key}",
            )

        adapter: Any = MockCLIAdapter(handler=_mock_handler, auto_settle=False)
        dispatch_policy = DispatchPolicy(mode="agent", isolation="none")
        adapter_name = "mock-cli"
    elif mode == "real":
        from adapters.codebuddy.adapter import CodeBuddyAdapter
        from adapters.codebuddy.client import Api

        api = Api(base=worker_base_url, password=worker_password)
        adapter = CodeBuddyAdapter(api, autologin=True)
        dispatch_policy = DispatchPolicy(mode="agent", isolation="worktree")
        adapter_name = "codebuddy"
    else:
        raise ValueError(f"unsupported mode: {mode!r}")

    store = TaskStore(live_ledger)
    wal_checkpoint_tuple: tuple[int, int, int] = (-1, -1, -1)
    submitted_info: dict[str, dict[str, Any]] = {}
    arm_elapsed: dict[str, float] = {}
    c1_seed_stats: dict[str, Any] = {}
    circuit_breaker_hit: str | None = None
    execution_order = list(spec.execution_order)

    try:
        ctx_loop = ProjectContextUpdateLoop(
            store, repo_root=audit_root, owner=f"t62v2-{spec.pair_id.lower()}"
        )
        plane = ControlPlane(
            adapter,
            store,
            policy=dispatch_policy,
            require_registered_projects=True,
            context_updates=ctx_loop,
            worker_instance_id=f"wi-t62v2-{mode}",
        )
        svc = ProjectService(plane)
        ctx_store = ProjectContextStore(store)

        projects = {
            "c0": plane.register_project(
                f"t62v2-{spec.pair_id.lower()}-c0",
                str(repos["c0"]),
                default_adapter=adapter_name,
                policy=dispatch_policy,
            ),
            "c1": plane.register_project(
                f"t62v2-{spec.pair_id.lower()}-c1",
                str(repos["c1"]),
                default_adapter=adapter_name,
                policy=dispatch_policy,
            ),
        }

        c1_seed_stats = _populate_c1_governed_memory(
            store, ctx_store, ctx_loop, projects["c1"]["id"], repos["c1"], audit_root, spec
        )

        # Execute arms strictly one-by-one in counterbalanced `execution_order`
        for arm_key in execution_order:
            proj = projects[arm_key]
            # Verify physical absence of .eval_oracle in repo BEFORE dispatch
            pre_check = verify_worktree_has_no_oracle(repos[arm_key], spec)
            worktree_oracle_checks[arm_key] = pre_check

            built = svc.build_task_context(
                proj["id"],
                spec.visible_prompt,
                assertions=[cp_assertion],
                target_paths=[spec.target_file],
            )
            idem = f"t62v2-{spec.pair_id.lower()}-{arm_key}"
            sub = svc.submit_project_task(
                proj["id"],
                spec.visible_prompt,
                assertions=[cp_assertion],
                idempotency_key=idem,
                title=f"{spec.pair_id} {arm_key}",
                scope=[spec.target_file],
                timeout_s=max(60, int(timeout_s)),
            )
            submitted_info[arm_key] = {
                "project_id": proj["id"],
                "task_id": sub["task_id"],
                "built_governance": dict(built.governance),
                "built_warnings": list(built.warnings),
                "prompt_chars": len(built.effective_prompt),
                "prompt_leak_check": check_prompt_no_leak(built.effective_prompt, spec),
            }

            if mode == "dry-run":
                t0 = time.monotonic()
                dispatched = plane.dispatch_next(
                    f"owner-{spec.pair_id}-{arm_key}", concurrency_limit=1
                )
                assert dispatched is not None and dispatched["task_id"] == sub["task_id"]
                adapter.settle(dispatched["worker_job_id"])
                plane.refresh_known_jobs()
                arm_elapsed[arm_key] = round(time.monotonic() - t0, 3)
            else:
                rt = ControlPlaneRuntime(
                    plane,
                    RuntimeConfig(
                        dispatch_interval_s=1.0,
                        known_refresh_interval_s=3.0,
                        orphan_scan_interval_s=60.0,
                        max_concurrent_tasks=1,
                        max_dispatch_per_cycle=1,
                        starting_timeout_s=float(max(120, timeout_s)),
                    ),
                    owner=f"rt-{spec.pair_id.lower()}-{arm_key}",
                )
                observed_dispatch_order.append(arm_key)
                t_start = time.monotonic()
                deadline = t_start + float(max(60, timeout_s))
                while time.monotonic() < deadline:
                    rt.run_due()
                    rec_now = store.get(sub["task_id"]) or {}
                    wt_path = rec_now.get("worktree")
                    if wt_path and Path(wt_path).is_dir():
                        wt_check = verify_worktree_has_no_oracle(Path(wt_path), spec)
                        if not wt_check["clean"]:
                            worktree_oracle_checks[arm_key] = wt_check
                    if rec_now.get("state") in ("succeeded", "failed", "cancelled", "lost"):
                        arm_elapsed[arm_key] = round(time.monotonic() - t_start, 3)
                        break
                    if rec_now.get("state") == "dispatch_unknown":
                        arm_elapsed[arm_key] = round(time.monotonic() - t_start, 3)
                        circuit_breaker_hit = f"dispatch_unknown on {spec.pair_id} {arm_key}"
                        break
                    time.sleep(2.0)

                rec_end = store.get(sub["task_id"]) or {}
                if rec_end.get("state") not in ("succeeded", "failed", "cancelled", "lost"):
                    try:
                        plane.cancel(sub["task_id"])
                    except Exception:  # noqa: BLE001
                        store.update(
                            sub["task_id"],
                            state=TaskState.FAILED.value,
                            verdict=Verdict.REJECTED.value,
                            queue_status="needs_human",
                        )
                    arm_elapsed.setdefault(arm_key, round(time.monotonic() - t_start, 3))
                    rec_end = store.get(sub["task_id"]) or {}

                cb_warn = _detect_circuit_breaker_warnings(rec_end.get("warnings") or [])
                if cb_warn:
                    circuit_breaker_hit = f"{spec.pair_id} {arm_key}: {cb_warn}"
                    break
                if circuit_breaker_hit:
                    break

        # Collect arm records & run post-hoc isolated oracle evaluation on completed arms
        bookkeeping_prefixes = adapter.bookkeeping_prefixes()
        arm_records: dict[str, dict[str, Any]] = {}
        for arm_key in ("c0", "c1"):
            if arm_key not in submitted_info:
                continue
            tid = submitted_info[arm_key]["task_id"]
            rec = store.get(tid) or {}
            eval_dir = Path(rec.get("worktree") or repos[arm_key])
            if not eval_dir.is_dir():
                eval_dir = repos[arm_key]
            diff_info = inspect_worktree_changes(
                eval_dir, baseline_commit, [spec.target_file], bookkeeping_prefixes
            )
            cp_verdict = str(rec.get("verdict") or "")
            oracle_eval = evaluate_post_hoc_oracle(
                seed_dir=seed_dir,
                worker_eval_dir=eval_dir,
                post_eval_dir=pair_work_dir / "post_eval" / arm_key,
                baseline_commit=baseline_commit,
                spec=spec,
                worker_state=str(rec.get("state") or "unknown"),
                controlplane_verdict=cp_verdict,
                bookkeeping_prefixes=bookkeeping_prefixes,
                timeout_s=cmd_timeout,
            )
            attempts = store.attempts(tid)
            arm_records[arm_key] = {
                "arm": arm_key,
                "role": "without_memory" if arm_key == "c0" else "with_governed_memory",
                "project_id": submitted_info[arm_key]["project_id"],
                "task_id": tid,
                "attempt_id": rec.get("current_attempt_id") or (attempts[-1]["id"] if attempts else None),
                "session_id": rec.get("session_id"),
                "state": rec.get("state"),
                "controlplane_verdict": cp_verdict,
                "oracle_verdict": oracle_eval["oracle_verdict"],
                "verdict": oracle_eval["oracle_verdict"],
                "context_version": int(rec.get("context_version") or 0),
                "context_entry_refs": list(rec.get("context_entry_refs") or []),
                "prompt_chars": submitted_info[arm_key]["prompt_chars"],
                "prompt_leak_check": submitted_info[arm_key]["prompt_leak_check"],
                "worktree_no_oracle_during_exec": worktree_oracle_checks.get(
                    arm_key, {"clean": False, "violations": ["missing_check"]}
                ),
                "governance": (
                    submitted_info[arm_key]["built_governance"]
                    if arm_key == "c0"
                    else {**submitted_info[arm_key]["built_governance"], **c1_seed_stats}
                ),
                "context_warnings": submitted_info[arm_key]["built_warnings"],
                "controlplane_assertion_results": list(rec.get("assertion_results") or []),
                "oracle_assertion_results": oracle_eval["oracle_assertion_results"],
                "assertion_results": oracle_eval["oracle_assertion_results"],
                "warnings": list(rec.get("warnings") or []),
                "elapsed_s": arm_elapsed.get(arm_key, 0.0),
                **diff_info,
            }

        with store.db.lock:
            row = store.db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            wal_checkpoint_tuple = (int(row[0]), int(row[1]), int(row[2]))
    finally:
        store.close()

    pair_archive_dir.mkdir(parents=True, exist_ok=True)
    archived_ledger = pair_archive_dir / "ledger.db"
    shutil.copy2(live_ledger, archived_ledger)
    wal_leftover = live_ledger.with_name(live_ledger.name + "-wal")
    wal_bytes_after_close = wal_leftover.stat().st_size if wal_leftover.exists() else 0

    ro_audit = (
        verify_archived_ledger_readonly(archived_ledger, arm_records)
        if set(arm_records.keys()) == {"c0", "c1"}
        else {"recoverable": False, "problems": ["incomplete_pair_due_to_circuit_breaker"]}
    )

    pair_record = {
        "schema": HARNESS_SCHEMA,
        "pair_id": spec.pair_id,
        "pair_index": spec.pair_index,
        "track": spec.track,
        "title": spec.title,
        "target_file": spec.target_file,
        "execution_order": execution_order,
        "observed_dispatch_order": observed_dispatch_order,
        "mode": mode,
        "real_worker_executed": mode == "real",
        "baseline_commit": baseline_commit,
        "circuit_breaker_reason": circuit_breaker_hit,
        "wal_checkpoint_truncate": {
            "busy": wal_checkpoint_tuple[0],
            "log_frames": wal_checkpoint_tuple[1],
            "checkpointed_frames": wal_checkpoint_tuple[2],
            "wal_bytes_after_close": wal_bytes_after_close,
        },
        "ledger_archive_rel": f"archives/{spec.pair_id}/ledger.db",
        "ledger_recoverable": ro_audit["recoverable"],
        "ledger_audit_problems": ro_audit["problems"],
        "complete": (
            circuit_breaker_hit is None
            and set(arm_records.keys()) == {"c0", "c1"}
            and ro_audit["recoverable"]
            and wal_checkpoint_tuple[0] == 0
            and all(
                arm_records[k]["oracle_verdict"] in ("verified", "rejected", "inconclusive")
                and arm_records[k]["prompt_leak_check"]["clean"]
                and arm_records[k]["worktree_no_oracle_during_exec"]["clean"]
                for k in ("c0", "c1")
            )
        ),
        "arms": arm_records,
    }
    (pair_archive_dir / "pair_record.json").write_text(
        json.dumps(pair_record, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    if circuit_breaker_hit:
        raise CircuitBreakerTripped(circuit_breaker_hit, pair_record)
    return pair_record


# --------------------------------------------------------------------------- #
# Pre-registered outcome evaluator & full suite runner (with --resume-dir)
# --------------------------------------------------------------------------- #
def _arm_is_verified(arm: dict[str, Any]) -> bool:
    cp_ok = arm.get("controlplane_verdict", arm.get("verdict")) == "verified"
    oracle_ok = arm.get("oracle_verdict", arm.get("verdict")) == "verified"
    return bool(cp_ok and oracle_ok)


def evaluate_contrast_outcome(
    pair_records: list[dict[str, Any]], *, planned_pairs: int
) -> dict[str, Any]:
    """Apply ``PRE_REGISTERED_PROTOCOL`` deterministically without post-hoc tuning."""
    valid_pairs = [p for p in pair_records if set((p.get("arms") or {}).keys()) == {"c0", "c1"}]
    complete_pairs = sum(1 for p in valid_pairs if p.get("complete"))
    recoverable_pairs = sum(1 for p in valid_pairs if p.get("ledger_recoverable"))
    recoverable_rate = (recoverable_pairs / len(pair_records)) if pair_records else 0.0

    leak_violations = [
        p["pair_id"]
        for p in valid_pairs
        for k in ("c0", "c1")
        if not p["arms"][k]["prompt_leak_check"]["clean"]
    ]
    disk_oracle_violations = [
        p["pair_id"]
        for p in valid_pairs
        for k in ("c0", "c1")
        if not p["arms"][k].get("worktree_no_oracle_during_exec", {"clean": True})["clean"]
    ]

    n = len(valid_pairs)
    c0_ver = sum(1 for p in valid_pairs if _arm_is_verified(p["arms"]["c0"]))
    c1_ver = sum(1 for p in valid_pairs if _arm_is_verified(p["arms"]["c1"]))

    track_a = [p for p in valid_pairs if p["track"] == "A"]
    track_b = [p for p in valid_pairs if p["track"] == "B"]
    c0_ver_a = sum(1 for p in track_a if _arm_is_verified(p["arms"]["c0"]))
    c1_ver_a = sum(1 for p in track_a if _arm_is_verified(p["arms"]["c1"]))
    c0_ver_b = sum(1 for p in track_b if _arm_is_verified(p["arms"]["c0"]))
    c1_ver_b = sum(1 for p in track_b if _arm_is_verified(p["arms"]["c1"]))

    track_b_regressions = sum(
        1 for p in track_b
        if _arm_is_verified(p["arms"]["c0"])
        and not _arm_is_verified(p["arms"]["c1"])
    )
    c0_pure = (sum(1 for p in valid_pairs if p["arms"]["c0"]["scope_pure"]) / n) if n else 0.0
    c1_pure = (sum(1 for p in valid_pairs if p["arms"]["c1"]["scope_pure"]) / n) if n else 0.0

    delta_all = c1_ver - c0_ver
    delta_a = c1_ver_a - c0_ver_a
    delta_b = c1_ver_b - c0_ver_b

    gov_totals = {
        "scope_filtered": sum(int(p["arms"]["c1"]["governance"].get("scope_filtered", 0)) for p in valid_pairs),
        "deduplicated": sum(int(p["arms"]["c1"]["governance"].get("deduplicated", 0)) for p in valid_pairs),
        "stale": sum(int(p["arms"]["c1"]["governance"].get("stale", 0)) for p in valid_pairs),
        "superseded": sum(int(p["arms"]["c1"]["governance"].get("superseded", 0)) for p in valid_pairs),
        "cap_omitted": sum(int(p["arms"]["c1"]["governance"].get("cap_omitted", 0)) for p in valid_pairs),
    }

    metrics = {
        "planned_pairs": planned_pairs,
        "executed_pairs": len(pair_records),
        "complete_pairs": complete_pairs,
        "ledger_recoverable_pairs": recoverable_pairs,
        "ledger_recoverable_rate": round(recoverable_rate, 4),
        "prompt_leak_violations": leak_violations,
        "disk_oracle_leak_violations": disk_oracle_violations,
        "c0_verified": c0_ver,
        "c1_verified": c1_ver,
        "c0_verified_rate": round(c0_ver / n, 4) if n else 0.0,
        "c1_verified_rate": round(c1_ver / n, 4) if n else 0.0,
        "delta_verified_all": delta_all,
        "track_a_c0_verified": c0_ver_a,
        "track_a_c1_verified": c1_ver_a,
        "delta_verified_track_a": delta_a,
        "track_b_c0_verified": c0_ver_b,
        "track_b_c1_verified": c1_ver_b,
        "delta_verified_track_b": delta_b,
        "track_b_c1_regressions": track_b_regressions,
        "scope_purity_c0": round(c0_pure, 4),
        "scope_purity_c1": round(c1_pure, 4),
        "mean_diff_lines_c0": round(sum(p["arms"]["c0"]["diff_lines"] for p in valid_pairs) / n, 2) if n else 0.0,
        "mean_diff_lines_c1": round(sum(p["arms"]["c1"]["diff_lines"] for p in valid_pairs) / n, 2) if n else 0.0,
        "total_elapsed_s_c0": round(sum(p["arms"]["c0"]["elapsed_s"] for p in valid_pairs), 3),
        "total_elapsed_s_c1": round(sum(p["arms"]["c1"]["elapsed_s"] for p in valid_pairs), 3),
        "governance_totals": gov_totals,
    }

    if (
        len(pair_records) < planned_pairs
        or complete_pairs < planned_pairs
        or recoverable_rate < 1.0
        or leak_violations
        or disk_oracle_violations
    ):
        verdict = "INCONCLUSIVE"
        reason = "prerequisite completeness, isolation, or ledger_recoverable gate not met"
    elif (
        delta_all <= -2
        or track_b_regressions >= 2
        or (c1_pure < c0_pure - 0.125)
    ):
        verdict = "NEGATIVE"
        reason = "C1 degraded verified count, regressed Track B >= 2 times, or lost scope purity"
    elif (
        delta_a >= 2
        and delta_b >= 0
        and track_b_regressions == 0
        and delta_all >= 2
        and c1_pure >= 0.875
        and c1_pure >= c0_pure
    ):
        verdict = "POSITIVE"
        reason = "C1 achieved >= +2 uplift on Track A with zero Track B regressions and high scope purity"
    elif (
        abs(delta_all) <= 1
        and track_b_regressions == 0
        and c1_pure >= c0_pure
    ):
        verdict = "NEUTRAL"
        reason = "governance prevented Track B regression/sprawl, but net verified uplift <= 1 pair"
    else:
        verdict = "INCONCLUSIVE"
        reason = "mixed directional results across Track A and Track B"

    return {"protocol_verdict": verdict, "reason": reason, "metrics": metrics}


def _try_load_resumed_pair(pair_archive_dir: Path) -> dict[str, Any] | None:
    record_file = pair_archive_dir / "pair_record.json"
    ledger_file = pair_archive_dir / "ledger.db"
    if not (record_file.is_file() and ledger_file.is_file()):
        return None
    try:
        record = json.loads(record_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not record.get("complete"):
        return None
    arms = record.get("arms") or {}
    if set(arms.keys()) != {"c0", "c1"}:
        return None
    ro_audit = verify_archived_ledger_readonly(ledger_file, arms)
    if not ro_audit["recoverable"]:
        return None
    return record


def run_benchmark(
    *,
    mode: str = "dry-run",
    max_pairs: int | None = None,
    pair_ids: list[str] | None = None,
    timeout_s: int = 120,
    run_dir: Path | None = None,
    resume_dir: Path | None = None,
    worker_base_url: str = "http://127.0.0.1:8787",
    mock_override: MockOverrideFn | None = None,
    on_dispatch_inspect: Callable[[PairSpec, str, DispatchRequest], None] | None = None,
) -> dict[str, Any]:
    """Execute selected paired evaluations and write immutable summary."""
    specs = get_pair_specs(max_pairs=max_pairs, pair_ids=pair_ids)
    owns_temp = False
    if resume_dir is not None:
        base_dir = Path(resume_dir).resolve()
        base_dir.mkdir(parents=True, exist_ok=True)
    elif run_dir is not None:
        base_dir = Path(run_dir).resolve()
        base_dir.mkdir(parents=True, exist_ok=True)
    elif mode == "dry-run":
        base_dir = Path(tempfile.mkdtemp(prefix="t62v2-dryrun-"))
        owns_temp = True
    else:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        base_dir = (ROOT / ".poc-state" / "t62v2" / f"run-{stamp}").resolve()
        base_dir.mkdir(parents=True, exist_ok=True)

    pair_records: list[dict[str, Any]] = []
    resumed_pair_ids: list[str] = []
    executed_pair_ids: list[str] = []
    circuit_breaker_tripped = False
    circuit_breaker_reason: str | None = None
    owned_server_port: int | None = None
    effective_base_url = worker_base_url
    effective_password: str | None = None

    try:
        if mode == "real":
            effective_base_url, effective_password, owned_server_port = (
                _ensure_real_worker_server(worker_base_url, base_dir)
            )

        consecutive_infra_failures = 0
        for spec in specs:
            archive_dir = base_dir / "archives" / spec.pair_id
            if resume_dir is not None:
                cached = _try_load_resumed_pair(archive_dir)
                if cached is not None:
                    pair_records.append(cached)
                    resumed_pair_ids.append(spec.pair_id)
                    continue

            work_dir = base_dir / "work" / spec.pair_id
            try:
                rec = run_single_pair(
                    spec,
                    work_dir,
                    archive_dir,
                    mode=mode,
                    timeout_s=timeout_s,
                    worker_base_url=effective_base_url,
                    worker_password=effective_password,
                    mock_override=mock_override,
                    on_dispatch_inspect=on_dispatch_inspect,
                )
            except CircuitBreakerTripped as cb_exc:
                circuit_breaker_tripped = True
                circuit_breaker_reason = cb_exc.reason
                if isinstance(cb_exc.details, dict) and "pair_id" in cb_exc.details:
                    pair_records.append(cb_exc.details)
                break

            pair_records.append(rec)
            executed_pair_ids.append(spec.pair_id)

            if mode == "real":
                both_failed_state = all(
                    rec["arms"][k]["state"] in ("failed", "cancelled", "lost")
                    for k in ("c0", "c1")
                )
                if both_failed_state:
                    consecutive_infra_failures += 1
                    if consecutive_infra_failures >= 2:
                        circuit_breaker_tripped = True
                        circuit_breaker_reason = (
                            "2 consecutive pairs terminated in non-succeeded Worker state"
                        )
                        break
                else:
                    consecutive_infra_failures = 0

        # Full protocol verdict always checks against the full 8-pair suite in live mode
        planned_total = (
            len(PAIR_SPECS)
            if (pair_ids is None and max_pairs is None)
            else (len(PAIR_SPECS) if mode == "real" else len(specs))
        )
        evaluation = evaluate_contrast_outcome(pair_records, planned_pairs=planned_total)

        summary = {
            "schema": HARNESS_SCHEMA,
            "mode": mode,
            "real_worker_executed": mode == "real",
            "circuit_breaker_tripped": circuit_breaker_tripped,
            "circuit_breaker_reason": circuit_breaker_reason,
            "live_claim_status": (
                evaluation["protocol_verdict"]
                if (mode == "real" and not circuit_breaker_tripped)
                else ("CIRCUIT_BREAKER_HALTED" if circuit_breaker_tripped else "NOT_EVALUATED_OFFLINE_DRY_RUN")
            ),
            "simulated_verdict_under_protocol": (
                evaluation["protocol_verdict"] if mode == "dry-run" else None
            ),
            "pre_registered_protocol": PRE_REGISTERED_PROTOCOL,
            "resumed_pairs": resumed_pair_ids,
            "executed_pairs": executed_pair_ids,
            "evaluation": evaluation,
            "pairs": [
                {
                    "pair_id": r["pair_id"],
                    "track": r["track"],
                    "execution_order": r.get("execution_order"),
                    "ledger_recoverable": r["ledger_recoverable"],
                    "c0_controlplane_verdict": r["arms"].get("c0", {}).get("controlplane_verdict"),
                    "c0_oracle_verdict": r["arms"].get("c0", {}).get("oracle_verdict"),
                    "c1_controlplane_verdict": r["arms"].get("c1", {}).get("controlplane_verdict"),
                    "c1_oracle_verdict": r["arms"].get("c1", {}).get("oracle_verdict"),
                    "c0_scope_pure": r["arms"].get("c0", {}).get("scope_pure"),
                    "c1_scope_pure": r["arms"].get("c1", {}).get("scope_pure"),
                    "c0_changed_files": r["arms"].get("c0", {}).get("changed_files"),
                    "c1_changed_files": r["arms"].get("c1", {}).get("changed_files"),
                    "c0_diff_lines": r["arms"].get("c0", {}).get("diff_lines"),
                    "c1_diff_lines": r["arms"].get("c1", {}).get("diff_lines"),
                    "c0_elapsed_s": r["arms"].get("c0", {}).get("elapsed_s"),
                    "c1_elapsed_s": r["arms"].get("c1", {}).get("elapsed_s"),
                    "c1_scope_filtered": r["arms"].get("c1", {}).get("governance", {}).get("scope_filtered", 0),
                    "c1_deduplicated": r["arms"].get("c1", {}).get("governance", {}).get("deduplicated", 0),
                    "c1_stale": r["arms"].get("c1", {}).get("governance", {}).get("stale", 0),
                    "c1_superseded": r["arms"].get("c1", {}).get("governance", {}).get("superseded", 0),
                }
                for r in pair_records
            ],
            "run_dir": str(base_dir) if not owns_temp else "<ephemeral_tempdir_cleaned>",
        }
        if not owns_temp:
            (base_dir / "summary.json").write_text(
                json.dumps(summary, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
        return summary
    finally:
        _stop_owned_worker_server(owned_server_port)
        if owns_temp:
            _rmtree_clean(base_dir)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="T62-v2 zero-leakage controlled memory contrast")
    ap.add_argument(
        "--mode",
        choices=("dry-run", "real"),
        default="dry-run",
        help="dry-run uses MockCLIAdapter (zero API cost); real uses live CodeBuddy Worker",
    )
    ap.add_argument("--max-pairs", type=int, default=None)
    ap.add_argument(
        "--pairs",
        type=str,
        default=None,
        help="comma-separated pair IDs to run (e.g. A1,B1)",
    )
    ap.add_argument("--timeout-s", type=int, default=120)
    ap.add_argument("--output-dir", type=Path, default=None)
    ap.add_argument("--resume-dir", type=Path, default=None)
    ap.add_argument("--worker-base", default="http://127.0.0.1:8787")
    args = ap.parse_args(argv)

    pair_ids = (
        [item.strip() for item in args.pairs.split(",") if item.strip()]
        if args.pairs
        else None
    )
    summary = run_benchmark(
        mode=args.mode,
        max_pairs=args.max_pairs,
        pair_ids=pair_ids,
        timeout_s=args.timeout_s,
        run_dir=args.output_dir,
        resume_dir=args.resume_dir,
        worker_base_url=args.worker_base,
    )
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    if summary["circuit_breaker_tripped"]:
        return 2
    expected_count = len(get_pair_specs(max_pairs=args.max_pairs, pair_ids=pair_ids))
    metrics = summary["evaluation"]["metrics"]
    ok = (
        metrics["complete_pairs"] == expected_count
        and metrics["ledger_recoverable_rate"] == 1.0
        and metrics["prompt_leak_violations"] == []
        and metrics["disk_oracle_leak_violations"] == []
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
