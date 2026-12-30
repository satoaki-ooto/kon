# Tasks

## Work Item Plan

- **WI-1 (single Work Item, sequential)**: Tightly scoped to ~40 lines in `src/kon/session.py` (`CompactedView`, `build_compacted_view`, `Session.compacted_view`, `Session.messages`, `Session.load` warning logging) plus focused tests in `tests/test_compaction.py`, `tests/test_session_tree.py`, and `tests/test_session_persistence.py`. No parallel worktree split is needed because all tests directly exercise the single-file change in `src/kon/session.py`.

## 1. WI-1: Shared Active Compacted View, Load Warning, and Tests

- [ ] 1.1 Implement `CompactedView`, `build_compacted_view(active_entries)`, `Session.compacted_view`, `Session.messages` delegation, and `Session.load()` invalid-reference warning logging in `src/kon/session.py`:
  - derive `CompactedView(summary_messages, message_entries, boundary)` from `active_entries` and `resolve_retention_boundary(active_entries)`, exposing the latest synthetic summary pair separately from real `MessageEntry` objects with their IDs,
  - build `Session.messages` directly from `self.compacted_view.messages` (unchanged active messages without compaction; latest synthetic summary pair once followed by retained and newer messages exactly once in order, preserving tool call/result pairs; keep-nothing for explicit `None` or legacy `"first_kept_entry_id"` entries),
  - keep `Session.all_messages` unchanged for UI history,
  - in `Session.load()`, call `resolve_retention_boundary(session.active_entries)` and log a `logging.getLogger(__name__).warning(...)` for each `InvalidRetentionReference` (naming the file path, `compaction_entry_id`, `kept_from_entry_id`, and `reason`) while falling back to keep-nothing without raising.
  検証: `uv run python -c "from kon.session import CompactedView, Session, build_compacted_view; from kon.core.types import UserMessage; s = Session.in_memory(); u1 = s.append_message(UserMessage(content='a')); u2 = s.append_message(UserMessage(content='b')); s.append_compaction('sum', 10, kept_from_entry_id=u2); v = s.compacted_view; assert isinstance(v, CompactedView) and len(v.summary_messages) == 2 and [e.id for e in v.message_entries] == [u2] and s.messages == v.messages and len(s.all_messages) == 2"`

- [ ] 1.2 Add compacted-view tests in `tests/test_compaction.py` using explicit fixture IDs:
  - no compaction returns active messages unchanged with empty `summary_messages` and all real `message_entries` IDs,
  - valid retained `UserMessage` boundary exposes the latest synthetic summary pair separately from real `MessageEntry` IDs, returns retained + newer messages exactly once in order, preserves tool call + `ToolResultMessage` pairs, and leaves `all_messages` unchanged,
  - explicit `kept_from_entry_id=None` and legacy `"first_kept_entry_id"` keep only messages after that compaction,
  - consecutive compactions (reusing retained ID, advancing to newer ID, and following a prior keep-nothing boundary) produce identical in-memory and reloaded `compacted_view` and `messages`.
  検証: `uv run python -m pytest tests/test_compaction.py`

- [ ] 1.3 Add branch-switch compacted-view tests in `tests/test_session_tree.py` using explicit fixture IDs:
  - switching branches via `Session.move_to()` between an uncompacted ancestor, a retained-turn branch, and a keep-nothing branch produces the expected `compacted_view`, `messages`, and unchanged `all_messages`,
  - reloading the persisted session via `Session.load()` yields the exact same `compacted_view` and `messages` as in memory for the active branch.
  検証: `uv run python -m pytest tests/test_session_tree.py`

- [ ] 1.4 Add persistence and load-warning tests in `tests/test_session_persistence.py` using explicit fixture IDs:
  - persisted round-trip comparing in-memory and reloaded `compacted_view` and `messages` for tool call + `ToolResultMessage` pairs across a retained boundary,
  - v1 header session with legacy compaction entry plus appended v2 compaction entries (valid `kept_from_entry_id` and `null`) comparing in-memory and reloaded `compacted_view` and `messages` without rewriting the v1 header,
  - one end-to-end invalid-reference case on `Session.load()` verifying `caplog` captures a WARNING naming the session path, compaction entry ID, offending `kept_from_entry_id`, and reason, while `loaded.messages` falls back to keep-nothing and `loaded.all_messages` remains intact.
  検証: `uv run python -m pytest tests/test_session_persistence.py`

## 2. Full-Suite Verification

- [ ] 2.1 Run the full repository check suite (format check, lint, typecheck, lock check, and all pytest tests) and confirm zero errors.
  検証: `mise run check`

## Workflow follow-up

- Archive the change (`49-active-compacted-view`) in Stage B2-Int after WI-1 passes review and integration checks.
