import asyncio
import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable
from typing import Any

import groq
from groq import AsyncGroq, Groq

from backend.agent.token_governor import Reservation, TokenGovernor
from backend.storage.usage_store import UsageStore

logger = logging.getLogger(__name__)

_governance_lock = threading.Lock()
_shared_governor: TokenGovernor | None = None
_shared_usage_store: UsageStore | None = None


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


def get_groq_timeout() -> float:
    raw = os.getenv("GROQ_TIMEOUT_SECONDS", "30.0").strip()
    try:
        val = float(raw)
        return val if val > 0 else 30.0
    except ValueError:
        return 30.0


def get_groq_max_retries() -> int:
    raw = os.getenv("GROQ_MAX_RETRIES", "2").strip()
    try:
        val = int(raw)
        return max(0, min(val, 5))
    except ValueError:
        return 2


def get_groq_retry_base_delay() -> float:
    raw = os.getenv("GROQ_RETRY_BASE_DELAY", "0.05").strip()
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


DEFAULT_TOOL_USE_FALLBACK_MODEL = "llama-3.3-70b-versatile"
DEFAULT_FALLBACK_MODEL = DEFAULT_TOOL_USE_FALLBACK_MODEL
_TPM_WORD_PATTERN = re.compile(r"\btpm\b", re.IGNORECASE)


def extract_groq_error_details(exc: Exception) -> dict[str, Any]:
    """
    Safely parses structured JSON details (status_code, error.code, error.type,
    error.message, error.failed_generation, body) from a Groq APIStatusError.
    """
    status_code = getattr(exc, "status_code", None)
    body = getattr(exc, "body", None)
    if body is None:
        resp = getattr(exc, "response", None)
        if resp is not None:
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
    """Returns True when Groq returned HTTP 400 with tool_use_failed."""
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
    configured = os.getenv("GROQ_FALLBACK_MODEL", "").strip()
    if configured:
        return configured
    if active_model and active_model != DEFAULT_TOOL_USE_FALLBACK_MODEL:
        return DEFAULT_TOOL_USE_FALLBACK_MODEL
    return active_model or DEFAULT_TOOL_USE_FALLBACK_MODEL


def resolve_tool_use_fallback_model(active_model: str) -> str:
    """Returns the fallback model for retrying a Groq tool_use_failed turn."""
    return resolve_fallback_model(active_model)


def is_rate_limit_or_tpm_error(exc: Exception) -> bool:
    """Returns True when Groq returned HTTP 429 or a per-minute token (TPM) rate-limit error."""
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
    }:
        return True
    combined = f"{details.get('message') or ''} {exc!s}".lower()
    if status_code in (413, 429, None):
        if (
            "rate limit" in combined
            or "rate_limit_exceeded" in combined
            or "tokens per minute" in combined
            or "too many requests" in combined
            or _TPM_WORD_PATTERN.search(combined)
            or (
                status_code == 413
                and (("limit" in combined and "requested" in combined) or err_type == "tokens")
            )
        ):
            return True
    return False


def _log_bad_request(exc: Exception, model_name: str) -> None:
    details = extract_groq_error_details(exc)
    if details.get("status_code") != 400 and not isinstance(exc, groq.BadRequestError):
        return
    logger.error(
        "Groq API HTTP 400 Bad Request (model=%s, error.code=%r, error.type=%r, "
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


def is_transient_network_error(exc: Exception) -> bool:
    """Returns True only for transient network/server errors safe for bounded retry."""
    if isinstance(exc, groq.RateLimitError):
        return False
    return isinstance(
        exc,
        (
            groq.APIConnectionError,
            groq.APITimeoutError,
            groq.InternalServerError,
            TimeoutError,
            asyncio.TimeoutError,
            ConnectionError,
            OSError,
        ),
    )


class LLMProvider:
    """
    Unified Groq provider enforcing explicit request timeouts, bounded retries on
    transient network failures, and centralized TokenGovernor + UsageStore accounting.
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
        self.model = model or os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile")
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

    def _record_success_usage(
        self,
        governor: TokenGovernor,
        usage_store: UsageStore,
        reservation: Reservation,
        model_name: str,
        completion: Any,
    ) -> None:
        usage = getattr(completion, "usage", None)
        governor.record_usage(reservation, usage, failed=False)
        req_tokens, tot_tokens = _extract_usage_counts(usage, fallback_total=0)
        usage_store.record_success(
            model_name, total_tokens=tot_tokens, request_tokens=req_tokens
        )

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
        Executes an async Groq chat completion with shared TokenGovernor + UsageStore
        accounting, explicit request timeout, and bounded retries on transient errors.
        """
        gov = self._resolve_governor(governor)
        store = self._resolve_usage_store(usage_store)
        active_model = model or self.model

        if reservation is None:
            allowed, err_msg, reservation = gov.preflight(messages, tools=tools)
            if not allowed or reservation is None:
                store.record_rate_limit(active_model)
                raise ProviderRateLimitError(err_msg, from_local_governor=True)

        active_client = client or self._async_client
        if active_client is None:
            active_client = AsyncGroq(timeout=self.timeout)
            self._async_client = active_client

        kwargs: dict[str, Any] = {
            "messages": messages,
            "model": active_model,
            "temperature": temperature,
            "max_tokens": max_tokens
            if max_tokens is not None
            else gov.max_completion_tokens,
        }
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = tool_choice if tool_choice is not None else "auto"

        attempt = 0
        fallback_attempted = False
        while True:
            try:
                coro = active_client.chat.completions.create(**kwargs)
                completion = await asyncio.wait_for(coro, timeout=self.timeout)
                self._record_success_usage(
                    gov, store, reservation, active_model, completion
                )
                return completion
            except Exception as exc:
                if is_rate_limit_or_tpm_error(exc):
                    fallback_model = resolve_fallback_model(active_model)
                    if (
                        not fallback_attempted
                        and fallback_model
                        and fallback_model != active_model
                    ):
                        logger.warning(
                            "Groq 429/TPM rate-limit on model=%s; immediately retrying with fallback model=%s",
                            active_model,
                            fallback_model,
                        )
                        fallback_attempted = True
                        active_model = fallback_model
                        kwargs["model"] = fallback_model
                        continue
                    gov.record_usage(reservation, failed=True)
                    store.record_rate_limit(active_model)
                    retry_after = extract_retry_after_seconds(exc)
                    raise ProviderRateLimitError(
                        "Sir, my AI provider rate limit has been reached. Please give me a moment.",
                        retry_after=retry_after,
                        fallback_attempted=fallback_attempted,
                    ) from exc
                _log_bad_request(exc, active_model)
                if is_transient_network_error(exc) and attempt < self.max_retries:
                    attempt += 1
                    delay = self.retry_base_delay * (2 ** (attempt - 1))
                    if delay > 0:
                        await asyncio.sleep(delay)
                    continue
                gov.record_usage(reservation, failed=True)
                raise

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
        Executes a synchronous structured JSON Groq completion under shared
        TokenGovernor + UsageStore accounting, explicit timeout, and bounded retries.
        """
        gov = self._resolve_governor(governor)
        store = self._resolve_usage_store(usage_store)
        active_model = model or os.getenv("GROQ_MODEL", self.model)

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ]

        allowed, err_msg, reservation = gov.preflight(messages)
        if not allowed or reservation is None:
            store.record_rate_limit(active_model)
            raise ProviderRateLimitError(err_msg, from_local_governor=True)

        factory = client_factory or Groq
        kwargs = {
            "model": active_model,
            "messages": messages,
            "response_format": {"type": "json_object"},
            "max_completion_tokens": max_completion_tokens,
            "temperature": temperature,
        }

        attempt = 0
        fallback_attempted = False
        while True:
            try:
                active_client = (
                    client or self._sync_client or factory(timeout=self.timeout)
                )
                completion = active_client.chat.completions.create(**kwargs)
                self._record_success_usage(
                    gov, store, reservation, active_model, completion
                )
                response_text = completion.choices[0].message.content
                if not response_text:
                    return {}
                return json.loads(response_text)
            except json.JSONDecodeError:
                raise
            except Exception as exc:
                if is_rate_limit_or_tpm_error(exc):
                    fallback_model = resolve_fallback_model(active_model)
                    if (
                        not fallback_attempted
                        and fallback_model
                        and fallback_model != active_model
                    ):
                        logger.warning(
                            "Groq 429/TPM rate-limit on model=%s during JSON call; immediately retrying with fallback model=%s",
                            active_model,
                            fallback_model,
                        )
                        fallback_attempted = True
                        active_model = fallback_model
                        kwargs["model"] = fallback_model
                        continue
                    gov.record_usage(reservation, failed=True)
                    store.record_rate_limit(active_model)
                    retry_after = extract_retry_after_seconds(exc)
                    raise ProviderRateLimitError(
                        "Rate limit reached during model analysis. Please try again in a moment.",
                        retry_after=retry_after,
                        fallback_attempted=fallback_attempted,
                    ) from exc
                _log_bad_request(exc, active_model)
                if is_transient_network_error(exc) and attempt < self.max_retries:
                    attempt += 1
                    delay = self.retry_base_delay * (2 ** (attempt - 1))
                    if delay > 0:
                        time.sleep(delay)
                    continue
                gov.record_usage(reservation, failed=True)
                raise


def get_shared_provider() -> LLMProvider:
    """Returns a provider backed dynamically by the active shared governance singletons."""
    return LLMProvider(use_shared_governance=True)
