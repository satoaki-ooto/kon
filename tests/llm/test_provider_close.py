import asyncio

import httpx2
import pytest

from kon.core.types import TextPart, UserMessage
from kon.llm.base import BaseProvider, LLMStream, ProviderConfig
from kon.llm.oauth.xai import XaiCredentials
from kon.llm.providers.anthropic import AnthropicProvider
from kon.llm.providers.azure_ai_foundry import AzureAIFoundryProvider
from kon.llm.providers.copilot import CopilotProvider, CopilotResponsesProvider
from kon.llm.providers.copilot_anthropic import CopilotAnthropicProvider
from kon.llm.providers.openai_completions import OpenAICompletionsProvider
from kon.llm.providers.openai_responses import OpenAIResponsesProvider
from kon.llm.providers.xai_responses import XaiResponsesProvider


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider_cls", "config"),
    [
        (OpenAICompletionsProvider, ProviderConfig(api_key="test", provider="openai")),
        (AnthropicProvider, ProviderConfig(api_key="test", provider="anthropic")),
        (
            AzureAIFoundryProvider,
            ProviderConfig(
                api_key="test",
                provider="azure-ai-foundry",
                base_url="https://example.services.ai.azure.com",
            ),
        ),
    ],
)
async def test_provider_aclose_closes_owned_http_client(provider_cls, config, monkeypatch):
    http_client = httpx2.AsyncClient()
    monkeypatch.setattr(f"{provider_cls.__module__}.make_http_client", lambda: http_client)

    provider = provider_cls(config)
    assert not http_client.is_closed

    await provider.aclose()

    assert http_client.is_closed

    # Closing twice is safe on already-closed clients.
    await provider.aclose()
    assert http_client.is_closed


@pytest.mark.asyncio
async def test_openai_responses_provider_aclose_closes_lazy_client(monkeypatch):
    http_client = httpx2.AsyncClient()
    monkeypatch.setattr("kon.llm.providers.openai_responses.make_http_client", lambda: http_client)

    provider = OpenAIResponsesProvider(ProviderConfig(api_key="test", provider="openai-responses"))

    # No client has been created yet, so cleanup is a safe no-op.
    await provider.aclose()
    assert not http_client.is_closed

    provider._get_client()
    assert not http_client.is_closed

    await provider.aclose()
    assert http_client.is_closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider_cls", [CopilotProvider, CopilotResponsesProvider, CopilotAnthropicProvider]
)
async def test_copilot_aclose_closes_eager_http_client_before_first_stream(
    provider_cls, monkeypatch
):
    http_client = httpx2.AsyncClient()
    monkeypatch.setattr(f"{provider_cls.__module__}.make_http_client", lambda: http_client)

    provider = provider_cls(ProviderConfig(api_key="test", provider="github-copilot"))
    assert provider._client is None
    assert not http_client.is_closed

    await provider.aclose()

    assert http_client.is_closed


class _GatedProvider(BaseProvider):
    name = "gated"

    def __init__(self, config: ProviderConfig):
        super().__init__(config)
        self.close_calls = 0
        self.stream_count = 0
        self.setup_gate = asyncio.Event()
        self.release_events: list[asyncio.Event] = []

    def release_stream(self, index: int) -> None:
        self.release_events[index].set()

    async def _aclose_impl(self) -> bool:
        self.close_calls += 1
        return True

    async def _stream_impl(
        self, messages, *, system_prompt=None, tools=None, temperature=None, max_tokens=None
    ):
        await self.setup_gate.wait()
        self.stream_count += 1
        release_event = asyncio.Event()
        self.release_events.append(release_event)
        stream_number = self.stream_count

        async def iterator():
            yield TextPart(text=f"part-{stream_number}")
            await release_event.wait()

        stream = LLMStream()
        stream.set_iterator(iterator())
        return stream

    def should_retry_for_error(self, error: Exception) -> bool:
        return False


async def _drain_stream(stream: LLMStream) -> None:
    async for _ in stream:
        pass


@pytest.mark.asyncio
async def test_aclose_defers_until_last_active_stream_finishes():
    provider = _GatedProvider(ProviderConfig(model="gated"))
    provider.setup_gate.set()

    first = await provider.stream([])
    second = await provider.stream([])
    assert await first.__anext__() == TextPart(text="part-1")
    assert await second.__anext__() == TextPart(text="part-2")

    await provider.aclose()
    await provider.aclose()
    assert provider.close_calls == 0

    provider.release_stream(0)
    await _drain_stream(first)
    assert provider.close_calls == 0

    provider.release_stream(1)
    await _drain_stream(second)
    assert provider.close_calls == 1

    await provider.aclose()
    assert provider.close_calls == 1


@pytest.mark.asyncio
async def test_aclose_defers_until_stream_is_closed_early():
    provider = _GatedProvider(ProviderConfig(model="gated"))
    provider.setup_gate.set()

    stream = await provider.stream([])
    assert await stream.__anext__() == TextPart(text="part-1")

    await provider.aclose()
    assert provider.close_calls == 0

    await stream.aclose()
    assert provider.close_calls == 1


@pytest.mark.asyncio
async def test_aclose_defers_for_stream_closed_before_iteration():
    provider = _GatedProvider(ProviderConfig(model="gated"))
    provider.setup_gate.set()

    stream = await provider.stream([])
    await provider.aclose()
    assert provider.close_calls == 0

    await stream.aclose()
    assert provider.close_calls == 1


@pytest.mark.asyncio
async def test_aclose_defers_while_stream_request_is_being_created():
    provider = _GatedProvider(ProviderConfig(model="gated"))

    stream_task = asyncio.create_task(provider.stream([]))
    await asyncio.sleep(0)
    await provider.aclose()
    assert provider.close_calls == 0

    provider.setup_gate.set()
    stream = await asyncio.wait_for(stream_task, timeout=1)
    await stream.aclose()
    assert provider.close_calls == 1


@pytest.mark.asyncio
async def test_stream_setup_failure_releases_retirement_reference():
    class _SetupFailureProvider(_GatedProvider):
        async def _stream_impl(self, messages, **kwargs):
            await self.setup_gate.wait()
            raise ValueError("setup failed")

    provider = _SetupFailureProvider(ProviderConfig(model="gated"))
    provider.setup_gate.set()

    with pytest.raises(ValueError, match="setup failed"):
        await provider.stream([])

    await provider.aclose()
    assert provider.close_calls == 1


class _FakeResponseStream:
    def __aiter__(self):
        return self

    async def __anext__(self):
        raise StopAsyncIteration


class _FakeResponses:
    async def create(self, **params):
        return _FakeResponseStream()


class _FakeClient:
    def __init__(self, **kwargs):
        self.close_calls = 0
        self.kwargs = kwargs
        self.responses = _FakeResponses()

    async def close(self) -> None:
        self.close_calls += 1


@pytest.mark.asyncio
async def test_xai_reuses_client_while_credentials_and_session_are_unchanged(monkeypatch):
    clients: list[_FakeClient] = []

    def fake_async_openai(**kwargs):
        client = _FakeClient(**kwargs)
        clients.append(client)
        return client

    credentials = XaiCredentials(access="token-1", refresh="refresh", expires=9999999999999)

    async def get_credentials():
        return credentials

    monkeypatch.setattr(
        "kon.llm.providers.xai_responses.get_valid_xai_credentials", get_credentials
    )
    monkeypatch.setattr("kon.llm.providers.xai_responses.AsyncOpenAI", fake_async_openai)
    monkeypatch.setattr("kon.llm.providers.xai_responses.make_http_client", lambda: None)
    provider = XaiResponsesProvider(
        ProviderConfig(
            model="grok-4.6",
            provider="xai",
            base_url="https://api.x.ai/v1",
            session_id="session-1",
        )
    )

    first = await provider.stream([UserMessage(content="hello")])
    await _drain_stream(first)
    second = await provider.stream([UserMessage(content="hello again")])
    assert len(clients) == 1

    await _drain_stream(second)
    await provider.aclose()

    assert clients[0].close_calls == 1


@pytest.mark.asyncio
async def test_xai_closes_replaced_client_only_after_streams_drain(monkeypatch):
    clients: list[_FakeClient] = []

    def fake_async_openai(**kwargs):
        client = _FakeClient(**kwargs)
        clients.append(client)
        return client

    credentials = XaiCredentials(access="token-1", refresh="refresh", expires=9999999999999)

    async def get_credentials():
        return credentials

    monkeypatch.setattr(
        "kon.llm.providers.xai_responses.get_valid_xai_credentials", get_credentials
    )
    monkeypatch.setattr("kon.llm.providers.xai_responses.AsyncOpenAI", fake_async_openai)
    monkeypatch.setattr("kon.llm.providers.xai_responses.make_http_client", lambda: None)
    provider = XaiResponsesProvider(
        ProviderConfig(
            model="grok-4.6",
            provider="xai",
            base_url="https://api.x.ai/v1",
            session_id="session-1",
        )
    )

    first = await provider.stream([UserMessage(content="hello")])
    await _drain_stream(first)

    credentials = XaiCredentials(access="token-2", refresh="refresh", expires=9999999999999)
    second = await provider.stream([UserMessage(content="hello again")])
    assert len(clients) == 2
    assert clients[0].close_calls == 0
    assert clients[1].close_calls == 0

    await _drain_stream(second)
    assert clients[0].close_calls == 1
    assert clients[1].close_calls == 0

    await provider.aclose()
    assert clients[0].close_calls == 1
    assert clients[1].close_calls == 1
