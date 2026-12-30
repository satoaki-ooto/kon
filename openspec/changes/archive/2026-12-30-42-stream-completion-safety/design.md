# Design

## Context

See `proposal.md` for motivation and scope (Issue #42, Part of #39 Phase 1 Step 1/4).

Current state in the codebase:
- `src/kon/core/compaction.py`: `generate_summary()` already wraps stream iteration in `try ... finally: await stream.aclose()` and raises `RuntimeError` on `StreamError`, but ignores `StreamDone.stop_reason` and accepts empty/whitespace-only or truncated outputs.
- `src/kon/core/handoff.py`: `generate_handoff_prompt()` iterates `TextPart` only, does not check `StreamError` or `StreamDone`, and does not close the stream in `finally`.
- `src/kon/loop.py` (`Agent._check_compaction`): awaits `generate_summary()` inside `try ... except Exception as e:` before appending `CompactionEntry` or the continuation `UserMessage`, yielding `CompactionEndEvent(tokens_before=..., aborted=True, reason=format_error(e))` on failure.
- `src/kon/runtime.py`: `compact_now()` awaits `generate_summary()` before calling `session.append_compaction()`, and `create_handoff()` awaits `generate_handoff_prompt()` before calling `create_session()` or appending `handoff_backlink` / `handoff_forward_link`.
- `tests/test_compaction.py`: `_RecordingProvider` inherits `MockProvider` with the default `scenario="default"`, which terminates with `StreamDone(stop_reason=StopReason.TOOL_USE)`.
- `tests/test_handoff.py`: `test_generate_handoff_prompt_uses_query_and_messages` uses a fake stream that yields only `TextPart` without `StreamDone(stop_reason=StopReason.STOP)`.

## Goals / Non-Goals

**Goals:**
- Share one stream-collection, completion-validation, and cleanup implementation between `generate_summary()` and `generate_handoff_prompt()`.
- Reject all incomplete, errored, non-`STOP`, missing-completion, and whitespace-only responses consistently with `RuntimeError`.
- Guarantee `await stream.aclose()` in `finally` across all exit paths while preserving `asyncio.CancelledError` propagation.
- Verify caller failure behavior (automatic compaction, manual compaction, handoff) and stream lifecycle with deterministic fake-stream tests.

**Non-Goals:**
- Changing compaction/handoff input message selection, token budget calculation, or session schema (later Phase 1 steps in #39).
- Passing `tools` to compaction/handoff streams or adding `tools=None` retry fallback (Phase 2 in #40).
- Altering public signatures of `generate_summary()`, `generate_handoff_prompt()`, `Agent._check_compaction()`, `ConversationRuntime.compact_now()`, or `ConversationRuntime.create_handoff()`.

## Decisions

### 1. Shared helper in `src/kon/core/completion.py`
Introduce `async def collect_completed_text(stream: LLMStream, operation: str) -> str` in `src/kon/core/completion.py`.

**Contract:**
- Wraps `async for part in stream:` in `try: ... finally: await stream.aclose()`.
- On `StreamError`: raises `RuntimeError(f"{operation} generation failed: {part.error}")`.
- On `TextPart`: appends `part.text` to an accumulator list.
- On `StreamDone`:
  - If `part.stop_reason != StopReason.STOP`: raises `RuntimeError(f"{operation} generation failed: {part.stop_reason}")`.
  - Joins accumulated text parts; if `not text.strip()`: raises `RuntimeError(f"{operation} generation failed: empty response")`.
  - Returns `text` immediately (early exit still triggers `finally: await stream.aclose()`).
- If the async iterator completes without yielding `StreamDone`: raises `RuntimeError(f"{operation} generation failed: stream ended without completion")`.
- Non-text parts (`ThinkPart`, `ToolCallStart`, `ToolCallDelta`) are ignored during collection; tool calls are rejected when `StreamDone(stop_reason=StopReason.TOOL_USE)` arrives or when completion is missing.
- Does not catch `asyncio.CancelledError` (or other `BaseException`s), so `finally` closes the stream and `CancelledError` propagates unmodified.

**Callers:**
- `generate_summary()` delegates via `return await collect_completed_text(stream, "Summary")` (preserving raw text return).
- `generate_handoff_prompt()` delegates via `return (await collect_completed_text(stream, "Handoff")).strip()` (preserving stripped return).

**Alternatives considered:**
- *Import helper from `compaction.py` into `handoff.py`*: Creates an unnecessary dependency from handoff onto compaction.
- *Duplicate logic in both modules*: Risks drift in error handling, cleanup, and future Phase 2 extensions.

### 2. Preserve existing caller architecture and verify via tests
Inspection of `src/kon/loop.py` and `src/kon/runtime.py` confirms that all three callers already await the generator before mutating session state:
- `Agent._check_compaction` catches `Exception`, yields `CompactionEndEvent(aborted=True, ...)`, and skips both `append_compaction()` and continuation message injection.
- `ConversationRuntime.compact_now` raises before `append_compaction()`.
- `ConversationRuntime.create_handoff` raises before `create_session()` and link entry appends.

No production changes to callers are required; instead, dedicated tests verify these invariants against fake incomplete streams.

### 3. Test fixture alignment
- Update `test_generate_handoff_prompt_uses_query_and_messages` in `tests/test_handoff.py` to yield `StreamDone(stop_reason=StopReason.STOP)`.
- Update `_RecordingProvider` in `tests/test_compaction.py` to initialize `MockProvider` with `scenario="simple_text"` (which emits `StreamDone(stop_reason=StopReason.STOP)`) and assert `not events[-1].aborted` in `test_auto_compaction_clamps_summary_max_tokens`, since `scenario="default"` emits `StopReason.TOOL_USE` and would otherwise fail both `test_manual_compaction_clamps_summary_max_tokens_with_default_context_window` (`tests/test_compaction.py:458`) and `test_auto_compaction_clamps_summary_max_tokens`.
- Add reusable fake-stream / incomplete-response fixtures (in `tests/conftest.py` or per test module) to cover every non-`STOP` `StopReason`, missing `StreamDone`, `StreamError`, empty/whitespace text, cancellation (`asyncio.CancelledError`), and `stream.aclose()` verification for both generators.

## Risks / Trade-offs

- **[Risk] Existing tests using `MockProvider(scenario="default")` for compaction fail once `TOOL_USE` is rejected** → Mitigation: Update `_RecordingProvider` in `tests/test_compaction.py` to use `scenario="simple_text"` and verify with `mise run check`.
- **[Risk] Any provider implementation that omits `StreamDone(STOP)` on normal completion would fail compaction/handoff** → Mitigation: This is the intended safety invariant per the Phase 1 design doc; failing safely protects session history rather than silently persisting truncated output.
- **[Risk] Repeated `stream.aclose()` calls on exhaustion or cancellation** → Mitigation: `LLMStream.__anext__` self-calls `await self.aclose()` on `StopAsyncIteration` and `BaseException`, so missing-completion and iterator-raised `CancelledError` paths invoke `aclose()` twice when `collect_completed_text` also awaits `stream.aclose()` in `finally`. `LLMStream.aclose()` is idempotent (`if self._closed: return`), so tests should verify that the stream is closed (`aclose` awaited at least once / closed state) rather than asserting strictly one call on real `LLMStream` instances.
