import json
import logging
from pathlib import Path

import pytest
from pydantic import ValidationError

from kon.core.types import AssistantMessage, Message, StopReason, TextContent, UserMessage
from kon.session import CompactionEntry, EntryBase, Session

_TIMESTAMP = "2026-01-01T00:00:01+00:00"


def _user_msg_json(text: str) -> dict:
    return {"role": "user", "content": text}


def _assistant_msg_json(text: str) -> dict:
    return {
        "role": "assistant",
        "content": [{"type": "text", "text": text}],
        "stop_reason": "stop",
    }


def _tool_result_msg_json() -> dict:
    return {
        "role": "tool_result",
        "tool_call_id": "tool-1",
        "tool_name": "read",
        "content": [{"type": "text", "text": "tool output"}],
    }


def _msg_entry(entry_id: str, parent_id: str | None, message: dict) -> dict:
    return {
        "type": "message",
        "id": entry_id,
        "parent_id": parent_id,
        "timestamp": _TIMESTAMP,
        "message": message,
    }


def _compaction_entry(entry_id: str, parent_id: str | None, **kwargs: object) -> dict:
    entry: dict[str, object] = {
        "type": "compaction",
        "id": entry_id,
        "parent_id": parent_id,
        "timestamp": _TIMESTAMP,
        "summary": "summary",
        "tokens_before": 1000,
    }
    entry.update(kwargs)
    return entry


def _write_session_file(path: Path, version: int, entries: list[dict]) -> Path:
    header = {
        "type": "header",
        "version": version,
        "id": "test-session",
        "timestamp": "2026-01-01T00:00:00+00:00",
        "cwd": "/test/project",
    }
    path.write_text("\n".join(json.dumps(e) for e in [header, *entries]) + "\n")
    return path


def _assistant(text: str) -> AssistantMessage:
    return AssistantMessage(content=[TextContent(text=text)], stop_reason=StopReason.STOP)


def _message_text(message: Message) -> str:
    if isinstance(message, UserMessage):
        return message.content if isinstance(message.content, str) else ""
    if isinstance(message, AssistantMessage):
        return "".join(part.text for part in message.content if isinstance(part, TextContent))
    return ""


class TestSessionHeaderVersion:
    def test_new_session_persists_version_2(self, tmp_path, monkeypatch):
        monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)

        session = Session.create("/test/project")
        session.append_message(UserMessage(content="hello"))
        session.append_message(_assistant("hi"))

        assert session.session_file is not None
        header = json.loads(session.session_file.read_text().splitlines()[0])
        assert header["version"] == 2

    @pytest.mark.parametrize("version", [0, 3, 999])
    def test_load_rejects_unsupported_header_version(self, tmp_path, version):
        # The malformed compaction entry (missing both retention keys) proves the
        # version check fires before any entry-shape validation.
        path = _write_session_file(
            tmp_path / f"v{version}.jsonl", version, [_compaction_entry("c1", None)]
        )

        with pytest.raises(ValueError, match="Unsupported session version") as excinfo:
            Session.load(path)
        assert "supported: 1..2" in str(excinfo.value)
        assert str(version) in str(excinfo.value)

    def test_load_accepts_legacy_version_1(self, tmp_path):
        path = _write_session_file(
            tmp_path / "v1.jsonl",
            1,
            [
                _msg_entry("m1", None, _user_msg_json("hello")),
                _msg_entry("m2", "m1", _assistant_msg_json("hi")),
            ],
        )

        loaded = Session.load(path)

        assert loaded.id == "test-session"
        assert [m.role for m in loaded.messages] == ["user", "assistant"]

    def test_build_session_info_returns_none_for_unsupported_versions(self, tmp_path, monkeypatch):
        monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)
        supported = _write_session_file(
            tmp_path / "v1.jsonl", 1, [_msg_entry("m1", None, _user_msg_json("hello"))]
        )
        for version in (0, 3):
            _write_session_file(
                tmp_path / f"v{version}.jsonl",
                version,
                [_msg_entry("m1", None, _user_msg_json("hello"))],
            )

        assert Session.build_session_info(supported) is not None
        for version in (0, 3):
            assert Session.build_session_info(tmp_path / f"v{version}.jsonl") is None

        sessions = Session.list("/test/project")
        assert [s.path.name for s in sessions] == ["v1.jsonl"]


class TestCompactionEntrySchema:
    @pytest.mark.parametrize("kept", [None, "entry-123"])
    def test_serializes_kept_from_entry_id_and_omits_legacy_key(self, kept):
        entry = CompactionEntry(
            id="c1",
            parent_id=None,
            timestamp=_TIMESTAMP,
            summary="s",
            kept_from_entry_id=kept,
            tokens_before=10,
        )

        payload = json.loads(entry.model_dump_json())

        assert payload["kept_from_entry_id"] == kept
        assert "first_kept_entry_id" not in payload

    def test_append_compaction_persists_v2_format(self, tmp_path, monkeypatch):
        monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)

        session = Session.create("/test/project")
        session.append_message(UserMessage(content="hello"))
        session.append_message(_assistant("hi"))
        session.append_compaction(summary="sum", kept_from_entry_id=None, tokens_before=50)
        session.append_message(UserMessage(content="next"))
        session.append_message(_assistant("ok"))

        assert session.session_file is not None
        compaction_lines = [
            json.loads(line)
            for line in session.session_file.read_text().splitlines()
            if json.loads(line)["type"] == "compaction"
        ]
        assert len(compaction_lines) == 1
        assert compaction_lines[0]["kept_from_entry_id"] is None
        assert "first_kept_entry_id" not in compaction_lines[0]

    @pytest.mark.parametrize("kept", [None, "entry-123"])
    def test_legacy_v1_schema_rejects_new_format_payload(self, kept):
        class _LegacyV1CompactionEntry(EntryBase):
            type: str = "compaction"
            summary: str
            first_kept_entry_id: str
            tokens_before: int

        entry = CompactionEntry(
            id="c1",
            parent_id=None,
            timestamp=_TIMESTAMP,
            summary="s",
            kept_from_entry_id=kept,
            tokens_before=10,
        )
        payload = json.loads(entry.model_dump_json())

        with pytest.raises(ValidationError):
            _LegacyV1CompactionEntry.model_validate(payload)

    @pytest.mark.parametrize("kept", ["new-id", None])
    def test_both_retention_keys_prefers_kept_from_entry_id(self, kept):
        payload = {
            "type": "compaction",
            "id": "c1",
            "parent_id": None,
            "timestamp": _TIMESTAMP,
            "summary": "s",
            "tokens_before": 10,
            "kept_from_entry_id": kept,
            "first_kept_entry_id": "legacy-id",
        }

        entry = CompactionEntry.model_validate(payload)

        assert entry.kept_from_entry_id == kept

    def test_missing_both_retention_keys_fails_validation(self):
        payload = {
            "type": "compaction",
            "id": "c1",
            "parent_id": None,
            "timestamp": _TIMESTAMP,
            "summary": "s",
            "tokens_before": 10,
        }

        with pytest.raises(ValidationError, match="kept_from_entry_id"):
            CompactionEntry.model_validate(payload)

    @pytest.mark.parametrize("legacy_value", [123, None])
    def test_legacy_first_kept_entry_id_must_be_string(self, legacy_value):
        payload = {
            "type": "compaction",
            "id": "c1",
            "parent_id": None,
            "timestamp": _TIMESTAMP,
            "summary": "s",
            "tokens_before": 10,
            "first_kept_entry_id": legacy_value,
        }

        with pytest.raises(ValidationError, match="first_kept_entry_id"):
            CompactionEntry.model_validate(payload)

    def test_kept_from_entry_id_must_be_string_or_null(self):
        payload = {
            "type": "compaction",
            "id": "c1",
            "parent_id": None,
            "timestamp": _TIMESTAMP,
            "summary": "s",
            "tokens_before": 10,
            "kept_from_entry_id": 123,
        }

        with pytest.raises(ValidationError):
            CompactionEntry.model_validate(payload)


class TestMixedVersionSession:
    def test_v1_session_with_appended_v2_compaction_preserves_kept_messages(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)

        session = Session.create("/test/project")
        session.append_message(UserMessage(content="old question"))
        session.append_message(_assistant("old answer"))
        old_leaf_id = session.leaf_id

        # Downgrade the header to version 1 to simulate a legacy session file.
        assert session.session_file is not None
        lines = session.session_file.read_text().splitlines()
        header = json.loads(lines[0])
        header["version"] = 1
        lines[0] = json.dumps(header)
        session.session_file.write_text("\n".join(lines) + "\n")

        # Inject a legacy-format compaction entry (first_kept_entry_id only).
        with open(session.session_file, "a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    _compaction_entry(
                        "legacy-compaction",
                        old_leaf_id,
                        summary="legacy summary",
                        first_kept_entry_id="old-question",
                        tokens_before=500,
                    )
                )
                + "\n"
            )

        loaded = Session.load(session.session_file)
        legacy_entries = [e for e in loaded.entries if isinstance(e, CompactionEntry)]
        assert len(legacy_entries) == 1
        assert legacy_entries[0].kept_from_entry_id is None

        kept_user_id = loaded.append_message(UserMessage(content="kept question"))
        loaded.append_message(_assistant("kept answer"))
        loaded.append_compaction(
            summary="v2 summary", kept_from_entry_id=kept_user_id, tokens_before=900
        )
        loaded.append_message(UserMessage(content="after compaction"))
        loaded.append_message(_assistant("after answer"))

        reloaded = Session.load(session.session_file)
        view = reloaded.compacted_view_items()

        assert view.has_summary is True
        assert view.segment_start == 4
        assert view.items[0][0] is None
        assert view.items[1][0] is None
        assert view.items[2][0] == kept_user_id

        texts = [_message_text(m) for _, m in view.items]
        assert texts == [
            "What did we do so far?",
            "v2 summary",
            "kept question",
            "kept answer",
            "after compaction",
            "after answer",
        ]
        assert "old question" not in texts
        assert "legacy summary" not in texts

    def test_load_prefers_kept_from_entry_id_when_both_keys_present(self, tmp_path):
        path = _write_session_file(
            tmp_path / "both.jsonl",
            2,
            [
                _msg_entry("u1", None, _user_msg_json("old")),
                _msg_entry("a1", "u1", _assistant_msg_json("old answer")),
                _msg_entry("u2", "a1", _user_msg_json("kept")),
                _msg_entry("a2", "u2", _assistant_msg_json("kept answer")),
                _compaction_entry(
                    "c1",
                    "a2",
                    summary="both keys",
                    kept_from_entry_id="u2",
                    first_kept_entry_id="u1",
                    tokens_before=100,
                ),
                _msg_entry("u3", "c1", _user_msg_json("new")),
                _msg_entry("a3", "u3", _assistant_msg_json("new answer")),
            ],
        )

        loaded = Session.load(path)

        compaction = next(e for e in loaded.entries if isinstance(e, CompactionEntry))
        assert compaction.kept_from_entry_id == "u2"
        texts = [_message_text(m) for m in loaded.messages]
        assert texts == [
            "What did we do so far?",
            "both keys",
            "kept",
            "kept answer",
            "new",
            "new answer",
        ]


class TestInvalidKeptFromTargets:
    # Session.load resolves the compacted view once, so warnings fire during
    # load; caplog must wrap the load call itself.
    def test_unknown_entry_id_warns_once_and_falls_back_to_keep_nothing(self, tmp_path, caplog):
        path = _write_session_file(
            tmp_path / "unknown.jsonl",
            2,
            [
                _msg_entry("u1", None, _user_msg_json("old")),
                _msg_entry("a1", "u1", _assistant_msg_json("old answer")),
                _compaction_entry("c1", "a1", summary="S", kept_from_entry_id="missing-id"),
                _msg_entry("u2", "c1", _user_msg_json("new")),
                _msg_entry("a2", "u2", _assistant_msg_json("new answer")),
            ],
        )

        with caplog.at_level(logging.WARNING, logger="kon.session"):
            loaded = Session.load(path)
            loaded.compacted_view_items()
            assert loaded.messages
            loaded.compacted_view_items()

        texts = [_message_text(m) for m in loaded.messages]
        assert texts == ["What did we do so far?", "S", "new", "new answer"]

        warnings = [
            r
            for r in caplog.records
            if r.name == "kon.session" and "kept_from_entry_id" in r.getMessage()
        ]
        assert len(warnings) == 1
        assert "missing-id" in warnings[0].getMessage()

    def test_target_after_compaction_warns_and_falls_back(self, tmp_path, caplog):
        path = _write_session_file(
            tmp_path / "forward.jsonl",
            2,
            [
                _msg_entry("u1", None, _user_msg_json("old")),
                _msg_entry("a1", "u1", _assistant_msg_json("old answer")),
                _compaction_entry("c1", "a1", summary="S", kept_from_entry_id="u2"),
                _msg_entry("u2", "c1", _user_msg_json("new")),
                _msg_entry("a2", "u2", _assistant_msg_json("new answer")),
            ],
        )

        with caplog.at_level(logging.WARNING, logger="kon.session"):
            loaded = Session.load(path)
            view = loaded.compacted_view_items()

        texts = [_message_text(m) for _, m in view.items]
        assert texts == ["What did we do so far?", "S", "new", "new answer"]
        assert any(
            r.name == "kon.session" and "kept_from_entry_id" in r.getMessage()
            for r in caplog.records
        )

    @pytest.mark.parametrize("target_id", ["a1", "t1"])
    def test_non_user_message_target_warns_and_falls_back(self, tmp_path, caplog, target_id):
        path = _write_session_file(
            tmp_path / f"nonuser-{target_id}.jsonl",
            2,
            [
                _msg_entry("u1", None, _user_msg_json("old")),
                _msg_entry("a1", "u1", _assistant_msg_json("old answer")),
                _msg_entry("t1", "a1", _tool_result_msg_json()),
                _compaction_entry("c1", "t1", summary="S", kept_from_entry_id=target_id),
                _msg_entry("u2", "c1", _user_msg_json("new")),
                _msg_entry("a2", "u2", _assistant_msg_json("new answer")),
            ],
        )

        with caplog.at_level(logging.WARNING, logger="kon.session"):
            loaded = Session.load(path)
            view = loaded.compacted_view_items()

        texts = [_message_text(m) for _, m in view.items]
        assert texts == ["What did we do so far?", "S", "new", "new answer"]
        assert any(
            r.name == "kon.session" and "kept_from_entry_id" in r.getMessage()
            for r in caplog.records
        )

    def test_target_before_previous_compaction_kept_start_warns(self, tmp_path, caplog):
        path = _write_session_file(
            tmp_path / "out-of-range.jsonl",
            2,
            [
                _msg_entry("u1", None, _user_msg_json("oldest")),
                _msg_entry("a1", "u1", _assistant_msg_json("oldest answer")),
                _msg_entry("u2", "a1", _user_msg_json("kept")),
                _msg_entry("a2", "u2", _assistant_msg_json("kept answer")),
                _compaction_entry("c1", "a2", summary="first", kept_from_entry_id="u2"),
                _msg_entry("u3", "c1", _user_msg_json("middle")),
                _msg_entry("a3", "u3", _assistant_msg_json("middle answer")),
                # u1 is before c1's effective kept start (u2), so it is invalid here.
                _compaction_entry("c2", "a3", summary="second", kept_from_entry_id="u1"),
                _msg_entry("u4", "c2", _user_msg_json("new")),
                _msg_entry("a4", "u4", _assistant_msg_json("new answer")),
            ],
        )

        with caplog.at_level(logging.WARNING, logger="kon.session"):
            loaded = Session.load(path)
            view = loaded.compacted_view_items()

        texts = [_message_text(m) for _, m in view.items]
        assert texts == ["What did we do so far?", "second", "new", "new answer"]
        assert any(r.name == "kon.session" and "u1" in r.getMessage() for r in caplog.records)


class TestCompactedView:
    def test_never_compacted_view_has_no_summary(self):
        session = Session.in_memory()
        u1 = session.append_message(UserMessage(content="q1"))
        a1 = session.append_message(_assistant("a1"))
        u2 = session.append_message(UserMessage(content="q2"))

        view = session.compacted_view_items()

        assert view.has_summary is False
        assert view.segment_start == 0
        assert [entry_id for entry_id, _ in view.items] == [u1, a1, u2]
        assert all(entry_id is not None for entry_id, _ in view.items)
        assert view.items[0][1].content == "q1"

    def test_view_with_valid_kept_from_retains_messages(self):
        session = Session.in_memory()
        session.append_message(UserMessage(content="q1"))
        session.append_message(_assistant("a1"))
        u2 = session.append_message(UserMessage(content="q2"))
        a2 = session.append_message(_assistant("a2"))
        session.append_compaction(summary="S", kept_from_entry_id=u2, tokens_before=10)
        u3 = session.append_message(UserMessage(content="q3"))
        a3 = session.append_message(_assistant("a3"))

        view = session.compacted_view_items()

        assert view.has_summary is True
        assert view.items[0][0] is None
        assert isinstance(view.items[0][1], UserMessage)
        assert view.items[0][1].content == "What did we do so far?"
        assert view.items[1][0] is None
        assert isinstance(view.items[1][1], AssistantMessage)
        assert _message_text(view.items[1][1]) == "S"

        assert [(eid, _message_text(m)) for eid, m in view.items[2:]] == [
            (u2, "q2"),
            (a2, "a2"),
            (u3, "q3"),
            (a3, "a3"),
        ]
        # First message appended after the compaction entry.
        assert view.segment_start == 4
        assert view.items[view.segment_start][0] == u3
        assert [m for _, m in view.items] == session.messages

    def test_view_with_keep_nothing_and_no_followers(self):
        session = Session.in_memory()
        session.append_message(UserMessage(content="q1"))
        session.append_message(_assistant("a1"))
        session.append_compaction(summary="S", kept_from_entry_id=None, tokens_before=10)

        view = session.compacted_view_items()

        assert view.has_summary is True
        assert len(view.items) == 2
        assert view.segment_start == len(view.items)

    def test_second_compaction_uses_latest_summary_and_segment(self):
        session = Session.in_memory()
        session.append_message(UserMessage(content="q1"))
        session.append_message(_assistant("a1"))
        u2 = session.append_message(UserMessage(content="q2"))
        session.append_message(_assistant("a2"))
        session.append_compaction(summary="first", kept_from_entry_id=u2, tokens_before=10)
        u3 = session.append_message(UserMessage(content="q3"))
        session.append_message(_assistant("a3"))
        session.append_compaction(summary="second", kept_from_entry_id=u3, tokens_before=20)
        u4 = session.append_message(UserMessage(content="q4"))

        view = session.compacted_view_items()

        texts = [_message_text(m) for _, m in view.items]
        assert texts == ["What did we do so far?", "second", "q3", "a3", "q4"]
        # q3/a3 are kept messages before the last compaction; q4 is the first
        # message of the current segment.
        assert view.segment_start == 4
        assert view.items[view.segment_start][0] == u4
