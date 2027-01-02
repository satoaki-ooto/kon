## 1. Inspection CLI and regressions

- [ ] 1.1 Implement offline dispatch, output projection and ordering, and safe error handling.
- [ ] 1.2 Exercise the inspection scenarios and existing startup paths in CLI tests. Provide reusable isolated-home fixtures for Phase 1.2. Use a fresh process to exercise import and dispatch, with sentinels for prohibited runtime effects.

検証: `mise run test tests/test_cli.py tests/test_agent_cli.py` and `mise run check`.

## 2. Integration

- [ ] 2.1 Verify the integrated change with `mise run check`.

The implementation and regression tests form one work item from the committed specification. The integration task depends on that work item.
