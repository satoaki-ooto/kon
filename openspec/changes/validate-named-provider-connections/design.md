## Context

At base `0065f9f`, `get_config_dir()` selects the user configuration root without creating it. Other configuration helpers can create or migrate files. The provider registry maps implementation names to API types. Its resolver defaults when given `None` and includes the supplied value in an unknown-type exception.

## Decisions

- Expose `load_provider_connection(name)` in `kon.provider_connections`. Return metadata with exactly `name: str`, `type: str`, `base_url: str | None`, and `auth: ProviderAuthReference | None`. An environment reference has exactly `type: Literal["api_key"]`, `source: Literal["env"]`, and `key: str`. For built-in OAuth, `auth` is `None`. An omitted endpoint is represented by `None`. Raise `ProviderConnectionError` for lookup and validation failures, including selected-file read and UTF-8 decoding failures. Use the registry only after checking that `type` is present and a nonempty string.
- Validate the requested name as one safe filename stem before filesystem access. Accept nonblank single-component names and reject dot segments, path separators on either platform, drive-qualified names, colons, and control characters (including NUL). A colon can carry platform-specific path meaning even outside a drive prefix. Reject control characters so accepted names can safely appear in diagnostics. Start lookup at `get_config_dir() / "providers"` and follow directory and selected-file symlinks, including targets outside the configuration root. Preserve the requested stem as the identity. Treat a dangling link as an unknown connection. Reject nonregular selected targets, including FIFOs and directories, without blocking. Ensure the regular-file check applies to the file being read, including if the target changes during lookup.
- Parse only the selected file. Validate the documented fields with the following schema. Reject unsupported fields in the connection or auth table using generic field labels for unknown keys.

| Implementation keys | Required auth metadata | Endpoint |
| --- | --- | --- |
| `openai-codex`, `xai` | Omit `auth` to select built-in OAuth | Optional |
| `github-copilot` | Omit `auth` to select built-in OAuth | Forbidden |
| `openai`, `openai-responses`, `zhipu`, `deepseek`, `openrouter` | `auth.type = "api_key"`, `auth.source = "env"`, and `auth.key` naming an environment variable | Optional |
| `azure-ai-foundry` | Same environment-reference fields | Required |

- Accept environment references in the portable identifier form `[A-Za-z_][A-Za-z0-9_]*`. Require a supplied endpoint to be an absolute HTTP(S) URL with a host. An explicit port must be an integer from 1 through 65535. Reject userinfo, query and fragment delimiters even when their components are empty, whitespace, control characters, and backslashes. Reject forbidden characters in the supplied string before any parser can strip or reinterpret them. Rejecting queries keeps query tokens out of metadata that the offline CLI check in #110 may display. Inspect neither credential values nor endpoint availability. Copilot derives its endpoint from OAuth credentials and ignores a configured `base_url`, so reject that field for Copilot.
- For a valid lookup name, include the connection name, a known field or structural location, and the expected form in errors. For unsafe lookup names, identify the connection-name field without echoing the input. Do not include raw values, arbitrary unknown keys, resolved paths, TOML parser excerpts, or chained exceptions that expose them.

## Work Item Boundaries

One WI owns the loader and its direct regression tests. The tests depend on the loader contract and exercise path handling, metadata validation, and side effects through the same entry point. There is no independent implementation WI within #109. Issue #107 owns agent definitions and can run in parallel with #109 in a separate worktree. Step 1.2 (#110) owns the combined CLI check and depends on both changes being available.

## Deferred Trade-offs

- A user can deliberately link a providers directory or definition into a repository from their user configuration. That makes repository content eligible through the explicit link, so users control which repositories they trust. Lookup still starts from the user configuration root and never discovers definitions by searching the cwd.
- Keyless local endpoints remain outside the named-definition schema. Supporting them would require an explicit metadata form and a decision about which endpoint and provider combinations qualify.
- Runtime credential resolution is deferred to launch and connection switching, where the selected connection can supply its own environment reference or built-in OAuth flow. Offline inspection validates the reference metadata only.

## Escalation

None identified. The design delegates configuration schema details to this change. The supported auth forms here are built-in OAuth and environment-variable references. The table follows the existing providers' auth paths and uses an explicit endpoint for Azure, whose runtime requires one from configuration or the environment.
