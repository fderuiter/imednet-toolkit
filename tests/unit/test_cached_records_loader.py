"""Unit tests for cached records loader."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from imednet.models.records import Record
from imednet.spi.utils import get_sqlite_connection
from imednet_workflows.cached_loader import CachedRecordsLoader


def _record(record_id: int, modified_at: str) -> Record:
    """Helper function to  record."""
    return Record(
        study_key="STUDY",
        form_id=10,
        form_key="FORM",
        record_id=record_id,
        subject_key=f"S{record_id}",
        date_modified=datetime.fromisoformat(modified_at),
        record_data={"value": record_id},
    )


def test_get_sqlite_connection_enables_wal_mode(tmp_path: Path) -> None:
    """Test that get cache connection enables wal mode."""
    conn = get_sqlite_connection(tmp_path / "cache" / "records.sqlite3")
    try:
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert journal_mode.lower() == "wal"
    finally:
        conn.close()


def test_cached_loader_applies_delta_sync_and_reconciliation(tmp_path: Path) -> None:
    """Test that cached loader applies delta sync and reconciliation."""
    sdk = MagicMock()
    first_batch = [
        _record(1, "2024-01-01 00:00:00+00:00"),
        _record(2, "2024-01-02 00:00:00+00:00"),
    ]
    second_batch = [_record(3, "2024-01-03 00:00:00+00:00")]

    sdk.get_records.side_effect = [
        first_batch,
        [first_batch[1], second_batch[0]],
    ]
    sdk.records.list.side_effect = [second_batch]

    loader = CachedRecordsLoader(sdk, cache_dir=tmp_path / "custom-cache")

    first_load = loader.load_records("STUDY")
    second_load = loader.load_records("STUDY")

    assert loader.db_path.parent == tmp_path / "custom-cache"
    assert [record.record_id for record in first_load] == [1, 2]
    assert [record.record_id for record in second_load] == [2, 3]

    first_delta_call = sdk.get_records.call_args_list[0]
    second_delta_call = sdk.records.list.call_args_list[0]
    assert first_delta_call.kwargs == {
        "study_key": "STUDY",
        "record_data_filter": None,
        "deleted": False,
    }
    assert second_delta_call.kwargs == {
        "study_key": "STUDY",
        "filter": "dateModified>=2024-01-02T00:00:00Z",
        "record_data_filter": None,
    }
    assert sdk.get_records.call_args_list[1].kwargs == {
        "study_key": "STUDY",
        "record_data_filter": "none",
        "deleted": False,
    }


def test_cached_loader_retries_record_fetches(tmp_path: Path) -> None:
    """Test that cached loader retries record fetches."""
    sdk = MagicMock()
    record = _record(1, "2024-01-01 00:00:00+00:00")
    sdk.get_records.side_effect = [RuntimeError("temporary"), [record]]

    loader = CachedRecordsLoader(sdk, cache_dir=tmp_path, retry_attempts=2)

    records = loader.load_records("STUDY")

    assert [item.record_id for item in records] == [1]
    assert sdk.get_records.call_count == 2


def test_iter_cached_records_yields_chunked_rows(tmp_path: Path) -> None:
    """Test that iter cached records yields chunked rows."""
    sdk = MagicMock()
    sdk.get_records.side_effect = [
        [_record(1, "2024-01-01 00:00:00+00:00"), _record(2, "2024-01-02 00:00:00+00:00")],
        [_record(1, "2024-01-01 00:00:00+00:00"), _record(2, "2024-01-02 00:00:00+00:00")],
    ]
    loader = CachedRecordsLoader(sdk, cache_dir=tmp_path)

    loader.load_records("STUDY")
    records = list(loader.iter_cached_records("STUDY", chunk_size=1))

    assert [record.record_id for record in records] == [1, 2]


def test_iter_cached_records_rejects_non_positive_chunk_size(tmp_path: Path) -> None:
    """Test that iter cached records rejects non positive chunk size."""
    loader = CachedRecordsLoader(MagicMock(), cache_dir=tmp_path)

    with pytest.raises(ValueError, match="chunk_size must be greater than zero"):
        next(loader.iter_cached_records("STUDY", chunk_size=0))


def test_sync_records_updates_cache_without_loading_rows(tmp_path: Path) -> None:
    """Test that sync records updates cache without loading rows."""
    sdk = MagicMock()
    sdk.get_records.side_effect = [
        [_record(1, "2024-01-01 00:00:00+00:00")],
        [_record(1, "2024-01-01 00:00:00+00:00")],
    ]
    loader = CachedRecordsLoader(sdk, cache_dir=tmp_path)

    loader.sync_records("STUDY")

    with get_sqlite_connection(loader.db_path) as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM record_cache WHERE study_key = ?",
            ("STUDY",),
        ).fetchone()

    assert row is not None
    assert row[0] == 1


def test_sync_records_handles_empty_delta_without_reconciliation(tmp_path: Path) -> None:
    """Test that sync records handles empty delta without reconciliation."""
    sdk = MagicMock()
    sdk.get_records.side_effect = [
        [_record(1, "2024-01-01 00:00:00+00:00")],
    ]
    sdk.records.list.side_effect = [[]]
    loader = CachedRecordsLoader(sdk, cache_dir=tmp_path)

    loader.sync_records("STUDY", reconcile=False)
    loader.sync_records("STUDY", reconcile=False)

    assert sdk.get_records.call_count == 1
    assert sdk.records.list.call_count == 1
    assert sdk.records.list.call_args_list[0].kwargs == {
        "study_key": "STUDY",
        "filter": "dateModified>=2024-01-01T00:00:00Z",
        "record_data_filter": None,
    }


def test_count_cached_records_empty_cache(tmp_path: Path) -> None:
    """Test that count_cached_records returns 0 when cache is empty."""
    sdk = MagicMock()
    loader = CachedRecordsLoader(sdk, cache_dir=tmp_path)

    assert loader.count_cached_records("STUDY") == 0


def test_count_cached_records_counts_matching_study(tmp_path: Path) -> None:
    """Test that count_cached_records returns accurate count for the requested study."""
    sdk = MagicMock()
    loader = CachedRecordsLoader(sdk, cache_dir=tmp_path)

    record_study_a = _record(1, "2024-01-01 00:00:00+00:00")
    record_study_a_2 = _record(2, "2024-01-02 00:00:00+00:00")
    record_study_b = Record(
        study_key="OTHER",
        form_id=10,
        form_key="FORM",
        record_id=1,
        subject_key="S1",
        date_modified=datetime.fromisoformat("2024-01-01 00:00:00+00:00"),
        record_data={"value": 1},
    )

    with get_sqlite_connection(loader.db_path) as conn:
        with loader.lock, conn:
            loader._upsert_records_unlocked(
                conn, [record_study_a, record_study_a_2, record_study_b]
            )

    assert loader.count_cached_records("STUDY") == 2
    assert loader.count_cached_records("OTHER") == 1
    assert loader.count_cached_records("NONEXISTENT") == 0

    with get_sqlite_connection(loader.db_path) as conn:
        assert loader.count_cached_records("STUDY", conn=conn) == 2


def test_fetch_active_records_projection_uses_lightweight_projection_without_record_data(
    tmp_path: Path,
) -> None:
    """Verify _fetch_active_records_projection requests record_data_filter="none" and filters deleted."""
    sdk = MagicMock()
    # Projected record models returned by API omit clinical question data (record_data is None)
    projected_records = [
        Record(study_key="STUDY", record_id=101, form_key="DEMOG", record_data=None),
        Record(study_key="STUDY", record_id=102, form_key="VITALS", record_data=None),
        Record(study_key="STUDY", record_id=103, form_key="VOID", deleted=True, record_data=None),
        Record(study_key="STUDY", record_id=None, form_key="EMPTY", record_data=None),
    ]
    sdk.get_records.return_value = projected_records

    loader = CachedRecordsLoader(sdk, cache_dir=tmp_path)
    fetched = loader._fetch_active_records_projection("STUDY")

    assert [record.record_id for record in fetched] == [101, 102, None]
    assert {record.record_id for record in fetched if record.record_id is not None} == {101, 102}
    sdk.get_records.assert_called_once_with(
        study_key="STUDY",
        record_data_filter="none",
        deleted=False,
    )


def test_reconcile_cache_prunes_deleted_records_with_projected_id_set(tmp_path: Path) -> None:
    """Verify reconcile_cache accurately prunes orphaned records when supplied projected IDs."""
    sdk = MagicMock()
    loader = CachedRecordsLoader(sdk, cache_dir=tmp_path)

    r1 = _record(1, "2024-01-01 00:00:00+00:00")
    r2 = _record(2, "2024-01-02 00:00:00+00:00")
    r3 = _record(3, "2024-01-03 00:00:00+00:00")

    with get_sqlite_connection(loader.db_path) as conn:
        with loader.lock, conn:
            loader._upsert_records_unlocked(conn, [r1, r2, r3])
        assert loader.count_cached_records("STUDY", conn=conn) == 3

        # Projected active IDs set indicates record 2 was deleted upstream in EDC
        projected_active_ids = {1, 3}
        loader.reconcile_cache(conn, "STUDY", projected_active_ids)

        remaining = [
            row["record_id"]
            for row in conn.execute(
                "SELECT record_id FROM record_cache WHERE study_key = ? ORDER BY record_id",
                ("STUDY",),
            ).fetchall()
        ]
        assert remaining == [1, 3]


def test_cache_sync_minimal_network_overhead_with_lightweight_projection(tmp_path: Path) -> None:
    """Verify mock network transfer overhead is reduced by >90% when omitting clinical form data."""
    import json

    sdk = MagicMock()
    # Create large clinical form payloads with multiple questions
    clinical_form_data = {f"QUESTION_{i}": f"clinical_response_value_{i}" * 5 for i in range(100)}
    full_payloads = [
        Record(
            study_key="STUDY",
            record_id=i,
            form_key="FORM",
            record_data=clinical_form_data,
        ).model_dump(mode="json", by_alias=True)
        for i in range(50)
    ]
    projected_payloads = [
        Record(
            study_key="STUDY",
            record_id=i,
            form_key="FORM",
            record_data=None,
        ).model_dump(mode="json", by_alias=True)
        for i in range(50)
    ]

    full_bytes = len(json.dumps(full_payloads).encode("utf-8"))
    projected_bytes = len(json.dumps(projected_payloads).encode("utf-8"))

    # Verify lightweight projection achieves >90% reduction in network payload volume
    payload_reduction = (full_bytes - projected_bytes) / full_bytes
    assert payload_reduction > 0.90, f"Payload reduction was only {payload_reduction:.2%}"

    # Verify loader skips redundant initial projection and uses projected records on incremental reconciliation
    sdk.get_records.side_effect = [
        [Record(**p) for p in full_payloads],  # Initial full sync (1 fetch only)
        [
            Record(**p) for p in projected_payloads
        ],  # Incremental reconciliation with record_data_filter="none"
    ]
    sdk.records.list.side_effect = [[]]

    loader = CachedRecordsLoader(sdk, cache_dir=tmp_path)
    loader.sync_records("STUDY", reconcile=True)
    assert sdk.get_records.call_count == 1
    assert loader.count_cached_records("STUDY") == 50

    loader.sync_records("STUDY", reconcile=True)
    reconcile_call = sdk.get_records.call_args_list[1]
    assert reconcile_call.kwargs["record_data_filter"] == "none"
    assert loader.count_cached_records("STUDY") == 50


def test_remote_fetches_execute_outside_file_lock(tmp_path: Path) -> None:
    """Verify that remote delta and active record ID fetches run outside the file lock."""
    from filelock import FileLock

    sdk = MagicMock()
    r1 = _record(1, "2024-01-01 00:00:00+00:00")
    r2 = _record(2, "2024-01-02 00:00:00+00:00")
    projected = [
        Record(study_key="STUDY", record_id=1, form_key="FORM", record_data=None),
        Record(study_key="STUDY", record_id=2, form_key="FORM", record_data=None),
    ]

    lock_held_during_delta = None
    external_can_acquire_during_delta = None
    lock_held_during_reconcile = None
    external_can_acquire_during_reconcile = None
    call_count = 0

    def _mock_fetch(*args, **kwargs):
        nonlocal call_count, lock_held_during_delta, external_can_acquire_during_delta
        nonlocal lock_held_during_reconcile, external_can_acquire_during_reconcile
        call_count += 1
        if call_count == 1:
            lock_held_during_delta = loader.lock.is_locked
            external_lock = FileLock(str(loader.db_path) + ".lock", timeout=0)
            try:
                with external_lock:
                    external_can_acquire_during_delta = True
            except Exception:
                external_can_acquire_during_delta = False
            return [r1]
        lock_held_during_reconcile = loader.lock.is_locked
        external_lock = FileLock(str(loader.db_path) + ".lock", timeout=0)
        try:
            with external_lock:
                external_can_acquire_during_reconcile = True
        except Exception:
            external_can_acquire_during_reconcile = False
        return projected

    sdk.get_records.side_effect = _mock_fetch
    sdk.records.list.side_effect = [[r2]]

    loader = CachedRecordsLoader(sdk, cache_dir=tmp_path)
    loader.sync_records("STUDY", reconcile=True)
    loader.sync_records("STUDY", reconcile=True)

    assert lock_held_during_delta is False
    assert external_can_acquire_during_delta is True
    assert lock_held_during_reconcile is False
    assert external_can_acquire_during_reconcile is True


def test_write_transactions_acquire_file_lock(tmp_path: Path) -> None:
    """Verify that sync_records and reconcile_cache acquire file lock during execution."""
    from unittest.mock import patch

    sdk = MagicMock()
    r1 = _record(1, "2024-01-01 00:00:00+00:00")
    projected = [Record(study_key="STUDY", record_id=1, form_key="FORM", record_data=None)]
    sdk.get_records.side_effect = [[r1], projected]
    loader = CachedRecordsLoader(sdk, cache_dir=tmp_path)

    lock_states_in_sync = []
    original_acquire = loader.lock.acquire

    def _spy_acquire(*args, **kwargs):
        res = original_acquire(*args, **kwargs)
        lock_states_in_sync.append(loader.lock.is_locked)
        return res

    with patch.object(loader.lock, "acquire", side_effect=_spy_acquire):
        loader.sync_records("STUDY", reconcile=True)

    assert lock_states_in_sync == [True]
    assert loader.lock.is_locked is False

    lock_states_in_reconcile = []

    def _spy_acquire_reconcile(*args, **kwargs):
        res = original_acquire(*args, **kwargs)
        lock_states_in_reconcile.append(loader.lock.is_locked)
        return res

    with patch.object(loader.lock, "acquire", side_effect=_spy_acquire_reconcile):
        with get_sqlite_connection(loader.db_path) as conn:
            loader.reconcile_cache(conn, "STUDY", set())  # record 1 is orphaned

    assert lock_states_in_reconcile == [True]
    assert loader.lock.is_locked is False


def test_lock_hold_duration_below_threshold(tmp_path: Path) -> None:
    """Verify that file lock hold duration is well below 50ms for typical batch sync operations."""
    import time
    from unittest.mock import patch

    sdk = MagicMock()
    records = [_record(i, f"2024-01-{(i % 28) + 1:02d} 00:00:00+00:00") for i in range(1, 101)]
    projected = [
        Record(study_key="STUDY", record_id=i, form_key="FORM", record_data=None)
        for i in range(1, 101)
    ]
    sdk.get_records.side_effect = [records, projected]
    loader = CachedRecordsLoader(sdk, cache_dir=tmp_path)

    hold_durations = []
    original_acquire = loader.lock.acquire
    original_release = loader.lock.release

    start_time = 0.0

    def _tracking_acquire(*args, **kwargs):
        nonlocal start_time
        res = original_acquire(*args, **kwargs)
        start_time = time.perf_counter()
        return res

    def _tracking_release(*args, **kwargs):
        nonlocal start_time
        duration = time.perf_counter() - start_time
        hold_durations.append(duration)
        return original_release(*args, **kwargs)

    with (
        patch.object(loader.lock, "acquire", side_effect=_tracking_acquire),
        patch.object(loader.lock, "release", side_effect=_tracking_release),
    ):
        loader.sync_records("STUDY", reconcile=True)

    assert len(hold_durations) == 1
    # 50 milliseconds = 0.05 seconds
    assert hold_durations[0] < 0.05, f"Lock held for {hold_durations[0]:.4f}s which exceeds 50ms"


def test_cached_loader_http_contract_iso_timestamp_and_lowercase_bool(tmp_path: Path) -> None:
    """Verify CachedRecordsLoader emits top-level unquoted UTC filter and deleted==false."""
    import httpx
    import respx

    from imednet.sdk import ImednetSDK

    with respx.mock:
        sdk = ImednetSDK(api_key="k", security_key="s", base_url="https://api.test")
        calls: list[dict[str, str]] = []

        def responder(request: httpx.Request) -> httpx.Response:
            calls.append(dict(request.url.params))
            if len(calls) == 1:
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "studyKey": "STUDY",
                                "recordId": 1,
                                "formId": 10,
                                "formKey": "DEMOG",
                                "subjectKey": "SUB1",
                                "dateModified": "2024-01-02T00:00:00Z",
                                "recordData": {"AGE": 42},
                            }
                        ]
                    },
                )
            if len(calls) == 2:
                return httpx.Response(
                    200,
                    json={"data": [{"studyKey": "STUDY", "recordId": 1, "formKey": "DEMOG"}]},
                )
            return httpx.Response(200, json={"data": []})

        respx.get("https://api.test/api/v1/edc/studies/STUDY/records").mock(side_effect=responder)

        loader = CachedRecordsLoader(sdk, cache_dir=tmp_path / "http-cache")
        loader.sync_records("STUDY", reconcile=True)
        loader.sync_records("STUDY", reconcile=False)

        assert len(calls) == 2
        assert calls[0]["filter"] == "deleted==false"
        assert calls[1]["filter"] == "dateModified>=2024-01-02T00:00:00Z"


def test_cached_loader_incremental_sync_with_simulation_transport(tmp_path: Path) -> None:
    """Verify CachedRecordsLoader fetches and caches modified and created records via SimulationTransport."""
    import httpx

    from imednet.sdk import ImednetSDK
    from imednet.simulation import SimulationState, SimulationTransport

    state = SimulationState()
    transport = SimulationTransport(state=state)
    recorded_get_params: list[dict[str, str]] = []
    original_handle = transport.handle_request

    def spy_handle_request(request: httpx.Request) -> httpx.Response:
        if request.method.upper() == "GET":
            recorded_get_params.append(dict(request.url.params))
        return original_handle(request)

    transport.handle_request = spy_handle_request  # type: ignore[method-assign]
    sdk = ImednetSDK(simulation_mode=True, transport=transport)
    loader = CachedRecordsLoader(sdk, cache_dir=tmp_path / "sim-cache")

    initial_records = loader.load_records("STUDY")
    assert [r.record_id for r in initial_records] == [600, 601, 602]
    assert initial_records[2].record_data["V_WEIGHT"] == 68.5

    # Modify existing record 602 and create a new record after the initial high-water mark
    sdk.records.create(
        "STUDY",
        [
            {
                "recordId": 602,
                "subjectKey": "SUB1",
                "formKey": "F_VS",
                "data": {"V_WEIGHT": 71.0},
                "dateModified": "2026-11-15T12:00:00Z",
            },
            {
                "subjectKey": "SUB1",
                "formKey": "F_VS",
                "data": {"V_WEIGHT": 72.5},
                "dateModified": "2026-11-16T08:00:00Z",
            },
        ],
    )

    recorded_get_params.clear()
    refreshed_records = loader.load_records("STUDY")

    # Delta request must send top-level timestamp filter without studyKey
    assert recorded_get_params[0]["filter"] == "dateModified>=2026-01-10T09:35:00Z"
    assert "studyKey" not in recorded_get_params[0]["filter"]
    assert recorded_get_params[1]["filter"] == "deleted==false"
    assert recorded_get_params[1]["recordDataFilter"] == "none"

    by_id = {r.record_id: r for r in refreshed_records}
    assert sorted(k for k in by_id if k is not None) == [600, 601, 602, 1001]
    assert by_id[601].record_data["V_AGE"] == 45
    assert by_id[601].record_data["V_GENDER"] == "Female"
    assert by_id[602].record_data["V_WEIGHT"] == 71.0
    assert by_id[1001].record_data == {"V_WEIGHT": 72.5}


def _null_timestamp_record(record_id: int, study_key: str = "STUDY") -> Record:
    """Create a draft Record instance whose date_modified is None."""
    return Record(
        study_key=study_key,
        form_id=10,
        form_key="DRAFT_FORM",
        record_id=record_id,
        subject_key=f"S{record_id}",
        date_modified=None,
        record_data={"draft_value": record_id},
    )


def test_date_modified_none_stored_as_sql_null_and_sync_state_tracked(tmp_path: Path) -> None:
    """Verify date_modified=None is stored as SQL NULL and study_sync_state tracks epoch/watermark."""
    from imednet_workflows.cached_loader import StudySyncStatus

    sdk = MagicMock()
    r1 = _null_timestamp_record(1)
    r2 = _record(2, "2024-02-01 00:00:00+00:00")
    projected = [
        Record(study_key="STUDY", record_id=1, form_key="DRAFT_FORM", record_data=None),
        Record(study_key="STUDY", record_id=2, form_key="FORM", record_data=None),
    ]
    sdk.get_records.side_effect = [[r1, r2], projected]

    loader = CachedRecordsLoader(sdk, cache_dir=tmp_path)
    loader.sync_records("STUDY", reconcile=True)

    with get_sqlite_connection(loader.db_path) as conn:
        rows = conn.execute(
            """
            SELECT record_id, date_modified, upserted_epoch
            FROM record_cache
            WHERE study_key = ?
            ORDER BY record_id
            """,
            ("STUDY",),
        ).fetchall()

    assert rows[0]["record_id"] == 1
    assert rows[0]["date_modified"] is None
    assert rows[0]["upserted_epoch"] == 1
    assert rows[1]["record_id"] == 2
    assert rows[1]["date_modified"] == "2024-02-01 00:00:00+00:00"
    assert rows[1]["upserted_epoch"] == 1

    state = loader.get_study_sync_state("STUDY")
    assert state.sync_epoch == 1
    assert state.high_water_mark == "2024-02-01 00:00:00+00:00"
    assert state.initial_sync_complete is True
    assert state.status == StudySyncStatus.SYNCED
    assert state.last_synced_at is not None
    assert state.error_message is None


def test_study_with_only_null_timestamps_uses_lightweight_reconcile_after_initial_load(
    tmp_path: Path,
) -> None:
    """Study with only date_modified=None runs one full load, then lightweight reconcile on later cycles."""
    sdk = MagicMock()
    r1 = _null_timestamp_record(1)
    r2 = _null_timestamp_record(2)
    r3 = _null_timestamp_record(3)

    # Cycle 2: record 1 deleted upstream, record 3 created with date_modified=None
    proj_cycle_2 = [
        Record(study_key="STUDY", record_id=2, form_key="DRAFT_FORM", record_data=None),
        Record(study_key="STUDY", record_id=3, form_key="DRAFT_FORM", record_data=None),
    ]
    proj_cycle_3 = proj_cycle_2

    sdk.get_records.side_effect = [
        [r1, r2],  # Cycle 1: initial full load (record_data_filter=None, 1 fetch only)
        proj_cycle_2,  # Cycle 2: lightweight active ID projection only (NO unfiltered full load!)
        [r3],  # Cycle 2: targeted backfill for missing record_id=[3]
        proj_cycle_3,  # Cycle 3: lightweight active ID projection only, zero missing IDs
    ]

    loader = CachedRecordsLoader(sdk, cache_dir=tmp_path)

    loader.sync_records("STUDY", reconcile=True)
    assert [r.record_id for r in loader.get_cached_records("STUDY")] == [1, 2]
    assert loader.get_study_sync_state("STUDY").high_water_mark is None

    loader.sync_records("STUDY", reconcile=True)
    assert [r.record_id for r in loader.get_cached_records("STUDY")] == [2, 3]

    loader.sync_records("STUDY", reconcile=True)
    assert [r.record_id for r in loader.get_cached_records("STUDY")] == [2, 3]

    assert sdk.get_records.call_count == 4
    assert sdk.records.list.call_count == 0
    # Unfiltered full study load happened strictly once (call 0)
    assert sdk.get_records.call_args_list[0].kwargs == {
        "study_key": "STUDY",
        "record_data_filter": None,
        "deleted": False,
    }
    assert sdk.get_records.call_args_list[1].kwargs == {
        "study_key": "STUDY",
        "record_data_filter": "none",
        "deleted": False,
    }
    assert sdk.get_records.call_args_list[2].kwargs == {
        "study_key": "STUDY",
        "record_id": 3,
        "record_data_filter": None,
    }
    assert sdk.get_records.call_args_list[3].kwargs == {
        "study_key": "STUDY",
        "record_data_filter": "none",
        "deleted": False,
    }


def test_timestamped_study_backfills_new_null_timestamp_record_during_reconciliation(
    tmp_path: Path,
) -> None:
    """Timestamped study ingests newly created date_modified=None records found during reconciliation."""
    sdk = MagicMock()
    r1 = _record(1, "2024-01-01 00:00:00+00:00")
    r2 = _record(2, "2024-01-02 00:00:00+00:00")
    r3_draft = _null_timestamp_record(3)
    r4_stamped = _record(4, "2024-01-05 00:00:00+00:00")

    sdk.get_records.side_effect = [
        [r1, r2],  # Cycle 1 full load (1 fetch only)
        [
            Record(study_key="STUDY", record_id=1, form_key="FORM", record_data=None),
            Record(study_key="STUDY", record_id=2, form_key="FORM", record_data=None),
            Record(study_key="STUDY", record_id=3, form_key="DRAFT_FORM", record_data=None),
            Record(study_key="STUDY", record_id=4, form_key="FORM", record_data=None),
        ],  # Cycle 2 active IDs include untimestamped record 3
        [r3_draft],  # Cycle 2 backfill for missing record 3
    ]
    # Delta query with dateModified >= 2024-01-02 returns only timestamped r4_stamped, omitting r3_draft
    sdk.records.list.side_effect = [[r4_stamped]]

    loader = CachedRecordsLoader(sdk, cache_dir=tmp_path)
    loader.sync_records("STUDY", reconcile=True)
    loader.sync_records("STUDY", reconcile=True)

    cached = {r.record_id: r for r in loader.get_cached_records("STUDY")}
    assert sorted(k for k in cached if k is not None) == [1, 2, 3, 4]
    assert cached[3].record_data == {"draft_value": 3}
    assert cached[3].date_modified is None

    state = loader.get_study_sync_state("STUDY")
    assert state.high_water_mark == "2024-01-05 00:00:00+00:00"
    assert state.sync_epoch == 3


def test_sync_records_preserves_high_water_mark_when_any_step_fails(tmp_path: Path) -> None:
    """Watermark remains at previous value when delta, active-ID, backfill, or reconcile fails."""
    from imednet_workflows.cached_loader import StudySyncStatus

    sdk = MagicMock()
    r1 = _record(1, "2024-01-02 00:00:00+00:00")
    r2_newer = _record(2, "2024-01-10 00:00:00+00:00")

    sdk.get_records.side_effect = [
        [r1],
        [Record(study_key="STUDY", record_id=1, form_key="FORM", record_data=None)],
    ]
    loader = CachedRecordsLoader(sdk, cache_dir=tmp_path, retry_attempts=1)
    loader.sync_records("STUDY", reconcile=True)
    assert loader.get_study_sync_state("STUDY").high_water_mark == "2024-01-02 00:00:00+00:00"

    # 1. Delta fetch failure preserves high_water_mark
    sdk.records.list.side_effect = RuntimeError("delta network error")
    with pytest.raises(RuntimeError, match="delta network error"):
        loader.sync_records("STUDY", reconcile=True)
    state = loader.get_study_sync_state("STUDY")
    assert state.high_water_mark == "2024-01-02 00:00:00+00:00"
    assert state.status == StudySyncStatus.FAILED
    assert state.error_message == "delta network error"

    # 2. Backfill failure after delta upsert of newer r2_newer still preserves previous high_water_mark
    sdk.records.list.side_effect = [[r2_newer]]
    sdk.get_records.side_effect = [
        [
            Record(study_key="STUDY", record_id=1, form_key="FORM", record_data=None),
            Record(study_key="STUDY", record_id=2, form_key="FORM", record_data=None),
            Record(study_key="STUDY", record_id=3, form_key="DRAFT_FORM", record_data=None),
        ],
        RuntimeError("backfill timeout"),
    ]
    with pytest.raises(RuntimeError, match="backfill timeout"):
        loader.sync_records("STUDY", reconcile=True)
    state = loader.get_study_sync_state("STUDY")
    assert state.high_water_mark == "2024-01-02 00:00:00+00:00"
    assert state.status == StudySyncStatus.FAILED
    assert state.error_message == "backfill timeout"

    # 3. Reconciliation failure preserves previous high_water_mark
    sdk.records.list.side_effect = [[r2_newer]]
    sdk.get_records.side_effect = [
        [
            Record(study_key="STUDY", record_id=1, form_key="FORM", record_data=None),
            Record(study_key="STUDY", record_id=2, form_key="FORM", record_data=None),
        ]
    ]
    from unittest.mock import patch

    with (
        patch.object(loader, "reconcile_cache", side_effect=RuntimeError("disk full")),
        pytest.raises(RuntimeError, match="disk full"),
    ):
        loader.sync_records("STUDY", reconcile=True)
    state = loader.get_study_sync_state("STUDY")
    assert state.high_water_mark == "2024-01-02 00:00:00+00:00"
    assert state.status == StudySyncStatus.FAILED
    assert state.error_message == "disk full"


def test_initialise_cache_migrates_legacy_sqlite_schema_in_place(tmp_path: Path) -> None:
    """Legacy records_cache.sqlite3 is migrated in place without deleting cached Study data."""
    import json

    from imednet_workflows.cached_loader import StudySyncStatus

    db_path = tmp_path / "records_cache.sqlite3"
    r1 = _record(1, "2024-03-01 00:00:00+00:00")
    r2_null = _null_timestamp_record(2)
    r3_null_only_study = _null_timestamp_record(10, study_key="NULL_STUDY")

    # Build a legacy SQLite database matching the pre-epoch NOT NULL schema
    conn = get_sqlite_connection(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE record_cache (
                study_key TEXT NOT NULL,
                record_id INTEGER NOT NULL,
                form_key TEXT NOT NULL,
                date_modified TEXT NOT NULL,
                payload TEXT NOT NULL,
                PRIMARY KEY (study_key, record_id)
            )
            """
        )
        conn.executemany(
            "INSERT INTO record_cache (study_key, record_id, form_key, date_modified, payload) VALUES (?, ?, ?, ?, ?)",
            [
                (
                    "STUDY",
                    1,
                    "FORM",
                    "2024-03-01 00:00:00+00:00",
                    json.dumps(r1.model_dump(mode="json", by_alias=True), sort_keys=True),
                ),
                (
                    "STUDY",
                    2,
                    "DRAFT_FORM",
                    "",  # Legacy coerced empty string for date_modified=None
                    json.dumps(r2_null.model_dump(mode="json", by_alias=True), sort_keys=True),
                ),
                (
                    "NULL_STUDY",
                    10,
                    "DRAFT_FORM",
                    "",
                    json.dumps(
                        r3_null_only_study.model_dump(mode="json", by_alias=True), sort_keys=True
                    ),
                ),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    sdk = MagicMock()
    loader = CachedRecordsLoader(sdk, cache_dir=tmp_path)

    cached_study = loader.get_cached_records("STUDY")
    assert [r.record_id for r in cached_study] == [1, 2]
    assert [r.record_id for r in loader.get_cached_records("NULL_STUDY")] == [10]

    with get_sqlite_connection(db_path) as migrated_conn:
        row_2 = migrated_conn.execute(
            "SELECT date_modified, upserted_epoch FROM record_cache WHERE study_key = ? AND record_id = 2",
            ("STUDY",),
        ).fetchone()
        assert row_2["date_modified"] is None
        assert row_2["upserted_epoch"] == 1

    study_state = loader.get_study_sync_state("STUDY")
    assert study_state.sync_epoch == 1
    assert study_state.high_water_mark == "2024-03-01 00:00:00+00:00"
    assert study_state.initial_sync_complete is True
    assert study_state.status == StudySyncStatus.SYNCED

    null_study_state = loader.get_study_sync_state("NULL_STUDY")
    assert null_study_state.sync_epoch == 1
    assert null_study_state.high_water_mark is None
    assert null_study_state.initial_sync_complete is True
    assert null_study_state.status == StudySyncStatus.SYNCED


def test_reconcile_cache_epoch_fencing_retains_newer_upserts(tmp_path: Path) -> None:
    """reconcile_cache prunes orphans up to max_epoch while retaining newer concurrent upserts."""
    sdk = MagicMock()
    loader = CachedRecordsLoader(sdk, cache_dir=tmp_path)

    r1 = _record(1, "2024-01-01 00:00:00+00:00")
    r2_deleted = _record(2, "2024-01-02 00:00:00+00:00")
    r3_concurrent_insert = _record(3, "2024-01-03 00:00:00+00:00")

    with get_sqlite_connection(loader.db_path) as conn:
        # Epoch 1: r1 and r2_deleted are cached
        with loader.lock, conn:
            loader._upsert_records_unlocked(conn, [r1, r2_deleted])
        pre_reconcile_epoch = loader.get_study_sync_state("STUDY", conn=conn).sync_epoch
        assert pre_reconcile_epoch == 1

        # Simulate a stale upstream active-ID snapshot {1} captured at epoch 1,
        # while a concurrent sync cycle upserts r3_concurrent_insert at epoch 2.
        with loader.lock, conn:
            loader._upsert_records_unlocked(conn, [r3_concurrent_insert])
        assert loader.get_study_sync_state("STUDY", conn=conn).sync_epoch == 2

        loader.reconcile_cache(conn, "STUDY", {1}, max_epoch=pre_reconcile_epoch)

    remaining_ids = [r.record_id for r in loader.get_cached_records("STUDY")]
    assert remaining_ids == [1, 3]


def test_iter_cached_records_order_by_subject_groups_subjects_cleanly(tmp_path: Path) -> None:
    """Verify order_by_subject=True groups cached records by USUBJID/subjectKey then record_id."""
    sdk = MagicMock()
    loader = CachedRecordsLoader(sdk, cache_dir=tmp_path / "subj-order-cache")

    interleaved = [
        Record(
            study_key="STUDY",
            record_id=10,
            form_id=20,
            form_key="AE",
            subject_key="SUBJ-02",
            record_data={"aeTerm": "Later subject first id"},
        ),
        Record(
            study_key="STUDY",
            record_id=20,
            form_id=20,
            form_key="AE",
            subject_key="SUBJ-01",
            record_data={"aeTerm": "Subj 1 first"},
        ),
        Record(
            study_key="STUDY",
            record_id=30,
            form_id=20,
            form_key="AE",
            subject_key="SUBJ-02",
            record_data={"aeTerm": "Later subject second id"},
        ),
        Record(
            study_key="STUDY",
            record_id=40,
            form_id=20,
            form_key="AE",
            subject_key="SUBJ-99",
            record_data={"USUBJID": "SUBJ-00", "aeTerm": "Explicit USUBJID override"},
        ),
        Record(
            study_key="STUDY",
            record_id=50,
            form_id=20,
            form_key="AE",
            subject_key="SUBJ-01",
            record_data={"aeTerm": "Subj 1 second"},
        ),
    ]
    with get_sqlite_connection(loader.db_path) as conn:
        with loader.lock, conn:
            loader._upsert_records_unlocked(conn, interleaved)

    default_order = list(loader.iter_cached_records("STUDY", chunk_size=2))
    assert [r.record_id for r in default_order] == [10, 20, 30, 40, 50]

    subject_grouped = list(loader.iter_cached_records("STUDY", chunk_size=2, order_by_subject=True))
    assert [r.record_id for r in subject_grouped] == [40, 20, 50, 10, 30]


def test_cached_loader_sqlite_connection_delegates_to_core_lock_under_concurrency(
    tmp_path: Path,
) -> None:
    """Concurrent threads opening a fresh SQLite cache serialize WAL pragma setup cleanly."""
    import threading
    from unittest.mock import patch

    import imednet_workflows.cached_loader as cl_mod
    from imednet.spi.utils import get_db_init_lock
    from imednet.spi.utils import get_sqlite_connection as spi_get_sqlite_connection

    with patch.object(
        cl_mod,
        "_spi_get_sqlite_connection",
        wraps=spi_get_sqlite_connection,
    ) as spy_spi_conn:
        probe_conn = cl_mod.get_sqlite_connection(tmp_path / "probe.sqlite3")
        probe_conn.close()
        spy_spi_conn.assert_called_once()

    db_file = tmp_path / "concurrent" / "records_cache.sqlite3"
    rel_alias = tmp_path / "concurrent" / "." / "records_cache.sqlite3"
    assert get_db_init_lock(db_file) is get_db_init_lock(rel_alias)

    n_threads = 12
    barrier = threading.Barrier(n_threads)
    errors: list[Exception] = []
    modes: list[str] = []
    modes_lock = threading.Lock()

    def _open_concurrently(idx: int) -> None:
        sdk = MagicMock()
        barrier.wait()
        try:
            if idx % 2 == 0:
                loader = CachedRecordsLoader(
                    sdk,
                    cache_dir=db_file.parent,
                    database_name=db_file.name,
                )
                conn = cl_mod.get_sqlite_connection(loader.db_path)
            else:
                conn = cl_mod.get_sqlite_connection(db_file)
            try:
                mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
                with modes_lock:
                    modes.append(mode)
            finally:
                conn.close()
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=_open_concurrently, args=(i,)) for i in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert errors == []
    assert modes == ["wal"] * n_threads


def test_zero_delta_sync_preflight_skips_full_study_projection_sweep(tmp_path: Path) -> None:
    """Zero-delta reconcile cycle with matching upstream count skips full-Study page sweeps."""
    import httpx
    import respx

    from imednet import ImednetSDK
    from imednet.constants import DEFAULT_BASE_URL

    records_url = f"{DEFAULT_BASE_URL}/api/v1/edc/studies/STUDY/records"
    initial_payload = [
        _record(1, "2024-01-01 00:00:00+00:00").model_dump(mode="json", by_alias=True),
        _record(2, "2024-01-02 00:00:00+00:00").model_dump(mode="json", by_alias=True),
        _record(3, "2024-01-03 00:00:00+00:00").model_dump(mode="json", by_alias=True),
    ]
    observed_queries: list[dict[str, str]] = []

    def _records_handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        observed_queries.append(params)
        filt = params.get("filter", "")
        rdf = params.get("recordDataFilter")
        size = int(params.get("size", "100"))

        if "dateModified>=" in filt:
            return httpx.Response(
                200,
                json={
                    "data": [],
                    "pagination": {
                        "currentPage": 0,
                        "size": size,
                        "totalPages": 0,
                        "totalElements": 0,
                    },
                },
            )
        if rdf == "none" and size == 1:
            # Simulate a multi-page Study (e.g. 3 elements across 3 pages at size=1)
            return httpx.Response(
                200,
                json={
                    "data": [{"studyKey": "STUDY", "recordId": 1, "formKey": "FORM"}],
                    "pagination": {
                        "currentPage": 0,
                        "size": 1,
                        "totalPages": 3,
                        "totalElements": 3,
                    },
                },
            )
        if rdf == "none":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"studyKey": "STUDY", "recordId": r["recordId"], "formKey": "FORM"}
                        for r in initial_payload
                    ],
                    "pagination": {
                        "currentPage": 0,
                        "size": size,
                        "totalPages": 1,
                        "totalElements": 3,
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "data": initial_payload,
                "pagination": {
                    "currentPage": 0,
                    "size": size,
                    "totalPages": 1,
                    "totalElements": 3,
                },
            },
        )

    with respx.mock(assert_all_called=True) as router:
        router.get(records_url).mock(side_effect=_records_handler)
        sdk = ImednetSDK(
            api_key="preflight-key",  # pragma: allowlist secret
            security_key="preflight-sec",  # pragma: allowlist secret
        )
        loader = CachedRecordsLoader(sdk, cache_dir=tmp_path)

        # Cycle 1: Initial full sync + active projection
        loader.sync_records("STUDY", reconcile=True)
        observed_queries.clear()

        # Cycle 2: Zero delta + matching active count (3) and 0 local untimestamped drafts
        loader.sync_records("STUDY", reconcile=True)

    assert len(observed_queries) == 2
    assert "dateModified>=" in observed_queries[0].get("filter", "")
    assert observed_queries[1] == {
        "page": "0",
        "size": "1",
        "filter": "deleted==false",
        "recordDataFilter": "none",
    }
    assert [r.record_id for r in loader.get_cached_records("STUDY")] == [1, 2, 3]


def test_zero_delta_sync_preflight_detects_count_drop_and_prunes_deleted_records(
    tmp_path: Path,
) -> None:
    """Upstream active count drop on a zero-delta cycle runs full reconciliation and prunes orphans."""
    import httpx
    import respx

    from imednet import ImednetSDK
    from imednet.constants import DEFAULT_BASE_URL

    records_url = f"{DEFAULT_BASE_URL}/api/v1/edc/studies/STUDY/records"
    active_records: dict[int, dict[str, object]] = {
        1: _record(1, "2024-01-01 00:00:00+00:00").model_dump(mode="json", by_alias=True),
        2: _record(2, "2024-01-02 00:00:00+00:00").model_dump(mode="json", by_alias=True),
    }
    observed_queries: list[dict[str, str]] = []

    def _records_handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        observed_queries.append(params)
        filt = params.get("filter", "")
        rdf = params.get("recordDataFilter")
        size = int(params.get("size", "100"))
        items = [active_records[k] for k in sorted(active_records)]

        if "dateModified>=" in filt:
            return httpx.Response(
                200,
                json={
                    "data": [],
                    "pagination": {
                        "currentPage": 0,
                        "size": size,
                        "totalPages": 0,
                        "totalElements": 0,
                    },
                },
            )
        if rdf == "none" and size == 1:
            return httpx.Response(
                200,
                json={
                    "data": (
                        [{"studyKey": "STUDY", "recordId": items[0]["recordId"], "formKey": "FORM"}]
                        if items
                        else []
                    ),
                    "pagination": {
                        "currentPage": 0,
                        "size": 1,
                        "totalPages": len(items),
                        "totalElements": len(items),
                    },
                },
            )
        if rdf == "none":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"studyKey": "STUDY", "recordId": r["recordId"], "formKey": "FORM"}
                        for r in items
                    ],
                    "pagination": {
                        "currentPage": 0,
                        "size": size,
                        "totalPages": 1 if items else 0,
                        "totalElements": len(items),
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "data": items,
                "pagination": {
                    "currentPage": 0,
                    "size": size,
                    "totalPages": 1 if items else 0,
                    "totalElements": len(items),
                },
            },
        )

    with respx.mock(assert_all_called=True) as router:
        router.get(records_url).mock(side_effect=_records_handler)
        sdk = ImednetSDK(
            api_key="prune-key",  # pragma: allowlist secret
            security_key="prune-sec",  # pragma: allowlist secret
        )
        loader = CachedRecordsLoader(sdk, cache_dir=tmp_path)

        loader.sync_records("STUDY", reconcile=True)
        assert [r.record_id for r in loader.get_cached_records("STUDY")] == [1, 2]

        # Delete record 2 upstream; preflight sees totalElements=1 != 2 -> triggers full scan & prune
        del active_records[2]
        observed_queries.clear()
        loader.sync_records("STUDY", reconcile=True)
        assert [r.record_id for r in loader.get_cached_records("STUDY")] == [1]
        assert any(
            q.get("recordDataFilter") == "none" and q.get("size") != "1" for q in observed_queries
        )

        # Delete remaining record 1 upstream; preflight sees totalElements=0 -> prunes directly without full scan
        del active_records[1]
        observed_queries.clear()
        loader.sync_records("STUDY", reconcile=True)
        assert loader.get_cached_records("STUDY") == []
        assert len(observed_queries) == 2


def test_sync_preflight_runs_full_scan_on_count_increase_or_local_untimestamped_drafts(
    tmp_path: Path,
) -> None:
    """Count increases and local date_modified=None drafts trigger full projection sweeps."""
    import httpx
    import respx

    from imednet import ImednetSDK
    from imednet.constants import DEFAULT_BASE_URL

    records_url = f"{DEFAULT_BASE_URL}/api/v1/edc/studies/STUDY/records"
    active_records: dict[int, dict[str, object]] = {
        1: _record(1, "2024-01-01 00:00:00+00:00").model_dump(mode="json", by_alias=True),
    }

    def _records_handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        filt = params.get("filter", "")
        rdf = params.get("recordDataFilter")
        size = int(params.get("size", "100"))
        items = [active_records[k] for k in sorted(active_records)]

        if "dateModified>=" in filt:
            return httpx.Response(
                200,
                json={
                    "data": [],
                    "pagination": {
                        "currentPage": 0,
                        "size": size,
                        "totalPages": 0,
                        "totalElements": 0,
                    },
                },
            )
        if "recordId==" in filt or "recordId=in=" in filt:
            wanted = {
                int(tok)
                for tok in filt.replace("recordId==", "")
                .replace("recordId=in=(", "")
                .replace(")", "")
                .replace(" or ", ",")
                .split(",")
                if tok.strip().isdigit()
            }
            matched = [r for r in items if int(r["recordId"]) in wanted]  # type: ignore[arg-type]
            return httpx.Response(
                200,
                json={
                    "data": matched,
                    "pagination": {
                        "currentPage": 0,
                        "size": size,
                        "totalPages": 1,
                        "totalElements": len(matched),
                    },
                },
            )
        if rdf == "none" and size == 1:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"studyKey": "STUDY", "recordId": items[0]["recordId"], "formKey": "FORM"}
                    ],
                    "pagination": {
                        "currentPage": 0,
                        "size": 1,
                        "totalPages": len(items),
                        "totalElements": len(items),
                    },
                },
            )
        if rdf == "none":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "studyKey": "STUDY",
                            "recordId": r["recordId"],
                            "formKey": r["formKey"],
                        }
                        for r in items
                    ],
                    "pagination": {
                        "currentPage": 0,
                        "size": size,
                        "totalPages": 1,
                        "totalElements": len(items),
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "data": items,
                "pagination": {
                    "currentPage": 0,
                    "size": size,
                    "totalPages": 1,
                    "totalElements": len(items),
                },
            },
        )

    with respx.mock(assert_all_called=True) as router:
        router.get(records_url).mock(side_effect=_records_handler)
        sdk = ImednetSDK(
            api_key="draft-key",  # pragma: allowlist secret
            security_key="draft-sec",  # pragma: allowlist secret
        )
        loader = CachedRecordsLoader(sdk, cache_dir=tmp_path)

        # Cycle 1: Initial load of timestamped record 1
        loader.sync_records("STUDY", reconcile=True)
        assert [r.record_id for r in loader.get_cached_records("STUDY")] == [1]

        # Cycle 2: Untimestamped draft record 2 added upstream -> preflight count increases (2 != 1)
        active_records[2] = _null_timestamp_record(2).model_dump(mode="json", by_alias=True)
        loader.sync_records("STUDY", reconcile=True)
        assert [r.record_id for r in loader.get_cached_records("STUDY")] == [1, 2]

        # Cycle 3: Draft 2 replaced by draft 3 (upstream count stays 2, but local cache has untimestamped draft)
        del active_records[2]
        active_records[3] = _null_timestamp_record(3).model_dump(mode="json", by_alias=True)
        loader.sync_records("STUDY", reconcile=True)
        assert [r.record_id for r in loader.get_cached_records("STUDY")] == [1, 3]


def test_get_sqlite_connection_skips_redundant_wal_pragma_after_header_persists(
    tmp_path: Path,
) -> None:
    """Subsequent connections skip PRAGMA journal_mode=WAL while recreated DBs re-enable WAL."""
    import sqlite3
    from unittest.mock import patch

    db_file = tmp_path / "wal_fastpath" / "records.sqlite3"
    first_conn = get_sqlite_connection(db_file)
    try:
        first_conn.execute("CREATE TABLE probe (id INTEGER PRIMARY KEY)")
        first_conn.commit()
    finally:
        first_conn.close()

    real_connect = sqlite3.connect
    executed_statements: list[str] = []

    def _traced_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        conn = real_connect(*args, **kwargs)  # type: ignore[arg-type]
        conn.set_trace_callback(executed_statements.append)
        return conn

    with patch("imednet.utils.db.sqlite3.connect", side_effect=_traced_connect):
        second_conn = get_sqlite_connection(db_file)
        try:
            mode = str(second_conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            assert mode == "wal"
        finally:
            second_conn.close()

    assert not any("journal_mode=wal" in stmt.lower() for stmt in executed_statements)

    # Unlinking and recreating the DB file must re-run PRAGMA journal_mode=WAL
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{db_file}{suffix}")
        if candidate.exists():
            candidate.unlink()

    recreated_statements: list[str] = []

    def _traced_recreated(*args: object, **kwargs: object) -> sqlite3.Connection:
        conn = real_connect(*args, **kwargs)  # type: ignore[arg-type]
        conn.set_trace_callback(recreated_statements.append)
        return conn

    with patch("imednet.utils.db.sqlite3.connect", side_effect=_traced_recreated):
        third_conn = get_sqlite_connection(db_file)
        try:
            mode = str(third_conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            assert mode == "wal"
        finally:
            third_conn.close()

    assert any("journal_mode=wal" in stmt.lower() for stmt in recreated_statements)


def test_cached_records_loader_wal_anchor_close_and_gc_emit_no_resource_warnings(
    tmp_path: Path,
) -> None:
    """CachedRecordsLoader closes its WAL anchor cleanly on close(), context exit, and cross-thread GC."""
    import gc
    import threading
    import warnings

    sdk = MagicMock()
    sdk.get_records.return_value = [_record(1, "2024-01-01 00:00:00+00:00")]

    # Drain any uncollected objects left by earlier tests under Python 3.13 incremental GC.
    gc.collect()

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)

        with CachedRecordsLoader(sdk, cache_dir=tmp_path / "ctx") as ctx_loader:
            ctx_loader.sync_records("STUDY", reconcile=False)
        ctx_loader.close()  # Idempotent second close

        ephemeral_loader: CachedRecordsLoader | None = CachedRecordsLoader(
            sdk, cache_dir=tmp_path / "gc"
        )
        assert ephemeral_loader is not None
        ephemeral_loader.sync_records("STUDY", reconcile=False)
        # Simulate external DB replacement while loader is alive
        for suffix in ("", "-wal", "-shm"):
            p = Path(f"{ephemeral_loader.db_path}{suffix}")
            if p.exists():
                p.unlink()
        ephemeral_loader._initialise_cache()
        ephemeral_loader.sync_records("STUDY", reconcile=False)
        assert [r.record_id for r in ephemeral_loader.get_cached_records("STUDY")] == [1]

        ephemeral_loader = None

        # Verify loaders created on worker threads close cleanly when closed or GC'd on main thread.
        cross_thread_holder: list[CachedRecordsLoader] = []

        def _worker_create() -> None:
            worker_sdk = MagicMock()
            worker_sdk.get_records.return_value = [_record(1, "2024-01-01 00:00:00+00:00")]
            closed_cross_thread = CachedRecordsLoader(
                worker_sdk, cache_dir=tmp_path / "worker-close"
            )
            closed_cross_thread.sync_records("STUDY", reconcile=False)
            cross_thread_holder.append(closed_cross_thread)

            gc_cross_thread = CachedRecordsLoader(worker_sdk, cache_dir=tmp_path / "worker-gc")
            gc_cross_thread.sync_records("STUDY", reconcile=False)
            # Create an explicit reference cycle so teardown is deferred to main-thread gc.collect()
            worker_sdk._cycle_ref = gc_cross_thread

        worker = threading.Thread(target=_worker_create)
        worker.start()
        worker.join(timeout=10)
        assert not worker.is_alive()

        cross_thread_holder.pop().close()
        gc.collect()

    resource_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
    assert resource_warnings == []


def test_cached_records_loader_isolates_simulation_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify simulation SDKs route CachedRecordsLoader to ~/.imednet/simulation/."""
    import os
    import stat

    from imednet.sdk import ImednetSDK

    sim_home = tmp_path / "sim_cache_home"
    monkeypatch.setenv("HOME", str(sim_home))
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: sim_home))
    monkeypatch.delenv("IMEDNET_SIMULATION_MODE", raising=False)

    sim_sdk = ImednetSDK(simulation_mode=True)
    with CachedRecordsLoader(sim_sdk) as loader:
        expected_dir = sim_home / ".imednet" / "simulation"
        assert loader.db_path == expected_dir / "records_cache.sqlite3"
        assert loader._base_url == "simulation"
        assert loader.db_path.exists()
        assert not (sim_home / ".imednet" / "cache").exists()
        if os.name == "posix":
            assert stat.S_IMODE(expected_dir.stat().st_mode) == 0o700


def test_materialized_columns_and_composite_indexes_query_plans(tmp_path: Path) -> None:
    """Verify materialized columns, covering metadata index, and temp-B-tree-free subject sort."""
    from imednet.models.records import RecordStatus

    sdk = MagicMock()
    loader = CachedRecordsLoader(sdk, cache_dir=tmp_path / "materialized-cache")

    records = [
        Record(
            study_key="STUDY",
            record_id=10,
            form_id=1,
            form_key="AE",
            subject_key="SUBJ-03",
            record_status=RecordStatus.COMPLETE,
            date_modified="2025-05-01T10:00:00Z",
            last_updated="2025-05-01T11:00:00Z",
            record_data={"USUBJID": "SUBJ-01", "usubjid": "SUBJ-IGNORED"},
        ),
        Record(
            study_key="STUDY",
            record_id=20,
            form_id=1,
            form_key="AE",
            subject_key="SUBJ-04",
            record_status="Custom Status ",
            date_modified="2025-05-02T10:00:00Z",
            last_updated="2025-05-02T11:00:00Z",
            record_data={"USUBJID": "   ", "usubjid": " SUBJ-02 "},
        ),
        Record(
            study_key="STUDY",
            record_id=30,
            form_id=1,
            form_key="AE",
            subject_key=" SUBJ-01 ",
            record_status=None,
            date_modified=None,
            last_updated=None,
            record_data={},
        ),
        Record(
            study_key="STUDY",
            record_id=40,
            form_id=1,
            form_key="AE",
            subject_key=None,
            record_status=RecordStatus.PARTIAL,
            date_modified="2025-05-03T10:00:00Z",
            last_updated="",
            record_data=None,
        ),
    ]

    with get_sqlite_connection(loader.db_path) as conn:
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(record_cache)").fetchall()}
        assert {"record_status", "last_updated", "subject_sort_key"}.issubset(cols)

        indexes = {
            row["name"] for row in conn.execute("PRAGMA index_list(record_cache)").fetchall()
        }
        assert "idx_record_cache_origin_study_metadata" in indexes
        assert "idx_record_cache_origin_study_subject" in indexes

        with loader.lock, conn:
            loader._upsert_records_unlocked(conn, records)

        stored = {
            row["record_id"]: (
                row["record_status"],
                row["last_updated"],
                row["subject_sort_key"],
            )
            for row in conn.execute(
                """
                SELECT record_id, record_status, last_updated, subject_sort_key
                FROM record_cache
                WHERE base_url = ? AND study_key = ?
                """,
                (loader.base_url, "STUDY"),
            ).fetchall()
        }
        assert stored == {
            10: ("Complete", "2025-05-01T11:00:00Z", "SUBJ-01"),
            20: ("Custom Status", "2025-05-02T11:00:00Z", "SUBJ-02"),
            30: ("", None, "SUBJ-01"),
            40: ("Partial", None, ""),
        }

        # Verify conflict update refreshes all three materialized columns
        updated_r10 = Record(
            study_key="STUDY",
            record_id=10,
            form_id=1,
            form_key="AE",
            subject_key="SUBJ-99",
            record_status=RecordStatus.LOCKED,
            date_modified="2025-05-04T10:00:00Z",
            last_updated="2025-05-04T12:00:00Z",
            record_data={"USUBJID": "SUBJ-00"},
        )
        with loader.lock, conn:
            loader._upsert_records_unlocked(conn, [updated_r10])

        meta = loader._get_local_record_metadata(conn, "STUDY")
        assert meta[10].record_status == "Locked"
        assert meta[10].last_updated == "2025-05-04T12:00:00Z"
        assert meta[20].record_status == "Custom Status"
        assert meta[20].last_updated == "2025-05-02T11:00:00Z"
        assert meta[30].record_status == ""
        assert meta[30].last_updated is None

        # Verify EXPLAIN QUERY PLAN uses covering index for metadata query
        meta_plan = [
            str(row["detail"])
            for row in conn.execute(
                """
                EXPLAIN QUERY PLAN
                SELECT record_id, date_modified, form_key, record_status, last_updated
                FROM record_cache
                WHERE base_url = ? AND study_key = ?
                """,
                (loader.base_url, "STUDY"),
            ).fetchall()
        ]
        assert any(
            "COVERING INDEX idx_record_cache_origin_study_metadata" in step for step in meta_plan
        ), f"Expected covering index in plan: {meta_plan}"

        # Verify EXPLAIN QUERY PLAN uses composite subject index without temp B-tree
        subject_plan = [
            str(row["detail"])
            for row in conn.execute(
                """
                EXPLAIN QUERY PLAN
                SELECT payload
                FROM record_cache
                WHERE base_url = ? AND study_key = ?
                ORDER BY subject_sort_key ASC, record_id ASC
                """,
                (loader.base_url, "STUDY"),
            ).fetchall()
        ]
        assert any(
            "INDEX idx_record_cache_origin_study_subject" in step for step in subject_plan
        ), f"Expected subject composite index in plan: {subject_plan}"
        assert not any("TEMP B-TREE" in step.upper() for step in subject_plan), (
            f"Unexpected temp B-tree in subject plan: {subject_plan}"
        )

    # Verify ordering: '' (40), 'SUBJ-00' (10), 'SUBJ-01' (30), 'SUBJ-02' (20)
    ordered = list(loader.iter_cached_records("STUDY", order_by_subject=True))
    assert [r.record_id for r in ordered] == [40, 10, 30, 20]


def test_in_place_migration_backfills_materialized_columns_and_is_idempotent(
    tmp_path: Path,
) -> None:
    """Pre-materialization origin-partitioned cache tables backfill accurately and idempotently."""
    import json

    db_path = tmp_path / "records_cache.sqlite3"
    conn = get_sqlite_connection(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE record_cache (
                base_url TEXT NOT NULL,
                study_key TEXT NOT NULL,
                record_id INTEGER NOT NULL,
                form_key TEXT NOT NULL,
                date_modified TEXT,
                payload TEXT NOT NULL,
                upserted_epoch INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (base_url, study_key, record_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE study_sync_state (
                base_url TEXT NOT NULL,
                study_key TEXT NOT NULL,
                sync_epoch INTEGER NOT NULL DEFAULT 0,
                high_water_mark TEXT,
                initial_sync_complete INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'idle',
                last_synced_at TEXT,
                error_message TEXT,
                PRIMARY KEY (base_url, study_key)
            )
            """
        )
        rows = [
            (
                "https://edc.prod.imednetapi.com",
                "STUDY",
                1,
                "AE",
                "2025-05-01T10:00:00Z",
                json.dumps(
                    {
                        "studyKey": "STUDY",
                        "recordId": 1,
                        "formKey": "AE",
                        "subjectKey": "SUBJ-FALLBACK",
                        "recordStatus": "Record Complete",
                        "lastUpdated": "2025-05-01T11:00:00Z",
                        "recordData": {"USUBJID": " SUBJ-A ", "usubjid": "SUBJ-LOWER"},
                    }
                ),
                7,
            ),
            (
                "https://edc.prod.imednetapi.com",
                "STUDY",
                2,
                "AE",
                "2025-05-02T10:00:00Z",
                json.dumps(
                    {
                        "studyKey": "STUDY",
                        "recordId": 2,
                        "formKey": "AE",
                        "subjectKey": "SUBJ-FALLBACK",
                        "record_status": "  Verified ",
                        "last_updated": "2025-05-02T12:00:00Z",
                        "recordData": {"USUBJID": "", "usubjid": "SUBJ-B"},
                    }
                ),
                7,
            ),
            (
                "https://edc.prod.imednetapi.com",
                "STUDY",
                3,
                "AE",
                None,
                json.dumps(
                    {
                        "studyKey": "STUDY",
                        "recordId": 3,
                        "formKey": "AE",
                        "subject_key": "SUBJ-C",
                        "recordData": {},
                    }
                ),
                7,
            ),
            (
                "https://edc.trn.imednetapi.com",
                "STUDY",
                4,
                "AE",
                None,
                json.dumps(
                    {
                        "studyKey": "STUDY",
                        "recordId": 4,
                        "formKey": "AE",
                        "recordStatus": "Locked",
                        "lastUpdated": "   ",
                        "recordData": None,
                    }
                ),
                3,
            ),
        ]
        conn.executemany(
            """
            INSERT INTO record_cache (
                base_url, study_key, record_id, form_key, date_modified, payload, upserted_epoch
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.execute(
            """
            INSERT INTO study_sync_state (
                base_url, study_key, sync_epoch, high_water_mark, initial_sync_complete, status
            )
            VALUES (?, ?, ?, ?, 1, 'synced')
            """,
            ("https://edc.prod.imednetapi.com", "STUDY", 7, "2025-05-02T10:00:00Z"),
        )
        conn.commit()
    finally:
        conn.close()

    prod_sdk = MagicMock()
    prod_sdk.base_url = "https://edc.prod.imednetapi.com"
    loader1 = CachedRecordsLoader(prod_sdk, cache_dir=tmp_path)
    # Re-initializing on the already-migrated DB must be idempotent
    loader2 = CachedRecordsLoader(prod_sdk, cache_dir=tmp_path)

    with get_sqlite_connection(db_path) as migrated:
        backfilled = {
            (row["base_url"], row["record_id"]): (
                row["record_status"],
                row["last_updated"],
                row["subject_sort_key"],
                row["upserted_epoch"],
            )
            for row in migrated.execute(
                """
                SELECT base_url, record_id, record_status, last_updated, subject_sort_key, upserted_epoch
                FROM record_cache
                """
            ).fetchall()
        }
        assert backfilled == {
            ("https://edc.prod.imednetapi.com", 1): (
                "Record Complete",
                "2025-05-01T11:00:00Z",
                "SUBJ-A",
                7,
            ),
            ("https://edc.prod.imednetapi.com", 2): (
                "Verified",
                "2025-05-02T12:00:00Z",
                "SUBJ-B",
                7,
            ),
            ("https://edc.prod.imednetapi.com", 3): ("", None, "SUBJ-C", 7),
            ("https://edc.trn.imednetapi.com", 4): ("Locked", None, "", 3),
        }

        meta = loader2._get_local_record_metadata(migrated, "STUDY")
        assert meta[1].record_status == "Record Complete"
        assert meta[1].last_updated == "2025-05-01T11:00:00Z"
        assert meta[2].record_status == "Verified"
        assert meta[2].last_updated == "2025-05-02T12:00:00Z"
        assert meta[3].record_status == ""
        assert meta[3].last_updated is None

    assert [r.record_id for r in loader1.iter_cached_records("STUDY", order_by_subject=True)] == [
        1,
        2,
        3,
    ]
    state = loader2.get_study_sync_state("STUDY")
    assert state.sync_epoch == 7
    assert state.high_water_mark == "2025-05-02T10:00:00Z"
    assert state.initial_sync_complete is True


def test_initial_sync_fetches_once_for_50_records_and_prunes_stale_cache_rows(
    tmp_path: Path,
) -> None:
    """Initial sync_records fetches all 50 active records once and prunes pre-existing stale rows."""
    sdk = MagicMock()
    study_records = [_record(i, f"2024-01-{(i % 28) + 1:02d} 00:00:00+00:00") for i in range(1, 51)]
    sdk.get_records.return_value = study_records

    loader = CachedRecordsLoader(sdk, cache_dir=tmp_path)

    # Seed pre-existing stale orphan row before initial sync completes
    stale_orphan = _record(999, "2023-12-31 00:00:00+00:00")
    with get_sqlite_connection(loader.db_path) as conn:
        with loader.lock, conn:
            loader._upsert_records_unlocked(conn, [stale_orphan])
        assert loader.count_cached_records("STUDY", conn=conn) == 1
        assert loader.get_study_sync_state("STUDY", conn=conn).initial_sync_complete is False
        assert loader.get_study_sync_state("STUDY", conn=conn).high_water_mark is None

    loader.sync_records("STUDY", reconcile=True)

    assert sdk.get_records.call_count == 1
    assert sdk.get_records.call_args_list[0].kwargs == {
        "study_key": "STUDY",
        "record_data_filter": None,
        "deleted": False,
    }
    cached_ids = [record.record_id for record in loader.get_cached_records("STUDY")]
    assert cached_ids == list(range(1, 51))
    assert 999 not in cached_ids
    state = loader.get_study_sync_state("STUDY")
    assert state.initial_sync_complete is True


def test_boundary_echo_preflight_skips_projection_and_keeps_sync_epoch_unchanged(
    tmp_path: Path,
) -> None:
    """Unchanged dateModified>= boundary echo runs size=1 preflight, skips projection and upserts."""
    import httpx
    import respx

    from imednet import ImednetSDK
    from imednet.constants import DEFAULT_BASE_URL
    from imednet_workflows.cached_loader import StudySyncStatus
    from imednet_workflows.sync_worker import SyncWorker, SyncWorkerConfig

    records_url = f"{DEFAULT_BASE_URL}/api/v1/edc/studies/STUDY/records"
    active_records: dict[int, dict[str, object]] = {
        1: _record(1, "2024-01-01 00:00:00+00:00").model_dump(mode="json", by_alias=True),
        2: _record(2, "2024-01-02 00:00:00+00:00").model_dump(mode="json", by_alias=True),
        3: _record(3, "2024-01-03 00:00:00+00:00").model_dump(mode="json", by_alias=True),
    }
    observed_queries: list[dict[str, str]] = []

    def _records_handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        observed_queries.append(params)
        filt = params.get("filter", "")
        rdf = params.get("recordDataFilter")
        size = int(params.get("size", "100"))
        items = [active_records[k] for k in sorted(active_records)]

        if "dateModified>=" in filt:
            # Realistic EDC behavior: inclusive >= echoes the boundary record (record 3)
            boundary_items = [r for r in items if r["recordId"] == 3]
            return httpx.Response(
                200,
                json={
                    "data": boundary_items,
                    "pagination": {
                        "currentPage": 0,
                        "size": size,
                        "totalPages": 1 if boundary_items else 0,
                        "totalElements": len(boundary_items),
                    },
                },
            )
        if rdf == "none" and size == 1:
            return httpx.Response(
                200,
                json={
                    "data": (
                        [{"studyKey": "STUDY", "recordId": items[0]["recordId"], "formKey": "FORM"}]
                        if items
                        else []
                    ),
                    "pagination": {
                        "currentPage": 0,
                        "size": 1,
                        "totalPages": len(items),
                        "totalElements": len(items),
                    },
                },
            )
        if rdf == "none":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"studyKey": "STUDY", "recordId": r["recordId"], "formKey": "FORM"}
                        for r in items
                    ],
                    "pagination": {
                        "currentPage": 0,
                        "size": size,
                        "totalPages": 1 if items else 0,
                        "totalElements": len(items),
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "data": items,
                "pagination": {
                    "currentPage": 0,
                    "size": size,
                    "totalPages": 1 if items else 0,
                    "totalElements": len(items),
                },
            },
        )

    with respx.mock(assert_all_called=True) as router:
        router.get(records_url).mock(side_effect=_records_handler)
        sdk = ImednetSDK(
            api_key="echo-key",  # pragma: allowlist secret
            security_key="echo-sec",  # pragma: allowlist secret
        )
        loader = CachedRecordsLoader(sdk, cache_dir=tmp_path)

        # Cycle 1: Initial full sync (1 fetch only, no projection)
        loader.sync_records("STUDY", reconcile=True)
        assert len(observed_queries) == 1
        state_after_initial = loader.get_study_sync_state("STUDY")
        assert state_after_initial.sync_epoch == 1
        assert state_after_initial.status == StudySyncStatus.SYNCED
        assert state_after_initial.last_synced_at is not None

        # Cycle 2: Direct sync_records with unchanged boundary echo
        observed_queries.clear()
        loader.sync_records("STUDY", reconcile=True)
        assert len(observed_queries) == 2
        assert observed_queries[0]["filter"] == "dateModified>=2024-01-03T00:00:00Z"
        assert observed_queries[1] == {
            "page": "0",
            "size": "1",
            "filter": "deleted==false",
            "recordDataFilter": "none",
        }
        state_after_poll = loader.get_study_sync_state("STUDY")
        assert state_after_poll.sync_epoch == 1
        assert state_after_poll.status == StudySyncStatus.SYNCED
        assert state_after_poll.last_synced_at is not None
        assert state_after_poll.last_synced_at >= state_after_initial.last_synced_at

        # Cycle 3: SyncWorker.run_once() with default reconcile=True on unchanged boundary echo
        observed_queries.clear()
        worker = SyncWorker(loader, config=SyncWorkerConfig(study_key="STUDY"))
        count = worker.run_once()
        assert count == 3
        assert len(observed_queries) == 2
        assert observed_queries[0]["filter"] == "dateModified>=2024-01-03T00:00:00Z"
        assert observed_queries[1]["recordDataFilter"] == "none"
        assert observed_queries[1]["size"] == "1"
        assert loader.get_study_sync_state("STUDY").sync_epoch == 1


def test_boundary_echo_same_second_edit_upserts_and_hard_delete_reconciles(
    tmp_path: Path,
) -> None:
    """Same-second boundary edits upsert; upstream hard deletions trigger projection reconciliation."""
    import httpx
    import respx

    from imednet import ImednetSDK
    from imednet.constants import DEFAULT_BASE_URL

    records_url = f"{DEFAULT_BASE_URL}/api/v1/edc/studies/STUDY/records"
    active_records: dict[int, dict[str, object]] = {
        1: _record(1, "2024-01-01 00:00:00+00:00").model_dump(mode="json", by_alias=True),
        2: _record(2, "2024-01-02 00:00:00+00:00").model_dump(mode="json", by_alias=True),
        3: _record(3, "2024-01-03 00:00:00+00:00").model_dump(mode="json", by_alias=True),
    }
    observed_queries: list[dict[str, str]] = []

    def _records_handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        observed_queries.append(params)
        filt = params.get("filter", "")
        rdf = params.get("recordDataFilter")
        size = int(params.get("size", "100"))
        items = [active_records[k] for k in sorted(active_records)]

        if "dateModified>=" in filt:
            boundary_items = [r for r in items if r["recordId"] == 3]
            return httpx.Response(
                200,
                json={
                    "data": boundary_items,
                    "pagination": {
                        "currentPage": 0,
                        "size": size,
                        "totalPages": 1 if boundary_items else 0,
                        "totalElements": len(boundary_items),
                    },
                },
            )
        if rdf == "none" and size == 1:
            return httpx.Response(
                200,
                json={
                    "data": (
                        [{"studyKey": "STUDY", "recordId": items[0]["recordId"], "formKey": "FORM"}]
                        if items
                        else []
                    ),
                    "pagination": {
                        "currentPage": 0,
                        "size": 1,
                        "totalPages": len(items),
                        "totalElements": len(items),
                    },
                },
            )
        if rdf == "none":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"studyKey": "STUDY", "recordId": r["recordId"], "formKey": "FORM"}
                        for r in items
                    ],
                    "pagination": {
                        "currentPage": 0,
                        "size": size,
                        "totalPages": 1 if items else 0,
                        "totalElements": len(items),
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "data": items,
                "pagination": {
                    "currentPage": 0,
                    "size": size,
                    "totalPages": 1 if items else 0,
                    "totalElements": len(items),
                },
            },
        )

    with respx.mock(assert_all_called=True) as router:
        router.get(records_url).mock(side_effect=_records_handler)
        sdk = ImednetSDK(
            api_key="edit-key",  # pragma: allowlist secret
            security_key="edit-sec",  # pragma: allowlist secret
        )
        loader = CachedRecordsLoader(sdk, cache_dir=tmp_path)
        loader.sync_records("STUDY", reconcile=True)
        assert loader.get_study_sync_state("STUDY").sync_epoch == 1

        # 1. Same-second edit to boundary record 3 (same dateModified, changed record_data)
        edited_r3 = Record(
            study_key="STUDY",
            form_id=10,
            form_key="FORM",
            record_id=3,
            subject_key="S3",
            date_modified=datetime.fromisoformat("2024-01-03 00:00:00+00:00"),
            record_data={"value": 300},
        )
        active_records[3] = edited_r3.model_dump(mode="json", by_alias=True)
        loader.sync_records("STUDY", reconcile=True)

        cached = {r.record_id: r for r in loader.get_cached_records("STUDY")}
        assert cached[3].record_data == {"value": 300}
        assert loader.get_study_sync_state("STUDY").sync_epoch == 2

        # 2. Upstream hard delete of record 2 while record 3 is echoed unchanged
        del active_records[2]
        observed_queries.clear()
        loader.sync_records("STUDY", reconcile=True)

        assert [r.record_id for r in loader.get_cached_records("STUDY")] == [1, 3]
        assert any(
            q.get("recordDataFilter") == "none" and q.get("size") == "1" for q in observed_queries
        )
        assert any(
            q.get("recordDataFilter") == "none" and q.get("size") != "1" for q in observed_queries
        )


def test_upsert_prepared_rows_unlocked_streams_chunked_generators_to_executemany(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_upsert_prepared_rows_unlocked streams generator chunks without materializing a payloads list."""
    from types import GeneratorType

    import imednet_workflows.cached_loader as cached_loader_mod

    monkeypatch.setattr(cached_loader_mod, "DEFAULT_CHUNK_SIZE", 2)
    loader = CachedRecordsLoader(MagicMock(), cache_dir=tmp_path)
    records = [_record(i, f"2024-01-0{i} 00:00:00+00:00") for i in range(1, 6)]
    prepared = loader._prepare_upsert_rows(records, default_study_key="STUDY")

    observed_batches: list[tuple[type, int]] = []

    class _SpyConnection:
        def __init__(self, inner: object) -> None:
            self._inner = inner

        def execute(self, *args: object, **kwargs: object) -> object:
            return self._inner.execute(*args, **kwargs)  # type: ignore[attr-defined]

        def executemany(self, sql: str, params: object) -> object:
            param_type = type(params)
            materialized = list(params)  # type: ignore[arg-type]
            observed_batches.append((param_type, len(materialized)))
            return self._inner.executemany(sql, materialized)  # type: ignore[attr-defined]

    with get_sqlite_connection(loader.db_path) as conn:
        spy_conn = _SpyConnection(conn)
        with loader.lock, conn:
            loader._upsert_prepared_rows_unlocked(spy_conn, prepared)  # type: ignore[arg-type]

    assert observed_batches == [
        (GeneratorType, 2),
        (GeneratorType, 2),
        (GeneratorType, 1),
    ]
    assert [r.record_id for r in loader.get_cached_records("STUDY")] == [1, 2, 3, 4, 5]
