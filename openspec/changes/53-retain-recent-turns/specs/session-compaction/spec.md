# Spec Delta

## MODIFIED Requirements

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
When planning, summary generation or completion validation fails during either an initial or iterative compaction, the system SHALL leave the session history and prior compaction state unchanged.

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
- **WHEN** either path receives partial text with a non-STOP reason, blank STOP, a stream error or no terminal signal
- **THEN** the stream closes, the previous view and log remain unchanged, automatic compaction reports aborted and manual compaction raises an error without another request
- **WHEN** generation is cancelled
- **THEN** cleanup runs and cancellation propagates without either append even if cleanup also fails

## ADDED Requirements

### Requirement: One calibrated partition determines request and saved boundary
Both paths SHALL use one active view and one whole-turn plan from the configured target and bounded retention budget. They SHALL calibrate on the full view and current interval, charge only the pre-cut input with overhead and exact instruction, and save the same plan's nullable boundary with the validated summary and observed tokens in one entry.

#### Scenario: Recording provider distinguishes calibration from request size
- **WHEN** each path runs initial and update cases with a calibration ratio above one, active tools, and a fitting recent turn whose inclusion would change the clamp
- **THEN** the recorded request contains exactly the pre-cut messages and matching instruction with tools disabled
- **AND** the cap uses the full-view calibration applied to prefix and overhead once plus the exact instruction estimate, fitted output reserve and separate 256-token margin
- **AND** the reported tokens before compaction remain the current interval usage total

#### Scenario: Retained tool turn survives both entry points and reload
- **WHEN** only the newest user turn with signed thinking, a tool call and matching result fits, and either path receives non-blank text ending in StreamDone(STOP)
- **THEN** that whole turn is absent from the request and the saved entry identifies its real user ID with the returned summary
- **AND** before and after reload the boundary resolves without diagnostics and the new summary pair precedes the intact turn exactly once, followed by one continuation only for automatic continue

#### Scenario: Manual and in-memory success
- **WHEN** manual compaction succeeds in memory with automatic continue configured
- **THEN** the confirmed in-memory append exposes the summary pair and planned suffix with no continuation or file write

### Requirement: Apply only to the original session and active leaf
Both paths SHALL capture session identity and active leaf ID at preparation and verify both immediately before applying the plan. If either differs, the attempt SHALL discard the result without appending a compaction or continuation to either session, including for a null boundary.

#### Scenario: New message or branch navigation during generation
- **WHEN** a user appends a prompt or navigates to a different leaf while the summary stream is paused and generation then completes successfully
- **THEN** the intervening state and log remain intact, manual compaction raises an explicit changed-leaf error and automatic compaction emits one aborted end with the original tokens_before, summary=None and a stale-plan reason, leaving did_compact false

#### Scenario: Session replacement with the same leaf ID
- **WHEN** either caller switches to a different session object with the same leaf ID during generation
- **THEN** neither session receives any entry from the attempt, manual compaction raises an explicit session-change error and automatic compaction ends aborted with the original tokens_before, summary=None and a session-change reason

### Requirement: Apply failures stop at the last confirmed entry
Automatic compaction SHALL close the phase exactly once with the original token count, reporting the confirmed summary only on success. It SHALL report save and continuation failures as fatal errors and stop without another turn or compaction attempt. Manual save failure SHALL propagate.

#### Scenario: Automatic compaction save fails even during tool use
- **WHEN** automatic compaction emits `CompactionStartEvent` and a valid summary fails to save
- **THEN** the next events in order are `CompactionEndEvent(aborted=True, tokens_before=tokens_before, summary=None)` with the failure reason, `ErrorEvent` reporting the persistence error and `AgentEndEvent(stop_reason=StopReason.ERROR)`
- **AND** `did_compact=False`, the previous view remains active and neither compaction nor continuation is appended

#### Scenario: Manual compaction save fails
- **WHEN** a valid manual summary cannot be saved
- **THEN** the caller receives the save error and the previous view remains active without a compaction or continuation from the attempt

#### Scenario: Confirmation precedes the continuation attempt
- **WHEN** automatic compaction confirms the new entry after `CompactionStartEvent`
- **THEN** it immediately marks `did_compact=True` and reports `CompactionEndEvent(aborted=False, tokens_before=tokens_before, summary=summary)` with the saved text before any continuation attempt
- **AND** only continue mode then attempts the continuation

#### Scenario: Continuation fails after confirmation
- **WHEN** the continuation append fails after the successful compaction end
- **THEN** the next events are `ErrorEvent` identifying the continuation failure followed by `AgentEndEvent(stop_reason=StopReason.ERROR)` with no second compaction end
- **AND** `did_compact=True` and exactly one confirmed compaction with its retained suffix remains active without a failed continuation or duplicate summary
