import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path

from backend.automation.models import AutomationDefinition


class AutomationStore:
    """
    SQLite persistence layer for P.I.X.I.E. automation definitions.
    """

    def __init__(self, db_path: str | None = None):
        if db_path is None:
            db_path = str(Path(__file__).parent / "automations.db")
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
                CREATE TABLE IF NOT EXISTS automations (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL,
                    trigger_type TEXT NOT NULL,
                    trigger_config_json TEXT NOT NULL,
                    workflow_json TEXT NOT NULL,
                    enabled INTEGER NOT NULL,
                    auth_metadata_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            conn.commit()

    def _row_to_automation(self, row: sqlite3.Row) -> AutomationDefinition:
        d = dict(row)
        return AutomationDefinition.from_dict(
            {
                "automation_id": d["id"],
                "name": d["name"],
                "description": d["description"],
                "trigger_definition": {
                    "type": d["trigger_type"],
                    "configuration": json.loads(d["trigger_config_json"]),
                },
                "workflow_definition": json.loads(d["workflow_json"]),
                "enabled": bool(d["enabled"]),
                "authorization_metadata": json.loads(d["auth_metadata_json"]),
                "created_at": d["created_at"],
                "updated_at": d["updated_at"],
            }
        )

    def create_automation(
        self, definition: AutomationDefinition
    ) -> AutomationDefinition:
        conn = self._get_connection()
        now = time.time()

        if not definition.automation_id:
            definition.automation_id = str(uuid.uuid4())

        definition.created_at = definition.created_at or now
        definition.updated_at = definition.updated_at or now

        try:
            conn.execute(
                """
                INSERT INTO automations (
                    id, name, description, trigger_type, trigger_config_json,
                    workflow_json, enabled, auth_metadata_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    definition.automation_id,
                    definition.name,
                    definition.description,
                    definition.trigger_definition.type.value,
                    json.dumps(definition.trigger_definition.configuration),
                    json.dumps(definition.workflow_definition),
                    1 if definition.enabled else 0,
                    json.dumps(definition.authorization_metadata),
                    definition.created_at,
                    definition.updated_at,
                ),
            )
            conn.commit()
        except sqlite3.IntegrityError:
            raise ValueError(
                f"Automation with ID '{definition.automation_id}' already exists."
            )

        return definition

    def get_automation(self, automation_id: str) -> AutomationDefinition | None:
        conn = self._get_connection()
        cursor = conn.execute(
            "SELECT * FROM automations WHERE id = ?", (automation_id,)
        )
        row = cursor.fetchone()
        if not row:
            return None
        return self._row_to_automation(row)

    def list_automations(self) -> list[AutomationDefinition]:
        conn = self._get_connection()
        cursor = conn.execute("SELECT * FROM automations ORDER BY updated_at DESC")
        return [self._row_to_automation(row) for row in cursor.fetchall()]

    def update_automation(
        self, definition: AutomationDefinition
    ) -> AutomationDefinition | None:
        conn = self._get_connection()
        now = time.time()
        definition.updated_at = now

        cursor = conn.execute(
            """
            UPDATE automations
            SET name = ?, description = ?, trigger_type = ?, trigger_config_json = ?,
                workflow_json = ?, enabled = ?, auth_metadata_json = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                definition.name,
                definition.description,
                definition.trigger_definition.type.value,
                json.dumps(definition.trigger_definition.configuration),
                json.dumps(definition.workflow_definition),
                1 if definition.enabled else 0,
                json.dumps(definition.authorization_metadata),
                definition.updated_at,
                definition.automation_id,
            ),
        )
        conn.commit()
        if cursor.rowcount == 0:
            return None
        return definition

    def delete_automation(self, automation_id: str) -> bool:
        conn = self._get_connection()
        cursor = conn.execute("DELETE FROM automations WHERE id = ?", (automation_id,))
        conn.commit()
        return cursor.rowcount > 0

    def set_automation_state(self, automation_id: str, enabled: bool) -> bool:
        conn = self._get_connection()
        now = time.time()
        cursor = conn.execute(
            "UPDATE automations SET enabled = ?, updated_at = ? WHERE id = ?",
            (1 if enabled else 0, now, automation_id),
        )
        conn.commit()
        return cursor.rowcount > 0

    def close(self):
        if self._is_memory and hasattr(self, "_shared_conn"):
            self._shared_conn.close()
        elif hasattr(self._local, "conn"):
            self._local.conn.close()
            delattr(self._local, "conn")
