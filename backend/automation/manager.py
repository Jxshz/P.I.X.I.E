import json
import zoneinfo

from backend.agent.orchestration import ActionOrchestrator, ActionPlan, ActionStep
from backend.automation.models import AutomationDefinition, TriggerType
from backend.storage.automation_store import AutomationStore
from backend.tools.permissions import PermissionLevel
from backend.tools.registry import ToolRegistry

SAFE_AUTOMATION_TEMPLATE_ALLOWLIST: frozenset[str] = frozenset(
    {
        "daily_briefing",
        "list_events",
        "list_reminders",
        "read_emails",
        "search_emails",
        "summarize_schedule",
        "combined_schedule_summary",
        "summarize_reminders",
        "recommend_task_priorities",
        "system_diagnostics",
    }
)


class AutomationValidationError(Exception):
    pass


class AutomationManager:
    """
    Validates and manages Automation Definitions, enforcing strict orchestration bounds.
    """

    def __init__(self, store: AutomationStore, tool_registry: ToolRegistry):
        self.store = store
        self.orchestrator = ActionOrchestrator(tool_registry=tool_registry)

    def _validate_trigger(self, definition: AutomationDefinition):
        # Trigger validation
        trigger = definition.trigger_definition
        if trigger.type == TriggerType.TIME:
            config = trigger.configuration
            if "type" not in config:
                raise AutomationValidationError("TIME trigger requires a 'type' field.")

            t_type = config["type"]
            if t_type == "exact":
                if "timestamp" not in config:
                    raise AutomationValidationError(
                        "TIME trigger type 'exact' requires a 'timestamp'."
                    )
                ts = config["timestamp"]
                if not ts.endswith("Z"):
                    raise AutomationValidationError(
                        f"Exact timestamp '{ts}' must be UTC and end with 'Z'."
                    )
            elif t_type in ("daily", "weekly"):
                if "time" not in config:
                    raise AutomationValidationError(
                        f"TIME trigger type '{t_type}' requires a 'time' (HH:MM)."
                    )
                if "timezone" not in config:
                    raise AutomationValidationError(
                        f"TIME trigger type '{t_type}' requires a 'timezone'."
                    )

                try:
                    zoneinfo.ZoneInfo(config["timezone"])
                except Exception:
                    raise AutomationValidationError(
                        f"Invalid timezone: '{config['timezone']}'."
                    )

                if t_type == "weekly":
                    if (
                        "days" not in config
                        or not isinstance(config["days"], list)
                        or not config["days"]
                    ):
                        raise AutomationValidationError(
                            "TIME trigger type 'weekly' requires a 'days' list."
                        )
                    valid_days = {
                        "Monday",
                        "Tuesday",
                        "Wednesday",
                        "Thursday",
                        "Friday",
                        "Saturday",
                        "Sunday",
                    }
                    for day in config["days"]:
                        if day not in valid_days:
                            raise AutomationValidationError(
                                f"Invalid day '{day}' in weekly schedule."
                            )
            else:
                raise AutomationValidationError(
                    f"Unsupported TIME trigger type: '{t_type}'."
                )
        elif trigger.type == TriggerType.STATE:
            config = trigger.configuration
            source = str(config.get("source") or "").strip()
            if not source:
                raise AutomationValidationError(
                    "STATE trigger requires a 'source' configuration."
                )
            if source == "device_relay":
                event_name = str(config.get("event") or "device_online").strip()
                if event_name not in ("device_online", "device_offline"):
                    raise AutomationValidationError(
                        f"Unsupported device_relay event '{event_name}'. Allowed: device_online, device_offline."
                    )
            if "cooldown_seconds" in config:
                try:
                    cooldown = float(config["cooldown_seconds"])
                    if cooldown < 0:
                        raise ValueError("negative")
                except (TypeError, ValueError) as exc:
                    raise AutomationValidationError(
                        "STATE trigger cooldown_seconds must be a non-negative number."
                    ) from exc
        else:
            raise AutomationValidationError(f"Unknown trigger type: {trigger.type}")

    def _validate_workflow(self, definition: AutomationDefinition):
        workflow = definition.workflow_definition
        if not isinstance(workflow, dict) or "steps" not in workflow:
            raise AutomationValidationError(
                "Workflow definition must be a dictionary with a 'steps' list."
            )

        try:
            steps = []
            for s in workflow["steps"]:
                steps.append(
                    ActionStep(
                        step_id=s["step_id"],
                        tool_name=s["tool_name"],
                        arguments=s.get("arguments", {}),
                        dependencies=s.get("dependencies", []),
                    )
                )
            plan = ActionPlan(steps=steps)

            # This implicitly validates max steps, valid tools, and DAG constraints.
            self.orchestrator.validate_plan(plan)
        except Exception as e:
            raise AutomationValidationError(f"Workflow validation failed: {e!s}")

        is_preapproved = bool(
            isinstance(definition.authorization_metadata, dict)
            and definition.authorization_metadata.get("pre_approved") is True
        )
        for step in plan.steps:
            tool = self.orchestrator.tool_registry.get_tool(step.tool_name)
            if tool.permission == PermissionLevel.PROHIBITED:
                raise AutomationValidationError(
                    f"Automation step '{step.step_id}' uses prohibited tool '{step.tool_name}'."
                )
            if tool.permission != PermissionLevel.SAFE and not (
                is_preapproved and step.tool_name in SAFE_AUTOMATION_TEMPLATE_ALLOWLIST
            ):
                raise AutomationValidationError(
                    f"Automation step '{step.step_id}' uses non-SAFE tool '{step.tool_name}' "
                    f"({tool.permission.value}) without pre-approved safe template authorization."
                )

    def _validate_definition(self, definition: AutomationDefinition):
        # Validate data bounding
        if not definition.name:
            raise AutomationValidationError("Automation must have a name.")

        # Prevent oversized definitions
        if len(json.dumps(definition.workflow_definition)) > 50000:
            raise AutomationValidationError("Workflow definition is too large.")

        self._validate_trigger(definition)
        self._validate_workflow(definition)

    def create_automation(
        self, definition: AutomationDefinition
    ) -> AutomationDefinition:
        self._validate_definition(definition)
        return self.store.create_automation(definition)

    def update_automation(
        self, definition: AutomationDefinition
    ) -> AutomationDefinition | None:
        self._validate_definition(definition)
        return self.store.update_automation(definition)

    def get_automation(self, automation_id: str) -> AutomationDefinition | None:
        return self.store.get_automation(automation_id)

    def list_automations(self) -> list[AutomationDefinition]:
        return self.store.list_automations()

    def delete_automation(self, automation_id: str) -> bool:
        return self.store.delete_automation(automation_id)

    def enable_automation(self, automation_id: str) -> bool:
        return self.store.set_automation_state(automation_id, True)

    def disable_automation(self, automation_id: str) -> bool:
        return self.store.set_automation_state(automation_id, False)
