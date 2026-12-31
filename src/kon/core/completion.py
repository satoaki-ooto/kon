"""Shared stream completion contract for non-interactive LLM text generation.

Compaction summaries and handoff prompts must only persist text from streams
that terminate cleanly: ``StreamDone(stop_reason=STOP)`` followed by
non-whitespace output. Anything else (truncation, tool calls, stream errors,
missing completion, blank output) is rejected so callers never write partial
results into session history.

``generate_completed_text`` adds one bounded recovery: when the request sent
active tool definitions and the first stream ends in a retryable outcome
(terminal ``TOOL_USE``, tool-call events followed by ``STOP``, or blank
``STOP``), it retries exactly once with ``tools=None`` and otherwise identical
inputs.
"""

import asyncio
from collections.abc import Sequence

from ..core.types import (
    Message,
    StopReason,
    StreamDone,
    StreamError,
    TextPart,
    ToolCallDelta,
    ToolCallStart,
    ToolDefinition,
)
from ..llm.base import BaseProvider, LLMStream


class RetryableCompletionError(RuntimeError):
    """A completion outcome eligible for one tool-free retry.

    Raised exclusively for terminal ``TOOL_USE``, effective ``TOOL_USE`` (a
    ``ToolCallStart``/``ToolCallDelta`` event followed by terminal ``STOP``),
    and terminal ``STOP`` with empty or whitespace-only text.
    """


async def collect_completed_text(stream: LLMStream, operation: str) -> str:
    text_parts: list[str] = []
    saw_tool_event = False
    pending: BaseException | None = None
    try:
        async for part in stream:
            if isinstance(part, StreamError):
                raise RuntimeError(f"{operation} generation failed: {part.error}")
            if isinstance(part, TextPart):
                text_parts.append(part.text)
            elif isinstance(part, (ToolCallStart, ToolCallDelta)):
                saw_tool_event = True
            elif isinstance(part, StreamDone):
                if part.stop_reason == StopReason.TOOL_USE:
                    raise RetryableCompletionError(
                        f"{operation} generation failed: {part.stop_reason}"
                    )
                if part.stop_reason != StopReason.STOP:
                    raise RuntimeError(f"{operation} generation failed: {part.stop_reason}")
                if saw_tool_event:
                    raise RetryableCompletionError(
                        f"{operation} generation failed: tool call events with stop"
                    )
                text = "".join(text_parts)
                if not text.strip():
                    raise RetryableCompletionError(
                        f"{operation} generation failed: empty response"
                    )
                return text
        raise RuntimeError(f"{operation} generation failed: stream ended without completion")
    except BaseException as exc:
        pending = exc
        raise
    finally:
        try:
            await stream.aclose()
        except Exception as close_exc:
            # A close failure must not mask an in-flight exception. A retryable
            # outcome is the exception: without a confirmed close the retry
            # must not run, so surface a non-retryable error instead.
            if pending is None:
                raise
            if isinstance(pending, RetryableCompletionError):
                raise RuntimeError(str(pending)) from close_exc


async def generate_completed_text(
    provider: BaseProvider,
    messages: Sequence[Message],
    *,
    operation: str,
    system_prompt: str | None,
    tools: list[ToolDefinition] | None,
    max_tokens: int | None,
    cancel_event: asyncio.Event | None = None,
) -> str:
    """Collect a completed generation, retrying once without tools when eligible.

    The first attempt sends ``tools`` unchanged. A ``RetryableCompletionError``
    from a tool-enabled attempt earns exactly one retry with ``tools=None`` and
    identical messages, system prompt, and ``max_tokens``; the first stream is
    already closed by ``collect_completed_text`` before the retry request is
    issued. All first-attempt output is discarded and requested tools never
    execute. ``cancel_event`` suppresses the retry (and discards a completed
    retry) once set, and a provider retired before the retry blocks it.
    """
    request_messages = list(messages)
    stream = await provider.stream(
        request_messages, system_prompt=system_prompt, tools=tools, max_tokens=max_tokens
    )
    try:
        return await collect_completed_text(stream, operation)
    except RetryableCompletionError:
        if not tools:
            raise
    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError(f"{operation} generation interrupted")
    if provider.retire_requested:
        raise RuntimeError(f"{operation} generation failed: provider retired before retry")
    stream = await provider.stream(
        request_messages, system_prompt=system_prompt, tools=None, max_tokens=max_tokens
    )
    text = await collect_completed_text(stream, operation)
    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError(f"{operation} generation interrupted")
    return text
