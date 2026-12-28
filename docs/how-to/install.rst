Install imednet
===============

.. meta::
   :description: Install the imednet Python package from PyPI, or install every feature from source.

You need Python 3.12, 3.13 or 3.14. Check yours with ``python --version``.

Choose an install
-----------------

.. list-table::
   :header-rows: 1
   :widths: 56 22 22

   * - What you want to do
     - :ref:`From PyPI <install-from-pypi>`
     - :ref:`From source <install-from-source>`
   * - Read iMednet data in Python or in a terminal
     - Yes
     - Yes
   * - Save Records as CSV with ``imednet records list``
     - Yes
     - Yes
   * - Export a Study as CDISC ODM or Dataset-JSON
     - Yes
     - Yes
   * - Build and check a data dictionary
     - Yes
     - Yes
   * - Use the other ``imednet export`` formats, such as CSV, Excel, Parquet and DuckDB
     - No
     - Yes
   * - Use workflows, such as registering Subjects in bulk or tracking Queries
     - No
     - Yes
   * - Save a profile, or sign in once with ``imednet auth login``
     - No
     - Yes
   * - Sync with Veeva Vault
     - No
     - Yes
   * - Use the full-screen terminal interface
     - No
     - Yes
   * - Send data to MongoDB, Neo4j or Snowflake
     - No
     - Yes
   * - Run Apache Airflow pipelines
     - No
     - Yes

PyPI has ``imednet`` 2.1.0. The other packages in this project are not on PyPI yet, so their
features need the source install. This site describes the source version.

.. _install-from-pypi:

Install from PyPI
-----------------

#. Create a virtual environment and turn it on:

   .. code-block:: bash

      python -m venv .venv
      source .venv/bin/activate

   On Windows, run ``.venv\Scripts\activate`` instead of the second line.

#. Install the package:

   .. code-block:: bash

      pip install "imednet[cli]>=2"

#. Check that it works. This uses made-up data and needs no iMednet account:

   .. code-block:: bash

      imednet studies list --simulation

   You should see three Studies, including ``DEMO-STUDY``.

.. warning::

   Do not install the extras ``export``, ``tui``, ``mongodb``, ``neo4j`` or ``snowflake``
   from PyPI yet. They need packages that are not there, so pip can install an old version of
   ``imednet`` without an error. If ``imednet --version`` shows a version below 2, see
   :ref:`install-old-version`.

.. _install-from-source:

Install from source
-------------------

You also need `Git <https://git-scm.com/downloads>`__.

#. Download the project:

   .. code-block:: bash

      git clone https://github.com/fderuiter/imednet-toolkit.git
      cd imednet-toolkit

#. Create a virtual environment and turn it on:

   .. code-block:: bash

      python -m venv .venv
      source .venv/bin/activate

   On Windows, run ``.venv\Scripts\activate`` instead of the second line.

#. Install the command line tool, exports, sign-in, workflows, Veeva Vault and the terminal
   interface:

   .. code-block:: bash

      pip install "./packages/core[cli,export,keyring,crypto,tui]" ./packages/plugins-workflows ./packages/plugins-tui

#. Check that it works. This uses made-up data and needs no iMednet account:

   .. code-block:: bash

      imednet export csv DEMO-STUDY records.csv --simulation

   You should see ``Exported 3 records (CSV) to records.csv.``

Add databases
~~~~~~~~~~~~~

To export to MongoDB, Neo4j or Snowflake, run this in the project folder. Keep only the
databases you use inside the brackets:

.. code-block:: bash

   pip install "./packages/core[mongodb,neo4j,snowflake]" ./packages/plugins-sinks ./packages/plugins-workflows

Add Apache Airflow
~~~~~~~~~~~~~~~~~~

Run this in the project folder, in the environment that runs Airflow:

.. code-block:: bash

   pip install "./packages/core[export]" ./packages/plugins-workflows ./packages/providers-airflow

Update
------

If you installed from PyPI:

.. code-block:: bash

   pip install --upgrade "imednet[cli]>=2"

If you installed from source, run ``git pull`` in the project folder. Then run the same
``pip install`` command as before.

Read the guides for an older version
------------------------------------

This site describes the newest source version. The end of each page shows which one. To read the
guides as they were at an earlier release:

#. Run ``imednet --version`` to see what you have.
#. Open the project's `list of tags <https://github.com/fderuiter/imednet-toolkit/tags>`__.
#. Choose the ``imednet-v`` tag with your version, then open the ``docs`` folder.

For example, here are the `guides for 2.1.0
<https://github.com/fderuiter/imednet-toolkit/tree/imednet-v2.1.0/docs>`__. Older guides are not
corrected after a release.

Fix problems
------------

.. _install-old-version:

``imednet --version`` shows a version below 2, or fails
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

pip installed an old version. This happens when Python is older than 3.12, or when you ask
for an extra that PyPI cannot supply. Check ``python --version``. If it is below 3.12, install
a newer Python and create a new virtual environment with it. Then install again:

.. code-block:: bash

   pip install --upgrade "imednet[cli]>=2"

``imednet: command not found``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The virtual environment is not turned on. Turn it on, or run ``python -m imednet`` instead.

``No matching distribution found for imednet>=2``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Check your Python version. You need 3.12, 3.13 or 3.14. If the version is right, your network
may block PyPI. Ask your IT team.

``Record export requires an installed mapper plugin``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

This export needs the workflows package. :ref:`Install from source <install-from-source>`.

``invalid choice: 'profile'``, ``'auth'``, ``'veeva'`` or ``'subject-data'``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

These commands are not in the PyPI version. :ref:`Install from source <install-from-source>`.
