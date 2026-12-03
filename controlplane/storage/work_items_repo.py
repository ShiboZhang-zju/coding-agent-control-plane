"""WorkItem, attempt, event, evidence, and approval persistence methods."""
from __future__ import annotations

import sqlite3
import time
import uuid
from typing import Any

from .schema import COLUMNS, JSON_FIELDS, _dump, _load, _synchronized


class _WorkItemsMixin:
    # ------------------------------------------------------------------ #
    # work items
    # ------------------------------------------------------------------ #
    def create_work_item(self, record: dict) -> tuple[dict, bool]:
        """Atomically insert a work item unless its idempotency key already exists.

        Returns (record, created). The uniqueness is enforced by a DB index, so two
        threads (or two processes) racing on the same key cannot both create a task
        even if the pre-check races as well.
        """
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
        self._conn.execute(f"INSERT INTO work_items ({cols}) VALUES ({marks})", values)
        self._conn.commit()
        job_id = record.get("worker_job_id")
        if job_id:
            self.add_attempt(task_id, job_id, reason="dispatch")
        return self.get(task_id) or record

    @_synchronized
    def update(self, task_id: str, **patch: Any) -> dict:
        job_id = patch.pop("worker_job_id", "__keep__")
        row = self._conn.execute("SELECT * FROM work_items WHERE id=?", (task_id,)).fetchone()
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
            self._conn.execute(f"UPDATE work_items SET {', '.join(sets)} WHERE id = :id", values)
            self._conn.commit()
        if job_id != "__keep__" and job_id:
            current = self.get(task_id)
            if not current or current.get("worker_job_id") != job_id:
                # Approval-gated dispatch pre-creates an attempt so the approval
                # reservation has a durable owner before a Worker job id exists.
                if not self.bind_attempt_job(task_id, job_id):
                    self.add_attempt(task_id, job_id, reason="state-change")
        return self.get(task_id) or {}

    @_synchronized
    def get(self, task_id: str) -> dict | None:
        row = self._conn.execute("SELECT * FROM work_items WHERE id=?", (task_id,)).fetchone()
        return self._row_to_record(row) if row else None

    @_synchronized
    def all(self) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM work_items ORDER BY created_at ASC").fetchall()
        return [self._row_to_record(r) for r in rows]

    @_synchronized
    def by_job(self, worker_job_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT work_item_id FROM attempts WHERE worker_job_id=? ORDER BY created_at DESC LIMIT 1",
            (worker_job_id,)).fetchone()
        return self.get(row["work_item_id"]) if row else None

    @_synchronized
    def work_items_for_project(self, project_id: str, limit: int = 200) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM work_items WHERE project_id=? "
            "ORDER BY created_at DESC LIMIT ?", (project_id, limit)).fetchall()
        return [self._row_to_record(r) for r in rows]

    @_synchronized
    def by_idempotency_key(self, key: str) -> dict | None:
        if not key:
            return None
        row = self._conn.execute(
            "SELECT * FROM work_items WHERE idempotency_key=?", (key,)).fetchone()
        return self._row_to_record(row) if row else None

    @_synchronized
    def active_count(self, adapter: str, project_id: str | None = None) -> int:
        """Attempts occupying an Adapter concurrency slot."""
        sql = ("SELECT COUNT(*) FROM work_items WHERE adapter=? "
               "AND queue_status IN ('dispatching','running')")
        params: list[Any] = [adapter]
        if project_id:
            sql += " AND project_id=?"
            params.append(project_id)
        row = self._conn.execute(sql, params).fetchone()
        return int(row[0] if row else 0)

    @_synchronized
    def claim_next_ready(self, adapter: str, owner: str,
                         concurrency_limit: int) -> dict | None:
        """Atomically claim the highest-priority ready work item.

        ``BEGIN IMMEDIATE`` serializes this decision across independent control
        processes. The database uniqueness constraint still protects request
        idempotency; this method additionally prevents two runtimes from
        dispatching the same queued row.
        """
        if concurrency_limit <= 0:
            return None
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            active = self._conn.execute(
                "SELECT COUNT(*) FROM work_items WHERE adapter=? "
                "AND queue_status IN ('dispatching','running')", (adapter,)).fetchone()
            if int(active[0] if active else 0) >= concurrency_limit:
                self._conn.rollback()
                return None
            rows = self._conn.execute(
                "SELECT id, project_id FROM work_items "
                "WHERE adapter=? AND queue_status='ready' "
                "ORDER BY priority DESC, created_at ASC", (adapter,)).fetchall()
            selected = None
            for row in rows:
                project_id = row["project_id"]
                if project_id:
                    project = self._conn.execute(
                        "SELECT active, concurrency_limit FROM projects WHERE id=?",
                        (project_id,)).fetchone()
                    if not project or not bool(project["active"]):
                        continue
                    project_active = self._conn.execute(
                        "SELECT COUNT(*) FROM work_items WHERE project_id=? "
                        "AND queue_status IN ('dispatching','running')",
                        (project_id,)).fetchone()
                    if int(project_active[0] if project_active else 0) >= int(
                            project["concurrency_limit"]):
                        continue
                selected = row
                break
            if not selected:
                self._conn.rollback()
                return None
            claimed_at = time.time()
            cur = self._conn.execute(
                "UPDATE work_items SET queue_status='dispatching', "
                "dispatch_claim_owner=?, dispatch_claimed_at=?, updated_at=? "
                "WHERE id=? AND queue_status='ready'",
                (owner, claimed_at, claimed_at, selected["id"]))
            if cur.rowcount != 1:
                self._conn.rollback()
                return None
            self._conn.commit()
            return self.get(selected["id"])
        except Exception:
            self._conn.rollback()
            raise

    @_synchronized
    def promote_deferred_queue(self, task_id: str, from_status: str,
                               to_status: str = "ready") -> bool:
        """Compare-and-set promotion of a deferred WorkItem.

        Unconditional promotion is a corruption bug, not a harmless retry: if a
        row was already released and claimed by another process (``running``),
        a late second sweep would rewrite it back to ``ready`` and a *second*
        Worker would start the same task.  Only the transition
        ``from_status -> to_status`` is allowed, and the row count reports
        whether this caller won it.
        """
        self.assert_writable("promote_deferred_queue")
        cur = self._conn.execute(
            "UPDATE work_items SET queue_status=?, dispatch_claim_owner=NULL,"
            " dispatch_claimed_at=NULL, updated_at=? "
            "WHERE id=? AND queue_status=?",
            (to_status, time.time(), task_id, from_status))
        self._conn.commit()
        return cur.rowcount == 1

    @_synchronized
    def release_approved_queue(self, digest: str) -> int:
        """Make approved, content-bound queued work eligible for dispatch."""
        cur = self._conn.execute(
            "UPDATE work_items SET queue_status='ready', updated_at=? "
            "WHERE task_digest=? AND queue_status='needs_approval'",
            (time.time(), digest))
        self._conn.commit()
        return cur.rowcount

    @_synchronized
    def clear(self) -> None:
        for table in ("approvals", "evidence", "events", "attempts",
                      "session_references", "workspaces",
                      "context_update_receipts",
                      "project_context_revisions", "project_context_entries",
                      "project_context_state", "work_items", "projects"):
            self._conn.execute(f"DELETE FROM {table}")
        self._conn.commit()

    # ------------------------------------------------------------------ #
    # attempts / events / evidence / approvals
    # ------------------------------------------------------------------ #
    @_synchronized
    def add_attempt(self, task_id: str, worker_job_id: str | None, reason: str = "",
                    state: str | None = None) -> dict:
        attempt = {
            "id": self.new_attempt_id(),
            "work_item_id": task_id,
            "worker_job_id": worker_job_id,
            "state": state,
            "reason": reason,
            "created_at": time.time(),
        }
        self._conn.execute(
            "INSERT INTO attempts (id, work_item_id, worker_job_id, state, reason, created_at)"
            " VALUES (:id, :work_item_id, :worker_job_id, :state, :reason, :created_at)", attempt)
        self._conn.execute(
            "UPDATE work_items SET current_attempt_id=?, updated_at=? WHERE id=?",
            (attempt["id"], time.time(), task_id))
        self._conn.commit()
        return attempt

    @_synchronized
    def bind_attempt_job(self, task_id: str, worker_job_id: str) -> bool:
        """Attach a Worker job to the current pre-dispatch attempt, if any."""
        rec = self.get(task_id) or {}
        attempt_id = rec.get("current_attempt_id")
        if not attempt_id:
            return False
        cur = self._conn.execute(
            "UPDATE attempts SET worker_job_id=? "
            "WHERE id=? AND worker_job_id IS NULL",
            (worker_job_id, attempt_id))
        self._conn.commit()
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
        """Read one Attempt by its durable id.

        Relational recall needs an id-addressable read path; scanning every
        WorkItem would be both slower and easier to scope incorrectly.  This is
        deliberately read-only and does not reinterpret Attempt state.
        """
        row = self._conn.execute(
            "SELECT * FROM attempts WHERE id=?", (attempt_id,)).fetchone()
        return dict(row) if row else None

    @_synchronized
    def close_attempt(self, attempt_id: str, state: str) -> None:
        self._conn.execute("UPDATE attempts SET state=?, ended_at=? WHERE id=?",
                           (state, time.time(), attempt_id))
        self._conn.commit()

    @_synchronized
    def mark_attempt(self, attempt_id: str, state: str) -> None:
        """Set an attempt's state without ending it (e.g. `dispatched`,
        `dispatch_unknown`): the outcome is known, the attempt is still open."""
        self._conn.execute("UPDATE attempts SET state=? WHERE id=?",
                           (state, attempt_id))
        self._conn.commit()

    @_synchronized
    def append_event(self, task_id: str, type_: str, payload: dict | None = None,
                     attempt_id: str | None = None) -> None:
        self._conn.execute(
            "INSERT INTO events (work_item_id, attempt_id, type, payload, created_at)"
            " VALUES (?,?,?,?,?)",
            (task_id, attempt_id, type_, _dump(payload or {}), time.time()))
        self._conn.commit()

    @_synchronized
    def events(self, task_id: str, limit: int = 100) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM events WHERE work_item_id=? ORDER BY id DESC LIMIT ?",
            (task_id, limit)).fetchall()
        out = []
        for r in reversed(rows):
            d = dict(r)
            d["payload"] = _load(d.get("payload"), {})
            out.append(d)
        return out

    def add_evidence(self, task_id: str, kind: str, payload: dict,
                     attempt_id: str | None = None) -> None:
        self._conn.execute(
            "INSERT INTO evidence (work_item_id, attempt_id, kind, payload, created_at)"
            " VALUES (?,?,?,?,?)", (task_id, attempt_id, kind, _dump(payload), time.time()))
        self._conn.commit()

    @_synchronized
    def evidence(self, task_id: str, limit: int | None = None) -> list[dict]:
        sql = "SELECT * FROM evidence WHERE work_item_id=? ORDER BY id ASC"
        params: list[Any] = [task_id]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        rows = self._conn.execute(sql, params).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["payload"] = _load(d.get("payload"), {})
            out.append(d)
        return out

    @_synchronized
    def get_evidence(self, evidence_id: int) -> dict | None:
        """Read one Ledger Evidence row by id without changing task truth."""
        row = self._conn.execute(
            "SELECT * FROM evidence WHERE id=?", (int(evidence_id),)).fetchone()
        if not row:
            return None
        item = dict(row)
        item["payload"] = _load(item.get("payload"), {})
        return item

    @_synchronized
    def record_approval(self, task_id: str, decision: str, note: str = "",
                        attempt_id: str | None = None, requested_at: float | None = None) -> dict:
        rec = {"work_item_id": task_id, "attempt_id": attempt_id,
               "requested_at": requested_at or time.time(), "decision": decision,
               "decided_at": time.time(), "note": note}
        self._conn.execute(
            "INSERT INTO approvals (work_item_id, attempt_id, requested_at, decision, decided_at, note)"
            " VALUES (:work_item_id, :attempt_id, :requested_at, :decision, :decided_at, :note)", rec)
        self._conn.commit()
        return rec

    @_synchronized
    def all_approvals(self) -> list[dict]:
        rows = self._conn.execute("SELECT * FROM approvals ORDER BY id ASC").fetchall()
        return [dict(r) for r in rows]

    @_synchronized
    def approvals(self, task_id: str) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM approvals WHERE work_item_id=? ORDER BY id ASC", (task_id,)).fetchall()
        return [dict(r) for r in rows]

    # -- approval gating -------------------------------------------------
    @_synchronized
    def request_approval(self, task_id: str, digest: str, scope: dict,
                         note: str = "") -> dict:
        """Record a pending approval bound to the exact task content."""
        rec = {"work_item_id": task_id, "attempt_id": None, "requested_at": time.time(),
               "decision": "pending", "decided_at": None, "note": note,
               "digest": digest, "scope": _dump(scope),
               "consumed_at": None, "consumed_by": None}
        cur = self._conn.execute(
            "INSERT INTO approvals (work_item_id, attempt_id, requested_at, decision,"
            " decided_at, note, digest, scope) VALUES (:work_item_id, :attempt_id,"
            " :requested_at, :decision, :decided_at, :note, :digest, :scope)", rec)
        self._conn.commit()
        rec["id"] = cur.lastrowid
        return rec

    @_synchronized
    def decide_approval(self, approval_id: int, decision: str, note: str = "",
                        expect_digest: str | None = None) -> dict | None:
        """Decide only a still-pending, unconsumed approval."""
        sql = ("UPDATE approvals SET decision=?, decided_at=?, note=? "
               "WHERE id=? AND decision='pending' AND consumed_at IS NULL")
        args: list[Any] = [decision, time.time(), note, approval_id]
        if expect_digest:
            sql += " AND digest=?"
            args.append(expect_digest)
        cur = self._conn.execute(sql, args)
        self._conn.commit()
        if cur.rowcount != 1:
            return None
        row = self._conn.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
        return dict(row) if row else None

    @_synchronized
    def valid_approval_by_digest(self, digest: str) -> dict | None:
        """Approval is bound to content, not to a work item that does not exist yet."""
        row = self._conn.execute(
            "SELECT * FROM approvals WHERE digest=? AND decision='approved'"
            " AND consumed_at IS NULL AND reserved_at IS NULL "
            "ORDER BY id DESC LIMIT 1", (digest,)).fetchone()
        return dict(row) if row else None

    @_synchronized
    def valid_approval(self, task_id: str, digest: str) -> dict | None:
        """An unconsumed, unreserved approval matching this exact content."""
        row = self._conn.execute(
            "SELECT * FROM approvals WHERE work_item_id=? AND digest=? AND decision='approved'"
            " AND consumed_at IS NULL AND reserved_at IS NULL "
            "ORDER BY id DESC LIMIT 1", (task_id, digest)).fetchone()
        return dict(row) if row else None

    @_synchronized
    def approval_by_id(self, approval_id: int) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
        return dict(row) if row else None

    @_synchronized
    def reserve_approval(self, digest: str, attempt_id: str) -> dict | None:
        """Atomically reserve one approved digest for one dispatch attempt."""
        row = self._conn.execute(
            "SELECT * FROM approvals WHERE digest=? AND decision='approved'"
            " AND consumed_at IS NULL AND reserved_at IS NULL "
            "ORDER BY id DESC LIMIT 1", (digest,)).fetchone()
        if not row:
            return None
        now = time.time()
        cur = self._conn.execute(
            "UPDATE approvals SET reserved_by=?, reserved_at=? "
            "WHERE id=? AND reserved_at IS NULL AND consumed_at IS NULL",
            (attempt_id, now, row["id"]))
        self._conn.commit()
        if cur.rowcount != 1:
            return None
        out = dict(row)
        out.update(reserved_by=attempt_id, reserved_at=now)
        return out

    @_synchronized
    def consume_reserved(self, approval_id: int, attempt_id: str,
                         worker_job_id: str | None) -> bool:
        """Consume a reservation; only its owning attempt may do so."""
        cur = self._conn.execute(
            "UPDATE approvals SET consumed_at=?, consumed_by=? "
            "WHERE id=? AND reserved_by=? AND consumed_at IS NULL",
            (time.time(), worker_job_id or attempt_id, approval_id, attempt_id))
        self._conn.commit()
        return cur.rowcount == 1

    @_synchronized
    def release_reservation(self, approval_id: int, attempt_id: str) -> bool:
        """Release only after it is proven that no Worker job was created."""
        cur = self._conn.execute(
            "UPDATE approvals SET reserved_by=NULL, reserved_at=NULL "
            "WHERE id=? AND reserved_by=? AND consumed_at IS NULL",
            (approval_id, attempt_id))
        self._conn.commit()
        return cur.rowcount == 1

    @_synchronized
    def consume_approval(self, approval_id: int, attempt_id: str | None) -> bool:
        """Single-use: returns False if it was already consumed (race-safe)."""
        cur = self._conn.execute(
            "UPDATE approvals SET consumed_at=?, consumed_by=? WHERE id=? AND consumed_at IS NULL",
            (time.time(), attempt_id, approval_id))
        self._conn.commit()
        return cur.rowcount == 1
