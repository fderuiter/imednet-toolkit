"""Unit tests for register subjects."""

from unittest.mock import MagicMock

import pytest

from imednet.models.jobs import Job
from imednet.models.records import RecordData, RegisterSubjectRequest
from imednet.models.sites import Site
from imednet.testing import fake_data
from imednet_workflows.register_subjects import RegisterSubjectsWorkflow


def test_register_subjects_passes_records_correctly(schema) -> None:
    """Test that register subjects passes records correctly."""
    sdk = MagicMock()
    job = Job(jobId="1", batchId="1", state="PROCESSING")
    sdk.create_record.return_value = job
    sdk.get_sites.return_value = [
        Site(studyKey="S", siteId=1, siteName="SITE", siteEnrollmentStatus="Active")
    ]
    wf = RegisterSubjectsWorkflow(sdk)
    rec = fake_data.fake_record(schema)
    req = RegisterSubjectRequest(
        formKey=rec["formKey"], siteName="SITE", data=RecordData(rec["recordData"])
    )

    result = wf.register_subjects("STUDY", [req], email_notify="test@example.com")

    sdk.get_sites.assert_called_once_with(study_key="STUDY")
    sdk.subjects.get.assert_not_called()
    sdk.create_record.assert_called_once_with(
        study_key="STUDY",
        records_data=[req.model_dump(by_alias=True)],
        email_notify="test@example.com",
    )
    assert result == job


def test_register_subjects_validation_errors() -> None:
    """Test that register subjects validation errors."""
    from pydantic import ValidationError as PydanticValidationError

    sdk = MagicMock()
    sdk.get_sites.return_value = [
        Site(studyKey="S", siteId=1, siteName="VALID_SITE", siteEnrollmentStatus="Active")
    ]
    wf = RegisterSubjectsWorkflow(sdk)

    with pytest.raises(PydanticValidationError, match="site identifier"):
        RegisterSubjectRequest(formKey="F1", siteName="")

    subjects = [
        RegisterSubjectRequest(formKey="F2", siteName="INVALID_SITE"),
    ]

    with pytest.raises(ValueError) as excinfo:
        wf.register_subjects("STUDY", subjects)

    error_msg = str(excinfo.value)
    assert "Index 0: site 'INVALID_SITE' not found" in error_msg

    sdk.create_record.assert_not_called()


@pytest.mark.asyncio
async def test_register_subject_request_omits_unset_keys_and_batch_rerun_skips_existing() -> None:
    """AC 4 & Req 5: Omit unset subjectKey/subjectOid and deduplicate explicit subjectKey reruns."""
    from imednet import AsyncImednetSDK, ImednetSDK
    from imednet.simulation import SimulationState, SimulationTransport

    unset_req = RegisterSubjectRequest(
        formKey="F_DM", siteName="SITE", data=RecordData({"AGE": 30})
    )
    dumped_unset = unset_req.model_dump(by_alias=True)
    assert "subjectKey" not in dumped_unset
    assert "subjectOid" not in dumped_unset

    explicit_req = RegisterSubjectRequest(
        formKey="F_DM",
        siteName="SITE",
        subjectKey="SUB-EXPL-1",
        subjectOid="OID-EXPL-1",
        data=RecordData({"V_AGE": 35}),
    )
    dumped_explicit = explicit_req.model_dump(by_alias=True)
    assert dumped_explicit["subjectKey"] == "SUB-EXPL-1"
    assert dumped_explicit["subjectOid"] == "OID-EXPL-1"

    state = SimulationState()
    batch_inputs = [
        RegisterSubjectRequest(
            formKey="F_DM",
            siteName="SITE",
            subjectKey="SUB-BATCH-1",
            data=RecordData({"V_AGE": 29}),
        ),
        {
            "formKey": "F_DM",
            "siteName": "SITE",
            "subjectKey": "SUB-BATCH-2",
            "data": {"V_AGE": 41},
        },
    ]

    with ImednetSDK(transport=SimulationTransport(state=state)) as sync_sdk:
        before = len(state.get_subjects("STUDY"))
        wf = RegisterSubjectsWorkflow(sync_sdk)
        first = wf.register_subjects_batch(
            "STUDY",
            batch_inputs,
            skip_existing=True,
            wait_for_completion=True,
            poll_interval=0,
        )
        assert first.total_records == 2
        assert first.skipped_count == 0
        assert len(state.get_subjects("STUDY")) == before + 2

        second = wf.register_subjects_batch(
            "STUDY",
            batch_inputs,
            skip_existing=True,
            wait_for_completion=True,
            poll_interval=0,
        )
        assert second.total_records == 0
        assert second.skipped_count == 2
        assert len(state.get_subjects("STUDY")) == before + 2

    async with AsyncImednetSDK(transport=SimulationTransport(state=state)) as async_sdk:
        awf = async_sdk.workflows.register_subjects
        third = await awf.register_subjects_batch(
            "STUDY",
            batch_inputs,
            skip_existing=True,
            wait_for_completion=True,
            poll_interval=0,
        )
        assert third.total_records == 0
        assert third.skipped_count == 2
        assert len(state.get_subjects("STUDY")) == before + 2


@pytest.mark.asyncio
async def test_register_subjects_simulation_sends_or_filter_and_skips_keyless_subject_lookup() -> (
    None
):
    """Simulation integration verifies OR-only filter query params and keyless lookup skipping."""
    import httpx

    from imednet import AsyncImednetSDK
    from imednet.simulation import SimulationState, SimulationTransport

    state = SimulationState()
    state.subjects.append(
        {
            "studyKey": "STUDY",
            "subjectId": 9901,
            "subjectKey": "SUB-ACTIVE-KEY",
            "subjectOid": "OID-MATCH-1",
            "siteId": 1,
            "siteName": "SITE",
            "deleted": False,
            "subjectStatus": "Enrolled",
        }
    )
    state.subjects.append(
        {
            "studyKey": "STUDY",
            "subjectId": 9902,
            "subjectKey": "SUB-SOFT-DELETED",
            "subjectOid": "OID-DELETED",
            "siteId": 1,
            "siteName": "SITE",
            "deleted": True,
            "subjectStatus": "Enrolled",
        }
    )

    base_transport = SimulationTransport(state=state)
    recorded_requests: list[httpx.Request] = []

    class _SpyAsyncTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            recorded_requests.append(request)
            return base_transport.handle_request(request)

    async with AsyncImednetSDK(
        api_key="sim-key",  # pragma: allowlist secret
        security_key="sim-secret",  # pragma: allowlist secret
        transport=_SpyAsyncTransport(),
    ) as async_sdk:
        wf = async_sdk.workflows.register_subjects

        # 1. Keyless batch skips GET .../subjects completely
        keyless_summary = await wf.register_subjects_batch(
            "STUDY",
            [{"formKey": "F_DM", "siteName": "SITE", "data": {"V_AGE": 28}}],
            skip_existing=True,
            wait_for_completion=True,
            poll_interval=0,
        )
        assert keyless_summary.total_records == 1
        assert keyless_summary.skipped_count == 0
        keyless_subject_gets = [
            req
            for req in recorded_requests
            if req.method == "GET" and req.url.path.endswith("/subjects")
        ]
        assert keyless_subject_gets == []

        # 2. Keyed batch sends OR-only filter matching subjectKey & subjectOid, skips active OID,
        #    and allows soft-deleted subject key to register
        recorded_requests.clear()
        keyed_summary = await wf.register_subjects_batch(
            "STUDY",
            [
                {"formKey": "F_DM", "siteName": "SITE", "subjectOid": "OID-MATCH-1"},
                {"formKey": "F_DM", "siteName": "SITE", "subjectKey": "SUB-SOFT-DELETED"},
                {"formKey": "F_DM", "siteName": "SITE", "subjectKey": "SUB-BRAND-NEW"},
            ],
            skip_existing=True,
            wait_for_completion=True,
            poll_interval=0,
        )
        assert keyed_summary.skipped_count == 1
        assert keyed_summary.total_records == 2
        subject_gets = [
            req
            for req in recorded_requests
            if req.method == "GET" and req.url.path.endswith("/subjects")
        ]
        assert len(subject_gets) == 1
        flt = subject_gets[0].url.params.get("filter")
        assert flt is not None
        assert ";" not in flt
        assert "deleted" not in flt
        assert "subjectKey==OID-MATCH-1" in flt
        assert "subjectOid==OID-MATCH-1" in flt
        assert "subjectKey==SUB-SOFT-DELETED" in flt
        assert "subjectKey==SUB-BRAND-NEW" in flt
