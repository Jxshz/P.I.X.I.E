from unittest.mock import MagicMock, patch

import pytest

from backend.agent.core import AgentCore
from backend.tools.calendar_mac import (
    GetEventTool,
)
from backend.tools.execution import ActionExecutionError, ExecutionContext
from backend.tools.permissions import PermissionLevel


@pytest.fixture
def agent():
    return AgentCore()


@pytest.fixture
def context():
    ctx = MagicMock(spec=ExecutionContext)
    ctx.check_cancelled = MagicMock()
    return ctx


def test_get_event_tool_registration(agent):
    tool = agent.tool_registry.get_tool("get_event")
    assert tool is not None
    assert isinstance(tool, GetEventTool)


def test_get_event_tool_permission(agent):
    tool = agent.tool_registry.get_tool("get_event")
    assert tool.permission == PermissionLevel.SAFE


def test_get_event_requires_event_id(agent, context):
    tool = agent.tool_registry.get_tool("get_event")
    with pytest.raises(ActionExecutionError) as exc_info:
        tool.execute(context)
    assert exc_info.value.code == "missing_argument"


@patch("backend.tools.calendar_mac.subprocess.run")
def test_get_event_jxa_escaping(mock_run, agent, context):
    # Mock successful run with dummy JSON output
    mock_res = MagicMock()
    mock_res.returncode = 0
    mock_res.stdout = '{"id": "test-id", "title": "Test"}'
    mock_run.return_value = mock_res

    tool = agent.tool_registry.get_tool("get_event")
    malicious_id = 'my-id"); do_evil(); //'
    result = tool.execute(context, event_id=malicious_id)

    # Check that subprocess.run was called
    assert mock_run.called
    args = mock_run.call_args[0][0]
    script = args[4]

    # The JSON-encoded string should be escaped in the script
    import json

    expected_js_string = json.dumps(malicious_id)
    assert expected_js_string in script
    # It should not just drop the raw quotes in
    assert f"id: {expected_js_string}" in script


def test_create_event_timezone_validation(agent, context):
    tool = agent.tool_registry.get_tool("create_event")

    # Naive datetime
    with pytest.raises(ActionExecutionError) as exc_info:
        tool.execute(
            context,
            title="T",
            start_iso="2026-09-12T10:00:00",
            end_iso="2026-09-12T11:00:00",
        )
    assert exc_info.value.code == "invalid_datetime"
    assert "explicit timezone offset" in exc_info.value.message

    # Invalid ISO format
    with pytest.raises(ActionExecutionError) as exc_info:
        tool.execute(context, title="T", start_iso="invalid", end_iso="invalid")
    assert exc_info.value.code == "invalid_datetime"


@patch("backend.tools.calendar_mac.subprocess.run")
def test_create_event_valid_timezone(mock_run, agent, context):
    mock_res = MagicMock()
    mock_res.returncode = 0
    mock_res.stdout = '{"id": "new-id", "title": "T"}'
    mock_run.return_value = mock_res

    tool = agent.tool_registry.get_tool("create_event")

    # Should not raise exception
    tool.execute(
        context,
        title="T",
        start_iso="2026-09-12T10:00:00+02:00",
        end_iso="2026-09-12T11:00:00Z",
    )
    assert mock_run.called


def test_update_event_timezone_validation(agent, context):
    tool = agent.tool_registry.get_tool("update_event")

    # Naive datetime
    with pytest.raises(ActionExecutionError) as exc_info:
        tool.execute(context, event_id="123", start_iso="2026-09-12T10:00:00")
    assert exc_info.value.code == "invalid_datetime"
    assert "explicit timezone offset" in exc_info.value.message

    with pytest.raises(ActionExecutionError) as exc_info:
        tool.execute(context, event_id="123", end_iso="2026-09-12T10:00:00")
    assert exc_info.value.code == "invalid_datetime"
