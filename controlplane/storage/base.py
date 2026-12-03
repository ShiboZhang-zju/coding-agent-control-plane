"""TaskStore connection lifecycle, quarantine/degraded recovery, and schema migration."""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import threading
import time
import uuid
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from .schema import (
    DEFAULT_PATH,
    JSON_FIELDS,
    LEGACY_JSON,
    LIST_FIELDS,
    SCHEMA,
    LedgerDegraded,
    LedgerSchemaError,
    _dump,
    _load,
    _synchronized,
)


class _StoreLifecycleMixin:
    def __init__(self, path: Path | str | None = None, *, migrate_legacy: bool = True,
                 read_only: bool = False):
        base = Path(path) if path else DEFAULT_PATH
        # allow callers to pass the old *.json path
        if base.suffix.lower() == ".json":
            base = base.with_suffix(".db")
        self.path = base
        # per-db marker: a shared "LEDGER_DEGRADED.txt" in .poc-state/ would
        # wrongly degrade every other test ledger in the same directory
        self.degraded_marker = base.with_name(base.name + ".DEGRADED")
        self.degraded = False
        self.degraded_reason = ""
        #: Non-empty when the degraded marker could not be written/removed. A
        #: non-empty value means the fail-closed guarantee is process-local only.
        self.degraded_marker_error = ""
        self._lock = threading.RLock()   # parallel dispatch (T11) writes from threads
        self.read_only = bool(read_only)
        if self.read_only:
            self._conn = self._open_read_only(base)
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = self._open()
        self._conn.executescript(SCHEMA)
        self._conn.commit()
        self._migrate_columns()
        self._restore_degraded_state()
        if migrate_legacy and self._is_empty():
            self._migrate_legacy_json()

    # ------------------------------------------------------------------ #
    # connection / corruption handling
    # ------------------------------------------------------------------ #
    def _open(self) -> sqlite3.Connection:
        try:
            conn = sqlite3.connect(str(self.path), timeout=15, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=15000")
            ok = conn.execute("PRAGMA integrity_check").fetchone()
            if not ok or ok[0] != "ok":
                raise sqlite3.DatabaseError(f"integrity_check: {ok}")
            return conn
        except sqlite3.DatabaseError as exc:
            return self._quarantine(exc)

    def _open_read_only(self, base: Path) -> sqlite3.Connection:
        """Open an existing ledger with no possibility of writing to it.

        Failures are raised, never "recovered": quarantining a corrupt file
        means truncating it, which is exactly what a read-only observer must
        not do.  The caller (dashboard API) maps these to distinct HTTP error
        classes instead of showing a stack trace.
        """
        if not base.exists():
            raise FileNotFoundError(f"ledger does not exist: {base}")
        uri = base.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5,
                               check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        # Connection-level belt to the uri-level braces: even if a caller
        # somehow obtained a writable handle, SQLite refuses every write.
        conn.execute("PRAGMA query_only=ON")
        return conn

    def schema_tables(self) -> set[str]:
        """Tables actually present in the ledger (read-only introspection)."""
        rows = self._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        return {row["name"] for row in rows}

    def require_schema(self, required: Iterable[str]) -> None:
        """Raise ``LedgerSchemaError`` when a required table is missing.

        A ledger from a much older or unrelated build must be reported as
        incompatible rather than silently producing empty dashboards.
        """
        missing = sorted(set(required) - self.schema_tables())
        if missing:
            raise LedgerSchemaError(
                "ledger schema is incompatible; missing tables: "
                + ", ".join(missing))

    def _quarantine(self, exc: Exception) -> sqlite3.Connection:
        """Never silently start empty: keep a copy, truncate in place, and shout.

        Renaming a broken sqlite file can fail on Windows (an open handle or a
        leftover -wal), and a failed rename used to leave the path pointing at the
        same broken bytes, so the "recover into an empty ledger" path exploded.
        Copy-then-truncate works in both cases.

        Review P0 (fail-closed across restarts): the degraded state is persisted in
        a marker file next to the db. A restart passes integrity_check on the now
        empty file, but the marker re-degrades it, so the dispatch ban survives the
        process that discovered the corruption. Only an explicit
        `recover_degraded()` (human operation) lifts it.
        """
        stamp = time.strftime("%Y%m%d-%H%M%S")
        broken = self.path.with_name(f"{self.path.name}.corrupt-{stamp}")
        try:
            if self.path.exists():
                shutil.copy2(self.path, broken)
                self.path.write_bytes(b"")
        except Exception:
            broken = None
        self.degraded = True
        self.degraded_reason = f"{type(exc).__name__}: {exc}; quarantined to {broken}"
        persisted = self._write_degraded_marker(
            f"{time.strftime('%Y-%m-%d %H:%M:%S')} ledger corrupted, started empty\n"
            f"reason: {self.degraded_reason}\n"
            "manual recovery required: review the *.corrupt-* copy, then call\n"
            "recover_degraded(operator_note=...) or `controlplane recover-ledger`.\n")
        if not persisted:
            # Do not claim a cross-restart guarantee we could not establish.
            self.degraded_reason += (
                "; WARNING: the degraded marker could not be persisted "
                f"({self.degraded_marker_error}), so the dispatch ban is "
                "process-local only and will NOT survive a restart")
        print(f"[LEDGER DEGRADED] {self.degraded_reason}", file=sys.stderr)
        conn = sqlite3.connect(str(self.path), timeout=15, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=15000")
        return conn

    def _write_degraded_marker(self, text: str) -> bool:
        """Persist the degraded marker. Returns True only when it is on disk.

        Review P0 (T27): a swallowed ``OSError`` used to let the process claim
        "the dispatch ban survives a restart" while nothing was written. The
        caller must be able to tell the difference, so the result is returned and
        a failure is recorded in ``degraded_marker_error``.
        """
        try:
            self.degraded_marker.write_text(text, encoding="utf-8")
        except OSError as exc:
            self.degraded_marker_error = f"{type(exc).__name__}: {exc}"
            print(f"[LEDGER DEGRADED] cannot persist marker "
                  f"{self.degraded_marker}: {self.degraded_marker_error}",
                  file=sys.stderr)
            return False
        self.degraded_marker_error = ""
        return True

    def _restore_degraded_state(self) -> None:
        """Re-degrade a ledger that was corrupted by a previous process.

        Without this, the fail-closed guarantee was process-local: the truncated
        database passes integrity_check on the next start and dispatch was allowed
        again while we still do not know what was running when the data was lost.

        A marker that exists but cannot be read is treated as *degraded*: an
        unreadable marker is not evidence that the previous process was healthy.
        """
        if self.degraded:
            return
        try:
            if not self.degraded_marker.exists():
                return
        except OSError as exc:
            self.degraded = True
            self.degraded_reason = (
                f"cannot stat degraded marker {self.degraded_marker.name}: "
                f"{type(exc).__name__}: {exc}")
            print(f"[LEDGER DEGRADED] {self.degraded_reason}", file=sys.stderr)
            return
        try:
            prior = self.degraded_marker.read_text(
                encoding="utf-8", errors="replace").strip()
        except OSError as exc:
            self.degraded = True
            self.degraded_reason = (
                f"degraded marker {self.degraded_marker.name} exists but is unreadable "
                f"({type(exc).__name__}: {exc}); assuming the previous process was degraded")
            print(f"[LEDGER DEGRADED] {self.degraded_reason}", file=sys.stderr)
            return
        last_line = prior.splitlines()[-1] if prior else "unknown"
        self.degraded = True
        self.degraded_reason = (
            "degraded in a previous process (marker "
            f"{self.degraded_marker.name}); last record: {last_line}")
        print(f"[LEDGER DEGRADED] {self.degraded_reason}", file=sys.stderr)

    def _migrate_columns(self) -> None:
        """Add columns used by newer ledgers without discarding existing state."""
        tables = {
            "approvals": {"digest": "TEXT", "scope": "TEXT",
                          "consumed_at": "REAL", "consumed_by": "TEXT",
                          "reserved_by": "TEXT", "reserved_at": "REAL"},
            "work_items": {"adapter": "TEXT", "queue_status": "TEXT",
                           "priority": "INTEGER DEFAULT 0", "task_digest": "TEXT",
                           "dispatch_claim_owner": "TEXT", "dispatch_claimed_at": "REAL",
                           "project_id": "TEXT", "workspace_id": "TEXT",
                           "original_task": "TEXT", "effective_prompt": "TEXT",
                           "context_version": "INTEGER",
                           "context_entry_refs": "TEXT"},
            "session_references": {"node_id": "TEXT"},
        }
        for table, wanted in tables.items():
            have = {r["name"] for r in
                    self._conn.execute(f"PRAGMA table_info({table})").fetchall()}
            for col, sql_type in wanted.items():
                if col not in have:
                    try:
                        self._conn.execute(
                            f"ALTER TABLE {table} ADD COLUMN {col} {sql_type}")
                    except sqlite3.Error:
                        pass
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_work_items_queue "
            "ON work_items(adapter, queue_status, priority DESC, created_at ASC)")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_work_items_digest ON work_items(task_digest)")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_work_items_project "
            "ON work_items(project_id, queue_status, priority DESC, created_at ASC)")
        # An Attempt has exactly one observed Session.  The partial index leaves
        # old M1 placeholder rows (attempt_id=NULL) untouched while making new
        # observations safe across multiple control-plane processes.
        try:
            self._conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS ux_session_ref_attempt "
                "ON session_references(attempt_id) WHERE attempt_id IS NOT NULL")
        except sqlite3.IntegrityError:
            # Do not delete or guess between conflicting historical rows.  The
            # strict write path below still refuses ambiguity; operators can
            # inspect rows marked by session_references().
            pass
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_session_refs_lookup "
            "ON session_references(project_id, worker_instance_id, adapter, session_id)")
        self._conn.commit()
        self._backfill_default_workspaces()

    def _backfill_default_workspaces(self) -> None:
        """Map every pre-existing project onto its default local workspace.

        This is the compatibility half of the domain-model change: `projects.root`
        stays authoritative for path checks, and the workspace row is derived from
        it. A failure here must not lose data, so it is best-effort and idempotent;
        `ensure_default_workspace()` retries on demand.
        """
        try:
            rows = self._conn.execute(
                "SELECT id, root, default_adapter FROM projects").fetchall()
        except sqlite3.Error:
            return
        for row in rows:
            try:
                self._ensure_default_workspace_row(
                    row["id"], row["root"], row["default_adapter"])
            except sqlite3.Error:
                continue
        self._conn.commit()

    def _ensure_default_workspace_row(self, project_id: str, root: str,
                                      adapter: str | None) -> dict:
        existing = self._conn.execute(
            "SELECT * FROM workspaces WHERE project_id=? AND node_id='local' "
            "AND local_root=? ORDER BY is_default DESC LIMIT 1",
            (project_id, root)).fetchone()
        now = time.time()
        if existing:
            if not existing["is_default"]:
                self._conn.execute(
                    "UPDATE workspaces SET is_default=1, updated_at=? WHERE id=?",
                    (now, existing["id"]))
            return dict(existing)
        workspace_id = "ws-" + uuid.uuid4().hex[:10]
        self._conn.execute(
            "INSERT INTO workspaces (id, project_id, node_id, local_root, adapter,"
            " capabilities, is_default, active, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (workspace_id, project_id, "local", root, adapter,
             _dump({"execution": "local", "remote_dispatch": False}),
             1, 1, now, now))
        return {"id": workspace_id, "project_id": project_id, "node_id": "local",
                "local_root": root, "adapter": adapter, "is_default": 1,
                "active": 1, "created_at": now, "updated_at": now}

    def assert_writable(self, operation: str) -> None:
        """Fail closed: a degraded ledger may not mutate task state."""
        if self.degraded:
            raise LedgerDegraded(
                f"refusing {operation}: ledger is degraded ({self.degraded_reason}). "
                "Queries, diagnostics and export are still available; recover the ledger "
                "(recover_degraded) or start a new one before dispatching again.")

    @_synchronized
    def recover_degraded(self, operator_note: str = "") -> dict:
        """The ONLY operation that lifts a persistent degraded state.

        Intended as an explicit human action after reviewing the quarantined
        `*.corrupt-*` copy and accepting what was lost. An empty note is refused:
        lifting a fail-closed state must leave an auditable reason. The decision
        is appended to `LEDGER_RECOVERY.log` beside the ledger.
        """
        note = (operator_note or "").strip()
        if not note:
            raise ValueError("recover_degraded requires an operator note: the degraded "
                             "state exists because task history was lost; recovery must "
                             "be auditable")
        if not self.degraded:
            return {"recovered": False, "degraded": False, "note": note}
        audit = self.path.parent / "LEDGER_RECOVERY.log"
        # Review P0 (T27): recovery is only real if it is auditable AND the
        # persistent ban is actually gone. Both failures used to be swallowed,
        # which let the process report success while the next restart re-degraded
        # the ledger (marker still on disk) or while no audit trail existed.
        try:
            with audit.open("a", encoding="utf-8") as fh:
                fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} recovered "
                         f"{self.path.name} note={note!r} "
                         f"prior_reason={self.degraded_reason!r}\n")
        except OSError as exc:
            raise LedgerDegraded(
                "refusing to lift the degraded state: the recovery audit log "
                f"{audit} is not writable ({type(exc).__name__}: {exc}). "
                "An unaudited recovery is indistinguishable from an accidental one."
            ) from exc
        try:
            self.degraded_marker.unlink(missing_ok=True)
        except OSError as exc:
            raise LedgerDegraded(
                "refusing to lift the degraded state: the persistent marker "
                f"{self.degraded_marker} cannot be removed "
                f"({type(exc).__name__}: {exc}). The ban would silently return on "
                "the next start, so the in-process state is left degraded too."
            ) from exc
        if self.degraded_marker.exists():
            raise LedgerDegraded(
                "refusing to lift the degraded state: the persistent marker "
                f"{self.degraded_marker} still exists after removal.")
        self.degraded = False
        self.degraded_reason = ""
        self.degraded_marker_error = ""
        return {"recovered": True, "degraded": False, "note": note}

    def _is_empty(self) -> bool:
        row = self._conn.execute("SELECT COUNT(*) FROM work_items").fetchone()
        return (row[0] if row else 0) == 0

    def _migrate_legacy_json(self) -> None:
        """Import the old .poc-state/tasks.json once, keeping its history."""
        if not LEGACY_JSON.exists():
            return
        try:
            raw = json.loads(LEGACY_JSON.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            self.degraded = True
            self.degraded_reason = f"legacy tasks.json unreadable: {exc}"
            if not self._write_degraded_marker(
                    f"{time.strftime('%Y-%m-%d %H:%M:%S')} legacy tasks.json unreadable: {exc}\n"
                    "manual recovery required: recover_degraded(operator_note=...).\n"):
                self.degraded_reason += (
                    "; WARNING: the degraded marker could not be persisted "
                    f"({self.degraded_marker_error}), so the dispatch ban is "
                    "process-local only and will NOT survive a restart")
            print(f"[LEDGER DEGRADED] {self.degraded_reason}", file=sys.stderr)
            return
        records = raw.get("records", {}) if isinstance(raw, dict) else {}
        for task_id, rec in records.items():
            rec = dict(rec)
            rec.setdefault("task_id", task_id)
            try:
                self.create(rec)
            except Exception:  # noqa: BLE001 - migration must not block startup
                continue

    # ------------------------------------------------------------------ #
    # helpers
    # ------------------------------------------------------------------ #
    def new_task_id(self) -> str:
        return "cp-" + uuid.uuid4().hex[:12]

    def new_attempt_id(self) -> str:
        return "at-" + uuid.uuid4().hex[:10]

    def new_project_id(self) -> str:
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
            a = self._conn.execute("SELECT worker_job_id FROM attempts WHERE id=?", (cur,)).fetchone()
            if a:
                rec["worker_job_id"] = a["worker_job_id"]
        return rec

    @staticmethod
    def _row_to_project(row: sqlite3.Row) -> dict:
        project = dict(row)
        project["policy"] = _load(project.get("policy"), {})
        project["active"] = bool(project.get("active"))
        return project


    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:
            pass
