import json
import sqlite3
import subprocess
import tempfile

import pytest

from backend.audit.observer import AuditObserver
from backend.storage.audit_store import AuditStore
from backend.tools.calendar_mac import CreateEventTool, GetEventTool, ListEventsTool
from backend.tools.registry import ToolRegistry
from backend.tools.reminders_mac import CreateReminderTool


@pytest.fixture
def audit_db():
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = f.name
    yield db_path
    import os

    if os.path.exists(db_path):
        os.remove(db_path)


@pytest.fixture
def registry(audit_db):
    reg = ToolRegistry()
    reg.audit = AuditObserver(AuditStore(db_path=audit_db))
    reg.register(CreateEventTool())
    reg.register(ListEventsTool())
    reg.register(GetEventTool())
    reg.register(CreateReminderTool())
    # Override require_confirmation so we can execute directly for testing
    reg.require_confirmation = False
    return reg


def get_events(db_path):
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM audit_events ORDER BY id ASC")
        return [dict(row) for row in cursor.fetchall()]


def test_calendar_privacy_scrubbing_error(registry, audit_db, monkeypatch):
    args = json.dumps(
        {
            "title": "Super Secret Meeting",
            "start_iso": "2030-01-01T10:00:00+00:00",
            "end_iso": "2030-01-01T11:00:00+00:00",
            "location": "Hidden Lair",
            "notes": "Nuclear launch codes: 12345",
        }
    )

    # Mock subprocess.run to simulate a failure that echoes the private data in stderr/stdout
    def mock_run(*args, **kwargs):
        class MockResult:
            returncode = 1
            stdout = '{"error": "Super Secret Meeting failed"}'
            stderr = "SyntaxError: Unexpected token Nuclear launch codes: 12345"

        return MockResult()

    monkeypatch.setattr(subprocess, "run", mock_run)

    # Call the tool (this should fail but not leak private data)
    res = registry.execute_tool(
        "create_event", args, tool_call_id="call_priv_1", is_confirmed=True
    )
    data = json.loads(res)

    # Validate the tool response doesn't leak stderr/stdout
    assert data["status"] == "error"
    assert "Super Secret" not in str(data)
    assert "Nuclear" not in str(data)

    # Verify Audit DB
    events = get_events(audit_db)
    for e in events:
        evt_str = str(e.values())
        assert "Super Secret" not in evt_str
        assert "Nuclear" not in evt_str
        assert "Hidden Lair" not in evt_str


def test_reminders_privacy_scrubbing_error(registry, audit_db, monkeypatch):
    args = json.dumps({"title": "Buy Secret Gift", "notes": "Surprise party details"})

    # Mock subprocess.run to simulate a parsed JSON error containing private data
    def mock_run(*args, **kwargs):
        class MockResult:
            returncode = 0
            stdout = '{"error": "Cannot create Buy Secret Gift: Surprise party details invalid"}'
            stderr = ""

        return MockResult()

    monkeypatch.setattr(subprocess, "run", mock_run)

    res = registry.execute_tool(
        "create_reminder", args, tool_call_id="call_priv_2", is_confirmed=True
    )
    data = json.loads(res)

    assert data["status"] == "error"
    assert "Secret Gift" not in str(data)
    assert "Surprise party" not in str(data)

    events = get_events(audit_db)
    for e in events:
        evt_str = str(e.values())
        assert "Secret Gift" not in evt_str
        assert "Surprise party" not in evt_str
