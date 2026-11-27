"""Aggregate repositories sharing one :class:`controlplane.db.Database`.

Each repository owns a cohesive group of SQLite tables and never opens its own
connection (zero ``sqlite3.connect`` calls here).  :class:`controlplane.store.TaskStore`
composes these repositories behind its backward-compatible facade.
"""
from __future__ import annotations

import functools
import json
from typing import Any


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

COLUMNS = ("id", "title", "prompt", "cwd", "mode", "isolation", "idempotency_key",
           "state", "verdict", "policy", "assertions", "baseline", "warnings",
           "metadata", "current_attempt_id", "created_at", "updated_at",
           "session_id", "pid", "worktree", "branch", "head_commit", "detail",
           "started_at", "finished_at", "artifacts", "assertion_results",
           "worker_metadata", "adapter", "queue_status", "priority", "task_digest",
           "dispatch_claim_owner", "dispatch_claimed_at", "project_id",
           "workspace_id", "original_task", "effective_prompt", "context_version",
           "context_entry_refs")


def _synchronized(fn):
    """Serialize a ledger method on the shared Database RLock."""
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)

    return wrapper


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


from .audit import AuditRepo  # noqa: E402
from .project_context import ProjectContextRepo  # noqa: E402
from .sessions import SessionRepo  # noqa: E402
from .work_items import WorkItemRepo  # noqa: E402

__all__ = [
    "AuditRepo",
    "COLUMNS",
    "JSON_FIELDS",
    "LIST_FIELDS",
    "LedgerDegraded",
    "LedgerSchemaError",
    "ProjectContextRepo",
    "SessionBindingConflict",
    "SessionBindingError",
    "SessionRepo",
    "WorkItemRepo",
    "_dump",
    "_load",
    "_synchronized",
]
