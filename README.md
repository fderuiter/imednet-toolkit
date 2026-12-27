<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/hero-banner.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/hero-banner.svg">
  <img alt="imednet-toolkit banner showing clinical EDC data flowing through typed sync and async Python SDKs to warehouse sinks, audit trails, and CLI/TUI tools" src="docs/assets/hero-banner.svg" width="960">
</picture>

<h1>imednet-toolkit</h1>

<p>Unofficial Python SDK, CLI, clinical workflows, warehouse sinks, TUI, and Airflow provider for the iMednet EDC API.</p>

<p>
  <a href="https://pypi.org/project/imednet/"><img alt="PyPI version" src="https://img.shields.io/pypi/v/imednet.svg"></a>
  <a href="https://pypi.org/project/imednet/"><img alt="Supported Python versions" src="https://img.shields.io/pypi/pyversions/imednet.svg"></a>
  <a href="https://github.com/fderuiter/imednet-toolkit/blob/main/LICENSE"><img alt="MIT License" src="https://img.shields.io/pypi/l/imednet.svg"></a>
  <a href="https://github.com/fderuiter/imednet-toolkit/actions/workflows/main-assurance.yml"><img alt="CI Pipeline status" src="https://img.shields.io/github/actions/workflow/status/fderuiter/imednet-toolkit/main-assurance.yml?branch=main&event=push"></a>
</p>

<p>
  <a href="#capabilities">Capabilities</a> ·
  <a href="#quick-start">Quick Start</a> ·
  <a href="#clinical-workflows">Clinical Workflows</a> ·
  <a href="#interactive-explorer">Interactive Explorer</a> ·
  <a href="#architecture">Architecture</a> ·
  <a href="#documentation">Docs</a> ·
  <a href="#governance-and-contributing">Contributing</a>
</p>

</div>

Skip raw iMednet REST API boilerplate such as manual auth headers, pagination loops, retry backoff, and untyped JSON dictionaries. `imednet-toolkit` provides typed sync and async Pydantic v2 models, automatic pagination, retry pacing, circuit breakers, zero-credential offline simulation (`simulation_mode=True`), and regulatory CDISC exports out of the box.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/tui-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/tui-light.svg">
  <img alt="ImednetTuiApp terminal interface running in simulation mode showing studies, sites, subjects, and background jobs" src="docs/assets/tui-light.svg" width="100%">
</picture>

<p align="center"><em>Textual Terminal UI running offline via <code>imednet tui --simulation</code>.</em></p>

## Capabilities

<table>
  <tr>
    <td width="50%" valign="top">
      <h3>Typed Sync &amp; Async SDK</h3>
      <p>
        <code>ImednetSDK</code> and <code>AsyncImednetSDK</code> wrap every iMednet REST resource with Pydantic v2 models, automatic pagination, circuit breakers, and retry pacing. Pass <code>simulation_mode=True</code> to develop and test offline against deterministic fixtures with zero credentials.
      </p>
    </td>
    <td width="50%" valign="top">
      <h3>Regulatory &amp; Clinical Exports</h3>
      <p>
        Export study metadata and subject data to CDISC ODM 1.3.2, SDTM domains, and Dataset-JSON 1.1.0. Built-in 21 CFR Part 11 record-revision audit trails, electronic signature verification, and <code>SensitivityRegistry</code> PHI masking protect sensitive clinical fields.
      </p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>Warehouse Sinks &amp; Orchestration</h3>
      <p>
        Load incremental study extracts into DuckDB lakehouse tables, MongoDB, Neo4j, Snowflake, and Arrow/Parquet files via <code>imednet-plugins-sinks</code>. Schedule clinical pipelines in Apache Airflow 3 with <code>apache-airflow-providers-imednet</code> hooks, operators, and sensors.
      </p>
    </td>
    <td width="50%" valign="top">
      <h3>CLI, TUI &amp; Data Dictionary</h3>
      <p>
        Compile, convert, diff, and validate study schemas with <code>imednet datadict</code> (<code>from-csv</code>, <code>from-odm</code>, <code>to-odm</code>, <code>from-redcap</code>, <code>from-api</code>, <code>validate</code>, <code>diff</code>, <code>schema</code>; see the <a href="https://fderuiter.github.io/imednet-toolkit/how-to/data_dictionary.html">Data Dictionary Guide</a>), execute operational pipelines with <code>imednet workflows</code>, and inspect studies, subjects, and batch jobs interactively in the terminal with <code>ImednetTuiApp</code>.
      </p>
    </td>
  </tr>
</table>

## Quick Start

Install the core SDK from PyPI:

```bash
pip install imednet
```

Run an offline clinical data query immediately using `simulation_mode=True` (no API keys required):

```python
from imednet import ImednetSDK

with ImednetSDK(simulation_mode=True) as sdk:
    studies = list(sdk.studies.list())
    study = studies[0]
    subjects = list(sdk.subjects.list(study.study_key))
    records = list(sdk.records.list(study.study_key))
    print(f"{study.study_key}: {len(subjects)} subjects, {len(records)} records")
```

Expected output:

```text
DEMO-STUDY: 1 subjects, 3 records
```

<details>
<summary>Optional extras and companion PyPI packages</summary>

> [!WARNING]
> Temporary PyPI availability note: While initial PyPI Pending Trusted Publisher onboarding completes for `imednet-workflows`, `imednet-plugins-sinks`, `imednet-tui`, and `apache-airflow-providers-imednet`, unpinned `pip install "imednet[export]"`, `"imednet[mongodb]"`, `"imednet[neo4j]"`, `"imednet[snowflake]"`, or `"imednet[tui]"` commands can backtrack to `imednet` `0.5.0`. Until all five packages reach PyPI parity, install unpublished companions and companion-backed extras from a source checkout:
>
> ```bash
> git clone https://github.com/fderuiter/imednet-toolkit.git
> cd imednet-toolkit
> pip install -e ./packages/core -e ./packages/plugins-workflows -e ./packages/plugins-sinks -e ./packages/providers-airflow -e ./packages/plugins-tui
> ```

Install optional core extras for CLI tooling, credential storage, local analytics, or warehouse exports:

```bash
pip install "imednet[cli]"
pip install "imednet[keyring]"
pip install "imednet[crypto]"
pip install "imednet[duckdb]"
pip install "imednet[export]"
pip install "imednet[mongodb]"
pip install "imednet[neo4j]"
pip install "imednet[snowflake]"
```

Install companion workspace distributions directly from PyPI:

```bash
pip install imednet-workflows
pip install imednet-plugins-sinks
pip install apache-airflow-providers-imednet
```

</details>

### Source Checkouts (Pre-Release Extras & Contributor Setup)

<details>
<summary>Install <code>imednet-tui</code> / <code>imednet[tui]</code> from a source checkout</summary>

```bash
git clone https://github.com/fderuiter/imednet-toolkit.git
cd imednet-toolkit
pip install -e ./packages/plugins-tui -e "./packages/core[tui]"
```

Or install all locked workspace packages and extras with `uv` and launch the TUI in offline simulation mode:

```bash
uv sync --locked --all-packages --all-extras
uv run imednet tui --simulation
```

</details>

<details>
<summary>Install <code>imednet[keyring]</code> or <code>imednet[crypto]</code> from a source checkout</summary>

```bash
git clone https://github.com/fderuiter/imednet-toolkit.git
cd imednet-toolkit
pip install -e "./packages/core[keyring]"   # OS keyring credential storage
pip install -e "./packages/core[crypto]"    # Encrypted local vault credential storage
```

</details>

<details>
<summary>Bootstrap the full 5-package contributor workspace</summary>

Run the interactive environment wizard to verify Python 3.12-3.14 (`>=3.12,<3.15`), configure UTF-8 encoding, sync all five workspace packages, and self-test the CLI:

```bash
bash scripts/wizards/setup-imednet-env.sh
```

Or synchronize the locked workspace manually with `uv`:

```bash
uv sync --locked --all-packages --all-extras
```

</details>

> [!NOTE]
> Published packages and local workspace checkouts support **Python 3.12, 3.13, and 3.14** (`>=3.12,<3.15`). Python 3.11 support has been dropped as a breaking change; recreate Python 3.11 or older virtual environments before upgrading.

## Clinical Workflows

The examples below run completely offline against deterministic simulation fixtures (no API keys required). Install optional extras before running them: `pip install "imednet[export]"` (or `pandas` for DataFrame extraction only) and `pip install "imednet[cli]"` for CLI commands.

### Flattened, PHI-Masked DataFrames

Query study records directly into a flattened `pandas.DataFrame` with `SensitivityRegistry` PHI masking enabled (`requires pandas` or `imednet[export]`):

```python
from imednet import ImednetSDK

with ImednetSDK(simulation_mode=True) as sdk:
    df = sdk.records.to_dataframe("DEMO-STUDY", flatten=True, mask_phi=True)
    print(df[["subject_key", "form_key", "record_status"]])
```

### CDISC ODM 1.3.2 & Dataset-JSON v1.1 Exports

Export a full study snapshot to CDISC ODM 1.3.2 XML and per-form CDISC Dataset-JSON v1.1 files (`requires imednet[export]`):

```python
from pathlib import Path
from imednet import ImednetSDK
from imednet.integrations.export import export_to_dataset_json, export_to_odm

with ImednetSDK(simulation_mode=True) as sdk:
    export_to_odm(sdk, "DEMO-STUDY", Path("demo_study_odm.xml"))
    export_to_dataset_json(sdk, "DEMO-STUDY", Path("dataset_json"))
```

### Offline CLI Exploration & Profiles

Configure a named profile in `~/.imednet/config.toml`, set an active study, and explore simulated studies, subjects, and records from the terminal (or launch `imednet tui` against the same profile):

```bash
imednet profile add demo --simulation-mode --study-key DEMO-STUDY --use
imednet studies use DEMO-STUDY
imednet --no-interactive studies list
imednet --no-interactive subjects list
imednet --no-interactive records list
imednet tui --profile demo
```

For live environments, install an optional credential backend (`pip install "imednet[keyring]"` for the OS keyring or `pip install "imednet[crypto]"` for an encrypted local vault) before storing credentials with `imednet auth`:

```bash
pip install "imednet[keyring]"  # or: pip install "imednet[crypto]"
imednet auth login
imednet auth status
```

## Interactive Explorer

Explore live offline fixtures in the browser with the [Simulation Scenario Explorer](https://fderuiter.github.io/imednet-toolkit/#interactive-showcase), or jump directly to a role view: [Integration Engineer Scenario Explorer](https://fderuiter.github.io/imednet-toolkit/#panel-integration), [Clinical Data Manager Schema Explorer](https://fderuiter.github.io/imednet-toolkit/#panel-datamanager), or [Regulatory Compliance Auditor Explorer](https://fderuiter.github.io/imednet-toolkit/#panel-auditor). You can also run editable Python cells in the browser with [Live Pyodide Quick Start](https://fderuiter.github.io/imednet-toolkit/tutorials/quick_start.html).

<div align="center">
<a href="https://fderuiter.github.io/imednet-toolkit/#interactive-showcase">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/explorer-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/explorer-light.png">
  <img alt="Simulation Scenario Explorer displaying a typed ImednetSDK vital signs query and deterministic offline fixture DataFrame preview" src="docs/assets/explorer-light.png" width="560">
</picture>
</a>
</div>

## Architecture

The monorepo ships five independently versioned distributions coordinated through the stable `imednet.spi` boundary in `packages/core`:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/architecture.svg">
  <img alt="imednet-toolkit monorepo architecture showing imednet core and imednet.spi powering imednet-workflows, imednet-plugins-sinks, imednet-tui, and apache-airflow-providers-imednet" src="docs/assets/architecture.svg" width="960">
</picture>

> [!NOTE]
> `imednet-tui` and the `imednet[tui]` extra are pre-release and not yet published on PyPI. Install them from a repository source checkout until an `imednet-tui-v*` release tag is cut.

## Documentation

Documentation follows the Diátaxis framework and is published at [fderuiter.github.io/imednet-toolkit](https://fderuiter.github.io/imednet-toolkit/):

| Quadrant | Purpose | Key Guides |
| --- | --- | --- |
| **Tutorials** | Learning-oriented walkthroughs with live Pyodide cells | [Quick Start](https://fderuiter.github.io/imednet-toolkit/tutorials/quick_start.html), [Async Quick Start](https://fderuiter.github.io/imednet-toolkit/tutorials/async_quick_start.html), [Examples](https://fderuiter.github.io/imednet-toolkit/tutorials/examples/index.html) |
| **How-To Guides** | Task-oriented clinical and operational recipes | [Data Dictionary](https://fderuiter.github.io/imednet-toolkit/how-to/data_dictionary.html), [CLI Usage](https://fderuiter.github.io/imednet-toolkit/how-to/cli.html), [Audit &amp; 21 CFR Part 11](https://fderuiter.github.io/imednet-toolkit/how-to/audit_compliance.html), [Export Destinations](https://fderuiter.github.io/imednet-toolkit/how-to/export_destinations.html) |
| **Explanation** | Architectural contracts and design rationale | [Architecture](https://fderuiter.github.io/imednet-toolkit/explanation/architecture.html), [API Overview](https://fderuiter.github.io/imednet-toolkit/explanation/api_overview.html), [Plugins System](https://fderuiter.github.io/imednet-toolkit/explanation/plugins.html) |
| **Reference** | Authoritative API, REST, and governance specs | [REST API Reference](https://fderuiter.github.io/imednet-toolkit/reference/rest_api_reference.html), [Configuration](https://fderuiter.github.io/imednet-toolkit/reference/configuration.html), [Contributor Rules](https://fderuiter.github.io/imednet-toolkit/reference/agent_rules.html), [Automated API Reference](https://fderuiter.github.io/imednet-toolkit/reference/api/core.html) |

## Governance and Contributing

- **Contributor contract:** [AGENTS.md](https://github.com/fderuiter/imednet-toolkit/blob/main/AGENTS.md) and [Verification Loop](https://fderuiter.github.io/imednet-toolkit/how-to/verification.html)
- **Development workflow:** [CONTRIBUTING.md](https://github.com/fderuiter/imednet-toolkit/blob/main/CONTRIBUTING.md)
- **Security policy:** [.github/SECURITY.md](https://github.com/fderuiter/imednet-toolkit/blob/main/.github/SECURITY.md)
- **License:** [LICENSE](https://github.com/fderuiter/imednet-toolkit/blob/main/LICENSE)

---

License: MIT
