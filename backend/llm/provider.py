import asyncio
import json
import logging
import os
import re
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import groq
import httpx
from groq import AsyncGroq, Groq

from backend.agent.token_governor import Reservation, TokenGovernor
from backend.storage.usage_store import UsageStore

logger = logging.getLogger(__name__)

_governance_lock = threading.Lock()
_shared_governor: TokenGovernor | None = None
_shared_usage_store: UsageStore | None = None

PROVIDER_GOOGLE_AI_STUDIO = "google_ai_studio"
PROVIDER_GROQ = "groq"

DEFAULT_GOOGLE_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
DEFAULT_GROQ_BASE_URL = "https://api.groq.com/openai/v1"

DEFAULT_GOOGLE_PRIMARY_MODEL = "gemma-4-31b-it"
GOOGLE_FALLBACK_CHAIN: tuple[str, ...] = (
    "gemma-4-31b-it",
    "gemma-4-26b-it",
    "gemini-3.5-flash-lite",
)

DEFAULT_GROQ_PRIMARY_MODEL = "llama-3.3-70b-versatile"
DEFAULT_TOOL_USE_FALLBACK_MODEL = "llama-3.1-8b-instant"
DEFAULT_FALLBACK_MODEL = DEFAULT_TOOL_USE_FALLBACK_MODEL

_TPM_WORD_PATTERN = re.compile(r"\btpm\b", re.IGNORECASE)
_JSON_FENCE_PATTERN = re.compile(
    r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL | re.IGNORECASE
)
_THOUGHT_BLOCK_PATTERN = re.compile(
    r"<thought\b[^>]*>.*?</thought>", re.IGNORECASE | re.DOTALL
)
_THOUGHT_UNCLOSED_PATTERN = re.compile(
    r"<thought\b[^>]*>.*$", re.IGNORECASE | re.DOTALL
)
_CHANNEL_THOUGHT_BLOCK_PATTERN = re.compile(
    r"<\|channel>thought\b.*?<channel\|>", re.IGNORECASE | re.DOTALL
)
_CHANNEL_THOUGHT_UNCLOSED_PATTERN = re.compile(
    r"<\|channel>thought\b.*$", re.IGNORECASE | re.DOTALL
)
_STRAY_REASONING_MARKERS_PATTERN = re.compile(
    r"</thought>|<channel\|>", re.IGNORECASE
)
_GROQ_VENDOR_FIELDS = frozenset(
    {
        "max_completion_tokens",
        "reasoning_format",
        "compound_custom",
        "service_tier",
        "search_settings",
        "include_reasoning",
        "citation_options",
        "disable_tool_validation",
        "documents",
        "exclude_domains",
        "include_domains",
    }
)
_FALLBACK_HTTP_STATUS_CODES = frozenset({404, 429, 500, 502, 503, 504})
_TRANSIENT_HTTP_STATUS_CODES = frozenset({500, 502, 503, 504})


class ProviderRateLimitError(Exception):
    """Raised when the local TokenGovernor or upstream provider rejects a call for rate limiting."""

    def __init__(
        self,
        message: str,
        retry_after: int | None = None,
        fallback_attempted: bool = False,
        from_local_governor: bool = False,
    ):
        self.message = message
        self.retry_after = retry_after
        self.fallback_attempted = fallback_attempted
        self.from_local_governor = from_local_governor
        super().__init__(self.message)


@dataclass
class _CompatResponseShim:
    status_code: int
    headers: dict[str, str] = field(default_factory=dict)
    text: str = ""
    body: Any = None

    def json(self) -> Any:
        if self.body is not None:
            return self.body
        return json.loads(self.text)


class ProviderAPIStatusError(Exception):
    """HTTP error raised by the OpenAI-compatible provider client."""

    def __init__(
        self,
        status_code: int,
        message: str,
        *,
        body: Any = None,
        headers: dict[str, str] | None = None,
        provider: str = PROVIDER_GOOGLE_AI_STUDIO,
        model: str | None = None,
    ):
        self.status_code = status_code
        self.message = message
        self.body = body
        self.provider = provider
        self.model = model
        self.response = _CompatResponseShim(
            status_code=status_code,
            headers=dict(headers or {}),
            text=json.dumps(body) if isinstance(body, (dict, list)) else str(body or ""),
            body=body,
        )
        super().__init__(f"Error code: {status_code} - {message}")


@dataclass
class _CompatUsage:
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int = 0


@dataclass
class _CompatToolFunction:
    name: str
    arguments: str


@dataclass
class _CompatToolCall:
    id: str
    type: str
    function: _CompatToolFunction


@dataclass
class _CompatMessage:
    role: str = "assistant"
    content: str | None = None
    tool_calls: list[_CompatToolCall] | None = None


@dataclass
class _CompatChoice:
    index: int
    message: _CompatMessage
    finish_reason: str | None = None


@dataclass
class _CompatChatCompletion:
    id: str
    model: str
    choices: list[_CompatChoice]
    usage: _CompatUsage | None = None


def get_gemini_api_key() -> str:
    """Returns Google AI Studio API key from GEMINI_API_KEY or GOOGLE_AI_STUDIO_KEY."""
    return (
        os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_AI_STUDIO_KEY") or ""
    ).strip()


def get_groq_api_key() -> str:
    """Returns Groq API key if configured."""
    return (os.getenv("GROQ_API_KEY") or "").strip()


def get_google_base_url() -> str:
    """Returns Google AI Studio OpenAI-compatible base URL."""
    return (
        os.getenv("GEMINI_BASE_URL")
        or os.getenv("GOOGLE_AI_STUDIO_BASE_URL")
        or DEFAULT_GOOGLE_BASE_URL
    ).strip() or DEFAULT_GOOGLE_BASE_URL


def build_chat_completions_url(base_url: str) -> str:
    """Constructs an OpenAI-compatible /chat/completions endpoint without duplication."""
    cleaned = (base_url or DEFAULT_GOOGLE_BASE_URL).strip().rstrip("/")
    if cleaned.endswith("/chat/completions"):
        return cleaned
    return f"{cleaned}/chat/completions"


def get_groq_sdk_base_url() -> str | None:
    """
    Returns a Groq SDK base_url stripped of /openai/v1 so AsyncGroq/Groq do not
    produce duplicate /openai/v1/openai/v1 paths.
    """
    raw = (os.getenv("GROQ_BASE_URL") or "").strip().rstrip("/")
    if not raw:
        return None
    if raw.endswith("/chat/completions"):
        raw = raw[: -len("/chat/completions")].rstrip("/")
    if raw.endswith("/openai/v1"):
        raw = raw[: -len("/openai/v1")].rstrip("/")
    return raw or None


def get_configured_primary_provider() -> str:
    """Returns google_ai_studio when GEMINI_API_KEY/GOOGLE_AI_STUDIO_KEY is set, else groq."""
    return PROVIDER_GOOGLE_AI_STUDIO if get_gemini_api_key() else PROVIDER_GROQ


def get_configured_primary_model() -> str:
    """Returns the configured primary model honoring PIXIE_PRIMARY_MODEL override."""
    override = os.getenv("PIXIE_PRIMARY_MODEL", "").strip()
    if override:
        return override
    if get_gemini_api_key():
        return os.getenv("GEMINI_MODEL", "").strip() or DEFAULT_GOOGLE_PRIMARY_MODEL
    return os.getenv("GROQ_MODEL", "").strip() or DEFAULT_GROQ_PRIMARY_MODEL


def build_route_chain(
    primary_model: str | None = None,
    primary_provider: str | None = None,
) -> list[tuple[str, str]]:
    """
    Builds the ordered deduplicated [(provider, model), ...] execution chain.
    """
    gemini_key = get_gemini_api_key()
    groq_key = get_groq_api_key()
    chosen_provider = primary_provider or get_configured_primary_provider()
    cleaned_primary = (primary_model or "").strip()

    routes: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add(prov: str, mod: str) -> None:
        m = (mod or "").strip()
        if not m:
            return
        key = (prov, m)
        if key not in seen:
            seen.add(key)
            routes.append(key)

    if chosen_provider == PROVIDER_GOOGLE_AI_STUDIO and gemini_key:
        first_model = cleaned_primary or get_configured_primary_model()
        _add(PROVIDER_GOOGLE_AI_STUDIO, first_model)
        for fallback_model in GOOGLE_FALLBACK_CHAIN:
            _add(PROVIDER_GOOGLE_AI_STUDIO, fallback_model)
        if groq_key:
            groq_model = os.getenv("GROQ_MODEL", "").strip() or DEFAULT_GROQ_PRIMARY_MODEL
            _add(PROVIDER_GROQ, groq_model)
    else:
        first_model = (
            cleaned_primary
            or os.getenv("PIXIE_PRIMARY_MODEL", "").strip()
            or os.getenv("GROQ_MODEL", "").strip()
            or DEFAULT_GROQ_PRIMARY_MODEL
        )
        _add(PROVIDER_GROQ, first_model)
        groq_fb = _resolve_groq_fallback_model(first_model)
        _add(PROVIDER_GROQ, groq_fb)

    return routes


def _resolve_groq_fallback_model(active_model: str) -> str:
    configured = os.getenv("GROQ_FALLBACK_MODEL", "").strip()
    if configured:
        return configured
    cleaned_active = (active_model or "").strip()
    if cleaned_active and cleaned_active != DEFAULT_TOOL_USE_FALLBACK_MODEL:
        return DEFAULT_TOOL_USE_FALLBACK_MODEL
    if cleaned_active == DEFAULT_TOOL_USE_FALLBACK_MODEL:
        return DEFAULT_GROQ_PRIMARY_MODEL
    return DEFAULT_TOOL_USE_FALLBACK_MODEL


def get_groq_timeout() -> float:
    raw = (
        os.getenv("LLM_TIMEOUT_SECONDS")
        or os.getenv("GROQ_TIMEOUT_SECONDS")
        or "30.0"
    ).strip()
    try:
        val = float(raw)
        return val if val > 0 else 30.0
    except ValueError:
        return 30.0


def get_groq_max_retries() -> int:
    raw = (
        os.getenv("LLM_MAX_RETRIES") or os.getenv("GROQ_MAX_RETRIES") or "2"
    ).strip()
    try:
        val = int(raw)
        return max(0, min(val, 5))
    except ValueError:
        return 2


def get_groq_retry_base_delay() -> float:
    raw = (
        os.getenv("LLM_RETRY_BASE_DELAY")
        or os.getenv("GROQ_RETRY_BASE_DELAY")
        or "0.05"
    ).strip()
    try:
        val = float(raw)
        return max(0.0, min(val, 5.0))
    except ValueError:
        return 0.05


def bind_shared_governance(governor: TokenGovernor, usage_store: UsageStore) -> None:
    """Binds global SessionManager governance objects so background/tool LLM calls share one budget."""
    global _shared_governor, _shared_usage_store
    with _governance_lock:
        _shared_governor = governor
        _shared_usage_store = usage_store


def unbind_shared_governance(
    governor: TokenGovernor | None = None,
    usage_store: UsageStore | None = None,
) -> None:
    """Clears global bindings if they match the closing SessionManager instances."""
    global _shared_governor, _shared_usage_store
    with _governance_lock:
        if governor is None or _shared_governor is governor:
            _shared_governor = None
        if usage_store is None or _shared_usage_store is usage_store:
            _shared_usage_store = None


def get_shared_governor() -> TokenGovernor:
    global _shared_governor
    with _governance_lock:
        if _shared_governor is None:
            _shared_governor = TokenGovernor()
        return _shared_governor


def get_shared_usage_store() -> UsageStore:
    global _shared_usage_store
    with _governance_lock:
        if _shared_usage_store is None:
            _shared_usage_store = UsageStore()
        return _shared_usage_store


def _extract_usage_counts(
    usage: Any, fallback_total: int = 0
) -> tuple[int | None, int]:
    """Safely extracts integer prompt/total token counts (ignoring MagicMocks or bools)."""
    if usage is None:
        return None, fallback_total

    if isinstance(usage, dict):
        req_val = usage.get("prompt_tokens")
        tot_val = usage.get("total_tokens")
    else:
        req_val = getattr(usage, "prompt_tokens", None)
        tot_val = getattr(usage, "total_tokens", None)

    req_tokens = (
        req_val if isinstance(req_val, int) and not isinstance(req_val, bool) else None
    )
    tot_tokens = (
        tot_val
        if isinstance(tot_val, int) and not isinstance(tot_val, bool)
        else fallback_total
    )
    return req_tokens, tot_tokens


def extract_retry_after_seconds(exc: Exception) -> int | None:
    """Extracts an integer Retry-After seconds value from an upstream RateLimitError response if present."""
    resp = getattr(exc, "response", None)
    headers = getattr(resp, "headers", None) if resp is not None else None
    if not headers:
        return None

    for key in ("retry-after", "Retry-After"):
        raw = headers.get(key)
        if raw is None:
            continue
        try:
            seconds = int(float(str(raw).strip()))
            if seconds > 0:
                return seconds
        except (TypeError, ValueError):
            continue
    return None


def extract_groq_error_details(exc: Exception) -> dict[str, Any]:
    """
    Safely parses structured JSON details (status_code, error.code, error.type,
    error.message, error.failed_generation, body) from a provider APIStatusError.
    """
    status_code = getattr(exc, "status_code", None)
    body = getattr(exc, "body", None)
    if body is None:
        resp = getattr(exc, "response", None)
        if resp is not None:
            if status_code is None:
                status_code = getattr(resp, "status_code", None)
            try:
                body = resp.json()
            except Exception:
                raw_text = getattr(resp, "text", None)
                if isinstance(raw_text, str) and raw_text.strip():
                    try:
                        body = json.loads(raw_text)
                    except Exception:
                        body = raw_text
    elif isinstance(body, str):
        try:
            body = json.loads(body)
        except Exception:
            pass

    if isinstance(body, list) and body and isinstance(body[0], dict):
        body = body[0]

    err_obj = (
        body.get("error")
        if isinstance(body, dict) and isinstance(body.get("error"), dict)
        else body
    )
    if isinstance(err_obj, dict):
        code = err_obj.get("code")
        err_type = err_obj.get("type")
        message = err_obj.get("message")
        failed_generation = err_obj.get("failed_generation")
    else:
        code = None
        err_type = None
        message = str(body) if body is not None else None
        failed_generation = None

    return {
        "status_code": status_code,
        "code": code,
        "type": err_type,
        "message": message,
        "failed_generation": failed_generation,
        "body": body,
    }


def is_tool_use_failed_error(exc: Exception) -> bool:
    """Returns True when provider returned HTTP 400 with tool_use_failed."""
    details = extract_groq_error_details(exc)
    is_400 = details.get("status_code") == 400 or isinstance(exc, groq.BadRequestError)
    if not is_400:
        return False
    code = str(details.get("code") or "").strip().lower()
    if code == "tool_use_failed":
        return True
    combined = f"{details.get('message') or ''} {exc!s}".lower()
    return "tool_use_failed" in combined


def resolve_fallback_model(active_model: str) -> str:
    """Returns the configured fallback model for retrying failed or rate-limited turns."""
    cleaned_active = (active_model or "").strip()

    if cleaned_active in GOOGLE_FALLBACK_CHAIN:
        idx = GOOGLE_FALLBACK_CHAIN.index(cleaned_active)
        if idx + 1 < len(GOOGLE_FALLBACK_CHAIN):
            return GOOGLE_FALLBACK_CHAIN[idx + 1]
        if get_groq_api_key():
            return os.getenv("GROQ_MODEL", "").strip() or DEFAULT_GROQ_PRIMARY_MODEL
        return GOOGLE_FALLBACK_CHAIN[1]

    if get_gemini_api_key() and cleaned_active not in {
        DEFAULT_GROQ_PRIMARY_MODEL,
        DEFAULT_TOOL_USE_FALLBACK_MODEL,
        "openai/gpt-oss-120b",
        "openai/gpt-oss-20b",
    }:
        return GOOGLE_FALLBACK_CHAIN[1]

    return _resolve_groq_fallback_model(cleaned_active)


def resolve_tool_use_fallback_model(active_model: str) -> str:
    """Returns the fallback model for retrying a tool_use_failed turn."""
    return resolve_fallback_model(active_model)


def is_rate_limit_or_tpm_error(exc: Exception) -> bool:
    """Returns True when upstream returned HTTP 429 or a per-minute token (TPM) rate-limit error."""
    if isinstance(exc, groq.RateLimitError):
        return True
    if isinstance(exc, ProviderRateLimitError):
        return not getattr(exc, "from_local_governor", False)
    details = extract_groq_error_details(exc)
    status_code = details.get("status_code")
    if status_code == 429:
        return True
    code = str(details.get("code") or "").strip().lower()
    err_type = str(details.get("type") or "").strip().lower()
    if code in {
        "rate_limit_exceeded",
        "tokens_per_minute",
        "tpm_limit_exceeded",
        "requests_per_minute",
        "resource_exhausted",
    }:
        return True
    combined = f"{details.get('message') or ''} {exc!s}".lower()
    if status_code in (413, 429, None):
        if (
            "rate limit" in combined
            or "rate_limit_exceeded" in combined
            or "tokens per minute" in combined
            or "too many requests" in combined
            or "quota exceeded" in combined
            or _TPM_WORD_PATTERN.search(combined)
            or (
                status_code == 413
                and (("limit" in combined and "requested" in combined) or err_type == "tokens")
            )
        ):
            return True
    return False


def is_not_found_model_error(exc: Exception) -> bool:
    """Returns True when the upstream provider returned HTTP 404 (model/endpoint not found)."""
    if isinstance(exc, groq.NotFoundError):
        return True
    details = extract_groq_error_details(exc)
    return details.get("status_code") == 404


def is_transient_network_error(exc: Exception) -> bool:
    """Returns True only for transient network/server errors safe for retry or model fallback."""
    if isinstance(exc, groq.RateLimitError):
        return False
    if isinstance(
        exc,
        (
            groq.APIConnectionError,
            groq.APITimeoutError,
            groq.InternalServerError,
            httpx.TimeoutException,
            httpx.ConnectError,
            httpx.NetworkError,
            TimeoutError,
            asyncio.TimeoutError,
            ConnectionError,
            OSError,
        ),
    ):
        return True
    details = extract_groq_error_details(exc)
    return details.get("status_code") in _TRANSIENT_HTTP_STATUS_CODES


def is_fallback_eligible_error(exc: Exception) -> bool:
    """
    Returns True for errors that should automatically fall back to the next model/provider:
    HTTP 429, HTTP 404, HTTP 500/502/503/504, and connection timeouts.
    """
    return (
        is_rate_limit_or_tpm_error(exc)
        or is_not_found_model_error(exc)
        or is_transient_network_error(exc)
    )


def _is_unsupported_param_400(exc: Exception) -> tuple[bool, set[str]]:
    """Detects HTTP 400 errors caused by unsupported optional OpenAI-compat payload fields."""
    details = extract_groq_error_details(exc)
    if details.get("status_code") != 400:
        return False, set()
    if is_tool_use_failed_error(exc):
        return False, set()
    msg = f"{details.get('message') or ''} {details.get('body') or ''}".lower()
    strip_fields: set[str] = set()
    for candidate in ("reasoning_effort", "response_format", "tool_choice", "tools"):
        if candidate in msg and (
            candidate == "reasoning_effort"
            or any(
                hint in msg
                for hint in (
                    "unsupported",
                    "not supported",
                    "not enabled",
                    "unknown",
                    "invalid",
                    "unrecognized",
                    "cannot find field",
                    "extra inputs",
                    "json mode",
                )
            )
        ):
            strip_fields.add(candidate)
    if "json mode" in msg or "json_object" in msg:
        strip_fields.add("response_format")
    return bool(strip_fields), strip_fields


def contains_reasoning_blocks(text: str | None) -> bool:
    """Returns True if text contains any Gemma/Gemini reasoning tags or markers."""
    if not text or not isinstance(text, str):
        return False
    return bool(
        _THOUGHT_BLOCK_PATTERN.search(text)
        or _CHANNEL_THOUGHT_BLOCK_PATTERN.search(text)
        or _THOUGHT_UNCLOSED_PATTERN.search(text)
        or _CHANNEL_THOUGHT_UNCLOSED_PATTERN.search(text)
        or _STRAY_REASONING_MARKERS_PATTERN.search(text)
    )


def strip_reasoning_blocks(text: str | None) -> str:
    """
    Removes internal Gemma/Gemini reasoning blocks (<thought>...</thought>, unclosed
    trailing <thought>..., and <|channel>thought...<channel|> markers) and trims whitespace
    when reasoning blocks were stripped.
    """
    if not text or not isinstance(text, str):
        return ""
    if not contains_reasoning_blocks(text):
        return text if text.strip() else ""
    cleaned = _THOUGHT_BLOCK_PATTERN.sub("", text)
    cleaned = _CHANNEL_THOUGHT_BLOCK_PATTERN.sub("", cleaned)
    cleaned = _THOUGHT_UNCLOSED_PATTERN.sub("", cleaned)
    cleaned = _CHANNEL_THOUGHT_UNCLOSED_PATTERN.sub("", cleaned)
    cleaned = _STRAY_REASONING_MARKERS_PATTERN.sub("", cleaned)
    return cleaned.strip()


def _sanitize_completion_reasoning(completion: Any) -> None:
    """Strips internal reasoning blocks from completion message content in place."""
    choices = getattr(completion, "choices", None)
    if not isinstance(choices, list):
        return
    for choice in choices:
        msg = getattr(choice, "message", None)
        content = getattr(msg, "content", None) if msg is not None else None
        if isinstance(content, str) and contains_reasoning_blocks(content):
            cleaned = strip_reasoning_blocks(content)
            try:
                msg.content = cleaned
            except (AttributeError, TypeError):
                pass


def _sanitize_openai_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Cleans chat messages to standard OpenAI-compatible fields."""
    sanitized: list[dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        item: dict[str, Any] = {"role": msg.get("role", "user")}
        if "content" in msg and msg["content"] is not None:
            item["content"] = msg["content"]
        elif item["role"] != "assistant":
            item["content"] = ""
        if msg.get("tool_calls"):
            item["tool_calls"] = msg["tool_calls"]
        if msg.get("tool_call_id"):
            item["tool_call_id"] = msg["tool_call_id"]
        if msg.get("name"):
            item["name"] = msg["name"]
        sanitized.append(item)
    return sanitized


def _build_openai_payload(
    *,
    model: str,
    messages: list[dict[str, Any]],
    temperature: float,
    max_tokens: int | None,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: str | dict[str, Any] | None = None,
    response_format: dict[str, Any] | None = None,
    reasoning_effort: str | None = None,
    extra_kwargs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Constructs a clean OpenAI-compatible payload stripping vendor-specific fields."""
    payload: dict[str, Any] = {
        "model": model,
        "messages": _sanitize_openai_messages(messages),
        "temperature": temperature,
    }
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = tool_choice if tool_choice is not None else "auto"
    if response_format is not None:
        payload["response_format"] = response_format
    if reasoning_effort is not None:
        payload["reasoning_effort"] = reasoning_effort
    if extra_kwargs:
        for key, value in extra_kwargs.items():
            if key not in _GROQ_VENDOR_FIELDS and key not in payload and value is not None:
                payload[key] = value
    return payload


def _parse_openai_completion_json(
    data: dict[str, Any], requested_model: str
) -> _CompatChatCompletion:
    """Converts OpenAI-compatible JSON response into ChatCompletion-compatible objects."""
    raw_choices = data.get("choices") or []
    choices: list[_CompatChoice] = []
    for idx, ch in enumerate(raw_choices):
        msg_raw = ch.get("message") or {}
        raw_tcs = msg_raw.get("tool_calls")
        tool_calls: list[_CompatToolCall] | None = None
        if isinstance(raw_tcs, list) and raw_tcs:
            tool_calls = []
            for tc in raw_tcs:
                fn = tc.get("function") or {}
                args = fn.get("arguments", "{}")
                if not isinstance(args, str):
                    args = json.dumps(args)
                tool_calls.append(
                    _CompatToolCall(
                        id=str(tc.get("id") or f"call_{uuid.uuid4().hex[:12]}"),
                        type=str(tc.get("type") or "function"),
                        function=_CompatToolFunction(
                            name=str(fn.get("name") or ""),
                            arguments=args,
                        ),
                    )
                )
        choices.append(
            _CompatChoice(
                index=int(ch.get("index", idx)),
                message=_CompatMessage(
                    role=str(msg_raw.get("role") or "assistant"),
                    content=msg_raw.get("content"),
                    tool_calls=tool_calls,
                ),
                finish_reason=ch.get("finish_reason"),
            )
        )

    usage_raw = data.get("usage")
    usage_obj: _CompatUsage | None = None
    if isinstance(usage_raw, dict):
        p_tok = usage_raw.get("prompt_tokens")
        c_tok = usage_raw.get("completion_tokens")
        t_tok = usage_raw.get("total_tokens")
        if t_tok is None and isinstance(p_tok, int) and isinstance(c_tok, int):
            t_tok = p_tok + c_tok
        usage_obj = _CompatUsage(
            prompt_tokens=p_tok if isinstance(p_tok, int) else None,
            completion_tokens=c_tok if isinstance(c_tok, int) else None,
            total_tokens=t_tok if isinstance(t_tok, int) else 0,
        )

    return _CompatChatCompletion(
        id=str(data.get("id") or f"chatcmpl-{uuid.uuid4().hex[:12]}"),
        model=str(data.get("model") or requested_model),
        choices=choices,
        usage=usage_obj,
    )


def _extract_response_error_message(body: Any, status_code: int) -> str:
    if isinstance(body, list) and body and isinstance(body[0], dict):
        body = body[0]
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])
        if body.get("message"):
            return str(body["message"])
    if isinstance(body, str) and body.strip():
        return body.strip()[:300]
    return f"HTTP {status_code}"


def _parse_json_object_text(response_text: str) -> dict[str, Any]:
    if not response_text:
        return {}
    try:
        return json.loads(response_text)
    except json.JSONDecodeError:
        match = _JSON_FENCE_PATTERN.match(response_text)
        if match:
            return json.loads(match.group(1))
        raise


def _log_bad_request(exc: Exception, model_name: str) -> None:
    details = extract_groq_error_details(exc)
    if details.get("status_code") != 400 and not isinstance(exc, groq.BadRequestError):
        return
    logger.error(
        "LLM API HTTP 400 Bad Request (model=%s, error.code=%r, error.type=%r, "
        "error.message=%r, error.failed_generation=%r, body=%s)",
        model_name,
        details.get("code"),
        details.get("type"),
        details.get("message"),
        details.get("failed_generation"),
        json.dumps(details.get("body"), default=str)
        if details.get("body") is not None
        else None,
    )


class LLMProvider:
    """
    Unified LLM provider routing Google AI Studio (OpenAI-compatible endpoint) as primary
    with multi-model fallback and optional Groq provider fallback, enforcing explicit timeouts,
    bounded retries, and centralized TokenGovernor + UsageStore accounting.
    """

    def __init__(
        self,
        governor: TokenGovernor | None = None,
        usage_store: UsageStore | None = None,
        model: str | None = None,
        timeout: float | None = None,
        max_retries: int | None = None,
        retry_base_delay: float | None = None,
        async_client: Any = None,
        sync_client: Any = None,
        use_shared_governance: bool = False,
    ):
        self._governor = governor
        self._usage_store = usage_store
        self.use_shared_governance = use_shared_governance
        self._explicit_model = model
        self.model = model or get_configured_primary_model()
        self.timeout = timeout if timeout is not None else get_groq_timeout()
        self.max_retries = (
            max_retries if max_retries is not None else get_groq_max_retries()
        )
        self.retry_base_delay = (
            retry_base_delay
            if retry_base_delay is not None
            else get_groq_retry_base_delay()
        )
        self._async_client = async_client
        self._sync_client = sync_client
        self._route_lock = threading.Lock()
        self._last_active_provider: str | None = None
        self._last_active_model: str | None = None
        self._api_errors: int = 0

    def _resolve_governor(self, override: TokenGovernor | None = None) -> TokenGovernor:
        if override is not None:
            return override
        if self.use_shared_governance:
            return get_shared_governor()
        if self._governor is None:
            self._governor = get_shared_governor()
        return self._governor

    def _resolve_usage_store(self, override: UsageStore | None = None) -> UsageStore:
        if override is not None:
            return override
        if self.use_shared_governance:
            return get_shared_usage_store()
        if self._usage_store is None:
            self._usage_store = get_shared_usage_store()
        return self._usage_store

    def _record_active_route(self, provider: str, model_name: str) -> None:
        with self._route_lock:
            self._last_active_provider = provider
            self._last_active_model = model_name

    def get_routing_status(self) -> dict[str, Any]:
        """Returns active provider, active model, and ordered fallback chain for telemetry."""
        routes = build_route_chain(primary_model=self._explicit_model)
        configured_provider, configured_model = (
            routes[0] if routes else (PROVIDER_GROQ, self.model)
        )
        with self._route_lock:
            active_provider = self._last_active_provider or configured_provider
            active_model = self._last_active_model or configured_model
            api_errors = self._api_errors

        fallback_models = [
            m for (p, m) in routes if not (p == active_provider and m == active_model)
        ]
        fallback_model = (
            fallback_models[0]
            if fallback_models
            else resolve_fallback_model(active_model)
        )
        return {
            "active_provider": active_provider,
            "active_model": active_model,
            "fallback_model": fallback_model,
            "fallback_models": fallback_models,
            "api_errors": api_errors,
        }

    def _record_api_error(self, usage_store: UsageStore, model_name: str) -> None:
        with self._route_lock:
            self._api_errors += 1
        if hasattr(usage_store, "record_api_error"):
            try:
                usage_store.record_api_error(model_name)
            except Exception:
                pass

    def _record_success_usage(
        self,
        governor: TokenGovernor,
        usage_store: UsageStore,
        reservation: Reservation,
        provider_name: str,
        model_name: str,
        completion: Any,
    ) -> None:
        self._record_active_route(provider_name, model_name)
        usage = getattr(completion, "usage", None)
        governor.record_usage(reservation, usage, failed=False)
        req_tokens, tot_tokens = _extract_usage_counts(usage, fallback_total=0)
        usage_store.record_success(
            model_name, total_tokens=tot_tokens, request_tokens=req_tokens
        )

    async def _call_google_async(
        self, payload: dict[str, Any]
    ) -> _CompatChatCompletion:
        api_key = get_gemini_api_key()
        if not api_key:
            raise ProviderAPIStatusError(
                401,
                "GEMINI_API_KEY is not configured.",
                provider=PROVIDER_GOOGLE_AI_STUDIO,
                model=payload.get("model"),
            )
        url = build_chat_completions_url(get_google_base_url())
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        async def _post(req_payload: dict[str, Any]) -> httpx.Response:
            async with httpx.AsyncClient(timeout=self.timeout) as http_client:
                return await http_client.post(url, headers=headers, json=req_payload)

        current_payload = dict(payload)
        resp = await asyncio.wait_for(_post(current_payload), timeout=self.timeout)
        for _ in range(3):
            if resp.status_code != 400:
                break
            err_exc = self._build_google_status_error(resp, current_payload.get("model"))
            should_strip, fields_to_strip = _is_unsupported_param_400(err_exc)
            if not should_strip:
                break
            next_payload = {
                k: v for k, v in current_payload.items() if k not in fields_to_strip
            }
            if len(next_payload) == len(current_payload):
                break
            current_payload = next_payload
            resp = await asyncio.wait_for(_post(current_payload), timeout=self.timeout)

        if resp.status_code >= 400:
            raise self._build_google_status_error(resp, current_payload.get("model"))

        return _parse_openai_completion_json(resp.json(), str(current_payload.get("model")))

    def _call_google_sync(self, payload: dict[str, Any]) -> _CompatChatCompletion:
        api_key = get_gemini_api_key()
        if not api_key:
            raise ProviderAPIStatusError(
                401,
                "GEMINI_API_KEY is not configured.",
                provider=PROVIDER_GOOGLE_AI_STUDIO,
                model=payload.get("model"),
            )
        url = build_chat_completions_url(get_google_base_url())
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        current_payload = dict(payload)
        with httpx.Client(timeout=self.timeout) as http_client:
            resp = http_client.post(url, headers=headers, json=current_payload)
            for _ in range(3):
                if resp.status_code != 400:
                    break
                err_exc = self._build_google_status_error(
                    resp, current_payload.get("model")
                )
                should_strip, fields_to_strip = _is_unsupported_param_400(err_exc)
                if not should_strip:
                    break
                next_payload = {
                    k: v for k, v in current_payload.items() if k not in fields_to_strip
                }
                if len(next_payload) == len(current_payload):
                    break
                current_payload = next_payload
                resp = http_client.post(url, headers=headers, json=current_payload)

        if resp.status_code >= 400:
            raise self._build_google_status_error(resp, current_payload.get("model"))

        return _parse_openai_completion_json(resp.json(), str(current_payload.get("model")))

    @staticmethod
    def _build_google_status_error(
        resp: httpx.Response, model_name: str | None
    ) -> ProviderAPIStatusError:
        try:
            body: Any = resp.json()
        except Exception:
            body = resp.text
        msg = _extract_response_error_message(body, resp.status_code)
        return ProviderAPIStatusError(
            resp.status_code,
            msg,
            body=body,
            headers=dict(resp.headers),
            provider=PROVIDER_GOOGLE_AI_STUDIO,
            model=model_name,
        )

    def _get_or_create_async_groq_client(self, injected_client: Any = None) -> Any:
        if injected_client is not None:
            return injected_client
        if self._async_client is not None:
            return self._async_client
        base_url = get_groq_sdk_base_url()
        self._async_client = (
            AsyncGroq(timeout=self.timeout, base_url=base_url)
            if base_url
            else AsyncGroq(timeout=self.timeout)
        )
        return self._async_client

    def _get_or_create_sync_groq_client(
        self,
        *,
        injected_client: Any = None,
        client_factory: Callable[..., Any] | None = None,
    ) -> Any:
        if injected_client is not None:
            return injected_client
        if self._sync_client is not None:
            return self._sync_client
        if client_factory is not None:
            return client_factory(timeout=self.timeout)
        base_url = get_groq_sdk_base_url()
        return (
            Groq(timeout=self.timeout, base_url=base_url)
            if base_url
            else Groq(timeout=self.timeout)
        )

    def _decide_failure_action(
        self,
        exc: Exception,
        *,
        route_provider: str,
        route_model: str,
        routes: list[tuple[str, str]],
        route_idx: int,
        attempt: int,
        fallback_attempted: bool,
        context_label: str,
    ) -> tuple[str, float]:
        """
        Determines next recovery action on a provider call failure:
        ('advance_route' | 'retry_same' | 'raise_rate_limit' | 'raise', delay_seconds).
        """
        has_next_route = route_idx + 1 < len(routes)
        next_route = routes[route_idx + 1] if has_next_route else None

        if is_rate_limit_or_tpm_error(exc):
            if next_route is not None:
                logger.warning(
                    "LLM 429/TPM rate-limit on provider=%s model=%s%s; falling back to provider=%s model=%s",
                    route_provider,
                    route_model,
                    context_label,
                    next_route[0],
                    next_route[1],
                )
                return "advance_route", 0.0
            return "raise_rate_limit", 0.0

        if is_not_found_model_error(exc) and next_route is not None:
            logger.warning(
                "LLM HTTP 404 on provider=%s model=%s%s; falling back to provider=%s model=%s",
                route_provider,
                route_model,
                context_label,
                next_route[0],
                next_route[1],
            )
            return "advance_route", 0.0

        if is_transient_network_error(exc):
            if route_provider == PROVIDER_GOOGLE_AI_STUDIO and next_route is not None:
                logger.warning(
                    "LLM transient/5xx error on provider=%s model=%s%s; falling back to provider=%s model=%s",
                    route_provider,
                    route_model,
                    context_label,
                    next_route[0],
                    next_route[1],
                )
                return "advance_route", 0.0
            if attempt < self.max_retries:
                delay = self.retry_base_delay * (2 ** attempt)
                return "retry_same", delay
            if next_route is not None and (
                route_provider == PROVIDER_GOOGLE_AI_STUDIO
                or next_route[0] != route_provider
            ):
                return "advance_route", 0.0

        details = extract_groq_error_details(exc)
        if (
            route_provider == PROVIDER_GOOGLE_AI_STUDIO
            and details.get("status_code") in (401, 403)
            and next_route is not None
            and next_route[0] != PROVIDER_GOOGLE_AI_STUDIO
        ):
            logger.warning(
                "Google AI Studio auth error (%s)%s; falling back to provider=%s model=%s",
                details.get("status_code"),
                context_label,
                next_route[0],
                next_route[1],
            )
            return "advance_route", 0.0

        return "raise", 0.0

    async def achat_completion(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        model: str | None = None,
        temperature: float = 0.7,
        max_tokens: int | None = None,
        reservation: Reservation | None = None,
        governor: TokenGovernor | None = None,
        usage_store: UsageStore | None = None,
        client: Any = None,
    ) -> Any:
        """
        Executes an async chat completion across the configured provider/model fallback chain
        under shared TokenGovernor + UsageStore accounting.
        """
        gov = self._resolve_governor(governor)
        store = self._resolve_usage_store(usage_store)

        explicit_model = model if model is not None else self._explicit_model
        routes = build_route_chain(primary_model=explicit_model)
        if client is not None and not get_gemini_api_key():
            # Preserve unit tests injecting a mock AsyncGroq client in Groq mode
            first_model = explicit_model or self.model
            groq_fb = _resolve_groq_fallback_model(first_model)
            routes = [(PROVIDER_GROQ, first_model)]
            if groq_fb != first_model:
                routes.append((PROVIDER_GROQ, groq_fb))

        primary_model_name = routes[0][1] if routes else (model or self.model)
        if reservation is None:
            allowed, err_msg, reservation = gov.preflight(messages, tools=tools)
            if not allowed or reservation is None:
                store.record_rate_limit(primary_model_name)
                raise ProviderRateLimitError(err_msg, from_local_governor=True)

        resolved_max_tokens = (
            max_tokens if max_tokens is not None else gov.max_completion_tokens
        )

        fallback_attempted = False
        route_idx = 0
        attempt = 0

        while route_idx < len(routes):
            route_provider, route_model = routes[route_idx]
            try:
                if route_provider == PROVIDER_GOOGLE_AI_STUDIO:
                    payload = _build_openai_payload(
                        model=route_model,
                        messages=messages,
                        temperature=temperature,
                        max_tokens=resolved_max_tokens,
                        tools=tools,
                        tool_choice=tool_choice,
                        reasoning_effort="minimal",
                    )
                    completion = await self._call_google_async(payload)
                else:
                    active_client = self._get_or_create_async_groq_client(client)
                    groq_kwargs: dict[str, Any] = {
                        "messages": messages,
                        "model": route_model,
                        "temperature": temperature,
                        "max_tokens": resolved_max_tokens,
                    }
                    if tools:
                        groq_kwargs["tools"] = tools
                        groq_kwargs["tool_choice"] = (
                            tool_choice if tool_choice is not None else "auto"
                        )
                    coro = active_client.chat.completions.create(**groq_kwargs)
                    completion = await asyncio.wait_for(coro, timeout=self.timeout)

                _sanitize_completion_reasoning(completion)
                self._record_success_usage(
                    gov, store, reservation, route_provider, route_model, completion
                )
                return completion
            except Exception as exc:
                _log_bad_request(exc, route_model)
                if not is_rate_limit_or_tpm_error(exc):
                    self._record_api_error(store, route_model)
                action, delay = self._decide_failure_action(
                    exc,
                    route_provider=route_provider,
                    route_model=route_model,
                    routes=routes,
                    route_idx=route_idx,
                    attempt=attempt,
                    fallback_attempted=fallback_attempted,
                    context_label="",
                )
                if action == "advance_route":
                    fallback_attempted = True
                    route_idx += 1
                    attempt = 0
                    continue
                if action == "retry_same":
                    attempt += 1
                    if delay > 0:
                        await asyncio.sleep(delay)
                    continue
                if action == "raise_rate_limit":
                    gov.record_usage(reservation, failed=True)
                    store.record_rate_limit(route_model)
                    raise ProviderRateLimitError(
                        "Sir, my AI provider rate limit has been reached. Please give me a moment.",
                        retry_after=extract_retry_after_seconds(exc),
                        fallback_attempted=fallback_attempted,
                    ) from exc

                gov.record_usage(reservation, failed=True)
                raise

        gov.record_usage(reservation, failed=True)
        raise RuntimeError("No LLM routes available.")

    def chat_json(
        self,
        *,
        system_prompt: str,
        user_content: str,
        model: str | None = None,
        max_completion_tokens: int = 1024,
        temperature: float = 0.0,
        client_factory: Callable[..., Any] | None = None,
        client: Any = None,
        governor: TokenGovernor | None = None,
        usage_store: UsageStore | None = None,
    ) -> dict[str, Any]:
        """
        Executes a synchronous structured JSON completion across the configured provider/model
        fallback chain under shared TokenGovernor + UsageStore accounting.
        """
        gov = self._resolve_governor(governor)
        store = self._resolve_usage_store(usage_store)

        explicit_model = model if model is not None else self._explicit_model
        routes = build_route_chain(primary_model=explicit_model)
        if (client is not None or client_factory is not None) and not get_gemini_api_key():
            first_model = explicit_model or os.getenv("GROQ_MODEL", self.model)
            groq_fb = _resolve_groq_fallback_model(first_model)
            routes = [(PROVIDER_GROQ, first_model)]
            if groq_fb != first_model:
                routes.append((PROVIDER_GROQ, groq_fb))

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ]

        primary_model_name = routes[0][1] if routes else (model or self.model)
        allowed, err_msg, reservation = gov.preflight(messages)
        if not allowed or reservation is None:
            store.record_rate_limit(primary_model_name)
            raise ProviderRateLimitError(err_msg, from_local_governor=True)

        fallback_attempted = False
        route_idx = 0
        attempt = 0

        while route_idx < len(routes):
            route_provider, route_model = routes[route_idx]
            try:
                if route_provider == PROVIDER_GOOGLE_AI_STUDIO:
                    payload = _build_openai_payload(
                        model=route_model,
                        messages=messages,
                        temperature=temperature,
                        max_tokens=max_completion_tokens,
                        response_format={"type": "json_object"},
                        reasoning_effort="minimal",
                    )
                    completion = self._call_google_sync(payload)
                else:
                    active_client = self._get_or_create_sync_groq_client(
                        injected_client=client,
                        client_factory=client_factory,
                    )
                    completion = active_client.chat.completions.create(
                        model=route_model,
                        messages=messages,
                        response_format={"type": "json_object"},
                        max_completion_tokens=max_completion_tokens,
                        temperature=temperature,
                    )

                _sanitize_completion_reasoning(completion)
                self._record_success_usage(
                    gov, store, reservation, route_provider, route_model, completion
                )
                response_text = completion.choices[0].message.content
                cleaned_json_text = (
                    strip_reasoning_blocks(response_text)
                    if contains_reasoning_blocks(response_text)
                    else (response_text or "")
                )
                return _parse_json_object_text(cleaned_json_text)
            except json.JSONDecodeError:
                raise
            except Exception as exc:
                _log_bad_request(exc, route_model)
                if not is_rate_limit_or_tpm_error(exc):
                    self._record_api_error(store, route_model)
                action, delay = self._decide_failure_action(
                    exc,
                    route_provider=route_provider,
                    route_model=route_model,
                    routes=routes,
                    route_idx=route_idx,
                    attempt=attempt,
                    fallback_attempted=fallback_attempted,
                    context_label=" during JSON call",
                )
                if action == "advance_route":
                    fallback_attempted = True
                    route_idx += 1
                    attempt = 0
                    continue
                if action == "retry_same":
                    attempt += 1
                    if delay > 0:
                        time.sleep(delay)
                    continue
                if action == "raise_rate_limit":
                    gov.record_usage(reservation, failed=True)
                    store.record_rate_limit(route_model)
                    raise ProviderRateLimitError(
                        "Rate limit reached during model analysis. Please try again in a moment.",
                        retry_after=extract_retry_after_seconds(exc),
                        fallback_attempted=fallback_attempted,
                    ) from exc

                gov.record_usage(reservation, failed=True)
                raise

        gov.record_usage(reservation, failed=True)
        raise RuntimeError("No LLM routes available.")


def get_shared_provider() -> LLMProvider:
    """Returns a provider backed dynamically by the active shared governance singletons."""
    return LLMProvider(use_shared_governance=True)
