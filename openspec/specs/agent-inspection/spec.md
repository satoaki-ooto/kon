# agent-inspection Specification

## Purpose

List user-wide agent definitions from the CLI before any session starts. `kon agent list` and `kon agent list --json` report the name and description of every validated definition under the `agents` directory of the user configuration root, ordered by filename-derived name, without accessing runtime settings, credentials, or providers, and fail safely with no partial output when a definition is invalid.

## Requirements

### Requirement: List user-wide agent definitions offline

The CLI SHALL validate and render the complete user-wide agent list before writing success output. Both formats SHALL order entries by ascending filename-derived name.

#### Scenario: Human-readable and JSON output

- **WHEN** valid reviewer and coder definitions are created in reverse name order
- **THEN** `kon agent list` exits 0 and shows coder followed by reviewer with their declared descriptions
- **AND** text output uses one line per agent with a tab between the name and description, and escapes tabs, newlines, and control characters in descriptions
- **AND** `kon agent list --json` exits 0 and its entire stdout parses as a single array in the same order, with exactly two string fields per entry, `name` and `description`

#### Scenario: Descriptions contain control characters or backslashes

- **WHEN** a definition's description contains a tab, newline, carriage return, escape character, or literal backslash
- **THEN** text output contains one row for that agent, and represents those characters as the literal sequences `\t`, `\n`, `\r`, `\x1b`, and `\\`, respectively
- **AND** other C0 and C1 controls and DEL use lowercase `\xhh` escapes, and JSON retains the original description when decoded

#### Scenario: Empty or missing directory

- **WHEN** the user-wide agents directory is empty or absent
- **THEN** JSON stdout is `[]` and the command exits 0 without creating the directory
- **AND** text mode exits 0 with empty stdout and leaves the directory as it was

#### Scenario: Project-local definitions

- **WHEN** same-name definitions are added or edited in cwd `.kon/agents/`
- **THEN** output in both modes is unchanged

#### Scenario: Discovery fails

- **WHEN** a malformed candidate follows a valid candidate or the agents directory cannot be read
- **THEN** both modes exit 1 with a safe diagnostic on stderr and empty stdout
- **AND** the diagnostic identifies an agent discovery or definition failure without including raw definition values, including a synthetic marker supplied as an invalid field value, and escapes control characters in any displayed location

#### Scenario: Inspection and startup arguments are mixed

- **WHEN** the invocation mixes startup options with the adjacent inspection command words, including `--insecure-skip-verify agent list`, `-c agent list`, `--version agent list`, `--api-key SYNTHETIC agent list`, `agent list --api-key SYNTHETIC`, and `agent list --api-key=SYNTHETIC`
- **THEN** it exits 2 before runtime effects, prints a safe usage diagnostic on stderr, and leaves stdout empty
- **AND** neither stream contains the synthetic value

#### Scenario: Fresh process lists agents offline

- **WHEN** a fresh process lists valid definitions with an isolated home and no provider files
- **THEN** listing succeeds without reading or resolving credentials, refreshing tokens, calling models, creating a session, or writing shared configuration
- **AND** with legacy settings present, the settings remain byte-identical and no backup is created

#### Scenario: Existing startup paths

- **WHEN** existing startup commands are exercised
- **THEN** normal startup dispatches to the TUI, headless `-p agent` receives `agent`, bare `-p` reads stdin, and existing resume and prompt checks retain their behavior
- **AND** `-p agent -m list` passes prompt `agent` and model `list` to headless execution, while `-r agent -m list` passes resume ID `agent` and model `list` to the TUI
