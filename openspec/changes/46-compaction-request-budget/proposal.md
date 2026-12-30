# Proposal

## Goal

Budget the actual initial or update summary request consistently across automatic and manual compaction.

## Why

After Issue #43 (`A2`) switched compaction to iteratively summarize the current compacted view and Issue #45 (`A3b`) added calibrated context token estimation in `src/kon/core/token_estimation.py`, both `Agent._check_compaction()` (`src/kon/loop.py`) and `ConversationRuntime.compact_now()` (`src/kon/runtime.py`) still pass `tokens_before` (the last observed assistant usage, or `0` after a fresh compaction) directly to `summary_max_tokens(context_window, tokens_before, provider.config.max_tokens)`. That has three concrete gaps:

1. It ignores the actual request input being sent—the calibrated estimate of the selected messages, system prompt, and tool definitions plus the exact summarization instruction (`SUMMARIZATION_PROMPT` or `UPDATE_SUMMARIZATION_PROMPT`)—so an immediate second manual `/compact` (`tokens_before == 0`) or a turn with large unmeasured tool results can leave `max_tokens` too loose and exceed the context window.
2. It relies on `_SUMMARY_MARGIN = 256` to absorb both the summarization prompt and tokenization rounding, even though `UPDATE_SUMMARIZATION_PROMPT` alone exceeds 256 tokens.
3. It uses raw `provider.config.max_tokens` rather than the fitted provider cap (`fit_output_tokens`) or `buffer_tokens` when unset, and duplicates the call-site logic across `loop.py` and `runtime.py` without exposing a reusable budget calculation for `/handoff` (#47).

This change (Issue #46, Part of #39 Phase 1 Step 2/4, `A3c`) replaces the `tokens_before`-based clamp with a shared, calibrated request-budget calculation in `src/kon/core/compaction.py`.

## What Changes

- Add shared request-budget helpers (`RequestBudget`, `summary_output_cap()`, and `calculate_request_budget()`) in `src/kon/core/compaction.py` that:
  - Calibrate the active compaction interval via `calibrate_context(active_entries, view_messages, system_prompt=..., tools=...)` and estimate the actual request input as the calibrated view of the selected messages (including system prompt and tool budget) plus the exact appended instruction (`estimate_text_tokens(instruction)`).
  - Resolve the output cap `R` as the fitted provider cap (`fit_output_tokens(context_window, provider_max_tokens, buffer_tokens)`) when set, or `buffer_tokens` when unset.
  - Clamp output via `summary_max_tokens(context_window, input_estimate, R)`, reserving `_SUMMARY_MARGIN = 256` strictly for tokenization rounding separately from the instruction.
  - Preserve `None` return behavior when `context_window` is unknown (`None`) or already exhausted (`context_window - input_estimate - 256 <= 0`).
  - Expose `calculate_request_budget()` and `summary_output_cap()` for reuse by upcoming `/handoff` (#47) and retention budget (#51) work.
- Wire both `Agent._check_compaction()` (`src/kon/loop.py`) and `ConversationRuntime.compact_now()` (`src/kon/runtime.py`) to share `calculate_request_budget()`, keeping `tokens_before` strictly for reporting (`CompactionEntry.tokens_before`, `CompactionEndEvent.tokens_before`, `CompactionResult.tokens_before`) and preserving the `did_compact` small-window loop guard.
- Add tests in `tests/test_compaction.py` and `tests/test_context_window_override.py` recording `max_tokens` for initial and update prompts across automatic and manual paths, covering model and default context windows, large prompts with little room remaining, unset provider cap (`buffer_tokens` fallback), `tokens_before` reporting separation, unknown/exhausted window `None` behavior, and the `did_compact` loop guard.

### Out of Scope

- Enabling `tools` on summary requests (`generate_summary()` continues to pass `tools=None` to `provider.stream()`).
- Integrating request-budget clamping into `/handoff` (tracked in #47 / `A4`).
- Recent-context retention budget and cut-point selection (tracked in #51 / `C2a` and #52 / `C2b`).
- Changing the session JSONL schema (`CURRENT_VERSION`, `CompactionEntry` fields) or `is_overflow` thresholds.

## Capabilities

### New Capabilities
<!-- None: this change extends the existing session-compaction capability. -->

### Modified Capabilities
- `session-compaction`: Clamp automatic and manual compaction output budgets (`max_tokens`) against the calibrated request input estimate (selected messages, system/tool budget, and exact initial/update instruction) with fitted provider cap or `buffer_tokens` fallback and a separate 256-token margin, while keeping `tokens_before` reporting separate and preserving unknown/exhausted `None` behavior and the `did_compact` loop guard.

## Impact

- **Core modules**:
  - `src/kon/core/compaction.py`: Add `RequestBudget`, `summary_output_cap()`, and `calculate_request_budget()`; update `summary_max_tokens()` parameter/docstring to reflect `input_estimate` and separate `_SUMMARY_MARGIN = 256`.
- **Callers**:
  - `src/kon/loop.py`: `Agent._check_compaction()` uses `calculate_request_budget()` for `max_tokens` while keeping `tokens_before` for reporting and preserving `did_compact`.
  - `src/kon/runtime.py`: `ConversationRuntime.compact_now()` uses `calculate_request_budget()` for `max_tokens` (resolving override / catalog / agent / default context window consistently) while keeping `tokens_before` for reporting.
- **Tests**:
  - `tests/test_compaction.py`: Unit and integration tests for request budget calculation and `max_tokens` recording in automatic and manual compaction.
  - `tests/test_context_window_override.py`: Verification of model/default/small/exhausted context window `max_tokens` behavior and the `did_compact` loop guard.
