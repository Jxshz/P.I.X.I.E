---
name: pixie-agent
description: Guidelines for working with the P.I.X.I.E. backend agent core.
---
# P.I.X.I.E. Agent Guidelines

- **Core**: The reasoning engine is powered by Groq and orchestrated via FastAPI in `backend/agent/`.
- **Memory**: Uses a local SQLite `memory.db` for state retention.
- **Tools**: Tools are dynamically discovered plugins.
- **Modifications**: Do not rewrite existing abstract systems without explicit instructions.
