# Proposal

## Why

Issue #69 needs Phase 1 evidence that the same conversation survives two compactions, a disk reload and handoff. Separate operation tests can miss a stale view or changed entry ID passed between steps.

## What Changes

Add one offline integration scenario with independent fresh v2 and resumed v1 fixtures. Compare recorded requests, ordered views, retained IDs, raw history and persisted handoff links at successive checkpoints. Stop at the first mismatch.

## Capabilities

### New Capabilities

- `session-continuity` covers integration verification of existing session guarantees across these transitions.

### Modified Capabilities

None.

## Impact

Only integration tests and reusable test fixtures under `tests/`. No runtime, schema, dependency, provider support, recovery, cross-file rollback or prompt cache changes. Production fixes and focused failure matrices remain with their owners.
