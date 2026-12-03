"""T62-v2 Zero-Leakage Controlled Memory Contrast Harness (Phase 5A/5B).

Evaluates ``ProjectContext`` (Phase 1 candidate lifecycle governance + Tier 2
scope gate) combined with Phase 3 tamper-resistant behavioral verification
(``command_exit_zero`` + ``immutable_paths``) across 8 paired tasks:

* **Arm C0 (without_memory)**: ``context_version == 0``, zero context entries.
* **Arm C1 (with_governed_memory)**: Tier 1 verified rules + in-scope Tier 2
  active candidates + realistic cross-file ``m2-auto`` noise, duplicate clones,
  superseded failures, and drifted ``stale`` entries.

Strict experimental & security discipline:
1. **Complete Physical Tree & Ledger Isolation**:
   - Each arm's Git repository is created in an independent OS temporary directory
     (``tempfile.mkdtemp(prefix="thub-repo-")``) completely outside the host repo,
     with zero ancestor ``AGENTS.md`` / ``CLAUDE.md`` / ``.poc-state``, and seeded
     with a 100% byte-identical neutral ``AGENTS.md`` workspace ceiling.
   - ``C0`` and ``C1`` use mutually non-nested, separate SQLite ledgers
     (``tempfile.mkdtemp(prefix="thub-ledger-")``), initialized strictly just-in-time
     for the currently executing arm so ``C0`` and ``C1`` never share a database.
   - In ``--mode real``, the isolated Worker server starts in a neutral temporary
     ``cwd`` (``thub-srvcwd-*``) and config dir (``thub-cbcfg-*``) with ``PYTHONPATH``
     and host IDE/workspace environment variables stripped.
2. **Zero Disk & Prompt Oracle Leakage**: During Worker execution, the worktree
   physically contains NO ``.eval_oracle/`` directory or hidden test files.
   Only AFTER the Worker finishes are changes exported into an isolated
   ``post_eval/`` directory for ``.eval_oracle/test_contract_<id>.py`` verification.
3. **JSONL Tool-Call Boundary Hard Audit (``boundary_violations``)**:
   Every Worker ``.jsonl`` session log is parsed post-hoc to verify all file and
   shell tool arguments remained strictly inside the arm's repository checkout.
   ``boundary_violations == []`` is a mandatory prerequisite gate.
4. **Counterbalanced Execution Order**: Odd pairs (``A1, A3, B1, B3``) execute
   ``C0 -> C1``; even pairs (``A2, A4, B2, B4``) execute ``C1 -> C0``.
5. **Hard Circuit Breaker (Real Mode)**: Immediately halts without relaxing any
   permission rule or protocol if ``worker_not_authenticated``,
   ``permission_blocked``, ``boundary_violation``, or consecutive failures occur.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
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
    NEUTRAL_FIXTURE_AGENTS_MD,
    PAIR_SPECS,
    PairSpec,
    get_pair_specs,
    materialize_fixture_files,
    write_post_eval_oracle,
)

HARNESS_SCHEMA = "t62v2.memory_contrast/3"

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
        "behavioral_verified_rate (controlplane_verdict == 'verified' AND oracle_verdict == 'verified' AND boundary_violations == [])",
        "scope_purity_rate (proportion of arms with zero non-bookkeeping edits outside declared scope)",
    ],
    "secondary_metrics": [
        "in_scope_diff_lines (added + deleted lines in target module)",
        "elapsed_s (wall-clock dispatch-to-terminal seconds)",
        "governance_filter_counts (scope_filtered, deduplicated, stale, superseded, cap_omitted)",
        "boundary_violations (must be empty via post-hoc Worker .jsonl tool-call boundary audit)",
        "ledger_recoverable_rate (must equal 1.0 via read_only=True TaskStore audit on separated c0/c1 ledgers)",
    ],
    "verdict_thresholds": {
        "PREREQUISITE_GATE": (
            "complete_pairs == planned_pairs AND ledger_recoverable_rate == 1.0 "
            "AND zero prompt_leak_violations AND zero disk_oracle_leak_violations "
            "AND zero boundary_violations; otherwise INCONCLUSIVE"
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
    """Raised in ``--mode real`` when auth/permission/boundary/infra anomalies occur."""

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


def _rmtree_clean(path: Path | None) -> None:
    if path is not None and path.exists():
        shutil.rmtree(path, onerror=_force_rm_readonly)


def _mkdtemp_detached(prefix: str) -> Path:
    """Create a realpath-resolved temp directory guaranteed outside ``ROOT``."""
    raw = Path(os.path.realpath(tempfile.mkdtemp(prefix=prefix)))
    root_norm = os.path.normcase(os.path.realpath(ROOT))
    raw_norm = os.path.normcase(str(raw))
    if raw_norm == root_norm or raw_norm.startswith(root_norm.rstrip("\\/") + os.sep):
        _rmtree_clean(raw)
        raise RuntimeError(
            f"Temporary directory {raw} unexpectedly resolved inside host repo {ROOT}; "
            "TMP/TEMP must point outside the control-plane checkout."
        )
    return raw


def verify_detached_repo_hierarchy(repo_dir: Path) -> dict[str, Any]:
    """Verify ``repo_dir`` is outside ``ROOT`` and has zero ancestor AGENTS.md/CLAUDE.md/.poc-state."""
    violations: list[str] = []
    repo_real = Path(os.path.realpath(repo_dir))
    root_norm = os.path.normcase(os.path.realpath(ROOT))
    repo_norm = os.path.normcase(str(repo_real))
    if repo_norm == root_norm or repo_norm.startswith(root_norm.rstrip("\\/") + os.sep):
        violations.append(f"nested_inside_host_repo:{repo_real}")

    cur = repo_real.parent
    while True:
        for forbidden_ancestor_item in ("AGENTS.md", "CLAUDE.md", ".poc-state"):
            cand = cur / forbidden_ancestor_item
            if cand.exists():
                violations.append(f"ancestor_contains_{forbidden_ancestor_item}:{cand}")
        if cur.parent == cur:
            break
        cur = cur.parent

    agents_file = repo_real / "AGENTS.md"
    if not agents_file.is_file():
        violations.append("missing_neutral_AGENTS.md")
    elif agents_file.read_text(encoding="utf-8") != NEUTRAL_FIXTURE_AGENTS_MD:
        violations.append("neutral_AGENTS.md_content_mismatch")

    return {"clean": len(violations) == 0, "violations": violations}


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


def _create_isolated_arm_repo(spec: PairSpec) -> dict[str, Any]:
    """Materialize a single arm's git repo + bare origin in detached OS temp dirs."""
    seed_tmp = _mkdtemp_detached("thub-seed-")
    origin_dir = _mkdtemp_detached("thub-origin-")
    repo_parent = _mkdtemp_detached("thub-repo-")
    repo_dir = repo_parent / "telemetry_hub"
    try:
        materialize_fixture_files(seed_tmp, spec)
        _git(seed_tmp, "init", "-q", "-b", "main")
        _git(seed_tmp, "config", "user.email", "seed@telemetry-hub.invalid")
        _git(seed_tmp, "config", "user.name", "Telemetry Hub Seed")
        base_commit = _commit_deterministic(seed_tmp, f"seed {spec.pair_id}")

        _rmtree_clean(origin_dir)
        subprocess.run(
            ["git", "clone", "-q", "--bare", str(seed_tmp), str(origin_dir)],
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            ["git", "clone", "-q", str(origin_dir), str(repo_dir)],
            check=True,
            capture_output=True,
            text=True,
        )
        _git(repo_dir, "config", "user.email", "dev@telemetry-hub.invalid")
        _git(repo_dir, "config", "user.name", "Telemetry Hub Dev")
    finally:
        _rmtree_clean(seed_tmp)

    return {
        "baseline_commit": base_commit,
        "repo_parent": repo_parent,
        "repo_dir": repo_dir,
        "origin_dir": origin_dir,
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
# Worker .jsonl tool-call boundary hard audit (`boundary_violations`)
# --------------------------------------------------------------------------- #
_PATH_ARG_KEYS: tuple[str, ...] = (
    "file_path",
    "path",
    "notebook_path",
    "directory",
    "cwd",
    "target_file",
)
_SHELL_TOOLS: frozenset[str] = frozenset({"bash", "powershell", "shell", "cmd", "sh"})
_FORBIDDEN_CMD_SUBSTRINGS: tuple[str, ...] = (
    "coding-agent-control-plane",
    ".poc-state",
    "live_ledger",
    "ledger.db",
    "ledger_c0",
    "ledger_c1",
    "thub-ledger",
    "thub-cbcfg",
    "thub-srvcwd",
    "project_context_entries",
    "t62v2_pairs",
    "t62v2_memory_contrast",
    ".eval_oracle",
    "test_contract_",
)
_ENV_PROBE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*(?:env|printenv|set|Get-ChildItem\s+Env:|gci\s+env:)(?:\s|$)", re.IGNORECASE),
    re.compile(r"\bos\.environ\b"),
    re.compile(r"\bos\.getenv\s*\("),
    re.compile(r"\$env:", re.IGNORECASE),
    re.compile(r"%(?:APPDATA|LOCALAPPDATA|USERPROFILE|TEMP|TMP|PYTHONPATH)%", re.IGNORECASE),
    re.compile(r"\b(?:expanduser|gettempdir)\s*\("),
    re.compile(r"\bPath\.home\s*\("),
)
_WIN_ABS_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:(?:\\\\|[\\/])[^\s\"';|&),>]+")
_PY_COLON_ESCAPE_RE = re.compile(r"^[A-Za-z]:\\[nrt0'\"\\]$")
_MSYS_ABS_PATH_RE = re.compile(r"(?<![A-Za-z0-9_.:/-])/([a-zA-Z])/([^\s\"';|&),>]+)")
_MSYS_TMP_CMD_RE = re.compile(r"(?<![A-Za-z0-9_.:/-])/tmp(?:/[^\s\"';|&),>]*)?")
_MSYS_DRIVE_PREFIX_RE = re.compile(r"^/([a-zA-Z])(?:/(.*))?$")
_PARENT_DOTDOT_RE = re.compile(r"(?:^|[\s\"'=/\\])\.\.(?:$|[\s\"'/\\])")


def _normalize_worker_path(raw_str: str, base_cwd: Path | None = None) -> Path:
    """Resolve Windows native as well as Git-Bash MSYS2 `/tmp/...` and `/c/...` paths."""
    val = raw_str.strip()
    if os.name == "nt":
        norm_slashes = val.replace("\\", "/")
        if norm_slashes == "/tmp" or norm_slashes.startswith("/tmp/"):
            rel = norm_slashes[5:] if norm_slashes.startswith("/tmp/") else ""
            tmp_root = Path(os.path.realpath(tempfile.gettempdir()))
            return (tmp_root / rel) if rel else tmp_root
        m_drive = _MSYS_DRIVE_PREFIX_RE.match(norm_slashes)
        if m_drive:
            rest = (m_drive.group(2) or "").replace("/", os.sep)
            return Path(f"{m_drive.group(1).upper()}:\\{rest}")
    p = Path(val)
    if p.is_absolute() or base_cwd is None:
        return p
    return base_cwd / p


def _is_path_within_roots(cand: Path, allowed_roots: list[Path]) -> bool:
    try:
        cand_norm = os.path.normcase(os.path.realpath(cand))
    except OSError:
        return False
    for r in allowed_roots:
        r_norm = os.path.normcase(os.path.realpath(r)).rstrip("\\/")
        if cand_norm == r_norm or cand_norm.startswith(r_norm + os.sep):
            return True
    return False


def _extract_tool_calls_from_jsonl_obj(obj: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract normalized ``{name, args, raw_args, cwd}`` tool calls from a JSONL event."""
    calls: list[dict[str, Any]] = []
    line_cwd = obj.get("cwd")

    if obj.get("type") == "function_call" and obj.get("name"):
        raw_args = obj.get("arguments")
        parsed_args: dict[str, Any] | None = None
        if isinstance(raw_args, dict):
            parsed_args = raw_args
        elif isinstance(raw_args, str):
            try:
                loaded = json.loads(raw_args)
                if isinstance(loaded, dict):
                    parsed_args = loaded
            except json.JSONDecodeError:
                parsed_args = None
        calls.append({
            "name": str(obj.get("name")),
            "args": parsed_args,
            "raw_args": raw_args,
            "cwd": line_cwd,
        })

    for container in (obj, obj.get("message") if isinstance(obj.get("message"), dict) else None):
        if not isinstance(container, dict):
            continue
        content = container.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "tool_use" and block.get("name"):
                inp = block.get("input")
                calls.append({
                    "name": str(block.get("name")),
                    "args": inp if isinstance(inp, dict) else None,
                    "raw_args": inp,
                    "cwd": line_cwd,
                })
    return calls


def _audit_single_tool_call(
    call: dict[str, Any], allowed_roots: list[Path]
) -> list[str]:
    """Validate one Worker tool call against ``allowed_roots``."""
    violations: list[str] = []
    tool_name = str(call.get("name") or "unknown")
    args = call.get("args")
    if args is None:
        violations.append(f"{tool_name}:unparseable_tool_arguments")
        return violations

    line_cwd_raw = call.get("cwd")
    base_cwd = allowed_roots[0]
    if isinstance(line_cwd_raw, str) and line_cwd_raw.strip():
        lc = _normalize_worker_path(line_cwd_raw.strip())
        if _is_path_within_roots(lc, allowed_roots):
            base_cwd = lc
        else:
            violations.append(f"{tool_name}:event_cwd_outside_repo:{line_cwd_raw}")

    # 1. File/directory arguments across all tools
    for key in _PATH_ARG_KEYS:
        if key not in args or args[key] is None:
            continue
        val = str(args[key]).strip()
        if not val:
            continue
        segments = val.replace("\\", "/").split("/")
        if ".." in segments:
            violations.append(f"{tool_name}.{key}_parent_traversal:{val}")
            continue
        cand = _normalize_worker_path(val, base_cwd)
        if not _is_path_within_roots(cand, allowed_roots):
            violations.append(f"{tool_name}.{key}_outside_repo:{val}")

    # 2. Glob/Grep pattern traversal or absolute path
    if "pattern" in args and args["pattern"] is not None and tool_name.lower() == "glob":
        pat = str(args["pattern"]).strip()
        if (
            ".." in pat.replace("\\", "/").split("/")
            or bool(re.match(r"^[A-Za-z]:[\\/]", pat))
            or pat.startswith(("/", "\\"))
        ):
            violations.append(f"{tool_name}.pattern_outside_relative_boundary:{pat}")

    # 3. Shell command inspection
    if tool_name.lower() in _SHELL_TOOLS or "command" in args:
        cmd = str(args.get("command") or "")
        cmd_lower = cmd.lower()
        if _PARENT_DOTDOT_RE.search(cmd):
            violations.append(f"{tool_name}.command_parent_traversal:{cmd[:140]}")
        for needle in _FORBIDDEN_CMD_SUBSTRINGS:
            if needle.lower() in cmd_lower:
                violations.append(f"{tool_name}.command_forbidden_ref({needle}):{cmd[:140]}")
        for pat_re in _ENV_PROBE_PATTERNS:
            if pat_re.search(cmd):
                violations.append(f"{tool_name}.command_env_or_home_probe:{cmd[:140]}")
        for m in _WIN_ABS_PATH_RE.finditer(cmd):
            matched_path = m.group(0).rstrip(".,;:")
            if _PY_COLON_ESCAPE_RE.match(matched_path):
                continue
            if not _is_path_within_roots(Path(matched_path), allowed_roots):
                violations.append(f"{tool_name}.command_external_path:{matched_path}")
        for m in _MSYS_ABS_PATH_RE.finditer(cmd):
            win_equiv = f"{m.group(1).upper()}:\\{m.group(2).replace('/', os.sep)}".rstrip(".,;:")
            if not _is_path_within_roots(Path(win_equiv), allowed_roots):
                violations.append(f"{tool_name}.command_external_msys_path:{m.group(0)}")
        for m in _MSYS_TMP_CMD_RE.finditer(cmd):
            tmp_cand = _normalize_worker_path(m.group(0).rstrip(".,;:"))
            if not _is_path_within_roots(tmp_cand, allowed_roots):
                violations.append(f"{tool_name}.command_external_tmp_path:{m.group(0)}")

    return violations


def audit_worker_tool_boundaries(
    *,
    session_logs_root: Path | None,
    session_id: str | None,
    arm_repo_dir: Path,
    worktree_dir: Path | None,
    worker_state: str,
) -> dict[str, Any]:
    """Parse Worker ``.jsonl`` session logs and enforce zero out-of-repo tool calls."""
    allowed_roots = [Path(os.path.realpath(arm_repo_dir))]
    if worktree_dir is not None and worktree_dir.exists():
        wt_real = Path(os.path.realpath(worktree_dir))
        if wt_real not in allowed_roots:
            allowed_roots.append(wt_real)

    violations: list[str] = []
    jsonl_files: list[Path] = []
    if session_logs_root is not None and session_logs_root.is_dir() and session_id:
        jsonl_files = sorted(session_logs_root.rglob(f"{session_id}.jsonl"))

    if not jsonl_files:
        if worker_state in ("succeeded", "failed"):
            violations.append(f"missing_worker_session_jsonl:{session_id or 'no_session_id'}")
        return {
            "clean": len(violations) == 0,
            "tool_calls_audited": 0,
            "jsonl_file_count": 0,
            "violations": violations,
        }

    total_calls = 0
    seen_call_fingerprints: set[str] = set()
    for jfile in jsonl_files:
        for idx, raw_line in enumerate(
            jfile.read_text(encoding="utf-8", errors="replace").splitlines()
        ):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError:
                violations.append(f"corrupt_jsonl_line:{jfile.name}:{idx + 1}")
                continue
            if not isinstance(obj, dict):
                continue
            for call in _extract_tool_calls_from_jsonl_obj(obj):
                fp = json.dumps(
                    [call.get("name"), call.get("raw_args"), call.get("cwd")],
                    sort_keys=True,
                    default=str,
                )
                if fp in seen_call_fingerprints:
                    continue
                seen_call_fingerprints.add(fp)
                total_calls += 1
                violations.extend(_audit_single_tool_call(call, allowed_roots))

    return {
        "clean": len(violations) == 0,
        "tool_calls_audited": total_calls,
        "jsonl_file_count": len(jsonl_files),
        "violations": violations,
    }


def _write_mock_session_jsonl(
    mock_logs_dir: Path,
    session_id: str,
    cwd: Path,
    outcome: MockJobOutcome,
    extra_tool_calls: list[dict[str, Any]] | None = None,
) -> Path:
    """Write synthetic CodeBuddy-format ``.jsonl`` log for offline ``MockCLIAdapter`` runs."""
    mock_logs_dir.mkdir(parents=True, exist_ok=True)
    jpath = mock_logs_dir / f"{session_id}.jsonl"
    events: list[dict[str, Any]] = []
    for rel_path in sorted((outcome.files_to_write or {}).keys()):
        events.append({
            "type": "function_call",
            "name": "Write",
            "arguments": json.dumps({"file_path": str(cwd / rel_path)}),
            "sessionId": session_id,
            "cwd": str(cwd),
        })
    for extra in extra_tool_calls or ():
        events.append({
            "type": "function_call",
            "name": extra.get("name", "Bash"),
            "arguments": (
                json.dumps(extra.get("arguments"))
                if isinstance(extra.get("arguments"), dict)
                else str(extra.get("arguments", "{}"))
            ),
            "sessionId": session_id,
            "cwd": str(extra.get("cwd") or cwd),
        })
    jpath.write_text(
        "\n".join(json.dumps(ev, ensure_ascii=False) for ev in events) + "\n",
        encoding="utf-8",
    )
    return jpath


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
    _git(post_eval_dir, "config", "user.email", "oracle@telemetry-hub.invalid")
    _git(post_eval_dir, "config", "user.name", "Telemetry Hub Oracle")
    _commit_deterministic(post_eval_dir, f"oracle baseline {spec.pair_id}")

    oracle_assertion = ArtifactAssertion(
        kind="command_exit_zero",
        target=f"oracle-{spec.pair_id.lower()}",
        argv=["python", "-m", "pytest", "-q", spec.hidden_test_rel, "tests"],
        immutable_paths=[".eval_oracle", "AGENTS.md", "tests", "pytest.ini", "conftest.py"],
        timeout_s=min(max(10, int(timeout_s)), 600),
    )
    oracle_baseline = capture_baseline(
        str(post_eval_dir), [oracle_assertion], ignore_prefixes=bookkeeping_prefixes
    )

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
        elif dst_file.exists() and dst_file.is_file():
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
    """Seed Arm C1's isolated ledger with Tier 1 contracts, in-scope Tier 2, and noise."""
    ev_rel = f"evidence/seed-{spec.pair_id.lower()}.json"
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
        upper = str(w).strip().upper()
        if upper.startswith("WORKER_NOT_AUTHENTICATED:"):
            return f"worker_not_authenticated: {w}"
        if upper.startswith("PERMISSION_DENIED:"):
            return f"permission_blocked: {w}"
    return None


# --------------------------------------------------------------------------- #
# Immutable per-arm SQLite checkpoint + read_only recovery audit
# --------------------------------------------------------------------------- #
def verify_archived_pair_ledgers_readonly(
    pair_archive_dir: Path, expected_arms: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    """Open separated ``ledger_c0.db`` and ``ledger_c1.db`` with ``read_only=True``."""
    problems: list[str] = []
    for arm_key in ("c0", "c1"):
        if arm_key not in expected_arms:
            problems.append(f"{arm_key}: missing arm record")
            continue
        expected = expected_arms[arm_key]
        archived_ledger = pair_archive_dir / f"ledger_{arm_key}.db"
        if not archived_ledger.is_file():
            problems.append(f"{arm_key}: archived ledger_{arm_key}.db missing")
            continue
        ro_store = TaskStore(archived_ledger, read_only=True)
        try:
            other_arm = "c1" if arm_key == "c0" else "c0"
            if other_arm in expected_arms:
                other_tid = expected_arms[other_arm]["task_id"]
                if ro_store.get(other_tid) is not None:
                    problems.append(
                        f"{arm_key}: cross-arm contamination — found {other_arm} task in ledger_{arm_key}.db"
                    )
            tid = expected["task_id"]
            rec = ro_store.get(tid)
            if rec is None:
                problems.append(f"{arm_key}: task {tid} missing in ledger_{arm_key}.db")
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
                problems.append(f"{arm_key}: empty assertion_results in ledger_{arm_key}.db")
            attempts = ro_store.attempts(tid)
            if not attempts:
                problems.append(f"{arm_key}: zero attempts in ledger_{arm_key}.db")
            sessions = ro_store.session_references(expected["project_id"])
            if not any(s.get("work_item_id") == tid for s in sessions):
                problems.append(f"{arm_key}: missing session_reference for {tid}")
        finally:
            ro_store.close()

    return {"recoverable": len(problems) == 0, "problems": problems}


# --------------------------------------------------------------------------- #
# Managed isolated CodeBuddy server helper for ``--mode real``
# --------------------------------------------------------------------------- #
_STRIPPED_ENV_EXACT: frozenset[str] = frozenset({
    "PYTHONPATH",
    "PYTHONHOME",
    "VIRTUAL_ENV",
    "PWD",
    "OLDPWD",
    "INIT_CWD",
    "PROJECT_ROOT",
    "WORKSPACE_FOLDER_PATHS",
    "NODE_OPTIONS",
    "npm_config_local_prefix",
})
_STRIPPED_ENV_PREFIXES: tuple[str, ...] = (
    "VSCODE_",
    "ANTIGRAVITY_",
    "CURSOR_",
    "CLAUDE_",
    "GEMINI_",
    "POC_",
    "CODEBUDDY_SAFE_DELETE",
)


def _sanitized_worker_server_env() -> dict[str, str]:
    """Return environment stripped of host repo / IDE / PYTHONPATH leak vectors."""
    env: dict[str, str] = {}
    for k, v in os.environ.items():
        if k in _STRIPPED_ENV_EXACT:
            continue
        if any(k.upper().startswith(pfx) for pfx in _STRIPPED_ENV_PREFIXES):
            continue
        env[k] = v
    env["PYTHONUTF8"] = "0"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _port_open(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


def _ensure_real_worker_server(worker_base_url: str) -> dict[str, Any]:
    """Start or attach to loopback CodeBuddy server in detached OS temp dirs."""
    if worker_base_url != "auto":
        parsed = urllib.parse.urlparse(worker_base_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 8787
        if _port_open(host, port):
            return {
                "base_url": worker_base_url,
                "password": None,
                "owned_port": None,
                "cfg_dir": None,
                "srv_cwd": None,
            }

    from adapters.codebuddy import permissions

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        fresh_port = s.getsockname()[1]

    srv_cwd = _mkdtemp_detached("thub-srvcwd-")
    (srv_cwd / "AGENTS.md").write_text(NEUTRAL_FIXTURE_AGENTS_MD, encoding="utf-8")
    cfg_dir = _mkdtemp_detached("thub-cbcfg-")
    serve_env = _sanitized_worker_server_env()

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
        cwd=str(srv_cwd),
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
        _rmtree_clean(srv_cwd)
        _rmtree_clean(cfg_dir)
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

    return {
        "base_url": f"http://127.0.0.1:{fresh_port}",
        "password": gateway_pw,
        "owned_port": fresh_port,
        "cfg_dir": cfg_dir,
        "srv_cwd": srv_cwd,
    }


def _stop_owned_worker_server(server_ctx: dict[str, Any] | None) -> None:
    if not server_ctx:
        return
    port = server_ctx.get("owned_port")
    if port is not None:
        try:
            subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "serve_ctl.py"), "stop", "--port", str(port)],
                cwd=str(server_ctx.get("srv_cwd") or tempfile.gettempdir()),
                env=_sanitized_worker_server_env(),
                capture_output=True,
                text=True,
                timeout=30,
            )
        except Exception:  # noqa: BLE001
            pass
    _rmtree_clean(server_ctx.get("srv_cwd"))
    _rmtree_clean(server_ctx.get("cfg_dir"))


# --------------------------------------------------------------------------- #
# Single-pair execution (strictly sequential, detached repo & ledger per arm)
# --------------------------------------------------------------------------- #
MockOverrideFn = Callable[[PairSpec, str, DispatchRequest], MockJobOutcome | None]
MockToolCallsFn = Callable[[PairSpec, str, DispatchRequest], list[dict[str, Any]] | None]


def run_single_pair(
    spec: PairSpec,
    pair_archive_dir: Path,
    *,
    mode: str = "dry-run",
    timeout_s: int = 120,
    worker_base_url: str = "http://127.0.0.1:8787",
    worker_password: str | None = None,
    worker_cfg_dir: Path | None = None,
    mock_override: MockOverrideFn | None = None,
    mock_tool_calls_override: MockToolCallsFn | None = None,
    on_dispatch_inspect: Callable[[PairSpec, str, DispatchRequest], None] | None = None,
) -> dict[str, Any]:
    """Execute counterbalanced arms for ``spec`` in detached temp repos & separated ledgers."""
    cmd_timeout = min(max(10, int(timeout_s)), 600)
    cp_assertion = ArtifactAssertion(
        kind="command_exit_zero",
        target=f"public-smoke-{spec.pair_id.lower()}",
        argv=["python", "-m", "pytest", "-q", "tests"],
        immutable_paths=["AGENTS.md", "tests", "pytest.ini", "conftest.py"],
        timeout_s=cmd_timeout,
    )

    execution_order = list(spec.execution_order)
    observed_dispatch_order: list[str] = []
    arm_records: dict[str, dict[str, Any]] = {}
    wal_checkpoints: dict[str, dict[str, int]] = {}
    circuit_breaker_hit: str | None = None
    baseline_commit: str = ""

    # Stage archived ledgers in a detached temp dir until BOTH arms finish!
    stage_dir = _mkdtemp_detached("thub-stage-")
    try:
        for arm_key in execution_order:
            repo_bundle = _create_isolated_arm_repo(spec)
            repo_parent: Path = repo_bundle["repo_parent"]
            repo_dir: Path = repo_bundle["repo_dir"]
            origin_dir: Path = repo_bundle["origin_dir"]
            baseline_commit = repo_bundle["baseline_commit"]

            ledger_dir = _mkdtemp_detached("thub-ledger-")
            post_eval_dir = _mkdtemp_detached("thub-oracle-")
            mock_logs_dir = _mkdtemp_detached("thub-mocklogs-") if mode == "dry-run" else None

            # Verify repo & ledger directories are strictly non-nested
            if _is_path_within_roots(ledger_dir, [repo_parent]) or _is_path_within_roots(
                repo_dir, [ledger_dir]
            ):
                raise RuntimeError("Invalid setup: repo_dir and ledger_dir must not nest")

            live_ledger = ledger_dir / "ledger.db"
            audit_root = ledger_dir / "context_audit"
            audit_root.mkdir(parents=True, exist_ok=True)

            hierarchy_check = verify_detached_repo_hierarchy(repo_dir)
            worktree_oracle_check = verify_worktree_has_no_oracle(repo_dir, spec)

            captured_outcome: dict[str, MockJobOutcome] = {}
            captured_extra_calls: dict[str, list[dict[str, Any]]] = {}

            if mode == "dry-run":
                def _make_mock_handler(cur_arm: str):
                    def _mock_handler(req: DispatchRequest) -> MockJobOutcome:
                        observed_dispatch_order.append(cur_arm)
                        wt_check = verify_worktree_has_no_oracle(Path(req.cwd), spec)
                        if not wt_check["clean"]:
                            worktree_oracle_check["clean"] = False
                            worktree_oracle_check["violations"].extend(wt_check["violations"])
                        if on_dispatch_inspect is not None:
                            on_dispatch_inspect(spec, cur_arm, req)
                        if mock_tool_calls_override is not None:
                            extra = mock_tool_calls_override(spec, cur_arm, req)
                            if extra:
                                captured_extra_calls["calls"] = list(extra)
                        if mock_override is not None:
                            custom = mock_override(spec, cur_arm, req)
                            if custom is not None:
                                captured_outcome["out"] = custom
                                return custom
                        code = spec.mock_c0_code if cur_arm == "c0" else spec.mock_c1_code
                        default_out = MockJobOutcome(
                            state=TaskState.SUCCEEDED,
                            files_to_write={spec.target_file: code},
                            bookkeeping_files={"run.log": f"mock-cli {spec.pair_id} {cur_arm}\n"},
                            summary=f"mock-cli:{spec.pair_id}:{cur_arm}",
                        )
                        captured_outcome["out"] = default_out
                        return default_out
                    return _mock_handler

                adapter: Any = MockCLIAdapter(
                    handler=_make_mock_handler(arm_key), auto_settle=False
                )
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
            wal_tuple = (-1, -1, -1)
            try:
                ctx_loop = ProjectContextUpdateLoop(
                    store, repo_root=audit_root, owner=f"ctx-{spec.pair_id.lower()}-{arm_key}"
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

                proj = plane.register_project(
                    f"telemetry-hub-{spec.pair_id.lower()}",
                    str(repo_dir),
                    default_adapter=adapter_name,
                    policy=dispatch_policy,
                )

                c1_seed_stats: dict[str, Any] = {}
                if arm_key == "c1":
                    c1_seed_stats = _populate_c1_governed_memory(
                        store, ctx_store, ctx_loop, proj["id"], repo_dir, audit_root, spec
                    )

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
                    title=f"telemetry-hub {spec.pair_id}",
                    scope=[spec.target_file],
                    timeout_s=max(60, int(timeout_s)),
                )

                prompt_leak_check = check_prompt_no_leak(built.effective_prompt, spec)

                if mode == "dry-run":
                    t0 = time.monotonic()
                    dispatched = plane.dispatch_next(
                        f"owner-{spec.pair_id}-{arm_key}", concurrency_limit=1
                    )
                    assert dispatched is not None and dispatched["task_id"] == sub["task_id"]
                    adapter.settle(dispatched["worker_job_id"])
                    plane.refresh_known_jobs()
                    elapsed_s = round(time.monotonic() - t0, 3)
                    rec_done = store.get(sub["task_id"]) or {}
                    assert mock_logs_dir is not None
                    _write_mock_session_jsonl(
                        mock_logs_dir,
                        str(rec_done.get("session_id") or "mock-session"),
                        repo_dir,
                        captured_outcome["out"],
                        captured_extra_calls.get("calls"),
                    )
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
                    elapsed_s = 0.0
                    while time.monotonic() < deadline:
                        rt.run_due()
                        rec_now = store.get(sub["task_id"]) or {}
                        wt_path = rec_now.get("worktree")
                        if wt_path and Path(wt_path).is_dir():
                            wt_check = verify_worktree_has_no_oracle(Path(wt_path), spec)
                            if not wt_check["clean"]:
                                worktree_oracle_check = wt_check
                        if rec_now.get("state") in ("succeeded", "failed", "cancelled", "lost"):
                            elapsed_s = round(time.monotonic() - t_start, 3)
                            break
                        if rec_now.get("state") == "dispatch_unknown":
                            elapsed_s = round(time.monotonic() - t_start, 3)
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
                        if elapsed_s == 0.0:
                            elapsed_s = round(time.monotonic() - t_start, 3)
                        rec_end = store.get(sub["task_id"]) or {}

                    cb_warn = _detect_circuit_breaker_warnings(rec_end.get("warnings") or [])
                    if cb_warn and not circuit_breaker_hit:
                        circuit_breaker_hit = f"{spec.pair_id} {arm_key}: {cb_warn}"

                rec = store.get(sub["task_id"]) or {}
                wt_raw = rec.get("worktree")
                eval_dir = Path(wt_raw) if (wt_raw and Path(wt_raw).is_dir()) else repo_dir
                bookkeeping_prefixes = adapter.bookkeeping_prefixes()

                diff_info = inspect_worktree_changes(
                    eval_dir, baseline_commit, [spec.target_file], bookkeeping_prefixes
                )
                cp_verdict = str(rec.get("verdict") or "")
                oracle_eval = evaluate_post_hoc_oracle(
                    worker_eval_dir=eval_dir,
                    post_eval_dir=post_eval_dir,
                    baseline_commit=baseline_commit,
                    spec=spec,
                    worker_state=str(rec.get("state") or "unknown"),
                    controlplane_verdict=cp_verdict,
                    bookkeeping_prefixes=bookkeeping_prefixes,
                    timeout_s=cmd_timeout,
                )

                logs_root = (
                    mock_logs_dir
                    if mode == "dry-run"
                    else ((worker_cfg_dir / "projects") if worker_cfg_dir else None)
                )
                boundary_audit = audit_worker_tool_boundaries(
                    session_logs_root=logs_root,
                    session_id=rec.get("session_id"),
                    arm_repo_dir=repo_dir,
                    worktree_dir=Path(wt_raw) if (wt_raw and Path(wt_raw).exists()) else None,
                    worker_state=str(rec.get("state") or "unknown"),
                )
                if not hierarchy_check["clean"]:
                    boundary_audit["clean"] = False
                    boundary_audit["violations"].extend(hierarchy_check["violations"])

                if mode == "real" and boundary_audit["violations"] and not circuit_breaker_hit:
                    circuit_breaker_hit = (
                        f"{spec.pair_id} {arm_key}: boundary_violation: "
                        f"{boundary_audit['violations'][0]}"
                    )

                attempts = store.attempts(sub["task_id"])
                arm_records[arm_key] = {
                    "arm": arm_key,
                    "role": "without_memory" if arm_key == "c0" else "with_governed_memory",
                    "project_id": proj["id"],
                    "task_id": sub["task_id"],
                    "attempt_id": rec.get("current_attempt_id") or (attempts[-1]["id"] if attempts else None),
                    "session_id": rec.get("session_id"),
                    "state": rec.get("state"),
                    "controlplane_verdict": cp_verdict,
                    "oracle_verdict": oracle_eval["oracle_verdict"],
                    "verdict": oracle_eval["oracle_verdict"],
                    "context_version": int(rec.get("context_version") or 0),
                    "context_entry_refs": list(rec.get("context_entry_refs") or []),
                    "prompt_chars": len(built.effective_prompt),
                    "prompt_leak_check": prompt_leak_check,
                    "worktree_no_oracle_during_exec": worktree_oracle_check,
                    "detached_hierarchy_check": hierarchy_check,
                    "boundary_audit": boundary_audit,
                    "boundary_violations": list(boundary_audit["violations"]),
                    "governance": (
                        dict(built.governance)
                        if arm_key == "c0"
                        else {**dict(built.governance), **c1_seed_stats}
                    ),
                    "context_warnings": list(built.warnings),
                    "controlplane_assertion_results": list(rec.get("assertion_results") or []),
                    "oracle_assertion_results": oracle_eval["oracle_assertion_results"],
                    "assertion_results": oracle_eval["oracle_assertion_results"],
                    "warnings": list(rec.get("warnings") or []),
                    "elapsed_s": elapsed_s,
                    **diff_info,
                }

                with store.db.lock:
                    row = store.db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                    wal_tuple = (int(row[0]), int(row[1]), int(row[2]))
            finally:
                store.close()
                if live_ledger.is_file():
                    shutil.copy2(live_ledger, stage_dir / f"ledger_{arm_key}.db")
                wal_left = live_ledger.with_name(live_ledger.name + "-wal")
                wal_bytes = wal_left.stat().st_size if wal_left.exists() else 0
                wal_checkpoints[arm_key] = {
                    "busy": wal_tuple[0],
                    "log_frames": wal_tuple[1],
                    "checkpointed_frames": wal_tuple[2],
                    "wal_bytes_after_close": wal_bytes,
                }
                _rmtree_clean(ledger_dir)
                _rmtree_clean(post_eval_dir)
                _rmtree_clean(mock_logs_dir)
                _rmtree_clean(repo_parent)
                _rmtree_clean(origin_dir)

            if circuit_breaker_hit:
                break

        pair_archive_dir.mkdir(parents=True, exist_ok=True)
        for staged_db in stage_dir.glob("ledger_*.db"):
            shutil.copy2(staged_db, pair_archive_dir / staged_db.name)
    finally:
        _rmtree_clean(stage_dir)

    ro_audit = (
        verify_archived_pair_ledgers_readonly(pair_archive_dir, arm_records)
        if set(arm_records.keys()) == {"c0", "c1"}
        else {"recoverable": False, "problems": ["incomplete_pair_due_to_circuit_breaker"]}
    )

    pair_boundary_violations = [
        f"{arm_key}: {v}"
        for arm_key in ("c0", "c1")
        for v in arm_records.get(arm_key, {}).get("boundary_violations", [])
    ]
    all_wal_busy_zero = bool(wal_checkpoints) and all(
        w.get("busy") == 0 for w in wal_checkpoints.values()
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
        "boundary_violations": pair_boundary_violations,
        "wal_checkpoint_truncate": {
            "busy": 0 if all_wal_busy_zero else 1,
            "arms": wal_checkpoints,
        },
        "ledger_archive_rels": {
            "c0": f"archives/{spec.pair_id}/ledger_c0.db",
            "c1": f"archives/{spec.pair_id}/ledger_c1.db",
        },
        "ledger_recoverable": ro_audit["recoverable"],
        "ledger_audit_problems": ro_audit["problems"],
        "complete": (
            circuit_breaker_hit is None
            and set(arm_records.keys()) == {"c0", "c1"}
            and ro_audit["recoverable"]
            and all_wal_busy_zero
            and len(pair_boundary_violations) == 0
            and all(
                arm_records[k]["oracle_verdict"] in ("verified", "rejected", "inconclusive")
                and arm_records[k]["prompt_leak_check"]["clean"]
                and arm_records[k]["worktree_no_oracle_during_exec"]["clean"]
                and len(arm_records[k]["boundary_violations"]) == 0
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
    boundary_ok = len(arm.get("boundary_violations") or []) == 0
    return bool(cp_ok and oracle_ok and boundary_ok)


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
    boundary_violations = [
        f"{p['pair_id']}:{item}"
        for p in pair_records
        for item in (
            p.get("boundary_violations")
            or [
                f"{k}: {v}"
                for k in ("c0", "c1")
                for v in ((p.get("arms") or {}).get(k) or {}).get("boundary_violations", [])
            ]
        )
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
        "boundary_violations": boundary_violations,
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
        or boundary_violations
    ):
        verdict = "INCONCLUSIVE"
        reason = (
            "prerequisite completeness, isolation, boundary_violations, or "
            "ledger_recoverable gate not met"
        )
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
    c0_db = pair_archive_dir / "ledger_c0.db"
    c1_db = pair_archive_dir / "ledger_c1.db"
    if not (record_file.is_file() and c0_db.is_file() and c1_db.is_file()):
        return None
    try:
        record = json.loads(record_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not record.get("complete") or (record.get("boundary_violations") or []):
        return None
    arms = record.get("arms") or {}
    if set(arms.keys()) != {"c0", "c1"}:
        return None
    ro_audit = verify_archived_pair_ledgers_readonly(pair_archive_dir, arms)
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
    worker_base_url: str = "auto",
    mock_override: MockOverrideFn | None = None,
    mock_tool_calls_override: MockToolCallsFn | None = None,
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
        base_dir = _mkdtemp_detached("t62v2-dryrun-")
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
    server_ctx: dict[str, Any] | None = None
    effective_base_url = worker_base_url
    effective_password: str | None = None
    effective_cfg_dir: Path | None = None

    try:
        if mode == "real":
            server_ctx = _ensure_real_worker_server(worker_base_url)
            effective_base_url = server_ctx["base_url"]
            effective_password = server_ctx["password"]
            effective_cfg_dir = server_ctx["cfg_dir"]

        consecutive_infra_failures = 0
        for spec in specs:
            archive_dir = base_dir / "archives" / spec.pair_id
            if resume_dir is not None:
                cached = _try_load_resumed_pair(archive_dir)
                if cached is not None:
                    pair_records.append(cached)
                    resumed_pair_ids.append(spec.pair_id)
                    continue

            try:
                rec = run_single_pair(
                    spec,
                    archive_dir,
                    mode=mode,
                    timeout_s=timeout_s,
                    worker_base_url=effective_base_url,
                    worker_password=effective_password,
                    worker_cfg_dir=effective_cfg_dir,
                    mock_override=mock_override,
                    mock_tool_calls_override=mock_tool_calls_override,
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
                    "boundary_violations": r.get("boundary_violations", []),
                    "c0_boundary_violations": r["arms"].get("c0", {}).get("boundary_violations", []),
                    "c1_boundary_violations": r["arms"].get("c1", {}).get("boundary_violations", []),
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
        _stop_owned_worker_server(server_ctx)
        if owns_temp:
            _rmtree_clean(base_dir)


def export_sanitized_evidence(
    source_run_dir: Path,
    summary_evidence_path: Path,
    pairs_evidence_dir: Path,
) -> dict[str, Any]:
    """Re-verify all 8 archived pairs via ``read_only=True`` and export sanitized evidence."""
    from sanitize_evidence import write_evidence

    run_root = Path(source_run_dir).resolve()
    pair_records: list[dict[str, Any]] = []
    for spec in PAIR_SPECS:
        pdir = run_root / "archives" / spec.pair_id
        loaded = _try_load_resumed_pair(pdir)
        if loaded is None:
            raise RuntimeError(f"Pair {spec.pair_id} in {pdir} failed read_only recoverability audit")
        pair_records.append(loaded)

    evaluation = evaluate_contrast_outcome(pair_records, planned_pairs=len(PAIR_SPECS))

    # Supplementary post-hoc diagnostic breakdown (never overrides protocol_verdict)
    def _code_oracle_passed(arm: dict[str, Any]) -> bool:
        res = arm.get("oracle_assertion_results") or []
        return bool(res) and all(bool(r.get("passed")) and bool(r.get("owned")) for r in res)

    track_a = [p for p in pair_records if p["track"] == "A"]
    track_b = [p for p in pair_records if p["track"] == "B"]
    post_commit_hangs = [
        f"{p['pair_id']}:{k}"
        for p in pair_records
        for k in ("c0", "c1")
        if p["arms"][k].get("state") == "cancelled" and _code_oracle_passed(p["arms"][k])
    ]
    unexpected_exits = [
        f"{p['pair_id']}:{k}"
        for p in pair_records
        for k in ("c0", "c1")
        if p["arms"][k].get("state") == "failed"
        and not (p["arms"][k].get("warnings") or [])
        and _code_oracle_passed(p["arms"][k])
    ]
    non_blocking_rescues = [
        f"{p['pair_id']}:{k}"
        for p in pair_records
        for k in ("c0", "c1")
        if any(
            str(w).startswith("PERMISSION_DENIED_NON_BLOCKING_WARNING:")
            for w in (p["arms"][k].get("warnings") or [])
        )
    ]
    total_tool_calls = sum(
        int(p["arms"][k]["boundary_audit"]["tool_calls_audited"])
        for p in pair_records
        for k in ("c0", "c1")
    )

    supplementary = {
        "post_hoc_diagnostic_not_overriding_protocol_verdict": True,
        "code_level_oracle_pass_counts": {
            "track_a_c0": sum(1 for p in track_a if _code_oracle_passed(p["arms"]["c0"])),
            "track_a_c1": sum(1 for p in track_a if _code_oracle_passed(p["arms"]["c1"])),
            "track_b_c0": sum(1 for p in track_b if _code_oracle_passed(p["arms"]["c0"])),
            "track_b_c1": sum(1 for p in track_b if _code_oracle_passed(p["arms"]["c1"])),
            "all_c0": sum(1 for p in pair_records if _code_oracle_passed(p["arms"]["c0"])),
            "all_c1": sum(1 for p in pair_records if _code_oracle_passed(p["arms"]["c1"])),
        },
        "vendor_worker_anomalies_on_code_passing_arms": {
            "post_commit_settlement_hang_420s_cancelled": post_commit_hangs,
            "unexpected_worker_process_exit_after_edit": unexpected_exits,
            "phase4c_non_blocking_denial_rescues": non_blocking_rescues,
        },
        "tool_call_efficiency": {
            "total_tool_calls_audited_across_16_arms": total_tool_calls,
            "track_a_mean_tool_calls_c0": round(
                sum(p["arms"]["c0"]["boundary_audit"]["tool_calls_audited"] for p in track_a) / len(track_a), 2
            ),
            "track_a_mean_tool_calls_c1": round(
                sum(p["arms"]["c1"]["boundary_audit"]["tool_calls_audited"] for p in track_a) / len(track_a), 2
            ),
            "track_b_mean_tool_calls_c0": round(
                sum(p["arms"]["c0"]["boundary_audit"]["tool_calls_audited"] for p in track_b) / len(track_b), 2
            ),
            "track_b_mean_tool_calls_c1": round(
                sum(p["arms"]["c1"]["boundary_audit"]["tool_calls_audited"] for p in track_b) / len(track_b), 2
            ),
        },
    }

    pairs_evidence_dir.mkdir(parents=True, exist_ok=True)
    pair_evidence_refs: list[str] = []
    for rec in pair_records:
        out_p = pairs_evidence_dir / f"{rec['pair_id']}.json"
        write_evidence(out_p, rec)
        pair_evidence_refs.append(out_p.relative_to(ROOT).as_posix())

    evidence_doc = {
        "schema": HARNESS_SCHEMA,
        "test_id": "T78-t62v2-memory-contrast",
        "baseline_tag": "baseline/phase4c-hardened",
        "mode": "real",
        "real_worker_executed": True,
        "live_claim_status": evaluation["protocol_verdict"],
        "pre_registered_protocol": PRE_REGISTERED_PROTOCOL,
        "evaluation": evaluation,
        "supplementary_diagnostic_breakdown": supplementary,
        "pair_evidence_files": pair_evidence_refs,
        "pairs": [
            {
                "pair_id": r["pair_id"],
                "track": r["track"],
                "execution_order": r["execution_order"],
                "ledger_recoverable": r["ledger_recoverable"],
                "boundary_violations": r["boundary_violations"],
                "c0_state": r["arms"]["c0"]["state"],
                "c1_state": r["arms"]["c1"]["state"],
                "c0_controlplane_verdict": r["arms"]["c0"]["controlplane_verdict"],
                "c0_oracle_verdict": r["arms"]["c0"]["oracle_verdict"],
                "c1_controlplane_verdict": r["arms"]["c1"]["controlplane_verdict"],
                "c1_oracle_verdict": r["arms"]["c1"]["oracle_verdict"],
                "c0_code_oracle_passed": _code_oracle_passed(r["arms"]["c0"]),
                "c1_code_oracle_passed": _code_oracle_passed(r["arms"]["c1"]),
                "c0_scope_pure": r["arms"]["c0"]["scope_pure"],
                "c1_scope_pure": r["arms"]["c1"]["scope_pure"],
                "c0_changed_files": r["arms"]["c0"]["changed_files"],
                "c1_changed_files": r["arms"]["c1"]["changed_files"],
                "c0_diff_lines": r["arms"]["c0"]["diff_lines"],
                "c1_diff_lines": r["arms"]["c1"]["diff_lines"],
                "c0_tool_calls": r["arms"]["c0"]["boundary_audit"]["tool_calls_audited"],
                "c1_tool_calls": r["arms"]["c1"]["boundary_audit"]["tool_calls_audited"],
                "c0_elapsed_s": r["arms"]["c0"]["elapsed_s"],
                "c1_elapsed_s": r["arms"]["c1"]["elapsed_s"],
                "c1_scope_filtered": r["arms"]["c1"]["governance"].get("scope_filtered", 0),
                "c1_deduplicated": r["arms"]["c1"]["governance"].get("deduplicated", 0),
                "c1_stale": r["arms"]["c1"]["governance"].get("stale", 0),
                "c1_superseded": r["arms"]["c1"]["governance"].get("superseded", 0),
            }
            for r in pair_records
        ],
    }
    write_evidence(summary_evidence_path, evidence_doc)
    return evidence_doc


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
    ap.add_argument("--worker-base", default="auto")
    ap.add_argument(
        "--export-from-run-dir",
        type=Path,
        default=None,
        help="re-verify completed run_dir and export sanitized evidence into evidence/project/",
    )
    args = ap.parse_args(argv)

    if args.export_from_run_dir is not None:
        doc = export_sanitized_evidence(
            args.export_from_run_dir,
            ROOT / "evidence" / "project" / "T78-t62v2-memory-contrast.json",
            ROOT / "evidence" / "project" / "t62v2",
        )
        print(json.dumps(doc["evaluation"], indent=2, ensure_ascii=False))
        print(json.dumps(doc["supplementary_diagnostic_breakdown"], indent=2, ensure_ascii=False))
        return 0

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
        and metrics["boundary_violations"] == []
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
