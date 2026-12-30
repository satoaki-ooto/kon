# session-retention-boundary Specification

## Purpose

Defines active-branch retention-boundary resolution and `kept_from_entry_id` reference validation for session compaction entries, ensuring monotonic retention across multiple compactions and safe fallback to keep-nothing with structured diagnostics for invalid references.

## Requirements

### Requirement: Resolver handles no compaction and intentional keep-nothing cleanly
`resolve_retention_boundary(active_entries)` SHALL resolve ordered active-branch entries by their real IDs. When no `CompactionEntry` exists, it SHALL return `latest_compaction=None`, `latest_compaction_index=None`, `effective_start_index=0`, and no invalid references. When a compaction has `kept_from_entry_id=None` (including legacy entries normalized to `None`), it SHALL advance `effective_start_index` to `compaction_index + 1` with no invalid references.

#### Scenario: Active branch with no compaction starts at index zero
- **WHEN** `resolve_retention_boundary` is called on an empty sequence or an active branch containing no `CompactionEntry`
- **THEN** `latest_compaction` is `None`, `latest_compaction_index` is `None`, `effective_start_index` is `0`, and `invalid_references` is empty

#### Scenario: Explicit null kept_from_entry_id advances effective start past compaction
- **WHEN** the active branch contains a `CompactionEntry` at index `i` with `kept_from_entry_id=None`
- **THEN** `latest_compaction` is that entry, `latest_compaction_index` is `i`, `effective_start_index` is `i + 1`, and `invalid_references` is empty

#### Scenario: Legacy compaction entry normalized to null behaves as intentional keep-nothing
- **WHEN** a legacy compaction entry decoded from `"first_kept_entry_id"` (normalized to `kept_from_entry_id=None`) appears at index `i` on the active branch
- **THEN** `effective_start_index` is `i + 1` and `invalid_references` is empty

### Requirement: Valid retained boundary must target a UserMessage in the active monotonic window
A non-null `kept_from_entry_id` SHALL be accepted as valid only when it matches the real ID of a `MessageEntry` containing a `UserMessage` on the active branch at an index greater than or equal to the previous `effective_start_index` and strictly less than the current `CompactionEntry` index. When valid, `effective_start_index` SHALL be set to that `MessageEntry`'s index, and a previously retained `UserMessage` SHALL remain valid across multiple consecutive compactions.

#### Scenario: Valid retained UserMessage sets effective start to that entry
- **WHEN** a `CompactionEntry` at index `i` has `kept_from_entry_id` equal to the ID of a `MessageEntry(UserMessage)` at index `t` (`0 <= t < i`) on the active branch
- **THEN** `latest_compaction` is that compaction entry, `latest_compaction_index` is `i`, `effective_start_index` is `t`, and `invalid_references` is empty

#### Scenario: Previously retained UserMessage remains valid across consecutive compactions
- **WHEN** a first compaction retains a `UserMessage` at index `t` and a later compaction on the same active branch also specifies `kept_from_entry_id` equal to that same `UserMessage` ID (or a later `UserMessage` at index `t2` with `t <= t2 < second_compaction_index`)
- **THEN** the later compaction is accepted as valid, `effective_start_index` is `t` (or `t2`), and `invalid_references` is empty

### Requirement: Invalid references fall back to keep-nothing with structured diagnostics and preserve monotonicity
When a `CompactionEntry` at index `i` has an invalid non-null `kept_from_entry_id`, `resolve_retention_boundary` SHALL NOT throw, SHALL record an `InvalidRetentionReference` (compaction entry ID, offending ID, and reason), and SHALL fall back to keep-nothing (`effective_start_index = i + 1`). A later compaction SHALL NOT revive any range discarded by an earlier compaction or fallback.

#### Scenario: Empty or missing ID falls back to keep-nothing and reports invalid reference
- **WHEN** a `CompactionEntry` at index `i` has `kept_from_entry_id=""` or an ID absent from the active branch
- **THEN** resolution succeeds without throwing, sets `effective_start_index` to `i + 1`, and records an `InvalidRetentionReference` (`reason="empty_id"` or `"not_on_active_branch"`), making it distinguishable from intentional keep-nothing

#### Scenario: Sibling branch entry ID is rejected on the active branch
- **WHEN** a session branches via `move_to()` and a `CompactionEntry` on the active branch references a `UserMessage` ID that exists only on a sibling branch
- **THEN** resolution does not throw, falls back to keep-nothing (`i + 1`), and records an `InvalidRetentionReference` with `reason="not_on_active_branch"`

#### Scenario: Self-reference or future entry ID is rejected
- **WHEN** a `CompactionEntry` at index `i` references its own ID or the ID of an entry at index `> i`
- **THEN** resolution does not throw, falls back to keep-nothing (`i + 1`), and records an `InvalidRetentionReference` with `reason="not_before_compaction"`

#### Scenario: Non-message entry or Assistant/ToolResult message is rejected
- **WHEN** a `CompactionEntry` at index `i` references a non-`MessageEntry` (such as `ModelChangeEntry`, `ThinkingLevelChangeEntry`, `CustomMessageEntry`, `SessionInfoEntry`, or an earlier `CompactionEntry`) or a `MessageEntry` containing an `AssistantMessage` or `ToolResultMessage`
- **THEN** resolution does not throw, falls back to keep-nothing (`i + 1`), and records an `InvalidRetentionReference` (`reason="not_message_entry"` or `"not_user_message"`)

#### Scenario: Earlier compaction or fallback prevents later compaction from reviving discarded range
- **WHEN** a first compaction either keeps nothing, retains from index `t`, or falls back to keep-nothing due to an invalid reference, and a later compaction at index `i2` references a `UserMessage` at an index strictly before the resulting `effective_start_index`
- **THEN** the later compaction is rejected with `reason="before_previous_boundary"` and falls back to `effective_start_index = i2 + 1` without reviving the discarded entries

### Requirement: Resolution is pure across branch switches and performs no mutation or file writes
`resolve_retention_boundary` SHALL NOT mutate the input sequence or any `SessionEntry` objects, SHALL NOT write or modify any session files on disk, and SHALL reflect the currently active branch after `Session.move_to()` branch switches.

#### Scenario: Branch switches resolve independently without mutating entries or writing files
- **WHEN** a persisted `Session` switches between branches via `move_to()` (including navigating to an ancestor before a compaction or between branches with different consecutive compactions) and `resolve_retention_boundary(session.active_entries)` is invoked
- **THEN** each branch resolves according to its own active entries, no `SessionEntry` objects are mutated, and the session file on disk is byte-for-byte unchanged
