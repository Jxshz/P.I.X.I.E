import json
from unittest.mock import MagicMock, patch

import pytest

from backend.agent.core import AgentCore, PendingConfirmation
from backend.agent.orchestration import (
    ActionOrchestrator,
    ActionPlan,
    ActionStep,
    StepState,
)
from backend.tools.base import BaseTool
from backend.tools.calendar_planning import ProposeCalendarActionPlanTool
from backend.tools.execution import ExecutionContext
from backend.tools.permissions import PermissionLevel
from backend.tools.registry import ConfirmationRequiredException, ToolRegistry


class DummyCreateEventTool(BaseTool):
    name = "test_create_event"
    description = "Create an event"
    schema = {"type": "object", "properties": {"title": {"type": "string"}}}
    permission = PermissionLevel.CONFIRM_REQUIRED

    def execute(self, context, **kwargs):
        return json.dumps(
            {"status": "success", "data": f"created {kwargs.get('title')}"}
        )


class DummyCreateReminderTool(BaseTool):
    name = "create_reminder"
    description = "Create a reminder"
    schema = {"type": "object", "properties": {"title": {"type": "string"}}}
    permission = PermissionLevel.CONFIRM_REQUIRED

    def execute(self, context, **kwargs):
        return json.dumps(
            {"status": "success", "data": f"created reminder {kwargs.get('title')}"}
        )


class DummyListEventsTool(BaseTool):
    name = "list_events"
    description = "List events"
    schema = {"type": "object", "properties": {}}
    permission = PermissionLevel.SAFE

    def execute(self, context, **kwargs):
        return json.dumps({"status": "success", "data": []})


def test_planner_is_proposal_only(monkeypatch):
    """
    3. PROVE PLANNER IS PROPOSAL-ONLY
    10. MEMORY ISOLATION
    11. planner does not write Audit
    """
    planner = ProposeCalendarActionPlanTool()

    def _mock_call_groq_json(prompt, content):
        return {
            "status": "valid",
            "steps": [
                {
                    "step_id": "1",
                    "tool_name": "create_event",
                    "arguments": {"title": "Test"},
                }
            ],
        }

    monkeypatch.setattr(
        "backend.tools.calendar_planning._call_groq_json", _mock_call_groq_json
    )

    result = planner.execute(
        ExecutionContext(tool_call_id="test", is_confirmed=False),
        intent="Create event",
        events_json="[]",
        reminders_json="[]",
    )

    assert result["status"] == "valid"

    # Prove that the tool does not hold or request access to any stateful storage or execution boundaries
    assert not hasattr(planner, "memory_store")
    assert not hasattr(planner, "audit_store")
    assert not hasattr(planner, "registry")
    assert not hasattr(planner, "orchestrator")


def test_plan_not_authorization():
    """
    4. PROVE PLAN != AUTHORIZATION
    """
    registry = ToolRegistry()
    registry.register(DummyCreateEventTool())

    from backend.audit.observer import AuditObserver

    registry.audit = AuditObserver(MagicMock())

    orch = ActionOrchestrator(registry)

    plan = ActionPlan(
        steps=[
            ActionStep(
                step_id="1",
                tool_name="test_create_event",
                arguments={"title": "Audit Event"},
            )
        ]
    )
    ctx = ExecutionContext(tool_call_id="call_1", is_confirmed=False)

    with pytest.raises(ConfirmationRequiredException):
        orch.execute_plan(ctx, plan)


@pytest.mark.asyncio
async def test_exact_argument_immutability():
    """
    5. EXACT ARGUMENT IMMUTABILITY
    """
    agent = AgentCore(enable_memory=False)

    # Register dummy tool directly into agent's registry
    # Tool "create_event" is already registered in AgentCore by default.
    # We don't need to manually register DummyCreateEventTool.

    original_args = '{"title": "Original"}'
    conf_id = "test_conf_123"

    # Simulate a confirmation request
    agent.pending_confirmations[conf_id] = PendingConfirmation(
        confirmation_id=conf_id,
        tool_call_id="call_123",
        tool_name="create_event",
        arguments_json=original_args,
        created_at=0,
        expires_at=float("inf"),
    )

    # Simulate an attacker trying to tamper by modifying the agent's payload,
    # but the API (handle_confirmation) only takes (conf_id, approved).
    # We prove that the execute_tool receives the EXACT arguments from the pending confirmation.

    with patch.object(agent.tool_registry, "execute_tool") as mock_execute:
        await agent.handle_confirmation(conf_id, approved=True)

        mock_execute.assert_called_once()
        assert mock_execute.call_args[1]["arguments_json"] == original_args

    # If tampered arguments are passed to a new tool call, it requires a NEW confirmation.
    # The existing confirmation cannot be repurposed.
    tampered_args = '{"title": "Tampered"}'
    with pytest.raises(ConfirmationRequiredException):
        agent.tool_registry.execute_tool(
            "create_event", tampered_args, is_confirmed=False
        )


def test_multi_action_confirmation():
    """
    6. MULTI-ACTION CONFIRMATION BOUNDARY
    Verifies multi-step plans explicitly reject CONFIRM_REQUIRED steps until multi-step
    HITL resume is implemented, while single-step confirmation stays enforced.
    """
    from backend.agent.orchestration import OrchestrationException

    registry = ToolRegistry()
    registry.register(DummyCreateEventTool())
    registry.register(DummyCreateReminderTool())
    registry.audit = MagicMock()

    orch = ActionOrchestrator(registry)
    multi_plan = ActionPlan(
        steps=[
            ActionStep(
                step_id="1", tool_name="test_create_event", arguments={"title": "Event"}
            ),
            ActionStep(
                step_id="2",
                tool_name="create_reminder",
                arguments={"title": "Reminder"},
                dependencies=["1"],
            ),
        ]
    )

    ctx = ExecutionContext(tool_call_id="call_multi", is_confirmed=False)

    with pytest.raises(OrchestrationException, match="single-step"):
        orch.execute_plan(ctx, multi_plan)

    single_plan = ActionPlan(
        steps=[
            ActionStep(
                step_id="1", tool_name="test_create_event", arguments={"title": "Event"}
            ),
        ]
    )
    with pytest.raises(ConfirmationRequiredException) as exc1:
        orch.execute_plan(ctx, single_plan)
    assert exc1.value.tool_name == "test_create_event"
    assert single_plan.steps[0].state == StepState.WAITING_CONFIRMATION


def test_rejection_partial_execution():
    """
    7. REJECTION / PARTIAL EXECUTION
    """

    class DummyFailingSafeTool(BaseTool):
        name = "failing_safe_step"
        description = "Failing safe tool"
        schema = {"type": "object", "properties": {}}
        permission = PermissionLevel.SAFE

        def execute(self, context, **kwargs):
            from backend.tools.execution import ActionExecutionError

            raise ActionExecutionError("step_failed", "Simulated failure")

    registry = ToolRegistry()
    registry.register(DummyFailingSafeTool())
    registry.register(DummyListEventsTool())
    registry.audit = MagicMock()

    orch = ActionOrchestrator(registry)
    plan = ActionPlan(
        steps=[
            ActionStep(step_id="1", tool_name="failing_safe_step", arguments={}),
            ActionStep(
                step_id="2",
                tool_name="list_events",
                arguments={},
                dependencies=["1"],
            ),
        ]
    )

    ctx = ExecutionContext(tool_call_id="call_partial", is_confirmed=False)
    res = orch.execute_plan(ctx, plan)

    assert res["status"] == "partial_failure"
    assert res["steps"][0]["state"] == "failed"
    assert (
        res["steps"][1]["state"] == "skipped"
    )  # Dependency failed, so step 2 is skipped and DOES NOT execute


def test_ambiguity(monkeypatch):
    """
    8. AMBIGUITY
    """
    planner = ProposeCalendarActionPlanTool()

    def _mock_call_groq_json(prompt, content):
        return {
            "status": "ambiguous",
            "ambiguity_warning": "Not sure which meeting",
            "steps": [
                {
                    "step_id": "1",
                    "tool_name": "test_create_event",
                    "arguments": {"title": "Guessing"},
                }
            ],
        }

    monkeypatch.setattr(
        "backend.tools.calendar_planning._call_groq_json", _mock_call_groq_json
    )

    result = planner.execute(
        ExecutionContext(tool_call_id="test", is_confirmed=False),
        intent="Create event",
        events_json="[]",
        reminders_json="[]",
    )

    assert result["status"] == "ambiguous"
    assert len(result["steps"]) == 0  # Steps wiped out


def test_audit_integration_and_safe_reads():
    """
    9. AUDIT INTEGRATION
    11. SAFE READS
    """
    registry = ToolRegistry()
    registry.register(DummyCreateEventTool())
    registry.register(DummyListEventsTool())
    registry.audit = MagicMock()

    # Safe tool does not require confirmation
    res_safe = registry.execute_tool("list_events", "{}", is_confirmed=False)
    assert json.loads(res_safe)["status"] == "success"
    registry.audit.log.assert_called()  # Safe read logs to audit

    # Mutation requires confirmation
    with pytest.raises(ConfirmationRequiredException):
        registry.execute_tool(
            "test_create_event", '{"title": "Private Title"}', is_confirmed=False
        )

    # Verify exact calls to audit logger to ensure private args are not logged in CONFIRMATION_REQUIRED
    calls = registry.audit.log.call_args_list
    for call in calls:
        kwargs = call[1]
        assert "Private Title" not in str(kwargs)
