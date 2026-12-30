# Design

## Context

See `proposal.md` for motivation and scope (Issue #45, Part of #39 Phase 1 Step 2/4, `A3b`).

Current state in the codebase (at `a0d1780`):
- `src/kon/core/token_estimation.py` (added in #44 / `A3a`) provides provider-independent heuristic estimators: `estimate_text_tokens`, `estimate_message_tokens`, `estimate_history_tokens`, and `estimate_tool_tokens` (1 token per 4 Unicode code points rounded up per unit, 1,600 tokens per image).
- `src/kon/core/types.py` defines `Usage.total_tokens` as `input_tokens + output_tokens + cache_read_tokens + cache_write_tokens`.
- `src/kon/loop.py` (`Agent._latest_assistant_usage`, lines 278–287) iterates `reversed(self.session.active_entries)` looking for the latest `AssistantMessage` with `usage is not None`, but does **not** stop at `CompactionEntry`.
- `src/kon/runtime.py` (`ConversationRuntime.latest_assistant_usage_tokens`, lines 539–553) duplicates the same scan over `reversed(self.session.active_entries)` without stopping at `CompactionEntry`.
- `src/kon/session.py` stores a tree of `SessionEntry` items; `session.active_entries` (`session.get_branch()`) returns only the ordered path from root to `session.leaf_id`, excluding sibling/abandoned branches.

## Inherited Decisions

From Phase 1 design doc (`docs/design/2026-12-29_designdocs-compaction-and-prefix-cache.md`):
- **Conservative usage calibration**: Base token estimation uses `chars / 4` (with fixed image allowance) calibrated conservatively by `max(1.0, observed_context_tokens / heuristic_view_estimate)` when a usable `AssistantMessage.usage` exists in the current compaction interval, accounting for unmeasured messages (such as `ToolResultMessage` entries) added after the latest observation.
- **No session schema or provider call changes in this step**: Session schema v2 (`kept_from_entry_id`), output-budget clamping against estimated request input (#46), and recent-context `UserMessage` cut-point selection (#52) remain separate steps in Phase 1.

Revisit trigger check against the Phase 1 design doc: **no revisit triggers are hit** by this change.

## Decisions

### 1. Current compaction interval usage lookup (`latest_interval_usage`)

Add `latest_interval_usage(active_entries: Sequence[SessionEntry]) -> Usage | None` in `src/kon/core/token_estimation.py`:
- Iterates `reversed(active_entries)`.
- Stops immediately (returns `None`) upon encountering a `CompactionEntry`.
- For each `MessageEntry` whose `message` is an `AssistantMessage`:
  - Checks `usage = entry.message.usage`.
  - If `usage is None` or `usage.total_tokens <= 0`, skips it and continues looking backward within the same compaction interval.
  - Otherwise returns `usage` (whose `total_tokens` is `input_tokens + output_tokens + cache_read_tokens + cache_write_tokens`).
- Returns `None` if no usable assistant usage exists in the current compaction interval.

**Why `active_entries` and why stop at `CompactionEntry`:**
- Passing `active_entries` (rather than `all_entries`) guarantees that entries on sibling or abandoned branches of the session tree are never inspected.
- Stopping at the latest `CompactionEntry` guarantees that pre-compaction usage is never inherited after a compaction — including when an immediate second compaction runs with no fresh usage, or when pre-compaction `AssistantMessage` entries are retained in the compacted view (future v2 schema).
- Skipping `usage is None` and `usage.total_tokens <= 0` handles interrupted/errored assistant turns and unpopulated default `Usage()` objects safely.

**Caller wiring:**
- `Agent._latest_assistant_usage()` in `src/kon/loop.py` delegates to `latest_interval_usage(self.session.active_entries)`.
- `ConversationRuntime.latest_assistant_usage_tokens()` in `src/kon/runtime.py` delegates to `latest_interval_usage(self.session.active_entries)` and returns `usage.total_tokens if usage is not None else 0`.
- Neither caller changes provider calls, `is_overflow` thresholds, output-limit code, or session persistence format; however, because `ConversationRuntime.compact_now()` passes the interval-scoped `tokens_before` value to `summary_max_tokens()`, an immediate second manual `/compact` with no fresh usage passes `0` and yields an output budget of `min(R, cw - 256)` (where `R` is `provider.config.max_tokens` and `cw` is `context_window`).

### 2. Calibration math and avoiding prompt-overhead double-counting

Add a frozen dataclass `ContextCalibration` and factory `calibrate_context(...)` in `src/kon/core/token_estimation.py`:

```python
def calibrate_context(
    active_entries: Sequence[SessionEntry],
    view_messages: Sequence[Message],
    *,
    system_prompt: str | None = None,
    tools: Iterable[ToolDefinition] | None = None,
) -> ContextCalibration:
```

#### Identifying the measured vs. unmeasured partitions

1. Let `compaction_idx` be the index of the latest `CompactionEntry` in `active_entries` (or `-1` if none).
2. The **measured interval** is `interval_entries = active_entries[compaction_idx + 1:]`.
   - Retained messages from before `compaction_idx` may be present in `view_messages` (for example in upcoming v2 retention), but they are **not** in `interval_entries` and therefore their pre-compaction `usage` is never eligible as an observation.
3. Scan `interval_entries` in reverse for the latest `MessageEntry` containing an `AssistantMessage` with `usage is not None and usage.total_tokens > 0`. Let its index in `interval_entries` be `obs_idx` and `observed_tokens = usage.total_tokens`.
4. All `MessageEntry.message` items in `interval_entries[obs_idx + 1:]` are the **`unmeasured_messages`** added after the latest observation (e.g., `ToolResultMessage`s produced by that assistant turn, subsequent `UserMessage`s, or subsequent `AssistantMessage`s with `usage=None`).
5. Because `view_messages` ends with the `MessageEntry` sequence of `interval_entries`, the trailing `len(unmeasured_messages)` elements of `view_messages` are those unmeasured messages, and the leading `len(view_messages) - len(unmeasured_messages)` elements are **`measured_view_messages`** — the exact conversation messages that were present when `observed_tokens` was recorded (including any synthetic summary pair and any retained messages that were actually sent in that turn).

#### Computing the calibration ratio (floor of `1.0`)

Let:
- $H_{\text{overhead}} = \text{estimate\_text\_tokens}(\text{system\_prompt}) + \text{estimate\_tool\_tokens}(\text{tools})$
- $H_{\text{measured}} = \text{estimate\_history\_tokens}(\text{measured\_view\_messages})$
- $H_{\text{unmeasured}} = \text{estimate\_history\_tokens}(\text{unmeasured\_messages})$
- $H_{\text{view}} = H_{\text{overhead}} + \text{estimate\_history\_tokens}(\text{view\_messages})$

Calibration is active only when all of the following hold:
- A usable `observed_tokens > 0` exists in `interval_entries`.
- `view_messages` is non-empty and `len(view_messages) > len(unmeasured_messages)`.
- $D = H_{\text{overhead}} + H_{\text{measured}} > 0$.

When active:
$$\text{scale} = \max\left(1.0,\; \frac{O}{D}\right) = \max\left(1.0,\; \frac{\text{observed\_tokens}}{H_{\text{overhead}} + H_{\text{measured}}}\right)$$

When inactive (no usable measurement, empty view, or $D \le 0$):
$$\text{scale} = 1.0$$

To avoid IEEE-754 floating-point overshoot (e.g. `7 * (29 / 7) == 29.000000000000004` rounding up to `30`), token scaling uses exact integer ceiling when $O > D$:
$$\text{scale\_tokens}(n) = \begin{cases} 0 & \text{if } n \le 0 \\ \left\lfloor \frac{n \cdot O + D - 1}{D} \right\rfloor & \text{if calibrated and } O > D \\ n & \text{otherwise} \end{cases}$$

#### How prompt overhead is NOT double-counted and unmeasured messages are counted exactly once

An LLM provider's `usage.total_tokens` ($O = \text{input} + \text{output} + \text{cache\_read} + \text{cache\_write}$) already measures the entire request sent on that turn plus its reply:
$$O \approx \text{actual}(\text{system\_prompt} + \text{tools} + \text{measured\_view\_messages})$$

Because $D = H_{\text{overhead}} + H_{\text{measured}}$ includes $H_{\text{overhead}}$ in the denominator:
1. **The scale ratio is not distorted by prompt overhead**: Dividing $O$ by $H_{\text{overhead}} + H_{\text{measured}}$ compares apples to apples. If the heuristic is accurate, $O / D = 1.0$ regardless of how large the system prompt or tool definitions are. (If `system_prompt` and `tools` are omitted, $H_{\text{overhead}} = 0$ and the ratio conservatively absorbs overhead into `scale >= 1.0`.)
2. **Full view estimation (`estimate_view()`) counts prompt overhead once and unmeasured messages once**:
   - `estimate_view()` returns `scale_tokens(H_overhead + H_measured + H_unmeasured)`.
   - When $O > D$ (`scale > 1.0`), exact algebra gives:
     $$\text{scale\_tokens}(D + H_{\text{unmeasured}}) = \left\lceil \frac{(D + H_{\text{unmeasured}}) \cdot O}{D} \right\rceil = O + \left\lceil \frac{H_{\text{unmeasured}} \cdot O}{D} \right\rceil$$
     - `system_prompt + tools` and `measured_view_messages` are represented **once** (inside $O$), never added a second time on top of $O$.
     - `unmeasured_messages` (e.g. tool results after the latest assistant turn) are NOT in $D$ (so they never dilute `scale`) and are added **exactly once** (calibrated by `scale`).
   - When $O \le D$ (`scale == 1.0` floor) or uncalibrated:
     - `estimate_view()` returns $H_{\text{overhead}} + H_{\text{measured}} + H_{\text{unmeasured}}$, again counting prompt overhead once and unmeasured messages once, while respecting the `1.0` floor conservatively.
   - `estimate_view(messages)` (when given an explicit message list such as a compaction prefix plus summarization prompt in #46) returns `scale_tokens(H_overhead + estimate_history_tokens(messages))`, again including prompt overhead once.
3. **Candidate suffix estimation (`estimate_messages(suffix)`) excludes prompt overhead**:
   - `estimate_messages(suffix)` returns `scale_tokens(estimate_history_tokens(suffix))`.
   - Prompt overhead is not added to the suffix estimate (avoiding double-counting against `keep_budget`, which already subtracts `est(system + tools)`), and `scale` is already free of prompt-overhead inflation.
   - `estimate_overhead()` returns `scale_tokens(H_overhead)` when a caller needs the calibrated prompt-overhead budget separately.

### 3. Module placement and dependency direction

Place `latest_interval_usage`, `ContextCalibration`, and `calibrate_context` in `src/kon/core/token_estimation.py`.
- `src/kon/session.py` imports only `kon` and `.core.types`, so importing `CompactionEntry`, `MessageEntry`, and `SessionEntry` from `..session` in `src/kon/core/token_estimation.py` introduces no circular dependency.
- Keeping heuristic estimation and usage calibration in `src/kon/core/token_estimation.py` gives downstream consumers (`loop.py`, `runtime.py`, and future #46 / #52 compaction code) a single cohesive module.

## Risks / Trade-offs

- **[Trade-off] Unmeasured messages are aligned by count at the tail of `view_messages`**: Assumes `view_messages` ends with the `MessageEntry` messages from the current compaction interval in order (which holds for both current `Session.messages` and v2 retained-message views). → Mitigation: If `view_messages` is empty or shorter than or equal to `len(unmeasured_messages)`, `calibrate_context` safely falls back to uncalibrated heuristic (`scale = 1.0`) rather than slicing negatively or raising.
- **[Trade-off] `latest_interval_usage` treats `usage.total_tokens <= 0` as unusable**: An assistant message with an all-zero `Usage()` is skipped in lookback just like `usage=None`. → Mitigation: Real provider responses with messages always have positive token totals; skipping zero-total usage prevents an unpopulated `Usage()` from masking a valid earlier observation or forcing `scale = 1.0` erroneously, while still returning `None` (`0` tokens in `runtime.py`) when no positive usage exists.
- **[Trade-off] `Agent._latest_assistant_usage()` stops at `CompactionEntry`**: If a turn immediately after compaction produces `usage=None` (e.g., interrupted/error), `_is_context_overflow()` returns `False` instead of re-reading pre-compaction usage. → Mitigation: This is the intended fix for carrying stale pre-compaction token counts into the next request and does not alter `is_overflow` thresholds or normal post-turn overflow detection.
- **[Interim Trade-off] Unclamped output budget on an immediate second manual `/compact` with no fresh usage**:
  - *Cause*: On an immediate second manual `/compact` with no fresh usage, `latest_assistant_usage_tokens()` returns `0`, so `compact_now()` passes `tokens_before = 0` to `summary_max_tokens()`, yielding effectively the provider default output budget `min(R, cw - 256)`.
  - *Scope*: Affects only the manual `/compact` path (`ConversationRuntime.compact_now()`); automatic compaction is unaffected because `Agent._check_compaction()` returns early when interval usage is `None`.
  - *Failure safety*: If the provider rejects the request, `compact_now()` raises before `append_compaction()`, the UI displays `"Compaction failed"`, and session history remains unchanged (no data loss).
  - *Pre-existing looseness*: The existing clamp was already loose on any second compaction because `all_messages` exceeds the compacted-view usage.
  - *Resolution*: Issue #46 (`A3c`, blocked by #45) switches the clamp input to `est(request input)` per Phase 1 design doc line 173.
  - *UI note*: Displaying `"Compacted from 0 tokens"` (`src/kon/ui/chat.py:562`) reflects that no usage measurement existed in the current compaction interval.

## Escalation

None. No Design Doc `Key decisions` conflicts or revisit triggers were encountered; Issue #45's Out-of-scope constraint ("Do not change ... output limits") is satisfied by leaving `summary_max_tokens` and the `compact_now()` clamp call site untouched while handing off request-input clamping to Issue #46 (`A3c`).
