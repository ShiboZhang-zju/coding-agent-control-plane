"""Shared SQLite Database & explicit re-entrant UnitOfWork (Phase 2 / P0-2).

Why this exists
---------------
Previously four stores (``TaskStore``, ``LDGoalStore``, ``GoalRunnerStore``,
``LDChatStore``) each opened their own ``sqlite3.connect()`` handle to the same
SQLite ledger file, making cross-table operations non-atomic (``R-01`` and
``M4C-R01``) and mixing Python's implicit ``BEGIN DEFERRED`` transactions with
manual ``BEGIN IMMEDIATE`` blocks.

Hard invariants
---------------
1. **Explicit transactions only.** Every connection is opened with
   ``isolation_level=None``.  Outermost :meth:`Database.transaction` issues
   ``BEGIN IMMEDIATE`` / ``COMMIT`` / ``ROLLBACK``; nested entries use SQLite
   ``SAVEPOINT`` / ``RELEASE SAVEPOINT`` / ``ROLLBACK TO SAVEPOINT``.  Stores
   bound to a shared ``Database`` never issue bare ``conn.commit()`` calls.
2. **Thread safety without uncommitted interleaving.** One re-entrant
   ``threading.RLock`` serializes reads, writes and active transaction scopes
   on the connection.
3. **Read-only zero-DDL guarantee.** ``read_only=True`` opens the SQLite URI
   with ``?mode=ro`` + ``PRAGMA query_only=ON`` + ``PRAGMA busy_timeout=5000``
   and NEVER executes ``PRAGMA journal_mode=WAL``, DDL or migrations.
"""
from __future__ import annotations

import contextlib
import sqlite3
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any


class Database:
    """Unified SQLite connection manager with re-entrant transactions."""

    def __init__(
        self,
        path: Path | str,
        *,
        read_only: bool = False,
        timeout_s: float = 15.0,
        busy_timeout_ms: int = 15000,
        check_integrity: bool = False,
    ):
        self.path = Path(path)
        self.read_only = bool(read_only)
        self._lock = threading.RLock()
        self._txn_depth = 0
        self._sp_counter = 0
        self._closed = False
        self._conn = self._connect(
            timeout_s=float(timeout_s),
            busy_timeout_ms=int(busy_timeout_ms),
            check_integrity=bool(check_integrity),
        )

    def _connect(
        self,
        *,
        timeout_s: float,
        busy_timeout_ms: int,
        check_integrity: bool,
    ) -> sqlite3.Connection:
        if self.read_only:
            if not self.path.exists():
                raise FileNotFoundError(f"ledger does not exist: {self.path}")
            uri = self.path.resolve().as_uri() + "?mode=ro"
            conn = sqlite3.connect(
                uri, uri=True, timeout=min(5.0, timeout_s),
                check_same_thread=False, isolation_level=None,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=5000")
            # Connection-level lock complementing URI mode=ro.
            conn.execute("PRAGMA query_only=ON")
            return conn

        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self.path), timeout=timeout_s,
            check_same_thread=False, isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(f"PRAGMA busy_timeout={busy_timeout_ms}")
            if check_integrity:
                ok = conn.execute("PRAGMA integrity_check").fetchone()
                if not ok or ok[0] != "ok":
                    raise sqlite3.DatabaseError(f"integrity_check: {ok}")
        except BaseException:
            conn.close()
            raise
        return conn

    @property
    def conn(self) -> sqlite3.Connection:
        return self._conn

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    @property
    def in_transaction(self) -> bool:
        return self._txn_depth > 0

    @property
    def txn_depth(self) -> int:
        return self._txn_depth

    @property
    def closed(self) -> bool:
        return self._closed

    def executescript(self, sql: str) -> None:
        """Run initialization DDL outside any active transaction."""
        if self.read_only:
            raise sqlite3.OperationalError("attempt to write a readonly database")
        with self._lock:
            if self._txn_depth > 0:
                raise RuntimeError(
                    "refusing executescript inside an active UnitOfWork transaction "
                    "(sqlite3.executescript issues an implicit COMMIT)")
            self._conn.executescript(sql)

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Explicit re-entrant transaction (``BEGIN IMMEDIATE`` / ``SAVEPOINT``).

        * Outermost call begins a ``BEGIN IMMEDIATE`` transaction and commits
          or rolls back on exit.
        * Nested calls create a named ``SAVEPOINT`` so inner store methods can
          compose atomically inside an outer UnitOfWork without committing
          early, and caught inner errors roll back only their own savepoint.
        """
        if self.read_only:
            raise sqlite3.OperationalError("attempt to write a readonly database")
        with self._lock:
            if self._txn_depth == 0:
                self._conn.execute("BEGIN IMMEDIATE")
                self._txn_depth = 1
                try:
                    yield self._conn
                except BaseException:
                    try:
                        if self._conn.in_transaction:
                            self._conn.execute("ROLLBACK")
                    finally:
                        self._txn_depth = 0
                    raise
                else:
                    try:
                        if self._conn.in_transaction:
                            self._conn.execute("COMMIT")
                    finally:
                        self._txn_depth = 0
            else:
                self._sp_counter += 1
                sp = f"uow_sp_{self._sp_counter}"
                self._conn.execute(f"SAVEPOINT {sp}")
                self._txn_depth += 1
                try:
                    yield self._conn
                except BaseException:
                    try:
                        self._conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
                        self._conn.execute(f"RELEASE SAVEPOINT {sp}")
                    finally:
                        self._txn_depth -= 1
                    raise
                else:
                    try:
                        self._conn.execute(f"RELEASE SAVEPOINT {sp}")
                    finally:
                        self._txn_depth -= 1

    def uow(self) -> "UnitOfWork":
        """Create an explicit :class:`UnitOfWork` context manager."""
        return UnitOfWork(self)

    def execute(self, sql: str, params: Any = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, params)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass


class UnitOfWork:
    """Explicit multi-store transaction boundary over a shared :class:`Database`."""

    def __init__(self, db: Database):
        if not isinstance(db, Database):
            raise TypeError(f"UnitOfWork requires a Database, got {type(db).__name__}")
        self.db = db
        self._cm: Any = None
        self.conn: sqlite3.Connection | None = None

    def __enter__(self) -> "UnitOfWork":
        self._cm = self.db.transaction()
        self.conn = self._cm.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if self._cm is None:
            return False
        try:
            return bool(self._cm.__exit__(exc_type, exc, tb))
        finally:
            self._cm = None
            self.conn = None

    def savepoint(self) -> contextlib.AbstractContextManager[sqlite3.Connection]:
        """Open a nested ``SAVEPOINT`` inside this UnitOfWork."""
        return self.db.transaction()


__all__ = ["Database", "UnitOfWork"]
