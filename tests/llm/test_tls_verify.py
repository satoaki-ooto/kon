import asyncio
import ssl
from typing import cast

import certifi
import httpx2
import pytest
import truststore
from pydantic import ValidationError

from kon.config import Config, reset_config, set_config
from kon.llm.base import ProviderConfig, make_http_client, resolve_tls_setting
from kon.llm.providers.anthropic import AnthropicProvider
from kon.llm.providers.openai_completions import OpenAICompletionsProvider


@pytest.fixture(autouse=True)
def _restore_config():
    yield
    reset_config()


def _pool(client: httpx2.AsyncClient) -> object:
    transport = cast(httpx2.AsyncHTTPTransport, client._transport)
    return transport._pool


def _pool_ssl_context(client: httpx2.AsyncClient) -> ssl.SSLContext:
    context = getattr(_pool(client), "_ssl_context", None)
    assert context is not None
    return context


def test_default_tls_options_preserve_default_trust():
    set_config(Config({}))

    tls = Config({}).llm.tls
    assert tls.insecure_skip_verify is False
    assert tls.system_certs is False
    assert resolve_tls_setting() is None


@pytest.mark.parametrize(
    ("env", "expected_context_kwargs"),
    [
        pytest.param(
            {"SSL_CERT_FILE": "/tmp/env-cert.pem", "SSL_CERT_DIR": "/tmp/env-certs"},
            {"cafile": "/tmp/env-cert.pem"},
            id="ssl-cert-file-wins-over-dir",
        ),
        pytest.param(
            {"SSL_CERT_DIR": "/tmp/env-certs"},
            {"capath": "/tmp/env-certs"},
            id="ssl-cert-dir-only",
        ),
        pytest.param({}, {"cafile": "/tmp/certifi-bundle.pem"}, id="certifi-fallback"),
    ],
)
def test_make_http_client_default_ca_precedence(monkeypatch, env, expected_context_kwargs):
    context = ssl.create_default_context()
    context_calls: list[dict[str, str]] = []

    def fake_create_default_context(**kwargs: str) -> ssl.SSLContext:
        context_calls.append(kwargs)
        return context

    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(ssl, "create_default_context", fake_create_default_context)
    monkeypatch.setattr(certifi, "where", lambda: "/tmp/certifi-bundle.pem")

    set_config(Config({}))
    client = make_http_client()
    try:
        assert context_calls == [expected_context_kwargs]
        assert _pool_ssl_context(client) is context
    finally:
        asyncio.run(client.aclose())


def test_make_http_client_skips_verify_when_enabled():
    set_config(Config({"llm": {"tls": {"insecure_skip_verify": True}}}))

    client = make_http_client()
    try:
        assert client is not None
        assert client.follow_redirects is True
        pool = _pool(client)
        assert getattr(pool, "_max_connections", None) == 1000
        assert getattr(pool, "_max_keepalive_connections", None) == 100
        assert _pool_ssl_context(client).verify_mode == ssl.CERT_NONE
    finally:
        if client is not None:
            asyncio.run(client.aclose())


def test_make_http_client_honors_request_timeout():
    set_config(
        Config({"llm": {"tls": {"insecure_skip_verify": True}, "request_timeout_seconds": 1234}})
    )

    client = make_http_client()
    try:
        assert client is not None
        assert client.timeout == httpx2.Timeout(1234, connect=5.0)
    finally:
        if client is not None:
            asyncio.run(client.aclose())


def test_make_http_client_connect_timeout_capped_by_configured_value():
    set_config(
        Config({"llm": {"tls": {"insecure_skip_verify": True}, "request_timeout_seconds": 2}})
    )

    client = make_http_client()
    try:
        assert client is not None
        assert client.timeout == httpx2.Timeout(2, connect=2.0)
    finally:
        if client is not None:
            asyncio.run(client.aclose())


def test_make_http_client_uses_truststore_when_system_certs_enabled(monkeypatch):
    calls: list[int] = []
    contexts: list[ssl.SSLContext] = []

    def fake_ssl_context(protocol: int) -> ssl.SSLContext:
        calls.append(protocol)
        context = ssl.create_default_context()
        contexts.append(context)
        return context

    monkeypatch.setattr(truststore, "SSLContext", fake_ssl_context)
    set_config(Config({"llm": {"tls": {"system_certs": True}, "request_timeout_seconds": 4321}}))

    client = make_http_client()
    try:
        assert calls == [ssl.PROTOCOL_TLS_CLIENT]
        assert client is not None
        assert client.timeout == httpx2.Timeout(4321, connect=5.0)
        assert client.follow_redirects is True
        assert _pool_ssl_context(client) is contexts[0]
        assert _pool_ssl_context(client).verify_mode == ssl.CERT_REQUIRED
    finally:
        if client is not None:
            asyncio.run(client.aclose())


def test_make_http_client_wires_real_truststore_context():
    set_config(Config({"llm": {"tls": {"system_certs": True}}}))

    client = make_http_client()
    try:
        assert client is not None
        context = _pool_ssl_context(client)
        assert type(context).__module__.startswith("truststore")
        assert context.verify_mode == ssl.CERT_REQUIRED
    finally:
        if client is not None:
            asyncio.run(client.aclose())


@pytest.mark.parametrize("provider_cls", [OpenAICompletionsProvider, AnthropicProvider])
def test_sdk_provider_accepts_httpx2_custom_client(
    provider_cls: type[OpenAICompletionsProvider | AnthropicProvider],
):
    set_config(
        Config({"llm": {"tls": {"insecure_skip_verify": True}, "request_timeout_seconds": 1234}})
    )

    provider = provider_cls(ProviderConfig(api_key="test-key", model="test-model"))
    sdk_client = provider._client
    try:
        client = sdk_client._client
        assert isinstance(client, httpx2.AsyncClient)
        assert client.timeout == httpx2.Timeout(1234, connect=5.0)
        pool = _pool(client)
        assert getattr(pool, "_max_connections", None) == 1000
        assert getattr(pool, "_max_keepalive_connections", None) == 100
        assert _pool_ssl_context(client).verify_mode == ssl.CERT_NONE
    finally:
        asyncio.run(sdk_client.close())


def test_resolve_tls_setting_by_mode():
    set_config(Config({}))
    assert resolve_tls_setting() is None

    set_config(Config({"llm": {"tls": {"insecure_skip_verify": True}}}))
    assert resolve_tls_setting() is False

    set_config(Config({"llm": {"tls": {"system_certs": True}}}))
    assert isinstance(resolve_tls_setting(), ssl.SSLContext)


def test_conflicting_tls_options_are_rejected():
    with pytest.raises(ValidationError, match="cannot both be true"):
        Config({"llm": {"tls": {"system_certs": True, "insecure_skip_verify": True}}})
