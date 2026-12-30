import json

import pytest

from kon.core.types import (
    AssistantMessage,
    StopReason,
    TextContent,
    ThinkingContent,
    ToolCall,
    Usage,
    UserMessage,
)
from kon.session import (
    CompactionEntry,
    CustomMessageEntry,
    MessageEntry,
    ModelChangeEntry,
    Session,
    SessionInfoEntry,
    ThinkingLevelChangeEntry,
)


@pytest.fixture
def user_message():
    return UserMessage(content="Hello, how are you?")


@pytest.fixture
def assistant_message():
    return AssistantMessage(
        content=[TextContent(text="I'm doing well, thanks!")],
        usage=Usage(input_tokens=10, output_tokens=5),
        stop_reason=StopReason.STOP,
    )


@pytest.fixture
def thinking_message():
    return AssistantMessage(
        content=[
            ThinkingContent(thinking="Let me think about this...", signature=None),
            TextContent(text="Here's my answer."),
        ],
        usage=Usage(input_tokens=10, output_tokens=15),
        stop_reason=StopReason.STOP,
    )


def test_round_trip_basic_messages(tmp_path, user_message, assistant_message, monkeypatch):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)

    # Create session
    session = Session.create("/test/project", system_prompt="test system prompt")

    # Append messages
    msg1_id = session.append_message(user_message)
    msg2_id = session.append_message(assistant_message)

    assert msg1_id != msg2_id
    assert session.leaf_id == msg2_id

    # Save to disk (should happen automatically)
    assert session.session_file is not None
    assert session.session_file.exists()

    # Load session
    assert session.session_file is not None
    loaded_session = Session.load(session.session_file)

    # Verify session metadata
    assert loaded_session.id == session.id
    assert loaded_session.cwd == session.cwd
    assert loaded_session.system_prompt == "test system prompt"

    # Verify messages
    assert len(loaded_session.messages) == 2
    assert loaded_session.messages[0].content == user_message.content
    assert loaded_session.messages[1].content == assistant_message.content
    # Type narrowing for AssistantMessage
    assert isinstance(loaded_session.messages[1], AssistantMessage)
    assert loaded_session.messages[1].usage is not None
    assert loaded_session.messages[1].usage.input_tokens == 10
    assert loaded_session.messages[1].usage.output_tokens == 5
    assert loaded_session.messages[1].stop_reason == StopReason.STOP


def test_round_trip_with_thinking(tmp_path, thinking_message, monkeypatch):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)

    session = Session.create("/test/project")
    session.append_message(thinking_message)

    assert session.session_file is not None
    loaded_session = Session.load(session.session_file)

    assert len(loaded_session.messages) == 1
    content = loaded_session.messages[0].content
    assert len(content) == 2
    assert isinstance(content[0], ThinkingContent)
    assert content[0].thinking == "Let me think about this..."
    assert isinstance(content[1], TextContent)


def test_round_trip_all_entry_types(tmp_path, monkeypatch):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)

    session = Session.create("/test/project")

    # Add various entry types
    msg_id = session.append_message(UserMessage(content="Test message"))
    session.append_thinking_level_change("high")
    session.append_model_change("openai", "gpt-4")
    session.append_compaction(
        summary="Compacted session",
        kept_from_entry_id=msg_id,
        tokens_before=1000,
        details={"removed": 5},
    )
    session.append_custom_message("error", "Something went wrong")
    info_id = session.append_session_info("My Test Session")
    # Add assistant message to trigger persistence
    session.append_message(AssistantMessage(content=[TextContent(text="Response")]))

    # Verify in-memory state
    assert len(session.entries) == 7
    assert session.leaf_id != info_id  # Assistant message is now the leaf

    # Load and verify
    assert session.session_file is not None
    loaded_session = Session.load(session.session_file)

    assert len(loaded_session.entries) == 7

    # Check each entry type
    entries = loaded_session.entries
    assert isinstance(entries[0], MessageEntry)
    assert isinstance(entries[1], ThinkingLevelChangeEntry)
    assert entries[1].thinking_level == "high"
    assert isinstance(entries[2], ModelChangeEntry)
    assert entries[2].provider == "openai"
    assert entries[2].model_id == "gpt-4"
    assert isinstance(entries[3], CompactionEntry)
    assert entries[3].summary == "Compacted session"
    assert entries[3].kept_from_entry_id == msg_id
    assert entries[3].tokens_before == 1000
    assert entries[3].details == {"removed": 5}
    assert isinstance(entries[4], CustomMessageEntry)
    assert entries[4].custom_type == "error"
    assert entries[4].content == "Something went wrong"
    assert isinstance(entries[5], SessionInfoEntry)
    assert entries[5].name == "My Test Session"
    assert isinstance(entries[6], MessageEntry)
    assert entries[6].message.role == "assistant"


def test_round_trip_parent_id_linking(tmp_path, monkeypatch):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)

    session = Session.create("/test/project")

    # Add messages and verify parent linking
    msg1_id = session.append_message(UserMessage(content="First"))
    msg2_id = session.append_message(AssistantMessage(content=[TextContent(text="Second")]))
    session.append_message(UserMessage(content="Third"))

    # Check parent relationships
    entries = session.entries
    assert entries[0].parent_id is None  # First message has no parent
    assert entries[1].parent_id == msg1_id
    assert entries[2].parent_id == msg2_id

    # Load and verify
    assert session.session_file is not None
    loaded_session = Session.load(session.session_file)

    loaded_entries = loaded_session.entries
    assert loaded_entries[0].parent_id is None
    assert loaded_entries[1].parent_id == msg1_id
    assert loaded_entries[2].parent_id == msg2_id


def test_round_trip_session_properties(tmp_path, monkeypatch):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)

    session = Session.create(
        "/test/project", provider="anthropic", model_id="claude-3-opus", thinking_level="high"
    )

    # Check initial values
    assert session.model == ("anthropic", "claude-3-opus", None)
    assert session.thinking_level == "high"
    assert session.name is None

    # Change values
    session.set_model("openai", "gpt-4")
    session.set_thinking_level("low")
    session.append_session_info("Test Session")

    # Append messages to ensure persistence (need assistant message)
    session.append_message(UserMessage(content="Hello"))
    session.append_message(AssistantMessage(content=[TextContent(text="Response")]))

    # Load and verify
    assert session.session_file is not None
    loaded_session = Session.load(session.session_file)

    assert loaded_session.model == ("openai", "gpt-4", None)
    assert loaded_session.thinking_level == "low"
    assert loaded_session.name == "Test Session"


def test_round_trip_get_entry_by_id(tmp_path, monkeypatch):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)

    session = Session.create("/test/project")

    msg1_id = session.append_message(UserMessage(content="First"))
    msg2_id = session.append_message(UserMessage(content="Second"))
    # Add assistant message to trigger persistence
    session.append_message(AssistantMessage(content=[TextContent(text="Response")]))

    # Load session
    assert session.session_file is not None
    loaded_session = Session.load(session.session_file)

    # Verify retrieval
    entry1 = loaded_session.get_entry(msg1_id)
    entry2 = loaded_session.get_entry(msg2_id)

    assert entry1 is not None
    assert isinstance(entry1, MessageEntry)
    assert entry1.message.content == "First"

    assert entry2 is not None
    assert isinstance(entry2, MessageEntry)
    assert entry2.message.content == "Second"


def test_round_trip_no_persistence_mode(tmp_path, monkeypatch):
    session = Session.create("/test/project", persist=False)

    session.append_message(UserMessage(content="Test"))

    # No file should be created
    assert session.session_file is None

    # Session should still have data in memory
    assert len(session.messages) == 1
    assert session.messages[0].content == "Test"


def test_round_trip_empty_session(tmp_path, monkeypatch):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)

    session = Session.create("/test/project")

    # Empty session shouldn't persist (no assistant message)
    assert session.session_file is not None
    assert not session.session_file.exists()

    # Add a message and check persistence
    session.append_message(UserMessage(content="Test"))
    # Still shouldn't persist (no assistant message yet)
    assert not session.session_file.exists()

    # Add assistant message to trigger persistence
    session.append_message(AssistantMessage(content=[TextContent(text="Response")]))
    assert session.session_file.exists()

    # Load and verify
    assert session.session_file is not None
    loaded_session = Session.load(session.session_file)
    assert len(loaded_session.messages) == 2


def test_round_trip_multiple_messages(tmp_path, monkeypatch):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)

    session = Session.create("/test/project")

    # Add 100 messages
    for i in range(50):
        session.append_message(UserMessage(content=f"User message {i}"))
        session.append_message(
            AssistantMessage(content=[TextContent(text=f"Assistant response {i}")])
        )

    assert len(session.messages) == 100

    # Load and verify all messages
    assert session.session_file is not None
    loaded_session = Session.load(session.session_file)

    assert len(loaded_session.messages) == 100
    for i in range(50):
        assert loaded_session.messages[i * 2].content == f"User message {i}"
        assert loaded_session.messages[i * 2 + 1].content == [
            TextContent(text=f"Assistant response {i}")
        ]


def test_round_trip_with_tool_calls(tmp_path, monkeypatch):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)

    session = Session.create("/test/project")

    # Add assistant message with tool call
    tool_call = ToolCall(id="tool-123", name="bash", arguments={"command": "ls -la"})
    msg = AssistantMessage(
        content=[TextContent(text="I'll list the files:"), tool_call],
        usage=Usage(input_tokens=5, output_tokens=10),
    )
    session.append_message(msg)

    # Load and verify
    assert session.session_file is not None
    loaded_session = Session.load(session.session_file)

    assert len(loaded_session.messages) == 1
    content = loaded_session.messages[0].content
    assert len(content) == 2
    assert isinstance(content[0], TextContent)
    assert content[0].text == "I'll list the files:"
    assert isinstance(content[1], ToolCall)
    assert content[1].id == "tool-123"
    assert content[1].name == "bash"
    assert content[1].arguments == {"command": "ls -la"}


def test_round_trip_session_file_format(tmp_path, monkeypatch):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)

    session = Session.create("/test/project")

    session.append_message(UserMessage(content="Test"))
    session.append_thinking_level_change("high")
    # Add assistant message to trigger persistence
    session.append_message(AssistantMessage(content=[TextContent(text="Response")]))

    # Read file directly
    assert session.session_file is not None
    with open(session.session_file) as f:
        lines = f.readlines()

    # Verify file structure (header + 3 entries)
    assert len(lines) == 4

    # Parse first line should be header
    header_data = json.loads(lines[0])
    assert header_data["type"] == "header"
    assert "id" in header_data
    assert "timestamp" in header_data
    assert header_data["system_prompt"] is None

    # Remaining lines should be entries
    for line in lines[1:]:
        data = json.loads(line)
        assert "type" in data
        assert "id" in data
        assert "timestamp" in data


def test_round_trip_unique_entry_ids(tmp_path, monkeypatch):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)

    session = Session.create("/test/project")

    ids = []
    for i in range(10):
        msg_id = session.append_message(UserMessage(content=f"Message {i}"))
        ids.append(msg_id)
    # Add assistant message to trigger persistence
    session.append_message(AssistantMessage(content=[TextContent(text="Response")]))

    # All IDs should be unique
    assert len(set(ids)) == 10

    # Load and verify IDs match
    assert session.session_file is not None
    loaded_session = Session.load(session.session_file)

    loaded_ids = [e.id for e in loaded_session.entries]
    # We have 11 entries (10 user messages + 1 assistant message)
    assert len(loaded_ids) == 11
    # First 10 should match our user messages
    assert loaded_ids[:10] == ids


def test_round_trip_mixed_content_types(tmp_path, monkeypatch):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)

    session = Session.create("/test/project")

    # User message with simple text
    session.append_message(UserMessage(content="Simple text"))

    # Assistant with thinking + text + tool call
    tool_call = ToolCall(id="tool-1", name="read", arguments={"path": "file.txt"})
    session.append_message(
        AssistantMessage(
            content=[
                ThinkingContent(thinking="I need to read the file"),
                TextContent(text="I'll read the file for you."),
                tool_call,
            ],
            usage=Usage(input_tokens=5, output_tokens=15),
        )
    )

    # Load and verify
    assert session.session_file is not None
    loaded_session = Session.load(session.session_file)

    assert len(loaded_session.messages) == 2

    # First message
    assert loaded_session.messages[0].content == "Simple text"

    # Second message
    content = loaded_session.messages[1].content
    assert len(content) == 3
    assert isinstance(content[0], ThinkingContent)
    assert isinstance(content[1], TextContent)
    assert isinstance(content[2], ToolCall)


def test_round_trip_session_info_property(tmp_path, monkeypatch):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)

    session = Session.create("/test/project")

    # Add initial name
    session.append_session_info("First Name")
    assert session.name == "First Name"

    # Change name
    session.append_session_info("Second Name")
    assert session.name == "Second Name"

    # Add assistant message to trigger persistence
    session.append_message(AssistantMessage(content=[TextContent(text="Response")]))

    # Load and verify last name wins
    assert session.session_file is not None
    loaded_session = Session.load(session.session_file)
    assert loaded_session.name == "Second Name"


def test_round_trip_model_property_changes(tmp_path, monkeypatch):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)

    session = Session.create("/test/project", provider="openai", model_id="gpt-3.5")

    assert session.model == ("openai", "gpt-3.5", None)

    session.set_model("anthropic", "claude-3")
    assert session.model == ("anthropic", "claude-3", None)

    session.set_model("google", "gemini-pro")
    assert session.model == ("google", "gemini-pro", None)

    # Add assistant message to trigger persistence
    session.append_message(AssistantMessage(content=[TextContent(text="Response")]))

    # Load and verify latest model
    assert session.session_file is not None
    loaded_session = Session.load(session.session_file)
    assert loaded_session.model == ("google", "gemini-pro", None)


def test_round_trip_model_base_url_persistence(tmp_path, monkeypatch):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)

    session = Session.create("/test/project", provider="openai", model_id="gpt-3.5")
    session.append_model_change("openai", "custom-model", "http://localhost:8080/v1")
    session.append_message(AssistantMessage(content=[TextContent(text="Response")]))

    assert session.model == ("openai", "custom-model", "http://localhost:8080/v1")

    assert session.session_file is not None
    loaded_session = Session.load(session.session_file)
    assert loaded_session.model == ("openai", "custom-model", "http://localhost:8080/v1")


def test_get_last_assistant_text_ignores_thinking_and_tools():
    session = Session.in_memory("/test/project")
    session.append_message(UserMessage(content="Hello"))
    session.append_message(
        AssistantMessage(
            content=[
                ThinkingContent(thinking="Reasoning..."),
                TextContent(text="Final answer"),
                ToolCall(id="tool-1", name="bash", arguments={"command": "pwd"}),
            ]
        )
    )

    assert session.get_last_assistant_text() == "Final answer"


def test_get_last_assistant_text_returns_none_when_latest_has_no_text():
    session = Session.in_memory("/test/project")
    session.append_message(AssistantMessage(content=[ThinkingContent(thinking="Only thinking")]))

    assert session.get_last_assistant_text() is None


def test_continue_by_id_exact_match(tmp_path, monkeypatch):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)

    session = Session.create("/test/project")
    session.append_message(AssistantMessage(content=[TextContent(text="Response")]))

    resumed = Session.continue_by_id("/test/project", session.id)
    assert resumed.id == session.id


def test_continue_by_id_unique_prefix_match(tmp_path, monkeypatch):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)

    session = Session.create("/test/project")
    session.append_message(AssistantMessage(content=[TextContent(text="Response")]))

    prefix = session.id[:8]
    resumed = Session.continue_by_id("/test/project", prefix)
    assert resumed.id == session.id


def test_load_old_session_without_system_prompt(tmp_path):
    path = tmp_path / "old-session.jsonl"
    path.write_text(
        '{"type":"header","version":1,"id":"old-session","timestamp":"2024-01-01T00:00:00+00:00","cwd":"/test/project"}\n'
        '{"type":"message","id":"msg-1","parent_id":null,"timestamp":"2024-01-01T00:00:01+00:00","message":{"role":"assistant","content":[{"type":"text","text":"Response"}],"stop_reason":"stop"}}\n'
    )

    loaded = Session.load(path)

    assert loaded.id == "old-session"
    assert loaded.system_prompt is None
    assert len(loaded.messages) == 1


def test_ensure_persisted_writes_session_without_assistant(tmp_path, monkeypatch):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)

    session = Session.create("/test/project")
    session.append_custom_message("handoff_backlink", "origin", display=False)

    assert session.session_file is not None
    assert not session.session_file.exists()

    session.ensure_persisted()

    assert session.session_file.exists()
    loaded = Session.load(session.session_file)
    custom_entries = [e for e in loaded.entries if isinstance(e, CustomMessageEntry)]
    assert len(custom_entries) == 1
    assert custom_entries[0].custom_type == "handoff_backlink"


def test_append_after_ensure_persisted_backfills_skipped_entries(tmp_path, monkeypatch):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)

    session = Session.create("/test/project")
    session.append_custom_message("handoff_backlink", "origin", display=False)
    user_id = session.append_message(UserMessage(content="hello from handoff"))

    # Force early flush before any assistant message exists (handoff flow does this).
    session.ensure_persisted()

    assistant_id = session.append_message(AssistantMessage(content=[TextContent(text="ready")]))

    assert session.session_file is not None
    loaded = Session.load(session.session_file)

    assert len(loaded.entries) == 3
    assert isinstance(loaded.entries[0], CustomMessageEntry)
    assert isinstance(loaded.entries[1], MessageEntry)
    assert isinstance(loaded.entries[2], MessageEntry)

    user_entry = loaded.entries[1]
    assistant_entry = loaded.entries[2]
    assert isinstance(user_entry, MessageEntry)
    assert user_entry.id == user_id
    assert user_entry.message.role == "user"

    assert isinstance(assistant_entry, MessageEntry)
    assert assistant_entry.id == assistant_id
    assert assistant_entry.parent_id == user_id


def test_flush_recreates_session_file_deleted_after_persist(tmp_path, monkeypatch):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)

    session = Session.create("/test/project")
    session.append_custom_message("handoff_backlink", "origin", display=False)
    session.ensure_persisted()

    assert session.session_file is not None
    assert session.session_file.exists()
    session.session_file.unlink()

    session.append_message(UserMessage(content="hello from handoff"))
    session.append_message(AssistantMessage(content=[TextContent(text="ready")]))

    assert session.session_file.exists()
    loaded = Session.load(session.session_file)
    assert loaded.id == session.id

    entries = loaded.entries
    assert len(entries) == 3
    assert isinstance(entries[0], CustomMessageEntry)
    assert isinstance(entries[1], MessageEntry)
    assert isinstance(entries[2], MessageEntry)
    assert entries[1].message.role == "user"
    assert entries[2].message.role == "assistant"


def test_continue_by_id_not_found(tmp_path, monkeypatch):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)

    session = Session.create("/test/project")
    session.append_message(AssistantMessage(content=[TextContent(text="Response")]))

    with pytest.raises(FileNotFoundError):
        Session.continue_by_id("/test/project", "does-not-exist")


def test_continue_recent_uses_system_prompt_for_new_session(tmp_path, monkeypatch):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)

    session = Session.continue_recent(
        "/test/project",
        provider="openai",
        model_id="gpt-4",
        thinking_level="high",
        system_prompt="persisted system prompt",
    )

    assert session.system_prompt == "persisted system prompt"
    assert session.model == ("openai", "gpt-4", None)
    assert session.thinking_level == "high"


def test_extract_preview_from_skill_trigger_message():
    content = "[noc]\nPlanning-only mode for exploration\n\n[query]\nrefactor session listing"

    assert Session._extract_preview_from_user_message(content) == "/noc refactor session listing"


def test_extract_preview_from_skill_trigger_without_query():
    content = "[noc]\nPlanning-only mode for exploration"

    assert Session._extract_preview_from_user_message(content) == "/noc"


def test_extract_preview_from_regular_user_message():
    content = "fix flaky test in resume"

    assert Session._extract_preview_from_user_message(content) == "fix flaky test in resume"


def test_build_session_info_extracts_parent_session_id(tmp_path, monkeypatch):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)

    parent = Session.create("/test/project")
    parent.append_message(AssistantMessage(content=[TextContent(text="hi")]))
    parent_id = parent.id

    child = Session.create("/test/project")
    child.append_custom_message(
        "handoff_backlink",
        f"Handoff from {parent_id[:8]}",
        display=False,
        details={"target_session_id": parent_id, "query": "do something"},
    )
    child.ensure_persisted()
    child.append_message(UserMessage(content="child task"))
    child.append_message(AssistantMessage(content=[TextContent(text="ok")]))

    assert child.session_file is not None
    info = Session.build_session_info(child.session_file)
    assert info is not None
    assert info.parent_session_id == parent_id

    assert parent.session_file is not None
    parent_info = Session.build_session_info(parent.session_file)
    assert parent_info is not None
    assert parent_info.parent_session_id is None


def test_session_list_includes_parent_session_id(tmp_path, monkeypatch):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)

    parent = Session.create("/test/project")
    parent.append_message(UserMessage(content="parent task"))
    parent.append_message(AssistantMessage(content=[TextContent(text="ok")]))
    parent_id = parent.id

    child = Session.create("/test/project")
    child.append_custom_message(
        "handoff_backlink",
        f"Handoff from {parent_id[:8]}",
        display=False,
        details={"target_session_id": parent_id, "query": "sub task"},
    )
    child.ensure_persisted()
    child.append_message(UserMessage(content="child task"))
    child.append_message(AssistantMessage(content=[TextContent(text="done")]))

    sessions = Session.list("/test/project")
    by_id = {s.id: s for s in sessions}

    assert by_id[parent_id].parent_session_id is None
    assert by_id[child.id].parent_session_id == parent_id


# ---------------------------------------------------------------------------
# Session schema v2 tests
# ---------------------------------------------------------------------------


def _base_header(**overrides) -> dict:
    header = {
        "type": "header",
        "version": 1,
        "id": "test-session",
        "timestamp": "2024-01-01T00:00:00+00:00",
        "cwd": "/test/project",
    }
    header.update(overrides)
    return header


def _assistant_entry(entry_id: str, parent_id: str | None) -> dict:
    return {
        "type": "message",
        "id": entry_id,
        "parent_id": parent_id,
        "timestamp": "2024-01-01T00:00:01+00:00",
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": "Hi"}],
            "stop_reason": "stop",
        },
    }


def _write_session_file(path, header: dict, entries: list[dict] | None = None) -> None:
    lines = [json.dumps(header), *(json.dumps(entry) for entry in entries or [])]
    path.write_text("\n".join(lines) + "\n")


def test_new_session_writes_version_2(tmp_path, monkeypatch):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)

    session = Session.create("/test/project")
    session.append_message(AssistantMessage(content=[TextContent(text="hi")]))

    assert session.session_file is not None
    header = json.loads(session.session_file.read_text().splitlines()[0])
    assert header["version"] == 2


@pytest.mark.parametrize("version", [1, 2])
def test_load_supported_header_versions(tmp_path, version):
    path = tmp_path / f"session-v{version}.jsonl"
    _write_session_file(path, _base_header(version=version), [_assistant_entry("msg-1", None)])

    loaded = Session.load(path)

    assert loaded._header is not None
    assert loaded._header.version == version
    assert len(loaded.messages) == 1


def test_load_header_without_version_defaults_to_2(tmp_path):
    header = _base_header()
    del header["version"]
    path = tmp_path / "no-version.jsonl"
    _write_session_file(path, header, [_assistant_entry("msg-1", None)])

    loaded = Session.load(path)

    assert loaded._header is not None
    assert loaded._header.version == 2


@pytest.mark.parametrize("bad_version", [0, 3, -1, True, "2", 2.0, None])
def test_load_unsupported_header_version_raises(tmp_path, bad_version):
    path = tmp_path / "bad-version.jsonl"
    _write_session_file(path, _base_header(version=bad_version))

    with pytest.raises(ValueError):
        Session.load(path)


def test_session_list_skips_unsupported_version(tmp_path, monkeypatch):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)
    _write_session_file(
        tmp_path / "valid-v1.jsonl",
        _base_header(id="valid-session", version=1),
        [_assistant_entry("msg-1", None)],
    )
    _write_session_file(
        tmp_path / "future-v3.jsonl",
        _base_header(id="future-session", version=3),
        [_assistant_entry("msg-1", None)],
    )

    sessions = Session.list("/test/project")

    assert [s.id for s in sessions] == ["valid-session"]


def test_load_legacy_compaction_entry_normalizes_kept_from_entry_id(tmp_path):
    legacy_compaction = {
        "type": "compaction",
        "id": "cmp-1",
        "parent_id": "msg-1",
        "timestamp": "2024-01-01T00:00:02+00:00",
        "summary": "Earlier discussion",
        "first_kept_entry_id": "msg-1",
        "tokens_before": 500,
    }
    path = tmp_path / "legacy-compaction.jsonl"
    _write_session_file(
        path, _base_header(version=1), [_assistant_entry("msg-1", None), legacy_compaction]
    )

    loaded = Session.load(path)

    compactions = [e for e in loaded.entries if isinstance(e, CompactionEntry)]
    assert len(compactions) == 1
    assert compactions[0].kept_from_entry_id is None


def test_load_v1_append_and_reload_preserves_original_bytes(tmp_path):
    original = (
        '{"type":"header","version":1,"id":"v1-session","timestamp":"2024-01-01T00:00:00+00:00","cwd":"/test/project"}\n'
        '{"type":"message","id":"msg-1","parent_id":null,"timestamp":"2024-01-01T00:00:01+00:00","message":{"role":"user","content":"Hello"}}\n'
        '{"type":"message","id":"msg-2","parent_id":"msg-1","timestamp":"2024-01-01T00:00:02+00:00","message":{"role":"assistant","content":[{"type":"text","text":"Hi"}],"stop_reason":"stop"}}\n'
        '{"type":"compaction","id":"cmp-1","parent_id":"msg-2",'
        '"timestamp":"2024-01-01T00:00:03+00:00","summary":"Old summary",'
        '"first_kept_entry_id":"msg-1","tokens_before":500}\n'
    )
    path = tmp_path / "v1-session.jsonl"
    path.write_text(original)

    session = Session.load(path)
    session.append_message(UserMessage(content="New question"))
    session.append_compaction(summary="New summary", kept_from_entry_id=None, tokens_before=900)
    session.append_message(AssistantMessage(content=[TextContent(text="New answer")]))
    session.ensure_persisted()

    data = path.read_bytes()
    assert data.startswith(original.encode("utf-8"))

    lines = data.decode("utf-8").splitlines()
    assert json.loads(lines[0])["version"] == 1
    compaction_lines = [
        json.loads(line) for line in lines if json.loads(line).get("type") == "compaction"
    ]
    assert len(compaction_lines) == 2
    assert compaction_lines[0]["first_kept_entry_id"] == "msg-1"
    assert compaction_lines[1]["kept_from_entry_id"] is None
    assert "first_kept_entry_id" not in compaction_lines[1]

    loaded = Session.load(path)
    assert len(loaded.entries) == 6
    compactions = [e for e in loaded.entries if isinstance(e, CompactionEntry)]
    assert len(compactions) == 2
    assert all(c.kept_from_entry_id is None for c in compactions)


def test_ensure_persisted_on_loaded_v1_preserves_bytes_and_legacy_compaction(tmp_path):
    original = (
        '{"type":"header","version":1,"id":"v1-session","timestamp":"2024-01-01T00:00:00+00:00","cwd":"/test/project"}\n'
        '{"type":"message","id":"msg-1","parent_id":null,"timestamp":"2024-01-01T00:00:01+00:00","message":{"role":"user","content":"Hello"}}\n'
        '{"type":"compaction","id":"cmp-1","parent_id":"msg-1",'
        '"timestamp":"2024-01-01T00:00:02+00:00","summary":"Old summary",'
        '"first_kept_entry_id":"msg-1","tokens_before":500}\n'
    )
    path = tmp_path / "v1-session.jsonl"
    path.write_text(original)

    session = Session.load(path)
    session.append_custom_message("note", "handoff note", display=False)
    session.ensure_persisted()

    data = path.read_bytes()
    assert data.startswith(original.encode("utf-8"))

    lines = data.decode("utf-8").splitlines()
    assert json.loads(lines[0])["version"] == 1
    legacy_lines = [line for line in lines if "first_kept_entry_id" in line]
    assert len(legacy_lines) == 1

    loaded = Session.load(path)
    custom_entries = [e for e in loaded.entries if isinstance(e, CustomMessageEntry)]
    assert len(custom_entries) == 1
    assert custom_entries[0].custom_type == "note"


def test_loaded_v1_without_assistant_appends_preserve_prefix(tmp_path):
    original = (
        '{"type":"header","version":1,"id":"v1-session","timestamp":"2024-01-01T00:00:00+00:00","cwd":"/test/project"}\n'
        '{"type":"custom_message","id":"cm-1","parent_id":null,'
        '"timestamp":"2024-01-01T00:00:01+00:00","custom_type":"note",'
        '"content":"earlier note","display":true}\n'
    )
    path = tmp_path / "v1-no-assistant.jsonl"
    path.write_text(original)

    session = Session.load(path)
    session.append_message(UserMessage(content="hi"))
    session.append_message(AssistantMessage(content=[TextContent(text="hello")]))

    data = path.read_bytes()
    assert data.startswith(original.encode("utf-8"))

    loaded = Session.load(path)
    assert len(loaded.entries) == 3
    assert isinstance(loaded.entries[0], CustomMessageEntry)
    assert isinstance(loaded.entries[1], MessageEntry)
    assert isinstance(loaded.entries[2], MessageEntry)
    assert loaded.entries[1].message.role == "user"
    assert loaded.entries[2].message.role == "assistant"


def test_append_to_v1_file_missing_trailing_newline_preserves_prefix(tmp_path):
    original = (
        '{"type":"header","version":1,"id":"v1-session","timestamp":"2024-01-01T00:00:00+00:00","cwd":"/test/project"}\n'
        '{"type":"message","id":"msg-1","parent_id":null,"timestamp":"2024-01-01T00:00:01+00:00","message":{"role":"user","content":"Hello"}}\n'
        '{"type":"message","id":"msg-2","parent_id":"msg-1","timestamp":"2024-01-01T00:00:02+00:00","message":{"role":"assistant","content":[{"type":"text","text":"Hi"}],"stop_reason":"stop"}}'
    )
    path = tmp_path / "v1-no-trailing-newline.jsonl"
    path.write_text(original)

    session = Session.load(path)
    session.append_message(UserMessage(content="Follow up"))
    session.append_message(AssistantMessage(content=[TextContent(text="Answer")]))

    data = path.read_bytes()
    assert data.startswith(original.encode("utf-8"))

    loaded = Session.load(path)
    entries = loaded.entries
    assert len(entries) == 4
    new_user = entries[2]
    new_assistant = entries[3]
    assert isinstance(new_user, MessageEntry)
    assert new_user.message.role == "user"
    assert isinstance(new_assistant, MessageEntry)
    assert new_assistant.message.role == "assistant"


def test_append_to_v1_file_without_trailing_newline(tmp_path, assistant_message):
    path = tmp_path / "old.jsonl"
    original = (
        b'{"type":"header", "version":1,"id":"old","timestamp":"t","cwd":"/test"}\n'
        b'{"type":"message","id":"msg-1","parent_id":null,"timestamp":"t",'
        b'"message":{"role":"user","content":"hello"}}\n'
        b'{"type":"message","id":"msg-2","parent_id":"msg-1","timestamp":"t",'
        b'"message":{"role":"assistant","content":[{"type":"text","text":"hi"}],'
        b'"stop_reason":"stop"}}'
    )
    path.write_bytes(original)

    session = Session.load(path)
    user_id = session.append_message(UserMessage(content="after crash"))
    session.append_message(assistant_message)

    saved = path.read_bytes()
    assert saved.startswith(original)
    assert saved[len(original) :].startswith(b"\n")
    for line in saved.splitlines():
        json.loads(line)

    loaded = Session.load(path)
    entry_ids = [entry.id for entry in loaded.entries]
    assert entry_ids[:3] == ["msg-1", "msg-2", user_id]
    assert len(entry_ids) == 4
    assert isinstance(loaded.entries[2], MessageEntry)
    assert loaded.entries[2].message.content == "after crash"
    assert isinstance(loaded.entries[3], MessageEntry)
    assert loaded.entries[3].message.role == "assistant"
