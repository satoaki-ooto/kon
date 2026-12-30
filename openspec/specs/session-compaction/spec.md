# session-compaction Specification

## Purpose

Defines iterative session compaction behavior for both automatic and manual compaction, ensuring repeated compactions summarize the current compacted view rather than resending discarded raw history while preserving UI history, overflow modes, failure isolation, and loop protection.

## Requirements

### Requirement: Initial compaction summarizes active-branch messages with the initial prompt
When no previous compaction exists on the active session branch, both automatic and manual compaction SHALL send the active branch's current messages followed by the initial summarization prompt.

#### Scenario: First automatic compaction uses initial prompt
- **WHEN** automatic compaction triggers on a session whose active branch has no prior compaction
- **THEN** the provider receives the active branch's current messages followed by the initial summarization prompt and no synthetic summary pair

#### Scenario: First manual compaction uses initial prompt
- **WHEN** manual compaction runs on a session whose active branch has no prior compaction
- **THEN** the provider receives the active branch's current messages followed by the initial summarization prompt and no synthetic summary pair

#### Scenario: Branch without prior compaction after tree navigation uses initial prompt
- **WHEN** a compaction occurred on one branch, the session navigates back to an ancestor before that compaction, and compaction runs on the new active branch
- **THEN** the system detects no prior compaction on the active branch and sends the active branch's messages with the initial summarization prompt

### Requirement: Iterative compaction summarizes the compacted view with an update prompt
When a previous compaction exists on the active session branch, both automatic and manual compaction SHALL send the latest compacted view—containing the latest summary pair once followed by subsequent messages—with an update prompt that instructs the model to integrate the new messages into the existing summary.

#### Scenario: Second automatic compaction includes latest summary once and excludes discarded raw text
- **WHEN** a session has completed a first compaction, accumulates subsequent messages, and triggers a second automatic compaction
- **THEN** the provider input includes the first compaction's synthetic user/assistant summary pair exactly once, includes the messages appended after the first compaction, uses the update summarization prompt, and excludes all raw messages discarded by the first compaction

#### Scenario: Second manual compaction includes latest summary once and excludes discarded raw text
- **WHEN** a session has completed a first compaction, accumulates subsequent messages, and runs a second manual compaction
- **THEN** the provider input includes the first compaction's synthetic user/assistant summary pair exactly once, includes the messages appended after the first compaction, uses the update summarization prompt, and excludes all raw messages discarded by the first compaction

#### Scenario: Third compaction across automatic and manual calls excludes earlier raw text and superseded summaries
- **WHEN** a session completes a first compaction, a second compaction, accumulates further messages, and runs a third compaction (whether automatic or manual)
- **THEN** the provider input includes only the second compaction's synthetic summary pair once plus messages appended after the second compaction, uses the update summarization prompt, and excludes raw messages from before the first and second compactions as well as the superseded first summary

### Requirement: Full UI history remains available after repeated compactions
Compaction SHALL NOT remove raw messages from the full active-branch history exposed for UI rendering.

#### Scenario: UI history retains all raw messages across multiple compactions
- **WHEN** a session undergoes first, second, and third compactions
- **THEN** the full active-branch message history (`Session.all_messages`) still contains every raw message appended before and between compactions in order, while the LLM context view (`Session.messages`) exposes only the latest summary pair plus messages after the latest compaction

### Requirement: Existing keep-nothing and overflow mode behaviors are preserved
Compaction SHALL preserve keep-nothing persistence by emitting `kept_from_entry_id=None` and SHALL preserve the configured `pause` and `continue` overflow behaviors across initial and iterative compactions.

#### Scenario: Keep-nothing compaction replaces prior LLM context with summary pair
- **WHEN** automatic or manual compaction completes (first or subsequent)
- **THEN** the persisted compaction entry records `kept_from_entry_id=None` and the resulting LLM context view before any subsequent turn contains only the synthetic summary pair (plus the synthetic continuation user message when automatic compaction runs in `continue` mode)

#### Scenario: Automatic compaction in continue mode injects continuation message and continues
- **WHEN** automatic compaction succeeds with `on_overflow` configured to `"continue"`
- **THEN** the system appends the compaction entry with `kept_from_entry_id=None`, appends the synthetic continuation user message after it, and continues the agent loop

#### Scenario: Automatic compaction in pause mode stops without continuation message
- **WHEN** automatic compaction succeeds with `on_overflow` configured to `"pause"`
- **THEN** the system appends the compaction entry with `kept_from_entry_id=None` without a synthetic continuation user message and stops the agent loop after compaction

### Requirement: Compaction failure leaves session unmodified across repeated compactions
When summary generation fails during either an initial or iterative compaction, the system SHALL leave the session history and prior compaction state unchanged.

#### Scenario: Iterative automatic compaction failure aborts cleanly
- **WHEN** a second or subsequent automatic compaction fails during summary generation
- **THEN** automatic compaction emits a `CompactionEndEvent` with `aborted=True` and appends neither a new compaction entry nor a continuation message, preserving the prior compaction view

#### Scenario: Iterative manual compaction failure raises cleanly
- **WHEN** a second or subsequent manual compaction fails during summary generation
- **THEN** manual compaction raises the generation error and leaves session entries and the prior compaction view unchanged

### Requirement: Small-window compaction loop guard is preserved
The agent loop SHALL prevent repeated back-to-back automatic compactions when the turn immediately following a compaction still overflows the context window, while still allowing retries after an aborted compaction.

#### Scenario: Still-overflowing post-compaction turn does not loop
- **WHEN** a turn triggers automatic compaction on a small context window and the next turn immediately overflows again
- **THEN** the agent loop suppresses re-compaction until usage drops below the overflow threshold and terminates without looping to `max_turns`

#### Scenario: Aborted compaction does not suppress a subsequent compaction attempt
- **WHEN** an automatic compaction attempt aborts due to a transient error and a subsequent turn overflows
- **THEN** the agent loop attempts compaction again on the subsequent overflowing turn

### Requirement: Compaction output budget is clamped against calibrated request input
Both automatic and manual compaction SHALL clamp the summary request's `max_tokens` using `summary_max_tokens(context_window, input_estimate, R)`, where `input_estimate` combines the calibrated estimate of the selected messages plus system prompt and tool budget with the token estimate of the exact appended summarization instruction, `R` is the fitted provider output cap (or `buffer_tokens` when unset), and the 256-token margin is reserved separately from the instruction.

#### Scenario: Automatic compaction clamps max_tokens for initial and update prompts
- **WHEN** automatic compaction runs first with the initial summarization prompt and later with the update summarization prompt
- **THEN** each provider stream call receives `max_tokens` computed from the calibrated request input including that call's exact prompt (`SUMMARIZATION_PROMPT` vs `UPDATE_SUMMARIZATION_PROMPT`) and the separate 256-token margin

#### Scenario: Manual compaction clamps max_tokens for initial and update prompts
- **WHEN** manual compaction runs first with the initial summarization prompt and later with the update summarization prompt
- **THEN** each provider stream call receives `max_tokens` computed by the same shared request-budget calculation as automatic compaction, accounting for that call's exact prompt and the separate 256-token margin

#### Scenario: Model and default context windows both bound the summary request
- **WHEN** compaction runs with an explicit or catalog model context window, or falls back to `default_context_window` when no model window is configured
- **THEN** the resolved context window bounds `max_tokens` so `input_estimate + max_tokens + 256 <= context_window` whenever remaining room is positive

#### Scenario: Manual compaction after switching models uses the new model's catalog context window
- **WHEN** the runtime switches to a catalog model with a different context window and manual compaction runs before `prepare_for_run()` updates the agent config
- **THEN** manual compaction resolves the new model's catalog context window (rather than the previous model's stale window) and clamps `max_tokens` against it

#### Scenario: Large instruction prompt with little room remaining tightens max_tokens
- **WHEN** a summary request has a large instruction prompt leaving only a small positive margin inside `context_window`
- **THEN** `input_estimate` includes the full instruction token estimate and `max_tokens` is tightened to `context_window - input_estimate - 256`, reserving the 256-token margin separately from the instruction

#### Scenario: Provider output cap is fitted or falls back to buffer_tokens when unset
- **WHEN** the provider output cap is configured on a small context window
- **THEN** `R` is fitted via `fit_output_tokens(context_window, provider_max_tokens, buffer_tokens)` before clamping `max_tokens`
- **WHEN** the provider output cap is unset (`None` or non-positive)
- **THEN** `R` falls back to `buffer_tokens` before clamping `max_tokens`

#### Scenario: Summary requests keep tools disabled while budgeting active tools
- **WHEN** the active agent or runtime has tools configured and compaction runs
- **THEN** the request input estimate accounts for the active tool definitions in calibration while the summary provider call still passes `tools=None`

### Requirement: Reporting tokens_before remains separate from request input estimate
Compaction SHALL keep `tokens_before` reported in `CompactionEntry`, `CompactionEndEvent`, and `CompactionResult` separate from the calibrated request `input_estimate` used to clamp `max_tokens`.

#### Scenario: Observed usage is reported as tokens_before while max_tokens uses calibrated request input
- **WHEN** compaction runs after an assistant turn with observed usage and additional unmeasured messages or a summarization prompt
- **THEN** the recorded `tokens_before` equals the current interval's latest observed assistant usage total while `max_tokens` is clamped against the full calibrated request `input_estimate`

#### Scenario: Immediate second manual compaction reports zero tokens_before while clamping from heuristic estimate
- **WHEN** manual compaction runs immediately after a prior compaction with no fresh assistant usage in the new interval
- **THEN** the recorded `tokens_before` is `0` while `max_tokens` is still clamped against the heuristic request `input_estimate` (system prompt, tools, compacted view, and update prompt)

### Requirement: Unknown or exhausted windows return None and preserve loop protection
The request-budget calculation SHALL return `max_tokens=None` when the context window is unknown (`None`) or already exhausted (`context_window - input_estimate - 256 <= 0`), and automatic compaction SHALL preserve the `did_compact` loop guard on small or exhausted windows.

#### Scenario: Unknown context window returns None
- **WHEN** the budget calculation is invoked with `context_window=None`
- **THEN** `max_tokens` is `None`

#### Scenario: Exhausted context window returns None
- **WHEN** `input_estimate + 256 >= context_window`
- **THEN** `max_tokens` is `None`

#### Scenario: Exhausted small-window automatic compaction preserves did_compact loop guard
- **WHEN** automatic compaction runs on a small context window where `input_estimate + 256 >= context_window`
- **THEN** the summary provider call receives `max_tokens=None` and `did_compact` still suppresses back-to-back re-compaction on a still-overflowing follow-up turn while allowing retry after an aborted compaction

### Requirement: Retained turn token budget bounds recent context safely
Compaction SHALL provide a pure `retained_turn_budget(...)` calculation near `is_overflow()` returning `min(keep_recent_tokens, (usable * 30) // 100, remaining)`, with `usable = context_window - min(buffer_tokens, max_output_tokens, context_window // 4)` matching `is_overflow()` (`buffer_tokens` and `max_output_tokens` clamped non-negative), `R = summary_output_cap(context_window, provider_max_tokens, buffer_tokens)`, and `remaining = usable - max(0, overhead_tokens) - R - est(fixed text)`.

#### Scenario: Each of the three limiting terms bounds keep_budget
- **WHEN** `retained_turn_budget` is evaluated in cases where (a) `keep_recent_tokens` is smallest, (b) `floor(usable * 0.30)` is smallest, and (c) `remaining` is smallest
- **THEN** the returned budget equals the smallest of the three terms in each case

#### Scenario: Exact boundary and rounding down on a non-divisible window
- **WHEN** `usable` is evenly divisible by 10 (exact 30% boundary) or not evenly divisible by 10 (fractional 30% value) and the 30% cap is the limiting term
- **THEN** the returned budget equals exact `(usable * 30) // 100` on the divisible boundary and rounds down to the integer floor on the non-divisible window

#### Scenario: Unset provider_max_tokens falls back to buffer_tokens for R
- **WHEN** `provider_max_tokens` is `None` or non-positive
- **THEN** `R` equals `buffer_tokens` and `usable` reserves `min(buffer_tokens, max_output_tokens, context_window // 4)` matching `is_overflow()`

#### Scenario: Unequal max_output_tokens and provider_max_tokens bound usable and R independently
- **WHEN** the overflow limit `max_output_tokens` differs from the provider output cap `provider_max_tokens`
- **THEN** `usable` is computed from `max_output_tokens` exactly as `is_overflow()` does while `R` is fitted from `provider_max_tokens`, so the retained budget cannot overflow the next turn

#### Scenario: Negative buffer_tokens or max_output_tokens are clamped to zero
- **WHEN** `buffer_tokens` or `max_output_tokens` is negative
- **THEN** the value is treated as `0` so `usable` never exceeds `context_window` and `R` is never negative

#### Scenario: Positive budget leaves room for reserved output and fixed text inside usable window
- **WHEN** `retained_turn_budget` returns a positive budget `keep_budget > 0`
- **THEN** `max(0, overhead_tokens) + R + est(fixed text) + keep_budget <= usable` holds, where `est(fixed text)` sums per-message token estimates of the synthetic summary-pair user prompt and continuation message

### Requirement: Zero target or non-positive capacity returns zero while preserving overflow threshold
`retained_turn_budget(...)` SHALL return `0` when the requested target is non-positive or no usable capacity remains (including small windows fitted via `fit_output_tokens()`), without config reads, transcript traversal, model calls, session writes, or changing `is_overflow()`.

#### Scenario: Zero or negative target returns zero
- **WHEN** `keep_recent_tokens` is `0` or negative
- **THEN** `retained_turn_budget` returns `0` regardless of available context window capacity

#### Scenario: Non-positive capacity from oversized overhead or non-positive window returns zero
- **WHEN** `overhead_tokens` leaves `remaining <= 0` (including exact zero and negative remaining), or `context_window <= 0`
- **THEN** `retained_turn_budget` returns `0`

#### Scenario: Small window uses fit_output_tokens and tiny windows below 4 return zero
- **WHEN** `context_window` is a small window (such as 8,192 with a larger `provider_max_tokens`) or a tiny window below 4 (1, 2, or 3)
- **THEN** `R` is fitted via `fit_output_tokens(context_window, provider_max_tokens, buffer_tokens)`, a small window with remaining room returns the bounded positive budget, a small window with oversized overhead returns `0`, and tiny windows below 4 return `0` without error

#### Scenario: Existing overflow threshold behavior is preserved
- **WHEN** `is_overflow` is evaluated on usage below, at, and above the usable threshold
- **THEN** `is_overflow` preserves its existing threshold calculation and test expectations unchanged
