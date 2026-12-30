# How to Contribute to Bagel

## Found a Bug?

The Bagel project uses GitHub as its bug tracker. To report a bug, sign in to your GitHub account, navigate to [GitHub Issues](https://github.com/Extelligence-ai/bagel/issues), and click **New issue**. Before creating a new bug entry, we recommend searching existing issues first to avoid duplicates.

## Have a Patch That Fixes a Bug or Improves Bagel?

First, create a GitHub issue as described above. Then, create a new branch using the following naming convention: "category/short-description." For example:

- `fix/my-bug-fix` for bug fixes
- `feature/new-feature` for adding new features
- `doc/add-readme` for documentation improvements
- `issue/publish-pypi` for all other changes

Please use **kebab-case** for "short-description." Refer to the [kebab-case guide](https://developer.mozilla.org/en-US/docs/Glossary/Kebab_case) if you're unfamiliar with it.

Once your branch is ready, file a Pull Request (PR) against the `main` branch. In the PR description, please add text like "Closes #10" to automatically link and close the associated issue once the PR is merged.

## Working in Stacked PRs? Land Them via a Tip PR

For large arcs we review work as a stack of small PRs (each based on the previous branch), then **land the whole stack with a single "landing PR" from the stack's tip to `main`**, which the reviewer approves as the final gate. Do not merge stacked PRs individually into `main`.

Why: GitHub's branch protection interacts badly with stacks — retargeting a PR to `main` dismisses its approvals, and deleting a base branch closes child PRs un-reopenably. The landing PR keeps the audit trail honest instead: each constituent PR carries its own review, and the landing PR (which links them all) gets one final approval of the integrated whole.

Mechanics: verify the tip merges clean (`git merge-tree --write-tree origin/main <tip>`), open the landing PR listing every constituent PR, and after it merges, close the constituents with a comment pointing at the landing PR. Never delete branches mid-landing; sweep them afterwards.

## Releases

- Versions follow [semver](https://semver.org). A PR that changes what an image contains bumps `version` in `pyproject.toml` (see `AGENTS.md`); merging to `main` publishes the container images but **nothing else**. PyPI, the MCP registry and the GitHub Release only move when someone does the steps below. **The owner decides when to tag** a release; contributors and agents do not push tags or run the publish workflows.
- Release steps, in order:
  1. Wait for the `publish.yaml` runs on the release commit to finish green, so `ghcr.io/extelligence-ai/bagel/ros2-kilted:<version>` (and the other images) exist.
  2. Push an annotated tag on that commit: `git tag -a vX.Y.Z <commit> -m "Bagel X.Y.Z"` then `git push origin vX.Y.Z`. The tag must equal the `pyproject.toml` version. This is what publishes to PyPI (`pypi-publish.yaml`, trusted publishing, `pypi` environment); there is no other trigger.
  3. Verify PyPI shows the version (`https://pypi.org/pypi/bagel-mcp/json`), then check a clean install: `uvx --refresh --from 'bagel-mcp[ros]==X.Y.Z' bagel-mcp --help`. A PyPI upload cannot be replaced; to withdraw one, yank it on pypi.org and fix forward with the next patch.
  4. Run the `mcp-registry-publish.yaml` workflow on `main` (`gh workflow run mcp-registry-publish.yaml --ref main`). `server.json` must already pin an image tag that exists (step 1). Registry versions are immutable.
  5. Create the GitHub Release for the tag (`gh release create vX.Y.Z --notes-file ...`; breakfast-themed names encouraged). If several versions shipped since the last release, say so in the notes.
- The scheduled `release drift` workflow (`scripts/check_release_drift.py`) fails when PyPI, the MCP registry or the latest GitHub Release is behind `pyproject.toml` on `main` for more than 3 days after the version last changed. Its message names what is behind and which step above fixes it.
- **Big release waves ship as prereleases first** (`vX.Y.0-beta.1`, marked pre-release on GitHub) with written graduation criteria — a beta without an exit plan rots. `latest` Docker tags and the *Latest* release pointer stay on stable until GA.
- **Individual risky features are labeled beta/experimental at the feature level** (README, runbook, and tool descriptions) rather than holding back the whole release; the label states what would graduate it. Never retroactively mark a shipped release as pre-release.

## Developing Bagel

To install the development PyPI dependencies, run:

```sh
uv sync --dev
```

### Pre-commit Hooks

Before pushing any commits, run the hooks in [.pre-commit-config.yaml](.pre-commit-config.yaml). They enforce linting and formatting. See [quality contracts and CI rollout](doc/runbooks/quality.md) for test dependencies, coverage, type checks, and required repository settings.

To set up the pre-commit hooks for the first time, run these commands from the repository root:

```sh
uv sync --dev  # install the pre-commit PyPI package
uv run pre-commit install  # install the pre-commit hooks
```

After this initial setup, pre-commit hooks will automatically run each time you commit changes.

### Linting

We use [`ruff`](https://docs.astral.sh/ruff/) for linting Python code. Run it with:

```sh
uv run ruff check ./
uv run ruff format --check
uv sync --locked --group quality
uv run --no-sync mypy
```

For Dockerfiles, we use [hadolint](https://github.com/hadolint/hadolint). Run it with:

```sh
hadolint docker/Dockerfile.*
```
