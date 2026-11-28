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

_SYNC_LOCK = threading.Lock()
_DB_LOCK = threading.RLock()
_INITIAL_SYNCED_KEYS: set[tuple[str, str, int]] = set()
_LAST_SYNC_AT: dict[str, float] = {}
_SYNC_IN_FLIGHT: set[str] = set()

_DB_LOCK_MAX_RETRIES = 5
_DB_LOCK_BASE_DELAY = 0.25


def _is_database_locked_error(exc: Exception) -> bool:
    return "database is locked" in str(exc).lower()


def _run_with_db_lock(
    operation: Callable[[], Any],
    *,
    use_db_lock: bool = True,
) -> Any:
    """
    Executes a SQLite/libSQL operation with 5-attempt linear/exponential backoff
    (0.25s * (attempt + 1)) on 'database is locked' errors, optionally guarded
    by the module-level _DB_LOCK RLock (released cleanly before sleeping).
    """
    for attempt in range(_DB_LOCK_MAX_RETRIES):
        try:
            if use_db_lock:
                with _DB_LOCK:
                    return operation()
            return operation()
        except (ValueError, sqlite3.OperationalError) as exc:
            if _is_database_locked_error(exc) and attempt < _DB_LOCK_MAX_RETRIES - 1:
                time.sleep(_DB_LOCK_BASE_DELAY * (attempt + 1))
                continue
            raise


def reset_sync_state() -> None:
    """Clears in-memory Turso sync tracking (intended for unit tests)."""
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
    """Wraps a libSQL embedded-replica connection to match sqlite3.Connection semantics."""

    def __init__(
        self,
        conn: Any,
        *,
        sync_key: str | None = None,
        debounce_seconds: float = DEFAULT_DEBOUNCE_SYNC_SECONDS,
    ):
        self._conn = conn
        self._sync_key = sync_key or f"conn:{id(conn)}"
        self._debounce_seconds = debounce_seconds
        self._closed = False

    def execute(self, sql: str, params: tuple[Any, ...] | list[Any] = ()):
        norm_sql = sql.strip().upper()
        if norm_sql.startswith("PRAGMA JOURNAL_MODE"):
            cursor = _run_with_db_lock(
                lambda: self._conn.execute("SELECT 'wal'"), use_db_lock=True
            )
            return _LibSQLCursorWrapper(cursor)

        def _exec_query():
            return (
                self._conn.execute(sql, params) if params else self._conn.execute(sql)
            )

        is_pragma = norm_sql.startswith("PRAGMA ")
        cursor = _run_with_db_lock(_exec_query, use_db_lock=is_pragma)
        return _LibSQLCursorWrapper(cursor)

    def sync(self) -> None:
        """Synchronizes the embedded replica with Turso under _DB_LOCK with retry."""
        if not self._closed and hasattr(self._conn, "sync"):
            _run_with_db_lock(self._conn.sync, use_db_lock=True)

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
                if not self._closed and hasattr(self._conn, "sync"):
                    _run_with_db_lock(self._conn.sync, use_db_lock=True)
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
        _run_with_db_lock(self._conn.commit, use_db_lock=False)
        self._schedule_debounced_sync()

    def rollback(self) -> None:
        if hasattr(self._conn, "rollback"):
            _run_with_db_lock(self._conn.rollback, use_db_lock=False)

    def close(self) -> None:
        self._closed = True
        with _DB_LOCK:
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
    timeout: float = 10.0,
) -> Any:
    """
    Connects to an embedded Turso/libSQL replica when TURSO_DATABASE_URL and
    TURSO_AUTH_TOKEN are configured (and libsql_experimental is installed),
    falling back cleanly to standard local sqlite3 with WAL mode otherwise.
    """
    is_memory = db_path == ":memory:" or "mode=memory" in db_path
    turso_url = os.getenv("TURSO_DATABASE_URL", "").strip()
    turso_token = os.getenv("TURSO_AUTH_TOKEN", "").strip()

    if not is_memory and turso_url and turso_token and libsql is not None:
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)

        def _open_libsql() -> Any:
            try:
                conn = libsql.connect(
                    db_path,
                    sync_url=turso_url,
                    auth_token=turso_token,
                    sync_interval=DEFAULT_TURSO_SYNC_INTERVAL,
                )
            except TypeError:
                conn = libsql.connect(
                    db_path,
                    sync_url=turso_url,
                    auth_token=turso_token,
                )
            try:
                conn.execute("PRAGMA busy_timeout = 30000")
                conn.execute("PRAGMA foreign_keys = ON")
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass
                raise
            return conn

        raw_conn = _run_with_db_lock(_open_libsql, use_db_lock=True)

        resolved_path = str(Path(db_path).resolve())
        initial_key = (resolved_path, turso_url, id(libsql))
        sync_key = f"{resolved_path}|{turso_url}|{id(libsql)}"

        with _SYNC_LOCK:
            needs_initial_sync = initial_key not in _INITIAL_SYNCED_KEYS
            if needs_initial_sync:
                _INITIAL_SYNCED_KEYS.add(initial_key)

        if needs_initial_sync and hasattr(raw_conn, "sync"):
            try:
                _run_with_db_lock(raw_conn.sync, use_db_lock=True)
            except Exception:
                pass
            with _SYNC_LOCK:
                _LAST_SYNC_AT[sync_key] = time.monotonic()

        return _LibSQLConnectionWrapper(raw_conn, sync_key=sync_key)

    if not is_memory:
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)

    def _open_local_sqlite() -> sqlite3.Connection:
        conn = sqlite3.connect(
            db_path, timeout=timeout, check_same_thread=check_same_thread
        )
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 30000")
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

    return _run_with_db_lock(_open_local_sqlite, use_db_lock=True)
