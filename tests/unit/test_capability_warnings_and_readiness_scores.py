"""Tests for schema capability flags, capability warning propagation, empirical readiness scores, and quality gate schemas."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
import logging
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from imednet import cli
from imednet.datadict import (
    DataDictionary,
    load_from_api,
    load_from_cdisc_odm,
    load_from_csv,
    load_from_redcap,
)
from imednet.datadict.models import Form as DDForm
from imednet.datadict.models import Variable as DDVariable
from imednet.integrations.sink_base import (
    SinkConfig,
    apply_quality_gate,
    async_apply_quality_gate,
)
from imednet.models.forms import Form
from imednet.models.jobs import Job
from imednet.models.records import Record
from imednet.models.variables import Variable
from imednet.spi import validation as spi_validation
from imednet.utils.batch_coordinator import AsyncBatchCoordinator, BatchCoordinator
from imednet.validation.cache import (
    UNVERIFIED_SCHEMA_CONSTRAINTS_RULE_ID,
    AsyncSchemaCache,
    AsyncSchemaValidator,
    SchemaCache,
    SchemaCapabilities,
    SchemaValidator,
    ValidationSchemaProtocol,
    calculate_readiness_score,
    get_schema_capabilities,
    schema_enforces_required,
    validate_record_data,
)


def _invoke_cli(args: list[str]) -> tuple[int, str, str]:
    """Run ``cli.main(args)`` capturing exit code, stdout, and stderr."""
    out = io.StringIO()
    err = io.StringIO()
    exit_code = 0
    try:
        with redirect_stdout(out), redirect_stderr(err):
            cli.app(args)
    except SystemExit as exc:
        exit_code = int(exc.code) if isinstance(exc.code, int) else 0
    return exit_code, out.getvalue(), err.getvalue()


def _make_api_dm_variables(study_key: str = "STUDY_1") -> list[Variable]:
    """Build 7 API Variables for form F_DM with required=None (REST /variables contract)."""
    specs = [
        (1, "V_AGE", "Integer"),
        (2, "V_SEX", "Text"),
        (3, "V_RACE", "Text"),
        (4, "V_ETHNIC", "Text"),
        (5, "V_WEIGHT", "Float"),
        (6, "V_HEIGHT", "Float"),
        (7, "V_NOTES", "Text"),
    ]
    return [
        Variable(
            variable_id=vid,
            variable_name=vname,
            variable_type=vtype,
            form_id=10,
            form_key="F_DM",
            study_key=study_key,
            label=vname,
            required=None,
        )
        for vid, vname, vtype in specs
    ]


def _make_api_dm_form(study_key: str = "STUDY_1") -> Form:
    return Form(
        form_id=10,
        form_key="F_DM",
        form_name="Demographics",
        form_type="Enrollment",
        study_key=study_key,
        date_created="2026-01-01T00:00:00Z",
        date_modified="2026-01-01T00:00:00Z",
    )


def _write_offline_csv_dm_dir(tmp_path: Path) -> Path:
    """Create a 4-file offline CSV export for 7-variable form F_DM (4 required, 3 optional)."""
    csv_dir = tmp_path / "csv_dd"
    csv_dir.mkdir()
    (csv_dir / "FORMS.csv").write_text(
        "Form Key,Form Name,Form ID,Form Type\nF_DM,Demographics,10,Enrollment\n",
        encoding="utf-8",
    )
    (csv_dir / "QUESTIONS.csv").write_text(
        "Form Key,Variable Name,Label,Variable Type,Sequence,Required\n"
        "F_DM,V_AGE,Age,Integer,1,Yes\n"
        "F_DM,V_SEX,Sex,Text,2,Yes\n"
        "F_DM,V_RACE,Race,Text,3,Yes\n"
        "F_DM,V_ETHNIC,Ethnicity,Text,4,Yes\n"
        "F_DM,V_WEIGHT,Weight,Float,5,No\n"
        "F_DM,V_HEIGHT,Height,Float,6,No\n"
        "F_DM,V_NOTES,Notes,Text,7,No\n",
        encoding="utf-8",
    )
    (csv_dir / "CHOICES.csv").write_text(
        "Form Key,Variable Name,Choice Value,Choice Text\n",
        encoding="utf-8",
    )
    (csv_dir / "BUSINESS_LOGIC.csv").write_text(
        "Rule ID,Rule Name,Form,Rule Type,Logic\n",
        encoding="utf-8",
    )
    return csv_dir


def test_spi_validation_exports_capability_helpers() -> None:
    """SPI validation module exports capability types and helpers."""
    assert spi_validation.SchemaCapabilities is SchemaCapabilities
    assert (
        spi_validation.UNVERIFIED_SCHEMA_CONSTRAINTS_RULE_ID
        == UNVERIFIED_SCHEMA_CONSTRAINTS_RULE_ID
    )
    assert spi_validation.get_schema_capabilities is get_schema_capabilities
    assert spi_validation.schema_enforces_required is schema_enforces_required


@pytest.mark.asyncio
async def test_capability_flags_across_api_and_offline_loaders(tmp_path: Path) -> None:
    """API caches/dictionaries report all capability flags False; offline loaders report True."""
    dm_form = _make_api_dm_form("STUDY_API")
    dm_vars = _make_api_dm_variables("STUDY_API")

    # 1. BaseSchemaCache.refresh (sync)
    sync_cache = SchemaCache()
    forms_ep = MagicMock()
    forms_ep.list.return_value = [dm_form]
    vars_ep = MagicMock()
    vars_ep.list.return_value = dm_vars
    sync_cache.refresh(forms_ep, vars_ep, study_key="STUDY_API")
    assert isinstance(sync_cache, ValidationSchemaProtocol)
    assert sync_cache.enforces_required is False
    assert sync_cache.enforces_choices is False
    assert sync_cache.enforces_bounds is False
    assert sync_cache.enforces_rules is False

    # 2. AsyncSchemaCache.refresh (async)
    async_cache = AsyncSchemaCache()
    async_forms_ep = MagicMock()
    async_forms_ep.list = AsyncMock(return_value=[dm_form])
    async_vars_ep = MagicMock()
    async_vars_ep.list = AsyncMock(return_value=dm_vars)
    await async_cache.refresh(async_forms_ep, async_vars_ep, study_key="STUDY_API")
    assert async_cache.enforces_required is False
    assert async_cache.enforces_choices is False
    assert async_cache.enforces_bounds is False
    assert async_cache.enforces_rules is False

    # 3. load_from_api -> DataDictionary with metadata.source == "api"
    sdk = MagicMock()
    sdk.get_forms.return_value = [dm_form]
    sdk.get_variables.return_value = dm_vars
    api_dd = load_from_api(sdk, "STUDY_API")
    assert api_dd.metadata.schemaVersion == "1.0.0"
    assert api_dd.metadata.source == "api"
    assert api_dd.enforces_required is False
    assert api_dd.enforces_choices is False
    assert api_dd.enforces_bounds is False
    assert api_dd.enforces_rules is False

    # 4. Offline CSV DataDictionary
    csv_dir = _write_offline_csv_dm_dir(tmp_path)
    csv_dd = load_from_csv(csv_dir, study_key="STUDY_CSV")
    assert csv_dd.metadata.schemaVersion == "1.0.0"
    assert csv_dd.enforces_required is True
    assert csv_dd.enforces_choices is True
    assert csv_dd.enforces_bounds is True
    assert csv_dd.enforces_rules is True

    # 5. Offline CDISC ODM XML DataDictionary
    odm_xml = """<?xml version="1.0" encoding="UTF-8"?>
<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3" ODMVersion="1.3.2" FileType="Snapshot" FileOID="ODM.1">
  <Study OID="STUDY_ODM">
    <GlobalVariables>
      <StudyName>Study ODM</StudyName>
      <StudyDescription>Desc</StudyDescription>
      <ProtocolName>PROTO</ProtocolName>
    </GlobalVariables>
    <MetaDataVersion OID="MDV.1" Name="v1">
      <FormDef OID="F_DM" Name="Demographics" Repeating="No">
        <ItemGroupRef ItemGroupOID="IG_DM" Mandatory="Yes"/>
      </FormDef>
      <ItemGroupDef OID="IG_DM" Name="DM" Repeating="No">
        <ItemRef ItemOID="V_AGE" Mandatory="Yes"/>
      </ItemGroupDef>
      <ItemDef OID="V_AGE" Name="V_AGE" DataType="integer"/>
    </MetaDataVersion>
  </Study>
</ODM>
"""
    odm_path = tmp_path / "study.xml"
    odm_path.write_text(odm_xml, encoding="utf-8")
    odm_dd = load_from_cdisc_odm(odm_path, study_key="STUDY_ODM")
    assert odm_dd.metadata.schemaVersion == "1.0.0"
    assert odm_dd.enforces_required is True
    assert odm_dd.enforces_choices is True
    assert odm_dd.enforces_bounds is True
    assert odm_dd.enforces_rules is True

    # 6. Offline REDCap DataDictionary
    redcap_csv = tmp_path / "redcap.csv"
    redcap_csv.write_text(
        "Variable / Field Name,Form Name,Section Header,Field Type,Field Label,"
        "Choices, Calculations, OR Slider Labels,Field Note,Text Validation Type OR Show Slider Number,"
        "Text Validation Min,Text Validation Max,Identifier?,Branching Logic (Show field only if...),"
        "Required Field?,Custom Alignment,Question Number (surveys only),Matrix Group Name,Matrix Ranking?,Field Annotation\n"
        "v_age,demographics,,text,Age,,,integer,0,120,,,y,,,,,\n",
        encoding="utf-8",
    )
    redcap_dd = load_from_redcap(redcap_csv, study_key="STUDY_REDCAP")
    assert redcap_dd.metadata.schemaVersion == "1.0.0"
    assert redcap_dd.enforces_required is True
    assert redcap_dd.enforces_choices is True
    assert redcap_dd.enforces_bounds is True
    assert redcap_dd.enforces_rules is True


@pytest.mark.asyncio
async def test_api_empty_record_validation_emits_deduplicated_warning_and_stays_valid() -> None:
    """Validating data={} via SchemaValidator, AsyncSchemaValidator, load_from_api, and dry_run emits unverified_schema_constraints."""
    dm_form = _make_api_dm_form("STUDY_1")
    dm_vars = _make_api_dm_variables("STUDY_1")

    # 1. Sync SchemaValidator
    sync_sdk = MagicMock()
    sync_sdk.get_forms.return_value = [dm_form]
    sync_sdk.get_variables.return_value = dm_vars
    sync_val = SchemaValidator(sync_sdk)
    sync_report = sync_val.validate_batch(
        "STUDY_1",
        [{"formKey": "F_DM", "data": {}}, {"formKey": "F_DM", "data": {}}],
        collect_errors=True,
    )
    assert sync_report.is_valid is True
    unverified_sync = [
        w for w in sync_report.warnings if w.rule_id == UNVERIFIED_SCHEMA_CONSTRAINTS_RULE_ID
    ]
    assert len(unverified_sync) == 1
    assert unverified_sync[0].severity == "warning"

    # 2. AsyncSchemaValidator
    async_sdk = MagicMock()
    async_sdk.get_forms = AsyncMock(return_value=[dm_form])
    async_sdk.get_variables = AsyncMock(return_value=dm_vars)
    async_val = AsyncSchemaValidator(async_sdk)
    async_report = await async_val.validate_batch(
        "STUDY_1",
        [{"formKey": "F_DM", "data": {}}],
        collect_errors=True,
    )
    assert async_report.is_valid is True
    assert [w.rule_id for w in async_report.warnings] == [UNVERIFIED_SCHEMA_CONSTRAINTS_RULE_ID]

    # 3. load_from_api DataDictionary
    api_dd = load_from_api(sync_sdk, "STUDY_1")
    dd_report = validate_record_data(api_dd, "F_DM", {}, collect_errors=True)
    assert dd_report.is_valid is True
    assert [w.rule_id for w in dd_report.warnings] == [UNVERIFIED_SCHEMA_CONSTRAINTS_RULE_ID]
    assert "standard REST API" in dd_report.warnings[0].message

    # 4. BatchCoordinator.submit(..., dry_run=True) & AsyncBatchCoordinator.submit(..., dry_run=True)
    coord = BatchCoordinator(sdk=sync_sdk)
    sync_summary = coord.submit(
        "STUDY_1",
        [{"formKey": "F_DM", "data": {}}, {"formKey": "F_DM", "data": {}}],
        submit_chunk=MagicMock(),
        dry_run=True,
    )
    assert sync_summary.validation_report is not None
    assert sync_summary.validation_report.is_valid is True
    assert [w.rule_id for w in sync_summary.validation_report.warnings] == [
        UNVERIFIED_SCHEMA_CONSTRAINTS_RULE_ID
    ]

    async_coord = AsyncBatchCoordinator(sdk=async_sdk)
    async_summary = await async_coord.submit(
        "STUDY_1",
        [{"formKey": "F_DM", "data": {}}],
        submit_chunk=AsyncMock(),
        dry_run=True,
    )
    assert async_summary.validation_report is not None
    assert async_summary.validation_report.is_valid is True
    assert [w.rule_id for w in async_summary.validation_report.warnings] == [
        UNVERIFIED_SCHEMA_CONSTRAINTS_RULE_ID
    ]


def test_offline_populate_with_explicit_required_enforces_required_without_capability_warning() -> (
    None
):
    """Offline SchemaCache.populate with explicit required='Yes' emits rule_id='required' and zero capability warnings."""
    cache = SchemaCache()
    cache.populate(
        [
            Variable(
                variable_id=1,
                variable_name="V_AGE",
                variable_type="Integer",
                form_id=10,
                form_key="F_DM",
                study_key="STUDY_1",
                required="Yes",
            )
        ],
        study_key="STUDY_1",
    )
    assert cache.enforces_required is True
    assert get_schema_capabilities(cache, study_key="STUDY_1").enforces_required is True
    report = validate_record_data(cache, "F_DM", {}, study_key="STUDY_1", collect_errors=True)
    assert report.is_valid is False
    assert [e.rule_id for e in report.errors] == ["required"]
    assert report.warnings == []


def test_empirical_readiness_score_api_vs_offline_csv(tmp_path: Path) -> None:
    """Scoring {'V_AGE': 45} on 7-variable F_DM returns 14.29 on API schema and 57.14 on offline CSV."""
    dm_form = _make_api_dm_form("STUDY_1")
    dm_vars = _make_api_dm_variables("STUDY_1")

    sdk = MagicMock()
    sdk.get_forms.return_value = [dm_form]
    sdk.get_variables.return_value = dm_vars

    # API DataDictionary
    api_dd = load_from_api(sdk, "STUDY_1")
    api_score, api_reasons = calculate_readiness_score(api_dd, "F_DM", {"V_AGE": 45})
    assert round(api_score, 2) == 14.29
    assert any("Unverified schema constraints" in r and "F_DM" in r for r in api_reasons)

    # API SchemaValidator cache
    validator = SchemaValidator(sdk)
    validator.refresh("STUDY_1")
    cache_score, cache_reasons = calculate_readiness_score(
        validator.schema, "F_DM", {"V_AGE": 45}, study_key="STUDY_1"
    )
    assert round(cache_score, 2) == 14.29
    assert any("Unverified schema constraints" in r and "F_DM" in r for r in cache_reasons)

    # Offline CSV DataDictionary (4 required, 3 optional -> V_AGE + 3 optional = 4/7 = 57.14%)
    csv_dir = _write_offline_csv_dm_dir(tmp_path)
    csv_dd = load_from_csv(csv_dir, study_key="STUDY_1")
    csv_score, csv_reasons = calculate_readiness_score(csv_dd, "F_DM", {"V_AGE": 45})
    assert round(csv_score, 2) == 57.14
    assert not any("Unverified schema constraints" in r for r in csv_reasons)


def test_cli_records_create_dry_run_and_schema_api_surface_warnings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CLI records create --dry-run and --schema api print capability warnings in text and JSON output."""
    monkeypatch.setenv("IMEDNET_API_KEY", "test-key")  # pragma: allowlist secret
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "test-secret")  # pragma: allowlist secret
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))

    payload_file = tmp_path / "records.json"
    payload_file.write_text(json.dumps([{"formKey": "F_DM", "data": {}}]), encoding="utf-8")

    dm_form = _make_api_dm_form("STUDY_CLI")
    dm_vars = _make_api_dm_variables("STUDY_CLI")

    mock_sdk = MagicMock()
    mock_sdk.__enter__.return_value = mock_sdk
    mock_sdk.__exit__.return_value = None
    mock_sdk.forms.list.return_value = [dm_form]
    mock_sdk.variables.list.return_value = dm_vars
    mock_sdk.get_forms.return_value = [dm_form]
    mock_sdk.get_variables.return_value = dm_vars

    coord = BatchCoordinator(sdk=mock_sdk)
    mock_sdk.records.create_batch.side_effect = lambda study_key, records, **kw: coord.submit(
        study_key,
        records,
        submit_chunk=lambda chunk: Job(batch_id="B-1", job_id="J-1", state="COMPLETED"),
        schema=kw.get("schema"),
        dry_run=bool(kw.get("dry_run", False)),
        collect_errors=bool(kw.get("collect_errors", False)),
        sdk=mock_sdk,
    )

    with patch("imednet.cli.utils.context.get_sdk", return_value=mock_sdk):
        # 1. --dry-run text output
        code, stdout, stderr = _invoke_cli(
            [
                "records",
                "create",
                "--study",
                "STUDY_CLI",
                "--file",
                str(payload_file),
                "--dry-run",
                "--no-interactive",
            ]
        )
        assert code == 0, stderr
        assert UNVERIFIED_SCHEMA_CONSTRAINTS_RULE_ID in stderr
        assert UNVERIFIED_SCHEMA_CONSTRAINTS_RULE_ID not in stdout

        # 2. --dry-run --format json
        code_json, stdout_json, stderr_json = _invoke_cli(
            [
                "records",
                "create",
                "--study",
                "STUDY_CLI",
                "--file",
                str(payload_file),
                "--dry-run",
                "--format",
                "json",
                "--no-interactive",
            ]
        )
        assert code_json == 0, stderr_json
        envelope = json.loads(stdout_json)
        report_json = envelope["items"][0]["validationReport"]
        assert report_json["isValid"] is True
        assert [w["ruleId"] for w in report_json["warnings"]] == [
            UNVERIFIED_SCHEMA_CONSTRAINTS_RULE_ID
        ]

        # 3. --schema api (non-dry-run) text output and JSON output
        code_api, stdout_api, stderr_api = _invoke_cli(
            [
                "records",
                "create",
                "--study",
                "STUDY_CLI",
                "--file",
                str(payload_file),
                "--schema",
                "api",
                "--no-interactive",
                "--confirm-prod",
            ]
        )
        assert code_api == 0, stderr_api
        assert UNVERIFIED_SCHEMA_CONSTRAINTS_RULE_ID in stderr_api
        assert UNVERIFIED_SCHEMA_CONSTRAINTS_RULE_ID not in stdout_api

        code_api_json, stdout_api_json, stderr_api_json = _invoke_cli(
            [
                "records",
                "create",
                "--study",
                "STUDY_CLI",
                "--file",
                str(payload_file),
                "--schema",
                "api",
                "--format",
                "json",
                "--no-interactive",
                "--confirm-prod",
            ]
        )
        assert code_api_json == 0, stderr_api_json
        api_envelope = json.loads(stdout_api_json)
        api_report = api_envelope["items"][0]["validationReport"]
        assert api_report["isValid"] is True
        assert [w["ruleId"] for w in api_report["warnings"]] == [
            UNVERIFIED_SCHEMA_CONSTRAINTS_RULE_ID
        ]


@pytest.mark.asyncio
async def test_quality_gate_accepts_offline_schema_and_warns_once_on_api_schema(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """apply_quality_gate and async_apply_quality_gate accept offline DataDictionary and warn once on API schemas."""
    dm_form = _make_api_dm_form("STUDY_QG")
    dm_vars = _make_api_dm_variables("STUDY_QG")

    sparse_rec = Record(
        record_id=1,
        study_key="STUDY_QG",
        form_id=10,
        form_key="F_DM",
        date_created=datetime(2026, 1, 1, tzinfo=UTC),
        date_modified=datetime(2026, 1, 1, tzinfo=UTC),
        record_data={"V_AGE": 45},
    )
    complete_required_rec = Record(
        record_id=2,
        study_key="STUDY_QG",
        form_id=10,
        form_key="F_DM",
        date_created=datetime(2026, 1, 1, tzinfo=UTC),
        date_modified=datetime(2026, 1, 1, tzinfo=UTC),
        record_data={"V_AGE": 45, "V_SEX": "F", "V_RACE": "Asian", "V_ETHNIC": "Not Hispanic"},
    )

    csv_dir = _write_offline_csv_dm_dir(tmp_path)
    offline_dd = load_from_csv(csv_dir, study_key="STUDY_QG")

    # 1. Sync apply_quality_gate with offline DataDictionary via SinkConfig.schema
    cfg_offline = SinkConfig(
        study_key="STUDY_QG",
        quality_gate_enabled=True,
        min_schema_readiness_score=100.0,
        schema=offline_dd,
    )
    sync_sdk = MagicMock()
    sync_sdk.get_forms.return_value = [dm_form]
    sync_sdk.get_variables.return_value = dm_vars

    with caplog.at_level(logging.WARNING, logger="imednet.integrations.sink_base"):
        caplog.clear()
        retained_sync = list(
            apply_quality_gate(
                sync_sdk, "STUDY_QG", [sparse_rec, complete_required_rec], cfg_offline
            )
        )
    assert retained_sync == [complete_required_rec]
    assert not any("API-hydrated schema" in rec.message for rec in caplog.records)
    sync_sdk.get_variables.assert_not_called()

    # 2. Async async_apply_quality_gate with offline DataDictionary via explicit schema=
    cfg_async_offline = SinkConfig(
        study_key="STUDY_QG",
        quality_gate_enabled=True,
        min_schema_readiness_score=100.0,
    )
    async_sdk = MagicMock()
    async_sdk.get_forms = AsyncMock(return_value=[dm_form])
    async_sdk.get_variables = AsyncMock(return_value=dm_vars)

    with caplog.at_level(logging.WARNING, logger="imednet.integrations.sink_base"):
        caplog.clear()
        retained_async = [
            rec
            async for rec in async_apply_quality_gate(
                async_sdk,
                "STUDY_QG",
                [sparse_rec, complete_required_rec],
                cfg_async_offline,
                schema=offline_dd,
            )
        ]
    assert retained_async == [complete_required_rec]
    assert not any("API-hydrated schema" in rec.message for rec in caplog.records)

    # 3. API schema (no offline DataDictionary) logs ONE warning per gate run
    cfg_api = SinkConfig(
        study_key="STUDY_QG",
        quality_gate_enabled=True,
        min_schema_readiness_score=100.0,
    )
    with caplog.at_level(logging.WARNING, logger="imednet.integrations.sink_base"):
        caplog.clear()
        retained_api = list(
            apply_quality_gate(sync_sdk, "STUDY_QG", [sparse_rec, complete_required_rec], cfg_api)
        )
    assert retained_api == []
    api_warnings = [rec for rec in caplog.records if "API-hydrated schema" in rec.message]
    assert len(api_warnings) == 1


def test_cli_export_accepts_schema_flag_and_forwards_offline_datadict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """imednet export --schema loads an offline DataDictionary and forwards it to export helpers."""
    monkeypatch.setenv("IMEDNET_API_KEY", "test-key")  # pragma: allowlist secret
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "test-secret")  # pragma: allowlist secret
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))

    dd = DataDictionary(
        forms=[
            DDForm(
                formKey="F_DM",
                formName="Demographics",
                formId=10,
                formType="Subject",
                variables=[
                    DDVariable(variableName="V_AGE", variableType="Integer", required="Yes")
                ],
            )
        ]
    )
    schema_path = tmp_path / "schema.json"
    schema_path.write_text(dd.model_dump_json(), encoding="utf-8")
    out_csv = tmp_path / "out.csv"

    captured: dict[str, Any] = {}

    def _fake_export_csv(sdk: Any, study_key: str, path: str, **kwargs: Any) -> None:
        captured["study_key"] = study_key
        captured["path"] = path
        captured.update(kwargs)

    mock_sdk = MagicMock()
    mock_sdk.__enter__.return_value = mock_sdk
    mock_sdk.__exit__.return_value = None

    with (
        patch("imednet.cli.utils.context.get_sdk", return_value=mock_sdk),
        patch("imednet.cli.export_to_csv", side_effect=_fake_export_csv),
    ):
        code, _stdout, stderr = _invoke_cli(
            [
                "export",
                "csv",
                "--study",
                "STUDY_EXP",
                str(out_csv),
                "--quality-gate",
                "--schema",
                str(schema_path),
                "--no-interactive",
            ]
        )
    assert code == 0, stderr
    assert captured["quality_gate_enabled"] is True
    assert isinstance(captured["schema"], DataDictionary)
    assert captured["schema"].enforces_required is True

    # Snowflake subcommand keeps positional DB schema distinct from --schema DataDictionary
    sf_captured: dict[str, Any] = {}
    mock_sdk.sinks.SnowflakeSinkConfig.side_effect = lambda **kw: sf_captured.update(kw) or kw
    mock_sdk.sinks.export_to_snowflake.return_value = None
    original_find_spec = importlib.util.find_spec

    def _fake_find_spec(name: str, package: str | None = None) -> object | None:
        spec = original_find_spec(name, package)
        if spec is not None:
            return spec
        return importlib.machinery.ModuleSpec(name, loader=None)

    with (
        patch("imednet.cli.utils.context.get_sdk", return_value=mock_sdk),
        patch("importlib.util.find_spec", side_effect=_fake_find_spec),
    ):
        sf_code, _sf_out, sf_err = _invoke_cli(
            [
                "export",
                "snowflake",
                "--study",
                "STUDY_EXP",
                "acct",
                "usr",
                "pwd",
                "MY_DB",
                "MY_SF_SCHEMA",
                "MY_WH",
                "MY_STAGE",
                "MY_TABLE",
                "--quality-gate",
                "--schema",
                str(schema_path),
                "--no-interactive",
            ]
        )
    assert sf_code == 0, sf_err
    assert sf_captured["schema"] == "MY_SF_SCHEMA"
    assert isinstance(sf_captured["extra"]["validation_schema"], DataDictionary)
