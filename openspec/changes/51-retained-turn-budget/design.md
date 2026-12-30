# Design

## Context

See `proposal.md` for motivation and scope (Issue #51, Part of #39 Phase 1 Step 4/4, `C2a`).

Current state in the codebase (at `1e90ca6`):
- `src/kon/core/compaction.py` defines:
  - `summary_output_cap(context_window: int | None, provider_max_tokens: int | None, buffer_tokens: int) -> int`: resolves output cap `R` via `fit_output_tokens(context_window, provider_max_tokens, buffer_tokens)` when `provider_max_tokens` is positive and `context_window` is known, else `buffer_tokens`.
  - `fit_output_tokens(context_window: int, max_output_tokens: int, buffer_tokens: int) -> int`: caps output budget on small windows using `small_window_reserve = max(1, context_window // 4)`.
  - `is_overflow(usage: Usage, context_window: int, max_output_tokens: int, buffer_tokens: int) -> bool`: computes `reserved = min(buffer_tokens, max_output_tokens, context_window // 4)` and `usable = context_window - reserved`, returning `count >= usable`.
- `src/kon/core/token_estimation.py` defines `estimate_text_tokens(text)` (`(len(text) + 3) // 4`) and `ContextCalibration.estimate_overhead() -> int` (returning the calibrated `system_prompt + tools` token budget for callers such as upcoming #52 / `C2b`).
- Fixed post-compaction text currently constructed in the codebase:
  - Synthetic summary pair user prompt in `src/kon/session.py` (`Session.messages`): `"What did we do so far?"` (22 chars -> 6 tokens).
  - Synthetic continuation user message in `src/kon/loop.py` (`Agent._check_compaction`): `"Continue if you have next steps, or stop and ask for clarification if you are unsure how to proceed. If there is nothing to do don't add a large preamble, just summarise everything so far in 2-3 lines and be done."` (213 chars -> 54 tokens).

## Inherited Decisions

From Phase 1 design doc (`docs/design/2026-12-29_designdocs-compaction-and-prefix-cache.md`) and Issue #46 (`A3c`):
- **Usable window alignment**: `usable = context_window - min(buffer_tokens, max_output_tokens, context_window // 4)`, matching `is_overflow()`.
- **Shared output reserve `R`**: Use the same output reserve `R` as the summary request (`summary_output_cap(context_window, max_output_tokens, buffer_tokens)`, i.e., `fit_output_tokens()` when provider limit is set, or `buffer_tokens` when unset) to avoid circular dependency between summary size and cut position.
- **Retention budget formula**:
  - `remaining = usable - est(system + tools) - R - est(fixed text)`
  - `keep_budget = min(keep_recent_tokens, floor(usable * 0.30), remaining)`
  - When `keep_recent_tokens <= 0` or `keep_budget <= 0`, keep nothing (`0`).
- **Scope boundary**: Issue #51 is a pure calculation in `src/kon/core/compaction.py` with unit tests in `tests/test_compaction.py`; no config reads, transcript traversal, model calls, or session writes.

Revisit trigger check against the Phase 1 design doc: **no revisit triggers are hit** by this change.

## Decisions

### 1. Pure function signature and location in `src/kon/core/compaction.py`

Place `retained_turn_budget()` near `is_overflow()` in `src/kon/core/compaction.py`, using keyword-only parameters to avoid positional mix-ups among multiple `int` arguments (matching `calculate_request_budget()`):

```python
_SUMMARY_PAIR_USER_TEXT = "What did we do so far?"
_CONTINUATION_MESSAGE_TEXT = (
    "Continue if you have next steps, or stop and ask for clarification if you"
    " are unsure how to proceed. If there is nothing to do don't add a large"
    " preamble, just summarise everything so far in 2-3 lines and be done."
)
FIXED_COMPACTION_OVERHEAD_TOKENS = estimate_text_tokens(
    _SUMMARY_PAIR_USER_TEXT
) + estimate_text_tokens(_CONTINUATION_MESSAGE_TEXT)


def retained_turn_budget(
    *,
    context_window: int,
    max_output_tokens: int | None,
    buffer_tokens: int,
    keep_recent_tokens: int,
    overhead_tokens: int = 0,
) -> int:
    """Calculate the maximum token budget for recent turns retained across compaction."""
    if keep_recent_tokens <= 0 or context_window <= 0:
        return 0

    output_reserve = summary_output_cap(context_window, max_output_tokens, buffer_tokens)
    reserved = min(buffer_tokens, output_reserve, context_window // 4)
    usable = context_window - reserved
    if usable <= 0:
        return 0

    remaining = (
        usable - max(0, overhead_tokens) - output_reserve - FIXED_COMPACTION_OVERHEAD_TOKENS
    )
    if remaining <= 0:
        return 0

    window_cap = (usable * 30) // 100
    return min(keep_recent_tokens, window_cap, remaining)
```

### 2. Parameter semantics

- `context_window: int`: Total model context window in tokens. Non-positive values (`<= 0`) have no usable capacity and return `0`.
- `max_output_tokens: int | None`: Provider/model output cap. Passed to `summary_output_cap(context_window, max_output_tokens, buffer_tokens)`:
  - When positive, `summary_output_cap()` fits it via `fit_output_tokens(context_window, max_output_tokens, buffer_tokens)`.
  - When `None` or `<= 0` (unset), `summary_output_cap()` falls back to `buffer_tokens`.
- `buffer_tokens: int`: Compaction reserve buffer (passed as a parameter; no config reads).
- `keep_recent_tokens: int`: Requested retention target (passed as a parameter; no config reads). `<= 0` returns `0`.
- `overhead_tokens: int = 0`: Pre-estimated token cost of `system_prompt + tools` (`est(system + tools)`), accepting either a heuristic estimate or `ContextCalibration.estimate_overhead()` from #45/#52. Negative values are clamped to `0` via `max(0, overhead_tokens)` so invalid input cannot inflate `remaining`.

### 3. Handling `R` and `usable` consistently with `is_overflow()`

- `output_reserve = summary_output_cap(context_window, max_output_tokens, buffer_tokens)` guarantees the retained-turn budget uses the exact same `R` as `calculate_request_budget()`.
- `reserved = min(buffer_tokens, output_reserve, context_window // 4)`:
  - For every positive `max_output_tokens` and `context_window >= 1`, `fit_output_tokens()` returns either `max_output_tokens` or `min(max_output_tokens, max(1, context_window // 4))`, so `min(buffer_tokens, output_reserve, context_window // 4)` is algebraically identical to `is_overflow()`'s `min(buffer_tokens, max_output_tokens, context_window // 4)`.
  - When `max_output_tokens` is unset (`None` or `<= 0`), `output_reserve == buffer_tokens`, so `reserved = min(buffer_tokens, context_window // 4)` instead of collapsing `reserved` to `0`.
- `is_overflow()` itself is left unmodified so existing overflow threshold behavior and `TestIsOverflow` tests remain completely preserved.

### 4. Fixed summary-pair and continuation text overhead

- The synthetic summary pair in `Session.messages` consists of:
  1. `UserMessage(content="What did we do so far?")` -> fixed text, `estimate_text_tokens(...) == 6`.
  2. `AssistantMessage(content=[TextContent(text=summary)])` -> variable summary text, already bounded by `output_reserve` (`R`).
- The synthetic continuation message in `Agent._check_compaction` is:
  - `UserMessage(content="Continue if you have next steps, ...")` -> fixed text, `estimate_text_tokens(...) == 54`.
- Charging `estimate_text_tokens(_SUMMARY_PAIR_USER_TEXT) + estimate_text_tokens(_CONTINUATION_MESSAGE_TEXT)` (`6 + 54 = 60` tokens) matches `estimate_history_tokens()`'s per-message rounding contract (one ceiling per message) rather than concatenating both strings (which would yield 59 tokens and underestimate by 1).
- Keeping the two strings as private constants in `src/kon/core/compaction.py` avoids modifying `src/kon/session.py` or `src/kon/loop.py`, respecting Issue #51's strict file boundary.

### 5. Exact integer floor and edge cases

- **Exact floor for 30% cap**: `(usable * 30) // 100` computes `floor(usable * 0.30)` with exact integer arithmetic, avoiding IEEE-754 float precision issues (e.g., `0.30` being slightly less than `3/10` in binary64).
  - Divisible window (exact boundary): `usable = 10_000` -> `window_cap = 3_000`.
  - Non-divisible window (rounds down): `usable = 10_003` -> `(10_003 * 30) // 100 = 3_000` (not `3_001`); `usable = 6_144` (8k window with `R = 2_048`) -> `(6_144 * 30) // 100 = 1_843` (`1843.2` rounded down).
- **Zero or negative target**: `keep_recent_tokens <= 0` returns `0` immediately.
- **Non-positive capacity**:
  - Oversized `overhead_tokens` (e.g., `overhead_tokens >= usable - R - FIXED_COMPACTION_OVERHEAD_TOKENS`) yields `remaining <= 0` -> returns `0`.
  - Small window (e.g., `context_window = 8_192`, `max_output_tokens = 16_384`, `buffer_tokens = 20_000`) fits `R = fit_output_tokens(8_192, 16_384, 20_000) = 2_048`, `usable = 6_144`, `window_cap = 1_843`, and returns `0` once `overhead_tokens >= 4_036` (`6_144 - 2_048 - 60`).
  - Tiny windows below 4 (`context_window in {1, 2, 3}`): `fit_output_tokens()` returns `1`, `context_window // 4 == 0`, `remaining <= 0` -> returns `0` cleanly without division or sign errors.
  - Non-positive `context_window <= 0`: returns `0` immediately without calling `fit_output_tokens()`.
- **Post-compaction room invariant**: Whenever `budget = retained_turn_budget(...) > 0`, `budget <= remaining`, which guarantees:
  `max(0, overhead_tokens) + output_reserve + FIXED_COMPACTION_OVERHEAD_TOKENS + budget <= usable`.

## Risks / Trade-offs

- **[Trade-off] Duplicating the two fixed message strings in `compaction.py` rather than importing them from `session.py` / `loop.py`**: Keeps Issue #51 strictly bounded to `src/kon/core/compaction.py` and `tests/test_compaction.py` and avoids circular imports (`loop.py` imports `compaction.py`). → Mitigation: Unit tests assert the exact fixed overhead against the known summary-pair and continuation strings; a later integration step can optionally share the constants from `compaction.py` if desired.
- **[Trade-off] Always reserving continuation text even in `pause` mode**: Conservatively reserves 54 tokens even when `on_overflow == "pause"`. → Mitigation: Required by the Phase 1 design doc and Issue #51 to keep the function pure (no config reads) and uniform across modes; 54 tokens is negligible relative to usable windows.

## Escalation

None. No Design Doc `Key decisions` conflicts or revisit triggers were encountered.
