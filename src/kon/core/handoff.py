from ..core.types import InstructionMessage, Message, ToolDefinition
from ..llm.base import BaseProvider
from .completion import generate_completed_text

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
- Respond with plain text only; do not call any tools.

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


def format_handoff_prompt(query: str) -> str:
    return HANDOFF_PROMPT_TEMPLATE.format(query=query.strip())


async def generate_handoff_prompt(
    messages: list[Message],
    provider: BaseProvider,
    system_prompt: str | None,
    query: str,
    max_tokens: int | None = None,
    tools: list[ToolDefinition] | None = None,
) -> str:
    handoff_prompt = format_handoff_prompt(query)
    handoff_messages: list[Message] = [*messages, InstructionMessage(content=handoff_prompt)]

    text = await generate_completed_text(
        provider,
        handoff_messages,
        operation="Handoff",
        system_prompt=system_prompt,
        tools=tools,
        max_tokens=max_tokens,
    )
    return text.strip()
