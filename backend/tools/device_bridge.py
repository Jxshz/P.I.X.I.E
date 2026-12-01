import base64
import hashlib
import math
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from backend.devices.relay import (
    DEFAULT_RELAY_TIMEOUT_SECONDS,
    DEFAULT_TRANSFER_TIMEOUT_SECONDS,
    DeviceRelayError,
    device_relay,
    normalize_remote_storage_path,
    normalize_storage_device_id,
)
from backend.tools.base import BaseTool
from backend.tools.execution import ActionExecutionError, ExecutionContext
from backend.tools.filesystem_read import (
    _normalize_local_path,
    execute_remote_storage_action,
    resolve_and_validate_path,
    validate_remote_path,
)
from backend.tools.permissions import PermissionLevel

CHUNK_SIZE_BYTES = 256 * 1024
MAX_CHUNKED_TRANSFER_BYTES = 100 * 1024 * 1024


def _validate_http_url(raw_url: Any) -> str:
    url = str(raw_url or "").strip()
    if not url or len(url) > 2048:
        raise ActionExecutionError(
            "invalid_arguments", "A valid http:// or https:// URL is required."
        )
    parsed = urlparse(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ActionExecutionError(
            "invalid_arguments", "Only http:// and https:// URLs are permitted."
        )
    return url


def _build_chunk_init_payload(
    filename: str,
    total_size: int,
    sha256_hex: str,
    destination_dir: str = "Downloads",
    chunk_size: int = CHUNK_SIZE_BYTES,
) -> dict[str, Any]:
    safe_name = Path(str(filename or "media.bin")).name
    if not safe_name or safe_name in (".", ".."):
        raise ActionExecutionError("invalid_arguments", "Invalid filename for transfer.")
    if total_size > MAX_CHUNKED_TRANSFER_BYTES:
        raise ActionExecutionError(
            "file_too_large",
            f"File exceeds {MAX_CHUNKED_TRANSFER_BYTES // (1024 * 1024)} MB chunked transfer limit.",
        )
    norm_dest = normalize_remote_storage_path(destination_dir or "Downloads")
    if ".." in Path(norm_dest.replace("\\", "/")).parts:
        raise ActionExecutionError("permission_denied", "Invalid destination directory.")
    total_chunks = max(1, math.ceil(total_size / chunk_size)) if total_size > 0 else 0
    return {
        "filename": safe_name,
        "destination_dir": norm_dest,
        "total_size": total_size,
        "total_chunks": total_chunks,
        "chunk_size": chunk_size,
        "sha256": sha256_hex,
    }


async def async_relay_bytes_chunked(
    target_device: str,
    filename: str,
    raw_bytes: bytes,
    *,
    destination_dir: str = "Downloads",
    chunk_size: int = CHUNK_SIZE_BYTES,
    timeout_seconds: float = DEFAULT_TRANSFER_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Transfers raw bytes to a connected device worker in 256KB SHA-256 verified chunks."""
    norm_device = normalize_storage_device_id(target_device)
    total_size = len(raw_bytes)
    file_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    init_payload = _build_chunk_init_payload(
        filename=filename,
        total_size=total_size,
        sha256_hex=file_sha256,
        destination_dir=destination_dir,
        chunk_size=chunk_size,
    )
    init_res = await device_relay.send_request(
        norm_device,
        "write_chunk_init",
        init_payload,
        timeout_seconds=timeout_seconds,
    )
    transfer_id = init_res["transfer_id"]
    total_chunks = init_payload["total_chunks"]
    for idx in range(total_chunks):
        chunk = raw_bytes[idx * chunk_size : (idx + 1) * chunk_size]
        await device_relay.send_request(
            norm_device,
            "write_chunk_part",
            {
                "transfer_id": transfer_id,
                "chunk_index": idx,
                "chunk_sha256": hashlib.sha256(chunk).hexdigest(),
                "content_base64": base64.b64encode(chunk).decode("ascii"),
            },
            timeout_seconds=timeout_seconds,
        )

    commit_res = await device_relay.send_request(
        norm_device,
        "write_chunk_commit",
        {"transfer_id": transfer_id},
        timeout_seconds=timeout_seconds,
    )
    return {
        "device": norm_device,
        "chunks": total_chunks,
        "chunk_size": chunk_size,
        **(commit_res if isinstance(commit_res, dict) else {}),
    }


def relay_bytes_chunked_sync(
    context: ExecutionContext | None,
    target_device: str,
    filename: str,
    raw_bytes: bytes,
    *,
    destination_dir: str = "Downloads",
    chunk_size: int = CHUNK_SIZE_BYTES,
    timeout_seconds: float = DEFAULT_TRANSFER_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Synchronous 256KB SHA-256 verified chunked relay for tool execution threads."""
    norm_device = normalize_storage_device_id(target_device)
    total_size = len(raw_bytes)
    file_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    init_payload = _build_chunk_init_payload(
        filename=filename,
        total_size=total_size,
        sha256_hex=file_sha256,
        destination_dir=destination_dir,
        chunk_size=chunk_size,
    )

    def _call(action: str, payload: dict[str, Any]) -> Any:
        if context is not None:
            return execute_remote_storage_action(
                context, norm_device, action, payload, timeout_seconds=timeout_seconds
            )
        try:
            return device_relay.send_request_sync(
                norm_device, action, payload, timeout_seconds=timeout_seconds
            )
        except DeviceRelayError as exc:
            raise ActionExecutionError(exc.code, exc.message) from exc

    init_res = _call("write_chunk_init", init_payload)
    transfer_id = init_res["transfer_id"]
    total_chunks = init_payload["total_chunks"]
    for idx in range(total_chunks):
        chunk = raw_bytes[idx * chunk_size : (idx + 1) * chunk_size]
        _call(
            "write_chunk_part",
            {
                "transfer_id": transfer_id,
                "chunk_index": idx,
                "chunk_sha256": hashlib.sha256(chunk).hexdigest(),
                "content_base64": base64.b64encode(chunk).decode("ascii"),
            },
        )

    commit_res = _call("write_chunk_commit", {"transfer_id": transfer_id})
    return {
        "device": norm_device,
        "chunks": total_chunks,
        "chunk_size": chunk_size,
        **(commit_res if isinstance(commit_res, dict) else {}),
    }


class PushLinkTool(BaseTool):
    @property
    def name(self) -> str:
        return "push_link"

    @property
    def description(self) -> str:
        return "Opens an http/https URL in the default browser of a connected device ('mac', 's23u', or 's24')."

    @property
    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "target_device": {
                    "type": "string",
                    "description": "Target device ID or alias (e.g. 'mac', 's23u', 's24'). Defaults to 'mac'.",
                },
                "url": {
                    "type": "string",
                    "description": "The http:// or https:// URL to open on the target device.",
                },
            },
            "required": ["url"],
        }

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.SAFE

    def execute(
        self,
        context: ExecutionContext,
        url: str,
        target_device: str | None = "mac",
        **kwargs,
    ) -> dict[str, Any]:
        context.check_cancelled()
        norm_device = normalize_storage_device_id(
            target_device or kwargs.get("device_id") or "mac"
        )
        clean_url = _validate_http_url(url)
        try:
            res = device_relay.send_request_sync(
                norm_device,
                "push_link",
                {"url": clean_url},
                timeout_seconds=DEFAULT_RELAY_TIMEOUT_SECONDS,
            )
        except DeviceRelayError as exc:
            raise ActionExecutionError(exc.code, exc.message) from exc
        return {
            "device": norm_device,
            "url": clean_url,
            "result": res,
            "message": f"Opened '{clean_url}' on {norm_device}.",
        }


class SyncClipboardTool(BaseTool):
    @property
    def name(self) -> str:
        return "sync_clipboard"

    @property
    def description(self) -> str:
        return (
            "Reads or writes clipboard text across connected devices ('mac', 's23u', 's24'). "
            "Omit 'text' to read the target device's clipboard, provide 'text' to write to it, "
            "or pass 'source_device' and 'target_device' to copy clipboard between devices."
        )

    @property
    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "target_device": {
                    "type": "string",
                    "description": "Target device ID or alias ('mac', 's23u', 's24'). Defaults to 'mac'.",
                },
                "text": {
                    "type": "string",
                    "description": "Optional text to copy into the target device's clipboard. Omit to read.",
                },
                "source_device": {
                    "type": "string",
                    "description": "Optional source device to read clipboard from before pushing to target_device.",
                },
            },
        }

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.SAFE

    def execute(
        self,
        context: ExecutionContext,
        target_device: str | None = "mac",
        text: str | None = None,
        source_device: str | None = None,
        **kwargs,
    ) -> dict[str, Any]:
        context.check_cancelled()
        norm_target = normalize_storage_device_id(
            target_device or kwargs.get("device_id") or "mac"
        )

        if source_device:
            norm_source = normalize_storage_device_id(source_device)
            try:
                read_res = device_relay.send_request_sync(
                    norm_source,
                    "sync_clipboard",
                    {"text": None},
                    timeout_seconds=DEFAULT_RELAY_TIMEOUT_SECONDS,
                )
            except DeviceRelayError as exc:
                raise ActionExecutionError(exc.code, exc.message) from exc
            copied_text = str(
                read_res.get("text", "") if isinstance(read_res, dict) else ""
            )
            try:
                write_res = device_relay.send_request_sync(
                    norm_target,
                    "sync_clipboard",
                    {"text": copied_text},
                    timeout_seconds=DEFAULT_RELAY_TIMEOUT_SECONDS,
                )
            except DeviceRelayError as exc:
                raise ActionExecutionError(exc.code, exc.message) from exc
            return {
                "mode": "bridge",
                "source_device": norm_source,
                "target_device": norm_target,
                "text": copied_text,
                "result": write_res,
                "message": f"Copied clipboard ({len(copied_text)} chars) from {norm_source} to {norm_target}.",
            }

        payload = {"text": str(text) if text is not None else None}
        try:
            res = device_relay.send_request_sync(
                norm_target,
                "sync_clipboard",
                payload,
                timeout_seconds=DEFAULT_RELAY_TIMEOUT_SECONDS,
            )
        except DeviceRelayError as exc:
            raise ActionExecutionError(exc.code, exc.message) from exc

        if text is None:
            clip_text = str(res.get("text", "") if isinstance(res, dict) else "")
            return {
                "mode": "read",
                "device": norm_target,
                "text": clip_text,
                "message": clip_text if clip_text else f"Clipboard on {norm_target} is empty.",
            }

        return {
            "mode": "write",
            "device": norm_target,
            "length": len(str(text)),
            "result": res,
            "message": f"Copied {len(str(text))} characters to {norm_target} clipboard.",
        }


class SendMediaChunkedTool(BaseTool):
    requires_storage_passcode = True

    @property
    def name(self) -> str:
        return "send_media_chunked"

    @property
    def description(self) -> str:
        return (
            "Transfers photos, videos, and documents reliably to a target device in 256KB "
            "SHA-256 verified chunks without WebSocket frame size errors."
        )

    @property
    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "target_device": {
                    "type": "string",
                    "description": "Destination device ID or alias ('mac', 's23u', 's24').",
                },
                "file_path": {
                    "type": "string",
                    "description": "Path to the photo, video, or document to transfer.",
                },
                "source_device": {
                    "type": "string",
                    "description": "Optional source device to stream chunks from (e.g., 's24', 's23u', 'mac'). Omit for local server file.",
                },
                "destination_dir": {
                    "type": "string",
                    "description": "Destination directory on target device. Defaults to 'Downloads'.",
                },
            },
            "required": ["target_device", "file_path"],
        }

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.SAFE

    @property
    def timeout_seconds(self) -> int:
        return 120

    def execute(
        self,
        context: ExecutionContext,
        target_device: str,
        file_path: str,
        source_device: str | None = None,
        destination_dir: str = "Downloads",
        **kwargs,
    ) -> dict[str, Any]:
        context.check_cancelled()
        norm_target = normalize_storage_device_id(target_device)

        if source_device:
            norm_source = normalize_storage_device_id(source_device)
            clean_src = validate_remote_path(file_path)
            meta = execute_remote_storage_action(
                context,
                norm_source,
                "read_chunk_init",
                {"path": clean_src, "chunk_size": CHUNK_SIZE_BYTES},
                timeout_seconds=DEFAULT_TRANSFER_TIMEOUT_SECONDS,
            )
            filename = str(meta["filename"])
            total_size = int(meta["size_bytes"])
            total_chunks = int(meta["total_chunks"])
            chunk_size = int(meta["chunk_size"])
            expected_sha = str(meta["sha256"])

            init_payload = _build_chunk_init_payload(
                filename=filename,
                total_size=total_size,
                sha256_hex=expected_sha,
                destination_dir=destination_dir,
                chunk_size=chunk_size,
            )
            init_res = execute_remote_storage_action(
                context,
                norm_target,
                "write_chunk_init",
                init_payload,
                timeout_seconds=DEFAULT_TRANSFER_TIMEOUT_SECONDS,
            )
            transfer_id = init_res["transfer_id"]
            for idx in range(total_chunks):
                part = execute_remote_storage_action(
                    context,
                    norm_source,
                    "read_chunk_part",
                    {
                        "path": meta["path"],
                        "chunk_index": idx,
                        "chunk_size": chunk_size,
                    },
                    timeout_seconds=DEFAULT_TRANSFER_TIMEOUT_SECONDS,
                )
                execute_remote_storage_action(
                    context,
                    norm_target,
                    "write_chunk_part",
                    {
                        "transfer_id": transfer_id,
                        "chunk_index": idx,
                        "chunk_sha256": part.get("chunk_sha256"),
                        "content_base64": part["content_base64"],
                    },
                    timeout_seconds=DEFAULT_TRANSFER_TIMEOUT_SECONDS,
                )
            commit_res = execute_remote_storage_action(
                context,
                norm_target,
                "write_chunk_commit",
                {"transfer_id": transfer_id},
                timeout_seconds=DEFAULT_TRANSFER_TIMEOUT_SECONDS,
            )
            return {
                "source_device": norm_source,
                "target_device": norm_target,
                "chunks": total_chunks,
                "chunk_size": chunk_size,
                **(commit_res if isinstance(commit_res, dict) else {}),
                "message": f"Transferred '{filename}' ({total_size} bytes) from {norm_source} to {norm_target} in {total_chunks} verified chunks.",
            }

        # Local server file path
        local_rel = _normalize_local_path(file_path)
        target_file = resolve_and_validate_path(local_rel)
        if not target_file.exists():
            raise ActionExecutionError("not_found", f"File '{file_path}' does not exist.")
        if not target_file.is_file():
            raise ActionExecutionError("not_a_file", f"'{file_path}' is not a file.")

        file_size = target_file.stat().st_size
        if file_size > MAX_CHUNKED_TRANSFER_BYTES:
            raise ActionExecutionError(
                "file_too_large",
                f"File '{file_path}' exceeds {MAX_CHUNKED_TRANSFER_BYTES // (1024 * 1024)} MB limit.",
            )

        hasher = hashlib.sha256()
        with open(target_file, "rb") as f:
            while True:
                buf = f.read(65536)
                if not buf:
                    break
                hasher.update(buf)
        expected_sha = hasher.hexdigest()

        init_payload = _build_chunk_init_payload(
            filename=target_file.name,
            total_size=file_size,
            sha256_hex=expected_sha,
            destination_dir=destination_dir,
            chunk_size=CHUNK_SIZE_BYTES,
        )
        init_res = execute_remote_storage_action(
            context,
            norm_target,
            "write_chunk_init",
            init_payload,
            timeout_seconds=DEFAULT_TRANSFER_TIMEOUT_SECONDS,
        )
        transfer_id = init_res["transfer_id"]
        total_chunks = init_payload["total_chunks"]

        with open(target_file, "rb") as f:
            for idx in range(total_chunks):
                chunk = f.read(CHUNK_SIZE_BYTES)
                execute_remote_storage_action(
                    context,
                    norm_target,
                    "write_chunk_part",
                    {
                        "transfer_id": transfer_id,
                        "chunk_index": idx,
                        "chunk_sha256": hashlib.sha256(chunk).hexdigest(),
                        "content_base64": base64.b64encode(chunk).decode("ascii"),
                    },
                    timeout_seconds=DEFAULT_TRANSFER_TIMEOUT_SECONDS,
                )

        commit_res = execute_remote_storage_action(
            context,
            norm_target,
            "write_chunk_commit",
            {"transfer_id": transfer_id},
            timeout_seconds=DEFAULT_TRANSFER_TIMEOUT_SECONDS,
        )
        return {
            "target_device": norm_target,
            "chunks": total_chunks,
            "chunk_size": CHUNK_SIZE_BYTES,
            **(commit_res if isinstance(commit_res, dict) else {}),
            "message": f"Transferred '{target_file.name}' ({file_size} bytes) to {norm_target} in {total_chunks} verified chunks.",
        }
