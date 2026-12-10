"""Tests for AsyncRecordMapper scoped caching, concurrency, streaming, and thread offloading."""

from __future__ import annotations

import asyncio
import gc
import time
from collections import Counter
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import MagicMock

import pandas as pd
import pytest

from imednet.spi.models import Form, FormSummary, Interval, Record, Site, Variable, Visit
from imednet_workflows.record_mapper import AsyncRecordMapper


def _make_record(
    record_id: int,
    *,
    study_key: str = "STUDY_PERF",
    subject_key: str = "SUBJ-0001",
    form_id: int = 10,
    form_key: str | None = "AE",
    visit_id: int | None = 100,
    interval_id: int | None = 100,
    interval_name: str | None = "Screening",
    site_id: int | None = 1,
    site_name: str | None = "Site Alpha",
    record_data: dict[str, Any] | None = None,
) -> Record:
    rec = Record(
        record_id=record_id,
        study_key=study_key,
        subject_key=subject_key,
        form_id=form_id,
        form_key=form_key,
        visit_id=visit_id,
        interval_id=interval_id,
        site_id=site_id,
        record_data=record_data
        if record_data is not None
        else {"AETERM": f"Event {record_id}", "AESEV": "MILD"},
    )
    if site_name is not None:
        object.__setattr__(rec, "site_name", site_name)
    if interval_name is not None:
        object.__setattr__(rec, "interval_name", interval_name)
    return rec


class _InstrumentedAsyncSdk:
    """Async facade stub tracking endpoint call counts, concurrency, and streaming progress."""

    def __init__(
        self,
        *,
        records: list[Record] | None = None,
        records_by_form: dict[int, list[Record]] | None = None,
        delay: float = 0.0,
        stream_batch_size: int | None = None,
        stream_batch_delay: float = 0.0,
    ) -> None:
        self.calls: Counter[str] = Counter()
        self.form_record_calls: list[int | None] = []
        self.active_record_streams = 0
        self.max_concurrent_record_streams = 0
        self.active_metadata_calls = 0
        self.max_concurrent_metadata_calls = 0
        self.records_yielded = 0
        self._delay = delay
        self._stream_batch_size = stream_batch_size
        self._stream_batch_delay = stream_batch_delay
        self._records = records if records is not None else []
        self._records_by_form = records_by_form or {}
        self.forms_data: list[Form] = [
            Form(form_id=10, form_key="AE", form_name="Adverse Events"),
        ]
        self.variables_data: list[Variable] = [
            Variable(
                form_id=10,
                form_key="AE",
                variable_name="AETERM",
                label="Adverse Event Term",
                variable_type="text",
            ),
            Variable(
                form_id=10,
                form_key="AE",
                variable_name="AESEV",
                label="Severity",
                variable_type="text",
            ),
        ]
        self.sites_data: list[Site] = [Site(site_id=1, site_name="Site Alpha")]
        self.intervals_data: list[Interval] = [
            Interval(
                interval_id=100,
                interval_name="Screening",
                forms=[FormSummary(form_id=10, form_key="AE", form_name="Adverse Events")],
            )
        ]
        self.visits_data: list[Visit] = [
            Visit(visit_id=100, interval_id=100, interval_name="Screening")
        ]

    async def _track_meta(self, name: str) -> None:
        self.calls[name] += 1
        self.active_metadata_calls += 1
        self.max_concurrent_metadata_calls = max(
            self.max_concurrent_metadata_calls, self.active_metadata_calls
        )
        try:
            if self._delay > 0:
                await asyncio.sleep(self._delay)
        finally:
            self.active_metadata_calls -= 1

    async def get_variables(self, study_key: str, **_kwargs: Any) -> list[Variable]:
        await self._track_meta("variables")
        return list(self.variables_data)

    async def get_forms(self, study_key: str, **_kwargs: Any) -> list[Form]:
        await self._track_meta("forms")
        return list(self.forms_data)

    async def get_sites(self, study_key: str, **_kwargs: Any) -> list[Site]:
        await self._track_meta("sites")
        return list(self.sites_data)

    async def get_intervals(self, study_key: str, **_kwargs: Any) -> list[Interval]:
        await self._track_meta("intervals")
        return list(self.intervals_data)

    async def get_visits(self, study_key: str, **_kwargs: Any) -> list[Visit]:
        await self._track_meta("visits")
        return list(self.visits_data)

    async def get_records(self, study_key: str, **kwargs: Any) -> Any:
        self.calls["records"] += 1
        fid = kwargs.get("formId")
        self.form_record_calls.append(fid)
        if self._stream_batch_size is not None:
            return self._stream_records_gen(fid)
        self.active_record_streams += 1
        self.max_concurrent_record_streams = max(
            self.max_concurrent_record_streams, self.active_record_streams
        )
        try:
            if self._delay > 0:
                await asyncio.sleep(self._delay)
            if fid is not None and fid in self._records_by_form:
                return list(self._records_by_form[fid])
            if fid is not None:
                return [r for r in self._records if r.form_id == fid]
            return list(self._records)
        finally:
            self.active_record_streams -= 1

    async def _stream_records_gen(self, fid: int | None) -> AsyncIterator[Record]:
        self.active_record_streams += 1
        self.max_concurrent_record_streams = max(
            self.max_concurrent_record_streams, self.active_record_streams
        )
        try:
            source = (
                self._records_by_form[fid]
                if (fid is not None and fid in self._records_by_form)
                else (
                    [r for r in self._records if r.form_id == fid]
                    if fid is not None
                    else self._records
                )
            )
            batch_sz = self._stream_batch_size or len(source) or 1
            for idx, rec in enumerate(source):
                self.records_yielded += 1
                yield rec
                if (idx + 1) % batch_sz == 0 and self._stream_batch_delay > 0:
                    await asyncio.sleep(self._stream_batch_delay)
        finally:
            self.active_record_streams -= 1


@pytest.mark.asyncio
async def test_iter_dataframes_scoped_lookups_and_incremental_streaming() -> None:
    """iter_dataframes on 5,000 hydrated records only calls variables+records and yields early."""
    records = [_make_record(i, subject_key=f"SUBJ-{i // 10:04d}") for i in range(1, 5001)]
    sdk = _InstrumentedAsyncSdk(records=records, stream_batch_size=1000, stream_batch_delay=0.001)
    mapper = AsyncRecordMapper(sdk, chunk_size=1000, mask_phi=False)  # type: ignore[arg-type]

    chunks_seen = 0
    first_chunk_records_yielded = 0
    total_rows = 0

    async for df in mapper.iter_dataframes("STUDY_PERF"):
        chunks_seen += 1
        total_rows += len(df)
        if chunks_seen == 1:
            first_chunk_records_yielded = sdk.records_yielded
            assert len(df) == 1000

    assert chunks_seen == 5
    assert total_rows == 5000
    # First chunk must be yielded before the full 5,000-record stream is drained.
    assert first_chunk_records_yielded == 1000
    assert sdk.calls["variables"] == 1
    assert sdk.calls["records"] == 1
    assert sdk.calls["forms"] == 0
    assert sdk.calls["sites"] == 0
    assert sdk.calls["intervals"] == 0
    assert sdk.calls["visits"] == 0


@pytest.mark.asyncio
async def test_lazy_hydration_fetches_only_missing_endpoints_in_iter_dataframes_and_hierarchy() -> (
    None
):
    """Records missing site_name or interval metadata trigger lazy fetch of only missing lookups."""
    records = [
        _make_record(
            1,
            site_id=1,
            site_name=None,
            interval_id=None,
            interval_name=None,
            visit_id=100,
            form_key=None,
        )
    ]
    sdk = _InstrumentedAsyncSdk(records=records)
    # Remove form_key from variable so forms lookup is also required.
    sdk.variables_data = [
        Variable(
            form_id=10,
            form_key=None,
            variable_name="AETERM",
            label="Adverse Event Term",
            variable_type="text",
        )
    ]
    mapper = AsyncRecordMapper(sdk, chunk_size=100, mask_phi=False)  # type: ignore[arg-type]

    df = await mapper.dataframe("STUDY_LAZY")
    assert df["siteName"].tolist() == ["Site Alpha"]
    assert df["intervalId"].tolist() == [100]
    assert df["intervalName"].tolist() == ["Screening"]
    assert df["formKey"].tolist() == ["AE"]
    assert sdk.calls["variables"] == 1
    assert sdk.calls["sites"] == 1
    assert sdk.calls["visits"] == 1
    assert sdk.calls["forms"] == 1
    # intervals was not needed because visits already supplied interval_name.
    assert sdk.calls["intervals"] == 0

    # build_hierarchy on a fresh mapper with hydrated records skips sites and visits.
    hydrated_sdk = _InstrumentedAsyncSdk(records=[_make_record(1)])
    hier_mapper = AsyncRecordMapper(hydrated_sdk, mask_phi=False)  # type: ignore[arg-type]
    tree = await hier_mapper.build_hierarchy("STUDY_HYDRATED")
    assert len(tree) == 1
    assert hydrated_sdk.calls["forms"] == 1
    assert hydrated_sdk.calls["intervals"] == 1
    assert hydrated_sdk.calls["variables"] == 1
    assert hydrated_sdk.calls["sites"] == 0
    assert hydrated_sdk.calls["visits"] == 0


@pytest.mark.asyncio
async def test_multi_form_whitelist_streams_concurrently_within_semaphore_bound() -> None:
    """Four whitelisted forms fetch concurrently instead of sequentially and respect the bound."""
    records_by_form = {
        fid: [_make_record(fid * 100 + i, form_id=fid, form_key=f"F{fid}") for i in range(1, 6)]
        for fid in (10, 20, 30, 40)
    }
    sdk = _InstrumentedAsyncSdk(records_by_form=records_by_form, delay=0.05)
    sdk.variables_data = [
        Variable(form_id=fid, form_key=f"F{fid}", variable_name="AETERM", label="Term")
        for fid in (10, 20, 30, 40)
    ]
    mapper = AsyncRecordMapper(sdk, mask_phi=False)  # type: ignore[arg-type]

    t0 = time.perf_counter()
    df = await mapper.dataframe("STUDY_MULTI", form_whitelist=[10, 20, 30, 40])
    elapsed = time.perf_counter() - t0

    assert len(df) == 20
    assert sdk.max_concurrent_record_streams == 4
    # 4 sequential 50ms calls + 50ms variables would be >= 250ms; concurrent should be ~100ms.
    assert elapsed < 0.22

    # Verify semaphore bound caps concurrency when limit < number of forms.
    sdk2 = _InstrumentedAsyncSdk(records_by_form=records_by_form, delay=0.03)
    sdk2.variables_data = sdk.variables_data
    bounded_mapper = AsyncRecordMapper(sdk2, mask_phi=False)  # type: ignore[arg-type]
    bounded_mapper._max_concurrent_form_streams = 2
    df2 = await bounded_mapper.dataframe("STUDY_BOUNDED", form_whitelist=[10, 20, 30, 40])
    assert len(df2) == 20
    assert sdk2.max_concurrent_record_streams == 2


@pytest.mark.asyncio
async def test_consecutive_and_concurrent_calls_reuse_cached_metadata_and_deduplicate() -> None:
    """Consecutive calls reuse per-study caches and concurrent gather calls share one fetch."""
    records = [_make_record(1, site_name=None, interval_name=None)]
    sdk = _InstrumentedAsyncSdk(records=records, delay=0.02)
    mapper = AsyncRecordMapper(sdk, mask_phi=False)  # type: ignore[arg-type]

    # 1. Three consecutive calls on the same study
    df = await mapper.dataframe("STUDY_CACHE")
    assert len(df) == 1
    sdtm_frames = [f async for f in mapper.iter_sdtm_dataframes("STUDY_CACHE", "AE")]
    assert len(sdtm_frames) == 1
    env = await mapper.to_dataset_json("STUDY_CACHE")
    assert env.study_oid == "STUDY_CACHE"

    assert sdk.calls["variables"] == 1
    assert sdk.calls["forms"] == 1
    assert sdk.calls["sites"] == 1
    assert sdk.calls["intervals"] == 1
    assert sdk.calls["visits"] == 1

    # 2. Single-flight deduplication under concurrent gather on a fresh study
    sdk_sf = _InstrumentedAsyncSdk(records=[_make_record(1)], delay=0.03)
    mapper_sf = AsyncRecordMapper(sdk_sf, mask_phi=False)  # type: ignore[arg-type]
    await asyncio.gather(
        mapper_sf.dataframe("STUDY_SF"),
        mapper_sf.to_dataset_json("STUDY_SF"),
        mapper_sf.build_hierarchy("STUDY_SF"),
    )
    assert sdk_sf.calls["variables"] == 1
    assert sdk_sf.calls["forms"] == 1
    assert sdk_sf.calls["visits"] == 1
    assert sdk_sf.calls["intervals"] == 1
    assert sdk_sf.calls["sites"] == 0

    # 3. iter_sdtm_dataframes with form_whitelist skips forms, and SDTM Dataset-JSON skips variables
    sdk_sdtm = _InstrumentedAsyncSdk(records=[_make_record(1)])
    mapper_sdtm = AsyncRecordMapper(sdk_sdtm, mask_phi=False)  # type: ignore[arg-type]
    frames = [
        f async for f in mapper_sdtm.iter_sdtm_dataframes("STUDY_SDTM", "AE", form_whitelist=[10])
    ]
    assert len(frames) == 1
    assert sdk_sdtm.calls["forms"] == 0
    assert sdk_sdtm.calls["variables"] == 0

    sdtm_env = await mapper_sdtm.to_dataset_json("STUDY_SDTM", domain="AE", as_sdtm=True)
    assert sdtm_env.name == "AE"
    assert sdk_sdtm.calls["variables"] == 0
    assert sdk_sdtm.calls["sites"] == 0
    assert sdk_sdtm.calls["intervals"] == 0


@pytest.mark.asyncio
async def test_iter_sdtm_dataframes_ordered_streaming_and_unordered_fallback() -> None:
    """Ordered SDTM stream yields incrementally; unordered stream falls back to sorted groups."""
    # Ordered stream: 100 subjects x 4 records = 400 records, chunk_size=50
    ordered_records = [
        _make_record(
            s * 10 + r,
            subject_key=f"SUBJ-{s:03d}",
            record_data={"AETERM": f"AE {s}-{r}"},
        )
        for s in range(1, 101)
        for r in range(1, 5)
    ]
    sdk_ord = _InstrumentedAsyncSdk(
        records=ordered_records, stream_batch_size=50, stream_batch_delay=0.001
    )
    mapper_ord = AsyncRecordMapper(sdk_ord, chunk_size=50, mask_phi=False)  # type: ignore[arg-type]

    first_yielded_at = 0
    all_ord_frames: list[pd.DataFrame] = []
    async for df in mapper_ord.iter_sdtm_dataframes("STUDY_ORD", "AE", form_whitelist=[10]):
        if not all_ord_frames:
            first_yielded_at = sdk_ord.records_yielded
        all_ord_frames.append(df)

    assert len(all_ord_frames) >= 2
    assert first_yielded_at < len(ordered_records)
    combined_ord = mapper_ord._combine_sdtm_frames(
        all_ord_frames, domain="AE", study_key="STUDY_ORD", should_mask=False
    )
    assert len(combined_ord) == 400
    assert combined_ord["USUBJID"].is_monotonic_increasing

    # Unordered stream: subjects arrive out of order
    unordered_records = [
        _make_record(1, subject_key="SUBJ-003", record_data={"AETERM": "C1"}),
        _make_record(2, subject_key="SUBJ-001", record_data={"AETERM": "A1"}),
        _make_record(3, subject_key="SUBJ-002", record_data={"AETERM": "B1"}),
        _make_record(4, subject_key="SUBJ-001", record_data={"AETERM": "A2"}),
    ]
    sdk_unord = _InstrumentedAsyncSdk(records=unordered_records)
    mapper_unord = AsyncRecordMapper(sdk_unord, chunk_size=2, mask_phi=False)  # type: ignore[arg-type]

    unord_df = await mapper_unord.sdtm_dataframe("STUDY_UNORD", "AE", form_whitelist=[10])
    assert unord_df["USUBJID"].tolist() == [
        "SUBJ-001",
        "SUBJ-001",
        "SUBJ-002",
        "SUBJ-003",
    ]
    assert unord_df["AESEQ"].tolist() == [1, 2, 1, 1]


@pytest.mark.asyncio
async def test_event_loop_heartbeat_stays_under_20ms_across_all_async_methods() -> None:
    """10ms heartbeat coroutine experiences no stall > 20ms during all five async mapping methods."""
    records = [
        _make_record(
            i,
            subject_key=f"SUBJ-{i // 5:04d}",
            record_data={"AETERM": f"Adverse Event {i}", "AESEV": "MODERATE"},
        )
        for i in range(1, 1501)
    ]
    sdk = _InstrumentedAsyncSdk(records=records)
    mapper = AsyncRecordMapper(sdk, chunk_size=500, mask_phi=True)  # type: ignore[arg-type]

    async def _measure_max_stall(coro: Any) -> float:
        gc.collect()
        stop = False
        max_stall_ms = 0.0

        async def _heartbeat() -> None:
            nonlocal max_stall_ms
            while not stop:
                t0 = time.perf_counter()
                await asyncio.sleep(0.01)
                overshoot_ms = (time.perf_counter() - t0 - 0.01) * 1000.0
                max_stall_ms = max(max_stall_ms, overshoot_ms)

        hb = asyncio.create_task(_heartbeat())
        try:
            await coro
        finally:
            stop = True
            await hb
        return max_stall_ms

    async def _run_iter_df() -> None:
        frames = [df async for df in mapper.iter_dataframes("STUDY_HB")]
        assert sum(len(f) for f in frames) == 1500

    async def _run_df() -> None:
        df = await mapper.dataframe("STUDY_HB")
        assert len(df) == 1500

    async def _run_iter_sdtm() -> None:
        frames = [df async for df in mapper.iter_sdtm_dataframes("STUDY_HB", "AE")]
        assert sum(len(f) for f in frames) == 1500

    async def _run_hierarchy() -> None:
        tree = await mapper.build_hierarchy("STUDY_HB")
        assert len(tree) == 301

    async def _run_dataset_json() -> None:
        env = await mapper.to_dataset_json("STUDY_HB")
        assert env.records == 1500

    async def _run_dataset_json_bundle() -> None:
        bundle = await mapper.to_dataset_json_bundle("STUDY_HB")
        assert len(bundle.datasets) == 1

    for name, coro in (
        ("iter_dataframes", _run_iter_df()),
        ("dataframe", _run_df()),
        ("iter_sdtm_dataframes", _run_iter_sdtm()),
        ("build_hierarchy", _run_hierarchy()),
        ("to_dataset_json", _run_dataset_json()),
        ("to_dataset_json_bundle", _run_dataset_json_bundle()),
    ):
        stall_ms = await _measure_max_stall(coro)
        assert stall_ms < 20.0, f"{name} stalled event loop by {stall_ms:.2f}ms (>= 20ms)"


@pytest.mark.asyncio
async def test_async_record_mapper_preserves_cached_records_loader_integration() -> None:
    """AsyncRecordMapper integrates with CachedRecordsLoader without blocking the event loop."""
    records = [_make_record(1), _make_record(2, subject_key="SUBJ-0002")]
    sdk = _InstrumentedAsyncSdk(records=[])

    class _StubLoader:
        def __init__(self) -> None:
            self.synced: list[str] = []

        def sync_records(self, study_key: str) -> None:
            self.synced.append(study_key)

        def iter_cached_records(
            self,
            study_key: str,
            *,
            chunk_size: int = 1000,
            order_by_subject: bool = False,
        ) -> Any:
            return iter(records)

    loader = _StubLoader()
    mapper = AsyncRecordMapper(sdk, loader=loader, mask_phi=False)  # type: ignore[arg-type]

    df = await mapper.dataframe("STUDY_LOADER")
    assert len(df) == 2
    assert loader.synced == ["STUDY_LOADER"]
    assert sdk.calls["records"] == 0

    sdtm_df = await mapper.sdtm_dataframe("STUDY_LOADER", "AE", form_whitelist=[10])
    assert len(sdtm_df) == 2
    assert sdk.calls["records"] == 0


@pytest.mark.asyncio
async def test_async_record_mapper_non_callable_mock_compatibility() -> None:
    """NonCallableMock SDKs without configured optional lookup endpoints continue working."""
    mock_sdk = MagicMock()
    mock_sdk.get_variables = MagicMock(
        return_value=[
            Variable(form_id=10, form_key="AE", variable_name="AETERM", label="Term"),
        ]
    )
    mock_sdk.get_records = MagicMock(return_value=[_make_record(1)])
    mapper = AsyncRecordMapper(mock_sdk, mask_phi=False)

    df = await mapper.dataframe("STUDY_MOCK")
    assert len(df) == 1
    assert df["Term"].tolist() == ["Event 1"]


def test_cooperative_gil_interval_restores_switch_interval_on_nesting_and_error() -> None:
    """_cooperative_gil_interval lowers switch interval while active and always restores it."""
    import sys

    from imednet_workflows.record_mapper import (
        _ASYNC_WORKER_SWITCH_INTERVAL,
        _cooperative_gil_interval,
    )

    original = sys.getswitchinterval()
    with _cooperative_gil_interval():
        assert sys.getswitchinterval() <= _ASYNC_WORKER_SWITCH_INTERVAL
        with pytest.raises(RuntimeError, match="boom"), _cooperative_gil_interval():
            assert sys.getswitchinterval() <= _ASYNC_WORKER_SWITCH_INTERVAL
            raise RuntimeError("boom")
        assert sys.getswitchinterval() <= _ASYNC_WORKER_SWITCH_INTERVAL
    assert sys.getswitchinterval() == original
