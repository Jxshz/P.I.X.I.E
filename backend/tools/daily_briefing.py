import os
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from backend.devices.relay import device_relay
from backend.tools.base import BaseTool
from backend.tools.calendar_mac import ListEventsTool
from backend.tools.execution import ExecutionContext
from backend.tools.gmail_read import SearchEmailsTool
from backend.tools.permissions import PermissionLevel
from backend.tools.reminders_mac import ListRemindersTool

DEFAULT_BRIEFING_TIMEZONE = "Asia/Kolkata"


def _get_briefing_timezone() -> ZoneInfo:
    tz_name = (
        os.getenv("PIXIE_TIMEZONE", DEFAULT_BRIEFING_TIMEZONE).strip()
        or DEFAULT_BRIEFING_TIMEZONE
    )
    try:
        return ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        return ZoneInfo(DEFAULT_BRIEFING_TIMEZONE)


def _time_of_day_greeting(now: datetime | None = None) -> str:
    tz = _get_briefing_timezone()
    if now is None:
        current = datetime.now(tz)
    elif now.tzinfo is None:
        current = now.replace(tzinfo=tz)
    else:
        current = now.astimezone(tz)
    hour = current.hour
    if hour < 12:
        return "Good morning, Sir."
    if hour < 17:
        return "Good afternoon, Sir."
    return "Good evening, Sir."


def _collect_calendar_section(
    context: ExecutionContext, days_ahead: int = 1
) -> dict[str, Any]:
    try:
        raw = ListEventsTool().execute(context, days_ahead=days_ahead)
        events = raw if isinstance(raw, list) else []
        return {
            "status": "available",
            "count": len(events),
            "events": events[:15],
            "error": None,
        }
    except Exception as exc:
        return {
            "status": "unavailable",
            "count": 0,
            "events": [],
            "error": str(exc),
        }


def _collect_reminders_section(context: ExecutionContext) -> dict[str, Any]:
    try:
        raw = ListRemindersTool().execute(context)
        reminders = raw if isinstance(raw, list) else []
        return {
            "status": "available",
            "count": len(reminders),
            "reminders": reminders[:20],
            "error": None,
        }
    except Exception as exc:
        return {
            "status": "unavailable",
            "count": 0,
            "reminders": [],
            "error": str(exc),
        }


def _collect_emails_section(
    context: ExecutionContext, max_emails: int = 10
) -> dict[str, Any]:
    try:
        raw = SearchEmailsTool().execute(
            context,
            query="is:unread newer_than:2d",
            max_results=max(1, min(int(max_emails), 25)),
        )
        if isinstance(raw, dict):
            messages = raw.get("messages") or []
        elif isinstance(raw, list):
            messages = raw
        else:
            messages = []
        return {
            "status": "available",
            "count": len(messages),
            "messages": list(messages)[:max_emails],
            "error": None,
        }
    except Exception as exc:
        return {
            "status": "unavailable",
            "count": 0,
            "messages": [],
            "error": str(exc),
        }


def _collect_tasks_section() -> dict[str, Any]:
    try:
        snapshot_fn = getattr(device_relay, "get_device_status_snapshot", None)
        snapshot = snapshot_fn() if callable(snapshot_fn) else {}
        queue_items = snapshot.get("queue") if isinstance(snapshot, dict) else []
        pending_items = [
            item
            for item in (queue_items or [])
            if item.get("status") in ("QUEUED", "DELIVERING", "FAILED")
        ]
        queued_count = sum(
            1 for item in pending_items if item.get("status") in ("QUEUED", "DELIVERING")
        )
        failed_count = sum(
            1 for item in pending_items if item.get("status") == "FAILED"
        )
        connected = (
            list(snapshot.get("connected_devices") or [])
            if isinstance(snapshot, dict)
            else list(device_relay.list_connected_devices())
        )
        return {
            "status": "available",
            "queued_count": queued_count,
            "failed_count": failed_count,
            "connected_devices": connected,
            "items": pending_items[:15],
            "error": None,
        }
    except Exception as exc:
        return {
            "status": "unavailable",
            "queued_count": 0,
            "failed_count": 0,
            "connected_devices": [],
            "items": [],
            "error": str(exc),
        }


def _format_count(count: int, singular: str, plural: str | None = None) -> str:
    word = singular if count == 1 else (plural or f"{singular}s")
    return f"{count} {word}"


def build_daily_briefing_payload(
    context: ExecutionContext | None = None,
    *,
    include_emails: bool = True,
    max_emails: int = 10,
    days_ahead: int = 1,
) -> dict[str, Any]:
    """
    Aggregates today's calendar events, reminders, recent unread Gmail messages,
    and queued device tasks in one fault-isolated call.
    """
    exec_ctx = context or ExecutionContext(
        tool_call_id="daily_briefing", is_confirmed=False
    )
    now = datetime.now(_get_briefing_timezone())

    calendar_sec = _collect_calendar_section(exec_ctx, days_ahead=days_ahead)
    reminders_sec = _collect_reminders_section(exec_ctx)
    emails_sec = (
        _collect_emails_section(exec_ctx, max_emails=max_emails)
        if include_emails
        else {"status": "skipped", "count": 0, "messages": [], "error": None}
    )
    tasks_sec = _collect_tasks_section()

    highlights: list[str] = []
    if calendar_sec["status"] == "available":
        ev_count = calendar_sec["count"]
        highlights.append(_format_count(ev_count, "calendar event"))
    if reminders_sec["status"] == "available":
        rem_count = reminders_sec["count"]
        highlights.append(_format_count(rem_count, "open reminder"))
    if emails_sec["status"] == "available":
        mail_count = emails_sec["count"]
        highlights.append(_format_count(mail_count, "unread email"))
    if tasks_sec["status"] == "available":
        queued = tasks_sec["queued_count"]
        failed = tasks_sec["failed_count"]
        if queued:
            highlights.append(_format_count(queued, "queued device transfer"))
        if failed:
            highlights.append(_format_count(failed, "failed task"))

    greeting = _time_of_day_greeting(now)
    if highlights:
        if len(highlights) == 1:
            summary_body = f"You have {highlights[0]}."
        else:
            summary_body = (
                f"You have {', '.join(highlights[:-1])}, and {highlights[-1]}."
            )
    else:
        summary_body = "All systems are ready, with no pending items available to report."

    spoken_summary = f"{greeting} {summary_body}"

    return {
        "generated_at": now.isoformat(timespec="seconds"),
        "greeting": greeting,
        "spoken_summary": spoken_summary,
        "calendar": calendar_sec,
        "reminders": reminders_sec,
        "emails": emails_sec,
        "tasks": tasks_sec,
    }


class DailyBriefingTool(BaseTool):
    @property
    def name(self) -> str:
        return "daily_briefing"

    @property
    def description(self) -> str:
        return (
            "Builds a single-call read-only Daily Briefing summarizing today's calendar events, "
            "incomplete reminders, recent unread Gmail messages, and queued device transfers."
        )

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.SAFE

    @property
    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "days_ahead": {
                    "type": "integer",
                    "description": "Days of calendar events to include (default 1).",
                },
                "max_emails": {
                    "type": "integer",
                    "description": "Maximum recent unread emails to include (default 10).",
                },
                "include_emails": {
                    "type": "boolean",
                    "description": "Whether to query recent unread Gmail messages (default true).",
                },
            },
            "additionalProperties": False,
        }

    def execute(self, context: ExecutionContext, **kwargs) -> Any:
        days_ahead = kwargs.get("days_ahead", 1)
        if not isinstance(days_ahead, int) or days_ahead < 1 or days_ahead > 14:
            days_ahead = 1
        max_emails = kwargs.get("max_emails", 10)
        if not isinstance(max_emails, int) or max_emails < 1 or max_emails > 25:
            max_emails = 10
        include_emails = bool(kwargs.get("include_emails", True))
        return build_daily_briefing_payload(
            context=context,
            include_emails=include_emails,
            max_emails=max_emails,
            days_ahead=days_ahead,
        )
