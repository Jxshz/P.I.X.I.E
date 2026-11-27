# Phase 2 — Controlled macOS tools

## Objective
Implement foundational system control capabilities (file management, system queries) with strict permissions.

## Current Baseline
Filesystem read tools (`ListDirectoryTool`, `GetFileMetadataTool`, `ReadFileTool`, `SearchFilesTool`) have been drafted in `backend/tools/filesystem_read.py` but remain untracked. Tests are failing due to a syntax error (`wimport os`).

## Why This Phase
This is the explicitly defined Phase 2 in `ROADMAP.md` and aligns with the uncommitted, untracked work already present in the repository.

## Scope

### In Scope
- Finalizing the filesystem read tools (`ListDirectoryTool`, `GetFileMetadataTool`, `ReadFileTool`, `SearchFilesTool`).
- Integrating the tools into the Tool Registry.
- Fixing test syntax errors and passing the test suite.

### Out of Scope
- Implementing write/modify capabilities.
- UI or Frontend changes.

## Architecture Impact
Extends the backend `ToolRegistry` with new tool subclasses.

## Frontend Impact
None.

## Backend Impact
Adds `backend/tools/filesystem_read.py` and registers them in `backend/tools/__init__.py`.

## Agent / AI Impact
Equips the Groq LLM agent with the ability to read local workspace files.

## Memory Impact
None.

## Voice Impact
None.

## Testing Strategy
- Fix the `wimport os` typo in `test_phase86_memory_ux_contract.py`.
- Run the full pytest suite (`pytest tests/`) to ensure the new filesystem read tests pass.

## Acceptance Criteria
- All 4 read tools are registered.
- Path traversal outside the allowed root is blocked.
- All tests pass.

## Risks
- Path traversal vulnerabilities if `resolve_and_validate_path` is bypassed.
- Out of memory errors if `ReadFileTool` reads massive files.

## Rollback / Recovery
Use `git checkout` to discard changes and remove untracked files.

## Required Documentation Updates
Update `PROGRESS.md` when the phase is completed.
