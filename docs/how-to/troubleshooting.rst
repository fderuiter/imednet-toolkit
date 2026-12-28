Troubleshooting
===============

.. index::
   ! error
   ! error message
   ! problem
   ! help
   ! 401
   ! 403
   ! 404
   ! 429
   ! 500

Find the message you see, then follow the fix. To check that ``imednet`` itself works, run a
command with made-up data. It needs no account:

.. code-block:: bash

   imednet studies list --simulation

If that works, the problem is your keys, your network or your Study.

Error messages
--------------

.. list-table::
   :header-rows: 1
   :widths: 36 64

   * - Message
     - What to do
   * - ``command not found`` or ``not recognized``
     - ``imednet`` is not installed, or its environment is not active. Follow :doc:`install`.
   * - ``IMEDNET_API_KEY and IMEDNET_SECURITY_KEY environment variables must be set``
     - Set your keys as in :ref:`Use your own data <connect-your-account>`, in the same terminal
       window.
   * - ``Authentication Failed`` (401)
     - iMednet did not accept your keys. Check that the two keys are not swapped, copied with a
       space, or expired.
   * - ``Permission Denied`` (403)
     - Your account may not open this Study, or may only read it. Ask your Study administrator.
   * - ``Not Found`` (404)
     - Check the Study Key or batch ID. ``imednet studies list`` shows your Study Keys.
   * - ``Rate Limit Exceeded`` (429)
     - You sent too many requests. Wait a minute and try again.
   * - ``API Error`` (500 to 504)
     - iMednet has a problem. Try again later. If you were uploading, check what arrived before you
       upload again.
   * - ``Network Error``
     - Check your internet connection, VPN and proxy. If you set ``IMEDNET_BASE_URL``, check that
       too.
   * - ``the following arguments are required: study_key``
     - Add the Study Key, for example ``imednet records list DEMO-STUDY``.
   * - ``invalid choice``
     - The command is misspelled, or your version does not have it. Run ``imednet --help``. Some
       commands need the :ref:`source install <install-from-source>`.
   * - ``The workflows plugin is not installed``
     - Follow :ref:`install-from-source`. The ``pip install`` command in the message does not work
       yet.
   * - ``Invalid filter format``
     - Write the filter without spaces, for example ``-f formKey==F_VS``.
   * - ``requires an installed mapper plugin`` or ``pandas is required``
     - Your version cannot do this export. Follow :ref:`install-from-source`.
   * - ``Batch validation failed``
     - The lines below it name the row and the Variable to fix. Nothing was uploaded.
   * - ``unverified_schema_constraints``
     - A warning, not an error. The upload check could not cover required or allowed answers. See
       :doc:`register_subjects`.

Other problems
--------------

* **The screen is stuck in a table:** press ``q`` to leave.
* **Values show** ``***MASKED***``: ``imednet`` hides personal data. If you may see it, add
  ``--no-mask-phi`` to the ``records list`` or ``export`` command.
* **A CSV file has strange characters on Windows:** save it with
  ``| Out-File records.csv -Encoding utf8`` instead of ``> records.csv``.

Get help
--------

`Open an issue on GitHub <https://github.com/fderuiter/imednet-toolkit/issues>`_ with the command
you ran and the message you saw. Remove keys and patient data first. For problems with your account
or your Study, contact iMednet support.

Errors in Python
----------------

Every error from the SDK is an :class:`~imednet.errors.ImednetError`. The sections below list each
type, its details and its fixes.

Authentication and Authorization Errors
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

HTTP 401 — :class:`~imednet.errors.UnauthorizedError`
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

:class:`~imednet.errors.UnauthorizedError` (a subclass of
:class:`~imednet.errors.AuthenticationError`) indicates that the iMednet API rejected
the supplied credentials.

Common causes:

* ``IMEDNET_API_KEY`` or ``IMEDNET_SECURITY_KEY`` is mistyped, swapped, or revoked.
* ``IMEDNET_OIDC_TOKEN`` has expired when authenticating with OIDC bearer tokens.
* ``IMEDNET_BASE_URL`` points to a different environment (for example, UAT vs.
  production) than the credentials were issued for.

Recommended fixes:

* Verify ``IMEDNET_API_KEY``, ``IMEDNET_SECURITY_KEY``, or ``IMEDNET_OIDC_TOKEN`` and
  ``IMEDNET_BASE_URL`` in your shell or ``.env`` file.
* Rotate or refresh expired OIDC tokens before retrying.
* Run against offline fixtures with ``IMEDNET_SIMULATION_MODE=true`` (or
  ``--simulation`` in the CLI) when testing without live credentials.

HTTP 403 — :class:`~imednet.errors.ForbiddenError`
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

:class:`~imednet.errors.ForbiddenError` (a subclass of
:class:`~imednet.errors.AuthorizationError`) indicates that authentication succeeded,
but the user or token lacks permission for the requested study, site, or endpoint.

Common causes:

* The API user is not assigned to the target ``study_key``.
* The account has read-only permissions for a write endpoint (such as record creation).

Recommended fixes:

* Confirm the target ``study_key`` matches an authorized study returned by
  ``sdk.studies.list()``.
* Request the required study or role permissions from your iMednet study administrator.

Rate Limits (HTTP 429)
~~~~~~~~~~~~~~~~~~~~~~

:class:`~imednet.errors.RateLimitError` is raised when the API rate limit is exceeded
and all configured retry attempts are exhausted.

Diagnostic attributes:

* ``exc.status_code``: ``429``
* ``exc.retry_after``: Server-advised delay in seconds parsed from the ``Retry-After``
  header, if provided.

Recommended fixes:

* Increase retry budget or backoff via :class:`~imednet.core.RetryConfig` (for example,
  ``RetryConfig(retries=5, backoff_factor=1.0)``).
* Lower request concurrency when running parallel async workers.
* See :doc:`/how-to/retry_policy` for exponential backoff and custom retry strategies.

Server and Network Failures
~~~~~~~~~~~~~~~~~~~~~~~~~~~

HTTP 5xx — :class:`~imednet.errors.ServerError`
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

:class:`~imednet.errors.ServerError` indicates an upstream HTTP 5xx failure (such as
500, 502, 503, or 504) after retries are exhausted.

Recommended fixes:

* Retry with exponential backoff using :class:`~imednet.core.RetryConfig`.
* Enable structured JSON logging (:func:`~imednet.utils.configure_json_logging`) to
  capture request methods, sanitized URLs, and retry attempts. See
  :doc:`/how-to/logging_and_tracing`.

Transport Failures — :class:`~imednet.errors.RequestError`
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

:class:`~imednet.errors.RequestError` wraps lower-level HTTP transport failures such as
connect/read timeouts, DNS resolution errors, or TLS handshake failures.

Diagnostic attributes:

* ``exc.method`` and ``exc.url``: Sanitized HTTP method and target URL.
* ``exc.attempt_count``: Number of attempts made before failing.
* ``exc.cause_type``: Underlying transport exception class name.

Recommended fixes:

* Increase ``timeout`` (or ``IMEDNET_TIMEOUT``) for slow endpoints or large payloads.
* Check corporate proxy settings, DNS, and TLS certificates.
* Verify ``IMEDNET_BASE_URL`` uses ``https://`` and points to a reachable host.

Open Circuit Breaker — :class:`~imednet.errors.CircuitBreakerError`
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

:class:`~imednet.errors.CircuitBreakerError` is raised when repeated upstream failures
trip the client or export sink circuit breaker and subsequent requests are short-circuited
to prevent cascading failures.

Recommended fixes:

* Wait for the breaker recovery window before re-running the workload.
* Inspect preceding :class:`~imednet.errors.ServerError` or
  :class:`~imednet.errors.RequestError` logs to resolve the root upstream outage.
* See :doc:`/how-to/retry_policy` for circuit breaker configuration and sink behavior.

Configuration and Validation Errors
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Missing Settings — :class:`~imednet.errors.ConfigurationError`
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

:class:`~imednet.errors.ConfigurationError` (a subclass of ``ValueError``) is raised
when required credentials or context values are missing:

* Neither ``IMEDNET_API_KEY`` + ``IMEDNET_SECURITY_KEY`` nor ``IMEDNET_OIDC_TOKEN`` is
  configured (and ``simulation_mode`` is disabled).
* A study-scoped endpoint is called without an explicit ``study_key`` and outside a
  ``sdk.study_context(...)`` block.

Recommended fixes:

* Export ``IMEDNET_API_KEY`` and ``IMEDNET_SECURITY_KEY`` (or ``IMEDNET_OIDC_TOKEN``),
  or set ``IMEDNET_SIMULATION_MODE=true`` for offline development.
* Pass ``study_key`` explicitly or bind a default study via ``sdk.study_context(...)``.
* See :doc:`/reference/configuration` for all environment variables and precedence rules.

Schema and Payload Errors — :class:`~imednet.errors.ValidationError`
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

:class:`~imednet.errors.ValidationError` (and HTTP 400
:class:`~imednet.errors.BadRequestError`) is raised when client-side record validation
fails or the API rejects a malformed request payload.

Diagnostic attributes:

* ``exc.validation_report``: Detailed per-record validation report when produced by
  client-side schema validation.
* ``exc.field_attribute`` / ``exc.errors``: Offending API field names and normalized
  error entries when returned by the server.

Recommended fixes:

* Inspect ``exc.validation_report`` or ``exc.errors`` to locate missing required
  variables, invalid types, or unrecognized keys.
* Refresh the study schema cache if form or variable definitions recently changed.
* See :doc:`/explanation/schema_validation` for validation modes and strictness rules.

CDISC Readiness Failures — :class:`~imednet.errors.StandardsValidationError`
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

:class:`~imednet.errors.StandardsValidationError` is raised by export pipelines when
pre-write CDISC standards readiness validation falls below the configured threshold.

Diagnostic attributes:

* ``exc.score`` and ``exc.min_standards_score``: Observed score versus required minimum.
* ``exc.profile``: Evaluated standards profile name.
* ``exc.violations`` and ``exc.report``: Specific rule violations and full readiness report.

Recommended fixes:

* Inspect ``exc.violations`` to correct non-conforming variable mappings or missing
  required metadata before re-exporting.
* See :doc:`/how-to/record_mapping` and :doc:`/how-to/export_destinations` for mapping
  and export threshold configuration.

Partial Batch Failures
~~~~~~~~~~~~~~~~~~~~~~

Bulk record writes and export sinks can partially succeed when some records or chunks
are accepted while others fail validation or downstream writes.

* **Job-level partial failures**: A terminal :class:`~imednet.models.jobs.JobStatus`
  with ``state == "COMPLETED"`` can still have ``failed_records > 0`` or a non-empty
  ``result_error``. Check ``status.is_failed`` / ``status.is_successful`` and pass
  ``resolve_results=True`` when polling jobs.
* **Chunked write failures**: Mid-batch errors and :class:`~imednet.utils.job_poller.JobFailedError`
  attach reconciliation state to ``exc.partial_summary``, ``exc.poll_summary``, and
  ``exc.unsubmitted_chunks`` so you can identify which chunks succeeded without
  resubmitting accepted batches.
* **Export sink batch failures**: :class:`~imednet.errors.ExportBatchError` reports the
  failing ``exc.batch_id`` after retries are exhausted (or when a sink circuit breaker
  blocks writes).

See :doc:`/how-to/job_polling` and :doc:`/how-to/workflows/bulk_submission` for full
reconciliation patterns.

Async Lifecycle ``TypeError`` Mistakes
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

:class:`~imednet.ImednetSDK` and :class:`~imednet.AsyncImednetSDK` enforce strictly
separate connection lifecycles:

* ``with AsyncImednetSDK(...)`` or ``async_sdk.close()`` raises :exc:`TypeError`.
  Use ``async with AsyncImednetSDK(...) as sdk:`` or ``await sdk.aclose()``.
* ``async with ImednetSDK(...)`` or ``await sync_sdk.aclose()`` raises :exc:`TypeError`.
  Use ``with ImednetSDK(...) as sdk:`` or ``sdk.close()``.
* ``sdk.study_context("DEMO-STUDY")`` supports **both** ``async with`` and ``with`` on
  :class:`~imednet.AsyncImednetSDK` and :class:`~imednet.ImednetSDK`, so you can bind
  a temporary study key naturally inside coroutines or synchronous functions.

Offline Simulation Mode
~~~~~~~~~~~~~~~~~~~~~~~

When diagnosing code logic without network access or live API keys, enable offline
simulation mode:

* **Python SDK**: Pass ``simulation_mode=True`` to :class:`~imednet.ImednetSDK` or
  :class:`~imednet.AsyncImednetSDK`, or export ``IMEDNET_SIMULATION_MODE=true``.
* **CLI**: Pass ``--simulation`` to any API-backed command (for example,
  ``imednet studies list --simulation --no-interactive``).

.. testcode::

   from imednet import ImednetSDK
   from imednet.errors import ApiError, ConfigurationError, ImednetError

   with ImednetSDK(simulation_mode=True) as sdk:
       try:
           with sdk.study_context("DEMO-STUDY"):
               studies = list(sdk.studies.list())
               assert len(studies) >= 1
       except ConfigurationError as exc:
           print(f"Configuration error: {exc}")
       except ApiError as exc:
           print(f"API error (HTTP {exc.status_code}): {exc}")
       except ImednetError as exc:
           print(f"SDK error: {exc}")

See :doc:`/how-to/simulation_testing` for isolated ``SimulationState`` fixtures and CLI
simulation commands.
