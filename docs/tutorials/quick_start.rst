Quick Start
===========

See a Study, look at its Records and save them as a CSV file. You use made-up data first, so
you need no iMednet account until the last step.

You need Python 3.12, 3.13 or 3.14.

1. Install
----------

.. code-block:: bash

   python -m venv .venv
   source .venv/bin/activate
   pip install "imednet[cli]>=2"

On Windows, run ``.venv\Scripts\activate`` instead of the second line.

2. See the Studies
------------------

``--simulation`` uses the made-up data:

.. code-block:: bash

   imednet studies list --simulation

The list opens as a full-screen table. Press ``q`` to leave it. You should see these three
Studies:

.. code-block:: text

   Study Key  | Study Name                 | Study Type     | Sponsor Key
   -----------------------------------------------------------------------
   DEMO-STUDY | Demo Oncology Trial        | Interventional | ACME-SPONSOR
   MY_STUDY   | Primary Clinical Trial     | Interventional | ACME-SPONSOR
   STUDY      | Benchmark Validation Study | Observational  | ACME-SPONSOR

The **Study Key** tells the other commands which Study to use. You can also save a default Study
with ``imednet studies use DEMO-STUDY``, check it with ``imednet studies status``, and clear it
with ``imednet studies clear``.

3. Look at the Records
----------------------

.. code-block:: bash

   imednet records list DEMO-STUDY --simulation

You should see three Records for the Subject ``SUBJ-001``, one for each of three Forms.

4. Save them as CSV
-------------------

.. code-block:: bash

   imednet records list DEMO-STUDY --simulation --format csv > records.csv

On Windows PowerShell, use this instead, so that Excel reads the file correctly:

.. code-block:: powershell

   imednet records list DEMO-STUDY --simulation --format csv |
      Out-File records.csv -Encoding utf8

Open ``records.csv`` in Excel or any spreadsheet. It has one row for each Record.

.. _connect-your-account:

5. Use your own data
--------------------

.. index::
   ! login
   ! sign in
   ! password
   ! api key
   ! credentials

Ask your iMednet administrator for an API key and a security key. Then set them.

On Mac or Linux:

.. code-block:: bash

   export IMEDNET_API_KEY="your_api_key"
   export IMEDNET_SECURITY_KEY="your_security_key"

On Windows PowerShell:

.. code-block:: powershell

   $env:IMEDNET_API_KEY = "your_api_key"
   $env:IMEDNET_SECURITY_KEY = "your_security_key"

Run the same commands without ``--simulation``. Use your own Study Key:

.. code-block:: bash

   imednet studies list
   imednet records list YOUR_STUDY_KEY --format csv > records.csv

``imednet`` hides the personal fields it recognizes, but the file can still hold patient data.
Save it only where your Study's rules allow.

The keys last until you close the terminal. If a command fails,
see :doc:`/how-to/troubleshooting`.

Next steps
----------

* :doc:`/guides/get_data`: other file types, databases and filters.
* :doc:`python_quick_start`: do the same from Python.
* :doc:`/how-to/cli`: everything the ``imednet`` command can do.
