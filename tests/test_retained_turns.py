from copy import deepcopy
from dataclasses import replace
from unittest.mock import patch

import pytest

from kon.core.compaction import retained_turn_budget, select_retained_turns
from kon.core.token_estimation import ContextCalibration, calibrate_context
from kon.core.types import (
    AssistantMessage,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from kon.llm.base import BaseProvider
from kon.session import Session


def _turn(session: Session, tokens: int) -> str:
    entry_id = session.append_message(UserMessage(content="x" * (4 * (tokens - 1))))
    session.append_message(AssistantMessage(content=[TextContent(text="ok")]))
    return entry_id


@pytest.mark.parametrize("previous", [False, True])
@pytest.mark.parametrize(
    ("limit", "cut"), [(9, 2), (8, 4), (4, 4), (3, None), (21, None), (0, None), (-1, None)]
)
def test_partition(previous: bool, limit: int, cut: int | None):
    session = Session.create(".", persist=False)
    if previous:
        _turn(session, 30)
    first = _turn(session, 12)
    _turn(session, 5)
    if previous:
        session.append_compaction("previous summary", 42, kept_from_entry_id=first)
    _turn(session, 4)

    view = session.compacted_view
    before = deepcopy(view)
    calibration = calibrate_context(session.active_entries, view.messages, system_prompt="system")
    budget = retained_turn_budget(
        context_window=4096,
        max_output_tokens=512,
        provider_max_tokens=512,
        buffer_tokens=512,
        keep_recent_tokens=limit,
        overhead_tokens=calibration.estimate_overhead(),
    )
    with (
        patch.object(Session, "_persist_entry") as persist,
        patch.object(BaseProvider, "stream") as stream,
    ):
        plan = select_retained_turns(
            view, calibration=calibration, keep_budget=limit if limit < 0 else budget
        )
        persist.assert_not_called()
        stream.assert_not_called()
    assert view == before
    assert session.compacted_view == before
    entries = before.message_entries
    assert plan.kept_from_entry_id == (entries[cut].id if cut is not None else None)
    suffix = [] if cut is None else [e.message for e in entries[cut:]]
    assert plan.summary_input == [*before.summary_messages, *(e.message for e in entries[:cut])]
    assert plan.summary_input + suffix == before.messages


def test_round_calibrated_suffix_once():
    session = Session.create(".", persist=False)
    _turn(session, 2)
    kept = session.append_message(UserMessage(content="ask"))
    session.append_message(
        AssistantMessage(content=[TextContent(text="ok")], usage=Usage(input_tokens=6))
    )
    view = session.compacted_view
    calibration = calibrate_context(session.active_entries, view.messages)
    # 2 * 1.5 = 3, whereas rounding each message would cost 4.
    assert (
        select_retained_turns(view, calibration=calibration, keep_budget=3).kept_from_entry_id
        == kept
    )
    assert (
        select_retained_turns(view, calibration=calibration, keep_budget=2).summary_input
        == view.messages
    )


@pytest.mark.parametrize("kind", ["empty", "summary", "assistant"])
def test_no_user_boundary(kind: str):
    session = Session.create(".", persist=False)
    if kind == "summary":
        session.append_compaction("previous", 10)
    elif kind == "assistant":
        session.append_message(AssistantMessage(content=[TextContent(text="hello")]))
    view = session.compacted_view
    plan = select_retained_turns(
        view, calibration=calibrate_context(session.active_entries, view.messages), keep_budget=100
    )
    assert plan.kept_from_entry_id is None
    assert plan.summary_input == view.messages


def _tool_result() -> ToolResultMessage:
    return ToolResultMessage(
        tool_call_id="call", tool_name="read", content=[TextContent(text="data")]
    )


def test_preserve_thinking_and_tools_on_either_side():
    session = Session.create(".", persist=False)
    _turn(session, 10)
    tool_turn = session.append_message(UserMessage(content="read"))
    session.append_message(
        AssistantMessage(
            content=[
                ThinkingContent(thinking="plan", signature="signed"),
                ToolCall(id="call", name="read", arguments={}),
            ]
        )
    )
    session.append_message(_tool_result())
    session.append_message(AssistantMessage(content=[TextContent(text="done")]))
    last = _turn(session, 2)
    view = session.compacted_view
    calibration = calibrate_context(session.active_entries, view.messages)
    cost = calibration.estimate_messages(view.messages[2:])
    for budget, expected, cut in [(cost, tool_turn, 2), (cost - 1, last, 6)]:
        plan = select_retained_turns(view, calibration=calibration, keep_budget=budget)
        assert plan.kept_from_entry_id == expected
        assert plan.summary_input == view.messages[:cut]
        assert plan.summary_input + view.messages[cut:] == view.messages


@pytest.mark.parametrize("bad_id", ["", "duplicate"])
def test_invalid_prefix_id_rejects_even_a_fitting_suffix(bad_id: str):
    session = Session.create(".", persist=False)
    _turn(session, 12)
    last = _turn(session, 4)
    view = session.compacted_view
    view.message_entries[0].id = last if bad_id else ""
    with pytest.raises(ValueError, match="entry IDs"):
        select_retained_turns(
            view,
            calibration=calibrate_context(session.active_entries, view.messages),
            keep_budget=4,
        )


def test_invalid_estimate_after_fitting_candidate():
    session = Session.create(".", persist=False)
    _turn(session, 12)
    _turn(session, 4)
    view = session.compacted_view
    calibration = calibrate_context(session.active_entries, view.messages)
    with (
        patch.object(ContextCalibration, "scale_tokens", side_effect=[4, -1]),
        pytest.raises(ValueError, match="estimate"),
    ):
        select_retained_turns(view, calibration=calibration, keep_budget=4)


def test_incomplete_summary_pair():
    session = Session.create(".", persist=False)
    session.append_compaction("previous", 10)
    view = session.compacted_view
    with pytest.raises(ValueError, match="summary pair"):
        select_retained_turns(
            replace(view, summary_messages=view.summary_messages[:1]),
            calibration=calibrate_context(session.active_entries, view.messages),
            keep_budget=4,
        )


def test_reject_cut_between_call_and_result():
    session = Session.create(".", persist=False)
    session.append_message(UserMessage(content="read"))
    session.append_message(
        AssistantMessage(content=[ToolCall(id="call", name="read", arguments={})])
    )
    session.append_message(UserMessage(content="next"))
    session.append_message(_tool_result())
    view = session.compacted_view
    with pytest.raises(ValueError, match="matching call"):
        select_retained_turns(
            view,
            calibration=calibrate_context(session.active_entries, view.messages),
            keep_budget=2,
        )
