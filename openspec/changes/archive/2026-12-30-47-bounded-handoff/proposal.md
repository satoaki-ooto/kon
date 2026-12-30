# Proposal

## Goal

Hand off the current compacted conversation with a bounded request so the user sees either the unchanged original active session or a ready destination session with a complete prompt and both handoff links.

## Why

After iterative compaction (#43) and calibrated request budgeting (#46) bounded compaction requests, `ConversationRuntime.create_handoff()` (`src/kon/runtime.py`) and `generate_handoff_prompt()` (`src/kon/core/handoff.py`) still have three defects:

1. `create_handoff()` passes `source_session.all_messages` (the full raw history including discarded pre-compaction messages) instead of `source_session.messages` (the compacted view), causing compacted sessions to exceed the model's context window on `/handoff`.
2. `generate_handoff_prompt()` does not accept or pass a clamped `max_tokens` computed from the calibrated request input and the exact rendered `HANDOFF_PROMPT_TEMPLATE` (including the user's query), so a long query or constrained context window can overflow the request budget.
3. `create_handoff()` appends `handoff_forward_link` to `source_session` before confirming `new_session.ensure_persisted()`. On an already-flushed source session, that publishes a forward link to disk before the destination exists; and if saving the forward link fails, `Session._append_entry()` leaves the unconfirmed `handoff_forward_link` entry in `source_session`'s in-memory state (`_entries`, `_by_id`, `_leaf_id`), where a later successful source save would accidentally publish it to disk.

This change (Issue #47, Part of #39 Phase 1 Step 2/4, `A4`) fixes all three issues while keeping scope tightly bounded to handoff input selection, request budgeting, and single-file-boundary save ordering/rollback.

## What Changes

- **Compacted-view handoff input**: Update `ConversationRuntime.create_handoff()` (`src/kon/runtime.py`) to pass `source_session.messages` (the entire compacted view, including any retained suffix and latest summary pair once) rather than `source_session.all_messages`.
- **Bounded handoff output (#46)**:
  - Add `format_handoff_prompt(query)` and optional `max_tokens: int | None = None` to `generate_handoff_prompt()` (`src/kon/core/handoff.py`), forwarding `max_tokens` to `provider.stream(..., tools=None, max_tokens=max_tokens)`.
  - Compute `max_tokens` in `ConversationRuntime.create_handoff()` via `calculate_request_budget()` (`src/kon/core/compaction.py`) against `source_session.active_entries`, `source_session.messages`, and the exact rendered `HANDOFF_PROMPT_TEMPLATE` including the query (plus system prompt and active tool budget, while keeping `tools=None` on the Phase 1 handoff stream call). Preserve `max_tokens=None` for unknown or exhausted budgets.
- **Validation, save ordering, and failure safety**:
  - Validate the complete handoff prompt via #42 (`generate_handoff_prompt()` / `collect_completed_text()`) before creating `new_session` or modifying any links; preserve stream cleanup (`aclose()`) and cancellation propagation.
  - Prepare `new_session` with its `handoff_backlink` and confirm `new_session.ensure_persisted()` before mutating or persisting `source_session`.
  - Add a minimal persistence-confirmed append helper (`Session.append_custom_message_persisted()`) in `src/kon/session.py` that appends the `handoff_forward_link` entry, calls `ensure_persisted()`, and rolls back the in-memory entry (`_entries`, `_by_id`, `_leaf_id`) if persistence fails before confirmation—without changing ordinary `Session._append_entry()` retry semantics (#66) and without rewriting confirmed history.
  - Switch `self.session`, provider `session_id`, and `self.agent.session` to `new_session` and return `HandoffResult` only after both saves succeed, ensuring UI reset and prompt prefill in `_do_handoff()` run only on full success.
- **Tests**: Expand `tests/test_handoff.py` to verify compacted-view input after two compactions, clamped `max_tokens` with a long query and constrained window, unknown/exhausted budget behavior, successful links and UI prefill, rejection before any session/link mutation, cancellation propagation, and failure injection at both destination and source saves (confirming active session, error propagation, no UI reset/prefill, and no unintended forward link after a later successful source save).

### Out of Scope

- Recent-context retention cut selection (tracked in #51 / #52).
- Cross-file transactions, orphan destination cleanup, automatic reconstruction (#77), or retry loops.
- Full end-to-end session continuity across compaction, resume, and handoff (tracked in #69).
- System prompt lifecycle unification, prefix caching, passing `tools` on handoff requests, and limited `tool_use` retries (Phase 2, #40).
- Changes to `src/kon/ui/commands/sessions.py` (verified that `_do_handoff()` already catches exceptions before resetting UI or prefilling input and lets `CancelledError` propagate).

## Capabilities

### New Capabilities
- `session-handoff`: Compacted-view handoff prompt generation with calibrated output-budget clamping, pre-mutation completion validation, destination-first save ordering, atomic active-session switching, and rollback of unconfirmed in-memory forward links on persistence failure.

### Modified Capabilities
<!-- None: existing stream-completion, session-compaction, and session-append-persistence requirements remain intact. -->

## Impact

- **Core handoff**:
  - `src/kon/core/handoff.py`: Add `format_handoff_prompt(query)` and optional `max_tokens: int | None = None` parameter on `generate_handoff_prompt()`, forwarding `max_tokens` to `provider.stream()`.
- **Runtime orchestration**:
  - `src/kon/runtime.py`: Update `ConversationRuntime.create_handoff()` to use `source_session.messages`, compute `max_tokens` via `calculate_request_budget()` on the exact rendered handoff template, confirm `new_session` save before publishing the forward link via `source_session.append_custom_message_persisted()`, and switch runtime/agent state only after both saves succeed. Guard `self.agent.config` lookup in `_resolve_context_window()` for lightweight test doubles.
- **Session persistence (minimal helper strictly required for failure safety)**:
  - `src/kon/session.py`: Add `Session.append_custom_message_persisted()` so a failed forward-link save rolls back its unconfirmed in-memory entry without altering existing `_append_entry()` retry behavior or rewriting confirmed history.
- **Tests**:
  - `tests/test_handoff.py`: Compacted-view, request-budget clamping, validation/cancellation, and save-failure injection tests.
