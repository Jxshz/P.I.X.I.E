import os
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any


@dataclass
class Reservation:
    id: str
    tokens: int
    timestamp: float


class TokenGovernor:
    """
    In-memory Token Governor for P.I.X.I.E.
    Tracks and limits API usage over minute and daily rolling windows.
    Includes atomic reservation to prevent concurrency double-admission.
    """

    def __init__(self):
        # Load limits from env (supporting generic/Gemini or legacy GROQ_* vars) or defaults
        self.rpm_limit = int(
            os.getenv("LLM_RPM_LIMIT")
            or os.getenv("GEMINI_RPM_LIMIT")
            or os.getenv("GROQ_RPM_LIMIT")
            or "30"
        )
        self.tpm_limit = int(
            os.getenv("LLM_TPM_LIMIT")
            or os.getenv("GEMINI_TPM_LIMIT")
            or os.getenv("GROQ_TPM_LIMIT")
            or "8000"
        )
        self.rpd_limit = int(
            os.getenv("LLM_RPD_LIMIT")
            or os.getenv("GEMINI_RPD_LIMIT")
            or os.getenv("GROQ_RPD_LIMIT")
            or "1000"
        )
        self.tpd_limit = int(
            os.getenv("LLM_TPD_LIMIT")
            or os.getenv("GEMINI_TPD_LIMIT")
            or os.getenv("GROQ_TPD_LIMIT")
            or "200000"
        )
        self.max_completion_tokens = int(
            os.getenv("LLM_MAX_COMPLETION_TOKENS")
            or os.getenv("GEMINI_MAX_COMPLETION_TOKENS")
            or os.getenv("GROQ_MAX_COMPLETION_TOKENS")
            or "1024"
        )

        # In-memory tracking
        # Each entry is a Reservation object
        self._minute_window: list[Reservation] = []
        self._day_window: list[Reservation] = []
        self._last_throttled_at: float = 0.0
        self._throttled_window_seconds: float = 60.0
        self._lock = threading.Lock()

    def _clean_windows(self, now: float) -> None:
        """Removes entries older than 1 minute and 1 day."""
        self._minute_window = [
            res for res in self._minute_window if now - res.timestamp < 60
        ]
        self._day_window = [
            res for res in self._day_window if now - res.timestamp < 86400
        ]

    def _get_current_usage(self, now: float) -> tuple[int, int, int, int]:
        """Returns (requests_minute, tokens_minute, requests_day, tokens_day)"""
        self._clean_windows(now)
        req_min = len(self._minute_window)
        tok_min = sum(res.tokens for res in self._minute_window)
        req_day = len(self._day_window)
        tok_day = sum(res.tokens for res in self._day_window)
        return req_min, tok_min, req_day, tok_day

    def estimate_tokens(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None
    ) -> int:
        """
        Estimates input tokens based on character count.
        Assumes ~3.8 chars per token for English text and code, providing a safe 5-10% buffer
        above typical Llama tokenization averages (~4.2 chars/token).
        """
        total_chars = 0
        for msg in messages:
            content = msg.get("content")
            if content:
                total_chars += len(str(content))

            tool_calls = msg.get("tool_calls")
            if tool_calls:
                total_chars += len(str(tool_calls))

        if tools:
            import json

            total_chars += len(json.dumps(tools))

        estimate = int(total_chars / 3.8)
        return estimate if estimate > 0 else 1

    def preflight(
        self, messages: list[dict[str, str]], tools: list[dict[str, Any]] | None = None
    ) -> tuple[bool, str, Reservation | None]:
        """
        Checks if the request can be made without exceeding limits, reserving the budget if allowed.
        Returns:
            Tuple[bool, str, Optional[Reservation]]: (is_allowed, error_message, reservation)
        """
        with self._lock:
            now = time.time()
            req_min, tok_min, req_day, tok_day = self._get_current_usage(now)

            input_estimate = self.estimate_tokens(messages, tools)
            # Reserve input + reasonable completion headroom (capped by max_completion_tokens)
            completion_headroom = min(self.max_completion_tokens, 512)
            total_estimate = input_estimate + completion_headroom

            # Check daily limits first
            if req_day >= self.rpd_limit or (tok_day + total_estimate) > self.tpd_limit:
                return (
                    False,
                    "Sir, I've reached today's processing budget. We can continue once the daily allowance resets.",
                    None,
                )

            # Check minute limits
            if (tok_min + total_estimate) > self.tpm_limit:
                self._last_throttled_at = now
                return (
                    False,
                    "Sir, I've reached my short-term processing limit. Please give me a moment before we continue.",
                    None,
                )

            if req_min >= self.rpm_limit:
                self._last_throttled_at = now
                return (
                    False,
                    "Sir, I'm processing requests a little too quickly. Give me a moment.",
                    None,
                )

            # Reserve the budget atomically
            reservation = Reservation(
                id=str(uuid.uuid4()), tokens=total_estimate, timestamp=now
            )
            self._minute_window.append(reservation)
            self._day_window.append(reservation)

            return True, "", reservation

    def record_usage(
        self,
        reservation: Reservation,
        actual_usage: Any | None = None,
        failed: bool = False,
    ) -> None:
        """
        Reconciles the reservation with actual usage.
        If failed is True, the reservation is simply dropped.
        """
        with self._lock:
            # Remove the exact reservation from both windows
            self._minute_window = [
                r for r in self._minute_window if r.id != reservation.id
            ]
            self._day_window = [r for r in self._day_window if r.id != reservation.id]

            if failed:
                return

            tokens = reservation.tokens

            # Extract actual usage if present (guard against non-int mocks/bools)
            if (
                actual_usage
                and hasattr(actual_usage, "total_tokens")
                and isinstance(actual_usage.total_tokens, int)
                and not isinstance(actual_usage.total_tokens, bool)
            ):
                tokens = actual_usage.total_tokens
            elif (
                isinstance(actual_usage, dict)
                and isinstance(actual_usage.get("total_tokens"), int)
                and not isinstance(actual_usage.get("total_tokens"), bool)
            ):
                tokens = actual_usage["total_tokens"]

            # Append the finalized usage
            # We preserve the original reservation timestamp
            finalized_reservation = Reservation(
                id=reservation.id, tokens=tokens, timestamp=reservation.timestamp
            )
            self._minute_window.append(finalized_reservation)
            self._day_window.append(finalized_reservation)

    def mark_throttled(self) -> None:
        """Marks the governor as recently throttled by an upstream or rolling limit."""
        with self._lock:
            self._last_throttled_at = time.time()

    def get_status(self) -> dict[str, Any]:
        """Returns the current limit consumption status and governor state."""
        with self._lock:
            now = time.time()
            req_min, tok_min, req_day, tok_day = self._get_current_usage(now)
            remaining_tokens = max(0, self.tpd_limit - tok_day)
            recently_throttled = (
                self._last_throttled_at > 0
                and (now - self._last_throttled_at) < self._throttled_window_seconds
            )
            if req_day >= self.rpd_limit or tok_day >= self.tpd_limit:
                governor_status = "HALTED"
            elif (
                req_min >= self.rpm_limit
                or tok_min >= self.tpm_limit
                or recently_throttled
                or (self.tpd_limit > 0 and (tok_day / self.tpd_limit) >= 0.85)
            ):
                governor_status = "THROTTLED"
            else:
                governor_status = "OPTIMAL"

            return {
                "requests_minute": req_min,
                "tokens_minute": tok_min,
                "requests_day": req_day,
                "tokens_day": tok_day,
                "tokens_used_today": tok_day,
                "daily_token_limit": self.tpd_limit,
                "remaining_tokens": remaining_tokens,
                "requests_today": req_day,
                "governor_status": governor_status,
                "rpm_limit": self.rpm_limit,
                "tpm_limit": self.tpm_limit,
                "rpd_limit": self.rpd_limit,
                "tpd_limit": self.tpd_limit,
            }
