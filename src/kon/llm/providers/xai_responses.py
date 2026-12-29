from typing import Any

from openai import AsyncOpenAI

from ...core.types import Message, ToolDefinition
from ..base import LLMStream, ProviderConfig, llm_timeout, make_http_client
from ..oauth.xai import get_valid_xai_credentials
from .openai_responses import OpenAIResponsesProvider


class XaiResponsesProvider(OpenAIResponsesProvider):
    name = "xai"
    thinking_levels: list[str] = ["low", "medium", "high"]  # noqa: RUF012

    def __init__(self, config: ProviderConfig):
        super().__init__(config)
        self._client_key: tuple[str, str | None, str | None] | None = None
        self._retired_clients: list[AsyncOpenAI] = []

    async def _stream_impl(
        self,
        messages: list[Message],
        *,
        system_prompt: str | None = None,
        tools: list[ToolDefinition] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> LLMStream:
        credentials = await get_valid_xai_credentials()
        if not credentials:
            raise RuntimeError(
                "Not logged in to xAI. Use /login and choose xAI (Grok/X subscription)."
            )

        client_key = (credentials.access, self.config.base_url, self.config.session_id)
        if self._client is None or client_key != self._client_key:
            if self._client is not None:
                # Do not close it here: an earlier stream may still be using it.
                self._retired_clients.append(self._client)
            headers = {}
            if self.config.session_id:
                headers["session_id"] = self.config.session_id
            self._client = AsyncOpenAI(
                api_key=credentials.access,
                base_url=self.config.base_url,
                default_headers=headers,
                timeout=llm_timeout(),
                http_client=make_http_client(),
            )
            self._client_key = client_key
        return await super()._stream_impl(
            messages,
            system_prompt=system_prompt,
            tools=tools,
            temperature=temperature,
            max_tokens=max_tokens,
        )

    async def _on_streams_idle(self) -> None:
        while self._retired_clients:
            client = self._retired_clients.pop(0)
            await client.close()

    async def _aclose_impl(self) -> bool:
        await self._on_streams_idle()
        return await super()._aclose_impl()

    def _build_params(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        params = super()._build_params(*args, **kwargs)
        reasoning = params.get("reasoning")
        if isinstance(reasoning, dict):
            reasoning.pop("summary", None)
        return params

    def _convert_messages(
        self, messages: list[Message], system_prompt: str | None
    ) -> list[dict[str, Any]]:
        converted = super()._convert_messages(messages, system_prompt)
        if system_prompt and converted:
            converted[0]["role"] = "developer"
        return converted
