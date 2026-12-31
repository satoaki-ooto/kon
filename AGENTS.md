# Agent Guidelines

## Environment & Tasks

- This project uses `mise`, `uv`, and `hk` (`mise.toml`, `.mise/tasks/`, `hk.pkl`).
- Python version is managed by `uv` via `.python-version`. Run `mise run setup` to sync dependencies and install `hk` git hooks.
- Common tasks (`mise tasks --local`):
  - `mise run format` (`fmt`): format Python code with Ruff
  - `mise run lint`: lint with Ruff
  - `mise run typecheck` (`tc`): type check with ty
  - `mise run test`: run pytest
  - `mise run test-py <python-version> [pytest-args...]`: run pytest in an isolated venv for a specific Python version (e.g. `mise run test-py 3.14`)
  - `mise run fix`: auto-fix formatting, lint, and `uv.lock` via `hk fix --all`
  - `mise run check`: run format check, lint, typecheck, `uv lock --check`, and pytest

## Code Style

- Don't add trivial docstrings. Only add docstrings when explaining complex functionality.
- Run `mise run format` (or `uv run ruff format .`) after editing or creating any files.
- If generating and running a Python script, use `uv run python` instead of `python`.

## Review Lessons

- Before implementing or opening a PR, read `REVIEW.md`. It lists recurring issues from past AI PR reviews by area, the review severity policy, findings already decided as won't-fix, and how to respond to bot findings.

## Testing

- Use `mise run test` (or `uv run python -m pytest`) for testing in general; after edits/writes
- If the user asks for e2e tests then run the kon-tmux e2e test if available

## Skills

- Kon supports registering a skill as a slash command by setting `register_cmd: true` in the SKILL.md frontmatter. If a user asks for a "registered" skill, include this field.

## Committing code

- `hk` runs `pre-commit` hooks (`ruff`, `ruff-format`, `uv-lock`) automatically on commit.
- If the user tells you to commit code, look at all the changes and create multiple commits if needed based on logical groupings
- Follow commit message conventions: `docs:`, `feat:`, `fix:`, `build:`, etc. for the commit prefix

## Pushing

- `hk` runs `pre-push` hooks (`ruff`, `ruff-format`, `ty`, `uv-lock`, `pytest`) automatically on push.
- If the user asks you to push code, run `mise run check` first before doing so
- Only if all checks pass without issues should you push; otherwise report the warnings/errors back to user and ask for next steps
- This repository has an `upstream` remote in addition to `origin`. Run `gh repo set-default origin` once per clone (it is also run by `mise run setup`) so `gh` commands target `satoaki-ooto/kon` instead of the upstream fork.
