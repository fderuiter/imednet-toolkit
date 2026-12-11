"""Integration tests for the background sync worker.

These tests spawn concurrent sync-writer and reader threads against a real
SQLite database to verify that WAL-mode + filelock coordination prevents any
read-write deadlock exceptions.
"""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from imednet.models.records import Record
from imednet.spi.utils import get_sqlite_connection
from imednet_workflows.cached_loader import CachedRecordsLoader
from imednet_workflows.sync_worker import SyncWorker, SyncWorkerConfig


def _make_record(record_id: int, study_key: str = "PROT-01") -> Record:
    """Helper function to  make record."""
    return Record(
        study_key=study_key,
        form_id=1,
        form_key="FORM",
        record_id=record_id,
        subject_key=f"S{record_id:04d}",
        date_modified=datetime(2024, 1, record_id % 28 + 1, tzinfo=timezone.utc),
        record_data={"value": record_id},
    )


def _make_sdk(records: list[Record], study_key: str = "PROT-01") -> Any:
    """Return a mock SDK whose records.list always returns ``records``."""
    sdk = MagicMock()
    # Each call to records.list returns the full list so delta + reconcile work.
    sdk.records.list.return_value = records
    sdk.get_records.return_value = records
    return sdk


class _ReaderLoop(threading.Thread):
    """Continuously reads cached records until ``stop_event`` is set."""

    def __init__(self, loader: CachedRecordsLoader, stop_event: threading.Event) -> None:
        """Initialize the test object."""
        super().__init__(daemon=True)
        self.loader = loader
        self.stop_event = stop_event
        self.errors: list[Exception] = []
        self.read_count = 0

    def run(self) -> None:
        """Helper function to run."""
        while not self.stop_event.is_set():
            try:
                self.loader.get_cached_records("PROT-01")
                self.read_count += 1
            except Exception as exc:  # pragma: no cover - should never fire
                self.errors.append(exc)
                break


def test_concurrent_sync_and_readers_no_deadlock(tmp_path: Path) -> None:
    """Parallel sync cycles and reader threads must not raise any exceptions."""
    records = [_make_record(i) for i in range(1, 11)]
    sdk = _make_sdk(records)

    loader = CachedRecordsLoader(sdk, cache_dir=tmp_path)
    # Seed the cache with an initial sync so readers have something to read.
    loader.sync_records("PROT-01")

    stop_event = threading.Event()

    # Start several concurrent reader threads.
    readers = [_ReaderLoop(loader, stop_event) for _ in range(4)]
    for reader in readers:
        reader.start()

    # Run several sequential sync cycles while readers are active.
    worker = SyncWorker(
        loader,
        config=SyncWorkerConfig(study_key="PROT-01", interval_seconds=1, reconcile=True),
    )
    sync_errors: list[Exception] = []
    for _ in range(5):
        try:
            worker.run_once()
        except Exception as exc:  # pragma: no cover - should never fire
            sync_errors.append(exc)

    stop_event.set()
    for reader in readers:
        reader.join(timeout=5)

    all_reader_errors = [err for reader in readers for err in reader.errors]
    assert sync_errors == [], f"Sync cycle raised exceptions: {sync_errors}"
    assert all_reader_errors == [], f"Reader loop raised exceptions: {all_reader_errors}"
    assert all(reader.read_count > 0 for reader in readers), "Readers never completed a read"


def test_parallel_sync_workers_no_deadlock(tmp_path: Path) -> None:
    """Multiple SyncWorker instances sharing the same DB must not deadlock."""
    records = [_make_record(i) for i in range(1, 6)]

    errors: list[Exception] = []
    barrier = threading.Barrier(3)

    def _run_worker(worker_id: int) -> None:
        """Helper function to  run worker."""
        sdk = _make_sdk(records)
        loader = CachedRecordsLoader(sdk, cache_dir=tmp_path)
        worker = SyncWorker(
            loader,
            config=SyncWorkerConfig(
                study_key="PROT-01",
                interval_seconds=1,
                lock_timeout_seconds=30,
            ),
        )
        barrier.wait()  # synchronise start for maximum contention
        try:
            for _ in range(3):
                worker.run_once()
        except Exception as exc:  # pragma: no cover - should never fire
            errors.append(exc)

    threads = [threading.Thread(target=_run_worker, args=(i,), daemon=True) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert errors == [], f"Parallel sync workers raised exceptions: {errors}"

    # Verify the DB contains the expected records after all workers finish.
    loader = CachedRecordsLoader(_make_sdk(records), cache_dir=tmp_path)
    cached = loader.get_cached_records("PROT-01")
    assert {r.record_id for r in cached} == {r.record_id for r in records}


def test_wal_mode_reader_does_not_block_on_writer(tmp_path: Path) -> None:
    """A WAL-mode reader must be able to open a connection while a writer holds a lock."""
    db_path = tmp_path / "records.sqlite3"

    # Initialise the schema via a loader.
    sdk = _make_sdk([_make_record(1)])
    loader = CachedRecordsLoader(sdk, cache_dir=tmp_path, database_name="records.sqlite3")
    loader.sync_records("PROT-01")

    writer_conn = get_sqlite_connection(db_path)
    try:
        writer_conn.execute("BEGIN IMMEDIATE")

        # A reader should be able to open a new connection and read even while
        # the writer holds a write-lock, because WAL mode allows concurrent reads.
        reader_conn = get_sqlite_connection(db_path)
        try:
            rows = reader_conn.execute(
                "SELECT COUNT(*) FROM record_cache WHERE study_key = ?", ("PROT-01",)
            ).fetchone()
            assert rows is not None
            assert rows[0] == 1
        finally:
            reader_conn.close()
    finally:
        writer_conn.rollback()
        writer_conn.close()


def test_sync_worker_stop_is_idempotent(tmp_path: Path) -> None:
    """Calling stop() multiple times must not raise."""
    loader = MagicMock()
    loader.db_path = tmp_path / "records.sqlite3"
    worker = SyncWorker(
        loader,
        config=SyncWorkerConfig(study_key="PROT-01", interval_seconds=60),
    )
    worker.stop()
    worker.stop()  # second call must be a no-op


def test_sync_worker_respects_reconcile_false(tmp_path: Path) -> None:
    """When reconcile=False the loader is called with reconcile=False."""
    loader = MagicMock()
    loader.db_path = tmp_path / "records.sqlite3"
    loader.count_cached_records.return_value = 0

    worker = SyncWorker(
        loader,
        config=SyncWorkerConfig(study_key="PROT-01", interval_seconds=1, reconcile=False),
    )
    worker.run_once()

    loader.sync_records.assert_called_once_with("PROT-01", reconcile=False)
    loader.count_cached_records.assert_called_once_with("PROT-01")


def test_sync_worker_config_defaults() -> None:
    """SyncWorkerConfig must expose sensible defaults."""
    cfg = SyncWorkerConfig(study_key="MY-STUDY")
    assert cfg.interval_seconds == 900
    assert cfg.reconcile is True
    assert cfg.lock_timeout_seconds == 30


@pytest.mark.parametrize(("n_readers", "n_cycles"), [(2, 10), (6, 5)])
def test_high_concurrency_no_exceptions(tmp_path: Path, n_readers: int, n_cycles: int) -> None:
    """High reader/writer concurrency must not produce any exceptions."""
    records = [_make_record(i) for i in range(1, 21)]
    sdk = _make_sdk(records)
    loader = CachedRecordsLoader(sdk, cache_dir=tmp_path)
    loader.sync_records("PROT-01")

    stop_event = threading.Event()
    readers = [_ReaderLoop(loader, stop_event) for _ in range(n_readers)]
    for r in readers:
        r.start()

    worker = SyncWorker(
        loader,
        config=SyncWorkerConfig(study_key="PROT-01", interval_seconds=1),
    )
    sync_errors: list[Exception] = []
    for _ in range(n_cycles):
        try:
            worker.run_once()
        except Exception as exc:  # pragma: no cover
            sync_errors.append(exc)

    stop_event.set()
    for r in readers:
        r.join(timeout=10)

    assert sync_errors == []
    assert [e for r in readers for e in r.errors] == []


def test_parallel_sync_workers_no_timeout_under_network_delay(tmp_path: Path) -> None:
    """Parallel workers must not timeout when network requests experience latency."""
    records = [_make_record(i) for i in range(1, 6)]

    worker0_in_network = threading.Event()
    worker1_completed_cycle = threading.Event()
    worker0_unblocked_by_worker1 = False
    worker0_blocked_once = False
    errors: list[Exception] = []
    barrier = threading.Barrier(2)

    def _run_worker(worker_id: int) -> None:
        nonlocal worker0_blocked_once, worker0_unblocked_by_worker1

        def _fetch(*args: Any, **kwargs: Any) -> list[Record]:
            nonlocal worker0_blocked_once, worker0_unblocked_by_worker1
            if worker_id == 0 and not worker0_blocked_once:
                worker0_blocked_once = True
                worker0_in_network.set()
                # Hold Worker 0 inside the simulated network call until Worker 1
                # completes its FileLock acquisition and SQLite commit. The 5.0s
                # wait strictly exceeds lock_timeout_seconds (0.5s), so holding
                # the lock across network I/O triggers a deterministic Timeout.
                worker0_unblocked_by_worker1 = worker1_completed_cycle.wait(timeout=5.0)
            return records

        sdk = MagicMock()
        sdk.records.list.side_effect = _fetch
        sdk.get_records.side_effect = _fetch
        loader = CachedRecordsLoader(sdk, cache_dir=tmp_path)
        # 0.5s gives 10x headroom over filelock's default 50ms poll_interval for
        # normal SQLite commits under CI load while staying strictly below the
        # 5.0s simulated network wait in Worker 0.
        worker = SyncWorker(
            loader,
            config=SyncWorkerConfig(
                study_key="PROT-01",
                interval_seconds=1,
                lock_timeout_seconds=0.5,
            ),
        )
        barrier.wait()
        try:
            if worker_id == 1:
                try:
                    assert worker0_in_network.wait(timeout=5.0), (
                        "Worker 0 never entered simulated network call"
                    )
                    worker.run_once()
                finally:
                    worker1_completed_cycle.set()
                worker.run_once()
            else:
                for _ in range(2):
                    worker.run_once()
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=_run_worker, args=(i,), daemon=True) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert all(not t.is_alive() for t in threads), "Sync worker threads did not finish in time"
    assert errors == [], f"Workers raised timeout or other exceptions under network delay: {errors}"
    assert worker0_unblocked_by_worker1, (
        "Worker 1 did not complete its cache commit while Worker 0 was in its network call"
    )


def test_concurrent_readers_during_slow_remote_sync(tmp_path: Path) -> None:
    """Readers access local cache without blocking while remote data retrieval is in progress."""
    import time

    records = [_make_record(i) for i in range(1, 6)]
    initial_sdk = _make_sdk(records)
    initial_loader = CachedRecordsLoader(initial_sdk, cache_dir=tmp_path)
    initial_loader.sync_records("PROT-01")

    # Mock SDK with 0.3s network delay
    def _slow_fetch(*args, **kwargs):
        time.sleep(0.3)
        return records

    sdk = MagicMock()
    sdk.records.list.side_effect = _slow_fetch
    sdk.get_records.side_effect = _slow_fetch
    loader = CachedRecordsLoader(sdk, cache_dir=tmp_path)
    worker = SyncWorker(
        loader,
        config=SyncWorkerConfig(study_key="PROT-01", interval_seconds=1),
    )
    stop_event = threading.Event()
    reader = _ReaderLoop(loader, stop_event)
    reader.start()

    worker_thread = threading.Thread(target=worker.run_once)
    worker_thread.start()

    # While worker is sleeping in network call, reader should perform multiple reads
    time.sleep(0.15)
    reads_mid_sync = reader.read_count

    worker_thread.join(timeout=5)
    stop_event.set()
    reader.join(timeout=5)

    assert reader.errors == []
    assert reads_mid_sync > 0, "Reader was blocked while remote sync was retrieving data"


def test_interleaved_slow_reconcile_and_concurrent_workflows_retain_all_active_records(
    tmp_path: Path,
) -> None:
    """Overlapping SyncWorker, RecordMapper, and SchemaProfiler cycles drop zero active records."""
    import time
    from unittest.mock import patch

    from imednet_workflows.record_mapper import RecordMapper
    from imednet_workflows.schema_profiler import SchemaProfiler

    upstream_lock = threading.Lock()
    upstream_records: dict[int, Record] = {
        1: _make_record(1),
        2: _make_record(2),
        3: _make_record(3),
    }

    reconcile_entered = threading.Event()
    concurrent_insert_committed = threading.Event()
    first_reconcile_slotted = False
    slot_lock = threading.Lock()

    def _get_records(
        *, study_key: str, record_data_filter: str | None = None, **kwargs: Any
    ) -> list[Record]:
        nonlocal first_reconcile_slotted
        if record_data_filter == "none":
            with slot_lock:
                is_slow_reconcile = not first_reconcile_slotted
                if is_slow_reconcile:
                    first_reconcile_slotted = True
            with upstream_lock:
                snapshot = [
                    Record(
                        study_key=study_key,
                        record_id=rec_id,
                        form_key=rec.form_key,
                        date_modified=rec.date_modified,
                        record_data=None,
                    )
                    for rec_id, rec in sorted(upstream_records.items())
                ]
            if is_slow_reconcile:
                reconcile_entered.set()
                # Wait until concurrent workflow inserts new records into upstream & SQLite
                concurrent_insert_committed.wait(timeout=5)
                time.sleep(0.02)
            return snapshot

        record_ids_filter = kwargs.get("record_id")
        with upstream_lock:
            if isinstance(record_ids_filter, list):
                wanted = set(record_ids_filter)
                return [rec for rec_id, rec in sorted(upstream_records.items()) if rec_id in wanted]
            return [rec for _, rec in sorted(upstream_records.items())]

    def _list_delta(
        *, study_key: str, filter: str, record_data_filter: str | None = None
    ) -> list[Record]:
        with upstream_lock:
            return [rec for _, rec in sorted(upstream_records.items())]

    sdk = MagicMock()
    sdk.get_records.side_effect = _get_records
    sdk.records.list.side_effect = _list_delta
    sdk.get_forms.return_value = []
    sdk.get_variables.return_value = []
    sdk.forms.list.return_value = []
    sdk.variables.list.return_value = []

    loader = CachedRecordsLoader(sdk, cache_dir=tmp_path)
    # Seed initial state; delete record 2 upstream so slow reconcile also has a real orphan to prune
    loader.sync_records("PROT-01", reconcile=False)
    with upstream_lock:
        del upstream_records[2]

    hold_durations: list[float] = []
    hold_lock = threading.Lock()
    thread_starts: dict[int, float] = {}
    orig_acquire = loader.lock.acquire
    orig_release = loader.lock.release

    def _track_acquire(*args: Any, **kwargs: Any) -> Any:
        res = orig_acquire(*args, **kwargs)
        with hold_lock:
            thread_starts[threading.get_ident()] = time.perf_counter()
        return res

    def _track_release(*args: Any, **kwargs: Any) -> Any:
        now = time.perf_counter()
        with hold_lock:
            started = thread_starts.pop(threading.get_ident(), now)
            hold_durations.append(now - started)
        return orig_release(*args, **kwargs)

    errors: list[Exception] = []

    def _slow_sync_worker() -> None:
        worker = SyncWorker(
            loader,
            config=SyncWorkerConfig(study_key="PROT-01", interval_seconds=1, reconcile=True),
        )
        try:
            worker.run_once()
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    def _concurrent_mapper_and_profiler() -> None:
        try:
            reconcile_entered.wait(timeout=5)
            # Upstream adds active record 4 (timestamped) and record 5 (date_modified=None)
            with upstream_lock:
                upstream_records[4] = _make_record(4)
                upstream_records[5] = Record(
                    study_key="PROT-01",
                    form_id=1,
                    form_key="FORM",
                    record_id=5,
                    subject_key="S0005",
                    date_modified=None,
                    record_data={"value": 5},
                )
            mapper = RecordMapper(sdk, loader=loader)
            list(mapper._iter_records("PROT-01"))
            concurrent_insert_committed.set()

            profiler = SchemaProfiler(sdk, loader=loader)
            profiler.profile_records("PROT-01")
        except Exception as exc:  # pragma: no cover
            concurrent_insert_committed.set()
            errors.append(exc)

    with (
        patch.object(loader.lock, "acquire", side_effect=_track_acquire),
        patch.object(loader.lock, "release", side_effect=_track_release),
    ):
        t_worker = threading.Thread(target=_slow_sync_worker, daemon=True)
        t_consumers = threading.Thread(target=_concurrent_mapper_and_profiler, daemon=True)
        t_worker.start()
        t_consumers.start()
        t_worker.join(timeout=10)
        t_consumers.join(timeout=10)

    assert errors == [], f"Concurrent workflow race raised exceptions: {errors}"
    cached_ids = {r.record_id for r in loader.get_cached_records("PROT-01")}
    assert cached_ids == {1, 3, 4, 5}, (
        f"Expected all active records {{1, 3, 4, 5}}, got {cached_ids}"
    )
    assert hold_durations, "Expected FileLock acquisitions during concurrent writes"
    assert max(hold_durations) < 0.05, (
        f"Max FileLock hold duration {max(hold_durations):.4f}s exceeded 50ms"
    )


def test_sync_worker_periodic_reconcile_cadence_and_preflight_integration(
    tmp_path: Path,
) -> None:
    """SyncWorker reconciles on configured Nth cycles using count preflight without mutating lock.timeout."""
    import httpx
    import respx

    from imednet import ImednetSDK
    from imednet.constants import DEFAULT_BASE_URL

    records_url = f"{DEFAULT_BASE_URL}/api/v1/edc/studies/PROT-01/records"
    active_records: dict[int, dict[str, Any]] = {
        1: _make_record(1).model_dump(mode="json", by_alias=True),
        2: _make_record(2).model_dump(mode="json", by_alias=True),
    }
    cycle_queries: list[dict[str, str]] = []
    lock_held_on_http: list[bool] = []
    loader_ref: list[CachedRecordsLoader] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if loader_ref:
            lock_held_on_http.append(loader_ref[0].lock.is_locked)
        params = dict(request.url.params)
        cycle_queries.append(params)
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
                    "data": [
                        {"studyKey": "PROT-01", "recordId": items[0]["recordId"], "formKey": "FORM"}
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
                        {"studyKey": "PROT-01", "recordId": r["recordId"], "formKey": "FORM"}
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
        router.get(records_url).mock(side_effect=_handler)
        sdk = ImednetSDK(
            api_key="int-worker-key",  # pragma: allowlist secret
            security_key="int-worker-sec",  # pragma: allowlist secret
        )
        loader = CachedRecordsLoader(sdk, cache_dir=tmp_path)
        loader_ref.append(loader)
        worker = SyncWorker(
            loader,
            config=SyncWorkerConfig(
                study_key="PROT-01",
                interval_seconds=1,
                reconcile=True,
                reconcile_every_n_cycles=3,
                lock_timeout_seconds=0.25,
            ),
        )
        assert loader.lock.timeout == 30.0

        # Cycle 1: Initial full load (reconcile=False on cycle 1 of 3)
        assert worker.run_once() == 2
        cycle_queries.clear()

        # Cycle 2: Non-reconcile delta-only cycle -> 1 HTTP call
        assert worker.run_once() == 2
        assert len(cycle_queries) == 1
        cycle_queries.clear()

        # Cycle 3: Scheduled reconcile cycle with matching count -> 1 delta + 1 preflight (no full scan)
        assert worker.run_once() == 2
        assert len(cycle_queries) == 2
        assert cycle_queries[1]["size"] == "1"

        # Upstream deletes record 2; cycles 4 & 5 defer reconciliation, cycle 6 detects drop and prunes
        del active_records[2]
        assert worker.run_once() == 2
        assert worker.run_once() == 2
        assert worker.run_once() == 1

    assert loader.lock.timeout == 30.0
    assert all(is_locked is False for is_locked in lock_held_on_http)
