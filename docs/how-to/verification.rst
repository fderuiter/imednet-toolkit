=================
Verification Loop
=================

.. note::
   **Contributor Scope:** This guide is for SDK contributors and maintainers
   running pre-PR lint, static type-checking, and test gates locally. For
   clinical ``Study`` schema validation, pre-live UAT checks, or 21 CFR Part 11
   audit verification, see :doc:`data_dictionary`,
   :doc:`workflows/uat_workflow`, and :doc:`audit_compliance`.

Before proposing any code change, execute and pass all CI quality gates locally.

1. Read ``.github/workflows/ci.yml`` and ``.github/workflows/main-assurance.yml`` (the ``fast-checks``, ``quality``, and test jobs) to identify the authoritative lint, format, type-check, and test commands.
2. Run the full gate in order (contributors must execute ``uv run --locked --inexact --only-group pre-commit pre-commit run --all-files`` before opening pull requests):

   .. code-block:: bash

      uv run --locked --inexact --only-group pre-commit pre-commit run --all-files
      hatch run lint:fmt
      hatch run lint:ruff-check
      hatch run lint:typos-check
      hatch run lint:model-stubs
      hatch run lint:model-typecheck
      hatch run lint:mypy-check packages/core/src/imednet
      hatch run lint:mypy-check packages/plugins-workflows/src/imednet_workflows
      hatch run lint:mypy-check packages/providers-airflow/src/apache_airflow_providers_imednet
      hatch run lint:mypy-check packages/plugins-sinks/src/imednet_sinks
      hatch run lint:mypy-check packages/plugins-tui/src/imednet_tui
      hatch run lint:mypy-check examples
      hatch run lint:mypy-check tests/typing/endpoint_contracts.py
      hatch run lint:mypy-check scripts
      hatch run verify-tests

3. Fix every reported error before marking a task complete. Re-run until the entire sequence exits 0.
4. Build documentation and confirm zero warnings:

   .. code-block:: bash

      hatch run docs

5. Run local Playwright browser checks (Pyodide tutorials and docs accessibility/diagrams) using the locked ``playwright`` dependency group matching CI:

   .. code-block:: bash

      uv run --locked --inexact --only-group playwright playwright install chromium
      hatch run verify-pyodide-tutorials --html-dir docs/_build/html
      IMEDNET_REQUIRE_PLAYWRIGHT=1 IMEDNET_BUILT_HTML_DIR=docs/_build/html uv run --locked --inexact --group playwright pytest -o addopts="" --tb=short -ra tests/unit/test_docs_accessibility.py tests/unit/docs_accessibility

   Pass ``--static-only`` to ``hatch run verify-pyodide-tutorials`` to run static checks without launching Chromium (on Linux, run ``uv run --locked --inexact --only-group playwright playwright install-deps chromium`` if system browser libraries are missing).

Canonical tasks
---------------

``pyproject.toml`` defines ``hatch run verify-static`` (format, lint,
non-mutating ``typos --force-exclude .`` spell checking, ``ModelEngine``
``.pyi`` stub parity via ``python -m imednet.models.engine --check``,
stub-free model body checking via ``python -m imednet.models.engine --typecheck``,
and the typing targets), ``hatch run verify-tests`` (offline workspace tests and
90% coverage), ``hatch run docs`` (strict documentation checks),
``hatch run verify-pyodide-tutorials`` (locked ``--inexact --only-group playwright``
Pyodide tutorial verification), and
``hatch run validate-package-consumption`` (isolated clean-venv wheel,
sdist archive inspection, clean-room sdist wheel rebuilds, tightened internal
``Requires-Dist`` SemVer major bounds (``<{major + 1}.0.0`` for ``>=1.0.0``,
``<0.{minor + 1}.0`` for ``0.x``), ``imednet.spi`` AST lower-bound and published
plugin tag compatibility (on minor or major ``core`` version bumps,
``verify_published_plugin_tags_against_core`` queries PyPI
``/pypi/{name}/{version}/json`` using the shared
``scripts/pypi_release_preflight.py`` HTTP status helper and
``--pypi-base-url`` / ``PYPI_BASE_URL``: HTTP 200 rebuilds each unchanged tag
with its tagged ``scripts/tighten_dependencies.py``, verifies ``imednet.spi``
AST imports, and installs/imports it against ``HEAD`` ``core`` so published
legacy ``<2.3.0`` tags are not masked; HTTP 404 still enforces ``imednet.spi``
AST compatibility against ``HEAD`` ``core``, logs an explicit warning, and
skips historical wheel installation; non-200/404 statuses and network errors
fail closed with ``ConsumptionValidationError``. Ordinary PRs without a
minor/major ``core`` bump issue no PyPI network calls, and unit tests in
``tests/unit/test_validate_package_consumption.py`` stay completely offline via
an injectable ``pypi_status_checker`` or local ``http.server`` fixture), PEP 561 ``py.typed`` / ``mypy --strict`` consumer typing, and
optional-dependency smoke checks across all workspace packages and 21 extras;
pass ``--wheel-dir <dir> --require-prebuilt`` alongside
``uv run --locked --inexact --only-group release twine check --strict <dir>/*`` to enforce exact
prebuilt distributions in parity with ``.github/workflows/release.yml``, or run
``python scripts/tighten_dependencies.py --verify-wheels <dir>`` and
``python scripts/validate_package_consumption.py --verify-release --wheel-dir <dir>``
directly to inspect built release wheel ``METADATA`` and ``imednet.spi`` tag
compatibility). Set ``IMEDNET_TEST_WHEELS=1``
after installing built wheels into ``.venv`` to replicate CI wheel-mode ``pytest`` runs.
``hatch run verify`` runs ``verify-static`` and ``verify-tests`` in order; the
Pipeline ``docs`` job runs ``uv run python scripts/build_docs.py`` once on the
synced ``.venv`` workspace. The expanded commands above are useful for diagnostics.

Install with ``uv sync --locked --all-packages --all-extras`` or the setup wizard;
no real credentials or live EDC access are required. Run pre-commit first and
``uvx hatch run quality:all`` as well (supported across Python 3.12, 3.13, and
3.14 using the active interpreter without requiring a separate Python 3.12 binary)
for the full-workspace formatting, Ruff, non-mutating ``typos --force-exclude``,
``detect-secrets``, ``zizmor``, ``scripts/check_ruff_baseline.py``,
``imednet.models.engine`` ``--check`` and ``--typecheck``, strict ``mypy``, and
universal ``uv.lock`` dependency audit (``scripts/audit_dependencies.py``, which
exports PEP 751 ``pylock.toml`` and runs
``uv run --locked --inexact --only-group audit pip-audit --locked -s osv`` across every external
package and platform/Python marker with zero ignored advisories) alongside the
package-scoped isolated hash-verified ``semgrep`` (``scripts/run_semgrep.py``), ``vulture`` dead-code, and
``pylint`` similarity gates. In CI (``.github/workflows/ci.yml`` for pull requests and ``merge_group``, and
``.github/workflows/main-assurance.yml`` for ``main`` pushes and nightly runs),
``fast-checks`` executes ``pre-commit`` (``ruff-check``, ``ruff-format``,
non-mutating ``typos --force-exclude``, ``detect-secrets``, scoped
``imednet.models.engine --check``, and workflow/action ``zizmor``), README/root
hygiene checks via ``uv run python scripts/run_fast_hygiene_checks.py``
(``scripts/lint_readme.py``, ``scripts/check_root_files.py``,
``scripts/validate_release_notes.py``, the five fast ``scripts.validate_docs``
checks, and the ``README.md`` Quick Start snippet with ``simulation_mode=True``),
and conditional
smoke fuzzing/performance checks; after ``plan``, ``quality``
(``scripts/check_ruff_baseline.py``, ``scripts/audit_dependencies.py`` universal ``pip-audit``, isolated hash-verified
``semgrep`` via ``scripts/run_semgrep.py``, ``zizmor``, ``vulture``, single-pass strict ``pylint`` ``duplicate-code``,
strict ``mypy``, and non-mutating ``imednet.models.engine --check`` plus
``--typecheck``; skipped only on ``docs/`` or non-packaged
``*.md`` diffs), the fast Python 3.12 path (4 sharded ``test-core`` jobs +
``core-coverage`` >=90%, and impacted ``test-plugins``), ``build``,
``test-core-supported-python`` and ``test-supported-python`` (Python 3.13 and
3.14 reusing built wheels via ``scripts/install_and_verify_wheels.py``—which
fails on missing distributions and proves test imports resolve to installed
``site-packages``—for any change affecting packages, dependencies, Python
configuration, or CI, and on ``merge_group`` runs, with explicit source-mode
logging when ``build_matrix`` is empty; skipped on PRs only for
docs/Markdown-only, ``examples/``-only, ``tests/live/``-only, or
pure test-only diffs), conditional ``validate-package-consumption``,
``integration-sandbox``, and ``docs`` run behind ``ci-gate``, which blocks on
any failed, cancelled, unexpectedly skipped, or missing required upstream job.
When migrating the ``main`` branch ruleset from legacy individual check names
to the single aggregate ``CI Gate``, preview the planned changes with
``python3 scripts/verify_branch_protection.py --dry-run``, run
``python3 scripts/verify_branch_protection.py --cutover-additive`` to add
``CI Gate`` alongside the existing required checks first, verify ``CI Gate`` on
both a pull request and a ``merge_group`` run, and only then run
``python3 scripts/verify_branch_protection.py --apply`` to retire the legacy
individual contexts and restore exact parity with
``.github/required-status-checks.json`` (verified with read-only
``python3 scripts/verify_branch_protection.py --exact``) so required coverage
stays continuously enforced during cutover.
``uvx hatch run quality:all`` runs the single strict ``lint:symilar-check``
``duplicate-code`` gate (with ``lint:pylint-sim`` and ``duplication:check`` kept as
standalone aliases targeting the same ``--rcfile=pyproject.toml`` command).

Fuzzing and performance tracks require their pytest flags and write structured ``VerificationReport`` JSON files under gitignored ``reports/verification/`` (with mutable fuzz corpora and crash/timeout artifacts under ``.cache/verification/``): run ``pytest tests/core/test_performance.py -m performance`` (pass ``--update-perf-baseline`` when intentionally refreshing ``tests/core/baselines/performance_baseline.json``), ``pytest tests/core/test_fuzz.py -m fuzzing`` (controlled by ``IMEDNET_FUZZ_RUNS`` defaulting to ``25000``, ``IMEDNET_FUZZ_MAX_TOTAL_TIME`` defaulting to ``0``, ``IMEDNET_FUZZ_UNIT_TIMEOUT`` defaulting to ``10``, and ``IMEDNET_FUZZ_REPRODUCER`` to replay a downloaded crash or timeout file locally), and ``python scripts/aggregate_verification.py --report-dir reports/verification --expect-track <track>`` (which exits ``1`` on missing tracks, malformed files, or ``status: "failed"``). Container integration
requires ``IMEDNET_TEST_CONTAINERS=1`` with ``docker compose up -d --wait`` and
``docker compose down -v`` teardown (see ``CONTRIBUTING.md``). Live tests remain outside the default
suite and require explicit authorization and the live-test charter. Security
exception ownership and review dates are in :doc:`/reference/security_exceptions`.

With uv, run the expanded commands above via ``uv run --locked --all-packages --all-extras`` and build documentation
with ``uv run --locked --group docs python scripts/build_docs.py``. The Hatch and uv routes use the
same repository configuration and installed package sources; do not skip gates
when using a different environment manager.
