## Decisions

- Route inspection before accessing runtime settings, registering skills, or starting headless or TUI execution. Preserve existing startup option-value semantics so `-p agent` supplies a prompt and bare `-p` reads stdin. Keep dispatch and output conventions reusable for Phase 1.2.
- Use the complete, name-sorted result from the loader. Render the entire response before writing success output. Project only `name` and `description` into JSON.
- Use fixed diagnostic categories with optional escaped locations. Suppress loader messages, chained errors, and raw definition values. Leave selected-agent diagnostic categories to Phase 1.2.
- Use exit status 0 for success, 1 for discovery or definition failures, and 2 for usage errors, consistent with the current CLI's usage-error convention.

## Inherited Decisions

Use the user-wide loader from #107. Keep its schema and validation rules.

## Risks and Trade-offs

Reject an inspection command before invoking the startup parser when `agent` is followed by an adjacent subcommand word. Startup currently has no positional arguments and consumes at most one value per option, so these adjacent words cannot form a valid startup invocation. Revisit the guard if startup gains positional arguments or multi-value options. Token sequences without adjacent command words retain the startup parser's existing behavior.

## Escalation

None.
