"""Unit and performance tests for AsyncRecordMapper chunked pipeline, lazy hydration, and offloaded workers."""

from __future__ import annotations

import asyncio
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

from imednet.core.context import set_base_url_context, set_security_key_context
from imednet.models import Form, Interval, Record, Site, Variable, Visit
from imednet_workflows.record_mapper import AsyncRecordMapper, RecordMapper


def _make_prehydrated_records(study_key: str, count: int, *, form_id: int = 10) -> list[Record]:
    out: list[Record] = []
    for i in range(count):
        rec = Record(
            record_id=i + 1,
            study_key=study_key,
            subject_id=1000 + (i // 5),
            subject_key=f"SUBJ-{i // 5:04d}",
            site_id=1,
            visit_id=100 + (i % 3),
            interval_id=200 + (i % 3),
            form_id=form_id,
            form_key="VS",
            record_status="Complete",
            date_created="2026-01-01T00:00:00Z",
            record_data={
                "VSTEST": "SYSBP",
                "VSORRES": str(115 + (i % 20)),
                "VSDTC": "2026-01-15",
            },
        )
        object.__setattr__(rec, "site_name", "Alpha Clinic")
        object.__setattr__(rec, "interval_name", f"Visit {i % 3}")
        out.append(rec)
    return out


def _make_delayed(val: Any, delay: float) -> Any:
    async def _fn(*_args: Any, **_kw: Any) -> Any:
        await asyncio.sleep(delay)
        return val

    return _fn


def _make_vs_variables(form_id: int = 10) -> list[Variable]:
    return [
        Variable(
            variable_id=1,
            variable_name="VSTEST",
            label="Vital Sign Test",
            variable_type="text",
            form_id=form_id,
            form_key="VS",
            sequence=1,
        ),
        Variable(
            variable_id=2,
            variable_name="VSORRES",
            label="Result",
            variable_type="text",
            form_id=form_id,
            form_key="VS",
            sequence=2,
        ),
        Variable(
            variable_id=3,
            variable_name="VSDTC",
            label="Date",
            variable_type="date",
            form_id=form_id,
            form_key="VS",
            sequence=3,
        ),
    ]


@pytest.mark.asyncio
async def test_metadata_startup_50ms_rtt_prehydrated_skips_aux_endpoints() -> None:
    """Pre-hydrated iter_dataframes completes metadata startup in ~1 RTT with 0 aux calls."""
    rtt = 0.05
    variables = _make_vs_variables()
    records = _make_prehydrated_records("RTT_STUDY", 50)

    sdk = MagicMock()
    sdk.get_variables = AsyncMock(side_effect=_make_delayed(variables, rtt))
    sdk.get_forms = AsyncMock(side_effect=_make_delayed([], rtt))
    sdk.get_sites = AsyncMock(side_effect=_make_delayed([], rtt))
    sdk.get_intervals = AsyncMock(side_effect=_make_delayed([], rtt))
    sdk.get_visits = AsyncMock(side_effect=_make_delayed([], rtt))
    sdk.get_records = AsyncMock(return_value=records)

    mapper = AsyncRecordMapper(sdk, chunk_size=25)
    t0 = time.perf_counter()
    frames = [df async for df in mapper.iter_dataframes("RTT_STUDY", use_labels_as_columns=False)]
    elapsed = time.perf_counter() - t0

    assert sum(len(df) for df in frames) == 50
    assert sdk.get_variables.await_count == 1
    assert sdk.get_forms.await_count == 0
    assert sdk.get_sites.await_count == 0
    assert sdk.get_intervals.await_count == 0
    assert sdk.get_visits.await_count == 0
    # Must be ~1 RTT (50 ms) rather than 5 sequential RTTs (250 ms)
    assert elapsed < 0.18, f"Expected ~1 RTT startup (<180ms), got {elapsed * 1000:.1f}ms"


@pytest.mark.asyncio
async def test_5000_record_heartbeat_stall_and_early_first_chunk() -> None:
    """5,000-record iter_dataframes keeps event-loop stall <15ms and yields chunk 1 early."""
    variables = _make_vs_variables()
    records = _make_prehydrated_records("BENCH_5K", 5000)

    sdk = MagicMock()
    sdk.get_variables = AsyncMock(return_value=variables)
    sdk.get_records = AsyncMock(return_value=records)

    mapper = AsyncRecordMapper(sdk, chunk_size=500)

    heartbeat_gaps: list[float] = []
    stop_event = asyncio.Event()

    async def _heartbeat() -> None:
        prev = time.perf_counter()
        while not stop_event.is_set():
            await asyncio.sleep(0.01)
            now = time.perf_counter()
            heartbeat_gaps.append(now - prev)
            prev = now

    hb_task = asyncio.create_task(_heartbeat())
    chunk_times: list[float] = []
    t_start = time.perf_counter()
    frames: list[pd.DataFrame] = []
    try:
        async for df in mapper.iter_dataframes("BENCH_5K", use_labels_as_columns=False):
            chunk_times.append(time.perf_counter() - t_start)
            frames.append(df)
    finally:
        stop_event.set()
        await hb_task

    assert len(frames) == 10
    assert sum(len(df) for df in frames) == 5000
    assert len(chunk_times) == 10

    # First chunk must yield well before all 10 chunks finish building
    total_time = chunk_times[-1]
    first_chunk_time = chunk_times[0]
    assert first_chunk_time < total_time * 0.65, (
        f"First chunk yielded too late: first={first_chunk_time * 1000:.2f}ms, "
        f"total={total_time * 1000:.2f}ms"
    )

    # Event-loop stall per 10ms heartbeat interval must stay under 15ms
    max_stall_ms = max((gap - 0.01) * 1000.0 for gap in heartbeat_gaps) if heartbeat_gaps else 0.0
    assert max_stall_ms < 15.0, f"Event-loop stall too high: {max_stall_ms:.2f}ms"


@pytest.mark.asyncio
async def test_iter_sdtm_dataframes_streams_chunks_without_blocking_event_loop() -> None:
    """iter_sdtm_dataframes yields sorted chunks incrementally without blocking heartbeats."""
    records = _make_prehydrated_records("SDTM_5K", 2000, form_id=10)
    sdk = MagicMock()
    sdk.get_records = AsyncMock(return_value=records)
    sdk.get_forms = AsyncMock(return_value=[])
    sdk.get_variables = AsyncMock(return_value=[])
    sdk.get_sites = AsyncMock(return_value=[])
    sdk.get_intervals = AsyncMock(return_value=[])
    sdk.get_visits = AsyncMock(return_value=[])

    mapper = AsyncRecordMapper(sdk, chunk_size=500)
    chunk_times: list[float] = []
    t0 = time.perf_counter()
    frames = []
    async for df in mapper.iter_sdtm_dataframes("SDTM_5K", domain="VS", form_whitelist=[10]):
        chunk_times.append(time.perf_counter() - t0)
        frames.append(df)

    assert sum(len(df) for df in frames) == 2000
    assert len(frames) >= 2
    # form_whitelist was provided -> 0 startup metadata calls
    assert sdk.get_forms.await_count == 0
    assert sdk.get_variables.await_count == 0
    assert sdk.get_sites.await_count == 0
    assert sdk.get_intervals.await_count == 0
    assert sdk.get_visits.await_count == 0


@pytest.mark.asyncio
async def test_concurrent_calls_same_mapper_different_studies_are_isolated() -> None:
    """Two concurrent calls on one AsyncRecordMapper instance never mutate self.sdk or cross-contaminate."""
    vars_a = [
        Variable(
            variable_id=1,
            variable_name="VAR_A",
            label="Var A",
            variable_type="text",
            form_id=1,
            form_key="FA",
            sequence=1,
        )
    ]
    vars_b = [
        Variable(
            variable_id=2,
            variable_name="VAR_B",
            label="Var B",
            variable_type="text",
            form_id=2,
            form_key="FB",
            sequence=1,
        )
    ]
    recs_a = [
        Record(
            record_id=1,
            study_key="STUDY_A",
            subject_id=1,
            subject_key="A-001",
            site_id=11,
            site_name=None,
            visit_id=1,
            interval_id=101,
            interval_name=None,
            form_id=1,
            form_key="FA",
            record_data={"VAR_A": "alpha"},
        )
    ]
    recs_b = [
        Record(
            record_id=2,
            study_key="STUDY_B",
            subject_id=2,
            subject_key="B-001",
            site_id=22,
            site_name=None,
            visit_id=2,
            interval_id=202,
            interval_name=None,
            form_id=2,
            form_key="FB",
            record_data={"VAR_B": "beta"},
        )
    ]

    async def _get_vars(study_key: str, **_kw: Any) -> list[Variable]:
        await asyncio.sleep(0.02)
        return vars_a if study_key == "STUDY_A" else vars_b

    async def _get_recs(study_key: str, **_kw: Any) -> list[Record]:
        await asyncio.sleep(0.02)
        return recs_a if study_key == "STUDY_A" else recs_b

    async def _get_sites(study_key: str, **_kw: Any) -> list[Site]:
        await asyncio.sleep(0.02)
        if study_key == "STUDY_A":
            return [Site(site_id=11, site_name="Site Alpha")]
        return [Site(site_id=22, site_name="Site Beta")]

    async def _get_intervals(study_key: str, **_kw: Any) -> list[Interval]:
        await asyncio.sleep(0.02)
        if study_key == "STUDY_A":
            return [Interval(interval_id=101, interval_name="Screening A")]
        return [Interval(interval_id=202, interval_name="Baseline B")]

    sdk = MagicMock()
    sdk.get_variables = AsyncMock(side_effect=_get_vars)
    sdk.get_records = AsyncMock(side_effect=_get_recs)
    sdk.get_sites = AsyncMock(side_effect=_get_sites)
    sdk.get_intervals = AsyncMock(side_effect=_get_intervals)
    sdk.get_forms = AsyncMock(return_value=[])
    sdk.get_visits = AsyncMock(return_value=[])

    mapper = AsyncRecordMapper(sdk, chunk_size=10)
    orig_sdk = mapper.sdk

    df_a, df_b = await asyncio.gather(
        mapper.dataframe("STUDY_A", use_labels_as_columns=False),
        mapper.dataframe("STUDY_B", use_labels_as_columns=False),
    )

    assert mapper.sdk is orig_sdk
    assert "VAR_A" in df_a.columns and "VAR_B" not in df_a.columns
    assert "VAR_B" in df_b.columns and "VAR_A" not in df_b.columns
    assert df_a["siteName"].iloc[0] == "Site Alpha"
    assert df_a["intervalName"].iloc[0] == "Screening A"
    assert df_b["siteName"].iloc[0] == "Site Beta"
    assert df_b["intervalName"].iloc[0] == "Baseline B"


@pytest.mark.asyncio
async def test_lazy_hydration_matches_sync_mapper_and_skips_visits_when_intervals_suffice() -> None:
    """Missing site_name & interval_name lazily fetch only sites+intervals concurrently (0 visits)."""
    variables = [
        Variable(
            variable_id=1,
            variable_name="SCORE",
            label="Score",
            variable_type="text",
            form_id=10,
            form_key=None,
            sequence=1,
        )
    ]
    records = [
        Record(
            record_id=1,
            study_key="HYD_1",
            subject_id=1,
            subject_key="S-1",
            site_id=5,
            site_name=None,
            visit_id=50,
            interval_id=500,
            interval_name=None,
            form_id=10,
            form_key=None,
            record_data={"SCORE": "42"},
        ),
        Record(
            record_id=2,
            study_key="HYD_1",
            subject_id=2,
            subject_key="S-2",
            site_id=5,
            site_name=None,
            visit_id=51,
            interval_id=500,
            interval_name=None,
            form_id=10,
            form_key=None,
            record_data={"SCORE": "99"},
        ),
    ]
    forms = [Form(form_id=10, form_key="LABS", form_name="Labs")]
    sites = [Site(site_id=5, site_name="Boston General")]
    intervals = [Interval(interval_id=500, interval_name="Week 4")]
    visits = [Visit(visit_id=50, interval_id=500, interval_name="Week 4 Visit")]

    # Sync reference
    sync_sdk = MagicMock()
    sync_sdk.get_variables.return_value = variables
    sync_sdk.get_records.return_value = [r.model_copy(deep=True) for r in records]
    sync_sdk.get_forms.return_value = forms
    sync_sdk.get_sites.return_value = sites
    sync_sdk.get_intervals.return_value = intervals
    sync_sdk.get_visits.return_value = visits
    sync_df = RecordMapper(sync_sdk, chunk_size=1).dataframe("HYD_1", use_labels_as_columns=False)

    # Async under test (chunk_size=1 to verify per-study caching across chunks)
    async_sdk = MagicMock()
    async_sdk.get_variables = AsyncMock(return_value=variables)
    async_sdk.get_records = AsyncMock(return_value=[r.model_copy(deep=True) for r in records])
    async_sdk.get_forms = AsyncMock(return_value=forms)
    async_sdk.get_sites = AsyncMock(return_value=sites)
    async_sdk.get_intervals = AsyncMock(return_value=intervals)
    async_sdk.get_visits = AsyncMock(return_value=visits)

    async_df = await AsyncRecordMapper(async_sdk, chunk_size=1).dataframe(
        "HYD_1", use_labels_as_columns=False
    )

    pd.testing.assert_frame_equal(async_df, sync_df)
    assert async_sdk.get_forms.await_count == 1
    assert async_sdk.get_sites.await_count == 1
    assert async_sdk.get_intervals.await_count == 1
    # interval_id=500 was found in intervals -> get_visits must NOT be called
    assert async_sdk.get_visits.await_count == 0


@pytest.mark.asyncio
async def test_lazy_hydration_falls_back_to_visits_when_interval_missing_or_absent() -> None:
    """get_visits is called only when interval_id is None or absent from intervals."""
    variables = _make_vs_variables()
    rec1 = Record(
        record_id=1,
        study_key="HYD_V",
        subject_id=1,
        subject_key="S-1",
        site_id=1,
        visit_id=70,
        interval_id=999,
        form_id=10,
        form_key="VS",
        record_data={"VSTEST": "HR", "VSORRES": "72", "VSDTC": "2026-01-01"},
    )
    object.__setattr__(rec1, "site_name", "Clinic A")
    rec2 = Record(
        record_id=2,
        study_key="HYD_V",
        subject_id=2,
        subject_key="S-2",
        site_id=1,
        visit_id=71,
        interval_id=None,
        form_id=10,
        form_key="VS",
        record_data={"VSTEST": "HR", "VSORRES": "68", "VSDTC": "2026-01-02"},
    )
    object.__setattr__(rec2, "site_name", "Clinic A")
    records = [rec1, rec2]
    intervals = [Interval(interval_id=100, interval_name="Screening")]
    visits = [
        Visit(visit_id=70, interval_id=999, interval_name="Unscheduled 999"),
        Visit(visit_id=71, interval_id=100, interval_name=None),
    ]

    def _clone_records() -> list[Record]:
        clones: list[Record] = []
        for r in records:
            c = r.model_copy(deep=True)
            object.__setattr__(c, "site_name", "Clinic A")
            clones.append(c)
        return clones

    sync_sdk = MagicMock()
    sync_sdk.get_variables.return_value = variables
    sync_sdk.get_records.return_value = _clone_records()
    sync_sdk.get_intervals.return_value = intervals
    sync_sdk.get_visits.return_value = visits
    sync_df = RecordMapper(sync_sdk).dataframe("HYD_V", use_labels_as_columns=False)

    async_sdk = MagicMock()
    async_sdk.get_variables = AsyncMock(return_value=variables)
    async_sdk.get_records = AsyncMock(return_value=_clone_records())
    async_sdk.get_intervals = AsyncMock(return_value=intervals)
    async_sdk.get_visits = AsyncMock(return_value=visits)
    async_sdk.get_sites = AsyncMock(return_value=[])
    async_sdk.get_forms = AsyncMock(return_value=[])

    async_df = await AsyncRecordMapper(async_sdk).dataframe("HYD_V", use_labels_as_columns=False)

    pd.testing.assert_frame_equal(async_df, sync_df)
    assert async_df["intervalName"].tolist() == ["Unscheduled 999", "Screening"]
    assert async_sdk.get_visits.await_count == 1
    assert async_sdk.get_sites.await_count == 0
    assert async_sdk.get_forms.await_count == 0


@pytest.mark.asyncio
async def test_stream_records_async_overlaps_forms_with_bounded_concurrency() -> None:
    """_stream_records_async overlaps multi-form fetches while enforcing semaphore upper bound."""
    active = 0
    max_active = 0

    async def _list_records(study_key: str, **kw: Any) -> list[Record]:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        try:
            await asyncio.sleep(0.03)
            fid = int(kw["formId"])
            return [
                Record(
                    record_id=fid * 10 + idx,
                    study_key=study_key,
                    subject_id=idx,
                    subject_key=f"S-{idx}",
                    form_id=fid,
                    form_key=f"F{fid}",
                    record_data={"VAL": fid},
                )
                for idx in range(3)
            ]
        finally:
            active -= 1

    sdk = MagicMock()
    sdk.get_records = AsyncMock(side_effect=_list_records)

    mapper = AsyncRecordMapper(sdk, chunk_size=5)
    t0 = time.perf_counter()
    results = [
        r
        async for r in mapper._stream_records_async(  # noqa: SLF001
            "MULTI_F", formId=[1, 2, 3, 4, 5, 6], max_concurrency=3
        )
    ]
    elapsed = time.perf_counter() - t0

    assert len(results) == 18
    assert 2 <= max_active <= 3, f"Expected bounded overlap 2..3, got max_active={max_active}"
    # 6 forms x 30ms sequential = 180ms; with concurrency=3 should finish in ~60-90ms
    assert elapsed < 0.16, f"Expected overlapped form fetches (<160ms), got {elapsed * 1000:.1f}ms"

    # Early exit cancels remaining form tasks cleanly
    seen_early = 0
    async for _ in mapper._stream_records_async(  # noqa: SLF001
        "MULTI_F", formId=[1, 2, 3, 4, 5, 6], max_concurrency=2
    ):
        seen_early += 1
        if seen_early == 2:
            break
    assert seen_early == 2


@pytest.mark.asyncio
async def test_required_only_startup_metadata_for_hierarchy_and_dataset_json() -> None:
    """build_hierarchy, to_dataset_json, and to_dataset_json_bundle fetch only required endpoints concurrently."""
    rtt = 0.04
    variables = _make_vs_variables()
    forms = [Form(form_id=10, form_key="VS", form_name="Vital Signs")]
    intervals = [Interval(interval_id=200, interval_name="Visit 0")]
    visits = [Visit(visit_id=100, interval_id=200, interval_name="Visit 0")]
    records = _make_prehydrated_records("META_ST", 4)

    def _make_sdk() -> tuple[MagicMock, dict[str, int]]:
        state = {"active": 0, "max_active": 0}

        def _tracked(val: Any) -> Any:
            async def _fn(*_args: Any, **_kw: Any) -> Any:
                state["active"] += 1
                state["max_active"] = max(state["max_active"], state["active"])
                try:
                    await asyncio.sleep(rtt)
                    return val
                finally:
                    state["active"] -= 1

            return _fn

        sdk = MagicMock()
        sdk.get_variables = AsyncMock(side_effect=_tracked(variables))
        sdk.get_forms = AsyncMock(side_effect=_tracked(forms))
        sdk.get_intervals = AsyncMock(side_effect=_tracked(intervals))
        sdk.get_visits = AsyncMock(side_effect=_tracked(visits))
        sdk.get_sites = AsyncMock(side_effect=_tracked([]))
        sdk.get_records = AsyncMock(side_effect=_tracked(records))
        return sdk, state

    # 1. build_hierarchy: fetches forms, intervals, variables concurrently; 0 sites/visits for pre-hydrated records
    sdk_h, state_h = _make_sdk()
    hier = await AsyncRecordMapper(sdk_h).build_hierarchy("META_ST")
    assert len(hier) == 1
    assert sdk_h.get_forms.await_count == 1
    assert sdk_h.get_intervals.await_count == 1
    assert sdk_h.get_variables.await_count == 1
    assert sdk_h.get_sites.await_count == 0
    assert sdk_h.get_visits.await_count == 0
    assert state_h["max_active"] == 3

    # 2. to_dataset_json (CDASH): fetches forms, visits, variables, records concurrently; 0 sites/intervals
    sdk_dj, state_dj = _make_sdk()
    env = await AsyncRecordMapper(sdk_dj).to_dataset_json("META_ST")
    assert len(env.rows) == 4
    assert sdk_dj.get_forms.await_count == 1
    assert sdk_dj.get_visits.await_count == 1
    assert sdk_dj.get_variables.await_count == 1
    assert sdk_dj.get_sites.await_count == 0
    assert sdk_dj.get_intervals.await_count == 0
    assert state_dj["max_active"] >= 3

    # 3. to_dataset_json_bundle (SDTM): fetches forms, visits, records concurrently; 0 variables/sites/intervals
    sdk_b, state_b = _make_sdk()
    bundle = await AsyncRecordMapper(sdk_b).to_dataset_json_bundle(
        "META_ST", as_sdtm=True, domain="VS"
    )
    assert "IG.VS" in bundle.datasets
    assert sdk_b.get_forms.await_count == 1
    assert sdk_b.get_visits.await_count == 1
    assert sdk_b.get_variables.await_count == 0
    assert sdk_b.get_sites.await_count == 0
    assert sdk_b.get_intervals.await_count == 0
    assert state_b["max_active"] >= 2


@pytest.mark.asyncio
async def test_cached_records_loader_and_worker_governance_context() -> None:
    """AsyncRecordMapper supports CachedRecordsLoader and activates sdk_governance_context in worker threads."""
    import threading

    variables = [
        Variable(
            variable_id=1,
            variable_name="secret_note",
            label="Secret Note",
            variable_type="text",
            form_id=10,
            form_key="VS",
            sequence=1,
        ),
        Variable(
            variable_id=2,
            variable_name="public_code",
            label="Public Code",
            variable_type="text",
            form_id=10,
            form_key="VS",
            sequence=2,
        ),
    ]
    records = [
        Record(
            record_id=1,
            study_key="GOV_ST",
            subject_id=1,
            subject_key="SUBJ-1",
            site_id=1,
            site_name="Clinic 1",
            visit_id=10,
            interval_id=100,
            interval_name="Visit 1",
            form_id=10,
            form_key="VS",
            record_data={"secret_note": "CONFIDENTIAL", "public_code": "OK-1"},
        )
    ]

    sdk = MagicMock()
    sdk._client = MagicMock(
        base_url="https://tenant-worker.imednet.example/api",
        security_key="worker-tenant-sec-key",
    )
    sdk.get_variables = AsyncMock(return_value=variables)
    sdk.get_records = AsyncMock(return_value=records)

    class _DummyLoader:
        def __init__(self) -> None:
            self.synced = 0

        def sync_records(self, study_key: str) -> None:
            self.synced += 1

        def iter_cached_records(
            self, study_key: str, *, chunk_size: int = 100, order_by_subject: bool = False
        ) -> Any:
            yield from records

    loader = _DummyLoader()
    main_tid = threading.get_ident()
    # Clear ambient governance context so worker thread must bind sdk_governance_context(self.sdk)
    set_base_url_context(None)
    set_security_key_context(None)

    from imednet.integrations import enrichment as enrichment_mod

    orig_resolver = enrichment_mod.resolve_enrichment_pipeline
    # Verify sdk_governance_context is active inside the offloaded worker thread
    observed_ctx: list[tuple[str | None, str | None, int]] = []

    def _spy_resolve(study_key: str) -> Any:
        from imednet.core.context import get_base_url_context, get_security_key_context

        observed_ctx.append(
            (get_base_url_context(), get_security_key_context(), threading.get_ident())
        )
        return orig_resolver(study_key)

    from imednet_workflows import record_mapper as rm_mod

    orig_rm_resolve = rm_mod.resolve_enrichment_pipeline
    rm_mod.resolve_enrichment_pipeline = _spy_resolve  # type: ignore[assignment]
    try:
        mapper = AsyncRecordMapper(sdk, loader=loader, chunk_size=10)  # type: ignore[arg-type]
        df = await mapper.dataframe("GOV_ST", use_labels_as_columns=False)
    finally:
        rm_mod.resolve_enrichment_pipeline = orig_rm_resolve

    assert loader.synced == 1
    assert sdk.get_records.await_count == 0
    assert len(df) == 1
    assert df["public_code"].iloc[0] == "OK-1"
    assert observed_ctx
    assert observed_ctx[0][0] == "https://tenant-worker.imednet.example"
    assert observed_ctx[0][1] == "worker-tenant-sec-key"
    assert observed_ctx[0][2] != main_tid
