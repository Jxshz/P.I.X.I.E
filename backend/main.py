import hmac
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from backend.agent.core import RateLimitException
from backend.agent.session_manager import SessionManager
from backend.automation.scheduler import TriggerScheduler
from backend.security.kill_switch import (
    is_killed,
    reset_kill_switch,
    trigger_kill_switch,
)
from backend.security.passcode import (
    UNLOCK_HEADER_NAME,
    check_unlock_rate_limit,
    get_unlock_ttl_minutes,
    is_passcode_configured,
    issue_unlock_token,
    lock_session,
    record_failed_unlock_attempt,
    reset_failed_unlock_attempts,
    verify_passcode,
    verify_unlock_token,
)
from backend.storage.automation_store import AutomationStore
from backend.storage.execution_store import ExecutionStore

# from backend.automation.worker import AutomationWorker  # removed (Phase 11.5 cleanup)

# Application-level SessionManager instance (Sole orchestration layer)
db_path = os.getenv("DB_PATH")
session_manager = SessionManager(db_path=db_path)

# Phase 11.4 Automation Scheduler and Phase 11.5 Worker
scheduler = None
automation_worker = None
automation_store = None
execution_store = None


def __getattr__(name: str):
    if name == "agent":
        return session_manager.get_or_create_session("default")
    raise AttributeError(f"module '{__name__}' has no attribute '{name}'")


@asynccontextmanager
async def lifespan(app: FastAPI):
    global scheduler, automation_store, execution_store
    if os.getenv("DISABLE_SCHEDULER") != "1":
        automation_store = AutomationStore()
        execution_store = ExecutionStore()
        scheduler = TriggerScheduler(
            automation_store, execution_store, has_worker=False
        )
        scheduler.start()

        # automation_worker = AutomationWorker(execution_store, scheduler.queue)
        # automation_worker.start()  # removed (Phase 11.5 cleanup)
    yield
    # if automation_worker:
    # await automation_worker.stop()  # removed (Phase 11.5 cleanup)
    if scheduler:
        await scheduler.stop()
    session_manager.close()
    if automation_store:
        automation_store.close()
    if execution_store:
        execution_store.close()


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


def _get_allowed_origins() -> list[str]:
    raw = os.getenv("PIXIE_ALLOWED_ORIGINS", DEFAULT_ALLOWED_ORIGINS)
    origins = [o.strip().rstrip("/") for o in raw.split(",") if o.strip()]
    if not origins:
        origins = [o.strip() for o in DEFAULT_ALLOWED_ORIGINS.split(",")]
    if "*" not in origins:
        for tauri_origin in ALWAYS_ALLOWED_TAURI_ORIGINS:
            if tauri_origin not in origins:
                origins.append(tauri_origin)
    return origins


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


def _is_passcode_protected(method: str, path: str) -> bool:
    if method == "OPTIONS":
        return False
    normalized = path.rstrip("/") or "/"
    if normalized in ("/chat", "/voice", "/confirm", "/usage/history", "/api/clear"):
        return True
    return normalized == "/sessions" or normalized.startswith("/sessions/")


app = FastAPI(title="P.I.X.I.E. Backend", version="0.1.0", lifespan=lifespan)


@app.middleware("http")
async def enforce_passcode_auth(request: Request, call_next):
    if is_passcode_configured() and _is_passcode_protected(
        request.method, request.url.path
    ):
        unlock_token = request.headers.get(UNLOCK_HEADER_NAME, "").strip()
        if not verify_unlock_token(unlock_token):
            return JSONResponse(
                status_code=401,
                content={
                    "detail": "Passcode unlock required",
                    "passcode_required": True,
                },
                headers={"WWW-Authenticate": "Pixie-Unlock"},
            )
    return await call_next(request)


@app.middleware("http")
async def enforce_api_token_auth(request: Request, call_next):
    expected_token = os.getenv("PIXIE_API_TOKEN", "").strip()
    if expected_token and not _is_auth_exempt(request.method, request.url.path):
        auth_header = request.headers.get("Authorization", "")
        scheme, _, provided_token = auth_header.partition(" ")
        if (
            scheme.lower() != "bearer"
            or not provided_token
            or not hmac.compare_digest(
                provided_token.encode("utf-8"),
                expected_token.encode("utf-8"),
            )
        ):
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
    expose_headers=[UNLOCK_HEADER_NAME],
)


class ChatRequest(BaseModel):
    message: str
    session_id: str | None = None


class ActionRequest(BaseModel):
    confirmation_id: str
    tool_name: str
    arguments: dict[str, Any]


class ChatResponse(BaseModel):
    response: str
    spoken_response: str | None = None
    action_required: ActionRequest | None = None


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
    title: str | None = "New Chat"
    session_id: str | None = None


class UpdateSessionRequest(BaseModel):
    title: str


class PasscodeUnlockRequest(BaseModel):
    passcode: str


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


@app.get("/health")
def health_check():
    if is_passcode_configured():
        return {"status": "ok", "passcode_required": True}
    return {"status": "ok"}


@app.post("/api/auth/unlock")
def unlock_auth_endpoint(payload: PasscodeUnlockRequest, request: Request):
    """
    Verifies the user passcode and returns a signed short-lived X-Pixie-Unlock token.
    Rate-limited to max 5 failed attempts per minute per client.
    """
    if not is_passcode_configured():
        raise HTTPException(status_code=400, detail="Passcode lock is not configured.")

    client_key = request.client.host if request.client else "local"
    allowed, retry_after = check_unlock_rate_limit(client_key)
    if not allowed:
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
        return JSONResponse(
            status_code=401,
            content={"detail": "Invalid passcode"},
            headers={"WWW-Authenticate": "Pixie-Unlock"},
        )

    reset_failed_unlock_attempts(client_key)
    token, expires_at = issue_unlock_token()
    return JSONResponse(
        status_code=200,
        content={
            "unlocked": True,
            "token": token,
            "expires_at": expires_at,
            "ttl_minutes": get_unlock_ttl_minutes(),
        },
        headers={UNLOCK_HEADER_NAME: token},
    )


@app.post("/api/auth/lock")
def lock_auth_endpoint(request: Request):
    """
    Immediately locks the active session by revoking the provided X-Pixie-Unlock token
    (or invalidating all issued unlock tokens when no token header is provided).
    """
    unlock_token = request.headers.get(UNLOCK_HEADER_NAME, "").strip()
    lock_session(unlock_token or None)
    return {"locked": True, "status": "locked"}


def _rate_limit_json_response(exc: RateLimitException) -> JSONResponse:
    retry_after = str(exc.retry_after or 60)
    return JSONResponse(
        status_code=429,
        content={"response": exc.message, "spoken_response": exc.message},
        headers={"Retry-After": retry_after},
    )


@app.post("/chat", response_model=ChatResponse)
async def chat_endpoint(request: ChatRequest):
    """
    Receives user input from the frontend and processes it routed via SessionManager.
    """
    sid = resolve_target_session_id(request.session_id)
    try:
        (
            response_text,
            spoken_response,
            action_required,
        ) = await session_manager.process_intent(sid, request.message)
        return ChatResponse(
            response=response_text,
            spoken_response=spoken_response,
            action_required=ActionRequest(**action_required)
            if action_required
            else None,
        )
    except RateLimitException as e:
        return _rate_limit_json_response(e)


@app.post("/voice", response_model=ChatResponse)
async def voice_endpoint(request: ChatRequest):
    """
    Receives voice transcript and processes it routed via SessionManager.
    """
    sid = resolve_target_session_id(request.session_id)
    try:
        (
            response_text,
            spoken_response,
            action_required,
        ) = await session_manager.process_intent(sid, request.message)
        return ChatResponse(
            response=response_text,
            spoken_response=spoken_response,
            action_required=ActionRequest(**action_required)
            if action_required
            else None,
        )
    except RateLimitException as e:
        return _rate_limit_json_response(e)


@app.post("/confirm", response_model=ChatResponse)
async def confirm_endpoint(request: ConfirmRequest):
    """
    Handles user confirmation for pending tool executions routed via SessionManager.
    """
    sid = resolve_target_session_id(request.session_id)
    try:
        (
            response_text,
            spoken_response,
            action_required,
        ) = await session_manager.handle_confirmation(
            sid, request.confirmation_id, request.approved
        )
        return ChatResponse(
            response=response_text,
            spoken_response=spoken_response,
            action_required=ActionRequest(**action_required)
            if action_required
            else None,
        )
    except RateLimitException as e:
        return _rate_limit_json_response(e)


@app.get("/status")
def status_endpoint():
    """
    Exposes PIXIE's global Token Telemetry status safely via SessionManager.
    """
    gov_status = session_manager.governor.get_status()

    rpm_limit = gov_status["rpm_limit"]
    tpm_limit = gov_status["tpm_limit"]
    rpd_limit = gov_status["rpd_limit"]
    tpd_limit = gov_status["tpd_limit"]

    req_min = gov_status["requests_minute"]
    tok_min = gov_status["tokens_minute"]
    req_day = gov_status["requests_day"]
    tok_day = gov_status["tokens_day"]

    halted = is_killed()
    return {
        "status": "online",
        "system_status": "HALTED" if halted else "ACTIVE",
        "killed": halted,
        "model": session_manager.model,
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
        "tpd_remaining": max(0, tpd_limit - tok_day),
    }


@app.get("/usage/history")
def usage_history_endpoint():
    """
    Returns historical usage telemetry for the last 30 days.
    """
    return session_manager.usage_store.get_daily_history(days=30)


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
    return {
        "system_status": "HALTED" if halted else "ACTIVE",
        "killed": halted,
    }


# ==========================================
# REST /sessions API (Phase 5.2.3)
# ==========================================


@app.post("/sessions", response_model=SessionResponse, status_code=201)
def create_session_endpoint(request: CreateSessionRequest | None = None):
    """
    Creates a new persistent chat session via SessionManager.
    """
    req_title = request.title if request and request.title else "New Chat"
    req_sid = request.session_id if request else None

    if req_sid and session_manager.session_store.get_session(req_sid):
        raise HTTPException(status_code=400, detail="Session ID already exists.")

    try:
        created_agent = session_manager.create_session(
            title=req_title, session_id=req_sid
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to create session: {e!s}")

    meta = session_manager.session_store.get_session(created_agent.session_id)
    if not meta:
        raise HTTPException(
            status_code=500, detail="Failed to retrieve created session metadata."
        )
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
    Retrieves stored messages for an existing session.
    """
    meta = session_manager.session_store.get_session(session_id)
    if not meta:
        raise HTTPException(status_code=404, detail="Session not found")
    messages = session_manager.session_store.get_messages(session_id)
    return [MessageResponse(**m) for m in messages]


from fastapi.staticfiles import StaticFiles

# Mount the frontend directory at the root to serve index.html and assets natively
app.mount("/", StaticFiles(directory="frontend", html=True), name="frontend")

if __name__ == "__main__":
    host = os.getenv("PIXIE_HOST", "127.0.0.1").strip() or "127.0.0.1"
    port = int(os.getenv("PIXIE_PORT", "8000"))
    uvicorn.run("backend.main:app", host=host, port=port, reload=True)
