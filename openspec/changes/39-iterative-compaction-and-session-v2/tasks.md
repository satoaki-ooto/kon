# Tasks: 39-iterative-compaction-and-session-v2

## Execution Graph

- **Wave 1 (parallel in separate worktrees from B1 spec SHA)**: **WI-1** and **WI-2** have strictly disjoint file ownership and can run concurrently.
- **Wave 2 (sequential after WI-1 & WI-2 merge to Issue base branch)**: **WI-3** wires `loop.py` and `runtime.py` to the new `session.py` + `compaction.py` + `handoff.py` contracts, removes the transitional `first_kept_entry_id` parameter on `Session.append_compaction`, and adds end-to-end integration tests.

---

## WI-1: Config (`keep_recent_tokens`) and Core Compaction/Handoff Engines (Wave 1 — Parallel)

- **Depends on**: B1 spec SHA
- **Parallel with**: WI-2 (zero overlapping files)
- **Owned files**:
  - `src/kon/config.py`
  - `src/kon/defaults/config.toml`
  - `src/kon/core/compaction.py`
  - `src/kon/core/handoff.py`
  - `tests/test_compaction_core.py` (new)
  - `tests/test_compaction.py`
  - `tests/test_handoff.py`

- [ ] Add `keep_recent_tokens: int = Field(default=20000, ge=0)` to `CompactionConfig` in `src/kon/config.py` and add `keep_recent_tokens = 20000` under `[compaction]` in `src/kon/defaults/config.toml`. Keep `config_version = 6` unchanged.
- [ ] Implement in `src/kon/core/compaction.py`: `SUMMARY_USER_PROMPT`, `CONTINUE_PROMPT` (exact string currently inlined in `Agent._check_compaction`), `IMAGE_TOKEN_ESTIMATE = 1000`, `UPDATE_SUMMARIZATION_PROMPT`, `usable_context_window`, `estimate_text_tokens`, `estimate_message_tokens`, `estimate_tools_tokens` (`Sequence[ToolDefinition] | None` only — no `BaseTool`, no `kon.session`/`kon.tools` imports in `core/`), `calibrate_token_scale` (with keyword-only `calibration_start: int = 0`; only `AssistantMessage.usage` at index `>= calibration_start` may calibrate; denominator = `est(system) + est_tools(tools) + est(messages[:u_idx+1])`; scale floored at `1.0`), `estimate_request_input_tokens` (single formula `ceil((est(system) + Σ est_msg(messages)) * scale) + est(instruction)`, no `reference_messages` param; keyword-only `scale: float | None = None` — `max(1.0, scale)` used directly when given, else C1 calibration restricted to `messages[calibration_start:]`), `CompactionPlan` (`@dataclass(frozen=True)`), and `plan_compaction` with the exact design.md signature (plain types only: `view_items`, `has_previous_summary`, `calibration_start`, `context_window`, `max_output_tokens`, `provider_max_tokens`, `buffer_tokens`, `keep_recent_tokens`, `system_prompt`, `tools: Sequence[ToolDefinition] | None`, `include_continue_prompt`).
- [ ] Implement C2 cut-point rules in `plan_compaction`: `first_real = 2 if has_previous_summary else 0`; candidates are `idx > first_real` with `entry_id is not None` and `isinstance(msg, UserMessage)`; backward walk breaks when `ceil(suffix_char_est * scale) > keep_budget`; keep-nothing (`kept_from_entry_id=None`, summarize whole view) when `keep_budget <= 0` or no candidate fits; `is_update = has_previous_summary`; `max_tokens = summary_max_tokens(context_window, input_tokens_estimate, reservation)`.
- [ ] Update `generate_summary` in `src/kon/core/compaction.py`: add keyword-only `is_update: bool = False` selecting `UPDATE_SUMMARIZATION_PROMPT` vs `SUMMARIZATION_PROMPT`; track `done_reason: StopReason | None`; raise `RuntimeError` on `StreamError` inside the loop; `try ... finally: await stream.aclose()`; after the finally raise `RuntimeError` when `done_reason is not StopReason.STOP` or stripped text is empty; return stripped text. Keep the change additive so existing callers still type-check.
- [ ] Add `handoff_max_tokens` and update `generate_handoff_prompt` in `src/kon/core/handoff.py`: `handoff_max_tokens(messages, query, *, calibration_start, context_window, buffer_tokens, provider_max_tokens, system_prompt=None, tools=None) -> int | None` (returns `None` when `context_window is None`); `generate_handoff_prompt` gains keyword-only `max_tokens: int | None = None`, passes it to `provider.stream`, applies the same strict `StopReason.STOP` + non-empty + `aclose()` contract as `generate_summary`.
- [ ] Update existing test doubles so summary/handoff streams satisfy strict completion: `tests/test_compaction.py` `_RecordingProvider` uses `scenario="simple_text"` (the `MockProvider` default scenario ends in `StreamDone(stop_reason=TOOL_USE)` and would now be rejected); `tests/test_handoff.py` `test_generate_handoff_prompt_uses_query_and_messages` fake stream yields `StreamDone(stop_reason=StopReason.STOP)`; audit `tests/test_compaction.py` / `tests/test_handoff.py` for any other stream fake that lacks a STOP `StreamDone`.
- [ ] Add unit tests in `tests/test_compaction_core.py` (new) and extend `tests/test_compaction.py` / `tests/test_handoff.py` covering: `keep_recent_tokens` default/zero/negative validation; `usable_context_window`; `estimate_*` helpers; `calibrate_token_scale` segment restriction (usage before `calibration_start` MUST NOT affect scale — C1); `keep_budget` 30%-of-usable and usable-window clamping with scaled `est(system+tools)`; `UserMessage` cut-point selection; second-compaction rule that a cut identical to the previous kept start is never emitted (pick later boundary or keep-nothing — C2); `UPDATE_SUMMARIZATION_PROMPT` selection via `is_update`; `handoff_max_tokens` clamping including the instruction prompt; strict completion matrix (`LENGTH`, `ERROR`, `TOOL_USE`, `StreamError`, missing `StreamDone`, whitespace-only) raising `RuntimeError`; and `stream.aclose()` awaited exactly once on success, `StreamError`, non-STOP, empty text, missing `StreamDone`, and mid-iteration exception (C9 call-count test).
- [ ] Add a `plan_compaction` scale-propagation regression test in `tests/test_compaction_core.py`: the only `AssistantMessage.usage` in the view is recorded in the kept suffix AFTER the cut, and assert `plan.input_tokens_estimate` uses that scale (> 1.0) rather than falling back to 1.0 (`scale` is computed once on the full `view_items` and passed via `scale=` into `estimate_request_input_tokens`).

検証:

```bash
uv run pytest tests/test_compaction_core.py tests/test_compaction.py tests/test_handoff.py tests/test_config_migration.py
mise run check
```

---

## WI-2: Session Schema v2, Version Validation, and Compacted View (Wave 1 — Parallel)

- **Depends on**: B1 spec SHA
- **Parallel with**: WI-1 (zero overlapping files)
- **Owned files**:
  - `src/kon/session.py`
  - `tests/test_session_v2.py` (new)

- [ ] Bump `CURRENT_VERSION = 2` and add `MIN_SUPPORTED_VERSION = 1` in `src/kon/session.py`; `SessionHeader.version` defaults to `CURRENT_VERSION`. In `Session.load`, check `MIN_SUPPORTED_VERSION <= header.version <= CURRENT_VERSION` immediately after the header line is parsed/validated (before entry lines) and raise `ValueError(f"Unsupported session version {header.version} (supported: {MIN_SUPPORTED_VERSION}..{CURRENT_VERSION}): {path}")` otherwise; `Session.build_session_info` returns `None` for out-of-range versions.
- [ ] Replace `CompactionEntry.first_kept_entry_id: str` with `kept_from_entry_id: str | None` and add the `@model_validator(mode="before")` entry-shape discrimination exactly per design.md (`isinstance(data, dict)` guard first; `kept_from_entry_id` present wins and drops `first_kept_entry_id`; legacy `first_kept_entry_id`-only string → `kept_from_entry_id=None`; both missing or invalid types → validation error; serialization always emits `"kept_from_entry_id"` including `null`, never `first_kept_entry_id`; keep `extra="ignore"`).
- [ ] Implement `CompactedView(NamedTuple)` (`items: list[tuple[str | None, Message]]`, `has_summary: bool`, `segment_start: int`) and `Session.compacted_view_items()` per design.md: single `id → index` dict per call, forward scan tracking `view_start_idx`/`last_compaction`/`last_compaction_idx`/`effective_kept_idx`, valid range `[view_start_idx, idx)`, valid target = `MessageEntry` containing `UserMessage`, invalid target → `logging.getLogger(__name__).warning` deduplicated via `self._warned_compaction_targets: set[tuple[str, str]]` (initialized in `__init__`, marked with a `deliberate:` comment as the query's only side effect) + keep-nothing fallback; `segment_start` = items index of first message after the last `CompactionEntry` (`0` when never compacted, `len(items)` when none follow). Update `Session.messages` to `[msg for _, msg in self.compacted_view_items().items]` and call `compacted_view_items()` once at the end of `Session.load` so warnings emit on load.
- [ ] Update `Session.append_compaction` to the WI-2 transitional signature: keyword-only `kept_from_entry_id: str | None = None`, required keyword-only `tokens_before: int`, optional `details`, plus ignored keyword-only `first_kept_entry_id: str | None = None` so existing callers stay green until WI-3.
- [ ] Add comprehensive unit tests in `tests/test_session_v2.py` covering: `version = 2` persistence on new sessions; `version = 0` / `3` / `999` raising `ValueError` on `Session.load` (before entry-shape errors); legacy `version = 1` loading; mixed v1 header + appended v2 compaction reload preserving retained messages; `"kept_from_entry_id": null` serialization and omission of `"first_kept_entry_id"`; legacy v1 `CompactionEntry` schema rejecting new-format payloads; both-keys precedence; both-missing validation error; unresolved / out-of-range / non-`UserMessage` `kept_from_entry_id` warning + keep-nothing fallback asserted via `caplog`; warning deduplication across repeated `messages`/`compacted_view_items()` calls; `segment_start` correctness (0 before any compaction, first post-compaction message index after, `len(items)` when nothing follows); and `CompactedView` fields (`has_summary`, `items` entry IDs `None` only for the synthetic pair). Do NOT use the transitional `first_kept_entry_id` keyword in these tests.

検証:

```bash
uv run pytest tests/test_session_v2.py tests/test_session_persistence.py tests/test_session_tree.py tests/test_session_queries.py
mise run check
```

---

## WI-3: Agent Loop & Runtime Integration and End-to-End Verification (Wave 2 — Sequential Integration)

- **Depends on**: WI-1 and WI-2 merged onto Issue base branch
- **Owned files**:
  - `src/kon/session.py`
  - `src/kon/loop.py`
  - `src/kon/runtime.py`
  - `tests/test_compaction.py`
  - `tests/test_handoff.py`
  - `tests/test_session_persistence.py`
  - `tests/test_context_window_override.py`

- [ ] Remove the transitional `first_kept_entry_id` keyword from `Session.append_compaction` in `src/kon/session.py` and make `kept_from_entry_id: str | None` and `tokens_before: int` required keyword-only arguments (final signature per design.md).
- [ ] Wire `Agent._check_compaction` in `src/kon/loop.py`: use `self.session.compacted_view_items()`, `plan_compaction(view.items, has_previous_summary=view.has_summary, calibration_start=view.segment_start, ...)`, `generate_summary(plan.messages_to_summarize, ..., max_tokens=plan.max_tokens, is_update=plan.is_update)`, and `self.session.append_compaction(summary=summary, kept_from_entry_id=plan.kept_from_entry_id, tokens_before=tokens_before)`; pass `tools=get_tool_definitions(self.tools) if self.tools else None` and `include_continue_prompt=(kon_config.compaction.on_overflow == "continue")`; inject the shared `CONTINUE_PROMPT` constant (imported from `core.compaction`) instead of the inlined string. Resolve `context_window`/`max_output`/`buffer_tokens` with the same expressions as `_is_context_overflow`.
- [ ] Wire `ConversationRuntime.compact_now` and `ConversationRuntime.create_handoff` in `src/kon/runtime.py`: use `session.compacted_view_items()` / `source_session.messages` (view messages), `plan_compaction(...)` with `include_continue_prompt=False`, `handoff_max_tokens(..., calibration_start=view.segment_start, tools=get_tool_definitions(self.tools) if self.tools else None)`, and `kept_from_entry_id=plan.kept_from_entry_id`; resolve `context_window = self.context_window or self.agent.config.context_window or kon_config.agent.default_context_window` (runtime.py's existing CLI-override-first chain — `self.context_window` must win even when `prepare_for_run()` has not folded it into `agent.config.context_window`) and `max_output = self.agent.config.max_output_tokens or self.provider.config.max_tokens or 0`; ensure no session mutation occurs if summarization or handoff fails.
- [ ] Update existing `append_compaction` calls in `tests/test_compaction.py` and `tests/test_session_persistence.py` to the final signature (`kept_from_entry_id=...`, no `first_kept_entry_id`), and update `_fake_handoff` in `tests/test_handoff.py` (~line 205) to accept the new `max_tokens` keyword (e.g. `async def _fake_handoff(messages, _provider_obj, system_prompt, query, *, max_tokens=None)`).
- [ ] Update `tests/test_context_window_override.py` so auto-compaction through `plan_compaction` still passes (it exercises the real `session.compacted_view_items()` + `plan_compaction` path with faked `generate_summary`/`run_single_turn`).
- [ ] Add end-to-end integration tests in `tests/test_compaction.py` and `tests/test_handoff.py` verifying:
  - 1st compaction retains recent `UserMessage` + paired `AssistantMessage`/`ToolResultMessage` turns within `keep_recent_tokens`.
  - 2nd automatic and manual compaction sends the compacted view (not `all_messages`) with `UPDATE_SUMMARIZATION_PROMPT` and clamped `max_tokens`.
  - `/handoff` on a compacted session sends `source_session.messages` (not `all_messages`) with clamped `max_tokens`.
  - `LENGTH` / `ERROR` / `StreamError` / empty output aborts cleanly without mutating session history.
- [ ] Add regression tests in `tests/test_compaction.py` and `tests/test_handoff.py`: initialize a `ConversationRuntime` with `context_window=32000`, wire `provider`/`session`/`agent` WITHOUT calling `prepare_for_run()`, and assert `provider.stream()` receives a `max_tokens` clamped against the 32k window — not the 200k `agent.default_context_window`.

検証:

```bash
uv run pytest tests/test_compaction.py tests/test_compaction_core.py tests/test_handoff.py tests/test_session_v2.py tests/test_session_persistence.py tests/test_context_window_override.py
mise run check
```
