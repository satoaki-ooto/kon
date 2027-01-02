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
enabled = ["read"]
[permissions]
mode = "prompt"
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


@pytest.mark.parametrize("flags", [[], ["--json"]])
def test_agents_path_is_file(run_cli, flags):
    agents_path = Path.home() / ".config/kon/agents"
    agents_path.parent.mkdir(parents=True)
    agents_path.write_text("not a directory")
    location = str(agents_path).replace("\\", "\\\\")
    error = run_cli("agent", "list", *flags, status=1)
    assert error == f"Invalid agent definition: {location}\n"
    assert "not a directory" not in error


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
    ],
)
def test_mixed_arguments(run_cli, monkeypatch, args):
    monkeypatch.setattr("kon.cli.build_parser", lambda: pytest.fail("startup parser invoked"))
    monkeypatch.setattr("kon.get_config", lambda: pytest.fail("runtime config accessed"))
    error = run_cli(*args, status=2)
    expected = (
        "usage: kon agent list [--json]"
        if args[0] == "agent"
        else ("Cannot combine startup options with agent list")
    )
    assert expected in error
    assert "SECRET_MARKER" not in error
    assert "--api-key" not in error


@pytest.fixture
def offline_cli():
    # Start guarding calls before importing kon, including functions imported by alias.
    script = """
import sys

def guard(frame, event, arg):
    if event != "call":
        return
    module = frame.f_globals.get("__name__") or ""
    name = frame.f_code.co_name
    prohibited = {
        "create_provider",
        "get_config",
        "get_env_api_key",
        "load_provider_connection",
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

    def run(*args):
        return subprocess.run(
            [sys.executable, "-c", script, *args],
            env={"HOME": str(Path.home())},
            capture_output=True,
            text=True,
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
