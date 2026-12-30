"""Provider-independent estimates for compaction input budgets.

Estimate one token per four Unicode code points. Round up once per message,
system prompt or tool definition so splitting text into blocks costs nothing.
Each image adds 1,600 tokens. Omit framing, IDs, signatures, UI metadata and usage.
"""

import json
from collections.abc import Iterable

from .types import ImageContent, Message, TextContent, ThinkingContent, ToolCall, ToolDefinition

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
