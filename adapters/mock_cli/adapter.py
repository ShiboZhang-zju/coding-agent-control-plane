"""Minimal deterministic second WorkerAdapter to prove vendor-neutral boundaries.

Uses a completely distinct bookkeeping directory (``.mockworker/``) and
independent structured outcome format with zero shared code or text patterns
with any other vendor adapter.  Pure Python standard library only.
"""
from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from adapters.base import (
    Capability,
    CapabilityLevel,
    DispatchRequest,
    DispatchResult,
    TaskEvent,
    TaskSnapshot,
    TaskState,
    UnsupportedOperation,
)


@dataclass
class MockJobOutcome:
    """Deterministic scripted result for one MockCLIAdapter execution."""

    state: TaskState = TaskState.SUCCEEDED
    files_to_write: dict[str, str] = field(default_factory=dict)
    bookkeeping_files: dict[str, str] = field(default_factory=dict)
    summary: str = "mock-cli-completed"
    warnings: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    session_id: str | None = None
    worktree: str | None = None


class MockCLIAdapter:
    """Deterministic in-process CLI worker adapter with custom bookkeeping prefix."""

    name = "mock-cli"
    BOOKKEEPING_DIR = ".mockworker"

    def __init__(
        self,
        handler: Callable[[DispatchRequest], MockJobOutcome] | None = None,
        *,
        auto_settle: bool = True,
    ):
        self._handler = handler
        self._auto_settle = bool(auto_settle)
        self._jobs: dict[str, dict[str, Any]] = {}
        self._events: list[TaskEvent] = []

    def bookkeeping_prefixes(self) -> tuple[str, ...]:
        """MockCLIAdapter stores its private run traces under ``.mockworker/``."""
        return (f"{self.BOOKKEEPING_DIR}/",)

    def capabilities(self) -> dict[str, Capability]:
        return {
            "task_dispatch": Capability("task_dispatch", CapabilityLevel.NATIVE),
            "status_query": Capability("status_query", CapabilityLevel.NATIVE),
            "bookkeeping_isolation": Capability(
                "bookkeeping_isolation", CapabilityLevel.ADAPTER,
                notes="declares .mockworker/ via bookkeeping_prefixes()",
            ),
        }

    def dispatch(self, request: DispatchRequest) -> DispatchResult:
        job_id = f"mcli-{uuid.uuid4().hex[:10]}"
        now = time.time()
        session_id = f"msess-{uuid.uuid4().hex[:8]}"
        self._jobs[job_id] = {
            "job_id": job_id,
            "task_id": request.task_id,
            "title": request.title,
            "cwd": request.cwd,
            "state": TaskState.RUNNING,
            "session_id": session_id,
            "started_at": now,
            "finished_at": None,
            "detail": "mock-cli-running",
            "warnings": [],
            "artifacts": [],
            "metadata": {"runner": "mock-cli", "format": "mcli.v1"},
            "worktree": None,
            "request": request,
        }
        self._events.append(TaskEvent(
            type="dispatched",
            task_id=request.task_id,
            worker_job_id=job_id,
            session_id=session_id,
            state=TaskState.RUNNING,
            ts=now,
            payload={"adapter": self.name},
        ))
        if self._auto_settle:
            self.settle(job_id)
        return DispatchResult(
            task_id=request.task_id,
            worker_job_id=job_id,
            accepted=True,
            raw={"mock_job_id": job_id, "schema": "mcli.v1"},
        )

    def settle(self, job_id: str, outcome: MockJobOutcome | None = None) -> TaskSnapshot:
        """Apply a scripted outcome (or invoke the configured handler) for ``job_id``."""
        job = self._jobs[job_id]
        request: DispatchRequest = job["request"]
        if outcome is None:
            outcome = (
                self._handler(request)
                if self._handler is not None
                else MockJobOutcome()
            )
        target_root = Path(outcome.worktree or job["cwd"])
        # Always write a vendor-specific bookkeeping trace under .mockworker/
        bookkeeping_dir = target_root / self.BOOKKEEPING_DIR
        bookkeeping_dir.mkdir(parents=True, exist_ok=True)
        trace_path = bookkeeping_dir / f"{job_id}.json"
        trace_path.write_text(
            json.dumps(
                {"job_id": job_id, "state": outcome.state.value, "summary": outcome.summary},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        for rel, content in outcome.bookkeeping_files.items():
            dest = bookkeeping_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")

        artifacts: list[str] = []
        for rel, content in outcome.files_to_write.items():
            dest = target_root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")
            artifacts.append(rel)

        now = time.time()
        job["state"] = outcome.state
        job["finished_at"] = now if outcome.state.terminal else None
        job["detail"] = outcome.summary
        job["warnings"] = list(outcome.warnings)
        job["artifacts"] = artifacts
        job["worktree"] = outcome.worktree
        if outcome.session_id:
            job["session_id"] = outcome.session_id
        job["metadata"] = {
            **job["metadata"],
            **outcome.metadata,
            "trace_file": f"{self.BOOKKEEPING_DIR}/{job_id}.json",
        }
        self._events.append(TaskEvent(
            type="terminal" if outcome.state.terminal else "state_changed",
            task_id=job["task_id"],
            worker_job_id=job_id,
            session_id=job["session_id"],
            state=outcome.state,
            ts=now,
            payload={"summary": outcome.summary},
        ))
        return self._to_snapshot(job)

    def _to_snapshot(self, job: dict[str, Any]) -> TaskSnapshot:
        return TaskSnapshot(
            task_id=job["task_id"],
            worker_job_id=job["job_id"],
            state=job["state"],
            title=job["title"],
            cwd=job["cwd"],
            session_id=job["session_id"],
            worktree=job["worktree"],
            started_at=job["started_at"],
            finished_at=job["finished_at"],
            detail=job["detail"],
            artifacts=list(job["artifacts"]),
            warnings=list(job["warnings"]),
            metadata=dict(job["metadata"]),
        )

    def get_task(self, task_id: str) -> TaskSnapshot:
        job = self._jobs.get(task_id)
        if job is None:
            for item in self._jobs.values():
                if item["task_id"] == task_id:
                    job = item
                    break
        if job is None:
            return TaskSnapshot(
                task_id=task_id, worker_job_id=None, state=TaskState.UNKNOWN
            )
        return self._to_snapshot(job)

    def list_tasks(self, include_terminal: bool = True) -> list[TaskSnapshot]:
        out = []
        for job in self._jobs.values():
            if not include_terminal and job["state"].terminal:
                continue
            out.append(self._to_snapshot(job))
        return out

    def stream_events(self, task_id: str | None = None) -> Iterable[TaskEvent]:
        if task_id is None:
            return list(self._events)
        return [ev for ev in self._events if ev.task_id == task_id]

    def cancel(self, task_id: str) -> TaskSnapshot:
        snap = self.get_task(task_id)
        if snap.worker_job_id and snap.worker_job_id in self._jobs:
            job = self._jobs[snap.worker_job_id]
            job["state"] = TaskState.CANCELLED
            job["finished_at"] = time.time()
            job["detail"] = "cancelled-by-controlplane"
            return self._to_snapshot(job)
        return snap

    def resume(self, task_id: str) -> TaskSnapshot:
        raise UnsupportedOperation("mock-cli does not support in-place resume")

    def respawn(self, task_id: str) -> TaskSnapshot:
        raise UnsupportedOperation("mock-cli does not support respawn")

    def request_approval(self, task_id: str, decision: str, note: str = "") -> dict:
        raise UnsupportedOperation("mock-cli has no external approval endpoint")

    def collect_artifacts(self, task_id: str) -> list[str]:
        job = self._jobs.get(task_id)
        if job is None:
            for item in self._jobs.values():
                if item["task_id"] == task_id:
                    job = item
                    break
        return list(job["artifacts"]) if job else []

    def reconcile(self) -> dict:
        return {"adapter": self.name, "jobs": len(self._jobs), "lost": []}
