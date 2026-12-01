import asyncio
import logging
import time

from backend.automation.models import ExecutionRecord, ExecutionStatus, TriggerType
from backend.devices.relay import normalize_device_id
from backend.security.kill_switch import is_killed
from backend.storage.automation_store import AutomationStore
from backend.storage.execution_store import ExecutionAlreadyExistsError, ExecutionStore

logger = logging.getLogger(__name__)

DEFAULT_STATE_TRIGGER_COOLDOWN_SECONDS = 30.0


class StateTriggerEvaluator:
    """
    Evaluates TriggerType.STATE automations on device relay events
    (e.g. device_online / device_offline) with cooldown & idempotent ExecutionStore claims.
    """

    def __init__(
        self,
        automation_store: AutomationStore,
        execution_store: ExecutionStore,
        queue: asyncio.Queue[ExecutionRecord],
    ) -> None:
        self.automation_store = automation_store
        self.execution_store = execution_store
        self.queue = queue

    async def handle_device_event(
        self,
        event_name: str,
        device_id: str,
        now_ts: float | None = None,
    ) -> list[ExecutionRecord]:
        if is_killed():
            logger.warning(
                "StateTriggerEvaluator ignored '%s' (%s): kill switch is active.",
                event_name,
                device_id,
            )
            return []

        try:
            norm_dev = normalize_device_id(device_id)
        except (TypeError, ValueError):
            norm_dev = str(device_id or "").strip().lower()

        stamp = float(now_ts if now_ts is not None else time.time())
        try:
            automations = self.automation_store.list_automations()
        except Exception as exc:
            logger.error("Failed loading automations on device event: %s", exc)
            return []

        claimed: list[ExecutionRecord] = []
        for automation in automations:
            if not automation.enabled:
                continue
            if automation.trigger_definition.type != TriggerType.STATE:
                continue

            cfg = automation.trigger_definition.configuration or {}
            if str(cfg.get("source") or "").strip() != "device_relay":
                continue

            expected_event = str(cfg.get("event") or "device_online").strip()
            if expected_event != event_name:
                continue

            target_dev = str(cfg.get("device_id") or "").strip()
            if target_dev and target_dev not in ("*", "any"):
                try:
                    if normalize_device_id(target_dev) != norm_dev:
                        continue
                except (TypeError, ValueError):
                    if target_dev.lower() != norm_dev:
                        continue

            cooldown = float(
                cfg.get("cooldown_seconds", DEFAULT_STATE_TRIGGER_COOLDOWN_SECONDS)
            )
            if cooldown > 0:
                latest = self.execution_store.get_latest_execution(
                    automation.automation_id
                )
                if latest is not None and (stamp - float(latest.started_at)) < cooldown:
                    continue

            occ_id = f"{event_name}:{norm_dev}:{stamp:.6f}"
            try:
                rec = self.execution_store.record_execution(
                    automation_id=automation.automation_id,
                    occurrence_id=occ_id,
                    status=ExecutionStatus.PENDING,
                )
            except ExecutionAlreadyExistsError:
                continue

            try:
                self.queue.put_nowait(rec)
                claimed.append(rec)
            except asyncio.QueueFull:
                logger.error(
                    "Automation queue full; dropping %s event trigger for %s.",
                    event_name,
                    automation.automation_id,
                )
        return claimed
