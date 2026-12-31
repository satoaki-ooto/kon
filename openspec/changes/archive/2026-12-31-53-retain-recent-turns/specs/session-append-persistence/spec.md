# Spec Delta

## MODIFIED Requirements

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

## ADDED Requirements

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
