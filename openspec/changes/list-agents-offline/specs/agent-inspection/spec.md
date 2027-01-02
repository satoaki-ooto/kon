## ADDED Requirements

### Requirement: List user-wide agent definitions offline

The CLI SHALL validate and render the complete user-wide agent list before writing success output. Both formats SHALL order entries by ascending filename-derived name.

#### Scenario: Human-readable and JSON output

- **WHEN** valid reviewer and coder definitions are created in reverse name order
- **THEN** `kon agent list` exits 0 and shows coder followed by reviewer with their declared descriptions
- **AND** `kon agent list --json` exits 0 and its entire stdout parses as a single array in the same order, with exactly two string fields per entry, `name` and `description`

#### Scenario: Empty or missing directory

- **WHEN** the user-wide agents directory is empty or absent
- **THEN** JSON stdout is `[]` and the command exits 0 without creating the directory

#### Scenario: Project-local definitions

- **WHEN** same-name definitions are added or edited in cwd `.kon/agents/`
- **THEN** output in both modes is unchanged

#### Scenario: Discovery fails

- **WHEN** a malformed candidate follows a valid candidate or the agents directory cannot be read
- **THEN** both modes exit 1 with a safe diagnostic on stderr and empty stdout
- **AND** the diagnostic identifies an agent discovery or definition failure without including raw definition values, including a synthetic marker supplied as an invalid field value

#### Scenario: Inspection and startup arguments are mixed

- **WHEN** the invocation mixes startup and inspection arguments, including `--insecure-skip-verify agent list`, `-c agent list`, `--api-key SYNTHETIC agent list`, `agent list --api-key SYNTHETIC`, and `agent list --api-key=SYNTHETIC`
- **THEN** it exits 2 before runtime effects, prints a safe usage diagnostic on stderr, and leaves stdout empty
- **AND** neither stream contains the synthetic value

#### Scenario: Fresh process lists agents offline

- **WHEN** a fresh process lists valid definitions with an isolated home and no provider files
- **THEN** listing succeeds without reading or resolving credentials, refreshing tokens, calling models, creating a session, or writing shared configuration
- **AND** with legacy settings present, the settings remain byte-identical and no backup is created

#### Scenario: Existing startup paths

- **WHEN** existing startup commands are exercised
- **THEN** normal startup dispatches to the TUI, headless `-p agent` receives `agent`, bare `-p` reads stdin, and existing resume and prompt checks retain their behavior
