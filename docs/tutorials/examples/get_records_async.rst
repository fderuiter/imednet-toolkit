List Records Asynchronously
===========================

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

Description
-----------

Demonstrate asynchronous record retrieval.

.. literalinclude:: /../examples/async/get_records_async.py
   :language: python
