"""WorkItem, Project, Workspace, and Attempt repository over a shared Database."""
from __future__ import annotations

import sqlite3
import time
import uuid
from collections.abc import Callable
from typing import Any

from controlplane.db import Database
from controlplane.repos import (
    COLUMNS,
    JSON_FIELDS,
    LIST_FIELDS,
    _dump,
    _load,
    _synchronized,
)


class WorkItemRepo:
    """Projects, workspaces, work items, and run attempts."""

    def __init__(self, db: Database, *, assert_writable: Callable[[str], None]):
        self._db = db
        self._lock = db.lock
        self._conn = db.conn
        self._assert_writable = assert_writable

    def transaction(self):
        return self._db.transaction()

    # ------------------------------------------------------------------ #
    # id & row helpers
    # ------------------------------------------------------------------ #
    @staticmethod
    def new_task_id() -> str:
        return "cp-" + uuid.uuid4().hex[:12]

    @staticmethod
    def new_attempt_id() -> str:
        return "at-" + uuid.uuid4().hex[:10]

    @staticmethod
    def new_project_id() -> str:
        return "prj-" + uuid.uuid4().hex[:10]

    def _row_to_record(self, row: sqlite3.Row) -> dict:
        rec = {k: row[k] for k in row.keys()}
        for field in JSON_FIELDS:
            default = [] if field in LIST_FIELDS else {}
            rec[field] = _load(rec.get(field), default)
        rec["task_id"] = rec["id"]
        rec["worker_job_id"] = None
        cur = rec.get("current_attempt_id")
        if cur:
            a = self._conn.execute(
                "SELECT worker_job_id FROM attempts WHERE id=?", (cur,)
            ).fetchone()
            if a:
                rec["worker_job_id"] = a["worker_job_id"]
        return rec

    @staticmethod
    def _row_to_project(row: sqlite3.Row) -> dict:
        project = dict(row)
        project["policy"] = _load(project.get("policy"), {})
        project["active"] = bool(project.get("active"))
        return project

    @staticmethod
    def _row_to_workspace(row: sqlite3.Row) -> dict:
        workspace = dict(row)
        workspace["capabilities"] = _load(workspace.get("capabilities"), {})
        workspace["is_default"] = bool(workspace.get("is_default"))
        workspace["active"] = bool(workspace.get("active"))
        return workspace

    # ------------------------------------------------------------------ #
    # projects & workspaces
    # ------------------------------------------------------------------ #
    def backfill_default_workspaces(self) -> None:
        try:
            rows = self._conn.execute(
                "SELECT id, root, default_adapter FROM projects"
            ).fetchall()
        except sqlite3.Error:
            return
        with self.transaction():
            for row in rows:
                try:
                    self._ensure_default_workspace_row(
                        row["id"], row["root"], row["default_adapter"]
                    )
                except sqlite3.Error:
                    continue

    def _ensure_default_workspace_row(
        self, project_id: str, root: str, adapter: str | None
    ) -> dict:
        existing = self._conn.execute(
            "SELECT * FROM workspaces WHERE project_id=? AND node_id='local' "
            "AND local_root=? ORDER BY is_default DESC LIMIT 1",
            (project_id, root),
        ).fetchone()
        now = time.time()
        if existing:
            if not existing["is_default"]:
                self._conn.execute(
                    "UPDATE workspaces SET is_default=1, updated_at=? WHERE id=?",
                    (now, existing["id"]),
                )
            return dict(existing)
        workspace_id = "ws-" + uuid.uuid4().hex[:10]
        self._conn.execute(
            "INSERT INTO workspaces (id, project_id, node_id, local_root, adapter,"
            " capabilities, is_default, active, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                workspace_id, project_id, "local", root, adapter,
                _dump({"execution": "local", "remote_dispatch": False}),
                1, 1, now, now,
            ),
        )
        return {
            "id": workspace_id, "project_id": project_id, "node_id": "local",
            "local_root": root, "adapter": adapter, "is_default": 1,
            "active": 1, "created_at": now, "updated_at": now,
        }

    @_synchronized
    def register_project(
        self, name: str, root: str, default_adapter: str, *,
        policy: dict | None = None, concurrency_limit: int = 2,
        active: bool = True,
    ) -> dict:
        self._assert_writable("register_project")
        if concurrency_limit <= 0:
            raise ValueError("project concurrency_limit must be positive")
        by_name = self._conn.execute(
            "SELECT * FROM projects WHERE name=?", (name,)
        ).fetchone()
        by_root = self._conn.execute(
            "SELECT * FROM projects WHERE root=?", (root,)
        ).fetchone()
        if by_name and by_name["root"] != root:
            raise ValueError(f"project name already registered for another root: {name}")
        if by_root and by_root["name"] != name:
            raise ValueError(
                f"project root already registered as {by_root['name']}: {root}"
            )

        now = time.time()
        with self.transaction() as conn:
            existing = by_name or by_root
            if existing:
                project_id = existing["id"]
                conn.execute(
                    "UPDATE projects SET default_adapter=?, policy=?, "
                    "concurrency_limit=?, active=?, updated_at=? WHERE id=?",
                    (
                        default_adapter, _dump(policy or {}), concurrency_limit,
                        int(active), now, project_id,
                    ),
                )
            else:
                project_id = self.new_project_id()
                conn.execute(
                    "INSERT INTO projects "
                    "(id, name, root, default_adapter, policy, concurrency_limit, "
                    "active, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        project_id, name, root, default_adapter, _dump(policy or {}),
                        concurrency_limit, int(active), now, now,
                    ),
                )
            self._ensure_default_workspace_row(project_id, root, default_adapter)
        row = self._conn.execute(
            "SELECT * FROM projects WHERE id=?", (project_id,)
        ).fetchone()
        return self._row_to_project(row)

    @_synchronized
    def get_project(self, project_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM projects WHERE id=?", (project_id,)
        ).fetchone()
        return self._row_to_project(row) if row else None

    @_synchronized
    def project_by_name(self, name: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM projects WHERE name=?", (name,)
        ).fetchone()
        return self._row_to_project(row) if row else None

    @_synchronized
    def all_projects(self) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM projects ORDER BY name ASC"
        ).fetchall()
        return [self._row_to_project(row) for row in rows]

    @_synchronized
    def set_project_active(self, project_id: str, active: bool) -> dict:
        self._assert_writable("set_project_active")
        with self.transaction() as conn:
            cur = conn.execute(
                "UPDATE projects SET active=?, updated_at=? WHERE id=?",
                (int(active), time.time(), project_id),
            )
            if cur.rowcount != 1:
                raise KeyError(f"no project {project_id}")
        row = self._conn.execute(
            "SELECT * FROM projects WHERE id=?", (project_id,)
        ).fetchone()
        return self._row_to_project(row)

    @_synchronized
    def ensure_default_workspace(self, project_id: str) -> dict:
        project = self.get_project(project_id)
        if not project:
            raise KeyError(f"no project {project_id}")
        with self.transaction():
            row = self._ensure_default_workspace_row(
                project_id, project["root"], project.get("default_adapter")
            )
        return self._row_to_workspace(row)

    @_synchronized
    def register_workspace(
        self, project_id: str, local_root: str, *, node_id: str = "local",
        adapter: str | None = None, capabilities: dict | None = None,
        is_default: bool = False, active: bool = True,
    ) -> dict:
        self._assert_writable("register_workspace")
        if not self.get_project(project_id):
            raise KeyError(f"no project {project_id}")
        caps = {
            "execution": "local" if node_id == "local" else "declared",
            "remote_dispatch": False,
            **(capabilities or {}),
        }
        now = time.time()
        with self.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM workspaces WHERE project_id=? AND node_id=? AND local_root=?",
                (project_id, node_id, local_root),
            ).fetchone()
            if existing:
                conn.execute(
                    "UPDATE workspaces SET adapter=?, capabilities=?, active=?, updated_at=?"
                    " WHERE id=?",
                    (adapter, _dump(caps), int(active), now, existing["id"]),
                )
                workspace_id = existing["id"]
            else:
                workspace_id = "ws-" + uuid.uuid4().hex[:10]
                conn.execute(
                    "INSERT INTO workspaces (id, project_id, node_id, local_root, adapter,"
                    " capabilities, is_default, active, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        workspace_id, project_id, node_id, local_root, adapter,
                        _dump(caps), 0, int(active), now, now,
                    ),
                )
            if is_default:
                conn.execute(
                    "UPDATE workspaces SET is_default=0 WHERE project_id=?",
                    (project_id,),
                )
                conn.execute(
                    "UPDATE workspaces SET is_default=1 WHERE id=?",
                    (workspace_id,),
                )
        row = self._conn.execute(
            "SELECT * FROM workspaces WHERE id=?", (workspace_id,)
        ).fetchone()
        return self._row_to_workspace(row)

    @_synchronized
    def workspaces(self, project_id: str) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM workspaces WHERE project_id=? "
            "ORDER BY is_default DESC, created_at ASC",
            (project_id,),
        ).fetchall()
        return [self._row_to_workspace(row) for row in rows]

    @_synchronized
    def default_workspace(self, project_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM workspaces WHERE project_id=? AND is_default=1 "
            "ORDER BY created_at ASC LIMIT 1",
            (project_id,),
        ).fetchone()
        return self._row_to_workspace(row) if row else None

    @_synchronized
    def workspace_for_root(self, project_id: str, local_root: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM workspaces WHERE project_id=? AND local_root=? "
            "ORDER BY is_default DESC LIMIT 1",
            (project_id, local_root),
        ).fetchone()
        return self._row_to_workspace(row) if row else None

    @_synchronized
    def get_workspace(self, workspace_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM workspaces WHERE id=?", (workspace_id,)
        ).fetchone()
        return self._row_to_workspace(row) if row else None

    # ------------------------------------------------------------------ #
    # work items
    # ------------------------------------------------------------------ #
    def create_work_item(self, record: dict) -> tuple[dict, bool]:
        key = record.get("idempotency_key") or None
        with self._lock:
            if key:
                existing = self.by_idempotency_key(key)
                if existing:
                    return existing, False
            try:
                created = self.create(record)
                return created, True
            except sqlite3.IntegrityError:
                if key:
                    existing = self.by_idempotency_key(key)
                    if existing:
                        return existing, False
                raise

    @_synchronized
    def create(self, record: dict) -> dict:
        task_id = record["task_id"]
        now = time.time()
        values = {
            "id": task_id,
            "title": record.get("title"),
            "prompt": record.get("prompt"),
            "cwd": record.get("cwd"),
            "mode": record.get("mode"),
            "isolation": record.get("isolation"),
            "idempotency_key": record.get("idempotency_key") or None,
            "state": record.get("state"),
            "verdict": record.get("verdict"),
            "policy": _dump(record.get("policy")),
            "assertions": _dump(record.get("assertions") or []),
            "baseline": _dump(record.get("baseline")),
            "warnings": _dump(record.get("warnings") or []),
            "metadata": _dump(record.get("metadata") or {}),
            "current_attempt_id": record.get("current_attempt_id"),
            "created_at": record.get("created_at", now),
            "updated_at": now,
            "session_id": record.get("session_id"),
            "pid": record.get("pid"),
            "worktree": record.get("worktree"),
            "branch": record.get("branch"),
            "head_commit": record.get("head_commit"),
            "detail": record.get("detail"),
            "started_at": record.get("started_at"),
            "finished_at": record.get("finished_at"),
            "artifacts": _dump(record.get("artifacts") or []),
            "assertion_results": _dump(record.get("assertion_results") or []),
            "worker_metadata": _dump(record.get("worker_metadata") or {}),
            "adapter": record.get("adapter") or (record.get("metadata") or {}).get("adapter"),
            "queue_status": record.get("queue_status"),
            "priority": int(record.get("priority") or 0),
            "task_digest": record.get("task_digest"),
            "dispatch_claim_owner": record.get("dispatch_claim_owner"),
            "dispatch_claimed_at": record.get("dispatch_claimed_at"),
            "project_id": record.get("project_id"),
            "workspace_id": record.get("workspace_id"),
            "original_task": record.get("original_task"),
            "effective_prompt": record.get("effective_prompt"),
            "context_version": record.get("context_version"),
            "context_entry_refs": _dump(record.get("context_entry_refs") or []),
        }
        cols = ", ".join(COLUMNS)
        marks = ", ".join(f":{c}" for c in COLUMNS)
        with self.transaction() as conn:
            conn.execute(f"INSERT INTO work_items ({cols}) VALUES ({marks})", values)
            job_id = record.get("worker_job_id")
            if job_id:
                self.add_attempt(task_id, job_id, reason="dispatch")
        return self.get(task_id) or record

    @_synchronized
    def update(self, task_id: str, **patch: Any) -> dict:
        job_id = patch.pop("worker_job_id", "__keep__")
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM work_items WHERE id=?", (task_id,)
            ).fetchone()
            if row is None:
                self.create({"task_id": task_id, **patch})
            sets, values = [], {}
            for key, value in patch.items():
                if key in JSON_FIELDS:
                    col = key
                    values[col] = _dump(value)
                elif key in COLUMNS:
                    col = key
                    values[col] = value
                else:
                    continue
                sets.append(f"{col} = :{col}")
            values["updated_at"] = time.time()
            sets.append("updated_at = :updated_at")
            values["id"] = task_id
            if sets:
                conn.execute(
                    f"UPDATE work_items SET {', '.join(sets)} WHERE id = :id", values
                )
            if job_id != "__keep__" and job_id:
                current = self.get(task_id)
                if not current or current.get("worker_job_id") != job_id:
                    if not self.bind_attempt_job(task_id, job_id):
                        self.add_attempt(task_id, job_id, reason="state-change")
        return self.get(task_id) or {}

    @_synchronized
    def get(self, task_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM work_items WHERE id=?", (task_id,)
        ).fetchone()
        return self._row_to_record(row) if row else None

    @_synchronized
    def all(self) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM work_items ORDER BY created_at ASC"
        ).fetchall()
        return [self._row_to_record(r) for r in rows]

    @_synchronized
    def by_job(self, worker_job_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT work_item_id FROM attempts WHERE worker_job_id=? "
            "ORDER BY created_at DESC LIMIT 1",
            (worker_job_id,),
        ).fetchone()
        return self.get(row["work_item_id"]) if row else None

    @_synchronized
    def work_items_for_project(self, project_id: str, limit: int = 200) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM work_items WHERE project_id=? "
            "ORDER BY created_at DESC LIMIT ?",
            (project_id, limit),
        ).fetchall()
        return [self._row_to_record(r) for r in rows]

    @_synchronized
    def by_idempotency_key(self, key: str) -> dict | None:
        if not key:
            return None
        row = self._conn.execute(
            "SELECT * FROM work_items WHERE idempotency_key=?", (key,)
        ).fetchone()
        return self._row_to_record(row) if row else None

    @_synchronized
    def active_count(self, adapter: str, project_id: str | None = None) -> int:
        sql = (
            "SELECT COUNT(*) FROM work_items WHERE adapter=? "
            "AND queue_status IN ('dispatching','running')"
        )
        params: list[Any] = [adapter]
        if project_id:
            sql += " AND project_id=?"
            params.append(project_id)
        row = self._conn.execute(sql, params).fetchone()
        return int(row[0] if row else 0)

    @_synchronized
    def claim_next_ready(
        self, adapter: str, owner: str, concurrency_limit: int
    ) -> dict | None:
        if concurrency_limit <= 0:
            return None
        with self.transaction() as conn:
            active = conn.execute(
                "SELECT COUNT(*) FROM work_items WHERE adapter=? "
                "AND queue_status IN ('dispatching','running')",
                (adapter,),
            ).fetchone()
            if int(active[0] if active else 0) >= concurrency_limit:
                return None
            rows = conn.execute(
                "SELECT id, project_id FROM work_items "
                "WHERE adapter=? AND queue_status='ready' "
                "ORDER BY priority DESC, created_at ASC",
                (adapter,),
            ).fetchall()
            selected = None
            for row in rows:
                project_id = row["project_id"]
                if project_id:
                    project = conn.execute(
                        "SELECT active, concurrency_limit FROM projects WHERE id=?",
                        (project_id,),
                    ).fetchone()
                    if not project or not bool(project["active"]):
                        continue
                    project_active = conn.execute(
                        "SELECT COUNT(*) FROM work_items WHERE project_id=? "
                        "AND queue_status IN ('dispatching','running')",
                        (project_id,),
                    ).fetchone()
                    if int(project_active[0] if project_active else 0) >= int(
                        project["concurrency_limit"]
                    ):
                        continue
                selected = row
                break
            if not selected:
                return None
            claimed_at = time.time()
            cur = conn.execute(
                "UPDATE work_items SET queue_status='dispatching', "
                "dispatch_claim_owner=?, dispatch_claimed_at=?, updated_at=? "
                "WHERE id=? AND queue_status='ready'",
                (owner, claimed_at, claimed_at, selected["id"]),
            )
            if cur.rowcount != 1:
                return None
            claimed_id = selected["id"]
        return self.get(claimed_id)

    @_synchronized
    def promote_deferred_queue(
        self, task_id: str, from_status: str, to_status: str = "ready"
    ) -> bool:
        self._assert_writable("promote_deferred_queue")
        with self.transaction() as conn:
            cur = conn.execute(
                "UPDATE work_items SET queue_status=?, dispatch_claim_owner=NULL,"
                " dispatch_claimed_at=NULL, updated_at=? "
                "WHERE id=? AND queue_status=?",
                (to_status, time.time(), task_id, from_status),
            )
        return cur.rowcount == 1

    @_synchronized
    def release_approved_queue(self, digest: str) -> int:
        with self.transaction() as conn:
            cur = conn.execute(
                "UPDATE work_items SET queue_status='ready', updated_at=? "
                "WHERE task_digest=? AND queue_status='needs_approval'",
                (time.time(), digest),
            )
        return cur.rowcount

    @_synchronized
    def converge_stalled_starting(
        self, task_id: str, *, cutoff_ts: float, warning: str,
        event_payload: dict | None = None, now: float | None = None,
    ) -> dict | None:
        self._assert_writable("converge_stalled_starting")
        ts = float(time.time() if now is None else now)
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM work_items WHERE id=?", (task_id,)
            ).fetchone()
            if row is None or row["state"] != "starting":
                return None
            bound = conn.execute(
                "SELECT 1 FROM attempts WHERE work_item_id=? "
                "AND worker_job_id IS NOT NULL AND TRIM(worker_job_id) != '' "
                "LIMIT 1",
                (task_id,),
            ).fetchone()
            if bound is not None:
                return None
            ref_ts = (
                row["started_at"]
                or row["dispatch_claimed_at"]
                or row["updated_at"]
                or row["created_at"]
                or 0.0
            )
            if float(ref_ts) > float(cutoff_ts):
                return None
            warnings = _load(row["warnings"], [])
            if warning not in warnings:
                warnings = [*warnings, warning]
            metadata = _load(row["metadata"], {})
            metadata = {
                **metadata,
                "starting_stalled": True,
                "starting_stalled_at": ts,
            }
            cur = conn.execute(
                "UPDATE work_items "
                "SET state='failed', verdict='rejected', queue_status='needs_human', "
                "    finished_at=?, updated_at=?, dispatch_claim_owner=NULL, "
                "    dispatch_claimed_at=NULL, warnings=?, metadata=? "
                "WHERE id=? AND state='starting' "
                "  AND COALESCE(started_at, dispatch_claimed_at, updated_at, created_at, 0) <= ? "
                "  AND NOT EXISTS ("
                "      SELECT 1 FROM attempts "
                "      WHERE work_item_id=work_items.id "
                "        AND worker_job_id IS NOT NULL AND TRIM(worker_job_id) != ''"
                "  )",
                (ts, ts, _dump(warnings), _dump(metadata), task_id, float(cutoff_ts)),
            )
            if cur.rowcount != 1:
                return None
            attempt_id = row["current_attempt_id"]
            if attempt_id:
                conn.execute(
                    "UPDATE attempts SET state='failed', ended_at=? "
                    "WHERE id=? AND ended_at IS NULL",
                    (ts, attempt_id),
                )
            conn.execute(
                "INSERT INTO events (work_item_id, attempt_id, type, payload, created_at) "
                "VALUES (?,?,?,?,?)",
                (task_id, attempt_id, "starting_stalled_timeout",
                 _dump(event_payload or {}), ts),
            )
        return self.get(task_id)

    @_synchronized
    def clear(self) -> None:
        with self.transaction() as conn:
            for table in (
                "approvals", "evidence", "events", "attempts",
                "session_references", "workspaces",
                "context_update_receipts",
                "project_context_revisions", "project_context_entries",
                "project_context_state", "work_items", "projects",
            ):
                conn.execute(f"DELETE FROM {table}")

    # ------------------------------------------------------------------ #
    # attempts
    # ------------------------------------------------------------------ #
    @_synchronized
    def add_attempt(
        self, task_id: str, worker_job_id: str | None, reason: str = "",
        state: str | None = None,
    ) -> dict:
        attempt = {
            "id": self.new_attempt_id(),
            "work_item_id": task_id,
            "worker_job_id": worker_job_id,
            "state": state,
            "reason": reason,
            "created_at": time.time(),
        }
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO attempts (id, work_item_id, worker_job_id, state, reason, created_at)"
                " VALUES (:id, :work_item_id, :worker_job_id, :state, :reason, :created_at)",
                attempt,
            )
            conn.execute(
                "UPDATE work_items SET current_attempt_id=?, updated_at=? WHERE id=?",
                (attempt["id"], time.time(), task_id),
            )
        return attempt

    @_synchronized
    def bind_attempt_job(self, task_id: str, worker_job_id: str) -> bool:
        rec = self.get(task_id) or {}
        attempt_id = rec.get("current_attempt_id")
        if not attempt_id:
            return False
        with self.transaction() as conn:
            cur = conn.execute(
                "UPDATE attempts SET worker_job_id=? "
                "WHERE id=? AND worker_job_id IS NULL",
                (worker_job_id, attempt_id),
            )
        return cur.rowcount == 1

    @_synchronized
    def attempts(self, task_id: str, limit: int | None = None) -> list[dict]:
        sql = "SELECT * FROM attempts WHERE work_item_id=? ORDER BY created_at ASC"
        params: list[Any] = [task_id]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    @_synchronized
    def get_attempt(self, attempt_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM attempts WHERE id=?", (attempt_id,)
        ).fetchone()
        return dict(row) if row else None

    @_synchronized
    def close_attempt(self, attempt_id: str, state: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE attempts SET state=?, ended_at=? WHERE id=?",
                (state, time.time(), attempt_id),
            )

    @_synchronized
    def mark_attempt(self, attempt_id: str, state: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE attempts SET state=? WHERE id=?", (state, attempt_id)
            )
