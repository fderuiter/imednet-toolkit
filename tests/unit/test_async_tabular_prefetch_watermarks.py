"""Unit and parity tests for async tabular prefetch watermark resolution."""

from __future__ import annotations

import csv
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import duckdb
import pandas as pd
import pytest

from imednet.integrations import (
    export_to_csv,
    export_to_dataset_json,
    export_to_duckdb,
    export_to_duckdb_by_form,
    export_to_excel,
    export_to_hive_parquet,
    export_to_json,
    export_to_long_sql,
    export_to_odm,
    export_to_parquet,
    export_to_sql,
    export_to_sql_by_form,
)
from imednet.integrations.dispatcher import (
    _PrefetchedListEndpoint,
    _PrefetchedSyncFacade,
    _resolve_tabular_stream_names,
    async_export,
    export,
)
from imednet.integrations.sink_base import SinkConfig
from imednet.models.forms import Form
from imednet.models.records import Record
from imednet.models.variables import Variable
from imednet_workflows.state_ledger import FileStateProvider


def _make_form(form_id: int, form_key: str) -> Form:
    return Form(form_id=form_id, form_key=form_key, form_name=form_key)


def _make_var(form_id: int, name: str) -> Variable:
    return Variable(form_id=form_id, variable_name=name, label=name, variable_type="text")


def _make_record(
    record_id: int,
    *,
    form_id: int = 1,
    form_key: str = "DM",
    subject_key: str = "S1",
    date_modified: datetime,
    deleted: bool = False,
    data: dict[str, Any] | None = None,
) -> Record:
    return Record(
        study_key="STUDY1",
        record_id=record_id,
        form_id=form_id,
        form_key=form_key,
        subject_key=subject_key,
        date_modified=date_modified,
        deleted=deleted,
        record_data=data or {"VAL": f"v{record_id}"},
    )


class _RecordingAsyncEndpoint:
    """Async list endpoint recording every call's kwargs and applying basic server filters."""

    def __init__(self, items: list[Any]) -> None:
        self._items = items
        self.calls: list[dict[str, Any]] = []

    async def list(self, **kwargs: Any) -> list[Any]:
        self.calls.append(dict(kwargs))
        endpoint = _PrefetchedListEndpoint(self._items)
        return list(endpoint.list(**kwargs))


class _FakeAsyncSDK:
    """Minimal AsyncImednetFacade-compatible fake SDK for async_export tests."""

    def __init__(
        self,
        *,
        forms: list[Form],
        variables: list[Variable],
        records: list[Record],
    ) -> None:
        self._forms = forms
        self._variables = variables
        self._records = records
        self.forms = _RecordingAsyncEndpoint(forms)
        self.variables = _RecordingAsyncEndpoint(variables)
        self.records = _RecordingAsyncEndpoint(records)

    async def get_forms(self, study_key: str, **_filters: Any) -> list[Form]:
        _ = study_key
        return list(self._forms)

    async def get_variables(self, study_key: str, **_filters: Any) -> list[Variable]:
        _ = study_key
        return list(self._variables)

    async def get_records(self, study_key: str, **_filters: Any) -> list[Record]:
        _ = study_key
        return await self.records.list(**_filters)


class _FakeSyncSDK:
    """Minimal synchronous ImednetFacade-compatible fake SDK for parity tests."""

    def __init__(
        self,
        *,
        forms: list[Form],
        variables: list[Variable],
        records: list[Record],
    ) -> None:
        self._forms = forms
        self._variables = variables
        self._records = records
        self.forms = _PrefetchedListEndpoint(forms)
        self.variables = _PrefetchedListEndpoint(variables)
        self.records = _PrefetchedListEndpoint(records)

    def get_forms(self, study_key: str, **_filters: Any) -> list[Form]:
        _ = study_key
        return list(self._forms)

    def get_variables(self, study_key: str, **_filters: Any) -> list[Variable]:
        _ = study_key
        return list(self._variables)

    def get_records(self, study_key: str, **_filters: Any) -> list[Record]:
        _ = study_key
        return list(self.records.list(**_filters))


def test_prefetched_list_endpoint_filters_date_modified_predicates() -> None:
    """_PrefetchedListEndpoint.list applies dateModified and date_modified clauses."""
    t1 = datetime(2026, 1, 1, 10, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 1, 2, 10, 0, 0, tzinfo=UTC)
    t3 = datetime(2026, 1, 3, 10, 0, 0, tzinfo=UTC)
    r1 = _make_record(1, date_modified=t1)
    r2 = _make_record(2, date_modified=t2)
    r3 = {"recordId": 3, "formId": 1, "dateModified": t3.isoformat()}
    r_no_ts = {"recordId": 4, "formId": 1}

    ep = _PrefetchedListEndpoint([r1, r2, r3, r_no_ts])

    # Unfiltered returns all items including those without timestamps.
    assert len(list(ep.list())) == 4

    # >= filters out older and missing-timestamp items.
    ge_res = list(ep.list(dateModified=(">=", "2026-01-02T10:00:00Z")))
    assert [r.record_id if isinstance(r, Record) else r["recordId"] for r in ge_res] == [2, 3]

    # > strict lower bound.
    gt_res = list(ep.list(dateModified=(">", t2)))
    assert [r["recordId"] for r in gt_res] == [3]

    # <= and < upper bounds via date_modified alias.
    le_res = list(ep.list(date_modified=("<=", t2)))
    assert [r.record_id for r in le_res] == [1, 2]
    lt_res = list(ep.list(date_modified=("<", t2)))
    assert [r.record_id for r in lt_res] == [1]

    # == and != exact / exclusion bounds.
    eq_res = list(ep.list(dateModified="2026-01-02T10:00:00Z"))
    assert [r.record_id for r in eq_res] == [2]
    ne_res = list(ep.list(dateModified=("!=", t2)))
    assert [r.record_id if isinstance(r, Record) else r["recordId"] for r in ne_res] == [1, 3]

    # Multi-clause list [lower, upper].
    range_res = list(ep.list(dateModified=[(">=", t1), ("<", t3)]))
    assert [r.record_id for r in range_res] == [1, 2]

    # _PrefetchedSyncFacade.get_records delegates to _PrefetchedListEndpoint.list.
    facade = _PrefetchedSyncFacade(MagicMock(), forms=[], variables=[], records=[r1, r2, r3])
    assert [r.record_id for r in facade.get_records("STUDY1", dateModified=("<=", t2))] == [1, 2]


@pytest.mark.parametrize(
    ("target", "func", "config", "kwargs", "expected_streams", "expected_multi"),
    [
        ("csv", export_to_csv, None, {}, ["csv"], False),
        ("parquet", export_to_parquet, None, {}, ["parquet"], False),
        ("excel", export_to_excel, None, {}, ["excel"], False),
        ("json", export_to_json, None, {}, ["json"], False),
        ("json", export_to_json, None, {"hierarchical": True}, ["json_hierarchical"], False),
        ("sql", export_to_sql, None, {"table": "my_tbl"}, ["sql_my_tbl"], False),
        ("duckdb", export_to_duckdb, None, {"table_name": "ddb_tbl"}, ["duckdb_ddb_tbl"], False),
        (
            "long_sql",
            export_to_long_sql,
            None,
            {"table_name": "long_t"},
            ["long_sql_long_t"],
            False,
        ),
        ("odm", export_to_odm, None, {}, ["odm"], False),
        ("dataset_json", export_to_dataset_json, None, {}, ["dataset_json"], False),
        ("dataset-json", export_to_dataset_json, None, {}, ["dataset_json"], False),
        (
            "csv",
            export_to_csv,
            SinkConfig(study_key="STUDY1", stream_name="custom_csv"),
            {},
            ["custom_csv"],
            False,
        ),
        (
            "sql",
            export_to_sql,
            None,
            {"table": "my_tbl", "stream_name": "override_sql"},
            ["override_sql"],
            False,
        ),
        (
            "sql_by_form",
            export_to_sql_by_form,
            None,
            {},
            ["sql_DM", "sql_AE"],
            True,
        ),
        (
            "sql-by-form",
            export_to_sql_by_form,
            None,
            {"stream_name": "custom_sql"},
            ["custom_sql_DM", "custom_sql_AE"],
            True,
        ),
        (
            "duckdb_by_form",
            export_to_duckdb_by_form,
            None,
            {"form_whitelist": [2]},
            ["duckdb_AE"],
            True,
        ),
        (
            "hive_parquet",
            export_to_hive_parquet,
            SinkConfig(study_key="STUDY1", stream_name="lake"),
            {},
            ["lake_DM", "lake_AE"],
            True,
        ),
    ],
)
def test_resolve_tabular_stream_names_all_12_targets(
    target: str,
    func: Any,
    config: SinkConfig | None,
    kwargs: dict[str, Any],
    expected_streams: list[str],
    expected_multi: bool,
) -> None:
    """Shared stream-name resolver matches sync ledger keys across all 12 tabular targets."""
    forms = [_make_form(1, "DM"), _make_form(2, "AE")]
    streams, is_multi = _resolve_tabular_stream_names(
        target,
        func,
        study_key="STUDY1",
        config=config,
        kwargs=kwargs,
        forms=forms,
    )
    assert streams == expected_streams
    assert is_multi is expected_multi


def test_resolve_tabular_stream_names_dict_forms_and_empty_whitelist() -> None:
    """_resolve_tabular_stream_names handles dict forms, incomplete forms, and empty whitelists."""
    dict_forms = [
        {"formId": 1, "formKey": "DM"},
        {"formId": None, "formKey": "SKIP_ID"},
        {"formId": 2, "formKey": ""},
    ]
    streams, is_multi = _resolve_tabular_stream_names(
        "sql_by_form",
        export_to_sql_by_form,
        study_key="STUDY1",
        config=None,
        kwargs={},
        forms=dict_forms,
    )
    assert streams == ["sql_DM"]
    assert is_multi is True

    empty_streams, is_multi_empty = _resolve_tabular_stream_names(
        "hive_parquet",
        export_to_hive_parquet,
        study_key="STUDY1",
        config=None,
        kwargs={"form_whitelist": []},
        forms=dict_forms,
    )
    assert empty_streams == []
    assert is_multi_empty is True


@pytest.mark.asyncio
async def test_async_export_csv_state_provider_kwargs_pushes_watermark_and_prunes_voided(
    tmp_path: Path,
) -> None:
    """async_export with FileStateProvider via kwargs pushes dateModified and prunes voided records."""
    t1 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 1, 2, 12, 0, 0, tzinfo=UTC)
    forms = [_make_form(1, "DM")]
    variables = [_make_var(1, "VAL")]

    initial_records = [
        _make_record(101, date_modified=t1, data={"VAL": "a"}),
        _make_record(102, date_modified=t1, data={"VAL": "b"}),
    ]
    delta_records = [
        _make_record(101, date_modified=t1, data={"VAL": "a"}),
        _make_record(102, date_modified=t2, deleted=True, data={"VAL": "b"}),
        _make_record(103, date_modified=t2, data={"VAL": "c"}),
    ]

    async_out = tmp_path / "async.csv"
    sync_out = tmp_path / "sync.csv"
    async_provider = FileStateProvider(tmp_path / "async_ledger.json")
    sync_provider = FileStateProvider(tmp_path / "sync_ledger.json")

    # Initial run
    await async_export(
        "csv",
        _FakeAsyncSDK(forms=forms, variables=variables, records=initial_records),
        "STUDY1",
        path=async_out,
        state_provider=async_provider,
        mask_phi=False,
    )
    export(
        "csv",
        _FakeSyncSDK(forms=forms, variables=variables, records=initial_records),
        "STUDY1",
        path=sync_out,
        state_provider=sync_provider,
        mask_phi=False,
    )

    # Incremental delta run with voided Record 102 and new Record 103
    delta_sdk = _FakeAsyncSDK(forms=forms, variables=variables, records=delta_records)
    await async_export(
        "csv",
        delta_sdk,
        "STUDY1",
        path=async_out,
        state_provider=async_provider,
        mask_phi=False,
    )
    export(
        "csv",
        _FakeSyncSDK(forms=forms, variables=variables, records=delta_records),
        "STUDY1",
        path=sync_out,
        state_provider=sync_provider,
        mask_phi=False,
    )

    # Upstream prefetch must push down dateModified and must NOT exclude deleted upstream.
    assert len(delta_sdk.records.calls) == 1
    call_kwargs = delta_sdk.records.calls[0]
    assert call_kwargs.get("dateModified") == (">=", "2026-01-01T12:00:00Z")
    assert "deleted" not in call_kwargs

    # Output CSV must prune voided Record 102 and match sync export exactly.
    with async_out.open(encoding="utf-8") as f:
        async_rows = list(csv.DictReader(f))
    with sync_out.open(encoding="utf-8") as f:
        sync_rows = list(csv.DictReader(f))

    assert [r["recordId"] for r in async_rows] == ["101", "103"]
    assert async_rows == sync_rows
    assert async_provider.get_last_timestamp("STUDY1", "csv") == t2


@pytest.mark.asyncio
async def test_async_export_parquet_with_config_and_ledger_path_pushes_watermark(
    tmp_path: Path,
) -> None:
    """async_export pushes persisted watermark via SinkConfig and via incremental+ledger_path."""
    t1 = datetime(2026, 2, 1, 8, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 2, 2, 8, 0, 0, tzinfo=UTC)
    forms = [_make_form(1, "DM")]
    variables = [_make_var(1, "VAL")]

    # Case 1: FileStateProvider via SinkConfig
    ledger_cfg = tmp_path / "cfg_ledger.json"
    provider_cfg = FileStateProvider(ledger_cfg)
    provider_cfg.set_last_timestamp("STUDY1", "parquet", t1)
    sdk_cfg = _FakeAsyncSDK(
        forms=forms,
        variables=variables,
        records=[_make_record(201, date_modified=t2, data={"VAL": "x"})],
    )
    cfg = SinkConfig(study_key="STUDY1", state_provider=provider_cfg, mask_phi=False)
    await async_export("parquet", sdk_cfg, "STUDY1", path=tmp_path / "cfg.parquet", config=cfg)
    assert sdk_cfg.records.calls[0].get("dateModified") == (">=", "2026-02-01T08:00:00Z")
    assert "deleted" not in sdk_cfg.records.calls[0]

    # Case 2: incremental=True + ledger_path via kwargs
    ledger_kw = tmp_path / "kw_ledger.json"
    FileStateProvider(ledger_kw).set_last_timestamp("STUDY1", "parquet", t1)
    sdk_kw = _FakeAsyncSDK(
        forms=forms,
        variables=variables,
        records=[_make_record(202, date_modified=t2, data={"VAL": "y"})],
    )
    await async_export(
        "parquet",
        sdk_kw,
        "STUDY1",
        path=tmp_path / "kw.parquet",
        incremental=True,
        ledger_path=ledger_kw,
        mask_phi=False,
    )
    assert sdk_kw.records.calls[0].get("dateModified") == (">=", "2026-02-01T08:00:00Z")
    assert "deleted" not in sdk_kw.records.calls[0]

    # Case 3: incremental=True + ledger_path via SinkConfig
    ledger_sc = tmp_path / "sc_ledger.json"
    FileStateProvider(ledger_sc).set_last_timestamp("STUDY1", "custom_pq", t1)
    sdk_sc = _FakeAsyncSDK(
        forms=forms,
        variables=variables,
        records=[_make_record(203, date_modified=t2, data={"VAL": "z"})],
    )
    sc = SinkConfig(
        study_key="STUDY1",
        incremental=True,
        ledger_path=ledger_sc,
        stream_name="custom_pq",
        mask_phi=False,
    )
    await async_export("parquet", sdk_sc, "STUDY1", path=tmp_path / "sc.parquet", config=sc)
    assert sdk_sc.records.calls[0].get("dateModified") == (">=", "2026-02-01T08:00:00Z")
    assert "deleted" not in sdk_sc.records.calls[0]


@pytest.mark.asyncio
async def test_async_export_sql_by_form_divergent_and_missing_watermarks(
    tmp_path: Path,
) -> None:
    """sql_by_form pushes oldest Form watermark when all have checkpoints, and omits if any lacks one."""
    t_old = datetime(2026, 3, 1, 0, 0, 0, tzinfo=UTC)
    t_mid = datetime(2026, 3, 2, 0, 0, 0, tzinfo=UTC)
    t_new = datetime(2026, 3, 3, 0, 0, 0, tzinfo=UTC)
    forms = [_make_form(1, "DM"), _make_form(2, "AE")]
    variables = [_make_var(1, "VAL"), _make_var(2, "VAL")]
    records = [
        _make_record(1, form_id=1, form_key="DM", date_modified=t_old, data={"VAL": "dm_old"}),
        _make_record(2, form_id=1, form_key="DM", date_modified=t_new, data={"VAL": "dm_new"}),
        _make_record(3, form_id=2, form_key="AE", date_modified=t_old, data={"VAL": "ae_stale"}),
        _make_record(4, form_id=2, form_key="AE", date_modified=t_new, data={"VAL": "ae_new"}),
    ]

    # Divergent checkpoints: DM at t_old, AE at t_mid -> upstream uses min(t_old, t_mid) = t_old.
    db_file = tmp_path / "divergent.sqlite"
    provider = FileStateProvider(tmp_path / "sql_by_form_ledger.json")
    provider.set_last_timestamp("STUDY1", "sql_DM", t_old)
    provider.set_last_timestamp("STUDY1", "sql_AE", t_mid)

    sdk = _FakeAsyncSDK(forms=forms, variables=variables, records=records)
    await async_export(
        "sql_by_form",
        sdk,
        "STUDY1",
        conn_str=f"sqlite:///{db_file}",
        state_provider=provider,
        mask_phi=False,
    )

    assert sdk.records.calls[0].get("dateModified") == (">=", "2026-03-01T00:00:00Z")
    assert "deleted" not in sdk.records.calls[0]

    with sqlite3.connect(db_file) as conn:
        dm_ids = [row[0] for row in conn.execute('SELECT recordId FROM "DM" ORDER BY recordId')]
        ae_ids = [row[0] for row in conn.execute('SELECT recordId FROM "AE" ORDER BY recordId')]
    # DM watermark was t_old (receives 1 and 2); AE watermark was t_mid (skips stale 3, receives 4).
    assert dm_ids == [1, 2]
    assert ae_ids == [4]

    # Missing checkpoint on AE -> upstream omits dateModified completely.
    db_missing = tmp_path / "missing.sqlite"
    provider_partial = FileStateProvider(tmp_path / "partial_ledger.json")
    provider_partial.set_last_timestamp("STUDY1", "sql_DM", t_mid)
    sdk_partial = _FakeAsyncSDK(forms=forms, variables=variables, records=records)
    await async_export(
        "sql_by_form",
        sdk_partial,
        "STUDY1",
        conn_str=f"sqlite:///{db_missing}",
        state_provider=provider_partial,
        mask_phi=False,
    )
    assert "dateModified" not in sdk_partial.records.calls[0]
    assert "deleted" not in sdk_partial.records.calls[0]

    # With form_whitelist=[1], only DM is considered, so DM's checkpoint IS pushed down.
    db_wl = tmp_path / "wl.sqlite"
    provider_wl = FileStateProvider(tmp_path / "wl_ledger.json")
    provider_wl.set_last_timestamp("STUDY1", "sql_DM", t_mid)
    sdk_wl = _FakeAsyncSDK(forms=forms, variables=variables, records=records)
    await async_export(
        "sql_by_form",
        sdk_wl,
        "STUDY1",
        conn_str=f"sqlite:///{db_wl}",
        form_whitelist=[1],
        state_provider=provider_wl,
        mask_phi=False,
    )
    assert sdk_wl.records.calls[0].get("dateModified") == (">=", "2026-03-02T00:00:00Z")


@pytest.mark.asyncio
async def test_async_export_duckdb_by_form_and_hive_parquet_divergent_watermarks(
    tmp_path: Path,
) -> None:
    """duckdb_by_form and hive_parquet push min Form watermark and filter per Form."""
    t_old = datetime(2026, 4, 1, 0, 0, 0, tzinfo=UTC)
    t_mid = datetime(2026, 4, 2, 0, 0, 0, tzinfo=UTC)
    t_new = datetime(2026, 4, 3, 0, 0, 0, tzinfo=UTC)
    forms = [_make_form(1, "DM"), _make_form(2, "AE")]
    variables = [_make_var(1, "VAL"), _make_var(2, "VAL")]
    records = [
        _make_record(11, form_id=1, form_key="DM", date_modified=t_old, data={"VAL": "dm1"}),
        _make_record(12, form_id=2, form_key="AE", date_modified=t_old, data={"VAL": "ae_stale"}),
        _make_record(13, form_id=2, form_key="AE", date_modified=t_new, data={"VAL": "ae_new"}),
    ]

    # duckdb_by_form
    ddb_path = tmp_path / "forms.duckdb"
    ddb_provider = FileStateProvider(tmp_path / "ddb_ledger.json")
    ddb_provider.set_last_timestamp("STUDY1", "duckdb_DM", t_old)
    ddb_provider.set_last_timestamp("STUDY1", "duckdb_AE", t_mid)
    ddb_sdk = _FakeAsyncSDK(forms=forms, variables=variables, records=records)
    await async_export(
        "duckdb_by_form",
        ddb_sdk,
        "STUDY1",
        db_path=ddb_path,
        state_provider=ddb_provider,
        mask_phi=False,
    )
    assert ddb_sdk.records.calls[0].get("dateModified") == (">=", "2026-04-01T00:00:00Z")
    conn = duckdb.connect(str(ddb_path))
    try:
        ae_ids = [
            r[0] for r in conn.execute('SELECT recordId FROM "AE" ORDER BY recordId').fetchall()
        ]
    finally:
        conn.close()
    assert ae_ids == [13]

    # hive_parquet
    hive_dir = tmp_path / "hive"
    hive_provider = FileStateProvider(tmp_path / "hive_ledger.json")
    hive_provider.set_last_timestamp("STUDY1", "hive_parquet_DM", t_old)
    hive_provider.set_last_timestamp("STUDY1", "hive_parquet_AE", t_mid)
    hive_sdk = _FakeAsyncSDK(forms=forms, variables=variables, records=records)
    await async_export(
        "hive_parquet",
        hive_sdk,
        "STUDY1",
        base_dir=hive_dir,
        state_provider=hive_provider,
        mask_phi=False,
    )
    assert hive_sdk.records.calls[0].get("dateModified") == (">=", "2026-04-01T00:00:00Z")
    ae_files = list((hive_dir / "study_key=STUDY1" / "form_key=AE").rglob("*.parquet"))
    assert ae_files
    ae_df = pd.concat([pd.read_parquet(p) for p in ae_files], ignore_index=True)
    assert list(ae_df["recordId"]) == [13]


@pytest.mark.asyncio
async def test_async_export_custom_stream_and_table_keys_and_no_prefetch_commit_on_failure(
    tmp_path: Path,
) -> None:
    """Custom table/hierarchical keys resolve exact checkpoints and failures do not advance state."""
    t1 = datetime(2026, 5, 1, 0, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 5, 2, 0, 0, 0, tzinfo=UTC)
    forms = [_make_form(1, "DM")]
    variables = [_make_var(1, "VAL")]
    records = [_make_record(301, date_modified=t2, data={"VAL": "v"})]

    # hierarchical=True on json uses "json_hierarchical"
    hier_provider = FileStateProvider(tmp_path / "hier_ledger.json")
    hier_provider.set_last_timestamp("STUDY1", "json_hierarchical", t1)
    hier_sdk = _FakeAsyncSDK(forms=forms, variables=variables, records=records)
    await async_export(
        "json",
        hier_sdk,
        "STUDY1",
        path=tmp_path / "hier.json",
        hierarchical=True,
        state_provider=hier_provider,
        mask_phi=False,
    )
    assert hier_sdk.records.calls[0].get("dateModified") == (">=", "2026-05-01T00:00:00Z")

    # sql with custom table uses "sql_<table>"
    sql_provider = FileStateProvider(tmp_path / "sql_ledger.json")
    sql_provider.set_last_timestamp("STUDY1", "sql_custom_records", t1)
    sql_sdk = _FakeAsyncSDK(forms=forms, variables=variables, records=records)
    await async_export(
        "sql",
        sql_sdk,
        "STUDY1",
        table="custom_records",
        conn_str=f"sqlite:///{tmp_path / 'tbl.sqlite'}",
        state_provider=sql_provider,
        mask_phi=False,
    )
    assert sql_sdk.records.calls[0].get("dateModified") == (">=", "2026-05-01T00:00:00Z")

    # Failed downstream export must NOT advance the checkpoint read during prefetch.
    fail_provider = FileStateProvider(tmp_path / "fail_ledger.json")
    fail_provider.set_last_timestamp("STUDY1", "csv", t1)
    fail_sdk = _FakeAsyncSDK(forms=forms, variables=variables, records=records)
    bad_path = tmp_path / "not_a_file_dir"
    bad_path.mkdir()
    with pytest.raises(OSError):
        await async_export(
            "csv",
            fail_sdk,
            "STUDY1",
            path=bad_path,
            state_provider=fail_provider,
            mask_phi=False,
        )
    assert fail_sdk.records.calls[0].get("dateModified") == (">=", "2026-05-01T00:00:00Z")
    assert fail_provider.get_last_timestamp("STUDY1", "csv") == t1
