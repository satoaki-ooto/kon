# Tasks

## Work Item Plan

- **WI-1, WI-2, WI-3 (parallel)**: Three workstreams run concurrently in separate worktrees from the exact committed B1 specification SHA. WI-1 owns prompt splitting, Anthropic system-block and history cache-breakpoint rendering, the `InstructionMessage` type, and skill ordering; WI-2 owns the shared bounded completion recovery; WI-3 owns prompt construction and the reset lifecycle. File boundaries do not overlap, and WI-2's optional tool defaults plus WI-3's literal Env heading and local join keep each WI independently green.
- **WI-4 (serial, B2-Int)**: Runs after WI-1, WI-2, and WI-3 are integrated. It wires the shared prompt helpers and active tool definitions through `loop.py` and `runtime.py`, switches summary and handoff instructions to `InstructionMessage`, updates cross-cutting assertions, and verifies the complete Issue #40 behavior.

## 1. WI-1 — Prompt splitting, Anthropic cache breakpoints, and skill ordering

Dependencies: B1 specification SHA. Parallel with WI-2 and WI-3.

Exclusive ownership:

- `src/kon/core/system_prompt.py` — new
- `src/kon/core/types.py` — `InstructionMessage` only
- `src/kon/llm/providers/anthropic.py`
- `src/kon/llm/providers/copilot_anthropic.py`
- `src/kon/context/skills.py`
- `tests/llm/test_anthropic_provider.py`
- `tests/llm/test_copilot_anthropic_system.py` — new
- `tests/context/test_skills.py`
- `tests/test_system_prompt_split.py` — new

Do not modify `loop.py` or `runtime.py`.

- [ ] 1.1 Implement `ENV_HEADING`, lossless joining, and last-marker splitting with absent-marker and blank-static fallbacks.
- [ ] 1.2 Implement shared Anthropic system blocks with per-block surrogate sanitization and static-only ephemeral cache control.
- [ ] 1.3 Reuse the helper from Copilot-Anthropic and preserve inherited Azure behavior and existing history caching.
- [ ] 1.4 Sort directory traversal and final skill results deterministically while preserving collision precedence.
- [ ] 1.5 Test round trips, embedded Env headings, legacy strings, missing markers, blank static content, and absent dynamic content.
- [ ] 1.6 Capture actual Anthropic and Copilot-Anthropic request kwargs and assert block order, sanitization, cache placement, and at most three total breakpoints.
- [ ] 1.7 Test shuffled discovery and deterministic duplicate-name resolution. Verify lazy imports remain unaffected.
- [ ] 1.8 Add `InstructionMessage(UserMessage)` in `src/kon/core/types.py`: a request-only final summary/handoff instruction that is never persisted and is handled as a normal user message by every provider and the token estimator.
- [ ] 1.9 In `AnthropicProvider._convert_messages`, when the converted request ends in `InstructionMessage`, mark the instruction and the nearest preceding user-role entry (the previous tail) with the same final-entry cache rendering so the serialized history through that entry matches the previous request; Copilot-Anthropic and Azure inherit, and total breakpoints stay at three or fewer.
- [ ] 1.10 Cover the history-breakpoint scenarios in `tests/llm/test_anthropic_provider.py` by constructing `InstructionMessage` directly: exact serialized prefix through the previous tail after a `STOP` turn, stability across many turns, a dropped empty assistant entry, unchanged normal requests, and the three-breakpoint ceiling.

検証:

```sh
mise run format
mise run test tests/test_system_prompt_split.py tests/llm/test_anthropic_provider.py tests/llm/test_copilot_anthropic_system.py tests/context/test_skills.py tests/test_llm_lazy_imports.py
mise run check
```

## 2. WI-2 — Shared completion recovery

Dependencies: B1 specification SHA. Parallel with WI-1 and WI-3.

Exclusive ownership:

- `src/kon/core/completion.py`
- `src/kon/core/compaction.py` — generation and prompt constants only
- `src/kon/core/handoff.py`
- `tests/test_summary_tool_retry.py` — new

Do not modify `loop.py`, `runtime.py`, `tests/test_handoff.py`, or `tests/test_compaction.py`. Keep appending a plain `UserMessage` for the summary and handoff instruction; WI-4 switches the constructor to `InstructionMessage` after integration.

- [ ] 2.1 Introduce `RetryableCompletionError` for terminal `TOOL_USE`, terminal `STOP` after any tool event (`ToolCallStart`/`ToolCallDelta`, an effective `TOOL_USE`), and blank terminal `STOP` only.
- [ ] 2.2 Implement `generate_completed_text` with one tool-free fallback, unchanged request inputs, and no tool-choice override.
- [ ] 2.3 Delegate summary and handoff generation to the shared helper with optional `tools=None` defaults.
- [ ] 2.4 Add unconditional plain-text-only and no-tool-call instructions to all three generation prompts.
- [ ] 2.5 Parameterize summary and handoff tests over successful first attempts, tool use with and without preamble, tool events followed by `STOP` (start and orphan delta), blank `STOP`, successful fallback, failed fallback, and empty or absent tools.
- [ ] 2.6 Cover nonretryable terminal reasons (including tool events followed by a non-`STOP` reason), `StreamError`, missing completion, and cancellation.
- [ ] 2.7 Use `NonSelfClosingStream` and recorded call ordering to prove first-stream closure precedes retry, both streams close, and cleanup preserves original failures.
- [ ] 2.8 Assert rejected preamble text is discarded, successful text formatting remains compatible, and no generation attempt executes tools.
- [ ] 2.9 For both summary and handoff: text then `ToolCallStart` then `StreamDone(STOP)` retries once without tools with the first stream closed before the second request; an orphan `ToolCallDelta` followed by `STOP` retries; `tools` `None`/`[]` with a tool event and `STOP` makes exactly one call then raises `RuntimeError`; a retry containing a tool event and `STOP` raises `RuntimeError` with both streams closed.

検証:

```sh
mise run format
mise run test tests/test_summary_tool_retry.py tests/test_compaction.py tests/test_compaction_preparation.py tests/test_handoff.py
mise run check
```

## 3. WI-3 — Prompt construction and reset lifecycle

Dependencies: B1 specification SHA. Parallel with WI-1 and WI-2.

Exclusive ownership:

- `src/kon/loop.py` — prompt builder and agent context application
- `src/kon/runtime.py` — session creation and reset lifecycle, handoff destination/switch portion
- `src/kon/ui/commands/sessions.py`
- `tests/test_system_prompt.py`
- `tests/test_system_prompt_git_context.py`
- `tests/test_system_prompt_lifecycle.py` — new
- `tests/test_handoff.py` — fake-agent context application stub and `/clear` slash-command sync coverage only
- `tests/test_session_continuity.py` — lifecycle assertions only

Do not modify `core/*`, `llm/*`, or `context/skills.py`. Use a literal `"# Env"` and local deterministic join until WI-4.

- [ ] 3.1 Build static content followed by Env, day-precision date, working directory, and optional Git context.
- [ ] 3.2 Replace `Agent.reload_context()` with `Agent.apply_context(context, system_prompt)`.
- [ ] 3.3 Extend `create_session(system_prompt=None)` while preserving its existing fresh-build fallback.
- [ ] 3.4 Implement one context load and prompt build for `/new` and `/clear`, updating runtime context and the active agent consistently.
- [ ] 3.5 Generate handoff using the source prompt, then prepare the destination context and prompt once. Apply them only after both saves succeed.
- [ ] 3.6 Remove redundant runtime and UI reload paths while preserving resource synchronization.
- [ ] 3.7 Test changed `AGENTS.md` and Git state through `/new`, `/clear`, and `/handoff`, including exact context-load and prompt-build counts.
- [ ] 3.8 Verify runtime context, agent prompt, persisted header, and subsequent resume agree. Cover generation failure and each handoff persistence failure.
- [ ] 3.9 Verify the date matches `^Current date: \w+, \d{4}-\d{2}-\d{2}$`, minute changes do not change the prompt, and Git context follows Env only when applicable.
- [ ] 3.10 In `_clear_conversation`, call `self._sync_slash_commands()` after `self._runtime.new_session()` when `self._runtime.agent is not None`; keep `/clear` limited to slash-command re-sync.
- [ ] 3.11 In `tests/test_handoff.py`, test that a skill with `register_cmd: true` added after startup appears in the input box's command list after `/clear`, reusing the existing UI fakes.

検証:

```sh
mise run format
mise run test tests/test_system_prompt.py tests/test_system_prompt_git_context.py tests/test_system_prompt_lifecycle.py tests/test_handoff.py tests/test_session_continuity.py tests/test_cli_provider_resolution.py
mise run check
```

## 4. WI-4 — Serial integration and acceptance verification

Dependencies: WI-1, WI-2, and WI-3 completed and integrated. Runs in B2-Int.

Integration ownership:

- `src/kon/loop.py`
- `src/kon/runtime.py`
- `src/kon/core/compaction.py` — instruction constructor only
- `src/kon/core/handoff.py` — instruction constructor only
- `tests/test_handoff.py`
- `tests/test_context_window_override.py`
- `tests/test_session_continuity.py`
- `tests/test_compaction.py` — the seven `tools` assertions, their comment, and the ten instruction-message assertions only
- `tests/llm/test_prefix_payload.py` — new
- Cross-WI offline integration coverage

- [ ] 4.1 Replace WI-3's temporary literal heading and local join with WI-1's `ENV_HEADING` and `join_system_prompt`.
- [ ] 4.2 Compute tool definitions once per automatic compaction, manual compaction, and handoff. Pass the same definitions to budgeting and WI-2 generation.
- [ ] 4.3 Preserve all existing provider defaults without introducing summary-specific tool-choice overrides.
- [ ] 4.4 Update recording-provider assertions to expect active definitions where configured. Retain `None` assertions for genuinely tool-free calls and fallbacks.
- [ ] 4.5 Update continuity request classification to identify summaries and handoff by their final instructions independently of tool presence.
- [ ] 4.6 Verify initial and iterative compaction, no-retention and retained-prefix requests, complete handoff views, calibrated output limits, and unchanged retention boundaries.
- [ ] 4.7 Verify fallback failure leaves automatic compaction aborted, manual compaction unsuccessful, and handoff source history, links, active prompt, and context unchanged.
- [ ] 4.8 Exercise the real prompt builder through both Anthropic payload paths. Assert date and Git content occur exclusively in the dynamic block for newly generated prompts.
- [ ] 4.9 Reproduce Issue #40 offline with active tools and changed project instructions. Confirm first-call tool definitions and synchronized header and agent prompts.
- [ ] 4.10 Switch the summary and handoff instruction constructors in `src/kon/core/compaction.py` and `src/kon/core/handoff.py` from `UserMessage` to `InstructionMessage`.
- [ ] 4.11 Update the 23 request assertions that expect the final instruction as `UserMessage` to expect `InstructionMessage`: ten in `tests/test_compaction.py` (lines 1000, 1053, 2416, 2448, 2456, 2576, 2774, 3337, 3534, 3592), six in `tests/test_context_window_override.py` (lines 153, 191, 238, 327, 401, 443), three in `tests/test_session_continuity.py` (lines 453, 512, 611), and four in `tests/test_handoff.py` (lines 563, 594, 792, 1067).
- [ ] 4.12 Add `tests/llm/test_prefix_payload.py` end-to-end coverage proving instruction requests mark the instruction and the previous tail so the serialized history through that entry matches the previous request.
- [ ] 4.13 Run complete regression checks and strict OpenSpec validation. Record completed task checkboxes only during integration.
- [ ] 4.14 Update only the seven `kwargs["tools"] is None` assertions (currently at lines 2578, 2651, 2722, 2807, 3339, 3537, 3604) and the stale budgeting comment (~2533-2536) in `tests/test_compaction.py`: expect the active `tool_defs` where tools are configured and keep `None` for genuinely tool-free calls.

検証:

```sh
mise run format
mise run test tests/test_summary_tool_retry.py tests/test_system_prompt_split.py tests/test_system_prompt_lifecycle.py tests/test_compaction.py tests/test_compaction_preparation.py tests/test_handoff.py tests/test_context_window_override.py tests/test_session_continuity.py tests/llm/test_anthropic_provider.py tests/llm/test_copilot_anthropic_system.py tests/llm/test_prefix_payload.py
mise run check
openspec validate 40-prompt-prefix-cache --strict
```

## Workflow follow-up

- Archive the change (`40-prompt-prefix-cache`) in Stage B2-Int after WI-4 passes review and integration checks.
