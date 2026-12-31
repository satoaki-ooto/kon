# Design

## Context

Issue #53 (C3a) connects existing Phase 1 contracts. Today `prepare_compaction_input` reads branch state and messages separately. Both callers send the full view and pass a null ID. The automatic handler also catches append errors as generation aborts, which can let a tool loop continue after a save failure.

`Session.append_compaction()` delegates to `_append_entry()`, which updates `_entries`, `_by_id` and `_leaf_id` before persistence. A successful file rollback leaves this candidate active and eligible for the next pending batch. A fresh persistent session can also defer the write entirely.

## Goals / Non-Goals

**Goals** — Couple the request to its saved cut, confirm exactly one summary before publishing it and isolate the optional continuation as a second operation.

**Non-goals** — Leave selection policy, schemas, ordinary buffered writes, storage recovery, handoff and provider retry policy unchanged. See proposal.md for exclusions.

## Inherited Decisions

From `docs/design/2026-12-29_designdocs-compaction-and-prefix-cache.md` and #43, #45, #46, #49–#52, #66 and #67, retain only whole user turns, respect the active monotonic boundary, preserve the existing JSONL format and use the fixed output reserve. Accept the potential loss of a cache hit at the cut. No Phase 1 revisit trigger applies.

## Decisions

### 1. Prepare from one snapshot

Both entry points capture `snapshot_session = self.session`, `snapshot_leaf_id = snapshot_session.leaf_id` and that session’s active entries together before yielding control for the attempt. Use that sequence for interval usage, `build_compacted_view` and calibration. Keep automatic eligibility checks and manual window resolution after a model switch. Resolve the overflow limit from the effective agent setting (current catalog model for a switched runtime), falling back to provider output then zero. Pass the provider cap separately for R.

Extend shared preparation in `core/compaction.py` to return the existing `RetentionPlan`, instruction and request budget together. Calibrate on the full view with system and active tools. Feed `estimate_overhead()`, configured target, window, buffer and both limits to `retained_turn_budget`, then call `select_recent_context` once. Honor every null fallback including all turns fitting. Derive the initial or update prompt from the view's latest compaction.

Share #46 arithmetic with `calculate_request_budget` while preserving its existing callers. Use the full calibration's `estimate_view(plan.summary_messages)` plus `estimate_text_tokens(instruction)`, with the fitted reserve, 256 margin and existing None fallback. Recalibrating on the prefix would misattribute retained usage. Report current interval tokens separately (zero without observation).

### 2. Validate before apply

Call `generate_summary` once with the planned prefix, exact prompt, system, clamped cap and tools disabled. Keep `collect_completed_text` for nonblank STOP, closure and cancellation. Preparation and generation/validation errors produce an automatic aborted end with reason and no summary or a manual exception. Propagate cancellation. A later eligible turn can try again. Keep the successful-compaction guard across overflowing tool turns until usage drops.

Manual compaction runs in a non-exclusive worker. After stream cleanup, immediately before saving, both callers require `self.session is snapshot_session` and `snapshot_session.leaf_id == snapshot_leaf_id`, even for a null cut. A prompt, navigation or session switch can invalidate the partition. Reject stale results without replanning or reverting intervening edits. Manual raises an explicit stale-session or changed-leaf error. Automatic emits one aborted end with the reason, original token count and no summary, leaving `did_compact=False`. Neither appends anything. Check and append synchronously on the captured object with no intervening await or yield.

### 3. Confirm two independent appends

Provide dedicated Session operations for confirmed compaction and confirmed continuation. Leave plain `append_compaction` and `append_message` buffering intact. Extract the synchronous confirmed-append pattern from `Session.append_custom_message_persisted` and reuse it for each operation. Save the previous length and leaf, provisionally append and index the entry, advance the leaf and call `ensure_persisted()` once. This forces the first write when needed and is a no-op for memory-only sessions. Keep this section free of awaits, callbacks to consumers and event yields so publication occurs on successful return. Reuse existing payload construction and preserve custom-message behavior. Save summary, planned ID and usage in one entry. Never copy retained entries.

On `BaseException`, if `_persisted_entries_count <= prev_len`, pop only the unconfirmed tail, remove its ID and restore the old leaf. Re-raise the error even if the count already advanced, without undoing a confirmed entry. Preserve earlier pending entries, count, size, leaf, index and the #66 write block. Generic rollback of every ordinary append would break pending-entry retry semantics. Existing flushed-file handling owns preflight, separator, byte rollback and latching. Initial write errors leave the session unflushed. Make no assertion about bytes after an uncertain write, initiate no repair and never retry within compaction.

### 4. Report at the correct boundary

Manual save errors propagate. Add `summary: str | None = None` as the final field of `CompactionEndEvent` in `src/kon/events.py`. Keep the existing UI unchanged. After `CompactionStartEvent`, close the phase exactly once using the snapshot’s `tokens_before`.

- **Save failure** — Yield `CompactionEndEvent(aborted=True, tokens_before=tokens_before, summary=None, reason=...)` and keep `did_compact=False`. Re-raise the persistence error outside the recoverable abort handler so even TOOL_USE terminates with `ErrorEvent` then `AgentEndEvent(stop_reason=StopReason.ERROR)`. No continuation.
- **Confirmation** — Immediately yield `CompactionEndEvent(aborted=False, tokens_before=tokens_before, summary=summary)`. Set `did_compact=True` when consuming that event before forwarding it. Pause stops here. Only continue then attempts the second append, using the confirmed compaction as parent. Since forwarding yields control, check the captured session and confirmed leaf again before attaching the continuation.
- **Continuation failure** — Preserve the successful end and confirmed compaction. Surface the continuation error through `ErrorEvent` then `AgentEndEvent(stop_reason=StopReason.ERROR)`. Never emit a second end, retry compaction or start another turn.

## Risks / Trade-offs

- Ordinary pending writes accidentally discarded → test a prior pending entry, branch lookup, unrelated append and reload.
- Invisible budget errors when the cap dominates → choose a case where charging the suffix changes the recorded cap.
- Failed truncation leaves uncertain bytes → verify blocked writes and in-memory isolation only. Recovery belongs to #77.

## Escalation

None. The existing selector, completion, append and boundary contracts support the issue without reopening a design decision.
