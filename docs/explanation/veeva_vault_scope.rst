Veeva Vault connector: scope and behavior
=========================================

.. meta::
   :description: Exactly what the iMednet to Veeva Vault connector reads, writes, stores and leaves out, and the rules it follows.

This page describes exactly what the connector covers, what it leaves out, and the rules it
follows. To use it, see :doc:`/how-to/veeva_vault`. For every field and setting, see
:doc:`/reference/veeva_mapping`.

The connector is **experimental**. Everything here is tested against a simulated Vault built
from Veeva's published documentation, and none of it has been confirmed on a real Vault yet.

Scope at a glance
-----------------

.. list-table::
   :header-rows: 1
   :widths: 30 20 50

   * - Area
     - Covered
     - Detail
   * - Vault Clinical Operations (CTMS)
     - Yes
     - The only Vault application the connector writes to.
   * - Subjects
     - Yes
     - Created, linked and updated in Vault.
   * - Visits
     - Yes
     - Created, linked and updated as Subject Visits. Can be turned off.
   * - Studies, Study Countries, Study Sites
     - Link only
     - Must already exist in Vault. Never created or changed.
   * - Visit Definitions
     - Link only
     - Must already exist in Vault. Never created or changed.
   * - Vault setup
     - Read only
     - Objects, fields, object types, picklists and your permissions are shown and used to
       suggest matches. The connector never changes how a Vault is configured.
   * - Dashboard
     - Yes
     - Compares both systems for one Study. Read-only.
   * - CSV export for BI tools
     - Yes
     - Reads 14 kinds of Vault record for one Study. Read-only.
   * - Terminal UI
     - Yes
     - Preview, sync, and match iMednet to Vault. Setup, dashboard and export are CLI only.
   * - Vault to iMednet
     - No
     - iMednet is the source of truth and is never changed.
   * - Veeva EDC (Vault CDMS)
     - No
     - Forms, casebooks and queries are not read or written.
   * - eTMF documents
     - No
     - No documents are read, created or filed.
   * - iMednet Records, Forms, Queries, Codings and Users
     - No
     - Not read by the connector.
   * - Deleting or merging Vault records
     - No
     - The row is reported so a person can decide.
   * - Moving a Subject between Sites
     - No
     - Reported. Use Vault's own Subject transfer.
   * - Built-in scheduler or web page
     - No
     - Use cron or another scheduler with the CLI.

How a sync works
----------------

#. **Read iMednet.** All Sites, Subjects and Visits of the Study.
#. **Check the mapping.** The mapping file is compared with the Vault's own configuration. Any
   error stops the sync here.
#. **Read Vault.** The Study's Sites, Subjects, Subject Visits and Visit Definitions.
#. **Compare.** Every iMednet row gets one action: create, link, update, in sync, or needs
   attention.
#. **Show the preview.** Without ``--apply`` it ends here.
#. **Write.** Subjects first, because Visits refer to them, in batches of up to 500.
#. **Report.** The outcome of every row, plus an entry in the local history.

Every run compares all of the Study's rows. There is no "changes since last time" marker that
could be wrong, so a missed or interrupted run is corrected by the next one.

Rules the connector follows
---------------------------

**When a record is created**, it gets the connector's key, the mapped values that iMednet has,
any ``constants``, and its references: Study, Study Country and Study Site, plus Subject and
Visit Definition for a Visit.

**When a record is linked**, it gets the key and any mapped values that differ. Nothing else is
touched.

**When a record is updated**, only the mapped values that differ are sent. References and
``constants`` are not changed after creation.

**When a value is empty in iMednet**, the Vault value stays as it is.

**When someone edits a mapped value in Vault**, the next sync shows it as an update and, once
applied, replaces it with the iMednet value. Fields that are not mapped are never touched.

**When a Subject or Visit is deleted in iMednet**, it needs attention if Vault still has it, and
is ignored if Vault never had it. Visits of a deleted Subject are ignored.

**When a Visit has no matching Visit Definition**, it is still created and a warning names the
interval, unless your Vault requires a definition. In that case the Visit needs attention.

**When a Subject changed Site in iMednet**, the Subject and its Visits need attention until the
Subject is transferred in Vault.

**When something is unclear**, such as two possible matches, nothing is written for that row.

What prevents duplicates and mistakes
-------------------------------------

.. list-table::
   :header-rows: 1
   :widths: 40 60

   * - Risk
     - Protection
   * - Creating the same record twice
     - Creates use Vault's upsert on a unique key. Repeating one updates the same record.
   * - Writing to the wrong Vault
     - After a user name sign-in, the Vault ID and address must match the mapping file.
   * - Writing by accident
     - Preview is the default. Writing needs ``--apply`` and a confirmation or ``--yes``.
   * - Two people syncing at once
     - One sync per Study at a time on a computer. This does not cover different computers, so
       schedule each Study in one place.
   * - A dropped connection
     - Brief failures are retried. If the connection is lost, remaining rows are reported as
       not attempted.
   * - One bad row
     - It fails alone. Visits of a Subject that could not be created are skipped.

Vault's own validation rules, required fields, lifecycles and automations still apply. If
Vault rejects a row, its message is shown.

What is read, sent and stored
-----------------------------

.. list-table::
   :header-rows: 1
   :widths: 25 75

   * - Where
     - What
   * - Sent to Vault
     - The mapped values, the connector's key and the references. By default that is the
       Subject key, status and enrollment date, and the Visit name, date and due date.
   * - Mapping file
     - Vault address, record IDs and field names. No credentials and no Subject data.
   * - Run history
     - Saved when a sync writes something. Time, counts, connector keys, Vault record IDs and field names. No field values. The
       keys contain iMednet's internal Subject and Visit IDs.
   * - Dashboard
     - Counts, Site names, statuses and interval names. No Subject identifiers.
   * - CSV export
     - Vault records. Text on Subject-level records is masked unless you turn that off.
   * - Screen and ``--format json``
     - The preview shows Subject keys and values, so treat saved output as Study data.
   * - Never stored
     - Vault passwords, access tokens and sessions.

Files the connector creates can be read only by your user account, on systems that support it.

Vault API calls
---------------

For your Vault administrator. All calls use HTTPS and send the client ID
``imednet-toolkit-veeva-connector``, so they can be found in Vault's API usage logs.

.. list-table::
   :header-rows: 1
   :widths: 45 55

   * - Call
     - Used for
   * - ``POST /auth``, ``DELETE /session``
     - Signing in and out. Not used with an access token.
   * - ``GET /metadata/vobjects``
     - Listing the Vault's objects.
   * - ``GET /metadata/vobjects/{object}``
     - Reading field definitions.
   * - ``GET /configuration/Objecttype``
     - Reading object types and the fields each one uses. Skipped if the user may not.
   * - ``GET /objects/users/me/permissions``
     - Showing what the user may do with an object. Used by ``inspect`` only.
   * - ``GET /objects/picklists/{name}``
     - Reading the choices of picklist fields, such as the Subject status.
   * - ``POST /query``
     - Reading records with VQL.
   * - ``POST /vobjects/{object}?idParam=edc_id__v``
     - Creating Subjects and Subject Visits.
   * - ``PUT /vobjects/{object}``
     - Linking and updating Subjects and Subject Visits.

Known limits
------------

* One mapping file connects one iMednet Study to one Vault Study.
* All rows are held in memory during a sync.
* Subject and Visit are each mapped to one Vault object.
* Only the iMednet values listed in :doc:`/reference/veeva_mapping` can be mapped. Values from
  Forms, such as demographics, cannot.
* Status names, permissions and required fields differ between Vaults. ``check`` finds most
  differences, but only a sandbox run confirms your Vault's own rules.
