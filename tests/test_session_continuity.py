"""Offline continuity: compaction, resume and handoff in one conversation.

Issue #69 / OpenSpec ``69-session-continuity``. One recording provider drives
a fresh v2 session (runtime creation) and a resumed v1 session through a
complete tool exchange whose final answer overflows into automatic
compaction, a large turn and a second small read, manual compaction, a
disk reload and a UI handoff. Each checkpoint asserts ordered provider
requests, the compacted view, retained entry IDs, raw history, persisted
bytes and handoff links.
"""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from conftest import scripted_stream

from kon import config as kon_config
from kon.core.compaction import SUMMARIZATION_PROMPT, UPDATE_SUMMARIZATION_PROMPT
from kon.core.handoff import HANDOFF_PROMPT_TEMPLATE
from kon.core.token_estimation import ContextCalibration, calibrate_context, estimate_text_tokens
from kon.core.types import (
    AssistantMessage,
    InstructionMessage,
    StopReason,
    StreamDone,
    TextContent,
    TextPart,
    ToolCall,
    ToolCallDelta,
    ToolCallStart,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from kon.llm.base import ProviderConfig
from kon.llm.providers.mock import MockProvider
from kon.llm.providers.openai_responses import OpenAIResponsesProvider
from kon.loop import Agent, AgentConfig
from kon.runtime import ConversationRuntime
from kon.session import CustomMessageEntry, MessageEntry, Session
from kon.tools import ReadTool, get_tool_definitions
from kon.ui.commands import CommandsMixin
from kon.ui.session_ui import SessionUIMixin

WINDOW = 8192
BUFFER_TOKENS = 2048
KEEP_RECENT_TOKENS = 700
SUMMARY_PAIR_PROMPT = "What did we do so far?"
TOOL_CALL_ID = "inspect-marker"
FOLLOWUP_TOOL_CALL_ID = "inspect-followup"
HANDOFF_GOAL = "finish marker check"
HANDOFF_RESPONSE = "Task: finish marker check\nUse the inspected file."

RENDER_METHODS = {
    "add_user_message",
    "add_content",
    "add_thinking",
    "start_tool",
    "set_tool_result",
    "add_compaction_message",
    "add_handoff_link_message",
    "add_info_message",
}


def _assistant(text: str, *, usage: Usage | None = None) -> AssistantMessage:
    return AssistantMessage(
        content=[TextContent(text=text)], stop_reason=StopReason.STOP, usage=usage
    )


def _summary_pair(summary: str) -> list:
    return [UserMessage(content=SUMMARY_PAIR_PROMPT), _assistant(summary)]


def _reply(*parts: str, usage: Usage | None = None):
    stream = scripted_stream(
        *(TextPart(text=part) for part in parts), StreamDone(stop_reason=StopReason.STOP)
    )
    if usage is not None:
        stream._usage = usage
    return stream


def _entry_id(session: Session, message) -> str:
    return next(
        entry.id
        for entry in session.entries
        if isinstance(entry, MessageEntry) and entry.message == message
    )


def _assert_request(request: dict, messages: list, *, tools, system_prompt: str) -> None:
    assert request["messages"] == messages
    assert request["tools"] == tools
    assert request["system_prompt"] == system_prompt


def _assert_bounded_max_tokens(request: dict, provider) -> None:
    assert isinstance(request["max_tokens"], int)
    assert 0 < request["max_tokens"] <= provider.config.max_tokens


def _assert_turn_request(request: dict, messages: list, *, agent, tool_defs) -> None:
    """Exact uncapped request for a regular agent turn."""
    _assert_request(request, messages, tools=tool_defs, system_prompt=agent.system_prompt)
    assert request["max_tokens"] is None
    assert request["temperature"] is None


def _assert_prompt_request(
    request: dict, messages: list, *, tools, system_prompt: str, provider
) -> None:
    """Exact prompt request (summary or handoff) with bounded output."""
    _assert_request(request, messages, tools=tools, system_prompt=system_prompt)
    _assert_bounded_max_tokens(request, provider)
    assert request["temperature"] is None


def _tool_render(tool_call_id: str, call_msg: str) -> list:
    """Expected chat render calls for one successful single-line read exchange."""
    return [
        call.start_tool("read", tool_call_id, call_msg, icon="→"),
        call.set_tool_result(
            tool_call_id,
            "[dim](1 lines)[/dim]",
            None,
            True,
            markup=True,
            ui_details_full=None,
            images=None,
        ),
    ]


def _assert_link(entries: list, custom_type: str, target_id: str, query: str):
    links = [
        entry
        for entry in entries
        if isinstance(entry, CustomMessageEntry) and entry.custom_type == custom_type
    ]
    assert len(links) == 1
    assert links[0].details == {"target_session_id": target_id, "query": query}
    assert links[0].display is False
    return links[0]


def _assert_checkpoint(
    session: Session, view, raw, retained_ids, original: bytes, *, op: str
) -> None:
    """Confirmed state: ordered view, raw history, retained IDs, file bytes."""
    assert session.messages == view, f"{op}: ordered view"
    assert session.all_messages == raw, f"{op}: raw history"
    compacted = session.compacted_view
    assert not compacted.boundary.invalid_references, f"{op}: boundary references"
    assert [entry.id for entry in compacted.message_entries] == retained_ids, (
        f"{op}: retained entry IDs"
    )
    latest = compacted.latest_compaction
    assert latest is not None, f"{op}: latest compaction"
    assert latest.kept_from_entry_id == (retained_ids[0] if retained_ids else None), (
        f"{op}: kept_from_entry_id"
    )

    path = session.session_file
    assert path is not None, f"{op}: session file"
    data = path.read_bytes()
    assert data.startswith(original), f"{op}: original byte prefix"
    header_line, *entry_lines = data.splitlines()
    assert json.loads(header_line)["version"] == (1 if original else 2), f"{op}: header"
    file_entries = [json.loads(line) for line in entry_lines]
    assert [entry["id"] for entry in file_entries] == [entry.id for entry in session.entries], (
        f"{op}: persisted entry IDs"
    )
    compactions = [entry for entry in file_entries if entry["type"] == "compaction"]
    assert compactions, f"{op}: compaction entry"
    last = compactions[-1]
    assert last["summary"] == latest.summary, f"{op}: persisted summary"
    assert last["kept_from_entry_id"] == latest.kept_from_entry_id, f"{op}: persisted kept_from"
    assert "first_kept_entry_id" not in last, f"{op}: legacy field absent"


def _is_summary_request(request: dict) -> bool:
    messages = request["messages"]
    return (
        bool(messages)
        and isinstance(messages[-1], InstructionMessage)
        and messages[-1].content in (SUMMARIZATION_PROMPT, UPDATE_SUMMARIZATION_PROMPT)
    )


class _RecordingProvider(MockProvider):
    """MockProvider replaying scripted streams and recording every request."""

    def __init__(self, streams: list) -> None:
        super().__init__()
        self.requests: list[dict] = []
        self._streams = iter(streams)

    async def stream(
        self, messages, *, system_prompt=None, tools=None, temperature=None, max_tokens=None
    ):
        index = len(self.requests)
        self.requests.append(
            {
                "messages": list(messages),
                "system_prompt": system_prompt,
                "tools": tools,
                "max_tokens": max_tokens,
                "temperature": temperature,
            }
        )
        try:
            return next(self._streams)
        except StopIteration:
            raise RuntimeError(f"scripted streams exhausted at request #{index}") from None


class _ContinuityApp(CommandsMixin, SessionUIMixin):
    """UI harness wiring the real command/session mixins to mock widgets."""

    VERSION = "test"

    def __init__(self, runtime: ConversationRuntime, chat, input_box, info_bar, status) -> None:
        self._cwd = runtime.cwd
        self._runtime = runtime
        self._is_running = False
        self._hide_thinking = False
        self._current_block_type = None
        self._selection_mode = None
        self._widgets = {
            "#chat-log": chat,
            "#info-bar": info_bar,
            "#status-line": status,
            "#input-box": input_box,
        }
        self._sync_runtime_state()
        self.worker = None

    def query_one(self, selector: str, cls=None):
        return self._widgets[selector]

    def run_worker(self, coro, exclusive: bool = False):
        self.worker = coro
        return coro

    def _sync_runtime_state(self) -> None:
        runtime = self._runtime
        self._model = runtime.model
        self._model_provider = runtime.model_provider
        self._thinking_level = runtime.thinking_level
        self._provider = runtime.provider
        self._session = runtime.session
        self._agent = runtime.agent
        self._tools = runtime.tools
        self._api_key = runtime.api_key
        self._openai_compat_auth_mode = runtime.openai_compat_auth_mode
        self._anthropic_compat_auth_mode = runtime.anthropic_compat_auth_mode

    def _sync_slash_commands(self) -> None:
        return None


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["fresh-v2", "resumed-v1"])
async def test_session_continuity_across_compaction_resume_and_handoff(
    variant: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    session_dir,
    request: pytest.FixtureRequest,
) -> None:
    monkeypatch.setattr(kon_config.compaction, "on_overflow", "pause")
    monkeypatch.setattr(kon_config.compaction, "buffer_tokens", BUFFER_TOKENS)
    monkeypatch.setattr(kon_config.compaction, "keep_recent_tokens", KEEP_RECENT_TOKENS)
    monkeypatch.setattr(kon_config.agent, "turn_cooldown_seconds", 0)

    workdir = tmp_path / variant
    workdir.mkdir()
    marker = workdir / "marker.txt"
    marker.write_text("tool marker")
    tool_args = {"path": str(marker)}
    followup_marker = workdir / "followup-marker.txt"
    followup_marker.write_text("followup marker")
    followup_tool_args = {"path": str(followup_marker)}

    question_query = "inspect marker"
    large_query = "large-" + "w" * 3_600
    short_query = "short follow-up"
    question_user = UserMessage(content=question_query)
    large_user = UserMessage(content=large_query)
    large_answer = _assistant("large answer")
    short_user = UserMessage(content=short_query)
    short_answer = _assistant("short answer")
    tool_call_message = AssistantMessage(
        content=[ToolCall(id=TOOL_CALL_ID, name="read", arguments=tool_args)],
        stop_reason=StopReason.TOOL_USE,
    )
    result_message = ToolResultMessage(
        tool_call_id=TOOL_CALL_ID,
        tool_name="read",
        content=[TextContent(text="     1\ttool marker")],
        ui_summary="[dim](1 lines)[/dim]",
    )
    followup_call_message = AssistantMessage(
        content=[ToolCall(id=FOLLOWUP_TOOL_CALL_ID, name="read", arguments=followup_tool_args)],
        stop_reason=StopReason.TOOL_USE,
    )
    followup_result_message = ToolResultMessage(
        tool_call_id=FOLLOWUP_TOOL_CALL_ID,
        tool_name="read",
        content=[TextContent(text="     1\tfollowup marker")],
        ui_summary="[dim](1 lines)[/dim]",
    )
    inspection_answer = _assistant("inspection done", usage=Usage(input_tokens=6400))

    provider = _RecordingProvider(
        [
            scripted_stream(
                ToolCallStart(id=TOOL_CALL_ID, name="read", index=0),
                ToolCallDelta(index=0, arguments_delta=json.dumps(tool_args)),
                StreamDone(stop_reason=StopReason.TOOL_USE),
            ),
            _reply("inspection done", usage=Usage(input_tokens=6400)),
            _reply("auto summary"),
            _reply("large answer"),
            scripted_stream(
                ToolCallStart(id=FOLLOWUP_TOOL_CALL_ID, name="read", index=0),
                ToolCallDelta(index=0, arguments_delta=json.dumps(followup_tool_args)),
                StreamDone(stop_reason=StopReason.TOOL_USE),
            ),
            _reply("short answer"),
            _reply("manual summary"),
            scripted_stream(
                TextPart(text="\n  Task: finish marker "),
                TextPart(text="check\nUse the inspected file.\n\n"),
                StreamDone(stop_reason=StopReason.STOP),
            ),
        ]
    )

    runtime = ConversationRuntime(
        cwd=str(workdir),
        model="mock-model",
        model_provider="mock",
        api_key=None,
        base_url=None,
        thinking_level="high",
        tools=[ReadTool()],
        context_window=WINDOW,
    )
    runtime.provider = provider

    # -- Session start: fresh v2 creation or real v1 load ---------------------
    original_bytes = b""
    if variant == "fresh-v2":
        runtime.new_session()
        session = runtime.session
    else:
        v1_session_path = request.getfixturevalue("v1_session_path")
        original_bytes = v1_session_path.read_bytes()
        session = runtime.load_session(v1_session_path)
    assert session is not None
    assert isinstance(runtime.agent, Agent)
    assert runtime.agent.session is session
    assert runtime.agent.provider is provider
    agent = runtime.prepare_for_run()
    assert isinstance(agent, Agent)
    assert agent is runtime.agent
    assert runtime.provider is provider
    assert agent.config.context_window == WINDOW == runtime.context_window
    assert agent.system_prompt == session.system_prompt

    chat, input_box, info_bar, status = Mock(), Mock(), Mock(), Mock()
    chat.remove_all_children = AsyncMock()
    app = _ContinuityApp(runtime, chat, input_box, info_bar, status)

    save_log: list[dict] = []
    real_ensure_persisted = Session.ensure_persisted

    def spy_ensure_persisted(session: Session):
        save_log.append(
            {
                "saving": session.id,
                "runtime": runtime.session.id if runtime.session else None,
                "agent": (
                    runtime.agent.session.id
                    if runtime.agent is not None and runtime.agent.session is not None
                    else None
                ),
                "ui": app._session.id if app._session is not None else None,
            }
        )
        return real_ensure_persisted(session)

    monkeypatch.setattr(Session, "ensure_persisted", spy_ensure_persisted)

    prior_view = list(session.messages)
    prior_raw = list(session.all_messages)
    if variant == "resumed-v1":
        assert prior_view == _summary_pair("legacy summary")
        assert prior_raw == [UserMessage(content="hello   world")]
    else:
        assert prior_view == []
        assert prior_raw == []

    # -- Bulk history, then the tool exchange that overflows ------------------
    old_user = UserMessage(content="old-" + "x" * 20_000)
    old_answer = _assistant("old answer")
    session.append_message(old_user)
    session.append_message(old_answer)
    old_pair = [old_user, old_answer]

    events = []
    message_ids_at_compaction: list[str] = []
    calibration_at_compaction: ContextCalibration | None = None
    async for event in agent.run(question_query):
        events.append(event)
        if event.type == "compaction_start":
            message_ids_at_compaction = [
                entry.id for entry in session.entries if isinstance(entry, MessageEntry)
            ]
            calibration_at_compaction = calibrate_context(
                session.active_entries,
                session.messages,
                system_prompt=agent.system_prompt,
                tools=get_tool_definitions(runtime.tools),
            )
    errors = [event for event in events if event.type == "error"]
    assert not errors
    agent_end = events[-1]
    assert agent_end.type == "agent_end"
    assert agent_end.stop_reason == StopReason.STOP
    assert agent_end.total_turns == 2
    compaction_ends = [event for event in events if event.type == "compaction_end"]
    assert len(compaction_ends) == 1
    assert not compaction_ends[0].aborted
    assert any(event.type == "compaction_start" for event in events)

    assert len(provider.requests) == 3
    tool_request, follow_request, summary_request = provider.requests
    tool_defs = get_tool_definitions(runtime.tools)
    _assert_turn_request(
        tool_request, [*prior_view, *old_pair, question_user], agent=agent, tool_defs=tool_defs
    )
    _assert_turn_request(
        follow_request,
        [*prior_view, *old_pair, question_user, tool_call_message, result_message],
        agent=agent,
        tool_defs=tool_defs,
    )
    instruction = UPDATE_SUMMARIZATION_PROMPT if prior_view else SUMMARIZATION_PROMPT
    _assert_prompt_request(
        summary_request,
        [*prior_view, *old_pair, InstructionMessage(content=instruction)],
        tools=tool_defs,
        system_prompt=agent.system_prompt,
        provider=provider,
    )
    assert calibration_at_compaction is not None
    assert (
        calibration_at_compaction.estimate_view([*prior_view, *old_pair])
        + estimate_text_tokens(instruction)
        + summary_request["max_tokens"]
        + 256  # production _SUMMARY_MARGIN
        <= WINDOW
    )
    assert sum(_is_summary_request(r) for r in provider.requests) == 1

    tool_turn = [question_user, tool_call_message, result_message, inspection_answer]
    tool_turn_ids = message_ids_at_compaction[-4:]
    assert tool_turn_ids == [_entry_id(session, message) for message in tool_turn]
    auto_view = [*_summary_pair("auto summary"), *tool_turn]
    auto_raw = [*prior_raw, *old_pair, *tool_turn]
    _assert_checkpoint(
        session, auto_view, auto_raw, tool_turn_ids, original_bytes, op="auto-compaction"
    )

    # -- Large turn, then a second small read, then manual compaction ---------
    events = [event async for event in agent.run(large_query)]
    assert events[-1].type == "agent_end" and events[-1].total_turns == 1
    assert not [event for event in events if event.type == "error"]
    assert not [event for event in events if event.type == "compaction_end"]
    assert len(provider.requests) == 4
    _assert_turn_request(
        provider.requests[3], [*auto_view, large_user], agent=agent, tool_defs=tool_defs
    )

    events = [event async for event in agent.run(short_query)]
    assert events[-1].type == "agent_end" and events[-1].total_turns == 2
    assert not [event for event in events if event.type == "error"]
    assert not [event for event in events if event.type == "compaction_end"]
    assert len(provider.requests) == 6
    followup_view = [*auto_view, large_user, large_answer, short_user]
    _assert_turn_request(provider.requests[4], followup_view, agent=agent, tool_defs=tool_defs)
    _assert_turn_request(
        provider.requests[5],
        [*followup_view, followup_call_message, followup_result_message],
        agent=agent,
        tool_defs=tool_defs,
    )

    retained_ids = [
        _entry_id(session, message)
        for message in (short_user, followup_call_message, followup_result_message, short_answer)
    ]
    app._handle_compact_command()
    assert app.worker is not None
    await app.worker

    assert len(provider.requests) == 7
    manual_request = provider.requests[6]
    _assert_prompt_request(
        manual_request,
        [
            *auto_view,
            large_user,
            large_answer,
            InstructionMessage(content=UPDATE_SUMMARIZATION_PROMPT),
        ],
        tools=tool_defs,
        system_prompt=agent.system_prompt,
        provider=provider,
    )
    assert sum(_is_summary_request(r) for r in provider.requests) == 2

    final_view = [
        *_summary_pair("manual summary"),
        short_user,
        followup_call_message,
        followup_result_message,
        short_answer,
    ]
    final_raw = [
        *auto_raw,
        large_user,
        large_answer,
        short_user,
        followup_call_message,
        followup_result_message,
        short_answer,
    ]
    _assert_checkpoint(
        session, final_view, final_raw, retained_ids, original_bytes, op="manual-compaction"
    )
    confirmed_ids = [entry.id for entry in session.entries]
    assert len(save_log) == 2  # automatic + manual compaction saves
    for entry in save_log:
        assert entry["runtime"] == entry["agent"] == entry["ui"] == entry["saving"]

    # -- Reload from disk through the UI path ---------------------------------
    session_path = session.session_file
    assert session_path is not None
    mark = len(chat.mock_calls)
    await app._load_session(session_path)
    source = runtime.session
    assert source is not None and source is not session
    assert source.id == session.id
    assert isinstance(runtime.agent, Agent)
    assert runtime.agent is not agent
    assert runtime.agent.session is source
    assert runtime.agent.provider is provider
    assert runtime.provider is provider
    agent = runtime.prepare_for_run()
    assert isinstance(agent, Agent)
    assert agent.provider is provider
    assert agent.config.context_window == WINDOW == runtime.context_window

    _assert_checkpoint(source, final_view, final_raw, retained_ids, original_bytes, op="resume")
    assert [entry.id for entry in source.entries] == confirmed_ids
    assert source.compacted_view == session.compacted_view

    expected_call_msg = runtime.tools[0].format_call(runtime.tools[0].params(**tool_args))
    expected_followup_call_msg = runtime.tools[0].format_call(
        runtime.tools[0].params(**followup_tool_args)
    )
    expected_render = (
        [call.add_user_message("hello   world"), call.add_compaction_message(500)]
        if variant == "resumed-v1"
        else []
    ) + [
        call.add_user_message(old_user.content),
        call.add_content("old answer"),
        call.add_user_message(question_query),
        *_tool_render(TOOL_CALL_ID, expected_call_msg),
        call.add_content("inspection done"),
        call.add_compaction_message(6400),
        call.add_user_message(large_query),
        call.add_content("large answer"),
        call.add_user_message(short_query),
        *_tool_render(FOLLOWUP_TOOL_CALL_ID, expected_followup_call_msg),
        call.add_content("short answer"),
        call.add_compaction_message(0),
        call.add_info_message("Resumed session"),
    ]
    rendered = [c for c in chat.mock_calls[mark:] if c[0] in RENDER_METHODS]
    assert rendered == expected_render
    assert call.add_session_info("test") in chat.mock_calls[mark:]
    resource_calls = [c for c in chat.mock_calls[mark:] if c[0] == "add_loaded_resources"]
    assert len(resource_calls) == 1
    assert [tool.name for tool in resource_calls[0].kwargs["tools"]] == ["read"]
    errors = [c for c in chat.mock_calls if c[0] == "add_info_message" and c.kwargs.get("error")]
    assert errors == []

    # -- Handoff through the UI command path ----------------------------------
    pre_handoff_prompt = agent.system_prompt
    assert pre_handoff_prompt == source.system_prompt
    save_mark = len(save_log)
    mark = len(chat.mock_calls)
    input_box.reset_mock()
    app._handle_handoff_command(HANDOFF_GOAL)
    assert app.worker is not None
    await app.worker

    assert len(provider.requests) == 8
    handoff_request = provider.requests[7]
    handoff_prompt = HANDOFF_PROMPT_TEMPLATE.format(query=HANDOFF_GOAL)
    _assert_prompt_request(
        handoff_request,
        [*final_view, InstructionMessage(content=handoff_prompt)],
        tools=tool_defs,
        system_prompt=pre_handoff_prompt,
        provider=provider,
    )
    assert sum(_is_summary_request(r) for r in provider.requests) == 2
    assert (
        sum(
            r["messages"]
            and isinstance(r["messages"][-1], InstructionMessage)
            and r["messages"][-1].content == handoff_prompt
            for r in provider.requests
        )
        == 1
    )

    destination = runtime.session
    assert destination is not None and destination is not source
    assert destination.id != source.id
    assert runtime.agent.session is destination
    assert app._session is destination
    assert runtime.provider is provider
    assert provider.config.session_id == destination.id
    assert input_box.method_calls == [call.clear(), call.insert(HANDOFF_RESPONSE), call.focus()]

    forward = _assert_link(source.entries, "handoff_forward_link", destination.id, HANDOFF_GOAL)
    back = _assert_link(destination.entries, "handoff_backlink", source.id, HANDOFF_GOAL)

    handoff_saves = save_log[save_mark:]
    assert [entry["saving"] for entry in handoff_saves] == [destination.id, source.id]
    for entry in handoff_saves:
        assert entry["runtime"] == entry["agent"] == entry["ui"] == source.id

    source_path = source.session_file
    destination_path = destination.session_file
    assert source_path is not None and destination_path is not None
    assert source_path.read_bytes().startswith(original_bytes)
    reloaded_source = Session.load(source_path)
    reloaded_destination = Session.load(destination_path)
    assert reloaded_source.id == source.id
    assert reloaded_destination.id == destination.id
    persisted_forward = _assert_link(
        reloaded_source.entries, "handoff_forward_link", destination.id, HANDOFF_GOAL
    )
    persisted_back = _assert_link(
        reloaded_destination.entries, "handoff_backlink", source.id, HANDOFF_GOAL
    )
    assert persisted_forward.id == forward.id
    assert persisted_back.id == back.id
    assert [entry.id for entry in reloaded_source.entries] == [*confirmed_ids, forward.id]
    assert reloaded_source.messages == final_view

    assert (
        call.add_handoff_link_message(
            label="Origin session",
            target_session_id=source.id,
            query=HANDOFF_GOAL,
            direction="back",
        )
        in chat.mock_calls[mark:]
    )
    assert call.show_status("Handoff ready") in chat.mock_calls[mark:]
    errors = [
        c for c in chat.mock_calls[mark:] if c[0] == "add_info_message" and c.kwargs.get("error")
    ]
    assert errors == []


@pytest.mark.asyncio
async def test_openai_responses_close_error_after_normal_finish_keeps_reply(monkeypatch, tmp_path):
    """A finished interactive reply survives an SDK close failure after normal exhaustion."""
    monkeypatch.setattr(Session, "get_sessions_dir", lambda cwd: tmp_path)
    monkeypatch.setattr(kon_config.agent, "turn_cooldown_seconds", 0)

    sdk_events = [
        SimpleNamespace(type="response.output_text.delta", delta="saved reply"),
        SimpleNamespace(
            type="response.completed",
            response=SimpleNamespace(status="completed", usage=None, id="resp-1"),
        ),
    ]

    class _CloseFailingStream:
        def __init__(self) -> None:
            self.close_calls = 0

        def __aiter__(self):
            return self._iterate()

        async def _iterate(self):
            for event in sdk_events:
                yield event

        async def close(self) -> None:
            self.close_calls += 1
            raise RuntimeError("close failed")

    fake_stream = _CloseFailingStream()
    fake_client = SimpleNamespace(
        responses=SimpleNamespace(create=AsyncMock(return_value=fake_stream))
    )

    provider = OpenAIResponsesProvider(
        ProviderConfig(api_key="test", provider="openai-responses", model="gpt-5")
    )
    monkeypatch.setattr(provider, "_get_client", lambda: fake_client)

    session = Session.create("/test/project")
    agent = Agent(
        provider=provider, tools=[], session=session, system_prompt="test", config=AgentConfig()
    )

    events = [event async for event in agent.run("hello")]

    turn_ends = [e for e in events if e.type == "turn_end"]
    assert len(turn_ends) == 1
    end = events[-1]
    assert end.type == "agent_end"
    assert end.stop_reason == StopReason.STOP

    last = session.messages[-1]
    assert isinstance(last, AssistantMessage)
    assert isinstance(last.content[0], TextContent)
    assert last.content[0].text == "saved reply"

    session_path = session.session_file
    assert session_path is not None
    loaded = Session.load(session_path)
    loaded_last = loaded.messages[-1]
    assert isinstance(loaded_last, AssistantMessage)
    assert isinstance(loaded_last.content[0], TextContent)
    assert loaded_last.content[0].text == "saved reply"
    assert fake_stream.close_calls == 1
