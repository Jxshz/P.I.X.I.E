from typing import TYPE_CHECKING, Any

from backend.tools.base import BaseTool
from backend.tools.permissions import PermissionLevel

if TYPE_CHECKING:
    from backend.agent.orchestration import ActionOrchestrator


class ExecutePlanTool(BaseTool):
    """
    Executes a multi-step sequential ActionPlan containing up to 10 typed steps.
    """

    def __init__(self, orchestrator: "ActionOrchestrator"):
        self.orchestrator = orchestrator

    @property
    def name(self) -> str:
        return "execute_action_plan"

    @property
    def description(self) -> str:
        return "Executes a multi-step sequential ActionPlan containing up to 10 typed steps."

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.SAFE

    @property
    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "steps": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "step_id": {
                                "type": "string",
                                "description": "Unique identifier for the step (e.g. 'step1')",
                            },
                            "tool_name": {
                                "type": "string",
                                "description": "Name of the tool to execute",
                            },
                            "arguments": {
                                "type": "object",
                                "description": "Arguments to pass to the tool. Can use $step_id.key for variable substitution.",
                            },
                            "dependencies": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "List of step_ids that must complete successfully before this step.",
                            },
                        },
                        "required": ["step_id", "tool_name", "arguments"],
                    },
                }
            },
            "required": ["steps"],
        }

    def execute(self, context: Any, **kwargs) -> dict[str, Any]:
        from backend.agent.orchestration import ActionPlan, ActionStep

        steps_raw = kwargs.get("steps", [])
        steps = []
        for s in steps_raw:
            steps.append(
                ActionStep(
                    step_id=s["step_id"],
                    tool_name=s["tool_name"],
                    arguments=s["arguments"],
                    dependencies=s.get("dependencies", []),
                )
            )
        plan = ActionPlan(steps=steps)

        result = self.orchestrator.execute_plan(context, plan)
        return {
            "status": "success" if result.get("status") == "success" else "error",
            "data" if result.get("status") == "success" else "error": result,
        }
