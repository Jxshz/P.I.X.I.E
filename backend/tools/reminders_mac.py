import json
import platform
import subprocess
from enum import Enum
from typing import Any

from backend.devices.relay import (
    DEFAULT_RELAY_TIMEOUT_SECONDS,
    DeviceRelayError,
    device_relay,
)
from backend.tools.base import BaseTool
from backend.tools.execution import ActionExecutionError, ExecutionContext
from backend.tools.permissions import PermissionLevel


class RecurrenceFrequency(str, Enum):
    DAILY = "DAILY"
    WEEKLY = "WEEKLY"
    MONTHLY = "MONTHLY"


RECURRENCE_TO_RRULE: dict[RecurrenceFrequency, str] = {
    RecurrenceFrequency.DAILY: "RRULE:FREQ=DAILY;INTERVAL=1",
    RecurrenceFrequency.WEEKLY: "RRULE:FREQ=WEEKLY;INTERVAL=1",
    RecurrenceFrequency.MONTHLY: "RRULE:FREQ=MONTHLY;INTERVAL=1",
}


def validate_recurrence(recurrence_val: Any) -> RecurrenceFrequency:
    """Validates and normalizes a recurrence value into a RecurrenceFrequency enum."""
    if not recurrence_val or not isinstance(recurrence_val, str):
        raise ActionExecutionError(
            "invalid_recurrence",
            "recurrence is required and must be one of: DAILY, WEEKLY, MONTHLY.",
        )
    normalized = recurrence_val.strip().upper()
    try:
        return RecurrenceFrequency(normalized)
    except ValueError:
        raise ActionExecutionError(
            "invalid_recurrence",
            f"Invalid recurrence '{recurrence_val}'. Allowed values: DAILY, WEEKLY, MONTHLY.",
        )


class TaskPriority(str, Enum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    URGENT = "URGENT"

    def __lt__(self, other: Any) -> bool:
        if isinstance(other, TaskPriority):
            return PRIORITY_ORDER[self] < PRIORITY_ORDER[other]
        if isinstance(other, str):
            try:
                return (
                    PRIORITY_ORDER[self] < PRIORITY_ORDER[TaskPriority(other.upper())]
                )
            except ValueError:
                return NotImplemented
        return NotImplemented

    def __le__(self, other: Any) -> bool:
        if isinstance(other, (TaskPriority, str)):
            return self == other or self < other
        return NotImplemented

    def __gt__(self, other: Any) -> bool:
        if isinstance(other, (TaskPriority, str)):
            return not (self <= other)
        return NotImplemented

    def __ge__(self, other: Any) -> bool:
        if isinstance(other, (TaskPriority, str)):
            return not (self < other)
        return NotImplemented


PRIORITY_ORDER: dict[TaskPriority, int] = {
    TaskPriority.LOW: 1,
    TaskPriority.MEDIUM: 2,
    TaskPriority.HIGH: 3,
    TaskPriority.URGENT: 4,
}

PRIORITY_TO_MACOS: dict[TaskPriority, int] = {
    TaskPriority.LOW: 9,
    TaskPriority.MEDIUM: 5,
    TaskPriority.HIGH: 1,
    TaskPriority.URGENT: 1,
}

MACOS_TO_PRIORITY: dict[int, TaskPriority] = {
    1: TaskPriority.HIGH,
    2: TaskPriority.HIGH,
    3: TaskPriority.HIGH,
    4: TaskPriority.HIGH,
    5: TaskPriority.MEDIUM,
    6: TaskPriority.MEDIUM,
    7: TaskPriority.MEDIUM,
    8: TaskPriority.MEDIUM,
    9: TaskPriority.LOW,
}


def validate_priority(priority_val: Any) -> TaskPriority:
    """Validates and normalizes priority value into a TaskPriority enum."""
    if not priority_val or not isinstance(priority_val, str):
        raise ActionExecutionError(
            "invalid_priority",
            "priority is required and must be one of: LOW, MEDIUM, HIGH, URGENT.",
        )
    normalized = priority_val.strip().upper()
    try:
        return TaskPriority(normalized)
    except ValueError:
        raise ActionExecutionError(
            "invalid_priority",
            f"Invalid priority '{priority_val}'. Allowed values: LOW, MEDIUM, HIGH, URGENT.",
        )


def _run_jxa(script: str) -> Any:
    """Safely runs a strictly parameterized JXA script and returns the parsed JSON result."""
    try:
        wrapped_script = f"""
        function run() {{
            try {{
                {script}
            }} catch(err) {{
                return JSON.stringify({{error: err.message || err.toString()}});
            }}
        }}
        """
        res = subprocess.run(
            ["osascript", "-l", "JavaScript", "-e", wrapped_script],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if res.returncode != 0:
            raise ActionExecutionError(
                "reminders_integration_error",
                "macOS integration failed (underlying details scrubbed for privacy).",
            )

        output = res.stdout.strip()
        if not output:
            return {}

        parsed = json.loads(output)
        if isinstance(parsed, dict) and "error" in parsed:
            error_msg = str(parsed["error"])
            # Pass through structured sentinel codes as typed ActionExecutionErrors
            _STRUCTURED_CODES = {"recurrence_requires_due_date"}
            if error_msg in _STRUCTURED_CODES:
                raise ActionExecutionError(
                    error_msg,
                    "Reminders operation failed (details scrubbed).",
                )
            if "not found" in error_msg.lower():
                raise ActionExecutionError("reminders_error", "Reminder not found.")
            else:
                raise ActionExecutionError(
                    "reminders_error", "Reminders operation failed (details scrubbed)."
                )
        return parsed
    except FileNotFoundError:
        raise ActionExecutionError(
            "reminders_integration_error",
            "macOS Reminders integration is unavailable on this host.",
        )
    except subprocess.TimeoutExpired:
        raise ActionExecutionError("timeout", "macOS integration timed out.")
    except json.JSONDecodeError:
        raise ActionExecutionError(
            "reminders_parse_error",
            "Failed to parse macOS Reminders output (content scrubbed).",
        )


class ListRemindersTool(BaseTool):
    @property
    def name(self) -> str:
        return "list_reminders"

    @property
    def description(self) -> str:
        return "Lists incomplete reminders from macOS Reminders."

    @property
    def schema(self) -> dict[str, Any]:
        return {"type": "object", "properties": {}}

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.SAFE

    def execute(self, context: ExecutionContext, **kwargs) -> Any:
        if (
            platform.system().lower() != "darwin"
            and device_relay.get_connection("mac") is not None
        ):
            try:
                relayed = device_relay.send_request_sync(
                    "mac",
                    "list_reminders",
                    {},
                    timeout_seconds=DEFAULT_RELAY_TIMEOUT_SECONDS,
                )
                return relayed if isinstance(relayed, list) else []
            except DeviceRelayError as exc:
                if exc.code not in (
                    "device_offline",
                    "unsupported_action",
                    "unsupported_platform",
                ):
                    raise ActionExecutionError(exc.code, exc.message) from exc

        script = """
        var app = Application('Reminders');
        var allReminders = [];
        var lists = app.lists();
        for (var i = 0; i < lists.length; i++) {
            var list = lists[i];
            var rems = list.reminders();
            for (var j = 0; j < rems.length; j++) {
                var r = rems[j];
                if (!r.completed()) {
                    var due = r.dueDate();
                    var p = r.priority();
                    var prioStr = null;
                    if (p >= 1 && p <= 4) prioStr = "HIGH";
                    else if (p >= 5 && p <= 8) prioStr = "MEDIUM";
                    else if (p === 9) prioStr = "LOW";
                    allReminders.push({
                        id: r.id(),
                        title: r.name(),
                        due_date: due ? due.toISOString() : null,
                        priority: prioStr,
                        notes: r.body() || "",
                        list: list.name()
                    });
                }
            }
        }
        return JSON.stringify(allReminders);
        """
        return _run_jxa(script)


class CreateReminderTool(BaseTool):
    @property
    def name(self) -> str:
        return "create_reminder"

    @property
    def description(self) -> str:
        return "Creates a new reminder in macOS Reminders. due_iso must be an ISO8601 string."

    @property
    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "list_name": {
                    "type": "string",
                    "description": "Optional specific list to add to.",
                },
                "due_iso": {
                    "type": "string",
                    "description": "Optional ISO8601 due date.",
                },
                "priority": {
                    "type": "string",
                    "description": "Optional priority level: LOW, MEDIUM, HIGH, URGENT.",
                    "enum": ["LOW", "MEDIUM", "HIGH", "URGENT"],
                },
                "notes": {"type": "string"},
                "recurrence": {
                    "type": "string",
                    "description": "Optional recurrence frequency. Requires due_iso.",
                    "enum": ["DAILY", "WEEKLY", "MONTHLY"],
                },
            },
            "required": ["title"],
        }

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.CONFIRM_REQUIRED

    def execute(self, context: ExecutionContext, **kwargs) -> Any:
        context.check_cancelled()
        title = kwargs.get("title")
        if not title:
            raise ActionExecutionError("missing_argument", "title is required.")

        list_name = kwargs.get("list_name")
        due_iso = kwargs.get("due_iso")
        priority = kwargs.get("priority")
        notes = kwargs.get("notes", "")
        recurrence = kwargs.get("recurrence")

        if recurrence and not due_iso:
            raise ActionExecutionError(
                "recurrence_requires_due_date",
                "recurrence requires a due_iso date to be set.",
            )

        props = [f"name: {json.dumps(title)}"]
        if due_iso:
            props.append(f"dueDate: new Date({json.dumps(due_iso)})")
        if priority:
            prio_enum = validate_priority(priority)
            props.append(f"priority: {PRIORITY_TO_MACOS[prio_enum]}")
        if notes:
            props.append(f"body: {json.dumps(notes)}")

        props_str = "{" + ", ".join(props) + "}"

        list_selection = "app.defaultList()"
        if list_name:
            list_selection = f"app.lists.byName({json.dumps(list_name)})"

        recurrence_js = ""
        if recurrence:
            rec_enum = validate_recurrence(recurrence)
            rrule_str = json.dumps(RECURRENCE_TO_RRULE[rec_enum])
            recurrence_js = f"rem.recurrence = {rrule_str};"

        script = f"""
        var app = Application('Reminders');
        var targetList;
        try {{
            targetList = {list_selection};
            targetList.name(); // test if exists
        }} catch(e) {{
            targetList = app.defaultList();
        }}

        var rem = app.Reminder({props_str});
        targetList.reminders.push(rem);
        {recurrence_js}
        return JSON.stringify({{
            id: rem.id(),
            title: rem.name(),
            list: targetList.name()
        }});
        """
        return _run_jxa(script)


class CompleteReminderTool(BaseTool):
    @property
    def name(self) -> str:
        return "complete_reminder"

    @property
    def description(self) -> str:
        return "Marks a macOS Reminder as completed by its ID."

    @property
    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {"reminder_id": {"type": "string"}},
            "required": ["reminder_id"],
        }

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.CONFIRM_REQUIRED

    def execute(self, context: ExecutionContext, **kwargs) -> Any:
        context.check_cancelled()
        reminder_id = kwargs.get("reminder_id")
        if not reminder_id:
            raise ActionExecutionError("missing_argument", "reminder_id is required.")

        rem_id_js = json.dumps(reminder_id)

        script = f"""
        var app = Application('Reminders');
        var lists = app.lists();
        var found = false;
        for (var i = 0; i < lists.length; i++) {{
            var rems = lists[i].reminders.whose({{id: {rem_id_js}}})();
            if (rems.length > 0) {{
                var r = rems[0];
                r.completed = true;
                found = true;
                break;
            }}
        }}
        if (!found) throw new Error("Reminder not found with ID " + {rem_id_js});
        return JSON.stringify({{completed: true, id: {rem_id_js}}});
        """
        return _run_jxa(script)


class UpdateReminderTool(BaseTool):
    @property
    def name(self) -> str:
        return "update_reminder"

    @property
    def description(self) -> str:
        return "Updates an existing macOS Reminder by its ID."

    @property
    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "reminder_id": {"type": "string"},
                "title": {"type": "string"},
                "due_iso": {"type": "string"},
                "priority": {
                    "type": "string",
                    "description": "Optional priority level: LOW, MEDIUM, HIGH, URGENT.",
                    "enum": ["LOW", "MEDIUM", "HIGH", "URGENT"],
                },
                "notes": {"type": "string"},
                "recurrence": {
                    "type": "string",
                    "description": "Optional recurrence frequency: DAILY, WEEKLY, MONTHLY, or NONE to clear. Requires due_iso to already be set or provided (unless clearing).",
                    "enum": ["DAILY", "WEEKLY", "MONTHLY", "NONE"],
                },
            },
            "required": ["reminder_id"],
        }

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.CONFIRM_REQUIRED

    def execute(self, context: ExecutionContext, **kwargs) -> Any:
        context.check_cancelled()
        reminder_id = kwargs.get("reminder_id")
        if not reminder_id:
            raise ActionExecutionError("missing_argument", "reminder_id is required.")

        recurrence = kwargs.get("recurrence")
        if recurrence and recurrence != "NONE" and "due_iso" not in kwargs:
            raise ActionExecutionError(
                "recurrence_requires_due_date",
                "recurrence requires due_iso to be provided.",
            )

        rem_id_js = json.dumps(reminder_id)

        updates = []
        if "title" in kwargs:
            updates.append(f"r.name = {json.dumps(kwargs['title'])};")
        if "due_iso" in kwargs:
            updates.append(f"r.dueDate = new Date({json.dumps(kwargs['due_iso'])});")
        if "priority" in kwargs:
            prio_enum = validate_priority(kwargs["priority"])
            updates.append(f"r.priority = {PRIORITY_TO_MACOS[prio_enum]};")
        if "notes" in kwargs:
            updates.append(f"r.body = {json.dumps(kwargs['notes'])};")
        if recurrence:
            if recurrence == "NONE":
                updates.append("r.recurrence = null;")
            else:
                rec_enum = validate_recurrence(recurrence)
                rrule_str = json.dumps(RECURRENCE_TO_RRULE[rec_enum])
                updates.append(f"r.recurrence = {rrule_str};")

        update_statements = "\n            ".join(updates)

        script = f"""
        var app = Application('Reminders');
        var lists = app.lists();
        var found = false;
        var result = {{}};
        for (var i = 0; i < lists.length; i++) {{
            var rems = lists[i].reminders.whose({{id: {rem_id_js}}})();
            if (rems.length > 0) {{
                var r = rems[0];
                {update_statements}
                found = true;
                result = {{id: r.id(), title: r.name()}};
                break;
            }}
        }}
        if (!found) throw new Error("Reminder not found with ID " + {rem_id_js});
        return JSON.stringify(result);
        """
        return _run_jxa(script)


class SetReminderRecurrenceTool(BaseTool):
    @property
    def name(self) -> str:
        return "set_reminder_recurrence"

    @property
    def description(self) -> str:
        return (
            "Sets or updates the recurrence of an existing macOS Reminder by its ID. "
            "Allowed recurrence values: DAILY, WEEKLY, MONTHLY, or NONE to clear. "
            "The reminder must already have a due date set (unless clearing)."
        )

    @property
    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "reminder_id": {
                    "type": "string",
                    "description": "Unique identifier of the reminder/task.",
                },
                "recurrence": {
                    "type": "string",
                    "description": "Recurrence frequency: DAILY, WEEKLY, MONTHLY, or NONE.",
                    "enum": ["DAILY", "WEEKLY", "MONTHLY", "NONE"],
                },
            },
            "required": ["reminder_id", "recurrence"],
            "additionalProperties": False,
        }

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.CONFIRM_REQUIRED

    def execute(self, context: ExecutionContext, **kwargs) -> Any:
        context.check_cancelled()
        reminder_id = kwargs.get("reminder_id")
        if (
            not reminder_id
            or not isinstance(reminder_id, str)
            or not reminder_id.strip()
        ):
            raise ActionExecutionError("missing_argument", "reminder_id is required.")

        recurrence_val = kwargs.get("recurrence")

        rem_id_js = json.dumps(reminder_id.strip())
        if recurrence_val == "NONE":
            rrule_js = "null"
        else:
            rec_enum = validate_recurrence(recurrence_val)
            rrule_js = json.dumps(RECURRENCE_TO_RRULE[rec_enum])

        script = f"""
        var app = Application('Reminders');
        var lists = app.lists();
        var found = false;
        var result = {{}};
        for (var i = 0; i < lists.length; i++) {{
            var rems = lists[i].reminders.whose({{id: {rem_id_js}}})();
            if (rems.length > 0) {{
                var r = rems[0];
                if (!r.dueDate() && {rrule_js} !== null) {{
                    return JSON.stringify({{error: "recurrence_requires_due_date"}});
                }}
                r.recurrence = {rrule_js};
                found = true;
                result = {{
                    id: r.id(),
                    title: r.name(),
                    recurrence: {json.dumps(recurrence_val)}
                }};
                break;
            }}
        }}
        if (!found) throw new Error("Reminder not found with ID " + {rem_id_js});
        return JSON.stringify(result);
        """
        result = _run_jxa(script)
        if (
            isinstance(result, dict)
            and result.get("error") == "recurrence_requires_due_date"
        ):
            raise ActionExecutionError(
                "recurrence_requires_due_date",
                "The reminder does not have a due date. Set a due date before adding recurrence.",
            )
        return result


class DeleteReminderTool(BaseTool):
    @property
    def name(self) -> str:
        return "delete_reminder"

    @property
    def description(self) -> str:
        return "Deletes a macOS Reminder by its ID."

    @property
    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {"reminder_id": {"type": "string"}},
            "required": ["reminder_id"],
        }

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.CONFIRM_REQUIRED

    def execute(self, context: ExecutionContext, **kwargs) -> Any:
        context.check_cancelled()
        reminder_id = kwargs.get("reminder_id")
        if not reminder_id:
            raise ActionExecutionError("missing_argument", "reminder_id is required.")

        rem_id_js = json.dumps(reminder_id)

        script = f"""
        var app = Application('Reminders');
        var lists = app.lists();
        var found = false;
        for (var i = 0; i < lists.length; i++) {{
            var rems = lists[i].reminders.whose({{id: {rem_id_js}}})();
            if (rems.length > 0) {{
                var r = rems[0];
                app.delete(r);
                found = true;
                break;
            }}
        }}
        if (!found) throw new Error("Reminder not found with ID " + {rem_id_js});
        return JSON.stringify({{deleted: true, id: {rem_id_js}}});
        """
        return _run_jxa(script)


class SetTaskPriorityTool(BaseTool):
    @property
    def name(self) -> str:
        return "set_task_priority"

    @property
    def description(self) -> str:
        return "Sets the priority of an existing reminder/task in macOS Reminders. Allowed priority values: LOW, MEDIUM, HIGH, URGENT."

    @property
    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "reminder_id": {
                    "type": "string",
                    "description": "Unique identifier of the reminder/task.",
                },
                "priority": {
                    "type": "string",
                    "description": "Priority level: LOW, MEDIUM, HIGH, URGENT.",
                    "enum": ["LOW", "MEDIUM", "HIGH", "URGENT"],
                },
            },
            "required": ["reminder_id", "priority"],
            "additionalProperties": False,
        }

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.CONFIRM_REQUIRED

    def execute(self, context: ExecutionContext, **kwargs) -> Any:
        context.check_cancelled()
        reminder_id = kwargs.get("reminder_id") or kwargs.get("task_id")
        if (
            not reminder_id
            or not isinstance(reminder_id, str)
            or not reminder_id.strip()
        ):
            raise ActionExecutionError("missing_argument", "reminder_id is required.")

        priority_enum = validate_priority(kwargs.get("priority"))
        prio_macos = PRIORITY_TO_MACOS[priority_enum]

        rem_id_js = json.dumps(reminder_id.strip())

        script = f"""
        var app = Application('Reminders');
        var lists = app.lists();
        var found = false;
        var result = {{}};
        for (var i = 0; i < lists.length; i++) {{
            var rems = lists[i].reminders.whose({{id: {rem_id_js}}})();
            if (rems.length > 0) {{
                var r = rems[0];
                r.priority = {prio_macos};
                found = true;
                result = {{
                    id: r.id(),
                    title: r.name(),
                    priority: {json.dumps(priority_enum.value)}
                }};
                break;
            }}
        }}
        if (!found) throw new Error("Reminder not found with ID " + {rem_id_js});
        return JSON.stringify(result);
        """
        return _run_jxa(script)
