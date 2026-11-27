# P.I.X.I.E. Architecture

## System Architecture
P.I.X.I.E. follows a highly modular, decoupled client-server model to separate the frontend interface (voice/UI) from the backend reasoning core and execution layer.
- **Frontend**: Handles user interactions, voice processing, and UI presentation.
- **Backend**: Python-based central intelligence, orchestrating reasoning, memory, tools, and integrations.

## Agent Architecture
The agent core acts as the "brain".
1. **Understand Intent**: Parses and contextualizes natural language queries.
2. **Plan**: Deconstructs requests into logical execution steps.
3. **Select Tools**: Dynamically maps required capabilities to the tool registry.
4. **Execution & Verification**: Executes actions and observes outputs to ensure goal completion.

## Frontend/Backend Communication
Communication will be handled via asynchronous REST/WebSocket APIs, ensuring that long-running tasks (e.g., web research, file operations) do not block the user interface. Structured JSON payloads will transport intents, status updates, and agent responses.

## Future Tool System
Tools will be implemented as modular plugins with standard interfaces (e.g., `execute()`, `validate()`, `describe()`). The agent will have access to a Tool Registry that exposes descriptions and parameters for dynamic discovery.

## Permission Layer
A rigid permission middleware will sit between the Agent Core and the Tool System. Before any tool executes, the permission layer intercepts the call to verify if the tool requires explicit user confirmation.

## Memory Layer
- **Short-term Memory**: Manages the context window of the current conversation.
- **Persistent/Long-term Memory**: A local vector database (or similar persistence layer) to recall past facts, user preferences, and workflow history.

## Integrations
Integrations (e.g., Gmail) will reside in their own isolated modules using official SDKs and OAuth2, completely abstracted from the reasoning core.
For Phase 9.4 specifically, macOS native Calendar and Reminders integrations are explicitly permitted using local macOS integration mechanisms (e.g., EventKit or internal strict JXA wrappers). These wrappers must remain tightly bound internal implementation details of typed tools and must not expose arbitrary script execution to the Agent Core.

## Future iPhone Architecture
The iPhone companion will act as a lightweight client interacting securely with the macOS backend (or a cloud-hosted variant) via encrypted WebSockets or push notifications. Processing will primarily remain on the main system to preserve battery and leverage desktop capabilities.

## Multi-Step Orchestration (Phase 9.5)
P.I.X.I.E. supports a bounded sequential DAG-based `ActionPlan` containing up to 10 typed steps.
- **Orchestration Boundaries**: The orchestrator is strictly a coordinator. It must forward all execution to the `ToolRegistry` and cannot bypass permission checks, execute arbitrary JXA/AppleScript, load dynamic modules, or write to the SQLite memory.
- **Confirmation Model**: Plans do not provide blanket authorization. Every mutation step within a plan is evaluated independently and must pass through `PermissionLevel.CONFIRM_REQUIRED`. A SAFE read does not implicitly authorize a subsequent mutation.
- **Data Flow**: Step outputs flow between steps purely as structured data (strings, arrays, objects). They must never be executed via `eval()`, `exec()`, or as arbitrary shell/JXA commands.
- **Failure & Lifecycle**: The orchestrator enforces strict partial-failure semantics. If a step fails, its dependents are skipped. There are no automatic retries, no automatic rollbacks, and no recursive/nested plans.
- **Execution States**: Supported states include PENDING, RUNNING, WAITING_CONFIRMATION, SUCCESS, FAILED, SKIPPED, CANCELLED, and TIMED_OUT.
