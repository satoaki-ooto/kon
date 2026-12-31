"""Keep the system block boundary across plain-string JSONL round trips."""

_ENVIRONMENT_HEADING = "# Environment snapshot\n\n"
_BOUNDARY = "\n\n" + _ENVIRONMENT_HEADING


def join_system_prompt(static: str, dynamic: str) -> str:
    return static + _BOUNDARY + dynamic if dynamic else static


def split_system_prompt(prompt: str) -> tuple[str, str]:
    # Project instructions may themselves quote this heading. The generated
    # environment comes last. Legacy and custom prompts remain a single block.
    static, separator, dynamic = prompt.rpartition(_BOUNDARY)
    if not separator:
        return prompt, ""
    return static, _ENVIRONMENT_HEADING + dynamic if dynamic else ""
