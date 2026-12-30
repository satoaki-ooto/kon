"""Provider-independent estimates for compaction input budgets.

Estimate one token per four Unicode code points. Round up once per message,
system prompt or tool definition so splitting text into blocks costs nothing.
Each image adds 1,600 tokens. Omit framing, IDs, signatures, UI metadata and usage.
"""

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from ..session import CompactionEntry, MessageEntry, SessionEntry
from .types import (
    AssistantMessage,
    ImageContent,
    Message,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolDefinition,
    Usage,
)

# A rough allowance for a full-size screenshot, independent of base64 size or compression.
_IMAGE_TOKENS = 1_600


def _tokens_for_chars(count: int) -> int:
    return (count + 3) // 4


def estimate_text_tokens(text: str | None) -> int:
    return _tokens_for_chars(len(text or ""))


def estimate_message_tokens(message: Message) -> int:
    if isinstance(message.content, str):
        return estimate_text_tokens(message.content)

    chars = 0
    images = 0
    for block in message.content:
        if isinstance(block, TextContent):
            chars += len(block.text)
        elif isinstance(block, ThinkingContent):
            chars += len(block.thinking)
        elif isinstance(block, ToolCall):
            arguments = json.dumps(block.arguments, ensure_ascii=False, separators=(",", ":"))
            chars += len(block.name) + len(arguments)
        elif isinstance(block, ImageContent):
            images += 1
    return _tokens_for_chars(chars) + images * _IMAGE_TOKENS


def estimate_history_tokens(messages: Iterable[Message]) -> int:
    return sum(estimate_message_tokens(message) for message in messages)


def estimate_tool_tokens(tools: Iterable[ToolDefinition] | None) -> int:
    return sum(estimate_text_tokens(tool.model_dump_json()) for tool in tools or ())


@dataclass(frozen=True)
class ContextObservation:
    usage: Usage
    trailing_messages: int


def latest_observation(active_entries: Sequence[SessionEntry]) -> ContextObservation | None:
    """Only entries on the active path since compaction can measure this view."""
    trailing = 0
    for entry in reversed(active_entries):
        if isinstance(entry, CompactionEntry):
            break
        if isinstance(entry, MessageEntry):
            message = entry.message
            if isinstance(message, AssistantMessage) and message.usage is not None:
                return ContextObservation(message.usage, trailing)
            trailing += 1
    return None


def estimate_view_tokens(
    view: Sequence[Message], active_entries: Sequence[SessionEntry], *, suffix_start: int = 0
) -> int:
    """Estimate the full view or a suffix using the same measured prefix.

    The view may include retained history and a synthetic summary. Only the
    trailing messages after the observation are unmeasured. Charge those once
    at their heuristic cost. The ratio already absorbs system and tool overhead
    from usage, so do not add that overhead again to this context estimate.
    """
    suffix_start = slice(suffix_start, None).indices(len(view))[0]
    observation = latest_observation(active_entries)
    if observation is None or observation.trailing_messages >= len(view):
        return estimate_history_tokens(view[suffix_start:])

    end = len(view) - observation.trailing_messages
    measured = estimate_history_tokens(view[:end])
    observed = observation.usage.total_tokens
    if not measured or observed <= measured:
        return estimate_history_tokens(view[suffix_start:])

    candidate = estimate_history_tokens(view[suffix_start:end])
    # Round up the scaled portion without floating-point rounding errors.
    calibrated = (candidate * observed + measured - 1) // measured
    return calibrated + estimate_history_tokens(view[max(end, suffix_start) :])
