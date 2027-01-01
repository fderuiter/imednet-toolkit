"""Unit tests for workflows register subjects."""

from unittest.mock import MagicMock

import pytest

from imednet.models.jobs import Job
from imednet.models.records import RegisterSubjectRequest
from imednet.models.sites import Site
from imednet_workflows.register_subjects import RegisterSubjectsWorkflow


def test_register_subjects_passes_records_correctly() -> None:
    """Test that register subjects passes records correctly."""
    sdk = MagicMock()
    job = Job(jobId="1", batchId="1", state="PROCESSING")
    sdk.create_record.return_value = job
    sdk.get_sites.return_value = [
        Site(studyKey="S", siteId=1, siteName="SITE", siteEnrollmentStatus="Active")
    ]
    wf = RegisterSubjectsWorkflow(sdk)
    req = RegisterSubjectRequest(formKey="F", siteName="SITE")

    result = wf.register_subjects("STUDY", [req], email_notify="test@example.com")

    sdk.get_sites.assert_called_once_with(study_key="STUDY")
    sdk.subjects.get.assert_not_called()
    sdk.create_record.assert_called_once_with(
        study_key="STUDY",
        records_data=[req.model_dump(by_alias=True)],
        email_notify="test@example.com",
    )
    assert result == job


def test_register_subjects_with_polling() -> None:
    """Test that register subjects with polling."""
    sdk = MagicMock()
    job = Job(jobId="1", batchId="BATCH", state="PROCESSING")
    completed_job = Job(jobId="1", batchId="BATCH", state="COMPLETED")
    sdk.create_record.return_value = job
    sdk.poll_job.return_value = completed_job
    sdk.get_sites.return_value = [
        Site(studyKey="S", siteId=1, siteName="SITE", siteEnrollmentStatus="Active")
    ]
    wf = RegisterSubjectsWorkflow(sdk)
    req = RegisterSubjectRequest(formKey="F", siteName="SITE")

    result = wf.register_subjects(
        "STUDY", [req], wait_for_completion=True, timeout=10, poll_interval=1
    )

    sdk.create_record.assert_called_once()
    sdk.poll_job.assert_called_once_with("STUDY", "BATCH", timeout=10, interval=1)
    assert result == completed_job


def test_register_subjects_missing_site() -> None:
    """Test that register subjects missing site."""
    sdk = MagicMock()
    sdk.get_sites.return_value = []
    wf = RegisterSubjectsWorkflow(sdk)
    req = RegisterSubjectRequest(formKey="F", siteName="SITE")

    with pytest.raises(ValueError, match="site 'SITE' not found"):
        wf.register_subjects("STUDY", [req])


def test_register_subjects_missing_site_name() -> None:
    """Test that register subjects missing site name fails model validation."""
    from pydantic import ValidationError as PydanticValidationError

    with pytest.raises(PydanticValidationError, match="site identifier"):
        RegisterSubjectRequest(formKey="F", siteName="")


def test_register_subjects_accepts_enrollment_open_and_rejects_closed_site() -> None:
    """RegisterSubjectsWorkflow accepts 'Enrollment Open' sites and rejects closed sites."""
    sdk = MagicMock()
    job = Job(jobId="1", batchId="B1", state="PROCESSING")
    sdk.create_record.return_value = job
    sdk.get_sites.return_value = [
        Site(
            studyKey="STUDY", siteId=1, siteName="OPEN_SITE", siteEnrollmentStatus="Enrollment Open"
        ),
        Site(
            studyKey="STUDY",
            siteId=2,
            siteName="CLOSED_SITE",
            siteEnrollmentStatus="Enrollment Closed",
        ),
    ]
    sdk.subjects.get.return_value = []
    wf = RegisterSubjectsWorkflow(sdk)

    result = wf.register_subjects(
        "STUDY", [RegisterSubjectRequest(formKey="F", siteName="OPEN_SITE", subjectKey="SUBJ-1")]
    )
    assert result == job

    with pytest.raises(ValueError, match="is not eligible for enrollment"):
        wf.register_subjects(
            "STUDY",
            [RegisterSubjectRequest(formKey="F", siteName="CLOSED_SITE", subjectKey="SUBJ-2")],
        )


def test_register_subjects_skips_soft_deleted_existing_subject_and_filters_active_duplicate() -> (
    None
):
    """Soft-deleted existing subjects do not block re-registration; active duplicates are skipped."""
    from imednet.models.subjects import Subject
    from imednet_workflows.uat.inspector import StudySnapshot

    sdk = MagicMock()
    job = Job(jobId="1", batchId="B2", state="PROCESSING")
    sdk.create_record.return_value = job
    open_site = Site(
        studyKey="STUDY", siteId=1, siteName="OPEN_SITE", siteEnrollmentStatus="Enrollment Open"
    )
    closed_site = Site(
        studyKey="STUDY", siteId=2, siteName="CLOSED_SITE", siteEnrollmentStatus="Enrollment Closed"
    )
    sdk.get_sites.return_value = [open_site, closed_site]

    deleted_subj = Subject(
        studyKey="STUDY", subjectKey="SUBJ-1", deleted=True, subjectStatus="Enrolled"
    )
    sdk.get_subjects.return_value = [deleted_subj]

    wf = RegisterSubjectsWorkflow(sdk)
    summary_deleted = wf.register_subjects_batch(
        "STUDY",
        [{"formKey": "F", "siteName": "OPEN_SITE", "subjectKey": "SUBJ-1"}],
        skip_existing=True,
    )
    assert summary_deleted.skipped_count == 0
    assert sdk.create_record.call_count == 1

    active_subj = Subject(
        studyKey="STUDY", subjectKey="SUBJ-1", deleted=False, subjectStatus="Enrolled"
    )
    sdk.get_subjects.return_value = [active_subj]
    summary_active = wf.register_subjects_batch(
        "STUDY",
        [{"formKey": "F", "siteName": "OPEN_SITE", "subjectKey": "SUBJ-1"}],
        skip_existing=True,
    )
    assert summary_active.skipped_count == 1
    assert sdk.create_record.call_count == 1

    snapshot = StudySnapshot(
        study_key="STUDY",
        sites=[open_site, closed_site],
        forms=[],
        intervals=[],
        variables=[],
        subjects=[deleted_subj, active_subj],
    )
    assert snapshot.active_sites() == [open_site]


@pytest.mark.asyncio
async def test_register_subjects_single_job_guards_and_empty_batch_id_when_waiting() -> None:
    """AC 2 & AC 3: register_subjects guards single-Job inputs and enforces non-empty batchId on wait."""
    from unittest.mock import AsyncMock

    from imednet.datadict import DataDictionary, Form
    from imednet.datadict import Variable as DDVariable
    from imednet.errors import ValidationError
    from imednet.utils.batch_coordinator import BatchSubmissionSummary

    dd = DataDictionary(
        forms=[
            Form(
                formKey="ENROLL",
                formName="Enrollment",
                variables=[DDVariable(variableName="AGE", variableType="Integer", required="Yes")],
            )
        ]
    )
    active_site = Site(studyKey="STUDY", siteId=1, siteName="SITE", siteEnrollmentStatus="Active")

    sdk = MagicMock()
    del sdk.async_create_record
    sdk.get_sites.return_value = [active_site]
    sdk.create_record.return_value = Job(jobId="1", batchId="", state="OPEN")
    wf = RegisterSubjectsWorkflow(sdk, batch_size=2)

    # AC 2: multi-chunk, dry_run=True, empty, and invalid DD raise ValidationError
    with pytest.raises(ValidationError, match="register_subjects_batch"):
        wf.register_subjects(
            "STUDY",
            [
                {"formKey": "ENROLL", "siteName": "SITE", "data": {"AGE": 20}},
                {"formKey": "ENROLL", "siteName": "SITE", "data": {"AGE": 21}},
                {"formKey": "ENROLL", "siteName": "SITE", "data": {"AGE": 22}},
            ],
        )
    with pytest.raises(ValidationError, match="dry_run=True"):
        wf.register_subjects(
            "STUDY",
            [{"formKey": "ENROLL", "siteName": "SITE", "data": {"AGE": 20}}],
            dry_run=True,
        )
    with pytest.raises(ValidationError, match="at least one record"):
        wf.register_subjects("STUDY", [])
    with pytest.raises(ValidationError):
        wf.register_subjects(
            "STUDY",
            [{"formKey": "ENROLL", "siteName": "SITE", "data": {"AGE": "bad"}}],
            schema=dd,
            collect_errors=True,
        )
    sdk.create_record.assert_not_called()

    # AC 3: empty batchId with wait_for_completion=True raises error instead of all_successful=True
    with pytest.raises(ValueError, match="no batch_id received"):
        wf.register_subjects_batch(
            "STUDY",
            [{"formKey": "ENROLL", "siteName": "SITE", "data": {"AGE": 30}}],
            wait_for_completion=True,
        )
    with pytest.raises(ValueError, match="no batch_id received"):
        wf.register_subjects(
            "STUDY",
            [{"formKey": "ENROLL", "siteName": "SITE", "data": {"AGE": 30}}],
            wait_for_completion=True,
        )

    # Even if a BatchSubmissionSummary is constructed with wait_for_completion=True on an OPEN Job,
    # all_successful is False because polling never settled the OPEN Job.
    unpolled_summary = BatchSubmissionSummary(
        study_key="STUDY",
        jobs=[Job(jobId="1", batchId="", state="OPEN")],
        chunk_sizes=[1],
        total_records=1,
        wait_for_completion=True,
    )
    assert unpolled_summary.all_successful is False

    # Async parity for AC 2 & AC 3
    from imednet_workflows.register_subjects import AsyncRegisterSubjectsWorkflow

    async_sdk = MagicMock()
    async_sdk.get_sites = AsyncMock(return_value=[active_site])
    async_sdk.create_record = AsyncMock(return_value=Job(jobId="2", batchId="", state="OPEN"))
    async_wf = AsyncRegisterSubjectsWorkflow(async_sdk, batch_size=2)

    with pytest.raises(ValidationError, match="dry_run=True"):
        await async_wf.register_subjects(
            "STUDY",
            [{"formKey": "ENROLL", "siteName": "SITE", "data": {"AGE": 30}}],
            dry_run=True,
        )
    with pytest.raises(ValueError, match="no batch_id received"):
        await async_wf.register_subjects_batch(
            "STUDY",
            [{"formKey": "ENROLL", "siteName": "SITE", "data": {"AGE": 30}}],
            wait_for_completion=True,
        )


@pytest.mark.asyncio
async def test_register_subjects_workflow_offline_dry_run_skips_sites_and_subjects_reads() -> None:
    """Req 4: RegisterSubjectsWorkflow with dry_run=True and offline DataDictionary makes zero HTTP reads."""
    from unittest.mock import AsyncMock

    from imednet.datadict import DataDictionary

    dd = DataDictionary.model_validate(
        {
            "forms": [
                {
                    "formKey": "F_ENROLL",
                    "variables": [{"variableName": "V_AGE", "variableType": "integer"}],
                }
            ]
        }
    )

    # Sync workflow
    sync_sdk = MagicMock()
    del sync_sdk.async_create_record
    sync_wf = RegisterSubjectsWorkflow(sync_sdk, filter_enrolled=True)
    summary = sync_wf.register_subjects_batch(
        "STUDY",
        [{"formKey": "F_ENROLL", "siteName": "SITE", "subjectKey": "SUB-1", "data": {"V_AGE": 30}}],
        skip_existing=True,
        schema=dd,
        dry_run=True,
        collect_errors=True,
    )
    assert summary.dry_run is True
    assert summary.validation_report is not None
    assert summary.validation_report.is_valid is True
    sync_sdk.get_sites.assert_not_called()
    sync_sdk.get_subjects.assert_not_called()
    sync_sdk.create_record.assert_not_called()

    # Async workflow
    from imednet_workflows.register_subjects import AsyncRegisterSubjectsWorkflow

    async_sdk = MagicMock()
    async_sdk.create_record = AsyncMock()
    async_sdk.get_sites = AsyncMock()
    async_sdk.get_subjects = AsyncMock()
    async_wf = AsyncRegisterSubjectsWorkflow(async_sdk, filter_enrolled=True)
    async_summary = await async_wf.register_subjects_batch(
        "STUDY",
        [{"formKey": "F_ENROLL", "siteId": 101, "subjectKey": "SUB-2", "data": {"V_AGE": 44}}],
        skip_existing=True,
        schema=dd,
        dry_run=True,
        collect_errors=True,
    )
    assert async_summary.dry_run is True
    assert async_summary.validation_report is not None
    assert async_summary.validation_report.is_valid is True
    async_sdk.get_sites.assert_not_called()
    async_sdk.get_subjects.assert_not_called()
    async_sdk.create_record.assert_not_called()


def test_build_candidate_subject_filter_chunks_dedup_escaping_and_chunking() -> None:
    """Helper extracts unique keys, escapes special chars, omits deleted=False, and chunks by 50."""
    from imednet.spi.utils import (
        DEFAULT_SUBJECT_FILTER_CHUNK_SIZE,
        build_candidate_subject_filter_chunks,
    )
    from imednet.utils.enrollment import normalize_subject_registration_inputs
    from imednet.utils.filters import validate_filter_syntax

    assert DEFAULT_SUBJECT_FILTER_CHUNK_SIZE == 50

    # Keyless rows produce an empty list
    keyless_pairs = normalize_subject_registration_inputs(
        [
            {"formKey": "F", "siteName": "SITE", "data": {"V_AGE": 30}},
            RegisterSubjectRequest(formKey="F", siteName="SITE", data={"V_AGE": 31}),
        ]
    )
    assert build_candidate_subject_filter_chunks(keyless_pairs) == []

    # Invalid chunk_size fails fast
    with pytest.raises(ValueError, match="chunk_size must be a positive integer"):
        build_candidate_subject_filter_chunks(keyless_pairs, chunk_size=0)

    # Deduplication, RegisterSubjectRequest.data SUBJID / custom field, and special characters
    special_pairs = normalize_subject_registration_inputs(
        [
            {"formKey": "F", "siteName": "SITE", "subjectKey": "SUB 1"},
            {"formKey": "F", "siteName": "SITE", "subjectKey": "SUB 1"},  # duplicate
            {"formKey": "F", "siteName": "SITE", "subjectOid": 'OID,"2"'},
            RegisterSubjectRequest(
                formKey="F",
                siteName="SITE",
                data={"CUSTOM_ID": "SUB,3"},
            ),
        ]
    )
    chunks = build_candidate_subject_filter_chunks(
        special_pairs,
        subject_key_field="CUSTOM_ID",
    )
    assert len(chunks) == 1
    filter_expr = chunks[0]
    validate_filter_syntax(filter_expr)
    assert "deleted" not in filter_expr
    assert (
        filter_expr == 'subjectKey=="SUB 1",subjectKey=="OID,\\"2\\"",subjectKey=="SUB,3",'
        'subjectOid=="SUB 1",subjectOid=="OID,\\"2\\"",subjectOid=="SUB,3"'
    )

    # Large key list splits into bounded chunks (50, 50, 5)
    large_pairs = normalize_subject_registration_inputs(
        [{"formKey": "F", "siteName": "SITE", "subjectKey": f"SUB-{i:03d}"} for i in range(105)]
    )
    large_chunks = build_candidate_subject_filter_chunks(large_pairs)
    assert len(large_chunks) == 3
    for chunk in large_chunks:
        validate_filter_syntax(chunk)
        assert ";" not in chunk
    assert large_chunks[0].count("subjectKey==") == 50
    assert large_chunks[0].count("subjectOid==") == 50
    assert large_chunks[1].count("subjectKey==") == 50
    assert large_chunks[2].count("subjectKey==") == 5
    assert large_chunks[2].count("subjectOid==") == 5


@pytest.mark.asyncio
async def test_async_register_subjects_preflight_runs_sites_and_filtered_subjects_concurrently() -> (
    None
):
    """AsyncRegisterSubjectsWorkflow awaits get_sites and filtered get_subjects concurrently."""
    import asyncio
    from unittest.mock import AsyncMock

    from imednet.models.subjects import Subject
    from imednet_workflows.register_subjects import AsyncRegisterSubjectsWorkflow

    active_site = Site(studyKey="STUDY", siteId=1, siteName="SITE", siteEnrollmentStatus="Active")
    sites_started = asyncio.Event()
    subjects_started = asyncio.Event()
    observed_filters: list[str] = []

    async def _fake_get_sites(*, study_key: str) -> list[Site]:
        assert study_key == "STUDY"
        sites_started.set()
        await asyncio.wait_for(subjects_started.wait(), timeout=2.0)
        return [active_site]

    async def _fake_get_subjects(*, study_key: str, **filters: object) -> list[Subject]:
        assert study_key == "STUDY"
        raw_filter = filters.get("filter")
        assert isinstance(raw_filter, str)
        observed_filters.append(raw_filter)
        subjects_started.set()
        await asyncio.wait_for(sites_started.wait(), timeout=2.0)
        return [
            Subject(
                studyKey="STUDY",
                subjectKey="EXISTING-KEY",
                subjectOid="OID-EXISTING",
                deleted=False,
                subjectStatus="Enrolled",
            ),
            Subject(
                studyKey="STUDY",
                subjectKey="DELETED-KEY",
                deleted=True,
                subjectStatus="Enrolled",
            ),
        ]

    async_sdk = MagicMock()
    async_sdk.get_sites = AsyncMock(side_effect=_fake_get_sites)
    async_sdk.get_subjects = AsyncMock(side_effect=_fake_get_subjects)
    async_sdk.create_record = AsyncMock(return_value=Job(jobId="1", batchId="B1", state="QUEUED"))

    wf = AsyncRegisterSubjectsWorkflow(async_sdk)
    summary = await wf.register_subjects_batch(
        "STUDY",
        [
            {"formKey": "F", "siteName": "SITE", "subjectOid": "OID-EXISTING"},
            {"formKey": "F", "siteName": "SITE", "subjectKey": "DELETED-KEY"},
            {"formKey": "F", "siteName": "SITE", "subjectKey": 'NEW "1",A'},
        ],
        skip_existing=True,
    )

    assert summary.skipped_count == 1
    assert summary.total_records == 2
    assert len(observed_filters) == 1
    assert (
        observed_filters[0]
        == 'subjectKey==OID-EXISTING,subjectKey==DELETED-KEY,subjectKey=="NEW \\"1\\",A",'
        'subjectOid==OID-EXISTING,subjectOid==DELETED-KEY,subjectOid=="NEW \\"1\\",A"'
    )


@pytest.mark.asyncio
async def test_register_subjects_keyless_batch_skips_get_subjects_and_large_batch_chunks() -> None:
    """Keyless batches skip get_subjects completely; >50 keys issue chunked filtered calls."""
    from unittest.mock import AsyncMock

    from imednet.models.subjects import Subject
    from imednet_workflows.register_subjects import AsyncRegisterSubjectsWorkflow

    active_site = Site(studyKey="STUDY", siteId=1, siteName="SITE", siteEnrollmentStatus="Active")

    # 1. Sync keyless batch skips get_subjects
    sync_sdk = MagicMock()
    del sync_sdk.async_create_record
    sync_sdk.get_sites.return_value = [active_site]
    sync_sdk.create_record.return_value = Job(jobId="1", batchId="B1", state="QUEUED")
    sync_wf = RegisterSubjectsWorkflow(sync_sdk, filter_enrolled=True)
    sync_summary = sync_wf.register_subjects_batch(
        "STUDY",
        [{"formKey": "F", "siteName": "SITE", "data": {"V_AGE": 25}}],
        skip_existing=True,
    )
    assert sync_summary.total_records == 1
    assert sync_summary.skipped_count == 0
    sync_sdk.get_sites.assert_called_once_with(study_key="STUDY")
    sync_sdk.get_subjects.assert_not_called()

    # 2. Async keyless batch skips get_subjects
    async_sdk = MagicMock()
    async_sdk.get_sites = AsyncMock(return_value=[active_site])
    async_sdk.get_subjects = AsyncMock(return_value=[])
    async_sdk.create_record = AsyncMock(return_value=Job(jobId="2", batchId="B2", state="QUEUED"))
    async_wf = AsyncRegisterSubjectsWorkflow(async_sdk, filter_enrolled=True)
    async_summary = await async_wf.register_subjects_batch(
        "STUDY",
        [{"formKey": "F", "siteName": "SITE", "data": {"V_AGE": 26}}],
        skip_existing=True,
    )
    assert async_summary.total_records == 1
    assert async_summary.skipped_count == 0
    async_sdk.get_subjects.assert_not_called()

    # 3. Large batch (>50 keys) issues chunked get_subjects calls and merges matches across chunks
    chunk_filters: list[str] = []

    async def _chunked_get_subjects(*, study_key: str, **filters: object) -> list[Subject]:
        assert study_key == "STUDY"
        flt = filters["filter"]
        assert isinstance(flt, str)
        chunk_filters.append(flt)
        if "SUB-000" in flt:
            return [Subject(studyKey="STUDY", subjectKey="SUB-000", deleted=False)]
        if "SUB-104" in flt:
            return [Subject(studyKey="STUDY", subjectOid="SUB-104", deleted=False)]
        return []

    async_sdk.get_subjects = AsyncMock(side_effect=_chunked_get_subjects)
    large_batch = [
        {"formKey": "F", "siteName": "SITE", "subjectKey": f"SUB-{i:03d}"} for i in range(105)
    ]
    large_summary = await async_wf.register_subjects_batch(
        "STUDY",
        large_batch,
        skip_existing=True,
        chunk_size=200,
    )
    assert len(chunk_filters) == 3
    assert large_summary.skipped_count == 2
    assert large_summary.total_records == 103
