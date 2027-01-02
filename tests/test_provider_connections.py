import os
import traceback
from pathlib import Path

import pytest

from kon.llm.providers import PROVIDER_API_BY_NAME
from kon.provider_connections import (
    ProviderConnection,
    ProviderConnectionError,
    load_provider_connection,
)

CODEX = 'type = "openai-codex"\n'
AUTH = """[auth]
type = "api_key"
source = "env"
key = "AZURE_WORK_API_KEY"
"""
AZURE = 'type = "azure-ai-foundry"\nbase_url = "https://work.example.com"\n' + AUTH


@pytest.fixture
def providers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    directory = tmp_path / "kon/providers"
    directory.mkdir(parents=True)
    return directory


@pytest.mark.parametrize("xdg", [True, False])
def test_only_user_connections(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, xdg: bool):
    monkeypatch.chdir(tmp_path)
    root = Path.home() / ".config"
    if xdg:
        root = tmp_path / "xdg"
        monkeypatch.setenv("XDG_CONFIG_HOME", str(root))
    user = root / "kon/providers"
    local = tmp_path / ".kon/providers"
    for directory in (user, local):
        directory.mkdir(parents=True)
    (user / "azure-work.toml").write_text(AZURE)
    (user / "azure-test.toml").write_text(AZURE.replace("work", "test").replace("WORK", "TEST"))
    (user / "broken.toml").write_bytes(b"invalid [")
    (local / "azure-work.toml").write_text(CODEX)
    (local / "local.toml").write_text(CODEX)

    for suffix in ("work", "test"):
        name = f"azure-{suffix}"
        assert load_provider_connection(name) == ProviderConnection(
            name,
            "azure-ai-foundry",
            f"https://{suffix}.example.com",
            f"AZURE_{suffix.upper()}_API_KEY",
        )
    (user / "azure-work.toml").rename(user / "renamed.toml")
    assert load_provider_connection("renamed").name == "renamed"
    for missing in ("azure-work", "local"):
        with pytest.raises(ProviderConnectionError, match=missing):
            load_provider_connection(missing)


def test_reject_path_references_and_symlinks(providers: Path):
    outside = providers.parent / "outside.toml"
    outside.write_text(CODEX)
    (providers / "link.toml").symlink_to(outside)
    for name in (
        "",
        " ",
        ".",
        "..",
        "../outside",
        r"..\outside",
        str(outside.with_suffix("")),
        "link",
        "bad\x00name",
    ):
        with pytest.raises(ProviderConnectionError) as error:
            load_provider_connection(name)
        assert repr(name) in str(error.value)
    providers.rename(providers.parent / "old")
    providers.symlink_to(outside.parent, target_is_directory=True)
    with pytest.raises(ProviderConnectionError, match="outside"):
        load_provider_connection("outside")


@pytest.mark.parametrize(
    ("definition", "field"),
    [
        ('"SECRET" = [', "TOML"),
        ("", "type"),
        ('type = "SECRET"', "type"),
        ('type = ["SECRET"]', "type"),
        ('name = "SECRET"\n' + CODEX, "name"),
        (CODEX + AUTH, "auth"),
        (AZURE.replace('base_url = "https://work.example.com"', ""), "base_url"),
        (AZURE.replace("https://work.example.com", "https://SECRET@host"), "base_url"),
        (AZURE.replace("https://work.example.com", "SECRET"), "base_url"),
        (AZURE.replace(AUTH, ""), "auth"),
        (AZURE.replace(AUTH, 'auth = "SECRET"'), "auth"),
        (AZURE.replace("api_key", "SECRET"), "auth.type"),
        (AZURE.replace("env", "SECRET"), "auth.source"),
        (AZURE.replace('key = "AZURE_WORK_API_KEY"', ""), "auth.key"),
        (AZURE.replace("AZURE_WORK_API_KEY", "SECRET=value"), "auth.key"),
        (AZURE + 'value = "SECRET"', "value"),
    ],
)
def test_invalid_metadata(providers: Path, definition: str, field: str):
    (providers / "broken.toml").write_text(definition)
    with pytest.raises(ProviderConnectionError) as error:
        load_provider_connection("broken")
    assert "broken" in str(error.value)
    assert field in str(error.value)
    assert "SECRET" not in "".join(traceback.format_exception(error.value))


def test_offline_read_only_lookup(providers: Path, monkeypatch: pytest.MonkeyPatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected credential, provider or session access")

    for target in (
        "kon.llm.base.BaseProvider.__init__",
        "kon.llm.base.BaseProvider.stream",
        "kon.llm.oauth.openai.load_openai_credentials",
        "kon.llm.oauth.openai.refresh_openai_token",
        "kon.llm.oauth.copilot.load_credentials",
        "kon.llm.oauth.copilot.refresh_copilot_token",
        "kon.llm.oauth.xai.load_xai_credentials",
        "kon.llm.oauth.xai.refresh_xai_token",
        "kon.session.Session.__init__",
    ):
        monkeypatch.setattr(target, forbidden)

    monkeypatch.delenv("AZURE_WORK_API_KEY", raising=False)
    getitem = type(os.environ).__getitem__

    def guarded_getitem(self, key):
        assert key != "AZURE_WORK_API_KEY"
        return getitem(self, key)

    monkeypatch.setattr(type(os.environ), "__getitem__", guarded_getitem)
    oauth = {"openai-codex", "github-copilot", "xai"}
    for impl in PROVIDER_API_BY_NAME:
        definition = f'type = "{impl}"\n'
        if impl == "azure-ai-foundry":
            definition = AZURE
        elif impl not in oauth:
            definition += AUTH
        (providers / f"{impl}.toml").write_text(definition)
    (providers / "bad.toml").write_bytes(b"\xff")

    def snapshot():
        return {
            path: (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
            for path in providers.parent.rglob("*")
        }

    before = snapshot()
    for impl in PROVIDER_API_BY_NAME:
        connection = load_provider_connection(impl)
        assert connection.type == impl
        assert connection.api_key_env == (None if impl in oauth else "AZURE_WORK_API_KEY")
    with pytest.raises(ProviderConnectionError, match="bad"):
        load_provider_connection("bad")
    assert snapshot() == before
