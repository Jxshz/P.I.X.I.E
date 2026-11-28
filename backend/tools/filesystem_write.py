import shutil
from typing import Any

from backend.tools.base import BaseTool
from backend.tools.execution import ActionExecutionError, ExecutionContext

# Reuse the strict capability boundary implemented in Phase 9.2
from backend.tools.filesystem_read import (
    execute_remote_storage_action,
    is_sensitive_path,
    resolve_and_validate_path,
    resolve_tool_target_device,
    validate_remote_path,
)
from backend.tools.permissions import PermissionLevel


class WriteFileTool(BaseTool):
    requires_storage_passcode = True
    MAX_FILE_SIZE = 500 * 1024  # 500 KB limit for safe text writing

    @property
    def name(self) -> str:
        return "write_file"

    @property
    def description(self) -> str:
        return "Writes text content to a file. Overwrites existing files. Requires user confirmation."

    @property
    def schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "The destination file path."},
                "content": {
                    "type": "string",
                    "description": "The text content to write.",
                },
                "target_device": {
                    "type": "string",
                    "description": "Optional target device ID or alias (e.g., 'mac', 's24', 's23u'). Omit for local server storage.",
                },
            },
            "required": ["path", "content"],
        }

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.CONFIRM_REQUIRED

    @property
    def timeout_seconds(self) -> int:
        return 10

    def execute(
        self, context: ExecutionContext, target_device: str | None = None, **kwargs
    ) -> Any:
        target_device = resolve_tool_target_device(target_device, kwargs)
        path_str = kwargs.get("path", "")
        content = kwargs.get("content", "")

        if len(content.encode("utf-8")) > self.MAX_FILE_SIZE:
            raise ActionExecutionError(
                "file_too_large",
                f"Content exceeds maximum write size of {self.MAX_FILE_SIZE} bytes.",
            )

        if target_device:
            clean_path = validate_remote_path(path_str)
            return execute_remote_storage_action(
                context,
                target_device,
                "write_file",
                {"path": clean_path, "content": content},
            )

        target = resolve_and_validate_path(path_str)

        if target.is_dir():
            raise ActionExecutionError(
                "is_directory", f"'{path_str}' is a directory, not a file."
            )

        try:
            # Create parent directories safely if they don't exist
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            return {
                "message": f"Successfully wrote {len(content)} characters to '{path_str}'"
            }
        except PermissionError:
            raise ActionExecutionError(
                "permission_denied", f"Permission denied writing to '{path_str}'."
            )
        except OSError as e:
            raise ActionExecutionError("os_error", f"Failed to write file: {e!s}")


class CreateDirectoryTool(BaseTool):
    requires_storage_passcode = True

    @property
    def name(self) -> str:
        return "create_directory"

    @property
    def description(self) -> str:
        return "Creates a new directory safely. Requires user confirmation."

    @property
    def schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "The directory path to create.",
                },
                "target_device": {
                    "type": "string",
                    "description": "Optional target device ID or alias (e.g., 'mac', 's24', 's23u'). Omit for local server storage.",
                },
            },
            "required": ["path"],
        }

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.CONFIRM_REQUIRED

    @property
    def timeout_seconds(self) -> int:
        return 5

    def execute(
        self, context: ExecutionContext, target_device: str | None = None, **kwargs
    ) -> Any:
        target_device = resolve_tool_target_device(target_device, kwargs)
        path_str = kwargs.get("path", "")
        if target_device:
            clean_path = validate_remote_path(path_str)
            return execute_remote_storage_action(
                context,
                target_device,
                "create_directory",
                {"path": clean_path},
            )
        target = resolve_and_validate_path(path_str)

        if target.exists():
            if target.is_dir():
                return {"message": f"Directory '{path_str}' already exists."}
            else:
                raise ActionExecutionError(
                    "already_exists", f"A file already exists at '{path_str}'."
                )

        try:
            target.mkdir(parents=True, exist_ok=True)
            return {"message": f"Successfully created directory '{path_str}'"}
        except PermissionError:
            raise ActionExecutionError(
                "permission_denied",
                f"Permission denied creating directory '{path_str}'.",
            )
        except OSError as e:
            raise ActionExecutionError("os_error", f"Failed to create directory: {e!s}")


class MoveFileTool(BaseTool):
    requires_storage_passcode = True

    @property
    def name(self) -> str:
        return "move_file"

    @property
    def description(self) -> str:
        return "Moves or renames a file or directory. Requires user confirmation."

    @property
    def schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "description": "The current path of the file or directory.",
                },
                "destination": {"type": "string", "description": "The target path."},
                "target_device": {
                    "type": "string",
                    "description": "Optional target device ID or alias (e.g., 'mac', 's24', 's23u'). Omit for local server storage.",
                },
            },
            "required": ["source", "destination"],
        }

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.CONFIRM_REQUIRED

    @property
    def timeout_seconds(self) -> int:
        return 10

    def execute(
        self, context: ExecutionContext, target_device: str | None = None, **kwargs
    ) -> Any:
        target_device = resolve_tool_target_device(target_device, kwargs)
        source_str = kwargs.get("source", "")
        dest_str = kwargs.get("destination", "")

        if target_device:
            clean_src = validate_remote_path(source_str)
            clean_dest = validate_remote_path(dest_str)
            return execute_remote_storage_action(
                context,
                target_device,
                "move_file",
                {"source": clean_src, "destination": clean_dest},
            )

        # Validate BOTH paths independently
        source_target = resolve_and_validate_path(source_str)
        dest_target = resolve_and_validate_path(dest_str)

        if not source_target.exists():
            raise ActionExecutionError(
                "not_found", f"Source '{source_str}' does not exist."
            )

        if dest_target.exists():
            raise ActionExecutionError(
                "already_exists",
                f"Destination '{dest_str}' already exists. Move cannot overwrite existing files.",
            )

        if source_target.is_dir():
            for child in source_target.rglob("*"):
                if is_sensitive_path(child):
                    raise ActionExecutionError(
                        "permission_denied",
                        "Source directory contains restricted sensitive files.",
                    )

        try:
            dest_target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source_target), str(dest_target))
            return {"message": f"Successfully moved '{source_str}' to '{dest_str}'"}
        except PermissionError:
            raise ActionExecutionError(
                "permission_denied", "Permission denied during move operation."
            )
        except OSError as e:
            raise ActionExecutionError("os_error", f"Failed to move file: {e!s}")


class DeleteFileTool(BaseTool):
    requires_storage_passcode = True

    @property
    def name(self) -> str:
        return "delete_file"

    @property
    def description(self) -> str:
        return "Deletes a file. Rejects directories. Requires user confirmation."

    @property
    def schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "The path to the file to delete.",
                },
                "target_device": {
                    "type": "string",
                    "description": "Optional target device ID or alias (e.g., 'mac', 's24', 's23u'). Omit for local server storage.",
                },
            },
            "required": ["path"],
        }

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.CONFIRM_REQUIRED

    @property
    def timeout_seconds(self) -> int:
        return 10

    def execute(
        self, context: ExecutionContext, target_device: str | None = None, **kwargs
    ) -> Any:
        target_device = resolve_tool_target_device(target_device, kwargs)
        path_str = kwargs.get("path", "")
        if target_device:
            clean_path = validate_remote_path(path_str)
            return execute_remote_storage_action(
                context,
                target_device,
                "delete_file",
                {"path": clean_path},
            )
        target = resolve_and_validate_path(path_str)

        if not target.exists():
            raise ActionExecutionError(
                "not_found", f"Path '{path_str}' does not exist."
            )

        if target.is_dir():
            raise ActionExecutionError(
                "is_directory",
                f"'{path_str}' is a directory. Recursive deletion is not allowed by policy.",
            )

        try:
            target.unlink()
            return {"message": f"Successfully deleted '{path_str}'"}
        except PermissionError:
            raise ActionExecutionError(
                "permission_denied", f"Permission denied deleting '{path_str}'."
            )
        except OSError as e:
            raise ActionExecutionError("os_error", f"Failed to delete file: {e!s}")
