import pytest

from backend.automation.models import ExecutionStatus
from backend.storage.execution_store import ExecutionAlreadyExistsError, ExecutionStore


@pytest.fixture
def execution_store():
    # Use an in-memory database for testing
    store = ExecutionStore(db_path=":memory:")
    yield store
    store.close()


def test_record_execution(execution_store: ExecutionStore):
    record = execution_store.record_execution(
        automation_id="auto-123",
        occurrence_id="2026-09-12T10:00:00",
        status=ExecutionStatus.PENDING,
    )

    assert record.automation_id == "auto-123"
    assert record.occurrence_id == "2026-09-12T10:00:00"
    assert record.status == ExecutionStatus.PENDING
    assert record.started_at > 0
    assert record.completed_at is None
    assert record.error_message is None

    # Retrieve from DB
    fetched = execution_store.get_execution("auto-123", "2026-09-12T10:00:00")
    assert fetched is not None
    assert fetched.status == ExecutionStatus.PENDING


def test_idempotency_duplicate_prevention(execution_store: ExecutionStore):
    execution_store.record_execution(
        automation_id="auto-456",
        occurrence_id="event-abc",
        status=ExecutionStatus.RUNNING,
    )

    with pytest.raises(ExecutionAlreadyExistsError):
        execution_store.record_execution(
            automation_id="auto-456",
            occurrence_id="event-abc",
            status=ExecutionStatus.PENDING,
        )


def test_update_execution_status(execution_store: ExecutionStore):
    execution_store.record_execution(
        automation_id="auto-789",
        occurrence_id="occ-1",
        status=ExecutionStatus.RUNNING,
    )

    # Update to WAITING_CONFIRMATION (non-terminal)
    updated = execution_store.update_execution_status(
        automation_id="auto-789",
        occurrence_id="occ-1",
        status=ExecutionStatus.WAITING_CONFIRMATION,
    )
    assert updated is not None
    assert updated.status == ExecutionStatus.WAITING_CONFIRMATION
    assert updated.completed_at is None

    # Update to FAILED (terminal)
    updated_failed = execution_store.update_execution_status(
        automation_id="auto-789",
        occurrence_id="occ-1",
        status=ExecutionStatus.FAILED,
        error_message="Test error",
    )
    assert updated_failed is not None
    assert updated_failed.status == ExecutionStatus.FAILED
    assert updated_failed.completed_at is not None
    assert updated_failed.error_message == "Test error"


def test_get_latest_execution(execution_store: ExecutionStore):
    execution_store.record_execution(
        automation_id="auto-latest",
        occurrence_id="occ-old",
        status=ExecutionStatus.COMPLETED,
    )

    # Ensure some time passes for sorting
    import time

    time.sleep(0.01)

    execution_store.record_execution(
        automation_id="auto-latest",
        occurrence_id="occ-new",
        status=ExecutionStatus.RUNNING,
    )

    latest = execution_store.get_latest_execution("auto-latest")
    assert latest is not None
    assert latest.occurrence_id == "occ-new"
    assert latest.status == ExecutionStatus.RUNNING


def test_get_nonexistent_execution(execution_store: ExecutionStore):
    assert execution_store.get_execution("missing", "missing") is None
    assert execution_store.get_latest_execution("missing") is None
