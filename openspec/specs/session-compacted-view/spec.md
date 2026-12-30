# session-compacted-view Specification

## Purpose

Defines the shared active-branch compacted view derived from `active_entries` and `resolve_retention_boundary`, exposing the synthetic summary pair separately from real message entries with their IDs, powering `Session.messages` consistently across compaction, branch switches, and reload while preserving `Session.all_messages` and surfacing invalid-reference warnings on load.

## Requirements

### Requirement: Shared compacted view separates synthetic summary from real message entries with IDs
`build_compacted_view(active_entries)` and `Session.compacted_view` SHALL derive an immutable view from the active branch and `resolve_retention_boundary(active_entries)` that exposes the latest synthetic summary pair separately from the retained and newer real `MessageEntry` items with their entry IDs.

#### Scenario: Active branch without compaction has empty summary and all real message entries
- **WHEN** `Session.compacted_view` is accessed on an active branch with no `CompactionEntry`
- **THEN** `summary_messages` is empty, `message_entries` contains every active-branch `MessageEntry` with its real entry ID in order, and `Session.messages` returns those messages unchanged

#### Scenario: Compacted active branch exposes summary pair separately from real message IDs
- **WHEN** a `CompactionEntry` retains from a valid `UserMessage` entry ID and newer messages follow the compaction
- **THEN** `summary_messages` contains the latest synthetic user/assistant summary pair once without synthetic IDs, and `message_entries` contains only the retained and newer real `MessageEntry` objects with their real entry IDs in order

### Requirement: Session.messages returns ordered compacted view with retained turns and tool pairs
`Session.messages` SHALL be built from the shared compacted view, returning active messages unchanged when no compaction exists, or the latest synthetic summary pair once followed by retained and newer messages exactly once in order while preserving tool calls with their results.

#### Scenario: Valid retained boundary restores retained turns and newer messages exactly once
- **WHEN** a `CompactionEntry` specifies a valid `kept_from_entry_id` pointing to a retained `UserMessage` and newer messages are appended after the compaction
- **THEN** `Session.messages` returns the latest synthetic summary pair once, followed by each retained message and each newer message exactly once in chronological order, excluding messages before the retained boundary

#### Scenario: Explicit null or legacy compaction keeps only messages after that compaction
- **WHEN** the latest `CompactionEntry` has `kept_from_entry_id=None` or was decoded from a legacy `"first_kept_entry_id"` entry
- **THEN** `Session.messages` returns the latest synthetic summary pair once followed only by messages appended after that compaction

#### Scenario: Tool call and tool result pairs are preserved across retained and newer turns
- **WHEN** retained turns before a compaction and/or newer turns after a compaction contain `AssistantMessage` tool calls paired with `ToolResultMessage` entries
- **THEN** `Session.messages` preserves every retained and newer tool call together with its corresponding `ToolResultMessage` in exact order

#### Scenario: UI history via all_messages remains unchanged
- **WHEN** a session has one or more compactions with retained turns or keep-nothing boundaries
- **THEN** `Session.all_messages` still returns every active-branch `MessageEntry` message from the start of the branch in order without inserting synthetic summary messages

### Requirement: Load-time invalid retention references warn and fall back to keep-nothing
When `Session.load()` loads a session whose active branch contains an invalid `kept_from_entry_id` reference reported by `resolve_retention_boundary`, `Session.load()` SHALL NOT raise, SHALL surface a warning naming the session file and invalid reference details, and SHALL produce a keep-nothing compacted view for that compaction.

#### Scenario: Loading a session with an invalid retention reference logs a warning and falls back to keep-nothing
- **WHEN** `Session.load()` reads a session file whose active-branch `CompactionEntry` has an invalid `kept_from_entry_id` (such as a missing, off-branch, or non-`UserMessage` ID)
- **THEN** `Session.load()` succeeds without raising, emits a warning containing the session file path, compaction entry ID, offending `kept_from_entry_id`, and failure reason, and `loaded.messages` contains the latest synthetic summary pair followed only by messages after that compaction

### Requirement: In-memory and reloaded compacted views are identical across history shapes
For any persisted session, `Session.compacted_view` and `Session.messages` SHALL produce the exact same ordered summary messages, real message entry IDs, and messages in memory and after `Session.load()`.

#### Scenario: Consecutive compactions match in memory and after reload
- **WHEN** a session has consecutive compactions (reusing a retained `UserMessage` ID, advancing to a newer `UserMessage` ID, or following a prior keep-nothing boundary) and is reloaded via `Session.load()`
- **THEN** the in-memory and reloaded `compacted_view` and `messages` are identical, containing only the latest summary pair once and the retained plus newer messages exactly once in order

#### Scenario: Branch switches match in memory and after reload
- **WHEN** a session branches via `Session.move_to()` between branches with different compaction boundaries (including an ancestor before compaction) and is reloaded via `Session.load()`
- **THEN** the in-memory and reloaded `compacted_view` and `messages` match for the active branch

#### Scenario: v1 header with v2 compaction entries matches in memory and after reload
- **WHEN** a session file with header `"version": 1` contains a legacy compaction entry followed by appended v2 compaction entries (with `kept_from_entry_id` set to a valid `UserMessage` ID or `null`) and is reloaded via `Session.load()`
- **THEN** the in-memory and reloaded `compacted_view` and `messages` are identical and honor the v2 retention boundary without rewriting the v1 header
