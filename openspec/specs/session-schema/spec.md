# session-schema Specification

## Purpose

Defines session schema versioning (versions 1 and 2), strict header version validation on load, entry-key-based deserialization and explicit-null serialization of compaction entries, and mixed v1/v2 compatibility so new compactions are rejected by legacy v1 readers while remaining readable alongside legacy entries.

## Requirements

### Requirement: New sessions write schema version 2
Every newly created session header SHALL default to integer schema version `2` (`CURRENT_VERSION = 2`) and persist `"version": 2` in its JSONL header line.

#### Scenario: Creating and persisting a new session writes version 2
- **WHEN** a new session is created via `Session.create()` and persisted to disk
- **THEN** the serialized JSONL header line contains `"version": 2` and reloads with `version == 2`

### Requirement: Session header version validation accepts only integers 1 and 2
Session header validation and `Session.load()` SHALL accept only integer versions `1` and `2`, and SHALL reject booleans, non-integer types, and out-of-range integers (including `0` and `3`) with `ValueError`, naming the session file when loading from disk.

#### Scenario: Valid integer versions 1 and 2 load successfully
- **WHEN** a session file header has integer `"version": 1` or `"version": 2`
- **THEN** `Session.load()` succeeds and preserves the header's version without rewriting it

#### Scenario: Unsupported integer versions fail with ValueError naming the file
- **WHEN** `Session.load()` reads a session file whose header version is `0`, `-1`, or `3`
- **THEN** `Session.load()` raises `ValueError` whose message includes the session file path

#### Scenario: Boolean and non-integer header versions are rejected
- **WHEN** a session header has `"version": true`, `"version": false`, `"version": "2"`, `"version": 2.0`, or `"version": null`
- **THEN** header validation rejects it and `Session.load()` raises `ValueError` whose message includes the session file path

### Requirement: CompactionEntry format detection is determined by entry keys
`CompactionEntry` deserialization SHALL determine the entry format from the entry's own keys rather than the session header version, giving precedence to `"kept_from_entry_id"` over legacy `"first_kept_entry_id"` and rejecting missing keys or invalid types.

#### Scenario: kept_from_entry_id key with string or null is decoded directly
- **WHEN** a compaction entry JSON object contains `"kept_from_entry_id"` set to a string (including an empty string) or `null`
- **THEN** it decodes as a `CompactionEntry` with `kept_from_entry_id` equal to that string or `None`, regardless of whether the session header version is `1` or `2`

#### Scenario: kept_from_entry_id wins when both keys are present
- **WHEN** a compaction entry JSON object contains both `"kept_from_entry_id"` (set to `null` or a string) and `"first_kept_entry_id"`
- **THEN** `"kept_from_entry_id"` takes precedence and determines the decoded `kept_from_entry_id` value

#### Scenario: Legacy first_kept_entry_id alone decodes to keep nothing
- **WHEN** a compaction entry JSON object omits `"kept_from_entry_id"` and contains `"first_kept_entry_id"` set to a string
- **THEN** it decodes as a `CompactionEntry` with `kept_from_entry_id = None`

#### Scenario: Legacy first_kept_entry_id with null or non-string value is rejected
- **WHEN** a compaction entry JSON object omits `"kept_from_entry_id"` and contains `"first_kept_entry_id"` set to `null`, a boolean, an integer, a list, or an object
- **THEN** validation fails with a validation error

#### Scenario: Invalid kept_from_entry_id type or missing both keys is rejected
- **WHEN** a compaction entry JSON object omits both `"kept_from_entry_id"` and `"first_kept_entry_id"`, or provides `"kept_from_entry_id"` as a boolean, integer, list, or object
- **THEN** validation fails with a validation error

### Requirement: CompactionEntry serialization emits kept_from_entry_id and omits legacy key
Serializing any `CompactionEntry` SHALL always emit `"kept_from_entry_id"` (including explicit `null` when `None`) and SHALL omit `"first_kept_entry_id"`, causing legacy v1 readers that require `"first_kept_entry_id"` to reject both null and non-null v2 compaction entries.

#### Scenario: Serialized CompactionEntry emits explicit null and omits legacy key
- **WHEN** a `CompactionEntry` with `kept_from_entry_id=None` is serialized to JSON
- **THEN** the JSON object contains `"kept_from_entry_id": null`, does not contain `"first_kept_entry_id"`, and fails validation against a v1 required-field compaction schema

#### Scenario: Serialized CompactionEntry emits non-null string and omits legacy key
- **WHEN** a `CompactionEntry` with `kept_from_entry_id="msg-1"` is serialized to JSON
- **THEN** the JSON object contains `"kept_from_entry_id": "msg-1"`, does not contain `"first_kept_entry_id"`, and fails validation against a v1 required-field compaction schema

### Requirement: Mixed v1 and v2 compaction entries reload cleanly
A session file with a v1 header containing both legacy `"first_kept_entry_id"` compaction entries and newly appended v2 `"kept_from_entry_id"` compaction entries (both `null` and non-null string) SHALL reload with all decoded compaction fields intact.

#### Scenario: v1 session with legacy and new compaction entries reloads with unchanged header and exact prefix
- **WHEN** a v1 session file containing a legacy `"first_kept_entry_id"` compaction entry is loaded via `Session.load()`, new compaction entries with `kept_from_entry_id=None` and a non-null string ID are appended, and the file is reloaded via `Session.load()`
- **THEN** the original file bytes remain an exact prefix, the header on disk remains `"version": 1`, the legacy entry decodes with `kept_from_entry_id=None`, the new null entry decodes with `kept_from_entry_id=None`, and the new non-null entry decodes with its exact string ID
