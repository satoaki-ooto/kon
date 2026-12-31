# stream-completion Specification

## Purpose

Enforces strict terminal completion validation and guaranteed stream cleanup for non-interactive LLM text generation in compaction summarization and handoff prompt creation, protecting session history from partial or failed responses.

## Requirements

### Requirement: Strict terminal completion validation
The system SHALL accept a compaction summary or handoff prompt stream only when it ends with `StreamDone(stop_reason=StopReason.STOP)` and produces non-whitespace text without tool-call events. A stream emitting `ToolCallStart`/`ToolCallDelta` then `STOP` is an effective `TOOL_USE`. A first outcome of `TOOL_USE` (including effective `TOOL_USE`) or blank `STOP` SHALL receive at most one tool-free retry when active tools were sent; all other outcomes and a failed retry SHALL raise `RuntimeError`.

#### Scenario: Successful summary completion
- **WHEN** compaction summary generation receives one or more `TextPart` events, no `ToolCallStart` or `ToolCallDelta` events, and then `StreamDone(stop_reason=StopReason.STOP)` with non-whitespace text
- **THEN** the generator returns the concatenated text

#### Scenario: Successful handoff completion
- **WHEN** handoff prompt generation receives one or more `TextPart` events, no `ToolCallStart` or `ToolCallDelta` events, and then `StreamDone(stop_reason=StopReason.STOP)` with non-whitespace text
- **THEN** the generator returns the concatenated text with leading and trailing whitespace stripped

#### Scenario: Non-STOP terminal stop reason rejected
- **WHEN** compaction summary or handoff prompt generation receives `StreamDone` with a non-`STOP` reason (`LENGTH`, `ERROR`, `TOOL_USE`, `INTERRUPTED`, or `STEER`), even after emitting `TextPart` or tool-call events, on a tool-free request or on the single permitted retry
- **THEN** the generator raises `RuntimeError` without issuing another request

#### Scenario: Missing terminal completion event rejected
- **WHEN** compaction summary or handoff prompt generation exhausts the stream without receiving a `StreamDone` event
- **THEN** the generator raises `RuntimeError`

#### Scenario: Stream error event rejected
- **WHEN** compaction summary or handoff prompt generation receives a `StreamError` event
- **THEN** the generator raises `RuntimeError` containing the stream error details

#### Scenario: Blank or whitespace-only response rejected
- **WHEN** compaction summary or handoff prompt generation receives `StreamDone(stop_reason=StopReason.STOP)` with no text or only whitespace text on a tool-free request or on the single permitted retry
- **THEN** the generator raises `RuntimeError` without issuing another request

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

### Requirement: Bounded tool-free retry for retryable completion outcomes
When a summary or handoff generation request sends active tool definitions and its first stream ends with `StopReason.TOOL_USE`, effective `TOOL_USE` (tool-call events followed by `STOP`), or blank `STOP`, the system SHALL close the first stream before retrying exactly once with the same messages, system prompt, and `max_tokens` but `tools=None`; requested tools SHALL never execute, and only a retry ending in `StopReason.STOP` with non-whitespace text and no tool-call events SHALL be accepted.

#### Scenario: Tool-use first attempt retries once without tools
- **WHEN** generation with active tools receives `StreamDone(stop_reason=StopReason.TOOL_USE)` after optional `TextPart` preamble text
- **THEN** the first stream is closed before the second provider request, the retry sends identical messages, system prompt, and `max_tokens` with `tools=None` and no tool-choice override, the preamble text is discarded, and the requested tools never execute

#### Scenario: Tool events followed by STOP retry once without tools
- **WHEN** generation with active tools emits `ToolCallStart` or `ToolCallDelta` events and then receives `StreamDone(stop_reason=StopReason.STOP)`, with or without preceding `TextPart` text
- **THEN** the outcome is treated as an effective `TOOL_USE`: the first stream is closed before exactly one retry with `tools=None` and otherwise identical inputs, the preamble text is discarded, and requested tools never execute

#### Scenario: Tool events followed by STOP fail when no retry remains
- **WHEN** generation emits `ToolCallStart` or `ToolCallDelta` events followed by `StreamDone(stop_reason=StopReason.STOP)` on a request without active tools or on the single permitted retry
- **THEN** the generator raises `RuntimeError`, the opened stream is closed, and no further request is issued

#### Scenario: Blank-stop first attempt retries once without tools
- **WHEN** generation with active tools receives `StreamDone(stop_reason=StopReason.STOP)` with empty or whitespace-only text
- **THEN** the first stream is closed before exactly one retry with `tools=None` and otherwise identical inputs

#### Scenario: Retryable outcome without active tools is not retried
- **WHEN** generation with no active tools (`tools` empty or `None`) receives `TOOL_USE`, effective `TOOL_USE` (tool events followed by `STOP`), or blank `STOP`
- **THEN** the generator raises `RuntimeError` after exactly one provider request

#### Scenario: Non-retryable outcome is never retried
- **WHEN** generation receives `LENGTH`, `ERROR`, `INTERRUPTED`, `STEER`, a `StreamError`, or no `StreamDone`, with or without active tools
- **THEN** the generator raises `RuntimeError` after exactly one provider request

#### Scenario: Retry ending in a retryable or invalid outcome fails without another request
- **WHEN** the single permitted retry ends with `TOOL_USE`, effective `TOOL_USE`, blank `STOP`, `LENGTH`, `ERROR`, a `StreamError`, or no `StreamDone`
- **THEN** the generator raises `RuntimeError`, both streams are closed, and no third request is issued

#### Scenario: Successful retry returns only the retried text
- **WHEN** the single permitted retry ends with `StreamDone(stop_reason=StopReason.STOP)`, non-whitespace text, and no tool-call events
- **THEN** the generator returns the retried text with existing summary concatenation and handoff trimming preserved, and all first-attempt output is discarded

#### Scenario: Cancellation during generation is not retried
- **WHEN** `asyncio.CancelledError` interrupts either the first stream or the permitted retry
- **THEN** the opened stream is closed, `asyncio.CancelledError` propagates to the caller, and no further request is issued

#### Scenario: User interrupt suppresses or discards the automatic compaction retry
- **WHEN** automatic compaction's user interrupt is set before or during the permitted retry
- **THEN** every opened stream is closed, no further request is issued, the retried text is not returned, compaction reports aborted, history is unchanged, and the agent run ends with `StopReason.INTERRUPTED`

#### Scenario: Provider retirement suppresses the retry
- **WHEN** the provider was retired before the permitted retry is issued
- **THEN** every opened stream is closed, no retry request is issued, compaction reports aborted or handoff raises `RuntimeError`, history and links are unchanged, and the agent run's stop reason is not changed to `INTERRUPTED`
