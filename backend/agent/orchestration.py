import re
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from backend.audit.observer import AuditEventType
from backend.tools.permissions import PermissionLevel
from backend.tools.registry import (
    ConfirmationRequiredException,
    StoragePasscodeRequiredException,
    ToolRegistry,
)


# Type hint ExecutionContext and ActionTimeoutException safely
class ActionTimeoutException(Exception):
    pass


class StepState(Enum):
    PENDING = "pending"
    RUNNING = "running"
    WAITING_CONFIRMATION = "waiting_confirmation"
    SUCCESS = "success"
    FAILED = "failed"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"


@dataclass
class ActionStep:
    step_id: str
    tool_name: str
    arguments: dict[str, Any]
    dependencies: list[str] = field(default_factory=list)
    state: StepState = StepState.PENDING
    result: Any = None
    error: str | None = None


@dataclass
class ActionPlan:
    steps: list[ActionStep]
    plan_id: str = field(default_factory=lambda: str(uuid.uuid4()))


class OrchestrationException(Exception):
    pass


class ActionOrchestrator:
    MAX_STEPS = 10

    def __init__(self, tool_registry: ToolRegistry):
        self.tool_registry = tool_registry

    def validate_plan(self, plan: ActionPlan) -> list[ActionStep]:
        """
        Validates the plan constraints:
        - Max steps
        - Valid tool names
        - Valid dependencies
        - No cycles (returns topological sort if valid)
        """
        if len(plan.steps) > self.MAX_STEPS:
            raise OrchestrationException(
                f"ActionPlan exceeds maximum allowed steps ({self.MAX_STEPS})"
            )
        if not plan.steps:
            raise OrchestrationException("ActionPlan is empty")

        is_multi_step = len(plan.steps) > 1
        step_map = {step.step_id: step for step in plan.steps}
        for step in plan.steps:
            try:
                tool = self.tool_registry.get_tool(step.tool_name)
            except KeyError:
                raise OrchestrationException(
                    f"Unknown tool '{step.tool_name}' in step '{step.step_id}'"
                )
            if is_multi_step and tool.permission in (
                PermissionLevel.CONFIRM_REQUIRED,
                PermissionLevel.PRIVILEGED,
            ):
                raise OrchestrationException(
                    f"Multi-step action plans cannot include {tool.permission.value.upper()} "
                    f"tool '{step.tool_name}' (step '{step.step_id}'). Execute mutating or "
                    "privileged actions as a single-step execution until multi-step HITL resume is implemented."
                )
            for dep in step.dependencies:
                if dep not in step_map:
                    raise OrchestrationException(
                        f"Step '{step.step_id}' has missing dependency '{dep}'"
                    )

        # Topological Sort (Kahn's Algorithm) and Cycle Detection
        in_degree = {step.step_id: 0 for step in plan.steps}
        graph = {step.step_id: [] for step in plan.steps}

        for step in plan.steps:
            for dep in step.dependencies:
                graph[dep].append(step.step_id)
                in_degree[step.step_id] += 1

        queue = [step_id for step_id in in_degree if in_degree[step_id] == 0]
        sorted_steps = []

        while queue:
            current = queue.pop(0)
            sorted_steps.append(step_map[current])
            for neighbor in graph[current]:
                in_degree[neighbor] -= 1
                if in_degree[neighbor] == 0:
                    queue.append(neighbor)

        if len(sorted_steps) != len(plan.steps):
            raise OrchestrationException("ActionPlan contains dependency cycles")

        return sorted_steps

    def _resolve_arguments(
        self, arguments: dict[str, Any], step_map: dict[str, ActionStep]
    ) -> dict[str, Any]:
        """
        Recursively resolves string arguments in the format $step_id.key
        """

        def _resolve_value(val: Any) -> Any:
            if isinstance(val, str):
                match = re.fullmatch(r"\$(\w+)(?:\.([\w\.]+))?", val)
                if match:
                    step_id, path = match.groups()
                    if step_id not in step_map:
                        return val  # Return as string literal if unresolved

                    target_step = step_map[step_id]
                    if (
                        target_step.state != StepState.SUCCESS
                        or target_step.result is None
                    ):
                        raise OrchestrationException(
                            f"Cannot resolve variable from step '{step_id}' in state {target_step.state}"
                        )

                    if not path:
                        return target_step.result

                    # Simple JSON path resolution
                    current = target_step.result
                    for part in path.split("."):
                        if isinstance(current, dict) and part in current:
                            current = current[part]
                        elif (
                            isinstance(current, list)
                            and part.isdigit()
                            and int(part) < len(current)
                        ):
                            current = current[int(part)]
                        else:
                            raise OrchestrationException(
                                f"Path '{path}' not found in result of step '{step_id}'"
                            )
                    return current
                return val
            elif isinstance(val, dict):
                return {k: _resolve_value(v) for k, v in val.items()}
            elif isinstance(val, list):
                return [_resolve_value(v) for v in val]
            return val

        return _resolve_value(arguments)

    def execute_plan(self, context: Any, plan: ActionPlan) -> dict[str, Any]:
        sorted_steps = self.validate_plan(plan)
        step_map = {step.step_id: step for step in sorted_steps}

        plan_status = "success"

        for step in sorted_steps:
            if context.cancel_event and context.cancel_event.is_set():
                step.state = StepState.CANCELLED
                self.tool_registry.audit.log(
                    AuditEventType.CANCELLED,
                    tool_name=step.tool_name,
                    plan_id=plan.plan_id,
                    step_id=step.step_id,
                    correlation_id=context.tool_call_id,
                )
                plan_status = "partial_failure"
                continue

            # Check dependencies
            deps_ok = True
            for dep_id in step.dependencies:
                if step_map[dep_id].state != StepState.SUCCESS:
                    deps_ok = False
                    break

            if not deps_ok:
                step.state = StepState.SKIPPED
                self.tool_registry.audit.log(
                    AuditEventType.SKIPPED,
                    tool_name=step.tool_name,
                    plan_id=plan.plan_id,
                    step_id=step.step_id,
                    correlation_id=context.tool_call_id,
                )
                plan_status = "partial_failure"
                continue

            # Check if this step is already done
            if step.state in (
                StepState.SUCCESS,
                StepState.FAILED,
                StepState.CANCELLED,
                StepState.TIMED_OUT,
                StepState.SKIPPED,
            ):
                continue

            try:
                resolved_args = self._resolve_arguments(step.arguments, step_map)
            except Exception as e:
                step.state = StepState.FAILED
                step.error = f"Argument resolution failed: {e!s}"
                plan_status = "partial_failure"
                self.tool_registry.audit.log(
                    AuditEventType.FAILED,
                    tool_name=step.tool_name,
                    plan_id=plan.plan_id,
                    step_id=step.step_id,
                    correlation_id=context.tool_call_id,
                    error_classification="argument_resolution_error",
                )
                continue

            step.state = StepState.RUNNING
            try:
                import json

                result_str = self.tool_registry.execute_tool(
                    name=step.tool_name,
                    arguments_json=json.dumps(resolved_args),
                    tool_call_id=context.tool_call_id,
                    is_confirmed=context.is_confirmed,
                    session_id=context.session_id,
                    audit_metadata={"plan_id": plan.plan_id, "step_id": step.step_id},
                    storage_unlock_token=getattr(context, "storage_unlock_token", None),
                )
                result_data = json.loads(result_str)
                if result_data.get("status") == "success":
                    step.result = result_data.get("data")
                    step.state = StepState.SUCCESS
                else:
                    step.error = result_data.get("error") or result_data.get("message")
                    step.state = StepState.FAILED
                    plan_status = "partial_failure"
            except (ConfirmationRequiredException, StoragePasscodeRequiredException):
                # Bubble up confirmation / storage passcode requests
                step.state = StepState.WAITING_CONFIRMATION
                raise
            except Exception as e:
                step.state = StepState.FAILED
                step.error = str(e)
                plan_status = "partial_failure"

        # Construct result payload
        return {
            "status": plan_status,
            "steps": [
                {
                    "step_id": s.step_id,
                    "state": s.state.value,
                    "tool": s.tool_name,
                    "result": s.result,
                    "error": s.error,
                }
                for s in plan.steps
            ],
        }
