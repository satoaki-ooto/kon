# Tasks

## Work Item Plan

- **WI-1 (single Work Item, sequential)**: All production changes are confined to `src/kon/session.py` (`_persist_entry`, `ensure_persisted`, `_write_all`, and small internal helpers for pending appends and trailing newline checks, ~60–90 lines total) paired with focused regression tests in `tests/test_session_persistence.py`. There are no independent modules to split across parallel worktrees without creating artificial conflicts on `src/kon/session.py`, so executing as 1 WI is appropriate.

## 1. WI-1: Append-Only v1 Session Persistence and Regression Tests

- [ ] 1.1 Refactor `Session._persist_entry()`, `Session.ensure_persisted()`, and `Session._write_all()` in `src/kon/session.py` (with private helpers as needed) to:
  - preserve delayed first write for unflushed new sessions (`not self._flushed`),
  - append only pending entries (`self._entries[self._persisted_entries_count:]`) for flushed/resumed sessions regardless of `has_assistant`, making repeated `ensure_persisted()` calls idempotent no-ops when up to date,
  - prepend `\n` when an existing non-empty file's final byte is not `b"\n"`,
  - track `_needs_full_write: bool = False` and `_append_blocked: bool = False` on `Session`, checking `_append_blocked` first and `_needs_full_write` before destination/pending checks in `_persist_existing()`,
  - prevent headerless logs on missing/empty destinations (set `_needs_full_write = True` before calling `_write_all()` when `self._header` is present, clearing it only after `_write_all()` succeeds; raise `RuntimeError` when `self._header is None`),
  - capture `pre_size` from the destination `stat()`, serialize the append payload before opening, explicitly call `f.flush()`, update `_flushed` / `_persisted_entries_count` only after success, roll back partial appends via `os.truncate(self._session_file, pre_size)` after closing on `OSError` (re-raising the original `OSError`), and latch `_append_blocked = True` raising `RuntimeError` if `os.truncate()` also fails (never falling back to `_write_all()` after an append failure).
  検証: `uv run python -m pytest tests/test_session_persistence.py tests/test_session_tree.py tests/test_handoff.py`

- [ ] 1.2 Add focused regression tests in `tests/test_session_persistence.py` covering all Issue #66 `Done when` items:
  - hand-written v1 fixture with original whitespace, legacy compaction (`first_kept_entry_id`), and an extra unknown field: verify exact original byte prefix and ordered IDs with no duplicates after append, repeated `ensure_persisted()`, and `Session.load()` reload,
  - ordinary append on a resumed session, resumed session with no assistant reply yet, compaction before the next assistant reply, handoff source-session flush (`append_custom_message("handoff_forward_link", ...)` + `ensure_persisted()`), and delayed first write of a fresh session,
  - existing file missing a trailing newline before first append: verify `\n` separator insertion, exact original byte prefix, and both records reloading cleanly,
  - missing destination and empty (zero-byte) destination on flushed sessions (recovering with header, never creating a headerless log) plus missing `self._header` raising `RuntimeError` without creating a headerless log,
  - failed `write()` and failed `flush()` (initial write, missing/empty destination recovery write retried via `_needs_full_write`, and append),
  - monkeypatched `open` + `os.truncate` tests for (a) partial append rollback to exact `pre_size` on `OSError` followed by clean retry with no duplicate IDs, and (b) failed `os.truncate` rollback latching `_append_blocked` so `RuntimeError` propagates and subsequent appends/`ensure_persisted()` raise `RuntimeError` without modifying the file.
  検証: `uv run python -m pytest tests/test_session_persistence.py`

## 2. Full-Suite Verification

- [ ] 2.1 Run the full repository check suite (format check, lint, typecheck, lock check, and all pytest tests) and confirm zero errors. 検証: `mise run check`

## Workflow follow-up

- Archive the change (`66-v1-session-append`) in Stage B2-Int after WI-1 passes review and integration checks.
