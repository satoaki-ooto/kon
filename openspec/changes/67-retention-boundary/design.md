# Design

## Context

See `proposal.md` for motivation and scope (Issue #67, Part of #39 Phase 1 Step 3/4 · B2a).

Current state in `src/kon/session.py` (at `b473df7`):
- `CompactionEntry` has `kept_from_entry_id: str | None`. Legacy `"first_kept_entry_id"` entries are already normalized to `kept_from_entry_id = None` during deserialization, while any string (including `""` or an unresolvable ID) is accepted at load time per #48 and `REVIEW.md`.
- `Session.active_entries` (via `Session.get_branch()`) returns the ordered root-to-leaf `list[SessionEntry]` for the current branch, excluding sibling branches and `LeafEntry` records.
- `Session.messages` currently implements keep-nothing behavior and will remain unchanged in #67; #49 will integrate this resolver into `Session.messages` and load-time warning reporting.

## Goals / Non-Goals

**Goals:**
- Provide a pure, side-effect-free resolver `resolve_retention_boundary(active_entries)` near `Session` in `src/kon/session.py`.
- Identify the latest `CompactionEntry` (if any) and the effective start index of visible entries on the active branch.
- Enforce strict target validation: non-null `kept_from_entry_id` must point to a real `MessageEntry` whose `message` is a `UserMessage`, on the active branch, at or after the previous `effective_start_index`, and strictly before the current `CompactionEntry`.
- Enforce monotonicity across multiple compactions: a previously retained `UserMessage` may stay retained across consecutive compactions, while keep-nothing or invalid-reference fallback advances the boundary past that compaction so no later compaction can revive discarded entries.
- Distinguish invalid references from intentional keep-nothing (`None` or legacy normalized to `None`) via structured diagnostics without raising exceptions.
- Verify no entry mutation and no filesystem writes occur during resolution.

**Non-Goals:**
- Updating `Session.messages`, wiring load-time warnings, or building synthetic summary pairs (#49).
- Selecting cut points from `keep_recent_tokens` (#52).
- Modifying session persistence, schema validation, `CompactionEntry` serialization, or provider calls.

## Inherited decisions

- From Phase 1 Design Doc (`docs/design/2026-12-29_designdocs-compaction-and-prefix-cache.md`, Section 1):
  - Retention boundaries must always land on a `UserMessage` inside a `MessageEntry` within the valid active-branch range (at or after the previous compaction's effective start and strictly before the current compaction).
  - Unresolved, out-of-range, or non-`UserMessage` references must not raise on load; they fall back to keep-nothing (`None` equivalent) and are reported as warnings (warning emission wired in #49).
- From `REVIEW.md` ("Decided findings"):
  - An empty string `kept_from_entry_id=""` is accepted by `CompactionEntry` deserialization (#48) and handled as an invalid reference fallback here (#67) and in #49.

## Decisions

### 1. Public Resolver API and Data Contract in `src/kon/session.py`

Define immutable types (matching existing `@dataclass(frozen=True)` helpers `SessionTokenTotals` and `SessionMessageCounts`) and a pure module-level function near `Session`:

```python
RetentionBoundaryInvalidReason = Literal[
    "empty_id",
    "not_on_active_branch",
    "not_before_compaction",
    "before_previous_boundary",
    "not_message_entry",
    "not_user_message",
]


@dataclass(frozen=True)
class InvalidRetentionReference:
    compaction_entry_id: str
    kept_from_entry_id: str
    reason: RetentionBoundaryInvalidReason


@dataclass(frozen=True)
class RetentionBoundary:
    latest_compaction: CompactionEntry | None
    latest_compaction_index: int | None
    effective_start_index: int
    invalid_references: tuple[InvalidRetentionReference, ...] = ()

    @property
    def has_invalid_references(self) -> bool:
        return bool(self.invalid_references)


def resolve_retention_boundary(
    active_entries: Sequence[SessionEntry],
) -> RetentionBoundary: ...
```

- **Why a pure module-level function rather than a `Session` method**: It is directly testable with both `session.active_entries` / `session.get_branch(...)` and synthetic entry sequences, keeps `Session` untouched in #67, and gives #49 a clean helper to call from both `Session.messages` and `Session.load()`.
- **Why `effective_start_index: int`**: Returning the inclusive index into `active_entries` lets #49 slice `active_entries[boundary.effective_start_index:]` and collect `MessageEntry` items uniformly for all cases:
  - No compaction: `latest_compaction=None`, `latest_compaction_index=None`, `effective_start_index=0`.
  - Keep-nothing (explicit `None`, legacy normalized to `None`, or invalid fallback): `effective_start_index = compaction_index + 1` (equal to `len(active_entries)` when the compaction is the final entry, so slicing yields `[]`).
  - Valid retained `UserMessage`: `effective_start_index = target_index` (`0 <= target_index < compaction_index`); slicing `active_entries[effective_start_index:]` and filtering `isinstance(e, MessageEntry)` naturally includes the retained messages before the compaction and all messages after the compaction while skipping `CompactionEntry` objects in between.
- **Why `invalid_references: tuple[InvalidRetentionReference, ...]`**: Recording every invalid compaction reference encountered along the active branch (in branch order) makes invalid references unambiguously distinguishable from intentional keep-nothing (`invalid_references == ()`), even when a later compaction succeeds or is keep-nothing, giving #49 exact metadata (`compaction_entry_id`, `kept_from_entry_id`, `reason`) for load-time warnings.

### 2. Forward Single-Pass Validation Algorithm

1. Build `index_by_id: dict[str, int] = {}` over `enumerate(active_entries)` (keeping the first index if duplicate IDs were ever supplied synthetically).
2. Initialize `effective_start = 0`, `latest_compaction = None`, `latest_compaction_index = None`, `invalid_refs: list[InvalidRetentionReference] = []`.
3. Iterate `for idx, entry in enumerate(active_entries)`:
   - Skip entries where `not isinstance(entry, CompactionEntry)`.
   - Set `latest_compaction = entry` and `latest_compaction_index = idx`.
   - Let `kept_id = entry.kept_from_entry_id`.
   - If `kept_id is None`:
     - Intentional keep-nothing: `effective_start = idx + 1`.
     - Continue.
   - Otherwise validate `kept_id` in deterministic order:
     1. `kept_id == ""` -> invalid (`"empty_id"`).
     2. `kept_id not in index_by_id` -> invalid (`"not_on_active_branch"`, covering missing IDs and sibling-branch entries).
     3. `target_idx = index_by_id[kept_id]`; if `target_idx >= idx` -> invalid (`"not_before_compaction"`, covering self-references and future entries).
     4. If `target_idx < effective_start` -> invalid (`"before_previous_boundary"`, covering entries hidden by an earlier compaction or earlier invalid fallback).
     5. `target_entry = active_entries[target_idx]`; if `not isinstance(target_entry, MessageEntry)` -> invalid (`"not_message_entry"`).
     6. If `not isinstance(target_entry.message, UserMessage)` -> invalid (`"not_user_message"`, covering `AssistantMessage` and `ToolResultMessage`).
   - If valid: `effective_start = target_idx` (guaranteed `effective_start <= target_idx < idx`, preserving monotonicity while allowing reuse of a previously retained `UserMessage` across multiple compactions).
   - If invalid: append `InvalidRetentionReference(entry.id, kept_id, reason)` and fall back to keep-nothing by setting `effective_start = idx + 1`.
4. Return `RetentionBoundary(latest_compaction, latest_compaction_index, effective_start, tuple(invalid_refs))`.

- **Alternative considered**: Resolving only the last `CompactionEntry` by scanning backwards. Rejected because a later compaction could reference a `UserMessage` that an earlier compaction (or an earlier invalid fallback) had already discarded, violating monotonicity and resurrecting discarded history. Forward scanning is `O(N)` and structurally enforces monotonicity.

### 3. Test Strategy

- `tests/test_retention_boundary.py`: Focused unit tests covering empty entries, no compaction, legacy `first_kept_entry_id` normalized to `None`, explicit `None`, valid retained `UserMessage`, keep-nothing advancing past compaction (including compaction as the last entry), multi-compaction monotonicity (reusing a previously retained `UserMessage`, advancing to a newer `UserMessage`, rejecting an older hidden `UserMessage`, preventing revival after an earlier invalid fallback), every invalid reference reason (`empty_id`, `not_on_active_branch`, `not_before_compaction` for both self and future entries, `before_previous_boundary`, `not_message_entry` for non-message entries, `not_user_message` for `AssistantMessage` and `ToolResultMessage`), and non-mutation of input entries.
- `tests/test_session_tree.py`: Real `Session` tree tests covering branch switches via `move_to()`, sibling-branch entry IDs rejected on the active branch, switching back to an ancestor before compaction, consecutive cuts with explicit IDs on branched histories, and verification that resolution neither mutates session entries nor writes/modifies files on disk.

## Risks / Trade-offs

- **[Risk] `Session.messages` still uses keep-nothing until #49** -> **Mitigation**: Explicitly scoped out of #67; `Session.messages` is left untouched and all #67 tests assert directly against `resolve_retention_boundary`.
- **[Risk] Multiple invalid compactions on one branch** -> **Mitigation**: `invalid_references` preserves all invalid references in branch order as a tuple, so #49 can decide whether to log all or only the latest without losing diagnostic information.

## Escalation

None. No Revisit trigger from `docs/design/2026-12-29_designdocs-compaction-and-prefix-cache.md` is hit.
