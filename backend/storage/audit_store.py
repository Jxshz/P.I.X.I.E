import logging
import os
import sqlite3
import threading
import time

logger = logging.getLogger(__name__)


class AuditStore:
    """
    Observational audit layer for P.I.X.I.E. Action Execution.
    Strictly isolated from Memory SQLite.
    Enforces a 30-day or 10,000 event retention policy.
    """

    def __init__(self, db_path: str | None = None):
        if not db_path:
            db_path = os.path.join(os.path.dirname(__file__), "audit.db")
        self.db_path = db_path
        self._lock = threading.Lock()
        self._is_memory = db_path == ":memory:" or "mode=memory" in db_path
        self._conn: sqlite3.Connection | None = None
        self._init_db()

    def _get_connection(self) -> sqlite3.Connection:
        if self._conn is None:
            conn = sqlite3.connect(self.db_path, timeout=10.0, check_same_thread=False)
            if not self._is_memory:
                conn.execute("PRAGMA journal_mode=WAL")
            self._conn = conn
        return self._conn

    def _init_db(self):
        try:
            with self._lock:
                conn = self._get_connection()
                cursor = conn.cursor()
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS audit_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        timestamp REAL NOT NULL,
                        event_type TEXT NOT NULL,
                        tool_name TEXT,
                        permission_level TEXT,
                        confirmation_status TEXT,
                        execution_status TEXT,
                        plan_id TEXT,
                        step_id TEXT,
                        correlation_id TEXT,
                        duration_ms REAL,
                        error_classification TEXT
                    )
                """)
                cursor.execute(
                    "CREATE INDEX IF NOT EXISTS idx_audit_timestamp ON audit_events (timestamp)"
                )
                conn.commit()
        except Exception as e:
            logger.error(f"Failed to initialize AuditStore DB: {e}")

    def log_event(
        self,
        event_type: str,
        tool_name: str | None = None,
        permission_level: str | None = None,
        confirmation_status: str | None = None,
        execution_status: str | None = None,
        plan_id: str | None = None,
        step_id: str | None = None,
        correlation_id: str | None = None,
        duration_ms: float | None = None,
        error_classification: str | None = None,
    ) -> None:
        """
        Logs an operational event. Fails safely without breaking execution.
        """
        try:
            now = time.time()
            with self._lock:
                conn = self._get_connection()
                cursor = conn.cursor()
                cursor.execute(
                    """
                        INSERT INTO audit_events (
                            timestamp, event_type, tool_name, permission_level, 
                            confirmation_status, execution_status, plan_id, step_id, 
                            correlation_id, duration_ms, error_classification
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        now,
                        event_type,
                        tool_name,
                        permission_level,
                        confirmation_status,
                        execution_status,
                        plan_id,
                        step_id,
                        correlation_id,
                        duration_ms,
                        error_classification,
                    ),
                )
                conn.commit()
                self._prune_retention_locked(conn)
        except Exception as e:
            # Audit failure MUST NOT bypass security or execution
            # Log bounded exception type to prevent arbitrary string leakage
            logger.error(
                "Audit log write failed safely (exception type: %s)", type(e).__name__
            )

    def _prune_retention_locked(self, conn: sqlite3.Connection) -> None:
        now = time.time()
        thirty_days_seconds = 30 * 24 * 60 * 60
        cutoff = now - thirty_days_seconds
        cursor = conn.cursor()
        cursor.execute("DELETE FROM audit_events WHERE timestamp < ?", (cutoff,))
        cursor.execute("""
            DELETE FROM audit_events WHERE id NOT IN (
                SELECT id FROM audit_events ORDER BY timestamp DESC LIMIT 10000
            )
        """)
        conn.commit()

    def _prune_retention(self):
        """
        Enforces 30 days maximum and 10,000 record maximum limits.
        Oldest events are pruned deterministically.
        """
        try:
            with self._lock:
                conn = self._get_connection()
                self._prune_retention_locked(conn)
        except Exception as e:
            # Log bounded exception type to prevent arbitrary string leakage
            logger.error(
                "Audit prune failed safely (exception type: %s)", type(e).__name__
            )

    def list_recent_events(self, limit: int = 30) -> list[dict]:
        """Returns recent audit events ordered newest-first for operational visibility."""
        capped = max(1, min(200, int(limit)))
        try:
            with self._lock:
                conn = self._get_connection()
                cursor = conn.execute(
                    """
                    SELECT id, timestamp, event_type, tool_name, permission_level,
                           confirmation_status, execution_status, plan_id, step_id,
                           correlation_id, duration_ms, error_classification
                    FROM audit_events
                    ORDER BY timestamp DESC, id DESC
                    LIMIT ?
                    """,
                    (capped,),
                )
                cols = [d[0] for d in (cursor.description or [])]
                return [dict(zip(cols, row)) for row in cursor.fetchall()]
        except Exception:
            return []

    def close(self) -> None:
        """Closes the underlying SQLite connection cleanly."""
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None
