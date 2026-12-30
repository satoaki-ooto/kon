# Design

## Context

See `proposal.md` for motivation and scope (Issue #46, Part of #39 Phase 1 Step 2/4, `A3c`).

Current state in the codebase (at `85687d5`):
- `src/kon/core/token_estimation.py` (Issues #44 and #45) provides `estimate_text_tokens`, `estimate_history_tokens`, `estimate_tool_tokens`, `latest_interval_usage`, `ContextCalibration`, and `calibrate_context(active_entries, view_messages, *, system_prompt=None, tools=None)`.
- `src/kon/core/compaction.py` defines:
  - `_SUMMARY_MARGIN = 256` (previously commented as absorbing both the summarization prompt and tokenization rounding).
  - `summary_max_tokens(context_window: int | None, tokens_before: int, provider_max_tokens: int | None) -> int | None`.
  - `fit_output_tokens(context_window: int, max_output_tokens: int, buffer_tokens: int) -> int`.
  - `prepare_compaction_input(session)` returning `CompactionInput(messages, prompt, is_update)`.
  - `generate_summary(messages, provider, system_prompt=None, max_tokens=None, *, prompt=None)` calling `provider.stream(..., tools=None, max_tokens=max_tokens)`.
- `src/kon/loop.py` (`Agent._check_compaction`, lines 328–339) calls `summary_max_tokens(context_window, tokens_before, self.provider.config.max_tokens)`.
- `src/kon/runtime.py` (`ConversationRuntime.compact_now`, lines 555–570) calls `summary_max_tokens(context_window, tokens_before, self.provider.config.max_tokens)` and resolves `context_window` without checking `_catalog_model()` if `prepare_for_run()` has not run yet.
- `src/kon/core/handoff.py` (`generate_handoff_prompt`) does not yet clamp `max_tokens`; Issue #47 (`A4`) will reuse the budget calculation exposed here.

## Inherited Decisions

From Phase 1 design doc (`docs/design/2026-12-29_designdocs-compaction-and-prefix-cache.md`):
- **Output reservation cap `R`**: `R` is the provider output limit after `fit_output_tokens`, falling back to `buffer_tokens` when the provider output limit is unset.
- **Request output clamping**: `input_estimate = est(system + tools) + est(selected messages) + est(instruction)` and `R` are passed to `summary_max_tokens(context_window, input_estimate, R)`, with `_SUMMARY_MARGIN = 256` reserved exclusively for tokenization rounding.
- **Exhausted/unknown window `None` fallback**: When `context_window is None` or `context_window - input_estimate - _SUMMARY_MARGIN <= 0`, `summary_max_tokens` returns `None` (provider default) to preserve existing unit tests and the `did_compact` small-window loop guard; if the provider rejects the request, stream completion guards abort without mutating session history.
- **No tools on summary requests in Phase 1**: Enabling `tools` on summary/handoff requests belongs to Phase 2 (#40). `generate_summary()` continues to pass `tools=None` to `provider.stream()`.

Revisit trigger check against the Phase 1 design doc: **no revisit triggers are hit** by this change.

## Decisions

### 1. Public budget contract in `src/kon/core/compaction.py` (shared by `loop.py`, `runtime.py`, and exposed for handoff)

Add `RequestBudget`, `summary_output_cap()`, and `calculate_request_budget()` to `src/kon/core/compaction.py`, and update `summary_max_tokens()`'s second parameter name from `tokens_before` to `input_estimate` (preserving positional compatibility and positive-cap behavior, while guarding `provider_max_tokens > 0` so non-positive caps are treated as unset and return `budget` instead of `min(neg, budget)`):

```python
@dataclass(frozen=True)
class RequestBudget:
    input_estimate: int
    output_cap: int
    max_tokens: int | None


def summary_output_cap(
    context_window: int | None,
    provider_max_tokens: int | None,
    buffer_tokens: int,
) -> int:
    """Resolve output cap R: fitted provider cap when set, else buffer_tokens."""
    if provider_max_tokens is not None and provider_max_tokens > 0:
        if context_window is not None:
            return fit_output_tokens(context_window, provider_max_tokens, buffer_tokens)
        return provider_max_tokens
    return buffer_tokens


def summary_max_tokens(
    context_window: int | None,
    input_estimate: int,
    provider_max_tokens: int | None,
) -> int | None:
    if context_window is None:
        return None
    budget = context_window - input_estimate - _SUMMARY_MARGIN
    if budget <= 0:
        return None
    return min(provider_max_tokens, budget) if provider_max_tokens and provider_max_tokens > 0 else budget


def calculate_request_budget(
    *,
    active_entries: Sequence[SessionEntry],
    view_messages: Sequence[Message],
    instruction: str,
    context_window: int | None,
    provider_max_tokens: int | None,
    buffer_tokens: int,
    selected_messages: Sequence[Message] | None = None,
    system_prompt: str | None = None,
    tools: Iterable[ToolDefinition] | None = None,
) -> RequestBudget:
    calibration = calibrate_context(
        active_entries,
        view_messages,
        system_prompt=system_prompt,
        tools=tools,
    )
    request_messages = view_messages if selected_messages is None else selected_messages
    input_estimate = calibration.estimate_view(request_messages) + estimate_text_tokens(
        instruction
    )
    output_cap = summary_output_cap(context_window, provider_max_tokens, buffer_tokens)
    max_tokens = summary_max_tokens(context_window, input_estimate, output_cap)
    return RequestBudget(
        input_estimate=input_estimate,
        output_cap=output_cap,
        max_tokens=max_tokens,
    )
```

**Why this contract:**
- **Handoff (#47) and retention (#51/#52) ready**:
  - Handoff calls `calculate_request_budget(active_entries=..., view_messages=session.messages, instruction=handoff_prompt, ...)` directly without duplicating calibration or cap logic.
  - Retention (#52) passes `view_messages=session.messages` (for accurate calibration alignment against `active_entries`) and `selected_messages=prefix_before_cut` (for the actual request payload).
  - Retention budget (#51) can reuse `summary_output_cap()` for the exact same `R`.
- **Idempotent fitting**: `fit_output_tokens()` is idempotent, so calling `summary_output_cap()` works identically whether `prepare_for_run()` already fitted `provider.config.max_tokens` or `compact_now()` / a direct `Agent` call ran with an unfitted provider cap.
- **Unset provider cap fallback**: When `provider_max_tokens` is `None` or `<= 0`, `summary_output_cap()` returns `buffer_tokens` as `R`, capping output to `min(buffer_tokens, context_window - input_estimate - 256)` instead of allowing unbounded output on large windows. `buffer_tokens` is expected to be positive (default `20_000`); if a non-positive `buffer_tokens` were ever configured alongside an unset provider cap, `summary_max_tokens()` treats non-positive `R` as unbounded (bounded only by the remaining window budget `context_window - input_estimate - 256`).
- **No circular imports**: `src/kon/core/compaction.py` imports `SessionEntry` from `..session` and `calibrate_context`, `estimate_text_tokens` from `.token_estimation`; `session.py` only imports `kon` and `.core.types`.

### 2. Calibrating `selected_messages` + overhead while adding `estimate_text_tokens(instruction)` directly

`input_estimate` is computed as:
```python
calibration.estimate_view(request_messages) + estimate_text_tokens(instruction)
```

**Rationale and alternative considered:**
- *Alternative considered*: Passing `[*request_messages, UserMessage(content=instruction)]` into `calibration.estimate_view(...)`, which multiplies `estimate_text_tokens(instruction)` by `scale = max(1.0, O / D)`.
- *Why we chose `calibration.estimate_view(request_messages) + estimate_text_tokens(instruction)`*:
  1. `SUMMARIZATION_PROMPT` and `UPDATE_SUMMARIZATION_PROMPT` are fixed ASCII English templates (~235–260 tokens). When the conversation has a high `O / D` ratio due to non-text/image/provider-side tokens or CJK content (or synthetic tests with short `"hi"`/`"usable"` messages and `Usage(input_tokens=180_225)`), multiplying the English instruction by `O / D` explodes the instruction estimate by orders of magnitude (e.g., `235 * 45_000 > 10M` tokens) and falsely marks a valid window as exhausted (`max_tokens=None`), breaking existing issue-#91 clamping tests (`test_auto_compaction_clamps_summary_max_tokens`, `test_manual_compaction_clamps_summary_max_tokens_with_default_context_window`).
  2. Keeping `calibration.estimate_view(request_messages)` calibrated ensures `system_prompt + tools + request_messages` reflects observed usage (`>= O` when `request_messages == view_messages`, with unmeasured post-observation messages scaled once), while adding `estimate_text_tokens(instruction)` charges the exact initial, update, or handoff instruction cleanly without distortion, and `_SUMMARY_MARGIN = 256` absorbs tokenization rounding separately.

### 3. Shared wiring in `src/kon/loop.py` and `src/kon/runtime.py`

- **Active tool definitions in calibration, `tools=None` on request**:
  - Both callers pass `tools=get_tool_definitions(self.tools) if self.tools else None` into `calculate_request_budget(...)`.
  - This matches what the provider measured during normal turns (preventing `scale` inflation in `calibrate_context`) and conservatively budgets tool overhead, while `generate_summary()` keeps `tools=None` in `provider.stream(...)` (Phase 1 Out of Scope).
  - In `ConversationRuntime.compact_now()`, use `self.tools` (not `self.agent.tools`, which may be absent on lightweight test doubles like `_TestCommandsApp`).
- **Keeping `tokens_before` separate from `input_estimate`**:
  - `Agent._check_compaction()` continues to compute `tokens_before = last_usage.total_tokens` solely for `session.append_compaction(..., tokens_before=tokens_before)` and `CompactionEndEvent(tokens_before=tokens_before)`.
  - `ConversationRuntime.compact_now()` continues to compute `tokens_before = self.latest_assistant_usage_tokens()` solely for `session.append_compaction(..., tokens_before=tokens_before)` and `CompactionResult(tokens_before=tokens_before)`.
  - Neither passes `tokens_before` to `summary_max_tokens()`.
- **Consistent `context_window` resolution**:
  - `Agent._check_compaction()`: `self.config.context_window or kon_config.agent.default_context_window`.
  - `ConversationRuntime._resolve_context_window()`:
    ```python
    model_info = _catalog_model(self.model, self.model_provider)
    if self.context_window is not None:
        return self.context_window
    if model_info is not None and model_info.context_window is not None:
        return model_info.context_window
    if self.agent is not None and self.agent.config.context_window is not None:
        return self.agent.config.context_window
    return kon_config.agent.default_context_window
    ```
    Because `switch_model()` does not update `self.agent.config.context_window` (only `prepare_for_run()` does) and `/compact` calls `compact_now()` without `prepare_for_run()`, checking `_catalog_model()` before `self.agent.config.context_window` ensures manual compaction after `/model` immediately uses the new model's catalog context window instead of a stale previous-model window, while still honoring CLI overrides first, falling back to `self.agent.config.context_window` for unlisted models / test doubles, and finally falling back to `default_context_window`.
- **`did_compact` loop guard**: Untouched in `Agent.run()` (`src/kon/loop.py`). On exhausted small windows, `calculate_request_budget()` returns `max_tokens=None`, preserving exact loop-guard behavior in `tests/test_context_window_override.py`.

## Risks / Trade-offs

- **[Trade-off] Conservatively including `tools` in `input_estimate` while sending `tools=None` on Phase 1 summary requests**: When an agent has many tools, `input_estimate` reserves room for tool definitions even though Phase 1 summary requests omit `tools`. → Mitigation: Keeps `calibrate_context`'s denominator aligned with observed assistant usage (avoiding `scale` inflation), is strictly conservative (never under-budgets), and seamlessly matches Phase 2 (#40) when `tools` are sent on summary requests.
- **[Trade-off] Unscaled `estimate_text_tokens(instruction)` for non-ASCII handoff queries**: For a custom CJK handoff query in future #47, `chars / 4` slightly underestimates the query portion of `instruction`. → Mitigation: `_SUMMARY_MARGIN = 256` provides dedicated rounding headroom for short queries, while avoiding catastrophic `O / D` blow-up on standard English templates.
- **[Risk] Provider rejects an exhausted-window summary request when `max_tokens=None`**: If `input_estimate + 256 >= context_window`, returning `None` defers to the provider default rather than pre-aborting. → Mitigation: Required by Phase 1 design doc and Issue #46 to preserve existing `None` behavior and `did_compact` loop guard; any provider error is caught by existing stream-completion and compaction-abort guards leaving session history unmodified.

## Escalation

None. No Design Doc `Key decisions` conflicts or revisit triggers were encountered.
