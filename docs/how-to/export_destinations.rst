Export Records
==============

.. index::
   ! export
   ! csv
   ! excel
   ! spreadsheet
   ! json
   ! parquet
   ! download

Save the Records of a Study to a file or load them into a database.

.. include:: /_includes/source_install.rst

With the PyPI version you can still save a CSV file, as in the :doc:`/tutorials/quick_start`, and
use the two CDISC formats below.

Export to a file
----------------

1. Try it with made-up data:

   .. code-block:: bash

      imednet export csv DEMO-STUDY records.csv --simulation

   You should see:

   .. code-block:: text

      Exported 3 records (CSV) to records.csv.

2. Open ``records.csv``. It has one row for each Record and one column for each Variable.

3. Export your own Study. Set your keys as in
   :ref:`Use your own data <connect-your-account>`, then leave out ``--simulation``:

   .. code-block:: bash

      imednet export csv YOUR_STUDY_KEY records.csv

Choose a format
---------------

.. list-table::
   :header-rows: 1
   :widths: 26 74

   * - To get
     - Run
   * - CSV
     - ``imednet export csv STUDY records.csv``
   * - Excel
     - ``imednet export excel STUDY records.xlsx``
   * - JSON
     - ``imednet export json STUDY records.json``
   * - Parquet
     - ``imednet export parquet STUDY records.parquet``
   * - CDISC ODM
     - ``imednet export odm STUDY study.xml``
   * - CDISC Dataset-JSON
     - ``imednet export dataset-json STUDY datasets``. ``datasets`` is a folder, with one file for
       each Form.
   * - DuckDB
     - ``imednet export duckdb STUDY records study.duckdb``. ``records`` is the table name. See
       :doc:`duckdb_integration`.
   * - A SQL database
     - ``imednet export sql STUDY records``. Set the address of the database first, as below.
   * - Snowflake
     - See :doc:`snowflake_export`.
   * - MongoDB
     - See :doc:`/tutorials/examples/mongodb_export`.
   * - Neo4j
     - See :doc:`/tutorials/examples/neo4j_export`.

For SQL, put the address in ``IMEDNET_SQL_CONNECTION_STRING``. This example uses an SQLite file
and makes one table for each Form:

.. code-block:: bash

   export IMEDNET_SQL_CONNECTION_STRING="sqlite:///study.db"
   imednet export sql YOUR_STUDY_KEY records

Export only what you need
-------------------------

.. list-table::
   :header-rows: 1
   :widths: 40 60

   * - To
     - Add
   * - Keep one Form
     - ``--filter formKey==F_VS``
   * - Keep Records changed since a date
     - ``--since 2026-01-10``
   * - Use the question text as column names
     - ``--use-labels``
   * - Add only new and changed Records next time
     - ``--incremental``
   * - Get one CDISC SDTM domain
     - ``--sdtm-domain DM``

Not every format has every option. ``imednet export csv --help`` lists the options for CSV.

Protect patient data
--------------------

.. index::
   ! masked
   ! phi
   ! patient data

Exports replace the fields that ``imednet`` recognizes as personal, such as birth dates, with
``***MASKED***``. Subject Keys stay, so that you can join files. A file can still hold patient
data in other fields, such as free text. Check it before you share it.

If your Study allows a full export, add ``--no-mask-phi``.

Export from Python
------------------

.. testcode::

   from imednet import ImednetSDK
   from imednet.integrations import export_to_csv

   with ImednetSDK(simulation_mode=True) as sdk:
       export_to_csv(sdk, "DEMO-STUDY", "records.csv")

For your own Study, use ``ImednetSDK()``. It reads the same keys as the command.

If something goes wrong
-----------------------

* **"requires an installed mapper plugin" or "pandas is required":** you have the PyPI version.
  Follow :ref:`install-from-source`.
* **The file has fewer Records than you expect:** check ``--filter`` and ``--since``. Deleted
  Records are left out unless you add ``--include-deleted``.
* **Other errors:** see :doc:`troubleshooting`.

More detail
-----------

* :doc:`/reference/export_behavior`: how each destination stores Records, how repeat exports
  work, and the rules for hiding personal data.
* :doc:`record_mapping`: how a Record becomes a table row.
* :doc:`airflow`: run exports on a schedule.
