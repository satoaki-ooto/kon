## Decisions

- Route inspection before accessing runtime settings, registering skills, or starting headless or TUI execution. Preserve existing startup option-value semantics so `-p agent` supplies a prompt and bare `-p` reads stdin. Keep dispatch and output conventions reusable for Phase 1.2.
- Use the complete, name-sorted result from the loader. Render the entire response before writing success output. Project only `name` and `description` into JSON.
- Use safe diagnostics with bounded error information. Raw parser messages and loader exceptions may include user-supplied values.
- Use exit status 0 for success, 1 for discovery or definition failures, and 2 for usage errors, consistent with the current CLI's usage-error convention.
