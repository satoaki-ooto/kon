import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, cast

import pytest
from conftest import NonSelfClosingStream, non_self_closing_stream, scripted_stream

from kon import config as kon_config
from kon.core.compaction import calculate_request_budget
from kon.core.handoff import format_handoff_prompt, generate_handoff_prompt
from kon.core.types import (
    AssistantMessage,
    InstructionMessage,
    StopReason,
    StreamDone,
    StreamError,
    StreamPart,
    TextContent,
    TextPart,
    ThinkPart,
    ToolCallDelta,
    ToolCallStart,
    UserMessage,
)
from kon.llm.base import LLMStream
from kon.llm.providers.mock import MockProvider
from kon.loop import build_system_prompt
from kon.runtime import ConversationRuntime
from kon.session import CustomMessageEntry, Session
from kon.tools import ReadTool, get_tool_definitions
from kon.ui.app import Kon
from kon.ui.autocomplete import SlashCommand
from kon.ui.commands import CommandsMixin


def _assistant(text: str) -> AssistantMessage:
    return AssistantMessage(content=[TextContent(text=text)], stop_reason=StopReason.STOP)


def _recording_provider(monkeypatch, text: str = "Task: handoff result"):
    """MockProvider whose stream() records kwargs and returns a STOP text stream."""
    provider = MockProvider()
    requests = []

    async def _stream(
        messages, *, system_prompt=None, tools=None, temperature=None, max_tokens=None
    ):
        requests.append(
            {
                "messages": messages,
                "system_prompt": system_prompt,
                "tools": tools,
                "max_tokens": max_tokens,
            }
        )
        return scripted_stream(TextPart(text=text), StreamDone(stop_reason=StopReason.STOP))

    monkeypatch.setattr(provider, "stream", _stream)
    return provider, requests


class _FakeInfoBar:
    def __init__(self) -> None:
        self.tokens_calls: list[tuple[int, int, int, int]] = []
        self.file_changes_calls: list[dict[str, tuple[int, int]]] = []
        self.thinking_levels: list[str] = []

    def set_tokens(self, input_t: int, output_t: int, context_t: int, cache_t: int) -> None:
        self.tokens_calls.append((input_t, output_t, context_t, cache_t))

    def set_file_changes(self, file_changes: dict[str, tuple[int, int]]) -> None:
        self.file_changes_calls.append(file_changes)

    def set_thinking_level(self, level: str) -> None:
        self.thinking_levels.append(level)


class _FakeStatusLine:
    def __init__(self) -> None:
        self.reset_calls = 0

    def reset(self) -> None:
        self.reset_calls += 1


class _FakeAgent:
    """Agent stand-in recording apply_context calls."""

    def __init__(self, session: Session) -> None:
        self.system_prompt = "system"
        self.session = session
        self.context = SimpleNamespace(agents_files=[], skills=[])
        self.context_calls: list[tuple[Any, str]] = []

    def apply_context(self, context: Any, system_prompt: str) -> None:
        self.context = context
        self.system_prompt = system_prompt
        self.context_calls.append((context, system_prompt))


class _TestCommandsApp(CommandsMixin):
    # Exercise the real slash-command sync against the recording input box.
    _registered_slash_skills: Any = Kon._registered_slash_skills
    _sync_slash_commands: Any = Kon._sync_slash_commands

    def __init__(
        self,
        session: Session,
        provider: MockProvider,
        chat,
        input_box,
        info_bar: _FakeInfoBar | None = None,
        status_line: _FakeStatusLine | None = None,
        cwd: str = "/test/project",
    ) -> None:
        self._cwd = cwd
        self._thinking_level = "high"
        self._model = "mock-model"
        self._model_provider = "mock"
        self._api_key = None
        self._provider = provider
        self._session = session
        self._agent = _FakeAgent(session)
        self._is_running = False
        self._tools = []
        self._runtime = ConversationRuntime(
            cwd=self._cwd,
            model=self._model,
            model_provider=self._model_provider,
            api_key=self._api_key,
            base_url=None,
            thinking_level=self._thinking_level,
            tools=self._tools,
        )
        self._runtime.provider = self._provider
        self._runtime.session = self._session
        self._runtime.agent = self._agent  # ty: ignore[invalid-assignment]
        self._chat = chat
        self._input_box = input_box
        self._info_bar = info_bar or _FakeInfoBar()
        self._status_line = status_line or _FakeStatusLine()

    def query_one(self, selector: str, cls):
        if selector == "#chat-log":
            return self._chat
        if selector == "#info-bar":
            return self._info_bar
        if selector == "#status-line":
            return self._status_line
        if selector == "#input-box":
            return self._input_box
        raise AssertionError(selector)

    def run_worker(self, coro, exclusive=False):
        return coro

    def _sync_runtime_state(self) -> None:
        self._model = self._runtime.model
        self._model_provider = self._runtime.model_provider
        self._thinking_level = self._runtime.thinking_level
        self._provider = self._runtime.provider
        self._session = self._runtime.session
        self._agent = self._runtime.agent

    def _render_session_entries(self, session: Session) -> None:
        return None


class _FakeChat:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self.infos: list[str] = []
        self.statuses: list[str] = []

    def add_info_message(self, message: str, error: bool = False, warning: bool = False) -> None:
        if error:
            self.errors.append(message)
        else:
            self.infos.append(message)

    def show_status(self, message: str) -> None:
        self.statuses.append(message)

    def show_spinner_status(self, message: str) -> None:
        self.statuses.append(message)

    async def remove_all_children(self) -> None:
        return None

    def add_session_info(self, version: str) -> None:
        return None

    def add_loaded_resources(self, context_paths, skills, tools) -> None:
        return None

    def add_handoff_link_message(
        self, label: str, target_session_id: str, query: str, direction: Literal["back", "forward"]
    ) -> None:
        return None


class _FakeInput:
    def __init__(self) -> None:
        self.cleared = False
        self.inserted = ""
        self.focused = False
        self.commands: list[SlashCommand] = []
        self.commands_calls: list[list[SlashCommand]] = []

    def clear(self) -> None:
        self.cleared = True

    def insert(self, text: str) -> None:
        self.inserted = text

    def focus(self) -> None:
        self.focused = True

    def set_commands(self, commands: list[SlashCommand]) -> None:
        self.commands = commands
        self.commands_calls.append(commands)


@pytest.mark.asyncio
async def test_generate_handoff_prompt_uses_query_and_messages(monkeypatch):
    provider = MockProvider()
    captured = {}

    async def _fake_stream(
        messages, *, system_prompt=None, tools=None, temperature=None, max_tokens=None
    ):
        captured["messages"] = messages
        captured["system_prompt"] = system_prompt
        captured["tools"] = tools
        captured["max_tokens"] = max_tokens

        async def _iter():
            yield TextPart(text="Task: Continue")
            yield StreamDone(stop_reason=StopReason.STOP)

        stream = LLMStream()
        stream.set_iterator(_iter())
        return stream

    monkeypatch.setattr(provider, "stream", _fake_stream)

    result = await generate_handoff_prompt(
        [UserMessage(content="we changed auth")],
        provider,
        system_prompt="sys",
        query="ship phase 2",
    )

    assert result == "Task: Continue"
    assert captured["system_prompt"] == "sys"
    assert captured["tools"] is None
    assert captured["max_tokens"] is None
    assert len(captured["messages"]) == 2
    assert captured["messages"][-1].content == format_handoff_prompt("ship phase 2")


@pytest.mark.asyncio
@pytest.mark.parametrize("max_tokens", [512, None])
async def test_generate_handoff_prompt_forwards_max_tokens_and_defaults_tools_none(
    monkeypatch, max_tokens
):
    provider = MockProvider()
    captured = {}

    async def _fake_stream(
        messages, *, system_prompt=None, tools=None, temperature=None, max_tokens=None
    ):
        captured["tools"] = tools
        captured["max_tokens"] = max_tokens

        async def _iter():
            yield TextPart(text="Task: Continue")
            yield StreamDone(stop_reason=StopReason.STOP)

        stream = LLMStream()
        stream.set_iterator(_iter())
        return stream

    monkeypatch.setattr(provider, "stream", _fake_stream)

    await generate_handoff_prompt(
        [UserMessage(content="ctx")],
        provider,
        system_prompt="sys",
        query="ship it",
        max_tokens=max_tokens,
    )

    assert captured["tools"] is None
    assert captured["max_tokens"] == max_tokens


class TestGenerateHandoffPromptStreamCompletion:
    @pytest.mark.asyncio
    async def test_stop_completion_strips_whitespace(self, provider_returning_stream):
        stream = scripted_stream(
            TextPart(text="\n  Task: Continue phase two\n\n"),
            StreamDone(stop_reason=StopReason.STOP),
        )
        provider = provider_returning_stream(stream)

        result = await generate_handoff_prompt(
            [UserMessage(content="ctx")], provider, system_prompt="sys", query="ship it"
        )

        assert result == "Task: Continue phase two"
        assert stream.aclose_count == 1

    @pytest.mark.asyncio
    async def test_stop_completion_ignores_parts_after_done(self, provider_returning_stream):
        stream = scripted_stream(
            TextPart(text="done"), StreamDone(stop_reason=StopReason.STOP), TextPart(text="LATE")
        )
        provider = provider_returning_stream(stream)

        result = await generate_handoff_prompt(
            [UserMessage(content="ctx")], provider, system_prompt="sys", query="ship it"
        )

        assert result == "done"
        assert stream.aclose_count == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "reason",
        [
            StopReason.LENGTH,
            StopReason.ERROR,
            StopReason.TOOL_USE,
            StopReason.INTERRUPTED,
            StopReason.STEER,
        ],
    )
    async def test_non_stop_completion_rejected(
        self, provider_returning_stream, reason: StopReason
    ):
        stream = scripted_stream(TextPart(text="partial prompt"), StreamDone(stop_reason=reason))
        provider = provider_returning_stream(stream)

        with pytest.raises(RuntimeError, match=reason.value):
            await generate_handoff_prompt(
                [UserMessage(content="ctx")], provider, system_prompt="sys", query="ship it"
            )

        assert stream.aclose_count == 1

    @pytest.mark.asyncio
    async def test_tool_use_after_tool_parts_rejected(self, provider_returning_stream):
        stream = scripted_stream(
            TextPart(text="partial"),
            ToolCallStart(id="call-1", name="read", index=0, arguments={}),
            ToolCallDelta(index=0, arguments_delta='{"path": "f"}'),
            StreamDone(stop_reason=StopReason.TOOL_USE),
        )
        provider = provider_returning_stream(stream)

        with pytest.raises(RuntimeError, match="tool_use"):
            await generate_handoff_prompt(
                [UserMessage(content="ctx")], provider, system_prompt="sys", query="ship it"
            )

        assert stream.aclose_count == 1

    @pytest.mark.asyncio
    async def test_missing_stream_done_rejected(self, provider_returning_stream):
        stream = non_self_closing_stream(TextPart(text="partial prompt"))
        provider = provider_returning_stream(stream)

        with pytest.raises(RuntimeError, match="stream ended without completion"):
            await generate_handoff_prompt(
                [UserMessage(content="ctx")], provider, system_prompt="sys", query="ship it"
            )

        assert stream.aclose_count == 1

    @pytest.mark.asyncio
    async def test_stream_error_rejected(self, provider_returning_stream):
        stream = scripted_stream(TextPart(text="partial"), StreamError(error="provider blew up"))
        provider = provider_returning_stream(stream)

        with pytest.raises(RuntimeError, match="provider blew up"):
            await generate_handoff_prompt(
                [UserMessage(content="ctx")], provider, system_prompt="sys", query="ship it"
            )

        assert stream.aclose_count == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "parts",
        [
            (),
            (TextPart(text=""),),
            (TextPart(text="  \n\t "),),
            (ThinkPart(think="only thinking"),),
        ],
    )
    async def test_blank_response_rejected(
        self, provider_returning_stream, parts: tuple[StreamPart, ...]
    ):
        stream = scripted_stream(*parts, StreamDone(stop_reason=StopReason.STOP))
        provider = provider_returning_stream(stream)

        with pytest.raises(RuntimeError, match="empty response"):
            await generate_handoff_prompt(
                [UserMessage(content="ctx")], provider, system_prompt="sys", query="ship it"
            )

        assert stream.aclose_count == 1

    @pytest.mark.asyncio
    async def test_cancellation_propagates_and_closes_stream(self, provider_returning_stream):
        started = asyncio.Event()

        async def _hang() -> AsyncIterator[StreamPart]:
            yield TextPart(text="partial")
            started.set()
            await asyncio.sleep(3600)

        stream = NonSelfClosingStream()
        stream.set_iterator(_hang())
        provider = provider_returning_stream(stream)

        task = asyncio.create_task(
            generate_handoff_prompt(
                [UserMessage(content="ctx")], provider, system_prompt="sys", query="ship it"
            )
        )
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert stream.aclose_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "parts",
    [
        (TextPart(text="partial prompt"),),
        (TextPart(text="partial prompt"), StreamDone(stop_reason=StopReason.LENGTH)),
        (TextPart(text="  \n\t "), StreamDone(stop_reason=StopReason.STOP)),
        (TextPart(text="partial"), StreamError(error="provider blew up")),
    ],
)
async def test_create_handoff_generation_failure_preserves_source_session(monkeypatch, parts):
    session = Session.in_memory("/test/project", provider="mock", model_id="mock-model")
    session.append_message(UserMessage(content="fix bug"))
    session.append_message(_assistant("done"))
    entries_before = list(session.entries)

    stream = non_self_closing_stream(*parts)
    provider = MockProvider()

    async def _stream(*args, **kwargs):
        return stream

    monkeypatch.setattr(provider, "stream", _stream)
    app = _TestCommandsApp(
        session=session, provider=provider, chat=_FakeChat(), input_box=_FakeInput()
    )
    runtime = app._runtime

    create_calls = 0
    original_create = Session.create

    def _spy_create(*args, **kwargs):
        nonlocal create_calls
        create_calls += 1
        return original_create(*args, **kwargs)

    monkeypatch.setattr(Session, "create", _spy_create)

    with pytest.raises(RuntimeError, match="Handoff generation failed"):
        await runtime.create_handoff("implement phase two")

    assert runtime.session is session
    assert app._agent.session is session
    assert session.entries == entries_before
    assert stream.aclose_count == 1
    assert create_calls == 0
    assert not any(
        isinstance(e, CustomMessageEntry) and e.custom_type == "handoff_forward_link"
        for e in session.entries
    )


@pytest.mark.asyncio
async def test_create_handoff_rejects_retry_on_retired_provider(monkeypatch, session_dir):
    source = Session.create("/test/project", provider="mock", model_id="mock-model")
    source.append_message(UserMessage(content="fix bug"))
    source.append_message(_assistant("done"))
    source_path = source.session_file
    assert source_path is not None
    source_bytes = source_path.read_bytes()
    original_entries = list(source.entries)

    provider = MockProvider()
    calls = []
    tools_args = []
    streams = []

    async def _stream(messages, **kwargs):
        calls.append(messages)
        tools_args.append(kwargs.get("tools"))
        stream = NonSelfClosingStream()
        streams.append(stream)

        async def _parts():
            await provider.aclose()
            yield StreamDone(stop_reason=StopReason.TOOL_USE)

        stream.set_iterator(_parts())
        return stream

    monkeypatch.setattr(provider, "stream", _stream)
    app = _TestCommandsApp(
        session=source, provider=provider, chat=_FakeChat(), input_box=_FakeInput()
    )
    app._tools.append(ReadTool())

    create_calls = 0
    original_create = Session.create

    def _spy_create(*args, **kwargs):
        nonlocal create_calls
        create_calls += 1
        return original_create(*args, **kwargs)

    monkeypatch.setattr(Session, "create", _spy_create)

    with pytest.raises(RuntimeError, match="provider retired before retry"):
        await app._runtime.create_handoff("implement phase two")

    assert len(calls) == 1
    assert tools_args == [get_tool_definitions(app._tools)]
    assert all(stream.aclose_count == 1 for stream in streams)
    assert create_calls == 0
    assert app._runtime.session is source
    assert source.entries == original_entries
    assert source_path.read_bytes() == source_bytes
    assert not any(
        isinstance(e, CustomMessageEntry) and e.custom_type == "handoff_forward_link"
        for e in source.all_entries
    )


@pytest.mark.asyncio
async def test_do_handoff_creates_link_entries_and_prefills_prompt(monkeypatch, session_dir):
    session = Session.in_memory("/test/project", provider="mock", model_id="mock-model")
    session.append_message(UserMessage(content="fix bug"))
    session.append_message(_assistant("done"))

    provider = MockProvider()
    chat = _FakeChat()
    input_box = _FakeInput()
    app = _TestCommandsApp(session=session, provider=provider, chat=chat, input_box=input_box)

    async def _fake_handoff(
        messages, _provider_obj, system_prompt, query, max_tokens=None, tools=None
    ):
        return "Task: Implement phase two"

    monkeypatch.setattr("kon.runtime.generate_handoff_prompt", _fake_handoff)

    original_session = app._session
    assert original_session is not None

    await app._do_handoff("implement phase two")

    assert app._session is not None
    assert app._session.id != original_session.id
    assert app._runtime.session is app._session
    assert app._agent.session is app._session
    assert input_box.cleared is True
    assert input_box.inserted == "Task: Implement phase two"
    assert input_box.focused is True

    new_custom_entries = [e for e in app._session.entries if isinstance(e, CustomMessageEntry)]
    assert any(e.custom_type == app.HANDOFF_BACKLINK_TYPE for e in new_custom_entries)

    original_custom_entries = [
        e for e in original_session.entries if isinstance(e, CustomMessageEntry)
    ]
    assert any(e.custom_type == app.HANDOFF_FORWARD_LINK_TYPE for e in original_custom_entries)


def test_append_custom_message_persisted_in_memory_session():
    session = Session.in_memory("/test/project")
    entry_id = session.append_custom_message_persisted(
        "handoff_forward_link",
        "Handoff to abc12345",
        display=False,
        details={"target_session_id": "abc12345"},
    )

    entry = session.get_entry(entry_id)
    assert isinstance(entry, CustomMessageEntry)
    assert entry.custom_type == "handoff_forward_link"
    assert session.leaf_id == entry_id


@pytest.mark.asyncio
async def test_handoff_sends_compacted_view_after_two_compactions(session_dir, monkeypatch):
    source = Session.in_memory("/test/project", provider="mock", model_id="mock-model")
    source.append_message(UserMessage(content="raw question one"))
    source.append_message(_assistant("raw answer one"))
    leaf_one = source.leaf_id
    source.append_compaction(
        summary="summary one", kept_from_entry_id=leaf_one or "", tokens_before=100
    )
    source.append_message(UserMessage(content="raw question two"))
    source.append_message(_assistant("raw answer two"))
    leaf_two = source.leaf_id
    source.append_compaction(
        summary="summary two", kept_from_entry_id=leaf_two or "", tokens_before=200
    )
    source.append_message(UserMessage(content="retained question"))
    source.append_message(_assistant("retained answer"))
    source.append_message(UserMessage(content="latest question"))

    provider, requests = _recording_provider(monkeypatch)
    app = _TestCommandsApp(
        session=source, provider=provider, chat=_FakeChat(), input_box=_FakeInput()
    )

    result = await app._runtime.create_handoff("finish the feature")

    expected_view = [
        UserMessage(content="What did we do so far?"),
        _assistant("summary two"),
        UserMessage(content="retained question"),
        _assistant("retained answer"),
        UserMessage(content="latest question"),
    ]
    assert requests[0]["messages"] == [
        *expected_view,
        InstructionMessage(content=format_handoff_prompt("finish the feature")),
    ]
    sent_repr = repr(requests[0]["messages"])
    assert "raw question one" not in sent_repr
    assert "raw answer one" not in sent_repr
    assert "raw question two" not in sent_repr
    assert "raw answer two" not in sent_repr
    assert "summary one" not in sent_repr
    assert result.prompt == "Task: handoff result"


@pytest.mark.asyncio
async def test_handoff_sends_active_branch_messages_when_uncompacted(session_dir, monkeypatch):
    source = Session.in_memory("/test/project", provider="mock", model_id="mock-model")
    source.append_message(UserMessage(content="first question"))
    source.append_message(_assistant("first answer"))
    source.append_message(UserMessage(content="second question"))
    source.append_message(_assistant("second answer"))

    provider, requests = _recording_provider(monkeypatch)
    app = _TestCommandsApp(
        session=source, provider=provider, chat=_FakeChat(), input_box=_FakeInput()
    )

    await app._runtime.create_handoff("goal")

    assert requests[0]["messages"] == [
        UserMessage(content="first question"),
        _assistant("first answer"),
        UserMessage(content="second question"),
        _assistant("second answer"),
        InstructionMessage(content=format_handoff_prompt("goal")),
    ]


@pytest.mark.asyncio
async def test_handoff_clamps_max_tokens_for_long_query(session_dir, monkeypatch):
    source = Session.in_memory("/test/project", provider="mock", model_id="mock-model")
    source.append_message(UserMessage(content="fix bug"))
    source.append_message(_assistant("done"))
    view = source.messages
    entries = list(source.active_entries)

    provider, requests = _recording_provider(monkeypatch)
    app = _TestCommandsApp(
        session=source, provider=provider, chat=_FakeChat(), input_box=_FakeInput()
    )

    query = "implement phase two " + "x" * 12_000
    instruction = format_handoff_prompt(query)
    probe = calculate_request_budget(
        active_entries=entries,
        view_messages=view,
        instruction=instruction,
        context_window=None,
        provider_max_tokens=None,
        buffer_tokens=kon_config.compaction.buffer_tokens,
        system_prompt="system",
        tools=None,
    )
    remaining = 500
    window = probe.input_estimate + 256 + remaining
    app._runtime.context_window = window

    await app._runtime.create_handoff(query)

    expected = calculate_request_budget(
        active_entries=entries,
        view_messages=view,
        instruction=instruction,
        context_window=window,
        provider_max_tokens=provider.config.max_tokens,
        buffer_tokens=kon_config.compaction.buffer_tokens,
        system_prompt="system",
        tools=None,
    )
    assert expected.max_tokens == remaining
    assert expected.max_tokens < provider.config.max_tokens
    assert expected.input_estimate + expected.max_tokens + 256 <= window
    assert requests[0]["max_tokens"] == remaining
    assert requests[0]["tools"] is None
    assert requests[0]["messages"][-1].content == instruction


@pytest.mark.asyncio
async def test_handoff_budgets_and_sends_active_tools(session_dir, monkeypatch):
    source = Session.in_memory("/test/project", provider="mock", model_id="mock-model")
    source.append_message(UserMessage(content="fix bug"))
    source.append_message(_assistant("done"))
    view = source.messages
    entries = list(source.active_entries)

    tool = ReadTool()
    tool_defs = get_tool_definitions([tool])
    provider, requests = _recording_provider(monkeypatch)
    provider.config.max_tokens = 0
    app = _TestCommandsApp(
        session=source, provider=provider, chat=_FakeChat(), input_box=_FakeInput()
    )
    app._runtime.tools = [tool]

    instruction = format_handoff_prompt("ship it")
    probe = calculate_request_budget(
        active_entries=entries,
        view_messages=view,
        instruction=instruction,
        context_window=None,
        provider_max_tokens=None,
        buffer_tokens=kon_config.compaction.buffer_tokens,
        system_prompt="system",
        tools=tool_defs,
    )
    app._runtime.context_window = probe.input_estimate + 256 + 3000

    await app._runtime.create_handoff("ship it")

    expected = calculate_request_budget(
        active_entries=entries,
        view_messages=view,
        instruction=instruction,
        context_window=app._runtime.context_window,
        provider_max_tokens=provider.config.max_tokens,
        buffer_tokens=kon_config.compaction.buffer_tokens,
        system_prompt="system",
        tools=tool_defs,
    )
    without_tools = calculate_request_budget(
        active_entries=entries,
        view_messages=view,
        instruction=instruction,
        context_window=app._runtime.context_window,
        provider_max_tokens=provider.config.max_tokens,
        buffer_tokens=kon_config.compaction.buffer_tokens,
        system_prompt="system",
        tools=None,
    )
    assert expected.max_tokens != without_tools.max_tokens
    assert requests[0]["max_tokens"] == expected.max_tokens
    assert requests[0]["tools"] == tool_defs


@pytest.mark.asyncio
async def test_handoff_max_tokens_none_when_context_window_unknown(session_dir, monkeypatch):
    source = Session.in_memory("/test/project", provider="mock", model_id="mock-model")
    source.append_message(UserMessage(content="fix bug"))
    source.append_message(_assistant("done"))

    provider, requests = _recording_provider(monkeypatch)
    app = _TestCommandsApp(
        session=source, provider=provider, chat=_FakeChat(), input_box=_FakeInput()
    )
    monkeypatch.setattr(ConversationRuntime, "_resolve_context_window", lambda self: None)

    await app._runtime.create_handoff("goal")

    assert requests[0]["max_tokens"] is None


@pytest.mark.asyncio
async def test_handoff_max_tokens_none_when_context_window_exhausted(session_dir, monkeypatch):
    source = Session.in_memory("/test/project", provider="mock", model_id="mock-model")
    source.append_message(UserMessage(content="fix bug"))
    source.append_message(_assistant("done"))

    provider, requests = _recording_provider(monkeypatch)
    app = _TestCommandsApp(
        session=source, provider=provider, chat=_FakeChat(), input_box=_FakeInput()
    )
    app._runtime.context_window = 100

    await app._runtime.create_handoff("goal")

    assert requests[0]["max_tokens"] is None


@pytest.mark.asyncio
async def test_do_handoff_persists_destination_before_source_and_switches(
    session_dir, monkeypatch
):
    source = Session.create("/test/project", provider="mock", model_id="mock-model")
    source.append_message(UserMessage(content="fix bug"))
    source.append_message(_assistant("done"))
    source_path = source.session_file
    assert source_path is not None
    source_bytes = source_path.read_bytes()

    provider, requests = _recording_provider(monkeypatch)
    chat = _FakeChat()
    input_box = _FakeInput()
    status_line = _FakeStatusLine()
    app = _TestCommandsApp(
        session=source, provider=provider, chat=chat, input_box=input_box, status_line=status_line
    )

    saves: list[Session] = []
    real_ensure = Session.ensure_persisted

    def _recording_ensure(self: Session) -> None:
        saves.append(self)
        real_ensure(self)
        if self is source:
            # The destination file must already be confirmed on disk.
            assert len(saves) == 2
            destination = saves[0]
            assert destination is not source
            assert destination.session_file is not None
            assert "handoff_backlink" in destination.session_file.read_text()

    monkeypatch.setattr(Session, "ensure_persisted", _recording_ensure)

    await app._do_handoff("implement phase two")

    destination = app._session
    assert destination is not None and destination is not source
    assert app._runtime.session is destination
    assert app._agent.session is destination
    assert provider.config.session_id == destination.id
    assert saves == [destination, source]
    assert input_box.cleared is True
    assert input_box.inserted == "Task: handoff result"
    assert input_box.focused is True
    assert chat.statuses[-1] == "Handoff ready"
    assert status_line.reset_calls == 1

    assert requests[0]["messages"] == [
        UserMessage(content="fix bug"),
        _assistant("done"),
        InstructionMessage(content=format_handoff_prompt("implement phase two")),
    ]

    assert destination.session_file is not None
    saved_destination = Session.load(destination.session_file)
    backlinks = [
        e
        for e in saved_destination.all_entries
        if isinstance(e, CustomMessageEntry) and e.custom_type == "handoff_backlink"
    ]
    assert len(backlinks) == 1
    assert backlinks[0].details == {"target_session_id": source.id, "query": "implement phase two"}

    saved_source = Session.load(source_path)
    forward_links = [
        e
        for e in saved_source.all_entries
        if isinstance(e, CustomMessageEntry) and e.custom_type == "handoff_forward_link"
    ]
    assert len(forward_links) == 1
    assert forward_links[0].details == {
        "target_session_id": destination.id,
        "query": "implement phase two",
    }
    assert source_path.read_bytes().startswith(source_bytes)


@pytest.mark.asyncio
async def test_do_handoff_destination_save_failure_keeps_source(session_dir, monkeypatch):
    source = Session.create("/test/project", provider="mock", model_id="mock-model")
    source.append_message(UserMessage(content="fix bug"))
    source.append_message(_assistant("done"))
    source_path = source.session_file
    assert source_path is not None
    source_bytes = source_path.read_bytes()
    original_entries = list(source.entries)
    original_leaf = source.leaf_id

    provider, requests = _recording_provider(monkeypatch)
    chat = _FakeChat()
    input_box = _FakeInput()
    status_line = _FakeStatusLine()
    app = _TestCommandsApp(
        session=source, provider=provider, chat=chat, input_box=input_box, status_line=status_line
    )
    assert app._agent.session is source

    real_ensure = Session.ensure_persisted

    def _fail_destination(self: Session) -> None:
        if self is not source:
            raise OSError("destination volume full")
        real_ensure(self)

    monkeypatch.setattr(Session, "ensure_persisted", _fail_destination)

    await app._do_handoff("implement phase two")

    assert len(requests) == 1
    assert chat.errors == ["Handoff failed: destination volume full"]
    assert chat.statuses[-1] == "Handoff failed"
    assert app._session is source
    assert app._runtime.session is source
    assert app._agent.session is source
    assert source.entries == original_entries
    assert source.leaf_id == original_leaf
    assert source_path.read_bytes() == source_bytes
    assert not input_box.cleared and input_box.inserted == ""
    assert status_line.reset_calls == 0
    assert len(list(session_dir.glob("*.jsonl"))) == 1


@pytest.mark.asyncio
async def test_do_handoff_source_link_failure_flushed_rolls_back(session_dir, monkeypatch):
    source = Session.create("/test/project", provider="mock", model_id="mock-model")
    source.append_message(UserMessage(content="fix bug"))
    source.append_message(_assistant("done"))
    source_path = source.session_file
    assert source_path is not None
    source_bytes = source_path.read_bytes()
    original_entries = list(source.entries)
    original_leaf = source.leaf_id

    provider, requests = _recording_provider(monkeypatch)
    chat = _FakeChat()
    input_box = _FakeInput()
    status_line = _FakeStatusLine()
    app = _TestCommandsApp(
        session=source, provider=provider, chat=chat, input_box=input_box, status_line=status_line
    )

    real_open = open

    def _fail_source_append(file, mode="r", *args, **kwargs):
        if mode == "a" and str(file) == str(source_path):
            raise OSError("injected append failure")
        return real_open(file, mode, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr("builtins.open", _fail_source_append)
        await app._do_handoff("implement phase two")

    assert len(requests) == 1
    assert chat.errors == ["Handoff failed: injected append failure"]
    assert chat.statuses[-1] == "Handoff failed"
    assert app._session is source
    assert app._runtime.session is source
    assert app._agent.session is source
    assert source.entries == original_entries
    assert source.leaf_id == original_leaf
    assert source_path.read_bytes() == source_bytes
    assert not any(
        isinstance(e, CustomMessageEntry) and e.custom_type == "handoff_forward_link"
        for e in source.all_entries
    )
    assert not input_box.cleared and input_box.inserted == ""
    assert status_line.reset_calls == 0

    # A later successful save must not publish the rolled-back forward link.
    source.append_message(UserMessage(content="later question"))
    source.ensure_persisted()
    assert "handoff_forward_link" not in source_path.read_text()
    saved = Session.load(source_path)
    assert saved.entries == [*original_entries, source.entries[-1]]
    assert not any(
        isinstance(e, CustomMessageEntry) and e.custom_type == "handoff_forward_link"
        for e in saved.all_entries
    )


@pytest.mark.asyncio
async def test_do_handoff_source_link_failure_unflushed_rolls_back(session_dir, monkeypatch):
    source = Session.create("/test/project", provider="mock", model_id="mock-model")
    source.append_message(UserMessage(content="only a question"))
    source_path = source.session_file
    assert source_path is not None
    assert not source_path.exists()
    original_entries = list(source.entries)
    original_leaf = source.leaf_id

    provider, requests = _recording_provider(monkeypatch)
    chat = _FakeChat()
    input_box = _FakeInput()
    status_line = _FakeStatusLine()
    app = _TestCommandsApp(
        session=source, provider=provider, chat=chat, input_box=input_box, status_line=status_line
    )

    real_open = open

    def _fail_source_write(file, mode="r", *args, **kwargs):
        # Confirmed initial writes publish via a sibling ".tmp" file renamed
        # onto source_path, so the temp write must fail too.
        path = Path(file)
        is_source_tmp = (
            path.parent == source_path.parent
            and path.name.startswith(f".{source_path.name}.")
            and path.name.endswith(".tmp")
        )
        if mode == "w" and (path == source_path or is_source_tmp):
            raise OSError("injected write failure")
        return real_open(file, mode, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr("builtins.open", _fail_source_write)
        await app._do_handoff("implement phase two")

    assert len(requests) == 1
    assert chat.errors == ["Handoff failed: injected write failure"]
    assert chat.statuses[-1] == "Handoff failed"
    assert app._session is source
    assert app._runtime.session is source
    assert app._agent.session is source
    assert source.entries == original_entries
    assert source.leaf_id == original_leaf
    assert not source_path.exists()
    assert not any(
        isinstance(e, CustomMessageEntry) and e.custom_type == "handoff_forward_link"
        for e in source.all_entries
    )
    assert not input_box.cleared and input_box.inserted == ""
    assert status_line.reset_calls == 0

    # A later successful save persists prior entries plus new messages only.
    source.append_message(UserMessage(content="later question"))
    source.ensure_persisted()
    assert "handoff_forward_link" not in source_path.read_text()
    saved = Session.load(source_path)
    assert saved.entries == [*original_entries, source.entries[-1]]
    assert not any(
        isinstance(e, CustomMessageEntry) and e.custom_type == "handoff_forward_link"
        for e in saved.all_entries
    )


@pytest.mark.asyncio
async def test_do_handoff_cancellation_leaves_source_unchanged(
    session_dir, monkeypatch, provider_returning_stream
):
    source = Session.in_memory("/test/project", provider="mock", model_id="mock-model")
    source.append_message(UserMessage(content="fix bug"))
    source.append_message(_assistant("done"))
    original_entries = list(source.entries)

    started = asyncio.Event()

    async def _hang() -> AsyncIterator[StreamPart]:
        yield TextPart(text="partial")
        started.set()
        await asyncio.sleep(3600)

    stream = NonSelfClosingStream()
    stream.set_iterator(_hang())
    provider = provider_returning_stream(stream)
    chat = _FakeChat()
    input_box = _FakeInput()
    app = _TestCommandsApp(session=source, provider=provider, chat=chat, input_box=input_box)

    create_calls = 0
    original_create = Session.create

    def _spy_create(*args, **kwargs):
        nonlocal create_calls
        create_calls += 1
        return original_create(*args, **kwargs)

    monkeypatch.setattr(Session, "create", _spy_create)

    task = asyncio.create_task(app._do_handoff("implement phase two"))
    await asyncio.wait_for(started.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert stream.aclose_count == 1
    assert app._session is source
    assert app._runtime.session is source
    assert app._agent.session is source
    assert source.entries == original_entries
    assert create_calls == 0
    assert not input_box.cleared and input_box.inserted == ""
    assert chat.errors == []


@pytest.mark.asyncio
async def test_handle_handoff_command_accepts_summary_only_session(session_dir, monkeypatch):
    source = Session.create("/test/project", provider="mock", model_id="mock-model")
    source.append_compaction(summary="we fixed auth", kept_from_entry_id=None, tokens_before=100)
    assert source.all_messages == []
    assert source.messages == [
        UserMessage(content="What did we do so far?"),
        _assistant("we fixed auth"),
    ]

    provider, requests = _recording_provider(monkeypatch)
    chat = _FakeChat()
    input_box = _FakeInput()
    app = _TestCommandsApp(session=source, provider=provider, chat=chat, input_box=input_box)

    workers = []

    def _capture_worker(coro, exclusive=False):
        workers.append(coro)

    monkeypatch.setattr(app, "run_worker", _capture_worker)

    app._handle_handoff_command("implement phase two")

    assert chat.statuses[-1] == "Creating handoff..."
    assert len(workers) == 1
    await workers[0]

    assert requests[0]["messages"] == [
        UserMessage(content="What did we do so far?"),
        _assistant("we fixed auth"),
        InstructionMessage(content=format_handoff_prompt("implement phase two")),
    ]
    assert app._session is not source
    assert input_box.inserted == "Task: handoff result"
    assert input_box.focused is True
    assert chat.statuses[-1] == "Handoff ready"


def test_handle_handoff_command_rejects_empty_session(session_dir, monkeypatch):
    source = Session.create("/test/project", provider="mock", model_id="mock-model")
    provider, requests = _recording_provider(monkeypatch)
    chat = _FakeChat()
    app = _TestCommandsApp(session=source, provider=provider, chat=chat, input_box=_FakeInput())

    workers = []

    def _capture_worker(coro, exclusive=False):
        workers.append(coro)

    monkeypatch.setattr(app, "run_worker", _capture_worker)

    app._handle_handoff_command("implement phase two")

    assert chat.errors == ["No conversation to handoff"]
    assert workers == []
    assert requests == []


@pytest.mark.asyncio
async def test_new_conversation_resets_file_change_stats():
    session = Session.in_memory("/test/project", provider="mock", model_id="mock-model")
    provider = MockProvider()
    chat = _FakeChat()
    input_box = _FakeInput()
    info_bar = _FakeInfoBar()
    status_line = _FakeStatusLine()
    app = _TestCommandsApp(
        session=session,
        provider=provider,
        chat=chat,
        input_box=input_box,
        info_bar=info_bar,
        status_line=status_line,
    )

    await app._do_new_conversation(cast(Any, chat), info_bar, status_line)

    assert info_bar.file_changes_calls[-1] == {}


def test_clear_conversation_resets_file_change_stats():
    session = Session.in_memory("/test/project", provider="mock", model_id="mock-model")
    provider = MockProvider()
    chat = _FakeChat()
    input_box = _FakeInput()
    info_bar = _FakeInfoBar()
    app = _TestCommandsApp(
        session=session, provider=provider, chat=chat, input_box=input_box, info_bar=info_bar
    )

    app._clear_conversation()

    assert info_bar.file_changes_calls[-1] == {}


def test_clear_conversation_creates_session_with_persisted_system_prompt(monkeypatch):
    captured: dict[str, str | None] = {"system_prompt": None}
    original_create = Session.create

    def _fake_create(
        cwd,
        persist=True,
        provider=None,
        model_id=None,
        thinking_level="high",
        system_prompt=None,
        tools=None,
    ):
        captured["system_prompt"] = system_prompt
        return original_create(
            cwd,
            persist=persist,
            provider=provider,
            model_id=model_id,
            thinking_level=thinking_level,
            system_prompt=system_prompt,
            tools=tools,
        )

    monkeypatch.setattr("kon.runtime.Session.create", _fake_create)

    session = Session.in_memory("/test/project", provider="mock", model_id="mock-model")
    provider = MockProvider()
    chat = _FakeChat()
    input_box = _FakeInput()
    app = _TestCommandsApp(session=session, provider=provider, chat=chat, input_box=input_box)

    app._clear_conversation()

    assert app._session is not None
    assert captured["system_prompt"] == build_system_prompt("/test/project", tools=[])
    assert app._session.system_prompt == captured["system_prompt"]


def test_clear_conversation_registers_skill_added_after_startup(tmp_path):
    workdir = tmp_path / "project"
    workdir.mkdir()

    session = Session.in_memory(str(workdir), provider="mock", model_id="mock-model")
    provider = MockProvider()
    chat = _FakeChat()
    input_box = _FakeInput()
    app = _TestCommandsApp(
        session=session, provider=provider, chat=chat, input_box=input_box, cwd=str(workdir)
    )

    app._sync_slash_commands()
    assert all(cmd.name != "late-skill" for cmd in input_box.commands)

    skill_dir = workdir / ".agents" / "skills" / "late-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: late-skill\n"
        "description: Skill registered after startup\n"
        "register_cmd: true\n"
        "---\n"
        "\n"
        "Do the late thing.\n",
        encoding="utf-8",
    )

    app._clear_conversation()

    assert any(cmd.name == "late-skill" and cmd.is_skill for cmd in input_box.commands)
    assert input_box.commands_calls
