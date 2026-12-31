# session-append-persistence Specification

## Purpose

Enforces byte-preserving append-only JSONL persistence for existing and resumed v1 sessions while preserving delayed initial writes for fresh sessions, repairing missing trailing newlines, failing fast when a flushed session's destination is missing or empty without creating headerless logs, and rolling back or latching failed appends without marking unconfirmed entries as persisted.

## Requirements

### Requirement: Byte-preserving append-only persistence for existing and resumed sessions
After a session is loaded from disk or already flushed, every successful persistence operation SHALL preserve the existing file's bytes as an exact prefix and SHALL append each newly added entry once in the current v2 JSONL format without rewriting prior records or the existing session header.

#### Scenario: Hand-written v1 fixture preserves exact byte prefix across append, repeated ensure_persisted, and reload
- **WHEN** a hand-written v1 JSONL fixture containing custom whitespace, a legacy compaction entry (`first_kept_entry_id`), and an extra unknown field is loaded via `Session.load()`, a new entry is appended, and `ensure_persisted()` is called multiple times
- **THEN** the file on disk begins with the exact original fixture bytes, retains `"version": 1` in its header, contains the appended entry once, and reloads via `Session.load()` with all original and appended entry IDs in order and no duplicates

#### Scenario: Ordinary append on a resumed session writes only new entries
- **WHEN** a persisted session containing user and assistant messages is loaded and additional entries are appended
- **THEN** the original file bytes remain an exact prefix and each new entry is appended once in order

#### Scenario: Resumed session with no assistant reply yet appends without rewriting
- **WHEN** a persisted session file containing a header and only non-assistant entries (no `AssistantMessage`) is loaded, a `UserMessage` is appended, and an `AssistantMessage` is later appended
- **THEN** the `UserMessage` is written to disk immediately after its own append (before any subsequent `AssistantMessage` is appended), the original file bytes remain an exact prefix throughout both appends, and all entries reload in order without duplicates

#### Scenario: Compaction before the next assistant reply appends without rewriting
- **WHEN** a resumed v1 session appends a new `CompactionEntry` (serialized with `kept_from_entry_id` and without `first_kept_entry_id`) before any new `AssistantMessage` and later appends an `AssistantMessage`
- **THEN** the `CompactionEntry` is written to disk immediately after its own append (before any subsequent `AssistantMessage` is appended), both entries are appended incrementally without rewriting prior bytes or the v1 header, and the exact original byte prefix and ordered IDs are preserved on reload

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
The system SHALL fail fast with `OSError` when a flushed or resumed session's destination file is missing or empty, never creating a headerless JSONL file or marking pending entries as persisted, and SHALL raise `RuntimeError` when an initial write is attempted without a session header.

#### Scenario: Missing destination on a flushed session fails fast without creating a file
- **WHEN** a flushed or loaded session has its backing file deleted and then appends an entry or calls `ensure_persisted()`
- **THEN** persistence raises `OSError`, no file is created at the destination (never a headerless log), and persisted entry tracking remains unchanged so pending entries stay unpersisted

#### Scenario: Empty destination on a flushed session fails fast without writing
- **WHEN** a flushed or loaded session has its backing file truncated to zero bytes and then appends an entry or calls `ensure_persisted()`
- **THEN** persistence raises `OSError`, the file remains zero bytes (never a headerless log), and persisted entry tracking remains unchanged so pending entries stay unpersisted

#### Scenario: Missing header blocks initial persistence and surfaces failure
- **WHEN** a session without a header (`self._header is None`) attempts an initial write via append or `ensure_persisted()`
- **THEN** persistence raises `RuntimeError`, does not create or write a headerless log, and does not advance persisted entry tracking

### Requirement: Write and flush failure safety
Every persistence write SHALL flush before updating persistence tracking state, and any write or flush error SHALL be surfaced to the caller without reporting unconfirmed entries as persisted.

#### Scenario: Failed write or flush during append does not mark entries persisted
- **WHEN** appending a new entry to a flushed session raises `OSError` during `write()` or `flush()`
- **THEN** the `OSError` propagates to the caller and the session's persisted entry count remains unchanged so the unconfirmed entry is not treated as persisted

#### Scenario: Failed write or flush during initial write keeps session unflushed
- **WHEN** an initial write (via `_persist_entry()` or `ensure_persisted()`) raises `OSError` during `write()` or `flush()`
- **THEN** the `OSError` propagates to the caller, the session remains unflushed, and the persisted entry count remains zero

#### Scenario: Partial append is rolled back to original bytes on write or flush failure
- **WHEN** an ordinary retryable append to a flushed session writes partial data (such as one full record) and then raises `OSError` during `write()` or `flush()`
- **THEN** the file is truncated back to its exact pre-append byte length after closing, the original `OSError` propagates, the persisted entry count remains unchanged, and a subsequent retry via `ensure_persisted()` reloads with all entries in order and no duplicate IDs

#### Scenario: Failed rollback latches persistence and blocks subsequent writes
- **WHEN** a partial append raises `OSError` and the subsequent `os.truncate()` rollback also raises `OSError`
- **THEN** persistence raises `RuntimeError` chained from the original `OSError`, latches `_append_blocked`, and every subsequent append or `ensure_persisted()` raises `RuntimeError` without opening or modifying the session file

### Requirement: Confirmation of compaction and its optional continuation
Automatic and manual compaction SHALL publish each new entry only after its own save succeeds, including explicit persistence for buffered file-backed sessions. An in-memory append suffices for non-persistent sessions. On failure the session SHALL exclude the unconfirmed entry from active history, ID lookup and later saves while preserving prior entries and the previous leaf.

#### Scenario: Manual compaction before first assistant reply
- **WHEN** a fresh persistent session with buffered user input successfully completes manual compaction
- **THEN** the file already reloads with that input and one compaction before another reply, while ordinary buffered appends retain their delayed initial write behavior

#### Scenario: Failed save cannot leak through a later append
- **WHEN** a compaction save fails before writing or a write or flush fails and byte rollback succeeds
- **THEN** the error surfaces, original bytes and prior view remain intact and the failed ID is absent from branch lookup and pending entries
- **AND** an unrelated successful append and repeated explicit saves preserve prior pending entries, parent links and original bytes as a prefix, with no failed compaction on reload

#### Scenario: Failed initial persistence
- **WHEN** explicit first persistence during compaction fails
- **THEN** the error propagates, previous buffered entries remain unconfirmed and the attempted compaction is absent from memory and future save payloads

#### Scenario: Failed continuation rolls back independently
- **WHEN** a continuation write fails after compaction succeeds and byte rollback succeeds
- **THEN** the compaction remains the active leaf and reload shows it once with the same boundary and no failed continuation, including after a later unrelated save

#### Scenario: Rollback failure preserves the write block
- **WHEN** rollback of either append fails and file contents become uncertain
- **THEN** the session exposes the last confirmed compaction state in memory, reports the chained error and blocks subsequent persistence without reopening, rewriting or retrying the file
