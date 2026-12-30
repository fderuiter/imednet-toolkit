Security audit policy
=====================

Run ``uv run python scripts/audit_dependencies.py`` (invoked locally by
``hatch run lint:all`` and ``uvx hatch run quality:all``, and in CI by the
``quality`` gate in ``.github/workflows/ci.yml`` and ``.github/workflows/main-assurance.yml`` and the ``verify-quality``
gate in ``.github/workflows/release.yml``) to export ``uv.lock`` via
``uv export --locked --all-packages --all-extras --all-groups --no-emit-workspace --format pylock.toml``
into an OS temporary directory and audit every external package with
``uv run --locked --inexact --only-group audit pip-audit --locked -s osv --timeout 60 -f json``.
Filelock must resolve to version 4.3.0 or newer; no workspace advisory is ignored.
Workspace development, documentation, and all five published distributions
require Python ``>=3.12,<3.15`` (CPython 3.12, 3.13, and 3.14).

Patched workspace dependencies
------------------------------

The workspace's ``tool.uv.constraint-dependencies`` prevents vulnerable fresh
resolutions as well as protecting the checked-in ``uv.lock`` and the detached
Hatch ``lint`` environment across Python 3.12, 3.13, and 3.14. Transitive-only
workspace constraints (such as ``soupsieve`` and ``docutils``) do not add direct
runtime dependencies to published packages, while shared runtime dependencies
declared in ``packages/*/pyproject.toml`` (such as ``filelock>=4.3.0,<5.0.0``
in ``imednet-workflows``) must maintain lower-bound parity with the workspace
security floors. The OpenTelemetry API, SDK and exporters resolve together using
their upstream requirements.

.. list-table:: November 16, 2026 remediation
   :header-rows: 1
   :widths: 18 20 20 42

   * - Dependabot alerts
     - Dependency / locked version
     - Security floor
     - Dependency path
   * - 137, 138, 139, 140
     - Soup Sieve 4.1.1
     - >=4.1.1
     - Furo → Beautiful Soup → Soup Sieve (documentation)
   * - 116
     - Mako 1.4.3
     - >=1.4.2
     - Airflow → Alembic → Mako
   * - 122, 141
     - OpenTelemetry API 1.45.2
     - >=1.45.2
     - Airflow and its telemetry SDK/exporters
   * - PYSEC-2026-4396
     - Airflow SMTP provider 3.2.2
     - >=3.2.2
     - Airflow → Airflow SMTP provider

Soup Sieve 4.0 fixes the reported descendant-combinator issue, but later
selector denial-of-service advisories also affect 4.0.1 and 4.1. Use 4.1.1 or
newer, retaining the upstream default selector protections. Mako 1.4.2 fixes
Windows drive-letter traversal. OpenTelemetry API 1.45.1 fixes tracestate parsing;
1.45.2 also fixes traceparent parsing. Apache Airflow SMTP provider 3.2.2 fixes
SMTP header handling.

Audit the universal lock across every workspace member, dependency group,
optional extra, and PEP 508 platform/Python marker with zero ignored advisories:

.. code-block:: bash

   uv run python scripts/audit_dependencies.py

Under the hood, ``scripts/audit_dependencies.py`` runs ``uv lock --check``,
exports ``uv.lock`` to PEP 751 ``pylock.toml`` inside an ephemeral temporary
directory via ``uv export --locked --all-packages --all-extras --all-groups --no-emit-workspace --format pylock.toml``,
executes ``uv run --locked --inexact --only-group audit pip-audit --locked -s osv --timeout 60 -f json``,
and verifies that 100% of external ``(name, version)`` entries in ``uv.lock``
—including marker-gated dependencies such as ``atheris`` (Python >=3.12 non-Windows),
``pyyaml-ft`` (Python 3.13), ``colorama`` (Windows), and ``httpx2-jsfetch``
(Pyodide/Emscripten)—appear in the audited JSON records without ``--ignore-vuln``
flags. Unit regressions also check every locked copy of the four constrained
packages and verify that vulnerable marker-gated entries fail the audit regardless
of host OS or Python version.

Maintainer advisories:

* `Soup Sieve descendant combinator <https://github.com/facelessuser/soupsieve/security/advisories/GHSA-mmhr-3c5m-f64f>`_
* `Soup Sieve selector compilation <https://github.com/facelessuser/soupsieve/security/advisories/GHSA-6655-6qjp-jx7x>`_
* `Soup Sieve parser recursion <https://github.com/facelessuser/soupsieve/security/advisories/GHSA-7g44-g9rc-x53w>`_
* `Soup Sieve sibling matching <https://github.com/facelessuser/soupsieve/security/advisories/GHSA-4j63-6c4x-wfg4>`_
* `Soup Sieve attribute matching follow-up <https://github.com/facelessuser/soupsieve/security/advisories/GHSA-f3mv-fm3p-593v>`_
* `Soup Sieve nested matching follow-up <https://github.com/facelessuser/soupsieve/security/advisories/GHSA-98qm-p6jx-5wj2>`_
* `Mako drive-letter traversal <https://github.com/sqlalchemy/mako/security/advisories/GHSA-5639-2j2p-m4mx>`_
* `OpenTelemetry tracestate parsing <https://github.com/open-telemetry/opentelemetry-python/security/advisories/GHSA-xcq7-p3pf-p88h>`_
* `OpenTelemetry traceparent parsing <https://github.com/open-telemetry/opentelemetry-python/security/advisories/GHSA-mf5v-w3w3-f6cg>`_
* `Airflow SMTP provider header handling <https://github.com/advisories/GHSA-799x-qp47-8qwq>`_

Isolated Semgrep scanner environment
------------------------------------

**Owner:** repository maintainer (``fderuiter``).
**Last verified:** December 30, 2026.
**Next review:** Next Semgrep release after 1.190.0.

Semgrep 1.190.0 pins ``mcp==1.29.0`` and ``opentelemetry-api~=1.45.2`` upstream.
Those vendor pins belong strictly to the static code scanner, not to the shipped
SDK, workflow plugins, documentation dependencies, or Hatch ``lint`` environment.
Local Hatch verification (``semgrep-check`` in ``pyproject.toml``), the CI
``quality`` job, and the release ``verify-quality`` job isolate Semgrep inside
a hash-keyed virtual environment outside the workspace ``.venv`` directory via
``scripts/run_semgrep.py``:

.. code-block:: bash

   uv run python scripts/run_semgrep.py --config .github/semgrep/security-audit.yml packages scripts

Under the hood, ``scripts/run_semgrep.py`` syncs an isolated scanner virtual
environment using ``uv pip sync --require-hashes .github/requirements/semgrep-requirements.txt``
so Semgrep and every transitive dependency are verified against checked-in
SHA-256 hashes, then runs ``semgrep scan --metrics off --error`` against the
vendored local ruleset ``.github/semgrep/security-audit.yml`` (a versioned
snapshot of ``p/security-audit``) with zero remote ruleset fetches.

Because ``semgrep==1.190.0`` and its transitives stay excluded from ``uv.lock``,
``[dependency-groups]``, and ``[tool.hatch.envs.lint]``, the workspace and
``lint`` environment run on Python 3.12, 3.13, or 3.14 without ``UV_NO_CONFIG``
and enforce all ``tool.uv.constraint-dependencies`` security floors (including
``opentelemetry-api>=1.45.2``, ``soupsieve>=4.1.1``, ``mako>=1.4.2``, and
``apache-airflow-providers-smtp>=3.2.2``) with zero ``--ignore-vuln`` flags.

.. list-table:: Upstream Semgrep 1.190.0 vendor pins (isolated via ``scripts/run_semgrep.py``)
   :header-rows: 1
   :widths: 30 45 25

   * - Scanner dependency
     - Upstream advisory IDs
     - Reported fixed versions
   * - ``mcp==1.29.0``
     - CVE-2026-116684 (GHSA-w4fh-qvv9-3v23), CVE-2026-116685 (GHSA-5h93-6whr-6q8j), CVE-2026-116686 (GHSA-rwrf-2pqf-9j8j), CVE-2026-115563 (GHSA-qx49-fqc8-xw99)
     - 1.30.0+
   * - ``mcp==1.29.0``
     - CVE-2026-59951 (GHSA-84m7-p3x7-pcfv)
     - 2.2.0
   * - ``wcmatch==8.5.2``
     - CVE-2026-132276 (GHSA-53pm-wgxf-c6qf), CVE-2026-141598 (GHSA-5fhc-4v76-7q52)
     - 11.2, 13.0.0 respectively; pending upstream Semgrep bump

Because ``.github/requirements/semgrep-requirements.txt`` pins all transitive
dependencies with SHA-256 hashes, GitHub's ``Dependency Review`` job in
``.github/workflows/ci.yml`` allowlists only those seven GHSA IDs via
``allow-ghsas`` while ``scripts/audit_dependencies.py`` continues to enforce
zero ignored advisories across ``uv.lock``. Prune obsolete GHSA entries from
``allow-ghsas`` whenever an upstream Semgrep upgrade bumps ``mcp`` or
``wcmatch``.

Verification invokes ``semgrep scan`` with metrics disabled against the local
ruleset file; it does not start an MCP server or enable affected server
features, and never installs Semgrep's transitive dependencies into workspace
or Hatch environments. Do not use scanner tool environments to host services or
deploy application code.

When upgrading Semgrep (for example after Dependabot updates the direct pin in
``.github/requirements/semgrep-requirements.in``), recompile the universal
hash-locked requirements file and rerun the complete quality gate:

.. code-block:: bash

   uv pip compile .github/requirements/semgrep-requirements.in \
     --output-file .github/requirements/semgrep-requirements.txt \
     --generate-hashes \
     --universal \
     --python-version 3.12

To refresh the vendored ``.github/semgrep/security-audit.yml`` ruleset snapshot,
download the updated ``p/security-audit`` YAML, preserve the snapshot date and
upstream source header comments, review the rule diff explicitly, and rerun
``uv run python scripts/run_quality_gates.py``. Do not force incompatible
transitive versions or add ``--ignore-vuln`` flags to workspace audits.

Upstream evidence:

* `Semgrep dependencies <https://github.com/semgrep/semgrep/blob/v1.190.0/cli/pyproject.toml>`_
* `Semgrep MCP update tracking <https://github.com/semgrep/semgrep/issues/11992>`_
* `OpenTelemetry releases <https://github.com/open-telemetry/opentelemetry-python/blob/main/CHANGELOG.md>`_
* `Filelock fixes <https://github.com/tox-dev/filelock/releases/tag/4.3.0>`_
