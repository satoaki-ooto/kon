## Why

Phase 1 of Agent Harness needs a read-only way to inspect user-wide agent definitions before launch. Issue #107 supplies the validated configuration data for the later inventory and inspection commands.

## What Changes

- Enumerate definitions from the user configuration root or load a single definition by its filename-derived name.
- Validate every requested definition before returning results. Preserve declared provider names and prompt references for later consumers.
- Report invalid definitions with the affected file and, for schema errors, the field.

CLI dispatch and rendering, provider lookup and authentication, prompt loading, runtime tool selection, startup, and sessions are outside this change.

## Capabilities

### New Capabilities

- `agent-definitions` — Discover and validate user-wide agent definitions offline.

### Modified Capabilities

None.

## Impact

Add the loader in `src/kon/agent_definitions.py` and regression tests in `tests/test_agent_definitions.py`. Reuse `get_config_dir()`; keep `get_agents_dir()` available for its existing `~/.agents` callers. Issue #107 has no implementation prerequisites and can proceed alongside named provider definitions (#109).
