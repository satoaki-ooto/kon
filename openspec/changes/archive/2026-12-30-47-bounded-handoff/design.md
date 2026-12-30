# Design

## Context

See `proposal.md` for motivation and scope (Issue #47, Part of #39 Phase 1 Step 2/4, `A4`).

Current state in the codebase (at `1e90ca6`):
- `src/kon/core/handoff.py` defines `HANDOFF_PROMPT_TEMPLATE` and `generate_handoff_prompt(messages, provider, system_prompt, query) -> str`, which formats `HANDOFF_PROMPT_TEMPLATE.format(query=query.strip())`, calls `provider.stream(handoff_messages, system_prompt=system_prompt, tools=None)` without `max_tokens`, and validates completion via `collect_completed_text(stream, "Handoff")` (#42).
- `src/kon/core/compaction.py` (#46) exports `calculate_request_budget(active_entries=..., view_messages=..., instruction=..., context_window=..., provider_max_tokens=..., buffer_tokens=..., selected_messages=None, system_prompt=None, tools=None) -> RequestBudget`, which calibrates the active interval, adds `estimate_text_tokens(instruction)`, resolves `R` via `summary_output_cap()`, and clamps output via `summary_max_tokens()` with `_SUMMARY_MARGIN = 256` (returning `max_tokens=None` when `context_window` is `None` or exhausted).
- `src/kon/runtime.py`:
  - `ConversationRuntime._resolve_context_window()` resolves CLI override -> catalog model -> `self.agent.config.context_window` -> `kon_config.agent.default_context_window`. Note that line 572 accesses `self.agent.config.context_window` directly, which raises `AttributeError` on lightweight agent stubs without `.config` (such as `_TestCommandsApp` in `tests/test_handoff.py`).
  - `ConversationRuntime.create_handoff(query)` currently passes `source_session.all_messages` to `generate_handoff_prompt()` with no `max_tokens`, then appends `handoff_backlink` to `new_session` (buffered in memory because `new_session` is unflushed), then appends `handoff_forward_link` to `source_session` (immediately writing to disk if `source_session` is already flushed) *before* calling `new_session.ensure_persisted()` and `source_session.ensure_persisted()`.
- `src/kon/session.py` (#66):
  - `Session._append_entry(entry)` mutates `_entries`, `_by_id`, and `_leaf_id` before calling `_persist_entry(entry)`. On write/flush failure, `_persist_existing()` rolls back partial file bytes via `os.truncate()` (or latches `_append_blocked`) and leaves `_persisted_entries_count` unchanged, intentionally keeping the entry in `_entries` so ordinary callers can retry via `ensure_persisted()`.
  - Because `handoff_forward_link` is appended via `append_custom_message()`, a failed persistence of that forward link (on either a flushed or an unflushed source session) leaves the unconfirmed `handoff_forward_link` in `source_session._entries`, `_by_id`, and `_leaf_id`. Any subsequent successful save on `source_session` then flushes `self._entries[self._persisted_entries_count:]` (or `_write_all()`), accidentally publishing the failed forward link to disk and chaining later entries onto it.
- `src/kon/ui/commands/sessions.py`:
  - `SessionCommands._do_handoff()` wraps `await self._runtime.create_handoff(query)` in `try ... except Exception as e:` (displaying `"Handoff failed"` and returning without syncing state, resetting UI, or prefilling `input_box`, while letting `asyncio.CancelledError` propagate). Only after `create_handoff()` returns does it call `_sync_runtime_state()`, `_reset_session_ui()`, `_render_session_entries()`, and prefill `input_box`. No changes to `src/kon/ui/commands/sessions.py` are needed.

## Goals / Non-Goals

**Goals:**
- Send `source_session.messages` (the entire compacted view, including any retained suffix) on handoff requests.
- Clamp handoff `max_tokens` via #46's `calculate_request_budget()` against the exact rendered `HANDOFF_PROMPT_TEMPLATE` including the user's query, preserving `None` for unknown/exhausted budgets.
- Enforce strict ordering: validate complete prompt (#42) -> prepare & confirm destination save -> publish & confirm source forward-link save -> switch runtime/agent active session and return success.
- Guarantee that a failed forward-link save rolls back its unconfirmed in-memory entry in `source_session` so a later successful source save cannot accidentally publish it, while never rewriting confirmed history and preserving #66's ordinary append retry semantics.

**Non-Goals:**
- Retention cut-point selection (#51 / #52), cross-file transactions, orphan destination cleanup, automatic reconstruction (#77), or retry loops.
- Full session continuity suite (#69).
- Passing `tools` on handoff requests, `tool_use` fallback retries, or system prompt lifecycle unification (Phase 2, #40).

## Inherited Decisions

From Phase 1 design doc (`docs/design/2026-12-29_designdocs-compaction-and-prefix-cache.md`):
- **Compacted view for `/handoff`**: `/handoff` uses the current compacted view (`Session.messages`) instead of `all_messages`.
- **Shared request-budget clamping (#46)**: `/handoff` applies `summary_max_tokens(context_window, input_estimate, R)` via `calculate_request_budget()` with `input_estimate = est(system + tools + compacted view) + est(rendered handoff instruction)` and `_SUMMARY_MARGIN = 256` reserved separately, returning `None` when the window is unknown or exhausted.
- **Strict completion and stream cleanup (#42)**: Only `StreamDone(stop_reason=StopReason.STOP)` with non-whitespace text is accepted; every opened stream is closed in `finally` (`aclose()`), and cancellation propagates.
- **No tools on Phase 1 handoff requests**: `generate_handoff_prompt()` continues to pass `tools=None` to `provider.stream()` while `calculate_request_budget()` budgets active tool definitions for calibration alignment.

Revisit trigger check against the Phase 1 design doc: **no revisit triggers are hit** by this change.

## Decisions

### 1. Shared template formatter and optional `max_tokens` in `src/kon/core/handoff.py`

Add a small pure helper `format_handoff_prompt(query: str) -> str` and optional `max_tokens: int | None = None` on `generate_handoff_prompt()`:

```python
def format_handoff_prompt(query: str) -> str:
    return HANDOFF_PROMPT_TEMPLATE.format(query=query.strip())


async def generate_handoff_prompt(
    messages: list[Message],
    provider: BaseProvider,
    system_prompt: str | None,
    query: str,
    max_tokens: int | None = None,
) -> str:
    handoff_prompt = format_handoff_prompt(query)
    handoff_messages: list[Message] = [*messages, UserMessage(content=handoff_prompt)]

    stream = await provider.stream(
        handoff_messages, system_prompt=system_prompt, tools=None, max_tokens=max_tokens
    )

    return (await collect_completed_text(stream, "Handoff")).strip()
```

**Rationale & alternative considered:**
- Sharing `format_handoff_prompt(query)` between `generate_handoff_prompt()` and `ConversationRuntime.create_handoff()` guarantees that `calculate_request_budget(..., instruction=handoff_instruction)` budgets the exact string appended as the final `UserMessage`, including `query.strip()`.
- Keeping `max_tokens: int | None = None` as an optional parameter preserves backward compatibility for direct callers and unit tests while forwarding the clamped value (or `None`) to `provider.stream()`.
- *Alternative considered*: Computing the budget inside `generate_handoff_prompt()`. Rejected because `generate_handoff_prompt()` is a stateless core helper taking `messages: list[Message]` without `Session`, `active_entries`, `context_window`, `tools`, or `buffer_tokens`, whereas `ConversationRuntime` already owns those inputs (matching `compact_now()` -> `generate_summary()`).

### 2. Compacted view and #46 request budgeting in `ConversationRuntime.create_handoff()`

In `src/kon/runtime.py`:
- Guard `self.agent.config` access in `_resolve_context_window()`:
  ```python
  agent_config = getattr(self.agent, "config", None)
  if agent_config is not None and agent_config.context_window is not None:
      return agent_config.context_window
  ```
  This preserves exact resolution priority (CLI override -> catalog model -> agent config -> `default_context_window`) while remaining safe with lightweight test doubles whose `agent` has no `.config`.
- In `create_handoff(query)`:
  ```python
  source_session = self.session
  view_messages = source_session.messages
  handoff_instruction = format_handoff_prompt(query)
  budget = calculate_request_budget(
      active_entries=source_session.active_entries,
      view_messages=view_messages,
      instruction=handoff_instruction,
      context_window=self._resolve_context_window(),
      provider_max_tokens=self.provider.config.max_tokens,
      buffer_tokens=kon_config.compaction.buffer_tokens,
      system_prompt=self.agent.system_prompt,
      tools=get_tool_definitions(self.tools) if self.tools else None,
  )
  prompt = await generate_handoff_prompt(
      view_messages,
      self.provider,
      system_prompt=self.agent.system_prompt,
      query=query,
      max_tokens=budget.max_tokens,
  )
  ```
- Passing the full `source_session.messages` list ensures:
  - After multiple compactions, the provider sees the latest summary pair once plus every visible message in order, with discarded raw text excluded.
  - When recent-context retention (#52) adds retained messages to `Session.messages`, handoff automatically includes the entire retained suffix with no further changes.
- Because `calculate_request_budget()` calls `summary_max_tokens(context_window, input_estimate, output_cap)`, unknown (`context_window is None`) or exhausted (`input_estimate + 256 >= context_window`) budgets return `budget.max_tokens = None`.

### 3. Destination-first save ordering and atomic active-session switch

After `generate_handoff_prompt()` returns a validated prompt, `ConversationRuntime.create_handoff()` executes strictly in this order:

1. **Prepare and confirm destination save first**:
   ```python
   source_session_id = source_session.id
   new_session = self.create_session()
   new_session.append_custom_message(
       "handoff_backlink",
       f"Handoff from {source_session_id[:8]}",
       display=False,
       details={"target_session_id": source_session_id, "query": query},
   )
   new_session.ensure_persisted()
   ```
   Because `new_session` is brand-new (`_flushed == False`, no `AssistantMessage`), `append_custom_message()` buffers in memory and `new_session.ensure_persisted()` performs the single initial write (`_write_all()`). If this raises, `source_session` has not been touched in memory or on disk.

2. **Publish and confirm source forward link second**:
   ```python
   source_session.append_custom_message_persisted(
       "handoff_forward_link",
       f"Handoff to {new_session.id[:8]}",
       display=False,
       details={"target_session_id": new_session.id, "query": query},
   )
   ```
   If this raises, `source_session`'s in-memory state is rolled back (Decision 4), confirmed on-disk history is never rewritten, `new_session` already written on disk may remain (no orphan cleanup), and the error propagates.

3. **Switch active session only after both saves succeed**:
   ```python
   self.session = new_session
   self._sync_provider_session_id()
   if self.agent is not None:
       self.agent.session = new_session

   return HandoffResult(prompt=prompt, source_session=source_session, new_session=new_session)
   ```
   In `src/kon/ui/commands/sessions.py`, `_do_handoff()` awaits `create_handoff()` inside `try ... except Exception` and only syncs runtime state, resets UI, renders the new session, and prefills `input_box` after `create_handoff()` returns.

### 4. Persistence-confirmed forward-link append with in-memory rollback in `src/kon/session.py`

Add one minimal method to `Session` in `src/kon/session.py`:

```python
def append_custom_message_persisted(
    self,
    custom_type: str,
    content: str,
    display: bool = True,
    details: dict[str, Any] | None = None,
) -> str:
    """Append a custom message and confirm persistence, rolling back in-memory state if unconfirmed."""
    prev_len = len(self._entries)
    prev_leaf_id = self._leaf_id
    entry = CustomMessageEntry(
        id=self._generate_entry_id(),
        parent_id=self._leaf_id,
        timestamp=_now_iso(),
        custom_type=custom_type,
        content=content,
        display=display,
        details=details,
    )
    self._entries.append(entry)
    self._by_id[entry.id] = entry
    self._leaf_id = entry.id
    try:
        self.ensure_persisted()
    except BaseException:
        if self._persisted_entries_count <= prev_len:
            self._entries.pop()
            self._by_id.pop(entry.id, None)
            self._leaf_id = prev_leaf_id
        raise
    return entry.id
```

**Why this exact mechanism (and alternatives rejected):**
- *Alternative 1 — Change `Session._append_entry()` globally to roll back on failure*: **Rejected.** `openspec/specs/session-append-persistence/spec.md` (#66) explicitly specifies that ordinary failed appends keep the entry in memory (with `_persisted_entries_count` unchanged) so a subsequent `ensure_persisted()` retry persists it. Changing `_append_entry()` globally would break #66's contract and tests.
- *Alternative 2 — Roll back `source_session._entries` / `_by_id` / `_leaf_id` directly from `src/kon/runtime.py`*: **Rejected.** Reaching into four private `Session` attributes across module boundaries violates encapsulation, is fragile under `Session` refactors, and is harder to keep consistent with `_persisted_entries_count`.
- *Why `append_custom_message_persisted()` works across every session state*:
  - **Flushed `source_session` (`_flushed=True`)**: `ensure_persisted()` calls `_persist_existing()`, which preserves confirmed file bytes as an exact prefix (never rewrites history), appends and flushes `pending`, and rolls back partial file writes via `os.truncate()` (or latches `_append_blocked`) on error before updating `_persisted_entries_count`. If it raises, `_persisted_entries_count <= prev_len` is `True`, so the unconfirmed `handoff_forward_link` is popped from `_entries`, removed from `_by_id`, and `_leaf_id` is restored to `prev_leaf_id`. Any subsequent successful source save has no `handoff_forward_link` in `_entries` and chains new entries cleanly onto `prev_leaf_id`.
  - **Unflushed `source_session` (`_flushed=False`)**: `ensure_persisted()` calls `_write_all()`. If it raises, `_flushed` stays `False` and `_persisted_entries_count` stays `0 <= prev_len`, so only the unconfirmed `handoff_forward_link` is popped while prior in-memory entries (`_entries[:prev_len]`) and `prev_leaf_id` remain intact. A subsequent successful source save writes prior entries + new messages with no `handoff_forward_link`.
  - **In-memory `source_session` (`persist=False`)**: `ensure_persisted()` is a no-op, so the link is appended in memory and returned normally.
  - **Confirmed-write safety**: Guarding rollback with `if self._persisted_entries_count <= prev_len:` ensures an entry already confirmed on disk is never popped from memory even if an unexpected exception were raised afterward.

## Risks / Trade-offs

- **[Trade-off] Orphan destination file may remain on disk if source forward-link save fails**: Because each session file has its own save boundary and cross-file transactions / orphan cleanup are out of scope, a destination file confirmed on disk stays on disk if the subsequent source forward-link save fails. → Mitigation: Explicitly specified by Issue #47; the source session remains active with no broken forward link, and confirmed history is never rewritten.
- **[Trade-off] Minimal addition to `src/kon/session.py` (`append_custom_message_persisted`)**: Adds one 20-line method outside `runtime.py`/`handoff.py`. → Mitigation: Strictly required to satisfy Issue #47's persistence failure safety without breaking #66's `_append_entry()` retry contract or mutating private `Session` attributes from `runtime.py`.
- **[Risk] If source `_persist_existing()` fails both append and `os.truncate()` rollback, `_append_blocked` latches**: Subsequent writes to that `Session` instance will raise `RuntimeError` until reloaded. → Mitigation: Existing #66 safety invariant; even in that state, `append_custom_message_persisted()` rolls back the in-memory forward link and surfaces the `RuntimeError` without switching the active session.

## Escalation

None. No Design Doc `Key decisions` conflicts or revisit triggers were encountered.
