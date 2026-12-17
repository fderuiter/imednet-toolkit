"""Unit tests for study-scoped PHI masking in raw Snowflake warehouse post-processing."""

from __future__ import annotations

import json
from types import ModuleType
from typing import Any
from unittest.mock import MagicMock

import pytest

from imednet.integrations import enrichment as enrichment_mod
from imednet.models.records import Record
from imednet.models.study_config import StudyConfiguration
from imednet.spi.utils import build_study_sensitivity_registry
from imednet_sinks import warehouse as wh_mod
from imednet_sinks.warehouse import (
    AsyncSnowflakeExportSink,
    SnowflakeExportSink,
    SnowflakeSinkConfig,
    _has_sensitive_record_metadata,
    _post_process_warehouse,
    _records_to_arrow_table,
)


class _CustomDictMapper:
    """Minimal custom raw mapper returning a dict payload."""

    as_sdtm = False

    def __init__(self, *, mask_phi: bool | None = None) -> None:
        if mask_phi is not None:
            self.mask_phi = mask_phi

    def map_record(self, record: Any, *, study_key: str | None = None) -> dict[str, Any]:
        return {
            "study_key": study_key or record.study_key,
            "record_id": record.record_id,
            "subject_key": record.subject_key,
            "record_data": dict(record.record_data),
        }


class _CustomJsonStringMapper:
    """Minimal custom raw mapper returning a camelCase row with JSON-string recordData."""

    as_sdtm = False

    def __init__(self, *, mask_phi: bool | None = None) -> None:
        if mask_phi is not None:
            self.mask_phi = mask_phi

    def map_record(self, record: Any, *, study_key: str | None = None) -> dict[str, Any]:
        return {
            "studyKey": study_key or record.study_key,
            "recordId": record.record_id,
            "subjectKey": record.subject_key,
            "recordData": json.dumps(record.record_data),
        }


def _sample_phi_record(study_key: str = "S_PHI") -> Record:
    return Record(
        record_id=101,
        study_key=study_key,
        subject_key="SUBJ-101",
        visit_id=1,
        form_id=10,
        form_key="DEMO",
        record_data={
            "hospital_mrn": "MRN-99999",
            "email": "patient@example.org",
            "glucose": 98,
        },
    )


def _patch_fake_snowflake_and_pyarrow(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[list[dict[str, Any]]], MagicMock]:
    sf = ModuleType("snowflake.connector")
    conn = MagicMock()
    cursor = MagicMock()
    cursor.fetchall.return_value = []
    conn.cursor.return_value = cursor
    sf.connect = MagicMock(return_value=conn)  # type: ignore[attr-defined]

    pa = ModuleType("pyarrow")
    pq = ModuleType("pyarrow.parquet")
    staged_rows: list[list[dict[str, Any]]] = []

    def _from_pylist(rows: list[dict[str, Any]]) -> Any:
        staged_rows.append(rows)
        tbl = MagicMock()
        tbl.column_names = list(rows[0].keys()) if rows else []
        return tbl

    def _from_pydict(cols: dict[str, list[Any]]) -> Any:
        n_rows = len(next(iter(cols.values()))) if cols else 0
        rows = [{k: vals[i] for k, vals in cols.items()} for i in range(n_rows)]
        staged_rows.append(rows)
        tbl = MagicMock()
        tbl.column_names = list(cols.keys())
        return tbl

    pa.Table = MagicMock()  # type: ignore[attr-defined]
    pa.Table.from_pylist = MagicMock(side_effect=_from_pylist)
    pa.Table.from_pydict = MagicMock(side_effect=_from_pydict)
    pq.write_table = MagicMock()  # type: ignore[attr-defined]

    def _fake_dep(name: str, _extra: str) -> Any:
        if name == "snowflake.connector":
            return sf
        if name == "pyarrow":
            return pa
        if name == "pyarrow.parquet":
            return pq
        raise AssertionError(f"Unexpected optional dependency {name}")

    monkeypatch.setattr(wh_mod, "_require_optional_dep", _fake_dep)
    return staged_rows, pq


def test_records_to_arrow_table_custom_raw_mappers_mask_study_phi(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Custom dict and JSON-string raw mappers mask study PHI in flattened columns and JSON payloads."""
    study_cfg = StudyConfiguration(studyKey="S_PHI", phiFields=["hospital_mrn"])
    monkeypatch.setattr(
        enrichment_mod,
        "resolve_study_configuration",
        lambda sk: study_cfg if sk == "S_PHI" else None,
    )
    rec = _sample_phi_record("S_PHI")

    # 1. Custom dict mapper
    dict_tbl = _records_to_arrow_table(
        [rec],
        mask_phi=True,
        study_key="S_PHI",
        mapper=_CustomDictMapper(),
    )
    dict_row = dict_tbl.to_pylist()[0]
    assert dict_row["hospital_mrn"] == "***MASKED***"
    assert dict_row["email"] == "***MASKED***"
    assert dict_row["glucose"] == 98
    dict_payload = json.loads(dict_row["record_data"])
    assert dict_payload["hospital_mrn"] == "***MASKED***"
    assert dict_payload["email"] == "***MASKED***"
    assert dict_payload["glucose"] == 98

    # 2. Custom JSON-string mapper (camelCase recordData)
    json_tbl = _records_to_arrow_table(
        [rec],
        mask_phi=True,
        study_key="S_PHI",
        mapper=_CustomJsonStringMapper(),
    )
    json_row = json_tbl.to_pylist()[0]
    assert json_row["hospitalMrn"] == "***MASKED***"
    assert json_row["email"] == "***MASKED***"
    assert json_row["glucose"] == 98
    json_payload = json.loads(json_row["recordData"])
    assert json_payload["hospital_mrn"] == "***MASKED***"
    assert json_payload["email"] == "***MASKED***"
    assert json_payload["glucose"] == 98


def test_records_to_arrow_table_respects_mask_phi_false_for_custom_raw_mappers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Custom raw mappers do not mask PHI when mask_phi=False or mapper.mask_phi=False."""
    study_cfg = StudyConfiguration(studyKey="S_PHI", phiFields=["hospital_mrn"])
    monkeypatch.setattr(
        enrichment_mod,
        "resolve_study_configuration",
        lambda sk: study_cfg if sk == "S_PHI" else None,
    )
    rec = _sample_phi_record("S_PHI")

    tbl_flag_off = _records_to_arrow_table(
        [rec],
        mask_phi=False,
        study_key="S_PHI",
        mapper=_CustomDictMapper(),
    )
    row_flag_off = tbl_flag_off.to_pylist()[0]
    assert row_flag_off["hospital_mrn"] == "MRN-99999"
    assert row_flag_off["email"] == "patient@example.org"
    assert json.loads(row_flag_off["record_data"])["hospital_mrn"] == "MRN-99999"

    tbl_mapper_off = _records_to_arrow_table(
        [rec],
        mask_phi=True,
        study_key="S_PHI",
        mapper=_CustomJsonStringMapper(mask_phi=False),
    )
    row_mapper_off = tbl_mapper_off.to_pylist()[0]
    assert row_mapper_off["hospitalMrn"] == "MRN-99999"
    assert row_mapper_off["email"] == "patient@example.org"
    assert json.loads(row_mapper_off["recordData"])["hospital_mrn"] == "MRN-99999"


def test_post_process_warehouse_direct_study_phi_masking_and_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Direct _post_process_warehouse calls resolve study PHI lazily for dict and JSON-string rows."""
    study_cfg = StudyConfiguration(studyKey="S_PHI", phiFields=["hospital_mrn", "badge_code"])
    monkeypatch.setattr(
        enrichment_mod,
        "resolve_study_configuration",
        lambda sk: study_cfg if sk == "S_PHI" else None,
    )

    # 1. snake_case dict row
    out_dict = _post_process_warehouse(
        {
            "study_key": "S_PHI",
            "record_id": 1,
            "record_data": {
                "hospital_mrn": "MRN-99999",
                "email": "a@example.org",
                "glucose": 100,
            },
        },
        mask_phi=True,
    )
    assert out_dict["hospital_mrn"] == "***MASKED***"
    assert out_dict["email"] == "***MASKED***"
    assert out_dict["glucose"] == 100
    assert json.loads(out_dict["record_data"])["hospital_mrn"] == "***MASKED***"
    assert json.loads(out_dict["record_data"])["email"] == "***MASKED***"

    # 2. camelCase JSON-string row
    out_json = _post_process_warehouse(
        {
            "studyKey": "S_PHI",
            "recordId": 2,
            "recordData": json.dumps(
                {
                    "hospital_mrn": "MRN-99999",
                    "email": "b@example.org",
                    "glucose": 101,
                }
            ),
        },
        mask_phi=True,
    )
    assert out_json["hospitalMrn"] == "***MASKED***"
    assert out_json["email"] == "***MASKED***"
    assert out_json["glucose"] == 101
    parsed_rd = json.loads(out_json["recordData"])
    assert parsed_rd["hospital_mrn"] == "***MASKED***"
    assert parsed_rd["email"] == "***MASKED***"

    # 3. _record_data_masked=True still masks sensitive extra_meta via active_registry
    out_extra = _post_process_warehouse(
        {
            "study_key": "S_PHI",
            "record_id": 3,
            "badge_code": "BADGE-77",
            "record_data": {"glucose": 102},
        },
        mask_phi=True,
        _record_data_masked=True,
    )
    assert out_extra["badge_code"] == "***MASKED***"

    # 4. _has_sensitive_record_metadata honours custom registry
    assert _has_sensitive_record_metadata() is False
    custom_reg = build_study_sensitivity_registry({"keywords"})
    assert _has_sensitive_record_metadata(custom_reg) is True


def test_snowflake_export_sink_masks_extra_study_config_for_custom_raw_mapper(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """SnowflakeExportSink forwards config so SinkConfig.extra['study_config'] masks custom raw mappers."""
    staged_rows, _pq = _patch_fake_snowflake_and_pyarrow(monkeypatch)
    study_cfg = StudyConfiguration(studyKey="S_EXTRA_SYNC", phiFields=["hospital_mrn"])
    cfg = SnowflakeSinkConfig(
        study_key="S_EXTRA_SYNC",
        account="acct",
        user="svc",
        password="secret",  # pragma: allowlist secret
        database="CLINICAL",
        schema="RAW",
        warehouse="WH",
        stage="STG",
        table="RECORDS",
        local_staging_dir=str(tmp_path),
        mask_phi=True,
        extra={"study_config": study_cfg},
    )
    rec = _sample_phi_record("S_EXTRA_SYNC")

    with SnowflakeExportSink(cfg) as sink:
        monkeypatch.setattr(sink, "_get_mapper", lambda *_a, **_kw: _CustomJsonStringMapper())
        assert sink.write_batch([rec], batch_id="S_EXTRA_SYNC/DEMO/0") == 1

    assert len(staged_rows) == 1
    row = staged_rows[0][0]
    assert row["hospitalMrn"] == "***MASKED***"
    assert row["email"] == "***MASKED***"
    assert row["glucose"] == 98
    payload = json.loads(row["recordData"])
    assert payload["hospital_mrn"] == "***MASKED***"
    assert payload["email"] == "***MASKED***"


@pytest.mark.asyncio
async def test_async_snowflake_export_sink_masks_extra_study_config_for_custom_raw_mapper(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """AsyncSnowflakeExportSink forwards config so SinkConfig.extra['study_config'] masks custom raw mappers."""
    staged_rows, _pq = _patch_fake_snowflake_and_pyarrow(monkeypatch)
    study_cfg = StudyConfiguration(studyKey="S_EXTRA_ASYNC", phiFields=["hospital_mrn"])
    cfg = SnowflakeSinkConfig(
        study_key="S_EXTRA_ASYNC",
        account="acct",
        user="svc",
        password="secret",  # pragma: allowlist secret
        database="CLINICAL",
        schema="RAW",
        warehouse="WH",
        stage="STG",
        table="RECORDS",
        local_staging_dir=str(tmp_path),
        mask_phi=True,
        extra={"study_config": study_cfg},
    )
    rec = _sample_phi_record("S_EXTRA_ASYNC")

    async with AsyncSnowflakeExportSink(cfg) as sink:
        monkeypatch.setattr(sink, "_get_mapper", lambda *_a, **_kw: _CustomDictMapper())
        assert await sink.write_batch([rec], batch_id="S_EXTRA_ASYNC/DEMO/0") == 1

    assert len(staged_rows) == 1
    row = staged_rows[0][0]
    assert row["hospital_mrn"] == "***MASKED***"
    assert row["email"] == "***MASKED***"
    assert row["glucose"] == 98
    payload = json.loads(row["record_data"])
    assert payload["hospital_mrn"] == "***MASKED***"
    assert payload["email"] == "***MASKED***"
