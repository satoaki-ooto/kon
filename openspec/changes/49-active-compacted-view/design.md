# Design

## Context

See `proposal.md` for motivation and scope (Issue #49, Part of #39 Phase 1 Step 3/4 · B2b).

Current state in `src/kon/session.py` (at `dda03c2`):
- #48 introduced schema v2 (`CURRENT_VERSION = 2`), version validation (`1` or `2`), and entry-key-based `CompactionEntry` decoding with `kept_from_entry_id: str | None`.
- #67 added `resolve_retention_boundary(active_entries: Sequence[SessionEntry]) -> RetentionBoundary` returning `latest_compaction`, `latest_compaction_index`, `effective_start_index`, and `invalid_references: tuple[InvalidRetentionReference, ...]`.
- `Session.messages` still scans backwards for the last `CompactionEntry` and includes only `MessageEntry` items strictly after it (keep-nothing), ignoring `resolve_retention_boundary` and `kept_from_entry_id`.
- `Session.load()` validates headers and entries, reconstructs `_leaf_id`, and returns `session`, without invoking `resolve_retention_boundary` or surfacing invalid-reference warnings.
- `Session.all_messages` returns `[e.message for e in self.active_entries if isinstance(e, MessageEntry)]` for UI rendering.

## Goals / Non-Goals

**Goals:**
- Provide an immutable `CompactedView` and pure `build_compacted_view(active_entries)` helper in `src/kon/session.py` backed by `resolve_retention_boundary(active_entries)`.
- Expose `Session.compacted_view` separating the synthetic summary pair (`summary_messages`) from real `MessageEntry` items with their IDs (`message_entries`) so #52 (cut selection) and #53 (retention) can consume the same view without re-parsing `active_entries`.
- Build `Session.messages` directly from `Session.compacted_view`.
- Preserve tool calls with their `ToolResultMessage` pairs and keep `Session.all_messages` untouched.
- Surface invalid-reference diagnostics from `resolve_retention_boundary` on `Session.load()` via a warning while falling back to keep-nothing without throwing.
- Verify in-memory vs. reloaded equivalence with explicit fixture IDs across consecutive compactions, prior keep-nothing boundaries, branch switches, tool pairs, v1 headers with v2 entries, and one end-to-end invalid-reference load case.

**Non-Goals:**
- Modifying `resolve_retention_boundary` or adding new boundary-validation rules (owned by #67).
- Changing session JSONL format, schema version, or append-only persistence logic.
- Token budgeting, cut selection (#52), or changing when/how automatic or manual compaction runs (#53).
- Wiring TUI launch-warning banners for load-time warnings (out of scope for `src/kon/session.py`-only B2b).

## Inherited decisions

- From Phase 1 Design Doc (`docs/design/2026-12-29_designdocs-compaction-and-prefix-cache.md`, Section 1):
  - `CompactionEntry` restoration is determined by entry shape (`kept_from_entry_id` vs. legacy `first_kept_entry_id`), not header version, so v1 sessions with appended v2 entries restore retained turns cleanly.
  - Unresolved, out-of-range, or non-`UserMessage` `kept_from_entry_id` references must not raise on load; they record a warning and fall back to keep-nothing (`None` equivalent).
- From #67 (`openspec/specs/session-retention-boundary/spec.md`):
  - `resolve_retention_boundary(active_entries)` is the sole source of truth for `latest_compaction`, `effective_start_index`, and `invalid_references`. Slicing `active_entries[boundary.effective_start_index:]` and filtering `isinstance(e, MessageEntry)` naturally handles no-compaction, keep-nothing, valid retention, consecutive compactions, and invalid-reference fallback.
- From `REVIEW.md` ("Session JSONL" & "Decided findings"):
  - A schema field that is accepted must also be honored by `Session.messages`.
  - Empty `kept_from_entry_id=""` is accepted at load time and falls back via #67 + #49.

## Decisions

### 1. Shared `CompactedView` and `build_compacted_view` in `src/kon/session.py`

Define an immutable view type next to `RetentionBoundary` and a pure builder function:

```python
_SUMMARY_PAIR_USER_PROMPT = "What did we do so far?"


@dataclass(frozen=True)
class CompactedView:
    summary_messages: tuple[Message, ...]
    message_entries: tuple[MessageEntry, ...]
    boundary: RetentionBoundary

    @property
    def latest_compaction(self) -> CompactionEntry | None:
        return self.boundary.latest_compaction

    @property
    def messages(self) -> list[Message]:
        return [*self.summary_messages, *(entry.message for entry in self.message_entries)]


def build_compacted_view(active_entries: Sequence[SessionEntry]) -> CompactedView:
    boundary = resolve_retention_boundary(active_entries)
    if boundary.latest_compaction is None:
        summary_messages: tuple[Message, ...] = ()
    else:
        summary_messages = (
            UserMessage(content=_SUMMARY_PAIR_USER_PROMPT),
            AssistantMessage(
                content=[TextContent(text=boundary.latest_compaction.summary)],
                stop_reason=StopReason.STOP,
            ),
        )
    message_entries = tuple(
        entry
        for entry in active_entries[boundary.effective_start_index :]
        if isinstance(entry, MessageEntry)
    )
    return CompactedView(
        summary_messages=summary_messages,
        message_entries=message_entries,
        boundary=boundary,
    )
```

And on `Session`:
```python
@property
def compacted_view(self) -> CompactedView:
    return build_compacted_view(self.active_entries)

@property
def messages(self) -> builtins.list[Message]:
    """Messages for LLM context. If compaction exists, returns compacted view."""
    return self.compacted_view.messages
```

- **Why separate `summary_messages` and `message_entries`**: Cut selection (#52) must walk real `MessageEntry` items by their real `entry.id` and `isinstance(entry.message, UserMessage)` without ever mistaking the synthetic `UserMessage("What did we do so far?")` for a selectable cut target, while still passing `summary_messages` ahead of the pre-cut slice to iterative summarization (#53).
- **Why `tuple[MessageEntry, ...]` instead of `(id, Message)` pairs**: `MessageEntry` is already the canonical session type carrying `.id` and `.message` with zero wrapper overhead; using tuples makes `CompactedView` deeply immutable and directly comparable in tests.
- **Why a pure module-level `build_compacted_view` plus `Session.compacted_view`**: Mirrors `resolve_retention_boundary`, avoids duplicating branch traversal, and lets `Session.messages` delegate in one line. Because `active_entries[effective_start_index:]` skips all `CompactionEntry` and non-message entries while retaining every `MessageEntry` in order, retained turns and newer turns appear exactly once and tool call / `ToolResultMessage` pairs are never split or reordered.
- **Alternative considered**: Returning a flat `list[Message]` from `Session.messages` and adding a separate `Session.retained_entries` helper. Rejected because two independent implementations could drift on boundary resolution or synthetic-pair handling; building `Session.messages` from `Session.compacted_view` guarantees one shared source of truth.

### 2. Surfacing Invalid-Reference Warnings on `Session.load()`

Inspecting `src/kon/` shows no existing `logging` or `warnings.warn` usage in `session.py`; config/skill warnings are TUI launch-time lists (`consume_config_warnings()`, `Context.skill_warnings`) wired in `ui/app.py`. Because `kon` runs a Textual TUI, `warnings.warn()` writes to `stderr` by default and risks corrupting terminal output, whereas `logging.getLogger(__name__).warning(...)` is standard, non-disruptive in TUI/headless/library contexts, and cleanly testable with pytest's `caplog`.

In `Session.load(path)`, after constructing `session` (so `_entries`, `_by_id`, and `_leaf_id` are populated):

```python
boundary = resolve_retention_boundary(session.active_entries)
for ref in boundary.invalid_references:
    logger.warning(
        "Invalid compaction retention boundary in %s "
        "(compaction %s, kept_from_entry_id=%r, reason=%s); falling back to keep-nothing",
        path,
        ref.compaction_entry_id,
        ref.kept_from_entry_id,
        ref.reason,
    )
```

- **Why log in `Session.load()` rather than in `Session.messages` / `build_compacted_view`**: `Session.messages` is queried repeatedly per turn and UI update; logging on every property read would spam logs and break purity of `build_compacted_view`. Logging once on `Session.load()` directly satisfies "surface the resolver's invalid-reference warning on load" while keeping `build_compacted_view` and `Session.compacted_view` pure and side-effect-free.
- **Why include `path`, `compaction_entry_id`, `kept_from_entry_id`, and `reason`**: Matches `REVIEW.md` guidance for naming the session file on load diagnostics and surfaces every structured field provided by #67's `InvalidRetentionReference`.
- **Alternative considered**: Storing a `load_warnings` list on `Session` and plumbing it into `ui/app.py` launch warnings. Rejected for #49 to stay strictly within `src/kon/session.py` scope; `session.compacted_view.boundary.invalid_references` already exposes structured diagnostics if a future UI task wants to render them.

### 3. Test Strategy

Keep tests tightly focused on #49's `Done when` without duplicating #67's full invalid-boundary matrix:
- `tests/test_compaction.py`:
  - `Session.compacted_view` and `Session.messages` with no compaction, valid retained `UserMessage` boundary (retaining turns + tool call/result pairs), explicit `None`, and legacy `"first_kept_entry_id"` entry; verify `summary_messages` vs `message_entries` separation (real entry IDs exposed separately from synthetic summary pair) and `Session.all_messages` unchanged.
  - Consecutive compactions (retaining same `UserMessage`, advancing to newer `UserMessage`, and following a prior keep-nothing boundary) comparing in-memory vs. reloaded views using explicit fixture IDs.
- `tests/test_session_tree.py`:
  - Branch switches via `Session.move_to()` across branches with different retained/keep-nothing/uncompacted histories, comparing in-memory and reloaded `compacted_view` and `messages` using explicit fixture IDs.
- `tests/test_session_persistence.py`:
  - Persisted round-trip comparing in-memory and reloaded `compacted_view` and `messages` for tool call/result pairs across a retained boundary, v1 header with legacy + appended v2 compaction entries (retaining a valid `UserMessage` ID), and one end-to-end invalid-reference case on `Session.load()` asserting the logged warning (`caplog`, containing file path, compaction ID, offending ID, and reason) and keep-nothing fallback in `loaded.messages` while `loaded.all_messages` stays intact.

## Risks / Trade-offs

- **[Risk] `Session.load()` evaluates `resolve_retention_boundary(session.active_entries)` once at load time** -> **Mitigation**: `resolve_retention_boundary` is `O(N)` in active-branch entries with no file I/O or mutation; negligible cost on load.
- **[Risk] Logger warnings are not displayed as a TUI banner in #49** -> **Mitigation**: Intentional per #49 scope (`src/kon/session.py` only); structured `InvalidRetentionReference` data remains available on `session.compacted_view.boundary.invalid_references` if TUI surfacing is added later.

## Escalation

None. No Revisit trigger from `docs/design/2026-12-29_designdocs-compaction-and-prefix-cache.md` is hit.

## Work Item Breakdown

- **WI-1 (single Work Item, sequential)**: Implement `CompactedView`, `build_compacted_view`, `Session.compacted_view`, `Session.messages` delegation, and `Session.load()` warning logging in `src/kon/session.py`, plus the tests in `tests/test_compaction.py`, `tests/test_session_tree.py`, and `tests/test_session_persistence.py`. Splitting across parallel worktrees would add merge overhead with zero concurrency gain because the implementation is ~40 lines in a single file (`src/kon/session.py`) that all three test files directly exercise.
