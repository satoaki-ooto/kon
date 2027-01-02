## Context

`get_config_dir()` resolves the user configuration root without creating it. `get_config()` can initialize shared settings or migrate them and write a backup. Definition inspection uses only the root helper.

## Decisions

### Loader and errors

Place the parser and both loader operations in `src/kon/agent_definitions.py`. Reuse `get_config_dir()`, `PermissionMode`, and `DEFAULT_THINKING_LEVELS`. Keep the module outside the package initializer and independent of the runtime tool registry, shared configuration loader, and provider setup.

Use three sibling exceptions under the fieldless base `AgentDefinitionLookupError(Exception)`.

| Exception | Condition and payload |
| --- | --- |
| `InvalidAgentNameError(name)` | The caller supplied an invalid identifier. Raise before any filesystem access. Carry only the name and use `{name!r}` in the diagnostic to escape control characters. |
| `UnknownAgentError(name, path)` | The valid name has no exact filename match. Carry the name and the expected `agents/<name>.toml` path under the configuration root. |
| `AgentDefinitionError(path, field, message)` | An entry or the agents directory cannot be used. Carry the entry path and the dotted field location for schema errors, or `None` for file-level errors. |

### Discovery and identity

Use `get_config_dir() / "agents"`. Match the entire stem against `^[a-z0-9][a-z0-9_-]*$`. Skip hidden entries (names beginning with a dot) and entries without the lowercase `.toml` suffix. Validate candidates in sorted filename order and report the first failure. An invalid discovered stem is an `AgentDefinitionError` for the entry with no field. Return results sorted by name after all candidates pass.

A missing agents directory yields an empty enumeration and an unknown result for a valid named lookup. An agents path that is a file or an unreadable directory raises `AgentDefinitionError` for that path in either operation.

Named lookup validates the name before filesystem access and requires an exact `<name>.toml` match in the directory listing. For example, `Coder.toml` alone leaves `coder` unknown even on a case-insensitive filesystem. Named lookup opens no siblings. Ignore automatic discovery from cwd `.kon/agents/`.

Call `path.stat()` before opening the matched or enumerated entry. Follow symlinks, including targets outside the configuration root, to support dotfile managers. A dangling symlink is a file-level `AgentDefinitionError`. Require `stat.S_ISREG(st_mode)` and report “not a regular file” for a directory, FIFO, device, or socket. Convert TOML decode, UTF-8 decode, and filesystem errors to file-level diagnostics.

Document the accepted race between stat and open in a `deliberate:` code comment. The directory is user-owned. A future implementation can close the race with `os.open` using `O_NONBLOCK` followed by `fstat`.

### Required fields

Apply strict validation and forbid extra keys at every level with `ConfigDict(extra="forbid", strict=True)`. Every field and enclosing table is required. Preserve accepted strings as written.

| Field | Shape |
| --- | --- |
| `description` | Nonblank string |
| `llm.provider` | String matching the same identifier grammar as agent names |
| `llm.model` | Nonblank string, including deployment names with punctuation |
| `llm.thinking_level` | Member of the existing `DEFAULT_THINKING_LEVELS` |
| `system_prompt.file` | Nonblank string preserved verbatim |
| `tools.enabled` | List of unique nonblank strings. An explicit empty list declares zero tools. |
| `permissions.mode` | Existing `PermissionMode`, either `prompt` or `auto` |

Reject extra fields including duplicate identity via `name` and inline prompt text via `prompt` or `system_prompt.content`. Use the existing permission type without using the shared settings model, whose defaults would fill in missing values.

Coordinate the provider identifier grammar with #109. If #109 settles on a different grammar, whichever change merges second adopts #109’s rule. Defer provider lookup to 1.3 and connection-specific thinking-level validation to 1.3 or #104. Defer prompt path resolution, suffix and existence checks, and tool registry validation to #104.

### Work item boundary

Keep parsing, loading, and regression tests in one work item. They share a module and error contract, and the tests exercise both operations with real definitions.

## Escalation

None. These decisions fit the interface details deferred by the Phase 1 design.
