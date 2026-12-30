# Tasks

## Work Item Plan

- **WI-1 (single Work Item, sequential)**: All changes in Issue #47 are tightly coupled around `ConversationRuntime.create_handoff()` (`src/kon/runtime.py`), its two small collaborators (`src/kon/core/handoff.py` and the single persistence helper in `src/kon/session.py`), and one test suite (`tests/test_handoff.py`). Splitting across parallel worktrees would serialize on the `handoff.py`/`session.py` contracts and collide in `tests/test_handoff.py` with no parallelism benefit, so executing as 1 sequential WI is cleanest.
  - **Parallelizable WIs**: None (single sequential WI).
  - **File boundaries (WI-1)**:
    - Production: `src/kon/core/handoff.py`, `src/kon/session.py`, `src/kon/runtime.py`
    - Tests: `tests/test_handoff.py`
  - **Dependencies**: Task 1.1 (`handoff.py` + `session.py` helpers and unit tests) -> Task 1.2 (`runtime.py` `create_handoff()` compacted view, #46 budgeting, destination-first save ordering, and full `tests/test_handoff.py` coverage) -> Task 2.1 (`mise run check`).

## 1. WI-1: Bounded Compacted-View Handoff, Save Ordering, and Failure Safety

- [ ] 1.1 Update `src/kon/core/handoff.py` to add `format_handoff_prompt(query: str) -> str` and optional `max_tokens: int | None = None` on `generate_handoff_prompt()`, forwarding `max_tokens` (with `tools=None`) to `provider.stream()`. Add `Session.append_custom_message_persisted()` in `src/kon/session.py` per `design.md` (appending the `CustomMessageEntry`, calling `self.ensure_persisted()`, and rolling back `_entries`, `_by_id`, and `_leaf_id` if `ensure_persisted()` fails before `_persisted_entries_count` advances, without altering ordinary `_append_entry()` retry behavior or rewriting confirmed history). Add unit tests in `tests/test_handoff.py` verifying `generate_handoff_prompt()` forwards `max_tokens` (both integer and `None`) and `tools=None` while preserving #42 completion validation, stream `aclose()`, and cancellation propagation. 検証: `uv run python -m pytest tests/test_handoff.py`
- [ ] 1.2 Update `ConversationRuntime.create_handoff()` (and guard `self.agent.config` lookup in `_resolve_context_window()`) in `src/kon/runtime.py` to: (a) use `source_session.messages` (entire compacted view, including any retained suffix) instead of `source_session.all_messages`; (b) compute `max_tokens` via `calculate_request_budget()` against `source_session.active_entries`, `source_session.messages`, `format_handoff_prompt(query)`, `self._resolve_context_window()`, `self.provider.config.max_tokens`, `kon_config.compaction.buffer_tokens`, `self.agent.system_prompt`, and `get_tool_definitions(self.tools) if self.tools else None`; (c) validate the complete prompt via `generate_handoff_prompt(..., max_tokens=budget.max_tokens)` before creating `new_session` or modifying links; (d) prepare `new_session` with `handoff_backlink` and confirm `new_session.ensure_persisted()` before calling `source_session.append_custom_message_persisted("handoff_forward_link", ...)`; and (e) switch `self.session`, provider `session_id`, and `self.agent.session` and return `HandoffResult` only after both saves succeed. Update and expand `tests/test_handoff.py` to cover:
  - After two compactions, a recording provider sees the latest summary pair once, every visible message in order, and the formatted goal, while discarded raw text and superseded summaries stay out.
  - Actual `max_tokens` clamping with a long query and constrained context window (plus active tool budgeting with `tools=None` on the stream call), and `max_tokens=None` on unknown or exhausted budgets.
  - Successful links (`handoff_backlink` persisted before `handoff_forward_link`), active-session switch, and UI prefill (`_do_handoff`), plus rejection on incomplete/blank/error/cancelled generation before any session or link mutation.
  - Injected failures at both the destination save (`new_session.ensure_persisted`) and the source forward-link save (on both flushed and unflushed source sessions, including I/O failure during append/flush), verifying the source session stays active on runtime and agent, the error surfaces without UI reset/prefill, confirmed source bytes are never rewritten, and a subsequent successful source save produces no unintended `handoff_forward_link` on disk or in memory. 検証: `uv run python -m pytest tests/test_handoff.py`

## 2. Full-Suite Verification

- [ ] 2.1 Run `mise run check` (format check, lint, typecheck, `uv lock --check`, and full pytest suite) and confirm all checks pass. 検証: `mise run check`

## Workflow follow-up

- Archive the change (`47-bounded-handoff`) in Stage B2-Int after WI-1 passes review and integration checks.
