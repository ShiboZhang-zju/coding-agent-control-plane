"""Append-only events, evidence rows, and approval gating repository."""
from __future__ import annotations

import time
from typing import Any

from controlplane.db import Database
from controlplane.repos import _dump, _load, _synchronized


class AuditRepo:
    """Events, evidence records, and single-use content-bound approvals."""

    def __init__(self, db: Database):
        self._db = db
        self._lock = db.lock
        self._conn = db.conn

    def transaction(self):
        return self._db.transaction()

    # ------------------------------------------------------------------ #
    # events & evidence
    # ------------------------------------------------------------------ #
    @_synchronized
    def append_event(
        self, task_id: str, type_: str, payload: dict | None = None,
        attempt_id: str | None = None,
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO events (work_item_id, attempt_id, type, payload, created_at)"
                " VALUES (?,?,?,?,?)",
                (task_id, attempt_id, type_, _dump(payload or {}), time.time()),
            )

    @_synchronized
    def events(self, task_id: str, limit: int = 100) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM events WHERE work_item_id=? ORDER BY id DESC LIMIT ?",
            (task_id, limit),
        ).fetchall()
        out = []
        for r in reversed(rows):
            d = dict(r)
            d["payload"] = _load(d.get("payload"), {})
            out.append(d)
        return out

    @_synchronized
    def add_evidence(
        self, task_id: str, kind: str, payload: dict,
        attempt_id: str | None = None,
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO evidence (work_item_id, attempt_id, kind, payload, created_at)"
                " VALUES (?,?,?,?,?)",
                (task_id, attempt_id, kind, _dump(payload), time.time()),
            )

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
        row = self._conn.execute(
            "SELECT * FROM evidence WHERE id=?", (int(evidence_id),)
        ).fetchone()
        if not row:
            return None
        item = dict(row)
        item["payload"] = _load(item.get("payload"), {})
        return item

    # ------------------------------------------------------------------ #
    # approvals
    # ------------------------------------------------------------------ #
    @_synchronized
    def record_approval(
        self, task_id: str, decision: str, note: str = "",
        attempt_id: str | None = None, requested_at: float | None = None,
    ) -> dict:
        rec = {
            "work_item_id": task_id, "attempt_id": attempt_id,
            "requested_at": requested_at or time.time(), "decision": decision,
            "decided_at": time.time(), "note": note,
        }
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO approvals (work_item_id, attempt_id, requested_at, decision, decided_at, note)"
                " VALUES (:work_item_id, :attempt_id, :requested_at, :decision, :decided_at, :note)",
                rec,
            )
        return rec

    @_synchronized
    def all_approvals(self) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM approvals ORDER BY id ASC"
        ).fetchall()
        return [dict(r) for r in rows]

    @_synchronized
    def approvals(self, task_id: str) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM approvals WHERE work_item_id=? ORDER BY id ASC",
            (task_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    @_synchronized
    def request_approval(
        self, task_id: str, digest: str, scope: dict, note: str = ""
    ) -> dict:
        rec = {
            "work_item_id": task_id, "attempt_id": None,
            "requested_at": time.time(), "decision": "pending",
            "decided_at": None, "note": note, "digest": digest,
            "scope": _dump(scope), "consumed_at": None, "consumed_by": None,
        }
        with self.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO approvals (work_item_id, attempt_id, requested_at, decision,"
                " decided_at, note, digest, scope) VALUES (:work_item_id, :attempt_id,"
                " :requested_at, :decision, :decided_at, :note, :digest, :scope)",
                rec,
            )
        rec["id"] = cur.lastrowid
        return rec

    @_synchronized
    def decide_approval(
        self, approval_id: int, decision: str, note: str = "",
        expect_digest: str | None = None,
    ) -> dict | None:
        sql = (
            "UPDATE approvals SET decision=?, decided_at=?, note=? "
            "WHERE id=? AND decision='pending' AND consumed_at IS NULL"
        )
        args: list[Any] = [decision, time.time(), note, approval_id]
        if expect_digest:
            sql += " AND digest=?"
            args.append(expect_digest)
        with self.transaction() as conn:
            cur = conn.execute(sql, args)
            if cur.rowcount != 1:
                return None
            row = conn.execute(
                "SELECT * FROM approvals WHERE id=?", (approval_id,)
            ).fetchone()
        return dict(row) if row else None

    @_synchronized
    def valid_approval_by_digest(self, digest: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM approvals WHERE digest=? AND decision='approved'"
            " AND consumed_at IS NULL AND reserved_at IS NULL "
            "ORDER BY id DESC LIMIT 1",
            (digest,),
        ).fetchone()
        return dict(row) if row else None

    @_synchronized
    def valid_approval(self, task_id: str, digest: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM approvals WHERE work_item_id=? AND digest=? AND decision='approved'"
            " AND consumed_at IS NULL AND reserved_at IS NULL "
            "ORDER BY id DESC LIMIT 1",
            (task_id, digest),
        ).fetchone()
        return dict(row) if row else None

    @_synchronized
    def approval_by_id(self, approval_id: int) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM approvals WHERE id=?", (approval_id,)
        ).fetchone()
        return dict(row) if row else None

    @_synchronized
    def reserve_approval(self, digest: str, attempt_id: str) -> dict | None:
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM approvals WHERE digest=? AND decision='approved'"
                " AND consumed_at IS NULL AND reserved_at IS NULL "
                "ORDER BY id DESC LIMIT 1",
                (digest,),
            ).fetchone()
            if not row:
                return None
            now = time.time()
            cur = conn.execute(
                "UPDATE approvals SET reserved_by=?, reserved_at=? "
                "WHERE id=? AND reserved_at IS NULL AND consumed_at IS NULL",
                (attempt_id, now, row["id"]),
            )
            if cur.rowcount != 1:
                return None
            out = dict(row)
            out.update(reserved_by=attempt_id, reserved_at=now)
            return out

    @_synchronized
    def consume_reserved(
        self, approval_id: int, attempt_id: str, worker_job_id: str | None
    ) -> bool:
        with self.transaction() as conn:
            cur = conn.execute(
                "UPDATE approvals SET consumed_at=?, consumed_by=? "
                "WHERE id=? AND reserved_by=? AND consumed_at IS NULL",
                (time.time(), worker_job_id or attempt_id, approval_id, attempt_id),
            )
        return cur.rowcount == 1

    @_synchronized
    def release_reservation(self, approval_id: int, attempt_id: str) -> bool:
        with self.transaction() as conn:
            cur = conn.execute(
                "UPDATE approvals SET reserved_by=NULL, reserved_at=NULL "
                "WHERE id=? AND reserved_by=? AND consumed_at IS NULL",
                (approval_id, attempt_id),
            )
        return cur.rowcount == 1

    @_synchronized
    def consume_approval(self, approval_id: int, attempt_id: str | None) -> bool:
        with self.transaction() as conn:
            cur = conn.execute(
                "UPDATE approvals SET consumed_at=?, consumed_by=? "
                "WHERE id=? AND consumed_at IS NULL",
                (time.time(), attempt_id, approval_id),
            )
        return cur.rowcount == 1
