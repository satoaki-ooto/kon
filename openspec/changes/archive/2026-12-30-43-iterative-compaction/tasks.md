# Tasks

## Work Item Plan

- **WI-1 (single Work Item, sequential)**: All changes in Issue #43 are tightly coupled around the shared compaction input/prompt selection contract (`src/kon/session.py`, `src/kon/core/compaction.py`), two small caller updates (`src/kon/loop.py`, `src/kon/runtime.py`), and shared compaction test suites (`tests/test_compaction.py`, `tests/test_context_window_override.py`). Splitting across parallel worktrees would create artificial conflicts on `compaction.py`, `session.py`, and `tests/test_compaction.py` with no parallelism benefit, so executing as 1 sequential WI is appropriate.
  - **File boundaries (WI-1)**:
    - Production: `src/kon/session.py`, `src/kon/core/compaction.py`, `src/kon/loop.py`, `src/kon/runtime.py`
    - Tests: `tests/test_compaction.py`, `tests/test_context_window_override.py`
  - **Dependencies**: Task 1.1 (`Session.has_compaction` + `prepare_compaction_input` + `generate_summary(..., *, prompt=...)`) -> Task 1.2 (`loop.py` + `runtime.py` wiring and `tests/test_compaction.py` coverage) -> Task 1.3 (`tests/test_context_window_override.py` loop-guard coverage) -> Task 2.1 (`mise run check`).

## 1. WI-1: Shared Iterative Compaction Selection, Caller Wiring, and Tests

- [x] 1.1 Add `Session.has_compaction` in `src/kon/session.py` (inspecting `self.active_entries` for a prior `CompactionEntry`), and add `UPDATE_SUMMARIZATION_PROMPT`, `CompactionInput`, `_CompactionSession`, and `prepare_compaction_input(session)` in `src/kon/core/compaction.py`, extending `generate_summary()` with an optional keyword-only `prompt: str | None = None` parameter defaulting to `SUMMARIZATION_PROMPT`. 検証: `uv run python -c "from kon.session import Session; from kon.core.compaction import SUMMARIZATION_PROMPT, UPDATE_SUMMARIZATION_PROMPT, prepare_compaction_input; s = Session.in_memory(); ci = prepare_compaction_input(s); assert not ci.is_update and ci.prompt == SUMMARIZATION_PROMPT; s.append_compaction('sum1', '', 100); ci2 = prepare_compaction_input(s); assert ci2.is_update and ci2.prompt == UPDATE_SUMMARIZATION_PROMPT"`
- [x] 1.2 Wire `Agent._check_compaction()` in `src/kon/loop.py` and `ConversationRuntime.compact_now()` in `src/kon/runtime.py` to use `prepare_compaction_input(self.session)` and pass `compaction_input.messages` and `prompt=compaction_input.prompt` to `generate_summary()` (preserving keep-nothing `first_kept_entry_id=self.session.leaf_id or ""`, `pause`/`continue` modes, and failure handling). Add tests in `tests/test_compaction.py` recording the actual provider `messages` across 1st, 2nd, and 3rd compactions (automatic, manual, and mixed) proving: first request uses `SUMMARIZATION_PROMPT`; 2nd and 3rd requests include only the latest summary pair once plus subsequent messages and `UPDATE_SUMMARIZATION_PROMPT`; discarded raw text and superseded summaries stay out; `Session.all_messages` preserves full UI history; tree navigation to an uncompacted branch uses `SUMMARIZATION_PROMPT`; keep-nothing, `pause`/`continue`, and iterative failure handling (auto aborts, manual raises without mutating session) are preserved. 検証: `uv run pytest tests/test_compaction.py`
- [x] 1.3 Verify and extend small-window loop guard coverage in `tests/test_context_window_override.py` confirming that iterative compaction preserves single-compaction suppression when the post-compaction turn still overflows, tool-use multi-turn suppression, and retry after an aborted compaction. 検証: `uv run pytest tests/test_context_window_override.py`

## 2. Full-Suite Verification

- [x] 2.1 Run the full repository check suite (format check, lint, typecheck, lock check, and all pytest tests) and confirm zero errors. 検証: `mise run check`

## Workflow follow-up

- Archive the change (`43-iterative-compaction`) in Stage B2-Int after WI-1 passes review and integration checks.
