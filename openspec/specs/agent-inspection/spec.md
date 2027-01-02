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

### Requirement: Inspect one user-wide agent offline

The CLI SHALL support `kon agent get NAME`, `kon agent get NAME --json`, and `kon agent get --json NAME`. It SHALL load the selected user-wide agent, then validate its declared user-wide connection, and prepare the complete response before writing stdout. A failed agent lookup SHALL end inspection before connection lookup. Inspection SHALL leave configuration and session state unchanged and SHALL never fall back to another agent, connection, or shared default.

#### Scenario: Successful human-readable and JSON inspection

- **WHEN** a valid reviewer definition declares a supported named connection and the tools `["read", "grep", "find"]`
- **THEN** each accepted invocation exits 0 with empty stderr
- **AND** JSON stdout is one line that parses in full as one object with exactly these top-level keys in order: `name`, `description`, `llm`, `system_prompt`, `tools`, and `permissions`
- **AND** `llm` is an object with exactly `provider`, `model`, and `thinking_level` in that order, and `system_prompt`, `tools`, and `permissions` are objects with exactly one key each: `file`, `enabled`, and `mode`, respectively
- **AND** each leaf is its declared string value except the `enabled` array within `tools`, which preserves declared tool order and is `[]` when no tools are enabled
- **AND** text stdout shows the same fields in the same order, one line per field with the dotted key, a tab, and the escaped value using list's text escaping
- **AND** text joins tool names with a comma and a space and leaves the value empty for an empty tool list
- **AND** stdout contains only the requested data, with no help, decorations, prompt contents, connection type, base URL, or authentication metadata

#### Scenario: Named connections share an implementation

- **WHEN** two agents declare the same model and use different named connections of the same supported implementation type
- **THEN** each inspection reports its own declared connection name in `llm.provider`

#### Scenario: The referenced prompt file is absent

- **WHEN** the declared Markdown prompt target does not exist
- **THEN** both formats return the prompt reference exactly as declared, subject to output escaping, without resolving, checking, or reading the target

#### Scenario: Only the selected user-wide definition applies

- **WHEN** a valid user-wide selection has a malformed unrelated agent alongside it or same-name definitions in the cwd
- **THEN** inspection succeeds with the selected user-wide data
- **AND** when the requested agent or connection exists only in the cwd, inspection fails as an unknown agent or connection

#### Scenario: Agent or connection lookup fails

- **WHEN** the supplied name is malformed, the agent is unknown, the selected definition is invalid or unreadable, the agents directory cannot be read, or the connection is unknown, invalid, or of an unsupported type
- **THEN** both formats exit 1 with empty stdout and a diagnostic on stderr
- **AND** a malformed name produces only the category `Invalid agent name`, an unknown agent is identified by category and escaped name, and a definition failure is identified by category and escaped path only
- **AND** connection failures use a category and the escaped safe loader diagnostic, which may identify the connection by name
- **AND** raw parser errors, configuration field values, and exception tracebacks are excluded
- **AND** a selected definition containing inline prompt text fails as an invalid definition

#### Scenario: Inspection usage is invalid

- **WHEN** the invocation has no inspection subcommand, an unknown subcommand, a missing name, extra names, an unsupported flag, or duplicate `--json`
- **THEN** it exits 2 with empty stdout and a stderr usage line covering both `list` and `get`, before either lookup
- **AND** the diagnostic omits argument values

#### Scenario: Flag-like arguments cannot be names

- **WHEN** a token after `get` starts with `-` and is anything other than exactly `--json`, including `-x`, `--api-key=SECRET`, `-h`, `--json=…`, and `--`
- **THEN** inspection treats it as an unsupported flag and exits 2 with the safe usage line and empty stdout before either lookup
- **AND** only tokens that do not start with `-` are eligible for name validation

#### Scenario: Inspection and startup arguments are mixed

- **WHEN** startup options precede the adjacent command words `agent get`, or startup options are supplied to `agent get`
- **THEN** it exits 2 before lookup or runtime effects with empty stdout and a fixed diagnostic on stderr
- **AND** neither stream contains a synthetic credential supplied in argv

#### Scenario: Both formats work without credentials or login

- **WHEN** a fresh process uses text or JSON inspection with valid API-key or OAuth connection metadata and no API key or login
- **THEN** inspection succeeds offline
- **AND** successful and failing inspection never reads or resolves API keys or tokens, refreshes OAuth, makes model requests, creates sessions, or writes shared configuration
- **AND** existing settings remain byte-identical and no backup is created
- **AND** neither stream exposes synthetic secret markers in invalid agent field values, invalid provider values such as `base_url` or `auth.key`, or rejected credential arguments

#### Scenario: List and get coexist with startup

- **WHEN** list and get are exercised against the same valid fixtures in both formats
- **THEN** each command preserves its respective output contract and cwd isolation
- **AND** existing TUI and headless invocations retain their dispatch, including prompt or resume arguments whose value is `agent`
