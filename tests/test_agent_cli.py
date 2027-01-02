import json
import subprocess
import sys
from pathlib import Path

import pytest

from kon.agent_definitions import UnknownAgentError, load_agent_definition
from kon.cli import main

DEFINITION = """\
description = "{description}"
[llm]
provider = "offline"
model = "unused"
thinking_level = "medium"
[system_prompt]
file = "missing.md"
[tools]
enabled = ["read", "grep", "find"]
[permissions]
mode = "prompt"
"""

OAUTH = 'type = "openai-codex"\n'
API_KEY = """\
type = "azure-ai-foundry"
base_url = "https://example.invalid"
[auth]
type = "api_key"
source = "env"
key = "SECRET_MARKER"
"""


@pytest.fixture
def agents(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    directory = Path.home() / ".config/kon/agents"
    directory.mkdir(parents=True)
    for name, description in [("reviewer", "Review changes"), ("coder", "Write code")]:
        (directory / f"{name}.toml").write_text(DEFINITION.format(description=description))
    return directory


@pytest.fixture
def providers(agents):
    directory = agents.parent / "providers"
    directory.mkdir()
    (directory / "offline.toml").write_text(OAUTH)
    return directory


@pytest.fixture
def run_cli(monkeypatch, capsys):
    def run(*args, status=0):
        monkeypatch.setattr(sys, "argv", ["kon", *args])
        if status:
            with pytest.raises(SystemExit) as exc:
                main()
            assert exc.value.code == status
        else:
            main()
        captured = capsys.readouterr()
        if status:
            assert not captured.out
            assert captured.err
            return captured.err
        assert not captured.err
        return captured.out

    return run


@pytest.mark.parametrize("flags", [[], ["--json"]])
def test_list_user_agents(agents, run_cli, flags):
    output = run_cli("agent", "list", *flags)
    if flags:
        assert json.loads(output) == [
            {"name": "coder", "description": "Write code"},
            {"name": "reviewer", "description": "Review changes"},
        ]
    else:
        assert output == "coder\tWrite code\nreviewer\tReview changes\n"

    local = Path(".kon/agents")
    local.mkdir(parents=True)
    for content in [DEFINITION.format(description="Local"), "invalid"]:
        (local / "coder.toml").write_text(content)
        assert run_cli("agent", "list", *flags) == output


@pytest.mark.parametrize(
    ("toml_description", "text_description", "decoded_description"),
    [
        ("plain", "plain", "plain"),
        (r"tab\there", r"tab\there", "tab\there"),
        (r"line\nbreak", r"line\nbreak", "line\nbreak"),
        (r"return\rstop", r"return\rstop", "return\rstop"),
        (r"escape\u001b", r"escape\x1b", "escape\x1b"),
        (r"back\\slash", r"back\\slash", "back\\slash"),
        (r"nul\u0000", r"nul\x00", "nul\x00"),
        (r"del\u007f", r"del\x7f", "del\x7f"),
        (r"c1\u0080", r"c1\x80", "c1\x80"),
        (r"c1\u009f", r"c1\x9f", "c1\x9f"),
        (r"line\u2028separator", r"line\u2028separator", "line\u2028separator"),
        (r"para\u2029graph", r"para\u2029graph", "para\u2029graph"),
    ],
)
def test_description_escaping(
    agents, run_cli, toml_description, text_description, decoded_description
):
    (agents / "reviewer.toml").unlink()
    (agents / "coder.toml").write_text(DEFINITION.format(description=toml_description))
    assert run_cli("agent", "list") == f"coder\t{text_description}\n"
    payload = json.loads(run_cli("agent", "list", "--json"))
    assert payload == [{"name": "coder", "description": decoded_description}]


def test_empty_and_missing_directory(run_cli):
    directory = Path.home() / ".config/kon/agents"
    assert run_cli("agent", "list") == ""
    assert run_cli("agent", "list", "--json") == "[]\n"
    assert not directory.exists()

    directory.mkdir(parents=True)
    assert run_cli("agent", "list") == ""
    assert run_cli("agent", "list", "--json") == "[]\n"
    assert list(directory.iterdir()) == []


def test_relative_xdg_config_home_lists_home_agents(tmp_path, monkeypatch, run_cli):
    home = tmp_path / "home"
    cwd = tmp_path / "project"
    home_agents = home / ".config" / "kon" / "agents"
    cwd_agents = cwd / ".config" / "kon" / "agents"
    home_agents.mkdir(parents=True)
    cwd_agents.mkdir(parents=True)
    (home_agents / "reviewer.toml").write_text(DEFINITION.format(description="Review changes"))
    (home_agents / "coder.toml").write_text(DEFINITION.format(description="Write code"))
    (cwd_agents / "coder.toml").write_text(DEFINITION.format(description="Local"))
    (cwd_agents / "only.toml").write_text(DEFINITION.format(description="Only"))

    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("XDG_CONFIG_HOME", ".config")
    monkeypatch.chdir(cwd)

    assert json.loads(run_cli("agent", "list", "--json")) == [
        {"name": "coder", "description": "Write code"},
        {"name": "reviewer", "description": "Review changes"},
    ]
    assert load_agent_definition("coder").description == "Write code"
    with pytest.raises(UnknownAgentError) as error:
        load_agent_definition("only")
    assert error.value.path == home_agents / "only.toml"


@pytest.mark.parametrize("flags", [[], ["--json"]])
@pytest.mark.parametrize("content", ["[broken", DEFINITION.replace("medium", "SECRET_MARKER")])
def test_invalid_sibling(agents, run_cli, flags, content):
    broken = agents / "reviewer.toml"
    broken.write_text(content)
    location = str(broken).replace("\\", "\\\\")
    error = run_cli("agent", "list", *flags, status=1)
    assert error == f"Invalid agent definition: {location}\n"
    assert "SECRET_MARKER" not in error


def test_error_location_escapes_controls(agents, run_cli):
    (agents / "reviewer.toml").unlink()
    broken = agents / "bad\n\t\\\x1b.toml"
    broken.write_text(DEFINITION.format(description="Broken"))
    error = run_cli("agent", "list", status=1)
    assert error.startswith("Invalid agent definition: ")
    assert error.endswith(r"bad\n\t\\\x1b.toml" + "\n")
    assert error.count("\n") == 1


@pytest.mark.parametrize(
    "args",
    [
        ["agent", "list"],
        ["agent", "list", "--json"],
        ["agent", "get", "reviewer"],
        ["agent", "get", "--json", "reviewer"],
    ],
)
def test_agents_path_is_file(run_cli, args):
    agents_path = Path.home() / ".config/kon/agents"
    agents_path.parent.mkdir(parents=True)
    agents_path.write_text("not a directory")
    location = str(agents_path).replace("\\", "\\\\")
    error = run_cli(*args, status=1)
    assert error == f"Invalid agent definition: {location}\n"
    assert "not a directory" not in error


@pytest.mark.parametrize(
    "args",
    [
        ["agent", "list"],
        ["agent", "list", "--json"],
        ["agent", "get", "reviewer"],
        ["agent", "get", "--json", "reviewer"],
    ],
)
def test_agents_path_is_unreadable(run_cli, monkeypatch, args):
    directory = Path.home() / ".config/kon/agents"
    directory.mkdir(parents=True)
    listed = Path.iterdir

    def unreadable(path):
        if path == directory:
            raise PermissionError(13, "SECRET_MARKER")
        return listed(path)

    monkeypatch.setattr(Path, "iterdir", unreadable)
    location = str(directory).replace("\\", "\\\\")
    error = run_cli(*args, status=1)
    assert error == f"Invalid agent definition: {location}\n"
    assert "SECRET_MARKER" not in error


@pytest.mark.parametrize(
    "args",
    [
        ["--insecure-skip-verify", "agent", "list"],
        ["-c", "agent", "list"],
        ["--version", "agent", "list"],
        ["--provider", "invalid", "agent", "list"],
        ["--api-key", "SECRET_MARKER", "agent", "list"],
        ["--api-key=SECRET_MARKER", "agent", "list"],
        ["agent", "list", "--api-key", "SECRET_MARKER"],
        ["agent", "list", "--api-key=SECRET_MARKER"],
        ["agent", "--api-key=SECRET_MARKER", "list"],
        ["agent", "list", "--js"],
        ["--version", "agent", "get", "reviewer"],
        ["--api-key", "SECRET_MARKER", "agent", "get", "reviewer"],
        ["agent", "get"],
        ["agent", "get", "--json"],
        ["agent", "get", "-h"],
        ["agent", "get", "-x"],
        ["agent", "get", "--api-key", "SECRET_MARKER"],
        ["agent", "get", "--api-key=SECRET_MARKER"],
        ["agent", "get", "--json=x"],
        ["agent", "get", "--"],
        ["agent", "get", "reviewer", "--js"],
        ["agent", "get", "reviewer", "--json", "--json"],
        ["agent", "get", "--json", "--json"],
        ["agent", "get", "reviewer", "coder"],
        ["agent", "unknown"],
        ["agent"],
    ],
)
def test_mixed_arguments(run_cli, monkeypatch, args):
    monkeypatch.setattr("kon.cli.build_parser", lambda: pytest.fail("startup parser invoked"))
    monkeypatch.setattr("kon.get_config", lambda: pytest.fail("runtime config accessed"))
    error = run_cli(*args, status=2)
    expected = (
        "usage: kon agent list [--json] | kon agent get NAME [--json]"
        if args[0] == "agent"
        else f"Cannot combine startup options with agent {args[args.index('agent') + 1]}"
    )
    assert error == f"{expected}\n"
    assert "SECRET_MARKER" not in error
    assert "--api-key" not in error


@pytest.fixture
def offline_cli():
    # Start guarding calls before importing kon, including functions imported by alias.
    script = """
import os
import sys

def audit(event, args):
    guarded = ("missing.md", os.path.join("kon", "config.toml"), "auth.json")
    if event == "open" and str(args[0]).endswith(guarded):
        raise AssertionError("unexpected file access")

sys.addaudithook(audit)
original = type(os.environ).__getitem__

def checked(self, key):
    if key == "SECRET_MARKER":
        raise AssertionError("credential read")
    return original(self, key)

type(os.environ).__getitem__ = checked

def guard(frame, event, arg):
    if event != "call":
        return
    module = frame.f_globals.get("__name__") or ""
    name = frame.f_code.co_name
    if name == "load_provider_connection" and sys.argv[1:3] == ["agent", "list"]:
        raise AssertionError("list looked up a connection")
    prohibited = {
        "create_provider",
        "get_config",
        "get_env_api_key",
        "resolve_api_key",
        "resolve_auto_register",
        "run_headless",
        "run_tui",
        "set_auto_register",
        "stream",
    }
    if module.startswith("kon.") and (
        name in prohibited
        or module.startswith("kon.llm.oauth")
        and name.startswith(("load_", "get_valid_", "refresh_"))
        or module in {"kon.session", "kon.runtime"}
        and name == "__init__"
    ):
        raise AssertionError((module, name))

sys.setprofile(guard)
from kon.cli import main
main()
sys.setprofile(None)
"""

    def run(*args, io_encoding=None):
        env = {"HOME": str(Path.home())}
        if io_encoding:
            env["PYTHONIOENCODING"] = io_encoding
        return subprocess.run(
            [sys.executable, "-c", script, *args],
            env=env,
            capture_output=True,
            text=True,
            encoding=io_encoding,
            timeout=30,
        )

    return run


def test_offline_process(agents, offline_cli):
    config = agents.parent / "config.toml"
    legacy = b'[llm]\ndefault_model = "legacy"\n'
    config.write_bytes(legacy)
    result = offline_cli("agent", "list", "--json")
    assert result.returncode == 0, result.stderr
    assert not result.stderr
    assert json.loads(result.stdout) == [
        {"name": "coder", "description": "Write code"},
        {"name": "reviewer", "description": "Review changes"},
    ]
    assert config.read_bytes() == legacy
    assert set(config.parent.iterdir()) == {config, agents}
    assert not (Path.cwd() / ".kon").exists()


@pytest.mark.parametrize("args", [["reviewer", "--json"], ["--json", "reviewer"]])
def test_get_json(agents, providers, run_cli, args):
    output = run_cli("agent", "get", *args)
    assert output.count("\n") == 1
    payload = json.loads(output)
    assert list(payload) == ["name", "description", "llm", "system_prompt", "tools", "permissions"]
    assert list(payload["llm"]) == ["provider", "model", "thinking_level"]
    assert list(payload["system_prompt"]) == ["file"]
    assert list(payload["tools"]) == ["enabled"]
    assert list(payload["permissions"]) == ["mode"]
    assert payload == {
        "name": "reviewer",
        "description": "Review changes",
        "llm": {"provider": "offline", "model": "unused", "thinking_level": "medium"},
        "system_prompt": {"file": "missing.md"},
        "tools": {"enabled": ["read", "grep", "find"]},
        "permissions": {"mode": "prompt"},
    }


def test_get_text_escapes_values_and_ignores_invalid_sibling(agents, providers, run_cli):
    (agents / "coder.toml").write_text("[broken")
    (agents / "reviewer.toml").write_text(
        DEFINITION.format(description=r"Review\nchanges").replace("unused", r"model\u001b")
    )
    assert run_cli("agent", "get", "reviewer") == (
        "name\treviewer\n"
        "description\tReview\\nchanges\n"
        "llm.provider\toffline\n"
        "llm.model\tmodel\\x1b\n"
        "llm.thinking_level\tmedium\n"
        "system_prompt.file\tmissing.md\n"
        "tools.enabled\tread, grep, find\n"
        "permissions.mode\tprompt\n"
    )
    payload = json.loads(run_cli("agent", "get", "reviewer", "--json"))
    assert payload["llm"]["model"] == "model\x1b"


@pytest.mark.parametrize("io_encoding", ["cp1252", "utf-8"])
def test_inspection_output_encoding(agents, providers, offline_cli, io_encoding):
    (agents / "reviewer.toml").write_text(
        DEFINITION.format(description="Review café 日本\u202e\u200b\U000e0001").replace(
            'file = "missing.md"', 'file = "指示.md"'
        ),
        encoding="utf-8",
    )
    language = r"\u65e5\u672c" if io_encoding == "cp1252" else "日本"
    description = f"Review café {language}" + r"\u202e\u200b\U000e0001"
    prompt = {"cp1252": r"\u6307\u793a.md", "utf-8": "指示.md"}[io_encoding]
    result = offline_cli("agent", "get", "reviewer", io_encoding=io_encoding)
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert result.stdout == (
        "name\treviewer\n"
        f"description\t{description}\n"
        "llm.provider\toffline\n"
        "llm.model\tunused\n"
        "llm.thinking_level\tmedium\n"
        f"system_prompt.file\t{prompt}\n"
        "tools.enabled\tread, grep, find\n"
        "permissions.mode\tprompt\n"
    )
    assert len(result.stdout.splitlines()) == 8

    listing = offline_cli("agent", "list", io_encoding=io_encoding)
    assert listing.returncode == 0, listing.stderr
    assert listing.stderr == ""
    assert listing.stdout == f"coder\tWrite code\nreviewer\t{description}\n"

    for args in [("list",), ("get", "reviewer")]:
        result = offline_cli("agent", *args, "--json", io_encoding=io_encoding)
        assert result.returncode == 0, result.stderr
        assert result.stderr == ""
        payload = json.loads(result.stdout)
        if args == ("list",):
            payload = payload[1]
        else:
            assert payload["system_prompt"]["file"] == "指示.md"
        assert payload["description"] == "Review café 日本\u202e\u200b\U000e0001"


@pytest.mark.parametrize("flags", [[], ["--json"]])
def test_get_connection_diagnostic_escapes_once(agents, offline_cli, flags):
    (agents / "reviewer.toml").write_text(
        DEFINITION.format(description="SECRET_MARKER").replace("offline", r"work\u202e\u200b"),
        encoding="utf-8",
    )
    result = offline_cli("agent", "get", "reviewer", *flags, io_encoding="utf-8")
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == (
        r"Invalid provider connection: provider connection 'work\u202e\u200b': "
        "unknown provider connection\n"
    )


def test_get_empty_tools(agents, providers, run_cli):
    definition = DEFINITION.replace('enabled = ["read", "grep", "find"]', "enabled = []")
    (agents / "reviewer.toml").write_text(definition.format(description="Review changes"))
    text = run_cli("agent", "get", "reviewer")
    assert text.endswith("tools.enabled\t\npermissions.mode\tprompt\n")
    payload = json.loads(run_cli("agent", "get", "reviewer", "--json"))
    assert payload["tools"] == {"enabled": []}


def test_get_matches_list_and_preserves_connection(agents, providers, run_cli):
    (providers / "work.toml").write_text(OAUTH)
    (agents / "coder.toml").write_text(
        DEFINITION.format(description="Write code").replace("offline", "work")
    )
    assert run_cli("agent", "list") == "coder\tWrite code\nreviewer\tReview changes\n"
    summaries = json.loads(run_cli("agent", "list", "--json"))
    assert len(summaries) == 2
    for summary in summaries:
        name = summary["name"]
        assert json.loads(run_cli("agent", "get", name, "--json")) == {
            **summary,
            "llm": {
                "provider": {"coder": "work", "reviewer": "offline"}[name],
                "model": "unused",
                "thinking_level": "medium",
            },
            "system_prompt": {"file": "missing.md"},
            "tools": {"enabled": ["read", "grep", "find"]},
            "permissions": {"mode": "prompt"},
        }


@pytest.mark.parametrize("root", [".kon", ".config/kon"])
def test_get_ignores_local_files(agents, providers, run_cli, monkeypatch, root):
    monkeypatch.setenv("XDG_CONFIG_HOME", ".config")
    local = Path(root)
    (local / "agents").mkdir(parents=True)
    (local / "providers").mkdir()
    for name in ("reviewer", "only"):
        (local / f"agents/{name}.toml").write_text(DEFINITION.format(description="Local"))
    (local / "providers/offline.toml").write_text(OAUTH)
    assert "Review changes" in run_cli("agent", "get", "reviewer")
    assert "Unknown agent: only" in run_cli("agent", "get", "only", status=1)
    (providers / "offline.toml").unlink()
    error = run_cli("agent", "get", "reviewer", status=1)
    expected = (
        "Invalid provider connection: provider connection 'offline': unknown provider connection\n"
    )
    assert error == expected


@pytest.mark.parametrize("flags", [[], ["--json"]])
@pytest.mark.parametrize("connection", [API_KEY, OAUTH])
def test_get_offline(agents, providers, offline_cli, flags, connection):
    (providers / "offline.toml").write_text(connection)
    config = agents.parent / "config.toml"
    config.write_text('[llm]\ndefault_model = "legacy"\n')
    (agents.parent / "missing.md").write_text("SECRET_MARKER")
    before = {p: p.read_bytes() for p in Path.home().rglob("*") if p.is_file()}
    result = offline_cli("agent", "get", "reviewer", *flags)
    assert result.returncode == 0, result.stderr
    assert not result.stderr
    assert "Review changes" in result.stdout
    for value in (
        "SECRET_MARKER",
        "example.invalid",
        "auth",
        "api_key",
        "azure-ai-foundry",
        "openai-codex",
    ):
        assert value not in result.stdout
    assert {p: p.read_bytes() for p in Path.home().rglob("*") if p.is_file()} == before
    assert not Path(".kon").exists()


@pytest.mark.parametrize("flags", [[], ["--json"]])
@pytest.mark.parametrize(
    ("name", "definition", "connection", "expected"),
    [
        ("../SECRET_MARKER", DEFINITION, OAUTH, "Invalid agent name"),
        ("missing", DEFINITION, OAUTH, "Unknown agent: missing"),
        (
            "reviewer",
            DEFINITION.replace("medium", "SECRET_MARKER"),
            OAUTH,
            "Invalid agent definition",
        ),
        (
            "reviewer",
            DEFINITION.replace('file = "missing.md"', 'text = "SECRET_MARKER"'),
            OAUTH,
            "Invalid agent definition",
        ),
        (
            "reviewer",
            DEFINITION.replace("offline", "absent"),
            OAUTH,
            "provider connection 'absent': unknown provider connection",
        ),
        (
            "reviewer",
            DEFINITION,
            API_KEY.replace("https://example.invalid", "https://SECRET_MARKER@example.invalid"),
            "base_url",
        ),
        (
            "reviewer",
            DEFINITION,
            API_KEY.replace('key = "SECRET_MARKER"', 'key = "SECRET_MARKER.invalid"'),
            "auth.key",
        ),
        ("reviewer", DEFINITION, 'type = "SECRET_MARKER"\n', "supported provider"),
    ],
)
def test_get_failure(
    agents, providers, offline_cli, flags, name, definition, connection, expected
):
    (agents / "reviewer.toml").write_text(definition.format(description="Review changes"))
    (providers / "offline.toml").write_text(connection)
    result = offline_cli("agent", "get", name, *flags)
    assert result.returncode == 1
    assert not result.stdout
    assert expected in result.stderr
    assert "SECRET_MARKER" not in result.stderr
    assert "Traceback" not in result.stderr
