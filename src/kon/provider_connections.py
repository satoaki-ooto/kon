import os
import re
import stat
import tomllib
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlsplit

import idna

from kon import CONFIG_DIR_NAME, get_config_dir
from kon.llm.providers import PROVIDER_API_BY_NAME

_OAUTH_TYPES = frozenset({"openai-codex", "github-copilot", "xai"})
_CONNECTION_FIELDS = frozenset({"type", "base_url", "auth"})
_AUTH_FIELDS = frozenset({"type", "source", "key"})
_ENVIRONMENT_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


@dataclass(frozen=True)
class ProviderAuthReference:
    type: Literal["api_key"]
    source: Literal["env"]
    key: str


@dataclass(frozen=True)
class ProviderConnection:
    name: str
    type: str
    base_url: str | None
    auth: ProviderAuthReference | None


class ProviderConnectionError(ValueError):
    def __init__(self, name: str | None, problem: str) -> None:
        self.problem = problem
        subject = "connection name" if name is None else f"provider connection {name!r}"
        super().__init__(f"{subject}: {problem}")


def _has_control_characters(value: str) -> bool:
    return any(unicodedata.category(char) == "Cc" for char in value)


def _reject_unsafe_name(name: str) -> None:
    if (
        not name.strip()
        or name in {".", ".."}
        or _has_control_characters(name)
        or re.search(r"[/\\:]", name)
    ):
        raise ProviderConnectionError(
            None,
            "must be a nonblank single filename component without path separators, "
            "drive letters, colons, or control characters",
        )


_HOSTNAME = re.compile(r"(?:[A-Za-z0-9!$&'()*+,;=._~-]|%[0-9A-Fa-f]{2})+")


def _valid_host(host: str) -> bool:
    if _HOSTNAME.fullmatch(host) is not None:
        return True
    # Non-ASCII internationalized hosts follow the IDNA encoding the HTTP client
    # applies; IDNA failures stay suppressed inside the generic base_url failure.
    try:
        idna.encode(host.lower())
    except UnicodeError:
        return False
    return True


def _valid_base_url(value: str) -> bool:
    # Reject forbidden characters and incomplete percent escapes before urlsplit
    # because it strips some leading whitespace and control characters instead of
    # preserving them.
    if _has_control_characters(value) or re.search(r"[\s\\?#]|%(?![0-9A-Fa-f]{2})", value):
        return False

    try:
        endpoint = urlsplit(value)
        host = endpoint.hostname
        if not host:
            return False
        # Bracketed IP literals are validated by urlsplit; reg-name hosts must use
        # RFC 3986 characters or encode as internationalized names.
        if ":" not in host and not _valid_host(host):
            return False
        hostport = endpoint.netloc.rsplit("@", 1)[-1]
        return (
            endpoint.scheme in {"http", "https"}
            and endpoint.username is None
            and endpoint.password is None
            and not hostport.endswith(":")
            and endpoint.port != 0
        )
    except ValueError:
        return False


def _environment_auth(name: str, value: object) -> ProviderAuthReference:
    if not isinstance(value, dict):
        raise ProviderConnectionError(name, "auth must be a table")
    auth = cast("dict[str, object]", value)

    if auth.keys() - _AUTH_FIELDS:
        raise ProviderConnectionError(
            name, "auth has unsupported fields; expected type, source, and key"
        )
    if auth.get("type") != "api_key":
        raise ProviderConnectionError(name, 'auth.type must be "api_key"')
    if auth.get("source") != "env":
        raise ProviderConnectionError(name, 'auth.source must be "env"')
    key = auth.get("key")
    if not isinstance(key, str) or not _ENVIRONMENT_KEY.fullmatch(key):
        raise ProviderConnectionError(name, "auth.key must be an environment variable name")

    return ProviderAuthReference("api_key", "env", key)


def _validate_definition(
    name: str, data: dict[str, Any]
) -> tuple[str, str | None, ProviderAuthReference | None]:
    if data.keys() - _CONNECTION_FIELDS:
        raise ProviderConnectionError(
            name,
            "connection metadata has unsupported top-level fields; "
            "expected type, base_url, and auth",
        )

    provider_type = data.get("type")
    if (
        not isinstance(provider_type, str)
        or not provider_type
        or provider_type not in PROVIDER_API_BY_NAME
    ):
        raise ProviderConnectionError(name, "type must name a supported provider implementation")

    if provider_type == "github-copilot" and "base_url" in data:
        raise ProviderConnectionError(
            name,
            "base_url must be omitted because github-copilot derives "
            "its endpoint from OAuth credentials",
        )

    raw_base_url = data.get("base_url")
    if provider_type == "azure-ai-foundry" and raw_base_url is None:
        raise ProviderConnectionError(name, "base_url is required for azure-ai-foundry")

    base_url: str | None = None
    if raw_base_url is not None:
        if not isinstance(raw_base_url, str) or not _valid_base_url(raw_base_url):
            raise ProviderConnectionError(
                name,
                "base_url must be an absolute HTTP(S) URL with a host and a valid explicit port "
                "from 1 through 65535, without userinfo, query, fragment, whitespace, control "
                "characters, or backslashes",
            )
        base_url = raw_base_url

    if provider_type in _OAUTH_TYPES:
        if "auth" in data:
            raise ProviderConnectionError(name, "auth must be omitted for built-in OAuth")
        return provider_type, base_url, None

    return provider_type, base_url, _environment_auth(name, data.get("auth"))


def _read_definition(name: str, path: Path) -> dict[str, Any]:
    # O_NONBLOCK prevents a selected FIFO from blocking at open; fstat validates
    # the target actually opened.
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        raise ProviderConnectionError(name, "unknown provider connection") from None
    except OSError:
        raise ProviderConnectionError(name, "cannot read provider definition") from None

    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ProviderConnectionError(name, "provider definition must be a regular file")

        with os.fdopen(fd, "rb") as definition_file:
            fd = -1
            try:
                return tomllib.load(definition_file)
            except UnicodeDecodeError:
                raise ProviderConnectionError(name, "definition is not valid UTF-8") from None
            except (ValueError, RecursionError):
                # tomllib.TOMLDecodeError is a ValueError; this also covers the
                # integer-digit and recursion limits that escape it unwrapped.
                raise ProviderConnectionError(name, "definition is not valid TOML") from None
    except OSError:
        raise ProviderConnectionError(name, "cannot read provider definition") from None
    finally:
        if fd != -1:
            os.close(fd)


def load_provider_connection(name: str) -> ProviderConnection:
    _reject_unsafe_name(name)
    config_dir = get_config_dir()
    if not config_dir.is_absolute():
        # A relative XDG_CONFIG_HOME would resolve against the working directory
        # and let a project shadow user-wide definitions; fall back to the
        # user-wide home root instead, per XDG Base Directory conventions.
        config_dir = Path.home() / ".config" / CONFIG_DIR_NAME
    path = config_dir / "providers" / f"{name}.toml"
    data = _read_definition(name, path)
    provider_type, base_url, auth = _validate_definition(name, data)
    return ProviderConnection(name, provider_type, base_url, auth)
