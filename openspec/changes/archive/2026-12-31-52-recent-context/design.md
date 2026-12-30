# Design

## Context

See `proposal.md` for motivation and scope (Issue #52, Part of #39 Phase 1 Step 4/4, `C2b`).

Current state in the codebase (at `08d7adf`):
- `src/kon/session.py` defines:
  - `CompactedView(summary_messages: tuple[Message, ...], message_entries: tuple[MessageEntry, ...], boundary: RetentionBoundary)` with `@property def latest_compaction` and `@property def messages -> list[Message]`.
  - `build_compacted_view(active_entries)` produces `summary_messages = ()` when `latest_compaction is None`, or `(UserMessage("What did we do so far?"), AssistantMessage([TextContent(text=latest.summary)], stop_reason=StopReason.STOP))` when `latest_compaction is not None`, and `message_entries` containing only the real `MessageEntry` items from `boundary.effective_start_index` onward.
  - `resolve_retention_boundary(active_entries)` (#67) already validates historical `kept_from_entry_id` references on the active branch and falls back to keep-nothing cleanly, recording diagnostics in `boundary.invalid_references`.
- `src/kon/core/token_estimation.py` defines:
  - `ContextCalibration(observed_tokens, denominator_tokens, view_tokens, overhead_tokens)` with `estimate_messages(messages: Iterable[Message]) -> int`, which computes `self._scaled(estimate_history_tokens(messages))` using exact integer ceiling scaling (with `scale >= 1.0`) and excludes prompt overhead.
  - `estimate_message_tokens(message)` accounts for `TextContent`, `ThinkingContent`, `ToolCall` (name + JSON arguments), and `ImageContent`.
- `src/kon/core/compaction.py` defines:
  - `retained_turn_budget(...) -> int` (#51), returning `0` on non-positive target or capacity and a bounded positive integer otherwise.

## Inherited Decisions

From Phase 1 design doc (`docs/design/2026-12-29_designdocs-compaction-and-prefix-cache.md`) and prerequisites (#45, #49, #51, #67):
- **Cut boundary invariant**: Retained context MUST start at a real `UserMessage` entry (`MessageEntry` holding `UserMessage`). Cutting mid-turn at an `AssistantMessage` or `ToolResultMessage` is forbidden so tool call/result pairs, signed thinking blocks, and role alternation remain intact across all providers.
- **Previous synthetic summary pair**: When present in `view.summary_messages`, it belongs solely to the summary input (exactly once) and can never supply a `kept_from_entry_id`.
- **Single-pass atomic partition**: The selector returns the pre-cut summary input and the first retained ID together so #53 never recalculates the boundary.
- **Reference validation ownership**: Existing historical `kept_from_entry_id` reference validation stays in `resolve_retention_boundary` (#67).
- **Scope boundary**: Pure offline logic in `src/kon/core/compaction.py` with unit tests in `tests/test_compaction.py`; no compaction wiring (#53), no file writes, no retries, no budget adjustment.

Revisit trigger check against the Phase 1 design doc: **no revisit triggers are hit** by this change.

## Decisions

### 1. Atomic result type and selector signature in `src/kon/core/compaction.py`

Add an immutable `RetentionPlan` dataclass and pure `select_recent_context()` function near `retained_turn_budget()` in `src/kon/core/compaction.py`:

```python
@dataclass(frozen=True)
class RetentionPlan:
    summary_messages: tuple[Message, ...]
    retained_entries: tuple[MessageEntry, ...]
    kept_from_entry_id: str | None

    @property
    def retained_messages(self) -> tuple[Message, ...]:
        return tuple(entry.message for entry in self.retained_entries)


def select_recent_context(
    view: CompactedView,
    calibration: ContextCalibration,
    keep_budget: int,
) -> RetentionPlan:
    ...
```

Why this shape:
- **Atomic and immutable**: `summary_messages` and `retained_entries` are `tuple`s inside a frozen dataclass, matching `CompactedView` and preventing accidental mutation by callers.
- **Complete partition without recalculation**: Callers (#53) pass `list(plan.summary_messages)` to summary generation and `plan.kept_from_entry_id` to `Session.append_compaction(...)`, while tests and callers can inspect both `plan.summary_messages` and `plan.retained_entries` / `plan.retained_messages` directly.
- **Exact partition invariant**: For every returned `RetentionPlan`:
  - `[*plan.summary_messages, *plan.retained_messages] == view.messages` (identical order, no gaps, no overlap).
  - When `plan.kept_from_entry_id is not None`: `plan.retained_entries` is non-empty, `plan.retained_entries[0].id == plan.kept_from_entry_id`, `isinstance(plan.retained_entries[0].message, UserMessage)`, and `len(plan.summary_messages) > len(view.summary_messages)`.
  - When `plan.kept_from_entry_id is None`: `plan.retained_entries == ()` and `plan.summary_messages == tuple(view.messages)`.

### 2. Input and selected-boundary validation (fail before returning any plan)

Structural validation runs **before** any early return (including `keep_budget <= 0` and empty `view.message_entries`) so invalid inputs can never silently yield a no-retention or partial plan. Boundary ID validation runs before returning a retaining plan. All validation failures raise `ValueError` with a clear diagnostic message:

1. **Upfront structural `view` validation**:
   - `view` must be a `CompactedView` instance.
   - `view.summary_messages` must be a `tuple` of valid `Message` instances (`UserMessage | AssistantMessage | ToolResultMessage`):
     - If `view.latest_compaction is None`, `view.summary_messages` must be empty (`len == 0`).
     - If `view.latest_compaction is not None`, `view.summary_messages` must be a 2-tuple `(UserMessage, AssistantMessage)` (the single previous synthetic summary pair).
   - `view.message_entries` must be a `tuple` of `MessageEntry` instances where every entry has:
     - a valid `Message` (`UserMessage | AssistantMessage | ToolResultMessage`)
     - a string ID (`isinstance(entry.id, str)`).
   - **Explicit non-duplication with #67**: `view.boundary.invalid_references` is NOT re-checked or rejected. If `build_compacted_view()` resolved a session containing an invalid historical reference, it already produced a valid keep-nothing `CompactedView` and `select_recent_context` accepts it normally.
2. **Upfront `calibration` validation**:
   - `calibration` must be a `ContextCalibration` instance.
   - Each integer field (`observed_tokens`, `denominator_tokens`, `view_tokens`, `overhead_tokens`) must satisfy `type(value) is int and value >= 0` (rejecting `bool`, `float`, `None`, and negative integers).
   - During candidate evaluation, the value returned by `calibration.estimate_messages(suffix)` must also satisfy `type(tokens) is int and tokens >= 0`; otherwise raise `ValueError`.
3. **Upfront `keep_budget` validation**:
   - `keep_budget` must satisfy `type(keep_budget) is int` (rejecting `bool`, `float`, `None`, `str`).
   - Non-positive integers (`<= 0`) are valid and select no retention.
4. **Selected cut-boundary ID validation (Option b)**:
   - When a retaining cut boundary `cut_index` (`0 < cut_index < len(entries)`) is chosen, validate `candidate_id = entries[cut_index].id` before returning the plan:
     - `candidate_id != ""` (non-empty string, matching `#67`'s `kept_id == ""` check in `src/kon/session.py`).
     - `candidate_id` is unique within `view.message_entries` (occurs exactly once across `view.message_entries`), so `kept_from_entry_id` unambiguously identifies the cut boundary.
   - Unrelated non-cut entries (e.g., an earlier entry with a duplicate or whitespace ID that is not selected as `kept_from_entry_id`) are NOT rejected, staying consistent with `#67` and avoiding permanently blocking `#53` compaction while still refusing to guess an ID or return an ambiguous boundary.

Never guess an ID, never split a turn, and never mutate or repair `view` or its entries.

### 3. Backward walk, exact-fit / one-over, and no-retention / all-fit rules

Let `entries = view.message_entries` and `all_messages = (*view.summary_messages, *(e.message for e in entries))`.

1. Validate `view`, `calibration`, and `keep_budget`.
2. If `keep_budget <= 0` or `not entries`:
   - Return `RetentionPlan(summary_messages=all_messages, retained_entries=(), kept_from_entry_id=None)`.
   - When `entries` is empty, returning no retention leaves existing caller eligibility checks intact.
3. Walk backward with `idx` from `len(entries) - 1` down to `0`:
   - Skip any entry where `not isinstance(entries[idx].message, UserMessage)`.
   - Compute `suffix_messages = tuple(e.message for e in entries[idx:])`.
   - Evaluate `suffix_tokens = calibration.estimate_messages(suffix_messages)` and validate `type(suffix_tokens) is int and suffix_tokens >= 0`.
   - If `suffix_tokens <= keep_budget`:
     - Record `cut_index = idx` and continue walking backward to check whether an older `UserMessage` also fits.
   - Else (`suffix_tokens > keep_budget`):
     - Stop walking (`break`), because `ContextCalibration.estimate_messages` is monotonically non-decreasing as earlier messages are prepended to the suffix; no older `UserMessage` can fit.
4. Decide retention from `cut_index`:
   - If `cut_index is None` (oversized latest turn or no `UserMessage` in `entries`):
     - Return no retention (`summary_messages=all_messages`, `retained_entries=()`, `kept_from_entry_id=None`).
   - If `cut_index == 0` (**all turns fit**):
     - Keeping from `entries[0]` would retain every real entry, leaving `entries[:0]` empty — meaning `summary_messages` would be empty (when no earlier summary exists) or contain only `view.summary_messages` (when an earlier summary exists).
     - Return no retention (`summary_messages=all_messages`, `retained_entries=()`, `kept_from_entry_id=None`), giving summarization real material to process and avoiding re-summarizing the old summary alone.
   - Otherwise (`0 < cut_index < len(entries)`):
     - Validate that `entries[cut_index].id` is non-empty (`!= ""`) and unique within `entries`; raise `ValueError` otherwise.
     - Return:
       ```python
       RetentionPlan(
           summary_messages=(*view.summary_messages, *(e.message for e in entries[:cut_index])),
           retained_entries=entries[cut_index:],
           kept_from_entry_id=entries[cut_index].id,
       )
       ```

### 4. Previously retained turns, leading non-UserMessage entries, tool calls, and thinking blocks

- **Previously retained turns**: Because `build_compacted_view()` starts `view.message_entries` at `effective_start_index`, the first retained `UserMessage` from the previous compaction (`U_a`) is always `view.message_entries[0]` and never has earlier real entries before it:
  - When a previous compaction retained multiple turns (e.g., `U_a ... U_b`) and newer turns follow, the selector can pick a non-first previously retained `UserMessage` (e.g., `U_b` at `cut_index > 0`) as `kept_from_entry_id`, leaving the previous synthetic summary pair once plus `U_a`'s turn in `summary_messages` while preserving `U_b`'s real entry ID.
  - When `keep_budget` fits all the way back to the first previously retained entry (`U_a` at `view.message_entries[0]`), `cut_index == 0` triggers the all-turns-fit no-retention rule so summarization receives all real turns rather than re-summarizing the old summary pair alone.
- **Leading non-`UserMessage` entries**: A keep-nothing compaction mid-tool-loop can leave a `CompactedView` whose `message_entries` starts with `AssistantMessage` / `ToolResultMessage` entries before the first `UserMessage` at index `k > 0`:
  - If the suffix from `k` fits within `keep_budget`, `cut_index == k > 0`: `summary_messages` receives any previous synthetic summary pair plus those leading real entries (`entries[:k]`, which are real material to summarize), and `retained_entries` starts at `entries[k]` with `kept_from_entry_id = entries[k].id`.
  - If a view has a previous synthetic summary pair plus only leading non-`UserMessage` entries (no `UserMessage` at all), `cut_index` is `None` and the selector returns no retention (`kept_from_entry_id = None`, `retained_entries = ()`, `summary_messages` equal to the previous summary pair followed by those real entries).
- **Tool calls and results**: Because every cut occurs immediately before a `UserMessage`, an `AssistantMessage` containing `ToolCall` blocks and its subsequent `ToolResultMessage` entries belong to the same user turn and stay together on the same side of the partition.
- **Assistant thinking blocks**: `AssistantMessage` entries containing `ThinkingContent` (with or without `signature`) are measured by `estimate_message_tokens` (via `len(block.thinking)`) and preserved verbatim in whichever side of the partition holds their turn.

### 5. Exact calibration semantics

Calling `calibration.estimate_messages(suffix_messages)` on the complete candidate suffix (rather than summing per-message scaled estimates) preserves `ContextCalibration`'s single-ceiling rounding contract from #45 and excludes prompt overhead (`system_prompt + tools`), which is already deducted when computing `keep_budget` in #51.

## Risks / Trade-offs

- **[Trade-off] Walking candidate suffixes by calling `calibration.estimate_messages(entries[idx:])` per `UserMessage` (O(n^2) in worst-case turn count)**: For typical compaction views (tens to low hundreds of turns), this is sub-millisecond and guarantees exact parity with `ContextCalibration.estimate_messages` (including single-ceiling scaling and any future updates to `ContextCalibration`). → Mitigation: Early `break` on the first `UserMessage` suffix exceeding `keep_budget` avoids scanning older history once the budget is exceeded; the implementation carries a brief `# deliberate:` comment noting the small-view bound and the prefix-sum upgrade path if views ever grow large.
- **[Trade-off] Strict `CompactedView` summary-pair consistency check**: Rejecting manually constructed `CompactedView` instances where `summary_messages` disagrees with `latest_compaction` (e.g., 1 summary message or non-empty `summary_messages` when `latest_compaction is None`) catches malformed views early without affecting any view produced by `build_compacted_view()`. → Mitigation: Unit tests build views via `Session` / `build_compacted_view()` for normal cases and construct malformed `CompactedView` instances explicitly to test invalid-input rejection.

## Escalation

None. No Design Doc `Key decisions` conflicts or revisit triggers were encountered.
