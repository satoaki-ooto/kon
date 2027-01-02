## 1. Load and validate agent definitions

This is one cohesive work item in a single worktree. It has no internal parallel worktree split and can run in parallel with Issue #109.

- [x] 1.1 Implement the strict schema, common diagnostics, enumeration, and named lookup in `src/kon/agent_definitions.py`.
- [x] 1.2 Add regression coverage in `tests/test_agent_definitions.py` for both configuration roots, declared values and empty tools, path and filename rules, symlinks, malformed definitions, mixed validity, and read-only behavior without provider files or credentials.
- [x] 1.3 Test each error type and its payload. Cover deterministic error order, hidden entries, a dangling symlink on named lookup, and an agents path that cannot be listed. Test exact spelling by creating only `Coder.toml` and looking up `coder`, so the same test exercises the real listing check on case-insensitive filesystems without patching.
- [x] 1.4 Test rejection of a FIFO before opening it. Skip this case when `os.mkfifo` is unavailable. Skip permission-based unreadable file and directory cases on non-POSIX platforms or when `os.geteuid() == 0`.
- [x] 1.5 Run WI verification.

検証: `uv run --locked python -m pytest tests/test_agent_definitions.py` and `mise run ci` where available. This checkout provides `mise run check` for the full repository checks.

## 2. Integration

- [x] 2.1 After WI review, mark the implementation tasks complete and run `mise run check` on the integrated change.
- [x] 2.2 Archive the change in a separate commit and run the final repository checks.
