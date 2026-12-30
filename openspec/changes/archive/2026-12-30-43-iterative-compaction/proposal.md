# Proposal

## Why

Currently, both automatic compaction (`Agent._check_compaction()`) and manual compaction (`ConversationRuntime.compact_now()`) send `Session.all_messages` (the uncompacted raw history) with the single initial summarization prompt on every compaction. On a second or subsequent compaction in the same session, resending discarded raw messages causes the summary request to grow without bound and exceed the model context window (API 400 errors), while failing to build iteratively on the prior summary. This change switches both compaction entry points to summarize the current compacted view (`Session.messages`) iteratively (Issue #43, Part of #39 Phase 1 · Step 1/4 · A2, following #42).

## What Changes

- Switch both automatic compaction (`Agent._check_compaction()` in `src/kon/loop.py`) and manual compaction (`ConversationRuntime.compact_now()` in `src/kon/runtime.py`) from `Session.all_messages` to the current compacted view (`Session.messages`).
- Introduce a shared compaction input and prompt selection helper in `src/kon/core/compaction.py` used by both callers so automatic and manual compaction always select the same messages and prompt.
- Detect whether a previous compaction exists on the active session branch (`Session.active_entries`) via a `Session.has_compaction` helper:
  - First compaction on the active branch uses the initial `SUMMARIZATION_PROMPT`.
  - Subsequent compactions on the active branch include the latest synthetic summary pair once (from `Session.messages`) plus subsequent messages, and use an update prompt (`UPDATE_SUMMARIZATION_PROMPT`) asking the model to merge and update the prior summary.
- Keep `Session.all_messages` unchanged so full conversation history remains available for UI rendering after repeated compactions.
- Preserve existing keep-nothing compaction behavior (`first_kept_entry_id=session.leaf_id or ""`), `pause` / `continue` overflow modes, stream/error failure handling (from #42), and the small-window compaction loop guard (`did_compact`).
- Add comprehensive tests in `tests/test_compaction.py` and `tests/test_context_window_override.py` that record the actual provider input across 1st, 2nd, and 3rd compactions (automatic, manual, and mixed), prove discarded raw text is excluded while full UI history remains available, and verify active-branch detection, keep-nothing, `pause`/`continue`, failure handling, and the small-window loop guard.

### Out of Scope

- Compaction output budget calculation changes (`summary_max_tokens` / input token estimation changes — tracked in #46).
- `/handoff` input switching or output budget changes (separate issue).
- Recent-turn retention (`keep_recent_tokens`, cut-point search — tracked in #53).
- Session schema v2 (`CURRENT_VERSION = 2`, `kept_from_entry_id` — separate issue).
- Prompt Prefix Cache stabilization (`tools` preservation, `tools=None` retry, static/dynamic system prompt split — tracked in Phase 2 #40).

## Capabilities

### New Capabilities
- `session-compaction`: Iterative summarization of the active branch's compacted view (`Session.messages`) across automatic and manual compactions, with initial vs. update prompt selection, discarded raw message exclusion, full UI history preservation (`Session.all_messages`), keep-nothing persistence, `pause`/`continue` overflow handling, failure isolation, and small-window loop protection.

### Modified Capabilities
<!-- None: `stream-completion` requirements are unchanged. -->

## Impact

- **Core modules**:
  - `src/kon/session.py`: add `Session.has_compaction` property inspecting `self.active_entries` for a prior `CompactionEntry`; leave `Session.messages` and `Session.all_messages` semantics intact.
  - `src/kon/core/compaction.py`: add `UPDATE_SUMMARIZATION_PROMPT`, `CompactionInput`, and shared `prepare_compaction_input(session)` helper; extend `generate_summary()` with an optional keyword-only `prompt: str | None = None` parameter defaulting to `SUMMARIZATION_PROMPT`.
- **Callers**:
  - `src/kon/loop.py` (`Agent._check_compaction`): use `prepare_compaction_input(self.session)` and pass `compaction_input.messages` and `prompt=compaction_input.prompt` to `generate_summary()`.
  - `src/kon/runtime.py` (`ConversationRuntime.compact_now`): use `prepare_compaction_input(self.session)` and pass `compaction_input.messages` and `prompt=compaction_input.prompt` to `generate_summary()`.
- **Tests**:
  - `tests/test_compaction.py`: add provider-recording tests for 1st/2nd/3rd automatic, manual, and mixed compactions, discarded raw text exclusion, `Session.all_messages` UI history preservation, active-branch detection across tree navigation, keep-nothing, `pause`/`continue`, and iterative failure handling.
  - `tests/test_context_window_override.py`: verify the small-window loop guard and iterative compaction behavior remain intact.
