import argparse
import asyncio
import json
import sys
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


def _inspect_agents(args: list[str]) -> None:
    # Never include rejected arguments in diagnostics: they may contain credentials.
    if args not in (["list"], ["list", "--json"]):
        print("usage: kon agent list [--json]", file=sys.stderr)
        raise SystemExit(2)

    from .agent_definitions import AgentDefinitionError, list_agent_definitions

    try:
        agents = list_agent_definitions()
    except AgentDefinitionError as exc:
        # Validation messages may include values from the definition.
        print(f"Invalid agent definition: {str(exc.path)!r}", file=sys.stderr)
        raise SystemExit(1) from None

    if "--json" in args:
        print(json.dumps([{"name": a.name, "description": a.description} for a in agents]))
    elif agents:
        print("\n".join(f"{a.name}\t{a.description}" for a in agents))


def main() -> None:
    argv = sys.argv[1:]
    if argv and argv[0] == "agent":
        return _inspect_agents(argv[1:])

    # A startup option may consume "agent" as its value (e.g. -p agent).
    # Only the full command pair is unambiguously invalid after startup options.
    if ("agent", "list") in pairwise(argv):
        print("Cannot combine startup options with agent list", file=sys.stderr)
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
