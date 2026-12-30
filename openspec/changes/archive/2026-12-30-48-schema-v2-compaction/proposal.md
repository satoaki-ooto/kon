# Proposal

## Why

Existing sessions use schema `version = 1` with `CompactionEntry.first_kept_entry_id: str`, and `Session.load()` performs no header version validation. Before recent-context retention (#67, #49, #53) can be built safely, `kon` needs schema `version = 2` and a nullable `kept_from_entry_id` compaction entry format so new and resumed sessions read mixed v1/v2 entries safely while older v1 readers fail fast on new compaction entries instead of silently dropping retained context (Issue #48, Part of #39 Phase 1 Step 3/4 · B1b).

## What Changes

- **BREAKING (for v1 readers)**: Bump `CURRENT_VERSION` to `2` in `src/kon/session.py` so newly created `SessionHeader` records write `version: 2`.
- Add strict header version validation accepting only integer versions `1` and `2` (rejecting booleans, non-integers, `0`, `3`, and other out-of-range values with `ValueError`; `Session.load()` raises an explicit `ValueError` naming the session file).
- **BREAKING (for v1 readers)**: Replace `CompactionEntry.first_kept_entry_id: str` with `kept_from_entry_id: str | None`:
  - Detect entry format by the entry's own keys rather than the session header version: `"kept_from_entry_id"` wins even when `null` or when both keys exist (must be `str | None`); legacy `"first_kept_entry_id"` alone must be `str` and decodes to `kept_from_entry_id = None` (keep nothing); missing both keys or invalid types fail validation.
  - Always serialize `"kept_from_entry_id"` (including explicit `null`, never `exclude_none`) and omit `"first_kept_entry_id"`, ensuring both new variants (`null` and non-null string) fail a v1 required-field reader fixture.
- Update `Session.append_compaction()` to accept `kept_from_entry_id: str | None = None`, and update automatic (`src/kon/loop.py`) and manual (`src/kon/runtime.py`) compaction producers to emit `None` (production retention remains disabled until #53).
- Update existing `append_compaction` test call sites and add focused schema v2, format detection, serialization, v1-rejection, and mixed v1/v2 byte-preserving reload tests in `tests/test_compaction.py` and `tests/test_session_persistence.py`.

### Out of Scope

- Safe append-only persistence and explicit write/flush failure handling — already completed in #66.
- Automatic recovery of missing or empty session files — tracked separately in #77.
- Validating `kept_from_entry_id` targets against the active branch or `UserMessage` boundaries — deferred to #67 (empty or unresolvable strings are accepted at load time).
- Building the retained context view in `Session.messages` — deferred to #49 (`Session.messages` remains keep-nothing).
- Enabling production recent-context retention (`keep_recent_tokens` / cut-point selection) — deferred to #53.

## Capabilities

### New Capabilities
- `session-schema`: Session header version `2` creation and strict version range validation (`1`–`2`), entry-key-based `CompactionEntry` format detection (`kept_from_entry_id` vs legacy `first_kept_entry_id`), explicit-null v2 serialization incompatible with v1 readers, and mixed v1/v2 reload compatibility.

### Modified Capabilities
- `session-append-persistence`: Resumed v1 sessions append newly added entries in the current v2 JSONL format while preserving the original v1 header and exact file byte prefix.
- `session-compaction`: Automatic and manual keep-nothing compactions record `kept_from_entry_id=None` instead of the legacy `first_kept_entry_id` leaf marker.

## Impact

- **Core session schema & loader**: `src/kon/session.py` (`CURRENT_VERSION`, `SessionHeader`, `CompactionEntry`, `Session.load`, `Session.append_compaction`).
- **Compaction producers**: `src/kon/loop.py` (`Agent._check_compaction`), `src/kon/runtime.py` (`ConversationRuntime.compact_now`).
- **Tests**: `tests/test_compaction.py`, `tests/test_session_persistence.py`, plus keyword-argument call-site updates in `tests/test_context_window_override.py` and `tests/test_token_estimation.py`.
