# Release agent-taskboard

[简体中文](release.zh-CN.md) · [Release workflow](../.github/workflows/release.yml)

**Pushing a release tag starts publication.** A maintainer selects the reviewed
commit and pushes one tag. GitHub Actions builds the distributions and handles
both destinations. No separate Twine upload or manual GitHub Release is needed.

| Trigger | Result |
|---|---|
| Push a `v*.*.*` tag | Verify the tag, build, publish to PyPI and create or refresh the GitHub Release. |
| `workflow_dispatch` with `publish_pypi: false` (default) | Verify and build only, even on a tag. Download the `release-dist` artifact for inspection. |
| `workflow_dispatch` with `publish_pypi: true` | Same publication path as a tag push. A branch or malformed tag fails verification. |

For publication, `GITHUB_REF` must be `refs/tags/vX.Y.Z` with three numeric parts.
`X.Y.Z` must match both `[project].version` in `pyproject.toml` and
`__version__` in `src/agent_taskboard/__init__.py`.

## 1. Prepare and review the release commit

- Set both versions. Move the bilingual [changelog](../CHANGELOG.md) entries
  to `## [X.Y.Z] - YYYY-MM-DD` using the actual date. Leave an empty
  `## [Unreleased]` above and update comparison links.
- Confirm PyPI Trusted Publishing is configured for this repository,
  `release.yml` and the `pypi` environment. Only the PyPI job requests
  `id-token: write`. Only the GitHub Release job requests `contents: write`.
- Check both READMEs for absolute links and keep local build artifacts out of Git.
  Run the checks below and confirm [CI](../.github/workflows/ci.yml) passes
  on Linux, macOS and Windows.

```bash
PYTHONPATH=src python3 -m agent_taskboard --version
TZ=UTC PYTHONPATH=src python3 -m unittest discover -s tests
TZ=Asia/Shanghai PYTHONPATH=src python3 -m unittest discover -s tests
bash examples/walkthrough.sh
```

For a rehearsal, run **Actions → Release → Run workflow** on the release
branch with publishing disabled. Inspect the wheel and sdist for unexpected
files, especially `.taskboard/`, tests, examples and local caches.

## 2. Push the tag once

From the verified release commit on `main`, derive the tag from the package
version. Check that the printed version is the intended release before pushing.

```bash
version=$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml","rb"))["project"]["version"])')
echo "v$version"
git tag -a "v$version" -m "Release v$version"
git push origin "refs/tags/v$version"
```

On Ubuntu with Python 3.13, `verify-and-build` checks the tag for publication,
runs both time zones, builds the sdist and wheel, runs `twine check --strict`,
installs the wheel in a clean venv and compares `atb --version`. It packages
both distributions and `SHA256SUMS.txt` as `release-dist`.

## 3. Verify both publication jobs

The jobs run independently after the build. Check both outcomes.

- **PyPI** uses OIDC Trusted Publishing in the `pypi` environment. Approve the
  environment if required. Only the wheel and sdist go to PyPI. Confirm the
  version and hashes on [PyPI](https://pypi.org/project/agent-taskboard/).
- **GitHub Release** checks the hashes and runs
  [gen_homebrew_formula.py](../scripts/gen_homebrew_formula.py) with the
  release sdist URL and its SHA-256. The release contains the wheel, sdist,
  `SHA256SUMS.txt` and `agent-taskboard.rb`. New releases use the versioned
  changelog section or fall back to `Release vX.Y.Z`.
- Download all four assets into an empty directory. Run `sha256sum --check SHA256SUMS.txt`
  there (`shasum -a 256 -c SHA256SUMS.txt` on macOS). The manifest covers the
  two distributions. Check the formula URL and sdist digest separately.
  The generator omits a redundant `version` for matching PyPI or GitHub Release
  sdist filenames. Updating a Homebrew tap remains a separate maintainer action.

## Recovery

Prefer rerunning just the failed job so it reuses the verified build. An existing
GitHub Release keeps its notes and gets replacement assets via `gh release upload --clobber`.
PyPI skips existing filenames. A rebuild can produce different bytes, so compare
hashes before announcing a release. Never move a published tag or reuse a version
to correct published files. Prepare a new patch release instead.
