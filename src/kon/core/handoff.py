from collections.abc import Sequence

from ..core.compaction import estimate_request_input_tokens, fit_output_tokens, summary_max_tokens
from ..core.types import (
    Message,
    StopReason,
    StreamDone,
    StreamError,
    TextPart,
    ToolDefinition,
    UserMessage,
)
from ..llm.base import BaseProvider

HANDOFF_PROMPT_TEMPLATE = """You are creating a handoff to a NEW focused thread.

New thread goal (from user):
{query}

Based on the conversation above, write the exact opening user prompt for the new thread.

Requirements:
- Focus ONLY on context relevant to the new goal.
- Preserve critical decisions, constraints, and assumptions.
- Include concrete file paths and why they matter (only if relevant).
- Include current status: done, in progress, and next action.
- Do not invent facts; if unknown, say "Unknown".
- Do not include backlinks, UI notes, or any metadata.
- Do not mention "handoff", "summary", or "conversation above".
- Output must be ready to send as-is by the user in the new thread.

Output format (plain text, no markdown code fences):
Task: <clear goal>

Context to keep:
- ...

Relevant files:
- <path> — <why it matters>

Constraints:
- ...

Next steps:
1. ...
2. ..."""


def handoff_max_tokens(
    messages: Sequence[Message],
    query: str,
    *,
    calibration_start: int,
    context_window: int | None,
    buffer_tokens: int,
    provider_max_tokens: int | None,
    system_prompt: str | None = None,
    tools: Sequence[ToolDefinition] | None = None,
) -> int | None:
    """Clamp the handoff request's output budget against its estimated input.

    Returns ``None`` when the context window is unknown, preserving the
    existing small-window ``did_compact`` suppression contract.
    """
    if context_window is None:
        return None
    instruction = HANDOFF_PROMPT_TEMPLATE.format(query=query.strip())
    input_estimate = estimate_request_input_tokens(
        messages,
        instruction,
        system_prompt=system_prompt,
        tools=tools,
        calibration_start=calibration_start,
    )
    reservation = (
        fit_output_tokens(context_window, provider_max_tokens, buffer_tokens)
        if provider_max_tokens
        else buffer_tokens
    )
    return summary_max_tokens(context_window, input_estimate, reservation)


async def generate_handoff_prompt(
    messages: list[Message],
    provider: BaseProvider,
    system_prompt: str | None,
    query: str,
    *,
    max_tokens: int | None = None,
) -> str:
    handoff_prompt = HANDOFF_PROMPT_TEMPLATE.format(query=query.strip())
    handoff_messages: list[Message] = [*messages, UserMessage(content=handoff_prompt)]

    stream = await provider.stream(
        handoff_messages, system_prompt=system_prompt, tools=None, max_tokens=max_tokens
    )

    text_parts: list[str] = []
    done_reason: StopReason | None = None
    try:
        async for part in stream:
            if isinstance(part, StreamError):
                raise RuntimeError(f"Handoff generation failed: {part.error}")
            if isinstance(part, StreamDone):
                done_reason = part.stop_reason
            elif isinstance(part, TextPart):
                text_parts.append(part.text)
    finally:
        await stream.aclose()

    if done_reason is not StopReason.STOP:
        raise RuntimeError(f"Handoff generation failed: unexpected stop reason {done_reason}")
    text = "".join(text_parts).strip()
    if not text:
        raise RuntimeError("Handoff generation failed: empty response")
    return text
