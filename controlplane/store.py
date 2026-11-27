"""Persistent task ledger (SQLite) — thin facade over aggregate repositories.

The ledger is the only durable thing the control plane owns.  Aggregate
repositories live in :mod:`controlplane.repos` and share one
:class:`controlplane.db.Database` connection manager (zero extra
``sqlite3.connect`` handles).  :class:`TaskStore` keeps the full historical
public API as a thin facade for backward compatibility.
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from controlplane.db import Database, UnitOfWork
from controlplane.repos import (
    COLUMNS,
    JSON_FIELDS,
    LIST_FIELDS,
    AuditRepo,
    LedgerDegraded,
    LedgerSchemaError,
    ProjectContextRepo,
    SessionBindingConflict,
    SessionBindingError,
    SessionRepo,
    WorkItemRepo,
    _dump,
    _load,
    _synchronized,
)

from controlplane.repos.schema import SCHEMA

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PATH = ROOT / ".poc-state" / "ledger.db"
LEGACY_JSON = ROOT / ".poc-state" / "tasks.json"


class TaskStore:
    """Thin facade composing aggregate repositories over one shared ``Database``."""

    def __init__(self, path: Path | str | None = None, *, migrate_legacy: bool = True,
                 read_only: bool = False, db: Database | None = None):
        if db is not None:
            if read_only and not db.read_only:
                raise ValueError(
                    "TaskStore(read_only=True) requires a read_only Database")
            base = db.path
        else:
            base = Path(path) if path else DEFAULT_PATH
            if base.suffix.lower() == ".json":
                base = base.with_suffix(".db")
        self.path = base
        self.degraded_marker = base.with_name(base.name + ".DEGRADED")
        self.degraded = False
        self.degraded_reason = ""
        self.degraded_marker_error = ""
        self.read_only = bool(read_only or (db is not None and db.read_only))

        if db is not None:
            self._db = db
            self._owns_db = False
        elif self.read_only:
            self._db = Database(base, read_only=True, timeout_s=5.0,
                                busy_timeout_ms=5000)
            self._owns_db = True
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._db = self._open()
            self._owns_db = True

        self._lock = self._db.lock
        self._conn = self._db.conn
        self.work_items = WorkItemRepo(self._db, assert_writable=self.assert_writable)
        self.project_context = ProjectContextRepo(
            self._db, assert_writable=self.assert_writable
        )
        self.sessions = SessionRepo(self._db, assert_writable=self.assert_writable)
        self.audit = AuditRepo(self._db)

        if self.read_only:
            return
        self._db.executescript(SCHEMA)
        self._migrate_columns()
        self._restore_degraded_state()
        if migrate_legacy and self._is_empty():
            self._migrate_legacy_json()

    @property
    def db(self) -> Database:
        return self._db

    def transaction(self):
        return self._db.transaction()

    def uow(self) -> UnitOfWork:
        return self._db.uow()

    # ------------------------------------------------------------------ #
    # lifecycle, schema, degraded quarantine
    # ------------------------------------------------------------------ #
    def _open(self) -> Database:
        try:
            return Database(self.path, read_only=False, timeout_s=15.0,
                            busy_timeout_ms=15000, check_integrity=True)
        except sqlite3.DatabaseError as exc:
            return self._quarantine(exc)

    def _quarantine(self, exc: Exception) -> Database:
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
            "recover_degraded(operator_note=...) or `controlplane recover-ledger`.\n"
        )
        if not persisted:
            self.degraded_reason += (
                "; WARNING: the degraded marker could not be persisted "
                f"({self.degraded_marker_error}), so the dispatch ban is "
                "process-local only and will NOT survive a restart"
            )
        print(f"[LEDGER DEGRADED] {self.degraded_reason}", file=sys.stderr)
        return Database(self.path, read_only=False, timeout_s=15.0,
                        busy_timeout_ms=15000, check_integrity=False)

    def schema_tables(self) -> set[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        return {row["name"] for row in rows}

    def require_schema(self, required: Iterable[str]) -> None:
        missing = sorted(set(required) - self.schema_tables())
        if missing:
            raise LedgerSchemaError(
                "ledger schema is incompatible; missing tables: "
                + ", ".join(missing)
            )

    def _write_degraded_marker(self, text: str) -> bool:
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
        if self.degraded:
            return
        try:
            if not self.degraded_marker.exists():
                return
        except OSError as exc:
            self.degraded = True
            self.degraded_reason = (
                f"cannot stat degraded marker {self.degraded_marker.name}: "
                f"{type(exc).__name__}: {exc}"
            )
            print(f"[LEDGER DEGRADED] {self.degraded_reason}", file=sys.stderr)
            return
        try:
            prior = self.degraded_marker.read_text(
                encoding="utf-8", errors="replace"
            ).strip()
        except OSError as exc:
            self.degraded = True
            self.degraded_reason = (
                f"degraded marker {self.degraded_marker.name} exists but is unreadable "
                f"({type(exc).__name__}: {exc}); assuming the previous process was degraded"
            )
            print(f"[LEDGER DEGRADED] {self.degraded_reason}", file=sys.stderr)
            return
        last_line = prior.splitlines()[-1] if prior else "unknown"
        self.degraded = True
        self.degraded_reason = (
            "degraded in a previous process (marker "
            f"{self.degraded_marker.name}); last record: {last_line}"
        )
        print(f"[LEDGER DEGRADED] {self.degraded_reason}", file=sys.stderr)

    def _migrate_columns(self) -> None:
        tables = {
            "approvals": {
                "digest": "TEXT", "scope": "TEXT",
                "consumed_at": "REAL", "consumed_by": "TEXT",
                "reserved_by": "TEXT", "reserved_at": "REAL",
            },
            "work_items": {
                "adapter": "TEXT", "queue_status": "TEXT",
                "priority": "INTEGER DEFAULT 0", "task_digest": "TEXT",
                "dispatch_claim_owner": "TEXT", "dispatch_claimed_at": "REAL",
                "project_id": "TEXT", "workspace_id": "TEXT",
                "original_task": "TEXT", "effective_prompt": "TEXT",
                "context_version": "INTEGER", "context_entry_refs": "TEXT",
            },
            "session_references": {"node_id": "TEXT"},
            "project_context_entries": {
                "lifecycle_status": "TEXT NOT NULL DEFAULT 'active'",
                "superseded_by": "TEXT",
                "content_fingerprint": "TEXT",
            },
        }
        for table, wanted in tables.items():
            have = {
                r["name"]
                for r in self._conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            for col, sql_type in wanted.items():
                if col not in have:
                    try:
                        self._conn.execute(
                            f"ALTER TABLE {table} ADD COLUMN {col} {sql_type}"
                        )
                    except sqlite3.Error:
                        pass
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_work_items_queue "
            "ON work_items(adapter, queue_status, priority DESC, created_at ASC)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_work_items_digest ON work_items(task_digest)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_work_items_project "
            "ON work_items(project_id, queue_status, priority DESC, created_at ASC)"
        )
        try:
            self._conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS ux_session_ref_attempt "
                "ON session_references(attempt_id) WHERE attempt_id IS NOT NULL"
            )
        except sqlite3.IntegrityError:
            pass
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_session_refs_lookup "
            "ON session_references(project_id, worker_instance_id, adapter, session_id)"
        )
        try:
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_context_project_lifecycle "
                "ON project_context_entries(project_id, lifecycle_status, kind, updated_at DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_context_project_fingerprint "
                "ON project_context_entries(project_id, kind, content_fingerprint)"
            )
        except sqlite3.Error:
            pass
        try:
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS runtime_heartbeats ("
                "component_id TEXT PRIMARY KEY, "
                "pid INTEGER, "
                "mode TEXT, "
                "last_tick_at REAL NOT NULL, "
                "model_configured INTEGER NOT NULL DEFAULT 0, "
                "extra_json TEXT, "
                "updated_at REAL NOT NULL)"
            )
        except sqlite3.Error:
            pass
        self.work_items.backfill_default_workspaces()

    def assert_writable(self, operation: str) -> None:
        if self.degraded:
            raise LedgerDegraded(
                f"refusing {operation}: ledger is degraded ({self.degraded_reason}). "
                "Queries, diagnostics and export are still available; recover the ledger "
                "(recover_degraded) or start a new one before dispatching again."
            )

    @_synchronized
    def recover_degraded(self, operator_note: str = "") -> dict:
        note = (operator_note or "").strip()
        if not note:
            raise ValueError(
                "recover_degraded requires an operator note: the degraded "
                "state exists because task history was lost; recovery must be auditable"
            )
        if not self.degraded:
            return {"recovered": False, "degraded": False, "note": note}
        audit = self.path.parent / "LEDGER_RECOVERY.log"
        try:
            with audit.open("a", encoding="utf-8") as fh:
                fh.write(
                    f"{time.strftime('%Y-%m-%d %H:%M:%S')} recovered "
                    f"{self.path.name} note={note!r} "
                    f"prior_reason={self.degraded_reason!r}\n"
                )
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
                f"{self.degraded_marker} still exists after removal."
            )
        self.degraded = False
        self.degraded_reason = ""
        self.degraded_marker_error = ""
        return {"recovered": True, "degraded": False, "note": note}

    def _is_empty(self) -> bool:
        row = self._conn.execute("SELECT COUNT(*) FROM work_items").fetchone()
        return (row[0] if row else 0) == 0

    def _migrate_legacy_json(self) -> None:
        if not LEGACY_JSON.exists():
            return
        try:
            raw = json.loads(LEGACY_JSON.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            self.degraded = True
            self.degraded_reason = f"legacy tasks.json unreadable: {exc}"
            if not self._write_degraded_marker(
                f"{time.strftime('%Y-%m-%d %H:%M:%S')} legacy tasks.json unreadable: {exc}\n"
                "manual recovery required: recover_degraded(operator_note=...).\n"
            ):
                self.degraded_reason += (
                    "; WARNING: the degraded marker could not be persisted "
                    f"({self.degraded_marker_error}), so the dispatch ban is "
                    "process-local only and will NOT survive a restart"
                )
            print(f"[LEDGER DEGRADED] {self.degraded_reason}", file=sys.stderr)
            return
        records = raw.get("records", {}) if isinstance(raw, dict) else {}
        for task_id, rec in records.items():
            rec = dict(rec)
            rec.setdefault("task_id", task_id)
            try:
                self.create(rec)
            except Exception:  # noqa: BLE001
                continue

    # ------------------------------------------------------------------ #
    # thin facade delegations -> WorkItemRepo
    # ------------------------------------------------------------------ #
    def new_task_id(self) -> str:
        return self.work_items.new_task_id()

    def new_attempt_id(self) -> str:
        return self.work_items.new_attempt_id()

    def new_project_id(self) -> str:
        return self.work_items.new_project_id()

    def register_project(self, *args, **kwargs) -> dict:
        return self.work_items.register_project(*args, **kwargs)

    def get_project(self, project_id: str) -> dict | None:
        return self.work_items.get_project(project_id)

    def project_by_name(self, name: str) -> dict | None:
        return self.work_items.project_by_name(name)

    def all_projects(self) -> list[dict]:
        return self.work_items.all_projects()

    def set_project_active(self, project_id: str, active: bool) -> dict:
        return self.work_items.set_project_active(project_id, active)

    def ensure_default_workspace(self, project_id: str) -> dict:
        return self.work_items.ensure_default_workspace(project_id)

    def register_workspace(self, *args, **kwargs) -> dict:
        return self.work_items.register_workspace(*args, **kwargs)

    def workspaces(self, project_id: str) -> list[dict]:
        return self.work_items.workspaces(project_id)

    def default_workspace(self, project_id: str) -> dict | None:
        return self.work_items.default_workspace(project_id)

    def workspace_for_root(self, project_id: str, local_root: str) -> dict | None:
        return self.work_items.workspace_for_root(project_id, local_root)

    def get_workspace(self, workspace_id: str) -> dict | None:
        return self.work_items.get_workspace(workspace_id)

    def create_work_item(self, record: dict) -> tuple[dict, bool]:
        return self.work_items.create_work_item(record)

    def create(self, record: dict) -> dict:
        return self.work_items.create(record)

    def update(self, task_id: str, **patch: Any) -> dict:
        return self.work_items.update(task_id, **patch)

    def get(self, task_id: str) -> dict | None:
        return self.work_items.get(task_id)

    def all(self) -> list[dict]:
        return self.work_items.all()

    def by_job(self, worker_job_id: str) -> dict | None:
        return self.work_items.by_job(worker_job_id)

    def work_items_for_project(self, project_id: str, limit: int = 200) -> list[dict]:
        return self.work_items.work_items_for_project(project_id, limit=limit)

    def by_idempotency_key(self, key: str) -> dict | None:
        return self.work_items.by_idempotency_key(key)

    def active_count(self, adapter: str, project_id: str | None = None) -> int:
        return self.work_items.active_count(adapter, project_id=project_id)

    def claim_next_ready(self, adapter: str, owner: str, concurrency_limit: int) -> dict | None:
        return self.work_items.claim_next_ready(adapter, owner, concurrency_limit)

    def promote_deferred_queue(self, task_id: str, from_status: str, to_status: str = "ready") -> bool:
        return self.work_items.promote_deferred_queue(task_id, from_status, to_status)

    def release_approved_queue(self, digest: str) -> int:
        return self.work_items.release_approved_queue(digest)

    def converge_stalled_starting(self, *args, **kwargs) -> dict | None:
        return self.work_items.converge_stalled_starting(*args, **kwargs)

    def clear(self) -> None:
        self.work_items.clear()

    def add_attempt(self, *args, **kwargs) -> dict:
        return self.work_items.add_attempt(*args, **kwargs)

    def bind_attempt_job(self, task_id: str, worker_job_id: str) -> bool:
        return self.work_items.bind_attempt_job(task_id, worker_job_id)

    def attempts(self, task_id: str, limit: int | None = None) -> list[dict]:
        return self.work_items.attempts(task_id, limit=limit)

    def get_attempt(self, attempt_id: str) -> dict | None:
        return self.work_items.get_attempt(attempt_id)

    def close_attempt(self, attempt_id: str, state: str) -> None:
        self.work_items.close_attempt(attempt_id, state)

    def mark_attempt(self, attempt_id: str, state: str) -> None:
        self.work_items.mark_attempt(attempt_id, state)

    # ------------------------------------------------------------------ #
    # thin facade delegations -> SessionRepo
    # ------------------------------------------------------------------ #
    def record_session_reference(self, *args, **kwargs) -> dict:
        return self.sessions.record_session_reference(*args, **kwargs)

    def observe_session_reference(self, *args, **kwargs) -> dict:
        return self.sessions.observe_session_reference(*args, **kwargs)

    def session_reference_for_attempt(self, attempt_id: str) -> dict | None:
        return self.sessions.session_reference_for_attempt(attempt_id)

    def get_session_reference(self, reference_id: str) -> dict | None:
        return self.sessions.get_session_reference(reference_id)

    def attempt_for_worker_job(self, worker_job_id: str) -> dict | None:
        return self.sessions.attempt_for_worker_job(worker_job_id)

    def session_references(self, project_id: str, limit: int = 50) -> list[dict]:
        return self.sessions.session_references(project_id, limit=limit)

    # ------------------------------------------------------------------ #
    # thin facade delegations -> AuditRepo
    # ------------------------------------------------------------------ #
    def append_event(self, *args, **kwargs) -> None:
        self.audit.append_event(*args, **kwargs)

    def events(self, task_id: str, limit: int = 100) -> list[dict]:
        return self.audit.events(task_id, limit=limit)

    def add_evidence(self, *args, **kwargs) -> None:
        self.audit.add_evidence(*args, **kwargs)

    def evidence(self, task_id: str, limit: int | None = None) -> list[dict]:
        return self.audit.evidence(task_id, limit=limit)

    def get_evidence(self, evidence_id: int) -> dict | None:
        return self.audit.get_evidence(evidence_id)

    def record_approval(self, *args, **kwargs) -> dict:
        return self.audit.record_approval(*args, **kwargs)

    def all_approvals(self) -> list[dict]:
        return self.audit.all_approvals()

    def approvals(self, task_id: str) -> list[dict]:
        return self.audit.approvals(task_id)

    def request_approval(self, *args, **kwargs) -> dict:
        return self.audit.request_approval(*args, **kwargs)

    def decide_approval(self, *args, **kwargs) -> dict | None:
        return self.audit.decide_approval(*args, **kwargs)

    def valid_approval_by_digest(self, digest: str) -> dict | None:
        return self.audit.valid_approval_by_digest(digest)

    def valid_approval(self, task_id: str, digest: str) -> dict | None:
        return self.audit.valid_approval(task_id, digest)

    def approval_by_id(self, approval_id: int) -> dict | None:
        return self.audit.approval_by_id(approval_id)

    def reserve_approval(self, digest: str, attempt_id: str) -> dict | None:
        return self.audit.reserve_approval(digest, attempt_id)

    def consume_reserved(self, approval_id: int, attempt_id: str, worker_job_id: str | None) -> bool:
        return self.audit.consume_reserved(approval_id, attempt_id, worker_job_id)

    def release_reservation(self, approval_id: int, attempt_id: str) -> bool:
        return self.audit.release_reservation(approval_id, attempt_id)

    def consume_approval(self, approval_id: int, attempt_id: str | None) -> bool:
        return self.audit.consume_approval(approval_id, attempt_id)

    def upsert_runtime_heartbeat(self, *args, **kwargs) -> dict:
        self.assert_writable("upsert_runtime_heartbeat")
        return self.audit.upsert_runtime_heartbeat(*args, **kwargs)

    def list_runtime_heartbeats(self) -> list[dict]:
        return self.audit.list_runtime_heartbeats()

    # ------------------------------------------------------------------ #
    # thin facade delegations -> ProjectContextRepo
    # ------------------------------------------------------------------ #
    def context_version(self, project_id: str) -> int:
        return self.project_context.context_version(project_id)

    def insert_context_entry(self, entry: dict) -> dict:
        return self.project_context.insert_context_entry(entry)

    def get_context_entry(self, entry_id: str) -> dict | None:
        return self.project_context.get_context_entry(entry_id)

    def context_entry_by_title(self, project_id: str, kind: str, title: str) -> dict | None:
        return self.project_context.context_entry_by_title(project_id, kind, title)

    def context_entry_by_fingerprint(self, *args, **kwargs) -> dict | None:
        return self.project_context.context_entry_by_fingerprint(*args, **kwargs)

    def context_entries(self, *args, **kwargs) -> list[dict]:
        return self.project_context.context_entries(*args, **kwargs)

    def update_context_entry(self, *args, **kwargs) -> dict | None:
        return self.project_context.update_context_entry(*args, **kwargs)

    def context_revisions(self, entry_id: str) -> list[dict]:
        return self.project_context.context_revisions(entry_id)

    def claim_context_update(self, *args, **kwargs) -> dict:
        return self.project_context.claim_context_update(*args, **kwargs)

    def complete_context_update(self, *args, **kwargs) -> dict:
        return self.project_context.complete_context_update(*args, **kwargs)

    def fail_context_update(self, *args, **kwargs) -> None:
        self.project_context.fail_context_update(*args, **kwargs)

    def context_update_receipts(self, work_item_id: str) -> list[dict]:
        return self.project_context.context_update_receipts(work_item_id)

    def close(self) -> None:
        if self._owns_db:
            self._db.close()
