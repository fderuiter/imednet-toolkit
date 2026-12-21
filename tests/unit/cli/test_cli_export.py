"""Unit tests for cli export."""

import importlib.util
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from imednet_sinks import MongoDbSinkConfig, Neo4jSinkConfig, SnowflakeSinkConfig


class Result:
    def __init__(self, exit_code, stdout, stderr=""):
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr
        self.output = stdout + stderr


class CliRunner:
    def invoke(self, app, args):
        import io
        from contextlib import redirect_stderr, redirect_stdout

        out = io.StringIO()
        err = io.StringIO()
        exit_code = 0
        try:
            with redirect_stdout(out), redirect_stderr(err):
                if hasattr(app, "parse_args"):
                    pass
                app(args)
        except SystemExit as e:
            exit_code = e.code or 0
        except Exception:
            import traceback

            err.write(traceback.format_exc())
            exit_code = 1

        # We also need to catch argparse sys.exit(2)
        return Result(exit_code, out.getvalue(), err.getvalue())


from imednet import cli
from imednet.integrations import export as export_mod


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Helper function to env."""
    monkeypatch.setenv("IMEDNET_API_KEY", "key")
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "secret")


@pytest.fixture
def runner() -> CliRunner:
    """Helper function to runner."""
    return CliRunner()


@pytest.fixture
def sdk(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Helper function to sdk."""
    mock_sdk = MagicMock()
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", MagicMock(return_value=mock_sdk))
    return mock_sdk


def test_cli_export_duckdb_happy_path(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that cli export duckdb happy path."""
    func = MagicMock()
    monkeypatch.setattr(export_mod, "export_to_duckdb", func)
    monkeypatch.setattr(cli, "export_to_duckdb", export_mod.export_to_duckdb)
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: object())

    result = runner.invoke(
        cli.app,
        ["export", "duckdb", "STUDY", "study_records", "out.duckdb"],
    )

    assert result.exit_code == 0
    func.assert_called_once_with(
        sdk,
        "STUDY",
        "out.duckdb",
        "study_records",
        use_labels_as_columns=False,
        variable_whitelist=None,
        form_whitelist=None,
    )


def test_cli_export_duckdb_missing_dependency(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that cli export duckdb missing dependency."""
    original_find_spec = importlib.util.find_spec

    def fake_find_spec(name: str) -> object | None:
        """Helper function to fake find spec."""
        if name == "duckdb":
            return None
        return original_find_spec(name)

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)

    result = runner.invoke(
        cli.app,
        ["export", "duckdb", "STUDY", "table", "out.duckdb"],
    )

    assert result.exit_code == 1
    assert "imednet[duckdb]" in result.stderr
    assert result.stdout == ""


def test_cli_export_duckdb_vars_forms_passthrough(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that cli export duckdb vars forms passthrough."""
    func = MagicMock()
    monkeypatch.setattr(export_mod, "export_to_duckdb", func)
    monkeypatch.setattr(cli, "export_to_duckdb", export_mod.export_to_duckdb)
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: object())

    result = runner.invoke(
        cli.app,
        [
            "export",
            "duckdb",
            "STUDY",
            "study_records",
            "out.duckdb",
            "--vars",
            "A,B",
            "--forms",
            "1,2",
        ],
    )

    assert result.exit_code == 0
    func.assert_called_once_with(
        sdk,
        "STUDY",
        "out.duckdb",
        "study_records",
        use_labels_as_columns=False,
        variable_whitelist=["A", "B"],
        form_whitelist=[1, 2],
    )


@pytest.mark.parametrize(
    "invalid_table",
    [
        "my table",
        "records; DROP TABLE records; --",
        'records" OR 1=1',
        "bad-table",
        "table.name",
    ],
)
def test_cli_export_duckdb_rejects_invalid_table_name(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch, invalid_table: str
) -> None:
    """Test that CLI export duckdb rejects invalid table name before db operations."""
    func = MagicMock()
    monkeypatch.setattr(export_mod, "export_to_duckdb", func)
    monkeypatch.setattr(cli, "export_to_duckdb", export_mod.export_to_duckdb)
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: object())

    result = runner.invoke(
        cli.app,
        ["export", "duckdb", "STUDY", invalid_table, "out.duckdb"],
    )

    assert result.exit_code == 1
    assert "Invalid identifier" in result.stderr or "Error" in result.stderr
    assert result.stdout == ""
    func.assert_not_called()


def test_cli_export_mongodb_happy_path(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that cli export mongodb happy path."""
    sdk.sinks.MongoDbSinkConfig = MongoDbSinkConfig
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: object())

    result = runner.invoke(
        cli.app,
        [
            "export",
            "mongodb",
            "STUDY",
            "mongodb://localhost:27017",
            "imednet",
            "records",
            "--batch-size",
            "100",
            "--insert-only",
        ],
    )

    assert result.exit_code == 0
    sdk.sinks.export_to_mongodb.assert_called_once_with(
        "STUDY",
        config=MongoDbSinkConfig(
            study_key="STUDY",
            uri="mongodb://localhost:27017",
            database="imednet",
            collection="records",
            batch_size=100,
            idempotent=False,
        ),
    )


def test_cli_export_mongodb_missing_dependency(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that cli export mongodb missing dependency."""
    original_find_spec = importlib.util.find_spec

    def fake_find_spec(name: str) -> object | None:
        """Helper function to fake find spec."""
        if name == "pymongo":
            return None
        return original_find_spec(name)

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    result = runner.invoke(
        cli.app,
        ["export", "mongodb", "STUDY", "mongodb://localhost:27017", "db", "records"],
    )

    assert result.exit_code == 1
    assert "imednet[mongodb]" in result.stderr
    assert result.stdout == ""


def test_cli_export_neo4j_happy_path(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that cli export neo4j happy path."""
    sdk.sinks.Neo4jSinkConfig = Neo4jSinkConfig
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: object())

    result = runner.invoke(
        cli.app,
        [
            "export",
            "neo4j",
            "STUDY",
            "bolt://localhost:7687",
            "neo4j",
            "password",
            "--database",
            "analytics",
            "--batch-size",
            "250",
            "--create-only",
        ],
    )

    assert result.exit_code == 0
    sdk.sinks.export_to_neo4j.assert_called_once_with(
        "STUDY",
        config=Neo4jSinkConfig(
            study_key="STUDY",
            uri="bolt://localhost:7687",
            auth=("neo4j", "password"),
            batch_size=250,
            idempotent=False,
            database="analytics",
        ),
    )


def test_cli_export_neo4j_missing_dependency(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that cli export neo4j missing dependency."""
    original_find_spec = importlib.util.find_spec

    def fake_find_spec(name: str) -> object | None:
        """Helper function to fake find spec."""
        if name == "neo4j":
            return None
        return original_find_spec(name)

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    result = runner.invoke(
        cli.app,
        ["export", "neo4j", "STUDY", "bolt://localhost:7687", "neo4j", "password"],
    )

    assert result.exit_code == 1
    assert "imednet[neo4j]" in result.stderr
    assert result.stdout == ""


def test_cli_export_snowflake_happy_path(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that cli export snowflake happy path."""
    sdk.sinks.SnowflakeSinkConfig = SnowflakeSinkConfig
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: object())

    result = runner.invoke(
        cli.app,
        [
            "export",
            "snowflake",
            "STUDY",
            "acct",
            "user",
            "secret",
            "DB",
            "PUBLIC",
            "WH",
            "STAGE",
            "TBL",
            "--stage-prefix",
            "imednet/dev",
            "--batch-size",
            "200",
            "--force-reload",
        ],
    )

    assert result.exit_code == 0
    sdk.sinks.export_to_snowflake.assert_called_once_with(
        "STUDY",
        config=SnowflakeSinkConfig(
            study_key="STUDY",
            account="acct",
            user="user",
            password="secret",
            database="DB",
            schema="PUBLIC",
            warehouse="WH",
            stage="STAGE",
            table="TBL",
            stage_prefix="imednet/dev",
            batch_size=200,
            idempotent=False,
        ),
    )


@pytest.mark.parametrize(
    "probe_outcome",
    [
        None,
        ModuleNotFoundError("No module named 'snowflake'"),
        ValueError("snowflake.__spec__ is None"),
    ],
)
def test_cli_export_snowflake_missing_dependency(
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
    probe_outcome: Exception | None,
) -> None:
    """Test that cli export snowflake handles missing dependency or parent package errors."""
    original_find_spec = importlib.util.find_spec

    def fake_find_spec(name: str, package: str | None = None) -> object | None:
        """Helper function to fake find spec."""
        if name == "snowflake.connector":
            if isinstance(probe_outcome, Exception):
                raise probe_outcome
            return probe_outcome
        return original_find_spec(name, package)

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    result = runner.invoke(
        cli.app,
        ["export", "snowflake", "STUDY", "acct", "user", "secret", "DB", "PUBLIC", "WH", "S", "T"],
    )

    assert result.exit_code == 1
    assert "imednet[snowflake]" in result.stderr
    assert result.stdout == ""


def test_cli_export_parquet_with_use_labels(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that cli export parquet passes use_labels_as_columns=True."""
    func = MagicMock()
    monkeypatch.setattr(export_mod, "export_to_parquet", func)
    monkeypatch.setattr(cli, "export_to_parquet", export_mod.export_to_parquet)
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: object())

    result = runner.invoke(cli.app, ["export", "parquet", "STUDY", "out.parquet", "--use-labels"])
    assert result.exit_code == 0
    func.assert_called_once_with(sdk, "STUDY", "out.parquet", use_labels_as_columns=True)


def test_cli_export_csv_with_use_labels(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that cli export csv passes use_labels_as_columns=True."""
    func = MagicMock()
    monkeypatch.setattr(export_mod, "export_to_csv", func)
    monkeypatch.setattr(cli, "export_to_csv", export_mod.export_to_csv)
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: object())

    result = runner.invoke(cli.app, ["export", "csv", "STUDY", "out.csv", "--use-labels"])
    assert result.exit_code == 0
    func.assert_called_once_with(sdk, "STUDY", "out.csv", use_labels_as_columns=True)


def test_cli_export_excel_with_use_labels(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that cli export excel passes use_labels_as_columns=True."""
    func = MagicMock()
    monkeypatch.setattr(export_mod, "export_to_excel", func)
    monkeypatch.setattr(cli, "export_to_excel", export_mod.export_to_excel)
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: object())

    result = runner.invoke(cli.app, ["export", "excel", "STUDY", "out.xlsx", "--use-labels"])
    assert result.exit_code == 0
    func.assert_called_once_with(sdk, "STUDY", "out.xlsx", use_labels_as_columns=True)


def test_cli_export_json_with_use_labels(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that cli export json passes use_labels_as_columns=True."""
    func = MagicMock()
    monkeypatch.setattr(export_mod, "export_to_json", func)
    monkeypatch.setattr(cli, "export_to_json", export_mod.export_to_json)

    result = runner.invoke(cli.app, ["export", "json", "STUDY", "out.json", "--use-labels"])
    assert result.exit_code == 0
    func.assert_called_once_with(
        sdk, "STUDY", "out.json", use_labels_as_columns=True, hierarchical=False
    )


def test_cli_export_json_with_hierarchical(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that cli export json passes hierarchical=True."""
    func = MagicMock()
    monkeypatch.setattr(export_mod, "export_to_json", func)
    monkeypatch.setattr(cli, "export_to_json", export_mod.export_to_json)

    result = runner.invoke(cli.app, ["export", "json", "STUDY", "out.json", "--hierarchical"])
    assert result.exit_code == 0
    func.assert_called_once_with(
        sdk, "STUDY", "out.json", use_labels_as_columns=False, hierarchical=True
    )


def test_cli_export_json_with_both_flags(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that cli export json passes both use_labels_as_columns=True and hierarchical=True."""
    func = MagicMock()
    monkeypatch.setattr(export_mod, "export_to_json", func)
    monkeypatch.setattr(cli, "export_to_json", export_mod.export_to_json)

    result = runner.invoke(
        cli.app, ["export", "json", "STUDY", "out.json", "--use-labels", "--hierarchical"]
    )
    assert result.exit_code == 0
    func.assert_called_once_with(
        sdk, "STUDY", "out.json", use_labels_as_columns=True, hierarchical=True
    )


@pytest.mark.parametrize("subcommand", ["parquet", "csv", "excel", "json"])
def test_cli_export_subcommand_help_includes_use_labels(runner: CliRunner, subcommand: str) -> None:
    """Test that tabular and json export subcommands include --use-labels in help."""
    result = runner.invoke(cli.app, ["export", subcommand, "--help"])
    assert result.exit_code == 0
    assert "--use-labels" in result.stdout


def test_cli_export_json_help_includes_hierarchical(runner: CliRunner) -> None:
    """Test that json export subcommand includes --hierarchical in help."""
    result = runner.invoke(cli.app, ["export", "json", "--help"])
    assert result.exit_code == 0
    assert "--hierarchical" in result.stdout


@pytest.mark.parametrize(
    "subcommand",
    ["parquet", "csv", "excel", "json", "duckdb", "sql", "mongodb", "neo4j", "snowflake"],
)
def test_cli_export_subcommands_expose_mask_phi_and_quality_gate_flags(
    runner: CliRunner, subcommand: str
) -> None:
    """Verify every export subcommand exposes --no-mask-phi and --quality-gate in --help."""
    result = runner.invoke(cli.app, ["export", subcommand, "--help"])
    assert result.exit_code == 0
    assert "--no-mask-phi" in result.stdout
    assert "--quality-gate" in result.stdout
    assert "--min-readiness-score" in result.stdout


def test_cli_export_no_mask_phi_and_quality_gate_passthrough(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify --no-mask-phi and --quality-gate propagate to SDK helpers and SinkConfig classes."""
    sdk.sinks.Neo4jSinkConfig = Neo4jSinkConfig
    sdk.sinks.MongoDbSinkConfig = MongoDbSinkConfig
    sdk.sinks.SnowflakeSinkConfig = SnowflakeSinkConfig
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: object())

    json_func = MagicMock()
    monkeypatch.setattr(export_mod, "export_to_json", json_func)
    monkeypatch.setattr(cli, "export_to_json", export_mod.export_to_json)

    res_json = runner.invoke(
        cli.app,
        [
            "export",
            "json",
            "STUDY",
            "out.json",
            "--hierarchical",
            "--no-mask-phi",
            "--quality-gate",
            "--min-readiness-score",
            "92.5",
        ],
    )
    assert res_json.exit_code == 0
    json_func.assert_called_once_with(
        sdk,
        "STUDY",
        "out.json",
        use_labels_as_columns=False,
        hierarchical=True,
        mask_phi=False,
        quality_gate_enabled=True,
        min_schema_readiness_score=92.5,
    )

    res_neo = runner.invoke(
        cli.app,
        [
            "export",
            "neo4j",
            "STUDY",
            "bolt://localhost:7687",
            "neo4j",
            "pass",
            "--no-mask-phi",
            "--quality-gate",
            "--min-readiness-score",
            "88.0",
        ],
    )
    assert res_neo.exit_code == 0
    sdk.sinks.export_to_neo4j.assert_called_once_with(
        "STUDY",
        config=Neo4jSinkConfig(
            study_key="STUDY",
            uri="bolt://localhost:7687",
            auth=("neo4j", "pass"),
            mask_phi=False,
            quality_gate_enabled=True,
            min_schema_readiness_score=88.0,
        ),
    )


@pytest.mark.parametrize(
    "subcmd",
    [
        "parquet",
        "csv",
        "excel",
        "json",
        "duckdb",
        "sql",
        "mongodb",
        "neo4j",
        "snowflake",
    ],
)
def test_cli_export_subcommands_expose_sdtm_and_standards_flags(
    runner: CliRunner, subcmd: str
) -> None:
    """All 9 export subcommands expose --as-sdtm, --sdtm-domain, --standards-profile, --min-standards-score, and --naming-convention."""
    result = runner.invoke(cli.app, ["export", subcmd, "--help"])
    assert result.exit_code == 0
    for flag in (
        "--as-sdtm",
        "--sdtm-domain",
        "--standards-profile",
        "--min-standards-score",
        "--naming-convention",
    ):
        assert flag in result.stdout


def test_cli_export_sdtm_passthrough_and_non_conforming_study_gate(
    runner: CliRunner,
    sdk: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """CLI passes SDTM/standards flags to tabular and plugin sinks and exits 1 when standards score fails."""
    from imednet.integrations import export as real_export
    from imednet.models.forms import Form
    from imednet.models.records import Record

    saved_export_to_csv = real_export.export_to_csv
    csv_mock = MagicMock()
    monkeypatch.setattr(real_export, "export_to_csv", csv_mock)
    monkeypatch.setattr(cli, "export_to_csv", csv_mock)
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: object())

    res_csv = runner.invoke(
        cli.app,
        [
            "export",
            "csv",
            "STUDY_SDTM",
            "ae.csv",
            "--as-sdtm",
            "--sdtm-domain",
            "AE",
            "--standards-profile",
            "drug",
            "--min-standards-score",
            "95",
            "--naming-convention",
            "sdtm",
        ],
    )
    assert res_csv.exit_code == 0
    csv_mock.assert_called_once_with(
        sdk,
        "STUDY_SDTM",
        "ae.csv",
        use_labels_as_columns=False,
        as_sdtm=True,
        sdtm_domain="AE",
        standards_profile="drug",
        min_standards_score=95.0,
        naming_convention="sdtm",
    )

    sdk.sinks = MagicMock()
    sdk.sinks.SnowflakeSinkConfig = SnowflakeSinkConfig
    res_sf = runner.invoke(
        cli.app,
        [
            "export",
            "snowflake",
            "STUDY_SDTM",
            "acct",
            "usr",
            "pwd",
            "DB",
            "PUBLIC",
            "WH",
            "STG",
            "AE_TBL",
            "--domain",
            "AE",
            "--standards-profile",
            "drug",
            "--min-standards-score",
            "90",
            "--naming-convention",
            "sdtm",
        ],
    )
    assert res_sf.exit_code == 0
    sdk.sinks.export_to_snowflake.assert_called_once_with(
        "STUDY_SDTM",
        config=SnowflakeSinkConfig(
            study_key="STUDY_SDTM",
            account="acct",
            user="usr",
            password="pwd",  # pragma: allowlist secret
            database="DB",
            schema="PUBLIC",
            warehouse="WH",
            stage="STG",
            table="AE_TBL",
            as_sdtm=True,
            sdtm_domain="AE",
            standards_profile="drug",
            min_standards_score=90.0,
            naming_convention="sdtm",
        ),
    )

    # Real end-to-end gating check via CLI (unpatched export_to_csv): exits 1 before writing
    monkeypatch.setattr(real_export, "export_to_csv", saved_export_to_csv)
    monkeypatch.setattr(cli, "export_to_csv", saved_export_to_csv)
    sdk.forms.list.return_value = [Form(form_id=1, form_key="AE", form_name="AE")]
    sdk.variables.list.return_value = []
    sdk.records.list.side_effect = lambda **_kw: iter(
        [
            Record(
                record_id=1,
                study_key="NON_CONFORMING",
                form_id=1,
                form_key="AE",
                subject_key="S1",
                record_data={"aeTerm": "Nausea", "aeSeverity": "SEVERE"},
            )
        ]
    )
    gated_path = tmp_path / "blocked.csv"
    res_blocked = runner.invoke(
        cli.app,
        [
            "export",
            "csv",
            "NON_CONFORMING",
            str(gated_path),
            "--as-sdtm",
            "--sdtm-domain",
            "AE",
            "--standards-profile",
            "drug",
            "--min-standards-score",
            "95",
        ],
    )
    assert res_blocked.exit_code == 1
    assert not gated_path.exists()


@pytest.mark.parametrize(
    ("subcommand", "subcommand_args"),
    [
        ("parquet", ["STUDY", "out.parquet"]),
        ("csv", ["STUDY", "out.csv"]),
        ("excel", ["STUDY", "out.xlsx"]),
        ("json", ["STUDY", "out.json"]),
        ("duckdb", ["STUDY", "study_records", "out.duckdb"]),
        ("sql", ["STUDY", "study_records", "sqlite:///out.db", "--single-table"]),
        ("mongodb", ["STUDY", "mongodb://localhost:27017", "imednet", "records"]),
        ("neo4j", ["STUDY", "bolt://localhost:7687", "neo4j", "password"]),
        ("snowflake", ["STUDY", "acct", "user", "secret", "DB", "PUBLIC", "WH", "STAGE", "TBL"]),
    ],
)
def test_cli_export_all_9_subcommands_accept_no_interactive_and_suppress_spinners(
    runner: CliRunner,
    sdk: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    subcommand: str,
    subcommand_args: list[str],
) -> None:
    """Verify all 9 export subcommands accept --no-interactive after subcommand and suppress spinners."""
    import io
    import os
    import sys

    from imednet.cli.utils.terminal import supports_live_status

    class _FakeTTYErr(io.StringIO):
        def isatty(self) -> bool:
            return True

    help_res = runner.invoke(cli.app, ["export", subcommand, "--help"])
    assert help_res.exit_code == 0
    assert "--no-interactive" in help_res.stdout

    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("IMEDNET_NON_INTERACTIVE", raising=False)
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: object())

    sdk.sinks.MongoDbSinkConfig = MongoDbSinkConfig
    sdk.sinks.Neo4jSinkConfig = Neo4jSinkConfig
    sdk.sinks.SnowflakeSinkConfig = SnowflakeSinkConfig

    observed_live_status: list[bool] = []

    def _record_env(*_args: object, **_kwargs: object) -> None:
        observed_live_status.append(supports_live_status(sys.stderr))

    for export_fn_name in (
        "export_to_parquet",
        "export_to_csv",
        "export_to_excel",
        "export_to_json",
        "export_to_duckdb",
        "export_to_sql",
        "export_to_sql_by_form",
        "export_to_long_sql",
    ):
        spy = MagicMock(side_effect=_record_env)
        monkeypatch.setattr(export_mod, export_fn_name, spy)
        monkeypatch.setattr(cli, export_fn_name, spy)

    sdk.sinks.export_to_mongodb = MagicMock(side_effect=_record_env)
    sdk.sinks.export_to_neo4j = MagicMock(side_effect=_record_env)
    sdk.sinks.export_to_snowflake = MagicMock(side_effect=_record_env)

    tty_err = _FakeTTYErr()
    old_err = sys.stderr
    try:
        sys.stderr = tty_err
        out_buf = io.StringIO()
        from contextlib import redirect_stdout

        with redirect_stdout(out_buf):
            cli.app(["export", subcommand, *subcommand_args, "--no-interactive"])
    finally:
        sys.stderr = old_err

    err_text = tty_err.getvalue()
    assert observed_live_status == [False]
    assert "\x1b[?25l" not in err_text
    assert "\x1b[?25h" not in err_text
    assert "IMEDNET_NON_INTERACTIVE" not in os.environ


def test_cli_export_json_hierarchical_honors_incremental_filters_ledger_and_quality_gate(
    runner: CliRunner,
    sdk: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify `imednet export json --hierarchical` applies streaming filters, ledger checkpoints, and quality gate."""
    import json
    from datetime import UTC, datetime

    from imednet.models.forms import Form
    from imednet.models.intervals import FormSummary, Interval
    from imednet.models.records import Record
    from imednet.models.variables import Variable
    from imednet_workflows.state_ledger import FileStateProvider

    vars_list = [
        Variable(
            variable_name="SCORE", label="Score", variable_type="int", form_id=10, form_key="F_VS"
        )
    ]
    forms_list = [
        Form(
            form_id=10,
            form_key="F_VS",
            form_name="Vital Signs",
            form_type="Standard",
            date_created="2026-01-01T00:00:00Z",
            date_modified="2026-01-01T00:00:00Z",
        )
    ]
    intervals_list = [
        Interval(
            interval_id=1,
            interval_name="V1",
            interval_sequence=1,
            interval_description="V1",
            interval_group_name="G1",
            date_created="2026-01-01T00:00:00Z",
            date_modified="2026-01-01T00:00:00Z",
            forms=[FormSummary(form_id=10, form_key="F_VS", form_name="Vital Signs")],
        )
    ]
    sdk.get_variables.return_value = vars_list
    sdk.variables.list.return_value = vars_list
    sdk.get_forms.return_value = forms_list
    sdk.forms.list.return_value = forms_list
    sdk.get_intervals.return_value = intervals_list

    r1 = Record(
        record_id=1,
        study_key="S_CLI",
        subject_key="SUBJ-1",
        visit_id=1,
        form_id=10,
        form_key="F_VS",
        record_status="Complete",
        date_created=datetime(2026, 6, 1, tzinfo=UTC),
        date_modified=datetime(2026, 6, 1, 10, 0, tzinfo=UTC),
        record_data={"SCORE": 85},
    )
    r2_filtered_out = Record(
        record_id=2,
        study_key="S_CLI",
        subject_key="SUBJ-2",
        visit_id=1,
        form_id=10,
        form_key="F_VS",
        record_status="Complete",
        date_created=datetime(2026, 6, 1, tzinfo=UTC),
        date_modified=datetime(2026, 6, 1, 10, 5, tzinfo=UTC),
        record_data={"SCORE": 20},
    )
    seen_calls: list[dict[str, object]] = []

    def _matches_subj1(call_kw: dict[str, object]) -> bool:
        for key in ("subject_key", "subjectKey"):
            val = call_kw.get(key)
            if val in {"SUBJ-1", ("==", "SUBJ-1"), ("=", "SUBJ-1")}:
                return True
        return "subjectKey==SUBJ-1" in str(call_kw.get("filter", ""))

    def _list_records(**kw: object) -> object:
        seen_calls.append(dict(kw))
        rdf = str(kw.get("record_data_filter", "") or "")
        rows = [r1, r2_filtered_out]
        if _matches_subj1(dict(kw)):
            rows = [r for r in rows if r.subject_key == "SUBJ-1"]
        if "SCORE>=50" in rdf:
            rows = [r for r in rows if int((r.record_data or {}).get("SCORE", 0)) >= 50]
        return iter([r.model_copy(deep=True) for r in rows])

    sdk.records.list.side_effect = _list_records
    monkeypatch.setattr(cli, "export_to_json", export_mod.export_to_json)

    out_file = tmp_path / "cli_hier.json"
    ledger_file = tmp_path / "ledger.json"

    res1 = runner.invoke(
        cli.app,
        [
            "export",
            "json",
            "S_CLI",
            str(out_file),
            "--hierarchical",
            "--incremental",
            "--ledger-path",
            str(ledger_file),
            "--since",
            "2026-06-01T00:00:00Z",
            "--filter",
            "subjectKey==SUBJ-1",
            "--record-data-filter",
            "SCORE>=50",
            "--quality-gate",
            "--min-readiness-score",
            "0.0",
        ],
    )
    assert res1.exit_code == 0, res1.output
    data1 = json.loads(out_file.read_text(encoding="utf-8"))
    assert len(data1) == 1
    assert data1[0]["subject_key"] == "SUBJ-1"
    assert data1[0]["visits"][0]["forms"][0]["records"][0]["recordId"] == 1
    assert any(
        _matches_subj1(c)
        and (
            isinstance(c.get("dateModified"), tuple) or "dateModified>=" in str(c.get("filter", ""))
        )
        and c.get("record_data_filter") == "SCORE>=50"
        for c in seen_calls
    ), f"Unexpected SDK list calls: {seen_calls}"

    provider = FileStateProvider(str(ledger_file))
    assert provider.get_last_timestamp("S_CLI", "json_hierarchical") == datetime(
        2026, 6, 1, 10, 0, tzinfo=UTC
    )

    # Zero-delta incremental CLI rerun preserves existing hierarchical archive
    sdk.records.list.side_effect = lambda **_kw: iter([])
    res2 = runner.invoke(
        cli.app,
        [
            "export",
            "json",
            "S_CLI",
            str(out_file),
            "--hierarchical",
            "--incremental",
            "--ledger-path",
            str(ledger_file),
        ],
    )
    assert res2.exit_code == 0, res2.output
    data2 = json.loads(out_file.read_text(encoding="utf-8"))
    assert len(data2) == 1
    assert data2[0]["visits"][0]["forms"][0]["records"][0]["recordId"] == 1


def test_cli_export_neo4j_password_resolution_precedence_and_guards(
    runner: CliRunner,
    sdk: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify Neo4j password precedence (--password-stdin > env > getpass), deprecation, and guards."""
    import io
    import sys

    from imednet.errors import ExportError

    monkeypatch.setattr("importlib.util.find_spec", lambda name: object())
    sdk.sinks.Neo4jSinkConfig = Neo4jSinkConfig
    monkeypatch.delenv("IMEDNET_NEO4J_PASSWORD", raising=False)
    monkeypatch.delenv("IMEDNET_NON_INTERACTIVE", raising=False)

    # 1. --password-stdin takes precedence over IMEDNET_NEO4J_PASSWORD
    monkeypatch.setenv("IMEDNET_NEO4J_PASSWORD", "env-neo4j-pw")  # pragma: allowlist secret
    monkeypatch.setattr(sys, "stdin", io.StringIO("stdin-neo4j-pw\n"))
    res_stdin = runner.invoke(
        cli.app,
        ["export", "neo4j", "STUDY", "bolt://localhost:7687", "neo4j", "--password-stdin"],
    )
    assert res_stdin.exit_code == 0, res_stdin.output
    assert sdk.sinks.export_to_neo4j.call_args.kwargs["config"].auth == ("neo4j", "stdin-neo4j-pw")

    # 2. IMEDNET_NEO4J_PASSWORD used when positional password and --password-stdin are omitted
    sdk.sinks.export_to_neo4j.reset_mock()
    res_env = runner.invoke(
        cli.app,
        ["export", "neo4j", "--study-key", "STUDY", "bolt://localhost:7687", "neo4j"],
    )
    assert res_env.exit_code == 0, res_env.output
    assert sdk.sinks.export_to_neo4j.call_args.kwargs["config"].auth == ("neo4j", "env-neo4j-pw")

    # 3. getpass fallback when neither stdin nor env var is set
    monkeypatch.delenv("IMEDNET_NEO4J_PASSWORD", raising=False)
    sdk.sinks.export_to_neo4j.reset_mock()
    getpass_mock = MagicMock(return_value="prompt-neo4j-pw")
    monkeypatch.setattr("getpass.getpass", getpass_mock)
    res_prompt = runner.invoke(
        cli.app,
        ["export", "neo4j", "STUDY", "bolt://localhost:7687", "neo4j"],
    )
    assert res_prompt.exit_code == 0, res_prompt.output
    getpass_mock.assert_called_once()
    assert sdk.sinks.export_to_neo4j.call_args.kwargs["config"].auth == ("neo4j", "prompt-neo4j-pw")

    # 4. --no-interactive and IMEDNET_NON_INTERACTIVE=1 never invoke getpass and exit 2
    getpass_mock.reset_mock()
    res_no_int = runner.invoke(
        cli.app,
        ["export", "neo4j", "STUDY", "bolt://localhost:7687", "neo4j", "--no-interactive"],
    )
    assert res_no_int.exit_code == 2
    assert "IMEDNET_NEO4J_PASSWORD" in res_no_int.stderr
    getpass_mock.assert_not_called()

    monkeypatch.setenv("IMEDNET_NON_INTERACTIVE", "1")
    res_env_no_int = runner.invoke(
        cli.app,
        ["export", "neo4j", "STUDY", "bolt://localhost:7687", "neo4j"],
    )
    assert res_env_no_int.exit_code == 2
    assert "--password-stdin" in res_env_no_int.stderr
    getpass_mock.assert_not_called()
    monkeypatch.delenv("IMEDNET_NON_INTERACTIVE", raising=False)

    # 5. Combining --password-stdin with positional password exits 2
    res_conflict = runner.invoke(
        cli.app,
        [
            "export",
            "neo4j",
            "STUDY",
            "bolt://localhost:7687",
            "neo4j",
            "legacy-pw",
            "--password-stdin",
        ],
    )
    assert res_conflict.exit_code == 2
    assert "Cannot combine --password-stdin" in res_conflict.stderr

    # 6. Deprecated positional password warns on stderr and redacts secret from error logs
    sdk.sinks.export_to_neo4j.reset_mock()
    res_legacy = runner.invoke(
        cli.app,
        ["export", "neo4j", "--study-key", "STUDY", "bolt://localhost:7687", "neo4j", "legacy-pw"],
    )
    assert res_legacy.exit_code == 0, res_legacy.output
    assert "deprecated" in res_legacy.stderr.lower()
    assert sdk.sinks.export_to_neo4j.call_args.kwargs["config"].auth == ("neo4j", "legacy-pw")

    sdk.sinks.export_to_neo4j.side_effect = ExportError(
        "Neo4j auth failed for secret-pos-pw-999"  # pragma: allowlist secret
    )
    res_err = runner.invoke(
        cli.app,
        ["export", "neo4j", "STUDY", "bolt://localhost:7687", "neo4j", "secret-pos-pw-999"],
    )
    assert res_err.exit_code == 1
    assert "secret-pos-pw-999" not in res_err.stderr
    assert "********" in res_err.stderr


def test_cli_export_snowflake_password_resolution_precedence_and_guards(
    runner: CliRunner,
    sdk: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify Snowflake password precedence, 7-arg and legacy 8-arg forms, deprecation, and guards."""
    import io
    import sys

    from imednet.errors import ExportError

    monkeypatch.setattr("importlib.util.find_spec", lambda name: object())
    sdk.sinks.SnowflakeSinkConfig = SnowflakeSinkConfig
    monkeypatch.delenv("IMEDNET_SNOWFLAKE_PASSWORD", raising=False)
    monkeypatch.delenv("IMEDNET_NON_INTERACTIVE", raising=False)

    # 1. --password-stdin takes precedence over IMEDNET_SNOWFLAKE_PASSWORD (7-arg form)
    monkeypatch.setenv("IMEDNET_SNOWFLAKE_PASSWORD", "env-sf-pw")  # pragma: allowlist secret
    monkeypatch.setattr(sys, "stdin", io.StringIO("stdin-sf-pw\n"))
    res_stdin = runner.invoke(
        cli.app,
        [
            "export",
            "snowflake",
            "STUDY",
            "acct",
            "sfuser",
            "DB",
            "PUBLIC",
            "WH",
            "STAGE",
            "TBL",
            "--password-stdin",
        ],
    )
    assert res_stdin.exit_code == 0, res_stdin.output
    cfg_stdin = sdk.sinks.export_to_snowflake.call_args.kwargs["config"]
    assert cfg_stdin.password == "stdin-sf-pw"  # pragma: allowlist secret
    assert cfg_stdin.database == "DB"
    assert cfg_stdin.table == "TBL"

    # 2. IMEDNET_SNOWFLAKE_PASSWORD with --study-key flag and 7 positionals
    sdk.sinks.export_to_snowflake.reset_mock()
    res_env = runner.invoke(
        cli.app,
        [
            "export",
            "snowflake",
            "--study-key",
            "STUDY",
            "acct",
            "sfuser",
            "DB",
            "PUBLIC",
            "WH",
            "STAGE",
            "TBL",
        ],
    )
    assert res_env.exit_code == 0, res_env.output
    assert (
        sdk.sinks.export_to_snowflake.call_args.kwargs["config"].password
        == "env-sf-pw"  # pragma: allowlist secret
    )

    # 3. getpass fallback
    monkeypatch.delenv("IMEDNET_SNOWFLAKE_PASSWORD", raising=False)
    sdk.sinks.export_to_snowflake.reset_mock()
    getpass_mock = MagicMock(return_value="prompt-sf-pw")
    monkeypatch.setattr("getpass.getpass", getpass_mock)
    res_prompt = runner.invoke(
        cli.app,
        ["export", "snowflake", "STUDY", "acct", "sfuser", "DB", "PUBLIC", "WH", "STAGE", "TBL"],
    )
    assert res_prompt.exit_code == 0, res_prompt.output
    getpass_mock.assert_called_once()
    assert (
        sdk.sinks.export_to_snowflake.call_args.kwargs["config"].password
        == "prompt-sf-pw"  # pragma: allowlist secret
    )

    # 4. --no-interactive exits 2 without calling getpass
    getpass_mock.reset_mock()
    res_no_int = runner.invoke(
        cli.app,
        [
            "export",
            "snowflake",
            "STUDY",
            "acct",
            "sfuser",
            "DB",
            "PUBLIC",
            "WH",
            "STAGE",
            "TBL",
            "--no-interactive",
        ],
    )
    assert res_no_int.exit_code == 2
    assert "IMEDNET_SNOWFLAKE_PASSWORD" in res_no_int.stderr
    getpass_mock.assert_not_called()

    # 5. Legacy 8-arg form with --study-key warns on stderr and redacts errors
    sdk.sinks.export_to_snowflake.reset_mock()
    res_legacy_flag = runner.invoke(
        cli.app,
        [
            "export",
            "snowflake",
            "--study-key",
            "STUDY",
            "acct",
            "sfuser",
            "legacy-sf-pw",
            "DB",
            "PUBLIC",
            "WH",
            "STAGE",
            "TBL",
        ],
    )
    assert res_legacy_flag.exit_code == 0, res_legacy_flag.output
    assert "deprecated" in res_legacy_flag.stderr.lower()
    cfg_legacy = sdk.sinks.export_to_snowflake.call_args.kwargs["config"]
    assert cfg_legacy.password == "legacy-sf-pw"  # pragma: allowlist secret
    assert cfg_legacy.database == "DB"
    assert cfg_legacy.table == "TBL"

    sdk.sinks.export_to_snowflake.side_effect = ExportError(
        "Snowflake error leaking sf-secret-pos-888"  # pragma: allowlist secret
    )
    res_err = runner.invoke(
        cli.app,
        [
            "export",
            "snowflake",
            "STUDY",
            "acct",
            "sfuser",
            "sf-secret-pos-888",
            "DB",
            "PUBLIC",
            "WH",
            "STAGE",
            "TBL",
        ],
    )
    assert res_err.exit_code == 1
    assert "sf-secret-pos-888" not in res_err.stderr
    assert "********" in res_err.stderr


def test_cli_export_sql_connection_string_resolution_precedence_and_guards(
    runner: CliRunner,
    sdk: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify SQL connection string precedence (--connection-string-stdin > env > getpass), deprecation, and guards."""
    import io
    import sys

    from imednet.errors import ExportError

    monkeypatch.setattr("importlib.util.find_spec", lambda name: object())
    export_to_sql_mock = MagicMock(return_value=3)
    monkeypatch.setattr(cli, "export_to_sql", export_to_sql_mock)
    monkeypatch.delenv("IMEDNET_SQL_CONNECTION_STRING", raising=False)
    monkeypatch.delenv("IMEDNET_NON_INTERACTIVE", raising=False)

    # 1. --connection-string-stdin takes precedence over IMEDNET_SQL_CONNECTION_STRING
    monkeypatch.setenv(
        "IMEDNET_SQL_CONNECTION_STRING",
        "postgresql://user:env-sql-pw@localhost/db",  # pragma: allowlist secret
    )
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO("postgresql://user:stdin-sql-pw@localhost/db\n"),  # pragma: allowlist secret
    )
    res_stdin = runner.invoke(
        cli.app,
        [
            "export",
            "sql",
            "STUDY",
            "records_tbl",
            "--single-table",
            "--connection-string-stdin",
        ],
    )
    assert res_stdin.exit_code == 0, res_stdin.output
    assert export_to_sql_mock.call_args.args == (
        sdk,
        "STUDY",
        "records_tbl",
        "postgresql://user:stdin-sql-pw@localhost/db",  # pragma: allowlist secret
    )

    # 2. IMEDNET_SQL_CONNECTION_STRING used with --study-key when positional and stdin are omitted
    export_to_sql_mock.reset_mock()
    res_env = runner.invoke(
        cli.app,
        ["export", "sql", "--study-key", "STUDY", "records_tbl", "--single-table"],
    )
    assert res_env.exit_code == 0, res_env.output
    assert export_to_sql_mock.call_args.args == (
        sdk,
        "STUDY",
        "records_tbl",
        "postgresql://user:env-sql-pw@localhost/db",  # pragma: allowlist secret
    )

    # 3. getpass fallback when neither stdin nor env var is set
    monkeypatch.delenv("IMEDNET_SQL_CONNECTION_STRING", raising=False)
    export_to_sql_mock.reset_mock()
    getpass_mock = MagicMock(
        return_value="postgresql://user:prompt-sql-pw@localhost/db"  # pragma: allowlist secret
    )
    monkeypatch.setattr("getpass.getpass", getpass_mock)
    res_prompt = runner.invoke(
        cli.app,
        ["export", "sql", "STUDY", "records_tbl", "--single-table"],
    )
    assert res_prompt.exit_code == 0, res_prompt.output
    getpass_mock.assert_called_once()
    assert export_to_sql_mock.call_args.args == (
        sdk,
        "STUDY",
        "records_tbl",
        "postgresql://user:prompt-sql-pw@localhost/db",  # pragma: allowlist secret
    )

    # 4. --no-interactive and IMEDNET_NON_INTERACTIVE=1 never invoke getpass and exit 2
    getpass_mock.reset_mock()
    res_no_int = runner.invoke(
        cli.app,
        ["export", "sql", "STUDY", "records_tbl", "--single-table", "--no-interactive"],
    )
    assert res_no_int.exit_code == 2
    assert "IMEDNET_SQL_CONNECTION_STRING" in res_no_int.stderr
    getpass_mock.assert_not_called()

    monkeypatch.setenv("IMEDNET_NON_INTERACTIVE", "1")
    res_env_no_int = runner.invoke(
        cli.app,
        ["export", "sql", "STUDY", "records_tbl", "--single-table"],
    )
    assert res_env_no_int.exit_code == 2
    assert "--connection-string-stdin" in res_env_no_int.stderr
    getpass_mock.assert_not_called()
    monkeypatch.delenv("IMEDNET_NON_INTERACTIVE", raising=False)

    # 5. Combining --connection-string-stdin with positional connection_string exits 2
    res_conflict = runner.invoke(
        cli.app,
        [
            "export",
            "sql",
            "STUDY",
            "records_tbl",
            "postgresql://user:legacy-sql-pw@localhost/db",  # pragma: allowlist secret
            "--connection-string-stdin",
        ],
    )
    assert res_conflict.exit_code == 2
    assert "Cannot combine --connection-string-stdin" in res_conflict.stderr

    # 6. Deprecated positional connection_string with --study-key warns on stderr
    export_to_sql_mock.reset_mock()
    res_legacy = runner.invoke(
        cli.app,
        [
            "export",
            "sql",
            "--study-key",
            "STUDY",
            "records_tbl",
            "postgresql://user:legacy-sql-pw@localhost/db",  # pragma: allowlist secret
            "--single-table",
        ],
    )
    assert res_legacy.exit_code == 0, res_legacy.output
    assert "deprecated" in res_legacy.stderr.lower()
    assert export_to_sql_mock.call_args.args == (
        sdk,
        "STUDY",
        "records_tbl",
        "postgresql://user:legacy-sql-pw@localhost/db",  # pragma: allowlist secret
    )

    # 7. Runtime error redacts both full connection string and embedded URL password
    export_to_sql_mock.side_effect = ExportError(
        "SQL connect failed for postgresql://user:sql-secret-999@localhost/db "  # pragma: allowlist secret
        "(password sql-secret-999 rejected)"
    )
    res_err = runner.invoke(
        cli.app,
        [
            "export",
            "sql",
            "STUDY",
            "records_tbl",
            "postgresql://user:sql-secret-999@localhost/db",  # pragma: allowlist secret
            "--single-table",
        ],
    )
    assert res_err.exit_code == 1
    assert (
        "postgresql://user:sql-secret-999@localhost/db"  # pragma: allowlist secret
        not in res_err.stderr
    )
    assert "sql-secret-999" not in res_err.stderr
    assert "********" in res_err.stderr


def test_cli_export_mongodb_uri_resolution_precedence_and_guards(
    runner: CliRunner,
    sdk: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify MongoDB URI precedence (--uri-stdin > env > getpass), legacy forms, deprecation, and guards."""
    import io
    import sys

    from imednet.errors import ExportError

    monkeypatch.setattr("importlib.util.find_spec", lambda name: object())
    sdk.sinks.MongoDbSinkConfig = MongoDbSinkConfig
    monkeypatch.delenv("IMEDNET_MONGODB_URI", raising=False)
    monkeypatch.delenv("IMEDNET_NON_INTERACTIVE", raising=False)

    # 1. --uri-stdin takes precedence over IMEDNET_MONGODB_URI (canonical 3-arg form)
    monkeypatch.setenv(
        "IMEDNET_MONGODB_URI",
        "mongodb://user:env-mongo-pw@localhost:27017",  # pragma: allowlist secret
    )
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO("mongodb://user:stdin-mongo-pw@localhost:27017\n"),  # pragma: allowlist secret
    )
    res_stdin = runner.invoke(
        cli.app,
        ["export", "mongodb", "STUDY", "clinical_db", "records_col", "--uri-stdin"],
    )
    assert res_stdin.exit_code == 0, res_stdin.output
    cfg_stdin = sdk.sinks.export_to_mongodb.call_args.kwargs["config"]
    assert (
        cfg_stdin.uri == "mongodb://user:stdin-mongo-pw@localhost:27017"  # pragma: allowlist secret
    )
    assert cfg_stdin.database == "clinical_db"
    assert cfg_stdin.collection == "records_col"

    # 2. IMEDNET_MONGODB_URI with --study-key flag and 2 positionals
    sdk.sinks.export_to_mongodb.reset_mock()
    res_env = runner.invoke(
        cli.app,
        ["export", "mongodb", "--study-key", "STUDY", "clinical_db", "records_col"],
    )
    assert res_env.exit_code == 0, res_env.output
    cfg_env = sdk.sinks.export_to_mongodb.call_args.kwargs["config"]
    assert cfg_env.uri == "mongodb://user:env-mongo-pw@localhost:27017"  # pragma: allowlist secret
    assert cfg_env.database == "clinical_db"
    assert cfg_env.collection == "records_col"

    # 3. getpass fallback when neither stdin nor env var is set
    monkeypatch.delenv("IMEDNET_MONGODB_URI", raising=False)
    sdk.sinks.export_to_mongodb.reset_mock()
    getpass_mock = MagicMock(
        return_value="mongodb://user:prompt-mongo-pw@localhost:27017"  # pragma: allowlist secret
    )
    monkeypatch.setattr("getpass.getpass", getpass_mock)
    res_prompt = runner.invoke(
        cli.app,
        ["export", "mongodb", "STUDY", "clinical_db", "records_col"],
    )
    assert res_prompt.exit_code == 0, res_prompt.output
    getpass_mock.assert_called_once()
    assert (
        sdk.sinks.export_to_mongodb.call_args.kwargs["config"].uri
        == "mongodb://user:prompt-mongo-pw@localhost:27017"  # pragma: allowlist secret
    )

    # 4. --no-interactive and IMEDNET_NON_INTERACTIVE=1 exit 2 without invoking getpass
    getpass_mock.reset_mock()
    res_no_int = runner.invoke(
        cli.app,
        ["export", "mongodb", "STUDY", "clinical_db", "records_col", "--no-interactive"],
    )
    assert res_no_int.exit_code == 2
    assert "IMEDNET_MONGODB_URI" in res_no_int.stderr
    getpass_mock.assert_not_called()

    monkeypatch.setenv("IMEDNET_NON_INTERACTIVE", "1")
    res_env_no_int = runner.invoke(
        cli.app,
        ["export", "mongodb", "STUDY", "clinical_db", "records_col"],
    )
    assert res_env_no_int.exit_code == 2
    assert "--uri-stdin" in res_env_no_int.stderr
    getpass_mock.assert_not_called()
    monkeypatch.delenv("IMEDNET_NON_INTERACTIVE", raising=False)

    # 5. Combining --uri-stdin with positional URI exits 2
    res_conflict = runner.invoke(
        cli.app,
        [
            "export",
            "mongodb",
            "STUDY",
            "mongodb://user:legacy-mongo-pw@localhost:27017",  # pragma: allowlist secret
            "clinical_db",
            "records_col",
            "--uri-stdin",
        ],
    )
    assert res_conflict.exit_code == 2
    assert "Cannot combine --uri-stdin" in res_conflict.stderr

    # 6. Legacy 3-arg form with --study-key warns on stderr
    sdk.sinks.export_to_mongodb.reset_mock()
    res_legacy_flag = runner.invoke(
        cli.app,
        [
            "export",
            "mongodb",
            "--study-key",
            "STUDY",
            "mongodb://user:legacy-mongo-pw@localhost:27017",  # pragma: allowlist secret
            "clinical_db",
            "records_col",
        ],
    )
    assert res_legacy_flag.exit_code == 0, res_legacy_flag.output
    assert "deprecated" in res_legacy_flag.stderr.lower()
    cfg_legacy = sdk.sinks.export_to_mongodb.call_args.kwargs["config"]
    assert (
        cfg_legacy.uri
        == "mongodb://user:legacy-mongo-pw@localhost:27017"  # pragma: allowlist secret
    )
    assert cfg_legacy.database == "clinical_db"
    assert cfg_legacy.collection == "records_col"

    # 7. Legacy 4-arg form redacts both full URI and embedded URL password on error
    sdk.sinks.export_to_mongodb.side_effect = ExportError(
        "MongoDB auth failed for mongodb://user:mongo-secret-888@localhost:27017 "  # pragma: allowlist secret
        "(password mongo-secret-888 rejected)"
    )
    res_err = runner.invoke(
        cli.app,
        [
            "export",
            "mongodb",
            "STUDY",
            "mongodb://user:mongo-secret-888@localhost:27017",  # pragma: allowlist secret
            "clinical_db",
            "records_col",
        ],
    )
    assert res_err.exit_code == 1
    assert (
        "mongodb://user:mongo-secret-888@localhost:27017"  # pragma: allowlist secret
        not in res_err.stderr
    )
    assert "mongo-secret-888" not in res_err.stderr
    assert "********" in res_err.stderr


@pytest.mark.parametrize(
    "subcommand",
    [
        "parquet",
        "csv",
        "excel",
        "json",
        "odm",
        "dataset-json",
        "duckdb",
        "sql",
        "mongodb",
        "neo4j",
        "snowflake",
    ],
)
def test_cli_export_all_11_subcommands_expose_allow_schema_errors(
    runner: CliRunner, subcommand: str
) -> None:
    """All 11 CLI export subcommands expose --allow-schema-errors in --help."""
    result = runner.invoke(cli.app, ["export", subcommand, "--help"])
    assert result.exit_code == 0
    assert "--allow-schema-errors" in result.stdout


def test_cli_export_allow_schema_errors_passthrough(
    runner: CliRunner, sdk: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify --allow-schema-errors forwards allow_schema_errors=True to tabular and sink exports."""
    sdk.sinks.MongoDbSinkConfig = MongoDbSinkConfig
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: object())

    csv_func = MagicMock()
    monkeypatch.setattr(export_mod, "export_to_csv", csv_func)
    monkeypatch.setattr(cli, "export_to_csv", export_mod.export_to_csv)

    res_csv = runner.invoke(
        cli.app,
        [
            "export",
            "csv",
            "STUDY",
            "out.csv",
            "--quality-gate",
            "--min-readiness-score",
            "80",
            "--allow-schema-errors",
        ],
    )
    assert res_csv.exit_code == 0, res_csv.output
    assert "Warning:" not in res_csv.stderr
    csv_func.assert_called_once_with(
        sdk,
        "STUDY",
        "out.csv",
        use_labels_as_columns=False,
        quality_gate_enabled=True,
        min_schema_readiness_score=80.0,
        allow_schema_errors=True,
    )

    res_mongo = runner.invoke(
        cli.app,
        [
            "export",
            "mongodb",
            "STUDY",
            "mongodb://localhost:27017",
            "db",
            "col",
            "--quality-gate",
            "--allow-schema-errors",
        ],
    )
    assert res_mongo.exit_code == 0, res_mongo.output
    cfg_mongo = sdk.sinks.export_to_mongodb.call_args.kwargs["config"]
    assert cfg_mongo.quality_gate_enabled is True
    assert cfg_mongo.allow_schema_errors is True


@pytest.mark.parametrize("bad_score", ["-5", "-0.1", "100.1", "150", "nan", "inf", "-inf"])
def test_cli_export_min_readiness_score_rejects_invalid_bounds(
    runner: CliRunner,
    sdk: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    bad_score: str,
) -> None:
    """Passing out-of-range or non-finite --min-readiness-score exits with code 1."""
    csv_func = MagicMock()
    monkeypatch.setattr(export_mod, "export_to_csv", csv_func)
    monkeypatch.setattr(cli, "export_to_csv", export_mod.export_to_csv)

    res = runner.invoke(
        cli.app,
        [
            "export",
            "csv",
            "STUDY",
            "out.csv",
            "--quality-gate",
            f"--min-readiness-score={bad_score}",
        ],
    )
    assert res.exit_code == 1
    assert "--min-readiness-score must be a finite number between 0 and 100" in res.stderr
    csv_func.assert_not_called()


def test_cli_export_warns_when_quality_gate_flags_passed_without_quality_gate(
    runner: CliRunner,
    sdk: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Emit a stderr warning when --min-readiness-score, --schema, or --allow-schema-errors is used without --quality-gate."""
    csv_func = MagicMock()
    monkeypatch.setattr(export_mod, "export_to_csv", csv_func)
    monkeypatch.setattr(cli, "export_to_csv", export_mod.export_to_csv)

    res_score = runner.invoke(
        cli.app,
        ["export", "csv", "STUDY", "out.csv", "--min-readiness-score", "80"],
    )
    assert res_score.exit_code == 0
    assert "Warning: --min-readiness-score has no effect unless --quality-gate is enabled." in (
        res_score.stderr
    )

    dd_path = tmp_path / "dd.json"
    dd_path.write_text('{"forms": []}', encoding="utf-8")
    res_combo = runner.invoke(
        cli.app,
        [
            "export",
            "csv",
            "STUDY",
            "out.csv",
            "--no-quality-gate",
            "--min-readiness-score",
            "0",
            "--schema",
            str(dd_path),
            "--allow-schema-errors",
        ],
    )
    assert res_combo.exit_code == 0
    assert (
        "Warning: --min-readiness-score, --schema, --allow-schema-errors "
        "have no effect unless --quality-gate is enabled." in res_combo.stderr
    )


def test_cli_export_simulation_quality_gate_drop_warning_and_override(
    runner: CliRunner,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """End-to-end simulation CSV export warns on hard-error drops and exports when --allow-schema-errors is set."""
    import json
    import logging

    from imednet.datadict import DataDictionary
    from imednet.datadict import Form as DDForm
    from imednet.datadict import Variable as DDVariable

    dd = DataDictionary(
        forms=[
            DDForm(
                formKey="DM",
                formName="Demographics",
                variables=[
                    DDVariable(
                        variableName="STRICT_REQUIRED_MISSING",
                        variableType="Integer",
                        required="Yes",
                    )
                ],
            )
        ]
    )
    dd_path = tmp_path / "dd.json"
    dd_path.write_text(json.dumps(dd.model_dump(by_alias=True)), encoding="utf-8")

    out_blocked = tmp_path / "blocked.csv"
    with caplog.at_level(logging.WARNING, logger="imednet.integrations.sink_base"):
        res_blocked = runner.invoke(
            cli.app,
            [
                "--simulation",
                "export",
                "csv",
                "STUDY",
                str(out_blocked),
                "--quality-gate",
                "--min-readiness-score",
                "0",
                "--schema",
                str(dd_path),
            ],
        )
    assert res_blocked.exit_code == 0, res_blocked.output
    assert any(
        "Quality gate dropped" in rec.getMessage() and "--allow-schema-errors" in rec.getMessage()
        for rec in caplog.records
        if rec.levelno == logging.WARNING
    ), [rec.getMessage() for rec in caplog.records]

    out_allowed = tmp_path / "allowed.csv"
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="imednet.integrations.sink_base"):
        res_allowed = runner.invoke(
            cli.app,
            [
                "--simulation",
                "export",
                "csv",
                "STUDY",
                str(out_allowed),
                "--quality-gate",
                "--min-readiness-score",
                "0",
                "--schema",
                str(dd_path),
                "--allow-schema-errors",
            ],
        )
    assert res_allowed.exit_code == 0, res_allowed.output
    assert out_allowed.exists()
    assert len(out_allowed.read_text(encoding="utf-8").strip().splitlines()) >= 2


@pytest.mark.parametrize("bad_score", ["-5", "-0.1", "100.1", "150", "nan", "inf", "-inf"])
def test_cli_export_min_standards_score_rejects_invalid_bounds(
    runner: CliRunner,
    sdk: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    bad_score: str,
) -> None:
    """Passing out-of-range or non-finite --min-standards-score exits with code 1."""
    csv_func = MagicMock()
    monkeypatch.setattr(export_mod, "export_to_csv", csv_func)
    monkeypatch.setattr(cli, "export_to_csv", export_mod.export_to_csv)

    res = runner.invoke(
        cli.app,
        [
            "export",
            "csv",
            "STUDY",
            "out.csv",
            f"--min-standards-score={bad_score}",
        ],
    )
    assert res.exit_code == 1
    assert "--min-standards-score must be a finite number between 0 and 100" in res.stderr
    csv_func.assert_not_called()


def test_cli_export_warns_when_allow_standards_errors_passed_without_min_standards_score(
    runner: CliRunner,
    sdk: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Emit a stderr warning when --allow-standards-errors is used without --min-standards-score."""
    csv_func = MagicMock()
    monkeypatch.setattr(export_mod, "export_to_csv", csv_func)
    monkeypatch.setattr(cli, "export_to_csv", export_mod.export_to_csv)

    res_inactive = runner.invoke(
        cli.app,
        ["export", "csv", "STUDY", "out.csv", "--allow-standards-errors"],
    )
    assert res_inactive.exit_code == 0
    assert (
        "Warning: --allow-standards-errors has no effect unless --min-standards-score is set."
        in res_inactive.stderr
    )
    csv_func.assert_called_once()

    csv_func.reset_mock()
    res_active = runner.invoke(
        cli.app,
        [
            "export",
            "csv",
            "STUDY",
            "out.csv",
            "--min-standards-score",
            "0",
            "--allow-standards-errors",
        ],
    )
    assert res_active.exit_code == 0
    assert "has no effect unless --min-standards-score is set" not in res_active.stderr
    csv_func.assert_called_once()
