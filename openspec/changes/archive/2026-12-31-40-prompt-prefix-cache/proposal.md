# Proposal

## Why

Compaction and handoff currently discard active tool definitions, invalidating the earliest shared request prefix exactly when requests are largest, and `/new`, `/clear`, and `/handoff` can persist a system prompt that differs from the one the active agent keeps sending. Dynamic environment content and independently rebuilt prompts also invalidate the static system prefix across session resets (Issue #40, Phase 2 of the compaction and prompt prefix cache design).

## What Changes

- Pass the active agent tool definitions on the first automatic compaction, manual `/compact`, and `/handoff` generation request without forcing `tool_choice`, preserving the `tools -> system` request prefix; permit exactly one tool-free retry when the first stream ends in `TOOL_USE` (including preamble text or tool-call events followed by `STOP`, an effective `TOOL_USE`) or blank `STOP`, and abort cleanly on any other outcome.
- Reload project context and build the system prompt once per `/new`, `/clear`, and `/handoff`, applying the identical value to the new session header and the active agent; `/resume` keeps restoring the saved prompt verbatim.
- Split the system prompt into a deterministic static part (base prompt, tool guidelines, `AGENTS.md`, name-sorted skills) and a dynamic part (Git context, day-precision date, working directory), and render Anthropic-family providers' `system` as a sanitized static block with ephemeral cache control followed by a sanitized dynamic block.

### Out of Scope

- Background cache-warming or keepalive requests, new configuration options (extended TTLs, prompt-cache keys), additional provider registrations, and changes to retention selection, compaction policy, or the session storage format.

## Capabilities

### New Capabilities

- `system-prompt-lifecycle`: one synchronized system prompt per session reset and verbatim restore on resume.
- `system-prompt-structure`: deterministic static/dynamic prompt construction, lossless string recovery, deterministic skill ordering, and Anthropic system-block rendering with static-block cache control.

### Modified Capabilities

- `stream-completion`: bounded tool-free retry for retryable completion outcomes alongside strict terminal validation.
- `session-compaction`: summary requests carry active tool definitions, calibrated request consistency, and failure semantics after the permitted fallback.
- `session-handoff`: handoff requests carry active tool definitions and completion validation finishes before destination creation.

## Impact

- Agent loop, runtime session commands, context and skill discovery, shared generation logic, Anthropic provider payloads, and offline regression tests.
- Existing retention boundaries, calibrated budget limits, session schema, persistence ordering, and cancellation guarantees remain intact.
- Provider-default tool selection (including Codex Responses' existing `"auto"` behavior) is preserved with no summary-specific `tool_choice` override.
