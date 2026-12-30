# Proposal

## Why

Issue #48 introduced schema v2 and nullable `CompactionEntry.kept_from_entry_id`, allowing compaction entries to reference a retained entry ID on disk while accepting arbitrary strings at deserialization time. Before `Session.messages` can restore retained turns and emit load-time warnings (#49), `kon` needs an active-branch retention-boundary resolver that validates `kept_from_entry_id` against the ordered active branch so an invalid, stale, or sibling-branch ID can never resurrect discarded or off-branch history across one or multiple compactions (Issue #67, Part of #39 Phase 1 Step 3/4 · B2a).

## What Changes

- Add a pure, separately testable retention-boundary resolver (`resolve_retention_boundary`) and immutable result types (`RetentionBoundary`, `InvalidRetentionReference`, `RetentionBoundaryInvalidReason`) near `Session` in `src/kon/session.py`.
- Walk the ordered active-branch entries (`Sequence[SessionEntry]`) forward using their real entry IDs to compute:
  - the latest `CompactionEntry` and its index (or `None` when no compaction exists on the active branch),
  - `effective_start_index`, the inclusive index in `active_entries` where visible entries begin,
  - `invalid_references`, an ordered tuple of structured diagnostics distinguishing invalid non-null references from intentional keep-nothing (`kept_from_entry_id=None`, including legacy entries normalized to `None`).
- Enforce monotonic retention across multiple compactions: a non-null `kept_from_entry_id` is valid only when it refers to a real `MessageEntry` containing a `UserMessage` on the active branch at or after the previous `effective_start_index` and strictly before the current `CompactionEntry`. A previously retained `UserMessage` remains valid across subsequent compactions; an invalid reference never throws, records an `InvalidRetentionReference`, and falls back to keep-nothing (`compaction_index + 1`), preventing any later compaction from reviving the discarded range.
- Guarantee resolution performs no entry mutation and no file I/O.
- Add focused unit and branch-tree tests in `tests/test_retention_boundary.py` and `tests/test_session_tree.py`.

### Out of Scope

- Changing `Session.messages`, integrating load-time warnings, or assembling the synthetic summary pair — deferred to #49.
- Choosing a new cut point from a token budget (`keep_recent_tokens`) — deferred to #52.
- Any changes to persistence, entry schema, or LLM provider calls.

## Capabilities

### New Capabilities

- `session-retention-boundary`: Pure active-branch retention-boundary resolution and reference validation across single and multiple compactions, enforcing `UserMessage`-boundary and monotonicity invariants and reporting invalid references without throwing or mutating state.

### Modified Capabilities

- None.

## Impact

- **Core session resolver**: `src/kon/session.py` (`RetentionBoundaryInvalidReason`, `InvalidRetentionReference`, `RetentionBoundary`, `resolve_retention_boundary`).
- **Tests**: `tests/test_retention_boundary.py` (new focused unit tests) and `tests/test_session_tree.py` (branch switches, sibling isolation, consecutive explicit-ID cuts, and non-mutation / no-file-write checks).
