# Tasks

## 1. WI-1 — Offline session continuity (#69, after #47 and #53)

- [x] 1.1 Add the shared integration scenario and isolated fresh v2 and resumed v1 fixtures. Check automatic compaction with a tool pair, new turns, manual compaction, reload and handoff in order against the delta. Stop at the first mismatch with a fixture-specific diff. Run the checks below and compare evidence against #39 Phase 1 criteria, reporting remaining gaps before parent closure.

  検証: Both variants pass independently without API keys or live calls, regression suites pass and the project check succeeds.

  ```sh
  uv run python -m pytest -x tests/test_session_continuity.py
  uv run python -m pytest tests/test_compaction*.py tests/test_retention_boundary.py tests/test_session_*.py tests/test_handoff*.py tests/ui/test_input_handoff.py tests/test_context_window_override.py
  mise run check
  ```
