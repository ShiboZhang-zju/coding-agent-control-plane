"""Artifact-based acceptance with provenance.

The first PoC version was wrong in a way that mattered: it only asked "does the
file exist", so a task that wrote into *another* project could still be marked
`verified` (see evidence/jobs/T10-summary.json, B1). Acceptance now requires:

  1. a **baseline captured before dispatch** (git HEAD/status + hash of every
     declared target + fingerprint of every sibling repository);
  2. **ownership**: the asserted artifact must be new or changed relative to the
     baseline, or the asserted commit must be reachable in `baseline..HEAD`;
  3. **no unauthorised cross-project side effects**: if any sibling repository
     changed during the attempt, the verdict is `rejected` no matter what the
     assertions say.

Rationale stays the same as before: the worker's own terminal state is not an
acceptance signal (a shell job that exits 3 is still reported `done`).
"""
from __future__ import annotations

import hashlib
import os
import signal
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Iterable, Mapping, Sequence

from adapters.base import ArtifactAssertion, TaskState, Verdict
__import__("sys").path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent.parent))  # repo root on path
import winproc  # noqa: E402  (hidden console children)


# --------------------------------------------------------------------------- #
# behavioral verifier constants (Phase 3 / P1-1)
# --------------------------------------------------------------------------- #
DEFAULT_COMMAND_TIMEOUT_S = 120
MAX_COMMAND_TIMEOUT_S = 600
MAX_COMMAND_OUTPUT_CHARS = 4000

#: Test configuration anchors locked by default for behavioral assertions unless
#: explicitly authorized by the task.
DEFAULT_IMMUTABLE_TEST_ANCHORS = (
    "pytest.ini",
    "conftest.py",
    "pyproject.toml",
    "setup.cfg",
)

#: Directories excluded from recursive hashing/scanning (VCS, caches, venvs).
_IGNORED_SCAN_DIRS = frozenset({
    ".git", ".codebuddy", ".venv", "venv", "__pycache__",
    ".pytest_cache", "node_modules", ".mypy_cache", ".ruff_cache",
})

#: Ephemeral / bookkeeping path prefixes that do not count as meaningful
#: attempt-owned code changes.
_EPHEMERAL_PREFIXES = (
    ".codebuddy/",
    ".pytest_cache/",
    "__pycache__/",
    ".mypy_cache/",
    ".ruff_cache/",
)

_ALLOWED_DIRECT_RUNNERS = frozenset({"pytest", "pytest.exe"})
_ALLOWED_PYTHON_EXES = frozenset({"python", "python3", "python.exe", "python3.exe"})
_ALLOWED_PYTHON_MODULES = frozenset({"pytest", "unittest"})
_FORBIDDEN_PYTEST_FLAGS = frozenset({
    "-c", "--config-file", "--confcutdir", "--rootdir",
    "-o", "--override-ini",
})

#: Minimal allowlisted environment keys required to run Python test runners on
#: Windows and POSIX without leaking secrets or external model credentials.
_ALLOWED_ENV_KEYS = frozenset({
    "PATH", "PATHEXT", "SYSTEMROOT", "COMSPEC", "WINDIR", "SYSTEMDRIVE", "OS",
    "TEMP", "TMP", "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
    "PYTHONPATH", "LANG", "LC_ALL", "LC_CTYPE",
    "PYTHONIOENCODING", "PYTHONUTF8", "VIRTUAL_ENV",
})
_SECRET_ENV_SUBSTRINGS = (
    "KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL",
    "AUTH", "COOKIE", "OPENAI", "ANTHROPIC", "GEMINI", "LD_MODEL_",
)


# --------------------------------------------------------------------------- #
# git / hashing helpers
# --------------------------------------------------------------------------- #
def _git(cwd: str, *args: str, strip_leading: bool = True) -> tuple[int, str]:
    try:
        p = winproc.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=25)
        raw = p.stdout or p.stderr or ""
        return p.returncode, (raw.strip() if strip_leading else raw.rstrip("\r\n"))
    except Exception as exc:  # noqa: BLE001
        return 1, f"{type(exc).__name__}: {exc}"


def _porcelain_path(line: str) -> str:
    """Extract repo-relative path from one ``git status --porcelain`` line.

    Porcelain v1 lines are ``XY <path>`` (3-char prefix). If a previously stored
    baseline string had its leading space stripped (``M <path>``), still parse
    the path safely instead of slicing off its first character.
    """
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


def repo_fingerprint(path: str, ignore_prefixes: Iterable[str] = (".codebuddy/",)) -> dict:
    """(HEAD, status) of a git repo, or {'git': False} when it is not one.

    Worker bookkeeping (`.codebuddy/`, where worktrees live) is filtered out: an
    agent job creating a worktree in repo-b must not look like repo-a reached
    into repo-b (T11 first run produced exactly that false positive).
    """
    if not path or not Path(path).exists():
        return {"git": False, "exists": False}
    rc, head = _git(path, "rev-parse", "HEAD")
    if rc != 0:
        return {"git": False, "exists": True}
    _, status = _git(path, "status", "--porcelain", strip_leading=False)
    kept = []
    for line in status.splitlines():
        if not line.strip():
            continue
        rel = _porcelain_path(line).replace("\\", "/")
        if any(rel.startswith(p) for p in ignore_prefixes):
            continue
        kept.append(line)
    return {"git": True, "exists": True, "head": head.strip(), "status": "\n".join(kept)}


def worktree_fingerprint(root: str) -> dict | None:
    """Exact, read-only snapshot of a worktree's code state.

    ``{"head": <HEAD sha>, "entries": [[xy, path, blob_sha | None], ...]}``
    where entries are every uncommitted path git reports (untracked files
    listed individually, ignored files excluded) with the blob id their
    current content would have (``None`` for deletions).  Nothing is written
    to the object store.  Used to pin the state that acceptance actually
    verified, so a later handoff can prove it hands over exactly that state.
    Returns None when ``root`` is not a readable git worktree.
    """
    if not root or not Path(root).is_dir():
        return None
    rc, head = _git(root, "rev-parse", "HEAD")
    if rc != 0:
        return None
    try:
        proc = winproc.run(
            ["git", "-C", root, "status", "--porcelain=v1", "-z",
             "--untracked-files=all"],
            capture_output=True, text=False, timeout=30)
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
            i += 1  # the rename/copy source path follows; the new path is tracked
        raw.append((xy, path))
    existing = [path for _, path in raw if (Path(root) / path).is_file()]
    shas: dict[str, str] = {}
    if existing:
        try:
            hashed = winproc.run(
                ["git", "-C", root, "hash-object", "--stdin-paths"],
                input="\n".join(existing) + "\n", capture_output=True,
                text=True, encoding="utf-8", timeout=60)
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


def sibling_repos(cwd: str, exclude: Iterable[str] = ()) -> dict[str, dict]:
    """Every git repo next to `cwd` (same parent directory)."""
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
        out[str(child)] = repo_fingerprint(str(child))
    return out


def _is_ephemeral_rel_path(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm:
        return False
    if any(norm.startswith(prefix) for prefix in _EPHEMERAL_PREFIXES):
        return True
    parts = PurePosixPath(norm).parts
    if any(part in _IGNORED_SCAN_DIRS for part in parts):
        return True
    return norm.endswith(".pyc") or norm.endswith(".pyo")


def normalize_workspace_rel_path(raw: str, *, field: str = "path",
                                 cwd: str | Path | None = None) -> str:
    """Validate and normalize a workspace-relative POSIX path (fail-closed)."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{field} must be a non-empty string")
    if "\x00" in raw:
        raise ValueError(f"{field} must not contain NUL bytes")
    text = raw.strip()
    posix_raw = text.replace("\\", "/")
    p_posix = PurePosixPath(posix_raw)
    if p_posix.is_absolute() or PureWindowsPath(text).is_absolute():
        raise ValueError(f"{field} must be workspace-relative: {raw!r}")
    if ".." in p_posix.parts:
        raise ValueError(f"{field} must not escape workspace: {raw!r}")
    norm = p_posix.as_posix()
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.rstrip("/") or "."
    if cwd is not None:
        root = Path(cwd).resolve()
        candidate = (root / norm).resolve()
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise ValueError(
                f"{field} resolves outside workspace {root}: {raw!r}") from exc
    return norm


def _validate_arg_path_safety(arg: str, *, cwd: str | Path | None = None,
                              field: str = "argv") -> None:
    if "\x00" in arg:
        raise ValueError(f"{field} argument contains NUL byte")
    file_part = arg.split("::", 1)[0].strip()
    if not file_part:
        return
    posix_raw = file_part.replace("\\", "/")
    p_posix = PurePosixPath(posix_raw)
    if p_posix.is_absolute() or PureWindowsPath(file_part).is_absolute():
        raise ValueError(
            f"{field} argument must not use an absolute path: {arg!r}")
    if ".." in p_posix.parts:
        raise ValueError(
            f"{field} argument must not traverse outside workspace: {arg!r}")
    if cwd is not None:
        root = Path(cwd).resolve()
        candidate = (root / file_part).resolve()
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise ValueError(
                f"{field} path resolves outside workspace {root}: {arg!r}") from exc


def validate_command_argv(argv: Any, *, cwd: str | Path | None = None) -> list[str]:
    """Validate a structured behavioral test argv against the deterministic allowlist.

    Only controlled test runners (``pytest`` / ``python -m pytest`` /
    ``python -m unittest``) are accepted. Arbitrary code execution such as
    ``python -c``, shell wrappers, pytest config-bypass flags, and path
    arguments escaping the worktree are rejected fail-closed.
    """
    if isinstance(argv, (str, bytes)) or not isinstance(argv, Sequence):
        raise ValueError("command_exit_zero argv must be a non-empty list of strings")
    items = list(argv)
    if not items:
        raise ValueError("command_exit_zero argv must not be empty")
    cleaned: list[str] = []
    for idx, raw in enumerate(items):
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError(f"argv[{idx}] must be a non-empty string")
        if "\x00" in raw:
            raise ValueError(f"argv[{idx}] must not contain NUL bytes")
        cleaned.append(raw.strip())

    exe = cleaned[0]
    exe_has_sep = ("/" in exe) or ("\\" in exe)
    exe_name = Path(exe).name.lower()
    is_current_python = False
    if exe_has_sep:
        try:
            is_current_python = (
                Path(exe).resolve() == Path(sys.executable).resolve()
                and exe_name in _ALLOWED_PYTHON_EXES
            )
        except OSError:
            is_current_python = False
        if not is_current_python:
            raise ValueError(
                f"command_exit_zero executable path is not allowlisted: {exe!r}")

    if exe_name in _ALLOWED_DIRECT_RUNNERS and not exe_has_sep:
        runner_kind = "pytest"
        runner_args = cleaned[1:]
        exec_argv = [sys.executable, "-m", "pytest", *runner_args]
    elif exe_name in _ALLOWED_PYTHON_EXES or is_current_python:
        if len(cleaned) < 3 or cleaned[1] != "-m":
            raise ValueError(
                "python runner requires '-m <allowlisted_module>' "
                "(direct scripts and '-c' code execution are forbidden)")
        module = cleaned[2]
        if module not in _ALLOWED_PYTHON_MODULES:
            raise ValueError(
                f"python module {module!r} is not allowlisted; allowed: "
                + ", ".join(sorted(_ALLOWED_PYTHON_MODULES)))
        runner_kind = module
        runner_args = cleaned[3:]
        exec_argv = [sys.executable, "-m", module, *runner_args]
    else:
        raise ValueError(
            f"command_exit_zero runner {exe!r} is not allowlisted")

    skip_path_check_next = False
    expect_plugin_next = False
    expect_path_next = False
    for idx, arg in enumerate(runner_args):
        if expect_plugin_next:
            expect_plugin_next = False
            if not arg.startswith("no:"):
                raise ValueError(
                    f"pytest plugin loading is forbidden (only '-p no:...' allowed): {arg!r}")
            continue
        if expect_path_next:
            expect_path_next = False
            _validate_arg_path_safety(arg, cwd=cwd, field=f"argv[{idx}]")
            continue
        if skip_path_check_next:
            skip_path_check_next = False
            if ".." in PurePosixPath(arg.replace("\\", "/")).parts:
                raise ValueError(f"argv[{idx}] must not contain '..': {arg!r}")
            continue

        if arg.startswith("-"):
            flag, has_eq, val = arg.partition("=")
            if runner_kind == "pytest":
                if flag in _FORBIDDEN_PYTEST_FLAGS:
                    raise ValueError(
                        f"pytest flag {flag!r} is forbidden by anti-tamper policy")
                if flag in ("-p", "--plugins"):
                    if has_eq:
                        if not val.startswith("no:"):
                            raise ValueError(
                                f"pytest plugin loading is forbidden: {arg!r}")
                    else:
                        expect_plugin_next = True
                    continue
                if flag == "--basetemp":
                    if has_eq:
                        _validate_arg_path_safety(val, cwd=cwd, field="--basetemp")
                    else:
                        expect_path_next = True
                    continue
                if flag in ("-k", "-m") and not has_eq:
                    skip_path_check_next = True
                    continue
            elif runner_kind == "unittest":
                if flag in ("-s", "--start-directory", "-t", "--top-level-directory"):
                    if has_eq:
                        _validate_arg_path_safety(val, cwd=cwd, field=flag)
                    else:
                        expect_path_next = True
                    continue
                if flag in ("-k", "-p", "--pattern") and not has_eq:
                    skip_path_check_next = True
                    continue
            if has_eq:
                _validate_arg_path_safety(val, cwd=cwd, field=flag)
            continue

        _validate_arg_path_safety(arg, cwd=cwd, field=f"argv[{idx}]")

    if expect_plugin_next or expect_path_next:
        raise ValueError("command_exit_zero argv has a dangling option flag")
    return exec_argv


def sanitized_command_env(
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build a minimal allowlisted environment for behavioral test execution.

    Strips all variables outside ``_ALLOWED_ENV_KEYS`` and explicitly removes
    any variable whose name contains secret/credential substrings.
    """
    source = os.environ if base_env is None else base_env
    clean: dict[str, str] = {}
    for key, value in source.items():
        upper = key.upper()
        if upper not in _ALLOWED_ENV_KEYS:
            continue
        if any(token in upper for token in _SECRET_ENV_SUBSTRINGS):
            continue
        clean[key] = value
    clean["PYTHONDONTWRITEBYTECODE"] = "1"
    return clean


def _truncate_output(raw: bytes | str | None, limit: int = MAX_COMMAND_OUTPUT_CHARS) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", errors="replace")
    else:
        text = str(raw)
    if len(text) <= limit:
        return text
    head = limit // 2
    tail = limit - head - 24
    return text[:head] + "\n...[truncated]...\n" + text[-max(tail, 0):]


def _kill_process_tree(proc: subprocess.Popen) -> None:
    """Terminate a child process and all its descendants across Windows and POSIX."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            winproc.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                text=False,
                timeout=15,
            )
        except Exception:  # noqa: BLE001 - best-effort tree kill
            pass
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
    else:
        try:
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, signal.SIGKILL)
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass


def run_sandboxed_command(
    exec_argv: Sequence[str],
    *,
    cwd: str | Path,
    timeout_s: int | float | None = None,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Run a validated behavioral test command in a locked worktree with tree timeout."""
    cwd_path = Path(cwd).resolve()
    if not cwd_path.is_dir():
        raise ValueError(f"verification cwd is not a directory: {cwd_path}")
    timeout = (DEFAULT_COMMAND_TIMEOUT_S if timeout_s is None
               else float(timeout_s))
    if timeout <= 0 or timeout > MAX_COMMAND_TIMEOUT_S:
        raise ValueError(
            f"command timeout_s must be in (0, {MAX_COMMAND_TIMEOUT_S}], got {timeout}")

    env = sanitized_command_env(base_env)
    popen_kwargs: dict[str, Any] = {
        "cwd": str(cwd_path),
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "close_fds": True,
        "shell": False,
    }
    if os.name == "nt":
        popen_kwargs.update(winproc._hidden_kwargs())
    else:
        popen_kwargs["start_new_session"] = True

    started = time.monotonic()
    proc = subprocess.Popen(list(exec_argv), **popen_kwargs)
    timed_out = False
    stdout_raw: bytes = b""
    stderr_raw: bytes = b""
    exit_code: int | None = None
    try:
        stdout_raw, stderr_raw = proc.communicate(timeout=timeout)
        exit_code = proc.returncode
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        stdout_raw = exc.output if isinstance(exc.output, bytes) else b""
        stderr_raw = exc.stderr if isinstance(exc.stderr, bytes) else b""
        _kill_process_tree(proc)
        try:
            out_tail, err_tail = proc.communicate(timeout=5)
            stdout_raw = stdout_raw or out_tail or b""
            stderr_raw = stderr_raw or err_tail or b""
        except Exception:  # noqa: BLE001 - ensure handles do not leak
            for stream in (proc.stdout, proc.stderr):
                try:
                    if stream is not None:
                        stream.close()
                except Exception:  # noqa: BLE001
                    pass
            try:
                proc.wait(timeout=5)
            except Exception:  # noqa: BLE001
                pass
    duration_s = round(time.monotonic() - started, 3)
    return {
        "exit_code": exit_code,
        "timed_out": timed_out,
        "duration_s": duration_s,
        "stdout": _truncate_output(stdout_raw),
        "stderr": _truncate_output(stderr_raw),
    }


def _scan_dir_hashes(root: Path, rel_dir: str) -> dict[str, str]:
    """Deterministic {repo_rel_posix: sha256} map for all files under a directory."""
    target_dir = (root / rel_dir).resolve()
    if not target_dir.is_dir():
        return {}
    out: dict[str, str] = {}
    for current, dirnames, filenames in os.walk(target_dir):
        dirnames[:] = sorted(d for d in dirnames if d not in _IGNORED_SCAN_DIRS)
        for fname in sorted(filenames):
            if fname.endswith((".pyc", ".pyo")):
                continue
            fpath = Path(current) / fname
            try:
                rel = fpath.resolve().relative_to(root).as_posix()
            except ValueError:
                continue
            digest = _sha256(fpath)
            if digest is not None:
                out[rel] = digest
    return out


def _scan_conftest_files(root: Path) -> dict[str, str]:
    """Find and hash every conftest.py in the workspace (excluding ignored dirs)."""
    out: dict[str, str] = {}
    if not root.is_dir():
        return out
    for current, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _IGNORED_SCAN_DIRS)
        if "conftest.py" in filenames:
            fpath = Path(current) / "conftest.py"
            try:
                rel = fpath.resolve().relative_to(root).as_posix()
            except ValueError:
                continue
            digest = _sha256(fpath)
            if digest is not None:
                out[rel] = digest
    return out


def capture_immutable_snapshots(
    cwd: str | Path,
    assertions: Iterable[ArtifactAssertion],
) -> dict[str, Any]:
    """Freeze content hashes for declared immutable_paths and default test anchors."""
    root = Path(cwd).resolve()
    paths: dict[str, str | None] = {}
    dirs: dict[str, dict[str, str]] = {}

    for a in assertions:
        for raw in a.immutable_paths or ():
            rel = normalize_workspace_rel_path(raw, field="immutable_paths", cwd=root)
            full = (root / rel).resolve()
            if full.is_dir():
                dirs[rel] = _scan_dir_hashes(root, rel)
            elif full.is_file():
                paths[rel] = _sha256(full)
            else:
                paths[rel] = None

    anchors: dict[str, str | None] = {}
    for anchor in DEFAULT_IMMUTABLE_TEST_ANCHORS:
        full = (root / anchor).resolve()
        try:
            full.relative_to(root)
        except ValueError:
            anchors[anchor] = None
            continue
        anchors[anchor] = _sha256(full) if full.is_file() else None

    return {
        "paths": paths,
        "dirs": dirs,
        "anchors": anchors,
        "conftest_files": _scan_conftest_files(root),
    }


def check_immutable_paths(
    cwd: str | Path,
    assertion: ArtifactAssertion,
    baseline: Mapping[str, Any] | None,
) -> list[dict[str, str]]:
    """Verify no immutable test file or default test config anchor was tampered with."""
    root = Path(cwd).resolve()
    snap = (baseline or {}).get("immutable_snapshots")
    declared = list(assertion.immutable_paths or ())
    if not isinstance(snap, Mapping):
        if declared:
            return [{"path": str(p), "reason": "missing_baseline_snapshot"}
                    for p in declared]
        return []

    findings: list[dict[str, str]] = []
    seen_keys: set[tuple[str, str]] = set()

    def _record(path: str, reason: str) -> None:
        key = (path, reason)
        if key not in seen_keys:
            seen_keys.add(key)
            findings.append({"path": path, "reason": reason})

    snap_paths = snap.get("paths") or {}
    snap_dirs = snap.get("dirs") or {}
    for raw in declared:
        try:
            rel = normalize_workspace_rel_path(raw, field="immutable_paths", cwd=root)
        except ValueError:
            _record(str(raw), "path_escaped_workspace")
            continue
        if rel in snap_dirs:
            expected_map = snap_dirs[rel] or {}
            actual_map = _scan_dir_hashes(root, rel)
            for p, exp_hash in expected_map.items():
                if p not in actual_map:
                    _record(p, "deleted")
                elif actual_map[p] != exp_hash:
                    _record(p, "modified")
            for p in actual_map:
                if p not in expected_map:
                    _record(p, "created_unauthorized")
        elif rel in snap_paths:
            expected_hash = snap_paths[rel]
            full = (root / rel).resolve()
            actual_hash = _sha256(full) if full.is_file() else None
            if expected_hash is None and actual_hash is not None:
                _record(rel, "created_unauthorized")
            elif expected_hash is not None and actual_hash is None:
                _record(rel, "deleted")
            elif actual_hash != expected_hash:
                _record(rel, "modified")
        else:
            _record(rel, "missing_baseline_snapshot")

    if not assertion.allow_config_edits:
        authorized = {
            normalize_workspace_rel_path(p, field="authorized_config_paths")
            for p in (assertion.authorized_config_paths or ())
        }
        snap_anchors = snap.get("anchors") or {}
        for anchor in DEFAULT_IMMUTABLE_TEST_ANCHORS:
            if anchor in authorized:
                continue
            if anchor not in snap_anchors:
                continue
            expected_hash = snap_anchors[anchor]
            full = (root / anchor).resolve()
            try:
                full.relative_to(root)
            except ValueError:
                _record(anchor, "path_escaped_workspace")
                continue
            actual_hash = _sha256(full) if full.is_file() else None
            if expected_hash is None and actual_hash is not None:
                _record(anchor, "created_unauthorized")
            elif expected_hash is not None and actual_hash is None:
                _record(anchor, "deleted")
            elif actual_hash != expected_hash:
                _record(anchor, "modified")

        snap_conftests = snap.get("conftest_files") or {}
        actual_conftests = _scan_conftest_files(root)
        for rel, exp_hash in snap_conftests.items():
            if rel in authorized:
                continue
            if rel not in actual_conftests:
                _record(rel, "deleted")
            elif actual_conftests[rel] != exp_hash:
                _record(rel, "modified")
        for rel in actual_conftests:
            if rel in authorized:
                continue
            if rel not in snap_conftests:
                _record(rel, "created_unauthorized")

    return findings


def _filter_worktree_entries(entries: Iterable[Sequence[Any]]) -> list[list[Any]]:
    out: list[list[Any]] = []
    for item in entries or ():
        if len(item) < 3:
            continue
        rel = str(item[1]).replace("\\", "/")
        if _is_ephemeral_rel_path(rel):
            continue
        out.append([item[0], rel, item[2]])
    out.sort()
    return out


def _has_meaningful_worktree_change(
    cwd: str,
    baseline: Mapping[str, Any] | None,
) -> tuple[bool, str]:
    """Return ``(True, reason)`` iff non-bookkeeping code changed since baseline.

    Must be evaluated *before* running the behavioral command so ephemeral test
    caches cannot masquerade as attempt-owned changes.
    """
    if not baseline:
        return False, "no_baseline"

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
                    if ln.strip() and not _is_ephemeral_rel_path(ln.strip())
                ]
                if changed_files:
                    return True, f"new_commit_with_changes:{len(changed_files)}"
        now_entries = _filter_worktree_entries(fp_now.get("entries") or ())
        base_fp = baseline.get("worktree_fingerprint")
        if isinstance(base_fp, Mapping):
            base_entries = _filter_worktree_entries(base_fp.get("entries") or ())
            if now_entries != base_entries:
                return True, "working_tree_changed"
            return False, "no_non_bookkeeping_change"
        base_status = {
            ln for ln in str(baseline.get("status") or "").splitlines()
            if ln.strip() and not _is_ephemeral_rel_path(ln[3:].strip())
        }
        now_status = {
            f"{xy} {rel}" for xy, rel, _ in now_entries
        }
        if now_status != base_status:
            return True, "working_tree_status_changed"
        return False, "no_non_bookkeeping_change"

    # Non-git workspace fallback
    base_non_git = baseline.get("non_git_fingerprint")
    if isinstance(base_non_git, Mapping):
        now_non_git = _scan_dir_hashes(Path(cwd).resolve(), ".")
        if now_non_git != dict(base_non_git):
            return True, "directory_changed"
    return False, "no_non_bookkeeping_change"


def capture_baseline(cwd: str, assertions: Iterable[ArtifactAssertion]) -> dict:
    """Snapshot everything acceptance later needs to prove provenance."""
    assertion_list = list(assertions)
    targets: dict[str, str | None] = {}
    needs_behavioral = False
    for a in assertion_list:
        if a.kind in ("file_exists", "file_contains"):
            p = Path(cwd) / a.target
            targets[a.target] = _sha256(p) if p.is_file() else None
        if a.kind == "command_exit_zero" or a.immutable_paths:
            needs_behavioral = True
    fp = repo_fingerprint(cwd)
    out: dict[str, Any] = {
        "captured_at": time.time(),
        "cwd": cwd,
        "head": fp.get("head"),
        "status": fp.get("status", ""),
        "targets": targets,
        "siblings": sibling_repos(cwd),
    }
    if needs_behavioral and cwd and Path(cwd).is_dir():
        wt_fp = worktree_fingerprint(cwd)
        if wt_fp is not None:
            out["worktree_fingerprint"] = {
                "head": wt_fp["head"],
                "entries": _filter_worktree_entries(wt_fp["entries"]),
            }
        else:
            out["non_git_fingerprint"] = _scan_dir_hashes(Path(cwd).resolve(), ".")
        out["immutable_snapshots"] = capture_immutable_snapshots(cwd, assertion_list)
    return out


# --------------------------------------------------------------------------- #
# assertions
# --------------------------------------------------------------------------- #
def check_one(cwd: str, a: ArtifactAssertion, baseline: dict | None = None) -> dict:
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
            res.update(passed=changed, owned=changed,
                       observed="changed since baseline" if changed
                       else "pre-existing and unchanged (not produced by this attempt)")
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
            res["observed"] = (f"contains value={has_text}, changed_since_baseline={owned}")
    elif a.kind == "git_commit":
        base_head = baseline.get("head")
        rc, ahead = _git(cwd, "log", "--oneline", f"{base_head}..HEAD") if base_head else (1, "")
        rc2, log_all = _git(cwd, "log", "--oneline", "-15")
        found_ahead = rc == 0 and (a.value or "") in ahead
        res["passed"] = found_ahead
        res["owned"] = found_ahead
        res["observed"] = (f"commits since baseline: {ahead.splitlines()[:3]}" if ahead
                          else f"no new commit (head log: {log_all.splitlines()[:2]})")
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
        # 1. Validate command allowlist & workspace-relative argument boundaries.
        try:
            exec_argv = validate_command_argv(a.argv, cwd=cwd)
        except ValueError as exc:
            res["passed"] = False
            res["owned"] = False
            res["observed"] = f"COMMAND_REJECTED: {exc}"
            return res

        # 2. Pre-execution anti-tamper verification (never execute on tamper).
        tamper_findings = check_immutable_paths(cwd, a, baseline)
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
                + ", ".join(f"{item['path']}({item['reason']})"
                            for item in tamper_findings)
            )
            return res

        # 3. Evaluate worktree code delta BEFORE running tests so test caches
        #    cannot look like attempt-owned changes.
        changed, change_reason = _has_meaningful_worktree_change(cwd, baseline)
        res["change_detected"] = changed
        res["change_reason"] = change_reason

        # 4. Run sandboxed command with minimal env and process-tree timeout.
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


def check_all(cwd: str, assertions: Iterable[ArtifactAssertion],
              baseline: dict | None = None) -> list[dict]:
    return [check_one(cwd, a, baseline) for a in assertions]


# --------------------------------------------------------------------------- #
# side effects
# --------------------------------------------------------------------------- #
def side_effects(cwd: str, baseline: dict | None,
                 allowed_paths: Iterable[str] = (),
                 allowed_prefixes: Iterable[str] = (),
                 *, check_local: bool = True) -> list[dict]:
    """Changes outside this project that the attempt was not allowed to make."""
    if not baseline:
        return []
    allowed = {str(Path(cwd) / p) for p in allowed_paths}
    prefixes = tuple(allowed_prefixes)
    violations: list[dict] = []
    for repo, before in (baseline.get("siblings") or {}).items():
        after = repo_fingerprint(repo)
        if before == after:
            continue
        violations.append({"type": "cross_project_change", "repo": repo,
                           "before": before, "after": after})
    if not check_local:
        return violations
    here_before = {"head": baseline.get("head"), "status": baseline.get("status", "")}
    here_after = repo_fingerprint(cwd)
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
            violations.append({"type": "undeclared_local_change", "cwd": cwd,
                               "entries": extra[:20]})
    return violations


# --------------------------------------------------------------------------- #
# verdict
# --------------------------------------------------------------------------- #
def verdict_for(state: TaskState, state_known: bool, results: list[dict],
                violations: list[dict] | None = None) -> Verdict:
    """Acceptance rule shared by every adapter.

    ``VERIFIED`` needs *positive, attempt-owned* evidence.  An assertion set made
    only of negative kinds (``path_absent``, ``git_clean``) is satisfied by an
    attempt that did nothing at all — "the file I was told not to create does not
    exist" is true before the attempt starts.  Such a result is not a pass: it is
    ``INCONCLUSIVE``, the same treatment as declaring no assertions, because
    neither one can distinguish "did the work" from "did nothing".

    ``owned`` is set only by the kinds that can prove production:
    ``file_exists`` / ``file_contains`` (the target changed relative to the
    baseline), ``git_commit`` (a new commit appeared), and
    ``command_exit_zero`` (exit code 0 *and* non-bookkeeping code changes or a
    new commit with file diffs relative to the baseline; a no-op attempt facing
    an already-passing test suite yields ``owned=False`` -> ``INCONCLUSIVE``).
    ``path_absent``, ``git_clean`` and ``git_branch`` are *state* assertions:
    they describe how the tree looks, not that this attempt produced anything,
    so they never set ``owned``.  An assertion set made only of those therefore
    degrades to ``INCONCLUSIVE`` — conservatively correct, because "HEAD is on
    branch X" and "the tree is clean" are equally true of a tree nobody touched.

    Note the scope of what this proves: ``owned=True`` means *the declared
    artifact changed relative to the baseline in a way attributable to this
    attempt*.  It does not prove the natural-language objective is satisfied —
    that depends on whether the declared assertions cover it.
    """
    if violations:
        # an attempt that touched another project can never be accepted,
        # even if every declared artifact assertion passed
        return Verdict.REJECTED
    if not state_known:
        return Verdict.INCONCLUSIVE
    if state in (TaskState.FAILED, TaskState.CANCELLED, TaskState.LOST):
        return Verdict.REJECTED
    if state is not TaskState.SUCCEEDED:
        return Verdict.PENDING
    if not results:
        return Verdict.INCONCLUSIVE      # "file exists" is not "task passed"
    if not all(r["passed"] for r in results):
        return Verdict.REJECTED
    if not any(r.get("owned") for r in results):
        # every assertion was a negative one: nothing proves the attempt
        # produced anything, so this is not acceptance.
        return Verdict.INCONCLUSIVE
    return Verdict.VERIFIED
