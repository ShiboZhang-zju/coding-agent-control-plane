"""Phase 2 (P0-2) tests: Unified SQLite Database/UnitOfWork, R-01 & M4C-R01
mid-transaction fault injection, thread isolation, read-only zero-DDL guard,
and production Runtime ``starting`` stall timeout convergence (UI1-R08).
"""
from __future__ import annotations

import hashlib
import sqlite3
import subprocess
import threading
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
from controlplane.db import Database, UnitOfWork
from controlplane.plane import ControlPlane
from controlplane.project_service import ProjectService
from controlplane.runtime import ControlPlaneRuntime, RuntimeConfig
from controlplane.store import TaskStore
from ld.chat_store import LDChatStore
from ld.coordinator import LDCoordinator
from ld.goal_runner import GoalRunnerStore, LDGoalRunner
from ld.goal_store import LDGoalStore, goal_identity
from ld.tools import LDTools


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True, capture_output=True, text=True, timeout=30)
    return proc.stdout.strip()


def _init_repo(repo: Path) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "phase2@example.invalid")
    _git(repo, "config", "user.name", "Phase2 Test")
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    _git(repo, "add", "seed.txt")
    _git(repo, "commit", "-q", "-m", "seed")
    return repo


class _StubAdapter:
    name = "stub"

    def __init__(self):
        self.jobs: dict[str, dict] = {}
        self.calls = 0

    def dispatch(self, request) -> DispatchResult:
        self.calls += 1
        jid = f"job-{self.calls}"
        self.jobs[jid] = {
            "task_id": request.task_id,
            "state": TaskState.RUNNING,
            "cwd": request.cwd,
        }
        return DispatchResult(
            task_id=request.task_id, worker_job_id=jid, accepted=True)

    def get_task(self, job_id: str, timeout_s: float = 20.0) -> TaskSnapshot:
        job = self.jobs[job_id]
        return TaskSnapshot(
            task_id=job["task_id"], worker_job_id=job_id,
            state=job["state"], cwd=job["cwd"],
            finished_at=time.time() if job["state"].terminal else None,
            detail="phase2 stub",
        )

    def collect_artifacts(self, _task_id):
        return []

    def reconcile(self) -> dict:
        return {
            "source": "stub", "total": len(self.jobs),
            "new": [], "changed": [], "lost": [],
            "jobs": [{"id": j, "state": v["state"].value}
                     for j, v in self.jobs.items()],
        }

    def pid_alive(self, _pid):
        return None


# --------------------------------------------------------------------------- #
# 1. Database / UnitOfWork: isolation_level=None, re-entrant SAVEPOINT, RO guard
# --------------------------------------------------------------------------- #
def test_database_uow_reentrant_savepoint_and_readonly_zero_ddl(tmp_path: Path):
    db_path = tmp_path / "shared.db"
    db = Database(db_path)
    assert db.conn.isolation_level is None

    store = TaskStore(db=db)
    goals = LDGoalStore(db=db)
    runner = GoalRunnerStore(db=db)
    chats = LDChatStore(db=db)
    assert store.db is db and goals.db is db and runner.db is db and chats.db is db

    # Nested savepoint: caught inner failure rolls back ONLY inner write.
    with UnitOfWork(db) as uow:
        assert db.txn_depth == 1
        c1 = chats.create_conversation(title="outer-kept")
        with pytest.raises(RuntimeError, match="inner-boom"):
            with uow.savepoint():
                assert db.txn_depth == 2
                chats.create_conversation(title="inner-reverted")
                raise RuntimeError("inner-boom")
        assert db.txn_depth == 1
    assert db.txn_depth == 0
    titles = [c["title"] for c in chats.list_conversations()]
    assert "outer-kept" in titles
    assert "inner-reverted" not in titles

    # Outer rollback reverts ALREADY-RELEASED inner store commits (zero early commit!).
    with pytest.raises(RuntimeError, match="outer-boom"):
        with UnitOfWork(db):
            store.create({
                "task_id": "cp-rollback-1", "title": "must vanish",
                "prompt": "p", "cwd": str(tmp_path),
                "state": "queued", "verdict": "pending",
                "queue_status": "ready", "adapter": "stub",
            })
            goals.get_or_create("goal-rb-1", "prj-x", "must vanish", "sha256:x")
            runner.record_skip("goal-rb-1", signature="s", outcome="o")
            chats.create_conversation(title="must-vanish-conv")
            raise RuntimeError("outer-boom")

    assert store.get("cp-rollback-1") is None
    assert goals.get("goal-rb-1") is None
    assert runner.get("goal-rb-1") is None
    assert "must-vanish-conv" not in [c["title"] for c in chats.list_conversations()]

    # Non-owning stores do not close the shared Database on close().
    store.close()
    goals.close()
    runner.close()
    chats.close()
    assert not db.closed
    db.close()
    assert db.closed

    # Read-only zero-DDL / zero-WAL-mutation check on a rollback-journal SQLite file.
    ro_file = tmp_path / "rollback-journal.db"
    raw = sqlite3.connect(str(ro_file))
    raw.execute("PRAGMA journal_mode=DELETE")
    raw.execute("CREATE TABLE t (x INTEGER)")
    raw.execute("INSERT INTO t VALUES (1)")
    raw.commit()
    raw.close()
    before_sha = hashlib.sha256(ro_file.read_bytes()).hexdigest()

    ro_db = Database(ro_file, read_only=True)
    try:
        assert ro_db.conn.isolation_level is None
        assert ro_db.conn.execute("PRAGMA query_only").fetchone()[0] == 1
        assert ro_db.conn.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal"
        with pytest.raises(sqlite3.OperationalError):
            with ro_db.transaction():
                pass
        with pytest.raises(sqlite3.OperationalError):
            ro_db.executescript("CREATE TABLE should_fail (a INT);")
    finally:
        ro_db.close()
    after_sha = hashlib.sha256(ro_file.read_bytes()).hexdigest()
    assert before_sha == after_sha
    assert not ro_file.with_name(ro_file.name + "-wal").exists()


# --------------------------------------------------------------------------- #
# 2. Thread safety: no uncommitted transaction interleaving on shared Database
# --------------------------------------------------------------------------- #
def test_shared_database_thread_isolation_no_dirty_reads(tmp_path: Path):
    db = Database(tmp_path / "threaded.db")
    store = TaskStore(db=db)
    goals = LDGoalStore(db=db)
    entered = threading.Event()
    observed_during_txn: list[dict | None] = []
    errors: list[Exception] = []

    def writer():
        try:
            with UnitOfWork(db):
                store.create({
                    "task_id": "cp-phantom-1", "title": "phantom",
                    "prompt": "p", "cwd": str(tmp_path),
                    "state": "queued", "verdict": "pending",
                    "queue_status": "ready", "adapter": "stub",
                })
                goals.get_or_create("goal-phantom", "prj-1", "phantom", "sha256:p")
                entered.set()
                time.sleep(0.08)
                raise RuntimeError("abort-transaction")
        except RuntimeError:
            pass
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    def reader():
        entered.wait(timeout=5)
        try:
            observed_during_txn.append(store.get("cp-phantom-1"))
            observed_during_txn.append(goals.get("goal-phantom"))
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    t1 = threading.Thread(target=writer)
    t2 = threading.Thread(target=reader)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)
    db.close()

    assert errors == []
    assert observed_during_txn == [None, None]


# --------------------------------------------------------------------------- #
# 3. R-01 fault injection: WorkItem creation + Goal Pending Step atomicity
# --------------------------------------------------------------------------- #
def test_r01_atomic_work_item_and_goal_pending_step_fault_injection(tmp_path: Path):
    repo = _init_repo(tmp_path / "repo-r01")
    db = Database(tmp_path / "r01.db")
    store = TaskStore(db=db)
    fault_active = {"trip": True}

    def goal_fault(point: str) -> None:
        if fault_active["trip"] and point == "pending_step_task_mid":
            raise RuntimeError("R01_INJECTED_MID_TXN_FAULT")

    goal_store = LDGoalStore(db=db, fault_hook=goal_fault)
    plane = ControlPlane(
        _StubAdapter(), store,
        policy=DispatchPolicy(mode="agent", isolation="worktree"),
    )
    project = plane.register_project("r01-proj", str(repo), default_adapter="stub")
    service = ProjectService(plane)
    tools = LDTools(service, goal_store=goal_store)

    class _SubmitOnceModel:
        def decide(self, decision_input: dict) -> dict:
            return {
                "action": "submit_task",
                "project_id": project["id"],
                "reason": "create target artifact",
                "evidence_refs": [f"ledger:project:{project['id']}:progress"],
                "parameters": {
                    "task": "Create delivered.txt",
                    "idempotency_key": "model-ignored",
                    "assertions": [{"kind": "file_exists", "target": "delivered.txt"}],
                },
            }

    coordinator = LDCoordinator(
        tools, _SubmitOnceModel(),
        model_authorized_security_domains=("local", "shareable"),
    )
    goal_text = "Deliver delivered.txt atomically"
    goal_id, _ = goal_identity(goal_text, project["id"])

    # Mid-transaction fault fires AFTER work_items INSERT & ld_goal_decisions
    # pending INSERT, right BEFORE pending step task binding commits.
    # Coordinator catches execution errors as request_human, OR raises; either
    # way the UoW rollback MUST leave ZERO rows in work_items and ZERO pending
    # steps in ld_goal_decisions!
    try:
        coordinator.run_goal(
            goal_text, project["id"], goal_store,
            max_decisions=3, max_tasks=2, heartbeat=False,
        )
    except RuntimeError as exc:
        assert "R01_INJECTED_MID_TXN_FAULT" in str(exc)

    assert store.all() == [], "orphan WorkItem leaked after R-01 mid-txn rollback!"
    assert goal_store.pending_step(goal_id) is None, "dangling pending step leaked!"
    goal_after_fault = goal_store.get(goal_id)
    assert goal_after_fault["task_count"] == 0
    assert goal_after_fault["current_task_id"] is None

    # Now disable fault, resume (if paused to needs_human) and run clean commit.
    fault_active["trip"] = False
    report = coordinator.run_goal(
        goal_text, project["id"], goal_store,
        max_decisions=3, max_tasks=2, heartbeat=False,
        resume=(goal_after_fault["status"] == "needs_human"),
    )
    assert report["status"] == "waiting"
    assert len(store.all()) == 1
    assert goal_store.pending_step(goal_id) is None
    assert report["current_task_id"] == store.all()[0]["task_id"]
    db.close()


# --------------------------------------------------------------------------- #
# 4. M4C-R01 fault injection: WorkItem terminal commit + Runner bookkeeping
# --------------------------------------------------------------------------- #
def test_m4c_r01_atomic_terminal_verdict_and_runner_bookkeeping(tmp_path: Path):
    repo = _init_repo(tmp_path / "repo-m4c")
    db = Database(tmp_path / "m4c.db")
    store = TaskStore(db=db)
    goal_store = LDGoalStore(db=db)
    fault_active = {"trip": True}

    def runner_fault(point: str) -> None:
        if fault_active["trip"] and point == "terminal_bookkeeping_mid":
            raise RuntimeError("M4C_R01_INJECTED_BOOKKEEPING_FAULT")

    runner_store = GoalRunnerStore(db=db, fault_hook=runner_fault)
    adapter = _StubAdapter()
    plane = ControlPlane(
        adapter, store,
        policy=DispatchPolicy(mode="agent", isolation="worktree"),
    )
    project = plane.register_project("m4c-proj", str(repo), default_adapter="stub")
    service = ProjectService(plane)
    tools = LDTools(service, goal_store=goal_store)
    coordinator = LDCoordinator(tools, None)
    runner = LDGoalRunner(coordinator, goal_store, runner_store=runner_store)
    assert runner.bind_plane(plane) is True

    goal_text = "Complete M4C-R01 atomic verification"
    goal_id, goal_ref = goal_identity(goal_text, project["id"])
    goal_store.get_or_create(goal_id, project["id"], goal_text, goal_ref)

    # Submit and dispatch a task tied to this goal.
    rec = service.submit_project_task(
        project["id"], "produce out.txt",
        assertions=[ArtifactAssertion("file_exists", "out.txt")],
        idempotency_key="m4c-r01-task",
        metadata={"ld_goal_id": goal_id, "ld_goal_ref": goal_ref},
    )
    dispatched = plane.dispatch_next("test-rt", concurrency_limit=2)
    assert dispatched is not None
    task_id = dispatched["task_id"]
    job_id = dispatched["worker_job_id"]
    assert store.get(task_id)["state"] == TaskState.RUNNING.value

    # Seed stale skip bookkeeping (simulating runner having skipped while running).
    runner_store.record_skip(
        goal_id, signature="stale-in-flight-sig", outcome="current task is running")
    assert runner_store.get(goal_id)["last_signature"] == "stale-in-flight-sig"

    # Worker produces artifact and finishes.
    (repo / "out.txt").write_text("produced\n", encoding="utf-8")
    adapter.jobs[job_id]["state"] = TaskState.SUCCEEDED

    # Fault trips AFTER work_items terminal UPDATE, inside ld_goal_runner write:
    # BOTH work_items AND ld_goal_runner MUST roll back cleanly!
    with pytest.raises(RuntimeError, match="M4C_R01_INJECTED_BOOKKEEPING_FAULT"):
        plane.refresh_known_jobs()

    rolled_task = store.get(task_id)
    assert rolled_task["state"] == TaskState.RUNNING.value
    assert rolled_task["verdict"] == Verdict.PENDING.value
    assert runner_store.get(goal_id)["last_signature"] == "stale-in-flight-sig"

    # Disable fault -> both work_items terminal verdict & runner bookkeeping commit atomically.
    fault_active["trip"] = False
    refreshed = plane.refresh_known_jobs()
    assert refreshed["ok"] is True
    final_task = store.get(task_id)
    assert final_task["state"] == TaskState.SUCCEEDED.value
    assert final_task["verdict"] == Verdict.VERIFIED.value
    final_book = runner_store.get(goal_id)
    assert final_book["last_signature"] is None
    assert float(final_book["next_attempt_at"]) == 0.0
    assert f"task_terminal:{task_id}:succeeded:verified" == final_book["last_outcome"]
    db.close()


# --------------------------------------------------------------------------- #
# 5. UI1-R08: Production Runtime starting-stall timeout convergence & race guard
# --------------------------------------------------------------------------- #
def test_runtime_starting_stall_timeout_and_race_protection(tmp_path: Path):
    repo = _init_repo(tmp_path / "repo-ui1-r08")
    db = Database(tmp_path / "ui1-r08.db")
    store = TaskStore(db=db)
    adapter = _StubAdapter()
    plane = ControlPlane(
        adapter, store,
        policy=DispatchPolicy(mode="agent", isolation="worktree"),
    )
    project = plane.register_project("r08-proj", str(repo), default_adapter="stub")
    service = ProjectService(plane)
    now = 1_700_000_000.0

    # Task A: stuck in starting WITHOUT a worker job past timeout (should converge).
    t_stalled = store.new_task_id()
    store.create({
        "task_id": t_stalled, "project_id": project["id"],
        "workspace_id": store.default_workspace(project["id"])["id"],
        "title": "stalled starting", "prompt": "p", "cwd": str(repo),
        "state": TaskState.STARTING.value, "verdict": Verdict.PENDING.value,
        "queue_status": "running", "adapter": "stub",
        "started_at": now - 10.0, "created_at": now - 10.0,
    })
    att_stalled = store.add_attempt(t_stalled, None, reason="dispatch", state="starting")

    # Task B: in starting WITHOUT a job, but still within timeout (must stay starting).
    t_fresh = store.new_task_id()
    store.create({
        "task_id": t_fresh, "project_id": project["id"],
        "workspace_id": store.default_workspace(project["id"])["id"],
        "title": "fresh starting", "prompt": "p", "cwd": str(repo),
        "state": TaskState.STARTING.value, "verdict": Verdict.PENDING.value,
        "queue_status": "running", "adapter": "stub",
        "started_at": now - 0.01, "created_at": now - 0.01,
    })

    # Task C: in starting WITH a real worker_job_id (must NOT be killed by job-less watchdog).
    t_bound = store.new_task_id()
    adapter.jobs["job-live-starting"] = {
        "task_id": t_bound, "state": TaskState.STARTING, "cwd": str(repo),
    }
    store.create({
        "task_id": t_bound, "project_id": project["id"],
        "workspace_id": store.default_workspace(project["id"])["id"],
        "title": "bound starting", "prompt": "p", "cwd": str(repo),
        "state": TaskState.STARTING.value, "verdict": Verdict.PENDING.value,
        "queue_status": "running", "adapter": "stub",
        "worker_job_id": "job-live-starting",
        "started_at": now - 600.0, "created_at": now - 600.0,
    })

    # Task D: race condition — starts job-less & old, then binds job right before atomic converge.
    t_raced = store.new_task_id()
    store.create({
        "task_id": t_raced, "project_id": project["id"],
        "workspace_id": store.default_workspace(project["id"])["id"],
        "title": "raced starting", "prompt": "p", "cwd": str(repo),
        "state": TaskState.STARTING.value, "verdict": Verdict.PENDING.value,
        "queue_status": "running", "adapter": "stub",
        "started_at": now - 10.0, "created_at": now - 10.0,
    })
    store.add_attempt(t_raced, None, reason="dispatch", state="starting")
    # Simulate a Worker job binding arriving right before converge_stalled_starting runs!
    assert store.bind_attempt_job(t_raced, "job-arrived-in-time") is True
    raced_result = store.converge_stalled_starting(
        t_raced, cutoff_ts=now - 0.1, warning="should-not-apply", now=now)
    assert raced_result is None
    assert store.get(t_raced)["state"] == TaskState.STARTING.value
    assert store.get(t_raced)["worker_job_id"] == "job-arrived-in-time"
    # Bind adapter job so refresh_known_jobs sees it cleanly.
    adapter.jobs["job-arrived-in-time"] = {
        "task_id": t_raced, "state": TaskState.RUNNING, "cwd": str(repo),
    }

    runtime = ControlPlaneRuntime(
        plane,
        RuntimeConfig(
            known_refresh_interval_s=0.1,
            dispatch_interval_s=0.1,
            orphan_scan_interval_s=60.0,
            starting_timeout_s=0.1,
        ),
        wall_clock=lambda: now,
    )
    cycle = runtime.run_due(force=True)
    assert cycle["known_jobs"]["stalled_starting_converged"] == 1

    # Verify Task A converged cleanly & deterministically.
    a = store.get(t_stalled)
    assert a["state"] == TaskState.FAILED.value
    assert a["verdict"] == Verdict.REJECTED.value
    assert a["queue_status"] == "needs_human"
    assert (a.get("metadata") or {}).get("starting_stalled") is True
    assert any(w.startswith("STARTING_STALLED_TIMEOUT:") for w in a["warnings"])
    events = store.events(t_stalled)
    assert any(e["type"] == "starting_stalled_timeout" for e in events)
    att_after = store.get_attempt(att_stalled["id"])
    assert att_after["state"] == "failed" and att_after["ended_at"] is not None
    status_view = service.get_task_status(t_stalled)
    assert "starting_stalled" in status_view["attention_flags"]

    # Verify Task B (within timeout), Task C (bound job), Task D (raced) untouched!
    assert store.get(t_fresh)["state"] == TaskState.STARTING.value
    assert store.get(t_bound)["state"] == TaskState.STARTING.value
    assert store.get(t_raced)["state"] == TaskState.RUNNING.value
    db.close()
