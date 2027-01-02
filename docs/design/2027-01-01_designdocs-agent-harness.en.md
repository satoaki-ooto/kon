# Running named agents in kon

| Item | Details |
| --- | --- |
| Status | Design proposal, pending implementation (2027-01-01) |
| Starting point | [Issue #3 — Impact analysis for splitting model and system prompt settings out of config.toml](https://github.com/satoaki-ooto/kon/issues/3) |
| Baseline | [main at f737adb](https://github.com/satoaki-ooto/kon/tree/f737adbb9770e130c29cc148e70ad99e93b72930) |
| Related design | [Compaction and prompt prefix caching](https://github.com/satoaki-ooto/kon/blob/f737adbb9770e130c29cc148e70ad99e93b72930/docs/design/2026-12-29_designdocs-compaction-and-prefix-cache.md) · [#39](https://github.com/satoaki-ooto/kon/issues/39) · [#40](https://github.com/satoaki-ooto/kon/issues/40) |
| Proposed milestone | Agent Harness for standalone kon. Integration with pdk is a separate project. |

# Background

A [Harness Paddock](https://github.com/satoaki-ooto/harness-paddock) role ties an assignment to the arguments and instructions used to launch an agent. Today, kon keeps the model and base instructions in shared settings. The caller has to account for differences between roles every time it starts kon. If the first user message is the only place that describes the role, compaction can later summarize those instructions along with the conversation.

The model influences how well an agent can perform its role. Daily or weekly usage limits can also force a model change in the middle of a task. Each agent should define its preferred setup, and users should be able to override it at startup or while working.

[Issue #3](https://github.com/satoaki-ooto/kon/issues/3) began as a proposal to split `config.toml`. Startup, tool selection, approvals, and session lookup currently depend on shared settings or the current working directory (cwd). Consider a developer who implements a change, then reviews it in the same repository. The next time they run `-c`, kon has no way to tell which role they want to resume. Splitting the file alone would leave that ambiguity in place.

# Project goal

**Each run of kon executes one named, user-defined agent.** In the same repository, a `coder` and a `reviewer` can use different models, instructions, tools, and approval settings. Users can resume each conversation independently.

# Expected impact

- **Continuity.** Start `coder`, then `reviewer`, then run `kon --agent coder -c` in the same directory. The last command returns to the coding conversation.
- **Predictable capabilities.** If `reviewer` allows three tools, kon exposes those three tools to the model even when the shared configuration gains more. Adding a tool requires an explicit request.
- **Recovery from usage limits.** Users can switch models and connections while keeping the agent's identity, instructions, and history.
- **External integration.** Two CLI commands let callers discover agents and inspect their definitions as JSON without connecting to an LLM or parsing TOML themselves.

# Scope

1. **Every run requires an agent name.** With `-r`, kon can read that name from the session. There is no implicit default agent, special treatment for `default.toml`, or separate execution path for an unnamed agent. The sample `coder` definition covers the existing general-purpose workflow.
2. **Each agent declares its capabilities.** The definition specifies a provider, model, thinking level, agent prompt, tools, and permissions. Changes to shared settings cannot grant new tools. Users can explicitly add capabilities at startup.
3. **One session belongs to one agent.** Session schema v3 records the owning agent and its runtime state. Users can continue working as that agent when models or quotas change. A conversation cannot be reassigned to another agent.
4. **Users own the configuration files.** CLI and TUI changes affect runtime state and the session. They leave the agent's TOML file and shared defaults untouched.

Deliverables include JSON output for `kon agent list` and `kon agent get`, a TUI that offers only configured providers, working definitions under `examples/`, and instructions for using them.

# Non-goals

| Out of scope | Rationale and assumptions |
| --- | --- |
| Changes to pdk, launch tests through Herdr, workflows, subagents, and inter-agent communication | Standalone kon is the deliverable. A separate milestone will cover pdk integration. |
| Project-specific agents or providers and inheritance between agents | Users manage their definitions locally. Existing `AGENTS.md` files and skills carry project conventions. |
| Per-agent skill selection and additional sandboxing | The main reason to filter skills is to reduce initial context size. Discovery and registration keep their existing behavior for now. |
| Multiple OAuth accounts, direct fnox calls, and arbitrary credential commands | Existing OAuth support and environment variables cover the MVP. |
| Externalizing the model catalog, pruning provider implementations, and automatic model switching | Keep the current catalog and implementations. Users choose when to switch models. |
| Switching agents inside the TUI, cross-agent handoff, and a dedicated session viewer | Use `kon -r` to resume another agent in a new process. Users can inspect existing JSONL directly. |
| Automatic migration of old settings or sessions, `kon init`, and `kon agent validate` | This is a pre-rollout change with no backward compatibility requirement. Provide examples and validate inputs at startup. |
| Redesigning headless approvals | The primary pdk workflow uses an interactive TUI inside a Herdr pane. The existing `-p` behavior is documented below. |

# Overview

```bash
kon agent list --json                  # Discover agents before launch
kon --agent coder                      # Start implementing in a new conversation
kon --agent reviewer                   # Review in the same working directory
kon --agent coder -c                   # Return to the latest coder conversation
kon -r abc123                          # Resume using the saved agent identity
```

The following components share responsibility for this workflow.

| Owner | Responsibilities |
| --- | --- |
| User | Manage local agents, providers, Markdown prompts, and credentials. Decide when to change definitions. |
| pdk | Select an agent, manage the workflow, supply the task and completion criteria, and handle verdicts, gates, and the ledger. |
| Herdr | Manage workspaces, tabs, and panes. Launch and observe processes. |
| kon | Resolve definitions, connect to models, assemble prompts, enforce tool and approval settings, and persist and resume sessions. |

The primary pdk and Herdr workflow runs the interactive TUI in a pane. This milestone is complete when kon can launch and resume agents on its own, and callers can inspect definitions through JSON. Task-specific instructions and orchestration can stay in pdk.

## Map of changes

### Component boundaries before and after the change

**Before.** The caller supplies model selections and role instructions. kon starts from shared settings and looks up the latest session by cwd.

![Shared settings and session lookup by working directory](images/agent-harness-before.en.png)

<details>
<summary>Reproducible source (Graphviz DOT)</summary>

```dot
digraph kon {
  graph [rankdir=LR, bgcolor="white", pad=0.2, nodesep=0.32, ranksep=0.58, dpi=155]
  node [shape=box, style="filled,rounded", fontname="DejaVu Sans", fontsize=13, margin="0.19,0.12", color="#7291A8", fillcolor="#EFF4F9", fontcolor="#102D45"]
  edge [color="#547189", arrowsize=0.72, fontname="DejaVu Sans", fontsize=11, fontcolor="#32526B"]
  U [label="User or caller\nModel, role instructions, task"]
  C [label="config.toml\nModel, prompt, tools, approvals"]
  K [label="kon\nLoad shared settings"]
  P [label="Built-in provider\nConnection and authentication"]
  S [label="Session v1 / v2\nLookup by cwd", shape=cylinder]
  { U C } -> K
  K -> { P S }
}
```

</details>

<details>
<summary>Equivalent Mermaid diagram</summary>

```mermaid
flowchart LR
    C["config.toml<br/>Model, prompt, tools, approvals"] --> K["kon<br/>Load shared settings"]
    U["User or caller<br/>Model, role instructions, task"] --> K
    K --> P["Built-in provider<br/>Connection and authentication"]
    K --> S[("Session v1 / v2<br/>Lookup by cwd")]
    classDef shared fill:#EFF4F9,stroke:#57748D,color:#102D45
    class C,U,K,P,S shared
```

</details>

**After.** Green highlights the changed boundaries. An agent definition selects a named connection, and each session records its agent name. Existing provider implementations continue to handle API-specific communication and authentication.

![Agent definitions, named connections, and session v3](images/agent-harness-after.en.png)

<details>
<summary>Reproducible source (Graphviz DOT)</summary>

```dot
digraph kon {
  graph [rankdir=LR, bgcolor="white", pad=0.2, nodesep=0.32, ranksep=0.58, dpi=155]
  node [shape=box, style="filled,rounded", fontname="DejaVu Sans", fontsize=13, margin="0.19,0.12", color="#7291A8", fillcolor="#EFF4F9", fontcolor="#102D45"]
  edge [color="#547189", arrowsize=0.72, fontname="DejaVu Sans", fontsize=11, fontcolor="#32526B"]
  U [label="User or future pdk integration\nAgent name, task, overrides"]
  C [label="config.toml\nShared settings"]
  L [label="Existing provider implementation\nCatalog, transport, OAuth"]
  node [color="#148373", fillcolor="#DCF6EF", fontcolor="#08493F", penwidth=1.5]
  A [label="Agent definition and Markdown\nRole, model, tools, approvals"]
  K [label="kon\nResolve agent"]
  P [label="Named provider\nEndpoint and credential reference"]
  S [label="Session v3\nLookup by cwd and agent", shape=cylinder]
  { U A C } -> K
  K -> P -> L
  K -> S
}
```

</details>

<details>
<summary>Equivalent Mermaid diagram</summary>

```mermaid
flowchart LR
    U["User or future pdk integration<br/>Agent name, task, overrides"] --> K["kon<br/>Resolve agent"]
    C["config.toml<br/>Shared settings"] --> K
    A["Agent definition and Markdown<br/>Role, model, tools, approvals"] --> K
    K --> P["Named provider<br/>Endpoint and credential reference"]
    P --> L["Existing provider implementation<br/>Catalog, transport, OAuth"]
    K --> S[("Session v3<br/>Lookup by cwd and agent")]
    classDef shared fill:#EFF4F9,stroke:#57748D,color:#102D45
    classDef changed fill:#DCF6EF,stroke:#148373,color:#08493F,stroke-width:2px
    class U,C,L shared
    class K,A,P,S changed
```

</details>

### Session lookup and startup flow

With `-c`, kon starts a new session if no matching session exists. An unresolved ID, corrupt data, or an ownership mismatch is an error. A failed launch leaves existing conversations intact.

![Success and error paths for resuming by recency or by ID](images/agent-harness-resume.en.png)

<details>
<summary>Reproducible source (Graphviz DOT)</summary>

```dot
digraph kon {
  graph [rankdir=TB, bgcolor="white", pad=0.2, nodesep=0.32, ranksep=0.58, dpi=155]
  node [shape=box, style="filled,rounded", fontname="DejaVu Sans", fontsize=13, margin="0.19,0.12", color="#7291A8", fillcolor="#EFF4F9", fontcolor="#102D45"]
  edge [color="#547189", arrowsize=0.72, fontname="DejaVu Sans", fontsize=11, fontcolor="#32526B"]
  C [label="--agent coder -c\nFind the latest coder session in cwd"]
  R [label="-r ID\nIdentify the saved agent"]
  N [label="Start fresh\nRead defaults from the agent definition"]
  V [label="Validate the session\nCheck v3, ownership, and agent definition"]
  E [label="Stop with an error\nPreserve the original session", fillcolor="#FFF1E8", color="#C57949"]
  S [label="Restore runtime state\nand the saved system prompt"]
  K [label="Apply explicit CLI overrides\nResolve credentials for the selected connection"]
  OK [label="Start or resume\nOne agent per session", fillcolor="#DCF6EF", color="#148373"]
  C -> N [label="No match"]
  C -> V [label="Found"]
  R -> V [label="Found"]
  R -> E [label="Unknown or ambiguous"]
  V -> E [label="Invalid or mismatched"]
  V -> S [label="Valid"]
  N -> K
  S -> K
  K -> OK [label="Success"]
  K -> E [label="Config or auth error", constraint=false]
}
```

</details>

<details>
<summary>Equivalent Mermaid diagram</summary>

```mermaid
sequenceDiagram
    participant U as Caller
    participant K as kon
    participant S as Session store
    participant D as Agent and provider definitions
    U->>K: --agent coder -c or -r ID
    K->>S: Find latest by cwd and agent, or look up ID
    alt No matching session for -c
        K->>D: Load the coder definition
        K->>K: Apply explicit CLI overrides to the definition
    else Valid v3 session found
        S-->>K: Owner, state, saved system prompt
        K->>D: Check that the owning agent still exists
        K->>K: Apply explicit CLI overrides to saved state
    else Unknown ID, ownership mismatch, or corrupt data
        K-->>U: Exit with an error
    end
    opt Startup can proceed
        K->>D: Resolve credentials for the selected connection
        K-->>U: Start or resume only on success
    end
```

</details>

# Detailed design

This document defines behavior, constraints, and acceptance criteria. Configuration keys, the names of new CLI options, exact JSON structures, and the division into phases and sub-issues are proposals. Each OpenSpec Change will specify its internal design and implementation steps.

## Configuration files and identifiers

The configuration root is `$XDG_CONFIG_HOME/kon` or, if unset, `~/.config/kon`. kon loads agent and provider definitions exclusively from the user's configuration root. It skips repository-local `.kon/` directories and continues to discover `AGENTS.md` and `.agents/skills/` as before.

| File | Responsibility |
| --- | --- |
| `config.toml` | Shared instructions, Git context, UI, notifications, compaction, timeouts, loop limits, and similar settings |
| `agents/<name>.toml` | Role description, default model settings, prompt reference, allowed tools, and approval mode |
| `providers/<name>.toml` | Connection details, authentication method, and mapping to an existing provider implementation |
| `prompts/*.md` | Agent instructions. Multiple agents may reference the same file. |
| `sessions/` | Append-only JSONL for v3 sessions, including the owning agent |

The filename without its extension determines the agent or provider name. The TOML file has no duplicate `name` field. Renaming a file changes its identifier. The previous name does not become an alias.

### Example agent definitions

`agents/coder.toml`

```toml
description = "Implement the planned changes and verify them with tests."

[llm]
provider = "codex"
model = "gpt-5.6-sol"
thinking_level = "high"

[system_prompt]
file = "prompts/coder.md"

[tools]
enabled = ["read", "edit", "write", "bash", "grep", "find"]

[permissions]
mode = "prompt"
```

`agents/reviewer.toml`

```toml
description = "Review the diff and report bugs and regressions with supporting evidence."

[llm]
provider = "azure-work"
model = "review-deployment"
thinking_level = "medium"

[system_prompt]
file = "prompts/reviewer.md"

[tools]
enabled = ["read", "grep", "find"]

[permissions]
mode = "prompt"
```

Replace the example name `review-deployment` with a model or deployment available on the selected connection. If a required agent setting is missing, kon reports the missing field and never fills it implicitly from shared settings. The proposal makes `description` mandatory so that people and orchestrators can choose an agent. It stays out of the instructions sent to the model.

### Example provider definitions

`providers/codex.toml`

```toml
type = "openai-codex"
```

`providers/azure-work.toml`

```toml
type = "azure-ai-foundry"
base_url = "https://example.services.ai.azure.com"

[auth]
type = "api_key"
source = "env"
key = "AZURE_WORK_API_KEY"
```

Even an OAuth-only connection needs a provider definition. Here, `azure-work` is the user-defined connection name and `azure-ai-foundry` is the existing implementation type. Agent definitions, the CLI, and sessions use the connection name. The `/model` picker lists only configured connections and distinguishes connections of the same type by name. The existing model catalog and provider implementations handle model lookup and API selection. If another connection offers a model with the same name, kon still honors the explicitly selected connection.

- **API keys.** Read the key from the specified environment variable. If it is unset, report the required variable name and stop. Never substitute a key from another connection. Users can inject variables with fnox or another external tool. Keep key values out of agent definitions, sessions, listings, and errors.
- **OAuth.** Use the existing login and token refresh mechanisms. In the MVP, all connection names of the same type share a single set of OAuth credentials. Separate names do not isolate accounts.
- **Provider-specific behavior.** kon continues to resolve Copilot endpoints, format requests for each API, process streams, and control caching. Users do not need to describe this logic in TOML.

Environment variables separate credential storage from agent configuration. Child processes can still inherit those variables. The current [Bash tool](https://github.com/satoaki-ooto/kon/blob/f737adbb9770e130c29cc148e70ad99e93b72930/src/kon/tools/bash.py) inherits its parent's environment. When granting an agent access to `bash`, limit the keys passed to the process.

## Prompt composition

| Layer | Example | Lifetime |
| --- | --- | --- |
| Shared system prompt | Keep responses concise, format paths consistently, and explain where to find sessions and skills. | Baseline instructions for all agents |
| Agent prompt | When reviewing, cite evidence and locations. Leave the code unchanged. | The agent's role throughout the conversation |
| Task prompt | “Check PR #98 against the acceptance criteria for Issue #40 and report the results to pdk.” | One assignment from the user or pdk |

The current baseline instructions cover editing code and creating files. Moving these instructions to `coder` avoids encouraging a read-only `reviewer` to edit files. Keep the shared instructions short and write each agent's instructions once in an external Markdown file. Inline prompt text in TOML is invalid.

For example, `prompts/reviewer.md` could contain the following instructions.

```markdown
Look for bugs and regressions introduced by the change.
For each finding, include the conditions needed to reproduce it, its impact,
and the file and line number.
Do not edit the code. If you find no clear issues, say so.
```

The static portion includes shared instructions, the agent's role, guidelines for enabled tools, `AGENTS.md`, and skills sorted by name. The dynamic portion includes the date, cwd, and Git context. Keep role instructions out of repeated summaries of conversation history. Preserve [the generation and restoration rules from #40](https://github.com/satoaki-ooto/kon/blob/main/openspec/specs/system-prompt-lifecycle/spec.md) and the cache boundary for the static portion. OpenSpec will define the exact block structure.

## Startup and external interfaces

### Agent discovery

`kon agent list` and `kon agent get <name>` support both human-readable output and `--json`. Callers need no knowledge of where configuration files live. Both commands work without an API key or login and make no model calls, refresh no OAuth tokens, and create no sessions. On success, JSON output contains only the requested data, free of formatting decorations or help text.

Example output from `kon agent list --json`

```json
[
  {"name": "coder", "description": "Implement the planned changes and verify them with tests."},
  {"name": "reviewer", "description": "Review the diff and report bugs and regressions with supporting evidence."}
]
```

Example output from `kon agent get reviewer --json`

```json
{
  "name": "reviewer",
  "description": "Review the diff and report bugs and regressions with supporting evidence.",
  "llm": {"provider": "azure-work", "model": "review-deployment", "thinking_level": "medium"},
  "system_prompt": {"file": "prompts/reviewer.md"},
  "tools": {"enabled": ["read", "grep", "find"]},
  "permissions": {"mode": "prompt"}
}
```

### Startup commands

| Command | Expected behavior |
| --- | --- |
| `kon` | Show how to specify an agent and exit without starting one. |
| `kon --agent coder` | Start a new session from the current definition. |
| `kon --agent coder -c` | Resume the latest session for this cwd and agent. Start a new one if none exists. |
| `kon -c` | Report an error because the agent is unknown. Never pick up another agent's session. |
| `kon -r abc123` | Look up the ID or unique prefix within this cwd and resume as the saved agent. |
| `kon --agent coder -r abc123` | Resume only if `coder` owns the session. The explicit name serves as an ownership check. |
| `kon --agent coder -p "task"` | Run a single task with the specified agent. Keep the existing restriction against combining `-p` with either `-c` or `-r`. |

### Overrides and permissions

```bash
kon --agent coder --thinking high
kon --agent coder --provider azure-work --model review-deployment
kon --agent reviewer --extra-tools web_search,web_fetch
kon --agent coder -c --permission-mode prompt
```

- As a rule, model-related runtime settings also have CLI options. Distinguish omitted options from explicit values. Preserve all unspecified settings when applying a partial override. When authentication is required, use the credentials for the resulting provider selection.
- `--extra-tools` adds tools to the set this run would otherwise use and removes duplicates. Exclude shared `tools.enabled` and `tools.extra` settings. The `reviewer` example above exposes five tools after the addition.
- `prompt` asks for confirmation before actions that require approval. `auto` runs them without asking. Granting `bash` to an agent intended for read-only work lets it modify files through the shell. Tool selection provides no OS-level isolation.
- Changes through `/model`, the thinking level control, or `/permissions` must leave agent definitions and shared approval settings untouched. This includes the existing TUI code paths that write to shared settings.
- **Headless exception.** The existing `-p` mode has no approval UI and forces `auto` for the run. This behavior stays in place. The README must explain that `-p` lacks the safeguards of interactive `prompt` mode and distinguish it from a pdk launch in a pane.

## Session v3 and runtime state

Every new session uses schema v3 and requires an owning agent name. Keep the existing tree structure and append-only JSONL. The header and records on the active branch must suffice to restore the selected provider name, model, thinking level, effective tools, permissions, saved system prompt, and current compacted view. Credential values are never part of the restored state.

| Operation | Agent, model, and capabilities | Instructions and conversation |
| --- | --- | --- |
| Fresh start in a new process | Apply explicit CLI options to the current agent definition. | Read context, generate instructions, and start with an empty conversation. |
| `-c`, `-r`, or `/resume` for the same agent | Restore saved runtime state. Explicit CLI options take precedence at startup. | Restore the saved system prompt verbatim and continue from the current compacted view. |
| `/new` or `/clear` | Keep the current runtime state. | Reload context, generate instructions once, and start a new conversation. |
| Successful `/handoff` | Keep the current runtime state of the same agent. | Pass the handoff text to the new session, generate instructions once, and link the two sessions. |
| Failed `/handoff` | Keep the original agent and runtime state. | Stay in the original conversation. Never treat an unconfirmed handoff as complete. |

When kon regenerates instructions, the value stored in the new session must match the value sent to the model. Preserve the [design for #39 and #40](https://github.com/satoaki-ooto/kon/blob/main/docs/design/2026-12-29_designdocs-compaction-and-prefix-cache.md) for repeated compaction, retention of recent turns, acceptance of successful summaries only, and stream cleanup. Summarization and handoff must also retain tool definitions and limit retries. The switch to v3 ends the compatibility requirement for v1 and v2.

### Example and precedence rules

Suppose `coder` hit a usage limit during the previous session and switched from `codex` to `azure-work`. The approval mode was `auto` at exit. The table compares three commands run independently the next day from that same saved state.

| Command | Provider | Model | Permissions |
| --- | --- | --- | --- |
| `kon --agent coder` | `codex` | `gpt-5.6-sol` | `prompt` |
| `kon --agent coder -c` | `azure-work` | `review-deployment` | `auto` |
| `kon --agent coder -c --permission-mode prompt` | `azure-work` | `review-deployment` | `prompt` |

For a fresh start, precedence is `CLI > agent definition`. For a resume, it is `CLI > session > agent definition`. Only fields that are optional in the saved session may fall back to the definition. Report missing required information. The owning agent cannot be overridden.

**Operational note.** Runtime changes persist in the session even though the TOML file stays untouched. Resuming restores previously added tools and `auto` mode, even if the agent definition has since become more restrictive. Start a fresh session to avoid carrying those capabilities forward.

### When a session cannot be resumed

| Condition | Observable behavior |
| --- | --- |
| No match for `-c` | Start a new session for the specified agent. Ignore other agents' recent sessions. |
| Unknown or ambiguous `-r` ID, corrupt target, or v1 or v2 session | Explain the reason and stop. Never silently create a new session or fall back to an older candidate. |
| Agent deleted or renamed | Report the former name in the error. The saved prompt alone cannot recreate the agent. |
| CLI agent differs from the session owner | Refuse to resume and leave the original JSONL untouched. |
| The user selects another agent's session in `/resume` | Show the agent name and ID, keep the current conversation open, and explain how to restart with `kon -r <id>`. |
| Connection or required credentials cannot be resolved | Identify the unavailable connection. Never redirect the request to another provider automatically. |

## Impact on existing installations

This design introduces breaking changes to both configuration and sessions. Review existing invocations of `kon`, `kon -c`, and `--provider` that rely on built-in names. Users create agent, connection, and prompt files from the examples and add the agent name to their startup commands. The design makes no assumptions about preserving or converting old files. It introduces no automatic deletion of past sessions.

The current [session schema](https://github.com/satoaki-ooto/kon/blob/main/openspec/specs/session-schema/spec.md) covers only v1 and v2. The [session continuity specification](https://github.com/satoaki-ooto/kon/blob/main/openspec/specs/session-continuity/spec.md) handles mixed data. Update both for v3 in the corresponding OpenSpec Changes. Retain the tests that exercise two rounds of compaction, reload, and handoff.

## Key design decisions and trade-offs

The decisions below define the scope of this project. The last column proposes conditions that would warrant revisiting an assumption. They carry no commitment to implement additional features.

| Question | Decision | Scenario considered | Revisit when |
| --- | --- | --- | --- |
| Agent identity | Require a name at startup. Provide no default agent. | `coder` covers general use. Unnamed conversations would complicate the rules for `-c`. | A real workflow requires a launch path that cannot supply a name. |
| Definition location | Use only user-wide files. Derive names from filenames. | Personal connections and permissions can stay out of repositories. Renaming a file prevents resuming sessions under the old name. | Teams need to distribute definitions, or renames must preserve access to history. |
| Provider and model | Share connection settings. Let each agent select its model and thinking level. | Different roles benefit from different models. Users may need to switch models while keeping the same role after hitting a limit. | Maintaining model information for the same connection in multiple places becomes burdensome. |
| Keys and OAuth | Use environment variables and existing OAuth support. Keep provider names separate from types. | Personal and work connections of the same type share an OAuth account even if they have different names. | Users need simultaneous accounts or cannot allow child processes to inherit environment variables. |
| Prompt boundaries | Keep shared instructions short. Store agent prompts in external Markdown. Let the caller own the task. | Embedding the role in every task duplicates instructions and exposes them to summarization in long conversations. | Repeatedly missed updates to instructions shared across roles justify composing prompts from multiple files. |
| Tools and approvals | Let each agent declare its settings and allow explicit additions and changes through the CLI. | Adding a shared tool must never give a reviewer permission to edit files. Users can add web search for a specific run. | Enforced permission limits must also bind the caller. |
| Configuration and state lifetime | Treat definitions as read-only. Retain runtime state across new conversations in the same process. Prefer saved state on resume. | Users avoid repeatedly returning to a model that has hit its limit. Previously enabled `auto` mode and extra tools also return. | Permission revocation must apply immediately to existing sessions. |
| Session ownership | Assign each session to one agent. Resume another agent in a separate process. | This avoids running a planner's conversation with a coder's permissions. Users can inspect JSONL for past work. | A workflow requires explicit transfer of a conversation between agents. |
| `-c` and `-r` | Only a latest-session lookup with no match starts a new session. An explicit ID must resolve to the requested session. | Users can issue the same command on their first run. Callers that must continue a specific task can supply its ID. | A caller cannot retain IDs and must prevent a latest-session lookup from starting a new session. |
| Legacy data | Skip automatic configuration migration. Support only v3 sessions. | Before regular personal use begins, a simpler specification takes priority over continuity with old sessions. | Real data requires preservation. Reassess before beginning any destructive migration. |
| Integration order | Finish kon's public CLI first. Integrate pdk in a separate milestone. | Changing both at once makes startup failures harder to attribute. | Evidence shows that the CLI and JSON interfaces alone cannot support the required integration. |

## Questions for OpenSpec

Each Change should resolve the relevant details below before implementation. Where existing decisions allow more than one interpretation, record the chosen behavior in the acceptance criteria.

- **Restored prompts and tool changes.** When combining `-r` and `--extra-tools`, the saved instructions may lack guidance for the newly added tools. Verify that kon preserves the saved text while keeping effective tool definitions, execution permissions, and the UI consistent.
- **Partial connection changes.** Define valid combinations and diagnostics for a change to `--model` alone, a change to `--provider` alone, an unsupported thinking level, or a switch to another connection. Never reuse a key from another connection.
- **Latest-session lookup and unsupported data.** Define candidate selection and diagnostics when the same cwd contains v1 or v2 data, sessions from other agents, and corrupt records. Once kon identifies a target, corruption must never count as an absence of history.
- **Interface details.** Finalize whether descriptions are mandatory, how relative Markdown paths resolve, how empty tool lists behave, the JSON keys and exit codes, and the mapping from configuration to CLI options. The examples use paths relative to the configuration root.

## Delivery phases

### Integration plan

Create a dedicated integration branch from `main`. Start each phase from the integration branch after it has incorporated the previous phase. Submit PRs from individual work branches to the corresponding phase branch. **Each phase has one parent issue. Each row below represents one sub-issue, one OpenSpec Change, and one PR.** The identifiers in the tables are planning references, independent of GitHub issue numbers.

```text
main
└── feat/agent-harness
    └── feat/agent-harness-phase-N
        └── issue-<id>  →  PR to the phase branch
```

Keep a working startup path after every merge. Phase 1 enables configuration inspection without affecting existing startup behavior. Phase 2 pairs the new startup path with v3 persistence and prevents unsupported resume paths from misreading v3 data. Phase 3 verifies resume and continuity before Phase 4 removes the legacy paths. These transitional arrangements end with the rollout. The final release has no compatibility mode.

Run `mise run check` and verify the available startup paths and interactions during each phase. Repeat these checks after integration. Verify all phases together on the integration branch before preparing the combined change for `main`. OpenSpec will determine the internal design and detailed work order.

### Phase 1 — Inspect agents and connections before launch

| Step | Outcome | Acceptance criteria for the sub-issue |
| --- | --- | --- |
| 1.1 | Discover agents from user-wide definitions. | Both `kon agent list` and its `--json` output show the names and descriptions of `coder` and `reviewer`. Editing definitions with the same names in the cwd leaves the results unchanged. |
| 1.2 | Inspect a selected agent's capabilities and prompt reference before launch. | Parse `kon agent get reviewer --json` and verify that the model settings, Markdown reference, three tools, and approval mode match the definition. An unknown name fails. |
| 1.3 | Distinguish connections by provider name. | Define two names for connections of the same type. The agents' respective `get` results return distinct connection names. Unknown connection names and types produce diagnostics. Valid definitions remain accessible offline without a key. |

### Phase 2 — Start a new agent session with the specified capabilities

| Step | Outcome | Acceptance criteria for the sub-issue |
| --- | --- | --- |
| 2.1 | Start a conversation with a named agent and record ownership. | Send one request to a test endpoint using `kon --agent coder`. The v3 history for this cwd records the agent name and model. An unknown agent fails to start. |
| 2.2 | Override the model, connection, and thinking level at startup. | With two test connections, only the connection specified on the CLI receives the request, using the selected model. The next fresh launch without overrides uses the original definition. No key value appears in output or storage. |
| 2.3 | Deliver the shared instructions, agent prompt, and task without duplication. | At the test endpoint, the system instructions contain the contents of `reviewer.md` exactly once. The task appears as user input. The description is absent. Missing references produce diagnostics. |
| 2.4 | Control the agent's tools and approval mode. | The reviewer exposes exactly three tools by default and five with `--extra-tools web_search,web_fetch`. Changes to shared settings add none. A test action requiring approval demonstrates the difference between `prompt` and explicitly selected `auto`. |

### Phase 3 — Preserve conversations and runtime state per agent

| Step | Outcome | Acceptance criteria for the sub-issue |
| --- | --- | --- |
| 3.1 | Return to each agent's latest session with `-c`. | In a cwd with no history, `kon --agent coder -c` starts a new session. After working as `coder` and then `reviewer`, running `kon --agent coder -c` returns to the original coder session ID. A corrupt target stops the operation. |
| 3.2 | Recover ownership by ID and reject invalid resumes. | `kon -r <id>` resolves the owner automatically. An explicit agent mismatch, an unknown or ambiguous ID, a deleted agent, or a v1 or v2 session results in an error and leaves the target unchanged. |
| 3.3 | Persist runtime changes separately from source definitions. | Change settings in the TUI and exit. Running with `-c` restores the provider, model, thinking level, tools, permissions, and prompt. Adding `--permission-mode prompt` changes only the approval mode. The TOML files remain identical. |
| 3.4 | Keep runtime state and instructions consistent across conversations. | After switching models and editing `AGENTS.md`, verify that `/new`, `/clear`, and successful `/handoff` preserve runtime state. The newly saved instructions match those sent to the model. A failed handoff leaves the original conversation active. |
| 3.5 | Continue long-running work with v3. | In a conversation containing tool calls, exercise two rounds of compaction, one automatic and one manual, then restart, resume by ID, and perform a handoff. Each recent turn appears once, older raw logs stay out of subsequent requests, and role instructions survive. |

### Phase 4 — Align TUI and CLI behavior and support standalone setup

| Step | Outcome | Acceptance criteria for the sub-issue |
| --- | --- | --- |
| 4.1 | Offer only configured connections in the TUI. | `/model` lists only defined connections, each by name. Switching between connections of the same type preserves the agent name. Only the new connection receives the next request. |
| 4.2 | Verify ownership before resuming in the TUI. | `/resume` shows owner names and IDs. Selecting a session owned by the same agent restores it. Selecting another agent's session preserves the current conversation and explains how to use `kon -r <id>`. |
| 4.3 | Run without an implicit default agent. | Neither `kon` nor `kon -c` silently chooses an agent. Legacy settings alone cannot launch one. `kon --agent coder -p "check"` runs a single task. Combining it with a resume option fails. |
| 4.4 | Set up kon locally and inspect definitions from an external caller. | Starting with an empty configuration root, follow the README and `examples/` to list agents, inspect a definition, start a session, switch models, exit, and resume. The entire workflow works without installing pdk. |

### Completion and design review

Copy each row's acceptance criteria into the corresponding sub-issue as its “Done when” conditions. Once this document has a permanent home, add a one-line link to the milestone description. Before referencing a local draft under `docs.local/`, make it accessible in the repository.

If an OpenSpec Change meets a condition for revisiting a decision, record the reproduction steps, impact, and conflict with the existing decision in the `Escalation` section of that Change's `design.md`. Pause the affected Change and resume it after updating the decision in this document.
