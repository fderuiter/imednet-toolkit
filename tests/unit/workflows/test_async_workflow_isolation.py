"""Tests for async workflow sibling hierarchy and concurrent asyncio.gather isolation."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import MagicMock

import pytest

from imednet.spi.models import Form, Interval, Job, JobStatus, Record, Site, Subject, Variable
from imednet_workflows.record_mapper import AsyncRecordMapper, RecordMapper
from imednet_workflows.uat.generator import GeneratedRecordSet
from imednet_workflows.uat.models import RecordTestType
from imednet_workflows.uat.orchestrator import AsyncUATWorkflow, UATWorkflow
from imednet_workflows.uat.submission import (
    AsyncBulkRecordSubmissionWorkflow,
    BulkRecordSubmissionWorkflow,
    InvalidSubmissionPhaseTransitionError,
    SubmissionPhase,
)


class _AsyncMapperStubSdk:
    """Deterministic async facade stub serving isolated data for two studies."""

    def __init__(self) -> None:
        self.mapper: AsyncRecordMapper | None = None
        self.sdk_identities_seen: list[bool] = []
        self._forms_by_study: dict[str, list[Form]] = {
            "STUDY_A": [
                Form(form_id=10, form_key="AE", form_name="Adverse Events A"),
            ],
            "STUDY_B": [
                Form(form_id=20, form_key="AE", form_name="Adverse Events B"),
            ],
        }
        self._vars_by_study: dict[str, list[Variable]] = {
            "STUDY_A": [
                Variable(
                    form_id=10,
                    form_key="AE",
                    variable_name="AETERM",
                    label="Term A",
                    variable_type="text",
                ),
                Variable(
                    form_id=10,
                    form_key="AE",
                    variable_name="ALPHA_ONLY",
                    label="Alpha Only",
                    variable_type="text",
                ),
            ],
            "STUDY_B": [
                Variable(
                    form_id=20,
                    form_key="AE",
                    variable_name="AETERM",
                    label="Term B",
                    variable_type="text",
                ),
                Variable(
                    form_id=20,
                    form_key="AE",
                    variable_name="BETA_ONLY",
                    label="Beta Only",
                    variable_type="text",
                ),
            ],
        }
        self._sites_by_study: dict[str, list[Site]] = {
            "STUDY_A": [Site(site_id=1, site_name="Site Alpha")],
            "STUDY_B": [Site(site_id=2, site_name="Site Beta")],
        }
        self._intervals_by_study: dict[str, list[Interval]] = {
            "STUDY_A": [
                Interval(
                    interval_id=100,
                    interval_name="Visit Alpha",
                    forms=[{"form_id": 10, "form_key": "AE", "form_name": "Adverse Events A"}],
                )
            ],
            "STUDY_B": [
                Interval(
                    interval_id=200,
                    interval_name="Visit Beta",
                    forms=[{"form_id": 20, "form_key": "AE", "form_name": "Adverse Events B"}],
                )
            ],
        }
        self._records_by_study: dict[str, list[Record]] = {
            "STUDY_A": [
                Record(
                    record_id=1001,
                    study_key="STUDY_A",
                    subject_key="SUBJ-A-1",
                    form_id=10,
                    form_key="AE",
                    visit_id=100,
                    interval_id=100,
                    site_id=1,
                    record_data={"AETERM": "Headache A", "ALPHA_ONLY": "val-a"},
                )
            ],
            "STUDY_B": [
                Record(
                    record_id=2001,
                    study_key="STUDY_B",
                    subject_key="SUBJ-B-1",
                    form_id=20,
                    form_key="AE",
                    visit_id=200,
                    interval_id=200,
                    site_id=2,
                    record_data={"AETERM": "Nausea B", "BETA_ONLY": "val-b"},
                )
            ],
        }

    def _record_sdk_identity(self) -> None:
        if self.mapper is not None:
            self.sdk_identities_seen.append(self.mapper.sdk is self)

    async def _interleave(self, study_key: str) -> None:
        # Stagger sleeps so STUDY_A and STUDY_B interleave on every await point.
        await asyncio.sleep(0.015 if study_key == "STUDY_A" else 0.005)
        self._record_sdk_identity()

    async def get_variables(self, study_key: str, **_kwargs: Any) -> list[Variable]:
        await self._interleave(study_key)
        return list(self._vars_by_study[study_key])

    async def get_forms(self, study_key: str, **_kwargs: Any) -> list[Form]:
        await self._interleave(study_key)
        return list(self._forms_by_study[study_key])

    async def get_sites(self, study_key: str, **_kwargs: Any) -> list[Site]:
        await self._interleave(study_key)
        return list(self._sites_by_study[study_key])

    async def get_intervals(self, study_key: str, **_kwargs: Any) -> list[Interval]:
        await self._interleave(study_key)
        return list(self._intervals_by_study[study_key])

    async def get_visits(self, study_key: str, **_kwargs: Any) -> list[Any]:
        await self._interleave(study_key)
        return []

    async def get_records(self, study_key: str, **_kwargs: Any) -> list[Record]:
        await self._interleave(study_key)
        return list(self._records_by_study[study_key])


class _AsyncBulkSubmissionStubSdk:
    """Deterministic async facade stub for two-phase BulkRecordSubmissionWorkflow tests."""

    def __init__(self) -> None:
        self.workflow: AsyncBulkRecordSubmissionWorkflow | None = None
        self.sdk_identities_seen: list[bool] = []
        self.registered_studies: set[str] = set()
        self.phase2_payloads_by_study: dict[str, list[dict[str, Any]]] = {
            "STUDY_A": [],
            "STUDY_B": [],
        }

    def _check_sdk(self) -> None:
        if self.workflow is not None:
            self.sdk_identities_seen.append(self.workflow.sdk is self)

    async def _interleave(self, study_key: str) -> None:
        await asyncio.sleep(0.015 if study_key == "STUDY_A" else 0.005)
        self._check_sdk()

    async def get_subjects(self, study_key: str, **_kwargs: Any) -> list[Subject]:
        await self._interleave(study_key)
        if study_key == "STUDY_A":
            subjects = [Subject(subject_key="A-EXISTING", site_name="Site A")]
            if "STUDY_A" in self.registered_studies:
                subjects.append(Subject(subject_key="A-ENROLLED-1", site_name="Site A"))
            return subjects
        subjects = [Subject(subject_key="B-EXISTING", site_name="Site B")]
        if "STUDY_B" in self.registered_studies:
            subjects.append(Subject(subject_key="B-ENROLLED-1", site_name="Site B"))
        return subjects

    async def get_records(self, study_key: str, **_kwargs: Any) -> list[Record]:
        await self._interleave(study_key)
        if study_key not in self.registered_studies:
            return []
        if study_key == "STUDY_A":
            return [
                Record(
                    record_id=9001,
                    study_key="STUDY_A",
                    subject_key="A-ENROLLED-1",
                    form_id=1,
                    form_key="REG",
                    record_data={"X": "1"},
                )
            ]
        return [
            Record(
                record_id=9002,
                study_key="STUDY_B",
                subject_key="B-ENROLLED-1",
                form_id=1,
                form_key="REG",
                record_data={"X": "1"},
            )
        ]

    async def create_record(
        self,
        study_key: str,
        records_data: list[dict[str, Any]],
        **_kwargs: Any,
    ) -> Job:
        await self._interleave(study_key)
        if records_data and records_data[0].get("formKey") == "REG":
            self.registered_studies.add(study_key)
            return Job(batch_id=f"{study_key}-REG-BATCH", state="PENDING")
        self.phase2_payloads_by_study[study_key].extend(records_data)
        return Job(batch_id=f"{study_key}-DATA-BATCH", state="PENDING")

    async def get_job(self, study_key: str, batch_id: str) -> JobStatus:
        await self._interleave(study_key)
        return JobStatus(batch_id=batch_id, state="COMPLETED")


class _AsyncUATStubSdk:
    """Deterministic async facade stub for AsyncUATWorkflow dry-run concurrency tests."""

    def __init__(self) -> None:
        self.workflow: AsyncUATWorkflow | None = None
        self.sdk_identities_seen: list[bool] = []

    def _check_sdk(self) -> None:
        if self.workflow is not None:
            self.sdk_identities_seen.append(self.workflow._sdk is self)

    async def _interleave(self, study_key: str) -> None:
        await asyncio.sleep(0.015 if study_key == "STUDY_A" else 0.005)
        self._check_sdk()

    async def get_forms(self, study_key: str, **_kwargs: Any) -> list[Form]:
        await self._interleave(study_key)
        return [
            Form(
                form_id=1,
                form_key=f"REG_{study_key}",
                form_name="Enrollment",
                form_type="Enrollment",
            ),
        ]

    async def get_variables(self, study_key: str, **_kwargs: Any) -> list[Variable]:
        await self._interleave(study_key)
        return [
            Variable(
                form_id=1,
                form_key=f"REG_{study_key}",
                variable_name="SUBJ_INIT",
                variable_key="SUBJ_INIT",
                variable_type="Text",
            )
        ]

    async def get_intervals(self, study_key: str, **_kwargs: Any) -> list[Interval]:
        await self._interleave(study_key)
        return []

    async def get_sites(self, study_key: str, **_kwargs: Any) -> list[Site]:
        await self._interleave(study_key)
        return [Site(site_name=f"Site_{study_key}", site_enrollment_status="Active")]


def test_async_workflows_do_not_inherit_from_sync_classes() -> None:
    """Async workflows must be sibling subclasses of shared bases, not sync subclasses."""
    mock_async_sdk = MagicMock()

    async_mapper = AsyncRecordMapper(mock_async_sdk)
    async_uat = AsyncUATWorkflow(mock_async_sdk)
    async_submission = AsyncBulkRecordSubmissionWorkflow(mock_async_sdk)

    assert not isinstance(async_mapper, RecordMapper)
    assert not isinstance(async_uat, UATWorkflow)
    assert not isinstance(async_submission, BulkRecordSubmissionWorkflow)

    assert not issubclass(AsyncRecordMapper, RecordMapper)
    assert not issubclass(AsyncUATWorkflow, UATWorkflow)
    assert not issubclass(AsyncBulkRecordSubmissionWorkflow, BulkRecordSubmissionWorkflow)


@pytest.mark.asyncio
async def test_async_record_mapper_concurrent_gather_preserves_sdk_and_isolates_studies() -> None:
    """Shared AsyncRecordMapper must never mutate self.sdk or leak study state under gather."""
    stub_sdk = _AsyncMapperStubSdk()
    mapper = AsyncRecordMapper(stub_sdk, mask_phi=False)  # type: ignore[arg-type]
    stub_sdk.mapper = mapper

    df_a, df_b = await asyncio.gather(
        mapper.dataframe("STUDY_A", use_labels_as_columns=True),
        mapper.dataframe("STUDY_B", use_labels_as_columns=True),
    )
    assert "Term A" in df_a.columns and "Alpha Only" in df_a.columns
    assert "Beta Only" not in df_a.columns
    assert df_a["Alpha Only"].tolist() == ["val-a"]

    assert "Term B" in df_b.columns and "Beta Only" in df_b.columns
    assert "Alpha Only" not in df_b.columns
    assert df_b["Beta Only"].tolist() == ["val-b"]

    hier_a, hier_b = await asyncio.gather(
        mapper.build_hierarchy("STUDY_A"),
        mapper.build_hierarchy("STUDY_B"),
    )
    assert [node["subject_key"] for node in hier_a] == ["SUBJ-A-1"]
    assert [node["subject_key"] for node in hier_b] == ["SUBJ-B-1"]

    sdtm_a, sdtm_b = await asyncio.gather(
        mapper.sdtm_dataframe("STUDY_A", "AE"),
        mapper.sdtm_dataframe("STUDY_B", "AE"),
    )
    assert sdtm_a["STUDYID"].tolist() == ["STUDY_A"]
    assert sdtm_b["STUDYID"].tolist() == ["STUDY_B"]

    djson_a, djson_b = await asyncio.gather(
        mapper.to_dataset_json("STUDY_A"),
        mapper.to_dataset_json("STUDY_B"),
    )
    assert djson_a.study_oid == "STUDY_A"
    assert djson_b.study_oid == "STUDY_B"

    bundle_a, bundle_b = await asyncio.gather(
        mapper.to_dataset_json_bundle("STUDY_A"),
        mapper.to_dataset_json_bundle("STUDY_B"),
    )
    assert bundle_a.study_oid == "STUDY_A"
    assert bundle_b.study_oid == "STUDY_B"

    assert mapper.sdk is stub_sdk
    assert stub_sdk.sdk_identities_seen
    assert all(stub_sdk.sdk_identities_seen)


@pytest.mark.asyncio
async def test_async_bulk_submission_concurrent_gather_preserves_sdk_and_isolates_correlation() -> (
    None
):
    """Shared AsyncBulkRecordSubmissionWorkflow isolates snapshots/correlation and keeps self.sdk."""
    stub_sdk = _AsyncBulkSubmissionStubSdk()
    workflow = AsyncBulkRecordSubmissionWorkflow(
        stub_sdk,  # type: ignore[arg-type]
        registration_poll_interval=0.001,
        skip_existing_subjects=False,
    )
    stub_sdk.workflow = workflow

    def _record_sets(study_prefix: str) -> list[GeneratedRecordSet]:
        return [
            GeneratedRecordSet(
                form_key="REG",
                form_name="Registration",
                test_type=RecordTestType.REGISTER_SUBJECT,
                payloads=[
                    {"formKey": "REG", "siteName": f"Site {study_prefix}", "data": {"X": "1"}}
                ],
                subject_keys=[f"PLACEHOLDER-{study_prefix}-1"],
            ),
            GeneratedRecordSet(
                form_key="VISIT1",
                form_name="Visit 1",
                test_type=RecordTestType.UPDATE_SCHEDULED_RECORD,
                payloads=[
                    {
                        "formKey": "VISIT1",
                        "subjectKey": f"PLACEHOLDER-{study_prefix}-1",
                        "data": {"Y": "2"},
                    }
                ],
                subject_keys=[f"PLACEHOLDER-{study_prefix}-1"],
            ),
        ]

    res_a, res_b = await asyncio.gather(
        workflow.submit("STUDY_A", _record_sets("A")),
        workflow.submit("STUDY_B", _record_sets("B")),
    )

    assert res_a.study_key == "STUDY_A"
    assert res_b.study_key == "STUDY_B"
    assert stub_sdk.phase2_payloads_by_study["STUDY_A"][0]["subjectKey"] == "A-ENROLLED-1"
    assert stub_sdk.phase2_payloads_by_study["STUDY_B"][0]["subjectKey"] == "B-ENROLLED-1"

    assert workflow.sdk is stub_sdk
    assert stub_sdk.sdk_identities_seen
    assert all(stub_sdk.sdk_identities_seen)
    assert workflow.phase == SubmissionPhase.COMPLETED

    # Sequential lifecycle guard remains intact after completion.
    with pytest.raises(InvalidSubmissionPhaseTransitionError):
        await workflow.submit("STUDY_A", [])

    workflow.reset()
    assert workflow.phase == SubmissionPhase.PENDING


@pytest.mark.asyncio
async def test_async_uat_workflow_concurrent_gather_preserves_sdk_and_isolates_runs() -> None:
    """Shared AsyncUATWorkflow isolates concurrent runs and never mutates _sdk."""
    stub_sdk = _AsyncUATStubSdk()
    workflow = AsyncUATWorkflow(stub_sdk)  # type: ignore[arg-type]
    stub_sdk.workflow = workflow

    res_a, res_b = await asyncio.gather(
        workflow.run("STUDY_A", subject_count=1, dry_run=True),
        workflow.run("STUDY_B", subject_count=1, dry_run=True),
    )

    assert res_a.study_key == "STUDY_A"
    assert res_b.study_key == "STUDY_B"
    assert res_a.overall_success is True
    assert res_b.overall_success is True
    assert workflow._sdk is stub_sdk
    assert stub_sdk.sdk_identities_seen
    assert all(stub_sdk.sdk_identities_seen)
