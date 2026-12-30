import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from kon import get_config, reset_config
from kon.core.types import StopReason, StreamDone, StreamError, TextPart
from kon.llm.base import LLMStream
from kon.llm.providers.mock import MockProvider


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


def pytest_runtest_teardown(item, nextitem):
    reset_config()


@pytest.fixture
def stream_provider(monkeypatch):
    def build(*events):
        async def iterate():
            for event in events:
                if isinstance(event, BaseException):
                    raise event
                yield event

        stream = MagicMock(spec=LLMStream)
        stream.__aiter__.side_effect = iterate
        provider = MockProvider()
        monkeypatch.setattr(provider, "stream", AsyncMock(return_value=stream))
        return provider, stream

    return build


@pytest.fixture(
    params=[
        *(
            (TextPart(text="partial"), StreamDone(stop_reason=reason))
            for reason in StopReason
            if reason != StopReason.STOP
        ),
        (TextPart(text="partial"),),
        (TextPart(text="partial"), StreamError(error="failed")),
        (TextPart(text="  \n"), StreamDone(stop_reason=StopReason.STOP)),
        (StreamDone(stop_reason=StopReason.STOP),),
        (TextPart(text="partial"), asyncio.CancelledError()),
    ]
)
def incomplete_response(request, stream_provider):
    events = request.param
    provider, stream = stream_provider(*events)
    error = (
        asyncio.CancelledError if isinstance(events[-1], asyncio.CancelledError) else RuntimeError
    )
    return provider, stream, error
