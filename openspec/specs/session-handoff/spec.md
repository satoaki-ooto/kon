# session-handoff Specification

## Purpose

Defines bounded session handoff behavior: generating the opening prompt from the current compacted conversation view with calibrated output-budget clamping, validating completion before mutating sessions or links, confirming destination persistence before publishing the source forward link, switching the active session only after both saves succeed, and rolling back unconfirmed in-memory forward links on persistence failure.

## Requirements

### Requirement: Handoff prepares its request from the entire compacted conversation view
Session handoff SHALL prepare the LLM request from the source session's entire current compacted conversation view (`Session.messages`), including any retained suffix, followed by the formatted handoff prompt containing the user's trimmed goal, and SHALL NOT resend discarded pre-compaction raw history.

#### Scenario: Handoff after two compactions sends latest summary pair once and excludes discarded raw text
- **WHEN** a session completes two compactions with messages before, between, and after them and runs handoff with a user goal
- **THEN** the provider receives the latest compaction's synthetic summary pair exactly once, followed by every visible message after the latest compaction in order and the formatted handoff prompt for the goal, and excludes all discarded pre-compaction raw text and superseded earlier summaries

#### Scenario: Handoff on an uncompacted session sends active-branch messages in order
- **WHEN** an uncompacted session runs handoff with a user goal
- **THEN** the provider receives all active-branch messages in order followed by the formatted handoff prompt for the goal

#### Scenario: Handoff includes any retained suffix present in the compacted view
- **WHEN** the source session's compacted view contains a summary pair followed by retained and new messages
- **THEN** handoff sends the entire compacted view in order without dropping or truncating any retained suffix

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

### Requirement: Handoff confirms destination save before publishing forward link and switches only after both saves succeed
Session handoff SHALL prepare the destination session with its `handoff_backlink` and confirm the destination save before publishing `handoff_forward_link` from the source session, and SHALL switch the runtime and agent to the destination session and return success (allowing the UI to reset and prefill the prompt) only after both saves succeed.

#### Scenario: Successful handoff persists destination then source link, switches active session, and prefills UI
- **WHEN** handoff prompt generation and both destination and source saves succeed
- **THEN** the destination session with `handoff_backlink` is persisted before the source session publishes `handoff_forward_link`, the runtime and agent switch to the destination session, the command returns success, and the UI resets to the destination session and prefills the input box with the generated prompt

### Requirement: Persistence failures keep source active and leave no unintended forward link
When a persistence error occurs during handoff, the system SHALL stop, surface the error, keep the original source session active, refrain from reporting success or resetting/prefilling the UI, never rewrite confirmed history to compensate, and ensure no unconfirmed in-memory forward link remains in the source session that a later successful source save could publish accidentally.

#### Scenario: Destination save failure leaves source session untouched and active
- **WHEN** confirming persistence of the new destination session raises an error
- **THEN** handoff surfaces the error, does not mutate or persist a `handoff_forward_link` on the source session, keeps the source session active on runtime and agent, and does not reset or prefill the UI

#### Scenario: Source forward-link save failure on a flushed session rolls back in-memory link without rewriting history
- **WHEN** the destination save succeeds and persisting `handoff_forward_link` on an already-flushed source session raises a persistence error
- **THEN** handoff surfaces the error, keeps the source session active on runtime and agent, does not reset or prefill the UI, preserves confirmed source bytes on disk without rewriting (while the already-written destination file may remain on disk), and removes the unconfirmed `handoff_forward_link` from source in-memory state so a subsequent successful source save does not publish any forward link

#### Scenario: Source forward-link save failure on an unflushed session rolls back only the forward link
- **WHEN** the destination save succeeds and persisting `handoff_forward_link` on an unflushed source session raises a persistence error
- **THEN** handoff surfaces the error, keeps the source session active with its prior in-memory entries and leaf intact, removes the unconfirmed `handoff_forward_link` from memory, and a subsequent successful source save persists the prior entries and new messages with no unintended forward link
