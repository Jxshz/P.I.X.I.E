# P.I.X.I.E. Error Log

This document tracks unresolved problems, known failures, architectural risks, and potential pitfalls for the P.I.X.I.E. project.

## Known Issues and Architectural Risks

1. **TTS Cross-Browser Compatibility**: Relying on `window.speechSynthesis` may have inconsistent behavior across different browsers and devices (especially on iOS web views).
2. **Missing E2E Tests**: The project heavily relies on DOM manipulation in Vanilla JS but currently lacks browser testing (e.g., Playwright) to catch frontend regressions.
3. **Session Persistence**: SQLite `memory.db` may face concurrency locks if the backend scales to multiple concurrent connections without careful connection pooling.
4. **Prompt Injection**: LLM queries sent to Groq need robust sanitization, as the agent is intended to interact with the local filesystem and system automation in the future.
