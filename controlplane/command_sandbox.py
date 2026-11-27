"""Sandboxed behavioral verification command execution (stdlib-only, fail-closed).

Extracted from :mod:`controlplane.verify` in Phase 4A to keep subprocess
isolation, allowlist validation, environment stripping, and cross-platform
process-tree timeout cleanup cohesive and auditable.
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

from adapters.base import ArtifactAssertion

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import winproc  # noqa: E402  (hidden console children)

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

#: Vendor-neutral VCS/cache directories excluded from recursive scanning.
_IGNORED_SCAN_DIRS = frozenset({
    ".git", ".venv", "venv", "__pycache__",
    ".pytest_cache", "node_modules", ".mypy_cache", ".ruff_cache",
})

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


def normalize_workspace_rel_path(
    raw: str, *, field: str = "path", cwd: str | Path | None = None
) -> str:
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
                f"{field} resolves outside workspace {root}: {raw!r}"
            ) from exc
    return norm


def _validate_arg_path_safety(
    arg: str, *, cwd: str | Path | None = None, field: str = "argv"
) -> None:
    if "\x00" in arg:
        raise ValueError(f"{field} argument contains NUL byte")
    file_part = arg.split("::", 1)[0].strip()
    if not file_part:
        return
    posix_raw = file_part.replace("\\", "/")
    p_posix = PurePosixPath(posix_raw)
    if p_posix.is_absolute() or PureWindowsPath(file_part).is_absolute():
        raise ValueError(
            f"{field} argument must not use an absolute path: {arg!r}"
        )
    if ".." in p_posix.parts:
        raise ValueError(
            f"{field} argument must not traverse outside workspace: {arg!r}"
        )
    if cwd is not None:
        root = Path(cwd).resolve()
        candidate = (root / file_part).resolve()
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise ValueError(
                f"{field} path resolves outside workspace {root}: {arg!r}"
            ) from exc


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
                f"command_exit_zero executable path is not allowlisted: {exe!r}"
            )

    if exe_name in _ALLOWED_DIRECT_RUNNERS and not exe_has_sep:
        runner_kind = "pytest"
        runner_args = cleaned[1:]
        exec_argv = [sys.executable, "-m", "pytest", *runner_args]
    elif exe_name in _ALLOWED_PYTHON_EXES or is_current_python:
        if len(cleaned) < 3 or cleaned[1] != "-m":
            raise ValueError(
                "python runner requires '-m <allowlisted_module>' "
                "(direct scripts and '-c' code execution are forbidden)"
            )
        module = cleaned[2]
        if module not in _ALLOWED_PYTHON_MODULES:
            raise ValueError(
                f"python module {module!r} is not allowlisted; allowed: "
                + ", ".join(sorted(_ALLOWED_PYTHON_MODULES))
            )
        runner_kind = module
        runner_args = cleaned[3:]
        exec_argv = [sys.executable, "-m", module, *runner_args]
    else:
        raise ValueError(f"command_exit_zero runner {exe!r} is not allowlisted")

    skip_path_check_next = False
    expect_plugin_next = False
    expect_path_next = False
    for idx, arg in enumerate(runner_args):
        if expect_plugin_next:
            expect_plugin_next = False
            if not arg.startswith("no:"):
                raise ValueError(
                    f"pytest plugin loading is forbidden (only '-p no:...' allowed): {arg!r}"
                )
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
                        f"pytest flag {flag!r} is forbidden by anti-tamper policy"
                    )
                if flag in ("-p", "--plugins"):
                    if has_eq:
                        if not val.startswith("no:"):
                            raise ValueError(
                                f"pytest plugin loading is forbidden: {arg!r}"
                            )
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


def _truncate_output(
    raw: bytes | str | None, limit: int = MAX_COMMAND_OUTPUT_CHARS
) -> str:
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
    timeout = (
        DEFAULT_COMMAND_TIMEOUT_S if timeout_s is None else float(timeout_s)
    )
    if timeout <= 0 or timeout > MAX_COMMAND_TIMEOUT_S:
        raise ValueError(
            f"command timeout_s must be in (0, {MAX_COMMAND_TIMEOUT_S}], got {timeout}"
        )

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


def _normalize_prefixes(ignore_prefixes: Iterable[str] | None) -> tuple[str, ...]:
    out: list[str] = []
    for raw in ignore_prefixes or ():
        text = str(raw).strip().replace("\\", "/")
        while text.startswith("./"):
            text = text[2:]
        if not text:
            continue
        if not text.endswith("/"):
            text += "/"
        if text not in out:
            out.append(text)
    return tuple(out)


def _prefix_dir_names(prefixes: Iterable[str]) -> set[str]:
    names: set[str] = set()
    for p in _normalize_prefixes(prefixes):
        parts = PurePosixPath(p.rstrip("/")).parts
        if len(parts) == 1 and parts[0]:
            names.add(parts[0])
    return names


def _sha256_file(path: Path) -> str | None:
    try:
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return None


def scan_dir_hashes(
    root: Path, rel_dir: str, ignore_prefixes: Iterable[str] = ()
) -> dict[str, str]:
    """Deterministic {repo_rel_posix: sha256} map under ``rel_dir``."""
    target_dir = (root / rel_dir).resolve()
    if not target_dir.is_dir():
        return {}
    ignored_dirs = _IGNORED_SCAN_DIRS | _prefix_dir_names(ignore_prefixes)
    out: dict[str, str] = {}
    for current, dirnames, filenames in os.walk(target_dir):
        dirnames[:] = sorted(d for d in dirnames if d not in ignored_dirs)
        for fname in sorted(filenames):
            if fname.endswith((".pyc", ".pyo")):
                continue
            fpath = Path(current) / fname
            try:
                rel = fpath.resolve().relative_to(root).as_posix()
            except ValueError:
                continue
            digest = _sha256_file(fpath)
            if digest is not None:
                out[rel] = digest
    return out


def _scan_conftest_files(
    root: Path, ignore_prefixes: Iterable[str] = ()
) -> dict[str, str]:
    out: dict[str, str] = {}
    if not root.is_dir():
        return out
    ignored_dirs = _IGNORED_SCAN_DIRS | _prefix_dir_names(ignore_prefixes)
    for current, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in ignored_dirs)
        if "conftest.py" in filenames:
            fpath = Path(current) / "conftest.py"
            try:
                rel = fpath.resolve().relative_to(root).as_posix()
            except ValueError:
                continue
            digest = _sha256_file(fpath)
            if digest is not None:
                out[rel] = digest
    return out


def capture_immutable_snapshots(
    cwd: str | Path,
    assertions: Iterable[ArtifactAssertion],
    ignore_prefixes: Iterable[str] = (),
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
                dirs[rel] = scan_dir_hashes(root, rel, ignore_prefixes=ignore_prefixes)
            elif full.is_file():
                paths[rel] = _sha256_file(full)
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
        anchors[anchor] = _sha256_file(full) if full.is_file() else None

    return {
        "paths": paths,
        "dirs": dirs,
        "anchors": anchors,
        "conftest_files": _scan_conftest_files(root, ignore_prefixes=ignore_prefixes),
    }


def check_immutable_paths(
    cwd: str | Path,
    assertion: ArtifactAssertion,
    baseline: Mapping[str, Any] | None,
    ignore_prefixes: Iterable[str] = (),
) -> list[dict[str, str]]:
    """Verify no immutable test file or default test config anchor was tampered with."""
    root = Path(cwd).resolve()
    snap = (baseline or {}).get("immutable_snapshots")
    effective_prefixes = _normalize_prefixes(
        (*((baseline or {}).get("ignore_prefixes") or ()), *ignore_prefixes)
    )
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
            actual_map = scan_dir_hashes(root, rel, ignore_prefixes=effective_prefixes)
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
            actual_hash = _sha256_file(full) if full.is_file() else None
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
            if anchor in authorized or anchor not in snap_anchors:
                continue
            expected_hash = snap_anchors[anchor]
            full = (root / anchor).resolve()
            try:
                full.relative_to(root)
            except ValueError:
                _record(anchor, "path_escaped_workspace")
                continue
            actual_hash = _sha256_file(full) if full.is_file() else None
            if expected_hash is None and actual_hash is not None:
                _record(anchor, "created_unauthorized")
            elif expected_hash is not None and actual_hash is None:
                _record(anchor, "deleted")
            elif actual_hash != expected_hash:
                _record(anchor, "modified")

        snap_conftests = snap.get("conftest_files") or {}
        actual_conftests = _scan_conftest_files(root, ignore_prefixes=effective_prefixes)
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


__all__ = [
    "DEFAULT_COMMAND_TIMEOUT_S",
    "DEFAULT_IMMUTABLE_TEST_ANCHORS",
    "MAX_COMMAND_OUTPUT_CHARS",
    "MAX_COMMAND_TIMEOUT_S",
    "capture_immutable_snapshots",
    "check_immutable_paths",
    "normalize_workspace_rel_path",
    "run_sandboxed_command",
    "sanitized_command_env",
    "scan_dir_hashes",
    "validate_command_argv",
]
