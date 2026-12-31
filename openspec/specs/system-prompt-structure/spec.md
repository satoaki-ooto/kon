# system-prompt-structure Specification

## Purpose

Defines deterministic system prompt structure: static and dynamic content separation, lossless string recovery, deterministic skill ordering, and Anthropic system-block rendering with static-block cache control.

## Requirements

### Requirement: Deterministic system prompt construction and recovery
The system prompt SHALL separate static content (base prompt, applicable tool guidelines, `AGENTS.md` content, and skills sorted by name) from dynamic content (enabled Git context, date formatted as `%A, %Y-%m-%d`, and working directory), join them deterministically in static-to-dynamic order for single-string consumers, and recover the boundary losslessly from the joined string.

#### Scenario: Filesystem discovery order changes
- **WHEN** skill directory traversal order differs between runs
- **THEN** the static prefix remains identical because discovered skills are sorted by name

#### Scenario: Only the minute changes
- **WHEN** the current time advances within the same day
- **THEN** the joined prompt remains identical because the date uses day precision

#### Scenario: Single-string provider or session header consumes the prompt
- **WHEN** a provider or the session header consumes the system prompt as one string
- **THEN** the static and dynamic parts are joined deterministically in static-to-dynamic order

#### Scenario: Saved prompt is split for block rendering
- **WHEN** a persisted or freshly built prompt is split into static and dynamic parts
- **THEN** the split recovers the boundary at the last environment marker, joining the parts reproduces the original string exactly, an absent marker or blank static part yields a single static block, and legacy prompts remain losslessly recoverable

### Requirement: Anthropic system prompt block rendering
Anthropic Messages API providers SHALL send the system prompt as a sanitized static text block with `cache_control: {"type": "ephemeral"}` followed by a sanitized dynamic text block when dynamic content is non-empty, keeping the total request within three cache breakpoints.

#### Scenario: Anthropic or Copilot-Anthropic renders the prompt
- **WHEN** Anthropic or Copilot-Anthropic builds a request from a system prompt with non-empty dynamic content
- **THEN** `system` contains a sanitized static text block carrying ephemeral cache control followed by a sanitized dynamic text block without cache control, and surrogate sanitization is applied consistently per block

#### Scenario: Dynamic content is empty
- **WHEN** the system prompt has no dynamic content
- **THEN** `system` contains only the sanitized static text block with ephemeral cache control

### Requirement: Anthropic history cache breakpoints
Anthropic-family providers SHALL mark only the final user-role entry of a normal request. When the final message is a request-only `InstructionMessage`, they SHALL additionally mark the nearest user-role entry preceding it, using the same rendering as a final-entry marker, so the serialized history through that entry equals the previous request that ended there. Total `cache_control` breakpoints SHALL NOT exceed three.

#### Scenario: Instruction after a STOP turn preserves exact serialized history
- **WHEN** a request `[U1, A1, U2]` is followed by `[U1, A1, U2, A2, InstructionMessage]`
- **THEN** converted entries through `U2` deep-equal the first request's converted entries, including `cache_control`, and `U1` is serialized identically in both

#### Scenario: Prefix stays exact across many turns
- **WHEN** several normal turns precede an instruction request
- **THEN** every entry before the previous tail is serialized identically to the previous request

#### Scenario: Dropped assistant entry
- **WHEN** the assistant entry before the instruction converts to empty content and is omitted
- **THEN** the nearest preceding user-role entry is marked and its serialization matches the previous request

#### Scenario: Normal requests are unchanged
- **WHEN** the final message is not an `InstructionMessage`
- **THEN** only the final user-role entry carries `cache_control`

#### Scenario: Breakpoint ceiling
- **WHEN** any Anthropic-family request is built
- **THEN** it carries at most three breakpoints: the static system block, the previous tail, and the instruction
