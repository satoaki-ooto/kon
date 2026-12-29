import json
import math
from collections.abc import AsyncIterator, Sequence
from typing import NamedTuple

import pytest
from pydantic import ValidationError

from kon.config import Config
from kon.core.compaction import (
    IMAGE_TOKEN_ESTIMATE,
    SUMMARIZATION_PROMPT,
    SUMMARY_USER_PROMPT,
    UPDATE_SUMMARIZATION_PROMPT,
    CompactionPlan,
    calibrate_token_scale,
    estimate_message_tokens,
    estimate_request_input_tokens,
    estimate_text_tokens,
    estimate_tools_tokens,
    generate_summary,
    plan_compaction,
    summary_max_tokens,
    usable_context_window,
)
from kon.core.handoff import generate_handoff_prompt
from kon.core.types import (
    AssistantMessage,
    ImageContent,
    Message,
    StopReason,
    StreamDone,
    StreamError,
    StreamPart,
    TextContent,
    TextPart,
    ThinkingContent,
    ToolCall,
    ToolDefinition,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from kon.llm.base import LLMStream
from kon.llm.providers.mock import MockProvider


class _TrackingStream(LLMStream):
    """Stream fake whose iteration never auto-closes.

    ``LLMStream.__anext__`` closes the stream itself on exhaustion or error,
    which would mask a missing ``finally: await stream.aclose()`` in the code
    under test. This override iterates a fixed part list and only counts
    explicit ``aclose()`` calls.
    """

    def __init__(self, parts: list[StreamPart], *, fail_at: int | None = None) -> None:
        super().__init__()
        self.aclose_calls = 0
        self._parts = parts
        self._fail_at = fail_at
        self._index = 0

    def __aiter__(self) -> AsyncIterator[StreamPart]:
        return self

    async def __anext__(self) -> StreamPart:
        if self._index >= len(self._parts):
            raise StopAsyncIteration
        if self._fail_at is not None and self._index == self._fail_at:
            self._index += 1
            raise RuntimeError("stream exploded")
        part = self._parts[self._index]
        self._index += 1
        return part

    async def aclose(self) -> None:
        self.aclose_calls += 1


class _StreamCall(NamedTuple):
    messages: list[Message]
    system_prompt: str | None
    tools: list[ToolDefinition] | None
    max_tokens: int | None


class _ScriptedProvider(MockProvider):
    """Returns scripted streams and records stream() arguments."""

    def __init__(self) -> None:
        super().__init__(scenario="simple_text")
        self._streams: list[_TrackingStream] = []
        self.calls: list[_StreamCall] = []

    def push(self, stream: _TrackingStream) -> None:
        self._streams.append(stream)

    async def stream(
        self,
        messages: list[Message],
        *,
        system_prompt: str | None = None,
        tools: list[ToolDefinition] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> LLMStream:
        self.calls.append(
            _StreamCall(
                messages=messages, system_prompt=system_prompt, tools=tools, max_tokens=max_tokens
            )
        )
        return self._streams.pop(0)


def _done(reason: StopReason) -> StreamDone:
    return StreamDone(stop_reason=reason)


def _user(text: str, entry_id: str) -> tuple[str | None, Message]:
    return (entry_id, UserMessage(content=text))


def _assistant(
    text: str, entry_id: str | None, usage: Usage | None = None
) -> tuple[str | None, Message]:
    return (entry_id, AssistantMessage(content=[TextContent(text=text)], usage=usage))


def _summary_pair(summary: str = "prior summary") -> list[tuple[str | None, Message]]:
    return [
        (None, UserMessage(content=SUMMARY_USER_PROMPT)),
        (None, AssistantMessage(content=[TextContent(text=summary)], stop_reason=StopReason.STOP)),
    ]


def _plan(
    view_items: Sequence[tuple[str | None, Message]],
    *,
    has_previous_summary: bool = False,
    calibration_start: int = 0,
    context_window: int = 100_000,
    max_output_tokens: int = 0,
    provider_max_tokens: int | None = None,
    buffer_tokens: int = 10_000,
    keep_recent_tokens: int = 20_000,
    system_prompt: str | None = None,
    tools: Sequence[ToolDefinition] | None = None,
    include_continue_prompt: bool = False,
) -> CompactionPlan:
    return plan_compaction(
        view_items,
        has_previous_summary=has_previous_summary,
        calibration_start=calibration_start,
        context_window=context_window,
        max_output_tokens=max_output_tokens,
        provider_max_tokens=provider_max_tokens,
        buffer_tokens=buffer_tokens,
        keep_recent_tokens=keep_recent_tokens,
        system_prompt=system_prompt,
        tools=tools,
        include_continue_prompt=include_continue_prompt,
    )


def _tool_turn(
    user_text: str, user_id: str, call_id: str, result_text: str
) -> list[tuple[str | None, Message]]:
    """One complete tool-using turn: user -> ToolCall -> result -> reply."""
    return [
        (user_id, UserMessage(content=user_text)),
        (
            f"{call_id}-call",
            AssistantMessage(
                content=[ToolCall(id=call_id, name="read", arguments={"path": "f.txt"})]
            ),
        ),
        (
            f"{call_id}-result",
            ToolResultMessage(
                tool_call_id=call_id, tool_name="read", content=[TextContent(text=result_text)]
            ),
        ),
        (f"{call_id}-done", AssistantMessage(content=[TextContent(text="done")])),
    ]


def _tool_exchange_ids(messages: Sequence[Message]) -> tuple[set[str], set[str]]:
    """(ToolCall ids, ToolResultMessage tool_call_ids) within one message region."""
    call_ids: set[str] = set()
    result_ids: set[str] = set()
    for msg in messages:
        if isinstance(msg, AssistantMessage):
            for part in msg.content:
                if isinstance(part, ToolCall):
                    call_ids.add(part.id)
        elif isinstance(msg, ToolResultMessage):
            result_ids.add(msg.tool_call_id)
    return call_ids, result_ids


# ---------------------------------------------------------------------------
# keep_recent_tokens config
# ---------------------------------------------------------------------------


class TestKeepRecentTokensConfig:
    def test_default_value(self):
        assert Config({}).compaction.keep_recent_tokens == 20_000

    def test_explicit_value_and_zero(self):
        assert (
            Config({"compaction": {"keep_recent_tokens": 5_000}}).compaction.keep_recent_tokens
            == 5_000
        )
        assert Config({"compaction": {"keep_recent_tokens": 0}}).compaction.keep_recent_tokens == 0

    def test_omitted_key_loads_default(self):
        cfg = Config({"compaction": {"buffer_tokens": 5_000}})
        assert cfg.compaction.keep_recent_tokens == 20_000

    def test_negative_rejected(self):
        with pytest.raises(ValidationError):
            Config({"compaction": {"keep_recent_tokens": -1}})


# ---------------------------------------------------------------------------
# Token estimation helpers
# ---------------------------------------------------------------------------


class TestEstimateHelpers:
    def test_usable_context_window(self):
        assert usable_context_window(200_000, 16_000, 20_000) == 184_000
        assert usable_context_window(10_000, 0, 1_000) == 10_000
        assert usable_context_window(8_000, 16_384, 20_000) == 6_000

    def test_estimate_text_tokens(self):
        assert estimate_text_tokens("") == 0
        assert estimate_text_tokens("a") == 1
        assert estimate_text_tokens("abcd") == 1
        assert estimate_text_tokens("abcde") == 2

    def test_estimate_message_tokens_user_string(self):
        assert estimate_message_tokens(UserMessage(content="hello")) == estimate_text_tokens(
            "hello"
        )

    def test_estimate_message_tokens_user_parts(self):
        message = UserMessage(
            content=[TextContent(text="hi"), ImageContent(data="aGk=", mime_type="image/png")]
        )
        assert (
            estimate_message_tokens(message) == estimate_text_tokens("hi") + IMAGE_TOKEN_ESTIMATE
        )

    def test_estimate_message_tokens_assistant(self):
        arguments = {"path": "f.txt", "line": 3}
        message = AssistantMessage(
            content=[
                TextContent(text="ok"),
                ThinkingContent(thinking="hmm"),
                ToolCall(id="t1", name="read", arguments=arguments),
            ]
        )
        expected = (
            estimate_text_tokens("ok")
            + estimate_text_tokens("hmm")
            + estimate_text_tokens("read")
            + estimate_text_tokens(json.dumps(arguments))
        )
        assert estimate_message_tokens(message) == expected

    def test_estimate_message_tokens_tool_result(self):
        message = ToolResultMessage(
            tool_call_id="t1",
            tool_name="bash",
            content=[TextContent(text="out"), ImageContent(data="aGk=", mime_type="image/png")],
        )
        expected = (
            estimate_text_tokens("bash") + estimate_text_tokens("out") + IMAGE_TOKEN_ESTIMATE
        )
        assert estimate_message_tokens(message) == expected

    def test_estimate_tools_tokens(self):
        tool = ToolDefinition(
            name="read",
            description="Read files",
            parameters={"type": "object", "properties": {"path": {"type": "string"}}},
        )
        expected = (
            estimate_text_tokens("read")
            + estimate_text_tokens("Read files")
            + estimate_text_tokens(json.dumps(tool.parameters))
        )
        assert estimate_tools_tokens([tool]) == expected
        assert estimate_tools_tokens([]) == 0
        assert estimate_tools_tokens(None) == 0


class TestCalibrateTokenScale:
    def test_no_usage_returns_unit_scale(self):
        messages: list[Message] = [
            UserMessage(content="hi"),
            AssistantMessage(content=[TextContent(text="hello")]),
        ]
        assert calibrate_token_scale(messages) == (1.0, None, None)

    def test_calibrates_from_last_usage(self):
        messages: list[Message] = [
            AssistantMessage(content=[TextContent(text="old")], usage=Usage(input_tokens=10_000)),
            UserMessage(content="next"),
            AssistantMessage(content=[TextContent(text="new")], usage=Usage(input_tokens=400)),
        ]
        scale, actual, u_idx = calibrate_token_scale(messages)
        assert u_idx == 2
        assert actual == 400
        denominator = sum(estimate_message_tokens(m) for m in messages[:3])
        assert scale == pytest.approx(max(1.0, 400 / max(1, denominator)))

    def test_usage_before_calibration_start_is_ignored(self):
        messages: list[Message] = [
            AssistantMessage(content=[TextContent(text="old")], usage=Usage(input_tokens=10_000)),
            UserMessage(content="next"),
            AssistantMessage(content=[TextContent(text="new")]),
        ]
        assert calibrate_token_scale(messages, calibration_start=1) == (1.0, None, None)
        scale, actual, u_idx = calibrate_token_scale(messages, calibration_start=0)
        assert u_idx == 0
        assert actual == 10_000
        assert scale > 1.0

    def test_scale_floored_at_one(self):
        messages: list[Message] = [
            UserMessage(content="x" * 4000),
            AssistantMessage(content=[TextContent(text="tiny")], usage=Usage(input_tokens=10)),
        ]
        scale, _, _ = calibrate_token_scale(messages)
        assert scale == 1.0


class TestEstimateRequestInputTokens:
    def test_unit_scale_formula(self):
        messages: list[Message] = [
            UserMessage(content="hello"),
            AssistantMessage(content=[TextContent(text="hi there")]),
        ]
        result = estimate_request_input_tokens(messages, "do the thing")
        expected = math.ceil(
            sum(estimate_message_tokens(m) for m in messages) * 1.0
        ) + estimate_text_tokens("do the thing")
        assert result == expected

    def test_system_prompt_scales_with_history(self):
        messages: list[Message] = [UserMessage(content="hello")]
        with_system = estimate_request_input_tokens(messages, "instr", system_prompt="sys")
        without_system = estimate_request_input_tokens(messages, "instr")
        assert with_system > without_system

    def test_explicit_scale_is_used_directly(self):
        messages: list[Message] = [UserMessage(content="hello")]
        result = estimate_request_input_tokens(messages, "instr", scale=2.5)
        expected = math.ceil(estimate_message_tokens(messages[0]) * 2.5) + estimate_text_tokens(
            "instr"
        )
        assert result == expected

    def test_scale_below_one_floored(self):
        messages: list[Message] = [UserMessage(content="hello")]
        assert estimate_request_input_tokens(
            messages, "instr", scale=0.5
        ) == estimate_request_input_tokens(messages, "instr", scale=1.0)

    def test_tools_only_affect_calibration_denominator(self):
        big_tool = ToolDefinition(
            name="t" * 400, description="d" * 400, parameters={"type": "object"}
        )
        messages: list[Message] = [
            UserMessage(content="x" * 400),
            AssistantMessage(content=[TextContent(text="y")], usage=Usage(input_tokens=100_000)),
        ]
        without_tools = estimate_request_input_tokens(messages, "instr", tools=None)
        with_tools = estimate_request_input_tokens(messages, "instr", tools=[big_tool])
        # tools are not part of the request estimate itself, but they inflate the
        # calibration denominator and therefore lower the scale.
        assert with_tools < without_tools


# ---------------------------------------------------------------------------
# plan_compaction
# ---------------------------------------------------------------------------


class TestPlanCompaction:
    def test_first_compaction_cuts_at_user_message_boundary(self):
        view = [
            _user("old question " * 200, "u0"),
            _assistant("old answer " * 200, "a0"),
            _user("mid question", "u1"),
            _assistant("mid answer", "a1"),
            _user("recent question", "u2"),
            _assistant("recent answer", "a2"),
        ]
        plan = _plan(view, keep_recent_tokens=60)

        assert plan.kept_from_entry_id == "u1"
        assert plan.is_update is False
        assert len(plan.messages_to_summarize) == 2
        assert plan.messages_to_summarize[0].content == "old question " * 200

    def test_keep_recent_tokens_zero_keeps_nothing(self):
        view = [
            _user("old question", "u0"),
            _assistant("old answer", "a0"),
            _user("recent question", "u1"),
            _assistant("recent answer", "a1"),
        ]
        plan = _plan(view, keep_recent_tokens=0)

        assert plan.kept_from_entry_id is None
        assert plan.messages_to_summarize == [msg for _, msg in view]
        assert plan.is_update is False

    def test_oversized_turn_falls_back_to_keep_nothing(self):
        view = [*_summary_pair(), _user("x" * 4000, "u1"), _assistant("y" * 4000, "a1")]
        plan = _plan(view, has_previous_summary=True, keep_recent_tokens=10)

        assert plan.kept_from_entry_id is None
        assert len(plan.messages_to_summarize) == 4
        assert plan.is_update is True

    def test_compaction_with_only_summary_pair_keeps_nothing(self):
        view = _summary_pair()
        plan = _plan(view, has_previous_summary=True)

        assert plan.kept_from_entry_id is None
        assert plan.messages_to_summarize == [msg for _, msg in view]
        assert plan.is_update is True

    def test_second_compaction_never_reselects_previous_kept_start(self):
        view = [
            *_summary_pair(),
            _user("previously kept question", "prev_u"),
            _assistant("previously kept answer", "prev_a"),
            _user("brand new question", "new_u"),
            _assistant("brand new answer", "new_a"),
        ]
        plan = _plan(view, has_previous_summary=True, keep_recent_tokens=20_000)

        # "prev_u" sits at index 2 (protected); the oldest eligible boundary is "new_u".
        assert plan.kept_from_entry_id == "new_u"
        assert plan.kept_from_entry_id != "prev_u"
        assert plan.is_update is True
        assert len(plan.messages_to_summarize) == 4
        assert plan.messages_to_summarize[0].content == SUMMARY_USER_PROMPT

    def test_keep_budget_capped_at_thirty_percent_of_usable(self):
        # usable = 10_000 -> 30% cap = 3_000; keep_recent_tokens and the
        # window-remainder term are both larger, so the cap binds.
        view = [
            *_summary_pair(),
            ("a2", AssistantMessage(content=[TextContent(text="x" * 4000)])),
            _user("v " * 2000, "u3"),
            _assistant("v " * 2000, "a3"),
            _user("w " * 2800, "u4"),
            _assistant("w " * 2800, "a4"),
        ]
        plan = _plan(
            view,
            has_previous_summary=True,
            context_window=10_000,
            buffer_tokens=1_000,
            keep_recent_tokens=50_000,
        )

        # suffix from "u4" is ~2_800 (fits 3_000); adding "u3"/"a3" reaches ~4_800.
        assert plan.kept_from_entry_id == "u4"

    def test_keep_budget_clamped_by_usable_window_remainder(self):
        # usable = 2_000, reservation = 1_500 -> remainder term = 2_000 - 1_500 - 6 = 494
        # which is below both the 30% cap (600) and keep_recent_tokens.
        view = [
            *_summary_pair(),
            _user("old " * 800, "u2"),
            _assistant("old " * 800, "a2"),
            _user("mid " * 200, "u3"),
            _assistant("mid " * 200, "a3"),
            _user("new " * 60, "u4"),
            _assistant("new " * 60, "a4"),
        ]
        plan = _plan(
            view,
            has_previous_summary=True,
            context_window=2_000,
            buffer_tokens=1_500,
            keep_recent_tokens=99_999,
        )

        # suffix from "u4" is ~120 (fits 494); "u3" would push it to ~520.
        assert plan.kept_from_entry_id == "u4"

    def test_system_prompt_tokens_reduce_keep_budget(self):
        view = [
            *_summary_pair(),
            _user("old " * 800, "u2"),
            _assistant("old " * 800, "a2"),
            _user("mid " * 200, "u3"),
            _assistant("mid " * 200, "a3"),
            _user("new " * 60, "u4"),
            _assistant("new " * 60, "a4"),
        ]
        without_system = _plan(
            view,
            has_previous_summary=True,
            context_window=2_000,
            buffer_tokens=1_500,
            keep_recent_tokens=99_999,
        )
        with_system = _plan(
            view,
            has_previous_summary=True,
            context_window=2_000,
            buffer_tokens=1_500,
            keep_recent_tokens=99_999,
            system_prompt="x" * 4000,
        )

        assert without_system.kept_from_entry_id == "u4"
        # est(system) ~= 1_000 tokens pushes the remainder term negative.
        assert with_system.kept_from_entry_id is None

    def test_include_continue_prompt_tightens_keep_budget(self):
        # usable = 1_000, reservation = 800 -> remainder term is 194 without the
        # continue prompt and 146 with it; the kept suffix is ~170 tokens.
        view = [
            _user("old question", "u0"),
            _assistant("old answer", "a0"),
            _user("x" * 640, "u1"),
            _assistant("y" * 40, "a1"),
        ]
        without_continue = _plan(
            view,
            context_window=1_000,
            buffer_tokens=800,
            keep_recent_tokens=99_999,
            include_continue_prompt=False,
        )
        with_continue = _plan(
            view,
            context_window=1_000,
            buffer_tokens=800,
            keep_recent_tokens=99_999,
            include_continue_prompt=True,
        )

        assert without_continue.kept_from_entry_id == "u1"
        assert with_continue.kept_from_entry_id is None

    def test_is_update_follows_has_previous_summary(self):
        view = [*_summary_pair(), _user("new question", "u2"), _assistant("new answer", "a2")]
        plan = _plan(view, has_previous_summary=True)
        assert plan.is_update is True
        assert plan.messages_to_summarize[0].content == SUMMARY_USER_PROMPT

    def test_max_tokens_uses_summary_max_tokens(self):
        view = [_user("old question", "u0"), _assistant("old answer", "a0")]
        plan = _plan(view, context_window=100_000, buffer_tokens=10_000)
        assert plan.max_tokens == summary_max_tokens(100_000, plan.input_tokens_estimate, 10_000)

    def test_max_tokens_none_when_budget_exhausted(self):
        view = [_user("a" * 400, "u0"), _assistant("b" * 400, "a0")]
        plan = _plan(view, context_window=300, buffer_tokens=10)
        assert plan.max_tokens is None

    def test_input_estimate_uses_full_view_calibration_scale(self):
        # The only usage lives in the kept suffix (after the cut); the summarized
        # prefix has none, so calibrating on it alone would fall back to 1.0.
        view = [
            _user("a" * 4000, "u0"),
            _assistant("b" * 4000, "a0"),
            _user("c" * 28, "u1"),
            _assistant("d", "a1", usage=Usage(input_tokens=50_000, output_tokens=100)),
        ]
        plan = _plan(view, keep_recent_tokens=20_000)

        assert plan.kept_from_entry_id == "u1"
        scale, _, u_idx = calibrate_token_scale([msg for _, msg in view], calibration_start=0)
        assert scale > 1.0
        assert u_idx == 3

        unscaled = estimate_request_input_tokens(
            plan.messages_to_summarize, SUMMARIZATION_PROMPT, calibration_start=0, scale=1.0
        )
        assert plan.input_tokens_estimate > unscaled

    def test_tool_exchange_stays_paired_at_user_boundary(self):
        view = [
            _user("old question " * 20, "u0"),
            _assistant("old answer " * 20, "a0"),
            *_tool_turn("inspect the files", "u1", "t1", "file body " * 40),
            _user("latest question", "u2"),
            _assistant("latest answer", "a2"),
        ]
        all_messages = [msg for _, msg in view]

        # Tight budget keeps only the last turn: the tool exchange is
        # summarized whole, call and result together.
        tight = _plan(view, keep_recent_tokens=50)
        assert tight.kept_from_entry_id == "u2"
        tight_kept = all_messages[len(tight.messages_to_summarize) :]
        assert isinstance(tight_kept[0], UserMessage)
        assert _tool_exchange_ids(tight.messages_to_summarize) == ({"t1"}, {"t1"})
        assert _tool_exchange_ids(tight_kept) == (set(), set())

        # Looser budget cuts at the tool turn's UserMessage instead, so the
        # exchange stays intact on the kept side.
        loose = _plan(view, keep_recent_tokens=150)
        assert loose.kept_from_entry_id == "u1"
        loose_kept = all_messages[len(loose.messages_to_summarize) :]
        assert isinstance(loose_kept[0], UserMessage)
        assert _tool_exchange_ids(loose.messages_to_summarize) == (set(), set())
        assert _tool_exchange_ids(loose_kept) == ({"t1"}, {"t1"})

    def test_oversized_turn_fallback_summarizes_tool_exchange_together(self):
        view = [
            _user("old question", "u0"),
            _assistant("old answer", "a0"),
            *_tool_turn("inspect the files", "u1", "t1", "file body"),
            _user("latest question", "u2"),
            _assistant("latest answer", "a2"),
        ]
        plan = _plan(view, keep_recent_tokens=0)

        assert plan.kept_from_entry_id is None
        assert plan.messages_to_summarize == [msg for _, msg in view]
        # Keep-nothing summarizes the whole view, so no ToolResultMessage is
        # left pointing at a summarized-away ToolCall.
        calls, results = _tool_exchange_ids(plan.messages_to_summarize)
        assert calls == results == {"t1"}
        assert any(isinstance(m, ToolResultMessage) for m in plan.messages_to_summarize)

    def test_tools_shrink_keep_budget(self):
        view = [
            _user("a" * 400, "uA"),
            _assistant("a" * 400, "aA"),
            _user("b" * 600, "uB"),
            _assistant("b" * 600, "aB"),
            _user("c" * 200, "uC"),
            _assistant("c" * 200, "aC"),
        ]
        small_tool = ToolDefinition(
            name="read", description="d" * 800, parameters={"type": "object"}
        )
        big_tool = ToolDefinition(
            name="read", description="d" * 2200, parameters={"type": "object"}
        )

        without_tools = _plan(
            view, context_window=2_000, buffer_tokens=1_500, keep_recent_tokens=99_999, tools=None
        )
        with_small_tool = _plan(
            view,
            context_window=2_000,
            buffer_tokens=1_500,
            keep_recent_tokens=99_999,
            tools=[small_tool],
        )
        with_big_tool = _plan(
            view,
            context_window=2_000,
            buffer_tokens=1_500,
            keep_recent_tokens=99_999,
            tools=[big_tool],
        )

        assert without_tools.kept_from_entry_id == "uB"
        assert with_small_tool.kept_from_entry_id == "uC"
        assert with_big_tool.kept_from_entry_id is None


# ---------------------------------------------------------------------------
# generate_summary strict completion
# ---------------------------------------------------------------------------


async def _invoke_summary(provider: _ScriptedProvider) -> str:
    return await generate_summary([UserMessage(content="hi")], provider)


async def _invoke_handoff(provider: _ScriptedProvider) -> str:
    return await generate_handoff_prompt(
        [UserMessage(content="hi")], provider, None, "ship phase 2"
    )


_INVOCATIONS = pytest.mark.parametrize(
    "invoke", [_invoke_summary, _invoke_handoff], ids=["summary", "handoff"]
)


@pytest.mark.asyncio
async def test_tracking_stream_never_autocloses_on_iteration():
    stream = _TrackingStream([TextPart(text="x"), _done(StopReason.STOP)])

    async for _part in stream:
        pass
    assert stream.aclose_calls == 0

    await stream.aclose()
    assert stream.aclose_calls == 1


@_INVOCATIONS
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason", [StopReason.LENGTH, StopReason.ERROR, StopReason.TOOL_USE, StopReason.INTERRUPTED]
)
async def test_strict_completion_rejects_non_stop(invoke, reason):
    provider = _ScriptedProvider()
    stream = _TrackingStream([TextPart(text="partial"), _done(reason)])
    provider.push(stream)

    with pytest.raises(RuntimeError, match="stop reason"):
        await invoke(provider)
    assert stream.aclose_calls == 1


@_INVOCATIONS
@pytest.mark.asyncio
async def test_strict_completion_rejects_stream_error(invoke):
    provider = _ScriptedProvider()
    stream = _TrackingStream([TextPart(text="x"), StreamError(error="boom")])
    provider.push(stream)

    with pytest.raises(RuntimeError, match="boom"):
        await invoke(provider)
    assert stream.aclose_calls == 1


@_INVOCATIONS
@pytest.mark.asyncio
async def test_strict_completion_rejects_missing_done(invoke):
    provider = _ScriptedProvider()
    stream = _TrackingStream([TextPart(text="text without done")])
    provider.push(stream)

    with pytest.raises(RuntimeError, match="stop reason"):
        await invoke(provider)
    assert stream.aclose_calls == 1


@_INVOCATIONS
@pytest.mark.asyncio
async def test_strict_completion_rejects_empty_output(invoke):
    provider = _ScriptedProvider()
    stream = _TrackingStream([_done(StopReason.STOP)])
    provider.push(stream)

    with pytest.raises(RuntimeError, match="empty"):
        await invoke(provider)
    assert stream.aclose_calls == 1


@_INVOCATIONS
@pytest.mark.asyncio
async def test_strict_completion_rejects_whitespace_output(invoke):
    provider = _ScriptedProvider()
    stream = _TrackingStream([TextPart(text="  \n\t  "), _done(StopReason.STOP)])
    provider.push(stream)

    with pytest.raises(RuntimeError, match="empty"):
        await invoke(provider)
    assert stream.aclose_calls == 1


@_INVOCATIONS
@pytest.mark.asyncio
async def test_strict_completion_mid_iteration_exception(invoke):
    provider = _ScriptedProvider()
    stream = _TrackingStream([TextPart(text="x"), _done(StopReason.STOP)], fail_at=1)
    provider.push(stream)

    with pytest.raises(RuntimeError, match="stream exploded"):
        await invoke(provider)
    assert stream.aclose_calls == 1


@_INVOCATIONS
@pytest.mark.asyncio
async def test_strict_completion_success_returns_stripped_text(invoke):
    provider = _ScriptedProvider()
    stream = _TrackingStream([TextPart(text="  answer  "), _done(StopReason.STOP)])
    provider.push(stream)

    assert await invoke(provider) == "answer"
    assert stream.aclose_calls == 1


# ---------------------------------------------------------------------------
# generate_summary prompt selection and max_tokens
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_generate_summary_uses_update_prompt_when_is_update():
    provider = _ScriptedProvider()
    provider.push(_TrackingStream([TextPart(text="merged"), _done(StopReason.STOP)]))

    await generate_summary([UserMessage(content="hi")], provider, is_update=True)

    assert provider.calls[0].messages[-1].content == UPDATE_SUMMARIZATION_PROMPT


@pytest.mark.asyncio
async def test_generate_summary_uses_default_prompt():
    provider = _ScriptedProvider()
    provider.push(_TrackingStream([TextPart(text="sum"), _done(StopReason.STOP)]))

    await generate_summary([UserMessage(content="hi")], provider)

    assert provider.calls[0].messages[-1].content == SUMMARIZATION_PROMPT


@pytest.mark.asyncio
async def test_generate_summary_passes_max_tokens():
    provider = _ScriptedProvider()
    provider.push(_TrackingStream([TextPart(text="sum"), _done(StopReason.STOP)]))

    await generate_summary([UserMessage(content="hi")], provider, max_tokens=4321)

    assert provider.calls[0].max_tokens == 4321
    assert provider.calls[0].tools is None
