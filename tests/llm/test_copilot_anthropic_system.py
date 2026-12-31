"""Request payload tests for CopilotAnthropicProvider system block rendering."""

from typing import Any, cast

import pytest

from kon.core.types import AssistantMessage, InstructionMessage, Message, TextContent, UserMessage
from kon.llm.base import ProviderConfig
from kon.llm.providers.copilot_anthropic import CopilotAnthropicProvider


class _EmptyAsyncIterator:
    def __aiter__(self):
        return self

    async def __anext__(self):
        raise StopAsyncIteration


class _DummyStreamContext:
    async def __aenter__(self):
        return _EmptyAsyncIterator()


class _DummyMessages:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def stream(self, **kwargs):
        self.calls.append(kwargs)
        return _DummyStreamContext()


@pytest.fixture
def copilot_provider() -> tuple[CopilotAnthropicProvider, _DummyMessages]:
    provider = CopilotAnthropicProvider.__new__(CopilotAnthropicProvider)
    provider.config = ProviderConfig(model="claude-sonnet-4.6", thinking_level="none")
    dummy_messages = _DummyMessages()
    client = cast(Any, type("DummyClient", (), {"messages": dummy_messages})())

    async def fake_ensure_client(messages: list[Message]) -> Any:
        return client

    provider._ensure_client = fake_ensure_client
    return provider, dummy_messages


async def _stream_and_drain(provider: CopilotAnthropicProvider, **kwargs: Any) -> None:
    stream = await provider._stream_impl(**kwargs)
    async for _ in stream:
        pass


def _count_cache_controls(entries: list[dict[str, Any]]) -> int:
    total = 0
    for entry in entries:
        content = entry.get("content", entry)
        blocks = content if isinstance(content, list) else [content]
        total += sum(1 for block in blocks if isinstance(block, dict) and "cache_control" in block)
    return total


@pytest.mark.asyncio
async def test_copilot_anthropic_sends_split_system_blocks(copilot_provider):
    provider, dummy_messages = copilot_provider

    await _stream_and_drain(
        provider,
        messages=[UserMessage(content="hi")],
        system_prompt="Static part\n\n# Env\n\nCurrent date: Thursday, 2026-12-31",
    )

    assert dummy_messages.calls[0]["system"] == [
        {"type": "text", "text": "Static part", "cache_control": {"type": "ephemeral"}},
        {"type": "text", "text": "# Env\n\nCurrent date: Thursday, 2026-12-31"},
    ]


@pytest.mark.asyncio
async def test_copilot_anthropic_sanitizes_each_system_block(copilot_provider):
    provider, dummy_messages = copilot_provider

    await _stream_and_drain(
        provider,
        messages=[UserMessage(content="hi")],
        system_prompt="bad \ud800 static\n\n# Env\n\nbad \ud801 dynamic",
    )

    system = dummy_messages.calls[0]["system"]
    assert "\ud800" not in system[0]["text"]
    assert "\ufffd" in system[0]["text"]
    assert system[0]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in system[1]
    assert "\ud801" not in system[1]["text"]
    assert "\ufffd" in system[1]["text"]


@pytest.mark.asyncio
async def test_copilot_anthropic_single_block_without_dynamic(copilot_provider):
    provider, dummy_messages = copilot_provider

    await _stream_and_drain(
        provider, messages=[UserMessage(content="hi")], system_prompt="Prompt without env marker"
    )

    assert dummy_messages.calls[0]["system"] == [
        {
            "type": "text",
            "text": "Prompt without env marker",
            "cache_control": {"type": "ephemeral"},
        }
    ]


@pytest.mark.asyncio
async def test_copilot_anthropic_instruction_request_marks_previous_tail(copilot_provider):
    provider, dummy_messages = copilot_provider

    messages: list[Message] = [
        UserMessage(content="u1"),
        AssistantMessage(content=[TextContent(text="a1")]),
        UserMessage(content="u2"),
        AssistantMessage(content=[TextContent(text="a2")]),
        InstructionMessage(content="Summarize."),
    ]
    await _stream_and_drain(
        provider, messages=messages, system_prompt="Static\n\n# Env\n\nCurrent date: today"
    )

    kwargs = dummy_messages.calls[0]
    converted = kwargs["messages"]
    assert converted[-1]["role"] == "user"
    assert "cache_control" in str(converted[-1]["content"])
    # The previous tail (u2) is marked with the same final-entry rendering.
    assert "cache_control" in str(converted[2]["content"])
    # The intervening assistant reply and the first user entry stay unmarked.
    assert "cache_control" not in str(converted[3]["content"])
    assert converted[0]["content"] == "u1"
    # Static system block + previous tail + instruction = three breakpoints max.
    assert _count_cache_controls(kwargs["system"]) == 1
    assert _count_cache_controls(converted) == 2
