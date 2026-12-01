import asyncio
import concurrent.futures
import os
import re
import secrets
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from fastapi import WebSocket

DEFAULT_RELAY_TIMEOUT_SECONDS = 15.0
DEFAULT_TRANSFER_TIMEOUT_SECONDS = 30.0
DEFAULT_HEARTBEAT_SECONDS = 25.0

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

    def __init__(self, timeout_seconds: float = DEFAULT_RELAY_TIMEOUT_SECONDS) -> None:
        self.timeout_seconds = timeout_seconds
        self._lock = threading.Lock()
        self._connections: dict[str, DeviceConnection] = {}
        self._aliases: dict[str, str] = {}

    def register_alias(self, alias: str, canonical_device_id: str) -> None:
        alias_norm = normalize_device_id(alias)
        canonical_norm = normalize_device_id(canonical_device_id)
        with self._lock:
            self._aliases[alias_norm] = canonical_norm

    def normalize(self, device_id: str) -> str:
        with self._lock:
            aliases = dict(self._aliases)
        return normalize_device_id(device_id, custom_aliases=aliases)

    async def register(self, device_id: str, websocket: WebSocket) -> DeviceConnection:
        norm_id = self.normalize(device_id)
        loop = asyncio.get_running_loop()
        conn = DeviceConnection(device_id=norm_id, websocket=websocket, loop=loop)

        stale: DeviceConnection | None = None
        with self._lock:
            stale = self._connections.get(norm_id)
            self._connections[norm_id] = conn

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
        return conn

    def unregister(self, conn: DeviceConnection) -> None:
        with self._lock:
            current = self._connections.get(conn.device_id)
            if current is conn:
                del self._connections[conn.device_id]
        self._fail_pending(conn, DeviceOfflineError(conn.device_id))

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
        conn.last_seen = time.time()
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
        for conn in conns:
            self._fail_pending(conn, DeviceOfflineError(conn.device_id))


device_relay = DeviceRelayManager()
