# Examples

This directory contains examples demonstrating how to use the iMednet Python SDK.

## Prerequisites

### Option 1: Offline Simulation Mode (Recommended Quickstart)

You can evaluate the SDK and run simulation-compatible examples locally without live iMednet API credentials by enabling simulation mode:

```bash
export IMEDNET_SIMULATION_MODE=true
```

Or copy `.env.example` to `.env` and uncomment `IMEDNET_SIMULATION_MODE=true`.

### Option 2: Live API Credentials

When connecting to a live iMednet environment, store credentials in your OS keyring or encrypted local vault (recommended), or configure a restricted `.env` file or shell environment variables:

```bash
# Option A: Store credentials in your OS keyring or encrypted local vault (recommended)
imednet auth login

# Option B: Use a local .env file with user-only permissions
cp .env.example .env
chmod 600 .env

# Option C: Export directly to your shell
export IMEDNET_API_KEY="your_api_key_here"
export IMEDNET_SECURITY_KEY="your_security_key_here"
# Optional: Set base URL if using a custom instance
# export IMEDNET_BASE_URL="https://edc.prod.imednetapi.com"
```

## Running Examples

Run an offline example immediately with simulation mode enabled:

```bash
IMEDNET_SIMULATION_MODE=true uv run --with imednet python examples/quick_start.py
```

Or run a script that uses optional extras (for example `imednet[cli]` or `imednet[export]`):

```bash
IMEDNET_SIMULATION_MODE=true uv run --with "imednet[cli]" python examples/basic/get_studies.py
```

## Structure

### Directories

- `basic/`: Simple synchronous examples for common endpoints (studies, sites, subjects, records, etc.).
- `async/`: Asynchronous examples using `asyncio`.
- `workflows/`: Examples of higher-level workflows (requires `imednet-workflows` or `imednet[export]`).
- `airflow/`: Apache Airflow DAG examples for multi-study pipelines, export operators, and job sensors (requires `apache-airflow-providers-imednet`).
- `register_subjects_input/`: Sample JSON input payloads used by `post_register_subjects.py`.

### Top-Level Scripts

- `quick_start.py`: Synchronous quickstart example (core `imednet`).
- `async_quick_start.py`: Asynchronous quickstart example using `AsyncImednetSDK` (core `imednet`).
- `custom_retry.py`: Custom retry logic with simulated rate limit and server errors (core `imednet`).
- `build_form_payload.py`: Interactive and CLI form payload builder (requires `imednet[cli]` for `python-dotenv`).
- `data_dictionary.py`: Data Dictionary loaders, JSON Schema validation, ODM XML conversion, diffing, and rule validation (requires `imednet-workflows` or `imednet[export]`).
- `export_long_sql.py`: Export study records to a normalized long-format SQLite table (requires `imednet[export]`).
- `get_study_structure.py`: Retrieve study structure and export JSON and CSV summaries (requires `imednet-workflows` or `imednet[export]`).
- `post_register_subjects.py`: Register multiple subjects from a JSON input file (requires `imednet-workflows` or `imednet[export]`).
- `uat_generate_records.py`: Generate synthetic records with `SyntheticRecordGenerator` (requires `imednet-workflows` or `imednet[export]`).
- `workflow_bulk_submission.py`: Run `BulkRecordSubmissionWorkflow` with generated record payloads (requires `imednet-workflows` or `imednet[export]`).
- `workflow_uat.py`: Run DataDictionary-enriched `UATWorkflow` synthesis and `UATExecutionEngine` (requires `imednet-workflows` or `imednet[export]`).
- `mongodb_export.py`: Export study records to MongoDB (requires `imednet[mongodb]`).
- `neo4j_export.py`: Export study records to Neo4j (requires `imednet[neo4j]`).
- `snowflake_export.py`: Export study records to Snowflake using staged Parquet (requires `imednet[snowflake]`).
