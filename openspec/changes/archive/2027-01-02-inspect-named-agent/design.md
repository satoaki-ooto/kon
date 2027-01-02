## Context

Issue #110 implements Phase 1 step 1.2 and exercises step 1.3 end to end. At `a108325`, the offline inspection path handles `list`, and the selected agent and connection loaders are available.

## Decisions

- Extend the offline dispatch in `src/kon/cli.py`. Accept `get NAME`, `get NAME --json`, and `get --json NAME`. Extend the adjacent command-pair guard to `agent get` when startup options precede inspection.
- Call `load_agent_definition(name)` first, then `load_provider_connection(agent.llm.provider)`. A failed agent lookup stops before connection lookup. Format the full response after both lookups and before writing stdout.
- Use the explicit field order in the spec for both formats. Serialize JSON on one line with `json.dumps`. Reuse the list command's text escaping for text values and permitted diagnostic details. Join tools with a comma and space in text. JSON preserves list boundaries even when a tool name contains a comma.
- Match list's exit boundary. Usage errors exit 2 and lookup failures exit 1. Treat a malformed supplied name as a lookup failure. For provider diagnostics, use the existing fixed diagnostic text and safe identifier from the loader, escaped for the terminal. Suppress raw argument values, agent parser errors, field values, and exception tracebacks.
- Adapt the offline and secret-access guards from #108 to allow the local metadata lookup through `load_provider_connection` for `get`. Keep the stricter guard for `list` and retain credential and OAuth guards for both commands. Report the declared prompt reference directly, without checking the target.

## Work Item boundary

One WI owns the CLI and its regression tests from the reviewed spec SHA. The feature tests require the CLI change to pass, so there are no independent parallel WIs. Integration handles the reviewed commit and OpenSpec archival. If additional CLI coverage needs a separate WI, base it on the implementation SHA. Component failure matrices remain in #107 and #109.

## Escalation

None.
