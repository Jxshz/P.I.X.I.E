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
        self._init_db()

    def _init_db(self):
        try:
            with self._lock:
                with sqlite3.connect(self.db_path) as conn:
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
            with self._lock, sqlite3.connect(self.db_path) as conn:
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

            # Non-blocking pruning trigger
            self._prune_retention()
        except Exception as e:
            # Audit failure MUST NOT bypass security or execution
            # Log bounded exception type to prevent arbitrary string leakage
            logger.error(
                "Audit log write failed safely (exception type: %s)", type(e).__name__
            )

    def _prune_retention(self):
        """
        Enforces 30 days maximum and 10,000 record maximum limits.
        Oldest events are pruned deterministically.
        """
        try:
            now = time.time()
            thirty_days_seconds = 30 * 24 * 60 * 60
            cutoff = now - thirty_days_seconds

            with self._lock:
                with sqlite3.connect(self.db_path) as conn:
                    cursor = conn.cursor()

                    # 1. Prune by age (>30 days)
                    cursor.execute(
                        "DELETE FROM audit_events WHERE timestamp < ?", (cutoff,)
                    )

                    # 2. Prune by count (>10000)
                    cursor.execute("""
                        DELETE FROM audit_events WHERE id NOT IN (
                            SELECT id FROM audit_events ORDER BY timestamp DESC LIMIT 10000
                        )
                    """)
                    conn.commit()
        except Exception as e:
            # Log bounded exception type to prevent arbitrary string leakage
            logger.error(
                "Audit prune failed safely (exception type: %s)", type(e).__name__
            )
