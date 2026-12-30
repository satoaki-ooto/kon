# Proposal

## Why

Issue #48 introduced schema v2 and nullable `CompactionEntry.kept_from_entry_id`, and Issue #67 added `resolve_retention_boundary(active_entries)` to validate retention boundaries on the active branch. However, `Session.messages` still discards everything before the latest compaction, and `Session.load()` does not surface resolver warnings for invalid retention references. Before cut selection (#52) and recent-turn retention (#53) can be wired, `Session` must expose a single shared compacted view that restores retained turns identically in memory, across branch switches, and after reload while keeping raw UI history intact (Issue #49, Part of #39 Phase 1 Step 3/4 · B2b).

## What Changes

- Add an immutable `CompactedView` dataclass and pure `build_compacted_view(active_entries)` helper in `src/kon/session.py` derived from `active_entries` and #67's `resolve_retention_boundary(active_entries)`.
- Expose the latest synthetic summary pair (`summary_messages`) separately from real retained/newer `MessageEntry` objects with their entry IDs (`message_entries`) via `Session.compacted_view`, ready for cut selection (#52) and retention (#53).
- Build `Session.messages` directly from `Session.compacted_view`:
  - Without a compaction on the active branch, return active messages unchanged.
  - Otherwise return the latest synthetic summary pair once, followed by retained and newer messages exactly once in order, preserving tool calls and their `ToolResultMessage` pairs.
  - Legacy `"first_kept_entry_id"` entries (normalized to `None`) and explicit `kept_from_entry_id=None` keep only messages after that compaction.
- Keep `Session.all_messages` unchanged for UI history.
- Surface the resolver's invalid-reference diagnostics as a warning on `Session.load()` while falling back to keep-nothing without raising.
- Add tests comparing in-memory and reloaded compacted views using explicit fixture IDs across consecutive compactions, prior keep-nothing boundaries, branch switches, tool call/result pairs, v1 headers with v2 entries, and one end-to-end invalid-reference load warning case in `tests/test_compaction.py`, `tests/test_session_tree.py`, and `tests/test_session_persistence.py`.

### Out of Scope

- No new boundary-validation algorithm (owned by #67; full invalid-boundary matrix stays in #67).
- No file-format or persistence changes.
- No token budgeting, cut selection (#52), or changes to when/how the agent compacts (#53).

## Capabilities

### New Capabilities

- `session-compacted-view`: Shared active-branch compacted view derived from `resolve_retention_boundary`, separating the synthetic summary pair from real `MessageEntry` items with IDs, powering `Session.messages` consistently across compaction, branch switches, and reload, preserving `Session.all_messages`, and warning on invalid retention references during `Session.load()`.

### Modified Capabilities

- None.

## Impact

- **Core session view & load warning**: `src/kon/session.py` (`CompactedView`, `build_compacted_view`, `Session.compacted_view`, `Session.messages`, `Session.load`).
- **Tests**: `tests/test_compaction.py`, `tests/test_session_tree.py`, and `tests/test_session_persistence.py`.
