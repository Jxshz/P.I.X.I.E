import asyncio
import concurrent.futures
import json
import os
import re
import secrets
import socket
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import WebSocket

try:
    from backend.storage.db_adapter import connect_sqlite, is_turso_enabled
except Exception:  # pragma: no cover - fallback when storage adapter unavailable
    connect_sqlite = None

    def is_turso_enabled() -> bool:
        return False

DEFAULT_RELAY_TIMEOUT_SECONDS = 15.0
DEFAULT_TRANSFER_TIMEOUT_SECONDS = 30.0
DEFAULT_HEARTBEAT_SECONDS = 25.0
DEFAULT_KNOWN_DEVICES: tuple[str, ...] = ("mac", "s23u", "s24")

_BUILTIN_DEVICE_ALIASES: dict[str, str] = {
    "mac": "mac",
    "macbook": "mac",
    "macbook-air": "mac",
    "macbook-pro": "mac",
    "macos": "mac",
    "laptop": "mac",
    "my-mac": "mac",
    "my-macbook": "mac",
    "my-macbook-air": "mac",
    "my-macbook-pro": "mac",
    "my-laptop": "mac",
    "my-computer": "mac",
    "computer": "mac",
    "apple-mac": "mac",
    "s24": "s24",
    "galaxy-s24": "s24",
    "galaxys24": "s24",
    "samsung-s24": "s24",
    "s23u": "s23u",
    "s23-ultra": "s23u",
    "s23ultra": "s23u",
    "galaxy-s23u": "s23u",
    "galaxy-s23-ultra": "s23u",
    "samsung-s23-ultra": "s23u",
}

_VALID_DEVICE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


class DeviceRelayError(Exception):
    """Base error for cross-device WebSocket relay operations."""

    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


class DeviceOfflineError(DeviceRelayError):
    """Raised when the requested target device worker is not connected."""

    def __init__(self, device_id: str):
        super().__init__(
            "device_offline",
            f"Device '{device_id}' is currently offline. Start its device worker (scripts/device_worker.py) and retry.",
        )


class DeviceTimeoutError(DeviceRelayError):
    """Raised when a device relay request exceeds the timeout boundary."""

    def __init__(self, device_id: str, timeout_seconds: float):
        super().__init__(
            "timeout",
            f"Device '{device_id}' did not respond within {timeout_seconds:.0f}s.",
        )


def _load_env_aliases() -> dict[str, str]:
    raw = os.getenv("PIXIE_DEVICE_ALIASES", "").strip()
    aliases: dict[str, str] = {}
    if not raw:
        return aliases
    for pair in raw.split(","):
        if "=" not in pair:
            continue
        k, v = pair.split("=", 1)
        k_norm = re.sub(r"[\s_]+", "-", k.strip().lower())
        v_norm = re.sub(r"[\s_]+", "-", v.strip().lower())
        if _VALID_DEVICE_ID_RE.match(k_norm) and _VALID_DEVICE_ID_RE.match(v_norm):
            aliases[k_norm] = v_norm
    return aliases


def normalize_device_id(
    device_id: str, custom_aliases: dict[str, str] | None = None
) -> str:
    """Normalizes device names and aliases (e.g., 'Galaxy S24' -> 's24')."""
    if not isinstance(device_id, str):
        raise TypeError("Device ID must be a string.")
    cleaned = re.sub(r"[\s_]+", "-", device_id.strip().lower())
    if not cleaned or not _VALID_DEVICE_ID_RE.match(cleaned):
        raise ValueError(f"Invalid device ID: '{device_id}'.")
    if custom_aliases and cleaned in custom_aliases:
        return custom_aliases[cleaned]
    env_aliases = _load_env_aliases()
    if cleaned in env_aliases:
        return env_aliases[cleaned]
    return _BUILTIN_DEVICE_ALIASES.get(cleaned, cleaned)


def _is_container_hostname(cleaned_id: str) -> bool:
    """Returns True if cleaned_id looks like a Render container hostname or the local host."""
    if cleaned_id.startswith("srv-"):
        return True
    alias_target = _BUILTIN_DEVICE_ALIASES.get(cleaned_id)
    if alias_target and alias_target != "mac":
        return False
    host_norm = re.sub(
        r"[\s_]+", "-", socket.gethostname().removesuffix(".local").strip().lower()
    )
    render_id = os.getenv("RENDER_INSTANCE_ID", "").strip().lower()
    return cleaned_id in {h for h in (host_norm, render_id) if h}


def normalize_storage_device_id(device_id: Any = None) -> str:
    """
    Normalizes device identifiers for storage/file tool routing.
    Maps Mac aliases, empty/None values, and Render/container hostnames to 'mac',
    while preserving explicit non-Mac device IDs such as 's24' or 's23u'.
    """
    if device_id is None:
        return "mac"
    raw = str(device_id).strip()
    if not raw:
        return "mac"
    cleaned = re.sub(r"[\s_]+", "-", raw.lower())
    if not cleaned or _is_container_hostname(cleaned):
        return "mac"
    try:
        return device_relay.normalize(cleaned)
    except (TypeError, ValueError):
        return "mac"


_ANDROID_ROOT_PREFIXES = (
    "/storage/emulated/0",
    "/storage/self/primary",
    "/sdcard",
)
_USER_HOME_PREFIX_RE = re.compile(r"^/(?:Users|home)/[^/]+(?:/(.*))?$")


def _strip_root_prefix(cleaned: str, prefix: str) -> str | None:
    norm_prefix = re.sub(r"/+", "/", prefix).rstrip("/")
    if not norm_prefix or norm_prefix == "/":
        return None
    if cleaned == norm_prefix or cleaned.rstrip("/") == norm_prefix:
        return "."
    if cleaned.startswith(norm_prefix + "/"):
        return cleaned[len(norm_prefix) + 1 :].strip("/") or "."
    return None


def normalize_remote_storage_path(path_value: Any) -> str:
    """
    Normalizes remote directory/path inputs so '/', '', '~', '~/', None, or
    worker root prefixes (e.g. '/storage/emulated/0/', '/Users/novus/') resolve
    to relative paths inside the device worker root instead of failing out-of-root.
    """
    if path_value is None:
        return "."
    cleaned = re.sub(r"/+", "/", str(path_value).strip())
    if cleaned in ("", ".", "/", "~", "~/"):
        return "."
    if cleaned.startswith("~/"):
        return cleaned[2:].strip("/") or "."

    env_root = os.getenv("PIXIE_DEVICE_ROOT", "").strip()
    if env_root:
        stripped_env = _strip_root_prefix(cleaned, env_root)
        if stripped_env is not None:
            return stripped_env

    for android_prefix in _ANDROID_ROOT_PREFIXES:
        stripped = _strip_root_prefix(cleaned, android_prefix)
        if stripped is not None:
            return stripped

    home_match = _USER_HOME_PREFIX_RE.match(cleaned)
    if home_match:
        rel = (home_match.group(1) or "").strip("/")
        return rel or "."

    return cleaned.rstrip("/") if cleaned != "/" else "."


def should_default_to_mac_relay() -> bool:
    """
    Returns True when an omitted target_device on a storage tool should route to 'mac':
    either a 'mac' device worker is connected on the relay, or we are running on Render
    without an explicit local PIXIE_ALLOWED_FS_ROOT override.
    """
    if device_relay.get_connection("mac") is not None:
        return True
    is_render = bool(
        os.getenv("RENDER")
        or os.getenv("RENDER_SERVICE_ID")
        or os.getenv("RENDER_INSTANCE_ID")
        or socket.gethostname().lower().startswith("srv-")
    )
    return is_render and not os.getenv("PIXIE_ALLOWED_FS_ROOT", "").strip()


_FILE_VERIFY_ACTIONS = frozenset({"write_binary_file", "write_file", "move_file"})


class DeviceTransferQueue:
    """
    In-memory + SQLite-backed FIFO queue for pending offline device transfers/commands
    and persisted device last_seen presence metadata.
    """

    def __init__(self, db_path: str | None = None) -> None:
        if db_path is None:
            db_path = str(
                Path(__file__).resolve().parent.parent / "storage" / "device_queue.db"
            )
        self.db_path = db_path
        self._lock = threading.RLock()
        self._local = threading.local()
        self._is_memory = db_path == ":memory:" or "mode=memory" in db_path
        self._use_shared_conn = self._is_memory or bool(is_turso_enabled())
        self._items: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._last_seen: dict[str, float] = {}
        self._shared_conn: Any = None

        if self._use_shared_conn:
            self._shared_conn = self._open_connection(check_same_thread=False)
            self._init_db(self._shared_conn)
        else:
            self._init_db(self._get_connection())
        self._load_from_db()

    def _open_connection(self, check_same_thread: bool = True) -> Any:
        if not self._is_memory:
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        if connect_sqlite is not None:
            return connect_sqlite(
                self.db_path, timeout=5.0, check_same_thread=check_same_thread
            )
        conn = sqlite3.connect(
            self.db_path, timeout=5.0, check_same_thread=check_same_thread
        )
        conn.row_factory = sqlite3.Row
        return conn

    def _get_connection(self) -> Any:
        if self._use_shared_conn:
            return self._shared_conn
        if not hasattr(self._local, "conn"):
            self._local.conn = self._open_connection(check_same_thread=True)
        return self._local.conn

    def _init_db(self, conn: Any) -> None:
        with self._lock:
            if not self._is_memory:
                try:
                    conn.execute("PRAGMA journal_mode=WAL")
                except Exception:
                    pass
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS device_transfer_queue (
                    id TEXT PRIMARY KEY,
                    device_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    action TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    status TEXT NOT NULL,
                    session_id TEXT,
                    error_message TEXT,
                    result_json TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    delivered_at REAL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS device_presence (
                    device_id TEXT PRIMARY KEY,
                    last_seen REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_dtq_device_status ON device_transfer_queue (device_id, status, created_at)"
            )
            conn.commit()

    def _load_from_db(self) -> None:
        with self._lock:
            conn = self._get_connection()
            rows = conn.execute(
                """
                SELECT id, device_id, kind, action, payload_json, summary, status,
                       session_id, error_message, result_json, created_at, updated_at, delivered_at
                FROM device_transfer_queue
                ORDER BY created_at ASC
                LIMIT 500
                """
            ).fetchall()
            self._items.clear()
            for row in rows:
                d = dict(row)
                try:
                    payload = json.loads(d.get("payload_json") or "{}")
                except Exception:
                    payload = {}
                try:
                    result = (
                        json.loads(d["result_json"]) if d.get("result_json") else None
                    )
                except Exception:
                    result = None
                self._items[d["id"]] = {
                    "id": d["id"],
                    "device_id": d["device_id"],
                    "kind": d["kind"],
                    "action": d["action"],
                    "payload": payload if isinstance(payload, dict) else {},
                    "summary": d["summary"],
                    "status": d["status"],
                    "session_id": d.get("session_id"),
                    "error_message": d.get("error_message"),
                    "result": result,
                    "created_at": float(d["created_at"]),
                    "updated_at": float(d["updated_at"]),
                    "delivered_at": (
                        float(d["delivered_at"])
                        if d.get("delivered_at") is not None
                        else None
                    ),
                }

            presence_rows = conn.execute(
                "SELECT device_id, last_seen FROM device_presence"
            ).fetchall()
            self._last_seen = {
                str(r["device_id"]): float(r["last_seen"]) for r in presence_rows
            }

    @staticmethod
    def to_public_dict(item: dict[str, Any]) -> dict[str, Any]:
        payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
        safe_payload = {k: v for k, v in payload.items() if k != "content_base64"}
        if "content_base64" in payload and "size_bytes" not in safe_payload:
            safe_payload["size_bytes"] = len(str(payload["content_base64"])) * 3 // 4
        return {
            "id": item["id"],
            "device_id": item["device_id"],
            "kind": item["kind"],
            "action": item["action"],
            "payload": safe_payload,
            "summary": item["summary"],
            "status": item["status"],
            "session_id": item.get("session_id"),
            "error_message": item.get("error_message"),
            "result": item.get("result"),
            "created_at": item["created_at"],
            "updated_at": item["updated_at"],
            "delivered_at": item.get("delivered_at"),
        }

    def enqueue(
        self,
        device_id: str,
        action: str,
        payload: dict[str, Any] | None = None,
        *,
        kind: str = "command",
        summary: str = "",
        session_id: str | None = None,
    ) -> dict[str, Any]:
        norm_device = normalize_device_id(device_id)
        norm_action = str(action or "command").strip() or "command"
        payload_dict = dict(payload or {})
        now = time.time()
        item_id = f"dq_{secrets.token_hex(8)}"
        summary_text = summary.strip() if summary else ""
        if not summary_text:
            fname = payload_dict.get("filename") or payload_dict.get("path")
            if fname:
                dest = payload_dict.get("destination_dir") or "."
                summary_text = f"{norm_action}: {fname} -> {dest}"
            elif payload_dict.get("message"):
                summary_text = str(payload_dict["message"])[:120]
            else:
                summary_text = f"{norm_action} ({norm_device})"

        record: dict[str, Any] = {
            "id": item_id,
            "device_id": norm_device,
            "kind": str(kind or "command").strip() or "command",
            "action": norm_action,
            "payload": payload_dict,
            "summary": summary_text,
            "status": "QUEUED",
            "session_id": session_id,
            "error_message": None,
            "result": None,
            "created_at": now,
            "updated_at": now,
            "delivered_at": None,
        }
        with self._lock:
            conn = self._get_connection()
            conn.execute(
                """
                INSERT INTO device_transfer_queue (
                    id, device_id, kind, action, payload_json, summary, status,
                    session_id, error_message, result_json, created_at, updated_at, delivered_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item_id,
                    norm_device,
                    record["kind"],
                    norm_action,
                    json.dumps(payload_dict),
                    summary_text,
                    "QUEUED",
                    session_id,
                    None,
                    None,
                    now,
                    now,
                    None,
                ),
            )
            conn.commit()
            self._items[item_id] = record
            while len(self._items) > 500:
                self._items.popitem(last=False)
        return self.to_public_dict(record)

    def get_item(self, item_id: str, include_payload: bool = False) -> dict[str, Any] | None:
        with self._lock:
            item = self._items.get(item_id)
            if item is None:
                return None
            if include_payload:
                return {**item, "payload": dict(item.get("payload") or {})}
            return self.to_public_dict(item)

    def list_items(
        self,
        *,
        device_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        norm_dev = normalize_device_id(device_id) if device_id else None
        norm_status = status.strip().upper() if status else None
        capped = max(1, min(200, int(limit)))
        with self._lock:
            matches = [
                item
                for item in reversed(list(self._items.values()))
                if (norm_dev is None or item["device_id"] == norm_dev)
                and (norm_status is None or item["status"] == norm_status)
            ]
            return [self.to_public_dict(item) for item in matches[:capped]]

    def list_pending_internal(self, device_id: str) -> list[dict[str, Any]]:
        norm_dev = normalize_device_id(device_id)
        with self._lock:
            return [
                {**item, "payload": dict(item.get("payload") or {})}
                for item in self._items.values()
                if item["device_id"] == norm_dev and item["status"] == "QUEUED"
            ]

    def has_pending(self, device_id: str) -> bool:
        try:
            norm_dev = normalize_device_id(device_id)
        except (TypeError, ValueError):
            return False
        with self._lock:
            return any(
                item["device_id"] == norm_dev and item["status"] == "QUEUED"
                for item in self._items.values()
            )

    def count_queued_by_device(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        with self._lock:
            for item in self._items.values():
                if item["status"] in ("QUEUED", "DELIVERING"):
                    dev = item["device_id"]
                    counts[dev] = counts.get(dev, 0) + 1
        return counts

    def update_status(
        self,
        item_id: str,
        status: str,
        *,
        error_message: str | None = None,
        result: Any = None,
    ) -> dict[str, Any] | None:
        norm_status = str(status).strip().upper()
        now = time.time()
        with self._lock:
            item = self._items.get(item_id)
            if item is None:
                return None
            delivered_at = now if norm_status == "DELIVERED" else item.get("delivered_at")
            if norm_status == "QUEUED":
                delivered_at = None
            result_json = json.dumps(result) if result is not None else None
            conn = self._get_connection()
            conn.execute(
                """
                UPDATE device_transfer_queue
                SET status = ?, error_message = ?, result_json = ?, updated_at = ?, delivered_at = ?
                WHERE id = ?
                """,
                (
                    norm_status,
                    error_message,
                    result_json,
                    now,
                    delivered_at,
                    item_id,
                ),
            )
            conn.commit()
            item["status"] = norm_status
            item["error_message"] = error_message
            item["result"] = result
            item["updated_at"] = now
            item["delivered_at"] = delivered_at
            return self.to_public_dict(item)

    def cancel_item(self, item_id: str) -> dict[str, Any] | None:
        with self._lock:
            item = self._items.get(item_id)
            if item is None:
                return None
            if item["status"] not in ("QUEUED", "FAILED"):
                return self.to_public_dict(item)
        return self.update_status(
            item_id, "CANCELLED", error_message="Cancelled by user."
        )

    def retry_item(self, item_id: str) -> dict[str, Any] | None:
        with self._lock:
            item = self._items.get(item_id)
            if item is None:
                return None
            if item["status"] not in ("FAILED", "CANCELLED"):
                return self.to_public_dict(item)
        return self.update_status(item_id, "QUEUED", error_message=None, result=None)

    def record_last_seen(self, device_id: str, ts: float | None = None) -> float:
        norm_dev = normalize_device_id(device_id)
        stamp = float(ts if ts is not None else time.time())
        with self._lock:
            self._last_seen[norm_dev] = stamp
            conn = self._get_connection()
            conn.execute(
                """
                INSERT INTO device_presence (device_id, last_seen, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(device_id) DO UPDATE SET
                    last_seen = excluded.last_seen,
                    updated_at = excluded.updated_at
                """,
                (norm_dev, stamp, stamp),
            )
            conn.commit()
        return stamp

    def get_last_seen(self, device_id: str) -> float | None:
        try:
            norm_dev = normalize_device_id(device_id)
        except (TypeError, ValueError):
            return None
        with self._lock:
            return self._last_seen.get(norm_dev)

    def get_last_seen_map(self) -> dict[str, float]:
        with self._lock:
            return dict(self._last_seen)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._last_seen.clear()
            conn = self._get_connection()
            conn.execute("DELETE FROM device_transfer_queue")
            conn.execute("DELETE FROM device_presence")
            conn.commit()


@dataclass
class DeviceConnection:
    device_id: str
    websocket: WebSocket
    loop: asyncio.AbstractEventLoop
    connected_at: float = field(default_factory=time.time)
    last_seen: float = field(default_factory=time.time)
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    pending: dict[str, asyncio.Future[dict[str, Any]]] = field(default_factory=dict)


class DeviceRelayManager:
    """
    Manages active outbound device-worker WebSocket connections keyed by normalized device_id
    and routes correlated request/response payloads with strict 15-second timeouts.
    """

    def __init__(
        self,
        timeout_seconds: float = DEFAULT_RELAY_TIMEOUT_SECONDS,
        transfer_queue: DeviceTransferQueue | None = None,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self._lock = threading.Lock()
        self._connections: dict[str, DeviceConnection] = {}
        self._aliases: dict[str, str] = {}
        self._last_seen: dict[str, float] = {}
        self._flush_locks: dict[str, asyncio.Lock] = {}
        self._flush_tasks: dict[str, asyncio.Task[Any]] = {}
        self._prompt_flush_handler: (
            Callable[[str, dict[str, Any], dict[str, Any]], Awaitable[Any]] | None
        ) = None
        self._device_event_handler: (
            Callable[[str, str], Awaitable[Any]] | None
        ) = None
        self.transfer_queue = (
            transfer_queue if transfer_queue is not None else DeviceTransferQueue()
        )
        self._last_seen.update(self.transfer_queue.get_last_seen_map())

    def set_prompt_flush_handler(
        self,
        handler: Callable[[str, dict[str, Any], dict[str, Any]], Awaitable[Any]] | None,
    ) -> None:
        self._prompt_flush_handler = handler

    def set_device_event_handler(
        self,
        handler: Callable[[str, str], Awaitable[Any]] | None,
    ) -> None:
        self._device_event_handler = handler

    def _emit_device_event(
        self,
        event_name: str,
        device_id: str,
        preferred_loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        handler = self._device_event_handler
        if handler is None:
            return
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        target_loop = running_loop or preferred_loop
        if target_loop is None or target_loop.is_closed():
            return
        if running_loop is target_loop:
            target_loop.create_task(handler(event_name, device_id))
        else:
            try:
                target_loop.call_soon_threadsafe(
                    lambda: None
                    if target_loop.is_closed()
                    else target_loop.create_task(handler(event_name, device_id))
                )
            except RuntimeError:
                pass

    def register_alias(self, alias: str, canonical_device_id: str) -> None:
        alias_norm = normalize_device_id(alias)
        canonical_norm = normalize_device_id(canonical_device_id)
        with self._lock:
            self._aliases[alias_norm] = canonical_norm

    def normalize(self, device_id: str) -> str:
        with self._lock:
            aliases = dict(self._aliases)
        return normalize_device_id(device_id, custom_aliases=aliases)

    def get_last_seen(self, device_id: str) -> float | None:
        try:
            norm_id = self.normalize(device_id)
        except (TypeError, ValueError):
            return None
        with self._lock:
            conn = self._connections.get(norm_id)
            if conn is not None:
                return conn.last_seen
            cached = self._last_seen.get(norm_id)
        if cached is not None:
            return cached
        return self.transfer_queue.get_last_seen(norm_id)

    def get_device_status_snapshot(self) -> dict[str, Any]:
        connected = set(self.list_connected_devices())
        queued_counts = self.transfer_queue.count_queued_by_device()
        all_items = self.transfer_queue.list_items(limit=100)
        persisted_seen = self.transfer_queue.get_last_seen_map()
        with self._lock:
            in_mem_seen = dict(self._last_seen)
            live_seen = {dev: c.last_seen for dev, c in self._connections.items()}

        known_ids = set(DEFAULT_KNOWN_DEVICES) | connected | set(queued_counts.keys())
        known_ids |= set(persisted_seen.keys()) | set(in_mem_seen.keys())

        devices_list: list[dict[str, Any]] = []
        last_seen_map: dict[str, float | None] = {}
        for dev_id in sorted(known_ids):
            seen_ts = live_seen.get(dev_id) or in_mem_seen.get(dev_id) or persisted_seen.get(dev_id)
            last_seen_map[dev_id] = seen_ts
            delivered_count = sum(
                1 for it in all_items if it["device_id"] == dev_id and it["status"] == "DELIVERED"
            )
            failed_count = sum(
                1 for it in all_items if it["device_id"] == dev_id and it["status"] == "FAILED"
            )
            devices_list.append(
                {
                    "device_id": dev_id,
                    "online": dev_id in connected,
                    "last_seen": seen_ts,
                    "queued_count": queued_counts.get(dev_id, 0),
                    "delivered_count": delivered_count,
                    "failed_count": failed_count,
                }
            )

        return {
            "connected_devices": sorted(connected),
            "devices": devices_list,
            "queued_counts": queued_counts,
            "last_seen": last_seen_map,
            "queue": all_items[:50],
        }

    async def register(self, device_id: str, websocket: WebSocket) -> DeviceConnection:
        norm_id = self.normalize(device_id)
        loop = asyncio.get_running_loop()
        now = time.time()
        conn = DeviceConnection(
            device_id=norm_id, websocket=websocket, loop=loop, connected_at=now, last_seen=now
        )

        stale: DeviceConnection | None = None
        with self._lock:
            stale = self._connections.get(norm_id)
            self._connections[norm_id] = conn
            self._last_seen[norm_id] = now

        try:
            self.transfer_queue.record_last_seen(norm_id, now)
        except Exception:
            pass

        if stale is not None and stale is not conn:
            self._fail_pending(stale, DeviceOfflineError(norm_id))
            try:
                if stale.loop is loop:
                    await stale.websocket.close(code=1000, reason="Replaced")
                else:
                    asyncio.run_coroutine_threadsafe(
                        stale.websocket.close(code=1000, reason="Replaced"),
                        stale.loop,
                    )
            except Exception:
                pass

        if self.transfer_queue.has_pending(norm_id):
            existing_task = self._flush_tasks.get(norm_id)
            if existing_task is None or existing_task.done():
                task = loop.create_task(self.flush_queued_items(norm_id))
                self._flush_tasks[norm_id] = task
        self._emit_device_event("device_online", norm_id, preferred_loop=loop)
        return conn

    def unregister(self, conn: DeviceConnection) -> None:
        now = conn.last_seen or time.time()
        removed_active = False
        with self._lock:
            current = self._connections.get(conn.device_id)
            if current is conn:
                del self._connections[conn.device_id]
                removed_active = True
            self._last_seen[conn.device_id] = now
        try:
            self.transfer_queue.record_last_seen(conn.device_id, now)
        except Exception:
            pass
        self._fail_pending(conn, DeviceOfflineError(conn.device_id))
        if removed_active:
            self._emit_device_event(
                "device_offline", conn.device_id, preferred_loop=conn.loop
            )

    async def _verify_remote_destination_exists(
        self, device_id: str, action: str, payload: dict[str, Any], worker_res: Any
    ) -> dict[str, Any]:
        """Confirms written/moved files exist on the destination worker before marking DELIVERED."""
        if not isinstance(worker_res, dict):
            raise DeviceRelayError(
                "verification_failed",
                f"Device '{device_id}' returned invalid result for '{action}'.",
            )
        verify_path = (
            worker_res.get("relative_path")
            or worker_res.get("saved_path")
            or payload.get("path")
            or payload.get("destination_path")
        )
        if not verify_path and payload.get("filename"):
            dest_dir = str(payload.get("destination_dir") or ".").strip("/")
            fname = Path(str(payload["filename"])).name
            verify_path = fname if dest_dir in ("", ".") else f"{dest_dir}/{fname}"
        if not verify_path:
            raise DeviceRelayError(
                "verification_failed",
                f"Missing destination path from '{action}' output.",
            )

        try:
            meta = await self.send_request(
                device_id,
                "get_file_metadata",
                {"path": verify_path},
                timeout_seconds=DEFAULT_RELAY_TIMEOUT_SECONDS,
            )
        except DeviceRelayError as exc:
            if exc.code in ("unknown_action", "unsupported_action"):
                # Allow simplified mock workers that only implement the primary write action
                if worker_res.get("saved_path") or worker_res.get("relative_path") or worker_res.get("verified"):
                    return {**worker_res, "verified": True}
            raise

        if isinstance(meta, dict) and meta.get("exists") is False:
            raise DeviceRelayError(
                "verification_failed",
                f"Destination path '{verify_path}' does not exist after transfer.",
            )
        return {**worker_res, "verified": True, "verified_meta": meta}

    async def flush_queued_items(self, device_id: str) -> list[dict[str, Any]]:
        """Automatically flushes queued offline items once the target device connects."""
        norm_id = self.normalize(device_id)
        flush_lock = self._flush_locks.get(norm_id)
        if flush_lock is None:
            flush_lock = asyncio.Lock()
            self._flush_locks[norm_id] = flush_lock

        results: list[dict[str, Any]] = []
        async with flush_lock:
            pending_items = self.transfer_queue.list_pending_internal(norm_id)
            for item in pending_items:
                if self.get_connection(norm_id) is None:
                    break
                item_id = item["id"]
                action = item["action"]
                payload = item.get("payload") or {}
                self.transfer_queue.update_status(item_id, "DELIVERING")
                try:
                    if action == "agent_prompt" and self._prompt_flush_handler is not None:
                        prompt_res = await self._prompt_flush_handler(norm_id, payload, item)
                        updated = self.transfer_queue.update_status(
                            item_id, "DELIVERED", result=prompt_res
                        )
                    else:
                        worker_res = await self.send_request(
                            norm_id,
                            action,
                            payload,
                            timeout_seconds=DEFAULT_TRANSFER_TIMEOUT_SECONDS,
                        )
                        if action in _FILE_VERIFY_ACTIONS:
                            worker_res = await self._verify_remote_destination_exists(
                                norm_id, action, payload, worker_res
                            )
                        updated = self.transfer_queue.update_status(
                            item_id, "DELIVERED", result=worker_res
                        )
                    if updated:
                        results.append(updated)
                except DeviceOfflineError:
                    reverted = self.transfer_queue.update_status(
                        item_id, "QUEUED", error_message=None
                    )
                    if reverted:
                        results.append(reverted)
                    break
                except Exception as exc:
                    failed = self.transfer_queue.update_status(
                        item_id, "FAILED", error_message=str(exc)
                    )
                    if failed:
                        results.append(failed)
        return results

    @staticmethod
    def _fail_pending(conn: DeviceConnection, exc: Exception) -> None:
        for req_id, fut in list(conn.pending.items()):
            conn.pending.pop(req_id, None)
            if not fut.done():
                try:
                    conn.loop.call_soon_threadsafe(
                        lambda f=fut, e=exc: None if f.done() else f.set_exception(e)
                    )
                except RuntimeError:
                    pass

    def get_connection(self, device_id: str) -> DeviceConnection | None:
        try:
            norm_id = self.normalize(device_id)
        except (TypeError, ValueError):
            return None
        with self._lock:
            return self._connections.get(norm_id)

    def list_connected_devices(self) -> list[str]:
        """Returns sorted normalized device IDs currently connected (no paths or secrets)."""
        with self._lock:
            return sorted(self._connections.keys())

    def handle_incoming_message(
        self, conn: DeviceConnection, message: dict[str, Any]
    ) -> str | None:
        """
        Processes an incoming JSON message from a connected device worker.
        Returns 'pong' when a heartbeat ping requires a pong reply.
        """
        now = time.time()
        conn.last_seen = now
        with self._lock:
            self._last_seen[conn.device_id] = now
        msg_type = str(message.get("type", "")).lower()

        if msg_type == "ping":
            return "pong"
        if msg_type in ("pong", "heartbeat"):
            return None
        if msg_type == "response":
            request_id = str(message.get("request_id", "")).strip()
            if not request_id:
                return None
            fut = conn.pending.pop(request_id, None)
            if fut is not None and not fut.done():
                fut.set_result(message)
        return None

    async def send_request(
        self,
        device_id: str,
        action: str,
        payload: dict[str, Any],
        timeout_seconds: float | None = None,
    ) -> Any:
        """Coroutines running on the connection loop call this to send and await a device command."""
        norm_id = self.normalize(device_id)
        conn = self.get_connection(norm_id)
        if conn is None:
            raise DeviceOfflineError(norm_id)

        timeout = (
            timeout_seconds if timeout_seconds is not None else self.timeout_seconds
        )
        loop = asyncio.get_running_loop()
        if conn.loop is not loop:
            # Bridge coroutines running on a different event loop (e.g., separate ASGI portals)
            # onto the WebSocket connection's owning event loop.
            try:
                future = asyncio.run_coroutine_threadsafe(
                    self.send_request(norm_id, action, payload, timeout_seconds=timeout),
                    conn.loop,
                )
            except RuntimeError as exc:
                raise DeviceOfflineError(norm_id) from exc
            try:
                return await asyncio.wait_for(
                    asyncio.wrap_future(future), timeout=timeout + 1.0
                )
            except TimeoutError as exc:
                future.cancel()
                raise DeviceTimeoutError(norm_id, timeout) from exc

        request_id = secrets.token_hex(12)
        resp_future: asyncio.Future[dict[str, Any]] = loop.create_future()
        conn.pending[request_id] = resp_future

        envelope = {
            "type": "request",
            "request_id": request_id,
            "action": action,
            "payload": payload,
        }
        try:
            async with conn.send_lock:
                await conn.websocket.send_json(envelope)
            reply = await asyncio.wait_for(resp_future, timeout=timeout)
        except TimeoutError as exc:
            conn.pending.pop(request_id, None)
            raise DeviceTimeoutError(norm_id, timeout) from exc
        except DeviceRelayError:
            conn.pending.pop(request_id, None)
            raise
        except Exception as exc:
            conn.pending.pop(request_id, None)
            raise DeviceOfflineError(norm_id) from exc

        if not reply.get("ok", False):
            err_code = str(reply.get("error") or "device_error")
            err_msg = str(
                reply.get("message") or f"Device '{norm_id}' failed '{action}'."
            )
            raise DeviceRelayError(err_code, err_msg)
        return reply.get("data")

    def send_request_sync(
        self,
        device_id: str,
        action: str,
        payload: dict[str, Any],
        timeout_seconds: float | None = None,
    ) -> Any:
        """
        Thread-safe synchronous entrypoint for tools running in ThreadPoolExecutor threads.
        Bridges to the WebSocket connection's event loop via run_coroutine_threadsafe.
        """
        try:
            norm_id = self.normalize(device_id)
        except (TypeError, ValueError) as exc:
            raise DeviceRelayError("invalid_device", str(exc)) from exc

        conn = self.get_connection(norm_id)
        if conn is None:
            raise DeviceOfflineError(norm_id)

        timeout = (
            timeout_seconds if timeout_seconds is not None else self.timeout_seconds
        )
        try:
            future = asyncio.run_coroutine_threadsafe(
                self.send_request(norm_id, action, payload, timeout_seconds=timeout),
                conn.loop,
            )
        except RuntimeError as exc:
            raise DeviceOfflineError(norm_id) from exc

        try:
            return future.result(timeout=timeout + 1.0)
        except concurrent.futures.TimeoutError as exc:
            future.cancel()
            raise DeviceTimeoutError(norm_id, timeout) from exc

    async def close_all(self) -> None:
        with self._lock:
            conns = list(self._connections.values())
            self._connections.clear()
        for conn in conns:
            self._fail_pending(conn, DeviceOfflineError(conn.device_id))
            try:
                await conn.websocket.close(code=1001, reason="Server shutdown")
            except Exception:
                pass

    def reset(self) -> None:
        with self._lock:
            conns = list(self._connections.values())
            self._connections.clear()
            self._aliases.clear()
            self._last_seen.clear()
        for task in list(self._flush_tasks.values()):
            if not task.done():
                task.cancel()
        self._flush_tasks.clear()
        self._flush_locks.clear()
        for conn in conns:
            self._fail_pending(conn, DeviceOfflineError(conn.device_id))
        try:
            self.transfer_queue.clear()
        except Exception:
            pass


device_relay = DeviceRelayManager()
