"""Unit tests for in-memory SdtmLineageSession caching, rollback, and O(batch) updates."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

import imednet.integrations.sink_base as sink_base_mod
from imednet import cli as cli_mod
from imednet.errors import ExportBatchError, ExportError
from imednet.integrations.enrichment import CentralizedMapper
from imednet.integrations.export import (
    TabularSinkConfig,
    _TabularTransformSink,
    export_to_csv,
    export_to_hive_parquet,
    export_to_sql_by_form,
)
from imednet.integrations.sink_base import (
    AsyncExportSink,
    ExportSink,
    SdtmLineageSession,
    SinkConfig,
    _get_or_create_sdtm_lineage_session,
    async_run_streaming_export,
    commit_sdtm_lineage,
    rehydrate_sdtm_lineage,
    resolve_voided_sdtm_keys,
    run_streaming_export,
)
from imednet.models.forms import Form
from imednet.models.records import Record
from imednet.models.sdtm import format_scoped_seq_override_key
from imednet.models.variables import Variable
from imednet.spi import sink_base as spi_sink_base
from imednet.spi import sinks as spi_sinks
from imednet_workflows.state_ledger import ExtractionStateLedger, FileStateProvider


def _make_ae_forms_and_vars() -> tuple[list[Form], list[Variable]]:
    forms = [
        Form(
            form_id=301,
            form_key="F_DM",
            form_name="Demographics",
            form_type="Enrollment",
            date_created="2026-01-01T00:00:00Z",
            date_modified="2026-01-01T00:00:00Z",
        ),
        Form(
            form_id=303,
            form_key="F_AE",
            form_name="Adverse Events",
            form_type="Standard",
            date_created="2026-01-01T00:00:00Z",
            date_modified="2026-01-01T00:00:00Z",
        ),
    ]
    variables = [
        Variable(
            variable_id=1,
            variable_name="BRTHDTC",
            label="Birth Date",
            variable_type="text",
            form_id=301,
            form_key="F_DM",
        ),
        Variable(
            variable_id=2,
            variable_name="patientName",
            label="Patient Name",
            variable_type="text",
            form_id=301,
            form_key="F_DM",
        ),
        Variable(
            variable_id=7,
            variable_name="AETERM",
            label="AE Term",
            variable_type="text",
            form_id=303,
            form_key="F_AE",
        ),
    ]
    return forms, variables


def _ae_record(
    record_id: int,
    *,
    subject_key: str = "SUBJ-01",
    ae_term: str | None = "Headache",
    deleted: bool = False,
    minute: int = 0,
    hour: int = 10,
    day: int = 2,
) -> Record:
    ts = f"2026-09-{day:02d}T{hour:02d}:{minute:02d}:00Z"
    data = {"AETERM": ae_term} if ae_term is not None else {}
    return Record(
        record_id=record_id,
        subject_id=1,
        subject_key=subject_key,
        visit_id=1,
        form_id=303,
        form_key="F_AE",
        record_status="Record Complete",
        deleted=deleted,
        date_created="2026-09-01T00:00:00Z",
        date_modified=ts,
        record_data=data,
    )


def _build_sdk(
    records: list[Record],
    forms: list[Form] | None = None,
    variables: list[Variable] | None = None,
) -> MagicMock:
    default_forms, default_vars = _make_ae_forms_and_vars()
    study_forms = forms if forms is not None else default_forms
    study_vars = variables if variables is not None else default_vars

    sdk = MagicMock()
    sdk.forms.list.side_effect = lambda **_kw: list(study_forms)
    sdk.get_forms.side_effect = lambda *_a, **_kw: list(study_forms)
    sdk.variables.list.side_effect = lambda **_kw: list(study_vars)
    sdk.get_variables.side_effect = lambda *_a, **_kw: list(study_vars)
    sdk.studies.list.return_value = []
    sdk.get_studies.return_value = []

    def _list_records(**kw: Any) -> Iterator[Record]:
        items = list(records)
        fk = kw.get("form_key")
        if fk:
            items = [r for r in items if r.form_key == fk]
        flt = str(kw.get("filter") or "")
        if "deleted==false" in flt.lower():
            items = [r for r in items if not r.deleted]
        return iter(items)

    sdk.records.list.side_effect = _list_records

    async def _async_list_records(**kw: Any) -> list[Record]:
        return list(_list_records(**kw))

    async def _async_forms(*_a: Any, **_kw: Any) -> list[Form]:
        return list(study_forms)

    async def _async_vars(*_a: Any, **_kw: Any) -> list[Variable]:
        return list(study_vars)

    async def _async_studies(*_a: Any, **_kw: Any) -> list[Any]:
        return []

    sdk.records.async_list = _async_list_records
    sdk.forms.async_list = _async_forms
    sdk.async_get_forms = _async_forms
    sdk.variables.async_list = _async_vars
    sdk.async_get_variables = _async_vars
    sdk.studies.async_list = _async_studies
    sdk.async_get_studies = _async_studies
    return sdk


def test_spi_reexports_and_session_apply_updates_mechanics() -> None:
    """SdtmLineageSession is re-exported on SPI modules and updates state in O(len(updates))."""
    assert spi_sinks.SdtmLineageSession is SdtmLineageSession
    assert spi_sink_base.SdtmLineageSession is SdtmLineageSession
    assert "SdtmLineageSession" in spi_sinks.__all__
    assert "SdtmLineageSession" in spi_sink_base.__all__
    assert "SdtmLineageSession" in sink_base_mod.__all__

    session = SdtmLineageSession.from_payload(
        "STUDY1",
        "csv",
        lineage={
            "10": {
                "study_id": "STUDY1",
                "domain": "AE",
                "usubjid": "STUDY1-S01",
                "seq_col": "AESEQ",
                "seq_val": 3,
            },
            "11": {
                "study_id": "STUDY1",
                "domain": "DM",
                "usubjid": "STUDY1-S01",
                "seq_col": None,
                "seq_val": None,
            },
        },
        watermarks={"AE:STUDY1-S01": 5},
    )
    assert session.domain_seq_counters == {"AE": {"STUDY1-S01": 5}}
    old_scoped_10 = format_scoped_seq_override_key("AE", "STUDY1-S01", "10")
    assert session.seq_overrides[old_scoped_10] == 3
    assert session.seq_overrides["10"] == 3

    # Reassign record 10 to a new subject and add record 12; verify old scoped key is evicted
    deltas, wm_deltas = session.apply_updates(
        {
            "10": {
                "study_id": "STUDY1",
                "domain": "AE",
                "usubjid": "STUDY1-S02",
                "seq_col": "AESEQ",
                "seq_val": 1,
            },
            "12": {
                "study_id": "STUDY1",
                "domain": "AE",
                "usubjid": "STUDY1-S01",
                "seq_col": "AESEQ",
                "seq_val": 6,
            },
        },
        watermark_updates={"AE:STUDY1-S01": 2},  # lower watermark must not regress
    )
    new_scoped_10 = format_scoped_seq_override_key("AE", "STUDY1-S02", "10")
    scoped_12 = format_scoped_seq_override_key("AE", "STUDY1-S01", "12")
    assert old_scoped_10 not in session.seq_overrides
    assert session.seq_overrides[new_scoped_10] == 1
    assert session.seq_overrides["10"] == 1
    assert session.seq_overrides[scoped_12] == 6
    assert session.watermarks["AE:STUDY1-S01"] == 6
    assert session.domain_seq_counters["AE"]["STUDY1-S01"] == 6
    assert session.domain_seq_counters["AE"]["STUDY1-S02"] == 1
    assert set(deltas) == {"10", "12"}
    assert wm_deltas["AE:STUDY1-S01"] == 6
    assert wm_deltas["AE:STUDY1-S02"] == 1

    # Verify fallback when seq_overrides is a plain dict rather than _ScopedSeqOverrides
    old_plain_key = format_scoped_seq_override_key("AE", "STUDY1-OLD", "99")
    plain_session = SdtmLineageSession(
        study_key="STUDY1",
        stream_name="csv",
        full_lineage={
            "99": {
                "study_id": "STUDY1",
                "domain": "AE",
                "usubjid": "STUDY1-OLD",
                "seq_col": "AESEQ",
                "seq_val": 2,
            }
        },
        watermarks={"AE:STUDY1-OLD": 2},
        domain_seq_counters={"AE": {"STUDY1-OLD": 2}},
        seq_overrides={old_plain_key: 2},
    )
    plain_session.apply_updates(
        {
            "99": {
                "study_id": "STUDY1",
                "domain": "AE",
                "usubjid": "STUDY1-NEW",
                "seq_col": "AESEQ",
                "seq_val": 1,
            }
        }
    )
    assert old_plain_key not in plain_session.seq_overrides
    assert (
        plain_session.seq_overrides[format_scoped_seq_override_key("AE", "STUDY1-NEW", "99")] == 1
    )

    # Verify build_sink_mapper(..., lineage_session=...) and CentralizedMapper.bind_sdtm_lineage
    cfg = SinkConfig(study_key="STUDY1", as_sdtm=True, mask_phi=True)
    mapper = spi_sinks.build_sink_mapper(cfg, lineage_session=session)
    assert isinstance(mapper, CentralizedMapper)
    assert mapper._domain_seq_counters is session.domain_seq_counters
    assert mapper._seq_overrides is session.seq_overrides

    other_session = SdtmLineageSession.from_payload("STUDY1", "other")
    mapper.bind_sdtm_lineage(
        domain_seq_counters=other_session.domain_seq_counters,
        seq_overrides=other_session.seq_overrides,
    )
    assert mapper._domain_seq_counters is other_session.domain_seq_counters
    assert mapper._seq_overrides is other_session.seq_overrides


def test_file_state_provider_20_batch_csv_executes_2_reads_and_0_get_sdtm_lineage(
    tmp_path: Path,
) -> None:
    """FileStateProvider executes 0 get_sdtm_lineage and 2 read_state calls on a 20-batch SDTM CSV export."""
    ledger_path = tmp_path / "ledger.json"
    provider = FileStateProvider(ledger_path)

    # First run: seed 5 records to populate genuine masked USUBJID lineage & watermarks
    seed_records = [_ae_record(i, ae_term=f"Seed {i}", minute=i, day=1) for i in range(1, 6)]
    seed_sdk = _build_sdk(seed_records)
    seed_csv = tmp_path / "seed_ae.csv"
    export_to_csv(
        seed_sdk,
        "STUDY_CSV",
        str(seed_csv),
        as_sdtm=True,
        incremental=True,
        batch_size=5,
        quality_gate_enabled=False,
        state_provider=provider,
    )

    # Second run: 20 delta batches -> 0 get_sdtm_lineage calls, 2 read_state calls
    records = [_ae_record(100 + i, ae_term=f"Event {i}", minute=i, day=2) for i in range(1, 21)]
    sdk = _build_sdk(records)
    csv_out = tmp_path / "ae_sdtm.csv"

    with (
        patch.object(provider, "read_state", wraps=provider.read_state) as spy_read,
        patch.object(
            provider, "get_sdtm_lineage", wraps=provider.get_sdtm_lineage
        ) as spy_get_lineage,
    ):
        export_to_csv(
            sdk,
            "STUDY_CSV",
            str(csv_out),
            as_sdtm=True,
            incremental=True,
            batch_size=1,
            quality_gate_enabled=False,
            state_provider=provider,
        )

    assert spy_get_lineage.call_count == 0
    assert spy_read.call_count == 2

    df = pd.read_csv(csv_out)
    assert len(df) == 20
    assert list(df["AESEQ"]) == list(range(6, 26))

    # Persisted JSON schema must not leak private transient markers
    raw_disk = json.loads(ledger_path.read_text(encoding="utf-8"))
    stream_json = raw_disk["studies"]["STUDY_CSV"]["streams"]["csv"]
    assert "_lineage_hydrated" not in stream_json
    assert "_sdtm_lineage_session" not in stream_json
    assert "_lineage_hydrated" not in stream_json["metadata"]
    assert "_sdtm_lineage_session" not in stream_json["metadata"]
    assert len(stream_json["metadata"]["sdtm_lineage"]) == 25
    assert list(stream_json["metadata"]["sdtm_seq_watermarks"].values()) == [25]


class _CustomProviderWithoutHydratedFlag:
    """Minimal StateProviderProtocol implementation omitting _lineage_hydrated."""

    def __init__(self) -> None:
        self.timestamps: dict[tuple[str, str], datetime] = {}
        self.lineage_store: dict[tuple[str, str], dict[str, Any]] = {}
        self.get_sdtm_lineage_calls = 0

    def get_last_timestamp(self, study_key: str, stream_name: str) -> datetime | None:
        return self.timestamps.get((study_key, stream_name))

    def set_last_timestamp(
        self,
        study_key: str,
        stream_name: str,
        timestamp: datetime,
        *,
        status: Any = "success",
        records_processed: int = 0,
        error_summary: str | None = None,
        metadata: dict[str, Any] | None = None,
        force: bool = False,
    ) -> None:
        _ = (status, records_processed, error_summary, force)
        self.timestamps[(study_key, stream_name)] = timestamp
        if metadata:
            self.lineage_store[(study_key, stream_name)] = dict(metadata)

    def get_sdtm_lineage(self, study_key: str, stream_name: str) -> dict[str, Any]:
        self.get_sdtm_lineage_calls += 1
        return dict(self.lineage_store.get((study_key, stream_name), {}))

    @contextmanager
    def transaction(
        self,
        study_key: str,
        stream_name: str,
        fallback_timestamp: datetime | None = None,
    ) -> Iterator[dict[str, Any]]:
        tx: dict[str, Any] = {
            "last_timestamp": self.timestamps.get((study_key, stream_name)) or fallback_timestamp,
            "new_timestamp": None,
            "records_processed": 0,
            "metadata": {},
        }
        yield tx
        if tx["new_timestamp"] is not None:
            self.set_last_timestamp(
                study_key,
                stream_name,
                tx["new_timestamp"],
                records_processed=tx["records_processed"],
                metadata=tx["metadata"],
            )


class _RecordingSdtmSink(ExportSink):
    """Test ExportSink exercising _get_or_create_sdtm_lineage_session, commit_sdtm_lineage, and resolve_voided_sdtm_keys."""

    def __init__(self, config: SinkConfig, *, fail_on_batch: int | None = None) -> None:
        super().__init__(config)
        self._fail_on_batch = fail_on_batch
        self.written_rows: list[dict[str, Any]] = []
        self.deleted_keys: list[dict[str, Any]] = []
        self._batch_idx = 0
        self._mapper: CentralizedMapper | None = None
        self._lineage_out: dict[str, dict[str, Any]] = {}
        self._domain_seq_counters: dict[str, dict[str, int]] = {}

    def write_batch(self, records: Sequence[Any], *, batch_id: str) -> int:
        _ = batch_id
        self._batch_idx += 1
        if self._fail_on_batch is not None and self._batch_idx == self._fail_on_batch:
            raise RuntimeError("simulated destination outage")
        session, *_ = _get_or_create_sdtm_lineage_session(self, study_key=self.config.study_key)
        self._lineage_out.clear()
        if self._mapper is None:
            self._mapper = spi_sinks.build_sink_mapper(
                self.config,
                lineage_session=session,
                lineage_out=self._lineage_out,
                form_domain_map=getattr(self, "_active_form_domain_map", None),
            )
        else:
            self._mapper.bind_sdtm_lineage(
                domain_seq_counters=session.domain_seq_counters,
                seq_overrides=session.seq_overrides,
            )
        pairs = self._mapper.map_batch_with_sources(
            records,
            study_key=self.config.study_key or "",
        )
        rows = [doc for _, doc in pairs]
        commit_sdtm_lineage(self, self._lineage_out, study_key=self.config.study_key)
        self.written_rows.extend(rows)
        return len(rows)

    def reconcile_deleted(self, records: Sequence[Any], *, batch_id: str) -> int:
        _ = batch_id
        keys = resolve_voided_sdtm_keys(records, self, study_key=self.config.study_key)
        self.deleted_keys.extend(keys)
        return len(keys)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass


class _AsyncRecordingSdtmSink(AsyncExportSink):
    """AsyncExportSink counterpart verifying async_run_streaming_export transaction lifecycle."""

    def __init__(self, config: SinkConfig, *, fail_on_batch: int | None = None) -> None:
        super().__init__(config)
        self._fail_on_batch = fail_on_batch
        self.written_rows: list[dict[str, Any]] = []
        self._batch_idx = 0

    async def write_batch(self, records: Sequence[Any], *, batch_id: str) -> int:
        _ = batch_id
        self._batch_idx += 1
        if self._fail_on_batch is not None and self._batch_idx == self._fail_on_batch:
            raise RuntimeError("simulated async outage")
        counters, overrides, _ = rehydrate_sdtm_lineage(self, study_key=self.config.study_key)
        batch_lineage: dict[str, dict[str, Any]] = {}
        mapper = spi_sinks.build_sink_mapper(
            self.config,
            domain_seq_counters=counters,
            seq_overrides=overrides,
            lineage_out=batch_lineage,
            form_domain_map=getattr(self, "_active_form_domain_map", None),
        )
        pairs = mapper.map_batch_with_sources(records, study_key=self.config.study_key or "")
        rows = [doc for _, doc in pairs]
        commit_sdtm_lineage(self, batch_lineage, study_key=self.config.study_key)
        self.written_rows.extend(rows)
        return len(rows)

    async def flush(self) -> None:
        pass

    async def close(self) -> None:
        pass


def test_custom_provider_without_lineage_hydrated_reads_once_per_stream() -> None:
    """Custom providers without _lineage_hydrated execute at most 1 _read_provider_lineage_payload call."""
    provider = _CustomProviderWithoutHydratedFlag()
    seed_cfg = SinkConfig(
        study_key="S_CUST",
        batch_size=2,
        max_retries=0,
        incremental=True,
        as_sdtm=True,
        mask_phi=False,
        state_provider=provider,
        stream_name="custom_sink",
    )
    seed_sdk = _build_sdk([_ae_record(1, minute=1, day=1), _ae_record(2, minute=2, day=1)])
    run_streaming_export(
        seed_sdk, "S_CUST", _RecordingSdtmSink(seed_cfg), seed_cfg, stream_name="custom_sink"
    )
    provider.get_sdtm_lineage_calls = 0

    records = [_ae_record(10 + i, minute=i, day=2) for i in range(1, 11)]
    sdk = _build_sdk(records)
    cfg = SinkConfig(
        study_key="S_CUST",
        batch_size=1,
        max_retries=0,
        incremental=True,
        as_sdtm=True,
        mask_phi=False,
        state_provider=provider,
        stream_name="custom_sink",
    )
    sink = _RecordingSdtmSink(cfg)

    with patch.object(
        sink_base_mod,
        "_read_provider_lineage_payload",
        wraps=sink_base_mod._read_provider_lineage_payload,
    ) as spy_fallback:
        written = run_streaming_export(sdk, "S_CUST", sink, cfg, stream_name="custom_sink")

    assert written == 10
    assert spy_fallback.call_count == 1
    assert provider.get_sdtm_lineage_calls == 1
    assert [r["AESEQ"] for r in sink.written_rows] == list(range(3, 13))
    assert sink._active_tx is None
    assert sink._sdtm_lineage == {}
    assert sink._domain_seq_counters == {}

    # Also verify async_run_streaming_export with custom provider executes 1 fallback read
    async_provider = _CustomProviderWithoutHydratedFlag()
    async_cfg = SinkConfig(
        study_key="S_ASYNC",
        batch_size=1,
        max_retries=0,
        incremental=True,
        as_sdtm=True,
        mask_phi=False,
        state_provider=async_provider,
        stream_name="async_sink",
    )
    async_sink = _AsyncRecordingSdtmSink(async_cfg)
    with patch.object(
        sink_base_mod,
        "_read_provider_lineage_payload",
        wraps=sink_base_mod._read_provider_lineage_payload,
    ) as spy_async_fallback:
        async_written = asyncio.run(
            async_run_streaming_export(
                sdk, "S_ASYNC", async_sink, async_cfg, stream_name="async_sink"
            )
        )
    assert async_written == 10
    assert spy_async_fallback.call_count == 1
    assert async_sink._active_tx is None


def test_resolve_voided_sdtm_keys_o_batch_and_monotonic_void_preservation(
    tmp_path: Path,
) -> None:
    """resolve_voided_sdtm_keys resolves keys in O(len(records)) and voided --SEQ is never reused."""
    provider = FileStateProvider(tmp_path / "void_ledger.json")
    initial_records = [
        _ae_record(501, ae_term="Alpha", minute=1, day=1),
        _ae_record(502, ae_term="Beta", minute=2, day=1),
    ]
    sdk1 = _build_sdk(initial_records)
    cfg = SinkConfig(
        study_key="S_VOID",
        batch_size=1,
        max_retries=0,
        incremental=True,
        as_sdtm=True,
        mask_phi=False,
        state_provider=provider,
        stream_name="void_sink",
    )
    sink1 = _RecordingSdtmSink(cfg)
    assert run_streaming_export(sdk1, "S_VOID", sink1, cfg, stream_name="void_sink") == 2
    assert [r["AESEQ"] for r in sink1.written_rows] == [1, 2]

    # Run 2: Record 502 is voided, Record 503 is added -> 502 resolves AESEQ=2, 503 receives AESEQ=3 (never 2!)
    delta_records = [
        _ae_record(502, ae_term="Beta", deleted=True, minute=5, day=2),
        _ae_record(503, ae_term="Gamma", deleted=False, minute=6, day=2),
    ]
    sdk2 = _build_sdk(delta_records)
    sink2 = _RecordingSdtmSink(cfg)
    with patch.object(provider, "get_sdtm_lineage", wraps=provider.get_sdtm_lineage) as spy_lineage:
        assert run_streaming_export(sdk2, "S_VOID", sink2, cfg, stream_name="void_sink") == 1
    assert spy_lineage.call_count == 0
    assert sink2.deleted_keys == [
        {
            "study_id": "S_VOID",
            "domain": "AE",
            "usubjid": "SUBJ-01",
            "seq_col": "AESEQ",
            "seq_val": 2,
        }
    ]
    assert [r["AESEQ"] for r in sink2.written_rows] == [3]

    # Empty records fast path
    assert resolve_voided_sdtm_keys([], sink2, study_key="S_VOID") == []


def test_mid_stream_failures_rollback_cleanly_and_assign_identical_seq_on_retry(
    tmp_path: Path,
) -> None:
    """ExportBatchError and min_standards_score failures roll back state and assign identical --SEQ on retry."""
    ledger_path = tmp_path / "rollback_ledger.json"
    provider = FileStateProvider(ledger_path)

    # Seed baseline state
    seed_records = [_ae_record(1, ae_term="Baseline AE", minute=0, day=1)]
    seed_sdk = _build_sdk(seed_records)
    base_cfg = SinkConfig(
        study_key="S_RB",
        batch_size=1,
        max_retries=0,
        incremental=True,
        as_sdtm=True,
        mask_phi=False,
        state_provider=provider,
        stream_name="rb_stream",
    )
    seed_sink = _RecordingSdtmSink(base_cfg)
    run_streaming_export(seed_sdk, "S_RB", seed_sink, base_cfg, stream_name="rb_stream")
    prior_ts = provider.get_last_timestamp("S_RB", "rb_stream")
    prior_lineage = provider.get_sdtm_lineage("S_RB", "rb_stream")
    assert prior_lineage["sdtm_seq_watermarks"] == {"AE:SUBJ-01": 1}

    # 1. Mid-stream ExportBatchError on batch 2 of 3 (via execute_batch retry wrapper)
    delta_records = [
        _ae_record(2, ae_term="Delta 1", minute=1, day=2),
        _ae_record(
            3, ae_term=None, minute=2, day=2
        ),  # missing AETERM triggers standards error when strict
        _ae_record(4, ae_term="Delta 3", minute=3, day=2),
    ]
    delta_sdk = _build_sdk(delta_records)

    class _RetryWrappedFailingSink(_RecordingSdtmSink):
        def write_batch(self, records: Sequence[Any], *, batch_id: str) -> int:
            return self._execute_with_retry(
                "test_export",
                batch_id,
                lambda: super(_RetryWrappedFailingSink, self).write_batch(
                    records, batch_id=batch_id
                ),
            )

    failing_sink = _RetryWrappedFailingSink(base_cfg, fail_on_batch=2)
    with pytest.raises(ExportBatchError):
        run_streaming_export(delta_sdk, "S_RB", failing_sink, base_cfg, stream_name="rb_stream")

    assert failing_sink._active_tx is None
    assert getattr(failing_sink, "_active_state_provider", None) is None
    assert failing_sink._sdtm_lineage == {}
    assert failing_sink._domain_seq_counters == {}
    assert provider.get_last_timestamp("S_RB", "rb_stream") == prior_ts
    assert provider.get_sdtm_lineage("S_RB", "rb_stream") == prior_lineage

    # 2. Async mid-stream failure also clears _active_tx and leaves state untouched
    failing_async_sink = _AsyncRecordingSdtmSink(base_cfg, fail_on_batch=2)
    with pytest.raises(RuntimeError, match="simulated async outage"):
        asyncio.run(
            async_run_streaming_export(
                delta_sdk, "S_RB", failing_async_sink, base_cfg, stream_name="rb_stream"
            )
        )
    assert failing_async_sink._active_tx is None
    assert provider.get_last_timestamp("S_RB", "rb_stream") == prior_ts
    assert provider.get_sdtm_lineage("S_RB", "rb_stream") == prior_lineage

    # 3. min_standards_score failure (on batch 2 missing AETERM) rolls back cleanly as well
    strict_cfg = SinkConfig(
        study_key="S_RB",
        batch_size=1,
        max_retries=0,
        incremental=True,
        as_sdtm=True,
        mask_phi=False,
        standards_profile="drug",
        min_standards_score=100.0,
        state_provider=provider,
        stream_name="rb_stream",
    )
    strict_sink = _RecordingSdtmSink(strict_cfg)
    with pytest.raises(ExportError, match="Standards readiness check failed"):
        run_streaming_export(delta_sdk, "S_RB", strict_sink, strict_cfg, stream_name="rb_stream")

    assert strict_sink._active_tx is None
    assert provider.get_last_timestamp("S_RB", "rb_stream") == prior_ts
    assert provider.get_sdtm_lineage("S_RB", "rb_stream") == prior_lineage

    # 4. Retry with healthy sink assigns identical --SEQ values (2, 3, 4)
    retry_sink = _RecordingSdtmSink(base_cfg)
    assert (
        run_streaming_export(delta_sdk, "S_RB", retry_sink, base_cfg, stream_name="rb_stream") == 3
    )
    assert [r["AESEQ"] for r in retry_sink.written_rows] == [2, 3, 4]


def test_tabular_context_propagation_and_multi_form_hive_and_sql_rollback(
    tmp_path: Path,
) -> None:
    """_TabularTransformSink propagates _sdtm_lineage_session and multi-form exports roll back cleanly."""
    inner = MagicMock()
    tab_cfg = TabularSinkConfig(study_key="S_TAB", as_sdtm=True)
    tab_sink = _TabularTransformSink(
        inner,
        MagicMock(),
        None,
        [],
        {},
        tab_cfg,
        sanitize=False,
    )
    sentinel_session = SdtmLineageSession.from_payload("S_TAB", "csv")
    tab_sink._sdtm_lineage_session = {("S_TAB", "csv", 0): sentinel_session}
    tab_sink._active_tx = {"metadata": {}, "_lineage_hydrated": True}
    tab_sink._sync_active_context_to_inner()
    assert inner._sdtm_lineage_session == {("S_TAB", "csv", 0): sentinel_session}
    assert inner._active_tx is tab_sink._active_tx

    # Multi-form hive parquet incremental export: 0 get_sdtm_lineage calls, 2 read_state calls
    hive_ledger = FileStateProvider(tmp_path / "hive_ledger.json")
    records = [
        _ae_record(200 + i, ae_term=(None if i == 4 else f"Hive AE {i}"), minute=i, day=3)
        for i in range(1, 7)
    ]
    sdk = _build_sdk(records)
    hive_dir = tmp_path / "hive_out"

    with (
        patch.object(hive_ledger, "read_state", wraps=hive_ledger.read_state) as spy_hive_read,
        patch.object(
            hive_ledger, "get_sdtm_lineage", wraps=hive_ledger.get_sdtm_lineage
        ) as spy_hive_lineage,
    ):
        export_to_hive_parquet(
            sdk,
            "S_HIVE",
            str(hive_dir),
            as_sdtm=True,
            incremental=True,
            batch_size=2,
            quality_gate_enabled=False,
            state_provider=hive_ledger,
        )

    assert spy_hive_lineage.call_count == 0
    assert spy_hive_read.call_count == 2
    ae_parquet_files = sorted(hive_dir.rglob("*.parquet"))
    assert ae_parquet_files
    hive_df = pd.concat([pd.read_parquet(p) for p in ae_parquet_files], ignore_index=True)
    assert sorted(hive_df["AESEQ"].dropna().astype(int).tolist()) == [1, 2, 3, 4, 5, 6]

    # Multi-form sql_by_form min_standards_score failure leaves state unchanged & retry assigns same SEQ
    sql_ledger = FileStateProvider(tmp_path / "sql_ledger.json")
    sql_db = tmp_path / "by_form.sqlite"
    with pytest.raises(ExportError, match="Standards readiness check failed"):
        export_to_sql_by_form(
            sdk,
            "S_SQL_RB",
            f"sqlite:///{sql_db}",
            as_sdtm=True,
            incremental=True,
            batch_size=2,
            quality_gate_enabled=False,
            standards_profile="drug",
            min_standards_score=100.0,
            state_provider=sql_ledger,
        )
    assert sql_ledger.get_last_timestamp("S_SQL_RB", "sql_F_AE") is None
    assert sql_ledger.get_sdtm_lineage("S_SQL_RB", "sql_F_AE") == {
        "sdtm_lineage": {},
        "sdtm_seq_watermarks": {},
    }

    export_to_sql_by_form(
        sdk,
        "S_SQL_RB",
        f"sqlite:///{sql_db}",
        as_sdtm=True,
        incremental=True,
        batch_size=2,
        quality_gate_enabled=False,
        state_provider=sql_ledger,
    )
    with sqlite3.connect(sql_db) as conn:
        sql_df = pd.read_sql_query('SELECT AESEQ FROM "F_AE" ORDER BY AESEQ', conn)
    assert list(sql_df["AESEQ"]) == [1, 2, 3, 4, 5, 6]


def test_cli_export_sdtm_incremental_with_ledger_path(tmp_path: Path) -> None:
    """CLI `imednet export csv --as-sdtm --incremental` uses session caching without get_sdtm_lineage."""
    ledger_file = tmp_path / "cli_ledger.json"
    csv_file = tmp_path / "cli_ae.csv"
    records = [_ae_record(900 + i, ae_term=f"CLI AE {i}", minute=i, day=4) for i in range(1, 5)]
    sdk = _build_sdk(records)

    with (
        patch("imednet.cli.utils.context.get_sdk", return_value=sdk),
        patch.object(
            ExtractionStateLedger,
            "get_sdtm_lineage",
            wraps=ExtractionStateLedger.get_sdtm_lineage,
        ) as spy_cli_lineage,
    ):
        cli_mod.app(
            [
                "export",
                "csv",
                "STUDY_CLI",
                str(csv_file),
                "--as-sdtm",
                "--incremental",
                "--ledger-path",
                str(ledger_file),
                "--no-quality-gate",
            ]
        )

    assert spy_cli_lineage.call_count == 0
    df = pd.read_csv(csv_file)
    assert list(df["AESEQ"]) == [1, 2, 3, 4]


def test_streaming_export_clears_synced_sdtm_session_id_on_completion(tmp_path: Path) -> None:
    """_clear_sink_active_context resets _synced_sdtm_session_id when a streaming run exits."""
    provider = FileStateProvider(tmp_path / "sync_reset.json")
    cfg = SinkConfig(
        study_key="S_SYNC_RESET",
        batch_size=2,
        incremental=True,
        as_sdtm=True,
        mask_phi=False,
        state_provider=provider,
        stream_name="ae_stream",
    )

    class _SessionTrackedSink(_RecordingSdtmSink):
        def __init__(self, config: SinkConfig) -> None:
            super().__init__(config)
            self._synced_sdtm_session_id: int | None = None

        def write_batch(self, records: Sequence[Any], *, batch_id: str) -> int:
            counters, _, _ = rehydrate_sdtm_lineage(self)
            self._synced_sdtm_session_id = id(counters)
            return super().write_batch(records, batch_id=batch_id)

    sink = _SessionTrackedSink(cfg)
    sdk = _build_sdk([_ae_record(1, ae_term="AE 1", minute=1)])
    assert run_streaming_export(sdk, "S_SYNC_RESET", sink, cfg, stream_name="ae_stream") == 1
    assert sink._synced_sdtm_session_id is None


def _assert_dm_secondary_indexes_consistent(session: SdtmLineageSession) -> None:
    """Assert that all private DM secondary indexes exactly mirror canonical session fields."""
    expected_dm_rev: dict[str, tuple[str, str]] = {}
    for subj_key, bucket in session.dm_records.items():
        for rid_str in bucket:
            expected_dm_rev[rid_str] = subj_key
    assert session._dm_record_to_subject == expected_dm_rev

    expected_uncommitted_rev: dict[str, tuple[str, str]] = {}
    for subj_key, bucket in session.uncommitted_dm_records.items():
        for rid_str in bucket:
            expected_uncommitted_rev[rid_str] = subj_key
    assert session._uncommitted_dm_record_to_subject == expected_uncommitted_rev

    expected_lineage_by_subj: dict[tuple[str, str], set[str]] = {}
    for rid_str, entry in session.full_lineage.items():
        if str(entry.get("domain") or "").strip().upper() == "DM":
            st_val = str(entry.get("study_id") or session.study_key).strip() or session.study_key
            usub_val = str(entry.get("usubjid") or "").strip()
            expected_lineage_by_subj.setdefault((st_val, usub_val), set()).add(rid_str)
    assert session._dm_lineage_ids_by_subject == expected_lineage_by_subj

    assert session._dirty_dm_subjects_set == set(session.dirty_dm_subjects)
    assert len(session.dirty_dm_subjects) == len(session._dirty_dm_subjects_set)


def test_dm_secondary_indexes_initialized_for_from_payload_and_direct_construction() -> None:
    """Both from_payload and direct SdtmLineageSession(...) initialize secondary DM indexes."""
    dm_row_1 = {"STUDYID": "STUDY1", "DOMAIN": "DM", "USUBJID": "S01", "SEX": "F"}
    dm_row_2 = {"STUDYID": "STUDY1", "DOMAIN": "DM", "USUBJID": "S02", "SEX": "M"}

    hydrated = SdtmLineageSession.from_payload(
        "STUDY1",
        "dm_stream",
        lineage={
            "101": {
                "study_id": "STUDY1",
                "domain": "DM",
                "usubjid": "S01",
                "seq_col": None,
                "seq_val": None,
                "dm_row": dm_row_1,
            },
            "102": {
                "study_id": "STUDY1",
                "domain": "DM",
                "usubjid": "S01",
                "seq_col": None,
                "seq_val": None,
            },
            "201": {
                "study_id": "STUDY1",
                "domain": "AE",
                "usubjid": "S01",
                "seq_col": "AESEQ",
                "seq_val": 1,
            },
        },
    )
    _assert_dm_secondary_indexes_consistent(hydrated)
    assert hydrated._find_dm_subject_for_record_id("101") == ("STUDY1", "S01")
    assert hydrated._find_dm_subject_for_record_id("102") == ("STUDY1", "S01")
    assert hydrated._find_dm_subject_for_record_id("201") is None
    assert hydrated._is_subject_dm_state_complete(("STUDY1", "S01")) is False

    direct = SdtmLineageSession(
        study_key="STUDY1",
        stream_name="direct_stream",
        full_lineage={
            "301": {
                "study_id": "STUDY1",
                "domain": "DM",
                "usubjid": "S02",
                "seq_col": None,
                "seq_val": None,
                "dm_row": dm_row_2,
            }
        },
        dm_records={("STUDY1", "S02"): {"301": dict(dm_row_2)}},
        uncommitted_dm_records={
            ("STUDY1", "S03"): {"302": {"STUDYID": "STUDY1", "DOMAIN": "DM", "USUBJID": "S03"}}
        },
        dirty_dm_subjects=[("STUDY1", "S03")],
    )
    _assert_dm_secondary_indexes_consistent(direct)
    assert direct._find_dm_subject_for_record_id("301") == ("STUDY1", "S02")
    assert direct._find_dm_subject_for_record_id("302") == ("STUDY1", "S03")
    assert direct._is_subject_dm_state_complete(("STUDY1", "S02")) is True


def test_dm_secondary_indexes_coalescing_reassignment_voiding_apply_updates_and_rollback() -> None:
    """Secondary DM indexes stay synchronized across staging, reassignment, voiding, apply_updates, and rollback."""
    session = SdtmLineageSession.from_payload("STUDY1", "dm_lifecycle")
    _assert_dm_secondary_indexes_consistent(session)

    # 1. Multi-record DM staging with DMDTC and record_id tie-breaking & insertion-ordered dirty_dm_subjects
    added = session.stage_dm_rows(
        [
            {
                "STUDYID": "STUDY1",
                "DOMAIN": "DM",
                "USUBJID": "S01",
                "SEX": "F",
                "DMDTC": "2026-01-01",
                "record_id": "10",
            },
            {
                "STUDYID": "STUDY1",
                "DOMAIN": "DM",
                "USUBJID": "S02",
                "SEX": "M",
                "DMDTC": "2026-01-02",
                "record_id": "20",
            },
            {
                "STUDYID": "STUDY1",
                "DOMAIN": "DM",
                "USUBJID": "S01",
                "AGE": 42,
                "DMDTC": "2026-01-03",
                "record_id": "11",
            },
        ]
    )
    assert added == 2
    assert session.dirty_dm_subjects == [("STUDY1", "S01"), ("STUDY1", "S02")]
    _assert_dm_secondary_indexes_consistent(session)

    # Re-staging an already-dirty subject returns 0 newly dirtied and preserves insertion order
    assert (
        session.stage_dm_rows(
            [
                {
                    "STUDYID": "STUDY1",
                    "DOMAIN": "DM",
                    "USUBJID": "S01",
                    "RACE": "WHITE",
                    "DMDTC": "2026-01-03",
                    "record_id": "12",
                }
            ]
        )
        == 0
    )
    assert session.dirty_dm_subjects == [("STUDY1", "S01"), ("STUDY1", "S02")]
    _assert_dm_secondary_indexes_consistent(session)

    # 2. Staged-to-staged reassignment (record 20 moves from S02 -> S03; S02 becomes superseded)
    added_reassign = session.stage_dm_rows(
        [
            {
                "STUDYID": "STUDY1",
                "DOMAIN": "DM",
                "USUBJID": "S03",
                "SEX": "M",
                "DMDTC": "2026-01-04",
                "record_id": "20",
            }
        ]
    )
    assert added_reassign == 1
    assert session.dirty_dm_subjects == [("STUDY1", "S01"), ("STUDY1", "S03")]
    assert ("STUDY1", "DM", "S02", None, None) in session.superseded_sdtm_keys
    assert session._find_dm_subject_for_record_id("20") == ("STUDY1", "S03")
    _assert_dm_secondary_indexes_consistent(session)

    # Flush and apply_updates commit state
    coalesced, muts, auth = session.flush_dm_rows(preserve_record_id=True)
    assert [r["USUBJID"] for r in coalesced] == ["S01", "S03"]
    assert coalesced[0]["SEX"] == "F"
    assert coalesced[0]["AGE"] == 42
    assert coalesced[0]["RACE"] == "WHITE"
    assert coalesced[0]["RECORD_ID"] == 12
    assert auth == {("STUDY1", "S01"), ("STUDY1", "S03")}
    _assert_dm_secondary_indexes_consistent(session)

    session.apply_updates(muts)
    _assert_dm_secondary_indexes_consistent(session)
    assert session._find_dm_subject_for_record_id("10") == ("STUDY1", "S01")
    assert session._find_dm_subject_for_record_id("20") == ("STUDY1", "S03")

    # 3. Rollback safety: evict_uncommitted_dm clears uncommitted indexes without altering committed ones
    session.stage_dm_rows(
        [
            {"STUDYID": "STUDY1", "DOMAIN": "DM", "USUBJID": "S04", "SEX": "F", "record_id": "40"},
            {"STUDYID": "STUDY1", "DOMAIN": "DM", "USUBJID": "S04", "SEX": "M", "record_id": "20"},
        ]
    )
    assert session._find_dm_subject_for_record_id("40") == ("STUDY1", "S04")
    _assert_dm_secondary_indexes_consistent(session)

    session.evict_uncommitted_dm()
    _assert_dm_secondary_indexes_consistent(session)
    assert session._find_dm_subject_for_record_id("40") is None
    assert session._find_dm_subject_for_record_id("20") == ("STUDY1", "S03")
    assert session.dirty_dm_subjects == []

    # 4. Partial DM voiding (void record 12 on S01; records 10 and 11 remain)
    passthrough, fully_voided = session.reconcile_voided_dm(
        [{"STUDYID": "STUDY1", "DOMAIN": "DM", "USUBJID": "S01", "record_id": "12"}]
    )
    assert passthrough == []
    assert fully_voided == []
    assert session.dirty_dm_subjects == [("STUDY1", "S01")]
    _assert_dm_secondary_indexes_consistent(session)

    # Full DM voiding (void record 20 on S03; 0 active records remain)
    passthrough2, fully_voided2 = session.reconcile_voided_dm(
        [{"STUDYID": "STUDY1", "DOMAIN": "DM", "USUBJID": "S03", "record_id": "20"}]
    )
    assert len(passthrough2) == 1
    assert fully_voided2 == [("STUDY1", "S03")]
    _assert_dm_secondary_indexes_consistent(session)

    # Flush both partial and full voids and apply lineage tombstones
    coalesced2, muts2, _ = session.flush_dm_rows()
    assert len(coalesced2) == 1
    assert coalesced2[0]["USUBJID"] == "S01"
    assert "RACE" not in coalesced2[0]
    assert muts2["12"] is None
    assert muts2["20"] is None
    _assert_dm_secondary_indexes_consistent(session)

    session.apply_updates(muts2)
    _assert_dm_secondary_indexes_consistent(session)
    assert session._find_dm_subject_for_record_id("12") is None
    assert session._find_dm_subject_for_record_id("20") is None
    assert ("STUDY1", "S03") not in session._dm_lineage_ids_by_subject

    # 5. apply_updates domain and subject reassignments (DM -> AE, AE -> DM, DM -> DM subject move)
    session.apply_updates(
        {
            "10": {
                "study_id": "STUDY1",
                "domain": "AE",
                "usubjid": "S01",
                "seq_col": "AESEQ",
                "seq_val": 1,
            },
            "11": {
                "study_id": "STUDY1",
                "domain": "DM",
                "usubjid": "S09",
                "seq_col": None,
                "seq_val": None,
                "dm_row": {"STUDYID": "STUDY1", "DOMAIN": "DM", "USUBJID": "S09", "AGE": 42},
            },
        }
    )
    _assert_dm_secondary_indexes_consistent(session)
    assert session._find_dm_subject_for_record_id("10") is None
    assert session._find_dm_subject_for_record_id("11") == ("STUDY1", "S09")
    assert ("STUDY1", "S01") not in session._dm_lineage_ids_by_subject
    assert session._dm_lineage_ids_by_subject[("STUDY1", "S09")] == {"11"}


def test_resolve_voided_sdtm_keys_uses_dm_lineage_index_for_active_siblings() -> None:
    """resolve_voided_sdtm_keys suppresses DM deletion when active DM siblings exist in lineage."""
    cfg = SinkConfig(study_key="STUDY_V", as_sdtm=True, mask_phi=False)
    sink = _RecordingSdtmSink(cfg)
    session = SdtmLineageSession.from_payload(
        "STUDY_V",
        "records",
        lineage={
            "501": {
                "study_id": "STUDY_V",
                "domain": "DM",
                "usubjid": "S_MULTI",
                "seq_col": None,
                "seq_val": None,
                "dm_row": {"STUDYID": "STUDY_V", "DOMAIN": "DM", "USUBJID": "S_MULTI", "SEX": "F"},
            },
            # Legacy DM sibling without dm_row (only tracked in full_lineage / _dm_lineage_ids_by_subject)
            "502": {
                "study_id": "STUDY_V",
                "domain": "DM",
                "usubjid": "S_MULTI",
                "seq_col": None,
                "seq_val": None,
            },
            "601": {
                "study_id": "STUDY_V",
                "domain": "DM",
                "usubjid": "S_SINGLE",
                "seq_col": None,
                "seq_val": None,
                "dm_row": {"STUDYID": "STUDY_V", "DOMAIN": "DM", "USUBJID": "S_SINGLE", "SEX": "M"},
            },
        },
    )
    _assert_dm_secondary_indexes_consistent(session)
    sink._sdtm_lineage_session = {("STUDY_V", "records", 0): session}  # type: ignore[attr-defined]

    # Voiding only 501 leaves legacy sibling 502 active -> no DM deletion key emitted
    keys_partial = resolve_voided_sdtm_keys(
        [{"STUDYID": "STUDY_V", "DOMAIN": "DM", "USUBJID": "S_MULTI", "record_id": "501"}],
        sink,
        study_key="STUDY_V",
    )
    assert keys_partial == []

    # Voiding both 501 and 502 leaves 0 active siblings -> DM deletion key emitted
    keys_full = resolve_voided_sdtm_keys(
        [
            {"STUDYID": "STUDY_V", "DOMAIN": "DM", "USUBJID": "S_MULTI", "record_id": "501"},
            {"STUDYID": "STUDY_V", "DOMAIN": "DM", "USUBJID": "S_MULTI", "record_id": "502"},
            {"STUDYID": "STUDY_V", "DOMAIN": "DM", "USUBJID": "S_SINGLE", "record_id": "601"},
        ],
        sink,
        study_key="STUDY_V",
    )
    assert {(k["study_id"], k["domain"], k["usubjid"]) for k in keys_full} == {
        ("STUDY_V", "DM", "S_MULTI"),
        ("STUDY_V", "DM", "S_SINGLE"),
    }


def test_dm_stage_and_flush_scales_linearly_at_4000_subjects() -> None:
    """Staging and flushing 4,000 DM subjects with 20,000 lineage entries completes linearly in <1s."""
    n_subjects = 4000
    lineage: dict[str, dict[str, Any]] = {}
    for i in range(n_subjects):
        usubjid = f"STUDY1-S{i:05d}"
        for k in range(4):
            lineage[f"AE_{i}_{k}"] = {
                "study_id": "STUDY1",
                "domain": "AE",
                "usubjid": usubjid,
                "seq_col": "AESEQ",
                "seq_val": k + 1,
            }
        lineage[f"DM_PRE_{i}"] = {
            "study_id": "STUDY1",
            "domain": "DM",
            "usubjid": usubjid,
            "seq_col": None,
            "seq_val": None,
            "dm_row": {
                "STUDYID": "STUDY1",
                "DOMAIN": "DM",
                "USUBJID": usubjid,
                "SEX": "F",
                "DMDTC": "2026-01-01",
            },
        }
    session = SdtmLineageSession.from_payload("STUDY1", "scale_test", lineage=lineage)
    rows = [
        {
            "STUDYID": "STUDY1",
            "DOMAIN": "DM",
            "USUBJID": f"STUDY1-S{i:05d}",
            "AGE": 25 + (i % 50),
            "DMDTC": "2026-02-01",
            "record_id": f"DM_NEW_{i}",
        }
        for i in range(n_subjects)
    ]

    t0 = time.perf_counter()
    staged_count = session.stage_dm_rows(rows)
    coalesced, muts, auth = session.flush_dm_rows()
    session.apply_updates(muts)
    elapsed = time.perf_counter() - t0

    assert staged_count == n_subjects
    assert len(coalesced) == n_subjects
    assert len(auth) == n_subjects
    assert (
        elapsed < 2.0
    )  # Well under 1s on typical hardware (~0.2s); generous ceiling avoids CI flakes
    _assert_dm_secondary_indexes_consistent(session)


def test_non_transactional_sdtm_exports_defer_lineage_write_to_completion(
    tmp_path: Path,
) -> None:
    """Non-transactional SDTM SQL-by-form and Hive Parquet exports with ledger_path call record_sdtm_lineage once."""
    from imednet.integrations.export import async_export_to_sql_by_form
    from imednet.integrations.parquet import async_export_to_hive_parquet

    forms, variables = _make_ae_forms_and_vars()
    ae_only_forms = [f for f in forms if f.form_key == "F_AE"]
    ae_only_vars = [v for v in variables if v.form_key == "F_AE"]
    records = [_ae_record(1000 + i, ae_term=f"AE {i}", minute=i % 60, day=1) for i in range(1, 21)]

    orig_record_sdtm_lineage = FileStateProvider.record_sdtm_lineage

    def _counting_record(counter: list[int]) -> Any:
        def _wrapped(self: FileStateProvider, *args: Any, **kwargs: Any) -> None:
            counter.append(1)
            orig_record_sdtm_lineage(self, *args, **kwargs)

        return _wrapped

    # 1. Sync multi-form SQL export (incremental=False, ledger_path set, batch_size=2 -> 10 batches)
    sql_ledger = tmp_path / "sync_sql_ledger.json"
    sync_sql_calls: list[int] = []
    with patch.object(FileStateProvider, "record_sdtm_lineage", _counting_record(sync_sql_calls)):
        export_to_sql_by_form(
            _build_sdk(records, forms=ae_only_forms, variables=ae_only_vars),
            "S_DEFER_SQL",
            f"sqlite:///{tmp_path / 'sync_sql.db'}",
            as_sdtm=True,
            incremental=False,
            batch_size=2,
            mask_phi=False,
            quality_gate_enabled=False,
            ledger_path=str(sql_ledger),
        )
    assert len(sync_sql_calls) == 1
    persisted_sql = FileStateProvider(sql_ledger).get_sdtm_lineage("S_DEFER_SQL", "domain:AE")
    assert len(persisted_sql["sdtm_lineage"]) == 20
    assert persisted_sql["sdtm_seq_watermarks"]["AE:SUBJ-01"] == 20

    # 2. Async multi-form SQL export (incremental=False, ledger_path set, batch_size=2 -> 10 batches)
    async_sql_ledger = tmp_path / "async_sql_ledger.json"
    async_sql_calls: list[int] = []
    with patch.object(FileStateProvider, "record_sdtm_lineage", _counting_record(async_sql_calls)):
        asyncio.run(
            async_export_to_sql_by_form(
                _build_sdk(records, forms=ae_only_forms, variables=ae_only_vars),
                "S_DEFER_ASQL",
                f"sqlite:///{tmp_path / 'async_sql.db'}",
                as_sdtm=True,
                incremental=False,
                batch_size=2,
                mask_phi=False,
                quality_gate_enabled=False,
                ledger_path=str(async_sql_ledger),
            )
        )
    assert len(async_sql_calls) == 1
    persisted_asql = FileStateProvider(async_sql_ledger).get_sdtm_lineage(
        "S_DEFER_ASQL", "domain:AE"
    )
    assert len(persisted_asql["sdtm_lineage"]) == 20
    assert persisted_asql["sdtm_seq_watermarks"]["AE:SUBJ-01"] == 20

    # 3. Sync & Async Hive Parquet exports (incremental=False, ledger_path set, batch_size=2)
    pq_ledger = tmp_path / "sync_pq_ledger.json"
    sync_pq_calls: list[int] = []
    with patch.object(FileStateProvider, "record_sdtm_lineage", _counting_record(sync_pq_calls)):
        export_to_hive_parquet(
            _build_sdk(records, forms=ae_only_forms, variables=ae_only_vars),
            "S_DEFER_PQ",
            str(tmp_path / "sync_pq"),
            as_sdtm=True,
            incremental=False,
            batch_size=2,
            mask_phi=False,
            quality_gate_enabled=False,
            ledger_path=str(pq_ledger),
        )
    assert len(sync_pq_calls) == 1
    persisted_pq = FileStateProvider(pq_ledger).get_sdtm_lineage("S_DEFER_PQ", "hive_parquet_F_AE")
    assert len(persisted_pq["sdtm_lineage"]) == 20
    assert persisted_pq["sdtm_seq_watermarks"]["AE:SUBJ-01"] == 20

    async_pq_ledger = tmp_path / "async_pq_ledger.json"
    async_pq_calls: list[int] = []
    with patch.object(FileStateProvider, "record_sdtm_lineage", _counting_record(async_pq_calls)):
        asyncio.run(
            async_export_to_hive_parquet(
                _build_sdk(records, forms=ae_only_forms, variables=ae_only_vars),
                "S_DEFER_APQ",
                str(tmp_path / "async_pq"),
                as_sdtm=True,
                incremental=False,
                batch_size=2,
                mask_phi=False,
                quality_gate_enabled=False,
                ledger_path=str(async_pq_ledger),
            )
        )
    assert len(async_pq_calls) == 1
    persisted_apq = FileStateProvider(async_pq_ledger).get_sdtm_lineage(
        "S_DEFER_APQ", "hive_parquet_F_AE"
    )
    assert len(persisted_apq["sdtm_lineage"]) == 20
    assert persisted_apq["sdtm_seq_watermarks"]["AE:SUBJ-01"] == 20


def test_standalone_tabular_sink_flushes_lineage_and_tombstones_once_on_close(
    tmp_path: Path,
) -> None:
    """Standalone _TabularTransformSink buffers lineage across batches and flushes once on close()."""
    from imednet.integrations.export import TabularCSVSink

    provider = FileStateProvider(tmp_path / "standalone_tabular.json")
    provider.record_sdtm_lineage(
        "S_TAB",
        "tab_stream",
        lineage_updates={
            "50": {
                "study_id": "S_TAB",
                "domain": "AE",
                "usubjid": "SUBJ-01",
                "seq_col": "AESEQ",
                "seq_val": 2,
            }
        },
        seq_watermarks={"AE:SUBJ-01": 2},
    )

    cfg = TabularSinkConfig(
        study_key="S_TAB",
        as_sdtm=True,
        sdtm_domain="AE",
        mask_phi=False,
        state_provider=provider,
        stream_name="tab_stream",
    )
    inner = TabularCSVSink(tmp_path / "standalone_out.csv", cfg)
    sink = _TabularTransformSink(
        inner,
        mapper=None,
        record_model=None,
        variable_keys=["AETERM"],
        label_map={"AETERM": "AE Term"},
        config=cfg,
        sanitize=False,
    )

    with patch.object(
        provider, "record_sdtm_lineage", wraps=provider.record_sdtm_lineage
    ) as spy_rec:
        sink.write_batch([_ae_record(51, minute=1)], batch_id="b1")
        sink.write_batch([_ae_record(52, minute=2)], batch_id="b2")
        commit_sdtm_lineage(sink, {"50": None, "51": None})
        # Deferred: nothing written to provider before close()
        assert spy_rec.call_count == 0
        sink.close()
        assert spy_rec.call_count == 1
        # Idempotent second close does not rewrite
        sink.close()
        assert spy_rec.call_count == 1

    persisted = provider.get_sdtm_lineage("S_TAB", "tab_stream")
    assert "50" not in persisted["sdtm_lineage"]
    assert "51" not in persisted["sdtm_lineage"]
    assert persisted["sdtm_lineage"]["52"]["seq_val"] == 4
    assert persisted["sdtm_seq_watermarks"]["AE:SUBJ-01"] == 4


def test_transactional_commit_with_deletions_updates_in_place_without_recopying(
    tmp_path: Path,
) -> None:
    """Transactional commit_sdtm_lineage updates tx_meta['sdtm_lineage'] in place after deletions."""
    ledger_path = tmp_path / "tx_incremental_tombstones.json"
    provider = FileStateProvider(ledger_path)
    provider.record_sdtm_lineage(
        "S_TX_DEL",
        "tx_stream",
        lineage_updates={
            "1": {
                "study_id": "S_TX_DEL",
                "domain": "AE",
                "usubjid": "SUBJ-01",
                "seq_col": "AESEQ",
                "seq_val": 1,
            },
            "2": {
                "study_id": "S_TX_DEL",
                "domain": "AE",
                "usubjid": "SUBJ-01",
                "seq_col": "AESEQ",
                "seq_val": 2,
            },
        },
        seq_watermarks={"AE:SUBJ-01": 2},
    )

    cfg = SinkConfig(
        study_key="S_TX_DEL",
        as_sdtm=True,
        incremental=True,
        mask_phi=False,
        state_provider=provider,
        stream_name="tx_stream",
    )
    sink = _RecordingSdtmSink(cfg)

    with provider.transaction("S_TX_DEL", "tx_stream") as tx:
        sink._active_tx = tx
        sink._active_state_provider = provider
        sink._active_study_key = "S_TX_DEL"
        sink._active_stream_name = "tx_stream"

        # Batch 1 (addition only): aliases session.full_lineage
        commit_sdtm_lineage(
            sink,
            {
                "3": {
                    "study_id": "S_TX_DEL",
                    "domain": "AE",
                    "usubjid": "SUBJ-01",
                    "seq_col": "AESEQ",
                    "seq_val": 3,
                }
            },
        )
        session, *_ = _get_or_create_sdtm_lineage_session(sink)
        assert tx["metadata"]["sdtm_lineage"] is session.full_lineage

        # Batch 2 (first deletion): allocates dedicated dict once with tombstone
        commit_sdtm_lineage(sink, {"1": None})
        tx_lin_after_del = tx["metadata"]["sdtm_lineage"]
        assert tx_lin_after_del is not session.full_lineage
        assert tx_lin_after_del["1"] is None

        # Batches 3..12 (subsequent additions and another deletion): mutate same dict in place
        for idx in range(4, 14):
            updates: dict[str, dict[str, Any] | None] = {
                str(idx): {
                    "study_id": "S_TX_DEL",
                    "domain": "AE",
                    "usubjid": "SUBJ-01",
                    "seq_col": "AESEQ",
                    "seq_val": idx,
                }
            }
            if idx == 8:
                updates["2"] = None
            commit_sdtm_lineage(sink, updates)
            assert tx["metadata"]["sdtm_lineage"] is tx_lin_after_del

        assert tx_lin_after_del["1"] is None
        assert tx_lin_after_del["2"] is None
        assert tx_lin_after_del["13"]["seq_val"] == 13
        tx["records_processed"] = 12

    persisted = provider.get_sdtm_lineage("S_TX_DEL", "tx_stream")
    assert "1" not in persisted["sdtm_lineage"]
    assert "2" not in persisted["sdtm_lineage"]
    assert persisted["sdtm_lineage"]["3"]["seq_val"] == 3
    assert persisted["sdtm_lineage"]["13"]["seq_val"] == 13
    assert persisted["sdtm_seq_watermarks"]["AE:SUBJ-01"] == 13

    raw_disk = json.loads(ledger_path.read_text(encoding="utf-8"))
    stream_meta = raw_disk["studies"]["S_TX_DEL"]["streams"]["tx_stream"]["metadata"]
    assert "_sdtm_lineage_incremental_dict" not in stream_meta
    assert (
        "_sdtm_lineage_incremental_dict"
        not in raw_disk["studies"]["S_TX_DEL"]["streams"]["tx_stream"]
    )


def test_get_prior_dm_keys_for_dirty_subjects_semantics() -> None:
    """get_prior_dm_keys_for_dirty_subjects inspects only active dirty subjects and honors exclude_keys."""
    session = SdtmLineageSession.from_payload(
        "STUDY1",
        "mongo",
        lineage={
            "101": {
                "study_id": "STUDY1",
                "domain": "DM",
                "usubjid": "SUBJ-01",
                "seq_col": None,
                "seq_val": None,
                "dm_row": {
                    "_id": "STUDY1/DM/SUBJ-01",
                    "STUDYID": "STUDY1",
                    "DOMAIN": "DM",
                    "USUBJID": "SUBJ-01",
                    "SEX": "F",
                    "COUNTRY": "USA",
                },
            },
            "102": {
                "study_id": "STUDY1",
                "domain": "DM",
                "usubjid": "SUBJ-01",
                "seq_col": None,
                "seq_val": None,
                "dm_row": {
                    "STUDYID": "STUDY1",
                    "DOMAIN": "DM",
                    "USUBJID": "SUBJ-01",
                    "RACE": "ASIAN",
                },
            },
            "201": {
                "study_id": "STUDY1",
                "domain": "DM",
                "usubjid": "SUBJ-02",
                "seq_col": None,
                "seq_val": None,
                "dm_row": {
                    "_id": "STUDY1/DM/SUBJ-02",
                    "STUDYID": "STUDY1",
                    "DOMAIN": "DM",
                    "USUBJID": "SUBJ-02",
                    "SEX": "M",
                    "ARM": "PLACEBO",
                },
            },
            "301": {
                "study_id": "STUDY1",
                "domain": "DM",
                "usubjid": "SUBJ-03",
                "seq_col": None,
                "seq_val": None,
                "dm_row": {
                    "STUDYID": "STUDY1",
                    "DOMAIN": "DM",
                    "USUBJID": "SUBJ-03",
                    "SEX": "F",
                },
            },
        },
        watermarks={},
    )

    # 1. Empty dirty list returns {} immediately without scanning dm_records
    assert session.dirty_dm_subjects == []
    assert session.get_prior_dm_keys_for_dirty_subjects() == {}
    assert session.get_prior_dm_keys_for_dirty_subjects(exclude_keys=frozenset({"_id"})) == {}

    # 2. Dirty subset + exclude_keys returns only dirty subjects' committed keys
    session.stage_dm_rows(
        [
            {
                "STUDYID": "STUDY1",
                "DOMAIN": "DM",
                "USUBJID": "SUBJ-01",
                "SEX": "F",
                "record_id": 101,
            },
            {
                "STUDYID": "STUDY1",
                "DOMAIN": "DM",
                "USUBJID": "SUBJ-NEW",
                "SEX": "M",
                "record_id": 401,
            },
        ]
    )
    keys_all = session.get_prior_dm_keys_for_dirty_subjects()
    assert set(keys_all) == {("STUDY1", "SUBJ-01")}
    assert keys_all[("STUDY1", "SUBJ-01")] == {
        "_id",
        "STUDYID",
        "DOMAIN",
        "USUBJID",
        "SEX",
        "COUNTRY",
        "RACE",
    }

    keys_filtered = session.get_prior_dm_keys_for_dirty_subjects(
        exclude_keys=frozenset({"_id", "COUNTRY"})
    )
    assert keys_filtered == {("STUDY1", "SUBJ-01"): {"STUDYID", "DOMAIN", "USUBJID", "SEX", "RACE"}}
    assert ("STUDY1", "SUBJ-02") not in keys_filtered
    assert ("STUDY1", "SUBJ-NEW") not in keys_filtered

    # 3. Subject explicitly in uncommitted_voided_dm_subjects is excluded even if dirty
    session.uncommitted_voided_dm_subjects.add(("STUDY1", "SUBJ-01"))
    assert session.get_prior_dm_keys_for_dirty_subjects() == {}
    session.evict_uncommitted_dm()

    # 4. Partial vs full DM void via reconcile_voided_dm
    session.reconcile_voided_dm(
        [
            {"STUDYID": "STUDY1", "DOMAIN": "DM", "USUBJID": "SUBJ-01", "record_id": 102},
            {"STUDYID": "STUDY1", "DOMAIN": "DM", "USUBJID": "SUBJ-02", "record_id": 201},
        ]
    )
    void_prior = session.get_prior_dm_keys_for_dirty_subjects(exclude_keys=frozenset({"_id"}))
    # SUBJ-01 is partially voided (dirty), SUBJ-02 is fully voided (excluded), SUBJ-03 is clean
    assert set(void_prior) == {("STUDY1", "SUBJ-01")}
    assert "RACE" in void_prior[("STUDY1", "SUBJ-01")]
    assert "_id" not in void_prior[("STUDY1", "SUBJ-01")]
    session.evict_uncommitted_dm()

    # 5. Subject reassignment marks old subject dirty when sibling remains; prior keys preserved
    session.stage_dm_rows(
        [
            {
                "STUDYID": "STUDY1",
                "DOMAIN": "DM",
                "USUBJID": "SUBJ-04",
                "RACE": "ASIAN",
                "record_id": 102,
            }
        ]
    )
    reassign_prior = session.get_prior_dm_keys_for_dirty_subjects(exclude_keys=frozenset({"_id"}))
    assert set(reassign_prior) == {("STUDY1", "SUBJ-01")}
    assert "RACE" in reassign_prior[("STUDY1", "SUBJ-01")]
    assert ("STUDY1", "SUBJ-03") not in reassign_prior
    assert ("STUDY1", "SUBJ-04") not in reassign_prior
