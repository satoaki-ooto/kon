"""
Context compaction for long sessions.

When token usage exceeds the usable context window, send the conversation
prefix to the LLM with a summarization prompt, then store the summary as a
CompactionEntry. The session.messages property filters to only show messages
after the compaction point.

Overflow formula:
    total_tokens >= context_window - min(buffer_tokens, max_output_tokens, context_window // 4)
"""

import json
import math
from collections.abc import Sequence
from dataclasses import dataclass

from ..core.types import (
    AssistantMessage,
    ImageContent,
    Message,
    StopReason,
    StreamDone,
    StreamError,
    TextContent,
    TextPart,
    ThinkingContent,
    ToolCall,
    ToolDefinition,
    Usage,
    UserMessage,
)
from ..llm.base import BaseProvider

SUMMARIZATION_PROMPT = """Provide a detailed prompt for continuing our \
conversation above. Focus on information that would be helpful for \
continuing the conversation, including what we did, what we're doing, \
which files we're working on, and what we're going to do next. \
The summary that you construct will be used so that another agent \
can read it and continue the work.

When constructing the summary, try to stick to this template:
---
## Goal

[What goal(s) is the user trying to accomplish?]

## Instructions

- [What important instructions did the user give you that are relevant]
- [If there is a plan or spec, include information about it
  so next agent can continue using it]

## Discoveries

[What notable things were learned during this conversation that would
be useful for the next agent to know when continuing the work]

## Accomplished

[What work has been completed, what work is still in progress,
and what work is left?]

## Relevant files / directories

[Construct a structured list of relevant files that have been read,
edited, or created that pertain to the task at hand. If all the files
in a directory are relevant, include the path to the directory.]
---"""

UPDATE_SUMMARIZATION_PROMPT = """The conversation above starts with a summary of earlier \
work, followed by newer messages. Update that summary so it covers the \
entire conversation.

Merge the prior summary with the new messages: keep what is still relevant, \
add progress made since the summary, new discoveries, completed and \
remaining work, and relevant files. Drop details that are no longer needed.

When constructing the updated summary, try to stick to this template:
---
## Goal

[What goal(s) is the user trying to accomplish?]

## Instructions

- [What important instructions did the user give you that are relevant]
- [If there is a plan or spec, include information about it
  so next agent can continue using it]

## Discoveries

[What notable things were learned during this conversation that would
be useful for the next agent to know when continuing the work]

## Accomplished

[What work has been completed, what work is still in progress,
and what work is left?]

## Relevant files / directories

[Construct a structured list of relevant files that have been read,
edited, or created that pertain to the task at hand. If all the files
in a directory are relevant, include the path to the directory.]
---"""

SUMMARY_USER_PROMPT = "What did we do so far?"

# Injected as a user message after a successful auto-compaction in "continue"
# mode. Kept here so the fixed-overhead estimate matches the injected message.
CONTINUE_PROMPT = (
    "Continue if you have next steps, or stop and ask for clarification if you"
    " are unsure how to proceed. If there is nothing to do don't add a large"
    " preamble, just summarise everything so far in 2-3 lines and be done."
)

# Rough per-image token cost used when no usage data is available for calibration.
IMAGE_TOKEN_ESTIMATE = 1000

# Margin reserved on top of the estimated summary input to absorb the
# summarization prompt and tokenization rounding so the summary request can't
# spill a token over the context window (e.g. a 1-token 400 against vLLM).
_SUMMARY_MARGIN = 256


def summary_max_tokens(
    context_window: int | None, tokens_before: int, provider_max_tokens: int | None
) -> int | None:
    """Clamp the summary request's output budget so input + output fits the window.

    ``tokens_before`` approximates the conversation size that gets re-sent as
    input for summarization. Returns ``None`` (use the provider default) when the
    window is unknown or already exhausted, since nothing sensible can be done
    there without chunked compaction.
    """
    if context_window is None:
        return None
    budget = context_window - tokens_before - _SUMMARY_MARGIN
    if budget <= 0:
        return None
    return min(provider_max_tokens, budget) if provider_max_tokens else budget


def fit_output_tokens(context_window: int, max_output_tokens: int, buffer_tokens: int) -> int:
    """Cap the output budget on windows too small for the usual compaction reserve.

    Without this, a small window (e.g. a 16k local model) is entirely reserved
    for output, leaving no room for input. Larger windows are unaffected.
    """
    small_window_reserve = max(1, context_window // 4)
    if small_window_reserve < min(buffer_tokens, max_output_tokens) or (
        max_output_tokens > context_window - max(buffer_tokens, 1)
    ):
        return min(max_output_tokens, small_window_reserve)
    return max_output_tokens


def usable_context_window(context_window: int, max_output_tokens: int, buffer_tokens: int) -> int:
    return context_window - min(buffer_tokens, max_output_tokens, context_window // 4)


def is_overflow(
    usage: Usage, context_window: int, max_output_tokens: int, buffer_tokens: int
) -> bool:
    count = (
        usage.input_tokens
        + usage.output_tokens
        + usage.cache_read_tokens
        + usage.cache_write_tokens
    )
    return count >= usable_context_window(context_window, max_output_tokens, buffer_tokens)


def _calculate_context_tokens(usage: Usage) -> int:
    return (
        usage.input_tokens
        + usage.output_tokens
        + usage.cache_read_tokens
        + usage.cache_write_tokens
    )


def estimate_text_tokens(text: str) -> int:
    return 0 if not text else (len(text) + 3) // 4


def estimate_message_tokens(message: Message) -> int:
    if isinstance(message, UserMessage):
        if isinstance(message.content, str):
            return estimate_text_tokens(message.content)
        total = 0
        for part in message.content:
            if isinstance(part, TextContent):
                total += estimate_text_tokens(part.text)
            elif isinstance(part, ImageContent):
                total += IMAGE_TOKEN_ESTIMATE
        return total
    if isinstance(message, AssistantMessage):
        total = 0
        for part in message.content:
            if isinstance(part, TextContent):
                total += estimate_text_tokens(part.text)
            elif isinstance(part, ThinkingContent):
                total += estimate_text_tokens(part.thinking)
            elif isinstance(part, ToolCall):
                total += estimate_text_tokens(part.name)
                total += estimate_text_tokens(json.dumps(part.arguments))
        return total
    total = estimate_text_tokens(message.tool_name)
    for part in message.content:
        if isinstance(part, TextContent):
            total += estimate_text_tokens(part.text)
        elif isinstance(part, ImageContent):
            total += IMAGE_TOKEN_ESTIMATE
    return total


def estimate_tools_tokens(tools: Sequence[ToolDefinition] | None) -> int:
    if not tools:
        return 0
    total = 0
    for tool in tools:
        total += estimate_text_tokens(tool.name)
        total += estimate_text_tokens(tool.description)
        total += estimate_text_tokens(json.dumps(tool.parameters))
    return total


def calibrate_token_scale(
    messages: Sequence[Message],
    *,
    calibration_start: int = 0,
    system_prompt: str | None = None,
    tools: Sequence[ToolDefinition] | None = None,
) -> tuple[float, int | None, int | None]:
    """Derive a token-estimate scale from the last measured assistant usage.

    Only usage recorded at index ``>= calibration_start`` (the current
    compaction segment) may calibrate the scale; kept messages before the last
    CompactionEntry carry usage measured against the old, larger context.
    """
    u_idx: int | None = None
    u_usage: Usage | None = None
    for idx in range(len(messages) - 1, calibration_start - 1, -1):
        msg = messages[idx]
        if isinstance(msg, AssistantMessage) and msg.usage is not None:
            u_idx = idx
            u_usage = msg.usage
            break
    if u_idx is None or u_usage is None:
        return (1.0, None, None)
    actual_tokens = _calculate_context_tokens(u_usage)
    denominator = (
        estimate_text_tokens(system_prompt or "")
        + estimate_tools_tokens(tools)
        + sum(estimate_message_tokens(m) for m in messages[: u_idx + 1])
    )
    return (max(1.0, actual_tokens / max(1, denominator)), actual_tokens, u_idx)


def estimate_request_input_tokens(
    messages: Sequence[Message],
    instruction_prompt: str,
    *,
    system_prompt: str | None = None,
    tools: Sequence[ToolDefinition] | None = None,
    calibration_start: int = 0,
    scale: float | None = None,
) -> int:
    """Estimate the input tokens of a summarization/handoff request.

    ``tools`` participates only in the calibration ratio's denominator (Phase 1
    sends ``tools=None``), and the instruction prompt estimate stays unscaled.
    """
    if scale is None:
        scale, _, _ = calibrate_token_scale(
            messages, calibration_start=calibration_start, system_prompt=system_prompt, tools=tools
        )
    effective_scale = max(1.0, scale)
    history_tokens = estimate_text_tokens(system_prompt or "") + sum(
        estimate_message_tokens(m) for m in messages
    )
    return math.ceil(history_tokens * effective_scale) + estimate_text_tokens(instruction_prompt)


@dataclass(frozen=True)
class CompactionPlan:
    messages_to_summarize: list[Message]
    kept_from_entry_id: str | None
    is_update: bool
    input_tokens_estimate: int
    max_tokens: int | None


def plan_compaction(
    view_items: Sequence[tuple[str | None, Message]],
    *,
    has_previous_summary: bool,
    calibration_start: int,
    context_window: int,
    max_output_tokens: int,
    provider_max_tokens: int | None,
    buffer_tokens: int,
    keep_recent_tokens: int,
    system_prompt: str | None,
    tools: Sequence[ToolDefinition] | None,
    include_continue_prompt: bool,
) -> CompactionPlan:
    view_messages = [msg for _, msg in view_items]

    usable = usable_context_window(context_window, max_output_tokens, buffer_tokens)
    reservation = (
        fit_output_tokens(context_window, provider_max_tokens, buffer_tokens)
        if provider_max_tokens
        else buffer_tokens
    )
    # Calibrated once on the full view so usage recorded only in the kept suffix
    # still calibrates the suffix walk, keep_budget, and input estimate below.
    scale, _, _ = calibrate_token_scale(
        view_messages,
        calibration_start=calibration_start,
        system_prompt=system_prompt,
        tools=tools,
    )
    sys_tools_tokens = math.ceil(
        (estimate_text_tokens(system_prompt or "") + estimate_tools_tokens(tools)) * scale
    )
    fixed_overhead = estimate_text_tokens(SUMMARY_USER_PROMPT) + (
        estimate_text_tokens(CONTINUE_PROMPT) if include_continue_prompt else 0
    )
    keep_budget = min(
        keep_recent_tokens,
        int(usable * 0.30),
        usable - sys_tools_tokens - reservation - fixed_overhead,
    )

    # Candidates must stay strictly after the synthetic summary pair (or after
    # index 0 on first compaction), which also guarantees messages_to_summarize
    # is never empty and the previous compaction's kept start is never re-picked.
    first_real = 2 if has_previous_summary else 0
    cut_idx: int | None = None
    if keep_budget > 0:
        suffix_est = 0
        for idx in range(len(view_items) - 1, first_real, -1):
            suffix_est += estimate_message_tokens(view_items[idx][1])
            suffix_tokens = math.ceil(suffix_est * scale)
            if suffix_tokens > keep_budget:
                break
            entry_id, msg = view_items[idx]
            if entry_id is not None and isinstance(msg, UserMessage):
                cut_idx = idx

    if cut_idx is None:
        kept_from_entry_id = None
        messages_to_summarize = view_messages
    else:
        kept_from_entry_id = view_items[cut_idx][0]
        messages_to_summarize = [msg for _, msg in view_items[:cut_idx]]

    is_update = has_previous_summary
    instruction = UPDATE_SUMMARIZATION_PROMPT if is_update else SUMMARIZATION_PROMPT
    input_tokens_estimate = estimate_request_input_tokens(
        messages_to_summarize,
        instruction,
        system_prompt=system_prompt,
        tools=tools,
        calibration_start=calibration_start,
        scale=scale,
    )
    max_tokens = summary_max_tokens(context_window, input_tokens_estimate, reservation)

    return CompactionPlan(
        messages_to_summarize=messages_to_summarize,
        kept_from_entry_id=kept_from_entry_id,
        is_update=is_update,
        input_tokens_estimate=input_tokens_estimate,
        max_tokens=max_tokens,
    )


async def generate_summary(
    messages: list[Message],
    provider: BaseProvider,
    system_prompt: str | None = None,
    max_tokens: int | None = None,
    *,
    is_update: bool = False,
) -> str:
    """Send the conversation prefix + summarization prompt to the LLM, return summary text."""
    prompt = UPDATE_SUMMARIZATION_PROMPT if is_update else SUMMARIZATION_PROMPT
    summary_messages: list[Message] = [*messages, UserMessage(content=prompt)]

    stream = await provider.stream(
        summary_messages, system_prompt=system_prompt, tools=None, max_tokens=max_tokens
    )

    text_parts: list[str] = []
    done_reason: StopReason | None = None
    try:
        async for part in stream:
            if isinstance(part, StreamError):
                raise RuntimeError(f"Summary generation failed: {part.error}")
            if isinstance(part, StreamDone):
                done_reason = part.stop_reason
            elif isinstance(part, TextPart):
                text_parts.append(part.text)
    finally:
        await stream.aclose()

    if done_reason is not StopReason.STOP:
        raise RuntimeError(f"Summary generation failed: unexpected stop reason {done_reason}")
    text = "".join(text_parts).strip()
    if not text:
        raise RuntimeError("Summary generation failed: empty response")
    return text
