"""Unit tests for SDTM DM session coalescing, void reconciliation, and CDISC SDTM v1.7 guards."""

from __future__ import annotations

import json
import sqlite3
import warnings
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pandas as pd
import pytest

from imednet.datadict.cdisc_builders import load_dataset_json
from imednet.integrations.cdisc_export import export_to_dataset_json
from imednet.integrations.enrichment import CentralizedMapper, EnrichmentPipeline
from imednet.integrations.export import (
    TabularCSVSink,
    export_to_csv,
    export_to_duckdb,
    export_to_json,
    export_to_parquet,
    export_to_sql,
)
from imednet.integrations.parquet import export_to_hive_parquet
from imednet.integrations.sink_base import (
    ExportSink,
    SinkConfig,
    _clear_sink_active_context,
    _get_or_create_sdtm_lineage_session,
    _reset_standalone_sink_sdtm_cache,
)
from imednet.models.forms import Form
from imednet.models.reporting import DeviceDeficiency, ProtocolDeviation
from imednet.models.sdtm import (
    SDTM_DOMAIN_SPECS,
    format_iso8601_dtc,
    resolve_form_sdtm_domain,
    transform_records_to_sdtm,
    transform_records_to_sdtm_rows,
)
from imednet.models.standards import (
    NORMALIZATION_TERMINOLOGY,
    CategoricalNormalizer,
    DeviceSafetyProfile,
    StandardsReadinessValidator,
)
from imednet.spi.cdisc import coalesce_sdtm_dm_row, deduplicate_sdtm_rows
from imednet.spi.models import MappingRule, Record, StudyConfiguration
from imednet.utils.security import SensitivityRegistry
from imednet_sinks.document import _attach_sdtm_document_id, _dedupe_sdtm_mongo_docs
from imednet_sinks.graph import Neo4jExportSink, Neo4jSinkConfig
from imednet_sinks.warehouse import _records_to_arrow_table
from imednet_workflows.state_ledger import FileStateProvider


def _make_dm_forms() -> list[Form]:
    return [
        Form(
            form_id=101,
            form_key="F_DM_1",
            form_name="Demographics Part 1",
            form_type="Enrollment",
        ),
        Form(
            form_id=102,
            form_key="F_DM_2",
            form_name="Demographics Part 2",
            form_type="Standard",
        ),
        Form(
            form_id=103,
            form_key="F_DM_3",
            form_name="Demographics Part 3",
            form_type="Standard",
        ),
    ]


def _make_mock_sdk(
    forms: list[Form],
    records_by_form: dict[int, list[Record]],
    *,
    all_records: list[Record] | None = None,
) -> MagicMock:
    sdk = MagicMock()
    sdk.forms.list.return_value = forms
    sdk.get_forms.return_value = forms
    sdk.visits.list.return_value = []
    sdk.get_visits.return_value = []
    sdk.variables.list.return_value = []
    sdk.get_variables.return_value = []

    flat_all = (
        list(all_records)
        if all_records is not None
        else [rec for recs in records_by_form.values() for rec in recs]
    )

    def _list_records(*_args: Any, **kwargs: Any) -> list[Record]:
        fid = kwargs.get("formId", kwargs.get("form_id"))
        if isinstance(fid, list):
            source = [r for f in fid for r in records_by_form.get(f, [])]
        elif fid is not None:
            source = list(records_by_form.get(fid, []))
        else:
            source = list(flat_all)
        if "deleted" in kwargs and kwargs["deleted"] is not None:
            want_del = bool(kwargs["deleted"])
            source = [r for r in source if bool(r.deleted) == want_del]
        elif "include_deleted" in kwargs and not kwargs["include_deleted"]:
            source = [r for r in source if not r.deleted]
        return source

    sdk.records.list.side_effect = _list_records
    sdk.get_records.side_effect = _list_records
    return sdk


def _read_hive_parquet_dir(hive_dir: Path) -> pd.DataFrame:
    files = sorted(hive_dir.rglob("*.parquet"))
    if not files:
        return pd.DataFrame()
    return pd.concat([pd.read_parquet(pf, engine="pyarrow") for pf in files], ignore_index=True)


# ---------------------------------------------------------------------------
# Requirement 1: MM_DD_YYYY_PATTERN timestamps & masked BRTHDTC 4-digit year
# ---------------------------------------------------------------------------


def test_format_iso8601_dtc_mm_dd_yyyy_timestamps_and_masked_year() -> None:
    """MM-DD-YYYY timestamps normalize to ISO 8601 and emit 4-digit year under mask_phi=True."""
    assert format_iso8601_dtc("03-15-2026 09:30:00") == "2026-03-15T09:30:00"
    assert format_iso8601_dtc("03-15-1985 00:00:00", mask_phi=True) == "1985"
    assert format_iso8601_dtc("03-15-2026 09:30:00.250-05:00") == "2026-03-15T09:30:00.250000-05:00"
    assert format_iso8601_dtc("03-15-2026T09:30:00Z") == "2026-03-15T09:30:00Z"
    assert format_iso8601_dtc("12-31-1979 23:59:59+0200", mask_phi=True) == "1979"

    rows = transform_records_to_sdtm_rows(
        [
            {
                "subjectKey": "SUBJ-01",
                "BRTHDTC": "03-15-1985 00:00:00",
                "DMDTC": "03-15-2026 09:30:00",
                "SEX": "F",
            }
        ],
        domain="DM",
        study_key="STUDY-DTC",
        mask_phi=True,
    )
    assert len(rows) == 1
    assert rows[0]["BRTHDTC"] == "1985"
    assert rows[0]["DMDTC"] == "2026-03-15T09:30:00"


# ---------------------------------------------------------------------------
# Requirement 2: UTC instant sorting in _dtc_sort_key while preserving --DTC
# ---------------------------------------------------------------------------


def test_sdtm_seq_sorts_by_utc_instant_and_preserves_original_offsets() -> None:
    """--SEQ orders records chronologically by UTC instant while keeping original ISO offsets."""
    ae_rows = transform_records_to_sdtm_rows(
        [
            {
                "recordId": 2,
                "subjectKey": "SUBJ-AE-1",
                "aeTerm": "Later event",
                "aeStartDate": "03-15-2026 09:30:00",
            },
            {
                "recordId": 1,
                "subjectKey": "SUBJ-AE-1",
                "aeTerm": "Earlier event",
                "aeStartDate": "12-01-2025 14:00:00",
            },
        ],
        domain="AE",
        study_key="STUDY-SEQ",
    )
    by_term = {r["AETERM"]: r for r in ae_rows}
    assert by_term["Earlier event"]["AESEQ"] == 1
    assert by_term["Earlier event"]["AESTDTC"] == "2025-12-01T14:00:00"
    assert by_term["Later event"]["AESEQ"] == 2
    assert by_term["Later event"]["AESTDTC"] == "2026-03-15T09:30:00"

    # 2026-03-15T12:00:00Z (12:00 UTC) occurs BEFORE 2026-03-15T08:00:00-06:00 (14:00 UTC)
    vs_rows = transform_records_to_sdtm_rows(
        [
            {
                "recordId": 20,
                "subjectKey": "SUBJ-VS-1",
                "vsTestCd": "HR",
                "vsTest": "Heart Rate",
                "vsResult": 75,
                "vsDate": "2026-03-15T08:00:00-06:00",
            },
            {
                "recordId": 10,
                "subjectKey": "SUBJ-VS-1",
                "vsTestCd": "SYSBP",
                "vsTest": "Systolic Blood Pressure",
                "vsResult": 120,
                "vsDate": "2026-03-15T12:00:00Z",
            },
        ],
        domain="VS",
        study_key="STUDY-SEQ",
    )
    by_testcd = {r["VSTESTCD"]: r for r in vs_rows}
    assert by_testcd["SYSBP"]["VSSEQ"] == 1
    assert by_testcd["SYSBP"]["VSDTC"] == "2026-03-15T12:00:00Z"
    assert by_testcd["HR"]["VSSEQ"] == 2
    assert by_testcd["HR"]["VSDTC"] == "2026-03-15T08:00:00-06:00"


# ---------------------------------------------------------------------------
# Requirement 3 & 4: Multi-Form DM coalescing at batch_size=1 and 500 across sinks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("batch_size", [1, 500])
def test_multi_form_dm_coalesces_across_all_core_and_warehouse_sinks(
    tmp_path: Path,
    batch_size: int,
) -> None:
    """Two partial DM records coalesce into 1 DM output with SEX='F' and RACE='Asian'."""
    forms = _make_dm_forms()[:2]
    dm_part1_rec = Record(
        record_id=1001,
        subject_key="SUBJ-DM-01",
        form_id=101,
        form_key="F_DM_1",
        record_data={"SEX": "F"},
    )
    dm_part2_rec = Record(
        record_id=1002,
        subject_key="SUBJ-DM-01",
        form_id=102,
        form_key="F_DM_2",
        record_data={"RACE": "Asian"},
    )
    records_by_form = {101: [dm_part1_rec], 102: [dm_part2_rec]}
    sdk = _make_mock_sdk(forms, records_by_form)
    cfg = SinkConfig(
        study_key="STUDY-DM",
        as_sdtm=True,
        sdtm_domain="DM",
        batch_size=batch_size,
        mask_phi=False,
    )

    # 1. export_to_csv
    csv_path = tmp_path / f"dm_{batch_size}.csv"
    export_to_csv(sdk, "STUDY-DM", str(csv_path), config=cfg)
    df_csv = pd.read_csv(csv_path)
    assert len(df_csv) == 1
    assert df_csv.iloc[0]["USUBJID"] == "SUBJ-DM-01"
    assert df_csv.iloc[0]["SEX"] == "F"
    assert df_csv.iloc[0]["RACE"] == "Asian"

    # 2. export_to_parquet
    pq_path = tmp_path / f"dm_{batch_size}.parquet"
    export_to_parquet(sdk, "STUDY-DM", str(pq_path), config=cfg)
    df_pq = pd.read_parquet(pq_path)
    assert len(df_pq) == 1
    assert df_pq.iloc[0]["SEX"] == "F"
    assert df_pq.iloc[0]["RACE"] == "Asian"

    # 3. export_to_hive_parquet
    hive_dir = tmp_path / f"hive_{batch_size}"
    export_to_hive_parquet(sdk, "STUDY-DM", str(hive_dir), config=cfg)
    df_hive = _read_hive_parquet_dir(hive_dir)
    dm_hive = df_hive[df_hive["USUBJID"] == "SUBJ-DM-01"]
    assert len(dm_hive) == 1
    assert dm_hive.iloc[0]["SEX"] == "F"
    assert dm_hive.iloc[0]["RACE"] == "Asian"

    # 4. export_to_sql
    sql_db = tmp_path / f"dm_{batch_size}.sqlite"
    export_to_sql(sdk, "STUDY-DM", "dm_tbl", f"sqlite:///{sql_db}", config=cfg)
    with sqlite3.connect(sql_db) as conn:
        df_sql = pd.read_sql_query("SELECT * FROM dm_tbl", conn)
    assert len(df_sql) == 1
    assert df_sql.iloc[0]["SEX"] == "F"
    assert df_sql.iloc[0]["RACE"] == "Asian"

    # 5. export_to_duckdb
    duckdb = pytest.importorskip("duckdb")
    duck_path = tmp_path / f"dm_{batch_size}.duckdb"
    export_to_duckdb(sdk, "STUDY-DM", str(duck_path), table_name="dm_tbl", config=cfg)
    with duckdb.connect(str(duck_path), read_only=True) as dconn:
        df_duck = dconn.execute("SELECT * FROM dm_tbl").df()
    assert len(df_duck) == 1
    assert df_duck.iloc[0]["SEX"] == "F"
    assert df_duck.iloc[0]["RACE"] == "Asian"

    # 6. export_to_json
    json_path = tmp_path / f"dm_{batch_size}.json"
    export_to_json(sdk, "STUDY-DM", str(json_path), config=cfg)
    json_rows = json.loads(json_path.read_text(encoding="utf-8"))
    assert len(json_rows) == 1
    assert json_rows[0]["SEX"] == "F"
    assert json_rows[0]["RACE"] == "Asian"

    # 7. export_to_dataset_json
    dsj_path = tmp_path / f"dm_dsj_{batch_size}.json"
    export_to_dataset_json(sdk, "STUDY-DM", str(dsj_path), config=cfg)
    env = load_dataset_json(dsj_path)
    assert env.records == 1
    col_names = [c.name for c in env.columns]
    dsj_row = dict(zip(col_names, env.rows[0], strict=False))
    assert dsj_row["SEX"] == "F"
    assert dsj_row["RACE"] == "Asian"

    # 8. _records_to_arrow_table
    arrow_tbl = _records_to_arrow_table(
        [dm_part1_rec, dm_part2_rec],
        study_key="STUDY-DM",
        as_sdtm=True,
        sdtm_domain="DM",
        mask_phi=False,
    )
    arrow_rows = arrow_tbl.to_pylist()
    assert len(arrow_rows) == 1
    assert arrow_rows[0]["SEX"] == "F"
    assert arrow_rows[0]["RACE"] == "Asian"


def test_spi_enrichment_document_and_graph_dm_coalescing() -> None:
    """SPI coalescer, CentralizedMapper.map_batch_with_sources, MongoDB, and Neo4j coalesce DM."""
    merged = coalesce_sdtm_dm_row(
        {"STUDYID": "S1", "DOMAIN": "DM", "USUBJID": "U1", "SEX": "F", "RACE": None},
        {"STUDYID": "S1", "DOMAIN": "DM", "USUBJID": "U1", "SEX": None, "RACE": "Asian"},
    )
    assert merged["SEX"] == "F"
    assert merged["RACE"] == "Asian"

    deduped = deduplicate_sdtm_rows(
        [
            {"STUDYID": "S1", "DOMAIN": "DM", "USUBJID": "U1", "SEX": "F"},
            {"STUDYID": "S1", "DOMAIN": "DM", "USUBJID": "U1", "RACE": "Asian"},
        ]
    )
    assert len(deduped) == 1
    assert deduped[0]["SEX"] == "F"
    assert deduped[0]["RACE"] == "Asian"

    rec_a = Record(
        record_id=11,
        subject_key="U1",
        form_id=101,
        form_key="F_DM",
        record_data={"SEX": "F"},
    )
    rec_b = Record(
        record_id=12,
        subject_key="U1",
        form_id=101,
        form_key="F_DM",
        record_data={"RACE": "Asian"},
    )
    mapper = CentralizedMapper(mode="document", as_sdtm=True, sdtm_domain="DM", mask_phi=False)
    pairs = mapper.map_batch_with_sources([rec_a, rec_b], study_key="S1")
    assert len(pairs) == 1
    src_rec, dm_doc = pairs[0]
    assert src_rec.record_id == 12
    assert dm_doc["SEX"] == "F"
    assert dm_doc["RACE"] == "Asian"

    # MongoDB document deduplication helper
    doc1 = _attach_sdtm_document_id(
        {"STUDYID": "S1", "DOMAIN": "DM", "USUBJID": "U1", "SEX": "F"},
        rec_a,
        "S1",
    )
    doc2 = _attach_sdtm_document_id(
        {"STUDYID": "S1", "DOMAIN": "DM", "USUBJID": "U1", "RACE": "Asian"},
        rec_b,
        "S1",
    )
    mongo_docs = _dedupe_sdtm_mongo_docs([doc1, doc2])
    assert len(mongo_docs) == 1
    assert mongo_docs[0]["_id"] == "S1/DM/U1"
    assert mongo_docs[0]["SEX"] == "F"
    assert mongo_docs[0]["RACE"] == "Asian"

    # Neo4j Cypher batch preparation
    neo_sink = Neo4jExportSink.__new__(Neo4jExportSink)
    neo_cfg = Neo4jSinkConfig(
        study_key="S1",
        uri="bolt://localhost:7687",
        auth=("neo4j", "test-placeholder"),  # pragma: allowlist secret
        as_sdtm=True,
        sdtm_domain="DM",
        mask_phi=False,
        extra={"preserve_record_id": True},
    )
    ExportSink.__init__(neo_sink, neo_cfg)
    neo_sink._init_graph_state(neo_cfg)
    mapped_rows, _, _, _ = neo_sink._prepare_cypher_batches([rec_a, rec_b])
    assert mapped_rows is not None
    assert len(mapped_rows) == 1
    assert mapped_rows[0]["SEX"] == "F"
    assert mapped_rows[0]["RACE"] == "Asian"


def test_phi_redaction_applies_before_dm_coalescing() -> None:
    """SensitivityRegistry and StudyConfiguration.phi_fields mask values before DM coalescing."""
    reg = SensitivityRegistry()
    reg.add_sensitive_key("REGISTRY_SENSITIVE_FIELD")

    study_cfg = StudyConfiguration(
        studyKey="STUDY-PHI",
        phi_fields=["CUSTOM_PHI_NOTE"],
        mappings=[
            MappingRule(
                source_form_key="F_DM",
                source_variable_name="SEX",
                target_field="SEX",
                domain="DM",
            )
        ],
    )
    pipeline = EnrichmentPipeline(study_cfg)

    r1 = Record(
        record_id=1,
        subject_key="SUBJ-PHI-1",
        form_id=1,
        form_key="F_DM",
        record_data={
            "SEX": "F",
            "BRTHDTC": "03-15-1985 00:00:00",
            "CUSTOM_PHI_NOTE": "John Doe SSN",
        },
    )
    r2 = Record(
        record_id=2,
        subject_key="SUBJ-PHI-1",
        form_id=1,
        form_key="F_DM",
        record_data={
            "RACE": "Asian",
            "REGISTRY_SENSITIVE_FIELD": "MRN-999888",
        },
    )
    rows = deduplicate_sdtm_rows(
        transform_records_to_sdtm_rows(
            [r1, r2],
            domain="DM",
            study_key="STUDY-PHI",
            mask_phi=True,
            registry=reg,
            enrichment_pipeline=pipeline,
        ),
        prefer_record_id=True,
    )
    assert len(rows) == 1
    row = rows[0]
    assert row["SEX"] == "F"
    assert row["RACE"] == "Asian"
    assert row["BRTHDTC"] == "1985"
    assert row["CUSTOM_PHI_NOTE"] == "***MASKED***"
    assert row["REGISTRY_SENSITIVE_FIELD"] == "***MASKED***"
    assert "John Doe" not in json.dumps(row)
    assert "MRN-999888" not in json.dumps(row)


# ---------------------------------------------------------------------------
# Requirement 4 & Guardrail 3: Incremental DM coalescing, partial/full voiding,
# and failed-stream uncommitted DM eviction
# ---------------------------------------------------------------------------


def test_incremental_dm_retains_prior_attributes_and_reconciles_voided_records(
    tmp_path: Path,
) -> None:
    """Incremental DM runs retain prior Form attributes and drop voided Record attributes."""
    forms = _make_dm_forms()
    r1 = Record(
        record_id=501,
        subject_key="SUBJ-INC-01",
        form_id=101,
        form_key="F_DM_1",
        record_data={"SEX": "F"},
    )
    r2 = Record(
        record_id=502,
        subject_key="SUBJ-INC-01",
        form_id=102,
        form_key="F_DM_2",
        record_data={"RACE": "Asian"},
    )
    r3 = Record(
        record_id=503,
        subject_key="SUBJ-INC-01",
        form_id=103,
        form_key="F_DM_3",
        record_data={"ETHNIC": "NOT HISPANIC OR LATINO"},
    )

    # Test across CSV, Parquet, Hive Parquet, SQL, DuckDB, JSON, and Dataset-JSON
    duckdb = pytest.importorskip("duckdb")
    csv_state = FileStateProvider(tmp_path / "csv_state.json")
    csv_out = tmp_path / "inc_dm.csv"
    pq_state = FileStateProvider(tmp_path / "pq_state.json")
    pq_out = tmp_path / "inc_dm.parquet"
    hive_state = FileStateProvider(tmp_path / "hive_state.json")
    hive_out = tmp_path / "inc_hive"
    sql_state = FileStateProvider(tmp_path / "sql_state.json")
    sql_out = tmp_path / "inc_dm.sqlite"
    duck_state = FileStateProvider(tmp_path / "duck_state.json")
    duck_out = tmp_path / "inc_dm.duckdb"
    json_state = FileStateProvider(tmp_path / "json_state.json")
    json_out = tmp_path / "inc_dm.json"
    dsj_state = FileStateProvider(tmp_path / "dsj_state.json")
    dsj_out = tmp_path / "inc_dm_dsj.json"

    def _run_all_incremental_sinks(sdk_inst: MagicMock) -> None:
        def _make_cfg(prov: FileStateProvider) -> SinkConfig:
            return SinkConfig(
                study_key="STUDY-INC",
                as_sdtm=True,
                sdtm_domain="DM",
                incremental=True,
                batch_size=1,
                mask_phi=False,
                state_provider=prov,
            )

        export_to_csv(sdk_inst, "STUDY-INC", str(csv_out), config=_make_cfg(csv_state))
        export_to_parquet(sdk_inst, "STUDY-INC", str(pq_out), config=_make_cfg(pq_state))
        export_to_hive_parquet(sdk_inst, "STUDY-INC", str(hive_out), config=_make_cfg(hive_state))
        export_to_sql(
            sdk_inst,
            "STUDY-INC",
            "dm_inc",
            f"sqlite:///{sql_out}",
            config=_make_cfg(sql_state),
        )
        export_to_duckdb(
            sdk_inst,
            "STUDY-INC",
            str(duck_out),
            table_name="dm_inc",
            config=_make_cfg(duck_state),
        )
        export_to_json(sdk_inst, "STUDY-INC", str(json_out), config=_make_cfg(json_state))
        export_to_dataset_json(sdk_inst, "STUDY-INC", str(dsj_out), config=_make_cfg(dsj_state))

    def _collect_tabular_dfs() -> list[tuple[str, pd.DataFrame]]:
        with sqlite3.connect(sql_out) as sconn:
            df_sql = pd.read_sql_query("SELECT * FROM dm_inc", sconn)
        with duckdb.connect(str(duck_out), read_only=True) as dconn:
            df_duck = dconn.execute("SELECT * FROM dm_inc").df()
        json_rows = json.loads(json_out.read_text(encoding="utf-8"))
        df_json = pd.DataFrame(json_rows)
        return [
            ("csv", pd.read_csv(csv_out)),
            ("parquet", pd.read_parquet(pq_out)),
            ("hive", _read_hive_parquet_dir(hive_out)),
            ("sql", df_sql),
            ("duckdb", df_duck),
            ("json", df_json),
        ]

    # Run 1: Export Form 1 (SEX=F) and Form 2 (RACE=Asian)
    sdk_run1 = _make_mock_sdk(forms, {101: [r1], 102: [r2], 103: []})
    _run_all_incremental_sinks(sdk_run1)

    for label, df_check in _collect_tabular_dfs():
        assert len(df_check) == 1, label
        assert df_check.iloc[0]["SEX"] == "F", label
        assert df_check.iloc[0]["RACE"] == "Asian", label

    # Run 2: Incremental delta with ONLY Form 3 (ETHNIC=NOT HISPANIC OR LATINO)
    sdk_run2 = _make_mock_sdk(forms, {101: [], 102: [], 103: [r3]})
    _run_all_incremental_sinks(sdk_run2)

    for label, df_check in _collect_tabular_dfs():
        assert len(df_check) == 1, label
        assert df_check.iloc[0]["SEX"] == "F", label
        assert df_check.iloc[0]["RACE"] == "Asian", label
        assert df_check.iloc[0]["ETHNIC"] == "NOT HISPANIC OR LATINO", label

    env_2 = load_dataset_json(dsj_out)
    assert env_2.records == 1
    row_2 = dict(zip([c.name for c in env_2.columns], env_2.rows[0], strict=False))
    assert row_2["SEX"] == "F"
    assert row_2["RACE"] == "Asian"
    assert row_2["ETHNIC"] == "NOT HISPANIC OR LATINO"

    # Run 3: Partial void - Form 2 (r2, RACE=Asian) is voided while r1 and r3 remain active!
    r2_voided = Record(
        record_id=502,
        subject_key="SUBJ-INC-01",
        form_id=102,
        form_key="F_DM_2",
        deleted=True,
        record_data={"RACE": "Asian"},
    )
    sdk_run3 = _make_mock_sdk(forms, {101: [], 102: [r2_voided], 103: []})
    _run_all_incremental_sinks(sdk_run3)

    for label, df_check in _collect_tabular_dfs():
        assert len(df_check) == 1, label
        assert df_check.iloc[0]["SEX"] == "F", label
        assert df_check.iloc[0]["ETHNIC"] == "NOT HISPANIC OR LATINO", label
        assert "RACE" not in df_check.columns or pd.isna(df_check.iloc[0]["RACE"]), label

    env_3 = load_dataset_json(dsj_out)
    assert env_3.records == 1
    row_3 = dict(zip([c.name for c in env_3.columns], env_3.rows[0], strict=False))
    assert row_3["SEX"] == "F"
    assert row_3["ETHNIC"] == "NOT HISPANIC OR LATINO"
    assert row_3.get("RACE") is None

    # Run 4: Full void - remaining r1 and r3 are voided -> Subject's DM row is removed!
    r1_voided = Record(
        record_id=501,
        subject_key="SUBJ-INC-01",
        form_id=101,
        form_key="F_DM_1",
        deleted=True,
        record_data={"SEX": "F"},
    )
    r3_voided = Record(
        record_id=503,
        subject_key="SUBJ-INC-01",
        form_id=103,
        form_key="F_DM_3",
        deleted=True,
        record_data={"ETHNIC": "NOT HISPANIC OR LATINO"},
    )
    sdk_run4 = _make_mock_sdk(forms, {101: [r1_voided], 102: [], 103: [r3_voided]})
    _run_all_incremental_sinks(sdk_run4)

    for label, df_check in _collect_tabular_dfs():
        assert df_check.empty, label
    env_4 = load_dataset_json(dsj_out)
    assert env_4.records == 0


def test_failed_stream_evicts_uncommitted_dm_buffers_in_session(tmp_path: Path) -> None:
    """Failed streams evict uncommitted DM buffers via both cache reset and active context clear."""
    state_prov = FileStateProvider(tmp_path / "evict_state.json")
    cfg = SinkConfig(
        study_key="STUDY-EVICT",
        as_sdtm=True,
        sdtm_domain="DM",
        state_provider=state_prov,
    )
    sink = TabularCSVSink(str(tmp_path / "evict.csv"), config=cfg)

    # 1. Standalone cache path: stage uncommitted DM row, then reset standalone cache
    standalone_session = _get_or_create_sdtm_lineage_session(sink, study_key="STUDY-EVICT")[0]
    standalone_session.stage_dm_rows(
        [{"STUDYID": "STUDY-EVICT", "DOMAIN": "DM", "USUBJID": "SUBJ-1", "SEX": "M"}]
    )
    assert standalone_session.has_pending_dm_work()
    _reset_standalone_sink_sdtm_cache(sink)
    assert not standalone_session.has_pending_dm_work()

    # 2. Active stream context path: bind active transaction session, stage DM row, then clear
    active_session = _get_or_create_sdtm_lineage_session(sink, study_key="STUDY-EVICT")[0]
    sink._active_tx = {  # type: ignore[attr-defined]
        "_sdtm_lineage_session": {("STUDY-EVICT", cfg.stream_name): active_session}
    }
    active_session.stage_dm_rows(
        [{"STUDYID": "STUDY-EVICT", "DOMAIN": "DM", "USUBJID": "SUBJ-1", "RACE": "WHITE"}]
    )
    assert active_session.has_pending_dm_work()
    _clear_sink_active_context(sink, failed=True)
    assert not active_session.has_pending_dm_work()


# ---------------------------------------------------------------------------
# Requirement 5 & Guardrail 1: DE vs Findings DD, character DDSPID, and DeviceSafetyProfile
# ---------------------------------------------------------------------------


def test_de_and_findings_dd_specs_preserve_ddspid_and_score_device_safety_profile() -> None:
    """DE and Findings DD remain distinct, DDSPID stays character, and DeviceSafetyProfile scores 100.0."""
    assert "DDSPID" not in SDTM_DOMAIN_SPECS["DD"]["aliases"].get("DDSER", [])
    assert SDTM_DOMAIN_SPECS["DE"]["variables"] == [
        "STUDYID",
        "DOMAIN",
        "USUBJID",
        "DESEQ",
        "DETERM",
        "DECAT",
        "DESER",
        "DESPID",
        "DESTDTC",
    ]
    assert SDTM_DOMAIN_SPECS["DD"]["variables"] == [
        "STUDYID",
        "DOMAIN",
        "USUBJID",
        "DDSEQ",
        "DDTESTCD",
        "DDTEST",
        "DDORRES",
        "DDDTC",
        "DDSPID",
    ]

    # Findings DD with integer DDSPID=42 preserves DDSPID="42" without setting DDSER="Y"
    dd_findings_rows = transform_records_to_sdtm_rows(
        [
            {
                "subjectKey": "SUBJ-DD-01",
                "DDTESTCD": "PRCDTH",
                "DDTEST": "Primary Cause of Death",
                "DDORRES": "CARDIAC ARREST",
                "DDDTC": "03-15-2026 09:30:00",
                "DDSPID": 42,
            }
        ],
        domain="DD",
        study_key="STUDY-DD",
    )
    assert len(dd_findings_rows) == 1
    dd_row = dd_findings_rows[0]
    assert dd_row["DDTESTCD"] == "PRCDTH"
    assert dd_row["DDTEST"] == "Primary Cause of Death"
    assert dd_row["DDORRES"] == "CARDIAC ARREST"
    assert dd_row["DDDTC"] == "2026-03-15T09:30:00"
    assert dd_row["DDSPID"] == "42"
    assert dd_row.get("DDSER") is None

    # Canonical DE domain
    de_rows = transform_records_to_sdtm_rows(
        [
            {
                "subjectKey": "SUBJ-DE-01",
                "deTerm": "Battery depletion",
                "deCategory": "HARDWARE",
                "deSerious": True,
                "deSpid": 7,
                "deDate": "03-15-2026 11:00:00",
            }
        ],
        domain="DE",
        study_key="STUDY-DE",
    )
    assert len(de_rows) == 1
    assert de_rows[0]["DETERM"] == "Battery depletion"
    assert de_rows[0]["DECAT"] == "HARDWARE"
    assert de_rows[0]["DESER"] == "Y"
    assert de_rows[0]["DESPID"] == "7"
    assert de_rows[0]["DESTDTC"] == "2026-03-15T11:00:00"

    # Legacy ddTerm / ddSerious on DD emits DeprecationWarning and maintains compatibility
    with pytest.warns(DeprecationWarning):
        legacy_dd_rows = transform_records_to_sdtm_rows(
            [
                {
                    "subjectKey": "SUBJ-LEG-01",
                    "ddTerm": "Lead fracture",
                    "ddCategory": "HARDWARE",
                    "ddSerious": True,
                    "ddDate": "2026-03-10",
                }
            ],
            domain="DD",
            study_key="STUDY-LEG",
        )
    assert legacy_dd_rows[0]["DDTERM"] == "Lead fracture"
    assert legacy_dd_rows[0]["DDSER"] == "Y"

    validator = StandardsReadinessValidator(
        profile=DeviceSafetyProfile(),
        normalizer=CategoricalNormalizer(NORMALIZATION_TERMINOLOGY),
    )
    de_report = validator.score_records(
        records_by_domain={
            "DE": [
                {
                    "subjectKey": "SUBJ-DE-01",
                    "deTerm": "Sensor drift",
                    "deCategory": "HARDWARE",
                    "deDate": "2026-03-15",
                    "deSerious": False,
                    "deRelationship": "RELATED",
                    "deActionTaken": "REPLACED",
                }
            ]
        }
    )
    assert de_report.score == 100.0

    dd_findings_report = validator.score_records(records_by_domain={"DD": dd_findings_rows})
    assert dd_findings_report.score == 100.0

    de_model = DeviceDeficiency(
        subjectKey="SUBJ-DE-MODEL",
        deTerm="Catheter kink",
        deCategory="MECHANICAL",
        deSerious=True,
        deDate=datetime(2026, 3, 15, 11, 0),
    )
    assert de_model.de_term == "Catheter kink"
    assert de_model.de_category == "MECHANICAL"
    assert de_model.de_serious is True
    assert de_model.de_date == datetime(2026, 3, 15, 11, 0)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        dev_model = DeviceDeficiency(
            subjectKey="SUBJ-DEV-1",
            ddTerm="Pump occlusion",
            ddCategory="HARDWARE",
            ddSerious=True,
            ddDate=datetime(2026, 3, 15, 9, 0),
        )
        legacy_payload = {
            **dev_model.model_dump(by_alias=True),
            "ddRelationship": "RELATED",
            "ddActionTaken": "REPLACED",
        }
        legacy_report = validator.score_records(records_by_domain={"DD": [legacy_payload]})
    assert legacy_report.score == 100.0
    assert any(issubclass(w.category, DeprecationWarning) for w in caught)


# ---------------------------------------------------------------------------
# Requirement 6: DVSTAT restricted to "NOT DONE" or None
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("triage_label", ["Unreviewed", "Approved", "Escalated"])
def test_dvstat_restricts_triage_labels_to_none_and_allows_not_done(triage_label: str) -> None:
    """DVSTAT emits None for triage statuses and 'NOT DONE' for unperformed assessments."""
    df_triage = transform_records_to_sdtm(
        [{"subjectKey": "SUBJ-DV-1", "dvTerm": "Missed visit", "dvStatus": triage_label}],
        domain="DV",
        study_key="STUDY-DV",
    )
    assert df_triage.iloc[0]["DVSTAT"] is None

    pd_not_done = ProtocolDeviation(
        subjectKey="SUBJ-DV-2",
        dvTerm="Assessment not performed",
        dvCategory="VISIT",
        dvSeverity="MINOR",
        dvDate=datetime(2026, 3, 15, 9, 0),
        dvStatus="Not Done",
    )
    df_not_done = transform_records_to_sdtm([pd_not_done], domain="DV", study_key="STUDY-DV")
    assert df_not_done.iloc[0]["DVSTAT"] == "NOT DONE"


# ---------------------------------------------------------------------------
# Requirement 7: Tightened _match_known_sdtm_domain form affix guard
# ---------------------------------------------------------------------------


def test_resolve_form_sdtm_domain_requires_form_affixes_for_tokenized_codes() -> None:
    """PD_BIOMARKER and EX_CRITERIA stay unmapped while F_DM, F_VS, F_AE, and PD_FORM map cleanly."""
    assert resolve_form_sdtm_domain("PD_BIOMARKER", fallback="") == ""
    assert resolve_form_sdtm_domain("EX_CRITERIA", fallback="") == ""
    assert (
        resolve_form_sdtm_domain(
            {"formKey": "PD_BIOMARKER", "formName": "PD Biomarker"}, fallback=""
        )
        == ""
    )
    assert (
        resolve_form_sdtm_domain(
            {"formKey": "EX_CRITERIA", "formName": "Exclusion Criteria"}, fallback=""
        )
        == ""
    )

    assert resolve_form_sdtm_domain("F_DM") == "DM"
    assert resolve_form_sdtm_domain("F_VS") == "VS"
    assert resolve_form_sdtm_domain("F_AE") == "AE"
    assert resolve_form_sdtm_domain("PD_FORM") == "DV"
    assert resolve_form_sdtm_domain("DM_CRF_01") == "DM"


# ---------------------------------------------------------------------------
# Requirement 8: Form-scoped variable label PHI masking & fail-closed DM merge
# ---------------------------------------------------------------------------


def test_sdtm_form_scoped_variable_labels_masking_aliases_enrichment_and_exemptions() -> None:
    """Form-scoped labels mask unmapped, alias-mapped, and enriched columns while honoring BRTHDTC & exemptions."""
    ethnic_alias = "ethnicity"
    reg = SensitivityRegistry()
    reg.add_exempt_key("Q_EXEMPT")

    cfg = StudyConfiguration(
        study_key="STUDY-LBL",
        mappings=[
            MappingRule(
                source_form_key="DM",
                source_variable_name="Q_CONTACT",
                target_field="ARM",
                domain="DM",
            ),
            MappingRule(
                source_form_key="",
                source_variable_name="Q_SHARED",
                target_field="CUSTOM_OUT",
                domain="DM",
            ),
            MappingRule(
                source_form_key="",
                source_variable_name="Q_SHARED",
                target_field="CUSTOM_OUT",
                domain="EX",
            ),
        ],
    )
    pipeline = EnrichmentPipeline(cfg)

    labels_by_form = {
        "DM": {
            "Q_CUSTOM": "Patient Name",
            "Q_CONTACT": "Email",
            "Q_SHARED": "Phone",
            "Q_EXEMPT": "Patient Name",
            ethnic_alias: "Patient Name",
            "BRTHDTC": "Date of Birth",
        },
        "EX": {
            "Q_CUSTOM": "Dose Unit",
            "Q_SHARED": "Dose Route",
        },
    }
    global_labels = {
        "Q_CUSTOM": "Patient Name",
        "Q_GLOBAL_ONLY": "Email",
    }

    dm_rec = Record(
        study_key="STUDY-LBL",
        record_id=1,
        subject_key="SUBJ-01",
        form_id=101,
        form_key="DM",
        record_data={
            "Q_CUSTOM": "Alice Secret",
            "Q_CONTACT": "alice@example.org",
            "Q_SHARED": "555-0100",
            "Q_EXEMPT": "Allowed Alias",
            "Q_GLOBAL_ONLY": "global@example.org",
            ethnic_alias: "Secret Ethnic Label",
            "BRTHDTC": "1985-03-15",
            "SEX": "F",
        },
    )
    dm_rows = transform_records_to_sdtm_rows(
        [dm_rec],
        domain="DM",
        study_key="STUDY-LBL",
        mask_phi=True,
        registry=reg,
        enrichment_pipeline=pipeline,
        variable_labels=global_labels,
        variable_labels_by_form=labels_by_form,
    )
    assert len(dm_rows) == 1
    dm_row = dm_rows[0]
    assert dm_row["Q_CUSTOM"] == "***MASKED***"
    assert dm_row["ARM"] == "***MASKED***"
    assert dm_row["CUSTOM_OUT"] == "***MASKED***"
    assert dm_row["ETHNIC"] == "***MASKED***"
    assert dm_row["Q_GLOBAL_ONLY"] == "***MASKED***"
    assert dm_row["Q_EXEMPT"] == "Allowed Alias"
    assert dm_row["BRTHDTC"] == "1985"
    assert dm_row["SEX"] == "F"

    ex_rec = Record(
        study_key="STUDY-LBL",
        record_id=2,
        subject_key="SUBJ-01",
        form_id=202,
        form_key="EX",
        record_data={
            "EXTRT": "Drug A",
            "Q_CUSTOM": "mg",
            "Q_SHARED": "ORAL",
        },
    )
    ex_df = transform_records_to_sdtm(
        [ex_rec],
        domain="EX",
        study_key="STUDY-LBL",
        mask_phi=True,
        registry=reg,
        enrichment_pipeline=pipeline,
        variable_labels=global_labels,
        variable_labels_by_form=labels_by_form,
    )
    assert len(ex_df) == 1
    assert ex_df.iloc[0]["Q_CUSTOM"] == "mg"
    assert ex_df.iloc[0]["CUSTOM_OUT"] == "ORAL"


def test_sdtm_dm_coalescing_fails_closed_when_any_contributing_form_marks_column_sensitive() -> (
    None
):
    """Coalescing multi-form DM rows keeps ***MASKED*** regardless of record order."""
    labels_by_form = {
        "F_DM_1": {"Q_CUSTOM": "Patient Name"},
        "F_DM_2": {"Q_CUSTOM": "Notes"},
    }
    rec_sens = Record(
        study_key="STUDY-COALESCE",
        record_id=10,
        subject_key="SUBJ-01",
        form_id=101,
        form_key="F_DM_1",
        record_data={"Q_CUSTOM": "Jane Doe", "SEX": "F"},
    )
    rec_benign = Record(
        study_key="STUDY-COALESCE",
        record_id=11,
        subject_key="SUBJ-01",
        form_id=102,
        form_key="F_DM_2",
        record_data={"Q_CUSTOM": "Routine note", "RACE": "WHITE"},
    )

    for ordered in ([rec_sens, rec_benign], [rec_benign, rec_sens]):
        rows = transform_records_to_sdtm_rows(
            ordered,
            domain="DM",
            study_key="STUDY-COALESCE",
            mask_phi=True,
            variable_labels_by_form=labels_by_form,
        )
        assert len(rows) == 1
        assert rows[0]["Q_CUSTOM"] == "***MASKED***"
        assert rows[0]["SEX"] == "F"
        assert rows[0]["RACE"] == "WHITE"


@pytest.mark.parametrize("missing", [None, float("nan"), pd.NA])
def test_dm_rows_without_a_subject_are_not_merged(missing: Any) -> None:
    """Missing Subject identifiers never form a shared key, whichever null marker pandas uses."""
    rows = [
        {"STUDYID": "S", "DOMAIN": "DM", "USUBJID": usubjid, "SEX": sex}
        for usubjid, sex in (("A", "M"), (missing, "F"), (missing, "M"))
    ]
    assert [row["SEX"] for row in deduplicate_sdtm_rows(rows)] == ["M", "F", "M"]


@pytest.mark.parametrize("missing", [None, float("nan"), pd.NA])
def test_rows_without_a_record_id_are_not_merged(missing: Any) -> None:
    """Rows with a missing RECORD_ID are kept instead of replacing each other."""
    rows = [
        {"STUDYID": "S", "DOMAIN": "AE", "USUBJID": "A", "RECORD_ID": missing, "AETERM": term}
        for term in ("Headache", "Nausea")
    ]
    kept = deduplicate_sdtm_rows(rows, prefer_record_id=True)
    assert [row["AETERM"] for row in kept] == ["Headache", "Nausea"]


def test_non_dm_prefer_record_id_preserves_cross_domain_and_qualified_rows() -> None:
    """Non-DM prefer_record_id=True keys include DOMAIN and Findings/SUPP qualifiers."""
    rows = [
        {
            "STUDYID": "S1",
            "DOMAIN": "AE",
            "USUBJID": "U1",
            "AESEQ": 1,
            "RECORD_ID": 1001,
            "AETERM": "Headache",
        },
        {
            "STUDYID": "S1",
            "DOMAIN": "CM",
            "USUBJID": "U1",
            "CMSEQ": 1,
            "RECORD_ID": 1001,
            "CMTRT": "Ibuprofen",
        },
        {
            "STUDYID": "S1",
            "DOMAIN": "VS",
            "USUBJID": "U1",
            "VSSEQ": 1,
            "RECORD_ID": 2001,
            "VSTESTCD": "SYSBP",
            "VSORRES": 120,
        },
        {
            "STUDYID": "S1",
            "DOMAIN": "VS",
            "USUBJID": "U1",
            "VSSEQ": 2,
            "RECORD_ID": 2001,
            "VSTESTCD": "DIABP",
            "VSORRES": 80,
        },
        {
            "STUDYID": "S1",
            "DOMAIN": "VS",
            "USUBJID": "U1",
            "VSSEQ": 3,
            "RECORD_ID": "2001",
            "VSTESTCD": "sysbp",
            "VSORRES": 118,
        },
        {
            "STUDYID": "S1",
            "DOMAIN": "SUPPAE",
            "USUBJID": "U1",
            "RECORD_ID": 1001,
            "QNAM": "AEOUT2",
            "QVAL": "RECOVERED",
        },
        {
            "STUDYID": "S1",
            "DOMAIN": "SUPPAE",
            "USUBJID": "U1",
            "RECORD_ID": 1001,
            "QNAM": "AESER2",
            "QVAL": "N",
        },
        {
            "STUDYID": "S1",
            "DOMAIN": "suppae",
            "USUBJID": "U1",
            "RECORD_ID": "1001",
            "QNAM": "aeout2",
            "QVAL": "RESOLVED",
        },
    ]

    kept = deduplicate_sdtm_rows(rows, prefer_record_id=True)
    assert len(kept) == 6
    by_tag = {
        (row["DOMAIN"].upper(), row.get("VSTESTCD", row.get("QNAM", "")).upper()): row
        for row in kept
    }
    assert by_tag[("AE", "")]["AETERM"] == "Headache"
    assert by_tag[("CM", "")]["CMTRT"] == "Ibuprofen"
    assert by_tag[("VS", "SYSBP")]["VSORRES"] == 118
    assert by_tag[("VS", "DIABP")]["VSORRES"] == 80
    assert by_tag[("SUPPAE", "AEOUT2")]["QVAL"] == "RESOLVED"
    assert by_tag[("SUPPAE", "AESER2")]["QVAL"] == "N"


def test_non_dm_prefer_record_id_normalizes_mixed_types_and_collapses_seq_updates() -> None:
    """Mixed-type RECORD_ID (int, str, integral float) and whitespace collapse even when *SEQ changes."""
    rows = [
        {
            "STUDYID": " S1 ",
            "DOMAIN": "ae",
            "USUBJID": "U1",
            "AESEQ": 1,
            "RECORD_ID": 3001,
            "AETERM": "Mild",
        },
        {
            "STUDYID": "S1",
            "DOMAIN": "AE",
            "USUBJID": "U1",
            "AESEQ": 2,
            "RECORD_ID": " 3001 ",
            "AETERM": "Moderate",
        },
        {
            "STUDYID": "S1",
            "DOMAIN": "AE",
            "USUBJID": "U1",
            "AESEQ": 3,
            "RECORD_ID": 3001.0,
            "AETERM": "Severe",
        },
    ]

    kept = deduplicate_sdtm_rows(rows, prefer_record_id=True)
    assert len(kept) == 1
    assert kept[0]["AETERM"] == "Severe"
    assert kept[0]["AESEQ"] == 3


@pytest.mark.parametrize("invalid_rec_id", ["", "   ", True, False, float("nan"), None])
def test_non_dm_prefer_record_id_invalid_values_fall_back_to_composite_key(
    invalid_rec_id: Any,
) -> None:
    """Blank, boolean, NaN, or missing RECORD_ID values fall back to composite key deduplication."""
    rows = [
        {
            "STUDYID": "S1",
            "DOMAIN": "AE",
            "USUBJID": "U1",
            "AESEQ": 1,
            "RECORD_ID": invalid_rec_id,
            "AETERM": "Initial",
        },
        {
            "STUDYID": "S1",
            "DOMAIN": "AE",
            "USUBJID": "U1",
            "AESEQ": 1,
            "RECORD_ID": invalid_rec_id,
            "AETERM": "Updated",
        },
        {
            "STUDYID": "S1",
            "DOMAIN": "AE",
            "USUBJID": "U1",
            "AESEQ": 2,
            "RECORD_ID": invalid_rec_id,
            "AETERM": "SecondEvent",
        },
    ]

    kept = deduplicate_sdtm_rows(rows, prefer_record_id=True)
    assert [(row["AESEQ"], row["AETERM"]) for row in kept] == [
        (1, "Updated"),
        (2, "SecondEvent"),
    ]
