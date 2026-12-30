# Design

## Context

See `proposal.md` for motivation and scope (Issue #48, Part of #39 Phase 1 Step 3/4 · B1b).

Current state in `src/kon/session.py` (at `91749fd`):
- `CURRENT_VERSION = 1` and `SessionHeader.version: int = CURRENT_VERSION` have no range or strict integer validation. Pydantic's default coercion would accept `bool`, numeric strings, or out-of-range integers like `0` or `3`.
- `CompactionEntry` has `first_kept_entry_id: str`. `Session.append_compaction()` requires `first_kept_entry_id: str`, and both automatic compaction (`src/kon/loop.py`) and manual compaction (`src/kon/runtime.py`) pass `self.session.leaf_id or ""`.
- `Session.load()` validates each JSONL line directly with `SessionHeader.model_validate(data)` and `CompactionEntry.model_validate(data)`. `Session.build_session_info()` also calls `SessionHeader.model_validate(data)`, and `Session.list()` skips files raising `ValueError`.
- Byte-preserving append-only persistence for resumed sessions is already implemented in #66 (`_persist_existing()` appends `entry.model_dump_json() + "\n"` without rewriting prior bytes or the header).

## Goals / Non-Goals

**Goals:**
- Introduce schema `version = 2` (`CURRENT_VERSION = 2`) for new sessions and strictly validate header versions (`1` and `2` integers only), raising `ValueError` naming the file in `Session.load()`.
- Replace `CompactionEntry.first_kept_entry_id: str` with `kept_from_entry_id: str | None`, determining format strictly by entry keys and always serializing `"kept_from_entry_id"` (including explicit `null`) while omitting `"first_kept_entry_id"`.
- Update `append_compaction()` and both compaction producers (`loop.py`, `runtime.py`) to emit `kept_from_entry_id=None`.
- Verify mixed v1/v2 reload and byte preservation on top of #66's append path, plus v1-reader rejection of both new compaction variants.

**Non-Goals:**
- Safe append/flush failure handling (#66) or automatic missing/empty file recovery (#77).
- Target-ID validation against `active_entries` or `UserMessage` boundaries (#67).
- Retained-context view construction in `Session.messages` (#49) — `Session.messages` stays keep-nothing.
- Production recent-context retention (`keep_recent_tokens` / cut-point selection) (#53).

## Inherited decisions

- From Phase 1 Design Doc (`docs/design/2026-12-29_designdocs-compaction-and-prefix-cache.md`, Section 1 & Key Decisions):
  - `CURRENT_VERSION` is bumped to `2` and header version validation accepts only `1` and `2`, rejecting out-of-range versions with `ValueError`.
  - `CompactionEntry` format detection is driven by the entry's own keys (`kept_from_entry_id` vs `first_kept_entry_id`), not the header `version`, so appending new v2 compaction entries to a resumed v1 session works without rewriting the JSONL file.
  - New compaction entries always serialize `"kept_from_entry_id"` (including explicit `null`, never `exclude_none`) and never emit `"first_kept_entry_id"`, so legacy v1 readers fail fast on missing `first_kept_entry_id`.
- From `REVIEW.md` ("Session JSONL" and "Decided findings"):
  - Unsupported versions raise an explicit `ValueError` that names the session file.
  - An empty string `""` for `kept_from_entry_id` is accepted at load time; target validation and fallback belong to #67 and #49.

## Decisions

### 1. Strict `SessionHeader.version` validation and file-naming error in `Session.load()`
- Set `CURRENT_VERSION = 2` and define `SUPPORTED_VERSIONS = (1, 2)` (or check `v in (1, 2)`).
- Add a `@field_validator("version", mode="before")` on `SessionHeader`:
  - Check `type(v) is int and v in (1, 2)` (using `type(v) is int` or `isinstance(v, int) and not isinstance(v, bool)` so `True`/`False`, `"1"`, `"2"`, `1.0`, `None` are all rejected before Pydantic coercion).
  - Raise `ValueError(f"Unsupported session version: {v!r}")` on failure.
- In `Session.load(path)`:
  - When `entry_type == "header"`, catch `ValidationError` (or check header version before/around `SessionHeader.model_validate(data)`) so that an unsupported or invalid version raises an explicit `ValueError` that includes `path` (e.g., `raise ValueError(f"Unsupported session version {data.get('version')!r} in {path}") from exc` when the validation error is on `version`, or re-raising non-version validation errors cleanly).
  - **Alternative considered**: Validating version only in `Session.load()` and leaving `SessionHeader.version: int` unconstrained. Rejected because direct `SessionHeader.model_validate()` calls and `Session.build_session_info()` (used by `Session.list()`) would still silently accept version `0`, `3`, or `True`. Validating in `SessionHeader` protects all entry points while `Session.load()` adds the file path context required by `REVIEW.md`.

### 2. Entry-key-based `CompactionEntry` deserialization and serialization
- Replace `first_kept_entry_id: str` on `CompactionEntry` with `kept_from_entry_id: str | None` (no default value on the model field, so missing keys are never silently filled with `None`).
- Add a `@model_validator(mode="before")` on `CompactionEntry` operating when `isinstance(data, dict)`:
  - If `"kept_from_entry_id"` is in `data`:
    - Check `value = data["kept_from_entry_id"]`.
    - Require `value is None or isinstance(value, str)` (strict check; rejects `bool`, `int`, `float`, `list`, `dict`).
    - Return a shallow copy of `data` with `"first_kept_entry_id"` removed (if both keys were present, `"kept_from_entry_id"` wins and the legacy key is ignored).
  - Else if `"first_kept_entry_id"` is in `data`:
    - Check `legacy = data["first_kept_entry_id"]`.
    - Require `isinstance(legacy, str)` (strict check; rejects `None`, `bool`, `int`, `list`, `dict`).
    - Return a shallow copy of `data` with `"first_kept_entry_id"` removed and `"kept_from_entry_id": None` (legacy entries always decode to keep nothing).
  - Else:
    - Raise `ValueError("CompactionEntry requires 'kept_from_entry_id' or 'first_kept_entry_id'")`.
- Because `CompactionEntry` has `kept_from_entry_id: str | None` as a declared field and no `first_kept_entry_id` field, `entry.model_dump_json()` (which does not pass `exclude_none=True` anywhere in `Session`) always emits `"kept_from_entry_id": null` or `"kept_from_entry_id": "<id>"` and never emits `"first_kept_entry_id"`.
- **Alternative considered**: Dispatching compaction entry parsing based on `header.version`. Rejected because a resumed v1 session appended with a new compaction entry has `header.version == 1` alongside a v2 compaction entry; key-based detection handles mixed v1/v2 files uniformly without rewriting the header.

### 3. `Session.append_compaction()` signature and compaction producers
- Update `Session.append_compaction()` in `src/kon/session.py` to:
  ```python
  def append_compaction(
      self,
      summary: str,
      tokens_before: int,
      kept_from_entry_id: str | None = None,
      details: dict[str, Any] | None = None,
  ) -> str:
  ```
  Putting `tokens_before: int` before `kept_from_entry_id: str | None = None` keeps `tokens_before` required while letting `kept_from_entry_id` default to `None`. Every existing caller across `src/` and `tests/` uses keyword arguments.
- Update `Agent._check_compaction()` in `src/kon/loop.py` and `ConversationRuntime.compact_now()` in `src/kon/runtime.py` to pass `kept_from_entry_id=None` (dropping `first_kept_id = self.session.leaf_id or ""`).
- Leave `Session.messages` unchanged (keep-nothing) in #48; target validation (#67) and retained-view construction (#49) build on top of `kept_from_entry_id`.

### 4. Test coverage and v1 required-field rejection fixture
- Update existing `append_compaction(..., first_kept_entry_id=...)` keyword arguments in `tests/test_compaction.py`, `tests/test_session_persistence.py`, `tests/test_context_window_override.py`, and `tests/test_token_estimation.py`, while preserving all legacy v1 JSONL fixtures (such as `v1_session_path`) with `"first_kept_entry_id"`.
- In `tests/test_compaction.py` and `tests/test_session_persistence.py`, add focused tests covering:
  - New sessions writing `version: 2`; `Session.load()` and `SessionHeader` accepting integer `1` and `2` and rejecting `0`, `-1`, `3`, `True`, `False`, `"2"`, `2.0`, `None` with `ValueError` naming the file.
  - `CompactionEntry` key-based decoding: `kept_from_entry_id` as non-null string, empty string `""`, `None`, both keys present (`kept_from_entry_id` wins even when `None`), legacy `first_kept_entry_id` string -> `None`, legacy `first_kept_entry_id` as `None`/non-str rejected, invalid `kept_from_entry_id` types (`bool`, `int`, `list`, `dict`) rejected, missing both keys rejected.
  - Serialization of both `kept_from_entry_id=None` and `kept_from_entry_id="<id>"`: explicit `"kept_from_entry_id"` present, `"first_kept_entry_id"` absent, and both variants failing validation against a local v1 required-field Pydantic model (`first_kept_entry_id: str`).
  - Automatic (`loop.py`) and manual (`runtime.py`) compaction emitting `kept_from_entry_id=None`.
  - Mixed v1/v2 round-trip on a v1 fixture (`version: 1` + legacy `first_kept_entry_id` entry): append both a `None` and a fixture-supplied non-null `kept_from_entry_id` entry via #66's append path, reload via `Session.load()`, and assert decoded fields, unchanged v1 header, and exact original byte prefix.

## Risks / Trade-offs

- **[Risk] `Session.messages` does not yet honor a non-null `kept_from_entry_id` during #48** → Mitigation: Production producers (`loop.py`, `runtime.py`) emit `None` until #53; non-null IDs are only exercised by fixtures in #48, and #67 + #49 immediately follow to validate targets and construct the retained view.
- **[Risk] Pydantic v2 `ValidationError` vs `ValueError` in `Session.load()`** → Mitigation: `ValidationError` inherits from `ValueError` in Pydantic v2, and wrapping header version errors in `Session.load()` guarantees the raised `ValueError` explicitly names the session file path.
- **[Risk] `CompactionEntry` extra fields on legacy JSONL entries** → Mitigation: Pydantic's default `extra="ignore"` preserves existing behavior (unknown fields in hand-written v1 fixtures are ignored on load without failing), while `#66`'s append-only path preserves original bytes on disk.

## Escalation

None. No Revisit trigger from `docs/design/2026-12-29_designdocs-compaction-and-prefix-cache.md` is hit.
