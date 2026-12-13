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
import hashlib
import hmac
import inspect
import json
import math
import mimetypes
import os
import platform
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

try:
    import websockets
except ImportError:  # pragma: no cover
    websockets = None

MAX_LIST_ENTRIES = 25
MAX_READ_SIZE = 50 * 1024
MAX_WRITE_SIZE = 500 * 1024
MAX_TRANSFER_BYTES = 15 * 1024 * 1024
CHUNK_SIZE_BYTES = 256 * 1024
MAX_CHUNKED_TRANSFER_BYTES = 100 * 1024 * 1024
MAX_WS_FRAME_BYTES = 24 * 1024 * 1024
MAX_SEARCH_RESULTS = 50
MAX_SEARCH_DEPTH = 5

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
_MAC_ONLY_ACTIONS = frozenset(
    {
        "open_app",
        "media_and_volume",
        "run_shortcut",
        "capture_screen",
        "list_events",
        "list_reminders",
    }
)

_ANDROID_ROOT_PREFIXES = (
    "/storage/emulated/0",
    "/storage/self/primary",
    "/sdcard",
)
_USER_HOME_PREFIX_RE = re.compile(r"^/(Users|home)/([^/]+)(?:/(.*))?$")

IMAGE_EXTENSIONS = frozenset(
    {
        ".jpg",
        ".jpeg",
        ".png",
        ".gif",
        ".webp",
        ".heic",
        ".heif",
        ".bmp",
        ".tiff",
        ".tif",
        ".dng",
        ".raw",
    }
)
VIDEO_EXTENSIONS = frozenset({".mp4", ".mov", ".mkv", ".webm", ".3gp", ".m4v", ".avi"})
DOCUMENT_EXTENSIONS = frozenset(
    {".pdf", ".doc", ".docx", ".txt", ".md", ".csv", ".xls", ".xlsx", ".ppt", ".pptx"}
)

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
        ".envrc",
        ".netrc",
        ".gmail_token.json",
        "credentials",
        "credentials.json",
        "secret.txt",
        "id_rsa",
        "id_ed25519",
    ):
        return True

    sensitive_patterns = (
        ".env.*",
        "*credential*",
        "*secret*",
        "*token*",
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


def _strip_root_prefix(cleaned: str, prefix: str) -> str | None:
    norm_prefix = re.sub(r"/+", "/", prefix).rstrip("/")
    if not norm_prefix or norm_prefix == "/":
        return None
    if cleaned == norm_prefix or cleaned.rstrip("/") == norm_prefix:
        return "."
    if cleaned.startswith(norm_prefix + "/"):
        return cleaned[len(norm_prefix) + 1 :].strip("/") or "."
    return None


def normalize_worker_path(path_value: Any, *, root: Path | None = None) -> str:
    """
    Normalizes path/directory arguments so '/', '', '~', '~/', None, or the worker's
    root prefix (e.g., '/storage/emulated/0/' or '/Users/novus/') resolve to clean
    relative paths inside the device worker root instead of failing out-of-root.
    """
    if path_value is None:
        return "."
    cleaned = re.sub(r"/+", "/", str(path_value).strip())
    if cleaned in ("", ".", "/", "~", "~/"):
        return "."
    if cleaned.startswith("~/"):
        return cleaned[2:].strip("/") or "."

    candidate_roots: list[Path] = []
    if root is not None:
        candidate_roots.append(root)
        try:
            resolved = root.resolve()
            if resolved != root:
                candidate_roots.append(resolved)
        except OSError:
            pass
    else:
        try:
            candidate_roots.append(get_device_root())
        except OSError:
            pass

    for cand in candidate_roots:
        stripped = _strip_root_prefix(cleaned, str(cand))
        if stripped is not None:
            return stripped

    for android_prefix in _ANDROID_ROOT_PREFIXES:
        stripped = _strip_root_prefix(cleaned, android_prefix)
        if stripped is not None:
            return stripped

    home_match = _USER_HOME_PREFIX_RE.match(cleaned)
    if home_match:
        top_dir, user_name, remainder = (
            home_match.group(1),
            home_match.group(2),
            home_match.group(3) or "",
        )
        root_home_conflict = False
        for cand in candidate_roots:
            cand_match = _USER_HOME_PREFIX_RE.match(
                re.sub(r"/+", "/", str(cand).rstrip("/"))
            )
            if cand_match and (
                cand_match.group(1) != top_dir
                or cand_match.group(2) != user_name
                or bool(cand_match.group(3))
            ):
                root_home_conflict = True
                break
        if not root_home_conflict:
            return remainder.strip("/") or "."

    return cleaned.rstrip("/") if cleaned != "/" else "."


def resolve_and_validate_path(
    path_str: Any, *, root: Path | None = None, check_sensitive: bool = True
) -> Path:
    allowed_root = (root or get_device_root()).resolve()
    normalized = normalize_worker_path(path_str, root=allowed_root)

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


def _coerce_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in ("true", "1", "yes", "y", "on"):
            return True
        if norm in ("false", "0", "no", "n", "off", ""):
            return False
    return bool(value)


def _coerce_int(value: Any, default: int | None = None) -> int | None:
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else default
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return default
        try:
            return int(cleaned)
        except ValueError:
            try:
                as_float = float(cleaned)
                return int(as_float) if as_float.is_integer() else default
            except ValueError:
                return default
    return default


def _parse_list_limit(raw_limit: Any) -> int:
    parsed = _coerce_int(raw_limit, default=None)
    if parsed is None:
        return MAX_LIST_ENTRIES
    return max(1, min(MAX_LIST_ENTRIES, parsed))


def _list_directory(payload: dict[str, Any], root: Path) -> dict[str, Any]:
    raw_path = (
        payload.get("path")
        if payload.get("path") is not None
        else payload.get("directory")
    )
    path_str = normalize_worker_path(raw_path, root=root)
    include_hidden = _coerce_bool(payload.get("include_hidden"), default=False)
    effective_limit = _parse_list_limit(payload.get("limit"))
    target = resolve_and_validate_path(path_str, root=root)

    if not target.exists():
        raise DeviceWorkerError("not_found", f"Directory '{path_str}' does not exist.")
    if not target.is_dir():
        raise DeviceWorkerError("not_a_directory", f"'{path_str}' is not a directory.")

    collected: list[tuple[float, str, dict[str, Any]]] = []
    try:
        with os.scandir(target) as it:
            for entry in it:
                if not include_hidden and entry.name.startswith("."):
                    continue
                if is_sensitive_path(Path(entry.path)):
                    continue
                try:
                    stat = entry.stat()
                    mtime = stat.st_mtime
                    item: dict[str, Any] = {
                        "name": entry.name,
                        "type": "directory" if entry.is_dir() else "file",
                        "size": stat.st_size,
                        "modified": datetime.datetime.fromtimestamp(
                            mtime, datetime.timezone.utc
                        ).isoformat(),
                    }
                except OSError:
                    mtime = float("-inf")
                    item = {
                        "name": entry.name,
                        "type": "unknown",
                        "error": "inaccessible",
                    }
                collected.append((mtime, entry.name, item))
    except PermissionError as exc:
        raise DeviceWorkerError(
            "permission_denied", f"Permission denied accessing directory '{path_str}'."
        ) from exc

    collected.sort(key=lambda row: (-row[0], row[1]))
    total_count = len(collected)
    entries = [row[2] for row in collected[:effective_limit]]
    return {
        "entries": entries,
        "total_count": total_count,
        "truncated": total_count > effective_limit,
    }


def _get_file_metadata(payload: dict[str, Any], root: Path) -> dict[str, Any]:
    path_str = normalize_worker_path(payload.get("path"), root=root)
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
    path_str = normalize_worker_path(payload.get("path"), root=root)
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
    path_str = normalize_worker_path(raw_path, root=root)
    query = str(payload.get("query", ""))
    include_hidden = _coerce_bool(payload.get("include_hidden"), default=False)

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


def _matches_latest_filter(filename: str, pattern: str | None) -> bool:
    if not pattern:
        return True
    cleaned = pattern.strip()
    if cleaned in ("", "*", "*.*"):
        return True
    if "," in cleaned or "|" in cleaned:
        parts = [p.strip() for p in re.split(r"[,|]", cleaned) if p.strip()]
        return any(_matches_latest_filter(filename, part) for part in parts)

    lower_name = filename.lower()
    lower_pat = cleaned.lower()
    suffix = Path(lower_name).suffix

    if lower_pat in (
        "photo",
        "photos",
        "image",
        "images",
        "picture",
        "pictures",
        "pic",
        "pics",
    ):
        return suffix in IMAGE_EXTENSIONS or lower_pat in lower_name
    if lower_pat in ("video", "videos", "clip", "clips"):
        return suffix in VIDEO_EXTENSIONS or lower_pat in lower_name
    if lower_pat in ("document", "documents", "doc", "docs"):
        return suffix in DOCUMENT_EXTENSIONS or lower_pat in lower_name
    if lower_pat in ("screenshot", "screenshots"):
        return (
            "screenshot" in lower_name
            or "screen shot" in lower_name
            or "screen_shot" in lower_name
        ) and (not suffix or suffix in IMAGE_EXTENSIONS)

    if lower_pat.startswith(".") and not any(ch in lower_pat for ch in "*?[]"):
        return lower_name.endswith(lower_pat)
    if lower_pat in (
        "jpg",
        "jpeg",
        "png",
        "gif",
        "webp",
        "heic",
        "pdf",
        "mp4",
        "mov",
        "txt",
        "csv",
        "md",
    ):
        return suffix == f".{lower_pat}" or lower_pat in lower_name
    if any(ch in lower_pat for ch in "*?["):
        return fnmatch.fnmatch(lower_name, lower_pat)

    norm_pat = _normalize_fuzzy_name(cleaned)
    if lower_pat in lower_name or (
        norm_pat and norm_pat in _normalize_fuzzy_name(filename)
    ):
        return True
    try:
        return bool(re.search(cleaned, filename, re.IGNORECASE))
    except re.error:
        return False


def _find_latest_matching_file(
    target_dir: Path,
    *,
    root: Path,
    path_label: str,
    pattern: str,
    include_hidden: bool,
) -> Path:
    best_mtime = float("-inf")
    best_path: Path | None = None
    try:
        with os.scandir(target_dir) as it:
            for entry in it:
                if not include_hidden and entry.name.startswith("."):
                    continue
                try:
                    if not entry.is_file():
                        continue
                except OSError:
                    continue
                cand = Path(entry.path)
                if is_sensitive_path(cand):
                    continue
                try:
                    resolved_cand = resolve_and_validate_path(str(cand), root=root)
                    stat = entry.stat()
                except (DeviceWorkerError, OSError):
                    continue
                if not _matches_latest_filter(entry.name, pattern):
                    continue
                if stat.st_mtime > best_mtime or (
                    stat.st_mtime == best_mtime
                    and best_path is not None
                    and entry.name > best_path.name
                ):
                    best_mtime = stat.st_mtime
                    best_path = resolved_cand
    except PermissionError as exc:
        raise DeviceWorkerError(
            "permission_denied",
            f"Permission denied accessing directory '{path_label}'.",
        ) from exc

    if best_path is None:
        desc = f" matching '{pattern}'" if pattern else ""
        raise DeviceWorkerError(
            "not_found",
            f"No files{desc} found in '{path_label}'.",
        )
    return best_path


def _fetch_file(
    payload: dict[str, Any], root: Path, *, allow_dir_latest: bool = False
) -> dict[str, Any]:
    raw_path = (
        payload.get("path")
        if payload.get("path") is not None
        else payload.get("directory", "")
    )
    path_str = normalize_worker_path(raw_path, root=root)
    latest = _coerce_bool(payload.get("latest"), default=False)
    allow_dir = allow_dir_latest or _coerce_bool(
        payload.get("allow_dir_latest"), default=False
    )
    pattern = str(
        payload.get("pattern")
        or payload.get("query")
        or payload.get("file_type")
        or ""
    ).strip()
    include_hidden = _coerce_bool(payload.get("include_hidden"), default=False)

    target = resolve_and_validate_path(path_str, root=root)
    if not target.exists():
        base_name = Path(path_str).name
        if any(ch in base_name for ch in "*?[]"):
            parent_part = Path(path_str).parent
            dir_str = "." if str(parent_part) in ("", ".") else str(parent_part)
            parent_target = resolve_and_validate_path(dir_str, root=root)
            if parent_target.is_dir():
                target = _find_latest_matching_file(
                    parent_target,
                    root=root,
                    path_label=dir_str,
                    pattern=pattern or base_name,
                    include_hidden=include_hidden,
                )
            else:
                raise DeviceWorkerError(
                    "not_found", f"Directory '{dir_str}' does not exist."
                )
        else:
            raise DeviceWorkerError("not_found", f"File '{path_str}' does not exist.")

    if target.is_dir():
        if not latest and not allow_dir:
            raise DeviceWorkerError("not_a_file", f"'{path_str}' is not a file.")
        target = _find_latest_matching_file(
            target,
            root=root,
            path_label=path_str,
            pattern=pattern,
            include_hidden=include_hidden,
        )
    elif not target.is_file():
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


def _grab_file(payload: dict[str, Any], root: Path) -> dict[str, Any]:
    return _fetch_file(payload, root, allow_dir_latest=True)


def _write_binary_file(payload: dict[str, Any], root: Path) -> dict[str, Any]:
    raw_filename = str(payload.get("filename", "")).strip()
    safe_filename = Path(raw_filename).name if raw_filename else ""
    if not safe_filename or safe_filename in (".", ".."):
        raise DeviceWorkerError("invalid_arguments", "A valid filename is required.")

    dest_dir = normalize_worker_path(
        payload.get("destination_dir", "Downloads"), root=root
    )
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


_CHUNK_STATE_LOCK = threading.Lock()
_ACTIVE_CHUNK_UPLOADS: dict[str, dict[str, Any]] = {}


def _validate_http_url(raw_url: Any) -> str:
    url = str(raw_url or "").strip()
    if not url or len(url) > 2048:
        raise DeviceWorkerError("invalid_arguments", "A valid http:// or https:// URL is required.")
    parsed = urlparse(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise DeviceWorkerError(
            "invalid_arguments",
            "Only http:// and https:// URLs are permitted.",
        )
    return url


def _push_link(payload: dict[str, Any], root: Path) -> dict[str, Any]:
    url = _validate_http_url(payload.get("url"))
    sys_name = platform.system().lower()
    try:
        if sys_name == "darwin":
            subprocess.run(["open", url], check=True, timeout=10)
            plat = "macos"
        elif is_termux_environment():
            if shutil.which("termux-open-url"):
                subprocess.run(["termux-open-url", url], check=True, timeout=10)
            else:
                subprocess.run(
                    ["am", "start", "-a", "android.intent.action.VIEW", "-d", url],
                    check=True,
                    timeout=10,
                )
            plat = "android"
        else:
            raise DeviceWorkerError(
                "unsupported_platform",
                "push_link is only supported on macOS and Android Termux.",
            )
    except DeviceWorkerError:
        raise
    except (OSError, subprocess.SubprocessError) as exc:
        raise DeviceWorkerError("execution_failed", f"Failed to open link: {exc!s}") from exc

    return {"status": "opened", "url": url, "platform": plat}


def _sync_clipboard(payload: dict[str, Any], root: Path) -> dict[str, Any]:
    raw_text = payload.get("text")
    sys_name = platform.system().lower()
    try:
        if sys_name == "darwin":
            if raw_text is None:
                res = subprocess.run(
                    ["pbpaste"], capture_output=True, text=True, check=True, timeout=5
                )
                return {"mode": "read", "text": res.stdout, "platform": "macos"}
            text_val = str(raw_text)
            subprocess.run(["pbcopy"], input=text_val, text=True, check=True, timeout=5)
            return {
                "mode": "write",
                "length": len(text_val),
                "platform": "macos",
            }
        if is_termux_environment():
            if raw_text is None:
                res = subprocess.run(
                    ["termux-clipboard-get"],
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=5,
                )
                return {"mode": "read", "text": res.stdout, "platform": "android"}
            text_val = str(raw_text)
            subprocess.run(
                ["termux-clipboard-set", text_val],
                text=True,
                check=True,
                timeout=5,
            )
            return {
                "mode": "write",
                "length": len(text_val),
                "platform": "android",
            }
        raise DeviceWorkerError(
            "unsupported_platform",
            "sync_clipboard is only supported on macOS and Android Termux.",
        )
    except DeviceWorkerError:
        raise
    except (OSError, subprocess.SubprocessError) as exc:
        raise DeviceWorkerError(
            "execution_failed", f"Clipboard operation failed: {exc!s}"
        ) from exc


CHUNK_TRANSFER_TTL_SECONDS = 900.0
_TRANSFER_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


def _prune_stale_chunk_uploads_locked(now: float | None = None) -> None:
    """Removes abandoned chunk transfer entries and temp files older than 15 minutes."""
    cutoff = (now if now is not None else time.time()) - CHUNK_TRANSFER_TTL_SECONDS
    stale_ids = [
        tid
        for tid, state in _ACTIVE_CHUNK_UPLOADS.items()
        if float(state.get("created_at") or 0.0) < cutoff
    ]
    for tid in stale_ids:
        stale_state = _ACTIVE_CHUNK_UPLOADS.pop(tid, None)
        if stale_state and stale_state.get("temp_path") is not None:
            try:
                Path(stale_state["temp_path"]).unlink(missing_ok=True)
            except OSError:
                pass


def _write_chunk_init(payload: dict[str, Any], root: Path) -> dict[str, Any]:
    raw_filename = str(payload.get("filename", "")).strip()
    safe_filename = Path(raw_filename).name if raw_filename else ""
    if not safe_filename or safe_filename in (".", ".."):
        raise DeviceWorkerError("invalid_arguments", "A valid filename is required.")

    dest_dir = normalize_worker_path(
        payload.get("destination_dir", "Downloads"), root=root
    )
    rel_dest = (
        safe_filename if dest_dir == "." else f"{dest_dir.rstrip('/')}/{safe_filename}"
    )
    target = resolve_and_validate_path(rel_dest, root=root)
    if target.is_dir():
        raise DeviceWorkerError(
            "is_directory", f"'{rel_dest}' is a directory, not a file."
        )

    total_size = _coerce_int(payload.get("total_size"), default=0) or 0
    total_chunks = _coerce_int(payload.get("total_chunks"), default=0) or 0
    chunk_size = _coerce_int(payload.get("chunk_size"), default=CHUNK_SIZE_BYTES) or CHUNK_SIZE_BYTES
    expected_sha256 = str(payload.get("sha256", "")).strip().lower()

    if total_size < 0 or total_size > MAX_CHUNKED_TRANSFER_BYTES:
        raise DeviceWorkerError(
            "file_too_large",
            f"File exceeds {MAX_CHUNKED_TRANSFER_BYTES // (1024 * 1024)} MB chunked transfer limit.",
        )
    if total_chunks < 0 or chunk_size <= 0 or chunk_size > CHUNK_SIZE_BYTES * 4:
        raise DeviceWorkerError("invalid_arguments", "Invalid chunk geometry.")
    if not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
        raise DeviceWorkerError(
            "invalid_arguments", "A valid 64-char hex sha256 digest is required."
        )

    raw_transfer_id = payload.get("transfer_id")
    if raw_transfer_id is None or not str(raw_transfer_id).strip():
        transfer_id = str(uuid.uuid4())
    else:
        transfer_id = str(raw_transfer_id).strip()
        if not _TRANSFER_ID_PATTERN.fullmatch(transfer_id):
            raise DeviceWorkerError(
                "invalid_arguments",
                "Invalid transfer_id format.",
            )

    staging_dir = (Path(tempfile.gettempdir()) / "pixie_worker_chunks").resolve()
    staging_dir.mkdir(parents=True, exist_ok=True)
    temp_path = (staging_dir / f"{transfer_id}.part").resolve()
    if temp_path.parent != staging_dir:
        raise DeviceWorkerError("invalid_arguments", "Invalid transfer_id path.")
    temp_path.write_bytes(b"")

    now = time.time()
    with _CHUNK_STATE_LOCK:
        _prune_stale_chunk_uploads_locked(now)
        _ACTIVE_CHUNK_UPLOADS[transfer_id] = {
            "target": target,
            "temp_path": temp_path,
            "root": root,
            "total_size": total_size,
            "total_chunks": total_chunks,
            "chunk_size": chunk_size,
            "expected_sha256": expected_sha256,
            "received": set(),
            "created_at": now,
        }

    return {
        "transfer_id": transfer_id,
        "chunk_size": chunk_size,
        "status": "initialized",
    }


def _write_chunk_part(payload: dict[str, Any], root: Path) -> dict[str, Any]:
    transfer_id = str(payload.get("transfer_id") or "").strip()
    chunk_index = _coerce_int(payload.get("chunk_index"), default=None)
    raw_b64 = payload.get("content_base64", "")

    with _CHUNK_STATE_LOCK:
        _prune_stale_chunk_uploads_locked()
        state = _ACTIVE_CHUNK_UPLOADS.get(transfer_id)
    if state is None:
        raise DeviceWorkerError("not_found", f"Unknown chunk transfer '{transfer_id}'.")
    if chunk_index is None or chunk_index < 0 or chunk_index >= state["total_chunks"]:
        raise DeviceWorkerError("invalid_arguments", "Invalid chunk_index.")
    if not isinstance(raw_b64, str):
        raise DeviceWorkerError("invalid_arguments", "content_base64 must be a string.")

    try:
        chunk_bytes = base64.b64decode(raw_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise DeviceWorkerError(
            "invalid_arguments", f"Invalid base64 chunk: {exc!s}"
        ) from exc

    expected_chunk_sha = str(payload.get("chunk_sha256") or "").strip().lower()
    if expected_chunk_sha:
        actual_chunk_sha = hashlib.sha256(chunk_bytes).hexdigest()
        if not hmac.compare_digest(actual_chunk_sha, expected_chunk_sha):
            raise DeviceWorkerError(
                "checksum_mismatch",
                f"SHA-256 mismatch on chunk {chunk_index}.",
            )

    offset = chunk_index * state["chunk_size"]
    with open(state["temp_path"], "r+b") as f:
        f.seek(offset)
        f.write(chunk_bytes)

    with _CHUNK_STATE_LOCK:
        state["received"].add(chunk_index)

    return {
        "transfer_id": transfer_id,
        "chunk_index": chunk_index,
        "received_bytes": len(chunk_bytes),
    }


def _write_chunk_commit(payload: dict[str, Any], root: Path) -> dict[str, Any]:
    transfer_id = str(payload.get("transfer_id") or "").strip()
    with _CHUNK_STATE_LOCK:
        _prune_stale_chunk_uploads_locked()
        state = _ACTIVE_CHUNK_UPLOADS.pop(transfer_id, None)
    if state is None:
        raise DeviceWorkerError("not_found", f"Unknown chunk transfer '{transfer_id}'.")

    temp_path: Path = state["temp_path"]
    target: Path = state["target"]
    expected_chunks = set(range(state["total_chunks"]))
    if state["received"] != expected_chunks:
        temp_path.unlink(missing_ok=True)
        missing = sorted(expected_chunks - state["received"])
        raise DeviceWorkerError(
            "incomplete_transfer",
            f"Missing chunks for transfer '{transfer_id}': {missing[:5]}",
        )

    hasher = hashlib.sha256()
    actual_size = 0
    with open(temp_path, "rb") as f:
        while True:
            buf = f.read(65536)
            if not buf:
                break
            hasher.update(buf)
            actual_size += len(buf)

    actual_sha = hasher.hexdigest()
    if not hmac.compare_digest(actual_sha, state["expected_sha256"]):
        temp_path.unlink(missing_ok=True)
        raise DeviceWorkerError(
            "checksum_mismatch",
            "SHA-256 verification failed after assembling chunks.",
        )

    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(temp_path), str(target))
    return {
        "transfer_id": transfer_id,
        "saved_path": str(target),
        "relative_path": str(target.relative_to(state["root"])),
        "filename": target.name,
        "size_bytes": actual_size,
        "sha256": actual_sha,
    }


def _read_chunk_init(payload: dict[str, Any], root: Path) -> dict[str, Any]:
    raw_path = (
        payload.get("path")
        if payload.get("path") is not None
        else payload.get("file_path", "")
    )
    path_str = normalize_worker_path(raw_path, root=root)
    target = resolve_and_validate_path(path_str, root=root)
    if target.is_dir():
        target = _find_latest_matching_file(
            target,
            root=root,
            path_label=path_str,
            pattern=str(payload.get("pattern") or ""),
            include_hidden=_coerce_bool(payload.get("include_hidden"), default=False),
        )
    if not target.exists():
        raise DeviceWorkerError("not_found", f"File '{path_str}' does not exist.")
    if not target.is_file():
        raise DeviceWorkerError("not_a_file", f"'{path_str}' is not a file.")

    size_bytes = target.stat().st_size
    if size_bytes > MAX_CHUNKED_TRANSFER_BYTES:
        raise DeviceWorkerError(
            "file_too_large",
            f"File '{path_str}' exceeds {MAX_CHUNKED_TRANSFER_BYTES // (1024 * 1024)} MB limit.",
        )

    chunk_size = _coerce_int(payload.get("chunk_size"), default=CHUNK_SIZE_BYTES) or CHUNK_SIZE_BYTES
    chunk_size = max(1024, min(CHUNK_SIZE_BYTES, chunk_size))
    hasher = hashlib.sha256()
    with open(target, "rb") as f:
        while True:
            buf = f.read(65536)
            if not buf:
                break
            hasher.update(buf)

    total_chunks = max(1, math.ceil(size_bytes / chunk_size)) if size_bytes > 0 else 0
    mime_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    return {
        "filename": target.name,
        "path": str(target.relative_to(root)),
        "mime_type": mime_type,
        "size_bytes": size_bytes,
        "chunk_size": chunk_size,
        "total_chunks": total_chunks,
        "sha256": hasher.hexdigest(),
    }


def _read_chunk_part(payload: dict[str, Any], root: Path) -> dict[str, Any]:
    raw_path = (
        payload.get("path")
        if payload.get("path") is not None
        else payload.get("file_path", "")
    )
    path_str = normalize_worker_path(raw_path, root=root)
    target = resolve_and_validate_path(path_str, root=root)
    if not target.is_file():
        raise DeviceWorkerError("not_found", f"File '{path_str}' does not exist.")

    chunk_index = _coerce_int(payload.get("chunk_index"), default=0) or 0
    chunk_size = _coerce_int(payload.get("chunk_size"), default=CHUNK_SIZE_BYTES) or CHUNK_SIZE_BYTES
    chunk_size = max(1024, min(CHUNK_SIZE_BYTES, chunk_size))
    if chunk_index < 0:
        raise DeviceWorkerError("invalid_arguments", "chunk_index must be >= 0.")

    with open(target, "rb") as f:
        f.seek(chunk_index * chunk_size)
        chunk_bytes = f.read(chunk_size)

    return {
        "chunk_index": chunk_index,
        "size_bytes": len(chunk_bytes),
        "chunk_sha256": hashlib.sha256(chunk_bytes).hexdigest(),
        "content_base64": base64.b64encode(chunk_bytes).decode("ascii"),
    }


def _open_app(payload: dict[str, Any], root: Path) -> dict[str, Any]:
    raw_app = str(payload.get("app_name") or "").strip()
    canonical = _MAC_APP_ALIAS_MAP.get(raw_app.lower())
    if canonical is None:
        raise DeviceWorkerError(
            "permission_denied",
            f"App '{raw_app}' is not in the macOS allowlist ({', '.join(MAC_ALLOWED_APPS)}).",
        )
    try:
        subprocess.run(["open", "-a", canonical], check=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        raise DeviceWorkerError(
            "execution_failed", f"Failed to open '{canonical}': {exc!s}"
        ) from exc
    return {"status": "launched", "app": canonical}


def _media_and_volume(payload: dict[str, Any], root: Path) -> dict[str, Any]:
    raw_action = str(payload.get("action") or "").strip().lower()
    action_map = {
        "volume": "set_volume",
        "set_volume": "set_volume",
        "mute": "mute",
        "unmute": "unmute",
        "play_pause": "play_pause",
        "play": "play_pause",
        "pause": "play_pause",
        "next": "next",
        "previous": "previous",
    }
    action = action_map.get(raw_action)
    if action is None:
        raise DeviceWorkerError(
            "invalid_arguments",
            "action must be one of: set_volume, mute, unmute, play_pause, next, previous.",
        )

    try:
        if action == "set_volume":
            level = _coerce_int(payload.get("level"), default=None)
            if level is None or level < 0 or level > 100:
                raise DeviceWorkerError(
                    "invalid_arguments", "Volume level must be an integer between 0 and 100."
                )
            subprocess.run(
                ["osascript", "-e", f"set volume output volume {level}"],
                check=True,
                timeout=5,
            )
            return {"status": "ok", "action": action, "level": level}

        if action == "mute":
            subprocess.run(
                ["osascript", "-e", "set volume with output muted"],
                check=True,
                timeout=5,
            )
            return {"status": "ok", "action": action}

        if action == "unmute":
            subprocess.run(
                ["osascript", "-e", "set volume without output muted"],
                check=True,
                timeout=5,
            )
            return {"status": "ok", "action": action}

        if action == "play_pause":
            subprocess.run(
                [
                    "osascript",
                    "-e",
                    'if application "Spotify" is running then tell application "Spotify" to playpause',
                    "-e",
                    'if application "Music" is running then tell application "Music" to playpause',
                ],
                check=True,
                timeout=5,
            )
            return {"status": "ok", "action": action}

        track_cmd = "next track" if action == "next" else "previous track"
        subprocess.run(
            [
                "osascript",
                "-e",
                f'if application "Spotify" is running then tell application "Spotify" to {track_cmd}',
                "-e",
                f'if application "Music" is running then tell application "Music" to {track_cmd}',
            ],
            check=True,
            timeout=5,
        )
        return {"status": "ok", "action": action}
    except DeviceWorkerError:
        raise
    except (OSError, subprocess.SubprocessError) as exc:
        raise DeviceWorkerError(
            "execution_failed", f"macOS media/volume control failed: {exc!s}"
        ) from exc


def _run_shortcut(payload: dict[str, Any], root: Path) -> dict[str, Any]:
    shortcut_name = str(payload.get("shortcut_name") or "").strip()
    if (
        not shortcut_name
        or len(shortcut_name) > 120
        or not re.fullmatch(r"[A-Za-z0-9 _.\-()]+", shortcut_name)
    ):
        raise DeviceWorkerError(
            "invalid_arguments",
            "Invalid shortcut_name. Use alphanumeric characters, spaces, hyphens, or underscores.",
        )
    try:
        res = subprocess.run(
            ["shortcuts", "run", shortcut_name],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        return {
            "status": "executed",
            "shortcut": shortcut_name,
            "output": (res.stdout or "").strip(),
        }
    except (OSError, subprocess.SubprocessError) as exc:
        raise DeviceWorkerError(
            "execution_failed", f"Failed to run shortcut '{shortcut_name}': {exc!s}"
        ) from exc


def _capture_screen(payload: dict[str, Any], root: Path) -> dict[str, Any]:
    ts = int(time.time())
    fd, tmp_str = tempfile.mkstemp(prefix=f"pixie_screen_{ts}_", suffix=".jpg")
    os.close(fd)
    tmp_path = Path(tmp_str)
    try:
        subprocess.run(
            ["screencapture", "-x", "-t", "jpg", str(tmp_path)],
            check=True,
            timeout=15,
        )
        raw_bytes = tmp_path.read_bytes()
        if not raw_bytes:
            raise DeviceWorkerError("execution_failed", "Screenshot capture returned empty image.")
        return {
            "filename": f"mac_screen_{ts}.jpg",
            "mime_type": "image/jpeg",
            "size_bytes": len(raw_bytes),
            "content_base64": base64.b64encode(raw_bytes).decode("ascii"),
        }
    except DeviceWorkerError:
        raise
    except (OSError, subprocess.SubprocessError) as exc:
        raise DeviceWorkerError(
            "execution_failed", f"Failed to capture Mac screen: {exc!s}"
        ) from exc
    finally:
        tmp_path.unlink(missing_ok=True)


_JXA_DATE_HELPER = """
function toLocalISOString(date) {
    if (!date) return null;
    var tzo = -date.getTimezoneOffset(),
        dif = tzo >= 0 ? '+' : '-',
        pad = function(num) { return (num < 10 ? '0' : '') + num; };
    return date.getFullYear() +
        '-' + pad(date.getMonth() + 1) +
        '-' + pad(date.getDate()) +
        'T' + pad(date.getHours()) +
        ':' + pad(date.getMinutes()) +
        ':' + pad(date.getSeconds()) +
        dif + pad(Math.floor(Math.abs(tzo) / 60)) +
        ':' + pad(Math.abs(tzo) % 60);
}
"""


def _run_macos_jxa(script: str, *, domain: str) -> Any:
    """Runs a read-only macOS JXA script via osascript and returns parsed JSON."""
    wrapped_script = f"""
    function run() {{
        try {{
            {script}
        }} catch(err) {{
            return JSON.stringify({{error: err.message || err.toString()}});
        }}
    }}
    """
    try:
        res = subprocess.run(
            ["osascript", "-l", "JavaScript", "-e", wrapped_script],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except subprocess.TimeoutExpired as exc:
        raise DeviceWorkerError("timeout", "macOS integration timed out.") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise DeviceWorkerError(
            f"{domain}_integration_error",
            "macOS integration failed (underlying details scrubbed for privacy).",
        ) from exc

    if res.returncode != 0:
        raise DeviceWorkerError(
            f"{domain}_integration_error",
            "macOS integration failed (underlying details scrubbed for privacy).",
        )

    output = (res.stdout or "").strip()
    if not output:
        return []
    try:
        parsed = json.loads(output)
    except json.JSONDecodeError as exc:
        raise DeviceWorkerError(
            f"{domain}_parse_error",
            f"Failed to parse macOS {domain} output (content scrubbed).",
        ) from exc

    if isinstance(parsed, dict) and "error" in parsed:
        raise DeviceWorkerError(
            f"{domain}_error",
            f"{domain.capitalize()} operation failed (details scrubbed).",
        )
    return parsed


def _list_events(payload: dict[str, Any], root: Path) -> list[dict[str, Any]]:
    days_ahead = _coerce_int(payload.get("days_ahead"), default=7)
    if days_ahead is None or days_ahead < 1 or days_ahead > 365:
        raise DeviceWorkerError(
            "invalid_arguments", "days_ahead must be between 1 and 365."
        )
    script = f"""
    {_JXA_DATE_HELPER}
    var app = Application('Calendar');
    var now = new Date();
    var endDate = new Date(now.getTime() + {days_ahead} * 24 * 60 * 60 * 1000);
    var allEvents = [];
    var calendars = app.calendars();
    for (var i = 0; i < calendars.length; i++) {{
        var cal = calendars[i];
        var evts = cal.events.whose({{
            _and: [
                {{ startDate: {{ '>=': now }} }},
                {{ startDate: {{ '<=': endDate }} }}
            ]
        }})();
        for (var j = 0; j < evts.length; j++) {{
            var ev = evts[j];
            allEvents.push({{
                id: ev.id(),
                title: ev.summary(),
                start: toLocalISOString(ev.startDate()),
                end: toLocalISOString(ev.endDate()),
                location: ev.location() || "",
                calendar: cal.name()
            }});
        }}
    }}
    return JSON.stringify(allEvents);
    """
    result = _run_macos_jxa(script, domain="calendar")
    return result if isinstance(result, list) else []


def _list_reminders(payload: dict[str, Any], root: Path) -> list[dict[str, Any]]:
    script = """
    var app = Application('Reminders');
    var allReminders = [];
    var lists = app.lists();
    for (var i = 0; i < lists.length; i++) {
        var list = lists[i];
        var rems = list.reminders();
        for (var j = 0; j < rems.length; j++) {
            var r = rems[j];
            if (!r.completed()) {
                var due = r.dueDate();
                var p = r.priority();
                var prioStr = null;
                if (p >= 1 && p <= 4) prioStr = "HIGH";
                else if (p >= 5 && p <= 8) prioStr = "MEDIUM";
                else if (p === 9) prioStr = "LOW";
                allReminders.push({
                    id: r.id(),
                    title: r.name(),
                    due_date: due ? due.toISOString() : null,
                    priority: prioStr,
                    notes: r.body() || "",
                    list: list.name()
                });
            }
        }
    }
    return JSON.stringify(allReminders);
    """
    result = _run_macos_jxa(script, domain="reminders")
    return result if isinstance(result, list) else []


_ACTION_HANDLERS = {
    "list_directory": _list_directory,
    "get_file_metadata": _get_file_metadata,
    "read_file": _read_file,
    "search_files": _search_files,
    "fetch_file": _fetch_file,
    "grab_file": _grab_file,
    "write_file": _write_file,
    "write_binary_file": _write_binary_file,
    "create_directory": _create_directory,
    "move_file": _move_file,
    "delete_file": _delete_file,
    "push_link": _push_link,
    "sync_clipboard": _sync_clipboard,
    "write_chunk_init": _write_chunk_init,
    "write_chunk_part": _write_chunk_part,
    "write_chunk_commit": _write_chunk_commit,
    "read_chunk_init": _read_chunk_init,
    "read_chunk_part": _read_chunk_part,
    "open_app": _open_app,
    "media_and_volume": _media_and_volume,
    "run_shortcut": _run_shortcut,
    "capture_screen": _capture_screen,
    "list_events": _list_events,
    "list_reminders": _list_reminders,
}


def execute_device_action(
    action: str,
    payload: dict[str, Any],
    *,
    root: Path | None = None,
    device_id: str | None = None,
) -> Any:
    handler = _ACTION_HANDLERS.get(action)
    if handler is None:
        raise DeviceWorkerError("unsupported_action", f"Unsupported action '{action}'.")
    if action in _MAC_ONLY_ACTIONS:
        if device_id is not None and device_id != "mac":
            raise DeviceWorkerError(
                "unsupported_platform",
                f"Action '{action}' is restricted to device_id='mac'.",
            )
        if platform.system().lower() != "darwin":
            raise DeviceWorkerError(
                "unsupported_platform",
                f"Action '{action}' requires macOS.",
            )
    resolved_root = (root or get_device_root()).resolve()
    return handler(payload, resolved_root)


def handle_relay_message(
    raw_message: dict[str, Any],
    *,
    root: Path | None = None,
    device_id: str | None = None,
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
        data = execute_device_action(action, payload, root=root, device_id=device_id)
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
                            handle_relay_message,
                            msg,
                            root=resolved_root,
                            device_id=device_id,
                        )
                    else:
                        reply = handle_relay_message(
                            msg, root=resolved_root, device_id=device_id
                        )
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
