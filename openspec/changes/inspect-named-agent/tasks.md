## 1. Selected-agent inspection and CLI regression coverage

- [ ] 1.1 Extend offline inspection dispatch in `src/kon/cli.py` and implement selected-agent lookup, connection validation, rendering, and safe diagnostics.
- [ ] 1.2 Extend `tests/test_agent_cli.py` with the inspection scenarios. Cover both JSON argument positions, nested JSON keys, text escaping and tool order, stream and exit guarantees, selected lookup isolation, prompt reference behavior, and same-type named connections. Test exit 2 for each of `-x`, `--api-key=SECRET`, `-h`, `--json=…`, and `--`, and exit 1 for a malformed name without a leading hyphen. Allow `load_provider_connection` in the offline guard for `get` while continuing to block `get_env_api_key`, `resolve_api_key`, and OAuth `load_*`, `get_valid_*`, and `refresh_*` calls. Keep the stricter guard for `list`. Update the existing list-only usage assertion to cover both subcommands. Run list and get against shared fixtures and exercise mixed arguments and existing TUI and headless dispatch. Keep detailed loader failure matrices with #107 and #109.

検証: Run `uv lock --check`, `uv run --locked python -m pytest tests/test_agent_cli.py`, and `mise run check`.

Both tasks belong to one WI and one worktree from the reviewed spec SHA. There are no parallel WIs. After integration, rerun the CLI tests and repository checks before archival.
