## MODIFIED Requirements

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
