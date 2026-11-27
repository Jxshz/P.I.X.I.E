# Agent Context Control

To preserve efficiency and prevent hallucinations, you must follow these context control guidelines:

1. **READ ARCHITECTURE**: Read `docs/ARCHITECTURE.md` to understand the system.
2. **READ ROADMAP**: Read `docs/ROADMAP.md` to understand the project trajectory.
3. **CURRENT PHASE ONLY**: Read only the current phase markdown file in `phases/`.
4. **RELEVANT FILES ONLY**: Inspect only relevant source files based on the task.
5. **NO BLOAT**: Do not load the entire repository unnecessarily.
6. **IGNORE GENERATED**: Do not read generated files, `node_modules`, or Python dependencies unless specifically required.
7. **FOCUSED MODIFICATIONS**: Do not modify unrelated files.
8. **LOCAL TOOLS FIRST**: Use local tools (like `grep_search`, `list_dir`) to diagnose routine problems before asking an LLM for complex inferences.
9. **UPDATE PROGRESS**: Update `docs/PROGRESS.md` after completing work.
10. **RECORD DECISIONS**: Record important architectural decisions in `docs/DECISIONS.md`.
11. **RECORD ERRORS**: Record unresolved errors and architectural risks in `docs/ERRORS.md`.
12. **FRESH CONTEXT**: Start a fresh context when a phase is complete to avoid context bloat.
