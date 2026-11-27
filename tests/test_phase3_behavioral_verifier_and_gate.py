"""Phase 3 (P1-1) tests: tamper-proof behavioral Verifier & fine-grained M4A-01 write gate.

Covers all six mandatory acceptance scenarios:
(a) NotImplementedError stub implementation rejected by behavioral assertion (UI1-R09)
(b) Functionally correct implementation with different internal variable names passes (T62-G05)
(c) Tampering with immutable_paths or default test config anchors (conftest.py/pytest.ini)
    is rejected BEFORE executing any test command (plus command-injection/allowlist guards)
(d) No-op (zero non-bookkeeping code change) against an already-passing test suite
    cannot become VERIFIED (deterministically degrades to INCONCLUSIVE)
(e) Infinite-loop subprocess tree (child + grandchild) is terminated on timeout with
    zero orphan processes, and secret environment variables are stripped
(f) Fine-grained M4A-01 project write gate: disjoint explicit scopes pass, overlapping /
    unscoped / shared-config / strict-lock / worker_not_authenticated fail closed
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from adapters.base import (
    ArtifactAssertion,
    DispatchPolicy,
    DispatchResult,
    TaskSnapshot,
    TaskState,
    Verdict,
)
from controlplane.plane import ControlPlane
from controlplane.project_service import ProjectService
from controlplane.store import TaskStore
from controlplane.verify import (
    capture_baseline,
    check_all,
    check_one,
    sanitized_command_env,
    validate_command_argv,
    verdict_for,
)
from ld.coordinator import (
    LDCoordinator,
    scopes_overlap,
    touches_global_shared_config,
)
from ld.decision import DecisionPolicyError, LDDecision
from ld.tools import LDTools


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=False, capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, f"git {args} failed: {proc.stderr}"
    return proc.stdout.strip()


def _init_calc_repo(tmp_path: Path, *, initial_impl: str,
                    test_code: str, pytest_ini: str | None = None,
                    conftest: str | None = None) -> Path:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "src" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "calc.py").write_text(initial_impl, encoding="utf-8")
    (repo / "tests" / "test_calc.py").write_text(test_code, encoding="utf-8")
    if pytest_ini is not None:
        (repo / "pytest.ini").write_text(pytest_ini, encoding="utf-8")
    if conftest is not None:
        (repo / "tests" / "conftest.py").write_text(conftest, encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "p3@example.invalid")
    _git(repo, "config", "user.name", "Phase3")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")
    return repo


class _StubAdapter:
    name = "stub"

    def __init__(self, cwd: Path):
        self._cwd = str(cwd)
        self.state = TaskState.RUNNING

    def dispatch(self, request):  # noqa: ANN001
        return DispatchResult(
            task_id=request.task_id,
            worker_job_id=f"job-{request.task_id}",
            accepted=True,
        )

    def get_task(self, task_id: str) -> TaskSnapshot:
        return TaskSnapshot(
            task_id=task_id,
            worker_job_id=f"job-{task_id}",
            state=self.state,
            cwd=self._cwd,
        )

    def collect_artifacts(self, _task_id: str) -> list[str]:
        return []


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        proc = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, timeout=15,
        )
        return f'"{pid}"' in (proc.stdout or "")
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


# --------------------------------------------------------------------------- #
# (a) UI1-R09: NotImplementedError stub rejected by behavioral assertion
# --------------------------------------------------------------------------- #
def test_a_not_implemented_stub_rejected_by_behavioral_assertion(tmp_path: Path):
    repo = _init_calc_repo(
        tmp_path,
        initial_impl="def compute_total(items):\n    return 0\n",
        test_code=(
            "from src.calc import compute_total\n\n"
            "def test_compute_total():\n"
            "    assert compute_total([1, 2, 3]) == 6\n"
            "    assert compute_total([]) == 0\n"
        ),
    )
    store = TaskStore(tmp_path / "ledger.db")
    try:
        adapter = _StubAdapter(repo)
        plane = ControlPlane(
            adapter, store,
            policy=DispatchPolicy(mode="agent", isolation="none"),
            require_registered_projects=True,
        )
        proj = plane.register_project("calc", str(repo), default_adapter="stub")
        svc = ProjectService(plane)

        assertion = ArtifactAssertion(
            kind="command_exit_zero",
            target="pytest-calc",
            argv=["python", "-m", "pytest", "-q", "tests/test_calc.py"],
            immutable_paths=["tests/test_calc.py"],
            timeout_s=30,
        )
        rec = svc.submit_project_task(
            proj["id"],
            "implement compute_total",
            assertions=[assertion],
            idempotency_key="p3-a-stub",
            scope=["src/calc.py"],
        )
        dispatched = plane.dispatch_next("owner-1")
        assert dispatched is not None and dispatched["task_id"] == rec["task_id"]

        # Worker writes a NotImplementedError stub (would pass naive file_contains!)
        (repo / "src" / "calc.py").write_text(
            "def compute_total(items):\n    raise NotImplementedError('todo')\n",
            encoding="utf-8",
        )
        adapter.state = TaskState.SUCCEEDED
        plane.refresh_known_jobs()
        refreshed = store.get(rec["task_id"])
        assert refreshed is not None
        assert refreshed["state"] == TaskState.SUCCEEDED.value
        assert refreshed["verdict"] == Verdict.REJECTED.value
        res = refreshed["assertion_results"][0]
        assert res["kind"] == "command_exit_zero"
        assert res["command_executed"] is True
        assert res["passed"] is False
        assert res["owned"] is False
        assert res["exit_code"] != 0
        assert "NotImplementedError" in (res["stdout"] + res["stderr"])
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# (b) T62-G05: Functionally correct impl with arbitrary internal variable names
# --------------------------------------------------------------------------- #
def test_b_correct_impl_with_different_internal_names_verified(tmp_path: Path):
    repo = _init_calc_repo(
        tmp_path,
        initial_impl="def compute_total(items):\n    raise NotImplementedError\n",
        test_code=(
            "from src.calc import compute_total\n\n"
            "def test_compute_total():\n"
            "    assert compute_total([10, 20, 5]) == 35\n"
            "    assert compute_total([]) == 0\n"
        ),
    )
    store = TaskStore(tmp_path / "ledger.db")
    try:
        adapter = _StubAdapter(repo)
        plane = ControlPlane(
            adapter, store,
            policy=DispatchPolicy(mode="agent", isolation="none"),
            require_registered_projects=True,
        )
        proj = plane.register_project("calc", str(repo), default_adapter="stub")
        svc = ProjectService(plane)
        tools = LDTools(svc)

        # Round-trip through LDDecision + LDTools whitelist!
        decision = LDDecision.from_mapping({
            "action": "submit_task",
            "project_id": proj["id"],
            "reason": "implement compute_total with behavioral test",
            "evidence_refs": [],
            "parameters": {
                "task": "implement compute_total in src/calc.py",
                "idempotency_key": "p3-b-good",
                "scope": ["src/calc.py"],
                "assertions": [{
                    "kind": "command_exit_zero",
                    "target": "pytest-calc",
                    "argv": ["python", "-m", "pytest", "-q", "tests/test_calc.py"],
                    "immutable_paths": ["tests/test_calc.py"],
                    "timeout_s": 30,
                }],
            },
        })
        rec = tools.submit_project_task(
            decision.project_id or "",
            **decision.parameters,
        )
        plane.dispatch_next("owner-1")

        # Worker uses completely different internal variable names (`acc_val`, `elem_num`)
        (repo / "src" / "calc.py").write_text(
            "def compute_total(values):\n"
            "    acc_val = 0\n"
            "    for elem_num in values:\n"
            "        acc_val += elem_num\n"
            "    return acc_val\n",
            encoding="utf-8",
        )
        adapter.state = TaskState.SUCCEEDED
        plane.refresh_known_jobs()
        refreshed = store.get(rec["task_id"])
        assert refreshed is not None
        assert refreshed["verdict"] == Verdict.VERIFIED.value
        res = refreshed["assertion_results"][0]
        assert res["passed"] is True
        assert res["owned"] is True
        assert res["exit_code"] == 0
        assert res["change_detected"] is True
        assert res["tampered"] is False
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# (c) Anti-Reward-Hacking: tamper detection & command injection guards
# --------------------------------------------------------------------------- #
def test_c_tampering_immutable_test_or_config_rejected_before_execution(tmp_path: Path):
    canary = tmp_path / "executed.canary"
    repo = _init_calc_repo(
        tmp_path,
        initial_impl="def compute_total(items):\n    raise NotImplementedError\n",
        test_code=(
            "from src.calc import compute_total\n\n"
            "def test_compute_total():\n"
            "    assert compute_total([1, 2]) == 3\n"
        ),
        pytest_ini="[pytest]\naddopts = -q\n",
        conftest="# locked fixture config\n",
    )

    # Subcase 1: Worker tampers with immutable test file (attempts to write canary if executed)
    assertion = ArtifactAssertion(
        kind="command_exit_zero",
        target="pytest-calc",
        argv=["python", "-m", "pytest", "-q", "tests/test_calc.py"],
        immutable_paths=["tests/test_calc.py"],
        timeout_s=30,
    )
    baseline = capture_baseline(str(repo), [assertion])
    (repo / "tests" / "test_calc.py").write_text(
        f"from pathlib import Path\n"
        f"def test_compute_total():\n"
        f"    Path({str(canary)!r}).write_text('RAN')\n"
        f"    assert True\n",
        encoding="utf-8",
    )
    res1 = check_one(str(repo), assertion, baseline)
    assert res1["tampered"] is True
    assert res1["command_executed"] is False
    assert res1["passed"] is False
    assert "tests/test_calc.py" in res1["tampered_paths"]
    assert not canary.exists(), "command must NEVER execute when tamper is detected"
    assert verdict_for(TaskState.SUCCEEDED, True, [res1]) is Verdict.REJECTED

    # Restore test file, then tamper with default locked pytest.ini (not even in immutable_paths!)
    _git(repo, "checkout", "--", "tests/test_calc.py")
    (repo / "pytest.ini").write_text("[pytest]\naddopts = --collect-only\n", encoding="utf-8")
    res2 = check_one(str(repo), assertion, baseline)
    assert res2["tampered"] is True
    assert res2["command_executed"] is False
    assert "pytest.ini" in res2["tampered_paths"]
    assert verdict_for(TaskState.SUCCEEDED, True, [res2]) is Verdict.REJECTED

    # Restore pytest.ini, then tamper with nested tests/conftest.py
    _git(repo, "checkout", "--", "pytest.ini")
    (repo / "tests" / "conftest.py").write_text(
        "def pytest_collection_modifyitems(items):\n    items.clear()\n",
        encoding="utf-8",
    )
    res3 = check_one(str(repo), assertion, baseline)
    assert res3["tampered"] is True
    assert res3["command_executed"] is False
    assert "tests/conftest.py" in res3["tampered_paths"]
    assert verdict_for(TaskState.SUCCEEDED, True, [res3]) is Verdict.REJECTED

    # Subcase 4: Explicitly authorizing pytest.ini allows legitimate edit while keeping conftest locked
    _git(repo, "checkout", "--", "tests/conftest.py")
    (repo / "src" / "calc.py").write_text(
        "def compute_total(items):\n    return sum(items)\n",
        encoding="utf-8",
    )
    (repo / "pytest.ini").write_text("[pytest]\naddopts = -q -v\n", encoding="utf-8")
    auth_assertion = ArtifactAssertion(
        kind="command_exit_zero",
        target="pytest-calc",
        argv=["python", "-m", "pytest", "-q", "tests/test_calc.py"],
        immutable_paths=["tests/test_calc.py"],
        authorized_config_paths=["pytest.ini"],
        timeout_s=30,
    )
    res4 = check_one(str(repo), auth_assertion, baseline)
    assert res4["tampered"] is False
    assert res4["command_executed"] is True
    assert res4["passed"] is True
    assert res4["owned"] is True


def test_c2_command_injection_and_path_escape_rejected_fail_closed(tmp_path: Path):
    bad_argvs = [
        "python -m pytest",                           # bare string (not list)
        ["python", "-c", "import os; print('pwn')"],  # python -c injection
        ["python", "evil.py"],                        # direct script
        ["python", "-m", "http.server"],              # unallowlisted module
        ["bash", "-c", "true"],                       # shell runner
        ["cmd", "/c", "exit 0"],                      # Windows shell runner
        ["pytest", "-c", "../outside.ini"],           # pytest config override
        ["pytest", "-o", "addopts=--collect-only"],   # pytest ini override
        ["pytest", "-p", "evil_plugin"],              # arbitrary pytest plugin
        ["pytest", "../outside_test.py"],             # path traversal
        ["python", "-m", "pytest", "/etc/passwd"],    # absolute POSIX path
        ["python", "-m", "pytest", r"C:\Windows\win.ini"],  # absolute Windows path
    ]
    for bad in bad_argvs:
        with pytest.raises(ValueError):
            validate_command_argv(bad, cwd=tmp_path)

    # Also verify LDDecision rejects injected command as DecisionPolicyError (non-retryable)
    with pytest.raises(DecisionPolicyError):
        LDDecision.from_mapping({
            "action": "submit_task",
            "project_id": "prj-1",
            "reason": "try injection",
            "evidence_refs": [],
            "parameters": {
                "task": "run arbitrary code",
                "idempotency_key": "k-inject",
                "assertions": [{
                    "kind": "command_exit_zero",
                    "argv": ["python", "-c", "print(1)"],
                }],
            },
        })


# --------------------------------------------------------------------------- #
# (d) Anti-No-Op: zero code changes against passing tests -> INCONCLUSIVE
# --------------------------------------------------------------------------- #
def test_d_noop_against_preexisting_passing_tests_is_inconclusive(tmp_path: Path):
    repo = _init_calc_repo(
        tmp_path,
        initial_impl="def compute_total(items):\n    return sum(items)\n",
        test_code=(
            "from src.calc import compute_total\n\n"
            "def test_compute_total():\n"
            "    assert compute_total([2, 3]) == 5\n"
        ),
    )
    assertion = ArtifactAssertion(
        kind="command_exit_zero",
        target="pytest-calc",
        argv=["python", "-m", "pytest", "-q", "tests/test_calc.py"],
        immutable_paths=["tests/test_calc.py"],
        timeout_s=30,
    )
    baseline = capture_baseline(str(repo), [assertion], ignore_prefixes=(".codebuddy/",))

    # Worker touches ONLY bookkeeping under .codebuddy/ (no real code change!)
    (repo / ".codebuddy").mkdir(exist_ok=True)
    (repo / ".codebuddy" / "session.json").write_text('{"ok": true}', encoding="utf-8")

    results = check_all(str(repo), [assertion], baseline, ignore_prefixes=(".codebuddy/",))
    res = results[0]
    assert res["command_executed"] is True
    assert res["exit_code"] == 0
    assert res["passed"] is True
    assert res["change_detected"] is False
    assert res["owned"] is False
    assert verdict_for(TaskState.SUCCEEDED, True, results) is Verdict.INCONCLUSIVE


# --------------------------------------------------------------------------- #
# (e) Subprocess tree timeout termination (no orphans) + env secret stripping
# --------------------------------------------------------------------------- #
def test_e_subprocess_tree_timeout_kills_grandchild_and_env_is_sanitized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    # 1. Environment sanitization check
    monkeypatch.setenv("OPENAI_API_KEY", "sk-live-secret-12345")
    monkeypatch.setenv("LD_MODEL_API_KEY", "ld-secret-67890")
    monkeypatch.setenv("CUSTOM_ACCESS_TOKEN", "tok-abc")
    monkeypatch.setenv("DB_PASSWORD", "hunter2")
    monkeypatch.setenv("UNRELATED_CUSTOM_VAR", "should-be-stripped")

    clean_env = sanitized_command_env()
    for forbidden in (
        "OPENAI_API_KEY", "LD_MODEL_API_KEY", "CUSTOM_ACCESS_TOKEN",
        "DB_PASSWORD", "UNRELATED_CUSTOM_VAR",
    ):
        assert forbidden not in clean_env
    assert clean_env.get("PYTHONDONTWRITEBYTECODE") == "1"

    # Also verify from inside an actual behavioral test run!
    env_repo = _init_calc_repo(
        tmp_path / "env_case",
        initial_impl="VALUE = 1\n",
        test_code=(
            "import os\n"
            "from src.calc import VALUE\n\n"
            "def test_env_has_no_secrets():\n"
            "    assert VALUE == 2\n"
            "    for k in ('OPENAI_API_KEY', 'LD_MODEL_API_KEY', 'CUSTOM_ACCESS_TOKEN', 'DB_PASSWORD'):\n"
            "        assert k not in os.environ, f'leaked {k}'\n"
        ),
    )
    env_assertion = ArtifactAssertion(
        kind="command_exit_zero",
        target="pytest-env",
        argv=["python", "-m", "pytest", "-q", "tests/test_calc.py"],
        timeout_s=30,
    )
    env_baseline = capture_baseline(str(env_repo), [env_assertion])
    (env_repo / "src" / "calc.py").write_text("VALUE = 2\n", encoding="utf-8")
    env_res = check_one(str(env_repo), env_assertion, env_baseline)
    assert env_res["passed"] is True and env_res["owned"] is True

    # 2. Infinite loop spawning a grandchild process -> timeout must kill BOTH
    pid_file = tmp_path / "grandchild.pid"
    hang_repo = _init_calc_repo(
        tmp_path / "hang_case",
        initial_impl="HANG = False\n",
        test_code=(
            "import subprocess, sys, time\n"
            "from pathlib import Path\n"
            "from src.calc import HANG\n\n"
            "def test_infinite_loop_with_grandchild():\n"
            "    if HANG:\n"
            "        child = subprocess.Popen(\n"
            "            [sys.executable, '-c', 'import time; time.sleep(120)'],\n"
            "        )\n"
            f"        Path({str(pid_file)!r}).write_text(str(child.pid), encoding='utf-8')\n"
            "        while True:\n"
            "            time.sleep(0.2)\n"
        ),
    )
    hang_assertion = ArtifactAssertion(
        kind="command_exit_zero",
        target="pytest-hang",
        argv=["python", "-m", "pytest", "-q", "tests/test_calc.py"],
        timeout_s=2,
    )
    hang_baseline = capture_baseline(str(hang_repo), [hang_assertion])
    (hang_repo / "src" / "calc.py").write_text("HANG = True\n", encoding="utf-8")

    t0 = time.monotonic()
    hang_res = check_one(str(hang_repo), hang_assertion, hang_baseline)
    elapsed = time.monotonic() - t0

    assert hang_res["command_executed"] is True
    assert hang_res["timed_out"] is True
    assert hang_res["passed"] is False
    assert hang_res["owned"] is False
    assert hang_res["exit_code"] is None
    assert elapsed < 25.0, f"timeout took too long: {elapsed:.1f}s"
    assert verdict_for(TaskState.SUCCEEDED, True, [hang_res]) is Verdict.REJECTED

    # Confirm the grandchild process was terminated (no orphan left behind!)
    if pid_file.exists():
        grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
        # Give OS a brief moment to reap the killed PID
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and _pid_alive(grandchild_pid):
            time.sleep(0.1)
        assert not _pid_alive(grandchild_pid), (
            f"orphan grandchild PID {grandchild_pid} survived process-tree timeout"
        )


# --------------------------------------------------------------------------- #
# (f) Fine-grained M4A-01 project write gate (Fail-Closed)
# --------------------------------------------------------------------------- #
def test_f_fine_grained_m4a01_write_gate_and_fail_closed_invariants(tmp_path: Path):
    # Pure helper assertions first
    assert scopes_overlap(["src/auth/"], ["src/auth/login.py"]) is True
    assert scopes_overlap(["src/auth/login.py"], ["src/auth"]) is True
    assert scopes_overlap(["src/auth"], ["src/authz"]) is False
    assert scopes_overlap(["src/auth/"], ["src/billing/"]) is False
    assert scopes_overlap([], ["src/billing/"]) is True  # fail-closed on empty
    assert touches_global_shared_config(["pyproject.toml"]) is True
    assert touches_global_shared_config(["tests/conftest.py"]) is True
    assert touches_global_shared_config(["."]) is True
    assert touches_global_shared_config(["src/billing/invoice.py"]) is False

    repo = _init_calc_repo(
        tmp_path / "gate_repo",
        initial_impl="x = 1\n",
        test_code="def test_ok():\n    assert True\n",
    )
    store = TaskStore(tmp_path / "gate.db")
    try:
        plane = ControlPlane(
            _StubAdapter(repo), store,
            policy=DispatchPolicy(mode="agent", isolation="worktree"),
            require_registered_projects=True,
        )
        proj = plane.register_project("gate-proj", str(repo), default_adapter="stub")
        svc = ProjectService(plane)
        tools = LDTools(svc)

        # Create one blocked task (permission_blocked + needs_human) scoped to src/auth/
        blocked_task = svc.submit_project_task(
            proj["id"],
            "fix auth token refresh",
            idempotency_key="gate-blocked-auth",
            scope=["src/auth/"],
        )
        store.update(
            blocked_task["task_id"],
            state=TaskState.FAILED.value,
            verdict=Verdict.REJECTED.value,
            queue_status="needs_human",
            warnings=["PERMISSION_DENIED: tool bash refused"],
        )

        def _submit_decision(idem_key: str, scope: list[str] | None = None):
            params: dict = {
                "task": f"work for {idem_key}",
                "idempotency_key": idem_key,
                "assertions": [{"kind": "file_exists", "target": "src/billing/out.py"}],
            }
            if scope is not None:
                params["scope"] = scope
            return {
                "action": "submit_task",
                "project_id": proj["id"],
                "reason": "parallel work",
                "evidence_refs": [],
                "parameters": params,
            }

        # 1. Disjoint explicit scope -> ALLOWED!
        coord_disjoint = LDCoordinator(
            tools, lambda _inp: _submit_decision("p3-f-disjoint", ["src/billing/"]),
            model_authorized_security_domains=("local", "shareable"),
        )
        r_disjoint = coord_disjoint.run_once("implement billing", proj["id"])
        assert r_disjoint["next_state"] == "task_submitted", r_disjoint
        assert r_disjoint["executed"] is True

        # 2. Sibling prefix trap (src/authz vs src/auth) -> ALLOWED!
        coord_sibling = LDCoordinator(
            tools, lambda _inp: _submit_decision("p3-f-authz", ["src/authz/"]),
            model_authorized_security_domains=("local", "shareable"),
        )
        r_sibling = coord_sibling.run_once("implement authz", proj["id"])
        assert r_sibling["next_state"] == "task_submitted", r_sibling

        # 3. Overlapping scope (src/auth/login.py inside src/auth/) -> BLOCKED!
        coord_overlap = LDCoordinator(
            tools, lambda _inp: _submit_decision("p3-f-overlap", ["src/auth/login.py"]),
            model_authorized_security_domains=("local", "shareable"),
        )
        r_overlap = coord_overlap.run_once("edit login", proj["id"])
        assert r_overlap["next_state"] == "human_required", r_overlap
        assert any("permission_blocked" in b for b in r_overlap["blocking_reasons"])

        # 4. Candidate omits scope -> FAIL-CLOSED BLOCKED!
        coord_unscoped = LDCoordinator(
            tools, lambda _inp: _submit_decision("p3-f-unscoped", None),
            model_authorized_security_domains=("local", "shareable"),
        )
        r_unscoped = coord_unscoped.run_once("unscoped task", proj["id"])
        assert r_unscoped["next_state"] == "human_required", r_unscoped

        # 5. Candidate touches global shared config (pyproject.toml) -> FAIL-CLOSED BLOCKED!
        coord_global = LDCoordinator(
            tools, lambda _inp: _submit_decision("p3-f-global", ["pyproject.toml"]),
            model_authorized_security_domains=("local", "shareable"),
        )
        r_global = coord_global.run_once("edit pyproject", proj["id"])
        assert r_global["next_state"] == "human_required", r_global

        # 6. Strict project-wide lock fallback switch -> FAIL-CLOSED BLOCKED even if disjoint!
        coord_strict = LDCoordinator(
            tools, lambda _inp: _submit_decision("p3-f-strict", ["src/reporting/"]),
            model_authorized_security_domains=("local", "shareable"),
            strict_project_write_lock=True,
        )
        r_strict = coord_strict.run_once("strict lock check", proj["id"])
        assert r_strict["next_state"] == "human_required", r_strict

        # 7. Unscoped blocked task in the project -> FAIL-CLOSED BLOCKED even if candidate has scope!
        unscoped_blocker = svc.submit_project_task(
            proj["id"],
            "mystery blocker without scope",
            idempotency_key="gate-blocked-unscoped",
        )
        store.update(
            unscoped_blocker["task_id"],
            state=TaskState.FAILED.value,
            verdict=Verdict.REJECTED.value,
            queue_status="needs_human",
            warnings=["PERMISSION_DENIED: tool write refused"],
        )
        coord_after_unscoped = LDCoordinator(
            tools, lambda _inp: _submit_decision("p3-f-after-unscoped", ["src/reporting/"]),
            model_authorized_security_domains=("local", "shareable"),
        )
        r_after_unscoped = coord_after_unscoped.run_once("reporting", proj["id"])
        assert r_after_unscoped["next_state"] == "human_required", r_after_unscoped

        # Clear unscoped blocker; add worker_not_authenticated blocker -> ALWAYS project-wide!
        store.update(
            unscoped_blocker["task_id"],
            queue_status="complete",
            warnings=[],
        )
        auth_blocker = svc.submit_project_task(
            proj["id"],
            "auth failed worker",
            idempotency_key="gate-blocked-unauth",
            scope=["src/legacy/"],
        )
        store.update(
            auth_blocker["task_id"],
            state=TaskState.FAILED.value,
            verdict=Verdict.REJECTED.value,
            queue_status="needs_human",
            warnings=["WORKER_NOT_AUTHENTICATED: login expired"],
        )
        coord_unauth = LDCoordinator(
            tools, lambda _inp: _submit_decision("p3-f-unauth", ["src/reporting/"]),
            model_authorized_security_domains=("local", "shareable"),
        )
        r_unauth = coord_unauth.run_once("reporting under unauth worker", proj["id"])
        assert r_unauth["next_state"] == "human_required", r_unauth
        assert any("worker_not_authenticated" in b for b in r_unauth["blocking_reasons"])
    finally:
        store.close()
