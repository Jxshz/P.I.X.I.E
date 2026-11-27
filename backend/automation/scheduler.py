import asyncio
import logging
import sqlite3
import time

from backend.automation.evaluator import TimeTriggerEvaluator
from backend.automation.models import ExecutionRecord
from backend.security.kill_switch import is_killed
from backend.storage.automation_store import AutomationStore
from backend.storage.execution_store import ExecutionStore

logger = logging.getLogger(__name__)


class TriggerScheduler:
    def __init__(
        self,
        automation_store: AutomationStore,
        execution_store: ExecutionStore,
        queue: asyncio.Queue[ExecutionRecord] | None = None,
        tick_interval_seconds: float = 60.0,
        has_worker: bool | None = None,
    ):
        self.automation_store = automation_store
        self.execution_store = execution_store
        self.queue = queue or asyncio.Queue(maxsize=1000)
        self.tick_interval_seconds = tick_interval_seconds
        # Only accumulate triggered records in queue when a worker consumer is active
        self.has_worker = (queue is not None) if has_worker is None else has_worker

        self.evaluator = TimeTriggerEvaluator(execution_store)

        self.stop_event = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._running: bool = False

    def start(self):
        """Starts the scheduler background task."""
        if self._task is not None:
            return
        self.stop_event.clear()
        self._task = asyncio.create_task(self._loop())
        logger.info("TriggerScheduler started.")

    async def stop(self):
        """Stops the scheduler and awaits its clean termination."""
        if self._task is None:
            return
        self.stop_event.set()
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None
        logger.info("TriggerScheduler stopped.")

    async def _loop(self):
        while not self.stop_event.is_set():
            now_ts = time.time()
            try:
                await self.run_once(now_ts)
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Unexpected error in TriggerScheduler loop")

            try:
                # Sleep for the tick interval, but allow cancellation
                await asyncio.sleep(self.tick_interval_seconds)
            except asyncio.CancelledError:
                break

    async def run_once(self, now_ts: float):
        """
        Executes a single evaluation tick.
        Fetches automations and uses TimeTriggerEvaluator to find and claim due occurrences.
        """
        if is_killed():
            logger.warning("TriggerScheduler paused: emergency kill switch is active.")
            return

        if not self.has_worker:
            while not self.queue.empty():
                try:
                    self.queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
            return

        try:
            automations = self.automation_store.list_automations()
        except sqlite3.Error as e:
            logger.error(
                f"Database error fetching automations during scheduler tick: {e}"
            )
            return
        except Exception as e:
            logger.error(
                f"Unexpected error fetching automations during scheduler tick: {e}"
            )
            return

        due_records = self.evaluator.evaluate_time_triggers(automations, now_ts)

        if due_records:
            logger.info(
                f"TriggerScheduler tick claimed {len(due_records)} due occurrences."
            )

        for record in due_records:
            # The evaluator already claimed it in the DB; just push to queue
            try:
                self.queue.put_nowait(record)
            except asyncio.QueueFull:
                logger.error(
                    f"Scheduler queue is full. Dropping in-memory trigger for automation {record.automation_id}."
                )
