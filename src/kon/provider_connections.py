import re
import tomllib
from dataclasses import dataclass
from urllib.parse import urlsplit

from kon import get_config_dir
from kon.llm.providers import PROVIDER_API_BY_NAME

_OAUTH_TYPES = {"openai-codex", "github-copilot", "xai"}


@dataclass(frozen=True)
class ProviderConnection:
    name: str
    type: str
    base_url: str | None
    # OAuth implementations have no per-connection credential reference.
    api_key_env: str | None


class ProviderConnectionError(ValueError):
    def __init__(self, name: str, problem: str):
        super().__init__(f"Provider connection {name!r}: {problem}")


def _valid_base_url(value: str) -> bool:
    if not value.isprintable() or re.search(r"[\s\\?#]", value):
        return False
    try:
        url = urlsplit(value)
        return (
            url.scheme in ("http", "https")
            and bool(url.hostname)
            and url.username is None
            and url.port != 0
        )
    except ValueError:
        return False


def _api_key_env(name: str, auth: object) -> str:
    if not isinstance(auth, dict):
        raise ProviderConnectionError(name, "expected an [auth] table")
    if auth.get("type") != "api_key":
        raise ProviderConnectionError(name, "auth.type must be 'api_key'")
    if auth.get("source") != "env":
        raise ProviderConnectionError(name, "auth.source must be 'env'")
    key = auth.get("key")
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
        raise ProviderConnectionError(name, "auth.key must be an environment variable name")
    if extra := auth.keys() - {"type", "source", "key"}:
        raise ProviderConnectionError(name, f"unexpected auth field {min(extra)!r}")
    return key


def load_provider_connection(name: str) -> ProviderConnection:
    if (
        not name.strip()
        or name in {".", ".."}
        or not name.isprintable()
        or re.search(r"[/\\:]", name)
    ):
        raise ProviderConnectionError(name, "expected a single provider file stem")

    directory = get_config_dir() / "providers"
    path = directory / f"{name}.toml"
    try:
        if directory.is_symlink() or path.is_symlink() or not path.is_file():
            raise ProviderConnectionError(
                name, "missing or invalid provider file under providers/"
            )
        with path.open("rb") as file:
            data = tomllib.load(file)
    except OSError:
        raise ProviderConnectionError(name, "cannot read provider file") from None
    except (tomllib.TOMLDecodeError, UnicodeDecodeError):
        raise ProviderConnectionError(name, "invalid UTF-8 TOML") from None

    provider_type = data.get("type")
    if not isinstance(provider_type, str) or provider_type not in PROVIDER_API_BY_NAME:
        raise ProviderConnectionError(name, "type must name a supported provider implementation")
    if extra := data.keys() - {"type", "base_url", "auth"}:
        raise ProviderConnectionError(name, f"unexpected field {min(extra)!r}")

    base_url = data.get("base_url")
    if base_url is None and provider_type == "azure-ai-foundry":
        raise ProviderConnectionError(name, "base_url is required for Azure AI Foundry")
    if base_url is not None and (not isinstance(base_url, str) or not _valid_base_url(base_url)):
        raise ProviderConnectionError(
            name, "base_url must be an HTTP(S) endpoint without credentials, query or fragment"
        )

    if provider_type in _OAUTH_TYPES:
        if "auth" in data:
            raise ProviderConnectionError(name, "omit auth for OAuth providers")
        api_key_env = None
    else:
        api_key_env = _api_key_env(name, data.get("auth"))
    return ProviderConnection(name, provider_type, base_url, api_key_env)
