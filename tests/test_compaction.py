import asyncio
import json
import tomllib
from collections.abc import AsyncIterator, Iterable
from importlib import resources
from types import SimpleNamespace
from typing import Any, cast

import pytest
from conftest import NonSelfClosingStream, non_self_closing_stream, scripted_stream
from pydantic import BaseModel, ValidationError

from kon import config as kon_config
from kon.config import CompactionConfig, Config
from kon.core.compaction import (
    FIXED_COMPACTION_OVERHEAD_TOKENS,
    SUMMARIZATION_PROMPT,
    UPDATE_SUMMARIZATION_PROMPT,
    RetentionPlan,
    calculate_request_budget,
    fit_output_tokens,
    generate_summary,
    is_overflow,
    prepare_compaction,
    retained_turn_budget,
    select_recent_context,
    summary_max_tokens,
    summary_output_cap,
)
from kon.core.token_estimation import (
    ContextCalibration,
    calibrate_context,
    estimate_history_tokens,
    estimate_text_tokens,
    estimate_tool_tokens,
)
from kon.core.types import (
    AssistantMessage,
    InstructionMessage,
    Message,
    StopReason,
    StreamDone,
    StreamError,
    StreamPart,
    TextContent,
    TextPart,
    ThinkingContent,
    ThinkPart,
    ToolCall,
    ToolCallDelta,
    ToolCallStart,
    ToolDefinition,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from kon.events import InterruptedEvent, TurnEndEvent
from kon.llm.base import BaseProvider
from kon.llm.models import get_model
from kon.llm.providers.mock import MockProvider
from kon.loop import Agent, AgentConfig
from kon.runtime import ConversationRuntime
from kon.session import (
    CompactedView,
    CompactionEntry,
    MessageEntry,
    RetentionBoundary,
    Session,
    SessionEntry,
    build_compacted_view,
)
from kon.tools import get_tool_definitions, get_tools
from kon.ui.commands import CommandsMixin


class _RecordingProvider(MockProvider):
    """Captures the max_tokens passed to stream() for compaction assertions."""

    def __init__(self, max_tokens: int) -> None:
        from kon.llm.base import ProviderConfig

        super().__init__(ProviderConfig(max_tokens=max_tokens), scenario="simple_text")
        self.stream_max_tokens: int | None = None

    async def stream(self, *args, max_tokens: int | None = None, **kwargs):  # type: ignore[override]
        self.stream_max_tokens = max_tokens
        return await super().stream(*args, max_tokens=max_tokens, **kwargs)


# ---------------------------------------------------------------------------
# is_overflow tests
# ---------------------------------------------------------------------------


class TestIsOverflow:
    def test_below_threshold(self):
        usage = Usage(input_tokens=100_000, output_tokens=5_000)
        assert not is_overflow(
            usage, context_window=200_000, max_output_tokens=16_000, buffer_tokens=20_000
        )

    def test_at_threshold(self):
        # usable = 200_000 - min(20_000, 16_000) = 200_000 - 16_000 = 184_000
        usage = Usage(input_tokens=180_000, output_tokens=4_000)
        assert is_overflow(
            usage, context_window=200_000, max_output_tokens=16_000, buffer_tokens=20_000
        )

    def test_above_threshold(self):
        usage = Usage(input_tokens=190_000, output_tokens=5_000)
        assert is_overflow(
            usage, context_window=200_000, max_output_tokens=16_000, buffer_tokens=20_000
        )

    def test_cache_tokens_counted(self):
        # total = 100k + 5k + 50k + 30k = 185k, usable = 184k -> overflow
        usage = Usage(
            input_tokens=100_000,
            output_tokens=5_000,
            cache_read_tokens=50_000,
            cache_write_tokens=30_000,
        )
        assert is_overflow(
            usage, context_window=200_000, max_output_tokens=16_000, buffer_tokens=20_000
        )

    def test_buffer_smaller_than_max_output(self):
        # reserved = min(10_000, 32_000) = 10_000, usable = 200_000 - 10_000 = 190_000
        usage = Usage(input_tokens=185_000, output_tokens=5_000)
        assert is_overflow(
            usage, context_window=200_000, max_output_tokens=32_000, buffer_tokens=10_000
        )

    def test_buffer_larger_than_max_output(self):
        # reserved = min(20_000, 8_000) = 8_000, usable = 128_000 - 8_000 = 120_000
        usage = Usage(input_tokens=115_000, output_tokens=5_000)
        assert is_overflow(
            usage, context_window=128_000, max_output_tokens=8_000, buffer_tokens=20_000
        )

    def test_zero_usage_no_overflow(self):
        usage = Usage()
        assert not is_overflow(
            usage, context_window=200_000, max_output_tokens=16_000, buffer_tokens=20_000
        )

    def test_exact_boundary(self):
        # usable = 200_000 - min(20_000, 16_000) = 184_000
        # exactly at boundary -> overflow
        usage = Usage(input_tokens=184_000)
        assert is_overflow(
            usage, context_window=200_000, max_output_tokens=16_000, buffer_tokens=20_000
        )

    def test_one_below_boundary(self):
        usage = Usage(input_tokens=183_999)
        assert not is_overflow(
            usage, context_window=200_000, max_output_tokens=16_000, buffer_tokens=20_000
        )


# ---------------------------------------------------------------------------
# retained_turn_budget tests
# ---------------------------------------------------------------------------


class TestRetainedTurnBudget:
    def _budget(
        self,
        *,
        context_window: int = 200_000,
        max_output_tokens: int = 16_384,
        provider_max_tokens: int | None = 16_384,
        buffer_tokens: int = 20_000,
        keep_recent_tokens: int = 10_000,
        overhead_tokens: int = 0,
    ) -> int:
        return retained_turn_budget(
            context_window=context_window,
            max_output_tokens=max_output_tokens,
            provider_max_tokens=provider_max_tokens,
            buffer_tokens=buffer_tokens,
            keep_recent_tokens=keep_recent_tokens,
            overhead_tokens=overhead_tokens,
        )

    @pytest.mark.parametrize(
        (
            "context_window",
            "max_output_tokens",
            "provider_max_tokens",
            "buffer_tokens",
            "keep_recent_tokens",
            "overhead_tokens",
            "expected",
        ),
        [
            # keep_recent_tokens is the smallest term
            # (usable = 183_616, window_cap = 55_084, remaining = 167_172)
            (200_000, 16_384, 16_384, 20_000, 10_000, 0, 10_000),
            (200_000, 16_384, 16_384, 20_000, 5_000, 0, 5_000),
            # floor(usable * 0.30) = 55_084 is the smallest term
            (200_000, 16_384, 16_384, 20_000, 100_000, 0, 55_084),
            # remaining = 7_172 is the smallest term
            (200_000, 16_384, 16_384, 20_000, 100_000, 160_000, 7_172),
            # exact 30% boundary: usable = 10_000 -> cap = 3_000 exactly
            (12_000, 2_000, None, 2_000, 5_000, 0, 3_000),
            (12_000, 2_000, None, 2_000, 3_001, 0, 3_000),
            (12_000, 2_000, None, 2_000, 2_999, 0, 2_999),
            # all three terms coincide at 3_000
            (12_000, 2_000, None, 2_000, 3_000, 4_940, 3_000),
            # non-divisible window: floor(10_003 * 0.30) = 3_000, not 3_001
            (12_003, 2_000, None, 2_000, 5_000, 0, 3_000),
            # 8k window fitted by fit_output_tokens: usable = 6_144 -> 1_843
            (8_192, 16_384, 16_384, 20_000, 5_000, 0, 1_843),
        ],
    )
    def test_returns_min_of_three_limiting_terms(
        self,
        context_window: int,
        max_output_tokens: int,
        provider_max_tokens: int | None,
        buffer_tokens: int,
        keep_recent_tokens: int,
        overhead_tokens: int,
        expected: int,
    ):
        assert (
            retained_turn_budget(
                context_window=context_window,
                max_output_tokens=max_output_tokens,
                provider_max_tokens=provider_max_tokens,
                buffer_tokens=buffer_tokens,
                keep_recent_tokens=keep_recent_tokens,
                overhead_tokens=overhead_tokens,
            )
            == expected
        )

    @pytest.mark.parametrize("keep_recent_tokens", [0, -1, -1_000])
    def test_non_positive_keep_recent_tokens_returns_zero(self, keep_recent_tokens: int):
        assert self._budget(keep_recent_tokens=keep_recent_tokens) == 0

    @pytest.mark.parametrize("overhead_tokens", [7_940, 7_941, 20_000])
    def test_oversized_overhead_returns_zero(self, overhead_tokens: int):
        # usable = 10_000, R = buffer_tokens = 2_000
        # -> remaining = 10_000 - overhead - 2_000 - 60
        assert (
            self._budget(
                context_window=12_000,
                max_output_tokens=2_000,
                provider_max_tokens=None,
                buffer_tokens=2_000,
                overhead_tokens=overhead_tokens,
            )
            == 0
        )

    def test_small_window_uses_fit_output_tokens(self):
        # fit_output_tokens(8_192, 16_384, 20_000) = 2_048 -> usable = 6_144,
        # window_cap = 1_843 limits before remaining = 4_036.
        assert fit_output_tokens(8_192, 16_384, 20_000) == 2_048
        assert summary_output_cap(8_192, 16_384, 20_000) == 2_048
        assert (
            self._budget(
                context_window=8_192,
                max_output_tokens=16_384,
                provider_max_tokens=16_384,
                buffer_tokens=20_000,
                keep_recent_tokens=5_000,
            )
            == 1_843
        )

    @pytest.mark.parametrize("overhead_tokens", [4_036, 4_037, 5_000])
    def test_small_window_with_exhausted_overhead_returns_zero(self, overhead_tokens: int):
        # remaining = 6_144 - overhead - 2_048 - 60
        assert (
            self._budget(
                context_window=8_192,
                max_output_tokens=16_384,
                provider_max_tokens=16_384,
                buffer_tokens=20_000,
                keep_recent_tokens=5_000,
                overhead_tokens=overhead_tokens,
            )
            == 0
        )

    @pytest.mark.parametrize("context_window", [1, 2, 3])
    @pytest.mark.parametrize("provider_max_tokens", [16_384, None])
    def test_tiny_windows_below_four_return_zero(
        self, context_window: int, provider_max_tokens: int | None
    ):
        assert (
            self._budget(
                context_window=context_window,
                provider_max_tokens=provider_max_tokens,
                keep_recent_tokens=1_000,
            )
            == 0
        )

    @pytest.mark.parametrize("context_window", [0, -1])
    def test_non_positive_context_window_returns_zero(self, context_window: int):
        assert self._budget(context_window=context_window, keep_recent_tokens=1_000) == 0

    @pytest.mark.parametrize("provider_max_tokens", [None, 0, -1])
    def test_unset_provider_max_tokens_falls_back_to_buffer_tokens(
        self, provider_max_tokens: int | None
    ):
        # R = buffer_tokens = 20_000 -> usable = 180_000,
        # window_cap = 54_000 is the smallest term.
        assert (
            self._budget(
                max_output_tokens=20_000,
                provider_max_tokens=provider_max_tokens,
                keep_recent_tokens=100_000,
            )
            == 54_000
        )

    def test_unset_provider_max_tokens_reserves_min_of_buffer_and_quarter_window(self):
        # context_window // 4 = 10_000 < buffer_tokens = 20_000
        # -> usable = 30_000, window_cap = 9_000 is the smallest term.
        assert (
            self._budget(
                context_window=40_000,
                max_output_tokens=20_000,
                provider_max_tokens=None,
                keep_recent_tokens=50_000,
            )
            == 9_000
        )

    def test_negative_overhead_tokens_is_clamped_to_zero(self):
        # usable = 15_000, R = buffer_tokens = 12_000 -> remaining = 2_940.
        assert (
            self._budget(
                context_window=20_000,
                max_output_tokens=12_000,
                provider_max_tokens=None,
                buffer_tokens=12_000,
                keep_recent_tokens=10_000,
                overhead_tokens=0,
            )
            == 2_940
        )
        # A negative overhead must not inflate remaining beyond the clamped value.
        assert (
            self._budget(
                context_window=20_000,
                max_output_tokens=12_000,
                provider_max_tokens=None,
                buffer_tokens=12_000,
                keep_recent_tokens=10_000,
                overhead_tokens=-500,
            )
            == 2_940
        )
        # A positive overhead does subtract: remaining = 2_840.
        assert (
            self._budget(
                context_window=20_000,
                max_output_tokens=12_000,
                provider_max_tokens=None,
                buffer_tokens=12_000,
                keep_recent_tokens=10_000,
                overhead_tokens=100,
            )
            == 2_840
        )

    @pytest.mark.parametrize(
        (
            "context_window",
            "max_output_tokens",
            "provider_max_tokens",
            "buffer_tokens",
            "keep_recent_tokens",
            "overhead_tokens",
        ),
        [
            (200_000, 16_384, 16_384, 20_000, 10_000, 0),
            (200_000, 16_384, 16_384, 20_000, 100_000, 160_000),
            (12_000, 2_000, None, 2_000, 5_000, 0),
            (12_003, 2_000, None, 2_000, 5_000, 4_940),
            (8_192, 16_384, 16_384, 20_000, 5_000, 0),
            (8_192, 16_384, 16_384, 20_000, 5_000, 4_000),
            (40_000, 20_000, None, 20_000, 50_000, 0),
            (20_000, 12_000, None, 12_000, 10_000, -500),
            (200_000, 20_000, 0, 20_000, 100_000, 0),
            (12_000, 2_000, None, 2_000, 5_000, 7_940),
        ],
    )
    def test_positive_budget_preserves_room_invariant(
        self,
        context_window: int,
        max_output_tokens: int,
        provider_max_tokens: int | None,
        buffer_tokens: int,
        keep_recent_tokens: int,
        overhead_tokens: int,
    ):
        budget = retained_turn_budget(
            context_window=context_window,
            max_output_tokens=max_output_tokens,
            provider_max_tokens=provider_max_tokens,
            buffer_tokens=buffer_tokens,
            keep_recent_tokens=keep_recent_tokens,
            overhead_tokens=overhead_tokens,
        )
        if budget <= 0:
            return
        output_reserve = summary_output_cap(
            context_window, provider_max_tokens, max(0, buffer_tokens)
        )
        usable = context_window - min(
            max(0, buffer_tokens), max(0, max_output_tokens), context_window // 4
        )
        assert (
            max(0, overhead_tokens) + output_reserve + FIXED_COMPACTION_OVERHEAD_TOKENS + budget
            <= usable
        )

    def test_fixed_overhead_matches_summary_pair_and_continuation_text(self):
        fixed_text_messages = [
            UserMessage(content="What did we do so far?"),
            UserMessage(
                content=(
                    "Continue if you have next steps, or stop and ask for clarification if you"
                    " are unsure how to proceed. If there is nothing to do don't add a large"
                    " preamble, just summarise everything so far in 2-3 lines and be done."
                )
            ),
        ]
        assert FIXED_COMPACTION_OVERHEAD_TOKENS == 60
        assert estimate_history_tokens(fixed_text_messages) == FIXED_COMPACTION_OVERHEAD_TOKENS

    def test_unequal_max_output_and_provider_max_tokens_match_is_overflow(self):
        # max_output_tokens (overflow limit) and provider_max_tokens (summary
        # output cap R) are independent: usable must follow is_overflow()'s
        # threshold rather than the smaller provider cap.
        context_window = 8_000
        buffer_tokens = 3_000
        max_output_tokens = 2_000
        provider_max_tokens = 1_000

        assert summary_output_cap(context_window, provider_max_tokens, buffer_tokens) == 1_000
        # is_overflow reserves min(3_000, 2_000, 8_000 // 4) = 2_000 -> usable = 6_000.
        assert not is_overflow(
            Usage(input_tokens=5_999), context_window, max_output_tokens, buffer_tokens
        )
        assert is_overflow(
            Usage(input_tokens=6_000), context_window, max_output_tokens, buffer_tokens
        )
        # usable = 6_000, R = 1_000
        # -> remaining = 6_000 - 4_000 - 1_000 - 60 = 940.
        assert (
            self._budget(
                context_window=context_window,
                max_output_tokens=max_output_tokens,
                provider_max_tokens=provider_max_tokens,
                buffer_tokens=buffer_tokens,
                keep_recent_tokens=5_000,
                overhead_tokens=4_000,
            )
            == 940
        )

    @pytest.mark.parametrize(
        ("max_output_tokens", "buffer_tokens"),
        [(2_000, -100_000), (-100_000, 2_000), (-100_000, -100_000)],
    )
    def test_negative_limits_are_clamped_to_zero(self, max_output_tokens: int, buffer_tokens: int):
        # Negative buffer_tokens / max_output_tokens must not inflate usable
        # beyond context_window or produce a negative output reserve R.
        budget = self._budget(
            context_window=10_000,
            max_output_tokens=max_output_tokens,
            provider_max_tokens=None,
            buffer_tokens=buffer_tokens,
            keep_recent_tokens=50_000,
            overhead_tokens=0,
        )
        # reserved = 0 -> usable = 10_000; window_cap = 3_000 is the bound.
        assert budget == 3_000
        assert budget <= 10_000

    def test_negative_buffer_tokens_does_not_produce_negative_output_reserve(self):
        # With provider_max_tokens unset, R falls back to the clamped
        # buffer_tokens (0), not the raw negative value.
        # usable = 10_000, R = 0 -> remaining = 10_000 - 7_000 - 0 - 60 = 2_940.
        assert (
            self._budget(
                context_window=10_000,
                max_output_tokens=2_000,
                provider_max_tokens=None,
                buffer_tokens=-100_000,
                keep_recent_tokens=50_000,
                overhead_tokens=7_000,
            )
            == 2_940
        )


# ---------------------------------------------------------------------------
# summary_max_tokens tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_generate_summary_raises_on_stream_error():
    provider = MockProvider(scenario="stream_error")

    with pytest.raises(RuntimeError, match="Something went wrong"):
        await generate_summary([UserMessage(content="Summarize this")], provider)


class TestSummaryMaxTokens:
    def test_clamps_to_remaining_budget(self):
        # window 196_608, conversation ~180_500 -> budget under default 16_384
        result = summary_max_tokens(196_608, 180_500, 16_384)
        assert result == 196_608 - 180_500 - 256

    def test_keeps_smaller_provider_default(self):
        # plenty of room, provider default is the smaller limit
        assert summary_max_tokens(200_000, 10_000, 4_096) == 4_096

    def test_returns_none_when_window_unknown(self):
        assert summary_max_tokens(None, 10_000, 16_384) is None

    def test_returns_none_when_window_exhausted(self):
        # conversation fills the window -> no room for a one-shot summary
        assert summary_max_tokens(196_608, 196_500, 16_384) is None

    def test_no_provider_default_uses_full_budget(self):
        assert summary_max_tokens(200_000, 10_000, None) == 200_000 - 10_000 - 256

    @pytest.mark.parametrize("provider_max_tokens", [0, -1])
    def test_non_positive_provider_cap_uses_full_budget(self, provider_max_tokens):
        assert summary_max_tokens(200_000, 10_000, provider_max_tokens) == 200_000 - 10_000 - 256


# ---------------------------------------------------------------------------
# Request budget unit tests
# ---------------------------------------------------------------------------


class TestSummaryOutputCap:
    def test_small_window_fits_provider_cap(self):
        # 8k window: fit_output_tokens caps 16_384 down to window // 4.
        assert summary_output_cap(8192, 16_384, 20_000) == 2048

    def test_large_window_keeps_provider_cap(self):
        assert summary_output_cap(200_000, 16_384, 20_000) == 16_384

    def test_unknown_window_returns_unfitted_provider_cap(self):
        assert summary_output_cap(None, 16_384, 20_000) == 16_384

    @pytest.mark.parametrize("provider_max_tokens", [None, 0, -1])
    def test_unset_provider_cap_falls_back_to_buffer_tokens(self, provider_max_tokens):
        assert summary_output_cap(200_000, provider_max_tokens, 20_000) == 20_000
        # Without a provider cap there is nothing to fit: buffer_tokens is R.
        assert summary_output_cap(8192, provider_max_tokens, 20_000) == 20_000


class TestCalculateRequestBudget:
    def _session_with_exchange(self) -> Session:
        session = Session.in_memory()
        session.append_message(UserMessage(content="question"))
        session.append_message(AssistantMessage(content=[TextContent(text="answer")]))
        return session

    def _budget(
        self,
        session: Session,
        instruction: str,
        *,
        context_window: int | None = None,
        provider_max_tokens: int | None = None,
        buffer_tokens: int = 20_000,
        selected_messages: list[Message] | None = None,
        system_prompt: str | None = None,
        tools: list[ToolDefinition] | None = None,
    ):
        return calculate_request_budget(
            active_entries=session.active_entries,
            view_messages=session.messages,
            instruction=instruction,
            context_window=context_window,
            provider_max_tokens=provider_max_tokens,
            buffer_tokens=buffer_tokens,
            selected_messages=selected_messages,
            system_prompt=system_prompt,
            tools=tools,
        )

    def test_unknown_window_returns_none_max_tokens(self):
        session = self._session_with_exchange()
        budget = self._budget(session, SUMMARIZATION_PROMPT, provider_max_tokens=16_384)
        assert budget.max_tokens is None
        assert budget.output_cap == 16_384
        assert budget.input_estimate > 0

    def test_exhausted_window_returns_none_max_tokens(self):
        session = self._session_with_exchange()
        probe = self._budget(session, SUMMARIZATION_PROMPT)
        # input_estimate + margin exactly fills the window -> no room left.
        exhausted = self._budget(
            session, SUMMARIZATION_PROMPT, context_window=probe.input_estimate + 256
        )
        assert exhausted.max_tokens is None
        # One token of room remains -> max_tokens is that single token.
        boundary = self._budget(
            session, SUMMARIZATION_PROMPT, context_window=probe.input_estimate + 257
        )
        assert boundary.max_tokens == 1

    def test_initial_and_update_instructions_change_input_estimate(self):
        session = self._session_with_exchange()
        initial = self._budget(session, SUMMARIZATION_PROMPT)
        update = self._budget(session, UPDATE_SUMMARIZATION_PROMPT)
        delta = estimate_text_tokens(UPDATE_SUMMARIZATION_PROMPT) - estimate_text_tokens(
            SUMMARIZATION_PROMPT
        )
        assert update.input_estimate - initial.input_estimate == delta
        # No system/tools/usage: raw heuristic view + exact instruction.
        assert initial.input_estimate == estimate_history_tokens(
            session.messages
        ) + estimate_text_tokens(SUMMARIZATION_PROMPT)
        # A tighter window exposes the larger instruction in max_tokens.
        window = initial.input_estimate + 256 + 5000
        tight_initial = self._budget(session, SUMMARIZATION_PROMPT, context_window=window)
        tight_update = self._budget(session, UPDATE_SUMMARIZATION_PROMPT, context_window=window)
        assert tight_initial.max_tokens == 5000
        assert tight_update.max_tokens == 5000 - delta

    def test_system_prompt_and_tools_are_budgeted(self):
        session = self._session_with_exchange()
        system_prompt = "system " * 500
        tools = [
            ToolDefinition(name="read", description="Read a file", parameters={"type": "object"})
        ]
        with_overhead = self._budget(session, "instr", system_prompt=system_prompt, tools=tools)
        without = self._budget(session, "instr")
        expected_overhead = estimate_text_tokens(system_prompt) + estimate_tool_tokens(tools)
        assert with_overhead.input_estimate - without.input_estimate == expected_overhead

    def test_unmeasured_messages_after_observation_are_charged_once(self):
        session = Session.in_memory()
        session.append_message(UserMessage(content="hi"))
        session.append_message(
            AssistantMessage(content=[TextContent(text="usable")], usage=Usage(input_tokens=100))
        )
        session.append_message(UserMessage(content="tail " * 10))
        budget = self._budget(session, "instr")
        # Measured prefix "hi"(1) + "usable"(2) = 3 -> scale 100/3.
        # Whole view 3 + "tail "*10(13) = 16 -> ceil(16 * 100 / 3) = 534.
        assert budget.input_estimate == 534 + estimate_text_tokens("instr")

    def test_selected_messages_subset_overrides_view_for_input_estimate(self):
        session = Session.in_memory()
        session.append_message(UserMessage(content="x" * 40))
        session.append_message(
            AssistantMessage(content=[TextContent(text="y" * 8)], usage=Usage(input_tokens=1000))
        )
        session.append_message(UserMessage(content="z" * 40))
        session.append_message(AssistantMessage(content=[TextContent(text="w" * 8)]))
        view = session.messages
        full = self._budget(session, "instr")
        subset = self._budget(session, "instr", selected_messages=view[:2])
        # Calibration still uses the full view/entries; only the charged
        # request payload shrinks to the selected prefix.
        # measured prefix "x"*40(10) + "y"*8(2) = 12, observed 1000 -> scale 1000/12.
        assert full.input_estimate == 2000 + estimate_text_tokens("instr")
        assert subset.input_estimate == 1000 + estimate_text_tokens("instr")

    def test_large_instruction_with_little_room_tightens_max_tokens(self):
        session = Session.in_memory()
        session.append_message(UserMessage(content="hi"))
        instruction = "x" * 4000  # 1_000 tokens
        probe = self._budget(session, instruction)
        window = probe.input_estimate + 256 + 100
        budget = self._budget(session, instruction, context_window=window)
        # The full instruction is inside input_estimate; the 256-token margin
        # stays reserved separately on top.
        assert budget.input_estimate == estimate_history_tokens(
            session.messages
        ) + estimate_text_tokens(instruction)
        assert budget.max_tokens == 100
        assert budget.max_tokens + budget.input_estimate + 256 == window


# ---------------------------------------------------------------------------
# generate_summary stream completion tests
# ---------------------------------------------------------------------------


class TestGenerateSummaryStreamCompletion:
    @pytest.mark.asyncio
    async def test_stop_completion_returns_concatenated_text(self, provider_returning_stream):
        stream = scripted_stream(
            ThinkPart(think="reasoning"),
            TextPart(text="Summary "),
            TextPart(text="text"),
            StreamDone(stop_reason=StopReason.STOP),
        )
        provider = provider_returning_stream(stream)

        result = await generate_summary([UserMessage(content="hi")], provider)

        assert result == "Summary text"
        assert stream.aclose_count == 1

    @pytest.mark.asyncio
    async def test_stop_completion_ignores_parts_after_done(self, provider_returning_stream):
        stream = scripted_stream(
            TextPart(text="done"), StreamDone(stop_reason=StopReason.STOP), TextPart(text="LATE")
        )
        provider = provider_returning_stream(stream)

        result = await generate_summary([UserMessage(content="hi")], provider)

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
        stream = scripted_stream(TextPart(text="partial summary"), StreamDone(stop_reason=reason))
        provider = provider_returning_stream(stream)

        with pytest.raises(RuntimeError, match=reason.value):
            await generate_summary([UserMessage(content="hi")], provider)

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
            await generate_summary([UserMessage(content="hi")], provider)

        assert stream.aclose_count == 1

    @pytest.mark.asyncio
    async def test_missing_stream_done_rejected(self, provider_returning_stream):
        stream = non_self_closing_stream(TextPart(text="partial summary"))
        provider = provider_returning_stream(stream)

        with pytest.raises(RuntimeError, match="stream ended without completion"):
            await generate_summary([UserMessage(content="hi")], provider)

        assert stream.aclose_count == 1

    @pytest.mark.asyncio
    async def test_stream_error_rejected(self, provider_returning_stream):
        stream = scripted_stream(TextPart(text="partial"), StreamError(error="provider blew up"))
        provider = provider_returning_stream(stream)

        with pytest.raises(RuntimeError, match="provider blew up"):
            await generate_summary([UserMessage(content="hi")], provider)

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
            await generate_summary([UserMessage(content="hi")], provider)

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

        task = asyncio.create_task(generate_summary([UserMessage(content="hi")], provider))
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert stream.aclose_count == 1


# ---------------------------------------------------------------------------
# aclose() failure masking tests
# ---------------------------------------------------------------------------


async def _raise_close_error() -> None:
    raise RuntimeError("aclose failed")


class TestAcloseFailureMasking:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("parts", "match"),
        [
            (
                (TextPart(text="partial"), StreamError(error="provider blew up")),
                "provider blew up",
            ),
            ((TextPart(text="partial"), StreamDone(stop_reason=StopReason.LENGTH)), "length"),
        ],
    )
    async def test_aclose_failure_does_not_mask_completion_error(
        self, provider_returning_stream, parts: tuple[StreamPart, ...], match: str
    ):
        stream = non_self_closing_stream(*parts)
        stream.set_close_callback(_raise_close_error)
        provider = provider_returning_stream(stream)

        with pytest.raises(RuntimeError, match=match):
            await generate_summary([UserMessage(content="hi")], provider)

        assert stream.aclose_count == 1

    @pytest.mark.asyncio
    async def test_aclose_failure_does_not_mask_cancellation(self, provider_returning_stream):
        started = asyncio.Event()

        async def _hang() -> AsyncIterator[StreamPart]:
            yield TextPart(text="partial")
            started.set()
            await asyncio.sleep(3600)

        stream = NonSelfClosingStream()
        stream.set_iterator(_hang())
        stream.set_close_callback(_raise_close_error)
        provider = provider_returning_stream(stream)

        task = asyncio.create_task(generate_summary([UserMessage(content="hi")], provider))
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert stream.aclose_count == 1

    @pytest.mark.asyncio
    async def test_aclose_failure_propagates_on_success(self, provider_returning_stream):
        stream = non_self_closing_stream(
            TextPart(text="summary"), StreamDone(stop_reason=StopReason.STOP)
        )
        stream.set_close_callback(_raise_close_error)
        provider = provider_returning_stream(stream)

        with pytest.raises(RuntimeError, match="aclose failed"):
            await generate_summary([UserMessage(content="hi")], provider)

        assert stream.aclose_count == 1


# ---------------------------------------------------------------------------
# Compaction caller integrity on generation failure
# ---------------------------------------------------------------------------


class TestCompactionFailurePreservesSession:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("scenario", ["default", "stream_error"])
    async def test_auto_compaction_aborted_without_mutating_session(self, scenario: str):
        session = Session.in_memory()
        session.append_message(UserMessage(content="hi"))
        session.append_message(
            AssistantMessage(
                content=[TextContent(text="usable")],
                usage=Usage(input_tokens=180_225, output_tokens=10),
            )
        )
        entries_before = list(session.entries)

        provider = MockProvider(scenario=scenario)
        agent = Agent(
            provider=provider,
            tools=[],
            session=session,
            system_prompt="system",
            config=AgentConfig(context_window=196_608, max_output_tokens=16_384),
        )

        events = [e async for e in agent._check_compaction(StopReason.STOP, "system", None)]

        assert [e.type for e in events] == ["compaction_start", "compaction_end"]
        end_event = events[-1]
        assert end_event.type == "compaction_end"
        assert end_event.aborted is True
        assert end_event.reason
        assert session.entries == entries_before
        assert not any(isinstance(e, CompactionEntry) for e in session.entries)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("scenario", ["default", "stream_error"])
    async def test_manual_compaction_raises_and_preserves_session(self, scenario: str):
        session = Session.in_memory()
        session.append_message(UserMessage(content="hi"))
        session.append_message(
            AssistantMessage(
                content=[TextContent(text="usable")],
                usage=Usage(input_tokens=100, output_tokens=50),
            )
        )
        entries_before = list(session.entries)

        provider = MockProvider(scenario=scenario)
        app = _TestCommandsApp(session=session, provider=provider, chat=None)

        with pytest.raises(RuntimeError, match="generation failed"):
            await app._runtime.compact_now()

        assert session.entries == entries_before
        assert not any(isinstance(e, CompactionEntry) for e in session.entries)

    @pytest.mark.asyncio
    async def test_iterative_auto_compaction_aborted_without_mutating_session(self, monkeypatch):
        session = Session.in_memory()
        session.append_message(UserMessage(content="old question"))
        session.append_message(
            AssistantMessage(
                content=[TextContent(text="old answer")],
                usage=Usage(input_tokens=100, output_tokens=10),
            )
        )
        session.append_compaction(summary="Summary 1", kept_from_entry_id=None, tokens_before=110)
        session.append_message(UserMessage(content="new question"))
        session.append_message(
            AssistantMessage(
                content=[TextContent(text="new answer")],
                usage=Usage(input_tokens=3000, output_tokens=10),
            )
        )
        entries_before = list(session.entries)

        provider = MockProvider()
        requests = []

        async def record_then_fail(messages, **kwargs):
            requests.append(messages)
            return scripted_stream(TextPart(text="partial"), StreamError(error="provider blew up"))

        monkeypatch.setattr(provider, "stream", record_then_fail)
        agent = Agent(
            provider=provider,
            tools=[],
            session=session,
            system_prompt="system",
            config=AgentConfig(context_window=2048),
        )

        events = [e async for e in agent._check_compaction(StopReason.STOP, "system", None)]

        assert [e.type for e in events] == ["compaction_start", "compaction_end"]
        end_event = events[-1]
        assert end_event.type == "compaction_end"
        assert end_event.aborted is True
        assert end_event.reason
        # The failed iterative attempt still selected the compacted view + update prompt.
        assert requests[-1][-1] == InstructionMessage(content=UPDATE_SUMMARIZATION_PROMPT)
        assert "old question" not in str(requests[-1])
        assert session.entries == entries_before
        compaction_entries = [e for e in session.entries if isinstance(e, CompactionEntry)]
        assert len(compaction_entries) == 1
        assert compaction_entries[0].summary == "Summary 1"
        view = session.messages
        assert view[0].content == "What did we do so far?"
        summary_message = view[1]
        assert isinstance(summary_message, AssistantMessage)
        summary_part = summary_message.content[0]
        assert isinstance(summary_part, TextContent)
        assert summary_part.text == "Summary 1"
        assert view[2].content == "new question"
        last_message = view[3]
        assert isinstance(last_message, AssistantMessage)
        last_part = last_message.content[0]
        assert isinstance(last_part, TextContent)
        assert last_part.text == "new answer"

    @pytest.mark.asyncio
    async def test_iterative_manual_compaction_raises_and_preserves_session(self, monkeypatch):
        session = Session.in_memory()
        session.append_message(UserMessage(content="old question"))
        session.append_message(
            AssistantMessage(
                content=[TextContent(text="old answer")],
                usage=Usage(input_tokens=100, output_tokens=50),
            )
        )
        session.append_compaction(summary="Summary 1", kept_from_entry_id=None, tokens_before=150)
        session.append_message(UserMessage(content="new question"))
        session.append_message(
            AssistantMessage(
                content=[TextContent(text="new answer")],
                usage=Usage(input_tokens=100, output_tokens=50),
            )
        )
        entries_before = list(session.entries)

        provider = MockProvider()
        requests = []

        async def record_then_fail(messages, **kwargs):
            requests.append(messages)
            return scripted_stream(TextPart(text="partial"), StreamError(error="provider blew up"))

        monkeypatch.setattr(provider, "stream", record_then_fail)
        app = _TestCommandsApp(session=session, provider=provider, chat=None)

        with pytest.raises(RuntimeError, match="provider blew up"):
            await app._runtime.compact_now()

        assert requests[-1][-1] == InstructionMessage(content=UPDATE_SUMMARIZATION_PROMPT)
        assert session.entries == entries_before
        compaction_entries = [e for e in session.entries if isinstance(e, CompactionEntry)]
        assert len(compaction_entries) == 1
        assert compaction_entries[0].summary == "Summary 1"


class TestCompactionRetryGuards:
    """Interrupt and provider-retirement guards on the tool-free retry path."""

    @staticmethod
    def _overflowing_session() -> Session:
        session = Session.in_memory()
        session.append_message(UserMessage(content="hi"))
        session.append_message(
            AssistantMessage(
                content=[TextContent(text="usable")],
                usage=Usage(input_tokens=180_225, output_tokens=10),
            )
        )
        return session

    @pytest.mark.asyncio
    async def test_auto_compaction_interrupt_during_first_stream_aborts(self, monkeypatch):
        session = self._overflowing_session()
        entries_before = list(session.entries)

        provider = MockProvider()
        calls = []
        tools_args = []
        streams = []
        cancel_event = asyncio.Event()

        async def _stream(messages, **kwargs):
            calls.append(messages)
            tools_args.append(kwargs.get("tools"))
            stream = NonSelfClosingStream()
            streams.append(stream)

            async def _parts():
                cancel_event.set()
                yield StreamDone(stop_reason=StopReason.TOOL_USE)

            stream.set_iterator(_parts())
            return stream

        monkeypatch.setattr(provider, "stream", _stream)
        agent = Agent(
            provider=provider,
            tools=get_tools(["read"]),
            session=session,
            system_prompt="system",
            config=AgentConfig(context_window=196_608, max_output_tokens=16_384),
        )

        events = [
            e async for e in agent._check_compaction(StopReason.STOP, "system", cancel_event)
        ]

        assert [e.type for e in events] == ["compaction_start", "compaction_end"]
        end_event = events[-1]
        assert end_event.type == "compaction_end"
        assert end_event.aborted is True
        assert "interrupted" in end_event.reason
        assert len(calls) == 1
        assert tools_args == [get_tool_definitions(get_tools(["read"]))]
        assert all(stream.aclose_count == 1 for stream in streams)
        assert session.entries == entries_before
        assert not any(isinstance(e, CompactionEntry) for e in session.entries)

    @pytest.mark.asyncio
    async def test_auto_compaction_interrupt_during_retry_aborts(self, monkeypatch):
        session = self._overflowing_session()
        entries_before = list(session.entries)

        provider = MockProvider()
        calls = []
        tools_args = []
        streams = []
        cancel_event = asyncio.Event()

        async def _stream(messages, **kwargs):
            calls.append(messages)
            tools_args.append(kwargs.get("tools"))
            stream = NonSelfClosingStream()
            streams.append(stream)

            async def _parts():
                if len(calls) == 1:
                    yield StreamDone(stop_reason=StopReason.TOOL_USE)
                else:
                    yield TextPart(text="summary text")
                    cancel_event.set()
                    yield StreamDone(stop_reason=StopReason.STOP)

            stream.set_iterator(_parts())
            return stream

        monkeypatch.setattr(provider, "stream", _stream)
        agent = Agent(
            provider=provider,
            tools=get_tools(["read"]),
            session=session,
            system_prompt="system",
            config=AgentConfig(context_window=196_608, max_output_tokens=16_384),
        )

        events = [
            e async for e in agent._check_compaction(StopReason.STOP, "system", cancel_event)
        ]

        assert [e.type for e in events] == ["compaction_start", "compaction_end"]
        end_event = events[-1]
        assert end_event.type == "compaction_end"
        assert end_event.aborted is True
        assert "interrupted" in end_event.reason
        assert len(calls) == 2
        assert tools_args[0] == get_tool_definitions(get_tools(["read"]))
        assert tools_args[1] is None
        assert all(stream.aclose_count == 1 for stream in streams)
        assert session.entries == entries_before
        assert not any(isinstance(e, CompactionEntry) for e in session.entries)

    @pytest.mark.asyncio
    async def test_manual_compaction_rejects_retry_on_retired_provider(self, monkeypatch):
        session = Session.in_memory()
        session.append_message(UserMessage(content="hi"))
        session.append_message(
            AssistantMessage(
                content=[TextContent(text="usable")],
                usage=Usage(input_tokens=100, output_tokens=50),
            )
        )
        entries_before = list(session.entries)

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
        app = _TestCommandsApp(session=session, provider=provider, chat=None)
        app._runtime.tools = get_tools(["read"])

        with pytest.raises(RuntimeError, match="provider retired before retry"):
            await app._runtime.compact_now()

        assert len(calls) == 1
        assert tools_args == [get_tool_definitions(get_tools(["read"]))]
        assert all(stream.aclose_count == 1 for stream in streams)
        assert session.entries == entries_before
        assert not any(isinstance(e, CompactionEntry) for e in session.entries)


class TestCompactionInterruptEndsRun:
    """Esc during the compaction retry ends the full agent run as interrupted."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("set_before_retry", "expected_calls"), [(False, 3), (True, 2)])
    async def test_interrupt_during_compaction_retry_ends_run_interrupted(
        self, monkeypatch, set_before_retry, expected_calls
    ):
        monkeypatch.setattr(kon_config.agent, "turn_cooldown_seconds", 0)
        session = Session.in_memory()
        cancel_event = asyncio.Event()
        calls: list[list[Message]] = []
        tools_args: list[Any] = []
        streams: list[NonSelfClosingStream] = []

        async def _stream(messages, **kwargs):
            calls.append(messages)
            tools_args.append(kwargs.get("tools"))
            call_index = len(calls)
            if call_index == 1:
                # Regular turn ends STOP with usage past the overflow threshold.
                # A self-closing scripted stream matches production turn reads.
                turn = scripted_stream(
                    TextPart(text="answer"), StreamDone(stop_reason=StopReason.STOP)
                )
                turn._usage = Usage(input_tokens=180_225, output_tokens=10)
                return turn

            stream = NonSelfClosingStream()
            streams.append(stream)

            async def _parts():
                if call_index == 2:
                    if set_before_retry:
                        cancel_event.set()
                    yield StreamDone(stop_reason=StopReason.TOOL_USE)
                else:
                    yield TextPart(text="summary text")
                    cancel_event.set()
                    yield StreamDone(stop_reason=StopReason.STOP)

            stream.set_iterator(_parts())
            return stream

        provider = MockProvider()
        monkeypatch.setattr(provider, "stream", _stream)
        agent = Agent(
            provider=provider,
            tools=get_tools(["read"]),
            session=session,
            system_prompt="system",
            config=AgentConfig(context_window=196_608, max_output_tokens=16_384),
        )

        events = [event async for event in agent.run("hi", cancel_event=cancel_event)]

        interrupted = [e for e in events if isinstance(e, InterruptedEvent)]
        assert len(interrupted) == 1
        end = events[-1]
        assert end.type == "agent_end"
        assert end.stop_reason == StopReason.INTERRUPTED
        outcomes = [e for e in events if e.type == "compaction_end"]
        assert len(outcomes) == 1
        assert outcomes[0].aborted is True
        assert len(calls) == expected_calls
        # The first summary attempt sent tools; the tool-free retry sent none.
        assert tools_args[1] == get_tool_definitions(get_tools(["read"]))
        if expected_calls == 3:
            assert tools_args[2] is None
        assert all(stream.aclose_count == 1 for stream in streams)
        # Only the initial user message and the turn's assistant message were
        # appended: no compaction entry and no synthetic continuation message.
        assert len(session.entries) == 2
        assert not any(isinstance(e, CompactionEntry) for e in session.entries)


class TestCompactionRetirementEndsRun:
    """Provider retirement during compaction retry keeps the run's stop reason."""

    @pytest.mark.asyncio
    async def test_retirement_during_compaction_retry_ends_run_stop(self, monkeypatch):
        monkeypatch.setattr(kon_config.agent, "turn_cooldown_seconds", 0)
        session = Session.in_memory()
        provider = MockProvider()
        calls: list[list[Message]] = []
        tools_args: list[Any] = []
        streams: list[NonSelfClosingStream] = []

        async def _stream(messages, **kwargs):
            calls.append(messages)
            tools_args.append(kwargs.get("tools"))
            call_index = len(calls)
            if call_index == 1:
                # Regular turn ends STOP with usage past the overflow threshold.
                # A self-closing scripted stream matches production turn reads.
                turn = scripted_stream(
                    TextPart(text="answer"), StreamDone(stop_reason=StopReason.STOP)
                )
                turn._usage = Usage(input_tokens=180_225, output_tokens=10)
                return turn

            stream = NonSelfClosingStream()
            streams.append(stream)

            async def _parts():
                await provider.aclose()
                yield StreamDone(stop_reason=StopReason.TOOL_USE)

            stream.set_iterator(_parts())
            return stream

        monkeypatch.setattr(provider, "stream", _stream)
        agent = Agent(
            provider=provider,
            tools=get_tools(["read"]),
            session=session,
            system_prompt="system",
            config=AgentConfig(context_window=196_608, max_output_tokens=16_384),
        )

        events = [event async for event in agent.run("hi")]

        assert len(calls) == 2
        assert tools_args[1] == get_tool_definitions(get_tools(["read"]))
        assert all(stream.aclose_count == 1 for stream in streams)
        assert not any(isinstance(e, InterruptedEvent) for e in events)
        outcomes = [e for e in events if e.type == "compaction_end"]
        assert len(outcomes) == 1
        assert outcomes[0].aborted is True
        end = events[-1]
        assert end.type == "agent_end"
        assert end.stop_reason == StopReason.STOP
        # Only the initial user message and the turn's assistant message were
        # appended: no compaction entry and no synthetic continuation message.
        assert len(session.entries) == 2
        assert not any(isinstance(e, CompactionEntry) for e in session.entries)


# ---------------------------------------------------------------------------
# session.messages compacted view tests
# ---------------------------------------------------------------------------


class TestSessionCompactedMessages:
    def test_no_compaction_returns_all_messages(self):
        session = Session.in_memory()
        session.append_message(UserMessage(content="Hello"))
        session.append_message(AssistantMessage(content=[TextContent(text="Hi")]))
        session.append_message(UserMessage(content="How are you?"))

        assert len(session.messages) == 3
        assert session.messages[0].role == "user"
        assert session.messages[1].role == "assistant"
        assert session.messages[2].role == "user"

    def test_compaction_filters_old_messages(self):
        session = Session.in_memory()

        # Old conversation
        session.append_message(UserMessage(content="Old question 1"))
        session.append_message(AssistantMessage(content=[TextContent(text="Old answer 1")]))
        session.append_message(UserMessage(content="Old question 2"))
        session.append_message(AssistantMessage(content=[TextContent(text="Old answer 2")]))

        # Compaction
        session.append_compaction(
            summary="User asked two questions and got answers.",
            kept_from_entry_id=None,
            tokens_before=50_000,
        )

        # New conversation after compaction
        session.append_message(UserMessage(content="New question"))
        session.append_message(AssistantMessage(content=[TextContent(text="New answer")]))

        messages = session.messages

        # Should be: synthetic user + synthetic assistant (summary) + new user + new assistant
        assert len(messages) == 4
        assert messages[0].role == "user"
        assert messages[0].content == "What did we do so far?"
        assert messages[1].role == "assistant"
        assistant = messages[1]
        assert isinstance(assistant, AssistantMessage)
        assert isinstance(assistant.content[0], TextContent)
        assert assistant.content[0].text == "User asked two questions and got answers."
        assert messages[2].role == "user"
        assert messages[2].content == "New question"
        assert messages[3].role == "assistant"

    def test_all_messages_returns_everything(self):
        session = Session.in_memory()

        session.append_message(UserMessage(content="Old question"))
        session.append_message(AssistantMessage(content=[TextContent(text="Old answer")]))

        session.append_compaction(summary="Summary", kept_from_entry_id=None, tokens_before=50_000)

        session.append_message(UserMessage(content="New question"))

        # all_messages ignores compaction, returns all MessageEntry messages
        assert len(session.all_messages) == 3
        assert session.all_messages[0].content == "Old question"
        assert session.all_messages[2].content == "New question"

    def test_compaction_with_no_messages_after(self):
        session = Session.in_memory()

        session.append_message(UserMessage(content="Question"))
        session.append_message(AssistantMessage(content=[TextContent(text="Answer")]))

        session.append_compaction(
            summary="Had a Q&A.", kept_from_entry_id=None, tokens_before=30_000
        )

        messages = session.messages

        # Only synthetic user + assistant summary, no messages after compaction
        assert len(messages) == 2
        assert messages[0].content == "What did we do so far?"
        assistant = messages[1]
        assert isinstance(assistant, AssistantMessage)
        content = assistant.content[0]
        assert isinstance(content, TextContent)
        assert content.text == "Had a Q&A."

    def test_multiple_compactions_uses_last(self):
        session = Session.in_memory()

        session.append_message(UserMessage(content="Q1"))
        session.append_message(AssistantMessage(content=[TextContent(text="A1")]))

        session.append_compaction(
            summary="First summary", kept_from_entry_id=None, tokens_before=30_000
        )

        session.append_message(UserMessage(content="Q2"))
        session.append_message(AssistantMessage(content=[TextContent(text="A2")]))

        session.append_compaction(
            summary="Second summary (includes first)",
            kept_from_entry_id=None,
            tokens_before=60_000,
        )

        session.append_message(UserMessage(content="Q3"))

        messages = session.messages

        # Should use second compaction's summary
        assert len(messages) == 3
        assert messages[0].content == "What did we do so far?"
        assistant = messages[1]
        assert isinstance(assistant, AssistantMessage)
        content = assistant.content[0]
        assert isinstance(content, TextContent)
        assert content.text == "Second summary (includes first)"
        assert messages[2].content == "Q3"

    def test_compaction_preserves_tool_results_after(self):
        session = Session.in_memory()

        session.append_message(UserMessage(content="Old"))
        session.append_message(AssistantMessage(content=[TextContent(text="Old answer")]))

        session.append_compaction(summary="Summary", kept_from_entry_id=None, tokens_before=40_000)

        # New turn with tool calls
        session.append_message(UserMessage(content="Read file.txt"))
        session.append_message(
            AssistantMessage(
                content=[ToolCall(id="t1", name="read", arguments={"path": "file.txt"})]
            )
        )
        session.append_message(
            ToolResultMessage(
                tool_call_id="t1", tool_name="read", content=[TextContent(text="file contents")]
            )
        )

        messages = session.messages

        # synthetic pair + user + assistant (tool call) + tool result
        assert len(messages) == 5
        assert messages[3].role == "assistant"
        assert messages[4].role == "tool_result"


# ---------------------------------------------------------------------------
# Session.compacted_view tests
# ---------------------------------------------------------------------------


class TestCompactedView:
    def test_no_compaction_returns_active_messages_unchanged(self):
        session = Session.in_memory()
        user_one = session.append_message(UserMessage(content="one"))
        assistant_one = session.append_message(
            AssistantMessage(content=[TextContent(text="answer one")])
        )
        user_two = session.append_message(UserMessage(content="two"))

        view = session.compacted_view

        assert isinstance(view, CompactedView)
        assert view.summary_messages == ()
        assert view.latest_compaction is None
        assert [entry.id for entry in view.message_entries] == [user_one, assistant_one, user_two]
        assert view.messages == session.messages
        assert view.messages == [
            UserMessage(content="one"),
            AssistantMessage(content=[TextContent(text="answer one")]),
            UserMessage(content="two"),
        ]
        assert session.all_messages == view.messages

    def test_retained_boundary_restores_turns_and_tool_pairs(self):
        session = Session.in_memory()
        session.append_message(UserMessage(content="old"))
        user = UserMessage(content="read file")
        user_id = session.append_message(user)
        call = AssistantMessage(
            content=[ToolCall(id="t1", name="read", arguments={"path": "file.txt"})],
            stop_reason=StopReason.TOOL_USE,
        )
        call_id = session.append_message(call)
        result = ToolResultMessage(
            tool_call_id="t1", tool_name="read", content=[TextContent(text="contents")]
        )
        result_id = session.append_message(result)
        compaction_id = session.append_compaction(
            summary="first summary", kept_from_entry_id=user_id, tokens_before=100
        )
        middle = UserMessage(content="middle")
        middle_id = session.append_message(middle)
        newer = UserMessage(content="newer")
        newer_id = session.append_message(newer)

        view = session.compacted_view

        summary_pair = (
            UserMessage(content="What did we do so far?"),
            AssistantMessage(
                content=[TextContent(text="first summary")], stop_reason=StopReason.STOP
            ),
        )
        assert view.summary_messages == summary_pair
        assert view.latest_compaction is not None
        assert view.latest_compaction.id == compaction_id
        assert view.boundary.effective_start_index == 1
        assert [entry.id for entry in view.message_entries] == [
            user_id,
            call_id,
            result_id,
            middle_id,
            newer_id,
        ]
        assert view.messages == [*summary_pair, user, call, result, middle, newer]
        assert session.messages == view.messages
        assert session.all_messages == [
            UserMessage(content="old"),
            user,
            call,
            result,
            middle,
            newer,
        ]

    def test_explicit_none_keeps_only_messages_after_compaction(self):
        session = Session.in_memory()
        old_id = session.append_message(UserMessage(content="old"))
        compaction_id = session.append_compaction(
            summary="reset", kept_from_entry_id=None, tokens_before=50
        )
        after_id = session.append_message(UserMessage(content="after"))

        view = session.compacted_view

        assert view.latest_compaction is not None
        assert view.latest_compaction.id == compaction_id
        assert [entry.id for entry in view.message_entries] == [after_id]
        assert old_id not in [entry.id for entry in view.message_entries]
        assert view.messages == [
            UserMessage(content="What did we do so far?"),
            AssistantMessage(content=[TextContent(text="reset")], stop_reason=StopReason.STOP),
            UserMessage(content="after"),
        ]
        assert session.all_messages == [UserMessage(content="old"), UserMessage(content="after")]

    def test_legacy_first_kept_entry_id_keeps_only_messages_after_compaction(self, tmp_path):
        path = tmp_path / "legacy.jsonl"
        timestamp = "2024-01-01T00:00:00+00:00"
        lines = [
            {
                "type": "header",
                "version": 1,
                "id": "s-legacy",
                "timestamp": timestamp,
                "cwd": "/test/project",
            },
            {
                "type": "message",
                "id": "msg-1",
                "parent_id": None,
                "timestamp": timestamp,
                "message": {"role": "user", "content": "before"},
            },
            {
                "type": "compaction",
                "id": "cmp-legacy",
                "parent_id": "msg-1",
                "timestamp": timestamp,
                "summary": "legacy summary",
                "first_kept_entry_id": "msg-1",
                "tokens_before": 10,
            },
            {
                "type": "message",
                "id": "msg-2",
                "parent_id": "cmp-legacy",
                "timestamp": timestamp,
                "message": {"role": "user", "content": "after"},
            },
        ]
        path.write_text("".join(json.dumps(line) + "\n" for line in lines))

        session = Session.load(path)
        view = session.compacted_view

        assert view.latest_compaction is not None
        assert view.latest_compaction.kept_from_entry_id is None
        assert [entry.id for entry in view.message_entries] == ["msg-2"]
        assert view.messages == [
            UserMessage(content="What did we do so far?"),
            AssistantMessage(
                content=[TextContent(text="legacy summary")], stop_reason=StopReason.STOP
            ),
            UserMessage(content="after"),
        ]
        assert session.all_messages == [
            UserMessage(content="before"),
            UserMessage(content="after"),
        ]

    def test_consecutive_compactions_match_in_memory_and_reloaded(self, tmp_path, monkeypatch):
        monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)
        session = Session.create("/test/project")

        session.append_message(UserMessage(content="one"))
        u2 = session.append_message(UserMessage(content="two"))
        session.append_compaction(summary="s1", kept_from_entry_id=u2, tokens_before=10)
        session.append_message(UserMessage(content="three"))
        # Reuses the same retained ID as the previous compaction.
        session.append_compaction(summary="s2", kept_from_entry_id=u2, tokens_before=10)
        u4 = session.append_message(UserMessage(content="four"))
        # Advances the retained boundary to a newer user message.
        session.append_compaction(summary="s3", kept_from_entry_id=u4, tokens_before=10)
        session.append_message(UserMessage(content="five"))
        # While reused retained IDs are still active, reload matches in-memory.
        assert session.session_file is not None
        session.ensure_persisted()
        reloaded = Session.load(session.session_file)
        assert reloaded.compacted_view == session.compacted_view
        assert reloaded.messages == session.messages
        # A keep-nothing compaction discards everything before it.
        session.append_compaction(summary="s4", kept_from_entry_id=None, tokens_before=10)
        u6 = session.append_message(UserMessage(content="six"))
        # Follows the prior keep-nothing boundary with a fresh valid ID.
        c5 = session.append_compaction(summary="s5", kept_from_entry_id=u6, tokens_before=10)
        u7 = session.append_message(UserMessage(content="seven"))

        assert session.session_file is not None
        session.ensure_persisted()
        loaded = Session.load(session.session_file)

        summary_pair = (
            UserMessage(content="What did we do so far?"),
            AssistantMessage(content=[TextContent(text="s5")], stop_reason=StopReason.STOP),
        )
        expected_messages = [
            *summary_pair,
            UserMessage(content="six"),
            UserMessage(content="seven"),
        ]
        expected_all = [
            UserMessage(content=text)
            for text in ("one", "two", "three", "four", "five", "six", "seven")
        ]
        for current in (session, loaded):
            view = current.compacted_view
            assert view.latest_compaction is not None
            assert view.latest_compaction.id == c5
            assert view.summary_messages == summary_pair
            assert [entry.id for entry in view.message_entries] == [u6, u7]
            assert view.messages == expected_messages
            assert current.all_messages == expected_all

        assert loaded.compacted_view == session.compacted_view
        assert loaded.messages == session.messages


# ---------------------------------------------------------------------------
# select_recent_context tests
# ---------------------------------------------------------------------------


def _selector_calibration(observed: int = 0, denominator: int = 0) -> ContextCalibration:
    """Uncalibrated (scale 1.0) unless observed/denominator widen the scale."""
    return ContextCalibration(
        observed_tokens=observed, denominator_tokens=denominator, view_tokens=0, overhead_tokens=0
    )


def _selector_boundary(*, compacted: bool) -> RetentionBoundary:
    if not compacted:
        return RetentionBoundary(
            latest_compaction=None, latest_compaction_index=None, effective_start_index=0
        )
    return RetentionBoundary(
        latest_compaction=CompactionEntry(
            id="cmp-1",
            parent_id=None,
            timestamp="t",
            summary="summary",
            kept_from_entry_id=None,
            tokens_before=1,
        ),
        latest_compaction_index=0,
        effective_start_index=0,
    )


def _selector_pair(summary: str = "summary") -> tuple[Message, ...]:
    return (
        UserMessage(content="What did we do so far?"),
        AssistantMessage(content=[TextContent(text=summary)], stop_reason=StopReason.STOP),
    )


_SELECTOR_BOUNDARY_DEFAULT = object()


def _selector_view(
    summary_messages: Any,
    message_entries: Any,
    *,
    compacted: bool,
    boundary: Any = _SELECTOR_BOUNDARY_DEFAULT,
) -> CompactedView:
    return CompactedView(
        summary_messages=summary_messages,
        message_entries=message_entries,
        boundary=(
            _selector_boundary(compacted=compacted)
            if boundary is _SELECTOR_BOUNDARY_DEFAULT
            else boundary
        ),
    )


def _selector_entry(entry_id: str, message: Message) -> MessageEntry:
    return MessageEntry(id=entry_id, parent_id=None, timestamp="t", message=message)


def _simple_view() -> CompactedView:
    return _selector_view(
        (),
        (
            _selector_entry("u1", UserMessage(content="question")),
            _selector_entry("a1", AssistantMessage(content=[TextContent(text="answer")])),
        ),
        compacted=False,
    )


def _calibration_with_estimate(value: Any) -> ContextCalibration:
    class _Cal(ContextCalibration):
        def estimate_messages(self, messages: Iterable[Message]) -> Any:
            return value

    return _Cal(observed_tokens=0, denominator_tokens=0, view_tokens=0, overhead_tokens=0)


def _invalid_view_cases() -> list[tuple[str, Any]]:
    pair = _selector_pair()
    user = UserMessage(content="question")
    assistant = AssistantMessage(content=[TextContent(text="answer")])
    return [
        ("non-view-string", "not a view"),
        ("non-view-none", None),
        (
            "non-view-namespace",
            SimpleNamespace(summary_messages=(), message_entries=(), boundary=None),
        ),
        ("summary-without-compaction", _selector_view((user,), (), compacted=False)),
        ("missing-summary-pair", _selector_view((), (), compacted=True)),
        (
            "single-summary-message",
            _selector_view((UserMessage(content="What did we do so far?"),), (), compacted=True),
        ),
        ("three-summary-messages", _selector_view((*pair, user), (), compacted=True)),
        ("summary-wrong-types", _selector_view((assistant, user), (), compacted=True)),
        ("summary-not-tuple", _selector_view(list(pair), (), compacted=True)),
        ("summary-non-message", _selector_view((user, "oops"), (), compacted=True)),
        ("entries-not-tuple", _selector_view((), [_selector_entry("u1", user)], compacted=False)),
        (
            "entries-non-message-entry",
            _selector_view((), (user, _selector_entry("a1", assistant)), compacted=False),
        ),
        (
            "entry-non-string-id",
            _selector_view(
                (),
                (
                    MessageEntry.model_construct(
                        id=123, parent_id=None, timestamp="t", message=user
                    ),
                ),
                compacted=False,
            ),
        ),
        (
            "entry-invalid-message",
            _selector_view(
                (),
                (
                    MessageEntry.model_construct(
                        id="e1", parent_id=None, timestamp="t", message="not a message"
                    ),
                ),
                compacted=False,
            ),
        ),
        ("bad-boundary-type", _selector_view((), (), compacted=False, boundary=SimpleNamespace())),
        (
            "bad-latest-compaction",
            _selector_view(
                pair,
                (),
                compacted=False,
                boundary=RetentionBoundary(
                    latest_compaction=cast(Any, "not a compaction"),
                    latest_compaction_index=None,
                    effective_start_index=0,
                ),
            ),
        ),
    ]


class TestSelectRecentContext:
    """Offline tests for the pure recent-context boundary selector (#52)."""

    @staticmethod
    def _calibration(observed: int = 0, denominator: int = 0) -> ContextCalibration:
        return _selector_calibration(observed, denominator)

    @staticmethod
    def _entry(entry_id: str, message: Message) -> MessageEntry:
        return _selector_entry(entry_id, message)

    @staticmethod
    def _view(
        entries: tuple[MessageEntry, ...] | list[MessageEntry],
        *,
        compacted: bool = False,
        summary: str = "summary",
    ) -> CompactedView:
        return CompactedView(
            summary_messages=_selector_pair(summary) if compacted else (),
            message_entries=tuple(entries),
            boundary=_selector_boundary(compacted=compacted),
        )

    @staticmethod
    def _index_of(entries: tuple[MessageEntry, ...], entry_id: str) -> int:
        return next(i for i, entry in enumerate(entries) if entry.id == entry_id)

    @staticmethod
    def _suffix_estimate(
        calibration: ContextCalibration, entries: tuple[MessageEntry, ...], index: int
    ) -> int:
        return calibration.estimate_messages(tuple(entry.message for entry in entries[index:]))

    @staticmethod
    def _assert_partition(plan: RetentionPlan, view: CompactedView) -> None:
        assert [*plan.summary_messages, *plan.retained_messages] == view.messages
        if plan.kept_from_entry_id is None:
            assert plan.retained_entries == ()
            assert plan.summary_messages == tuple(view.messages)
        else:
            assert plan.retained_entries
            assert plan.retained_entries[0].id == plan.kept_from_entry_id
            assert isinstance(plan.retained_entries[0].message, UserMessage)
            assert len(plan.summary_messages) > len(view.summary_messages)

    @staticmethod
    def _three_turn_session() -> tuple[Session, str, str]:
        session = Session.in_memory()
        session.append_message(UserMessage(content="first question"))
        session.append_message(AssistantMessage(content=[TextContent(text="first answer")]))
        u2 = session.append_message(UserMessage(content="second question"))
        session.append_message(AssistantMessage(content=[TextContent(text="second answer")]))
        u3 = session.append_message(UserMessage(content="third question"))
        session.append_message(AssistantMessage(content=[TextContent(text="third answer")]))
        return session, u2, u3

    # (a) exact fit, one token over, multiple candidates with scale > 1.0,
    #     and previously retained multi-turn views

    def test_exact_fit_selects_oldest_fitting_turn(self):
        session, u2, _ = self._three_turn_session()
        view = session.compacted_view
        cal = self._calibration()
        entries = view.message_entries
        cut = self._index_of(entries, u2)
        budget = self._suffix_estimate(cal, entries, cut)
        # The older turn's suffix must exceed the budget, or the cut moves back.
        assert self._suffix_estimate(cal, entries, 0) > budget

        plan = select_recent_context(view, cal, budget)

        assert isinstance(plan, RetentionPlan)
        assert isinstance(plan.summary_messages, tuple)
        assert isinstance(plan.retained_entries, tuple)
        assert plan.kept_from_entry_id == u2
        assert plan.retained_entries == entries[cut:]
        assert plan.retained_messages == tuple(entry.message for entry in entries[cut:])
        assert plan.summary_messages == tuple(view.messages[:cut])
        self._assert_partition(plan, view)

    def test_one_token_over_budget_moves_cut_to_newer_turn(self):
        session, u2, u3 = self._three_turn_session()
        view = session.compacted_view
        cal = self._calibration()
        entries = view.message_entries
        cut = self._index_of(entries, u2)
        budget = self._suffix_estimate(cal, entries, cut) - 1
        # The two-turn suffix no longer fits; the latest single turn still does.
        assert self._suffix_estimate(cal, entries, cut) == budget + 1
        assert self._suffix_estimate(cal, entries, self._index_of(entries, u3)) <= budget

        plan = select_recent_context(view, cal, budget)

        assert plan.kept_from_entry_id == u3
        assert plan.retained_entries == entries[self._index_of(entries, u3) :]
        assert plan.summary_messages == tuple(view.messages[: self._index_of(entries, u3)])
        self._assert_partition(plan, view)

    def test_multiple_candidates_oldest_fitting_with_scaled_calibration(self):
        session = Session.in_memory()
        u1 = session.append_message(UserMessage(content="a"))
        session.append_message(AssistantMessage(content=[TextContent(text="b")]))
        u2 = session.append_message(UserMessage(content="c"))
        session.append_message(AssistantMessage(content=[TextContent(text="d")]))
        session.append_message(UserMessage(content="e"))
        session.append_message(AssistantMessage(content=[TextContent(text="f")]))
        view = session.compacted_view
        # observed/denominator = 3/2 scales every estimate by 1.5 via a single
        # integer ceiling over the whole suffix (raw suffix estimates 6/4/2
        # become 9/6/3). Per-message rounding would give 8 for the middle
        # suffix and wrongly move the cut to the newest turn.
        cal = self._calibration(observed=3, denominator=2)
        entries = view.message_entries
        i1 = self._index_of(entries, u1)
        i2 = self._index_of(entries, u2)
        assert self._suffix_estimate(cal, entries, i1) == 9
        assert self._suffix_estimate(cal, entries, i2) == 6
        budget = 6

        plan = select_recent_context(view, cal, budget)

        assert plan.kept_from_entry_id == u2
        assert plan.retained_entries == entries[i2:]
        self._assert_partition(plan, view)

    def test_previously_retained_turns_boundaries(self):
        session = Session.in_memory()
        ua = session.append_message(UserMessage(content="ua question"))
        session.append_message(AssistantMessage(content=[TextContent(text="ua answer")]))
        ub = session.append_message(UserMessage(content="ub question"))
        session.append_message(AssistantMessage(content=[TextContent(text="ub answer")]))
        session.append_compaction(summary="prev summary", kept_from_entry_id=ua, tokens_before=10)
        session.append_message(UserMessage(content="uc question"))
        session.append_message(AssistantMessage(content=[TextContent(text="uc answer")]))
        session.append_message(UserMessage(content="ud question"))
        session.append_message(AssistantMessage(content=[TextContent(text="ud answer")]))

        view = session.compacted_view
        cal = self._calibration()
        entries = view.message_entries
        # The previous compaction retained the U_a..U_d real turns; U_a sits at
        # index 0 and the synthetic summary pair heads summary_messages.
        assert entries[0].id == ua
        assert self._index_of(entries, ub) == 2
        assert isinstance(entries[0].message, UserMessage)
        pair = _selector_pair("prev summary")
        assert view.summary_messages == pair

        # (i) Budget fits from the non-first previously retained U_b: U_a's turn
        # stays in the summary input next to the previous pair, exactly once.
        ib = self._index_of(entries, ub)
        budget_b = self._suffix_estimate(cal, entries, ib)
        assert self._suffix_estimate(cal, entries, 0) > budget_b
        plan = select_recent_context(view, cal, budget_b)
        assert plan.kept_from_entry_id == ub
        assert plan.summary_messages == (
            *pair,
            UserMessage(content="ua question"),
            AssistantMessage(content=[TextContent(text="ua answer")]),
        )
        assert plan.retained_entries == entries[ib:]
        self._assert_partition(plan, view)

        # (ii) Budget fits all the way back to U_a at index 0: all-turns-fit
        # returns no retention instead of re-summarizing the old pair alone.
        plan_all = select_recent_context(view, cal, self._suffix_estimate(cal, entries, 0))
        assert plan_all.kept_from_entry_id is None
        assert plan_all.retained_entries == ()
        assert plan_all.summary_messages == tuple(view.messages)
        self._assert_partition(plan_all, view)

    # (b) no-retention cases

    @pytest.mark.parametrize("keep_budget", [0, -1, -500])
    def test_non_positive_budget_returns_no_retention(self, keep_budget: int):
        session, _, _ = self._three_turn_session()
        view = session.compacted_view
        plan = select_recent_context(view, self._calibration(), keep_budget)
        assert plan.kept_from_entry_id is None
        assert plan.retained_entries == ()
        assert plan.retained_messages == ()
        assert plan.summary_messages == tuple(view.messages)

    def test_oversized_latest_turn_returns_no_retention(self):
        session, _, u3 = self._three_turn_session()
        view = session.compacted_view
        cal = self._calibration()
        entries = view.message_entries
        latest = self._index_of(entries, u3)
        budget = self._suffix_estimate(cal, entries, latest) - 1
        assert self._suffix_estimate(cal, entries, latest) > budget >= 0

        plan = select_recent_context(view, cal, budget)

        assert plan.kept_from_entry_id is None
        assert plan.retained_entries == ()
        assert plan.summary_messages == tuple(view.messages)
        self._assert_partition(plan, view)

    def test_no_user_message_boundary_returns_no_retention(self):
        # Previous summary pair plus only leading Assistant/ToolResult entries.
        session = Session.in_memory()
        session.append_message(UserMessage(content="old"))
        session.append_compaction(summary="reset", kept_from_entry_id=None, tokens_before=1)
        session.append_message(
            AssistantMessage(
                content=[ToolCall(id="t1", name="read", arguments={"path": "f"})],
                stop_reason=StopReason.TOOL_USE,
            )
        )
        session.append_message(
            ToolResultMessage(
                tool_call_id="t1", tool_name="read", content=[TextContent(text="done")]
            )
        )
        view = session.compacted_view
        assert view.summary_messages == _selector_pair("reset")
        assert all(not isinstance(entry.message, UserMessage) for entry in view.message_entries)

        plan = select_recent_context(view, self._calibration(), 10_000)

        assert plan.kept_from_entry_id is None
        assert plan.retained_entries == ()
        assert plan.summary_messages == tuple(view.messages)
        self._assert_partition(plan, view)

        # No summary pair and no UserMessage at all.
        plain = Session.in_memory()
        plain.append_message(AssistantMessage(content=[TextContent(text="mid answer")]))
        plain.append_message(
            ToolResultMessage(
                tool_call_id="t1", tool_name="read", content=[TextContent(text="done")]
            )
        )
        plain_view = plain.compacted_view
        plan_plain = select_recent_context(plain_view, self._calibration(), 10_000)
        assert plan_plain.kept_from_entry_id is None
        assert plan_plain.summary_messages == tuple(plain_view.messages)
        self._assert_partition(plan_plain, plain_view)

    def test_empty_message_entries_returns_no_retention(self):
        empty = Session.in_memory().compacted_view
        assert empty.message_entries == ()
        plan = select_recent_context(empty, self._calibration(), 100)
        assert plan.kept_from_entry_id is None
        assert plan.retained_entries == ()
        assert plan.summary_messages == ()

        session = Session.in_memory()
        session.append_message(UserMessage(content="old"))
        session.append_compaction(summary="reset", kept_from_entry_id=None, tokens_before=1)
        compacted_empty = session.compacted_view
        assert compacted_empty.message_entries == ()
        plan_compacted = select_recent_context(compacted_empty, self._calibration(), 100)
        assert plan_compacted.kept_from_entry_id is None
        assert plan_compacted.retained_entries == ()
        assert plan_compacted.summary_messages == tuple(compacted_empty.messages)
        self._assert_partition(plan_compacted, compacted_empty)

    # (c) leading non-UserMessage entries before the first UserMessage

    def test_leading_non_user_entries_cut_at_first_user_message(self):
        session = Session.in_memory()
        session.append_message(UserMessage(content="old"))
        session.append_compaction(summary="reset", kept_from_entry_id=None, tokens_before=1)
        session.append_message(
            AssistantMessage(
                content=[ToolCall(id="t1", name="read", arguments={"path": "f.txt"})],
                stop_reason=StopReason.TOOL_USE,
            )
        )
        session.append_message(
            ToolResultMessage(
                tool_call_id="t1", tool_name="read", content=[TextContent(text="contents")]
            )
        )
        u_next = session.append_message(UserMessage(content="next question"))
        session.append_message(AssistantMessage(content=[TextContent(text="next answer")]))

        view = session.compacted_view
        cal = self._calibration()
        entries = view.message_entries
        k = self._index_of(entries, u_next)
        assert k == 2
        assert not isinstance(entries[0].message, UserMessage)
        assert not isinstance(entries[1].message, UserMessage)
        budget = self._suffix_estimate(cal, entries, k)

        plan = select_recent_context(view, cal, budget)

        assert plan.kept_from_entry_id == u_next
        assert plan.summary_messages == (
            *_selector_pair("reset"),
            entries[0].message,
            entries[1].message,
        )
        assert plan.retained_entries == entries[k:]
        self._assert_partition(plan, view)

    def test_leading_non_user_entries_without_prior_summary(self):
        view = self._view(
            [
                self._entry("a1", AssistantMessage(content=[TextContent(text="mid answer")])),
                self._entry(
                    "r1",
                    ToolResultMessage(
                        tool_call_id="t1", tool_name="read", content=[TextContent(text="done")]
                    ),
                ),
                self._entry("u1", UserMessage(content="question")),
                self._entry("a2", AssistantMessage(content=[TextContent(text="reply")])),
            ],
            compacted=False,
        )
        cal = self._calibration()
        entries = view.message_entries
        budget = self._suffix_estimate(cal, entries, 2)

        plan = select_recent_context(view, cal, budget)

        assert plan.kept_from_entry_id == "u1"
        assert plan.summary_messages == tuple(view.messages[:2])
        assert plan.retained_entries == entries[2:]
        self._assert_partition(plan, view)

    # (d) all-turns-fit boundary

    def test_all_turns_fit_without_earlier_summary_returns_no_retention(self):
        session, _, _ = self._three_turn_session()
        view = session.compacted_view
        cal = self._calibration()
        assert view.summary_messages == ()
        budget = self._suffix_estimate(cal, view.message_entries, 0)

        plan = select_recent_context(view, cal, budget)

        assert plan.kept_from_entry_id is None
        assert plan.retained_entries == ()
        assert plan.summary_messages == tuple(view.messages)
        self._assert_partition(plan, view)

    def test_all_turns_fit_with_earlier_summary_returns_no_retention(self):
        session = Session.in_memory()
        session.append_message(UserMessage(content="old"))
        session.append_compaction(summary="reset", kept_from_entry_id=None, tokens_before=1)
        session.append_message(UserMessage(content="first"))
        session.append_message(AssistantMessage(content=[TextContent(text="one")]))
        session.append_message(UserMessage(content="second"))
        session.append_message(AssistantMessage(content=[TextContent(text="two")]))
        view = session.compacted_view
        cal = self._calibration()
        assert view.summary_messages == _selector_pair("reset")
        budget = self._suffix_estimate(cal, view.message_entries, 0)

        plan = select_recent_context(view, cal, budget)

        assert plan.kept_from_entry_id is None
        assert plan.retained_entries == ()
        assert plan.summary_messages == tuple(view.messages)
        self._assert_partition(plan, view)

    # (e) tool pairs and thinking blocks stay intact on their turn's side

    def test_tool_pairs_and_thinking_blocks_stay_intact(self):
        session = Session.in_memory()
        session.append_message(UserMessage(content="first"))
        session.append_message(AssistantMessage(content=[TextContent(text="first answer")]))
        thinking = ThinkingContent(thinking="deep reasoning " * 20, signature="sig-abc")
        u2 = session.append_message(UserMessage(content="second"))
        a2 = AssistantMessage(
            content=[
                thinking,
                TextContent(text="let me check"),
                ToolCall(id="t1", name="read", arguments={"path": "f.txt"}),
            ],
            stop_reason=StopReason.TOOL_USE,
        )
        session.append_message(a2)
        session.append_message(
            ToolResultMessage(
                tool_call_id="t1", tool_name="read", content=[TextContent(text="contents")]
            )
        )
        view = session.compacted_view
        cal = self._calibration()
        entries = view.message_entries
        i2 = self._index_of(entries, u2)
        budget = self._suffix_estimate(cal, entries, i2)

        plan = select_recent_context(view, cal, budget)

        assert plan.kept_from_entry_id == u2
        assert plan.retained_entries == entries[i2:]
        # The tool call, its result, and the signed thinking block are all on
        # the retained side of the cut, preserved verbatim.
        retained_assistant = plan.retained_messages[1]
        assert retained_assistant == a2
        think = next(
            block for block in retained_assistant.content if isinstance(block, ThinkingContent)
        )
        assert think.thinking == "deep reasoning " * 20
        assert think.signature == "sig-abc"
        assert any(isinstance(block, ToolCall) for block in retained_assistant.content)
        assert isinstance(plan.retained_messages[2], ToolResultMessage)
        assert plan.retained_messages[2].tool_call_id == "t1"
        assert plan.summary_messages == tuple(view.messages[:i2])
        self._assert_partition(plan, view)

        # Thinking text is charged inside the calibrated suffix estimate: one
        # token less than the exact fit leaves the latest turn oversized and,
        # with no newer UserMessage, yields no retention at all.
        tight = budget - 1
        assert self._suffix_estimate(cal, entries, i2) > tight >= 0
        tight_plan = select_recent_context(view, cal, tight)
        assert tight_plan.kept_from_entry_id is None
        assert tight_plan.retained_entries == ()
        self._assert_partition(tight_plan, view)

    def test_cut_orphaning_tool_result_raises_value_error(self):
        # Malformed history: the ToolCall precedes UserMessage("next") while
        # its ToolResultMessage follows it, so cutting at "next" would split
        # the pair and leave an orphan result in the retained suffix.
        view = self._view(
            [
                self._entry("u1", UserMessage(content="question")),
                self._entry(
                    "a1",
                    AssistantMessage(
                        content=[ToolCall(id="c1", name="read", arguments={"path": "f.txt"})],
                        stop_reason=StopReason.TOOL_USE,
                    ),
                ),
                self._entry("u2", UserMessage(content="next")),
                self._entry(
                    "r1",
                    ToolResultMessage(
                        tool_call_id="c1", tool_name="read", content=[TextContent(text="done")]
                    ),
                ),
            ],
            compacted=False,
        )
        cal = self._calibration()
        entries = view.message_entries
        budget = self._suffix_estimate(cal, entries, 2)
        assert self._suffix_estimate(cal, entries, 0) > budget

        with pytest.raises(ValueError, match="without a matching tool call"):
            select_recent_context(view, cal, budget)

    def test_tool_pair_before_cut_allows_retention(self):
        view = self._view(
            [
                self._entry("u1", UserMessage(content="question")),
                self._entry(
                    "a1",
                    AssistantMessage(
                        content=[ToolCall(id="c1", name="read", arguments={"path": "f.txt"})],
                        stop_reason=StopReason.TOOL_USE,
                    ),
                ),
                self._entry(
                    "r1",
                    ToolResultMessage(
                        tool_call_id="c1", tool_name="read", content=[TextContent(text="done")]
                    ),
                ),
                self._entry("u2", UserMessage(content="next")),
                self._entry("a2", AssistantMessage(content=[TextContent(text="answer")])),
            ],
            compacted=False,
        )
        cal = self._calibration()
        entries = view.message_entries
        budget = self._suffix_estimate(cal, entries, 3)
        assert self._suffix_estimate(cal, entries, 0) > budget

        plan = select_recent_context(view, cal, budget)

        assert plan.kept_from_entry_id == "u2"
        assert plan.retained_entries == entries[3:]
        assert plan.summary_messages == tuple(view.messages[:3])
        self._assert_partition(plan, view)

    # (f) invalid inputs raise ValueError before any plan is returned

    @pytest.mark.parametrize("keep_budget", [0, 10])
    @pytest.mark.parametrize(
        "bad_view", [pytest.param(view, id=name) for name, view in _invalid_view_cases()]
    )
    def test_invalid_view_raises_value_error(self, bad_view: Any, keep_budget: int):
        with pytest.raises(ValueError):
            select_recent_context(bad_view, _selector_calibration(), keep_budget)

    @pytest.mark.parametrize("keep_budget", [0, 10])
    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("observed_tokens", -1),
            ("denominator_tokens", -1),
            ("view_tokens", -1),
            ("overhead_tokens", -1),
            ("observed_tokens", True),
            ("denominator_tokens", 1.5),
            ("view_tokens", "10"),
            ("overhead_tokens", None),
        ],
    )
    def test_invalid_calibration_field_raises_value_error(
        self, field: str, value: Any, keep_budget: int
    ):
        calibration = _selector_calibration()
        object.__setattr__(calibration, field, value)
        with pytest.raises(ValueError):
            select_recent_context(_simple_view(), calibration, keep_budget)

    @pytest.mark.parametrize(
        "calibration",
        [
            pytest.param(None, id="none"),
            pytest.param("calibration", id="string"),
            pytest.param(42, id="int"),
            pytest.param(object(), id="object"),
            pytest.param(
                SimpleNamespace(
                    observed_tokens=0, denominator_tokens=0, view_tokens=0, overhead_tokens=0
                ),
                id="namespace",
            ),
        ],
    )
    def test_non_context_calibration_raises_value_error(self, calibration: Any):
        with pytest.raises(ValueError):
            select_recent_context(_simple_view(), calibration, 10)

    @pytest.mark.parametrize("bad_value", [-1, 1.5, "x", None, True])
    def test_invalid_suffix_estimate_raises_value_error(self, bad_value: Any):
        with pytest.raises(ValueError):
            select_recent_context(_simple_view(), _calibration_with_estimate(bad_value), 10)

    @pytest.mark.parametrize("keep_budget", [True, False, 1.5, "10", None, [10]])
    def test_non_int_keep_budget_raises_value_error(self, keep_budget: Any):
        with pytest.raises(ValueError):
            select_recent_context(_simple_view(), _selector_calibration(), keep_budget)

    def test_empty_cut_boundary_id_raises_value_error(self):
        view = self._view(
            [
                self._entry("u1", UserMessage(content="aaa")),
                self._entry("a1", AssistantMessage(content=[TextContent(text="bbb")])),
                self._entry("", UserMessage(content="ccc")),
                self._entry("a2", AssistantMessage(content=[TextContent(text="ddd")])),
            ],
            compacted=False,
        )
        cal = self._calibration()
        entries = view.message_entries
        budget = self._suffix_estimate(cal, entries, 2)
        assert self._suffix_estimate(cal, entries, 0) > budget

        with pytest.raises(ValueError):
            select_recent_context(view, cal, budget)

    def test_duplicate_cut_boundary_id_raises_value_error(self):
        view = self._view(
            [
                self._entry("dup", UserMessage(content="aaa")),
                self._entry("a1", AssistantMessage(content=[TextContent(text="bbb")])),
                self._entry("dup", UserMessage(content="ccc")),
                self._entry("a2", AssistantMessage(content=[TextContent(text="ddd")])),
            ],
            compacted=False,
        )
        cal = self._calibration()
        entries = view.message_entries
        budget = self._suffix_estimate(cal, entries, 2)
        assert self._suffix_estimate(cal, entries, 0) > budget

        with pytest.raises(ValueError):
            select_recent_context(view, cal, budget)

    def test_unrelated_duplicate_and_whitespace_ids_do_not_block(self):
        view = self._view(
            [
                self._entry("dup", UserMessage(content="old one")),
                self._entry("dup", AssistantMessage(content=[TextContent(text="old two")])),
                self._entry(" ", AssistantMessage(content=[TextContent(text="mid")])),
                self._entry("ub", UserMessage(content="new question")),
                self._entry("ab", AssistantMessage(content=[TextContent(text="new answer")])),
                self._entry("uc", UserMessage(content="newer question")),
                self._entry("ac", AssistantMessage(content=[TextContent(text="newer answer")])),
            ],
            compacted=False,
        )
        cal = self._calibration()
        entries = view.message_entries
        budget = self._suffix_estimate(cal, entries, 3)
        assert self._suffix_estimate(cal, entries, 0) > budget

        plan = select_recent_context(view, cal, budget)

        assert plan.kept_from_entry_id == "ub"
        assert plan.retained_entries == entries[3:]
        assert plan.summary_messages == tuple(view.messages[:3])
        self._assert_partition(plan, view)

    # (g) a keep-nothing view with historical invalid_references is accepted

    def test_view_with_invalid_references_is_accepted(self):
        session = Session.in_memory()
        session.append_message(UserMessage(content="old"))
        session.append_message(AssistantMessage(content=[TextContent(text="old answer")]))
        session.append_compaction(
            summary="reset", kept_from_entry_id="missing-id", tokens_before=10
        )
        session.append_message(UserMessage(content="first"))
        session.append_message(AssistantMessage(content=[TextContent(text="one")]))
        u2 = session.append_message(UserMessage(content="second"))
        session.append_message(AssistantMessage(content=[TextContent(text="two")]))

        view = build_compacted_view(session.active_entries)
        assert view.boundary.invalid_references

        cal = self._calibration()
        entries = view.message_entries
        budget = self._suffix_estimate(cal, entries, self._index_of(entries, u2))

        plan = select_recent_context(view, cal, budget)

        assert plan.kept_from_entry_id == u2
        assert plan.retained_entries == entries[self._index_of(entries, u2) :]
        self._assert_partition(plan, view)

    # (h) offline execution: no provider/persistence calls, inputs unchanged

    def test_selection_is_offline_and_does_not_mutate_inputs(self, monkeypatch):
        session, u2, _ = self._three_turn_session()
        view = session.compacted_view
        calibration = calibrate_context(session.active_entries, view.messages)
        entries = view.message_entries
        budget = self._suffix_estimate(calibration, entries, self._index_of(entries, u2))

        entries_snapshot = [entry.model_dump_json() for entry in view.message_entries]
        summary_snapshot = [message.model_dump_json() for message in view.summary_messages]
        messages_snapshot = [message.model_dump_json() for message in view.messages]

        def _forbidden(*args: Any, **kwargs: Any) -> None:
            raise AssertionError("provider or persistence call during select_recent_context")

        monkeypatch.setattr(Session, "_persist_entry", _forbidden)
        monkeypatch.setattr(Session, "ensure_persisted", _forbidden)
        monkeypatch.setattr(BaseProvider, "stream", _forbidden)
        monkeypatch.setattr("kon.core.compaction.generate_summary", _forbidden)

        plan = select_recent_context(view, calibration, budget)

        assert plan.kept_from_entry_id == u2
        assert [entry.model_dump_json() for entry in view.message_entries] == entries_snapshot
        assert [message.model_dump_json() for message in view.summary_messages] == summary_snapshot
        assert [message.model_dump_json() for message in view.messages] == messages_snapshot
        self._assert_partition(plan, view)

    def test_retained_turn_budget_output_drives_selection(self):
        session, u2, _ = self._three_turn_session()
        view = session.compacted_view
        cal = self._calibration()
        entries = view.message_entries
        keep_budget = self._suffix_estimate(cal, entries, self._index_of(entries, u2))
        budget = retained_turn_budget(
            context_window=200_000,
            max_output_tokens=16_384,
            provider_max_tokens=16_384,
            buffer_tokens=20_000,
            keep_recent_tokens=keep_budget,
        )
        assert budget == keep_budget

        plan = select_recent_context(view, cal, budget)

        assert plan.kept_from_entry_id == u2
        self._assert_partition(plan, view)


# ---------------------------------------------------------------------------
# Compaction entry persistence tests
# ---------------------------------------------------------------------------


class TestCompactionPersistence:
    def test_compaction_entry_round_trip(self, tmp_path, monkeypatch):
        monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)

        session = Session.create("/test/project")
        session.append_message(UserMessage(content="Hello"))
        session.append_message(AssistantMessage(content=[TextContent(text="Hi")]))

        session.append_compaction(
            summary="Test summary",
            kept_from_entry_id=None,
            tokens_before=42_000,
            details={"model": "test"},
        )

        # Need another assistant message after compaction for persistence
        session.append_message(UserMessage(content="Continue"))
        session.append_message(AssistantMessage(content=[TextContent(text="OK")]))

        session_file = session.session_file
        assert session_file is not None
        loaded = Session.load(session_file)

        compaction_entries = [e for e in loaded.entries if isinstance(e, CompactionEntry)]
        assert len(compaction_entries) == 1
        assert compaction_entries[0].summary == "Test summary"
        assert compaction_entries[0].tokens_before == 42_000
        assert compaction_entries[0].details == {"model": "test"}

    def test_loaded_session_messages_are_compacted(self, tmp_path, monkeypatch):
        monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)

        session = Session.create("/test/project")
        session.append_message(UserMessage(content="Old"))
        session.append_message(AssistantMessage(content=[TextContent(text="Old reply")]))

        session.append_compaction(
            summary="We discussed old stuff.", kept_from_entry_id=None, tokens_before=50_000
        )

        session.append_message(UserMessage(content="New"))
        session.append_message(AssistantMessage(content=[TextContent(text="New reply")]))

        session_file = session.session_file
        assert session_file is not None
        loaded = Session.load(session_file)

        # messages should be compacted view
        messages = loaded.messages
        assert len(messages) == 4
        assert messages[0].content == "What did we do so far?"
        assistant = messages[1]
        assert isinstance(assistant, AssistantMessage)
        content = assistant.content[0]
        assert isinstance(content, TextContent)
        assert content.text == "We discussed old stuff."
        assert messages[2].content == "New"

        # all_messages should have everything
        assert len(loaded.all_messages) == 4
        assert loaded.all_messages[0].content == "Old"


# ---------------------------------------------------------------------------
# Regression tests for usage-less latest assistant messages
# ---------------------------------------------------------------------------


class _TestCommandsApp(CommandsMixin):
    def __init__(
        self, session: Session, provider: MockProvider, chat, system_prompt: str = "test"
    ) -> None:
        self._session = session
        self._provider = provider
        self._agent = SimpleNamespace(
            system_prompt=system_prompt, config=AgentConfig(context_window=200_000)
        )
        self._is_running = False
        self._chat = chat
        self._runtime = ConversationRuntime(
            cwd=str(session.cwd),
            model="mock-model",
            model_provider="mock",
            api_key=None,
            base_url=None,
            thinking_level="high",
            tools=[],
        )
        self._runtime.provider = self._provider
        self._runtime.session = self._session
        self._runtime.agent = self._agent  # ty: ignore[invalid-assignment]

    def query_one(self, selector: str, cls):
        assert selector == "#chat-log"
        return self._chat

    def _sync_runtime_state(self) -> None:
        self._provider = self._runtime.provider
        self._session = self._runtime.session
        self._agent = self._runtime.agent


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["pause", "continue"])
@pytest.mark.parametrize("first_automatic", [True, False])
@pytest.mark.parametrize("alternate", [True, False])
async def test_iterative_compaction_requests(
    monkeypatch, fake_chat, mode, first_automatic, alternate
):
    monkeypatch.setattr(kon_config.compaction, "on_overflow", mode)
    monkeypatch.setattr(kon_config.compaction, "keep_recent_tokens", 0)
    session = Session.in_memory()
    provider = MockProvider()
    requests = []

    async def record(messages, **kwargs):
        requests.append(messages)
        return scripted_stream(
            TextPart(text=f"summary {len(requests)}"), StreamDone(stop_reason=StopReason.STOP)
        )

    monkeypatch.setattr(provider, "stream", record)
    app = _TestCommandsApp(session=session, provider=provider, chat=fake_chat)
    agent = Agent(
        provider=provider,
        tools=[],
        session=session,
        system_prompt="test",
        config=AgentConfig(context_window=2048),
    )
    history = []
    expected = []
    automatic = first_automatic
    first_leaf = None
    first_user = first_reply = None
    for step in range(1, 4):
        user = UserMessage(content=f"raw question {step}")
        reply = AssistantMessage(
            content=[TextContent(text=f"raw reply {step}")], usage=Usage(input_tokens=3000)
        )
        session.append_message(user)
        session.append_message(reply)
        history.extend([user, reply])
        leaf = session.leaf_id
        if step == 1:
            first_leaf = leaf
            first_user, first_reply = user, reply
        if automatic:
            events = [e async for e in agent._check_compaction(StopReason.STOP, "test", None)]
            assert events[-1].type == "compaction_end" and not events[-1].aborted
        else:
            await app._do_compact()
            assert fake_chat.errors == []

        prompt = SUMMARIZATION_PROMPT if step == 1 else UPDATE_SUMMARIZATION_PROMPT
        assert requests[-1] == [*expected, user, reply, InstructionMessage(content=prompt)]
        request_repr = str(requests[-1])
        for earlier in range(1, step):
            assert f"raw question {earlier}" not in request_repr
            assert f"raw reply {earlier}" not in request_repr
        for superseded in range(1, step - 1):
            assert f"summary {superseded}" not in request_repr
        entry = next(e for e in reversed(session.active_entries) if isinstance(e, CompactionEntry))
        assert entry.kept_from_entry_id is None
        expected = [
            UserMessage(content="What did we do so far?"),
            AssistantMessage(
                content=[TextContent(text=f"summary {step}")], stop_reason=StopReason.STOP
            ),
        ]
        if automatic and mode == "continue":
            continuation = session.messages[-1]
            assert isinstance(continuation, UserMessage)
            assert isinstance(continuation.content, str)
            assert "Continue if you have next steps" in continuation.content
            expected.append(continuation)
            history.append(continuation)
        assert session.messages == expected
        assert session.all_messages == history
        automatic = not automatic if alternate else first_automatic

    # A sibling branch without compactions starts with the initial prompt again,
    # even when a real user message repeats the synthetic summary question.
    session.move_to(None)
    question = UserMessage(content="What did we do so far?")
    session.append_message(question)
    await app._do_compact()
    assert requests[-1] == [question, InstructionMessage(content=SUMMARIZATION_PROMPT)]

    # Navigating back to an ancestor before the first compaction also uses the
    # initial prompt with that branch's raw messages.
    assert first_leaf is not None and first_user is not None and first_reply is not None
    session.move_to(first_leaf)
    await app._do_compact()
    assert fake_chat.errors == []
    assert requests[-1] == [
        first_user,
        first_reply,
        InstructionMessage(content=SUMMARIZATION_PROMPT),
    ]


# ---------------------------------------------------------------------------
# Request budget wiring tests (automatic and manual compaction)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("automatic", [True, False])
@pytest.mark.parametrize("update", [True, False])
async def test_summary_request_budget_uses_calibrated_input(
    monkeypatch, fake_chat, automatic, update
):
    session = Session.in_memory()
    if update:
        session.append_message(UserMessage(content="discarded"))
        session.append_compaction(
            summary="previous summary", kept_from_entry_id=None, tokens_before=50
        )
    session.append_message(UserMessage(content="question"))
    reply = AssistantMessage(content=[TextContent(text="reply")])
    session.append_message(reply)
    # A large unmeasured tail keeps the tools-vs-no-tools budgets distinct.
    session.append_message(UserMessage(content="t" * 12_000))

    system = "s" * 80_000
    tools = get_tools(["read", "edit", "write", "bash", "grep", "find", "web_search", "web_fetch"])
    tool_defs = get_tool_definitions(tools)

    # Snapshot the exact view and entries the budget is computed from.
    view = session.messages
    entries = list(session.active_entries)

    # Observed usage equal to the measured denominator keeps the calibration
    # scale at exactly 1 so expectations stay deterministic.
    reply.usage = Usage(input_tokens=1)  # placeholder so calibration finds it
    calibration = calibrate_context(entries, view, system_prompt=system, tools=tool_defs)
    reply.usage = Usage(input_tokens=calibration.denominator_tokens)
    observed = calibration.denominator_tokens

    prompt = UPDATE_SUMMARIZATION_PROMPT if update else SUMMARIZATION_PROMPT
    buffer_tokens = kon_config.compaction.buffer_tokens
    probe = calculate_request_budget(
        active_entries=entries,
        view_messages=view,
        instruction=prompt,
        context_window=None,
        provider_max_tokens=None,
        buffer_tokens=buffer_tokens,
        system_prompt=system,
        tools=tool_defs,
    )
    remaining = 2_000
    window = probe.input_estimate + 256 + remaining

    provider = MockProvider()
    requests = []

    async def record(messages, **kwargs):
        requests.append((messages, kwargs))
        return scripted_stream(TextPart(text="summary"), StreamDone(stop_reason=StopReason.STOP))

    monkeypatch.setattr(provider, "stream", record)

    expected = calculate_request_budget(
        active_entries=entries,
        view_messages=view,
        instruction=prompt,
        context_window=window,
        provider_max_tokens=provider.config.max_tokens,
        buffer_tokens=buffer_tokens,
        system_prompt=system,
        tools=tool_defs,
    )
    assert expected.max_tokens == remaining
    # Active tools are budgeted into the calibration denominator/overhead and
    # sent on the first summary request; only the permitted tool-free retry
    # drops them. Omitting them from budgeting would inflate the calibration
    # scale on the unmeasured tail and tighten max_tokens, so the recorded
    # value discriminates the wiring.
    no_tools = calculate_request_budget(
        active_entries=entries,
        view_messages=view,
        instruction=prompt,
        context_window=window,
        provider_max_tokens=provider.config.max_tokens,
        buffer_tokens=buffer_tokens,
        system_prompt=system,
        tools=None,
    )
    assert no_tools.input_estimate > expected.input_estimate
    assert no_tools.max_tokens != expected.max_tokens

    if automatic:
        agent = Agent(
            provider=provider,
            tools=tools,
            session=session,
            system_prompt=system,
            config=AgentConfig(context_window=window),
        )
        events = [e async for e in agent._check_compaction(StopReason.STOP, system, None)]
        assert [e.type for e in events] == ["compaction_start", "compaction_end"]
        end_event = events[-1]
        assert end_event.type == "compaction_end"
        assert not end_event.aborted
        assert end_event.tokens_before == observed
    else:
        app = _TestCommandsApp(
            session=session, provider=provider, chat=fake_chat, system_prompt=system
        )
        app._runtime.tools = tools
        assert app._runtime.agent is not None
        app._runtime.agent.config.context_window = window
        result = await app._runtime.compact_now()
        assert result.tokens_before == observed

    assert len(requests) == 1
    messages, kwargs = requests[0]
    assert messages[:-1] == view
    assert messages[-1] == InstructionMessage(content=prompt)
    assert kwargs["system_prompt"] == system
    assert kwargs["tools"] == tool_defs
    assert kwargs["max_tokens"] == expected.max_tokens == remaining
    # tokens_before reports observed usage; max_tokens uses input_estimate.
    assert observed != expected.input_estimate


@pytest.mark.asyncio
async def test_manual_compaction_after_switch_model_uses_new_catalog_window(monkeypatch, tmp_path):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)
    rt = ConversationRuntime(
        cwd=str(tmp_path),
        model="deepseek-flash",
        model_provider="deepseek",
        api_key="test-key",
        base_url="http://localhost:1/v1",
        thinking_level="none",
        tools=[],
        context_window=None,
    )
    rt.initialize()
    assert rt.agent is not None and rt.session is not None and rt.provider is not None
    # prepare_for_run pins the agent config to the old model's catalog window;
    # switch_model deliberately does not update it.
    rt.prepare_for_run()
    assert rt.agent.config.context_window == 1_000_000

    # A large unmeasured prompt leaves the new model's smaller window binding.
    rt.session.append_message(UserMessage(content="x" * 1_444_000))
    target = get_model("gpt-5.6-sol", "openai-codex")
    assert target is not None and target.context_window is not None
    rt.switch_model(target)
    assert rt.model == "gpt-5.6-sol"
    assert rt.agent.config.context_window == 1_000_000  # stale on purpose

    view = rt.session.messages
    entries = list(rt.session.active_entries)
    expected = calculate_request_budget(
        active_entries=entries,
        view_messages=view,
        instruction=SUMMARIZATION_PROMPT,
        context_window=target.context_window,
        provider_max_tokens=rt.provider.config.max_tokens,
        buffer_tokens=kon_config.compaction.buffer_tokens,
        system_prompt=rt.agent.system_prompt,
        tools=None,
    )
    stale_window = calculate_request_budget(
        active_entries=entries,
        view_messages=view,
        instruction=SUMMARIZATION_PROMPT,
        context_window=1_000_000,
        provider_max_tokens=rt.provider.config.max_tokens,
        buffer_tokens=kon_config.compaction.buffer_tokens,
        system_prompt=rt.agent.system_prompt,
        tools=None,
    )
    # The test only discriminates if the two windows give different budgets.
    assert expected.max_tokens != stale_window.max_tokens

    requests = []

    async def record(messages, **kwargs):
        requests.append((messages, kwargs))
        return scripted_stream(TextPart(text="summary"), StreamDone(stop_reason=StopReason.STOP))

    monkeypatch.setattr(rt.provider, "stream", record)
    result = await rt.compact_now()

    assert result.tokens_before == 0
    assert len(requests) == 1
    _, kwargs = requests[0]
    assert kwargs["max_tokens"] == expected.max_tokens
    assert expected.max_tokens is not None and expected.max_tokens < 16_384
    assert kwargs["tools"] is None


@pytest.mark.asyncio
async def test_manual_compaction_after_switch_to_windowless_model_uses_default_window(
    monkeypatch, tmp_path
):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)
    rt = ConversationRuntime(
        cwd=str(tmp_path),
        model="deepseek-flash",
        model_provider="deepseek",
        api_key="test-key",
        base_url="http://localhost:1/v1",
        thinking_level="none",
        tools=[],
        context_window=None,
    )
    rt.initialize()
    assert rt.agent is not None and rt.session is not None and rt.provider is not None
    rt.prepare_for_run()
    assert rt.agent.config.context_window == 1_000_000

    # Sized so the default window leaves a small positive cap while the stale
    # 1M window would allow the full fitted provider cap instead.
    rt.session.append_message(UserMessage(content="x" * 760_000))
    target = get_model("gpt-5.5", "openai-codex")
    assert target is not None and target.context_window is None
    rt.switch_model(target)
    assert rt.model == "gpt-5.5"
    assert rt.agent.config.context_window == 1_000_000  # stale on purpose

    view = rt.session.messages
    entries = list(rt.session.active_entries)
    expected = calculate_request_budget(
        active_entries=entries,
        view_messages=view,
        instruction=SUMMARIZATION_PROMPT,
        context_window=kon_config.agent.default_context_window,
        provider_max_tokens=rt.provider.config.max_tokens,
        buffer_tokens=kon_config.compaction.buffer_tokens,
        system_prompt=rt.agent.system_prompt,
        tools=None,
    )
    stale_window = calculate_request_budget(
        active_entries=entries,
        view_messages=view,
        instruction=SUMMARIZATION_PROMPT,
        context_window=1_000_000,
        provider_max_tokens=rt.provider.config.max_tokens,
        buffer_tokens=kon_config.compaction.buffer_tokens,
        system_prompt=rt.agent.system_prompt,
        tools=None,
    )
    # The test only discriminates if the two windows give different budgets.
    assert expected.max_tokens is not None
    assert expected.max_tokens != stale_window.max_tokens

    requests = []

    async def record(messages, **kwargs):
        requests.append((messages, kwargs))
        return scripted_stream(TextPart(text="summary"), StreamDone(stop_reason=StopReason.STOP))

    monkeypatch.setattr(rt.provider, "stream", record)
    result = await rt.compact_now()

    assert result.tokens_before == 0
    assert len(requests) == 1
    _, kwargs = requests[0]
    assert kwargs["max_tokens"] == expected.max_tokens
    assert kwargs["tools"] is None


@pytest.mark.asyncio
async def test_immediate_second_manual_compaction_reports_zero_but_still_clamps(
    monkeypatch, fake_chat
):
    session = Session.in_memory()
    session.append_message(UserMessage(content="hi"))
    session.append_message(
        AssistantMessage(content=[TextContent(text="ok")], usage=Usage(input_tokens=5000))
    )
    provider = MockProvider()
    requests = []

    async def record(messages, **kwargs):
        requests.append((messages, kwargs))
        return scripted_stream(TextPart(text="summary"), StreamDone(stop_reason=StopReason.STOP))

    monkeypatch.setattr(provider, "stream", record)
    app = _TestCommandsApp(
        session=session, provider=provider, chat=fake_chat, system_prompt="s" * 24_000
    )
    assert app._runtime.agent is not None
    app._runtime.agent.config.context_window = 8192

    await app._do_compact()
    assert fake_chat.compaction_tokens == 5000
    assert requests[0][1]["max_tokens"] is not None

    # Snapshot the post-compaction view before the second manual compaction.
    view = session.messages
    entries = list(session.active_entries)
    await app._do_compact()

    # No fresh assistant usage in the new interval: tokens_before is 0 while
    # max_tokens is still clamped against the heuristic request estimate.
    assert fake_chat.compaction_tokens == 0
    assert [e.tokens_before for e in session.active_entries if isinstance(e, CompactionEntry)] == [
        5000,
        0,
    ]
    expected = calculate_request_budget(
        active_entries=entries,
        view_messages=view,
        instruction=UPDATE_SUMMARIZATION_PROMPT,
        context_window=8192,
        provider_max_tokens=provider.config.max_tokens,
        buffer_tokens=kon_config.compaction.buffer_tokens,
        system_prompt=app._agent.system_prompt,
        tools=None,
    )
    assert requests[1][0][-1] == InstructionMessage(content=UPDATE_SUMMARIZATION_PROMPT)
    assert requests[1][1]["max_tokens"] == expected.max_tokens
    assert expected.max_tokens is not None
    # The larger update instruction tightens the second budget even though the
    # compacted view is tiny.
    assert requests[1][1]["max_tokens"] < requests[0][1]["max_tokens"]


@pytest.mark.asyncio
async def test_manual_compaction_without_provider_cap_uses_buffer_tokens(monkeypatch, fake_chat):
    session = Session.in_memory()
    session.append_message(UserMessage(content="hi"))
    session.append_message(
        AssistantMessage(content=[TextContent(text="ok")], usage=Usage(input_tokens=5000))
    )
    provider = MockProvider()
    # Unset provider cap: the fitted-cap path is skipped and buffer_tokens is R.
    provider.config.max_tokens = 0
    requests = []

    async def record(messages, **kwargs):
        requests.append((messages, kwargs))
        return scripted_stream(TextPart(text="summary"), StreamDone(stop_reason=StopReason.STOP))

    monkeypatch.setattr(provider, "stream", record)
    app = _TestCommandsApp(session=session, provider=provider, chat=fake_chat)

    result = await app._runtime.compact_now()

    assert result.tokens_before == 5000
    assert len(requests) == 1
    _, kwargs = requests[0]
    assert kwargs["max_tokens"] == kon_config.compaction.buffer_tokens
    assert kwargs["tools"] is None


class TestCompactionUsageBacktracking:
    def test_manual_compaction_without_messages_is_error(self, fake_chat):
        session = Session.in_memory()
        provider = MockProvider()
        app = _TestCommandsApp(session=session, provider=provider, chat=fake_chat)

        app._handle_compact_command()

        assert fake_chat.errors == ["No conversation to compact"]
        assert fake_chat.infos == []

    @pytest.mark.asyncio
    async def test_manual_compaction_uses_latest_assistant_with_usage(
        self, monkeypatch, fake_chat
    ):
        session = Session.in_memory()
        session.append_message(UserMessage(content="hi"))
        session.append_message(
            AssistantMessage(
                content=[TextContent(text="usable")],
                usage=Usage(
                    input_tokens=100, output_tokens=50, cache_read_tokens=10, cache_write_tokens=5
                ),
            )
        )
        session.append_message(
            AssistantMessage(
                content=[TextContent(text="interrupted")],
                usage=None,
                stop_reason=StopReason.INTERRUPTED,
            )
        )

        provider = MockProvider()
        app = _TestCommandsApp(session=session, provider=provider, chat=fake_chat)

        async def _fake_summary(*args, **kwargs):
            return "summary"

        monkeypatch.setattr("kon.runtime.generate_summary", _fake_summary)

        await app._do_compact()

        assert fake_chat.errors == []
        assert fake_chat.compaction_tokens == 165
        compaction_entries = [e for e in session.entries if isinstance(e, CompactionEntry)]
        assert len(compaction_entries) == 1
        assert compaction_entries[0].tokens_before == 165

    @pytest.mark.asyncio
    async def test_manual_compaction_clamps_summary_max_tokens_with_default_context_window(self):
        session = Session.in_memory()
        session.append_message(UserMessage(content="hi"))
        session.append_message(
            AssistantMessage(
                content=[TextContent(text="usable")],
                usage=Usage(input_tokens=183_605, output_tokens=10),
            )
        )

        provider = _RecordingProvider(max_tokens=16_384)
        app = _TestCommandsApp(session=session, provider=provider, chat=None)
        assert app._runtime.agent is not None
        app._runtime.agent.config.context_window = None

        result = await app._runtime.compact_now()

        assert result.tokens_before == 183_615
        assert provider.stream_max_tokens is not None
        assert provider.stream_max_tokens < 16_384
        assert 183_615 + provider.stream_max_tokens < 200_000

    @pytest.mark.asyncio
    async def test_auto_compaction_uses_latest_assistant_with_usage(self, monkeypatch):
        session = Session.in_memory()
        session.append_message(UserMessage(content="hi"))
        session.append_message(
            AssistantMessage(
                content=[TextContent(text="usable")],
                usage=Usage(
                    input_tokens=3000,
                    output_tokens=500,
                    cache_read_tokens=100,
                    cache_write_tokens=50,
                ),
            )
        )
        session.append_message(
            AssistantMessage(
                content=[TextContent(text="interrupted")],
                usage=None,
                stop_reason=StopReason.INTERRUPTED,
            )
        )

        provider = MockProvider()
        agent = Agent(
            provider=provider,
            tools=[],
            session=session,
            system_prompt="system",
            config=AgentConfig(context_window=1000, max_output_tokens=1),
        )

        async def _fake_summary(*args, **kwargs):
            return "summary"

        monkeypatch.setattr("kon.loop.generate_summary", _fake_summary)

        events = [e async for e in agent._check_compaction(StopReason.STOP, "system", None)]
        assert [e.type for e in events] == ["compaction_start", "compaction_end"]

        end_event = events[1]
        assert end_event.type == "compaction_end"
        assert end_event.tokens_before == 3650

        compaction_entries = [e for e in session.entries if isinstance(e, CompactionEntry)]
        assert len(compaction_entries) == 1
        assert compaction_entries[0].tokens_before == 3650

    @pytest.mark.asyncio
    async def test_auto_compaction_clamps_summary_max_tokens(self):
        # Reproduces issue #91: a conversation just over the threshold would
        # request the provider's full default output budget and 400 by a token.
        session = Session.in_memory()
        session.append_message(UserMessage(content="hi"))
        session.append_message(
            AssistantMessage(
                content=[TextContent(text="usable")],
                usage=Usage(input_tokens=180_225, output_tokens=10),
            )
        )

        # window 196_608, default output 16_384 -> raw request would be 196_619.
        provider = _RecordingProvider(max_tokens=16_384)
        agent = Agent(
            provider=provider,
            tools=[],
            session=session,
            system_prompt="system",
            config=AgentConfig(context_window=196_608, max_output_tokens=16_384),
        )

        events = [e async for e in agent._check_compaction(StopReason.STOP, "system", None)]
        assert [e.type for e in events] == ["compaction_start", "compaction_end"]
        end_event = events[-1]
        assert end_event.type == "compaction_end"
        assert not end_event.aborted
        # input (180_235) + output must stay under the 196_608 window
        assert provider.stream_max_tokens is not None
        assert provider.stream_max_tokens < 16_384
        assert 180_235 + provider.stream_max_tokens < 196_608

    def test_usage_lookups_do_not_cross_compaction_boundary(self):
        session = Session.in_memory()
        session.append_message(UserMessage(content="hi"))
        session.append_message(
            AssistantMessage(content=[TextContent(text="ok")], usage=Usage(input_tokens=5000))
        )
        provider = MockProvider()
        agent = Agent(
            provider=provider,
            tools=[],
            session=session,
            system_prompt="test",
            config=AgentConfig(context_window=1000, max_output_tokens=1),
        )
        app = _TestCommandsApp(session=session, provider=provider, chat=None)
        assert agent._latest_assistant_usage() == Usage(input_tokens=5000)
        assert app._runtime.latest_assistant_usage_tokens() == 5000

        session.append_compaction(summary="sum", kept_from_entry_id=None, tokens_before=5000)

        # No fresh usage in the new interval: pre-compaction usage is stale.
        assert agent._latest_assistant_usage() is None
        assert app._runtime.latest_assistant_usage_tokens() == 0

        session.append_message(UserMessage(content="again"))
        session.append_message(
            AssistantMessage(content=[TextContent(text="new")], usage=Usage(input_tokens=12))
        )
        assert agent._latest_assistant_usage() == Usage(input_tokens=12)
        assert app._runtime.latest_assistant_usage_tokens() == 12

    @pytest.mark.asyncio
    async def test_immediate_second_compaction_records_zero_tokens(self, fake_chat):
        session = Session.in_memory()
        session.append_message(UserMessage(content="hi"))
        session.append_message(
            AssistantMessage(content=[TextContent(text="ok")], usage=Usage(input_tokens=5000))
        )
        provider = MockProvider(scenario="simple_text")
        app = _TestCommandsApp(session=session, provider=provider, chat=fake_chat)
        agent = Agent(
            provider=provider,
            tools=[],
            session=session,
            system_prompt="test",
            config=AgentConfig(context_window=1000, max_output_tokens=1),
        )
        assert agent._is_context_overflow()

        await app._do_compact()
        assert fake_chat.compaction_tokens == 5000
        assert not agent._is_context_overflow()
        assert app._runtime.latest_assistant_usage_tokens() == 0

        # A second compaction before any fresh assistant usage must not inherit
        # the pre-compaction token count.
        await app._do_compact()
        assert fake_chat.errors == []
        assert fake_chat.compaction_tokens == 0
        assert [
            e.tokens_before for e in session.active_entries if isinstance(e, CompactionEntry)
        ] == [5000, 0]

    def test_usage_lookups_ignore_sibling_branch(self):
        session = Session.in_memory()
        session.append_message(UserMessage(content="base"))
        fork_id = session.leaf_id
        session.append_message(
            AssistantMessage(content=[TextContent(text="sibling")], usage=Usage(input_tokens=9999))
        )
        session.move_to(fork_id)
        session.append_message(UserMessage(content="active"))

        provider = MockProvider()
        agent = Agent(
            provider=provider,
            tools=[],
            session=session,
            system_prompt="test",
            config=AgentConfig(context_window=1000, max_output_tokens=1),
        )
        app = _TestCommandsApp(session=session, provider=provider, chat=None)

        # The active branch has no usage: the sibling's 9999 must not leak through.
        assert agent._latest_assistant_usage() is None
        assert app._runtime.latest_assistant_usage_tokens() == 0

        # The active branch's lower positive usage wins over the sibling's higher one.
        session.append_message(
            AssistantMessage(content=[TextContent(text="active")], usage=Usage(input_tokens=10))
        )
        assert agent._latest_assistant_usage() == Usage(input_tokens=10)
        assert app._runtime.latest_assistant_usage_tokens() == 10


# ---------------------------------------------------------------------------
# Config tests
# ---------------------------------------------------------------------------


class TestCompactionConfig:
    def test_default_config_values(self):
        cfg = Config({})
        assert cfg.compaction.on_overflow == "continue"
        assert cfg.compaction.buffer_tokens == 20_000
        assert cfg.compaction.keep_recent_tokens == 20_000
        assert cfg.agent.default_context_window == 200_000

    def test_compaction_config_default(self):
        assert CompactionConfig().keep_recent_tokens == 20_000

    def test_config_override(self):
        cfg = Config({"compaction": {"on_overflow": "pause", "buffer_tokens": 10_000}})
        assert cfg.compaction.on_overflow == "pause"
        assert cfg.compaction.buffer_tokens == 10_000
        assert cfg.compaction.keep_recent_tokens == 20_000
        assert cfg.agent.default_context_window == 200_000

    @pytest.mark.parametrize("tokens", [0, 1, 10_000, 50_000])
    def test_keep_recent_tokens_override(self, tokens):
        assert CompactionConfig(keep_recent_tokens=tokens).keep_recent_tokens == tokens
        cfg = Config({"compaction": {"keep_recent_tokens": tokens}})
        assert cfg.compaction.keep_recent_tokens == tokens

    @pytest.mark.parametrize("tokens", [-1, 1.5, True, "100"])
    def test_invalid_keep_recent_tokens(self, tokens):
        with pytest.raises(ValidationError, match=r"keep_recent_tokens"):
            CompactionConfig(keep_recent_tokens=tokens)
        with pytest.raises(ValidationError, match=r"compaction\.keep_recent_tokens"):
            Config({"compaction": {"keep_recent_tokens": tokens}})

    def test_packaged_default_config_documents_keep_recent_tokens(self):
        config_toml = (
            resources.files("kon.defaults").joinpath("config.toml").read_text(encoding="utf-8")
        )
        defaults = tomllib.loads(config_toml)
        assert defaults["compaction"]["keep_recent_tokens"] == 20_000

        lines = config_toml.splitlines()
        key_index = next(
            index for index, line in enumerate(lines) if line.startswith("keep_recent_tokens")
        )
        comment_lines = []
        for line in reversed(lines[:key_index]):
            stripped = line.strip()
            if not stripped.startswith("#"):
                break
            comment_lines.append(stripped.removeprefix("#").strip())
        doc_text = " ".join(reversed(comment_lines)).lower()
        assert "target" in doc_text
        assert "30%" in doc_text
        assert "set to 0" in doc_text
        assert "disable" in doc_text
        assert "full" in doc_text

    def test_badge_colors_default(self):
        cfg = Config({})
        assert cfg.ui.colors.info == "#fabd2f"
        assert cfg.ui.colors.notice == "#fe8019"
        assert cfg.ui.colors.badge.bg == "#3c3836"
        assert cfg.ui.colors.badge.label == "#d3869b"

    def test_theme_selection_changes_palette(self):
        cfg = Config({"ui": {"theme": "one-light"}})
        assert cfg.ui.theme == "one-light"
        assert cfg.ui.colors.bg == "#fafafa"
        assert cfg.ui.colors.accent == "#4078f2"


# ---------------------------------------------------------------------------
# Schema v2 compaction entry tests
# ---------------------------------------------------------------------------


class _V1ReaderCompactionEntry(BaseModel):
    """Minimal v1 reader model: requires the legacy first_kept_entry_id key."""

    type: str
    id: str
    parent_id: str | None
    timestamp: str
    summary: str
    first_kept_entry_id: str
    tokens_before: int


class TestCompactionEntrySchemaV2:
    @pytest.mark.parametrize("boundary", [None, "msg-1"])
    def test_serialized_entry_rejected_by_v1_reader(self, boundary):
        entry = CompactionEntry.model_validate(
            {
                "id": "c",
                "parent_id": None,
                "timestamp": "t",
                "summary": "s",
                "tokens_before": 1,
                "kept_from_entry_id": boundary,
            }
        )
        raw = json.loads(entry.model_dump_json())
        assert raw["kept_from_entry_id"] == boundary
        assert "first_kept_entry_id" not in raw
        with pytest.raises(ValidationError, match="first_kept_entry_id"):
            _V1ReaderCompactionEntry.model_validate(raw)

    @pytest.mark.parametrize(
        ("fields", "expected"),
        [
            ({"first_kept_entry_id": "old"}, None),
            ({"kept_from_entry_id": "new"}, "new"),
            ({"kept_from_entry_id": ""}, ""),
            ({"kept_from_entry_id": None}, None),
            ({"kept_from_entry_id": None, "first_kept_entry_id": "old"}, None),
            ({"kept_from_entry_id": "new", "first_kept_entry_id": "old"}, "new"),
        ],
    )
    def test_format_detected_by_entry_keys(self, fields, expected):
        data = {"id": "c", "parent_id": None, "timestamp": "t", "summary": "s", "tokens_before": 1}
        entry = CompactionEntry.model_validate(data | fields)
        assert entry.kept_from_entry_id == expected
        assert "first_kept_entry_id" not in entry.model_dump()

    @pytest.mark.parametrize(
        "fields",
        [
            {},
            {"first_kept_entry_id": None},
            {"first_kept_entry_id": 42},
            {"first_kept_entry_id": True},
            {"first_kept_entry_id": ["x"]},
            {"first_kept_entry_id": {"id": "x"}},
            {"kept_from_entry_id": False},
            {"kept_from_entry_id": 0},
            {"kept_from_entry_id": 1.5},
            {"kept_from_entry_id": []},
            {"kept_from_entry_id": {}},
            {"kept_from_entry_id": [], "first_kept_entry_id": "old"},
        ],
    )
    def test_invalid_or_missing_boundary_rejected(self, fields):
        data = {"id": "c", "parent_id": None, "timestamp": "t", "summary": "s", "tokens_before": 1}
        with pytest.raises(ValidationError):
            CompactionEntry.model_validate(data | fields)


class TestCompactionEmitsKeepNothing:
    @pytest.mark.asyncio
    async def test_auto_compaction_records_kept_from_none(self, monkeypatch):
        session = Session.in_memory()
        session.append_message(UserMessage(content="hi"))
        session.append_message(
            AssistantMessage(content=[TextContent(text="ok")], usage=Usage(input_tokens=3000))
        )

        async def _fake_summary(*args, **kwargs):
            return "summary"

        monkeypatch.setattr("kon.loop.generate_summary", _fake_summary)
        provider = MockProvider()
        agent = Agent(
            provider=provider,
            tools=[],
            session=session,
            system_prompt="system",
            config=AgentConfig(context_window=1000, max_output_tokens=1),
        )

        events = [e async for e in agent._check_compaction(StopReason.STOP, "system", None)]

        assert events[-1].type == "compaction_end"
        assert not events[-1].aborted
        entry = next(e for e in session.entries if isinstance(e, CompactionEntry))
        assert entry.kept_from_entry_id is None

    @pytest.mark.asyncio
    async def test_manual_compaction_records_kept_from_none(self, monkeypatch, fake_chat):
        session = Session.in_memory()
        session.append_message(UserMessage(content="hi"))
        session.append_message(
            AssistantMessage(
                content=[TextContent(text="ok")], usage=Usage(input_tokens=100, output_tokens=50)
            )
        )

        async def _fake_summary(*args, **kwargs):
            return "summary"

        monkeypatch.setattr("kon.runtime.generate_summary", _fake_summary)
        provider = MockProvider()
        app = _TestCommandsApp(session=session, provider=provider, chat=fake_chat)

        await app._do_compact()

        assert fake_chat.errors == []
        entry = next(e for e in session.entries if isinstance(e, CompactionEntry))
        assert entry.kept_from_entry_id is None


# ---------------------------------------------------------------------------
# Retention-aware compaction wiring on both entry points (Issue #53)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["manual", "pause", "continue"])
@pytest.mark.parametrize("keep", [0, 1, 2000])
@pytest.mark.parametrize("update", [False, True])
async def test_compaction_partition_and_saved_view(
    monkeypatch, tmp_path, fake_chat, mode, keep, update
):
    monkeypatch.setattr(Session, "get_sessions_dir", lambda cwd: tmp_path)
    monkeypatch.setattr(
        kon_config.compaction, "on_overflow", "pause" if mode == "pause" else "continue"
    )
    monkeypatch.setattr(kon_config.compaction, "keep_recent_tokens", keep)
    session = Session.create("/test/project")
    if update:
        session.append_message(UserMessage(content="discarded"))
        session.append_compaction("prior", 123)
    session.append_message(UserMessage(content="old" * 3000))
    session.append_message(AssistantMessage(content=[TextContent(text="old reply")]))
    prefix = session.messages
    suffix = [
        UserMessage(content="recent"),
        AssistantMessage(
            content=[ToolCall(id="t", name="read", arguments={})], stop_reason=StopReason.TOOL_USE
        ),
        ToolResultMessage(
            tool_call_id="t", tool_name="read", content=[TextContent(text="x" * 1800)]
        ),
        AssistantMessage(content=[TextContent(text="answer")], usage=Usage(input_tokens=7600)),
    ]
    ids = [session.append_message(message) for message in suffix]
    history = list(session.all_messages)
    provider = _RecordingProvider(2048)
    requests = []

    async def record(messages, **kwargs):
        requests.append((messages, kwargs))
        return scripted_stream(TextPart(text="new"), StreamDone(stop_reason=StopReason.STOP))

    monkeypatch.setattr(provider, "stream", record)
    retained = suffix if keep == 2000 else []
    selected = prefix if retained else session.messages
    instruction = UPDATE_SUMMARIZATION_PROMPT if update else SUMMARIZATION_PROMPT
    expected = calculate_request_budget(
        active_entries=session.active_entries,
        view_messages=session.messages,
        selected_messages=selected,
        instruction=instruction,
        context_window=8192,
        provider_max_tokens=2048,
        buffer_tokens=kon_config.compaction.buffer_tokens,
        system_prompt="test",
    )
    if retained:
        assert expected.max_tokens is not None and 0 < expected.max_tokens < 2048
    if mode == "manual":
        app = _TestCommandsApp(session, provider, fake_chat)
        app._runtime.context_window = 8192
        await app._do_compact()
        assert not fake_chat.errors and fake_chat.compaction_tokens == 7600
    else:
        agent = Agent(
            provider=provider,
            tools=[],
            session=session,
            system_prompt="test",
            config=AgentConfig(context_window=8192),
        )
        events = [e async for e in agent._check_compaction(StopReason.STOP, "test", None)]
        assert events[-1].type == "compaction_end" and not events[-1].aborted
    assert len(requests) == 1
    messages, kwargs = requests[0]
    assert messages == [*selected, InstructionMessage(content=instruction)]
    assert kwargs["max_tokens"] == expected.max_tokens
    assert kwargs["tools"] is None
    assert session.session_file is not None
    loaded = Session.load(session.session_file)
    assert loaded.compacted_view == session.compacted_view
    view = loaded.compacted_view
    assert not view.boundary.invalid_references
    assert view.latest_compaction and view.latest_compaction.summary == "new"
    assert view.latest_compaction.kept_from_entry_id == (ids[0] if retained else None)
    tail = loaded.messages[2:]
    if mode == "continue":
        continuation = tail.pop()
        assert (
            isinstance(continuation, UserMessage)
            and "Continue if you have next steps" in continuation.content
        )
    assert tail == retained
    # Raw UI history keeps every message exactly once, plus the continuation.
    expected_history = list(history)
    if mode == "continue":
        expected_history.append(continuation)
    assert session.all_messages == expected_history
    assert loaded.all_messages == expected_history


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("manual", "failure"),
    [
        (False, "generation"),
        (True, "generation"),
        (False, "save"),
        (True, "save"),
        (False, "continuation"),
    ],
)
async def test_compaction_confirmed_state(monkeypatch, tmp_path, fake_chat, manual, failure):
    monkeypatch.setattr(Session, "get_sessions_dir", lambda cwd: tmp_path)
    monkeypatch.setattr(kon_config.compaction, "on_overflow", "continue")
    monkeypatch.setattr(kon_config.agent, "turn_cooldown_seconds", 0)
    session = Session.create("/test/project")
    session.append_message(UserMessage(content="old" * 3000))
    session.append_message(AssistantMessage(content=[TextContent(text="reply")]))
    path = session.session_file
    assert path is not None
    provider = _RecordingProvider(2048)
    requests = []
    snapshot: list[SessionEntry] = []
    end = StopReason.LENGTH if failure == "generation" else StopReason.STOP
    stream = non_self_closing_stream(TextPart(text="generated"), StreamDone(stop_reason=end))

    async def record(messages, **kwargs):
        requests.append((messages, kwargs))
        if not manual and len(requests) == 1:
            turn = scripted_stream(
                TextPart(text="answer"), StreamDone(stop_reason=StopReason.STOP)
            )
            turn._usage = Usage(input_tokens=7600)
            return turn
        snapshot.extend(session.all_entries)
        return stream

    original_open = open
    append_attempts: list[None] = []

    def fail_append(file, mode="r", **kwargs):
        if file == path and mode == "a" and snapshot:
            append_attempts.append(None)
            # The compaction append is the first confirmed write after the
            # summary request; the continuation append is the second.
            if failure == "save" or (failure == "continuation" and len(append_attempts) == 2):
                raise OSError(f"injected {failure}")
        return original_open(file, mode, **kwargs)

    monkeypatch.setattr(provider, "stream", record)
    with monkeypatch.context() as patch:
        patch.setattr("kon.session.open", fail_append, raising=False)
        if manual:
            session.append_message(UserMessage(content="recent"))
            session.append_message(
                AssistantMessage(
                    content=[TextContent(text="answer")], usage=Usage(input_tokens=7600)
                )
            )
            app = _TestCommandsApp(session, provider, fake_chat)
            app._runtime.context_window = 8192
            await app._do_compact()
            assert fake_chat.errors and failure in fake_chat.errors[0]
            assert fake_chat.compaction_tokens is None
        else:
            agent = Agent(
                provider=provider,
                tools=[],
                session=session,
                system_prompt="test",
                config=AgentConfig(context_window=8192),
            )
            events = [event async for event in agent.run("recent")]
            outcomes = [e for e in events if e.type == "compaction_end"]
            assert len(outcomes) == 1 and outcomes[0].aborted == (failure != "continuation")
            assert events[-1].type == "agent_end" and events[-1].total_turns == 1
            if failure == "generation":
                assert "generation failed" in outcomes[0].reason
            else:
                assert events[-1].stop_reason == StopReason.ERROR
                assert any(e.type == "error" and f"injected {failure}" in e.error for e in events)
    assert len(requests) == (1 if manual else 2)
    assert stream.aclose_count == 1
    if failure == "continuation":
        saved = session.compacted_view.latest_compaction
        assert saved and saved.summary == "generated"
        assert saved.kept_from_entry_id == snapshot[-2].id
        snapshot.append(saved)
    assert session.all_entries == snapshot == Session.load(path).all_entries
    assert session.compacted_view == build_compacted_view(snapshot)
    unrelated = session.append_message(UserMessage(content="unrelated"))
    session.ensure_persisted()
    assert [e.id for e in Session.load(path).all_entries] == [*(e.id for e in snapshot), unrelated]


@pytest.mark.asyncio
async def test_compaction_save_failure_during_tool_use_terminates_run(monkeypatch, tmp_path):
    monkeypatch.setattr(Session, "get_sessions_dir", lambda cwd: tmp_path)
    monkeypatch.setattr(kon_config.compaction, "on_overflow", "continue")
    monkeypatch.setattr(kon_config.agent, "turn_cooldown_seconds", 0)
    session = Session.create("/test/project")
    session.append_message(UserMessage(content="old" * 3000))
    session.append_message(AssistantMessage(content=[TextContent(text="reply")]))
    path = session.session_file
    assert path is not None
    provider = _RecordingProvider(2048)
    requests = []
    snapshot: list[SessionEntry] = []
    turn_calls = 0

    async def fake_turn(*, turn, **kwargs):
        nonlocal turn_calls
        turn_calls += 1
        message = AssistantMessage(
            content=[TextContent(text="step")], usage=Usage(input_tokens=7600, output_tokens=5)
        )
        yield TurnEndEvent(
            turn=turn, assistant_message=message, tool_results=[], stop_reason=StopReason.TOOL_USE
        )

    async def record(messages, **kwargs):
        requests.append((messages, kwargs))
        snapshot.extend(session.all_entries)
        return scripted_stream(TextPart(text="generated"), StreamDone(stop_reason=StopReason.STOP))

    original_open = open

    def fail_append(file, mode="r", **kwargs):
        if file == path and mode == "a" and snapshot:
            raise OSError("injected save")
        return original_open(file, mode, **kwargs)

    monkeypatch.setattr(provider, "stream", record)
    with monkeypatch.context() as patch:
        patch.setattr("kon.loop.run_single_turn", fake_turn)
        patch.setattr("kon.session.open", fail_append, raising=False)
        agent = Agent(
            provider=provider,
            tools=[],
            session=session,
            system_prompt="test",
            config=AgentConfig(context_window=8192),
        )
        events = [event async for event in agent.run("hi")]

    # The save failure is fatal even though the turn ended in TOOL_USE: the
    # loop reports the error and stops instead of compacting again next turn.
    assert turn_calls == 1
    outcomes = [e for e in events if e.type == "compaction_end"]
    assert len(outcomes) == 1 and outcomes[0].aborted
    assert any(e.type == "error" and "injected save" in e.error for e in events)
    end = events[-1]
    assert end.type == "agent_end" and end.stop_reason == StopReason.ERROR
    assert session.all_entries == snapshot == Session.load(path).all_entries
    assert not any(isinstance(e, CompactionEntry) for e in session.active_entries)

    # The single summary request carried the planned view and clamped budget.
    assert len(requests) == 1
    request_messages, kwargs = requests[0]
    expected = prepare_compaction(
        snapshot,
        context_window=8192,
        max_output_tokens=provider.config.max_tokens,
        provider_max_tokens=provider.config.max_tokens,
        buffer_tokens=kon_config.compaction.buffer_tokens,
        keep_recent_tokens=kon_config.compaction.keep_recent_tokens,
        system_prompt="test",
        tools=None,
    )
    assert request_messages == [
        *expected.retention.summary_messages,
        InstructionMessage(content=expected.prompt),
    ]
    assert kwargs["system_prompt"] == "test"
    assert kwargs["tools"] is None
    assert kwargs["max_tokens"] == expected.budget.max_tokens


@pytest.mark.asyncio
@pytest.mark.parametrize("automatic", [True, False])
@pytest.mark.parametrize("case", ["oversized_turn", "all_fit", "no_user_boundary"])
async def test_compaction_fallbacks_save_null_boundary(
    monkeypatch, tmp_path, fake_chat, automatic, case
):
    monkeypatch.setattr(Session, "get_sessions_dir", lambda cwd: tmp_path)
    monkeypatch.setattr(kon_config.compaction, "on_overflow", "continue")
    session = Session.create("/test/project")
    if case == "oversized_turn":
        session.append_message(UserMessage(content="x" * 40_000))
        session.append_message(
            AssistantMessage(content=[TextContent(text="ok")], usage=Usage(input_tokens=7600))
        )
    elif case == "all_fit":
        session.append_message(UserMessage(content="hi"))
        session.append_message(
            AssistantMessage(content=[TextContent(text="ok")], usage=Usage(input_tokens=7600))
        )
    else:
        session.append_message(
            AssistantMessage(content=[TextContent(text="ok")], usage=Usage(input_tokens=7600))
        )
    view_before = session.messages
    entries_before = list(session.active_entries)
    provider = _RecordingProvider(2048)
    requests = []

    async def record(messages, **kwargs):
        requests.append((messages, kwargs))
        return scripted_stream(TextPart(text="sum"), StreamDone(stop_reason=StopReason.STOP))

    monkeypatch.setattr(provider, "stream", record)
    if automatic:
        agent = Agent(
            provider=provider,
            tools=[],
            session=session,
            system_prompt="test",
            config=AgentConfig(context_window=8192),
        )
        events = [e async for e in agent._check_compaction(StopReason.STOP, "test", None)]
        assert events[-1].type == "compaction_end" and not events[-1].aborted
    else:
        app = _TestCommandsApp(session, provider, fake_chat)
        app._runtime.context_window = 8192
        await app._do_compact()
        assert not fake_chat.errors
    assert len(requests) == 1
    messages, kwargs = requests[0]
    assert messages[:-1] == view_before
    assert messages[-1] == InstructionMessage(content=SUMMARIZATION_PROMPT)
    expected = calculate_request_budget(
        active_entries=entries_before,
        view_messages=view_before,
        instruction=SUMMARIZATION_PROMPT,
        context_window=8192,
        provider_max_tokens=provider.config.max_tokens,
        buffer_tokens=kon_config.compaction.buffer_tokens,
        system_prompt="test",
        tools=None,
    )
    assert kwargs["system_prompt"] == "test"
    assert kwargs["tools"] is None
    assert kwargs["max_tokens"] == expected.max_tokens
    entry = next(e for e in reversed(session.active_entries) if isinstance(e, CompactionEntry))
    assert entry.kept_from_entry_id is None
    assert not session.compacted_view.boundary.invalid_references


@pytest.mark.asyncio
@pytest.mark.parametrize("manual", [True, False])
async def test_invalid_retention_plan_aborts_before_stream(monkeypatch, fake_chat, manual):
    session = Session.in_memory()
    session.append_message(UserMessage(content="old" * 3000))
    session.append_message(UserMessage(content="recent"))
    session.append_message(ToolResultMessage(tool_call_id="missing", tool_name="read", content=[]))
    session.append_message(
        AssistantMessage(content=[TextContent(text="answer")], usage=Usage(input_tokens=7600))
    )
    before = session.all_entries
    provider = _RecordingProvider(2048)

    async def forbidden(*args, **kwargs):
        pytest.fail("invalid plan reached the provider")

    monkeypatch.setattr(provider, "stream", forbidden)
    if manual:
        app = _TestCommandsApp(session, provider, fake_chat)
        app._runtime.context_window = 8192
        await app._do_compact()
        assert "without a matching tool call" in fake_chat.errors[0]
    else:
        agent = Agent(
            provider=provider,
            tools=[],
            session=session,
            system_prompt="test",
            config=AgentConfig(context_window=8192),
        )
        events = [e async for e in agent._check_compaction(StopReason.STOP, "test", None)]
        assert events[-1].type == "compaction_end" and events[-1].aborted
        assert "without a matching tool call" in events[-1].reason
    assert session.all_entries == before
