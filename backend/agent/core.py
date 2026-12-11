import asyncio
import json
import logging
import re
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import groq
import httpx
from dotenv import load_dotenv
from groq import AsyncGroq

from backend.agent.orchestration import ActionOrchestrator
from backend.agent.personality import (
    SYSTEM_PROMPT,
    format_display_response,
    generate_spoken_response,
)
from backend.agent.token_governor import TokenGovernor
from backend.audit.observer import AuditEventType
from backend.devices.relay import normalize_storage_device_id
from backend.llm import (
    PROVIDER_GROQ,
    LLMProvider,
    ProviderAPIStatusError,
    ProviderRateLimitError,
    contains_reasoning_blocks,
    get_configured_primary_model,
    get_configured_primary_provider,
    get_groq_sdk_base_url,
    get_groq_timeout,
    is_rate_limit_or_tpm_error,
    is_tool_use_failed_error,
    resolve_fallback_model,
    resolve_tool_use_fallback_model,
    strip_reasoning_blocks,
)
from backend.llm.provider import extract_retry_after_seconds
from backend.memory import (
    MemoryCommandExecutor,
    MemoryCommandIntent,
    MemoryCommandParser,
    MemoryContextBuilder,
    MemoryManagementAPI,
    MemoryObservabilityService,
    MemoryRetriever,
    MemoryService,
    MemoryUXFormatter,
)
from backend.storage.memory_audit_store import MemoryAuditStore
from backend.storage.session_store import SessionStore
from backend.storage.usage_store import UsageStore
from backend.tools import SystemDiagnosticsTool, ToolRegistry
from backend.tools.registry import (
    ConfirmationRequiredException,
    StoragePasscodeRequiredException,
)

# Load .env from the project root
env_path = Path(__file__).parent.parent.parent / ".env"
load_dotenv(dotenv_path=env_path)

logger = logging.getLogger(__name__)

MAX_VERBATIM_TURNS = 12
MAX_ROLLING_SUMMARY_CHARS = 700
MAX_EXTRACTED_FACTS = 12

_FACT_EXTRACTION_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "name",
        re.compile(
            r"\b(?:my name is|call me)\s+([A-Za-z][A-Za-z0-9 .'-]{1,40})",
            re.IGNORECASE,
        ),
    ),
    (
        "preference",
        re.compile(
            r"\b(?:i (?:really )?(?:prefer|like|love|hate|dislike|always use))\s+([^.!?\n]{3,80})",
            re.IGNORECASE,
        ),
    ),
    (
        "profile",
        re.compile(
            r"\b(?:i (?:live|work|study|am based) (?:in|at|on)|my (?:timezone|role|job|project|goal|deadline|email|device) is)\s+([^.!?\n]{2,80})",
            re.IGNORECASE,
        ),
    ),
    (
        "note",
        re.compile(
            r"\b(?:remember that|please remember|don't forget)\s+([^.!?\n]{4,100})",
            re.IGNORECASE,
        ),
    ),
)


def _extract_facts_from_text(text: str) -> list[str]:
    """Extracts concise user facts and preferences deterministically without extra LLM calls."""
    cleaned = " ".join((text or "").split()).strip()
    if not cleaned:
        return []
    found: list[str] = []
    for label, pattern in _FACT_EXTRACTION_RULES:
        for match in pattern.finditer(cleaned):
            val = match.group(1).strip(" ,.;:!?\"'")
            if not val or len(val) < 2:
                continue
            entry = f"{label}: {val[:90]}"
            if entry.lower() not in {f.lower() for f in found}:
                found.append(entry)
    return found


_TOOL_USE_RETRY_INSTRUCTION = (
    "Your previous tool call failed JSON schema validation (tool_use_failed). "
    "Retry using strictly valid JSON arguments matching the tool schema "
    "(use native JSON booleans true/false and integers, never stringified primitives), "
    "or answer directly without calling a tool if none is required."
)


class RateLimitException(Exception):
    """Raised when the Token Governor or upstream LLM provider blocks a request."""

    def __init__(self, message: str, retry_after: int | None = None):
        self.message = message
        self.retry_after = retry_after if retry_after and retry_after > 0 else 60
        super().__init__(self.message)


_SENSITIVE_ERROR_PATTERN = re.compile(
    r"(traceback|file\s+\"|headers\s*=|x-request-id|authorization|bearer\s+"
    r"|cookie|api[_-]?key|gsk_[A-Za-z0-9]{10,}|sk-[A-Za-z0-9]{10,}"
    r"|https?://|<!doctype|<html|\{|\}|[\r\n]|(?:/[\w.\-]+){2,})",
    re.IGNORECASE,
)


def _sanitize_provider_error(exc: Exception, provider: str | None = None) -> str:
    """Formats a provider error safely without leaking stack traces, headers, paths, or keys."""
    is_google_or_compat = isinstance(
        exc, (ProviderAPIStatusError, httpx.HTTPError)
    ) or (provider is not None and provider != PROVIDER_GROQ and not isinstance(exc, groq.APIError))
    prefix = (
        "Error connecting to AI provider:"
        if is_google_or_compat
        else "Error connecting to Groq API:"
    )
    if isinstance(
        exc,
        (
            groq.APITimeoutError,
            httpx.TimeoutException,
            TimeoutError,
            asyncio.TimeoutError,
        ),
    ):
        detail = "Request to the AI provider timed out. Please try again."
    elif isinstance(exc, (groq.APIConnectionError, httpx.ConnectError, httpx.NetworkError)):
        detail = "Unable to reach the AI provider. Please try again."
    elif isinstance(exc, groq.AuthenticationError) or (
        isinstance(exc, ProviderAPIStatusError) and exc.status_code in (401, 403)
    ):
        detail = "AI provider authentication failed. Please verify configuration."
    elif isinstance(exc, groq.InternalServerError) or (
        isinstance(exc, ProviderAPIStatusError) and exc.status_code in (500, 502, 503, 504)
    ):
        detail = "The AI provider is temporarily unavailable. Please try again."
    elif isinstance(exc, (groq.APIStatusError, ProviderAPIStatusError)):
        status_code = getattr(exc, "status_code", None)
        detail = (
            f"AI provider returned an error (status {status_code})."
            if isinstance(status_code, int)
            else "AI provider returned an error response."
        )
    else:
        raw = str(exc or "").strip()
        if not raw or len(raw) > 140 or _SENSITIVE_ERROR_PATTERN.search(raw):
            detail = "Unexpected provider error. Please try again."
        else:
            detail = raw
    return f"{prefix} {detail}"


_GMAIL_REAUTH_USER_MESSAGE = (
    "Gmail access expired or was revoked. Please run scripts/refresh_gmail_token.py "
    "to re-authenticate and update GMAIL_TOKEN_JSON."
)
_GMAIL_NOT_CONFIGURED_USER_MESSAGE = (
    "Gmail is not connected on this server because Gmail credentials or tokens are missing. "
    "Run scripts/refresh_gmail_token.py locally and set GMAIL_TOKEN_JSON "
    "(or provide .gmail_token.json) to enable email access."
)
_EMAIL_TOOL_REQUIRED_INSTRUCTION = (
    "The user asked to check, search, or read their mails/emails. "
    "Do NOT respond with a greeting or introduction. Immediately invoke `search_emails` "
    "(e.g. with query='placement OR job OR interview OR recruiter' when applicable) "
    "or `read_emails` now."
)
_EMAIL_INTENT_PATTERN = re.compile(
    r"\b(gmail|e?mails?|mailbox(?:es)?|inbox|unread|placement(?:s)?|jobs?|interview(?:s)?|offer(?:s)?|recruiter(?:s)?|application(?:s)?)\b",
    re.IGNORECASE,
)
_FAST_PATH_GREETING_PATTERN = re.compile(
    r"^\s*(?:hi|hello|hey)(?:\s+pixie)?\s*[!.]*\s*$",
    re.IGNORECASE,
)
_FAST_PATH_GREETING_RESPONSE = "At your service, Sir. What do you need?"
_GENERIC_GREETING_PATTERN = re.compile(
    r"^\s*(?:hello|hi(?:\s+there)?|hey|greetings|good\s+(?:day|morning|afternoon|evening)|i['’]?m\s+p\.?i\.?x\.?i\.?e\.?|personal intelligence executing ideas|ready whenever you are)\b"
    r"|\b(hi\s+there|i['’]?m\s+p\.?i\.?x\.?i\.?e\.?|personal intelligence executing ideas|ready whenever you are|how can i (?:help|assist)|how may i (?:help|assist)|at your service)\b",
    re.IGNORECASE,
)
_SHORT_ASSIST_OFFER_PATTERN = re.compile(
    r"\b(?:how\s+(?:can|may)\s+i\s+(?:assist|help)(?:\s+you)?)\b",
    re.IGNORECASE,
)
_GMAIL_READ_TOOL_NAMES = frozenset(
    {
        "read_emails",
        "search_emails",
        "get_email",
        "get_email_thread",
        "summarize_email",
        "summarize_email_thread",
        "extract_email_tasks",
    }
)


def _extract_gmail_auth_status_message(payload: dict[str, Any] | str | None) -> str | None:
    """Returns an actionable user message when a tool payload reports missing or expired Gmail auth."""
    parsed: dict[str, Any] | None = None
    if isinstance(payload, dict):
        parsed = payload
    elif isinstance(payload, str):
        stripped = payload.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                loaded = json.loads(stripped)
                if isinstance(loaded, dict):
                    parsed = loaded
            except (ValueError, TypeError):
                parsed = None
    if not parsed:
        return None

    error_code = str(parsed.get("error") or "").strip().lower()
    message = str(parsed.get("message") or "").strip()
    combined = f"{error_code} {message}".lower()
    if error_code == "gmail_not_configured" or "gmail is not connected" in combined:
        return _GMAIL_NOT_CONFIGURED_USER_MESSAGE
    if (
        error_code == "gmail_reauth_required"
        or "invalid_grant" in combined
        or "token has been expired or revoked" in combined
    ):
        return _GMAIL_REAUTH_USER_MESSAGE
    return None


def _has_gmail_credentials_configured() -> bool:
    """Checks whether Gmail OAuth credentials exist locally or via GMAIL_TOKEN_JSON."""
    try:
        from backend.integrations.gmail.auth import GmailAuthenticator

        return GmailAuthenticator().has_configured_credentials()
    except Exception:
        return False


def _get_latest_user_message(conversation_history: list[dict[str, Any]]) -> str:
    for msg in reversed(conversation_history):
        if msg.get("role") == "user" and msg.get("content"):
            return str(msg["content"])
    return ""


def _is_generic_greeting_reply(text: str | None) -> bool:
    cleaned = (text or "").strip()
    if not cleaned:
        return True
    lowered = cleaned.lower()
    if any(
        marker in lowered
        for marker in (
            "gmail is not connected",
            "refresh_gmail_token",
            "inbox",
            "subject:",
            "from:",
            "no matching emails",
        )
    ):
        return False
    if len(cleaned) < 160 and _SHORT_ASSIST_OFFER_PATTERN.search(cleaned):
        return True
    return bool(_GENERIC_GREETING_PATTERN.search(cleaned))


def sanitize_assistant_response(raw_text: str | None) -> str:
    """
    Ensures final assistant display text never leaks internal reasoning blocks,
    raw tool JSON payloads, or intermediate tool_result/tool_output dicts.
    """
    source_text = (
        strip_reasoning_blocks(raw_text)
        if contains_reasoning_blocks(raw_text)
        else (raw_text or "")
    )
    text = source_text.strip()
    if not text:
        return ""

    if text.startswith("[PENDING_") and text.endswith("]"):
        return ""

    if text.startswith("{") and text.endswith("}"):
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            parsed = None

        if isinstance(parsed, dict) and (
            "status" in parsed
            or "tool_result" in parsed
            or "tool_output" in parsed
            or "error" in parsed
        ):
            gmail_msg = _extract_gmail_auth_status_message(parsed)
            if gmail_msg:
                return gmail_msg
            message = str(parsed.get("message") or "").strip()
            if message and not (message.startswith("{") and message.endswith("}")):
                return message
            if parsed.get("status") == "error" or "error" in parsed:
                return "I ran into an issue completing that action. Please try again."
            return "Action completed."

    return source_text


@dataclass
class PendingConfirmation:
    confirmation_id: str
    tool_call_id: str
    tool_name: str
    arguments_json: str
    created_at: float
    expires_at: float
    session_id: str | None = None


@dataclass
class PendingStorageChallenge:
    challenge_id: str
    tool_call_id: str
    tool_name: str
    arguments_json: str
    target_summary: str
    device: str
    path: str
    created_at: float
    expires_at: float
    session_id: str | None = None


def _format_unlocked_tool_fallback(
    tool_name: str,
    tool_result_str: str,
    attachments: list[dict[str, Any]],
) -> str:
    """Formats a deterministic user-facing summary after storage unlock when skipping or falling back from LLM."""
    if attachments:
        names = ", ".join(str(att.get("filename") or "file") for att in attachments)
        return f"Ready for download: {names}."
    try:
        parsed = json.loads(tool_result_str) if tool_result_str else None
    except (TypeError, ValueError):
        parsed = None
    if isinstance(parsed, dict):
        if parsed.get("error"):
            return str(parsed.get("message") or parsed.get("error"))
        msg = str(parsed.get("message") or "").strip()
        if msg and not (msg.startswith("{") and msg.endswith("}")):
            return msg
        data = parsed.get("data") if isinstance(parsed.get("data"), dict) else parsed
        if isinstance(data, dict):
            if "content" in data:
                path_label = str(data.get("path") or "file")
                return f"Content of {path_label}:\n{str(data['content'])[:1200]}"
            entries = data.get("entries")
            if isinstance(entries, list):
                names = [
                    str(e.get("name") or e)
                    for e in entries[:15]
                    if isinstance(e, (dict, str))
                ]
                return (
                    f"Found {len(entries)} items: {', '.join(names)}"
                    if names
                    else "Directory is empty."
                )
    return f"Completed {tool_name}."


def _summarize_storage_target(
    tool_name: str, arguments_json: str
) -> tuple[str, str, str]:
    device = "mac"
    path_summary = tool_name
    try:
        args = json.loads(arguments_json) if arguments_json else {}
    except json.JSONDecodeError:
        args = {}

    if isinstance(args, dict):
        if "target_device" in args or "device_id" in args:
            raw_device = (
                args.get("target_device")
                if "target_device" in args
                else args.get("device_id")
            )
            device = normalize_storage_device_id(raw_device)
        if "source" in args and "destination" in args:
            path_summary = f"{args.get('source', '')} -> {args.get('destination', '')}"
        elif "path" in args:
            path_summary = str(args.get("path", "")).strip() or "."

    summary = f"{device} · {tool_name} ({path_summary})"
    return summary, device, path_summary


class AgentCore:
    def __init__(
        self,
        db_path: str | None = None,
        session_store: SessionStore | None = None,
        session_id: str | None = None,
        memory_service: MemoryService | None = None,
        memory_retriever: MemoryRetriever | None = None,
        enable_memory: bool = True,
        memory_db_path: str | None = None,
        memory_audit_db_path: str | None = None,
        governor: TokenGovernor | None = None,
        usage_store: UsageStore | None = None,
        llm_provider: LLMProvider | None = None,
    ):
        primary_provider = get_configured_primary_provider()
        self.model = get_configured_primary_model()
        self.client: Any = None
        if primary_provider == PROVIDER_GROQ:
            try:
                sdk_base = get_groq_sdk_base_url()
                self.client = (
                    AsyncGroq(timeout=get_groq_timeout(), base_url=sdk_base)
                    if sdk_base
                    else AsyncGroq(timeout=get_groq_timeout())
                )
            except groq.GroqError:
                self.client = None

        self.governor = governor if governor is not None else TokenGovernor()
        self.usage_store = (
            usage_store if usage_store is not None else UsageStore(db_path=db_path)
        )
        self.llm_provider = (
            llm_provider
            if llm_provider is not None
            else LLMProvider(
                governor=self.governor,
                usage_store=self.usage_store,
                async_client=self.client,
            )
        )
        self.tool_registry = ToolRegistry()

        from backend.agent.capability_router import CapabilityRouter

        self.capability_router = CapabilityRouter()

        # Phase 9.5: Multi-Step Orchestration
        self.orchestrator = ActionOrchestrator(self.tool_registry)
        # SessionStore integration (Phase 5.1.2)
        self.session_store = session_store
        self.session_id = session_id

        if self.session_store:
            if self.session_id:
                # Ensure session exists in SessionStore
                if not self.session_store.get_session(self.session_id):
                    self.session_store.create_session(session_id=self.session_id)
            else:
                # Create a default session
                session = self.session_store.create_session()
                self.session_id = session["id"]

        # Persistent Memory Integration (Phase 6.5 & Phase 8.3)
        self.memory_retriever: MemoryRetriever | None = None
        if enable_memory:
            if memory_retriever:
                self.memory_retriever = memory_retriever
            elif memory_service:
                self.memory_retriever = MemoryRetriever(memory_service=memory_service)
            else:
                try:
                    resolved_audit_path = memory_audit_db_path
                    if resolved_audit_path is None:
                        if memory_db_path == ":memory:" or db_path == ":memory:":
                            resolved_audit_path = ":memory:"
                        else:
                            resolved_audit_path = str(
                                Path(__file__).resolve().parent.parent
                                / "storage"
                                / "memory_audit.db"
                            )
                    obs_service = MemoryObservabilityService(
                        audit_store=MemoryAuditStore(db_path=resolved_audit_path)
                    )
                    mem_svc = MemoryService(
                        db_path=memory_db_path, observability=obs_service
                    )
                    self.memory_retriever = MemoryRetriever(
                        memory_service=mem_svc, observability=obs_service
                    )
                except Exception:
                    self.memory_retriever = None

        self.memory_context_builder = MemoryContextBuilder(
            retriever=self.memory_retriever
        )

        # Phase 8.3/8.4 User Commands, UX & Management API Integration
        self.memory_management_api: MemoryManagementAPI | None = None
        self.memory_command_parser: MemoryCommandParser | None = None
        self.memory_command_executor: MemoryCommandExecutor | None = None
        self.memory_ux_formatter = MemoryUXFormatter()
        if self.memory_retriever and self.memory_retriever.memory_service:
            self.memory_management_api = MemoryManagementAPI(
                memory_service=self.memory_retriever.memory_service
            )
            self.memory_command_parser = MemoryCommandParser()
            self.memory_command_executor = MemoryCommandExecutor(
                management_api=self.memory_management_api
            )

        # State for confirmation and on-demand storage passcode challenges
        self.require_confirmation = True
        self.pending_confirmations: dict[str, PendingConfirmation] = {}
        self.pending_storage_challenges: dict[str, PendingStorageChallenge] = {}
        self._pending_turn_attachments: list[dict[str, Any]] = []
        self._pending_turn_device_offline: dict[str, Any] | None = None
        self._pending_turn_calendar_preview: dict[str, Any] | None = None
        self.confirmation_lock = threading.Lock()

        # Register core tools
        self.tool_registry.register(SystemDiagnosticsTool())

        # Register Phase 9.2 filesystem tools & cross-device grab tool
        from backend.tools.filesystem_read import (
            GetFileMetadataTool,
            GrabFileTool,
            ListDirectoryTool,
            ReadFileTool,
            SearchFilesTool,
        )

        self.tool_registry.register(ListDirectoryTool())
        self.tool_registry.register(GetFileMetadataTool())
        self.tool_registry.register(ReadFileTool())
        self.tool_registry.register(SearchFilesTool())
        self.tool_registry.register(GrabFileTool())

        # Register Phase 9.3 filesystem write tools
        from backend.tools.filesystem_write import (
            CreateDirectoryTool,
            DeleteFileTool,
            MoveFileTool,
            WriteFileTool,
        )

        self.tool_registry.register(WriteFileTool())
        self.tool_registry.register(CreateDirectoryTool())
        self.tool_registry.register(MoveFileTool())
        self.tool_registry.register(DeleteFileTool())

        # Register Phase 9.4 Email Intelligence tools
        from backend.tools.email_intelligence import (
            ExtractEmailTasksTool,
            SummarizeEmailThreadTool,
            SummarizeEmailTool,
        )

        self.tool_registry.register(SummarizeEmailTool())
        self.tool_registry.register(SummarizeEmailThreadTool())
        self.tool_registry.register(ExtractEmailTasksTool())

        # Register Phase 10.4 & 10.8 Calendar & Task Intelligence tools
        from backend.tools.calendar_intelligence import (
            CombinedScheduleSummaryTool,
            DetectScheduleConflictsTool,
            FindFreeTimeTool,
            RecommendTaskPrioritiesTool,
            SummarizeRemindersTool,
            SummarizeScheduleTool,
        )

        self.tool_registry.register(SummarizeScheduleTool())
        self.tool_registry.register(SummarizeRemindersTool())
        self.tool_registry.register(CombinedScheduleSummaryTool())
        self.tool_registry.register(DetectScheduleConflictsTool())
        self.tool_registry.register(FindFreeTimeTool())
        self.tool_registry.register(RecommendTaskPrioritiesTool())

        # Calendar Planning Tool
        from backend.tools.calendar_planning import ProposeCalendarActionPlanTool
        from backend.tools.daily_briefing import DailyBriefingTool

        self.tool_registry.register(ProposeCalendarActionPlanTool())
        self.tool_registry.register(DailyBriefingTool())

        # Register Phase 9.4 Calendar tools
        from backend.tools.calendar_mac import (
            CreateEventTool,
            DeleteEventTool,
            GetEventTool,
            ListEventsTool,
            UpdateEventTool,
        )

        self.tool_registry.register(ListEventsTool())
        self.tool_registry.register(GetEventTool())
        self.tool_registry.register(CreateEventTool())
        self.tool_registry.register(UpdateEventTool())
        self.tool_registry.register(DeleteEventTool())

        # Register Phase 9.4, 10.8 & 10.9 Reminders tools
        from backend.tools.reminders_mac import (
            CompleteReminderTool,
            CreateReminderTool,
            DeleteReminderTool,
            ListRemindersTool,
            SetReminderRecurrenceTool,
            SetTaskPriorityTool,
            UpdateReminderTool,
        )

        self.tool_registry.register(ListRemindersTool())
        self.tool_registry.register(CreateReminderTool())
        self.tool_registry.register(CompleteReminderTool())
        self.tool_registry.register(UpdateReminderTool())
        self.tool_registry.register(DeleteReminderTool())
        self.tool_registry.register(SetTaskPriorityTool())
        self.tool_registry.register(SetReminderRecurrenceTool())

        # Register Phase 9.5 Orchestration tool
        from backend.tools.orchestration_tool import ExecutePlanTool

        self.tool_registry.register(ExecutePlanTool(self.orchestrator))

        # Gmail Tools
        from backend.tools.gmail_read import (
            GetEmailThreadTool,
            GetEmailTool,
            ReadEmailsTool,
            SearchEmailsTool,
        )

        self.tool_registry.register(ReadEmailsTool())
        self.tool_registry.register(GetEmailTool())
        self.tool_registry.register(GetEmailThreadTool())
        self.tool_registry.register(SearchEmailsTool())

        # Gmail Write Tools (Phase 9.5)
        from backend.tools.gmail_write import (
            CreateEmailDraftTool,
            CreateForwardDraftTool,
            CreateReplyDraftTool,
        )

        self.tool_registry.register(CreateEmailDraftTool())
        self.tool_registry.register(CreateReplyDraftTool())
        self.tool_registry.register(CreateForwardDraftTool())

        # Gmail Send Tools (Phase 9.6)
        from backend.tools.gmail_send import (
            SendEmailTool,
            SendForwardTool,
            SendReplyTool,
        )

        self.tool_registry.register(SendEmailTool())
        self.tool_registry.register(SendReplyTool())
        self.tool_registry.register(SendForwardTool())

        # Cross-Device Bridge & Active macOS Control Tools
        from backend.tools.device_bridge import (
            PushLinkTool,
            SendMediaChunkedTool,
            SyncClipboardTool,
        )
        from backend.tools.mac_control import (
            CaptureMacScreenTool,
            MacMediaAndVolumeTool,
            OpenMacAppTool,
            RunMacShortcutTool,
        )

        self.tool_registry.register(PushLinkTool())
        self.tool_registry.register(SyncClipboardTool())
        self.tool_registry.register(SendMediaChunkedTool())
        self.tool_registry.register(OpenMacAppTool())
        self.tool_registry.register(MacMediaAndVolumeTool())
        self.tool_registry.register(RunMacShortcutTool())
        self.tool_registry.register(CaptureMacScreenTool())

        # Rolling context compression state
        self._rolling_summary: str = ""
        self._extracted_facts: list[str] = []

        # Load context from SessionStore or initialize default
        self._load_history_from_session_store()

    @property
    def last_memory_retrieval_stats(self) -> dict[str, Any]:
        """Exposes observability statistics for the most recent memory retrieval."""
        if hasattr(self, "memory_context_builder") and self.memory_context_builder:
            return self.memory_context_builder.last_retrieval_stats
        return {
            "retrieved": False,
            "count": 0,
            "relevance_scores": [],
            "categories": [],
            "memory_ids": [],
            "retrieval_failed": False,
        }

    def _load_history_from_session_store(self):
        """Loads persisted messages from session_store for session_id."""
        self.conversation_history = [{"role": "system", "content": SYSTEM_PROMPT}]
        self._rolling_summary = ""
        self._extracted_facts = []
        if not self.session_store or not self.session_id:
            return

        try:
            if hasattr(self.session_store, "get_session_memory"):
                raw_mem = self.session_store.get_session_memory(self.session_id)
                if (
                    isinstance(raw_mem, tuple)
                    and len(raw_mem) == 2
                    and isinstance(raw_mem[0], str)
                    and isinstance(raw_mem[1], list)
                ):
                    self._rolling_summary = raw_mem[0]
                    self._extracted_facts = [
                        str(f) for f in raw_mem[1] if isinstance(f, str) and f.strip()
                    ][:MAX_EXTRACTED_FACTS]

            stored_msgs = self.session_store.get_messages(self.session_id)
            for msg in stored_msgs:
                try:
                    role = msg.get("role")
                    content = msg.get("content", "")
                    tool_calls_json = msg.get("tool_calls_json")

                    if role == "user":
                        self.conversation_history.append(
                            {"role": "user", "content": content}
                        )
                    elif role == "assistant":
                        asst_msg = {"role": "assistant"}
                        if content:
                            asst_msg["content"] = content
                        if tool_calls_json:
                            try:
                                parsed = json.loads(tool_calls_json)
                                if isinstance(parsed, list):
                                    asst_msg["tool_calls"] = parsed
                            except Exception:
                                pass
                        self.conversation_history.append(asst_msg)
                    elif role == "tool":
                        tool_msg = {"role": "tool", "content": content}
                        if tool_calls_json:
                            try:
                                meta = json.loads(tool_calls_json)
                                if isinstance(meta, dict):
                                    if "tool_call_id" in meta:
                                        tool_msg["tool_call_id"] = meta["tool_call_id"]
                                    if "name" in meta:
                                        tool_msg["name"] = meta["name"]
                            except Exception:
                                pass
                        self.conversation_history.append(tool_msg)
                except Exception:
                    continue
        except Exception:
            # Fallback cleanly to system prompt if session loading encounters errors
            self.conversation_history = [{"role": "system", "content": SYSTEM_PROMPT}]
            self._rolling_summary = ""
            self._extracted_facts = []

        # Compact loaded history beyond latest 12 turns into rolling summary
        user_turns = sum(
            1 for m in self.conversation_history[1:] if m.get("role") == "user"
        )
        if user_turns > MAX_VERBATIM_TURNS:
            self._trim_context()

    def _persist_message(
        self, role: str, content: str, tool_calls_json: str | None = None
    ) -> str | None:
        """Helper to persist a message to session_store safely."""
        if not self.session_store or not self.session_id:
            return None
        try:
            saved = self.session_store.add_message(
                session_id=self.session_id,
                role=role,
                content=content,
                tool_calls_json=tool_calls_json,
            )
            if isinstance(saved, dict):
                return saved.get("id")
        except Exception:
            # Persistence failures must not corrupt in-memory history or crash flow
            pass
        return None

    def _rollback_pending_user_turn(self, pending_user_msg_id: str | None) -> None:
        """Removes an unfulfilled iteration-0 turn from RAM and SessionStore."""
        if len(self.conversation_history) > 1:
            self.conversation_history.pop()
        if pending_user_msg_id and self.session_store:
            try:
                self.session_store.delete_message(pending_user_msg_id)
            except Exception:
                pass

    @property
    def context_lock(self):
        if not hasattr(self, "_context_lock"):
            import asyncio

            self._context_lock = asyncio.Lock()
        return self._context_lock

    def _compact_evicted_messages(self, evicted: list[dict[str, Any]]) -> None:
        """Folds evicted older turns into a compact rolling summary and extracted user facts."""
        if not evicted:
            return

        new_snippets: list[str] = []
        pending_user: str | None = None
        for msg in evicted:
            role = msg.get("role")
            raw_content = " ".join(str(msg.get("content") or "").split()).strip()
            if not raw_content:
                continue
            if role == "user":
                for fact in _extract_facts_from_text(raw_content):
                    if fact.lower() not in {f.lower() for f in self._extracted_facts}:
                        self._extracted_facts.append(fact)
                if len(self._extracted_facts) > MAX_EXTRACTED_FACTS:
                    self._extracted_facts = self._extracted_facts[-MAX_EXTRACTED_FACTS:]
                if pending_user is not None:
                    new_snippets.append(f"U: {pending_user}")
                pending_user = raw_content[:90]
            elif role == "assistant":
                safe_asst = sanitize_assistant_response(raw_content)
                if not safe_asst:
                    continue
                asst_short = safe_asst[:90]
                if pending_user is not None:
                    new_snippets.append(f"U: {pending_user} -> A: {asst_short}")
                    pending_user = None
                else:
                    new_snippets.append(f"A: {asst_short}")

        if pending_user is not None:
            new_snippets.append(f"U: {pending_user}")

        if new_snippets:
            existing_lines = [
                ln.strip()
                for ln in (self._rolling_summary or "").splitlines()
                if ln.strip()
            ]
            for snip in new_snippets:
                if snip not in existing_lines:
                    existing_lines.append(snip)
            while (
                existing_lines
                and len("\n".join(existing_lines)) > MAX_ROLLING_SUMMARY_CHARS
            ):
                existing_lines.pop(0)
            self._rolling_summary = "\n".join(existing_lines)

        if self.session_store and self.session_id and hasattr(
            self.session_store, "update_session_memory"
        ):
            try:
                self.session_store.update_session_memory(
                    self.session_id, self._rolling_summary, self._extracted_facts
                )
            except Exception:
                pass

    def _trim_context(self):
        """
        Trims the conversation history to keep the latest 12 turns verbatim within
        a safe token budget, compacting earlier turns into a rolling summary and
        extracted user facts. Safely handles tool call/response pairs.
        """
        # Sweep expired pending confirmations and storage passcode challenges
        now = time.time()
        with self.confirmation_lock:
            expired_keys = [
                k for k, v in self.pending_confirmations.items() if now > v.expires_at
            ]
            for k in expired_keys:
                self.pending_confirmations.pop(k, None)
            expired_storage_keys = [
                k
                for k, v in self.pending_storage_challenges.items()
                if now > v.expires_at
            ]
            for k in expired_storage_keys:
                self.pending_storage_challenges.pop(k, None)
            active_conf_ids = set(self.pending_confirmations.keys())
            active_storage_ids = set(self.pending_storage_challenges.keys())

        def _is_protected_placeholder(msg: dict[str, Any]) -> bool:
            if msg.get("role") != "tool":
                return False
            content = str(msg.get("content", ""))
            return any(
                f"[PENDING_CONFIRMATION_{cid}]" in content for cid in active_conf_ids
            ) or any(
                f"[PENDING_STORAGE_PASSCODE_{sid}]" in content
                for sid in active_storage_ids
            )

        evicted: list[dict[str, Any]] = []

        def _pop_oldest_unit() -> bool:
            if len(self.conversation_history) <= 2:
                return False
            if _is_protected_placeholder(self.conversation_history[1]):
                return False

            popped = self.conversation_history.pop(1)
            evicted.append(popped)
            # If we pop an assistant message with tool calls, we must also pop the corresponding tool responses
            if popped.get("role") == "assistant" and "tool_calls" in popped:
                num_calls = len(popped["tool_calls"])
                for _ in range(num_calls):
                    if (
                        len(self.conversation_history) > 1
                        and self.conversation_history[1].get("role") == "tool"
                    ):
                        if not _is_protected_placeholder(self.conversation_history[1]):
                            evicted.append(self.conversation_history.pop(1))
            # If we hit a dangling non-pending tool message, pop it too
            while (
                len(self.conversation_history) > 1
                and self.conversation_history[1].get("role") == "tool"
            ):
                if _is_protected_placeholder(self.conversation_history[1]):
                    break
                evicted.append(self.conversation_history.pop(1))
            return True

        # 1. Keep at most the latest MAX_VERBATIM_TURNS (12) user turns verbatim
        while len(self.conversation_history) > 2:
            user_indices = [
                idx
                for idx in range(1, len(self.conversation_history))
                if self.conversation_history[idx].get("role") == "user"
            ]
            if len(user_indices) <= MAX_VERBATIM_TURNS:
                break
            cutoff_idx = user_indices[len(user_indices) - MAX_VERBATIM_TURNS]
            if cutoff_idx <= 1:
                break
            if not _pop_oldest_unit():
                break

        # 2. Enforce tight token budget so Groq payload stays lean (~50% reduction on long chats)
        max_context_tokens = 2400
        while (
            len(self.conversation_history) > 2
            and self.governor.estimate_tokens(self.conversation_history)
            > max_context_tokens
        ):
            if not _pop_oldest_unit():
                break

        if evicted:
            self._compact_evicted_messages(evicted)

    def _replace_or_append_tool_placeholder(
        self, placeholder: str, tool_call_id: str, tool_name: str, result_str: str
    ) -> None:
        replaced = False
        for msg in reversed(self.conversation_history):
            if msg.get("role") == "tool" and msg.get("content") == placeholder:
                msg["content"] = result_str
                replaced = True
                break
        if not replaced:
            self.conversation_history.append(
                {
                    "role": "tool",
                    "tool_call_id": tool_call_id,
                    "name": tool_name,
                    "content": result_str,
                }
            )
        tool_meta = json.dumps({"tool_call_id": tool_call_id, "name": tool_name})
        self._persist_message("tool", result_str, tool_calls_json=tool_meta)

    def _queue_pending_confirmation(
        self,
        tool_call_id: str,
        tool_name: str,
        arguments_json: str,
        existing_placeholder: str | None = None,
    ) -> tuple[PendingConfirmation, str]:
        conf_id = secrets.token_hex(16)
        pending = PendingConfirmation(
            confirmation_id=conf_id,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            arguments_json=arguments_json,
            created_at=time.time(),
            expires_at=time.time() + 300,
            session_id=self.session_id,
        )
        with self.confirmation_lock:
            self.pending_confirmations[conf_id] = pending

        placeholder_str = f"[PENDING_CONFIRMATION_{conf_id}]"
        if existing_placeholder:
            self._replace_or_append_tool_placeholder(
                existing_placeholder, tool_call_id, tool_name, placeholder_str
            )
        else:
            self.conversation_history.append(
                {
                    "role": "tool",
                    "tool_call_id": tool_call_id,
                    "name": tool_name,
                    "content": placeholder_str,
                }
            )
            tool_meta = json.dumps({"tool_call_id": tool_call_id, "name": tool_name})
            self._persist_message("tool", placeholder_str, tool_calls_json=tool_meta)
        return pending, placeholder_str

    def _format_confirmation_action(
        self, pending_conf: PendingConfirmation
    ) -> tuple[str, str, dict[str, Any]]:
        try:
            parsed_args = (
                json.loads(pending_conf.arguments_json)
                if pending_conf.arguments_json
                else {}
            )
        except json.JSONDecodeError:
            parsed_args = {
                "error": "unparseable_json",
                "raw_arguments": pending_conf.arguments_json,
            }

        action_required: dict[str, Any] = {
            "confirmation_id": pending_conf.confirmation_id,
            "tool_name": pending_conf.tool_name,
            "arguments": parsed_args,
        }
        if pending_conf.tool_name in ("create_event", "update_event", "delete_event"):
            from backend.tools.calendar_planning import build_calendar_preview

            preview = build_calendar_preview(
                parsed_args,
                status="PENDING_CONFIRMATION",
                tool_name=pending_conf.tool_name,
            )
            action_required["calendar_preview"] = preview
            with self.confirmation_lock:
                self._pending_turn_calendar_preview = preview
        msg = (
            f"I need your confirmation to execute the tool '{pending_conf.tool_name}'."
        )
        return (
            format_display_response(msg),
            generate_spoken_response(msg),
            action_required,
        )

    def _queue_storage_challenge(
        self,
        tool_call_id: str,
        exec_tool_name: str,
        exec_arguments_json: str,
        summary_tool_name: str,
        summary_arguments_json: str,
        existing_placeholder: str | None = None,
    ) -> PendingStorageChallenge:
        challenge_id = secrets.token_hex(16)
        summary, device, path = _summarize_storage_target(
            summary_tool_name, summary_arguments_json
        )
        challenge = PendingStorageChallenge(
            challenge_id=challenge_id,
            tool_call_id=tool_call_id,
            tool_name=exec_tool_name,
            arguments_json=exec_arguments_json,
            target_summary=summary,
            device=device,
            path=path,
            created_at=time.time(),
            expires_at=time.time() + 300,
            session_id=self.session_id,
        )
        with self.confirmation_lock:
            self.pending_storage_challenges[challenge_id] = challenge

        placeholder_str = f"[PENDING_STORAGE_PASSCODE_{challenge_id}]"
        if existing_placeholder:
            self._replace_or_append_tool_placeholder(
                existing_placeholder, tool_call_id, exec_tool_name, placeholder_str
            )
        else:
            self.conversation_history.append(
                {
                    "role": "tool",
                    "tool_call_id": tool_call_id,
                    "name": exec_tool_name,
                    "content": placeholder_str,
                }
            )
            tool_meta = json.dumps(
                {"tool_call_id": tool_call_id, "name": exec_tool_name}
            )
            self._persist_message("tool", placeholder_str, tool_calls_json=tool_meta)
        return challenge

    @staticmethod
    def _format_storage_challenge_action(
        challenge: PendingStorageChallenge,
    ) -> tuple[str, str, dict[str, Any]]:
        msg = f"Passcode required to access {challenge.target_summary}."
        action_required = {
            "action_required": "PASSCODE_REQUIRED",
            "challenge_id": challenge.challenge_id,
            "tool_name": challenge.tool_name,
            "target_summary": challenge.target_summary,
            "device": challenge.device,
            "path": challenge.path,
        }
        return (
            format_display_response(msg),
            generate_spoken_response(msg),
            action_required,
        )

    async def handle_confirmation(
        self,
        confirmation_id: str,
        approved: bool,
        storage_unlock_token: str | None = None,
    ) -> tuple[str, str, dict[str, Any] | None]:
        """
        Handles the resolution of a pending confirmation from the user.
        """
        async with self.context_lock:
            with self.confirmation_lock:
                self._pending_turn_attachments.clear()
                self._pending_turn_device_offline = None
                self._pending_turn_calendar_preview = None
                pending = self.pending_confirmations.get(confirmation_id)
                if (
                    pending
                    and pending.session_id
                    and self.session_id
                    and pending.session_id != self.session_id
                ):
                    # Cross-session execution rejection
                    pending = None
                else:
                    if pending:
                        self.pending_confirmations.pop(confirmation_id, None)

            if not pending:
                # Replay, expired, cross-session, or forged
                msg = "Confirmation failed: Unknown, expired, or already used confirmation ID."
                self.conversation_history.append({"role": "assistant", "content": msg})
                self._persist_message("assistant", msg)
                display_msg = format_display_response(msg)
                spoken_msg = generate_spoken_response(msg)
                return display_msg, spoken_msg, None

            placeholder = f"[PENDING_CONFIRMATION_{confirmation_id}]"

            if time.time() > pending.expires_at:
                tool_result_str = json.dumps(
                    {
                        "error": "Execution aborted: The confirmation request has expired."
                    }
                )
            elif approved:
                self.tool_registry.audit.log(
                    AuditEventType.APPROVED,
                    tool_name=pending.tool_name,
                    correlation_id=pending.tool_call_id,
                )
                try:
                    # Re-check and execute tool (offloaded off event loop so sync osascript/API calls don't block)
                    tool_result_str = await asyncio.to_thread(
                        self.tool_registry.execute_tool,
                        name=pending.tool_name,
                        arguments_json=pending.arguments_json,
                        tool_call_id=pending.tool_call_id,
                        is_confirmed=True,
                        session_id=self.session_id,
                        storage_unlock_token=storage_unlock_token,
                    )
                except StoragePasscodeRequiredException as e:
                    challenge = self._queue_storage_challenge(
                        tool_call_id=pending.tool_call_id,
                        exec_tool_name=pending.tool_name,
                        exec_arguments_json=pending.arguments_json,
                        summary_tool_name=e.tool_name,
                        summary_arguments_json=e.arguments_json,
                        existing_placeholder=placeholder,
                    )
                    return self._format_storage_challenge_action(challenge)
            else:
                self.tool_registry.audit.log(
                    AuditEventType.REJECTED,
                    tool_name=pending.tool_name,
                    correlation_id=pending.tool_call_id,
                )
                tool_result_str = json.dumps(
                    {"error": "Execution aborted: User rejected the confirmation."}
                )

            self._collect_attachment_from_tool_result(tool_result_str)
            self._collect_device_offline_from_tool_result(tool_result_str)
            self._collect_calendar_preview_from_tool_result(tool_result_str)
            self._replace_or_append_tool_placeholder(
                placeholder, pending.tool_call_id, pending.tool_name, tool_result_str
            )
            return await self._resume_loop(
                storage_unlock_token=storage_unlock_token,
                from_tool_resume=True,
            )

    async def handle_storage_unlock(
        self, challenge_id: str, storage_unlock_token: str
    ) -> tuple[str, str, dict[str, Any] | None]:
        """
        Resumes a pending storage tool execution after valid storage passcode verification.
        """
        async with self.context_lock:
            with self.confirmation_lock:
                self._pending_turn_attachments.clear()
                self._pending_turn_device_offline = None
                self._pending_turn_calendar_preview = None
                pending = self.pending_storage_challenges.get(challenge_id)
                if (
                    pending
                    and pending.session_id
                    and self.session_id
                    and pending.session_id != self.session_id
                ):
                    pending = None
                elif pending:
                    self.pending_storage_challenges.pop(challenge_id, None)

            if not pending:
                msg = "Storage unlock failed: Unknown, expired, or already used challenge ID."
                self.conversation_history.append({"role": "assistant", "content": msg})
                self._persist_message("assistant", msg)
                return format_display_response(msg), generate_spoken_response(msg), None

            placeholder = f"[PENDING_STORAGE_PASSCODE_{challenge_id}]"

            if time.time() > pending.expires_at:
                tool_result_str = json.dumps(
                    {
                        "error": "Execution aborted: The storage unlock challenge has expired."
                    }
                )
            else:
                self.tool_registry.audit.log(
                    AuditEventType.APPROVED,
                    tool_name=pending.tool_name,
                    confirmation_status="storage_unlocked",
                    correlation_id=pending.tool_call_id,
                )
                try:
                    tool_result_str = await asyncio.to_thread(
                        self.tool_registry.execute_tool,
                        name=pending.tool_name,
                        arguments_json=pending.arguments_json,
                        tool_call_id=pending.tool_call_id,
                        is_confirmed=False,
                        session_id=self.session_id,
                        storage_unlock_token=storage_unlock_token,
                    )
                except ConfirmationRequiredException as e:
                    pending_conf, _ = self._queue_pending_confirmation(
                        tool_call_id=pending.tool_call_id,
                        tool_name=e.tool_name,
                        arguments_json=e.arguments_json,
                        existing_placeholder=placeholder,
                    )
                    return self._format_confirmation_action(pending_conf)
                except StoragePasscodeRequiredException as e:
                    requeued = self._queue_storage_challenge(
                        tool_call_id=pending.tool_call_id,
                        exec_tool_name=pending.tool_name,
                        exec_arguments_json=pending.arguments_json,
                        summary_tool_name=e.tool_name,
                        summary_arguments_json=e.arguments_json,
                        existing_placeholder=placeholder,
                    )
                    return self._format_storage_challenge_action(requeued)

            self._collect_attachment_from_tool_result(tool_result_str)
            self._collect_device_offline_from_tool_result(tool_result_str)
            self._collect_calendar_preview_from_tool_result(tool_result_str)
            self._replace_or_append_tool_placeholder(
                placeholder, pending.tool_call_id, pending.tool_name, tool_result_str
            )
            if pending.tool_name == "grab_file" and self._pending_turn_attachments:
                msg = _format_unlocked_tool_fallback(
                    pending.tool_name, tool_result_str, self._pending_turn_attachments
                )
                self.conversation_history.append({"role": "assistant", "content": msg})
                self._persist_message("assistant", msg)
                return (
                    format_display_response(msg),
                    generate_spoken_response(msg),
                    None,
                )
            try:
                return await self._resume_loop(
                    storage_unlock_token=storage_unlock_token,
                    from_tool_resume=True,
                )
            except RateLimitException:
                msg = _format_unlocked_tool_fallback(
                    pending.tool_name, tool_result_str, self._pending_turn_attachments
                )
                self.conversation_history.append({"role": "assistant", "content": msg})
                self._persist_message("assistant", msg)
                return (
                    format_display_response(msg),
                    generate_spoken_response(msg),
                    None,
                )

    async def cancel_storage_challenge(
        self, challenge_id: str
    ) -> tuple[str, str, dict[str, Any] | None]:
        """
        Cancels a pending storage challenge cleanly so conversation history remains valid.
        """
        async with self.context_lock:
            with self.confirmation_lock:
                pending = self.pending_storage_challenges.get(challenge_id)
                if (
                    pending
                    and pending.session_id
                    and self.session_id
                    and pending.session_id != self.session_id
                ):
                    pending = None
                elif pending:
                    self.pending_storage_challenges.pop(challenge_id, None)

            if not pending:
                msg = "Storage access cancelled."
                return format_display_response(msg), generate_spoken_response(msg), None

            self.tool_registry.audit.log(
                AuditEventType.REJECTED,
                tool_name=pending.tool_name,
                confirmation_status="storage_passcode_cancelled",
                correlation_id=pending.tool_call_id,
            )
            placeholder = f"[PENDING_STORAGE_PASSCODE_{challenge_id}]"
            tool_result_str = json.dumps(
                {"status": "cancelled", "error": "Storage access cancelled by user."}
            )
            self._replace_or_append_tool_placeholder(
                placeholder, pending.tool_call_id, pending.tool_name, tool_result_str
            )
            msg = "Storage access cancelled."
            self.conversation_history.append({"role": "assistant", "content": msg})
            self._persist_message("assistant", msg)
            return format_display_response(msg), generate_spoken_response(msg), None

    async def process_intent(
        self, user_input: str, storage_unlock_token: str | None = None
    ) -> tuple[str, str, dict[str, Any] | None]:
        """
        Process the user's intent via memory commands or Groq LLM.
        """
        async with self.context_lock:
            with self.confirmation_lock:
                self._pending_turn_attachments.clear()
                self._pending_turn_device_offline = None
                self._pending_turn_calendar_preview = None
            # Phase 8.3/8.4: Memory Command Detection & UX Formatting (Application Control Path)
            if self.memory_command_parser and self.memory_command_executor:
                cmd = self.memory_command_parser.parse(user_input)
                if cmd and cmd.intent != MemoryCommandIntent.UNKNOWN:
                    res = self.memory_command_executor.execute(cmd)
                    ux_res = self.memory_ux_formatter.format_command_result(res)
                    asst_text = ux_res.response_text

                    # Store user turn in history & SessionStore
                    self.conversation_history.append(
                        {"role": "user", "content": user_input}
                    )
                    self._persist_message("user", user_input)

                    self.conversation_history.append(
                        {"role": "assistant", "content": asst_text}
                    )
                    self._persist_message("assistant", asst_text)

                    display_msg = format_display_response(asst_text)
                    spoken_msg = generate_spoken_response(asst_text)
                    return display_msg, spoken_msg, None

            # Fast-path pure short greetings without burning an LLM round-trip
            if _FAST_PATH_GREETING_PATTERN.match(user_input):
                asst_text = _FAST_PATH_GREETING_RESPONSE
                self.conversation_history.append({"role": "user", "content": user_input})
                self._persist_message("user", user_input)
                self.conversation_history.append({"role": "assistant", "content": asst_text})
                self._persist_message("assistant", asst_text)
                return asst_text, asst_text, None

            self.conversation_history.append({"role": "user", "content": user_input})
            pending_user_msg_id = self._persist_message("user", user_input)
            return await self._resume_loop(
                pending_user_msg_id=pending_user_msg_id,
                storage_unlock_token=storage_unlock_token,
            )

    def _get_llm_messages(self) -> list[dict[str, Any]]:
        """
        Constructs the message payload for LLM inference.
        Injects compact rolling summary, extracted user facts, and retrieved untrusted
        memory context, while compacting stale tool payloads from older turns without
        mutating self.conversation_history or SessionStore.
        """
        last_user_idx = -1
        for idx in range(len(self.conversation_history) - 1, -1, -1):
            if self.conversation_history[idx].get("role") == "user":
                last_user_idx = idx
                break

        llm_msgs: list[dict[str, Any]] = []
        for idx, msg in enumerate(self.conversation_history):
            if (
                msg.get("role") == "tool"
                and idx < last_user_idx
                and isinstance(msg.get("content"), str)
                and len(msg["content"]) > 240
                and not msg["content"].startswith("[PENDING_")
            ):
                compacted = dict(msg)
                compacted["content"] = f"{msg['content'][:200]}... [compacted]"
                llm_msgs.append(compacted)
            else:
                llm_msgs.append(msg)

        rolling_parts: list[str] = []
        if self._extracted_facts:
            rolling_parts.append(
                "User Facts & Preferences: " + "; ".join(self._extracted_facts)
            )
        if self._rolling_summary:
            rolling_parts.append(
                "Earlier Turns Summary:\n" + self._rolling_summary
            )
        if rolling_parts and llm_msgs:
            rolling_msg = {
                "role": "system",
                "content": "[Rolling Conversation Memory]\n" + "\n".join(rolling_parts),
            }
            insert_pos = 1 if llm_msgs[0].get("role") == "system" else 0
            llm_msgs.insert(insert_pos, rolling_msg)

        if (
            not hasattr(self, "memory_context_builder")
            or not self.memory_context_builder
        ):
            return llm_msgs

        user_query = ""
        for msg in reversed(self.conversation_history):
            if msg.get("role") == "user" and msg.get("content"):
                user_query = msg["content"]
                break

        if not user_query:
            return llm_msgs

        memory_context = self.memory_context_builder.build_memory_context(
            query=user_query
        )
        if not memory_context:
            return llm_msgs

        if len(llm_msgs) >= 2 and llm_msgs[-1].get("role") == "user":
            memory_msg = {"role": "system", "content": memory_context}
            llm_msgs.insert(len(llm_msgs) - 1, memory_msg)
        else:
            llm_msgs.append({"role": "system", "content": memory_context})

        return llm_msgs

    async def _resume_loop(
        self,
        pending_user_msg_id: str | None = None,
        storage_unlock_token: str | None = None,
        from_tool_resume: bool = False,
    ) -> tuple[str, str, dict[str, Any] | None]:
        """
        Internal loop to run inference.
        """
        max_iterations = 3
        seen_tool_calls: dict[tuple[str, str], str] = {}
        tool_use_retried = False
        rate_limit_retried = False
        email_tool_attempted = False
        email_greeting_retried = False
        last_user_msg = _get_latest_user_message(self.conversation_history)

        for iteration in range(max_iterations):
            try:
                self._trim_context()
                llm_messages = self._get_llm_messages()

                active_caps = self.capability_router.route(self.conversation_history)
                all_tools = self.tool_registry.get_all_tool_schemas()
                if not active_caps:
                    tools = []
                else:
                    tools = [
                        t
                        for t in all_tools
                        if self.capability_router.is_tool_allowed(
                            t["function"]["name"], active_caps
                        )
                    ]

                is_allowed, error_msg, reservation = self.governor.preflight(
                    llm_messages, tools=tools
                )
                if not is_allowed and tools and (iteration > 0 or from_tool_resume):
                    is_allowed, error_msg, reservation = self.governor.preflight(
                        llm_messages, tools=None
                    )
                    if is_allowed:
                        tools = []
            except Exception:
                if iteration == 0:
                    self._rollback_pending_user_turn(pending_user_msg_id)
                msg = "Sir, my token governor is currently experiencing issues. Please try again in a moment."
                self.conversation_history.append({"role": "assistant", "content": msg})
                self._persist_message("assistant", msg)
                display_msg = format_display_response(msg)
                spoken_msg = generate_spoken_response(msg)
                return display_msg, spoken_msg, None

            if not is_allowed:
                if iteration == 0:
                    self._rollback_pending_user_turn(pending_user_msg_id)
                self.usage_store.record_rate_limit(self.model)
                raise RateLimitException(error_msg)

            is_initial_email_turn = (
                iteration == 0
                and not email_tool_attempted
                and "gmail_read" in active_caps
                and bool(_EMAIL_INTENT_PATTERN.search(last_user_msg))
            )
            if is_initial_email_turn and not _has_gmail_credentials_configured():
                self.governor.record_usage(reservation, failed=True)
                self.conversation_history.append(
                    {"role": "assistant", "content": _GMAIL_NOT_CONFIGURED_USER_MESSAGE}
                )
                self._persist_message("assistant", _GMAIL_NOT_CONFIGURED_USER_MESSAGE)
                return (
                    format_display_response(_GMAIL_NOT_CONFIGURED_USER_MESSAGE),
                    generate_spoken_response(_GMAIL_NOT_CONFIGURED_USER_MESSAGE),
                    None,
                )

            forced_tool_choice = None
            if is_initial_email_turn and any(
                t.get("function", {}).get("name") == "search_emails" for t in tools
            ):
                forced_tool_choice = {
                    "type": "function",
                    "function": {"name": "search_emails"},
                }

            try:
                try:
                    chat_completion = await self.llm_provider.achat_completion(
                        messages=llm_messages,
                        tools=tools or None,
                        tool_choice=forced_tool_choice,
                        model=self.model,
                        temperature=0.7,
                        max_tokens=self.governor.max_completion_tokens,
                        reservation=reservation,
                        governor=self.governor,
                        usage_store=self.usage_store,
                        client=self.client,
                    )
                except Exception as exc:
                    if not tool_use_retried and is_tool_use_failed_error(exc):
                        tool_use_retried = True
                        retry_model = resolve_tool_use_fallback_model(self.model)
                        logger.warning(
                            "Groq tool_use_failed on model=%s; retrying turn once with model=%s",
                            self.model,
                            retry_model,
                        )
                        retry_messages = [
                            *llm_messages,
                            {"role": "system", "content": _TOOL_USE_RETRY_INSTRUCTION},
                        ]
                        (
                            is_retry_allowed,
                            retry_err_msg,
                            retry_reservation,
                        ) = self.governor.preflight(retry_messages, tools=tools)
                        if not is_retry_allowed or retry_reservation is None:
                            self.usage_store.record_rate_limit(retry_model)
                            raise ProviderRateLimitError(retry_err_msg) from exc
                        reservation = retry_reservation
                        chat_completion = await self.llm_provider.achat_completion(
                            messages=retry_messages,
                            tools=tools or None,
                            tool_choice=forced_tool_choice,
                            model=retry_model,
                            temperature=0.0,
                            max_tokens=self.governor.max_completion_tokens,
                            reservation=retry_reservation,
                            governor=self.governor,
                            usage_store=self.usage_store,
                            client=self.client,
                        )
                    elif (
                        not rate_limit_retried
                        and is_rate_limit_or_tpm_error(exc)
                        and not getattr(exc, "fallback_attempted", False)
                        and not getattr(exc, "from_local_governor", False)
                    ):
                        retry_model = resolve_fallback_model(self.model)
                        if not retry_model or retry_model == self.model:
                            raise
                        rate_limit_retried = True
                        logger.warning(
                            "Groq 429/TPM rate-limit on model=%s; retrying turn with fallback model=%s",
                            self.model,
                            retry_model,
                        )
                        (
                            is_retry_allowed,
                            retry_err_msg,
                            retry_reservation,
                        ) = self.governor.preflight(llm_messages, tools=tools)
                        if not is_retry_allowed or retry_reservation is None:
                            self.usage_store.record_rate_limit(retry_model)
                            raise ProviderRateLimitError(
                                retry_err_msg,
                                fallback_attempted=True,
                                from_local_governor=True,
                            ) from exc
                        reservation = retry_reservation
                        chat_completion = await self.llm_provider.achat_completion(
                            messages=llm_messages,
                            tools=tools or None,
                            tool_choice=forced_tool_choice,
                            model=retry_model,
                            temperature=0.7,
                            max_tokens=self.governor.max_completion_tokens,
                            reservation=retry_reservation,
                            governor=self.governor,
                            usage_store=self.usage_store,
                            client=self.client,
                        )
                    else:
                        raise

                message = chat_completion.choices[0].message

                if (
                    not message.tool_calls
                    and "gmail_read" in active_caps
                    and not email_tool_attempted
                    and _EMAIL_INTENT_PATTERN.search(last_user_msg)
                    and _is_generic_greeting_reply(message.content)
                ):
                    if not email_greeting_retried:
                        email_greeting_retried = True
                        retry_messages = [
                            *llm_messages,
                            {
                                "role": "system",
                                "content": _EMAIL_TOOL_REQUIRED_INSTRUCTION,
                            },
                        ]
                        (
                            is_retry_allowed,
                            retry_err_msg,
                            retry_reservation,
                        ) = self.governor.preflight(retry_messages, tools=tools)
                        if not is_retry_allowed or retry_reservation is None:
                            self.usage_store.record_rate_limit(self.model)
                            raise ProviderRateLimitError(retry_err_msg)
                        reservation = retry_reservation
                        chat_completion = await self.llm_provider.achat_completion(
                            messages=retry_messages,
                            tools=tools or None,
                            tool_choice=forced_tool_choice,
                            model=self.model,
                            temperature=0.0,
                            max_tokens=self.governor.max_completion_tokens,
                            reservation=retry_reservation,
                            governor=self.governor,
                            usage_store=self.usage_store,
                            client=self.client,
                        )
                        message = chat_completion.choices[0].message

                    if not message.tool_calls and _is_generic_greeting_reply(
                        message.content
                    ):
                        fallback_msg = (
                            _GMAIL_NOT_CONFIGURED_USER_MESSAGE
                            if not _has_gmail_credentials_configured()
                            else "I couldn't check your inbox automatically on that attempt. Please try asking me to search or read your emails again."
                        )
                        self.conversation_history.append(
                            {"role": "assistant", "content": fallback_msg}
                        )
                        self._persist_message("assistant", fallback_msg)
                        return (
                            format_display_response(fallback_msg),
                            generate_spoken_response(fallback_msg),
                            None,
                        )

                raw_msg_content = message.content
                cleaned_msg_content = (
                    strip_reasoning_blocks(raw_msg_content)
                    if isinstance(raw_msg_content, str)
                    and contains_reasoning_blocks(raw_msg_content)
                    else raw_msg_content
                )
                persisted_content = (
                    sanitize_assistant_response(cleaned_msg_content or "")
                    if not message.tool_calls
                    else cleaned_msg_content
                )

                # Construct dictionary for history safely
                assistant_msg = {"role": "assistant"}
                if persisted_content is not None:
                    assistant_msg["content"] = persisted_content

                if message.tool_calls:
                    assistant_msg["tool_calls"] = [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.function.name,
                                "arguments": tc.function.arguments,
                            },
                        }
                        for tc in message.tool_calls
                    ]

                self.conversation_history.append(assistant_msg)
                tc_json = (
                    json.dumps(assistant_msg["tool_calls"])
                    if "tool_calls" in assistant_msg
                    else None
                )
                self._persist_message(
                    "assistant",
                    assistant_msg.get("content", ""),
                    tool_calls_json=tc_json,
                )

                # If there are no tool calls, the model has given its final response
                if not message.tool_calls:
                    content = persisted_content or ""
                    display_response = format_display_response(content)
                    spoken_response = generate_spoken_response(content)
                    return display_response, spoken_response, None

                # We have tool calls, process them and continue the loop
                skip_remaining = False
                pending_conf = None
                pending_storage = None
                pending_gmail_auth_msg = None

                for tc in message.tool_calls:
                    name = tc.function.name
                    arguments = tc.function.arguments
                    if name in _GMAIL_READ_TOOL_NAMES:
                        email_tool_attempted = True

                    if skip_remaining:
                        skipped_reason = (
                            "Execution skipped: waiting on storage passcode unlock."
                            if pending_storage
                            else "Execution skipped: waiting on prior confirmation."
                        )
                        skipped_str = json.dumps({"error": skipped_reason})
                        self.conversation_history.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "name": name,
                                "content": skipped_str,
                            }
                        )
                        tool_meta = json.dumps({"tool_call_id": tc.id, "name": name})
                        self._persist_message(
                            "tool", skipped_str, tool_calls_json=tool_meta
                        )
                        continue

                    dedup_key = self._canonicalize_tool_call_key(name, arguments)
                    if dedup_key in seen_tool_calls:
                        dedup_payload = json.dumps(
                            {
                                "status": "deduplicated",
                                "message": (
                                    f"Identical '{name}' call already executed in this turn. "
                                    "Do not repeat the tool call; answer the user directly."
                                ),
                            }
                        )
                        self.conversation_history.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "name": name,
                                "content": dedup_payload,
                            }
                        )
                        tool_meta = json.dumps({"tool_call_id": tc.id, "name": name})
                        self._persist_message(
                            "tool", dedup_payload, tool_calls_json=tool_meta
                        )
                        continue

                    try:
                        tool_result_str = await asyncio.to_thread(
                            self.tool_registry.execute_tool,
                            name,
                            arguments,
                            tool_call_id=tc.id,
                            session_id=self.session_id,
                            storage_unlock_token=storage_unlock_token,
                        )
                        seen_tool_calls[dedup_key] = tool_result_str
                        self._collect_attachment_from_tool_result(tool_result_str)
                        self._collect_device_offline_from_tool_result(tool_result_str)
                        self._collect_calendar_preview_from_tool_result(tool_result_str)
                        if pending_gmail_auth_msg is None:
                            pending_gmail_auth_msg = _extract_gmail_auth_status_message(
                                tool_result_str
                            )
                        self.conversation_history.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "name": name,
                                "content": tool_result_str,
                            }
                        )
                        tool_meta = json.dumps({"tool_call_id": tc.id, "name": name})
                        self._persist_message(
                            "tool", tool_result_str, tool_calls_json=tool_meta
                        )
                    except StoragePasscodeRequiredException as e:
                        pending_storage = self._queue_storage_challenge(
                            tool_call_id=tc.id,
                            exec_tool_name=name,
                            exec_arguments_json=arguments,
                            summary_tool_name=e.tool_name,
                            summary_arguments_json=e.arguments_json,
                        )
                        skip_remaining = True
                    except ConfirmationRequiredException as e:
                        pending_conf, _ = self._queue_pending_confirmation(
                            tool_call_id=e.tool_call_id,
                            tool_name=e.tool_name,
                            arguments_json=e.arguments_json,
                        )
                        skip_remaining = True

                if pending_gmail_auth_msg:
                    self.conversation_history.append(
                        {"role": "assistant", "content": pending_gmail_auth_msg}
                    )
                    self._persist_message("assistant", pending_gmail_auth_msg)
                    return (
                        format_display_response(pending_gmail_auth_msg),
                        generate_spoken_response(pending_gmail_auth_msg),
                        None,
                    )

                if skip_remaining and pending_storage:
                    return self._format_storage_challenge_action(pending_storage)

                if skip_remaining and pending_conf:
                    return self._format_confirmation_action(pending_conf)

            except groq.RateLimitError as exc:
                self.governor.record_usage(reservation, failed=True)
                if hasattr(self.governor, "mark_throttled"):
                    self.governor.mark_throttled()
                self.usage_store.record_rate_limit(self.model)
                if iteration == 0:
                    self._rollback_pending_user_turn(pending_user_msg_id)
                raise RateLimitException(
                    "Sir, my AI provider rate limit has been reached. Please give me a moment.",
                    retry_after=extract_retry_after_seconds(exc),
                ) from exc
            except ProviderRateLimitError as exc:
                if hasattr(self.governor, "mark_throttled"):
                    self.governor.mark_throttled()
                if iteration == 0:
                    self._rollback_pending_user_turn(pending_user_msg_id)
                raise RateLimitException(
                    exc.message, retry_after=exc.retry_after
                ) from exc
            except Exception as e:
                self.governor.record_usage(reservation, failed=True)
                active_provider = None
                if hasattr(self.llm_provider, "get_routing_status"):
                    active_provider = self.llm_provider.get_routing_status().get(
                        "active_provider"
                    )
                error_msg = _sanitize_provider_error(e, provider=active_provider)
                self.conversation_history.append(
                    {"role": "assistant", "content": error_msg}
                )
                self._persist_message("assistant", error_msg)
                display_msg = format_display_response(error_msg)
                spoken_msg = generate_spoken_response(error_msg)
                return display_msg, spoken_msg, None

        # If we exceed max iterations without returning
        msg = (
            "I encountered an issue processing the tool results, taking too many steps."
        )
        self.conversation_history.append({"role": "assistant", "content": msg})
        self._persist_message("assistant", msg)
        display_msg = format_display_response(msg)
        spoken_msg = generate_spoken_response(msg)
        return display_msg, spoken_msg, None

    def pop_turn_attachments(self) -> list[dict[str, Any]]:
        """Returns and clears attachments generated during the latest turn."""
        with self.confirmation_lock:
            items = list(self._pending_turn_attachments)
            self._pending_turn_attachments.clear()
            return items

    def pop_turn_device_offline(self) -> dict[str, Any] | None:
        """Returns and clears offline-device metadata captured during the latest turn."""
        with self.confirmation_lock:
            payload = self._pending_turn_device_offline
            self._pending_turn_device_offline = None
            return payload

    def pop_turn_calendar_preview(self) -> dict[str, Any] | None:
        """Returns and clears calendar preview metadata captured during the latest turn."""
        with self.confirmation_lock:
            payload = self._pending_turn_calendar_preview
            self._pending_turn_calendar_preview = None
            return payload

    def _collect_device_offline_from_tool_result(self, tool_result_str: str) -> None:
        try:
            parsed = json.loads(tool_result_str)
        except (TypeError, ValueError):
            return
        if not isinstance(parsed, dict):
            return
        if parsed.get("status") == "success":
            with self.confirmation_lock:
                self._pending_turn_device_offline = None
            return
        if parsed.get("status") != "error" or parsed.get("error") != "device_offline":
            return
        msg = str(parsed.get("message") or "")
        match = re.search(r"Device '([^']+)' is currently offline", msg)
        device_id = match.group(1) if match else str(parsed.get("device_id") or "mac")
        from backend.devices.relay import device_relay

        with self.confirmation_lock:
            self._pending_turn_device_offline = {
                "device_id": device_id,
                "connected_devices": device_relay.list_connected_devices(),
                "message": msg,
            }

    def _collect_calendar_preview_from_tool_result(self, tool_result_str: str) -> None:
        try:
            parsed = json.loads(tool_result_str)
        except (TypeError, ValueError):
            return
        if not isinstance(parsed, dict) or parsed.get("status") != "success":
            return
        data = parsed.get("data")
        if isinstance(data, dict) and isinstance(data.get("calendar_preview"), dict):
            with self.confirmation_lock:
                self._pending_turn_calendar_preview = dict(data["calendar_preview"])

    def _collect_attachment_from_tool_result(self, tool_result_str: str) -> None:
        try:
            parsed = json.loads(tool_result_str)
        except (TypeError, ValueError):
            return
        if not isinstance(parsed, dict) or parsed.get("status") != "success":
            return
        data = parsed.get("data")
        if not isinstance(data, dict):
            return
        attachment = data.get("attachment")
        if not isinstance(attachment, dict) or not attachment.get("id"):
            return
        with self.confirmation_lock:
            existing_ids = {a.get("id") for a in self._pending_turn_attachments}
            if attachment["id"] not in existing_ids:
                self._pending_turn_attachments.append(attachment)

    @staticmethod
    def _canonicalize_tool_call_key(tool_name: str, arguments: str) -> tuple[str, str]:
        try:
            parsed = json.loads(arguments) if arguments else {}
        except (TypeError, ValueError):
            return tool_name, (arguments or "").strip()
        if isinstance(parsed, dict):
            normalized = dict(parsed)
            if "device_id" in normalized and "target_device" not in normalized:
                normalized["target_device"] = normalize_storage_device_id(
                    normalized.pop("device_id")
                )
            elif "target_device" in normalized:
                normalized["target_device"] = normalize_storage_device_id(
                    normalized["target_device"]
                )
            return tool_name, json.dumps(normalized, sort_keys=True)
        return tool_name, json.dumps(parsed, sort_keys=True)

    def clear_context(self):
        """Reset the conversation context and clear pending confirmations for active session."""
        with self.confirmation_lock:
            if self.session_id:
                keys_to_remove = [
                    k
                    for k, v in self.pending_confirmations.items()
                    if v.session_id == self.session_id
                ]
                for k in keys_to_remove:
                    self.pending_confirmations.pop(k, None)
                storage_keys_to_remove = [
                    k
                    for k, v in self.pending_storage_challenges.items()
                    if v.session_id == self.session_id
                ]
                for k in storage_keys_to_remove:
                    self.pending_storage_challenges.pop(k, None)
            else:
                self.pending_confirmations.clear()
                self.pending_storage_challenges.clear()
        self.conversation_history = [{"role": "system", "content": SYSTEM_PROMPT}]
        self._rolling_summary = ""
        self._extracted_facts = []
        if self.session_store and self.session_id:
            try:
                self.session_store.delete_session(self.session_id)
                self.session_store.create_session(session_id=self.session_id)
            except Exception:
                pass

    def get_status(self) -> dict[str, Any]:
        """Returns the current status of the Token Governor."""
        return self.governor.get_status()

    def close(self) -> None:
        """Releases session-owned resources such as tool audit connections."""
        if hasattr(self.tool_registry, "close"):
            self.tool_registry.close()
