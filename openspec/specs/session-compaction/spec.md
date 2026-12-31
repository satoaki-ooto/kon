# session-compaction Specification

## Purpose

Defines iterative session compaction behavior for both automatic and manual compaction, ensuring repeated compactions summarize the current compacted view rather than resending discarded raw history while preserving UI history, overflow modes, failure isolation, and loop protection.

## Requirements

### Requirement: Initial compaction summarizes active-branch messages with the initial prompt
When no previous compaction exists on the active session branch, both automatic and manual compaction SHALL send the active branch's pre-cut messages followed by the initial summarization prompt.

#### Scenario: First automatic compaction uses initial prompt
- **WHEN** automatic compaction triggers on a session whose active branch has no prior compaction
- **THEN** the provider receives the active branch's pre-cut messages followed by the initial summarization prompt and no synthetic summary pair

#### Scenario: First manual compaction uses initial prompt
- **WHEN** manual compaction runs on a session whose active branch has no prior compaction
- **THEN** the provider receives the active branch's pre-cut messages followed by the initial summarization prompt and no synthetic summary pair

#### Scenario: Branch without prior compaction after tree navigation uses initial prompt
- **WHEN** a compaction occurred on one branch, the session navigates back to an ancestor before that compaction, and compaction runs on the new active branch
- **THEN** the system detects no prior compaction on the active branch and sends the active branch's pre-cut messages with the initial summarization prompt

### Requirement: Iterative compaction summarizes the compacted view with an update prompt
When a previous compaction exists on the active session branch, both automatic and manual compaction SHALL send the pre-cut portion of the latest compacted view (the latest summary pair once followed by any previously retained and newer messages before the cut) with an update prompt that instructs the model to integrate the new messages into the existing summary.

#### Scenario: Second automatic compaction includes latest summary once and excludes discarded raw text
- **WHEN** a session has completed a first compaction, accumulates subsequent messages, and triggers a second automatic compaction
- **THEN** the provider input includes the first compaction's synthetic user/assistant summary pair exactly once, includes only previously retained and subsequent messages before the cut, uses the update summarization prompt, and excludes all raw messages discarded by the first compaction

#### Scenario: Second manual compaction includes latest summary once and excludes discarded raw text
- **WHEN** a session has completed a first compaction, accumulates subsequent messages, and runs a second manual compaction
- **THEN** the provider input includes the first compaction's synthetic user/assistant summary pair exactly once, includes only previously retained and subsequent messages before the cut, uses the update summarization prompt, and excludes all raw messages discarded by the first compaction

#### Scenario: Third compaction across automatic and manual calls excludes earlier raw text and superseded summaries
- **WHEN** a session completes a first compaction, a second compaction, accumulates further messages, and runs a third compaction (whether automatic or manual)
- **THEN** the provider input includes only the second compaction's synthetic summary pair once plus previously retained and newer messages before the cut, uses the update summarization prompt, and excludes discarded raw messages as well as the superseded first summary

### Requirement: Full UI history remains available after repeated compactions
Compaction SHALL NOT remove raw messages from the full active-branch history exposed for UI rendering.

#### Scenario: UI history retains all raw messages across multiple compactions
- **WHEN** a session undergoes first, second, and third compactions
- **THEN** the full active-branch message history (`Session.all_messages`) still contains every raw message appended before and between compactions in order, while the LLM context view (`Session.messages`) exposes only the latest summary pair plus retained and subsequent messages exactly once in order

### Requirement: Existing keep-nothing and overflow mode behaviors are preserved
Compaction SHALL emit `kept_from_entry_id=None` for a no-retention plan and SHALL preserve the configured `pause` and `continue` overflow behaviors across initial and iterative compactions.

#### Scenario: Keep-nothing compaction replaces prior LLM context with summary pair
- **WHEN** automatic or manual compaction completes (first or subsequent) with a zero target, an oversized latest turn, all real turns fitting the budget (with or without a previous summary), or no eligible user boundary
- **THEN** the request covers the full active view, the persisted compaction entry records `kept_from_entry_id=None` and the resulting LLM context view before any subsequent turn contains only the synthetic summary pair (plus the synthetic continuation user message when automatic compaction runs in `continue` mode)

#### Scenario: Automatic compaction in continue mode injects continuation message and continues
- **WHEN** automatic compaction succeeds with `on_overflow` configured to `"continue"`
- **THEN** the system confirms the compaction entry with the planned boundary, emits the successful compaction end, then appends the synthetic continuation user message, and continues the agent loop

#### Scenario: Automatic compaction in pause mode stops without continuation message
- **WHEN** automatic compaction succeeds with `on_overflow` configured to `"pause"`
- **THEN** the system confirms the compaction entry with the planned boundary without a synthetic continuation user message and stops the agent loop after compaction

### Requirement: Compaction failure leaves session unmodified across repeated compactions
When planning, summary generation or completion validation fails during either an initial or iterative compaction (after at most one permitted tool-free retry), the system SHALL leave the session history and prior compaction state unchanged.

#### Scenario: Iterative automatic compaction failure aborts cleanly
- **WHEN** a second or subsequent automatic compaction fails during summary generation
- **THEN** automatic compaction emits a `CompactionEndEvent` with `aborted=True` and appends neither a new compaction entry nor a continuation message, preserving the prior compaction view

#### Scenario: Iterative manual compaction failure raises cleanly
- **WHEN** a second or subsequent manual compaction fails during summary generation
- **THEN** manual compaction raises the generation error and leaves session entries and the prior compaction view unchanged

#### Scenario: Planning fails before a request
- **WHEN** selection rejects an invalid cut or request preparation fails on either path
- **THEN** no summary request or append occurs, automatic compaction reports an aborted end with the reason and manual compaction raises the error

#### Scenario: Rejection or cancellation after opening a stream
- **WHEN** either path receives a non-retryable failure (a non-`STOP` reason other than `TOOL_USE`, a stream error, or no terminal signal), or a retryable outcome (`TOOL_USE`, tool events followed by `STOP`, or blank `STOP`) whose single permitted tool-free retry also fails
- **THEN** every opened stream closes, the previous view and log remain unchanged, automatic compaction reports aborted and manual compaction raises an error without further requests
- **WHEN** generation is cancelled
- **THEN** cleanup runs and cancellation propagates without either append even if cleanup also fails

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
- **THEN** the request input estimate accounts for the active tool definitions in calibration and the first summary provider call passes those same tool definitions without a tool-choice override, disabling tools only for the single permitted tool-free retry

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

### Requirement: Pure whole-turn recent-context selector returns an atomic partition
Compaction SHALL provide a pure `select_recent_context(view, calibration, keep_budget)` function that walks backward over real `view.message_entries`, chooses the oldest eligible `UserMessage` whose complete calibrated suffix fits within `keep_budget`, and returns an immutable `RetentionPlan` (`summary_messages`, `retained_entries`, `kept_from_entry_id`) so callers never recalculate the boundary.

#### Scenario: Exact fit selects the oldest fitting UserMessage and partitions without gap or overlap
- **WHEN** `select_recent_context` is given a `CompactedView` with multiple turns and `keep_budget` equals the exact calibrated token estimate of the complete suffix starting at a candidate `UserMessage` (with earlier real entries before it)
- **THEN** `kept_from_entry_id` equals that `UserMessage` entry's real ID, `retained_entries` contains that entry and all subsequent real entries in order, `summary_messages` contains any previous synthetic summary pair once followed by all real messages strictly before that entry, and `[*plan.summary_messages, *plan.retained_messages] == view.messages`

#### Scenario: One token over excludes the overflowing turn and selects the next newer fitting UserMessage
- **WHEN** `keep_budget` is one token less than the calibrated estimate of a two-turn suffix but at least the calibrated estimate of the latest single-turn suffix
- **THEN** `select_recent_context` does not retain the older overflowing turn, selects the latest `UserMessage` entry ID as `kept_from_entry_id`, places the older turn in `summary_messages`, and places only the latest turn in `retained_entries`

#### Scenario: Multiple candidate turns including previously retained turns preserve the previous summary pair in summary input only
- **WHEN** `view` comes from a previously compacted session where the previous compaction retained multiple turns (`U_a ... U_b`) and newer turns follow, and the calibrated budget fits from a non-first previously retained `UserMessage` (`U_b`)
- **THEN** `select_recent_context` selects `U_b`'s real entry ID as `kept_from_entry_id`, keeps the previous synthetic summary pair once followed by `U_a`'s turn in `summary_messages`, never supplies `kept_from_entry_id` from the synthetic summary pair, and reproduces `view.messages` in order across `summary_messages` and `retained_messages`
- **WHEN** the budget instead fits all the way back to the first previously retained entry (`U_a` at `view.message_entries[0]`)
- **THEN** `select_recent_context` triggers the all-turns-fit rule and returns no retention (`kept_from_entry_id=None`, `retained_entries=()`, `summary_messages` equal to the full view)

#### Scenario: Leading non-UserMessage entries before the first UserMessage stay in summary input when that UserMessage fits
- **WHEN** a keep-nothing compaction mid-tool-loop leaves `view.message_entries` starting with `AssistantMessage` or `ToolResultMessage` entries before the first `UserMessage` at index `k > 0`, and the suffix from index `k` fits within `keep_budget`
- **THEN** `select_recent_context` selects `entries[k].id` as `kept_from_entry_id`, places any previous summary pair plus the leading real entries `entries[:k]` in `summary_messages`, and places `entries[k:]` in `retained_entries`

#### Scenario: Tool calls with results and assistant thinking blocks stay intact on their turn's side
- **WHEN** turns in `view.message_entries` include `AssistantMessage` entries with `ToolCall` and `ThinkingContent` (including signature) blocks followed by `ToolResultMessage` entries
- **THEN** `select_recent_context` cuts only at a `UserMessage` boundary so every tool call stays paired with its `ToolResultMessage` on the same side of the partition, assistant thinking blocks are preserved verbatim, and their calibrated token cost is included in the suffix fit check

#### Scenario: Selector runs offline without mutating input entries or calling providers or persistence
- **WHEN** `select_recent_context` is executed on a `CompactedView` and `ContextCalibration`
- **THEN** no LLM provider or session persistence calls occur and the input `CompactedView`, `MessageEntry` objects, and `Message` objects remain unchanged

### Requirement: No-retention and all-turns-fit boundary rules return full view as summary input
`select_recent_context` SHALL return a no-retention `RetentionPlan` (`kept_from_entry_id=None`, `retained_entries=()`, and `summary_messages` equal to the full current view) when the budget is non-positive, the latest turn exceeds the budget, no eligible `UserMessage` boundary exists, no real entries exist, or keeping every real turn would leave an empty summary input or only the previous synthetic summary pair.

#### Scenario: Non-positive budget returns no retention
- **WHEN** `keep_budget` is `0` or negative on a valid `CompactedView`
- **THEN** `kept_from_entry_id` is `None`, `retained_entries` is empty, and `summary_messages` equals the entire `view.messages` in order

#### Scenario: Oversized latest turn returns no retention
- **WHEN** the latest turn's calibrated token estimate exceeds `keep_budget`
- **THEN** `kept_from_entry_id` is `None`, `retained_entries` is empty, and `summary_messages` equals the entire `view.messages` in order

#### Scenario: View with no eligible UserMessage boundary or no real entries returns no retention
- **WHEN** `view.message_entries` contains no `UserMessage` (including a view with a previous summary pair plus only leading `AssistantMessage` / `ToolResultMessage` entries) or `view.message_entries` is empty
- **THEN** `kept_from_entry_id` is `None`, `retained_entries` is empty, `summary_messages` equals `tuple(view.messages)`, and caller eligibility checks remain untouched

#### Scenario: All turns fit without an earlier summary returns no retention
- **WHEN** `view` has no earlier summary (`view.summary_messages` is empty) and the calibrated estimate of all real turns fits within `keep_budget`
- **THEN** `select_recent_context` returns no retention (`kept_from_entry_id=None`, `retained_entries=()`, `summary_messages` equal to all real messages) so summarization receives real material rather than an empty input

#### Scenario: All turns fit with an earlier summary returns no retention
- **WHEN** `view` has a previous synthetic summary pair (`view.summary_messages` non-empty) and the calibrated estimate of all real turns fits within `keep_budget`
- **THEN** `select_recent_context` returns no retention (`kept_from_entry_id=None`, `retained_entries=()`, `summary_messages` equal to the previous summary pair followed by all real messages) so summarization does not re-summarize the old summary alone

### Requirement: Invalid view, estimate, budget, or selected boundary ID raises before returning a plan
If a complete and consistent partition cannot be produced because the `CompactedView`, `ContextCalibration` (or its suffix estimate), `keep_budget` type, or selected boundary ID is invalid, `select_recent_context` SHALL raise `ValueError` before returning any plan, SHALL NOT guess an ID, split a turn, or repair history, and SHALL NOT duplicate `#67` reference validation.

#### Scenario: Structurally invalid view raises ValueError without partial result
- **WHEN** `select_recent_context` receives a non-`CompactedView` object, an inconsistent `summary_messages` shape relative to `latest_compaction`, a non-`MessageEntry` item in `message_entries`, or a `MessageEntry` with a non-string `id` or invalid `message` (even when `keep_budget <= 0`)
- **THEN** `select_recent_context` raises `ValueError` before returning any plan

#### Scenario: Empty or duplicate selected cut-boundary ID raises ValueError while unrelated entries do not block
- **WHEN** the chosen cut boundary `entries[cut_index]` has an empty ID (`""`) or an ID duplicated elsewhere in `view.message_entries`
- **THEN** `select_recent_context` raises `ValueError` before returning any plan
- **WHEN** only an unrelated non-cut entry has a duplicate or whitespace ID while the chosen cut boundary ID is non-empty and unique
- **THEN** `select_recent_context` succeeds and returns the valid `RetentionPlan`

#### Scenario: Invalid calibration, negative estimate, or non-integer budget raises ValueError
- **WHEN** `select_recent_context` receives a non-`ContextCalibration` object, a `ContextCalibration` with negative or non-integer fields, a suffix estimate that is negative or non-integer, or a non-integer `keep_budget` (including `bool`)
- **THEN** `select_recent_context` raises `ValueError` before returning any plan

#### Scenario: Valid keep-nothing view with historical invalid_references from resolve_retention_boundary is accepted
- **WHEN** `select_recent_context` receives a `CompactedView` produced by `build_compacted_view()` whose `boundary.invalid_references` is non-empty (already resolved to keep-nothing by `resolve_retention_boundary`)
- **THEN** `select_recent_context` does not duplicate reference validation and partitions `view.message_entries` normally

### Requirement: One calibrated partition determines request and saved boundary
Both paths SHALL use one active view and one whole-turn plan from the configured target and bounded retention budget. They SHALL calibrate on the full view and current interval, charge only the pre-cut input with overhead and exact instruction, and save the same plan's nullable boundary with the validated summary and observed tokens in one entry.

#### Scenario: Recording provider distinguishes calibration from request size
- **WHEN** each path runs initial and update cases with a calibration ratio above one, active tools, and a fitting recent turn whose inclusion would change the clamp
- **THEN** the recorded request contains exactly the pre-cut messages and matching instruction with the active tool definitions on the first attempt
- **AND** the cap uses the full-view calibration applied to prefix and overhead once plus the exact instruction estimate, fitted output reserve and separate 256-token margin
- **AND** the reported tokens before compaction remain the current interval usage total

#### Scenario: Retained tool turn survives both entry points and reload
- **WHEN** only the newest user turn with signed thinking, a tool call and matching result fits, and either path receives non-blank text ending in StreamDone(STOP)
- **THEN** that whole turn is absent from the request and the saved entry identifies its real user ID with the returned summary
- **AND** before and after reload the boundary resolves without diagnostics and the new summary pair precedes the intact turn exactly once, followed by one continuation only for automatic continue

#### Scenario: Manual and in-memory success
- **WHEN** manual compaction succeeds in memory with automatic continue configured
- **THEN** the confirmed in-memory append exposes the summary pair and planned suffix with no continuation or file write

### Requirement: Apply failures stop at the last confirmed entry
Automatic compaction SHALL close the phase exactly once with the original token count. It SHALL report save and continuation failures as fatal errors and stop without another turn or compaction attempt. Manual save failure SHALL propagate.

#### Scenario: Automatic compaction save fails even during tool use
- **WHEN** automatic compaction emits `CompactionStartEvent` and a valid summary fails to save
- **THEN** the next events in order are `CompactionEndEvent(aborted=True, tokens_before=tokens_before)` with the failure reason, `ErrorEvent` reporting the persistence error and `AgentEndEvent(stop_reason=StopReason.ERROR)`
- **AND** `did_compact=False`, the previous view remains active and neither compaction nor continuation is appended

#### Scenario: Manual compaction save fails
- **WHEN** a valid manual summary cannot be saved
- **THEN** the caller receives the save error and the previous view remains active without a compaction or continuation from the attempt

#### Scenario: Confirmation precedes the continuation attempt
- **WHEN** automatic compaction confirms the new entry after `CompactionStartEvent`
- **THEN** it immediately marks `did_compact=True` and reports `CompactionEndEvent(aborted=False, tokens_before=tokens_before)` before any continuation attempt
- **AND** only continue mode then attempts the continuation

#### Scenario: Continuation fails after confirmation
- **WHEN** the continuation append fails after the successful compaction end
- **THEN** the next events are `ErrorEvent` identifying the continuation failure followed by `AgentEndEvent(stop_reason=StopReason.ERROR)` with no second compaction end
- **AND** `did_compact=True` and exactly one confirmed compaction with its retained suffix remains active without a failed continuation or duplicate summary
