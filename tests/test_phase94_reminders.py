import json
from unittest.mock import MagicMock, patch

import pytest

from backend.tools.execution import ExecutionContext
from backend.tools.permissions import PermissionLevel
from backend.tools.reminders_mac import (
    CompleteReminderTool,
    CreateReminderTool,
    DeleteReminderTool,
    ListRemindersTool,
    UpdateReminderTool,
)


@pytest.fixture
def context_unconfirmed():
    return ExecutionContext(tool_call_id="call_123", is_confirmed=False)


@pytest.fixture
def context_confirmed():
    return ExecutionContext(tool_call_id="call_123", is_confirmed=True)


def test_list_reminders_permission():
    tool = ListRemindersTool()
    assert tool.permission == PermissionLevel.SAFE


def test_create_reminder_permission():
    tool = CreateReminderTool()
    assert tool.permission == PermissionLevel.CONFIRM_REQUIRED


@patch("backend.tools.reminders_mac.subprocess.run")
def test_list_reminders_success(mock_run, context_unconfirmed):
    mock_res = MagicMock()
    mock_res.returncode = 0
    mock_res.stdout = json.dumps([{"id": "1", "title": "Buy milk"}])
    mock_run.return_value = mock_res

    tool = ListRemindersTool()
    result = tool.execute(context_unconfirmed)
    assert len(result) == 1
    assert result[0]["title"] == "Buy milk"


@patch("backend.tools.reminders_mac.subprocess.run")
def test_create_reminder_success(mock_run, context_confirmed):
    mock_res = MagicMock()
    mock_res.returncode = 0
    mock_res.stdout = json.dumps(
        {"id": "123", "title": "Buy milk", "list": "Groceries"}
    )
    mock_run.return_value = mock_res

    tool = CreateReminderTool()
    result = tool.execute(context_confirmed, title="Buy milk", list_name="Groceries")
    assert result["id"] == "123"
    assert result["title"] == "Buy milk"


@patch("backend.tools.reminders_mac.subprocess.run")
def test_complete_reminder_success(mock_run, context_confirmed):
    mock_res = MagicMock()
    mock_res.returncode = 0
    mock_res.stdout = json.dumps({"completed": True, "id": "123"})
    mock_run.return_value = mock_res

    tool = CompleteReminderTool()
    result = tool.execute(context_confirmed, reminder_id="123")
    assert result["completed"] is True


@patch("backend.tools.reminders_mac.subprocess.run")
def test_update_reminder_success(mock_run, context_confirmed):
    mock_res = MagicMock()
    mock_res.returncode = 0
    mock_res.stdout = json.dumps({"id": "123", "title": "Buy eggs"})
    mock_run.return_value = mock_res

    tool = UpdateReminderTool()
    result = tool.execute(context_confirmed, reminder_id="123", title="Buy eggs")
    assert result["title"] == "Buy eggs"


@patch("backend.tools.reminders_mac.subprocess.run")
def test_delete_reminder_success(mock_run, context_confirmed):
    mock_res = MagicMock()
    mock_res.returncode = 0
    mock_res.stdout = json.dumps({"deleted": True, "id": "123"})
    mock_run.return_value = mock_res

    tool = DeleteReminderTool()
    result = tool.execute(context_confirmed, reminder_id="123")
    assert result["deleted"] is True
