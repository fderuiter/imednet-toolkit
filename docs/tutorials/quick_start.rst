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

You can try the SDK without live API credentials by passing ``simulation_mode=True``:

.. testcode::

   from imednet import ImednetSDK

   with ImednetSDK(simulation_mode=True) as sdk:
       studies = list(sdk.studies.list())
       assert len(studies) >= 1
       for study in studies:
           print(f"{study.study_name} ({study.study_key})")

See :doc:`/how-to/retry_policy` for custom ``RetryPolicy`` strategies, error handling,
and exponential backoff, and :doc:`/how-to/troubleshooting` for diagnosing common API
or configuration errors.
