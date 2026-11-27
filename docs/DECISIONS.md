# P.I.X.I.E. Decision Log

This document records important architectural and design decisions for the P.I.X.I.E. project, along with the reasoning behind them.

## Active Decisions

### 1. Frontend Framework
- **Decision**: Use Vanilla JS, HTML, and CSS.
- **Reasoning**: To keep the interface lightweight, fast, and minimize dependencies. 
- **Consequence**: Avoid installing large SPA frameworks like React or Vue. 

### 2. Backend Language & Framework
- **Decision**: Python and FastAPI.
- **Reasoning**: Python is the standard for AI and data processing. FastAPI provides high performance, async support, and automatic API documentation.

### 3. LLM Integration
- **Decision**: Groq.
- **Reasoning**: Offers extremely fast inference speeds, which is critical for a responsive, real-time voice assistant experience.

### 4. Text-to-Speech (TTS)
- **Decision**: Browser native `window.speechSynthesis`.
- **Reasoning**: Offloads processing to the client without requiring an external API key or backend TTS model overhead.

### 5. Phase 9.2 Filesystem Safety Boundaries
- **Decision**: Restrict all filesystem read operations to a `PIXIE_ALLOWED_FS_ROOT` environment variable with strict path traversal checking. Disallow reads to specific sensitive filenames (e.g. `.env`, `.git`).
- **Reasoning**: Ensures the AI acts only within authorized directories, mitigating the risk of exfiltrating system or credential data.

### 6. Phase 9.3 Filesystem Write Operations
- **Decision**: All write operations (create, move, write, delete) MUST require user confirmation (`PermissionLevel.CONFIRM_REQUIRED`). Delete operations cannot recursively remove directories. Write size is capped at 500KB.
- **Reasoning**: Prevents the agent from unilaterally destroying or overwriting code/data without human oversight. Size caps prevent unbounded resource consumption.

### 7. Phase 9.5 Secure Multi-Step Orchestration
- **Decision**: Orchestration is limited to a sequential DAG-based `ActionPlan` of up to 10 typed steps. Orchestration cannot bypass the `ToolRegistry` or `PermissionLevel.CONFIRM_REQUIRED` checks. Blanket confirmations, nested plans, recursive orchestration, and automatic rollbacks or retries are strictly prohibited.
- **Reasoning**: Ensures multi-step actions remain safely bounded, explicitly requiring human approval for every state-mutating step individually, preventing "runaway" execution sequences or unintended arbitrary side effects.
