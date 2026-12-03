"""Project context entries, revisions, and M2 update receipts persistence."""
from __future__ import annotations

import sqlite3
import time
import uuid
from typing import Any

from .schema import _dump, _load, _synchronized


class _ContextMixin:
    # ------------------------------------------------------------------ #
    # project context (low-level; the API lives in controlplane.project_context)
    # ------------------------------------------------------------------ #
    @_synchronized
    def context_version(self, project_id: str) -> int:
        """Monotonic per-project context version (0 when nothing was written)."""
        row = self._conn.execute(
            "SELECT version FROM project_context_state WHERE project_id=?",
            (project_id,)).fetchone()
        return int(row["version"]) if row else 0

    def _bump_context_version(self, project_id: str) -> int:
        now = time.time()
        row = self._conn.execute(
            "SELECT version FROM project_context_state WHERE project_id=?",
            (project_id,)).fetchone()
        version = (int(row["version"]) if row else 0) + 1
        if row:
            self._conn.execute(
                "UPDATE project_context_state SET version=?, updated_at=? "
                "WHERE project_id=?", (version, now, project_id))
        else:
            self._conn.execute(
                "INSERT INTO project_context_state (project_id, version, updated_at)"
                " VALUES (?,?,?)", (project_id, version, now))
        return version

    @_synchronized
    def insert_context_entry(self, entry: dict) -> dict:
        """Insert one entry and bump the project context version atomically."""
        self.assert_writable("insert_context_entry")
        now = time.time()
        entry_id = entry.get("id") or ("ctx-" + uuid.uuid4().hex[:12])
        version = self._bump_context_version(entry["project_id"])
        self._conn.execute(
            "INSERT INTO project_context_entries (id, project_id, kind, title, body,"
            " tags, verification, security_domain, source, evidence_refs, version,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (entry_id, entry["project_id"], entry["kind"], entry["title"],
             entry["body"], _dump(entry.get("tags") or []),
             entry["verification"], entry["security_domain"],
             entry.get("source") or "", _dump(entry.get("evidence_refs") or []),
             version, now, now))
        self._conn.commit()
        return self.get_context_entry(entry_id) or {}

    @_synchronized
    def get_context_entry(self, entry_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM project_context_entries WHERE id=?", (entry_id,)).fetchone()
        return self._row_to_context_entry(row) if row else None

    @_synchronized
    def context_entry_by_title(self, project_id: str, kind: str,
                               title: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM project_context_entries WHERE project_id=? AND kind=?"
            " AND title=?", (project_id, kind, title)).fetchone()
        return self._row_to_context_entry(row) if row else None

    @_synchronized
    def context_entries(self, project_id: str, *, kind: str | None = None,
                        include_shared: bool = True,
                        limit: int | None = None) -> list[dict]:
        sql = "SELECT * FROM project_context_entries WHERE project_id=?"
        params: list[Any] = [project_id]
        if kind:
            sql += " AND kind=?"
            params.append(kind)
        if not include_shared:
            sql += " AND security_domain='local'"
        sql += " ORDER BY kind ASC, updated_at DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_context_entry(r) for r in rows]

    @_synchronized
    def update_context_entry(self, entry_id: str, expected_version: int,
                             changes: dict, *, changed_by: str = "",
                             note: str = "") -> dict | None:
        """Compare-and-swap update. Returns None when the version does not match.

        The revision row is written in the same transaction as the update, so a
        successful CAS always leaves an auditable snapshot of the previous state.
        """
        self.assert_writable("update_context_entry")
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            row = self._conn.execute(
                "SELECT * FROM project_context_entries WHERE id=?",
                (entry_id,)).fetchone()
            if not row:
                raise KeyError(f"no context entry {entry_id}")
            if int(row["version"]) != int(expected_version):
                self._conn.rollback()
                return None
            previous = self._row_to_context_entry(row)
            allowed = {"kind", "title", "body", "tags", "verification",
                       "security_domain", "source", "evidence_refs"}
            unknown = set(changes) - allowed
            if unknown:
                raise ValueError(
                    "unsupported context fields: " + ", ".join(sorted(unknown)))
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
            cur = self._conn.execute(
                f"UPDATE project_context_entries SET {', '.join(sets)} "
                "WHERE id = :id AND version = :expected",
                {**values, "expected": expected_version})
            if cur.rowcount != 1:
                self._conn.rollback()
                return None
            self._conn.execute(
                "INSERT INTO project_context_revisions (entry_id, project_id, version,"
                " snapshot, changed_at, changed_by, note) VALUES (?,?,?,?,?,?,?)",
                (entry_id, row["project_id"], expected_version, _dump(previous),
                 now, changed_by, note))
            self._conn.commit()
        except BaseException:
            if self._conn.in_transaction:
                self._conn.rollback()
            raise
        return self.get_context_entry(entry_id)

    @_synchronized
    def context_revisions(self, entry_id: str) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM project_context_revisions WHERE entry_id=? "
            "ORDER BY version ASC", (entry_id,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["snapshot"] = _load(d.get("snapshot"), {})
            out.append(d)
        return out

    # ------------------------------------------------------------------ #
    # project context update loop (M2)
    # ------------------------------------------------------------------ #
    @_synchronized
    def claim_context_update(self, idempotency_key: str, *, project_id: str,
                             work_item_id: str, attempt_id: str,
                             entry_kind: str, entry_title: str, owner: str,
                             lease_s: float = 60.0) -> dict:
        """Claim one deterministic M2 write across threads and processes.

        Completed receipts are immutable replay guards. A crashed ``processing``
        claim may be taken over after ``lease_s``; the update loop also embeds a
        marker in the target entry, so recovery after "entry committed, receipt
        not committed" does not apply the same candidate twice.
        """
        self.assert_writable("claim_context_update")
        now = time.time()
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                "SELECT * FROM context_update_receipts WHERE idempotency_key=?",
                (idempotency_key,)).fetchone()
            if row:
                current = self._row_to_context_update_receipt(row)
                if current["status"] in ("applied", "needs_merge", "skipped"):
                    self._conn.commit()
                    return {**current, "claimed": False, "replayed": True}
                age = now - float(current.get("updated_at") or 0)
                if (current["status"] == "processing"
                        and current.get("owner") != owner and age < lease_s):
                    self._conn.commit()
                    return {**current, "claimed": False, "replayed": False,
                            "busy": True, "claim_age_s": round(age, 3)}
                self._conn.execute(
                    "UPDATE context_update_receipts SET status='processing', owner=?, "
                    "updated_at=? WHERE idempotency_key=?",
                    (owner, now, idempotency_key))
            else:
                self._conn.execute(
                    "INSERT INTO context_update_receipts "
                    "(idempotency_key, project_id, work_item_id, attempt_id, "
                    "entry_kind, entry_title, entry_id, status, owner, payload, "
                    "created_at, updated_at) VALUES (?,?,?,?,?,?,NULL,'processing',?,NULL,?,?)",
                    (idempotency_key, project_id, work_item_id, attempt_id,
                     entry_kind, entry_title, owner, now, now))
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise
        claimed = self._conn.execute(
            "SELECT * FROM context_update_receipts WHERE idempotency_key=?",
            (idempotency_key,)).fetchone()
        return {**self._row_to_context_update_receipt(claimed),
                "claimed": True, "replayed": False}

    @_synchronized
    def complete_context_update(self, idempotency_key: str, *, owner: str,
                                status: str, entry_id: str | None,
                                payload: dict | None = None) -> dict:
        if status not in ("applied", "needs_merge", "skipped"):
            raise ValueError(f"invalid context update status: {status}")
        now = time.time()
        cur = self._conn.execute(
            "UPDATE context_update_receipts SET status=?, entry_id=?, payload=?, "
            "owner=NULL, updated_at=? WHERE idempotency_key=? AND owner=? "
            "AND status='processing'",
            (status, entry_id, _dump(payload or {}), now, idempotency_key, owner))
        self._conn.commit()
        if cur.rowcount != 1:
            row = self._conn.execute(
                "SELECT * FROM context_update_receipts WHERE idempotency_key=?",
                (idempotency_key,)).fetchone()
            if not row:
                raise KeyError(f"no context update receipt {idempotency_key}")
            current = self._row_to_context_update_receipt(row)
            if current["status"] not in ("applied", "needs_merge", "skipped"):
                raise RuntimeError(
                    f"context update claim {idempotency_key} is no longer owned by {owner}")
            return current
        row = self._conn.execute(
            "SELECT * FROM context_update_receipts WHERE idempotency_key=?",
            (idempotency_key,)).fetchone()
        return self._row_to_context_update_receipt(row)

    @_synchronized
    def fail_context_update(self, idempotency_key: str, *, owner: str,
                            error: str) -> None:
        self._conn.execute(
            "UPDATE context_update_receipts SET status='failed', owner=NULL, "
            "payload=?, updated_at=? WHERE idempotency_key=? AND owner=?",
            (_dump({"error": error}), time.time(), idempotency_key, owner))
        self._conn.commit()

    @_synchronized
    def context_update_receipts(self, work_item_id: str) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM context_update_receipts WHERE work_item_id=? "
            "ORDER BY created_at ASC, entry_kind ASC",
            (work_item_id,)).fetchall()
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
        return entry
