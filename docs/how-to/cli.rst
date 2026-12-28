Use the command line
====================

.. index::
   ! cli
   ! command line
   ! profile

The ``imednet`` command shows your Studies, Subjects, Records and Queries, and saves them to
files. If you have not installed it, start with the :doc:`/tutorials/quick_start`.

Add ``--simulation`` to any command here to use made-up data. Leave it out to use your own Study.

Look around a Study
-------------------

.. code-block:: bash

   imednet studies list --simulation
   imednet sites list DEMO-STUDY --simulation
   imednet subjects list DEMO-STUDY --simulation
   imednet forms list DEMO-STUDY --simulation
   imednet records list DEMO-STUDY --simulation
   imednet queries list DEMO-STUDY --simulation

You can also list ``intervals``, ``visits``, ``variables``, ``codings``, ``users`` and
``record-revisions``.

Each list opens as a full-screen table:

.. list-table::
   :header-rows: 1
   :widths: 25 75

   * - Key
     - What it does
   * - Arrow keys
     - Move up and down, or scroll left and right.
   * - ``Enter``
     - Show everything about the selected item.
   * - ``/``
     - Search. Press ``Enter`` to keep the search.
   * - ``a``
     - Load the rest, if the table shows only the first 100.
   * - ``?``
     - Show all the keys.
   * - ``q``
     - Leave.

To print a plain table instead, add ``--no-interactive``.

Show only what you need
-----------------------

``-f`` keeps the items that match:

.. code-block:: bash

   imednet records list DEMO-STUDY -f formKey==F_VS --simulation
   imednet queries list DEMO-STUDY --status OPEN --simulation
   imednet records list DEMO-STUDY --sort dateCreated,desc --limit 2 --simulation

* Use ``==``, ``!=``, ``<``, ``<=``, ``>`` or ``>=``.
* Put ``;`` between two rules to match both, or ``,`` to match either.
* Put quotes around the filter if it has ``<``, ``>``, ``;`` or a space.
* To filter Records by an answer on a Form, use ``--record-data-filter "V_AGE>=18"``.

Save a list to a file
---------------------

.. code-block:: bash

   imednet records list DEMO-STUDY --simulation --format csv > records.csv
   imednet subjects list DEMO-STUDY --simulation --format json > subjects.json

On Windows PowerShell, end the command with ``| Out-File records.csv -Encoding utf8`` instead of
``> records.csv``.

Fields that ``imednet`` recognizes as personal are replaced with ``***MASKED***``. For Excel,
databases and other file types, see :doc:`export_destinations`.

Save your settings
------------------

Profiles and ``imednet auth login`` need the :ref:`source install <install-from-source>`. With the
PyPI version, set your keys as in :ref:`Use your own data <connect-your-account>`.

A profile remembers your Study and sign-in, so you can leave them out of each command:

.. code-block:: bash

   imednet profile add demo --simulation-mode --study-key DEMO-STUDY --use
   imednet subjects list

The second command now lists the Subjects of ``DEMO-STUDY`` with made-up data. For your own
Study, make a profile without ``--simulation-mode`` and sign in once:

.. code-block:: bash

   imednet profile add work --study-key YOUR_STUDY_KEY --use
   imednet auth login

``imednet profile use demo`` switches between them, and ``imednet profile clear`` deactivates the
current profile without deleting any saved profiles or stored credentials. To save, inspect, or
clear your active Study Key without repeating it on every command, run:

.. code-block:: bash

   imednet studies use DEMO-STUDY
   imednet studies status
   imednet studies clear

To see where settings are kept, see :doc:`/reference/configuration`.

Use it in a script
------------------

* Add ``--format json``. The items are under ``items``.
* Set ``IMEDNET_NON_INTERACTIVE=1`` so that nothing waits for a key press.
* Check the exit code: ``0`` worked, ``1`` failed, ``2`` means the command was typed wrongly.

.. code-block:: bash

   export IMEDNET_NON_INTERACTIVE=1
   imednet subjects list DEMO-STUDY --simulation --format json

If something goes wrong
-----------------------

Add ``--help`` to any command to see its options, for example ``imednet records list --help``.
For error messages, see :doc:`troubleshooting`.

More detail
-----------

* :doc:`terminal_app`: browse Studies, Subjects and Jobs in one screen.
* :doc:`/reference/cli_reference`: every command and option.
* :doc:`/reference/cli_behavior`: exact rules for output, exit codes, filters and uploads.
