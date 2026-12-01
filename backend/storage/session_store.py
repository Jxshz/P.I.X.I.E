import json
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from backend.storage.db_adapter import connect_sqlite, is_turso_enabled


class SessionStore:
    """
    SQLite persistence layer for P.I.X.I.E. chat sessions and message history.
    """

    def __init__(self, db_path: str | None = None):
        if db_path is None:
            db_path = str(Path(__file__).parent / "sessions.db")
        self.db_path = db_path
        self._local = threading.local()
        self._lock = threading.RLock()
        self._is_memory = db_path == ":memory:" or "mode=memory" in db_path
        self._use_shared_conn = self._is_memory or is_turso_enabled()

        if self._use_shared_conn:
            # Shared connection for in-memory DB or process-wide Turso/libSQL singleton
            self._shared_conn = connect_sqlite(self.db_path, check_same_thread=False)
            self._shared_conn.execute("PRAGMA foreign_keys = ON")
            self._init_db(self._shared_conn)
        else:
            self._init_db(self._get_connection())

    def _get_connection(self) -> Any:
        if self._use_shared_conn:
            return self._shared_conn

        if not hasattr(self._local, "conn"):
            conn = connect_sqlite(self.db_path, timeout=5.0, check_same_thread=True)
            conn.execute("PRAGMA foreign_keys = ON")
            self._local.conn = conn
        else:
            # Ensure foreign keys are enabled on existing thread connection
            self._local.conn.execute("PRAGMA foreign_keys = ON")
        return self._local.conn

    def _init_db(self, conn: Any):
        with self._lock:
            conn.execute("PRAGMA foreign_keys = ON")
            if not self._is_memory:
                conn.execute("PRAGMA journal_mode=WAL")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    rolling_summary TEXT NOT NULL DEFAULT '',
                    extracted_facts_json TEXT NOT NULL DEFAULT '[]'
                )
                """
            )

            # Migrate existing sessions tables smoothly
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(sessions)").fetchall()
            }
            if "rolling_summary" not in cols:
                conn.execute(
                    "ALTER TABLE sessions ADD COLUMN rolling_summary TEXT NOT NULL DEFAULT ''"
                )
            if "extracted_facts_json" not in cols:
                conn.execute(
                    "ALTER TABLE sessions ADD COLUMN extracted_facts_json TEXT NOT NULL DEFAULT '[]'"
                )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    tool_calls_json TEXT,
                    timestamp REAL NOT NULL,
                    FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
                )
                """
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_messages_session_timestamp ON messages(session_id, timestamp)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_messages_session_role ON messages(session_id, role)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sessions_updated_at ON sessions(updated_at DESC)"
            )
            conn.commit()
            try:
                self.prune_empty_sessions(min_age_seconds=300.0)
            except Exception:
                pass

    def create_session(
        self, title: str = "New Chat", session_id: str | None = None
    ) -> dict[str, Any]:
        """Creates a new session record."""
        with self._lock:
            conn = self._get_connection()
            sid = session_id or str(uuid.uuid4())
            now = time.time()
            conn.execute(
                """
                INSERT INTO sessions (id, title, created_at, updated_at)
                VALUES (?, ?, ?, ?)
                """,
                (sid, title, now, now),
            )
            conn.commit()
            return {
                "id": sid,
                "title": title,
                "created_at": now,
                "updated_at": now,
            }

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        """Retrieves session metadata by session_id."""
        with self._lock:
            conn = self._get_connection()
            cursor = conn.execute(
                "SELECT id, title, created_at, updated_at FROM sessions WHERE id = ?",
                (session_id,),
            )
            row = cursor.fetchone()
            if not row:
                return None
            return dict(row)

    def list_sessions(
        self, limit: int = 50, prune_stale_empty: bool = True
    ) -> list[dict[str, Any]]:
        """Lists sessions ordered by newest updated_at timestamp."""
        with self._lock:
            if prune_stale_empty:
                try:
                    self.prune_empty_sessions(min_age_seconds=300.0)
                except Exception:
                    pass
            conn = self._get_connection()
            cursor = conn.execute(
                """
                SELECT id, title, created_at, updated_at
                FROM sessions
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (limit,),
            )
            return [dict(row) for row in cursor.fetchall()]

    def prune_empty_sessions(
        self,
        min_age_seconds: float = 300.0,
        exclude_session_id: str | None = None,
    ) -> int:
        """Removes empty 0-message sessions older than min_age_seconds."""
        with self._lock:
            conn = self._get_connection()
            cutoff = time.time() - max(0.0, float(min_age_seconds))
            if exclude_session_id:
                cursor = conn.execute(
                    """
                    DELETE FROM sessions
                    WHERE id != ?
                      AND updated_at <= ?
                      AND NOT EXISTS (
                          SELECT 1 FROM messages m WHERE m.session_id = sessions.id
                      )
                    """,
                    (exclude_session_id, cutoff),
                )
            else:
                cursor = conn.execute(
                    """
                    DELETE FROM sessions
                    WHERE updated_at <= ?
                      AND NOT EXISTS (
                          SELECT 1 FROM messages m WHERE m.session_id = sessions.id
                      )
                    """,
                    (cutoff,),
                )
            conn.commit()
            return int(cursor.rowcount or 0)

    def vacuum(self) -> bool:
        """Compacts the SQLite database file to reclaim unused space."""
        if self._is_memory or is_turso_enabled():
            return False
        with self._lock:
            conn = self._get_connection()
            try:
                conn.commit()
                conn.execute("VACUUM")
                return True
            except Exception:
                return False

    def compact_storage(
        self,
        min_age_seconds: float = 300.0,
        exclude_session_id: str | None = None,
    ) -> dict[str, Any]:
        """Prunes empty 0-message sessions and compacts the SQLite file."""
        pruned = self.prune_empty_sessions(
            min_age_seconds=min_age_seconds,
            exclude_session_id=exclude_session_id,
        )
        vacuumed = self.vacuum()
        return {"pruned_sessions": pruned, "vacuumed": vacuumed}

    def get_session_memory(self, session_id: str) -> tuple[str, list[str]]:
        """Returns persisted (rolling_summary, extracted_facts) for a session."""
        with self._lock:
            conn = self._get_connection()
            row = conn.execute(
                "SELECT rolling_summary, extracted_facts_json FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            if not row:
                return "", []
            summary = str(row["rolling_summary"] or "")
            raw_facts = row["extracted_facts_json"] or "[]"
            try:
                parsed = json.loads(raw_facts)
                facts = [str(f) for f in parsed if str(f).strip()] if isinstance(parsed, list) else []
            except Exception:
                facts = []
            return summary, facts

    def update_session_memory(
        self,
        session_id: str,
        rolling_summary: str,
        extracted_facts: list[str],
    ) -> bool:
        """Persists compact rolling summary and extracted facts for a session."""
        with self._lock:
            conn = self._get_connection()
            cursor = conn.execute(
                """
                UPDATE sessions
                SET rolling_summary = ?, extracted_facts_json = ?
                WHERE id = ?
                """,
                (
                    rolling_summary,
                    json.dumps(extracted_facts, ensure_ascii=False),
                    session_id,
                ),
            )
            conn.commit()
            return (cursor.rowcount or 0) > 0

    def get_storage_stats(self) -> dict[str, int]:
        """Returns indexed row counts for sessions and messages."""
        with self._lock:
            conn = self._get_connection()
            sess_row = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()
            msg_row = conn.execute("SELECT COUNT(*) FROM messages").fetchone()
            return {
                "sessions_count": int(sess_row[0]) if sess_row else 0,
                "messages_count": int(msg_row[0]) if msg_row else 0,
            }

    def update_session_title(
        self, session_id: str, title: str
    ) -> dict[str, Any] | None:
        """Updates the title and updated_at timestamp of a session."""
        with self._lock:
            conn = self._get_connection()
            now = time.time()
            cursor = conn.execute(
                """
                UPDATE sessions
                SET title = ?, updated_at = ?
                WHERE id = ?
                """,
                (title, now, session_id),
            )
            conn.commit()
            if cursor.rowcount == 0:
                return None
            return self.get_session(session_id)

    def delete_session(self, session_id: str) -> bool:
        """Deletes a session and all its associated messages cleanly."""
        with self._lock:
            conn = self._get_connection()
            conn.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
            cursor = conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
            conn.commit()
            return cursor.rowcount > 0

    def delete_message(self, message_id: str) -> bool:
        """Deletes a single message record by ID cleanly."""
        with self._lock:
            conn = self._get_connection()
            cursor = conn.execute("DELETE FROM messages WHERE id = ?", (message_id,))
            conn.commit()
            return cursor.rowcount > 0

    def add_message(
        self,
        session_id: str,
        role: str,
        content: str,
        tool_calls_json: str | None = None,
        message_id: str | None = None,
        timestamp: float | None = None,
    ) -> dict[str, Any]:
        """
        Adds a message to the session.
        Raises sqlite3.IntegrityError if session_id does not exist.
        """
        with self._lock:
            conn = self._get_connection()
            mid = message_id or str(uuid.uuid4())
            ts = timestamp if timestamp is not None else time.time()

            # Insert message (foreign key enforcement guarantees session_id exists)
            conn.execute(
                """
                INSERT INTO messages (id, session_id, role, content, tool_calls_json, timestamp)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (mid, session_id, role, content, tool_calls_json, ts),
            )

            # Update parent session's updated_at timestamp
            conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?", (ts, session_id)
            )
            conn.commit()

            return {
                "id": mid,
                "session_id": session_id,
                "role": role,
                "content": content,
                "tool_calls_json": tool_calls_json,
                "timestamp": ts,
            }

    def get_messages(self, session_id: str) -> list[dict[str, Any]]:
        """Retrieves all messages for a session ordered by timestamp."""
        with self._lock:
            conn = self._get_connection()
            cursor = conn.execute(
                """
                SELECT id, session_id, role, content, tool_calls_json, timestamp
                FROM messages
                WHERE session_id = ?
                ORDER BY timestamp ASC, rowid ASC
                """,
                (session_id,),
            )
            return [dict(row) for row in cursor.fetchall()]

    def get_setting(self, key: str) -> str | None:
        """Retrieves a persisted global setting value by key."""
        with self._lock:
            conn = self._get_connection()
            cursor = conn.execute(
                "SELECT value FROM settings WHERE key = ?",
                (key,),
            )
            row = cursor.fetchone()
            return str(row["value"]) if row else None

    def set_setting(self, key: str, value: str) -> None:
        """Persists a global setting key-value pair atomically."""
        with self._lock:
            conn = self._get_connection()
            now = time.time()
            conn.execute(
                """
                INSERT INTO settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, value, now),
            )
            conn.commit()

    def close(self):
        """Closes connections cleanly."""
        with self._lock:
            if self._use_shared_conn and hasattr(self, "_shared_conn"):
                self._shared_conn.close()
            elif hasattr(self._local, "conn"):
                self._local.conn.close()
                delattr(self._local, "conn")
