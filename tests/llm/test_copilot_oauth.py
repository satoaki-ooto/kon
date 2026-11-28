from typing import Any

import pytest

from kon.config import Config, reset_config, set_config
from kon.llm.oauth import copilot as copilot_oauth

_TLS_REQUEST_KEYS = {"ssl", "verify_ssl", "ssl_context", "fingerprint"}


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

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise RuntimeError(f"HTTP {self.status}")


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

        def get(self, url: str, **kwargs: Any) -> _ProbeResponse:
            if requests is not None:
                requests.append({"url": url, **kwargs})
            return responses.pop(0)

    return _ProbeSession


@pytest.mark.asyncio
async def test_token_exchange_session_keeps_certificate_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connectors: list[Any] = []
    requests: list[dict[str, Any]] = []
    session_cls = _probe_session_factory(
        [_ProbeResponse({"token": "copilot-token", "expires_at": 123})], connectors, requests
    )
    monkeypatch.setattr(copilot_oauth.aiohttp, "ClientSession", session_cls)

    set_config(Config({"llm": {"tls": {"insecure_skip_verify": True}}}))
    try:
        token, _ = await copilot_oauth.exchange_for_copilot_token("gh-token")
        assert token == "copilot-token"
        assert connectors[-1] is None
    finally:
        reset_config()

    for request in requests:
        assert not _TLS_REQUEST_KEYS & request.keys()


@pytest.mark.asyncio
async def test_token_exchange_session_uses_system_certs_connector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connectors: list[Any] = []
    session_cls = _probe_session_factory(
        [_ProbeResponse({"token": "copilot-token", "expires_at": 123})], connectors
    )
    monkeypatch.setattr(copilot_oauth.aiohttp, "ClientSession", session_cls)

    set_config(Config({"llm": {"tls": {"system_certs": True}}}))
    try:
        await copilot_oauth.exchange_for_copilot_token("gh-token")
        connector = connectors[-1]
        assert connector is not None
        assert type(connector._ssl).__module__.startswith("truststore")
    finally:
        reset_config()
