# Contributing

## Project scope
The SDK targets Python 3.12-3.14 (`>=3.12,<3.15`) and includes:

- Core SDK package under `packages/core/src/imednet/`
- Workflow orchestration package under `packages/plugins-workflows/src/imednet_workflows/`
- Airflow provider package under `packages/providers-airflow/src/apache_airflow_providers_imednet/`
- Database sinks plugin package under `packages/plugins-sinks/src/imednet_sinks/`
- Terminal user interface plugin package under `packages/plugins-tui/src/imednet_tui/`
- Docs, tests, examples, and tooling in their directories

`AGENTS.md` is the authoritative contributor contract for architecture boundaries,
quality gates, and release expectations.

## Workspace package boundaries
- `packages/core/src/imednet/`: SDK transport, endpoints, models, CLI surface.
- `packages/plugins-workflows/src/imednet_workflows/`: higher-level workflows built on the SDK.
- `packages/providers-airflow/src/apache_airflow_providers_imednet/`: Airflow hooks, operators, and sensors.
- `packages/plugins-sinks/src/imednet_sinks/`: database export sinks (MongoDB, Neo4j, Snowflake).
- `packages/plugins-tui/src/imednet_tui/`: Textual terminal user interface and CLI plugin.

For the architecture view, see `docs/explanation/architecture.rst`.

## Prerequisites
- Python 3.12, 3.13, or 3.14 (`>=3.12,<3.15`); Python 3.11 support has been dropped, so recreate existing Python 3.11 or older virtual environments.
- [Make](https://www.gnu.org/software/make/) (optional, for building docs)

## Setup
**uv** and **Hatch** are the mandatory tools for repository environment setup.

Hatch uses `uv` as a backend installer. Ensure `uv` is installed (`hatch` can also be invoked via `uvx hatch`).

To initialize the locked development workspace `.venv` with all five packages, member extras, and the default `dev` dependency group:

```bash
uv sync --locked --all-packages --all-extras
```

To also install Sphinx and documentation dependencies for local docs builds, include `--group docs` (or run `hatch run docs`, which invokes `uv run --locked --group docs`):

```bash
uv sync --locked --all-packages --all-extras --group docs
```

To interactively configure your `.env` credentials, endpoints, and test flags, run:

```bash
bash scripts/wizards/setup-imednet-env.sh
```

To run the canonical static and coverage verification gate across all five packages:

```bash
hatch run verify
```

To run the unified quality and security scanner suite (Ruff, MyPy, Vulture, `uvx`-isolated Semgrep, universal `uv.lock` `pip-audit` via `scripts/audit_dependencies.py`, Pylint, etc.) on the active Python 3.12-3.14 interpreter:

```bash
hatch run lint:all
```

To run the testing suite:

```bash
hatch run test
```

### Pre-commit hooks
To install the lightweight pre-commit hooks for automatic formatting, lint fixes, non-mutating spell checking, and secret leak prevention:

```bash
uvx pre-commit install
```

Our pre-commit configuration is optimized for developer velocity: hooks execute in <1.5s on staged files only (`ruff-format`, `ruff-check --fix`, non-mutating `typos --force-exclude`, `detect-secrets`, root sanitization, and model-scoped `python -m imednet.models.engine --check`). Slower, whole-codebase checks (`mypy`, `python -m imednet.models.engine --typecheck`, `pytest`, `pylint-sim`, `vulture`, `pip-audit`) are reserved for pre-PR verification and CI.

## Issue reporting and triage
The repository uses a documented issue operating model for intake, prioritization,
and decomposition. Before opening or triaging an issue, review:

- `docs/reference/issue_management.rst` for title conventions, label taxonomy, and hierarchy
- `docs/reference/project_standards.rst` for engineering and verification standards
- `docs/reference/triage_playbook.rst` for maintainer triage workflow

Issue titles should use the format `<type>(<area>): <concise outcome>`, for example
`bug(http): delegate URL path construction to httpx` or
`refactor(core): decouple async and sync client hierarchies`.

## Validation
Run before committing (works across Python 3.12, 3.13, and 3.14 without requiring a separate Python 3.12 installation; `quality:all` shares the exact `scripts/audit_dependencies.py` universal `uv.lock` audit and `uvx`-isolated Semgrep check enforced by CI):

```bash
uvx pre-commit run --all-files
uv run python -m imednet.models.engine --check
uv run python -m imednet.models.engine --typecheck
hatch run verify
uvx hatch run quality:all
hatch run docs
```
Coverage must stay ≥ 90% across all five workspace packages (`imednet`, `imednet_workflows`, `apache_airflow_providers_imednet`, `imednet_sinks`, and `imednet_tui`).

### Containerized Integration Tests

To run the containerized integration tests for the MongoDB and Neo4j sinks locally using ephemeral Docker containers, run the following single command:

```bash
(trap 'docker compose down -v' EXIT && docker compose up -d --wait --wait-timeout 120 && IMEDNET_TEST_CONTAINERS=1 uv run pytest -o addopts="" packages/plugins-sinks/tests/integration/test_containerized_sinks.py -v)
```

This spins up the required database containers, waits for service initialization, enables the `IMEDNET_TEST_CONTAINERS=1` gate for `packages/plugins-sinks/tests/integration/test_containerized_sinks.py`, and tears the containers and volumes down afterwards (even if a test fails).

## Strict typing enforcement
Strict static typing (`strict = true` in `[tool.mypy]`) is enforced across all five workspace packages, examples, and endpoint typing contracts.

### Current baseline
- `packages/core/src/imednet`: **0** mypy errors
- `packages/plugins-workflows/src/imednet_workflows`: **0** mypy errors
- `packages/providers-airflow/src/apache_airflow_providers_imednet`: **0** mypy errors
- `packages/plugins-sinks/src/imednet_sinks`: **0** mypy errors
- `packages/plugins-tui/src/imednet_tui`: **0** mypy errors
- `examples`: **0** mypy errors
- `tests/typing/endpoint_contracts.py`: **0** mypy errors

### Typing rules
- Keep `[tool.mypy]` `strict = true` across all five workspace packages, examples, and endpoint contracts (`uv run mypy packages examples tests/typing/endpoint_contracts.py`).
- `imednet.models.*` and `imednet.errors.*` additionally retain explicit strict overrides, generated `.pyi` stub parity (`uv run python -m imednet.models.engine --check`), and unshadowed stub-free model body checking (`uv run python -m imednet.models.engine --typecheck`).
- `ignore_missing_imports` must stay scoped only to third-party modules that do not ship complete typing information, and `disallow_subclassing_any = false` is scoped solely to `apache_airflow_providers_imednet.*` for untyped Airflow base classes.
- CI enforces strict `mypy` across all five packages so typing regressions cannot land.

### Top `Any` / dynamic typing hotspots (tracked TODOs)
- TODO (#938): reduce `Any` leakage in dynamic endpoint interfaces used by core
  generic endpoint patterns.
- TODO (#873): tighten plugin loading and endpoint surface typing in workflow
  orchestration paths.
- TODO (#935): complete sync/async interface separation to remove ambiguous
  endpoint capability typing.

## Credential redaction requirement
- Never log, print, persist, or surface API credentials in plaintext.
- Keep `ApiKeyAuth`/error message masking intact and add or update unit tests when
  touching auth, transport, logging, or CLI error paths.
- HTTP transport intentionally suppresses `httpx`/`httpcore` request logs during
  SDK calls to prevent accidental header/query leakage.

## HTTP transport mocking
- Use `respx` for tests that exercise `Client` or `AsyncClient` HTTP behavior.
- Do not patch `Client._client.request`, `AsyncClient._client.request`, or executor
  `send` callables just to intercept outbound `httpx` traffic.
- Prefer strict routers such as
  `@respx.mock(assert_all_called=True, assert_all_mocked=True)` so unmocked requests
  fail fast and unused routes are caught.
- Validate request construction inside the route handler when needed (for example,
  query parameters, dynamic URLs, and retry behavior).

## Package metadata and versioning
- The package metadata lives in `packages/*/pyproject.toml`.
- Never manually edit package versions in `packages/*/pyproject.toml`.

## Release workflow
Releases are fully automated and driven by merged PR titles:

1. Ensure your PR title follows Conventional Commits. Supported prefixes are `feat:`, `fix:`,
   `chore:`, `docs:`, `ci:`, `test:`, `refactor:`, `perf:`, and `revert:`. The CI
   `Semantic PR Title` check enforces this.
2. Ensure your branch is up to date and all validation checks pass:
   ```bash
   uvx pre-commit run --all-files
   hatch run verify
   uvx hatch run quality:all
   hatch run docs
   ```
3. Merge to `main` using **Squash and merge** so the PR title becomes the merged commit message.
4. The `Automated Release` workflow runs `release-please` in manifest mode on eligible `main` pushes and
   opens/updates a Release PR with calculated semantic version and changelog updates for the package
   manifests under `packages/`.
5. Maintainers trigger publication by approving and merging the bot-created Release PR.
6. Do not run manual publish commands (`python -m build`, `twine upload`) from contributor branches.

### How releases work

For release questions, share a public run link, package and failing step in
[Discussion #2497](https://github.com/fderuiter/imednet-toolkit/discussions/2497).
Remove sensitive data from logs and screenshots before posting.

The repository uses [`release-please`](https://github.com/googleapis/release-please) in **manifest
mode** (`release-please-config.json` + `.release-please-manifest.json`). Each workspace package
has an independent version and changelog:

| PyPI package | Workspace path | Config key |
|---|---|---|
| `imednet` | `packages/core/` | `packages/core` |
| `imednet-workflows` | `packages/plugins-workflows/` | `packages/plugins-workflows` |
| `apache-airflow-providers-imednet` | `packages/providers-airflow/` | `packages/providers-airflow` |
| `imednet-plugins-sinks` | `packages/plugins-sinks/` | `packages/plugins-sinks` |
| `imednet-tui` | `packages/plugins-tui/` | `packages/plugins-tui` |

**Tag format:** release-please creates package-specific Git tags when a Release PR is merged:

| Package | Tag format | Example |
|---|---|---|
| `imednet` | `imednet-v<version>` | `imednet-v1.1.0` |
| `imednet-workflows` | `imednet-workflows-v<version>` | `imednet-workflows-v1.1.0` |
| `apache-airflow-providers-imednet` | `apache-airflow-providers-imednet-v<version>` | `apache-airflow-providers-imednet-v1.1.0` |
| `imednet-plugins-sinks` | `imednet-plugins-sinks-v<version>` | `imednet-plugins-sinks-v1.0.1` |
| `imednet-tui` | `imednet-tui-v<version>` | `imednet-tui-v1.0.0` |

#### From a change to a release PR

Use a Conventional Commit title and check the final squash message. For example,
`fix(core): preserve empty fields during export` normally proposes a patch for a change
under `packages/core/`. A new feature (`feat`) normally proposes a minor release. Flag a
breaking change with `!` or a `BREAKING CHANGE:` footer and describe the migration. The
[configuration](release-please-config.json) maps package paths and changelog sections.
The [manifest](.release-please-manifest.json) tracks versions by path. Check the files
changed as well as the title when reviewing which packages are included.

[Automated Release](.github/workflows/release-please.yml) runs on eligible pushes to
`main` and supports manual dispatch on `main`. Changes confined to docs, examples or
Markdown generally skip the push trigger. Package READMEs and Markdown under package
source directories are exceptions. A maintenance change can also run successfully
without producing a release PR.

Release Please collects releasable changes into the bot's `chore: release main` PR.
When the PR changes, the workflow runs `uv lock` and commits any lockfile diff. Wait
for checks on the latest commit. Before merging, review the following items.

- Match affected packages, version bumps, manifest entries and changelogs to the changes.
- Check dependency bounds and `uv.lock`. Review migration notes for breaking changes. Built release
  wheels emit SemVer major upper bounds (`<{major + 1}.0.0` for `>=1.0.0`, `<0.{minor + 1}.0` for
  `0.x`) for internal workspace dependencies so future minor `packages/core` releases do not require
  companion bumps. Before `imednet 2.3.0` ships, publish a one-time transitional patch release of
  the four companion packages (`imednet-plugins-sinks`, `imednet-tui`, `imednet-workflows`, and
  `apache-airflow-providers-imednet`) so PyPI carries `<3.0.0` wheels instead of legacy `<2.3.0`
  bounds.
- Confirm required checks passed and the release is intended now. Merging this PR
  authorizes the automated release. Leave it open to accumulate more changes.

#### From a merged release PR to PyPI

1. **Identify the release.** Release Please creates package tags and GitHub Releases.
   Automated Release resolves the release commit and passes its SHA and released
   paths to [Release](.github/workflows/release.yml). If a rerun finds existing
   releases, [the planner](scripts/release_plan.py) compares the manifests before
   and after the push. With no new releases or version bumps, publishing stays idle.
2. **Check and build.** The plan checks package versions and GitHub Releases. For
   the automatic handoff, each tag must resolve to the release SHA. The build creates
   wheels, source distributions, SHA-256 checksums and CycloneDX software bills of
   materials (SBOMs). Tests can include dependent packages beyond the publish list.
3. **Verify artifacts.** The release gate checks workspace quality, applicable wheel
   tests and coverage, contracts, metadata and clean-room source rebuilds. Investigate
   a failed gate before retrying. Keep publication inside the workflow.
4. **Publish companions first.** Each publish job checks PyPI for the version before
   attesting provenance and the SBOM and uploading via [Trusted Publishing](https://docs.pypi.org/trusted-publishers/).
   Core checks that its companion dependencies exist on PyPI before uploading.
   The `pypi` environment uses OpenID Connect (OIDC) for short-lived publishing
   credentials. The release App key belongs only in `release-please`.
5. **Confirm delivery.** Check the matching GitHub Releases for `SHA256SUMS` and
   SBOMs, and confirm the intended versions on PyPI. The parity job checks selected
   packages, dry-runs every core extra and runs the public quick
   start when core is included. Scheduled parity covers the full manifest.

#### Verify authentication and recover a failed release

Open the [Automated Release runs](https://github.com/fderuiter/imednet-toolkit/actions/workflows/release-please.yml)
for the relevant commit. In **Release Please**, verify **Mint GitHub App Token** and
**Run Release Please** both succeeded. A skipped **Publish Released Packages** is
expected when the run only updates a PR. Verify publication separately for a release.

| Symptom | Maintainer action |
|---|---|
| Credential check or token mint fails | Check both secret names, the App **Client ID**, the full matching PEM with line breaks, installation access and the three permissions below. Never print credentials in logs. |
| Expected PR or checks are missing | Check the push filters, squash title, affected paths and existing release PR. Inspect the token step and checks on the latest lockfile commit. |
| Version or tag mismatch | Compare the planned paths, manifest, package metadata and tag SHA with the release commit. Stop and investigate before retrying. Preserve published tags and assets. |
| Some uploads succeeded | Check each package on PyPI and its GitHub Release assets. The workflow skips already published versions and preserves existing checksums. Verify missing assets separately because skipped uploads also skip checksum artifact creation. |

Prefer rerunning the original failed run after correcting the cause. For manual
publication recovery, open [Release](https://github.com/fderuiter/imednet-toolkit/actions/workflows/release.yml)
and choose **Run workflow**. Select the matching release tag for one package, or
verify the intended versions on `main` and supply comma-separated workspace names
such as `core,plugins-sinks`. **An empty packages input on main selects all configured
packages.** This can publish real distributions. Review the selected ref and package
list before dispatch. Use Automated Release on `main` to reconcile release PRs and tags.

A missing Pending Trusted Publisher can cause a first upload to fail with HTTP 400 (`Non-user identities cannot create new projects`). If `publish-companions`
or `publish-core` fails on a new project (`project_exists=false`), the workflow prints the exact
Pending Trusted Publisher fields. To recover:

1. Open [PyPI Publishing Settings](https://pypi.org/manage/account/publishing/) (or run
   `bash scripts/wizards/setup-pypi-oidc.sh` to inspect live PyPI status and walk through setup).
2. Under **Add a new pending publisher**, register each unpublished distribution (`imednet-workflows`,
   `imednet-plugins-sinks`, `imednet-tui`, `apache-airflow-providers-imednet`, or any newly added
   workspace package) using:
   - **PyPI Project Name:** `<distribution-name>`
   - **Owner:** `fderuiter`
   - **Repository name:** `imednet-toolkit`
   - **Workflow name:** `release.yml`
   - **Environment name:** `pypi`
3. Retry the failed run or use the scoped manual recovery above. Confirm the
   selected distributions are on PyPI and inspect the parity job and release assets.

**Version pinning:** to pin a specific release of each package:

```bash
pip install "imednet==1.1.0"
pip install "imednet-workflows==1.1.0"
pip install "apache-airflow-providers-imednet==1.1.0"
pip install "imednet-plugins-sinks==1.0.1"
pip install "imednet-tui==1.0.0"
```

Changelogs and release notes per package are available on
[GitHub Releases](https://github.com/fderuiter/imednet-toolkit/releases).

#### Release credentials and maintenance

- Automated Release requires a GitHub App installed only on `imednet-toolkit` with read/write
  access to Contents, Issues, and Pull requests. Its short-lived token lets release PR updates
  trigger CI. The same `RELEASE_PLEASE_CLIENT_ID` and `RELEASE_PLEASE_PRIVATE_KEY` secrets in the
  `release-please` environment also enable automatic CI checks on
  `.github/workflows/pre-commit-autoupdate.yml` PRs (falling back to `github.token` when unset).
  Restrict the `release-please` environment to the `main` branch and store
  `RELEASE_PLEASE_CLIENT_ID` and `RELEASE_PLEASE_PRIVATE_KEY` there with
  `gh secret set --env release-please`. If token creation fails, correct the credentials or
  installation permissions and rerun the failed job. For initial setup, run:
  ```bash
  bash scripts/wizards/setup-release-please-app.sh
  ```
- Keep the App private, disable webhooks and grant access only to this repository.
  Review changes to release workflows and scripts before merging. Keep actions pinned
  to full commit SHAs. The Release Please job uses read-only built-in permissions for
  recovery checkout and the App installation token for writes. The publishing workflow
  declares its own job permissions.
- To [rotate a key](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/managing-private-keys-for-github-apps),
  generate a new key on the same App, update the environment secret, verify a fresh
  token mint, then revoke the previous key in the App settings. Remove temporary PEM
  copies. If exposure is suspected, revoke the affected key promptly and review runs
  and repository activity. Keep private keys and tokens out of issues and discussions.
- Publishing requires PyPI Trusted Publishers (OIDC) configured for each package on PyPI (using
  Pending Trusted Publishers for brand-new projects; zero long-lived PyPI API tokens are used in CI).
  An interactive wizard is available to inspect live PyPI state and guide this multi-package setup:
  ```bash
  bash scripts/wizards/setup-pypi-oidc.sh
  ```

#### Other repository settings

- Live CI testing is an explicitly approved, manual workflow. It requires the `live-testing`
  GitHub environment and valid credentials; scheduled smoke testing has been retired:
  ```bash
  bash scripts/wizards/setup-ci-live-testing.sh
  ```
- Configure branch protection (ruleset `Protect main`) on `main` to require pull request reviews
  and the canonical required status checks declared in `.github/required-status-checks.json`:
  `Workspace Quality & Security`, `Semantic PR Title`, `Plan CI Execution`, `Build Distribution`,
  `Hermetic Integration Sandbox`, `Validate Package Consumption`, and `Build Documentation`. Run
  `python3 scripts/verify_branch_protection.py --exact` to verify that live branch protection on
  `main` matches the canonical check list with no stale or extra required checks (omit `--exact`
  only during an active cutover transition). To reconcile the live ruleset locally with a
  maintainer token (`GITHUB_TOKEN` or `GH_TOKEN` having repository administration write access),
  preview planned additions and removals with
  `python3 scripts/verify_branch_protection.py --dry-run`, execute step 1 of a zero-gap cutover
  with `python3 scripts/verify_branch_protection.py --cutover-additive`, verify the new checks on
  a pull request and a `merge_group` run, and then apply exact parity with
  `python3 scripts/verify_branch_protection.py --apply`.

## Conventions
- DRY + SOLID. Line length 100.
- Use Conventional Commit prefixes in PR titles (`feat:`, `fix:`, `chore:`, `docs:`, `ci:`,
  `test:`, `refactor:`, `perf:`, `revert:`).
- Add tests, docs, and examples for any public change.

## Docstring standards

All modules, classes, functions, and methods (regardless of visibility, public or private) MUST be documented using **Google-style docstrings** to comply with the project's strict documentation governance policy. The CI pipeline will fail if any code member is missing a docstring.

Key rules:

1. **Type hints belong in the function signature only.** Do not duplicate type information inside
   the docstring body.
2. **Google format sections** use four-space indentation and the exact keywords `Args:`, `Returns:`,
   `Raises:`, `Example:`, etc. Writing `Arguments:` or `Parameters:` instead of `Args:` will cause
   malformed output.
3. **Mypy compliance is a prerequisite for documentation.** `sphinx-autodoc-typehints` evaluates
   actual Python type annotations; broken or missing annotations will render incorrectly.
4. **Static `.rst` files are reserved for architectural overviews and tutorials only.**
   Do not create manually maintained `.rst` files for individual modules, classes, or CLI commands.
   API reference documentation is generated automatically by `scripts/build_docs.py` (`sphinx-apidoc`
   plus curated core reference helpers) into `docs/reference/api/`, which is tracked in version
   control and staged atomically before replacing existing files.

### Docstring example

```python
def fetch_records(study_key: str, page: int = 0) -> list[Record]:
    """Retrieve a page of records for the given study.

    Args:
        study_key: Unique identifier for the study.
        page: Zero-based page index.

    Returns:
        A list of Record objects for the requested page.

    Raises:
        ApiError: If the server returns a non-2xx status code.
    """
```

### Pre-merge documentation checklist

Before opening a pull request that adds or modifies public APIs:

1. Run strict `mypy` across all five workspace packages, examples, and endpoint contracts (`uv run mypy packages examples tests/typing/endpoint_contracts.py` or individually):
   - `mypy packages/core/src/imednet`
   - `mypy packages/plugins-workflows/src/imednet_workflows`
   - `mypy packages/providers-airflow/src/apache_airflow_providers_imednet`
   - `mypy packages/plugins-sinks/src/imednet_sinks`
   - `mypy packages/plugins-tui/src/imednet_tui`
   - `mypy examples`
   - `mypy tests/typing/endpoint_contracts.py`
2. Run `hatch run docs` (or `uv run python scripts/build_docs.py`) locally. This command stages and
   updates `docs/reference/api/` via `sphinx-apidoc` and compiles the HTML with `-W --keep-going`,
   treating every Sphinx warning as an error.
3. Commit any intentional `docs/reference/api/` updates when adding or renaming public modules.
4. Open `docs/_build/html/index.html` and verify that type hints appear in the parameter
   descriptions with no raw reStructuredText syntax leaking into the rendered page.


## Pull requests
1. Fork the repository and create a feature branch.
2. Include validation output in the PR description.
3. Keep PRs scoped; one change per PR.
4. Please follow the [Code of Conduct](https://github.com/fderuiter/imednet-toolkit/blob/main/CODE_OF_CONDUCT.md).

## Dependency-Aware CI Pipeline
Our CI pipeline (`scripts/ci_plan.py` + `.github/workflows/ci.yml` for PRs and `merge_group`, and `.github/workflows/main-assurance.yml` for `main` and nightly runs) runs consolidated `fast-checks` (`pre-commit`, README/root hygiene, smoke fuzzing, and smoke performance), `quality`, the fast Python 3.12 path (4 sharded `test-core` jobs + `core-coverage` >=90%, and impacted plugin/provider `test-plugins`), a required pre-merge Python 3.13 & 3.14 validation tier (`test-supported-python`, reusing the built wheels from `build` and the impacted-package plan), and conditional `validate-package-consumption`, `integration-sandbox`, and `docs` behind a single `CI Gate` (`ci-gate`) required status check. On `main` and nightly schedules, `main-assurance.yml` executes the full Python 3.12-3.14 matrix with built wheels, OpenSSF Scorecard, deep fuzzing, and docs deployment:
- A change to a "leaf" package (e.g., the Airflow provider) builds and tests exclusively that package across Python 3.12 (fast path) and Python 3.13-3.14 (`test-supported-python` with built wheels) pre-merge and on `main`.
- A change to the core `imednet` package, dependencies (`pyproject.toml`, `uv.lock`, `build-constraints.txt`), Python configuration, or CI workflows triggers the full validation matrix across Python 3.12, 3.13, and 3.14 for all dependent packages in the monorepo.
- **Changes allowed to skip the Python 3.13/3.14 pre-merge tier on PRs** (all still validated on `merge_group` when tests are impacted and on `main-assurance.yml` after merge):
  - Documentation or non-packaged Markdown-only diffs (`docs/**`, root `*.md`, `packages/*/CHANGELOG.md`), which skip `quality`, `build`, `test-*`, and `validate-package-consumption`.
  - `examples/**`-only diffs, which run `fast-checks`, `quality` (`mypy`), and `docs` while skipping `build` and `test-*`.
  - `tests/live/**`-only diffs, which are excluded from offline CI runs.
  - Pure test-only PRs (`tests/**` or `packages/*/tests/**` with no package source, manifest, dependency, Python configuration, or CI edits), which run the fast Python 3.12 test shards, `core-coverage`, `test-plugins`, and `quality` on PRs and run Python 3.13/3.14 on `merge_group` and `main-assurance.yml`.
- Ensure your tests and linters pass locally before submitting a PR.
- **Unified Static Analysis:** Locally, we provide a centralized framework using Hatch on the active Python 3.12-3.14 interpreter under workspace security constraints. To execute Ruff, MyPy, secret scanning, `uvx`-isolated Semgrep, universal `uv.lock` auditing (`scripts/audit_dependencies.py`), and similarity audits locally, run:
  `hatch run lint:all` (or `uvx hatch run quality:all`)
- **PR Dependency Review & CodeQL Default Setup:** Pull requests run the `Dependency Review` (`dependency-review`) job in `.github/workflows/ci.yml` to block moderate-or-higher dependency vulnerabilities and denied copyleft licenses (`GPL-2.0`, `GPL-3.0`, `AGPL-3.0`, `LGPL-2.1`, `LGPL-3.0`) under `CI Gate`. Static analysis for Python, JavaScript/TypeScript, and GitHub Actions on `main` and pull requests is managed by GitHub CodeQL Default Setup (`dynamic/github-code-scanning/codeql`). Do **not** add `.github/workflows/codeql.yml` or invoke `github/codeql-action/init` or `github/codeql-action/analyze` unless GitHub CodeQL Default Setup is disabled first in repository settings, because concurrent Default and Advanced setups fail Code Scanning.
- **Adding or Updating Tools:** To add or update a package-scoped linting or security tool, do **not** add it to `.pre-commit-config.yaml` as an external hook or install it manually. Instead:
  1. Add or update the dependency in `[dependency-groups].dev` in the root `pyproject.toml` (or invoke it via a pinned `uvx --from "<tool>==<version>"` command when upstream vendor pins conflict with `[tool.uv].constraint-dependencies`), since `[tool.hatch.envs.lint]` is detached and wraps `uv run` / `uvx`.
  2. Define or update the command in the `[tool.hatch.envs.lint.scripts]` section.
  3. Ensure your new script is included in the `all` command sequence and the `quality` job in `.github/workflows/ci.yml` and `.github/workflows/main-assurance.yml` so local runs and CI stay aligned.
