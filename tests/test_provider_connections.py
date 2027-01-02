import contextlib
import json
import os
import platform
import sys
import traceback
from collections.abc import Generator
from dataclasses import asdict, fields
from pathlib import Path

import pytest

from kon.llm.providers import PROVIDER_API_BY_NAME
from kon.provider_connections import (
    ProviderAuthReference,
    ProviderConnection,
    ProviderConnectionError,
    load_provider_connection,
)

API_KEY_ENV = "PROVIDER_TEST_API_KEY"
TOP_LEVEL_FIELD = "TOP_SECRET_CONNECTION_FIELD"
TOP_LEVEL_VALUE = "TOP_SECRET_CONNECTION_VALUE"
AUTH_FIELD = "TOP_SECRET_AUTH_FIELD"
AUTH_VALUE = "TOP_SECRET_AUTH_VALUE"
PARSER_MARKER = "TOP_SECRET_TOML_MARKER"
ENDPOINT_MARKER = "TOP_SECRET_ENDPOINT_MARKER"
PATH_MARKER = "TOP_SECRET_RESOLVED_PATH"
VALUE_MARKER = "TOP_SECRET_METADATA_VALUE"

OAUTH_TYPES = frozenset({"openai-codex", "github-copilot", "xai"})
CASED_PROVIDER_TYPES = [
    "openai",
    "zhipu",
    "deepseek",
    "openrouter",
    "xai",
    "github-copilot",
    "openai-responses",
    "openai-codex",
    "azure-ai-foundry",
]
API_KEY_TYPES = set(CASED_PROVIDER_TYPES) - OAUTH_TYPES

AUTH = f'''[auth]
type = "api_key"
source = "env"
key = "{API_KEY_ENV}"
'''


def _definition(provider_type: str, endpoint: str | None = None, *, auth: bool = True) -> str:
    lines = [f'type = "{provider_type}"']
    if endpoint is not None:
        lines.append(f"base_url = {json.dumps(endpoint)}")
    if auth:
        lines.append(AUTH.rstrip("\n"))
    return "\n".join(lines) + "\n"


def _valid_definition(provider_type: str) -> tuple[str, ProviderConnection]:
    if provider_type == "azure-ai-foundry":
        endpoint = "https://work.example.com"
    elif provider_type in {"openai", "xai"}:
        endpoint = f"https://{provider_type}.example.com/v1"
    else:
        endpoint = None

    is_oauth = provider_type in OAUTH_TYPES
    auth = None if is_oauth else ProviderAuthReference("api_key", "env", API_KEY_ENV)
    definition = _definition(provider_type, endpoint, auth=not is_oauth)
    return definition, ProviderConnection(provider_type, provider_type, endpoint, auth)


AZURE = _definition("azure-ai-foundry", "https://work.example.com")
CODEX = _definition("openai-codex", auth=False)
ENV_AUTH_REFERENCE = ProviderAuthReference("api_key", "env", API_KEY_ENV)


@pytest.fixture
def providers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "xdg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(root))
    directory = root / "kon" / "providers"
    directory.mkdir(parents=True)
    return directory


def _diagnostic(error: BaseException) -> str:
    return "".join(traceback.format_exception(error))


@contextlib.contextmanager
def _int_max_str_digits(limit: int) -> Generator[None, None, None]:
    original = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(limit)
    try:
        yield
    finally:
        sys.set_int_max_str_digits(original)


def _snapshot(root: Path) -> dict[str, tuple[int, int, bytes | None]]:
    snapshot = {}
    for path in root.rglob("*"):
        status = path.lstat()
        content = path.read_bytes() if path.is_file() and not path.is_symlink() else None
        snapshot[str(path.relative_to(root))] = (status.st_mode, status.st_mtime_ns, content)
    return snapshot


def _forbid_filesystem(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("Provider lookup accessed the filesystem")

    monkeypatch.setattr("kon.provider_connections.get_config_dir", forbidden)
    monkeypatch.setattr("kon.provider_connections.os.open", forbidden)


def _guard_nonblocking_open(monkeypatch: pytest.MonkeyPatch, selected: Path) -> list[int]:
    opened: list[int] = []
    real_open = os.open

    def guarded_open(path: Path | str, flags: int) -> int:
        if Path(path) == selected:
            opened.append(flags)
            nonblocking = getattr(os, "O_NONBLOCK", 0)
            if nonblocking and not flags & nonblocking:
                pytest.fail("Provider definition was opened without O_NONBLOCK")
        return real_open(path, flags)

    monkeypatch.setattr("kon.provider_connections.os.open", guarded_open)
    return opened


def _forbid_target_read(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("Provider definition target was read")

    monkeypatch.setattr("kon.provider_connections.os.fdopen", forbidden)
    monkeypatch.setattr("kon.provider_connections.tomllib.load", forbidden)


def _forbid_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("Provider lookup performed runtime work")

    for target in (
        "kon.llm.base.BaseProvider.__init__",
        "kon.llm.base.BaseProvider.stream",
        "kon.llm.providers.get_provider_class",
        "kon.llm.oauth.openai.load_openai_credentials",
        "kon.llm.oauth.openai.refresh_openai_token",
        "kon.llm.oauth.copilot.load_credentials",
        "kon.llm.oauth.copilot.refresh_copilot_token",
        "kon.llm.oauth.xai.load_xai_credentials",
        "kon.llm.oauth.xai.refresh_xai_token",
        "kon.session.Session.__init__",
    ):
        monkeypatch.setattr(target, forbidden)


def _forbid_credential_environment(monkeypatch: pytest.MonkeyPatch, key: str) -> None:
    environment = type(os.environ)
    original_get = environment.get
    original_getitem = environment.__getitem__

    def guarded_get(env: "os._Environ[str]", name: str, default: str | None = None) -> str | None:
        assert name != key
        return original_get(env, name, default)

    def guarded_getitem(env: "os._Environ[str]", name: str) -> str:
        assert name != key
        return original_getitem(env, name)

    monkeypatch.setattr(environment, "get", guarded_get)
    monkeypatch.setattr(environment, "__getitem__", guarded_getitem)


@pytest.mark.parametrize("provider_type", sorted(CASED_PROVIDER_TYPES))
def test_valid_metadata_for_registered_types(providers: Path, provider_type: str) -> None:
    definition, expected = _valid_definition(provider_type)
    (providers / f"{provider_type}.toml").write_text(definition, encoding="utf-8")

    connection = load_provider_connection(provider_type)

    assert connection == expected
    assert tuple(field.name for field in fields(connection)) == (
        "name",
        "type",
        "base_url",
        "auth",
    )
    if connection.auth is not None:
        assert tuple(field.name for field in fields(connection.auth)) == ("type", "source", "key")


def test_metadata_cases_cover_the_registry_exactly() -> None:
    assert len(CASED_PROVIDER_TYPES) == len(set(CASED_PROVIDER_TYPES))
    assert set(CASED_PROVIDER_TYPES) == set(PROVIDER_API_BY_NAME)


def test_result_contract_is_exact(providers: Path) -> None:
    (providers / "azure.toml").write_text(AZURE, encoding="utf-8")
    (providers / "codex.toml").write_text(CODEX, encoding="utf-8")

    azure = load_provider_connection("azure")
    codex = load_provider_connection("codex")

    assert asdict(azure) == {
        "name": "azure",
        "type": "azure-ai-foundry",
        "base_url": "https://work.example.com",
        "auth": {"type": "api_key", "source": "env", "key": API_KEY_ENV},
    }
    assert asdict(codex) == {
        "name": "codex",
        "type": "openai-codex",
        "base_url": None,
        "auth": None,
    }


@pytest.mark.parametrize("use_xdg", [True, False])
def test_user_wide_roots_cwd_shadowing_and_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_xdg: bool
) -> None:
    root = tmp_path / "xdg" if use_xdg else Path.home() / ".config"
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    if use_xdg:
        monkeypatch.setenv("XDG_CONFIG_HOME", str(root))
    user = root / "kon" / "providers"
    cwd = tmp_path / "project"
    cwd_providers = cwd / ".kon" / "providers"
    user.mkdir(parents=True)
    cwd_providers.mkdir(parents=True)

    for suffix in ("work", "test"):
        endpoint = f"https://{suffix}.example.com"
        (user / f"azure-{suffix}.toml").write_text(
            _definition("azure-ai-foundry", endpoint), encoding="utf-8"
        )
    (cwd_providers / "azure-work.toml").write_text(CODEX, encoding="utf-8")
    (cwd_providers / "local.toml").write_text(CODEX, encoding="utf-8")
    (user / "broken.toml").write_text(f'"{PARSER_MARKER}" = [', encoding="utf-8")
    monkeypatch.chdir(cwd)

    for suffix in ("work", "test"):
        endpoint = f"https://{suffix}.example.com"
        assert load_provider_connection(f"azure-{suffix}") == ProviderConnection(
            f"azure-{suffix}", "azure-ai-foundry", endpoint, ENV_AUTH_REFERENCE
        )

    (user / "azure-work.toml").rename(user / "renamed.toml")
    assert load_provider_connection("renamed").name == "renamed"
    with pytest.raises(ProviderConnectionError, match="azure-work"):
        load_provider_connection("azure-work")
    with pytest.raises(ProviderConnectionError, match="local"):
        load_provider_connection("local")


def test_relative_xdg_falls_back_to_home_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    cwd = tmp_path / "project"
    home_root = home / ".config" / "kon" / "providers"
    cwd_root = cwd / ".config" / "kon" / "providers"
    home_root.mkdir(parents=True)
    cwd_root.mkdir(parents=True)
    (home_root / "work.toml").write_text(CODEX, encoding="utf-8")
    (cwd_root / "work.toml").write_text(_definition("xai"), encoding="utf-8")
    (cwd_root / "only.toml").write_text(_definition("xai"), encoding="utf-8")

    monkeypatch.setattr("pathlib.Path.home", lambda: home)
    monkeypatch.setenv("XDG_CONFIG_HOME", ".config")
    monkeypatch.chdir(cwd)

    assert load_provider_connection("work") == ProviderConnection(
        "work", "openai-codex", None, None
    )
    with pytest.raises(ProviderConnectionError, match="only"):
        load_provider_connection("only")


@pytest.mark.parametrize(
    "name",
    [
        "",
        " ",
        "\t",
        ".",
        "..",
        "azure/../work",
        "/etc/passwd",
        "\\windows",
        "C:",
        "C:/work",
        "work:backup",
        "bad\x00name",
        "bad\x07name",
        "bad\x1bname",
        "bad\x7fname",
        "bad\nname",
    ],
)
def test_unsafe_names_rejected_before_filesystem(
    providers: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    _forbid_filesystem(monkeypatch)

    with pytest.raises(ProviderConnectionError) as error:
        load_provider_connection(name)

    diagnostic = str(error.value)
    assert "connection name" in diagnostic
    if name:
        assert repr(name) not in diagnostic


def test_malformed_selected_file_does_not_affect_unrelated_lookup(providers: Path) -> None:
    (providers / "broken.toml").write_text(f'"{PARSER_MARKER}" = [', encoding="utf-8")
    (providers / "azure.toml").write_text(AZURE, encoding="utf-8")

    connection = load_provider_connection("azure")
    with pytest.raises(ProviderConnectionError) as error:
        load_provider_connection("broken")

    assert connection.name == "azure"
    assert "TOML" in _diagnostic(error.value)
    assert PARSER_MARKER not in _diagnostic(error.value)


@pytest.mark.parametrize(
    ("definition", "field"),
    [
        (f'"{PARSER_MARKER}" = [', "TOML"),
        ("", "type"),
        (AUTH, "type"),
        ('type = ["TOP-SECRET"]\n', "type"),
        ('type = "TOP-SECRET"\n', "type"),
        ("type = 1\n", "type"),
        (f'type = "azure-ai-foundry"\n{AUTH}', "base_url"),
        (f'type = "openai"\nauth = "{VALUE_MARKER}"\n', "auth"),
        ('type = "openai"\n[auth]\n', "auth.type"),
        (
            'type = "openai"\n' + AUTH.replace('type = "api_key"', 'type = "TOP-SECRET"'),
            "auth.type",
        ),
        (
            'type = "openai"\n' + AUTH.replace('source = "env"', 'source = "TOP-SECRET"'),
            "auth.source",
        ),
        ('type = "openai"\n' + AUTH.replace(f'key = "{API_KEY_ENV}"\n', ""), "auth.key"),
        ('type = "openai"\n' + AUTH.replace(API_KEY_ENV, "TOP-SECRET=value"), "auth.key"),
    ],
)
def test_invalid_metadata_is_field_specific_and_redacted(
    providers: Path, definition: str, field: str
) -> None:
    (providers / "broken.toml").write_text(definition, encoding="utf-8")

    with pytest.raises(ProviderConnectionError) as error:
        load_provider_connection("broken")

    diagnostic = _diagnostic(error.value)
    assert "broken" in diagnostic
    assert field in diagnostic
    for marker in (PARSER_MARKER, VALUE_MARKER):
        assert marker not in diagnostic


@pytest.mark.parametrize(
    ("definition", "location"),
    [
        (CODEX + f'{TOP_LEVEL_FIELD} = "{TOP_LEVEL_VALUE}"\n', "top-level"),
        (AZURE + f'{AUTH_FIELD} = "{AUTH_VALUE}"\n', "auth"),
    ],
)
def test_unknown_fields_use_generic_labels_and_are_redacted(
    providers: Path, definition: str, location: str
) -> None:
    (providers / "broken.toml").write_text(definition, encoding="utf-8")

    with pytest.raises(ProviderConnectionError) as error:
        load_provider_connection("broken")

    diagnostic = _diagnostic(error.value)
    assert "broken" in diagnostic
    assert location in diagnostic
    for marker in (TOP_LEVEL_FIELD, TOP_LEVEL_VALUE, AUTH_FIELD, AUTH_VALUE):
        assert marker not in diagnostic


@pytest.mark.parametrize("provider_type", sorted(OAUTH_TYPES))
def test_oauth_types_reject_supplied_auth(providers: Path, provider_type: str) -> None:
    (providers / f"{provider_type}.toml").write_text(
        _definition(provider_type, auth=True), encoding="utf-8"
    )

    with pytest.raises(ProviderConnectionError) as error:
        load_provider_connection(provider_type)

    diagnostic = _diagnostic(error.value)
    assert provider_type in diagnostic
    assert "auth" in diagnostic
    assert API_KEY_ENV not in diagnostic


@pytest.mark.parametrize("provider_type", sorted(API_KEY_TYPES))
def test_api_key_types_require_environment_auth(providers: Path, provider_type: str) -> None:
    endpoint = "https://work.example.com" if provider_type == "azure-ai-foundry" else None
    (providers / f"{provider_type}.toml").write_text(
        _definition(provider_type, endpoint, auth=False), encoding="utf-8"
    )

    with pytest.raises(ProviderConnectionError) as error:
        load_provider_connection(provider_type)

    diagnostic = _diagnostic(error.value)
    assert provider_type in diagnostic
    assert "auth" in diagnostic


def test_keyless_local_endpoint_requires_auth(providers: Path) -> None:
    (providers / "local.toml").write_text(
        _definition("openai", "http://127.0.0.1:8080/v1", auth=False), encoding="utf-8"
    )

    with pytest.raises(ProviderConnectionError) as error:
        load_provider_connection("local")

    diagnostic = _diagnostic(error.value)
    assert "local" in diagnostic
    assert "auth" in diagnostic


def test_azure_requires_base_url(providers: Path) -> None:
    (providers / "azure.toml").write_text(f'type = "azure-ai-foundry"\n{AUTH}', encoding="utf-8")

    with pytest.raises(ProviderConnectionError) as error:
        load_provider_connection("azure")

    diagnostic = _diagnostic(error.value)
    assert "azure" in diagnostic
    assert "base_url" in diagnostic


def test_copilot_rejects_base_url(providers: Path) -> None:
    endpoint = "https://copilot.example.com"
    (providers / "copilot.toml").write_text(
        _definition("github-copilot", endpoint, auth=False), encoding="utf-8"
    )

    with pytest.raises(ProviderConnectionError) as error:
        load_provider_connection("copilot")

    diagnostic = _diagnostic(error.value)
    assert "copilot" in diagnostic
    assert "base_url" in diagnostic
    assert "OAuth" in diagnostic
    assert endpoint not in diagnostic


VALID_ENDPOINTS = [
    "http://example.com",
    "https://example.com/api",
    "https://example.com:443/v1",
    "http://example.com:1",
    "https://example.com:65535",
    "https://[::1]:8080/v1",
    "HTTPS://EXAMPLE.COM/PATH",
    "https://example.com/api%20",
    "https://bücher.example",
]


@pytest.mark.parametrize("endpoint", VALID_ENDPOINTS)
def test_valid_endpoints_are_preserved(providers: Path, endpoint: str) -> None:
    (providers / "endpoint.toml").write_text(_definition("openai", endpoint), encoding="utf-8")

    connection = load_provider_connection("endpoint")

    assert connection.base_url == endpoint


INVALID_ENDPOINTS = [
    "relative/path",
    "//example.com/path",
    "ftp://example.com",
    "http://",
    "http:///path",
    "https://user@example.com",
    "https://:pass@example.com",
    "https://@example.com",
    "https://example.com:",
    "https://example.com:abc",
    "https://example.com:-1",
    "https://example.com:0",
    "https://example.com:65536",
    "https://example.com/path?",
    "https://example.com/path#",
    f"https://example.com/path?q={ENDPOINT_MARKER}",
    "https://example.com/a\\b",
    " https://example.com",
    "https://example.com ",
    "https://example.com/a\tb",
    "https://example.com/a\nb",
    "https://example.com/a\x07b",
    "https://example.com/a\x00b",
    "https://exa|mple.org",
    "https://example.com/api%2",
    "https://example.com/api%GG",
    "https://☃.example.com",
]


@pytest.mark.parametrize("endpoint", INVALID_ENDPOINTS)
def test_invalid_endpoints_are_rejected_and_redacted(providers: Path, endpoint: str) -> None:
    (providers / "endpoint.toml").write_text(_definition("openai", endpoint), encoding="utf-8")

    with pytest.raises(ProviderConnectionError) as error:
        load_provider_connection("endpoint")

    diagnostic = _diagnostic(error.value)
    assert "endpoint" in diagnostic
    assert "base_url" in diagnostic
    assert endpoint not in diagnostic
    assert ENDPOINT_MARKER not in diagnostic


def test_follows_selected_file_link_into_repository(providers: Path, tmp_path: Path) -> None:
    repository = tmp_path / "repository" / PATH_MARKER
    repository.mkdir(parents=True)
    target = repository / "actual-definition.toml"
    target.write_text(AZURE, encoding="utf-8")
    (providers / "linked.toml").symlink_to(target)

    connection = load_provider_connection("linked")

    assert connection == ProviderConnection(
        "linked", "azure-ai-foundry", "https://work.example.com", ENV_AUTH_REFERENCE
    )


def test_follows_providers_directory_link_outside_configuration_root(
    providers: Path, tmp_path: Path
) -> None:
    external = tmp_path / "external" / PATH_MARKER
    external.mkdir(parents=True)
    (external / "work.toml").write_text(
        _definition("openai", "https://openai.example.com/v1"), encoding="utf-8"
    )
    providers.rmdir()
    providers.symlink_to(external, target_is_directory=True)

    connection = load_provider_connection("work")

    assert connection == ProviderConnection(
        "work", "openai", "https://openai.example.com/v1", ENV_AUTH_REFERENCE
    )


@pytest.mark.parametrize("link_kind", ["selected-file", "providers-directory"])
def test_dangling_links_are_unknown_without_paths(
    providers: Path, tmp_path: Path, link_kind: str
) -> None:
    missing = tmp_path / "external" / PATH_MARKER / "missing.toml"
    if link_kind == "selected-file":
        (providers / "dangling.toml").symlink_to(missing)
    else:
        providers.rmdir()
        providers.symlink_to(missing.parent, target_is_directory=True)

    with pytest.raises(ProviderConnectionError) as error:
        load_provider_connection("dangling")

    diagnostic = _diagnostic(error.value)
    assert "unknown" in diagnostic
    assert "dangling" in diagnostic
    assert str(missing) not in diagnostic
    assert PATH_MARKER not in diagnostic


@pytest.mark.parametrize("kind", ["directory", "fifo"])
@pytest.mark.parametrize("linked", [False, True])
def test_nonregular_targets_fail_without_blocking_or_reading(
    providers: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, linked: bool
) -> None:
    if platform.system().lower() == "windows":
        pytest.skip("POSIX descriptor semantics are required for this case")

    selected = providers / ("linked-target.toml" if linked else "direct-target.toml")
    if linked:
        external = tmp_path / "external" / PATH_MARKER
        external.mkdir(parents=True)
        target = external / "target"
    else:
        target = selected

    if kind == "directory":
        target.mkdir()
        if linked:
            selected.symlink_to(target, target_is_directory=True)
    else:
        os.mkfifo(target)
        if linked:
            selected.symlink_to(target)

    opened = _guard_nonblocking_open(monkeypatch, selected)
    _forbid_target_read(monkeypatch)

    with pytest.raises(ProviderConnectionError) as error:
        load_provider_connection(selected.stem)

    diagnostic = _diagnostic(error.value)
    assert "regular file" in diagnostic
    assert str(selected) not in diagnostic
    if linked:
        assert str(target) not in diagnostic
        assert PATH_MARKER not in diagnostic
    assert len(opened) == 1


def test_regular_target_replaced_before_open_is_rejected(
    providers: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if platform.system().lower() == "windows":
        pytest.skip("POSIX descriptor semantics are required for this case")

    selected = providers / "race.toml"
    selected.write_text(AZURE, encoding="utf-8")
    external = tmp_path / "external" / PATH_MARKER
    external.mkdir(parents=True)
    replacement = external / "replacement"
    os.mkfifo(replacement)

    real_open = os.open

    def replace_before_open(path: Path | str, flags: int) -> int:
        if Path(path) == selected:
            nonblocking = getattr(os, "O_NONBLOCK", 0)
            if nonblocking and not flags & nonblocking:
                pytest.fail("Provider definition was opened without O_NONBLOCK")
            selected.unlink()
            selected.symlink_to(replacement)
        return real_open(path, flags)

    monkeypatch.setattr("kon.provider_connections.os.open", replace_before_open)
    _forbid_target_read(monkeypatch)

    with pytest.raises(ProviderConnectionError) as error:
        load_provider_connection("race")

    diagnostic = _diagnostic(error.value)
    assert "regular file" in diagnostic
    assert str(replacement) not in diagnostic
    assert PATH_MARKER not in diagnostic


def test_unreadable_selected_file_reports_a_read_failure(
    providers: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    selected = providers / "locked.toml"
    selected.write_text(CODEX, encoding="utf-8")
    real_open = os.open

    def deny_selected(path: Path | str, flags: int) -> int:
        if Path(path) == selected:
            raise PermissionError(13, "Permission denied")
        return real_open(path, flags)

    monkeypatch.setattr("kon.provider_connections.os.open", deny_selected)

    with pytest.raises(ProviderConnectionError) as error:
        load_provider_connection("locked")

    diagnostic = _diagnostic(error.value)
    assert "locked" in diagnostic
    assert "cannot read" in diagnostic
    assert str(selected) not in diagnostic


@pytest.mark.parametrize(
    ("content", "failure"), [(b"invalid [", "TOML"), (b'type = "\xff"\n', "UTF-8")]
)
def test_selected_decode_failures_are_actionable(
    providers: Path, content: bytes, failure: str
) -> None:
    (providers / "broken.toml").write_bytes(content)

    with pytest.raises(ProviderConnectionError) as error:
        load_provider_connection("broken")

    diagnostic = _diagnostic(error.value)
    assert "broken" in diagnostic
    assert failure in diagnostic


INT_LIMIT_CASES = [(640, "TOML"), (10000, "type"), (0, "type")]


@pytest.mark.parametrize(("limit", "expected"), INT_LIMIT_CASES)
def test_toml_integer_limit_failures_are_redacted(
    providers: Path, limit: int, expected: str
) -> None:
    digits = "1" * 4301
    (providers / "broken.toml").write_text(f"type = {digits}\n", encoding="utf-8")

    with _int_max_str_digits(limit), pytest.raises(ProviderConnectionError) as error:
        load_provider_connection("broken")

    diagnostic = _diagnostic(error.value)
    assert "broken" in diagnostic
    assert expected in diagnostic
    assert digits not in diagnostic


def test_toml_recursion_failure_is_redacted(providers: Path) -> None:
    depth = sys.getrecursionlimit() + 100
    definition = f"type = {'[' * depth}{PARSER_MARKER}{']' * depth}\n"
    (providers / "broken.toml").write_text(definition, encoding="utf-8")

    with pytest.raises(ProviderConnectionError) as error:
        load_provider_connection("broken")

    diagnostic = _diagnostic(error.value)
    assert "broken" in diagnostic
    assert "TOML" in diagnostic
    assert PARSER_MARKER not in diagnostic
    assert definition not in diagnostic


def test_offline_lookup_leaves_files_and_runtime_untouched(
    providers: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for provider_type in sorted(PROVIDER_API_BY_NAME):
        definition, _ = _valid_definition(provider_type)
        (providers / f"{provider_type}.toml").write_text(definition, encoding="utf-8")
    (providers / "bad.toml").write_text(f'"{PARSER_MARKER}" = [', encoding="utf-8")
    invalid_endpoint = _definition("openai", f"https://example.com/?q={ENDPOINT_MARKER}")
    (providers / "invalid-endpoint.toml").write_text(invalid_endpoint, encoding="utf-8")

    _forbid_runtime(monkeypatch)
    _forbid_credential_environment(monkeypatch, API_KEY_ENV)
    before = _snapshot(providers)

    for provider_type in sorted(PROVIDER_API_BY_NAME):
        _, expected = _valid_definition(provider_type)
        assert load_provider_connection(provider_type) == expected

    with pytest.raises(ProviderConnectionError, match="bad"):
        load_provider_connection("bad")
    with pytest.raises(ProviderConnectionError) as error:
        load_provider_connection("invalid-endpoint")

    assert "base_url" in _diagnostic(error.value)
    assert ENDPOINT_MARKER not in _diagnostic(error.value)
    assert _snapshot(providers) == before
