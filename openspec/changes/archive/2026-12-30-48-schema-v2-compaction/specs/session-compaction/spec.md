# Spec Delta

## MODIFIED Requirements

### Requirement: Existing keep-nothing and overflow mode behaviors are preserved
Compaction SHALL preserve keep-nothing persistence by emitting `kept_from_entry_id=None` and SHALL preserve the configured `pause` and `continue` overflow behaviors across initial and iterative compactions.

#### Scenario: Keep-nothing compaction replaces prior LLM context with summary pair
- **WHEN** automatic or manual compaction completes (first or subsequent)
- **THEN** the persisted compaction entry records `kept_from_entry_id=None` and the resulting LLM context view before any subsequent turn contains only the synthetic summary pair (plus the synthetic continuation user message when automatic compaction runs in `continue` mode)

#### Scenario: Automatic compaction in continue mode injects continuation message and continues
- **WHEN** automatic compaction succeeds with `on_overflow` configured to `"continue"`
- **THEN** the system appends the compaction entry with `kept_from_entry_id=None`, appends the synthetic continuation user message after it, and continues the agent loop

#### Scenario: Automatic compaction in pause mode stops without continuation message
- **WHEN** automatic compaction succeeds with `on_overflow` configured to `"pause"`
- **THEN** the system appends the compaction entry with `kept_from_entry_id=None` without a synthetic continuation user message and stops the agent loop after compaction
