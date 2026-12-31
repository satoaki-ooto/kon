# stream-completion Specification

## Purpose

Enforces strict terminal completion validation and guaranteed stream cleanup for non-interactive LLM text generation in compaction summarization and handoff prompt creation, protecting session history from partial or failed responses.

## Requirements

### Requirement: Strict terminal completion validation
The system SHALL accept a compaction summary or handoff prompt stream only when it ends with `StreamDone(stop_reason=StopReason.STOP)` and produces non-whitespace text, and SHALL raise `RuntimeError` for any other final outcome.

#### Scenario: Successful summary completion
- **WHEN** compaction summary generation receives one or more `TextPart` events followed by `StreamDone(stop_reason=StopReason.STOP)` with non-whitespace text
- **THEN** the generator returns the concatenated text

#### Scenario: Successful handoff completion
- **WHEN** handoff prompt generation receives one or more `TextPart` events followed by `StreamDone(stop_reason=StopReason.STOP)` with non-whitespace text
- **THEN** the generator returns the concatenated text with leading and trailing whitespace stripped

#### Scenario: One fallback after a tool-enabled request
- **WHEN** the first request includes active tools and returns `TOOL_USE` (with or without a preamble) or whitespace-only `STOP`
- **THEN** discard all output, await stream closure, and retry once with identical messages, system prompt, and output cap with `tools=None`
- **AND** neither attempt forces tool choice or executes tools, and the instruction requests plain text only and prohibits tool use
- **AND** no other result or tool-free request permits a retry

#### Scenario: Non-STOP terminal stop reason rejected
- **WHEN** compaction summary or handoff prompt generation receives a final `StreamDone` with a non-`STOP` reason (`LENGTH`, `ERROR`, `TOOL_USE`, `INTERRUPTED`, or `STEER`), even after emitting `TextPart` text
- **THEN** the generator raises `RuntimeError`

#### Scenario: Missing terminal completion event rejected
- **WHEN** compaction summary or handoff prompt generation exhausts the stream without receiving a `StreamDone` event
- **THEN** the generator raises `RuntimeError`

#### Scenario: Stream error event rejected
- **WHEN** compaction summary or handoff prompt generation receives a `StreamError` event
- **THEN** the generator raises `RuntimeError` containing the stream error details

#### Scenario: Blank or whitespace-only response rejected
- **WHEN** compaction summary or handoff prompt generation receives a final `StreamDone(stop_reason=StopReason.STOP)` with no text or only whitespace text
- **THEN** the generator raises `RuntimeError`

### Requirement: Guaranteed stream cleanup and cancellation propagation
The system SHALL close each opened stream in a `finally` block on success, failure, early exit, and cancellation, while preserving `asyncio.CancelledError` propagation.

#### Scenario: Stream closed on successful completion
- **WHEN** compaction summary or handoff prompt generation completes with `StreamDone(stop_reason=StopReason.STOP)` and non-whitespace text
- **THEN** the opened stream is closed (`stream.aclose()` is awaited in `finally`)

#### Scenario: Stream closed on rejected response
- **WHEN** compaction summary or handoff prompt generation fails due to a non-`STOP` reason, missing completion, `StreamError`, or blank text
- **THEN** the opened stream is closed (`stream.aclose()` is awaited in `finally`) before the error propagates

#### Scenario: Stream closed and cancellation propagated
- **WHEN** `asyncio.CancelledError` is raised while iterating a compaction summary or handoff prompt stream
- **THEN** the opened stream is closed (`stream.aclose()` is awaited in `finally`) and `asyncio.CancelledError` propagates to the caller

### Requirement: Caller session integrity on incomplete generation
Callers of compaction summary and handoff prompt generation SHALL leave session history and active session links unmodified when generation fails.

#### Scenario: Automatic compaction aborts without mutating session
- **WHEN** automatic compaction triggers and summary generation fails with an incomplete or error response
- **THEN** automatic compaction emits `CompactionEndEvent` with `aborted=True` and appends neither a `CompactionEntry` nor a continuation `UserMessage` to the session

#### Scenario: Manual compaction fails without mutating session
- **WHEN** manual compaction runs and summary generation fails with an incomplete or error response
- **THEN** manual compaction raises `RuntimeError` and leaves existing session entries unchanged

#### Scenario: Handoff fails without creating links or a new session
- **WHEN** handoff runs and handoff prompt generation fails with an incomplete or error response
- **THEN** handoff raises `RuntimeError`, keeps the original session active and unmodified, and creates no new session or handoff link entries
