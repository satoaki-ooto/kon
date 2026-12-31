"""Shared stream completion contract for non-interactive LLM text generation.

Compaction summaries and handoff prompts must only persist text from streams
that terminate cleanly: ``StreamDone(stop_reason=STOP)`` followed by
non-whitespace output. Anything else (truncation, tool calls, stream errors,
missing completion, blank output) is rejected so callers never write partial
results into session history.
"""

from ..core.types import Message, StopReason, StreamDone, StreamError, TextPart, ToolDefinition
from ..llm.base import BaseProvider, LLMStream


async def generate_completed_text(
    provider: BaseProvider,
    messages: list[Message],
    operation: str,
    *,
    system_prompt: str | None,
    tools: list[ToolDefinition] | None,
    max_tokens: int | None,
) -> str:
    while True:
        stream = await provider.stream(
            messages, system_prompt=system_prompt, tools=tools or None, max_tokens=max_tokens
        )
        text = await collect_completed_text(stream, operation, allow_retry=bool(tools))
        if text is not None:
            return text
        tools = None


async def collect_completed_text(
    stream: LLMStream, operation: str, *, allow_retry: bool = False
) -> str | None:
    """Return None only for recoverable tool-enabled responses, after closing the stream."""
    text_parts: list[str] = []
    propagating = False
    try:
        async for part in stream:
            if isinstance(part, StreamError):
                raise RuntimeError(f"{operation} generation failed: {part.error}")
            if isinstance(part, TextPart):
                text_parts.append(part.text)
            elif isinstance(part, StreamDone):
                if allow_retry and part.stop_reason == StopReason.TOOL_USE:
                    return None
                if part.stop_reason != StopReason.STOP:
                    raise RuntimeError(f"{operation} generation failed: {part.stop_reason}")
                text = "".join(text_parts)
                if not text.strip():
                    if allow_retry:
                        return None
                    raise RuntimeError(f"{operation} generation failed: empty response")
                return text
        raise RuntimeError(f"{operation} generation failed: stream ended without completion")
    except BaseException:
        propagating = True
        raise
    finally:
        try:
            await stream.aclose()
        except Exception:
            # A close failure must not mask an in-flight exception.
            if not propagating:
                raise
