# Proposal

## Why

Currently, `Session.ensure_persisted()` unconditionally rewrites the entire JSONL file via `_write_all()`, and `Session._persist_entry()` also falls back to `_write_all()` whenever a resumed session has unpersisted entries before an assistant message (or before a `LeafEntry`). Rewriting an already-loaded session file destroys its original bytes—normalizing whitespace, stripping unknown fields on reload/dump, and rewriting legacy v1 entries. Resuming or handing off an existing v1 session must preserve its on-disk bytes as an exact prefix and append only new entries once (Issue #66, Part of #39 Phase 1 Step 3/4 · B1a), establishing a safe append-only persistence foundation before schema v2 (#48).

## What Changes

- Refactor `Session._persist_entry()`, `Session.ensure_persisted()`, and the initial/append write helpers in `src/kon/session.py` using the existing v1 entry format.
- Preserve delayed first write for brand-new unflushed sessions (no file created until the first `AssistantMessage`, `LeafEntry`, or explicit `ensure_persisted()`).
- For already-persisted or resumed sessions, append only pending entries (`_entries[_persisted_entries_count:]`) without rewriting existing bytes, including ordinary appends, resumed sessions with no assistant reply yet, compactions before the next assistant reply, repeated `ensure_persisted()` calls, and handoff source-session flushes.
- Check the final byte of non-empty existing files before appending; if the last record lacks a trailing `\n`, prepend a newline separator so both the existing and appended records reload cleanly.
- Guard against missing or empty (zero-byte) destinations so append-only writes never create headerless JSONL logs; recover via a full write with header when `self._header` is available, and surface a `RuntimeError` when safe recovery is unavailable (no header).
- Flush explicitly before advancing `_flushed` or `_persisted_entries_count` so failed writes or flushes surface errors and never report unconfirmed entries as persisted.
- Add focused regression tests in `tests/test_session_persistence.py`.

### Out of Scope

- Schema v2 (`CURRENT_VERSION = 2`, header version range validation, `kept_from_entry_id`) — deferred to #48.
- Compaction caller migration (`src/kon/loop.py`, `src/kon/runtime.py`) and mixed-format v1/v2 integration — deferred to #48.
- Compaction boundary resolution and recent-context view construction (`Session.messages`) — separate steps under #39.
- Full crash recovery (e.g., `fsync`, power-loss durability, atomic temp-file replacement) and concurrent multi-writer locking.

## Capabilities

### New Capabilities
- `session-append-persistence`: Byte-preserving append-only JSONL persistence for existing and resumed v1 sessions, delayed initial writes for fresh sessions, trailing newline separator repair, headerless-log prevention on missing/empty destinations, and safe write/flush failure handling.

### Modified Capabilities
<!-- None: no existing session persistence spec in openspec/specs/. -->

## Impact

- **Core module**: `src/kon/session.py` (`Session._persist_entry`, `Session.ensure_persisted`, `Session._write_all`, and private append/separator helpers).
- **Callers (verified, no changes required)**: `src/kon/runtime.py` (`ConversationRuntime.create_handoff` calls `ensure_persisted()` on both new and source sessions; benefits automatically from append-only flush).
- **Tests**: `tests/test_session_persistence.py`.
