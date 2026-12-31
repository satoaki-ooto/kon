import asyncio
from unittest.mock import AsyncMock

import pytest
from conftest import non_self_closing_stream

from kon.core.compaction import generate_summary
from kon.core.handoff import generate_handoff_prompt
from kon.core.types import (
    AssistantMessage,
    StopReason,
    StreamDone,
    TextContent,
    TextPart,
    Usage,
    UserMessage,
)
from kon.events import CompactionEndEvent
from kon.llm.providers.mock import MockProvider
from kon.runtime import ConversationRuntime
from kon.tools import ReadTool, get_tool_definitions


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["auto", "manual", "handoff"])
@pytest.mark.parametrize(
    "first, retry",
    [
        (StopReason.TOOL_USE, "success"),
        (StopReason.STOP, "success"),
        (StopReason.TOOL_USE, "cancel"),
        (StopReason.STOP, "blank"),
        (StopReason.TOOL_USE, "tool"),
        (StopReason.LENGTH, None),
        (StopReason.ERROR, None),
    ],
)
async def test_tool_enabled_completion(tmp_path, monkeypatch, operation, first, retry):
    monkeypatch.setenv("KON_CONFIG_DIR", str(tmp_path / "cfg"))
    provider = MockProvider()
    runtime = ConversationRuntime(
        cwd=str(tmp_path),
        model="mock-model",
        model_provider="mock",
        api_key=None,
        base_url=None,
        thinking_level="low",
        tools=[ReadTool()],
        context_window=32000,
    )
    runtime.provider = provider
    source = runtime.new_session()
    agent = runtime.agent
    assert agent is not None
    agent.config.context_window = 32000
    source.append_message_persisted(UserMessage(content="old"))
    source.append_compaction_persisted("confirmed", 123)
    source.append_message_persisted(UserMessage(content="new"))
    source.append_message_persisted(
        AssistantMessage(
            content=[TextContent(text="answer")],
            stop_reason=StopReason.STOP,
            usage=Usage(input_tokens=24000),
        )
    )
    path = source.session_file
    assert path
    before = path.read_bytes()
    entries = list(source.entries)
    streams = [
        non_self_closing_stream(
            TextPart(text="  " if first == StopReason.STOP else "preamble"),
            StreamDone(stop_reason=first),
        )
    ]
    if retry:
        second = non_self_closing_stream(
            TextPart(text="  " if retry == "blank" else "final"),
            StreamDone(stop_reason=StopReason.TOOL_USE if retry == "tool" else StopReason.STOP),
        )
        if retry == "cancel":

            async def cancelled():
                yield TextPart(text="partial")
                raise asyncio.CancelledError

            second.set_iterator(cancelled())
        streams.append(second)
    calls = []

    async def record(messages, **kwargs):
        if calls:
            assert streams[0].aclose_count == 1
        calls.append((messages, kwargs))
        return streams[len(calls) - 1]

    monkeypatch.setattr(provider, "stream", record)

    async def run():
        if operation == "auto":
            events = [
                event
                async for event in agent._check_compaction(
                    StopReason.STOP, agent.system_prompt, None
                )
            ]
            end = events[-1]
            assert isinstance(end, CompactionEndEvent)
            assert end.aborted == (retry != "success")
        elif operation == "manual":
            await runtime.compact_now()
        else:
            result = await runtime.create_handoff("next")
            assert result.prompt == "final"

    if retry == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await run()
    elif retry != "success" and operation != "auto":
        with pytest.raises(RuntimeError):
            await run()
    else:
        await run()
    assert len(calls) == len(streams)
    assert all(stream.aclose_count == 1 for stream in streams)
    messages, kwargs = calls[0]
    assert "Do not call tools. Return plain text only." in messages[-1].content
    assert kwargs["tools"] == get_tool_definitions([ReadTool()])
    assert "tool_choice" not in kwargs
    if retry:
        assert calls[1] == (messages, {**kwargs, "tools": None})
    if retry != "success":
        assert runtime.session is agent.session is source
        assert source.entries == entries
        assert path.read_bytes() == before
    elif operation != "handoff":
        latest = source.compacted_view.latest_compaction
        assert latest and latest.summary == "final"


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [StopReason.TOOL_USE, StopReason.STOP])
@pytest.mark.parametrize("operation", ["summary", "handoff"])
async def test_no_tools_means_no_identical_retry(monkeypatch, operation, reason):
    provider = MockProvider()
    stream = non_self_closing_stream(TextPart(text="  "), StreamDone(stop_reason=reason))
    record = AsyncMock(return_value=stream)
    monkeypatch.setattr(provider, "stream", record)
    with pytest.raises(RuntimeError):
        if operation == "summary":
            await generate_summary([], provider, tools=[])
        else:
            await generate_handoff_prompt([], provider, "system", "goal", tools=[])
    record.assert_awaited_once()
    assert record.await_args is not None
    assert record.await_args.kwargs["tools"] is None
    assert stream.aclose_count == 1
