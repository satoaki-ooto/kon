import pytest

from kon.core.token_estimation import (
    estimate_history_tokens,
    estimate_message_tokens,
    estimate_text_tokens,
    estimate_tool_tokens,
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
