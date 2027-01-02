import json
import subprocess
import sys
from pathlib import Path

import pytest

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
        out, err = capsys.readouterr()
        if status:
            assert not out
            assert err
            return err
        assert not err
        return out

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


@pytest.mark.parametrize("flags", [[], ["--json"]])
@pytest.mark.parametrize("content", ["[broken", DEFINITION.replace("medium", "SECRET_MARKER")])
def test_invalid_sibling(agents, run_cli, flags, content):
    (agents / "reviewer.toml").write_text(content)
    error = run_cli("agent", "list", *flags, status=1)
    assert "reviewer.toml" in error
    assert "SECRET_MARKER" not in error


def test_empty_list(run_cli):
    directory = Path.home() / ".config/kon/agents"
    assert run_cli("agent", "list", "--json") == "[]\n"
    assert not directory.exists()
    directory.mkdir(parents=True)
    assert run_cli("agent", "list", "--json") == "[]\n"


@pytest.mark.parametrize(
    "args",
    [
        ["--insecure-skip-verify", "agent", "list"],
        ["-c", "agent", "list"],
        ["--api-key", "SECRET_MARKER", "agent", "list"],
        ["agent", "list", "--api-key", "SECRET_MARKER"],
        ["agent", "--api-key=SECRET_MARKER", "list"],
        ["agent", "list", "--js"],
    ],
)
def test_mixed_arguments(run_cli, monkeypatch, args):
    monkeypatch.setattr("kon.get_config", lambda: pytest.fail("runtime config accessed"))
    assert "SECRET_MARKER" not in run_cli(*args, status=2)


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
    if module.startswith("kon.") and (
        name in {"get_config", "resolve_api_key", "get_env_api_key", "stream",
                 "resolve_auto_register", "set_auto_register", "run_headless", "run_tui"}
        or (module.startswith("kon.llm.oauth")
            and name.startswith(("load_", "get_valid_", "refresh_")))
        or module in {"kon.session", "kon.runtime"} and name == "__init__"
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
    assert [entry["name"] for entry in json.loads(result.stdout)] == ["coder", "reviewer"]
    assert config.read_bytes() == legacy
    assert set(config.parent.iterdir()) == {config, agents}
