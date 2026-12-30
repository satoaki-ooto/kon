# Design

## Context

See `proposal.md` for motivation and scope (Issue #66, Part of #39 Phase 1 Step 3/4 · B1a).

Current behavior in `src/kon/session.py` (commit `a0d1780`):
- `Session.load()` sets `_flushed = True` and `_persisted_entries_count = len(entries)`.
- `Session.ensure_persisted()` unconditionally calls `self._write_all()`, opening `self._session_file` in `"w"` mode and re-serializing `self._header` and every entry in `self._entries`. Because `ConversationRuntime.create_handoff()` calls `source_session.ensure_persisted()`, every handoff rewrites the entire source session file.
- `Session._persist_entry()` checks `has_assistant` even when `_flushed == True`. On a resumed session without an assistant message yet, appending a `UserMessage`, `CompactionEntry`, or `CustomMessageEntry` is skipped (`_persisted_entries_count` lags behind `len(self._entries)`), and a later `AssistantMessage` or `LeafEntry` hits `self._persisted_entries_count < len(self._entries) - 1`, triggering `_write_all()` and overwriting the existing file.
- Incremental appends open `self._session_file` in `"a"` mode without checking whether the file exists, is non-empty, or ends with `\n`, and without calling `f.flush()` explicitly before incrementing `_persisted_entries_count`. If the destination was deleted or truncated to 0 bytes, `"a"` silently creates a headerless JSONL log. If the last record lacks a trailing `\n`, the first appended JSON object concatenates onto the same line and corrupts both records. If `self._header` is `None`, `_write_all()` also writes a headerless file.

## Goals / Non-Goals

**Goals:**
- Preserve the exact original byte prefix of any loaded or already-flushed session file across all subsequent appends, repeated `ensure_persisted()` calls, compactions before the next assistant reply, and handoff source-session flushes.
- Keep delayed first write unchanged for brand-new unflushed sessions (`Session.create()`).
- Insert a `\n` separator before the first appended record when an existing non-empty file does not end with `\n`.
- Prevent headerless JSONL logs when a destination is missing or empty, or when `self._header` is `None`.
- Surface write/flush errors and never advance `_flushed` or `_persisted_entries_count` for unconfirmed entries.

**Non-Goals:**
- Schema v2 (`CURRENT_VERSION = 2`), header version validation, or `kept_from_entry_id` (#48).
- Compaction caller migration, mixed-format v1/v2 integration, boundary resolution, or view construction (#48 and sibling #39 issues).
- Full crash recovery (`fsync`, power-loss durability, atomic temp-file swaps) or concurrent-writer file locking.

## Inherited decisions

- From Phase 1 Design Doc (`docs/design/2026-12-29_designdocs-compaction-and-prefix-cache.md`, Section 1 & Key Decisions): Sessions use an append-only JSONL log so resuming an existing v1 session and appending new entries never rewrites historical lines. This change establishes that append-only persistence invariant on the current v1 schema before #48 builds schema v2 and mixed-format compaction entries on top of it.

## Decisions

### 1. Persistence state machine (`_flushed`, `_persisted_entries_count`, `_needs_full_write`, `_append_blocked`)
Track persistence state on `Session` with four fields:
- `_flushed: bool` — `False` after `Session.create()`, `True` after `Session.load()` or a completed `_write_all()`.
- `_persisted_entries_count: int` — number of prefix entries in `self._entries` confirmed written and flushed to disk (`0` on `create()`, `len(entries)` on `load()`).
- `_needs_full_write: bool = False` — set to `True` before calling `_write_all()` during missing/empty destination recovery, and cleared only after `_write_all()` succeeds so a failed recovery write is retried as a full write (never as a headerless append) even if a partial file was left on disk.
- `_append_blocked: bool = False` — latched to `True` if `os.truncate()` rollback fails after a partial append `OSError`, blocking all subsequent `_persist_existing()` writes until the session is reloaded via `Session.load()`.

Invariant: whenever `_flushed` is `True`, `_append_blocked` is `False`, `_needs_full_write` is `False`, and the destination file is intact (exists and non-empty), `self._entries[:self._persisted_entries_count]` is already on disk and MUST NOT be rewritten; only `pending = self._entries[self._persisted_entries_count:]` is ever appended.

### 2. `Session._persist_entry(entry)` contract
- If `not self._persist or not self._session_file`: return (no-op).
- **Branch A — Unflushed new session (`not self._flushed`)**:
  - Preserve delayed first write: check `has_assistant = any(isinstance(e, MessageEntry) and e.message.role == "assistant" for e in self._entries) or isinstance(entry, LeafEntry)`.
  - If `not has_assistant`: return without creating the file.
  - Otherwise: call `self._write_all()` and, only after it returns without error, set `self._flushed = True` and `self._persisted_entries_count = len(self._entries)`.
- **Branch B — Already-flushed or resumed session (`self._flushed`)**:
  - Do NOT gate on `has_assistant`. Every entry appended to an already-persisted/resumed session (including `UserMessage`, `CompactionEntry`, `CustomMessageEntry`, `ModelChangeEntry`, `ThinkingLevelChangeEntry`, `SessionInfoEntry`, `LeafEntry`) is persisted immediately by calling `self._persist_existing()`.

### 3. `Session.ensure_persisted()` contract
- If `not self._persist or not self._session_file`: return (no-op).
- If `not self._flushed`:
  - Call `self._write_all()`, then set `self._flushed = True` and `self._persisted_entries_count = len(self._entries)`.
  - This preserves the handoff new-session flow (`Session.create()` -> `append_custom_message("handoff_backlink", ...)` -> `ensure_persisted()`).
- If `self._flushed`:
  - Call `self._persist_existing()`.
  - When the destination file exists and is non-empty and there are no pending entries (`_persisted_entries_count >= len(self._entries)`), `_persist_existing()` returns immediately without opening the file for writing. Repeated `ensure_persisted()` calls are idempotent no-ops that preserve the exact on-disk bytes.

### 4. Existing-file persistence (`_persist_existing()`), missing/empty destination, newline separator, and rollback
`_persist_existing()` handles all writes when `self._flushed` is `True`:
1. **Latched-failure check**: if `self._append_blocked` is `True`, raise `RuntimeError("Session file left in unknown state after failed append")` immediately without opening or modifying the file.
2. **Pending full-write recovery check**: if `self._needs_full_write` is `True` (checked *before* destination and pending checks so a retry redoes `_write_all()` even when nothing is pending and even if a failed prior recovery left non-zero bytes on disk):
   - If `self._header is None`: raise `RuntimeError("Cannot persist session without a header")` without touching the file.
   - Call `self._write_all()`; only after it succeeds, set `self._needs_full_write = False` and `self._persisted_entries_count = len(self._entries)`, then return.
3. **Destination check**: call `stat()` once (handling `FileNotFoundError`) to obtain `pre_size`.
   - If the file is missing or `pre_size == 0`:
     - Do NOT open in `"a"` mode (which would create a headerless JSONL log).
     - If `self._header is None`: safe recovery is unavailable; raise `RuntimeError("Cannot persist session without a header")` without creating or modifying the file and without changing `_flushed`, `_needs_full_write`, or `_persisted_entries_count`.
     - If `self._header is not None`: set `self._needs_full_write = True` *before* calling `self._write_all()`. Only after `self._write_all()` succeeds, clear `self._needs_full_write = False` and set `self._flushed = True`, `self._persisted_entries_count = len(self._entries)`, then return.
4. **Pending entries check**: `pending = self._entries[self._persisted_entries_count:]`.
   - If `not pending`: return (no-op).
5. **Trailing newline check**: open `self._session_file` in `"rb"` mode, seek to `-1` from `os.SEEK_END`, and read 1 byte.
   - `needs_newline = last_byte != b"\n"`.
6. **Single buffered append + flush with partial-append rollback**:
   - Serialize `payload = ("\n" if needs_newline else "") + "".join(e.model_dump_json() + "\n" for e in pending)` *before* opening the file for append.
   - Wrap `with open(self._session_file, "a", encoding="utf-8", newline="\n") as f: f.write(payload); f.flush()` in `try ... except OSError as exc:`.
   - Inside `except OSError as exc:` (after the `with` block has closed the file handle):
     - Attempt `os.truncate(self._session_file, pre_size)` to restore the file to its exact pre-append byte length, then re-raise the original `OSError`.
     - If `os.truncate()` itself raises `OSError`: set `self._append_blocked = True` and raise `RuntimeError("Session file left in unknown state after failed append") from exc`.
     - Never fall back to `self._write_all()` after an append failure (doing so would destroy the original byte prefix). Recovery from `_append_blocked` requires reloading via `Session.load()`.
   - Only after the `with` block exits without exception, set `self._persisted_entries_count = len(self._entries)`.

### 5. Initial/full write (`_write_all()`) and failed write/flush handling
- If `not self._session_file`: return.
- If `self._header is None`: raise `RuntimeError("Cannot persist session without a header")` before creating or truncating any file, guaranteeing `_write_all()` can never produce a headerless log.
- Ensure parent directory exists (`self._session_file.parent.mkdir(parents=True, exist_ok=True)`).
- Build the complete payload (`self._header.model_dump_json() + "\n"` followed by `entry.model_dump_json() + "\n"` for each entry in `self._entries`), open `self._session_file` in `"w"` mode with `encoding="utf-8"` and `newline="\n"`, call `f.write(payload)`, and call `f.flush()`.
- **Failure semantics**:
  - Any `OSError` raised by `open()`, `write()`, `flush()`, or `close()` propagates directly to the caller.
  - Because `_flushed`, `_needs_full_write`, and `_persisted_entries_count` are updated strictly *after* the `with` block completes without error, an unconfirmed write or failed flush never marks entries as persisted, never marks an unflushed session as flushed, and never clears `_needs_full_write`.
  - A retry after a failed append is safe because `os.truncate(self._session_file, pre_size)` restored the file to `pre_size` (preserving the exact original bytes without partial/duplicate records, and re-running the trailing newline check on the restored last byte) while `_entries[_persisted_entries_count:]` still holds the unconfirmed entries. If rollback failed, `_append_blocked` prevents further writes from corrupting the file.

### 6. Handoff source-session flush (`ConversationRuntime.create_handoff()`)
`ConversationRuntime.create_handoff()` in `src/kon/runtime.py` already performs:
1. `new_session.append_custom_message("handoff_backlink", ...)`
2. `source_session.append_custom_message("handoff_forward_link", ...)`
3. `new_session.ensure_persisted()`
4. `source_session.ensure_persisted()`

With Decisions 2–4:
- If `source_session` was loaded or already flushed: step 2 appends only `handoff_forward_link` to the existing file (preserving all original bytes as an exact prefix), and step 4 is a no-op.
- If `source_session` was a fresh unflushed session: step 2 buffers in memory, and step 4 performs the single initial `_write_all()`.
- No changes to `src/kon/runtime.py` are required.

## Risks / Trade-offs

- **[Risk] Resumed sessions without an assistant message now persist immediately on the next entry instead of waiting for an assistant reply** → Mitigation: The file already exists on disk (e.g., handoff child session or loaded v1 fixture), so appending immediately is strictly safer than deferring and later rewriting the entire file. Delayed first write for brand-new `Session.create()` sessions is completely preserved.
- **[Risk] Partial append writes on in-process `OSError`, or rollback failure** → Mitigation: `_persist_existing()` rolls back partial appends via `os.truncate(self._session_file, pre_size)` after closing the file handle so retries never duplicate records; if `os.truncate()` also fails, `_append_blocked = True` latches persistence and raises `RuntimeError` on subsequent writes without falling back to `_write_all()`. Process crashes, power loss, and concurrent writers remain out of scope for Issue #66.
- **[Risk] Missing/empty destination recovery re-serializes from in-memory `self._header` and `self._entries`, and would recreate a session file deleted by another `kon` process** → Mitigation: When the destination file is already missing or 0 bytes, no original on-disk bytes remain to preserve; rewriting with `self._header` prevents creating an unreadable headerless log (while missing `self._header` raises `RuntimeError`). Recreating a file deleted by another process is acceptable because concurrent writers/processes are explicitly out of scope.

## Escalation

None. No Revisit trigger from `docs/design/2026-12-29_designdocs-compaction-and-prefix-cache.md` is hit.
