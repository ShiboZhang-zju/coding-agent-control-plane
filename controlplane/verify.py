"""Artifact-based and behavioral acceptance with provenance.

Acceptance requires:
  1. a **baseline captured before dispatch** (git HEAD/status + hash of every
     declared target + fingerprint of sibling repos + immutable test snapshots);
  2. **ownership**: the asserted artifact must be new or changed relative to the
     baseline, the asserted commit must be reachable in ``baseline..HEAD``, or a
     behavioral ``command_exit_zero`` check must exit 0 *and* observe non-bookkeeping
     code changes or a new commit relative to baseline;
  3. **no unauthorised cross-project side effects** and **no test tampering**:
     sibling repo changes or immutable test/config tampering always reject.

Subprocess isolation and argv allowlist validation live in
:mod:`controlplane.command_sandbox` and are re-exported here for compatibility.
"""
from __future__ import annotations

import hashlib
import os
import sys
import time
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Mapping, Sequence

from adapters.base import ArtifactAssertion, TaskState, Verdict
from controlplane.command_sandbox import (
    DEFAULT_COMMAND_TIMEOUT_S,
    DEFAULT_IMMUTABLE_TEST_ANCHORS,
    MAX_COMMAND_OUTPUT_CHARS,
    MAX_COMMAND_TIMEOUT_S,
    _IGNORED_SCAN_DIRS,
    _normalize_prefixes,
    _prefix_dir_names,
    capture_immutable_snapshots,
    check_immutable_paths,
    normalize_workspace_rel_path,
    run_sandboxed_command,
    sanitized_command_env,
    scan_dir_hashes,
    validate_command_argv,
)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import winproc  # noqa: E402  (hidden console children)

#: Vendor-neutral ephemeral cache prefixes that never count as code changes.
_EPHEMERAL_PREFIXES = (
    ".pytest_cache/",
    "__pycache__/",
    ".mypy_cache/",
    ".ruff_cache/",
)


# --------------------------------------------------------------------------- #
# git / hashing / prefix helpers
# --------------------------------------------------------------------------- #


def _git(cwd: str, *args: str, strip_leading: bool = True) -> tuple[int, str]:
    try:
        p = winproc.run(
            ["git", "-C", cwd, *args], capture_output=True, text=True, timeout=25
        )
        raw = p.stdout or p.stderr or ""
        return p.returncode, (raw.strip() if strip_leading else raw.rstrip("\r\n"))
    except Exception as exc:  # noqa: BLE001
        return 1, f"{type(exc).__name__}: {exc}"


def _porcelain_path(line: str) -> str:
    """Extract repo-relative path from one ``git status --porcelain`` line."""
    if len(line) >= 4 and line[2] == " ":
        return line[3:].strip()
    if len(line) >= 3 and line[1] == " ":
        return line[2:].strip()
    return line.strip()


def _sha256(path: Path) -> str | None:
    try:
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return None


def repo_fingerprint(path: str, ignore_prefixes: Iterable[str] = ()) -> dict:
    """(HEAD, status) of a git repo, or {'git': False} when it is not one.

    ``ignore_prefixes`` filters out injected worker bookkeeping directories
    (supplied by ``adapter.bookkeeping_prefixes()``).
    """
    if not path or not Path(path).exists():
        return {"git": False, "exists": False}
    rc, head = _git(path, "rev-parse", "HEAD")
    if rc != 0:
        return {"git": False, "exists": True}
    _, status = _git(path, "status", "--porcelain", strip_leading=False)
    prefixes = _normalize_prefixes(ignore_prefixes)
    kept = []
    for line in status.splitlines():
        if not line.strip():
            continue
        rel = _porcelain_path(line).replace("\\", "/")
        if any(rel.startswith(p) for p in prefixes):
            continue
        kept.append(line)
    return {"git": True, "exists": True, "head": head.strip(), "status": "\n".join(kept)}


def worktree_fingerprint(root: str) -> dict | None:
    """Exact, read-only snapshot of a worktree's code state."""
    if not root or not Path(root).is_dir():
        return None
    rc, head = _git(root, "rev-parse", "HEAD")
    if rc != 0:
        return None
    try:
        proc = winproc.run(
            ["git", "-C", root, "status", "--porcelain=v1", "-z",
             "--untracked-files=all"],
            capture_output=True, text=False, timeout=30,
        )
    except Exception:  # noqa: BLE001
        return None
    if proc.returncode != 0:
        return None
    tokens = (proc.stdout or b"").split(b"\0")
    raw: list[tuple[str, str]] = []
    i = 0
    while i < len(tokens):
        token = tokens[i]
        i += 1
        if len(token) < 4:
            continue
        xy = token[:2].decode("ascii", "replace")
        path = token[3:].decode("utf-8", "surrogateescape")
        if xy[0] in "RC":
            i += 1
        raw.append((xy, path))
    existing = [path for _, path in raw if (Path(root) / path).is_file()]
    shas: dict[str, str] = {}
    if existing:
        try:
            hashed = winproc.run(
                ["git", "-C", root, "hash-object", "--stdin-paths"],
                input="\n".join(existing) + "\n", capture_output=True,
                text=True, encoding="utf-8", timeout=60,
            )
        except Exception:  # noqa: BLE001
            return None
        if hashed.returncode != 0:
            return None
        lines = hashed.stdout.split()
        if len(lines) != len(existing):
            return None
        shas = dict(zip(existing, lines))
    entries = sorted([xy, path.replace("\\", "/"), shas.get(path)] for xy, path in raw)
    return {"head": head.strip(), "entries": entries}


def sibling_repos(
    cwd: str,
    exclude: Iterable[str] = (),
    ignore_prefixes: Iterable[str] = (),
) -> dict[str, dict]:
    """Every git repo next to ``cwd`` (same parent directory)."""
    parent = Path(cwd).resolve().parent
    skip = {str(Path(p).resolve()) for p in exclude}
    out: dict[str, dict] = {}
    try:
        children = [p for p in parent.iterdir() if p.is_dir()]
    except Exception:
        return out
    for child in children:
        if not (child / ".git").exists():
            continue
        if str(child) in skip or str(child.resolve()) == str(Path(cwd).resolve()):
            continue
        out[str(child)] = repo_fingerprint(str(child), ignore_prefixes=ignore_prefixes)
    return out


# --------------------------------------------------------------------------- #
# immutable snapshots & anti-no-op delta helpers
# --------------------------------------------------------------------------- #
def _is_ephemeral_rel_path(
    rel_path: str, ignore_prefixes: Iterable[str] = ()
) -> bool:
    norm = rel_path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm:
        return False
    all_prefixes = (*_EPHEMERAL_PREFIXES, *_normalize_prefixes(ignore_prefixes))
    if any(norm.startswith(prefix) for prefix in all_prefixes):
        return True
    ignored_dirs = _IGNORED_SCAN_DIRS | _prefix_dir_names(ignore_prefixes)
    parts = PurePosixPath(norm).parts
    if any(part in ignored_dirs for part in parts):
        return True
    return norm.endswith(".pyc") or norm.endswith(".pyo")


def _filter_worktree_entries(
    entries: Iterable[Sequence[Any]],
    ignore_prefixes: Iterable[str] = (),
) -> list[list[Any]]:
    out: list[list[Any]] = []
    for item in entries or ():
        if len(item) < 3:
            continue
        rel = str(item[1]).replace("\\", "/")
        if _is_ephemeral_rel_path(rel, ignore_prefixes=ignore_prefixes):
            continue
        out.append([item[0], rel, item[2]])
    out.sort()
    return out


def _has_meaningful_worktree_change(
    cwd: str,
    baseline: Mapping[str, Any] | None,
    ignore_prefixes: Iterable[str] = (),
) -> tuple[bool, str]:
    """Return ``(True, reason)`` iff non-bookkeeping code changed since baseline."""
    if not baseline:
        return False, "no_baseline"
    effective_prefixes = _normalize_prefixes(
        (*(baseline.get("ignore_prefixes") or ()), *ignore_prefixes)
    )

    fp_now = worktree_fingerprint(cwd)
    if fp_now is not None:
        base_head = baseline.get("head")
        head_now = fp_now.get("head")
        if base_head and head_now and head_now != base_head:
            rc, diff_names = _git(cwd, "diff", "--name-only", f"{base_head}..HEAD")
            if rc == 0:
                changed_files = [
                    ln.strip().replace("\\", "/")
                    for ln in diff_names.splitlines()
                    if ln.strip()
                    and not _is_ephemeral_rel_path(
                        ln.strip(), ignore_prefixes=effective_prefixes
                    )
                ]
                if changed_files:
                    return True, f"new_commit_with_changes:{len(changed_files)}"
        now_entries = _filter_worktree_entries(
            fp_now.get("entries") or (), ignore_prefixes=effective_prefixes
        )
        base_fp = baseline.get("worktree_fingerprint")
        if isinstance(base_fp, Mapping):
            base_entries = _filter_worktree_entries(
                base_fp.get("entries") or (), ignore_prefixes=effective_prefixes
            )
            if now_entries != base_entries:
                return True, "working_tree_changed"
            return False, "no_non_bookkeeping_change"
        base_status = {
            ln for ln in str(baseline.get("status") or "").splitlines()
            if ln.strip()
            and not _is_ephemeral_rel_path(
                _porcelain_path(ln), ignore_prefixes=effective_prefixes
            )
        }
        now_status = {f"{xy} {rel}" for xy, rel, _ in now_entries}
        if now_status != base_status:
            return True, "working_tree_status_changed"
        return False, "no_non_bookkeeping_change"

    base_non_git = baseline.get("non_git_fingerprint")
    if isinstance(base_non_git, Mapping):
        now_non_git = scan_dir_hashes(
            Path(cwd).resolve(), ".", ignore_prefixes=effective_prefixes
        )
        if now_non_git != dict(base_non_git):
            return True, "directory_changed"
    return False, "no_non_bookkeeping_change"


def capture_baseline(
    cwd: str,
    assertions: Iterable[ArtifactAssertion],
    ignore_prefixes: Iterable[str] = (),
) -> dict:
    """Snapshot everything acceptance later needs to prove provenance."""
    assertion_list = list(assertions)
    prefixes = _normalize_prefixes(ignore_prefixes)
    targets: dict[str, str | None] = {}
    needs_behavioral = False
    for a in assertion_list:
        if a.kind in ("file_exists", "file_contains"):
            p = Path(cwd) / a.target
            targets[a.target] = _sha256(p) if p.is_file() else None
        if a.kind == "command_exit_zero" or a.immutable_paths:
            needs_behavioral = True
    fp = repo_fingerprint(cwd, ignore_prefixes=prefixes)
    out: dict[str, Any] = {
        "captured_at": time.time(),
        "cwd": cwd,
        "head": fp.get("head"),
        "status": fp.get("status", ""),
        "targets": targets,
        "siblings": sibling_repos(cwd, ignore_prefixes=prefixes),
    }
    if prefixes:
        out["ignore_prefixes"] = list(prefixes)
    if needs_behavioral and cwd and Path(cwd).is_dir():
        wt_fp = worktree_fingerprint(cwd)
        if wt_fp is not None:
            out["worktree_fingerprint"] = {
                "head": wt_fp["head"],
                "entries": _filter_worktree_entries(
                    wt_fp["entries"], ignore_prefixes=prefixes
                ),
            }
        else:
            out["non_git_fingerprint"] = scan_dir_hashes(
                Path(cwd).resolve(), ".", ignore_prefixes=prefixes
            )
        out["immutable_snapshots"] = capture_immutable_snapshots(
            cwd, assertion_list, ignore_prefixes=prefixes
        )
    return out


# --------------------------------------------------------------------------- #
# assertions
# --------------------------------------------------------------------------- #
def check_one(
    cwd: str,
    a: ArtifactAssertion,
    baseline: dict | None = None,
    ignore_prefixes: Iterable[str] = (),
) -> dict:
    baseline = baseline or {}
    target = Path(cwd) / a.target if a.target else Path(cwd)
    res: dict[str, Any] = {
        "kind": a.kind, "target": a.target, "value": a.value,
        "passed": False, "owned": None, "observed": "",
    }

    if a.kind == "file_exists":
        exists = target.exists()
        prev = (baseline.get("targets") or {}).get(a.target, "NOT_IN_BASELINE")
        if not exists:
            res["observed"] = "missing"
        elif prev == "NOT_IN_BASELINE":
            res.update(passed=True, owned=True, observed="exists (new since baseline)")
        else:
            now = _sha256(target) if target.is_file() else ("dir" if prev is None else prev)
            changed = now != prev
            res.update(
                passed=changed, owned=changed,
                observed="changed since baseline" if changed
                else "pre-existing and unchanged (not produced by this attempt)",
            )
    elif a.kind == "path_absent":
        res["passed"] = not target.exists()
        res["owned"] = not res["passed"]
        res["observed"] = "missing (expected)" if res["passed"] else "present (unexpected)"
    elif a.kind == "file_contains":
        if not target.is_file():
            res["observed"] = "file missing"
        else:
            text = target.read_text(encoding="utf-8", errors="replace")
            has_text = (a.value or "") in text
            prev = (baseline.get("targets") or {}).get(a.target, "NOT_IN_BASELINE")
            now_hash = _sha256(target)
            owned = prev == "NOT_IN_BASELINE" or prev != now_hash
            res["passed"] = has_text and owned
            res["owned"] = owned
            res["observed"] = f"contains value={has_text}, changed_since_baseline={owned}"
    elif a.kind == "git_commit":
        base_head = baseline.get("head")
        rc, ahead = _git(cwd, "log", "--oneline", f"{base_head}..HEAD") if base_head else (1, "")
        _, log_all = _git(cwd, "log", "--oneline", "-15")
        found_ahead = rc == 0 and (a.value or "") in ahead
        res["passed"] = found_ahead
        res["owned"] = found_ahead
        res["observed"] = (
            f"commits since baseline: {ahead.splitlines()[:3]}" if ahead
            else f"no new commit (head log: {log_all.splitlines()[:2]})"
        )
    elif a.kind == "git_clean":
        rc, out = _git(cwd, "status", "--porcelain")
        res["passed"] = rc == 0 and out.strip() == ""
        res["observed"] = out.strip()[:300]
    elif a.kind == "git_branch":
        rc, out = _git(cwd, "rev-parse", "--abbrev-ref", "HEAD")
        res["passed"] = rc == 0 and out.strip() == (a.value or out.strip())
        res["observed"] = out.strip()
    elif a.kind == "command_exit_zero":
        res["argv"] = list(a.argv) if isinstance(a.argv, (list, tuple)) else a.argv
        res["command_executed"] = False
        res["tampered"] = False
        res["tampered_paths"] = []
        try:
            exec_argv = validate_command_argv(a.argv, cwd=cwd)
        except ValueError as exc:
            res["passed"] = False
            res["owned"] = False
            res["observed"] = f"COMMAND_REJECTED: {exc}"
            return res

        tamper_findings = check_immutable_paths(
            cwd, a, baseline, ignore_prefixes=ignore_prefixes
        )
        if tamper_findings:
            tampered_paths = [item["path"] for item in tamper_findings]
            res["passed"] = False
            res["owned"] = False
            res["tampered"] = True
            res["tampered_paths"] = tampered_paths
            res["tamper_details"] = tamper_findings
            res["observed"] = (
                "TAMPER_DETECTED: refused to execute behavioral command; "
                "immutable paths changed: "
                + ", ".join(
                    f"{item['path']}({item['reason']})" for item in tamper_findings
                )
            )
            return res

        changed, change_reason = _has_meaningful_worktree_change(
            cwd, baseline, ignore_prefixes=ignore_prefixes
        )
        res["change_detected"] = changed
        res["change_reason"] = change_reason

        try:
            run = run_sandboxed_command(exec_argv, cwd=cwd, timeout_s=a.timeout_s)
        except ValueError as exc:
            res["passed"] = False
            res["owned"] = False
            res["observed"] = f"COMMAND_ERROR: {exc}"
            return res

        res["command_executed"] = True
        res["exit_code"] = run["exit_code"]
        res["timed_out"] = run["timed_out"]
        res["duration_s"] = run["duration_s"]
        res["stdout"] = run["stdout"]
        res["stderr"] = run["stderr"]

        if run["timed_out"]:
            res["passed"] = False
            res["owned"] = False
            res["observed"] = (
                f"command timed out after "
                f"{a.timeout_s or DEFAULT_COMMAND_TIMEOUT_S}s "
                "(process tree terminated)"
            )
        elif run["exit_code"] != 0:
            res["passed"] = False
            res["owned"] = False
            tail = (run["stderr"] or run["stdout"]).strip().splitlines()[-3:]
            snippet = " | ".join(line.strip() for line in tail if line.strip())[:300]
            res["observed"] = (
                f"command exited {run['exit_code']}"
                + (f": {snippet}" if snippet else "")
            )
        else:
            res["passed"] = True
            res["owned"] = bool(changed)
            if changed:
                res["observed"] = (
                    f"command exited 0 (owned=True, {change_reason}, "
                    f"{run['duration_s']}s)"
                )
            else:
                res["observed"] = (
                    "command exited 0, but no non-bookkeeping code change or "
                    "commit was observed relative to baseline (owned=False)"
                )
    else:
        res["observed"] = f"unknown assertion kind: {a.kind}"
    return res


def check_all(
    cwd: str,
    assertions: Iterable[ArtifactAssertion],
    baseline: dict | None = None,
    ignore_prefixes: Iterable[str] = (),
) -> list[dict]:
    return [
        check_one(cwd, a, baseline, ignore_prefixes=ignore_prefixes)
        for a in assertions
    ]


# --------------------------------------------------------------------------- #
# side effects
# --------------------------------------------------------------------------- #
def side_effects(
    cwd: str,
    baseline: dict | None,
    allowed_paths: Iterable[str] = (),
    allowed_prefixes: Iterable[str] = (),
    *,
    check_local: bool = True,
) -> list[dict]:
    """Changes outside this project that the attempt was not allowed to make."""
    if not baseline:
        return []
    allowed = {str(Path(cwd) / p) for p in allowed_paths}
    prefixes = _normalize_prefixes(
        (*(baseline.get("ignore_prefixes") or ()), *allowed_prefixes)
    )
    violations: list[dict] = []
    for repo, before in (baseline.get("siblings") or {}).items():
        after = repo_fingerprint(repo, ignore_prefixes=prefixes)
        if before == after:
            continue
        violations.append({
            "type": "cross_project_change", "repo": repo,
            "before": before, "after": after,
        })
    if not check_local:
        return violations
    here_before = {"head": baseline.get("head"), "status": baseline.get("status", "")}
    here_after = repo_fingerprint(cwd, ignore_prefixes=prefixes)
    if (here_before["head"] != here_after.get("head")
            or here_before["status"] != here_after.get("status", "")):
        status_now = set(here_after.get("status", "").splitlines())
        status_before = set(here_before["status"].splitlines())
        extra = [ln for ln in (status_now - status_before) if ln.strip()]
        if allowed:
            extra = [ln for ln in extra
                     if str(Path(cwd) / _porcelain_path(ln)) not in allowed]
        if prefixes:
            extra = [ln for ln in extra
                     if not any(_porcelain_path(ln).replace("\\", "/").startswith(p)
                                for p in prefixes)]
        if extra:
            violations.append({
                "type": "undeclared_local_change", "cwd": cwd,
                "entries": extra[:20],
            })
    return violations


# --------------------------------------------------------------------------- #
# verdict
# --------------------------------------------------------------------------- #
def verdict_for(
    state: TaskState,
    state_known: bool,
    results: list[dict],
    violations: list[dict] | None = None,
) -> Verdict:
    """Acceptance rule shared by every adapter.

    ``VERIFIED`` needs *positive, attempt-owned* evidence.  ``owned`` is set
    only by ``file_exists`` / ``file_contains`` (target changed relative to
    baseline), ``git_commit`` (new commit appeared), and ``command_exit_zero``
    (exit code 0 *and* non-bookkeeping code changes or a new commit with file
    diffs relative to baseline).  State assertions (``path_absent``,
    ``git_clean``, ``git_branch``) never set ``owned`` and degrade to
    ``INCONCLUSIVE``.
    """
    if violations:
        return Verdict.REJECTED
    if not state_known:
        return Verdict.INCONCLUSIVE
    if state in (TaskState.FAILED, TaskState.CANCELLED, TaskState.LOST):
        return Verdict.REJECTED
    if state is not TaskState.SUCCEEDED:
        return Verdict.PENDING
    if not results:
        return Verdict.INCONCLUSIVE
    if not all(r["passed"] for r in results):
        return Verdict.REJECTED
    if not any(r.get("owned") for r in results):
        return Verdict.INCONCLUSIVE
    return Verdict.VERIFIED


__all__ = [
    "DEFAULT_COMMAND_TIMEOUT_S",
    "DEFAULT_IMMUTABLE_TEST_ANCHORS",
    "MAX_COMMAND_OUTPUT_CHARS",
    "MAX_COMMAND_TIMEOUT_S",
    "capture_baseline",
    "capture_immutable_snapshots",
    "check_all",
    "check_immutable_paths",
    "check_one",
    "normalize_workspace_rel_path",
    "repo_fingerprint",
    "run_sandboxed_command",
    "sanitized_command_env",
    "sibling_repos",
    "side_effects",
    "validate_command_argv",
    "verdict_for",
    "worktree_fingerprint",
]
