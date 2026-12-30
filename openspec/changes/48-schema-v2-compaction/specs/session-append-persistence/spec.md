# Spec Delta

## MODIFIED Requirements

### Requirement: Byte-preserving append-only persistence for existing and resumed sessions
After a session is loaded from disk or already flushed, every successful persistence operation SHALL preserve the existing file's bytes as an exact prefix and SHALL append each newly added entry once in the current v2 JSONL format without rewriting prior records or the existing session header.

#### Scenario: Hand-written v1 fixture preserves exact byte prefix across append, repeated ensure_persisted, and reload
- **WHEN** a hand-written v1 JSONL fixture containing custom whitespace, a legacy compaction entry (`first_kept_entry_id`), and an extra unknown field is loaded via `Session.load()`, a new entry is appended, and `ensure_persisted()` is called multiple times
- **THEN** the file on disk begins with the exact original fixture bytes, retains `"version": 1` in its header, contains the appended entry once, and reloads via `Session.load()` with all original and appended entry IDs in order and no duplicates

#### Scenario: Ordinary append on a resumed session writes only new entries
- **WHEN** a persisted session containing user and assistant messages is loaded and additional entries are appended
- **THEN** the original file bytes remain an exact prefix and each new entry is appended once in order

#### Scenario: Resumed session with no assistant reply yet appends without rewriting
- **WHEN** a persisted session file containing a header and only non-assistant entries (no `AssistantMessage`) is loaded, a `UserMessage` is appended, and an `AssistantMessage` is later appended
- **THEN** the `UserMessage` is written to disk immediately after its own append (before any subsequent `AssistantMessage` is appended), the original file bytes remain an exact prefix throughout both appends, and all entries reload in order without duplicates

#### Scenario: Compaction before the next assistant reply appends without rewriting
- **WHEN** a resumed v1 session appends a new `CompactionEntry` (serialized with `kept_from_entry_id` and without `first_kept_entry_id`) before any new `AssistantMessage` and later appends an `AssistantMessage`
- **THEN** the `CompactionEntry` is written to disk immediately after its own append (before any subsequent `AssistantMessage` is appended), both entries are appended incrementally without rewriting prior bytes or the v1 header, and the exact original byte prefix and ordered IDs are preserved on reload

#### Scenario: Handoff source-session flush preserves original bytes and appends forward link once
- **WHEN** a loaded source session appends a `handoff_forward_link` custom message and calls `ensure_persisted()` (as performed by `ConversationRuntime.create_handoff()`)
- **THEN** the original source-session bytes remain an exact prefix, the `handoff_forward_link` entry is appended once, and repeated `ensure_persisted()` calls do not modify the file
