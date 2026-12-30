import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any, Literal, cast
from unittest.mock import AsyncMock

import pytest
from conftest import NonSelfClosingStream, non_self_closing_stream, scripted_stream

from kon.core.handoff import HANDOFF_PROMPT_TEMPLATE, generate_handoff_prompt
from kon.core.token_estimation import estimate_history_tokens, estimate_text_tokens
from kon.core.types import (
    AssistantMessage,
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
from kon.ui.commands import CommandsMixin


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


class _TestCommandsApp(CommandsMixin):
    def __init__(
        self,
        session: Session,
        provider: MockProvider,
        chat,
        input_box,
        info_bar: _FakeInfoBar | None = None,
        status_line: _FakeStatusLine | None = None,
    ) -> None:
        self._cwd = "/test/project"
        self._thinking_level = "high"
        self._model = "mock-model"
        self._model_provider = "mock"
        self._api_key = None
        self._provider = provider
        self._session = session
        self._agent = SimpleNamespace(
            system_prompt="system",
            session=session,
            config=SimpleNamespace(context_window=None),
            context=SimpleNamespace(agents_files=[], skills=[]),
            reload_context=lambda: None,
        )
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
        self.worker = coro

    def _sync_runtime_state(self) -> None:
        self._model = self._runtime.model
        self._model_provider = self._runtime.model_provider
        self._thinking_level = self._runtime.thinking_level
        self._provider = self._runtime.provider
        self._session = self._runtime.session
        self._agent = self._runtime.agent

    def _sync_slash_commands(self) -> None:
        return None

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

    def clear(self) -> None:
        self.cleared = True

    def insert(self, text: str) -> None:
        self.inserted = text

    def focus(self) -> None:
        self.focused = True


@pytest.mark.asyncio
async def test_generate_handoff_prompt_uses_query_and_messages(monkeypatch):
    provider = MockProvider()
    captured = {}

    async def _fake_stream(
        messages, *, system_prompt=None, tools=None, temperature=None, max_tokens=None
    ):
        captured["messages"] = messages
        captured["system_prompt"] = system_prompt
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
    assert captured["max_tokens"] is None
    assert len(captured["messages"]) == 2
    assert captured["messages"][-1].content == HANDOFF_PROMPT_TEMPLATE.format(query="ship phase 2")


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

        source = Session.in_memory("/test/project")
        source.append_message(UserMessage(content="ctx"))
        original = list(source.entries)
        app = _TestCommandsApp(source, provider, _FakeChat(), _FakeInput())
        app._handle_handoff_command("ship it")
        task = asyncio.create_task(app.worker)
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert stream.aclose_count == 1
        assert app._session is app._runtime.session is app._agent.session is source
        assert source.entries == original
        assert not app._input_box.cleared and not app._input_box.inserted


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "parts",
    [
        (TextPart(text="partial"),),
        (TextPart(text="partial"), StreamDone(stop_reason=StopReason.LENGTH)),
        (TextPart(text="  "), StreamDone(stop_reason=StopReason.STOP)),
        (TextPart(text="partial"), StreamError(error="failed")),
    ],
)
async def test_create_handoff_failure_preserves_source_session(
    monkeypatch, provider_returning_stream, parts
):
    session = Session.in_memory("/test/project", provider="mock", model_id="mock-model")
    session.append_message(UserMessage(content="fix bug"))
    session.append_message(
        AssistantMessage(content=[TextContent(text="done")], stop_reason=StopReason.STOP)
    )
    entries_before = list(session.entries)

    stream = non_self_closing_stream(*parts)
    provider = provider_returning_stream(stream)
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


def _handoff_app(monkeypatch, session):
    provider = MockProvider()
    stream = non_self_closing_stream(
        TextPart(text="  Task: Implement phase two  "), StreamDone(stop_reason=StopReason.STOP)
    )
    record = AsyncMock(return_value=stream)
    monkeypatch.setattr(provider, "stream", record)
    app = _TestCommandsApp(session, provider, _FakeChat(), _FakeInput())
    return app, record


@pytest.mark.asyncio
@pytest.mark.parametrize("window", [4096, 512])
async def test_handoff_sends_compacted_view_and_prefills_after_both_saves(monkeypatch, window):
    source = Session.create("/test/project")
    for raw, summary in [("discarded raw", "old summary"), ("discarded too", "latest summary")]:
        entry_id = source.append_message(UserMessage(content=raw))
        source.append_compaction(summary, entry_id, 100)
    suffix = [
        UserMessage(content="fix bug"),
        AssistantMessage(content=[TextContent(text="done")], stop_reason=StopReason.STOP),
        UserMessage(content="check tests"),
    ]
    for message in suffix:
        source.append_message(message)
    app, record = _handoff_app(monkeypatch, source)
    app._runtime.context_window = window
    query = "implement phase two " + "x" * 12000
    instruction = HANDOFF_PROMPT_TEMPLATE.format(query=query)
    view = [
        UserMessage(content="What did we do so far?"),
        AssistantMessage(
            content=[TextContent(text="latest summary")], stop_reason=StopReason.STOP
        ),
        *suffix,
    ]
    remaining = (
        window
        - 256
        - estimate_history_tokens(view)
        - estimate_text_tokens("system")
        - estimate_text_tokens(instruction)
    )
    if window == 4096:
        assert 0 < remaining < window // 4
    else:
        assert remaining < 0

    app._handle_handoff_command(f"  {query}  ")
    await app.worker

    record.assert_awaited_once_with(
        [*view, UserMessage(content=instruction)],
        system_prompt="system",
        tools=None,
        max_tokens=remaining if remaining > 0 else None,
    )
    destination = app._session
    assert destination is app._runtime.session is app._agent.session
    assert destination.id != source.id
    assert app._input_box.cleared and app._input_box.focused
    assert app._input_box.inserted == "Task: Implement phase two"
    assert app._chat.statuses[-1] == "Handoff ready"
    for session, target, kind in [
        (source, destination, app.HANDOFF_FORWARD_LINK_TYPE),
        (destination, source, app.HANDOFF_BACKLINK_TYPE),
    ]:
        assert session.session_file is not None
        saved = Session.load(session.session_file)
        [link] = [e for e in saved.entries if isinstance(e, CustomMessageEntry)]
        assert link.custom_type == kind
        assert link.details == {"target_session_id": target.id, "query": query}


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["destination", "source"])
async def test_handoff_save_failure_keeps_source_and_drops_pending_link(monkeypatch, failure):
    source = Session.create("/test/project")
    source.append_message(UserMessage(content="fix bug"))
    source.append_message(AssistantMessage(content=[TextContent(text="done")]))
    original = list(source.entries)
    app, _ = _handoff_app(monkeypatch, source)
    saves = []
    save = Session.ensure_persisted

    def fail_save(session):
        assert app._runtime.session is app._agent.session is source
        which = "source" if session is source else "destination"
        saves.append(which)
        if which == "destination":
            assert source.entries == original
        if which == failure:
            raise OSError(f"{which} unavailable")
        save(session)

    with monkeypatch.context() as patch:
        patch.setattr(Session, "ensure_persisted", fail_save)
        app._handle_handoff_command("implement phase two")
        await app.worker

    assert saves == (["destination"] if failure == "destination" else ["destination", "source"])
    assert app._session is app._runtime.session is app._agent.session is source
    assert app._chat.errors == [f"Handoff failed: {failure} unavailable"]
    assert app._chat.statuses[-1] == "Handoff failed"
    assert not app._input_box.cleared and not app._input_box.inserted
    assert app._status_line.reset_calls == 0
    assert source.entries == original
    assert source.leaf_id == original[-1].id
    source.append_message(UserMessage(content="later"))
    source.ensure_persisted()
    saved = Session.load(source.session_file)
    assert saved.entries == [*original, source.entries[-1]]
    assert saved.messages == source.messages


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
