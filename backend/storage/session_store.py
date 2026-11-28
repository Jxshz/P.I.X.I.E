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
                    updated_at REAL NOT NULL
                )
                """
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
                "CREATE INDEX IF NOT EXISTS idx_messages_session_timestamp ON messages(session_id, timestamp)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_sessions_updated_at ON sessions(updated_at DESC)"
            )
            conn.commit()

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

    def list_sessions(self, limit: int = 50) -> list[dict[str, Any]]:
        """Lists sessions ordered by newest updated_at timestamp."""
        with self._lock:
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

    def close(self):
        """Closes connections cleanly."""
        with self._lock:
            if self._use_shared_conn and hasattr(self, "_shared_conn"):
                self._shared_conn.close()
            elif hasattr(self._local, "conn"):
                self._local.conn.close()
                delattr(self._local, "conn")
