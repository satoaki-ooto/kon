# system-prompt-lifecycle Specification

## Purpose

Defines the session-reset system prompt lifecycle: one context reload and prompt build per reset applied identically to the session header and the active agent, with verbatim restore on resume.

## Requirements

### Requirement: One system prompt per session reset
On `/new`, `/clear`, and successful `/handoff`, the system SHALL reload project context once, build the system prompt once, and apply the identical context and prompt to both the new session's persisted header and the active agent. On `/resume` and session load, the system SHALL restore the saved header prompt verbatim when present.

#### Scenario: Project instructions or Git state change before a reset
- **WHEN** project instructions (`AGENTS.md`) or Git state change before `/new`, `/clear`, or a successful `/handoff`
- **THEN** one fresh context load and prompt build supply the agent, runtime context, and session header throughout UI reset and persistence

#### Scenario: Project context changes again before resume
- **WHEN** project context changes after a reset and the session is later resumed
- **THEN** the agent uses the exact saved prompt from the session header

#### Scenario: Handoff fails before the switch point
- **WHEN** handoff prompt generation or either session save fails
- **THEN** the source agent keeps its previous prompt and context, runtime and agent stay on the source session, and the source has no `handoff_forward_link`; a destination file already saved may remain on disk as `session-handoff` specifies
