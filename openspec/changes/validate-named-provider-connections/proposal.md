## Why

Issue #109 lets callers inspect a named connection before launch. Distinct connection names can share one implementation type, and inspection must work without credentials or network access.

## What Changes

- Load one user-wide provider definition by name and return its validated metadata with its original identity.
- Follow symlinks explicitly placed in the user configuration path while preserving the requested connection name and requiring a regular file target.
- Report inaccessible or invalid definitions with field-specific, redacted diagnostics.
- Add focused offline tests that exercise the loader directly.

## Capabilities

### New Capabilities

- `named-provider-connections` defines offline lookup, metadata validation, and failure handling.

### Modified Capabilities

None.

## Impact

Add a standalone loader under `src/kon/` and focused tests under `tests/`. Reuse `get_config_dir()` and `PROVIDER_API_BY_NAME`. Issue #107 owns agent definitions and can proceed in parallel with #109. Step 1.2 (#110) owns the combined CLI check. Login, credential resolution, provider construction, live probes, model selection, startup overrides, and session changes are outside this change.
