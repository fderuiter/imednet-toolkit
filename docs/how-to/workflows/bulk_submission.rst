Upload Records
==============

.. index::
   ! upload
   ! import

Add many Records to a Study from a spreadsheet. The Subjects must be in the Study already. If they
are not, :doc:`add them first </how-to/register_subjects>`.

Try it with made-up data
------------------------

1. In a spreadsheet, make one row for each Record and save it as ``vitals.csv``:

   .. code-block:: text
      :caption: vitals.csv

      formKey,siteName,subjectKey,intervalName,V_WEIGHT
      F_VS,North Site,SUBJ-001,Baseline,71.0

   The first four columns are fixed names. The others are the Variables of the Form.

2. Check the file. ``--dry-run`` adds nothing to the Study:

   .. code-block:: bash

      imednet records import DEMO-STUDY vitals.csv --dry-run --simulation

   You should see:

   .. code-block:: text

      Dry run succeeded for study 'DEMO-STUDY': 1 record(s) validated. No HTTP write requests were sent.

3. Upload it, and wait for iMednet to finish:

   .. code-block:: bash

      imednet records import DEMO-STUDY vitals.csv --wait --simulation

   It worked if **State** is ``COMPLETED`` and **Failed Records** is ``0``.

For your own Study, set your keys as in :ref:`Use your own data <connect-your-account>` and leave
out ``--simulation``. Always run ``--dry-run`` first. Without it, the command changes your Study.

Add or change one Record
------------------------

.. code-block:: bash

   imednet records create DEMO-STUDY --form-key F_VS --subject-key SUBJ-001 --interval-name Baseline -d V_WEIGHT=71.0 --dry-run --simulation

To change a Record, see :doc:`record_update`.

If something goes wrong
-----------------------

* **The upload stopped part way:** do not run it again yet, or you may add Records twice. Look at
  what arrived with ``imednet records list``, then upload only the missing rows.
* **Failed Records is more than 0:** some rows were not accepted. See
  :doc:`/how-to/job_polling` to read the reasons.
* **"Unknown form" or "Unknown variables":** use the keys from ``imednet forms list`` and
  ``imednet variables list``, not the names on the screen.
* **"unverified_schema_constraints":** this is a warning. iMednet does not share which answers are
  required or allowed, so the check cannot cover them. To check those too, add ``--schema`` with a
  :doc:`data dictionary </how-to/data_dictionary>`.

Use it from Python
------------------

This part needs the :ref:`source install <install-from-source>`.

To register Subjects and add their Records in one run, use
``BulkRecordSubmissionWorkflow``. It waits for the Subjects before it sends the other Records.

Two-Phase Process
~~~~~~~~~~~~~~~~~

When submitting records in bulk, the operations are automatically separated into two phases:

1. **Registration Phase:** All ``REGISTER_SUBJECT`` test types are batched and submitted. The orchestrator polls until these registrations complete successfully.
2. **Data Phase:** All other record types (e.g., ``CREATE_NEW_RECORD``, ``UPDATE_SCHEDULED_RECORD``) are subsequently submitted, preventing missing subject errors.

Visual Workflow
~~~~~~~~~~~~~~~

The following diagram illustrates the internal two-phase orchestration:

.. mermaid::

    sequenceDiagram
        accTitle: Two-Phase Bulk Record Submission Sequence
        accDescr: Sequence showing Phase 1 subject registration batch submission and job polling followed by Phase 2 clinical data batch submission
        participant User
        participant Orchestrator as BulkRecordSubmissionWorkflow
        participant API as iMednet API
        participant Poller as PollingManager

        User->>Orchestrator: submit(Study, RecordSets)
        Note over Orchestrator,API: Phase 1: Registration
        Orchestrator->>API: create_record(Registration Batches)
        API-->>Orchestrator: Job IDs (Registration)
        Orchestrator->>Poller: poll(Registration Job IDs)
        Poller-->>Orchestrator: Completed
        Note over Orchestrator,API: Phase 2: Data Submission
        Orchestrator->>API: create_record(Data Batches)
        API-->>Orchestrator: Job IDs (Data)
        Orchestrator-->>User: SubmissionResult

Usage Example
~~~~~~~~~~~~~

The following script sets up a bulk submission instance and illustrates the two-phase workflow:

.. literalinclude:: /../examples/workflow_bulk_submission.py
   :language: python

Error Handling
~~~~~~~~~~~~~~

If the registration phase fails (i.e. one or more ``Job`` items return a ``FAILED`` state or record-level errors), the orchestrator raises a ``BulkSubmissionError`` immediately, avoiding cascading failures on the dependent ``Record`` data phase.

Direct Chunked Writes with ``create_or_update_records_batch``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

When ``Subject`` enrollment is already complete and you want schema-validated, chunked ``Record`` writes without ``GeneratedRecordSet`` wrappers, use :meth:`~imednet_workflows.record_update.RecordUpdateWorkflow.create_or_update_records_batch` (or :meth:`~imednet_workflows.record_update.AsyncRecordUpdateWorkflow.create_or_update_records_batch` for ``AsyncImednetSDK``) via ``sdk.workflows.record_update``:

.. testcode::

   from typing import Any, cast
   from imednet import ImednetSDK
   from imednet.simulation import reset_default_simulation_state
   from imednet_workflows.record_update import RecordUpdateWorkflow

   chunk_sdk = ImednetSDK(simulation_mode=True)
   chunk_updater = RecordUpdateWorkflow(cast(Any, chunk_sdk), batch_size=100)

   chunk_summary = chunk_updater.create_or_update_records_batch(
       study_key="STUDY",
       records_data=[
           {
               "formKey": "F_VS",
               "siteName": "SITE",
               "subjectKey": "SUB1",
               "intervalName": "Baseline",
               "data": {"V_WEIGHT": 71.0},
           }
       ],
       wait_for_completion=True,
       poll_interval=1,
       chunk_size=50,
   )
   assert chunk_summary.total_records == 1
   assert chunk_summary.all_successful is True
   print(chunk_summary.batch_ids, chunk_summary.all_successful)
   reset_default_simulation_state()

See :doc:`record_update` and :doc:`/how-to/job_polling` for ``BatchSubmissionSummary`` and partial ``JobStatus`` failure triage details.

Pre-Submission Data Dictionary Validation
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Before uploading large ``Record`` batches, pass ``schema=data_dictionary`` to
:class:`~imednet_workflows.record_update.RecordUpdateWorkflow` (or per call on
``create_or_update_records_batch``, ``create_or_update_records``, and
``sdk.records.create_batch``) to validate every chunk locally against ``Form``
required policies, ``Choice`` codelists, numeric/length bounds, and conditional XML
edit checks without extra ``/forms`` or ``/variables`` API round-trips:

.. testcode::

   from imednet import ImednetSDK
   from imednet.datadict import DataDictionary, Form, Metadata, Variable
   from imednet.errors import ValidationError
   from imednet.simulation import SimulationState, SimulationTransport
   from imednet_workflows.record_update import RecordUpdateWorkflow

   vitals_dd = DataDictionary(
       metadata=Metadata.create(study_key="STUDY"),
       forms=[
           Form(
               formKey="F_VS",
               formName="Vital Signs",
               variables=[
                   Variable(
                       variableName="V_WEIGHT",
                       variableType="Float",
                       required="Yes",
                       extraAttributes={"minValue": 35.0, "maxValue": 200.0},
                   )
               ],
           )
       ],
   )

   with ImednetSDK(
       simulation_mode=True,
       transport=SimulationTransport(SimulationState()),
   ) as sdk:
       updater = RecordUpdateWorkflow(sdk, batch_size=50, schema=vitals_dd)
       batch_summary = updater.create_or_update_records_batch(
           "STUDY",
           [
               {
                   "formKey": "F_VS",
                   "subjectKey": "SUB1",
                   "intervalName": "Baseline",
                   "data": {"V_WEIGHT": 71.4},
               }
           ],
       )
       assert batch_summary.total_records == 1

       direct_summary = sdk.records.create_batch(
           "STUDY",
           [
               {
                   "formKey": "F_VS",
                   "subjectKey": "SUB1",
                   "intervalName": "Baseline",
                   "data": {"V_WEIGHT": 72.0},
               }
           ],
           chunk_size=50,
           schema=vitals_dd,
       )
       assert direct_summary.total_records == 1

       try:
           updater.create_or_update_records_batch(
               "STUDY",
               [
                   {
                       "formKey": "F_VS",
                       "subjectKey": "SUB1",
                       "intervalName": "Baseline",
                       "data": {"V_WEIGHT": 10.0},
                   }
               ],
           )
       except ValidationError as exc:
           assert "V_WEIGHT" in str(exc)

See :doc:`/how-to/data_dictionary` for loading a ``DataDictionary`` from CSV
exports, CDISC ODM 1.3 XML, REDCap CSV, or the REST API.
