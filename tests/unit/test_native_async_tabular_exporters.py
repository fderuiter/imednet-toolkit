"""Comprehensive tests for native async tabular exporters."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
import threading
import time
import tracemalloc
import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator, Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd
import pyarrow.dataset as ds
import pytest

from imednet.integrations import (
    SinkConfig,
    async_export,
    async_export_to_csv,
    async_export_to_duckdb_by_form,
    async_export_to_hive_parquet,
    async_export_to_json,
    async_export_to_sql_by_form,
    export,
    register_tabular_target,
)
from imednet.integrations import (
    dispatcher as dispatcher_mod,
)
from imednet.integrations.dispatcher import _registry
from imednet.models.forms import Form
from imednet.models.intervals import Interval
from imednet.models.records import Record
from imednet.models.sites import Site
from imednet.models.studies import Study
from imednet.models.subjects import Subject
from imednet.models.variables import Variable
from imednet.models.visits import Visit
from imednet.utils.async_bridge import SyncToAsyncFacadeAdapter
from imednet.utils.tabular import MASKED_SENTINEL

ALL_12_TARGETS: tuple[str, ...] = (
    "csv",
    "parquet",
    "excel",
    "json",
    "sql",
    "duckdb",
    "long_sql",
    "sql_by_form",
    "duckdb_by_form",
    "hive_parquet",
    "odm",
    "dataset_json",
)


# ---------------------------------------------------------------------------
# Lightweight Dual Sync/Async Fake SDKs for Parity & Concurrency Testing
# ---------------------------------------------------------------------------


class _SyncListEndpoint:
    def __init__(self, items: Sequence[Any]) -> None:
        self._items = list(items)

    def list(self, study_key: str | None = None, **kwargs: Any) -> list[Any]:
        form_ids = kwargs.get("formId")
        if form_ids is not None:
            allowed = {form_ids} if isinstance(form_ids, int) else set(form_ids)
            return [x for x in self._items if getattr(x, "form_id", None) in allowed]
        return list(self._items)

    def iter_all(self, study_key: str | None = None, **kwargs: Any) -> Iterator[Any]:
        yield from self.list(study_key=study_key, **kwargs)


class _AsyncListEndpoint:
    def __init__(self, items: Sequence[Any], *, delay: float = 0.0) -> None:
        self._items = list(items)
        self._delay = delay
        self.call_count = 0

    async def list(self, study_key: str | None = None, **kwargs: Any) -> list[Any]:
        self.call_count += 1
        if self._delay > 0:
            await asyncio.sleep(self._delay)
        form_ids = kwargs.get("formId")
        if form_ids is not None:
            allowed = {form_ids} if isinstance(form_ids, int) else set(form_ids)
            return [x for x in self._items if getattr(x, "form_id", None) in allowed]
        return list(self._items)

    async def iter_pages(
        self, study_key: str | None = None, **kwargs: Any
    ) -> AsyncIterator[list[Any]]:
        items = await self.list(study_key=study_key, **kwargs)
        if items:
            yield items


class _AsyncGeneratorRecordsEndpoint:
    """Streams N synthetic records lazily without holding them all in memory."""

    def __init__(self, count: int, *, page_size: int = 500) -> None:
        self._count = count
        self._page_size = page_size

    def _make_record(self, study_key: str | None, idx: int, base_ts: datetime) -> Record:
        is_dm = (idx % 2) == 1
        form_id = 10 if is_dm else 20
        form_key = "DM" if is_dm else "AE"
        data = (
            {"SUBJ_AGE": 30 + (idx % 50), "SEX": "M" if idx % 4 == 1 else "F"}
            if is_dm
            else {"AETERM": f"Event {idx % 20}", "AESEV": "MILD"}
        )
        return Record(
            study_key=study_key or "STUDY1",
            record_id=idx,
            form_id=form_id,
            form_key=form_key,
            subject_id=100 + (idx % 100),
            subject_key=f"SUBJ-{100 + (idx % 100):03d}",
            site_id=1,
            site_name="Site A",
            interval_id=1,
            interval_name="Screening",
            visit_id=1,
            deleted=False,
            date_created=base_ts,
            date_modified=base_ts,
            record_data=data,
        )

    async def list(self, study_key: str | None = None, **kwargs: Any) -> AsyncIterator[Record]:
        base_ts = datetime(2025, 1, 1, tzinfo=UTC)
        for idx in range(1, self._count + 1):
            yield self._make_record(study_key, idx, base_ts)

    async def iter_pages(
        self, study_key: str | None = None, **kwargs: Any
    ) -> AsyncIterator[list[Record]]:
        base_ts = datetime(2025, 1, 1, tzinfo=UTC)
        page: list[Record] = []
        for idx in range(1, self._count + 1):
            page.append(self._make_record(study_key, idx, base_ts))
            if len(page) >= self._page_size:
                yield page
                page = []
        if page:
            yield page


def _sample_study_fixtures() -> dict[str, list[Any]]:
    ts1 = datetime(2025, 2, 1, 10, 0, 0, tzinfo=UTC)
    ts2 = datetime(2025, 2, 2, 12, 0, 0, tzinfo=UTC)
    studies = [Study(study_key="STUDY1", study_name="Phase III Study")]
    forms = [
        Form(form_id=10, form_key="DM", form_name="Demographics"),
        Form(form_id=20, form_key="AE", form_name="Adverse Events"),
    ]
    variables = [
        Variable(
            variable_id=1,
            variable_name="AGE",
            label="Subject Age",
            form_id=10,
            form_key="DM",
            variable_type="integer",
        ),
        Variable(
            variable_id=2,
            variable_name="patient_name",
            label="Patient Name",
            form_id=10,
            form_key="DM",
            variable_type="text",
        ),
        Variable(
            variable_id=3,
            variable_name="AETERM",
            label="Adverse Event Term",
            form_id=20,
            form_key="AE",
            variable_type="text",
        ),
        Variable(
            variable_id=4,
            variable_name="AESEV",
            label="Severity",
            form_id=20,
            form_key="AE",
            variable_type="text",
        ),
    ]
    sites = [Site(site_id=1, site_name="Boston General")]
    intervals = [Interval(interval_id=1, interval_name="Screening")]
    visits = [Visit(visit_id=1, interval_id=1, interval_name="Screening", subject_id=101)]
    subjects = [Subject(subject_id=101, subject_key="SUBJ-001", site_id=1)]
    records = [
        Record(
            study_key="STUDY1",
            record_id=1,
            form_id=10,
            form_key="DM",
            subject_id=101,
            subject_key="SUBJ-001",
            site_id=1,
            interval_id=1,
            visit_id=1,
            deleted=False,
            date_created=ts1,
            date_modified=ts1,
            record_data={"AGE": 42, "patient_name": "Jane Doe"},
        ),
        Record(
            study_key="STUDY1",
            record_id=2,
            form_id=20,
            form_key="AE",
            subject_id=101,
            subject_key="SUBJ-001",
            site_id=1,
            interval_id=1,
            visit_id=1,
            deleted=False,
            date_created=ts2,
            date_modified=ts2,
            record_data={"AETERM": "Headache", "AESEV": "MILD"},
        ),
    ]
    return {
        "studies": studies,
        "forms": forms,
        "variables": variables,
        "sites": sites,
        "intervals": intervals,
        "visits": visits,
        "subjects": subjects,
        "records": records,
        "queries": [],
        "codings": [],
        "users": [],
    }


class _FakeSyncSDK:
    def __init__(self, data: dict[str, list[Any]]) -> None:
        self._client = object()
        for key, items in data.items():
            setattr(self, key, _SyncListEndpoint(items))

    def get_variables(self, study_key: str, **kwargs: Any) -> list[Any]:
        return self.variables.list(study_key=study_key, **kwargs)  # type: ignore[attr-defined]

    def get_forms(self, study_key: str, **kwargs: Any) -> list[Any]:
        return self.forms.list(study_key=study_key, **kwargs)  # type: ignore[attr-defined]

    def get_records(self, study_key: str, **kwargs: Any) -> list[Any]:
        return self.records.list(study_key=study_key, **kwargs)  # type: ignore[attr-defined]

    def get_sites(self, study_key: str, **kwargs: Any) -> list[Any]:
        return self.sites.list(study_key=study_key, **kwargs)  # type: ignore[attr-defined]

    def get_intervals(self, study_key: str, **kwargs: Any) -> list[Any]:
        return self.intervals.list(study_key=study_key, **kwargs)  # type: ignore[attr-defined]

    def get_visits(self, study_key: str, **kwargs: Any) -> list[Any]:
        return self.visits.list(study_key=study_key, **kwargs)  # type: ignore[attr-defined]


class _FakeAsyncSDK:
    def __init__(self, data: dict[str, list[Any]], *, metadata_delay: float = 0.0) -> None:
        self._async_client = object()
        for key, items in data.items():
            delay = metadata_delay if key != "records" else 0.0
            setattr(self, key, _AsyncListEndpoint(items, delay=delay))

    async def get_records(self, study_key: str, **kwargs: Any) -> list[Any]:
        return await self.records.list(study_key=study_key, **kwargs)  # type: ignore[attr-defined]

    async def get_variables(self, study_key: str, **kwargs: Any) -> list[Any]:
        return await self.variables.list(study_key=study_key, **kwargs)  # type: ignore[attr-defined]

    async def get_forms(self, study_key: str, **kwargs: Any) -> list[Any]:
        return await self.forms.list(study_key=study_key, **kwargs)  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# 1. Registry & Native Dispatch Verification (No Prefetch Fallback)
# ---------------------------------------------------------------------------


def test_all_12_builtin_targets_registered_as_native_async() -> None:
    """Every built-in tabular target must be registered in _registry.get_async_tabular."""
    for target in ALL_12_TARGETS:
        handler = _registry.get_async_tabular(target)
        assert handler is not None, f"Target {target!r} is missing native async registration"
        assert asyncio.iscoroutinefunction(handler), f"Target {target!r} handler must be async"


@pytest.mark.asyncio
async def test_all_12_targets_dispatch_natively_without_prefetch_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Calling async_export for any built-in target must never invoke the prefetch fallback."""

    def _forbid(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Built-in async tabular target must not use prefetch fallback")

    monkeypatch.setattr(dispatcher_mod, "_run_tabular_via_async_prefetch", _forbid)
    monkeypatch.setattr(dispatcher_mod, "_PrefetchedSyncFacade", _forbid)

    sdk = _FakeAsyncSDK(_sample_study_fixtures())

    await async_export("csv", sdk, "STUDY1", path=str(tmp_path / "out.csv"))
    await async_export("parquet", sdk, "STUDY1", path=str(tmp_path / "out.parquet"))
    await async_export("excel", sdk, "STUDY1", path=str(tmp_path / "out.xlsx"))
    await async_export("json", sdk, "STUDY1", path=str(tmp_path / "out.json"))
    await async_export(
        "sql",
        sdk,
        "STUDY1",
        table="records_tbl",
        conn_str=f"sqlite:///{tmp_path / 'single.db'}",
    )
    await async_export(
        "duckdb",
        sdk,
        "STUDY1",
        db_path=str(tmp_path / "single.duckdb"),
        table_name="records_tbl",
    )
    await async_export(
        "long_sql",
        sdk,
        "STUDY1",
        table_name="long_tbl",
        conn_str=f"sqlite:///{tmp_path / 'long.db'}",
    )
    await async_export(
        "sql_by_form",
        sdk,
        "STUDY1",
        conn_str=f"sqlite:///{tmp_path / 'by_form.db'}",
    )
    await async_export("duckdb_by_form", sdk, "STUDY1", db_path=str(tmp_path / "by_form.duckdb"))
    await async_export("hive_parquet", sdk, "STUDY1", base_dir=str(tmp_path / "hive"))
    await async_export("odm", sdk, "STUDY1", path=str(tmp_path / "study.xml"))
    await async_export("dataset_json", sdk, "STUDY1", path=str(tmp_path / "dataset_dir"))

    assert (tmp_path / "out.csv").exists()
    assert (tmp_path / "out.parquet").exists()
    assert (tmp_path / "out.xlsx").exists()
    assert (tmp_path / "out.json").exists()
    assert (tmp_path / "single.db").exists()
    assert (tmp_path / "single.duckdb").exists()
    assert (tmp_path / "long.db").exists()
    assert (tmp_path / "by_form.db").exists()
    assert (tmp_path / "by_form.duckdb").exists()
    assert list((tmp_path / "hive").rglob("*.parquet"))
    assert (tmp_path / "study.xml").exists()
    assert list((tmp_path / "dataset_dir").glob("*.json"))


@pytest.mark.asyncio
async def test_third_party_sync_only_target_retains_prefetch_fallback() -> None:
    """Third-party targets registered only via register_tabular_target still use fallback."""
    seen: list[tuple[str, int]] = []

    def _custom_sync_exporter(sdk: Any, study_key: str) -> str:
        recs = list(sdk.records.list(study_key=study_key))
        seen.append((study_key, len(recs)))
        return "custom-ok"

    target_name = "_test_third_party_sync_only_target"
    register_tabular_target(target_name, _custom_sync_exporter)
    try:
        sdk = _FakeAsyncSDK(_sample_study_fixtures())
        result = await async_export(target_name, sdk, "STUDY1")
        assert result == "custom-ok"
        assert seen == [("STUDY1", 2)]
    finally:
        _registry._tabular_targets.pop(target_name, None)


# ---------------------------------------------------------------------------
# 2. Sync vs. Async Output Parity Across All 12 Targets
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sync_async_parity_all_12_targets(tmp_path: Path) -> None:
    """Sync and native async exporters must produce identical clinical outputs & PHI masking."""
    data = _sample_study_fixtures()
    sync_sdk = _FakeSyncSDK(data)
    async_sdk = _FakeAsyncSDK(data)

    sync_dir = tmp_path / "sync"
    async_dir = tmp_path / "async"
    sync_dir.mkdir()
    async_dir.mkdir()

    # 1. CSV
    export("csv", sync_sdk, "STUDY1", path=str(sync_dir / "out.csv"))
    await async_export("csv", async_sdk, "STUDY1", path=str(async_dir / "out.csv"))
    df_sync_csv = pd.read_csv(sync_dir / "out.csv")
    df_async_csv = pd.read_csv(async_dir / "out.csv")
    pd.testing.assert_frame_equal(df_sync_csv, df_async_csv)
    assert MASKED_SENTINEL in df_async_csv["patient_name"].dropna().tolist()
    assert "Jane Doe" not in (async_dir / "out.csv").read_text(encoding="utf-8")

    # 2. Parquet
    export("parquet", sync_sdk, "STUDY1", path=str(sync_dir / "out.parquet"))
    await async_export("parquet", async_sdk, "STUDY1", path=str(async_dir / "out.parquet"))
    pd.testing.assert_frame_equal(
        pd.read_parquet(sync_dir / "out.parquet"),
        pd.read_parquet(async_dir / "out.parquet"),
    )

    # 3. Excel
    export("excel", sync_sdk, "STUDY1", path=str(sync_dir / "out.xlsx"))
    await async_export("excel", async_sdk, "STUDY1", path=str(async_dir / "out.xlsx"))
    pd.testing.assert_frame_equal(
        pd.read_excel(sync_dir / "out.xlsx"),
        pd.read_excel(async_dir / "out.xlsx"),
    )

    # 4a. JSON (flat)
    export("json", sync_sdk, "STUDY1", path=str(sync_dir / "flat.json"))
    await async_export("json", async_sdk, "STUDY1", path=str(async_dir / "flat.json"))
    assert json.loads((sync_dir / "flat.json").read_text(encoding="utf-8")) == json.loads(
        (async_dir / "flat.json").read_text(encoding="utf-8")
    )

    # 4b. JSON (hierarchical)
    export("json", sync_sdk, "STUDY1", path=str(sync_dir / "hier.json"), hierarchical=True)
    await async_export(
        "json", async_sdk, "STUDY1", path=str(async_dir / "hier.json"), hierarchical=True
    )
    assert json.loads((sync_dir / "hier.json").read_text(encoding="utf-8")) == json.loads(
        (async_dir / "hier.json").read_text(encoding="utf-8")
    )

    # 5. SQL
    export(
        "sql",
        sync_sdk,
        "STUDY1",
        table="recs",
        conn_str=f"sqlite:///{sync_dir / 'single.db'}",
    )
    await async_export(
        "sql",
        async_sdk,
        "STUDY1",
        table="recs",
        conn_str=f"sqlite:///{async_dir / 'single.db'}",
    )
    with (
        sqlite3.connect(sync_dir / "single.db") as c1,
        sqlite3.connect(async_dir / "single.db") as c2,
    ):
        pd.testing.assert_frame_equal(
            pd.read_sql("SELECT * FROM recs", c1),
            pd.read_sql("SELECT * FROM recs", c2),
        )

    # 6. DuckDB
    export(
        "duckdb",
        sync_sdk,
        "STUDY1",
        db_path=str(sync_dir / "single.duckdb"),
        table_name="recs",
    )
    await async_export(
        "duckdb",
        async_sdk,
        "STUDY1",
        db_path=str(async_dir / "single.duckdb"),
        table_name="recs",
    )
    with (
        duckdb.connect(str(sync_dir / "single.duckdb")) as d1,
        duckdb.connect(str(async_dir / "single.duckdb")) as d2,
    ):
        pd.testing.assert_frame_equal(
            d1.execute("SELECT * FROM recs").fetchdf(),
            d2.execute("SELECT * FROM recs").fetchdf(),
        )

    # 7. Long SQL
    export(
        "long_sql",
        sync_sdk,
        "STUDY1",
        table_name="long_recs",
        conn_str=f"sqlite:///{sync_dir / 'long.db'}",
    )
    await async_export(
        "long_sql",
        async_sdk,
        "STUDY1",
        table_name="long_recs",
        conn_str=f"sqlite:///{async_dir / 'long.db'}",
    )
    with (
        sqlite3.connect(sync_dir / "long.db") as c1,
        sqlite3.connect(async_dir / "long.db") as c2,
    ):
        pd.testing.assert_frame_equal(
            pd.read_sql("SELECT * FROM long_recs", c1),
            pd.read_sql("SELECT * FROM long_recs", c2),
        )

    # 8. SQL by form
    export("sql_by_form", sync_sdk, "STUDY1", conn_str=f"sqlite:///{sync_dir / 'forms.db'}")
    await async_export(
        "sql_by_form", async_sdk, "STUDY1", conn_str=f"sqlite:///{async_dir / 'forms.db'}"
    )
    with (
        sqlite3.connect(sync_dir / "forms.db") as c1,
        sqlite3.connect(async_dir / "forms.db") as c2,
    ):
        for tbl in ("DM", "AE"):
            pd.testing.assert_frame_equal(
                pd.read_sql(f'SELECT * FROM "{tbl}"', c1),
                pd.read_sql(f'SELECT * FROM "{tbl}"', c2),
            )

    # 9. DuckDB by form
    export("duckdb_by_form", sync_sdk, "STUDY1", db_path=str(sync_dir / "forms.duckdb"))
    await async_export(
        "duckdb_by_form", async_sdk, "STUDY1", db_path=str(async_dir / "forms.duckdb")
    )
    with (
        duckdb.connect(str(sync_dir / "forms.duckdb")) as d1,
        duckdb.connect(str(async_dir / "forms.duckdb")) as d2,
    ):
        for tbl in ("DM", "AE"):
            pd.testing.assert_frame_equal(
                d1.execute(f'SELECT * FROM "{tbl}"').fetchdf(),
                d2.execute(f'SELECT * FROM "{tbl}"').fetchdf(),
            )

    # 10. Hive Parquet
    export("hive_parquet", sync_sdk, "STUDY1", base_dir=str(sync_dir / "hive"))
    await async_export("hive_parquet", async_sdk, "STUDY1", base_dir=str(async_dir / "hive"))
    for fk in ("DM", "AE"):
        df_s = (
            ds.dataset(
                sync_dir / "hive" / "study_key=STUDY1" / f"form_key={fk}",
                ignore_prefixes=[],
            )
            .to_table()
            .to_pandas()
        )
        df_a = (
            ds.dataset(
                async_dir / "hive" / "study_key=STUDY1" / f"form_key={fk}",
                ignore_prefixes=[],
            )
            .to_table()
            .to_pandas()
        )
        assert len(df_a) > 0
        pd.testing.assert_frame_equal(df_s, df_a)

    # 11. CDISC ODM 1.3.2
    export("odm", sync_sdk, "STUDY1", path=str(sync_dir / "study.xml"))
    await async_export("odm", async_sdk, "STUDY1", path=str(async_dir / "study.xml"))
    sync_xml_text = (sync_dir / "study.xml").read_text(encoding="utf-8")
    async_xml_text = (async_dir / "study.xml").read_text(encoding="utf-8")
    assert "Jane Doe" not in async_xml_text
    root_s = ET.fromstring(sync_xml_text)
    root_a = ET.fromstring(async_xml_text)
    assert root_s.tag == root_a.tag
    assert len(list(root_s)) == len(list(root_a))

    # 12. CDISC Dataset-JSON v1.1
    export("dataset_json", sync_sdk, "STUDY1", path=str(sync_dir / "ds_dir"))
    await async_export("dataset_json", async_sdk, "STUDY1", path=str(async_dir / "ds_dir"))
    sync_ds_files = sorted(p.name for p in (sync_dir / "ds_dir").glob("*.json"))
    async_ds_files = sorted(p.name for p in (async_dir / "ds_dir").glob("*.json"))
    assert sync_ds_files == async_ds_files
    assert sync_ds_files
    for fname in sync_ds_files:
        ds_s = json.loads((sync_dir / "ds_dir" / fname).read_text(encoding="utf-8"))
        ds_a = json.loads((async_dir / "ds_dir" / fname).read_text(encoding="utf-8"))
        # Normalize dynamic timestamps & fileOID before asserting structural & row parity
        for payload in (ds_s, ds_a):
            payload.pop("datasetJSONCreationDateTime", None)
            payload.pop("dbLastModifiedDateTime", None)
            payload.pop("fileOID", None)
        assert ds_s == ds_a


# ---------------------------------------------------------------------------
# 3. Concurrent ODM Metadata Prefetch (~1 RTT)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_async_odm_prefetches_metadata_concurrently(tmp_path: Path) -> None:
    """Async ODM export fetches all 9 secondary metadata endpoints concurrently (~1 RTT)."""
    delay_s = 0.05
    sdk = _FakeAsyncSDK(_sample_study_fixtures(), metadata_delay=delay_s)

    start = time.perf_counter()
    await async_export("odm", sdk, "STUDY1", path=str(tmp_path / "concurrent.xml"))
    elapsed = time.perf_counter() - start

    assert (tmp_path / "concurrent.xml").exists()
    # 9 sequential metadata calls at 0.05s each would take >= 0.45s.
    # Concurrent asyncio.gather should complete in ~1 RTT (< 0.25s).
    assert elapsed < 0.25, f"Expected concurrent metadata fetch (<0.25s), took {elapsed:.3f}s"


# ---------------------------------------------------------------------------
# 4. Offloading Ledger Transactions & Sink Writes Off the Event Loop
# ---------------------------------------------------------------------------


class _ThreadTrackingStateProvider:
    """Records which thread enters/exits transactions and reads checkpoints."""

    def __init__(self) -> None:
        self.enter_threads: list[int] = []
        self.exit_threads: list[int] = []
        self.check_threads: list[int] = []
        self._state: dict[tuple[str, str], datetime] = {}

    def get_last_timestamp(self, study_key: str, stream_name: str) -> datetime | None:
        self.check_threads.append(threading.get_ident())
        return self._state.get((study_key, stream_name))

    @contextlib.contextmanager
    def transaction(
        self,
        study_key: str,
        stream_name: str,
        *,
        fallback_timestamp: datetime | None = None,
    ) -> Iterator[dict[str, Any]]:
        self.enter_threads.append(threading.get_ident())
        tx: dict[str, Any] = {
            "last_timestamp": self._state.get((study_key, stream_name), fallback_timestamp),
            "metadata": {},
            "records_processed": 0,
            "new_timestamp": None,
        }
        try:
            yield tx
            if tx.get("new_timestamp") is not None:
                self._state[(study_key, stream_name)] = tx["new_timestamp"]
        finally:
            self.exit_threads.append(threading.get_ident())


@pytest.mark.asyncio
async def test_ledger_transactions_and_sink_writes_run_off_event_loop(tmp_path: Path) -> None:
    """Ledger reads/commits and local sink writes must execute on worker threads."""
    main_tid = threading.get_ident()
    sdk = _FakeAsyncSDK(_sample_study_fixtures())

    # Single-table CSV incremental export
    provider_csv = _ThreadTrackingStateProvider()
    cfg_csv = SinkConfig(study_key="STUDY1", incremental=True, state_provider=provider_csv)
    await async_export("csv", sdk, "STUDY1", path=str(tmp_path / "inc.csv"), config=cfg_csv)
    assert provider_csv.enter_threads, "Expected ledger transaction enter"
    assert provider_csv.exit_threads, "Expected ledger transaction exit"
    assert all(tid != main_tid for tid in provider_csv.enter_threads)
    assert all(tid != main_tid for tid in provider_csv.exit_threads)

    # Multi-form SQL-by-form incremental export
    provider_sql = _ThreadTrackingStateProvider()
    cfg_sql = SinkConfig(study_key="STUDY1", incremental=True, state_provider=provider_sql)
    await async_export(
        "sql_by_form",
        sdk,
        "STUDY1",
        conn_str=f"sqlite:///{tmp_path / 'inc_forms.db'}",
        config=cfg_sql,
    )
    assert provider_sql.enter_threads
    assert provider_sql.exit_threads
    assert all(tid != main_tid for tid in provider_sql.enter_threads)
    assert all(tid != main_tid for tid in provider_sql.exit_threads)


# ---------------------------------------------------------------------------
# 5. Bounded Peak Memory Verification on 20,000 Streamed Records
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["csv", "parquet", "sql_by_form", "hive_parquet"])
async def test_bounded_peak_memory_20k_streamed_records(tmp_path: Path, target: str) -> None:
    """Streaming 20,000 records natively must stay within bounded peak memory."""
    total_records = 20_000
    base = _sample_study_fixtures()
    # Match variables used by _AsyncGeneratorRecordsEndpoint
    base["variables"] = [
        Variable(variable_id=1, variable_name="SUBJ_AGE", label="Age", form_id=10),
        Variable(variable_id=2, variable_name="SEX", label="Sex", form_id=10),
        Variable(variable_id=3, variable_name="AETERM", label="Term", form_id=20),
        Variable(variable_id=4, variable_name="AESEV", label="Severity", form_id=20),
    ]
    sdk = _FakeAsyncSDK(base)
    sdk.records = _AsyncGeneratorRecordsEndpoint(total_records)  # type: ignore[assignment]

    cfg = SinkConfig(study_key="STUDY1", batch_size=500, max_buffered_records=1000)

    tracemalloc.start()
    try:
        if target == "csv":
            out = tmp_path / "big.csv"
            await async_export("csv", sdk, "STUDY1", path=str(out), config=cfg)
            assert len(pd.read_csv(out)) == total_records
        elif target == "parquet":
            out = tmp_path / "big.parquet"
            await async_export("parquet", sdk, "STUDY1", path=str(out), config=cfg)
            assert len(pd.read_parquet(out)) == total_records
        elif target == "sql_by_form":
            out = tmp_path / "big_forms.db"
            await async_export(
                "sql_by_form", sdk, "STUDY1", conn_str=f"sqlite:///{out}", config=cfg
            )
            with sqlite3.connect(out) as conn:
                dm_cnt = conn.execute('SELECT COUNT(*) FROM "DM"').fetchone()[0]
                ae_cnt = conn.execute('SELECT COUNT(*) FROM "AE"').fetchone()[0]
            assert dm_cnt + ae_cnt == total_records
        elif target == "hive_parquet":
            out = tmp_path / "big_hive"
            await async_export("hive_parquet", sdk, "STUDY1", base_dir=str(out), config=cfg)
            dm_cnt = len(
                ds.dataset(
                    out / "study_key=STUDY1" / "form_key=DM",
                    ignore_prefixes=[],
                )
                .to_table()
                .to_pandas()
            )
            ae_cnt = len(
                ds.dataset(
                    out / "study_key=STUDY1" / "form_key=AE",
                    ignore_prefixes=[],
                )
                .to_table()
                .to_pandas()
            )
            assert dm_cnt + ae_cnt == total_records
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    peak_mb = peak_bytes / (1024 * 1024)
    assert peak_mb < 80.0, f"{target} peak memory {peak_mb:.1f} MiB exceeded bounded budget"


# ---------------------------------------------------------------------------
# 6. SDTM Parity, Incremental Watermarks, Voided Reconciliation & Quality Gate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sdtm_sync_async_parity_single_and_multi_form(tmp_path: Path) -> None:
    """SDTM transformation must match between sync and native async single- and multi-form paths."""
    data = _sample_study_fixtures()
    sync_sdk = _FakeSyncSDK(data)
    async_sdk = _FakeAsyncSDK(data)

    sync_dir = tmp_path / "sync_sdtm"
    async_dir = tmp_path / "async_sdtm"
    sync_dir.mkdir()
    async_dir.mkdir()

    # Single-table CSV in SDTM AE mode
    export("csv", sync_sdk, "STUDY1", path=str(sync_dir / "ae.csv"), as_sdtm=True, sdtm_domain="AE")
    await async_export(
        "csv", async_sdk, "STUDY1", path=str(async_dir / "ae.csv"), as_sdtm=True, sdtm_domain="AE"
    )
    df_s_csv = pd.read_csv(sync_dir / "ae.csv")
    df_a_csv = pd.read_csv(async_dir / "ae.csv")
    assert len(df_a_csv) > 0
    pd.testing.assert_frame_equal(df_s_csv, df_a_csv)

    # Multi-form SQL in SDTM mode
    export(
        "sql_by_form",
        sync_sdk,
        "STUDY1",
        conn_str=f"sqlite:///{sync_dir / 'sdtm.db'}",
        as_sdtm=True,
    )
    await async_export(
        "sql_by_form",
        async_sdk,
        "STUDY1",
        conn_str=f"sqlite:///{async_dir / 'sdtm.db'}",
        as_sdtm=True,
    )
    with (
        sqlite3.connect(sync_dir / "sdtm.db") as c1,
        sqlite3.connect(async_dir / "sdtm.db") as c2,
    ):
        for tbl in ("DM", "AE"):
            df_s = pd.read_sql(f'SELECT * FROM "{tbl}"', c1)
            df_a = pd.read_sql(f'SELECT * FROM "{tbl}"', c2)
            assert len(df_a) > 0
            pd.testing.assert_frame_equal(df_s, df_a)

    # Multi-form Hive Parquet in SDTM mode
    export(
        "hive_parquet",
        sync_sdk,
        "STUDY1",
        base_dir=str(sync_dir / "hive_sdtm"),
        as_sdtm=True,
    )
    await async_export(
        "hive_parquet",
        async_sdk,
        "STUDY1",
        base_dir=str(async_dir / "hive_sdtm"),
        as_sdtm=True,
    )
    for fk in ("DM", "AE"):
        df_s = (
            ds.dataset(
                sync_dir / "hive_sdtm" / "study_key=STUDY1" / f"form_key={fk}",
                ignore_prefixes=[],
            )
            .to_table()
            .to_pandas()
        )
        df_a = (
            ds.dataset(
                async_dir / "hive_sdtm" / "study_key=STUDY1" / f"form_key={fk}",
                ignore_prefixes=[],
            )
            .to_table()
            .to_pandas()
        )
        assert len(df_a) > 0
        pd.testing.assert_frame_equal(df_s, df_a)


@pytest.mark.asyncio
async def test_async_incremental_watermark_and_voided_reconciliation(tmp_path: Path) -> None:
    """Native async CSV and Hive Parquet reconcile incremental updates and voided records."""
    state_db = tmp_path / "state.db"

    data = _sample_study_fixtures()
    sdk = _FakeAsyncSDK(data)

    # Run 1: initial incremental export (2 active records)
    csv_path = tmp_path / "inc.csv"
    hive_dir = tmp_path / "inc_hive"
    cfg_csv = SinkConfig(
        study_key="STUDY1",
        incremental=True,
        idempotent=True,
        ledger_path=str(state_db),
    )
    cfg_hive = SinkConfig(
        study_key="STUDY1",
        incremental=True,
        idempotent=True,
        ledger_path=str(state_db),
    )
    await async_export("csv", sdk, "STUDY1", path=str(csv_path), config=cfg_csv)
    await async_export("hive_parquet", sdk, "STUDY1", base_dir=str(hive_dir), config=cfg_hive)

    assert len(pd.read_csv(csv_path)) == 2
    assert (
        len(
            ds.dataset(
                hive_dir / "study_key=STUDY1" / "form_key=AE",
                ignore_prefixes=[],
            )
            .to_table()
            .to_pandas()
        )
        == 1
    )

    # Run 2: record 2 (AE) is voided (deleted=True) at a newer timestamp
    ts3 = datetime(2025, 2, 3, 12, 0, 0, tzinfo=UTC)
    voided_ae = Record(
        study_key="STUDY1",
        record_id=2,
        form_id=20,
        form_key="AE",
        subject_id=101,
        subject_key="SUBJ-001",
        site_id=1,
        interval_id=1,
        visit_id=1,
        deleted=True,
        date_created=data["records"][1].date_created,
        date_modified=ts3,
        record_data={"AETERM": "Headache", "AESEV": "MILD"},
    )
    data2 = dict(data)
    data2["records"] = [data["records"][0], voided_ae]
    sdk2 = _FakeAsyncSDK(data2)

    await async_export("csv", sdk2, "STUDY1", path=str(csv_path), config=cfg_csv)
    await async_export("hive_parquet", sdk2, "STUDY1", base_dir=str(hive_dir), config=cfg_hive)

    df_csv_after = pd.read_csv(csv_path)
    assert list(df_csv_after["recordId"]) == [1]

    ae_dir = hive_dir / "study_key=STUDY1" / "form_key=AE"
    ae_files = list(ae_dir.rglob("*.parquet")) if ae_dir.exists() else []
    ae_rows = len(ds.dataset(ae_dir, ignore_prefixes=[]).to_table().to_pandas()) if ae_files else 0
    assert ae_rows == 0


@pytest.mark.asyncio
async def test_async_quality_gate_executes_on_native_tabular_export(tmp_path: Path) -> None:
    """Quality gate runs seamlessly on native async tabular exports."""
    sdk = _FakeAsyncSDK(_sample_study_fixtures())
    out = tmp_path / "gated.csv"
    await async_export(
        "csv",
        sdk,
        "STUDY1",
        path=str(out),
        quality_gate_enabled=True,
    )
    df = pd.read_csv(out)
    assert len(df) == 2


# ---------------------------------------------------------------------------
# 7. Strict AsyncImednetFacade & SyncToAsyncFacadeAdapter Canonical Methods
# ---------------------------------------------------------------------------


class _StrictAsyncFacade:
    """Strict AsyncImednetFacade double exposing only canonical get_* methods.

    Intentionally omits raw endpoint attributes (`.forms`, `.variables`, `.sites`,
    `.intervals`, `.visits`, `.records`) and any legacy `list_*` methods.
    """

    def __init__(self, data: dict[str, list[Any]]) -> None:
        self._data = {k: list(v) for k, v in data.items()}
        self.calls: list[tuple[str, str | None, dict[str, Any]]] = []

    def _filter_by_form_id(self, items: list[Any], kwargs: dict[str, Any]) -> list[Any]:
        form_ids = kwargs.get("formId")
        if form_ids is not None:
            allowed = {form_ids} if isinstance(form_ids, int) else set(form_ids)
            return [x for x in items if getattr(x, "form_id", None) in allowed]
        return list(items)

    async def get_forms(self, study_key: str | None = None, **kwargs: Any) -> list[Any]:
        self.calls.append(("get_forms", study_key, dict(kwargs)))
        return list(self._data["forms"])

    async def get_variables(self, study_key: str | None = None, **kwargs: Any) -> list[Any]:
        self.calls.append(("get_variables", study_key, dict(kwargs)))
        return self._filter_by_form_id(self._data["variables"], kwargs)

    async def get_sites(self, study_key: str | None = None, **kwargs: Any) -> list[Any]:
        self.calls.append(("get_sites", study_key, dict(kwargs)))
        return list(self._data["sites"])

    async def get_intervals(self, study_key: str | None = None, **kwargs: Any) -> list[Any]:
        self.calls.append(("get_intervals", study_key, dict(kwargs)))
        return list(self._data["intervals"])

    async def get_visits(self, study_key: str | None = None, **kwargs: Any) -> list[Any]:
        self.calls.append(("get_visits", study_key, dict(kwargs)))
        return list(self._data["visits"])

    async def get_records(self, study_key: str | None = None, **kwargs: Any) -> list[Any]:
        self.calls.append(("get_records", study_key, dict(kwargs)))
        return self._filter_by_form_id(self._data["records"], kwargs)


class _StrictSyncFacade:
    """Strict synchronous ImednetFacade double exposing only canonical get_* methods."""

    def __init__(self, data: dict[str, list[Any]]) -> None:
        self._data = {k: list(v) for k, v in data.items()}

    def _filter_by_form_id(self, items: list[Any], kwargs: dict[str, Any]) -> list[Any]:
        form_ids = kwargs.get("formId")
        if form_ids is not None:
            allowed = {form_ids} if isinstance(form_ids, int) else set(form_ids)
            return [x for x in items if getattr(x, "form_id", None) in allowed]
        return list(items)

    def get_forms(self, study_key: str | None = None, **kwargs: Any) -> list[Any]:
        return list(self._data["forms"])

    def get_variables(self, study_key: str | None = None, **kwargs: Any) -> list[Any]:
        return self._filter_by_form_id(self._data["variables"], kwargs)

    def get_sites(self, study_key: str | None = None, **kwargs: Any) -> list[Any]:
        return list(self._data["sites"])

    def get_intervals(self, study_key: str | None = None, **kwargs: Any) -> list[Any]:
        return list(self._data["intervals"])

    def get_visits(self, study_key: str | None = None, **kwargs: Any) -> list[Any]:
        return list(self._data["visits"])

    def get_records(self, study_key: str | None = None, **kwargs: Any) -> list[Any]:
        return self._filter_by_form_id(self._data["records"], kwargs)


class _PartialStrictAsyncFacade:
    """Partial async stub omitting optional metadata lookup methods."""

    def __init__(self, data: dict[str, list[Any]]) -> None:
        self._data = {k: list(v) for k, v in data.items()}

    async def get_forms(self, study_key: str | None = None, **kwargs: Any) -> list[Any]:
        return list(self._data["forms"])

    async def get_variables(self, study_key: str | None = None, **kwargs: Any) -> list[Any]:
        return list(self._data["variables"])

    async def get_records(self, study_key: str | None = None, **kwargs: Any) -> list[Any]:
        return list(self._data["records"])


@pytest.mark.asyncio
@pytest.mark.parametrize("facade_kind", ["strict_facade", "sync_to_async_adapter"])
async def test_strict_facade_and_sync_to_async_adapter_exporters(
    tmp_path: Path,
    facade_kind: str,
) -> None:
    """Async tabular exporters work via canonical get_* methods without raw endpoints."""
    data = _sample_study_fixtures()
    facade: Any
    if facade_kind == "strict_facade":
        facade = _StrictAsyncFacade(data)
    else:
        facade = SyncToAsyncFacadeAdapter(_StrictSyncFacade(data))  # type: ignore[arg-type]

    for endpoint_attr in ("forms", "variables", "sites", "intervals", "visits", "records"):
        assert not hasattr(facade, endpoint_attr)

    # 1. CSV populates siteName and intervalName via _async_prime_mapper_lookup_caches
    csv_path = tmp_path / f"{facade_kind}.csv"
    await async_export_to_csv(facade, "STUDY1", str(csv_path))
    df_csv = pd.read_csv(csv_path)
    assert len(df_csv) == 2
    assert df_csv["siteName"].tolist() == ["Boston General", "Boston General"]
    assert df_csv["intervalName"].tolist() == ["Screening", "Screening"]

    # 2. Hive Parquet writes DM and AE partitions with hydrated lookup fields
    hive_dir = tmp_path / f"{facade_kind}_hive"
    await async_export_to_hive_parquet(facade, "STUDY1", str(hive_dir))
    for fk in ("DM", "AE"):
        part_dir = hive_dir / "study_key=STUDY1" / f"form_key={fk}"
        assert list(part_dir.rglob("*.parquet")), f"Missing parquet files for {fk}"
        df_part = ds.dataset(part_dir, ignore_prefixes=[]).to_table().to_pandas()
        assert len(df_part) == 1
        assert df_part["siteName"].tolist() == ["Boston General"]
        assert df_part["intervalName"].tolist() == ["Screening"]

    # 3. DuckDB by form writes DM and AE tables
    duckdb_path = tmp_path / f"{facade_kind}_forms.duckdb"
    await async_export_to_duckdb_by_form(facade, "STUDY1", str(duckdb_path))
    with duckdb.connect(str(duckdb_path)) as conn:
        tables = {row[0] for row in conn.execute("SHOW TABLES").fetchall()}
        assert {"DM", "AE"}.issubset(tables)
        df_dm = conn.execute('SELECT * FROM "DM"').fetchdf()
        df_ae = conn.execute('SELECT * FROM "AE"').fetchdf()
        assert len(df_dm) == 1
        assert len(df_ae) == 1
        assert df_dm["siteName"].tolist() == ["Boston General"]
        assert df_ae["intervalName"].tolist() == ["Screening"]

    # 4. SQL by form writes DM and AE tables
    sqlite_path = tmp_path / f"{facade_kind}_forms.db"
    await async_export_to_sql_by_form(facade, "STUDY1", f"sqlite:///{sqlite_path}")
    with sqlite3.connect(sqlite_path) as sconn:
        sql_tables = {
            row[0]
            for row in sconn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert {"DM", "AE"}.issubset(sql_tables)
        df_sql_dm = pd.read_sql('SELECT * FROM "DM"', sconn)
        df_sql_ae = pd.read_sql('SELECT * FROM "AE"', sconn)
        assert len(df_sql_dm) == 1
        assert len(df_sql_ae) == 1
        assert df_sql_dm["siteName"].tolist() == ["Boston General"]
        assert df_sql_ae["intervalName"].tolist() == ["Screening"]


@pytest.mark.asyncio
async def test_strict_facade_form_whitelist_and_sdtm_domain_branches(tmp_path: Path) -> None:
    """All three branches of _async_build_form_export_contexts use canonical get_* methods."""
    data = _sample_study_fixtures()

    # Branch 1 (default with populated form_whitelist): passes formId filter to get_variables
    facade_whitelist = _StrictAsyncFacade(data)
    db_wl = tmp_path / "whitelist.db"
    await async_export_to_sql_by_form(
        facade_whitelist,
        "STUDY1",
        f"sqlite:///{db_wl}",
        form_whitelist=[10],
    )
    with sqlite3.connect(db_wl) as conn:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert tables == {"DM"}
        assert len(pd.read_sql('SELECT * FROM "DM"', conn)) == 1
    var_calls = [c for c in facade_whitelist.calls if c[0] == "get_variables"]
    assert var_calls and var_calls[0][2].get("formId") == [10]

    # Branch 2 (empty form_whitelist): fetches forms via get_forms and skips get_variables
    facade_empty = _StrictAsyncFacade(data)
    db_empty = tmp_path / "empty_wl.db"
    await async_export_to_sql_by_form(
        facade_empty,
        "STUDY1",
        f"sqlite:///{db_empty}",
        form_whitelist=[],
    )
    assert any(c[0] == "get_forms" for c in facade_empty.calls)
    assert not any(c[0] == "get_variables" for c in facade_empty.calls)

    # Branch 3 (as_sdtm=True with sdtm_domain): filters forms and fetches variables via get_*
    facade_sdtm = _StrictAsyncFacade(data)
    hive_sdtm = tmp_path / "sdtm_ae_hive"
    await async_export_to_hive_parquet(
        facade_sdtm,
        "STUDY1",
        str(hive_sdtm),
        as_sdtm=True,
        sdtm_domain="AE",
    )
    ae_dir = hive_sdtm / "study_key=STUDY1" / "form_key=AE"
    dm_dir = hive_sdtm / "study_key=STUDY1" / "form_key=DM"
    assert list(ae_dir.rglob("*.parquet"))
    assert not dm_dir.exists()
    df_ae = ds.dataset(ae_dir, ignore_prefixes=[]).to_table().to_pandas()
    assert len(df_ae) == 1


@pytest.mark.asyncio
async def test_partial_strict_facade_omitting_optional_metadata_methods(tmp_path: Path) -> None:
    """Partial stubs omitting optional get_sites/get_intervals/get_visits still export cleanly."""
    facade = _PartialStrictAsyncFacade(_sample_study_fixtures())
    out = tmp_path / "partial.csv"
    await async_export_to_csv(facade, "STUDY1", str(out))
    df = pd.read_csv(out)
    assert len(df) == 2


class _MidStreamRefreshVariablesEndpoint:
    """Async variables endpoint that exposes a newly added variable on refresh calls."""

    def __init__(
        self,
        initial_vars: list[Variable],
        refreshed_vars: list[Variable],
        *,
        fail_on_refresh: bool = False,
    ) -> None:
        self._initial_vars = list(initial_vars)
        self._refreshed_vars = list(refreshed_vars)
        self._fail_on_refresh = fail_on_refresh
        self.calls: list[dict[str, Any]] = []

    async def list(self, study_key: str | None = None, **kwargs: Any) -> list[Variable]:
        self.calls.append({"study_key": study_key, **kwargs})
        if len(self.calls) == 1:
            items = self._initial_vars
        else:
            if self._fail_on_refresh:
                raise RuntimeError("transient metadata outage")
            items = self._refreshed_vars
        form_ids = kwargs.get("formId")
        if form_ids is not None:
            allowed = {form_ids} if isinstance(form_ids, int) else set(form_ids)
            return [v for v in items if v.form_id in allowed]
        return list(items)


class _MidStreamRefreshAsyncSDK:
    """Minimal async SDK exposing newly added mid-stream clinical variables."""

    def __init__(self, *, fail_on_refresh: bool = False) -> None:
        ts1 = datetime(2025, 2, 1, 10, 0, 0, tzinfo=UTC)
        ts2 = datetime(2025, 2, 2, 10, 0, 0, tzinfo=UTC)
        base_vars = [
            Variable(
                variable_id=1,
                variable_name="AGE",
                label="Subject Age",
                form_id=10,
                form_key="DM",
                variable_type="integer",
            ),
        ]
        refreshed_vars = [
            *base_vars,
            Variable(
                variable_id=2,
                variable_name="NEW_BIOMARKER",
                label="New Biomarker",
                form_id=10,
                form_key="DM",
                variable_type="text",
            ),
            Variable(
                variable_id=3,
                variable_name="IGNORED_VAR",
                label="Ignored Variable",
                form_id=10,
                form_key="DM",
                variable_type="text",
            ),
        ]
        self.forms = _AsyncListEndpoint([Form(form_id=10, form_key="DM", form_name="Demographics")])
        self.variables = _MidStreamRefreshVariablesEndpoint(
            base_vars,
            refreshed_vars,
            fail_on_refresh=fail_on_refresh,
        )
        self.sites = _AsyncListEndpoint([Site(site_id=1, site_name="Boston General")])
        self.intervals = _AsyncListEndpoint([Interval(interval_id=1, interval_name="Screening")])
        self.visits = _AsyncListEndpoint(
            [Visit(visit_id=1, interval_id=1, interval_name="Screening", subject_id=101)]
        )
        self.subjects = _AsyncListEndpoint(
            [Subject(subject_id=101, subject_key="SUBJ-001", site_id=1)]
        )
        self.records = _AsyncListEndpoint(
            [
                Record(
                    study_key="STUDY1",
                    record_id=1,
                    form_id=10,
                    form_key="DM",
                    subject_id=101,
                    subject_key="SUBJ-001",
                    site_id=1,
                    interval_id=1,
                    visit_id=1,
                    deleted=False,
                    date_created=ts1,
                    date_modified=ts1,
                    record_data={"AGE": 42},
                ),
                Record(
                    study_key="STUDY1",
                    record_id=2,
                    form_id=10,
                    form_key="DM",
                    subject_id=101,
                    subject_key="SUBJ-001",
                    site_id=1,
                    interval_id=1,
                    visit_id=1,
                    deleted=False,
                    date_created=ts2,
                    date_modified=ts2,
                    record_data={
                        "AGE": 43,
                        "NEW_BIOMARKER": "POSITIVE",
                        "IGNORED_VAR": "SKIP_ME",
                    },
                ),
            ]
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["duckdb_by_form", "sql_by_form"])
async def test_async_by_form_mid_stream_variable_refresh(
    tmp_path: Path,
    target: str,
) -> None:
    """Async by-form exporters refresh per-form variable metadata when unseen variables appear."""
    sdk = _MidStreamRefreshAsyncSDK()
    if target == "duckdb_by_form":
        out_path = tmp_path / "refresh.duckdb"
        await async_export_to_duckdb_by_form(sdk, "STUDY1", str(out_path))  # type: ignore[arg-type]
        with duckdb.connect(str(out_path)) as conn:
            df = conn.execute('SELECT * FROM "DM" ORDER BY recordId').fetchdf()
    else:
        out_path = tmp_path / "refresh.db"
        await async_export_to_sql_by_form(sdk, "STUDY1", f"sqlite:///{out_path}")  # type: ignore[arg-type]
        with sqlite3.connect(out_path) as conn:
            df = pd.read_sql('SELECT * FROM "DM" ORDER BY recordId', conn)

    assert len(sdk.variables.calls) == 2
    assert sdk.variables.calls[1].get("formId") == 10
    assert "NEW_BIOMARKER" in df.columns
    assert df["NEW_BIOMARKER"].iloc[1] == "POSITIVE"


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["duckdb_by_form", "sql_by_form"])
async def test_async_by_form_mid_stream_refresh_respects_variable_whitelist(
    tmp_path: Path,
    target: str,
) -> None:
    """Mid-stream refresh honors variable_whitelist: allowed variables refresh, others do not."""
    # Case 1: NEW_BIOMARKER is whitelisted, IGNORED_VAR is not
    sdk_allowed = _MidStreamRefreshAsyncSDK()
    if target == "duckdb_by_form":
        out_allowed = tmp_path / "wl_allowed.duckdb"
        await async_export_to_duckdb_by_form(
            sdk_allowed,  # type: ignore[arg-type]
            "STUDY1",
            str(out_allowed),
            variable_whitelist=["AGE", "NEW_BIOMARKER"],
        )
        with duckdb.connect(str(out_allowed)) as conn:
            df_allowed = conn.execute('SELECT * FROM "DM" ORDER BY recordId').fetchdf()
    else:
        out_allowed = tmp_path / "wl_allowed.db"
        await async_export_to_sql_by_form(
            sdk_allowed,  # type: ignore[arg-type]
            "STUDY1",
            f"sqlite:///{out_allowed}",
            variable_whitelist=["AGE", "NEW_BIOMARKER"],
        )
        with sqlite3.connect(out_allowed) as conn:
            df_allowed = pd.read_sql('SELECT * FROM "DM" ORDER BY recordId', conn)

    assert len(sdk_allowed.variables.calls) == 2
    assert sdk_allowed.variables.calls[1].get("formId") == 10
    assert "NEW_BIOMARKER" in df_allowed.columns
    assert df_allowed["NEW_BIOMARKER"].iloc[1] == "POSITIVE"
    assert "IGNORED_VAR" not in df_allowed.columns

    # Case 2: Only AGE is whitelisted -> unseen keys are filtered out without refreshing
    sdk_filtered = _MidStreamRefreshAsyncSDK()
    if target == "duckdb_by_form":
        out_filtered = tmp_path / "wl_filtered.duckdb"
        await async_export_to_duckdb_by_form(
            sdk_filtered,  # type: ignore[arg-type]
            "STUDY1",
            str(out_filtered),
            variable_whitelist=["AGE"],
        )
        with duckdb.connect(str(out_filtered)) as conn:
            df_filtered = conn.execute('SELECT * FROM "DM" ORDER BY recordId').fetchdf()
    else:
        out_filtered = tmp_path / "wl_filtered.db"
        await async_export_to_sql_by_form(
            sdk_filtered,  # type: ignore[arg-type]
            "STUDY1",
            f"sqlite:///{out_filtered}",
            variable_whitelist=["AGE"],
        )
        with sqlite3.connect(out_filtered) as conn:
            df_filtered = pd.read_sql('SELECT * FROM "DM" ORDER BY recordId', conn)

    assert len(sdk_filtered.variables.calls) == 1
    assert "NEW_BIOMARKER" not in df_filtered.columns
    assert "IGNORED_VAR" not in df_filtered.columns


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["duckdb_by_form", "sql_by_form"])
async def test_async_by_form_mid_stream_refresh_error_fallback(
    tmp_path: Path,
    target: str,
) -> None:
    """When mid-stream variable refresh fails, export falls back cleanly and writes known columns."""
    sdk = _MidStreamRefreshAsyncSDK(fail_on_refresh=True)
    if target == "duckdb_by_form":
        out_path = tmp_path / "refresh_err.duckdb"
        await async_export_to_duckdb_by_form(sdk, "STUDY1", str(out_path))  # type: ignore[arg-type]
        with duckdb.connect(str(out_path)) as conn:
            df = conn.execute('SELECT * FROM "DM" ORDER BY recordId').fetchdf()
    else:
        out_path = tmp_path / "refresh_err.db"
        await async_export_to_sql_by_form(sdk, "STUDY1", f"sqlite:///{out_path}")  # type: ignore[arg-type]
        with sqlite3.connect(out_path) as conn:
            df = pd.read_sql('SELECT * FROM "DM" ORDER BY recordId', conn)

    assert len(sdk.variables.calls) == 2
    assert len(df) == 2
    assert df["AGE"].tolist() == [42, 43]
    assert "NEW_BIOMARKER" not in df.columns


# ---------------------------------------------------------------------------
# 9. Unified Async Preflight Coordinator (Single-Wave Concurrency)
# ---------------------------------------------------------------------------


class _WaveRecordingAsyncFacade(_StrictAsyncFacade):
    """Strict async facade that deterministically groups concurrent metadata calls into waves."""

    def __init__(self, data: dict[str, list[Any]]) -> None:
        super().__init__(data)
        self.waves: list[list[str]] = []
        self._in_flight = 0
        self._current_wave: list[str] = []

    async def _enter_metadata_wave(self, method_name: str) -> None:
        if self._in_flight == 0:
            self._current_wave = []
            self.waves.append(self._current_wave)
        self._in_flight += 1
        self._current_wave.append(method_name)
        await asyncio.sleep(0)
        self._in_flight -= 1

    async def get_forms(self, study_key: str | None = None, **kwargs: Any) -> list[Any]:
        await self._enter_metadata_wave("get_forms")
        return await super().get_forms(study_key=study_key, **kwargs)

    async def get_variables(self, study_key: str | None = None, **kwargs: Any) -> list[Any]:
        await self._enter_metadata_wave("get_variables")
        return await super().get_variables(study_key=study_key, **kwargs)

    async def get_sites(self, study_key: str | None = None, **kwargs: Any) -> list[Any]:
        await self._enter_metadata_wave("get_sites")
        return await super().get_sites(study_key=study_key, **kwargs)

    async def get_intervals(self, study_key: str | None = None, **kwargs: Any) -> list[Any]:
        await self._enter_metadata_wave("get_intervals")
        return await super().get_intervals(study_key=study_key, **kwargs)

    async def get_visits(self, study_key: str | None = None, **kwargs: Any) -> list[Any]:
        await self._enter_metadata_wave("get_visits")
        return await super().get_visits(study_key=study_key, **kwargs)


@pytest.mark.asyncio
async def test_async_tabular_export_preflight_single_wave_without_and_with_standards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_async_tabular_export executes all independent metadata fetches in one concurrent wave."""
    from imednet.integrations import export as export_mod

    data = _sample_study_fixtures()
    real_async_stream = export_mod.async_run_streaming_export
    captured_preflight_waves: list[list[list[str]]] = []
    active_facade: list[_WaveRecordingAsyncFacade] = []

    async def _spy_async_run_streaming_export(*args: Any, **kwargs: Any) -> int:
        captured_preflight_waves.append([list(w) for w in active_facade[-1].waves])
        return await real_async_stream(*args, **kwargs)

    monkeypatch.setattr(export_mod, "async_run_streaming_export", _spy_async_run_streaming_export)

    # 1. Non-SDTM without standards_profile: variables + lookup caches in one wave
    facade_plain = _WaveRecordingAsyncFacade(data)
    active_facade.append(facade_plain)
    csv_plain = tmp_path / "plain.csv"
    await async_export_to_csv(facade_plain, "STUDY1", str(csv_plain))  # type: ignore[arg-type]
    assert len(captured_preflight_waves[-1]) == 1
    assert set(captured_preflight_waves[-1][0]) == {
        "get_variables",
        "get_sites",
        "get_intervals",
        "get_visits",
    }
    df_plain = pd.read_csv(csv_plain)
    assert df_plain["siteName"].tolist() == ["Boston General", "Boston General"]
    assert df_plain["intervalName"].tolist() == ["Screening", "Screening"]

    # 2. Non-SDTM with standards_profile: forms + variables + lookup caches in one wave
    facade_std = _WaveRecordingAsyncFacade(data)
    active_facade.append(facade_std)
    csv_std = tmp_path / "standards.csv"
    await async_export_to_csv(
        facade_std,  # type: ignore[arg-type]
        "STUDY1",
        str(csv_std),
        standards_profile="drug",
    )
    assert len(captured_preflight_waves[-1]) == 1
    assert set(captured_preflight_waves[-1][0]) == {
        "get_forms",
        "get_variables",
        "get_sites",
        "get_intervals",
        "get_visits",
    }

    # 3. SDTM with mask_phi=True and no sdtm_domain: forms + variables in one wave, no lookups
    facade_sdtm = _WaveRecordingAsyncFacade(data)
    active_facade.append(facade_sdtm)
    csv_sdtm = tmp_path / "sdtm.csv"
    await async_export_to_csv(
        facade_sdtm,  # type: ignore[arg-type]
        "STUDY1",
        str(csv_sdtm),
        as_sdtm=True,
        mask_phi=True,
    )
    assert len(captured_preflight_waves[-1]) == 1
    assert set(captured_preflight_waves[-1][0]) == {"get_forms", "get_variables"}


@pytest.mark.asyncio
async def test_async_hierarchical_json_preflight_single_wave_and_single_intervals_fetch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hierarchical async JSON fetches all metadata in one wave and calls get_intervals once."""
    from imednet.integrations import export as export_mod

    facade = _WaveRecordingAsyncFacade(_sample_study_fixtures())
    real_async_stream = export_mod.async_run_streaming_export
    preflight_waves: list[list[str]] = []

    async def _spy_async_run_streaming_export(*args: Any, **kwargs: Any) -> int:
        preflight_waves.extend(list(w) for w in facade.waves)
        return await real_async_stream(*args, **kwargs)

    monkeypatch.setattr(export_mod, "async_run_streaming_export", _spy_async_run_streaming_export)

    out_path = tmp_path / "hierarchical.json"
    written = await async_export_to_json(
        facade,  # type: ignore[arg-type]
        "STUDY1",
        str(out_path),
        hierarchical=True,
    )
    assert written == 2
    assert len(preflight_waves) == 1
    assert set(preflight_waves[0]) == {
        "get_forms",
        "get_variables",
        "get_sites",
        "get_intervals",
        "get_visits",
    }
    interval_calls = [c for c in facade.calls if c[0] == "get_intervals"]
    assert len(interval_calls) == 1

    payload = json.loads(out_path.read_text(encoding="utf-8"))
    assert payload
    serialized = json.dumps(payload)
    assert "Boston General" in serialized
    assert "Screening" in serialized


@pytest.mark.asyncio
async def test_async_multi_form_exporters_preflight_single_wave(tmp_path: Path) -> None:
    """DuckDB-by-form, SQL-by-form, and Hive Parquet each preflight metadata in one wave."""
    data = _sample_study_fixtures()
    expected_wave = {"get_forms", "get_variables", "get_sites", "get_intervals", "get_visits"}

    # 1. DuckDB by form
    facade_ddb = _WaveRecordingAsyncFacade(data)
    ddb_path = tmp_path / "wave_forms.duckdb"
    await async_export_to_duckdb_by_form(facade_ddb, "STUDY1", str(ddb_path))  # type: ignore[arg-type]
    assert len(facade_ddb.waves) == 1
    assert set(facade_ddb.waves[0]) == expected_wave

    # 2. SQL by form
    facade_sql = _WaveRecordingAsyncFacade(data)
    sql_path = tmp_path / "wave_forms.db"
    await async_export_to_sql_by_form(
        facade_sql,  # type: ignore[arg-type]
        "STUDY1",
        f"sqlite:///{sql_path}",
    )
    assert len(facade_sql.waves) == 1
    assert set(facade_sql.waves[0]) == expected_wave

    # 3. Hive Parquet
    facade_hive = _WaveRecordingAsyncFacade(data)
    hive_dir = tmp_path / "wave_hive"
    await async_export_to_hive_parquet(facade_hive, "STUDY1", str(hive_dir))  # type: ignore[arg-type]
    assert len(facade_hive.waves) == 1
    assert set(facade_hive.waves[0]) == expected_wave


@pytest.mark.asyncio
async def test_async_preflight_skips_lookups_for_empty_whitelists_sdtm_and_warm_caches(
    tmp_path: Path,
) -> None:
    """Lookup caches are skipped for empty whitelists, SDTM mode, and pre-populated mappers."""
    from imednet.integrations.export import (
        _async_prime_mapper_lookup_caches,
        _create_record_mapper,
    )

    data = _sample_study_fixtures()

    # 1. Empty variable_whitelist skips variables and lookup caches
    facade_empty_var = _WaveRecordingAsyncFacade(data)
    await async_export_to_csv(
        facade_empty_var,  # type: ignore[arg-type]
        "STUDY1",
        str(tmp_path / "empty_var.csv"),
        variable_whitelist=[],
    )
    assert facade_empty_var.calls == []

    # 2. Empty form_whitelist in SQL-by-form skips variables and lookup caches
    facade_empty_form = _WaveRecordingAsyncFacade(data)
    await async_export_to_sql_by_form(
        facade_empty_form,  # type: ignore[arg-type]
        "STUDY1",
        f"sqlite:///{tmp_path / 'empty_form.db'}",
        form_whitelist=[],
    )
    called_methods = {c[0] for c in facade_empty_form.calls}
    assert called_methods == {"get_forms"}

    # 3. Invalid SQL connection string fails before metadata preflight
    facade_bad_sql = _WaveRecordingAsyncFacade(data)
    with pytest.raises(Exception):
        await async_export_to_sql_by_form(
            facade_bad_sql,  # type: ignore[arg-type]
            "STUDY1",
            "not-a-valid-sqlalchemy-url",
        )
    assert facade_bad_sql.calls == []

    # 4. _async_prime_mapper_lookup_caches hydrates cold mapper once and skips warm mapper
    facade_prime = _WaveRecordingAsyncFacade(data)
    mapper = _create_record_mapper(facade_prime)
    await _async_prime_mapper_lookup_caches(mapper, facade_prime, "STUDY1")
    assert len(facade_prime.waves) == 1
    assert set(facade_prime.waves[0]) == {"get_sites", "get_intervals", "get_visits"}
    assert mapper._site_map_cache["STUDY1"] == {data["sites"][0].site_id: "Boston General"}
    assert mapper._interval_map_cache["STUDY1"] == {data["intervals"][0].interval_id: "Screening"}

    # Calling again with warm caches issues zero network calls
    await _async_prime_mapper_lookup_caches(mapper, facade_prime, "STUDY1")
    assert len(facade_prime.waves) == 1
