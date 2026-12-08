"""Unit tests for workflows record update."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from imednet import ImednetSDK
from imednet.datadict import (
    BusinessLogicRule,
    Choice,
    DataDictionary,
    parse_logic_xml,
)
from imednet.datadict import (
    Form as DDForm,
)
from imednet.datadict import (
    Variable as DDVariable,
)
from imednet.errors import ValidationError
from imednet.models.jobs import Job
from imednet.models.variables import Variable
from imednet_workflows.record_update import AsyncRecordUpdateWorkflow, RecordUpdateWorkflow


def test_create_or_update_records_no_wait() -> None:
    """Test that create or update records no wait."""
    sdk = MagicMock()
    del sdk.async_create_record
    job = Job(jobId="1", batchId="1", state="PROCESSING")
    sdk.create_record.return_value = job

    wf = RecordUpdateWorkflow(sdk)
    result = wf.create_or_update_records("STUDY", [{"recordId": 1, "data": {"a": 1}}])

    sdk.create_record.assert_called_once_with(
        "STUDY", [{"recordId": 1, "data": {"a": 1}}], schema=wf._schema
    )
    assert result == job


def test_create_or_update_records_wait_for_completion(monkeypatch) -> None:
    """Test that create or update records wait for completion."""
    sdk = MagicMock()
    del sdk.async_create_record
    initial_job = Job(jobId="1", batchId="1", state="PROCESSING")
    completed_job = Job(jobId="1", batchId="1", state="COMPLETED")
    sdk.create_record.return_value = initial_job
    sdk.poll_job.return_value = completed_job

    wf = RecordUpdateWorkflow(sdk)
    # patch sleep to avoid delay
    monkeypatch.setattr("time.sleep", lambda *args: None)
    result = wf.create_or_update_records(
        "STUDY",
        [{"recordId": 1, "data": {"a": 1}}],
        wait_for_completion=True,
        poll_interval=0,
        timeout=5,
    )

    sdk.create_record.assert_called_once_with(
        "STUDY", [{"recordId": 1, "data": {"a": 1}}], schema=wf._schema
    )
    sdk.poll_job.assert_called_with("STUDY", "1", timeout=5, interval=0, resolve_results=True)
    assert result.state == "COMPLETED"


def test_update_scheduled_record_builds_payload() -> None:
    """Test that update scheduled record builds payload."""
    sdk = MagicMock()
    del sdk.async_create_record
    wf = RecordUpdateWorkflow(sdk)
    wf.create_or_update_records = MagicMock(return_value="job")  # type: ignore[method-assign]  # type: ignore[method-assign]

    result = wf.update_scheduled_record(
        "STUDY",
        form_identifier="F1",
        subject_identifier="SUBJ1",
        interval_identifier="INT1",
        data={"x": 1},
        subject_identifier_type="oid",
    )

    wf.create_or_update_records.assert_called_once()
    called = wf.create_or_update_records.call_args.kwargs
    assert called["records_data"] == [
        {
            "formKey": "F1",
            "subjectOid": "SUBJ1",
            "intervalName": "INT1",
            "data": {"x": 1},
        }
    ]
    assert result == "job"


def test_create_or_update_records_validation() -> None:
    """Test that create or update records validation."""
    sdk = MagicMock()
    del sdk.async_create_record
    var = Variable(
        studyKey="STUDY",
        variableId=1,
        sequence=1,
        revision=1,
        disabled=False,
        variableOid="OID1",
        deleted=False,
        formName="F1",
        label="Label",
        blinded=False,
        variableName="age",
        variableType="integer",
        formId=1,
        formKey="F1",
    )
    sdk.get_variables.return_value = [var]
    wf = RecordUpdateWorkflow(sdk)

    with pytest.raises(ValidationError):
        wf.create_or_update_records(
            "STUDY", [{"formKey": "F1", "subjectKey": "SUB1", "data": {"bad": 1}}]
        )
    sdk.records.create.assert_not_called()

    sdk.create_record.return_value = Job(jobId="1", batchId="1", state="PROCESSING")
    wf.create_or_update_records(
        "STUDY", [{"formKey": "F1", "subjectKey": "SUB1", "data": {"age": 5}}]
    )
    sdk.get_variables.assert_called_once_with(study_key="STUDY")
    sdk.create_record.assert_called_once_with(
        "STUDY", [{"formKey": "F1", "subjectKey": "SUB1", "data": {"age": 5}}], schema=wf._schema
    )


def test_register_subject_builds_payload() -> None:
    """Test that register subject builds payload."""
    sdk = MagicMock()
    # Mock _async_client to prevent SchemaValidator from being async if not intended
    del sdk.async_create_record

    wf = RecordUpdateWorkflow(sdk)
    wf.create_or_update_records = MagicMock(return_value="job")  # type: ignore[method-assign]

    result = wf.register_subject(
        "STUDY",
        form_identifier="F1",
        site_identifier="SITE1",
        data={"x": 1},
        site_identifier_type="name",  # Default
    )

    wf.create_or_update_records.assert_called_once()
    call_kwargs = wf.create_or_update_records.call_args.kwargs
    assert call_kwargs["records_data"] == [
        {
            "formKey": "F1",
            "siteName": "SITE1",
            "data": {"x": 1},
        }
    ]
    assert result == "job"


def test_register_subject_with_site_id() -> None:
    """Test that register subject with site id."""
    sdk = MagicMock()
    del sdk.async_create_record
    wf = RecordUpdateWorkflow(sdk)
    wf.create_or_update_records = MagicMock(return_value="job")  # type: ignore[method-assign]

    result = wf.register_subject(
        "STUDY",
        form_identifier="F1",
        site_identifier=123,
        data={"x": 1},
        site_identifier_type="id",
    )

    wf.create_or_update_records.assert_called_once()
    call_kwargs = wf.create_or_update_records.call_args.kwargs
    assert call_kwargs["records_data"] == [
        {
            "formKey": "F1",
            "siteId": 123,
            "data": {"x": 1},
        }
    ]
    assert result == "job"


def test_create_new_record_builds_payload() -> None:
    """Test that create new record builds payload."""
    sdk = MagicMock()
    del sdk.async_create_record
    wf = RecordUpdateWorkflow(sdk)
    wf.create_or_update_records = MagicMock(return_value="job")  # type: ignore[method-assign]

    result = wf.create_new_record(
        "STUDY",
        form_identifier="F1",
        subject_identifier="SUBJ1",
        data={"x": 1},
        subject_identifier_type="key",  # Default
    )

    wf.create_or_update_records.assert_called_once()
    call_kwargs = wf.create_or_update_records.call_args.kwargs
    assert call_kwargs["records_data"] == [
        {
            "formKey": "F1",
            "subjectKey": "SUBJ1",
            "data": {"x": 1},
        }
    ]
    assert result == "job"


def test_create_new_record_with_subject_oid() -> None:
    """Test that create new record with subject oid."""
    sdk = MagicMock()
    del sdk.async_create_record
    wf = RecordUpdateWorkflow(sdk)
    wf.create_or_update_records = MagicMock(return_value="job")  # type: ignore[method-assign]

    result = wf.create_new_record(
        "STUDY",
        form_identifier="F1",
        subject_identifier="OID1",
        data={"x": 1},
        subject_identifier_type="oid",
    )

    wf.create_or_update_records.assert_called_once()
    call_kwargs = wf.create_or_update_records.call_args.kwargs
    assert call_kwargs["records_data"] == [
        {
            "formKey": "F1",
            "subjectOid": "OID1",
            "data": {"x": 1},
        }
    ]
    assert result == "job"


def test_invalid_subject_identifier_type_raises_keyerror() -> None:
    """Test that invalid subject identifier type raises keyerror."""
    sdk = MagicMock()
    del sdk.async_create_record
    wf = RecordUpdateWorkflow(sdk)

    with pytest.raises(KeyError):
        wf.create_new_record(
            "STUDY",
            form_identifier="F1",
            subject_identifier="SUBJ1",
            data={"x": 1},
            subject_identifier_type="invalid_type",  # type: ignore
        )


def test_invalid_site_identifier_type_raises_keyerror() -> None:
    """Test that invalid site identifier type raises keyerror."""
    sdk = MagicMock()
    del sdk.async_create_record
    wf = RecordUpdateWorkflow(sdk)

    with pytest.raises(KeyError):
        wf.register_subject(
            "STUDY",
            form_identifier="F1",
            site_identifier="SITE1",
            data={"x": 1},
            site_identifier_type="invalid_type",  # type: ignore
        )


def test_update_scheduled_record_invalid_interval_identifier_type() -> None:
    """Test that update scheduled record invalid interval identifier type."""
    sdk = MagicMock()
    del sdk.async_create_record
    wf = RecordUpdateWorkflow(sdk)

    with pytest.raises(KeyError):
        wf.update_scheduled_record(
            "STUDY",
            form_identifier="F1",
            subject_identifier="SUBJ1",
            interval_identifier="INT1",
            data={"x": 1},
            interval_identifier_type="invalid_type",  # type: ignore
        )


def test_create_or_update_records_wait_for_completion_no_batch_id() -> None:
    """Test that create or update records wait for completion no batch id."""
    sdk = MagicMock()
    del sdk.async_create_record

    # Return a job with no batch_id
    job = Job(jobId="1", batchId="", state="PROCESSING")
    sdk.create_record.return_value = job

    # Provide variable so form validation passes
    var = Variable(
        studyKey="STUDY",
        variableId=1,
        sequence=1,
        revision=1,
        disabled=False,
        variableOid="OID1",
        deleted=False,
        formName="F1",
        label="Label",
        blinded=False,
        variableName="a",
        variableType="integer",
        formId=1,
        formKey="F1",
    )
    sdk.get_variables.return_value = [var]

    wf = RecordUpdateWorkflow(sdk)

    with pytest.raises(ValueError, match="Submission successful but no batch_id received."):
        wf.create_or_update_records(
            "STUDY",
            [{"formKey": "F1", "subjectKey": "SUB1", "data": {"a": 1}}],
            wait_for_completion=True,
        )


def test_create_or_update_records_form_key_not_found() -> None:
    """Test that create or update records form key not found."""
    sdk = MagicMock()
    del sdk.async_create_record

    # Return empty list for variables so the form key is not found even after refresh
    sdk.get_variables.return_value = []

    wf = RecordUpdateWorkflow(sdk)

    with pytest.raises(ValueError, match="Form key 'UNKNOWN_FORM' not found"):
        wf.create_or_update_records(
            "STUDY",
            [{"formKey": "UNKNOWN_FORM", "subjectKey": "SUB1", "data": {"a": 1}}],
        )


@pytest.mark.asyncio
async def test_async_create_or_update_records_no_wait() -> None:
    """Test that async create or update records no wait asynchronously."""
    sdk = MagicMock()
    sdk._async_client = True
    job = Job(jobId="1", batchId="1", state="PROCESSING")
    sdk.create_record = AsyncMock(return_value=job)

    wf = AsyncRecordUpdateWorkflow(sdk)
    result = await wf.create_or_update_records("STUDY", [{"recordId": 1, "data": {"a": 1}}])

    sdk.create_record.assert_called_once_with(
        "STUDY", [{"recordId": 1, "data": {"a": 1}}], schema=wf._schema
    )
    assert result == job


@pytest.mark.asyncio
async def test_async_create_or_update_records_wait_for_completion(monkeypatch) -> None:
    """Test that async create or update records wait for completion asynchronously."""
    sdk = MagicMock()
    sdk._async_client = True
    initial_job = Job(jobId="1", batchId="1", state="PROCESSING")
    completed_job = Job(jobId="1", batchId="1", state="COMPLETED")
    sdk.create_record = AsyncMock(return_value=initial_job)
    sdk.poll_job = AsyncMock(return_value=completed_job)

    wf = AsyncRecordUpdateWorkflow(sdk)
    import anyio

    monkeypatch.setattr(anyio, "sleep", AsyncMock())
    result = await wf.create_or_update_records(
        "STUDY",
        [{"recordId": 1, "data": {"a": 1}}],
        wait_for_completion=True,
        poll_interval=0,
        timeout=5,
    )

    sdk.create_record.assert_called_once_with(
        "STUDY", [{"recordId": 1, "data": {"a": 1}}], schema=wf._schema
    )
    sdk.poll_job.assert_called_with("STUDY", "1", timeout=5, interval=0, resolve_results=True)
    assert result.state == "COMPLETED"


@pytest.mark.asyncio
async def test_async_create_or_update_records_validation() -> None:
    """Test that async create or update records validation asynchronously."""
    sdk = MagicMock()
    sdk._async_client = True
    var = Variable(
        studyKey="STUDY",
        variableId=1,
        sequence=1,
        revision=1,
        disabled=False,
        variableOid="OID1",
        deleted=False,
        formName="F1",
        label="Label",
        blinded=False,
        variableName="age",
        variableType="integer",
        formId=1,
        formKey="F1",
    )
    sdk.get_variables = AsyncMock(return_value=[var])
    sdk.create_record = AsyncMock()

    wf = AsyncRecordUpdateWorkflow(sdk)

    with pytest.raises(ValidationError):
        await wf.create_or_update_records(
            "STUDY", [{"formKey": "F1", "subjectKey": "SUB1", "data": {"bad": 1}}]
        )
    sdk.create_record.assert_not_called()

    sdk.create_record = AsyncMock(return_value=Job(jobId="1", batchId="1", state="PROCESSING"))
    await wf.create_or_update_records(
        "STUDY", [{"formKey": "F1", "subjectKey": "SUB1", "data": {"age": 5}}]
    )
    sdk.get_variables.assert_called_once_with(study_key="STUDY")
    sdk.create_record.assert_called_once_with(
        "STUDY", [{"formKey": "F1", "subjectKey": "SUB1", "data": {"age": 5}}], schema=wf._schema
    )


@pytest.mark.asyncio
async def test_async_create_or_update_records_wait_for_completion_no_batch_id() -> None:
    """Test that async create or update records wait for completion no batch id asynchronously."""
    sdk = MagicMock()
    sdk._async_client = True
    job = Job(jobId="1", batchId="", state="PROCESSING")
    sdk.create_record = AsyncMock(return_value=job)
    var = Variable(
        studyKey="STUDY",
        variableId=1,
        sequence=1,
        revision=1,
        disabled=False,
        variableOid="OID1",
        deleted=False,
        formName="F1",
        label="Label",
        blinded=False,
        variableName="a",
        variableType="integer",
        formId=1,
        formKey="F1",
    )
    sdk.get_variables = AsyncMock(return_value=[var])

    wf = AsyncRecordUpdateWorkflow(sdk)

    with pytest.raises(ValueError, match="Submission successful but no batch_id received."):
        await wf.create_or_update_records(
            "STUDY",
            [{"formKey": "F1", "subjectKey": "SUB1", "data": {"a": 1}}],
            wait_for_completion=True,
        )


@pytest.mark.asyncio
async def test_async_create_or_update_records_form_key_not_found() -> None:
    """Test that async create or update records form key not found asynchronously."""
    sdk = MagicMock()
    sdk._async_client = True
    sdk.get_variables = AsyncMock(return_value=[])

    wf = AsyncRecordUpdateWorkflow(sdk)

    with pytest.raises(ValueError, match="Form key 'UNKNOWN_FORM' not found"):
        await wf.create_or_update_records(
            "STUDY",
            [{"formKey": "UNKNOWN_FORM", "subjectKey": "SUB1", "data": {"a": 1}}],
        )


def _sample_workflow_data_dictionary() -> DataDictionary:
    return DataDictionary(
        forms=[
            DDForm(
                formKey="F_DM",
                formId="301",
                variables=[
                    DDVariable(variableName="SUBJID", variableType="Text", required="Yes"),
                    DDVariable(variableName="AGE", variableType="Integer", required="Yes"),
                    DDVariable(
                        variableName="SEX",
                        variableType="Radio",
                        required="Yes",
                        choices=[
                            Choice(choiceText="Male", choiceValue="M"),
                            Choice(choiceText="Female", choiceValue="F"),
                        ],
                    ),
                ],
                businessLogic=[
                    BusinessLogicRule(
                        name="Adult Rule",
                        type="Form",
                        status="Active",
                        form="F_DM",
                        logic=parse_logic_xml(
                            "<rule><if><lt><variable>AGE</variable><value>18</value></lt></if>"
                            "<then><message>Subject must be at least 18</message></then></rule>"
                        ),
                    )
                ],
            )
        ],
    )


@pytest.mark.asyncio
async def test_record_update_workflow_with_datadictionary_sync_and_async() -> None:
    """RecordUpdateWorkflow validates offline against DataDictionary without API calls."""
    dd = _sample_workflow_data_dictionary()

    # Sync constructor schema
    sdk = MagicMock()
    del sdk.async_create_record
    sdk.create_record.return_value = Job(jobId="1", batchId="B-SYNC", state="COMPLETED")
    wf = RecordUpdateWorkflow(sdk, schema=dd)

    with pytest.raises(ValidationError, match="Subject must be at least 18"):
        wf.create_or_update_records(
            "STUDY",
            [
                {
                    "formKey": "F_DM",
                    "subjectKey": "SUBJ1",
                    "data": {"SUBJID": "S1", "AGE": 15, "SEX": "F"},
                }
            ],
        )
    sdk.get_variables.assert_not_called()
    sdk.create_record.assert_not_called()

    with pytest.raises(ValidationError, match="Unknown form ID 999"):
        wf.create_or_update_records(
            "STUDY",
            [
                {
                    "formId": 999,
                    "subjectKey": "SUBJ1",
                    "data": {"SUBJID": "S1", "AGE": 30, "SEX": "F"},
                }
            ],
        )

    res = wf.create_new_record(
        "STUDY",
        form_identifier=301,
        subject_identifier="SUBJ1",
        data={"SUBJID": "S1", "AGE": 30, "SEX": "F"},
        form_identifier_type="id",
    )
    assert res.batch_id == "B-SYNC"
    sdk.get_variables.assert_not_called()
    sdk.create_record.assert_called_once()

    # Async per-method schema override
    async_sdk = MagicMock()
    async_sdk._async_client = True
    async_sdk.create_record = AsyncMock(
        return_value=Job(jobId="2", batchId="B-ASYNC", state="COMPLETED")
    )
    async_wf = AsyncRecordUpdateWorkflow(async_sdk)

    with pytest.raises(ValidationError, match="Invalid choice"):
        await async_wf.create_or_update_records(
            "STUDY",
            [
                {
                    "formKey": "F_DM",
                    "subjectKey": "SUBJ1",
                    "data": {"SUBJID": "S1", "AGE": 25, "SEX": "BAD"},
                }
            ],
            schema=dd,
        )
    async_sdk.get_variables.assert_not_called()

    async_res = await async_wf.create_or_update_records(
        "STUDY",
        [{"formId": 301, "subjectKey": "SUBJ1", "data": {"SUBJID": "S1", "AGE": 25, "SEX": "M"}}],
        schema=dd,
    )
    assert async_res.batch_id == "B-ASYNC"
    async_sdk.get_variables.assert_not_called()


@pytest.mark.asyncio
async def test_record_update_workflow_cold_cache_form_id_refresh_and_unknown_form_id() -> None:
    """Cold SchemaCache refreshes on formId records and rejects unknown formId."""
    var = Variable(
        studyKey="STUDY",
        variableId=1,
        sequence=1,
        revision=1,
        disabled=False,
        variableOid="OID1",
        deleted=False,
        formName="F1",
        label="Label",
        blinded=False,
        variableName="age",
        variableType="integer",
        formId=101,
        formKey="F1",
    )

    sdk = MagicMock()
    del sdk.async_create_record
    sdk.get_variables.return_value = [var]
    sdk.create_record.return_value = Job(jobId="1", batchId="B1", state="PROCESSING")
    wf = RecordUpdateWorkflow(sdk)

    # Cold cache refreshes on formId=101 and validates data
    with pytest.raises(ValidationError, match="Value must be an integer"):
        wf.create_or_update_records(
            "STUDY", [{"formId": 101, "subjectKey": "SUB1", "data": {"age": True}}]
        )
    sdk.get_variables.assert_called_once_with(study_key="STUDY")

    # Unknown formId raises ValidationError
    with pytest.raises(ValidationError, match="Unknown form ID 999"):
        wf.create_or_update_records(
            "STUDY", [{"form_id": 999, "subject_key": "SUB1", "data": {"age": 30}}]
        )

    # Async cold cache formId refresh and unknown formId
    async_sdk = MagicMock()
    async_sdk._async_client = True
    async_sdk.get_variables = AsyncMock(return_value=[var])
    async_sdk.create_record = AsyncMock(
        return_value=Job(jobId="2", batchId="B2", state="PROCESSING")
    )
    async_wf = AsyncRecordUpdateWorkflow(async_sdk)

    with pytest.raises(ValidationError, match="Unknown form ID 999"):
        await async_wf.create_or_update_records(
            "STUDY", [{"formId": 999, "subjectKey": "SUB1", "data": {"age": 30}}]
        )
    async_sdk.get_variables.assert_called_once_with(study_key="STUDY")


def test_simulation_mode_f_dm_coded_submission_via_record_update_workflow() -> None:
    """RecordUpdateWorkflow submits simulated F_DM records with Coded V_GENDER and cold formId."""
    sdk = ImednetSDK(
        api_key="sim-key",  # pragma: allowlist secret
        security_key="sim-sec",  # pragma: allowlist secret
        simulation_mode=True,
    )
    try:
        wf_by_key = RecordUpdateWorkflow(sdk)
        job1 = wf_by_key.create_or_update_records(
            "STUDY",
            [
                {
                    "formKey": "F_DM",
                    "subjectKey": "SUBJ-001",
                    "data": {"V_AGE": 34, "V_GENDER": "F"},
                }
            ],
        )
        assert job1.batch_id

        # Cold cache using formId=301 from simulation/state.py
        wf_by_id = RecordUpdateWorkflow(sdk)
        job2 = wf_by_id.create_or_update_records(
            "STUDY",
            [
                {
                    "formId": 301,
                    "subjectKey": "SUBJ-001",
                    "data": {"V_AGE": 35, "V_GENDER": "M"},
                }
            ],
        )
        assert job2.batch_id

        with pytest.raises(ValidationError, match="Unknown form ID 9999"):
            wf_by_id.create_or_update_records(
                "STUDY",
                [{"formId": 9999, "subjectKey": "SUBJ-001", "data": {"V_AGE": 35}}],
            )
    finally:
        sdk.close()


@pytest.mark.asyncio
async def test_record_update_workflow_multi_study_colliding_forms_isolated() -> None:
    """RecordUpdateWorkflow isolates STUDY_A and STUDY_B schemas sharing formKey and formId."""
    var_a = Variable(
        studyKey="STUDY_A",
        variableName="age",
        variableType="integer",
        formId=101,
        formKey="DM",
    )
    var_b = Variable(
        studyKey="STUDY_B",
        variableName="country",
        variableType="text",
        formId=101,
        formKey="DM",
    )

    sdk = MagicMock()
    del sdk.async_create_record
    sdk.get_variables.side_effect = lambda study_key: [var_a] if study_key == "STUDY_A" else [var_b]
    sdk.create_record.return_value = Job(jobId="1", batchId="B1", state="PROCESSING")

    wf = RecordUpdateWorkflow(sdk)
    wf.create_or_update_records(
        "STUDY_A", [{"formKey": "DM", "subjectKey": "SUB1", "data": {"age": 29}}]
    )
    wf.create_or_update_records(
        "STUDY_B", [{"formKey": "DM", "subjectKey": "SUB1", "data": {"country": "DE"}}]
    )
    wf.create_or_update_records(
        "STUDY_A", [{"formId": 101, "subjectKey": "SUB1", "data": {"age": 31}}]
    )
    wf.create_or_update_records(
        "STUDY_B", [{"formId": 101, "subjectKey": "SUB1", "data": {"country": "FR"}}]
    )

    with pytest.raises(ValidationError, match="Unknown variables for form DM: country"):
        wf.create_or_update_records(
            "STUDY_A", [{"formKey": "DM", "subjectKey": "SUB1", "data": {"country": "DE"}}]
        )
    with pytest.raises(ValidationError, match="Unknown variables for form DM: age"):
        wf.create_or_update_records(
            "STUDY_B", [{"formKey": "DM", "subjectKey": "SUB1", "data": {"age": 29}}]
        )

    # Async workflow multi-study check
    async_sdk = MagicMock()
    async_sdk._async_client = True

    async def _async_get_vars(study_key: str):
        return [var_a] if study_key == "STUDY_A" else [var_b]

    async_sdk.get_variables = AsyncMock(side_effect=_async_get_vars)
    async_sdk.create_record = AsyncMock(
        return_value=Job(jobId="2", batchId="B2", state="PROCESSING")
    )
    async_wf = AsyncRecordUpdateWorkflow(async_sdk)
    await async_wf.create_or_update_records(
        "STUDY_A", [{"formKey": "DM", "subjectKey": "SUB1", "data": {"age": 29}}]
    )
    await async_wf.create_or_update_records(
        "STUDY_B", [{"formKey": "DM", "subjectKey": "SUB1", "data": {"country": "CA"}}]
    )
    with pytest.raises(ValidationError, match="Unknown variables for form DM: age"):
        await async_wf.create_or_update_records(
            "STUDY_B", [{"formId": 101, "subjectKey": "SUB1", "data": {"age": 29}}]
        )


@pytest.mark.asyncio
async def test_all_record_update_workflow_methods_accept_clinical_variable_types() -> None:
    """All 5 RecordUpdateWorkflow write methods (+ async variants) validate clinical Variable types."""
    clinical_variables = [
        Variable(variable_name="V_CODED", variable_type="Coded", form_id=301, form_key="F_CLIN"),
        Variable(variable_name="V_RADIO", variable_type="Radio", form_id=301, form_key="F_CLIN"),
        Variable(variable_name="V_DROP", variable_type="Dropdown", form_id=301, form_key="F_CLIN"),
        Variable(
            variable_name="V_SINGLE",
            variable_type="Single Select",
            form_id=301,
            form_key="F_CLIN",
        ),
        Variable(variable_name="V_YESNO", variable_type="Yes/No", form_id=301, form_key="F_CLIN"),
        Variable(
            variable_name="V_MULTI",
            variable_type="Multi Select",
            form_id=301,
            form_key="F_CLIN",
        ),
        Variable(variable_name="V_CHECK", variable_type="Checkbox", form_id=301, form_key="F_CLIN"),
        Variable(variable_name="V_MEMO", variable_type="Memo", form_id=301, form_key="F_CLIN"),
        Variable(
            variable_name="V_DTP",
            variable_type="Date/Time Precision",
            form_id=301,
            form_key="F_CLIN",
        ),
    ]
    clinical_data = {
        "V_CODED": 1,
        "V_RADIO": "OPT_A",
        "V_DROP": 2,
        "V_SINGLE": "CHOICE_1",
        "V_YESNO": 1,
        "V_MULTI": ["A", 2],
        "V_CHECK": True,
        "V_MEMO": "Patient tolerated procedure without complications.",
        "V_DTP": "2026-04",
    }

    sync_sdk = MagicMock()
    del sync_sdk.async_create_record
    sync_sdk.get_variables.return_value = clinical_variables
    sync_sdk.create_record.return_value = Job(jobId="10", batchId="B-CLIN", state="PROCESSING")

    wf = RecordUpdateWorkflow(sync_sdk)
    batch_summary = wf.create_or_update_records_batch(
        "STUDY", [{"formKey": "F_CLIN", "subjectKey": "SUBJ-01", "data": clinical_data}]
    )
    assert batch_summary.batch_ids == ["B-CLIN"]

    job_direct = wf.create_or_update_records(
        "STUDY", [{"formKey": "F_CLIN", "subjectKey": "SUBJ-01", "data": clinical_data}]
    )
    assert job_direct.batch_id == "B-CLIN"

    job_reg = wf.register_subject(
        "STUDY",
        form_identifier="F_CLIN",
        site_identifier="SITE-01",
        data=clinical_data,
    )
    assert job_reg.batch_id == "B-CLIN"

    job_sched = wf.update_scheduled_record(
        "STUDY",
        form_identifier="F_CLIN",
        subject_identifier="SUBJ-01",
        interval_identifier="Baseline",
        data=clinical_data,
    )
    assert job_sched.batch_id == "B-CLIN"

    job_new = wf.create_new_record(
        "STUDY",
        form_identifier="F_CLIN",
        subject_identifier="SUBJ-01",
        data=clinical_data,
    )
    assert job_new.batch_id == "B-CLIN"
    assert sync_sdk.create_record.call_count == 5

    async_sdk = MagicMock()
    async_sdk.get_variables = AsyncMock(return_value=clinical_variables)
    async_sdk.create_record = AsyncMock(
        return_value=Job(jobId="11", batchId="B-ASYNC-CLIN", state="PROCESSING")
    )
    async_wf = AsyncRecordUpdateWorkflow(async_sdk)

    async_summary = await async_wf.create_or_update_records_batch(
        "STUDY", [{"formKey": "F_CLIN", "subjectKey": "SUBJ-01", "data": clinical_data}]
    )
    assert async_summary.batch_ids == ["B-ASYNC-CLIN"]

    async_job = await async_wf.create_or_update_records(
        "STUDY", [{"formKey": "F_CLIN", "subjectKey": "SUBJ-01", "data": clinical_data}]
    )
    assert async_job.batch_id == "B-ASYNC-CLIN"


@pytest.mark.asyncio
async def test_single_job_record_update_rejects_multi_chunk_dry_run_empty_and_invalid_dd() -> None:
    """AC 2: create_or_update_records rejects multi-chunk, dry_run=True, empty, and invalid DD inputs."""
    from imednet.datadict import DataDictionary, Form
    from imednet.datadict import Variable as DDVariable

    dd = DataDictionary(
        forms=[
            Form(
                formKey="F_DM",
                formName="Demographics",
                variables=[DDVariable(variableName="AGE", variableType="Integer", required="Yes")],
            )
        ]
    )

    sync_sdk = MagicMock()
    del sync_sdk.async_create_record
    sync_sdk.create_record.return_value = Job(jobId="1", batchId="B1", state="PROCESSING")
    wf = RecordUpdateWorkflow(sync_sdk, batch_size=2, schema=dd)

    # Multi-chunk payload rejected before any POST
    with pytest.raises(ValidationError, match="create_or_update_records_batch"):
        wf.create_or_update_records(
            "STUDY",
            [
                {"formKey": "F_DM", "subjectKey": "SUB1", "data": {"AGE": 20}},
                {"formKey": "F_DM", "subjectKey": "SUB2", "data": {"AGE": 21}},
                {"formKey": "F_DM", "subjectKey": "SUB3", "data": {"AGE": 22}},
            ],
        )
    # dry_run=True rejected without fabricating COMPLETED Job
    with pytest.raises(ValidationError, match="dry_run=True"):
        wf.create_or_update_records(
            "STUDY",
            [{"formKey": "F_DM", "subjectKey": "SUB1", "data": {"AGE": 20}}],
            dry_run=True,
        )
    # Empty input rejected without fabricating COMPLETED Job
    with pytest.raises(ValidationError, match="at least one record"):
        wf.create_or_update_records("STUDY", [])
    # Invalid DataDictionary input rejected even with collect_errors=True
    with pytest.raises(ValidationError):
        wf.create_or_update_records(
            "STUDY",
            [{"formKey": "F_DM", "subjectKey": "SUB1", "data": {"AGE": "not-an-int"}}],
            collect_errors=True,
        )
    sync_sdk.create_record.assert_not_called()

    # Async parity
    async_sdk = MagicMock()
    async_sdk.create_record = AsyncMock()
    async_wf = AsyncRecordUpdateWorkflow(async_sdk, batch_size=2, schema=dd)

    with pytest.raises(ValidationError, match="create_or_update_records_batch"):
        await async_wf.create_or_update_records(
            "STUDY",
            [
                {"formKey": "F_DM", "subjectKey": "SUB1", "data": {"AGE": 20}},
                {"formKey": "F_DM", "subjectKey": "SUB2", "data": {"AGE": 21}},
                {"formKey": "F_DM", "subjectKey": "SUB3", "data": {"AGE": 22}},
            ],
        )
    with pytest.raises(ValidationError, match="dry_run=True"):
        await async_wf.create_or_update_records(
            "STUDY",
            [{"formKey": "F_DM", "subjectKey": "SUB1", "data": {"AGE": 20}}],
            dry_run=True,
        )
    with pytest.raises(ValidationError, match="at least one record"):
        await async_wf.create_or_update_records("STUDY", [])
    with pytest.raises(ValidationError):
        await async_wf.create_or_update_records(
            "STUDY",
            [{"formKey": "F_DM", "subjectKey": "SUB1", "data": {"AGE": "not-an-int"}}],
            collect_errors=True,
        )
    async_sdk.create_record.assert_not_called()


@pytest.mark.asyncio
async def test_record_update_workflow_email_notify_across_all_ten_methods() -> None:
    """Req 8: RecordUpdateWorkflow forwards email_notify and sends x-email-notify across all 10 methods."""
    import httpx

    from imednet import AsyncImednetSDK
    from imednet.core.async_client import AsyncClient
    from imednet.core.client import Client
    from imednet.simulation import SimulationState, SimulationTransport

    state = SimulationState()
    base_transport = SimulationTransport(state=state)
    sync_post_headers: list[httpx.Headers] = []
    async_post_headers: list[httpx.Headers] = []

    class SyncSpyTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                sync_post_headers.append(request.headers)
            return base_transport.handle_request(request)

    class AsyncSpyTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                async_post_headers.append(request.headers)
            return await base_transport.handle_async_request(request)

    sync_sdk = ImednetSDK(
        client=Client(
            api_key="sim-key",  # pragma: allowlist secret
            security_key="sim-secret",  # pragma: allowlist secret
            base_url="https://edc.sim.imednet.com",
            transport=SyncSpyTransport(),
        )
    )
    async_sdk = AsyncImednetSDK(
        async_client=AsyncClient(
            api_key="sim-key",  # pragma: allowlist secret
            security_key="sim-secret",  # pragma: allowlist secret
            base_url="https://edc.sim.imednet.com",
            transport=AsyncSpyTransport(),
        )
    )

    sync_wf = RecordUpdateWorkflow(sync_sdk)
    sync_wf.create_or_update_records_batch(
        "STUDY",
        [{"formKey": "F_DM", "subjectKey": "SUB1", "data": {"V_AGE": 31}}],
        email_notify="ops@example.com",
    )
    sync_wf.create_or_update_records(
        "STUDY",
        [{"formKey": "F_DM", "subjectKey": "SUB1", "data": {"V_AGE": 32}}],
        email_notify=True,
    )
    sync_wf.register_subject(
        "STUDY",
        "F_DM",
        "SITE",
        {"V_AGE": 33},
        email_notify="enroll@example.com",
    )
    sync_wf.update_scheduled_record(
        "STUDY",
        "F_DM",
        "SUB1",
        "Baseline",
        {"V_AGE": 34},
        email_notify=False,
    )
    sync_wf.create_new_record(
        "STUDY",
        "F_VS",
        "SUB1",
        {"V_WEIGHT": 71.5},
        email_notify="alerts@example.com",
    )
    assert [h.get("x-email-notify") for h in sync_post_headers] == [
        "ops@example.com",
        "true",
        "enroll@example.com",
        "false",
        "alerts@example.com",
    ]

    async_wf = AsyncRecordUpdateWorkflow(async_sdk)
    await async_wf.create_or_update_records_batch(
        "STUDY",
        [{"formKey": "F_DM", "subjectKey": "SUB1", "data": {"V_AGE": 41}}],
        email_notify="async-ops@example.com",
    )
    await async_wf.create_or_update_records(
        "STUDY",
        [{"formKey": "F_DM", "subjectKey": "SUB1", "data": {"V_AGE": 42}}],
        email_notify=True,
    )
    await async_wf.register_subject(
        "STUDY",
        "F_DM",
        "SITE",
        {"V_AGE": 43},
        email_notify="async-enroll@example.com",
    )
    await async_wf.update_scheduled_record(
        "STUDY",
        "F_DM",
        "SUB1",
        "Baseline",
        {"V_AGE": 44},
        email_notify=False,
    )
    await async_wf.create_new_record(
        "STUDY",
        "F_VS",
        "SUB1",
        {"V_WEIGHT": 72.5},
        email_notify="async-alerts@example.com",
    )
    assert [h.get("x-email-notify") for h in async_post_headers] == [
        "async-ops@example.com",
        "true",
        "async-enroll@example.com",
        "false",
        "async-alerts@example.com",
    ]


@pytest.mark.asyncio
async def test_update_record_and_async_workflow_helpers_cover_expanded_attributes() -> None:
    """Exercise sync/async update_record, AsyncRecordUpdateWorkflow helpers, and BaseRecordRequest validation."""
    from imednet.models.records import RecordStatus, UpdateRecordRequest
    from imednet_workflows.record_update import AsyncRecordUpdateWorkflow

    sync_sdk = MagicMock()
    del sync_sdk.async_create_record
    sync_sdk.variables.list.return_value = [
        Variable(
            studyKey="STUDY",
            formId=20,
            formKey="VS",
            formName="Vitals",
            variableId=1,
            variableName="SYSBP",
            variableType="integer",
        )
    ]
    sync_sdk.create_record.return_value = Job(jobId="1", batchId="B-UPD", state="COMPLETED")
    wf = RecordUpdateWorkflow(sync_sdk)

    # Validate BaseRecordRequest tuple directly through workflow
    wf.create_or_update_records(
        "STUDY",
        (UpdateRecordRequest(formId=20, recordId=99, data={"SYSBP": 120}),),
    )

    with pytest.raises(ValueError, match="requires at least one target identifier"):
        wf.update_record("STUDY", {"SYSBP": 120})

    wf.update_record(
        "STUDY",
        {"SYSBP": 118},
        record_id=99,
        record_oid="OID-99",
        visit_id=7,
        form_identifier=20,
        form_identifier_type="id",
        subject_identifier="OID-SUB-1",
        subject_identifier_type="oid",
        site_identifier=2,
        site_identifier_type="id",
        interval_identifier=4,
        interval_identifier_type="id",
        record_status=RecordStatus.RECORD_COMPLETE,
        reason_for_change="Chart fix",
        resolve_results=False,
    )
    with pytest.deprecated_call():
        await wf.async_update_record(
            "STUDY",
            {"SYSBP": 119},
            record_id=100,
            form_identifier="VS",
            record_status="Record Complete",
            reason_for_change="Legacy async alias",
        )

    async_sdk = MagicMock()
    awf = AsyncRecordUpdateWorkflow(async_sdk)
    awf.create_or_update_records = AsyncMock(  # type: ignore[method-assign]
        return_value=Job(jobId="2", batchId="AB-UPD", state="COMPLETED")
    )
    await awf.register_subject(
        "STUDY",
        10,
        1,
        {"A": 1},
        form_identifier_type="id",
        site_identifier_type="id",
        subject_key="SUBJ-1",
        subject_oid="OID-1",
        record_status="Record Complete",
        reason_for_change="Enroll",
    )
    await awf.update_scheduled_record(
        "STUDY",
        20,
        50,
        3,
        {"SYSBP": 120},
        form_identifier_type="id",
        subject_identifier_type="id",
        interval_identifier_type="id",
        record_status="Record Complete",
        reason_for_change="Scheduled",
    )
    await awf.create_new_record(
        "STUDY",
        "VS",
        "OID-1",
        {"SYSBP": 121},
        subject_identifier_type="oid",
        record_status="Record Complete",
        reason_for_change="Unscheduled",
    )
    await awf.update_record(
        "STUDY",
        {"SYSBP": 122},
        record_oid="REC-OID-1",
        record_status="Record Complete",
        reason_for_change="Async update",
    )
    with pytest.deprecated_call():
        await awf.async_update_record(
            "STUDY",
            {"SYSBP": 123},
            visit_id=15,
            record_status="Record Complete",
            reason_for_change="Deprecated async update",
        )
    assert awf.create_or_update_records.await_count == 5


@pytest.mark.asyncio
async def test_record_update_workflow_accepts_typed_base_record_request_sequences() -> None:
    """Typed BaseRecordRequest subclasses succeed across _extract_record_form_ref and sync/async workflows."""
    import json

    import httpx

    from imednet import AsyncImednetSDK
    from imednet.models.records import (
        CreateNewRecordRequest,
        RecordStatus,
        RegisterSubjectRequest,
        UpdateRecordRequest,
        UpdateScheduledRecordRequest,
    )
    from imednet_workflows.record_update import AsyncRecordUpdateWorkflow, _extract_record_form_ref

    reqs = (
        RegisterSubjectRequest(formKey="F_DM", siteName="SITE", data={"V_AGE": 31}),
        CreateNewRecordRequest(
            form_key="F_VS",
            subject_key="SUB1",
            record_status=RecordStatus.INCOMPLETE,
            data={"V_WEIGHT": 70.0},
        ),
        UpdateScheduledRecordRequest(
            formId=302,
            subjectId=201,
            visitId=401,
            data={"V_WEIGHT": 71.0},
        ),
        UpdateRecordRequest(
            recordId=602,
            recordOid="REC-602",
            recordStatus="Record Complete",
            reasonForChange="Verified vitals",
            data={"V_WEIGHT": 72.0},
        ),
    )

    assert _extract_record_form_ref(reqs[0]) == ("F_DM", None)
    assert _extract_record_form_ref(reqs[2]) == (None, 302)
    assert _extract_record_form_ref(reqs[3]) == (None, None)
    assert _extract_record_form_ref({"form_key": "F_DM", "data": {}}) == ("F_DM", None)

    captured: list[list[dict[str, object]]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/records"):
            captured.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(202, json={"jobId": "j1", "batchId": "b1", "state": "OPEN"})
        if request.method == "GET" and "/variables" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "metadata": {"status": "OK"},
                    "pagination": {
                        "currentPage": 0,
                        "size": 25,
                        "totalPages": 1,
                        "totalElements": 2,
                    },
                    "data": [
                        {
                            "studyKey": "STUDY",
                            "formId": 301,
                            "formKey": "F_DM",
                            "variableId": 1,
                            "variableName": "V_AGE",
                            "variableType": "integer",
                        },
                        {
                            "studyKey": "STUDY",
                            "formId": 302,
                            "formKey": "F_VS",
                            "variableId": 2,
                            "variableName": "V_WEIGHT",
                            "variableType": "float",
                        },
                    ],
                },
            )
        return httpx.Response(200, json={"data": []})

    sync_sdk = ImednetSDK(
        api_key="k",
        security_key="s",
        base_url="https://example.test",
        transport=httpx.MockTransport(_handler),
    )
    async_sdk = AsyncImednetSDK(
        api_key="k",
        security_key="s",
        base_url="https://example.test",
        transport=httpx.MockTransport(_handler),
    )
    try:
        sync_wf = RecordUpdateWorkflow(sync_sdk)
        async_wf = AsyncRecordUpdateWorkflow(async_sdk)

        assert sync_wf.create_or_update_records("STUDY", reqs).batch_id == "b1"
        assert sync_wf.create_or_update_records_batch("STUDY", list(reqs)).total_records == 4
        assert (await async_wf.create_or_update_records("STUDY", reqs)).batch_id == "b1"
        assert (
            await async_wf.create_or_update_records_batch("STUDY", list(reqs))
        ).total_records == 4

        expected = [r.model_dump() for r in reqs]
        assert captured == [expected, expected, expected, expected]
    finally:
        sync_sdk.close()
        await async_sdk.aclose()


@pytest.mark.asyncio
async def test_record_update_legacy_async_shims_single_warning_overrides_and_mode_error() -> None:
    """Verify single DeprecationWarning on all 4 single-record shims, vars(self) overrides, and unprefixed TypeError."""
    import warnings

    from imednet import AsyncImednetSDK
    from imednet.utils.batch_coordinator import BatchSubmissionSummary

    dd = _sample_workflow_data_dictionary()
    sdk = MagicMock()
    sdk._async_client = True
    sdk.create_record = AsyncMock(
        return_value=Job(jobId="99", batchId="B-LEGACY-SHIM", state="COMPLETED")
    )
    wf = RecordUpdateWorkflow(sdk, schema=dd)

    shim_calls = [
        lambda: wf.async_register_subject(
            "STUDY", "F_DM", "SITE-1", {"SUBJID": "S1", "AGE": 30, "SEX": "F"}
        ),
        lambda: wf.async_update_scheduled_record(
            "STUDY", "F_DM", "SUBJ1", "Baseline", {"SUBJID": "S1", "AGE": 31, "SEX": "M"}
        ),
        lambda: wf.async_create_new_record(
            "STUDY", "F_DM", "SUBJ1", {"SUBJID": "S1", "AGE": 32, "SEX": "F"}
        ),
        lambda: wf.async_update_record(
            "STUDY", {"SUBJID": "S1", "AGE": 33, "SEX": "M"}, record_id=501, form_identifier="F_DM"
        ),
    ]
    for invoke_shim in shim_calls:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            job = await invoke_shim()
        dep_warns = [w for w in caught if issubclass(w.category, DeprecationWarning)]
        assert len(dep_warns) == 1
        assert job.batch_id == "B-LEGACY-SHIM"

    # Instance-level override on async_create_or_update_records is preserved
    wf_override_single = RecordUpdateWorkflow(sdk, schema=dd)
    override_single = AsyncMock(
        return_value=Job(jobId="100", batchId="B-OVERRIDE-SINGLE", state="COMPLETED")
    )
    wf_override_single.async_create_or_update_records = override_single  # type: ignore[method-assign]
    with pytest.deprecated_call():
        res_single = await wf_override_single.async_update_record(
            "STUDY", {"SUBJID": "S1", "AGE": 35, "SEX": "F"}, record_id=777, form_identifier="F_DM"
        )
    assert res_single.batch_id == "B-OVERRIDE-SINGLE"
    override_single.assert_awaited_once()

    # Instance-level override on async_create_or_update_records_batch is also preserved
    wf_override_batch = RecordUpdateWorkflow(sdk, schema=dd)
    override_batch = AsyncMock(
        return_value=BatchSubmissionSummary(
            study_key="STUDY",
            jobs=[Job(jobId="101", batchId="B-OVERRIDE-BATCH", state="COMPLETED")],
            total_records=1,
            chunk_sizes=[1],
        )
    )
    wf_override_batch.async_create_or_update_records_batch = override_batch  # type: ignore[method-assign]
    with pytest.deprecated_call():
        res_batch = await wf_override_batch.async_register_subject(
            "STUDY", "F_DM", "SITE-1", {"SUBJID": "S1", "AGE": 36, "SEX": "M"}
        )
    assert res_batch.batch_id == "B-OVERRIDE-BATCH"
    override_batch.assert_awaited_once()

    # Sync update_record on AsyncImednetSDK points to await sdk.workflows.record_update.update_record(...)
    async with AsyncImednetSDK(simulation_mode=True) as real_async_sdk:
        sync_wf_on_async = RecordUpdateWorkflow(real_async_sdk)
        with pytest.raises(
            TypeError,
            match=r"await sdk\.workflows\.record_update\.update_record\(\.\.\.\)",
        ):
            sync_wf_on_async.update_record("STUDY", {"V_AGE": 40}, record_id=1)
