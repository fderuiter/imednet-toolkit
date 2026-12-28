Python Quick Start
==================

Run Python against made-up iMednet data, in your browser or on your computer. To run the
examples here, choose **Activate Interactive Runtime**, then run each cell.

.. pyodide-button:: Activate Interactive Runtime

To run them on your computer, :doc:`install imednet </how-to/install>` first. Then turn on
simulation, or set your keys as in :ref:`Use your own data <connect-your-account>`:

.. code-block:: bash

   export IMEDNET_SIMULATION_MODE="true"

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
This example needs ``imednet`` 2.1.0 or later. Check the version in the same Python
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
