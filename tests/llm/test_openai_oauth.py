import base64
import json
from typing import Any
from unittest.mock import patch

import aiohttp
import pytest

from kon.config import Config, reset_config, set_config
from kon.llm.oauth import openai as openai_oauth
from kon.llm.oauth.openai import (
    OpenAICredentials,
    get_valid_openai_credentials,
    get_valid_openai_token,
    login,
    save_openai_credentials,
)

_TLS_REQUEST_KEYS = {"ssl", "verify_ssl", "ssl_context", "fingerprint"}


def _access_token_with_account(account_id: str) -> str:
    payload = {"https://api.openai.com/auth": {"chatgpt_account_id": account_id}}
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"header.{encoded}.signature"


class _ProbeResponse:
    def __init__(self, data: dict[str, Any], status: int = 200):
        self._data = data
        self.status = status

    async def __aenter__(self) -> "_ProbeResponse":
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    async def json(self) -> dict[str, Any]:
        return self._data

    async def text(self) -> str:
        return json.dumps(self._data)


def _probe_session_factory(
    responses: list[_ProbeResponse],
    connectors: list[Any],
    requests: list[dict[str, Any]] | None = None,
):
    class _ProbeSession:
        def __init__(self, **kwargs: Any) -> None:
            connectors.append(kwargs.get("connector"))

        async def __aenter__(self) -> "_ProbeSession":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        def post(self, url: str, **kwargs: Any) -> _ProbeResponse:
            if requests is not None:
                requests.append({"url": url, **kwargs})
            return responses.pop(0)

    return _ProbeSession


@pytest.mark.asyncio
async def test_login_raises_runtime_error_when_server_fails_and_no_manual_input():
    with (
        patch("kon.llm.oauth.openai._start_callback_server", side_effect=OSError("port in use")),
        pytest.raises(RuntimeError, match="could not start callback server"),
    ):
        await login(on_auth_url=None, on_manual_input=None)


@pytest.mark.asyncio
async def test_get_valid_openai_credentials_returns_unexpired_credentials(tmp_path, monkeypatch):
    auth_path = tmp_path / "openai_auth.json"
    monkeypatch.setattr(openai_oauth, "get_openai_auth_path", lambda: auth_path)
    creds = OpenAICredentials(
        refresh="refresh", access="access", expires=9_999_999_999_999, account_id="account"
    )
    save_openai_credentials(creds)

    assert await get_valid_openai_credentials() == creds


@pytest.mark.asyncio
async def test_get_valid_openai_credentials_refreshes_expired_credentials(tmp_path, monkeypatch):
    auth_path = tmp_path / "openai_auth.json"
    monkeypatch.setattr(openai_oauth, "get_openai_auth_path", lambda: auth_path)
    expired = OpenAICredentials(
        refresh="old-refresh", access="old-access", expires=0, account_id="old"
    )
    refreshed = OpenAICredentials(
        refresh="new-refresh", access="new-access", expires=9_999_999_999_999, account_id="new"
    )
    save_openai_credentials(expired)
    seen: list[OpenAICredentials] = []

    async def fake_refresh(creds: OpenAICredentials) -> OpenAICredentials:
        seen.append(creds)
        return refreshed

    monkeypatch.setattr(openai_oauth, "refresh_openai_token", fake_refresh)

    assert await get_valid_openai_credentials() == refreshed
    assert seen == [expired]


@pytest.mark.asyncio
async def test_get_valid_openai_credentials_returns_none_when_refresh_fails(tmp_path, monkeypatch):
    auth_path = tmp_path / "openai_auth.json"
    monkeypatch.setattr(openai_oauth, "get_openai_auth_path", lambda: auth_path)
    save_openai_credentials(
        OpenAICredentials(refresh="refresh", access="access", expires=0, account_id="account")
    )

    async def fail_refresh(creds: OpenAICredentials) -> OpenAICredentials:
        raise RuntimeError("refresh failed")

    monkeypatch.setattr(openai_oauth, "refresh_openai_token", fail_refresh)

    assert await get_valid_openai_credentials() is None


@pytest.mark.asyncio
async def test_get_valid_openai_token_returns_access_from_valid_credentials(monkeypatch):
    creds = OpenAICredentials(
        refresh="refresh", access="access-token", expires=9_999_999_999_999, account_id="account"
    )

    async def fake_get_credentials() -> OpenAICredentials:
        return creds

    monkeypatch.setattr(openai_oauth, "get_valid_openai_credentials", fake_get_credentials)

    assert await get_valid_openai_token() == "access-token"


@pytest.mark.asyncio
async def test_refresh_session_wires_shared_tls_connector(tmp_path, monkeypatch):
    monkeypatch.setattr(
        openai_oauth, "get_openai_auth_path", lambda: tmp_path / "openai_auth.json"
    )
    connectors: list[Any] = []
    requests: list[dict[str, Any]] = []
    session_cls = _probe_session_factory(
        [
            _ProbeResponse(
                {
                    "access_token": _access_token_with_account("account"),
                    "refresh_token": "new-refresh",
                    "expires_in": 3600,
                }
            )
        ]
        * 3,
        connectors,
        requests,
    )
    monkeypatch.setattr(openai_oauth.aiohttp, "ClientSession", session_cls)
    creds = OpenAICredentials(refresh="old-refresh", access="old", expires=0, account_id="old")

    try:
        set_config(Config({}))
        await openai_oauth.refresh_openai_token(creds)
        assert connectors[-1] is None

        set_config(Config({"llm": {"tls": {"insecure_skip_verify": True}}}))
        refreshed = await openai_oauth.refresh_openai_token(creds)
        assert refreshed.refresh == "new-refresh"
        assert connectors[-1] is None

        set_config(Config({"llm": {"tls": {"system_certs": True}}}))
        await openai_oauth.refresh_openai_token(creds)
        connector = connectors[-1]
        assert isinstance(connector, aiohttp.TCPConnector)
        assert type(connector._ssl).__module__.startswith("truststore")
    finally:
        reset_config()

    for request in requests:
        assert not _TLS_REQUEST_KEYS & request.keys()
