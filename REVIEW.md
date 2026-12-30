# Review Guidelines

Review policy for AI reviewers (Devin Review, Kilo Code Review) and for agents that implement or self-review changes in this repo. The rules come from about 290 past bot findings on PRs #2–#62.

## How to review

- Report only defects you can tie to a concrete failure: inputs, code path, and wrong outcome. Cite `path:line`. Mark anything you have not traced through the code as unverified, and leave out speculative style comments.
- One root cause gets one finding. Name the other affected call sites in the same comment instead of posting one finding per site.
- Before posting, read the existing threads. Do not re-raise a finding that the author answered with "Kept as-is", "Intentional", or "Not blocking ... handled in #N", or that appears under "Decided findings" below. Raise it again only if new code changes the premise.
- On later pushes, check whether earlier findings are fixed, and focus on code changed since the last review.
- Normative specs live in `openspec/specs/` and `docs/design/`. When code disagrees with them, report the code defect and quote the spec.
- PR titles starting with `[WIP]` are work in progress. Report only blocking issues on them.
- Write review comments in English.

## Out of scope: documentation

Do not review documentation additions or changes. This covers:
- Markdown and text docs: `*.md` anywhere (including `README.md`, `CHANGELOG.md`, `AGENTS.md`, `CLAUDE.md`, `REVIEW.md`), plus `docs/`, `docs.local/`, and `openspec/`.
- Images and other assets under `docs/`.

Rules:
- Post no inline comments on these files, and do not raise findings about their wording, accuracy, diagrams, or consistency with code.
- If a PR changes only documentation, skip the review. Post at most a one-line summary saying it was skipped, and use 0 sub-agents.
- For mixed PRs, review only the non-documentation files. Do not report missing or outdated docs, README, or CHANGELOG entries.
- Exception: `src/kon/builtin_skills/**/SKILL.md` and other files loaded at runtime are product code, not documentation. Review them normally.
- You may still read docs as context, for example specs in `openspec/specs/` and `docs/design/`, to judge whether code is correct.

## Severity

Blocking (Kilo `CRITICAL`, Devin red):
- Loss or silent truncation of session history or retained context.
- Partial or failed LLM output persisted as a successful compaction summary or handoff.
- Credentials sent without TLS verification, or written where they should not be.
- Requests that exceed the model's context or output limits for supported configs.
- A broken install or `uv sync` on a supported platform or Python version (3.12–3.15).

Warning (Kilo `WARNING`, Devin orange): resource leaks, races, settings that skip some paths, CI/hooks that skip checks, and missing tests for a new failure path.

Suggestion: test robustness, refactors. Never block on these.

## Hotspots

### HTTP, TLS, OAuth (`src/kon/llm/base.py`, `llm/providers/`, `llm/oauth/`)
- A shared setting (TLS, timeouts, proxy) must reach every transport: Codex SSE and WebSocket, Copilot, and OAuth exchange and refresh for Copilot, OpenAI, and xAI.
- A custom `httpx2` client must keep the SDK defaults: `follow_redirects=True`, the connect timeout, certifi CAs, and connection cleanup.
- `insecure_skip_verify` applies only to inference. OAuth calls must pass `allow_insecure=False`.
- Credential writes resolve symlinks (`realpath`) before the atomic replace.

### Stream completion (`core/completion.py`, `core/compaction.py`, `core/handoff.py`)
- Success means `StopReason.STOP` with non-empty text and an upstream completion signal. `LENGTH`, `ERROR`, `INTERRUPTED`, a missing `StreamDone`, and `StreamDone(ERROR)` without `StreamError` are failures that leave history unchanged. Spec: `openspec/specs/stream-completion/spec.md`.
- Every stream is closed in `finally`, including the first attempt before a retry. A cleanup error must not replace the original exception or cancellation.

### Provider lifecycle (`runtime.py`, `llm/base.py`, `llm/providers/`)
- Never close a client that an active stream still uses. Retired or closed providers must reject new streams.
- Close eagerly created `_http_client` even when `_client is None` (Copilot). Do not leak per-stream clients (xAI).
- Snapshot and detach the retired-client list before closing. Never close loop-bound clients on a fresh `asyncio.run()` loop.
- Resolve the effective provider once, and use it for both the request and `Session`. Use provider-aware catalog lookups only. Rebuild the provider when the model or `base_url` changes, because compatibility settings are computed in `__init__`.

### Session JSONL (`session.py`)
- Advance the persisted count per entry, only after a successful write. A skipped entry breaks the `parent_id` chain and hides earlier history on resume.
- Before appending, ensure a trailing newline. Rewrite the whole file if it is empty or has no header, and watch for TOCTOU races around `exists()`.
- Handle a truncated UTF-8 tail (`UnicodeDecodeError`), not only `JSONDecodeError`.
- Unsupported versions raise an explicit error that names the file. A schema field that is accepted must also be honored by `Session.messages`.

### Context budget (`core/compaction.py`, `core/token_estimation.py`, `loop.py`, `cli.py`)
- The output cap comes from the same reserve as `is_overflow`, so input plus output fits the window. Tests cover small windows (8k, and values below 4).
- The endless-compaction guard must not depend on `stop_reason`, because repeated `TOOL_USE` turns count too. Set `did_compact` only on success.
- The latest-usage scan stops at the latest `CompactionEntry`.
- Budgets include the summarization instruction and a margin, and define what happens when the budget is exhausted.
- When an effective limit changes, the comments in `defaults/config.toml` must match the code.

### Dependencies (`pyproject.toml`, `uv.lock`)
- Check wheel coverage: Intel macOS, Apple Silicon on macOS 11–14, and Python 3.15.
- Read upstream changelogs for behavior changes. Past breakages: Rich `<kbd>`, readability on a hidden root, httpx2 trust roots, Anthropic auth headers on Azure.
- Flag direct dependencies that are no longer imported.

### Tooling (`.mise/tasks/`, `hk.pkl`, `.github/workflows/`, `renovate.json`)
- Run `uv lock --check` before any `uv run`, and use `--locked` everywhere.
- Hook and CI path filters include `uv.lock`, `.python-version`, `defaults/config.toml`, and `builtin_skills/*/SKILL.md`. A required check must not be skipped by a `paths` filter.
- Pin Actions to a commit SHA, and pin tool versions.
- Scripts run from git hooks strip all `git rev-parse --local-env-vars`. Keep shell portable (`sha256sum` or `shasum`), and validate arguments before using them in paths.
- Releases use `--verify-tag` and a `^v\d+(\.\d+){3}$` tag. Versions in `pyproject.toml`, `version.py`, and `uv.lock` must agree.

### Tests (`tests/`)
- Assert observable behavior, not private helpers. A mock must record the kwargs it receives instead of discarding them.
- Cover every sibling implementation: all providers and OAuth flows, and both `switch_model` and `load_session`.
- Cleanup tests use `NonSelfClosingStream` (`tests/conftest.py`), because `LLMStream.__anext__` closes itself.
- Race tests pause the operation midway (for example with a gate) before changing state.
- Keep access to library private attributes in one helper.

### Hygiene
- Flag stray non-documentation files unrelated to the PR (for example a committed scratch `a.txt`).

## Skip or skim

- `uv.lock` hunks: check them only for platform and Python coverage. Do not review resolver output line by line.
- `__pycache__/` and other generated files.

## Decided findings (do not re-raise)

- Token estimate is 4 characters per token (#44). CJK underestimation is handled by calibration (#45).
- `estimate_tool_tokens` serializes the full `ToolDefinition` on purpose.
- An empty `kept_from_entry_id` is accepted at load time. The fallback is in B2 (#49).
- The Codex connect timeout stays at 30 seconds for VPN and proxy setups. The SDK's 5-second connect timeout is capped by the configured value.

## For implementing agents

- Self-review against this file before pushing, then run `mise run check`.
- Bots do not review documentation, so keep docs, README, and CHANGELOG in sync with code yourself. Commit no unrelated files, record removals and distribution changes in `CHANGELOG.md`, keep design-doc diagrams consistent with their normative text, and point install docs to the fork with pinning and update steps.
- Reply to every bot finding. Use "Fixed in `<sha>`: ..." with the test that covers it, "Kept as-is: <reason>", or "Not blocking: tracked in #N". Resolve the thread after replying. When a new decision is made, add it to "Decided findings".
- Bots read this file from the base branch (Kilo), so edits take effect only after merge. Kilo truncates the file after 10,000 characters. Keep it well under that limit by tightening wording.
