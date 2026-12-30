# Proposal

## Goal

Select a whole-turn recent-context suffix and its complementary pre-cut summary input in one pure, side-effect-free operation so callers can use both outputs together without recalculating the retention boundary.

## Why

Phase 1 of session compaction (#39) has established the three prerequisites for recent-context retention:
- Calibrated context token estimation (`ContextCalibration` in #45 / `A3b`)
- ID-bearing compacted view (`CompactedView` in #49 / `B2b`, built on #67's `resolve_retention_boundary`)
- Safe retained-turn token budget (`retained_turn_budget()` in #51 / `C2a`)

Before automatic and manual compaction (#53 / `C3a`) can persist retained turns, compaction needs a pure selector that turns a `CompactedView`, a `ContextCalibration`, and a `keep_budget` into an atomic partition: the pre-cut summary input messages and the `kept_from_entry_id` (plus retained suffix) together.

Computing both sides atomically guarantees that the summary input and the retained suffix form an exact, gap-free, overlap-free partition of the original view, keeps the previous synthetic summary pair in the summary input exactly once without ever selecting it as a retained boundary, preserves tool-call/result pairs and assistant thinking blocks by cutting only at `UserMessage` boundaries, and prevents callers from drifting by recalculating the cut point separately.

This change (Issue #52, Part of #39 Phase 1 Step 4/4, `C2b`) adds that pure selector and atomic plan type to `src/kon/core/compaction.py` and covers it with offline unit tests in `tests/test_compaction.py`.

## What Changes

- Add an immutable atomic result type (`RetentionPlan`) and pure selector (`select_recent_context(view, calibration, keep_budget)`) in `src/kon/core/compaction.py` that:
  - Accepts the ID-bearing `CompactedView` (#49), `ContextCalibration` (#45), and `keep_budget: int` (#51).
  - Validates the view, calibration, budget, and any selected boundary ID before returning a plan, raising `ValueError` if a complete and consistent partition cannot be produced (never guessing an ID, splitting a turn, or repairing history, and without duplicating #67's existing reference validation).
  - Walks backward over real `view.message_entries` and selects the oldest eligible `UserMessage` whose complete calibrated suffix fits within `keep_budget`.
  - Returns the pre-cut `summary_messages`, `kept_from_entry_id`, and `retained_entries` (with `retained_messages` property) atomically so `[*plan.summary_messages, *plan.retained_messages] == view.messages` in exact order with no gaps or overlap, keeping any previous synthetic summary pair in `summary_messages` exactly once and never supplying a retained ID from it.
  - Preserves tool calls with their `ToolResultMessage` responses and preserves `AssistantMessage` `ThinkingContent` blocks intact on whichever side of the partition holds their turn.
  - Returns no retention (`kept_from_entry_id=None`, `retained_entries=()`, `summary_messages` equal to the full current view) for non-positive budgets, oversized latest turns, views with no eligible `UserMessage` boundary, views with no real entries (leaving caller eligibility checks intact), and all-turns-fit cases (both with and without an earlier summary, where keeping every real turn would leave an empty summary input or only the previous synthetic summary pair).
- Add offline unit tests in `tests/test_compaction.py` covering exact fit, one token over, multiple candidate turns (including a previously retained turn), all no-retention cases, both all-fit cases, tool/thinking blocks, invalid-input rejection without partial results, immutability of input entries, and zero provider or persistence calls.

### Out of Scope

- Automatic or manual compaction wiring (`Agent`, `ConversationRuntime`, `prepare_compaction_input`) — tracked in #53.
- Session persistence or file writes (`Session.append_compaction`).
- Split-turn retention (cutting at `AssistantMessage` or `ToolResultMessage` boundaries).
- Chunked summarization, retries, or budget adjustment.
- Existing `kept_from_entry_id` reference validation on load or branch resolution — owned by #67 (`resolve_retention_boundary`).

## Capabilities

### New Capabilities
<!-- None: this change extends the existing session-compaction capability. -->

### Modified Capabilities
- `session-compaction`: Add pure whole-turn recent-context boundary selection returning an atomic partition (`RetentionPlan`) over `CompactedView`, `ContextCalibration`, and `keep_budget`, enforcing partition invariants, no-retention and all-turns-fit rules, tool/thinking preservation, and upfront invalid-input rejection.

## Impact

- **Core modules**:
  - `src/kon/core/compaction.py`: Add `RetentionPlan` frozen dataclass and `select_recent_context()` pure selector alongside `retained_turn_budget()`.
- **Tests**:
  - `tests/test_compaction.py`: Add `TestSelectRecentContext` offline unit test suite.
