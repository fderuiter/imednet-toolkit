"""Unit tests verifying ResultResolutionPolicy inheritance and overrides across workflows."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
import respx

from imednet import AsyncImednetSDK, ImednetSDK, ResultResolutionPolicy
from imednet.models.jobs import Job
from imednet_workflows.record_update import AsyncRecordUpdateWorkflow, RecordUpdateWorkflow
from imednet_workflows.register_subjects import RegisterSubjectsWorkflow
from imednet_workflows.uat.engine import UATExecutionEngine
from imednet_workflows.uat.generator import GeneratedRecordSet
from imednet_workflows.uat.models import RecordTestType
from imednet_workflows.uat.orchestrator import AsyncUATWorkflow, UATWorkflow
from imednet_workflows.uat.submission import (
    AsyncBulkRecordSubmissionWorkflow,
    BatchSubmission,
    BulkRecordSubmissionWorkflow,
    SubmissionResult,
)

BASE_URL = "https://mock.imednet.test"
STUDY_KEY = "STUDY1"
BATCH_ID = "BATCH-WF-1"
RESULT_URL = f"{BASE_URL}/api/v1/edc/studies/{STUDY_KEY}/jobs/{BATCH_ID}/result"


def _mount_standard_job_routes(router: respx.MockRouter) -> respx.Route:
    """Mount POST /records, GET /jobs/{batch}, GET /sites, GET /subjects, and GET /result."""
    router.post(f"{BASE_URL}/api/v1/edc/studies/{STUDY_KEY}/records").mock(
        return_value=httpx.Response(
            200,
            json={"jobId": "JOB-WF-1", "batchId": BATCH_ID, "state": "QUEUED"},
        )
    )
    router.get(f"{BASE_URL}/api/v1/edc/studies/{STUDY_KEY}/jobs/{BATCH_ID}").mock(
        return_value=httpx.Response(
            200,
            json={
                "jobId": "JOB-WF-1",
                "batchId": BATCH_ID,
                "state": "COMPLETED",
                "progress": 100,
                "resultUrl": RESULT_URL,
            },
        )
    )
    router.get(f"{BASE_URL}/api/v1/edc/studies/{STUDY_KEY}/sites").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "siteId": 1,
                        "siteName": "Site 01",
                        "siteEnrollmentStatus": "Enrollment Open",
                    }
                ],
                "metadata": {"totalPages": 1, "totalElements": 1},
            },
        )
    )
    router.get(f"{BASE_URL}/api/v1/edc/studies/{STUDY_KEY}/subjects").mock(
        return_value=httpx.Response(
            200,
            json={"data": [], "metadata": {"totalPages": 1, "totalElements": 0}},
        )
    )
    router.get(f"{BASE_URL}/api/v1/edc/studies/{STUDY_KEY}/variables").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "variableId": 1,
                        "variableName": "V_AGE",
                        "variableType": "integer",
                        "formId": 10,
                        "formKey": "F_DM",
                    },
                    {
                        "variableId": 2,
                        "variableName": "INIT",
                        "variableType": "text",
                        "formId": 20,
                        "formKey": "F_REG",
                    },
                ],
                "metadata": {"totalPages": 1, "totalElements": 2},
            },
        )
    )
    router.get(f"{BASE_URL}/api/v1/edc/studies/{STUDY_KEY}/forms").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {"formId": 10, "formKey": "F_DM", "formName": "Demographics"},
                    {"formId": 20, "formKey": "F_REG", "formName": "Registration"},
                ],
                "metadata": {"totalPages": 1, "totalElements": 2},
            },
        )
    )
    return router.get(RESULT_URL).mock(
        return_value=httpx.Response(
            200,
            json=[{"recordId": 101, "subjectKey": "SUBJ-01", "status": "COMPLETED"}],
        )
    )


def test_record_update_workflow_sync_inherits_never_and_honors_override() -> None:
    """RecordUpdateWorkflow sync methods inherit NEVER policy and honor resolve_results=True."""
    with respx.mock(assert_all_called=False) as router:
        result_route = _mount_standard_job_routes(router)
        sdk_never = ImednetSDK(
            api_key="k",  # pragma: allowlist secret
            security_key="s",  # pragma: allowlist secret
            base_url=BASE_URL,
            result_resolution_policy=ResultResolutionPolicy.NEVER,
        )
        try:
            wf = RecordUpdateWorkflow(sdk_never)
            wf.create_or_update_records(
                study_key=STUDY_KEY,
                records_data=[{"formKey": "F_DM", "subjectKey": "SUBJ-01", "data": {"V_AGE": 40}}],
                wait_for_completion=True,
                poll_interval=0,
            )
            assert result_route.call_count == 0

            # Single-record helper also inherits NEVER
            wf.create_new_record(
                study_key=STUDY_KEY,
                form_identifier="F_DM",
                subject_identifier="SUBJ-01",
                data={"V_AGE": 41},
                wait_for_completion=True,
                poll_interval=0,
            )
            assert result_route.call_count == 0

            # Explicit resolve_results=True overrides NEVER on single-record helper
            wf.create_new_record(
                study_key=STUDY_KEY,
                form_identifier="F_DM",
                subject_identifier="SUBJ-01",
                data={"V_AGE": 42},
                wait_for_completion=True,
                poll_interval=0,
                resolve_results=True,
            )
            assert result_route.call_count == 1
        finally:
            sdk_never.close()

        # Default IF_RESULT_URL fetches /result
        sdk_default = ImednetSDK(
            api_key="k",  # pragma: allowlist secret
            security_key="s",  # pragma: allowlist secret
            base_url=BASE_URL,
        )
        try:
            wf_default = RecordUpdateWorkflow(sdk_default)
            wf_default.create_or_update_records(
                study_key=STUDY_KEY,
                records_data=[{"formKey": "F_DM", "subjectKey": "SUBJ-01", "data": {"V_AGE": 43}}],
                wait_for_completion=True,
                poll_interval=0,
            )
            assert result_route.call_count == 2
        finally:
            sdk_default.close()


@pytest.mark.asyncio
async def test_record_update_workflow_async_inherits_never_and_honors_override() -> None:
    """Async RecordUpdateWorkflow inherits NEVER policy and honors resolve_results=True."""
    with respx.mock(assert_all_called=False) as router:
        result_route = _mount_standard_job_routes(router)
        async with AsyncImednetSDK(
            api_key="k",  # pragma: allowlist secret
            security_key="s",  # pragma: allowlist secret
            base_url=BASE_URL,
            result_resolution_policy=ResultResolutionPolicy.NEVER,
        ) as sdk_never:
            wf = AsyncRecordUpdateWorkflow(sdk_never)
            await wf.create_or_update_records_batch(
                study_key=STUDY_KEY,
                records_data=[{"formKey": "F_DM", "subjectKey": "SUBJ-01", "data": {"V_AGE": 40}}],
                wait_for_completion=True,
                poll_interval=0,
            )
            assert result_route.call_count == 0

            summary = await wf.create_or_update_records_batch(
                study_key=STUDY_KEY,
                records_data=[{"formKey": "F_DM", "subjectKey": "SUBJ-01", "data": {"V_AGE": 41}}],
                wait_for_completion=True,
                poll_interval=0,
                resolve_results=True,
            )
            assert result_route.call_count == 1
            assert summary.poll_summary is not None
            assert summary.poll_summary.results[BATCH_ID].results is not None


def test_register_subjects_workflow_sync_inherits_never_and_honors_override() -> None:
    """RegisterSubjectsWorkflow inherits NEVER policy and honors resolve_results=True."""
    with respx.mock(assert_all_called=False) as router:
        result_route = _mount_standard_job_routes(router)
        sdk_never = ImednetSDK(
            api_key="k",  # pragma: allowlist secret
            security_key="s",  # pragma: allowlist secret
            base_url=BASE_URL,
            result_resolution_policy=ResultResolutionPolicy.NEVER,
        )
        try:
            wf = RegisterSubjectsWorkflow(sdk_never)
            summary = wf.register_subjects_batch(
                study_key=STUDY_KEY,
                subjects=[{"formKey": "F_REG", "siteName": "Site 01", "data": {"INIT": "AB"}}],
                wait_for_completion=True,
                poll_interval=0,
                skip_existing=False,
            )
            assert result_route.call_count == 0
            assert summary.poll_summary is not None
            assert summary.poll_summary.results[BATCH_ID].results is None

            summary_override = wf.register_subjects_batch(
                study_key=STUDY_KEY,
                subjects=[{"formKey": "F_REG", "siteName": "Site 01", "data": {"INIT": "CD"}}],
                wait_for_completion=True,
                poll_interval=0,
                skip_existing=False,
                resolve_results=True,
            )
            assert result_route.call_count == 1
            assert summary_override.poll_summary is not None
            assert summary_override.poll_summary.results[BATCH_ID].results is not None
        finally:
            sdk_never.close()


def test_bulk_submission_and_uat_pollers_inherit_never_and_honor_override() -> None:
    """BulkRecordSubmissionWorkflow, UATExecutionEngine, and UATWorkflow honor NEVER policy."""
    with respx.mock(assert_all_called=False) as router:
        result_route = _mount_standard_job_routes(router)
        sdk_never = ImednetSDK(
            api_key="k",  # pragma: allowlist secret
            security_key="s",  # pragma: allowlist secret
            base_url=BASE_URL,
            result_resolution_policy=ResultResolutionPolicy.NEVER,
        )
        try:
            reg_set = GeneratedRecordSet(
                form_key="F_REG",
                form_name="Registration",
                test_type=RecordTestType.REGISTER_SUBJECT,
                subject_keys=["SUBJ-01"],
                payloads=[{"formKey": "F_REG", "siteName": "Site 01", "data": {"INIT": "AB"}}],
            )
            bulk = BulkRecordSubmissionWorkflow(
                sdk_never,
                registration_poll_interval=0.0,
                skip_existing_subjects=False,
            )
            bulk.submit(STUDY_KEY, [reg_set])
            assert result_route.call_count == 0

            # Explicit override on submit() fetches /result
            bulk_override = BulkRecordSubmissionWorkflow(
                sdk_never,
                registration_poll_interval=0.0,
                skip_existing_subjects=False,
            )
            bulk_override.submit(STUDY_KEY, [reg_set], resolve_results=True)
            assert result_route.call_count == 1

            # UATExecutionEngine verification polling inherits NEVER
            engine = UATExecutionEngine(sdk_never, Mock(business_logic=[]))
            summary_engine = engine._poll_verification_batches(
                STUDY_KEY, [BATCH_ID], interval=0.0, timeout=10.0
            )
            assert result_route.call_count == 1
            assert summary_engine.results[BATCH_ID].results is None

            # UATWorkflow.monitor inherits NEVER
            uat_wf = UATWorkflow(sdk_never, poll_interval=0.0, poll_timeout=10.0)
            sub_result = SubmissionResult(
                study_key=STUDY_KEY,
                started_at=datetime.now(UTC),
                registration_batches=[
                    BatchSubmission(
                        batch_index=0,
                        phase="registration",
                        record_count=1,
                        job=Job(job_id="JOB-WF-1", batch_id=BATCH_ID, state="QUEUED"),
                    )
                ],
            )
            summary_uat = uat_wf.monitor(STUDY_KEY, sub_result)
            assert result_route.call_count == 1
            assert summary_uat.results[BATCH_ID].results is None
        finally:
            sdk_never.close()


@pytest.mark.asyncio
async def test_async_bulk_submission_and_async_uat_monitor_inherit_never() -> None:
    """AsyncBulkRecordSubmissionWorkflow and AsyncUATWorkflow.monitor honor NEVER policy."""
    with respx.mock(assert_all_called=False) as router:
        result_route = _mount_standard_job_routes(router)
        async with AsyncImednetSDK(
            api_key="k",  # pragma: allowlist secret
            security_key="s",  # pragma: allowlist secret
            base_url=BASE_URL,
            result_resolution_policy=ResultResolutionPolicy.NEVER,
        ) as sdk_never:
            reg_set = GeneratedRecordSet(
                form_key="F_REG",
                form_name="Registration",
                test_type=RecordTestType.REGISTER_SUBJECT,
                subject_keys=["SUBJ-01"],
                payloads=[{"formKey": "F_REG", "siteName": "Site 01", "data": {"INIT": "EF"}}],
            )
            bulk = AsyncBulkRecordSubmissionWorkflow(
                sdk_never,
                registration_poll_interval=0.0,
                skip_existing_subjects=False,
            )
            await bulk.submit(STUDY_KEY, [reg_set])
            assert result_route.call_count == 0

            bulk_override = AsyncBulkRecordSubmissionWorkflow(
                sdk_never,
                registration_poll_interval=0.0,
                skip_existing_subjects=False,
            )
            await bulk_override.submit(STUDY_KEY, [reg_set], resolve_results=True)
            assert result_route.call_count == 1

            uat_wf = AsyncUATWorkflow(sdk_never, poll_interval=0.0, poll_timeout=10.0)
            sub_result = SubmissionResult(
                study_key=STUDY_KEY,
                started_at=datetime.now(UTC),
                registration_batches=[
                    BatchSubmission(
                        batch_index=0,
                        phase="registration",
                        record_count=1,
                        job=Job(job_id="JOB-WF-1", batch_id=BATCH_ID, state="QUEUED"),
                    )
                ],
            )
            summary: Any = await uat_wf.monitor(STUDY_KEY, sub_result)
            assert result_route.call_count == 1
            assert summary.results[BATCH_ID].results is None
