"""Compatibility facade for the persistent SQLite task ledger.

Implementation lives in :mod:`controlplane.storage`.
"""
from __future__ import annotations

from controlplane.storage import (
    COLUMNS,
    DEFAULT_PATH,
    JSON_FIELDS,
    LEGACY_JSON,
    LIST_FIELDS,
    ROOT,
    SCHEMA,
    LedgerDegraded,
    LedgerSchemaError,
    SessionBindingConflict,
    SessionBindingError,
    TaskStore,
    _dump,
    _load,
    _synchronized,
)

__all__ = [
    "COLUMNS",
    "DEFAULT_PATH",
    "JSON_FIELDS",
    "LEGACY_JSON",
    "LIST_FIELDS",
    "LedgerDegraded",
    "LedgerSchemaError",
    "ROOT",
    "SCHEMA",
    "SessionBindingConflict",
    "SessionBindingError",
    "TaskStore",
    "_dump",
    "_load",
    "_synchronized",
]
