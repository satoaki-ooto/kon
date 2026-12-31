# Spec Delta

## Purpose

Defines bounded session handoff behavior: generating the opening prompt from the current compacted conversation view with calibrated output-budget clamping, validating completion before mutating sessions or links, confirming destination persistence before publishing the source forward link, switching the active session only after both saves succeed, and rolling back unconfirmed in-memory forward links on persistence failure.

## MODIFIED Requirements

### Requirement: Handoff clamps output max_tokens against the calibrated request input
Session handoff SHALL compute `max_tokens` using the shared calibrated request-budget calculation against the source session's active entries, compacted view, system prompt, active tool budget, and the exact rendered `HANDOFF_PROMPT_TEMPLATE` including the user's query, with the 256-token margin reserved separately, while preserving `max_tokens=None` for unknown or exhausted budgets and passing the active tool definitions on the first stream call without a tool-choice override.

#### Scenario: Long query with a constrained context window tightens max_tokens
- **WHEN** handoff runs with a long query on a constrained context window that leaves positive remaining room
- **THEN** the provider stream call receives `max_tokens` tightened for the exact rendered `HANDOFF_PROMPT_TEMPLATE` including the query so `input_estimate + max_tokens + 256 <= context_window`

#### Scenario: Active tools are budgeted while Phase 1 handoff stream keeps tools disabled
- **WHEN** the runtime has active tools configured and runs handoff
- **THEN** the request-budget calculation accounts for the active tool definitions while the provider stream call passes those same definitions on its first attempt and disables tools only for the single permitted tool-free retry

#### Scenario: Unknown or exhausted context window preserves None max_tokens
- **WHEN** handoff runs with an unknown context window (`None`) or an exhausted window where `input_estimate + 256 >= context_window`
- **THEN** the provider stream call receives `max_tokens=None`

### Requirement: Handoff validates the complete prompt before creating a destination or modifying links
Session handoff SHALL validate the complete generated prompt (requiring `StopReason.STOP` with non-whitespace text after at most one permitted tool-free retry) before creating a destination session or modifying any links, SHALL close every opened stream, and SHALL propagate cancellation.

#### Scenario: Incomplete generation, blank output, or stream error rejects before any session or link changes
- **WHEN** handoff prompt generation fails with a non-`STOP` stop reason, an effective `TOOL_USE` outcome (tool events followed by `STOP`) with no permitted retry remaining, missing `StreamDone`, blank/whitespace-only text, or `StreamError`
- **THEN** handoff closes the opened stream, raises `RuntimeError`, creates no destination session, appends no forward link to the source session, keeps the source session active, and does not reset or prefill the UI

#### Scenario: Cancellation during generation closes stream and leaves source unchanged
- **WHEN** `asyncio.CancelledError` cancels handoff prompt generation in flight
- **THEN** the opened stream is closed, `asyncio.CancelledError` propagates to the caller, no destination session is created, and the source session and its links remain unchanged
