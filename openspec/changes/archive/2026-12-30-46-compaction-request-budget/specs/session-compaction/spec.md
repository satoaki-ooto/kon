# Spec Delta

## ADDED Requirements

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
