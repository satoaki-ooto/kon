## ADDED Requirements

### Requirement: User-wide lookup preserves connection identity

The loader SHALL read only the requested `providers/<name>.toml` under `get_config_dir()`, using the filename stem as the connection name. It SHALL validate the requested name as one safe filename stem before filesystem access and SHALL NOT discover providers from the working directory.

#### Scenario: Two connections share one implementation

- **WHEN** `azure-work` and `azure-test` each define `azure-ai-foundry` with different connection metadata
- **THEN** each lookup returns its own name and metadata, and renaming a definition makes the old name unavailable

#### Scenario: Configuration root and working directory disagree

- **WHEN** XDG configuration is set or the home-directory default applies, and cwd contains a same-name definition or a cwd-only definition
- **THEN** the same-name lookup returns the user-wide definition and the cwd-only lookup fails

#### Scenario: Requested name is unsafe

- **WHEN** the requested name contains traversal, a path separator, or an absolute or drive-qualified path
- **THEN** lookup fails before filesystem access

#### Scenario: An unrelated definition is malformed

- **WHEN** a valid connection is requested alongside an unrelated malformed TOML file
- **THEN** the valid connection is returned

### Requirement: User-configured links are followed

Lookup SHALL follow symlinks for the user-configured providers directory and selected file, including targets outside the configuration root. It SHALL read only regular selected-file targets and SHALL omit resolved paths from diagnostics.

#### Scenario: A configured link points outside the configuration root

- **WHEN** the user-wide providers directory or selected definition is a symlink to an external directory or regular file, including inside a repository
- **THEN** lookup reads the selected regular file through the link and returns the requested stem as the connection name

#### Scenario: A configured link is dangling

- **WHEN** the providers directory or selected definition is a dangling symlink
- **THEN** lookup raises `ProviderConnectionError` identifying an unknown connection without disclosing the resolved path

#### Scenario: The selected target is not a regular file

- **WHEN** the selected path directly or through a symlink refers to a FIFO, directory, or other nonregular file
- **THEN** lookup raises `ProviderConnectionError` without blocking, reading the target contents, or reporting the resolved path

### Requirement: Provider metadata is validated before return

The loader SHALL require an explicit string `type` in `PROVIDER_API_BY_NAME`. It SHALL require an absolute HTTP(S) endpoint with a host and no embedded user information when an endpoint is supplied. It SHALL require that endpoint for Azure, and SHALL reject a configured endpoint for Copilot. It SHALL reject unsupported fields.

#### Scenario: Endpoint metadata is invalid

- **WHEN** Azure has no endpoint or any connection supplies an endpoint that violates the URL rules
- **THEN** lookup fails with a base_url diagnostic

#### Scenario: Copilot defines an endpoint

- **WHEN** a Copilot definition includes `base_url`, even if it is a valid URL
- **THEN** lookup fails with a `base_url` diagnostic explaining that Copilot derives its endpoint from OAuth credentials

### Requirement: Authentication references match the implementation

The loader SHALL accept omitted auth for `openai-codex`, `github-copilot`, and `xai`. For other registered implementations it SHALL require an auth table with `type = "api_key"`, `source = "env"`, and `key` matching `[A-Za-z_][A-Za-z0-9_]*`. It SHALL reject incompatible auth forms.

#### Scenario: Definition is valid without credentials

- **WHEN** the Codex OAuth-only definition is loaded without login or an Azure definition is loaded with a valid reference to an unset environment variable
- **THEN** validated metadata is returned with the configured connection name and any endpoint and environment reference intact

#### Scenario: A local endpoint has no credential reference

- **WHEN** an API-key implementation specifies a loopback endpoint and omits its auth table
- **THEN** lookup fails with an `auth` diagnostic

#### Scenario: Selected definition is missing or invalid

- **WHEN** the connection is unknown, or the selected definition contains malformed TOML, missing required fields, absent or unknown type, or invalid endpoint or auth metadata
- **THEN** lookup fails with the connection name and an actionable field or definition diagnostic, with no fallback and no raw invalid values or parser excerpts

### Requirement: Loader results and errors have a stable contract

The loader SHALL return exactly `name`, `type`, `base_url`, and `auth`. An omitted endpoint or built-in OAuth auth reference SHALL be represented by `None`. An environment auth reference SHALL contain exactly `type`, `source`, and `key`. The loader SHALL raise `ProviderConnectionError` for lookup and validation failures.

#### Scenario: Selected file cannot be read or decoded

- **WHEN** the selected file is unreadable or its bytes are not valid UTF-8
- **THEN** the loader raises `ProviderConnectionError` with the connection name and a diagnostic identifying the read or UTF-8 decoding failure

#### Scenario: Unknown field names or values contain synthetic sensitive markers

- **WHEN** an unknown top-level field or unknown auth field contains synthetic sensitive markers in its key and value
- **THEN** the loader raises `ProviderConnectionError` and identifies the top-level or auth table using a generic field label without including any of the markers

### Requirement: Inspection has no runtime side effects

The loader SHALL perform offline metadata inspection without reading credential environment values or token stores, refreshing OAuth, constructing live providers, calling a model, creating sessions, or modifying files.

#### Scenario: Inspection succeeds or fails

- **WHEN** the loader inspects a valid definition or rejects an invalid definition
- **THEN** credential and runtime operations are never invoked, files are unchanged, and synthetic sensitive values are absent from diagnostics
