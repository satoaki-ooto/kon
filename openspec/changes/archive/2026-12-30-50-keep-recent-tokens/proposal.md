# Proposal

## Why

Compaction currently discards all prior messages and replaces them with a summary pair alone, causing recent code reads and tool outputs to be lost immediately after compaction. Before implementing recent-turn retention in compaction (#53), users need a validated configuration limit (`compaction.keep_recent_tokens`) that defines how much recent context to retain across compactions (Issue #50, Part of #39 Phase 1 Step 4/4 · C1).

## What Changes

- Add `keep_recent_tokens: int = Field(default=20000, ge=0)` to `CompactionConfig` in `src/kon/config.py`.
- Add `keep_recent_tokens = 20000` under `[compaction]` in `src/kon/defaults/config.toml` with comments documenting the target (20,000 tokens), the effective cap (30% of the usable context window), and zero behavior (`0` disables recent-context retention and summarizes the full conversation).
- Rely on the existing `Config.merge_with_defaults()` / `Config.deep_merge()` default merger (keeping `CURRENT_CONFIG_VERSION` unchanged at `6`) so existing current-version configs and migrated older configs inherit `keep_recent_tokens = 20000` when the key is absent without modifying explicit `buffer_tokens` or `on_overflow` settings.
- Add unit and migration tests in `tests/test_compaction.py` and `tests/test_config_migration.py` covering default values, zero and positive integer overrides, negative value schema rejection, `_load_config()` fallback on invalid persisted values, and default inheritance across existing and migrated configs.

### Out of Scope

- Configuration only. Retention budget calculation (`keep_budget`), `UserMessage` cut-point selection, and enabling recent-turn retention in the agent/compaction flow follow separately (tracked in #53).
- Bumping `meta.config_version` or adding a new config migration step is unnecessary and out of scope because existing default merging already supplies missing keys cleanly.

## Capabilities

### New Capabilities
- `compaction-config`: Schema definition, non-negative integer validation, default TOML documentation, and backward-compatible default inheritance for `compaction.keep_recent_tokens`.

### Modified Capabilities
<!-- None: no existing compaction config spec in openspec/specs/. -->

## Impact

- **Config schema**:
  - `src/kon/config.py`: Add `keep_recent_tokens: int = Field(default=20000, ge=0)` to `CompactionConfig`.
- **Default configuration**:
  - `src/kon/defaults/config.toml`: Add `keep_recent_tokens = 20000` under `[compaction]` with comments describing the target, 30% usable-window cap, and `0` (disabled / full summary) behavior.
- **Tests**:
  - `tests/test_compaction.py`: Extend `TestCompactionConfig` with default, zero/positive override, and negative-value `ValidationError` tests (plus verifying the packaged `defaults/config.toml` entry and documentation).
  - `tests/test_config_migration.py`: Add tests verifying missing `keep_recent_tokens` in existing v6 and migrated older configs inherits `20000` without altering explicit `buffer_tokens` or `on_overflow`, and verifying `_load_config()` falls back to built-in defaults with a warning when a persisted config has a negative `keep_recent_tokens`.
