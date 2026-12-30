# Tasks

## Work Item Plan

- **WI-1 (single Work Item, sequential)**: The implementation is tightly scoped to a pure ~60-line resolver and its immutable result types in `src/kon/session.py`, plus focused unit and branch-tree tests in `tests/test_retention_boundary.py` and `tests/test_session_tree.py`. Splitting across parallel worktrees would add integration overhead with no concurrency benefit because the tests directly import and exercise the resolver in `src/kon/session.py`.

## 1. WI-1: Active-Branch Retention-Boundary Resolver and Tests

- [ ] 1.1 Implement `RetentionBoundaryInvalidReason`, `InvalidRetentionReference`, `RetentionBoundary`, and `resolve_retention_boundary(active_entries: Sequence[SessionEntry]) -> RetentionBoundary` near `Session` in `src/kon/session.py`:
  - handle empty entries and branches with no `CompactionEntry` (`latest_compaction=None`, `latest_compaction_index=None`, `effective_start_index=0`, `invalid_references=()`),
  - handle intentional keep-nothing (`kept_from_entry_id=None`, including legacy entries normalized to `None`) by advancing `effective_start_index = compaction_index + 1` with no invalid references,
  - validate non-null `kept_from_entry_id` against ordered `active_entries` and their real IDs: must be a real `MessageEntry` containing a `UserMessage` on this branch at `previous_effective_start <= target_idx < compaction_idx`, allowing a previously retained `UserMessage` to remain valid across multiple compactions,
  - on invalid references (empty string, missing/sibling ID, self/future entry, hidden by earlier compaction/fallback, non-message entry, `AssistantMessage`/`ToolResultMessage`), never throw, record an `InvalidRetentionReference`, and fall back to keep-nothing (`compaction_index + 1`) so no later compaction can revive discarded entries,
  - guarantee zero mutation of inputs and zero file I/O, and leave `Session.messages`, persistence, entry schema, and provider calls untouched.
  検証: `uv run python -c "from kon.session import InvalidRetentionReference, RetentionBoundary, resolve_retention_boundary; r = resolve_retention_boundary([]); assert r.latest_compaction is None and r.effective_start_index == 0 and not r.has_invalid_references"`

- [ ] 1.2 Add focused unit tests in `tests/test_retention_boundary.py` covering all Issue #67 `Done when` cases:
  - no compaction, legacy `"first_kept_entry_id"` entry normalized to `None`, explicit `None`, and valid retained `UserMessage` ID,
  - keep-nothing moving `effective_start_index` past the compaction (including compaction as the final entry),
  - multi-compaction monotonicity: previously retained `UserMessage` remaining valid across multiple compactions, advancing to a newer `UserMessage`, rejecting an ID hidden by an earlier compaction, and preventing revival after an earlier invalid-reference fallback,
  - every invalid reference kind: empty string `""`, missing ID, future entry and self-reference, non-message entries (`ModelChangeEntry`, `ThinkingLevelChangeEntry`, `CustomMessageEntry`, `SessionInfoEntry`, `CompactionEntry`), `AssistantMessage` and `ToolResultMessage` entries, verifying structured `InvalidRetentionReference` reporting (distinguishable from intentional keep-nothing) and keep-nothing fallback without throwing,
  - non-mutation of input list and entry objects.
  検証: `uv run python -m pytest tests/test_retention_boundary.py`

- [ ] 1.3 Add branch-switch and consecutive-cut tests in `tests/test_session_tree.py`:
  - sibling-branch `UserMessage` ID rejected when referenced by a compaction on the active branch (`reason="not_on_active_branch"`),
  - switching via `Session.move_to()` to an ancestor before a compaction resolves as no compaction, and switching between sibling branches resolves each branch's independent compaction boundary,
  - consecutive cuts with explicit retained `UserMessage` IDs across turns (including keeping the same retained `UserMessage` and advancing to a later `UserMessage`, plus rejecting an ID hidden by an earlier cut),
  - verify resolution does not mutate `session.all_entries` / `session.active_entries` and does not write or modify the persisted session JSONL file on disk.
  検証: `uv run python -m pytest tests/test_session_tree.py`

## 2. Full-Suite Verification

- [ ] 2.1 Run the full repository check suite (format check, lint, typecheck, lock check, and all pytest tests) and confirm zero errors.
  検証: `mise run check`

## Workflow follow-up

- Archive the change (`67-retention-boundary`) in Stage B2-Int after WI-1 passes review and integration checks.
