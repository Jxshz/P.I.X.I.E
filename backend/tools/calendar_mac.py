import json
import platform
import subprocess
from datetime import datetime
from typing import Any

from backend.devices.relay import (
    DEFAULT_RELAY_TIMEOUT_SECONDS,
    DeviceRelayError,
    device_relay,
)
from backend.tools.base import BaseTool
from backend.tools.execution import ActionExecutionError, ExecutionContext
from backend.tools.permissions import PermissionLevel


def _run_jxa(script: str) -> Any:
    """Safely runs a strictly parameterized JXA script and returns the parsed JSON result."""
    try:
        # Wrap the script to ensure it returns JSON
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
                "calendar_integration_error",
                "macOS integration failed (underlying details scrubbed for privacy).",
            )

        output = res.stdout.strip()
        if not output:
            return {}

        parsed = json.loads(output)
        if isinstance(parsed, dict) and "error" in parsed:
            error_msg = str(parsed["error"]).lower()
            if "not found" in error_msg:
                raise ActionExecutionError("calendar_error", "Event not found.")
            else:
                raise ActionExecutionError(
                    "calendar_error", "Calendar operation failed (details scrubbed)."
                )
        return parsed
    except FileNotFoundError:
        raise ActionExecutionError(
            "calendar_integration_error",
            "macOS Calendar integration is unavailable on this host.",
        )
    except subprocess.TimeoutExpired:
        raise ActionExecutionError("timeout", "macOS integration timed out.")
    except json.JSONDecodeError:
        raise ActionExecutionError(
            "calendar_parse_error",
            "Failed to parse macOS Calendar output (content scrubbed).",
        )


def _validate_iso8601(dt_str: str) -> str:
    """Validates an ISO8601 string and ensures it has an explicit timezone offset."""
    if not dt_str:
        return ""
    try:
        # Replace Z with +00:00 for strict fromisoformat parsing in standard python
        dt = datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            raise ActionExecutionError(
                "invalid_datetime",
                f"Datetime '{dt_str}' must include an explicit timezone offset.",
            )
        return dt_str
    except ValueError:
        raise ActionExecutionError(
            "invalid_datetime", f"Datetime '{dt_str}' is not a valid ISO8601 string."
        )


_JXA_DATE_HELPER = """
function toLocalISOString(date) {
    if (!date) return null;
    var tzo = -date.getTimezoneOffset(),
        dif = tzo >= 0 ? '+' : '-',
        pad = function(num) { return (num < 10 ? '0' : '') + num; };
    return date.getFullYear() +
        '-' + pad(date.getMonth() + 1) +
        '-' + pad(date.getDate()) +
        'T' + pad(date.getHours()) +
        ':' + pad(date.getMinutes()) +
        ':' + pad(date.getSeconds()) +
        dif + pad(Math.floor(Math.abs(tzo) / 60)) +
        ':' + pad(Math.abs(tzo) % 60);
}
"""


class ListEventsTool(BaseTool):
    @property
    def name(self) -> str:
        return "list_events"

    @property
    def description(self) -> str:
        return "Lists upcoming events from the macOS Calendar within a specified day range."

    @property
    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "days_ahead": {
                    "type": "integer",
                    "description": "Number of days ahead to search (default 7).",
                }
            },
        }

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.SAFE

    def execute(self, context: ExecutionContext, **kwargs) -> Any:
        days_ahead = kwargs.get("days_ahead", 7)
        if not isinstance(days_ahead, int) or days_ahead < 1 or days_ahead > 365:
            raise ActionExecutionError(
                "invalid_argument", "days_ahead must be between 1 and 365."
            )

        if (
            platform.system().lower() != "darwin"
            and device_relay.get_connection("mac") is not None
        ):
            try:
                relayed = device_relay.send_request_sync(
                    "mac",
                    "list_events",
                    {"days_ahead": days_ahead},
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

        script = f"""
        {_JXA_DATE_HELPER}
        var app = Application('Calendar');
        var now = new Date();
        var endDate = new Date(now.getTime() + {days_ahead} * 24 * 60 * 60 * 1000);
        
        var allEvents = [];
        var calendars = app.calendars();
        for (var i = 0; i < calendars.length; i++) {{
            var cal = calendars[i];
            var evts = cal.events.whose({{
                _and: [
                    {{ startDate: {{ '>=': now }} }},
                    {{ startDate: {{ '<=': endDate }} }}
                ]
            }})();
            for (var j = 0; j < evts.length; j++) {{
                var ev = evts[j];
                allEvents.push({{
                    id: ev.id(),
                    title: ev.summary(),
                    start: toLocalISOString(ev.startDate()),
                    end: toLocalISOString(ev.endDate()),
                    location: ev.location() || "",
                    calendar: cal.name()
                }});
            }}
        }}
        return JSON.stringify(allEvents);
        """
        return _run_jxa(script)


class GetEventTool(BaseTool):
    @property
    def name(self) -> str:
        return "get_event"

    @property
    def description(self) -> str:
        return "Fetches a specific macOS Calendar event by its ID. Dates are returned in ISO8601 format with explicit timezone offsets."

    @property
    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {"event_id": {"type": "string"}},
            "required": ["event_id"],
        }

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.SAFE

    def execute(self, context: ExecutionContext, **kwargs) -> Any:
        event_id = kwargs.get("event_id")
        if not event_id:
            raise ActionExecutionError("missing_argument", "event_id is required.")

        event_id_js = json.dumps(event_id)

        script = f"""
        {_JXA_DATE_HELPER}
        var app = Application('Calendar');
        var cals = app.calendars();
        var found = false;
        var result = {{}};

        for (var i = 0; i < cals.length; i++) {{
            var evts = cals[i].events.whose({{id: {event_id_js}}})();
            if (evts.length > 0) {{
                var evt = evts[0];
                result = {{
                    id: evt.id(),
                    title: evt.summary(),
                    start: toLocalISOString(evt.startDate()),
                    end: toLocalISOString(evt.endDate()),
                    location: evt.location() || "",
                    notes: evt.description() || "",
                    calendar: cals[i].name()
                }};
                found = true;
                break;
            }}
        }}
        if (!found) throw new Error("Event not found with ID " + {event_id_js});
        return JSON.stringify(result);
        """
        return _run_jxa(script)


class CreateEventTool(BaseTool):
    @property
    def name(self) -> str:
        return "create_event"

    @property
    def description(self) -> str:
        return "Creates a new event in the macOS Calendar. start_iso and end_iso must be ISO8601 strings with explicit timezone offsets."

    @property
    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "start_iso": {
                    "type": "string",
                    "description": "ISO8601 datetime string with timezone offset",
                },
                "end_iso": {
                    "type": "string",
                    "description": "ISO8601 datetime string with timezone offset",
                },
                "location": {"type": "string"},
                "notes": {"type": "string"},
            },
            "required": ["title", "start_iso", "end_iso"],
        }

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.CONFIRM_REQUIRED

    def execute(self, context: ExecutionContext, **kwargs) -> Any:
        context.check_cancelled()
        title = kwargs.get("title")
        start_iso = kwargs.get("start_iso")
        end_iso = kwargs.get("end_iso")
        location = kwargs.get("location", "")
        notes = kwargs.get("notes", "")

        if not title or not start_iso or not end_iso:
            raise ActionExecutionError(
                "missing_arguments", "title, start_iso, and end_iso are required."
            )

        start_iso = _validate_iso8601(start_iso)
        end_iso = _validate_iso8601(end_iso)

        # Serialize inputs safely to prevent JXA injection
        title_js = json.dumps(title)
        start_js = json.dumps(start_iso)
        end_js = json.dumps(end_iso)
        loc_js = json.dumps(location)
        notes_js = json.dumps(notes)

        script = f"""
        {_JXA_DATE_HELPER}
        var app = Application('Calendar');
        var cal = null;
        if (app.defaultCalendar) {{
            cal = app.defaultCalendar();
        }} else if (app.calendars.length > 0) {{
            cal = app.calendars[0];
        }} else {{
            throw new Error("No calendars available.");
        }}

        var evt = app.Event({{
            summary: {title_js},
            startDate: new Date({start_js}),
            endDate: new Date({end_js}),
            location: {loc_js},
            description: {notes_js}
        }});
        cal.events.push(evt);
        return JSON.stringify({{
            id: evt.id(),
            title: evt.summary(),
            start: toLocalISOString(evt.startDate())
        }});
        """
        return _run_jxa(script)


class UpdateEventTool(BaseTool):
    @property
    def name(self) -> str:
        return "update_event"

    @property
    def description(self) -> str:
        return "Updates an existing macOS Calendar event by its ID. Dates must be ISO8601 strings with explicit timezone offsets."

    @property
    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "event_id": {"type": "string"},
                "title": {"type": "string"},
                "start_iso": {"type": "string"},
                "end_iso": {"type": "string"},
                "location": {"type": "string"},
                "notes": {"type": "string"},
            },
            "required": ["event_id"],
        }

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.CONFIRM_REQUIRED

    def execute(self, context: ExecutionContext, **kwargs) -> Any:
        context.check_cancelled()
        event_id = kwargs.get("event_id")
        if not event_id:
            raise ActionExecutionError("missing_argument", "event_id is required.")

        event_id_js = json.dumps(event_id)

        updates = []
        if "title" in kwargs:
            updates.append(f"evt.summary = {json.dumps(kwargs['title'])};")
        if "start_iso" in kwargs:
            start_iso = _validate_iso8601(kwargs["start_iso"])
            updates.append(f"evt.startDate = new Date({json.dumps(start_iso)});")
        if "end_iso" in kwargs:
            end_iso = _validate_iso8601(kwargs["end_iso"])
            updates.append(f"evt.endDate = new Date({json.dumps(end_iso)});")
        if "location" in kwargs:
            updates.append(f"evt.location = {json.dumps(kwargs['location'])};")
        if "notes" in kwargs:
            updates.append(f"evt.description = {json.dumps(kwargs['notes'])};")

        update_statements = "\n            ".join(updates)

        script = f"""
        var app = Application('Calendar');
        var cals = app.calendars();
        var found = false;
        var result = {{}};
        for (var i = 0; i < cals.length; i++) {{
            var evts = cals[i].events.whose({{id: {event_id_js}}})();
            if (evts.length > 0) {{
                var evt = evts[0];
                {update_statements}
                found = true;
                result = {{id: evt.id(), title: evt.summary()}};
                break;
            }}
        }}
        if (!found) throw new Error("Event not found with ID " + {event_id_js});
        return JSON.stringify(result);
        """
        return _run_jxa(script)


class DeleteEventTool(BaseTool):
    @property
    def name(self) -> str:
        return "delete_event"

    @property
    def description(self) -> str:
        return "Deletes an event from the macOS Calendar by its ID."

    @property
    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {"event_id": {"type": "string"}},
            "required": ["event_id"],
        }

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.CONFIRM_REQUIRED

    def execute(self, context: ExecutionContext, **kwargs) -> Any:
        context.check_cancelled()
        event_id = kwargs.get("event_id")
        if not event_id:
            raise ActionExecutionError("missing_argument", "event_id is required.")

        event_id_js = json.dumps(event_id)

        script = f"""
        var app = Application('Calendar');
        var cals = app.calendars();
        var found = false;
        for (var i = 0; i < cals.length; i++) {{
            var evts = cals[i].events.whose({{id: {event_id_js}}})();
            if (evts.length > 0) {{
                var evt = evts[0];
                app.delete(evt);
                found = true;
                break;
            }}
        }}
        if (!found) throw new Error("Event not found with ID " + {event_id_js});
        return JSON.stringify({{deleted: true, id: {event_id_js}}});
        """
        return _run_jxa(script)
