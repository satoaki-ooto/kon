"""System prompt lifecycle: one context load and prompt build per reset.

Issue #40 / OpenSpec ``40-prompt-prefix-cache``. ``/new``, ``/clear`` and
``/handoff`` reload project context once, build the system prompt once, and
apply the identical pair to the runtime context, the active agent and the
persisted session header. ``/resume`` restores the saved prompt verbatim.
"""

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

import kon.loop as loop_module
import kon.runtime as runtime_module
from kon import Config, reset_config, set_config
from kon.context import Context
from kon.core.types import AssistantMessage, StopReason, TextContent, UserMessage
from kon.llm.providers.mock import MockProvider
from kon.runtime import ConversationRuntime
from kon.session import CustomMessageEntry, Session
from kon.ui.app import Kon
from kon.ui.commands import CommandsMixin

_GIT_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
)


@pytest.fixture
def prompt_counters(monkeypatch):
    """Count ``Context.load`` and ``build_system_prompt`` invocations."""
    loads: list[str] = []
    builds: list[str] = []

    real_load = Context.load.__func__

    def _load_spy(cls, cwd: str) -> Context:
        loads.append(cwd)
        return real_load(cls, cwd)

    monkeypatch.setattr(Context, "load", classmethod(_load_spy))

    for module in (loop_module, runtime_module):
        real_build = module.build_system_prompt

        def _build_spy(cwd, context=None, tools=None, _real=real_build):
            builds.append(cwd)
            return _real(cwd, context=context, tools=tools)

        monkeypatch.setattr(module, "build_system_prompt", _build_spy)

    return loads, builds


def _git(repo: Path, *args: str) -> None:
    env = os.environ.copy()
    for name in _GIT_ENV_VARS:
        env.pop(name, None)
    subprocess.run(
        ["git", *args], cwd=str(repo), check=True, capture_output=True, text=True, env=env
    )


def _init_git_repo(repo: Path) -> None:
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "kon@example.com")
    _git(repo, "config", "user.name", "Kon")
    (repo / "a.txt").write_text("one\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-m", "first commit")


class _Chat:
    def __init__(self) -> None:
        self.infos: list[str] = []
        self.errors: list[str] = []
        self.statuses: list[str] = []
        self.loaded_resources: list[dict] = []

    def add_info_message(self, message: str, error: bool = False, warning: bool = False) -> None:
        (self.errors if error else self.infos).append(message)

    def show_status(self, message: str) -> None:
        self.statuses.append(message)

    def show_spinner_status(self, message: str) -> None:
        self.statuses.append(message)

    async def remove_all_children(self) -> None:
        return None

    def add_session_info(self, version: str) -> None:
        return None

    def add_loaded_resources(self, **kwargs) -> None:
        self.loaded_resources.append(kwargs)


class _InfoBar:
    def __init__(self) -> None:
        self.thinking_levels: list[str] = []

    def set_tokens(self, *args) -> None:
        return None

    def set_file_changes(self, changes) -> None:
        return None

    def set_thinking_level(self, level: str) -> None:
        self.thinking_levels.append(level)


class _StatusLine:
    def __init__(self) -> None:
        self.reset_calls = 0

    def reset(self) -> None:
        self.reset_calls += 1


class _Input:
    def __init__(self) -> None:
        self.inserted = ""
        self.commands: list = []

    def clear(self) -> None:
        return None

    def insert(self, text: str) -> None:
        self.inserted = text

    def focus(self) -> None:
        return None

    def set_commands(self, commands: list) -> None:
        self.commands = commands


class _LifecycleApp(CommandsMixin):
    """Command host wiring the real runtime to recording widget fakes."""

    VERSION = "test"
    _registered_slash_skills: Any = Kon._registered_slash_skills
    _sync_slash_commands: Any = Kon._sync_slash_commands

    def __init__(self, runtime: ConversationRuntime) -> None:
        self._cwd = runtime.cwd
        self._runtime = runtime
        self._is_running = False
        self.chat = _Chat()
        self.input_box = _Input()
        self.info_bar = _InfoBar()
        self.status = _StatusLine()
        self._widgets = {
            "#chat-log": self.chat,
            "#info-bar": self.info_bar,
            "#status-line": self.status,
            "#input-box": self.input_box,
        }
        self.worker = None
        self._sync_runtime_state()

    def query_one(self, selector: str, cls=None):
        return self._widgets[selector]

    def run_worker(self, coro, exclusive: bool = False):
        self.worker = coro
        return coro

    def _sync_runtime_state(self) -> None:
        runtime = self._runtime
        self._model = runtime.model
        self._model_provider = runtime.model_provider
        self._thinking_level = runtime.thinking_level
        self._provider = runtime.provider
        self._session = runtime.session
        self._agent = runtime.agent
        self._tools = runtime.tools
        self._api_key = runtime.api_key
        self._openai_compat_auth_mode = runtime.openai_compat_auth_mode
        self._anthropic_compat_auth_mode = runtime.anthropic_compat_auth_mode

    def _render_session_entries(self, session: Session) -> None:
        return None


def _make_runtime(workdir: Path, provider=None) -> ConversationRuntime:
    runtime = ConversationRuntime(
        cwd=str(workdir),
        model="mock-model",
        model_provider="mock",
        api_key=None,
        base_url=None,
        thinking_level="high",
        tools=[],
    )
    runtime.provider = provider or MockProvider()
    return runtime


def _assistant(text: str) -> AssistantMessage:
    return AssistantMessage(content=[TextContent(text=text)], stop_reason=StopReason.STOP)


def _persisted_prompt(session: Session) -> str | None:
    path = session.session_file
    assert path is not None
    session.ensure_persisted()
    return Session.load(path).system_prompt


def _assert_prompt_triplet(runtime: ConversationRuntime) -> None:
    """Runtime context, agent and persisted header all carry one prompt."""
    session = runtime.session
    agent = runtime.agent
    assert session is not None and agent is not None
    assert runtime.context is not None
    assert agent.context is runtime.context
    assert agent.system_prompt == session.system_prompt
    assert _persisted_prompt(session) == agent.system_prompt


def test_new_session_loads_context_and_builds_prompt_once(tmp_path, prompt_counters):
    loads, builds = prompt_counters
    runtime = _make_runtime(tmp_path)
    runtime.new_session()

    assert loads == [str(tmp_path)]
    assert builds == [str(tmp_path)]
    _assert_prompt_triplet(runtime)


def test_clear_reloads_changed_agents_md_once(tmp_path, prompt_counters):
    loads, builds = prompt_counters
    agents_md = tmp_path / "AGENTS.md"
    agents_md.write_text("RULE-ALPHA: always be kind\n", encoding="utf-8")

    runtime = _make_runtime(tmp_path)
    runtime.new_session()
    agent = runtime.agent
    assert agent is not None
    assert "RULE-ALPHA" in agent.system_prompt

    agents_md.write_text("RULE-BETA: new rule\n", encoding="utf-8")
    loads.clear()
    builds.clear()

    app = _LifecycleApp(runtime)
    app._clear_conversation()

    assert loads == [str(tmp_path)]
    assert builds == [str(tmp_path)]
    assert "RULE-BETA" in agent.system_prompt
    assert "RULE-ALPHA" not in agent.system_prompt
    _assert_prompt_triplet(runtime)


@pytest.mark.asyncio
async def test_new_command_reloads_changed_agents_md_once(tmp_path, prompt_counters):
    loads, builds = prompt_counters
    agents_md = tmp_path / "AGENTS.md"

    runtime = _make_runtime(tmp_path)
    runtime.new_session()
    agent = runtime.agent
    assert agent is not None
    assert "RULE-GAMMA" not in agent.system_prompt

    agents_md.write_text("RULE-GAMMA: fresh instructions\n", encoding="utf-8")
    loads.clear()
    builds.clear()

    app = _LifecycleApp(runtime)
    app._new_conversation()
    assert app.worker is not None
    await app.worker

    assert loads == [str(tmp_path)]
    assert builds == [str(tmp_path)]
    assert "RULE-GAMMA" in agent.system_prompt
    _assert_prompt_triplet(runtime)
    assert app.chat.loaded_resources


def test_git_state_change_reflected_on_clear(tmp_path, prompt_counters, monkeypatch):
    loads, builds = prompt_counters
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    for name in _GIT_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    set_config(Config({"llm": {"system_prompt": {"git_context": True}}}))
    try:
        runtime = _make_runtime(repo)
        runtime.new_session()
        agent = runtime.agent
        assert agent is not None
        first_prompt = agent.system_prompt
        assert "first commit" in first_prompt

        (repo / "b.txt").write_text("two\n", encoding="utf-8")
        _git(repo, "add", "b.txt")
        _git(repo, "commit", "-m", "second commit")
        loads.clear()
        builds.clear()

        app = _LifecycleApp(runtime)
        app._clear_conversation()

        assert loads == [str(repo)]
        assert builds == [str(repo)]
        assert "second commit" in agent.system_prompt
        assert agent.system_prompt != first_prompt
        _assert_prompt_triplet(runtime)
    finally:
        reset_config()


@pytest.mark.asyncio
async def test_handoff_builds_destination_prompt_once(tmp_path, prompt_counters, monkeypatch):
    loads, builds = prompt_counters
    agents_md = tmp_path / "AGENTS.md"
    agents_md.write_text("RULE-OLD\n", encoding="utf-8")

    runtime = _make_runtime(tmp_path)
    runtime.new_session()
    source = runtime.session
    assert source is not None
    source.append_message(UserMessage(content="question"))
    source.append_message(_assistant("answer"))
    agent = runtime.agent
    assert agent is not None
    source_prompt = agent.system_prompt
    source_context = agent.context
    runtime_context = runtime.context

    agents_md.write_text("RULE-NEW\n", encoding="utf-8")
    loads.clear()
    builds.clear()

    captured: dict[str, str | None] = {}

    async def _fake_generate(
        messages, provider, system_prompt, query, max_tokens=None, tools=None
    ):
        captured["system_prompt"] = system_prompt
        return "Task: continue"

    monkeypatch.setattr(runtime_module, "generate_handoff_prompt", _fake_generate)

    result = await runtime.create_handoff("finish it")

    assert captured["system_prompt"] == source_prompt
    assert loads == [str(tmp_path)]
    assert builds == [str(tmp_path)]

    destination = result.new_session
    assert runtime.session is destination
    assert agent.session is destination
    assert agent.system_prompt == destination.system_prompt
    assert "RULE-NEW" in agent.system_prompt
    assert "RULE-OLD" not in agent.system_prompt
    assert runtime.context is agent.context
    assert runtime.context is not source_context
    assert runtime.context is not runtime_context
    assert source.system_prompt == source_prompt
    _assert_prompt_triplet(runtime)


@pytest.mark.asyncio
async def test_do_handoff_applies_destination_prompt_through_ui(
    tmp_path, prompt_counters, monkeypatch
):
    loads, builds = prompt_counters
    runtime = _make_runtime(tmp_path)
    runtime.new_session()
    source = runtime.session
    assert source is not None
    source.append_message(UserMessage(content="question"))
    source.append_message(_assistant("answer"))

    (tmp_path / "AGENTS.md").write_text("RULE-HANDOFF\n", encoding="utf-8")
    loads.clear()
    builds.clear()

    async def _fake_generate(
        messages, provider, system_prompt, query, max_tokens=None, tools=None
    ):
        return "Task: continue"

    monkeypatch.setattr(runtime_module, "generate_handoff_prompt", _fake_generate)

    app = _LifecycleApp(runtime)
    await app._do_handoff("goal")

    assert loads == [str(tmp_path)]
    assert builds == [str(tmp_path)]
    destination = runtime.session
    assert destination is not None and destination is not source
    agent = runtime.agent
    assert agent is not None
    assert agent.system_prompt == destination.system_prompt
    assert "RULE-HANDOFF" in agent.system_prompt
    assert app.input_box.inserted == "Task: continue"
    _assert_prompt_triplet(runtime)


@pytest.mark.asyncio
async def test_handoff_generation_failure_keeps_source_prompt(
    tmp_path, prompt_counters, monkeypatch
):
    loads, builds = prompt_counters
    runtime = _make_runtime(tmp_path)
    runtime.new_session()
    source = runtime.session
    assert source is not None
    source.append_message(UserMessage(content="question"))
    agent = runtime.agent
    assert agent is not None
    prompt_before = agent.system_prompt
    context_before = agent.context
    runtime_context_before = runtime.context
    loads.clear()
    builds.clear()

    async def _fail(*args, **kwargs):
        raise RuntimeError("generation failed")

    monkeypatch.setattr(runtime_module, "generate_handoff_prompt", _fail)

    with pytest.raises(RuntimeError, match="generation failed"):
        await runtime.create_handoff("finish it")

    assert runtime.session is source
    assert agent.system_prompt == prompt_before
    assert agent.context is context_before
    assert runtime.context is runtime_context_before
    assert loads == []
    assert builds == []


@pytest.mark.asyncio
async def test_handoff_destination_save_failure_keeps_source(
    tmp_path, prompt_counters, monkeypatch, session_dir
):
    loads, builds = prompt_counters
    runtime = _make_runtime(tmp_path)
    runtime.new_session()
    source = runtime.session
    assert source is not None
    source.append_message(UserMessage(content="question"))
    agent = runtime.agent
    assert agent is not None
    prompt_before = agent.system_prompt
    context_before = agent.context
    runtime_context_before = runtime.context
    loads.clear()
    builds.clear()

    async def _fake_generate(
        messages, provider, system_prompt, query, max_tokens=None, tools=None
    ):
        return "Task: continue"

    monkeypatch.setattr(runtime_module, "generate_handoff_prompt", _fake_generate)

    real_ensure = Session.ensure_persisted

    def _fail_destination(self: Session) -> None:
        if self is not source:
            raise OSError("destination volume full")
        real_ensure(self)

    monkeypatch.setattr(Session, "ensure_persisted", _fail_destination)

    with pytest.raises(OSError, match="destination volume full"):
        await runtime.create_handoff("finish it")

    assert runtime.session is source
    assert agent.session is source
    assert agent.system_prompt == prompt_before
    assert agent.context is context_before
    assert runtime.context is runtime_context_before
    assert loads == [str(tmp_path)]
    assert builds == [str(tmp_path)]


@pytest.mark.asyncio
async def test_handoff_source_link_failure_keeps_source(
    tmp_path, prompt_counters, monkeypatch, session_dir
):
    loads, builds = prompt_counters
    runtime = _make_runtime(tmp_path)
    runtime.new_session()
    source = runtime.session
    assert source is not None
    source.append_message(UserMessage(content="question"))
    agent = runtime.agent
    assert agent is not None
    prompt_before = agent.system_prompt
    context_before = agent.context
    runtime_context_before = runtime.context
    loads.clear()
    builds.clear()

    async def _fake_generate(
        messages, provider, system_prompt, query, max_tokens=None, tools=None
    ):
        return "Task: continue"

    monkeypatch.setattr(runtime_module, "generate_handoff_prompt", _fake_generate)

    real_append = Session.append_custom_message_persisted

    def _fail_source_link(self: Session, *args, **kwargs):
        if self is source:
            raise OSError("source append failed")
        return real_append(self, *args, **kwargs)

    monkeypatch.setattr(Session, "append_custom_message_persisted", _fail_source_link)

    with pytest.raises(OSError, match="source append failed"):
        await runtime.create_handoff("finish it")

    assert runtime.session is source
    assert agent.session is source
    assert agent.system_prompt == prompt_before
    assert agent.context is context_before
    assert runtime.context is runtime_context_before
    assert not any(
        isinstance(e, CustomMessageEntry) and e.custom_type == "handoff_forward_link"
        for e in source.all_entries
    )
    assert loads == [str(tmp_path)]
    assert builds == [str(tmp_path)]


def test_resume_restores_persisted_prompt_without_rebuild(tmp_path, prompt_counters):
    loads, builds = prompt_counters
    runtime = _make_runtime(tmp_path)
    runtime.new_session()
    session = runtime.session
    assert session is not None
    path = session.session_file
    assert path is not None
    session.ensure_persisted()
    saved_prompt = Session.load(path).system_prompt
    assert saved_prompt is not None

    (tmp_path / "AGENTS.md").write_text("RULE-LATER\n", encoding="utf-8")
    loads.clear()
    builds.clear()

    runtime.load_session(path)

    assert builds == []
    assert loads == [str(tmp_path)]
    agent = runtime.agent
    assert agent is not None
    assert agent.system_prompt == saved_prompt
    assert "RULE-LATER" not in agent.system_prompt


def test_resume_restores_empty_saved_prompt_without_rebuild(
    tmp_path, prompt_counters, session_dir
):
    _loads, builds = prompt_counters
    runtime = _make_runtime(tmp_path)

    session = runtime.create_session(system_prompt="")
    path = session.session_file
    assert path is not None
    session.ensure_persisted()
    assert Session.load(path).system_prompt == ""
    builds.clear()

    runtime.load_session(path)

    assert builds == []
    agent = runtime.agent
    assert agent is not None
    assert agent.system_prompt == ""
    assert Session.load(path).system_prompt == ""
