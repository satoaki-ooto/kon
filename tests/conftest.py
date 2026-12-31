from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest

from kon import get_config, reset_config
from kon.core.types import StreamPart
from kon.llm.base import LLMStream
from kon.llm.providers.mock import MockProvider
from kon.session import Session


def pytest_runtest_setup(item):
    # Auto-approve so existing tests aren't blocked by permission prompts
    get_config()._parsed.permissions.mode = "auto"


class FakeChat:
    """Reusable minimal chat sink for UI tests."""

    def __init__(self) -> None:
        self.compaction_tokens: int | None = None
        self.errors: list[str] = []
        self.infos: list[str] = []
        self.warnings: list[str] = []
        self.launch_warnings: list[object] = []
        self.statuses: list[str] = []

    def add_compaction_message(self, tokens_before: int) -> None:
        self.compaction_tokens = tokens_before

    def add_info_message(self, message: str, error: bool = False, warning: bool = False) -> None:
        if error:
            self.errors.append(message)
        elif warning:
            self.warnings.append(message)
        else:
            self.infos.append(message)

    def add_launch_warnings(self, warnings) -> None:
        self.launch_warnings.extend(warnings)

    def show_status(self, message: str) -> None:
        self.statuses.append(message)


@pytest.fixture(autouse=True)
def isolate_user_config(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path / "home")
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    reset_config()


@pytest.fixture
def fake_chat() -> FakeChat:
    return FakeChat()


class ScriptedStream(LLMStream):
    """LLMStream that counts aclose() calls for stream-lifecycle assertions."""

    def __init__(self) -> None:
        super().__init__()
        self.aclose_count = 0

    async def aclose(self) -> None:
        self.aclose_count += 1
        await super().aclose()


class NonSelfClosingStream(ScriptedStream):
    """ScriptedStream whose __anext__ does not self-close on exhaustion or error.

    LLMStream.__anext__ calls aclose() itself in those cases, so aclose_count
    assertions on it cannot prove the consumer ran its own aclose().
    """

    async def __anext__(self) -> StreamPart:
        if self._iterator is None:
            raise StopAsyncIteration
        return await self._iterator.__anext__()


async def _iter_parts(*parts: StreamPart) -> AsyncIterator[StreamPart]:
    for part in parts:
        yield part


def scripted_stream(*parts: StreamPart) -> ScriptedStream:
    """Return a ScriptedStream that yields ``parts`` in order, then ends."""
    stream = ScriptedStream()
    stream.set_iterator(_iter_parts(*parts))
    return stream


def non_self_closing_stream(*parts: StreamPart) -> NonSelfClosingStream:
    """Return a NonSelfClosingStream that yields ``parts`` in order, then ends."""
    stream = NonSelfClosingStream()
    stream.set_iterator(_iter_parts(*parts))
    return stream


@pytest.fixture
def provider_returning_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[LLMStream], MockProvider]:
    """Factory returning a MockProvider whose stream() returns the given stream."""

    def _make(stream: LLMStream) -> MockProvider:
        provider = MockProvider()

        async def _stream(*args: Any, **kwargs: Any) -> LLMStream:
            return stream

        monkeypatch.setattr(provider, "stream", _stream)
        return provider

    return _make


def pytest_runtest_teardown(item, nextitem):
    reset_config()


@pytest.fixture
def session_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(Session, "get_sessions_dir", staticmethod(lambda _cwd: tmp_path))
    return tmp_path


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
