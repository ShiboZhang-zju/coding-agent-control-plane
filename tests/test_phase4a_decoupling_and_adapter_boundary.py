"""Phase 4A contract & architecture tests: backend decoupling, vendor purity, and 2nd adapter.

Verifies:
(a) Complete ControlPlane -> MockCLIAdapter (bookkeeping `.mockworker/`, zero
    CodeBuddy formatting) -> behavioral Verifier lifecycle:
    - VERIFIED on real code change + passing tests (ignoring `.mockworker/` bookkeeping)
    - INCONCLUSIVE on no-op that only writes `.mockworker/` bookkeeping
    - REJECTED on broken code / failing behavioral test
    - REJECTED on timed-out behavioral test
    - REJECTED on adapter FAILED terminal state
    - Configurable default_adapter in dashboard/project_admin.py
(b) Structural & architectural guard assertions:
    - Zero runtime `.codebuddy` strings in `controlplane/` and `adapters/base.py`
    - `sqlite3.connect(` exists ONLY in `controlplane/db.py` across all core packages
    - Strict unidirectional DAG `adapters <- controlplane <- ld <- dashboard`
    - God-class decomposition thresholds met (`controlplane/store.py`,
      `controlplane/verify.py`, `ld/chat.py`)
    - Shared Database across all aggregate repositories inside TaskStore
"""
from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path

import pytest

from adapters.base import (
    ArtifactAssertion,
    DispatchPolicy,
    TaskState,
    Verdict,
    WorkerAdapter,
    adapter_bookkeeping_prefixes,
)
from adapters.codebuddy.adapter import CodeBuddyAdapter
from adapters.mock_cli import MockCLIAdapter, MockJobOutcome
from controlplane.plane import ControlPlane
from controlplane.project_service import ProjectService
from controlplane.store import TaskStore
from dashboard.project_admin import register_project, resolve_default_adapter

REPO_ROOT = Path(__file__).resolve().parent.parent


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=False, capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, f"git {args} failed: {proc.stderr}"
    return proc.stdout.strip()


def _init_repo(tmp_path: Path, name: str = "app") -> Path:
    repo = tmp_path / name
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "src" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "math_ops.py").write_text(
        "def multiply(a, b):\n    raise NotImplementedError\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_math_ops.py").write_text(
        "from src.math_ops import multiply\n\n"
        "def test_multiply():\n"
        "    assert multiply(6, 7) == 42\n"
        "    assert multiply(0, 99) == 0\n",
        encoding="utf-8",
    )
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "p4a@example.invalid")
    _git(repo, "config", "user.name", "Phase4A")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")
    return repo


# --------------------------------------------------------------------------- #
# (a) Second Worker Adapter full lifecycle & bookkeeping boundary purity
# --------------------------------------------------------------------------- #
def test_second_adapter_full_lifecycle_verified_rejected_noop_timeout(tmp_path: Path):
    repo = _init_repo(tmp_path, "mock_cli_repo")
    store = TaskStore(tmp_path / "ledger.db")
    try:
        # Queue of scripted outcomes keyed by idempotency_key
        outcomes = {
            "mcli-verified": MockJobOutcome(
                state=TaskState.SUCCEEDED,
                files_to_write={
                    "src/math_ops.py": "def multiply(x, y):\n    return x * y\n",
                },
                bookkeeping_files={"scratch/notes.txt": "private runner trace"},
                summary="mcli:ok",
            ),
            "mcli-broken": MockJobOutcome(
                state=TaskState.SUCCEEDED,
                files_to_write={
                    "src/math_ops.py": "def multiply(x, y):\n    return x + y\n",
                },
                summary="mcli:ok-but-wrong",
            ),
            "mcli-noop": MockJobOutcome(
                state=TaskState.SUCCEEDED,
                files_to_write={},
                bookkeeping_files={"noop.log": "touched only .mockworker/"},
                summary="mcli:noop",
            ),
            "mcli-timeout": MockJobOutcome(
                state=TaskState.SUCCEEDED,
                files_to_write={
                    "src/math_ops.py": (
                        "import time\n"
                        "def multiply(x, y):\n"
                        "    time.sleep(30)\n"
                        "    return x * y\n"
                    ),
                },
                summary="mcli:slow",
            ),
            "mcli-failed": MockJobOutcome(
                state=TaskState.FAILED,
                files_to_write={
                    "src/math_ops.py": "def multiply(x, y):\n    return x * y\n",
                },
                summary="mcli:process-crashed",
            ),
        }

        adapter = MockCLIAdapter(
            handler=lambda req: outcomes[req.idempotency_key],
            auto_settle=False,
        )
        assert isinstance(adapter, WorkerAdapter)
        assert adapter.bookkeeping_prefixes() == (".mockworker/",)
        assert adapter_bookkeeping_prefixes(adapter) == (".mockworker/",)
        assert CodeBuddyAdapter.bookkeeping_prefixes(None) == (".codebuddy/",)  # type: ignore[arg-type]

        plane = ControlPlane(
            adapter, store,
            policy=DispatchPolicy(mode="agent", isolation="none"),
            require_registered_projects=True,
        )
        proj = plane.register_project(
            "math-app", str(repo), default_adapter="mock-cli"
        )
        svc = ProjectService(plane)

        def _run_case(idem_key: str, *, timeout_s: int = 30) -> dict:
            assertion = ArtifactAssertion(
                kind="command_exit_zero",
                target="pytest-math",
                argv=["python", "-m", "pytest", "-q", "tests/test_math_ops.py"],
                immutable_paths=["tests/test_math_ops.py"],
                timeout_s=timeout_s,
            )
            submitted = svc.submit_project_task(
                proj["id"],
                f"run {idem_key}",
                assertions=[assertion],
                idempotency_key=idem_key,
                scope=["src/math_ops.py"],
            )
            dispatched = plane.dispatch_next("owner-4a")
            assert dispatched is not None and dispatched["task_id"] == submitted["task_id"]
            job_id = dispatched["worker_job_id"]
            assert job_id and job_id.startswith("mcli-")
            adapter.settle(job_id)
            plane.refresh_known_jobs()
            rec = store.get(submitted["task_id"])
            assert rec is not None
            return rec

        # 1. VERIFIED: real edit + passing test; .mockworker/ bookkeeping is ignored!
        r_ok = _run_case("mcli-verified")
        assert r_ok["verdict"] == Verdict.VERIFIED.value, r_ok["warnings"]
        assert r_ok["assertion_results"][0]["owned"] is True
        assert (repo / ".mockworker").is_dir()

        # 2. NO-OP after committing passing code: touching ONLY .mockworker/ -> INCONCLUSIVE!
        _git(repo, "add", "src/math_ops.py")
        _git(repo, "commit", "-q", "-m", "commit working multiply")
        r_noop = _run_case("mcli-noop")
        assert r_noop["verdict"] == Verdict.INCONCLUSIVE.value
        assert r_noop["assertion_results"][0]["passed"] is True
        assert r_noop["assertion_results"][0]["owned"] is False
        assert r_noop["assertion_results"][0]["change_detected"] is False

        # 3. REJECTED on broken logic (behavioral test catches wrong return value)
        r_bad = _run_case("mcli-broken")
        assert r_bad["verdict"] == Verdict.REJECTED.value
        assert r_bad["assertion_results"][0]["passed"] is False
        assert r_bad["assertion_results"][0]["exit_code"] != 0

        # 4. REJECTED on behavioral timeout
        r_timeout = _run_case("mcli-timeout", timeout_s=2)
        assert r_timeout["verdict"] == Verdict.REJECTED.value
        assert r_timeout["assertion_results"][0]["timed_out"] is True
        assert r_timeout["assertion_results"][0]["passed"] is False

        # 5. REJECTED when adapter itself reports FAILED even if file passes tests
        r_fail = _run_case("mcli-failed")
        assert r_fail["state"] == TaskState.FAILED.value
        assert r_fail["verdict"] == Verdict.REJECTED.value
    finally:
        store.close()


def test_dashboard_project_admin_default_adapter_is_configurable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo_env = _init_repo(tmp_path, "proj_env")
    repo_explicit = _init_repo(tmp_path, "proj_explicit")
    ledger = tmp_path / "admin.db"

    monkeypatch.setenv("CP_DEFAULT_ADAPTER", "mock-cli")
    assert resolve_default_adapter() == "mock-cli"
    res1 = register_project(ledger, root=str(repo_env), name="from-env")
    assert res1["created"] is True

    res2 = register_project(
        ledger, root=str(repo_explicit), name="explicit", default_adapter="custom-worker"
    )
    assert res2["created"] is True

    store = TaskStore(ledger, read_only=True)
    try:
        assert store.project_by_name("from-env")["default_adapter"] == "mock-cli"
        assert store.project_by_name("explicit")["default_adapter"] == "custom-worker"
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# (b) Architectural & decoupling guard assertions
# --------------------------------------------------------------------------- #
def test_architecture_invariants_vendor_purity_single_connect_dag_and_sizes(tmp_path: Path):
    # 1. Zero runtime `.codebuddy` string literals in controlplane/ and adapters/base.py
    vendor_literal_hits: list[str] = []
    targets = list((REPO_ROOT / "controlplane").rglob("*.py")) + [
        REPO_ROOT / "adapters" / "base.py"
    ]
    for py in sorted(targets):
        tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                # Skip module/class/function docstrings; inspect all runtime literals
                if ".codebuddy" in node.value.lower():
                    vendor_literal_hits.append(
                        f"{py.relative_to(REPO_ROOT).as_posix()}:{node.lineno}: {node.value!r}"
                    )
    assert vendor_literal_hits == [], (
        f"found runtime .codebuddy literals in core packages: {vendor_literal_hits}"
    )

    # 2. sqlite3.connect( exists ONLY in controlplane/db.py across all core packages
    connect_sites: list[str] = []
    for pkg in ("adapters", "controlplane", "ld", "dashboard"):
        for py in sorted((REPO_ROOT / pkg).rglob("*.py")):
            rel = py.relative_to(REPO_ROOT).as_posix()
            for idx, ln in enumerate(py.read_text(encoding="utf-8").splitlines(), 1):
                if re.search(r"\bsqlite3\.connect\s*\(", ln):
                    if not ln.strip().startswith(("#", '"', "'")):
                        connect_sites.append(f"{rel}:{idx}")
    assert connect_sites and all(s.startswith("controlplane/db.py:") for s in connect_sites), (
        f"unexpected sqlite3.connect call sites: {connect_sites}"
    )

    # 3. Strict unidirectional DAG: adapters <- controlplane <- ld <- dashboard
    layers = {"adapters": 0, "controlplane": 1, "ld": 2, "dashboard": 3}
    dag_violations: list[tuple[str, int, str]] = []
    for pkg, rank in layers.items():
        for py in sorted((REPO_ROOT / pkg).rglob("*.py")):
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        if top in layers and layers[top] > rank:
                            dag_violations.append((py.as_posix(), node.lineno, alias.name))
                elif isinstance(node, ast.ImportFrom) and node.module:
                    top = node.module.split(".")[0]
                    if top in layers and layers[top] > rank:
                        dag_violations.append((py.as_posix(), node.lineno, node.module))
    assert dag_violations == [], f"DAG violations: {dag_violations}"

    # 4. Aggregate repos share the exact same Database instance inside TaskStore
    store = TaskStore(tmp_path / "shared_repos.db")
    try:
        assert store.work_items._db is store.db
        assert store.project_context._db is store.db
        assert store.sessions._db is store.db
        assert store.audit._db is store.db
    finally:
        store.close()

    # 5. God-class & frontend monolith size reduction thresholds verified
    store_lines = len((REPO_ROOT / "controlplane" / "store.py").read_text(encoding="utf-8").splitlines())
    verify_lines = len((REPO_ROOT / "controlplane" / "verify.py").read_text(encoding="utf-8").splitlines())
    chat_lines = len((REPO_ROOT / "ld" / "chat.py").read_text(encoding="utf-8").splitlines())
    app_js_lines = len((REPO_ROOT / "dashboard" / "static" / "app.js").read_text(encoding="utf-8").splitlines())
    assert store_lines < 700, f"controlplane/store.py still too large: {store_lines} lines"
    assert verify_lines < 700, f"controlplane/verify.py still too large: {verify_lines} lines"
    assert chat_lines < 800, f"ld/chat.py still too large: {chat_lines} lines"
    assert app_js_lines < 450, f"dashboard/static/app.js still too large: {app_js_lines} lines"
