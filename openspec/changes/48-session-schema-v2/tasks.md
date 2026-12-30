# Tasks

## Work Item Overview

- **WI-1** (single cohesive Work Item; no parallel split — see `design.md` *Work Item Boundaries*):
  - **Owned files**: `src/kon/session.py`, `src/kon/loop.py`, `src/kon/runtime.py`, `tests/test_compaction.py`, `tests/test_session_persistence.py`
  - **Dependencies**: None

## 1. WI-1: Session Schema v2, CompactionEntry Compatibility, Callers, and Tests

- [ ] 1.1 Update `SessionHeader`, `CURRENT_VERSION` (`2`), and version range validation (`1` and `2` accepted; `0`, `3`, negative, booleans, and other unsupported versions raise `ValueError`; missing `version` key defaults to `2` via existing default with no extra code) in `src/kon/session.py`. 検証: `uv run pytest tests/test_session_persistence.py -k version`
- [ ] 1.2 Update `CompactionEntry` and `Session.append_compaction()` in `src/kon/session.py` to use `kept_from_entry_id: str | None`, implement key-presence format discrimination (`kept_from_entry_id` wins even when `null` or both keys exist; legacy `first_kept_entry_id` alone requires `str` and normalizes to `None`; reject missing keys and invalid types), and always serialize `kept_from_entry_id` (including explicit `null`) while omitting `first_kept_entry_id`. 検証: `uv run pytest tests/test_compaction.py tests/test_session_persistence.py -k compaction`
- [ ] 1.3 Replace post-flush full rewrites in `Session._persist_entry()` and `Session.ensure_persisted()` in `src/kon/session.py` with a single `Session._flush()` tail-append helper (`_write_all()` only for never-written sessions; append `self._entries[self._persisted_entries_count:]` once flushed). 検証: `uv run pytest tests/test_session_persistence.py -k "persist or backfill or append_only"`
- [ ] 1.4 Update the two production compaction callers (`Agent._check_compaction()` in `src/kon/loop.py` and `ConversationRuntime.compact_now()` in `src/kon/runtime.py`) to pass `kept_from_entry_id=None`, preserving keep-nothing behavior. 検証: `uv run pytest tests/test_compaction.py -k "manual_compaction or auto_compaction"`
- [ ] 1.5 Update existing compaction fixtures and add tests in BOTH `tests/test_compaction.py` and `tests/test_session_persistence.py` covering: (a) new sessions writing version 2, version 1/2 acceptance, missing version key defaulting to 2, and `ValueError` for `0`, `3`, etc., (b) `CompactionEntry` key-presence discrimination and invalid/missing key rejection, (c) explicit `null`/string serialization omitting `first_kept_entry_id` and rejection by a v1 required-field schema fixture for both new variants, (d) asserting that `Agent._check_compaction()` and `ConversationRuntime.compact_now()` persist `CompactionEntry` with `kept_from_entry_id is None`, (e) v1 load -> append -> reload byte-intact tests in both `tests/test_compaction.py` and `tests/test_session_persistence.py`, including `ensure_persisted()` on a loaded v1 session with a legacy compaction entry and loading a v1 session with no assistant message before appending user + assistant messages, and (f) confirming `test_ensure_persisted_writes_session_without_assistant` and `test_append_after_ensure_persisted_backfills_skipped_entries` continue passing unchanged. 検証: `uv run pytest tests/test_compaction.py tests/test_session_persistence.py`
- [ ] 1.6 Run full repository validation suite to confirm formatting, linting, typecheck, lockfile, and all tests pass. 検証: `mise run check`

## Workflow follow-up

- Review and commit B1 OpenSpec artifacts on `feat/48-session-schema-v2`.
- After WI-1 passes review and integration, archive `48-session-schema-v2` in a separate `chore(openspec): archive 48-session-schema-v2` commit.
