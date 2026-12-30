# Proposal

## Why

Currently, `generate_summary()` accepts any streamed text regardless of `StreamDone.stop_reason` (including `LENGTH`, `TOOL_USE`, `ERROR`, missing `StreamDone`, or blank text), and `generate_handoff_prompt()` neither validates completion, handles `StreamError`, nor closes its stream in `finally`. If a model emits partial output or a stream terminates abnormally, compaction can overwrite session context with a truncated or empty summary, and handoff can create a broken session with links or leak an open provider stream. This change establishes stream completion safety for both paths (Issue #42, Part of #39 Phase 1 Step 1/4) before subsequent iterative compaction and retention changes build on them.

## What Changes

- Introduce a shared stream text-collection and completion-validation contract used by both `generate_summary()` (`src/kon/core/compaction.py`) and `generate_handoff_prompt()` (`src/kon/core/handoff.py`).
- Accept a response only when the stream terminates with `StreamDone(stop_reason=StopReason.STOP)` and the accumulated text is non-whitespace; raise `RuntimeError` on `StreamError`, any non-`STOP` `StopReason` (`LENGTH`, `ERROR`, `TOOL_USE`, `INTERRUPTED`, `STEER`, even after emitting text), stream exhaustion without `StreamDone`, or whitespace-only/empty text.
- Guarantee every opened `LLMStream` is closed via `await stream.aclose()` in a `finally` block across success, error, early exit, and cancellation paths, while letting `asyncio.CancelledError` propagate unmodified.
- Verify caller failure behavior so that automatic compaction (`Agent._check_compaction`) reports `CompactionEndEvent(aborted=True)` without appending a summary or continuation message, manual compaction (`ConversationRuntime.compact_now`) raises and leaves session history intact, and handoff (`ConversationRuntime.create_handoff`) raises without creating links or a new session.
- Add fake-stream unit and caller-protection tests in `tests/test_compaction.py` and `tests/test_handoff.py`, and update existing test fixtures that expect successful completion (including the handoff success fixture and `_RecordingProvider` in compaction tests) to emit `StreamDone(stop_reason=StopReason.STOP)`.

### Out of Scope

- Input message selection (e.g., compressed view vs. `all_messages`), token budget calculations, and session schema formats remain unchanged (covered by later Phase 1 steps under #39).
- Passing `tools` and retrying with `tools=None` on `TOOL_USE` / empty `STOP` responses belongs to Phase 2 (#40).

## Capabilities

### New Capabilities
- `stream-completion`: Strict completion validation (`StreamDone(STOP)` with non-whitespace text) and guaranteed stream cleanup (`finally: await stream.aclose()`) for non-interactive LLM text generation (compaction summarization and handoff prompt generation), preserving caller session integrity on failure.

### Modified Capabilities
<!-- None: no existing specs in openspec/specs/. -->

## Impact

- **Core modules**:
  - `src/kon/core/completion.py` (new): shared `collect_completed_text(stream, operation)` helper.
  - `src/kon/core/compaction.py`: `generate_summary()` delegates stream consumption, validation, and cleanup to the shared helper.
  - `src/kon/core/handoff.py`: `generate_handoff_prompt()` delegates stream consumption, validation, and cleanup to the shared helper and strips leading/trailing whitespace on the validated result.
- **Callers (verified, no signature changes expected)**:
  - `src/kon/loop.py` (`Agent._check_compaction`): catches `Exception` from `generate_summary()` and yields `CompactionEndEvent(aborted=True)` without mutating `session`.
  - `src/kon/runtime.py` (`ConversationRuntime.compact_now`, `ConversationRuntime.create_handoff`): propagates `RuntimeError` before mutating `session` or creating a new session/links.
- **Tests**:
  - `tests/conftest.py` (optional shared fake-stream / incomplete-response fixtures), `tests/test_compaction.py`, `tests/test_handoff.py`.
