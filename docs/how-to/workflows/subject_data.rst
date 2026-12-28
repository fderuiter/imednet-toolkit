See everything about one Subject
================================

Show the status, Visits, Records and Queries of one Subject together.

.. include:: /_includes/source_install.rst

.. code-block:: bash

   imednet subject-data DEMO-STUDY SUBJ-001 --simulation

``SUBJ-001`` is the Subject Key. To find it, run ``imednet subjects list DEMO-STUDY --simulation``.
In the full-screen view, press ``Enter`` on a row for details and ``q`` to leave. To print plain
tables, add ``--no-interactive``.

For your own Study, set your keys as in :ref:`Use your own data <connect-your-account>` and leave
out ``--simulation``.

Details and Python
------------------

The :class:`~imednet_workflows.subject_data.SubjectDataWorkflow` plugin
(registered under ``imednet.workflows`` as ``subject_data`` and accessible via
``sdk.workflows.subject_data``) retrieves a complete clinical dossier for a
single ``Subject`` in one call.

Assembling a ``SubjectComprehensiveData`` Dossier
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

:meth:`~imednet_workflows.subject_data.SubjectDataWorkflow.get_all_subject_data`
queries ``SubjectsEndpoint``, ``VisitsEndpoint``, ``RecordsEndpoint``, and
``QueriesEndpoint`` for ``subject_key`` and returns a typed
:class:`~imednet_workflows.subject_data.SubjectComprehensiveData` Pydantic model
with four fields:

* ``subject_details`` (:class:`~imednet.models.subjects.Subject` | ``None``):
  Enrollment status, ``Site`` assignment, and ``Subject`` metadata.
* ``visits`` (``list[Visit]``): Scheduled and unscheduled ``Visit`` instances.
* ``records`` (``list[Record]``): ``Form`` ``Record`` payloads (excluding voided
  ``deleted=True`` items by default unless ``include_deleted=True`` is passed).
* ``queries`` (``list[Query]``): Open and historical ``Query`` items linked to the
  ``Subject``.

.. testcode::

   from typing import Any, cast
   from imednet import ImednetSDK
   from imednet_workflows.subject_data import SubjectDataWorkflow

   sdk = ImednetSDK(simulation_mode=True)
   workflow = SubjectDataWorkflow(cast(Any, sdk))

   dossier = workflow.get_all_subject_data(
       study_key="STUDY",
       subject_key="SUB1",
       include_deleted=False,
   )
   assert dossier.subject_details is not None
   assert dossier.subject_details.subject_key == "SUB1"

CLI Dossier Views (``imednet subject-data``)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The ``imednet subject-data`` CLI command renders the ``Subject`` dossier with
PHI masking enabled by default (``--mask-phi``; pass ``--no-mask-phi`` to
disable):

* **Non-interactive / piped mode** (``--no-interactive``,
  ``IMEDNET_NON_INTERACTIVE=1``, or piped ``stdout``): prints four labeled ASCII
  tables for the ``Subject`` summary, ``Visit`` schedule, ``Record`` payloads
  (with masked ``Variable`` summaries), and ``Query`` items.
* **Interactive TTY mode**: opens ``InteractiveDataGrid`` with selectable
  ``Subject``, ``Visit``, ``Record``, and ``Query`` rows and formatted detail
  cards that hide internal API identifiers while displaying masked ``Form``
  ``Variable`` values.
* **Machine-readable JSON mode** (``--format json`` or
  ``IMEDNET_CLI_OUTPUT_FORMAT=json``): emits a single ``schemaVersion: "1.0"``
  envelope for ``resource: "subject_data"``.

.. code-block:: bash

   imednet subject-data DEMO-STUDY SUBJ-001 --simulation --no-interactive
   imednet subject-data DEMO-STUDY SUBJ-001 --simulation --format json
