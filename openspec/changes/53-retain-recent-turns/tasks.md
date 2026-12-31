# Tasks

WI-1 and WI-2 can run in parallel in separate worktrees from the same reviewed B1 spec SHA. Each keeps existing callers working independently. WI-3 is the integration work item after both pass. Only integration updates this checklist. The repository provides `mise run check` for the full gate.

## 1. WI-1 Shared request preparation

Boundaries are `src/kon/core/compaction.py` and new `tests/test_compaction_preparation.py`.

- [x] 1.1 Add shared preparation alongside the current caller interface. Derive one view, calibration, budget, plan and matching instruction from one active snapshot. Test real IDs, previous summary, whole tool turns, zero target, oversized turn, all-fit and no-boundary fallbacks. 検証: `mise run test tests/test_compaction_preparation.py`
- [x] 1.2 Reuse #46 arithmetic for the prefix with full calibration. Test unequal output limits, scaled overhead, exact instruction, suffix exclusion and exhausted windows while preserving existing budget callers. 検証: `mise run test tests/test_compaction_preparation.py tests/test_compaction.py tests/test_handoff.py`

## 2. WI-2 Confirmed session writes

Boundaries are `src/kon/session.py` and `tests/test_session_persistence.py`.

- [x] 2.1 Generalize the synchronous `append_custom_message_persisted` pattern for separate confirmed compaction and continuation writes. Verify custom-message behavior and rollback of only the unconfirmed tail. Test publication timing, parent links, memory-only, explicit initial persistence and resumed append with unchanged prefix. Preserve ordinary delayed writes. 検証: `mise run test tests/test_session_persistence.py tests/test_session_tree.py`
- [x] 2.2 Inject open, write, flush and rollback failures. Check leaf, ID lookup, pending entries, tracking and prior view. Verify unrelated append, repeated save and reload after safe rollback, independent continuation failure and blocked writes after uncertain rollback. 検証: `mise run test tests/test_session_persistence.py`

## 3. WI-3 Integrate both callers and verify outcomes

Boundaries are `src/kon/loop.py`, `src/kon/runtime.py`, obsolete preparation code in `src/kon/core/compaction.py`, `tests/test_compaction.py` and `tests/test_context_window_override.py`.

- [x] 3.1 Wire both paths to shared preparation, strict completion and confirmed apply. Remove superseded full-view preparation. Record initial and update requests, system, tools and caps on both paths. Assert zero-target, oversized-turn, all-fit and no-eligible-boundary fallbacks, retained tool pairs, usage, valid ID, one copy after reload and full UI history. 検証: `mise run test tests/test_compaction.py`
- [x] 3.2 Separate automatic aborts from fatal apply errors. Inject planning, generation, invalid terminal output, cancellation, compaction save and continuation failure separately. Check cleanup, reported outcomes, active and persisted history, no duplicate request and loop termination even during tool use. 検証: `mise run test tests/test_compaction.py tests/test_context_window_override.py`
- [x] 3.3 Verify manual and pause omit continuation, continue appends once after confirmation, switched model limits, small-window guard and retry on a later eligible turn after abort. 検証: `mise run test tests/test_context_window_override.py tests/test_compaction.py tests/test_session_persistence.py tests/test_retention_boundary.py`
- [x] 3.4 Verify the integrated change across the repository. 検証: `mise run check`

## Workflow follow-up

- Archive 53-retain-recent-turns after integration checks in B2-Int.
