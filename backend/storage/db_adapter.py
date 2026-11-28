import os
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

try:
    import libsql_experimental as libsql  # type: ignore[import-not-found]
except ImportError:
    libsql = None

DEFAULT_TURSO_SYNC_INTERVAL = 30
DEFAULT_DEBOUNCE_SYNC_SECONDS = 10.0
DEFAULT_BUSY_TIMEOUT_MS = 5000

_SYNC_LOCK = threading.Lock()
_DB_LOCK = threading.RLock()
_INITIAL_SYNCED_KEYS: set[tuple[str, str, int]] = set()
_LAST_SYNC_AT: dict[str, float] = {}
_SYNC_IN_FLIGHT: set[str] = set()
_SHARED_LIBSQL_CONNS: dict[tuple[str, str, int], "_LibSQLConnectionWrapper"] = {}

_DB_LOCK_MAX_RETRIES = 5
_DB_LOCK_BASE_DELAY = 0.25


def _is_database_locked_error(exc: Exception) -> bool:
    return "database is locked" in str(exc).lower()


def _retry_on_db_lock(
    operation: Callable[[], Any],
    *,
    lock: Any = None,
) -> Any:
    """
    Executes a SQLite/libSQL operation with up to 5 attempts and backoff
    (0.25s * (attempt + 1)) on 'database is locked' errors, releasing any lock
    before sleeping so other workers are never stalled during backoff.
    """
    for attempt in range(_DB_LOCK_MAX_RETRIES):
        try:
            if lock is not None:
                with lock:
                    return operation()
            return operation()
        except (ValueError, sqlite3.OperationalError) as exc:
            if _is_database_locked_error(exc) and attempt < _DB_LOCK_MAX_RETRIES - 1:
                time.sleep(_DB_LOCK_BASE_DELAY * (attempt + 1))
                continue
            raise


def reset_sync_state() -> None:
    """Clears in-memory Turso sync tracking and shared connections (intended for unit tests)."""
    with _DB_LOCK:
        shared = list(_SHARED_LIBSQL_CONNS.values())
        _SHARED_LIBSQL_CONNS.clear()
    for wrapper in shared:
        try:
            wrapper._force_close()
        except Exception:
            pass
    with _SYNC_LOCK:
        _INITIAL_SYNCED_KEYS.clear()
        _LAST_SYNC_AT.clear()
        _SYNC_IN_FLIGHT.clear()


class _DictRow:
    """Row adapter providing both index and column-name access for libSQL results."""

    def __init__(self, columns: list[str], values: tuple[Any, ...] | list[Any]):
        self._columns = columns
        self._values = tuple(values)
        self._map = dict(zip(columns, self._values))

    def __getitem__(self, key: int | str) -> Any:
        if isinstance(key, int):
            return self._values[key]
        return self._map[key]

    def keys(self) -> list[str]:
        return list(self._columns)

    def __iter__(self):
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)


class _LibSQLCursorWrapper:
    def __init__(self, cursor: Any):
        self._cursor = cursor

    @property
    def rowcount(self) -> int:
        return getattr(self._cursor, "rowcount", -1)

    @property
    def description(self):
        return getattr(self._cursor, "description", None)

    def _wrap_row(self, row: Any) -> Any:
        if row is None or isinstance(row, (sqlite3.Row, _DictRow, dict)):
            return row
        desc = self.description
        if not desc:
            return row
        cols = [col[0] for col in desc]
        return _DictRow(cols, row)

    def fetchone(self) -> Any:
        return self._wrap_row(self._cursor.fetchone())

    def fetchall(self) -> list[Any]:
        return [self._wrap_row(r) for r in self._cursor.fetchall()]

    def __iter__(self):
        for row in self._cursor:
            yield self._wrap_row(row)


class _LibSQLConnectionWrapper:
    """
    Wraps a shared process-wide libSQL embedded-replica connection so reads/writes
    serialize fast locally while slow network conn.sync() runs debounced in the
    background without ever holding _DB_LOCK.
    """

    def __init__(
        self,
        conn: Any,
        *,
        conn_key: tuple[str, str, int] | None = None,
        sync_key: str | None = None,
        debounce_seconds: float = DEFAULT_DEBOUNCE_SYNC_SECONDS,
    ):
        self._conn = conn
        self._conn_key = conn_key
        self._sync_key = sync_key or f"conn:{id(conn)}"
        self._debounce_seconds = debounce_seconds
        self._closed = False
        self._refcount = 1
        self._op_lock = threading.RLock()
        self._sync_op_lock = threading.Lock()

    def execute(self, sql: str, params: tuple[Any, ...] | list[Any] = ()):
        norm_sql = sql.strip().upper()
        if norm_sql.startswith("PRAGMA JOURNAL_MODE"):
            cursor = _retry_on_db_lock(
                lambda: self._conn.execute("SELECT 'wal'"), lock=self._op_lock
            )
            return _LibSQLCursorWrapper(cursor)

        def _exec_query():
            return (
                self._conn.execute(sql, params) if params else self._conn.execute(sql)
            )

        cursor = _retry_on_db_lock(_exec_query, lock=self._op_lock)
        return _LibSQLCursorWrapper(cursor)

    def _do_sync(self) -> None:
        """Runs network WAL sync under _sync_op_lock only (never _DB_LOCK)."""
        if self._closed or not hasattr(self._conn, "sync"):
            return
        with self._sync_op_lock:
            if self._closed or not hasattr(self._conn, "sync"):
                return
            _retry_on_db_lock(self._conn.sync, lock=None)

    def sync(self) -> None:
        """Synchronizes the embedded replica with Turso with retry (non-blocking for _DB_LOCK)."""
        self._do_sync()

    def _schedule_debounced_sync(self) -> None:
        if self._closed or not hasattr(self._conn, "sync"):
            return

        now = time.monotonic()
        with _SYNC_LOCK:
            if self._sync_key in _SYNC_IN_FLIGHT:
                return
            last_sync = _LAST_SYNC_AT.get(self._sync_key)
            if last_sync is not None and (now - last_sync) < self._debounce_seconds:
                return
            _LAST_SYNC_AT[self._sync_key] = now
            _SYNC_IN_FLIGHT.add(self._sync_key)

        def _background_sync() -> None:
            try:
                self._do_sync()
            except Exception:
                pass
            finally:
                with _SYNC_LOCK:
                    _SYNC_IN_FLIGHT.discard(self._sync_key)

        threading.Thread(
            target=_background_sync,
            name="pixie-turso-sync",
            daemon=True,
        ).start()

    def commit(self) -> None:
        _retry_on_db_lock(self._conn.commit, lock=self._op_lock)
        self._schedule_debounced_sync()

    def rollback(self) -> None:
        if hasattr(self._conn, "rollback"):
            _retry_on_db_lock(self._conn.rollback, lock=self._op_lock)

    def _force_close(self) -> None:
        with _DB_LOCK:
            if self._closed:
                return
            self._closed = True
            self._refcount = 0
            if (
                self._conn_key is not None
                and _SHARED_LIBSQL_CONNS.get(self._conn_key) is self
            ):
                _SHARED_LIBSQL_CONNS.pop(self._conn_key, None)
        with self._op_lock:
            self._conn.close()

    def close(self) -> None:
        should_close = False
        with _DB_LOCK:
            if self._closed:
                return
            self._refcount = max(0, self._refcount - 1)
            if self._refcount == 0:
                self._closed = True
                if (
                    self._conn_key is not None
                    and _SHARED_LIBSQL_CONNS.get(self._conn_key) is self
                ):
                    _SHARED_LIBSQL_CONNS.pop(self._conn_key, None)
                should_close = True
        if should_close:
            with self._op_lock:
                self._conn.close()


def is_turso_enabled() -> bool:
    """Returns True when Turso credentials are configured and libsql_experimental is available."""
    url = os.getenv("TURSO_DATABASE_URL", "").strip()
    token = os.getenv("TURSO_AUTH_TOKEN", "").strip()
    return bool(url and token and libsql is not None)


def connect_sqlite(
    db_path: str,
    *,
    check_same_thread: bool = False,
    timeout: float = 5.0,
) -> Any:
    """
    Connects to a shared process-wide Turso/libSQL embedded replica when
    TURSO_DATABASE_URL and TURSO_AUTH_TOKEN are configured (and libsql_experimental
    is installed), or local SQLite with WAL mode and 5s busy_timeout otherwise.
    Slow network sync() never holds _DB_LOCK and write commits sync debounced in
    the background outside HTTP request latency.
    """
    is_memory = db_path == ":memory:" or "mode=memory" in db_path
    turso_url = os.getenv("TURSO_DATABASE_URL", "").strip()
    turso_token = os.getenv("TURSO_AUTH_TOKEN", "").strip()

    if not is_memory and turso_url and turso_token and libsql is not None:
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        resolved_path = str(Path(db_path).resolve())
        conn_key = (resolved_path, turso_url, id(libsql))
        sync_key = f"{resolved_path}|{turso_url}|{id(libsql)}"

        # Fast path: reuse existing process-wide singleton without calling libsql.connect()
        with _DB_LOCK:
            existing = _SHARED_LIBSQL_CONNS.get(conn_key)
            if existing is not None and not existing._closed:
                existing._refcount += 1
                return existing

        def _open_libsql() -> _LibSQLConnectionWrapper:
            cached = _SHARED_LIBSQL_CONNS.get(conn_key)
            if cached is not None and not cached._closed:
                cached._refcount += 1
                return cached
            try:
                raw_conn = libsql.connect(
                    db_path,
                    sync_url=turso_url,
                    auth_token=turso_token,
                    sync_interval=DEFAULT_TURSO_SYNC_INTERVAL,
                )
            except TypeError:
                raw_conn = libsql.connect(
                    db_path,
                    sync_url=turso_url,
                    auth_token=turso_token,
                )
            try:
                raw_conn.execute(f"PRAGMA busy_timeout = {DEFAULT_BUSY_TIMEOUT_MS}")
                raw_conn.execute("PRAGMA foreign_keys = ON")
                try:
                    raw_conn.execute("PRAGMA journal_mode = WAL")
                except Exception:
                    pass
            except Exception:
                try:
                    raw_conn.close()
                except Exception:
                    pass
                raise
            wrapper = _LibSQLConnectionWrapper(
                raw_conn, conn_key=conn_key, sync_key=sync_key
            )
            _SHARED_LIBSQL_CONNS[conn_key] = wrapper
            return wrapper

        wrapper = _retry_on_db_lock(_open_libsql, lock=_DB_LOCK)

        with _SYNC_LOCK:
            needs_initial_sync = conn_key not in _INITIAL_SYNCED_KEYS
            if needs_initial_sync:
                _INITIAL_SYNCED_KEYS.add(conn_key)

        # Initial pull once on cold startup — NEVER holding _DB_LOCK
        if needs_initial_sync and hasattr(wrapper._conn, "sync"):
            try:
                wrapper.sync()
            except Exception:
                pass
            with _SYNC_LOCK:
                _LAST_SYNC_AT[sync_key] = time.monotonic()

        return wrapper

    if not is_memory:
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)

    def _open_local_sqlite() -> sqlite3.Connection:
        conn = sqlite3.connect(
            db_path, timeout=timeout, check_same_thread=check_same_thread
        )
        try:
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout = {DEFAULT_BUSY_TIMEOUT_MS}")
            conn.execute("PRAGMA foreign_keys = ON")
            if not is_memory:
                conn.execute("PRAGMA journal_mode=WAL")
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            raise
        return conn

    return _retry_on_db_lock(_open_local_sqlite, lock=_DB_LOCK)
