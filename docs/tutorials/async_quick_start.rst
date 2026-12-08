Async Quick Start
=================

This page shows a minimal asynchronous example using ``AsyncImednetSDK``.

.. pyodide-button:: Activate Interactive Runtime

.. important::

   ``AsyncImednetSDK`` and ``ImednetSDK`` have **strictly separate lifecycles**.
   Bridging synchronous code with async teardowns is **not supported**.

   * Always manage ``AsyncImednetSDK`` with ``async with`` or by explicitly
     calling ``await sdk.aclose()`` within an active event loop.
   * Calling the synchronous ``close()`` method on
     :class:`~imednet.sdk.AsyncImednetSDK` raises a :exc:`TypeError`.
   * Using ``with AsyncImednetSDK(...)`` (the synchronous context manager)
     raises a :exc:`TypeError`.

Install the package from PyPI:

.. code-block:: console

   pip install imednet

Export your credentials to your shell environment (or enable offline simulation mode):

.. code-block:: bash

   export IMEDNET_API_KEY="your_api_key"
   export IMEDNET_SECURITY_KEY="your_security_key"
   # Optional: Custom base URL for the API endpoint
   # export IMEDNET_BASE_URL="https://edc.prod.imednetapi.com"
   # Or run offline without live API keys:
   # export IMEDNET_SIMULATION_MODE="true"

List studies asynchronously and optionally poll a job:

.. note::
   Export ``IMEDNET_API_KEY`` and ``IMEDNET_SECURITY_KEY`` (or
   ``IMEDNET_SIMULATION_MODE=true``) in your shell before running this script.
   ``load_config()`` reads ``os.environ`` directly without reading ``.env`` files.

.. testcode::

   import asyncio
   import os
   from imednet import AsyncImednetSDK, load_config
   from imednet.utils import configure_json_logging

   async def main() -> None:
       configure_json_logging()
       cfg = load_config()
       async with AsyncImednetSDK(
           api_key=cfg.api_key,
           security_key=cfg.security_key,
           base_url=cfg.base_url,
       ) as sdk:
           studies = [s async for s in sdk.studies.list()]
           for study in studies:
               print(f"{study.study_name} ({study.study_key})")
           job_study = os.getenv("IMEDNET_JOB_STUDY_KEY")
           batch_id = os.getenv("IMEDNET_BATCH_ID")
           if job_study and batch_id:
               status = await sdk.poll_job(job_study, batch_id, interval=2, timeout=60)
               print(status)


   asyncio.run(main())

For synchronous usage, see :doc:`quick_start`.

The example script :doc:`examples/async_quick_start` provides a runnable version that
validates required environment variables and optionally polls a job when
``IMEDNET_JOB_STUDY_KEY`` and ``IMEDNET_BATCH_ID`` are set.
