# session-schema-v2 Specification

## Purpose

Defines the version-2 session persistence format. Covers header `version = 2` with `Session.load` accepting versions 1 through 2, entry-shape discrimination for `CompactionEntry` retention via `kept_from_entry_id`, safe keep-nothing fallback with deduplicated warnings for unresolved retention targets, and reconstruction of the active compacted view preserving retained recent turns across reloads and legacy-version sessions.

## Requirements

### Requirement: Session header schema version 2 and load validation
Newly created sessions SHALL persist `version = 2` (`CURRENT_VERSION = 2`) in `SessionHeader`. `Session.load` SHALL accept only header versions `1` and `2`, and SHALL raise an explicit `ValueError` for any session file with `version < 1` or `version > 2`. The version check SHALL run as soon as the header line is parsed, before entry lines are validated.

#### Scenario: Newly created session persists version 2
- **WHEN** a new session is created via `Session.create` and persisted to disk
- **THEN** the JSONL header line contains `"version": 2`

#### Scenario: Unsupported header versions fail Session.load
- **WHEN** `Session.load` reads a JSONL file whose header has `version = 0` or `version = 3` (or `999`)
- **THEN** `Session.load` raises `ValueError` before validating any compaction entry shape

#### Scenario: Legacy version 1 sessions remain loadable
- **WHEN** `Session.load` reads a valid `version = 1` JSONL file
- **THEN** loading succeeds without error

### Requirement: Entry-shape discrimination and serialization for CompactionEntry
`CompactionEntry` retention semantics SHALL be determined per entry by key presence rather than header version. New records SHALL always serialize `"kept_from_entry_id"` (string or `null`) and omit `"first_kept_entry_id"`; on load, `kept_from_entry_id` wins when both keys exist, legacy `first_kept_entry_id`-only entries mean keep-nothing, and entries missing both keys fail validation.

#### Scenario: New compaction entry serializes kept_from_entry_id including null and omits first_kept_entry_id
- **WHEN** a `CompactionEntry` is serialized with `kept_from_entry_id = None` or a string entry ID
- **THEN** the JSON object contains `"kept_from_entry_id"` (as `null` or the string ID) and does not contain `"first_kept_entry_id"`

#### Scenario: Older v1 schema rejects new-format compaction entries
- **WHEN** a new-format `CompactionEntry` JSON payload (whether `kept_from_entry_id` is a string or `null`) is validated against the legacy v1 schema requiring `first_kept_entry_id: str`
- **THEN** validation fails with a missing-field error

#### Scenario: Mixed v1 header with appended v2 compaction entry preserves retained messages
- **WHEN** a `version = 1` session is resumed, a new v2 `CompactionEntry` with a valid `kept_from_entry_id` is appended, and the session is reloaded from disk
- **THEN** `loaded.messages` retains the messages starting from `kept_from_entry_id` while any earlier legacy `first_kept_entry_id`-only compaction entry is treated as keep-nothing

#### Scenario: Entry missing both retention keys fails validation
- **WHEN** `Session.load` reads a `compaction` JSONL line containing neither `"kept_from_entry_id"` nor `"first_kept_entry_id"`
- **THEN** loading fails with a validation error

#### Scenario: Both keys present prefers kept_from_entry_id
- **WHEN** `Session.load` reads a `compaction` JSONL line containing both `"kept_from_entry_id"` and `"first_kept_entry_id"`
- **THEN** `"kept_from_entry_id"` determines retention and `"first_kept_entry_id"` is ignored

### Requirement: Safe fallback for invalid kept_from_entry_id targets
When resolving the compacted view on `active_entries`, if a `CompactionEntry` has a non-null `kept_from_entry_id` that does not resolve to a `MessageEntry` containing a `UserMessage` within the valid prior compacted view range before that `CompactionEntry`, `Session` SHALL log a warning (deduplicated per compaction entry and target) and fall back to keep-nothing without crashing `Session.load` or `Session.messages`.

#### Scenario: Unresolved or non-UserMessage kept_from_entry_id warns and falls back to keep-nothing
- **WHEN** a `CompactionEntry` references an unknown entry ID, an entry after the compaction, an entry prior to the previous compaction's effective kept start, or a `ToolResultMessage` / `AssistantMessage` entry
- **THEN** `Session.load` succeeds, logs a warning, and `session.messages` contains only the synthetic summary pair plus messages appended after the compaction entry

#### Scenario: Repeated view resolution does not spam duplicate warnings
- **WHEN** `compacted_view_items()` or `Session.messages` is evaluated multiple times for the same invalid `kept_from_entry_id`
- **THEN** the warning is logged once per `(compaction entry id, kept_from_entry_id)` pair per `Session` instance
