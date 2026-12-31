# Proposal

## Why

Issue #53 completes C3a of #39. Both compaction paths still send every active message and save a null boundary. A failed append can also leave a compaction visible in memory and pending for the next save. A successful summary should replace precisely the history it covered.

## What Changes

- Prepare one shared request from the active view, using full-view calibration and the existing whole-turn selection. Charge only the prefix, overhead and exact instruction.
- Reject a changed session or active leaf before saving. Validate one response and confirm the summary and planned boundary together. Preserve retained turns exactly once on reload.
- Close the automatic compaction phase exactly once. Report save failure as aborted and confirmation as successful before attempting continuation. Keep pause, manual behavior and the small-window guard.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `session-compaction` — select, summarize and publish one partition across both entry points, with distinct failure outcomes.
- `session-append-persistence` — isolate unconfirmed compaction operations from active history and future saves while preserving ordinary append semantics.

## Impact

- `src/kon/core/compaction.py`, `src/kon/loop.py`, `src/kon/runtime.py`, `src/kon/events.py` (optional summary on the end event) and `src/kon/session.py`.
- Offline provider, reload, fault injection and window regressions in `tests/test_compaction_preparation.py`, `tests/test_compaction.py`, `tests/test_session_persistence.py` and `tests/test_context_window_override.py`.
- Existing configuration, session schema and provider interfaces remain compatible.

## Out of Scope

No UI changes, new selector, split turns, automatic re-budgeting, repeated compression attempts, storage recovery (#77), Phase 2 tools or retries, prefix cache changes, handoff (#47) or cross-session continuity suite (#69).
