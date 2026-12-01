import asyncio
import logging
from typing import Any

from backend.agent.orchestration import ActionOrchestrator, ActionPlan, ActionStep
from backend.audit.observer import AuditEventType
from backend.automation.manager import SAFE_AUTOMATION_TEMPLATE_ALLOWLIST
from backend.automation.models import ExecutionRecord, ExecutionStatus
from backend.security.kill_switch import is_killed
from backend.storage.automation_store import AutomationStore
from backend.storage.execution_store import ExecutionStore
from backend.tools.execution import ExecutionContext
from backend.tools.permissions import PermissionLevel
from backend.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)


class AutomationWorker:
    """
    Bounded async consumer for scheduled and event-triggered ExecutionRecord tasks.
    Strictly enforces kill-switch checks, SAFE/pre-approved permission gates, and AuditStore logging.
    """

    def __init__(
        self,
        automation_store: AutomationStore,
        execution_store: ExecutionStore,
        queue: asyncio.Queue[ExecutionRecord],
        tool_registry: ToolRegistry,
    ) -> None:
        self.automation_store = automation_store
        self.execution_store = execution_store
        self.queue = queue
        self.tool_registry = tool_registry
        self.orchestrator = ActionOrchestrator(tool_registry=tool_registry)
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[Any] | None = None

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop())
        logger.info("AutomationWorker started.")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._stop_event.set()
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None
        logger.info("AutomationWorker stopped.")

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                record = await self.queue.get()
            except asyncio.CancelledError:
                break
            try:
                await self.process_record(record)
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception(
                    "Unexpected error processing automation execution %s",
                    getattr(record, "automation_id", "unknown"),
                )
            finally:
                try:
                    self.queue.task_done()
                except ValueError:
                    pass

    def _audit_log(
        self,
        event_type: AuditEventType,
        *,
        tool_name: str,
        permission_level: str | None = None,
        confirmation_status: str | None = None,
        execution_status: str | None = None,
        correlation_id: str | None = None,
        error_classification: str | None = None,
    ) -> None:
        audit = getattr(self.tool_registry, "audit", None)
        if audit is not None and hasattr(audit, "log"):
            audit.log(
                event_type,
                tool_name=tool_name,
                permission_level=permission_level,
                confirmation_status=confirmation_status,
                execution_status=execution_status,
                correlation_id=correlation_id,
                error_classification=error_classification,
            )

    def _finish_execution(
        self,
        record: ExecutionRecord,
        status: ExecutionStatus,
        *,
        error_message: str | None = None,
    ) -> ExecutionRecord:
        updated = self.execution_store.update_execution_status(
            record.automation_id,
            record.occurrence_id,
            status,
            error_message=error_message,
        )
        return updated or ExecutionRecord(
            automation_id=record.automation_id,
            occurrence_id=record.occurrence_id,
            status=status,
            started_at=record.started_at,
            error_message=error_message,
        )

    async def process_record(self, record: ExecutionRecord) -> ExecutionRecord:
        correlation_id = f"auto_{record.automation_id}_{record.occurrence_id}"

        if is_killed():
            self._audit_log(
                AuditEventType.SKIPPED,
                tool_name=f"automation:{record.automation_id}",
                execution_status="skipped",
                correlation_id=correlation_id,
                error_classification="kill_switch_active",
            )
            return self._finish_execution(
                record,
                ExecutionStatus.SKIPPED,
                error_message="Skipped: emergency kill switch is active.",
            )

        definition = self.automation_store.get_automation(record.automation_id)
        if definition is None or not definition.enabled:
            self._audit_log(
                AuditEventType.SKIPPED,
                tool_name=f"automation:{record.automation_id}",
                execution_status="skipped",
                correlation_id=correlation_id,
                error_classification="automation_disabled_or_missing",
            )
            return self._finish_execution(
                record,
                ExecutionStatus.SKIPPED,
                error_message="Skipped: automation is missing or disabled.",
            )

        self.execution_store.update_execution_status(
            record.automation_id,
            record.occurrence_id,
            ExecutionStatus.RUNNING,
        )

        raw_steps = (
            definition.workflow_definition.get("steps")
            if isinstance(definition.workflow_definition, dict)
            else None
        )
        if not isinstance(raw_steps, list) or not raw_steps:
            err = "Automation workflow contains no executable steps."
            self._audit_log(
                AuditEventType.FAILED,
                tool_name=f"automation:{record.automation_id}",
                execution_status="failed",
                correlation_id=correlation_id,
                error_classification="invalid_workflow",
            )
            return self._finish_execution(
                record, ExecutionStatus.FAILED, error_message=err
            )

        try:
            steps = [
                ActionStep(
                    step_id=str(s["step_id"]),
                    tool_name=str(s["tool_name"]),
                    arguments=dict(s.get("arguments") or {}),
                    dependencies=list(s.get("dependencies") or []),
                )
                for s in raw_steps
            ]
            plan = ActionPlan(steps=steps)
            self.orchestrator.validate_plan(plan)
        except Exception as exc:
            err = f"Invalid automation workflow: {exc!s}"
            self._audit_log(
                AuditEventType.FAILED,
                tool_name=f"automation:{record.automation_id}",
                execution_status="failed",
                correlation_id=correlation_id,
                error_classification="workflow_validation_error",
            )
            return self._finish_execution(
                record, ExecutionStatus.FAILED, error_message=err
            )

        auth_meta = (
            definition.authorization_metadata
            if isinstance(definition.authorization_metadata, dict)
            else {}
        )
        is_preapproved = bool(auth_meta.get("pre_approved") is True)

        for step in plan.steps:
            tool = self.tool_registry.get_tool(step.tool_name)
            perm = tool.permission
            allowed = perm == PermissionLevel.SAFE or (
                is_preapproved and step.tool_name in SAFE_AUTOMATION_TEMPLATE_ALLOWLIST
            )
            if perm == PermissionLevel.PROHIBITED or not allowed:
                err = (
                    f"Permission denied: automated execution blocked non-SAFE tool "
                    f"'{step.tool_name}' ({perm.value})."
                )
                self._audit_log(
                    AuditEventType.REJECTED,
                    tool_name=step.tool_name,
                    permission_level=perm.value,
                    confirmation_status="blocked_automated_non_safe",
                    execution_status="failed",
                    correlation_id=correlation_id,
                    error_classification="permission_denied",
                )
                return self._finish_execution(
                    record, ExecutionStatus.FAILED, error_message=err
                )

        if is_killed():
            self._audit_log(
                AuditEventType.SKIPPED,
                tool_name=f"automation:{record.automation_id}",
                execution_status="skipped",
                correlation_id=correlation_id,
                error_classification="kill_switch_active",
            )
            return self._finish_execution(
                record,
                ExecutionStatus.SKIPPED,
                error_message="Skipped: emergency kill switch is active.",
            )

        exec_ctx = ExecutionContext(
            tool_call_id=correlation_id,
            is_confirmed=is_preapproved,
            session_id=None,
        )
        try:
            result = await asyncio.to_thread(
                self.orchestrator.execute_plan, exec_ctx, plan
            )
        except Exception as exc:
            err = f"Execution failed: {exc!s}"
            self._audit_log(
                AuditEventType.FAILED,
                tool_name=f"automation:{record.automation_id}",
                execution_status="failed",
                correlation_id=correlation_id,
                error_classification=type(exc).__name__,
            )
            return self._finish_execution(
                record, ExecutionStatus.FAILED, error_message=err
            )

        if isinstance(result, dict) and result.get("status") == "success":
            self._audit_log(
                AuditEventType.SUCCEEDED,
                tool_name=f"automation:{record.automation_id}",
                execution_status="succeeded",
                correlation_id=correlation_id,
            )
            return self._finish_execution(record, ExecutionStatus.COMPLETED)

        step_errors = [
            f"{s.get('tool')}: {s.get('error')}"
            for s in (result.get("steps") or [])
            if isinstance(s, dict) and s.get("error")
        ]
        err_msg = "; ".join(step_errors) or "One or more automation steps failed."
        self._audit_log(
            AuditEventType.FAILED,
            tool_name=f"automation:{record.automation_id}",
            execution_status="failed",
            correlation_id=correlation_id,
            error_classification="step_failure",
        )
        return self._finish_execution(
            record, ExecutionStatus.FAILED, error_message=err_msg
        )
