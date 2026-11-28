import threading
from dataclasses import dataclass, field


class ActionExecutionError(Exception):
    """Base class for structured tool execution errors."""

    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(self.message)


class ActionTimeoutError(ActionExecutionError):
    def __init__(self, timeout_seconds: int):
        super().__init__(
            "timeout",
            f"Execution exceeded the {timeout_seconds} second timeout boundary.",
        )


@dataclass
class ExecutionContext:
    """
    Context passed to every tool during execution.
    Provides cancellation boundaries and request-scoped metadata.
    """

    tool_call_id: str
    is_confirmed: bool
    session_id: str | None = None
    storage_unlock_token: str | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)

    def check_cancelled(self):
        """Tools should call this periodically during long operations."""
        if self.cancel_event.is_set():
            raise ActionExecutionError("cancelled", "Execution was cancelled.")
