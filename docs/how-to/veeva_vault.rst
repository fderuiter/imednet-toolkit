Sync a Study to Veeva Vault
===========================

.. index::
   ! veeva
   ! vault
   ! veeva vault

.. include:: /_includes/source_install.rst

.. meta::
   :description: Send iMednet Subjects and Visits to Veeva Vault Clinical Operations, build a dashboard, and export Vault data for BI tools.

``imednet veeva`` copies ``Subject`` and ``Visit`` data from iMednet into Veeva Vault
Clinical Operations (CTMS), so enrollment and visit dates are not typed twice. It also
builds a dashboard that compares both systems, and exports Vault records for BI tools.

.. warning::

   **Experimental.** The connector is built from Veeva's published API reference (v26.3) and
   tested against a simulated Vault. It has not yet run against a real one. Vaults are
   heavily configured, so use a sandbox first and work through
   :ref:`veeva-sandbox-checklist`.

What it does and does not do
----------------------------

* Data moves one way, from iMednet to Vault. The connector never changes iMednet.
* It creates and updates **Subjects** and **Subject Visits** in Vault.
* It links to Vault **Studies**, **Study Sites** and **Visit Definitions**, and never
  creates or changes them. Your CTMS team owns those.
* It never deletes anything in Vault, and an empty iMednet value never clears a Vault value.
* It does not cover Veeva EDC, eTMF documents, or moving data from Vault to iMednet.

:doc:`/explanation/veeva_vault_scope` has the full scope, every rule the sync follows, and
what is stored where.

Try it without a Vault
----------------------

Simulation uses made-up iMednet data and an in-memory Vault. It needs no credentials, and
nothing leaves your computer:

.. code-block:: bash

   imednet veeva sync DEMO-STUDY --simulation
   imednet veeva sync DEMO-STUDY --simulation --apply --yes
   imednet veeva dashboard DEMO-STUDY --simulation --open
   imednet veeva inspect DEMO-STUDY --simulation
   imednet veeva map DEMO-STUDY --simulation

Each command starts with a fresh simulated Vault, so the same changes appear every time.

Before you start
----------------

Ask your Vault administrator for these:

.. list-table::
   :header-rows: 1
   :widths: 30 70

   * - You need
     - Why
   * - A sandbox Vault
     - To check the mapping safely before using production.
   * - Vault DNS and Vault ID
     - The address, such as ``mycompany-ctms.veevavault.com``, and its number. After signing
       in with a user name, the connector checks both and stops if it landed in a different
       Vault. An access token already belongs to one Vault.
   * - An integration user with API access
     - Prefer a dedicated user, so Vault's audit trail shows which changes came from here.
   * - Read access to Study, Study Country, Study Site and Visit Definition
     - To find the records to link to.
   * - Read, create and edit access to Subject and Subject Visit
     - To write to them. This includes edit access to the **EDC ID** field, which must be
       unique. The connector stores its own key there.

.. important::

   If Veeva's own EDC connection already fills Subjects for a Study, do not also run this
   connector for that Study. Both use the EDC ID field and would create two copies of each
   Subject.

Set your credentials
--------------------

Use an access token, or a user name and password. The token wins if both are set:

.. code-block:: bash

   export IMEDNET_VEEVA_ACCESS_TOKEN="..."

   # or
   export IMEDNET_VEEVA_USERNAME="integration.user@mycompany.com"
   export IMEDNET_VEEVA_PASSWORD="..."

If neither is set and you are at a terminal, the connector asks, and hides the password as
you type. Vault credentials are never written to disk by the connector, and are hidden in
error messages. Your iMednet credentials work as usual, see :doc:`/reference/configuration`.

Connect a Study
---------------

.. code-block:: bash

   imednet veeva setup STUDY

Setup asks for the Vault, finds the Vault Study, and matches your iMednet statuses to the
statuses in that Vault. It asks only about what has no clear match. It then saves a mapping
file and checks it. For scripts, pass the answers as options:

.. code-block:: bash

   imednet veeva setup STUDY --vault-dns mycompany-ctms.veevavault.com \
       --vault-id 1234 --vault-study "PROTOCOL-001"

Add ``--no-visits`` to sync Subjects only. At a terminal, setup also offers matches for
anything else it could not settle. Press Enter to skip one and come back to it later.

.. _veeva-inspect:

See how your Vault is set up
----------------------------

Every Vault is configured differently. ``inspect`` shows what yours has, without changing
it:

.. code-block:: bash

   imednet veeva inspect STUDY                          # the objects the sync uses
   imednet veeva inspect STUDY --object subject__clin   # every field of one object
   imednet veeva inspect STUDY --search "enroll"        # find a field by name, label or choice
   imednet veeva inspect STUDY --all                    # every object in the Vault

For each field you see its label, type, limits, choices, whether Vault requires it, and which
iMednet value fills it. For each object you see its types and what your Vault user may do.

* Before setup, add ``--vault-dns`` and ``--vault-id`` to look at a Vault first.
* Add ``--output fields.csv`` to save the fields for a spreadsheet, for example to agree on
  the mapping with your CTMS team.
* ``--object`` accepts a name or a label, and can be repeated.

Only the Vault's setup is read, not its Subject or Visit records.

.. _veeva-map:

Match iMednet to your Vault
---------------------------

``map`` compares your Study with the Vault. It lists every field, status, Site and interval,
what each one is matched to, and what the connector suggests:

.. code-block:: bash

   imednet veeva map STUDY          # review, changes nothing
   imednet veeva map STUDY --edit   # go through what needs attention

.. list-table::
   :header-rows: 1
   :widths: 22 78

   * - State
     - Meaning
   * - Fix
     - Something cannot sync until you match it.
   * - Review
     - Nothing is blocked, but there is a suggestion or a field that Vault requires.
   * - OK
     - Matched.
   * - Not synced
     - An iMednet value that you do not send. That is fine.

With ``--edit``, type the number of a choice or its Vault name. Type ``-`` for none, or press
Enter to skip. You confirm before the file is saved. Suggestions are never applied without
you.

For scripts, set matches with options. Each one is checked against the Vault first. If any is
wrong, nothing is saved:

.. code-block:: bash

   imednet veeva map STUDY --set "subjects.enrollment_date__c=enrollment_start_date"
   imednet veeva map STUDY --set "status.Closed=Withdrawn"
   imednet veeva map STUDY --set "site.102=Boston General"
   imednet veeva map STUDY --set "interval.Week 4=Week 04"
   imednet veeva map STUDY --constant "subjects.source_system__c=iMednet"
   imednet veeva map STUDY --remove "site.102"

``map`` changes only the mapping file, never the Vault. :doc:`/reference/veeva_mapping`
describes every setting. Afterwards, run ``imednet veeva check STUDY``. It compares the file
with the live Vault and changes nothing.

Preview, then sync
------------------

.. code-block:: bash

   imednet veeva sync STUDY                 # preview, changes nothing
   imednet veeva sync STUDY --apply         # preview, ask, then write
   imednet veeva sync STUDY --apply --yes   # write without asking

Each row in the preview has one action:

.. list-table::
   :header-rows: 1
   :widths: 22 78

   * - Action
     - Meaning
   * - Create
     - Vault has no matching record.
   * - Link existing
     - Vault already has the same Subject (same name and Site) or the same Visit (same
       Subject and Visit Definition, and no conflicting date). The connector adopts it
       instead of creating a duplicate.
   * - Update
     - Already linked, but some values differ. Only those values are sent.
   * - In sync
     - Nothing to do. Hidden unless you add ``--all``.
   * - Needs attention
     - Not safe to write. The reason is shown, see `Fix rows that need attention`_.

Running the sync again is safe. Each record carries a permanent key in its EDC ID field, so
a repeated or interrupted run updates the same record and cannot create a second one.

If Vault rejects a row, the others still go through. The failed rows are listed with Vault's
own message, and the command exits with status ``1``.

Use the terminal UI
-------------------

In ``imednet tui``, select a Study and press ``v``.

.. image:: /assets/veeva-tui.svg
   :alt: Terminal window listing three changes for DEMO-STUDY, with the before and after value of the selected Subject below and an Apply button.

* Move through the rows to see each value before and after.
* ``a`` asks for confirmation, then ``y`` writes and ``n`` cancels.
* ``m`` opens the mapping, see below.
* ``r`` compares again, ``u`` shows rows that already match, and ``Esc`` closes.

If no Vault credentials are set, the screen asks you to sign in. It uses the same mapping
file as the CLI, so run ``imednet veeva setup`` once first.

Press ``m`` to match iMednet to your Vault without leaving the terminal UI:

.. image:: /assets/veeva-mapping-tui.svg
   :alt: Terminal window listing each iMednet item with its state and Vault match. Below, a list offers the Vault field Subject OID, marked as having the same label.

* Rows that need attention come first. ``Enter`` lists the choices in your Vault, and a second
  ``Enter`` picks one and saves the mapping file.
* ``f`` shows every Vault field of the objects in use. ``/`` filters them.
* ``Esc`` goes back. If you changed something, the preview is compared again.

Build a dashboard
-----------------

.. code-block:: bash

   imednet veeva dashboard STUDY --open
   imednet veeva dashboard STUDY --output reports/study.html
   imednet veeva dashboard STUDY --format json

.. image:: /assets/veeva-dashboard.png
   :alt: Dashboard with tiles for sync percentage, Subjects, Sites and rows needing attention, then charts of the match with Vault, Subjects by status and enrollment over time.

The result is one HTML file that works offline, in light and dark mode. It shows how much of
iMednet is already in Vault, Subjects by status, enrollment over time, counts per Site, and
what is blocking the sync. It contains counts and Site names, but no Subject identifiers.
Building it does not change either system. :ref:`veeva-dashboard-measures` defines each number.

Export Vault data for Power BI, Tableau or Excel
------------------------------------------------

.. code-block:: bash

   imednet veeva export STUDY --output-dir vault-data

This saves one CSV file per Vault object for the Study: the Study, its countries, Sites,
Subjects, Visits and Visit Definitions, plus milestones, monitoring events, protocol
deviations, procedures, quality issues, enrollment status and metrics where your Vault has
them. Join the files on the ``id`` column. For example, ``site__v`` in ``subject__clin.csv``
holds the ``id`` of a row in ``site__v.csv``. The complete object list is in
:ref:`veeva-export-files`.

* Objects your Vault does not have, or that the user cannot read, are skipped. The reason is
  printed and saved in ``manifest.json``.
* Text on Subject-level records is replaced with ``***MASKED***``. IDs, dates, statuses and
  numbers are kept. Add ``--no-mask-phi`` only if the files go somewhere approved for it.
* Long text, rich text and attachment fields are left out.

Run it on a schedule
--------------------

``sync --apply --yes`` never prompts, so it works in cron or any scheduler. For example, to
sync every day at 06:10:

.. code-block:: text

   10 6 * * * . /etc/imednet/veeva.env && imednet veeva sync STUDY --apply --yes --format json >> /var/log/imednet-veeva.jsonl

Keep the environment file readable only by the user that runs the job.

.. list-table::
   :header-rows: 1
   :widths: 15 85

   * - Exit status
     - Meaning
   * - ``0``
     - Everything was written or already in sync. A preview also returns ``0``.
   * - ``1``
     - Some rows failed or need attention, or the sync could not start.
   * - ``2``
     - The command was typed incorrectly.

Only one sync of a Study can run at a time on a computer. ``imednet veeva status STUDY``
lists recent runs from that computer. The history keeps record IDs and field names, but never
the values.

Fix rows that need attention
----------------------------

.. list-table::
   :header-rows: 1
   :widths: 40 60

   * - Message
     - What to do
   * - Site has no matching Vault Study Site
     - The names differ. Match them with ``imednet veeva map STUDY --edit``, or create the
       Study Site in Vault.
   * - Status has no mapping
     - Match it with ``imednet veeva map STUDY --edit``. Choose none to leave the Vault status
       alone.
   * - Vault requires a value which is empty in iMednet
     - Enter the value in iMednet.
   * - Longer than Vault's limit
     - Shorten the value in iMednet, or ask for a longer Vault field.
   * - Unlinked Vault records match this Subject or Visit
     - Vault has duplicates. Merge or rename them in Vault.
   * - Subject moved to another Site
     - Use Vault's own Subject transfer, then sync again. The Subject's Visits wait until then.
   * - Deleted in iMednet but still live in Vault
     - Decide what should happen in Vault. The connector never deletes.
   * - Its Subject is not in Vault yet
     - Resolve the Subject's own row first. Its Visits follow.

Other problems
--------------

.. list-table::
   :header-rows: 1
   :widths: 40 60

   * - Message
     - What to do
   * - Login landed in a different Vault
     - Check the Vault DNS and ID, and that this user has access to that Vault. Nothing was
       read or written.
   * - ``INVALID_SESSION_ID`` with an access token
     - The token has expired or was revoked. Create a new one.
   * - ``INSUFFICIENT_ACCESS``
     - The integration user lacks a permission from `Before you start`_.
   * - A field does not exist or is not editable
     - Run ``imednet veeva map STUDY --edit`` and choose another field.
   * - Outcome unknown, run the sync again
     - The connection dropped during a write. Running again is safe.

Requests that Vault throttles, and brief network failures, are retried up to three times.

Use it from Python
------------------

.. code-block:: python

   from imednet import ImednetSDK
   from imednet_workflows.veeva import fetch_source, open_connector

   with ImednetSDK(simulation_mode=True) as sdk:
       source = fetch_source(sdk, "DEMO-STUDY")
       connector = open_connector("DEMO-STUDY", source, sdk=sdk)
       with connector.client:
           plan = connector.plan(source)
           print(plan.counts)
           report = connector.apply(plan)
           print(len(report.applied), "written")

``plan`` only reads. ``apply`` writes exactly what the plan contains. See
:doc:`/reference/api/imednet_workflows.veeva` for every class and function.

.. _veeva-sandbox-checklist:

Sandbox checklist
-----------------

Complete this on a sandbox Vault before production, with a Study you can afford to change:

#. ``imednet veeva setup`` finds the right Study and maps every status.
#. ``imednet veeva inspect`` shows the objects, fields and types your CTMS team expects.
#. ``imednet veeva map`` shows nothing to fix.
#. ``imednet veeva check`` reports no errors, and you have read every warning.
#. The preview shows the number of Subjects and Visits you expect.
#. After ``--apply``, open a few Subjects and Visits in Vault. The status, dates, Site and
   country are right.
#. A second ``--apply`` writes nothing.
#. Change one status in iMednet. Only that Subject appears as an update.
#. Vault's audit trail names the integration user.
#. The dashboard counts agree with Vault's own reports.

If a field name, status or permission differs from this guide, please
`open an issue <https://github.com/fderuiter/imednet-toolkit/issues>`_. Do not include
Subject data. Your organization remains responsible for validating the connector for
regulated use.

Sources
-------

* `Vault API reference <https://general.veevavault.dev/vault-api/>`_ (v26.3)
* `EDC ID and Subject fields in Clinical Operations <https://clinical.veevavault.help/en/gr/48805/>`_
