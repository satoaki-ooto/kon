# Design

## Context

C3b (#69) depends on A4 (#47) and C3a (#53). One WI in `tests/test_session_continuity.py` follows successive confirmed states, so no parallel worktree split applies.

## Goals / Non-Goals

Verify Phase 1 continuity offline using integration tests and fixtures only. Leave focused failures to #47, #53 and #66. Exclude production fixes, new guarantees, recovery, cross-file rollback, provider expansion and cache changes.

## Decisions

- Use one `ConversationRuntime` throughout each isolated variant. Reuse recording streams, temporary JSONL fixtures and UI doubles. Start fresh v2 or open the legacy fixture with `runtime.load_session(path)`. Use that same method after both compactions in each variant. At every load verify a newly built real `Agent` and `runtime.agent.session is runtime.session is loaded`. Never rebind sessions manually or substitute a stub agent.
- Pin `runtime.context_window` and the active `runtime.agent.config.context_window` to one value for automatic and manual compaction. Drain `runtime.agent.run(...)` in overflow pause mode. Keep intermediate usage below threshold and script the final assistant usage to trigger overflow after a complete tool exchange. Expect successful compaction without continuation.
- Size an older turn outside retention and the tool turn inside it. Add a large turn and a short turn before `runtime.compact_now()` to advance the boundary. Identify summary calls by the trailing summary instruction separately from ordinary calls. Expect initial for fresh v2, update for legacy v1 and update for both second cuts.
- Derive ordered requests and views independently from marked turns and captured IDs. Check `compacted_view.message_entries` and `kept_from_entry_id` at each cut. Snapshot confirmed messages and IDs before reload. Verify raw `all_messages`, both saved boundaries and the original v1 byte prefix.
- Have the UI harness use the same runtime and its rebuilt real agent for `_do_handoff`. Observe the active source during both saves. After success check the complete streamed prefill, both persisted links, the v1 prefix and destination identity across UI, runtime and agent.

## Risks / Trade-offs

Stop at the first divergence with a fixture and operation-specific diff. Preserve a minimal reproducer, link an existing defect to its owner and keep #69 open until the fix passes. Track new guarantees separately.
