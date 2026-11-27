import asyncio
import datetime
import sqlite3
import time
from unittest.mock import MagicMock

import pytest

from backend.automation.models import (
    AutomationDefinition,
    ExecutionStatus,
    TriggerDefinition,
    TriggerType,
)
from backend.automation.scheduler import TriggerScheduler
from backend.storage.automation_store import AutomationStore
from backend.storage.execution_store import ExecutionStore


@pytest.fixture
def memory_stores():
    auto_store = AutomationStore(":memory:")
    exec_store = ExecutionStore(":memory:")
    yield auto_store, exec_store
    exec_store.close()
    auto_store.close()


@pytest.mark.asyncio
async def test_scheduler_lifecycle(memory_stores):
    auto_store, exec_store = memory_stores
    scheduler = TriggerScheduler(auto_store, exec_store)

    assert scheduler._task is None

    scheduler.start()
    assert scheduler._task is not None
    assert not scheduler._task.done()

    # Second start should be a no-op
    task1 = scheduler._task
    scheduler.start()
    assert scheduler._task is task1

    await scheduler.stop()
    assert scheduler._task is None
    assert task1.done()
    assert task1.cancelled() or task1.exception() is None


@pytest.mark.asyncio
async def test_scheduler_run_once_success(memory_stores):
    auto_store, exec_store = memory_stores
    queue = asyncio.Queue()
    scheduler = TriggerScheduler(auto_store, exec_store, queue=queue)

    # Insert an exact automation in the past
    now = datetime.datetime.now(datetime.timezone.utc)
    target = now - datetime.timedelta(minutes=5)

    automation = AutomationDefinition(
        automation_id="auto_1",
        name="Test",
        description="",
        created_at=target.timestamp() - 1,
        updated_at=target.timestamp() - 1,
        trigger_definition=TriggerDefinition(
            type=TriggerType.TIME,
            configuration={"type": "exact", "timestamp": target.isoformat()},
        ),
        workflow_definition={"type": "sequential", "steps": []},
    )
    auto_store.create_automation(automation)

    # Run tick
    await scheduler.run_once(now.timestamp())

    # Queue should have 1 item
    assert queue.qsize() == 1
    record = queue.get_nowait()
    assert record.automation_id == "auto_1"
    assert record.status == ExecutionStatus.PENDING

    # DB should have 1 item
    db_record = exec_store.get_latest_execution("auto_1")
    assert db_record is not None
    assert db_record.occurrence_id == str(target.timestamp())


@pytest.mark.asyncio
async def test_scheduler_run_once_idempotency(memory_stores):
    auto_store, exec_store = memory_stores
    queue = asyncio.Queue()
    scheduler = TriggerScheduler(auto_store, exec_store, queue=queue)

    now = datetime.datetime.now(datetime.timezone.utc)
    target = now - datetime.timedelta(minutes=5)

    automation = AutomationDefinition(
        automation_id="auto_1",
        name="Test",
        description="",
        created_at=target.timestamp() - 1,
        updated_at=target.timestamp() - 1,
        trigger_definition=TriggerDefinition(
            type=TriggerType.TIME,
            configuration={"type": "exact", "timestamp": target.isoformat()},
        ),
        workflow_definition={"type": "sequential", "steps": []},
    )
    auto_store.create_automation(automation)

    # Run tick
    await scheduler.run_once(now.timestamp())
    assert queue.qsize() == 1

    # Run tick again with same timestamp
    await scheduler.run_once(now.timestamp())

    # Queue should still only have 1 item because the second tick was suppressed
    assert queue.qsize() == 1


@pytest.mark.asyncio
async def test_scheduler_survives_db_error(memory_stores):
    auto_store, exec_store = memory_stores
    queue = asyncio.Queue()
    scheduler = TriggerScheduler(auto_store, exec_store, queue=queue)

    # Mock list_automations to raise an exception
    auto_store.list_automations = MagicMock(
        side_effect=sqlite3.OperationalError("database is locked")
    )

    # Tick should return gracefully and not crash
    await scheduler.run_once(time.time())

    assert queue.qsize() == 0


@pytest.mark.asyncio
async def test_scheduler_loop_cancellation(memory_stores):
    auto_store, exec_store = memory_stores
    scheduler = TriggerScheduler(auto_store, exec_store, tick_interval_seconds=10.0)

    scheduler.start()

    # Let it sleep
    await asyncio.sleep(0.01)

    # Stop should cancel the sleep and finish cleanly
    await scheduler.stop()
    assert scheduler._task is None
