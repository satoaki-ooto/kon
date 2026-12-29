import os
from unittest.mock import patch

import httpx2
import pytest

from kon.llm.base import ProviderConfig
from kon.llm.providers.azure_ai_foundry import AzureAIFoundryProvider


def test_azure_ai_foundry_inherits_anthropic_conversion():
    provider = AzureAIFoundryProvider.__new__(AzureAIFoundryProvider)
    assert provider.name == "azure-ai-foundry"
    # Should have anthropic thinking levels
    assert "xhigh" in provider.thinking_levels


def test_azure_ai_foundry_requires_api_key():
    with (
        patch.dict(os.environ, {}, clear=True),
        pytest.raises(ValueError, match="No API key found"),
    ):
        AzureAIFoundryProvider(ProviderConfig(model="claude-sonnet-4.6"))


def test_azure_ai_foundry_requires_base_url():
    with (
        patch.dict(os.environ, {"AZURE_AI_FOUNDRY_API_KEY": "test-key"}, clear=True),
        pytest.raises(ValueError, match="No base URL found"),
    ):
        AzureAIFoundryProvider(ProviderConfig(model="claude-sonnet-4.6"))


def test_azure_ai_foundry_init_from_env():
    env = {
        "AZURE_AI_FOUNDRY_API_KEY": "test-key",
        "AZURE_AI_FOUNDRY_BASE_URL": "https://example.services.ai.azure.com/anthropic/",
    }
    with patch.dict(os.environ, env, clear=True):
        provider = AzureAIFoundryProvider(ProviderConfig(model="claude-sonnet-4.6"))
        assert provider._client.api_key == "test-key"
        assert "example.services.ai.azure.com" in str(provider._client.base_url)


def test_azure_ai_foundry_init_from_config():
    with patch.dict(os.environ, {}, clear=True):
        provider = AzureAIFoundryProvider(
            ProviderConfig(
                model="claude-sonnet-4.6",
                api_key="config-key",
                base_url="https://myresource.services.ai.azure.com/anthropic/",
            )
        )
        assert provider._client.api_key == "config-key"
        assert "myresource.services.ai.azure.com" in str(provider._client.base_url)


@pytest.mark.asyncio
async def test_azure_ai_foundry_sends_x_api_key_not_bearer():
    requests: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(
            200,
            json={
                "id": "msg_test",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-4.6",
                "content": [],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        )

    http_client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    with (
        patch.dict(os.environ, {}, clear=True),
        patch("kon.llm.providers.azure_ai_foundry.make_http_client", return_value=http_client),
    ):
        provider = AzureAIFoundryProvider(
            ProviderConfig(
                model="claude-sonnet-4.6",
                api_key="test-key",
                base_url="https://example.services.ai.azure.com/anthropic/",
            )
        )
        try:
            await provider._client.messages.create(
                model="claude-sonnet-4.6",
                max_tokens=1,
                messages=[{"role": "user", "content": "test"}],
            )
        finally:
            await provider._client.close()

    assert len(requests) == 1
    request = requests[0]
    assert request.headers.get("x-api-key") == "test-key"
    assert "authorization" not in request.headers
