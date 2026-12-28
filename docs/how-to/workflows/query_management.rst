Follow up Queries
=================

.. index::
   ! query
   ! queries

See which Queries are open, count them, and save the list to a file.

List open Queries
-----------------

.. code-block:: bash

   imednet queries list DEMO-STUDY --status OPEN --simulation

Each row shows the Subject, the Variable and the question. The status can also be ``ANSWERED``,
``CLOSED`` or ``CANCELLED``.

For one Subject, add a filter:

.. code-block:: bash

   imednet queries list DEMO-STUDY -f subjectKey==SUBJ-001 --status OPEN --simulation

To save the list as a spreadsheet:

.. code-block:: bash

   imednet queries list DEMO-STUDY --status OPEN --simulation --format csv > queries.csv

On Windows PowerShell, end the command with ``| Out-File queries.csv -Encoding utf8`` instead of
``> queries.csv``.

For your own Study, set your keys as in :ref:`Use your own data <connect-your-account>` and leave
out ``--simulation``.

Count and track Queries
-----------------------

These commands need the :ref:`source install <install-from-source>`.

.. code-block:: bash

   imednet workflows queries counts DEMO-STUDY --simulation
   imednet workflows queries list DEMO-STUDY --unresolved --simulation
   imednet workflows queries sync DEMO-STUDY --unresolved --simulation

* ``counts`` shows how many Queries are in each status.
* ``list --unresolved`` shows every Query that still needs work. Add ``--subject-key SUBJ-001`` for
  one Subject.
* ``sync`` copies them to a list on your computer, where you can assign and track them. See
  :doc:`triage_store`.

None of these commands answers or closes a Query. Do that in iMednet.

If something goes wrong
-----------------------

* **"The workflows plugin is not installed":** follow :ref:`install-from-source`.
* **Other errors:** see :doc:`/how-to/troubleshooting`.

Use it from Python
------------------

This part needs the :ref:`source install <install-from-source>`.

The :class:`~imednet_workflows.query_management.QueryManagementWorkflow` plugin
(registered under ``imednet.workflows`` as ``query_management`` and accessible via
``sdk.workflows.query_management``) streamlines ``Query`` monitoring across a
``Study``, ``Site``, or ``Subject``.

Fetching Open Queries and State Counts
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

* :meth:`~imednet_workflows.query_management.QueryManagementWorkflow.get_open_queries`
  returns active ``Query`` items whose normalized ``QueryStatus`` is ``OPEN``
  (including legacy payload evaluation from ``query_comments`` when explicit
  status fields are absent).
* :meth:`~imednet_workflows.query_management.QueryManagementWorkflow.get_query_state_counts`
  aggregates ``Query`` totals into a :class:`~imednet_workflows.query_management.QueryStateCounts`
  mapping supporting case-insensitive string keys (``"open"``, ``"OPEN"``) and
  :class:`~imednet.models.queries.QueryStatus` enum members.

.. testcode::

   from typing import Any, cast
   from imednet import ImednetSDK
   from imednet.models.queries import QueryStatus
   from imednet_workflows.query_management import QueryManagementWorkflow

   sdk = ImednetSDK(simulation_mode=True)
   workflow = QueryManagementWorkflow(cast(Any, sdk))

   open_queries = workflow.get_open_queries("STUDY")
   counts = workflow.get_query_state_counts("STUDY")
   assert len(open_queries) == 2
   assert counts["open"] == counts[QueryStatus.OPEN] == 2
   print(len(open_queries), counts["OPEN"], counts["CLOSED"])

Filtering Queries by Subject or Site
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Use :meth:`~imednet_workflows.query_management.QueryManagementWorkflow.get_queries_for_subject`
to inspect all ``Query`` items attached to a single ``Subject``, or
:meth:`~imednet_workflows.query_management.QueryManagementWorkflow.get_queries_by_site`
to resolve enrolled ``Subject`` keys at a ``Site`` and retrieve every associated
``Query``:

.. testcode::

   from typing import Any, cast
   from imednet import ImednetSDK
   from imednet_workflows.query_management import QueryManagementWorkflow

   scoped_sdk = ImednetSDK(simulation_mode=True)
   scoped_workflow = QueryManagementWorkflow(cast(Any, scoped_sdk))

   subject_queries = scoped_workflow.get_queries_for_subject("STUDY", "SUB1")
   site_queries = scoped_workflow.get_queries_by_site("STUDY", "SITE")
   assert len(subject_queries) == 2
   assert len(site_queries) == 2
   print(len(subject_queries), len(site_queries))

Status filters
~~~~~~~~~~~~~~

The iMednet Queries API cannot filter by status. ``imednet queries list`` therefore sends the
other filters, such as ``subjectKey`` or ``variable``, to iMednet and applies ``--status`` on your
computer. For persistent review queues with assignment and history, pair
``QueryManagementWorkflow`` with :doc:`triage_store`.
