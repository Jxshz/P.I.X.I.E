import pytest

from backend.automation.manager import AutomationManager, AutomationValidationError
from backend.automation.models import (
    AutomationDefinition,
    TriggerDefinition,
    TriggerType,
)
from backend.storage.automation_store import AutomationStore
from backend.tools.registry import ToolRegistry


@pytest.fixture
def memory_db_path():
    return ":memory:"


@pytest.fixture
def store(memory_db_path):
    store = AutomationStore(memory_db_path)
    yield store
    store.close()


from backend.tools.base import BaseTool
from backend.tools.permissions import PermissionLevel


@pytest.fixture
def registry():
    registry = ToolRegistry()

    class MockTool(BaseTool):
        name = "ReadCalendarEventsTool"
        description = "Mock tool"
        schema = {}
        permission = PermissionLevel.SAFE

        def execute(self, *args, **kwargs):
            return {}

    registry.register(MockTool())
    return registry


@pytest.fixture
def manager(store, registry):
    return AutomationManager(store, registry)


def test_create_and_get_automation(manager):
    trigger = TriggerDefinition(
        type=TriggerType.TIME,
        configuration={"type": "daily", "time": "09:00", "timezone": "UTC"},
    )
    workflow = {
        "steps": [
            {
                "step_id": "step_1",
                "tool_name": "ReadCalendarEventsTool",
                "arguments": {
                    "time_min_iso": "2026-01-01T00:00:00Z",
                    "time_max_iso": "2026-01-02T00:00:00Z",
                },
                "dependencies": [],
            }
        ]
    }
    definition = AutomationDefinition(
        automation_id="test-1",
        name="Test Auto",
        description="A test automation",
        trigger_definition=trigger,
        workflow_definition=workflow,
        authorization_metadata={"requires_confirmation": True},
    )

    created = manager.create_automation(definition)
    assert created.automation_id == "test-1"

    fetched = manager.get_automation("test-1")
    assert fetched is not None
    assert fetched.name == "Test Auto"
    assert fetched.trigger_definition.type == TriggerType.TIME
    assert (
        fetched.workflow_definition["steps"][0]["tool_name"] == "ReadCalendarEventsTool"
    )


def test_invalid_trigger_validation(manager):
    trigger = TriggerDefinition(
        type=TriggerType.TIME, configuration={}
    )  # Missing 'schedule'
    workflow = {
        "steps": [
            {
                "step_id": "step_1",
                "tool_name": "ReadCalendarEventsTool",
                "arguments": {},
                "dependencies": [],
            }
        ]
    }
    definition = AutomationDefinition(
        automation_id="test-2",
        name="Test Auto",
        description="",
        trigger_definition=trigger,
        workflow_definition=workflow,
    )
    with pytest.raises(
        AutomationValidationError, match="TIME trigger requires a 'type' field."
    ):
        manager.create_automation(definition)


def test_invalid_workflow_validation(manager):
    # Workflow validation should fail for an unknown tool
    trigger = TriggerDefinition(
        type=TriggerType.TIME,
        configuration={"type": "daily", "time": "09:00", "timezone": "UTC"},
    )
    workflow = {
        "steps": [
            {
                "step_id": "step_1",
                "tool_name": "NonExistentTool",
                "arguments": {},
                "dependencies": [],
            }
        ]
    }
    definition = AutomationDefinition(
        automation_id="test-3",
        name="Test Auto",
        description="",
        trigger_definition=trigger,
        workflow_definition=workflow,
    )

    with pytest.raises(
        AutomationValidationError,
        match="Workflow validation failed: Unknown tool 'NonExistentTool' in step 'step_1'",
    ):
        manager.create_automation(definition)


def test_update_and_delete(manager):
    trigger = TriggerDefinition(
        type=TriggerType.TIME,
        configuration={"type": "daily", "time": "09:00", "timezone": "UTC"},
    )
    workflow = {
        "steps": [
            {
                "step_id": "step_1",
                "tool_name": "ReadCalendarEventsTool",
                "arguments": {},
                "dependencies": [],
            }
        ]
    }
    definition = AutomationDefinition(
        automation_id="test-4",
        name="Test Auto",
        description="",
        trigger_definition=trigger,
        workflow_definition=workflow,
    )
    manager.create_automation(definition)

    definition.name = "Updated Auto"
    manager.update_automation(definition)

    fetched = manager.get_automation("test-4")
    assert fetched.name == "Updated Auto"

    assert manager.delete_automation("test-4") is True
    assert manager.get_automation("test-4") is None


def test_enable_disable(manager):
    trigger = TriggerDefinition(
        type=TriggerType.TIME,
        configuration={"type": "daily", "time": "09:00", "timezone": "UTC"},
    )
    workflow = {
        "steps": [
            {
                "step_id": "step_1",
                "tool_name": "ReadCalendarEventsTool",
                "arguments": {},
                "dependencies": [],
            }
        ]
    }
    definition = AutomationDefinition(
        automation_id="test-5",
        name="Test Auto",
        description="",
        trigger_definition=trigger,
        workflow_definition=workflow,
        enabled=True,
    )
    manager.create_automation(definition)

    assert manager.disable_automation("test-5") is True
    assert manager.get_automation("test-5").enabled is False

    assert manager.enable_automation("test-5") is True
    assert manager.get_automation("test-5").enabled is True


def test_isolation_from_memory(store):
    # Ensure tables in automations.db do not include 'memory' or 'messages'
    conn = store._get_connection()
    cursor = conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    tables = [row[0] for row in cursor.fetchall()]
    assert "automations" in tables
    assert "messages" not in tables
    assert "memories" not in tables


def test_oversized_definition(manager):
    trigger = TriggerDefinition(
        type=TriggerType.TIME,
        configuration={"type": "daily", "time": "09:00", "timezone": "UTC"},
    )

    # Create an artificially large workflow
    workflow = {
        "steps": [
            {
                "step_id": "step_1",
                "tool_name": "ReadCalendarEventsTool",
                "arguments": {},
                "dependencies": [],
            }
        ]
    }
    for i in range(15):
        workflow["steps"].append(
            {
                "step_id": f"step_{i}",
                "tool_name": "ReadCalendarEventsTool",
                "arguments": {
                    "time_min_iso": "2026-01-01T00:00:00Z" * 1000
                },  # Inflate size
                "dependencies": [],
            }
        )

    definition = AutomationDefinition(
        automation_id="test-size",
        name="Huge Auto",
        description="",
        trigger_definition=trigger,
        workflow_definition=workflow,
    )

    with pytest.raises(AutomationValidationError, match="too large"):
        manager.create_automation(definition)
