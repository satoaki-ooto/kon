import json

from kon.core.types import (
    AssistantMessage,
    StopReason,
    TextContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from kon.session import (
    CompactionEntry,
    LeafEntry,
    MessageEntry,
    Session,
    resolve_retention_boundary,
)


def _assistant_message(text: str = "answer") -> AssistantMessage:
    return AssistantMessage(content=[TextContent(text=text)], stop_reason=StopReason.STOP)


def test_tree_navigation_branches_without_overwriting(tmp_path, monkeypatch):
    monkeypatch.setattr(Session, "get_sessions_dir", staticmethod(lambda _cwd: tmp_path))
    session = Session.create(str(tmp_path), provider="openai", model_id="gpt-test")

    root_id = session.append_message(UserMessage(content="root"))
    session.append_message(
        AssistantMessage(content=[TextContent(text="root answer")], stop_reason=StopReason.STOP)
    )
    original_leaf = session.leaf_id

    session.move_to(root_id)
    branch_id = session.append_message(UserMessage(content="branch"))

    assert session.leaf_id == branch_id
    assert [m.content for m in session.messages if isinstance(m, UserMessage)] == [
        "root",
        "branch",
    ]
    assert original_leaf is not None
    assert session.get_entry(original_leaf) is not None
    assert len([e for e in session.all_entries if isinstance(e, MessageEntry)]) == 3


def test_leaf_navigation_persists(tmp_path, monkeypatch):
    monkeypatch.setattr(Session, "get_sessions_dir", staticmethod(lambda _cwd: tmp_path))
    session = Session.create(str(tmp_path), provider="openai", model_id="gpt-test")
    root_id = session.append_message(UserMessage(content="root"))
    session.append_message(
        AssistantMessage(content=[TextContent(text="root answer")], stop_reason=StopReason.STOP)
    )
    session.move_to(root_id)
    session.ensure_persisted()

    assert session.session_file is not None
    loaded = Session.load(session.session_file)

    assert loaded.leaf_id == root_id
    assert [m.content for m in loaded.messages if isinstance(m, UserMessage)] == ["root"]
    assert any(isinstance(e, LeafEntry) for e in loaded.all_entries)


def test_compaction_rejects_sibling_branch_entry_id(tmp_path, monkeypatch):
    monkeypatch.setattr(Session, "get_sessions_dir", staticmethod(lambda _cwd: tmp_path))
    session = Session.create(str(tmp_path), provider="openai", model_id="gpt-test")

    root_id = session.append_message(UserMessage(content="root"))
    session.append_message(_assistant_message())
    session.move_to(root_id)
    sibling_id = session.append_message(UserMessage(content="sibling"))
    session.move_to(root_id)
    session.append_message(UserMessage(content="active"))
    session.append_compaction(summary="s", kept_from_entry_id=sibling_id, tokens_before=10)

    assert sibling_id in {e.id for e in session.all_entries}
    boundary = resolve_retention_boundary(session.active_entries)

    latest = boundary.latest_compaction
    assert latest is not None
    assert boundary.effective_start_index == len(session.active_entries)
    assert boundary.has_invalid_references
    invalid = boundary.invalid_references[0]
    assert invalid.compaction_entry_id == latest.id
    assert invalid.kept_from_entry_id == sibling_id
    assert invalid.reason == "not_on_active_branch"


def test_branch_switches_resolve_independent_boundaries(tmp_path, monkeypatch):
    monkeypatch.setattr(Session, "get_sessions_dir", staticmethod(lambda _cwd: tmp_path))
    session = Session.create(str(tmp_path), provider="openai", model_id="gpt-test")

    root_id = session.append_message(UserMessage(content="root"))
    session.append_message(_assistant_message())
    compaction_a = session.append_compaction(
        summary="A", kept_from_entry_id=None, tokens_before=10
    )
    session.move_to(root_id)
    user_b = session.append_message(UserMessage(content="branch B"))
    compaction_b = session.append_compaction(
        summary="B", kept_from_entry_id=user_b, tokens_before=10
    )

    boundary_b = resolve_retention_boundary(session.active_entries)
    assert boundary_b.latest_compaction_index == 2
    assert boundary_b.effective_start_index == 1
    assert boundary_b.invalid_references == ()

    session.move_to(root_id)
    boundary_root = resolve_retention_boundary(session.active_entries)
    assert boundary_root.latest_compaction is None
    assert boundary_root.effective_start_index == 0

    session.move_to(compaction_a)
    boundary_a = resolve_retention_boundary(session.active_entries)
    assert boundary_a.latest_compaction_index == 2
    assert boundary_a.effective_start_index == 3
    assert boundary_a.invalid_references == ()

    session.move_to(compaction_b)
    boundary_b_again = resolve_retention_boundary(session.active_entries)
    assert boundary_b_again.latest_compaction_index == 2
    assert boundary_b_again.effective_start_index == 1
    assert boundary_b_again.invalid_references == ()


def test_branch_switches_compacted_view_and_reload(tmp_path, monkeypatch):
    monkeypatch.setattr(Session, "get_sessions_dir", staticmethod(lambda _cwd: tmp_path))
    session = Session.create(str(tmp_path), provider="openai", model_id="gpt-test")

    root_id = session.append_message(UserMessage(content="root"))
    session.append_message(_assistant_message("root answer"))

    # Keep-nothing branch: the compaction discards everything before it.
    session.move_to(root_id)
    session.append_message(UserMessage(content="branch A"))
    session.append_compaction(summary="summary A", kept_from_entry_id=None, tokens_before=10)
    after_a = session.append_message(UserMessage(content="after A"))

    # Retained-turn branch: the compaction keeps from a real user message.
    session.move_to(root_id)
    user_b = session.append_message(UserMessage(content="branch B"))
    call_message = AssistantMessage(
        content=[ToolCall(id="t1", name="read", arguments={"path": "f.txt"})],
        stop_reason=StopReason.TOOL_USE,
    )
    call_b = session.append_message(call_message)
    result_message = ToolResultMessage(
        tool_call_id="t1", tool_name="read", content=[TextContent(text="contents")]
    )
    result_b = session.append_message(result_message)
    session.append_compaction(summary="summary B", kept_from_entry_id=user_b, tokens_before=10)
    after_b = session.append_message(UserMessage(content="after B"))

    assert session.session_file is not None
    session.ensure_persisted()

    root_msg = UserMessage(content="root")
    user_a_msg = UserMessage(content="branch A")
    after_a_msg = UserMessage(content="after A")
    user_b_msg = UserMessage(content="branch B")
    after_b_msg = UserMessage(content="after B")
    summary_a = (
        UserMessage(content="What did we do so far?"),
        AssistantMessage(content=[TextContent(text="summary A")], stop_reason=StopReason.STOP),
    )
    summary_b = (
        UserMessage(content="What did we do so far?"),
        AssistantMessage(content=[TextContent(text="summary B")], stop_reason=StopReason.STOP),
    )

    cases = [
        # Uncompacted ancestor: no summary pair, every active message kept.
        (root_id, (), [root_id], [root_msg], [root_msg]),
        # Keep-nothing branch: only messages after that compaction.
        (
            after_a,
            summary_a,
            [after_a],
            [*summary_a, after_a_msg],
            [root_msg, user_a_msg, after_a_msg],
        ),
        # Retained-turn branch: retained turn plus tool pair and newer message.
        (
            after_b,
            summary_b,
            [user_b, call_b, result_b, after_b],
            [*summary_b, user_b_msg, call_message, result_message, after_b_msg],
            [root_msg, user_b_msg, call_message, result_message, after_b_msg],
        ),
    ]
    for leaf, summary, entry_ids, expected_messages, expected_all in cases:
        session.move_to(leaf)
        loaded = Session.load(session.session_file)

        view = session.compacted_view
        assert view.summary_messages == summary
        assert [entry.id for entry in view.message_entries] == entry_ids
        assert session.messages == expected_messages
        assert session.all_messages == expected_all
        assert loaded.compacted_view == view
        assert loaded.messages == session.messages
        assert loaded.all_messages == session.all_messages


def test_consecutive_explicit_id_cuts_across_turns():
    session = Session.in_memory(provider="openai", model_id="gpt-test")

    u1 = session.append_message(UserMessage(content="one"))
    u2 = session.append_message(UserMessage(content="two"))
    session.append_compaction(summary="c1", kept_from_entry_id=u2, tokens_before=10)

    boundary = resolve_retention_boundary(session.active_entries)
    assert boundary.latest_compaction_index == 2
    assert boundary.effective_start_index == 1

    u3 = session.append_message(UserMessage(content="three"))
    session.append_compaction(summary="c2", kept_from_entry_id=u2, tokens_before=10)

    boundary = resolve_retention_boundary(session.active_entries)
    assert boundary.latest_compaction_index == 4
    assert boundary.effective_start_index == 1
    assert boundary.invalid_references == ()

    session.append_message(UserMessage(content="four"))
    session.append_compaction(summary="c3", kept_from_entry_id=u3, tokens_before=10)

    boundary = resolve_retention_boundary(session.active_entries)
    assert boundary.latest_compaction_index == 6
    assert boundary.effective_start_index == 3
    assert boundary.invalid_references == ()

    c4 = session.append_compaction(summary="c4", kept_from_entry_id=u1, tokens_before=10)

    boundary = resolve_retention_boundary(session.active_entries)
    assert boundary.latest_compaction_index == 7
    assert boundary.effective_start_index == 8
    assert boundary.has_invalid_references
    invalid = boundary.invalid_references[0]
    assert invalid.compaction_entry_id == c4
    assert invalid.kept_from_entry_id == u1
    assert invalid.reason == "before_previous_boundary"


def test_resolution_does_not_mutate_entries_or_session_file(tmp_path, monkeypatch):
    monkeypatch.setattr(Session, "get_sessions_dir", staticmethod(lambda _cwd: tmp_path))
    session = Session.create(str(tmp_path), provider="openai", model_id="gpt-test")

    user_id = session.append_message(UserMessage(content="root"))
    session.append_message(_assistant_message())
    compaction_id = session.append_compaction(
        summary="s", kept_from_entry_id=user_id, tokens_before=10
    )
    session.move_to(compaction_id)

    session_file = session.session_file
    assert session_file is not None
    assert session_file.exists()
    bytes_before = session_file.read_bytes()
    mtime_before = session_file.stat().st_mtime_ns
    all_before = [e.model_dump_json() for e in session.all_entries]
    active_before = [e.model_dump_json() for e in session.active_entries]

    boundary = resolve_retention_boundary(session.active_entries)

    assert boundary.latest_compaction_index == 2
    assert boundary.effective_start_index == 0
    assert boundary.invalid_references == ()
    assert session_file.read_bytes() == bytes_before
    assert session_file.stat().st_mtime_ns == mtime_before
    assert [e.model_dump_json() for e in session.all_entries] == all_before
    assert [e.model_dump_json() for e in session.active_entries] == active_before


def test_load_legacy_null_and_empty_boundaries_prevent_revival(tmp_path):
    path = tmp_path / "session.jsonl"
    timestamp = "2024-01-01T00:00:00+00:00"
    lines = [
        {
            "type": "header",
            "version": 1,
            "id": "s1",
            "timestamp": timestamp,
            "cwd": "/test/project",
        },
        {
            "type": "message",
            "id": "msg-1",
            "parent_id": None,
            "timestamp": timestamp,
            "message": {"role": "user", "content": "hello"},
        },
        {
            "type": "compaction",
            "id": "cmp-legacy",
            "parent_id": "msg-1",
            "timestamp": timestamp,
            "summary": "legacy",
            "first_kept_entry_id": "msg-1",
            "tokens_before": 10,
        },
        {
            "type": "compaction",
            "id": "cmp-null",
            "parent_id": "cmp-legacy",
            "timestamp": timestamp,
            "summary": "null",
            "kept_from_entry_id": None,
            "tokens_before": 10,
        },
        {
            "type": "compaction",
            "id": "cmp-empty",
            "parent_id": "cmp-null",
            "timestamp": timestamp,
            "summary": "empty",
            "kept_from_entry_id": "",
            "tokens_before": 10,
        },
        {
            "type": "compaction",
            "id": "cmp-revive",
            "parent_id": "cmp-empty",
            "timestamp": timestamp,
            "summary": "revive",
            "kept_from_entry_id": "msg-1",
            "tokens_before": 10,
        },
    ]
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))
    bytes_before = path.read_bytes()
    mtime_before = path.stat().st_mtime_ns

    session = Session.load(path)

    legacy = session.get_entry("cmp-legacy")
    assert isinstance(legacy, CompactionEntry)
    assert legacy.kept_from_entry_id is None

    boundary = resolve_retention_boundary(session.active_entries)

    assert boundary.latest_compaction_index == 4
    assert boundary.effective_start_index == 5
    assert [ref.reason for ref in boundary.invalid_references] == [
        "empty_id",
        "before_previous_boundary",
    ]
    assert boundary.invalid_references[0].compaction_entry_id == "cmp-empty"
    assert boundary.invalid_references[0].kept_from_entry_id == ""
    assert boundary.invalid_references[1].compaction_entry_id == "cmp-revive"
    assert boundary.invalid_references[1].kept_from_entry_id == "msg-1"

    assert path.read_bytes() == bytes_before
    assert path.stat().st_mtime_ns == mtime_before
