from collections.abc import Sequence

from .. import config as kon_config
from ..core.types import Message, UserMessage
from ..llm.base import BaseProvider
from ..session import SessionEntry
from .compaction import calculate_request_budget
from .completion import collect_completed_text

HANDOFF_PROMPT_TEMPLATE = """You are creating a handoff to a NEW focused thread.

New thread goal (from user):
{query}

Based on the conversation above, write the exact opening user prompt for the new thread.

Requirements:
- Focus ONLY on context relevant to the new goal.
- Preserve critical decisions, constraints, and assumptions.
- Include concrete file paths and why they matter (only if relevant).
- Include current status: done, in progress, and next action.
- Do not invent facts; if unknown, say "Unknown".
- Do not include backlinks, UI notes, or any metadata.
- Do not mention "handoff", "summary", or "conversation above".
- Output must be ready to send as-is by the user in the new thread.

Output format (plain text, no markdown code fences):
Task: <clear goal>

Context to keep:
- ...

Relevant files:
- <path> — <why it matters>

Constraints:
- ...

Next steps:
1. ...
2. ..."""


async def generate_handoff_prompt(
    messages: list[Message],
    provider: BaseProvider,
    system_prompt: str | None,
    query: str,
    *,
    active_entries: Sequence[SessionEntry] = (),
    context_window: int | None = None,
) -> str:
    handoff_prompt = HANDOFF_PROMPT_TEMPLATE.format(query=query.strip())
    budget = calculate_request_budget(
        active_entries=active_entries,
        view_messages=messages,
        instruction=handoff_prompt,
        context_window=context_window,
        provider_max_tokens=provider.config.max_tokens,
        buffer_tokens=kon_config.compaction.buffer_tokens,
        system_prompt=system_prompt,
    )
    handoff_messages: list[Message] = [*messages, UserMessage(content=handoff_prompt)]

    stream = await provider.stream(
        handoff_messages, system_prompt=system_prompt, tools=None, max_tokens=budget.max_tokens
    )

    return (await collect_completed_text(stream, "Handoff")).strip()
