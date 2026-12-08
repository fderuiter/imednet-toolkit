Async Quick Start Script
========================

Prerequisites
-------------

* ``imednet`` package installed
* Access to an iMednet environment

Environment variables
---------------------

.. code-block:: bash

   export IMEDNET_API_KEY="your_api_key"
   export IMEDNET_SECURITY_KEY="your_security_key"
   # export IMEDNET_BASE_URL="https://edc.prod.imednetapi.com"
   # export IMEDNET_JOB_STUDY_KEY="your_study_key"
   # export IMEDNET_BATCH_ID="your_batch_id"

Description
-----------

Async example listing studies and optionally polling a job.

.. literalinclude:: /../examples/async_quick_start.py
   :language: python
