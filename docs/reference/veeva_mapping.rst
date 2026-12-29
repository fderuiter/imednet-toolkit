Veeva Vault mapping reference
=============================

.. meta::
   :description: Field by field mapping between iMednet and Veeva Vault Clinical Operations, the mapping file, status mapping, matching rules, dashboard measures and export files.

This page covers every mapped field, the mapping file, how records are matched, and what the
dashboard, export and JSON output contain.

Default field mapping
---------------------

Vault field names follow Veeva's standard Clinical Operations model. Yours may differ, and
setup adjusts or leaves out fields your Vault does not have.

Subject to ``subject__clin``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. list-table::
   :header-rows: 1
   :widths: 27 27 20 26

   * - iMednet
     - Vault field
     - Sent
     - Notes
   * - ``subjectKey``
     - ``name__v``
     - Create, update
     - The Subject name in Vault.
   * - ``subjectStatus``
     - ``subject_status__clin``
     - Create, update
     - Converted by ``status_map``. Setup also recognizes ``subject_status__v`` and
       ``subject_status_clin``.
   * - ``enrollmentStartDate``
     - ``enrolled_date__v``
     - Create, update
     - Date only. Any time is dropped.
   * - ``subjectId``
     - ``edc_id__v``
     - Create, link
     - Stored as ``imednet:<study key>:subject:<subjectId>``.
   * - ``siteId``
     - ``site__v``
     - Create
     - The matching Vault Study Site.
   * - (from the Vault Site)
     - ``study_country__v``
     - Create
     - The Study Country of that Study Site.
   * - (from the mapping file)
     - ``study__v``
     - Create
     - ``vault_study_id``.

Visit to ``visit__v``
~~~~~~~~~~~~~~~~~~~~~

.. list-table::
   :header-rows: 1
   :widths: 27 27 20 26

   * - iMednet
     - Vault field
     - Sent
     - Notes
   * - ``intervalName``
     - ``name__v``
     - Create, update
     - The Subject Visit name in Vault.
   * - ``visitDate``
     - ``visit_date__v``
     - Create, update
     - Date only.
   * - ``dueDate``
     - ``planned_date__v``
     - Create, update
     - Date only.
   * - ``visitId``
     - ``edc_id__v``
     - Create, link
     - Stored as ``imednet:<study key>:visit:<visitId>``.
   * - ``subjectId``
     - ``subject__v``
     - Create
     - The Subject this connector created or linked.
   * - ``intervalName``
     - ``visit_def__v``
     - Create
     - The matching Visit Definition, when there is one.
   * - (as for Subjects)
     - ``study__v``, ``study_country__v``, ``site__v``
     - Create
     - Sent where the object has these fields and the user can edit them.

iMednet dates that are not valid stop the row. An iMednet Visit without a visit date is still
synced, without that date.

Status mapping
--------------

Setup suggests these when a Vault status has the same label. It never invents a value:

.. list-table::
   :header-rows: 1
   :widths: 35 65

   * - iMednet status
     - Vault label setup looks for
   * - Screened
     - In Screening
   * - Enrolled
     - Enrolled
   * - Completed
     - Complete, or Completed
   * - Withdrawn
     - Withdrawn
   * - Screen Failed
     - Screen Failure, or Screen Failed
   * - Any other, such as Active, Baseline, Closed or Registered
     - No suggestion. Setup asks if the Study uses it.

A new status that first appears after setup needs attention until you add it to
``status_map``.

The mapping file
----------------

``imednet veeva setup`` saves one JSON file per Study. It says which Vault the Study belongs
to and how values are matched. It holds no credentials. For step-by-step use, see
:doc:`/how-to/veeva_vault`.

Location
~~~~~~~~

Setup prints the path. Files are kept under ``~/.imednet/veeva/``, separately for each iMednet
environment and profile, and only you can read them. Pass ``--config FILE`` to any
``imednet veeva`` command to use another file, for example one kept in version control.

The run history and lock file sit next to the mapping file.

Example
~~~~~~~

.. code-block:: json

   {
     "study_key": "STUDY",
     "vault_dns": "mycompany-ctms.veevavault.com",
     "vault_id": 1234,
     "vault_study_id": "0ST000000001001",
     "api_version": "v26.3",
     "subjects": {
       "object_name": "subject__clin",
       "key_field": "edc_id__v",
       "fields": {
         "name__v": "subject_key",
         "subject_status__clin": "subject_status",
         "enrolled_date__v": "enrollment_start_date"
       },
       "constants": {}
     },
     "visits": {
       "object_name": "visit__v",
       "key_field": "edc_id__v",
       "fields": {
         "name__v": "interval_name",
         "visit_date__v": "visit_date",
         "planned_date__v": "due_date"
       },
       "constants": {}
     },
     "status_map": {
       "Enrolled": "enrolled__v",
       "Closed": ""
     },
     "site_map": {
       "102": "0SI000000002001"
     },
     "visit_definition_map": {
       "Baseline": "0VD000000003001"
     }
   }

Status names such as ``enrolled__v`` are examples. Setup reads the real ones from your Vault.

Settings
~~~~~~~~

.. list-table::
   :header-rows: 1
   :widths: 25 75

   * - Setting
     - Meaning
   * - ``study_key``
     - The iMednet Study. The file is refused for any other Study.
   * - ``vault_dns``, ``vault_id``
     - The Vault. Both are checked after every sign-in with a user name and password.
   * - ``vault_study_id``
     - Record ID of the Vault Study.
   * - ``api_version``
     - Vault API version. The connector was written for ``v26.3``.
   * - ``subjects``, ``visits``
     - The object mappings below. Set ``visits`` to ``null`` to sync Subjects only.
   * - ``status_map``
     - iMednet Subject status to Vault status name. Capitals do not matter on the iMednet
       side. Use ``""`` to leave the Vault status alone. A status that is missing here blocks
       the Subject.
   * - ``site_map``
     - iMednet site ID to Vault Study Site record ID. Only needed where the names differ.
   * - ``visit_definition_map``
     - iMednet interval name, typed exactly, to Vault Visit Definition record ID. Only needed
       where the names differ.

Unknown settings are refused, so a typing mistake cannot be ignored silently.

Object mappings
~~~~~~~~~~~~~~~

.. list-table::
   :header-rows: 1
   :widths: 25 75

   * - Setting
     - Meaning
   * - ``object_name``
     - The Vault object.
   * - ``key_field``
     - A unique text field that holds the connector's key. Do not change it after the first
       sync, or existing links are lost.
   * - ``fields``
     - Vault field to iMednet value. Remove a line to stop syncing that field.
   * - ``constants``
     - Fixed values for fields your Vault requires, such as an object type. They are sent only
       when a record is created.

These iMednet values can be mapped:

.. list-table::
   :header-rows: 1
   :widths: 25 75

   * - For
     - Values
   * - Subjects
     - ``subject_key``, ``subject_status``, ``enrollment_start_date``, ``subject_id``,
       ``subject_oid``, ``site_name``
   * - Visits
     - ``interval_name``, ``visit_date``, ``due_date``, ``start_date``, ``end_date``,
       ``visit_id``, ``interval_id``, ``subject_key``

Dates need a Vault Date field, the status needs a Picklist field, and the rest need a text
field. Study, Study Country, Study Site, Subject and Visit Definition references are filled in
automatically from the Vault's own configuration.

Changing the mapping
~~~~~~~~~~~~~~~~~~~~

``imednet veeva map STUDY --edit`` shows the choices in your Vault and updates the file for
you. See :ref:`veeva-map`. You can also edit the file by hand.

**Use a field your company added.** Replace the Vault field name on the left. For example, to
store the enrollment date in ``enrollment_date__c``:

.. code-block:: json

   {"fields": {"name__v": "subject_key", "enrollment_date__c": "enrollment_start_date"}}

**Fill a field Vault requires.** If ``check`` warns that a field is required but not mapped, add
a fixed value:

.. code-block:: json

   {"constants": {"source_system__c": "iMednet"}}

**Choose an object type.** New records get your Vault's default type. To use another one, set
``object_type__v.api_name__v`` to its name. ``inspect`` lists the types:

.. code-block:: json

   {"constants": {"object_type__v.api_name__v": "healthy_volunteer__c"}}

**Match a Site or interval** whose name differs. ``map`` accepts the Vault name and stores the
record ID for you:

.. code-block:: bash

   imednet veeva map STUDY --set "site.102=Boston General"

Run ``imednet veeva check STUDY`` after every change.

.. _veeva-map-settings:

Map options
~~~~~~~~~~~

``--set`` takes ``SECTION.NAME=VALUE``. Vault values can be given by name or by label:

.. list-table::
   :header-rows: 1
   :widths: 18 37 45

   * - Section
     - Name and value
     - Example
   * - ``subjects``
     - Vault field = iMednet value
     - ``subjects.enrolled_date__v=enrollment_start_date``
   * - ``visits``
     - Vault field = iMednet value
     - ``visits.visit_date__v=visit_date``
   * - ``status``
     - iMednet status = Vault status. Leave the value empty to leave Vault's status alone.
     - ``status.Enrolled=enrolled__v``
   * - ``site``
     - iMednet site ID or name = Vault Study Site
     - ``site.102=Boston General``
   * - ``interval``
     - iMednet interval = Vault Visit Definition
     - ``interval.Week 4=Week 04``

``--constant`` takes ``subjects.FIELD=VALUE`` or ``visits.FIELD=VALUE``. ``--remove`` takes
``SECTION.NAME``. All three can be repeated. Removals are done first.

How suggestions are made
~~~~~~~~~~~~~~~~~~~~~~~~

Only fields that can hold the value are offered: you can edit them, the type fits, and the
object type uses them. The best reason comes first:

.. list-table::
   :header-rows: 1
   :widths: 30 70

   * - Reason
     - Meaning
   * - Standard Veeva field
     - The usual Clinical Operations field for this value.
   * - Same label
     - The Vault label says the same, such as "Enrollment Date".
   * - Similar label, similar name
     - Part of the wording matches. Check it before you accept it.

Setup uses a field by itself only when it is the single standard field or the single field
with the same label. Everything else waits for you.

.. _veeva-inspect-fields:

Inspect output
--------------

``imednet veeva inspect STUDY --output fields.csv`` and ``--format json`` give one row per
Vault field:

.. list-table::
   :header-rows: 1
   :widths: 32 68

   * - Column
     - Meaning
   * - ``object``, ``objectLabel``
     - The object the field belongs to.
   * - ``field``, ``label``, ``type``, ``help``
     - The field's API name, label, data type and help text.
   * - ``required``, ``requiredForTypes``
     - Whether a new record needs a value, always or for the listed object types.
   * - ``editable``
     - Whether your Vault user can write it. Inactive fields count as not editable.
   * - ``unique``, ``maxLength``, ``custom``
     - Limits on the value, and whether your company added the field.
   * - ``picklist``, ``values``
     - The picklist and its active choices, by name and label.
   * - ``linksTo``
     - The object a reference field points to.
   * - ``mappedFrom``
     - What fills the field: an iMednet value, a fixed value or the connector's key.

Without ``--object``, ``--search`` or ``--output``, the rows describe objects instead: how the
sync uses each one, its number of fields, its object types and your access.

How records are matched
-----------------------

#. **By key.** A record whose key field is ``imednet:<study key>:subject:<subject ID>`` or
   ``imednet:<study key>:visit:<visit ID>`` is the same record.
#. **Otherwise by content.** An unlinked Subject matches on name and Study Site. An unlinked
   Visit matches on Subject and Visit Definition (or name, when there is no definition), unless
   Vault holds a different visit date.
#. **More than one match** is never guessed. The row needs attention.

A Vault record whose key field already holds another system's value, such as one written by
Veeva EDC, is never adopted. The connector would create a second record beside it, which is why
the two must not run for the same Study.

Sites and Visit Definitions match by name when there is no explicit entry. Capitals and extra
spaces are ignored.

.. _veeva-dashboard-measures:

Dashboard measures
------------------

.. list-table::
   :header-rows: 1
   :widths: 30 70

   * - Measure
     - Definition
   * - In sync with Vault
     - Rows with nothing to change, divided by all compared Subjects and Visits.
   * - Ready to sync
     - Rows the next ``--apply`` would create, link or update.
   * - Needs attention
     - Rows that are not safe to write, grouped by reason.
   * - Subjects
     - Subjects that are not deleted in iMednet.
   * - Currently enrolled
     - Subjects whose iMednet status is Enrolled now. Someone who enrolled and later completed
       is not counted here.
   * - Enrollment over time
     - Running total of Subjects by iMednet enrollment date, whatever their status is now. A
       note says how many enrolled Subjects have no date.
   * - Visits, per Site
     - Visits that are not deleted, for Subjects that are not deleted.
   * - Subjects in Vault, per Site
     - All Subjects under the matching Vault Study Site, including ones not yet linked. "Not
       matched" means the Site has no match in Vault.

.. _veeva-export-files:

Export files
------------

``imednet veeva export`` writes one file per object that it can read and that refers to a
Study, named ``<object>.csv``. Only the mapped Study's records are included:

.. list-table::
   :header-rows: 1
   :widths: 35 65

   * - Object
     - Content
   * - ``study__v``, ``study_country__v``, ``site__v``
     - The Study, its countries and its Sites.
   * - ``subject__clin``, ``visit__v``, ``visit_def__v``
     - Subjects, Subject Visits and Visit Definitions.
   * - ``procedure__v``
     - Procedures.
   * - ``milestone__v``
     - Milestones.
   * - ``monitoring_event__ctms``
     - Monitoring events.
   * - ``pdv__ctms``
     - Protocol deviations.
   * - ``quality_issue__v``
     - Quality issues.
   * - ``enrollment_status__ctms``, ``metrics__ctms``, ``metrics_over_time__v``
     - Enrollment status and study metrics.

Every field of the object is a column, except long text, rich text and attachments. Cells that
a spreadsheet could run as a formula are made safe with a leading apostrophe. If the
mapping uses a different Subject object, that object is exported too. ``manifest.json`` lists
the row counts, the skipped objects with the reason, the time, and whether text was masked.

JSON output
-----------

Add ``--format json`` to ``check``, ``sync``, ``status``, ``dashboard`` or ``export``. The result
is one document with ``schemaVersion``, ``resource``, ``status``, ``count`` and ``items``.
Progress messages go to standard error, so the output can be piped safely.

Each item from ``sync`` has:

.. list-table::
   :header-rows: 1
   :widths: 25 75

   * - Field
     - Meaning
   * - ``type``
     - ``subject`` or ``visit``.
   * - ``action``
     - ``create``, ``link``, ``update``, ``unchanged`` or ``blocked`` (needs attention).
   * - ``subjectKey``, ``siteName``, ``visit``
     - The iMednet row.
   * - ``key``, ``vaultRecordId``
     - The connector's key, and the Vault record ID once it is known.
   * - ``changes``
     - Each value with ``field``, ``label``, ``before`` and ``after``.
   * - ``reason``
     - Why the row was blocked or failed.
   * - ``applied``
     - ``true`` if this run wrote the row.

``status`` is ``partial`` when ``--apply`` left any row failed or blocked, and ``complete``
otherwise.
