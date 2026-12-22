Quick Start
===========

This page walks through a minimal example of using the SDK.

.. pyodide-button:: Activate Interactive Runtime

Installation
------------

.. code-block:: bash

   # PyPI release
   pip install imednet

.. include:: /_includes/install_extensions.rst

.. code-block:: bash

   # Workflow plugin package
   pip install imednet-workflows

   # Airflow provider package (core hook/operator/sensor support)
   pip install "apache-airflow>=3.2.0,<4.0.0" apache-airflow-providers-imednet


Basic Usage
-----------

Export your credentials to your shell environment (or enable offline simulation mode):

.. code-block:: bash

   export IMEDNET_API_KEY="your_api_key"
   export IMEDNET_SECURITY_KEY="your_security_key"
   # Optional: Custom base URL for the API endpoint
   # export IMEDNET_BASE_URL="https://edc.prod.imednetapi.com"
   # Or run offline without live API keys:
   # export IMEDNET_SIMULATION_MODE="true"

CLI Profiles, Authentication, and TUI
-------------------------------------

You can also manage named profiles in ``~/.imednet/config.toml``, store credentials
securely with ``imednet auth`` (requires ``pip install "imednet[keyring]"`` or
``pip install "imednet[crypto]"``), and set a default ``Study`` for both the CLI and TUI:

.. code-block:: bash

   # Create and activate an offline simulation profile with a default study
   imednet profile add demo --simulation-mode --study-key DEMO-STUDY --use

   # Or install a credential backend and store live credentials
   pip install "imednet[keyring]"  # or: pip install "imednet[crypto]"
   imednet auth login
   imednet auth status

   # Persist an active study key for subsequent CLI and TUI commands
   imednet studies use DEMO-STUDY
   imednet subjects list --format json

   # Open the interactive TUI with the same config.toml profile
   imednet tui --profile demo


Synchronous Example
-------------------

.. literalinclude:: /../examples/quick_start.py
   :language: python
   :start-after: # [start_quick_start]
   :end-before: # [end_quick_start]


Asynchronous Example
--------------------

.. literalinclude:: /../examples/async_quick_start.py
   :language: python
   :start-after: # [start_async_quick_start]
   :end-before: # [end_async_quick_start]


Offline Simulation Example
--------------------------

You can try the SDK without live API credentials by passing ``simulation_mode=True``.
This example targets ``imednet`` |release|. Check the version in the same Python
environment where you run the example:

.. code-block:: bash

   python -c 'from importlib.metadata import version; print(version("imednet"))'

If your installed release rejects ``simulation_mode``, run ``python -m pip install --upgrade
imednet`` and check the version again.

.. _records-to-rows:

Map records to rows for incremental loads
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Use ``model_dump(exclude_unset=True)`` to build a row from fields supplied in the
payload. Fields like ``parent_record_id`` and ``keywords`` can have model defaults
even when the payload omits them. In an incremental load, a missing key can mean
“keep the stored value,” while a key supplied with an explicit null can mean
“clear it.” Check for key presence when applying the row.

.. testcode::

   from imednet import ImednetSDK

   with ImednetSDK(simulation_mode=True) as sdk:
       studies = list(sdk.studies.list())
       for study in studies:
           print(f"{study.study_name} ({study.study_key})")
       records = list(sdk.records.list(studies[0].study_key))

   record = records[0]
   row = record.model_dump(exclude_unset=True)
   assert "parent_record_id" not in row
   assert "keywords" not in row
   assert row["deleted"] is False

   # Simulate an API payload with an explicit null, using API field aliases.
   payload = record.model_dump(by_alias=True, exclude_unset=True)
   payload["parentRecordId"] = None
   explicit_null = type(record).model_validate(payload)

   row_with_null = explicit_null.model_dump(exclude_unset=True)
   assert row_with_null["parent_record_id"] is None
   assert row_with_null["deleted"] is False

Adding ``exclude_none=True`` would also drop the explicitly supplied
``parent_record_id=None``, so the destination would lose the instruction to clear
that value.

See :doc:`/how-to/retry_policy` for custom ``RetryPolicy`` strategies, error handling,
and exponential backoff, and :doc:`/how-to/troubleshooting` for diagnosing common API
or configuration errors.
