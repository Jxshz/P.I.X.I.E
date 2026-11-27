import json
import sqlite3
import tempfile
import time

import pytest

from backend.agent.orchestration import ActionOrchestrator, ActionPlan, ActionStep
from backend.audit.observer import AuditEventType, AuditObserver
from backend.storage.audit_store import AuditStore
from backend.tools.base import BaseTool
from backend.tools.execution import ActionExecutionError
from backend.tools.permissions import PermissionLevel
from backend.tools.registry import ConfirmationRequiredException, ToolRegistry


class DummySafeTool(BaseTool):
    name = "dummy_safe"
    description = "Safe tool"
    schema = {"type": "object", "properties": {"arg": {"type": "string"}}}
    permission = PermissionLevel.SAFE

    def execute(self, context, **kwargs):
        return f"safe_{kwargs.get('arg')}"


class DummyConfirmTool(BaseTool):
    name = "dummy_confirm"
    description = "Confirm tool"
    schema = {"type": "object", "properties": {"arg": {"type": "string"}}}
    permission = PermissionLevel.CONFIRM_REQUIRED

    def execute(self, context, **kwargs):
        return f"confirm_{kwargs.get('arg')}"


class DummyFailTool(BaseTool):
    name = "dummy_fail"
    description = "Fail tool"
    schema = {"type": "object", "properties": {"arg": {"type": "string"}}}
    permission = PermissionLevel.SAFE

    def execute(self, context, **kwargs):
        raise ActionExecutionError("dummy_error", "It failed")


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
    reg.register(DummySafeTool())
    reg.register(DummyConfirmTool())
    reg.register(DummyFailTool())
    return reg


def get_events(db_path):
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM audit_events ORDER BY id ASC")
        return [dict(row) for row in cursor.fetchall()]


def test_safe_lifecycle(registry, audit_db):
    args = json.dumps({"arg": "test"})
    res = registry.execute_tool("dummy_safe", args, tool_call_id="call_123")

    data = json.loads(res)
    assert data["status"] == "success"

    events = get_events(audit_db)
    types = [e["event_type"] for e in events]

    assert AuditEventType.REQUESTED.value in types
    assert AuditEventType.PERMISSION_CHECKED.value in types
    assert AuditEventType.STARTED.value in types
    assert AuditEventType.SUCCEEDED.value in types

    # Privacy check: No raw payload arguments anywhere in DB
    for e in events:
        assert "test" not in str(e.values())
        assert e["correlation_id"] == "call_123"
        assert e["tool_name"] == "dummy_safe"


def test_confirm_lifecycle(registry, audit_db):
    args = json.dumps({"arg": "secret_data"})
    with pytest.raises(ConfirmationRequiredException):
        registry.execute_tool("dummy_confirm", args, tool_call_id="call_456")

    events = get_events(audit_db)
    types = [e["event_type"] for e in events]
    assert AuditEventType.REQUESTED.value in types
    assert AuditEventType.PERMISSION_CHECKED.value in types
    assert AuditEventType.CONFIRMATION_REQUIRED.value in types
    assert AuditEventType.STARTED.value not in types  # Never started

    # Simulate User Approval
    registry.audit.log(
        AuditEventType.APPROVED, tool_name="dummy_confirm", correlation_id="call_456"
    )
    registry.execute_tool(
        "dummy_confirm", args, tool_call_id="call_456", is_confirmed=True
    )

    events2 = get_events(audit_db)
    types2 = [e["event_type"] for e in events2]
    assert AuditEventType.APPROVED.value in types2
    assert AuditEventType.STARTED.value in types2
    assert AuditEventType.SUCCEEDED.value in types2


def test_failure_isolation(registry, audit_db, monkeypatch):
    """Ensure audit DB crash does not bypass security or execution"""
    args = json.dumps({"arg": "test"})

    def boom(*args, **kwargs):
        raise Exception("Database explosion!")

    monkeypatch.setattr(sqlite3, "connect", boom)

    # Tool should still execute successfully without throwing error
    res = registry.execute_tool("dummy_safe", args, tool_call_id="call_789")
    data = json.loads(res)
    assert data["status"] == "success"


def test_failed_tool(registry, audit_db):
    args = json.dumps({"arg": "test"})
    registry.execute_tool("dummy_fail", args, tool_call_id="call_999")
    events = get_events(audit_db)
    assert events[-1]["event_type"] == AuditEventType.FAILED.value
    assert events[-1]["error_classification"] == "dummy_error"


def test_orchestration_correlation(registry, audit_db):
    orch = ActionOrchestrator(registry)
    plan = ActionPlan(
        steps=[
            ActionStep(
                step_id="step1", tool_name="dummy_safe", arguments={"arg": "first"}
            ),
            ActionStep(
                step_id="step2",
                tool_name="dummy_fail",
                arguments={"arg": "second"},
                dependencies=["step1"],
            ),
            ActionStep(
                step_id="step3",
                tool_name="dummy_safe",
                arguments={"arg": "third"},
                dependencies=["step2"],
            ),
        ]
    )

    class FakeContext:
        tool_call_id = "orch_call"
        is_confirmed = False
        session_id = None
        cancel_event = None

    orch.execute_plan(FakeContext(), plan)

    events = get_events(audit_db)

    # Check Step 1 succeeded
    step1_success = [
        e
        for e in events
        if e["step_id"] == "step1" and e["event_type"] == AuditEventType.SUCCEEDED.value
    ]
    assert len(step1_success) == 1

    # Check Step 2 failed
    step2_fail = [
        e
        for e in events
        if e["step_id"] == "step2" and e["event_type"] == AuditEventType.FAILED.value
    ]
    assert len(step2_fail) == 1

    # Check Step 3 skipped
    step3_skip = [
        e
        for e in events
        if e["step_id"] == "step3" and e["event_type"] == AuditEventType.SKIPPED.value
    ]
    assert len(step3_skip) == 1


def test_audit_retention_pruning(audit_db):
    store = AuditStore(db_path=audit_db)
    now = time.time()

    with sqlite3.connect(audit_db) as conn:
        cursor = conn.cursor()
        # Insert 15,000 events exactly at `now`
        many_events = [(now, "requested", "tool")] * 15000
        cursor.executemany(
            "INSERT INTO audit_events (timestamp, event_type, tool_name) VALUES (?, ?, ?)",
            many_events,
        )

        # Insert 1 event 40 days old
        old_time = now - (40 * 24 * 60 * 60)
        cursor.execute(
            "INSERT INTO audit_events (timestamp, event_type, tool_name) VALUES (?, ?, ?)",
            (old_time, "old", "tool"),
        )
        conn.commit()

    # Trigger prune
    store._prune_retention()

    with sqlite3.connect(audit_db) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM audit_events")
        count = cursor.fetchone()[0]

        cursor.execute("SELECT event_type FROM audit_events WHERE event_type='old'")
        old_events = cursor.fetchall()

    assert count <= 10000
    assert len(old_events) == 0
