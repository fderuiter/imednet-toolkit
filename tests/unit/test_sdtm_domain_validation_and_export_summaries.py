"""Unit tests for SDTM domain validation and CLI stderr export completion summaries."""

from __future__ import annotations

import argparse
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import imednet.cli as cli_mod
from imednet.cli.export import setup_parser
from imednet.cli.utils import simulation_mode_context
from imednet.integrations.cdisc_export import export_to_dataset_json, export_to_odm
from imednet.integrations.export import (
    export_to_csv,
    export_to_duckdb,
    export_to_excel,
    export_to_json,
    export_to_long_sql,
    export_to_parquet,
    export_to_sql,
    export_to_sql_by_form,
)
from imednet.integrations.sink_base import SinkConfig
from imednet.models.sdtm import (
    SDTM_DOMAIN_SPECS,
    resolve_sdtm_domain,
    validate_sdtm_domain,
)
from imednet.sdk import ImednetSDK

SUPPORTED_CODES = ("AE", "CM", "DD", "DE", "DM", "DV", "EX", "LB", "MH", "VS")


def _run_export_cli(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(prog="imednet")
    sub = parser.add_subparsers(dest="group")
    setup_parser(sub)
    args = parser.parse_args(["export", *argv])
    args.func(args)


# ---------------------------------------------------------------------------
# Requirement 1: Shared validate_sdtm_domain helper
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("code", SUPPORTED_CODES)
def test_validate_sdtm_domain_accepts_all_10_supported_codes_case_insensitively(code: str) -> None:
    assert validate_sdtm_domain(code) == code
    assert validate_sdtm_domain(code.lower()) == code
    assert validate_sdtm_domain(f"  {code.lower()}  ") == code


@pytest.mark.parametrize(
    ("alias", "expected"),
    [
        ("pd", "DV"),
        ("PD", "DV"),
        ("Protocol Deviations", "DV"),
        ("vital signs", "VS"),
        ("conmeds", "CM"),
        ("demographics", "DM"),
    ],
)
def test_validate_sdtm_domain_preserves_aliases(alias: str, expected: str) -> None:
    assert validate_sdtm_domain(alias) == expected


def test_validate_sdtm_domain_rejects_unknown_and_lists_all_10_supported_codes() -> None:
    with pytest.raises(ValueError) as exc_info:
        validate_sdtm_domain("INVALID_DOMAIN")
    msg = str(exc_info.value)
    assert "INVALID_DOMAIN" in msg
    for code in sorted(SDTM_DOMAIN_SPECS):
        assert code in msg
    assert "allow_custom_sdtm_domain=True" in msg
    assert "--allow-custom-sdtm-domain" in msg


def test_validate_sdtm_domain_allow_custom_opt_in_and_invalid_inputs() -> None:
    assert validate_sdtm_domain("custom_dom", allow_custom=True) == "CUSTOMDOM"
    assert validate_sdtm_domain("xx", allow_custom=True) == "XX"

    with pytest.raises(ValueError, match="non-empty string"):
        validate_sdtm_domain("   ")
    with pytest.raises(ValueError, match="non-empty string"):
        validate_sdtm_domain(None)
    with pytest.raises(ValueError, match="at least one letter"):
        validate_sdtm_domain("---", allow_custom=True)
    with pytest.raises(ValueError, match="at least one letter"):
        validate_sdtm_domain("12345", allow_custom=True)


def test_resolve_sdtm_domain_remains_backward_compatible_for_form_inference() -> None:
    assert resolve_sdtm_domain("CUSTOM_FORM_1") == "CUSTOMFORM1"
    assert resolve_sdtm_domain("pd") == "DV"
    assert resolve_sdtm_domain(None) == "AE"


# ---------------------------------------------------------------------------
# Requirement 2 & 3: SinkConfig validation & allow_custom_sdtm_domain
# ---------------------------------------------------------------------------


def test_sink_config_rejects_unknown_sdtm_domain_unless_custom_allowed() -> None:
    with pytest.raises(ValueError) as exc_info:
        SinkConfig(study_key="DEMO", sdtm_domain="INVALID_DOMAIN")
    msg = str(exc_info.value)
    for code in SUPPORTED_CODES:
        assert code in msg

    custom_cfg = SinkConfig(
        study_key="DEMO",
        sdtm_domain="INVALID_DOMAIN",
        allow_custom_sdtm_domain=True,
    )
    assert custom_cfg.sdtm_domain == "INVALIDDOMAIN"
    assert custom_cfg.as_sdtm is True

    alias_cfg = SinkConfig(study_key="DEMO", sdtm_domain="pd")
    assert alias_cfg.sdtm_domain == "DV"
    assert alias_cfg.as_sdtm is True

    with pytest.raises(ValueError, match="allow_custom_sdtm_domain must be a boolean"):
        SinkConfig(study_key="DEMO", allow_custom_sdtm_domain="yes")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Requirement 4: Propagate integer record counts from export_to_* helpers
# ---------------------------------------------------------------------------


def test_export_to_helpers_return_integer_record_counts_in_simulation(tmp_path: Path) -> None:
    with simulation_mode_context(True):
        sdk = ImednetSDK(api_key="sim-key", security_key="sim-secret")

        csv_count = export_to_csv(sdk, "DEMO", tmp_path / "out.csv")
        pq_count = export_to_parquet(sdk, "DEMO", tmp_path / "out.parquet")
        xl_count = export_to_excel(sdk, "DEMO", tmp_path / "out.xlsx")
        json_count = export_to_json(sdk, "DEMO", tmp_path / "out.json")
        odm_count = export_to_odm(sdk, "DEMO", tmp_path / "out.xml")
        dsj_count = export_to_dataset_json(sdk, "DEMO", tmp_path / "dsj")
        ddb_count = export_to_duckdb(sdk, "DEMO", tmp_path / "out.duckdb", "records")
        sql_count = export_to_sql(sdk, "DEMO", "records", f"sqlite:///{tmp_path / 'single.db'}")
        sql_by_form_count = export_to_sql_by_form(
            sdk, "DEMO", f"sqlite:///{tmp_path / 'by_form.db'}"
        )
        long_sql_count = export_to_long_sql(
            sdk, "DEMO", "long_records", f"sqlite:///{tmp_path / 'long.db'}"
        )

        for count in (
            csv_count,
            pq_count,
            xl_count,
            json_count,
            odm_count,
            dsj_count,
            ddb_count,
            sql_count,
            sql_by_form_count,
            long_sql_count,
        ):
            assert isinstance(count, int)
            assert count > 0

        # Empty filter returns 0
        zero_count = export_to_csv(sdk, "DEMO", tmp_path / "empty.csv", form_whitelist=[])
        assert zero_count == 0


# ---------------------------------------------------------------------------
# Requirement 2, 3 & 5: CLI validation and stderr completion summaries
# ---------------------------------------------------------------------------


def test_cli_export_rejects_invalid_sdtm_domain_before_creating_file(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out_csv = tmp_path / "out.csv"
    with pytest.raises(SystemExit) as exc_info:
        _run_export_cli(
            [
                "csv",
                "DEMO",
                str(out_csv),
                "--sdtm-domain",
                "INVALID_DOMAIN",
                "--simulation",
                "--no-interactive",
            ]
        )
    assert exc_info.value.code == 1
    assert not out_csv.exists()
    captured = capsys.readouterr()
    assert captured.out == ""
    for code in SUPPORTED_CODES:
        assert code in captured.err


def test_cli_export_resolves_pd_alias_to_dv_and_emits_stderr_summary(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out_csv = tmp_path / "dv.csv"
    _run_export_cli(
        [
            "csv",
            "DEMO",
            str(out_csv),
            "--sdtm-domain",
            "pd",
            "--simulation",
            "--no-interactive",
        ]
    )
    assert out_csv.exists()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "CSV" in captured.err
    assert str(out_csv) in captured.err


def test_cli_export_allow_custom_sdtm_domain_flag_permits_custom_domain(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out_csv = tmp_path / "custom.csv"
    _run_export_cli(
        [
            "csv",
            "DEMO",
            str(out_csv),
            "--sdtm-domain",
            "CUSTOM_DOM",
            "--allow-custom-sdtm-domain",
            "--simulation",
            "--no-interactive",
        ]
    )
    assert out_csv.exists()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert str(out_csv) in captured.err


@pytest.mark.parametrize(
    ("subcommand", "extra_args", "patch_target", "expected_format", "expected_target"),
    [
        ("parquet", ["out.parquet"], "export_to_parquet", "Parquet", "out.parquet"),
        ("csv", ["out.csv"], "export_to_csv", "CSV", "out.csv"),
        ("excel", ["out.xlsx"], "export_to_excel", "Excel", "out.xlsx"),
        ("json", ["out.json"], "export_to_json", "JSON", "out.json"),
        ("odm", ["out.xml"], "export_to_odm", "CDISC ODM", "out.xml"),
        ("dataset-json", ["dsj_out"], "export_to_dataset_json", "Dataset-JSON", "dsj_out"),
        ("duckdb", ["records_tbl", "out.duckdb"], "export_to_duckdb", "DuckDB", "records_tbl"),
        (
            "sql",
            [
                "records_tbl",
                "postgresql://user:supersecret@localhost/db",  # pragma: allowlist secret
                "--single-table",
            ],
            "export_to_sql",
            "SQL",
            "table records_tbl",
        ),
        (
            "sql",
            ["records_tbl", "sqlite:///:memory:"],
            "export_to_sql_by_form",
            "SQL",
            "SQLite per-form tables",
        ),
        (
            "sql",
            [
                "long_tbl",
                "postgresql://user:supersecret@localhost/db",  # pragma: allowlist secret
                "--long-format",
            ],
            "export_to_long_sql",
            "SQL",
            "table long_tbl",
        ),
        (
            "mongodb",
            [
                "mongodb://user:supersecret@localhost:27017",  # pragma: allowlist secret
                "clinical_db",
                "records_col",
            ],
            "sinks.export_to_mongodb",
            "MongoDB",
            "clinical_db.records_col",
        ),
        (
            "neo4j",
            ["bolt://localhost:7687", "neo4j_user", "--database", "clinical_graph"],
            "sinks.export_to_neo4j",
            "Neo4j",
            "database clinical_graph",
        ),
        (
            "snowflake",
            ["acct", "sf_user", "SF_DB", "SF_SCHEMA", "SF_WH", "SF_STAGE", "SF_TABLE"],
            "sinks.export_to_snowflake",
            "Snowflake",
            "SF_DB.SF_SCHEMA.SF_TABLE",
        ),
    ],
)
@pytest.mark.parametrize("record_count", [7, 0])
def test_cli_export_all_11_handlers_emit_stderr_summary_with_zero_stdout(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    subcommand: str,
    extra_args: list[str],
    patch_target: str,
    expected_format: str,
    expected_target: str,
    record_count: int,
) -> None:
    fake_sinks = SimpleNamespace(
        MongoDbSinkConfig=MagicMock(return_value="mongo_cfg"),
        Neo4jSinkConfig=MagicMock(return_value="neo4j_cfg"),
        SnowflakeSinkConfig=MagicMock(return_value="sf_cfg"),
        export_to_mongodb=MagicMock(return_value=record_count),
        export_to_neo4j=MagicMock(return_value=record_count),
        export_to_snowflake=MagicMock(return_value=record_count),
    )
    fake_sdk = SimpleNamespace(sinks=fake_sinks)

    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", lambda: fake_sdk)
    monkeypatch.setattr("importlib.util.find_spec", lambda _name: object())
    monkeypatch.setenv("IMEDNET_NEO4J_PASSWORD", "neo4j-secret-pw")
    monkeypatch.setenv("IMEDNET_SNOWFLAKE_PASSWORD", "sf-secret-pw")

    if not patch_target.startswith("sinks."):
        monkeypatch.setattr(cli_mod, patch_target, MagicMock(return_value=record_count))

    resolved_args = [
        str(tmp_path / arg)
        if arg
        in {"out.parquet", "out.csv", "out.xlsx", "out.json", "out.xml", "dsj_out", "out.duckdb"}
        else arg
        for arg in extra_args
    ]
    _run_export_cli([subcommand, "DEMO", *resolved_args, "--no-interactive"])

    captured = capsys.readouterr()
    assert captured.out == ""
    err_lines = [line for line in captured.err.splitlines() if line.strip()]
    summary_lines = [line for line in err_lines if not line.startswith("Fetching ")]
    assert len(summary_lines) == 1
    summary = summary_lines[0]
    assert expected_format in summary
    assert expected_target in summary
    assert str(record_count) in summary
    if record_count == 0:
        assert summary.startswith("Warning:")
    else:
        assert summary.startswith("Exported 7 records")

    # Never leak secrets in stderr summaries
    assert "supersecret" not in summary
    assert "neo4j-secret-pw" not in summary
    assert "sf-secret-pw" not in summary
