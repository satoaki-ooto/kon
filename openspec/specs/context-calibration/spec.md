# context-calibration Specification

## Purpose

Defines current-compaction-interval assistant usage lookup and conservative (`>= 1.0`) context token calibration over active session entries so full-view and candidate-suffix estimates reflect observed provider usage without double-counting prompt overhead or inheriting stale measurements across compactions or branches.

## Requirements

### Requirement: Current compaction interval usage lookup
The system SHALL resolve the latest usable assistant `Usage` from `active_entries` by summing `input_tokens`, `output_tokens`, `cache_read_tokens`, and `cache_write_tokens`, looking back past `AssistantMessage` entries with missing (`None`) or non-positive total usage, and stopping at the latest `CompactionEntry` on the active branch.

#### Scenario: Sums all four token usage fields
- **WHEN** the active branch has an `AssistantMessage` in the current compaction interval with `input_tokens`, `output_tokens`, `cache_read_tokens`, and `cache_write_tokens`
- **THEN** the observed context token count equals the sum of all four fields

#### Scenario: Looks back past assistant with missing or zero usage
- **WHEN** the most recent `AssistantMessage` in the current compaction interval has `usage=None` or `usage.total_tokens == 0`, and an earlier `AssistantMessage` after the latest `CompactionEntry` has positive `usage`
- **THEN** the lookup skips the unusable assistant entry and returns the earlier assistant's `Usage`

#### Scenario: Stops at the latest compaction entry
- **WHEN** a `CompactionEntry` exists on the active branch and no `AssistantMessage` after that `CompactionEntry` has usable `usage`
- **THEN** the lookup returns `None` and does not inspect entries before the `CompactionEntry`

#### Scenario: Ignores unrelated sibling branches
- **WHEN** a session tree has another branch with high-token assistant usage, and the active branch (`active_entries`) has no usable assistant usage in its current compaction interval
- **THEN** the lookup returns `None` and never inherits usage from the unrelated branch

#### Scenario: Active branch positive usage takes precedence over higher sibling branch usage
- **WHEN** a session tree has a sibling branch with higher assistant usage and the active branch (`active_entries`) has lower positive assistant usage in its current compaction interval
- **THEN** the lookup returns the active branch's `Usage` and ignores the sibling branch's higher usage

### Requirement: Conservative calibration ratio with 1.0 floor and safe fallbacks
The system SHALL calibrate heuristic token estimates using `scale = max(1.0, observed_tokens / measured_context_heuristic)` over the active branch's current compaction interval, and SHALL fall back safely to the uncalibrated heuristic (`scale = 1.0`) when there is no usable measurement, an empty view, or a non-positive measured denominator.

#### Scenario: Above the 1.0 floor scales estimates upward
- **WHEN** observed context tokens exceed the heuristic estimate of the measured context (`system_prompt + tools + measured_view_messages`)
- **THEN** `scale` equals `observed_tokens / measured_context_heuristic` (`> 1.0`), full-view estimates scale upward to at least `observed_tokens`, and candidate suffix estimates scale upward by the same ratio (rounded up with exact integer ceiling)

#### Scenario: At or below the 1.0 floor clamps scale to 1.0
- **WHEN** observed context tokens are less than or equal to the heuristic estimate of the measured context
- **THEN** `scale` is clamped to `1.0`, full-view estimates equal the heuristic estimate of `system_prompt + tools + view_messages`, and candidate suffix estimates equal the heuristic estimate of the suffix

#### Scenario: No usable measurement uses heuristic safely
- **WHEN** no `AssistantMessage` with usable `usage` exists in the current compaction interval
- **THEN** calibration uses `scale = 1.0` without error and returns heuristic estimates for both views and candidate suffixes

#### Scenario: Empty view or zero measured heuristic uses heuristic safely
- **WHEN** `view_messages` is empty or the measured context heuristic is `0`
- **THEN** calibration does not divide by zero, sets `scale = 1.0`, and returns heuristic estimates safely

### Requirement: Single counting of unmeasured post-observation messages and prompt overhead
The system SHALL account for unmeasured `ToolResultMessage` and other `MessageEntry` messages added after the latest observation exactly once without diluting the calibration ratio, and SHALL avoid counting prompt overhead (`system_prompt` and `tools`) twice.

#### Scenario: Unmeasured messages after latest observation counted once
- **WHEN** one or more `ToolResultMessage`, `UserMessage`, or usage-less `AssistantMessage` entries are appended after the latest observed `AssistantMessage` in the current compaction interval
- **THEN** those unmeasured messages are excluded from the calibration denominator and added exactly once (scaled by `scale`) to the calibrated view estimate

#### Scenario: Prompt overhead counted once in view estimates and excluded from suffix estimates
- **WHEN** `system_prompt` and `tools` are provided to calibration alongside an observed `AssistantMessage`
- **THEN** `estimate_text_tokens(system_prompt) + estimate_tool_tokens(tools)` is included in the calibration denominator so `scale` is not inflated by prompt overhead, full-view estimation counts prompt overhead once (already reflected in `observed_tokens` when `scale > 1.0`), and candidate suffix estimation scales only the suffix messages without adding prompt overhead

### Requirement: Isolation of measured interval from retained messages and stale compactions
The system SHALL keep the measured interval (entries strictly after the latest `CompactionEntry`) distinct from retained messages in the view, and SHALL NOT carry a pre-compaction measurement into an immediate second compaction or caller usage lookup.

#### Scenario: Retained pre-compaction assistant usage is ignored
- **WHEN** a compacted view includes retained pre-compaction `AssistantMessage` entries carrying pre-compaction `usage`, and no `AssistantMessage` after the `CompactionEntry` has usable `usage`
- **THEN** calibration treats the interval as having no usable measurement (`scale = 1.0`) and uses the heuristic for the view and candidate suffixes

#### Scenario: Retained messages are included in measured view once a fresh observation arrives
- **WHEN** a compacted view includes retained pre-compaction messages and a fresh `AssistantMessage` with usable `usage` is recorded after the `CompactionEntry`
- **THEN** the fresh `AssistantMessage` provides `observed_tokens` and the retained messages are part of `measured_view_messages` in the denominator

#### Scenario: Immediate second compaction does not inherit stale usage
- **WHEN** a compaction has just been appended and `ConversationRuntime.latest_assistant_usage_tokens()`, `ConversationRuntime.compact_now()`, or `Agent._latest_assistant_usage()` runs before any fresh assistant usage is recorded
- **THEN** `Agent._latest_assistant_usage()` returns `None`, `ConversationRuntime.latest_assistant_usage_tokens()` returns `0`, and an immediate second `compact_now()` records `tokens_before == 0` instead of the pre-compaction token count
