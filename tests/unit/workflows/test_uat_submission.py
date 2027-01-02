"""Unit tests for BulkRecordSubmissionWorkflow."""

from datetime import datetime, timezone
from typing import Any
from unittest.mock import MagicMock

import pytest

from imednet.spi.models import Job, JobStatus, Subject, SubjectKeyword
from imednet.spi.utils import JobTimeoutError
from imednet_workflows.uat import (
    BatchSubmission,
    BulkRecordSubmissionWorkflow,
    BulkSubmissionError,
    GeneratedRecordSet,
    RecordTestType,
    SubmissionResult,
)


@pytest.fixture
def mock_sdk():
    """Fixture to provide a mocked SDK facade."""
    return MagicMock()


def test_submission_result_properties():
    """Test the properties of SubmissionResult model."""
    job1 = Job(batch_id="batch1", state="COMPLETED")
    job2 = Job(batch_id="batch2", state="COMPLETED")

    result = SubmissionResult(
        study_key="test_study",
        started_at=datetime.now(timezone.utc),
        registration_batches=[BatchSubmission(phase="registration", record_count=2, job=job1)],
        data_batches=[BatchSubmission(phase="data", record_count=3, job=job2)],
    )

    assert result.total_records_submitted == 5
    assert result.all_batch_ids == ["batch1", "batch2"]
    assert len(result.all_batches) == 2


def test_chunk_payloads():
    """Test the payload chunking logic."""
    workflow = BulkRecordSubmissionWorkflow(MagicMock(), batch_size=2)
    payloads = [{"a": 1}, {"b": 2}, {"c": 3}]
    chunks = list(workflow._chunk_payloads(payloads))

    assert len(chunks) == 2
    assert len(chunks[0]) == 2
    assert len(chunks[1]) == 1


def test_phase1_only(mock_sdk):
    """Test submission with only phase 1 (registration) records."""
    workflow = BulkRecordSubmissionWorkflow(mock_sdk, skip_existing_subjects=False)
    mock_sdk.create_record.return_value = Job(batch_id="job1", state="PENDING")
    mock_sdk.get_job.return_value = JobStatus(batch_id="job1", state="COMPLETED")

    rs = GeneratedRecordSet(
        form_key="REG",
        form_name="Registration",
        test_type=RecordTestType.REGISTER_SUBJECT,
        payloads=[{"data": 1}],
        subject_keys=["S1"],
    )

    result = workflow.submit("study1", [rs])

    assert len(result.registration_batches) == 1
    assert len(result.data_batches) == 0
    assert result.registration_batches[0].record_count == 1
    mock_sdk.create_record.assert_called_once()


def test_phase2_only(mock_sdk):
    """Test submission with only phase 2 (data) records."""
    workflow = BulkRecordSubmissionWorkflow(mock_sdk, await_registration=False)
    mock_sdk.create_record.return_value = Job(batch_id="job2", state="PENDING")

    rs = GeneratedRecordSet(
        form_key="DATA",
        form_name="Data Form",
        test_type=RecordTestType.UPDATE_SCHEDULED_RECORD,
        payloads=[{"data": 2}],
        subject_keys=["S1"],
    )

    result = workflow.submit("study1", [rs])

    assert len(result.registration_batches) == 0
    assert len(result.data_batches) == 1
    mock_sdk.create_record.assert_called_once()


def test_full_two_phase_flow(mock_sdk):
    """Test the complete two-phase submission flow."""
    workflow = BulkRecordSubmissionWorkflow(mock_sdk, skip_existing_subjects=False)

    # Mock Phase 1 call
    job1 = Job(batch_id="job1", state="PENDING")
    # Mock Phase 2 call
    job2 = Job(batch_id="job2", state="PENDING")

    mock_sdk.create_record.side_effect = [job1, job2]

    # Mock polling for Phase 1
    mock_sdk.get_job.return_value = JobStatus(batch_id="job1", state="COMPLETED")

    rs1 = GeneratedRecordSet(
        form_key="REG",
        form_name="Registration",
        test_type=RecordTestType.REGISTER_SUBJECT,
        payloads=[{"data": 1}],
        subject_keys=["S1"],
    )
    rs2 = GeneratedRecordSet(
        form_key="DATA",
        form_name="Data Form",
        test_type=RecordTestType.UPDATE_SCHEDULED_RECORD,
        payloads=[{"data": 2}],
        subject_keys=["S1"],
    )

    result = workflow.submit("study1", [rs1, rs2])

    assert len(result.registration_batches) == 1
    assert len(result.data_batches) == 1
    assert mock_sdk.create_record.call_count == 2
    mock_sdk.get_job.assert_called_with("study1", "job1")


def test_bulk_submission_error_on_phase1_failure(mock_sdk):
    """Test that BulkSubmissionError is raised when phase 1 fails."""
    workflow = BulkRecordSubmissionWorkflow(mock_sdk, skip_existing_subjects=False)

    job1 = Job(batch_id="job1", state="PENDING")
    mock_sdk.create_record.return_value = job1

    # Mock polling failure
    mock_sdk.get_job.return_value = JobStatus(batch_id="job1", state="FAILED")

    rs1 = GeneratedRecordSet(
        form_key="REG",
        form_name="Registration",
        test_type=RecordTestType.REGISTER_SUBJECT,
        payloads=[{"data": 1}],
        subject_keys=["S1"],
    )

    with pytest.raises(BulkSubmissionError) as excinfo:
        workflow.submit("study1", [rs1])

    assert "1 registration batches failed" in str(excinfo.value)
    assert len(excinfo.value.failed_batches) == 1


def test_batch_size_logic(mock_sdk):
    """Test that payloads are correctly batched according to batch_size."""
    workflow = BulkRecordSubmissionWorkflow(mock_sdk, batch_size=2)
    mock_sdk.create_record.return_value = Job(batch_id="job", state="PENDING")

    rs = GeneratedRecordSet(
        form_key="DATA",
        form_name="Data Form",
        test_type=RecordTestType.CREATE_NEW_RECORD,
        payloads=[{"d": 1}, {"d": 2}, {"d": 3}],
        subject_keys=["S1", "S2", "S3"],
    )

    result = workflow.submit("study1", [rs])

    assert len(result.data_batches) == 2
    assert result.data_batches[0].record_count == 2
    assert result.data_batches[1].record_count == 1
    assert mock_sdk.create_record.call_count == 2


def test_skip_existing_subjects_true(mock_sdk):
    """Test that existing UAT-tagged subjects are skipped during phase 1."""
    workflow = BulkRecordSubmissionWorkflow(mock_sdk, skip_existing_subjects=True)

    tagged_subj = Subject(
        subjectKey="S1",
        deleted=False,
        keywords=[SubjectKeyword(keywordKey="UAT", keywordName="User Acceptance Testing")],
    )
    untagged_subj = Subject(
        subjectKey="S2",
        deleted=False,
        keywords=[SubjectKeyword(keywordKey="PROD", keywordName="Production")],
    )
    mock_sdk.get_subjects.return_value = [tagged_subj, untagged_subj]

    rs = GeneratedRecordSet(
        form_key="REG",
        form_name="Registration",
        test_type=RecordTestType.REGISTER_SUBJECT,
        payloads=[{"data": "for S1"}],
        subject_keys=["S1"],
    )

    result = workflow.submit("study1", [rs])

    assert len(result.registration_batches) == 0
    assert "REG" in result.skipped_forms
    mock_sdk.get_subjects.assert_called_once_with("study1", deleted=False)
    mock_sdk.create_record.assert_not_called()


def test_skip_existing_subjects_false(mock_sdk):
    """Test that registration is attempted even if subjects exist when skip_existing_subjects=False."""
    workflow = BulkRecordSubmissionWorkflow(mock_sdk, skip_existing_subjects=False)
    mock_sdk.create_record.return_value = Job(batch_id="job1", state="PENDING")
    mock_sdk.get_job.return_value = JobStatus(batch_id="job1", state="COMPLETED")

    rs = GeneratedRecordSet(
        form_key="REG",
        form_name="Registration",
        test_type=RecordTestType.REGISTER_SUBJECT,
        payloads=[{"data": "for S1"}],
        subject_keys=["S1"],
    )

    result = workflow.submit("study1", [rs])

    assert len(result.registration_batches) == 1
    mock_sdk.get_subjects.assert_not_called()
    mock_sdk.create_record.assert_called_once()


def test_concurrent_registration_polling_multi_batch_success(mock_sdk):
    """Test concurrent polling across multiple registration batches succeeding."""
    workflow = BulkRecordSubmissionWorkflow(mock_sdk, skip_existing_subjects=False)

    job1 = Job(batch_id="reg_job_1", state="PENDING")
    job2 = Job(batch_id="reg_job_2", state="PENDING")
    mock_sdk.create_record.side_effect = [job1, job2]

    def mock_get_job(study_key, batch_id):
        return JobStatus(batch_id=batch_id, state="COMPLETED")

    mock_sdk.get_job.side_effect = mock_get_job

    rs1 = GeneratedRecordSet(
        form_key="REG1",
        form_name="Registration 1",
        test_type=RecordTestType.REGISTER_SUBJECT,
        payloads=[{"data": 1}],
        subject_keys=["S1"],
    )
    rs2 = GeneratedRecordSet(
        form_key="REG2",
        form_name="Registration 2",
        test_type=RecordTestType.REGISTER_SUBJECT,
        payloads=[{"data": 2}],
        subject_keys=["S2"],
    )

    result = workflow.submit("study1", [rs1, rs2])

    assert len(result.registration_batches) == 2
    assert result.registration_batches[0].job.state == "COMPLETED"
    assert result.registration_batches[1].job.state == "COMPLETED"
    assert mock_sdk.get_job.call_count == 2


def test_concurrent_registration_polling_partial_failure(mock_sdk):
    """Test concurrent polling with one batch succeeding and one batch failing."""
    workflow = BulkRecordSubmissionWorkflow(mock_sdk, skip_existing_subjects=False)

    job1 = Job(batch_id="reg_job_1", state="PENDING")
    job2 = Job(batch_id="reg_job_2", state="PENDING")
    mock_sdk.create_record.side_effect = [job1, job2]

    def mock_get_job(study_key, batch_id):
        if batch_id == "reg_job_1":
            return JobStatus(batch_id="reg_job_1", state="COMPLETED")
        return JobStatus(batch_id="reg_job_2", state="FAILED")

    mock_sdk.get_job.side_effect = mock_get_job

    rs1 = GeneratedRecordSet(
        form_key="REG1",
        form_name="Registration 1",
        test_type=RecordTestType.REGISTER_SUBJECT,
        payloads=[{"data": 1}],
        subject_keys=["S1"],
    )
    rs2 = GeneratedRecordSet(
        form_key="REG2",
        form_name="Registration 2",
        test_type=RecordTestType.REGISTER_SUBJECT,
        payloads=[{"data": 2}],
        subject_keys=["S2"],
    )

    with pytest.raises(BulkSubmissionError) as excinfo:
        workflow.submit("study1", [rs1, rs2])

    assert "1 registration batches failed." in str(excinfo.value)
    assert len(excinfo.value.failed_batches) == 1
    assert excinfo.value.failed_batches[0].job.batch_id == "reg_job_2"
    assert excinfo.value.failed_batches[0].job.state == "FAILED"
    assert job1.state == "COMPLETED"


def test_concurrent_registration_polling_timeout(mock_sdk):
    """Test concurrent polling when a batch times out."""
    workflow = BulkRecordSubmissionWorkflow(
        mock_sdk,
        skip_existing_subjects=False,
        registration_timeout=0.0,
    )

    job1 = Job(batch_id="reg_job_1", state="PENDING")
    mock_sdk.create_record.return_value = job1
    mock_sdk.get_job.return_value = JobStatus(batch_id="reg_job_1", state="PENDING")

    rs = GeneratedRecordSet(
        form_key="REG",
        form_name="Registration",
        test_type=RecordTestType.REGISTER_SUBJECT,
        payloads=[{"data": 1}],
        subject_keys=["S1"],
    )

    with pytest.raises(BulkSubmissionError) as excinfo:
        workflow.submit("study1", [rs])

    assert "1 registration batches failed." in str(excinfo.value)
    assert len(excinfo.value.failed_batches) == 1
    assert excinfo.value.failed_batches[0].job.batch_id == "reg_job_1"
    assert excinfo.value.failed_batches[0].job.state == "TIMEOUT"


def test_concurrent_registration_polling_multi_batch_mixed_failures(mock_sdk):
    """Test concurrent polling with multiple failures including a timeout and a failed job."""
    workflow = BulkRecordSubmissionWorkflow(mock_sdk, skip_existing_subjects=False)

    job1 = Job(batch_id="reg_job_1", state="PENDING")
    job2 = Job(batch_id="reg_job_2", state="PENDING")
    job3 = Job(batch_id="reg_job_3", state="PENDING")
    mock_sdk.create_record.side_effect = [job1, job2, job3]

    def mock_get_job(study_key, batch_id):
        if batch_id == "reg_job_1":
            return JobStatus(batch_id="reg_job_1", state="COMPLETED")
        if batch_id == "reg_job_2":
            return JobStatus(batch_id="reg_job_2", state="FAILED")
        raise JobTimeoutError("Simulated timeout")

    mock_sdk.get_job.side_effect = mock_get_job

    rs1 = GeneratedRecordSet(
        form_key="REG1",
        form_name="Registration 1",
        test_type=RecordTestType.REGISTER_SUBJECT,
        payloads=[{"data": 1}],
        subject_keys=["S1"],
    )
    rs2 = GeneratedRecordSet(
        form_key="REG2",
        form_name="Registration 2",
        test_type=RecordTestType.REGISTER_SUBJECT,
        payloads=[{"data": 2}],
        subject_keys=["S2"],
    )
    rs3 = GeneratedRecordSet(
        form_key="REG3",
        form_name="Registration 3",
        test_type=RecordTestType.REGISTER_SUBJECT,
        payloads=[{"data": 3}],
        subject_keys=["S3"],
    )

    with pytest.raises(BulkSubmissionError) as excinfo:
        workflow.submit("study1", [rs1, rs2, rs3])

    assert "2 registration batches failed." in str(excinfo.value)
    assert len(excinfo.value.failed_batches) == 2
    failed_ids = {b.job.batch_id for b in excinfo.value.failed_batches}
    assert failed_ids == {"reg_job_2", "reg_job_3"}
    assert job1.state == "COMPLETED"
    assert job2.state == "FAILED"
    assert job3.state == "TIMEOUT"


def test_concurrent_registration_polling_skips_empty_batch_ids(mock_sdk):
    """Test that batches with missing or empty batch_id are not polled."""
    workflow = BulkRecordSubmissionWorkflow(mock_sdk, skip_existing_subjects=False)

    batch_none = BatchSubmission(
        phase="registration",
        record_count=1,
        job=Job(batch_id=None, state="PENDING"),
    )
    batch_empty = BatchSubmission(
        phase="registration",
        record_count=1,
        job=Job(batch_id="", state="PENDING"),
    )
    batch_valid = BatchSubmission(
        phase="registration",
        record_count=1,
        job=Job(batch_id="valid_job", state="PENDING"),
    )

    mock_sdk.get_job.return_value = JobStatus(batch_id="valid_job", state="COMPLETED")

    workflow._poll_and_validate_registration_batches(
        "study1", [batch_none, batch_empty, batch_valid]
    )

    mock_sdk.get_job.assert_called_once_with("study1", "valid_job")
    assert batch_valid.job.state == "COMPLETED"


def test_submission_phase_lifecycle_success(mock_sdk):
    """Test BulkRecordSubmissionWorkflow transitions through REGISTRATION -> AWAITING -> DATA -> COMPLETED."""
    from imednet_workflows.uat.submission import SubmissionPhase

    workflow = BulkRecordSubmissionWorkflow(mock_sdk, skip_existing_subjects=False)
    assert workflow.phase == SubmissionPhase.PENDING

    mock_sdk.create_record.side_effect = [
        Job(batch_id="reg_1", state="PENDING"),
        Job(batch_id="data_1", state="PENDING"),
    ]
    mock_sdk.get_job.return_value = JobStatus(batch_id="reg_1", state="COMPLETED")

    rs_reg = GeneratedRecordSet(
        form_key="REG",
        form_name="Registration",
        test_type=RecordTestType.REGISTER_SUBJECT,
        payloads=[{"data": 1}],
        subject_keys=["S1"],
    )
    rs_data = GeneratedRecordSet(
        form_key="DATA",
        form_name="Data Form",
        test_type=RecordTestType.UPDATE_SCHEDULED_RECORD,
        payloads=[{"data": 2}],
        subject_keys=["S1"],
    )

    result = workflow.submit("study1", [rs_reg, rs_data])
    assert workflow.phase == SubmissionPhase.COMPLETED
    assert len(result.registration_batches) == 1
    assert len(result.data_batches) == 1


def test_submission_phase_lifecycle_without_await(mock_sdk):
    """Test when await_registration=False, workflow skips awaiting and completes DATA."""
    from imednet_workflows.uat.submission import SubmissionPhase

    workflow = BulkRecordSubmissionWorkflow(
        mock_sdk,
        await_registration=False,
        skip_existing_subjects=False,
    )
    assert workflow.phase == SubmissionPhase.PENDING

    mock_sdk.create_record.return_value = Job(batch_id="job", state="PENDING")

    rs = GeneratedRecordSet(
        form_key="REG",
        form_name="Registration",
        test_type=RecordTestType.REGISTER_SUBJECT,
        payloads=[{"data": 1}],
        subject_keys=["S1"],
    )

    workflow.submit("study1", [rs])
    assert workflow.phase == SubmissionPhase.COMPLETED
    mock_sdk.get_job.assert_not_called()


def test_submission_phase_lifecycle_on_failure(mock_sdk):
    """Test workflow phase is marked FAILED when registration polling fails."""
    from imednet_workflows.uat.submission import SubmissionPhase

    workflow = BulkRecordSubmissionWorkflow(mock_sdk, skip_existing_subjects=False)
    mock_sdk.create_record.return_value = Job(batch_id="reg_1", state="PENDING")
    mock_sdk.get_job.return_value = JobStatus(batch_id="reg_1", state="FAILED")

    rs = GeneratedRecordSet(
        form_key="REG",
        form_name="Registration",
        test_type=RecordTestType.REGISTER_SUBJECT,
        payloads=[{"data": 1}],
        subject_keys=["S1"],
    )

    with pytest.raises(BulkSubmissionError):
        workflow.submit("study1", [rs])

    assert workflow.phase == SubmissionPhase.FAILED


def test_submission_poller_uses_job_transition_to_and_job_state(mock_sdk):
    """Verify Job.transition_to is invoked and sets JobState enum values."""
    from unittest.mock import patch

    from imednet.spi.models import JobState

    workflow = BulkRecordSubmissionWorkflow(mock_sdk, skip_existing_subjects=False)

    real_job = Job(batch_id="job_spy", state="PENDING")
    batch = BatchSubmission(phase="registration", record_count=1, job=real_job)

    mock_sdk.get_job.return_value = JobStatus(batch_id="job_spy", state="COMPLETED")

    with patch.object(
        Job, "transition_to", autospec=True, wraps=Job.transition_to
    ) as mock_transition:
        workflow._poll_and_validate_registration_batches("study1", [batch])
        mock_transition.assert_called_once_with(real_job, JobState.COMPLETED)

    assert batch.job.state == JobState.COMPLETED
    assert isinstance(batch.job.state, JobState)
    assert batch.job.is_successful is True


def test_submission_poller_rejects_illegal_job_transition(mock_sdk):
    """Verify that attempting an illegal transition on Job raises InvalidJobTransitionError."""
    from imednet.models.jobs import InvalidJobTransitionError

    workflow = BulkRecordSubmissionWorkflow(mock_sdk, skip_existing_subjects=False)

    # Job is already terminal COMPLETED
    job = Job(batch_id="job_completed", state="COMPLETED")
    batch = BatchSubmission(phase="registration", record_count=1, job=job)

    # Poller returns FAILED, which is an illegal transition from COMPLETED
    mock_sdk.get_job.return_value = JobStatus(batch_id="job_completed", state="FAILED")

    with pytest.raises(InvalidJobTransitionError):
        workflow._poll_and_validate_registration_batches("study1", [batch])


def test_omitted_subject_keys_fails_closed_instead_of_taking_preexisting_subjects(mock_sdk):
    """Pre-existing study subjects never receive Phase 2 records when job results omit subjectKey."""
    from imednet_workflows.uat.submission import SubmissionPhase

    workflow = BulkRecordSubmissionWorkflow(mock_sdk, skip_existing_subjects=False)
    mock_sdk.create_record.return_value = Job(batch_id="reg_1", state="PENDING")
    mock_sdk.get_job.return_value = JobStatus(
        batch_id="reg_1",
        state="COMPLETED",
        results={"status": "Completed"},
    )
    mock_sdk.get_subjects.return_value = [
        Subject(subject_id=1, subject_key="PRE-001", site_name="Site1"),
        Subject(subject_id=2, subject_key="PRE-002", site_name="Site1"),
    ]
    mock_sdk.get_records.return_value = []

    rs_reg = GeneratedRecordSet(
        form_key="REG",
        form_name="Registration",
        test_type=RecordTestType.REGISTER_SUBJECT,
        payloads=[{"formKey": "REG", "siteName": "Site1", "data": {"DEM_INIT": "NEWVAL"}}],
        subject_keys=["UAT-TEST-001"],
    )
    rs_data = GeneratedRecordSet(
        form_key="VIS",
        form_name="Visit",
        test_type=RecordTestType.CREATE_NEW_RECORD,
        payloads=[{"formKey": "VIS", "subjectKey": "UAT-TEST-001", "data": {"BP": "120"}}],
        subject_keys=["UAT-TEST-001"],
    )

    with pytest.raises(BulkSubmissionError, match="correlate"):
        workflow.submit("study1", [rs_reg, rs_data])

    assert workflow.phase == SubmissionPhase.FAILED
    # Only the single Phase 1 call occurred; Phase 2 never wrote to PRE-001 or PRE-002
    assert mock_sdk.create_record.call_count == 1


def test_omitted_subject_keys_correlates_by_record_id_and_ignores_concurrent_and_preexisting(
    mock_sdk,
):
    """When results omit subjectKey but include recordId, only this batch's records are matched."""
    from imednet.models.records import Record

    workflow = BulkRecordSubmissionWorkflow(mock_sdk, skip_existing_subjects=False)
    submitted_calls = []

    def create_record_side_effect(study_key, payloads, email_notify=None):
        submitted_calls.append(payloads)
        idx = len(submitted_calls)
        return Job(batch_id=f"batch_{idx}", state="PENDING")

    mock_sdk.create_record.side_effect = create_record_side_effect
    mock_sdk.get_job.return_value = JobStatus(
        batch_id="batch_1",
        state="COMPLETED",
        results=[{"recordId": 502, "status": "SUCCESS"}],
    )
    subjects_state = [Subject(subject_id=10, subject_key="PRE-001", site_name="Site1")]

    def get_subjects_side_effect(_study_key, **_kwargs):
        if len(submitted_calls) == 0:
            return list(subjects_state)
        return [
            *subjects_state,
            Subject(subject_id=11, subject_key="OUR-SUBJ-502", site_name="Site1"),
            Subject(subject_id=12, subject_key="CONCURRENT-999", site_name="Site1"),
        ]

    mock_sdk.get_subjects.side_effect = get_subjects_side_effect
    mock_sdk.get_records.return_value = [
        Record(
            record_id=501,
            form_key="REG",
            subject_key="PRE-001",
            record_data={"DEM_INIT": "ALPHA"},
        ),
        Record(
            record_id=502,
            form_key="REG",
            subject_key="OUR-SUBJ-502",
            record_data={"DEM_INIT": "ALPHA"},
        ),
        Record(
            record_id=503,
            form_key="REG",
            subject_key="CONCURRENT-999",
            record_data={"DEM_INIT": "ALPHA"},
        ),
    ]

    rs_reg = GeneratedRecordSet(
        form_key="REG",
        form_name="Registration",
        test_type=RecordTestType.REGISTER_SUBJECT,
        payloads=[{"formKey": "REG", "siteName": "Site1", "data": {"DEM_INIT": "ALPHA"}}],
        subject_keys=["UAT-TEST-001"],
    )
    rs_data = GeneratedRecordSet(
        form_key="VIS",
        form_name="Visit",
        test_type=RecordTestType.CREATE_NEW_RECORD,
        payloads=[{"formKey": "VIS", "subjectKey": "UAT-TEST-001", "data": {"BP": "120"}}],
        subject_keys=["UAT-TEST-001"],
    )

    result = workflow.submit("study1", [rs_reg, rs_data])
    assert result.enrolled_subject_keys == ["OUR-SUBJ-502"]
    assert len(submitted_calls) == 2
    assert [p["subjectKey"] for p in submitted_calls[1]] == ["OUR-SUBJ-502"]


def test_omitted_identifiers_ambiguous_concurrent_registration_fails_closed(mock_sdk):
    """Indistinguishable concurrent registration fails closed without writing Phase 2 records."""
    from imednet.models.records import Record
    from imednet_workflows.uat.submission import SubmissionPhase

    workflow = BulkRecordSubmissionWorkflow(mock_sdk, skip_existing_subjects=False)
    submitted_calls = []

    def create_record_side_effect(study_key, payloads, email_notify=None):
        submitted_calls.append(payloads)
        return Job(batch_id=f"b{len(submitted_calls)}", state="PENDING")

    mock_sdk.create_record.side_effect = create_record_side_effect
    mock_sdk.get_job.return_value = JobStatus(
        batch_id="b1",
        state="COMPLETED",
        results=[{"status": "SUCCESS"}],
    )
    mock_sdk.get_subjects.side_effect = [
        [Subject(subject_id=1, subject_key="PRE-001", site_name="Site1")],
        [
            Subject(subject_id=1, subject_key="PRE-001", site_name="Site1"),
            Subject(subject_id=2, subject_key="SUBJ-A", site_name="Site1"),
            Subject(subject_id=3, subject_key="SUBJ-B", site_name="Site1"),
        ],
    ]
    # Both SUBJ-A (ours) and SUBJ-B (concurrent batch) have identical registration data
    mock_sdk.get_records.return_value = [
        Record(record_id=201, form_key="REG", subject_key="SUBJ-A", record_data={"V": "SAME"}),
        Record(record_id=202, form_key="REG", subject_key="SUBJ-B", record_data={"V": "SAME"}),
    ]

    rs_reg = GeneratedRecordSet(
        form_key="REG",
        form_name="Registration",
        test_type=RecordTestType.REGISTER_SUBJECT,
        payloads=[{"formKey": "REG", "siteName": "Site1", "data": {"V": "SAME"}}],
        subject_keys=["UAT-TEST-001"],
    )
    rs_data = GeneratedRecordSet(
        form_key="VIS",
        form_name="Visit",
        test_type=RecordTestType.CREATE_NEW_RECORD,
        payloads=[{"formKey": "VIS", "subjectKey": "UAT-TEST-001", "data": {"BP": "120"}}],
        subject_keys=["UAT-TEST-001"],
    )

    with pytest.raises(BulkSubmissionError, match="Ambiguous"):
        workflow.submit("study1", [rs_reg, rs_data])

    assert workflow.phase == SubmissionPhase.FAILED
    assert len(submitted_calls) == 1


def test_correlates_by_subject_id_and_rejects_preexisting_or_duplicate_results(mock_sdk):
    """Correlates via subjectId/subjectOid and rejects pre-existing or duplicate keys."""
    from imednet_workflows.uat.submission import SubmissionPhase

    # 1. Valid subjectId lookup from nested dict results={"subjects": [...]}
    workflow = BulkRecordSubmissionWorkflow(mock_sdk, skip_existing_subjects=False)
    mock_sdk.create_record.return_value = Job(batch_id="b_subj", state="PENDING")
    mock_sdk.get_job.return_value = JobStatus(
        batch_id="b_subj",
        state="COMPLETED",
        results={"subjects": [{"subjectId": "42", "status": "SUCCESS"}]},
    )
    mock_sdk.get_subjects.side_effect = [
        [Subject(subject_id=1, subject_key="PRE-001", subject_oid="OID-1", site_name="Site1")],
        [
            Subject(subject_id=1, subject_key="PRE-001", subject_oid="OID-1", site_name="Site1"),
            Subject(subject_id=42, subject_key="SUBJ-042", subject_oid="OID-42", site_name="Site1"),
            Subject(subject_id=99, subject_key="OTHER-SITE", site_name="Site2"),
        ],
    ]

    rs_reg = GeneratedRecordSet(
        form_key="REG",
        form_name="Registration",
        test_type=RecordTestType.REGISTER_SUBJECT,
        payloads=[{"formKey": "REG", "siteName": "Site1", "data": {"AGE": 30}}],
        subject_keys=["UAT-TEST-001"],
    )
    rs_data = GeneratedRecordSet(
        form_key="VIS",
        form_name="Visit",
        test_type=RecordTestType.CREATE_NEW_RECORD,
        payloads=[{"formKey": "VIS", "subjectKey": "UAT-TEST-001", "data": {"BP": 120}}],
        subject_keys=["UAT-TEST-001"],
    )

    res = workflow.submit("study1", [rs_reg, rs_data])
    assert res.enrolled_subject_keys == ["SUBJ-042"]
    assert rs_data.payloads[0]["subjectKey"] == "SUBJ-042"

    # 2. Pre-existing subject key in results fails closed before Phase 2
    wf_pre = BulkRecordSubmissionWorkflow(mock_sdk, skip_existing_subjects=False)
    mock_sdk.create_record.reset_mock()
    mock_sdk.get_job.return_value = JobStatus(
        batch_id="b_subj",
        state="COMPLETED",
        results=["PRE-001"],
    )
    mock_sdk.get_subjects.side_effect = [
        [Subject(subject_id=1, subject_key="PRE-001", site_name="Site1")],
    ]
    rs_data_pre = GeneratedRecordSet(
        form_key="VIS",
        form_name="Visit",
        test_type=RecordTestType.CREATE_NEW_RECORD,
        payloads=[{"formKey": "VIS", "subjectKey": "UAT-TEST-001", "data": {"BP": 120}}],
        subject_keys=["UAT-TEST-001"],
    )
    with pytest.raises(BulkSubmissionError, match="pre-existing"):
        wf_pre.submit("study1", [rs_reg, rs_data_pre])
    assert wf_pre.phase == SubmissionPhase.FAILED
    assert mock_sdk.create_record.call_count == 1

    # 3. Duplicate subject keys across 2 submitted items fail closed
    wf_dup = BulkRecordSubmissionWorkflow(mock_sdk, skip_existing_subjects=False)
    mock_sdk.create_record.reset_mock()
    mock_sdk.get_subjects.side_effect = [[], []]
    mock_sdk.get_job.return_value = JobStatus(
        batch_id="b_subj",
        state="COMPLETED",
        results=[{"subjectKey": "DUP-1"}, {"subjectKey": "DUP-1"}],
    )
    rs_reg_two = GeneratedRecordSet(
        form_key="REG",
        form_name="Registration",
        test_type=RecordTestType.REGISTER_SUBJECT,
        payloads=[
            {"formKey": "REG", "siteName": "Site1", "data": {"AGE": 30}},
            {"formKey": "REG", "siteName": "Site1", "data": {"AGE": 31}},
        ],
        subject_keys=["UAT-1", "UAT-2"],
    )
    rs_data_two = GeneratedRecordSet(
        form_key="VIS",
        form_name="Visit",
        test_type=RecordTestType.CREATE_NEW_RECORD,
        payloads=[
            {"formKey": "VIS", "subjectKey": "UAT-1", "data": {"BP": 120}},
            {"formKey": "VIS", "subjectKey": "UAT-2", "data": {"BP": 121}},
        ],
        subject_keys=["UAT-1", "UAT-2"],
    )
    with pytest.raises(BulkSubmissionError, match="Duplicate|duplicate"):
        wf_dup.submit("study1", [rs_reg_two, rs_data_two])
    assert wf_dup.phase == SubmissionPhase.FAILED
    assert mock_sdk.create_record.call_count == 1


def test_await_registration_false_with_subject_key_phase2_fails_closed(mock_sdk):
    """Skipping registration polling fails closed when Phase 2 requires enrolled subject keys."""
    from imednet_workflows.uat.submission import SubmissionPhase

    workflow = BulkRecordSubmissionWorkflow(
        mock_sdk, await_registration=False, skip_existing_subjects=False
    )
    mock_sdk.create_record.return_value = Job(batch_id="reg_no_await", state="PENDING")

    rs_reg = GeneratedRecordSet(
        form_key="REG",
        form_name="Registration",
        test_type=RecordTestType.REGISTER_SUBJECT,
        payloads=[{"formKey": "REG", "siteName": "Site1", "data": {"V": "1"}}],
        subject_keys=["UAT-TEST-001"],
    )
    rs_data = GeneratedRecordSet(
        form_key="VIS",
        form_name="Visit",
        test_type=RecordTestType.CREATE_NEW_RECORD,
        payloads=[{"formKey": "VIS", "subjectKey": "UAT-TEST-001", "data": {"BP": "120"}}],
        subject_keys=["UAT-TEST-001"],
    )

    with pytest.raises(BulkSubmissionError, match="await_registration"):
        workflow.submit("study1", [rs_reg, rs_data])

    assert workflow.phase == SubmissionPhase.FAILED
    assert mock_sdk.create_record.call_count == 1


def test_result_count_mismatch_and_submitted_subject_oid_correlation(mock_sdk):
    """Mismatched result counts fail closed; submitted subjectOid correlates via get_subjects."""
    # 1. Result count mismatch fails closed
    wf_mismatch = BulkRecordSubmissionWorkflow(mock_sdk, skip_existing_subjects=False)
    mock_sdk.create_record.return_value = Job(batch_id="b_mis", state="PENDING")
    mock_sdk.get_subjects.side_effect = [[]]
    mock_sdk.get_job.return_value = JobStatus(
        batch_id="b_mis",
        state="COMPLETED",
        results=[{"subjectKey": "ONLY-ONE"}],
    )
    rs_reg_two = GeneratedRecordSet(
        form_key="REG",
        form_name="Registration",
        test_type=RecordTestType.REGISTER_SUBJECT,
        payloads=[
            {"formKey": "REG", "siteName": "Site1", "data": {"V": "1"}},
            {"formKey": "REG", "siteName": "Site1", "data": {"V": "2"}},
        ],
        subject_keys=["UAT-1", "UAT-2"],
    )
    rs_data_two = GeneratedRecordSet(
        form_key="VIS",
        form_name="Visit",
        test_type=RecordTestType.CREATE_NEW_RECORD,
        payloads=[
            {"formKey": "VIS", "subjectKey": "UAT-1", "data": {"BP": 120}},
            {"formKey": "VIS", "subjectKey": "UAT-2", "data": {"BP": 121}},
        ],
        subject_keys=["UAT-1", "UAT-2"],
    )
    with pytest.raises(BulkSubmissionError, match="returned 1 result entries for 2"):
        wf_mismatch.submit("study1", [rs_reg_two, rs_data_two])

    # 2. Submitted subjectOid correlates uniquely via get_subjects when results omit keys
    wf_oid = BulkRecordSubmissionWorkflow(mock_sdk, skip_existing_subjects=False)
    mock_sdk.get_job.return_value = JobStatus(batch_id="b_mis", state="COMPLETED", results=None)
    mock_sdk.get_subjects.side_effect = [
        [],
        [Subject(subject_id=77, subject_key="OID-RESOLVED-77", subject_oid="CLIENT-OID-77")],
    ]
    rs_reg_oid = GeneratedRecordSet(
        form_key="REG",
        form_name="Registration",
        test_type=RecordTestType.REGISTER_SUBJECT,
        payloads=[{"formKey": "REG", "subjectOid": "CLIENT-OID-77", "data": {}}],
        subject_keys=["UAT-OID-1"],
    )
    rs_data_oid = GeneratedRecordSet(
        form_key="VIS",
        form_name="Visit",
        test_type=RecordTestType.CREATE_NEW_RECORD,
        payloads=[{"formKey": "VIS", "subjectKey": "UAT-OID-1", "data": {"BP": 120}}],
        subject_keys=["UAT-OID-1"],
    )
    res = wf_oid.submit("study1", [rs_reg_oid, rs_data_oid])
    assert res.enrolled_subject_keys == ["OID-RESOLVED-77"]
    assert rs_data_oid.payloads[0]["subjectKey"] == "OID-RESOLVED-77"


def test_static_mock_preexisting_subjects_and_cross_site_records_fail_closed(mock_sdk):
    """Static return_value pre-existing subjects and cross-site records never receive Phase 2 writes."""
    from imednet.models.records import Record
    from imednet_workflows.uat.submission import SubmissionPhase

    # 1. Static get_subjects.return_value + matching pre-existing record still fails closed
    wf_static = BulkRecordSubmissionWorkflow(mock_sdk, skip_existing_subjects=False)
    mock_sdk.create_record.return_value = Job(batch_id="b_static", state="PENDING")
    mock_sdk.get_job.return_value = JobStatus(batch_id="b_static", state="COMPLETED", results=None)
    mock_sdk.get_subjects.return_value = [
        Subject(subject_id=1, subject_key="STATIC-PRE-001", site_name="Site1")
    ]
    mock_sdk.get_records.return_value = [
        Record(
            record_id=10,
            form_key="REG",
            subject_key="STATIC-PRE-001",
            record_data={"V": "SAME"},
        )
    ]

    rs_reg = GeneratedRecordSet(
        form_key="REG",
        form_name="Registration",
        test_type=RecordTestType.REGISTER_SUBJECT,
        payloads=[{"formKey": "REG", "siteName": "Site1", "data": {"V": "SAME"}}],
        subject_keys=["UAT-1"],
    )
    rs_data = GeneratedRecordSet(
        form_key="VIS",
        form_name="Visit",
        test_type=RecordTestType.CREATE_NEW_RECORD,
        payloads=[{"formKey": "VIS", "subjectKey": "UAT-1", "data": {"BP": 120}}],
        subject_keys=["UAT-1"],
    )

    with pytest.raises(BulkSubmissionError, match="no matching enrollment record"):
        wf_static.submit("study1", [rs_reg, rs_data])
    assert wf_static.phase == SubmissionPhase.FAILED
    assert mock_sdk.create_record.call_count == 1

    # 2. Cross-site record (site_name mismatch on record itself) fails closed when get_subjects lags
    mock_sdk.create_record.reset_mock()
    wf_site = BulkRecordSubmissionWorkflow(mock_sdk, skip_existing_subjects=False)
    mock_sdk.get_subjects.side_effect = [[], []]
    mock_sdk.get_records.return_value = [
        {
            "recordId": 99,
            "formKey": "REG",
            "subjectKey": "OTHER-SITE-SUBJ",
            "siteName": "Site2",
            "recordData": {"V": "SAME"},
        }
    ]
    with pytest.raises(BulkSubmissionError, match="no matching enrollment record"):
        wf_site.submit("study1", [rs_reg, rs_data])
    assert wf_site.phase == SubmissionPhase.FAILED
    assert mock_sdk.create_record.call_count == 1

    # 3. Two indistinguishable submitted payloads without result identifiers fail closed
    mock_sdk.create_record.reset_mock()
    wf_indist = BulkRecordSubmissionWorkflow(mock_sdk, skip_existing_subjects=False)
    mock_sdk.get_subjects.side_effect = [[], []]
    mock_sdk.get_records.return_value = [
        Record(record_id=101, form_key="REG", subject_key="SUBJ-1", record_data={"V": "SAME"}),
        Record(record_id=102, form_key="REG", subject_key="SUBJ-2", record_data={"V": "SAME"}),
    ]
    rs_reg_dup = GeneratedRecordSet(
        form_key="REG",
        form_name="Registration",
        test_type=RecordTestType.REGISTER_SUBJECT,
        payloads=[
            {"formKey": "REG", "siteName": "Site1", "data": {"V": "SAME"}},
            {"formKey": "REG", "siteName": "Site1", "data": {"V": "SAME"}},
        ],
        subject_keys=["UAT-1", "UAT-2"],
    )
    rs_data_dup = GeneratedRecordSet(
        form_key="VIS",
        form_name="Visit",
        test_type=RecordTestType.CREATE_NEW_RECORD,
        payloads=[
            {"formKey": "VIS", "subjectKey": "UAT-1", "data": {"BP": 120}},
            {"formKey": "VIS", "subjectKey": "UAT-2", "data": {"BP": 130}},
        ],
        subject_keys=["UAT-1", "UAT-2"],
    )
    with pytest.raises(BulkSubmissionError, match="Ambiguous"):
        wf_indist.submit("study1", [rs_reg_dup, rs_data_dup])
    assert wf_indist.phase == SubmissionPhase.FAILED
    assert mock_sdk.create_record.call_count == 1


def test_find_existing_uat_subjects_local_keyword_filtering(mock_sdk):
    """Verify local Subject keyword matching across models, dicts, deleted flags, and empty tags."""
    workflow = BulkRecordSubmissionWorkflow(mock_sdk)
    mock_sdk.get_subjects.return_value = [
        Subject(
            subjectKey="BY-NAME",
            deleted=False,
            keywords=[SubjectKeyword(keywordKey="TAG_1", keywordName="UAT")],
        ),
        Subject(
            subjectKey="DELETED-UAT",
            deleted=True,
            keywords=[SubjectKeyword(keywordKey="UAT", keywordName="UAT")],
        ),
        Subject(subjectKey="NO-KEYWORDS", deleted=False, keywords=[]),
        {"subjectKey": "DICT-KEY", "deleted": False, "keywords": [{"keywordKey": "UAT"}]},
        {"subject_key": "STR-KW", "deleted": False, "keywords": ["UAT"]},
    ]

    matched = workflow._find_existing_uat_subjects("study1", "UAT")
    assert matched == {"BY-NAME", "DICT-KEY", "STR-KW"}
    mock_sdk.get_subjects.assert_called_once_with("study1", deleted=False)

    all_non_deleted = workflow._find_existing_uat_subjects("study1", "")
    assert all_non_deleted == {"BY-NAME", "NO-KEYWORDS", "DICT-KEY", "STR-KW"}


def test_default_uat_submission_with_tagged_synthetic_subject_and_real_sdk():
    """Verify default UAT submission and UATWorkflow against real ImednetSDK filter registry."""
    import httpx

    from imednet import ImednetSDK
    from imednet.simulation import SimulationState, create_simulation_transport
    from imednet_workflows.uat import UATWorkflow

    state = SimulationState()
    state.subjects.extend(
        [
            {
                "subjectId": 290,
                "subjectKey": "UAT-TEST-001",
                "studyKey": "STUDY",
                "siteId": 101,
                "siteName": "SITE",
                "subjectStatus": "Enrolled",
                "deleted": False,
                "keywords": [
                    {
                        "keywordName": "UAT",
                        "keywordKey": "UAT",
                        "keywordId": 10,
                        "dateAdded": "2026-01-05T08:00:00Z",
                    }
                ],
                "dateCreated": "2026-01-05T08:00:00Z",
                "dateModified": "2026-01-05T08:00:00Z",
                "lastUpdated": "2026-01-05T08:00:00Z",
            },
            {
                "subjectId": 291,
                "subjectKey": "UAT-TEST-002",
                "studyKey": "STUDY",
                "siteId": 101,
                "siteName": "SITE",
                "subjectStatus": "Enrolled",
                "deleted": False,
                "keywords": [
                    {
                        "keywordName": "Cohort A",
                        "keywordKey": "COHORT_A",
                        "keywordId": 11,
                        "dateAdded": "2026-01-05T08:00:00Z",
                    }
                ],
                "dateCreated": "2026-01-05T08:00:00Z",
                "dateModified": "2026-01-05T08:00:00Z",
                "lastUpdated": "2026-01-05T08:00:00Z",
            },
        ]
    )

    sim_transport = create_simulation_transport(state)
    captured_requests: list[httpx.Request] = []

    def tracking_handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        return sim_transport.handle_request(request)

    sdk = ImednetSDK(transport=httpx.MockTransport(tracking_handler), simulation_mode=True)

    # 1. Default BulkRecordSubmissionWorkflow skips UAT-TEST-001 (tagged UAT)
    #    while still registering UAT-TEST-002 (untagged for UAT).
    rs_reg = GeneratedRecordSet(
        form_key="F_DM",
        form_name="Demographics",
        test_type=RecordTestType.REGISTER_SUBJECT,
        payloads=[
            {"formKey": "F_DM", "siteName": "SITE", "data": {"V_AGE": "30"}},
            {"formKey": "F_DM", "siteName": "SITE", "data": {"V_AGE": "41"}},
        ],
        subject_keys=["UAT-TEST-001", "UAT-TEST-002"],
    )
    rs_data = GeneratedRecordSet(
        form_key="F_VS",
        form_name="Vital Signs",
        test_type=RecordTestType.UPDATE_SCHEDULED_RECORD,
        payloads=[
            {
                "formKey": "F_VS",
                "subjectKey": "UAT-TEST-001",
                "intervalName": "Baseline",
                "data": {"V_WEIGHT": "70.0"},
            },
            {
                "formKey": "F_VS",
                "subjectKey": "UAT-TEST-002",
                "intervalName": "Baseline",
                "data": {"V_WEIGHT": "72.5"},
            },
        ],
        subject_keys=["UAT-TEST-001", "UAT-TEST-002"],
    )

    submitter = BulkRecordSubmissionWorkflow(sdk)
    sub_result = submitter.submit("STUDY", [rs_reg, rs_data])

    subject_requests = [
        r for r in captured_requests if r.method == "GET" and r.url.path.endswith("/subjects")
    ]
    assert len(subject_requests) == 1
    assert dict(subject_requests[0].url.params)["filter"] == "deleted==false"
    assert len(sub_result.registration_batches) == 1
    assert sub_result.registration_batches[0].record_count == 1
    assert len(sub_result.data_batches) == 1
    assert sub_result.data_batches[0].record_count == 2

    # 2. End-to-end default UATWorkflow.run with subject_count=1 skips registration form
    #    entirely when UAT-TEST-001 is already tagged and completes Phase 2 cleanly.
    uat_workflow = UATWorkflow(sdk, poll_interval=0.01, seed=42)
    run_result = uat_workflow.run("STUDY", subject_count=1)
    assert run_result.overall_success is True
    assert run_result.submission_result is not None
    assert "F_DM" in run_result.submission_result.skipped_forms
    assert len(run_result.submission_result.registration_batches) == 0
    assert len(run_result.submission_result.data_batches) == 2


def test_submission_phase_transition_table_and_validation(mock_sdk):
    """Validate ALLOWED_SUBMISSION_TRANSITIONS and InvalidSubmissionPhaseTransitionError."""
    from imednet_workflows.uat.submission import (
        ALLOWED_SUBMISSION_TRANSITIONS,
        InvalidSubmissionPhaseTransitionError,
        SubmissionPhase,
        is_valid_submission_transition,
        normalize_submission_phase,
        validate_submission_transition,
    )

    assert ALLOWED_SUBMISSION_TRANSITIONS == {
        SubmissionPhase.PENDING: {SubmissionPhase.REGISTRATION, SubmissionPhase.FAILED},
        SubmissionPhase.REGISTRATION: {
            SubmissionPhase.AWAITING_REGISTRATION,
            SubmissionPhase.DATA,
            SubmissionPhase.FAILED,
        },
        SubmissionPhase.AWAITING_REGISTRATION: {
            SubmissionPhase.DATA,
            SubmissionPhase.FAILED,
        },
        SubmissionPhase.DATA: {SubmissionPhase.COMPLETED, SubmissionPhase.FAILED},
        SubmissionPhase.COMPLETED: set(),
        SubmissionPhase.FAILED: set(),
    }

    assert normalize_submission_phase("registration") == SubmissionPhase.REGISTRATION
    assert normalize_submission_phase("DATA") == SubmissionPhase.DATA
    with pytest.raises(InvalidSubmissionPhaseTransitionError):
        normalize_submission_phase("INVALID_PHASE")
    with pytest.raises(InvalidSubmissionPhaseTransitionError):
        normalize_submission_phase(123)  # type: ignore[arg-type]

    assert is_valid_submission_transition("pending", "registration") is True
    assert is_valid_submission_transition("completed", "registration") is False
    assert is_valid_submission_transition("invalid", "registration") is False

    assert SubmissionPhase.PENDING.can_transition_to(SubmissionPhase.REGISTRATION) is True
    assert SubmissionPhase.PENDING.is_terminal is False
    assert SubmissionPhase.COMPLETED.is_terminal is True
    assert SubmissionPhase.FAILED.is_terminal is True
    assert SubmissionPhase.REGISTRATION.validate_transition_to(SubmissionPhase.DATA) is True
    assert validate_submission_transition(SubmissionPhase.DATA, SubmissionPhase.COMPLETED) is True

    workflow = BulkRecordSubmissionWorkflow(mock_sdk, skip_existing_subjects=False)
    workflow.transition_to(SubmissionPhase.REGISTRATION)
    workflow.transition_to(SubmissionPhase.DATA)
    workflow.transition_to(SubmissionPhase.COMPLETED)
    assert workflow.phase == SubmissionPhase.COMPLETED

    with pytest.raises(InvalidSubmissionPhaseTransitionError) as exc_info:
        workflow.transition_to(SubmissionPhase.REGISTRATION)
    assert "Cannot transition submission workflow from completed to registration" in str(
        exc_info.value
    )
    assert workflow.phase == SubmissionPhase.COMPLETED

    # Calling submit() while already COMPLETED raises InvalidSubmissionPhaseTransitionError
    with pytest.raises(InvalidSubmissionPhaseTransitionError):
        workflow.submit("study1", [])

    # reset() restores PENDING and allows submit() to succeed
    workflow.reset()
    assert workflow.phase == SubmissionPhase.PENDING
    res = workflow.submit("study1", [])
    assert res.total_records_submitted == 0
    assert workflow.phase == SubmissionPhase.COMPLETED


@pytest.mark.parametrize(
    "failure_stage",
    [
        "subject_lookup",
        "registration_submit",
        "awaiting_registration_poll",
        "awaiting_registration_correlate",
        "data_submit",
    ],
)
def test_submission_workflow_api_error_transitions_to_failed_before_propagating(
    mock_sdk, failure_stage: str
):
    """ApiError across subject lookup, registration, awaiting_registration, and data sets FAILED."""
    from imednet.spi.errors import ApiError
    from imednet_workflows.uat.submission import (
        InvalidSubmissionPhaseTransitionError,
        SubmissionPhase,
    )

    rs_reg = GeneratedRecordSet(
        form_key="REG",
        form_name="Registration",
        test_type=RecordTestType.REGISTER_SUBJECT,
        payloads=[{"formKey": "REG", "siteName": "Site1", "data": {"AGE": 30}}],
        subject_keys=["S1"],
    )
    rs_data = GeneratedRecordSet(
        form_key="DATA",
        form_name="Data Form",
        test_type=RecordTestType.CREATE_NEW_RECORD,
        payloads=[{"formKey": "DATA", "subjectKey": "S1", "data": {"BP": 120}}],
        subject_keys=["S1"],
    )

    if failure_stage == "subject_lookup":
        workflow = BulkRecordSubmissionWorkflow(mock_sdk, skip_existing_subjects=True)
        mock_sdk.get_subjects.side_effect = ApiError("Subject lookup HTTP 502", status_code=502)
    elif failure_stage == "registration_submit":
        workflow = BulkRecordSubmissionWorkflow(mock_sdk, skip_existing_subjects=False)
        mock_sdk.create_record.side_effect = ApiError(
            "Registration submit HTTP 500", status_code=500
        )
    elif failure_stage == "awaiting_registration_poll":
        workflow = BulkRecordSubmissionWorkflow(mock_sdk, skip_existing_subjects=False)
        mock_sdk.create_record.return_value = Job(batch_id="reg_1", state="PENDING")
        mock_sdk.get_subjects.return_value = []
        mock_sdk.get_job.side_effect = ApiError("Job poll HTTP 503", status_code=503)
    elif failure_stage == "awaiting_registration_correlate":
        workflow = BulkRecordSubmissionWorkflow(mock_sdk, skip_existing_subjects=False)
        mock_sdk.create_record.return_value = Job(batch_id="reg_1", state="PENDING")
        mock_sdk.get_subjects.side_effect = [
            [],
            ApiError("Post-registration subject lookup HTTP 503", status_code=503),
        ]
        mock_sdk.get_job.return_value = JobStatus(
            batch_id="reg_1",
            state="COMPLETED",
            results=[{"subjectId": 42, "status": "SUCCESS"}],
        )
    else:
        workflow = BulkRecordSubmissionWorkflow(mock_sdk, skip_existing_subjects=False)
        mock_sdk.create_record.side_effect = [
            Job(batch_id="reg_1", state="PENDING"),
            ApiError("Data submit HTTP 500", status_code=500),
        ]
        mock_sdk.get_subjects.return_value = []
        mock_sdk.get_job.return_value = JobStatus(
            batch_id="reg_1",
            state="COMPLETED",
            results=[{"subjectKey": "S1"}],
        )

    with pytest.raises(ApiError):
        workflow.submit("study1", [rs_reg, rs_data])

    assert workflow.phase == SubmissionPhase.FAILED
    with pytest.raises(InvalidSubmissionPhaseTransitionError):
        workflow.transition_to(SubmissionPhase.DATA)


def test_submit_binds_placeholders_to_server_assigned_uat_subjects_and_registers_only_missing():
    """Bind synthetic UAT-TEST-* placeholders to server-assigned UAT subjectKeys without duplicate enrollment."""
    import httpx

    from imednet import ImednetSDK
    from imednet.simulation import SimulationState, create_simulation_transport

    state = SimulationState()
    state.subjects.extend(
        [
            {
                "subjectId": 601,
                "subjectKey": "SUBJ-601",
                "studyKey": "STUDY",
                "siteId": 101,
                "siteName": "SITE",
                "subjectStatus": "Enrolled",
                "deleted": False,
                "keywords": [{"keywordName": "UAT", "keywordKey": "UAT"}],
            },
            {
                "subjectId": 602,
                "subjectKey": "SUBJ-602",
                "studyKey": "STUDY",
                "siteId": 101,
                "siteName": "SITE",
                "subjectStatus": "Enrolled",
                "deleted": False,
                "keywords": [{"keywordName": "UAT", "keywordKey": "UAT"}],
            },
        ]
    )
    sim_transport = create_simulation_transport(state)
    sdk = ImednetSDK(
        transport=httpx.MockTransport(sim_transport.handle_request),
        simulation_mode=True,
    )

    # 1. Sufficient existing UAT subjects (2 needed, 2 server-assigned exist): 0 registrations
    rs_reg_2 = GeneratedRecordSet(
        form_key="F_DM",
        form_name="Demographics",
        test_type=RecordTestType.REGISTER_SUBJECT,
        payloads=[
            {
                "formKey": "F_DM",
                "siteName": "SITE",
                "keywords": [{"keywordName": "UAT", "keywordKey": "UAT"}],
                "data": {"V_AGE": 30},
            },
            {
                "formKey": "F_DM",
                "siteName": "SITE",
                "keywords": [{"keywordName": "UAT", "keywordKey": "UAT"}],
                "data": {"V_AGE": 35},
            },
        ],
        subject_keys=["UAT-TEST-001", "UAT-TEST-002"],
    )
    rs_data_2 = GeneratedRecordSet(
        form_key="F_VS",
        form_name="Vital Signs",
        test_type=RecordTestType.UPDATE_SCHEDULED_RECORD,
        payloads=[
            {
                "formKey": "F_VS",
                "subjectKey": "UAT-TEST-001",
                "intervalName": "Baseline",
                "data": {"V_WEIGHT": 70.0},
            },
            {
                "formKey": "F_VS",
                "subjectKey": "UAT-TEST-002",
                "intervalName": "Baseline",
                "data": {"V_WEIGHT": 75.5},
            },
        ],
        subject_keys=["UAT-TEST-001", "UAT-TEST-002"],
    )

    pre_count = len(state.subjects)
    res_reuse = BulkRecordSubmissionWorkflow(sdk, skip_existing_subjects=True).submit(
        "STUDY", [rs_reg_2, rs_data_2]
    )
    assert len(res_reuse.registration_batches) == 0
    assert "F_DM" in res_reuse.skipped_forms
    assert res_reuse.enrolled_subject_keys == ["SUBJ-601", "SUBJ-602"]
    assert [p["subjectKey"] for p in rs_data_2.payloads] == ["SUBJ-601", "SUBJ-602"]
    assert len(state.subjects) == pre_count

    # 2. Partial existing UAT subjects (3 needed, 2 exist): registers only 1 missing subject
    rs_reg_3 = GeneratedRecordSet(
        form_key="F_DM",
        form_name="Demographics",
        test_type=RecordTestType.REGISTER_SUBJECT,
        payloads=[
            {
                "formKey": "F_DM",
                "siteName": "SITE",
                "keywords": [{"keywordName": "UAT", "keywordKey": "UAT"}],
                "data": {"V_AGE": 30},
            },
            {
                "formKey": "F_DM",
                "siteName": "SITE",
                "keywords": [{"keywordName": "UAT", "keywordKey": "UAT"}],
                "data": {"V_AGE": 35},
            },
            {
                "formKey": "F_DM",
                "siteName": "SITE",
                "keywords": [{"keywordName": "UAT", "keywordKey": "UAT"}],
                "data": {"V_AGE": 41},
            },
        ],
        subject_keys=["UAT-TEST-001", "UAT-TEST-002", "UAT-TEST-003"],
    )
    rs_data_3 = GeneratedRecordSet(
        form_key="F_VS",
        form_name="Vital Signs",
        test_type=RecordTestType.UPDATE_SCHEDULED_RECORD,
        payloads=[
            {
                "formKey": "F_VS",
                "subjectKey": "UAT-TEST-001",
                "intervalName": "Baseline",
                "data": {"V_WEIGHT": 70.0},
            },
            {
                "formKey": "F_VS",
                "subjectKey": "UAT-TEST-002",
                "intervalName": "Baseline",
                "data": {"V_WEIGHT": 75.5},
            },
            {
                "formKey": "F_VS",
                "subjectKey": "UAT-TEST-003",
                "intervalName": "Baseline",
                "data": {"V_WEIGHT": 80.2},
            },
        ],
        subject_keys=["UAT-TEST-001", "UAT-TEST-002", "UAT-TEST-003"],
    )

    res_partial = BulkRecordSubmissionWorkflow(sdk, skip_existing_subjects=True).submit(
        "STUDY", [rs_reg_3, rs_data_3]
    )
    assert len(res_partial.registration_batches) == 1
    assert res_partial.registration_batches[0].record_count == 1
    assert len(state.subjects) == pre_count + 1
    assert res_partial.enrolled_subject_keys[:2] == ["SUBJ-601", "SUBJ-602"]
    assert len(res_partial.enrolled_subject_keys) == 3
    assert [p["subjectKey"] for p in rs_data_3.payloads] == res_partial.enrolled_subject_keys


def test_submit_forwards_schema_to_sdk_create_record(mock_sdk):
    """BulkRecordSubmissionWorkflow._submit_batch forwards schema into sdk.create_record."""
    from imednet.datadict import DataDictionary
    from imednet.datadict import Form as DDForm
    from imednet.datadict import Variable as DDVariable

    dd = DataDictionary(
        forms=[
            DDForm(
                formKey="REG",
                variables=[DDVariable(variableName="AGE", variableType="Integer")],
            ),
            DDForm(
                formKey="DATA",
                variables=[DDVariable(variableName="BP", variableType="Integer")],
            ),
        ]
    )

    workflow = BulkRecordSubmissionWorkflow(mock_sdk, skip_existing_subjects=False)
    mock_sdk.create_record.side_effect = [
        Job(batch_id="reg_1", state="PENDING"),
        Job(batch_id="data_1", state="PENDING"),
    ]
    mock_sdk.get_job.return_value = JobStatus(
        batch_id="reg_1",
        state="COMPLETED",
        results=[{"subjectKey": "SUBJ-001"}],
    )
    mock_sdk.get_subjects.return_value = []

    rs_reg = GeneratedRecordSet(
        form_key="REG",
        form_name="Registration",
        test_type=RecordTestType.REGISTER_SUBJECT,
        payloads=[{"formKey": "REG", "siteName": "Site1", "data": {"AGE": 30}}],
        subject_keys=["UAT-TEST-001"],
    )
    rs_data = GeneratedRecordSet(
        form_key="DATA",
        form_name="Data",
        test_type=RecordTestType.CREATE_NEW_RECORD,
        payloads=[{"formKey": "DATA", "subjectKey": "UAT-TEST-001", "data": {"BP": 120}}],
        subject_keys=["UAT-TEST-001"],
    )

    workflow.submit("study1", [rs_reg, rs_data], schema=dd)
    assert mock_sdk.create_record.call_count == 2
    assert mock_sdk.create_record.call_args_list[0].kwargs["schema"] is dd
    assert mock_sdk.create_record.call_args_list[1].kwargs["schema"] is dd


def test_submission_site_scoped_subject_isolation_south_site_never_reuses_other_site():
    """BulkRecordSubmissionWorkflow never reuses UAT subjects from SITE when enrolling at South Site."""
    import httpx

    from imednet import ImednetSDK
    from imednet.simulation import SimulationState, create_simulation_transport

    state = SimulationState()
    # Tag pre-existing SUB1 at SITE (siteId=101) with UAT
    state.subjects[0]["keywords"] = [{"keywordName": "UAT", "keywordKey": "UAT"}]
    state.sites.append(
        {
            "siteId": 104,
            "studyKey": "STUDY",
            "siteName": "South Site",
            "siteEnrollmentStatus": "Enrollment Open",
        }
    )

    sim_transport = create_simulation_transport(state)
    sdk = ImednetSDK(
        transport=httpx.MockTransport(sim_transport.handle_request),
        simulation_mode=True,
    )

    wf = BulkRecordSubmissionWorkflow(sdk, skip_existing_subjects=True)
    assert wf._find_existing_uat_subjects("STUDY", "UAT", site_name="SITE") == {"SUB1"}  # noqa: SLF001
    assert wf._find_existing_uat_subjects("STUDY", "UAT", site_name="South Site") == set()  # noqa: SLF001
    assert wf._find_existing_uat_subjects("STUDY", "UAT", site_id=104) == set()  # noqa: SLF001

    rs_reg_south = GeneratedRecordSet(
        form_key="F_DM",
        form_name="Demographics",
        test_type=RecordTestType.REGISTER_SUBJECT,
        payloads=[
            {
                "formKey": "F_DM",
                "siteName": "South Site",
                "siteId": 104,
                "keywords": [{"keywordName": "UAT", "keywordKey": "UAT"}],
                "data": {"V_AGE": 34},
            }
        ],
        subject_keys=["UAT-TEST-001"],
    )
    rs_data_south = GeneratedRecordSet(
        form_key="F_AE",
        form_name="Adverse Events",
        test_type=RecordTestType.CREATE_NEW_RECORD,
        payloads=[
            {
                "formKey": "F_AE",
                "subjectKey": "UAT-TEST-001",
                "data": {"V_TERM": "Headache"},
            }
        ],
        subject_keys=["UAT-TEST-001"],
    )

    res = wf.submit("STUDY", [rs_reg_south, rs_data_south])
    assert len(res.registration_batches) == 1
    assert res.registration_batches[0].record_count == 1
    assert res.enrolled_subject_keys == ["SUBJ-1001"]
    assert "SUB1" not in res.enrolled_subject_keys
    assert rs_data_south.payloads[0]["subjectKey"] == "SUBJ-1001"

    enrolled_south = next(s for s in state.subjects if s["subjectKey"] == "SUBJ-1001")
    assert enrolled_south["siteName"] == "South Site"
    assert enrolled_south["siteId"] == 104

    # Subsequent submission at South Site (matched by both siteName and siteId=104) reuses SUBJ-1001
    rs_reg_reuse = GeneratedRecordSet(
        form_key="F_DM",
        form_name="Demographics",
        test_type=RecordTestType.REGISTER_SUBJECT,
        payloads=[
            {
                "formKey": "F_DM",
                "siteName": "South Site",
                "siteId": 104,
                "keywords": [{"keywordName": "UAT", "keywordKey": "UAT"}],
                "data": {"V_AGE": 40},
            }
        ],
        subject_keys=["UAT-TEST-001"],
    )
    rs_data_reuse = GeneratedRecordSet(
        form_key="F_AE",
        form_name="Adverse Events",
        test_type=RecordTestType.CREATE_NEW_RECORD,
        payloads=[{"formKey": "F_AE", "subjectKey": "UAT-TEST-001", "data": {"V_TERM": "Fatigue"}}],
        subject_keys=["UAT-TEST-001"],
    )
    res_reuse = BulkRecordSubmissionWorkflow(sdk, skip_existing_subjects=True).submit(
        "STUDY", [rs_reg_reuse, rs_data_reuse]
    )
    assert len(res_reuse.registration_batches) == 0
    assert res_reuse.enrolled_subject_keys == ["SUBJ-1001"]


def test_uat_submission_unwraps_items_and_results_and_excludes_rejected_entries(mock_sdk):
    """AC 3 & AC 6: BulkRecordSubmissionWorkflow unwraps items/results via NormalizedBatchResult and never writes Phase 2 data for rejected subjects."""
    import ast
    from pathlib import Path

    from imednet_workflows.uat.submission import (
        SubmissionPhase,
        _extract_batch_result_entries,
        _filter_non_failed_entries,
    )

    # 1. Verify uat/submission.py imports shared helpers exclusively via imednet.spi.*
    submission_src = (
        Path(__file__).resolve().parents[3]
        / "packages/plugins-workflows/src/imednet_workflows/uat/submission.py"
    )
    tree = ast.parse(submission_src.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("imednet."):
            assert node.module.startswith("imednet.spi."), (
                f"Direct private core import found in uat/submission.py: {node.module}"
            )

    # 2. Direct filtering excludes REJECTED, INVALID, success=False, success='false', variableErrors, and failed lists
    mixed_items = [
        {"subjectKey": "SUBJ-OK-1", "status": "COMPLETED"},
        {"subjectKey": "SUBJ-REJ", "status": "REJECTED"},
        {"subjectKey": "SUBJ-INV", "status": "INVALID"},
        {"subjectKey": "SUBJ-FALSE", "success": False},
        {"subjectKey": "SUBJ-STR-FALSE", "success": "false"},
        {
            "subjectKey": "SUBJ-VAR-ERR",
            "status": "COMPLETED",
            "variableErrors": [{"variable": "AGE", "error": "Out of range"}],
        },
    ]
    assert _filter_non_failed_entries(mixed_items) == [
        {"subjectKey": "SUBJ-OK-1", "status": "COMPLETED"}
    ]
    assert _extract_batch_result_entries({"items": mixed_items}) == [
        {"subjectKey": "SUBJ-OK-1", "status": "COMPLETED"}
    ]
    assert _extract_batch_result_entries(
        {
            "results": [{"subjectKey": "SUBJ-OK-2", "status": "CREATED"}],
            "failed": [{"subjectKey": "SUBJ-FAIL-LIST"}],
        }
    ) == [{"subjectKey": "SUBJ-OK-2", "status": "CREATED"}]

    # 3. Phase 1 accepted subjects wrapped in {"items": [...]} and {"results": [...]} correlate cleanly into Phase 2
    for wrapper_key, enrolled_key in (("items", "SUBJ-ITEMS-1"), ("results", "SUBJ-RESULTS-1")):
        wf_ok = BulkRecordSubmissionWorkflow(mock_sdk, skip_existing_subjects=False)
        submitted_batches: list[list[dict[str, object]]] = []

        def _create_ok(
            _study: str,
            payloads: list[dict[str, object]],
            email_notify: object = None,
            _captured: list[list[dict[str, object]]] = submitted_batches,
        ) -> Job:
            _captured.append(payloads)
            return Job(batch_id=f"batch_{len(_captured)}", state="CREATED")

        mock_sdk.create_record.side_effect = _create_ok
        mock_sdk.get_subjects.side_effect = [[], []]
        mock_sdk.get_job.return_value = JobStatus(
            batch_id="batch_1",
            state="COMPLETED",
            results={wrapper_key: [{"subjectKey": enrolled_key, "status": "COMPLETED"}]},
        )

        rs_reg = GeneratedRecordSet(
            form_key="REG",
            form_name="Registration",
            test_type=RecordTestType.REGISTER_SUBJECT,
            payloads=[{"formKey": "REG", "siteName": "Site1", "data": {"AGE": 35}}],
            subject_keys=["UAT-PH-1"],
        )
        rs_data = GeneratedRecordSet(
            form_key="VIS",
            form_name="Visit",
            test_type=RecordTestType.CREATE_NEW_RECORD,
            payloads=[{"formKey": "VIS", "subjectKey": "UAT-PH-1", "data": {"BP": 118}}],
            subject_keys=["UAT-PH-1"],
        )
        res_ok = wf_ok.submit("study1", [rs_reg, rs_data])
        assert res_ok.enrolled_subject_keys == [enrolled_key]
        assert len(submitted_batches) == 2
        assert submitted_batches[1][0]["subjectKey"] == enrolled_key

    # 4. Rejected / invalid / success=False / variableErrors entries never proceed to Phase 2 Form submissions
    for bad_entry in (
        {"subjectKey": "SUBJ-REJECTED", "status": "REJECTED"},
        {"subjectKey": "SUBJ-INVALID", "status": "INVALID"},
        {"subjectKey": "SUBJ-BOOL-FALSE", "success": False},
        {
            "subjectKey": "SUBJ-VAR-ERR",
            "variableErrors": [{"variable": "AGE", "error": "Invalid"}],
        },
    ):
        wf_bad = BulkRecordSubmissionWorkflow(mock_sdk, skip_existing_subjects=False)
        calls_for_bad: list[list[dict[str, object]]] = []

        def _create_bad(
            _study: str,
            payloads: list[dict[str, object]],
            email_notify: object = None,
            _captured: list[list[dict[str, object]]] = calls_for_bad,
        ) -> Job:
            _captured.append(payloads)
            return Job(batch_id="batch_bad", state="CREATED")

        mock_sdk.create_record.side_effect = _create_bad
        mock_sdk.get_subjects.side_effect = [[], []]
        mock_sdk.get_job.return_value = JobStatus(
            batch_id="batch_bad",
            state="COMPLETED",
            results={
                "items": [
                    {"subjectKey": "SUBJ-GOOD", "status": "COMPLETED"},
                    bad_entry,
                ]
            },
        )
        rs_reg_mix = GeneratedRecordSet(
            form_key="REG",
            form_name="Registration",
            test_type=RecordTestType.REGISTER_SUBJECT,
            payloads=[
                {"formKey": "REG", "siteName": "Site1", "data": {"AGE": 30}},
                {"formKey": "REG", "siteName": "Site1", "data": {"AGE": 31}},
            ],
            subject_keys=["UAT-1", "UAT-2"],
        )
        rs_data_mix = GeneratedRecordSet(
            form_key="VIS",
            form_name="Visit",
            test_type=RecordTestType.CREATE_NEW_RECORD,
            payloads=[
                {"formKey": "VIS", "subjectKey": "UAT-1", "data": {"BP": 120}},
                {"formKey": "VIS", "subjectKey": "UAT-2", "data": {"BP": 121}},
            ],
            subject_keys=["UAT-1", "UAT-2"],
        )
        with pytest.raises(BulkSubmissionError):
            wf_bad.submit("study1", [rs_reg_mix, rs_data_mix])
        assert wf_bad.phase == SubmissionPhase.FAILED
        # Phase 2 was never called
        assert len(calls_for_bad) == 1


@pytest.mark.asyncio
async def test_async_correlate_tier1_subject_key_skips_sdk_fetches():
    """Tier-1 direct subjectKey correlation in async mode makes zero get_subjects/get_records calls."""
    from unittest.mock import AsyncMock

    from imednet.spi.utils import JobPollSummary
    from imednet_workflows.uat import AsyncBulkRecordSubmissionWorkflow
    from imednet_workflows.uat.submission import (
        _PreExistingSubjectsSnapshot,
        _SubmittedRegistrationItem,
    )

    sdk = MagicMock()
    sdk.get_subjects = AsyncMock(return_value=[])
    sdk.get_records = AsyncMock(return_value=[])
    wf = AsyncBulkRecordSubmissionWorkflow(sdk, skip_existing_subjects=False)

    batch = BatchSubmission(
        phase="registration",
        record_count=2,
        job=Job(batch_id="b_tier1", state="COMPLETED"),
    )
    items = [
        _SubmittedRegistrationItem(
            placeholder_key="UAT-1",
            form_key="REG",
            site_name="Site1",
            site_id=1,
            subject_oid=None,
            data={"AGE": 30},
            batch_id="b_tier1",
        ),
        _SubmittedRegistrationItem(
            placeholder_key="UAT-2",
            form_key="REG",
            site_name="Site1",
            site_id=1,
            subject_oid=None,
            data={"AGE": 31},
            batch_id="b_tier1",
        ),
    ]
    summary = JobPollSummary(
        study_key="study1",
        results={
            "b_tier1": JobStatus(
                batch_id="b_tier1",
                state="COMPLETED",
                results=[{"subjectKey": "SUBJ-101"}, {"subjectKey": "SUBJ-102"}],
            )
        },
        failures={},
        elapsed_total=0.0,
    )
    pre_existing = _PreExistingSubjectsSnapshot(set(), set(), set())

    # Two-phase (allow_record_lookup=True)
    keys, err = await wf._correlate_enrolled_subjects(
        study_key="study1",
        batch_item_groups=[(batch, items)],
        summary=summary,
        pre_existing=pre_existing,
        allow_record_lookup=True,
    )
    assert err is None
    assert keys == ["SUBJ-101", "SUBJ-102"]
    sdk.get_subjects.assert_not_called()
    sdk.get_records.assert_not_called()

    # Registration-only (allow_record_lookup=False)
    keys_reg_only, err_reg_only = await wf._correlate_enrolled_subjects(
        study_key="study1",
        batch_item_groups=[(batch, items)],
        summary=summary,
        pre_existing=pre_existing,
        allow_record_lookup=False,
    )
    assert err_reg_only is None
    assert keys_reg_only == ["SUBJ-101", "SUBJ-102"]
    sdk.get_subjects.assert_not_called()
    sdk.get_records.assert_not_called()


@pytest.mark.asyncio
async def test_async_correlate_tier2_subject_id_and_oid_fetches_subjects_once_and_skips_records():
    """Tier-2 subjectId/subjectOid correlation calls get_subjects once (memoized) and never calls get_records."""
    from unittest.mock import AsyncMock

    from imednet.spi.utils import JobPollSummary
    from imednet_workflows.uat import AsyncBulkRecordSubmissionWorkflow
    from imednet_workflows.uat.submission import (
        _PreExistingSubjectsSnapshot,
        _SubmittedRegistrationItem,
    )

    sdk = MagicMock()
    sdk.get_subjects = AsyncMock(
        return_value=[
            Subject(subject_id=41, subject_key="SUBJ-041", subject_oid="OID-41", site_name="Site1"),
            Subject(subject_id=42, subject_key="SUBJ-042", subject_oid="OID-42", site_name="Site1"),
        ]
    )
    sdk.get_records = AsyncMock(return_value=[])
    wf = AsyncBulkRecordSubmissionWorkflow(sdk, skip_existing_subjects=False)

    batch = BatchSubmission(
        phase="registration",
        record_count=2,
        job=Job(batch_id="b_tier2", state="COMPLETED"),
    )
    items = [
        _SubmittedRegistrationItem(
            placeholder_key="UAT-1",
            form_key="REG",
            site_name="Site1",
            site_id=None,
            subject_oid=None,
            data={"AGE": 30},
            batch_id="b_tier2",
        ),
        _SubmittedRegistrationItem(
            placeholder_key="UAT-2",
            form_key="REG",
            site_name="Site1",
            site_id=None,
            subject_oid=None,
            data={"AGE": 31},
            batch_id="b_tier2",
        ),
    ]
    summary = JobPollSummary(
        study_key="study1",
        results={
            "b_tier2": JobStatus(
                batch_id="b_tier2",
                state="COMPLETED",
                results=[
                    {"subjectId": 41, "status": "SUCCESS"},
                    {"subjectOid": "OID-42", "status": "SUCCESS"},
                ],
            )
        },
        failures={},
        elapsed_total=0.0,
    )

    keys, err = await wf._correlate_enrolled_subjects(
        study_key="study1",
        batch_item_groups=[(batch, items)],
        summary=summary,
        pre_existing=_PreExistingSubjectsSnapshot(set(), set(), set()),
        allow_record_lookup=True,
    )
    assert err is None
    assert keys == ["SUBJ-041", "SUBJ-042"]
    sdk.get_subjects.assert_awaited_once_with("study1", deleted=False)
    sdk.get_records.assert_not_called()


@pytest.mark.asyncio
async def test_async_correlate_tier3_payload_fallback_memoizes_both_loaders():
    """Tier-3 payload fallback calls get_records and get_subjects once each across multiple items."""
    from unittest.mock import AsyncMock

    from imednet.models.records import Record
    from imednet.spi.utils import JobPollSummary
    from imednet_workflows.uat import AsyncBulkRecordSubmissionWorkflow
    from imednet_workflows.uat.submission import (
        _PreExistingSubjectsSnapshot,
        _SubmittedRegistrationItem,
    )

    sdk = MagicMock()
    sdk.get_subjects = AsyncMock(
        return_value=[
            Subject(subject_id=101, subject_key="SUBJ-A", site_name="Site1"),
            Subject(subject_id=102, subject_key="SUBJ-B", site_name="Site1"),
        ]
    )
    sdk.get_records = AsyncMock(
        return_value=[
            Record(record_id=1, form_key="REG", subject_id=101, record_data={"CODE": "AAA"}),
            Record(record_id=2, form_key="REG", subject_id=102, record_data={"CODE": "BBB"}),
        ]
    )
    wf = AsyncBulkRecordSubmissionWorkflow(sdk, skip_existing_subjects=False)

    batch = BatchSubmission(
        phase="registration",
        record_count=2,
        job=Job(batch_id="b_tier3", state="COMPLETED"),
    )
    items = [
        _SubmittedRegistrationItem(
            placeholder_key="UAT-1",
            form_key="REG",
            site_name="Site1",
            site_id=None,
            subject_oid=None,
            data={"CODE": "AAA"},
            batch_id="b_tier3",
        ),
        _SubmittedRegistrationItem(
            placeholder_key="UAT-2",
            form_key="REG",
            site_name="Site1",
            site_id=None,
            subject_oid=None,
            data={"CODE": "BBB"},
            batch_id="b_tier3",
        ),
    ]
    summary = JobPollSummary(
        study_key="study1",
        results={
            "b_tier3": JobStatus(
                batch_id="b_tier3",
                state="COMPLETED",
                results=[{"status": "SUCCESS"}, {"status": "SUCCESS"}],
            )
        },
        failures={},
        elapsed_total=0.0,
    )

    keys, err = await wf._correlate_enrolled_subjects(
        study_key="study1",
        batch_item_groups=[(batch, items)],
        summary=summary,
        pre_existing=_PreExistingSubjectsSnapshot(set(), set(), set()),
        allow_record_lookup=True,
    )
    assert err is None
    assert keys == ["SUBJ-A", "SUBJ-B"]
    sdk.get_records.assert_awaited_once_with("study1", deleted=False, form_key="REG")
    sdk.get_subjects.assert_awaited_once_with("study1", deleted=False)


@pytest.mark.asyncio
async def test_async_correlate_allow_record_lookup_false_and_non_list_memoization():
    """allow_record_lookup=False never calls get_records, and non-list responses memoize None without retrying."""
    from unittest.mock import AsyncMock

    from imednet.spi.utils import JobPollSummary
    from imednet_workflows.uat import AsyncBulkRecordSubmissionWorkflow
    from imednet_workflows.uat.submission import (
        _PreExistingSubjectsSnapshot,
        _SubmittedRegistrationItem,
    )

    # 1. allow_record_lookup=False with recordId result entry must not call get_records
    sdk_no_rec = MagicMock()
    sdk_no_rec.get_subjects = AsyncMock(return_value=[])
    sdk_no_rec.get_records = AsyncMock(return_value=[])
    wf_no_rec = AsyncBulkRecordSubmissionWorkflow(sdk_no_rec, skip_existing_subjects=False)

    batch = BatchSubmission(
        phase="registration",
        record_count=1,
        job=Job(batch_id="b_rec", state="COMPLETED"),
    )
    item = _SubmittedRegistrationItem(
        placeholder_key="UAT-1",
        form_key="REG",
        site_name="Site1",
        site_id=None,
        subject_oid=None,
        data={"AGE": 30},
        batch_id="b_rec",
    )
    summary_rec = JobPollSummary(
        study_key="study1",
        results={
            "b_rec": JobStatus(
                batch_id="b_rec",
                state="COMPLETED",
                results=[{"recordId": 501, "status": "SUCCESS"}],
            )
        },
        failures={},
        elapsed_total=0.0,
    )

    keys, err = await wf_no_rec._correlate_enrolled_subjects(
        study_key="study1",
        batch_item_groups=[(batch, [item])],
        summary=summary_rec,
        pre_existing=_PreExistingSubjectsSnapshot(set(), set(), set()),
        allow_record_lookup=False,
    )
    assert keys is None
    assert err is not None
    sdk_no_rec.get_records.assert_not_called()
    sdk_no_rec.get_subjects.assert_not_called()

    # 2. Non-list return from get_subjects caches None across multiple unresolved subject_oid items
    sdk_bad_type = MagicMock()
    sdk_bad_type.get_subjects = AsyncMock(return_value={"unexpected": "dict"})
    sdk_bad_type.get_records = AsyncMock(return_value=None)
    wf_bad = AsyncBulkRecordSubmissionWorkflow(sdk_bad_type, skip_existing_subjects=False)

    items_oid = [
        _SubmittedRegistrationItem(
            placeholder_key="UAT-1",
            form_key="REG",
            site_name="Site1",
            site_id=None,
            subject_oid="OID-1",
            data={"AGE": 30},
            batch_id="b_oid",
        ),
        _SubmittedRegistrationItem(
            placeholder_key="UAT-2",
            form_key="REG",
            site_name="Site1",
            site_id=None,
            subject_oid="OID-2",
            data={"AGE": 31},
            batch_id="b_oid",
        ),
    ]
    batch_oid = BatchSubmission(
        phase="registration",
        record_count=2,
        job=Job(batch_id="b_oid", state="COMPLETED"),
    )
    summary_empty = JobPollSummary(
        study_key="study1",
        results={"b_oid": JobStatus(batch_id="b_oid", state="COMPLETED", results=None)},
        failures={},
        elapsed_total=0.0,
    )

    keys2, err2 = await wf_bad._correlate_enrolled_subjects(
        study_key="study1",
        batch_item_groups=[(batch_oid, items_oid)],
        summary=summary_empty,
        pre_existing=_PreExistingSubjectsSnapshot(set(), set(), set()),
        allow_record_lookup=True,
    )
    assert keys2 is None
    assert err2 is not None
    sdk_bad_type.get_subjects.assert_awaited_once_with("study1", deleted=False)
    sdk_bad_type.get_records.assert_awaited_once_with("study1", deleted=False, form_key="REG")


@pytest.mark.asyncio
async def test_async_correlate_legacy_async_facade_methods_lazy():
    """Legacy async_get_subjects and async_get_records facade methods work lazily."""
    from imednet.models.records import Record
    from imednet.spi.utils import JobPollSummary
    from imednet_workflows.uat import AsyncBulkRecordSubmissionWorkflow
    from imednet_workflows.uat.submission import (
        _PreExistingSubjectsSnapshot,
        _SubmittedRegistrationItem,
    )

    class _LegacyAsyncSdk:
        def __init__(self) -> None:
            self.subjects_calls = 0
            self.records_calls = 0

        async def async_get_subjects(self, study_key: str, **filters: Any) -> list[Subject]:
            self.subjects_calls += 1
            assert filters == {"deleted": False}
            return [Subject(subject_id=77, subject_key="SUBJ-77", site_name="Site1")]

        async def async_get_records(self, study_key: str, **filters: Any) -> list[Record]:
            self.records_calls += 1
            assert filters == {"deleted": False, "form_key": "REG"}
            return [
                Record(record_id=700, form_key="REG", subject_key="SUBJ-77", record_data={"K": "V"})
            ]

    sdk = _LegacyAsyncSdk()
    wf = AsyncBulkRecordSubmissionWorkflow(sdk, skip_existing_subjects=False)  # type: ignore[arg-type]
    batch = BatchSubmission(
        phase="registration",
        record_count=1,
        job=Job(batch_id="b_leg", state="COMPLETED"),
    )
    item = _SubmittedRegistrationItem(
        placeholder_key="UAT-1",
        form_key="REG",
        site_name="Site1",
        site_id=None,
        subject_oid=None,
        data={"K": "V"},
        batch_id="b_leg",
    )
    pre_existing = _PreExistingSubjectsSnapshot(set(), set(), set())

    # Tier-1: 0 legacy calls
    keys1, err1 = await wf._correlate_enrolled_subjects(
        study_key="study1",
        batch_item_groups=[(batch, [item])],
        summary=JobPollSummary(
            study_key="study1",
            results={
                "b_leg": JobStatus(
                    batch_id="b_leg", state="COMPLETED", results=[{"subjectKey": "SUBJ-77"}]
                )
            },
            failures={},
            elapsed_total=0.0,
        ),
        pre_existing=pre_existing,
        allow_record_lookup=True,
    )
    assert err1 is None
    assert keys1 == ["SUBJ-77"]
    assert sdk.subjects_calls == 0
    assert sdk.records_calls == 0

    # Tier-2 subjectId: 1 async_get_subjects call, 0 async_get_records calls
    keys2, err2 = await wf._correlate_enrolled_subjects(
        study_key="study1",
        batch_item_groups=[(batch, [item])],
        summary=JobPollSummary(
            study_key="study1",
            results={
                "b_leg": JobStatus(batch_id="b_leg", state="COMPLETED", results=[{"subjectId": 77}])
            },
            failures={},
            elapsed_total=0.0,
        ),
        pre_existing=pre_existing,
        allow_record_lookup=True,
    )
    assert err2 is None
    assert keys2 == ["SUBJ-77"]
    assert sdk.subjects_calls == 1
    assert sdk.records_calls == 0

    # Tier-3 fallback: 1 more call to each
    keys3, err3 = await wf._correlate_enrolled_subjects(
        study_key="study1",
        batch_item_groups=[(batch, [item])],
        summary=JobPollSummary(
            study_key="study1",
            results={"b_leg": JobStatus(batch_id="b_leg", state="COMPLETED", results=None)},
            failures={},
            elapsed_total=0.0,
        ),
        pre_existing=pre_existing,
        allow_record_lookup=True,
    )
    assert err3 is None
    assert keys3 == ["SUBJ-77"]
    assert sdk.subjects_calls == 2
    assert sdk.records_calls == 1


@pytest.mark.asyncio
async def test_async_submit_two_phase_tier1_skips_correlation_fetches():
    """Full two-phase AsyncBulkRecordSubmissionWorkflow.submit() skips correlation fetches on Tier-1 hit."""
    from unittest.mock import AsyncMock

    from imednet_workflows.uat import AsyncBulkRecordSubmissionWorkflow

    sdk = MagicMock()
    submitted_payloads: list[list[dict[str, object]]] = []

    async def _create_record(
        study_key: str,
        payloads: list[dict[str, object]],
        email_notify: object = None,
    ) -> Job:
        submitted_payloads.append(payloads)
        return Job(batch_id=f"batch_{len(submitted_payloads)}", state="PENDING")

    sdk.create_record = AsyncMock(side_effect=_create_record)
    sdk.get_job = AsyncMock(
        return_value=JobStatus(
            batch_id="batch_1",
            state="COMPLETED",
            results=[{"subjectKey": "SUBJ-TIER1-001"}],
        )
    )
    sdk.get_subjects = AsyncMock(return_value=[])
    sdk.get_records = AsyncMock(return_value=[])

    wf = AsyncBulkRecordSubmissionWorkflow(
        sdk,
        skip_existing_subjects=False,
        registration_poll_interval=0.0,
    )
    rs_reg = GeneratedRecordSet(
        form_key="REG",
        form_name="Registration",
        test_type=RecordTestType.REGISTER_SUBJECT,
        payloads=[{"formKey": "REG", "siteName": "Site1", "data": {"AGE": 29}}],
        subject_keys=["UAT-PH-1"],
    )
    rs_data = GeneratedRecordSet(
        form_key="VIS",
        form_name="Visit",
        test_type=RecordTestType.CREATE_NEW_RECORD,
        payloads=[{"formKey": "VIS", "subjectKey": "UAT-PH-1", "data": {"BP": 120}}],
        subject_keys=["UAT-PH-1"],
    )

    result = await wf.submit("study1", [rs_reg, rs_data])

    assert result.enrolled_subject_keys == ["SUBJ-TIER1-001"]
    assert len(submitted_payloads) == 2
    assert submitted_payloads[1][0]["subjectKey"] == "SUBJ-TIER1-001"
    # Only the single pre-existing snapshot call before Phase 1; zero correlation fetches
    sdk.get_subjects.assert_awaited_once_with("study1")
    sdk.get_records.assert_not_called()


@pytest.mark.asyncio
async def test_correlate_get_records_filters_single_form_vs_multi_form():
    """Single-form batches pass form_key+deleted=False; multi-form batches pass deleted=False only."""
    from unittest.mock import AsyncMock

    from imednet.models.records import Record
    from imednet.spi.utils import JobPollSummary
    from imednet_workflows.uat import AsyncBulkRecordSubmissionWorkflow
    from imednet_workflows.uat.submission import (
        _PreExistingSubjectsSnapshot,
        _SubmittedRegistrationItem,
    )

    batch1 = BatchSubmission(
        phase="registration",
        record_count=1,
        job=Job(batch_id="b1", state="COMPLETED"),
    )
    batch2 = BatchSubmission(
        phase="registration",
        record_count=1,
        job=Job(batch_id="b2", state="COMPLETED"),
    )
    item_a = _SubmittedRegistrationItem(
        placeholder_key="UAT-1",
        form_key="REG_A",
        site_name="Site1",
        site_id=None,
        subject_oid=None,
        data={"CODE": "AAA"},
        batch_id="b1",
    )
    item_b = _SubmittedRegistrationItem(
        placeholder_key="UAT-2",
        form_key="REG_B",
        site_name="Site1",
        site_id=None,
        subject_oid=None,
        data={"CODE": "BBB"},
        batch_id="b2",
    )
    summary_multi = JobPollSummary(
        study_key="study1",
        results={
            "b1": JobStatus(batch_id="b1", state="COMPLETED", results=None),
            "b2": JobStatus(batch_id="b2", state="COMPLETED", results=None),
        },
        failures={},
        elapsed_total=0.0,
    )
    records = [
        Record(record_id=1, form_key="REG_A", subject_key="SUBJ-A", record_data={"CODE": "AAA"}),
        Record(record_id=2, form_key="REG_B", subject_key="SUBJ-B", record_data={"CODE": "BBB"}),
    ]
    subjects = [
        Subject(subject_id=101, subject_key="SUBJ-A", site_name="Site1"),
        Subject(subject_id=102, subject_key="SUBJ-B", site_name="Site1"),
    ]

    # Async multi-form: omits form_key so build_filter_string never mixes connectors
    async_sdk = MagicMock()
    async_sdk.get_records = AsyncMock(return_value=records)
    async_sdk.get_subjects = AsyncMock(return_value=subjects)
    async_wf = AsyncBulkRecordSubmissionWorkflow(async_sdk, skip_existing_subjects=False)
    keys, err = await async_wf._correlate_enrolled_subjects(
        study_key="study1",
        batch_item_groups=[(batch1, [item_a]), (batch2, [item_b])],
        summary=summary_multi,
        pre_existing=_PreExistingSubjectsSnapshot(set(), set(), set()),
        allow_record_lookup=True,
    )
    assert err is None
    assert keys == ["SUBJ-A", "SUBJ-B"]
    async_sdk.get_records.assert_awaited_once_with("study1", deleted=False)
    async_sdk.get_subjects.assert_awaited_once_with("study1", deleted=False)

    # Sync single-form: passes deleted=False and form_key="REG_A"
    sync_sdk = MagicMock()
    sync_sdk.get_records.return_value = [records[0]]
    sync_sdk.get_subjects.return_value = [subjects[0]]
    sync_wf = BulkRecordSubmissionWorkflow(sync_sdk, skip_existing_subjects=False)
    keys_single, err_single = await sync_wf._correlate_enrolled_subjects(
        study_key="study1",
        batch_item_groups=[(batch1, [item_a])],
        summary=JobPollSummary(
            study_key="study1",
            results={"b1": JobStatus(batch_id="b1", state="COMPLETED", results=None)},
            failures={},
            elapsed_total=0.0,
        ),
        pre_existing=_PreExistingSubjectsSnapshot(set(), set(), set()),
        allow_record_lookup=True,
    )
    assert err_single is None
    assert keys_single == ["SUBJ-A"]
    sync_sdk.get_records.assert_called_once_with("study1", deleted=False, form_key="REG_A")
    sync_sdk.get_subjects.assert_called_once_with("study1", deleted=False)

    # Sync multi-form: passes deleted=False only
    sync_sdk_multi = MagicMock()
    sync_sdk_multi.get_records.return_value = records
    sync_sdk_multi.get_subjects.return_value = subjects
    sync_wf_multi = BulkRecordSubmissionWorkflow(sync_sdk_multi, skip_existing_subjects=False)
    keys_multi, err_multi = await sync_wf_multi._correlate_enrolled_subjects(
        study_key="study1",
        batch_item_groups=[(batch1, [item_a]), (batch2, [item_b])],
        summary=summary_multi,
        pre_existing=_PreExistingSubjectsSnapshot(set(), set(), set()),
        allow_record_lookup=True,
    )
    assert err_multi is None
    assert keys_multi == ["SUBJ-A", "SUBJ-B"]
    sync_sdk_multi.get_records.assert_called_once_with("study1", deleted=False)
    sync_sdk_multi.get_subjects.assert_called_once_with("study1", deleted=False)


@pytest.mark.asyncio
async def test_async_correlate_tier2_fetches_records_and_subjects_concurrently():
    """Tier 2 payload correlation executes get_records and get_subjects concurrently via gather."""
    import asyncio

    from imednet.models.records import Record
    from imednet.spi.utils import JobPollSummary
    from imednet_workflows.uat import AsyncBulkRecordSubmissionWorkflow
    from imednet_workflows.uat.submission import (
        _PreExistingSubjectsSnapshot,
        _SubmittedRegistrationItem,
    )

    records_started = asyncio.Event()
    subjects_started = asyncio.Event()

    class _ConcurrentSdk:
        async def get_records(self, study_key: str, **filters: Any) -> list[Record]:
            records_started.set()
            # Would deadlock/timeout if get_subjects were awaited sequentially after get_records
            await asyncio.wait_for(subjects_started.wait(), timeout=2.0)
            return [
                Record(
                    record_id=1,
                    form_key="REG",
                    subject_id=101,
                    record_data={"CODE": "CONCURRENT"},
                )
            ]

        async def get_subjects(self, study_key: str, **filters: Any) -> list[Subject]:
            subjects_started.set()
            await asyncio.wait_for(records_started.wait(), timeout=2.0)
            return [Subject(subject_id=101, subject_key="SUBJ-CONC", site_name="Site1")]

    wf = AsyncBulkRecordSubmissionWorkflow(_ConcurrentSdk(), skip_existing_subjects=False)  # type: ignore[arg-type]
    batch = BatchSubmission(
        phase="registration",
        record_count=1,
        job=Job(batch_id="b_conc", state="COMPLETED"),
    )
    item = _SubmittedRegistrationItem(
        placeholder_key="UAT-1",
        form_key="REG",
        site_name="Site1",
        site_id=None,
        subject_oid=None,
        data={"CODE": "CONCURRENT"},
        batch_id="b_conc",
    )
    summary = JobPollSummary(
        study_key="study1",
        results={"b_conc": JobStatus(batch_id="b_conc", state="COMPLETED", results=None)},
        failures={},
        elapsed_total=0.0,
    )

    keys, err = await wf._correlate_enrolled_subjects(
        study_key="study1",
        batch_item_groups=[(batch, [item])],
        summary=summary,
        pre_existing=_PreExistingSubjectsSnapshot(set(), set(), set()),
        allow_record_lookup=True,
    )
    assert err is None
    assert keys == ["SUBJ-CONC"]


@pytest.mark.asyncio
async def test_indexed_tier2_correlation_parity_on_coerced_and_ambiguous_payloads():
    """Indexed Tier 2 lookup matches numeric/boolean coercions and fails closed on ambiguity."""
    from unittest.mock import AsyncMock

    from imednet.models.records import Record
    from imednet.spi.utils import JobPollSummary
    from imednet_workflows.uat import AsyncBulkRecordSubmissionWorkflow
    from imednet_workflows.uat.submission import (
        _PreExistingSubjectsSnapshot,
        _SubmittedRegistrationItem,
    )

    sdk = MagicMock()
    sdk.get_subjects = AsyncMock(
        return_value=[
            Subject(subject_id=1, subject_key="SUBJ-NUM", site_name="Site1"),
            Subject(subject_id=2, subject_key="SUBJ-BOOL", site_name="Site1"),
            Subject(subject_id=3, subject_key="SUBJ-CASE", site_name="Site1"),
            Subject(subject_id=4, subject_key="SUBJ-DEL", site_name="Site1", deleted=True),
        ]
    )
    sdk.get_records = AsyncMock(
        return_value=[
            Record(
                record_id=10,
                form_key="REG",
                subject_key="SUBJ-NUM",
                record_data={"DOSE": 1, "FLAG": "True", "TAG": "ALPHA"},
            ),
            Record(
                record_id=11,
                form_key="REG",
                subject_key="SUBJ-BOOL",
                record_data={"DOSE": "2.00", "FLAG": False, "TAG": "BETA"},
            ),
            Record(
                record_id=12,
                form_key="REG",
                subject_key="SUBJ-CASE",
                record_data={"FLAG": "TRUE", "TAG": "GAMMA"},
            ),
            Record(
                record_id=13,
                form_key="REG",
                subject_key="SUBJ-DEL",
                record_data={"DOSE": 99, "TAG": "DELETED"},
            ),
        ]
    )
    wf = AsyncBulkRecordSubmissionWorkflow(sdk, skip_existing_subjects=False)
    batch = BatchSubmission(
        phase="registration",
        record_count=2,
        job=Job(batch_id="b_coerce", state="COMPLETED"),
    )
    items = [
        _SubmittedRegistrationItem(
            placeholder_key="UAT-1",
            form_key="REG",
            site_name="Site1",
            site_id=None,
            subject_oid=None,
            data={"DOSE": "1.0", "FLAG": True, "TAG": "ALPHA"},
            batch_id="b_coerce",
        ),
        _SubmittedRegistrationItem(
            placeholder_key="UAT-2",
            form_key="REG",
            site_name="Site1",
            site_id=None,
            subject_oid=None,
            data={"DOSE": 2, "FLAG": "false", "TAG": "BETA"},
            batch_id="b_coerce",
        ),
    ]
    summary = JobPollSummary(
        study_key="study1",
        results={"b_coerce": JobStatus(batch_id="b_coerce", state="COMPLETED", results=None)},
        failures={},
        elapsed_total=0.0,
    )

    keys, err = await wf._correlate_enrolled_subjects(
        study_key="study1",
        batch_item_groups=[(batch, items)],
        summary=summary,
        pre_existing=_PreExistingSubjectsSnapshot(set(), set(), set()),
        allow_record_lookup=True,
    )
    assert err is None
    assert keys == ["SUBJ-NUM", "SUBJ-BOOL"]

    # Negative case: string "true" vs string "TRUE" share coarse bucket but must NOT match
    item_case_mismatch = _SubmittedRegistrationItem(
        placeholder_key="UAT-3",
        form_key="REG",
        site_name="Site1",
        site_id=None,
        subject_oid=None,
        data={"FLAG": "true", "TAG": "GAMMA"},
        batch_id="b_coerce",
    )
    keys_mismatch, err_mismatch = await wf._correlate_enrolled_subjects(
        study_key="study1",
        batch_item_groups=[(batch, [item_case_mismatch])],
        summary=summary,
        pre_existing=_PreExistingSubjectsSnapshot(set(), set(), set()),
        allow_record_lookup=True,
    )
    assert keys_mismatch is None
    assert err_mismatch is not None
    assert "no matching enrollment record found" in err_mismatch

    # Deleted subject in subjects_by_key must still be excluded
    item_deleted = _SubmittedRegistrationItem(
        placeholder_key="UAT-4",
        form_key="REG",
        site_name="Site1",
        site_id=None,
        subject_oid=None,
        data={"DOSE": 99, "TAG": "DELETED"},
        batch_id="b_coerce",
    )
    keys_del, err_del = await wf._correlate_enrolled_subjects(
        study_key="study1",
        batch_item_groups=[(batch, [item_deleted])],
        summary=summary,
        pre_existing=_PreExistingSubjectsSnapshot(set(), set(), set()),
        allow_record_lookup=True,
    )
    assert keys_del is None
    assert err_del is not None
    assert "no matching enrollment record found" in err_del

    # Ambiguous two records matching same coerced payload must fail closed
    sdk_ambig = MagicMock()
    sdk_ambig.get_subjects = AsyncMock(
        return_value=[
            Subject(subject_id=1, subject_key="SUBJ-1", site_name="Site1"),
            Subject(subject_id=2, subject_key="SUBJ-2", site_name="Site1"),
        ]
    )
    sdk_ambig.get_records = AsyncMock(
        return_value=[
            Record(record_id=1, form_key="REG", subject_key="SUBJ-1", record_data={"DOSE": 1}),
            Record(record_id=2, form_key="REG", subject_key="SUBJ-2", record_data={"DOSE": "1.0"}),
        ]
    )
    wf_ambig = AsyncBulkRecordSubmissionWorkflow(sdk_ambig, skip_existing_subjects=False)
    keys_ambig, err_ambig = await wf_ambig._correlate_enrolled_subjects(
        study_key="study1",
        batch_item_groups=[
            (
                batch,
                [
                    _SubmittedRegistrationItem(
                        placeholder_key="UAT-1",
                        form_key="REG",
                        site_name="Site1",
                        site_id=None,
                        subject_oid=None,
                        data={"DOSE": 1.0},
                        batch_id="b_coerce",
                    )
                ],
            )
        ],
        summary=summary,
        pre_existing=_PreExistingSubjectsSnapshot(set(), set(), set()),
        allow_record_lookup=True,
    )
    assert keys_ambig is None
    assert err_ambig is not None
    assert "expected 1 matching subject, found 2" in err_ambig
