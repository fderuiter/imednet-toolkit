"""Regression tests for SPI mapper lifecycle and label-aware PHI masking in external sinks."""

from __future__ import annotations

import asyncio
import json
import re
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

import imednet.spi.sinks as spi_sinks
from imednet.integrations.enrichment import CentralizedMapper, EnrichmentPipeline
from imednet.integrations.sink_base import (
    AsyncExportSink,
    ExportSink,
    SinkConfig,
    async_run_streaming_export,
    run_streaming_export,
)
from imednet.models.forms import Form
from imednet.models.records import Record
from imednet.models.sdtm import VariableLabelIndex
from imednet.models.study_config import StudyConfiguration
from imednet.models.variables import Variable
from imednet.spi.sinks import get_or_build_sink_mapper
from imednet_sinks import (
    AsyncMongoDbExportSink,
    AsyncNeo4jExportSink,
    AsyncSnowflakeExportSink,
    MongoDbExportSink,
    MongoDbSinkConfig,
    Neo4jExportSink,
    Neo4jSinkConfig,
    SnowflakeExportSink,
    SnowflakeSinkConfig,
)
from imednet_sinks import warehouse as warehouse_mod

MASKED = "***MASKED***"


def _coded_forms() -> list[Form]:
    return [
        Form(study_key="STUDY1", form_id=10, form_key="AE_FORM", form_name="Adverse Events"),
        Form(study_key="STUDY1", form_id=20, form_key="SAFE_FORM", form_name="Visit Status"),
    ]


def _coded_variables() -> list[Variable]:
    return [
        Variable(
            study_key="STUDY1",
            form_id=10,
            variable_id=1,
            variable_name="Q01",
            label="Patient Name",
            variable_type="text",
        ),
        Variable(
            study_key="STUDY1",
            form_id=10,
            variable_id=2,
            variable_name="Q02",
            label="Date of Birth",
            variable_type="date",
        ),
        Variable(
            study_key="STUDY1",
            form_id=10,
            variable_id=3,
            variable_name="Q03",
            label="SSN",
            variable_type="text",
        ),
        Variable(
            study_key="STUDY1",
            form_id=10,
            variable_id=4,
            variable_name="AETERM",
            label="Adverse Event Term",
            variable_type="text",
        ),
        Variable(
            study_key="STUDY1",
            form_id=20,
            variable_id=5,
            variable_name="Q01",
            label="Visit Status",
            variable_type="text",
        ),
    ]


def _coded_records() -> list[Record]:
    return [
        Record(
            study_key="STUDY1",
            record_id=101,
            subject_key="SUBJ-001",
            form_id=10,
            form_key="AE_FORM",
            record_data={
                "Q01": "Jane Doe",
                "Q02": "1985-04-12",
                "Q03": "123-45-6789",
                "AETERM": "Headache",
            },
        ),
        Record(
            study_key="STUDY1",
            record_id=102,
            subject_key="SUBJ-002",
            form_id=20,
            form_key="SAFE_FORM",
            record_data={
                "Q01": "Completed",
            },
        ),
    ]


def _make_sync_sdk(
    *,
    use_get_variables: bool = False,
    records: list[Record] | None = None,
) -> MagicMock:
    forms = _coded_forms()
    variables = _coded_variables()
    recs = records if records is not None else _coded_records()
    sdk = MagicMock()
    sdk.forms.list.side_effect = lambda **_kw: list(forms)
    if use_get_variables:
        sdk.get_variables.side_effect = lambda **_kw: list(variables)
    else:
        sdk.variables.list.side_effect = lambda **_kw: list(variables)
    sdk.records.list.side_effect = lambda **_kw: list(recs)
    return sdk


def _make_async_sdk(
    *,
    use_get_variables: bool = False,
    records: list[Record] | None = None,
) -> MagicMock:
    forms = _coded_forms()
    variables = _coded_variables()
    recs = records if records is not None else _coded_records()
    sdk = MagicMock()
    sdk.forms.list = AsyncMock(return_value=list(forms))
    if use_get_variables:
        sdk.get_variables = AsyncMock(return_value=list(variables))
    else:
        sdk.variables.list = AsyncMock(return_value=list(variables))
    sdk.records.list = AsyncMock(return_value=list(recs))
    return sdk


def _install_fake_pymongo(monkeypatch: pytest.MonkeyPatch) -> tuple[list[dict[str, Any]], Any]:
    written_docs: list[dict[str, Any]] = []

    class _FakeUpdateOne:
        def __init__(self, flt: dict[str, Any], update: dict[str, Any], upsert: bool = False):
            self.filter = flt
            self.update = update
            self.upsert = upsert

    class _FakeBulkResult:
        def __init__(self, n: int) -> None:
            self.upserted_count = n
            self.modified_count = 0
            self.matched_count = 0

    class _FakeCollection:
        def bulk_write(self, ops: list[Any], ordered: bool = False) -> _FakeBulkResult:
            for op in ops:
                doc = op.update.get("$set", op.update)
                written_docs.append(dict(doc))
            return _FakeBulkResult(len(ops))

        def insert_many(self, docs: list[dict[str, Any]], ordered: bool = False) -> Any:
            written_docs.extend(dict(d) for d in docs)
            return SimpleNamespace(inserted_ids=[d.get("_id") for d in docs])

    class _FakeAsyncCollection:
        async def bulk_write(self, ops: list[Any], ordered: bool = False) -> _FakeBulkResult:
            for op in ops:
                doc = op.update.get("$set", op.update)
                written_docs.append(dict(doc))
            return _FakeBulkResult(len(ops))

        async def insert_many(self, docs: list[dict[str, Any]], ordered: bool = False) -> Any:
            written_docs.extend(dict(d) for d in docs)
            return SimpleNamespace(inserted_ids=[d.get("_id") for d in docs])

    class _FakeClient:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            self._col = _FakeCollection()
            self.admin = SimpleNamespace(command=lambda *_args, **_kwargs: {"ok": 1})

        def __getitem__(self, _db: str) -> dict[str, Any]:
            return {"records": self._col}

        def close(self) -> None:
            pass

    class _FakeAsyncClient:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            self._col = _FakeAsyncCollection()
            self.admin = SimpleNamespace(command=AsyncMock(return_value={"ok": 1}))

        def __getitem__(self, _db: str) -> dict[str, Any]:
            return {"records": self._col}

        async def close(self) -> None:
            pass

    fake_pymongo = ModuleType("pymongo")
    fake_pymongo.MongoClient = _FakeClient  # type: ignore[attr-defined]
    fake_pymongo.AsyncMongoClient = _FakeAsyncClient  # type: ignore[attr-defined]
    fake_pymongo.UpdateOne = _FakeUpdateOne  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pymongo", fake_pymongo)
    return written_docs, fake_pymongo


def _install_fake_neo4j(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    captured_rows: list[dict[str, Any]] = []

    class _FakeSession:
        def __enter__(self) -> _FakeSession:
            return self

        def __exit__(self, *_a: Any) -> None:
            pass

        def run(self, _query: str, **params: Any) -> Any:
            rows = params.get("rows")
            if isinstance(rows, list):
                captured_rows.extend(dict(r) for r in rows)
            return SimpleNamespace(consume=lambda: None)

    class _FakeAsyncSession:
        async def __aenter__(self) -> _FakeAsyncSession:
            return self

        async def __aexit__(self, *_a: Any) -> None:
            pass

        async def run(self, _query: str, **params: Any) -> Any:
            rows = params.get("rows")
            if isinstance(rows, list):
                captured_rows.extend(dict(r) for r in rows)
            return SimpleNamespace(consume=AsyncMock())

    class _FakeDriver:
        def verify_connectivity(self) -> None:
            pass

        def session(self, **_kw: Any) -> _FakeSession:
            return _FakeSession()

        def close(self) -> None:
            pass

    class _FakeAsyncDriver:
        async def verify_connectivity(self) -> None:
            pass

        def session(self, **_kw: Any) -> _FakeAsyncSession:
            return _FakeAsyncSession()

        async def close(self) -> None:
            pass

    fake_neo4j = ModuleType("neo4j")
    fake_neo4j.GraphDatabase = SimpleNamespace(driver=lambda *_a, **_kw: _FakeDriver())  # type: ignore[attr-defined]
    fake_neo4j.AsyncGraphDatabase = SimpleNamespace(  # type: ignore[attr-defined]
        driver=lambda *_a, **_kw: _FakeAsyncDriver()
    )
    monkeypatch.setitem(sys.modules, "neo4j", fake_neo4j)
    return captured_rows


def _install_fake_snowflake(
    monkeypatch: pytest.MonkeyPatch,
) -> list[pa.Table]:
    captured_tables: list[pa.Table] = []

    class _FakeCursor:
        def execute(self, sql: str, *_a: Any, **_kw: Any) -> None:
            match = re.search(r"file://([^'\s]+)", sql)
            if sql.lstrip().upper().startswith("PUT ") and match:
                raw_path = match.group(1)
                if Path(raw_path).exists():
                    captured_tables.append(pq.read_table(raw_path))

        def fetchall(self) -> list[Any]:
            return []

        def close(self) -> None:
            pass

    class _FakeConn:
        def cursor(self) -> _FakeCursor:
            return _FakeCursor()

        def close(self) -> None:
            pass

    fake_sf = ModuleType("snowflake")
    fake_sf_conn = ModuleType("snowflake.connector")
    fake_sf_conn.connect = lambda **_kw: _FakeConn()  # type: ignore[attr-defined]
    fake_sf.connector = fake_sf_conn  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "snowflake", fake_sf)
    monkeypatch.setitem(sys.modules, "snowflake.connector", fake_sf_conn)
    return captured_tables


# =============================================================================
# 1. Shared SPI mapper lifecycle helper tests
# =============================================================================


def test_get_or_build_sink_mapper_exported_precedence_invalidation_and_lineage() -> None:
    """get_or_build_sink_mapper resolves precedence, invalidates on index change, and rebinds SDTM."""
    assert "get_or_build_sink_mapper" in spi_sinks.__all__

    idx_active = VariableLabelIndex.from_mappings(variable_labels={"Q01": "Patient Name"})
    idx_explicit = VariableLabelIndex.from_mappings(variable_labels={"Q02": "Date of Birth"})
    idx_explicit_2 = VariableLabelIndex.from_mappings(variable_labels={"Q03": "SSN"})

    class _DummySink:
        def __init__(self) -> None:
            self._form_domain_map_ref: dict[Any, str] = {}
            self._seq_overrides_ref: dict[str, int] = {}
            self._lineage_out_ref: dict[str, dict[str, Any]] = {}
            self._domain_seq_counters: dict[str, dict[str, int]] = {}
            self._seq_counters: dict[str, int] = {}
            self._record_seqs: dict[str, int] = {}
            self._mapper: CentralizedMapper | None = None
            self._mapper_key: tuple[Any, ...] | None = None
            self._active_variable_label_index: VariableLabelIndex | None = None

    sink = _DummySink()
    cfg = SinkConfig(study_key="STUDY1", mask_phi=True, as_sdtm=True, sdtm_domain="AE")

    # 1. Uses sink._active_variable_label_index when config.extra omits variable_label_index
    sink._active_variable_label_index = idx_active
    m1 = get_or_build_sink_mapper(sink, cfg, mode="document")
    assert m1.variable_label_index is idx_active

    # 2. Cache hit reuses mapper, updates post_processor, and rebinds SDTM lineage
    new_counters: dict[str, dict[str, int]] = {"AE": {"SUBJ-001": 5}}
    new_overrides = {"101": 7}
    post_proc = lambda row: row  # noqa: E731
    m1_hit = get_or_build_sink_mapper(
        sink,
        cfg,
        mode="document",
        post_processor=post_proc,
        seq_overrides=new_overrides,
        domain_seq_counters=new_counters,
    )
    assert m1_hit is m1
    assert m1_hit.post_processor is post_proc
    assert m1_hit._domain_seq_counters is new_counters
    assert m1_hit._seq_overrides is new_overrides

    # 3. Explicit config.extra["variable_label_index"] takes precedence and invalidates cache
    cfg.extra["variable_label_index"] = idx_explicit
    m2 = get_or_build_sink_mapper(sink, cfg, mode="document")
    assert m2 is not m1
    assert m2.variable_label_index is idx_explicit

    # 4. Updating config.extra["variable_label_index"] invalidates cache again
    cfg.extra["variable_label_index"] = idx_explicit_2
    m3 = get_or_build_sink_mapper(sink, cfg, mode="document")
    assert m3 is not m2
    assert m3.variable_label_index is idx_explicit_2

    # 5. Removing explicit index and changing _active_variable_label_index invalidates cache
    del cfg.extra["variable_label_index"]
    sink._active_variable_label_index = None
    m4 = get_or_build_sink_mapper(sink, cfg, mode="document")
    assert m4 is not m3
    assert m4.variable_label_index is None


# =============================================================================
# 2. Streaming runner VariableLabelIndex binding, skip rules, and cleanup
# =============================================================================


@pytest.mark.parametrize("use_get_variables", [False, True])
def test_streaming_runner_fetches_once_binds_and_clears_on_success_and_failure(
    use_get_variables: bool,
) -> None:
    """run_streaming_export & async_run_streaming_export bind and clear _active_variable_label_index."""
    seen_sync: list[VariableLabelIndex | None] = []

    class _RecordingSyncSink(ExportSink):
        def __init__(self, config: SinkConfig, *, fail: bool = False) -> None:
            super().__init__(config)
            self._fail = fail

        def write_batch(self, records: Any, *, batch_id: str) -> int:
            seen_sync.append(getattr(self, "_active_variable_label_index", None))
            if self._fail:
                raise RuntimeError("boom")
            return len(records)

        def flush(self) -> None:
            pass

        def close(self) -> None:
            pass

    cfg = SinkConfig(study_key="STUDY1", mask_phi=True)
    sync_sdk = _make_sync_sdk(use_get_variables=use_get_variables)
    sync_sink = _RecordingSyncSink(cfg)

    written = run_streaming_export(sync_sdk, "STUDY1", sync_sink, cfg)
    assert written == 2
    assert len(seen_sync) == 1
    assert isinstance(seen_sync[0], VariableLabelIndex)
    assert seen_sync[0].resolve_label("Q01", form_key="AE_FORM") == "Patient Name"
    assert seen_sync[0].resolve_label("Q01", form_key="SAFE_FORM") == "Visit Status"
    # Cleaned up after success
    assert getattr(sync_sink, "_active_variable_label_index", None) is None
    if use_get_variables:
        assert sync_sdk.get_variables.call_count == 1
    else:
        assert sync_sdk.variables.list.call_count == 1

    # Failure cleanup
    failing_sink = _RecordingSyncSink(cfg, fail=True)
    with pytest.raises(RuntimeError, match="boom"):
        run_streaming_export(
            _make_sync_sdk(use_get_variables=use_get_variables), "STUDY1", failing_sink, cfg
        )
    assert getattr(failing_sink, "_active_variable_label_index", None) is None

    # Async runner success and failure cleanup
    seen_async: list[VariableLabelIndex | None] = []

    class _RecordingAsyncSink(AsyncExportSink):
        def __init__(self, config: SinkConfig, *, fail: bool = False) -> None:
            super().__init__(config)
            self._fail = fail

        async def write_batch(self, records: Any, *, batch_id: str) -> int:
            seen_async.append(getattr(self, "_active_variable_label_index", None))
            if self._fail:
                raise RuntimeError("async-boom")
            return len(records)

        async def flush(self) -> None:
            pass

        async def close(self) -> None:
            pass

    async_sdk = _make_async_sdk(use_get_variables=use_get_variables)
    async_sink = _RecordingAsyncSink(cfg)
    written_async = asyncio.run(async_run_streaming_export(async_sdk, "STUDY1", async_sink, cfg))
    assert written_async == 2
    assert isinstance(seen_async[0], VariableLabelIndex)
    assert getattr(async_sink, "_active_variable_label_index", None) is None
    if use_get_variables:
        assert async_sdk.get_variables.call_count == 1
    else:
        assert async_sdk.variables.list.call_count == 1

    failing_async_sink = _RecordingAsyncSink(cfg, fail=True)
    with pytest.raises(RuntimeError, match="async-boom"):
        asyncio.run(
            async_run_streaming_export(
                _make_async_sdk(use_get_variables=use_get_variables),
                "STUDY1",
                failing_async_sink,
                cfg,
            )
        )
    assert getattr(failing_async_sink, "_active_variable_label_index", None) is None


def test_streaming_runner_skips_variable_fetch_when_unmasked_or_explicit_index() -> None:
    """async_run_streaming_export skips fetching variables when mask_phi=False or index supplied."""

    class _NoopAsyncSink(AsyncExportSink):
        async def write_batch(self, records: Any, *, batch_id: str) -> int:
            return len(records)

        async def flush(self) -> None:
            pass

        async def close(self) -> None:
            pass

    # 1. mask_phi=False skips variables fetch
    sdk_unmasked = _make_async_sdk()
    cfg_unmasked = SinkConfig(study_key="STUDY1", mask_phi=False)
    asyncio.run(
        async_run_streaming_export(
            sdk_unmasked, "STUDY1", _NoopAsyncSink(cfg_unmasked), cfg_unmasked
        )
    )
    assert sdk_unmasked.variables.list.call_count == 0

    # 2. Explicit config.extra["variable_label_index"] skips variables fetch
    sdk_explicit = _make_async_sdk()
    explicit_idx = VariableLabelIndex.from_mappings(variable_labels={"Q01": "Patient Name"})
    cfg_explicit = SinkConfig(
        study_key="STUDY1",
        mask_phi=True,
        extra={"variable_label_index": explicit_idx},
    )
    asyncio.run(
        async_run_streaming_export(
            sdk_explicit, "STUDY1", _NoopAsyncSink(cfg_explicit), cfg_explicit
        )
    )
    assert sdk_explicit.variables.list.call_count == 0


# =============================================================================
# 3. End-to-end streaming masking across Snowflake, MongoDB, and Neo4j
# =============================================================================


@pytest.mark.parametrize("as_sdtm", [False, True])
@pytest.mark.parametrize("is_async", [False, True])
def test_snowflake_streaming_export_masks_coded_phi(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    as_sdtm: bool,
    is_async: bool,
) -> None:
    """Sync and async Snowflake streaming exports mask Q01/Q02/Q03 in raw and SDTM modes."""
    captured_tables = _install_fake_snowflake(monkeypatch)
    cfg = SnowflakeSinkConfig(
        study_key="STUDY1",
        account="acct",
        user="usr",
        password="pwd",  # pragma: allowlist secret
        database="DB",
        schema="PUBLIC",
        warehouse="WH",
        stage="STG",
        table="RECORDS",
        local_staging_dir=str(tmp_path / "stage"),
        mask_phi=True,
        as_sdtm=as_sdtm,
        sdtm_domain="AE" if as_sdtm else None,
    )
    if is_async:
        sdk = _make_async_sdk()
        sink = AsyncSnowflakeExportSink(cfg)
        asyncio.run(async_run_streaming_export(sdk, "STUDY1", sink, cfg))
    else:
        sdk = _make_sync_sdk()
        sink = SnowflakeExportSink(cfg)
        run_streaming_export(sdk, "STUDY1", sink, cfg)

    assert sdk.variables.list.call_count == 1
    assert getattr(sink, "_active_variable_label_index", None) is None
    assert captured_tables
    rows = [r for tbl in captured_tables for r in tbl.to_pylist()]

    if as_sdtm:
        by_subj = {r["USUBJID"]: r for r in rows}
        assert by_subj["SUBJ-001"]["Q01"] == MASKED
        assert by_subj["SUBJ-001"]["Q02"] == MASKED
        assert by_subj["SUBJ-001"]["Q03"] == MASKED
        assert by_subj["SUBJ-001"]["AETERM"] == "Headache"
    else:
        by_subj = {r["subject_key"]: r for r in rows}
        ae_row = by_subj["SUBJ-001"]
        assert ae_row["q01"] == MASKED
        assert ae_row["q02"] == MASKED
        assert ae_row["q03"] == MASKED
        assert ae_row["aeterm"] == "Headache"
        rd_json = json.loads(ae_row["record_data"])
        assert rd_json == {"q01": MASKED, "q02": MASKED, "q03": MASKED, "aeterm": "Headache"}
        safe_row = by_subj["SUBJ-002"]
        assert safe_row["q01"] == "Completed"
        assert json.loads(safe_row["record_data"]) == {"q01": "Completed"}


@pytest.mark.parametrize("as_sdtm", [False, True])
@pytest.mark.parametrize("is_async", [False, True])
def test_mongodb_streaming_export_masks_coded_phi(
    monkeypatch: pytest.MonkeyPatch,
    as_sdtm: bool,
    is_async: bool,
) -> None:
    """Sync and async MongoDB streaming exports mask Q01/Q02/Q03 in raw and SDTM modes."""
    written_docs, _ = _install_fake_pymongo(monkeypatch)
    cfg = MongoDbSinkConfig(
        study_key="STUDY1",
        uri="mongodb://localhost:27017",
        database="imednet",
        collection="records",
        mask_phi=True,
        as_sdtm=as_sdtm,
        sdtm_domain="AE" if as_sdtm else None,
    )
    if is_async:
        sdk = _make_async_sdk()
        sink = AsyncMongoDbExportSink(cfg)
        asyncio.run(async_run_streaming_export(sdk, "STUDY1", sink, cfg))
    else:
        sdk = _make_sync_sdk()
        sink = MongoDbExportSink(cfg)
        run_streaming_export(sdk, "STUDY1", sink, cfg)

    assert sdk.variables.list.call_count == 1
    assert getattr(sink, "_active_variable_label_index", None) is None

    if as_sdtm:
        assert len(written_docs) == 1
        by_subj = {d["USUBJID"]: d for d in written_docs}
        assert by_subj["SUBJ-001"]["Q01"] == MASKED
        assert by_subj["SUBJ-001"]["Q02"] == MASKED
        assert by_subj["SUBJ-001"]["Q03"] == MASKED
        assert by_subj["SUBJ-001"]["AETERM"] == "Headache"
    else:
        assert len(written_docs) == 2
        by_subj = {d["subject_key"]: d for d in written_docs}
        assert by_subj["SUBJ-001"]["record_data"] == {
            "q01": MASKED,
            "q02": MASKED,
            "q03": MASKED,
            "aeterm": "Headache",
        }
        assert by_subj["SUBJ-002"]["record_data"] == {"q01": "Completed"}


@pytest.mark.parametrize("as_sdtm", [False, True])
@pytest.mark.parametrize("is_async", [False, True])
def test_neo4j_streaming_export_masks_coded_phi(
    monkeypatch: pytest.MonkeyPatch,
    as_sdtm: bool,
    is_async: bool,
) -> None:
    """Sync and async Neo4j streaming exports mask Q01/Q02/Q03 in raw and SDTM modes."""
    captured_rows = _install_fake_neo4j(monkeypatch)
    cfg = Neo4jSinkConfig(
        study_key="STUDY1",
        uri="bolt://localhost:7687",
        auth=("neo4j", "secret"),  # pragma: allowlist secret
        mask_phi=True,
        as_sdtm=as_sdtm,
        sdtm_domain="AE" if as_sdtm else None,
    )
    if is_async:
        sdk = _make_async_sdk()
        sink = AsyncNeo4jExportSink(cfg)
        asyncio.run(async_run_streaming_export(sdk, "STUDY1", sink, cfg))
    else:
        sdk = _make_sync_sdk()
        sink = Neo4jExportSink(cfg)
        run_streaming_export(sdk, "STUDY1", sink, cfg)

    assert sdk.variables.list.call_count == 1
    assert getattr(sink, "_active_variable_label_index", None) is None

    if as_sdtm:
        assert len(captured_rows) == 1
        by_subj = {r["USUBJID"]: r for r in captured_rows}
        assert by_subj["SUBJ-001"]["Q01"] == MASKED
        assert by_subj["SUBJ-001"]["Q02"] == MASKED
        assert by_subj["SUBJ-001"]["Q03"] == MASKED
        assert by_subj["SUBJ-001"]["AETERM"] == "Headache"
    else:
        assert len(captured_rows) == 2
        by_subj = {r["subject_key"]: json.loads(r["record_data"]) for r in captured_rows}
        assert by_subj["SUBJ-001"] == {
            "q01": MASKED,
            "q02": MASKED,
            "q03": MASKED,
            "aeterm": "Headache",
        }
        assert by_subj["SUBJ-002"] == {"q01": "Completed"}


# =============================================================================
# 4. Snowflake columnar Arrow fast path & CentralizedMapper.map_record parity
# =============================================================================


def test_snowflake_columnar_arrow_fast_path_and_map_record_parity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Columnar Arrow fast path runs with VariableLabelIndex and matches map_record identically."""
    label_idx = VariableLabelIndex.from_metadata(
        [
            *_coded_variables(),
            Variable(
                study_key="STUDY1",
                form_id=10,
                variable_id=6,
                variable_name="Q04",
                label="Custom Secret Label",
                variable_type="text",
            ),
        ],
        _coded_forms(),
    )
    custom_pipeline = EnrichmentPipeline(StudyConfiguration(study_key="STUDY1"))
    custom_pipeline.phi_keys.add("Custom Secret Label")
    mapper = CentralizedMapper(
        mode="tabular",
        post_processor=warehouse_mod._post_process_warehouse_mapped,
        mask_phi=True,
        variable_label_index=label_idx,
    )
    mapper.register_pipeline("STUDY1", custom_pipeline)

    # Mix flat scalar record, form-scoped safe record, nested payload record, and dict with string formId
    records: list[Any] = [
        Record(
            study_key="STUDY1",
            record_id=1,
            subject_key="SUBJ-001",
            form_id=10,
            form_key="AE_FORM",
            date_modified="2025-01-01T00:00:00Z",
            record_data={
                "Q01": "Jane Doe",
                "Q02": "1985-04-12",
                "Q03": "123-45-6789",
                "Q04": "Top Secret",
                "AETERM": "Headache",
            },
        ),
        Record(
            study_key="STUDY1",
            record_id=2,
            subject_key="SUBJ-002",
            form_id=20,
            form_key="SAFE_FORM",
            date_modified="2025-01-01T00:00:00Z",
            record_data={
                "Q01": "Completed",
            },
        ),
        Record(
            study_key="STUDY1",
            record_id=3,
            subject_key="SUBJ-003",
            form_id=10,
            form_key="AE_FORM",
            date_modified="2025-01-01T00:00:00Z",
            record_data={
                "Q01": {"first": "Jane", "last": "Doe"},
                "nested_info": {"status": "ok"},
            },
        ),
        {
            "studyKey": "STUDY1",
            "recordId": 4,
            "subjectKey": "SUBJ-004",
            "formId": "10",
            "dateModified": "2025-01-01T00:00:00Z",
            "recordData": {
                "Q01": "John Smith",
                "AETERM": "Nausea",
            },
        },
    ]

    # Verify _records_to_arrow_table routes through _records_to_arrow_table_columnar
    called = False
    orig_columnar = warehouse_mod._records_to_arrow_table_columnar

    def _spy_columnar(*args: Any, **kwargs: Any) -> pa.Table:
        nonlocal called
        called = True
        return orig_columnar(*args, **kwargs)

    monkeypatch.setattr(warehouse_mod, "_records_to_arrow_table_columnar", _spy_columnar)

    columnar_table = warehouse_mod._records_to_arrow_table(
        records,
        study_key="STUDY1",
        mapper=mapper,
    )
    assert called is True

    # Build reference table via CentralizedMapper.map_record (row-by-row path)
    monkeypatch.setattr(warehouse_mod, "_can_use_columnar_fast_path", lambda *_a, **_kw: False)
    ref_table = warehouse_mod._records_to_arrow_table(
        records,
        study_key="STUDY1",
        mapper=mapper,
    )

    col_rows = columnar_table.to_pylist()
    ref_rows = ref_table.to_pylist()
    assert len(col_rows) == len(ref_rows) == 4
    for col_row, ref_row in zip(col_rows, ref_rows, strict=True):
        assert col_row == ref_row

    by_subj = {r["subject_key"]: r for r in col_rows}
    assert by_subj["SUBJ-001"]["q01"] == MASKED
    assert by_subj["SUBJ-001"]["q02"] == MASKED
    assert by_subj["SUBJ-001"]["q03"] == MASKED
    assert by_subj["SUBJ-001"]["q04"] == MASKED
    assert by_subj["SUBJ-001"]["aeterm"] == "Headache"
    assert by_subj["SUBJ-002"]["q01"] == "Completed"
    assert by_subj["SUBJ-003"]["q01"] == MASKED
    assert by_subj["SUBJ-003"]["nested_info_status"] == "ok"
    assert json.loads(by_subj["SUBJ-003"]["record_data"]) == {
        "q01": MASKED,
        "nested_info.status": "ok",
    }
    assert by_subj["SUBJ-004"]["q01"] == MASKED
    assert by_subj["SUBJ-004"]["aeterm"] == "Nausea"
