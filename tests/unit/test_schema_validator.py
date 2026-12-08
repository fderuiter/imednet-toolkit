"""Unit tests for schema validator."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from imednet.errors import ValidationError
from imednet.models.variables import Variable
from imednet.validation.cache import AsyncSchemaValidator, SchemaValidator


def _build_sdk(variable: Variable, async_mode: bool) -> MagicMock:
    """Helper function to  build sdk."""
    sdk = MagicMock()
    if async_mode:
        sdk.get_variables = AsyncMock(return_value=[variable])
    else:
        sdk.get_variables.return_value = [variable]
    return sdk


@pytest.mark.parametrize("async_mode", [False, True])
def test_validate_record_unknown_variable(async_mode: bool) -> None:
    """Test that validate record unknown variable."""
    var = Variable(variable_name="age", variable_type="integer", form_id=1, form_key="F1")
    sdk = _build_sdk(var, async_mode)
    if async_mode:
        validator = AsyncSchemaValidator(sdk)  # type: ignore[assignment]
    else:
        validator = SchemaValidator(sdk)  # type: ignore[assignment]

    with pytest.raises(ValidationError):
        if async_mode:
            asyncio.run(validator.validate_record("STUDY", {"formKey": "F1", "data": {"bad": 1}}))
        else:
            validator.validate_record("STUDY", {"formKey": "F1", "data": {"bad": 1}})

    if async_mode:
        sdk.get_variables.assert_awaited_once_with(study_key="STUDY")
    else:
        sdk.get_variables.assert_called_once_with(study_key="STUDY")


@pytest.mark.parametrize("async_mode", [False, True])
def test_validate_record_wrong_type(async_mode: bool) -> None:
    """Test that validate record wrong type."""
    var = Variable(variable_name="age", variable_type="integer", form_id=1, form_key="F1")
    sdk = _build_sdk(var, async_mode)
    if async_mode:
        validator = AsyncSchemaValidator(sdk)  # type: ignore[assignment]
    else:
        validator = SchemaValidator(sdk)  # type: ignore[assignment]

    with pytest.raises(ValidationError):
        if async_mode:
            asyncio.run(validator.validate_record("STUDY", {"formKey": "F1", "data": {"age": "x"}}))
        else:
            validator.validate_record("STUDY", {"formKey": "F1", "data": {"age": "x"}})

    if async_mode:
        sdk.get_variables.assert_awaited_once_with(study_key="STUDY")
    else:
        sdk.get_variables.assert_called_once_with(study_key="STUDY")


@pytest.mark.parametrize("async_mode", [False, True])
def test_validate_record_unknown_form(async_mode: bool) -> None:
    """Test that validate record unknown form."""
    var = Variable(variable_name="age", variable_type="integer", form_id=1, form_key="F1")
    sdk = _build_sdk(var, async_mode)
    if async_mode:
        validator = AsyncSchemaValidator(sdk)  # type: ignore[assignment]
    else:
        validator = SchemaValidator(sdk)  # type: ignore[assignment]

    with pytest.raises(ValidationError, match="Unknown form BAD"):
        if async_mode:
            asyncio.run(validator.validate_record("STUDY", {"formKey": "BAD", "data": {}}))
        else:
            validator.validate_record("STUDY", {"formKey": "BAD", "data": {}})

    if async_mode:
        sdk.get_variables.assert_awaited_once_with(study_key="STUDY")
    else:
        sdk.get_variables.assert_called_once_with(study_key="STUDY")


@pytest.mark.parametrize("async_mode", [False, True])
def test_refresh_called_when_form_not_cached(async_mode: bool) -> None:
    """Test that refresh called when form not cached."""
    var = Variable(variable_name="age", variable_type="integer", form_id=1, form_key="F1")
    sdk = _build_sdk(var, async_mode)
    if async_mode:
        validator = AsyncSchemaValidator(sdk)  # type: ignore[assignment]
        validator.refresh = AsyncMock(wraps=validator.refresh)  # type: ignore[assignment]
        asyncio.run(validator.validate_record("STUDY", {"formKey": "F1", "data": {"age": 1}}))
        validator.refresh.assert_awaited_once_with("STUDY")
        sdk.get_variables.assert_awaited_once_with(study_key="STUDY")
    else:
        validator = SchemaValidator(sdk)  # type: ignore[assignment]
        validator.refresh = MagicMock(wraps=validator.refresh)  # type: ignore[assignment]
        validator.validate_record("STUDY", {"formKey": "F1", "data": {"age": 1}})
        validator.refresh.assert_called_once_with("STUDY")
        sdk.get_variables.assert_called_once_with(study_key="STUDY")


@pytest.mark.parametrize("async_mode", [False, True])
def test_validate_record_cached(async_mode: bool) -> None:
    """Test that validate record cached."""
    var = Variable(variable_name="age", variable_type="integer", form_id=1, form_key="F1")
    sdk = _build_sdk(var, async_mode)
    if async_mode:
        validator = AsyncSchemaValidator(sdk)  # type: ignore[assignment]
    else:
        validator = SchemaValidator(sdk)  # type: ignore[assignment]

    validator.schema._form_variables["F1"] = {"age": var}

    if async_mode:
        asyncio.run(validator.validate_record("STUDY", {"formKey": "F1", "data": {"age": 1}}))
        sdk.get_variables.assert_not_awaited()
    else:
        validator.validate_record("STUDY", {"formKey": "F1", "data": {"age": 1}})
        sdk.get_variables.assert_not_called()


@pytest.mark.parametrize("async_mode", [False, True])
def test_validate_record_with_form_id_fallback(async_mode: bool) -> None:
    """Test that validate record with form id fallback."""
    var = Variable(variable_name="age", variable_type="integer", form_id=123, form_key="F1")
    sdk = _build_sdk(var, async_mode)
    if async_mode:
        validator = AsyncSchemaValidator(sdk)  # type: ignore[assignment]
    else:
        validator = SchemaValidator(sdk)  # type: ignore[assignment]

    validator.schema._form_variables["F1"] = {"age": var}
    validator.schema._form_id_to_key[123] = "F1"

    if async_mode:
        asyncio.run(validator.validate_record("STUDY", {"formId": 123, "data": {"age": 1}}))
        sdk.get_variables.assert_not_awaited()
    else:
        validator.validate_record("STUDY", {"formId": 123, "data": {"age": 1}})
        sdk.get_variables.assert_not_called()


@pytest.mark.parametrize("async_mode", [False, True])
def test_validate_record_missing_form_identifier(async_mode: bool) -> None:
    """Missing formKey, formId, and existing-record target raises ValidationError without refresh."""
    var = Variable(variable_name="age", variable_type="integer", form_id=1, form_key="F1")
    sdk = _build_sdk(var, async_mode)
    if async_mode:
        validator = AsyncSchemaValidator(sdk)  # type: ignore[assignment]
    else:
        validator = SchemaValidator(sdk)  # type: ignore[assignment]

    validator.schema._form_variables["F1"] = {"age": var}

    payload = {"data": {"age": "bad"}}
    if async_mode:
        with pytest.raises(ValidationError, match="formKey.*formId"):
            asyncio.run(validator.validate_record("STUDY", payload))
        with pytest.raises(ValidationError, match="formKey.*formId"):
            asyncio.run(validator.validate_batch("STUDY", [payload], collect_errors=False))
        report = asyncio.run(validator.validate_batch("STUDY", [payload], collect_errors=True))
        sdk.get_variables.assert_not_awaited()
    else:
        with pytest.raises(ValidationError, match="formKey.*formId"):
            validator.validate_record("STUDY", payload)
        with pytest.raises(ValidationError, match="formKey.*formId"):
            validator.validate_batch("STUDY", [payload], collect_errors=False)
        report = validator.validate_batch("STUDY", [payload], collect_errors=True)
        sdk.get_variables.assert_not_called()

    assert not report.is_valid
    assert [e.rule_id for e in report.errors] == ["missing_form_identifier"]


def test_schema_validator_rejects_is_async() -> None:
    """Test that SchemaValidator rejects the obsolete is_async argument."""
    sdk = MagicMock()
    with pytest.raises(TypeError):
        SchemaValidator(sdk, is_async=True)  # type: ignore[call-arg]

    with pytest.raises(TypeError):
        SchemaValidator(sdk, True)  # type: ignore[call-arg]


def test_validate_record_with_none_value_does_not_raise() -> None:
    """Test that validate record with none value does not raise."""
    var = Variable(variable_name="age", variable_type="integer", form_id=1, form_key="F1")
    sdk = _build_sdk(var, async_mode=False)
    validator = SchemaValidator(sdk)
    validator.schema._form_variables["F1"] = {"age": var}

    # This should not raise an exception
    validator.validate_record("STUDY", {"formKey": "F1", "data": {"age": None}})


def test_check_type_unknown_variable_type() -> None:
    """Test that check type unknown variable type."""
    var = Variable(variable_name="age", variable_type="unknown_type", form_id=1, form_key="F1")
    sdk = _build_sdk(var, async_mode=False)
    validator = SchemaValidator(sdk)
    validator.schema._form_variables["F1"] = {"age": var}

    from imednet.errors import UnknownVariableTypeError

    with pytest.raises(UnknownVariableTypeError, match="unknown_type"):
        validator.validate_record("STUDY", {"formKey": "F1", "data": {"age": 1}})


def test_check_type_case_insensitive_type() -> None:
    """Test that check type case insensitive type."""
    var = Variable(variable_name="age", variable_type="InTeGeR", form_id=1, form_key="F1")
    sdk = _build_sdk(var, async_mode=False)
    validator = SchemaValidator(sdk)
    validator.schema._form_variables["F1"] = {"age": var}

    # This should pass without error due to lowercasing fallback
    validator.validate_record("STUDY", {"formKey": "F1", "data": {"age": 1}})


def test_validate_record_entry_with_form_key() -> None:
    """Test that validate record entry with form key."""
    from imednet.validation.cache import SchemaCache, validate_record_entry

    var = Variable(variable_name="age", variable_type="integer", form_id=1, form_key="F1")
    schema = SchemaCache()
    schema.populate([var])

    # Should not raise
    validate_record_entry(schema, {"form_key": "F1", "data": {"age": 1}})


def test_validate_record_entry_with_form_id() -> None:
    """Test that validate record entry with form id."""
    from imednet.validation.cache import SchemaCache, validate_record_entry

    var = Variable(variable_name="age", variable_type="integer", form_id=1, form_key="F1")
    schema = SchemaCache()
    schema.populate([var])

    # Should not raise
    validate_record_entry(schema, {"form_id": 1, "data": {"age": 1}})


def test_validate_record_entry_missing_both() -> None:
    """Test that validate record entry missing both formKey and formId is rejected."""
    from imednet.validation.cache import SchemaCache, ValidationError, validate_record_entry

    var = Variable(variable_name="age", variable_type="integer", form_id=1, form_key="F1")
    schema = SchemaCache()
    schema.populate([var])

    with pytest.raises(ValidationError, match="formKey.*formId"):
        validate_record_entry(schema, {"data": {"age": 1}})

    report = validate_record_entry(schema, {"data": {"age": 1}}, collect_errors=True)
    assert not report.is_valid
    assert report.invalid_records == 1
    assert report.errors[0].rule_id == "missing_form_identifier"


def test_type_validators_coverage() -> None:
    """Test that type validators coverage."""
    from imednet.validation.cache import (
        ValidationError,
        _check_type,
        _is_empty_value,
        _validate_bool,
        _validate_calculation,
        _validate_choice_membership,
        _validate_float,
        _validate_int,
        _validate_multi_choice,
        _validate_single_choice,
        _validate_text,
    )

    with pytest.raises(ValidationError, match="must be an integer"):
        _validate_int("1")
    with pytest.raises(ValidationError, match="must be numeric"):
        _validate_float("1.0")
    with pytest.raises(ValidationError, match="must be boolean"):
        _validate_bool(1)
    with pytest.raises(ValidationError, match="must be a string"):
        _validate_text(1)
    with pytest.raises(ValidationError, match="string or integer code"):
        _validate_single_choice(True)
    with pytest.raises(ValidationError, match="collection of string or integer codes"):
        _validate_multi_choice([1.5])
    with pytest.raises(ValidationError, match="numeric or a string"):
        _validate_calculation(True)

    # Whitespace-only variable type is treated as unset
    _check_type("   ", 123)
    assert _is_empty_value(frozenset())
    assert not _is_empty_value(frozenset({"A"}))

    # Multi-choice membership supports bool and frozenset of integer codes
    _validate_choice_membership("V", "F", "Checkbox", True, ["1", "2"])
    _validate_choice_membership("V", "F", "Multi_Select", frozenset({1, 2}), ["1", "2"])


def test_validate_batch_coverage() -> None:
    """Test that validate batch coverage."""
    var = Variable(variable_name="age", variable_type="integer", form_id=1, form_key="F1")
    sdk = _build_sdk(var, async_mode=False)
    validator = SchemaValidator(sdk)
    validator.schema._form_variables["F1"] = {"age": var}

    # Should not raise
    validator.validate_batch(
        "STUDY", [{"formKey": "F1", "data": {"age": 1}}, {"formKey": "F1", "data": {"age": 2}}]
    )


def test_async_validate_batch_coverage() -> None:
    """Test that async validate batch coverage."""
    var = Variable(variable_name="age", variable_type="integer", form_id=1, form_key="F1")
    sdk = _build_sdk(var, async_mode=True)
    validator = AsyncSchemaValidator(sdk)
    validator.schema._form_variables["F1"] = {"age": var}

    # Should not raise
    asyncio.run(
        validator.validate_batch(
            "STUDY", [{"formKey": "F1", "data": {"age": 1}}, {"formKey": "F1", "data": {"age": 2}}]
        )
    )


def test_schema_cache_forms_property() -> None:
    """Test that schema cache forms property."""
    from imednet.validation.cache import SchemaCache

    var = Variable(variable_name="age", variable_type="integer", form_id=1, form_key="F1")
    cache = SchemaCache()
    cache.populate([var])

    assert "F1" in cache.forms
    assert "age" in cache.forms["F1"]


def test_base_schema_cache_refresh() -> None:
    """Test that base schema cache refresh."""
    from unittest.mock import MagicMock

    from imednet.validation.cache import SchemaCache

    var = Variable(variable_name="age", variable_type="integer", form_id=1, form_key="F1")

    cache = SchemaCache()
    forms = MagicMock()
    variables = MagicMock()
    variables.list.return_value = [var]

    cache.refresh(forms, variables, "STUDY")
    variables.list.assert_called_once_with(study_key="STUDY")
    assert "F1" in cache.forms


@pytest.mark.asyncio
async def test_base_schema_cache_async_refresh() -> None:
    """Test that base schema cache async refresh asynchronously."""
    from unittest.mock import MagicMock

    from imednet.validation.cache import AsyncSchemaCache

    var = Variable(variable_name="age", variable_type="integer", form_id=1, form_key="F1")

    cache = AsyncSchemaCache()
    forms = MagicMock()
    variables = MagicMock()

    async def mock_async_list(*args, **kwargs):
        """Helper function to mock async list."""
        yield var

    variables.list = MagicMock(side_effect=mock_async_list)

    await cache.refresh(forms, variables, "STUDY")
    variables.list.assert_called_once_with(study_key="STUDY")
    assert "F1" in cache.forms


@pytest.mark.parametrize("async_mode", [False, True])
def test_multi_study_schema_validator_isolates_colliding_form_keys_and_ids(
    async_mode: bool,
) -> None:
    """SchemaValidator isolates STUDY_A and STUDY_B forms sharing formKey and formId."""
    from imednet.validation.cache import SchemaCache

    var_a = Variable(
        studyKey="STUDY_A",
        variable_name="age",
        variable_type="integer",
        form_id=101,
        form_key="DM",
    )
    var_b = Variable(
        studyKey="STUDY_B",
        variable_name="country",
        variable_type="text",
        form_id=101,
        form_key="DM",
    )

    sdk = MagicMock()
    if async_mode:

        async def _async_get_vars(study_key: str):
            return [var_a] if study_key == "STUDY_A" else [var_b]

        sdk.get_variables = AsyncMock(side_effect=_async_get_vars)
        validator = AsyncSchemaValidator(sdk)  # type: ignore[assignment]

        asyncio.run(validator.validate_record("STUDY_A", {"formKey": "DM", "data": {"age": 42}}))
        asyncio.run(
            validator.validate_record("STUDY_B", {"formKey": "DM", "data": {"country": "NL"}})
        )
        asyncio.run(validator.validate_record("STUDY_A", {"formId": 101, "data": {"age": 30}}))
        asyncio.run(
            validator.validate_record("STUDY_B", {"formId": 101, "data": {"country": "US"}})
        )

        with pytest.raises(ValidationError, match="Unknown variables for form DM: country"):
            asyncio.run(
                validator.validate_record("STUDY_A", {"formKey": "DM", "data": {"country": "NL"}})
            )
        with pytest.raises(ValidationError, match="Unknown variables for form DM: age"):
            asyncio.run(
                validator.validate_record("STUDY_B", {"formKey": "DM", "data": {"age": 42}})
            )
    else:
        sdk.get_variables.side_effect = lambda study_key: (
            [var_a] if study_key == "STUDY_A" else [var_b]
        )
        validator = SchemaValidator(sdk)  # type: ignore[assignment]

        validator.validate_record("STUDY_A", {"formKey": "DM", "data": {"age": 42}})
        validator.validate_record("STUDY_B", {"formKey": "DM", "data": {"country": "NL"}})
        validator.validate_record("STUDY_A", {"formId": 101, "data": {"age": 30}})
        validator.validate_record("STUDY_B", {"formId": 101, "data": {"country": "US"}})

        with pytest.raises(ValidationError, match="Unknown variables for form DM: country"):
            validator.validate_record("STUDY_A", {"formKey": "DM", "data": {"country": "NL"}})
        with pytest.raises(ValidationError, match="Unknown variables for form DM: age"):
            validator.validate_record("STUDY_B", {"formKey": "DM", "data": {"age": 42}})

    cache: SchemaCache = validator.schema  # type: ignore[assignment]
    assert set(cache.forms_for_study("STUDY_A")["DM"].keys()) == {"age"}
    assert set(cache.forms_for_study("STUDY_B")["DM"].keys()) == {"country"}
    assert ("STUDY_A", "DM") in cache.study_forms
    assert ("STUDY_B", "DM") in cache.study_forms

    # Ambiguous unkeyed lookup across multiple studies raises ValidationError
    with pytest.raises(ValidationError, match="Ambiguous form"):
        cache.variables_for_form("DM")
    with pytest.raises(ValidationError, match="Ambiguous form ID"):
        cache.form_key_from_id(101)


@pytest.mark.parametrize("async_mode", [False, True])
def test_schema_cache_and_validator_hydrate_zero_variable_forms(async_mode: bool) -> None:
    """SchemaCache and SchemaValidator register active zero-Variable Forms by formKey and formId."""
    from imednet.models.forms import Form
    from imednet.validation.cache import (
        AsyncSchemaCache,
        SchemaCache,
        validate_record_data,
        validate_record_entry,
    )

    consent_form = Form.model_validate(
        {
            "studyKey": "STUDY",
            "formId": 301,
            "formKey": "F_CONSENT",
            "formName": "Informed Consent",
            "disabled": False,
        }
    )

    if async_mode:
        async_cache = AsyncSchemaCache()

        async def _async_forms_list(**kwargs: object):
            assert kwargs.get("study_key") == "STUDY"
            yield consent_form

        async def _async_vars_list(**kwargs: object):
            assert kwargs.get("study_key") == "STUDY"
            if False:
                yield None

        forms_ep = MagicMock(list=MagicMock(side_effect=_async_forms_list))
        vars_ep = MagicMock(list=MagicMock(side_effect=_async_vars_list))
        asyncio.run(async_cache.refresh(forms_ep, vars_ep, "STUDY"))
        assert async_cache.form_key_from_id(301, study_key="STUDY") == "F_CONSENT"
        assert "F_CONSENT" in async_cache.forms_for_study("STUDY")
        validate_record_data(async_cache, "F_CONSENT", {}, study_key="STUDY")
        validate_record_entry(async_cache, {"formId": 301, "data": {}}, study_key="STUDY")

        sdk = MagicMock()
        sdk.get_forms = AsyncMock(return_value=[consent_form])
        sdk.get_variables = AsyncMock(return_value=[])
        validator = AsyncSchemaValidator(sdk)  # type: ignore[assignment]
        asyncio.run(validator.validate_record("STUDY", {"formKey": "F_CONSENT", "data": {}}))
        asyncio.run(validator.validate_record("STUDY", {"formId": 301, "data": {}}))
        sdk.get_forms.assert_awaited_once_with(study_key="STUDY")
        sdk.get_variables.assert_awaited_once_with(study_key="STUDY")

        with pytest.raises(ValidationError, match="Unknown variables for form F_CONSENT: EXTRA"):
            asyncio.run(
                validator.validate_record("STUDY", {"formKey": "F_CONSENT", "data": {"EXTRA": 1}})
            )
    else:
        sync_cache = SchemaCache()
        forms_ep = MagicMock()
        forms_ep.list.return_value = [consent_form]
        vars_ep = MagicMock()
        vars_ep.list.return_value = []
        sync_cache.refresh(forms_ep, vars_ep, "STUDY")
        forms_ep.list.assert_called_once_with(study_key="STUDY")
        vars_ep.list.assert_called_once_with(study_key="STUDY")
        assert sync_cache.form_key_from_id(301, study_key="STUDY") == "F_CONSENT"
        assert "F_CONSENT" in sync_cache.forms_for_study("STUDY")
        validate_record_data(sync_cache, "F_CONSENT", {}, study_key="STUDY")
        validate_record_entry(sync_cache, {"formId": 301, "data": {}}, study_key="STUDY")

        sdk = MagicMock()
        sdk.get_forms.return_value = [consent_form]
        sdk.get_variables.return_value = []
        validator = SchemaValidator(sdk)  # type: ignore[assignment]
        validator.validate_record("STUDY", {"formKey": "F_CONSENT", "data": {}})
        validator.validate_record("STUDY", {"formId": 301, "data": {}})
        sdk.get_forms.assert_called_once_with(study_key="STUDY")
        sdk.get_variables.assert_called_once_with(study_key="STUDY")

        with pytest.raises(ValidationError, match="Unknown variables for form F_CONSENT: EXTRA"):
            validator.validate_record("STUDY", {"formKey": "F_CONSENT", "data": {"EXTRA": 1}})


@pytest.mark.parametrize("async_mode", [False, True])
def test_disabled_form_rejects_new_records_and_allows_existing_updates(async_mode: bool) -> None:
    """Disabled Forms fail new Record writes with rule_id='disabled_form' and allow updates."""
    from imednet.models.forms import Form
    from imednet.models.jobs import Job
    from imednet_workflows.record_update import AsyncRecordUpdateWorkflow, RecordUpdateWorkflow

    retired_form = Form.model_validate(
        {
            "studyKey": "STUDY",
            "formId": 404,
            "formKey": "F_RETIRED",
            "formName": "Retired Instrument",
            "disabled": True,
        }
    )
    active_var = Variable(
        studyKey="STUDY",
        variable_name="SCORE",
        variable_type="integer",
        form_id=404,
        form_key="F_RETIRED",
    )

    sdk = MagicMock()
    job = Job.model_validate({"jobId": "job-1", "batchId": "batch-1", "state": "OPEN"})
    if async_mode:
        sdk.get_forms = AsyncMock(return_value=[retired_form])
        sdk.get_variables = AsyncMock(return_value=[active_var])
        sdk.create_record = AsyncMock(return_value=job)
        validator = AsyncSchemaValidator(sdk)  # type: ignore[assignment]

        with pytest.raises(ValidationError, match="Form F_RETIRED is disabled"):
            asyncio.run(validator.validate_record("STUDY", {"formId": 404, "data": {"SCORE": 10}}))

        report = asyncio.run(
            validator.validate_batch(
                "STUDY",
                [{"formId": 404, "data": {"SCORE": 10}}],
                collect_errors=True,
            )
        )
        assert not report.is_valid
        assert report.errors[0].rule_id == "disabled_form"
        assert report.errors[0].form_key == "F_RETIRED"

        # Existing record updates via recordId, recordOid, and visitId remain permitted
        asyncio.run(
            validator.validate_record(
                "STUDY", {"recordId": 9001, "formId": 404, "data": {"SCORE": 10}}
            )
        )
        asyncio.run(
            validator.validate_record(
                "STUDY", {"recordOid": "OID-9", "formKey": "F_RETIRED", "data": {"SCORE": 10}}
            )
        )
        asyncio.run(
            validator.validate_record(
                "STUDY", {"visitId": 77, "formKey": "F_RETIRED", "data": {"SCORE": 10}}
            )
        )

        wf = AsyncRecordUpdateWorkflow(sdk)
        wf_summary = asyncio.run(
            wf.create_or_update_records_batch(
                "STUDY",
                [{"formKey": "F_RETIRED", "subjectKey": "SUB1", "data": {"SCORE": 10}}],
                dry_run=True,
                collect_errors=True,
            )
        )
        assert wf_summary.validation_report is not None
        assert wf_summary.validation_report.errors[0].rule_id == "disabled_form"
    else:
        from imednet import ImednetSDK

        sync_sdk = MagicMock(spec=ImednetSDK)
        sync_sdk.get_forms.return_value = [retired_form]
        sync_sdk.get_variables.return_value = [active_var]
        sync_sdk.create_record.return_value = job
        validator = SchemaValidator(sync_sdk)

        with pytest.raises(ValidationError, match="Form F_RETIRED is disabled"):
            validator.validate_record("STUDY", {"formId": 404, "data": {"SCORE": 10}})

        report = validator.validate_batch(
            "STUDY",
            [{"formId": 404, "data": {"SCORE": 10}}],
            collect_errors=True,
        )
        assert not report.is_valid
        assert report.errors[0].rule_id == "disabled_form"
        assert report.errors[0].form_key == "F_RETIRED"

        validator.validate_record("STUDY", {"recordId": 9001, "formId": 404, "data": {"SCORE": 10}})
        validator.validate_record(
            "STUDY", {"recordOid": "OID-9", "formKey": "F_RETIRED", "data": {"SCORE": 10}}
        )
        validator.validate_record(
            "STUDY", {"visitId": 77, "formKey": "F_RETIRED", "data": {"SCORE": 10}}
        )

        wf = RecordUpdateWorkflow(sync_sdk)
        wf_dry = wf.create_or_update_records_batch(
            "STUDY",
            [{"formKey": "F_RETIRED", "subjectKey": "SUB1", "data": {"SCORE": 10}}],
            dry_run=True,
        )
        assert wf_dry.validation_report is not None
        assert wf_dry.validation_report.errors[0].rule_id == "disabled_form"

        with pytest.raises(ValidationError, match="Form F_RETIRED is disabled"):
            wf.create_or_update_records(
                "STUDY",
                [{"formKey": "F_RETIRED", "subjectKey": "SUB1", "data": {"SCORE": 10}}],
            )
        sync_sdk.create_record.assert_not_called()


def test_record_update_workflow_avoids_repeat_refresh_on_cached_zero_variable_form() -> None:
    """RecordUpdateWorkflow refreshes only once for active zero-Variable Forms."""
    from imednet import ImednetSDK
    from imednet.models.forms import Form
    from imednet.models.jobs import Job
    from imednet_workflows.record_update import RecordUpdateWorkflow

    zero_var_form = Form.model_validate(
        {
            "studyKey": "STUDY",
            "formId": 555,
            "formKey": "F_CONSENT",
            "formName": "Consent",
            "disabled": False,
        }
    )
    sdk = MagicMock(spec=ImednetSDK)
    sdk.get_forms.return_value = [zero_var_form]
    sdk.get_variables.return_value = []
    sdk.create_record.return_value = Job.model_validate(
        {"jobId": "j-1", "batchId": "b-1", "state": "OPEN"}
    )

    wf = RecordUpdateWorkflow(sdk)
    wf.create_or_update_records_batch(
        "STUDY", [{"formKey": "F_CONSENT", "subjectKey": "SUB1", "data": {}}], dry_run=True
    )
    wf.create_or_update_records_batch(
        "STUDY", [{"formId": 555, "subjectKey": "SUB1", "data": {}}], dry_run=True
    )

    sdk.get_forms.assert_called_once_with(study_key="STUDY")
    sdk.get_variables.assert_called_once_with(study_key="STUDY")


@pytest.mark.parametrize("async_mode", [False, True])
@pytest.mark.parametrize("prefetched", [False, True])
def test_quality_gates_retain_zero_variable_and_historical_disabled_forms(
    async_mode: bool, prefetched: bool
) -> None:
    """apply_quality_gate and async_apply_quality_gate retain valid zero-var and retired records."""
    from imednet.integrations.sink_base import (
        SinkConfig,
        apply_quality_gate,
        async_apply_quality_gate,
    )
    from imednet.models.forms import Form

    forms = [
        Form.model_validate(
            {
                "studyKey": "STUDY",
                "formId": 10,
                "formKey": "F_CONSENT",
                "formName": "Consent",
                "disabled": False,
            }
        ),
        Form.model_validate(
            {
                "studyKey": "STUDY",
                "formId": 20,
                "formKey": "F_OLD_VS",
                "formName": "Historical Vitals",
                "disabled": True,
            }
        ),
    ]
    variables = [
        Variable(
            studyKey="STUDY",
            variable_name="HR",
            variable_type="integer",
            form_id=20,
            form_key="F_OLD_VS",
        )
    ]
    records = [
        {"record_id": 1, "form_key": "F_CONSENT", "record_data": {}},
        {"record_id": 2, "form_id": 20, "record_data": {"HR": 72}},
        {"record_id": 3, "form_key": "F_UNKNOWN", "record_data": {}},
    ]
    cfg = SinkConfig("STUDY", quality_gate_enabled=True, min_schema_readiness_score=80.0)

    if async_mode:
        sdk = MagicMock()
        sdk.get_forms = AsyncMock(return_value=forms)
        sdk.get_variables = AsyncMock(return_value=variables)

        async def _collect() -> list[dict[str, object]]:
            gate_iter = async_apply_quality_gate(
                sdk,
                "STUDY",
                records,
                cfg,
                variables=variables if prefetched else None,
                forms=forms if prefetched else None,
            )
            return [r async for r in gate_iter]

        kept = asyncio.run(_collect())
    else:
        sdk = MagicMock()
        sdk.get_forms.return_value = forms
        sdk.get_variables.return_value = variables
        kept = list(
            apply_quality_gate(
                sdk,
                "STUDY",
                records,
                cfg,
                variables=variables if prefetched else None,
                forms=forms if prefetched else None,
            )
        )

    assert [r["record_id"] for r in kept] == [1, 2]


@pytest.mark.parametrize("async_mode", [False, True])
def test_validators_and_entry_delegate_to_validate_record_data_and_skip_unconfigured_mock_forms(
    async_mode: bool,
) -> None:
    """validate_record_entry and SchemaValidator delegate to validate_record_data and skip unconfigured mock forms."""
    from unittest.mock import patch

    from imednet.models.forms import Form
    from imednet.validation import cache as cache_mod
    from imednet.validation.cache import AsyncSchemaCache, SchemaCache, validate_record_entry

    retired_form = Form.model_validate(
        {
            "studyKey": "STUDY",
            "formId": 99,
            "formKey": "F_OLD",
            "formName": "Old Form",
            "disabled": True,
        }
    )
    var = Variable(
        studyKey="STUDY",
        variable_name="SCORE",
        variable_type="integer",
        form_id=99,
        form_key="F_OLD",
    )

    if async_mode:
        unconfigured_forms = MagicMock()

        async def _async_vars(**kwargs: object):
            yield var

        vars_ep = MagicMock(list=MagicMock(side_effect=_async_vars))
        async_cache = AsyncSchemaCache()
        asyncio.run(async_cache.refresh(unconfigured_forms, vars_ep, "STUDY"))
        unconfigured_forms.list.assert_not_called()

        sdk = MagicMock()
        sdk.get_forms = AsyncMock(return_value=[retired_form])
        sdk.get_variables = AsyncMock(return_value=[var])
        validator = AsyncSchemaValidator(sdk)  # type: ignore[assignment]
        with patch.object(
            cache_mod, "validate_record_data", wraps=cache_mod.validate_record_data
        ) as spy:
            asyncio.run(
                validator.validate_record(
                    "STUDY", {"recordId": 10, "formKey": "F_OLD", "data": {"SCORE": 5}}
                )
            )
            assert spy.call_count == 1
            assert spy.call_args.kwargs.get("allow_disabled_form") is True
    else:
        unconfigured_forms = MagicMock()
        vars_ep = MagicMock()
        vars_ep.list.return_value = [var]
        sync_cache = SchemaCache()
        sync_cache.refresh(unconfigured_forms, vars_ep, "STUDY")
        unconfigured_forms.list.assert_not_called()

        sync_cache.populate([var], study_key="STUDY", forms=[retired_form])
        sdk = MagicMock()
        sdk.get_forms.return_value = [retired_form]
        sdk.get_variables.return_value = [var]
        validator = SchemaValidator(sdk)  # type: ignore[assignment]
        with patch.object(
            cache_mod, "validate_record_data", wraps=cache_mod.validate_record_data
        ) as spy:
            validate_record_entry(
                sync_cache,
                {"recordId": 10, "formKey": "F_OLD", "data": {"SCORE": 5}},
                study_key="STUDY",
            )
            validator.validate_record(
                "STUDY", {"recordId": 11, "formKey": "F_OLD", "data": {"SCORE": 7}}
            )
            assert spy.call_count == 2
            assert all(c.kwargs.get("allow_disabled_form") is True for c in spy.call_args_list)


@pytest.mark.parametrize("async_mode", [False, True])
def test_schema_validator_cold_cache_formless_update_refreshes_once_and_validates(
    async_mode: bool,
) -> None:
    """SchemaValidator and AsyncSchemaValidator refresh a cold cache once for formless updates."""
    from imednet.utils.tabular import MASKED_SENTINEL

    age_var = Variable(
        studyKey="STUDY",
        variable_name="AGE",
        variable_type="integer",
        form_id=1,
        form_key="F1",
    )
    name_var = Variable(
        studyKey="STUDY",
        variable_name="PATIENT_NAME",
        variable_type="text",
        form_id=1,
        form_key="F1",
    )
    sdk = MagicMock()
    if async_mode:
        sdk.get_variables = AsyncMock(return_value=[age_var, name_var])
        validator = AsyncSchemaValidator(sdk)  # type: ignore[assignment]
    else:
        sdk.get_variables.return_value = [age_var, name_var]
        validator = SchemaValidator(sdk)  # type: ignore[assignment]

    valid_update = {"recordId": 42, "data": {"AGE": 35, "PATIENT_NAME": "Jane"}}
    bad_type_update = {"recordId": 42, "data": {"AGE": "not-an-int"}}
    unknown_var_update = {"recordId": 42, "data": {"UNKNOWN_FIELD": 1}}
    masked_phi_update = {"recordId": 42, "data": {"PATIENT_NAME": MASKED_SENTINEL}}

    if async_mode:
        asyncio.run(validator.validate_record("STUDY", valid_update))
        with pytest.raises(ValidationError, match="integer"):
            asyncio.run(validator.validate_record("STUDY", bad_type_update))
        with pytest.raises(ValidationError, match="Unknown variable UNKNOWN_FIELD"):
            asyncio.run(validator.validate_record("STUDY", unknown_var_update))
        with pytest.raises(ValidationError, match="masked PHI sentinel"):
            asyncio.run(validator.validate_record("STUDY", masked_phi_update))
        with pytest.raises(ValidationError, match="integer"):
            asyncio.run(validator.validate_batch("STUDY", [bad_type_update], collect_errors=False))
        report = asyncio.run(
            validator.validate_batch(
                "STUDY",
                [bad_type_update, unknown_var_update, masked_phi_update],
                collect_errors=True,
            )
        )
        sdk.get_variables.assert_awaited_once_with(study_key="STUDY")
    else:
        validator.validate_record("STUDY", valid_update)
        with pytest.raises(ValidationError, match="integer"):
            validator.validate_record("STUDY", bad_type_update)
        with pytest.raises(ValidationError, match="Unknown variable UNKNOWN_FIELD"):
            validator.validate_record("STUDY", unknown_var_update)
        with pytest.raises(ValidationError, match="masked PHI sentinel"):
            validator.validate_record("STUDY", masked_phi_update)
        with pytest.raises(ValidationError, match="integer"):
            validator.validate_batch("STUDY", [bad_type_update], collect_errors=False)
        report = validator.validate_batch(
            "STUDY",
            [bad_type_update, unknown_var_update, masked_phi_update],
            collect_errors=True,
        )
        sdk.get_variables.assert_called_once_with(study_key="STUDY")

    assert not report.is_valid
    assert [e.rule_id for e in report.errors] == ["invalid_type", "unknown_variable", "masked_phi"]


@pytest.mark.parametrize("async_mode", [False, True])
def test_schema_validator_cold_cache_empty_study_refreshes_only_once_for_formless_updates(
    async_mode: bool,
) -> None:
    """A cold-cache study with zero forms still refreshes only once for formless updates."""
    sdk = MagicMock()
    if async_mode:
        sdk.get_variables = AsyncMock(return_value=[])
        validator = AsyncSchemaValidator(sdk)  # type: ignore[assignment]
        asyncio.run(validator.validate_record("EMPTY_STUDY", {"recordId": 1, "data": {"AGE": 10}}))
        asyncio.run(validator.validate_record("EMPTY_STUDY", {"recordId": 2, "data": {"AGE": 20}}))
        sdk.get_variables.assert_awaited_once_with(study_key="EMPTY_STUDY")
    else:
        sdk.get_variables.return_value = []
        validator = SchemaValidator(sdk)  # type: ignore[assignment]
        validator.validate_record("EMPTY_STUDY", {"recordId": 1, "data": {"AGE": 10}})
        validator.validate_record("EMPTY_STUDY", {"recordId": 2, "data": {"AGE": 20}})
        sdk.get_variables.assert_called_once_with(study_key="EMPTY_STUDY")
