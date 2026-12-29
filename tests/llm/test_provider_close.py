import httpx2
import pytest

from kon.llm.base import ProviderConfig
from kon.llm.providers.anthropic import AnthropicProvider
from kon.llm.providers.azure_ai_foundry import AzureAIFoundryProvider
from kon.llm.providers.openai_completions import OpenAICompletionsProvider
from kon.llm.providers.openai_responses import OpenAIResponsesProvider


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
