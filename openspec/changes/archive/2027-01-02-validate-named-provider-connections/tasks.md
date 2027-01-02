## 1. WI-1 — Offline named connection loader and regression coverage

- [x] 1.1 Implement `kon.provider_connections.load_provider_connection(name)` and its metadata and error contract. Use the existing configuration root and provider type registry.
- [x] 1.2 Add direct loader tests in `tests/test_provider_connections.py`. Cover distinct names and metadata, rename, both roots, cwd shadowing and cwd-only definitions, unsafe names rejected before filesystem access, malformed selected and unrelated TOML, and the auth and endpoint requirements for each registered type, including rejection of `base_url` for Copilot and missing auth for keyless local endpoints. Assert diagnostics identify the field and exclude synthetic markers, including on parser failures. Put distinct synthetic markers in unknown top-level and auth field names and in their values, and assert that none appear in the diagnostic. Exercise unreadable and non-UTF-8 selected files through the loader and assert that both raise `ProviderConnectionError` with the connection and an actionable diagnostic.
- [x] 1.3 Add a registry completeness test that compares the set of implementation keys covered by the metadata cases with the keys of `PROVIDER_API_BY_NAME`. Fail on any missing or stale case.
- [x] 1.4 Test providers-directory and selected-file symlinks to regular definitions outside the configuration root, including an explicit link into a repository. Assert the connection name matches the requested stem when the target has a different filename. Cover dangling links as unknown connections and FIFO and directory targets as failures without blocking, and assert that failure diagnostics omit resolved paths.
- [x] 1.5 Verify successful and failed lookup leave fixture files unchanged. Use guards that fail if lookup reads credential variables or OAuth storage, refreshes credentials, starts a provider, makes a model request, or creates a session.
- [x] 1.6 Extend unsafe-name coverage to colons outside drive prefixes and control characters beyond NUL. Assert rejection before filesystem access and verify the diagnostic identifies the connection-name field without echoing the rejected name.
- [x] 1.7 Exercise endpoint validation through the loader. Cover accepted HTTP and HTTPS endpoints with paths, omitted ports, and boundary ports 1 and 65535. Reject relative URLs, unsupported schemes, missing hosts, empty and nonnumeric explicit ports, ports 0 and 65536, userinfo, queries, fragments, whitespace, control characters, and backslashes. Include empty userinfo, query, and fragment cases. Verify invalid endpoints produce a `base_url` diagnostic that omits synthetic sensitive markers, including a marker in a query value.
- [x] 1.8 Exercise replacement of a selected regular target with a nonregular target during lookup. Verify the check applies to the opened target and failure does not block, read the target, or disclose its resolved path.

  検証: The focused suite passes without agent or CLI integration, and repository checks pass.

  ```sh
  uv lock --check
  uv run --locked python -m pytest tests/test_provider_connections.py
  mise run check
  ```

## Dependencies

WI-1 has no implementation prerequisite. Issue #107 owns agent definitions and can proceed in parallel with #109 in a separate worktree. Step 1.2 (#110) owns the combined CLI check after both changes are available.
