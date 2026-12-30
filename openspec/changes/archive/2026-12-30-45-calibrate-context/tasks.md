# Tasks

## Work Item Plan

- **WI-1 (single Work Item, sequential)**: All changes in Issue #45 center on the new interval-usage lookup and calibration helper in `src/kon/core/token_estimation.py`, with two small caller delegations in `src/kon/loop.py` and `src/kon/runtime.py` that directly depend on it, plus unit and regression tests in `tests/test_token_estimation.py` and `tests/test_compaction.py`. Splitting into parallel worktrees would either serialize on `token_estimation.py` or risk conflicting edits without parallelism benefit, so executing as a single sequential WI is appropriate.

## 1. WI-1: Context Calibration Helper, Caller Wiring, and Tests

- [x] 1.1 Implement `latest_interval_usage()`, `ContextCalibration`, and `calibrate_context()` in `src/kon/core/token_estimation.py` per `design.md` (with a concise docstring / why-comment on `ContextCalibration` / `calibrate_context` documenting how prompt overhead is not double-counted, since `design.md` is archived): count `input + output + cache_read + cache_write` via `Usage.total_tokens`, skip `None`/non-positive usage while stopping at the latest `CompactionEntry` on `active_entries`, keep the measured interval distinct from retained messages in `view_messages`, compute `scale = max(1.0, observed_tokens / measured_context_heuristic)` with exact integer ceiling and safe fallbacks for missing usage / empty view / zero denominator, account for unmeasured post-observation messages once without diluting `scale`, and support both full-view (`estimate_view`) and candidate-suffix (`estimate_messages`) estimation without double-counting prompt overhead. Add comprehensive unit tests in `tests/test_token_estimation.py` covering all four usage token fields, lookback past missing/zero usage, stopping at the latest `CompactionEntry`, both sides of the `1.0` floor (`observed > heuristic` and `observed <= heuristic`), no usable measurement, empty view and zero-heuristic fallbacks, unmeasured tool results and messages after the latest observation counted once, prompt overhead (`system_prompt` + `tools`) not double-counted in views and excluded from candidate suffixes, retained pre-compaction messages distinct from the measured interval (both before and after a fresh observation), immediate second compaction with no fresh usage, and unrelated session branches (both no active usage and lower active positive usage vs. higher sibling usage). 検証: `uv run python -m pytest tests/test_token_estimation.py`
- [x] 1.2 Update `Agent._latest_assistant_usage()` in `src/kon/loop.py` and `ConversationRuntime.latest_assistant_usage_tokens()` in `src/kon/runtime.py` to delegate to `latest_interval_usage(session.active_entries)` without changing provider calls, output-limit code, overflow trigger formulas, or session formats. 検証: `uv run python -m pytest tests/test_compaction.py tests/test_agentic_loop.py`
- [x] 1.3 Add regression tests in `tests/test_compaction.py` verifying that `Agent._latest_assistant_usage()`, `ConversationRuntime.latest_assistant_usage_tokens()`, and an immediate second `compact_now()` with no fresh usage do not inherit stale pre-compaction usage, and that usage on an unrelated sibling branch of a branched session is not inherited on the active branch (both when the active branch has no usage and when the active branch has lower positive usage than the sibling branch). 検証: `uv run python -m pytest tests/test_compaction.py`

## 2. Full-Suite Verification

- [x] 2.1 Run `mise run check` (format check, lint, typecheck, `uv lock --check`, and full pytest suite) and confirm all checks pass. 検証: `mise run check`

## Workflow follow-up

- Archive the change (`45-calibrate-context`) in Stage B2-Int after WI-1 passes review and integration checks.
