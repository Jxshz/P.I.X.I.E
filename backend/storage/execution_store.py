import sqlite3
import threading
import time
from pathlib import Path

from backend.automation.models import ExecutionRecord, ExecutionStatus


class ExecutionAlreadyExistsError(Exception):
    pass


class ExecutionStore:
    """
    SQLite persistence layer for P.I.X.I.E. automation executions.
    Natively enforces idempotency using a composite primary key.
    """

    def __init__(self, db_path: str | None = None):
        if db_path is None:
            db_path = str(Path(__file__).parent / "automation_executions.db")
        self.db_path = db_path
        self._local = threading.local()
        self._lock = threading.Lock()
        self._is_memory = db_path == ":memory:" or "mode=memory" in db_path

        if self._is_memory:
            self._shared_conn = sqlite3.connect(self.db_path, check_same_thread=False)
            self._shared_conn.row_factory = sqlite3.Row
            self._shared_conn.execute("PRAGMA foreign_keys = ON")
            self._init_db(self._shared_conn)
        else:
            self._init_db(self._get_connection())

    def _get_connection(self) -> sqlite3.Connection:
        if self._is_memory:
            return self._shared_conn

        if not hasattr(self._local, "conn"):
            conn = sqlite3.connect(self.db_path, timeout=10.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys = ON")
            self._local.conn = conn
        else:
            self._local.conn.execute("PRAGMA foreign_keys = ON")
        return self._local.conn

    def _init_db(self, conn: sqlite3.Connection):
        with self._lock:
            conn.execute("PRAGMA foreign_keys = ON")
            if not self._is_memory:
                conn.execute("PRAGMA journal_mode=WAL")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS automation_executions (
                    automation_id TEXT NOT NULL,
                    occurrence_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    started_at REAL NOT NULL,
                    completed_at REAL,
                    error_message TEXT,
                    PRIMARY KEY (automation_id, occurrence_id)
                )
                """
            )
            # Create an index on automation_id for fast lookups
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_automation_executions_auto_id
                ON automation_executions (automation_id)
                """
            )
            conn.commit()

    def _row_to_execution(self, row: sqlite3.Row) -> ExecutionRecord:
        d = dict(row)
        return ExecutionRecord(
            automation_id=d["automation_id"],
            occurrence_id=d["occurrence_id"],
            status=ExecutionStatus(d["status"]),
            started_at=d["started_at"],
            completed_at=d["completed_at"],
            error_message=d["error_message"],
        )

    def record_execution(
        self, automation_id: str, occurrence_id: str, status: ExecutionStatus
    ) -> ExecutionRecord:
        conn = self._get_connection()
        now = time.time()

        try:
            conn.execute(
                """
                INSERT INTO automation_executions (
                    automation_id, occurrence_id, status, started_at, completed_at, error_message
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    automation_id,
                    occurrence_id,
                    status.value,
                    now,
                    None,
                    None,
                ),
            )
            conn.commit()
        except sqlite3.IntegrityError:
            raise ExecutionAlreadyExistsError(
                f"Execution record already exists for automation '{automation_id}' occurrence '{occurrence_id}'."
            )

        return ExecutionRecord(
            automation_id=automation_id,
            occurrence_id=occurrence_id,
            status=status,
            started_at=now,
        )

    def update_execution_status(
        self,
        automation_id: str,
        occurrence_id: str,
        status: ExecutionStatus,
        error_message: str | None = None,
    ) -> ExecutionRecord | None:
        conn = self._get_connection()
        now = time.time()

        # If terminal status, update completed_at
        is_terminal = status in {
            ExecutionStatus.COMPLETED,
            ExecutionStatus.FAILED,
            ExecutionStatus.SKIPPED,
        }
        completed_at = now if is_terminal else None

        cursor = conn.execute(
            """
            UPDATE automation_executions
            SET status = ?, completed_at = ?, error_message = ?
            WHERE automation_id = ? AND occurrence_id = ?
            """,
            (status.value, completed_at, error_message, automation_id, occurrence_id),
        )
        conn.commit()
        if cursor.rowcount == 0:
            return None

        return self.get_execution(automation_id, occurrence_id)

    def get_execution(
        self, automation_id: str, occurrence_id: str
    ) -> ExecutionRecord | None:
        conn = self._get_connection()
        cursor = conn.execute(
            "SELECT * FROM automation_executions WHERE automation_id = ? AND occurrence_id = ?",
            (automation_id, occurrence_id),
        )
        row = cursor.fetchone()
        if not row:
            return None
        return self._row_to_execution(row)

    def get_latest_execution(self, automation_id: str) -> ExecutionRecord | None:
        conn = self._get_connection()
        cursor = conn.execute(
            """
            SELECT * FROM automation_executions
            WHERE automation_id = ?
            ORDER BY started_at DESC
            LIMIT 1
            """,
            (automation_id,),
        )
        row = cursor.fetchone()
        if not row:
            return None
        return self._row_to_execution(row)

    def list_recent_executions(self, limit: int = 30) -> list[dict]:
        """Returns recent automation executions ordered newest-first."""
        capped = max(1, min(200, int(limit)))
        try:
            conn = self._get_connection()
            cursor = conn.execute(
                """
                SELECT automation_id, occurrence_id, status, started_at, completed_at, error_message
                FROM automation_executions
                ORDER BY started_at DESC
                LIMIT ?
                """,
                (capped,),
            )
            return [dict(row) for row in cursor.fetchall()]
        except Exception:
            return []

    def close(self):
        if self._is_memory and hasattr(self, "_shared_conn"):
            self._shared_conn.close()
        elif hasattr(self._local, "conn"):
            self._local.conn.close()
            delattr(self._local, "conn")
