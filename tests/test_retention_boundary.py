import pytest

from kon.core.types import (
    AssistantMessage,
    StopReason,
    TextContent,
    ToolResultMessage,
    UserMessage,
)
from kon.session import (
    CompactionEntry,
    CustomMessageEntry,
    InvalidRetentionReference,
    MessageEntry,
    ModelChangeEntry,
    RetentionBoundary,
    SessionEntry,
    SessionInfoEntry,
    ThinkingLevelChangeEntry,
    resolve_retention_boundary,
)


def _user(entry_id: str) -> MessageEntry:
    return MessageEntry(
        id=entry_id, parent_id=None, timestamp="t", message=UserMessage(content=entry_id)
    )


def _assistant(entry_id: str) -> MessageEntry:
    return MessageEntry(
        id=entry_id,
        parent_id=None,
        timestamp="t",
        message=AssistantMessage(content=[TextContent(text="a")], stop_reason=StopReason.STOP),
    )


def _tool_result(entry_id: str) -> MessageEntry:
    return MessageEntry(
        id=entry_id,
        parent_id=None,
        timestamp="t",
        message=ToolResultMessage(
            tool_call_id="tc", tool_name="read", content=[TextContent(text="r")]
        ),
    )


def _compaction(entry_id: str, kept_from_entry_id: str | None) -> CompactionEntry:
    return CompactionEntry(
        id=entry_id,
        parent_id=None,
        timestamp="t",
        summary="s",
        kept_from_entry_id=kept_from_entry_id,
        tokens_before=1,
    )


def _model_change(entry_id: str) -> ModelChangeEntry:
    return ModelChangeEntry(
        id=entry_id, parent_id=None, timestamp="t", provider="openai", model_id="gpt"
    )


def _thinking_change(entry_id: str) -> ThinkingLevelChangeEntry:
    return ThinkingLevelChangeEntry(
        id=entry_id, parent_id=None, timestamp="t", thinking_level="high"
    )


def _custom_message(entry_id: str) -> CustomMessageEntry:
    return CustomMessageEntry(
        id=entry_id, parent_id=None, timestamp="t", custom_type="x", content="c"
    )


def _session_info(entry_id: str) -> SessionInfoEntry:
    return SessionInfoEntry(id=entry_id, parent_id=None, timestamp="t", name="n")


def _only_invalid(boundary: RetentionBoundary) -> InvalidRetentionReference:
    assert boundary.has_invalid_references
    assert len(boundary.invalid_references) == 1
    return boundary.invalid_references[0]


def test_empty_entries_resolve_to_zero():
    boundary = resolve_retention_boundary([])

    assert boundary.latest_compaction is None
    assert boundary.latest_compaction_index is None
    assert boundary.effective_start_index == 0
    assert boundary.invalid_references == ()
    assert not boundary.has_invalid_references


def test_no_compaction_starts_at_index_zero():
    boundary = resolve_retention_boundary([_user("u1"), _assistant("a1")])

    assert boundary.latest_compaction is None
    assert boundary.latest_compaction_index is None
    assert boundary.effective_start_index == 0
    assert boundary.invalid_references == ()


def test_explicit_none_kept_from_advances_past_compaction():
    compaction = _compaction("c1", None)
    boundary = resolve_retention_boundary([_user("u1"), compaction, _user("u2")])

    assert boundary.latest_compaction is compaction
    assert boundary.latest_compaction_index == 1
    assert boundary.effective_start_index == 2
    assert boundary.invalid_references == ()


def test_keep_nothing_compaction_as_last_entry_yields_empty_tail():
    entries: list[SessionEntry] = [_user("u1"), _assistant("a1"), _compaction("c1", None)]
    boundary = resolve_retention_boundary(entries)

    assert boundary.effective_start_index == len(entries)
    assert entries[boundary.effective_start_index :] == []


def test_legacy_first_kept_entry_id_normalizes_to_keep_nothing():
    legacy = CompactionEntry.model_validate(
        {
            "id": "c1",
            "parent_id": "u1",
            "timestamp": "t",
            "summary": "s",
            "first_kept_entry_id": "u1",
            "tokens_before": 1,
        }
    )
    assert legacy.kept_from_entry_id is None

    boundary = resolve_retention_boundary([_user("u1"), legacy, _user("u2")])

    assert boundary.latest_compaction is legacy
    assert boundary.effective_start_index == 2
    assert boundary.invalid_references == ()


def test_valid_user_message_sets_effective_start():
    compaction = _compaction("c1", "u2")
    boundary = resolve_retention_boundary([_user("u1"), _user("u2"), compaction])

    assert boundary.latest_compaction is compaction
    assert boundary.latest_compaction_index == 2
    assert boundary.effective_start_index == 1
    assert boundary.invalid_references == ()


def test_previously_retained_user_message_stays_valid():
    entries: list[SessionEntry] = [
        _user("u1"),
        _user("u2"),
        _compaction("c1", "u2"),
        _user("u3"),
        _compaction("c2", "u2"),
    ]
    boundary = resolve_retention_boundary(entries)

    assert boundary.latest_compaction_index == 4
    assert boundary.effective_start_index == 1
    assert boundary.invalid_references == ()


def test_later_compaction_can_advance_to_newer_user_message():
    entries: list[SessionEntry] = [
        _user("u1"),
        _user("u2"),
        _compaction("c1", "u2"),
        _user("u3"),
        _compaction("c2", "u3"),
    ]
    boundary = resolve_retention_boundary(entries)

    assert boundary.latest_compaction_index == 4
    assert boundary.effective_start_index == 3
    assert boundary.invalid_references == ()


def test_reference_hidden_by_earlier_compaction_is_rejected():
    entries: list[SessionEntry] = [
        _user("u1"),
        _user("u2"),
        _compaction("c1", "u2"),
        _user("u3"),
        _compaction("c2", "u1"),
    ]
    boundary = resolve_retention_boundary(entries)

    assert boundary.latest_compaction_index == 4
    assert boundary.effective_start_index == 5
    invalid = _only_invalid(boundary)
    assert invalid.compaction_entry_id == "c2"
    assert invalid.kept_from_entry_id == "u1"
    assert invalid.reason == "before_previous_boundary"


def test_invalid_fallback_blocks_revival_but_allows_in_window_target():
    entries: list[SessionEntry] = [
        _user("u1"),
        _compaction("c1", "missing"),
        _user("u2"),
        _compaction("c2", "u2"),
    ]
    boundary = resolve_retention_boundary(entries)

    assert boundary.latest_compaction_index == 3
    assert boundary.effective_start_index == 2
    invalid = _only_invalid(boundary)
    assert invalid.compaction_entry_id == "c1"
    assert invalid.reason == "not_on_active_branch"


def test_later_compaction_cannot_revive_range_discarded_by_fallback():
    entries: list[SessionEntry] = [
        _user("u1"),
        _compaction("c1", "missing"),
        _user("u2"),
        _compaction("c2", "u1"),
    ]
    boundary = resolve_retention_boundary(entries)

    assert boundary.effective_start_index == 4
    assert [ref.reason for ref in boundary.invalid_references] == [
        "not_on_active_branch",
        "before_previous_boundary",
    ]
    assert boundary.invalid_references[1].compaction_entry_id == "c2"


def test_empty_string_reference_is_invalid():
    compaction = _compaction("c1", "")
    boundary = resolve_retention_boundary([_user("u1"), compaction])

    assert boundary.effective_start_index == 2
    invalid = _only_invalid(boundary)
    assert invalid.compaction_entry_id == "c1"
    assert invalid.kept_from_entry_id == ""
    assert invalid.reason == "empty_id"


def test_missing_id_reference_is_invalid():
    boundary = resolve_retention_boundary([_user("u1"), _compaction("c1", "nope")])

    assert boundary.effective_start_index == 2
    invalid = _only_invalid(boundary)
    assert invalid.kept_from_entry_id == "nope"
    assert invalid.reason == "not_on_active_branch"


def test_self_reference_is_rejected():
    compaction = _compaction("c1", "c1")
    boundary = resolve_retention_boundary([_user("u1"), compaction])

    assert boundary.effective_start_index == 2
    invalid = _only_invalid(boundary)
    assert invalid.reason == "not_before_compaction"


def test_future_entry_reference_is_rejected():
    entries: list[SessionEntry] = [_user("u1"), _compaction("c1", "u2"), _user("u2")]
    boundary = resolve_retention_boundary(entries)

    assert boundary.effective_start_index == 2
    invalid = _only_invalid(boundary)
    assert invalid.kept_from_entry_id == "u2"
    assert invalid.reason == "not_before_compaction"


def test_reference_hidden_by_keep_nothing_is_rejected():
    entries: list[SessionEntry] = [
        _user("u1"),
        _compaction("c1", None),
        _user("u2"),
        _compaction("c2", "u1"),
    ]
    boundary = resolve_retention_boundary(entries)

    assert boundary.effective_start_index == 4
    invalid = _only_invalid(boundary)
    assert invalid.compaction_entry_id == "c2"
    assert invalid.reason == "before_previous_boundary"


@pytest.mark.parametrize(
    "make_entry",
    [_model_change, _thinking_change, _custom_message, _session_info],
    ids=["model_change", "thinking_level", "custom_message", "session_info"],
)
def test_non_message_entry_reference_is_rejected(make_entry):
    target = make_entry("x1")
    boundary = resolve_retention_boundary([target, _compaction("c1", "x1")])

    assert boundary.effective_start_index == 2
    invalid = _only_invalid(boundary)
    assert invalid.kept_from_entry_id == "x1"
    assert invalid.reason == "not_message_entry"


def test_earlier_compaction_entry_reference_is_rejected():
    # c1 retains u1 so it stays inside the active window; without that,
    # before_previous_boundary would fire before not_message_entry.
    entries: list[SessionEntry] = [_user("u1"), _compaction("c1", "u1"), _compaction("c2", "c1")]
    boundary = resolve_retention_boundary(entries)

    assert boundary.effective_start_index == 3
    invalid = _only_invalid(boundary)
    assert invalid.compaction_entry_id == "c2"
    assert invalid.kept_from_entry_id == "c1"
    assert invalid.reason == "not_message_entry"


@pytest.mark.parametrize(
    "make_entry", [_assistant, _tool_result], ids=["assistant", "tool_result"]
)
def test_non_user_message_reference_is_rejected(make_entry):
    target = make_entry("m1")
    boundary = resolve_retention_boundary([target, _compaction("c1", "m1")])

    assert boundary.effective_start_index == 2
    invalid = _only_invalid(boundary)
    assert invalid.kept_from_entry_id == "m1"
    assert invalid.reason == "not_user_message"


def test_resolution_does_not_mutate_inputs():
    entries: list[SessionEntry] = [
        _user("u1"),
        _compaction("c1", "missing"),
        _user("u2"),
        _compaction("c2", "u2"),
    ]
    snapshot = [entry.model_dump_json() for entry in entries]
    ids_before = [entry.id for entry in entries]

    boundary = resolve_retention_boundary(entries)

    assert boundary.has_invalid_references
    assert [entry.model_dump_json() for entry in entries] == snapshot
    assert [entry.id for entry in entries] == ids_before
