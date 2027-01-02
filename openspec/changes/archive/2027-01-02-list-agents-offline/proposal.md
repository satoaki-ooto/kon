## Why

Issue #108 gives users and scripts an offline way to discover configured agents before starting a session.

## What Changes

- Add `kon agent list` and `kon agent list --json` using the user-wide definition loader from #107.
- Define ordering, the JSON projection, and safe failure behavior.
- Add CLI regressions and reusable offline fixtures for Phase 1.2.

Agent schemas, selected-agent details, connection checks, startup semantics, configuration migration, and recovery of malformed definitions are outside this change.

## Capabilities

### New Capabilities

- `agent-inspection`: List user-wide agent names and descriptions offline.

### Modified Capabilities

- `agent-definitions`: Resolve list and named lookup to `get_config_dir()` when absolute, silently falling back to `~/.config/kon` when relative so working-directory-local configuration cannot shadow user-wide agents.

## Impact

The CLI entry point and CLI tests change. Delivery targets `feat/agent-harness-phase-1` and closes #108.
