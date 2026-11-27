import datetime
import logging
import zoneinfo
from typing import Any

from backend.automation.models import (
    AutomationDefinition,
    ExecutionRecord,
    ExecutionStatus,
    TriggerType,
)
from backend.storage.execution_store import ExecutionAlreadyExistsError, ExecutionStore

logger = logging.getLogger(__name__)


class TimeTriggerEvaluator:
    """
    Evaluates TIME-based AutomationDefinitions to determine if a scheduled boundary is due.
    Separates the evaluation of logical time from the execution of the actual workflow.
    """

    def __init__(self, execution_store: ExecutionStore):
        self.store = execution_store

    def evaluate_time_triggers(
        self, automations: list[AutomationDefinition], now_utc_ts: float
    ) -> list[ExecutionRecord]:
        """
        Evaluates a list of automations. If a TIME trigger is due and has not been claimed,
        it atomically claims it in the ExecutionStore and returns the resulting ExecutionRecord.

        Returns a list of successfully claimed PENDING records.
        """
        now_utc = datetime.datetime.fromtimestamp(now_utc_ts, datetime.timezone.utc)
        due_records = []

        for automation in automations:
            if not automation.enabled:
                continue

            if automation.trigger_definition.type != TriggerType.TIME:
                continue

            try:
                occurrence = self._evaluate_single(automation, now_utc)
                if occurrence:
                    due_records.append(occurrence)
            except Exception as e:
                # Isolate failure to the specific automation to prevent crashing the evaluation loop
                logger.error(
                    f"Failed to evaluate TIME trigger for automation {automation.automation_id}: {e}"
                )

        return due_records

    def _evaluate_single(
        self, automation: AutomationDefinition, now_utc: datetime.datetime
    ) -> ExecutionRecord | None:
        config = automation.trigger_definition.configuration
        t_type = config.get("type")

        occurrence_ts: float | None = None

        if t_type == "exact":
            occurrence_ts = self._evaluate_exact(config, now_utc)
        elif t_type == "daily":
            occurrence_ts = self._evaluate_daily(config, now_utc)
        elif t_type == "weekly":
            occurrence_ts = self._evaluate_weekly(config, now_utc)
        else:
            return None  # Should be caught by validation

        if occurrence_ts is None:
            return None

        # Missed Occurrences Policy:
        # Prevent historical execution floods. If the logical occurrence happened
        # BEFORE the automation was created or before it was last updated/enabled, we skip it.
        min_valid_ts = max(automation.created_at, automation.updated_at)
        if occurrence_ts < min_valid_ts:
            return None

        # Derivation of deterministic stable occurrence ID
        occurrence_id = f"{occurrence_ts}"

        # Have we already executed or claimed this boundary?
        existing = self.store.get_execution(automation.automation_id, occurrence_id)
        if existing:
            return None

        # Check latest execution to ensure we don't retroactively execute an old boundary
        # if the automation was just created or missed multiple ticks.
        # Policy: only execute if this is the MOST RECENT logical occurrence relative to now.
        # This is naturally handled because the logic finds the immediate past boundary.

        # Attempt to claim atomically
        try:
            return self.store.record_execution(
                automation_id=automation.automation_id,
                occurrence_id=occurrence_id,
                status=ExecutionStatus.PENDING,
            )
        except ExecutionAlreadyExistsError:
            # Race condition lost; another evaluator claimed it simultaneously
            return None

    def _evaluate_exact(
        self, config: dict[str, Any], now_utc: datetime.datetime
    ) -> float | None:
        """Evaluates an exact ISO8601 UTC timestamp."""
        ts_str = config["timestamp"]
        # Format required by validation: "YYYY-MM-DDTHH:MM:SSZ"
        if ts_str.endswith("Z"):
            ts_str = ts_str[:-1] + "+00:00"

        target = datetime.datetime.fromisoformat(ts_str)

        # Is it in the past relative to now?
        if now_utc >= target:
            # Check if it's too old? For exact triggers, we evaluate once.
            return target.timestamp()

        return None

    def _evaluate_daily(
        self, config: dict[str, Any], now_utc: datetime.datetime
    ) -> float | None:
        """
        Evaluates a daily trigger.
        Returns the UTC timestamp of the most recent logical past occurrence,
        or None if it hasn't happened yet relative to the automation creation (or we assume it's due).
        """
        time_str = config["time"]  # "HH:MM"
        tz_str = config["timezone"]

        tz = zoneinfo.ZoneInfo(tz_str)
        now_local = now_utc.astimezone(tz)

        hour, minute = map(int, time_str.split(":"))

        # The scheduled time for today
        try:
            target_local_today = now_local.replace(
                hour=hour, minute=minute, second=0, microsecond=0
            )
        except zoneinfo.ZoneInfoNotFoundError:
            raise
        except ValueError:
            # Non-existent time during spring-forward transition!
            # If 02:30 doesn't exist, we fallback to 03:00 to ensure it evaluates
            # In Python, standard practice for nonexistent time is to let fold/astimezone handle or add time.
            # But replace() might fail. Let's use datetime arithmetic.
            today_date = now_local.date()
            dt = datetime.datetime(
                today_date.year,
                today_date.month,
                today_date.day,
                hour,
                minute,
                tzinfo=tz,
            )
            target_local_today = dt

        # If we have passed today's scheduled time
        if now_local >= target_local_today:
            return target_local_today.astimezone(datetime.timezone.utc).timestamp()

        # Otherwise, the most recent past occurrence was yesterday
        yesterday_local = now_local - datetime.timedelta(days=1)
        target_local_yesterday = datetime.datetime(
            yesterday_local.year,
            yesterday_local.month,
            yesterday_local.day,
            hour,
            minute,
            tzinfo=tz,
        )
        return target_local_yesterday.astimezone(datetime.timezone.utc).timestamp()

    def _evaluate_weekly(
        self, config: dict[str, Any], now_utc: datetime.datetime
    ) -> float | None:
        """Evaluates a weekly trigger against specific days."""
        days = config["days"]
        time_str = config["time"]
        tz_str = config["timezone"]

        tz = zoneinfo.ZoneInfo(tz_str)
        now_local = now_utc.astimezone(tz)

        hour, minute = map(int, time_str.split(":"))

        # Python weekday: 0=Monday, 6=Sunday
        day_map = {
            "Monday": 0,
            "Tuesday": 1,
            "Wednesday": 2,
            "Thursday": 3,
            "Friday": 4,
            "Saturday": 5,
            "Sunday": 6,
        }
        target_weekdays = [day_map[d] for d in days]

        # Look backwards up to 7 days to find the most recent occurrence
        for i in range(7):
            candidate_local = now_local - datetime.timedelta(days=i)

            if candidate_local.weekday() in target_weekdays:
                # Found a scheduled day
                target_dt = datetime.datetime(
                    candidate_local.year,
                    candidate_local.month,
                    candidate_local.day,
                    hour,
                    minute,
                    tzinfo=tz,
                )

                if now_local >= target_dt:
                    return target_dt.astimezone(datetime.timezone.utc).timestamp()

        return None
