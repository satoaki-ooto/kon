# Tasks

## Work Item Plan

- **WI-1 (single Work Item, sequential)**: Issue #51 is tightly scoped to a single pure function and fixed-overhead constant in `src/kon/core/compaction.py` plus unit tests in `tests/test_compaction.py`. There are no independent modules or parallelizable slices, so executing as 1 sequential WI avoids unnecessary coordination and merge overhead.
  - **File boundaries (WI-1)**:
    - Production: `src/kon/core/compaction.py`
    - Tests: `tests/test_compaction.py`
  - **Parallel WIs**: None (1 sequential WI).
  - **Dependencies**: Task 1.1 (`compaction.py` pure calculation) -> Task 1.2 (`tests/test_compaction.py` unit tests & overflow preservation) -> Task 2.1 (`mise run check`).

## 1. WI-1: Pure Retained-Turn Budget Calculation and Unit Tests

- [ ] 1.1 Add `_SUMMARY_PAIR_USER_TEXT`, `_CONTINUATION_MESSAGE_TEXT`, `FIXED_COMPACTION_OVERHEAD_TOKENS`, and `retained_turn_budget(*, context_window, max_output_tokens, buffer_tokens, keep_recent_tokens, overhead_tokens=0)` near `is_overflow()` in `src/kon/core/compaction.py` per `design.md` (reusing `summary_output_cap()` / `fit_output_tokens()`, computing `usable = context_window - min(buffer_tokens, output_reserve, context_window // 4)`, using exact integer floor `(usable * 30) // 100`, returning `0` on `keep_recent_tokens <= 0` or non-positive capacity, and leaving `is_overflow()` untouched). 検証: `uv run python -m pytest tests/test_compaction.py -k "TestIsOverflow or TestRetainedTurnBudget"`
- [ ] 1.2 Add `TestRetainedTurnBudget` in `tests/test_compaction.py` covering: (a) table-driven tests for all three limiting terms (`keep_recent_tokens`, `floor(usable * 0.30)`, `remaining`), including an exact 30% boundary and rounding down on a non-divisible window; (b) zero and negative `keep_recent_tokens` returning `0`; (c) non-positive capacity cases: oversized `overhead_tokens` (exact zero and negative `remaining`), small window (e.g. 8,192) using `fit_output_tokens()` (both positive budget and exhausted overhead), tiny windows below 4 (`1`, `2`, `3`), and non-positive `context_window` (`0`, `-1`); (d) unset `max_output_tokens` (`None`, `0`, `-1`) falling back to `buffer_tokens` for `R`; (e) invariant assertion that every positive budget satisfies `max(0, overhead_tokens) + R + fixed_text_tokens + keep_budget <= usable`; and (f) confirming all existing `TestIsOverflow` tests remain unchanged and pass. 検証: `uv run python -m pytest tests/test_compaction.py`

## 2. Full-Suite Verification

- [ ] 2.1 Run `mise run check` (format check, lint, typecheck, `uv lock --check`, and full pytest suite) and confirm all checks pass. 検証: `mise run check`

## Workflow follow-up

- Archive the change (`51-retained-turn-budget`) in Stage B2-Int after WI-1 passes review and integration checks.
