"""Unit tests for architecture."""

import ast
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest
from httpx import AsyncClient, Client

import imednet
from imednet.sdk import AsyncImednetSDK, ImednetSDK

try:
    import imednet_workflows
except ImportError:
    imednet_workflows = None


def get_all_python_files(package_path: Path) -> list[Path]:
    """Helper function to get all python files."""
    return list(package_path.rglob("*.py"))


def get_imports_from_file(file_path: Path) -> set[str]:
    """Helper function to get imports from file."""
    with open(file_path, encoding="utf-8") as f:
        # We want SyntaxError to be raised if a file cannot be parsed, rather than silently ignored.
        tree = ast.parse(f.read(), filename=str(file_path))

    imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for name in node.names:
                imports.add(name.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.add(node.module)
            for name in node.names:
                imports.add(f"{node.module}.{name.name}")
    return imports


def test_core_does_not_import_cli():
    """Ensure no file outside of imednet/cli/ imports the cli module."""
    core_dir = Path(imednet.__file__).parent
    cli_dir = core_dir / "cli"
    spi_dir = core_dir / "spi"

    for file in get_all_python_files(core_dir):
        # Skip CLI directory itself and its subdirectories
        if cli_dir in file.parents or file.parent == cli_dir:
            continue
        # Skip SPI directory because it intentionally re-exports the CLI module for extensions
        if spi_dir in file.parents or file.parent == spi_dir:
            continue
        # Skip package CLI entrypoint (`python -m imednet`)
        if file == core_dir / "__main__.py":
            continue

        imports = get_imports_from_file(file)
        for imp in imports:
            assert not imp.startswith("imednet.cli"), (
                f"Architectural violation: {file} imports '{imp}' from the CLI layer"
            )


def test_core_does_not_import_workflows():
    """Test that core does not import workflows or sinks."""
    core_dir = Path(imednet.__file__).parent
    files = get_all_python_files(core_dir)
    assert len(files) > 0, f"No files found to test in {core_dir}"

    for file in files:
        imports = get_imports_from_file(file)
        for imp in imports:
            assert not imp.startswith("imednet_workflows"), f"File {file} has hard import of {imp}"
            assert not imp.startswith("imednet_sinks"), f"File {file} has hard import of {imp}"
            assert not imp.startswith("imednet_tui"), f"File {file} has hard import of {imp}"
            assert not imp.startswith("apache_airflow_providers_imednet"), (
                f"File {file} has hard import of {imp}"
            )


def test_workflows_does_not_import_providers():
    """Test that workflows does not import providers."""
    if imednet_workflows is None:
        pytest.skip("imednet_workflows not installed")

    workflows_dir = Path(imednet_workflows.__file__).parent
    files = get_all_python_files(workflows_dir)
    assert len(files) > 0, f"No files found to test in {workflows_dir}"

    for file in files:
        imports = get_imports_from_file(file)
        for imp in imports:
            assert not imp.startswith("apache_airflow_providers_imednet"), (
                f"File {file} has hard import of {imp}"
            )


def test_providers_does_not_import_sinks():
    """Test that Airflow provider does not import sinks."""
    spec = importlib.util.find_spec("apache_airflow_providers_imednet")
    if spec is None or spec.origin is None:
        pytest.skip("apache_airflow_providers_imednet not installed")

    provider_dir = Path(spec.origin).parent
    files = get_all_python_files(provider_dir)
    assert len(files) > 0, f"No files found to test in {provider_dir}"

    for file in files:
        imports = get_imports_from_file(file)
        for imp in imports:
            assert not imp.startswith("imednet_sinks"), f"File {file} has hard import of {imp}"


def test_extensions_use_spi():
    """Ensure extension packages use the SPI or top-level public API and not core internals."""
    packages_dir = Path(imednet.__file__).resolve().parents[3]
    if not (packages_dir / "plugins-workflows" / "src").is_dir():
        packages_dir = Path(__file__).resolve().parents[3] / "packages"

    extension_dirs = [
        packages_dir / "plugins-workflows" / "src",
        packages_dir / "plugins-sinks" / "src",
        packages_dir / "plugins-tui" / "src",
        packages_dir / "providers-airflow" / "src",
    ]

    scanned_files = 0
    for ext_dir in extension_dirs:
        if not ext_dir.exists():
            continue

        for file in get_all_python_files(ext_dir):
            scanned_files += 1
            imports = get_imports_from_file(file)
            for imp in imports:
                # If they import imednet, it must be the top level (e.g. `imednet` itself)
                # or through the SPI `imednet.spi`
                allowed_prefixes = (
                    "imednet.spi",
                    "imednet.sdk",
                    "imednet.config",
                    "imednet.errors",
                    "imednet.ImednetSDK",
                    "imednet.AsyncImednetSDK",
                    "imednet.Config",
                    "imednet.PluginLoadError",
                    "imednet.FilterConflictError",
                    "imednet.OrchestratorError",
                    "imednet.MultiStudyOrchestrator",
                    "imednet.OrchestratorResult",
                    "imednet.StudyWorkerCallable",
                    "imednet.PluginProtocol",
                    "imednet.AsyncSinksNamespaceProtocol",
                    "imednet.AsyncWorkflowsNamespaceProtocol",
                    "imednet.RecordsInput",
                    "imednet.DataFrameLike",
                    "imednet.SinksNamespaceProtocol",
                    "imednet.SyncWorkflowsNamespaceProtocol",
                    "imednet.WorkflowsNamespaceProtocol",
                    "imednet.BaseClient",
                    "imednet.DefaultRetryPolicy",
                    "imednet.FilterScalar",
                    "imednet.FilterValue",
                    "imednet.ImednetClient",
                    "imednet.ItemId",
                    "imednet.JsonDict",
                    "imednet.RetryPolicy",
                    "imednet.RetryState",
                    "imednet.load_config",
                )
                if imp.startswith("imednet.") and not imp.startswith(allowed_prefixes):
                    # The only allowed exceptions are imednet.sdk, imednet.config or something imported via top-level.
                    # Usually, they should just `from imednet import ImednetSDK` which is `imp == "imednet"`
                    # If imp == "imednet", we don't catch it here.
                    pytest.fail(
                        f"Architectural violation: {file} imports '{imp}'. "
                        "Extensions must use the SPI ('imednet.spi') instead of core internals."
                    )

    assert scanned_files > 0, f"No extension files found to test in {packages_dir}"


@pytest.mark.parametrize(
    ("distribution", "package"),
    [
        ("core", "imednet"),
        ("plugins-workflows", "imednet_workflows"),
        ("plugins-sinks", "imednet_sinks"),
        ("plugins-tui", "imednet_tui"),
        ("providers-airflow", "apache_airflow_providers_imednet"),
    ],
)
def test_package_boundaries(distribution, package):
    from import_rules import scan_package

    root = Path(__file__).resolve().parents[3]
    errors = scan_package(root / "packages" / distribution / "src", package)
    assert not errors, "\n".join(errors)


def test_endpoint_no_shared_mutable_state():
    """Test that endpoint no shared mutable state."""
    sdk = ImednetSDK(api_key="1", security_key="2", base_url="http://x")

    assert sdk.records is not sdk.forms

    if hasattr(sdk.records, "_cache"):
        assert sdk.records._cache is not getattr(sdk.forms, "_cache", None)

    # Let's instantiate another SDK and ensure endpoint instances are distinct
    sdk2 = ImednetSDK(api_key="1", security_key="2", base_url="http://x")
    assert sdk.records is not sdk2.records
    assert sdk._client is not sdk2._client


def test_sync_sdk_no_async_client(monkeypatch):
    """Test that sync sdk no async client."""
    instantiated = False
    original_init = AsyncClient.__init__

    def mock_init(self, *args, **kwargs):
        """Helper function to mock init."""
        nonlocal instantiated
        instantiated = True
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(AsyncClient, "__init__", mock_init)

    with ImednetSDK(api_key="1", security_key="2", base_url="http://x"):
        pass
    assert not instantiated, "ImednetSDK should not instantiate AsyncClient"


def test_async_sdk_no_sync_client(monkeypatch):
    """Test that async sdk no sync client."""
    instantiated = False
    original_init = Client.__init__

    def mock_init(self, *args, **kwargs):
        """Helper function to mock init."""
        nonlocal instantiated
        instantiated = True
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(Client, "__init__", mock_init)

    AsyncImednetSDK(api_key="1", security_key="2", base_url="http://x")
    assert not instantiated, "AsyncImednetSDK should not instantiate Client"


def test_plugin_discovery_failure(monkeypatch):
    """Test that plugin discovery failure."""
    monkeypatch.setattr("imednet.sdk.entry_points", lambda *, group, name=None: [])

    sdk = ImednetSDK(api_key="1", security_key="2", base_url="http://x")
    with pytest.raises(
        ImportError,
        match="Workflow 'some_workflow' not found. Please install the required package.",
    ):
        sdk.workflows.some_workflow


def _run_python_probe(code: str) -> subprocess.CompletedProcess[str]:
    """Execute *code* in a fresh Python subprocess rooted at the repository."""
    repo_root = Path(__file__).resolve().parents[3]
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )


def test_import_imednet_startup_module_budget() -> None:
    """Verify `import imednet` leaves optional data, crypto, and model stacks unloaded."""
    probe = "import json, sys\nimport imednet\nprint(json.dumps(sorted(sys.modules)))\n"
    proc = _run_python_probe(probe)
    assert proc.returncode == 0, proc.stderr
    loaded = set(json.loads(proc.stdout))

    forbidden_prefixes = (
        "pandas",
        "numpy",
        "pyarrow",
        "cryptography",
        "imednet.models",
    )
    leaked = sorted(
        mod
        for mod in loaded
        if any(mod == prefix or mod.startswith(f"{prefix}.") for prefix in forbidden_prefixes)
    )
    assert leaked == [], f"Unexpected heavy modules loaded on `import imednet`: {leaked}"


def test_sdk_instantiation_lazy_endpoint_resolution() -> None:
    """Verify SDK instantiation defers endpoint and model modules until first attribute access."""
    probe = (
        "import json, sys\n"
        "from imednet import ImednetSDK\n"
        "sdk = ImednetSDK(api_key='k', security_key='s', base_url='https://edc.example.test')\n"
        "before_access = sorted(sys.modules)\n"
        "_ = sdk.studies\n"
        "after_studies = sorted(sys.modules)\n"
        "sdk.close()\n"
        "print(json.dumps({'before': before_access, 'after': after_studies}))\n"
    )
    proc = _run_python_probe(probe)
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    before = set(payload["before"])
    after = set(payload["after"])

    assert not any(m.startswith("imednet.models.") for m in before)
    assert "imednet.endpoints.studies" not in before
    assert "imednet.endpoints.studies" in after
    assert "imednet.models.studies" in after
    assert "imednet.models.records" not in after


def test_cli_help_startup_module_budget() -> None:
    """Verify `imednet --help` and `imednet studies --help` avoid heavy runtime imports."""
    forbidden_prefixes = (
        "textual",
        "imednet.integrations.export",
        "imednet_workflows",
        "pandas",
        "numpy",
        "pyarrow",
        "pydantic",
        "httpx",
        "unittest.mock",
        "imednet.sdk",
        "imednet.datadict",
    )

    def _probe_cli_help(argv: list[str]) -> tuple[int | None, str, set[str]]:
        probe = (
            "import contextlib, io, json, sys\n"
            "from imednet.cli import app\n"
            "buf = io.StringIO()\n"
            "exit_code = None\n"
            "with contextlib.redirect_stdout(buf):\n"
            "    try:\n"
            f"        app({argv!r})\n"
            "    except SystemExit as exc:\n"
            "        exit_code = exc.code\n"
            "print(json.dumps({'exit_code': exit_code, 'help': buf.getvalue(), 'modules': sorted(sys.modules)}))\n"
        )
        proc = _run_python_probe(probe)
        assert proc.returncode == 0, proc.stderr
        payload = json.loads(proc.stdout)
        return payload["exit_code"], payload["help"], set(payload["modules"])

    root_exit, help_text, root_loaded = _probe_cli_help(["--help"])
    assert root_exit == 0

    expected_commands = (
        "datadict",
        "studies",
        "queries",
        "variables",
        "record-revisions",
        "sites",
        "export",
        "subjects",
        "intervals",
        "jobs",
        "records",
        "forms",
        "visits",
        "codings",
        "users",
        "tui",
        "subject-data",
        "workflows",
    )
    for cmd in expected_commands:
        assert cmd in help_text, f"Missing CLI command '{cmd}' in --help output"

    root_leaked = sorted(
        mod
        for mod in root_loaded
        if any(mod == prefix or mod.startswith(f"{prefix}.") for prefix in forbidden_prefixes)
    )
    assert root_leaked == [], f"Unexpected modules loaded during `imednet --help`: {root_leaked}"

    studies_exit, studies_help, studies_loaded = _probe_cli_help(["studies", "--help"])
    assert studies_exit == 0
    assert "list" in studies_help

    studies_leaked = sorted(
        mod
        for mod in studies_loaded
        if any(mod == prefix or mod.startswith(f"{prefix}.") for prefix in forbidden_prefixes)
    )
    assert studies_leaked == [], (
        f"Unexpected modules loaded during `imednet studies --help`: {studies_leaked}"
    )


def test_cli_lazy_attribute_resolution() -> None:
    """Verify PEP 562 lazy attributes on `imednet.cli` and `imednet.cli.utils` resolve callables."""
    probe = (
        "import json\n"
        "import imednet.cli as cli_mod\n"
        "import imednet.cli.utils as cli_utils_mod\n"
        "cli_attrs = ['get_sdk', 'with_sdk', 'parse_filter_args', 'parse_record_data_filter']\n"
        "utils_attrs = [\n"
        "    'fetching_status',\n"
        "    'get_model_value',\n"
        "    'get_sdk',\n"
        "    'load_offline_schema',\n"
        "    'parse_email_notify',\n"
        "    'register_list_command',\n"
        "    'resolve_cli_schema',\n"
        "    'simulation_mode_context',\n"
        "]\n"
        "resolved = {\n"
        "    'cli': {name: callable(getattr(cli_mod, name)) for name in cli_attrs},\n"
        "    'utils': {name: callable(getattr(cli_utils_mod, name)) for name in utils_attrs},\n"
        "}\n"
        "print(json.dumps(resolved))\n"
    )
    proc = _run_python_probe(probe)
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert all(payload["cli"].values()), f"Non-callable cli lazy attrs: {payload['cli']}"
    assert all(payload["utils"].values()), f"Non-callable cli.utils lazy attrs: {payload['utils']}"


def test_sinks_plugin_namespace_defers_backend_modules() -> None:
    """Verify `imednet_sinks.plugin:create_sinks` constructs SinksNamespace without backend imports."""
    if importlib.util.find_spec("imednet_sinks") is None:
        pytest.skip("imednet_sinks not installed")

    probe = (
        "import json, sys\n"
        "from unittest.mock import MagicMock\n"
        "from imednet_sinks.plugin import SinksNamespace, create_sinks\n"
        "ns = create_sinks(MagicMock())\n"
        "assert isinstance(ns, SinksNamespace)\n"
        "print(json.dumps(sorted(sys.modules)))\n"
    )
    proc = _run_python_probe(probe)
    assert proc.returncode == 0, proc.stderr
    loaded = set(json.loads(proc.stdout))

    for backend_mod in (
        "imednet_sinks.document",
        "imednet_sinks.graph",
        "imednet_sinks.warehouse",
    ):
        assert backend_mod not in loaded, f"{backend_mod} eagerly imported by create_sinks"


def test_pytest_collect_only_security_tests_avoids_airflow_and_sqlalchemy() -> None:
    """Verify `pytest --collect-only` on security path-traversal tests avoids Airflow and SQLAlchemy."""
    probe = (
        "import contextlib, io, json, sys, pytest\n"
        "out, err = io.StringIO(), io.StringIO()\n"
        "with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):\n"
        "    rc = pytest.main([\n"
        "        '--collect-only',\n"
        "        '-q',\n"
        "        'tests/integration/test_security_loopback_path_traversal.py',\n"
        "        'tests/unit/test_security_path_traversal.py',\n"
        "    ])\n"
        "print(json.dumps({'rc': rc, 'modules': sorted(sys.modules), 'err': err.getvalue()}))\n"
    )
    proc = _run_python_probe(probe)
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["rc"] == 0, payload["err"]

    loaded = set(payload["modules"])
    leaked = sorted(
        mod
        for mod in loaded
        if mod in {"airflow", "sqlalchemy"} or mod.startswith(("airflow.", "sqlalchemy."))
    )
    assert leaked == [], f"Unexpected Airflow/SQLAlchemy modules loaded during collection: {leaked}"


def test_deferred_airflow_import_under_capfd_does_not_leak_closed_stream_handlers() -> None:
    """Verify first-time Airflow import inside capfd does not poison subsequent capsys CLI runs."""
    if (
        importlib.util.find_spec("airflow") is None
        or importlib.util.find_spec("apache_airflow_providers_imednet") is None
    ):
        pytest.skip("airflow provider not installed")

    probe = (
        "import pytest\n"
        "rc = pytest.main([\n"
        "    '-q',\n"
        "    '-o', 'addopts=-ra',\n"
        "    'tests/integration/test_security_loopback_path_traversal.py',\n"
        "    'tests/unit/cli/test_spi_cli_helpers.py::'\n"
        "    'test_simulation_mode_offline_json_reads_and_env_restoration[argv0-studies]',\n"
        "])\n"
        "raise SystemExit(rc)\n"
    )
    proc = _run_python_probe(probe)
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
