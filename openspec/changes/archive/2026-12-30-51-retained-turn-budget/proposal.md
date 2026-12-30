# Proposal

## Goal

Calculate a safe token budget for recent turns retained across compaction so retained context fits alongside the next summary, system prompt, tools, and continuation message without triggering immediate re-overflow.

## Why

Phase 1 of session compaction (#39) is introducing recent-context retention (`keep_recent_tokens`) so turns immediately before compaction are preserved verbatim instead of discarded. Before cut-point selection (#52 / `C2b`) can decide how many trailing `UserMessage` turns to keep, compaction needs a pure, self-contained calculation for the maximum token budget those retained turns may occupy.

Without a bounded budget that accounts for the usable context window, the 30% retention cap, prompt/tool overhead, the reserved summary output `R`, and the fixed synthetic summary-pair and continuation text, retaining recent turns could leave too little room after compaction and cause the very next turn to overflow again.

This change (Issue #51, Part of #39 Phase 1 Step 4/4, `C2a`) adds that pure retained-turn budget calculation near `is_overflow()` in `src/kon/core/compaction.py` and covers it with unit tests in `tests/test_compaction.py`.

## What Changes

- Add a pure retained-turn budget calculation (`retained_turn_budget()`) and fixed post-compaction text overhead constant (`FIXED_COMPACTION_OVERHEAD_TOKENS`) near `is_overflow()` in `src/kon/core/compaction.py` that:
  - Accepts the requested retention target (`keep_recent_tokens`), `context_window`, `max_output_tokens`, `buffer_tokens`, and estimated `overhead_tokens` (`est(system + tools)`) directly as parameters.
  - Reuses the same output reserve `R` as the summary request via `summary_output_cap(context_window, max_output_tokens, buffer_tokens)` (fitted via `fit_output_tokens()` when set, or `buffer_tokens` when unset).
  - Computes `usable = context_window - min(buffer_tokens, R, context_window // 4)` (matching `is_overflow()` for all positive `max_output_tokens`), `remaining = usable - overhead_tokens - R - est(fixed text)`, and `keep_budget = min(keep_recent_tokens, floor(usable * 0.30), remaining)` using exact integer arithmetic.
  - Returns `0` when the requested target is `<= 0` or remaining/usable capacity is non-positive.
  - Leaves `is_overflow()` and its existing overflow threshold behavior unchanged.
- Add table-driven and edge-case unit tests in `tests/test_compaction.py` covering all three limiting terms, exact boundaries and rounding down on non-divisible windows, zero/negative targets, oversized prompt overhead, small windows using `fit_output_tokens()` (including windows below 4), unset `max_output_tokens` fallback to `buffer_tokens`, the post-compaction room invariant (`overhead_tokens + R + fixed_text + keep_budget <= usable`), and preservation of existing `is_overflow()` tests.

### Out of Scope

- Configuration schema changes or configuration reads (`[compaction] keep_recent_tokens`).
- Transcript traversal or `UserMessage` cut-point selection (tracked in #52 / `C2b`).
- Model/provider calls, `Agent` loop wiring, or `ConversationRuntime` changes.
- Session JSONL schema changes or session writes.

## Capabilities

### New Capabilities
<!-- None: this change extends the existing session-compaction capability. -->

### Modified Capabilities
- `session-compaction`: Add a pure retained-turn token budget calculation bounded by the requested target, 30% of the usable context window (floored), and remaining usable capacity after system/tool overhead, output reserve `R`, and fixed summary-pair plus continuation text, returning `0` on zero target or non-positive capacity while preserving the existing overflow threshold.

## Impact

- **Core modules**:
  - `src/kon/core/compaction.py`: Add `FIXED_COMPACTION_OVERHEAD_TOKENS` (derived from the fixed synthetic summary-pair user text and continuation message text) and `retained_turn_budget()` near `is_overflow()`.
- **Tests**:
  - `tests/test_compaction.py`: Add unit tests for `retained_turn_budget()` and verify existing `TestIsOverflow` tests remain green and unchanged.
