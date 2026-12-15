Package compatibility and release policy
========================================

The five distributions ship independently. Release-please owns their versions,
package tags and release notes. A workspace checkout is a development environment,
not an installable substitute for any published extension. Current 2.x contracts
use semantic versioning even while the core classifier remains Beta. When
migrating from earlier major releases, follow :doc:`/how-to/upgrading_to_v2`.

.. list-table:: Supported combinations
   :header-rows: 1

   * - Distribution
     - Python / core
     - Dependency authority
   * - ``imednet``
     - 3.12, 3.13, 3.14 / 2.x
     - Pydantic 2, HTTPX 0.28, Tenacity 9 within manifest bounds
   * - ``imednet-workflows``
     - 3.12, 3.13, 3.14 / >=2.0.0,<3.0.0
     - Pandas 2, filelock >=4.2.1,<5, cryptography per manifest
   * - ``imednet-plugins-sinks``
     - 3.12, 3.13, 3.14 / >=2.0.0,<3.0.0
     - Optional destination drivers per selected extra
   * - ``apache-airflow-providers-imednet``
     - 3.12, 3.13, 3.14 / >=2.0.0,<3.0.0
     - Airflow >=3.2,<4; additionally obey Airflow's Python constraints
   * - ``imednet-tui``
     - 3.12, 3.13, 3.14 / >=2.0.0,<3.0.0
     - Textual >=0.86 per manifest

Newer Python versions allowed by metadata are not claimed tested until added to
the CI matrix. Supported combinations are the intersection of this table and all
installed dependency requirements. ``uv.lock`` records the current development
resolution; it is not a lower-bound certification. The Python matrix runs current
resolved dependencies; minimum dependency combinations still require independent
verification before being advertised. Do not override vendor bounds to force a
combination. Retire a Python line or raise required dependency floors in a major
release, with a documented migration and security exception approved by the maintainer.

**Breaking support change (CPython 3.11 removed):** All five published
distributions and workspace development/documentation checkouts require
Python ``>=3.12,<3.15`` (CPython 3.12, 3.13, and 3.14). CPython 3.11 support
has been retired by maintainer decision. Recreate Python 3.11 or older virtual
environments with a supported interpreter, then run
``uv sync --locked --all-packages --all-extras``. Workspace security
constraints and the independent lockfile audit are documented in
:doc:`security_exceptions`.

Install core with ``pip install imednet``. Use ``imednet[cli]`` for optional dotenv
and logging helpers, ``imednet[export]`` for tabular workflows, or
``imednet[mongodb]``, ``imednet[neo4j]``, ``imednet[snowflake]`` for sinks.
``imednet-tui`` and the ``imednet[tui]`` extra are not yet tagged on PyPI; install them
from a repository source checkout with
``pip install -e ./packages/plugins-tui -e "./packages/core[tui]"``.
Install the Airflow distribution separately. Extras are dependency bundles, not
separate versions or guarantees that external services are configured.

Public surfaces and deprecation
-------------------------------

Documented SDK constructors, endpoint methods, SPI namespaces, CLI commands,
flags, exit codes, configuration variables and versioned Data Dictionary schemas
are compatibility surfaces. Preserve them throughout a major line. Introduce a
replacement first, emit a documented warning where practical, retain the old
surface for at least one minor release and remove it only in the next major.
Include before/after examples, exception/return semantics and a migration note.
New optional capabilities must preserve old defaults. Private underscore members
are not extension contracts; use the SPI. Response schema additions must not be
silently presented as complete vendor schema coverage.

The deprecated ``ctx`` constructor parameter has been removed from GenericEndpoint
and derived base endpoints (raising ``TypeError`` if passed).
Use ``sdk.study_context(study_key)`` for scoped study selection; context tokens
are restored on exit. Historical generic three-positional constructors must migrate to explicit keywords;
the current positional async-client argument is preserved. Sync and async SDKs have distinct lifecycles;
use ``with`` and ``async with`` respectively.

Release acceptance checklist
----------------------------

The repository maintainer owns acceptance and any documented exception. Before
merging a release PR, review each package's :doc:`changelog <changelogs/index>`,
dependency bounds, install recipes and compatibility notes; run the verification
and package-consumption gates. Preserve OIDC trusted publishing, pinned Actions
and existing permissions.
Release-please remains the sole version authority; never manually change versions
or publish from a feature PR.

For each tagged package, record tag/commit, distribution name/version, exact
wheel and sdist SHA-256, checks run and provenance/attestation verification. Test
those exact files in clean environments outside the source checkout, inspect
``py.typed`` and resources, and validate rebuilt sdist behavior. In
``.github/workflows/release.yml``, ``build`` generates ``SHA256SUMS`` with pinned
``hatchling`` bounds and retains ``dist-<package>`` artifacts for 30 days;
cache-free ``verify`` jobs verify those digests, run static/security checks,
Python 3.12--3.14 wheel-mode ``pytest``, ``twine check --strict``, and
``scripts/validate_package_consumption.py --wheel-dir dist --require-prebuilt``
before ``publish`` uploads to PyPI, retains ``checksums-<package>`` for 90 days,
and attaches ``SHA256SUMS`` to GitHub Releases (with ``workflow_dispatch``
recovery on ``main`` and release tags). Rebuilding
a different wheel is not acceptance of the published bytes. A missing artifact,
failed check or unverifiable provenance blocks acceptance unless the maintainer
records a specific, dated exception and remediation owner.
