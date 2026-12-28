Triage Store Guide
==================

.. include:: /_includes/source_install.rst

:class:`~imednet_workflows.triage_store.TriageStore` provides a thread-safe,
SQLite-backed local review queue for clinical ``Record`` and ``Query`` triage
workflows with validated :class:`~imednet.models.triage.TriageStatus`
transitions (``NEW`` ↔ ``UNDER_REVIEW`` ↔ ``RESOLVED``), reviewer assignments,
annotations, and immutable transition history.

Default and ``IMEDNET_TRIAGE_DB_PATH`` stores automatically partition SQLite
files per normalized EDC ``base_url`` origin directory, enforce owner-only
``0700``/``0600`` permissions on POSIX hosts, and scrub ``Query`` comments,
annotations, and status transition notes against global and study-configured
``phi_fields`` sensitivity rules.

Managing a Local Triage Queue
-----------------------------

* :meth:`~imednet_workflows.triage_store.TriageStore.upsert_item` inserts or
  updates a :class:`~imednet.models.triage.TriageItem` (enforcing valid status
  transitions when updating an existing item).
* :meth:`~imednet_workflows.triage_store.TriageStore.assign_item` assigns a
  queued item to a reviewer ``user_id``.
* :meth:`~imednet_workflows.triage_store.TriageStore.add_annotation` appends a
  timestamped :class:`~imednet.models.triage.TriageAnnotation`.
* :meth:`~imednet_workflows.triage_store.TriageStore.update_status` validates the
  target ``TriageStatus`` transition and records a
  :class:`~imednet.models.triage.TriageHistoryEntry`.
* :meth:`~imednet_workflows.triage_store.TriageStore.get_queue` and
  :meth:`~imednet_workflows.triage_store.TriageStore.get_triage_item` hydrate
  items alongside ordered ``annotations`` and ``history``.

.. testcode::

   import tempfile
   from pathlib import Path
   from imednet.models.triage import TriageItem, TriageStatus
   from imednet_workflows import TriageStore

   with tempfile.TemporaryDirectory() as tmp_dir:
       store = TriageStore(Path(tmp_dir) / "study_triage.sqlite3")
       store.upsert_item(
           TriageItem(
               item_id="REC-101",
               study_key="STUDY",
               status=TriageStatus.NEW,
               severity="HIGH",
           )
       )
       store.assign_item("REC-101", "cdm_reviewer_1")
       store.add_annotation("REC-101", "cdm_reviewer_1", "Reviewing Vital Signs Query")
       store.update_status(
           "REC-101",
           TriageStatus.UNDER_REVIEW,
           user_id="cdm_reviewer_1",
           comment="Opened investigation with Site",
       )
       store.update_status(
           "REC-101",
           TriageStatus.RESOLVED,
           user_id="cdm_reviewer_1",
           comment="Verified updated Record value",
       )

       resolved_queue = store.get_queue("STUDY", status=TriageStatus.RESOLVED)
       assert len(resolved_queue) == 1
       assert len(resolved_queue[0].annotations) == 1
       assert len(resolved_queue[0].history) == 2
       print(resolved_queue[0].item_id, resolved_queue[0].status.value)

CLI Triage Queue Commands
-------------------------

Reviewers can synchronize ``Query`` queues into ``TriageStore``, inspect status
counts, assign ownership, record scrubbed reviewer notes, and inspect audit
transition history directly from the CLI via ``imednet workflows triage``:

.. code-block:: bash

   # Pull unresolved study queries into the isolated simulation SQLite TriageStore
   # (~/.imednet/simulation/triage.sqlite3; leaves live EDC queues untouched)
   imednet workflows triage sync DEMO-STUDY --unresolved --simulation

   # Inspect queued items (with subject_key, record_id, variable, description) and counts
   imednet workflows triage list DEMO-STUDY --status NEW --simulation
   imednet workflows triage counts DEMO-STUDY --simulation --format json

   # Claim DEMO-STUDY:701 (V_AGE demographic query) and start review in one step
   imednet workflows triage assign DEMO-STUDY:701 cdm_reviewer_1 \
       --status UNDER_REVIEW \
       --comment "Reviewing V_AGE demographic details" \
       --simulation

   # Append a standalone PHI-scrubbed reviewer note without changing ownership
   imednet workflows triage annotate DEMO-STUDY:701 \
       --user cdm_reviewer_1 \
       --comment "Confirmed V_AGE source document with site" \
       --simulation

   # Resolve the item and inspect its ordered audit transition history
   imednet workflows triage resolve DEMO-STUDY:701 --user cdm_reviewer_1 \
       --comment "Verified updated V_AGE demographic record value" \
       --simulation
   imednet workflows triage history DEMO-STUDY:701 --simulation --format json
