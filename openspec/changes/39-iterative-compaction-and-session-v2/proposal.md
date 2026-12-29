# Proposal: Iterative Compaction, Recent Context Retention, and Session Schema v2

## Why

Long coding sessions currently fail on the second compaction and on `/handoff` after a compaction because summarization and handoff re-send the entire uncompacted raw history (`session.all_messages`) while clamping output tokens against the smaller post-compaction view. Compaction also discards 100% of recent turns immediately before the compaction point, forcing the agent to re-read files it just inspected. Finally, `Session.load` does not validate session header versions, creating silent context-drop risks across schema changes.

## What Changes

- Add `[compaction] keep_recent_tokens` (default `20000`, integer `>= 0`) to configuration schema and default `config.toml`, rejecting negative values via Pydantic validation.
- Introduce usage-calibrated token estimation and `UserMessage`-boundary cut-point selection so compaction retains recent complete turns within `min(keep_recent_tokens, floor(usable * 0.30), usable - est(system + tools) - R - est(fixed_overhead))`, falling back cleanly to keep-nothing when `keep_recent_tokens == 0`, budget is exhausted, or no valid `UserMessage` boundary fits.
- Switch automatic compaction, manual `/compact`, and `/handoff` from `session.all_messages` to the current compacted view (`session.compacted_view_items()` / `session.messages`), using an update-oriented summarization prompt when an earlier compaction summary is present.
- Clamp output tokens (`max_tokens`) for both compaction and `/handoff` against the actual input estimate including the summarization/handoff instruction prompt, guarantee `await stream.aclose()` on every code path, and accept only `StopReason.STOP` with non-empty stripped text (aborting without mutating session history on `LENGTH`, `ERROR`, `StreamError`, incomplete stream, or empty output).
- Bump session schema `CURRENT_VERSION` to `2`, enforce `1 <= header.version <= 2` in `Session.load` (raising `ValueError` otherwise), and migrate `CompactionEntry` to entry-shape discrimination with `kept_from_entry_id: str | None` (always serialized including `null`; `first_kept_entry_id` never emitted) so v1 sessions load cleanly, v1-resumed sessions with appended v2 compactions preserve kept messages on reload, unresolved/invalid targets warn and fall back to keep-nothing, missing both keys fails validation, and older v1 binaries reject new-format compaction entries explicitly.

## Capabilities

### New Capabilities

- `compaction-and-handoff`: Iterative compaction from compacted views, recent context retention at `UserMessage` boundaries, `[compaction] keep_recent_tokens` configuration, `/handoff` compacted-view input and output clamping, strict `StopReason.STOP` completion validation, and guaranteed stream `aclose()` lifecycle.
- `session-schema-v2`: Session schema version 2 persistence, header version range validation (`1..2`), entry-shape discrimination for `CompactionEntry`, safe fallback for invalid retention targets, and compacted-view reconstruction with retained recent turns.

## Impact

- Configuration: `src/kon/config.py`, `src/kon/defaults/config.toml`
- Core compaction & handoff: `src/kon/core/compaction.py`, `src/kon/core/handoff.py`
- Session persistence: `src/kon/session.py`
- Agent loop & runtime orchestration: `src/kon/loop.py`, `src/kon/runtime.py`
- Tests: `tests/test_compaction_core.py` (new), `tests/test_session_v2.py` (new), `tests/test_compaction.py`, `tests/test_handoff.py`, `tests/test_session_persistence.py`, `tests/test_context_window_override.py`
