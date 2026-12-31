import os
import subprocess

from kon import Config, reset_config, set_config
from kon.context import Context
from kon.loop import build_system_prompt

_GIT_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
)


def _run(cmd: list[str], cwd: str) -> None:
    env = os.environ.copy()
    for name in _GIT_ENV_VARS:
        env.pop(name, None)
    subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True, env=env)


def _init_git_repo(repo) -> None:
    repo.mkdir()
    _run(["git", "init"], str(repo))
    _run(["git", "config", "user.email", "kon@example.com"], str(repo))
    _run(["git", "config", "user.name", "Kon"], str(repo))
    (repo / "a.txt").write_text("hello\n", encoding="utf-8")
    _run(["git", "add", "a.txt"], str(repo))
    _run(["git", "commit", "-m", "init"], str(repo))


def _build_prompt(repo) -> str:
    set_config(Config({"llm": {"system_prompt": {"git_context": True}}}))
    try:
        return build_system_prompt(str(repo), Context(str(repo)))
    finally:
        reset_config()


def test_system_prompt_git_context_for_git_repo(tmp_path, monkeypatch):
    for name in _GIT_ENV_VARS:
        monkeypatch.delenv(name, raising=False)

    repo = tmp_path / "repo"
    _init_git_repo(repo)

    prompt = _build_prompt(repo)

    assert "<git-status>" in prompt
    assert "Current branch:" in prompt
    assert "Recent commits:" in prompt


def test_system_prompt_places_git_context_after_env(tmp_path, monkeypatch):
    for name in _GIT_ENV_VARS:
        monkeypatch.delenv(name, raising=False)

    repo = tmp_path / "repo"
    _init_git_repo(repo)

    prompt = _build_prompt(repo)

    env_at = prompt.index("# Env")
    date_at = prompt.index("Current date:")
    cwd_at = prompt.index("Current working directory:")
    git_at = prompt.index("# Git Context")
    assert env_at < date_at < cwd_at < git_at
    assert prompt.endswith("</git-status>")
