"""Shared stream completion contract for non-interactive LLM text generation.

Compaction summaries and handoff prompts must only persist text from streams
that terminate cleanly: ``StreamDone(stop_reason=STOP)`` followed by
non-whitespace output. Anything else (truncation, tool calls, stream errors,
missing completion, blank output) is rejected so callers never write partial
results into session history.
"""

from ..core.types import StopReason, StreamDone, StreamError, TextPart
from ..llm.base import LLMStream


async def collect_completed_text(stream: LLMStream, operation: str) -> str:
    text_parts: list[str] = []
    propagating = False
    try:
        async for part in stream:
            if isinstance(part, StreamError):
                raise RuntimeError(f"{operation} generation failed: {part.error}")
            if isinstance(part, TextPart):
                text_parts.append(part.text)
            elif isinstance(part, StreamDone):
                if part.stop_reason != StopReason.STOP:
                    raise RuntimeError(f"{operation} generation failed: {part.stop_reason}")
                text = "".join(text_parts)
                if not text.strip():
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
