# compaction-and-handoff Specification

## Purpose

Defines how kon compresses long session contexts and produces handoff prompts. Covers iterative compaction that operates on the current compacted view rather than raw history, `UserMessage`-boundary retention of recent turns governed by `[compaction] keep_recent_tokens`, input-aware output token clamping for summarization and handoff, strict `StopReason.STOP` completion validation, and guaranteed stream cleanup for both automatic/manual compaction and `/handoff`.

## Requirements

### Requirement: Recent context retention configuration
The configuration schema SHALL support `[compaction] keep_recent_tokens` with a default value of `20000`, accepting any integer `>= 0` and rejecting negative values with a validation error. Existing configuration files that omit `keep_recent_tokens` SHALL load with the default `20000`.

#### Scenario: Default and omitted keep_recent_tokens
- **WHEN** configuration is loaded from defaults or a config file omitting `[compaction] keep_recent_tokens`
- **THEN** `config.compaction.keep_recent_tokens` equals `20000`

#### Scenario: Zero keep_recent_tokens is accepted
- **WHEN** configuration sets `[compaction] keep_recent_tokens = 0`
- **THEN** validation succeeds and `config.compaction.keep_recent_tokens` equals `0`

#### Scenario: Negative keep_recent_tokens is rejected
- **WHEN** configuration sets `[compaction] keep_recent_tokens = -1`
- **THEN** configuration validation raises a `ValidationError`

### Requirement: UserMessage-boundary cut-point selection with budget clamping
Compaction SHALL retain the newest suffix of the active compacted view that starts at a `UserMessage` boundary and fits `keep_budget = min(keep_recent_tokens, floor(usable * 0.30), usable - est(system + tools) - R - est(fixed_overhead))`, using a token estimate calibrated only on usage recorded within the current compaction segment (floored at `1.0x`).

#### Scenario: Retain recent turns starting at a UserMessage boundary
- **WHEN** a multi-turn session with tool calls is compacted with `keep_recent_tokens = 20000` and recent turns fit within `keep_budget`
- **THEN** compaction selects a `UserMessage` entry ID as `kept_from_entry_id`, summarizes only the messages before that boundary, and the post-compaction view contains the synthetic summary pair followed by that `UserMessage` and all subsequent assistant and tool result messages intact

#### Scenario: Keep budget is clamped to at most 30 percent of usable context window
- **WHEN** `keep_recent_tokens` exceeds `floor(usable * 0.30)` or would cause the post-compaction context to exceed the usable window
- **THEN** `keep_budget` is clamped to `min(keep_recent_tokens, floor(usable * 0.30), usable - est(system + tools) - R - est(fixed_overhead))`

### Requirement: Compaction cut invariants and keep-nothing fallback
A compaction cut SHALL never land inside the synthetic summary pair, SHALL always leave at least one real message to summarize, and SHALL never emit a `kept_from_entry_id` identical to the previous compaction's effective kept start. When no valid boundary fits, compaction SHALL fall back to keep-nothing without orphaned tool results or split assistant/thinking turns; every retained tool call SHALL keep all of its paired tool results.

#### Scenario: Second compaction never re-selects the previous kept start
- **WHEN** a session is compacted a second time and the only `UserMessage` boundary whose suffix fits within `keep_budget` is the first retained message from the previous compaction
- **THEN** compaction keeps nothing (`kept_from_entry_id = None`) or selects a later boundary, never emitting a `kept_from_entry_id` identical to the previous compaction's effective kept start

#### Scenario: Keep-nothing fallback on zero budget or oversized single turn
- **WHEN** `keep_recent_tokens = 0`, `keep_budget <= 0`, or no `UserMessage` boundary after the synthetic summary pair (or after index `0` on first compaction) fits within `keep_budget` (such as a single oversized user/tool turn)
- **THEN** compaction falls back to `kept_from_entry_id = None` (keeping no pre-compaction messages) without producing orphaned `ToolResultMessage` entries or split assistant/thinking turns

### Requirement: Iterative compaction and handoff from active compacted view
Automatic compaction, manual `/compact`, and `/handoff` SHALL take their input from the current active compacted view rather than the full raw session history (`all_messages`). When an earlier compaction summary is present in the compacted view, compaction SHALL use an update-oriented summarization prompt (`UPDATE_SUMMARIZATION_PROMPT`) to merge and update the prior summary.

#### Scenario: Second compaction summarizes from compacted view with update prompt
- **WHEN** a session has already been compacted once, additional turns are appended, and a second automatic or manual compaction runs
- **THEN** the LLM receives only the pre-cut portion of the current compacted view (starting with the prior summary pair) rather than `all_messages`, and the summarization instruction uses `UPDATE_SUMMARIZATION_PROMPT`

#### Scenario: Handoff after compaction uses current compacted view
- **WHEN** `/handoff <query>` is executed on a session that has already been compacted
- **THEN** the LLM receives the current compacted view (`session.messages`) rather than `session.all_messages`

### Requirement: Input-aware output token clamping for compaction and handoff
Both compaction and `/handoff` SHALL estimate total request input tokens (system prompt, sent messages, and the summarization or handoff instruction prompt, calibrated on usage from the current compaction segment) and clamp `max_tokens` via `summary_max_tokens(context_window, input_estimate, reservation)`.

#### Scenario: Compaction and handoff clamp max_tokens against input including instruction prompt
- **WHEN** compaction or `/handoff` runs with a known `context_window` and `input_estimate + R + 256 > context_window`, where `R = fit_output_tokens(context_window, provider_max_tokens, buffer_tokens)` if `provider_max_tokens` is set else `buffer_tokens`
- **THEN** `provider.stream()` receives `max_tokens = context_window - input_estimate - 256`

#### Scenario: Exhausted input budget returns None for max_tokens
- **WHEN** `context_window - input_estimate - 256 <= 0`
- **THEN** `summary_max_tokens` returns `None` so existing small-window `did_compact` suppression remains intact

### Requirement: Strict completion validation and guaranteed stream cleanup
Both `generate_summary` and `generate_handoff_prompt` SHALL accept a response only on `StreamDone(stop_reason=StopReason.STOP)` with non-empty stripped text, raising `RuntimeError` on `StopReason.LENGTH`, `StopReason.ERROR`, `StopReason.TOOL_USE`, missing `StreamDone`, `StreamError`, or whitespace-empty output; callers SHALL abort without mutating session history, and every opened stream SHALL be closed via `await stream.aclose()` on all paths.

#### Scenario: Non-STOP or empty output aborts without mutating session history
- **WHEN** a compaction or `/handoff` stream terminates with `StopReason.LENGTH`, `StopReason.ERROR`, `StreamError`, missing `StreamDone`, or whitespace-only text
- **THEN** `generate_summary` / `generate_handoff_prompt` raises `RuntimeError`, `stream.aclose()` is called, no `CompactionEntry` or handoff link entry is appended, and the active session remains unchanged

#### Scenario: Stream is closed on all paths
- **WHEN** `generate_summary` or `generate_handoff_prompt` finishes normally, encounters `StreamError`, fails strict completion validation, or raises during iteration
- **THEN** `await stream.aclose()` is awaited exactly once before returning or propagating the error
