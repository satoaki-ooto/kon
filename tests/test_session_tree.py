import pytest

from kon.core.types import (
    AssistantMessage,
    StopReason,
    TextContent,
    ToolResultMessage,
    UserMessage,
)
from kon.session import LeafEntry, MessageEntry, Session, resolve_retention_boundary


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


def test_retention_follows_active_branch_and_never_moves_back():
    session = Session("tree", "/test", persist=False)
    root = session.append_message(UserMessage(content="root"))
    retained = session.append_message(UserMessage(content="branch"))
    initial = resolve_retention_boundary(session.active_entries)
    assert initial.latest_compaction is None
    assert initial.start_index == 0
    assert initial.invalid_compactions == ()

    session.append_compaction("one", 100, retained)
    tip = session.append_compaction("two", 100, retained)
    repeated = resolve_retention_boundary(session.active_entries)
    assert repeated.latest_compaction == session.get_entry(tip)
    assert repeated.start_index == 1
    assert repeated.invalid_compactions == ()

    hidden = session.append_compaction("three", 100, root)
    result = resolve_retention_boundary(session.active_entries)
    assert result.start_index == 5
    assert result.invalid_compactions == (session.get_entry(hidden),)

    session.move_to(root)
    sibling = session.append_compaction("other", 100, retained)
    other = resolve_retention_boundary(session.active_entries)
    assert other.start_index == 2
    assert other.invalid_compactions == (session.get_entry(sibling),)
    session.move_to(tip)
    assert resolve_retention_boundary(session.active_entries) == repeated


@pytest.mark.parametrize("target", ["missing", "future", "metadata", "assistant", "tool"])
def test_invalid_retention_discards_only_through_current_cut(target, monkeypatch):
    session = Session("tree", "/test", persist=False)
    ids = iter(["root", "assistant", "tool", "metadata", "cut", "future"])
    monkeypatch.setattr(session, "generate_id", ids.__next__)
    session.append_message(UserMessage(content="root"))
    session.append_message(AssistantMessage(content=[], stop_reason=StopReason.STOP))
    session.append_message(ToolResultMessage(tool_call_id="call", tool_name="read", content=[]))
    session.append_custom_message("note", "metadata")
    cut = session.append_compaction("summary", 100, target)
    session.append_message(UserMessage(content="future"))
    entries = session.active_entries

    result = resolve_retention_boundary(entries)
    assert result.invalid_compactions == (session.get_entry(cut),)
    assert entries[result.start_index :] == [entries[-1]]
