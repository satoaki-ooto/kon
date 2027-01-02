from pathlib import Path

import pytest

from kon.agent_definitions import (
    AgentDefinitionError,
    list_agent_definitions,
    load_agent_definition,
)

CODER = """\
description = "Implement the planned changes and verify them with tests."

[llm]
provider = "codex"
model = "gpt-5.6-sol"
thinking_level = "high"

[system_prompt]
file = "prompts/coder.md"

[tools]
enabled = ["read", "edit", "write", "bash", "grep", "find"]

[permissions]
mode = "prompt"
"""

REVIEWER = """\
description = "Review the diff and report bugs and regressions with supporting evidence."

[llm]
provider = "azure-work"
model = "review-deployment"
thinking_level = "medium"

[system_prompt]
file = "prompts/reviewer.md"

[tools]
enabled = ["read", "grep", "find"]

[permissions]
mode = "prompt"
"""


@pytest.fixture(params=["xdg", "home"])
def agents(request, monkeypatch, tmp_path):
    if request.param == "xdg":
        base = tmp_path / "settings"
        monkeypatch.setenv("XDG_CONFIG_HOME", str(base))
    else:
        base = Path.home() / ".config"
    return base / "kon" / "agents"


def test_user_definitions_only(agents, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    local = tmp_path / ".kon" / "agents"
    local.mkdir(parents=True)
    (local / "coder.toml").write_text(REVIEWER)
    (local / "other.toml").write_text(CODER)
    assert list_agent_definitions() == []
    with pytest.raises(AgentDefinitionError, match="unknown agent 'other'"):
        load_agent_definition("other")
    assert not agents.parent.exists()

    agents.mkdir(parents=True)
    assert list_agent_definitions() == []
    (agents / "reviewer.toml").write_text(REVIEWER)
    (agents / "coder.toml").write_text(CODER)
    coder, reviewer = list_agent_definitions()
    assert coder.model_dump() == {
        "name": "coder",
        "description": "Implement the planned changes and verify them with tests.",
        "llm": {"provider": "codex", "model": "gpt-5.6-sol", "thinking_level": "high"},
        "system_prompt": {"file": "prompts/coder.md"},
        "tools": {"enabled": ["read", "edit", "write", "bash", "grep", "find"]},
        "permissions": {"mode": "prompt"},
    }
    assert reviewer.model_dump() == {
        "name": "reviewer",
        "description": "Review the diff and report bugs and regressions with supporting evidence.",
        "llm": {
            "provider": "azure-work",
            "model": "review-deployment",
            "thinking_level": "medium",
        },
        "system_prompt": {"file": "prompts/reviewer.md"},
        "tools": {"enabled": ["read", "grep", "find"]},
        "permissions": {"mode": "prompt"},
    }
    (local / "coder.toml").write_text("invalid")
    assert load_agent_definition("coder") == coder
    assert load_agent_definition("reviewer") == reviewer
    assert list_agent_definitions() == [coder, reviewer]
    assert list(agents.parent.iterdir()) == [agents]


def test_rename_and_legacy_config(agents):
    agents.mkdir(parents=True)
    legacy = agents.parent / "config.toml"
    original = b'[llm]\ndefault_model = "legacy"\n'
    legacy.write_bytes(original)
    path = agents / "coder.toml"
    path.write_text(CODER)
    assert load_agent_definition("coder").name == "coder"
    path.rename(agents / "new.role.toml")
    with pytest.raises(AgentDefinitionError, match="unknown agent 'coder'"):
        load_agent_definition("coder")
    assert [a.name for a in list_agent_definitions()] == ["new.role"]
    assert legacy.read_bytes() == original
    assert set(agents.parent.iterdir()) == {agents, legacy}
    assert (agents / "new.role.toml").read_text() == CODER


def test_explicit_empty_tools_and_auto(agents):
    agents.mkdir(parents=True)
    data = REVIEWER.replace('["read", "grep", "find"]', "[]").replace('"prompt"', '"auto"')
    (agents / "quiet.toml").write_text(data)
    agent = load_agent_definition("quiet")
    assert agent.tools.enabled == []
    assert agent.permissions.mode == "auto"


@pytest.mark.parametrize(
    "name", ["", ".", "..", "../outside", "sub/agent", r"..\outside", "C:x", "/absolute", "a\0b"]
)
def test_invalid_name(name):
    with pytest.raises(AgentDefinitionError, match="Invalid agent name"):
        load_agent_definition(name)


def test_external_symlink(agents):
    agents.mkdir(parents=True)
    outside = agents.parent / "outside.toml"
    outside.write_text(CODER)
    (agents / "link.toml").symlink_to(outside)
    with pytest.raises(AgentDefinitionError, match=r"link\.toml"):
        load_agent_definition("link")
    with pytest.raises(AgentDefinitionError, match=r"link\.toml"):
        list_agent_definitions()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("description", None),
        ("llm.provider", None),
        ("llm.model", None),
        ("llm.thinking_level", None),
        ("system_prompt.file", None),
        ("tools.enabled", None),
        ("permissions.mode", None),
        ("description", '""'),
        ("llm.provider", '"  "'),
        ("llm.model", "42"),
        ("llm.thinking_level", '"invalid"'),
        ("system_prompt.file", '"Inline instructions"'),
        ("tools.enabled", '"read"'),
        ("tools.enabled", '["read", 3]'),
        ("tools.enabled", '[""]'),
        ("permissions.mode", '"invalid"'),
        ("system_prompt.content", '"inline"'),
        ("name", '"coder"'),
        ("TOML", "[broken"),
    ],
)
def test_invalid_sibling_fails_only_requested_scope(tmp_path, monkeypatch, field, value):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    agents = tmp_path / "kon" / "agents"
    agents.mkdir(parents=True)
    (agents / "coder.toml").write_text(CODER)
    broken = agents / "reviewer.toml"
    if field == "TOML":
        data = value
    elif field == "system_prompt.content":
        data = REVIEWER.replace("[system_prompt]", f"[system_prompt]\ncontent = {value}")
    elif field == "name":
        data = f"{field} = {value}\n" + REVIEWER
    else:
        key = field.split(".")[-1]
        line = next(line for line in REVIEWER.splitlines() if line.startswith(key + " ="))
        data = REVIEWER.replace(line, "" if value is None else f"{key} = {value}")
    broken.write_text(data)
    with pytest.raises(AgentDefinitionError) as error:
        list_agent_definitions()
    assert str(broken) in str(error.value)
    assert field in str(error.value)
    with pytest.raises(AgentDefinitionError) as named:
        load_agent_definition("reviewer")
    assert str(named.value) == str(error.value)
    assert load_agent_definition("coder").name == "coder"
    assert broken.read_text() == data
