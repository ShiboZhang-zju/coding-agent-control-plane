"""SQLite ledger schema, constants, exceptions, and serialization helpers."""
from __future__ import annotations

import functools
import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_PATH = ROOT / ".poc-state" / "ledger.db"
LEGACY_JSON = ROOT / ".poc-state" / "tasks.json"

class LedgerDegraded(RuntimeError):
    """Raised when a mutating operation is attempted on a degraded ledger.

    Fail-closed rule (review P0): if the integrity check failed we started from an
    empty database, so we no longer know which tasks are already running. Dispatching
    in that state can duplicate real work, therefore everything that changes state is
    refused; only reads, diagnostics and export stay available.
    """


class LedgerSchemaError(RuntimeError):
    """The ledger file exists but does not carry the tables we need.

    Raised by read-only callers so a dashboard can say "incompatible schema"
    instead of rendering an empty but confidently-wrong overview.
    """


class SessionBindingError(ValueError):
    """A Snapshot cannot be bound to the claimed project/task/attempt chain."""


class SessionBindingConflict(SessionBindingError):
    """One attempt was already bound to a different immutable session identity."""


JSON_FIELDS = ("policy", "assertions", "baseline", "warnings", "metadata",
               "artifacts", "assertion_results", "worker_metadata",
               "context_entry_refs")
LIST_FIELDS = ("assertions", "warnings", "artifacts", "assertion_results",
               "context_entry_refs")
def _synchronized(fn):
    """Serialize a mutating ledger method on the store-level RLock.

    sqlite3 gives durability, not mutual exclusion: two threads sharing one
    connection can interleave SELECT/INSERT/COMMIT. Every mutator goes through
    this decorator (review P1-3).
    """
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)

    return wrapper


COLUMNS = ("id", "title", "prompt", "cwd", "mode", "isolation", "idempotency_key",
           "state", "verdict", "policy", "assertions", "baseline", "warnings",
           "metadata", "current_attempt_id", "created_at", "updated_at",
           "session_id", "pid", "worktree", "branch", "head_commit", "detail",
           "started_at", "finished_at", "artifacts", "assertion_results",
           "worker_metadata", "adapter", "queue_status", "priority", "task_digest",
           "dispatch_claim_owner", "dispatch_claimed_at", "project_id",
           "workspace_id", "original_task", "effective_prompt", "context_version",
           "context_entry_refs")

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    root TEXT NOT NULL UNIQUE,
    default_adapter TEXT NOT NULL,
    policy TEXT,
    concurrency_limit INTEGER NOT NULL DEFAULT 2,
    active INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS work_items (
    id TEXT PRIMARY KEY,
    title TEXT,
    prompt TEXT,
    cwd TEXT,
    mode TEXT,
    isolation TEXT,
    idempotency_key TEXT UNIQUE,
    state TEXT,
    verdict TEXT,
    policy TEXT,
    assertions TEXT,
    baseline TEXT,
    warnings TEXT,
    metadata TEXT,
    current_attempt_id TEXT,
    created_at REAL,
    updated_at REAL,
    session_id TEXT,
    pid INTEGER,
    worktree TEXT,
    branch TEXT,
    head_commit TEXT,
    detail TEXT,
    started_at REAL,
    finished_at REAL,
    artifacts TEXT,
    assertion_results TEXT,
    worker_metadata TEXT,
    adapter TEXT,
    queue_status TEXT,
    priority INTEGER DEFAULT 0,
    task_digest TEXT,
    dispatch_claim_owner TEXT,
    dispatch_claimed_at REAL,
    project_id TEXT,
    workspace_id TEXT,
    original_task TEXT,
    effective_prompt TEXT,
    context_version INTEGER,
    context_entry_refs TEXT
);
CREATE TABLE IF NOT EXISTS workspaces (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    local_root TEXT NOT NULL,
    adapter TEXT,
    capabilities TEXT,
    is_default INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_workspaces_project_root
    ON workspaces(project_id, node_id, local_root);
CREATE TABLE IF NOT EXISTS session_references (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    workspace_id TEXT,
    node_id TEXT,
    worker_instance_id TEXT,
    adapter TEXT,
    session_id TEXT,
    work_item_id TEXT,
    attempt_id TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_session_refs_project
    ON session_references(project_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_session_refs_lookup
    ON session_references(project_id, worker_instance_id, adapter, session_id);
CREATE TRIGGER IF NOT EXISTS trg_session_ref_attempt_insert
BEFORE INSERT ON session_references
WHEN NEW.attempt_id IS NOT NULL AND EXISTS (
    SELECT 1 FROM session_references WHERE attempt_id=NEW.attempt_id
)
BEGIN
    SELECT RAISE(ABORT, 'attempt already has a session reference');
END;
CREATE TABLE IF NOT EXISTS project_context_entries (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    tags TEXT,
    verification TEXT NOT NULL,
    security_domain TEXT NOT NULL,
    source TEXT,
    evidence_refs TEXT,
    version INTEGER NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_context_project_title
    ON project_context_entries(project_id, kind, title);
CREATE INDEX IF NOT EXISTS idx_context_project_kind
    ON project_context_entries(project_id, kind, updated_at DESC);
CREATE TABLE IF NOT EXISTS project_context_revisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    snapshot TEXT NOT NULL,
    changed_at REAL NOT NULL,
    changed_by TEXT,
    note TEXT
);
CREATE INDEX IF NOT EXISTS idx_context_revisions_entry
    ON project_context_revisions(entry_id, version DESC);
CREATE TABLE IF NOT EXISTS project_context_state (
    project_id TEXT PRIMARY KEY,
    version INTEGER NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS context_update_receipts (
    idempotency_key TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    work_item_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    entry_kind TEXT NOT NULL,
    entry_title TEXT NOT NULL,
    entry_id TEXT,
    status TEXT NOT NULL,
    owner TEXT,
    payload TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_context_updates_work_item
    ON context_update_receipts(work_item_id, created_at ASC);
CREATE TABLE IF NOT EXISTS attempts (
    id TEXT PRIMARY KEY,
    work_item_id TEXT NOT NULL,
    worker_job_id TEXT,
    state TEXT,
    reason TEXT,
    created_at REAL,
    ended_at REAL
);
CREATE INDEX IF NOT EXISTS idx_attempts_work_item ON attempts(work_item_id);
CREATE INDEX IF NOT EXISTS idx_attempts_job ON attempts(worker_job_id);
-- idempotency must be enforced by the database, not by a check-then-insert
CREATE UNIQUE INDEX IF NOT EXISTS idx_work_items_idem
    ON work_items(idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_item_id TEXT,
    attempt_id TEXT,
    type TEXT,
    payload TEXT,
    created_at REAL
);
CREATE TABLE IF NOT EXISTS evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_item_id TEXT,
    attempt_id TEXT,
    kind TEXT,
    payload TEXT,
    created_at REAL
);
CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_item_id TEXT,
    attempt_id TEXT,
    requested_at REAL,
    decision TEXT,
    decided_at REAL,
    note TEXT,
    digest TEXT,
    scope TEXT,
    consumed_at REAL,
    consumed_by TEXT,
    reserved_by TEXT,
    reserved_at REAL
);
"""


def _dump(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False)


def _load(value: str | None, default: Any) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except Exception:
        return default
