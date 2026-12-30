# Design

## Context

See `proposal.md` for motivation and scope (Issue #50, Part of #39 Phase 1 Step 4/4 · C1, blocking #53).

Current state in the codebase:
- `src/kon/config.py`:
  - `CompactionConfig` defines only `on_overflow: OnOverflowMode = "continue"` and `buffer_tokens: int = 20000`.
  - `Field` and `ValidationError` are already imported from `pydantic` (used by `NotificationsConfig.volume: float = Field(default=0.5, ge=0.0, le=1.0)`).
  - `_DEFAULT_CONFIG_DATA` is parsed at import time from `src/kon/defaults/config.toml` (`CURRENT_CONFIG_VERSION = 6`).
  - `Config.__init__()` runs `Config.merge_with_defaults(data)` (which applies legacy key shims and `Config.deep_merge(_DEFAULT_CONFIG_DATA, normalized_data)`) and validates the result with `ConfigSchema.model_validate(merged)`.
  - `_load_config()` runs `_migrate_config_data(data)`, persists migrated configs with a `.bak` backup only when `did_migrate and data`, and wraps `Config(migrated_data)` in `try ... except ValidationError`, recording a warning (`"Invalid config values at ... Falling back to built-in defaults."`) and returning `Config({})` on schema validation failure.
- `src/kon/defaults/config.toml`:
  - `[compaction]` currently contains `on_overflow = "continue"` and `buffer_tokens = 20000` with inline documentation comments.
- `tests/test_compaction.py`:
  - `TestCompactionConfig` covers default and override values for `compaction.on_overflow` and `compaction.buffer_tokens`.
- `tests/test_config_migration.py`:
  - Covers migrations from v1–v5 to `CURRENT_CONFIG_VERSION` and asserts that current-version configs are not rewritten on load.

## Goals / Non-Goals

**Goals:**
- Expose `compaction.keep_recent_tokens` with a default of `20000` in both `CompactionConfig` and `src/kon/defaults/config.toml`.
- Accept `0` and positive integer overrides; reject negative values during Pydantic schema validation (`ValidationError`).
- Preserve existing `_load_config()` fallback behavior (warning + built-in defaults) when a persisted config file contains an invalid negative value.
- Inherit `keep_recent_tokens = 20000` for existing and migrated configs that omit the key, without altering explicit `buffer_tokens` or `on_overflow` settings and without rewriting current-version config files.
- Align `defaults/config.toml` comments with the Phase 1 design doc (target `20000`, effective cap of 30% of the usable context window, and `0` disabling retention for a full summary).

**Non-Goals:**
- Implementing `keep_budget` clamping, token estimation, `UserMessage` cut-point selection, or wiring `keep_recent_tokens` into `Agent` / `ConversationRuntime` (tracked in #53).
- Changing `meta.config_version` or adding a new `_migrate_v6_to_v7()` step.

## Inherited Decisions

From Phase 1 Design Doc ([docs/design/2026-12-29_designdocs-compaction-and-prefix-cache.md](../../../docs/design/2026-12-29_designdocs-compaction-and-prefix-cache.md)):
- Expose `[compaction] keep_recent_tokens = 20000` as a non-negative integer (`>= 0`); negative values are rejected by schema validation.
- Effective retention budget in downstream compaction (#53) is capped at 30% of the usable context window (`floor(usable * 0.30)`), and `0` disables recent-context retention (full summarization).

## Decisions

### 1. Pydantic field validation on `CompactionConfig`
Add to `CompactionConfig` in `src/kon/config.py`:

```python
class CompactionConfig(BaseModel):
    on_overflow: OnOverflowMode = "continue"
    buffer_tokens: int = 20000
    keep_recent_tokens: int = Field(default=20_000, ge=0, strict=True)
```

**Rationale:**
- Matches the existing `Field(default=..., ge=...)` pattern used by `NotificationsConfig.volume` in `src/kon/config.py`, with `strict=True` to reject non-integer TOML/Python values such as booleans (`True`), floats (`1.5`), and numeric strings (`"100"`).
- Direct instantiation (`CompactionConfig()`), empty dict validation (`Config({})`), and partial overrides (`Config({"compaction": {"on_overflow": "pause"}})`) all yield `keep_recent_tokens == 20000`.
- Zero (`0`) and positive integers (`1`, `10000`, `50000`, etc.) pass validation.
- Negative integers (e.g., `-1`, `-100`) raise `pydantic.ValidationError` from both `CompactionConfig(keep_recent_tokens=-1)` and `Config({"compaction": {"keep_recent_tokens": -1}})`.
- When loaded from disk via `_load_config()`, the `ValidationError` is caught by the existing `except ValidationError` handler, which records a config warning and falls back to `Config({})` (`keep_recent_tokens == 20000`).

### 2. Keep `config_version` unchanged (`6`) and rely on `Config.merge_with_defaults()`
Do **not** bump `meta.config_version` in `src/kon/defaults/config.toml` and do **not** add a `v6 -> v7` migration function in `src/kon/config.py`.

**Rationale:**
- Issue #50 explicitly specifies: "Use the existing default merger for older configs."
- `Config.deep_merge(_DEFAULT_CONFIG_DATA, normalized_data)` recursively merges `[compaction]` keys, so any config lacking `compaction.keep_recent_tokens` (whether an untouched v6 file or a v1–v5 file migrated to v6) automatically receives `keep_recent_tokens = 20000` while preserving explicit `buffer_tokens` and `on_overflow` values.
- Keeping `config_version = 6` avoids unnecessary file rewrites and `.bak` files for users already on v6 (preserving `test_current_version_config_is_not_rewritten`).

**Alternatives considered:**
- *Bump `config_version` to `7` and write `keep_recent_tokens` into user config files*: Contradicts Issue #50, creates unnecessary backup churn for an additive optional key, and duplicates what `deep_merge` already does.

### 3. `defaults/config.toml` comment alignment
Add `keep_recent_tokens = 20000` to `[compaction]` in `src/kon/defaults/config.toml` with concise comments directly matching the Phase 1 design doc and `REVIEW.md` ("When an effective limit changes, the comments in `defaults/config.toml` must match the code"):
- Target: approximate recent context tokens to keep verbatim across compactions (`20000` by default).
- Effective cap: capped at 30% of the usable context window (and available post-compaction headroom).
- Zero behavior: `0` disables recent-context retention and summarizes the entire conversation.

## Risks / Trade-offs

- **[Trade-off] Setting is accepted before retention behavior is wired (#53)** → Expected and explicitly scoped in Issue #50 ("Configuration only. Budget calculation, selection and enabling retention in the agent follow separately."). No runtime behavior changes until #53 lands.
- **[Risk] Persisted config with negative `keep_recent_tokens` falls back to all built-in defaults** → This matches the existing `_load_config()` contract for all schema `ValidationError`s (e.g., invalid `theme`, conflicting `llm.tls` flags, out-of-range `notifications.volume`) and records a visible warning via `_record_config_warning()`.

## Escalation

None. No Phase 1 Design Doc revisit triggers are hit, and there are no conflicting or ambiguous requirements.
