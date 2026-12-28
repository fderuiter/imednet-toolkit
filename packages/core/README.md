# imednet

Unofficial Python SDK for the iMednet clinical trials API.

Requires Python 3.12, 3.13, or 3.14 (`>=3.12,<3.15`). Python 3.11 support has
been dropped as a breaking change; recreate older virtual environments with a
supported interpreter before upgrading.

The `imednet` package contains the core SDK: typed models, HTTP client
integration, endpoint wrappers, Data Dictionary utilities, and the base CLI commands.

## Interactive Documentation & Browser Showcases

Full project documentation: <https://fderuiter.github.io/imednet-toolkit/>

- **Live Executable Pyodide Tutorials** *(edit and execute Python cells in WebAssembly via `Activate Interactive Runtime`)*:
  - [Python Quick Start](https://fderuiter.github.io/imednet-toolkit/tutorials/python_quick_start.html) — Synchronous `ImednetSDK` exploration
  - [Async Quick Start](https://fderuiter.github.io/imednet-toolkit/tutorials/async_quick_start.html) — Concurrent `AsyncImednetSDK` exploration
- **Read-Only Offline Fixture Explorer** *(instant precomputed Study, Form, Record, Variable, and Query previews without starting a Python runtime)*:
  - [Simulation Scenario Explorer](https://fderuiter.github.io/imednet-toolkit/#interactive-showcase) ([Integration Engineer Live Console](https://fderuiter.github.io/imednet-toolkit/#panel-integration), [Clinical Data Manager Form Validator](https://fderuiter.github.io/imednet-toolkit/#panel-datamanager), [Regulatory Compliance Auditor Verification](https://fderuiter.github.io/imednet-toolkit/#panel-auditor))

## Installation

```bash
pip install "imednet[cli]>=2"
```

More features live in companion packages that are not on PyPI yet:

- `imednet-workflows`: file exports, Study and Record workflows, Veeva Vault sync
- `imednet-plugins-sinks`: MongoDB, Neo4j and Snowflake
- `imednet-tui`: the terminal interface
- `apache-airflow-providers-imednet`: Apache Airflow

Follow the [install guide](https://fderuiter.github.io/imednet-toolkit/how-to/install.html) to install them from source.

## Quick Start

### Offline Simulation Mode

Explore typed `Study`, `Form`, `Variable`, `Record`, and `Query` endpoints without API credentials:

```python
from imednet import ImednetSDK

with ImednetSDK(simulation_mode=True) as sdk:
    studies = list(sdk.studies.list())
    records = list(sdk.records.list(study_key="STUDY"))
    print(f"Loaded {len(studies)} Study and {len(records)} Record items.")
```

### Authenticated API Usage

Outside simulation mode, pass both `api_key` and `security_key` (for example from environment variables):

```python
import os

from imednet import ImednetSDK

with ImednetSDK(
    api_key=os.environ["IMEDNET_API_KEY"],
    security_key=os.environ["IMEDNET_SECURITY_KEY"],
) as sdk:
    studies = list(sdk.studies.list())
    print(f"Connected to {len(studies)} Study resources.")
```

## Links

- Documentation: <https://fderuiter.github.io/imednet-toolkit/>
- API Reference: <https://fderuiter.github.io/imednet-toolkit/reference/api/core.html>
- Examples: <https://fderuiter.github.io/imednet-toolkit/tutorials/examples/index.html>
- Repository: <https://github.com/fderuiter/imednet-toolkit>
- License: [MIT](https://github.com/fderuiter/imednet-toolkit/blob/main/LICENSE)
