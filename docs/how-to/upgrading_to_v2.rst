Upgrading to v2.0.0
===================

This guide consolidates every breaking change introduced in the ``2.x`` release
line of ``imednet-toolkit`` and provides a step-by-step migration checklist for
SDK developers and Apache Airflow operators upgrading from ``1.x``.

Review :doc:`/reference/compatibility` for the current supported matrix and
:doc:`/reference/changelogs/index` for per-package release history.

Summary of Breaking Changes
---------------------------

The ``2.0.0`` major release introduces four breaking changes across the
workspace distributions:

1. **CPython 3.11 support removed** (``requires-python = ">=3.12,<3.15"``).
2. **Removed** ``ctx`` **constructor parameter on** ``GenericEndpoint`` in favor of
   ``sdk.study_context(study_key)`` and explicit keyword arguments.
3. **Coordinated 2.x extension dependency bounds** requiring
   ``imednet>=2.0.0,<3.0.0`` across all extension packages (and
   ``imednet-workflows>=2.0.0,<3.0.0`` for Airflow).
4. **Validation hardening and retirement of scheduled smoke tests** (``#1702``).

1. Upgrade Python to 3.12--3.14 (CPython 3.11 Removed)
------------------------------------------------------

All five published distributions (``imednet``, ``imednet-workflows``,
``imednet-plugins-sinks``, ``apache-airflow-providers-imednet``, and
``imednet-tui``) and workspace development/documentation checkouts now declare
``requires-python = ">=3.12,<3.15"``. CPython 3.11 and earlier interpreters are
no longer supported.

Before upgrading packages:

1. Install CPython 3.12, 3.13, or 3.14.
2. Recreate any virtual environment that was created with Python 3.11 or older.
3. For workspace source checkouts, resynchronize the locked environment:

.. code-block:: bash

   uv sync --locked --all-packages --all-extras

For Apache Airflow deployments, verify that your Airflow worker, scheduler, and
triggerer runtimes also satisfy both ``>=3.12,<3.15`` and Airflow's own Python
support constraints.

2. Migrate ``GenericEndpoint`` ``ctx`` Usage to ``sdk.study_context(study_key)``
--------------------------------------------------------------------------------

The previously deprecated ``ctx`` constructor parameter has been removed from
``GenericEndpoint`` and derived base endpoints. Passing ``ctx`` now raises
``TypeError``.

In addition, historical three-positional generic endpoint constructors must
migrate to explicit keyword arguments (the current positional async-client
argument is preserved). Sync and async SDKs maintain distinct lifecycles; use
``with`` for :class:`~imednet.ImednetSDK` and ``async with`` for
:class:`~imednet.AsyncImednetSDK`.

Use ``sdk.study_context(study_key)`` for scoped study selection. Context tokens
are automatically restored when exiting the context manager.

**Before (1.x, removed in 2.0.0):**

.. code-block:: text

   from imednet.core.context import Context
   from imednet.endpoints.subjects import SubjectsEndpoint

   ctx = Context()
   ctx.set_default_study_key("STUDY_001")
   endpoint = SubjectsEndpoint(client, ctx=ctx)  # Raises TypeError in 2.x

**After (2.x synchronous SDK):**

.. code-block:: python

   from imednet import ImednetSDK

   with ImednetSDK(api_key="...", security_key="...") as sdk:
       with sdk.study_context("STUDY_001"):
           subjects = sdk.subjects.list()

**After (2.x asynchronous SDK):**

.. code-block:: python

   import asyncio

   from imednet import AsyncImednetSDK


   async def main() -> None:
       async with AsyncImednetSDK(api_key="...", security_key="...") as sdk:
           async with sdk.study_context("STUDY_001"):
               subjects = [subject async for subject in sdk.subjects.list()]
               print(len(subjects))


   asyncio.run(main())

3. Upgrade Core and Extension Packages Together
-----------------------------------------------

All four extension distributions now declare ``imednet>=2.0.0,<3.0.0`` in their
package metadata, and ``apache-airflow-providers-imednet`` also declares
``imednet-workflows>=2.0.0,<3.0.0`` and ``apache-airflow>=3.2.0,<4.0.0``.
Upgrade core and installed extensions in a single command so dependency
resolution does not fail on mismatched ``1.x`` and ``2.x`` pins:

.. code-block:: bash

   # Core SDK with workflows/export extra
   pip install --upgrade "imednet>=2.0.0,<3.0.0" "imednet-workflows>=2.0.0,<3.0.0"

   # Database sinks plugin (add extras such as [snowflake,mongodb,neo4j] as needed)
   pip install --upgrade "imednet>=2.0.0,<3.0.0" "imednet-plugins-sinks>=2.0.0,<3.0.0"

   # Apache Airflow provider (Airflow 3.2+)
   pip install --upgrade \
       "apache-airflow>=3.2.0,<4.0.0" \
       "imednet>=2.0.0,<3.0.0" \
       "imednet-workflows>=2.0.0,<3.0.0" \
       "apache-airflow-providers-imednet>=2.0.0,<3.0.0"

``imednet-tui`` and the ``imednet[tui]`` extra are not yet tagged on PyPI;
install them from a repository source checkout with:

.. code-block:: bash

   pip install -e ./packages/plugins-tui -e "./packages/core[tui]"

4. Validation Hardening and Retired Scheduled Smoke Tests (#1702)
-----------------------------------------------------------------

Issue ``#1702`` retired the legacy scheduled smoke test workflow and scripts
(``.github/workflows/smoke.yml``, ``scripts/post_smoke_record.py``, and
``tests/unit/test_postman_smoke.py``) and hardened dependency and contract
validation across the workspace:

- **Live testing boundary:** Live API checks now follow the explicit opt-in
  charter in :doc:`/reference/live_test_charter` instead of scheduled smoke
  writes. Offline Postman schema contract verification runs in CI without live
  credentials.
- **Dependency security floors:** ``imednet-workflows`` requires
  ``filelock>=4.2.1,<5.0.0`` with zero ignored filelock advisories. Workspace
  security audit constraints and documented scanner exceptions are tracked in
  :doc:`/reference/security_exceptions`.
- **Stricter runtime validation:** Ensure custom scripts and Airflow DAGs no
  longer invoke retired smoke-test helpers and satisfy the hardened manifest
  and dependency security bounds.

Upgrade Verification Checklist
------------------------------

After upgrading your environment and code:

1. Confirm ``python --version`` reports CPython 3.12, 3.13, or 3.14.
2. Confirm ``pip check`` succeeds with ``imednet>=2.0.0,<3.0.0`` and matching
   extension versions installed.
3. Search your codebase for ``ctx=`` passed to endpoint constructors and replace
   with ``sdk.study_context(study_key)``.
4. Run your unit and integration test suites (or follow :doc:`/how-to/verification`
   for workspace contributors).
5. Review the individual package release notes in
   :doc:`/reference/changelogs/index` for any additional feature flags or
   behavior refinements in ``2.0.0`` and later ``2.x`` releases.
