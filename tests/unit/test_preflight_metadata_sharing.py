"""Unit tests for single-wave preflight study metadata sharing across streaming exports."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from imednet.integrations import (
    AsyncExportSink,
    ExportSink,
    SinkConfig,
    async_export_to_dataset_json,
    async_export_to_odm,
    export_to_dataset_json,
    export_to_odm,
)
from imednet.integrations.cdisc_export import (
    _AsyncDatasetJsonSink,
    _AsyncOdmArchiveSink,
    _DatasetJsonSink,
    _OdmArchiveSink,
)
from imednet.integrations.sink_base import async_run_streaming_export, run_streaming_export
from imednet.models.forms import Form
from imednet.models.intervals import FormSummary, Interval
from imednet.models.queries import Query, QueryComment, QueryStatus
from imednet.models.record_revisions import RecordRevision
from imednet.models.records import Record
from imednet.models.sites import Site
from imednet.models.studies import Study
from imednet.models.subjects import Subject
from imednet.models.users import Role, User
from imednet.models.variables import Variable
from imednet.models.visits import Visit


def _sample_study_fixture(study_key: str = "PREFLIGHT_STUDY") -> dict[str, Any]:
    """Build concrete study metadata and clinical records for export tests."""
    ts = datetime(2026, 3, 1, 12, 0, 0, tzinfo=UTC)
    forms = [
        Form(form_id=101, form_key="DM", form_name="Demographics", form_type="Subject"),
        Form(form_id=102, form_key="VS", form_name="Vital Signs", form_type="Visit"),
    ]
    variables = [
        Variable(
            variable_id=1,
            variable_name="SUBJID",
            label="Subject ID",
            variable_type="text",
            form_id=101,
            form_key="DM",
            sequence=1,
        ),
        Variable(
            variable_id=2,
            variable_name="FIELD_X",
            label="Patient Name",
            variable_type="text",
            form_id=101,
            form_key="DM",
            sequence=2,
        ),
        Variable(
            variable_id=3,
            variable_name="SYSBP",
            label="Systolic BP",
            variable_type="int",
            form_id=102,
            form_key="VS",
            sequence=1,
        ),
    ]
    records = [
        Record(
            study_key=study_key,
            record_id=1,
            record_oid="REC-1",
            subject_id=500,
            subject_key="SUBJ-001",
            site_id=1,
            site_name="Site Alpha",
            form_id=101,
            form_key="DM",
            date_created=ts,
            date_modified=ts,
            record_data={"SUBJID": "SUBJ-001", "FIELD_X": "Jane Doe"},
        ),
        Record(
            study_key=study_key,
            record_id=2,
            record_oid="REC-2",
            subject_id=500,
            subject_key="SUBJ-001",
            site_id=1,
            site_name="Site Alpha",
            form_id=102,
            form_key="VS",
            visit_id=301,
            interval_id=201,
            date_created=ts,
            date_modified=ts,
            record_data={"SYSBP": 120},
        ),
    ]
    return {
        "studies": [
            Study(
                study_key=study_key,
                study_name="Preflight Study",
                study_description="Metadata sharing test study",
            )
        ],
        "forms": forms,
        "variables": variables,
        "intervals": [
            Interval(
                interval_id=201,
                interval_name="Visit 1",
                interval_sequence=1,
                forms=[FormSummary(form_id=102, form_key="VS", form_name="Vital Signs")],
            )
        ],
        "sites": [Site(site_id=1, site_name="Site Alpha", site_enrollment_status="Active")],
        "users": [
            User(
                user_id="u-1",
                login="cra_user",
                first_name="Clinical",
                last_name="Monitor",
                email="cra@sponsor.example",
                roles=[Role(role_id="CRA", name="Clinical Research Associate", sites=[1])],
            )
        ],
        "subjects": [
            Subject(
                subject_id=500,
                subject_key="SUBJ-001",
                site_id=1,
                site_name="Site Alpha",
                enrollment_start_date=ts,
            )
        ],
        "visits": [
            Visit(
                visit_id=301,
                study_key=study_key,
                subject_id=500,
                subject_key="SUBJ-001",
                interval_id=201,
                interval_name="Visit 1",
                visit_date=ts,
            )
        ],
        "record_revisions": [
            RecordRevision(
                record_revision_id=1,
                study_key=study_key,
                record_id=1,
                record_oid="REC-1",
                subject_id=500,
                subject_key="SUBJ-001",
                form_id=101,
                form_key="DM",
                date_created=ts,
                user="cra_user",
                reason_for_change="Initial entry",
            )
        ],
        "queries": [
            Query(
                study_key=study_key,
                subject_key="SUBJ-001",
                subject_id=500,
                annotation_id=1,
                annotation_type="Query",
                query_comments=[
                    QueryComment(
                        sequence=1,
                        annotation_status=QueryStatus.OPEN.value,
                        user="cra_user",
                        comment="Check BP",
                        date=ts,
                    )
                ],
            )
        ],
        "records": records,
    }


class _CountingAsyncEndpoint:
    """Async SDK endpoint stub that counts list calls and supports optional synchronization."""

    def __init__(
        self,
        items: list[Any],
        *,
        on_call: Any = None,
        error: Exception | None = None,
    ) -> None:
        self._items = items
        self._on_call = on_call
        self._error = error
        self.call_count = 0

    async def list(self, study_key: str, **kwargs: Any) -> list[Any]:
        del study_key, kwargs
        self.call_count += 1
        if self._on_call is not None:
            res = self._on_call()
            if asyncio.iscoroutine(res):
                await res
        if self._error is not None:
            raise self._error
        return list(self._items)


class _CountingAsyncRecordsEndpoint:
    """Async records endpoint stub yielding concrete records."""

    def __init__(self, records: list[Any]) -> None:
        self._records = records
        self.call_count = 0

    async def list(self, study_key: str, **kwargs: Any) -> list[Any]:
        del study_key, kwargs
        self.call_count += 1
        return list(self._records)

    async def iter_records(self, study_key: str, **kwargs: Any) -> AsyncIterator[Any]:
        del study_key, kwargs
        self.call_count += 1
        for rec in self._records:
            yield rec


class _CountingAsyncSDK:
    """Lightweight AsyncImednetFacade stub tracking endpoint call counts."""

    _is_async_sdk = True

    def __init__(
        self,
        fixture: dict[str, Any],
        *,
        forms_on_call: Any = None,
        variables_on_call: Any = None,
        variables_error: Exception | None = None,
    ) -> None:
        self.studies = _CountingAsyncEndpoint(fixture["studies"])
        self.forms = _CountingAsyncEndpoint(fixture["forms"], on_call=forms_on_call)
        self.variables = _CountingAsyncEndpoint(
            fixture["variables"],
            on_call=variables_on_call,
            error=variables_error,
        )
        self.intervals = _CountingAsyncEndpoint(fixture["intervals"])
        self.sites = _CountingAsyncEndpoint(fixture["sites"])
        self.users = _CountingAsyncEndpoint(fixture["users"])
        self.subjects = _CountingAsyncEndpoint(fixture["subjects"])
        self.visits = _CountingAsyncEndpoint(fixture["visits"])
        self.record_revisions = _CountingAsyncEndpoint(fixture["record_revisions"])
        self.queries = _CountingAsyncEndpoint(fixture["queries"])
        self.records = _CountingAsyncRecordsEndpoint(fixture["records"])

    async def async_get_records(self, study_key: str, **kwargs: Any) -> list[Any]:
        return await self.records.list(study_key=study_key, **kwargs)

    async def get_forms(self, study_key: str, **kwargs: Any) -> list[Any]:
        return await self.forms.list(study_key=study_key, **kwargs)

    async def get_variables(self, study_key: str, **kwargs: Any) -> list[Any]:
        return await self.variables.list(study_key=study_key, **kwargs)


class _CountingSyncEndpoint:
    """Sync SDK endpoint stub that counts list calls."""

    def __init__(self, items: list[Any]) -> None:
        self._items = items
        self.call_count = 0

    def list(self, study_key: str, **kwargs: Any) -> list[Any]:
        del study_key, kwargs
        self.call_count += 1
        return list(self._items)


class _CountingSyncSDK:
    """Lightweight sync ImednetFacade stub tracking endpoint call counts."""

    def __init__(self, fixture: dict[str, Any]) -> None:
        self.studies = _CountingSyncEndpoint(fixture["studies"])
        self.forms = _CountingSyncEndpoint(fixture["forms"])
        self.variables = _CountingSyncEndpoint(fixture["variables"])
        self.intervals = _CountingSyncEndpoint(fixture["intervals"])
        self.sites = _CountingSyncEndpoint(fixture["sites"])
        self.users = _CountingSyncEndpoint(fixture["users"])
        self.subjects = _CountingSyncEndpoint(fixture["subjects"])
        self.visits = _CountingSyncEndpoint(fixture["visits"])
        self.record_revisions = _CountingSyncEndpoint(fixture["record_revisions"])
        self.queries = _CountingSyncEndpoint(fixture["queries"])
        self.records = _CountingSyncEndpoint(fixture["records"])

    def get_records(self, study_key: str, **kwargs: Any) -> list[Any]:
        return self.records.list(study_key=study_key, **kwargs)


class _RecordingAsyncSink(AsyncExportSink):
    """Async sink capturing batches and active prefetched metadata snapshots."""

    def __init__(self, config: SinkConfig, *, fail_on_write: bool = False) -> None:
        super().__init__(config)
        self.fail_on_write = fail_on_write
        self.batches: list[list[Any]] = []
        self.seen_prefetched_during_write: Any = None
        self.seen_label_index_during_write: Any = None

    async def write_batch(self, records: Sequence[Any], *, batch_id: str) -> int:
        del batch_id
        self.seen_prefetched_during_write = getattr(self, "_active_prefetched_metadata", None)
        self.seen_label_index_during_write = getattr(self, "_active_variable_label_index", None)
        if self.fail_on_write:
            raise RuntimeError("boom during write_batch")
        self.batches.append(list(records))
        return len(records)

    async def flush(self) -> None:
        return None

    async def close(self) -> None:
        return None


class _RecordingSyncSink(ExportSink):
    """Sync sink capturing active prefetched metadata snapshots during write_batch."""

    def __init__(self, config: SinkConfig, *, fail_on_write: bool = False) -> None:
        super().__init__(config)
        self.fail_on_write = fail_on_write
        self.batches: list[list[Any]] = []
        self.seen_prefetched_during_write: Any = None

    def write_batch(self, records: Sequence[Any], *, batch_id: str) -> int:
        del batch_id
        self.seen_prefetched_during_write = getattr(self, "_active_prefetched_metadata", None)
        if self.fail_on_write:
            raise RuntimeError("boom during sync write_batch")
        self.batches.append(list(records))
        return len(records)

    def flush(self) -> None:
        return None

    def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_async_run_streaming_export_prefetches_forms_and_variables_concurrently() -> None:
    """Preflight must fetch forms and variables concurrently in a single wave."""
    fixture = _sample_study_fixture()
    both_started = asyncio.Event()
    started: set[str] = set()

    async def _sync_wave(name: str) -> None:
        started.add(name)
        if started == {"forms", "variables"}:
            both_started.set()
        # A sequential implementation would time out waiting for the other fetch.
        await asyncio.wait_for(both_started.wait(), timeout=1.0)

    sdk = _CountingAsyncSDK(
        fixture,
        forms_on_call=lambda: _sync_wave("forms"),
        variables_on_call=lambda: _sync_wave("variables"),
    )
    cfg = SinkConfig(study_key="PREFLIGHT_STUDY", mask_phi=True)
    sink = _RecordingAsyncSink(cfg)

    written = await async_run_streaming_export(sdk, "PREFLIGHT_STUDY", sink, cfg)  # type: ignore[arg-type]

    assert written == 2
    assert sdk.forms.call_count == 1
    assert sdk.variables.call_count == 1
    # VariableLabelIndex is hydrated from the single-wave prefetched forms and variables.
    assert sink.seen_label_index_during_write is not None
    assert sink.seen_label_index_during_write.resolve_label("FIELD_X", form_key="DM") == (
        "Patient Name"
    )
    assert sink.seen_prefetched_during_write is not None
    assert len(sink.seen_prefetched_during_write["forms"]) == 2
    assert len(sink.seen_prefetched_during_write["variables"]) == 3
    assert getattr(sink, "_active_prefetched_metadata", None) is None
    assert getattr(sink, "_active_variable_label_index", None) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mask_phi", "standards_profile"),
    [
        (True, None),
        (False, None),
        (True, "general"),
    ],
)
async def test_async_run_streaming_export_quality_gate_reuses_prefetched_metadata(
    mask_phi: bool,
    standards_profile: str | None,
) -> None:
    """quality_gate_enabled=True reuses prefetched forms and variables without validator.refresh."""
    fixture = _sample_study_fixture()
    sdk = _CountingAsyncSDK(fixture)
    cfg = SinkConfig(
        study_key="PREFLIGHT_STUDY",
        mask_phi=mask_phi,
        quality_gate_enabled=True,
        standards_profile=standards_profile,
        allow_standards_errors=True,
    )
    sink = _RecordingAsyncSink(cfg)

    with patch(
        "imednet.validation.cache.AsyncSchemaValidator.refresh",
        new_callable=AsyncMock,
    ) as mock_refresh:
        written = await async_run_streaming_export(sdk, "PREFLIGHT_STUDY", sink, cfg)  # type: ignore[arg-type]

    assert written == 2
    assert sdk.forms.call_count == 1
    assert sdk.variables.call_count == 1
    mock_refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_quality_gate_falls_back_to_validator_refresh_when_variables_empty() -> None:
    """Empty preflight variables passes variables=None so validator.refresh runs as fallback."""
    fixture = _sample_study_fixture()
    fixture["variables"] = []
    sdk = _CountingAsyncSDK(fixture)
    cfg = SinkConfig(
        study_key="PREFLIGHT_STUDY",
        mask_phi=True,
        quality_gate_enabled=True,
    )
    sink = _RecordingAsyncSink(cfg)

    with patch(
        "imednet.validation.cache.AsyncSchemaValidator.refresh",
        new_callable=AsyncMock,
    ) as mock_refresh:
        await async_run_streaming_export(sdk, "PREFLIGHT_STUDY", sink, cfg)  # type: ignore[arg-type]

    mock_refresh.assert_awaited_once_with("PREFLIGHT_STUDY")


@pytest.mark.asyncio
async def test_quality_gate_falls_back_and_propagates_error_when_preflight_variables_fail() -> None:
    """Preflight variables fetch error falls back to validator.refresh, preserving error handling."""
    fixture = _sample_study_fixture()
    sdk = _CountingAsyncSDK(fixture, variables_error=RuntimeError("variables API down"))
    cfg = SinkConfig(
        study_key="PREFLIGHT_STUDY",
        mask_phi=True,
        quality_gate_enabled=True,
    )
    sink = _RecordingAsyncSink(cfg)

    with pytest.raises(RuntimeError, match="variables API down"):
        await async_run_streaming_export(sdk, "PREFLIGHT_STUDY", sink, cfg)  # type: ignore[arg-type]

    # Once during preflight (caught as best-effort), once during validator.refresh fallback.
    assert sdk.variables.call_count == 2
    assert getattr(sink, "_active_prefetched_metadata", None) is None


@pytest.mark.asyncio
async def test_async_export_to_odm_and_dataset_json_fetch_forms_and_variables_once(
    tmp_path: Path,
) -> None:
    """Async CDISC exports fetch forms and variables once while fetching sink-specific endpoints."""
    fixture = _sample_study_fixture()
    odm_sdk = _CountingAsyncSDK(fixture)
    odm_path = tmp_path / "study.odm.xml"

    odm_written = await async_export_to_odm(
        odm_sdk,  # type: ignore[arg-type]
        "PREFLIGHT_STUDY",
        odm_path,
        mask_phi=True,
        quality_gate_enabled=True,
        creation_datetime="2026-03-01T12:00:00Z",
    )

    assert odm_written == 2
    assert odm_path.exists()
    odm_xml = odm_path.read_text(encoding="utf-8")
    assert "Jane Doe" not in odm_xml
    assert odm_sdk.forms.call_count == 1
    assert odm_sdk.variables.call_count == 1
    assert odm_sdk.intervals.call_count == 1
    assert odm_sdk.sites.call_count == 1
    assert odm_sdk.users.call_count == 1
    assert odm_sdk.subjects.call_count == 1
    assert odm_sdk.visits.call_count == 1
    assert odm_sdk.record_revisions.call_count == 1
    assert odm_sdk.queries.call_count == 1

    dsj_sdk = _CountingAsyncSDK(fixture)
    dsj_dir = tmp_path / "dataset_json_async"
    dsj_written = await async_export_to_dataset_json(
        dsj_sdk,  # type: ignore[arg-type]
        "PREFLIGHT_STUDY",
        dsj_dir,
        mask_phi=True,
        quality_gate_enabled=True,
        creation_datetime="2026-03-01T12:00:00Z",
    )

    assert dsj_written == 2
    assert dsj_sdk.forms.call_count == 1
    assert dsj_sdk.variables.call_count == 1
    assert dsj_sdk.visits.call_count == 1
    dm_payload = json.loads((dsj_dir / "dm.json").read_text(encoding="utf-8"))
    assert "Jane Doe" not in json.dumps(dm_payload)


def test_sync_export_to_odm_and_dataset_json_reuse_prefetched_metadata(tmp_path: Path) -> None:
    """Sync CDISC exports reuse prefetched forms and variables on flush without refetching."""
    fixture = _sample_study_fixture()
    odm_sdk = _CountingSyncSDK(fixture)
    odm_path = tmp_path / "sync_study.odm.xml"

    odm_written = export_to_odm(
        odm_sdk,  # type: ignore[arg-type]
        "PREFLIGHT_STUDY",
        odm_path,
        mask_phi=True,
        quality_gate_enabled=True,
        creation_datetime="2026-03-01T12:00:00Z",
    )

    assert odm_written == 2
    assert odm_path.exists()
    assert "Jane Doe" not in odm_path.read_text(encoding="utf-8")
    assert odm_sdk.forms.call_count == 1
    assert odm_sdk.variables.call_count == 1
    assert odm_sdk.intervals.call_count == 1
    assert odm_sdk.sites.call_count == 1
    assert odm_sdk.users.call_count == 1
    assert odm_sdk.subjects.call_count == 1
    assert odm_sdk.visits.call_count == 1
    assert odm_sdk.record_revisions.call_count == 1
    assert odm_sdk.queries.call_count == 1

    dsj_sdk = _CountingSyncSDK(fixture)
    dsj_dir = tmp_path / "dataset_json_sync"
    dsj_written = export_to_dataset_json(
        dsj_sdk,  # type: ignore[arg-type]
        "PREFLIGHT_STUDY",
        dsj_dir,
        mask_phi=True,
        quality_gate_enabled=True,
        creation_datetime="2026-03-01T12:00:00Z",
    )

    assert dsj_written == 2
    assert dsj_sdk.forms.call_count == 1
    assert dsj_sdk.variables.call_count == 1
    assert dsj_sdk.visits.call_count == 1
    dm_payload = json.loads((dsj_dir / "dm.json").read_text(encoding="utf-8"))
    assert "Jane Doe" not in json.dumps(dm_payload)


def test_standalone_sync_cdisc_sinks_fall_back_to_fetching_metadata_on_flush(
    tmp_path: Path,
) -> None:
    """Standalone _OdmArchiveSink and _DatasetJsonSink fetch forms and variables on flush."""
    fixture = _sample_study_fixture()
    cfg = SinkConfig(study_key="PREFLIGHT_STUDY", mask_phi=True)

    odm_sdk = _CountingSyncSDK(fixture)
    odm_sink = _OdmArchiveSink(
        odm_sdk,
        "PREFLIGHT_STUDY",
        tmp_path / "standalone.odm.xml",
        cfg,
        creation_datetime="2026-03-01T12:00:00Z",
    )
    odm_sink.write_batch(fixture["records"], batch_id="b0")
    odm_sink.flush()
    assert odm_sdk.forms.call_count == 1
    assert odm_sdk.variables.call_count == 1
    assert odm_sdk.visits.call_count == 1

    dsj_sdk = _CountingSyncSDK(fixture)
    dsj_sink = _DatasetJsonSink(
        dsj_sdk,
        "PREFLIGHT_STUDY",
        tmp_path / "standalone_dsj",
        cfg,
        creation_datetime="2026-03-01T12:00:00Z",
    )
    dsj_sink.write_batch(fixture["records"], batch_id="b0")
    dsj_sink.flush()
    assert dsj_sdk.forms.call_count == 1
    assert dsj_sdk.variables.call_count == 1
    assert dsj_sdk.visits.call_count == 1


@pytest.mark.asyncio
async def test_standalone_async_cdisc_sinks_fall_back_to_fetching_metadata_on_flush(
    tmp_path: Path,
) -> None:
    """Standalone _AsyncOdmArchiveSink and _AsyncDatasetJsonSink fetch forms/variables on flush."""
    fixture = _sample_study_fixture()
    cfg = SinkConfig(study_key="PREFLIGHT_STUDY", mask_phi=True)

    odm_sdk = _CountingAsyncSDK(fixture)
    async_odm = _AsyncOdmArchiveSink(
        _OdmArchiveSink(
            odm_sdk,
            "PREFLIGHT_STUDY",
            tmp_path / "standalone_async.odm.xml",
            cfg,
            creation_datetime="2026-03-01T12:00:00Z",
        )
    )
    await async_odm.write_batch(fixture["records"], batch_id="b0")
    await async_odm.flush()
    assert odm_sdk.forms.call_count == 1
    assert odm_sdk.variables.call_count == 1
    assert odm_sdk.visits.call_count == 1

    dsj_sdk = _CountingAsyncSDK(fixture)
    async_dsj = _AsyncDatasetJsonSink(
        _DatasetJsonSink(
            dsj_sdk,
            "PREFLIGHT_STUDY",
            tmp_path / "standalone_async_dsj",
            cfg,
            creation_datetime="2026-03-01T12:00:00Z",
        )
    )
    await async_dsj.write_batch(fixture["records"], batch_id="b0")
    await async_dsj.flush()
    assert dsj_sdk.forms.call_count == 1
    assert dsj_sdk.variables.call_count == 1
    assert dsj_sdk.visits.call_count == 1


def test_sync_sink_active_prefetched_metadata_propagated_and_cleared_on_success_and_failure() -> (
    None
):
    """_active_prefetched_metadata is forwarded to sync sinks and cleared on exit."""
    fixture = _sample_study_fixture()
    sdk = _CountingSyncSDK(fixture)
    cfg = SinkConfig(study_key="PREFLIGHT_STUDY", mask_phi=True, max_retries=0)

    ok_sink = _RecordingSyncSink(cfg)
    written = run_streaming_export(sdk, "PREFLIGHT_STUDY", ok_sink, cfg)  # type: ignore[arg-type]
    assert written == 2
    assert ok_sink.seen_prefetched_during_write is not None
    assert len(ok_sink.seen_prefetched_during_write["forms"]) == 2
    assert len(ok_sink.seen_prefetched_during_write["variables"]) == 3
    assert getattr(ok_sink, "_active_prefetched_metadata", None) is None

    failing_sink = _RecordingSyncSink(cfg, fail_on_write=True)
    with pytest.raises(RuntimeError, match="boom during sync write_batch"):
        run_streaming_export(sdk, "PREFLIGHT_STUDY", failing_sink, cfg)  # type: ignore[arg-type]
    assert failing_sink.seen_prefetched_during_write is not None
    assert getattr(failing_sink, "_active_prefetched_metadata", None) is None
