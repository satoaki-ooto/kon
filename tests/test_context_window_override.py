import pytest
from conftest import scripted_stream

from kon import config as kon_config
from kon.core.compaction import UPDATE_SUMMARIZATION_PROMPT, fit_output_tokens
from kon.core.types import (
    AssistantMessage,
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


@pytest.mark.asyncio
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
    make_runtime, monkeypatch, window, input_tokens, turns, compactions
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
    leaf = agent.session.append_message(UserMessage(content="discarded"))
    agent.session.append_compaction("previous", first_kept_entry_id=leaf, tokens_before=3000)
    requests = []

    async def record(messages, **kwargs):
        requests.append(messages)
        return scripted_stream(TextPart(text="updated"), StreamDone(stop_reason=StopReason.STOP))

    monkeypatch.setattr("kon.loop.run_single_turn", fake_turn)
    monkeypatch.setattr(agent.provider, "stream", record)

    events = [e async for e in agent.run("hi")]

    assert len(requests) == compactions
    if compactions:
        assert requests[0][-1] == UserMessage(content=UPDATE_SUMMARIZATION_PROMPT)
        assert UserMessage(content="discarded") not in requests[0]
    assert sum(isinstance(e, CompactionEndEvent) for e in events) == compactions
    assert isinstance(events[-1], AgentEndEvent)
    assert events[-1].total_turns == turns


@pytest.mark.asyncio
async def test_small_window_tool_use_does_not_compact_every_turn(make_runtime, monkeypatch):
    async def fake_turn(*, turn, **kwargs):
        message = AssistantMessage(
            content=[TextContent(text="step")], usage=Usage(input_tokens=3000, output_tokens=5)
        )
        reason = StopReason.TOOL_USE if turn < 4 else StopReason.STOP
        yield TurnEndEvent(
            turn=turn, assistant_message=message, tool_results=[], stop_reason=reason
        )

    async def fake_summary(*args, **kwargs):
        return "summary"

    monkeypatch.setattr("kon.loop.run_single_turn", fake_turn)
    monkeypatch.setattr("kon.loop.generate_summary", fake_summary)

    events = [e async for e in _prepared(make_runtime(2048)).run("hi")]

    assert sum(isinstance(e, CompactionEndEvent) for e in events) == 1
    assert isinstance(events[-1], AgentEndEvent)
    assert events[-1].total_turns == 4


@pytest.mark.asyncio
async def test_aborted_compaction_does_not_suppress_subsequent_retry(make_runtime, monkeypatch):
    summary_calls = 0

    async def fake_turn(*, turn, **kwargs):
        message = AssistantMessage(
            content=[TextContent(text="step")], usage=Usage(input_tokens=3000, output_tokens=5)
        )
        reason = StopReason.TOOL_USE if turn == 1 else StopReason.STOP
        yield TurnEndEvent(
            turn=turn, assistant_message=message, tool_results=[], stop_reason=reason
        )

    async def flaky_summary(*args, **kwargs):
        nonlocal summary_calls
        summary_calls += 1
        if summary_calls == 1:
            raise RuntimeError("transient compaction error")
        return "summary"

    monkeypatch.setattr("kon.loop.run_single_turn", fake_turn)
    monkeypatch.setattr("kon.loop.generate_summary", flaky_summary)

    events = [e async for e in _prepared(make_runtime(2048)).run("hi")]

    compactions = [e for e in events if isinstance(e, CompactionEndEvent)]
    assert len(compactions) == 2
    assert compactions[0].aborted is True
    assert compactions[1].aborted is False
