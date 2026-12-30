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
Compaction SHALL preserve keep-nothing persistence and the configured `pause` and `continue` overflow behaviors across initial and iterative compactions.

#### Scenario: Keep-nothing compaction replaces prior LLM context with summary pair
- **WHEN** automatic or manual compaction completes (first or subsequent)
- **THEN** the persisted compaction entry records the current leaf as the cut point and the resulting LLM context view before any subsequent turn contains only the synthetic summary pair (plus the synthetic continuation user message when automatic compaction runs in `continue` mode)

#### Scenario: Automatic compaction in continue mode injects continuation message and continues
- **WHEN** automatic compaction succeeds with `on_overflow` configured to `"continue"`
- **THEN** the system appends the synthetic continuation user message after the compaction entry and continues the agent loop

#### Scenario: Automatic compaction in pause mode stops without continuation message
- **WHEN** automatic compaction succeeds with `on_overflow` configured to `"pause"`
- **THEN** the system appends the compaction entry without a synthetic continuation user message and stops the agent loop after compaction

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
