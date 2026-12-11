import base64
import binascii
import datetime
import fnmatch
import mimetypes
import os
import re
from pathlib import Path
from typing import Any

from backend.devices.relay import (
    DEFAULT_RELAY_TIMEOUT_SECONDS,
    DEFAULT_TRANSFER_TIMEOUT_SECONDS,
    DeviceRelayError,
    device_relay,
    normalize_remote_storage_path,
    normalize_storage_device_id,
    should_default_to_mac_relay,
)
from backend.tools.base import BaseTool
from backend.tools.execution import ActionExecutionError, ExecutionContext
from backend.tools.file_transfer import MAX_TRANSFER_BYTES, transfer_store
from backend.tools.permissions import PermissionLevel

MAX_LIST_ENTRIES = 25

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


def _normalize_fuzzy_name(value: str) -> str:
    unescaped = re.sub(r"\\(.)", r"\1", value)
    return re.sub(r"[\s_-]+", "", unescaped).lower()


def _normalize_local_path(path_value: Any) -> str:
    if path_value is None:
        return "."
    cleaned = str(path_value).strip()
    if cleaned in ("", ".", "/", "~", "~/"):
        return "."
    if cleaned.startswith("~/"):
        return cleaned[2:].lstrip("/") or "."
    return cleaned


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


def get_allowed_root() -> Path:
    """
    Returns the absolute path of the allowed filesystem root.
    Defaults to ~/Documents/PIXIE_Workspace (auto-created if missing) when
    PIXIE_ALLOWED_FS_ROOT is unset so source code and credentials are not exposed.
    """
    env_root = os.getenv("PIXIE_ALLOWED_FS_ROOT")
    if env_root:
        root = Path(os.path.expanduser(env_root)).resolve()
    else:
        root = Path(os.path.expanduser("~/Documents/PIXIE_Workspace")).resolve()
        root.mkdir(parents=True, exist_ok=True)
    return root


def is_sensitive_path(path: Path) -> bool:
    """
    Returns True if the path represents a sensitive file or directory that must not be accessed.
    """
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path

    name = path.name.lower()
    lower_parts = {part.lower() for part in path.parts}
    resolved_lower_parts = {part.lower() for part in resolved.parts}
    all_parts = lower_parts | resolved_lower_parts

    # Block sensitive hidden directories anywhere in the path
    if {".git", ".ssh", ".aws", ".gnupg", ".env"} & all_parts:
        return True

    # Block explicit home-directory sensitive folders even via symlinks or ~ expansion
    for home_rel in ("~/.ssh", "~/.aws", "~/.gnupg"):
        sens_dir = Path(os.path.expanduser(home_rel)).resolve()
        if resolved == sens_dir or resolved.is_relative_to(sens_dir):
            return True

    # Exact matches
    if name in [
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
    ]:
        return True

    # Patterns
    sensitive_patterns = [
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
    ]

    for pattern in sensitive_patterns:
        if fnmatch.fnmatch(name, pattern):
            return True

    return False


def resolve_and_validate_path(path_str: str, check_sensitive: bool = True) -> Path:
    """
    Resolves a relative or absolute path and ensures it falls strictly within the allowed root.
    Returns the resolved Path object. Raises ActionExecutionError if validation fails.
    """
    root = get_allowed_root()

    # Expand user home if someone sends ~
    path_str = os.path.expanduser(path_str)

    # If path is absolute, it will be evaluated relative to /, otherwise relative to root
    if os.path.isabs(path_str):
        target_path = Path(path_str).resolve()
    else:
        target_path = (root / path_str).resolve()

    try:
        # Check if the target is relative to root. This will throw ValueError if not.
        target_path.relative_to(root)
    except ValueError:
        raise ActionExecutionError(
            "permission_denied",
            f"Path '{path_str}' resolves outside the allowed root directory.",
        )

    if check_sensitive and is_sensitive_path(target_path):
        raise ActionExecutionError(
            "permission_denied",
            "Access to this path is restricted by the sensitive file policy.",
        )

    return target_path


def to_relative_path(path: Path) -> str:
    """Converts a resolved absolute path back to a relative string representation from the root."""
    root = get_allowed_root()
    return str(path.relative_to(root))


def validate_remote_path(path_str: Any) -> str:
    """Validates and normalizes a path intended for a remote device worker."""
    normalized = normalize_remote_storage_path(path_str)
    if "\x00" in normalized:
        raise ActionExecutionError("permission_denied", "Invalid null byte in path.")
    parts = Path(normalized.replace("\\", "/")).parts
    if ".." in parts:
        raise ActionExecutionError(
            "permission_denied",
            f"Path '{path_str}' cannot contain parent directory traversal ('..').",
        )
    if normalized != "." and is_sensitive_path(Path(normalized)):
        raise ActionExecutionError(
            "permission_denied",
            "Access to this path is restricted by the sensitive file policy.",
        )
    return normalized


def resolve_tool_target_device(
    target_device: str | None, kwargs: dict[str, Any]
) -> str | None:
    """
    Resolves target_device / device_id before executing a storage tool.
    Normalizes Mac aliases, empty strings, explicit None/device_id, and Render
    hostnames to 'mac'; defaults to 'mac' when connected or running on Render.
    """
    has_device_id = "device_id" in kwargs
    device_id_val = kwargs.pop("device_id", None)
    if target_device is not None:
        return normalize_storage_device_id(target_device)
    if has_device_id:
        return normalize_storage_device_id(device_id_val)
    if should_default_to_mac_relay():
        return "mac"
    return None


def execute_remote_storage_action(
    context: ExecutionContext,
    target_device: str,
    action: str,
    payload: dict[str, Any],
    timeout_seconds: float = DEFAULT_RELAY_TIMEOUT_SECONDS,
) -> Any:
    """Routes a validated storage operation to a connected device worker via DeviceRelayManager."""
    context.check_cancelled()
    try:
        return device_relay.send_request_sync(
            target_device,
            action=action,
            payload=payload,
            timeout_seconds=timeout_seconds,
        )
    except DeviceRelayError as exc:
        raise ActionExecutionError(exc.code, exc.message) from exc


class ListDirectoryTool(BaseTool):
    requires_storage_passcode = True

    @property
    def name(self) -> str:
        return "list_directory"

    @property
    def description(self) -> str:
        return (
            "Lists up to 25 newest entries (sorted by newest modification time first) "
            "in a directory, returning entries, total_count, and truncated flag."
        )

    @property
    def schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "The directory path to list.",
                },
                "include_hidden": {
                    "type": "boolean",
                    "description": "Whether to include hidden files/directories (starting with '.'). Defaults to false.",
                },
                "limit": {
                    "type": "integer",
                    "description": f"Optional max entries to return (1-{MAX_LIST_ENTRIES}, defaults to {MAX_LIST_ENTRIES}).",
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
        return PermissionLevel.SAFE

    @property
    def timeout_seconds(self) -> int:
        return 5

    def execute(
        self, context: ExecutionContext, target_device: str | None = None, **kwargs
    ) -> Any:
        target_device = resolve_tool_target_device(target_device, kwargs)
        raw_path = (
            kwargs.get("path") if "path" in kwargs else kwargs.get("directory", ".")
        )
        include_hidden = _coerce_bool(kwargs.get("include_hidden"), default=False)
        raw_limit = kwargs.get("limit")
        effective_limit = _parse_list_limit(raw_limit)

        if target_device:
            clean_path = validate_remote_path(raw_path)
            payload: dict[str, Any] = {
                "path": clean_path,
                "include_hidden": include_hidden,
            }
            if raw_limit is not None:
                payload["limit"] = effective_limit
            return execute_remote_storage_action(
                context,
                target_device,
                "list_directory",
                payload,
            )

        path_str = _normalize_local_path(raw_path)
        target = resolve_and_validate_path(path_str)
        if not target.exists():
            raise ActionExecutionError(
                "not_found", f"Directory '{path_str}' does not exist."
            )
        if not target.is_dir():
            raise ActionExecutionError(
                "not_a_directory", f"'{path_str}' is not a directory."
            )

        collected: list[tuple[float, str, dict[str, Any]]] = []
        try:
            with os.scandir(target) as it:
                for entry in it:
                    context.check_cancelled()
                    if not include_hidden and entry.name.startswith("."):
                        continue
                    if is_sensitive_path(Path(entry.path)):
                        continue
                    try:
                        stat = entry.stat()
                        mtime = stat.st_mtime
                        entry_type = "directory" if entry.is_dir() else "file"
                        item: dict[str, Any] = {
                            "name": entry.name,
                            "type": entry_type,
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
        except PermissionError:
            raise ActionExecutionError(
                "permission_denied",
                f"Permission denied accessing directory '{path_str}'.",
            )

        collected.sort(key=lambda row: (-row[0], row[1]))
        total_count = len(collected)
        entries = [row[2] for row in collected[:effective_limit]]
        return {
            "entries": entries,
            "total_count": total_count,
            "truncated": total_count > effective_limit,
        }


class GetFileMetadataTool(BaseTool):
    requires_storage_passcode = True

    @property
    def name(self) -> str:
        return "get_file_metadata"

    @property
    def description(self) -> str:
        return "Gets metadata (size, modification time, type) for a specific file or directory."

    @property
    def schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "The file or directory path.",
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
        return PermissionLevel.SAFE

    @property
    def timeout_seconds(self) -> int:
        return 2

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
                "get_file_metadata",
                {"path": clean_path},
            )
        target = resolve_and_validate_path(path_str)

        if not target.exists():
            raise ActionExecutionError(
                "not_found", f"Path '{path_str}' does not exist."
            )

        try:
            stat = target.stat()
            entry_type = "directory" if target.is_dir() else "file"

            meta = {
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
        except PermissionError:
            raise ActionExecutionError(
                "permission_denied", f"Permission denied accessing '{path_str}'."
            )


class ReadFileTool(BaseTool):
    requires_storage_passcode = True
    MAX_FILE_SIZE = 50 * 1024  # 50 KB

    @property
    def name(self) -> str:
        return "read_file"

    @property
    def description(self) -> str:
        return "Reads the text contents of a file. Rejects binary files. Output is truncated if too large."

    @property
    def schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "The file path to read."},
                "target_device": {
                    "type": "string",
                    "description": "Optional target device ID or alias (e.g., 'mac', 's24', 's23u'). Omit for local server storage.",
                },
            },
            "required": ["path"],
        }

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.SAFE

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
                "read_file",
                {"path": clean_path},
            )
        target = resolve_and_validate_path(path_str)

        if not target.exists():
            raise ActionExecutionError(
                "not_found", f"File '{path_str}' does not exist."
            )
        if not target.is_file():
            raise ActionExecutionError("not_a_file", f"'{path_str}' is not a file.")

        try:
            # Check size limit
            stat = target.stat()
            if (
                stat.st_size > self.MAX_FILE_SIZE * 10
            ):  # Hard reject for very large files
                raise ActionExecutionError(
                    "file_too_large",
                    f"File '{path_str}' is {stat.st_size} bytes, which exceeds the absolute maximum read size.",
                )

            # Read bytes to check for null bytes (binary heuristic)
            with open(target, "rb") as f:
                content_bytes = f.read(self.MAX_FILE_SIZE + 1)

            if b"\x00" in content_bytes:
                raise ActionExecutionError(
                    "binary_file",
                    f"File '{path_str}' appears to be a binary file and cannot be read.",
                )

            # Decode text
            text = content_bytes.decode("utf-8", errors="replace")

            if len(content_bytes) > self.MAX_FILE_SIZE:
                # Truncate
                text = (
                    text[: self.MAX_FILE_SIZE]
                    + "\n\n[TRUNCATED: File exceeded 50KB limit]"
                )

            return text

        except PermissionError:
            raise ActionExecutionError(
                "permission_denied", f"Permission denied reading '{path_str}'."
            )


class SearchFilesTool(BaseTool):
    requires_storage_passcode = True
    MAX_RESULTS = 50
    MAX_DEPTH = 5

    @property
    def name(self) -> str:
        return "search_files"

    @property
    def description(self) -> str:
        return "Recursively searches for files matching a filename regex query within a directory."

    @property
    def schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "The directory path to start searching in.",
                },
                "query": {
                    "type": "string",
                    "description": "A regular expression to match filenames against.",
                },
                "include_hidden": {
                    "type": "boolean",
                    "description": "Whether to search inside hidden directories or match hidden files. Defaults to false.",
                },
                "target_device": {
                    "type": "string",
                    "description": "Optional target device ID or alias (e.g., 'mac', 's24', 's23u'). Omit for local server storage.",
                },
            },
            "required": ["path", "query"],
        }

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.SAFE

    @property
    def timeout_seconds(self) -> int:
        return 15

    def execute(
        self, context: ExecutionContext, target_device: str | None = None, **kwargs
    ) -> Any:
        target_device = resolve_tool_target_device(target_device, kwargs)
        raw_path = (
            kwargs.get("path") if "path" in kwargs else kwargs.get("directory", ".")
        )
        query = kwargs.get("query", "")
        include_hidden = _coerce_bool(kwargs.get("include_hidden"), default=False)

        if target_device:
            clean_path = validate_remote_path(raw_path)
            try:
                re.compile(query, re.IGNORECASE)
            except re.error as e:
                raise ActionExecutionError(
                    "invalid_query", f"Invalid regex query: {e!s}"
                )
            return execute_remote_storage_action(
                context,
                target_device,
                "search_files",
                {
                    "path": clean_path,
                    "query": query,
                    "include_hidden": bool(include_hidden),
                },
            )

        path_str = _normalize_local_path(raw_path)
        target = resolve_and_validate_path(path_str)
        if not target.exists():
            raise ActionExecutionError(
                "not_found", f"Directory '{path_str}' does not exist."
            )
        if not target.is_dir():
            raise ActionExecutionError(
                "not_a_directory", f"'{path_str}' is not a directory."
            )

        try:
            pattern = re.compile(query, re.IGNORECASE)
        except re.error as e:
            raise ActionExecutionError("invalid_query", f"Invalid regex query: {e!s}")
        norm_query = _normalize_fuzzy_name(query)

        results = []
        target_parts_len = len(target.resolve().parts)

        # Use os.walk for efficiency and loop detection (though pathlib has rglob, os.walk is better for cancellation checking)
        try:
            for root, dirs, files in os.walk(target, followlinks=True):
                context.check_cancelled()

                # Check depth
                current_depth = len(Path(root).resolve().parts) - target_parts_len
                if current_depth >= self.MAX_DEPTH:
                    dirs[:] = []
                    continue

                # Skip heavy/hidden directories cleanly before recursing
                dirs[:] = [
                    d
                    for d in dirs
                    if d.lower() not in HEAVY_SKIP_DIRS
                    and (include_hidden or not d.startswith("."))
                ]

                # We need to manually validate symlinked directories to prevent escaping the root
                safe_dirs = []
                for d in dirs:
                    try:
                        dir_path = Path(root) / d
                        resolve_and_validate_path(str(dir_path))
                        safe_dirs.append(d)
                    except ActionExecutionError:
                        # Symlink points outside, skip
                        pass
                dirs[:] = safe_dirs

                for f in files:
                    if not include_hidden and f.startswith("."):
                        continue
                    if pattern.search(f) or (
                        norm_query and norm_query in _normalize_fuzzy_name(f)
                    ):
                        full_path = Path(root) / f
                        try:
                            # Verify symlinked files
                            resolve_and_validate_path(str(full_path))
                            results.append(to_relative_path(full_path))
                            if len(results) >= self.MAX_RESULTS:
                                return {
                                    "results": results,
                                    "warning": f"TRUNCATED: Maximum of {self.MAX_RESULTS} results reached.",
                                }
                        except ActionExecutionError:
                            # Exclude files outside root
                            pass
        except PermissionError:
            pass  # Ignore permission errors during traversal

        return {"results": results}


class GrabFileTool(BaseTool):
    requires_storage_passcode = True

    @property
    def name(self) -> str:
        return "grab_file"

    @property
    def description(self) -> str:
        return (
            "Fetches a file (images, PDFs, docs, any binary up to 15 MB) from the user's "
            "Mac or other device and attaches it for direct preview and download on the phone. "
            "Set latest=true with a folder path (and optional pattern) to grab the newest matching "
            "file directly without listing thousands of filenames. Use this instead of read_file "
            "whenever the user says grab, fetch, get me, or send to my phone."
        )

    @property
    def schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": (
                        "Filename, relative path, or folder path on the device "
                        "(e.g. 'day 8.png', 'Desktop/day 8.png', or 'DCIM/Camera' when latest=true)."
                    ),
                },
                "latest": {
                    "type": "boolean",
                    "description": (
                        "When true (or when path is a directory/glob), grabs the single newest "
                        "matching file by modification time without dumping directory contents."
                    ),
                },
                "pattern": {
                    "type": "string",
                    "description": (
                        "Optional filename glob, extension, or media filter when grabbing the latest "
                        "file (e.g. '*.jpg', '.pdf', 'photo', 'image', 'video', or 'screenshot')."
                    ),
                },
                "target_device": {
                    "type": "string",
                    "description": "Target device ID (always 'mac' for Mac/MacBook/laptop, 's24', 's23u').",
                },
            },
            "required": ["path"],
        }

    @property
    def permission(self) -> PermissionLevel:
        return PermissionLevel.SAFE

    @property
    def timeout_seconds(self) -> int:
        return 30

    def _pick_search_match(self, query_name: str, candidates: list[str]) -> str:
        target_norm = _normalize_fuzzy_name(Path(query_name).name)
        for cand in candidates:
            if _normalize_fuzzy_name(Path(cand).name) == target_norm:
                return cand
        return candidates[0]

    @staticmethod
    def _pick_latest_from_listing(
        listing: Any, *, dir_path: str, pattern: str
    ) -> str | None:
        raw_entries = (
            listing.get("entries", [])
            if isinstance(listing, dict)
            else listing
            if isinstance(listing, list)
            else []
        )
        file_entries = [
            e
            for e in raw_entries
            if isinstance(e, dict)
            and e.get("type") == "file"
            and isinstance(e.get("name"), str)
            and _matches_latest_filter(e["name"], pattern)
        ]
        if not file_entries:
            return None
        file_entries.sort(
            key=lambda e: (str(e.get("modified") or ""), str(e.get("name") or "")),
            reverse=True,
        )
        chosen_name = file_entries[0]["name"]
        return chosen_name if dir_path == "." else f"{dir_path.rstrip('/')}/{chosen_name}"

    @staticmethod
    def _find_latest_matching_file_local(
        target_dir: Path, *, path_label: str, pattern: str, include_hidden: bool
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
                        validated = resolve_and_validate_path(str(cand))
                        stat = entry.stat()
                    except (ActionExecutionError, OSError):
                        continue
                    if not _matches_latest_filter(entry.name, pattern):
                        continue
                    if stat.st_mtime > best_mtime or (
                        stat.st_mtime == best_mtime
                        and best_path is not None
                        and entry.name > best_path.name
                    ):
                        best_mtime = stat.st_mtime
                        best_path = validated
        except PermissionError as exc:
            raise ActionExecutionError(
                "permission_denied",
                f"Permission denied accessing directory '{path_label}'.",
            ) from exc

        if best_path is None:
            desc = f" matching '{pattern}'" if pattern else ""
            raise ActionExecutionError(
                "not_found", f"No files{desc} found in '{path_label}'."
            )
        return best_path

    def execute(
        self, context: ExecutionContext, target_device: str | None = None, **kwargs
    ) -> Any:
        raw_path = kwargs.get("path")
        if raw_path is None or str(raw_path).strip() == "":
            for alt_key in ("filename", "directory", "folder"):
                alt_val = kwargs.get(alt_key)
                if alt_val is not None and str(alt_val).strip() != "":
                    raw_path = alt_val
                    break
        if raw_path is None:
            raw_path = ""
        path_str = str(raw_path).strip()
        latest = _coerce_bool(kwargs.get("latest"), default=False)
        pattern = str(
            kwargs.get("pattern")
            or kwargs.get("query")
            or kwargs.get("file_type")
            or ""
        ).strip()
        include_hidden = _coerce_bool(kwargs.get("include_hidden"), default=False)

        if (not path_str or path_str in (".", "/", "~", "~/")) and not latest:
            raise ActionExecutionError(
                "invalid_arguments", "Please specify a filename or file path to grab."
            )

        resolved_device = resolve_tool_target_device(target_device, kwargs)
        if resolved_device is None and device_relay.get_connection("mac") is not None:
            resolved_device = "mac"

        if resolved_device:
            clean_path = validate_remote_path(path_str)
            resolved_path = clean_path
            has_wildcard = any(ch in Path(clean_path).name for ch in "*?[")
            fetched: dict[str, Any] | None = None
            fetch_payload: dict[str, Any] = {
                "path": clean_path,
                "latest": latest or has_wildcard,
                "allow_dir_latest": True,
                "include_hidden": include_hidden,
            }
            if pattern:
                fetch_payload["pattern"] = pattern

            try:
                fetched = execute_remote_storage_action(
                    context,
                    resolved_device,
                    "fetch_file",
                    fetch_payload,
                    timeout_seconds=DEFAULT_TRANSFER_TIMEOUT_SECONDS,
                )
            except ActionExecutionError as exc:
                if exc.code == "not_a_file":
                    listing = execute_remote_storage_action(
                        context,
                        resolved_device,
                        "list_directory",
                        {"path": clean_path, "include_hidden": include_hidden},
                        timeout_seconds=DEFAULT_TRANSFER_TIMEOUT_SECONDS,
                    )
                    picked = self._pick_latest_from_listing(
                        listing, dir_path=clean_path, pattern=pattern
                    )
                    if not picked:
                        raise ActionExecutionError(
                            "not_found",
                            f"No matching files found in '{path_str}' on device '{resolved_device}'.",
                        ) from exc
                    resolved_path = validate_remote_path(picked)
                    fetched = execute_remote_storage_action(
                        context,
                        resolved_device,
                        "fetch_file",
                        {"path": resolved_path},
                        timeout_seconds=DEFAULT_TRANSFER_TIMEOUT_SECONDS,
                    )
                elif exc.code != "not_found":
                    raise

            if fetched is None and has_wildcard:
                parent_dir = str(Path(clean_path).parent)
                dir_clean = "." if parent_dir in ("", ".") else parent_dir
                listing = execute_remote_storage_action(
                    context,
                    resolved_device,
                    "list_directory",
                    {"path": dir_clean, "include_hidden": include_hidden},
                    timeout_seconds=DEFAULT_TRANSFER_TIMEOUT_SECONDS,
                )
                picked = self._pick_latest_from_listing(
                    listing,
                    dir_path=dir_clean,
                    pattern=pattern or Path(clean_path).name,
                )
                if not picked:
                    raise ActionExecutionError(
                        "not_found",
                        f"No files matching '{path_str}' found on device '{resolved_device}'.",
                    )
                resolved_path = validate_remote_path(picked)
                fetched = execute_remote_storage_action(
                    context,
                    resolved_device,
                    "fetch_file",
                    {"path": resolved_path},
                    timeout_seconds=DEFAULT_TRANSFER_TIMEOUT_SECONDS,
                )

            if fetched is None and not latest:
                search_query = Path(clean_path).name or clean_path
                search_res = execute_remote_storage_action(
                    context,
                    resolved_device,
                    "search_files",
                    {
                        "path": ".",
                        "query": re.escape(search_query),
                        "include_hidden": False,
                    },
                    timeout_seconds=DEFAULT_TRANSFER_TIMEOUT_SECONDS,
                )
                candidates = (
                    search_res.get("results", [])
                    if isinstance(search_res, dict)
                    else []
                )
                if not candidates:
                    raise ActionExecutionError(
                        "not_found",
                        f"File '{path_str}' was not found on device '{resolved_device}'.",
                    )
                resolved_path = self._pick_search_match(search_query, candidates)
                clean_resolved = validate_remote_path(resolved_path)
                fetched = execute_remote_storage_action(
                    context,
                    resolved_device,
                    "fetch_file",
                    {"path": clean_resolved},
                    timeout_seconds=DEFAULT_TRANSFER_TIMEOUT_SECONDS,
                )

            if fetched is None:
                raise ActionExecutionError(
                    "not_found",
                    f"No matching files found in '{path_str}' on device '{resolved_device}'.",
                )

            if not isinstance(fetched, dict) or not fetched.get("content_base64"):
                raise ActionExecutionError(
                    "transfer_failed",
                    f"Device '{resolved_device}' returned an invalid file payload.",
                )

            try:
                raw_bytes = base64.b64decode(fetched["content_base64"], validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ActionExecutionError(
                    "transfer_failed", f"Corrupt base64 payload from device: {exc!s}"
                ) from exc

            filename = fetched.get("filename") or Path(resolved_path).name
            mime_type = fetched.get("mime_type") or mimetypes.guess_type(filename)[0]
            record = transfer_store.store_bytes(
                filename=filename, raw_bytes=raw_bytes, mime_type=mime_type
            )
            attachment = transfer_store.build_attachment_payload(record)
            return {
                "transfer_id": record.transfer_id,
                "attachment": attachment,
                "device": resolved_device,
                "source_path": fetched.get("path", resolved_path),
                "message": f"Ready to download '{record.filename}' ({record.size_bytes} bytes).",
            }

        # Local workspace fallback (e.g. unit tests without remote relay)
        local_path_str = _normalize_local_path(path_str)
        target = resolve_and_validate_path(local_path_str)
        if not target.exists() and any(ch in Path(local_path_str).name for ch in "*?["):
            base_pat = Path(local_path_str).name
            parent_part = str(Path(local_path_str).parent)
            dir_str = "." if parent_part in ("", ".") else parent_part
            parent_target = resolve_and_validate_path(dir_str)
            if parent_target.is_dir():
                target = self._find_latest_matching_file_local(
                    parent_target,
                    path_label=dir_str,
                    pattern=pattern or base_pat,
                    include_hidden=include_hidden,
                )
        elif target.exists() and target.is_dir():
            target = self._find_latest_matching_file_local(
                target,
                path_label=local_path_str,
                pattern=pattern,
                include_hidden=include_hidden,
            )

        if not target.exists():
            if latest:
                raise ActionExecutionError(
                    "not_found", f"Directory '{path_str}' does not exist."
                )
            # Fallback local filename search within allowed root
            root = get_allowed_root()
            target_norm = _normalize_fuzzy_name(Path(path_str).name)
            match: Path | None = None
            for walk_root, dirs, files in os.walk(root):
                context.check_cancelled()
                dirs[:] = [
                    d
                    for d in dirs
                    if d.lower() not in HEAVY_SKIP_DIRS and not d.startswith(".")
                ]
                for fname in files:
                    if not fname.startswith(".") and (
                        fname.lower() == Path(path_str).name.lower()
                        or target_norm in _normalize_fuzzy_name(fname)
                    ):
                        cand = Path(walk_root) / fname
                        if not is_sensitive_path(cand):
                            match = cand
                            break
                if match is not None:
                    break
            if match is None:
                raise ActionExecutionError(
                    "not_found", f"File '{path_str}' does not exist."
                )
            target = resolve_and_validate_path(str(match))

        if not target.is_file():
            raise ActionExecutionError("not_a_file", f"'{path_str}' is not a file.")

        if target.stat().st_size > MAX_TRANSFER_BYTES:
            raise ActionExecutionError(
                "file_too_large",
                f"File '{path_str}' exceeds the 15 MB transfer limit.",
            )
        raw_bytes = target.read_bytes()
        mime_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        record = transfer_store.store_bytes(
            filename=target.name, raw_bytes=raw_bytes, mime_type=mime_type
        )
        attachment = transfer_store.build_attachment_payload(record)
        return {
            "transfer_id": record.transfer_id,
            "attachment": attachment,
            "device": "mac",
            "source_path": to_relative_path(target),
            "message": f"Ready to download '{record.filename}' ({record.size_bytes} bytes).",
        }
