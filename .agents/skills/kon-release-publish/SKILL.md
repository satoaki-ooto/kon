---
name: kon-release-publish
description: Tag and create GitHub release for Kon with validation and rollback-safe steps
---

# Kon Release

Use this skill when the user asks to cut a new Kon version, tag it, and/or create a GitHub release.

## Inputs to confirm

- Target version (example: `26.12.28.0`)
- Base range for notes (usually previous tag, example: `v0.4.3..HEAD`)
- Whether to push `main`
- Whether to create GitHub release now

## Versioning requirement

- Kon uses CalVer in the form `YY.M.D.MICRO`, for example `26.12.28.0`.
- `YY.M.D` is the release date without zero padding. `MICRO` starts at `0` and increases for each additional release on the same day.
- Do not add prerelease or suffix forms such as `rc1`, `.post1`, or `.dev1`.

## Files to bump

- `pyproject.toml` → `[project].version`
- `src/kon/version.py` → fallback `VERSION = "..."`
- `uv.lock` → local package version block
- `README.md` → pinned install tag example `uv tool install git+https://github.com/satoaki-ooto/kon@v<version>` (and its surrounding `for example, \`v<version>\`` text)

## Release workflow

1. **Preflight**
   - `git status --short --branch` must be clean (or confirm with user)
   - `git tag --list` and `git log --oneline <prev_tag>..HEAD` to summarize changes

2. **Update CHANGELOG.md**
   - Replace the `## [Unreleased]` section's `- No changes yet.` with a new versioned heading: `## <version> - YYYY-MM-DD`
   - Use `git log --oneline <prev_tag>..HEAD` to categorize changes into `### Added`, `### Changed`, `### Fixed` sections
   - Credit external contributors with `- @username`
   - Commit message: `docs: update changelog for <version>`

3. **Version bump**
   - Update version in all files listed in "Files to bump" above

4. **Quality gates**
   - `uv run ruff format .`
   - `uv run ruff check .`
   - `uv run ty check`
   - `uv run pytest`

5. **Commit**
   - Commit message: `build: bump version to <version>`

6. **Tag**
   - Annotated tag: `git tag -a v<version> -m "v<version> ..."`
   - Include concise "changes since previous tag" bullets

7. **Push**
   - `git push origin main`
   - `git push origin v<version>`

8. **Create GitHub release**
   - If token exists at `~/.github-token`, call Releases API:
   - `POST /repos/<owner>/<repo>/releases` with:
     - `tag_name: v<version>`
     - `target_commitish: main`
     - `name: v<version>`
     - `generate_release_notes: true`
   - If 403 occurs, report missing token scopes/permissions (`contents:write` required)

## Important notes

- **Tagging and GitHub release are separate**:
  - Tag = git ref in repository
  - Release = GitHub object attached to a tag (notes/assets)
- You can do either independently, but most projects do both together for user-facing releases.
- If the tag is pushed but GitHub release fails, do **not** retag. Just fix auth and create the release for the existing tag.

## Output checklist to report

- Changelog updated for `<version>`
- Version bumped in all files (including the README pinned tag example)
- Checks passed
- Commit hash
- Tag created and pushed
- GitHub release URL (or exact error + remediation)
