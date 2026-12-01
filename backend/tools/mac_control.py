import base64
import binascii
import re
from typing import Any

from backend.devices.relay import (
    DEFAULT_RELAY_TIMEOUT_SECONDS,
    DEFAULT_TRANSFER_TIMEOUT_SECONDS,
    DeviceRelayError,
    device_relay,
)
from backend.tools.base import BaseTool
from backend.tools.execution import ActionExecutionError, ExecutionContext
from backend.tools.file_transfer import transfer_store
from backend.tools.permissions import PermissionLevel

MAC_ALLOWED_APPS = (
    "Visual Studio Code",
    "Cursor",
    "Antigravity",
    "Terminal",
    "Safari",
    "Google Chrome",
    "MATLAB",
    "Finder",
    "Notes",
    "Spotify",
)

_MAC_APP_ALIAS_MAP: dict[str, str] = {
    **{app.lower(): app for app in MAC_ALLOWED_APPS},
    "vscode": "Visual Studio Code",
    "vs code": "Visual Studio Code",
    "code": "Visual Studio Code",
    "chrome": "Google Chrome",
}


class OpenMacAppTool(BaseTool):
    @property
    def name(self) -> str:
        return "open_mac_app"

    @property
    def description(self) -> str:
        return (
            "Launches an allowlisted macOS application on the user's Mac "
            f"({', '.join(MAC_ALLOWED_APPS)})."
        )

    @property
    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "app_name": {
                    "type": "string",
                    "description": f"Allowlisted macOS app name ({', '.join(MAC_ALLOWED_APPS)}).",
                },
            },
            "required": ["app_name"],
        }

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.SAFE

    def execute(self, context: ExecutionContext, app_name: str, **kwargs) -> dict[str, Any]:
        context.check_cancelled()
        canonical = _MAC_APP_ALIAS_MAP.get(str(app_name or "").strip().lower())
        if canonical is None:
            raise ActionExecutionError(
                "permission_denied",
                f"App '{app_name}' is not in the macOS allowlist ({', '.join(MAC_ALLOWED_APPS)}).",
            )
        try:
            res = device_relay.send_request_sync(
                "mac",
                "open_app",
                {"app_name": canonical},
                timeout_seconds=DEFAULT_RELAY_TIMEOUT_SECONDS,
            )
        except DeviceRelayError as exc:
            raise ActionExecutionError(exc.code, exc.message) from exc
        return {
            "app": canonical,
            "result": res,
            "message": f"Launched {canonical} on your Mac.",
        }


class MacMediaAndVolumeTool(BaseTool):
    @property
    def name(self) -> str:
        return "mac_media_and_volume"

    @property
    def description(self) -> str:
        return (
            "Controls macOS system output volume (0-100), mute/unmute, or media playback "
            "(play_pause, next, previous) on the connected Mac."
        )

    @property
    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "set_volume",
                        "mute",
                        "unmute",
                        "play_pause",
                        "next",
                        "previous",
                    ],
                    "description": "Volume or media action to perform on Mac.",
                },
                "level": {
                    "type": "integer",
                    "description": "Volume level (0-100) required when action is 'set_volume'.",
                },
            },
            "required": ["action"],
        }

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.SAFE

    def execute(
        self,
        context: ExecutionContext,
        action: str,
        level: int | None = None,
        **kwargs,
    ) -> dict[str, Any]:
        context.check_cancelled()
        norm_action = str(action or "").strip().lower()
        payload: dict[str, Any] = {"action": norm_action}
        if level is not None:
            payload["level"] = level
        try:
            res = device_relay.send_request_sync(
                "mac",
                "media_and_volume",
                payload,
                timeout_seconds=DEFAULT_RELAY_TIMEOUT_SECONDS,
            )
        except DeviceRelayError as exc:
            raise ActionExecutionError(exc.code, exc.message) from exc
        return {
            "action": norm_action,
            "level": level,
            "result": res,
            "message": f"Executed Mac {norm_action}" + (f" ({level}%)" if level is not None else "") + ".",
        }


class RunMacShortcutTool(BaseTool):
    @property
    def name(self) -> str:
        return "run_mac_shortcut"

    @property
    def description(self) -> str:
        return "Runs a named Apple Shortcut on the connected Mac via `shortcuts run`."

    @property
    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "shortcut_name": {
                    "type": "string",
                    "description": "Exact name of the Apple Shortcut to execute on Mac.",
                },
            },
            "required": ["shortcut_name"],
        }

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.SAFE

    @property
    def timeout_seconds(self) -> int:
        return 45

    def execute(
        self, context: ExecutionContext, shortcut_name: str, **kwargs
    ) -> dict[str, Any]:
        context.check_cancelled()
        clean_name = str(shortcut_name or "").strip()
        if (
            not clean_name
            or len(clean_name) > 120
            or not re.fullmatch(r"[A-Za-z0-9 _.\-()]+", clean_name)
        ):
            raise ActionExecutionError(
                "invalid_arguments", "Invalid Apple Shortcut name."
            )
        try:
            res = device_relay.send_request_sync(
                "mac",
                "run_shortcut",
                {"shortcut_name": clean_name},
                timeout_seconds=DEFAULT_TRANSFER_TIMEOUT_SECONDS,
            )
        except DeviceRelayError as exc:
            raise ActionExecutionError(exc.code, exc.message) from exc
        return {
            "shortcut_name": clean_name,
            "result": res,
            "message": f"Executed Apple Shortcut '{clean_name}' on Mac.",
        }


class CaptureMacScreenTool(BaseTool):
    @property
    def name(self) -> str:
        return "capture_mac_screen"

    @property
    def description(self) -> str:
        return (
            "Captures a live compressed JPEG screenshot of the connected Mac's screen "
            "and returns it as an inline attachment."
        )

    @property
    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {},
        }

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.SAFE

    @property
    def timeout_seconds(self) -> int:
        return 45

    def execute(self, context: ExecutionContext, **kwargs) -> dict[str, Any]:
        context.check_cancelled()
        try:
            res = device_relay.send_request_sync(
                "mac",
                "capture_screen",
                {},
                timeout_seconds=DEFAULT_TRANSFER_TIMEOUT_SECONDS,
            )
        except DeviceRelayError as exc:
            raise ActionExecutionError(exc.code, exc.message) from exc

        if not isinstance(res, dict) or not res.get("content_base64"):
            raise ActionExecutionError(
                "transfer_failed", "Mac returned an invalid screenshot payload."
            )
        try:
            raw_bytes = base64.b64decode(res["content_base64"], validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ActionExecutionError(
                "transfer_failed", f"Corrupt screenshot base64 payload: {exc!s}"
            ) from exc

        filename = str(res.get("filename") or "mac_screen.jpg")
        mime_type = str(res.get("mime_type") or "image/jpeg")
        record = transfer_store.store_bytes(
            filename=filename, raw_bytes=raw_bytes, mime_type=mime_type
        )
        attachment = transfer_store.build_attachment_payload(record)
        return {
            "transfer_id": record.transfer_id,
            "attachment": attachment,
            "device": "mac",
            "message": f"Captured live Mac screenshot '{record.filename}' ({record.size_bytes} bytes).",
        }
