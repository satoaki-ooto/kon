"""Static/dynamic system prompt split helpers.

Single-string consumers (providers, session headers) keep using the joined
prompt; ``split_system_prompt`` recovers the boundary at the last environment
marker so Anthropic-family providers can render the static part as a
separately cacheable block. The invariant
``join_system_prompt(*split_system_prompt(prompt)) == prompt`` always holds.
"""

ENV_HEADING = "# Env"

_MARKER = f"\n\n{ENV_HEADING}\n\n"


def join_system_prompt(static: str, dynamic: str) -> str:
    return "\n\n".join(part for part in (static, dynamic) if part)


def split_system_prompt(prompt: str) -> tuple[str, str]:
    static, separator, dynamic = prompt.rpartition(_MARKER)
    if not separator or not static.strip():
        return prompt, ""
    return static, f"{ENV_HEADING}\n\n{dynamic}"
