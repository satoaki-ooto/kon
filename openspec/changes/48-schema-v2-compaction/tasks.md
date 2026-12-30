# Tasks

## Work Item Plan

- **WI-1 (single Work Item, sequential)**: All production edits are tightly coupled around the `SessionHeader` / `CompactionEntry` / `append_compaction()` schema and signature change in `src/kon/session.py`, its two 1-line callers in `src/kon/loop.py` and `src/kon/runtime.py`, and the corresponding test updates and new schema tests in `tests/test_compaction.py`, `tests/test_session_persistence.py`, `tests/test_context_window_override.py`, and `tests/test_token_estimation.py`. Splitting across parallel worktrees would break typechecking and tests on `append_compaction()` in each branch, so executing as 1 WI is appropriate.

## 1. WI-1: Schema v2, Compatible CompactionEntry, Callers, and Tests

- [ ] 1.1 Update `src/kon/session.py` for schema v2 and compatible `CompactionEntry`:
  - bump `CURRENT_VERSION = 2` so `Session.create()` writes `"version": 2`,
  - add strict `@field_validator("version", mode="before")` on `SessionHeader` accepting only integer `1` and `2` (rejecting booleans, non-integers, `0`, `-1`, `3`, etc. with `ValueError`), and ensure `Session.load()` raises an explicit `ValueError` naming the session file path for unsupported/invalid header versions,
  - replace `CompactionEntry.first_kept_entry_id: str` with `kept_from_entry_id: str | None` and add a `@model_validator(mode="before")` implementing entry-key-based format detection (`"kept_from_entry_id"` wins even when `None` or when both keys exist, requiring `str | None`; legacy `"first_kept_entry_id"` alone requiring `str` and decoding to `kept_from_entry_id = None`; rejecting missing both keys and invalid types),
  - ensure `CompactionEntry` serialization always emits `"kept_from_entry_id"` (including explicit `null`) and omits `"first_kept_entry_id"`,
  - update `Session.append_compaction(self, summary: str, tokens_before: int, kept_from_entry_id: str | None = None, details: dict[str, Any] | None = None) -> str`.
  検証: `uv run python -c "from kon.session import CURRENT_VERSION, SessionHeader, CompactionEntry; assert CURRENT_VERSION == 2"`

- [ ] 1.2 Update compaction producers in `src/kon/loop.py` (`Agent._check_compaction`) and `src/kon/runtime.py` (`ConversationRuntime.compact_now`) to pass `kept_from_entry_id=None` to `append_compaction()`, and update existing `append_compaction(..., first_kept_entry_id=...)` keyword-argument test call sites in `tests/test_compaction.py`, `tests/test_session_persistence.py`, `tests/test_context_window_override.py`, and `tests/test_token_estimation.py` (keeping all legacy v1 JSONL fixtures with `"first_kept_entry_id"` intact).
  検証: `uv run python -m pytest tests/test_compaction.py tests/test_session_persistence.py tests/test_context_window_override.py tests/test_token_estimation.py`

- [ ] 1.3 Add focused schema v2 and compatibility tests in `tests/test_compaction.py` and `tests/test_session_persistence.py` covering all Issue #48 `Done when` items:
  - new sessions write `"version": 2`; `SessionHeader` and `Session.load()` accept integer `1` and `2` and reject `0`, `-1`, `3`, `True`, `False`, `"2"`, `2.0`, and `None` with `ValueError` (naming the file in `Session.load()`),
  - `CompactionEntry` key-based format detection: `kept_from_entry_id` as string, empty string `""`, or `None`; both keys present (`kept_from_entry_id` wins even when `None`); legacy `first_kept_entry_id` string alone decodes to `kept_from_entry_id=None`; legacy `first_kept_entry_id` as `None` or non-string rejected; invalid `kept_from_entry_id` types (`bool`, `int`, `list`, `dict`) and missing both keys rejected,
  - serialization of both `kept_from_entry_id=None` and `kept_from_entry_id="<id>"` always includes `"kept_from_entry_id"` (including explicit `null`), omits `"first_kept_entry_id"`, and fails a v1 required-field fixture model (`first_kept_entry_id: str`),
  - automatic (`loop.py`) and manual (`runtime.py`) compaction emit `kept_from_entry_id=None`,
  - mixed v1/v2 reload & byte-preservation test: load a v1 header fixture containing a legacy `"first_kept_entry_id"` compaction entry, append new compaction entries with `kept_from_entry_id=None` and a fixture-supplied non-null string ID via #66's append path, reload via `Session.load()`, and verify decoded fields, unchanged `"version": 1` header, and exact original byte prefix.
  検証: `uv run python -m pytest tests/test_compaction.py tests/test_session_persistence.py`

## 2. Full-Suite Verification

- [ ] 2.1 Run the full repository check suite (format check, lint, typecheck, lock check, and all pytest tests) and confirm zero errors.
  検証: `mise run check`

## Workflow follow-up

- Archive the change (`48-schema-v2-compaction`) in Stage B2-Int after WI-1 passes review and integration checks.
