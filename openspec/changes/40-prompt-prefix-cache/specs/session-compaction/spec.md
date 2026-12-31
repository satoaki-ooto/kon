# Spec Delta

## Purpose

Defines iterative session compaction behavior for both automatic and manual compaction, ensuring repeated compactions summarize the current compacted view rather than resending discarded raw history while preserving UI history, overflow modes, failure isolation, and loop protection.

## MODIFIED Requirements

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
