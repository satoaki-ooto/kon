# compaction-config Specification

## Purpose

Defines the schema, validation constraints, default configuration documentation, and backward-compatible default inheritance for `compaction.keep_recent_tokens`.

## Requirements

### Requirement: Compaction keep_recent_tokens default and schema validation
The system SHALL expose `keep_recent_tokens` on `CompactionConfig` and under `[compaction]` in `src/kon/defaults/config.toml` with a default value of `20000`, SHALL accept `0` and positive integer overrides, and SHALL reject negative values during schema validation.

#### Scenario: Default value in schema and built-in config
- **WHEN** `CompactionConfig()` or `Config({})` is constructed without a `keep_recent_tokens` override
- **THEN** `compaction.keep_recent_tokens` is `20000` and matches `[compaction].keep_recent_tokens` in `src/kon/defaults/config.toml`

#### Scenario: Zero override accepted
- **WHEN** configuration sets `compaction.keep_recent_tokens` to `0`
- **THEN** schema validation succeeds and `compaction.keep_recent_tokens` is `0`

#### Scenario: Positive integer override accepted
- **WHEN** configuration sets `compaction.keep_recent_tokens` to a positive integer (e.g. `1`, `10000`, `50000`)
- **THEN** schema validation succeeds and `compaction.keep_recent_tokens` equals the configured integer

#### Scenario: Negative value rejected during schema validation
- **WHEN** `CompactionConfig` or `Config` is validated with a negative `compaction.keep_recent_tokens` value (e.g. `-1`)
- **THEN** schema validation raises `pydantic.ValidationError`

#### Scenario: Persisted negative value triggers config loader fallback
- **WHEN** `_load_config()` (via `get_config()`) loads a persisted `config.toml` containing a negative `compaction.keep_recent_tokens` value
- **THEN** the loader records a config validation warning and falls back to built-in defaults where `compaction.keep_recent_tokens` is `20000`

### Requirement: Backward-compatible default inheritance for existing and migrated configs
The system SHALL apply the default `keep_recent_tokens = 20000` via the existing default merger when the key is omitted from existing current-version or migrated older configs, without modifying explicit `buffer_tokens` or `on_overflow` settings.

#### Scenario: Existing current-version config omits keep_recent_tokens
- **WHEN** a current-version (`config_version = 6`) config file specifies `[compaction]` with explicit `on_overflow` and `buffer_tokens` values and omits `keep_recent_tokens`
- **THEN** loading the config yields `keep_recent_tokens == 20000`, preserves the explicit `on_overflow` and `buffer_tokens` values, and does not rewrite the config file or create a backup

#### Scenario: Older config migrates without overwriting explicit compaction settings
- **WHEN** an older config file (e.g. `config_version < 6`) specifies explicit `compaction.on_overflow` and `compaction.buffer_tokens` values and omits `keep_recent_tokens`
- **THEN** migrating and loading the config yields `keep_recent_tokens == 20000` while preserving the explicit `on_overflow` and `buffer_tokens` values

### Requirement: Default configuration documentation for keep_recent_tokens
`src/kon/defaults/config.toml` SHALL document `compaction.keep_recent_tokens` with its default target (`20000`), its effective cap (30% of the usable context window), and its zero behavior (`0` disables recent-context retention for a full summary).

#### Scenario: Default config comments describe target, cap, and zero behavior
- **WHEN** `src/kon/defaults/config.toml` is inspected under `[compaction]`
- **THEN** `keep_recent_tokens = 20000` is present alongside comments explaining the 20,000-token target, the 30% usable context window effective cap, and that `0` disables recent-context retention (full summary)
