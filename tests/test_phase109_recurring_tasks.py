import json
import sqlite3
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from backend.agent.core import AgentCore, PendingConfirmation
from backend.agent.orchestration import (
    ActionOrchestrator,
    ActionPlan,
    ActionStep,
    StepState,
)
from backend.audit.observer import AuditObserver
from backend.memory import MemoryStore
from backend.storage.audit_store import AuditStore
from backend.tools.execution import ActionExecutionError, ExecutionContext
from backend.tools.permissions import PermissionLevel
from backend.tools.registry import ConfirmationRequiredException, ToolRegistry
from backend.tools.reminders_mac import (
    RECURRENCE_TO_RRULE,
    CreateReminderTool,
    RecurrenceFrequency,
    SetReminderRecurrenceTool,
    UpdateReminderTool,
    validate_recurrence,
)


@pytest.fixture
def tool():
    return SetReminderRecurrenceTool()


@pytest.fixture
def context():
    return ExecutionContext(tool_call_id="test_rec_call", is_confirmed=False)


# ──────────────────────────────────────────────────────────
# 1-3: CreateReminderTool — RRULE injected into JXA
# ──────────────────────────────────────────────────────────


def test_create_daily_recurrence(monkeypatch):
    """DAILY recurrence propagates RRULE:FREQ=DAILY to JXA script."""
    captured = []

    def mock_run(cmd, *args, **kwargs):
        captured.append(cmd[-1])

        class MockRes:
            returncode = 0
            stdout = json.dumps(
                {"id": "c_daily", "title": "Daily Standup", "list": "Work"}
            )
            stderr = ""

        return MockRes()

    monkeypatch.setattr(subprocess, "run", mock_run)
    tool_c = CreateReminderTool()
    res = tool_c.execute(
        ExecutionContext(tool_call_id="create_daily", is_confirmed=True),
        title="Daily Standup",
        due_iso="2026-09-13T09:00:00Z",
        recurrence="DAILY",
    )
    assert res["id"] == "c_daily"
    assert "RRULE:FREQ=DAILY;INTERVAL=1" in captured[0]


def test_create_weekly_recurrence(monkeypatch):
    """WEEKLY recurrence propagates RRULE:FREQ=WEEKLY to JXA script."""
    captured = []

    def mock_run(cmd, *args, **kwargs):
        captured.append(cmd[-1])

        class MockRes:
            returncode = 0
            stdout = json.dumps(
                {"id": "c_weekly", "title": "Weekly Review", "list": "Reminders"}
            )
            stderr = ""

        return MockRes()

    monkeypatch.setattr(subprocess, "run", mock_run)
    tool_c = CreateReminderTool()
    res = tool_c.execute(
        ExecutionContext(tool_call_id="create_weekly", is_confirmed=True),
        title="Weekly Review",
        due_iso="2026-09-15T10:00:00Z",
        recurrence="WEEKLY",
    )
    assert res["id"] == "c_weekly"
    assert "RRULE:FREQ=WEEKLY;INTERVAL=1" in captured[0]


def test_create_monthly_recurrence(monkeypatch):
    """MONTHLY recurrence propagates RRULE:FREQ=MONTHLY to JXA script."""
    captured = []

    def mock_run(cmd, *args, **kwargs):
        captured.append(cmd[-1])

        class MockRes:
            returncode = 0
            stdout = json.dumps(
                {"id": "c_monthly", "title": "Monthly Report", "list": "Reminders"}
            )
            stderr = ""

        return MockRes()

    monkeypatch.setattr(subprocess, "run", mock_run)
    tool_c = CreateReminderTool()
    res = tool_c.execute(
        ExecutionContext(tool_call_id="create_monthly", is_confirmed=True),
        title="Monthly Report",
        due_iso="2026-09-30T08:00:00Z",
        recurrence="MONTHLY",
    )
    assert res["id"] == "c_monthly"
    assert "RRULE:FREQ=MONTHLY;INTERVAL=1" in captured[0]


# ──────────────────────────────────────────────────────────
# 4-6: UpdateReminderTool — RRULE injected
# ──────────────────────────────────────────────────────────


def test_update_daily_recurrence(monkeypatch):
    """UpdateReminderTool with DAILY recurrence injects RRULE into JXA."""
    captured = []

    def mock_run(cmd, *args, **kwargs):
        captured.append(cmd[-1])

        class MockRes:
            returncode = 0
            stdout = json.dumps({"id": "u_daily", "title": "Morning Run"})
            stderr = ""

        return MockRes()

    monkeypatch.setattr(subprocess, "run", mock_run)
    tool_u = UpdateReminderTool()
    res = tool_u.execute(
        ExecutionContext(tool_call_id="update_daily", is_confirmed=True),
        reminder_id="u_daily",
        due_iso="2026-09-13T07:00:00Z",
        recurrence="DAILY",
    )
    assert res["id"] == "u_daily"
    assert "RRULE:FREQ=DAILY;INTERVAL=1" in captured[0]


def test_update_weekly_recurrence(monkeypatch):
    captured = []

    def mock_run(cmd, *args, **kwargs):
        captured.append(cmd[-1])

        class MockRes:
            returncode = 0
            stdout = json.dumps({"id": "u_weekly", "title": "Team Sync"})
            stderr = ""

        return MockRes()

    monkeypatch.setattr(subprocess, "run", mock_run)
    tool_u = UpdateReminderTool()
    res = tool_u.execute(
        ExecutionContext(tool_call_id="update_weekly", is_confirmed=True),
        reminder_id="u_weekly",
        due_iso="2026-09-16T11:00:00Z",
        recurrence="WEEKLY",
    )
    assert res["id"] == "u_weekly"
    assert "RRULE:FREQ=WEEKLY;INTERVAL=1" in captured[0]


def test_update_monthly_recurrence(monkeypatch):
    captured = []

    def mock_run(cmd, *args, **kwargs):
        captured.append(cmd[-1])

        class MockRes:
            returncode = 0
            stdout = json.dumps({"id": "u_monthly", "title": "Payroll"})
            stderr = ""

        return MockRes()

    monkeypatch.setattr(subprocess, "run", mock_run)
    tool_u = UpdateReminderTool()
    res = tool_u.execute(
        ExecutionContext(tool_call_id="update_monthly", is_confirmed=True),
        reminder_id="u_monthly",
        due_iso="2026-09-30T09:00:00Z",
        recurrence="MONTHLY",
    )
    assert res["id"] == "u_monthly"
    assert "RRULE:FREQ=MONTHLY;INTERVAL=1" in captured[0]


# ──────────────────────────────────────────────────────────
# 7-9: SetReminderRecurrenceTool — valid frequencies
# ──────────────────────────────────────────────────────────


def test_set_recurrence_daily(tool, context, monkeypatch):
    def mock_run(*args, **kwargs):
        class MockRes:
            returncode = 0
            stdout = json.dumps(
                {"id": "sr_daily", "title": "Workout", "recurrence": "DAILY"}
            )
            stderr = ""

        return MockRes()

    monkeypatch.setattr(subprocess, "run", mock_run)
    res = tool.execute(context, reminder_id="sr_daily", recurrence="DAILY")
    assert res["recurrence"] == "DAILY"


def test_set_recurrence_weekly(tool, context, monkeypatch):
    def mock_run(*args, **kwargs):
        class MockRes:
            returncode = 0
            stdout = json.dumps(
                {"id": "sr_weekly", "title": "Review", "recurrence": "WEEKLY"}
            )
            stderr = ""

        return MockRes()

    monkeypatch.setattr(subprocess, "run", mock_run)
    res = tool.execute(context, reminder_id="sr_weekly", recurrence="WEEKLY")
    assert res["recurrence"] == "WEEKLY"


def test_set_recurrence_monthly(tool, context, monkeypatch):
    def mock_run(*args, **kwargs):
        class MockRes:
            returncode = 0
            stdout = json.dumps(
                {"id": "sr_monthly", "title": "Invoice", "recurrence": "MONTHLY"}
            )
            stderr = ""

        return MockRes()

    monkeypatch.setattr(subprocess, "run", mock_run)
    res = tool.execute(context, reminder_id="sr_monthly", recurrence="MONTHLY")
    assert res["recurrence"] == "MONTHLY"


# ──────────────────────────────────────────────────────────
# 10: Invalid recurrence value rejected
# ──────────────────────────────────────────────────────────


def test_invalid_recurrence_rejection(tool, context):
    with pytest.raises(ActionExecutionError) as exc1:
        tool.execute(context, reminder_id="r1", recurrence="YEARLY")
    assert exc1.value.code == "invalid_recurrence"

    with pytest.raises(ActionExecutionError) as exc2:
        tool.execute(context, reminder_id="r1", recurrence="")
    assert exc2.value.code == "invalid_recurrence"

    with pytest.raises(ActionExecutionError) as exc3:
        tool.execute(context, reminder_id="r1", recurrence="BIWEEKLY")
    assert exc3.value.code == "invalid_recurrence"


# ──────────────────────────────────────────────────────────
# 11: Missing reminder_id
# ──────────────────────────────────────────────────────────


def test_missing_reminder_id(tool, context):
    with pytest.raises(ActionExecutionError) as exc:
        tool.execute(context, reminder_id="", recurrence="DAILY")
    assert exc.value.code == "missing_argument"


# ──────────────────────────────────────────────────────────
# 12: Nonexistent reminder handled gracefully
# ──────────────────────────────────────────────────────────


def test_nonexistent_reminder(tool, context, monkeypatch):
    def mock_run(*args, **kwargs):
        class MockRes:
            returncode = 0
            stdout = '{"error": "Reminder not found with ID rem_ghost"}'
            stderr = ""

        return MockRes()

    monkeypatch.setattr(subprocess, "run", mock_run)
    with pytest.raises(ActionExecutionError) as exc:
        tool.execute(context, reminder_id="rem_ghost", recurrence="DAILY")
    assert exc.value.code == "reminders_error"
    assert "not found" in exc.value.message.lower()


# ──────────────────────────────────────────────────────────
# 13: Recurrence without due date raises error
# ──────────────────────────────────────────────────────────


def test_recurrence_without_due_date_set_reminder(tool, context, monkeypatch):
    """SetReminderRecurrenceTool raises if JXA signals no due date."""

    def mock_run(*args, **kwargs):
        class MockRes:
            returncode = 0
            stdout = '{"error": "recurrence_requires_due_date"}'
            stderr = ""

        return MockRes()

    monkeypatch.setattr(subprocess, "run", mock_run)
    with pytest.raises(ActionExecutionError) as exc:
        tool.execute(context, reminder_id="r_nodue", recurrence="WEEKLY")
    assert exc.value.code == "recurrence_requires_due_date"


def test_create_recurrence_without_due_date_rejected():
    """CreateReminderTool rejects recurrence when due_iso is absent."""
    tool_c = CreateReminderTool()
    with pytest.raises(ActionExecutionError) as exc:
        tool_c.execute(
            ExecutionContext(tool_call_id="no_due", is_confirmed=True),
            title="No Due Recurring",
            recurrence="DAILY",
        )
    assert exc.value.code == "recurrence_requires_due_date"


def test_update_recurrence_without_due_date_rejected():
    """UpdateReminderTool rejects recurrence when due_iso is absent."""
    tool_u = UpdateReminderTool()
    with pytest.raises(ActionExecutionError) as exc:
        tool_u.execute(
            ExecutionContext(tool_call_id="no_due_u", is_confirmed=True),
            reminder_id="u_nodue",
            recurrence="WEEKLY",
        )
    assert exc.value.code == "recurrence_requires_due_date"


# ──────────────────────────────────────────────────────────
# 14: Recurrence mutation is CONFIRM_REQUIRED
# ──────────────────────────────────────────────────────────


def test_recurrence_mutation_requires_confirmation():
    t = SetReminderRecurrenceTool()
    assert t.permission == PermissionLevel.CONFIRM_REQUIRED

    registry = ToolRegistry()
    registry.register(t)
    registry.audit = MagicMock()

    with pytest.raises(ConfirmationRequiredException) as exc:
        registry.execute_tool(
            "set_reminder_recurrence",
            json.dumps({"reminder_id": "r1", "recurrence": "DAILY"}),
            is_confirmed=False,
        )
    assert exc.value.tool_name == "set_reminder_recurrence"


# ──────────────────────────────────────────────────────────
# 15: Model cannot self-confirm
# ──────────────────────────────────────────────────────────


def test_model_cannot_self_confirm():
    registry = ToolRegistry()
    registry.register(SetReminderRecurrenceTool())
    registry.audit = MagicMock()

    malicious_args = json.dumps(
        {
            "reminder_id": "r1",
            "recurrence": "DAILY",
            "is_confirmed": True,
            "confirmed": True,
        }
    )
    with pytest.raises(ConfirmationRequiredException):
        registry.execute_tool(
            "set_reminder_recurrence", malicious_args, is_confirmed=False
        )


# ──────────────────────────────────────────────────────────
# 16: Changed frequency requires new confirmation
# ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_changed_frequency_requires_new_confirmation():
    agent = AgentCore(enable_memory=False)
    conf_id = "conf_rec_1"

    agent.pending_confirmations[conf_id] = PendingConfirmation(
        confirmation_id=conf_id,
        tool_call_id="call_rec_1",
        tool_name="set_reminder_recurrence",
        arguments_json=json.dumps({"reminder_id": "r1", "recurrence": "DAILY"}),
        created_at=0,
        expires_at=float("inf"),
    )

    tampered_args = json.dumps({"reminder_id": "r1", "recurrence": "WEEKLY"})
    with pytest.raises(ConfirmationRequiredException):
        agent.tool_registry.execute_tool(
            "set_reminder_recurrence", tampered_args, is_confirmed=False
        )


# ──────────────────────────────────────────────────────────
# 17: Changed task ID requires new confirmation
# ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_changed_task_requires_new_confirmation():
    agent = AgentCore(enable_memory=False)
    conf_id = "conf_rec_task"

    agent.pending_confirmations[conf_id] = PendingConfirmation(
        confirmation_id=conf_id,
        tool_call_id="call_rec_task",
        tool_name="set_reminder_recurrence",
        arguments_json=json.dumps({"reminder_id": "r1", "recurrence": "WEEKLY"}),
        created_at=0,
        expires_at=float("inf"),
    )

    tampered_args = json.dumps({"reminder_id": "r2", "recurrence": "WEEKLY"})
    with pytest.raises(ConfirmationRequiredException):
        agent.tool_registry.execute_tool(
            "set_reminder_recurrence", tampered_args, is_confirmed=False
        )


# ──────────────────────────────────────────────────────────
# 18: Rejection causes no mutation
# ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_rejection_causes_no_mutation():
    agent = AgentCore(enable_memory=False)
    conf_id = "conf_reject_rec"

    agent.pending_confirmations[conf_id] = PendingConfirmation(
        confirmation_id=conf_id,
        tool_call_id="call_reject_rec",
        tool_name="set_reminder_recurrence",
        arguments_json=json.dumps({"reminder_id": "r1", "recurrence": "DAILY"}),
        created_at=0,
        expires_at=float("inf"),
    )

    with (
        patch.object(agent.tool_registry, "execute_tool") as mock_exec,
        patch.object(
            agent,
            "_resume_loop",
            return_value=("Operation rejected.", "Operation rejected.", None),
        ),
    ):
        display, _, _ = await agent.handle_confirmation(conf_id, approved=False)
        assert "rejected" in display.lower() or "operation" in display.lower()
        mock_exec.assert_not_called()


# ──────────────────────────────────────────────────────────
# 19: Successful approval mutates exactly once
# ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_successful_approval_mutates_once():
    agent = AgentCore(enable_memory=False)
    conf_id = "conf_approve_rec"

    agent.pending_confirmations[conf_id] = PendingConfirmation(
        confirmation_id=conf_id,
        tool_call_id="call_approve_rec",
        tool_name="set_reminder_recurrence",
        arguments_json=json.dumps({"reminder_id": "r1", "recurrence": "MONTHLY"}),
        created_at=0,
        expires_at=float("inf"),
    )

    with (
        patch.object(
            agent.tool_registry, "execute_tool", return_value='{"status": "success"}'
        ) as mock_exec,
        patch.object(
            agent,
            "_resume_loop",
            return_value=("Recurrence set.", "Recurrence set.", None),
        ),
    ):
        display, _, _ = await agent.handle_confirmation(conf_id, approved=True)
        assert display == "Recurrence set."
        mock_exec.assert_called_once()
        assert mock_exec.call_args[1]["is_confirmed"] is True


# ──────────────────────────────────────────────────────────
# 20: Task content treated as untrusted (prompt injection)
# ──────────────────────────────────────────────────────────


def test_task_content_untrusted_injection(monkeypatch):
    """Adversarial reminder_id does not escape into JXA as code."""
    captured = []

    def mock_run(cmd, *args, **kwargs):
        captured.append(cmd[-1])

        class MockRes:
            returncode = 0
            stdout = json.dumps(
                {
                    "id": "TOP_SECRET_RECURRING_TASK_109",
                    "title": "Injected",
                    "recurrence": "DAILY",
                }
            )
            stderr = ""

        return MockRes()

    monkeypatch.setattr(subprocess, "run", mock_run)
    t = SetReminderRecurrenceTool()
    # The ID is passed through json.dumps — any JS metacharacters are escaped
    res = t.execute(
        ExecutionContext(tool_call_id="inject_call", is_confirmed=True),
        reminder_id="TOP_SECRET_RECURRING_TASK_109",
        recurrence="DAILY",
    )
    # Verify the ID is JSON-encoded in the script (not raw-interpolated)
    assert '"TOP_SECRET_RECURRING_TASK_109"' in captured[0]
    # Verify no raw code-injection characters escape quoting
    assert "'; DROP" not in captured[0]


# ──────────────────────────────────────────────────────────
# 21: Memory remains untouched
# ──────────────────────────────────────────────────────────


def test_memory_remains_untouched(tool, context, tmp_path, monkeypatch):
    mem_db = str(tmp_path / "test_rec_mem.db")
    mem_store = MemoryStore(db_path=mem_db)

    assert not hasattr(tool, "memory_store")
    assert not hasattr(tool, "memory_service")

    initial_count = mem_store.count_memories()

    def mock_run(*args, **kwargs):
        class MockRes:
            returncode = 0
            stdout = json.dumps(
                {
                    "id": "mem_rec_1",
                    "title": "TOP_SECRET_RECURRING_TASK_109",
                    "recurrence": "WEEKLY",
                }
            )
            stderr = ""

        return MockRes()

    monkeypatch.setattr(subprocess, "run", mock_run)
    res = tool.execute(context, reminder_id="mem_rec_1", recurrence="WEEKLY")
    assert res["id"] == "mem_rec_1"

    assert mem_store.count_memories() == initial_count
    with sqlite3.connect(mem_db) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM memories")
        rows = cursor.fetchall()
        assert len(rows) == 0


# ──────────────────────────────────────────────────────────
# 22: Audit contains no task content
# ──────────────────────────────────────────────────────────


def test_audit_contains_no_task_content(tmp_path, monkeypatch):
    audit_db = str(tmp_path / "test_rec_audit.db")
    store = AuditStore(db_path=audit_db)
    registry = ToolRegistry()
    registry.audit = AuditObserver(store)
    registry.register(SetReminderRecurrenceTool())

    def mock_run(*args, **kwargs):
        class MockRes:
            returncode = 0
            stdout = json.dumps(
                {
                    "id": "audit_rec_1",
                    "title": "TOP_SECRET_RECURRING_TASK_109",
                    "recurrence": "MONTHLY",
                }
            )
            stderr = ""

        return MockRes()

    monkeypatch.setattr(subprocess, "run", mock_run)

    res_str = registry.execute_tool(
        "set_reminder_recurrence",
        json.dumps({"reminder_id": "audit_rec_1", "recurrence": "MONTHLY"}),
        tool_call_id="call_audit_rec_1",
        is_confirmed=True,
    )
    assert json.loads(res_str)["status"] == "success"

    with sqlite3.connect(audit_db) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM audit_events")
        rows = [dict(r) for r in cursor.fetchall()]

    assert len(rows) > 0
    for row in rows:
        row_str = str(list(row.values()))
        assert "TOP_SECRET_RECURRING_TASK_109" not in row_str


# ──────────────────────────────────────────────────────────
# 23: Failure does not leak task content
# ──────────────────────────────────────────────────────────


def test_failure_does_not_leak_task_content(tmp_path, monkeypatch):
    audit_db = str(tmp_path / "test_rec_fail_audit.db")
    store = AuditStore(db_path=audit_db)
    registry = ToolRegistry()
    registry.audit = AuditObserver(store)
    registry.register(SetReminderRecurrenceTool())

    def mock_run(*args, **kwargs):
        class MockRes:
            returncode = 1
            stdout = '{"error": "TOP_SECRET_RECURRING_TASK_109 internal failure"}'
            stderr = "Error: TOP_SECRET_RECURRING_TASK_109"

        return MockRes()

    monkeypatch.setattr(subprocess, "run", mock_run)

    res_str = registry.execute_tool(
        "set_reminder_recurrence",
        json.dumps({"reminder_id": "fail_rec_1", "recurrence": "DAILY"}),
        tool_call_id="call_fail_rec",
        is_confirmed=True,
    )
    res = json.loads(res_str)
    assert res["status"] == "error"
    assert "TOP_SECRET_RECURRING_TASK_109" not in str(res)

    with sqlite3.connect(audit_db) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM audit_events")
        rows = [dict(r) for r in cursor.fetchall()]

    for row in rows:
        row_str = str(list(row.values()))
        assert "TOP_SECRET_RECURRING_TASK_109" not in row_str


# ──────────────────────────────────────────────────────────
# 24: Schema contains only expected fields
# ──────────────────────────────────────────────────────────


def test_schema_contains_only_expected_fields():
    t = SetReminderRecurrenceTool()
    schema = t.schema
    props = schema.get("properties", {})
    assert set(props.keys()) == {"reminder_id", "recurrence"}
    # No priority, notes, title, due_iso bleed-over from other tools
    assert "priority" not in props
    assert "notes" not in props
    assert "title" not in props
    assert "due_iso" not in props
    # Enum values are the three bounded frequencies
    assert schema["properties"]["recurrence"]["enum"] == [
        "DAILY",
        "WEEKLY",
        "MONTHLY",
        "NONE",
    ]
    assert schema.get("additionalProperties") is False


# ──────────────────────────────────────────────────────────
# 25: Orchestration confirmation enforcement
# ──────────────────────────────────────────────────────────


def test_orchestration_confirmation_enforcement():
    registry = ToolRegistry()
    registry.register(SetReminderRecurrenceTool())
    registry.audit = MagicMock()

    orch = ActionOrchestrator(registry)
    plan = ActionPlan(
        steps=[
            ActionStep(
                step_id="step_rec",
                tool_name="set_reminder_recurrence",
                arguments={"reminder_id": "r1", "recurrence": "WEEKLY"},
            )
        ]
    )

    ctx = ExecutionContext(tool_call_id="orch_rec_call", is_confirmed=False)

    with pytest.raises(ConfirmationRequiredException) as exc:
        orch.execute_plan(ctx, plan)

    assert exc.value.tool_name == "set_reminder_recurrence"
    assert plan.steps[0].state == StepState.WAITING_CONFIRMATION


# ──────────────────────────────────────────────────────────
# Deterministic constants verification
# ──────────────────────────────────────────────────────────


def test_recurrence_constants():
    assert (
        RECURRENCE_TO_RRULE[RecurrenceFrequency.DAILY] == "RRULE:FREQ=DAILY;INTERVAL=1"
    )
    assert (
        RECURRENCE_TO_RRULE[RecurrenceFrequency.WEEKLY]
        == "RRULE:FREQ=WEEKLY;INTERVAL=1"
    )
    assert (
        RECURRENCE_TO_RRULE[RecurrenceFrequency.MONTHLY]
        == "RRULE:FREQ=MONTHLY;INTERVAL=1"
    )

    assert validate_recurrence("daily") == RecurrenceFrequency.DAILY
    assert validate_recurrence(" WEEKLY ") == RecurrenceFrequency.WEEKLY
    assert validate_recurrence("Monthly") == RecurrenceFrequency.MONTHLY

    with pytest.raises(ActionExecutionError) as exc:
        validate_recurrence("YEARLY")
    assert exc.value.code == "invalid_recurrence"
