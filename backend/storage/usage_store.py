import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from backend.storage.db_adapter import connect_sqlite


class UsageStore:
    def __init__(self, db_path: str | None = None):
        if db_path is None:
            # Store in the same directory as this file by default
            db_path = str(Path(__file__).parent / "usage.db")
        self.db_path = db_path
        self._lock = threading.Lock()
        self._is_memory = db_path == ":memory:" or "mode=memory" in db_path
        self._conn: Any = None
        self._init_db()

    def _get_connection(self) -> Any:
        if self._conn is None:
            self._conn = connect_sqlite(
                self.db_path, timeout=5.0, check_same_thread=False
            )
        return self._conn

    def _init_db(self, conn: Any = None):
        with self._lock:
            target_conn = conn or self._get_connection()
            if not self._is_memory:
                target_conn.execute("PRAGMA journal_mode=WAL")
            target_conn.execute("""
                CREATE TABLE IF NOT EXISTS usage_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp REAL NOT NULL,
                    date_str TEXT NOT NULL,
                    model TEXT NOT NULL,
                    request_tokens INTEGER,
                    total_tokens INTEGER NOT NULL DEFAULT 0,
                    was_rate_limited BOOLEAN NOT NULL DEFAULT 0,
                    is_api_error BOOLEAN NOT NULL DEFAULT 0
                )
            """)
            cols = {
                row["name"]
                for row in target_conn.execute("PRAGMA table_info(usage_logs)").fetchall()
            }
            if "is_api_error" not in cols:
                target_conn.execute(
                    "ALTER TABLE usage_logs ADD COLUMN is_api_error BOOLEAN NOT NULL DEFAULT 0"
                )
            # Index for faster daily aggregation queries
            target_conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_date_str ON usage_logs(date_str)"
            )
            target_conn.commit()

    def record_success(
        self, model: str, total_tokens: int, request_tokens: int | None = None
    ):
        """Records a successful API request and its token usage."""
        with self._lock:
            conn = self._get_connection()
            now = time.time()
            date_str = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
            conn.execute(
                """
                INSERT INTO usage_logs (timestamp, date_str, model, request_tokens, total_tokens, was_rate_limited, is_api_error)
                VALUES (?, ?, ?, ?, ?, 0, 0)
            """,
                (now, date_str, model, request_tokens, total_tokens),
            )
            conn.commit()

    def record_rate_limit(self, model: str):
        """Records a request blocked by the TokenGovernor."""
        with self._lock:
            conn = self._get_connection()
            now = time.time()
            date_str = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
            conn.execute(
                """
                INSERT INTO usage_logs (timestamp, date_str, model, request_tokens, total_tokens, was_rate_limited, is_api_error)
                VALUES (?, ?, ?, NULL, 0, 1, 0)
            """,
                (now, date_str, model),
            )
            conn.commit()

    def record_api_error(self, model: str) -> None:
        """Records a non-429 upstream API error."""
        with self._lock:
            conn = self._get_connection()
            now = time.time()
            date_str = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
            conn.execute(
                """
                INSERT INTO usage_logs (timestamp, date_str, model, request_tokens, total_tokens, was_rate_limited, is_api_error)
                VALUES (?, ?, ?, NULL, 0, 0, 1)
            """,
                (now, date_str, model),
            )
            conn.commit()

    def get_api_error_count(self, date_str: str | None = None) -> int:
        """Returns recorded upstream non-429 API errors for today (or specified date_str)."""
        target_date = date_str or datetime.fromtimestamp(time.time()).strftime("%Y-%m-%d")
        with self._lock:
            conn = self._get_connection()
            row = conn.execute(
                """
                SELECT COALESCE(SUM(COALESCE(is_api_error, 0)), 0) as api_errors
                FROM usage_logs
                WHERE date_str = ?
            """,
                (target_date,),
            ).fetchone()
            return int(row["api_errors"] or 0) if row is not None else 0

    def get_daily_history(self, days: int = 30) -> dict[str, list[dict[str, Any]]]:
        """
        Returns aggregated usage for the last N days, newest first.
        """
        with self._lock:
            conn = self._get_connection()
            # Get data grouped by date_str
            cursor = conn.execute(
                """
                SELECT
                    date_str as date,
                    COUNT(CASE WHEN was_rate_limited = 0 AND COALESCE(is_api_error, 0) = 0 THEN 1 END) as requests,
                    SUM(total_tokens) as tokens,
                    SUM(was_rate_limited) as rate_limit_blocks,
                    SUM(COALESCE(is_api_error, 0)) as api_errors
                FROM usage_logs
                GROUP BY date_str
                ORDER BY date_str DESC
                LIMIT ?
            """,
                (days,),
            )

            results = []
            for row in cursor:
                results.append(
                    {
                        "date": row["date"],
                        "requests": row["requests"],
                        "tokens": row["tokens"] or 0,
                        "rate_limit_blocks": row["rate_limit_blocks"] or 0,
                        "api_errors": row["api_errors"] or 0,
                    }
                )

            return {"days": results}

    def close(self) -> None:
        """Closes database connection cleanly."""
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None
