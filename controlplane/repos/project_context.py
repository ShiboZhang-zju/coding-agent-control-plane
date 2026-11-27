"""Project Context entries, revisions, state, and M2 update receipts repository."""
from __future__ import annotations

import sqlite3
import time
import uuid
from collections.abc import Callable
from typing import Any

from controlplane.db import Database
from controlplane.repos import _dump, _load, _synchronized


class ProjectContextRepo:
    """Durable project knowledge entries, version state, revisions, and receipts."""

    def __init__(self, db: Database, *, assert_writable: Callable[[str], None]):
        self._db = db
        self._lock = db.lock
        self._conn = db.conn
        self._assert_writable = assert_writable
        self._cached_context_columns: set[str] | None = None

    def transaction(self):
        return self._db.transaction()

    @_synchronized
    def context_version(self, project_id: str) -> int:
        row = self._conn.execute(
            "SELECT version FROM project_context_state WHERE project_id=?",
            (project_id,),
        ).fetchone()
        return int(row["version"]) if row else 0

    def _bump_context_version(self, project_id: str) -> int:
        now = time.time()
        row = self._conn.execute(
            "SELECT version FROM project_context_state WHERE project_id=?",
            (project_id,),
        ).fetchone()
        version = (int(row["version"]) if row else 0) + 1
        if row:
            self._conn.execute(
                "UPDATE project_context_state SET version=?, updated_at=? "
                "WHERE project_id=?",
                (version, now, project_id),
            )
        else:
            self._conn.execute(
                "INSERT INTO project_context_state (project_id, version, updated_at)"
                " VALUES (?,?,?)",
                (project_id, version, now),
            )
        return version

    def _context_table_columns(self) -> set[str]:
        cols = self._cached_context_columns
        if cols is None:
            rows = self._conn.execute(
                "PRAGMA table_info(project_context_entries)"
            ).fetchall()
            cols = {row["name"] for row in rows}
            self._cached_context_columns = cols
        return cols

    @_synchronized
    def insert_context_entry(self, entry: dict) -> dict:
        self._assert_writable("insert_context_entry")
        now = time.time()
        entry_id = entry.get("id") or ("ctx-" + uuid.uuid4().hex[:12])
        lifecycle = entry.get("lifecycle_status") or "active"
        superseded_by = entry.get("superseded_by") or None
        fingerprint = entry.get("content_fingerprint") or ""
        with self.transaction() as conn:
            version = self._bump_context_version(entry["project_id"])
            conn.execute(
                "INSERT INTO project_context_entries (id, project_id, kind, title, body,"
                " tags, verification, security_domain, source, evidence_refs, version,"
                " created_at, updated_at, lifecycle_status, superseded_by,"
                " content_fingerprint) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    entry_id, entry["project_id"], entry["kind"], entry["title"],
                    entry["body"], _dump(entry.get("tags") or []),
                    entry["verification"], entry["security_domain"],
                    entry.get("source") or "", _dump(entry.get("evidence_refs") or []),
                    version, now, now, lifecycle, superseded_by, fingerprint,
                ),
            )
        return self.get_context_entry(entry_id) or {}

    @_synchronized
    def get_context_entry(self, entry_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM project_context_entries WHERE id=?", (entry_id,)
        ).fetchone()
        return self._row_to_context_entry(row) if row else None

    @_synchronized
    def context_entry_by_title(
        self, project_id: str, kind: str, title: str
    ) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM project_context_entries WHERE project_id=? AND kind=?"
            " AND title=?",
            (project_id, kind, title),
        ).fetchone()
        return self._row_to_context_entry(row) if row else None

    @_synchronized
    def context_entry_by_fingerprint(
        self, project_id: str, kind: str, content_fingerprint: str, *,
        include_inactive: bool = False,
    ) -> dict | None:
        if not content_fingerprint:
            return None
        cols = self._context_table_columns()
        if "content_fingerprint" not in cols:
            return None
        sql = (
            "SELECT * FROM project_context_entries "
            "WHERE project_id=? AND kind=? AND content_fingerprint=?"
        )
        params: list[Any] = [project_id, kind, content_fingerprint]
        if not include_inactive and "lifecycle_status" in cols:
            sql += " AND COALESCE(lifecycle_status, 'active') = 'active'"
        sql += " ORDER BY updated_at DESC LIMIT 1"
        row = self._conn.execute(sql, params).fetchone()
        return self._row_to_context_entry(row) if row else None

    @_synchronized
    def context_entries(
        self, project_id: str, *, kind: str | None = None,
        include_shared: bool = True, include_inactive: bool = False,
        limit: int | None = None,
    ) -> list[dict]:
        cols = self._context_table_columns()
        sql = "SELECT * FROM project_context_entries WHERE project_id=?"
        params: list[Any] = [project_id]
        if kind:
            sql += " AND kind=?"
            params.append(kind)
        if not include_shared:
            sql += " AND security_domain='local'"
        if not include_inactive and "lifecycle_status" in cols:
            sql += " AND COALESCE(lifecycle_status, 'active') = 'active'"
        sql += " ORDER BY kind ASC, updated_at DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_context_entry(r) for r in rows]

    @_synchronized
    def update_context_entry(
        self, entry_id: str, expected_version: int, changes: dict, *,
        changed_by: str = "", note: str = "",
    ) -> dict | None:
        self._assert_writable("update_context_entry")
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM project_context_entries WHERE id=?", (entry_id,)
            ).fetchone()
            if not row:
                raise KeyError(f"no context entry {entry_id}")
            if int(row["version"]) != int(expected_version):
                return None
            previous = self._row_to_context_entry(row)
            allowed = {
                "kind", "title", "body", "tags", "verification",
                "security_domain", "source", "evidence_refs",
                "lifecycle_status", "superseded_by", "content_fingerprint",
            }
            unknown = set(changes) - allowed
            if unknown:
                raise ValueError(
                    "unsupported context fields: " + ", ".join(sorted(unknown))
                )
            now = time.time()
            new_version = self._bump_context_version(row["project_id"])
            sets, values = [], {}
            for key, value in changes.items():
                if key in ("tags", "evidence_refs"):
                    values[key] = _dump(value or [])
                else:
                    values[key] = value
                sets.append(f"{key} = :{key}")
            values["version"] = new_version
            values["updated_at"] = now
            values["id"] = entry_id
            sets += ["version = :version", "updated_at = :updated_at"]
            cur = conn.execute(
                f"UPDATE project_context_entries SET {', '.join(sets)} "
                "WHERE id = :id AND version = :expected",
                {**values, "expected": expected_version},
            )
            if cur.rowcount != 1:
                return None
            conn.execute(
                "INSERT INTO project_context_revisions (entry_id, project_id, version,"
                " snapshot, changed_at, changed_by, note) VALUES (?,?,?,?,?,?,?)",
                (
                    entry_id, row["project_id"], expected_version, _dump(previous),
                    now, changed_by, note,
                ),
            )
        return self.get_context_entry(entry_id)

    @_synchronized
    def context_revisions(self, entry_id: str) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM project_context_revisions WHERE entry_id=? "
            "ORDER BY version ASC",
            (entry_id,),
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["snapshot"] = _load(d.get("snapshot"), {})
            out.append(d)
        return out

    # ------------------------------------------------------------------ #
    # M2 context update receipts
    # ------------------------------------------------------------------ #
    @_synchronized
    def claim_context_update(
        self, idempotency_key: str, *, project_id: str, work_item_id: str,
        attempt_id: str, entry_kind: str, entry_title: str, owner: str,
        lease_s: float = 60.0,
    ) -> dict:
        self._assert_writable("claim_context_update")
        now = time.time()
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM context_update_receipts WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
            if row:
                current = self._row_to_context_update_receipt(row)
                if current["status"] in ("applied", "needs_merge", "skipped"):
                    return {**current, "claimed": False, "replayed": True}
                age = now - float(current.get("updated_at") or 0)
                if (current["status"] == "processing"
                        and current.get("owner") != owner and age < lease_s):
                    return {
                        **current, "claimed": False, "replayed": False,
                        "busy": True, "claim_age_s": round(age, 3),
                    }
                conn.execute(
                    "UPDATE context_update_receipts SET status='processing', owner=?, "
                    "updated_at=? WHERE idempotency_key=?",
                    (owner, now, idempotency_key),
                )
            else:
                conn.execute(
                    "INSERT INTO context_update_receipts "
                    "(idempotency_key, project_id, work_item_id, attempt_id, "
                    "entry_kind, entry_title, entry_id, status, owner, payload, "
                    "created_at, updated_at) VALUES (?,?,?,?,?,?,NULL,'processing',?,NULL,?,?)",
                    (
                        idempotency_key, project_id, work_item_id, attempt_id,
                        entry_kind, entry_title, owner, now, now,
                    ),
                )
            claimed = conn.execute(
                "SELECT * FROM context_update_receipts WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
        return {
            **self._row_to_context_update_receipt(claimed),
            "claimed": True, "replayed": False,
        }

    @_synchronized
    def complete_context_update(
        self, idempotency_key: str, *, owner: str, status: str,
        entry_id: str | None, payload: dict | None = None,
    ) -> dict:
        if status not in ("applied", "needs_merge", "skipped"):
            raise ValueError(f"invalid context update status: {status}")
        now = time.time()
        with self.transaction() as conn:
            cur = conn.execute(
                "UPDATE context_update_receipts SET status=?, entry_id=?, payload=?, "
                "owner=NULL, updated_at=? WHERE idempotency_key=? AND owner=? "
                "AND status='processing'",
                (status, entry_id, _dump(payload or {}), now, idempotency_key, owner),
            )
            if cur.rowcount != 1:
                row = conn.execute(
                    "SELECT * FROM context_update_receipts WHERE idempotency_key=?",
                    (idempotency_key,),
                ).fetchone()
                if not row:
                    raise KeyError(f"no context update receipt {idempotency_key}")
                current = self._row_to_context_update_receipt(row)
                if current["status"] not in ("applied", "needs_merge", "skipped"):
                    raise RuntimeError(
                        f"context update claim {idempotency_key} is no longer owned by {owner}"
                    )
                return current
            row = conn.execute(
                "SELECT * FROM context_update_receipts WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
        return self._row_to_context_update_receipt(row)

    @_synchronized
    def fail_context_update(
        self, idempotency_key: str, *, owner: str, error: str
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE context_update_receipts SET status='failed', owner=NULL, "
                "payload=?, updated_at=? WHERE idempotency_key=? AND owner=?",
                (_dump({"error": error}), time.time(), idempotency_key, owner),
            )

    @_synchronized
    def context_update_receipts(self, work_item_id: str) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM context_update_receipts WHERE work_item_id=? "
            "ORDER BY created_at ASC, entry_kind ASC",
            (work_item_id,),
        ).fetchall()
        return [self._row_to_context_update_receipt(row) for row in rows]

    @staticmethod
    def _row_to_context_update_receipt(row: sqlite3.Row | None) -> dict:
        if row is None:
            return {}
        receipt = dict(row)
        receipt["payload"] = _load(receipt.get("payload"), {})
        return receipt

    @staticmethod
    def _row_to_context_entry(row: sqlite3.Row) -> dict:
        entry = dict(row)
        entry["tags"] = _load(entry.get("tags"), [])
        entry["evidence_refs"] = _load(entry.get("evidence_refs"), [])
        entry["lifecycle_status"] = entry.get("lifecycle_status") or "active"
        entry["superseded_by"] = entry.get("superseded_by") or None
        entry["content_fingerprint"] = entry.get("content_fingerprint") or ""
        return entry
