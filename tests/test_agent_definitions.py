import os
import sys
from pathlib import Path

import pytest

from kon.agent_definitions import (
    AgentDefinitionError,
    AgentDefinitionLookupError,
    InvalidAgentNameError,
    UnknownAgentError,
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
provider = "Azure-Work"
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
    with pytest.raises(UnknownAgentError):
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
            "provider": "Azure-Work",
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


@pytest.mark.parametrize("xdg_config_home", [None, "", "absolute"])
def test_unset_empty_and_absolute_agents_roots(tmp_path, monkeypatch, xdg_config_home):
    home = tmp_path / "home"
    absolute_base = tmp_path / "settings"
    monkeypatch.setattr(Path, "home", lambda: home)
    if xdg_config_home is None:
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
        agents = home / ".config" / "kon" / "agents"
    elif xdg_config_home == "":
        monkeypatch.setenv("XDG_CONFIG_HOME", "")
        agents = home / ".config" / "kon" / "agents"
    else:
        monkeypatch.setenv("XDG_CONFIG_HOME", str(absolute_base))
        agents = absolute_base / "kon" / "agents"

    assert list_agent_definitions() == []
    with pytest.raises(UnknownAgentError) as error:
        load_agent_definition("coder")
    assert error.value.path == agents / "coder.toml"
    assert not agents.parent.exists()

    agents.mkdir(parents=True)
    (agents / "coder.toml").write_text(CODER)
    assert [agent.name for agent in list_agent_definitions()] == ["coder"]
    assert load_agent_definition("coder").name == "coder"


def test_relative_xdg_config_home_uses_home_root(tmp_path, monkeypatch):
    home = tmp_path / "home"
    cwd = tmp_path / "project"
    home_agents = home / ".config" / "kon" / "agents"
    cwd_agents = cwd / ".config" / "kon" / "agents"
    home_agents.mkdir(parents=True)
    cwd_agents.mkdir(parents=True)
    (home_agents / "reviewer.toml").write_text(REVIEWER)
    (home_agents / "coder.toml").write_text(CODER)
    (cwd_agents / "coder.toml").write_text(REVIEWER)
    (cwd_agents / "only.toml").write_text(CODER)

    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("XDG_CONFIG_HOME", ".config")
    monkeypatch.chdir(cwd)

    assert [agent.name for agent in list_agent_definitions()] == ["coder", "reviewer"]
    assert load_agent_definition("coder").description.startswith("Implement")
    with pytest.raises(UnknownAgentError) as error:
        load_agent_definition("only")
    assert error.value.path == home_agents / "only.toml"


def test_rename_and_legacy_config(agents):
    agents.mkdir(parents=True)
    legacy = agents.parent / "config.toml"
    original = b'[llm]\ndefault_model = "legacy"\n'
    legacy.write_bytes(original)
    path = agents / "coder.toml"
    path.write_text(CODER)
    assert load_agent_definition("coder").name == "coder"
    path.rename(agents / "builder.toml")
    assert load_agent_definition("builder").name == "builder"
    with pytest.raises(UnknownAgentError) as error:
        load_agent_definition("coder")
    assert error.value.name == "coder"
    assert error.value.path == agents / "coder.toml"
    assert [a.name for a in list_agent_definitions()] == ["builder"]
    assert legacy.read_bytes() == original
    assert set(agents.parent.iterdir()) == {agents, legacy}
    assert (agents / "builder.toml").read_text() == CODER


def test_explicit_empty_tools_and_auto(agents):
    agents.mkdir(parents=True)
    data = REVIEWER.replace('["read", "grep", "find"]', "[]").replace('"prompt"', '"auto"')
    (agents / "quiet.toml").write_text(data)
    agent = load_agent_definition("quiet")
    assert agent.tools.enabled == []
    assert agent.permissions.mode == "auto"


def test_provider_name_outside_agent_grammar(agents):
    agents.mkdir(parents=True)
    data = REVIEWER.replace('"Azure-Work"', '"Azure.Work+2"')
    (agents / "reviewer.toml").write_text(data)
    agent = load_agent_definition("reviewer")
    assert agent.llm.provider == "Azure.Work+2"


def test_prompt_reference_preserved_verbatim(agents):
    agents.mkdir(parents=True)
    data = REVIEWER.replace('"prompts/reviewer.md"', '"prompts/Weird NAME.txt"')
    (agents / "reviewer.toml").write_text(data)
    assert load_agent_definition("reviewer").system_prompt.file == "prompts/Weird NAME.txt"


def test_error_hierarchy():
    assert issubclass(InvalidAgentNameError, AgentDefinitionLookupError)
    assert issubclass(UnknownAgentError, AgentDefinitionLookupError)
    assert issubclass(AgentDefinitionError, AgentDefinitionLookupError)


@pytest.mark.parametrize(
    "name",
    [
        "",
        ".",
        "..",
        "../outside",
        "sub/agent",
        r"..\outside",
        "C:x",
        "/absolute",
        "a\0b",
        "Coder",
        "has space",
        "déjà",
        "-lead",
        "_lead",
        "a.b",
    ],
)
def test_invalid_name_before_filesystem_access(name, monkeypatch):
    def fail():
        raise AssertionError("filesystem access before name validation")

    monkeypatch.setattr("kon.agent_definitions.get_config_dir", fail)
    with pytest.raises(InvalidAgentNameError) as error:
        load_agent_definition(name)
    assert error.value.name == name
    assert not hasattr(error.value, "path")
    assert repr(name) in str(error.value)


def test_exact_filename_spelling(agents):
    agents.mkdir(parents=True)
    (agents / "Coder.toml").write_text(CODER)
    with pytest.raises(UnknownAgentError) as error:
        load_agent_definition("coder")
    assert error.value.name == "coder"
    assert error.value.path == agents / "coder.toml"
    with pytest.raises(AgentDefinitionError) as listed:
        list_agent_definitions()
    assert listed.value.path == agents / "Coder.toml"
    assert listed.value.field is None


def test_missing_agents_dir(agents):
    assert list_agent_definitions() == []
    with pytest.raises(UnknownAgentError) as error:
        load_agent_definition("coder")
    assert error.value.path == agents / "coder.toml"
    assert not agents.parent.exists()


def test_external_symlink_followed(agents):
    agents.mkdir(parents=True)
    outside = agents.parent / "outside.toml"
    outside.write_text(REVIEWER)
    (agents / "reviewer.toml").symlink_to(outside)
    reviewer = load_agent_definition("reviewer")
    assert reviewer.name == "reviewer"
    assert reviewer.llm.provider == "Azure-Work"
    assert list_agent_definitions() == [reviewer]


def test_dangling_symlink_named_lookup(agents):
    agents.mkdir(parents=True)
    (agents / "reviewer.toml").symlink_to(agents.parent / "missing.toml")
    with pytest.raises(AgentDefinitionError) as error:
        load_agent_definition("reviewer")
    assert error.value.path == agents / "reviewer.toml"
    assert error.value.field is None
    assert "dangling" in str(error.value)


def test_dangling_symlink_broken_sibling(agents):
    agents.mkdir(parents=True)
    (agents / "coder.toml").write_text(CODER)
    broken = agents / "reviewer.toml"
    broken.symlink_to(agents.parent / "missing.toml")
    with pytest.raises(AgentDefinitionError) as error:
        list_agent_definitions()
    assert error.value.path == broken
    assert error.value.field is None
    assert "dangling" in str(error.value)
    assert load_agent_definition("coder").name == "coder"


def test_dangling_agents_symlink(agents):
    agents.parent.mkdir(parents=True)
    agents.symlink_to(agents.parent / "missing")
    for operation in (list_agent_definitions, lambda: load_agent_definition("coder")):
        with pytest.raises(AgentDefinitionError) as error:
            operation()
        assert error.value.path == agents
        assert error.value.field is None
        assert "dangling" in str(error.value)


@pytest.mark.parametrize("stem", ["Coder", "bad stem", "déjà", "-lead", "a.b"])
def test_invalid_discovered_stem(agents, stem):
    agents.mkdir(parents=True)
    (agents / f"{stem}.toml").write_text(CODER)
    with pytest.raises(AgentDefinitionError) as error:
        list_agent_definitions()
    assert error.value.path == agents / f"{stem}.toml"
    assert error.value.field is None


def test_hidden_and_non_toml_entries_skipped(agents):
    agents.mkdir(parents=True)
    (agents / ".hidden.toml").write_text("[broken")
    (agents / ".bad stem.toml").write_text("[broken")
    (agents / "notes.txt").write_text("[broken")
    (agents / "upper.TOML").write_text("[broken")
    (agents / "coder.toml").write_text(CODER)
    assert [a.name for a in list_agent_definitions()] == ["coder"]
    with pytest.raises(UnknownAgentError):
        load_agent_definition("hidden")


def test_first_failure_in_sorted_order(agents):
    agents.mkdir(parents=True)
    (agents / "z.toml").write_text("[broken")
    (agents / "a.toml").write_text("[broken")
    with pytest.raises(AgentDefinitionError) as error:
        list_agent_definitions()
    assert error.value.path == agents / "a.toml"


def test_agents_path_is_file(agents):
    agents.parent.mkdir(parents=True)
    agents.write_text("not a directory")
    for operation in (list_agent_definitions, lambda: load_agent_definition("coder")):
        with pytest.raises(AgentDefinitionError) as error:
            operation()
        assert error.value.path == agents
        assert error.value.field is None


def test_unreadable_agents_dir(agents):
    if not hasattr(os, "geteuid") or os.geteuid() == 0:
        pytest.skip("permission checks require POSIX and non-root")
    agents.mkdir(parents=True)
    agents.chmod(0o000)
    try:
        for operation in (list_agent_definitions, lambda: load_agent_definition("coder")):
            with pytest.raises(AgentDefinitionError) as error:
                operation()
            assert error.value.path == agents
            assert error.value.field is None
    finally:
        agents.chmod(0o755)


def test_unreadable_file(agents):
    if not hasattr(os, "geteuid") or os.geteuid() == 0:
        pytest.skip("permission checks require POSIX and non-root")
    agents.mkdir(parents=True)
    (agents / "coder.toml").write_text(CODER)
    locked = agents / "locked.toml"
    locked.write_text(CODER)
    locked.chmod(0o000)
    try:
        with pytest.raises(AgentDefinitionError) as error:
            list_agent_definitions()
        assert error.value.path == locked
        assert error.value.field is None
        assert load_agent_definition("coder").name == "coder"
        with pytest.raises(AgentDefinitionError) as named:
            load_agent_definition("locked")
        assert named.value.path == locked
    finally:
        locked.chmod(0o644)


def test_fifo_rejected_before_open(agents, monkeypatch):
    if not hasattr(os, "mkfifo"):
        pytest.skip("os.mkfifo unavailable")
    agents.mkdir(parents=True)
    fifo = agents / "pipe.toml"
    os.mkfifo(fifo)
    opened = []

    def tracking_open(self, *args, **kwargs):
        opened.append(self)
        raise AssertionError("agent definition opened before regular-file check")

    monkeypatch.setattr(Path, "open", tracking_open)
    with pytest.raises(AgentDefinitionError, match="not a regular file"):
        load_agent_definition("pipe")
    assert opened == []
    with pytest.raises(AgentDefinitionError, match="not a regular file"):
        list_agent_definitions()
    assert opened == []


def test_directory_entry_rejected(agents):
    agents.mkdir(parents=True)
    broken = agents / "broken.toml"
    broken.mkdir()
    with pytest.raises(AgentDefinitionError, match="not a regular file") as listed:
        list_agent_definitions()
    assert listed.value.path == broken
    with pytest.raises(AgentDefinitionError, match="not a regular file") as named:
        load_agent_definition("broken")
    assert named.value.path == broken


def test_malformed_toml_and_utf8(agents):
    agents.mkdir(parents=True)
    (agents / "broken.toml").write_text("[broken")
    with pytest.raises(AgentDefinitionError) as error:
        load_agent_definition("broken")
    assert error.value.path == agents / "broken.toml"
    assert error.value.field is None
    (agents / "utf8.toml").write_bytes(b"description = \xff\xfe\n")
    with pytest.raises(AgentDefinitionError) as utf8_error:
        load_agent_definition("utf8")
    assert utf8_error.value.path == agents / "utf8.toml"
    assert utf8_error.value.field is None


def test_deeply_nested_toml_broken_sibling(agents):
    # tomllib raises RecursionError, not TOMLDecodeError, on deeply nested arrays.
    agents.mkdir(parents=True)
    (agents / "coder.toml").write_text(CODER)
    broken = agents / "reviewer.toml"
    broken.write_text("a=" + "[" * 100_000 + "]" * 100_000)
    with pytest.raises(AgentDefinitionError) as error:
        list_agent_definitions()
    assert error.value.path == broken
    assert error.value.field is None
    assert "invalid TOML" in str(error.value)
    assert load_agent_definition("coder").name == "coder"


def test_oversized_integer_toml(agents):
    # Pin the interpreter limit so the regression reproduces even when the
    # environment raises or disables the default integer-string limit.
    previous_limit = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(4_300)
    try:
        agents.mkdir(parents=True)
        broken = agents / "reviewer.toml"
        broken.write_text(f"value = {'9' * 5_000}\n")
        with pytest.raises(AgentDefinitionError) as error:
            load_agent_definition("reviewer")
        assert error.value.path == broken
        assert error.value.field is None
        assert "invalid TOML" in str(error.value)
    finally:
        sys.set_int_max_str_digits(previous_limit)


def test_missing_section_reports_section(agents):
    agents.mkdir(parents=True)
    (agents / "broken.toml").write_text('description = "x"\n')
    with pytest.raises(AgentDefinitionError) as error:
        load_agent_definition("broken")
    assert error.value.field == "llm"


@pytest.mark.parametrize(
    ("injection", "field"),
    [('name = "x"', "name"), ('prompt = "inline"', "prompt"), ('name = "reviewer"', "name")],
)
def test_unknown_root_keys(agents, injection, field):
    agents.mkdir(parents=True)
    (agents / "reviewer.toml").write_text(f"{injection}\n{REVIEWER}")
    with pytest.raises(AgentDefinitionError) as error:
        load_agent_definition("reviewer")
    assert error.value.field == field
    assert error.value.path == agents / "reviewer.toml"


@pytest.mark.parametrize(
    ("table", "injection", "field"),
    [
        ("[llm]", 'unknown = "x"', "llm.unknown"),
        ("[system_prompt]", 'content = "inline"', "system_prompt.content"),
        ("[tools]", 'extra = "x"', "tools.extra"),
        ("[permissions]", "unknown = true", "permissions.unknown"),
    ],
)
def test_unknown_table_keys(agents, table, injection, field):
    agents.mkdir(parents=True)
    (agents / "reviewer.toml").write_text(REVIEWER.replace(table, f"{table}\n{injection}"))
    with pytest.raises(AgentDefinitionError) as error:
        load_agent_definition("reviewer")
    assert error.value.field == field


def _mutate(field, value):
    if field == "TOML" or field == "UTF8":
        return value
    if field == "system_prompt.content":
        return REVIEWER.replace("[system_prompt]", f"[system_prompt]\ncontent = {value}")
    if field == "name":
        return f"{field} = {value}\n" + REVIEWER
    key = field.split(".")[-1]
    line = next(line for line in REVIEWER.splitlines() if line.startswith(key + " ="))
    return REVIEWER.replace(line, "" if value is None else f"{key} = {value}")


@pytest.mark.parametrize(
    ("field", "value", "expected_field"),
    [
        ("description", None, "description"),
        ("llm.provider", None, "llm.provider"),
        ("llm.model", None, "llm.model"),
        ("llm.thinking_level", None, "llm.thinking_level"),
        ("system_prompt.file", None, "system_prompt.file"),
        ("tools.enabled", None, "tools.enabled"),
        ("permissions.mode", None, "permissions.mode"),
        ("description", '""', "description"),
        ("llm.provider", '"  "', "llm.provider"),
        ("llm.provider", "42", "llm.provider"),
        ("llm.model", "42", "llm.model"),
        ("llm.thinking_level", '"invalid"', "llm.thinking_level"),
        ("llm.thinking_level", "42", "llm.thinking_level"),
        ("system_prompt.file", '""', "system_prompt.file"),
        ("system_prompt.file", "42", "system_prompt.file"),
        ("tools.enabled", '"read"', "tools.enabled"),
        ("tools.enabled", '["read", 3]', "tools.enabled.1"),
        ("tools.enabled", '[""]', "tools.enabled.0"),
        ("tools.enabled", '["read", "read"]', "tools.enabled"),
        ("permissions.mode", '"invalid"', "permissions.mode"),
        ("permissions.mode", "42", "permissions.mode"),
        ("system_prompt.content", '"inline"', "system_prompt.content"),
        ("name", '"coder"', "name"),
        ("TOML", "[broken", None),
        ("UTF8", b"description = \xff\n", None),
    ],
)
def test_invalid_sibling_fails_only_requested_scope(agents, field, value, expected_field):
    agents.mkdir(parents=True)
    (agents / "coder.toml").write_text(CODER)
    broken = agents / "reviewer.toml"
    data = _mutate(field, value)
    if isinstance(data, bytes):
        broken.write_bytes(data)
    else:
        broken.write_text(data)
    with pytest.raises(AgentDefinitionError) as error:
        list_agent_definitions()
    assert error.value.path == broken
    assert error.value.field == expected_field
    with pytest.raises(AgentDefinitionError) as named:
        load_agent_definition("reviewer")
    assert str(named.value) == str(error.value)
    assert load_agent_definition("coder").name == "coder"
    assert broken.read_bytes() == (data if isinstance(data, bytes) else data.encode())
