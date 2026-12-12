"""Unit tests for unified study_context resolution across all 10 sync and 10 async write/job APIs."""

from __future__ import annotations

import inspect
from typing import Any

import pytest

from imednet import AsyncImednetSDK, ImednetSDK, SimulationTransport
from imednet.errors.validation import ConfigurationError, PathTraversalValidationError
from imednet.models.jobs import Job, JobStatus
from imednet.utils.batch_coordinator import BatchSubmissionSummary, _accepts_kwarg
from imednet.utils.job_poller import JobPollSummary

STUDY_KEY = "DEMO-STUDY"


def _sample_record(sdk: ImednetSDK | AsyncImednetSDK) -> list[dict[str, Any]]:
    """Build a valid record creation payload for the default simulated study."""
    return [
        {
            "formKey": "DEMOG",
            "siteName": "SITE-01",
            "subjectKey": "SUBJ-CTX-001",
            "data": {"AGE": 42},
        }
    ]


def _make_sync_sdk() -> tuple[ImednetSDK, str]:
    sdk = ImednetSDK(transport=SimulationTransport())
    studies = sdk.get_studies()
    study_key = studies[0].study_key or STUDY_KEY
    return sdk, study_key


def _make_async_sdk() -> AsyncImednetSDK:
    return AsyncImednetSDK(transport=SimulationTransport())


def test_all_10_sync_write_and_job_methods_inside_study_context() -> None:
    """All 10 sync write/job methods succeed inside study_context with None and keyword-omitted forms."""
    sdk, study_key = _make_sync_sdk()
    payload = _sample_record(sdk)

    with sdk.study_context(study_key):
        # 1. records.create
        job_none = sdk.records.create(None, payload, skip_validation=True)
        job_kw = sdk.records.create(records_data=payload, skip_validation=True)
        assert isinstance(job_none, Job) and job_none.batch_id
        assert isinstance(job_kw, Job) and job_kw.batch_id

        # 2. records.create_batch
        batch_none = sdk.records.create_batch(
            None, payload, skip_validation=True, wait_for_completion=True, interval=0.01
        )
        batch_kw = sdk.records.create_batch(
            records_data=payload, skip_validation=True, wait_for_completion=True, interval=0.01
        )
        assert isinstance(batch_none, BatchSubmissionSummary)
        assert batch_none.study_key == study_key
        assert isinstance(batch_kw, BatchSubmissionSummary)
        assert batch_kw.study_key == study_key

        # 3. jobs.get
        status_none = sdk.jobs.get(None, job_none.batch_id)
        status_kw = sdk.jobs.get(item_id=job_kw.batch_id)
        assert isinstance(status_none, JobStatus)
        assert isinstance(status_kw, JobStatus)

        # 4. jobs.poll
        polled_none = sdk.jobs.poll(None, job_none.batch_id, interval=0.01, timeout=5.0)
        polled_kw = sdk.jobs.poll(batch_id=job_kw.batch_id, interval=0.01, timeout=5.0)
        assert isinstance(polled_none, JobStatus)
        assert isinstance(polled_kw, JobStatus)

        # 5. jobs.poll_many
        many_none = sdk.jobs.poll_many(
            None, [job_none.batch_id, job_kw.batch_id], interval=0.01, timeout=5.0
        )
        many_kw = sdk.jobs.poll_many(
            batch_ids=[job_none.batch_id, job_kw.batch_id], interval=0.01, timeout=5.0
        )
        assert isinstance(many_none, JobPollSummary)
        assert isinstance(many_kw, JobPollSummary)

        # 6. sdk.get_job
        conv_get_none = sdk.get_job(None, job_none.batch_id)
        conv_get_kw = sdk.get_job(batch_id=job_kw.batch_id)
        assert isinstance(conv_get_none, JobStatus)
        assert isinstance(conv_get_kw, JobStatus)

        # 7. sdk.create_record
        conv_rec_none = sdk.create_record(None, payload, skip_validation=True)
        conv_rec_kw = sdk.create_record(records_data=payload, skip_validation=True)
        assert isinstance(conv_rec_none, Job) and conv_rec_none.batch_id
        assert isinstance(conv_rec_kw, Job) and conv_rec_kw.batch_id

        # 8. sdk.create_records_batch
        conv_batch_none = sdk.create_records_batch(
            None, payload, skip_validation=True, wait_for_completion=True, interval=0.01
        )
        conv_batch_kw = sdk.create_records_batch(
            records_data=payload, skip_validation=True, wait_for_completion=True, interval=0.01
        )
        assert isinstance(conv_batch_none, BatchSubmissionSummary)
        assert conv_batch_none.study_key == study_key
        assert isinstance(conv_batch_kw, BatchSubmissionSummary)
        assert conv_batch_kw.study_key == study_key

        # 9. sdk.poll_job
        conv_poll_none = sdk.poll_job(None, conv_rec_none.batch_id, interval=0.01, timeout=5.0)
        conv_poll_kw = sdk.poll_job(batch_id=conv_rec_kw.batch_id, interval=0.01, timeout=5.0)
        assert isinstance(conv_poll_none, JobStatus)
        assert isinstance(conv_poll_kw, JobStatus)

        # 10. sdk.poll_jobs
        conv_polls_none = sdk.poll_jobs(
            None, [conv_rec_none.batch_id, conv_rec_kw.batch_id], interval=0.01, timeout=5.0
        )
        conv_polls_kw = sdk.poll_jobs(
            batch_ids=[conv_rec_none.batch_id, conv_rec_kw.batch_id], interval=0.01, timeout=5.0
        )
        assert isinstance(conv_polls_none, JobPollSummary)
        assert isinstance(conv_polls_kw, JobPollSummary)


@pytest.mark.asyncio
async def test_all_10_async_write_and_job_methods_inside_study_context() -> None:
    """All 10 async write/job methods succeed inside study_context with None and keyword-omitted forms."""
    sdk = _make_async_sdk()
    studies = await sdk.get_studies()
    study_key = studies[0].study_key or STUDY_KEY
    payload = _sample_record(sdk)

    with sdk.study_context(study_key):
        # 1. records.create
        job_none = await sdk.records.create(None, payload, skip_validation=True)
        job_kw = await sdk.records.create(records_data=payload, skip_validation=True)
        assert isinstance(job_none, Job) and job_none.batch_id
        assert isinstance(job_kw, Job) and job_kw.batch_id

        # 2. records.create_batch
        batch_none = await sdk.records.create_batch(
            None, payload, skip_validation=True, wait_for_completion=True, interval=0.01
        )
        batch_kw = await sdk.records.create_batch(
            records_data=payload, skip_validation=True, wait_for_completion=True, interval=0.01
        )
        assert isinstance(batch_none, BatchSubmissionSummary)
        assert batch_none.study_key == study_key
        assert isinstance(batch_kw, BatchSubmissionSummary)
        assert batch_kw.study_key == study_key

        # 3. jobs.get
        status_none = await sdk.jobs.get(None, job_none.batch_id)
        status_kw = await sdk.jobs.get(item_id=job_kw.batch_id)
        assert isinstance(status_none, JobStatus)
        assert isinstance(status_kw, JobStatus)

        # 4. jobs.poll
        polled_none = await sdk.jobs.poll(None, job_none.batch_id, interval=0.01, timeout=5.0)
        polled_kw = await sdk.jobs.poll(batch_id=job_kw.batch_id, interval=0.01, timeout=5.0)
        assert isinstance(polled_none, JobStatus)
        assert isinstance(polled_kw, JobStatus)

        # 5. jobs.poll_many
        many_none = await sdk.jobs.poll_many(
            None, [job_none.batch_id, job_kw.batch_id], interval=0.01, timeout=5.0
        )
        many_kw = await sdk.jobs.poll_many(
            batch_ids=[job_none.batch_id, job_kw.batch_id], interval=0.01, timeout=5.0
        )
        assert isinstance(many_none, JobPollSummary)
        assert isinstance(many_kw, JobPollSummary)

        # 6. sdk.get_job
        conv_get_none = await sdk.get_job(None, job_none.batch_id)
        conv_get_kw = await sdk.get_job(batch_id=job_kw.batch_id)
        assert isinstance(conv_get_none, JobStatus)
        assert isinstance(conv_get_kw, JobStatus)

        # 7. sdk.create_record
        conv_rec_none = await sdk.create_record(None, payload, skip_validation=True)
        conv_rec_kw = await sdk.create_record(records_data=payload, skip_validation=True)
        assert isinstance(conv_rec_none, Job) and conv_rec_none.batch_id
        assert isinstance(conv_rec_kw, Job) and conv_rec_kw.batch_id

        # 8. sdk.create_records_batch
        conv_batch_none = await sdk.create_records_batch(
            None, payload, skip_validation=True, wait_for_completion=True, interval=0.01
        )
        conv_batch_kw = await sdk.create_records_batch(
            records_data=payload, skip_validation=True, wait_for_completion=True, interval=0.01
        )
        assert isinstance(conv_batch_none, BatchSubmissionSummary)
        assert conv_batch_none.study_key == study_key
        assert isinstance(conv_batch_kw, BatchSubmissionSummary)
        assert conv_batch_kw.study_key == study_key

        # 9. sdk.poll_job
        conv_poll_none = await sdk.poll_job(
            None, conv_rec_none.batch_id, interval=0.01, timeout=5.0
        )
        conv_poll_kw = await sdk.poll_job(batch_id=conv_rec_kw.batch_id, interval=0.01, timeout=5.0)
        assert isinstance(conv_poll_none, JobStatus)
        assert isinstance(conv_poll_kw, JobStatus)

        # 10. sdk.poll_jobs
        conv_polls_none = await sdk.poll_jobs(
            None, [conv_rec_none.batch_id, conv_rec_kw.batch_id], interval=0.01, timeout=5.0
        )
        conv_polls_kw = await sdk.poll_jobs(
            batch_ids=[conv_rec_none.batch_id, conv_rec_kw.batch_id], interval=0.01, timeout=5.0
        )
        assert isinstance(conv_polls_none, JobPollSummary)
        assert isinstance(conv_polls_kw, JobPollSummary)


def test_legacy_positional_calls_remain_backwards_compatible() -> None:
    """Explicit two-argument positional calls continue to work without study_context."""
    sdk, study_key = _make_sync_sdk()
    payload = _sample_record(sdk)

    job = sdk.records.create(study_key, payload, skip_validation=True)
    assert job.batch_id
    batch = sdk.records.create_batch(study_key, payload, skip_validation=True)
    assert batch.study_key == study_key
    assert isinstance(sdk.jobs.get(study_key, job.batch_id), JobStatus)
    assert isinstance(sdk.jobs.poll(study_key, job.batch_id, interval=0.01), JobStatus)
    assert isinstance(sdk.jobs.poll_many(study_key, [job.batch_id], interval=0.01), JobPollSummary)

    job2 = sdk.create_record(study_key, payload, skip_validation=True)
    assert job2.batch_id
    batch2 = sdk.create_records_batch(study_key, payload, skip_validation=True)
    assert batch2.study_key == study_key
    assert isinstance(sdk.get_job(study_key, job2.batch_id), JobStatus)
    assert isinstance(sdk.poll_job(study_key, job2.batch_id, interval=0.01), JobStatus)
    assert isinstance(sdk.poll_jobs(study_key, [job2.batch_id], interval=0.01), JobPollSummary)


def test_sync_write_and_job_methods_raise_configuration_error_outside_context() -> None:
    """Calling any sync write/job method without study_key outside study_context raises ConfigurationError."""
    sdk, _ = _make_sync_sdk()
    payload = _sample_record(sdk)

    calls = [
        lambda: sdk.records.create(None, payload, skip_validation=True),
        lambda: sdk.records.create(records_data=payload, skip_validation=True),
        lambda: sdk.records.create_batch(None, payload, skip_validation=True),
        lambda: sdk.records.create_batch(records_data=payload, skip_validation=True),
        lambda: sdk.jobs.get(None, "B1"),
        lambda: sdk.jobs.get(item_id="B1"),
        lambda: sdk.jobs.poll(None, "B1"),
        lambda: sdk.jobs.poll(batch_id="B1"),
        lambda: sdk.jobs.poll_many(None, ["B1"]),
        lambda: sdk.jobs.poll_many(batch_ids=["B1"]),
        lambda: sdk.get_job(None, "B1"),
        lambda: sdk.get_job(batch_id="B1"),
        lambda: sdk.create_record(None, payload, skip_validation=True),
        lambda: sdk.create_record(records_data=payload, skip_validation=True),
        lambda: sdk.create_records_batch(None, payload, skip_validation=True),
        lambda: sdk.create_records_batch(records_data=payload, skip_validation=True),
        lambda: sdk.poll_job(None, "B1"),
        lambda: sdk.poll_job(batch_id="B1"),
        lambda: sdk.poll_jobs(None, ["B1"]),
        lambda: sdk.poll_jobs(batch_ids=["B1"]),
    ]
    for fn in calls:
        with pytest.raises(ConfigurationError):
            fn()


@pytest.mark.asyncio
async def test_async_write_and_job_methods_raise_configuration_error_outside_context() -> None:
    """Calling any async write/job method without study_key outside study_context raises ConfigurationError."""
    sdk = _make_async_sdk()
    payload = _sample_record(sdk)

    calls = [
        lambda: sdk.records.create(None, payload, skip_validation=True),
        lambda: sdk.records.create(records_data=payload, skip_validation=True),
        lambda: sdk.records.create_batch(None, payload, skip_validation=True),
        lambda: sdk.records.create_batch(records_data=payload, skip_validation=True),
        lambda: sdk.jobs.get(None, "B1"),
        lambda: sdk.jobs.get(item_id="B1"),
        lambda: sdk.jobs.poll(None, "B1"),
        lambda: sdk.jobs.poll(batch_id="B1"),
        lambda: sdk.jobs.poll_many(None, ["B1"]),
        lambda: sdk.jobs.poll_many(batch_ids=["B1"]),
        lambda: sdk.get_job(None, "B1"),
        lambda: sdk.get_job(batch_id="B1"),
        lambda: sdk.create_record(None, payload, skip_validation=True),
        lambda: sdk.create_record(records_data=payload, skip_validation=True),
        lambda: sdk.create_records_batch(None, payload, skip_validation=True),
        lambda: sdk.create_records_batch(records_data=payload, skip_validation=True),
        lambda: sdk.poll_job(None, "B1"),
        lambda: sdk.poll_job(batch_id="B1"),
        lambda: sdk.poll_jobs(None, ["B1"]),
        lambda: sdk.poll_jobs(batch_ids=["B1"]),
    ]
    for fn in calls:
        with pytest.raises(ConfigurationError):
            await fn()


def test_single_positional_string_rejected_for_string_id_job_methods_sync() -> None:
    """String-ID job methods never guess between study_key and batch_id/item_id."""
    sdk, study_key = _make_sync_sdk()
    with sdk.study_context(study_key):
        with pytest.raises(TypeError, match="item_id"):
            sdk.jobs.get("B1")  # type: ignore[call-overload]
        with pytest.raises(TypeError, match="batch_id"):
            sdk.jobs.poll("B1")  # type: ignore[call-overload]
        with pytest.raises(TypeError, match="batch_id"):
            sdk.get_job("B1")  # type: ignore[call-overload]
        with pytest.raises(TypeError, match="batch_id"):
            sdk.poll_job("B1")  # type: ignore[call-overload]


@pytest.mark.asyncio
async def test_single_positional_string_rejected_for_string_id_job_methods_async() -> None:
    """Async string-ID job methods never guess between study_key and batch_id/item_id."""
    sdk = _make_async_sdk()
    with sdk.study_context(STUDY_KEY):
        with pytest.raises(TypeError, match="item_id"):
            await sdk.jobs.get("B1")  # type: ignore[call-overload]
        with pytest.raises(TypeError, match="batch_id"):
            await sdk.jobs.poll("B1")  # type: ignore[call-overload]
        with pytest.raises(TypeError, match="batch_id"):
            await sdk.get_job("B1")  # type: ignore[call-overload]
        with pytest.raises(TypeError, match="batch_id"):
            await sdk.poll_job("B1")  # type: ignore[call-overload]


def test_context_resolved_study_key_validates_path_segment() -> None:
    """Context-resolved study keys still pass through validate_path_segment."""
    sdk, _ = _make_sync_sdk()
    payload = _sample_record(sdk)
    with sdk.study_context("../traversal"):
        with pytest.raises(PathTraversalValidationError):
            sdk.records.create(records_data=payload, skip_validation=True)
        with pytest.raises(PathTraversalValidationError):
            sdk.jobs.get(item_id="B1")
        with pytest.raises(PathTraversalValidationError):
            sdk.poll_job(batch_id="B1")


def test_studies_endpoint_remains_exempt_from_ambient_study_context() -> None:
    """requires_study_key=False endpoints (studies) are not filtered by ambient study_context."""
    sdk, study_key = _make_sync_sdk()
    baseline = list(sdk.studies.list())
    with sdk.study_context("NON_EXISTENT_AMBIENT_STUDY"):
        inside_ctx = list(sdk.studies.list())
    assert len(inside_ctx) == len(baseline)
    assert any(s.study_key == study_key for s in inside_ctx)


def test_inspect_signature_and_accepts_kwarg_preserved() -> None:
    """Overloaded methods preserve inspect.signature and _accepts_kwarg compatibility."""
    sync_sdk, _ = _make_sync_sdk()
    async_sdk = _make_async_sdk()

    for fn in (
        sync_sdk.jobs.poll,
        sync_sdk.jobs.poll_many,
        sync_sdk.poll_job,
        sync_sdk.poll_jobs,
        async_sdk.jobs.poll,
        async_sdk.jobs.poll_many,
        async_sdk.poll_job,
        async_sdk.poll_jobs,
    ):
        assert _accepts_kwarg(fn, "resolve_results")
        assert "study_key" in inspect.signature(fn).parameters
