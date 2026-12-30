# Proposal

## Why

After Issue #44 (`A3a`) introduced provider-independent heuristic token estimation in `src/kon/core/token_estimation.py`, the agent still lacks a calibrated way to estimate the active context view or a candidate retention suffix from observed assistant usage. Worse, both `Agent._latest_assistant_usage()` (`src/kon/loop.py`) and `ConversationRuntime.latest_assistant_usage_tokens()` (`src/kon/runtime.py`) scan `session.active_entries` all the way back past any `CompactionEntry`. When a compaction occurs and no fresh assistant usage has been recorded yet (for example, an immediate second compaction or an interrupted turn), those lookups carry a stale pre-compaction token count into the next request. This change (Issue #45, Part of #39 Phase 1 Step 2/4, `A3b`) scopes usage lookup to the current compaction interval and adds a reusable calibration model over active entries so upcoming output-budget clamping (#46) and recent-context boundary selection (#52) can rely on conservative, accurate estimates.

## What Changes

- Add a reusable current-interval usage lookup helper (`latest_interval_usage`) in `src/kon/core/token_estimation.py` that sums `input_tokens`, `output_tokens`, `cache_read_tokens`, and `cache_write_tokens`, looks back past `AssistantMessage` entries with missing or zero-total usage, and stops at the latest `CompactionEntry` on `active_entries`.
- Add a reusable context calibration calculation (`ContextCalibration` and `calibrate_context`) in `src/kon/core/token_estimation.py` over `active_entries` and the current view messages (with optional `system_prompt` and `tools`):
  - Computes the conservative calibration ratio `max(1.0, observed_tokens / measured_context_heuristic)` where `measured_context_heuristic` covers `system_prompt + tools + measured_view_messages` (excluding messages added after the latest observation).
  - Keeps the measured interval (entries strictly after the latest `CompactionEntry`) distinct from retained messages that may appear in the view from before the compaction.
  - Estimates both a full request view (counting prompt overhead once and accounting for unmeasured tool results and messages added after the latest observation exactly once) and a candidate message suffix (without prompt overhead).
  - Falls back safely to the uncalibrated heuristic (`scale = 1.0`) when there is no usable measurement, an empty view, or a zero-token measured denominator.
- Update `Agent._latest_assistant_usage()` in `src/kon/loop.py` and `ConversationRuntime.latest_assistant_usage_tokens()` in `src/kon/runtime.py` to delegate to `latest_interval_usage(session.active_entries)` so neither inherits pre-compaction or off-branch usage.
- Add comprehensive unit and integration tests in `tests/test_token_estimation.py` and `tests/test_compaction.py` covering token sum components, lookback past missing usage, stopping at compaction, both sides of the `1.0` floor, empty views, unmeasured post-observation messages, prompt-overhead non-double-counting, retained-message isolation, immediate second compaction, and unrelated session branches.

### Out of Scope

- Changing LLM provider API calls, `summary_max_tokens` call-site clamping (tracked in #46 / `A3c`), or `keep_recent_tokens` cut-point selection (tracked in #52 / `C2b`).
- Changing output token limits (`fit_output_tokens`, `max_tokens`), overflow threshold formulas (`is_overflow`), or overflow trigger logic.
- Changing the session JSONL schema (`CURRENT_VERSION`, `CompactionEntry` fields, or `Session.messages` retention format).

## Capabilities

### New Capabilities
- `context-calibration`: Current-compaction-interval assistant usage lookup and conservative (`>= 1.0`) heuristic calibration over active session entries for estimating full context views and candidate message suffixes without double-counting prompt overhead or inheriting stale measurements.

### Modified Capabilities
<!-- None: no existing specs in openspec/specs/ are modified. -->

## Impact

- **Core modules**:
  - `src/kon/core/token_estimation.py`: Add `latest_interval_usage()`, `ContextCalibration`, and `calibrate_context()`.
- **Callers**:
  - `src/kon/loop.py`: `Agent._latest_assistant_usage()` delegates to `latest_interval_usage(self.session.active_entries)`.
  - `src/kon/runtime.py`: `ConversationRuntime.latest_assistant_usage_tokens()` delegates to `latest_interval_usage(self.session.active_entries)`.
- **Tests**:
  - `tests/test_token_estimation.py`: Unit tests for `latest_interval_usage()` and `calibrate_context()` / `ContextCalibration`.
  - `tests/test_compaction.py`: Regression tests for `Agent` and `ConversationRuntime` verifying immediate second compaction and unrelated branch isolation.
