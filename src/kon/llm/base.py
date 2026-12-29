import os
import ssl
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass
from ipaddress import ip_address
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlparse

import certifi
import httpx2
import truststore

from kon import config as kon_config

from ..core.types import Message, StreamPart, ToolDefinition, Usage

if TYPE_CHECKING:
    import aiohttp

DEFAULT_THINKING_LEVELS: list[str] = [
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
    "ultra",
]
LOCAL_API_KEY_PLACEHOLDER = "kon-local"
AuthMode = Literal["auto", "required", "none"]

ENV_API_KEY_MAP: dict[str, str] = {
    "openai": "OPENAI_API_KEY",
    "google": "GEMINI_API_KEY",
    "azure-ai-foundry": "AZURE_AI_FOUNDRY_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
}


def get_env_api_key(provider: str) -> str | None:
    env_var = ENV_API_KEY_MAP.get(provider)
    return os.environ.get(env_var) if env_var else None


def is_local_base_url(base_url: str | None) -> bool:
    if not base_url:
        return False

    parsed = urlparse(base_url if "://" in base_url else f"https://{base_url}")
    hostname = parsed.hostname
    if hostname is None:
        return False

    normalized = hostname.lower()
    if normalized in {"localhost", "127.0.0.1", "0.0.0.0", "::1"}:
        return True
    if normalized.endswith(".local"):
        return True

    try:
        addr = ip_address(normalized)
    except ValueError:
        return False

    return addr.is_loopback or addr.is_private or addr.is_link_local


def resolve_tls_setting() -> ssl.SSLContext | bool | None:
    # None means "keep the caller's default trust": SDK callers build their own
    # client, aiohttp treats None as its default, and httpx2 callers must not
    # pass verify=None.
    tls = kon_config.llm.tls
    if tls.insecure_skip_verify:
        return False
    if tls.system_certs:
        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    return None


def llm_timeout() -> httpx2.Timeout:
    # One timeout policy for every SDK constructor and custom client: use the
    # configured request timeout for HTTP read/write/pool timeouts, while
    # connect keeps the SDK default 5s (capped by the configured value when it
    # is smaller). These are per-operation limits, not an end-to-end deadline;
    # streaming responses may run longer while data continues to arrive.
    timeout_seconds = kon_config.llm.request_timeout_seconds
    return httpx2.Timeout(timeout_seconds, connect=min(5.0, timeout_seconds))


def make_http_client() -> httpx2.AsyncClient:
    verify = resolve_tls_setting()
    if verify is None:
        # httpx2 defaults to the OS trust store, but these SDK callers previously
        # got httpx's certifi-backed default. Rebuild that trust explicitly.
        if cafile := os.environ.get("SSL_CERT_FILE"):
            verify = ssl.create_default_context(cafile=cafile)
        elif capath := os.environ.get("SSL_CERT_DIR"):
            verify = ssl.create_default_context(capath=capath)
        else:
            verify = ssl.create_default_context(cafile=certifi.where())
    # Match the SDK default clients (openai/anthropic _constants) so enabling a
    # custom client does not change connection behavior.
    return httpx2.AsyncClient(
        verify=verify,
        timeout=llm_timeout(),
        limits=httpx2.Limits(max_connections=1000, max_keepalive_connections=100),
        follow_redirects=True,
    )


def make_aiohttp_connector(*, allow_insecure: bool = True) -> "aiohttp.TCPConnector | None":
    # OAuth endpoints are public and credential-bearing, so callers pass
    # allow_insecure=False to keep certificate verification on there even
    # when insecure_skip_verify targets a local LLM endpoint.
    import aiohttp

    setting = resolve_tls_setting()
    if setting is None or (setting is False and not allow_insecure):
        return None
    return aiohttp.TCPConnector(ssl=setting)


def resolve_api_key(
    explicit_api_key: str | None,
    *,
    env_vars: list[str] | tuple[str, ...] = (),
    base_url: str | None = None,
    auth_mode: AuthMode = "required",
) -> str | None:
    if explicit_api_key:
        return explicit_api_key

    for env_var in env_vars:
        value = os.environ.get(env_var)
        if value:
            return value

    if auth_mode == "none":
        return LOCAL_API_KEY_PLACEHOLDER
    if auth_mode == "auto" and is_local_base_url(base_url):
        return LOCAL_API_KEY_PLACEHOLDER

    return None


@dataclass
class ProviderConfig:
    api_key: str | None = None
    base_url: str | None = None
    model: str = ""
    max_tokens: int = 8192
    temperature: float | None = None
    thinking_level: str = "high"
    provider: str | None = None
    session_id: str | None = None
    openai_compat_auth_mode: AuthMode = "auto"
    anthropic_compat_auth_mode: AuthMode = "auto"


class LLMStream(AsyncIterator["StreamPart"]):
    """
    Async iterator over stream parts with access to final usage/metadata.

    Usage:
        stream = await provider.stream(messages, tools)
        async for part in stream:
            match part:
                case TextPart(text=t):
                    print(t, end="")
                case ThinkPart(think=t):
                    print(f"[thinking] {t}")
                case ToolCallStart(id=id, name=name):
                    print(f"Tool call: {name}")
                ...

        # After iteration, access final stats
        print(f"Usage: {stream.usage}")
    """

    def __init__(self) -> None:
        self._iterator: AsyncIterator[StreamPart] | None = None
        self._usage: Usage | None = None
        self._id: str | None = None

    def set_iterator(self, iterator: AsyncIterator[StreamPart]) -> None:
        self._iterator = iterator

    def __aiter__(self) -> AsyncIterator[StreamPart]:
        return self

    async def __anext__(self) -> StreamPart:
        if self._iterator is None:
            raise StopAsyncIteration
        return await self._iterator.__anext__()

    async def aclose(self) -> None:
        if self._iterator is None:
            return
        close = getattr(self._iterator, "aclose", None)
        if close is not None:
            await close()

    @property
    def usage(self) -> Usage | None:
        return self._usage

    @property
    def id(self) -> str | None:
        return self._id


class BaseProvider(ABC):
    name: str
    thinking_levels: list[str] = DEFAULT_THINKING_LEVELS

    def __init__(self, config: ProviderConfig):
        self.config = config

    @property
    def thinking_level(self) -> str:
        return self.config.thinking_level

    def set_thinking_level(self, level: str) -> None:
        if level not in self.thinking_levels:
            raise ValueError(
                f"Invalid thinking level '{level}' for {self.name}. "
                f"Valid levels: {self.thinking_levels}"
            )
        self.config.thinking_level = level

    def cycle_thinking_level(self) -> str:
        levels = self.thinking_levels
        current_idx = (
            levels.index(self.config.thinking_level) if self.config.thinking_level in levels else 0
        )
        next_idx = (current_idx + 1) % len(levels)
        new_level = levels[next_idx]
        self.config.thinking_level = new_level
        return new_level

    # Deliberate no-op: providers without owned clients need no cleanup.
    async def aclose(self) -> None:  # noqa: B027
        pass

    async def stream(
        self,
        messages: list[Message],
        *,
        system_prompt: str | None = None,
        tools: list[ToolDefinition] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> LLMStream:
        return await self._stream_impl(
            messages,
            system_prompt=system_prompt,
            tools=tools,
            temperature=temperature,
            max_tokens=max_tokens,
        )

    @abstractmethod
    async def _stream_impl(
        self,
        messages: list[Message],
        *,
        system_prompt: str | None = None,
        tools: list[ToolDefinition] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> LLMStream: ...

    @abstractmethod
    def should_retry_for_error(self, error: Exception) -> bool: ...
