# P.I.X.I.E. Progress Tracking

This document maintains a high-level overview of completed phases and milestones.

## Completed Work
- **Phase 1**: Voice + AI foundation
  - Established reasoning loop.
  - Text and voice input parsing.
  - Base LLM integration (Groq API).
- **Core Systems**:
  - FastAPI backend setup.
  - `memory.db` SQLite storage.
  - Vanilla JS frontend with basic styling and chat interface.
  - Text-to-speech integration via Web Speech API.
  - `/voice` endpoint optimizations for speech output formatting.

## Current Work
- Setting up Antigravity developer state and workflows. (See `phases/` directory).
- **Phase 9.1**: Action Execution Architecture (Completed).
- **Phase 9.2**: macOS Filesystem Read Tools (Completed).
  - **Tools Introduced**: `list_directory`, `get_file_metadata`, `read_file`, `search_files`.
  - **Constraints**: Confined to `PIXIE_ALLOWED_FS_ROOT`, read-only via `PermissionLevel.SAFE`.
- **Phase 9.3**: Safe Filesystem Write Operations (Completed).
  - **Tools Introduced**: `write_file`, `create_directory`, `move_file`, `delete_file`.
  - **Constraints**: Mandatory `PermissionLevel.CONFIRM_REQUIRED` and bounded by `PIXIE_ALLOWED_FS_ROOT`. Max file size 500KB. Directories cannot be recursively deleted.
- **Phase 9.4**: Calendar / Reminders Typed Action Integrations (Completed).
  - **Tools Introduced**: `list_events`, `create_event`, `update_event`, `delete_event`, `list_reminders`, `create_reminder`, `complete_reminder`, `update_reminder`, `delete_reminder`.
  - **Constraints**: Read tools are `PermissionLevel.SAFE`. Mutating tools are `PermissionLevel.CONFIRM_REQUIRED`. Local macOS interaction is executed via strict internal JXA wrappers, safely isolating the execution context.

## Current Work
- **Phase 9.5**: Secure Multi-Step Action Orchestration (Completed).
  - **Constraints**: Orchestrator provides bounding, sequential DAG-based plans (max 10 steps) strictly forwarding structured typed actions to `ToolRegistry`. No bypass of confirmation, nested execution, implicit rollbacks/retries, or executable state passing.
- **Phase 9.6**: Action Observability / Security Audit (Completed).
- **Phase 9.7**: End-to-End Product Validation (Completed).

## Phase 9.1 — Gmail OAuth2 + Credential Boundary (Completed)
- **Constraints**: Isolated `backend/integrations/gmail/` provider layer. Established OAuth flow, secure credential persistence in `.gmail_token.json` (0o600 permissions), and `gmail.readonly` scope management. No SQLite memory pollution.

## Phase 9.2 — Read Inbox / Messages / Threads (Completed)
- **Tools Introduced**: `read_emails`, `get_email`, `get_email_thread`.
- **Constraints**: Strict bounding on returned emails (max 50) and thread sizes. Implemented a `SafeHTMLParser` to strip raw HTML bodies down to safe text-only strings, preventing prompt injection or arbitrary execution. Tools registered under `PermissionLevel.SAFE` with robust unit test coverage mock-testing the provider boundaries.

## Phase 9.3 — Gmail Search + Attachment Metadata (Completed)
- **Tools Introduced**: `search_emails`.
- **Constraints**: Enforced hard boundary checks on search limit arguments (1-50) and added strict bounding limits (`MAX_MIME_DEPTH=10`, `MAX_ATTACHMENTS=20`) to recursive payload parsing in `EmailParser`. Attachments are identified by `filename` and `attachmentId` to safely extract metadata (`mime_type`, `size`) without downloading raw bytes.

## Phase 9.4 — Email Intelligence (Completed)
- **Tools Introduced**: `summarize_email`, `summarize_thread`, `extract_tasks_from_email`.
- **Constraints**: No raw email passing to the LLM; preprocessing strictly done within backend logic. Added size constraints (`MAX_EMAIL_CHARS=50000`, `MAX_THREAD_CHARS=100000`) and regex sanitization to limit text boundaries. Bounded LLM inference tasks by passing specific system prompts via Groq SDK directly within tools. No side-effects or mutations permitted.

## Phase 9.5 — Email Draft, Reply, and Forward (Completed)
- **Tools Introduced**: `create_email_draft`, `create_reply_draft`, `create_forward_draft`.
- **Constraints**: Added `gmail.compose` scope safely. Leveraged `email.message.EmailMessage` to construct raw MIME strings without injection vulnerabilities. Enforced strict prompt validation for CRLF and metadata sizes. Hard-guarded `users().messages().send` and `users().drafts().send` to ensure ZERO execution capacity. All tools registered under `PermissionLevel.CONFIRM_REQUIRED`.

## Phase 9.6 — Confirmed Email Send (Completed)
- **Tools Introduced**: `send_email`, `send_reply`, `send_forward`.
- **Constraints**: Added `gmail.send` scope safely. Validations for CRLF and limits exactly mirror draft creation. Ensured the actual `users().messages().send` executes. Hard-guarded to NEVER execute without `is_confirmed=True`. Blocked autonomous bypass of `ConfirmationRequiredException`. No side-effects or drafting allowed during send execution.

## Phase 9.7 — Integration Validation & Release Gate (Completed)
- **Status**: GREEN / APPROVED
- **Constraints**: Conducted full system audit and testing (50 new test requirements). All tests verified permissions, confirmation bindings, security models, edge cases, and architectures. 1102 tests passing. Zero core regressions. Phase 9 is closed and frozen.

## Phase 10 — Calendar & Task Management (Completed / Frozen)
- **Phase 10.1 — Calendar & Reminder CRUD**: (Completed)
- **Phase 10.2 — Calendar Read Intelligence**: (Completed)
- **Phase 10.3 — Calendar & Task Audit Privacy / Scrubbing**: (Completed)
- **Phase 10.4 — Calendar & Task Intelligence**: (Completed)
- **Phase 10.5 — Calendar & Task Action Intelligence / Planning**: (Completed)
- **Phase 10.6 — Calendar & Task Execution Integration Audit**: (Completed)
- **Phase 10.7 — Find Free Time**: GREEN / COMPLETE / FROZEN. Implemented deterministic, bounded `FindFreeTimeTool` under `PermissionLevel.SAFE`. Enforced strict ISO8601 timezone validation, interval merging, gap calculation, working-hour bounds, and slot/event limits. Proven strict Memory isolation (zero SQLite memory interaction) and Audit privacy boundary (zero calendar content persisted across all lifecycle and error paths). Full test suite (29 focused tests, 74 Phase 10 tests, 1,161 full backend tests) passing cleanly with exit code 0 on Ruff.
- **Phase 10.8 — Task Prioritisation**: GREEN / COMPLETE / FROZEN. Implemented deterministic, finite priority model (`LOW`, `MEDIUM`, `HIGH`, `URGENT` with `LOW < MEDIUM < HIGH < URGENT`) mapped directly to macOS Reminders native representation. Added typed `SetTaskPriorityTool` under `PermissionLevel.CONFIRM_REQUIRED` and bounded intelligence proposal tool `RecommendTaskPrioritiesTool` under `PermissionLevel.SAFE`. Enforced immutable confirmation arguments, replay prevention, prompt-injection untrusted content treatment, Memory store complete isolation, and metadata-only Audit scrubbing (`TOP_SECRET_TASK_TITLE_108` sentinel verified). 25 focused tests, 99 Phase 10 tests, 1,186 full backend tests passing cleanly with exit code 0 on Ruff.
- **Phase 10.9 — Recurring Tasks / Events**: GREEN / COMPLETE / FROZEN. Implemented bounded recurrence (`DAILY`, `WEEKLY`, `MONTHLY`) for macOS Reminders via iCal RRULE strings (`RRULE:FREQ=DAILY;INTERVAL=1` etc.). Added `RecurrenceFrequency` enum, `validate_recurrence` helper, `RECURRENCE_TO_RRULE` constant, and new `SetReminderRecurrenceTool` under `PermissionLevel.CONFIRM_REQUIRED`. Extended `CreateReminderTool` and `UpdateReminderTool` with optional `recurrence` field (requires `due_iso`). Added structured sentinel error pass-through in `_run_jxa` for `recurrence_requires_due_date`. Enforced confirmation architecture, Memory isolation, and metadata-only Audit scrubbing (`TOP_SECRET_RECURRING_TASK_109` sentinel verified). 28 focused tests, 1,214 full backend tests passing cleanly with exit code 0 on Ruff.

**MASTER PHASE 10 — CALENDAR & TASK MANAGEMENT: COMPLETE / FROZEN**
All five planned task operations now implemented: Create ✓  Complete ✓  Reschedule ✓  Prioritise ✓  Recurring ✓

## Phase 11 — Automation & Workflow Engine
- [x] **11.1 Automation Definition & Persistence**: Data structures, JSON schemas, manager API.
- [x] **11.2 Execution State & Idempotency Store**: DB table for ExecutionRecords preventing duplicate runs.
- [x] **11.3 Time-Based Trigger Evaluator**: Deterministic trigger evaluation and occurrence derivation.
- [x] **11.4 Trigger Event Publisher**: In-memory asyncio queue for due triggers.
- [ ] **11.5 Background Scheduler/Worker Shell**: Core event loop shell (No Orchestrator yet).
- [ ] **11.6 Workflow Orchestrator Integration**: Safe instantiation of P.I.X.I.E. tools from background.
- [ ] **11.7 Error Handling & Retries**: Marking terminal/failure states in ExecutionStore.
- [ ] **11.8 Start/Stop Application Lifecycle**: Wiring scheduler to FastAPI lifespan.

- **Phase 11.1 — Automation Definition & Persistence**: GREEN / COMPLETE / FROZEN. Implemented `automations.db` schema storing definitions with JSON encoded payloads for structural rigidity. Added `AutomationDefinition`, `TriggerDefinition`, `TriggerType` models. `AutomationStore` persists configurations across restarts. Built `AutomationManager` to strictly validate payload schema (DAG plans must contain valid tools, max length 10), checking the existing `ActionOrchestrator` limits. Verified memory privacy boundary (zero records stored in `memory.db`), bounds limit enforcement (max 50,000 bytes definition size limit), and test regression isolation. Tests passing cleanly with 100% confirmation on ruff lints and backend logic. Playwright test failure identified as strictly environment-based Sandbox issue.
- **Phase 11.2 — Trigger & Scheduler Engine (Execution State & Idempotency Store)**: GREEN / COMPLETE / FROZEN. Extended automation models with `ExecutionStatus` and `ExecutionRecord`. Implemented `ExecutionStore` with isolated SQLite storage (`automation_executions.db`). Defined composite primary key (`automation_id`, `occurrence_id`) constraint for mathematical guarantee of idempotency. Achieved robust regression test coverage (Ruff pass, pytest 100% pass on Phase 11.2 tests).
- **Phase 11.3 — Time-Based Trigger Evaluator**: GREEN / COMPLETE / FROZEN. Implemented deterministic trigger evaluation and occurrence derivation.
- **Phase 11.4 — Scheduler Lifecycle & Background Evaluation**: GREEN / COMPLETE / FROZEN. TriggerScheduler properly isolates memory, handles DB errors safely, and uses asyncio task loop properly. Verified with all tests passing cleanly.
