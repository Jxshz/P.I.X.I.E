import json
import time

import pytest

from backend.tools.base import BaseTool
from backend.tools.execution import (
    ActionExecutionError,
    ExecutionContext,
)
from backend.tools.permissions import PermissionLevel
from backend.tools.registry import ConfirmationRequiredException, ToolRegistry


class DummySafeTool(BaseTool):
    @property
    def name(self) -> str:
        return "dummy_safe"

    @property
    def description(self) -> str:
        return "Safe tool"

    @property
    def schema(self) -> dict:
        return {}

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.SAFE

    def execute(self, context: ExecutionContext, **kwargs):
        return "safe_result"


class DummyConfirmTool(BaseTool):
    @property
    def name(self) -> str:
        return "dummy_confirm"

    @property
    def description(self) -> str:
        return "Confirm tool"

    @property
    def schema(self) -> dict:
        return {}

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.CONFIRM_REQUIRED

    def execute(self, context: ExecutionContext, **kwargs):
        return "confirm_result"


class DummyTimeoutTool(BaseTool):
    @property
    def name(self) -> str:
        return "dummy_timeout"

    @property
    def description(self) -> str:
        return "Timeout tool"

    @property
    def schema(self) -> dict:
        return {}

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.SAFE

    @property
    def timeout_seconds(self) -> int:
        return 1

    def execute(self, context: ExecutionContext, **kwargs):
        time.sleep(1.5)
        return "should_not_reach"


class DummyCancelTool(BaseTool):
    @property
    def name(self) -> str:
        return "dummy_cancel"

    @property
    def description(self) -> str:
        return "Cancel tool"

    @property
    def schema(self) -> dict:
        return {}

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.SAFE

    @property
    def timeout_seconds(self) -> int:
        return 1

    def execute(self, context: ExecutionContext, **kwargs):
        time.sleep(1.5)
        context.check_cancelled()
        return "should_not_reach"


class DummyErrorTool(BaseTool):
    @property
    def name(self) -> str:
        return "dummy_error"

    @property
    def description(self) -> str:
        return "Error tool"

    @property
    def schema(self) -> dict:
        return {}

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.SAFE

    def execute(self, context: ExecutionContext, **kwargs):
        raise ActionExecutionError("custom_error", "Custom failure")


class DummyProhibitedTool(BaseTool):
    @property
    def name(self) -> str:
        return "dummy_prohibited"

    @property
    def description(self) -> str:
        return "Prohibited tool"

    @property
    def schema(self) -> dict:
        return {}

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.PROHIBITED

    def execute(self, context: ExecutionContext, **kwargs):
        return "should_not_reach"


@pytest.fixture
def registry():
    registry = ToolRegistry()
    registry.register(DummySafeTool())
    registry.register(DummyConfirmTool())
    registry.register(DummyTimeoutTool())
    registry.register(DummyCancelTool())
    registry.register(DummyErrorTool())
    registry.register(DummyProhibitedTool())
    return registry


def test_safe_execution(registry):
    res = registry.execute_tool("dummy_safe", "{}")
    data = json.loads(res)
    assert data["status"] == "success"
    assert data["data"] == "safe_result"


def test_structured_error(registry):
    res = registry.execute_tool("dummy_error", "{}")
    data = json.loads(res)
    assert data["status"] == "error"
    assert data["error"] == "custom_error"
    assert data["message"] == "Custom failure"


def test_prohibited_rejection(registry):
    res = registry.execute_tool("dummy_prohibited", "{}")
    data = json.loads(res)
    assert data["status"] == "error"
    assert data["error"] == "permission_denied"


def test_confirmation_required(registry):
    with pytest.raises(ConfirmationRequiredException):
        registry.execute_tool("dummy_confirm", "{}")


def test_confirmation_approved(registry):
    res = registry.execute_tool("dummy_confirm", "{}", is_confirmed=True)
    data = json.loads(res)
    assert data["status"] == "success"
    assert data["data"] == "confirm_result"


def test_timeout_handling(registry):
    res = registry.execute_tool("dummy_timeout", "{}")
    data = json.loads(res)
    assert data["status"] == "error"
    assert data["error"] == "timeout"
    assert "timeout" in data["message"]


def test_cancellation_behaviour(registry):
    res = registry.execute_tool("dummy_cancel", "{}")
    data = json.loads(res)
    assert data["status"] == "error"
    assert data["error"] == "timeout"


def test_session_id_propagation(registry):
    # Verify execution context creation with session_id
    class DummyContextTool(BaseTool):
        @property
        def name(self) -> str:
            return "dummy_context"

        @property
        def description(self) -> str:
            return "Context tool"

        @property
        def schema(self) -> dict:
            return {}

        @property
        def permission(self) -> PermissionLevel:
            return PermissionLevel.SAFE

        def execute(self, context: ExecutionContext, **kwargs):
            return {"session_id": context.session_id}

    registry.register(DummyContextTool())
    res = registry.execute_tool("dummy_context", "{}", session_id="test_sess_123")
    data = json.loads(res)
    assert data["status"] == "success"
    assert data["data"]["session_id"] == "test_sess_123"
