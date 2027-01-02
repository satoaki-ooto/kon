import argparse
import asyncio
import json
import sys
import unicodedata
from itertools import pairwise

from kon import config

from .llm import PROVIDER_API_BY_NAME
from .version import VERSION


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Kon")
    parser.add_argument("--model", "-m", help="Model to use")
    parser.add_argument("--provider", choices=sorted(PROVIDER_API_BY_NAME), help="Provider to use")
    parser.add_argument(
        "--context-window",
        type=int,
        default=None,
        help=(
            "Context window size in tokens for this run, overriding the model's "
            "catalog value and agent.default_context_window; also applies after "
            "switching models"
        ),
    )
    parser.add_argument(
        "--prompt",
        "-p",
        nargs="?",
        const="-",
        default=None,
        help="Run a single prompt non-interactively, then exit "
        "(omit the value or pipe stdin to read the prompt from stdin)",
    )
    parser.add_argument("--api-key", "-k", help="API key")
    parser.add_argument("--base-url", "-u", help="Base URL for API")
    parser.add_argument(
        "--openai-compat-auth",
        choices=("auto", "required", "none"),
        help="Auth mode for OpenAI-compatible endpoints",
    )
    parser.add_argument(
        "--anthropic-compat-auth",
        choices=("auto", "required", "none"),
        help="Auth mode for Anthropic-compatible endpoints",
    )
    parser.add_argument(
        "--insecure-skip-verify",
        action="store_true",
        help="Skip TLS verification (e.g. self-signed certs on local providers)",
    )
    parser.add_argument(
        "--continue",
        "-c",
        action="store_true",
        dest="continue_recent",
        help="Resume the most recent session",
    )
    parser.add_argument(
        "--resume",
        "-r",
        dest="resume_session",
        help="Resume a specific session by ID (full or unique prefix)",
    )
    parser.add_argument(
        "--register-skills",
        action="store_true",
        dest="register_skills",
        help="Register skills as slash commands even without register_cmd in their "
        "frontmatter (treated as 'only'; see also KON_AUTO_REGISTER_SKILLS)",
    )
    parser.add_argument("--version", action="version", version=f"kon {VERSION}")
    parser.add_argument(
        "--extra-tools", help="Comma-separated extra tools to enable (e.g. web_search,web_fetch)"
    )
    return parser


def _escape_text(value: str) -> str:
    # Keep descriptions on one row and locations on one diagnostic line.
    escaped = []
    for char in value:
        code = ord(char)
        if char == "\\":
            escaped.append("\\\\")
        elif char == "\t":
            escaped.append("\\t")
        elif char == "\n":
            escaped.append("\\n")
        elif char == "\r":
            escaped.append("\\r")
        elif code < 0x20 or 0x7F <= code <= 0x9F:
            escaped.append(f"\\x{code:02x}")
        elif code in {0x2028, 0x2029} or unicodedata.category(char) == "Cf":
            escaped.append(f"\\u{code:04x}" if code <= 0xFFFF else f"\\U{code:08x}")
        else:
            escaped.append(char)
    return "".join(escaped)


def _escape_unencodable(text: str) -> str:
    # A redirected stream may use a legacy codec that cannot represent every
    # Unicode character; escape only those instead of aborting after
    # validation succeeds. JSON is already ASCII-safe via json.dumps.
    encoding = sys.stdout.encoding or "utf-8"
    return text.encode(encoding, errors="backslashreplace").decode(encoding)


def _get_agent(name: str, *, as_json: bool) -> str:
    from .agent_definitions import InvalidAgentNameError, UnknownAgentError, load_agent_definition
    from .provider_connections import ProviderConnectionError, load_provider_connection

    try:
        agent = load_agent_definition(name)
        load_provider_connection(agent.llm.provider)
    except InvalidAgentNameError:
        print("Invalid agent name", file=sys.stderr)
        raise SystemExit(1) from None
    except UnknownAgentError:
        # The name has already passed the identifier grammar before lookup.
        print(f"Unknown agent: {_escape_text(name)}", file=sys.stderr)
        raise SystemExit(1) from None
    except ProviderConnectionError as exc:
        # The loader already uses repr for the connection name and omits field values.
        print(f"Invalid provider connection: {exc}", file=sys.stderr)
        raise SystemExit(1) from None

    if as_json:
        payload = {
            "name": agent.name,
            "description": agent.description,
            "llm": {
                "provider": agent.llm.provider,
                "model": agent.llm.model,
                "thinking_level": agent.llm.thinking_level,
            },
            "system_prompt": {"file": agent.system_prompt.file},
            "tools": {"enabled": agent.tools.enabled},
            "permissions": {"mode": agent.permissions.mode},
        }
        return json.dumps(payload)

    return "\n".join(
        [
            f"name\t{_escape_text(agent.name)}",
            f"description\t{_escape_text(agent.description)}",
            f"llm.provider\t{_escape_text(agent.llm.provider)}",
            f"llm.model\t{_escape_text(agent.llm.model)}",
            f"llm.thinking_level\t{_escape_text(agent.llm.thinking_level)}",
            f"system_prompt.file\t{_escape_text(agent.system_prompt.file)}",
            f"tools.enabled\t{', '.join(_escape_text(tool) for tool in agent.tools.enabled)}",
            f"permissions.mode\t{_escape_text(agent.permissions.mode)}",
        ]
    )


def _inspect_agents(args: list[str]) -> None:
    from .agent_definitions import AgentDefinitionError, list_agent_definitions

    try:
        match args:
            case ["get", name] | ["get", name, "--json"] | ["get", "--json", name] if (
                not name.startswith("-")
            ):
                output = _get_agent(name, as_json="--json" in args)
                print(output if "--json" in args else _escape_unencodable(output))
                return
            case ["list"] | ["list", "--json"]:
                agents = list_agent_definitions()
            case _:
                # Never echo rejected arguments: they may contain credentials.
                print(
                    "usage: kon agent list [--json] | kon agent get NAME [--json]", file=sys.stderr
                )
                raise SystemExit(2)
    except AgentDefinitionError as exc:
        # Loader messages may contain values from a definition; show only the escaped path.
        print(f"Invalid agent definition: {_escape_text(str(exc.path))}", file=sys.stderr)
        raise SystemExit(1) from None

    if "--json" in args:
        payload = [{"name": agent.name, "description": agent.description} for agent in agents]
        print(json.dumps(payload))
    elif agents:
        rows = [f"{agent.name}\t{_escape_text(agent.description)}" for agent in agents]
        print(_escape_unencodable("\n".join(rows)))


def main() -> None:
    argv = sys.argv[1:]
    if argv and argv[0] == "agent":
        return _inspect_agents(argv[1:])

    # A startup option may consume "agent" as its value (e.g. -p agent).
    # Only the full command pair is unambiguously invalid after startup options.
    for first, command in pairwise(argv):
        if first == "agent" and command in ("list", "get"):
            print(f"Cannot combine startup options with agent {command}", file=sys.stderr)
            raise SystemExit(2)

    parser = build_parser()
    args = parser.parse_args()

    if args.prompt is not None and (args.continue_recent or args.resume_session):
        parser.error("-c/--continue and -r/--resume are not supported with -p/--prompt")

    if args.context_window is not None and args.context_window < 4:
        parser.error("--context-window must be an integer >= 4")

    if args.insecure_skip_verify:
        if config.llm.tls.system_certs:
            parser.error(
                "--insecure-skip-verify conflicts with llm.tls.system_certs = true in config"
            )
        config.llm.tls.insecure_skip_verify = True

    if args.prompt is None:
        from .context.skills import resolve_auto_register, set_auto_register

        if resolve_auto_register(args.register_skills):
            set_auto_register(True)

    extra_tools = (
        [t.strip() for t in args.extra_tools.split(",") if t.strip()] if args.extra_tools else None
    )

    if args.prompt is not None:
        from .headless import run_headless

        raise SystemExit(
            asyncio.run(
                run_headless(
                    prompt_arg=args.prompt,
                    model=args.model,
                    provider=args.provider,
                    api_key=args.api_key,
                    base_url=args.base_url,
                    openai_compat_auth_mode=args.openai_compat_auth,
                    anthropic_compat_auth_mode=args.anthropic_compat_auth,
                    extra_tools=extra_tools,
                    context_window=args.context_window,
                )
            )
        )

    from .ui.launch import run_tui

    run_tui(args, extra_tools=extra_tools)


if __name__ == "__main__":
    main()
