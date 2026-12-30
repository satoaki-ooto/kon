# Design

## Context

See `proposal.md` for motivation and scope (Issue #43, Part of #39 Phase 1 · Step 1/4 · A2).

Current state in the codebase (at HEAD `a0d1780`):
- `src/kon/session.py`:
  - `Session.active_entries` walks `parent_id` from `self._leaf_id` to build the active branch.
  - `Session.messages` searches `reversed(self.active_entries)` for the latest `CompactionEntry`. When none exists, it returns all `MessageEntry` messages on the active branch. When one exists, it returns `[UserMessage("What did we do so far?"), AssistantMessage([TextContent(last_compaction.summary)], stop_reason=StopReason.STOP), *messages_after_last_compaction]`.
  - `Session.all_messages` returns all `MessageEntry` messages on `self.active_entries` regardless of compaction (used for UI rendering).
- `src/kon/core/compaction.py`:
  - Defines `SUMMARIZATION_PROMPT` and `async def generate_summary(messages, provider, system_prompt=None, max_tokens=None) -> str`.
  - `generate_summary()` always appends `UserMessage(content=SUMMARIZATION_PROMPT)` to `messages` and delegates stream validation/cleanup to `collect_completed_text(stream, "Summary")` (from #42).
- `src/kon/loop.py` (`Agent._check_compaction`):
  - Currently passes `self.session.all_messages` to `generate_summary()`.
  - Persists keep-nothing `CompactionEntry` (`first_kept_entry_id=self.session.leaf_id or ""`), handles `on_overflow == "continue"` / `"pause"`, catches `Exception` to emit `CompactionEndEvent(aborted=True, ...)`, and participates in `Agent.run`'s `did_compact` small-window loop guard.
- `src/kon/runtime.py` (`ConversationRuntime.compact_now`):
  - Currently passes `self.session.all_messages` to `generate_summary()`.
  - Persists keep-nothing `CompactionEntry` (`first_kept_entry_id=self.session.leaf_id or ""`) and lets `RuntimeError` propagate before mutating the session.
- Existing tests (`tests/test_compaction.py` and `tests/test_context_window_override.py`) monkeypatch `kon.loop.generate_summary` and `kon.runtime.generate_summary` directly.

## Goals / Non-Goals

**Goals:**
- Switch both `Agent._check_compaction()` and `ConversationRuntime.compact_now()` to summarize `Session.messages` (the current compacted view) instead of `Session.all_messages`.
- Share a single input and prompt selection contract between both callers so automatic and manual compaction behave identically.
- Detect whether a previous compaction exists from the active branch (`Session.active_entries`), not from `Session._entries`, so tree navigation onto an uncompacted branch behaves correctly.
- Preserve `Session.all_messages`, keep-nothing persistence, `pause`/`continue` overflow modes, failure handling, `did_compact` loop guard, and existing `generate_summary` caller/monkeypatch compatibility.

**Non-Goals:**
- Changing `summary_max_tokens()` or input token estimation (tracked in #46).
- Changing `/handoff` input or output budgeting (separate issue).
- Adding `keep_recent_tokens` or `UserMessage` cut-point search (tracked in #53).
- Introducing session schema v2 or `kept_from_entry_id` (separate issue).
- Passing `tools` or adding `tools=None` fallback retry (Phase 2 #40).

## Inherited decisions

From `docs/design/2026-12-29_designdocs-compaction-and-prefix-cache.md`:
- **Iterative summarization over the compacted view**: Compaction must summarize the current compacted view rather than `all_messages`, and when a prior compaction summary is present, it must use an update prompt that instructs the model to merge and update the previous summary with subsequent messages.
- **Strict stream completion and cleanup**: `generate_summary()` continues to rely on `collect_completed_text(stream, "Summary")` (established in #42) so only `StreamDone(StopReason.STOP)` with non-whitespace text is accepted and streams are always closed in `finally`.
- **Staged Phase 1 rollout**: Issue #43 delivers iterative compaction over the current keep-nothing `Session.messages` view first, keeping output budget estimation (#46), retention (#53), handoff, and schema v2 cleanly isolated in their own issues.

## Decisions

### 1. Active-branch previous compaction detection on `Session`
Add a read-only property on `Session` in `src/kon/session.py`:

```python
@property
def has_compaction(self) -> bool:
    return any(isinstance(entry, CompactionEntry) for entry in self.active_entries)
```

**Rationale:**
- `Session` already owns `CompactionEntry`, `active_entries`, and `messages`; placing `has_compaction` right next to `messages` keeps `CompactionEntry` inspection encapsulated inside `src/kon/session.py`.
- Inspecting `self.active_entries` (rather than `self._entries`) guarantees branch-awareness: if a user navigates the session tree to an ancestor before a compaction (or a sibling branch without compaction), `has_compaction` returns `False` and matches `Session.messages` (which also inspects `self.active_entries`).
- Avoids a runtime import of `kon.session` from `kon.core.compaction`, preserving clean layering (`kon.core` does not depend on `kon.session` at runtime).

**Alternatives considered:**
- *Inferring prior compaction by checking `messages[0].content == "What did we do so far?"`*: Fragile — a real user could type that exact sentence in an uncompacted conversation and falsely trigger the update prompt.
- *Inspecting `session._entries`*: Wrong under tree navigation when a `CompactionEntry` exists only on an inactive branch.

### 2. Shared input and prompt selection contract in `src/kon/core/compaction.py`
Introduce `UPDATE_SUMMARIZATION_PROMPT`, `CompactionInput`, and `prepare_compaction_input()` in `src/kon/core/compaction.py`:

```python
UPDATE_SUMMARIZATION_PROMPT = """..."""


@dataclass(frozen=True)
class CompactionInput:
    messages: list[Message]
    prompt: str
    is_update: bool


class _CompactionSession(Protocol):
    @property
    def messages(self) -> list[Message]: ...

    @property
    def has_compaction(self) -> bool: ...


def prepare_compaction_input(session: _CompactionSession) -> CompactionInput:
    is_update = session.has_compaction
    prompt = UPDATE_SUMMARIZATION_PROMPT if is_update else SUMMARIZATION_PROMPT
    return CompactionInput(messages=session.messages, prompt=prompt, is_update=is_update)
```

And extend `generate_summary()` with a backward-compatible keyword-only `prompt` parameter:

```python
async def generate_summary(
    messages: list[Message],
    provider: BaseProvider,
    system_prompt: str | None = None,
    max_tokens: int | None = None,
    *,
    prompt: str | None = None,
) -> str:
    summary_prompt = prompt if prompt is not None else SUMMARIZATION_PROMPT
    summary_messages: list[Message] = [*messages, UserMessage(content=summary_prompt)]
    stream = await provider.stream(
        summary_messages, system_prompt=system_prompt, tools=None, max_tokens=max_tokens
    )
    return await collect_completed_text(stream, "Summary")
```

**Update prompt contract (`UPDATE_SUMMARIZATION_PROMPT`):**
- Explicitly informs the model that the conversation above begins with an earlier summary pair followed by subsequent messages.
- Instructs the model to update and integrate the previous summary with the new progress, discoveries, accomplished work, remaining steps, and relevant files/directories—preserving still-relevant earlier context while removing obsolete details—using the same structured template (`## Goal`, `## Instructions`, `## Discoveries`, `## Accomplished`, `## Relevant files / directories`).

**Caller wiring:**
- `Agent._check_compaction()` in `src/kon/loop.py`:
  ```python
  compaction_input = prepare_compaction_input(self.session)
  summary = await generate_summary(
      compaction_input.messages,
      self.provider,
      system_prompt,
      max_tokens=summary_max_tokens(
          context_window, tokens_before, self.provider.config.max_tokens
      ),
      prompt=compaction_input.prompt,
  )
  ```
- `ConversationRuntime.compact_now()` in `src/kon/runtime.py`:
  ```python
  compaction_input = prepare_compaction_input(self.session)
  summary = await generate_summary(
      compaction_input.messages,
      self.provider,
      system_prompt=self.agent.system_prompt,
      max_tokens=summary_max_tokens(
          context_window, tokens_before, self.provider.config.max_tokens
      ),
      prompt=compaction_input.prompt,
  )
  ```

**Rationale:**
- Both automatic and manual compaction go through the exact same `prepare_compaction_input(session)` function, guaranteeing identical message and prompt selection.
- Using a structural `_CompactionSession` `Protocol` keeps `src/kon/core/compaction.py` decoupled from `src/kon/session.py` while remaining strictly type-checked by `ty`.
- Keeping `generate_summary()` as the direct call in both `kon.loop` and `kon.runtime` preserves all existing test monkeypatches (`kon.loop.generate_summary`, `kon.runtime.generate_summary`) and default-argument callers (`generate_summary(messages, provider)`).
- Future Issue #53 (retention) can evolve `prepare_compaction_input()` cleanly to slice messages before the cut point without changing the caller structure.

**Alternatives considered:**
- *Passing `session` directly into `generate_summary()`*: Would break existing unit tests that call `generate_summary(messages, provider)` directly with message lists and tests that monkeypatch `generate_summary`.
- *Duplicating `session.messages` and `UPDATE_SUMMARIZATION_PROMPT if session.has_compaction else SUMMARIZATION_PROMPT` in both `loop.py` and `runtime.py`*: Violates Issue #43's requirement to share input and prompt selection and risks drift.

### 3. Test verification strategy
- Extend or add a recording provider in `tests/test_compaction.py` that captures the full `messages` list (and `max_tokens`) passed to `provider.stream()` on every call, while returning distinct summaries (e.g., `"Summary 1"`, `"Summary 2"`, `"Summary 3"`) with `StreamDone(stop_reason=StopReason.STOP)`.
- Verify across 1st, 2nd, and 3rd compactions (automatic, manual, and mixed automatic/manual):
  - 1st compaction sends initial raw messages + `SUMMARIZATION_PROMPT` (and no `"What did we do so far?"`).
  - 2nd compaction sends `[UserMessage("What did we do so far?"), AssistantMessage("Summary 1"), *post_1_messages, UserMessage(UPDATE_SUMMARIZATION_PROMPT)]`, with unique markers from pre-compaction-1 raw messages completely absent.
  - 3rd compaction sends `[UserMessage("What did we do so far?"), AssistantMessage("Summary 2"), *post_2_messages, UserMessage(UPDATE_SUMMARIZATION_PROMPT)]`, with pre-compaction-1 raw markers, pre-compaction-2 raw markers, and `"Summary 1"` all absent.
  - `session.all_messages` still contains all raw messages from before compaction 1, between compactions 1 and 2, and after compaction 2.
- Verify active-branch detection when navigating via `session.move_to(...)` to an entry before a prior compaction.
- Verify keep-nothing behavior, `pause` vs `continue` overflow modes (including in `Agent.run`), iterative failure handling (auto aborts and manual raises without mutating the prior compacted state), and small-window loop guard in `tests/test_context_window_override.py`.

## Risks / Trade-offs

- **[Risk] `tokens_before` still comes from the latest assistant `usage` rather than re-estimating the compacted input** → Mitigation: Expected for Issue #43; `Session.messages` is already what the latest assistant turn sent (so `usage` reflects the compacted view), and estimated request-input clamping is explicitly scoped to Issue #46.
- **[Risk] Compaction immediately after another compaction (zero new messages between compactions)** → Mitigation: `Session.messages` returns `[UserMessage("What did we do so far?"), AssistantMessage(latest_summary)]` and `has_compaction` is `True`, so `prepare_compaction_input()` still produces a valid message list with the latest summary pair once + `UPDATE_SUMMARIZATION_PROMPT` without resending discarded raw messages.
- **[Risk] `ty` typecheck sensitivity around `Protocol` vs `Session`** → Mitigation: `Session.messages` returns `list[Message]` and `Session.has_compaction` returns `bool`, matching `_CompactionSession` structurally; verified via `mise run check` (`ty`).

## Escalation

None open. No revisit trigger from `docs/design/2026-12-29_designdocs-compaction-and-prefix-cache.md` is hit by this change.
