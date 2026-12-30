import asyncio
import json
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any, Literal

import pytest
from conftest import NonSelfClosingStream, non_self_closing_stream, scripted_stream
from pydantic import BaseModel

from kon.config import Config
from kon.core.compaction import generate_summary, is_overflow, summary_max_tokens
from kon.core.types import (
    AssistantMessage,
    StopReason,
    StreamDone,
    StreamError,
    StreamPart,
    TextContent,
    TextPart,
    ThinkPart,
    ToolCall,
    ToolCallDelta,
    ToolCallStart,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from kon.llm.providers.mock import MockProvider
from kon.loop import Agent, AgentConfig
from kon.runtime import ConversationRuntime
from kon.session import CompactionEntry, Session
from kon.ui.commands import CommandsMixin


class _RecordingProvider(MockProvider):
    """Captures the max_tokens passed to stream() for compaction assertions."""

    def __init__(self, max_tokens: int) -> None:
        from kon.llm.base import ProviderConfig

        super().__init__(ProviderConfig(max_tokens=max_tokens), scenario="simple_text")
        self.stream_max_tokens: int | None = None

    async def stream(self, *args, max_tokens: int | None = None, **kwargs):  # type: ignore[override]
        self.stream_max_tokens = max_tokens
        return await super().stream(*args, max_tokens=max_tokens, **kwargs)


# ---------------------------------------------------------------------------
# is_overflow tests
# ---------------------------------------------------------------------------


class TestIsOverflow:
    def test_below_threshold(self):
        usage = Usage(input_tokens=100_000, output_tokens=5_000)
        assert not is_overflow(
            usage, context_window=200_000, max_output_tokens=16_000, buffer_tokens=20_000
        )

    def test_at_threshold(self):
        # usable = 200_000 - min(20_000, 16_000) = 200_000 - 16_000 = 184_000
        usage = Usage(input_tokens=180_000, output_tokens=4_000)
        assert is_overflow(
            usage, context_window=200_000, max_output_tokens=16_000, buffer_tokens=20_000
        )

    def test_above_threshold(self):
        usage = Usage(input_tokens=190_000, output_tokens=5_000)
        assert is_overflow(
            usage, context_window=200_000, max_output_tokens=16_000, buffer_tokens=20_000
        )

    def test_cache_tokens_counted(self):
        # total = 100k + 5k + 50k + 30k = 185k, usable = 184k -> overflow
        usage = Usage(
            input_tokens=100_000,
            output_tokens=5_000,
            cache_read_tokens=50_000,
            cache_write_tokens=30_000,
        )
        assert is_overflow(
            usage, context_window=200_000, max_output_tokens=16_000, buffer_tokens=20_000
        )

    def test_buffer_smaller_than_max_output(self):
        # reserved = min(10_000, 32_000) = 10_000, usable = 200_000 - 10_000 = 190_000
        usage = Usage(input_tokens=185_000, output_tokens=5_000)
        assert is_overflow(
            usage, context_window=200_000, max_output_tokens=32_000, buffer_tokens=10_000
        )

    def test_buffer_larger_than_max_output(self):
        # reserved = min(20_000, 8_000) = 8_000, usable = 128_000 - 8_000 = 120_000
        usage = Usage(input_tokens=115_000, output_tokens=5_000)
        assert is_overflow(
            usage, context_window=128_000, max_output_tokens=8_000, buffer_tokens=20_000
        )

    def test_zero_usage_no_overflow(self):
        usage = Usage()
        assert not is_overflow(
            usage, context_window=200_000, max_output_tokens=16_000, buffer_tokens=20_000
        )

    def test_exact_boundary(self):
        # usable = 200_000 - min(20_000, 16_000) = 184_000
        # exactly at boundary -> overflow
        usage = Usage(input_tokens=184_000)
        assert is_overflow(
            usage, context_window=200_000, max_output_tokens=16_000, buffer_tokens=20_000
        )

    def test_one_below_boundary(self):
        usage = Usage(input_tokens=183_999)
        assert not is_overflow(
            usage, context_window=200_000, max_output_tokens=16_000, buffer_tokens=20_000
        )


# ---------------------------------------------------------------------------
# summary_max_tokens tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_generate_summary_raises_on_stream_error():
    provider = MockProvider(scenario="stream_error")

    with pytest.raises(RuntimeError, match="Something went wrong"):
        await generate_summary([UserMessage(content="Summarize this")], provider)


class TestSummaryMaxTokens:
    def test_clamps_to_remaining_budget(self):
        # window 196_608, conversation ~180_500 -> budget under default 16_384
        result = summary_max_tokens(196_608, 180_500, 16_384)
        assert result == 196_608 - 180_500 - 256

    def test_keeps_smaller_provider_default(self):
        # plenty of room, provider default is the smaller limit
        assert summary_max_tokens(200_000, 10_000, 4_096) == 4_096

    def test_returns_none_when_window_unknown(self):
        assert summary_max_tokens(None, 10_000, 16_384) is None

    def test_returns_none_when_window_exhausted(self):
        # conversation fills the window -> no room for a one-shot summary
        assert summary_max_tokens(196_608, 196_500, 16_384) is None

    def test_no_provider_default_uses_full_budget(self):
        assert summary_max_tokens(200_000, 10_000, None) == 200_000 - 10_000 - 256


# ---------------------------------------------------------------------------
# generate_summary stream completion tests
# ---------------------------------------------------------------------------


class TestGenerateSummaryStreamCompletion:
    @pytest.mark.asyncio
    async def test_stop_completion_returns_concatenated_text(self, provider_returning_stream):
        stream = scripted_stream(
            ThinkPart(think="reasoning"),
            TextPart(text="Summary "),
            TextPart(text="text"),
            StreamDone(stop_reason=StopReason.STOP),
        )
        provider = provider_returning_stream(stream)

        result = await generate_summary([UserMessage(content="hi")], provider)

        assert result == "Summary text"
        assert stream.aclose_count == 1

    @pytest.mark.asyncio
    async def test_stop_completion_ignores_parts_after_done(self, provider_returning_stream):
        stream = scripted_stream(
            TextPart(text="done"), StreamDone(stop_reason=StopReason.STOP), TextPart(text="LATE")
        )
        provider = provider_returning_stream(stream)

        result = await generate_summary([UserMessage(content="hi")], provider)

        assert result == "done"
        assert stream.aclose_count == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "reason",
        [
            StopReason.LENGTH,
            StopReason.ERROR,
            StopReason.TOOL_USE,
            StopReason.INTERRUPTED,
            StopReason.STEER,
        ],
    )
    async def test_non_stop_completion_rejected(
        self, provider_returning_stream, reason: StopReason
    ):
        stream = scripted_stream(TextPart(text="partial summary"), StreamDone(stop_reason=reason))
        provider = provider_returning_stream(stream)

        with pytest.raises(RuntimeError, match=reason.value):
            await generate_summary([UserMessage(content="hi")], provider)

        assert stream.aclose_count == 1

    @pytest.mark.asyncio
    async def test_tool_use_after_tool_parts_rejected(self, provider_returning_stream):
        stream = scripted_stream(
            TextPart(text="partial"),
            ToolCallStart(id="call-1", name="read", index=0, arguments={}),
            ToolCallDelta(index=0, arguments_delta='{"path": "f"}'),
            StreamDone(stop_reason=StopReason.TOOL_USE),
        )
        provider = provider_returning_stream(stream)

        with pytest.raises(RuntimeError, match="tool_use"):
            await generate_summary([UserMessage(content="hi")], provider)

        assert stream.aclose_count == 1

    @pytest.mark.asyncio
    async def test_missing_stream_done_rejected(self, provider_returning_stream):
        stream = non_self_closing_stream(TextPart(text="partial summary"))
        provider = provider_returning_stream(stream)

        with pytest.raises(RuntimeError, match="stream ended without completion"):
            await generate_summary([UserMessage(content="hi")], provider)

        assert stream.aclose_count == 1

    @pytest.mark.asyncio
    async def test_stream_error_rejected(self, provider_returning_stream):
        stream = scripted_stream(TextPart(text="partial"), StreamError(error="provider blew up"))
        provider = provider_returning_stream(stream)

        with pytest.raises(RuntimeError, match="provider blew up"):
            await generate_summary([UserMessage(content="hi")], provider)

        assert stream.aclose_count == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "parts",
        [
            (),
            (TextPart(text=""),),
            (TextPart(text="  \n\t "),),
            (ThinkPart(think="only thinking"),),
        ],
    )
    async def test_blank_response_rejected(
        self, provider_returning_stream, parts: tuple[StreamPart, ...]
    ):
        stream = scripted_stream(*parts, StreamDone(stop_reason=StopReason.STOP))
        provider = provider_returning_stream(stream)

        with pytest.raises(RuntimeError, match="empty response"):
            await generate_summary([UserMessage(content="hi")], provider)

        assert stream.aclose_count == 1

    @pytest.mark.asyncio
    async def test_cancellation_propagates_and_closes_stream(self, provider_returning_stream):
        started = asyncio.Event()

        async def _hang() -> AsyncIterator[StreamPart]:
            yield TextPart(text="partial")
            started.set()
            await asyncio.sleep(3600)

        stream = NonSelfClosingStream()
        stream.set_iterator(_hang())
        provider = provider_returning_stream(stream)

        task = asyncio.create_task(generate_summary([UserMessage(content="hi")], provider))
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert stream.aclose_count == 1


# ---------------------------------------------------------------------------
# aclose() failure masking tests
# ---------------------------------------------------------------------------


async def _raise_close_error() -> None:
    raise RuntimeError("aclose failed")


class TestAcloseFailureMasking:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("parts", "match"),
        [
            (
                (TextPart(text="partial"), StreamError(error="provider blew up")),
                "provider blew up",
            ),
            ((TextPart(text="partial"), StreamDone(stop_reason=StopReason.LENGTH)), "length"),
        ],
    )
    async def test_aclose_failure_does_not_mask_completion_error(
        self, provider_returning_stream, parts: tuple[StreamPart, ...], match: str
    ):
        stream = non_self_closing_stream(*parts)
        stream.set_close_callback(_raise_close_error)
        provider = provider_returning_stream(stream)

        with pytest.raises(RuntimeError, match=match):
            await generate_summary([UserMessage(content="hi")], provider)

        assert stream.aclose_count == 1

    @pytest.mark.asyncio
    async def test_aclose_failure_does_not_mask_cancellation(self, provider_returning_stream):
        started = asyncio.Event()

        async def _hang() -> AsyncIterator[StreamPart]:
            yield TextPart(text="partial")
            started.set()
            await asyncio.sleep(3600)

        stream = NonSelfClosingStream()
        stream.set_iterator(_hang())
        stream.set_close_callback(_raise_close_error)
        provider = provider_returning_stream(stream)

        task = asyncio.create_task(generate_summary([UserMessage(content="hi")], provider))
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert stream.aclose_count == 1

    @pytest.mark.asyncio
    async def test_aclose_failure_propagates_on_success(self, provider_returning_stream):
        stream = non_self_closing_stream(
            TextPart(text="summary"), StreamDone(stop_reason=StopReason.STOP)
        )
        stream.set_close_callback(_raise_close_error)
        provider = provider_returning_stream(stream)

        with pytest.raises(RuntimeError, match="aclose failed"):
            await generate_summary([UserMessage(content="hi")], provider)

        assert stream.aclose_count == 1


# ---------------------------------------------------------------------------
# Compaction caller integrity on generation failure
# ---------------------------------------------------------------------------


class TestCompactionFailurePreservesSession:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("scenario", ["default", "stream_error"])
    async def test_auto_compaction_aborted_without_mutating_session(self, scenario: str):
        session = Session.in_memory()
        session.append_message(UserMessage(content="hi"))
        session.append_message(
            AssistantMessage(
                content=[TextContent(text="usable")],
                usage=Usage(input_tokens=180_225, output_tokens=10),
            )
        )
        entries_before = list(session.entries)

        provider = MockProvider(scenario=scenario)
        agent = Agent(
            provider=provider,
            tools=[],
            session=session,
            system_prompt="system",
            config=AgentConfig(context_window=196_608, max_output_tokens=16_384),
        )

        events = [e async for e in agent._check_compaction(StopReason.STOP, "system", None)]

        assert [e.type for e in events] == ["compaction_start", "compaction_end"]
        end_event = events[-1]
        assert end_event.type == "compaction_end"
        assert end_event.aborted is True
        assert end_event.reason
        assert session.entries == entries_before
        assert not any(isinstance(e, CompactionEntry) for e in session.entries)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("scenario", ["default", "stream_error"])
    async def test_manual_compaction_raises_and_preserves_session(self, scenario: str):
        session = Session.in_memory()
        session.append_message(UserMessage(content="hi"))
        session.append_message(
            AssistantMessage(
                content=[TextContent(text="usable")],
                usage=Usage(input_tokens=100, output_tokens=50),
            )
        )
        entries_before = list(session.entries)

        provider = MockProvider(scenario=scenario)
        app = _TestCommandsApp(session=session, provider=provider, chat=None)

        with pytest.raises(RuntimeError, match="generation failed"):
            await app._runtime.compact_now()

        assert session.entries == entries_before
        assert not any(isinstance(e, CompactionEntry) for e in session.entries)


# ---------------------------------------------------------------------------
# session.messages compacted view tests
# ---------------------------------------------------------------------------


class TestSessionCompactedMessages:
    def test_no_compaction_returns_all_messages(self):
        session = Session.in_memory()
        session.append_message(UserMessage(content="Hello"))
        session.append_message(AssistantMessage(content=[TextContent(text="Hi")]))
        session.append_message(UserMessage(content="How are you?"))

        assert len(session.messages) == 3
        assert session.messages[0].role == "user"
        assert session.messages[1].role == "assistant"
        assert session.messages[2].role == "user"

    def test_compaction_filters_old_messages(self):
        session = Session.in_memory()

        # Old conversation
        session.append_message(UserMessage(content="Old question 1"))
        session.append_message(AssistantMessage(content=[TextContent(text="Old answer 1")]))
        session.append_message(UserMessage(content="Old question 2"))
        session.append_message(AssistantMessage(content=[TextContent(text="Old answer 2")]))

        # Compaction
        session.append_compaction(
            summary="User asked two questions and got answers.",
            kept_from_entry_id=None,
            tokens_before=50_000,
        )

        # New conversation after compaction
        session.append_message(UserMessage(content="New question"))
        session.append_message(AssistantMessage(content=[TextContent(text="New answer")]))

        messages = session.messages

        # Should be: synthetic user + synthetic assistant (summary) + new user + new assistant
        assert len(messages) == 4
        assert messages[0].role == "user"
        assert messages[0].content == "What did we do so far?"
        assert messages[1].role == "assistant"
        assistant = messages[1]
        assert isinstance(assistant, AssistantMessage)
        assert isinstance(assistant.content[0], TextContent)
        assert assistant.content[0].text == "User asked two questions and got answers."
        assert messages[2].role == "user"
        assert messages[2].content == "New question"
        assert messages[3].role == "assistant"

    def test_all_messages_returns_everything(self):
        session = Session.in_memory()

        session.append_message(UserMessage(content="Old question"))
        session.append_message(AssistantMessage(content=[TextContent(text="Old answer")]))

        session.append_compaction(summary="Summary", kept_from_entry_id=None, tokens_before=50_000)

        session.append_message(UserMessage(content="New question"))

        # all_messages ignores compaction, returns all MessageEntry messages
        assert len(session.all_messages) == 3
        assert session.all_messages[0].content == "Old question"
        assert session.all_messages[2].content == "New question"

    def test_compaction_with_no_messages_after(self):
        session = Session.in_memory()

        session.append_message(UserMessage(content="Question"))
        session.append_message(AssistantMessage(content=[TextContent(text="Answer")]))

        session.append_compaction(
            summary="Had a Q&A.", kept_from_entry_id=None, tokens_before=30_000
        )

        messages = session.messages

        # Only synthetic user + assistant summary, no messages after compaction
        assert len(messages) == 2
        assert messages[0].content == "What did we do so far?"
        assistant = messages[1]
        assert isinstance(assistant, AssistantMessage)
        content = assistant.content[0]
        assert isinstance(content, TextContent)
        assert content.text == "Had a Q&A."

    def test_multiple_compactions_uses_last(self):
        session = Session.in_memory()

        session.append_message(UserMessage(content="Q1"))
        session.append_message(AssistantMessage(content=[TextContent(text="A1")]))

        session.append_compaction(
            summary="First summary", kept_from_entry_id=None, tokens_before=30_000
        )

        session.append_message(UserMessage(content="Q2"))
        session.append_message(AssistantMessage(content=[TextContent(text="A2")]))

        session.append_compaction(
            summary="Second summary (includes first)",
            kept_from_entry_id=None,
            tokens_before=60_000,
        )

        session.append_message(UserMessage(content="Q3"))

        messages = session.messages

        # Should use second compaction's summary
        assert len(messages) == 3
        assert messages[0].content == "What did we do so far?"
        assistant = messages[1]
        assert isinstance(assistant, AssistantMessage)
        content = assistant.content[0]
        assert isinstance(content, TextContent)
        assert content.text == "Second summary (includes first)"
        assert messages[2].content == "Q3"

    def test_compaction_preserves_tool_results_after(self):
        session = Session.in_memory()

        session.append_message(UserMessage(content="Old"))
        session.append_message(AssistantMessage(content=[TextContent(text="Old answer")]))

        session.append_compaction(summary="Summary", kept_from_entry_id=None, tokens_before=40_000)

        # New turn with tool calls
        session.append_message(UserMessage(content="Read file.txt"))
        session.append_message(
            AssistantMessage(
                content=[ToolCall(id="t1", name="read", arguments={"path": "file.txt"})]
            )
        )
        session.append_message(
            ToolResultMessage(
                tool_call_id="t1", tool_name="read", content=[TextContent(text="file contents")]
            )
        )

        messages = session.messages

        # synthetic pair + user + assistant (tool call) + tool result
        assert len(messages) == 5
        assert messages[3].role == "assistant"
        assert messages[4].role == "tool_result"


# ---------------------------------------------------------------------------
# Compaction entry persistence tests
# ---------------------------------------------------------------------------


class TestCompactionPersistence:
    def test_compaction_entry_round_trip(self, tmp_path, monkeypatch):
        monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)

        session = Session.create("/test/project")
        session.append_message(UserMessage(content="Hello"))
        session.append_message(AssistantMessage(content=[TextContent(text="Hi")]))

        session.append_compaction(
            summary="Test summary",
            kept_from_entry_id=None,
            tokens_before=42_000,
            details={"model": "test"},
        )

        # Need another assistant message after compaction for persistence
        session.append_message(UserMessage(content="Continue"))
        session.append_message(AssistantMessage(content=[TextContent(text="OK")]))

        session_file = session.session_file
        assert session_file is not None
        loaded = Session.load(session_file)

        compaction_entries = [e for e in loaded.entries if isinstance(e, CompactionEntry)]
        assert len(compaction_entries) == 1
        assert compaction_entries[0].summary == "Test summary"
        assert compaction_entries[0].tokens_before == 42_000
        assert compaction_entries[0].details == {"model": "test"}

    def test_loaded_session_messages_are_compacted(self, tmp_path, monkeypatch):
        monkeypatch.setattr("kon.session.Session.get_sessions_dir", lambda cwd: tmp_path)

        session = Session.create("/test/project")
        session.append_message(UserMessage(content="Old"))
        session.append_message(AssistantMessage(content=[TextContent(text="Old reply")]))

        session.append_compaction(
            summary="We discussed old stuff.", kept_from_entry_id=None, tokens_before=50_000
        )

        session.append_message(UserMessage(content="New"))
        session.append_message(AssistantMessage(content=[TextContent(text="New reply")]))

        session_file = session.session_file
        assert session_file is not None
        loaded = Session.load(session_file)

        # messages should be compacted view
        messages = loaded.messages
        assert len(messages) == 4
        assert messages[0].content == "What did we do so far?"
        assistant = messages[1]
        assert isinstance(assistant, AssistantMessage)
        content = assistant.content[0]
        assert isinstance(content, TextContent)
        assert content.text == "We discussed old stuff."
        assert messages[2].content == "New"

        # all_messages should have everything
        assert len(loaded.all_messages) == 4
        assert loaded.all_messages[0].content == "Old"


# ---------------------------------------------------------------------------
# Session schema v2 / CompactionEntry compatibility tests
# ---------------------------------------------------------------------------


class _V1CompactionEntry(BaseModel):
    """The v1 CompactionEntry schema, which required first_kept_entry_id."""

    type: Literal["compaction"] = "compaction"
    id: str
    parent_id: str | None
    timestamp: str
    summary: str
    first_kept_entry_id: str
    tokens_before: int
    details: dict[str, Any] | None = None


def _compaction_data(**overrides) -> dict:
    data = {
        "type": "compaction",
        "id": "cmp-1",
        "parent_id": "msg-2",
        "timestamp": "2024-01-01T00:00:03+00:00",
        "summary": "Earlier discussion",
        "tokens_before": 500,
    }
    data.update(overrides)
    return data


class TestCompactionEntryFormat:
    def test_new_format_string_kept_from_entry_id(self):
        entry = CompactionEntry.model_validate(_compaction_data(kept_from_entry_id="msg-42"))
        assert entry.kept_from_entry_id == "msg-42"

    def test_new_format_null_kept_from_entry_id(self):
        entry = CompactionEntry.model_validate(_compaction_data(kept_from_entry_id=None))
        assert entry.kept_from_entry_id is None

    @pytest.mark.parametrize("kept", ["msg-42", None])
    def test_new_format_wins_when_both_keys_present(self, kept):
        entry = CompactionEntry.model_validate(
            _compaction_data(kept_from_entry_id=kept, first_kept_entry_id="legacy-id")
        )
        assert entry.kept_from_entry_id == kept

    @pytest.mark.parametrize("legacy", ["msg-1", ""])
    def test_legacy_first_kept_entry_id_normalizes_to_none(self, legacy):
        entry = CompactionEntry.model_validate(_compaction_data(first_kept_entry_id=legacy))
        assert entry.kept_from_entry_id is None

    def test_missing_both_keys_rejected(self):
        with pytest.raises(ValueError):
            CompactionEntry.model_validate(_compaction_data())

    @pytest.mark.parametrize("bad", [123, True, 1.5, ["msg-1"], {"id": "msg-1"}])
    def test_invalid_kept_from_entry_id_rejected(self, bad):
        with pytest.raises(ValueError):
            CompactionEntry.model_validate(_compaction_data(kept_from_entry_id=bad))

    @pytest.mark.parametrize("bad", [None, 123, True, ["msg-1"], {"id": "msg-1"}])
    def test_invalid_legacy_first_kept_entry_id_rejected(self, bad):
        with pytest.raises(ValueError):
            CompactionEntry.model_validate(_compaction_data(first_kept_entry_id=bad))


class TestCompactionEntrySerialization:
    def test_null_variant_emits_kept_key_and_omits_legacy(self):
        entry = CompactionEntry.model_validate(_compaction_data(kept_from_entry_id=None))
        payload = json.loads(entry.model_dump_json())
        assert payload["kept_from_entry_id"] is None
        assert "first_kept_entry_id" not in payload

    def test_string_variant_emits_kept_key_and_omits_legacy(self):
        entry = CompactionEntry.model_validate(_compaction_data(kept_from_entry_id="msg-42"))
        payload = json.loads(entry.model_dump_json())
        assert payload["kept_from_entry_id"] == "msg-42"
        assert "first_kept_entry_id" not in payload

    @pytest.mark.parametrize("kept", [None, "msg-42"])
    def test_v1_reader_schema_rejects_new_variants(self, kept):
        entry = CompactionEntry.model_validate(_compaction_data(kept_from_entry_id=kept))
        payload = json.loads(entry.model_dump_json())
        with pytest.raises(ValueError):
            _V1CompactionEntry.model_validate(payload)


def test_v1_session_append_preserves_original_bytes(tmp_path):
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

    loaded = Session.load(path)
    assert loaded._header is not None
    assert loaded._header.version == 1

    compactions = [e for e in loaded.entries if isinstance(e, CompactionEntry)]
    assert len(compactions) == 2
    assert compactions[0].kept_from_entry_id is None
    assert compactions[1].kept_from_entry_id is None

    messages = loaded.messages
    assert len(messages) == 3
    assert messages[0].content == "What did we do so far?"
    summary_message = messages[1]
    assert isinstance(summary_message, AssistantMessage)
    assert isinstance(summary_message.content[0], TextContent)
    assert summary_message.content[0].text == "New summary"
    assert messages[2].role == "assistant"


# ---------------------------------------------------------------------------
# Regression tests for usage-less latest assistant messages
# ---------------------------------------------------------------------------


class _TestCommandsApp(CommandsMixin):
    def __init__(
        self, session: Session, provider: MockProvider, chat, system_prompt: str = "test"
    ) -> None:
        self._session = session
        self._provider = provider
        self._agent = SimpleNamespace(
            system_prompt=system_prompt, config=AgentConfig(context_window=200_000)
        )
        self._is_running = False
        self._chat = chat
        self._runtime = ConversationRuntime(
            cwd=str(session.cwd),
            model="mock-model",
            model_provider="mock",
            api_key=None,
            base_url=None,
            thinking_level="high",
            tools=[],
        )
        self._runtime.provider = self._provider
        self._runtime.session = self._session
        self._runtime.agent = self._agent  # ty: ignore[invalid-assignment]

    def query_one(self, selector: str, cls):
        assert selector == "#chat-log"
        return self._chat

    def _sync_runtime_state(self) -> None:
        self._provider = self._runtime.provider
        self._session = self._runtime.session
        self._agent = self._runtime.agent


class TestCompactionUsageBacktracking:
    def test_manual_compaction_without_messages_is_error(self, fake_chat):
        session = Session.in_memory()
        provider = MockProvider()
        app = _TestCommandsApp(session=session, provider=provider, chat=fake_chat)

        app._handle_compact_command()

        assert fake_chat.errors == ["No conversation to compact"]
        assert fake_chat.infos == []

    @pytest.mark.asyncio
    async def test_manual_compaction_uses_latest_assistant_with_usage(
        self, monkeypatch, fake_chat
    ):
        session = Session.in_memory()
        session.append_message(UserMessage(content="hi"))
        session.append_message(
            AssistantMessage(
                content=[TextContent(text="usable")],
                usage=Usage(
                    input_tokens=100, output_tokens=50, cache_read_tokens=10, cache_write_tokens=5
                ),
            )
        )
        session.append_message(
            AssistantMessage(
                content=[TextContent(text="interrupted")],
                usage=None,
                stop_reason=StopReason.INTERRUPTED,
            )
        )

        provider = MockProvider()
        app = _TestCommandsApp(session=session, provider=provider, chat=fake_chat)

        async def _fake_summary(*args, **kwargs):
            return "summary"

        monkeypatch.setattr("kon.runtime.generate_summary", _fake_summary)

        await app._do_compact()

        assert fake_chat.errors == []
        assert fake_chat.compaction_tokens == 165
        compaction_entries = [e for e in session.entries if isinstance(e, CompactionEntry)]
        assert len(compaction_entries) == 1
        assert compaction_entries[0].tokens_before == 165
        assert compaction_entries[0].kept_from_entry_id is None

    @pytest.mark.asyncio
    async def test_manual_compaction_clamps_summary_max_tokens_with_default_context_window(self):
        session = Session.in_memory()
        session.append_message(UserMessage(content="hi"))
        session.append_message(
            AssistantMessage(
                content=[TextContent(text="usable")],
                usage=Usage(input_tokens=183_605, output_tokens=10),
            )
        )

        provider = _RecordingProvider(max_tokens=16_384)
        app = _TestCommandsApp(session=session, provider=provider, chat=None)
        assert app._runtime.agent is not None
        app._runtime.agent.config.context_window = None

        result = await app._runtime.compact_now()

        assert result.tokens_before == 183_615
        assert provider.stream_max_tokens is not None
        assert provider.stream_max_tokens < 16_384
        assert 183_615 + provider.stream_max_tokens < 200_000

    @pytest.mark.asyncio
    async def test_auto_compaction_uses_latest_assistant_with_usage(self, monkeypatch):
        session = Session.in_memory()
        session.append_message(UserMessage(content="hi"))
        session.append_message(
            AssistantMessage(
                content=[TextContent(text="usable")],
                usage=Usage(
                    input_tokens=3000,
                    output_tokens=500,
                    cache_read_tokens=100,
                    cache_write_tokens=50,
                ),
            )
        )
        session.append_message(
            AssistantMessage(
                content=[TextContent(text="interrupted")],
                usage=None,
                stop_reason=StopReason.INTERRUPTED,
            )
        )

        provider = MockProvider()
        agent = Agent(
            provider=provider,
            tools=[],
            session=session,
            system_prompt="system",
            config=AgentConfig(context_window=1000, max_output_tokens=1),
        )

        async def _fake_summary(*args, **kwargs):
            return "summary"

        monkeypatch.setattr("kon.loop.generate_summary", _fake_summary)

        events = [e async for e in agent._check_compaction(StopReason.STOP, "system", None)]
        assert [e.type for e in events] == ["compaction_start", "compaction_end"]

        end_event = events[1]
        assert end_event.type == "compaction_end"
        assert end_event.tokens_before == 3650

        compaction_entries = [e for e in session.entries if isinstance(e, CompactionEntry)]
        assert len(compaction_entries) == 1
        assert compaction_entries[0].tokens_before == 3650
        assert compaction_entries[0].kept_from_entry_id is None

    @pytest.mark.asyncio
    async def test_auto_compaction_clamps_summary_max_tokens(self):
        # Reproduces issue #91: a conversation just over the threshold would
        # request the provider's full default output budget and 400 by a token.
        session = Session.in_memory()
        session.append_message(UserMessage(content="hi"))
        session.append_message(
            AssistantMessage(
                content=[TextContent(text="usable")],
                usage=Usage(input_tokens=180_225, output_tokens=10),
            )
        )

        # window 196_608, default output 16_384 -> raw request would be 196_619.
        provider = _RecordingProvider(max_tokens=16_384)
        agent = Agent(
            provider=provider,
            tools=[],
            session=session,
            system_prompt="system",
            config=AgentConfig(context_window=196_608, max_output_tokens=16_384),
        )

        events = [e async for e in agent._check_compaction(StopReason.STOP, "system", None)]
        assert [e.type for e in events] == ["compaction_start", "compaction_end"]
        end_event = events[-1]
        assert end_event.type == "compaction_end"
        assert not end_event.aborted
        # input (180_235) + output must stay under the 196_608 window
        assert provider.stream_max_tokens is not None
        assert provider.stream_max_tokens < 16_384
        assert 180_235 + provider.stream_max_tokens < 196_608


@pytest.mark.asyncio
async def test_compact_command_on_resumed_v1_session(tmp_path, fake_chat, monkeypatch):
    path = tmp_path / "session.jsonl"
    original = (
        b'{"type":"header", "version":1,"id":"s","timestamp":"t","cwd":"/test"}\n'
        b'{"type":"compaction","id":"c","parent_id":null,"timestamp":"t",'
        b'"summary":"old","first_kept_entry_id":"previous","tokens_before":10}\n'
        b'{"type":"message","id":"m","parent_id":"c","timestamp":"t",'
        b'"message":{"role":"user","content":"continue"}}\n'
    )
    path.write_bytes(original)
    app = _TestCommandsApp(Session.load(path), MockProvider(scenario="simple_text"), fake_chat)
    monkeypatch.setattr(fake_chat, "show_spinner_status", fake_chat.show_status, raising=False)
    workers = []
    monkeypatch.setattr(
        app, "run_worker", lambda coro, **kwargs: workers.append(coro), raising=False
    )
    assert app._handle_command("/compact")
    await workers.pop()
    assert fake_chat.errors == []
    assert path.read_bytes().startswith(original)
    entries = Session.load(path).entries
    assert len(entries) == 3
    for entry in (entries[0], entries[-1]):
        assert isinstance(entry, CompactionEntry)
        assert entry.kept_from_entry_id is None


# ---------------------------------------------------------------------------
# Config tests
# ---------------------------------------------------------------------------


class TestCompactionConfig:
    def test_default_config_values(self):
        cfg = Config({})
        assert cfg.compaction.on_overflow == "continue"
        assert cfg.compaction.buffer_tokens == 20_000
        assert cfg.agent.default_context_window == 200_000

    def test_config_override(self):
        cfg = Config({"compaction": {"on_overflow": "pause", "buffer_tokens": 10_000}})
        assert cfg.compaction.on_overflow == "pause"
        assert cfg.compaction.buffer_tokens == 10_000
        assert cfg.agent.default_context_window == 200_000

    def test_badge_colors_default(self):
        cfg = Config({})
        assert cfg.ui.colors.info == "#fabd2f"
        assert cfg.ui.colors.notice == "#fe8019"
        assert cfg.ui.colors.badge.bg == "#3c3836"
        assert cfg.ui.colors.badge.label == "#d3869b"

    def test_theme_selection_changes_palette(self):
        cfg = Config({"ui": {"theme": "one-light"}})
        assert cfg.ui.theme == "one-light"
        assert cfg.ui.colors.bg == "#fafafa"
        assert cfg.ui.colors.accent == "#4078f2"
