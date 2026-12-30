# Tasks

## Work Item Plan

- **WI-1 (single Work Item, sequential)**: All changes in Issue #50 are small (~60–100 lines across 4 files) and tightly coupled around a single schema field (`CompactionConfig.keep_recent_tokens` in `src/kon/config.py`) and its matching default (`src/kon/defaults/config.toml`). The test updates in `tests/test_compaction.py` and `tests/test_config_migration.py` depend directly on both files, so parallel worktrees would have no independent production slice and would add unnecessary orchestration overhead. Executing as 1 cohesive WI is appropriate.

## 1. WI-1: Compaction Config Field, Default TOML, and Tests

- [x] 1.1 Add `keep_recent_tokens: int = Field(default=20_000, ge=0, strict=True)` to `CompactionConfig` in `src/kon/config.py` (keeping `CURRENT_CONFIG_VERSION` unchanged at `6`) and add `keep_recent_tokens = 20000` under `[compaction]` in `src/kon/defaults/config.toml` with comments documenting the target (`20000`), the effective cap (30% of the usable context window), and zero behavior (`0` disables recent-context retention / full summary). 検証: `uv run python -c "from kon.config import Config, CompactionConfig; assert CompactionConfig().keep_recent_tokens == 20000; assert Config({}).compaction.keep_recent_tokens == 20000; assert Config({'compaction': {'keep_recent_tokens': 0}}).compaction.keep_recent_tokens == 0"`
- [x] 1.2 Add unit tests in `tests/test_compaction.py` (`TestCompactionConfig`) verifying the `20000` default (and packaged `defaults/config.toml` value/comments), `0` and positive integer overrides, and `pydantic.ValidationError` rejection for negative `keep_recent_tokens` values on both `CompactionConfig` and `Config`. 検証: `uv run python -m pytest tests/test_compaction.py -k TestCompactionConfig`
- [x] 1.3 Add config migration and loader tests in `tests/test_config_migration.py` verifying that (a) an existing current-version (`v6`) config omitting `keep_recent_tokens` inherits `20000` without altering explicit `buffer_tokens` or `on_overflow` and without rewriting the file, (b) a migrated older config omitting `keep_recent_tokens` inherits `20000` without altering explicit `buffer_tokens` or `on_overflow`, and (c) a persisted config with a negative `keep_recent_tokens` triggers the `_load_config()` validation warning and falls back to built-in defaults (`keep_recent_tokens == 20000`). 検証: `uv run python -m pytest tests/test_config_migration.py`

## 2. Full-Suite Verification

- [x] 2.1 Run the full repository check suite (format check, lint, typecheck, lock check, and all pytest tests) and confirm zero errors. 検証: `mise run check`

## Workflow follow-up

- Archive the change (`50-keep-recent-tokens`) in Stage B2-Int after WI-1 passes review and integration checks.
