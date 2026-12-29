from ..llm.base import LLMStream
from .types import StopReason, StreamDone, StreamError, TextPart


async def collect_completed_text(stream: LLMStream, operation: str) -> str:
    parts: list[str] = []
    try:
        async for part in stream:
            if isinstance(part, StreamError):
                raise RuntimeError(f"{operation} generation failed: {part.error}")
            if isinstance(part, TextPart):
                parts.append(part.text)
            elif isinstance(part, StreamDone):
                if part.stop_reason != StopReason.STOP:
                    raise RuntimeError(f"{operation} generation failed: {part.stop_reason}")
                text = "".join(parts)
                if not text.strip():
                    raise RuntimeError(f"{operation} generation failed: empty response")
                return text
        raise RuntimeError(f"{operation} generation failed: stream ended without completion")
    finally:
        await stream.aclose()
