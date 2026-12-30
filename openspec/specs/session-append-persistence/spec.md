# session-append-persistence Specification

## Purpose

Enforces byte-preserving append-only JSONL persistence for existing and resumed v1 sessions while preserving delayed initial writes for fresh sessions, repairing missing trailing newlines, preventing headerless logs on missing or empty destinations, and rolling back or latching failed appends without marking unconfirmed entries as persisted.

## Requirements

### Requirement: Byte-preserving append-only persistence for existing and resumed sessions
After a session is loaded from disk or already flushed, every successful persistence operation SHALL preserve the existing file's bytes as an exact prefix and SHALL append each newly added entry once in the current v1 JSONL format without rewriting prior records.

#### Scenario: Hand-written v1 fixture preserves exact byte prefix across append, repeated ensure_persisted, and reload
- **WHEN** a hand-written v1 JSONL fixture containing custom whitespace, a legacy compaction entry (`first_kept_entry_id`), and an extra unknown field is loaded via `Session.load()`, a new entry is appended, and `ensure_persisted()` is called multiple times
- **THEN** the file on disk begins with the exact original fixture bytes, contains the appended entry once, and reloads via `Session.load()` with all original and appended entry IDs in order and no duplicates

#### Scenario: Ordinary append on a resumed session writes only new entries
- **WHEN** a persisted session containing user and assistant messages is loaded and additional entries are appended
- **THEN** the original file bytes remain an exact prefix and each new entry is appended once in order

#### Scenario: Resumed session with no assistant reply yet appends without rewriting
- **WHEN** a persisted session file containing a header and only non-assistant entries (no `AssistantMessage`) is loaded, a `UserMessage` is appended, and an `AssistantMessage` is later appended
- **THEN** the `UserMessage` is written to disk immediately after its own append (before any subsequent `AssistantMessage` is appended), the original file bytes remain an exact prefix throughout both appends, and all entries reload in order without duplicates

#### Scenario: Compaction before the next assistant reply appends without rewriting
- **WHEN** a resumed session appends a `CompactionEntry` before any new `AssistantMessage` and later appends an `AssistantMessage`
- **THEN** the `CompactionEntry` is written to disk immediately after its own append (before any subsequent `AssistantMessage` is appended), both entries are appended incrementally without rewriting prior bytes, and the exact original byte prefix and ordered IDs are preserved on reload

#### Scenario: Handoff source-session flush preserves original bytes and appends forward link once
- **WHEN** a loaded source session appends a `handoff_forward_link` custom message and calls `ensure_persisted()` (as performed by `ConversationRuntime.create_handoff()`)
- **THEN** the original source-session bytes remain an exact prefix, the `handoff_forward_link` entry is appended once, and repeated `ensure_persisted()` calls do not modify the file

### Requirement: Delayed initial persistence for new sessions
A newly created persistent session SHALL defer creating its session file until the first `AssistantMessage` is appended, a `LeafEntry` is appended, or `ensure_persisted()` is explicitly called, and SHALL append incrementally after that initial write.

#### Scenario: Fresh session defers file creation until assistant message or leaf entry
- **WHEN** a new session is created via `Session.create()` and only non-assistant entries (`UserMessage`, `CustomMessageEntry`, `ModelChangeEntry`, `CompactionEntry`) are appended
- **THEN** no session file is created on disk until an `AssistantMessage` or `LeafEntry` is appended, at which point the header and all buffered entries are written once

#### Scenario: Fresh session persists on explicit ensure_persisted and appends incrementally afterward
- **WHEN** a new session appends pre-assistant entries, calls `ensure_persisted()`, and subsequently appends additional entries
- **THEN** `ensure_persisted()` creates the file with header and buffered entries, and subsequent appends preserve those initial bytes as an exact prefix without rewriting the file

#### Scenario: Non-persistent session never writes to disk
- **WHEN** a session is created with `persist=False` and entries are appended or `ensure_persisted()` is called
- **THEN** no file is created or written

### Requirement: Missing trailing newline separator handling
Before appending to a non-empty existing session file whose final byte is not `\n`, the system SHALL insert a single `\n` separator before the first appended JSON record.

#### Scenario: Appending to a file missing a trailing newline preserves prefix and reloads both records
- **WHEN** a valid v1 session file whose final JSON record has no trailing newline is loaded and a new entry is appended
- **THEN** the file on disk begins with the exact original bytes followed by `\n` and the appended record, and reloading via `Session.load()` returns both the last original record and the newly appended record intact

### Requirement: Missing or empty destination and header integrity
The system SHALL never create a headerless JSONL session file when a persisted session's destination is missing or empty, or when no session header is available.

#### Scenario: Missing destination on a flushed session with a header recovers via full write
- **WHEN** a flushed or loaded session whose `self._header` is present has its backing file deleted and then appends an entry or calls `ensure_persisted()`
- **THEN** the session writes a complete JSONL file beginning with the header followed by all in-memory entries (never a headerless log) and reloads cleanly via `Session.load()`

#### Scenario: Empty destination on a flushed session with a header recovers via full write
- **WHEN** a flushed or loaded session whose `self._header` is present has its backing file truncated to zero bytes and then appends an entry or calls `ensure_persisted()`
- **THEN** the session writes a complete JSONL file beginning with the header followed by all in-memory entries (never a headerless log) and reloads cleanly via `Session.load()`

#### Scenario: Missing header blocks persistence and surfaces failure
- **WHEN** a session without a header (`self._header is None`) attempts an initial write or encounters a missing or empty destination on append or `ensure_persisted()`
- **THEN** persistence raises `RuntimeError`, does not create or write a headerless log, and does not advance persisted entry tracking

### Requirement: Write and flush failure safety
Every persistence write SHALL flush before updating persistence tracking state, and any write or flush error SHALL be surfaced to the caller without reporting unconfirmed entries as persisted.

#### Scenario: Failed write or flush during append does not mark entries persisted
- **WHEN** appending a new entry to a flushed session raises `OSError` during `write()` or `flush()`
- **THEN** the `OSError` propagates to the caller and the session's persisted entry count remains unchanged so the unconfirmed entry is not treated as persisted

#### Scenario: Failed write or flush during initial write keeps session unflushed
- **WHEN** an initial write (via `_persist_entry()` or `ensure_persisted()`) raises `OSError` during `write()` or `flush()`
- **THEN** the `OSError` propagates to the caller, the session remains unflushed, and the persisted entry count remains zero

#### Scenario: Failed recovery write is retried as a full write
- **WHEN** a flushed session encounters a missing or empty destination and the recovery `_write_all()` fails partway with `OSError`, and a subsequent `ensure_persisted()` or append retries
- **THEN** the failed recovery leaves `_needs_full_write` set, the retry performs a full write containing the header and all in-memory entries (never only appended entries), and the file reloads cleanly via `Session.load()`

#### Scenario: Partial append is rolled back to original bytes on write or flush failure
- **WHEN** appending to a flushed session writes partial data (such as one full record) and then raises `OSError` during `write()` or `flush()`
- **THEN** the file is truncated back to its exact pre-append byte length after closing, the original `OSError` propagates, the persisted entry count remains unchanged, and a subsequent retry via `ensure_persisted()` reloads with all entries in order and no duplicate IDs

#### Scenario: Failed rollback latches persistence and blocks subsequent writes
- **WHEN** a partial append raises `OSError` and the subsequent `os.truncate()` rollback also raises `OSError`
- **THEN** persistence raises `RuntimeError` chained from the original `OSError`, latches `_append_blocked`, and every subsequent append or `ensure_persisted()` raises `RuntimeError` without opening or modifying the session file
