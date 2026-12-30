import pytest

from kon.core.token_estimation import (
    estimate_history_tokens,
    estimate_message_tokens,
    estimate_text_tokens,
    estimate_tool_tokens,
    estimate_view_tokens,
)
from kon.core.types import (
    AssistantMessage,
    ImageContent,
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


@pytest.mark.parametrize(("observed", "full", "suffix"), [(1, 3, 2), (8, 8, 6)])
def test_view_and_suffix_share_calibration_floor(observed, full, suffix):
    session = Session.in_memory()
    session.append_message(UserMessage(content="hi"))
    session.append_message(
        AssistantMessage(content=[TextContent(text="hello")], usage=Usage(input_tokens=observed))
    )
    assert estimate_view_tokens(session.messages, session.active_entries) == full
    assert estimate_view_tokens(session.messages, session.active_entries, suffix_start=1) == suffix
    assert estimate_view_tokens([], session.active_entries) == 0


def test_unmeasured_tail_is_charged_once():
    session = Session.in_memory()
    session.append_message(UserMessage(content="hi"))
    session.append_message(
        AssistantMessage(
            content=[TextContent(text="ok")],
            usage=Usage(
                input_tokens=1, output_tokens=2, cache_read_tokens=3, cache_write_tokens=4
            ),
        )
    )
    session.append_message(
        ToolResultMessage(tool_call_id="1", tool_name="read", content=[TextContent(text="12345")])
    )
    session.append_message(AssistantMessage(content=[TextContent(text="oops")], usage=None))
    session.append_message(UserMessage(content="go"))
    view, entries = session.messages, session.active_entries
    assert estimate_view_tokens(view, entries) == 14
    assert estimate_view_tokens(view, entries, suffix_start=1) == 9
    assert estimate_view_tokens(view, entries, suffix_start=2) == 4
    assert estimate_view_tokens(view, entries, suffix_start=4) == 1


def test_retained_and_other_branch_usage_cannot_calibrate_view():
    session = Session.in_memory()
    old = AssistantMessage(content=[TextContent(text="old")], usage=Usage(input_tokens=999))
    kept = session.append_message(old)
    session.append_compaction(summary="summary", first_kept_entry_id=kept, tokens_before=999)
    fork = session.leaf_id
    session.append_message(AssistantMessage(content=[], usage=Usage(input_tokens=777)))
    session.move_to(fork)
    session.append_message(UserMessage(content="new"))
    view = [old, *session.messages]
    assert estimate_view_tokens(view, session.active_entries) == estimate_history_tokens(view)
    session.append_message(AssistantMessage(content=[], usage=Usage(input_tokens=100)))
    assert estimate_view_tokens(session.messages, session.active_entries) == 100


def test_zero_length_measured_prefix_uses_heuristic():
    session = Session.in_memory()
    session.append_message(AssistantMessage(content=[], usage=Usage(input_tokens=100)))
    session.append_message(UserMessage(content="new"))
    assert estimate_view_tokens(session.messages, session.active_entries) == 1
