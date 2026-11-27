from enum import Enum

from backend.storage.audit_store import AuditStore


class AuditEventType(str, Enum):
    REQUESTED = "requested"
    PERMISSION_CHECKED = "permission_checked"
    CONFIRMATION_REQUIRED = "confirmation_required"
    APPROVED = "approved"
    REJECTED = "rejected"
    STARTED = "started"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    SKIPPED = "skipped"


class AuditObserver:
    """
    A strictly observational audit layer that receives lifecycle events.
    Enforces privacy by not accepting raw arguments or payloads in its signature.
    """

    def __init__(self, store: AuditStore | None = None):
        self.store = store or AuditStore()

    def log(
        self,
        event_type: AuditEventType,
        tool_name: str | None = None,
        permission_level: str | None = None,
        confirmation_status: str | None = None,
        execution_status: str | None = None,
        plan_id: str | None = None,
        step_id: str | None = None,
        correlation_id: str | None = None,
        duration_ms: float | None = None,
        error_classification: str | None = None,
    ):
        """
        Submits an event to the underlying store.
        """
        self.store.log_event(
            event_type=event_type.value,
            tool_name=tool_name,
            permission_level=permission_level,
            confirmation_status=confirmation_status,
            execution_status=execution_status,
            plan_id=plan_id,
            step_id=step_id,
            correlation_id=correlation_id,
            duration_ms=duration_ms,
            error_classification=error_classification,
        )

    def close(self) -> None:
        """Closes the underlying audit store connection cleanly."""
        if hasattr(self.store, "close"):
            self.store.close()
