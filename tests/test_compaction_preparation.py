"""Shared retention-aware compaction request preparation (Issue #53, WI-1)."""

from collections.abc import Iterable, Sequence

import pytest

from kon.core.compaction import (
    SUMMARIZATION_PROMPT,
    UPDATE_SUMMARIZATION_PROMPT,
    CompactionPlan,
    calculate_request_budget,
    prepare_compaction,
    retained_turn_budget,
    select_recent_context,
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
    StopReason,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolDefinition,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from kon.llm.base import BaseProvider
from kon.session import CompactedView, MessageEntry, Session, build_compacted_view


def _user(text: str) -> UserMessage:
    return UserMessage(content=text)


def _assistant(
    text: str, *, usage: Usage | None = None, stop_reason: StopReason | None = None
) -> AssistantMessage:
    return AssistantMessage(content=[TextContent(text=text)], usage=usage, stop_reason=stop_reason)


def _prepare(
    session: Session,
    *,
    context_window: int | None = 200_000,
    max_output_tokens: int = 16_384,
    provider_max_tokens: int | None = 16_384,
    buffer_tokens: int = 20_000,
    keep_recent_tokens: int = 20_000,
    system_prompt: str | None = None,
    tools: Iterable[ToolDefinition] | None = None,
) -> CompactionPlan:
    return prepare_compaction(
        session.active_entries,
        context_window=context_window,
        max_output_tokens=max_output_tokens,
        provider_max_tokens=provider_max_tokens,
        buffer_tokens=buffer_tokens,
        keep_recent_tokens=keep_recent_tokens,
        system_prompt=system_prompt,
        tools=tools,
    )


def _view_and_calibration(
    session: Session,
    *,
    system_prompt: str | None = None,
    tools: Iterable[ToolDefinition] | None = None,
) -> tuple[CompactedView, ContextCalibration]:
    view = build_compacted_view(session.active_entries)
    calibration = calibrate_context(
        session.active_entries, view.messages, system_prompt=system_prompt, tools=tools
    )
    return view, calibration


def _entry_index(view: CompactedView, entry_id: str) -> int:
    return next(i for i, entry in enumerate(view.message_entries) if entry.id == entry_id)


def _suffix_estimate(
    calibration: ContextCalibration, entries: Sequence[MessageEntry], index: int
) -> int:
    return calibration.estimate_messages(tuple(entry.message for entry in entries[index:]))


class TestRetentionPlan:
    """One active snapshot yields the view, plan, real boundary ID and prompt."""

    def test_latest_turn_retained_with_real_entry_id(self):
        session = Session.in_memory()
        session.append_message(_user("first question"))
        session.append_message(_assistant("first answer"))
        session.append_message(_user("second question"))
        session.append_message(_assistant("second answer"))
        u3 = session.append_message(_user("third question"))
        session.append_message(_assistant("third answer"))

        view, calibration = _view_and_calibration(session)
        entries = view.message_entries
        i3 = _entry_index(view, u3)
        keep = _suffix_estimate(calibration, entries, i3)

        plan = _prepare(session, keep_recent_tokens=keep)

        assert plan.prompt == SUMMARIZATION_PROMPT
        assert plan.retention.kept_from_entry_id == u3
        assert plan.retention.retained_entries == entries[i3:]
        assert plan.retention.retained_messages == tuple(entry.message for entry in entries[i3:])
        assert plan.retention.summary_messages == tuple(view.messages[:i3])
        # The boundary resolves to a real MessageEntry on the active branch.
        assert session.get_entry(u3) is entries[i3]

    def test_previous_summary_uses_update_prompt_and_single_pair(self):
        session = Session.in_memory()
        session.append_message(_user("discarded question"))
        session.append_message(_assistant("discarded answer"))
        session.append_compaction(
            summary="prior summary", kept_from_entry_id=None, tokens_before=10
        )
        session.append_message(_user("turn one"))
        session.append_message(_assistant("answer one"))
        u2 = session.append_message(_user("turn two"))
        session.append_message(_assistant("answer two"))
        session.append_message(_user("turn three"))
        session.append_message(_assistant("answer three"))

        view, calibration = _view_and_calibration(session)
        entries = view.message_entries
        i2 = _entry_index(view, u2)
        keep = _suffix_estimate(calibration, entries, i2)

        plan = _prepare(session, keep_recent_tokens=keep)

        pair = (
            UserMessage(content="What did we do so far?"),
            AssistantMessage(
                content=[TextContent(text="prior summary")], stop_reason=StopReason.STOP
            ),
        )
        assert plan.prompt == UPDATE_SUMMARIZATION_PROMPT
        assert plan.retention.kept_from_entry_id == u2
        # The synthetic pair heads the pre-cut prefix exactly once, followed by
        # the pre-cut real entries; retained and discarded messages stay out.
        assert plan.retention.summary_messages == (
            *pair,
            *(entry.message for entry in entries[:i2]),
        )
        assert plan.retention.summary_messages.count(pair[1]) == 1
        assert all(
            "discarded" not in str(message.content) for message in plan.retention.summary_messages
        )

    def test_whole_tool_turn_stays_intact_on_retained_side(self):
        session = Session.in_memory()
        session.append_message(_user("old question"))
        session.append_message(_assistant("old answer"))
        u_new = session.append_message(_user("check the file"))
        thinking = ThinkingContent(thinking="reasoning " * 30, signature="sig-1")
        a_tool = AssistantMessage(
            content=[
                thinking,
                TextContent(text="reading"),
                ToolCall(id="t1", name="read", arguments={"path": "f.txt"}),
            ],
            stop_reason=StopReason.TOOL_USE,
        )
        session.append_message(a_tool)
        r_tool = ToolResultMessage(
            tool_call_id="t1", tool_name="read", content=[TextContent(text="contents")]
        )
        session.append_message(r_tool)

        view, calibration = _view_and_calibration(session)
        entries = view.message_entries
        i_new = _entry_index(view, u_new)
        keep = _suffix_estimate(calibration, entries, i_new)

        plan = _prepare(session, keep_recent_tokens=keep)

        assert plan.retention.kept_from_entry_id == u_new
        assert plan.retention.retained_messages == (entries[i_new].message, a_tool, r_tool)
        retained_assistant = plan.retention.retained_messages[1]
        assert retained_assistant == a_tool
        think = next(
            block for block in retained_assistant.content if isinstance(block, ThinkingContent)
        )
        assert think.signature == "sig-1"
        assert isinstance(plan.retention.retained_messages[2], ToolResultMessage)
        assert plan.retention.retained_messages[2].tool_call_id == "t1"
        # The pre-cut request carries neither the tool call nor its result.
        assert not any(
            isinstance(block, ToolCall)
            for message in plan.retention.summary_messages
            if isinstance(message, AssistantMessage)
            for block in message.content
        )
        assert not any(
            isinstance(message, ToolResultMessage) for message in plan.retention.summary_messages
        )
        assert plan.retention.summary_messages == tuple(view.messages[:i_new])

    @pytest.mark.parametrize("keep_recent_tokens", [0, -1])
    def test_zero_target_keeps_nothing(self, keep_recent_tokens: int):
        session = Session.in_memory()
        session.append_message(_user("first"))
        session.append_message(_assistant("one"))
        session.append_message(_user("second"))
        session.append_message(_assistant("two"))

        view, _ = _view_and_calibration(session)
        plan = _prepare(session, keep_recent_tokens=keep_recent_tokens)

        assert plan.retention.kept_from_entry_id is None
        assert plan.retention.retained_entries == ()
        assert plan.retention.summary_messages == tuple(view.messages)
        assert plan.prompt == SUMMARIZATION_PROMPT

    def test_oversized_latest_turn_keeps_nothing(self):
        session = Session.in_memory()
        session.append_message(_user("small"))
        session.append_message(_assistant("tiny"))
        session.append_message(_user("x" * 400))
        session.append_message(_assistant("y" * 400))

        view, _ = _view_and_calibration(session)
        plan = _prepare(session, keep_recent_tokens=50)

        # The newest user turn's suffix (~200 tokens) exceeds the 50-token
        # budget, so the walk stops before any cut: keep nothing.
        assert plan.retention.kept_from_entry_id is None
        assert plan.retention.retained_entries == ()
        assert plan.retention.summary_messages == tuple(view.messages)

    def test_all_turns_fit_falls_back_to_full_view(self):
        session = Session.in_memory()
        session.append_message(_user("first"))
        session.append_message(_assistant("one"))
        session.append_message(_user("second"))
        session.append_message(_assistant("two"))

        view, _ = _view_and_calibration(session)
        plan = _prepare(session, keep_recent_tokens=100_000)

        # keep_budget caps at the 30% window share, still above the whole-view
        # suffix, so the oldest fitting cut would be index 0 -> no retention.
        assert plan.retention.kept_from_entry_id is None
        assert plan.retention.retained_entries == ()
        assert plan.retention.summary_messages == tuple(view.messages)

    def test_all_turns_fit_with_previous_summary_falls_back(self):
        session = Session.in_memory()
        session.append_message(_user("old"))
        session.append_compaction(summary="reset", kept_from_entry_id=None, tokens_before=1)
        session.append_message(_user("first"))
        session.append_message(_assistant("one"))
        session.append_message(_user("second"))
        session.append_message(_assistant("two"))

        view, _ = _view_and_calibration(session)
        plan = _prepare(session, keep_recent_tokens=100_000)

        assert plan.prompt == UPDATE_SUMMARIZATION_PROMPT
        assert plan.retention.kept_from_entry_id is None
        assert plan.retention.retained_entries == ()
        assert plan.retention.summary_messages == tuple(view.messages)

    def test_no_user_boundary_falls_back_to_no_retention(self):
        session = Session.in_memory()
        session.append_message(_user("old"))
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

        view, _ = _view_and_calibration(session)
        assert all(not isinstance(entry.message, UserMessage) for entry in view.message_entries)
        plan = _prepare(session, keep_recent_tokens=10_000)

        assert plan.retention.kept_from_entry_id is None
        assert plan.retention.summary_messages == tuple(view.messages)
        assert plan.prompt == UPDATE_SUMMARIZATION_PROMPT

    def test_empty_session_prepares_empty_prefix(self):
        session = Session.in_memory()
        plan = _prepare(session)

        assert plan.retention.kept_from_entry_id is None
        assert plan.retention.summary_messages == ()
        assert plan.prompt == SUMMARIZATION_PROMPT
        assert plan.budget.input_estimate == estimate_text_tokens(SUMMARIZATION_PROMPT)

    def test_plan_uses_only_the_given_snapshot(self):
        session = Session.in_memory()
        session.append_message(_user("first"))
        session.append_message(_assistant("one"))
        session.append_message(_user("second"))
        session.append_message(_assistant("two"))
        snapshot = session.active_entries
        session.append_message(_user("late question"))
        session.append_message(_assistant("late answer"))

        plan = prepare_compaction(
            snapshot,
            context_window=200_000,
            max_output_tokens=16_384,
            provider_max_tokens=16_384,
            buffer_tokens=20_000,
            keep_recent_tokens=10_000,
            system_prompt=None,
            tools=None,
        )

        messages = (*plan.retention.summary_messages, *plan.retention.retained_messages)
        assert not any(
            isinstance(message, UserMessage) and message.content == "late question"
            for message in messages
        )
        # The snapshot held two turns; with a 10k target everything fits, so
        # the request covers exactly the snapshot's four view messages.
        assert len(messages) == 4


class TestRequestBudget:
    """The #46 arithmetic prices only the pre-cut prefix under full calibration."""

    def test_unequal_output_limits_split_overflow_and_reserve(self):
        session = Session.in_memory()
        session.append_message(_user("q" * 1600))
        session.append_message(_assistant("a"))
        u2 = session.append_message(_user("x" * 7600))
        session.append_message(_assistant("y"))

        plan = _prepare(
            session,
            context_window=8_000,
            max_output_tokens=2_000,
            provider_max_tokens=1_000,
            buffer_tokens=3_000,
            keep_recent_tokens=100_000,
        )

        # usable follows the overflow limit: 8000 - min(3000, 2000, 2000)
        # = 6000 -> keep_budget = min(100000, 1800, 4940) = 1800. The latest
        # turn's ~1901-token suffix does not fit, so nothing is retained.
        assert plan.retention.kept_from_entry_id is None
        # The output reserve R still comes from the fitted provider cap.
        assert plan.budget.output_cap == 1_000
        assert plan.budget.max_tokens == 1_000

        # Discriminating case: had provider_max_tokens (1000) driven `usable`
        # instead, keep_budget would be 2100 — the ~1901-token latest turn
        # fits while the ~2302-token two-turn suffix does not, so the cut
        # lands on u2. The 400-token first turn keeps the mutant from
        # collapsing into the all-fit fallback.
        view, calibration = _view_and_calibration(session)
        mutant = select_recent_context(view, calibration, 2_100)
        assert mutant.kept_from_entry_id == u2
        assert select_recent_context(view, calibration, 1_800).kept_from_entry_id is None

    def test_calibration_scales_prefix_and_charges_suffix_never(self):
        session = Session.in_memory()
        session.append_message(_user("x" * 40))
        session.append_message(_assistant("y" * 8, usage=Usage(input_tokens=1200)))
        session.append_message(_user("m" * 40))
        session.append_message(_assistant("n" * 8))
        u3 = session.append_message(_user("p" * 40))
        session.append_message(_assistant("q" * 8))

        view, calibration = _view_and_calibration(session)
        entries = view.message_entries
        i3 = _entry_index(view, u3)
        # observed 1200 over a measured denominator of 12 scales estimates by
        # 100x: suffix(u3) = 1200 fits a 2000 budget, suffix(u2) = 2400 does not.
        plan = _prepare(session, keep_recent_tokens=2_000)

        assert plan.retention.kept_from_entry_id == u3
        assert plan.retention.summary_messages == tuple(entry.message for entry in entries[:i3])
        # Full-view calibration applied once to the prefix: the four prefix
        # messages estimate 24 raw -> 2400 scaled. Charging the retained
        # suffix would record 3600 instead.
        assert plan.budget.input_estimate == 2_400 + estimate_text_tokens(SUMMARIZATION_PROMPT)
        assert plan.prompt == SUMMARIZATION_PROMPT
        assert calibration.estimate_view(plan.retention.summary_messages) == 2_400

    def test_system_prompt_and_tools_charged_once_in_estimate(self):
        session = Session.in_memory()
        session.append_message(_user("x" * 40))
        session.append_message(_assistant("y" * 8, usage=Usage(input_tokens=1200)))
        session.append_message(_user("m" * 40))
        session.append_message(_assistant("n" * 8))
        u3 = session.append_message(_user("p" * 40))
        session.append_message(_assistant("q" * 8))

        system_prompt = "s" * 400
        tools = [
            ToolDefinition(name="read", description="Read a file", parameters={"type": "object"})
        ]
        view, calibration = _view_and_calibration(
            session, system_prompt=system_prompt, tools=tools
        )
        entries = view.message_entries
        i3 = _entry_index(view, u3)
        plan = _prepare(session, keep_recent_tokens=150, system_prompt=system_prompt, tools=tools)

        assert plan.retention.kept_from_entry_id == u3
        assert plan.retention.summary_messages == tuple(entry.message for entry in entries[:i3])
        # overhead + prefix history go through one calibration ceiling; the
        # exact instruction is added unscaled afterwards.
        overhead = estimate_text_tokens(system_prompt) + estimate_tool_tokens(tools)
        raw = overhead + estimate_history_tokens(plan.retention.summary_messages)
        denominator = overhead + estimate_history_tokens(view.messages[:2])
        expected_view_estimate = (raw * 1200 + denominator - 1) // denominator
        assert plan.budget.input_estimate == expected_view_estimate + estimate_text_tokens(
            plan.prompt
        )
        assert plan.budget.input_estimate == (
            calibration.estimate_view(plan.retention.summary_messages)
            + estimate_text_tokens(plan.prompt)
        )

    def test_scaled_overhead_binds_retention_budget(self):
        session = Session.in_memory()
        session.append_message(_user("x" * 40))
        session.append_message(_assistant("y" * 8, usage=Usage(input_tokens=5700)))
        session.append_message(_user("m" * 40))
        session.append_message(_assistant("n" * 8))
        u3 = session.append_message(_user("p" * 40))
        session.append_message(_assistant("q" * 8))
        system_prompt = "s" * 180  # 45 raw overhead tokens

        view = build_compacted_view(session.active_entries)
        calibration = calibrate_context(
            session.active_entries, view.messages, system_prompt=system_prompt
        )
        # observed 5700 over denominator 45 + 12 scales estimates by exactly
        # 100x, so the 45-token system prompt estimates to 4_500.
        assert calibration.estimate_overhead() == 4_500

        # usable = 6000, R = 1000: remaining = 6000 - 4500 - 1000 - 60 = 440
        # binds below window_cap 1800. Zero or unscaled (45) overhead leaves
        # 1800 as the bound instead.
        keep = retained_turn_budget(
            context_window=8_000,
            max_output_tokens=2_000,
            provider_max_tokens=1_000,
            buffer_tokens=3_000,
            keep_recent_tokens=100_000,
            overhead_tokens=calibration.estimate_overhead(),
        )
        assert keep == 440
        for overhead in (0, 45):
            assert (
                retained_turn_budget(
                    context_window=8_000,
                    max_output_tokens=2_000,
                    provider_max_tokens=1_000,
                    buffer_tokens=3_000,
                    keep_recent_tokens=100_000,
                    overhead_tokens=overhead,
                )
                == 1_800
            )

        plan = _prepare(
            session,
            context_window=8_000,
            max_output_tokens=2_000,
            provider_max_tokens=1_000,
            buffer_tokens=3_000,
            keep_recent_tokens=100_000,
            system_prompt=system_prompt,
        )

        # keep_budget 440 < scaled suffix(u3) = 1200 -> nothing is retained.
        # The mutant budgets (1800) would cut at u3: 1200 fits, 2400 does not.
        assert plan.retention == select_recent_context(view, calibration, keep)
        assert plan.retention.kept_from_entry_id is None
        assert plan.retention.summary_messages == tuple(view.messages)
        assert select_recent_context(view, calibration, 1_800).kept_from_entry_id == u3

    @pytest.mark.parametrize("compacted", [False, True])
    def test_exact_instruction_charged_for_both_prompts(self, compacted: bool):
        session = Session.in_memory()
        if compacted:
            session.append_message(_user("old"))
            session.append_compaction(summary="s", kept_from_entry_id=None, tokens_before=1)
        # A large history keeps summary_output_cap above 1_000 so the budget
        # limb (window - input_estimate - 256) is the binding minimum below.
        session.append_message(_user("q" * 16_000))
        session.append_message(_assistant("a" * 16_000))

        view, calibration = _view_and_calibration(session)
        plan = _prepare(session, keep_recent_tokens=0)

        expected_prompt = UPDATE_SUMMARIZATION_PROMPT if compacted else SUMMARIZATION_PROMPT
        assert plan.prompt == expected_prompt
        assert plan.retention.summary_messages == tuple(view.messages)
        assert plan.budget.input_estimate == (
            calibration.estimate_view(plan.retention.summary_messages)
            + estimate_text_tokens(expected_prompt)
        )
        # The output clamp exposes the exact instruction inside input_estimate.
        window = plan.budget.input_estimate + 256 + 1_000
        tight = _prepare(session, keep_recent_tokens=0, context_window=window)
        cap = summary_output_cap(window, 16_384, 20_000)
        assert cap > 1_000
        assert tight.budget.max_tokens == min(cap, 1_000)

    def test_suffix_exclusion_changes_recorded_cap(self):
        session = Session.in_memory()
        session.append_message(_user("a" * 4000))
        session.append_message(_assistant("b" * 4000))
        session.append_message(_user("c" * 4000))
        session.append_message(_assistant("d" * 4000))
        u3 = session.append_message(_user("e" * 200))
        session.append_message(_assistant("f" * 200))

        probe = _prepare(session, keep_recent_tokens=100, context_window=200_000)
        assert probe.retention.kept_from_entry_id == u3
        prefix_input = probe.budget.input_estimate
        suffix_tokens = estimate_history_tokens(probe.retention.retained_messages)
        assert suffix_tokens == 100

        # Leave only 40 tokens of output room. Charging the retained suffix
        # (100 tokens) to the request would push input_estimate past the
        # window and record max_tokens=None instead of 40.
        window = prefix_input + 256 + 40
        plan = _prepare(session, keep_recent_tokens=100, context_window=window)

        assert plan.retention.kept_from_entry_id == u3
        assert plan.budget.input_estimate == prefix_input
        assert plan.budget.max_tokens == 40
        assert window - (prefix_input + suffix_tokens) - 256 <= 0

    def test_unknown_window_falls_back_to_no_retention_and_no_cap(self):
        session = Session.in_memory()
        session.append_message(_user("first"))
        session.append_message(_assistant("one"))
        session.append_message(_user("second"))
        session.append_message(_assistant("two"))

        view, _ = _view_and_calibration(session)
        plan = _prepare(session, context_window=None, keep_recent_tokens=10_000)

        assert plan.retention.kept_from_entry_id is None
        assert plan.retention.summary_messages == tuple(view.messages)
        assert plan.budget.max_tokens is None
        assert plan.budget.output_cap == 16_384

    def test_exhausted_window_returns_none_max_tokens(self):
        session = Session.in_memory()
        session.append_message(_user("hi"))
        session.append_message(_assistant("hello"))

        probe = _prepare(session, keep_recent_tokens=0, context_window=200_000)
        window = probe.budget.input_estimate + 256
        exhausted = _prepare(session, keep_recent_tokens=0, context_window=window)
        assert exhausted.budget.max_tokens is None
        boundary = _prepare(session, keep_recent_tokens=0, context_window=window + 1)
        assert boundary.budget.max_tokens == 1

    def test_tiny_window_disables_retention_and_output_cap(self):
        session = Session.in_memory()
        session.append_message(_user("first"))
        session.append_message(_assistant("one"))
        session.append_message(_user("second"))
        session.append_message(_assistant("two"))

        view, _ = _view_and_calibration(session)
        plan = _prepare(session, context_window=100, keep_recent_tokens=10_000)

        assert plan.retention.kept_from_entry_id is None
        assert plan.retention.summary_messages == tuple(view.messages)
        assert plan.budget.max_tokens is None

    def test_matches_calculate_request_budget_for_same_partition(self):
        session = Session.in_memory()
        session.append_message(_user("first"))
        session.append_message(_assistant("one"))
        session.append_message(_user("second"))
        session.append_message(_assistant("two"))
        u3 = session.append_message(_user("third"))
        session.append_message(_assistant("three"))

        view, calibration = _view_and_calibration(session)
        entries = view.message_entries
        i3 = _entry_index(view, u3)
        keep = _suffix_estimate(calibration, entries, i3)
        plan = _prepare(session, keep_recent_tokens=keep)

        expected = calculate_request_budget(
            active_entries=session.active_entries,
            view_messages=view.messages,
            selected_messages=plan.retention.summary_messages,
            instruction=plan.prompt,
            context_window=200_000,
            provider_max_tokens=16_384,
            buffer_tokens=20_000,
        )
        assert plan.budget == expected

        # No-retention plans price the full view through the same path.
        plan_full = _prepare(session, keep_recent_tokens=0)
        expected_full = calculate_request_budget(
            active_entries=session.active_entries,
            view_messages=view.messages,
            instruction=plan_full.prompt,
            context_window=200_000,
            provider_max_tokens=16_384,
            buffer_tokens=20_000,
        )
        assert plan_full.budget == expected_full

    def test_offline_and_leaves_session_untouched(self, monkeypatch):
        session = Session.in_memory()
        session.append_message(_user("first"))
        session.append_message(_assistant("one"))
        session.append_message(_user("second"))
        session.append_message(_assistant("two"))

        before = [entry.model_dump_json() for entry in session.active_entries]

        def _forbidden(*args, **kwargs):
            raise AssertionError("provider or persistence call during prepare_compaction")

        monkeypatch.setattr(Session, "_persist_entry", _forbidden)
        monkeypatch.setattr(Session, "ensure_persisted", _forbidden)
        monkeypatch.setattr(BaseProvider, "stream", _forbidden)

        plan = _prepare(session, keep_recent_tokens=10_000)

        assert plan.retention.kept_from_entry_id is None
        assert [entry.model_dump_json() for entry in session.active_entries] == before
