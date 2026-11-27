import pytest

from backend.agent.orchestration import (
    ActionOrchestrator,
    ActionPlan,
    ActionStep,
    OrchestrationException,
    StepState,
)
from backend.tools.base import BaseTool
from backend.tools.execution import ExecutionContext
from backend.tools.permissions import PermissionLevel
from backend.tools.registry import ConfirmationRequiredException, ToolRegistry


class DummySafeTool(BaseTool):
    @property
    def name(self):
        return "dummy_safe"

    @property
    def description(self):
        return "Safe dummy tool"

    @property
    def permission(self):
        return PermissionLevel.SAFE

    @property
    def schema(self):
        return {
            "type": "function",
            "function": {
                "name": "dummy_safe",
                "parameters": {
                    "type": "object",
                    "properties": {"val": {"type": "string"}},
                },
            },
        }

    def execute(self, context, **kwargs):
        return {"echo": kwargs.get("val", "")}


class DummyConfirmTool(BaseTool):
    @property
    def name(self):
        return "dummy_confirm"

    @property
    def description(self):
        return "Confirm dummy tool"

    @property
    def permission(self):
        return PermissionLevel.CONFIRM_REQUIRED

    @property
    def schema(self):
        return {
            "type": "function",
            "function": {
                "name": "dummy_confirm",
                "parameters": {
                    "type": "object",
                    "properties": {"val": {"type": "string"}},
                },
            },
        }

    def execute(self, context, **kwargs):
        return {"mutated": True}


class DummyFailTool(BaseTool):
    @property
    def name(self):
        return "dummy_fail"

    @property
    def description(self):
        return "Fails always"

    @property
    def permission(self):
        return PermissionLevel.SAFE

    @property
    def schema(self):
        return {
            "type": "function",
            "function": {
                "name": "dummy_fail",
                "parameters": {"type": "object", "properties": {}},
            },
        }

    def execute(self, context, **kwargs):
        from backend.tools.execution import ActionExecutionError

        raise ActionExecutionError("dummy_error", "Always fails")


@pytest.fixture
def registry():
    r = ToolRegistry()
    r.register(DummySafeTool())
    r.register(DummyConfirmTool())
    r.register(DummyFailTool())
    return r


@pytest.fixture
def orchestrator(registry):
    return ActionOrchestrator(registry)


@pytest.fixture
def context():
    return ExecutionContext(
        session_id="test_session", tool_call_id="test", is_confirmed=False
    )


def test_validate_plan_success(orchestrator):
    plan = ActionPlan(
        [
            ActionStep("1", "dummy_safe", {"val": "A"}),
            ActionStep("2", "dummy_safe", {"val": "B"}, dependencies=["1"]),
        ]
    )
    sorted_steps = orchestrator.validate_plan(plan)
    assert len(sorted_steps) == 2
    assert sorted_steps[0].step_id == "1"
    assert sorted_steps[1].step_id == "2"


def test_validate_plan_max_steps(orchestrator):
    steps = [ActionStep(str(i), "dummy_safe", {}) for i in range(11)]
    plan = ActionPlan(steps)
    with pytest.raises(OrchestrationException, match="exceeds maximum"):
        orchestrator.validate_plan(plan)


def test_validate_plan_unknown_tool(orchestrator):
    plan = ActionPlan([ActionStep("1", "unknown_tool", {})])
    with pytest.raises(OrchestrationException, match="Unknown tool"):
        orchestrator.validate_plan(plan)


def test_validate_plan_cycle(orchestrator):
    plan = ActionPlan(
        [
            ActionStep("1", "dummy_safe", {}, dependencies=["2"]),
            ActionStep("2", "dummy_safe", {}, dependencies=["1"]),
        ]
    )
    with pytest.raises(OrchestrationException, match="dependency cycles"):
        orchestrator.validate_plan(plan)


def test_execute_plan_success(orchestrator, context):
    plan = ActionPlan(
        [
            ActionStep("1", "dummy_safe", {"val": "Hello"}),
            ActionStep("2", "dummy_safe", {"val": "World"}, dependencies=["1"]),
        ]
    )
    result = orchestrator.execute_plan(context, plan)
    assert result["status"] == "success"
    assert len(result["steps"]) == 2
    assert result["steps"][0]["state"] == "success"
    assert result["steps"][0]["result"]["echo"] == "Hello"
    assert result["steps"][1]["state"] == "success"


def test_execute_plan_variable_substitution(orchestrator, context):
    plan = ActionPlan(
        [
            ActionStep("1", "dummy_safe", {"val": "Dynamic"}),
            ActionStep("2", "dummy_safe", {"val": "$1.echo"}, dependencies=["1"]),
        ]
    )
    result = orchestrator.execute_plan(context, plan)
    assert result["status"] == "success"
    assert result["steps"][1]["result"]["echo"] == "Dynamic"


def test_execute_plan_partial_failure(orchestrator, context):
    plan = ActionPlan(
        [
            ActionStep("1", "dummy_fail", {}),
            ActionStep("2", "dummy_safe", {}, dependencies=["1"]),  # Should be skipped
            ActionStep(
                "3", "dummy_safe", {}
            ),  # Should execute because it doesn't depend on 1
        ]
    )
    result = orchestrator.execute_plan(context, plan)
    assert result["status"] == "partial_failure"
    assert result["steps"][0]["state"] == "failed"
    assert result["steps"][1]["state"] == "skipped"
    assert result["steps"][2]["state"] == "success"


def test_execute_plan_confirmation_required(orchestrator, context):
    plan = ActionPlan([ActionStep("1", "dummy_confirm", {})])

    # We expect the Orchestrator to let the ConfirmationRequiredException bubble up
    with pytest.raises(ConfirmationRequiredException):
        orchestrator.execute_plan(context, plan)

    # The step should be left in WAITING_CONFIRMATION
    assert plan.steps[0].state == StepState.WAITING_CONFIRMATION


def test_execute_plan_cancellation(orchestrator, context):
    plan = ActionPlan(
        [ActionStep("1", "dummy_safe", {}), ActionStep("2", "dummy_safe", {})]
    )

    # Simulate a cancellation BEFORE execution
    context.cancel_event.set()
    result = orchestrator.execute_plan(context, plan)

    assert result["status"] == "partial_failure"
    assert result["steps"][0]["state"] == "cancelled"
    assert result["steps"][1]["state"] == "cancelled"


def test_action_plan_has_default_plan_id_and_argument_error_audits_cleanly(
    orchestrator, context
):
    plan = ActionPlan(
        [
            ActionStep("1", "dummy_safe", {"val": "Hello"}),
            ActionStep(
                "2", "dummy_safe", {"val": "$1.missing_key"}, dependencies=["1"]
            ),
        ]
    )
    assert isinstance(plan.plan_id, str) and len(plan.plan_id) > 0
    result = orchestrator.execute_plan(context, plan)
    assert result["status"] == "partial_failure"
    assert result["steps"][1]["state"] == "failed"
    assert "Argument resolution failed" in result["steps"][1]["error"]


def test_multi_step_plan_rejects_confirm_required_and_privileged_steps(registry):
    class DummyPrivilegedTool(BaseTool):
        name = "dummy_priv"
        description = "Privileged dummy tool"
        permission = PermissionLevel.PRIVILEGED
        schema = {"type": "object", "properties": {}}

        def execute(self, context, **kwargs):
            return {"ok": True}

    registry.register(DummyPrivilegedTool())
    orch = ActionOrchestrator(registry)

    confirm_plan = ActionPlan(
        [
            ActionStep("1", "dummy_safe", {}),
            ActionStep("2", "dummy_confirm", {}, dependencies=["1"]),
        ]
    )
    with pytest.raises(OrchestrationException, match="single-step"):
        orch.validate_plan(confirm_plan)

    priv_plan = ActionPlan(
        [
            ActionStep("1", "dummy_safe", {}),
            ActionStep("2", "dummy_priv", {}, dependencies=["1"]),
        ]
    )
    with pytest.raises(OrchestrationException, match="single-step"):
        orch.validate_plan(priv_plan)
