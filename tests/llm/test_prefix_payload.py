"""End-to-end Anthropic payload coverage for Issue #40 prompt prefix caching.

Exercises the real request path rather than the private converters alone:

- instruction requests (compaction summary / handoff prompt) mark the
  ``InstructionMessage`` and the nearest preceding user-role entry so the
  serialized history through that entry deep-equals the previous request,
  including when an empty assistant entry is dropped during conversion;
- the real ``build_system_prompt`` output renders as a cached static block
  plus an uncached dynamic block on both Anthropic payload paths, with date
  and Git content exclusively in the dynamic block;
- an offline Issue #40 reproduction with active tools and changed project
  instructions confirms first-call tool definitions and synchronized
  header/agent prompts;
- a parametrized caller-level regression drives a TOOL_USE first attempt
  followed by a failed tool-free retry through automatic compaction, manual
  ``compact_now``, and ``create_handoff`` with active tools, asserting the
  ``[tool_defs, None]`` call sequence and unchanged session state.
"""

import os
import subprocess
from typing import Any, cast

import pytest

from kon import Config, reset_config, set_config
from kon import config as kon_config
from kon.context import Context
from kon.core.compaction import SUMMARIZATION_PROMPT
from kon.core.handoff import format_handoff_prompt
from kon.core.system_prompt import split_system_prompt
from kon.core.types import (
    AssistantMessage,
    InstructionMessage,
    Message,
    StopReason,
    StreamDone,
    TextContent,
    ThinkingContent,
    ToolCallDelta,
    ToolCallStart,
    Usage,
    UserMessage,
)
from kon.events import CompactionEndEvent
from kon.llm.base import LLMStream, ProviderConfig
from kon.llm.providers.anthropic import AnthropicProvider
from kon.llm.providers.copilot_anthropic import CopilotAnthropicProvider
from kon.llm.providers.mock import MockProvider
from kon.loop import build_system_prompt
from kon.runtime import ConversationRuntime
from kon.session import Session
from kon.tools import get_tool_definitions, get_tools

_GIT_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
)


def _run_git(repo, *args: str) -> None:
    env = os.environ.copy()
    for name in _GIT_ENV_VARS:
        env.pop(name, None)
    subprocess.run(
        ["git", *args], cwd=str(repo), check=True, capture_output=True, text=True, env=env
    )


def _init_git_repo(repo) -> None:
    repo.mkdir()
    _run_git(repo, "init")
    _run_git(repo, "config", "user.email", "kon@example.com")
    _run_git(repo, "config", "user.name", "Kon")
    (repo / "a.txt").write_text("hello\n", encoding="utf-8")
    _run_git(repo, "add", "a.txt")
    _run_git(repo, "commit", "-m", "init")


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


def _anthropic_payload_provider() -> tuple[AnthropicProvider, _DummyMessages]:
    provider = AnthropicProvider.__new__(AnthropicProvider)
    provider.config = ProviderConfig(model="claude-sonnet-4.6", thinking_level="none")
    dummy_messages = _DummyMessages()
    provider._client = cast(Any, type("DummyClient", (), {"messages": dummy_messages})())
    return provider, dummy_messages


def _copilot_payload_provider() -> tuple[CopilotAnthropicProvider, _DummyMessages]:
    provider = CopilotAnthropicProvider.__new__(CopilotAnthropicProvider)
    provider.config = ProviderConfig(model="claude-sonnet-4.6", thinking_level="none")
    dummy_messages = _DummyMessages()
    client = cast(Any, type("DummyClient", (), {"messages": dummy_messages})())

    async def fake_ensure_client(messages: list[Message]) -> Any:
        return client

    provider._ensure_client = fake_ensure_client
    return provider, dummy_messages


@pytest.fixture(params=["anthropic", "copilot-anthropic"], ids=["anthropic", "copilot-anthropic"])
def payload_provider(request) -> tuple[Any, _DummyMessages]:
    if request.param == "anthropic":
        return _anthropic_payload_provider()
    return _copilot_payload_provider()


async def _drain(stream) -> None:
    async for _ in stream:
        pass


def _count_cache_controls(system_blocks: list, converted_messages: list) -> int:
    total = sum(1 for block in system_blocks if "cache_control" in block)
    for entry in converted_messages:
        content = entry.get("content")
        blocks = content if isinstance(content, list) else [content]
        total += sum(1 for block in blocks if isinstance(block, dict) and "cache_control" in block)
    return total


@pytest.mark.asyncio
async def test_instruction_request_preserves_serialized_prefix(payload_provider):
    provider, dummy_messages = payload_provider
    system_prompt = (
        "Static rules\n\n# Env\n\nCurrent date: today\nCurrent working directory: /tmp/x"
    )

    u1 = UserMessage(content="first question")
    a1 = AssistantMessage(content=[TextContent(text="first answer")])
    u2 = UserMessage(content="second question")
    a2 = AssistantMessage(content=[TextContent(text="second answer")])
    instruction = InstructionMessage(content="Summarize the conversation.")

    previous = await provider._stream_impl(messages=[u1, a1, u2], system_prompt=system_prompt)
    await _drain(previous)
    extended = await provider._stream_impl(
        messages=[u1, a1, u2, a2, instruction], system_prompt=system_prompt
    )
    await _drain(extended)

    assert len(dummy_messages.calls) == 2
    before, after = dummy_messages.calls
    # Serialized history through the previous tail is identical, cache markers included.
    assert after["messages"][: len(before["messages"])] == before["messages"]
    # The instruction and the previous tail (u2) carry breakpoints; a2 does not.
    assert "cache_control" in str(after["messages"][-1])
    assert "cache_control" in str(after["messages"][2])
    assert "cache_control" not in str(after["messages"][3])
    assert _count_cache_controls(after["system"], after["messages"]) == 3


@pytest.mark.asyncio
async def test_instruction_request_marks_tail_after_dropped_empty_assistant(payload_provider):
    provider, dummy_messages = payload_provider
    system_prompt = "Static\n\n# Env\n\nCurrent date: today"

    u1 = UserMessage(content="u1")
    a1 = AssistantMessage(content=[TextContent(text="a1")])
    u2 = UserMessage(content="u2")
    # Unsigned thinking converts to empty content and is omitted from the payload.
    dropped = AssistantMessage(content=[ThinkingContent(thinking="unsigned", signature=None)])
    instruction = InstructionMessage(content="sum")

    previous = await provider._stream_impl(messages=[u1, a1, u2], system_prompt=system_prompt)
    await _drain(previous)
    extended = await provider._stream_impl(
        messages=[u1, a1, u2, dropped, instruction], system_prompt=system_prompt
    )
    await _drain(extended)

    assert len(dummy_messages.calls) == 2
    before, after = dummy_messages.calls
    # The dropped assistant leaves [u1, a1, u2, instruction]; the nearest
    # preceding user-role entry (u2) still matches the previous request's tail.
    assert [entry["role"] for entry in after["messages"]] == ["user", "assistant", "user", "user"]
    assert after["messages"][: len(before["messages"])] == before["messages"]
    assert "cache_control" in str(after["messages"][2])
    assert "cache_control" in str(after["messages"][3])
    assert "cache_control" not in str(after["messages"][1])
    assert _count_cache_controls(after["system"], after["messages"]) == 3


@pytest.mark.asyncio
async def test_real_prompt_builder_dynamic_block_exclusively(
    payload_provider, tmp_path, monkeypatch
):
    provider, dummy_messages = payload_provider
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    (repo / "AGENTS.md").write_text(
        "# Guidelines\n\nRULE-MARKER-42: keep it simple.\n", encoding="utf-8"
    )
    for name in _GIT_ENV_VARS:
        monkeypatch.delenv(name, raising=False)

    set_config(Config({"llm": {"system_prompt": {"git_context": True}}}))
    try:
        prompt = build_system_prompt(str(repo), Context.load(str(repo)), tools=get_tools(["read"]))
    finally:
        reset_config()

    static_text, dynamic_text = split_system_prompt(prompt)
    assert static_text and dynamic_text
    # Date and Git content occur exclusively in the dynamic block.
    for marker in ("Current date:", "Current working directory:", "# Git Context", "# Env"):
        assert marker in dynamic_text
        assert marker not in static_text
    # Static content: base prompt, tool guidelines, and project instructions.
    assert "RULE-MARKER-42" in static_text
    assert "# Tool usage" in static_text
    assert "RULE-MARKER-42" not in dynamic_text

    stream = await provider._stream_impl(
        messages=[UserMessage(content="hi")],
        system_prompt=prompt,
        tools=get_tool_definitions(get_tools(["read"])),
    )
    await _drain(stream)

    kwargs = dummy_messages.calls[0]
    system = kwargs["system"]
    assert len(system) == 2
    assert system[0]["text"] == static_text
    assert system[0]["cache_control"] == {"type": "ephemeral"}
    assert system[1]["text"] == dynamic_text
    assert "cache_control" not in system[1]
    # First-call tool definitions reach the Anthropic payload.
    assert kwargs["tools"] and kwargs["tools"][0]["name"] == "read"


class _RecordingProvider(MockProvider):
    """MockProvider recording every ``stream()`` request's inputs."""

    def __init__(self, scenario: str = "simple_text") -> None:
        super().__init__(scenario=scenario)
        self.requests: list[dict] = []

    async def _stream_impl(
        self, messages, *, system_prompt=None, tools=None, temperature=None, max_tokens=None
    ):
        self.requests.append(
            {
                "messages": list(messages),
                "system_prompt": system_prompt,
                "tools": tools,
                "max_tokens": max_tokens,
                "temperature": temperature,
            }
        )
        return await super()._stream_impl(
            messages,
            system_prompt=system_prompt,
            tools=tools,
            temperature=temperature,
            max_tokens=max_tokens,
        )


def _persisted_prompt(session: Session) -> str | None:
    path = session.session_file
    assert path is not None
    session.ensure_persisted()
    return Session.load(path).system_prompt


@pytest.mark.asyncio
async def test_issue40_offline_active_tools_and_changed_instructions(
    tmp_path, session_dir, monkeypatch
):
    workdir = tmp_path / "project"
    workdir.mkdir()
    agents_md = workdir / "AGENTS.md"
    agents_md.write_text("# Rules\n\nRULE-MARKER-ONE: be brief.\n", encoding="utf-8")
    for name in _GIT_ENV_VARS:
        monkeypatch.delenv(name, raising=False)

    tools = get_tools(["read"])
    tool_defs = get_tool_definitions(tools)
    provider = _RecordingProvider()

    runtime = ConversationRuntime(
        cwd=str(workdir),
        model="mock-model",
        model_provider="mock",
        api_key=None,
        base_url=None,
        thinking_level="none",
        tools=tools,
    )
    runtime.provider = provider

    first = runtime.new_session()
    assert first.system_prompt is not None and "RULE-MARKER-ONE" in first.system_prompt

    # Changed project instructions must reach the next reset's prompt.
    agents_md.write_text("# Rules\n\nRULE-MARKER-TWO: be thorough.\n", encoding="utf-8")
    second = runtime.new_session()

    session = runtime.session
    agent = runtime.agent
    assert session is second and agent is not None
    assert session.system_prompt == agent.system_prompt
    assert "RULE-MARKER-TWO" in agent.system_prompt
    assert "RULE-MARKER-ONE" not in agent.system_prompt
    assert _persisted_prompt(session) == agent.system_prompt

    # Seed history, then force a no-retention compaction so the summary
    # request carries view messages plus the final instruction.
    monkeypatch.setattr(kon_config.compaction, "keep_recent_tokens", 0)
    session.append_message(UserMessage(content="question"))
    session.append_message(
        AssistantMessage(content=[TextContent(text="answer")], stop_reason=StopReason.STOP)
    )

    await runtime.compact_now()
    assert len(provider.requests) == 1
    summary_request = provider.requests[0]
    assert summary_request["tools"] == tool_defs
    assert summary_request["messages"][-1] == InstructionMessage(content=SUMMARIZATION_PROMPT)

    await runtime.create_handoff("continue the work")
    assert len(provider.requests) == 2
    handoff_request = provider.requests[1]
    assert handoff_request["tools"] == tool_defs
    assert handoff_request["messages"][-1] == InstructionMessage(
        content=format_handoff_prompt("continue the work")
    )

    # The handoff destination inherits the same synchronized prompt.
    assert runtime.session is not session
    assert runtime.session is not None
    assert runtime.agent is not None
    assert runtime.session.system_prompt == runtime.agent.system_prompt
    assert "RULE-MARKER-TWO" in runtime.agent.system_prompt

    # Replay the recorded summary request through the real Anthropic payload
    # path: active tools, split system blocks, and instruction marking.
    anthropic, dummy_messages = _anthropic_payload_provider()
    stream = await anthropic._stream_impl(
        messages=summary_request["messages"],
        system_prompt=summary_request["system_prompt"],
        tools=summary_request["tools"],
        max_tokens=summary_request["max_tokens"],
    )
    await _drain(stream)

    kwargs = dummy_messages.calls[0]
    assert kwargs["tools"] and kwargs["tools"][0]["name"] == "read"
    system = kwargs["system"]
    assert len(system) == 2
    assert system[0]["cache_control"] == {"type": "ephemeral"}
    assert "RULE-MARKER-TWO" in system[0]["text"]
    assert "Current date:" not in system[0]["text"]
    assert "Current date:" in system[1]["text"]
    assert "cache_control" not in system[1]

    converted = kwargs["messages"]
    assert converted[-1]["role"] == "user"
    assert "cache_control" in str(converted[-1])
    # The previous tail (the seeded user question) keeps its breakpoint.
    assert converted[0]["role"] == "user"
    assert "cache_control" in str(converted[0])
    assert _count_cache_controls(system, converted) <= 3


def _stream_of(*parts) -> LLMStream:
    async def _iter():
        for part in parts:
            yield part

    stream = LLMStream()
    stream.set_iterator(_iter())
    return stream


class _QueuedProvider(MockProvider):
    """MockProvider replaying queued streams and recording every request."""

    def __init__(self, streams: list[LLMStream]) -> None:
        super().__init__(scenario="simple_text")
        self._streams = list(streams)
        self.requests: list[dict] = []

    async def stream(
        self, messages, *, system_prompt=None, tools=None, temperature=None, max_tokens=None
    ) -> LLMStream:
        self.requests.append(
            {
                "messages": list(messages),
                "system_prompt": system_prompt,
                "tools": tools,
                "max_tokens": max_tokens,
                "temperature": temperature,
            }
        )
        if not self._streams:
            raise AssertionError("queued streams exhausted")
        return self._streams.pop(0)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["automatic", "manual", "handoff"])
async def test_tool_enabled_generation_failure_preserves_state(path, tmp_path, session_dir):
    """Active tools + TOOL_USE then failed tool-free retry through real callers.

    Covers task 4.7: the first attempt sends the active tool definitions,
    earns the single permitted ``tools=None`` retry, and the retry's failure
    aborts automatic compaction or raises for manual compaction and handoff
    while leaving session entries, links, and prompts/contexts unchanged.
    """
    workdir = tmp_path / "project"
    workdir.mkdir()
    (workdir / "AGENTS.md").write_text("# Rules\n\nRULE-MARKER: be brief.\n", encoding="utf-8")

    tools = get_tools(["read"])
    tool_defs = get_tool_definitions(tools)
    provider = _QueuedProvider(
        [
            _stream_of(
                ToolCallStart(id="call-1", name="read", index=0, arguments={}),
                ToolCallDelta(index=0, arguments_delta='{"path": "a.txt"}'),
                StreamDone(stop_reason=StopReason.TOOL_USE),
            ),
            _stream_of(StreamDone(stop_reason=StopReason.LENGTH)),
        ]
    )

    runtime = ConversationRuntime(
        cwd=str(workdir),
        model="mock-model",
        model_provider="mock",
        api_key=None,
        base_url=None,
        thinking_level="none",
        tools=tools,
    )
    runtime.provider = provider
    runtime.new_session()

    session = runtime.session
    agent = runtime.agent
    assert session is not None and agent is not None
    agent.config.context_window = 8192

    session.append_message(UserMessage(content="question"))
    session.append_message(
        AssistantMessage(
            content=[TextContent(text="answer")],
            usage=Usage(input_tokens=7000, output_tokens=10),
            stop_reason=StopReason.STOP,
        )
    )

    entries_before = session.entries
    messages_before = session.messages
    prompt_before = agent.system_prompt
    agent_context_before = agent.context
    runtime_context_before = runtime.context

    if path == "automatic":
        events = [
            event
            async for event in agent._check_compaction(StopReason.STOP, agent.system_prompt, None)
        ]
        assert [event.type for event in events] == ["compaction_start", "compaction_end"]
        end_event = events[-1]
        assert isinstance(end_event, CompactionEndEvent)
        assert end_event.aborted is True
    elif path == "manual":
        with pytest.raises(RuntimeError, match="Summary generation failed"):
            await runtime.compact_now()
    else:
        with pytest.raises(RuntimeError, match="Handoff generation failed"):
            await runtime.create_handoff("continue the work")

    # First attempt carried active tool definitions; the permitted retry dropped them.
    assert len(provider.requests) == 2
    first_call, retry_call = provider.requests
    assert first_call["tools"] == tool_defs
    assert retry_call["tools"] is None
    assert retry_call["messages"] == first_call["messages"]
    assert first_call["system_prompt"] == prompt_before

    # Failure left session history, handoff links, and prompts/contexts untouched.
    assert session.entries == entries_before
    assert session.messages == messages_before
    assert runtime.session is session
    assert agent.system_prompt == prompt_before
    assert agent.context is agent_context_before
    assert runtime.context is runtime_context_before
