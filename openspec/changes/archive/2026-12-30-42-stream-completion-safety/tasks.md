# Tasks

## Work Item Plan

- **WI-1 (single Work Item, sequential)**: All changes in Issue #42 are tightly coupled around a single small shared helper (`src/kon/core/completion.py`) and shared fake-stream test fixtures (`tests/conftest.py`), totaling ~150 lines across 5–6 files. Parallel worktree splitting would create artificial conflicts on `completion.py` and `conftest.py` with no parallelism benefit, so executing as 1 WI is appropriate.

## 1. WI-1: Shared Completion Helper, Generator Wiring, and Tests

- [x] 1.1 Create `src/kon/core/completion.py` with `collect_completed_text(stream: LLMStream, operation: str) -> str` that accepts only `StreamDone(stop_reason=StopReason.STOP)` with non-whitespace text, rejects `LENGTH`, `ERROR`, `TOOL_USE` (even after text), `INTERRUPTED`, `STEER`, missing `StreamDone`, `StreamError`, and blank/whitespace-only text with `RuntimeError`, and always awaits `stream.aclose()` in `finally` while letting `asyncio.CancelledError` propagate. 検証: `uv run python -c "from kon.core.completion import collect_completed_text; import inspect; assert inspect.iscoroutinefunction(collect_completed_text)"`
- [x] 1.2 Wire `generate_summary()` in `src/kon/core/compaction.py` to `collect_completed_text(stream, "Summary")`, update `_RecordingProvider` in `tests/test_compaction.py` to use `scenario="simple_text"` (emitting `StreamDone(STOP)`), and add fake-stream tests in `tests/conftest.py` and `tests/test_compaction.py` covering successful `STOP` completion, all non-`STOP` stop reasons, missing completion, `StreamError`, blank output, `asyncio.CancelledError` propagation, `stream.aclose()` invocation on every path, and caller protection (auto compaction reports `aborted=True` without appending summary or continuation; manual compaction raises and leaves session entries unchanged). 検証: `uv run python -m pytest tests/test_compaction.py`
- [x] 1.3 Wire `generate_handoff_prompt()` in `src/kon/core/handoff.py` to `(await collect_completed_text(stream, "Handoff")).strip()`, update the existing handoff success fixture in `tests/test_handoff.py` (`test_generate_handoff_prompt_uses_query_and_messages`) to emit `StreamDone(stop_reason=StopReason.STOP)`, and add fake-stream tests in `tests/test_handoff.py` covering successful `STOP` completion (with whitespace stripping), all non-`STOP` stop reasons, missing completion, `StreamError`, blank output, `asyncio.CancelledError` propagation, `stream.aclose()` invocation on every path, and caller protection (failed handoff creates no new session or link entries and leaves the source session active and unchanged). 検証: `uv run python -m pytest tests/test_handoff.py`

## 2. Full-Suite Verification

- [x] 2.1 Run the full repository check suite (format check, lint, typecheck, lock check, and all pytest tests) and confirm zero errors. 検証: `mise run check`

## Workflow follow-up

- Archive the change (`42-stream-completion-safety`) in Stage B2-Int after WI-1 passes review and integration checks.
