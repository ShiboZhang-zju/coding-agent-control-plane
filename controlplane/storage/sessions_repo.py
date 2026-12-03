"""Session reference registry persistence methods for TaskStore."""
from __future__ import annotations

import sqlite3
import time
import uuid
from typing import Any

from .schema import SessionBindingConflict, SessionBindingError, _synchronized


class _SessionsMixin:
    @_synchronized
    def record_session_reference(self, project_id: str, *, workspace_id: str | None,
                                 node_id: str = "local",
                                 worker_instance_id: str | None, adapter: str | None,
                                 session_id: str | None, work_item_id: str | None,
                                 attempt_id: str | None) -> dict:
        """Record one fully observed session binding.

        M1 used this method to write NULL placeholders before a Worker existed.
        Those rows were not sessions and could later overwrite Attempt history.
        M3 deliberately rejects incomplete calls; callers must bind from a real
        Snapshot through :meth:`observe_session_reference`.
        """
        if not all((workspace_id, worker_instance_id, adapter, session_id,
                    work_item_id, attempt_id)):
            raise SessionBindingError(
                "a session reference requires project/workspace/node/worker/adapter/"
                "session/work-item/attempt; enqueue-time placeholders are forbidden")
        attempt = self._conn.execute(
            "SELECT work_item_id, worker_job_id FROM attempts WHERE id=?",
            (attempt_id,)).fetchone()
        if not attempt or not attempt["worker_job_id"]:
            raise SessionBindingError(
                f"attempt {attempt_id} has no observed worker job")
        if attempt["work_item_id"] != work_item_id:
            raise SessionBindingError(
                f"attempt {attempt_id} belongs to {attempt['work_item_id']}, "
                f"not {work_item_id}")
        item = self._conn.execute(
            "SELECT project_id, workspace_id FROM work_items WHERE id=?",
            (work_item_id,)).fetchone()
        workspace = self._conn.execute(
            "SELECT project_id, node_id FROM workspaces WHERE id=?",
            (workspace_id,)).fetchone()
        if (not item or item["project_id"] != project_id
                or item["workspace_id"] != workspace_id):
            raise SessionBindingError(
                "requested project/workspace does not match the WorkItem ownership")
        if (not workspace or workspace["project_id"] != project_id
                or workspace["node_id"] != node_id):
            raise SessionBindingError(
                "requested project/node does not match the Workspace ownership")
        result = self.observe_session_reference(
            work_item_id=work_item_id, worker_job_id=attempt["worker_job_id"],
            node_id=node_id, worker_instance_id=worker_instance_id,
            adapter=adapter, session_id=session_id)
        return result

    @_synchronized
    def observe_session_reference(self, *, work_item_id: str,
                                  worker_job_id: str,
                                  node_id: str,
                                  worker_instance_id: str,
                                  adapter: str,
                                  session_id: str) -> dict:
        """Atomically bind a real Snapshot to its exact Attempt.

        ``worker_job_id`` is the lookup key on purpose.  Using the WorkItem's
        ``current_attempt_id`` would attach a late Snapshot to a newer retry.
        Every ownership edge is checked before insert, and an Attempt's session
        identity is immutable once observed.
        """
        self.assert_writable("observe_session_reference")
        if not all((work_item_id, worker_job_id, node_id, worker_instance_id,
                    adapter, session_id)):
            raise SessionBindingError("observed session binding fields must not be empty")

        item = self._conn.execute(
            "SELECT id, project_id, workspace_id, adapter FROM work_items WHERE id=?",
            (work_item_id,)).fetchone()
        if not item:
            raise SessionBindingError(f"no work item {work_item_id}")
        project_id = item["project_id"]
        workspace_id = item["workspace_id"]
        if not project_id or not workspace_id:
            raise SessionBindingError(
                f"work item {work_item_id} is not bound to a project workspace")

        project = self._conn.execute(
            "SELECT id FROM projects WHERE id=?", (project_id,)).fetchone()
        workspace = self._conn.execute(
            "SELECT id, project_id, node_id FROM workspaces WHERE id=?",
            (workspace_id,)).fetchone()
        attempt = self._conn.execute(
            "SELECT id, work_item_id, worker_job_id FROM attempts "
            "WHERE worker_job_id=? ORDER BY created_at DESC LIMIT 1",
            (worker_job_id,)).fetchone()
        if not project:
            raise SessionBindingError(f"session binding project was deleted: {project_id}")
        if not workspace:
            raise SessionBindingError(f"session binding workspace was deleted: {workspace_id}")
        if workspace["project_id"] != project_id:
            raise SessionBindingError(
                f"workspace {workspace_id} belongs to {workspace['project_id']}, not {project_id}")
        if workspace["node_id"] != node_id:
            raise SessionBindingError(
                f"workspace {workspace_id} is on node {workspace['node_id']!r}, "
                f"not observed node {node_id!r}")
        if not attempt:
            raise SessionBindingError(f"no attempt for worker job {worker_job_id}")
        if attempt["work_item_id"] != work_item_id:
            raise SessionBindingError(
                f"worker job {worker_job_id} belongs to work item "
                f"{attempt['work_item_id']}, not {work_item_id}")
        if item["adapter"] and item["adapter"] != adapter:
            raise SessionBindingError(
                f"work item adapter {item['adapter']!r} does not match {adapter!r}")

        return self._record_observed_session(
            project_id=project_id, workspace_id=workspace_id, node_id=node_id,
            worker_instance_id=worker_instance_id, adapter=adapter,
            session_id=session_id, work_item_id=work_item_id,
            attempt_id=attempt["id"])

    def _record_observed_session(self, *, project_id: str, workspace_id: str,
                                 node_id: str, worker_instance_id: str,
                                 adapter: str, session_id: str,
                                 work_item_id: str, attempt_id: str) -> dict:
        """Insert/update after ownership validation; caller holds ``_lock``."""
        self.assert_writable("record_session_reference")
        now = time.time()
        existing = self._conn.execute(
            "SELECT * FROM session_references WHERE attempt_id=? "
            "ORDER BY created_at ASC LIMIT 1", (attempt_id,)).fetchone()
        expected = {
            "project_id": project_id, "workspace_id": workspace_id,
            "node_id": node_id, "worker_instance_id": worker_instance_id,
            "adapter": adapter, "session_id": session_id,
            "work_item_id": work_item_id, "attempt_id": attempt_id,
        }
        if existing:
            mismatches = {
                key: (existing[key], value) for key, value in expected.items()
                if existing[key] != value
            }
            if mismatches:
                raise SessionBindingConflict(
                    f"attempt {attempt_id} already has another session binding: {mismatches}")
            self._conn.execute(
                "UPDATE session_references SET updated_at=? WHERE id=?",
                (now, existing["id"]))
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM session_references WHERE id=?", (existing["id"],)).fetchone()
            return dict(row)

        ref_id = "sr-" + uuid.uuid4().hex[:10]
        try:
            self._conn.execute(
                "INSERT INTO session_references (id, project_id, workspace_id, node_id,"
                " worker_instance_id, adapter, session_id, work_item_id, attempt_id,"
                " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (ref_id, project_id, workspace_id, node_id, worker_instance_id,
                 adapter, session_id, work_item_id, attempt_id, now, now))
            self._conn.commit()
        except sqlite3.IntegrityError:
            # Another process may have won the unique-attempt race.  Re-read and
            # apply the same immutable comparison instead of silently accepting it.
            self._conn.rollback()
            raced = self._conn.execute(
                "SELECT * FROM session_references WHERE attempt_id=? "
                "ORDER BY created_at ASC LIMIT 1", (attempt_id,)).fetchone()
            if raced and all(raced[key] == value for key, value in expected.items()):
                return dict(raced)
            raise SessionBindingConflict(
                f"attempt {attempt_id} was concurrently bound to another session")
        row = self._conn.execute(
            "SELECT * FROM session_references WHERE id=?", (ref_id,)).fetchone()
        return dict(row)

    @_synchronized
    def session_reference_for_attempt(self, attempt_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM session_references WHERE attempt_id=? "
            "ORDER BY created_at ASC LIMIT 1", (attempt_id,)).fetchone()
        return dict(row) if row else None

    @_synchronized
    def get_session_reference(self, reference_id: str) -> dict | None:
        """Read one durable SessionReference by id.

        SessionReference remains an execution relation, not a source of task
        truth.  The caller must still validate its project/task/attempt chain.
        """
        row = self._conn.execute(
            "SELECT * FROM session_references WHERE id=?", (reference_id,)).fetchone()
        return dict(row) if row else None

    @_synchronized
    def attempt_for_worker_job(self, worker_job_id: str) -> dict | None:
        """The most recent Attempt bound to one Worker job (read-only lookup).

        Used to attribute a late Snapshot to the Attempt it actually belongs
        to, instead of whatever attempt happens to be current now.
        """
        if not worker_job_id:
            return None
        row = self._conn.execute(
            "SELECT * FROM attempts WHERE worker_job_id=? "
            "ORDER BY created_at DESC LIMIT 1", (worker_job_id,)).fetchone()
        return dict(row) if row else None

    @_synchronized
    def session_references(self, project_id: str, limit: int = 50) -> list[dict]:
        rows = self._conn.execute(
            "SELECT sr.*, p.id AS linked_project, w.project_id AS workspace_project, "
            "w.node_id AS workspace_node, wi.project_id AS work_item_project, "
            "wi.adapter AS work_item_adapter, a.work_item_id AS attempt_work_item "
            "FROM session_references sr "
            "LEFT JOIN projects p ON p.id=sr.project_id "
            "LEFT JOIN workspaces w ON w.id=sr.workspace_id "
            "LEFT JOIN work_items wi ON wi.id=sr.work_item_id "
            "LEFT JOIN attempts a ON a.id=sr.attempt_id "
            "WHERE sr.project_id=? ORDER BY sr.created_at DESC LIMIT ?",
            (project_id, limit)).fetchall()
        out = []
        for row in rows:
            ref = dict(row)
            if not ref.get("session_id") or not ref.get("attempt_id"):
                status = "legacy_placeholder"
            elif not ref.pop("linked_project", None):
                status = "dangling_project"
            elif ref.pop("workspace_project", None) != ref["project_id"]:
                status = "dangling_or_mismatched_workspace"
            elif not ref.get("node_id"):
                status = "legacy_unscoped_node"
            elif ref.pop("workspace_node", None) != ref["node_id"]:
                status = "mismatched_node"
            elif ref.pop("work_item_project", None) != ref["project_id"]:
                status = "dangling_or_mismatched_work_item"
            elif ref.pop("work_item_adapter", None) not in (None, ref.get("adapter")):
                status = "mismatched_adapter"
            elif ref.pop("attempt_work_item", None) != ref["work_item_id"]:
                status = "dangling_or_mismatched_attempt"
            else:
                status = "bound"
            # Remove any join-only fields left by an earlier branch.
            for key in ("linked_project", "workspace_project", "workspace_node",
                        "work_item_project", "work_item_adapter",
                        "attempt_work_item"):
                ref.pop(key, None)
            ref["binding_status"] = status
            out.append(ref)
        return out
