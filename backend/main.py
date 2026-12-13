import asyncio
import base64
import binascii
import hmac
import importlib.util
import io
import ipaddress
import math
import os
import re
import secrets
import sqlite3
import threading
import time
from collections import OrderedDict, deque
from contextlib import asynccontextmanager
from email.parser import BytesParser
from email.policy import default as email_default_policy
from pathlib import Path
from typing import Annotated, Any

import uvicorn
from fastapi import (
    Depends,
    FastAPI,
    HTTPException,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

try:
    import edge_tts
except ImportError:
    edge_tts = None

from backend.agent.core import RateLimitException, sanitize_assistant_response
from backend.agent.personality import generate_spoken_response
from backend.agent.session_manager import SessionManager
from backend.automation.manager import (
    SAFE_AUTOMATION_TEMPLATE_ALLOWLIST,
    AutomationManager,
    AutomationValidationError,
)
from backend.automation.models import (
    AutomationDefinition,
    TriggerDefinition,
)
from backend.automation.scheduler import TriggerScheduler
from backend.automation.state_evaluator import StateTriggerEvaluator
from backend.automation.worker import AutomationWorker
from backend.devices.relay import (
    DEFAULT_HEARTBEAT_SECONDS,
    DEFAULT_TRANSFER_TIMEOUT_SECONDS,
    DeviceOfflineError,
    DeviceRelayError,
    device_relay,
    normalize_remote_storage_path,
    normalize_storage_device_id,
)
from backend.llm import (
    get_configured_primary_model,
    get_configured_primary_provider,
    resolve_tool_use_fallback_model,
)
from backend.memory.management import MemoryManagementAPI
from backend.memory.models import (
    MemoryCategory,
    MemorySource,
    MemoryValidationError,
)
from backend.security.kill_switch import (
    is_killed,
    reset_kill_switch,
    trigger_kill_switch,
)
from backend.security.passcode import (
    STORAGE_UNLOCK_HEADER_NAME,
    check_unlock_rate_limit,
    get_unlock_ttl_minutes,
    is_passcode_configured,
    issue_unlock_token,
    lock_storage,
    record_failed_unlock_attempt,
    reset_failed_unlock_attempts,
    verify_passcode,
    verify_unlock_token,
)
from backend.storage.audit_store import AuditStore
from backend.storage.automation_store import AutomationStore
from backend.storage.execution_store import ExecutionStore
from backend.tools.daily_briefing import build_daily_briefing_payload
from backend.tools.device_bridge import (
    CHUNK_SIZE_BYTES,
    MAX_CHUNKED_TRANSFER_BYTES,
    async_relay_bytes_chunked,
)
from backend.tools.file_transfer import MAX_TRANSFER_BYTES, transfer_store
from backend.tools.filesystem_read import is_sensitive_path

# from backend.automation.worker import AutomationWorker  # removed (Phase 11.5 cleanup)

# Application-level SessionManager instance (Sole orchestration layer)
db_path = os.getenv("DB_PATH")
session_manager = SessionManager(db_path=db_path)

# Phase 6 Scheduled Tasks & Event-Triggered Automations
scheduler = None
automation_worker = None
state_evaluator = None
automation_store = None
execution_store = None
_security_audit_store: AuditStore | None = None
_security_audit_lock = threading.Lock()
ALLOWED_DEVICE_QUEUE_ACTIONS: frozenset[str] = frozenset({"write_binary_file"})


def _get_security_audit_store() -> AuditStore:
    global _security_audit_store
    session_db = getattr(getattr(session_manager, "session_store", None), "db_path", None)
    expected_dir = (
        Path(session_db).resolve().parent
        if session_db and session_db != ":memory:" and "mode=memory" not in session_db
        else None
    )
    with _security_audit_lock:
        if _security_audit_store is not None:
            if expected_dir is None:
                return _security_audit_store
            cur_path = getattr(_security_audit_store, "db_path", "")
            if cur_path and Path(cur_path).resolve().parent == expected_dir:
                return _security_audit_store
            _security_audit_store.close()
        audit_path = str(expected_dir / "audit.db") if expected_dir is not None else None
        _security_audit_store = AuditStore(db_path=audit_path)
        return _security_audit_store


def _audit_security_event(
    event_type: str,
    *,
    tool_name: str | None = None,
    permission_level: str | None = None,
    confirmation_status: str | None = None,
    execution_status: str | None = None,
    error_classification: str | None = None,
) -> None:
    """Writes a metadata-only security/audit event without raising into HTTP handlers."""
    try:
        store = _get_security_audit_store()
        store.log_event(
            event_type=event_type,
            tool_name=tool_name,
            permission_level=permission_level,
            confirmation_status=confirmation_status,
            execution_status=execution_status,
            error_classification=error_classification,
        )
    except Exception:
        pass


def _is_non_loopback_hosted_env() -> bool:
    """Returns True when deployed on Render or bound to a non-loopback interface."""
    if os.getenv("RENDER", "").strip():
        return True
    host = os.getenv("PIXIE_HOST", "").strip().lower()
    if host == "0.0.0.0":
        return True
    if os.getenv("PYTEST_CURRENT_TEST"):
        return False
    return bool(host and host not in ("127.0.0.1", "localhost", "::1"))


def __getattr__(name: str):
    if name == "agent":
        return session_manager.get_or_create_session("default")
    raise AttributeError(f"module '{__name__}' has no attribute '{name}'")


@asynccontextmanager
async def lifespan(app: FastAPI):
    global scheduler, automation_worker, state_evaluator, automation_store, execution_store, _security_audit_store
    if os.getenv("DISABLE_SCHEDULER") != "1":
        automation_store = AutomationStore()
        execution_store = ExecutionStore()
        scheduler = TriggerScheduler(
            automation_store, execution_store, has_worker=True
        )
        default_agent = session_manager.get_or_create_session("default")
        automation_worker = AutomationWorker(
            automation_store=automation_store,
            execution_store=execution_store,
            queue=scheduler.queue,
            tool_registry=default_agent.tool_registry,
        )
        state_evaluator = StateTriggerEvaluator(
            automation_store=automation_store,
            execution_store=execution_store,
            queue=scheduler.queue,
        )
        if hasattr(device_relay, "set_device_event_handler"):
            device_relay.set_device_event_handler(state_evaluator.handle_device_event)
        automation_worker.start()
        scheduler.start()
    yield
    if hasattr(device_relay, "set_device_event_handler"):
        device_relay.set_device_event_handler(None)
    if automation_worker:
        await automation_worker.stop()
        automation_worker = None
    if scheduler:
        await scheduler.stop()
        scheduler = None
    state_evaluator = None
    await device_relay.close_all()
    session_manager.close()
    with _security_audit_lock:
        if _security_audit_store is not None:
            _security_audit_store.close()
            _security_audit_store = None
    if automation_store:
        automation_store.close()
        automation_store = None
    if execution_store:
        execution_store.close()
        execution_store = None


ALWAYS_ALLOWED_TAURI_ORIGINS = (
    "http://tauri.localhost",
    "https://tauri.localhost",
)
DEFAULT_ALLOWED_ORIGINS = (
    "http://127.0.0.1:8000,"
    "http://localhost:8000,"
    "tauri://localhost,"
    "http://tauri.localhost,"
    "https://tauri.localhost"
)
_FRONTEND_DIR = (Path(__file__).resolve().parent.parent / "frontend").resolve()


def _get_allowed_origins(allow_credentials: bool = True) -> list[str]:
    raw = os.getenv("PIXIE_ALLOWED_ORIGINS", DEFAULT_ALLOWED_ORIGINS)
    origins = [o.strip().rstrip("/") for o in raw.split(",") if o.strip()]
    if allow_credentials:
        origins = [o for o in origins if o != "*"]
    if not origins:
        origins = [o.strip() for o in DEFAULT_ALLOWED_ORIGINS.split(",") if o.strip()]
    if "*" not in origins:
        for tauri_origin in ALWAYS_ALLOWED_TAURI_ORIGINS:
            if tauri_origin not in origins:
                origins.append(tauri_origin)
    return origins


def _normalize_ip_token(raw_value: str | None) -> str | None:
    text = (raw_value or "").strip()
    if not text:
        return None
    if text.startswith("[") and "]" in text:
        text = text[1 : text.index("]")]
    elif text.count(":") == 1 and "." in text:
        host_part, _, port_part = text.partition(":")
        if port_part.isdigit():
            text = host_part
    try:
        return str(ipaddress.ip_address(text))
    except ValueError:
        return None


def _extract_client_ip(request: Request) -> str:
    """Normalizes client IP from rightmost valid X-Forwarded-For hop or request.client.host."""
    xff = request.headers.get("X-Forwarded-For", "").strip()
    if xff:
        hops = [part.strip() for part in xff.split(",") if part.strip()]
        for hop in reversed(hops):
            normalized = _normalize_ip_token(hop)
            if normalized is not None:
                return normalized
    raw_host = request.client.host if request.client and request.client.host else ""
    normalized_host = _normalize_ip_token(raw_host)
    if normalized_host is not None:
        return normalized_host
    cleaned_host = raw_host.strip()
    return cleaned_host or "local"


def _is_auth_exempt(method: str, path: str) -> bool:
    if method == "OPTIONS":
        return True
    if path == "/health" and method in ("GET", "HEAD"):
        return True
    if method not in ("GET", "HEAD"):
        return False
    if path in ("/", "/index.html"):
        return True
    rel = path.lstrip("/")
    if not rel:
        return True
    try:
        candidate = (_FRONTEND_DIR / rel).resolve()
        if candidate.is_relative_to(_FRONTEND_DIR) and candidate.is_file():
            return True
    except OSError:
        pass
    return False


app = FastAPI(title="P.I.X.I.E. Backend", version="0.1.0", lifespan=lifespan)


@app.middleware("http")
async def enforce_api_token_auth(request: Request, call_next):
    expected_token = os.getenv("PIXIE_API_TOKEN", "").strip()
    must_enforce = bool(expected_token) or _is_non_loopback_hosted_env()
    if must_enforce and not _is_auth_exempt(request.method, request.url.path):
        if not expected_token:
            _audit_security_event(
                "security_auth_rejected",
                tool_name=f"http:{request.method}:{request.url.path[:64]}",
                execution_status="blocked",
                error_classification="api_token_unconfigured",
            )
            return JSONResponse(
                status_code=401,
                content={"detail": "Unauthorized"},
                headers={"WWW-Authenticate": "Bearer"},
            )
        auth_header = request.headers.get("Authorization", "")
        scheme, _, provided_token = auth_header.partition(" ")
        has_valid_bearer = (
            scheme.lower() == "bearer"
            and bool(provided_token)
            and hmac.compare_digest(
                provided_token.encode("utf-8"),
                expected_token.encode("utf-8"),
            )
        )
        has_valid_transfer_token = False
        if (
            not has_valid_bearer
            and request.method in ("GET", "HEAD")
            and request.url.path.startswith("/files/transfer/")
        ):
            tid = request.url.path.removeprefix("/files/transfer/").strip("/")
            dl_token = request.query_params.get("token", "").strip()
            has_valid_transfer_token = (
                bool(tid)
                and "/" not in tid
                and transfer_store.verify_download_token(tid, dl_token)
            )

        if not has_valid_bearer and not has_valid_transfer_token:
            _audit_security_event(
                "security_auth_rejected",
                tool_name=f"http:{request.method}:{request.url.path[:64]}",
                execution_status="blocked",
                error_classification="unauthorized",
            )
            return JSONResponse(
                status_code=401,
                content={"detail": "Unauthorized"},
                headers={"WWW-Authenticate": "Bearer"},
            )
    return await call_next(request)


# Add CORS middleware after HTTP auth middleware so CORS runs outermost (handles OPTIONS & error headers)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_get_allowed_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=[STORAGE_UNLOCK_HEADER_NAME],
)


class ChatRequest(BaseModel):
    message: str = Field(..., max_length=16000)
    session_id: str | None = None


class ActionRequest(BaseModel):
    confirmation_id: str
    tool_name: str
    arguments: dict[str, Any]
    calendar_preview: dict[str, Any] | None = None


class DeviceOfflinePayload(BaseModel):
    device_id: str
    connected_devices: list[str] = Field(default_factory=list)
    message: str | None = None
    last_seen: float | None = None


class PasscodeChallenge(BaseModel):
    challenge_id: str
    tool_name: str
    target_summary: str
    device: str | None = None
    path: str | None = None
    session_id: str | None = None


class AttachmentPayload(BaseModel):
    id: str
    filename: str
    mime_type: str
    size_bytes: int
    download_url: str
    token: str | None = None


class ChatResponse(BaseModel):
    response: str
    spoken_response: str | None = None
    action_required: ActionRequest | str | None = None
    challenge_id: str | None = None
    target_summary: str | None = None
    passcode_challenge: PasscodeChallenge | None = None
    session_id: str | None = None
    session_title: str | None = None
    title: str | None = None
    attachments: list[AttachmentPayload] | None = None
    device_offline: DeviceOfflinePayload | None = None
    calendar_preview: dict[str, Any] | None = None


class ConfirmRequest(BaseModel):
    confirmation_id: str
    approved: bool
    session_id: str | None = None


class ClearRequest(BaseModel):
    session_id: str | None = None


class KillSwitchRequest(BaseModel):
    action: str | None = None
    active: bool | None = None
    halted: bool | None = None


class CreateSessionRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    title: str | None = "New Chat"
    session_id: str | None = None
    device_id: str | None = None


class UpdateSessionRequest(BaseModel):
    title: str


class StorageUnlockRequest(BaseModel):
    passcode: str
    challenge_id: str | None = None
    session_id: str | None = None


class StorageCancelRequest(BaseModel):
    challenge_id: str
    session_id: str | None = None


DEFAULT_TTS_VOICE = "en-GB-RyanNeural"
DEFAULT_TTS_RATE = "+0%"
MIN_TTS_RATE_MULTIPLIER = 0.85
MAX_TTS_RATE_MULTIPLIER = 1.25
MAX_TTS_CHARS = 1200
TTS_SYNTHESIS_MAX_ATTEMPTS = 3
TTS_SYNTHESIS_TIMEOUT_SECONDS = 8.0
TTS_RETRY_DELAY_SECONDS = 0.15
TTS_SETTING_KEY = "tts_voice"
_TTS_CACHE_MAX_CHARS = 240
_TTS_CACHE_MAX_ENTRIES = 128

SUPPORTED_TTS_VOICES: tuple[dict[str, str], ...] = (
    {
        "id": "en-GB-RyanNeural",
        "label": "Ryan (UK)",
        "locale": "en-GB",
        "gender": "Male",
    },
    {
        "id": "en-GB-SoniaNeural",
        "label": "Sonia (UK)",
        "locale": "en-GB",
        "gender": "Female",
    },
    {
        "id": "en-US-AndrewNeural",
        "label": "Andrew (US)",
        "locale": "en-US",
        "gender": "Male",
    },
    {
        "id": "en-US-AriaNeural",
        "label": "Aria (US)",
        "locale": "en-US",
        "gender": "Female",
    },
)
SUPPORTED_TTS_VOICE_IDS: frozenset[str] = frozenset(
    v["id"] for v in SUPPORTED_TTS_VOICES
)

_tts_audio_cache: OrderedDict[tuple[int, str, str, str], bytes] = OrderedDict()
_tts_cache_lock = threading.Lock()


def _clamp_tts_rate(
    raw_rate: str | float | None, fallback: str = DEFAULT_TTS_RATE
) -> str:
    """Clamps Edge-TTS numeric [0.85, 1.25] or percent [-15%, +25%] rates safely."""
    if raw_rate is None or isinstance(raw_rate, bool):
        return fallback
    if isinstance(raw_rate, (int, float)):
        val = float(raw_rate)
        if not math.isfinite(val) or val <= 0:
            return fallback
        clamped = max(MIN_TTS_RATE_MULTIPLIER, min(MAX_TTS_RATE_MULTIPLIER, val))
        return f"{round((clamped - 1.0) * 100):+d}%"
    candidate = str(raw_rate).strip()
    if not candidate:
        return fallback
    pct_match = re.fullmatch(r"([+-]?\d+(?:\.\d+)?)%", candidate)
    if pct_match:
        min_pct = round((MIN_TTS_RATE_MULTIPLIER - 1.0) * 100)
        max_pct = round((MAX_TTS_RATE_MULTIPLIER - 1.0) * 100)
        pct = max(float(min_pct), min(float(max_pct), float(pct_match.group(1))))
        return f"{round(pct):+d}%"
    if re.fullmatch(r"[+-]?\d+(?:\.\d+)?", candidate):
        val = float(candidate)
        if not math.isfinite(val) or val <= 0:
            return fallback
        clamped = max(MIN_TTS_RATE_MULTIPLIER, min(MAX_TTS_RATE_MULTIPLIER, val))
        return f"{round((clamped - 1.0) * 100):+d}%"
    return fallback


class TTSRequest(BaseModel):
    text: str
    voice: str | None = None
    rate: str | float | None = None
    persist: bool = False


class TTSVoiceSelectRequest(BaseModel):
    voice: str


class SessionResponse(BaseModel):
    id: str
    title: str
    created_at: float
    updated_at: float


def resolve_target_session_id(session_id: str | None) -> str:
    """
    Resolves session_id. If explicitly provided, validates that session exists in SessionManager.
    Returns 404 if explicit session_id is unknown.
    If session_id is not provided, defaults to "default" for backward compatibility.
    """
    if session_id:
        existing = session_manager.get_session(session_id)
        if not existing:
            raise HTTPException(status_code=404, detail="Session not found")
        return session_id
    session_manager.get_or_create_session("default")
    return "default"


_active_agent_tasks: dict[str, dict[str, Any]] = {}
_recent_agent_tasks: deque[dict[str, Any]] = deque(maxlen=60)
_task_lock = threading.Lock()


def _safe_device_last_seen(device_id: str) -> float | None:
    getter = getattr(device_relay, "get_last_seen", None)
    if not callable(getter):
        return None
    try:
        ts = getter(device_id)
    except Exception:
        return None
    return float(ts) if isinstance(ts, (int, float)) and not isinstance(ts, bool) else None


def _start_tracked_task(session_id: str, title: str, detail: str = "") -> str:
    task_id = f"op_{secrets.token_hex(6)}"
    now = time.time()
    entry = {
        "id": task_id,
        "source": "agent",
        "status": "RUNNING",
        "title": title[:120],
        "detail": detail[:240] if detail else "",
        "device_id": None,
        "session_id": session_id,
        "created_at": now,
        "updated_at": now,
        "can_retry": False,
        "can_cancel": False,
    }
    with _task_lock:
        _active_agent_tasks[task_id] = entry
    return task_id


def _finish_tracked_task(
    task_id: str, status: str, *, detail: str | None = None
) -> None:
    now = time.time()
    with _task_lock:
        entry = _active_agent_tasks.pop(task_id, None)
        if entry is None:
            return
        entry["status"] = status
        entry["updated_at"] = now
        if detail:
            entry["detail"] = detail[:240]
        _recent_agent_tasks.appendleft(entry)


async def _flush_queued_agent_prompt(
    device_id: str, payload: dict[str, Any], item: dict[str, Any]
) -> dict[str, Any]:
    """Replays a queued user prompt once the offline device worker comes back online."""
    msg = str(payload.get("message") or "").strip()
    if not msg:
        raise DeviceRelayError("invalid_payload", "Queued prompt has empty message.")
    sid = str(payload.get("session_id") or item.get("session_id") or "default").strip() or "default"
    if not session_manager.get_session(sid):
        session_manager.get_or_create_session(sid)
    resp_text, _, action_req = await session_manager.process_intent(sid, msg)
    return {
        "device_id": device_id,
        "session_id": sid,
        "response": sanitize_assistant_response(resp_text),
        "action_required": bool(action_req),
        "verified": True,
    }


if hasattr(device_relay, "set_prompt_flush_handler"):
    device_relay.set_prompt_flush_handler(_flush_queued_agent_prompt)


class ActiveSessionSelectRequest(BaseModel):
    session_id: str


class MemoryCreateRequest(BaseModel):
    category: str = Field(default="user_fact", max_length=64)
    key: str = Field(..., max_length=128)
    value: str = Field(..., max_length=4096)


class MemoryUpdateRequest(BaseModel):
    value: str | None = Field(default=None, max_length=4096)
    category: str | None = Field(default=None, max_length=64)
    is_active: bool | None = None


ACTIVE_SESSION_SETTING_KEY = "active_session_id"


def _set_persisted_active_session_id(session_id: str | None) -> None:
    store = getattr(session_manager, "session_store", None)
    if store is not None and hasattr(store, "set_setting"):
        try:
            store.set_setting(ACTIVE_SESSION_SETTING_KEY, (session_id or "").strip())
        except Exception:
            pass


def _get_persisted_active_session_payload() -> dict[str, Any]:
    store = getattr(session_manager, "session_store", None)
    persisted_id = ""
    if store is not None and hasattr(store, "get_setting"):
        try:
            persisted_id = (store.get_setting(ACTIVE_SESSION_SETTING_KEY) or "").strip()
        except Exception:
            persisted_id = ""

    meta = store.get_session(persisted_id) if (store and persisted_id) else None
    if meta is None:
        sessions = session_manager.list_sessions(limit=1)
        if sessions:
            meta = sessions[0]
            _set_persisted_active_session_id(meta["id"])

    if meta is None:
        return {"session_id": None, "session": None, "message_count": 0}

    sid = meta["id"]
    msg_count = 0
    if store is not None and hasattr(store, "get_messages"):
        try:
            msg_count = len(store.get_messages(sid))
        except Exception:
            msg_count = 0
    return {
        "session_id": sid,
        "session": SessionResponse(**meta).model_dump(),
        "message_count": msg_count,
    }


def _build_chat_response(
    response_text: str,
    spoken_response: str | None,
    action_required: dict[str, Any] | None,
    session_id: str,
) -> ChatResponse:
    safe_response = sanitize_assistant_response(response_text)
    safe_spoken = (
        sanitize_assistant_response(spoken_response)
        if spoken_response is not None
        else None
    )
    session_meta = session_manager.session_store.get_session(session_id)
    session_title = session_meta.get("title") if session_meta else None
    active_agent = session_manager.get_session(session_id)
    raw_attachments = (
        active_agent.pop_turn_attachments()
        if active_agent and hasattr(active_agent, "pop_turn_attachments")
        else []
    )
    attachments = (
        [AttachmentPayload(**item) for item in raw_attachments]
        if raw_attachments
        else None
    )
    raw_offline = (
        active_agent.pop_turn_device_offline()
        if active_agent and hasattr(active_agent, "pop_turn_device_offline")
        else None
    )
    if isinstance(raw_offline, dict) and raw_offline.get("device_id"):
        if "last_seen" not in raw_offline or raw_offline["last_seen"] is None:
            raw_offline = {
                **raw_offline,
                "last_seen": _safe_device_last_seen(str(raw_offline["device_id"])),
            }
        device_offline = DeviceOfflinePayload(**raw_offline)
    else:
        device_offline = None
    raw_calendar_preview = (
        active_agent.pop_turn_calendar_preview()
        if active_agent and hasattr(active_agent, "pop_turn_calendar_preview")
        else None
    )
    if (
        raw_calendar_preview is None
        and isinstance(action_required, dict)
        and isinstance(action_required.get("calendar_preview"), dict)
    ):
        raw_calendar_preview = dict(action_required["calendar_preview"])
    if (
        isinstance(action_required, dict)
        and action_required.get("action_required") == "PASSCODE_REQUIRED"
    ):
        return ChatResponse(
            response=safe_response,
            spoken_response=safe_spoken,
            action_required="PASSCODE_REQUIRED",
            challenge_id=action_required["challenge_id"],
            target_summary=action_required["target_summary"],
            passcode_challenge=PasscodeChallenge(
                challenge_id=action_required["challenge_id"],
                tool_name=action_required["tool_name"],
                target_summary=action_required["target_summary"],
                device=action_required.get("device"),
                path=action_required.get("path"),
                session_id=session_id,
            ),
            session_id=session_id,
            session_title=session_title,
            title=session_title,
            attachments=attachments,
            device_offline=device_offline,
            calendar_preview=raw_calendar_preview,
        )
    return ChatResponse(
        response=safe_response,
        spoken_response=safe_spoken,
        action_required=ActionRequest(**action_required) if action_required else None,
        session_id=session_id,
        session_title=session_title,
        title=session_title,
        attachments=attachments,
        device_offline=device_offline,
        calendar_preview=raw_calendar_preview,
    )


@app.api_route("/health", methods=["GET", "HEAD"])
async def health_check():
    return JSONResponse({"status": "ok"}, headers={"Cache-Control": "no-store"})


@app.post("/api/storage/unlock")
async def unlock_storage_endpoint(payload: StorageUnlockRequest, raw_request: Request):
    """
    Verifies the storage passcode, issues a short-lived X-Pixie-Storage-Unlock token
    (rate-limited to max 5 failed attempts per minute), and resumes any pending challenge.
    """
    if not is_passcode_configured():
        raise HTTPException(
            status_code=400, detail="Storage passcode lock is not configured."
        )

    client_key = _extract_client_ip(raw_request)
    allowed, retry_after = check_unlock_rate_limit(client_key)
    if not allowed:
        _audit_security_event(
            "security_storage_unlock_failed",
            tool_name="http:POST:/api/storage/unlock",
            execution_status="blocked",
            error_classification="rate_limited",
        )
        return JSONResponse(
            status_code=429,
            content={
                "detail": "Too many failed passcode attempts. Try again later.",
                "retry_after": retry_after,
            },
            headers={"Retry-After": str(retry_after)},
        )

    if not verify_passcode(payload.passcode):
        record_failed_unlock_attempt(client_key)
        _audit_security_event(
            "security_storage_unlock_failed",
            tool_name="http:POST:/api/storage/unlock",
            execution_status="blocked",
            error_classification="invalid_passcode",
        )
        return JSONResponse(
            status_code=401,
            content={"detail": "Invalid passcode"},
            headers={"WWW-Authenticate": "Pixie-Storage-Unlock"},
        )

    reset_failed_unlock_attempts(client_key)
    token, expires_at = issue_unlock_token()

    resumed_payload: dict[str, Any] = {
        "unlocked": True,
        "token": token,
        "expires_at": expires_at,
        "ttl_minutes": get_unlock_ttl_minutes(),
        "response": None,
        "spoken_response": None,
        "action_required": None,
        "challenge_id": None,
        "target_summary": None,
        "passcode_challenge": None,
    }

    if payload.challenge_id:
        sid = resolve_target_session_id(payload.session_id)
        try:
            (
                response_text,
                spoken_response,
                action_required,
            ) = await session_manager.handle_storage_unlock(
                sid, payload.challenge_id, token
            )
            chat_resp = _build_chat_response(
                response_text, spoken_response, action_required, sid
            )
            resumed_payload.update(chat_resp.model_dump())
        except RateLimitException as e:
            retry_hdr = str(e.retry_after or 60)
            return JSONResponse(
                status_code=429,
                content={
                    "unlocked": True,
                    "token": token,
                    "response": e.message,
                    "spoken_response": e.message,
                },
                headers={
                    "Retry-After": retry_hdr,
                    STORAGE_UNLOCK_HEADER_NAME: token,
                },
            )

    return JSONResponse(
        status_code=200,
        content=resumed_payload,
        headers={STORAGE_UNLOCK_HEADER_NAME: token},
    )


@app.post("/api/storage/cancel", response_model=ChatResponse)
async def cancel_storage_endpoint(payload: StorageCancelRequest):
    """
    Cancels a pending storage passcode challenge cleanly.
    """
    sid = resolve_target_session_id(payload.session_id)
    (
        response_text,
        spoken_response,
        action_required,
    ) = await session_manager.cancel_storage_challenge(sid, payload.challenge_id)
    return _build_chat_response(response_text, spoken_response, action_required, sid)


@app.post("/api/storage/lock")
def lock_storage_endpoint(raw_request: Request):
    """
    Immediately re-locks device storage by revoking the provided X-Pixie-Storage-Unlock token
    (or invalidating all issued storage unlock tokens when omitted).
    """
    unlock_token = raw_request.headers.get(STORAGE_UNLOCK_HEADER_NAME, "").strip()
    lock_storage(unlock_token or None)
    return {"locked": True, "status": "locked"}


def _prepare_tts_text(raw_text: str) -> str:
    stripped = raw_text.strip()
    if not stripped:
        raise HTTPException(status_code=400, detail="Text must not be empty.")
    spoken = generate_spoken_response(stripped).strip()
    spoken = re.sub(r"https?://\S+", "", spoken)
    spoken = re.sub(r"\s{2,}", " ", spoken).strip()
    if not spoken:
        raise HTTPException(status_code=400, detail="Spoken text must not be empty.")
    capped = spoken[:MAX_TTS_CHARS].strip()
    if not capped:
        raise HTTPException(status_code=400, detail="Spoken text must not be empty.")
    return capped


def _validate_tts_voice(raw_voice: str | None) -> str:
    candidate = (raw_voice or "").strip()
    if candidate not in SUPPORTED_TTS_VOICE_IDS:
        allowed = ", ".join(sorted(SUPPORTED_TTS_VOICE_IDS))
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported TTS voice '{candidate}'. Supported voices: {allowed}.",
        )
    return candidate


def _resolve_active_tts_voice() -> str:
    store = getattr(session_manager, "session_store", None)
    if store is not None and hasattr(store, "get_setting"):
        try:
            persisted = (store.get_setting(TTS_SETTING_KEY) or "").strip()
            if persisted in SUPPORTED_TTS_VOICE_IDS:
                return persisted
        except Exception:
            pass
    env_voice = os.getenv("PIXIE_TTS_VOICE", "").strip()
    if env_voice in SUPPORTED_TTS_VOICE_IDS:
        return env_voice
    return DEFAULT_TTS_VOICE


async def _collect_edge_tts_stream(
    spoken_text: str, voice: str, rate: str
) -> bytes:
    audio_buffer = io.BytesIO()
    communicate = edge_tts.Communicate(
        text=spoken_text,
        voice=voice,
        rate=rate,
    )
    async for chunk in communicate.stream():
        if isinstance(chunk, dict) and chunk.get("type") == "audio":
            data = chunk.get("data")
            if data:
                audio_buffer.write(data)
    return audio_buffer.getvalue()


async def _synthesize_edge_tts_audio(
    spoken_text: str,
    voice: str,
    rate: str,
    max_attempts: int = TTS_SYNTHESIS_MAX_ATTEMPTS,
    timeout_seconds: float = TTS_SYNTHESIS_TIMEOUT_SECONDS,
) -> bytes:
    """Runs Edge-TTS synthesis for a single locked voice with bounded retries and timeout."""
    cache_key = (id(edge_tts), voice, rate, spoken_text)
    if len(spoken_text) <= _TTS_CACHE_MAX_CHARS:
        with _tts_cache_lock:
            cached = _tts_audio_cache.get(cache_key)
            if cached is not None:
                _tts_audio_cache.move_to_end(cache_key)
                return cached

    last_exc: Exception | None = None
    for attempt in range(max_attempts):
        try:
            audio_bytes = await asyncio.wait_for(
                _collect_edge_tts_stream(spoken_text, voice, rate),
                timeout=timeout_seconds,
            )
        except Exception as exc:
            last_exc = exc
        else:
            if audio_bytes:
                if len(spoken_text) <= _TTS_CACHE_MAX_CHARS:
                    with _tts_cache_lock:
                        _tts_audio_cache[cache_key] = audio_bytes
                        _tts_audio_cache.move_to_end(cache_key)
                        while len(_tts_audio_cache) > _TTS_CACHE_MAX_ENTRIES:
                            _tts_audio_cache.popitem(last=False)
                return audio_bytes
            last_exc = None

        if attempt + 1 < max_attempts:
            await asyncio.sleep(TTS_RETRY_DELAY_SECONDS)

    if last_exc is not None:
        raise HTTPException(
            status_code=502,
            detail="Neural TTS synthesis failed.",
        ) from last_exc
    raise HTTPException(
        status_code=502,
        detail="Neural TTS synthesis returned no audio.",
    )


@app.get("/api/tts/voices")
def list_tts_voices():
    """Returns supported neural TTS voices and the globally locked active voice."""
    return {
        "active_voice": _resolve_active_tts_voice(),
        "default_voice": DEFAULT_TTS_VOICE,
        "voices": list(SUPPORTED_TTS_VOICES),
    }


@app.post("/api/tts/voices")
@app.post("/api/tts/voice", include_in_schema=False)
def set_global_tts_voice(payload: TTSVoiceSelectRequest):
    """Persists the single global neural TTS voice across all connected devices."""
    voice = _validate_tts_voice(payload.voice)
    store = getattr(session_manager, "session_store", None)
    if store is not None and hasattr(store, "set_setting"):
        store.set_setting(TTS_SETTING_KEY, voice)
    return {
        "status": "ok",
        "active_voice": voice,
        "default_voice": DEFAULT_TTS_VOICE,
        "voices": list(SUPPORTED_TTS_VOICES),
    }


DEFAULT_ENDPOINT_RATE_LIMIT_MAX = 60
DEFAULT_ENDPOINT_RATE_LIMIT_WINDOW_SECONDS = 60.0


def _resolve_endpoint_rate_limit_config() -> tuple[int, float]:
    raw_max = os.getenv("PIXIE_ENDPOINT_RATE_LIMIT_MAX", "").strip()
    raw_win = os.getenv("PIXIE_ENDPOINT_RATE_LIMIT_WINDOW_SECONDS", "").strip()
    try:
        max_req = int(raw_max) if raw_max else DEFAULT_ENDPOINT_RATE_LIMIT_MAX
    except ValueError:
        max_req = DEFAULT_ENDPOINT_RATE_LIMIT_MAX
    try:
        win_sec = (
            float(raw_win)
            if raw_win
            else DEFAULT_ENDPOINT_RATE_LIMIT_WINDOW_SECONDS
        )
    except ValueError:
        win_sec = DEFAULT_ENDPOINT_RATE_LIMIT_WINDOW_SECONDS
    if max_req < 1:
        max_req = DEFAULT_ENDPOINT_RATE_LIMIT_MAX
    if not math.isfinite(win_sec) or win_sec <= 0:
        win_sec = DEFAULT_ENDPOINT_RATE_LIMIT_WINDOW_SECONDS
    return max_req, win_sec


class SlidingWindowRateLimiter:
    """Thread-safe per-client sliding-window HTTP rate limiter."""

    def __init__(
        self,
        max_requests: int = DEFAULT_ENDPOINT_RATE_LIMIT_MAX,
        window_seconds: float = DEFAULT_ENDPOINT_RATE_LIMIT_WINDOW_SECONDS,
    ) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = {}

    def check_and_record(
        self,
        client_key: str,
        *,
        max_requests: int | None = None,
        window_seconds: float | None = None,
        now: float | None = None,
    ) -> tuple[bool, int]:
        limit = max_requests if max_requests is not None else self.max_requests
        window = window_seconds if window_seconds is not None else self.window_seconds
        ts = time.monotonic() if now is None else now
        cutoff = ts - window
        with self._lock:
            bucket = self._hits.get(client_key)
            if bucket is None:
                bucket = deque()
                self._hits[client_key] = bucket
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= limit:
                retry_after = max(1, math.ceil(window - (ts - bucket[0])))
                return False, retry_after
            bucket.append(ts)
            return True, 0

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


_endpoint_rate_limiter = SlidingWindowRateLimiter()


def reset_endpoint_rate_limiter() -> None:
    _endpoint_rate_limiter.reset()


def _enforce_endpoint_rate_limit(
    raw_request: Request, route_label: str
) -> JSONResponse | None:
    client_ip = _extract_client_ip(raw_request)
    env_max = os.getenv("PIXIE_ENDPOINT_RATE_LIMIT_MAX", "").strip()
    env_win = os.getenv("PIXIE_ENDPOINT_RATE_LIMIT_WINDOW_SECONDS", "").strip()
    cfg_max, cfg_win = _resolve_endpoint_rate_limit_config()
    limit = cfg_max if env_max else _endpoint_rate_limiter.max_requests
    window = cfg_win if env_win else _endpoint_rate_limiter.window_seconds
    allowed, retry_after = _endpoint_rate_limiter.check_and_record(
        client_ip, max_requests=limit, window_seconds=window
    )
    if allowed:
        return None
    _audit_security_event(
        "security_rate_limited",
        tool_name=f"http:POST:{route_label}",
        execution_status="blocked",
        error_classification="endpoint_rate_limited",
    )
    msg = "Too many requests. Please wait a moment and try again."
    return JSONResponse(
        status_code=429,
        content={
            "detail": msg,
            "response": msg,
            "spoken_response": msg,
            "retry_after": retry_after,
        },
        headers={"Retry-After": str(retry_after)},
    )


@app.post("/api/tts")
@app.post("/voice/tts", include_in_schema=False)
async def tts_endpoint(payload: TTSRequest, raw_request: Request):
    """
    Synthesizes natural neural speech via Edge-TTS and streams audio/mpeg
    bytes directly from memory (zero disk writes). Exempt from LLM rate limits.
    """
    limited = _enforce_endpoint_rate_limit(raw_request, "/api/tts")
    if limited is not None:
        return limited
    spoken_text = _prepare_tts_text(payload.text)
    if edge_tts is None:
        raise HTTPException(
            status_code=503,
            detail="Neural TTS backend (edge-tts) is not installed.",
        )

    explicit_voice = (payload.voice or "").strip()
    if explicit_voice:
        voice = _validate_tts_voice(explicit_voice)
        if payload.persist:
            store = getattr(session_manager, "session_store", None)
            if store is not None and hasattr(store, "set_setting"):
                store.set_setting(TTS_SETTING_KEY, voice)
    else:
        voice = _resolve_active_tts_voice()

    default_rate = _clamp_tts_rate(
        os.getenv("PIXIE_TTS_RATE", DEFAULT_TTS_RATE), DEFAULT_TTS_RATE
    )
    rate = _clamp_tts_rate(payload.rate, default_rate)

    audio_bytes = await _synthesize_edge_tts_audio(
        spoken_text=spoken_text,
        voice=voice,
        rate=rate,
    )
    audio_buffer = io.BytesIO(audio_bytes)
    return StreamingResponse(
        audio_buffer,
        media_type="audio/mpeg",
        headers={
            "Content-Length": str(len(audio_bytes)),
            "Cache-Control": "no-store",
            "X-Pixie-TTS-Voice": voice,
            "X-Pixie-TTS-Rate": rate,
        },
    )


def _rate_limit_json_response(exc: RateLimitException) -> JSONResponse:
    retry_after = str(exc.retry_after or 60)
    return JSONResponse(
        status_code=429,
        content={"response": exc.message, "spoken_response": exc.message},
        headers={"Retry-After": retry_after},
    )


@app.post("/chat", response_model=ChatResponse)
async def chat_endpoint(request: ChatRequest, raw_request: Request):
    """
    Receives user input from the frontend and processes it routed via SessionManager.
    """
    limited = _enforce_endpoint_rate_limit(raw_request, "/chat")
    if limited is not None:
        return limited
    sid = resolve_target_session_id(request.session_id)
    storage_token = (
        raw_request.headers.get(STORAGE_UNLOCK_HEADER_NAME, "").strip() or None
    )
    task_id = _start_tracked_task(sid, "Chat turn", request.message)
    try:
        if storage_token is not None:
            (
                response_text,
                spoken_response,
                action_required,
            ) = await session_manager.process_intent(
                sid, request.message, storage_unlock_token=storage_token
            )
        else:
            (
                response_text,
                spoken_response,
                action_required,
            ) = await session_manager.process_intent(sid, request.message)
        result_status = "WAITING_APPROVAL" if action_required else "COMPLETED"
        _finish_tracked_task(task_id, result_status)
        _set_persisted_active_session_id(sid)
        return _build_chat_response(
            response_text, spoken_response, action_required, sid
        )
    except RateLimitException as e:
        _finish_tracked_task(task_id, "FAILED", detail=e.message)
        return _rate_limit_json_response(e)
    except Exception as e:
        _finish_tracked_task(task_id, "FAILED", detail=str(e))
        raise


@app.post("/voice", response_model=ChatResponse)
async def voice_endpoint(request: ChatRequest, raw_request: Request):
    """
    Receives voice transcript and processes it routed via SessionManager.
    """
    limited = _enforce_endpoint_rate_limit(raw_request, "/voice")
    if limited is not None:
        return limited
    sid = resolve_target_session_id(request.session_id)
    storage_token = (
        raw_request.headers.get(STORAGE_UNLOCK_HEADER_NAME, "").strip() or None
    )
    task_id = _start_tracked_task(sid, "Voice turn", request.message)
    try:
        if storage_token is not None:
            (
                response_text,
                spoken_response,
                action_required,
            ) = await session_manager.process_intent(
                sid, request.message, storage_unlock_token=storage_token
            )
        else:
            (
                response_text,
                spoken_response,
                action_required,
            ) = await session_manager.process_intent(sid, request.message)
        result_status = "WAITING_APPROVAL" if action_required else "COMPLETED"
        _finish_tracked_task(task_id, result_status)
        _set_persisted_active_session_id(sid)
        return _build_chat_response(
            response_text, spoken_response, action_required, sid
        )
    except RateLimitException as e:
        _finish_tracked_task(task_id, "FAILED", detail=e.message)
        return _rate_limit_json_response(e)
    except Exception as e:
        _finish_tracked_task(task_id, "FAILED", detail=str(e))
        raise


@app.post("/confirm", response_model=ChatResponse)
async def confirm_endpoint(request: ConfirmRequest, raw_request: Request):
    """
    Handles user confirmation for pending tool executions routed via SessionManager.
    """
    limited = _enforce_endpoint_rate_limit(raw_request, "/confirm")
    if limited is not None:
        return limited
    sid = resolve_target_session_id(request.session_id)
    storage_token = (
        raw_request.headers.get(STORAGE_UNLOCK_HEADER_NAME, "").strip() or None
    )
    action_label = "Approval confirmed" if request.approved else "Approval cancelled"
    task_id = _start_tracked_task(sid, action_label, request.confirmation_id)
    try:
        if storage_token is not None:
            (
                response_text,
                spoken_response,
                action_required,
            ) = await session_manager.handle_confirmation(
                sid,
                request.confirmation_id,
                request.approved,
                storage_unlock_token=storage_token,
            )
        else:
            (
                response_text,
                spoken_response,
                action_required,
            ) = await session_manager.handle_confirmation(
                sid, request.confirmation_id, request.approved
            )
        result_status = "WAITING_APPROVAL" if action_required else "COMPLETED"
        _finish_tracked_task(task_id, result_status)
        _set_persisted_active_session_id(sid)
        return _build_chat_response(
            response_text, spoken_response, action_required, sid
        )
    except RateLimitException as e:
        _finish_tracked_task(task_id, "FAILED", detail=e.message)
        return _rate_limit_json_response(e)
    except Exception as e:
        _finish_tracked_task(task_id, "FAILED", detail=str(e))
        raise


def _format_storage_bytes(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / (1024 * 1024):.2f} MB"


def _compute_storage_footprint() -> dict[str, Any]:
    """Calculates on-disk SQLite storage footprint and session/message counts safely."""
    total_bytes = 0
    seen_paths: set[str] = set()
    stores = (
        getattr(session_manager, "session_store", None),
        getattr(session_manager, "usage_store", None),
        getattr(session_manager, "memory_store", None),
        getattr(session_manager, "memory_audit_store", None),
    )
    for store in stores:
        db_path_raw = getattr(store, "db_path", None)
        if not db_path_raw or db_path_raw == ":memory:" or "mode=memory" in db_path_raw:
            continue
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(f"{db_path_raw}{suffix}")
            resolved = str(candidate)
            if resolved in seen_paths:
                continue
            seen_paths.add(resolved)
            try:
                if candidate.is_file():
                    total_bytes += candidate.stat().st_size
            except OSError:
                continue

    stats = {}
    session_store = getattr(session_manager, "session_store", None)
    if session_store is not None and hasattr(session_store, "get_storage_stats"):
        try:
            stats = session_store.get_storage_stats()
        except Exception:
            stats = {}

    return {
        "storage_bytes": total_bytes,
        "storage_footprint": _format_storage_bytes(total_bytes),
        "sessions_count": stats.get("sessions_count", 0),
        "messages_count": stats.get("messages_count", 0),
    }


def _build_usage_status_payload(raw_request: Request) -> dict[str, Any]:
    """Builds unified live TokenGovernor telemetry and storage footprint payload."""
    gov_status = session_manager.governor.get_status()

    rpm_limit = int(gov_status.get("rpm_limit", 30))
    tpm_limit = int(gov_status.get("tpm_limit", 8000))
    rpd_limit = int(gov_status.get("rpd_limit", 1000))
    tpd_limit = int(gov_status.get("tpd_limit", 200000))

    req_min = int(gov_status.get("requests_minute", 0))
    tok_min = int(gov_status.get("tokens_minute", 0))
    req_day = int(gov_status.get("requests_today", gov_status.get("requests_day", 0)))
    tok_day = int(gov_status.get("tokens_used_today", gov_status.get("tokens_day", 0)))
    remaining_tokens = int(
        gov_status.get("remaining_tokens", max(0, tpd_limit - tok_day))
    )

    halted = is_killed()
    raw_gov_state = gov_status.get("governor_status")
    if halted:
        governor_status = "HALTED"
    elif raw_gov_state in ("OPTIMAL", "THROTTLED", "HALTED"):
        governor_status = raw_gov_state
    elif req_day >= rpd_limit or tok_day >= tpd_limit:
        governor_status = "HALTED"
    elif req_min >= rpm_limit or tok_min >= tpm_limit:
        governor_status = "THROTTLED"
    else:
        governor_status = "OPTIMAL"

    llm_provider = getattr(session_manager, "llm_provider", None)
    if llm_provider is not None and hasattr(llm_provider, "get_routing_status"):
        routing = llm_provider.get_routing_status()
        active_provider = str(
            routing.get("active_provider") or get_configured_primary_provider()
        )
        active_model = str(
            routing.get("active_model")
            or getattr(session_manager, "model", None)
            or get_configured_primary_model()
        )
        fallback_model = str(
            routing.get("fallback_model")
            or resolve_tool_use_fallback_model(active_model)
        )
        fallback_models = list(routing.get("fallback_models") or [fallback_model])
        routing_api_errors = int(routing.get("api_errors", 0) or 0)
    else:
        active_provider = get_configured_primary_provider()
        active_model = str(
            getattr(session_manager, "model", None) or get_configured_primary_model()
        )
        fallback_model = resolve_tool_use_fallback_model(active_model)
        fallback_models = [fallback_model]
        routing_api_errors = 0

    usage_store = getattr(session_manager, "usage_store", None)
    store_api_errors = (
        int(usage_store.get_api_error_count())
        if usage_store is not None and hasattr(usage_store, "get_api_error_count")
        else 0
    )
    api_errors = max(store_api_errors, routing_api_errors)

    storage_enabled = is_passcode_configured()
    storage_token = (
        raw_request.headers.get(STORAGE_UNLOCK_HEADER_NAME, "").strip() or None
    )
    storage_unlocked = storage_enabled and verify_unlock_token(storage_token)
    storage_info = _compute_storage_footprint()

    return {
        "status": "online",
        "system_status": "HALTED" if halted else "ACTIVE",
        "killed": halted,
        "storage_passcode_enabled": storage_enabled,
        "storage_unlocked": storage_unlocked,
        "connected_devices": device_relay.list_connected_devices(),
        "provider": active_provider,
        "active_provider": active_provider,
        "model": active_model,
        "active_model": active_model,
        "fallback_model": fallback_model,
        "fallback_models": fallback_models,
        "governor_status": governor_status,
        "tokens_used_today": tok_day,
        "daily_token_limit": tpd_limit,
        "remaining_tokens": remaining_tokens,
        "requests_today": req_day,
        "requests_minute": req_min,
        "tokens_minute": tok_min,
        "requests_day": req_day,
        "tokens_day": tok_day,
        "rpm_limit": rpm_limit,
        "tpm_limit": tpm_limit,
        "rpd_limit": rpd_limit,
        "tpd_limit": tpd_limit,
        "rpm_remaining": max(0, rpm_limit - req_min),
        "tpm_remaining": max(0, tpm_limit - tok_min),
        "rpd_remaining": max(0, rpd_limit - req_day),
        "tpd_remaining": remaining_tokens,
        "api_errors": api_errors,
        **storage_info,
    }


@app.get("/status")
@app.get("/api/status")
def status_endpoint(raw_request: Request):
    """
    Exposes PIXIE's global Token Telemetry status safely via SessionManager.
    """
    return _build_usage_status_payload(raw_request)


@app.get("/api/usage")
def usage_endpoint(raw_request: Request):
    """
    Returns live TokenGovernor telemetry, model routing info, storage footprint,
    and historical daily usage.
    """
    payload = _build_usage_status_payload(raw_request)
    history = session_manager.usage_store.get_daily_history(days=30)
    payload["days"] = history.get("days", [])
    return payload


@app.get("/usage/history")
def usage_history_endpoint():
    """
    Returns historical usage telemetry for the last 30 days.
    """
    return session_manager.usage_store.get_daily_history(days=30)


_SAFE_AUDIT_EVENT_FIELDS: tuple[str, ...] = (
    "id",
    "timestamp",
    "event_type",
    "tool_name",
    "permission_level",
    "confirmation_status",
    "execution_status",
    "plan_id",
    "step_id",
    "correlation_id",
    "duration_ms",
    "error_classification",
)


@app.get("/api/audit")
def list_audit_events_endpoint(limit: int = 50):
    """
    Returns recent metadata-only operational and security audit events without
    exposing raw secrets or sensitive payloads.
    """
    capped = max(1, min(200, int(limit)))
    store = _get_security_audit_store()
    raw_events = store.list_recent_events(limit=capped)
    events = [
        {field: ev.get(field) for field in _SAFE_AUDIT_EVENT_FIELDS}
        for ev in raw_events
        if isinstance(ev, dict)
    ]
    return {"events": events, "count": len(events)}


@app.post("/api/clear")
def clear_context(request: ClearRequest | None = None):
    """
    Clears the short-term memory for the specified or default session via SessionManager.
    """
    sid = resolve_target_session_id(request.session_id if request else None)
    target_agent = session_manager.get_session(sid)
    if target_agent:
        target_agent.clear_context()
    return {"status": "Context cleared"}


@app.post("/api/kill-switch")
def kill_switch_endpoint(request: KillSwitchRequest | None = None):
    """
    Activates or resets the global emergency kill switch halting all tool execution
    and background scheduler polling.
    """
    should_halt = True
    if request is not None:
        if request.action is not None:
            norm = request.action.strip().lower()
            if norm in ("halt", "trigger", "activate", "stop", "kill"):
                should_halt = True
            elif norm in ("reset", "resume", "deactivate", "clear"):
                should_halt = False
            else:
                raise HTTPException(
                    status_code=400,
                    detail="Invalid kill-switch action. Use 'halt' or 'reset'.",
                )
        elif request.active is not None:
            should_halt = bool(request.active)
        elif request.halted is not None:
            should_halt = bool(request.halted)

    if should_halt:
        trigger_kill_switch()
    else:
        reset_kill_switch()

    halted = is_killed()
    _audit_security_event(
        "security_kill_switch_toggled",
        tool_name="http:POST:/api/kill-switch",
        execution_status="halted" if halted else "active",
    )
    return {
        "system_status": "HALTED" if halted else "ACTIVE",
        "killed": halted,
    }


# ==========================================
# REST /sessions API (Phase 5.2.3)
# ==========================================


async def _parse_optional_create_session(
    raw_request: Request,
) -> CreateSessionRequest:
    """Allows POST /sessions with empty body, {}, or partial fields cleanly."""
    raw_body = await raw_request.body()
    if not raw_body or not raw_body.strip():
        return CreateSessionRequest()
    try:
        payload = await raw_request.json()
    except Exception as exc:
        raise HTTPException(
            status_code=422, detail=f"Invalid JSON payload: {exc!s}"
        ) from exc
    if payload is None:
        return CreateSessionRequest()
    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=422, detail="Request body must be a JSON object."
        )
    try:
        return CreateSessionRequest.model_validate(payload)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors()) from exc


@app.post(
    "/sessions",
    response_model=SessionResponse,
    status_code=201,
    openapi_extra={
        "requestBody": {
            "required": False,
            "content": {
                "application/json": {"schema": CreateSessionRequest.model_json_schema()}
            },
        }
    },
)
def create_session_endpoint(
    request: Annotated[CreateSessionRequest, Depends(_parse_optional_create_session)],
):
    """
    Creates a new persistent chat session via SessionManager.
    Accepts an empty body, {}, or optional title / session_id / device_id fields.
    """
    req_title = (request.title or "").strip() if request else ""
    if not req_title:
        req_title = "New Chat"
    req_sid = (request.session_id or "").strip() if request else ""
    req_sid = req_sid or None

    if req_sid and session_manager.session_store.get_session(req_sid):
        raise HTTPException(status_code=400, detail="Session ID already exists.")

    try:
        created_agent = session_manager.create_session(
            title=req_title, session_id=req_sid
        )
    except sqlite3.IntegrityError as e:
        raise HTTPException(status_code=400, detail=f"Session ID already exists: {e!s}")

    meta = session_manager.session_store.get_session(created_agent.session_id)
    if not meta:
        raise HTTPException(
            status_code=500, detail="Failed to retrieve created session metadata."
        )
    _set_persisted_active_session_id(created_agent.session_id)
    return SessionResponse(**meta)


@app.get("/sessions", response_model=list[SessionResponse])
def list_sessions_endpoint(limit: int = 50):
    """
    Lists existing chat sessions ordered by newest updated_at.
    """
    sessions = session_manager.list_sessions(limit=limit)
    return [SessionResponse(**s) for s in sessions]


@app.get("/sessions/{session_id}", response_model=SessionResponse)
def get_session_endpoint(session_id: str):
    """
    Retrieves metadata for an existing session.
    Returns 404 for unknown session IDs.
    """
    meta = session_manager.session_store.get_session(session_id)
    if not meta:
        raise HTTPException(status_code=404, detail="Session not found")
    return SessionResponse(**meta)


@app.patch("/sessions/{session_id}", response_model=SessionResponse)
def update_session_endpoint(session_id: str, request: UpdateSessionRequest):
    """
    Updates title of an existing session.
    Returns 404 for unknown session IDs.
    """
    updated = session_manager.session_store.update_session_title(
        session_id, request.title
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Session not found")
    return SessionResponse(**updated)


@app.delete("/sessions/{session_id}")
def delete_session_endpoint(session_id: str):
    """
    Deletes a session and its persistent messages, removing cached AgentCore & lock state.
    Returns 404 for unknown session IDs.
    """
    meta = session_manager.session_store.get_session(session_id)
    if not meta:
        raise HTTPException(status_code=404, detail="Session not found")
    session_manager.remove_session(session_id)
    store = getattr(session_manager, "session_store", None)
    if store is not None and hasattr(store, "get_setting"):
        if (store.get_setting(ACTIVE_SESSION_SETTING_KEY) or "").strip() == session_id:
            remaining = session_manager.list_sessions(limit=1)
            _set_persisted_active_session_id(remaining[0]["id"] if remaining else "")
    return {"status": "deleted", "session_id": session_id}


class MessageResponse(BaseModel):
    id: str | None = None
    session_id: str
    role: str
    content: str
    tool_calls_json: str | None = None
    timestamp: float


@app.get("/sessions/{session_id}/messages", response_model=list[MessageResponse])
def get_session_messages_endpoint(session_id: str):
    """
    Retrieves stored user/assistant chat messages for an existing session,
    excluding raw intermediate tool rows and empty tool-call stubs.
    """
    meta = session_manager.session_store.get_session(session_id)
    if not meta:
        raise HTTPException(status_code=404, detail="Session not found")
    raw_messages = session_manager.session_store.get_messages(session_id)
    clean_messages: list[MessageResponse] = []
    for msg in raw_messages:
        role = msg.get("role")
        if role not in ("user", "assistant"):
            continue
        content = msg.get("content") or ""
        if role == "assistant":
            content = sanitize_assistant_response(content)
        if not content.strip():
            continue
        clean_messages.append(
            MessageResponse(
                id=msg.get("id"),
                session_id=msg["session_id"],
                role=role,
                content=content,
                tool_calls_json=msg.get("tool_calls_json"),
                timestamp=msg["timestamp"],
            )
        )
    return clean_messages


def _extract_websocket_token(websocket: WebSocket) -> str:
    auth_header = websocket.headers.get("authorization", "")
    scheme, _, bearer_token = auth_header.partition(" ")
    if scheme.lower() == "bearer" and bearer_token.strip():
        return bearer_token.strip()
    return websocket.query_params.get("token", "").strip()


def _get_relay_heartbeat_seconds() -> float:
    raw = os.getenv("PIXIE_RELAY_HEARTBEAT_SECONDS", "").strip()
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_HEARTBEAT_SECONDS


def _parse_multipart_with_stdlib(
    content_type: str, raw_body: bytes
) -> tuple[str | None, bytes | None, str, str]:
    header_bytes = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode(
        "latin-1", errors="replace"
    )
    msg = BytesParser(policy=email_default_policy).parsebytes(header_bytes + raw_body)
    if not msg.is_multipart():
        raise HTTPException(status_code=400, detail="Expected multipart/form-data.")

    filename: str | None = None
    file_bytes: bytes | None = None
    target_device = "mac"
    destination_dir = "Downloads"

    for part in msg.iter_parts():
        field_name = part.get_param("name", header="content-disposition")
        payload = part.get_payload(decode=True)
        if field_name == "file":
            filename = part.get_filename() or "uploaded_file"
            file_bytes = payload if payload is not None else b""
        elif field_name == "target_device" and payload is not None:
            target_device = payload.decode("utf-8", errors="replace").strip() or "mac"
        elif field_name == "destination_dir" and payload is not None:
            destination_dir = (
                payload.decode("utf-8", errors="replace").strip() or "Downloads"
            )
    return filename, file_bytes, target_device, destination_dir


def _enforce_bridge_security(raw_request: Request, endpoint_name: str) -> None:
    """Enforces emergency kill switch (503) and storage passcode lock (401) on bridge routes."""
    if is_killed():
        _audit_security_event(
            "security_kill_switch_blocked",
            tool_name=endpoint_name,
            execution_status="blocked",
            error_classification="kill_switch_active",
        )
        raise HTTPException(
            status_code=503,
            detail="System is halted by the emergency kill switch.",
        )
    if is_passcode_configured():
        unlock_token = raw_request.headers.get(STORAGE_UNLOCK_HEADER_NAME, "").strip()
        if not verify_unlock_token(unlock_token):
            _audit_security_event(
                "security_passcode_required",
                tool_name=endpoint_name,
                execution_status="blocked",
                error_classification="storage_passcode_required",
            )
            raise HTTPException(
                status_code=401,
                detail="Storage passcode unlock required.",
                headers={"WWW-Authenticate": "Pixie-Storage-Unlock"},
            )


def _enforce_content_length_cap(
    raw_request: Request, max_bytes: int, endpoint_name: str
) -> None:
    """Rejects oversized Content-Length requests cleanly before reading body into RAM."""
    raw_len = raw_request.headers.get("content-length")
    if not raw_len:
        return
    try:
        content_length = int(raw_len.strip())
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail="Invalid Content-Length header."
        ) from exc
    if content_length < 0:
        raise HTTPException(status_code=400, detail="Invalid Content-Length header.")
    if content_length > max_bytes:
        _audit_security_event(
            "security_payload_too_large",
            tool_name=endpoint_name,
            execution_status="blocked",
            error_classification="payload_too_large",
        )
        raise HTTPException(
            status_code=413,
            detail=f"Request exceeds {max_bytes // (1024 * 1024)} MB transfer limit.",
        )


async def _extract_upload_fields(
    raw_request: Request,
) -> tuple[str, bytes, str, str]:
    _enforce_content_length_cap(
        raw_request, MAX_TRANSFER_BYTES, "http:POST:/files/upload-to-device"
    )
    content_type = raw_request.headers.get("content-type", "")
    if "multipart/form-data" not in content_type.lower():
        raise HTTPException(
            status_code=400, detail="Request must use multipart/form-data."
        )

    if importlib.util.find_spec("multipart") is not None:
        form = await raw_request.form()
        upload = form.get("file")
        if upload is None or not hasattr(upload, "read"):
            raise HTTPException(status_code=400, detail="Missing 'file' form field.")
        raw_bytes = await upload.read()
        filename = getattr(upload, "filename", None) or "uploaded_file"
        target_device = str(form.get("target_device") or "mac")
        destination_dir = str(form.get("destination_dir") or "Downloads")
    else:
        raw_body = await raw_request.body()
        filename, raw_bytes, target_device, destination_dir = (
            _parse_multipart_with_stdlib(content_type, raw_body)
        )
        if raw_bytes is None:
            raise HTTPException(status_code=400, detail="Missing 'file' form field.")

    safe_name = Path(str(filename or "")).name
    if not safe_name or safe_name in (".", ".."):
        raise HTTPException(status_code=400, detail="Invalid upload filename.")
    if len(raw_bytes) > MAX_TRANSFER_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"File exceeds {MAX_TRANSFER_BYTES // (1024 * 1024)} MB upload limit.",
        )

    norm_device = normalize_storage_device_id(target_device)
    norm_dest = normalize_remote_storage_path(destination_dir or "Downloads")
    if ".." in Path(norm_dest.replace("\\", "/")).parts:
        raise HTTPException(status_code=403, detail="Invalid destination directory.")
    rel_check = Path(safe_name) if norm_dest == "." else Path(norm_dest) / safe_name
    if is_sensitive_path(rel_check):
        raise HTTPException(
            status_code=403, detail="Restricted filename or destination path."
        )
    return safe_name, raw_bytes, norm_device, norm_dest


@app.api_route("/files/transfer/{transfer_id}", methods=["GET", "HEAD"])
async def download_transfer_file(
    transfer_id: str,
    raw_request: Request,
    inline: int = 0,
    token: str | None = None,
):
    """Serves a temporarily cached transferred file with proper MIME type and download disposition."""
    expected_api_token = os.getenv("PIXIE_API_TOKEN", "").strip()
    must_auth = bool(expected_api_token) or _is_non_loopback_hosted_env()
    auth_header = raw_request.headers.get("Authorization", "")
    scheme, _, provided_bearer = auth_header.partition(" ")
    has_valid_bearer = (
        bool(expected_api_token)
        and scheme.lower() == "bearer"
        and bool(provided_bearer)
        and hmac.compare_digest(
            provided_bearer.encode("utf-8"),
            expected_api_token.encode("utf-8"),
        )
    )
    cleaned_token = (token or "").strip() or None
    if cleaned_token is not None:
        if not transfer_store.verify_download_token(transfer_id, cleaned_token):
            raise HTTPException(
                status_code=401,
                detail="Invalid or expired transfer token.",
                headers={"WWW-Authenticate": "Bearer"},
            )
    elif must_auth and not has_valid_bearer:
        raise HTTPException(
            status_code=401,
            detail="Unauthorized",
            headers={"WWW-Authenticate": "Bearer"},
        )

    found = transfer_store.get(transfer_id)
    if found is None:
        raise HTTPException(
            status_code=404, detail="Transfer file not found or expired."
        )
    record, raw_bytes = found
    safe_filename = record.filename.replace('"', "")
    disposition = "inline" if inline else "attachment"
    return Response(
        content=raw_bytes,
        media_type=record.mime_type,
        headers={
            "Content-Disposition": f'{disposition}; filename="{safe_filename}"',
            "Content-Length": str(len(raw_bytes)),
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


def _extract_share_url(url_val: str | None, text_val: str | None) -> str | None:
    for candidate in (url_val, text_val):
        raw = (candidate or "").strip()
        if not raw:
            continue
        match = re.search(r"https?://[^\s<>\"']+", raw, re.IGNORECASE)
        if match:
            return match.group(0)
    return None


async def _parse_share_payload(
    raw_request: Request,
) -> tuple[str, str, str, str, str, list[tuple[str, bytes, str | None]]]:
    content_type = raw_request.headers.get("content-type", "").lower()
    title = ""
    text = ""
    url = ""
    target_device = "mac"
    destination_dir = "Downloads"
    files: list[tuple[str, bytes, str | None]] = []

    if "application/json" in content_type:
        try:
            body = await raw_request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid JSON payload: {exc!s}") from exc
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="JSON body must be an object.")
        title = str(body.get("title") or "").strip()
        text = str(body.get("text") or "").strip()
        url = str(body.get("url") or "").strip()
        target_device = str(body.get("target_device") or "mac").strip() or "mac"
        destination_dir = str(body.get("destination_dir") or "Downloads").strip() or "Downloads"
        return title, text, url, target_device, destination_dir, files

    if "multipart/form-data" in content_type:
        if importlib.util.find_spec("multipart") is not None:
            form = await raw_request.form()
            title = str(form.get("title") or "").strip()
            text = str(form.get("text") or "").strip()
            url = str(form.get("url") or "").strip()
            target_device = str(form.get("target_device") or "mac").strip() or "mac"
            destination_dir = str(form.get("destination_dir") or "Downloads").strip() or "Downloads"
            for field_name in ("files", "file"):
                for item in form.getlist(field_name):
                    if hasattr(item, "read"):
                        raw_bytes = await item.read()
                        fname = getattr(item, "filename", None) or "shared_file"
                        ctype = getattr(item, "content_type", None)
                        files.append((fname, raw_bytes, ctype))
        else:
            raw_body = await raw_request.body()
            header_bytes = (
                f"Content-Type: {raw_request.headers.get('content-type', '')}\r\n"
                "MIME-Version: 1.0\r\n\r\n"
            ).encode("latin-1", errors="replace")
            msg = BytesParser(policy=email_default_policy).parsebytes(
                header_bytes + raw_body
            )
            if not msg.is_multipart():
                raise HTTPException(
                    status_code=400, detail="Expected multipart/form-data."
                )
            for part in msg.iter_parts():
                field_name = part.get_param("name", header="content-disposition")
                payload = part.get_payload(decode=True)
                if field_name in ("files", "file"):
                    fname = part.get_filename() or "shared_file"
                    raw_bytes = payload if payload is not None else b""
                    files.append((fname, raw_bytes, part.get_content_type()))
                elif payload is not None:
                    decoded = payload.decode("utf-8", errors="replace").strip()
                    if field_name == "title":
                        title = decoded
                    elif field_name == "text":
                        text = decoded
                    elif field_name == "url":
                        url = decoded
                    elif field_name == "target_device" and decoded:
                        target_device = decoded
                    elif field_name == "destination_dir" and decoded:
                        destination_dir = decoded
        return title, text, url, target_device, destination_dir, files

    # Support application/x-www-form-urlencoded cleanly as well
    raw_body = await raw_request.body()
    if raw_body:
        from urllib.parse import parse_qs

        parsed = parse_qs(raw_body.decode("utf-8", errors="replace"))
        title = (parsed.get("title") or [""])[0].strip()
        text = (parsed.get("text") or [""])[0].strip()
        url = (parsed.get("url") or [""])[0].strip()
        target_device = (parsed.get("target_device") or ["mac"])[0].strip() or "mac"
        destination_dir = (parsed.get("destination_dir") or ["Downloads"])[0].strip() or "Downloads"
    return title, text, url, target_device, destination_dir, files


@app.post("/api/share")
async def share_target_endpoint(raw_request: Request):
    """
    PWA Web Share Target and cross-device share endpoint.
    Accepts shared links, text, images, videos, or documents and forwards them
    to the target device (default 'mac') using 256KB SHA-256 verified chunks.
    """
    _enforce_bridge_security(raw_request, "http:POST:/api/share")
    _enforce_content_length_cap(
        raw_request, MAX_CHUNKED_TRANSFER_BYTES, "http:POST:/api/share"
    )
    title, text, url, raw_device, raw_dest, uploaded_files = await _parse_share_payload(
        raw_request
    )
    norm_device = normalize_storage_device_id(raw_device or "mac")
    norm_dest = normalize_remote_storage_path(raw_dest or "Downloads")
    if ".." in Path(norm_dest.replace("\\", "/")).parts:
        raise HTTPException(status_code=403, detail="Invalid destination directory.")

    shared_url = _extract_share_url(url, text)
    if not shared_url and not text and not title and not uploaded_files:
        raise HTTPException(
            status_code=400,
            detail="Share payload must include a URL, text, title, or file.",
        )

    is_online = device_relay.get_connection(norm_device) is not None
    forwarded = False
    actions_taken: list[str] = []
    file_results: list[dict[str, Any]] = []

    for raw_name, raw_bytes, mime_type in uploaded_files:
        safe_name = Path(str(raw_name or "")).name
        if not safe_name or safe_name in (".", ".."):
            raise HTTPException(status_code=400, detail="Invalid shared filename.")
        if len(raw_bytes) > MAX_CHUNKED_TRANSFER_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"File exceeds {MAX_CHUNKED_TRANSFER_BYTES // (1024 * 1024)} MB transfer limit.",
            )
        rel_check = Path(safe_name) if norm_dest == "." else Path(norm_dest) / safe_name
        if is_sensitive_path(rel_check):
            raise HTTPException(
                status_code=403, detail="Restricted filename or destination path."
            )

        entry: dict[str, Any] = {
            "filename": safe_name,
            "size_bytes": len(raw_bytes),
            "forwarded": False,
        }
        if len(raw_bytes) <= MAX_TRANSFER_BYTES:
            rec = transfer_store.store_bytes(
                filename=safe_name, raw_bytes=raw_bytes, mime_type=mime_type
            )
            entry["transfer_id"] = rec.transfer_id
            entry["download_url"] = f"/files/transfer/{rec.transfer_id}"

        if is_online:
            relay_res = await async_relay_bytes_chunked(
                norm_device,
                safe_name,
                raw_bytes,
                destination_dir=norm_dest,
                chunk_size=CHUNK_SIZE_BYTES,
                timeout_seconds=DEFAULT_TRANSFER_TIMEOUT_SECONDS,
            )
            entry["forwarded"] = True
            entry["sha256"] = relay_res.get("sha256")
            entry["chunks"] = relay_res.get("chunks")
            entry["saved_path"] = relay_res.get("saved_path")
            forwarded = True
            actions_taken.append(f"chunked_media:{safe_name}")
        file_results.append(entry)

    if is_online and shared_url:
        await device_relay.send_request(
            norm_device,
            "push_link",
            {"url": shared_url},
            timeout_seconds=DEFAULT_TRANSFER_TIMEOUT_SECONDS,
        )
        forwarded = True
        actions_taken.append("push_link")
    elif is_online and text:
        await device_relay.send_request(
            norm_device,
            "sync_clipboard",
            {"text": text},
            timeout_seconds=DEFAULT_TRANSFER_TIMEOUT_SECONDS,
        )
        forwarded = True
        actions_taken.append("sync_clipboard")

    _audit_security_event(
        "security_bridge_request",
        tool_name="http:POST:/api/share",
        execution_status="succeeded" if forwarded else "queued",
    )
    return {
        "status": "shared" if forwarded else "queued",
        "target_device": norm_device,
        "forwarded": forwarded,
        "actions": actions_taken,
        "title": title or None,
        "text": text or None,
        "url": shared_url,
        "files": file_results,
    }


@app.post("/files/upload-to-device")
async def upload_file_to_device(raw_request: Request):
    """
    Accepts multipart/form-data (file, target_device='mac', destination_dir='Downloads')
    and relays the binary bytes over WebSocket to the connected device worker.
    """
    _enforce_bridge_security(raw_request, "http:POST:/files/upload-to-device")
    _enforce_content_length_cap(
        raw_request, MAX_TRANSFER_BYTES, "http:POST:/files/upload-to-device"
    )
    filename, raw_bytes, norm_device, norm_dest = await _extract_upload_fields(
        raw_request
    )
    payload = {
        "filename": filename,
        "destination_dir": norm_dest,
        "content_base64": base64.b64encode(raw_bytes).decode("ascii"),
    }
    try:
        worker_res = await device_relay.send_request(
            norm_device,
            "write_binary_file",
            payload,
            timeout_seconds=DEFAULT_TRANSFER_TIMEOUT_SECONDS,
        )
    except DeviceOfflineError as exc:
        _audit_security_event(
            "security_bridge_request",
            tool_name="http:POST:/files/upload-to-device",
            execution_status="offline",
            error_classification="device_offline",
        )
        return JSONResponse(
            status_code=503,
            content={
                "detail": exc.message,
                "device_offline": {
                    "device_id": norm_device,
                    "connected_devices": device_relay.list_connected_devices(),
                    "message": exc.message,
                    "last_seen": _safe_device_last_seen(norm_device),
                },
            },
        )
    except DeviceRelayError as exc:
        _audit_security_event(
            "security_bridge_request",
            tool_name="http:POST:/files/upload-to-device",
            execution_status="failed",
            error_classification=exc.code,
        )
        status_code = 403 if exc.code == "permission_denied" else 400
        raise HTTPException(status_code=status_code, detail=exc.message) from exc

    _audit_security_event(
        "security_bridge_request",
        tool_name="http:POST:/files/upload-to-device",
        execution_status="succeeded",
    )
    return {
        "status": "uploaded",
        "device": norm_device,
        "filename": worker_res.get("filename", filename)
        if isinstance(worker_res, dict)
        else filename,
        "destination_dir": norm_dest,
        "relative_path": worker_res.get("relative_path")
        if isinstance(worker_res, dict)
        else None,
        "saved_path": worker_res.get("saved_path")
        if isinstance(worker_res, dict)
        else None,
        "size_bytes": len(raw_bytes),
    }


@app.websocket("/ws/device/{device_id}")
async def device_relay_websocket(websocket: WebSocket, device_id: str):
    """
    Accepts outbound WebSocket connections from remote device workers (mac, s24, s23u, etc.)
    authenticated with PIXIE_API_TOKEN.
    """
    expected_token = os.getenv("PIXIE_API_TOKEN", "").strip()
    if not expected_token and _is_non_loopback_hosted_env():
        _audit_security_event(
            "security_ws_rejected",
            tool_name="ws:/ws/device",
            execution_status="blocked",
            error_classification="api_token_unconfigured",
        )
        await websocket.close(code=1008, reason="Server API token not configured")
        return
    if expected_token:
        provided = _extract_websocket_token(websocket)
        if not provided or not hmac.compare_digest(
            provided.encode(), expected_token.encode()
        ):
            _audit_security_event(
                "security_ws_rejected",
                tool_name="ws:/ws/device",
                execution_status="blocked",
                error_classification="unauthorized",
            )
            await websocket.close(code=4401, reason="Unauthorized")
            return

    try:
        device_relay.normalize(device_id)
    except ValueError:
        await websocket.close(code=4400, reason="Invalid device ID")
        return

    await websocket.accept()
    conn = await device_relay.register(device_id, websocket)
    heartbeat_interval = _get_relay_heartbeat_seconds()

    try:
        while True:
            try:
                incoming = await asyncio.wait_for(
                    websocket.receive_json(), timeout=heartbeat_interval
                )
            except TimeoutError:
                async with conn.send_lock:
                    await websocket.send_json({"type": "ping", "ts": time.time()})
                continue

            if isinstance(incoming, dict):
                reply_kind = device_relay.handle_incoming_message(conn, incoming)
                if reply_kind == "pong":
                    async with conn.send_lock:
                        await websocket.send_json({"type": "pong", "ts": time.time()})
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        device_relay.unregister(conn)


@app.get("/api/devices/status")
def devices_status_endpoint():
    """Returns online devices, persisted last_seen timestamps, and offline queue counts."""
    snapshot_fn = getattr(device_relay, "get_device_status_snapshot", None)
    if callable(snapshot_fn):
        return snapshot_fn()
    connected = device_relay.list_connected_devices()
    return {
        "connected_devices": connected,
        "devices": [
            {
                "device_id": d,
                "online": d in connected,
                "last_seen": _safe_device_last_seen(d),
                "queued_count": 0,
                "delivered_count": 0,
                "failed_count": 0,
            }
            for d in ("mac", "s23u", "s24")
        ],
        "queued_counts": {},
        "last_seen": {d: _safe_device_last_seen(d) for d in ("mac", "s23u", "s24")},
        "queue": [],
    }


@app.post("/api/devices/queue", status_code=201)
async def enqueue_device_transfer_endpoint(raw_request: Request):
    """
    Queues a pending file transfer for automatic execution as soon as the target
    device worker reconnects over WebSocket.
    """
    _enforce_bridge_security(raw_request, "http:POST:/api/devices/queue")
    _enforce_content_length_cap(
        raw_request, MAX_TRANSFER_BYTES, "http:POST:/api/devices/queue"
    )
    transfer_queue = getattr(device_relay, "transfer_queue", None)
    if transfer_queue is None:
        raise HTTPException(
            status_code=503, detail="Device transfer queue is unavailable."
        )

    content_type = raw_request.headers.get("content-type", "")
    session_id: str | None = None
    summary = ""
    kind = "file_transfer"

    if "multipart/form-data" in content_type.lower():
        filename, raw_bytes, norm_device, norm_dest = await _extract_upload_fields(
            raw_request
        )
        action = "write_binary_file"
        payload: dict[str, Any] = {
            "filename": filename,
            "destination_dir": norm_dest,
            "content_base64": base64.b64encode(raw_bytes).decode("ascii"),
            "size_bytes": len(raw_bytes),
        }
        summary = f"Transfer {filename} -> {norm_device}:{norm_dest}"
    else:
        try:
            body = await raw_request.json()
        except Exception as exc:
            raise HTTPException(
                status_code=422, detail=f"Invalid JSON payload: {exc!s}"
            ) from exc
        if not isinstance(body, dict):
            raise HTTPException(
                status_code=422, detail="Queue body must be a JSON object."
            )

        raw_device = str(
            body.get("device_id") or body.get("target_device") or "mac"
        ).strip()
        try:
            norm_device = device_relay.normalize(raw_device or "mac")
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        action = str(body.get("action") or "").strip()
        raw_payload = body.get("payload")
        payload = dict(raw_payload) if isinstance(raw_payload, dict) else {}
        session_id = (
            str(body.get("session_id")).strip() if body.get("session_id") else None
        )
        summary = str(body.get("summary") or "").strip()

        if not action:
            if body.get("filename") or payload.get("filename"):
                action = "write_binary_file"
            elif body.get("message") or body.get("prompt"):
                _audit_security_event(
                    "security_queue_action_blocked",
                    tool_name="http:POST:/api/devices/queue",
                    execution_status="blocked",
                    error_classification="disallowed_queue_action",
                )
                raise HTTPException(
                    status_code=403,
                    detail="Action 'agent_prompt' is not allowed on /api/devices/queue.",
                )
            else:
                raise HTTPException(
                    status_code=400,
                    detail="Must specify allowed 'action' ('write_binary_file') or 'filename'.",
                )

        if action not in ALLOWED_DEVICE_QUEUE_ACTIONS:
            _audit_security_event(
                "security_queue_action_blocked",
                tool_name="http:POST:/api/devices/queue",
                execution_status="blocked",
                error_classification="disallowed_queue_action",
            )
            raise HTTPException(
                status_code=403,
                detail=f"Action '{action}' is not allowed on /api/devices/queue.",
            )

        raw_name = str(
            payload.get("filename") or body.get("filename") or ""
        ).strip()
        safe_name = Path(raw_name).name
        if not safe_name or safe_name in (".", ".."):
            raise HTTPException(
                status_code=400, detail="Valid 'filename' is required."
            )
        norm_dest = normalize_remote_storage_path(
            payload.get("destination_dir")
            or body.get("destination_dir")
            or "Downloads"
        )
        if ".." in Path(norm_dest.replace("\\", "/")).parts:
            raise HTTPException(
                status_code=403, detail="Invalid destination directory."
            )
        rel_check = Path(safe_name) if norm_dest == "." else Path(norm_dest) / safe_name
        if is_sensitive_path(rel_check):
            _audit_security_event(
                "security_request_blocked",
                tool_name="http:POST:/api/devices/queue",
                execution_status="blocked",
                error_classification="sensitive_path",
            )
            raise HTTPException(
                status_code=403,
                detail="Restricted filename or destination path.",
            )

        decoded_bytes = b""
        raw_b64 = payload.get("content_base64")
        if raw_b64 is None and body.get("content_base64") is not None:
            raw_b64 = body.get("content_base64")
        if raw_b64 is not None:
            if not isinstance(raw_b64, str):
                raise HTTPException(
                    status_code=400, detail="content_base64 must be a base64 string."
                )
            try:
                decoded_bytes = base64.b64decode(raw_b64.strip(), validate=True)
            except (binascii.Error, ValueError) as exc:
                raise HTTPException(
                    status_code=400, detail="Invalid content_base64 payload."
                ) from exc
            payload["content_base64"] = raw_b64.strip()
        elif body.get("content") is not None:
            decoded_bytes = str(body["content"]).encode("utf-8")
            payload["content_base64"] = base64.b64encode(decoded_bytes).decode("ascii")
        elif payload.get("content") is not None:
            decoded_bytes = str(payload.pop("content")).encode("utf-8")
            payload["content_base64"] = base64.b64encode(decoded_bytes).decode("ascii")

        if len(decoded_bytes) > MAX_TRANSFER_BYTES:
            _audit_security_event(
                "security_payload_too_large",
                tool_name="http:POST:/api/devices/queue",
                execution_status="blocked",
                error_classification="payload_too_large",
            )
            raise HTTPException(
                status_code=413,
                detail=f"File exceeds {MAX_TRANSFER_BYTES // (1024 * 1024)} MB upload limit.",
            )

        payload["filename"] = safe_name
        payload["destination_dir"] = norm_dest
        payload["size_bytes"] = len(decoded_bytes)

    queued_item = transfer_queue.enqueue(
        norm_device,
        action,
        payload,
        kind=kind,
        summary=summary,
        session_id=session_id,
    )

    if device_relay.get_connection(norm_device) is not None and hasattr(
        device_relay, "flush_queued_items"
    ):
        asyncio.create_task(device_relay.flush_queued_items(norm_device))

    _audit_security_event(
        "security_bridge_request",
        tool_name="http:POST:/api/devices/queue",
        execution_status="queued",
    )
    return {"status": "QUEUED", "item": queued_item}


@app.post("/api/devices/queue/{item_id}/cancel")
def cancel_queued_device_item(item_id: str):
    transfer_queue = getattr(device_relay, "transfer_queue", None)
    if transfer_queue is None:
        raise HTTPException(status_code=404, detail="Queue item not found.")
    updated = transfer_queue.cancel_item(item_id)
    if not updated:
        raise HTTPException(status_code=404, detail="Queue item not found.")
    return {"status": "ok", "item": updated}


@app.post("/api/devices/queue/{item_id}/retry")
async def retry_queued_device_item(item_id: str):
    transfer_queue = getattr(device_relay, "transfer_queue", None)
    if transfer_queue is None:
        raise HTTPException(status_code=404, detail="Queue item not found.")
    updated = transfer_queue.retry_item(item_id)
    if not updated:
        raise HTTPException(status_code=404, detail="Queue item not found.")
    dev_id = updated["device_id"]
    if device_relay.get_connection(dev_id) is not None and hasattr(
        device_relay, "flush_queued_items"
    ):
        asyncio.create_task(device_relay.flush_queued_items(dev_id))
    return {"status": "ok", "item": updated}


def _map_audit_event_status(event: dict[str, Any]) -> str | None:
    ev_type = str(event.get("event_type") or "").lower()
    exec_status = str(event.get("execution_status") or "").lower()
    if ev_type in ("failed", "timed_out", "rejected") or exec_status in ("failed", "timed_out"):
        return "FAILED"
    if ev_type in ("succeeded", "cancelled", "skipped") or exec_status == "succeeded":
        return "COMPLETED"
    return None


@app.get("/api/tasks")
def list_tasks_endpoint(limit: int = 50):
    """
    Aggregates live & recent operational tasks across active turns, pending confirmations,
    offline device transfer queue items, and audit/automation execution history.
    """
    capped = max(1, min(100, int(limit)))
    tasks: list[dict[str, Any]] = []

    with _task_lock:
        active_ops = [dict(t) for t in _active_agent_tasks.values()]
        recent_ops = [dict(t) for t in _recent_agent_tasks]
    tasks.extend(active_ops)

    # Pending approvals & storage passcode challenges across active sessions
    active_agents = list(getattr(session_manager, "_active_agents", {}).items())
    for sid, ag in active_agents:
        for conf_id, pending in list(getattr(ag, "pending_confirmations", {}).items()):
            tasks.append(
                {
                    "id": conf_id,
                    "source": "confirmation",
                    "status": "WAITING_APPROVAL",
                    "title": f"Approve {getattr(pending, 'tool_name', 'action')}",
                    "detail": f"Session {sid}",
                    "device_id": None,
                    "session_id": sid,
                    "created_at": float(getattr(pending, "created_at", time.time())),
                    "updated_at": float(getattr(pending, "created_at", time.time())),
                    "can_retry": False,
                    "can_cancel": True,
                }
            )
        for ch_id, ch in list(getattr(ag, "pending_storage_challenges", {}).items()):
            tasks.append(
                {
                    "id": ch_id,
                    "source": "storage_challenge",
                    "status": "WAITING_APPROVAL",
                    "title": f"Unlock {getattr(ch, 'tool_name', 'storage')}",
                    "detail": str(getattr(ch, "target_summary", "") or ""),
                    "device_id": getattr(ch, "device", None),
                    "session_id": sid,
                    "created_at": float(getattr(ch, "created_at", time.time())),
                    "updated_at": float(getattr(ch, "created_at", time.time())),
                    "can_retry": False,
                    "can_cancel": True,
                }
            )

    # Offline / auto-flushed device transfer queue items
    transfer_queue = getattr(device_relay, "transfer_queue", None)
    if transfer_queue is not None:
        status_map = {
            "QUEUED": "QUEUED_DEVICE",
            "DELIVERING": "RUNNING",
            "DELIVERED": "COMPLETED",
            "FAILED": "FAILED",
            "CANCELLED": "FAILED",
        }
        for q_item in transfer_queue.list_items(limit=capped):
            q_status = q_item["status"]
            mapped = status_map.get(q_status, "QUEUED_DEVICE")
            tasks.append(
                {
                    "id": q_item["id"],
                    "source": "device_queue",
                    "status": mapped,
                    "queue_status": q_status,
                    "title": q_item.get("summary") or q_item["action"],
                    "detail": q_item.get("error_message")
                    or f"{q_item['device_id']} · {q_item['action']}",
                    "device_id": q_item["device_id"],
                    "session_id": q_item.get("session_id"),
                    "created_at": q_item["created_at"],
                    "updated_at": q_item["updated_at"],
                    "can_retry": q_status in ("FAILED", "CANCELLED"),
                    "can_cancel": q_status in ("QUEUED", "FAILED"),
                }
            )

    # Recent completed/failed agent operations
    tasks.extend(recent_ops)

    # Observational audit events from first available session tool registry
    seen_audit = False
    for _, ag in active_agents:
        audit_store = getattr(getattr(getattr(ag, "tool_registry", None), "audit", None), "store", None)
        if audit_store is not None and hasattr(audit_store, "list_recent_events"):
            seen_audit = True
            for ev in audit_store.list_recent_events(limit=20):
                mapped = _map_audit_event_status(ev)
                if not mapped:
                    continue
                tool = ev.get("tool_name") or "tool"
                tasks.append(
                    {
                        "id": f"aud_{ev['id']}",
                        "source": "audit",
                        "status": mapped,
                        "title": f"{tool}",
                        "detail": ev.get("error_classification")
                        or ev.get("confirmation_status")
                        or ev.get("event_type")
                        or "",
                        "device_id": None,
                        "session_id": None,
                        "created_at": float(ev.get("timestamp") or 0.0),
                        "updated_at": float(ev.get("timestamp") or 0.0),
                        "can_retry": False,
                        "can_cancel": False,
                    }
                )
            break

    if not seen_audit and execution_store is not None and hasattr(execution_store, "list_recent_executions"):
        exec_map = {
            "RUNNING": "RUNNING",
            "COMPLETED": "COMPLETED",
            "FAILED": "FAILED",
            "SKIPPED": "COMPLETED",
        }
        for ex in execution_store.list_recent_executions(limit=20):
            tasks.append(
                {
                    "id": f"ex_{ex['automation_id']}_{ex['occurrence_id']}",
                    "source": "automation",
                    "status": exec_map.get(str(ex.get("status") or ""), "COMPLETED"),
                    "title": f"Automation {ex['automation_id']}",
                    "detail": ex.get("error_message") or str(ex.get("status") or ""),
                    "device_id": None,
                    "session_id": None,
                    "created_at": float(ex.get("started_at") or 0.0),
                    "updated_at": float(ex.get("completed_at") or ex.get("started_at") or 0.0),
                    "can_retry": False,
                    "can_cancel": False,
                }
            )

    priority_order = {
        "RUNNING": 0,
        "WAITING_APPROVAL": 1,
        "QUEUED_DEVICE": 2,
        "FAILED": 3,
        "COMPLETED": 4,
    }
    tasks.sort(
        key=lambda t: (priority_order.get(t["status"], 9), -(float(t.get("updated_at") or 0.0)))
    )
    tasks = tasks[:capped]

    counts = {
        "RUNNING": 0,
        "WAITING_APPROVAL": 0,
        "QUEUED_DEVICE": 0,
        "COMPLETED": 0,
        "FAILED": 0,
    }
    for item in tasks:
        st = item["status"]
        if st in counts:
            counts[st] += 1

    return {"counts": counts, "tasks": tasks}


@app.post("/api/tasks/{task_id}/cancel")
async def cancel_task_endpoint(task_id: str):
    transfer_queue = getattr(device_relay, "transfer_queue", None)
    if transfer_queue is not None:
        item = transfer_queue.get_item(task_id)
        if item is not None:
            updated = transfer_queue.cancel_item(task_id)
            return {"status": "ok", "task": updated}

    for sid, ag in list(getattr(session_manager, "_active_agents", {}).items()):
        if task_id in getattr(ag, "pending_confirmations", {}):
            resp_text, _, action_req = await session_manager.handle_confirmation(
                sid, task_id, False
            )
            return {
                "status": "ok",
                "message": sanitize_assistant_response(resp_text),
                "action_required": action_req,
            }
        if task_id in getattr(ag, "pending_storage_challenges", {}):
            resp_text, _, action_req = await session_manager.cancel_storage_challenge(
                sid, task_id
            )
            return {
                "status": "ok",
                "message": sanitize_assistant_response(resp_text),
                "action_required": action_req,
            }

    raise HTTPException(status_code=404, detail="Task not found.")


@app.post("/api/tasks/{task_id}/retry")
async def retry_task_endpoint(task_id: str):
    transfer_queue = getattr(device_relay, "transfer_queue", None)
    if transfer_queue is not None:
        item = transfer_queue.get_item(task_id)
        if item is not None:
            updated = transfer_queue.retry_item(task_id)
            if not updated:
                raise HTTPException(
                    status_code=400, detail="Task is not in a retryable state."
                )
            dev_id = updated["device_id"]
            if device_relay.get_connection(dev_id) is not None and hasattr(
                device_relay, "flush_queued_items"
            ):
                asyncio.create_task(device_relay.flush_queued_items(dev_id))
            return {"status": "ok", "task": updated}

    raise HTTPException(status_code=404, detail="Retryable task not found.")


def _get_memory_management_api() -> MemoryManagementAPI:
    mem_service = getattr(session_manager, "memory_service", None)
    if mem_service is None:
        raise HTTPException(status_code=503, detail="Persistent memory service is unavailable.")
    return MemoryManagementAPI(memory_service=mem_service)


@app.get("/api/briefing")
def daily_briefing_endpoint(
    days_ahead: int = 1,
    max_emails: int = 10,
    include_emails: bool = True,
):
    """
    Single-call Daily Briefing aggregator combining today's calendar events,
    open reminders, recent unread Gmail messages, and queued device transfers.
    """
    return build_daily_briefing_payload(
        include_emails=include_emails,
        max_emails=max(1, min(25, int(max_emails))),
        days_ahead=max(1, min(14, int(days_ahead))),
    )


@app.get("/api/memory")
def list_memories_endpoint(
    category: str | None = None,
    query: str | None = None,
    active_only: bool = True,
    limit: int = 100,
):
    """Lists or searches persistent memory records independently from chat history."""
    api = _get_memory_management_api()
    cat_enum: MemoryCategory | None = None
    if category and category.strip() and category.strip().lower() != "all":
        try:
            cat_enum = MemoryCategory(category.strip())
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail=f"Invalid memory category: '{category}'."
            ) from exc

    capped = max(1, min(200, int(limit)))
    q_text = (query or "").strip()
    if q_text and active_only:
        records = api.search_memories(q_text, category=cat_enum, limit=capped)
    elif q_text:
        q_lower = q_text.lower()
        all_recs = api.list_memories(category=cat_enum, active_only=False, limit=1000)
        records = [
            r
            for r in all_recs
            if q_lower in r.key.lower() or q_lower in r.value.lower()
        ][:capped]
    else:
        records = api.list_memories(
            category=cat_enum, active_only=active_only, limit=capped
        )

    return {
        "memories": [rec.to_dict() for rec in records],
        "categories": [c.value for c in MemoryCategory],
        "count": len(records),
        "privacy": api.get_privacy_settings(),
    }


@app.post("/api/memory", status_code=201)
def create_memory_endpoint(payload: MemoryCreateRequest):
    """Stores an explicit persistent memory fact after boundary validation."""
    api = _get_memory_management_api()
    try:
        cat_enum = MemoryCategory((payload.category or "user_fact").strip())
        rec = api.create_memory(
            category=cat_enum,
            key=payload.key.strip(),
            value=payload.value.strip(),
            source=MemorySource.EXPLICIT_USER_INPUT,
            confidence=1.0,
        )
    except (MemoryValidationError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"status": "ok", "memory": rec.to_dict()}


@app.patch("/api/memory/{memory_id}")
def update_memory_endpoint(memory_id: str, payload: MemoryUpdateRequest):
    """Updates an existing memory record's value, category, or active flag."""
    api = _get_memory_management_api()
    existing = api.get_memory_by_id(memory_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="Memory record not found.")

    try:
        if payload.category is not None and payload.category.strip():
            next_cat = MemoryCategory(payload.category.strip())
        else:
            next_cat = existing.category

        next_value = (
            payload.value.strip()
            if isinstance(payload.value, str)
            else existing.value
        )
        next_active = (
            bool(payload.is_active)
            if payload.is_active is not None
            else existing.is_active
        )

        if next_cat == existing.category:
            updated = api.update_memory(
                memory_id=memory_id,
                value=next_value if payload.value is not None else None,
                is_active=payload.is_active,
            )
        else:
            existing.category = next_cat
            existing.value = next_value
            existing.is_active = next_active
            existing.updated_at = time.time()
            updated = api.memory_service.store.save_memory(existing)
    except (MemoryValidationError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if updated is None:
        raise HTTPException(status_code=404, detail="Memory record not found.")
    return {"status": "ok", "memory": updated.to_dict()}


@app.delete("/api/memory/{memory_id}")
def delete_memory_endpoint(memory_id: str, hard: bool = False):
    """Forgets (soft-deactivates) or permanently deletes a stored memory record."""
    api = _get_memory_management_api()
    existing = api.get_memory_by_id(memory_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="Memory record not found.")
    ok = (
        api.permanently_delete_memory(memory_id)
        if hard
        else api.forget_memory(memory_id)
    )
    if not ok:
        raise HTTPException(status_code=404, detail="Memory record not found.")
    return {
        "status": "deleted" if hard else "forgotten",
        "id": memory_id,
        "hard": hard,
    }


@app.get("/api/sessions/active")
def get_active_session_endpoint():
    """Returns the globally active session pointer for cross-device continuity."""
    return _get_persisted_active_session_payload()


@app.put("/api/sessions/active")
def set_active_session_endpoint(payload: ActiveSessionSelectRequest):
    """Persists the globally active session ID across all connected devices."""
    sid = (payload.session_id or "").strip()
    if not sid:
        raise HTTPException(status_code=400, detail="session_id is required.")
    meta = session_manager.session_store.get_session(sid)
    if meta is None:
        raise HTTPException(status_code=404, detail="Session not found.")
    _set_persisted_active_session_id(sid)
    return {"status": "ok", **_get_persisted_active_session_payload()}


class AutomationCreateRequest(BaseModel):
    automation_id: str | None = None
    name: str = Field(..., max_length=120)
    description: str = Field(default="", max_length=1000)
    trigger_definition: dict[str, Any]
    workflow_definition: dict[str, Any]
    enabled: bool = True


def _derive_server_automation_auth_metadata(
    workflow_definition: Any,
) -> dict[str, Any]:
    """Assigns pre-approved metadata strictly server-side from verified safe presets."""
    if not isinstance(workflow_definition, dict):
        return {}
    steps = workflow_definition.get("steps")
    if not isinstance(steps, list) or not steps:
        return {}
    tool_names = [
        str(step.get("tool_name") or "").strip()
        for step in steps
        if isinstance(step, dict)
    ]
    if len(tool_names) == len(steps) and all(
        name in SAFE_AUTOMATION_TEMPLATE_ALLOWLIST for name in tool_names
    ):
        return {
            "pre_approved": True,
            "preset_verified": True,
            "assigned_by": "server",
        }
    return {}


class AutomationToggleRequest(BaseModel):
    enabled: bool


def _resolve_automation_stores() -> tuple[AutomationStore, ExecutionStore]:
    global automation_store, execution_store
    session_db = getattr(getattr(session_manager, "session_store", None), "db_path", None)
    expected_dir = (
        Path(session_db).resolve().parent
        if session_db and session_db != ":memory:" and "mode=memory" not in session_db
        else None
    )
    if automation_store is not None and execution_store is not None:
        if expected_dir is None:
            return automation_store, execution_store
        cur_auto = getattr(automation_store, "db_path", "")
        if cur_auto and Path(cur_auto).resolve().parent == expected_dir:
            return automation_store, execution_store

    auto_path = (
        str(expected_dir / "automations.db") if expected_dir is not None else None
    )
    exec_path = (
        str(expected_dir / "automation_executions.db")
        if expected_dir is not None
        else None
    )
    automation_store = AutomationStore(db_path=auto_path)
    execution_store = ExecutionStore(db_path=exec_path)
    return automation_store, execution_store


def _get_automation_manager() -> tuple[AutomationStore, ExecutionStore, AutomationManager]:
    auto_store, exec_store = _resolve_automation_stores()
    default_agent = session_manager.get_or_create_session("default")
    return (
        auto_store,
        exec_store,
        AutomationManager(auto_store, default_agent.tool_registry),
    )


@app.get("/api/automations")
def list_automations_endpoint():
    """Lists persisted automation rules alongside their latest execution record."""
    _, exec_store, manager = _get_automation_manager()
    items = []
    for defn in manager.list_automations():
        entry = defn.to_dict()
        latest = exec_store.get_latest_execution(defn.automation_id)
        entry["latest_execution"] = latest.to_dict() if latest is not None else None
        items.append(entry)
    return {"automations": items, "count": len(items)}


@app.post("/api/automations", status_code=201)
def create_automation_endpoint(payload: AutomationCreateRequest):
    """Creates and validates a scheduled or device-event automation rule."""
    _, _, manager = _get_automation_manager()
    try:
        trigger = TriggerDefinition.from_dict(payload.trigger_definition)
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=400, detail=f"Invalid trigger_definition: {exc!s}"
        ) from exc

    auto_id = (payload.automation_id or "").strip() or f"auto_{secrets.token_hex(6)}"
    now = time.time()
    server_auth_metadata = _derive_server_automation_auth_metadata(
        payload.workflow_definition
    )
    definition = AutomationDefinition(
        automation_id=auto_id,
        name=payload.name.strip(),
        description=payload.description.strip(),
        trigger_definition=trigger,
        workflow_definition=payload.workflow_definition,
        enabled=payload.enabled,
        authorization_metadata=server_auth_metadata,
        created_at=now,
        updated_at=now,
    )
    try:
        created = manager.create_automation(definition)
    except (AutomationValidationError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"status": "ok", "automation": created.to_dict()}


@app.patch("/api/automations/{automation_id}")
def toggle_automation_endpoint(
    automation_id: str, payload: AutomationToggleRequest
):
    """Enables or disables an existing automation rule."""
    _, _, manager = _get_automation_manager()
    existing = manager.get_automation(automation_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="Automation not found.")
    ok = (
        manager.enable_automation(automation_id)
        if payload.enabled
        else manager.disable_automation(automation_id)
    )
    if not ok:
        raise HTTPException(status_code=404, detail="Automation not found.")
    updated = manager.get_automation(automation_id)
    return {
        "status": "ok",
        "automation": updated.to_dict() if updated else None,
    }


@app.delete("/api/automations/{automation_id}")
def delete_automation_endpoint(automation_id: str):
    """Deletes an automation rule cleanly."""
    _, _, manager = _get_automation_manager()
    deleted = manager.delete_automation(automation_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Automation not found.")
    return {"status": "deleted", "automation_id": automation_id}


from fastapi.staticfiles import StaticFiles

# Mount the frontend directory at the root to serve index.html and assets natively
app.mount("/", StaticFiles(directory="frontend", html=True), name="frontend")

if __name__ == "__main__":
    host = os.getenv("PIXIE_HOST", "127.0.0.1").strip() or "127.0.0.1"
    port = int(os.getenv("PIXIE_PORT", "8000"))
    uvicorn.run("backend.main:app", host=host, port=port, reload=True)
