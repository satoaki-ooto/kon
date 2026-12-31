# session-continuity Specification

## Purpose

Verify that model context, persisted identity and UI history remain consistent through one offline conversation lifecycle.

## Requirements

### Requirement: Offline continuity through compaction, resume and handoff

The integration suite SHALL run the following checkpoints in order through production entry points for both a fresh v2 session and a resumed v1 session with new-format appends. Each variant SHALL use one `ConversationRuntime` throughout with independent temporary JSONL files, distinct turn and summary markers and a recording provider without credentials or live calls.

#### Scenario: Start and resume with the production runtime
- **WHEN** the runtime starts fresh v2 or opens v1 via `runtime.load_session(path)`
- **THEN** its real agent and runtime share the active session
- **AND** every load, including the post-compaction reload, rebuilds a real `Agent` with `runtime.agent.session is runtime.session is loaded` without manual rebinding or a stub agent

#### Scenario: Automatic compaction retains a complete tool turn
- **WHEN** `runtime.agent.run(...)` runs in overflow pause mode and scripted final assistant usage crosses the pinned window’s overflow threshold after a matched tool call and result
- **THEN** automatic compaction succeeds without continuation and exactly one summary request, distinguished from ordinary calls by its final instruction, equals the expected view prefix plus the initial (fresh v2) or update (legacy v1) instruction
- **AND** the ordered view contains exactly the first new summary pair followed once by the retained turn with intact call and result, original entry IDs and the retained user ID as the saved boundary

#### Scenario: Manual compaction updates the same conversation
- **WHEN** new marked turns are added and `runtime.compact_now()` succeeds with the same pinned context window as the automatic run
- **THEN** there is exactly one new summary request containing the selected prefix including the first new summary pair once, followed by the update instruction, excluding previously discarded raw text
- **AND** the ordered view contains only the second new summary pair once and each expected retained message once in order with unchanged IDs and the correct saved user boundary

#### Scenario: Resume from the confirmed file
- **WHEN** the same runtime calls `runtime.load_session(path)` after both new-format compactions in either variant
- **THEN** the ordered view, retained IDs and full entry ID sequence equal the last confirmed state and raw UI history contains every original and added message in order
- **AND** the original v1 bytes remain an exact prefix in the mixed-format case

#### Scenario: Handoff from the resumed source
- **WHEN** the UI harness invokes `_do_handoff` with a marked goal using that same runtime and its rebuilt real agent
- **THEN** the recorded input equals the entire resumed view followed by the formatted goal exactly once
- **AND** the source remains active until successful generation and both saves
- **AND** after success the complete generated prompt is prefilled, the UI, runtime and agent share the active destination and the saved source and destination each contain one corresponding forward link and backlink respectively with the opposite session ID and original goal

#### Scenario: A checkpoint disagrees with expectations
- **WHEN** any checkpoint fails
- **THEN** the scenario SHALL stop there and report the fixture, operation, expected state and observed difference without fixture repair, retry, skipped assertions or continuation from partial state
