import json
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx2
import pytest

from kon import config as kon_config
from kon.context import Context, ContextFile, Skill, load_skills
from kon.core.compaction import generate_summary
from kon.core.handoff import generate_handoff_prompt
from kon.core.types import AssistantMessage, Message, TextContent, UserMessage
from kon.llm.base import ProviderConfig
from kon.llm.providers import anthropic, copilot_anthropic, openai_completions
from kon.loop import build_system_prompt
from kon.tools import BaseTool, ReadTool, get_tool_definitions


def test_discovery_order_is_independent_of_directory_iteration(tmp_path, monkeypatch):
    monkeypatch.setenv("KON_CONFIG_DIR", str(tmp_path / "cfg"))
    root = tmp_path / ".agents" / "skills"
    for name in ["zulu", "alpha"]:
        directory = root / name
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text(f"---\nname: {name}\ndescription: test\n---\nbody")
    original = Path.iterdir
    for reverse in [True, False]:
        monkeypatch.setattr(
            Path,
            "iterdir",
            lambda path, reverse=reverse: iter(sorted(original(path), reverse=reverse)),
        )
        assert [s.name for s in load_skills(str(tmp_path)).skills] == ["alpha", "zulu"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider_type",
    [
        anthropic.AnthropicProvider,
        copilot_anthropic.CopilotAnthropicProvider,
        openai_completions.OpenAICompletionsProvider,
    ],
)
async def test_serialized_prefix(monkeypatch, provider_type):
    bodies = []

    def record(request):
        bodies.append(json.loads(request.content))
        # Stop at the wire boundary, before the SDK can open an SSE stream.
        return httpx2.Response(400, json={"error": {"message": "offline sentinel"}})

    module = provider_type.__module__
    monkeypatch.setattr(
        module + ".make_http_client",
        lambda: httpx2.AsyncClient(transport=httpx2.MockTransport(record)),
    )
    if provider_type is copilot_anthropic.CopilotAnthropicProvider:
        monkeypatch.setattr(copilot_anthropic, "get_valid_token", AsyncMock(return_value="fake"))
        monkeypatch.setattr(copilot_anthropic, "load_credentials", lambda: None)
    monkeypatch.setattr(kon_config.llm.system_prompt, "git_context", True)
    monkeypatch.setattr("kon.loop.formatted_git_context", lambda cwd: "git status " + cwd)
    context = Context(
        cwd="/project",
        agents_files=[ContextFile("AGENTS.md", "policy\ud800")],
        skills=[Skill("/z", "zulu", "z"), Skill("/a", "alpha", "a")],
    )
    tools: list[BaseTool] = [ReadTool()]
    definitions = get_tool_definitions(tools)
    clock = Mock()
    clock.now.return_value = datetime(2026, 12, 31, 23, 59)
    monkeypatch.setattr("kon.loop.datetime", clock)
    prompt = build_system_prompt("/first\udfff", context, tools)
    clock.now.return_value = datetime(2027, 1, 1, 0, 1)
    context.skills.reverse()
    changed = build_system_prompt("/second", context, tools)
    assert "Current date: Thursday, 2026-12-31\nCurrent working directory:" in prompt
    assert (
        prompt.index("policy")
        < prompt.index("<name>alpha")
        < prompt.index("<name>zulu")
        < prompt.index("git status")
    )
    history: list[Message] = [
        UserMessage(content="first"),
        AssistantMessage(content=[TextContent(text="answer")]),
        UserMessage(content="recent"),
    ]
    view: list[Message] = [*history, AssistantMessage(content=[TextContent(text="final")])]
    provider = provider_type(
        ProviderConfig(
            model="test-model",
            api_key="fake",
            thinking_level="none",
            base_url="https://example.invalid",
        )
    )
    try:
        for request in [
            provider.stream(history, system_prompt=prompt, tools=definitions),
            generate_summary(view, provider, prompt, tools=definitions),
            generate_handoff_prompt(view, provider, prompt, "next", tools=definitions),
            generate_summary(view[:2], provider, prompt, tools=definitions),
            provider.stream(history, system_prompt=changed, tools=definitions),
            provider.stream(
                history,
                system_prompt=prompt.replace("policy", "changed policy"),
                tools=definitions,
            ),
            provider.stream(history, system_prompt="legacy\ud800", tools=None),
        ]:
            with pytest.raises(Exception, match="offline sentinel"):
                await request
    finally:
        await provider.aclose()
    turn, full, handoff, cut, reset, edited, legacy = bodies
    assert "tools" not in legacy
    for body in bodies[:-1]:
        assert body["tools"] == turn["tools"] and "tool_choice" not in body
        assert json.dumps(body).count('"cache_control"') <= 4
    for body in (full, handoff):
        assert body["messages"][: len(turn["messages"])] == turn["messages"]
        assert body["messages"][:-1] == full["messages"][:-1]
    if provider_type is openai_completions.OpenAICompletionsProvider:
        assert turn["messages"][0]["content"] == prompt.replace("\ud800", "�").replace(
            "\udfff", "�"
        )
        assert cut["messages"][:-1] == turn["messages"][:3]
        return
    static, dynamic = turn["system"]
    assert static["cache_control"] == {"type": "ephemeral"}
    assert "policy�" in static["text"] and ReadTool.prompt_guidelines[0] in static["text"]
    assert "git status" not in static["text"] and "<name>zulu" in static["text"]
    assert "git status /first�" in dynamic["text"] and "cache_control" not in dynamic
    assert static["text"] + "\n\n" + dynamic["text"] == prompt.replace("\ud800", "�").replace(
        "\udfff", "�"
    )
    assert "Friday, 2027-01-01" in reset["system"][1]["text"]
    assert reset["system"][0] == static and reset["system"][1] != dynamic
    assert edited["system"][0] != static and edited["system"][1] == dynamic
    assert full["system"] == handoff["system"] == cut["system"] == turn["system"]
    assert turn["messages"][-1]["content"][-1]["cache_control"] == {"type": "ephemeral"}
    assert legacy["system"] == [
        {"type": "text", "text": "legacy�", "cache_control": {"type": "ephemeral"}}
    ]
