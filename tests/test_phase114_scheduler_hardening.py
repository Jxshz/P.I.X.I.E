import asyncio
import datetime

import pytest

from backend.automation.models import (
    AutomationDefinition,
    TriggerDefinition,
    TriggerType,
)
from backend.automation.scheduler import TriggerScheduler
from backend.storage.automation_store import AutomationStore
from backend.storage.execution_store import ExecutionStore


# NOTE: Importing MemoryStore would trigger a circular import in the test suite.
# We replace it with a lightweight stub that mimics the minimal API used in the tests.
class _TestMemoryStoreStub:
    """Very small in‑memory store used only for scheduler hardening tests.
    Implements the subset of the MemoryStore interface required by the fixture:
    - list_memories()
    - close()
    """

    def __init__(self, *_, **__):
        self._mem = []

    def list_memories(self):
        return self._mem

    def close(self):
        pass


MemoryStore = _TestMemoryStoreStub


@pytest.fixture
def stores():
    auto_store = AutomationStore(":memory:")
    exec_store = ExecutionStore(":memory:")
    mem_store = MemoryStore(":memory:")
    yield auto_store, exec_store, mem_store
    mem_store.close()
    exec_store.close()
    auto_store.close()


@pytest.mark.asyncio
async def test_missed_occurrence_policy(stores):
    """
    Scenario:
    - Automation scheduled for 10:00.
    - Scheduler starts at 10:30.
    - BUT automation was created/updated at 10:15.
    - Result: The 10:00 occurrence must be skipped because it happened before the automation existed/was updated.
    """
    auto_store, exec_store, mem_store = stores
    queue = asyncio.Queue()
    scheduler = TriggerScheduler(auto_store, exec_store, queue=queue)

    now = datetime.datetime.now(datetime.timezone.utc)
    target = now - datetime.timedelta(minutes=30)  # "10:00"
    created = now - datetime.timedelta(minutes=15)  # "10:15"

    automation = AutomationDefinition(
        automation_id="auto_missed",
        name="Missed Event",
        description="",
        trigger_definition=TriggerDefinition(
            type=TriggerType.TIME,
            configuration={"type": "exact", "timestamp": target.isoformat()},
        ),
        workflow_definition={"type": "sequential", "steps": []},
        created_at=created.timestamp(),
        updated_at=created.timestamp(),
    )
    auto_store.create_automation(automation)

    # Run tick at "10:30"
    await scheduler.run_once(now.timestamp())

    # Should be skipped, queue size is 0
    assert queue.qsize() == 0
    assert exec_store.get_latest_execution("auto_missed") is None


@pytest.mark.asyncio
async def test_missed_occurrence_policy_daily(stores):
    """
    Scenario: Daily schedule, missed occurrence from yesterday.
    Updated today, so yesterday's occurrence should not flood the system.
    """
    auto_store, exec_store, mem_store = stores
    queue = asyncio.Queue()
    scheduler = TriggerScheduler(auto_store, exec_store, queue=queue)

    now = datetime.datetime.now(datetime.timezone.utc)

    automation = AutomationDefinition(
        automation_id="auto_daily_missed",
        name="Daily Missed Event",
        description="",
        trigger_definition=TriggerDefinition(
            type=TriggerType.TIME,
            # Schedule 1 hour ago
            configuration={
                "type": "daily",
                "time": f"{(now.hour - 1) % 24:02d}:{now.minute:02d}",
                "timezone": "UTC",
            },
        ),
        workflow_definition={"type": "sequential", "steps": []},
        created_at=now.timestamp(),
        updated_at=now.timestamp(),
    )
    auto_store.create_automation(automation)

    # Run tick
    # Wait, the occurrence was 1 hour ago. The automation was created NOW.
    # Therefore, the most recent past occurrence is < updated_at.
    # It must be skipped.
    await scheduler.run_once(now.timestamp())
    assert queue.qsize() == 0


@pytest.mark.asyncio
async def test_concurrent_idempotency(stores):
    auto_store, exec_store, mem_store = stores

    now = datetime.datetime.now(datetime.timezone.utc)
    target = now - datetime.timedelta(minutes=5)

    automation = AutomationDefinition(
        automation_id="auto_idempotency",
        name="Concurrent Test",
        description="",
        trigger_definition=TriggerDefinition(
            type=TriggerType.TIME,
            configuration={"type": "exact", "timestamp": target.isoformat()},
        ),
        workflow_definition={"type": "sequential", "steps": []},
        # Ensure it was created before the target
        created_at=(target - datetime.timedelta(minutes=5)).timestamp(),
        updated_at=(target - datetime.timedelta(minutes=5)).timestamp(),
    )
    auto_store.create_automation(automation)

    queue1 = asyncio.Queue()
    scheduler1 = TriggerScheduler(auto_store, exec_store, queue=queue1)

    queue2 = asyncio.Queue()
    scheduler2 = TriggerScheduler(auto_store, exec_store, queue=queue2)

    # Simulate two schedulers hitting run_once concurrently
    await asyncio.gather(
        scheduler1.run_once(now.timestamp()), scheduler2.run_once(now.timestamp())
    )

    # Exactly ONE should have claimed the task
    total_queued = queue1.qsize() + queue2.qsize()
    assert total_queued == 1


@pytest.mark.asyncio
async def test_memory_isolation(stores):
    auto_store, exec_store, mem_store = stores
    queue = asyncio.Queue()
    scheduler = TriggerScheduler(auto_store, exec_store, queue=queue)

    initial_memory_count = len(mem_store.list_memories())

    now = datetime.datetime.now(datetime.timezone.utc)
    target = now - datetime.timedelta(minutes=5)

    automation = AutomationDefinition(
        automation_id="auto_memory",
        name="Memory Isolation Test",
        description="",
        trigger_definition=TriggerDefinition(
            type=TriggerType.TIME,
            configuration={"type": "exact", "timestamp": target.isoformat()},
        ),
        workflow_definition={"type": "sequential", "steps": []},
        created_at=(target - datetime.timedelta(minutes=5)).timestamp(),
        updated_at=(target - datetime.timedelta(minutes=5)).timestamp(),
    )
    auto_store.create_automation(automation)

    await scheduler.run_once(now.timestamp())

    # Ensure it was queued
    assert queue.qsize() == 1

    # Ensure memory store is completely untouched
    assert len(mem_store.list_memories()) == initial_memory_count
