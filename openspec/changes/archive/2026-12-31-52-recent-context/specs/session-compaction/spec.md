# Spec Delta

## ADDED Requirements

### Requirement: Pure whole-turn recent-context selector returns an atomic partition
Compaction SHALL provide a pure `select_recent_context(view, calibration, keep_budget)` function that walks backward over real `view.message_entries`, chooses the oldest eligible `UserMessage` whose complete calibrated suffix fits within `keep_budget`, and returns an immutable `RetentionPlan` (`summary_messages`, `retained_entries`, `kept_from_entry_id`) so callers never recalculate the boundary.

#### Scenario: Exact fit selects the oldest fitting UserMessage and partitions without gap or overlap
- **WHEN** `select_recent_context` is given a `CompactedView` with multiple turns and `keep_budget` equals the exact calibrated token estimate of the complete suffix starting at a candidate `UserMessage` (with earlier real entries before it)
- **THEN** `kept_from_entry_id` equals that `UserMessage` entry's real ID, `retained_entries` contains that entry and all subsequent real entries in order, `summary_messages` contains any previous synthetic summary pair once followed by all real messages strictly before that entry, and `[*plan.summary_messages, *plan.retained_messages] == view.messages`

#### Scenario: One token over excludes the overflowing turn and selects the next newer fitting UserMessage
- **WHEN** `keep_budget` is one token less than the calibrated estimate of a two-turn suffix but at least the calibrated estimate of the latest single-turn suffix
- **THEN** `select_recent_context` does not retain the older overflowing turn, selects the latest `UserMessage` entry ID as `kept_from_entry_id`, places the older turn in `summary_messages`, and places only the latest turn in `retained_entries`

#### Scenario: Multiple candidate turns including previously retained turns preserve the previous summary pair in summary input only
- **WHEN** `view` comes from a previously compacted session where the previous compaction retained multiple turns (`U_a ... U_b`) and newer turns follow, and the calibrated budget fits from a non-first previously retained `UserMessage` (`U_b`)
- **THEN** `select_recent_context` selects `U_b`'s real entry ID as `kept_from_entry_id`, keeps the previous synthetic summary pair once followed by `U_a`'s turn in `summary_messages`, never supplies `kept_from_entry_id` from the synthetic summary pair, and reproduces `view.messages` in order across `summary_messages` and `retained_messages`
- **WHEN** the budget instead fits all the way back to the first previously retained entry (`U_a` at `view.message_entries[0]`)
- **THEN** `select_recent_context` triggers the all-turns-fit rule and returns no retention (`kept_from_entry_id=None`, `retained_entries=()`, `summary_messages` equal to the full view)

#### Scenario: Leading non-UserMessage entries before the first UserMessage stay in summary input when that UserMessage fits
- **WHEN** a keep-nothing compaction mid-tool-loop leaves `view.message_entries` starting with `AssistantMessage` or `ToolResultMessage` entries before the first `UserMessage` at index `k > 0`, and the suffix from index `k` fits within `keep_budget`
- **THEN** `select_recent_context` selects `entries[k].id` as `kept_from_entry_id`, places any previous summary pair plus the leading real entries `entries[:k]` in `summary_messages`, and places `entries[k:]` in `retained_entries`

#### Scenario: Tool calls with results and assistant thinking blocks stay intact on their turn's side
- **WHEN** turns in `view.message_entries` include `AssistantMessage` entries with `ToolCall` and `ThinkingContent` (including signature) blocks followed by `ToolResultMessage` entries
- **THEN** `select_recent_context` cuts only at a `UserMessage` boundary so every tool call stays paired with its `ToolResultMessage` on the same side of the partition, assistant thinking blocks are preserved verbatim, and their calibrated token cost is included in the suffix fit check

#### Scenario: Selector runs offline without mutating input entries or calling providers or persistence
- **WHEN** `select_recent_context` is executed on a `CompactedView` and `ContextCalibration`
- **THEN** no LLM provider or session persistence calls occur and the input `CompactedView`, `MessageEntry` objects, and `Message` objects remain unchanged

### Requirement: No-retention and all-turns-fit boundary rules return full view as summary input
`select_recent_context` SHALL return a no-retention `RetentionPlan` (`kept_from_entry_id=None`, `retained_entries=()`, and `summary_messages` equal to the full current view) when the budget is non-positive, the latest turn exceeds the budget, no eligible `UserMessage` boundary exists, no real entries exist, or keeping every real turn would leave an empty summary input or only the previous synthetic summary pair.

#### Scenario: Non-positive budget returns no retention
- **WHEN** `keep_budget` is `0` or negative on a valid `CompactedView`
- **THEN** `kept_from_entry_id` is `None`, `retained_entries` is empty, and `summary_messages` equals the entire `view.messages` in order

#### Scenario: Oversized latest turn returns no retention
- **WHEN** the latest turn's calibrated token estimate exceeds `keep_budget`
- **THEN** `kept_from_entry_id` is `None`, `retained_entries` is empty, and `summary_messages` equals the entire `view.messages` in order

#### Scenario: View with no eligible UserMessage boundary or no real entries returns no retention
- **WHEN** `view.message_entries` contains no `UserMessage` (including a view with a previous summary pair plus only leading `AssistantMessage` / `ToolResultMessage` entries) or `view.message_entries` is empty
- **THEN** `kept_from_entry_id` is `None`, `retained_entries` is empty, `summary_messages` equals `tuple(view.messages)`, and caller eligibility checks remain untouched

#### Scenario: All turns fit without an earlier summary returns no retention
- **WHEN** `view` has no earlier summary (`view.summary_messages` is empty) and the calibrated estimate of all real turns fits within `keep_budget`
- **THEN** `select_recent_context` returns no retention (`kept_from_entry_id=None`, `retained_entries=()`, `summary_messages` equal to all real messages) so summarization receives real material rather than an empty input

#### Scenario: All turns fit with an earlier summary returns no retention
- **WHEN** `view` has a previous synthetic summary pair (`view.summary_messages` non-empty) and the calibrated estimate of all real turns fits within `keep_budget`
- **THEN** `select_recent_context` returns no retention (`kept_from_entry_id=None`, `retained_entries=()`, `summary_messages` equal to the previous summary pair followed by all real messages) so summarization does not re-summarize the old summary alone

### Requirement: Invalid view, estimate, budget, or selected boundary ID raises before returning a plan
If a complete and consistent partition cannot be produced because the `CompactedView`, `ContextCalibration` (or its suffix estimate), `keep_budget` type, or selected boundary ID is invalid, `select_recent_context` SHALL raise `ValueError` before returning any plan, SHALL NOT guess an ID, split a turn, or repair history, and SHALL NOT duplicate `#67` reference validation.

#### Scenario: Structurally invalid view raises ValueError without partial result
- **WHEN** `select_recent_context` receives a non-`CompactedView` object, an inconsistent `summary_messages` shape relative to `latest_compaction`, a non-`MessageEntry` item in `message_entries`, or a `MessageEntry` with a non-string `id` or invalid `message` (even when `keep_budget <= 0`)
- **THEN** `select_recent_context` raises `ValueError` before returning any plan

#### Scenario: Empty or duplicate selected cut-boundary ID raises ValueError while unrelated entries do not block
- **WHEN** the chosen cut boundary `entries[cut_index]` has an empty ID (`""`) or an ID duplicated elsewhere in `view.message_entries`
- **THEN** `select_recent_context` raises `ValueError` before returning any plan
- **WHEN** only an unrelated non-cut entry has a duplicate or whitespace ID while the chosen cut boundary ID is non-empty and unique
- **THEN** `select_recent_context` succeeds and returns the valid `RetentionPlan`

#### Scenario: Invalid calibration, negative estimate, or non-integer budget raises ValueError
- **WHEN** `select_recent_context` receives a non-`ContextCalibration` object, a `ContextCalibration` with negative or non-integer fields, a suffix estimate that is negative or non-integer, or a non-integer `keep_budget` (including `bool`)
- **THEN** `select_recent_context` raises `ValueError` before returning any plan

#### Scenario: Valid keep-nothing view with historical invalid_references from resolve_retention_boundary is accepted
- **WHEN** `select_recent_context` receives a `CompactedView` produced by `build_compacted_view()` whose `boundary.invalid_references` is non-empty (already resolved to keep-nothing by `resolve_retention_boundary`)
- **THEN** `select_recent_context` does not duplicate reference validation and partitions `view.message_entries` normally
