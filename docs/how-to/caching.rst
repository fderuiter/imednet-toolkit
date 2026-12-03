Caching Behavior
================

This page explains how the SDK handles data caching.

Endpoint Caching
----------------

The SDK no longer maintains any stateful in-memory cache on endpoint instances.
Every call to ``list()`` performs a fresh API request,
ensuring that concurrent requests from different application contexts cannot
contaminate each other's data.

If your application needs to reduce redundant API calls, implement caching at
the application layer using a library such as `cachetools`_, a request-level
cache middleware (e.g. ``httpx-cache``), or your framework's own cache
primitives (e.g. Django's cache framework or FastAPI dependency injection).

.. _cachetools: https://cachetools.readthedocs.io/en/stable/

Schema Cache
------------

:class:`~imednet.validation.cache.SchemaCache` (and
:class:`~imednet.validation.cache.AsyncSchemaCache`) stores Variable metadata
partitioned by ``(study_key, form_key)`` and ``(study_key, form_id)`` to validate
Record payloads locally. It can be populated explicitly via ``SchemaCache.refresh()``
using :class:`~imednet.endpoints.forms.FormsEndpoint` and
:class:`~imednet.endpoints.variables.VariablesEndpoint`, or lazily through
:class:`~imednet.validation.cache.SchemaValidator` when validation runs.

What ``SchemaCache`` Validates vs. Skips
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

When :class:`~imednet.validation.cache.BaseSchemaCache` (``SchemaCache`` and
``AsyncSchemaCache``) is hydrated from the REST ``/forms`` and ``/variables``
endpoints, ``/forms`` provides Form identifiers and soft-deleted ``disabled``
status (including zero-Variable Forms), while ``/variables`` provides structural
Variable types and retirement metadata without exposing ``required`` policies,
codelists, value bounds, or XML rules:

- **Enforced by** ``BaseSchemaCache`` (``SchemaCache`` / ``AsyncSchemaCache``):
  Form existence (including active zero-Variable Forms), soft-deleted
  ``Form.disabled`` rejection on new Record writes (``rule_id="disabled_form"``),
  ``formId`` to ``formKey`` resolution, unknown Variable rejection, scalar and
  nested ``***MASKED***`` PHI sentinel rejection (``rule_id="masked_phi"``), and
  scalar Variable type checks (``Number``, ``Integer``, ``Float``, ``Date``,
  ``Text``—including historical type checks on ``deleted`` and ``disabled``
  Variables stored in ``_retired_form_variables`` without requiring retired
  Variables to be populated). When unit tests or offline callers explicitly pass
  ``required`` policies via ``SchemaCache.populate``, ``BaseSchemaCache`` also
  evaluates ``Yes`` (raises :class:`~imednet.errors.ValidationError` with
  ``rule_id="required"``) and ``Auto Query`` (logs a warning with
  ``rule_id="required_auto_query"``).
- **Skipped by** ``BaseSchemaCache`` when hydrated from REST ``/forms`` and
  ``/variables``: Study-defined Required Variable policies (omitted by REST
  ``/variables``), Choice codelist membership, numeric (``minValue`` /
  ``maxValue``) and text length (``minLength`` / ``maxLength``) bounds, CDISC ODM
  :class:`~imednet.datadict.RangeCheckConstraint` checks, and conditional XML
  business logic rules.

When you need Study-level ``required`` policy, constraint, and edit check
enforcement, load an offline :class:`~imednet.datadict.models.DataDictionary`
(CSV, CDISC ODM XML, or REDCap CSV) and pass ``schema=data_dictionary``
to ``sdk.records.create``, ``sdk.records.create_batch``,
:class:`~imednet_workflows.record_update.RecordUpdateWorkflow`, or
:class:`~imednet_workflows.register_subjects.RegisterSubjectsWorkflow`. See
:doc:`/how-to/data_dictionary` and :doc:`/explanation/schema_validation` for
side-by-side details.

For lightweight type-check unit tests without a full Data Dictionary,
``imednet.testing.fake_data`` includes helpers to generate Forms, Variables, and
Records that work with ``SchemaCache.refresh`` offline.
