# apache-airflow-providers-imednet

Apache Airflow provider for iMednet data workflows.

## Install

### Published PyPI Releases

Install the provider and published companion packages or destination extras from PyPI:

```bash
pip install "apache-airflow>=3.2.0,<4.0.0" apache-airflow-providers-imednet
pip install "imednet[export]"
pip install "imednet[duckdb]"
pip install "imednet-plugins-sinks[snowflake,mongodb,neo4j]"
```

### Source Checkout (Pre-Release Provider Extras)

Optional dependency extras on `apache-airflow-providers-imednet` (`export`, `duckdb`, `sinks`, `snowflake`, `mongodb`, `neo4j`, `openlineage`, `workflows`, `all`) were added after `apache-airflow-providers-imednet-v1.1.0` and can be installed from a source checkout until the next provider release tag is published:

```bash
git clone https://github.com/fderuiter/imednet-toolkit.git
cd imednet-toolkit
pip install -e ./packages/providers-airflow
pip install -e "./packages/providers-airflow[export,duckdb,sinks,openlineage,all]"
```

**Required Dependencies:**
This package requires Python 3.12, 3.13, or 3.14 (`>=3.12,<3.15`), `imednet`, `imednet-workflows` (for incremental Airflow `Variable` checkpointing), and `apache-airflow>=3.2.0,<4.0.0`. Python 3.11 support has been dropped as a breaking change.

**Build Targets & Namespace Compatibility (Hatchling):**
This package uses Hatchling as its build backend, targeting `src/apache_airflow_providers_imednet`, registering the `apache_airflow_provider` discovery entry point (`apache_airflow_providers_imednet:get_provider_info`), and dynamically aliasing `airflow.providers.imednet.*` to the public provider modules.

## Usage Guide

You can integrate iMednet hooks, operators, deferrable sensors, and triggers directly within your Airflow 3 DAGs (see [`examples/airflow/airflow_multi_study_pipeline.py`](https://github.com/fderuiter/imednet-toolkit/blob/main/examples/airflow/airflow_multi_study_pipeline.py) for a full dynamic-mapping reference):

```python
from datetime import datetime

from airflow.sdk import DAG
from apache_airflow_providers_imednet import (
    ImednetExportOperator,
    ImednetHook,
    ImednetJobSensor,
)

with DAG(
    dag_id="imednet_pipeline",
    schedule=None,
    start_date=datetime(2024, 1, 1),
    catchup=False,
):
    hook = ImednetHook(imednet_conn_id="imednet_default")
    export_task = ImednetExportOperator(
        task_id="export_records",
        study_key="{{ params.study_key }}",
        destination="duckdb",
        output_path="/tmp/study.duckdb",
        export_kwargs={"table_name": "clinical_records"},
        incremental=True,
        modified_since="{{ data_interval_start.isoformat() }}",
    )
    sensor_task = ImednetJobSensor(
        task_id="wait_for_job",
        study_key="{{ params.study_key }}",
        batch_id="{{ params.batch_id }}",
        deferrable=True,
    )
```

## Using the ImednetHook

The `ImednetHook` resolves credentials from Airflow connections (`imednet` connection type, including custom Airflow UI form widgets and `extra__imednet__*` fields), provides `test_connection()` with automatic secret scrubbing, and exposes both synchronous (`ImednetSDK`) and asynchronous (`AsyncImednetSDK`) clients.

### Getting the SDK Client

To retrieve a configured SDK client to use in your custom operators, tasks, or triggers, use `get_conn()` (or `get_sdk_client()`) for synchronous tasks and `await get_async_conn()` for async triggers:

```python
from apache_airflow_providers_imednet.hooks import ImednetHook


def my_task_logic() -> None:
    hook = ImednetHook(imednet_conn_id="imednet_default")
    # Retrieve the active ImednetSDK client using the standard BaseHook entry point:
    client = hook.get_conn()
    # Alternatively, hook.get_sdk_client() can also be used:
    # client = hook.get_sdk_client()

    # Use the client to interact with iMednet
    studies = list(client.studies.list())
    print(len(studies))
```

When instantiating `ImednetSDK` directly inside custom `@task` callables without an Airflow connection, pass both `api_key` and `security_key` (or `simulation_mode=True` for offline DAG verification):

```python
import os

from imednet import ImednetSDK

with ImednetSDK(
    api_key=os.environ["IMEDNET_API_KEY"],
    security_key=os.environ["IMEDNET_SECURITY_KEY"],
) as sdk:
    print(len(list(sdk.studies.list())))

with ImednetSDK(simulation_mode=True) as sim_sdk:
    print(len(list(sim_sdk.studies.list())))
```

## Features

- **Airflow 3 Provider Metadata & UI Form**: Registers the `imednet` connection type with typed UI form widgets (`base_url`, password-masked `oidc_token`, `timeout`, `strict_mode`, `simulation_mode`), `get_ui_field_behaviour()`, and redacted `test_connection()`.
- **Connection Hook & Destination Credential Management**: Resolves sync (`get_conn()`) and async (`get_async_conn()`) SDK clients via `ImednetHook`, resolves sink/storage credentials at runtime via `destination_conn_id`, and masks sensitive values (`api_key`, `security_key`, `oidc_token`, `token`) as `***`.
- **Dynamic Task Mapping, Watermark Templating & SDTM Projection**: Supports Jinja-templated runtime options (`study_key`, `output_path`, `export_kwargs`, `modified_since`, `record_filter`, `record_data_filter`, `stream_name`), CDISC SDTM projection (`as_sdtm`), and inline credential rejection.
- **Deferrable Job Polling & Terminal `resultUrl` Verification**: `ImednetJobSensor` verifies terminal `Job` `resultUrl` payloads in poke/reschedule mode and yields worker slots to `ImednetJobTrigger` when `deferrable=True`, polling asynchronously via `AsyncImednetSDK` and `AsyncJobPoller` without persisting secrets in trigger serialization.
- **OpenLineage Dataset Facets**: Emits `OperatorLineage` inputs and outputs across `snowflake`, `duckdb`, `sql` / `sql_by_form` / `long_sql`, `mongodb`, `neo4j`, cloud object URIs (`s3://`, `gs://`, `abfss://`), and local files.
- **Lazy Database Ingestion & Tabular Exporters**: Lazily resolves database sinks (`imednet_sinks`) and tabular `Record` serialization adapters for `csv`, `parquet`, `excel`, `json`, `duckdb`, and SQL (`sql`, `sql_by_form`, `long_sql`) destinations.

## Component Description Table

| Component | Description |
|-----------|-------------|
| `ImednetHook` | Resolves sync/async SDK clients, UI form behaviour, connection testing, and credential redaction. |
| `ImednetExportOperator` | Airflow operator for streaming/tabular `Study` `Record` exports (`destination_conn_id`, `as_sdtm`, Jinja templating, and OpenLineage facets). |
| `ImednetJobSensor` | Monitors asynchronous iMednet `Job` runs and verifies terminal `resultUrl` payloads in poke/reschedule or deferrable triggerer mode. |
| `ImednetJobTrigger` | Async Airflow trigger polling iMednet `Job` runs via `AsyncImednetSDK` and `AsyncJobPoller`. |
| `_airflow_compat` | Compatibility layer for Airflow 3 Task SDK and offline unit testing environments. |

## Links

- Documentation: <https://fderuiter.github.io/imednet-toolkit/>
- Airflow Pipeline Example: <https://github.com/fderuiter/imednet-toolkit/blob/main/examples/airflow/airflow_multi_study_pipeline.py>
- Repository: <https://github.com/fderuiter/imednet-toolkit>
- License: [MIT](https://github.com/fderuiter/imednet-toolkit/blob/main/LICENSE)
