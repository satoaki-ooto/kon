# Design: Iterative Compaction, Recent Context Retention, and Session Schema v2

## Context

This change implements Phase 1 of `docs/design/2026-12-29_designdocs-compaction-and-prefix-cache.md` (tracked by Issue #39). Currently:

- `src/kon/session.py` defines `CURRENT_VERSION = 1`, stores a mandatory `first_kept_entry_id: str` on `CompactionEntry` that is ignored on read (keep-nothing), and performs no `header.version` validation in `Session.load`.
- `src/kon/loop.py` (`Agent._check_compaction`) and `src/kon/runtime.py` (`ConversationRuntime.compact_now`, `ConversationRuntime.create_handoff`) feed `session.all_messages` to `generate_summary` and `generate_handoff_prompt`.
- `src/kon/core/handoff.py` does not clamp `max_tokens`, does not close its stream in `finally`, and does not check `StreamError` or `StreamDone(stop_reason=StopReason.STOP)`.
- `src/kon/core/compaction.py` closes its stream and checks `StreamError`, but does not enforce `StopReason.STOP` or non-empty text, has no update-oriented prompt, and has no cut-point selection.

## Goals / Non-Goals

**Goals**

- Enable multi-compaction sessions and `/handoff` from compacted sessions without context-window overflow.
- Retain recent complete turns starting at a `UserMessage` boundary under `[compaction] keep_recent_tokens`.
- Enforce explicit session schema v2 contracts with safe v1 backward compatibility and v1-binary forward protection.
- Enforce strict completion (`StopReason.STOP` + non-empty text) and `stream.aclose()` across all compaction and handoff paths.

**Non-Goals**

- Mid-turn split-turn compaction at `AssistantMessage` boundaries.
- Passing active `tools` to compaction/handoff requests or `tools=None` retry fallback (Phase 2 / Issue #40).
- Single-generation system prompt unification or static/dynamic system prompt splitting (Phase 2 / Issue #40).
- Active background cache warming or extended cache TTL settings.

## Decisions & Component Contracts

### 1. Configuration (`src/kon/config.py`, `src/kon/defaults/config.toml`)

- `CompactionConfig` in `src/kon/config.py`:

  ```python
  class CompactionConfig(BaseModel):
      on_overflow: OnOverflowMode = "continue"
      buffer_tokens: int = 20000
      keep_recent_tokens: int = Field(default=20000, ge=0)
  ```

- `src/kon/defaults/config.toml` adds `keep_recent_tokens = 20000` under `[compaction]`.
- `config_version` remains `6`: `Config.merge_with_defaults` merges `_DEFAULT_CONFIG_DATA` with user configs, so existing configs omitting `keep_recent_tokens` load cleanly with the default `20000` without forcing an unnecessary file rewrite.
- Negative values (e.g. `keep_recent_tokens = -1`) raise `pydantic.ValidationError`.

### 2. Session Schema v2, Entry-Shape Discrimination, and Compacted View (`src/kon/session.py`)

**Constants**

- `MIN_SUPPORTED_VERSION = 1`
- `CURRENT_VERSION = 2`
- `SessionHeader.version: int = CURRENT_VERSION` (new sessions persist `"version": 2`).

**Version validation**

- `Session.load(path)` validates the header version range `MIN_SUPPORTED_VERSION <= header.version <= CURRENT_VERSION`. The check runs as soon as the `header` JSONL line is parsed and validated — before any subsequent entry lines are validated — so a `version = 3` (or any out-of-range) file fails with the explicit `ValueError(f"Unsupported session version {header.version} (supported: {MIN_SUPPORTED_VERSION}..{CURRENT_VERSION}): {path}")` rather than a pydantic entry-shape error.
- `Session.build_session_info(path)` returns `None` for headers outside `MIN_SUPPORTED_VERSION..CURRENT_VERSION` so `Session.list` skips unsupported future/corrupt files cleanly.

**`CompactionEntry` schema and serialization**

```python
class CompactionEntry(EntryBase):
    type: Literal["compaction"] = "compaction"
    summary: str
    kept_from_entry_id: str | None
    tokens_before: int
    details: dict[str, Any] | None = None

    @model_validator(mode="before")
    @classmethod
    def _discriminate_retention_keys(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        if "kept_from_entry_id" in data:
            # New format wins; drop any co-existing legacy key.
            data = {k: v for k, v in data.items() if k != "first_kept_entry_id"}
        elif "first_kept_entry_id" in data:
            # Legacy v1 format: keep-nothing.
            legacy = data["first_kept_entry_id"]
            if not isinstance(legacy, str):
                raise ValueError("legacy 'first_kept_entry_id' must be a string")
            data = {k: v for k, v in data.items() if k != "first_kept_entry_id"}
            data["kept_from_entry_id"] = None
        else:
            raise ValueError(
                "CompactionEntry requires 'kept_from_entry_id' or legacy 'first_kept_entry_id'"
            )
        return data
```

- Keep the model default `extra="ignore"`.
- Serialization (`model_dump_json()`, no `exclude_none`) ALWAYS emits `"kept_from_entry_id"` (string or `null`) and NEVER emits `"first_kept_entry_id"`. Therefore any older v1 binary (whose `CompactionEntry` requires `first_kept_entry_id: str`) fails validation explicitly on any session containing a new-format compaction entry — including keep-nothing entries with `"kept_from_entry_id": null`.
- Entries containing only `"first_kept_entry_id"` (string) are interpreted as keep-nothing (`kept_from_entry_id = None`). Entries missing both keys, or with invalid types, fail validation.

**`Session.append_compaction` — two-phase signature**

- WI-2 transitional signature (keeps existing `loop.py` / `runtime.py` / test callers green while WI-1 lands in parallel; the legacy keyword is accepted and ignored):

  ```python
  def append_compaction(
      self,
      summary: str,
      *,
      kept_from_entry_id: str | None = None,
      tokens_before: int,
      details: dict[str, Any] | None = None,
      first_kept_entry_id: str | None = None,  # ignored transitional kwarg; WI-3 removes it
  ) -> str:
  ```

- WI-3 final signature — both arguments keyword-only AND required, so a caller cannot fall into keep-nothing by accident:

  ```python
  def append_compaction(
      self,
      summary: str,
      *,
      kept_from_entry_id: str | None,
      tokens_before: int,
      details: dict[str, Any] | None = None,
  ) -> str:
  ```

- WI-2's new tests MUST NOT use the transitional `first_kept_entry_id` keyword, or WI-3 will break them.

**`CompactedView` and `Session.compacted_view_items()`**

```python
class CompactedView(NamedTuple):
    items: list[tuple[str | None, Message]]
    has_summary: bool
    segment_start: int
```

- `items`: `(entry_id | None, Message)` pairs of the active compacted view. Entry IDs are `None` only for the two synthetic summary-pair messages.
- `has_summary`: `True` iff the view was built from a `CompactionEntry` (i.e. `items` starts with the synthetic pair).
- `segment_start`: index in `items` of the first message appended AFTER the most recent `CompactionEntry` in `active_entries` — the start of the "current compaction segment" used for usage calibration (see §3). It is `0` when the session has never been compacted, and `len(items)` when a compaction exists but no messages follow it.

Algorithm:

1. Let `active = self.active_entries`. Build `index_by_id = {e.id: i for i, e in enumerate(active)}` once per call (no per-compaction linear search).
2. Scan `active` forward tracking `view_start_idx: int = 0`, `last_compaction: CompactionEntry | None = None`, `last_compaction_idx: int`, and `effective_kept_idx: int | None`. For each `CompactionEntry` at index `idx`:
   - Valid retention range is `[view_start_idx, idx)`.
   - `kept_from_entry_id is None` → keep-nothing: `effective_kept_idx = None`, `view_start_idx = idx + 1`.
   - Else `target_idx = index_by_id.get(entry.kept_from_entry_id)`. Valid iff `view_start_idx <= target_idx < idx`, `isinstance(active[target_idx], MessageEntry)`, and `isinstance(active[target_idx].message, UserMessage)`. Valid → `effective_kept_idx = target_idx`, `view_start_idx = target_idx`. Invalid (unresolved, out of prior view range, after compaction, or non-`UserMessage`) → log a warning via `logging.getLogger(__name__).warning(...)`, deduplicated per `(entry.id, entry.kept_from_entry_id)` on the `Session` instance via `self._warned_compaction_targets: set[tuple[str, str]]` (initialized in `__init__`), then fall back to keep-nothing (`effective_kept_idx = None`, `view_start_idx = idx + 1`).
   - The dedup set inside the query is the only side effect of `compacted_view_items()`; mark it with a `deliberate:` comment.
3. `last_compaction is None` → return `CompactedView(items=[(e.id, e.message) for e in active if isinstance(e, MessageEntry)], has_summary=False, segment_start=0)`.
4. Otherwise `items` = synthetic pair `[(None, UserMessage(content="What did we do so far?")), (None, AssistantMessage(content=[TextContent(text=last_compaction.summary)], stop_reason=StopReason.STOP))]` followed by `(e.id, e.message)` for every `MessageEntry` in `active[slice_start:]`, where `slice_start = effective_kept_idx if effective_kept_idx is not None else last_compaction_idx + 1`. Return `has_summary=True` and `segment_start` = the `items` index of the first appended message whose source index in `active` is `> last_compaction_idx` (`len(items)` if none).
5. `Session.load` calls `session.compacted_view_items()` once after `_entries`/`_by_id`/`_leaf_id` are populated so warnings for invalid `kept_from_entry_id` targets are emitted immediately on load.
6. `Session.messages` returns `[msg for _, msg in self.compacted_view_items().items]`; `Session.all_messages` is unchanged (full `MessageEntry` history for UI rendering).

### 3. Token Estimation, Cut-Point Selection, and Iterative Compaction (`src/kon/core/compaction.py`)

`core/` MUST stay independent of `kon.session` and `kon.tools`: all helpers take plain types and `ToolDefinition` (from `..core.types`) only — never `BaseTool` or `Session` types (WI-1 must type-check without WI-2's files).

**Constants**

- `SUMMARY_USER_PROMPT = "What did we do so far?"`
- `CONTINUE_PROMPT` = the exact continue-prompt string currently inlined in `Agent._check_compaction` (loop.py), moved here so the fixed-overhead estimate matches the injected message.
- `IMAGE_TOKEN_ESTIMATE = 1000`
- `_SUMMARY_MARGIN = 256` (existing; tokenization-rounding margin only)
- `SUMMARIZATION_PROMPT` (existing template, unchanged)
- `UPDATE_SUMMARIZATION_PROMPT` (new): update-oriented prompt used when `is_update=True` (an earlier compaction summary is present in `messages_to_summarize`). It instructs the LLM that the conversation starts with a prior summary followed by newer messages, to merge and update that summary so it covers the entire conversation (progress since the summary, new discoveries, completed/remaining work, relevant files), using the same `## Goal / ## Instructions / ## Discoveries / ## Accomplished / ## Relevant files / directories` template structure as `SUMMARIZATION_PROMPT`.

**Helpers** (all pure functions):

```python
def usable_context_window(context_window: int, max_output_tokens: int, buffer_tokens: int) -> int:
    return context_window - min(buffer_tokens, max_output_tokens, context_window // 4)

def estimate_text_tokens(text: str) -> int:
    return 0 if not text else (len(text) + 3) // 4

def estimate_message_tokens(message: Message) -> int: ...
def estimate_tools_tokens(tools: Sequence[ToolDefinition] | None) -> int: ...

def calibrate_token_scale(
    messages: Sequence[Message],
    *,
    calibration_start: int = 0,
    system_prompt: str | None = None,
    tools: Sequence[ToolDefinition] | None = None,
) -> tuple[float, int | None, int | None]: ...

def estimate_request_input_tokens(
    messages: Sequence[Message],
    instruction_prompt: str,
    *,
    system_prompt: str | None = None,
    tools: Sequence[ToolDefinition] | None = None,
    calibration_start: int = 0,
    scale: float | None = None,
) -> int: ...
```

- `estimate_message_tokens`: `UserMessage` — `str` content via `estimate_text_tokens`, or `TextContent.text` + `IMAGE_TOKEN_ESTIMATE` per `ImageContent`; `AssistantMessage` — `TextContent.text` + `ThinkingContent.thinking` + `ToolCall` (`name` + JSON-serialized `arguments`); `ToolResultMessage` — `tool_name` + `TextContent.text` + `IMAGE_TOKEN_ESTIMATE` per `ImageContent`.
- `estimate_tools_tokens`: sums `estimate_text_tokens` over each tool's `name`, `description`, and JSON-serialized `parameters` schema. Accepts `Sequence[ToolDefinition] | None` only (C4).
- `calibrate_token_scale` (C1 — current-segment calibration only):
  - Finds `u_idx` = the LAST index `>= calibration_start` where `messages[u_idx]` is an `AssistantMessage` with `usage is not None`. Only messages at or after `calibration_start` (the current compaction segment, per `CompactedView.segment_start`) are eligible — kept messages before the last `CompactionEntry` still carry `usage` measured against the old, larger context and MUST NOT calibrate the scale.
  - If none → returns `(1.0, None, None)`.
  - `actual_tokens = _calculate_context_tokens(usage)`; denominator = `estimate_text_tokens(system_prompt or "") + estimate_tools_tokens(tools) + sum(estimate_message_tokens(m) for m in messages[:u_idx + 1])` (the whole prefix up to `u_idx`, including the synthetic pair and kept messages — that prefix is what was actually sent).
  - Returns `(max(1.0, actual_tokens / max(1, denominator)), actual_tokens, u_idx)`. The `1.0` floor keeps the estimate conservative.
- `estimate_request_input_tokens` (C5 — single formula, no `reference_messages` parameter):
  - Effective scale: `max(1.0, scale)` used directly when the caller passes `scale`; when `scale is None`, `calibrate_token_scale(messages, calibration_start=calibration_start, system_prompt=system_prompt, tools=tools)` per C1 — calibration considers only usage within `messages[calibration_start:]` (the current compaction segment).
  - Returns `math.ceil((estimate_text_tokens(system_prompt or "") + sum(estimate_message_tokens(m) for m in messages)) * effective_scale) + estimate_text_tokens(instruction_prompt)`.
  - `tools` participates ONLY in the calibration ratio's denominator (Phase 1 sends `tools=None`, so tools are not part of the request estimate). The instruction prompt estimate is deliberately unscaled (fixed English prompt text).

**`CompactionPlan` and `plan_compaction`** (C2 cut rules, C3 exact signature, C5 scaled overhead):

```python
@dataclass(frozen=True)
class CompactionPlan:
    messages_to_summarize: list[Message]
    kept_from_entry_id: str | None
    is_update: bool
    input_tokens_estimate: int
    max_tokens: int | None

def plan_compaction(
    view_items: Sequence[tuple[str | None, Message]],
    *,
    has_previous_summary: bool,
    calibration_start: int,
    context_window: int,
    max_output_tokens: int,          # agent.config.max_output_tokens or provider.config.max_tokens or 0 (same as is_overflow)
    provider_max_tokens: int | None,
    buffer_tokens: int,
    keep_recent_tokens: int,
    system_prompt: str | None,
    tools: Sequence[ToolDefinition] | None,
    include_continue_prompt: bool,
) -> CompactionPlan: ...
```

Plain types only — WI-1 must not import anything from WI-2's `session.py`.

Body:

1. `usable = usable_context_window(context_window, max_output_tokens, buffer_tokens)`
2. `reservation = fit_output_tokens(context_window, provider_max_tokens, buffer_tokens) if provider_max_tokens else buffer_tokens`
3. `scale, _, _ = calibrate_token_scale(view_messages, calibration_start=calibration_start, system_prompt=system_prompt, tools=tools)` where `view_messages = [msg for _, msg in view_items]` — computed ONCE on the full view so usage recorded only in the kept suffix (after the cut) still calibrates the suffix walk, `keep_budget`, and `input_tokens_estimate` below.
4. `sys_tools_tokens = math.ceil((estimate_text_tokens(system_prompt or "") + estimate_tools_tokens(tools)) * scale)` (C5: the `est(system + tools)` term is scaled by the same calibration scale — more conservative and consistent).
5. `fixed_overhead = estimate_text_tokens(SUMMARY_USER_PROMPT) + (estimate_text_tokens(CONTINUE_PROMPT) if include_continue_prompt else 0)` (unscaled).
6. `keep_budget = min(keep_recent_tokens, int(usable * 0.30), usable - sys_tools_tokens - reservation - fixed_overhead)`
7. Cut-point selection (C2):
   - `first_real = 2 if has_previous_summary else 0`.
   - Walk `idx` from `len(view_items) - 1` down to `first_real + 1` (strictly `idx > first_real`), accumulating `suffix_char_est += estimate_message_tokens(view_items[idx][1])` and `suffix_tokens = math.ceil(suffix_char_est * scale)`; `break` once `suffix_tokens > keep_budget`.
   - Record `cut_idx = idx` whenever `entry_id is not None`, `isinstance(msg, UserMessage)`, and `suffix_tokens <= keep_budget` — the last recorded (smallest) index is the oldest fitting `UserMessage` boundary.
   - This guarantees: the cut never lands inside the synthetic summary pair; `messages_to_summarize` is never empty; and at least one real message is always summarized — a second compaction can never re-select the previous compaction's kept start (a do-nothing compaction that would overflow again immediately). Degenerate case: no real message after the pair (e.g. `/compact` twice in a row) → no valid cut → keep-nothing with `messages_to_summarize` = the pair only.
8. Result:
   - `cut_idx is None` → `kept_from_entry_id = None`, `messages_to_summarize = [msg for _, msg in view_items]` (keep-nothing summarizes the whole current view).
   - Else → `kept_from_entry_id = view_items[cut_idx][0]` (guaranteed non-`None`), `messages_to_summarize = [msg for _, msg in view_items[:cut_idx]]`.
   - `is_update = has_previous_summary` (C2 ensures the synthetic pair is always inside `messages_to_summarize`, so the update prompt always sees the prior summary when one exists).
   - `instruction = UPDATE_SUMMARIZATION_PROMPT if is_update else SUMMARIZATION_PROMPT`.
   - `input_tokens_estimate = estimate_request_input_tokens(messages_to_summarize, instruction, system_prompt=system_prompt, tools=tools, calibration_start=calibration_start, scale=scale)` — reuses the step-3 `scale` computed on the full view: the `messages_to_summarize` prefix may contain no measured usage at all (it can sit entirely in the kept suffix), so calibrating on it alone could silently fall back to `1.0`.
   - `max_tokens = summary_max_tokens(context_window, input_tokens_estimate, reservation)`.

**`generate_summary` — strict completion and `aclose()` (C9)**

```python
async def generate_summary(
    messages: list[Message],
    provider: BaseProvider,
    system_prompt: str | None = None,
    max_tokens: int | None = None,
    *,
    is_update: bool = False,
) -> str:
```

- Prompt = `UPDATE_SUMMARIZATION_PROMPT` if `is_update` else `SUMMARIZATION_PROMPT`; request = `[*messages, UserMessage(content=prompt)]` with `tools=None` (Phase 2 changes this) and the given `max_tokens`.
- Track `done_reason: StopReason | None` while iterating; collect `TextPart.text`; raise `RuntimeError` inside the loop on `StreamError` (as now); wrap iteration in `try ... finally: await stream.aclose()`.
- After the `finally`: raise `RuntimeError` if `done_reason is not StopReason.STOP` (covers `LENGTH`, `ERROR`, `TOOL_USE`, `INTERRUPTED`, missing `StreamDone`) or if `"".join(text_parts).strip()` is empty. Otherwise return the stripped text.
- Signature changes are additive (`is_update=False`, existing `max_tokens`), so current `loop.py`/`runtime.py` callers still type-check in WI-1's isolated worktree.

### 4. Handoff Compacted View, Output Clamping, Strict Completion & `aclose()` (`src/kon/core/handoff.py`)

```python
def handoff_max_tokens(
    messages: Sequence[Message],
    query: str,
    *,
    calibration_start: int,
    context_window: int | None,
    buffer_tokens: int,
    provider_max_tokens: int | None,
    system_prompt: str | None = None,
    tools: Sequence[ToolDefinition] | None = None,
) -> int | None:
    # None if context_window is None.
    # instruction = HANDOFF_PROMPT_TEMPLATE.format(query=query.strip())
    # input_estimate = estimate_request_input_tokens(messages, instruction, system_prompt=system_prompt, tools=tools, calibration_start=calibration_start, scale=None)
    # reservation = fit_output_tokens(context_window, provider_max_tokens, buffer_tokens) if provider_max_tokens else buffer_tokens
    # return summary_max_tokens(context_window, input_estimate, reservation)
```

```python
async def generate_handoff_prompt(
    messages: list[Message],
    provider: BaseProvider,
    system_prompt: str | None,
    query: str,
    *,
    max_tokens: int | None = None,
) -> str:
```

- Passes `max_tokens=max_tokens` to `provider.stream(..., tools=None)`.
- Same strict completion contract as `generate_summary` (C9): `done_reason` tracking, `RuntimeError` on `StreamError` / non-`STOP` / missing `StreamDone` / whitespace-empty output, `try ... finally: await stream.aclose()`, returns stripped text.
- `max_tokens` is keyword-only with a `None` default — additive, so existing callers still type-check.

### 5. Loop & Runtime Integration (`src/kon/loop.py`, `src/kon/runtime.py`) — WI-3

- `Agent._check_compaction` (`src/kon/loop.py`):
  - `view = self.session.compacted_view_items()`; resolve `context_window`, `max_output`, `buffer_tokens` with the same expressions as `_is_context_overflow` (`self.config.context_window or kon_config.agent.default_context_window`, `self.config.max_output_tokens or self.provider.config.max_tokens or 0`, `kon_config.compaction.buffer_tokens`).
  - `plan = plan_compaction(view.items, has_previous_summary=view.has_summary, calibration_start=view.segment_start, context_window=context_window, max_output_tokens=max_output, provider_max_tokens=self.provider.config.max_tokens, buffer_tokens=buffer_tokens, keep_recent_tokens=kon_config.compaction.keep_recent_tokens, system_prompt=system_prompt, tools=get_tool_definitions(self.tools) if self.tools else None, include_continue_prompt=(kon_config.compaction.on_overflow == "continue"))`.
  - `summary = await generate_summary(plan.messages_to_summarize, self.provider, system_prompt, max_tokens=plan.max_tokens, is_update=plan.is_update)`.
  - On success: `self.session.append_compaction(summary=summary, kept_from_entry_id=plan.kept_from_entry_id, tokens_before=tokens_before)`; inject `CONTINUE_PROMPT` (imported from `core.compaction`, replacing the inlined string) iff `on_overflow == "continue"`.
  - On any exception: existing `except Exception` path yields `CompactionEndEvent(tokens_before=tokens_before, aborted=True, reason=format_error(e))` — no session mutation (append happens only after success).
- `ConversationRuntime.compact_now` (`src/kon/runtime.py`):
  - `view = self.session.compacted_view_items()`; resolve `context_window = self.context_window or self.agent.config.context_window or kon_config.agent.default_context_window` (runtime.py's existing CLI-override-first chain — `self.context_window` must win even when `prepare_for_run()` has not folded it into `agent.config.context_window`) and `max_output = self.agent.config.max_output_tokens or self.provider.config.max_tokens or 0`. `loop.py` resolves both via `self.config.*` (`Agent.config`) inside `_is_context_overflow`/`_check_compaction` with no runtime-level override; only `context_window` differs here because `ConversationRuntime.context_window` is a per-run CLI override.
  - `plan = plan_compaction(..., include_continue_prompt=False)` (manual `/compact` injects no continue message); `generate_summary(..., max_tokens=plan.max_tokens, is_update=plan.is_update)`; `append_compaction(summary=..., kept_from_entry_id=plan.kept_from_entry_id, tokens_before=tokens_before)` only after success.
- `ConversationRuntime.create_handoff` (`src/kon/runtime.py`):
  - `view = source_session.compacted_view_items()`; `view_messages = [msg for _, msg in view.items]` (equivalent to `source_session.messages`).
  - `max_tokens = handoff_max_tokens(view_messages, query, calibration_start=view.segment_start, context_window=self.context_window or self.agent.config.context_window or kon_config.agent.default_context_window, buffer_tokens=kon_config.compaction.buffer_tokens, provider_max_tokens=self.provider.config.max_tokens, system_prompt=self.agent.system_prompt, tools=get_tool_definitions(self.tools) if self.tools else None)` — same `self.context_window`-first resolution as `compact_now`.
  - `generate_handoff_prompt(view_messages, self.provider, system_prompt=self.agent.system_prompt, query=query, max_tokens=max_tokens)`; create the new session and append link entries ONLY after it succeeds (existing order preserved).
- `get_tool_definitions` is imported from `kon.tools` in `loop.py`/`runtime.py` only — `core/` never imports `kon.tools` (C4).

## Disjoint Work Item Split

| Work Item | Wave | Depends On | Owned Files (strictly disjoint within Wave 1) |
| :--- | :--- | :--- | :--- |
| WI-1: Config (`keep_recent_tokens`) & Core Compaction/Handoff Engines | Wave 1 (parallel) | B1 spec SHA | `src/kon/config.py`, `src/kon/defaults/config.toml`, `src/kon/core/compaction.py`, `src/kon/core/handoff.py`, `tests/test_compaction_core.py` (new), `tests/test_compaction.py`, `tests/test_handoff.py` |
| WI-2: Session Schema v2, Version Validation & Compacted View | Wave 1 (parallel) | B1 spec SHA | `src/kon/session.py`, `tests/test_session_v2.py` (new) |
| WI-3: Loop/Runtime Integration & E2E Tests | Wave 2 (sequential) | WI-1 + WI-2 merged | `src/kon/session.py`, `src/kon/loop.py`, `src/kon/runtime.py`, `tests/test_compaction.py`, `tests/test_handoff.py`, `tests/test_session_persistence.py`, `tests/test_context_window_override.py` |

Wave-1 independence conditions (each WI must pass `mise run check` alone in its worktree):

- (a) WI-1 changes signatures only additively (`is_update=False`, keyword-only `max_tokens=None`), so existing `loop.py`/`runtime.py` calls still type-check; `plan_compaction` takes plain types + `ToolDefinition` only (no `session.py` imports — C3/C4).
- (b) WI-1 updates test doubles so summary/handoff streams end in `StreamDone(stop_reason=StopReason.STOP)`: `tests/test_compaction.py`'s `_RecordingProvider` uses `scenario="simple_text"` (the `MockProvider` default scenario ends in `TOOL_USE`, which strict validation rejects), and the `tests/test_handoff.py` fake stream yields `StreamDone(stop_reason=StopReason.STOP)`.
- (c) WI-2 keeps the transitional `first_kept_entry_id` keyword on `append_compaction` so existing callers stay green until WI-3.

## Risks / Trade-offs

- **Synthetic unit tests with large mocked usage and short strings**: the calibration scale is applied only to message-history estimates, not to the fixed `SUMMARIZATION_PROMPT` / `UPDATE_SUMMARIZATION_PROMPT` / `HANDOFF_PROMPT_TEMPLATE` instruction text, preventing inflated prompt estimates while remaining conservative on actual conversation tokens.
- **Oversized single user/tool turn**: restricting cut points to `UserMessage` boundaries means a single massive tool-calling turn falls back to keep-nothing rather than risking orphaned tool results, split thinking blocks, or consecutive-assistant-role violations.
- **`tools` counted only in the calibration denominator**: Phase 1 sends `tools=None` to summary/handoff requests, so request input estimates exclude tool definitions while the scale ratio still accounts for the tools that normal turns actually sent.

## Escalations

None. All requirements align with Issue #39 `Done when` and the Phase 1 Design Doc decisions; no `Revisit trigger` is hit. (Tech-lead review verdict: CHANGES_NEEDED → refinements C1–C9 folded into this design and `tasks.md`.)
