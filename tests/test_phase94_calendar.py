import json
from unittest.mock import MagicMock, patch

import pytest

from backend.tools.calendar_mac import (
    CreateEventTool,
    DeleteEventTool,
    ListEventsTool,
    UpdateEventTool,
)
from backend.tools.execution import ActionExecutionError, ExecutionContext
from backend.tools.permissions import PermissionLevel


@pytest.fixture
def context_unconfirmed():
    return ExecutionContext(tool_call_id="call_123", is_confirmed=False)


@pytest.fixture
def context_confirmed():
    return ExecutionContext(tool_call_id="call_123", is_confirmed=True)


def test_list_events_permission():
    tool = ListEventsTool()
    assert tool.permission == PermissionLevel.SAFE


def test_create_event_permission():
    tool = CreateEventTool()
    assert tool.permission == PermissionLevel.CONFIRM_REQUIRED


@patch("backend.tools.calendar_mac.subprocess.run")
def test_list_events_success(mock_run, context_unconfirmed):
    mock_res = MagicMock()
    mock_res.returncode = 0
    mock_res.stdout = json.dumps([{"id": "1", "title": "Meeting"}])
    mock_run.return_value = mock_res

    tool = ListEventsTool()
    result = tool.execute(context_unconfirmed, days_ahead=2)
    assert len(result) == 1
    assert result[0]["title"] == "Meeting"
    mock_run.assert_called_once()


@patch("backend.tools.calendar_mac.subprocess.run")
def test_create_event_success(mock_run, context_confirmed):
    mock_res = MagicMock()
    mock_res.returncode = 0
    mock_res.stdout = json.dumps(
        {"id": "123", "title": "Lunch", "start": "2024-05-15T12:00:00Z"}
    )
    mock_run.return_value = mock_res

    tool = CreateEventTool()
    result = tool.execute(
        context_confirmed,
        title="Lunch",
        start_iso="2024-05-15T12:00:00Z",
        end_iso="2024-05-15T13:00:00Z",
    )
    assert result["id"] == "123"
    assert result["title"] == "Lunch"


@patch("backend.tools.calendar_mac.subprocess.run")
def test_update_event_success(mock_run, context_confirmed):
    mock_res = MagicMock()
    mock_res.returncode = 0
    mock_res.stdout = json.dumps({"id": "123", "title": "Late Lunch"})
    mock_run.return_value = mock_res

    tool = UpdateEventTool()
    result = tool.execute(context_confirmed, event_id="123", title="Late Lunch")
    assert result["title"] == "Late Lunch"


@patch("backend.tools.calendar_mac.subprocess.run")
def test_delete_event_success(mock_run, context_confirmed):
    mock_res = MagicMock()
    mock_res.returncode = 0
    mock_res.stdout = json.dumps({"deleted": True, "id": "123"})
    mock_run.return_value = mock_res

    tool = DeleteEventTool()
    result = tool.execute(context_confirmed, event_id="123")
    assert result["deleted"] is True


@patch("backend.tools.calendar_mac.subprocess.run")
def test_jxa_error_handling(mock_run, context_confirmed):
    mock_res = MagicMock()
    mock_res.returncode = 0
    mock_res.stdout = json.dumps({"error": "Event not found with ID 123"})
    mock_run.return_value = mock_res

    tool = DeleteEventTool()
    with pytest.raises(ActionExecutionError) as exc:
        tool.execute(context_confirmed, event_id="123")
    assert exc.value.code == "calendar_error"
    assert "Event not found" in exc.value.message


def test_create_event_missing_args(context_confirmed):
    tool = CreateEventTool()
    with pytest.raises(ActionExecutionError) as exc:
        tool.execute(context_confirmed, title="Only Title")
    assert exc.value.code == "missing_arguments"
