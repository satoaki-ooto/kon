import re
from datetime import datetime

from kon import Config, reset_config, set_config
from kon.context import Context
from kon.loop import build_system_prompt
from kon.tools import all_tools

_GIT_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
)


def test_system_prompt_includes_guidelines():
    set_config(Config({}))
    try:
        prompt = build_system_prompt("/tmp", Context("/tmp"), tools=all_tools)
    finally:
        reset_config()

    assert "Use grep to search file contents" in prompt
    assert "Use find to search for files by name/glob" in prompt
    assert "Use read to view files" in prompt
    assert "Use edit for precise changes" in prompt
    assert "Use write only for new files or complete rewrites" in prompt
    assert "Use bash for terminal operations" in prompt
    assert "Use web_search/web_fetch instead of curl/wget" in prompt
    assert "Kon session logs are JSONL files in ~/.config/kon/sessions" in prompt
    assert prompt.count("# Tool usage") == 1
    tool_usage = prompt.split("# Tool usage", 1)[1]
    assert "  - Use read" not in tool_usage
    assert "- Use read to view files" in tool_usage


def test_system_prompt_includes_cwd():
    prompt = build_system_prompt("/test/dir", Context("/test/dir"))
    assert "/test/dir" in prompt


def test_system_prompt_env_block_uses_day_precision_date():
    prompt = build_system_prompt("/test/dir", Context("/test/dir"))

    assert re.search(r"^Current date: \w+, \d{4}-\d{2}-\d{2}$", prompt, re.MULTILINE)
    assert "Current date and time" not in prompt
    assert "Current working directory: /test/dir" in prompt


def test_system_prompt_is_stable_within_a_day(monkeypatch):
    class _ControlledDateTime:
        current = datetime(2026, 3, 4, 10, 30)

        @classmethod
        def now(cls):
            return cls.current

    monkeypatch.setattr("kon.loop.datetime", _ControlledDateTime)

    first = build_system_prompt("/test/dir", Context("/test/dir"))
    _ControlledDateTime.current = datetime(2026, 3, 4, 10, 45)
    second = build_system_prompt("/test/dir", Context("/test/dir"))
    assert first == second

    _ControlledDateTime.current = datetime(2026, 3, 5, 10, 30)
    third = build_system_prompt("/test/dir", Context("/test/dir"))
    assert third != first


def test_system_prompt_excludes_git_context_by_default(monkeypatch):
    for name in _GIT_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    set_config(Config({}))
    try:
        prompt = build_system_prompt("/tmp", Context("/tmp"))
    finally:
        reset_config()

    assert "<git-status>" not in prompt


def test_system_prompt_includes_git_context_when_enabled(tmp_path, monkeypatch):
    for name in _GIT_ENV_VARS:
        monkeypatch.delenv(name, raising=False)

    repo = tmp_path / "repo"
    repo.mkdir()

    set_config(Config({"llm": {"system_prompt": {"git_context": True}}}))
    try:
        prompt = build_system_prompt(str(repo), Context(str(repo)))
    finally:
        reset_config()

    # Non-git directory should still omit the section
    assert "<git-status>" not in prompt
