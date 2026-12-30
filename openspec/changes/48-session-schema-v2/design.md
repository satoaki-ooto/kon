# Design

## Context

See `proposal.md` for motivation and scope. Reference design: `docs/design/2026-12-29_designdocs-compaction-and-prefix-cache.md` (Section 1: Session v2 & CompactionEntry shape discrimination) and GitHub Issue #48.

Currently in `src/kon/session.py`:
- `CURRENT_VERSION = 1` and `SessionHeader.version` accepts any integer without range validation.
- `CompactionEntry` requires `first_kept_entry_id: str`, which both production callers (`src/kon/loop.py` and `src/kon/runtime.py`) populate with `self.session.leaf_id or ""` even though `Session.messages` ignores it and keeps nothing.
- `Session.load()` sets `session._flushed = True` and `session._persisted_entries_count = len(entries)`, so ordinary incremental appends write via `open(self._session_file, "a")`. However, `Session.ensure_persisted()` (`src/kon/session.py:309-314`, called by `/handoff` at `src/kon/runtime.py:608`) and the backfill branch in `Session._persist_entry()` (`src/kon/session.py:282-286`) currently call `_write_all()` to rewrite the entire file, and `Session.load()` skips unknown/invalid JSONL lines which a full rewrite would silently delete.

## Inherited Decisions

From `docs/design/2026-12-29_designdocs-compaction-and-prefix-cache.md`:
- `CURRENT_VERSION` is bumped to `2`; valid header versions on load are `1` and `2` only (`version < 1` or `version > 2` raises `ValueError`).
- `CompactionEntry` interpretation is determined by **entry key presence (shape)** rather than the header `version` field, enabling append-only v1 sessions to safely contain newly appended v2 `CompactionEntry` lines.
- New `CompactionEntry` lines always serialize `"kept_from_entry_id"` (including explicit `null`) and never serialize `"first_kept_entry_id"`, guaranteeing old v1 readers fail with a missing-field validation error on both new variants.

## Goals / Non-Goals

**Goals:**
- Enforce strict version validation (`1` and `2`) on `SessionHeader` / `Session.load()`.
- Implement deterministic shape-based validation and serialization for `CompactionEntry`.
- Preserve byte-for-byte append-only behavior when appending new entries to a loaded v1 session file.
- Keep production compaction behavior as keep-nothing (`kept_from_entry_id=None`) until B2 wires retention.

**Non-Goals:**
- Implementing retained message resolution in `Session.messages` when `kept_from_entry_id` is non-null (deferred to B2).
- Modifying UI rendering (`src/kon/ui/session_ui.py` only accesses `entry.tokens_before` and requires no changes).

## Decisions

### 1. Version Validation Placement (`SessionHeader` + `Session.load()`)

- **Decision**: Define `MIN_SUPPORTED_VERSION = 1` and `CURRENT_VERSION = 2` in `src/kon/session.py`, and validate `version` via a Pydantic `@field_validator("version", mode="before")` on `SessionHeader` that rejects booleans, non-integers, and integers outside `[1, 2]` by raising `ValueError`.
- **Rationale**: In Pydantic v2, `ValidationError` is a subclass of `ValueError`, so `Session.load()` automatically raises `ValueError` for unsupported versions (`0`, `3`, `-1`, `True`, `"2"`, etc.). Placing validation on `SessionHeader` also protects `Session.build_session_info()`, which `Session.list()` wraps in `except (..., ValueError): continue`, ensuring unsupported future-version files are cleanly skipped during session listing instead of crashing or appearing with invalid metadata.
- **Missing `version` key**: A header without a `"version"` key loads as `CURRENT_VERSION` (`2`) via the existing field default (`mode="before"` validator does not run on defaults, and `kon` has never written a header without `"version"`).
- **Alternative considered**: Validating only inside `Session.load()` after `SessionHeader.model_validate()`. Rejected because `Session.build_session_info()` would bypass validation, and Pydantic's default `int` coercion would silently accept `True` as `1` or `"2"` as `2`.

### 2. `CompactionEntry` Schema & Shape Discrimination

- **Decision**: Define `CompactionEntry` with `kept_from_entry_id: str | None` (required field, no default, no `first_kept_entry_id` field) and a `@model_validator(mode="before")` for `dict` inputs:
  1. If `"kept_from_entry_id" in data`:
     - Select new format (wins even when `data["kept_from_entry_id"] is None` or when `"first_kept_entry_id"` is also present).
     - Validate that `data["kept_from_entry_id"]` is `None` or `isinstance(..., str)`; otherwise raise `ValueError`.
     - Return a shallow copy with `"first_kept_entry_id"` removed (if present).
  2. Else if `"first_kept_entry_id" in data`:
     - Select legacy format.
     - Validate that `isinstance(data["first_kept_entry_id"], str)` (reject `None`, `int`, `bool`, `list`, etc.); otherwise raise `ValueError`.
     - Return a shallow copy with `"first_kept_entry_id"` removed and `"kept_from_entry_id": None` (keep nothing).
  3. Else:
     - Raise `ValueError("CompactionEntry requires 'kept_from_entry_id' or legacy 'first_kept_entry_id'")`.
- **Rationale**:
  - Satisfies every key-presence and type-checking rule in Issue #48.
  - Because `first_kept_entry_id` is not a field on `CompactionEntry`, `model_dump_json()` (which defaults to `exclude_none=False`) always emits `"kept_from_entry_id": null` or `"kept_from_entry_id": "<id>"` and never emits `"first_kept_entry_id"`.
  - Making `kept_from_entry_id: str | None` a required field prevents accidental omission in Python callers.
- **Alternative considered**: Keeping `first_kept_entry_id: str | None = Field(default=None, exclude=True)`. Rejected because it blurs the model's public API and complicates ensuring `kept_from_entry_id` is always explicitly supplied on construction.

### 3. `Session.append_compaction()` Signature and Caller Updates

- **Decision**: Update `Session.append_compaction()` to accept:
  ```python
  def append_compaction(
      self,
      summary: str,
      kept_from_entry_id: str | None,
      tokens_before: int,
      details: dict[str, Any] | None = None,
  ) -> str:
  ```
  Update `src/kon/loop.py` (`Agent._check_compaction`) and `src/kon/runtime.py` (`ConversationRuntime.compact_now`) to pass `kept_from_entry_id=None`.
- **Rationale**: Preserves parameter position while replacing the legacy name cleanly; explicit `kept_from_entry_id=None` documents keep-nothing intent until B2 passes a computed cut-point ID.

### 4. Tail-Append After First Flush (`Session._flush()`)

- **Decision**: Introduce a single `Session._flush()` helper in `src/kon/session.py`:
  - If `not self._flushed`: call `self._write_all()`, set `self._flushed = True`, and set `self._persisted_entries_count = len(self._entries)`.
  - Otherwise (`self._flushed` is already `True`): if `self._persisted_entries_count < len(self._entries)`, open `self._session_file` in `"a"` mode, write `entry.model_dump_json() + "\n"` for each entry in `self._entries[self._persisted_entries_count:]`, and set `self._persisted_entries_count = len(self._entries)`.
  - Have both `Session._persist_entry()` (after the `has_assistant` guard) and `Session.ensure_persisted()` delegate to `self._flush()`, deleting the backfill full-rewrite branch (`if self._persisted_entries_count < len(self._entries) - 1: self._write_all()`).
- **Invariant & Rationale**: Once `_flushed` is `True`, the on-disk file already contains `header + entries[:_persisted_entries_count]` (and for loaded files, the exact original v1 bytes, header, legacy compaction entries, and any unknown/invalid lines skipped by `Session.load()`). Tail-appending only `self._entries[self._persisted_entries_count:]` guarantees that a loaded v1 session file is never rewritten—even on `/handoff` (`ensure_persisted()`) or when backfilling pre-assistant entries on the first assistant write.
- **Alternative considered (Option A — document full rewrites as exceptions)**: Rejected because `/handoff` invokes `ensure_persisted()` on the source session and loading a pre-assistant v1 session then appending triggers the backfill branch; either path would rewrite legacy `first_kept_entry_id` lines into v2 format and silently drop unknown lines skipped during load, violating append-only byte preservation.

## Risks / Trade-offs

- **Old v1 readers cannot open v2-compacted sessions** → Intentional design goal; explicitly verified by a test fixture replicating the v1 required-field `CompactionEntry` schema against both `kept_from_entry_id: null` and `kept_from_entry_id: "<id>"`.
- **Non-null `kept_from_entry_id` is persisted/reloaded but not yet resolved in `Session.messages`** → Explicitly out of scope for Issue #48 (belongs to B2); production callers only emit `None` in this step.
- **Pydantic `str` validation strictness** → Guarding against `bool`/non-`str` in the before-validator ensures invalid JSON types (`123`, `true`, `[]`) are always rejected regardless of Pydantic coercion settings.
- **Hand-edited JSONL missing a trailing newline** → Accepted pre-existing risk: if a hand-edited file lacks a trailing `\n`, append mode joins the newly appended line onto the last existing line. Fixing malformed hand-edited files is out of scope.

## Escalation

None. No Design Doc revisit triggers are hit.

## Work Item Boundaries

- **Single cohesive Work Item (`WI-1`)**: Owns all 5 files (`src/kon/session.py`, `src/kon/loop.py`, `src/kon/runtime.py`, `tests/test_compaction.py`, `tests/test_session_persistence.py`).
- **Why not split into parallel WIs**: Renaming `append_compaction`'s parameter (`first_kept_entry_id` → `kept_from_entry_id`) and changing `CompactionEntry` in `src/kon/session.py` directly breaks type-checking (`ty`) and tests in `loop.py`, `runtime.py`, and both test files until updated together. A split would serialize WI-2 behind WI-1 with zero parallel benefit and leave WI-1 failing `mise run check`.
