# session-persistence Specification

## Purpose

Defines append-only JSONL session header versioning (v1 and v2), strict version validation, and shape-based `CompactionEntry` compatibility and serialization for `kon` sessions.

## Requirements

### Requirement: Session header version defaults to 2 and validates supported versions
New sessions SHALL write `"version": 2` in their `SessionHeader`. Loading a session SHALL accept header versions `1` and `2`, and SHALL raise `ValueError` for `0`, `3`, negative values, booleans, or any other unsupported version.

#### Scenario: New session writes version 2
- **WHEN** a new session is created and persisted to JSONL
- **THEN** the serialized header line contains `"version": 2`

#### Scenario: Loading supported versions 1 and 2 succeeds
- **WHEN** a session JSONL file with header `"version": 1` or `"version": 2` is loaded
- **THEN** `Session.load()` succeeds without error and preserves the session entries

#### Scenario: Header without a version key loads as version 2
- **WHEN** a session JSONL file has a header object with no `"version"` key
- **THEN** `Session.load()` succeeds and the loaded header defaults to `version == 2`

#### Scenario: Loading unsupported version raises ValueError
- **WHEN** a session JSONL file with header `"version": 0`, `"version": 3`, a negative integer, or a non-integer/boolean version is loaded
- **THEN** `Session.load()` raises `ValueError`

#### Scenario: Session listing skips unsupported version files
- **WHEN** `Session.list()` scans a sessions directory containing a file with an unsupported header version (such as `0` or `3`) alongside valid sessions
- **THEN** `Session.build_session_info()` rejects the unsupported file with `ValueError` and `Session.list()` skips it while returning valid sessions

### Requirement: CompactionEntry discriminates format by key presence
Deserializing a `CompactionEntry` SHALL select the entry format by key presence rather than header version: `"kept_from_entry_id"` (string or `null`) MUST win whenever present, legacy `"first_kept_entry_id"` alone MUST be a string and normalize to `None`, and missing keys or invalid types MUST raise `ValueError`.

#### Scenario: New format with non-null string kept_from_entry_id
- **WHEN** a compaction entry JSON object contains `"kept_from_entry_id": "msg-42"`
- **THEN** validation succeeds with `entry.kept_from_entry_id == "msg-42"`

#### Scenario: New format with explicit null kept_from_entry_id
- **WHEN** a compaction entry JSON object contains `"kept_from_entry_id": null`
- **THEN** validation succeeds with `entry.kept_from_entry_id is None`

#### Scenario: kept_from_entry_id wins when both keys are present
- **WHEN** a compaction entry JSON object contains both `"kept_from_entry_id"` (either `"msg-42"` or `null`) and `"first_kept_entry_id": "legacy-id"`
- **THEN** validation succeeds using the `"kept_from_entry_id"` value and ignores `"first_kept_entry_id"`

#### Scenario: Legacy first_kept_entry_id alone means keep nothing
- **WHEN** a compaction entry JSON object contains only `"first_kept_entry_id"` with a string value (such as `"msg-1"` or `""`)
- **THEN** validation succeeds and normalizes `entry.kept_from_entry_id` to `None`

#### Scenario: Missing both keys is rejected
- **WHEN** a compaction entry JSON object contains neither `"kept_from_entry_id"` nor `"first_kept_entry_id"`
- **THEN** validation fails by raising `ValueError`

#### Scenario: Invalid value types are rejected
- **WHEN** `"kept_from_entry_id"` is neither a string nor `null` (such as an integer, boolean, or list), or legacy `"first_kept_entry_id"` alone is `null` or a non-string
- **THEN** validation fails by raising `ValueError`

### Requirement: New CompactionEntry serialization omits legacy key and breaks v1 readers explicitly
Serializing a `CompactionEntry` SHALL always include the `"kept_from_entry_id"` key (including explicit `null` when `kept_from_entry_id is None`) and SHALL omit `"first_kept_entry_id"`. Both serialized variants (`null` and string) MUST fail validation under a v1 schema that requires `"first_kept_entry_id": str`.

#### Scenario: Keep-nothing entry serializes explicit null and omits legacy key
- **WHEN** a `CompactionEntry` with `kept_from_entry_id=None` is serialized to JSON
- **THEN** the JSON object contains `"kept_from_entry_id": null` and does not contain `"first_kept_entry_id"`

#### Scenario: Retained-ID entry serializes string and omits legacy key
- **WHEN** a `CompactionEntry` with `kept_from_entry_id="msg-42"` is serialized to JSON
- **THEN** the JSON object contains `"kept_from_entry_id": "msg-42"` and does not contain `"first_kept_entry_id"`

#### Scenario: Legacy v1 reader schema rejects both new variants
- **WHEN** a v1 compaction schema fixture requiring `first_kept_entry_id: str` validates serialized JSON from either new variant (`kept_from_entry_id=None` or `kept_from_entry_id="msg-42"`)
- **THEN** validation fails with a missing required field error

### Requirement: Loaded v1 sessions preserve original JSONL bytes and header on append
Any persistence of a loaded persisted v1 session—including incremental appends, `Session.ensure_persisted()`, and the first write of entries added before the first assistant message—SHALL tail-append only unpersisted entries without rewriting the original v1 header or prior JSONL bytes, and reloading the file SHALL succeed.

#### Scenario: Load v1, append new entries, and reload with intact prefix bytes
- **WHEN** a persisted v1 session JSONL file (with header `"version": 1` and existing messages/legacy compaction entry) is loaded, new entries including a new `CompactionEntry` are appended, and the file is reloaded
- **THEN** the file bytes begin with the exact original v1 JSONL bytes, the header remains `"version": 1`, the appended compaction line contains `"kept_from_entry_id"` without `"first_kept_entry_id"`, and `Session.load()` reloads all entries cleanly

#### Scenario: Handoff flush on a loaded v1 session preserves original bytes and legacy compaction line
- **WHEN** a persisted v1 session JSONL file containing a legacy compaction entry (`"first_kept_entry_id"`) is loaded, `append_custom_message(...)` is called, and `Session.ensure_persisted()` is invoked
- **THEN** the file bytes start with the exact original v1 JSONL bytes, the header remains `"version": 1`, and the legacy compaction line still contains `"first_kept_entry_id"`

#### Scenario: Loaded v1 session with no assistant message preserves prefix on first assistant write
- **WHEN** a persisted v1 session JSONL file containing a header and a custom message (with no assistant message) is loaded, and a user message followed by an assistant message are appended
- **THEN** the file bytes start with the exact original v1 JSONL bytes and reloading the session returns all entries in order

### Requirement: Production compaction producers emit keep-nothing entries
Auto-compaction in `Agent` and manual compaction in `ConversationRuntime` SHALL call `Session.append_compaction()` with `kept_from_entry_id=None`, preserving existing keep-nothing compacted message views until retention is integrated in B2.

#### Scenario: Auto and manual compaction emit keep-nothing entries
- **WHEN** `Agent._check_compaction()` or `ConversationRuntime.compact_now()` appends a compaction entry
- **THEN** the persisted `CompactionEntry` has `kept_from_entry_id is None` and `Session.messages` contains only the synthetic summary pair followed by messages appended after the compaction entry
