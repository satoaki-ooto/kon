from types import SimpleNamespace
from typing import Any, Literal, cast

import pytest

from kon.core.compaction import estimate_request_input_tokens, summary_max_tokens
from kon.core.handoff import HANDOFF_PROMPT_TEMPLATE, generate_handoff_prompt, handoff_max_tokens
from kon.core.types import (
    AssistantMessage,
    StopReason,
    StreamDone,
    StreamError,
    StreamPart,
    TextContent,
    TextPart,
    UserMessage,
)
from kon.llm.base import LLMStream
from kon.llm.providers.mock import MockProvider
from kon.loop import AgentConfig, build_system_prompt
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
            config=AgentConfig(),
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
        return coro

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
    assert len(captured["messages"]) == 2
    assert captured["messages"][-1].content == HANDOFF_PROMPT_TEMPLATE.format(query="ship phase 2")


@pytest.mark.asyncio
async def test_generate_handoff_prompt_passes_max_tokens(monkeypatch):
    provider = MockProvider()
    captured = {}

    async def _fake_stream(
        messages, *, system_prompt=None, tools=None, temperature=None, max_tokens=None
    ):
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
        max_tokens=4321,
    )

    assert result == "Task: Continue"
    assert captured["max_tokens"] == 4321


class TestHandoffMaxTokens:
    def test_returns_none_without_context_window(self):
        assert (
            handoff_max_tokens(
                [],
                "ship it",
                calibration_start=0,
                context_window=None,
                buffer_tokens=1_000,
                provider_max_tokens=None,
            )
            is None
        )

    def test_clamps_against_input_including_instruction_prompt(self):
        messages = [UserMessage(content="x" * 400)]
        result = handoff_max_tokens(
            messages,
            "ship it",
            calibration_start=0,
            context_window=2_000,
            buffer_tokens=2_000,
            provider_max_tokens=None,
        )

        instruction = HANDOFF_PROMPT_TEMPLATE.format(query="ship it")
        input_estimate = estimate_request_input_tokens(messages, instruction, calibration_start=0)
        assert result == summary_max_tokens(2_000, input_estimate, 2_000)

        # The instruction prompt is part of the estimate: dropping it would
        # leave more room and produce a larger (or equal) max_tokens.
        assert input_estimate > estimate_request_input_tokens(messages, "", calibration_start=0)

    def test_provider_max_tokens_caps_result(self):
        result = handoff_max_tokens(
            [UserMessage(content="hi")],
            "q",
            calibration_start=0,
            context_window=100_000,
            buffer_tokens=20_000,
            provider_max_tokens=8_000,
        )
        assert result == 8_000

    def test_returns_none_when_budget_exhausted(self):
        result = handoff_max_tokens(
            [UserMessage(content="x" * 4000)],
            "q",
            calibration_start=0,
            context_window=500,
            buffer_tokens=10,
            provider_max_tokens=None,
        )
        assert result is None


@pytest.mark.asyncio
async def test_do_handoff_creates_link_entries_and_prefills_prompt(monkeypatch):
    session = Session.in_memory("/test/project", provider="mock", model_id="mock-model")
    session.append_message(UserMessage(content="fix bug"))
    session.append_message(
        AssistantMessage(content=[TextContent(text="done")], stop_reason=StopReason.STOP)
    )

    provider = MockProvider()
    chat = _FakeChat()
    input_box = _FakeInput()
    app = _TestCommandsApp(session=session, provider=provider, chat=chat, input_box=input_box)

    async def _fake_handoff(messages, _provider_obj, system_prompt, query, *, max_tokens=None):
        return "Task: Implement phase two"

    monkeypatch.setattr("kon.runtime.generate_handoff_prompt", _fake_handoff)

    original_session = app._session
    assert original_session is not None

    await app._do_handoff("implement phase two")

    assert app._session is not None
    assert app._session.id != original_session.id
    assert input_box.cleared is True
    assert input_box.inserted == "Task: Implement phase two"
    assert input_box.focused is True

    new_custom_entries = [e for e in app._session.entries if isinstance(e, CustomMessageEntry)]
    assert any(e.custom_type == app.HANDOFF_BACKLINK_TYPE for e in new_custom_entries)

    original_custom_entries = [
        e for e in original_session.entries if isinstance(e, CustomMessageEntry)
    ]
    assert any(e.custom_type == app.HANDOFF_FORWARD_LINK_TYPE for e in original_custom_entries)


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


# ---------------------------------------------------------------------------
# WI-3: runtime.create_handoff integration (compacted view, clamping, aborts)
# ---------------------------------------------------------------------------


class _QueuedStreamProvider(MockProvider):
    """Returns queued stream parts and records stream() call arguments."""

    def __init__(self, max_tokens: int = 8_192) -> None:
        from kon.llm.base import ProviderConfig

        super().__init__(ProviderConfig(max_tokens=max_tokens), scenario="simple_text")
        self.calls: list[dict] = []
        self._batches: list[list[StreamPart]] = []

    def push(self, parts: list[StreamPart]) -> None:
        self._batches.append(parts)

    async def stream(  # type: ignore[override]
        self, messages, *, system_prompt=None, tools=None, temperature=None, max_tokens=None
    ):
        self.calls.append(
            {
                "messages": list(messages),
                "system_prompt": system_prompt,
                "tools": tools,
                "max_tokens": max_tokens,
            }
        )
        batch = self._batches.pop(0)
        stream = LLMStream()

        async def _iter():
            for part in batch:
                yield part

        stream.set_iterator(_iter())
        return stream


def _runtime_with(
    provider: MockProvider, session: Session, context_window: int | None = None
) -> ConversationRuntime:
    runtime = ConversationRuntime(
        cwd="/test/project",
        model="mock-model",
        model_provider="mock",
        api_key=None,
        base_url=None,
        thinking_level="high",
        tools=[],
        context_window=context_window,
    )
    runtime.provider = provider
    runtime.session = session
    runtime.agent = SimpleNamespace(  # ty: ignore[invalid-assignment]
        system_prompt="system", config=AgentConfig(context_window=context_window)
    )
    return runtime


def _compacted_session() -> tuple[Session, str]:
    session = Session.in_memory("/test/project", provider="mock", model_id="mock-model")
    u1_id = session.append_message(UserMessage(content="first question"))
    session.append_message(
        AssistantMessage(content=[TextContent(text="first answer")], stop_reason=StopReason.STOP)
    )
    session.append_compaction(
        summary="Summary one", kept_from_entry_id=u1_id, tokens_before=50_000
    )
    session.append_message(UserMessage(content="second question"))
    session.append_message(
        AssistantMessage(content=[TextContent(text="done")], stop_reason=StopReason.STOP)
    )
    return session, u1_id


@pytest.mark.asyncio
async def test_create_handoff_on_compacted_session_sends_view_messages():
    session, _ = _compacted_session()
    all_messages_count = len(session.all_messages)

    provider = _QueuedStreamProvider(max_tokens=8_192)
    provider.push([TextPart(text="Task: continue work"), StreamDone(stop_reason=StopReason.STOP)])
    runtime = _runtime_with(provider, session, context_window=20_000)

    result = await runtime.create_handoff("ship phase 2")

    assert result.prompt == "Task: continue work"

    call = provider.calls[0]
    sent = call["messages"]
    # The compacted view leads with the synthetic summary pair, not raw history.
    assert sent[0].content == "What did we do so far?"
    assert isinstance(sent[1], AssistantMessage)
    assert sent[1].content[0].text == "Summary one"
    # pair + kept u1/a1 + post-compaction u2/a2, plus the handoff instruction.
    assert len(sent) == len(session.messages) + 1
    assert sent[-1].content == HANDOFF_PROMPT_TEMPLATE.format(query="ship phase 2")
    # all_messages has no synthetic pair, so the view is strictly larger here.
    assert len(sent) - 1 != all_messages_count
    assert call["max_tokens"] is not None
    assert call["max_tokens"] < provider.config.max_tokens

    # Link entries are only written after the handoff prompt succeeds.
    new_custom = [e for e in result.new_session.entries if isinstance(e, CustomMessageEntry)]
    assert any(e.custom_type == "handoff_backlink" for e in new_custom)
    forward = [
        e
        for e in result.source_session.entries
        if isinstance(e, CustomMessageEntry) and e.custom_type == "handoff_forward_link"
    ]
    assert len(forward) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "parts",
    [
        [TextPart(text="partial"), StreamDone(stop_reason=StopReason.LENGTH)],
        [TextPart(text="partial"), StreamDone(stop_reason=StopReason.ERROR)],
        [TextPart(text="x"), StreamError(error="boom")],
        [TextPart(text="   "), StreamDone(stop_reason=StopReason.STOP)],
    ],
    ids=["length", "error", "stream_error", "empty"],
)
async def test_create_handoff_failure_leaves_sessions_untouched(parts):
    session, _ = _compacted_session()
    entries_before = len(session.entries)

    provider = _QueuedStreamProvider()
    provider.push(parts)
    runtime = _runtime_with(provider, session)

    with pytest.raises(RuntimeError):
        await runtime.create_handoff("ship it")

    # No handoff link entry may be written on failure.
    assert len(session.entries) == entries_before
    assert not any(
        isinstance(e, CustomMessageEntry) and e.custom_type == "handoff_forward_link"
        for e in session.entries
    )
    assert runtime.session is session


@pytest.mark.asyncio
async def test_create_handoff_clamps_max_tokens_with_unprepared_runtime():
    # B-1 regression: context_window=32000 must win over the 200k
    # agent.default_context_window even when prepare_for_run() never ran.
    session = Session.in_memory("/test/project", provider="mock", model_id="mock-model")
    session.append_message(UserMessage(content="hi"))
    session.append_message(
        AssistantMessage(content=[TextContent(text="ok")], stop_reason=StopReason.STOP)
    )

    provider = _QueuedStreamProvider(max_tokens=8_192)
    provider.push([TextPart(text="Task: done"), StreamDone(stop_reason=StopReason.STOP)])
    runtime = _runtime_with(provider, session, context_window=32_000)

    await runtime.create_handoff("ship it")

    # The 32k window caps the output reservation at window // 4 = 8000;
    # resolving the 200k default would allow the full provider 8192.
    assert provider.calls[0]["max_tokens"] == 8_000
