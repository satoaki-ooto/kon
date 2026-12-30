import pytest

from kon.core.token_estimation import (
    calibrate_context,
    estimate_history_tokens,
    estimate_message_tokens,
    estimate_text_tokens,
    estimate_tool_tokens,
    latest_interval_usage,
)
from kon.core.types import (
    AssistantMessage,
    ImageContent,
    StopReason,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolDefinition,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from kon.session import Session


@pytest.mark.parametrize(
    ("text", "expected"), [("", 0), ("a", 1), ("abcd", 1), ("abcde", 2), ("日本語🙂", 1)]
)
def test_user_text_rounds_up_by_character(text: str, expected: int):
    assert estimate_message_tokens(UserMessage(content=text)) == expected


def test_empty_content_and_history():
    assert estimate_message_tokens(UserMessage(content=[])) == 0
    assert estimate_message_tokens(AssistantMessage(content=[])) == 0
    assert (
        estimate_message_tokens(ToolResultMessage(tool_call_id="1", tool_name="read", content=[]))
        == 0
    )
    assert estimate_history_tokens([]) == 0


def test_user_images_cost_a_fixed_amount_and_text_rounds_once():
    message = UserMessage(
        content=[
            TextContent(text="a"),
            ImageContent(data="YQ==", mime_type="image/png"),
            TextContent(text="bcd"),
            ImageContent(data="AAAA" * 10_000, mime_type="image/jpeg"),
        ]
    )
    assert estimate_message_tokens(message) == 1 + 2 * 1_600


def test_assistant_counts_thinking_text_tool_name_and_compact_json_arguments():
    message = AssistantMessage(
        content=[
            ThinkingContent(thinking="plan", signature="opaque signature"),
            TextContent(text="ok"),
            ToolCall(id="call_1", name="read", arguments={"path": "日本語"}),
        ],
        usage=Usage(input_tokens=10_000),
    )
    # plan + ok + read + {"path":"日本語"} = 24 characters.
    assert estimate_message_tokens(message) == 6


def test_tool_result_counts_only_returned_content():
    message = ToolResultMessage(
        tool_call_id="call_1",
        tool_name="read",
        content=[TextContent(text="error"), ImageContent(data="YQ==", mime_type="image/png")],
        ui_summary="Failed to read image",
        ui_details="Details for the UI",
        is_error=True,
    )
    assert estimate_message_tokens(message) == 2 + 1_600


def test_history_adds_individually_rounded_messages():
    messages = [
        UserMessage(content="a"),
        AssistantMessage(content=[ToolCall(id="1", name="run", arguments={})]),
        ToolResultMessage(tool_call_id="1", tool_name="run", content=[TextContent(text="ok")]),
    ]
    assert estimate_history_tokens(messages) == 1 + 2 + 1


def test_system_text_is_independent_of_messages():
    assert estimate_text_tokens(None) == 0
    assert estimate_text_tokens("") == 0
    assert estimate_text_tokens("Be brief.") == 3


def test_tool_definitions_include_name_description_and_schema():
    assert estimate_tool_tokens(None) == 0
    assert estimate_tool_tokens([]) == 0
    # Each compact JSON definition is 65 characters, including the two Japanese characters.
    read = ToolDefinition(name="read", description="読む", parameters={"type": "object"})
    edit = ToolDefinition(name="edit", description="編集", parameters={"type": "object"})
    assert estimate_tool_tokens([read]) == 17
    assert estimate_tool_tokens([read, edit]) == 34


# ---------------------------------------------------------------------------
# latest_interval_usage
# ---------------------------------------------------------------------------


def test_latest_interval_usage_sums_all_four_token_fields():
    session = Session.in_memory()
    session.append_message(UserMessage(content="hi"))
    session.append_message(
        AssistantMessage(
            content=[TextContent(text="ok")],
            usage=Usage(
                input_tokens=10, output_tokens=20, cache_read_tokens=30, cache_write_tokens=40
            ),
        )
    )
    assert latest_interval_usage(session.active_entries) == Usage(
        input_tokens=10, output_tokens=20, cache_read_tokens=30, cache_write_tokens=40
    )


def test_latest_interval_usage_skips_missing_and_zero_usage():
    session = Session.in_memory()
    session.append_message(UserMessage(content="hi"))
    session.append_message(
        AssistantMessage(content=[TextContent(text="usable")], usage=Usage(input_tokens=50))
    )
    session.append_message(AssistantMessage(content=[TextContent(text="zero")], usage=Usage()))
    session.append_message(
        AssistantMessage(
            content=[TextContent(text="interrupted")],
            usage=None,
            stop_reason=StopReason.INTERRUPTED,
        )
    )
    assert latest_interval_usage(session.active_entries) == Usage(input_tokens=50)


def test_latest_interval_usage_stops_at_latest_compaction():
    session = Session.in_memory()
    session.append_message(UserMessage(content="old"))
    session.append_message(
        AssistantMessage(content=[TextContent(text="old")], usage=Usage(input_tokens=999))
    )
    session.append_compaction(
        summary="sum", first_kept_entry_id=session.leaf_id or "", tokens_before=999
    )
    # Pre-compaction usage must not leak into the fresh interval.
    assert latest_interval_usage(session.active_entries) is None
    # A usage-less assistant after compaction still finds nothing before it.
    session.append_message(UserMessage(content="new"))
    session.append_message(AssistantMessage(content=[TextContent(text="zero")], usage=Usage()))
    assert latest_interval_usage(session.active_entries) is None
    session.append_message(
        AssistantMessage(content=[TextContent(text="new")], usage=Usage(input_tokens=7))
    )
    assert latest_interval_usage(session.active_entries) == Usage(input_tokens=7)


def test_latest_interval_usage_ignores_sibling_branches():
    session = Session.in_memory()
    session.append_message(UserMessage(content="base"))
    fork_id = session.leaf_id
    # The sibling branch carries high usage that must never be inherited.
    session.append_message(
        AssistantMessage(content=[TextContent(text="sibling")], usage=Usage(input_tokens=9999))
    )
    session.move_to(fork_id)
    session.append_message(UserMessage(content="active"))
    assert latest_interval_usage(session.active_entries) is None

    # The active branch's lower positive usage wins over the sibling's higher one.
    session.append_message(
        AssistantMessage(content=[TextContent(text="active")], usage=Usage(input_tokens=10))
    )
    assert latest_interval_usage(session.active_entries) == Usage(input_tokens=10)


# ---------------------------------------------------------------------------
# calibrate_context / ContextCalibration
# ---------------------------------------------------------------------------


def test_calibrate_context_above_floor_scales_views_and_suffixes():
    session = Session.in_memory()
    session.append_message(UserMessage(content="hi"))  # 1 token
    session.append_message(
        AssistantMessage(content=[TextContent(text="ok")], usage=Usage(input_tokens=10))
    )  # 1 token -> D = 2, O = 10 -> scale 5
    cal = calibrate_context(session.active_entries, session.messages)
    assert cal.observed_tokens == 10
    assert cal.denominator_tokens == 2
    # The whole measured view estimate lands exactly on observed_tokens.
    assert cal.estimate_view() == 10
    assert cal.estimate_messages([UserMessage(content="hi")]) == 5
    assert cal.estimate_messages(session.messages) == 10
    assert cal.estimate_view(session.messages[:1]) == 5
    assert cal.estimate_overhead() == 0


@pytest.mark.parametrize("observed", [1, 2])
def test_calibrate_context_at_or_below_floor_uses_heuristic(observed: int):
    session = Session.in_memory()
    session.append_message(UserMessage(content="hi"))
    session.append_message(
        AssistantMessage(content=[TextContent(text="ok")], usage=Usage(input_tokens=observed))
    )
    # D = 2; observed <= D clamps scale to the 1.0 floor.
    cal = calibrate_context(session.active_entries, session.messages)
    assert cal.observed_tokens == observed
    assert cal.denominator_tokens == 2
    assert cal.estimate_view() == 2
    assert cal.estimate_messages(session.messages) == 2
    assert cal.estimate_view(session.messages[:1]) == 1


def test_calibrate_context_uses_exact_integer_ceiling():
    session = Session.in_memory()
    session.append_message(UserMessage(content="x" * 28))  # 7 tokens
    session.append_message(AssistantMessage(content=[], usage=Usage(input_tokens=29)))
    # D = 7, O = 29: float math gives 7 * (29 / 7) == 29.000000000000004, which a
    # naive ceil() would round up to 30. The integer ceiling must return 29.
    cal = calibrate_context(session.active_entries, session.messages)
    assert cal.estimate_messages(session.messages[:1]) == 29
    assert cal.estimate_view() == 29
    # Non-integral ratios still round up: 8 tokens -> ceil(8 * 29 / 7) == 34.
    suffix = [UserMessage(content="x" * 28), UserMessage(content="y")]
    assert cal.estimate_messages(suffix) == 34


def test_calibrate_context_without_usable_usage_uses_heuristic():
    session = Session.in_memory()
    session.append_message(UserMessage(content="hi"))
    session.append_message(AssistantMessage(content=[TextContent(text="ok")], usage=None))
    session.append_message(AssistantMessage(content=[TextContent(text="?")], usage=Usage()))
    cal = calibrate_context(session.active_entries, session.messages)
    assert cal.observed_tokens == 0
    assert cal.denominator_tokens == 0
    expected = estimate_history_tokens(session.messages)
    assert cal.estimate_view() == expected
    assert cal.estimate_messages(session.messages) == expected
    assert cal.estimate_view(session.messages[:1]) == 1


def test_calibrate_context_empty_view_uses_heuristic():
    session = Session.in_memory()
    session.append_message(AssistantMessage(content=[], usage=Usage(input_tokens=100)))
    cal = calibrate_context(session.active_entries, [])
    assert cal.observed_tokens == 100
    assert cal.denominator_tokens == 0
    assert cal.estimate_view() == 0
    assert cal.estimate_view([]) == 0
    assert cal.estimate_messages([]) == 0


def test_calibrate_context_zero_measured_denominator_uses_heuristic():
    session = Session.in_memory()
    session.append_message(UserMessage(content=""))
    session.append_message(AssistantMessage(content=[], usage=Usage(input_tokens=50)))
    # The measured prefix estimates to zero tokens, so there is no denominator.
    cal = calibrate_context(session.active_entries, session.messages)
    assert cal.observed_tokens == 50
    assert cal.denominator_tokens == 0
    assert cal.estimate_view() == 0
    assert cal.estimate_messages(session.messages) == 0


def test_calibrate_context_counts_unmeasured_tail_once():
    session = Session.in_memory()
    session.append_message(UserMessage(content="hi"))  # 1 token
    session.append_message(
        AssistantMessage(
            content=[ToolCall(id="c1", name="read", arguments={"path": "f"})],
            usage=Usage(input_tokens=10),
        )
    )  # 4 tokens -> measured prefix D = 5, O = 10 -> scale 2
    session.append_message(
        ToolResultMessage(tool_call_id="c1", tool_name="read", content=[TextContent(text="12345")])
    )  # 2 tokens, unmeasured
    session.append_message(AssistantMessage(content=[TextContent(text="more")], usage=None))  # 1
    session.append_message(UserMessage(content="go"))  # 1

    view = session.messages
    cal = calibrate_context(session.active_entries, view)
    # The three messages after the observation stay out of the denominator and
    # are charged exactly once: ceil(9 * 10 / 5) == 18 == 10 + ceil(4 * 10 / 5).
    assert cal.denominator_tokens == 5
    assert cal.estimate_view() == 18
    assert cal.estimate_messages(view[2:]) == 8
    assert cal.estimate_messages(view[:2]) == 10


def test_calibrate_context_counts_prompt_overhead_once():
    session = Session.in_memory()
    session.append_message(UserMessage(content="hi"))  # 1 token
    session.append_message(AssistantMessage(content=[], usage=Usage(input_tokens=100)))
    system_prompt = "s" * 40  # 10 tokens
    tools = [ToolDefinition(name="read", description="d" * 36, parameters={})]
    overhead = estimate_text_tokens(system_prompt) + estimate_tool_tokens(tools)
    view = session.messages  # measured history = 1 token

    calibrated = calibrate_context(
        session.active_entries, view, system_prompt=system_prompt, tools=tools
    )
    plain = calibrate_context(session.active_entries, view)
    # Overhead joins the denominator so the ratio is not inflated by it.
    assert overhead > 0
    assert calibrated.denominator_tokens == overhead + 1
    assert plain.denominator_tokens == 1
    # The full view estimate lands on observed_tokens: overhead is already
    # inside the measurement and is never added on top a second time.
    assert calibrated.estimate_view() == 100
    assert calibrated.estimate_view(view[:1]) == 100
    # A candidate suffix scales only its messages; prompt overhead is excluded
    # and the suffix ratio is not inflated by it either.
    suffix = [UserMessage(content="hi")]
    denominator = overhead + 1
    assert calibrated.estimate_messages(suffix) == (100 + denominator - 1) // denominator
    assert plain.estimate_messages(suffix) == 100
    assert calibrated.estimate_overhead() == (overhead * 100 + denominator - 1) // denominator


def test_calibrate_context_ignores_retained_usage_before_fresh_observation():
    session = Session.in_memory()
    old_user = UserMessage(content="old question")
    old_assistant = AssistantMessage(
        content=[TextContent(text="old answer")], usage=Usage(input_tokens=999)
    )
    session.append_message(old_user)
    session.append_message(old_assistant)
    session.append_compaction(
        summary="sum", first_kept_entry_id=session.leaf_id or "", tokens_before=999
    )
    session.append_message(UserMessage(content="new question"))
    # A v2-style view may retain pre-compaction messages; their usage is stale
    # and must not calibrate the fresh interval.
    view = [old_user, old_assistant, *session.messages]
    cal = calibrate_context(session.active_entries, view)
    assert cal.observed_tokens == 0
    assert cal.denominator_tokens == 0
    expected = estimate_history_tokens(view)
    assert cal.estimate_view() == expected
    assert cal.estimate_messages(view) == expected


def test_calibrate_context_retained_messages_join_measured_view_after_observation():
    session = Session.in_memory()
    old_user = UserMessage(content="old question")  # 3 tokens
    old_assistant = AssistantMessage(  # 3 tokens
        content=[TextContent(text="old answer")], usage=Usage(input_tokens=999)
    )
    session.append_message(old_user)
    session.append_message(old_assistant)
    session.append_compaction(
        summary="sum", first_kept_entry_id=session.leaf_id or "", tokens_before=999
    )
    session.append_message(UserMessage(content="new question"))  # 3 tokens
    session.append_message(
        AssistantMessage(content=[TextContent(text="new answer")], usage=Usage(input_tokens=38))
    )  # 3 tokens, observed
    session.append_message(
        ToolResultMessage(
            tool_call_id="c1", tool_name="read", content=[TextContent(text="tool output")]
        )
    )  # 3 tokens, unmeasured

    view = [old_user, old_assistant, *session.messages]
    cal = calibrate_context(session.active_entries, view)
    # view = retained pair + synthetic pair + new question + observed answer +
    # tool result (7 messages); the trailing tool result is unmeasured, so the
    # denominator covers the first 6 including the retained pre-compaction pair.
    measured = estimate_history_tokens(view[:6])
    assert cal.observed_tokens == 38
    assert cal.denominator_tokens == measured == 19
    # ceil(22 * 38 / 19) == 44 == 38 + ceil(3 * 38 / 19); the retained messages
    # sit inside the measured prefix rather than being dropped or double-counted.
    assert cal.estimate_view() == 44
    assert cal.estimate_messages([view[-1]]) == 6
    assert cal.estimate_messages(view[:6]) == 38


def test_calibrate_context_uses_only_active_branch_entries():
    session = Session.in_memory()
    session.append_message(UserMessage(content="base"))
    fork_id = session.leaf_id
    session.append_message(
        AssistantMessage(content=[TextContent(text="sib")], usage=Usage(input_tokens=9999))
    )
    session.move_to(fork_id)
    session.append_message(UserMessage(content="hi"))

    view = session.messages
    uncalibrated = calibrate_context(session.active_entries, view)
    assert uncalibrated.observed_tokens == 0
    assert uncalibrated.estimate_view() == estimate_history_tokens(view)

    session.append_message(
        AssistantMessage(content=[TextContent(text="ok")], usage=Usage(input_tokens=10))
    )
    view = session.messages
    cal = calibrate_context(session.active_entries, view)
    assert cal.observed_tokens == 10
    assert cal.denominator_tokens == estimate_history_tokens(view)
    assert cal.estimate_view() == 10
