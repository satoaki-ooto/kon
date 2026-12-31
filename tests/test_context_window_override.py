import pytest
from conftest import scripted_stream

from kon import config as kon_config
from kon.core.compaction import (
    SUMMARIZATION_PROMPT,
    UPDATE_SUMMARIZATION_PROMPT,
    calculate_request_budget,
    fit_output_tokens,
    prepare_compaction,
)
from kon.core.types import (
    AssistantMessage,
    InstructionMessage,
    StopReason,
    StreamDone,
    TextContent,
    TextPart,
    Usage,
    UserMessage,
)
from kon.events import AgentEndEvent, CompactionEndEvent, TurnEndEvent
from kon.llm.models import get_model
from kon.runtime import ConversationRuntime
from kon.session import CompactionEntry


@pytest.fixture
def make_runtime(tmp_path, monkeypatch):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)

    def make(context_window, model="local-model", provider="openai"):
        rt = ConversationRuntime(
            cwd=str(tmp_path),
            model=model,
            model_provider=provider,
            api_key="test-key",
            base_url="http://localhost:1/v1",
            thinking_level="none",
            tools=[],
            context_window=context_window,
        )
        rt.initialize()
        return rt

    return make


def _prepared(rt):
    agent = rt.prepare_for_run()
    assert agent is not None
    return agent


def test_override_beats_catalog_and_survives_model_switch(make_runtime):
    rt = make_runtime(50_000, "deepseek-flash", "deepseek")
    assert _prepared(rt).config.context_window == 50_000

    target = get_model("glm-5.3", "zhipu")
    assert target is not None
    rt.switch_model(target)
    assert _prepared(rt).config.context_window == 50_000


def test_catalog_window_and_output_budget_unchanged_without_override(make_runtime):
    rt = make_runtime(None, "deepseek-flash", "deepseek")
    model = get_model("deepseek-flash", "deepseek")
    assert model is not None
    assert _prepared(rt).config.context_window == model.context_window
    assert rt.provider.config.max_tokens == model.max_tokens


def test_small_default_window_caps_output(make_runtime, monkeypatch):
    monkeypatch.setattr(kon_config.agent, "default_context_window", 8192)
    rt = make_runtime(None)
    _prepared(rt)
    assert rt.provider.config.max_tokens == 2048


@pytest.mark.parametrize(
    ("window", "expected"), [(8192, 2048), (32_768, 8192), (65_536, 16_384), (200_000, 16_384)]
)
def test_fit_output_tokens(window, expected):
    assert fit_output_tokens(window, 16_384, 20_000) == expected


def test_fit_output_tokens_caps_when_buffer_is_small(make_runtime, monkeypatch):
    assert fit_output_tokens(8192, 16_384, 1024) == 2048
    assert fit_output_tokens(3, 16_384, 20_000) == 1

    monkeypatch.setattr(kon_config.compaction, "buffer_tokens", 1024)
    rt = make_runtime(8192, model="unlisted-local-model", provider="openai")
    _prepared(rt)
    assert rt.provider is not None
    assert rt.provider.config.max_tokens == 2048


def _seed_prior_compaction(agent):
    agent.session.append_message(UserMessage(content="discarded"))
    agent.session.append_compaction(
        summary="previous", kept_from_entry_id=None, tokens_before=3000
    )


def _record_summary(requests, *, fail_first=False, calls=None):
    async def record(messages, **kwargs):
        requests.append(messages)
        if calls is not None:
            calls.append(kwargs)
        if fail_first and len(requests) == 1:
            raise RuntimeError("transient compaction error")
        return scripted_stream(TextPart(text="updated"), StreamDone(stop_reason=StopReason.STOP))

    return record


@pytest.mark.asyncio
@pytest.mark.parametrize("seeded", [False, True])
@pytest.mark.parametrize(
    ("window", "input_tokens", "turns", "compactions"),
    [
        (8192, 3000, 1, 0),
        (16_384, 3000, 1, 0),
        # Still overflowing after a compaction must not loop until max_turns.
        (2048, 3000, 2, 1),
    ],
)
async def test_small_window_does_not_loop(
    make_runtime, monkeypatch, window, input_tokens, turns, compactions, seeded
):
    async def fake_turn(*, turn, **kwargs):
        message = AssistantMessage(
            content=[TextContent(text="done")],
            usage=Usage(input_tokens=input_tokens, output_tokens=5),
        )
        yield TurnEndEvent(
            turn=turn, assistant_message=message, tool_results=[], stop_reason=StopReason.STOP
        )

    agent = _prepared(make_runtime(window))
    if seeded:
        _seed_prior_compaction(agent)
    requests = []
    calls = []

    monkeypatch.setattr("kon.loop.run_single_turn", fake_turn)
    monkeypatch.setattr(agent.provider, "stream", _record_summary(requests, calls=calls))

    events = [e async for e in agent.run("hi")]

    expected_prompt = UPDATE_SUMMARIZATION_PROMPT if seeded else SUMMARIZATION_PROMPT
    assert len(requests) == compactions
    if compactions:
        assert requests[0][-1] == InstructionMessage(content=expected_prompt)
        if seeded:
            # Iterative compaction excludes discarded raw text.
            assert UserMessage(content="discarded") not in requests[0]
    # Exhausted small windows leave max_tokens unset (provider default).
    assert all(call["max_tokens"] is None for call in calls)
    assert sum(isinstance(e, CompactionEndEvent) for e in events) == compactions
    assert isinstance(events[-1], AgentEndEvent)
    assert events[-1].total_turns == turns


@pytest.mark.asyncio
@pytest.mark.parametrize("seeded", [False, True])
async def test_small_window_tool_use_does_not_compact_every_turn(
    make_runtime, monkeypatch, seeded
):
    async def fake_turn(*, turn, **kwargs):
        message = AssistantMessage(
            content=[TextContent(text="step")], usage=Usage(input_tokens=3000, output_tokens=5)
        )
        reason = StopReason.TOOL_USE if turn < 4 else StopReason.STOP
        yield TurnEndEvent(
            turn=turn, assistant_message=message, tool_results=[], stop_reason=reason
        )

    agent = _prepared(make_runtime(2048))
    if seeded:
        _seed_prior_compaction(agent)
    requests = []
    calls = []

    monkeypatch.setattr("kon.loop.run_single_turn", fake_turn)
    monkeypatch.setattr(agent.provider, "stream", _record_summary(requests, calls=calls))

    events = [e async for e in agent.run("hi")]

    expected_prompt = UPDATE_SUMMARIZATION_PROMPT if seeded else SUMMARIZATION_PROMPT
    assert len(requests) == 1
    assert requests[0][-1] == InstructionMessage(content=expected_prompt)
    if seeded:
        assert UserMessage(content="discarded") not in requests[0]
    # Exhausted small windows leave max_tokens unset (provider default).
    assert all(call["max_tokens"] is None for call in calls)
    assert sum(isinstance(e, CompactionEndEvent) for e in events) == 1
    assert isinstance(events[-1], AgentEndEvent)
    assert events[-1].total_turns == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("seeded", [False, True])
async def test_aborted_compaction_does_not_suppress_subsequent_retry(
    make_runtime, monkeypatch, seeded
):
    async def fake_turn(*, turn, **kwargs):
        message = AssistantMessage(
            content=[TextContent(text="step")], usage=Usage(input_tokens=3000, output_tokens=5)
        )
        reason = StopReason.TOOL_USE if turn == 1 else StopReason.STOP
        yield TurnEndEvent(
            turn=turn, assistant_message=message, tool_results=[], stop_reason=reason
        )

    agent = _prepared(make_runtime(2048))
    if seeded:
        _seed_prior_compaction(agent)
    requests = []
    calls = []

    monkeypatch.setattr("kon.loop.run_single_turn", fake_turn)
    monkeypatch.setattr(
        agent.provider, "stream", _record_summary(requests, fail_first=True, calls=calls)
    )

    events = [e async for e in agent.run("hi")]

    compactions = [e for e in events if isinstance(e, CompactionEndEvent)]
    assert len(compactions) == 2
    assert compactions[0].aborted is True
    assert compactions[1].aborted is False
    # Exhausted small windows leave max_tokens unset (provider default).
    assert all(call["max_tokens"] is None for call in calls)
    # Both attempts used the same prompt on the current compacted view.
    expected_prompt = UPDATE_SUMMARIZATION_PROMPT if seeded else SUMMARIZATION_PROMPT
    assert len(requests) == 2
    for request in requests:
        assert request[-1] == InstructionMessage(content=expected_prompt)
        if seeded:
            assert UserMessage(content="discarded") not in request


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cli_window", "model", "provider", "expected_window"),
    [
        # CLI override beats the catalog window.
        (50_000, "deepseek-flash", "deepseek", 50_000),
        # Small override window still clamps against the fitted output cap.
        (8_192, "deepseek-flash", "deepseek", 8_192),
        # Window too small for the request input -> max_tokens=None.
        (1_024, "deepseek-flash", "deepseek", 1_024),
        # Catalog model window when no override is given.
        (None, "deepseek-flash", "deepseek", 1_000_000),
        # Unlisted model + no override falls back to the configured default.
        (None, "local-model", "openai", None),
    ],
)
async def test_compact_now_max_tokens_uses_resolved_context_window(
    make_runtime, monkeypatch, cli_window, model, provider, expected_window
):
    rt = make_runtime(cli_window, model, provider)
    agent = _prepared(rt)
    if expected_window is None:
        expected_window = kon_config.agent.default_context_window
    assert rt._resolve_context_window() == expected_window

    assert rt.session is not None
    rt.session.append_message(UserMessage(content="hello there"))
    rt.session.append_message(
        AssistantMessage(
            content=[TextContent(text="hi")], usage=Usage(input_tokens=3000, output_tokens=5)
        )
    )
    view = rt.session.messages
    entries = list(rt.session.active_entries)
    expected = calculate_request_budget(
        active_entries=entries,
        view_messages=view,
        instruction=SUMMARIZATION_PROMPT,
        context_window=expected_window,
        provider_max_tokens=rt.provider.config.max_tokens,
        buffer_tokens=kon_config.compaction.buffer_tokens,
        system_prompt=agent.system_prompt,
        tools=None,
    )

    calls = []
    monkeypatch.setattr(rt.provider, "stream", _record_summary([], calls=calls))
    await rt.compact_now()

    assert len(calls) == 1
    assert calls[0]["max_tokens"] == expected.max_tokens
    assert calls[0]["tools"] is None
    if cli_window == 1_024:
        # Exhausted window: nothing sensible to send, provider default applies.
        assert expected.max_tokens is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["pause", "continue"])
async def test_run_auto_compaction_pause_and_continue_modes(make_runtime, monkeypatch, mode):
    monkeypatch.setattr(kon_config.compaction, "on_overflow", mode)

    async def fake_turn(*, turn, **kwargs):
        message = AssistantMessage(
            content=[TextContent(text="done")], usage=Usage(input_tokens=3000, output_tokens=5)
        )
        yield TurnEndEvent(
            turn=turn, assistant_message=message, tool_results=[], stop_reason=StopReason.STOP
        )

    agent = _prepared(make_runtime(2048))
    _seed_prior_compaction(agent)
    requests = []

    monkeypatch.setattr("kon.loop.run_single_turn", fake_turn)
    monkeypatch.setattr(agent.provider, "stream", _record_summary(requests))

    events = [e async for e in agent.run("hi")]

    compactions = [e for e in events if isinstance(e, CompactionEndEvent)]
    assert len(compactions) == 1
    assert compactions[0].aborted is False
    # Still-overflowing follow-up turn must not trigger a second compaction.
    assert len(requests) == 1
    assert requests[0][-1] == InstructionMessage(content=UPDATE_SUMMARIZATION_PROMPT)
    assert UserMessage(content="discarded") not in requests[0]

    end = events[-1]
    assert isinstance(end, AgentEndEvent)
    has_continuation = any(
        isinstance(m, UserMessage)
        and isinstance(m.content, str)
        and "Continue if you have next steps" in m.content
        for m in agent.session.all_messages
    )
    if mode == "pause":
        assert end.total_turns == 1
        assert not has_continuation
    else:
        assert end.total_turns == 2
        assert has_continuation


@pytest.mark.asyncio
async def test_compact_now_retention_follows_switched_model_window(make_runtime, monkeypatch):
    # keep_recent_tokens=5000 makes the retention budget window-dependent: the
    # small default window keeps nothing while the switched catalog model's
    # larger window retains the newest whole turn.
    monkeypatch.setattr(kon_config.compaction, "keep_recent_tokens", 5000)
    monkeypatch.setattr(kon_config.agent, "default_context_window", 8192)

    def seed(session):
        session.append_message(UserMessage(content="x" * 80_000))
        session.append_message(AssistantMessage(content=[TextContent(text="old")]))
        session.append_message(UserMessage(content="y" * 8_000))
        session.append_message(AssistantMessage(content=[TextContent(text="mid")]))
        recent_id = session.append_message(UserMessage(content="z" * 16_000))
        session.append_message(
            AssistantMessage(content=[TextContent(text="new")], usage=Usage(input_tokens=100))
        )
        return recent_id

    rt = make_runtime(None, "local-model", "openai")
    agent = _prepared(rt)
    assert rt.session is not None and agent is not None
    recent_id = seed(rt.session)
    target = get_model("deepseek-flash", "deepseek")
    assert target is not None
    rt.switch_model(target)
    assert rt._resolve_context_window() == target.context_window

    assert rt.session is not None and agent is not None and rt.provider is not None
    provider = rt.provider
    entries_before = list(rt.session.active_entries)
    requests = []

    async def record(messages, **kwargs):
        requests.append((messages, kwargs))
        return scripted_stream(TextPart(text="sum"), StreamDone(stop_reason=StopReason.STOP))

    monkeypatch.setattr(provider, "stream", record)
    await rt.compact_now()

    assert len(requests) == 1
    request_messages, kwargs = requests[0]
    expected = prepare_compaction(
        entries_before,
        context_window=rt._resolve_context_window(),
        max_output_tokens=target.max_tokens,
        provider_max_tokens=provider.config.max_tokens,
        buffer_tokens=kon_config.compaction.buffer_tokens,
        keep_recent_tokens=kon_config.compaction.keep_recent_tokens,
        system_prompt=agent.system_prompt,
        tools=None,
    )
    assert expected.retention.kept_from_entry_id == recent_id
    assert request_messages == [
        *expected.retention.summary_messages,
        InstructionMessage(content=expected.prompt),
    ]
    assert kwargs["system_prompt"] == agent.system_prompt
    assert kwargs["tools"] is None
    assert kwargs["max_tokens"] == expected.budget.max_tokens
    request_text = str(request_messages)
    # The pre-cut prefix is summarized while the retained newest turn is
    # excluded from the request and saved as the compaction boundary.
    assert "x" * 80_000 in request_text
    assert "y" * 8_000 in request_text
    assert "z" * 16_000 not in request_text
    entry = next(e for e in reversed(rt.session.active_entries) if isinstance(e, CompactionEntry))
    assert entry.kept_from_entry_id == recent_id

    # The same history under the small default window keeps nothing and sends
    # the full view to the summarizer.
    rt_small = make_runtime(None, "local-model", "openai")
    agent_small = _prepared(rt_small)
    assert rt_small.session is not None and rt_small.provider is not None
    provider_small = rt_small.provider
    seed(rt_small.session)
    view_before = rt_small.session.messages
    entries_small = list(rt_small.session.active_entries)
    monkeypatch.setattr(provider_small, "stream", record)
    await rt_small.compact_now()

    assert len(requests) == 2
    messages_small, kwargs_small = requests[-1]
    assert messages_small[:-1] == view_before
    expected_small = prepare_compaction(
        entries_small,
        context_window=rt_small._resolve_context_window(),
        max_output_tokens=provider_small.config.max_tokens,
        provider_max_tokens=provider_small.config.max_tokens,
        buffer_tokens=kon_config.compaction.buffer_tokens,
        keep_recent_tokens=kon_config.compaction.keep_recent_tokens,
        system_prompt=agent_small.system_prompt,
        tools=None,
    )
    assert expected_small.retention.kept_from_entry_id is None
    assert messages_small == [
        *expected_small.retention.summary_messages,
        InstructionMessage(content=expected_small.prompt),
    ]
    assert kwargs_small["system_prompt"] == agent_small.system_prompt
    assert kwargs_small["tools"] is None
    assert kwargs_small["max_tokens"] == expected_small.budget.max_tokens
    entry = next(
        e for e in reversed(rt_small.session.active_entries) if isinstance(e, CompactionEntry)
    )
    assert entry.kept_from_entry_id is None
