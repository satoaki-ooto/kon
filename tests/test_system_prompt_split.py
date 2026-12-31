from kon.core.system_prompt import ENV_HEADING, join_system_prompt, split_system_prompt


def test_env_heading_value():
    assert ENV_HEADING == "# Env"


def test_join_static_then_dynamic():
    assert join_system_prompt("static", "dynamic") == "static\n\ndynamic"


def test_join_skips_empty_parts():
    assert join_system_prompt("", "dynamic") == "dynamic"
    assert join_system_prompt("static", "") == "static"
    assert join_system_prompt("", "") == ""


def test_split_round_trip_with_env_marker():
    prompt = "base prompt\n\n# Env\n\nCurrent date: today\nCurrent working directory: /w"

    static, dynamic = split_system_prompt(prompt)

    assert static == "base prompt"
    assert dynamic == "# Env\n\nCurrent date: today\nCurrent working directory: /w"
    assert join_system_prompt(static, dynamic) == prompt


def test_split_uses_last_env_marker():
    prompt = "intro\n\n# Env\n\nuser provided heading\n\n# Env\n\nreal dynamic"

    static, dynamic = split_system_prompt(prompt)

    assert static == "intro\n\n# Env\n\nuser provided heading"
    assert dynamic == "# Env\n\nreal dynamic"
    assert join_system_prompt(static, dynamic) == prompt


def test_split_without_marker_returns_prompt_as_static():
    assert split_system_prompt("legacy prompt without marker") == (
        "legacy prompt without marker",
        "",
    )


def test_split_blank_static_returns_prompt_as_static():
    prompt = "\n\n# Env\n\ndynamic only"

    assert split_system_prompt(prompt) == (prompt, "")


def test_split_whitespace_static_returns_prompt_as_static():
    prompt = "   \n\n# Env\n\ndynamic only"

    assert split_system_prompt(prompt) == (prompt, "")


def test_split_marker_at_end_keeps_empty_dynamic_tail():
    prompt = "static\n\n# Env\n\n"

    static, dynamic = split_system_prompt(prompt)

    assert static == "static"
    assert dynamic == "# Env\n\n"
    assert join_system_prompt(static, dynamic) == prompt


def test_split_legacy_prompt_with_git_context_before_env():
    prompt = (
        "base\n\n# Git Context\n\n<git-status>old</git-status>\n\n"
        "# Env\n\nCurrent date and time: Monday\nCurrent working directory: /old"
    )

    static, dynamic = split_system_prompt(prompt)

    # Legacy prompts keep Git context inside the static part losslessly.
    assert static == "base\n\n# Git Context\n\n<git-status>old</git-status>"
    assert dynamic.startswith("# Env\n\n")
    assert join_system_prompt(static, dynamic) == prompt


def test_split_empty_prompt():
    assert split_system_prompt("") == ("", "")
    assert join_system_prompt(*split_system_prompt("")) == ""
