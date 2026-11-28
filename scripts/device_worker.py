#!/usr/bin/env python3
"""
Ultra-lightweight (~18 MB RSS) outbound WebSocket worker for P.I.X.I.E.
Connects to PIXIE_CLOUD_URL (/ws/device/<device_id>) with PIXIE_API_TOKEN and
executes sandboxed filesystem operations strictly within PIXIE_DEVICE_ROOT.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import datetime
import fnmatch
import inspect
import json
import mimetypes
import os
import platform
import re
import shutil
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

try:
    import websockets
except ImportError:  # pragma: no cover
    websockets = None

MAX_LIST_ENTRIES = 100
MAX_READ_SIZE = 50 * 1024
MAX_WRITE_SIZE = 500 * 1024
MAX_TRANSFER_BYTES = 15 * 1024 * 1024
MAX_WS_FRAME_BYTES = 24 * 1024 * 1024
MAX_SEARCH_RESULTS = 50
MAX_SEARCH_DEPTH = 5

HEAVY_SKIP_DIRS = frozenset(
    {
        "library",
        ".venv",
        "venv",
        "node_modules",
        ".git",
        "__pycache__",
        ".trash",
        ".cache",
        "applications",
    }
)


class DeviceWorkerError(Exception):
    """Structured sandbox or execution error returned to the relay hub."""

    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


def is_termux_environment() -> bool:
    return bool(
        os.environ.get("TERMUX_VERSION")
        or "com.termux" in os.environ.get("PREFIX", "")
        or Path("/storage/emulated/0").is_dir()
    )


def get_device_root() -> Path:
    """
    Returns the sandboxed filesystem root for this device worker.
    Defaults to /storage/emulated/0 on Android Termux and the user's home directory
    (~ on macOS, avoiding heavy system dirs during search).
    """
    env_root = os.getenv("PIXIE_DEVICE_ROOT", "").strip()
    if env_root:
        return Path(os.path.expanduser(env_root)).resolve()

    if is_termux_environment() and platform.system().lower() != "darwin":
        return Path("/storage/emulated/0").resolve()

    return Path.home().resolve()


def default_device_id() -> str:
    env_id = os.getenv("PIXIE_DEVICE_ID", "").strip()
    if env_id:
        return env_id
    if platform.system().lower() == "darwin":
        return "mac"
    if is_termux_environment():
        return "s24"
    return re.sub(r"[^a-z0-9._-]+", "-", platform.node().lower()).strip("-") or "device"


def is_sensitive_path(path: Path) -> bool:
    """Matches backend sensitive-file policy (.env, .gmail_token.json, *.db*, .git, .ssh, etc.)."""
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path

    name = path.name.lower()
    lower_parts = {part.lower() for part in path.parts}
    resolved_lower_parts = {part.lower() for part in resolved.parts}
    all_parts = lower_parts | resolved_lower_parts

    if {".git", ".ssh", ".aws", ".gnupg", ".env"} & all_parts:
        return True

    for home_rel in ("~/.ssh", "~/.aws", "~/.gnupg"):
        sens_dir = Path(os.path.expanduser(home_rel)).resolve()
        if resolved == sens_dir or resolved.is_relative_to(sens_dir):
            return True

    if name in (
        ".env",
        ".env.local",
        ".gmail_token.json",
        "credentials",
        "credentials.json",
        "secret.txt",
    ):
        return True

    sensitive_patterns = (
        ".env.*",
        "*credential*",
        "*secret*",
        "*.pem",
        "*.key",
        "*.p12",
        "*.pfx",
        "*.db",
        "*.db-wal",
        "*.db-shm",
        "*.sqlite*",
    )
    return any(fnmatch.fnmatch(name, pattern) for pattern in sensitive_patterns)


def normalize_worker_path(path_value: Any) -> str:
    """
    Normalizes path/directory arguments so '/', '', '~', '~/', or None resolve
    to the device worker root ('.') instead of scanning system '/' or failing out-of-root.
    """
    if path_value is None:
        return "."
    cleaned = str(path_value).strip()
    if cleaned in ("", ".", "/", "~", "~/"):
        return "."
    if cleaned.startswith("~/"):
        stripped = cleaned[2:].lstrip("/")
        return stripped or "."
    return cleaned


def resolve_and_validate_path(
    path_str: Any, *, root: Path | None = None, check_sensitive: bool = True
) -> Path:
    allowed_root = (root or get_device_root()).resolve()
    normalized = normalize_worker_path(path_str)

    if os.path.isabs(normalized):
        target_path = Path(normalized).resolve()
    else:
        target_path = (allowed_root / normalized).resolve()

    try:
        target_path.relative_to(allowed_root)
    except ValueError as exc:
        raise DeviceWorkerError(
            "permission_denied",
            f"Path '{path_str}' resolves outside the allowed device root directory.",
        ) from exc

    if check_sensitive and is_sensitive_path(target_path):
        raise DeviceWorkerError(
            "permission_denied",
            "Access to this path is restricted by the sensitive file policy.",
        )

    return target_path


def _list_directory(payload: dict[str, Any], root: Path) -> list[dict[str, Any]]:
    raw_path = (
        payload.get("path")
        if payload.get("path") is not None
        else payload.get("directory")
    )
    path_str = normalize_worker_path(raw_path)
    include_hidden = bool(payload.get("include_hidden", False))
    target = resolve_and_validate_path(path_str, root=root)

    if not target.exists():
        raise DeviceWorkerError("not_found", f"Directory '{path_str}' does not exist.")
    if not target.is_dir():
        raise DeviceWorkerError("not_a_directory", f"'{path_str}' is not a directory.")

    entries: list[dict[str, Any]] = []
    try:
        for entry in target.iterdir():
            if not include_hidden and entry.name.startswith("."):
                continue
            if is_sensitive_path(entry):
                continue
            try:
                stat = entry.stat()
                entries.append(
                    {
                        "name": entry.name,
                        "type": "directory" if entry.is_dir() else "file",
                        "size": stat.st_size,
                        "modified": datetime.datetime.fromtimestamp(
                            stat.st_mtime, datetime.timezone.utc
                        ).isoformat(),
                    }
                )
            except OSError:
                entries.append(
                    {"name": entry.name, "type": "unknown", "error": "inaccessible"}
                )
            if len(entries) >= MAX_LIST_ENTRIES:
                entries.append(
                    {
                        "error": f"TRUNCATED: Maximum of {MAX_LIST_ENTRIES} entries returned."
                    }
                )
                break
    except PermissionError as exc:
        raise DeviceWorkerError(
            "permission_denied", f"Permission denied accessing directory '{path_str}'."
        ) from exc
    return entries


def _get_file_metadata(payload: dict[str, Any], root: Path) -> dict[str, Any]:
    path_str = normalize_worker_path(payload.get("path"))
    target = resolve_and_validate_path(path_str, root=root)

    if not target.exists():
        raise DeviceWorkerError("not_found", f"Path '{path_str}' does not exist.")
    try:
        stat = target.stat()
        entry_type = "directory" if target.is_dir() else "file"
        meta: dict[str, Any] = {
            "name": target.name,
            "type": entry_type,
            "size": stat.st_size,
            "modified": datetime.datetime.fromtimestamp(
                stat.st_mtime, datetime.timezone.utc
            ).isoformat(),
        }
        if entry_type == "file":
            meta["extension"] = target.suffix
        return meta
    except PermissionError as exc:
        raise DeviceWorkerError(
            "permission_denied", f"Permission denied accessing '{path_str}'."
        ) from exc


def _read_file(payload: dict[str, Any], root: Path) -> str:
    path_str = normalize_worker_path(payload.get("path"))
    target = resolve_and_validate_path(path_str, root=root)

    if not target.exists():
        raise DeviceWorkerError("not_found", f"File '{path_str}' does not exist.")
    if not target.is_file():
        raise DeviceWorkerError("not_a_file", f"'{path_str}' is not a file.")

    try:
        stat = target.stat()
        if stat.st_size > MAX_READ_SIZE * 10:
            raise DeviceWorkerError(
                "file_too_large",
                f"File '{path_str}' is {stat.st_size} bytes, which exceeds the maximum read size.",
            )
        with open(target, "rb") as f:
            content_bytes = f.read(MAX_READ_SIZE + 1)

        if b"\x00" in content_bytes:
            raise DeviceWorkerError(
                "binary_file",
                f"File '{path_str}' appears to be a binary file and cannot be read.",
            )
        text = content_bytes.decode("utf-8", errors="replace")
        if len(content_bytes) > MAX_READ_SIZE:
            text = text[:MAX_READ_SIZE] + "\n\n[TRUNCATED: File exceeded 50KB limit]"
        return text
    except PermissionError as exc:
        raise DeviceWorkerError(
            "permission_denied", f"Permission denied reading '{path_str}'."
        ) from exc


def _normalize_fuzzy_name(value: str) -> str:
    unescaped = re.sub(r"\\(.)", r"\1", value)
    return re.sub(r"[\s_-]+", "", unescaped).lower()


def _matches_filename(fname: str, pattern: re.Pattern[str], norm_query: str) -> bool:
    return bool(
        pattern.search(fname)
        or (norm_query and norm_query in _normalize_fuzzy_name(fname))
    )


def _search_files(payload: dict[str, Any], root: Path) -> dict[str, Any]:
    raw_path = (
        payload.get("path")
        if payload.get("path") is not None
        else payload.get("directory")
    )
    path_str = normalize_worker_path(raw_path)
    query = str(payload.get("query", ""))
    include_hidden = bool(payload.get("include_hidden", False))

    target = resolve_and_validate_path(path_str, root=root)
    if not target.exists():
        raise DeviceWorkerError("not_found", f"Directory '{path_str}' does not exist.")
    if not target.is_dir():
        raise DeviceWorkerError("not_a_directory", f"'{path_str}' is not a directory.")

    try:
        pattern = re.compile(query, re.IGNORECASE)
    except re.error as exc:
        raise DeviceWorkerError(
            "invalid_query", f"Invalid regex query: {exc!s}"
        ) from exc
    norm_query = _normalize_fuzzy_name(query)

    results: list[str] = []
    target_parts_len = len(target.resolve().parts)
    try:
        for walk_root, dirs, files in os.walk(target, followlinks=True):
            depth = len(Path(walk_root).resolve().parts) - target_parts_len
            if depth >= MAX_SEARCH_DEPTH:
                dirs[:] = []
                continue
            dirs[:] = [
                d
                for d in dirs
                if d.lower() not in HEAVY_SKIP_DIRS
                and (include_hidden or not d.startswith("."))
            ]

            safe_dirs: list[str] = []
            for d in dirs:
                try:
                    resolve_and_validate_path(str(Path(walk_root) / d), root=root)
                    safe_dirs.append(d)
                except DeviceWorkerError:
                    pass
            dirs[:] = safe_dirs

            for fname in files:
                if not include_hidden and fname.startswith("."):
                    continue
                if _matches_filename(fname, pattern, norm_query):
                    full_path = Path(walk_root) / fname
                    try:
                        validated = resolve_and_validate_path(str(full_path), root=root)
                        results.append(str(validated.relative_to(root)))
                        if len(results) >= MAX_SEARCH_RESULTS:
                            return {
                                "results": results,
                                "warning": f"TRUNCATED: Maximum of {MAX_SEARCH_RESULTS} results reached.",
                            }
                    except DeviceWorkerError:
                        pass
    except PermissionError:
        pass
    return {"results": results}


def _fetch_file(payload: dict[str, Any], root: Path) -> dict[str, Any]:
    path_str = normalize_worker_path(payload.get("path", ""))
    target = resolve_and_validate_path(path_str, root=root)

    if not target.exists():
        raise DeviceWorkerError("not_found", f"File '{path_str}' does not exist.")
    if not target.is_file():
        raise DeviceWorkerError("not_a_file", f"'{path_str}' is not a file.")

    try:
        stat = target.stat()
        if stat.st_size > MAX_TRANSFER_BYTES:
            raise DeviceWorkerError(
                "file_too_large",
                f"File '{path_str}' is {stat.st_size} bytes, exceeding the 15 MB transfer limit.",
            )
        raw_bytes = target.read_bytes()
    except PermissionError as exc:
        raise DeviceWorkerError(
            "permission_denied", f"Permission denied fetching '{path_str}'."
        ) from exc
    except OSError as exc:
        raise DeviceWorkerError("os_error", f"Failed to read file: {exc!s}") from exc

    if len(raw_bytes) > MAX_TRANSFER_BYTES:
        raise DeviceWorkerError(
            "file_too_large",
            f"File '{path_str}' exceeds the 15 MB transfer limit.",
        )

    mime_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    return {
        "filename": target.name,
        "path": str(target.relative_to(root)),
        "mime_type": mime_type,
        "size_bytes": len(raw_bytes),
        "content_base64": base64.b64encode(raw_bytes).decode("ascii"),
    }


def _write_binary_file(payload: dict[str, Any], root: Path) -> dict[str, Any]:
    raw_filename = str(payload.get("filename", "")).strip()
    safe_filename = Path(raw_filename).name if raw_filename else ""
    if not safe_filename or safe_filename in (".", ".."):
        raise DeviceWorkerError("invalid_arguments", "A valid filename is required.")

    dest_dir = normalize_worker_path(payload.get("destination_dir", "Downloads"))
    rel_dest = (
        safe_filename if dest_dir == "." else f"{dest_dir.rstrip('/')}/{safe_filename}"
    )
    target = resolve_and_validate_path(rel_dest, root=root)

    if target.is_dir():
        raise DeviceWorkerError(
            "is_directory", f"'{rel_dest}' is a directory, not a file."
        )

    raw_b64 = payload.get("content_base64", "")
    if not isinstance(raw_b64, str):
        raise DeviceWorkerError("invalid_arguments", "content_base64 must be a string.")
    try:
        raw_bytes = base64.b64decode(raw_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise DeviceWorkerError(
            "invalid_arguments", f"Invalid base64 data: {exc!s}"
        ) from exc

    if len(raw_bytes) > MAX_TRANSFER_BYTES:
        raise DeviceWorkerError(
            "file_too_large",
            f"Upload exceeds 15 MB limit ({len(raw_bytes)} bytes).",
        )

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw_bytes)
        return {
            "saved_path": str(target),
            "relative_path": str(target.relative_to(root)),
            "filename": target.name,
            "size_bytes": len(raw_bytes),
        }
    except PermissionError as exc:
        raise DeviceWorkerError(
            "permission_denied", f"Permission denied writing '{rel_dest}'."
        ) from exc
    except OSError as exc:
        raise DeviceWorkerError("os_error", f"Failed to write file: {exc!s}") from exc


def _write_file(payload: dict[str, Any], root: Path) -> dict[str, str]:
    path_str = str(payload.get("path", ""))
    content = str(payload.get("content", ""))
    target = resolve_and_validate_path(path_str, root=root)

    if target.is_dir():
        raise DeviceWorkerError(
            "is_directory", f"'{path_str}' is a directory, not a file."
        )
    if len(content.encode("utf-8")) > MAX_WRITE_SIZE:
        raise DeviceWorkerError(
            "file_too_large",
            f"Content exceeds maximum write size of {MAX_WRITE_SIZE} bytes.",
        )

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return {
            "message": f"Successfully wrote {len(content)} characters to '{path_str}'"
        }
    except PermissionError as exc:
        raise DeviceWorkerError(
            "permission_denied", f"Permission denied writing to '{path_str}'."
        ) from exc
    except OSError as exc:
        raise DeviceWorkerError("os_error", f"Failed to write file: {exc!s}") from exc


def _create_directory(payload: dict[str, Any], root: Path) -> dict[str, str]:
    path_str = str(payload.get("path", ""))
    target = resolve_and_validate_path(path_str, root=root)

    if target.exists():
        if target.is_dir():
            return {"message": f"Directory '{path_str}' already exists."}
        raise DeviceWorkerError(
            "already_exists", f"A file already exists at '{path_str}'."
        )
    try:
        target.mkdir(parents=True, exist_ok=True)
        return {"message": f"Successfully created directory '{path_str}'"}
    except PermissionError as exc:
        raise DeviceWorkerError(
            "permission_denied",
            f"Permission denied creating directory '{path_str}'.",
        ) from exc
    except OSError as exc:
        raise DeviceWorkerError(
            "os_error", f"Failed to create directory: {exc!s}"
        ) from exc


def _move_file(payload: dict[str, Any], root: Path) -> dict[str, str]:
    source_str = str(payload.get("source", ""))
    dest_str = str(payload.get("destination", ""))

    source_target = resolve_and_validate_path(source_str, root=root)
    dest_target = resolve_and_validate_path(dest_str, root=root)

    if not source_target.exists():
        raise DeviceWorkerError("not_found", f"Source '{source_str}' does not exist.")
    if dest_target.exists():
        raise DeviceWorkerError(
            "already_exists",
            f"Destination '{dest_str}' already exists. Move cannot overwrite existing files.",
        )
    if source_target.is_dir():
        for child in source_target.rglob("*"):
            if is_sensitive_path(child):
                raise DeviceWorkerError(
                    "permission_denied",
                    "Source directory contains restricted sensitive files.",
                )
    try:
        dest_target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source_target), str(dest_target))
        return {"message": f"Successfully moved '{source_str}' to '{dest_str}'"}
    except PermissionError as exc:
        raise DeviceWorkerError(
            "permission_denied", "Permission denied during move operation."
        ) from exc
    except OSError as exc:
        raise DeviceWorkerError("os_error", f"Failed to move file: {exc!s}") from exc


def _delete_file(payload: dict[str, Any], root: Path) -> dict[str, str]:
    path_str = str(payload.get("path", ""))
    target = resolve_and_validate_path(path_str, root=root)

    if not target.exists():
        raise DeviceWorkerError("not_found", f"Path '{path_str}' does not exist.")
    if target.is_dir():
        raise DeviceWorkerError(
            "is_directory",
            f"'{path_str}' is a directory. Recursive deletion is not allowed by policy.",
        )
    try:
        target.unlink()
        return {"message": f"Successfully deleted '{path_str}'"}
    except PermissionError as exc:
        raise DeviceWorkerError(
            "permission_denied", f"Permission denied deleting '{path_str}'."
        ) from exc
    except OSError as exc:
        raise DeviceWorkerError("os_error", f"Failed to delete file: {exc!s}") from exc


_ACTION_HANDLERS = {
    "list_directory": _list_directory,
    "get_file_metadata": _get_file_metadata,
    "read_file": _read_file,
    "search_files": _search_files,
    "fetch_file": _fetch_file,
    "grab_file": _fetch_file,
    "write_file": _write_file,
    "write_binary_file": _write_binary_file,
    "create_directory": _create_directory,
    "move_file": _move_file,
    "delete_file": _delete_file,
}


def execute_device_action(
    action: str, payload: dict[str, Any], *, root: Path | None = None
) -> Any:
    handler = _ACTION_HANDLERS.get(action)
    if handler is None:
        raise DeviceWorkerError("unsupported_action", f"Unsupported action '{action}'.")
    resolved_root = (root or get_device_root()).resolve()
    return handler(payload, resolved_root)


def handle_relay_message(
    raw_message: dict[str, Any], *, root: Path | None = None
) -> dict[str, Any] | None:
    msg_type = str(raw_message.get("type", "")).lower()
    if msg_type == "ping":
        return {"type": "pong", "ts": time.time()}
    if msg_type == "pong":
        return None
    if msg_type != "request":
        return None

    request_id = str(raw_message.get("request_id", ""))
    action = str(raw_message.get("action", ""))
    payload = raw_message.get("payload")
    if not isinstance(payload, dict):
        payload = {}

    try:
        data = execute_device_action(action, payload, root=root)
        return {
            "type": "response",
            "request_id": request_id,
            "ok": True,
            "data": data,
        }
    except DeviceWorkerError as exc:
        return {
            "type": "response",
            "request_id": request_id,
            "ok": False,
            "error": exc.code,
            "message": exc.message,
        }
    except Exception as exc:
        return {
            "type": "response",
            "request_id": request_id,
            "ok": False,
            "error": "internal_error",
            "message": f"Device worker error: {exc!s}",
        }


def build_ws_url(cloud_url: str, device_id: str) -> str:
    raw = cloud_url.strip().rstrip("/")
    if not raw:
        raise ValueError("PIXIE_CLOUD_URL must not be empty.")
    parsed = urlparse(raw)
    scheme = parsed.scheme.lower()
    if scheme == "https":
        scheme = "wss"
    elif scheme == "http":
        scheme = "ws"
    elif scheme not in ("ws", "wss"):
        raise ValueError(f"Unsupported PIXIE_CLOUD_URL scheme: '{parsed.scheme}'")

    path = parsed.path.rstrip("/")
    if "/ws/device/" not in path:
        path = f"{path}/ws/device/{device_id}"
    return urlunparse((scheme, parsed.netloc, path, "", "", ""))


def _connect_kwargs(api_token: str | None) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "ping_interval": 20,
        "ping_timeout": 10,
        "max_size": MAX_WS_FRAME_BYTES,
    }
    if not api_token:
        return kwargs
    headers = {"Authorization": f"Bearer {api_token}"}
    if websockets is not None:
        sig = inspect.signature(websockets.connect)
        if "additional_headers" in sig.parameters:
            kwargs["additional_headers"] = headers
        elif "extra_headers" in sig.parameters:
            kwargs["extra_headers"] = headers
    return kwargs


async def run_worker(
    cloud_url: str,
    device_id: str,
    api_token: str | None = None,
    root: Path | None = None,
) -> None:
    if websockets is None:
        raise RuntimeError(
            "The 'websockets' package is required: pip install websockets"
        )

    ws_url = build_ws_url(cloud_url, device_id)
    resolved_root = (root or get_device_root()).resolve()
    backoff = 1.0

    while True:
        try:
            async with websockets.connect(
                ws_url, **_connect_kwargs(api_token)
            ) as socket:
                backoff = 1.0
                print(
                    f"[device_worker] Connected as '{device_id}' -> {ws_url} (root={resolved_root})",
                    flush=True,
                )
                async for raw in socket:
                    try:
                        msg = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(msg, dict):
                        continue
                    if str(msg.get("type", "")).lower() == "request":
                        reply = await asyncio.to_thread(
                            handle_relay_message, msg, root=resolved_root
                        )
                    else:
                        reply = handle_relay_message(msg, root=resolved_root)
                    if reply is not None:
                        await socket.send(json.dumps(reply))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            close_code = getattr(exc, "code", None)
            if close_code in (4400, 4401):
                raise RuntimeError(
                    f"Server rejected device connection (close code {close_code})."
                ) from exc
            print(
                f"[device_worker] Disconnected ({exc!s}); retrying in {backoff:.0f}s...",
                flush=True,
            )
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2.0, 30.0)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Lightweight P.I.X.I.E. cross-device storage worker"
    )
    parser.add_argument(
        "--cloud-url",
        default=os.getenv("PIXIE_CLOUD_URL", "ws://127.0.0.1:8000"),
        help="Backend URL (e.g. wss://pixie.example.com or http://127.0.0.1:8000)",
    )
    parser.add_argument(
        "--device-id",
        default=default_device_id(),
        help="Device identifier (e.g. mac, s24, s23u)",
    )
    parser.add_argument(
        "--root",
        default=os.getenv("PIXIE_DEVICE_ROOT", ""),
        help="Override sandboxed device root directory",
    )
    args = parser.parse_args()

    api_token = os.getenv("PIXIE_API_TOKEN", "").strip() or None
    root_path = (
        Path(os.path.expanduser(args.root)).resolve()
        if args.root.strip()
        else get_device_root()
    )
    asyncio.run(
        run_worker(
            cloud_url=args.cloud_url,
            device_id=args.device_id,
            api_token=api_token,
            root=root_path,
        )
    )


if __name__ == "__main__":
    main()
