# Design

## Context

Issue #40 implements Phase 2 of `docs/design/2026-12-29_designdocs-compaction-and-prefix-cache.md` on the Phase 1 contracts present at `8ca68ca`.

Compaction and handoff already budget active tool definitions but discard them during generation. Reset operations can independently build or retain different system prompts for the session header and agent. Anthropic-compatible providers currently cache the entire system prompt, including volatile environment content.

## Goals / Non-Goals

**Goals**

- Preserve the active request prefix during automatic and manual compaction and handoff.
- Recover once from tool-use or blank completion without accepting incomplete output.
- Generate one synchronized system prompt per reset.
- Preserve deterministic static content across environment changes.
- Maintain existing session compatibility, retention, calibration, and persistence guarantees.

**Non-Goals**

- Background warming, keepalive requests, TTL settings, or cache-key configuration.
- Additional providers or changes to provider-default tool selection.
- Session schema changes or structured provider prompt signatures.
- Changes to retention selection, compaction policy, or concurrent reset semantics.

## Decisions

### D1. Share bounded completion recovery

Introduce `RetryableCompletionError(RuntimeError)` in `src/kon/core/completion.py`.

`collect_completed_text` raises this subclass exclusively for terminal `TOOL_USE` — including preamble text and effective `TOOL_USE` (a `ToolCallStart` or `ToolCallDelta` event followed by terminal `STOP`, matching the main loop's pending-call promotion in `turn.py`) — and terminal `STOP` with empty or whitespace-only text. Existing rejection behavior remains for other failures.

Introduce the shared generation entry point:

```python
async def generate_completed_text(
    provider,
    messages,
    *,
    operation: str,
    system_prompt: str | None,
    tools: list[ToolDefinition] | None,
    max_tokens: int | None,
) -> str: ...
```

The first attempt sends `tools` or `None`. Only `RetryableCompletionError` from a tool-enabled first attempt permits one additional request with `tools=None`.

The retry preserves messages, system prompt, and `max_tokens`. Discard all first-attempt output. Never execute requested tools.

| Outcome | Behavior |
| :--- | :--- |
| `STOP` with non-whitespace text | Accept |
| `TOOL_USE` or effective `TOOL_USE`, or blank `STOP`, active tools | Close first stream and retry once |
| `TOOL_USE` or effective `TOOL_USE`, or blank `STOP`, no tools | Raise immediately |
| `LENGTH`, `ERROR`, `INTERRUPTED`, `STEER`, `StreamError`, missing completion | Raise without retry |
| Cancellation | Close and propagate |
| Invalid retry | Raise without another request |

Retain `collect_completed_text` cleanup in `finally`, guaranteeing that the first `aclose()` finishes before the second `provider.stream()` call. Cleanup errors must not obscure an existing failure or cancellation.

`generate_summary` and `generate_handoff_prompt` accept optional `tools: list[ToolDefinition] | None = None` and delegate to the shared helper. Preserve existing summary concatenation and handoff trimming behavior.

Both append the final instruction as an `InstructionMessage`, a `UserMessage` subclass added in `src/kon/core/types.py`. It is used only for the final summary or handoff instruction in a request, is never persisted to the session, and is handled as a normal user message by every provider and the token estimator; only Anthropic-family conversion marks it for caching (D5).

Include plain-text-only and no-tool-call instructions unconditionally in `SUMMARIZATION_PROMPT`, `UPDATE_SUMMARIZATION_PROMPT`, and `HANDOFF_PROMPT_TEMPLATE`, keeping rendered instructions consistent with budget calculations.

### D2. Preserve active tools and existing provider defaults

Each generation caller computes its definitions once:

```python
tool_defs = get_tool_definitions(self.tools) if self.tools else None
```

Pass the same object to request budgeting and generation.

| Entry point | Tool source |
| :--- | :--- |
| `Agent._check_compaction` | `self.tools` |
| `ConversationRuntime.compact_now` | `self.tools` |
| `ConversationRuntime.create_handoff` | `self.tools` |

Do not introduce any summary or handoff `tool_choice` override. Preserve existing provider defaults, including Codex Responses' existing `"auto"` behavior.

Preserve the current conversation selection:

- Handoff sends the complete compacted view.
- Compaction without retention sends the complete current view.
- Compaction with an actual retention cut sends only the selected prefix.

The existing calibrated request budget, output cap, 256-token margin, retained boundary, and `tokens_before` semantics remain unchanged.

Final generation failure preserves existing behavior. Automatic compaction reports `aborted=True`, manual compaction raises, and handoff raises before creating a destination or modifying links.

### D3. Build and apply one prompt per reset

Replace `Agent.reload_context()` with:

```python
def apply_context(self, context: Context, system_prompt: str) -> None: ...
```

Update the existing agent in place with the supplied context and prompt.

Extend session creation:

```python
def create_session(self, system_prompt: str | None = None) -> Session: ...
```

An omitted prompt preserves the existing fresh-build fallback. A supplied prompt is used directly.

For `/new` and `/clear`, `ConversationRuntime.new_session()` performs the following sequence:

1. Load `Context` once.
2. Build the system prompt once using that context and the runtime tools.
3. Create the session with the supplied prompt.
4. Update runtime session state and `runtime.context`.
5. Apply the same context and prompt to the existing agent, or initialize an agent with the supplied context and session header.

Remove the `reload_context` keyword argument.

For `/handoff`:

1. Generate using the source agent's prompt and active tools.
2. After successful generation, load fresh context and build the destination prompt once.
3. Create the destination using that prompt.
4. Confirm destination persistence and source forward-link persistence in the existing order.
5. At the successful switch point, update `runtime.context`, agent session, and agent context and prompt together.

Generation or persistence failure leaves the source agent's prompt and context unchanged.

Delete `ConversationRuntime.reload_context()` and remove the corresponding call from `_reset_session_ui`. UI resource synchronization continues using the already updated context.

Keep `/resume` and `load_session` behavior unchanged. Restore the persisted prompt verbatim when present.

### D4. Recover static and dynamic parts from a string

Add `src/kon/core/system_prompt.py` with standard-library-only dependencies.

```python
ENV_HEADING = "# Env"

def join_system_prompt(static: str, dynamic: str) -> str: ...
def split_system_prompt(prompt: str) -> tuple[str, str]: ...
```

Join nonempty parts with `"\n\n"` in static-to-dynamic order.

Split using `rpartition("\n\n# Env\n\n")`, retaining the heading in the dynamic part. If the marker is absent or the static portion would be blank, return `(prompt, "")`.

Maintain the invariant:

```python
join_system_prompt(*split_system_prompt(prompt)) == prompt
```

`build_system_prompt` continues returning `str`.

The static content consists of the base prompt, active tool guidelines, `AGENTS.md` content, and skills ordered by name.

The dynamic content begins with:

```text
# Env

Current date: {now:%A, %Y-%m-%d}
Current working directory: {cwd}
```

Append Git context after two newlines when enabled and nonempty.

Env precedes Git so the final heading identifies the recoverable boundary even when user-provided static content contains another Env heading. Existing Git context generation does not produce this heading.

Legacy prompts remain losslessly recoverable. Legacy Git content preceding Env can remain in the static block without changing the saved string.

In `context/skills.py`, sort directory traversal before resolving same-name collisions. Return the resulting skills sorted by `skill.name`, preserving existing precedence rules.

### D5. Share Anthropic system-block rendering

Add `AnthropicProvider._system_blocks(system_prompt)` and use it in both Anthropic and Copilot-Anthropic request construction. Azure AI Foundry inherits the Anthropic behavior.

Split before sanitizing each resulting block.

| Block | Content | Cache control |
| :--- | :--- | :--- |
| Static | Sanitized static text | `{"type": "ephemeral"}` |
| Dynamic | Sanitized dynamic text, when nonempty | Omitted |

Preserve last-user-message caching for normal requests. When the converted request ends in a request-only `InstructionMessage`, additionally mark the nearest user-role entry preceding it — the previous tail — with the same final-entry cache rendering, so the serialized history through that entry equals the previous request that ended there. The total stays at most three breakpoints, including the static system block; Copilot-Anthropic and Azure inherit this rule.

Single-string providers and session persistence continue consuming the deterministic joined string.

## Risks / Trade-offs

- **Env ordering.** Env precedes Git to recover the boundary without schema or provider-signature changes. The design document's dynamic content requirements remain satisfied.
- **Terminal reason.** Tool events (`ToolCallStart` or `ToolCallDelta`) followed by `STOP` are an effective `TOOL_USE` (the main loop's pending-call promotion in `turn.py`) and take the bounded retry path; counting deltas is slightly stricter than that promotion. `LENGTH`, `ERROR`, `StreamError`, and a missing `StreamDone` keep unchanged non-retryable precedence.
- **Tool-free fallback.** Previously recorded tool exchanges remain in retry history, consistent with Phase 1 behavior.
- **Concurrent resets.** In-place agent updates preserve existing running-turn prompt snapshots. Concurrent `/new` and `/clear` handling remains a separate follow-up.
- **Retained suffix.** Anthropic history cache reuse can decrease when compaction excludes the latest turn. Preserve the tools and static-system boundary without resending retained messages.
- **History hit after a tool-use turn.** Automatic compaction right after a tool-use turn marks the new tool result as the previous tail; the earlier breakpoint is then reached only through Anthropic's roughly 20-block lookback, the same reliance as a normal main-loop turn, so no worse than today. How Anthropic treats earlier-turn thinking blocks when it caches is unverified.
- **Cache observability.** Offline tests verify request-prefix compatibility. Actual cache hits depend on provider-side eligibility and TTL.

## Dependencies and integration

WI1, WI2, and WI3 can run concurrently in separate worktrees from the exact committed B1 specification SHA.

WI2 retains optional tool defaults. WI3 temporarily uses a local join and literal Env heading. These boundaries allow each parallel WI to pass independently.

WI4 runs serially after all three are integrated. It connects the shared prompt helpers and active tool definitions, switches summary and handoff instructions to `InstructionMessage`, updates cross-cutting assertions, and verifies the complete behavior.
