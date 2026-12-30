# Spec Delta

## ADDED Requirements

### Requirement: Retained turn token budget bounds recent context safely
Compaction SHALL provide a pure `retained_turn_budget(...)` calculation near `is_overflow()` returning `min(keep_recent_tokens, (usable * 30) // 100, remaining)`, using `R = summary_output_cap(context_window, max_output_tokens, buffer_tokens)`, `usable = context_window - min(buffer_tokens, R, context_window // 4)`, and `remaining = usable - max(0, overhead_tokens) - R - est(fixed text)`.

#### Scenario: Each of the three limiting terms bounds keep_budget
- **WHEN** `retained_turn_budget` is evaluated in cases where (a) `keep_recent_tokens` is smallest, (b) `floor(usable * 0.30)` is smallest, and (c) `remaining` is smallest
- **THEN** the returned budget equals the smallest of the three terms in each case

#### Scenario: Exact boundary and rounding down on a non-divisible window
- **WHEN** `usable` is evenly divisible by 10 (exact 30% boundary) or not evenly divisible by 10 (fractional 30% value) and the 30% cap is the limiting term
- **THEN** the returned budget equals exact `(usable * 30) // 100` on the divisible boundary and rounds down to the integer floor on the non-divisible window

#### Scenario: Unset max_output_tokens falls back to buffer_tokens for R
- **WHEN** `max_output_tokens` is `None` or non-positive
- **THEN** `R` equals `buffer_tokens` and `usable` reserves `min(buffer_tokens, context_window // 4)`

#### Scenario: Positive budget leaves room for reserved output and fixed text inside usable window
- **WHEN** `retained_turn_budget` returns a positive budget `keep_budget > 0`
- **THEN** `max(0, overhead_tokens) + R + est(fixed text) + keep_budget <= usable` holds, where `est(fixed text)` sums per-message token estimates of the synthetic summary-pair user prompt and continuation message

### Requirement: Zero target or non-positive capacity returns zero while preserving overflow threshold
`retained_turn_budget(...)` SHALL return `0` when the requested target is non-positive or no usable capacity remains (including small windows fitted via `fit_output_tokens()`), without config reads, transcript traversal, model calls, session writes, or changing `is_overflow()`.

#### Scenario: Zero or negative target returns zero
- **WHEN** `keep_recent_tokens` is `0` or negative
- **THEN** `retained_turn_budget` returns `0` regardless of available context window capacity

#### Scenario: Non-positive capacity from oversized overhead or non-positive window returns zero
- **WHEN** `overhead_tokens` leaves `remaining <= 0` (including exact zero and negative remaining), or `context_window <= 0`
- **THEN** `retained_turn_budget` returns `0`

#### Scenario: Small window uses fit_output_tokens and tiny windows below 4 return zero
- **WHEN** `context_window` is a small window (such as 8,192 with a larger `max_output_tokens`) or a tiny window below 4 (1, 2, or 3)
- **THEN** `R` is fitted via `fit_output_tokens(context_window, max_output_tokens, buffer_tokens)`, a small window with remaining room returns the bounded positive budget, a small window with oversized overhead returns `0`, and tiny windows below 4 return `0` without error

#### Scenario: Existing overflow threshold behavior is preserved
- **WHEN** `is_overflow` is evaluated on usage below, at, and above the usable threshold
- **THEN** `is_overflow` preserves its existing threshold calculation and test expectations unchanged
