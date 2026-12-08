List Variables
==============

Prerequisites
-------------

* ``imednet`` package installed
* Access to an iMednet environment

Environment variables
---------------------

.. code-block:: bash

   export IMEDNET_API_KEY="your_api_key"
   export IMEDNET_SECURITY_KEY="your_security_key"
   export IMEDNET_STUDY_KEY="your_study_key"
   # export IMEDNET_BASE_URL="https://edc.prod.imednetapi.com"

Description
-----------

Retrieve variables and save to files.

.. literalinclude:: /../examples/basic/get_variables.py
   :language: python
