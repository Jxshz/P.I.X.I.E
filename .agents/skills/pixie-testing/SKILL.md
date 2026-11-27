---
name: pixie-testing
description: Guidelines for the P.I.X.I.E. testing suite.
---
# P.I.X.I.E. Testing Guidelines

- **Backend**: Uses `pytest` located in `tests/`.
- **Workflow**: IMPLEMENT → LINT → TYPE CHECK → UNIT TEST → BROWSER TEST (when appropriate) → AI DEBUGGING ONLY FOR FAILURES.
- **Verification**: Run `pytest tests/` after modifying backend logic.
