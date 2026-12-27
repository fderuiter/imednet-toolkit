Command Line Interface (CLI)
============================

The package installs an ``imednet`` command that wraps common SDK features. The CLI
reads authentication details from environment variables (or runs completely offline
against synthetic ``SimulationTransport`` fixtures when ``--simulation`` or
``IMEDNET_SIMULATION_MODE=true`` is passed). Every Study-scoped command across core,
``datadict from-api``, ``export``, ``workflows``, and ``tui`` accepts either a
positional ``STUDY`` argument or ``-s`` / ``--study-key STUDY`` (passing conflicting
values exits with status code ``2``). See :doc:`/reference/configuration` for the full
list of environment variables and details on using an ``.env`` file.

.. container:: cli-reference-callout

   Need full option syntax for all 20 commands? Open :doc:`/reference/cli_reference` in Reference →

Profiles, authentication, and active studies
--------------------------------------------

Manage named environment profiles in ``~/.imednet/config.toml``, store persistent
credentials in your OS keyring (``pip install "imednet[keyring]"``) or encrypted local
vault (``pip install "imednet[crypto]"``), and persist your active ``Study`` key once
so subsequent CLI and TUI commands inherit the same context:

.. code-block:: bash

   # Create an offline simulation profile and set it active
   imednet profile add demo --simulation-mode --study-key DEMO-STUDY --use
   imednet profile list
   imednet profile show demo

   # Install a credential backend, then persist live credentials and check status
   pip install "imednet[keyring]"  # or: pip install "imednet[crypto]"
   imednet auth login
   imednet auth status

   # Persist an active study key for the active profile (or override with --profile)
   imednet studies use DEMO-STUDY
   imednet subjects list --format json

   # Launch the TUI directly against the same config.toml profile
   imednet tui --profile demo
   imednet tui  # uses active_profile and study_key from config.toml

Switch or remove profiles at any time with ``imednet profile use <name>`` and
``imednet profile remove <name>``, or clear stored credentials with
``imednet auth logout``. See :doc:`/reference/configuration` for the full
``config.toml`` schema and precedence rules.

Interactive terminal interface and data grid
--------------------------------------------

``imednet-tui`` and the ``imednet[tui]`` extra are not yet tagged on PyPI. Install them
from a repository source checkout to launch the interactive Mission Control dashboard for
browsing studies, sites, subjects, and background jobs:

.. code-block:: bash

   git clone https://github.com/fderuiter/imednet-toolkit.git
   cd imednet-toolkit
   pip install -e ./packages/plugins-tui -e "./packages/core[tui]"
   imednet tui
   imednet tui --profile demo
   imednet tui --study DEMO-STUDY --batch BATCH --batch JOB-1002
   imednet tui DEMO-STUDY --simulation
   imednet tui --high-contrast
   IMEDNET_HIGH_CONTRAST=1 imednet --high-contrast tui

Within ``imednet tui``, use ``Tab`` / ``Shift+Tab`` and arrow keys to move across panels,
``Enter`` to select a study or site (re-selecting the active site clears the site filter)
or to validate and stage/register batch IDs in ``#batch_id_input`` (staging ``QUEUED``
entries when no ``Study`` is selected yet and preserving draft text if validation fails),
``Enter`` or ``Space`` on ``#job_table`` to toggle the focusable split
``#job_detail_panel`` alongside ``#job_table`` (displaying the six-field ``Job`` metadata
``jobId``, ``batchId``, ``state``, ``dateCreated``, ``dateStarted``, and ``dateFinished``,
plus sanitized ``resultUrl``, ``Record`` errors, and explicit ``NOT_FOUND`` or failure
diagnostics, scrollable via ``Tab`` and ``Up`` / ``Down`` / ``PageUp`` / ``PageDown`` /
``Home`` / ``End`` while keeping ``#job_table`` rows visible on ``80x24`` consoles),
``Esc`` on the Jobs tab to exit ``#batch_id_input`` or close ``#job_detail_panel`` (and
``Esc`` on the Logs tab or once ``#job_detail_panel`` is closed to clear an active site
filter immediately), ``q`` to quit, ``d`` to toggle dark mode, ``h`` to toggle
high-contrast mode, ``v`` to preview and sync the selected Study to Veeva Vault (see
:doc:`/how-to/veeva_vault`), ``r`` to refresh active study data, and ``a`` to load all pages when a
panel is truncated. Single-key shortcuts are suppressed automatically while typing batch
IDs in ``#batch_id_input``, and ``LogViewer`` and ``#job_detail_panel`` mask default
``Subject`` PHI and committed ``StudyConfiguration`` ``phiFields`` across URL filters,
plain filter expressions, and multiline JSON to ``***MASKED***`` without masking exempt
study/subject/record identifiers. Pass ``--study`` and repeatable ``--batch`` flags at
launch to open a study and monitor specific batch jobs immediately (or pass ``--batch``
without ``--study`` to stage ``QUEUED`` batches until a ``Study`` is selected), and pass
``--force`` only when intentionally bypassing TTY stream checks.

When ``stdin`` and ``stdout`` are attached to an interactive terminal (with a valid
non-``dumb`` ``TERM`` entry in terminfo), core list commands render results in
``InteractiveDataGrid``, a curses-driven table with live filtering and record inspection:

* ``Up`` / ``Down`` (or ``k`` / ``j``), ``Page Up`` / ``Page Down``, ``Home`` / ``End``: navigate rows (or scroll detail text inside narrow ``24``–``49``-column full-width modals while keeping the list selection fixed).
* ``Left`` / ``Right`` (or ``h`` / ``l``): scroll columns horizontally across wide tables.
* ``/``: enter live search mode across table columns, record metadata, and form variables (``Enter`` commits search input; ``Esc`` cancels uncommitted search edits and restores the anchored selection).
* ``a``: load all remaining pages into ``InteractiveDataGrid`` when the initial 100-item TTY view is truncated, re-evaluating any active ``/`` filter.
* ``Enter`` or ``Space``: toggle item inspection—opening a split side panel on ``>= 50``-column terminals (``[`` / ``]`` scrolls lines and ``{`` / ``}`` scrolls pages with ``Lines X-Y of Z`` ``▲`` / ``▼`` cues) or a full-width detail modal on narrow ``24``–``49``-column panes (scrolled with ``Up`` / ``Down``, ``k`` / ``j``, ``Page Up`` / ``Page Down``, ``Home`` / ``End``, ``[`` / ``]``, or ``{`` / ``}``; closed with ``Esc``, ``Enter``, or ``Space``).
* ``?``: toggle a compact read-only keyboard shortcut overlay without altering row selection, panel scroll offset, or active filters (``Esc`` or ``?`` dismisses the overlay first before closing an inspection panel/modal or clearing an active filter).
* ``q``: exit ``InteractiveDataGrid``.

Set ``IMEDNET_NON_INTERACTIVE=1`` or pass ``--no-interactive`` (or pipe stdout in scripts
and CI) to bypass ``InteractiveDataGrid`` and emit plain ASCII tabular output instead, or
use ``imednet tui --no-interactive`` to block full-screen TUI launches with exit code ``1``:

.. code-block:: bash

   IMEDNET_NON_INTERACTIVE=1 imednet studies list
   imednet tui --no-interactive

Veeva Vault sync, dashboard and export
--------------------------------------

``imednet veeva`` sends Subjects and Visits to Veeva Vault Clinical Operations. ``sync``
previews by default and writes only with ``--apply``. It is experimental, see
:doc:`/how-to/veeva_vault`:

.. code-block:: bash

   imednet veeva sync DEMO-STUDY --simulation
   imednet veeva dashboard DEMO-STUDY --simulation --open
   imednet veeva export DEMO-STUDY --simulation --output-dir vault-data

Interactive workflow wizards
----------------------------

When ``imednet-workflows`` is installed, workflow commands support ``--interactive``
step-by-step wizard prompts for study keys, filters, and state ledger updates:

.. code-block:: bash

   imednet workflows extract-records --interactive
   imednet workflows state show --interactive
   imednet workflows state set --interactive
   imednet workflows state reset --interactive
   imednet workflows uat run --interactive

Machine-readable core reads
---------------------------

The CLI uses standard-library argparse; install ``imednet[cli]`` only for optional
dotenv/logging helpers. Use the existing nested ``--help`` for command-specific flags.

.. code-block:: bash

   imednet studies list --simulation --format json
   imednet subjects list STUDY --filter subject_status=Enrolled --format json
   imednet subjects list --study-key STUDY --format json
   imednet users list STUDY --include-inactive --format json
   imednet codings list STUDY -f dictionaryName=MedDRA --format json
   imednet records list STUDY --format json
   imednet jobs status STUDY BATCH --format json
   imednet jobs wait STUDY JOB-1002 --resolve-results --timeout 60 --format json
   imednet workflows extract-records STUDY --format json
   imednet workflows state show --study-key STUDY --format json
   imednet workflows uat run STUDY --dry-run --simulation --format json
   imednet subject-data STUDY SUB1 --format json
   IMEDNET_CLI_OUTPUT_FORMAT=json imednet studies list

Supported core list resources are studies, queries, variables, record-revisions,
sites, forms, records, subjects, intervals, visits, codings, and users, alongside
``workflows extract-records``, ``workflows state show`` (resource ``ledger_state``),
``workflows uat run`` (resource ``uat_run``), and ``subject-data`` (plus write batch
summaries for ``records create``, ``records update``, ``records import``, and
``subjects register``). JSON reads emit one envelope
with ``schemaVersion: "1.0"``, ``resource``, ``status: "complete"``, ``count`` and
``items`` (set ``IMEDNET_CLI_OUTPUT_FORMAT=json`` to default ``--format`` commands,
``datadict validate``, and ``datadict diff`` to JSON unless an explicit ``--format`` flag overrides it), while
write commands emit ``status: "failed"`` with exit code ``1`` (including
``unsubmittedChunks`` when a batch write stops mid-submission) when schema/input
validation, a chunk ``POST``, or ``--wait`` polling fails; API or path-validation errors
occurring before chunk writes start leave ``stdout`` empty and report redacted diagnostics
on ``stderr``. Empty list results use an empty items array, whereas ``subject-data`` exits ``1`` on ``stderr`` when the requested Subject does not exist in the Study (in table mode, non-interactive runs print four labeled ASCII tables for the ``Subject`` summary, ``Visit`` schedule, ``Record`` payloads, and ``Query`` items with PHI masked, while interactive TTY runs open ``InteractiveDataGrid`` with formatted dossier cards). Item fields use the SDK models'
JSON aliases; the JSON view includes model fields beyond the human summary table.
Progress and diagnostics use stderr. A retrieval or serialization failure emits
no success response and exits 1; partial iterators are not reported as complete.
Usage failures exit 2, SDK-command interruption exits 130, and success/help exits 0.

Batch writes, schema-aware coercion, and dry runs
-------------------------------------------------

``imednet records create``, ``imednet records update``, ``imednet records import``, and
``imednet subjects register`` share a unified write pipeline across inline flags, ``--json``,
``-f`` / ``--file`` (or positional ``FILE`` on ``records import``), and piped ``-`` ``stdin``
(auto-detecting JSON or CSV while rejecting interactive TTY ``stdin`` before opening SDK
connections):

.. code-block:: bash

   imednet records create STUDY --form-key F_DM --subject-key SUB-001 \
       -d ZIP_CODE=90210 -d 'NOTE="0042"' --schema ./study_dd.json --dry-run
   imednet records update STUDY --record-id 601 --visit-id 401 --record-status Complete \
       -d V_AGE=51 --reason-for-change "Chart correction" --wait --format json
   cat batch.csv | imednet records import STUDY - --schema api --wait --format json
   imednet subjects register STUDY --file subjects.csv --skip-existing --wait
   imednet subjects register STUDY --form-id 10 --site-id 1 \
       --record-status "Record Complete" --reason-for-change "Enrollment" --wait --format json

When ``--wait`` is supplied on write commands, or when running ``imednet jobs wait``,
terminal ``resultUrl`` payloads are verified automatically according to the active
``IMEDNET_RESULT_RESOLUTION_POLICY`` (default ``if_result_url``; override per command with
``--resolve-results`` or ``--no-resolve-results``). JSON batch summaries include
``createdRecordIds``, ``enrolledSubjectKeys``, and sanitized ``recordErrors``, while all
validation warnings and job error diagnostics are emitted to ``stderr`` with consistent PHI
redaction.

``records create`` and ``records update`` accept all 14 iMednet ``POST /records`` write
attributes via inline flags (``--form-key`` / ``--form-id``, ``--site-name`` / ``--site-id``,
``--subject-key`` / ``--subject-id`` / ``--subject-oid``, ``--interval-name`` /
``--interval-id``, ``--visit-id``, ``--record-id`` / ``--record-oid``, ``--record-status``,
and ``--reason-for-change``) alongside repeatable ``-d`` / ``--data KEY=VALUE`` clinical
variable assignments or ``--file`` / ``--json`` payloads.

Passing ``--schema`` (``api``, canonical ``DataDictionary`` JSON, CDISC ODM XML, REDCap
CSV, or a 4-file CSV directory/ZIP) preserves string values on ``text``, ``string``, and
``memo`` Variables for both CSV cells and ``-d KEY=VALUE`` overrides, while double-quoted
``-d 'KEY="90210"'`` values always remain strings even without ``--schema``. Offline
``--dry-run`` runs with an offline ``--schema`` perform local validation only without
issuing HTTP requests, whereas ``--dry-run`` without ``--schema`` loads the live Study
``DataDictionary`` to validate Form and Variable keys before reporting results.

Legacy ``records list -o/--output`` accepts ``json``, ``csv``, or an explicit ``.json`` /
``.csv`` destination path (preserving ``./records.json`` and ``./records.csv`` for
``-o json`` and ``-o csv``), flattens ``recordData`` variables, masks ``Subject`` PHI to
``***MASKED***`` by default (``--mask-phi``; opt out with ``--no-mask-phi``), and emits a
``stderr`` deprecation warning (prefer ``--format json`` for stdout or ``imednet export``
for file exports); combining ``-o/--output`` with ``--format json`` is an error. Existing ``export``
commands (which also accept ``--no-interactive`` to suppress live spinners) and ``datadict`` JSON/schema/diff outputs
(see :doc:`/how-to/data_dictionary`) retain their own contracts. This is not a global JSON wrapper for arbitrary third-party plugins.
See :doc:`/adr/0007-cli-framework-and-output-contracts` for the framework decision,
error/partial-output policy and compatibility inventory.

Path segment validation and exit codes
--------------------------------------

Every Study- or resource-scoped CLI command (decorated with ``@with_sdk``, calling
``validate_cli_path_segment``, or dispatched through ``imednet workflows`` subcommands
such as ``extract-records`` and ``uat run``) validates dynamic URL segments
(``study_key``, ``batch_id``, and ``item_id`` across ``Study``, ``Subject``, ``Site``,
``Form``, ``Record``, ``Visit``, ``Interval``, ``Variable``, ``Query``,
``Data Dictionary``, and ``Job`` targets) with
:func:`~imednet.utils.validate_path_segment` and :func:`~imednet.utils.build_safe_path`
before issuing HTTP requests.

When an argument contains path traversal sequences (``..``, ``%2e%2e``), path
separators (``/`` or ``\``), query/fragment delimiters (``?`` or ``#``), or control
characters, :class:`~imednet.errors.PathTraversalValidationError` is caught at the CLI
boundary: a redacted diagnostic is written to ``stderr``, ``stdout`` remains empty (no
partial JSON envelope or table rows), and the process exits with status code ``1``:

.. testcode::

   import contextlib
   import io
   from imednet.cli import app

   for bad_argv in (
       ["records", "list", "../secret", "--simulation", "--format", "json"],
       ["workflows", "extract-records", "../secret", "--simulation", "--format", "json"],
   ):
       out_buf = io.StringIO()
       err_buf = io.StringIO()
       exit_code: int | str | None = None
       with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
           try:
               app(bad_argv)
           except SystemExit as cli_exit:
               exit_code = cli_exit.code
       assert exit_code == 1
       assert out_buf.getvalue() == ""
       assert "Error:" in err_buf.getvalue()

Data Dictionary commands
------------------------

The ``imednet datadict`` subcommands convert Study metadata across 4-file CSV exports,
CDISC ODM 1.3 XML, REDCap CSV files, and the EDC REST API, validate offline sources
(``.json``, ``.xml``, REDCap ``.csv``, ``.zip``, or 4-file CSV directories), export the
JSON Schema or CDISC ODM XML, and compute structural revision diffs across formats (see
:doc:`/how-to/data_dictionary` for Python equivalents and Record validation):

.. code-block:: bash

   imednet datadict from-csv ./datadict_export.zip --study-key STUDY -o study_dd.json --strict --no-raw-xml
   imednet datadict from-odm ./study_odm.xml --study-key STUDY -o study_dd.json --strict
   imednet datadict to-odm study_dd.json -o study_odm.xml --file-oid ODM.STUDY.001
   imednet datadict from-redcap ./redcap_dictionary.csv --study-key STUDY -o study_dd.json
   imednet datadict from-api --study-key STUDY -o api_dd.json --no-raw-xml
   imednet datadict from-api STUDY --simulation -o sim_dd.json
   imednet datadict schema -o data-dictionary.schema.json
   imednet datadict validate study_dd.json --schema data-dictionary.schema.json
   imednet datadict diff baseline_dd.json study_dd.json --format md

Terminal capabilities and non-interactive mode
----------------------------------------------

Multi-item ``list`` commands open an interactive keyboard grid when both ``stdin``
and ``stdout`` are connected to a capable TTY, while single-job commands
(``imednet jobs status`` and ``imednet jobs wait``) always print a static summary
table to ``stdout`` and exit immediately.

Pass ``--no-interactive`` (at the root command or on ``imednet tui``, read, write, export,
and workflow subcommands) or set ``IMEDNET_NON_INTERACTIVE=1`` to disable full-screen ``curses`` grids,
live ``stderr`` spinners, and interactive ``stdin`` prompts. Passing
``imednet tui --no-interactive`` (or invoking ``imednet tui`` while
``IMEDNET_NON_INTERACTIVE`` is enabled) exits immediately with status code ``1``, even
when ``--force`` is supplied. Set ``NO_COLOR=1`` (or any non-empty value) or
``TERM=dumb`` to suppress ANSI color escape sequences across tables and diagnostics
while preserving ``--high-contrast`` palettes when color output is permitted.
Interactive workflow wizards reject piped or non-TTY ``stdin`` streams immediately with
exit code ``1``.

Server-side filters, sorting, and bounded fetches
-------------------------------------------------

Eleven filter-capable ``list`` commands (``studies``, ``sites``, ``forms``,
``intervals``, ``queries``, ``record-revisions``, ``variables``, ``visits``,
``records``, ``subjects``, and ``codings``) accept repeatable ``-f`` / ``--filter``
arguments using ``=`` or the standard iMednet comparison operators (``<``, ``<=``,
``>``, ``>=``, ``==``, ``!=``) with exclusive ``;`` (AND) or ``,`` (OR) connectors.
Filter attribute names (in ``snake_case`` or ``camelCase``) and scalar values are
validated locally against each endpoint's documented filter allowlist and resource
model before sending HTTP requests: string identifiers preserve leading zeros,
double-quoted strings (including empty ``""``), and non-ASCII text (such as
``subject_key=001``, ``code=0042``, ``reason==""``, or ``value=²``), while integer
and boolean attributes reject invalid values on ``stderr`` with exit code ``1``. Commands that take a positional
``study_key`` reject redundant ``study_key`` / ``studyKey`` attributes in
``--filter`` before issuing requests, whereas ``imednet studies list`` accepts them.
``records list`` and ``workflows extract-records`` additionally expose
``--record-data-filter`` (supporting ``=~`` regular-expression matching in addition to the
six standard operators, plus the literal ``none`` bypass) to filter Form Variable values on
the server. All twelve ``list`` commands—including ``users list``—accept ``--sort``,
``--limit``, ``--all``, and ``--mask-phi`` / ``--no-mask-phi`` (enabled by default).

.. code-block:: bash

   imednet records list STUDY --filter "formKey==F_DM;recordId>=600" \
       --record-data-filter "V_GENDER==Female;V_AGE>=18" --sort dateCreated,desc --limit 50
   imednet queries list STUDY --filter "type==record,type==question" --sort annotationId,desc
   imednet users list STUDY --include-inactive --sort login,asc --limit 25

Interactive TTY table sessions fetch one bounded page of 100 items by default and
display a truncation notice when additional Study items exist; press ``a`` inside
``InteractiveDataGrid`` or pass ``--limit N`` (upstream ``size`` is automatically
capped at 500 per page) or ``--all`` to retrieve larger batches. Non-interactive runs (``--no-interactive``,
``IMEDNET_NON_INTERACTIVE=1``, or piped ``stdout``), headless ``--format json``, and
file exports (``--output json|csv``) continue to fetch all matching pages unless
``--limit`` is explicitly specified.

Export PHI masking, SDTM, and quality-gate controls
---------------------------------------------------

Every ``imednet export`` subcommand (``csv``, ``parquet``, ``excel``, ``json``,
``duckdb``, ``sql``, ``mongodb``, ``neo4j``, and ``snowflake``) masks sensitive
``Subject`` identifiers and committed ``StudyConfiguration`` ``phiFields`` to
``***MASKED***`` by default (``--mask-phi``) before building ``USUBJID`` or
domain outputs, even when ``--use-labels`` or ``--hierarchical`` is active.
Authorized compliance workflows operating inside a restricted enclave can opt
out explicitly with ``--no-mask-phi``.

Exports also support native CDISC SDTM transformation (``--as-sdtm`` and
``--sdtm-domain``), batch-level CDISC standards readiness gating via
``StandardsReadinessValidator`` (``--standards-profile`` and
``--min-standards-score``), raw ``Variable`` casing alignment
(``--naming-convention snake_case|camelCase|sdtm``), and opt-in pre-write
``Record`` schema readiness filtering (disabled by default across all nine
subcommands, including SQLite per-``Form``, ``--single-table``, and
``--long-format`` SQL exports; enable with ``--quality-gate`` and optional
``--min-readiness-score``):

.. code-block:: bash

   imednet export csv STUDY ./ae_sdtm.csv --sdtm-domain AE --standards-profile drug \
       --min-standards-score 85 --simulation
   imednet workflows validate-standards STUDY --standards-profile drug --simulation
   imednet export parquet STUDY ./aligned_study.parquet --naming-convention snake_case
   imednet export json STUDY ./study_tree.json --hierarchical --use-labels
   IMEDNET_NEO4J_PASSWORD="$NEO4J_PASSWORD" imednet export neo4j STUDY bolt://localhost:7687 neo4j \
       --quality-gate --min-readiness-score 90 --standards-profile general
   imednet export parquet STUDY /secure/enclave/raw_study.parquet --no-mask-phi

.. note::

   Use ``--profile`` to select a named configuration profile from
   ``~/.imednet/config.toml`` and ``--standards-profile`` to select a CDISC
   standards profile.
