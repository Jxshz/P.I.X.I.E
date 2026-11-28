import concurrent.futures
import json
import os
from typing import Any

from backend.audit.observer import AuditEventType, AuditObserver
from backend.devices.relay import (
    normalize_storage_device_id,
    should_default_to_mac_relay,
)
from backend.security.kill_switch import (
    is_killed,
    reset_kill_switch,
    trigger_kill_switch,
)
from backend.security.passcode import is_passcode_configured, verify_unlock_token
from backend.tools.base import BaseTool
from backend.tools.execution import (
    ActionExecutionError,
    ExecutionContext,
)
from backend.tools.permissions import PermissionLevel

__all__ = [
    "ConfirmationRequiredException",
    "StoragePasscodeRequiredException",
    "ToolExecutionError",
    "ToolRegistry",
    "is_killed",
    "reset_kill_switch",
    "trigger_kill_switch",
]


class ToolExecutionError(Exception):
    """Raised when a tool fails to execute safely."""


class StoragePasscodeRequiredException(Exception):
    """Raised when a storage tool requires an active storage passcode unlock token."""

    def __init__(self, tool_call_id: str, tool_name: str, arguments_json: str):
        self.tool_call_id = tool_call_id
        self.tool_name = tool_name
        self.arguments_json = arguments_json
        super().__init__(f"Storage passcode required for tool '{tool_name}'")


class ConfirmationRequiredException(Exception):
    """Raised when a tool requires explicit user confirmation before executing."""

    def __init__(self, tool_call_id: str, tool_name: str, arguments_json: str):
        self.tool_call_id = tool_call_id
        self.tool_name = tool_name
        self.arguments_json = arguments_json
        super().__init__(f"Confirmation required for tool '{tool_name}'")


class ToolRegistry:
    """
    Manages registration, validation, and safe execution of tools.
    Enforces the permission boundary.
    """

    def __init__(self):
        self._tools: dict[str, BaseTool] = {}
        # We read from environment variables to determine if confirmation is required
        self.require_confirmation = (
            os.getenv("REQUIRE_CONFIRMATION", "true").lower() == "true"
        )
        self.audit = AuditObserver()

    def close(self) -> None:
        """Releases registry resources such as audit SQLite connections."""
        if hasattr(self.audit, "close"):
            self.audit.close()

    def register(self, tool: BaseTool) -> None:
        """Register a new tool."""
        if not isinstance(tool, BaseTool):
            raise TypeError("Tool must inherit from BaseTool.")
        if tool.name in self._tools:
            raise ValueError(
                f"Registration failed: Tool '{tool.name}' is already registered."
            )
        self._tools[tool.name] = tool

    @staticmethod
    def _normalize_storage_device_args(tool: BaseTool, kwargs: dict[str, Any]) -> None:
        """
        Normalizes target_device / device_id on storage tools before execution,
        mapping Mac aliases, empty/None values, and Render container hostnames
        to 'mac' instead of falling back to srv-... container storage.
        """
        has_target = "target_device" in kwargs
        has_device_id = "device_id" in kwargs
        if has_target or has_device_id:
            raw_dev_id = kwargs.pop("device_id", None) if has_device_id else None
            raw = kwargs.get("target_device") if has_target else raw_dev_id
            kwargs["target_device"] = normalize_storage_device_id(raw)
        elif (
            getattr(tool, "requires_storage_passcode", False)
            and should_default_to_mac_relay()
        ):
            kwargs["target_device"] = "mac"

    def get_tool(self, name: str) -> BaseTool:
        """Retrieve a tool by name."""
        if name not in self._tools:
            raise KeyError(f"Tool '{name}' is not registered.")
        return self._tools[name]

    def get_all_tool_schemas(self) -> list[dict[str, Any]]:
        """Returns the OpenAI-compatible tool schemas for the LLM."""
        schemas = []
        for tool in self._tools.values():
            schemas.append(
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.schema,
                    },
                }
            )
        return schemas

    def execute_tool(
        self,
        name: str,
        arguments_json: str,
        tool_call_id: str = "test_call",
        is_confirmed: bool = False,
        session_id: str | None = None,
        audit_metadata: dict[str, Any] | None = None,
        storage_unlock_token: str | None = None,
    ) -> str:
        """
        Safely executes a tool by name.
        Catches exceptions and validates permissions.
        Returns the result as a structured JSON string suitable for passing back to the LLM.
        """
        plan_id = audit_metadata.get("plan_id") if audit_metadata else None
        step_id = audit_metadata.get("step_id") if audit_metadata else None

        if is_killed():
            self.audit.log(
                AuditEventType.FAILED,
                tool_name=name,
                plan_id=plan_id,
                step_id=step_id,
                correlation_id=tool_call_id,
                error_classification="kill_switch_active",
            )
            return json.dumps(
                {
                    "status": "error",
                    "error": "kill_switch_active",
                    "message": "Execution halted: Global emergency kill switch is active.",
                }
            )

        if not is_confirmed:
            self.audit.log(
                AuditEventType.REQUESTED,
                tool_name=name,
                plan_id=plan_id,
                step_id=step_id,
                correlation_id=tool_call_id,
            )

        try:
            tool = self.get_tool(name)
        except KeyError:
            self.audit.log(
                AuditEventType.FAILED,
                tool_name=name,
                plan_id=plan_id,
                step_id=step_id,
                correlation_id=tool_call_id,
                error_classification="not_found",
            )
            return json.dumps(
                {
                    "status": "error",
                    "error": "not_found",
                    "message": f"Tool '{name}' not found or not permitted.",
                }
            )

        # 1. Permission Check
        perm_level_str = (
            tool.permission.value
            if hasattr(tool.permission, "value")
            else str(tool.permission)
        )
        if not is_confirmed:
            self.audit.log(
                AuditEventType.PERMISSION_CHECKED,
                tool_name=name,
                permission_level=perm_level_str,
                plan_id=plan_id,
                step_id=step_id,
                correlation_id=tool_call_id,
            )

        if tool.permission in (PermissionLevel.SAFE, PermissionLevel.CONFIRM_REQUIRED):
            pass
        elif tool.permission == PermissionLevel.PRIVILEGED:
            self.audit.log(
                AuditEventType.FAILED,
                tool_name=name,
                plan_id=plan_id,
                step_id=step_id,
                correlation_id=tool_call_id,
                error_classification="permission_denied",
            )
            return json.dumps(
                {
                    "status": "error",
                    "error": "permission_denied",
                    "message": "Execution denied: Missing privileged access.",
                }
            )
        elif tool.permission == PermissionLevel.PROHIBITED:
            self.audit.log(
                AuditEventType.FAILED,
                tool_name=name,
                plan_id=plan_id,
                step_id=step_id,
                correlation_id=tool_call_id,
                error_classification="permission_denied",
            )
            return json.dumps(
                {
                    "status": "error",
                    "error": "permission_denied",
                    "message": "Execution denied: This tool is currently prohibited.",
                }
            )
        else:
            self.audit.log(
                AuditEventType.FAILED,
                tool_name=name,
                plan_id=plan_id,
                step_id=step_id,
                correlation_id=tool_call_id,
                error_classification="permission_denied",
            )
            return json.dumps(
                {
                    "status": "error",
                    "error": "permission_denied",
                    "message": "Execution denied: Unknown or invalid permission level.",
                }
            )

        # 1b. On-Demand Device Storage Passcode Gate
        if (
            getattr(tool, "requires_storage_passcode", False)
            and is_passcode_configured()
            and not verify_unlock_token(storage_unlock_token)
        ):
            self.audit.log(
                AuditEventType.CONFIRMATION_REQUIRED,
                tool_name=name,
                permission_level=perm_level_str,
                confirmation_status="storage_passcode_required",
                plan_id=plan_id,
                step_id=step_id,
                correlation_id=tool_call_id,
            )
            raise StoragePasscodeRequiredException(tool_call_id, name, arguments_json)

        # 1c. HITL Confirmation Gate
        if (
            tool.permission == PermissionLevel.CONFIRM_REQUIRED
            and self.require_confirmation
            and not is_confirmed
        ):
            self.audit.log(
                AuditEventType.CONFIRMATION_REQUIRED,
                tool_name=name,
                permission_level=perm_level_str,
                plan_id=plan_id,
                step_id=step_id,
                correlation_id=tool_call_id,
            )
            raise ConfirmationRequiredException(tool_call_id, name, arguments_json)

        # 2. Parse arguments
        try:
            kwargs = json.loads(arguments_json) if arguments_json else {}
        except json.JSONDecodeError:
            self.audit.log(
                AuditEventType.FAILED,
                tool_name=name,
                plan_id=plan_id,
                step_id=step_id,
                correlation_id=tool_call_id,
                error_classification="invalid_arguments",
            )
            return json.dumps(
                {
                    "status": "error",
                    "error": "invalid_arguments",
                    "message": "Invalid JSON arguments provided.",
                }
            )

        # 2b. Normalize target_device / device_id for file/storage tools
        if isinstance(kwargs, dict):
            self._normalize_storage_device_args(tool, kwargs)

        # 3. Execution Wrapper
        context = ExecutionContext(
            tool_call_id=tool_call_id,
            is_confirmed=is_confirmed,
            session_id=session_id,
            storage_unlock_token=storage_unlock_token,
        )

        timeout_sec = tool.timeout_seconds if hasattr(tool, "timeout_seconds") else 30
        if kwargs.get("target_device"):
            timeout_sec = max(timeout_sec, 32 if name == "grab_file" else 18)

        def _run():
            return tool.execute(context=context, **kwargs)

        self.audit.log(
            AuditEventType.STARTED,
            tool_name=name,
            plan_id=plan_id,
            step_id=step_id,
            correlation_id=tool_call_id,
        )
        import time

        start_time = time.time()

        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(_run)
                result = future.result(timeout=timeout_sec)
                duration = (time.time() - start_time) * 1000
                self.audit.log(
                    AuditEventType.SUCCEEDED,
                    tool_name=name,
                    plan_id=plan_id,
                    step_id=step_id,
                    correlation_id=tool_call_id,
                    duration_ms=duration,
                    execution_status="success",
                )
                return json.dumps({"status": "success", "data": result})
        except concurrent.futures.TimeoutError:
            context.cancel_event.set()  # Signal cancellation to tool
            duration = (time.time() - start_time) * 1000
            self.audit.log(
                AuditEventType.TIMED_OUT,
                tool_name=name,
                plan_id=plan_id,
                step_id=step_id,
                correlation_id=tool_call_id,
                duration_ms=duration,
                error_classification="timeout",
            )
            return json.dumps(
                {
                    "status": "error",
                    "error": "timeout",
                    "message": f"Tool execution exceeded {timeout_sec}s timeout.",
                }
            )
        except ActionExecutionError as e:
            duration = (time.time() - start_time) * 1000
            self.audit.log(
                AuditEventType.FAILED,
                tool_name=name,
                plan_id=plan_id,
                step_id=step_id,
                correlation_id=tool_call_id,
                duration_ms=duration,
                error_classification=e.code,
            )
            return json.dumps(
                {"status": "error", "error": e.code, "message": e.message}
            )
        except Exception as e:
            # Safe failure: catch everything and return as an error string
            duration = (time.time() - start_time) * 1000
            self.audit.log(
                AuditEventType.FAILED,
                tool_name=name,
                plan_id=plan_id,
                step_id=step_id,
                correlation_id=tool_call_id,
                duration_ms=duration,
                error_classification="internal_error",
            )
            return json.dumps(
                {
                    "status": "error",
                    "error": "internal_error",
                    "message": f"Tool execution failed: {e!s}",
                }
            )
