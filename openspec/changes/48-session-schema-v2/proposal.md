# Proposal

## Why

Issue #48 (Part of #39 Phase 1, Step 3/4) introduces session schema v2 so that new compaction entries with `kept_from_entry_id` fail explicitly in older v1 readers rather than silently dropping retained context, while allowing new `kon` builds to load and append to existing v1 JSONL sessions without rewriting them.

## What Changes

- **BREAKING (for v1 readers)**: Raise `CURRENT_VERSION` in `src/kon/session.py` from `1` to `2` so newly created sessions write `"version": 2` in `SessionHeader`, and enforce supported version validation (`1` and `2` only; raise `ValueError` for `0`, `3`, and other unsupported values).
- **BREAKING (CompactionEntry schema)**: Replace `first_kept_entry_id: str` on `CompactionEntry` with `kept_from_entry_id: str | None`, discriminating entry format on load by key presence (`kept_from_entry_id` wins even when `null` or when both keys exist; legacy `first_kept_entry_id` alone must be a `str` and normalizes to keep-nothing `None`; missing keys or invalid types are rejected).
- Always serialize `kept_from_entry_id` (including explicit `null`) and omit `first_kept_entry_id` so old v1 readers requiring `first_kept_entry_id` fail explicitly on both new variants (`null` and string).
- Update `Session.append_compaction()` and its two production callers (`src/kon/loop.py`, `src/kon/runtime.py`) to emit keep-nothing (`kept_from_entry_id=None`) entries.
- Update existing compaction/session test fixtures to use `kept_from_entry_id=None` while preserving legacy v1 fixtures and adding compatibility, version-validation, format-discrimination, v1-reader-rejection, and v1 append-only round-trip tests in `tests/test_compaction.py` and `tests/test_session_persistence.py`.

## Capabilities

### New Capabilities

- `session-persistence`: Append-only JSONL session header versioning (`v1`/`v2`), version range validation, and shape-based `CompactionEntry` compatibility and serialization.

### Modified Capabilities

<!-- None: this repository has no prior OpenSpec main specs. -->

## Impact

- `src/kon/session.py`: `CURRENT_VERSION`, `SessionHeader`, `CompactionEntry`, `Session.load()`, `Session.build_session_info()`, `Session.append_compaction()`.
- `src/kon/loop.py`: `Agent._check_compaction()` caller of `append_compaction()`.
- `src/kon/runtime.py`: `ConversationRuntime.compact_now()` caller of `append_compaction()`.
- `tests/test_compaction.py` and `tests/test_session_persistence.py`: fixture updates and new schema v2 / legacy v1 compatibility tests.

## Out of Scope

- Resolving non-null `kept_from_entry_id` values into a retained message view in `Session.messages` (belongs to B2 / retention integration).
- Unresolved, out-of-range, or non-`UserMessage` `kept_from_entry_id` fallback in `Session.messages` (belongs to B2).
- Cut-point selection, `keep_recent_tokens` configuration, iterative summarization, and `/handoff` changes (other steps of #39).
- Prompt prefix cache stabilization and system prompt restructuring (#40).
