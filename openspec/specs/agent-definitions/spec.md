# agent-definitions Specification

## Purpose

Discover and validate user-wide agent definitions offline. Callers enumerate every validated definition under the `agents` directory of the user configuration root or load one by its filename-derived name, with all declared fields checked and invalid entries reported by file and field, without starting kon, reading shared settings, or modifying files.

## Requirements

### Requirement: Discover user-wide agent definitions

The loader SHALL discover definitions only from the `agents` directory under the user-wide configuration root returned by `get_config_dir()` when it is absolute, silently falling back to `~/.config/kon` when that root is relative. A relative root SHALL NOT be resolved against the working directory.

#### Scenario: Discover definitions in the configured user-wide root

- **WHEN** `coder.toml` and `reviewer.toml` are supplied under `$XDG_CONFIG_HOME/kon/agents` when `$XDG_CONFIG_HOME` is absolute, or under `~/.config/kon/agents` when XDG configuration is unset, empty, or relative
- **THEN** enumeration returns `coder` followed by `reviewer` with their declared descriptions
- **AND** a relative XDG configuration root is not resolved against the working directory and cannot shadow enumeration or named lookup with project-local entries

#### Scenario: Ignore repository-local definitions

- **WHEN** the current directory contains `.kon/agents/` with additional or conflicting definitions
- **THEN** enumeration and named lookup use only entries from the user-wide agents directory

### Requirement: Enumerate candidate agent definitions

Enumeration SHALL skip hidden entries and SHALL validate candidates in sorted filename order, reporting the first failure. Candidate names SHALL be derived from filenames ending in lowercase `.toml` and SHALL fully match `^[a-z0-9][a-z0-9_-]*$`. Enumeration SHALL return all validated definitions sorted by name or fail without returning a partial list.

#### Scenario: Discover an empty installation

- **WHEN** the user-wide agents directory is absent, empty, or contains only hidden entries or entries without the `.toml` suffix
- **THEN** enumeration returns an empty collection and creates no files or directories

#### Scenario: Reject an invalid candidate name

- **WHEN** a `.toml` entry has a stem that violates the identifier grammar
- **THEN** enumeration raises `AgentDefinitionError` with the entry path and no field, without returning a partial list

### Requirement: Load one agent by name

The loader SHALL validate a requested name before filesystem access and SHALL read and validate only the exact filename for that identifier. It SHALL distinguish `UnknownAgentError`, `InvalidAgentNameError`, and `AgentDefinitionError` as separate outcomes. It SHALL follow symlinks supplied in the user-wide definitions directory.

#### Scenario: Rename a definition

- **WHEN** `coder.toml` is renamed to `builder.toml`
- **THEN** lookup of `builder` succeeds and lookup of `coder` raises `UnknownAgentError` with its name and expected path

#### Scenario: Reject an invalid caller identifier

- **WHEN** the requested name contains a path separator, traversal syntax, uppercase letters, or other characters outside the grammar
- **THEN** lookup raises `InvalidAgentNameError` before filesystem access, carrying the name without a path and escaping control characters in the diagnostic

#### Scenario: Require exact filename spelling

- **WHEN** only `Coder.toml` exists and the caller requests `coder`
- **THEN** lookup raises `UnknownAgentError` with the name `coder` and the expected lowercase path, including on a case-insensitive filesystem

#### Scenario: Report a dangling symlink on named lookup

- **WHEN** the exact filename exists as a dangling symlink
- **THEN** lookup raises `AgentDefinitionError` with the symlink path, no field, and a diagnostic identifying the dangling symlink

#### Scenario: Follow a symlink managed by the user

- **WHEN** `reviewer.toml` is a symlink to a valid definition outside the configuration root
- **THEN** lookup and enumeration load it under the name `reviewer`

### Requirement: Validate declared fields without defaults

The loader SHALL require a nonblank description, a nonblank provider name, a nonblank model, a thinking level from `DEFAULT_THINKING_LEVELS`, a nonblank prompt file reference, a list of unique nonblank tool strings, and permission mode `prompt` or `auto`. It SHALL reject unknown keys and wrong types in every table. It SHALL preserve declared values without default substitution or prompt, provider, or tool resolution.

#### Scenario: Inspect a complete definition

- **WHEN** a valid definition declares the fields used in the Phase 1 fixtures
- **THEN** the result exposes the declared description, provider, model, thinking level, prompt reference, tools, and permission mode, preserving the prompt reference verbatim

#### Scenario: Preserve a provider name as written

- **WHEN** a valid definition declares `llm.provider = "Azure-Work"`
- **THEN** the result exposes the provider name exactly as declared, without agent-grammar rejection

#### Scenario: Declare zero tools

- **WHEN** a valid definition sets `tools.enabled = []`
- **THEN** the result contains an empty list

#### Scenario: Report a schema failure

- **WHEN** a definition omits a required field, supplies an invalid value, declares a `name` key, or includes inline prompt text
- **THEN** the requested operation fails with the file path and the dotted location of the invalid or missing field

### Requirement: Report file failures without side effects

The loader SHALL report malformed TOML, invalid UTF-8, and unreadable or inappropriate definition entries with a file diagnostic. It SHALL confirm each candidate resolves to a regular file before opening it. It SHALL operate without credentials, provider files, CLI startup, or shared settings access, and SHALL leave filesystem state unchanged.

#### Scenario: Inspect a directory containing a broken sibling

- **WHEN** a valid definition is present alongside malformed TOML, invalid UTF-8, a dangling symlink, an unreadable file, or a directory ending in `.toml`
- **THEN** enumeration fails with the broken entry's path and returns no partial collection
- **AND** named lookup of the valid definition succeeds

#### Scenario: Reject a non-regular entry before opening it

- **WHEN** an enumerated or requested `.toml` entry resolves to a FIFO, device, socket, or directory
- **THEN** the operation raises `AgentDefinitionError` with the entry path and no field without opening the entry

#### Scenario: Report an agents path that cannot be listed

- **WHEN** the agents path is a regular file or an unreadable directory
- **THEN** enumeration and valid named lookup raise `AgentDefinitionError` with the agents path and no field

#### Scenario: Report the first of several invalid entries

- **WHEN** multiple candidates fail validation
- **THEN** enumeration reports the earliest failing entry in sorted filename order without returning a partial collection

#### Scenario: Inspect without initializing or migrating shared settings

- **WHEN** the loader runs without provider files or credentials and shared configuration is absent or contains legacy settings
- **THEN** valid definitions load, absent shared configuration stays absent, and any legacy configuration remains byte-for-byte identical without a backup
