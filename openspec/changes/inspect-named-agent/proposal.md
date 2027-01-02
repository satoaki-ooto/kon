## Why

Issue #110 lets users and external callers inspect a selected agent's declared capabilities and named connection before launch.

## What Changes

- Add offline text and JSON output for `kon agent get <name>`.
- Load the selected user-wide agent and validate its named connection before emitting the response.
- Preserve named connection identity and report failures with safe diagnostics and empty stdout.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `agent-inspection` gains selected-agent inspection.

## Impact

- CLI dispatch and output in `src/kon/cli.py` and regression coverage in `tests/test_agent_cli.py`.
- Builds on #107 through #109 at `a108325`. Delivery targets `feat/agent-harness-phase-1` and closes #110. #103 remains open for integration verification.
- Schema changes, provider implementations, prompt reading and composition (#104), launch behavior, effective runtime permissions, session persistence, TUI changes, and migration are outside this change.
