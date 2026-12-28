.. meta::
   :description: Export, check and update iMednet clinical Study data from a terminal or Python. Unofficial toolkit with guides for exports, Subjects, Queries, Veeva Vault and Airflow.

Work with your iMednet data
===========================

.. container:: landing-hero

   .. container:: landing-hero-summary

      Export, check and update clinical Study data from a terminal or from Python. You can try
      it with made-up data, without an iMednet account.

      :doc:`Start the Quick Start → <tutorials/quick_start>`

      :doc:`See all install options <how-to/install>`

   .. container:: landing-hero-install

      .. raw:: html

         <div class="landing-hero-install-header">
            <span class="landing-hero-install-label">Install from PyPI</span>
            <button type="button" class="hero-copy-btn" data-copy-target="landing-hero-install-code" aria-label="Copy pip install commands">Copy</button>
         </div>
         <pre id="landing-hero-install-code" class="landing-hero-install-pre"><code class="language-bash">pip install "imednet[cli]&gt;=2"
         imednet studies list --simulation</code></pre>
         <span class="hero-copy-status" role="status" aria-live="polite" aria-atomic="true"></span>

This is an unofficial toolkit. It is not made or supported by the company behind iMednet.

What do you want to do?
-----------------------

Some of these need the :ref:`source install <install-from-source>`. Each page tells you when.

.. container:: role-cards-grid

   .. container:: role-card

      .. rubric:: :doc:`Save Records to a file <guides/get_data>`
         :class: role-card-title

      CSV, Excel, Parquet, CDISC ODM and more.

   .. container:: role-card

      .. rubric:: :doc:`Look around a Study <how-to/cli>`
         :class: role-card-title

      Browse Studies, Subjects and Records in a terminal.

   .. container:: role-card

      .. rubric:: :doc:`Register Subjects <how-to/register_subjects>`
         :class: role-card-title

      Add one Subject, or a whole list.

   .. container:: role-card

      .. rubric:: :doc:`Submit Records in bulk <how-to/workflows/bulk_submission>`
         :class: role-card-title

      Upload Records and see which ones failed.

   .. container:: role-card

      .. rubric:: :doc:`Follow up Queries <how-to/workflows/query_management>`
         :class: role-card-title

      See what is open, by Site or Subject.

   .. container:: role-card

      .. rubric:: :doc:`Check a Study's setup <how-to/data_dictionary>`
         :class: role-card-title

      Compare Forms and Variables between versions.

   .. container:: role-card

      .. rubric:: :doc:`Review the audit trail <how-to/audit_compliance>`
         :class: role-card-title

      See who changed a Record, when and why.

   .. container:: role-card

      .. rubric:: :doc:`Sync to Veeva Vault <how-to/veeva_vault>`
         :class: role-card-title

      Send Subjects and Visits to Vault Clinical Operations.

   .. container:: role-card

      .. rubric:: :doc:`Load a database <how-to/export_destinations>`
         :class: role-card-title

      DuckDB, SQL, Snowflake, MongoDB and Neo4j.

   .. container:: role-card

      .. rubric:: :doc:`Run on a schedule <how-to/airflow>`
         :class: role-card-title

      Automate exports with Apache Airflow.

   .. container:: role-card

      .. rubric:: :doc:`Write your own code <guides/python>`
         :class: role-card-title

      Use typed Python classes, sync or async.

   .. container:: role-card

      .. rubric:: :doc:`Fix a problem <how-to/troubleshooting>`
         :class: role-card-title

      What an error means and what to do.

.. _interactive-showcase:

See example data and code
-------------------------

Pick a role to see code next to the made-up data it returns. Nothing here connects to iMednet.

.. raw:: html

   <div id="interactive-showcase-root" class="interactive-showcase-container">
      <div class="showcase-header">
         <div class="showcase-header-content">
            <div class="showcase-header-text">
               <h3>Simulation Scenario Explorer</h3>
               <p>Inspect verified Python SDK, CLI, and REST snippets alongside instant simulation previews for Study, Form, Variable, Record, and Query resources.</p>
            </div>
            <div class="showcase-client-badge">
               <span>Instant Simulation Preview (Offline Fixtures)</span>
            </div>
         </div>
         <div class="showcase-persona-tabs" role="tablist" aria-label="Live Explorer Persona Selection">
            <button type="button" class="showcase-persona-tab active" id="tab-integration" role="tab" aria-selected="true" tabindex="0" aria-controls="panel-integration" data-target="panel-integration">
               Integration Engineer
            </button>
            <button type="button" class="showcase-persona-tab" id="tab-datamanager" role="tab" aria-selected="false" tabindex="-1" aria-controls="panel-datamanager" data-target="panel-datamanager">
               Clinical Data Manager
            </button>
            <button type="button" class="showcase-persona-tab" id="tab-auditor" role="tab" aria-selected="false" tabindex="-1" aria-controls="panel-auditor" data-target="panel-auditor">
               Regulatory Compliance Auditor
            </button>
         </div>
      </div>

      <!-- Panel 1: Integration Engineer -->
      <div id="panel-integration" class="showcase-panel active" role="tabpanel" tabindex="0" aria-labelledby="tab-integration">
         <div class="explorer-toolbar">
            <div class="explorer-controls-left">
               <div class="mode-segmented-toggle" role="group" aria-label="Snippet Format">
                  <button type="button" id="ie-mode-sdk" class="mode-pill-btn active" aria-pressed="true">Python SDK</button>
                  <button type="button" id="ie-mode-rest" class="mode-pill-btn" aria-pressed="false">REST Request</button>
               </div>
               <div class="explorer-control-group">
                  <label for="ie-dataset-select" class="explorer-control-label">Study Scenario:</label>
                  <select id="ie-dataset-select" class="explorer-select" aria-label="Study Scenario: Select simulation preview scenario">
                     <option value="records">Study Records (Vital Signs — F_VS)</option>
                     <option value="studies">Clinical Studies Catalog</option>
                     <option value="forms">Study Form Schemas</option>
                     <option value="variables">Study Variables Catalog</option>
                     <option value="queries">Open Study Queries</option>
                  </select>
               </div>
            </div>
         </div>

         <div class="explorer-editor-box">
            <div class="explorer-editor-header">
               <span>Read-Only Scenario Snippet (STUDY)</span>
               <button type="button" id="ie-snippet-copy-btn" class="explorer-snippet-copy-btn" aria-label="Copy Code — Copy scenario snippet">Copy Code</button>
            </div>
            <pre id="ie-code-viewer" class="explorer-code-pre"><code id="ie-code-display" class="language-python"></code></pre>
         </div>

         <div class="explorer-metric-bar">
            <div id="ie-metric-badge" class="explorer-metric-badge" role="status" aria-live="polite" aria-atomic="true">
               Simulation Preview (Deterministic Fixture) — STUDY Records (4 items)
            </div>
            <div class="explorer-output-tabs" role="tablist" aria-label="Output View">
               <button type="button" id="ie-tab-table" class="explorer-output-tab active" role="tab" aria-selected="true" tabindex="0" aria-controls="ie-view-table">
                  Tabular View (DataFrame)
               </button>
               <button type="button" id="ie-tab-json" class="explorer-output-tab" role="tab" aria-selected="false" tabindex="-1" aria-controls="ie-view-json">
                  Raw JSON Payload
               </button>
            </div>
         </div>

         <div id="ie-view-table" class="explorer-output-view" role="tabpanel" tabindex="0" aria-labelledby="ie-tab-table"></div>

         <div id="ie-view-json" class="explorer-output-view explorer-json-wrapper" role="tabpanel" tabindex="0" aria-labelledby="ie-tab-json" hidden>
            <button type="button" id="ie-copy-btn" class="explorer-copy-btn" aria-label="Copy JSON payload">Copy JSON</button>
            <pre id="ie-json-pre" class="explorer-json-pre"><code class="language-json"></code></pre>
         </div>

         <div class="quick-start-callout">
            <p>Want to edit and execute custom Python <code>ImednetSDK</code> calls interactively in your browser?</p>
            <a href="tutorials/python_quick_start.html">Run Python in your browser &rarr;</a>
         </div>
      </div>

      <!-- Panel 2: Clinical Data Manager -->
      <div id="panel-datamanager" class="showcase-panel" role="tabpanel" tabindex="0" aria-labelledby="tab-datamanager" hidden>
         <div class="explorer-toolbar">
            <div class="explorer-controls-left">
               <div class="mode-segmented-toggle" role="group" aria-label="Clinical Data Manager Snippet Format">
                  <button type="button" id="cdm-mode-sdk" class="mode-pill-btn active" aria-pressed="true">Python SDK</button>
                  <button type="button" id="cdm-mode-cli" class="mode-pill-btn" aria-pressed="false">CLI Command</button>
               </div>
               <div class="explorer-control-group">
                  <label for="cdm-form-select" class="explorer-control-label">Study Form:</label>
                  <select id="cdm-form-select" class="explorer-select" aria-label="Study Form: Select study form schema to inspect">
                     <option value="VS">F_VS — Vital Signs (Blood pressure, pulse, weight, temperature)</option>
                     <option value="DM">F_DM — Demographics (Age, sex, race, treatment arm)</option>
                     <option value="AE">F_AE — Safety Observations (Term, severity, causality)</option>
                     <option value="LB">F_LB — Laboratory Findings (Analytes, units, ranges)</option>
                  </select>
               </div>
            </div>
         </div>

         <div class="explorer-editor-box">
            <div class="explorer-editor-header">
               <span id="cdm-snippet-title">Read-Only Scenario Snippet (STUDY / F_VS)</span>
               <button type="button" id="cdm-snippet-copy-btn" class="explorer-snippet-copy-btn" aria-label="Copy Code — Copy Data Dictionary scenario snippet">Copy Code</button>
            </div>
            <pre id="cdm-code-viewer" class="explorer-code-pre"><code id="cdm-code-display" class="language-python"></code></pre>
         </div>

         <div class="explorer-metric-bar">
            <div id="cdm-metric-badge" class="explorer-metric-badge" role="status" aria-live="polite" aria-atomic="true">
               Simulation Preview (Deterministic Fixture) — Form Schema Valid (CDISC ODM Compliant, 0 Errors)
            </div>
            <div class="explorer-output-tabs" role="tablist" aria-label="Form Schema View">
               <button type="button" id="cdm-tab-crf" class="explorer-output-tab active" role="tab" aria-selected="true" tabindex="0" aria-controls="cdm-view-crf">
                  Form Variables
               </button>
               <button type="button" id="cdm-tab-json" class="explorer-output-tab" role="tab" aria-selected="false" tabindex="-1" aria-controls="cdm-view-json">
                  Form Schema JSON
               </button>
            </div>
         </div>

         <div id="cdm-view-crf" class="explorer-output-view" role="tabpanel" tabindex="0" aria-labelledby="cdm-tab-crf"></div>

         <div id="cdm-view-json" class="explorer-output-view explorer-json-wrapper" role="tabpanel" tabindex="0" aria-labelledby="cdm-tab-json" hidden>
            <button type="button" id="cdm-copy-btn" class="explorer-copy-btn" aria-label="Copy JSON — Copy schema JSON">Copy JSON</button>
            <pre id="cdm-json-pre" class="explorer-json-pre"><code class="language-json"></code></pre>
         </div>

         <div class="quick-start-callout">
            <p>Compile, convert, diff, and validate canonical Study Data Dictionary schemas with <code>imednet datadict</code> (<code>from-csv</code>, <code>from-odm</code>, <code>to-odm</code>, <code>from-redcap</code>, <code>from-api</code>, <code>validate</code>, <code>diff</code>, <code>schema</code>):</p>
            <div class="quick-start-callout-links">
               <a href="how-to/data_dictionary.html">Data Dictionary Guide &rarr;</a>
               <a href="how-to/workflows/uat_workflow.html">UAT Workflow &rarr;</a>
               <a href="how-to/register_subjects.html">Subject Registration &rarr;</a>
               <a href="how-to/workflows/bulk_submission.html">Bulk Record Creation &rarr;</a>
               <a href="how-to/workflows/query_management.html">Query Management &rarr;</a>
               <a href="how-to/workflows/triage_store.html">Triage Queue &rarr;</a>
            </div>
         </div>
      </div>

      <!-- Panel 3: Regulatory Compliance Auditor -->
      <div id="panel-auditor" class="showcase-panel" role="tabpanel" tabindex="0" aria-labelledby="tab-auditor" hidden>
         <div class="explorer-toolbar">
            <div class="explorer-controls-left">
               <div class="mode-segmented-toggle" role="group" aria-label="Auditor Snippet Format">
                  <button type="button" id="aud-mode-sdk" class="mode-pill-btn active" aria-pressed="true">Python SDK</button>
                  <button type="button" id="aud-mode-cli" class="mode-pill-btn" aria-pressed="false">CLI Command</button>
               </div>
               <div class="explorer-control-group">
                  <label for="aud-scenario-select" class="explorer-control-label">Audit Scope:</label>
                  <select id="aud-scenario-select" class="explorer-select" aria-label="Audit Scope: Select audit scope">
                     <option value="part11">21 CFR Part 11 Electronic Signature &amp; Audit Trail</option>
                     <option value="vpat">WCAG 2.1 AA Accessibility Conformance Verification</option>
                  </select>
               </div>
            </div>
         </div>

         <div class="explorer-editor-box">
            <div class="explorer-editor-header">
               <span id="aud-snippet-title">Read-Only Scenario Snippet (STUDY / REC-601)</span>
               <button type="button" id="aud-snippet-copy-btn" class="explorer-snippet-copy-btn" aria-label="Copy Code — Copy compliance audit scenario snippet">Copy Code</button>
            </div>
            <pre id="aud-code-viewer" class="explorer-code-pre"><code id="aud-code-display" class="language-python"></code></pre>
         </div>

         <div class="explorer-metric-bar">
            <div id="aud-metric-badge" class="explorer-metric-badge" role="status" aria-live="polite" aria-atomic="true">
               Simulation Preview (Deterministic Fixture) — 21 CFR Part 11 Electronic Signature &amp; VPAT Verified
            </div>
            <div class="explorer-output-tabs" role="tablist" aria-label="Auditor View">
               <button type="button" id="aud-tab-table" class="explorer-output-tab active" role="tab" aria-selected="true" tabindex="0" aria-controls="aud-view-table">
                  Audit Trail Records
               </button>
               <button type="button" id="aud-tab-json" class="explorer-output-tab" role="tab" aria-selected="false" tabindex="-1" aria-controls="aud-view-json">
                  Signed Audit JSON
               </button>
            </div>
         </div>

         <div id="aud-view-table" class="explorer-output-view" role="tabpanel" tabindex="0" aria-labelledby="aud-tab-table"></div>

         <div id="aud-view-json" class="explorer-output-view explorer-json-wrapper" role="tabpanel" tabindex="0" aria-labelledby="aud-tab-json" hidden>
            <button type="button" id="aud-copy-btn" class="explorer-copy-btn" aria-label="Copy JSON — Copy audit JSON">Copy JSON</button>
            <pre id="aud-json-pre" class="explorer-json-pre"><code class="language-json"></code></pre>
         </div>

         <div class="quick-start-callout">
            <p>Verify 21 CFR Part 11 RecordRevision chains, DuckDB lineage, PHI Variable masking, governance provenance, and VPAT disclosures:</p>
            <div class="quick-start-callout-links">
               <a href="how-to/audit_compliance.html">Audit &amp; Compliance Guide &rarr;</a>
               <a href="how-to/duckdb_integration.html">DuckDB Lineage &rarr;</a>
               <a href="how-to/export_destinations.html">PHI Masking &amp; Exports &rarr;</a>
               <a href="reference/governance.html">Governance Provenance &rarr;</a>
               <a href="reference/VPAT.html">Read VPAT Statement &rarr;</a>
            </div>
         </div>
      </div>
   </div>

.. toctree::
   :hidden:
   :caption: Get started

   how-to/install
   tutorials/quick_start
   tutorials/python_quick_start
   how-to/cli
   how-to/terminal_app
   tutorials/examples/index
   how-to/troubleshooting

.. toctree::
   :hidden:
   :caption: Guides

   guides/get_data
   guides/submit_data
   guides/check_data
   guides/connect
   guides/python

.. toctree::
   :hidden:
   :caption: Reference

   reference/glossary
   reference/cli_reference
   reference/cli_behavior
   reference/export_behavior
   reference/configuration
   reference/rest_api_reference
   reference/python_api
   reference/compatibility
   how-to/upgrading_to_v2
   reference/changelogs/index
   reference/governance
   reference/VPAT

.. toctree::
   :hidden:
   :caption: More

   explanation/index
   reference/contributing
