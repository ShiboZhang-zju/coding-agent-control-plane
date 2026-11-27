"""One-command offline deterministic regression runner (Phase 4B).

Runs the curated offline deterministic suite without requiring live LLM
endpoints or a running CodeBuddy Worker, cleans disposable Windows read-only
``.git`` sandboxes between runs (preserving ``sandbox/repo-a`` and
``sandbox/repo-b``), and guarantees tracked ``evidence/`` files remain
unpolluted after execution.

Examples::

    python scripts/run_offline_regression.py              # pytest hardening + 18 offline scripts
    python scripts/run_offline_regression.py --fast       # pytest hardening suite only
    python scripts/run_offline_regression.py --scripts    # 18 offline scripts only
"""
from __future__ import annotations

import argparse
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

HARDENING_TESTS = [
    "tests/test_phase1_candidate_governance.py",
    "tests/test_phase2_uow_and_runtime.py",
    "tests/test_phase3_behavioral_verifier_and_gate.py",
    "tests/test_phase4a_decoupling_and_adapter_boundary.py",
    "tests/test_phase4b_frontend_heartbeat_and_consolidation.py",
]

OFFLINE_SCRIPTS = [
    "scripts/t17_concurrent_idempotency.py",
    "scripts/t22_runtime_loop.py",
    "scripts/t26_p0_fixes.py",
    "scripts/t27_project_context.py",
    "scripts/t28_project_dispatch.py",
    "scripts/t32_ld_m4a.py",
    "scripts/t33_m3_handoff.py",
    "scripts/t35_m4_fixes.py",
    "scripts/t36_m4_model.py",
    "scripts/t39_m4_goal_reliability.py",
    "scripts/t42_ld_goal_auto_wakeup.py",
    "scripts/t45_goal_budget_semantics.py",
    "scripts/t47_m4c_concurrency.py",
    "scripts/t49_project_failure_isolation.py",
    "scripts/t52_conversation_security.py",
    "scripts/t54_relational_recall.py",
    "scripts/t74_ui4_portfolio.py",
    "scripts/t77_memory_governance_ablation.py",
]

#: Static baseline git repos required by t27/t28 — never delete.
_PRESERVED_SANDBOX_ENTRIES = frozenset({"repo-a", "repo-b"})


def _force_remove_readonly(func, path, _exc_info) -> None:
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        func(path)
    except OSError:
        pass


def _clean_disposable_sandboxes() -> None:
    """Remove disposable test sandboxes (clearing Windows read-only .git bits)."""
    sandbox = ROOT / "sandbox"
    if not sandbox.is_dir():
        return
    for entry in sandbox.iterdir():
        if entry.name in _PRESERVED_SANDBOX_ENTRIES:
            continue
        if entry.is_dir():
            shutil.rmtree(entry, onerror=_force_remove_readonly)


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-c", f"safe.directory={ROOT.as_posix()}", *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _restore_evidence() -> None:
    """Restore tracked evidence/ and remove disposable M2 project-update drops."""
    _git("checkout", "--", "evidence/")
    _git("clean", "-fd", "--", "evidence/project-updates/")


def _run_cmd(cmd: list[str], label: str) -> tuple[bool, float, str]:
    t0 = time.monotonic()
    proc = subprocess.run(
        cmd,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    dt = round(time.monotonic() - t0, 2)
    ok = proc.returncode == 0
    tail = (proc.stdout + "\n" + proc.stderr).strip().splitlines()[-10:]
    summary = "\n".join(tail)
    print(f"[{'PASS' if ok else 'FAIL'}] {label} ({dt}s)", flush=True)
    if not ok:
        print(summary, flush=True)
    return ok, dt, summary


def main() -> int:
    ap = argparse.ArgumentParser(description="offline deterministic regression suite")
    ap.add_argument("--fast", action="store_true",
                    help="run Phase 1-4B pytest hardening tests only")
    ap.add_argument("--scripts", action="store_true",
                    help="run the 18 curated offline deterministic scripts only")
    ap.add_argument("--no-restore-evidence", action="store_true",
                    help="skip restoring tracked evidence/ after running")
    args = ap.parse_args()

    run_pytest = not args.scripts
    run_scripts = not args.fast

    failures: list[str] = []
    t_start = time.monotonic()
    try:
        if run_pytest:
            ok, _, _ = _run_cmd(
                [sys.executable, "-m", "pytest", "-q", *HARDENING_TESTS],
                "pytest Phase 1-4B hardening suite",
            )
            if not ok:
                failures.append("pytest Phase 1-4B hardening suite")

        if run_scripts:
            _clean_disposable_sandboxes()
            for script in OFFLINE_SCRIPTS:
                ok, _, _ = _run_cmd([sys.executable, script], script)
                if not ok:
                    failures.append(script)
    finally:
        if not args.no_restore_evidence:
            _restore_evidence()

    total_s = round(time.monotonic() - t_start, 2)
    ev_status = _git("status", "-s", "evidence/").stdout.strip()
    print(f"\nOffline regression finished in {total_s}s: "
          f"{'ALL PASSED' if not failures else f'{len(failures)} FAILED: {failures}'}")
    if ev_status:
        print(f"WARNING: evidence/ has uncommitted changes:\n{ev_status}")
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
