"""Bounded tool-free retry for summary and handoff generation (Issue #40, WI-2).

Both ``generate_summary`` and ``generate_handoff_prompt`` delegate to
``generate_completed_text``: a first attempt that ends in terminal ``TOOL_USE``,
an effective ``TOOL_USE`` (tool-call events followed by ``STOP``), or a blank
``STOP`` earns exactly one retry with ``tools=None`` and otherwise identical
inputs, but only when active tool definitions were sent.
"""

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import NonSelfClosingStream

from kon.core.compaction import SUMMARIZATION_PROMPT, UPDATE_SUMMARIZATION_PROMPT, generate_summary
from kon.core.completion import RetryableCompletionError
from kon.core.handoff import HANDOFF_PROMPT_TEMPLATE, generate_handoff_prompt
from kon.core.types import (
    StopReason,
    StreamDone,
    StreamError,
    StreamPart,
    TextPart,
    ThinkPart,
    ToolCallDelta,
    ToolCallStart,
    ToolDefinition,
    UserMessage,
)
from kon.llm.base import ProviderConfig
from kon.llm.providers.openai_responses import OpenAIResponsesProvider


def _iter_parts(*parts: StreamPart) -> AsyncIterator[StreamPart]:
    async def _gen() -> AsyncIterator[StreamPart]:
        for part in parts:
            yield part

    return _gen()


class _OrderedStream(NonSelfClosingStream):
    """NonSelfClosingStream appending ``("close", label)`` to a shared event log."""

    def __init__(self, events: list[tuple[str, Any]], label: str) -> None:
        super().__init__()
        self._events = events
        self._label = label

    async def aclose(self) -> None:
        self._events.append(("close", self._label))
        await super().aclose()


def _stream(
    events: list[tuple[str, Any]],
    label: str,
    *parts: StreamPart,
    iterator: AsyncIterator[StreamPart] | None = None,
) -> _OrderedStream:
    stream = _OrderedStream(events, label)
    stream.set_iterator(iterator if iterator is not None else _iter_parts(*parts))
    return stream


class _QueuedProvider:
    """Returns queued streams and records every ``stream()`` call's inputs."""

    name = "queued"

    def __init__(self, streams: list[_OrderedStream], events: list[tuple[str, Any]]) -> None:
        self._streams = list(streams)
        self._events = events
        self.calls: list[dict[str, Any]] = []
        self.retire_requested = False

    async def stream(
        self,
        messages,
        *,
        system_prompt=None,
        tools=None,
        temperature=None,
        max_tokens=None,
        **extra,
    ) -> _OrderedStream:
        self.calls.append(
            {
                "messages": messages,
                "system_prompt": system_prompt,
                "tools": tools,
                "temperature": temperature,
                "max_tokens": max_tokens,
                "extra": extra,
            }
        )
        self._events.append(("stream", len(self.calls) - 1))
        if not self._streams:
            raise AssertionError("provider.stream() called with no queued stream left")
        return self._streams.pop(0)


def _provider(
    *scripts: tuple[str, tuple[StreamPart, ...]],
) -> tuple[_QueuedProvider, list[tuple[str, Any]], list[_OrderedStream]]:
    """Build a provider serving ``(label, parts)`` scripts plus the event log."""
    events: list[tuple[str, Any]] = []
    streams = [_stream(events, label, *parts) for label, parts in scripts]
    return _QueuedProvider(streams, events), events, streams


def _tools() -> list[ToolDefinition]:
    return [
        ToolDefinition(
            name="read",
            description="Read a file",
            parameters={"type": "object", "properties": {"path": {"type": "string"}}},
        )
    ]


class _Generation:
    """One parametrized generation entry point (summary or handoff)."""

    def __init__(self, kind: str) -> None:
        self.kind = kind

    async def __call__(self, provider, *, tools=None, max_tokens=None):
        messages = [UserMessage(content="context")]
        if self.kind == "summary":
            return await generate_summary(
                messages, provider, system_prompt="sys", max_tokens=max_tokens, tools=tools
            )
        return await generate_handoff_prompt(
            messages,
            provider,
            system_prompt="sys",
            query="ship it",
            max_tokens=max_tokens,
            tools=tools,
        )

    def expected(self, text: str) -> str:
        """Apply the kind's result formatting: summary raw, handoff stripped."""
        return text if self.kind == "summary" else text.strip()


@pytest.fixture(params=["summary", "handoff"], ids=lambda kind: kind)
def generation(request) -> _Generation:
    return _Generation(request.param)


async def _raise_close_error() -> None:
    raise RuntimeError("aclose failed")


async def _generate_summary(provider, *, tools=None, cancel_event=None):
    return await generate_summary(
        [UserMessage(content="ctx")],
        provider,
        system_prompt="sys",
        tools=tools,
        cancel_event=cancel_event,
    )


def test_generation_prompts_forbid_tools_and_require_plain_text():
    for prompt in (SUMMARIZATION_PROMPT, UPDATE_SUMMARIZATION_PROMPT, HANDOFF_PROMPT_TEMPLATE):
        assert "plain text only" in prompt
        assert "do not call any tools" in prompt


class TestSuccessfulFirstAttempt:
    @pytest.mark.asyncio
    async def test_text_stop_returns_formatted_result(self, generation):
        tools = _tools()
        provider, events, streams = _provider(
            ("only", (TextPart(text="  result text  "), StreamDone(stop_reason=StopReason.STOP)))
        )

        result = await generation(provider, tools=tools, max_tokens=64)

        assert result == generation.expected("  result text  ")
        assert len(provider.calls) == 1
        call = provider.calls[0]
        assert call["tools"] is tools
        assert call["system_prompt"] == "sys"
        assert call["max_tokens"] == 64
        assert call["temperature"] is None
        assert call["extra"] == {}
        assert events == [("stream", 0), ("close", "only")]
        assert streams[0].aclose_count == 1

    @pytest.mark.asyncio
    async def test_text_stop_without_tools(self, generation):
        provider, events, _ = _provider(
            ("only", (TextPart(text="ok"), StreamDone(stop_reason=StopReason.STOP)))
        )

        result = await generation(provider)

        assert result == generation.expected("ok")
        assert len(provider.calls) == 1
        assert provider.calls[0]["tools"] is None
        assert events == [("stream", 0), ("close", "only")]


class TestTerminalToolUseRetry:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "first_parts",
        [
            pytest.param((StreamDone(stop_reason=StopReason.TOOL_USE),), id="bare-tool-use"),
            pytest.param(
                (
                    TextPart(text="preamble "),
                    ThinkPart(think="hm"),
                    ToolCallStart(id="c1", name="read", index=0, arguments={}),
                    ToolCallDelta(index=0, arguments_delta='{"path":'),
                    StreamDone(stop_reason=StopReason.TOOL_USE),
                ),
                id="preamble-tool-call",
            ),
        ],
    )
    async def test_tool_use_retries_once_without_tools(self, generation, first_parts):
        tools = _tools()
        provider, events, streams = _provider(
            ("first", first_parts),
            (
                "retry",
                (
                    TextPart(text="final "),
                    TextPart(text="answer"),
                    StreamDone(stop_reason=StopReason.STOP),
                ),
            ),
        )

        result = await generation(provider, tools=tools, max_tokens=32)

        assert result == generation.expected("final answer")
        assert "preamble" not in result
        assert len(provider.calls) == 2
        first_call, retry_call = provider.calls
        # The retry reuses identical inputs; only tools are dropped. No
        # tool-choice or other override is introduced (``extra`` stays empty).
        assert retry_call["messages"] == first_call["messages"]
        assert retry_call["system_prompt"] == first_call["system_prompt"] == "sys"
        assert retry_call["max_tokens"] == first_call["max_tokens"] == 32
        assert first_call["tools"] is tools
        assert retry_call["tools"] is None
        assert first_call["extra"] == {} and retry_call["extra"] == {}
        # The first stream closed before the second request; both streams closed.
        assert events == [("stream", 0), ("close", "first"), ("stream", 1), ("close", "retry")]
        assert all(stream.aclose_count == 1 for stream in streams)


class TestEffectiveToolUseRetry:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "first_parts",
        [
            pytest.param(
                (
                    TextPart(text="partial"),
                    ToolCallStart(id="c1", name="read", index=0, arguments={}),
                    StreamDone(stop_reason=StopReason.STOP),
                ),
                id="text-then-tool-call-start",
            ),
            pytest.param(
                (
                    ToolCallStart(id="c1", name="read", index=0, arguments={}),
                    StreamDone(stop_reason=StopReason.STOP),
                ),
                id="bare-tool-call-start",
            ),
            pytest.param(
                (
                    ToolCallDelta(index=0, arguments_delta='{"path": "f"}'),
                    StreamDone(stop_reason=StopReason.STOP),
                ),
                id="orphan-tool-call-delta",
            ),
            pytest.param(
                (
                    TextPart(text="partial"),
                    ToolCallDelta(index=0, arguments_delta="x"),
                    StreamDone(stop_reason=StopReason.STOP),
                ),
                id="text-then-orphan-delta",
            ),
        ],
    )
    async def test_tool_events_then_stop_retry_once(self, generation, first_parts):
        tools = _tools()
        provider, events, streams = _provider(
            ("first", first_parts),
            (
                "retry",
                (TextPart(text="\n  Task: done  \n"), StreamDone(stop_reason=StopReason.STOP)),
            ),
        )

        result = await generation(provider, tools=tools)

        # Only retried text survives, with each kind's usual formatting.
        assert result == generation.expected("\n  Task: done  \n")
        assert "partial" not in result
        assert len(provider.calls) == 2
        assert provider.calls[0]["tools"] is tools
        assert provider.calls[1]["tools"] is None
        assert provider.calls[1]["messages"] == provider.calls[0]["messages"]
        assert events == [("stream", 0), ("close", "first"), ("stream", 1), ("close", "retry")]
        assert all(stream.aclose_count == 1 for stream in streams)


class TestBlankStopRetry:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "first_parts",
        [
            pytest.param((StreamDone(stop_reason=StopReason.STOP),), id="no-text"),
            pytest.param(
                (TextPart(text=""), StreamDone(stop_reason=StopReason.STOP)), id="empty-text"
            ),
            pytest.param(
                (TextPart(text="  \n\t "), StreamDone(stop_reason=StopReason.STOP)),
                id="whitespace-text",
            ),
            pytest.param(
                (ThinkPart(think="only thinking"), StreamDone(stop_reason=StopReason.STOP)),
                id="think-only",
            ),
        ],
    )
    async def test_blank_stop_retries_once(self, generation, first_parts):
        tools = _tools()
        provider, events, _ = _provider(
            ("first", first_parts),
            ("retry", (TextPart(text="recovered"), StreamDone(stop_reason=StopReason.STOP))),
        )

        result = await generation(provider, tools=tools)

        assert result == generation.expected("recovered")
        assert len(provider.calls) == 2
        assert provider.calls[0]["tools"] is tools
        assert provider.calls[1]["tools"] is None
        assert events == [("stream", 0), ("close", "first"), ("stream", 1), ("close", "retry")]


class TestFailedRetry:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "retry_parts",
        [
            pytest.param((StreamDone(stop_reason=StopReason.TOOL_USE),), id="retry-tool-use"),
            pytest.param(
                (
                    ToolCallStart(id="c1", name="read", index=0, arguments={}),
                    StreamDone(stop_reason=StopReason.STOP),
                ),
                id="retry-effective-tool-use",
            ),
            pytest.param((StreamDone(stop_reason=StopReason.STOP),), id="retry-blank-stop"),
            pytest.param(
                (TextPart(text="cut"), StreamDone(stop_reason=StopReason.LENGTH)),
                id="retry-length",
            ),
            pytest.param((StreamDone(stop_reason=StopReason.ERROR),), id="retry-error"),
            pytest.param((StreamError(error="retry blew up"),), id="retry-stream-error"),
            pytest.param((TextPart(text="never done"),), id="retry-missing-done"),
        ],
    )
    async def test_failed_retry_raises_without_third_request(self, generation, retry_parts):
        tools = _tools()
        provider, events, streams = _provider(
            ("first", (StreamDone(stop_reason=StopReason.TOOL_USE),)), ("retry", retry_parts)
        )

        with pytest.raises(RuntimeError):
            await generation(provider, tools=tools)

        assert len(provider.calls) == 2
        assert events == [("stream", 0), ("close", "first"), ("stream", 1), ("close", "retry")]
        assert all(stream.aclose_count == 1 for stream in streams)


class TestRetryableOutcomeWithoutTools:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("tools", [None, []], ids=["none", "empty-list"])
    @pytest.mark.parametrize(
        "parts",
        [
            pytest.param((StreamDone(stop_reason=StopReason.TOOL_USE),), id="tool-use"),
            pytest.param(
                (
                    ToolCallStart(id="c1", name="read", index=0, arguments={}),
                    StreamDone(stop_reason=StopReason.STOP),
                ),
                id="effective-tool-use",
            ),
            pytest.param((StreamDone(stop_reason=StopReason.STOP),), id="blank-stop"),
        ],
    )
    async def test_retryable_outcome_raises_after_one_call(self, generation, tools, parts):
        provider, events, streams = _provider(("only", parts))

        with pytest.raises(RuntimeError):
            await generation(provider, tools=tools)

        assert len(provider.calls) == 1
        assert provider.calls[0]["tools"] == tools
        assert events == [("stream", 0), ("close", "only")]
        assert streams[0].aclose_count == 1


class TestNonRetryableOutcomes:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "reason", [StopReason.LENGTH, StopReason.ERROR, StopReason.INTERRUPTED, StopReason.STEER]
    )
    async def test_non_stop_reasons_never_retry(self, generation, reason):
        tools = _tools()
        provider, events, _ = _provider(
            ("only", (TextPart(text="partial"), StreamDone(stop_reason=reason)))
        )

        with pytest.raises(RuntimeError, match=reason.value):
            await generation(provider, tools=tools)

        assert len(provider.calls) == 1
        assert provider.calls[0]["tools"] is tools
        assert events == [("stream", 0), ("close", "only")]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "reason", [StopReason.LENGTH, StopReason.ERROR, StopReason.INTERRUPTED, StopReason.STEER]
    )
    async def test_tool_events_then_non_stop_reason_never_retry(self, generation, reason):
        tools = _tools()
        provider, events, _ = _provider(
            (
                "only",
                (
                    ToolCallStart(id="c1", name="read", index=0, arguments={}),
                    StreamDone(stop_reason=reason),
                ),
            )
        )

        with pytest.raises(RuntimeError):
            await generation(provider, tools=tools)

        assert len(provider.calls) == 1
        assert events == [("stream", 0), ("close", "only")]

    @pytest.mark.asyncio
    async def test_stream_error_never_retries_with_tools(self, generation):
        provider, events, _ = _provider(
            ("only", (TextPart(text="partial"), StreamError(error="provider blew up")))
        )

        with pytest.raises(RuntimeError, match="provider blew up"):
            await generation(provider, tools=_tools())

        assert len(provider.calls) == 1
        assert events == [("stream", 0), ("close", "only")]

    @pytest.mark.asyncio
    async def test_missing_done_never_retries_with_tools(self, generation):
        provider, events, _ = _provider(("only", (TextPart(text="partial"),)))

        with pytest.raises(RuntimeError, match="stream ended without completion"):
            await generation(provider, tools=_tools())

        assert len(provider.calls) == 1
        assert events == [("stream", 0), ("close", "only")]


class TestCancellation:
    @pytest.mark.asyncio
    async def test_cancellation_during_first_stream(self, generation):
        events: list[tuple[str, Any]] = []
        started = asyncio.Event()

        async def _hang() -> AsyncIterator[StreamPart]:
            yield TextPart(text="partial")
            started.set()
            await asyncio.sleep(3600)

        first = _stream(events, "first", iterator=_hang())
        provider = _QueuedProvider([first], events)

        task = asyncio.create_task(generation(provider, tools=_tools()))
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert len(provider.calls) == 1
        assert events == [("stream", 0), ("close", "first")]
        assert first.aclose_count == 1

    @pytest.mark.asyncio
    async def test_cancellation_during_retry(self, generation):
        events: list[tuple[str, Any]] = []
        started = asyncio.Event()

        async def _hang() -> AsyncIterator[StreamPart]:
            yield TextPart(text="partial retry")
            started.set()
            await asyncio.sleep(3600)

        first = _stream(events, "first", StreamDone(stop_reason=StopReason.TOOL_USE))
        retry = _stream(events, "retry", iterator=_hang())
        provider = _QueuedProvider([first, retry], events)

        task = asyncio.create_task(generation(provider, tools=_tools()))
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert len(provider.calls) == 2
        assert events == [("stream", 0), ("close", "first"), ("stream", 1), ("close", "retry")]
        assert all(stream.aclose_count == 1 for stream in (first, retry))


class TestCleanupPreservesFailures:
    @pytest.mark.asyncio
    async def test_first_close_failure_prevents_retry(self, generation):
        events: list[tuple[str, Any]] = []
        first = _stream(events, "first", StreamDone(stop_reason=StopReason.TOOL_USE))
        first.set_close_callback(_raise_close_error)
        retry = _stream(
            events, "retry", TextPart(text="ok"), StreamDone(stop_reason=StopReason.STOP)
        )
        provider = _QueuedProvider([first, retry], events)

        with pytest.raises(RuntimeError) as exc_info:
            await generation(provider, tools=_tools())

        # The close failure turns the retryable outcome into a plain
        # RuntimeError, so the retry is never issued.
        assert not isinstance(exc_info.value, RetryableCompletionError)
        assert "tool_use" in str(exc_info.value)
        assert isinstance(exc_info.value.__cause__, RuntimeError)
        assert str(exc_info.value.__cause__) == "aclose failed"
        assert len(provider.calls) == 1
        assert events == [("stream", 0), ("close", "first")]
        assert first.aclose_count == 1

    @pytest.mark.asyncio
    async def test_retry_close_failure_preserves_stream_error(self, generation):
        events: list[tuple[str, Any]] = []
        first = _stream(events, "first", StreamDone(stop_reason=StopReason.TOOL_USE))
        retry = _stream(events, "retry", StreamError(error="retry blew up"))
        retry.set_close_callback(_raise_close_error)
        provider = _QueuedProvider([first, retry], events)

        with pytest.raises(RuntimeError, match="retry blew up"):
            await generation(provider, tools=_tools())

        assert len(provider.calls) == 2
        assert events == [("stream", 0), ("close", "first"), ("stream", 1), ("close", "retry")]


class TestInterruptSuppressesRetry:
    """``cancel_event`` is checked only on the retry path (Issue #40 review)."""

    @pytest.mark.asyncio
    async def test_interrupt_before_retry_skips_second_request(self):
        events: list[tuple[str, Any]] = []
        cancel_event = asyncio.Event()
        cancel_event.set()
        first = _stream(events, "first", StreamDone(stop_reason=StopReason.TOOL_USE))
        provider = _QueuedProvider([first], events)

        with pytest.raises(RuntimeError, match="Summary generation interrupted"):
            await _generate_summary(provider, tools=_tools(), cancel_event=cancel_event)

        assert len(provider.calls) == 1
        assert events == [("stream", 0), ("close", "first")]
        assert first.aclose_count == 1

    @pytest.mark.asyncio
    async def test_interrupt_during_retry_discards_result(self):
        events: list[tuple[str, Any]] = []
        cancel_event = asyncio.Event()

        async def _retry_parts() -> AsyncIterator[StreamPart]:
            yield TextPart(text="retry text")
            cancel_event.set()
            yield StreamDone(stop_reason=StopReason.STOP)

        first = _stream(events, "first", StreamDone(stop_reason=StopReason.TOOL_USE))
        retry = _stream(events, "retry", iterator=_retry_parts())
        provider = _QueuedProvider([first, retry], events)

        with pytest.raises(RuntimeError, match="Summary generation interrupted"):
            await _generate_summary(provider, tools=_tools(), cancel_event=cancel_event)

        assert len(provider.calls) == 2
        assert provider.calls[1]["tools"] is None
        assert events == [("stream", 0), ("close", "first"), ("stream", 1), ("close", "retry")]
        assert all(stream.aclose_count == 1 for stream in (first, retry))

    @pytest.mark.asyncio
    async def test_unset_event_still_retries(self):
        events: list[tuple[str, Any]] = []
        first = _stream(events, "first", StreamDone(stop_reason=StopReason.TOOL_USE))
        retry = _stream(
            events, "retry", TextPart(text="ok"), StreamDone(stop_reason=StopReason.STOP)
        )
        provider = _QueuedProvider([first, retry], events)

        result = await _generate_summary(provider, tools=_tools(), cancel_event=asyncio.Event())

        assert result == "ok"
        assert len(provider.calls) == 2
        assert events == [("stream", 0), ("close", "first"), ("stream", 1), ("close", "retry")]


class TestRetiredProviderSkipsRetry:
    @pytest.mark.asyncio
    async def test_retired_provider_blocks_retry(self):
        events: list[tuple[str, Any]] = []
        first = _stream(events, "first")
        provider = _QueuedProvider([first], events)

        async def _retire_then_tool_use() -> AsyncIterator[StreamPart]:
            provider.retire_requested = True
            yield StreamDone(stop_reason=StopReason.TOOL_USE)

        first.set_iterator(_retire_then_tool_use())

        with pytest.raises(RuntimeError, match="provider retired before retry"):
            await _generate_summary(provider, tools=_tools())

        assert len(provider.calls) == 1
        assert events == [("stream", 0), ("close", "first")]
        assert first.aclose_count == 1


class _FakeResponseStream:
    """Async-iterable fake for ``client.responses.create`` results."""

    def __init__(
        self,
        events: list[Any],
        log: list[tuple[str, Any]],
        label: str,
        *,
        gate: asyncio.Event | None = None,
        close_error: Exception | None = None,
    ) -> None:
        self._events = list(events)
        self._log = log
        self._label = label
        self._gate = gate
        self.close_error = close_error
        self.close_calls = 0
        self.started = asyncio.Event()

    def __aiter__(self) -> AsyncIterator[Any]:
        return self._iterate()

    async def _iterate(self) -> AsyncIterator[Any]:
        self.started.set()
        if self._gate is not None:
            await self._gate.wait()
        for event in self._events:
            yield event

    async def close(self) -> None:
        self.close_calls += 1
        self._log.append(("close", self._label))
        if self.close_error is not None:
            raise self.close_error


class _FakeResponsesEndpoint:
    def __init__(self, owner: "_FakeResponsesClient") -> None:
        self._owner = owner

    async def create(self, **params: Any) -> _FakeResponseStream:
        self._owner.log.append(("create", self._owner.created))
        self._owner.created += 1
        return self._owner.streams.pop(0)


class _FakeResponsesClient:
    def __init__(self, streams: list[_FakeResponseStream], log: list[tuple[str, Any]]) -> None:
        self.streams = list(streams)
        self.log = log
        self.created = 0
        self.responses = _FakeResponsesEndpoint(self)

    async def close(self) -> None:
        return None


def _sdk_completed(response_id: str = "resp") -> SimpleNamespace:
    return SimpleNamespace(
        type="response.completed",
        response=SimpleNamespace(status="completed", usage=None, id=response_id),
    )


def _sdk_tool_use_stream(log: list[tuple[str, Any]], label: str) -> _FakeResponseStream:
    return _FakeResponseStream(
        [
            SimpleNamespace(
                type="response.output_item.added",
                item=SimpleNamespace(
                    type="function_call", id="item-1", call_id="call-1", name="read", arguments=""
                ),
            ),
            _sdk_completed(f"{label}-resp"),
        ],
        log,
        label,
    )


def _sdk_text_stream(
    log: list[tuple[str, Any]], label: str, text: str = "done"
) -> _FakeResponseStream:
    return _FakeResponseStream(
        [
            SimpleNamespace(type="response.output_text.delta", delta=text),
            _sdk_completed(f"{label}-resp"),
        ],
        log,
        label,
    )


class TestResponsesProviderClosesSdkStream:
    """The real Responses provider must close the SDK stream before a retry."""

    @pytest.mark.asyncio
    async def test_first_sdk_stream_closes_before_retry_request(self, monkeypatch):
        events: list[tuple[str, Any]] = []
        first = _sdk_tool_use_stream(events, "first")
        retry = _sdk_text_stream(events, "retry", text="final answer")
        client = _FakeResponsesClient([first, retry], events)

        provider = OpenAIResponsesProvider(
            ProviderConfig(api_key="test", model="gpt-5", provider="openai-responses")
        )
        monkeypatch.setattr(provider, "_get_client", lambda: client)

        result = await generate_summary(
            [UserMessage(content="ctx")], provider, system_prompt="sys", tools=_tools()
        )

        assert result == "final answer"
        assert client.created == 2
        assert events == [("create", 0), ("close", "first"), ("create", 1), ("close", "retry")]
        assert first.close_calls == 1
        assert retry.close_calls == 1

    @pytest.mark.asyncio
    async def test_tool_use_retry_blocked_when_sdk_close_fails(self, monkeypatch):
        events: list[tuple[str, Any]] = []
        first = _sdk_tool_use_stream(events, "first")
        first.close_error = OSError("sdk close failed")
        retry = _sdk_text_stream(events, "retry")
        client = _FakeResponsesClient([first, retry], events)

        provider = OpenAIResponsesProvider(
            ProviderConfig(api_key="test", model="gpt-5", provider="openai-responses")
        )
        monkeypatch.setattr(provider, "_get_client", lambda: client)

        with pytest.raises(RuntimeError) as exc_info:
            await generate_summary(
                [UserMessage(content="ctx")], provider, system_prompt="sys", tools=_tools()
            )

        # The failed SDK close propagates through aclose as a non-retryable
        # error, so the tool-free retry is never issued.
        assert not isinstance(exc_info.value, RetryableCompletionError)
        assert "tool_use" in str(exc_info.value)
        assert isinstance(exc_info.value.__cause__, OSError)
        assert str(exc_info.value.__cause__) == "sdk close failed"
        assert client.created == 1
        assert events == [("create", 0), ("close", "first")]
        assert first.close_calls == 1

    @pytest.mark.asyncio
    async def test_cancellation_with_failing_sdk_close_still_cancels(self, monkeypatch):
        events: list[tuple[str, Any]] = []
        gate = asyncio.Event()
        stream = _FakeResponseStream([], events, "blocked", gate=gate)
        stream.close_error = OSError("sdk close failed")
        client = _FakeResponsesClient([stream], events)

        provider = OpenAIResponsesProvider(
            ProviderConfig(api_key="test", model="gpt-5", provider="openai-responses")
        )
        monkeypatch.setattr(provider, "_get_client", lambda: client)

        task = asyncio.create_task(
            generate_summary(
                [UserMessage(content="ctx")], provider, system_prompt="sys", tools=_tools()
            )
        )
        await asyncio.wait_for(stream.started.wait(), timeout=5)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        # The close failure must not mask the cancellation.
        assert stream.close_calls == 1
        assert client.created == 1
