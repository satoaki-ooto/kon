import json
import logging
import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from kon.core.types import (
    AssistantMessage,
    StopReason,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from kon.session import (
    CompactionEntry,
    CustomMessageEntry,
    LeafEntry,
    MessageEntry,
    ModelChangeEntry,
    Session,
    SessionHeader,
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


@pytest.fixture
def v1_session_path(tmp_path):
    path = tmp_path / "v1-session.jsonl"
    path.write_bytes(
        b'{"type":"header", "version":1, "id":"v1sess", "timestamp":"2024-01-01T00:00:00+00:00",'
        b' "cwd":"/test/project", "system_prompt":"legacy  prompt", "tools":["read","write"],'
        b' "initial_thinking_level":"low"}\n'
        b'{"type":"message", "id":"msg-1", "parent_id":null,'
        b' "timestamp":"2024-01-01T00:00:01+00:00",'
        b' "message":{"role":"user","content":"hello   world"}}\n'
        b'{"type":"compaction", "id":"cmp-1", "parent_id":"msg-1",'
        b' "timestamp":"2024-01-01T00:00:02+00:00",'
        b' "summary":"legacy summary", "first_kept_entry_id":"msg-1", "tokens_before":500,'
        b' "extra_field":{"nested":true}}\n'
    )
    return path


def _fail_next_open(monkeypatch, mode, fail_at, error=None):
    """Fail the next ``kon.session.open`` in ``mode`` once at ``write`` or ``flush``.

    ``error`` defaults to ``OSError``; pass another ``BaseException`` (e.g.
    ``KeyboardInterrupt``) to simulate non-``OSError`` failures.
    """
    real_open = open
    state = {"failed": False}
    if error is None:
        error = OSError(f"simulated {fail_at} failure")

    class _Wrapper:
        def __init__(self, f):
            self._f = f

        def __enter__(self):
            self._f.__enter__()
            return self

        def __exit__(self, *exc):
            return self._f.__exit__(*exc)

        def write(self, data):
            if not state["failed"] and fail_at == "write":
                state["failed"] = True
                self._f.write(data[:10])
                raise error
            return self._f.write(data)

        def flush(self):
            if not state["failed"] and fail_at == "flush":
                state["failed"] = True
                raise error
            return self._f.flush()

        def __getattr__(self, name):
            return getattr(self._f, name)

    def fake_open(file, open_mode="r", *args, **kwargs):
        f = real_open(file, open_mode, *args, **kwargs)
        if open_mode == mode and not state["failed"]:
            return _Wrapper(f)
        return f

    monkeypatch.setattr("kon.session.open", fake_open, raising=False)
    return state


def _fail_next_open_call(monkeypatch, mode, error):
    """Raise ``error`` once when ``kon.session.open`` is called in ``mode``."""
    real_open = open
    state = {"failed": False}

    def fake_open(file, open_mode="r", *args, **kwargs):
        if open_mode == mode and not state["failed"]:
            state["failed"] = True
            raise error
        return real_open(file, open_mode, *args, **kwargs)

    monkeypatch.setattr("kon.session.open", fake_open, raising=False)
    return state


def _fail_stat_after_next_write(monkeypatch, session_file):
    """Make ``Path.stat()`` on ``session_file`` raise ``OSError`` after a write.

    ``state["armed"]`` is set when a ``"w"``/``"a"`` handle for ``session_file``
    flushes successfully, simulating a transient stat failure right after
    write/flush. The caller clears it once the persist call returns; while
    armed, every ``stat()`` on ``session_file`` raises. Persistence must track
    ``_persisted_size`` from the written bytes without a post-write ``stat()``.
    """
    real_open = open
    real_stat = Path.stat
    state = {"armed": False}

    class _Wrapper:
        def __init__(self, f):
            self._f = f

        def __enter__(self):
            self._f.__enter__()
            return self

        def __exit__(self, *exc):
            return self._f.__exit__(*exc)

        def flush(self):
            result = self._f.flush()
            state["armed"] = True
            return result

        def __getattr__(self, name):
            return getattr(self._f, name)

    def fake_open(file, open_mode="r", *args, **kwargs):
        f = real_open(file, open_mode, *args, **kwargs)
        if open_mode in ("w", "a") and Path(file) == session_file:
            return _Wrapper(f)
        return f

    def fake_stat(self, *args, **kwargs):
        if state["armed"] and self == session_file:
            raise OSError("simulated transient stat failure")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr("kon.session.open", fake_open, raising=False)
    monkeypatch.setattr(Path, "stat", fake_stat)
    return state


def test_v1_fixture_append_preserves_exact_byte_prefix(v1_session_path, user_message):
    original = v1_session_path.read_bytes()
    session = Session.load(v1_session_path)

    first_id = session.append_message(user_message)
    second_id = session.append_custom_message("handoff_note", "details", display=False)
    session.ensure_persisted()
    session.ensure_persisted()

    saved = v1_session_path.read_bytes()
    assert saved.startswith(original)
    assert len(saved.splitlines()) == 5

    loaded = Session.load(v1_session_path)
    assert [e.id for e in loaded.entries] == ["msg-1", "cmp-1", first_id, second_id]


def test_resumed_session_ordinary_append_preserves_prefix(tmp_path, monkeypatch, user_message):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)
    session = Session.create("/test/project")
    session.append_message(user_message)
    session.append_message(AssistantMessage(content=[TextContent(text="hi")]))
    assert session.session_file is not None
    # Inject non-canonical whitespace: a "w"-mode rewrite would canonicalize it
    # away, so the byte-prefix check below proves appends never rewrite the file.
    original = session.session_file.read_bytes().replace(b"\n", b" \n", 1)
    session.session_file.write_bytes(original)
    original_ids = [e.id for e in session.entries]

    resumed = Session.load(session.session_file)
    new_user = resumed.append_message(UserMessage(content="follow up"))
    new_assistant = resumed.append_message(AssistantMessage(content=[TextContent(text="reply")]))
    resumed.ensure_persisted()

    saved = session.session_file.read_bytes()
    assert saved.startswith(original)
    loaded = Session.load(session.session_file)
    assert [e.id for e in loaded.entries] == [*original_ids, new_user, new_assistant]


def test_resumed_session_without_assistant_reply_appends_immediately(
    v1_session_path, user_message, assistant_message
):
    session = Session.load(v1_session_path)
    original = v1_session_path.read_bytes()

    new_user = session.append_message(user_message)
    assert new_user.encode() in v1_session_path.read_bytes()

    assistant_id = session.append_message(assistant_message)

    saved = v1_session_path.read_bytes()
    assert saved.startswith(original)
    loaded = Session.load(v1_session_path)
    assert [e.id for e in loaded.entries] == ["msg-1", "cmp-1", new_user, assistant_id]


def test_resumed_session_compaction_before_assistant_appends_immediately(v1_session_path):
    session = Session.load(v1_session_path)
    original = v1_session_path.read_bytes()

    compaction_id = session.append_compaction(
        summary="new compaction", kept_from_entry_id="msg-1", tokens_before=600
    )
    assert compaction_id.encode() in v1_session_path.read_bytes()

    assistant_id = session.append_message(
        AssistantMessage(content=[TextContent(text="after compaction")])
    )

    saved = v1_session_path.read_bytes()
    assert saved.startswith(original)
    loaded = Session.load(v1_session_path)
    assert [e.id for e in loaded.entries] == ["msg-1", "cmp-1", compaction_id, assistant_id]


def test_handoff_source_session_flush_appends_forward_link_once(v1_session_path):
    original = v1_session_path.read_bytes()
    session = Session.load(v1_session_path)

    link_id = session.append_custom_message(
        "handoff_forward_link",
        "child-session",
        display=False,
        details={"target_session_id": "child-session", "query": "q"},
    )
    session.ensure_persisted()
    saved = v1_session_path.read_bytes()
    assert saved.startswith(original)

    session.ensure_persisted()
    session.ensure_persisted()
    assert v1_session_path.read_bytes() == saved

    loaded = Session.load(v1_session_path)
    assert [e.id for e in loaded.entries] == ["msg-1", "cmp-1", link_id]
    custom = [e for e in loaded.entries if isinstance(e, CustomMessageEntry)]
    assert len(custom) == 1
    assert custom[0].custom_type == "handoff_forward_link"


def test_fresh_session_delayed_write_then_incremental_appends(tmp_path, monkeypatch, user_message):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)
    session = Session.create("/test/project")
    session.append_custom_message("note", "early", display=False)
    session.append_message(user_message)
    assert session.session_file is not None
    assert not session.session_file.exists()

    session.append_message(AssistantMessage(content=[TextContent(text="hi")]))
    assert session.session_file.exists()
    first_write = session.session_file.read_bytes()
    assert json.loads(first_write.splitlines()[0])["type"] == "header"
    # Inject non-canonical whitespace: a "w"-mode rewrite would canonicalize it
    # away, so the byte-prefix check below proves appends never rewrite the file.
    first_write = first_write.replace(b"\n", b" \n", 1)
    session.session_file.write_bytes(first_write)
    # The injection changed the file size; sync the confirmed persisted size.
    session._persisted_size = len(first_write)

    new_id = session.append_message(UserMessage(content="next"))
    saved = session.session_file.read_bytes()
    assert saved.startswith(first_write)
    appended = saved[len(first_write) :]
    assert appended.count(b"\n") == 1
    assert json.loads(appended)["id"] == new_id
    loaded = Session.load(session.session_file)
    assert len(loaded.entries) == 4
    assert loaded.entries[-1].id == new_id


def test_append_inserts_newline_separator_when_trailing_newline_missing(tmp_path, user_message):
    path = tmp_path / "no-trailing-newline.jsonl"
    path.write_bytes(
        b'{"type":"header","version":1,"id":"s1","timestamp":"2024-01-01T00:00:00+00:00",'
        b'"cwd":"/test/project"}\n'
        b'{"type":"message","id":"u1","parent_id":null,"timestamp":"2024-01-01T00:00:01+00:00",'
        b'"message":{"role":"user","content":"hi"}}'
    )
    original = path.read_bytes()
    session = Session.load(path)

    new_id = session.append_message(user_message)

    saved = path.read_bytes()
    assert saved.startswith(original)
    assert saved[len(original) :].startswith(b"\n{")
    loaded = Session.load(path)
    assert [e.id for e in loaded.entries] == ["u1", new_id]


def test_missing_destination_fails_fast_without_creating_file(v1_session_path, user_message):
    original = v1_session_path.read_bytes()
    session = Session.load(v1_session_path)
    persisted_size = session._persisted_size
    v1_session_path.unlink()

    with pytest.raises(OSError):
        session.append_message(user_message)
    assert not v1_session_path.exists()
    assert session._persisted_entries_count == 2
    assert session._persisted_size == persisted_size

    with pytest.raises(OSError):
        session.ensure_persisted()
    assert not v1_session_path.exists()
    assert session._persisted_entries_count == 2
    assert session._persisted_size == persisted_size

    pending_ids = [e.id for e in session.all_entries[session._persisted_entries_count :]]
    v1_session_path.write_bytes(original)
    session.ensure_persisted()
    session.ensure_persisted()

    saved = v1_session_path.read_bytes()
    assert saved.startswith(original)
    loaded = Session.load(v1_session_path)
    assert [e.id for e in loaded.entries] == ["msg-1", "cmp-1", *pending_ids]


def test_empty_destination_fails_fast_without_writing(v1_session_path, user_message):
    original = v1_session_path.read_bytes()
    session = Session.load(v1_session_path)
    persisted_size = session._persisted_size
    v1_session_path.write_bytes(b"")

    with pytest.raises(OSError):
        session.append_message(user_message)
    assert v1_session_path.read_bytes() == b""
    assert session._persisted_entries_count == 2
    assert session._persisted_size == persisted_size

    with pytest.raises(OSError):
        session.ensure_persisted()
    assert v1_session_path.read_bytes() == b""
    assert session._persisted_entries_count == 2
    assert session._persisted_size == persisted_size

    pending_ids = [e.id for e in session.all_entries[session._persisted_entries_count :]]
    v1_session_path.write_bytes(original)
    session.ensure_persisted()

    saved = v1_session_path.read_bytes()
    assert saved.startswith(original)
    loaded = Session.load(v1_session_path)
    assert [e.id for e in loaded.entries] == ["msg-1", "cmp-1", *pending_ids]


def test_initial_write_without_header_raises(tmp_path, monkeypatch):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)
    session = Session.create("/test/project")
    # Session.create always populates _header; clearing it directly is intentional
    # private-state setup since no public construction path yields a headerless session.
    session._header = None

    with pytest.raises(RuntimeError, match="Cannot persist session without a header"):
        session.append_message(AssistantMessage(content=[TextContent(text="hi")]))

    assert session.session_file is not None
    assert not session.session_file.exists()
    assert session._flushed is False
    assert session._persisted_entries_count == 0

    with pytest.raises(RuntimeError, match="Cannot persist session without a header"):
        session.ensure_persisted()

    assert not session.session_file.exists()
    assert session._flushed is False
    assert session._persisted_entries_count == 0


@pytest.mark.parametrize("fail_at", ["write", "flush"])
def test_failed_initial_write_keeps_session_unflushed(
    tmp_path, monkeypatch, fail_at, user_message
):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)
    session = Session.create("/test/project")
    session.append_message(user_message)
    _fail_next_open(monkeypatch, "w", fail_at)

    with pytest.raises(OSError):
        session.append_message(AssistantMessage(content=[TextContent(text="hi")]))

    assert session.session_file is not None
    assert session._flushed is False
    assert session._persisted_entries_count == 0

    session.ensure_persisted()
    assert session.session_file.exists()
    loaded = Session.load(session.session_file)
    assert len(loaded.entries) == 2


@pytest.mark.parametrize("fail_at", ["write", "flush"])
def test_failed_ensure_persisted_initial_write_keeps_session_unflushed(
    tmp_path, monkeypatch, fail_at, user_message
):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)
    session = Session.create("/test/project")
    session.append_message(user_message)
    _fail_next_open(monkeypatch, "w", fail_at)

    with pytest.raises(OSError):
        session.ensure_persisted()

    assert session.session_file is not None
    assert session._flushed is False
    assert session._persisted_entries_count == 0

    session.ensure_persisted()
    assert session.session_file.exists()
    loaded = Session.load(session.session_file)
    assert len(loaded.entries) == 1


def test_failed_initial_write_preserves_recoverable_file(tmp_path, monkeypatch, user_message):
    """A failed ordinary first write must not unlink the new file.

    Unlike confirmed appends, ordinary appends keep every entry pending in
    memory, so a file truncated mid-payload is still a prefix Session.load()
    can recover.
    """
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)
    session = Session.create("/test/project")
    user_id = session.append_message(user_message)
    assert session.session_file is not None
    assert not session.session_file.exists()

    # Simulate a disk-full mid-payload: the header and user entry land
    # intact, then the assistant entry is cut off and write() raises.
    real_open = open
    state = {"failed": False}

    class _TruncatingWriter:
        def __init__(self, f):
            self._f = f

        def __enter__(self):
            self._f.__enter__()
            return self

        def __exit__(self, *exc):
            return self._f.__exit__(*exc)

        def write(self, data):
            if state["failed"]:
                return self._f.write(data)
            state["failed"] = True
            second_newline = data.index("\n", data.index("\n") + 1)
            self._f.write(data[: second_newline + 1 + 48])
            raise OSError("simulated disk full")

        def __getattr__(self, name):
            return getattr(self._f, name)

    def fake_open(file, open_mode="r", *args, **kwargs):
        f = real_open(file, open_mode, *args, **kwargs)
        if open_mode == "w" and not state["failed"]:
            return _TruncatingWriter(f)
        return f

    monkeypatch.setattr("kon.session.open", fake_open, raising=False)

    with pytest.raises(OSError, match="simulated disk full"):
        session.append_message(AssistantMessage(content=[TextContent(text="hi")]))

    assert session.session_file is not None
    assert session._flushed is False
    assert session._persisted_entries_count == 0
    assert session.session_file.exists()

    lines = session.session_file.read_bytes().splitlines()
    assert len(lines) == 3
    assert json.loads(lines[0])["type"] == "header"
    assert json.loads(lines[1])["type"] == "message"
    with pytest.raises(json.JSONDecodeError):
        json.loads(lines[2])

    loaded = Session.load(session.session_file)
    assert [e.id for e in loaded.entries] == [user_id]
    assert isinstance(loaded.entries[0], MessageEntry)
    assert loaded.messages == [user_message]


@pytest.mark.parametrize("fail_at", ["write", "flush"])
def test_failed_append_rolls_back_partial_write(
    v1_session_path, user_message, monkeypatch, fail_at
):
    original = v1_session_path.read_bytes()
    session = Session.load(v1_session_path)
    _fail_next_open(monkeypatch, "a", fail_at)

    with pytest.raises(OSError):
        session.append_message(user_message)

    assert v1_session_path.read_bytes() == original
    assert session._persisted_entries_count == 2
    pending_id = session.all_entries[-1].id

    session.ensure_persisted()
    session.ensure_persisted()

    saved = v1_session_path.read_bytes()
    assert saved.startswith(original)
    loaded = Session.load(v1_session_path)
    assert [e.id for e in loaded.entries] == ["msg-1", "cmp-1", pending_id]


def test_failed_append_open_error_skips_rollback(v1_session_path, user_message, monkeypatch):
    original = v1_session_path.read_bytes()
    session = Session.load(v1_session_path)
    truncate_calls = []
    monkeypatch.setattr("os.truncate", lambda *args: truncate_calls.append(args))
    _fail_next_open_call(monkeypatch, "a", PermissionError("simulated open failure"))

    with pytest.raises(PermissionError, match="simulated open failure"):
        session.append_message(user_message)

    assert truncate_calls == []
    assert session._append_blocked is False
    assert session._persisted_entries_count == 2
    assert v1_session_path.read_bytes() == original

    pending_id = session.all_entries[-1].id
    session.ensure_persisted()
    session.ensure_persisted()

    saved = v1_session_path.read_bytes()
    assert saved.startswith(original)
    loaded = Session.load(v1_session_path)
    assert [e.id for e in loaded.entries] == ["msg-1", "cmp-1", pending_id]


@pytest.mark.parametrize("fail_at", ["write", "flush"])
def test_failed_append_base_exception_rolls_back(
    v1_session_path, user_message, monkeypatch, fail_at
):
    original = v1_session_path.read_bytes()
    session = Session.load(v1_session_path)
    truncate_sizes = []
    real_truncate = os.truncate

    def _record_truncate(path, size):
        truncate_sizes.append(size)
        return real_truncate(path, size)

    monkeypatch.setattr("os.truncate", _record_truncate)
    _fail_next_open(monkeypatch, "a", fail_at, KeyboardInterrupt())

    with pytest.raises(KeyboardInterrupt):
        session.append_message(user_message)

    assert truncate_sizes == [len(original)]
    assert v1_session_path.read_bytes() == original
    assert session._persisted_entries_count == 2
    pending_id = session.all_entries[-1].id

    session.ensure_persisted()
    session.ensure_persisted()

    saved = v1_session_path.read_bytes()
    assert saved.startswith(original)
    loaded = Session.load(v1_session_path)
    assert [e.id for e in loaded.entries] == ["msg-1", "cmp-1", pending_id]


def test_failed_rollback_latches_append_blocked(v1_session_path, user_message, monkeypatch):
    session = Session.load(v1_session_path)
    _fail_next_open(monkeypatch, "a", "write")

    def _fail_truncate(*args, **kwargs):
        raise OSError("simulated truncate failure")

    monkeypatch.setattr("os.truncate", _fail_truncate)

    with pytest.raises(RuntimeError, match="unknown state") as exc_info:
        session.append_message(user_message)
    assert isinstance(exc_info.value.__cause__, OSError)
    assert str(exc_info.value.__cause__) == "simulated write failure"
    assert session._append_blocked is True

    corrupted = v1_session_path.read_bytes()

    open_calls = []

    def _forbidden_open(*args, **kwargs):
        open_calls.append((args, kwargs))
        raise AssertionError("session file must not be opened while append is blocked")

    monkeypatch.setattr("kon.session.open", _forbidden_open, raising=False)

    with pytest.raises(RuntimeError, match="unknown state"):
        session.ensure_persisted()
    with pytest.raises(RuntimeError, match="unknown state"):
        session.append_message(UserMessage(content="again"))

    assert open_calls == []
    assert v1_session_path.read_bytes() == corrupted


def test_persist_rejects_size_mismatch_after_external_restore(v1_session_path, user_message):
    original = v1_session_path.read_bytes()
    session = Session.load(v1_session_path)
    session.append_message(user_message)
    session.ensure_persisted()

    v1_session_path.write_bytes(original)

    with pytest.raises(OSError, match="size changed"):
        session.ensure_persisted()
    assert v1_session_path.read_bytes() == original

    with pytest.raises(OSError, match="size changed"):
        session.append_message(AssistantMessage(content=[TextContent(text="hi")]))
    assert v1_session_path.read_bytes() == original

    with pytest.raises(OSError, match="size changed"):
        session.ensure_persisted()
    assert v1_session_path.read_bytes() == original

    loaded = Session.load(v1_session_path)
    assert [e.id for e in loaded.entries] == ["msg-1", "cmp-1"]


def test_fresh_session_leaf_entry_triggers_delayed_write(tmp_path, monkeypatch, user_message):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)
    session = Session.create("/test/project")
    user_id = session.append_message(user_message)
    session.append_model_change("openai", "gpt-4")
    session.append_compaction(
        summary="early compaction", kept_from_entry_id=user_id, tokens_before=100
    )
    assert session.session_file is not None
    assert not session.session_file.exists()

    session.move_to(user_id)

    assert session.session_file.exists()
    header = json.loads(session.session_file.read_bytes().splitlines()[0])
    assert header["type"] == "header"

    loaded = Session.load(session.session_file)
    assert len(loaded.all_entries) == 4
    assert isinstance(loaded.all_entries[0], MessageEntry)
    assert isinstance(loaded.all_entries[1], ModelChangeEntry)
    assert loaded.all_entries[1].model_id == "gpt-4"
    assert isinstance(loaded.all_entries[2], CompactionEntry)
    assert loaded.all_entries[2].kept_from_entry_id == user_id
    assert isinstance(loaded.all_entries[3], LeafEntry)
    assert loaded.all_entries[3].target_id == user_id
    assert loaded.leaf_id == user_id


def test_ensure_persisted_on_non_persistent_session_writes_nothing(tmp_path):
    session_file = tmp_path / "non_persistent.jsonl"
    session = Session(
        session_id="non-persistent", cwd="/test/project", session_file=session_file, persist=False
    )
    session.append_message(UserMessage(content="hello"))
    session.append_message(AssistantMessage(content=[TextContent(text="hi")]))

    assert session.session_file is session_file

    session.ensure_persisted()

    assert not session_file.exists()
    assert list(tmp_path.glob("*.jsonl")) == []


def test_persisted_size_tracks_written_bytes_without_post_write_stat(tmp_path, monkeypatch):
    """_persisted_size comes from the written UTF-8 bytes, so a transient
    stat() failure right after write/flush cannot break persistence or cause
    duplicate/missing entries on reload."""
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)
    session = Session.create("/test/project")
    session_file = session.session_file
    assert session_file is not None
    stat_state = _fail_stat_after_next_write(monkeypatch, session_file)

    session.append_message(UserMessage(content="ユーザーの入力"))
    # First assistant message triggers the delayed full write (_write_all).
    session.append_message(AssistantMessage(content=[TextContent(text="返答です 😀")]))
    stat_state["armed"] = False
    assert session._persisted_size == session_file.stat().st_size

    # Append path with a multi-byte UTF-8 payload.
    session.append_message(UserMessage(content="追記のメッセージ 🚀"))
    stat_state["armed"] = False
    assert session._persisted_size == session_file.stat().st_size

    session.append_message(AssistantMessage(content=[TextContent(text="完了")]))
    stat_state["armed"] = False

    # A correct _persisted_size lets the next persist validate the file size.
    session.ensure_persisted()
    loaded = Session.load(session_file)
    assert [e.id for e in loaded.entries] == [e.id for e in session.entries]
    assert len(loaded.messages) == 4


def test_ensure_persisted_full_write_without_post_write_stat(tmp_path, monkeypatch):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)
    session = Session.create("/test/project")
    session_file = session.session_file
    assert session_file is not None
    session.append_custom_message("handoff_backlink", "リンク 🌸", display=False)
    stat_state = _fail_stat_after_next_write(monkeypatch, session_file)

    session.ensure_persisted()
    stat_state["armed"] = False

    assert session._persisted_size == session_file.stat().st_size
    loaded = Session.load(session_file)
    assert len(loaded.entries) == 1
    assert isinstance(loaded.entries[0], CustomMessageEntry)
    assert loaded.entries[0].content == "リンク 🌸"


def test_new_session_writes_schema_version_2(tmp_path, monkeypatch):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)
    session = Session.create("/test/project")
    session.append_message(UserMessage(content="hi"))
    session.append_message(AssistantMessage(content=[TextContent(text="hello")]))

    assert session.session_file is not None
    header = json.loads(session.session_file.read_bytes().splitlines()[0])
    assert header["version"] == 2

    loaded = Session.load(session.session_file)
    assert loaded._header is not None
    assert loaded._header.version == 2


@pytest.mark.parametrize("version", [1, 2])
def test_load_accepts_supported_header_versions(tmp_path, version):
    path = tmp_path / f"session-v{version}.jsonl"
    path.write_text(
        json.dumps(
            {
                "type": "header",
                "version": version,
                "id": "s",
                "timestamp": "2024-01-01T00:00:00+00:00",
                "cwd": "/test/project",
            }
        )
        + "\n"
    )

    loaded = Session.load(path)

    assert loaded._header is not None
    assert loaded._header.version == version


@pytest.mark.parametrize("version", [-1, 0, 3, 99, True, False, "2", "1", 1.0, 2.0, None])
def test_load_rejects_unsupported_header_versions(tmp_path, version):
    path = tmp_path / "invalid.jsonl"
    path.write_text(
        json.dumps(
            {
                "type": "header",
                "version": version,
                "id": "s",
                "timestamp": "2024-01-01T00:00:00+00:00",
                "cwd": "/test/project",
            }
        )
        + "\n"
    )

    with pytest.raises(ValueError, match="version") as exc_info:
        Session.load(path)
    assert str(path) in str(exc_info.value)


@pytest.mark.parametrize("version", [1, 2])
def test_session_header_accepts_supported_versions(version):
    header = SessionHeader.model_validate(
        {
            "type": "header",
            "version": version,
            "id": "s",
            "timestamp": "2024-01-01T00:00:00+00:00",
            "cwd": "/test/project",
        }
    )
    assert header.version == version


@pytest.mark.parametrize("version", [-1, 0, 3, 99, True, False, "2", 1.0, None])
def test_session_header_rejects_unsupported_versions(version):
    with pytest.raises(ValidationError, match="version"):
        SessionHeader.model_validate(
            {
                "type": "header",
                "version": version,
                "id": "s",
                "timestamp": "2024-01-01T00:00:00+00:00",
                "cwd": "/test/project",
            }
        )


def test_v1_session_mixed_compaction_entries_reload_with_byte_prefix(v1_session_path):
    session = Session.load(v1_session_path)
    original = v1_session_path.read_bytes()

    none_id = session.append_compaction(
        summary="keep nothing", kept_from_entry_id=None, tokens_before=600
    )
    kept_id = session.append_compaction(
        summary="keep some", kept_from_entry_id="msg-1", tokens_before=700
    )

    saved = v1_session_path.read_bytes()
    assert saved.startswith(original)
    assert json.loads(saved.splitlines()[0])["version"] == 1

    appended_lines = saved[len(original) :].decode().splitlines()
    assert len(appended_lines) == 2
    for line, expected_id, boundary in zip(
        appended_lines, [none_id, kept_id], [None, "msg-1"], strict=True
    ):
        record = json.loads(line)
        assert record["type"] == "compaction"
        assert record["id"] == expected_id
        assert "kept_from_entry_id" in record
        assert record["kept_from_entry_id"] == boundary
        assert "first_kept_entry_id" not in record

    loaded = Session.load(v1_session_path)
    legacy, new_none, new_kept = loaded.entries[1], loaded.entries[2], loaded.entries[3]

    assert isinstance(legacy, CompactionEntry)
    assert legacy.summary == "legacy summary"
    assert legacy.kept_from_entry_id is None

    assert isinstance(new_none, CompactionEntry)
    assert new_none.id == none_id
    assert new_none.kept_from_entry_id is None

    assert isinstance(new_kept, CompactionEntry)
    assert new_kept.id == kept_id
    assert new_kept.kept_from_entry_id == "msg-1"


def test_compacted_view_round_trip_retained_tool_pairs(tmp_path, monkeypatch):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)
    session = Session.create("/test/project")

    old = UserMessage(content="old")
    session.append_message(old)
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
    session.append_compaction(
        summary="retained summary", kept_from_entry_id=user_id, tokens_before=100
    )
    newer = UserMessage(content="newer")
    newer_id = session.append_message(newer)
    session.ensure_persisted()

    assert session.session_file is not None
    loaded = Session.load(session.session_file)

    summary_pair = (
        UserMessage(content="What did we do so far?"),
        AssistantMessage(
            content=[TextContent(text="retained summary")], stop_reason=StopReason.STOP
        ),
    )
    for current in (session, loaded):
        view = current.compacted_view
        assert view.summary_messages == summary_pair
        assert [entry.id for entry in view.message_entries] == [
            user_id,
            call_id,
            result_id,
            newer_id,
        ]
        assert current.messages == [*summary_pair, user, call, result, newer]
        assert current.all_messages == [old, user, call, result, newer]

    assert loaded.compacted_view == session.compacted_view
    assert loaded.messages == session.messages


def test_v1_header_mixed_compactions_compacted_view_round_trip(v1_session_path):
    original = v1_session_path.read_bytes()
    session = Session.load(v1_session_path)

    second = UserMessage(content="second")
    session.append_message(second)
    second_answer = AssistantMessage(
        content=[TextContent(text="second answer")], stop_reason=StopReason.STOP
    )
    session.append_message(second_answer)
    session.append_compaction(summary="null boundary", kept_from_entry_id=None, tokens_before=600)
    third = UserMessage(content="third")
    third_id = session.append_message(third)
    session.append_compaction(
        summary="retained boundary", kept_from_entry_id=third_id, tokens_before=700
    )
    fourth = UserMessage(content="fourth")
    fourth_id = session.append_message(fourth)
    session.ensure_persisted()

    saved = v1_session_path.read_bytes()
    assert saved.startswith(original)
    assert json.loads(saved.splitlines()[0])["version"] == 1

    loaded = Session.load(v1_session_path)

    summary_pair = (
        UserMessage(content="What did we do so far?"),
        AssistantMessage(
            content=[TextContent(text="retained boundary")], stop_reason=StopReason.STOP
        ),
    )
    legacy_msg = UserMessage(content="hello   world")
    for current in (session, loaded):
        view = current.compacted_view
        assert view.summary_messages == summary_pair
        assert [entry.id for entry in view.message_entries] == [third_id, fourth_id]
        assert current.messages == [*summary_pair, third, fourth]
        assert current.all_messages == [legacy_msg, second, second_answer, third, fourth]

    assert loaded.compacted_view == session.compacted_view
    assert loaded.messages == session.messages


def test_load_invalid_retention_reference_warns_and_falls_back(tmp_path, caplog):
    path = tmp_path / "invalid-boundary.jsonl"
    timestamp = "2024-01-01T00:00:00+00:00"
    lines = [
        {
            "type": "header",
            "version": 2,
            "id": "s-invalid",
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
            "type": "message",
            "id": "msg-2",
            "parent_id": "msg-1",
            "timestamp": timestamp,
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "answer"}],
                "stop_reason": "stop",
            },
        },
        {
            "type": "compaction",
            "id": "cmp-bad",
            "parent_id": "msg-2",
            "timestamp": timestamp,
            "summary": "bad boundary",
            "kept_from_entry_id": "missing-entry",
            "tokens_before": 10,
        },
        {
            "type": "message",
            "id": "msg-3",
            "parent_id": "cmp-bad",
            "timestamp": timestamp,
            "message": {"role": "user", "content": "after"},
        },
    ]
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))

    with caplog.at_level(logging.WARNING, logger="kon.session"):
        loaded = Session.load(path)

    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.levelname == "WARNING"
    message = record.getMessage()
    assert str(path) in message
    assert "cmp-bad" in message
    assert "missing-entry" in message
    assert "not_on_active_branch" in message

    invalid = loaded.compacted_view.boundary.invalid_references
    assert len(invalid) == 1
    assert invalid[0].compaction_entry_id == "cmp-bad"
    assert invalid[0].kept_from_entry_id == "missing-entry"
    assert invalid[0].reason == "not_on_active_branch"

    assert loaded.compacted_view.message_entries[0].id == "msg-3"
    assert loaded.messages == [
        UserMessage(content="What did we do so far?"),
        AssistantMessage(content=[TextContent(text="bad boundary")], stop_reason=StopReason.STOP),
        UserMessage(content="after"),
    ]
    assert loaded.all_messages == [
        UserMessage(content="before"),
        AssistantMessage(content=[TextContent(text="answer")], stop_reason=StopReason.STOP),
        UserMessage(content="after"),
    ]


@pytest.mark.parametrize(
    "cyclic_entries",
    [
        [{"id": "msg-loop", "parent_id": "msg-loop"}],
        [{"id": "msg-a", "parent_id": "msg-b"}, {"id": "msg-b", "parent_id": "msg-a"}],
    ],
    ids=["self-cycle", "two-node-cycle"],
)
def test_load_cyclic_parent_id_raises_value_error(tmp_path, cyclic_entries):
    path = tmp_path / "cyclic.jsonl"
    timestamp = "2024-01-01T00:00:00+00:00"
    lines = [
        {
            "type": "header",
            "version": 2,
            "id": "s-cycle",
            "timestamp": timestamp,
            "cwd": "/test/project",
        },
        *(
            {
                "type": "message",
                "timestamp": timestamp,
                "message": {"role": "user", "content": "loop"},
                **entry,
            }
            for entry in cyclic_entries
        ),
    ]
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))

    with pytest.raises(ValueError, match="Cyclic parent reference") as exc_info:
        Session.load(path)

    message = str(exc_info.value)
    assert str(path) in message
    assert cyclic_entries[-1]["id"] in message


def test_confirmed_appends_in_memory_session():
    session = Session.in_memory("/test/project")
    user_id = session.append_message(UserMessage(content="hello"))
    compaction_id = session.append_compaction_persisted(
        summary="in-memory summary",
        kept_from_entry_id=user_id,
        tokens_before=42,
        details={"usage": {"input_tokens": 40}},
    )
    continuation_id = session.append_message_persisted(UserMessage(content="continue"))

    assert session.session_file is None
    compaction = session.get_entry(compaction_id)
    assert isinstance(compaction, CompactionEntry)
    assert compaction.summary == "in-memory summary"
    assert compaction.kept_from_entry_id == user_id
    assert compaction.tokens_before == 42
    assert compaction.details == {"usage": {"input_tokens": 40}}
    assert compaction.parent_id == user_id

    continuation = session.get_entry(continuation_id)
    assert isinstance(continuation, MessageEntry)
    assert continuation.parent_id == compaction_id
    assert session.leaf_id == continuation_id

    assert session.messages == [
        UserMessage(content="What did we do so far?"),
        AssistantMessage(
            content=[TextContent(text="in-memory summary")], stop_reason=StopReason.STOP
        ),
        UserMessage(content="hello"),
        UserMessage(content="continue"),
    ]


def test_confirmed_appends_force_initial_write_and_continue(tmp_path, monkeypatch, user_message):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)
    session = Session.create("/test/project")
    user_id = session.append_message(user_message)
    assert session.session_file is not None
    assert not session.session_file.exists()

    compaction_id = session.append_compaction_persisted(
        summary="first summary", kept_from_entry_id=user_id, tokens_before=100
    )
    # The confirmed write flushed the session, including the buffered user entry.
    assert session.session_file.exists()
    assert session._flushed is True
    assert session._persisted_entries_count == 2

    continuation_id = session.append_message_persisted(UserMessage(content="continue"))
    assert session.leaf_id == continuation_id

    saved = session.session_file.read_bytes()
    session.ensure_persisted()
    session.ensure_persisted()
    assert session.session_file.read_bytes() == saved

    loaded = Session.load(session.session_file)
    assert [e.id for e in loaded.entries] == [user_id, compaction_id, continuation_id]
    compaction = loaded.get_entry(compaction_id)
    assert isinstance(compaction, CompactionEntry)
    assert compaction.kept_from_entry_id == user_id
    continuation = loaded.get_entry(continuation_id)
    assert isinstance(continuation, MessageEntry)
    assert continuation.parent_id == compaction_id
    assert loaded.leaf_id == continuation_id


def test_confirmed_appends_on_resumed_session_preserve_prefix(v1_session_path, user_message):
    session = Session.load(v1_session_path)
    original = v1_session_path.read_bytes()

    new_user = session.append_message(user_message)
    compaction_id = session.append_compaction_persisted(
        summary="resumed summary",
        kept_from_entry_id=new_user,
        tokens_before=800,
        details={"tokens": {"input": 700}},
    )
    continuation_id = session.append_message_persisted(UserMessage(content="carry on"))

    saved = v1_session_path.read_bytes()
    assert saved.startswith(original)

    loaded = Session.load(v1_session_path)
    assert [e.id for e in loaded.entries] == [
        "msg-1",
        "cmp-1",
        new_user,
        compaction_id,
        continuation_id,
    ]
    compaction = loaded.get_entry(compaction_id)
    assert isinstance(compaction, CompactionEntry)
    assert compaction.parent_id == new_user
    assert compaction.kept_from_entry_id == new_user
    assert compaction.tokens_before == 800
    assert compaction.details == {"tokens": {"input": 700}}
    continuation = loaded.get_entry(continuation_id)
    assert isinstance(continuation, MessageEntry)
    assert continuation.parent_id == compaction_id

    assert loaded.messages == [
        UserMessage(content="What did we do so far?"),
        AssistantMessage(
            content=[TextContent(text="resumed summary")], stop_reason=StopReason.STOP
        ),
        user_message,
        UserMessage(content="carry on"),
    ]


@pytest.mark.parametrize("fail_at", ["write", "flush"])
def test_confirmed_compaction_append_rolls_back_only_tail(
    v1_session_path, user_message, monkeypatch, fail_at
):
    session = Session.load(v1_session_path)
    original = v1_session_path.read_bytes()
    persisted_size = session._persisted_size

    # An ordinary append failure keeps its entry pending (#66 semantics).
    _fail_next_open(monkeypatch, "a", "write")
    with pytest.raises(OSError):
        session.append_message(user_message)
    pending_id = session.all_entries[-1].id
    assert session.leaf_id == pending_id
    assert session._persisted_entries_count == 2
    assert v1_session_path.read_bytes() == original

    view_before = session.compacted_view
    by_id_before = set(session._by_id)

    _fail_next_open(monkeypatch, "a", fail_at)
    with pytest.raises(OSError):
        session.append_compaction_persisted(summary="lost summary", tokens_before=1)

    # Only the unconfirmed compaction tail is removed; the pending entry stays.
    assert [e.id for e in session.entries] == ["msg-1", "cmp-1", pending_id]
    assert session.leaf_id == pending_id
    assert set(session._by_id) == by_id_before
    assert session.get_entry(pending_id) is not None
    assert session.compacted_view == view_before
    assert session._persisted_entries_count == 2
    assert session._persisted_size == persisted_size
    assert session._append_blocked is False
    assert v1_session_path.read_bytes() == original

    # An unrelated append and repeated saves persist pending entries, never the failed one.
    new_id = session.append_message(UserMessage(content="after failure"))
    session.ensure_persisted()
    session.ensure_persisted()

    saved = v1_session_path.read_bytes()
    assert saved.startswith(original)
    loaded = Session.load(v1_session_path)
    assert [e.id for e in loaded.entries] == ["msg-1", "cmp-1", pending_id, new_id]
    assert all(
        not (isinstance(e, CompactionEntry) and e.summary == "lost summary")
        for e in loaded.entries
    )
    new_entry = loaded.get_entry(new_id)
    assert isinstance(new_entry, MessageEntry)
    assert new_entry.parent_id == pending_id


def test_confirmed_append_open_failure_skips_rollback_and_block(v1_session_path, monkeypatch):
    session = Session.load(v1_session_path)
    original = v1_session_path.read_bytes()
    truncate_calls = []
    monkeypatch.setattr("os.truncate", lambda *args: truncate_calls.append(args))
    _fail_next_open_call(monkeypatch, "a", PermissionError("simulated open failure"))

    with pytest.raises(PermissionError, match="simulated open failure"):
        session.append_compaction_persisted(summary="lost", tokens_before=1)

    assert truncate_calls == []
    assert session._append_blocked is False
    assert session._persisted_entries_count == 2
    assert session.leaf_id == "cmp-1"
    assert [e.id for e in session.entries] == ["msg-1", "cmp-1"]
    assert v1_session_path.read_bytes() == original

    session.ensure_persisted()
    loaded = Session.load(v1_session_path)
    assert [e.id for e in loaded.entries] == ["msg-1", "cmp-1"]


def test_confirmed_append_base_exception_rolls_back(v1_session_path, monkeypatch):
    session = Session.load(v1_session_path)
    original = v1_session_path.read_bytes()
    truncate_sizes = []
    real_truncate = os.truncate

    def _record_truncate(path, size):
        truncate_sizes.append(size)
        return real_truncate(path, size)

    monkeypatch.setattr("os.truncate", _record_truncate)
    _fail_next_open(monkeypatch, "a", "write", KeyboardInterrupt())

    with pytest.raises(KeyboardInterrupt):
        session.append_message_persisted(UserMessage(content="continue"))

    assert truncate_sizes == [len(original)]
    assert v1_session_path.read_bytes() == original
    assert session.leaf_id == "cmp-1"
    assert [e.id for e in session.entries] == ["msg-1", "cmp-1"]
    assert session._persisted_entries_count == 2

    session.ensure_persisted()
    loaded = Session.load(v1_session_path)
    assert [e.id for e in loaded.entries] == ["msg-1", "cmp-1"]


def test_confirmed_append_blocked_after_failed_rollback(v1_session_path, monkeypatch):
    session = Session.load(v1_session_path)
    _fail_next_open(monkeypatch, "a", "write")

    def _fail_truncate(*args, **kwargs):
        raise OSError("simulated truncate failure")

    monkeypatch.setattr("os.truncate", _fail_truncate)

    with pytest.raises(RuntimeError, match="unknown state") as exc_info:
        session.append_compaction_persisted(summary="lost", tokens_before=1)
    assert isinstance(exc_info.value.__cause__, OSError)
    assert session._append_blocked is True

    # In-memory rollback still removed only the unconfirmed entry.
    assert session.leaf_id == "cmp-1"
    assert [e.id for e in session.entries] == ["msg-1", "cmp-1"]

    corrupted = v1_session_path.read_bytes()
    open_calls = []

    def _forbidden_open(*args, **kwargs):
        open_calls.append((args, kwargs))
        raise AssertionError("session file must not be opened while append is blocked")

    monkeypatch.setattr("kon.session.open", _forbidden_open, raising=False)

    with pytest.raises(RuntimeError, match="unknown state"):
        session.ensure_persisted()
    with pytest.raises(RuntimeError, match="unknown state"):
        session.append_compaction_persisted(summary="again", tokens_before=1)
    with pytest.raises(RuntimeError, match="unknown state"):
        session.append_message_persisted(UserMessage(content="again"))
    with pytest.raises(RuntimeError, match="unknown state"):
        session.append_custom_message_persisted("note", "again")
    with pytest.raises(RuntimeError, match="unknown state"):
        session.append_message(UserMessage(content="again"))

    assert open_calls == []
    assert v1_session_path.read_bytes() == corrupted


def test_failed_continuation_preserves_confirmed_compaction(
    v1_session_path, user_message, monkeypatch
):
    session = Session.load(v1_session_path)
    original = v1_session_path.read_bytes()
    compaction_id = session.append_compaction_persisted(
        summary="durable summary", kept_from_entry_id=None, tokens_before=900
    )
    assert session.leaf_id == compaction_id
    after_compaction = v1_session_path.read_bytes()
    assert after_compaction.startswith(original)

    _fail_next_open(monkeypatch, "a", "write")
    with pytest.raises(OSError):
        session.append_message_persisted(UserMessage(content="continue"))

    # The confirmed compaction stays active; the continuation is gone everywhere.
    assert session.leaf_id == compaction_id
    assert [e.id for e in session.entries] == ["msg-1", "cmp-1", compaction_id]
    assert isinstance(session.entries[-1], CompactionEntry)
    assert session.get_entry(compaction_id) is not None
    assert session._persisted_entries_count == 3
    assert session._append_blocked is False
    assert v1_session_path.read_bytes() == after_compaction

    loaded = Session.load(v1_session_path)
    summaries = [e.summary for e in loaded.entries if isinstance(e, CompactionEntry)]
    assert summaries == ["legacy summary", "durable summary"]

    # A later unrelated save chains onto the confirmed compaction; no continuation appears.
    new_id = session.append_message(user_message)
    session.ensure_persisted()
    loaded = Session.load(v1_session_path)
    assert [e.id for e in loaded.entries] == ["msg-1", "cmp-1", compaction_id, new_id]
    new_entry = loaded.get_entry(new_id)
    assert isinstance(new_entry, MessageEntry)
    assert new_entry.parent_id == compaction_id
    latest = session.compacted_view.latest_compaction
    assert latest is not None
    assert latest.id == compaction_id


def test_blocked_after_uncertain_continuation_rollback(v1_session_path, monkeypatch):
    session = Session.load(v1_session_path)
    compaction_id = session.append_compaction_persisted(
        summary="kept summary", kept_from_entry_id=None, tokens_before=1
    )
    _fail_next_open(monkeypatch, "a", "write")

    def _fail_truncate(*args, **kwargs):
        raise OSError("simulated truncate failure")

    monkeypatch.setattr("os.truncate", _fail_truncate)

    with pytest.raises(RuntimeError, match="unknown state") as exc_info:
        session.append_message_persisted(UserMessage(content="continue"))
    assert isinstance(exc_info.value.__cause__, OSError)
    assert session._append_blocked is True

    # The last confirmed compaction remains exposed in memory.
    assert session.leaf_id == compaction_id
    assert isinstance(session.entries[-1], CompactionEntry)
    latest = session.compacted_view.latest_compaction
    assert latest is not None
    assert latest.id == compaction_id

    corrupted = v1_session_path.read_bytes()
    open_calls = []

    def _forbidden_open(*args, **kwargs):
        open_calls.append((args, kwargs))
        raise AssertionError("session file must not be opened while append is blocked")

    monkeypatch.setattr("kon.session.open", _forbidden_open, raising=False)

    with pytest.raises(RuntimeError, match="unknown state"):
        session.ensure_persisted()
    with pytest.raises(RuntimeError, match="unknown state"):
        session.append_message_persisted(UserMessage(content="again"))

    assert open_calls == []
    assert v1_session_path.read_bytes() == corrupted


@pytest.mark.parametrize("fail_at", ["write", "flush"])
def test_confirmed_compaction_initial_write_failure_keeps_session_unflushed(
    tmp_path, monkeypatch, fail_at, user_message
):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)
    session = Session.create("/test/project")
    user_id = session.append_message(user_message)
    assert session.session_file is not None
    assert not session.session_file.exists()

    _fail_next_open(monkeypatch, "w", fail_at)
    with pytest.raises(OSError):
        session.append_compaction_persisted(
            summary="lost", tokens_before=1, kept_from_entry_id=user_id
        )

    # Only the unconfirmed compaction is removed; the buffered user entry stays pending.
    assert [e.id for e in session.all_entries] == [user_id]
    assert session.leaf_id == user_id
    assert session._flushed is False
    assert session._persisted_entries_count == 0
    assert session._persisted_size == 0
    assert session._append_blocked is False

    # The next ordinary write rewrites the whole file without the failed compaction.
    assistant_id = session.append_message(AssistantMessage(content=[TextContent(text="hi")]))
    assert session.session_file.exists()
    loaded = Session.load(session.session_file)
    assert [e.id for e in loaded.entries] == [user_id, assistant_id]


@pytest.mark.parametrize("fail_at", ["write", "flush"])
def test_confirmed_compaction_initial_write_failure_leaves_no_file(
    tmp_path, monkeypatch, fail_at, user_message
):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)
    session = Session.create("/test/project")
    user_id = session.append_message(user_message)
    assert session.session_file is not None
    assert not session.session_file.exists()

    # The injected failure leaves bytes buffered in the file object, so
    # close() would drain the unconfirmed compaction into the temp file if
    # _write_all did not unlink it before re-raising.
    _fail_next_open(monkeypatch, "w", fail_at)
    with pytest.raises(OSError):
        session.append_compaction_persisted(
            summary="lost", tokens_before=1, kept_from_entry_id=user_id
        )

    # Memory rollback and disk cleanup agree before any subsequent save.
    assert [e.id for e in session.all_entries] == [user_id]
    assert session.leaf_id == user_id
    assert session._flushed is False
    assert session._persisted_entries_count == 0
    assert not session.session_file.exists()

    assistant_id = session.append_message(AssistantMessage(content=[TextContent(text="hi")]))
    loaded = Session.load(session.session_file)
    assert [e.id for e in loaded.entries] == [user_id, assistant_id]


@pytest.mark.parametrize("fail_at", ["write", "flush"])
def test_confirmed_initial_write_preserves_partial_first_reply(
    tmp_path, monkeypatch, fail_at, user_message
):
    """A failed confirmed initial write must not clobber a partial first reply.

    The ordinary first reply leaves a recoverable prefix on disk; the
    confirmed compaction write publishes atomically, so its failure leaves
    that file byte-for-byte intact, and a later retry still lands cleanly.
    """
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)
    session = Session.create("/test/project")
    user_id = session.append_message(user_message)

    # Simulate a disk-full during the ordinary first reply: the header and
    # user entry land intact, the assistant entry is truncated, write() raises.
    real_open = open
    state = {"failed": False}

    class _TruncatingWriter:
        def __init__(self, f):
            self._f = f

        def __enter__(self):
            self._f.__enter__()
            return self

        def __exit__(self, *exc):
            return self._f.__exit__(*exc)

        def write(self, data):
            if state["failed"]:
                return self._f.write(data)
            state["failed"] = True
            second_newline = data.index("\n", data.index("\n") + 1)
            self._f.write(data[: second_newline + 1 + 48])
            raise OSError("simulated disk full")

        def __getattr__(self, name):
            return getattr(self._f, name)

    def fake_open(file, open_mode="r", *args, **kwargs):
        f = real_open(file, open_mode, *args, **kwargs)
        if open_mode == "w" and not state["failed"]:
            return _TruncatingWriter(f)
        return f

    monkeypatch.setattr("kon.session.open", fake_open, raising=False)

    with pytest.raises(OSError, match="simulated disk full"):
        session.append_message(AssistantMessage(content=[TextContent(text="hi")]))

    assert session.session_file is not None
    assert session._flushed is False
    assert session.session_file.exists()
    partial_bytes = session.session_file.read_bytes()
    assistant_id = session.all_entries[-1].id

    _fail_next_open(monkeypatch, "w", fail_at)
    with pytest.raises(OSError):
        session.append_compaction_persisted(
            summary="lost summary", tokens_before=1, kept_from_entry_id=user_id
        )

    # Memory rollback removed only the unconfirmed compaction; the pending
    # ordinary entries stay.
    assert [e.id for e in session.all_entries] == [user_id, assistant_id]
    assert session.leaf_id == assistant_id
    assert session._flushed is False
    assert session._persisted_entries_count == 0
    assert session._persisted_size == 0
    assert session._append_blocked is False

    # The partial first reply is byte-for-byte intact and no temp file is left.
    assert session.session_file.read_bytes() == partial_bytes
    assert list(session.session_file.parent.glob("*.tmp")) == []

    loaded = Session.load(session.session_file)
    assert [e.id for e in loaded.entries] == [user_id]
    assert loaded.messages == [user_message]
    assert not loaded.has_compaction

    # Control: a retried confirmed write publishes header + pending entries +
    # compaction atomically over the partial file.
    compaction_id = session.append_compaction_persisted(
        summary="confirmed summary", tokens_before=1, kept_from_entry_id=user_id
    )

    assert session._flushed is True
    assert [e.id for e in session.all_entries] == [user_id, assistant_id, compaction_id]

    loaded = Session.load(session.session_file)
    assert [e.id for e in loaded.entries] == [user_id, assistant_id, compaction_id]
    compaction = loaded.get_entry(compaction_id)
    assert isinstance(compaction, CompactionEntry)
    assert compaction.summary == "confirmed summary"
    assert compaction.kept_from_entry_id == user_id
    assert list(session.session_file.parent.glob("*.tmp")) == []


def test_confirmed_append_indexes_entry_before_persisting(tmp_path, monkeypatch, user_message):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)
    session = Session.create("/test/project")
    session.append_message(user_message)
    session.append_message(AssistantMessage(content=[TextContent(text="hi")]))
    assert session.session_file is not None
    assert session.session_file.exists()

    lengths_seen = []
    real_ensure = session.ensure_persisted

    def spy():
        lengths_seen.append(len(session._entries))
        return real_ensure()

    monkeypatch.setattr(session, "ensure_persisted", spy)

    before_len = len(session._entries)
    compaction_id = session.append_compaction_persisted(summary="s", tokens_before=1)
    continuation_id = session.append_message_persisted(UserMessage(content="c"))

    # Each confirmed append indexed its entry first, then persisted exactly once.
    assert lengths_seen == [before_len + 1, before_len + 2]
    assert session.get_entry(compaction_id) is not None
    assert session.get_entry(continuation_id) is not None


def test_append_custom_message_persisted_forces_initial_write(tmp_path, monkeypatch):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)
    session = Session.create("/test/project")
    user_id = session.append_message(UserMessage(content="hello"))
    assert session.session_file is not None
    assert not session.session_file.exists()

    entry_id = session.append_custom_message_persisted("handoff_note", "confirmed", display=False)

    assert session.session_file.exists()
    loaded = Session.load(session.session_file)
    assert [e.id for e in loaded.entries] == [user_id, entry_id]
    custom = loaded.get_entry(entry_id)
    assert isinstance(custom, CustomMessageEntry)
    assert custom.custom_type == "handoff_note"
    assert custom.display is False
    assert loaded.leaf_id == entry_id


@pytest.mark.parametrize("fail_at", ["write", "flush"])
def test_append_custom_message_persisted_rolls_back_unconfirmed_tail(
    v1_session_path, monkeypatch, fail_at
):
    session = Session.load(v1_session_path)
    original = v1_session_path.read_bytes()
    _fail_next_open(monkeypatch, "a", fail_at)

    with pytest.raises(OSError):
        session.append_custom_message_persisted("note", "lost")

    assert v1_session_path.read_bytes() == original
    assert session.leaf_id == "cmp-1"
    assert [e.id for e in session.entries] == ["msg-1", "cmp-1"]
    assert session._persisted_entries_count == 2

    session.ensure_persisted()
    loaded = Session.load(v1_session_path)
    assert [e.id for e in loaded.entries] == ["msg-1", "cmp-1"]


def test_plain_appends_keep_delayed_initial_write(tmp_path, monkeypatch, user_message):
    monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)
    session = Session.create("/test/project")
    user_id = session.append_message(user_message)
    compaction_id = session.append_compaction(
        summary="buffered", kept_from_entry_id=user_id, tokens_before=10
    )
    second_user_id = session.append_message(UserMessage(content="still buffered"))
    assert session.session_file is not None
    assert not session.session_file.exists()

    assistant_id = session.append_message(AssistantMessage(content=[TextContent(text="hi")]))
    assert session.session_file.exists()

    loaded = Session.load(session.session_file)
    assert [e.id for e in loaded.entries] == [user_id, compaction_id, second_user_id, assistant_id]
    assert isinstance(loaded.entries[1], CompactionEntry)
    assert loaded.entries[1].summary == "buffered"
    assert isinstance(loaded.entries[3], MessageEntry)
