"""Unit and integration tests for unified DataDictionary & SchemaCache validation."""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from imednet import AsyncImednetSDK, ImednetSDK
from imednet.datadict import (
    BusinessLogicRule,
    Choice,
    DataDictionary,
    load_from_redcap,
    parse_logic_xml,
)
from imednet.datadict import (
    Form as DDForm,
)
from imednet.datadict import (
    Variable as DDVariable,
)
from imednet.errors import UnknownVariableTypeError, ValidationError
from imednet.models.variables import Variable as ApiVariable
from imednet.spi.validation import ValidationSchemaProtocol as SpiValidationSchemaProtocol
from imednet.validation import (
    AsyncSchemaCache,
    AsyncSchemaValidator,
    SchemaCache,
    SchemaValidator,
    ValidationSchemaProtocol,
    validate_record_data,
    validate_record_entry,
)
from imednet.validation.cache import calculate_readiness_score


def _sample_data_dictionary() -> DataDictionary:
    return DataDictionary(
        forms=[
            DDForm(
                formKey="F_DM",
                formName="Demographics",
                formId=301,
                formType="Subject",
                variables=[
                    DDVariable(
                        variableName="SUBJID",
                        variableType="Text",
                        required="Yes",
                        extraAttributes={"minLength": 3, "maxLength": 8},
                    ),
                    DDVariable(
                        variableName="AGE",
                        variableType="Integer",
                        required="Yes",
                        extraAttributes={"minValue": 18, "maxValue": 120},
                    ),
                    DDVariable(
                        variableName="SEX",
                        variableType="Radio",
                        required="Yes",
                        choices=[
                            Choice(choiceText="Male", choiceValue="M"),
                            Choice(choiceText="Female", choiceValue="F"),
                        ],
                    ),
                    DDVariable(
                        variableName="RACE",
                        variableType="Multi Select",
                        required="No",
                        choices=[
                            Choice(choiceText="Asian", choiceValue="ASIAN"),
                            Choice(choiceText="Black", choiceValue="BLACK"),
                            Choice(choiceText="White", choiceValue="WHITE"),
                        ],
                    ),
                    DDVariable(
                        variableName="PREG",
                        variableType="Single Select",
                        required="Auto Query",
                        choices=[
                            Choice(choiceText="Yes", choiceValue="Yes"),
                            Choice(choiceText="No", choiceValue="No"),
                        ],
                    ),
                    DDVariable(
                        variableName="BMI",
                        variableType="Float",
                        required="No",
                        extraAttributes={"minValue": 10.0, "maxValue": 80.0},
                    ),
                ],
                businessLogic=[
                    BusinessLogicRule(
                        id="BL_1",
                        name="Male Pregnancy Rule",
                        type="Form",
                        status="Active",
                        form="F_DM",
                        logic=parse_logic_xml(
                            "<rule><conditions>"
                            "<condition><variable>SEX</variable><operator>==</operator><value>M</value><true/></condition>"
                            "<condition><variable>PREG</variable><operator>==</operator><value>Yes</value><true/></condition>"
                            "</conditions>"
                            "<actions><action><type>error</type><message>Male subject cannot be pregnant</message></action></actions>"
                            "</rule>"
                        ),
                    ),
                    BusinessLogicRule(
                        id="BL_2",
                        name="High BMI Query",
                        type="Query",
                        status="Active",
                        form="F_DM",
                        logic=parse_logic_xml(
                            "<rule><conditions>"
                            "<condition><variable>BMI</variable><operator>&gt;</operator><value>45</value><true/></condition>"
                            "</conditions>"
                            "<actions><action><type>query</type><message>Confirm high BMI</message></action></actions>"
                            "</rule>"
                        ),
                    ),
                ],
            )
        ]
    )


def test_validation_schema_protocol_conformance() -> None:
    """BaseSchemaCache subclasses and DataDictionary satisfy ValidationSchemaProtocol."""
    assert ValidationSchemaProtocol is SpiValidationSchemaProtocol
    cache = SchemaCache()
    async_cache = AsyncSchemaCache()
    dd = _sample_data_dictionary()

    assert isinstance(cache, ValidationSchemaProtocol)
    assert isinstance(async_cache, ValidationSchemaProtocol)
    assert isinstance(dd, ValidationSchemaProtocol)
    assert dd.form_key_from_id(301) == "F_DM"
    assert dd.form_key_from_id("301") == "F_DM"
    assert dd.form_key_from_id(999) is None


@pytest.mark.parametrize(
    ("var_type", "valid_value", "invalid_value"),
    [
        ("Coded", "M", True),
        ("Coded", 1, 1.5),
        ("Coded", 0, ["M"]),
        ("Coded", "Female", {"code": "F"}),
        ("Radio", "OPT_A", ["OPT_A"]),
        ("Radio", 2, False),
        ("Dropdown", "1", 2.5),
        ("Dropdown", 3, {"opt": 3}),
        ("Single Select", "CHOICE_1", True),
        ("Single Select", 99, ["CHOICE_1"]),
        ("Yes/No", "Yes", True),
        ("Yes/No", 1, False),
        ("Yes/No", 0, 1.5),
        ("Checkbox", "A`B", 123),
        ("Checkbox", ["A", "B"], [1.5]),
        ("Checkbox", [1, 2], [True]),
        ("Checkbox", True, {"a": 1}),
        ("Checkbox", False, 3.14),
        ("Multi Select", "ASIAN`WHITE", 42),
        ("Multi Select", ["ASIAN", "WHITE"], [False]),
        ("Multi Select", [1, 2], {"race": 1}),
        ("Multi Select", "ASIAN, WHITE", True),
        ("Multi Select", ("A", "B"), False),
        ("Memo", "Detailed clinical observation.", 42),
        ("TextArea", "Clinical narrative text.", 100),
        ("Notes", "Investigator follow-up note.", ["note"]),
        ("Date/Time Precision", "2026-03", 202603),
        ("Signature", "Dr. Smith", 1),
        ("File", "consent.pdf", ["consent.pdf"]),
        ("Descriptive", "Section instructions", True),
        ("Calculation", 42.5, True),
        ("Calculation", "42.5", False),
        ("Slider", 50, True),
        ("Slider", 75.5, False),
        ("Slider", "50", [50]),
    ],
)
def test_canonical_variable_type_validators(
    var_type: str,
    valid_value: object,
    invalid_value: object,
) -> None:
    """All canonical iMednet Variable types validate accepted values and reject bad types."""
    cache = SchemaCache()
    cache.populate(
        [
            ApiVariable(
                variable_name="V_TEST",
                variable_type=var_type,
                form_id=10,
                form_key="F_TEST",
            )
        ]
    )
    validate_record_data(cache, "F_TEST", {"V_TEST": valid_value})
    with pytest.raises(ValidationError):
        validate_record_data(cache, "F_TEST", {"V_TEST": invalid_value})


@pytest.mark.parametrize("var_type", ["Integer", "Number", "Float", "Decimal"])
@pytest.mark.parametrize("bool_val", [True, False])
def test_numeric_validators_reject_booleans(var_type: str, bool_val: bool) -> None:
    """validate_record_data rejects True and False on Integer/Number/Float/Decimal Variables."""
    cache = SchemaCache()
    cache.populate(
        [
            ApiVariable(
                variable_name="NUM_VAR",
                variable_type=var_type,
                form_id=1,
                form_key="F1",
            )
        ]
    )
    with pytest.raises(ValidationError):
        validate_record_data(cache, "F1", {"NUM_VAR": bool_val})


def test_cold_cache_form_id_refresh_and_unknown_form_id_sync_and_async() -> None:
    """SchemaValidator and AsyncSchemaValidator refresh cold caches for formId records."""
    var = ApiVariable(variable_name="V_AGE", variable_type="Number", form_id=301, form_key="F_DM")

    sync_sdk = MagicMock()
    sync_sdk.get_variables.return_value = [var]
    validator = SchemaValidator(sync_sdk)

    # Cold cache + formId triggers refresh and catches invalid bool value on numeric variable
    with pytest.raises(ValidationError, match="integer"):
        validator.validate_record("STUDY", {"formId": 301, "data": {"V_AGE": True}})
    sync_sdk.get_variables.assert_called_once_with(study_key="STUDY")

    # Unknown formId raises ValidationError
    with pytest.raises(ValidationError, match="Unknown form ID 999"):
        validator.validate_record("STUDY", {"formId": 999, "data": {"V_AGE": 30}})

    # validate_record_entry also rejects unknown formId directly
    with pytest.raises(ValidationError, match="Unknown form ID 999"):
        validate_record_entry(validator.schema, {"formId": 999, "data": {"V_AGE": 30}})


@pytest.mark.asyncio
async def test_async_cold_cache_form_id_refresh_and_unknown_form_id() -> None:
    """AsyncSchemaValidator refreshes cold caches on formId payloads and rejects unknown formId."""
    var = ApiVariable(variable_name="V_AGE", variable_type="Number", form_id=301, form_key="F_DM")
    async_sdk = MagicMock()
    async_sdk.get_variables = AsyncMock(return_value=[var])

    validator = AsyncSchemaValidator(async_sdk)
    await validator.validate_record("STUDY", {"formId": 301, "data": {"V_AGE": 40}})
    async_sdk.get_variables.assert_awaited_once_with(study_key="STUDY")

    with pytest.raises(ValidationError, match="Unknown form ID 404"):
        await validator.validate_record("STUDY", {"formId": 404, "data": {"V_AGE": 40}})


def test_simulation_mode_f_dm_coded_submission_and_cold_form_id() -> None:
    """ImednetSDK simulation mode validates F_DM Coded V_GENDER and cold formId=301."""
    sdk = ImednetSDK(
        api_key="sim-key",  # pragma: allowlist secret
        security_key="sim-sec",  # pragma: allowlist secret
        simulation_mode=True,
    )
    try:
        cache_by_key = SchemaCache()
        cache_by_key.refresh(sdk.forms, sdk.variables, "STUDY")
        job1 = sdk.records.create(
            "STUDY",
            [
                {
                    "formKey": "F_DM",
                    "subjectKey": "SUBJ-001",
                    "data": {"V_AGE": 34, "V_GENDER": "F"},
                }
            ],
            schema=cache_by_key,
        )
        assert job1.batch_id

        # Cold validator using formId=301 from simulation/state.py
        validator = SchemaValidator(sdk)
        validator.validate_record(
            "STUDY",
            {"formId": 301, "subjectKey": "SUBJ-001", "data": {"V_AGE": 35, "V_GENDER": "M"}},
        )
        with pytest.raises(ValidationError, match="Unknown form ID 9999"):
            validator.validate_record(
                "STUDY",
                {"formId": 9999, "subjectKey": "SUBJ-001", "data": {"V_AGE": 35}},
            )
    finally:
        sdk.close()


def test_datadictionary_choices_bounds_lengths_required_and_xml_rules(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """DataDictionary enforces choices, numeric bounds, text lengths, Yes vs Auto Query, and XML rules."""
    dd = _sample_data_dictionary()

    # Valid record (omitting PREG triggers Auto Query warning, not ValidationError; BMI > 45 triggers Query warning)
    with caplog.at_level(logging.WARNING):
        validate_record_data(
            dd,
            "F_DM",
            {
                "SUBJID": "SUBJ01",
                "AGE": 35,
                "SEX": "F",
                "RACE": "ASIAN`WHITE",
                "BMI": 48.5,
            },
        )
    assert any("Auto Query" in rec.message for rec in caplog.records)
    assert any("High BMI Query" in rec.message for rec in caplog.records)

    # Missing Required="Yes" raises ValidationError
    with pytest.raises(ValidationError, match="Required variable 'SUBJID'"):
        validate_record_data(dd, "F_DM", {"AGE": 35, "SEX": "F"})

    # Invalid single-select Choice raises ValidationError
    with pytest.raises(ValidationError, match="Invalid choice 'X'"):
        validate_record_data(dd, "F_DM", {"SUBJID": "SUBJ01", "AGE": 35, "SEX": "X"})

    # Invalid multi-select Choice raises ValidationError
    with pytest.raises(ValidationError, match="Invalid choice"):
        validate_record_data(
            dd,
            "F_DM",
            {"SUBJID": "SUBJ01", "AGE": 35, "SEX": "F", "RACE": "ASIAN`UNKNOWN"},
        )

    # Numeric min/max bounds
    with pytest.raises(ValidationError, match="GE 18"):
        validate_record_data(dd, "F_DM", {"SUBJID": "SUBJ01", "AGE": 16, "SEX": "F"})
    with pytest.raises(ValidationError, match="LE 120"):
        validate_record_data(dd, "F_DM", {"SUBJID": "SUBJ01", "AGE": 130, "SEX": "F"})

    # Text min/max lengths
    with pytest.raises(ValidationError, match="shorter than minimum length 3"):
        validate_record_data(dd, "F_DM", {"SUBJID": "AB", "AGE": 35, "SEX": "F"})
    with pytest.raises(ValidationError, match="exceeds maximum length 8"):
        validate_record_data(dd, "F_DM", {"SUBJID": "ABCDEFGHI", "AGE": 35, "SEX": "F"})

    # XML Form edit check violation raises ValidationError
    with pytest.raises(ValidationError, match="Male subject cannot be pregnant"):
        validate_record_data(
            dd,
            "F_DM",
            {"SUBJID": "SUBJ01", "AGE": 35, "SEX": "M", "PREG": "Yes"},
        )

    # Readiness score penalizes hard XML rule failures and records hard_errors
    score, reasons = calculate_readiness_score(
        dd,
        "F_DM",
        {
            "SUBJID": "SUBJ01",
            "AGE": 35,
            "SEX": "M",
            "RACE": "ASIAN",
            "PREG": "Yes",
            "BMI": 22.0,
        },
    )
    assert score < 100.0
    assert score == pytest.approx((6 / 7) * 100.0)
    assert any("Male Pregnancy Rule" in r for r in reasons)


def test_redcap_loaded_datadictionary_enforces_both_min_and_max_bounds() -> None:
    """REDCap loader evaluates textValidationMin/Max as soft warnings unless @HARD is set."""
    csv_text = (
        "Variable / Field Name,Form Name,Field Type,Field Label,"
        '"Choices, Calculations, or Slider Labels",Text Validation Type OR Show Slider Number,'
        "Text Validation Min,Text Validation Max,Required Field?,Field Annotation\n"
        "height_cm,vitals,text,Height,,number,50,250,y,\n"
        "weight_kg,vitals,text,Weight,,number,30,300,y,@HARD\n"
    )
    dd = load_from_redcap(csv_text, study_key="STUDY")
    ok_report = validate_record_data(
        dd, "vitals", {"height_cm": 175.0, "weight_kg": 70.0}, collect_errors=True
    )
    assert ok_report is not None
    assert ok_report.is_valid
    assert ok_report.errors == []
    assert ok_report.warnings == []

    # Soft REDCap bounds warn without failing validation or penalizing readiness score
    for bad_height, expected_comp in ((40.0, "GE 50"), (260.0, "LE 250")):
        soft_report = validate_record_data(
            dd, "vitals", {"height_cm": bad_height, "weight_kg": 70.0}, collect_errors=True
        )
        assert soft_report is not None
        assert soft_report.is_valid
        assert soft_report.errors == []
        assert len(soft_report.warnings) == 1
        assert soft_report.warnings[0].rule_id == "range_check_soft"
        assert soft_report.warnings[0].severity == "warning"
        assert expected_comp in soft_report.warnings[0].message

        score, reasons = calculate_readiness_score(
            dd, "vitals", {"height_cm": bad_height, "weight_kg": 70.0}
        )
        assert score == 100.0
        assert any("Soft RangeCheck warning" in r for r in reasons)

    # @HARD annotation promotes REDCap bounds to blocking errors
    with pytest.raises(ValidationError, match="GE 30"):
        validate_record_data(dd, "vitals", {"height_cm": 175.0, "weight_kg": 20.0})
    with pytest.raises(ValidationError, match="LE 300"):
        validate_record_data(dd, "vitals", {"height_cm": 175.0, "weight_kg": 350.0})


@pytest.mark.asyncio
async def test_records_endpoint_accepts_datadictionary_sync_and_async() -> None:
    """RecordsEndpoint.create and AsyncRecordsEndpoint.create validate with DataDictionary."""
    dd = _sample_data_dictionary()

    # Sync SDK (simulation mode)
    sdk = ImednetSDK(
        api_key="sim-key",  # pragma: allowlist secret
        security_key="sim-sec",  # pragma: allowlist secret
        simulation_mode=True,
    )
    try:
        with pytest.raises(ValidationError, match="Invalid choice"):
            sdk.records.create(
                "STUDY",
                [
                    {
                        "formKey": "F_DM",
                        "subjectKey": "SUB01",
                        "data": {"SUBJID": "SUB01", "AGE": 30, "SEX": "BAD"},
                    }
                ],
                schema=dd,
            )

        with pytest.raises(ValidationError, match="Required variable 'AGE'"):
            sdk.records.create(
                "STUDY",
                [
                    {
                        "formKey": "F_DM",
                        "subjectKey": "SUB01",
                        "data": {"SUBJID": "SUB01", "SEX": "F"},
                    }
                ],
                schema=dd,
            )

        with pytest.raises(ValidationError, match="Male subject cannot be pregnant"):
            sdk.records.create(
                "STUDY",
                [
                    {
                        "formId": 301,
                        "subjectKey": "SUB01",
                        "data": {"SUBJID": "SUB01", "AGE": 30, "SEX": "M", "PREG": "Yes"},
                    }
                ],
                schema=dd,
            )

        valid_job = sdk.records.create(
            "STUDY",
            [
                {
                    "formId": 301,
                    "subjectKey": "SUB01",
                    "data": {"SUBJID": "SUB01", "AGE": 30, "SEX": "F", "PREG": "No"},
                }
            ],
            schema=dd,
        )
        assert valid_job.batch_id
    finally:
        sdk.close()

    # Async SDK (simulation mode)
    async with AsyncImednetSDK(
        api_key="sim-key",  # pragma: allowlist secret
        security_key="sim-sec",  # pragma: allowlist secret
        simulation_mode=True,
    ) as async_sdk:
        with pytest.raises(ValidationError, match="Invalid choice"):
            await async_sdk.records.create(
                "STUDY",
                [
                    {
                        "formKey": "F_DM",
                        "subjectKey": "SUB01",
                        "data": {"SUBJID": "SUB01", "AGE": 30, "SEX": "INVALID"},
                    }
                ],
                schema=dd,
            )

        with pytest.raises(ValidationError, match="Male subject cannot be pregnant"):
            await async_sdk.records.create(
                "STUDY",
                [
                    {
                        "formKey": "F_DM",
                        "subjectKey": "SUB01",
                        "data": {"SUBJID": "SUB01", "AGE": 30, "SEX": "M", "PREG": "Yes"},
                    }
                ],
                schema=dd,
            )

        async_job = await async_sdk.records.create(
            "STUDY",
            [
                {
                    "formKey": "F_DM",
                    "subjectKey": "SUB01",
                    "data": {"SUBJID": "SUB01", "AGE": 30, "SEX": "F"},
                }
            ],
            schema=dd,
        )
        assert async_job.batch_id


def test_datadict_validation_explicit_or_group_rule() -> None:
    """validate_record_data enforces explicit <or> XML rules on both one-true, both-true, and neither-true payloads."""
    dd = DataDictionary(
        forms=[
            DDForm(
                formKey="VS",
                formId="10",
                variables=[
                    DDVariable(variableName="SYS_BP", variableType="Integer"),
                    DDVariable(variableName="DIA_BP", variableType="Integer"),
                ],
                businessLogic=[
                    BusinessLogicRule(
                        id="VS-OR-1",
                        name="Critical BP Range",
                        type="Form",
                        status="Active",
                        form="VS",
                        logic=parse_logic_xml(
                            "<rule><conditions><or>"
                            "<condition><variable>SYS_BP</variable><operator>&gt;</operator><value>220</value></condition>"
                            "<condition><variable>DIA_BP</variable><operator>&lt;</operator><value>40</value></condition>"
                            "</or></conditions>"
                            "<actions><action><type>error</type><message>Critical BP</message></action></actions></rule>"
                        ),
                    )
                ],
            )
        ]
    )

    with pytest.raises(ValidationError, match="Critical BP"):
        validate_record_data(dd, "VS", {"SYS_BP": 230, "DIA_BP": 80})

    with pytest.raises(ValidationError, match="Critical BP"):
        validate_record_data(dd, "VS", {"SYS_BP": 120, "DIA_BP": 35})

    with pytest.raises(ValidationError, match="Critical BP"):
        validate_record_data(dd, "VS", {"SYS_BP": 230, "DIA_BP": 35})

    validate_record_data(dd, "VS", {"SYS_BP": 120, "DIA_BP": 80})


@pytest.mark.parametrize(
    ("raw_type", "valid_value"),
    [
        ("  single   select  ", "OPT_1"),
        ("SINGLE_SELECT", 1),
        ("single-select", "OPT_2"),
        ("SingleSelect", 2),
        ("  multi\tselect\n", ["A", 1]),
        ("MULTI_SELECT", "A`B"),
        ("Date / Time   Precision", "2026-03"),
        ("date_time_precision", "2026-03-15"),
        ("Yes / No", 1),
        ("YES_NO", "No"),
        ("Text   Area", "free text"),
        ("Drop   Down", "A"),
        ("Check   Box", (1, "B")),
        ("  MEMO  ", "clinical note"),
        ("  NOTES ", "visit note"),
        ("  SLIDER ", "75"),
    ],
)
def test_type_matching_normalizes_casing_and_whitespace_and_rejects_unknown(
    raw_type: str, valid_value: object
) -> None:
    """Type lookup normalizes casing/whitespace across multi-word types and rejects unknown names."""
    cache = SchemaCache()
    cache.populate(
        [
            ApiVariable(
                variable_name="V_NORM",
                variable_type=raw_type,
                form_id=11,
                form_key="F_NORM",
            )
        ]
    )
    validate_record_data(cache, "F_NORM", {"V_NORM": valid_value})
    validate_record_data(cache, "F_NORM", {"V_NORM": None})
    validate_record_data(cache, "F_NORM", {"V_NORM": ""})

    bad_cache = SchemaCache()
    bad_cache.populate(
        [
            ApiVariable(
                variable_name="V_BAD",
                variable_type="Unrecognized Clinical Widget",
                form_id=12,
                form_key="F_BAD",
            )
        ]
    )
    with pytest.raises(UnknownVariableTypeError, match="Unrecognized Clinical Widget"):
        validate_record_data(bad_cache, "F_BAD", {"V_BAD": "val"})
    with pytest.raises(UnknownVariableTypeError, match="Unrecognized Clinical Widget"):
        validate_record_data(bad_cache, "F_BAD", {"V_BAD": ""})


@pytest.mark.asyncio
async def test_seeded_simulation_state_f_dm_validates_sync_and_async() -> None:
    """Seeded SimulationState F_DM records validate cleanly in both sync and async clients."""
    from imednet.simulation.state import SimulationState

    state = SimulationState()
    seeded_f_dm = [r for r in state.records if r.get("formKey") == "F_DM"]
    assert seeded_f_dm

    with ImednetSDK(
        api_key="sim-key",  # pragma: allowlist secret
        security_key="sim-sec",  # pragma: allowlist secret
        simulation_mode=True,
    ) as sync_sdk:
        sync_validator = SchemaValidator(sync_sdk)
        sync_validator.validate_batch("STUDY", seeded_f_dm)
        score, reasons = calculate_readiness_score(
            sync_validator.schema, "F_DM", seeded_f_dm[0]["recordData"]
        )
        assert score == pytest.approx(100.0)
        assert reasons == []

    async with AsyncImednetSDK(
        api_key="sim-key",  # pragma: allowlist secret
        security_key="sim-sec",  # pragma: allowlist secret
        simulation_mode=True,
    ) as async_sdk:
        async_validator = AsyncSchemaValidator(async_sdk)
        await async_validator.validate_batch("STUDY", seeded_f_dm)
        async_score, async_reasons = calculate_readiness_score(
            async_validator.schema, "F_DM", seeded_f_dm[0]["recordData"]
        )
        assert async_score == pytest.approx(100.0)
        assert async_reasons == []


@pytest.mark.asyncio
async def test_retired_deleted_and_disabled_required_variables_skipped_and_form_id_kept() -> None:
    """SchemaCache, AsyncSchemaCache, SchemaValidator, and AsyncSchemaValidator skip retired Variables."""
    from imednet.validation.cache import AsyncSchemaCache

    active_var = ApiVariable.model_validate(
        {
            "variableName": "ACTIVE_NOTES",
            "variableType": "Text",
            "formId": 401,
            "formKey": "F_MIXED",
            "deleted": False,
            "disabled": False,
        }
    )
    deleted_req = ApiVariable.model_validate(
        {
            "variableName": "DELETED_REQ",
            "variableType": "Text",
            "formId": 401,
            "formKey": "F_MIXED",
            "deleted": True,
            "disabled": False,
            "required": True,
        }
    )
    disabled_req = ApiVariable.model_validate(
        {
            "variableName": "DISABLED_REQ",
            "variableType": "Integer",
            "formId": 401,
            "formKey": "F_MIXED",
            "deleted": False,
            "disabled": True,
            "required": True,
        }
    )
    retired_only_form_var = ApiVariable.model_validate(
        {
            "variableName": "LEGACY_REQ",
            "variableType": "Text",
            "formId": 402,
            "formKey": "F_RETIRED_ONLY",
            "deleted": True,
            "required": True,
        }
    )
    all_vars = [active_var, deleted_req, disabled_req, retired_only_form_var]

    cache = SchemaCache()
    cache.populate(all_vars, study_key="STUDY_RET")
    assert list(cache.variables_for_form("F_MIXED", study_key="STUDY_RET").keys()) == [
        "ACTIVE_NOTES"
    ]
    assert cache.variables_for_form("F_RETIRED_ONLY", study_key="STUDY_RET") == {}
    assert cache.form_key_from_id(401, study_key="STUDY_RET") == "F_MIXED"
    assert cache.form_key_from_id(402, study_key="STUDY_RET") == "F_RETIRED_ONLY"

    validate_record_data(cache, "F_MIXED", {"ACTIVE_NOTES": "ok"}, study_key="STUDY_RET")
    validate_record_data(cache, "F_RETIRED_ONLY", {}, study_key="STUDY_RET")

    sync_sdk = MagicMock()
    sync_sdk.get_variables.return_value = all_vars
    sync_validator = SchemaValidator(sync_sdk)
    sync_validator.validate_record("STUDY_RET", {"formId": 401, "data": {"ACTIVE_NOTES": "ok"}})
    sync_validator.validate_record("STUDY_RET", {"formId": 402, "data": {}})

    async_cache = AsyncSchemaCache()
    async_cache.populate(all_vars, study_key="STUDY_RET")
    assert async_cache.form_key_from_id(402, study_key="STUDY_RET") == "F_RETIRED_ONLY"

    async_sdk = MagicMock()
    async_sdk.get_variables = AsyncMock(return_value=all_vars)
    async_validator = AsyncSchemaValidator(async_sdk)
    await async_validator.validate_record(
        "STUDY_RET", {"formId": 401, "data": {"ACTIVE_NOTES": "ok"}}
    )
    await async_validator.validate_record("STUDY_RET", {"formId": 402, "data": {}})


@pytest.mark.parametrize(
    "bad_num",
    [float("nan"), float("inf"), float("-inf"), "nan", "NaN", "inf", "-inf", "Infinity"],
)
@pytest.mark.parametrize("var_type", ["Float", "Decimal", "Calculation", "Slider"])
def test_non_finite_floats_rejected_in_type_and_bounds_validators(
    bad_num: object,
    var_type: str,
) -> None:
    """validate_record_data and _validate_numeric_bounds reject NaN, Inf, and -Inf."""
    from imednet.validation.cache import _validate_numeric_bounds

    with pytest.raises(ValidationError, match="finite"):
        _validate_numeric_bounds("LAB_VAL", "LB", bad_num, 0.0, 100.0)

    dd = DataDictionary(
        forms=[
            DDForm(
                formKey="LB",
                variables=[
                    DDVariable(
                        variableName="LAB_VAL",
                        variableType=var_type,
                        extraAttributes={"minValue": 0, "maxValue": 100},
                    )
                ],
            )
        ]
    )
    with pytest.raises(ValidationError):
        validate_record_data(dd, "LB", {"LAB_VAL": bad_num})


def test_temporal_validators_calendar_clock_and_phi_masking() -> None:
    """Date, DateTime, Date/Time Precision, and Time enforce calendar/clock bounds and mask PHI."""
    from imednet.utils.security import global_sensitivity_registry
    from imednet.utils.tabular import MASKED_SENTINEL

    dd = DataDictionary(
        forms=[
            DDForm(
                formKey="DM",
                variables=[
                    DDVariable(variableName="VISDAT", variableType="Date"),
                    DDVariable(variableName="DateOfBirth", variableType="Date"),
                    DDVariable(variableName="VSDTC", variableType="DateTime"),
                    DDVariable(variableName="ONSET_PREC", variableType="Date/Time Precision"),
                    DDVariable(variableName="VSTIM", variableType="Time"),
                ],
            )
        ]
    )

    validate_record_data(
        dd,
        "DM",
        {
            "VISDAT": "2024-02-29",
            "DateOfBirth": "02-29-2000",
            "VSDTC": "2026-03-15T14:30:00Z",
            "ONSET_PREC": "2026-03",
            "VSTIM": "23:59:59",
        },
    )

    for bad_date in ("2023-02-29", "2024-02-30", "2024-13-01", "02-30-2026", "not-a-date"):
        with pytest.raises(ValidationError):
            validate_record_data(dd, "DM", {"VISDAT": bad_date})

    for bad_dt in ("2023-02-29T10:00:00", "2024-05-01T25:00:00", "bad-datetime"):
        with pytest.raises(ValidationError):
            validate_record_data(dd, "DM", {"VSDTC": bad_dt})

    for bad_prec in ("2026-13", "2023-02-29", "2026-03-15T25", "bad-prec"):
        with pytest.raises(ValidationError):
            validate_record_data(dd, "DM", {"ONSET_PREC": bad_prec})

    for bad_time in ("24:00:00", "25:00:00", "12:60:00", "12:00:60", "noon"):
        with pytest.raises(ValidationError):
            validate_record_data(dd, "DM", {"VSTIM": bad_time})

    # PHI variable DateOfBirth must mask invalid temporal input in error messages
    raw_phi_dob = "1985-02-29"
    assert global_sensitivity_registry.is_sensitive("DateOfBirth")
    with pytest.raises(ValidationError) as exc_info:
        validate_record_data(dd, "DM", {"DateOfBirth": raw_phi_dob})
    assert MASKED_SENTINEL in str(exc_info.value)
    assert raw_phi_dob not in str(exc_info.value)


def test_multi_select_rejects_booleans_and_blank_delimiters_while_checkbox_keeps_bool() -> None:
    """Multi Select rejects bool and blank delimiters; Checkbox preserves bool support."""
    cache = SchemaCache()
    cache.populate(
        [
            ApiVariable(
                variable_name="MS_VAR",
                variable_type="Multi Select",
                form_id=10,
                form_key="F_CHOICE",
            ),
            ApiVariable(
                variable_name="CB_VAR",
                variable_type="Checkbox",
                form_id=10,
                form_key="F_CHOICE",
            ),
        ]
    )

    validate_record_data(cache, "F_CHOICE", {"CB_VAR": True, "MS_VAR": "A`B"})
    validate_record_data(cache, "F_CHOICE", {"CB_VAR": False, "MS_VAR": "A, B"})

    for bad_ms in (True, False, " , , ", " ` ` ", "   "):
        with pytest.raises(ValidationError):
            validate_record_data(cache, "F_CHOICE", {"MS_VAR": bad_ms})

    # Also verify DataDictionary Choice validation rejects bool/blank delimiters and masks PHI
    from imednet.utils.tabular import MASKED_SENTINEL

    dd_choice = DataDictionary(
        forms=[
            DDForm(
                formKey="F_CHOICE",
                variables=[
                    DDVariable(
                        variableName="MS_VAR",
                        variableType="Multi Select",
                        choices=[
                            Choice(choiceValue="A", choiceText="Alpha"),
                            Choice(choiceValue="B", choiceText="Beta"),
                        ],
                    ),
                    DDVariable(
                        variableName="DateOfBirth",
                        variableType="Multi Select",
                        choices=[Choice(choiceValue="1990", choiceText="1990")],
                    ),
                ],
            )
        ]
    )
    for bad_ms in (True, False, " , , ", " ` ` "):
        with pytest.raises(ValidationError):
            validate_record_data(dd_choice, "F_CHOICE", {"MS_VAR": bad_ms})
    with pytest.raises(ValidationError) as exc_info:
        validate_record_data(dd_choice, "F_CHOICE", {"DateOfBirth": "1985-04-12"})
    assert MASKED_SENTINEL in str(exc_info.value)
    assert "1985-04-12" not in str(exc_info.value)


def test_odm_range_checks_comparators_softhard_and_phi_masking(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """extraAttributes['rangeChecks'] enforces all 8 ODM comparators, SoftHard, and PHI masking."""
    from imednet.datadict.logic import extract_variable_constraints
    from imednet.utils.tabular import MASKED_SENTINEL

    dd = DataDictionary(
        forms=[
            DDForm(
                formKey="VS",
                variables=[
                    DDVariable(
                        variableName="HR",
                        variableType="Integer",
                        extraAttributes={
                            "rangeChecks": [
                                {"comparator": "GT", "softHard": "Hard", "checkValue": "30"},
                                {"comparator": "LT", "softHard": "Hard", "checkValue": "220"},
                                {"comparator": "NE", "softHard": "Hard", "checkValue": "999"},
                                {
                                    "comparator": "LE",
                                    "softHard": "Soft",
                                    "checkValue": "100",
                                    "errorMessage": "Tachycardia warning",
                                },
                            ]
                        },
                    ),
                    DDVariable(
                        variableName="DOSE_COHORT",
                        variableType="Integer",
                        extraAttributes={
                            "rangeChecks": [
                                {
                                    "comparator": "IN",
                                    "softHard": "Hard",
                                    "checkValues": ["10", "20", "40"],
                                },
                            ]
                        },
                    ),
                    DDVariable(
                        variableName="VISIT_NUM",
                        variableType="Integer",
                        extraAttributes={
                            "rangeChecks": [
                                {
                                    "comparator": "NOTIN",
                                    "softHard": "Hard",
                                    "checkValues": ["13", "99"],
                                },
                                {"comparator": "GE", "softHard": "Hard", "checkValue": "1"},
                            ]
                        },
                    ),
                    DDVariable(
                        variableName="PROTO_VER",
                        variableType="Integer",
                        extraAttributes={
                            "rangeChecks": [
                                {"comparator": "EQ", "softHard": "Hard", "checkValue": "3"},
                            ]
                        },
                    ),
                    DDVariable(
                        variableName="DateOfBirth",
                        variableType="Date",
                        extraAttributes={
                            "rangeChecks": [
                                {
                                    "comparator": "GE",
                                    "softHard": "Hard",
                                    "checkValue": "1920-01-01",
                                }
                            ]
                        },
                    ),
                ],
            )
        ]
    )

    hr_constraints = extract_variable_constraints(dd.forms[0].variables[0])
    assert [rc.comparator for rc in hr_constraints.range_checks] == ["GT", "LT", "NE", "LE"]
    assert [rc.soft_hard for rc in hr_constraints.range_checks] == ["Hard", "Hard", "Hard", "Soft"]

    # Valid payload with Soft RangeCheck warning (HR=110 > 100)
    with caplog.at_level(logging.WARNING):
        report = validate_record_data(
            dd,
            "VS",
            {
                "HR": 110,
                "DOSE_COHORT": 20,
                "VISIT_NUM": 2,
                "PROTO_VER": 3,
                "DateOfBirth": "1990-05-15",
            },
            collect_errors=True,
        )
    assert report is not None
    assert report.errors == []
    assert len(report.warnings) == 1
    assert "Tachycardia warning" in report.warnings[0].message

    # Hard RangeCheck violations raise ValidationError
    with pytest.raises(ValidationError, match="GT 30"):
        validate_record_data(dd, "VS", {"HR": 30})
    with pytest.raises(ValidationError, match="LT 220"):
        validate_record_data(dd, "VS", {"HR": 220})
    with pytest.raises(ValidationError, match="IN"):
        validate_record_data(dd, "VS", {"DOSE_COHORT": 30})
    with pytest.raises(ValidationError, match="NOTIN"):
        validate_record_data(dd, "VS", {"VISIT_NUM": 13})
    with pytest.raises(ValidationError, match="GE 1"):
        validate_record_data(dd, "VS", {"VISIT_NUM": 0})
    with pytest.raises(ValidationError, match="EQ 3"):
        validate_record_data(dd, "VS", {"PROTO_VER": 4})

    # PHI variable masks violated value in RangeCheck error message
    secret_dob = "1905-06-12"
    with pytest.raises(ValidationError) as exc_info:
        validate_record_data(dd, "VS", {"DateOfBirth": secret_dob})
    assert MASKED_SENTINEL in str(exc_info.value)
    assert secret_dob not in str(exc_info.value)


def test_load_offline_schema_supports_zip_archive_and_is_file_target(tmp_path: Path) -> None:
    """load_offline_schema loads .zip Data Dictionary archives and _is_file_target matches .zip."""
    import zipfile

    from imednet.cli.utils.write_helpers import load_offline_schema
    from imednet.datadict.normalize import _is_file_target

    assert _is_file_target("study_datadict.zip") is True
    assert _is_file_target(Path("exports/archive.zip")) is True

    fixtures_dir = Path(__file__).parent.parent / "fixtures" / "data_dictionary"
    zip_path = tmp_path / "study_dd.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        for csv_name in ("FORMS.csv", "QUESTIONS.csv", "CHOICES.csv", "BUSINESS_LOGIC.csv"):
            zf.write(fixtures_dir / csv_name, arcname=csv_name)

    dd = load_offline_schema(zip_path, study_key="ZIP_STUDY")
    assert isinstance(dd, DataDictionary)
    assert dd.metadata.studyKey == "ZIP_STUDY"
    assert {f.formKey for f in dd.forms} == {"AE", "AEACTEL", "AESDC"}


def test_redcap_record_validation_decimals_slider_date_dmy_descriptive_and_checkbox_indicators() -> (
    None
):
    """validate_record_data validates REDCap number_2dp, slider, date_dmy, descriptive, and var___<code>."""
    from imednet.datadict import load_from_redcap
    from imednet.utils.tabular import MASKED_SENTINEL

    redcap_csv = (
        '"Variable / Field Name","Form Name","Field Type","Field Label",'
        '"Choices, Calculations, OR Slider Labels",'
        '"Text Validation Type OR Show Slider Number","Text Validation Min",'
        '"Text Validation Max","Required Field?"\n'
        '"weight_kg","exam","text","Weight",,"number_2dp",,,"y"\n'
        '"pain_vas","exam","slider","Pain Score","0, No pain | 100, Worst pain","number",,,\n'
        '"visit_dmy","exam","text","Visit Date",,"date_dmy",,,\n'
        '"instructions","exam","descriptive","Read carefully",,,,,"y"\n'
        '"symptoms","exam","checkbox","Symptoms","0, None | 1, Headache | 2, Fever",,,,"y"\n'
        '"DateOfBirth","exam","checkbox","PHI Year Cohort","1980, 1980s | 1990, 1990s",,,\n'
    )
    dd = load_from_redcap(redcap_csv, study_key="REDCAP_VAL")

    # Valid payload: 72.45 on number_2dp, 75 on slider, 25-05-2026 on date_dmy,
    # omitted descriptive item (even though Required Field? was 'y'), and symptoms___1 indicator
    validate_record_data(
        dd,
        "exam",
        {
            "weight_kg": 72.45,
            "pain_vas": 75,
            "visit_dmy": "25-05-2026",
            "symptoms___1": 1,
            "symptoms___0": 0,
        },
    )

    # Boundary slider values (0 and 100) and string/boolean checkbox indicators pass
    validate_record_data(
        dd,
        "exam",
        {
            "weight_kg": 70.0,
            "pain_vas": 0,
            "symptoms___0": "1",
            "symptoms___2": False,
        },
    )
    validate_record_data(
        dd,
        "exam",
        {
            "weight_kg": 70,
            "pain_vas": 100,
            "symptoms___2": True,
        },
    )

    # Slider values outside default soft 0..100 bounds emit non-blocking soft warnings
    for out_of_bounds_slider in (-1, -0.1, 100.5, 150):
        slider_report = validate_record_data(
            dd,
            "exam",
            {"weight_kg": 72.45, "pain_vas": out_of_bounds_slider, "symptoms___1": 1},
            collect_errors=True,
        )
        assert slider_report is not None
        assert slider_report.is_valid
        assert slider_report.errors == []
        assert any(
            w.variable_name == "pain_vas"
            and w.rule_id == "range_check_soft"
            and w.severity == "warning"
            for w in slider_report.warnings
        )

    # Invalid calendar dates are rejected on date_dmy, whereas 25-05-2026 is accepted only via Date DMY
    for bad_dmy in ("31-02-2026", "29-02-2025", "15-13-2026", "not-a-date"):
        with pytest.raises(ValidationError):
            validate_record_data(
                dd,
                "exam",
                {"weight_kg": 72.45, "visit_dmy": bad_dmy, "symptoms___1": 1},
            )

    # Absent var___<code> choice suffixes are rejected
    for bad_ind_key in ("symptoms___99", "symptoms___"):
        with pytest.raises(ValidationError, match="Invalid choice"):
            validate_record_data(
                dd,
                "exam",
                {"weight_kg": 72.45, bad_ind_key: 1, "symptoms___1": 1},
            )

    # Non-binary checkbox indicator values are rejected
    for bad_ind_val in (2, -1, "2", "checked"):
        with pytest.raises(ValidationError, match="Checkbox indicator"):
            validate_record_data(
                dd,
                "exam",
                {"weight_kg": 72.45, "symptoms___1": bad_ind_val},
            )

    # Required checkbox fails when all indicators are unchecked (0 / False) and parent is omitted
    with pytest.raises(ValidationError, match="Required variable 'symptoms'"):
        validate_record_data(
            dd,
            "exam",
            {"weight_kg": 72.45, "symptoms___1": 0, "symptoms___2": False},
        )

    # Unknown parent prefix still fails as unknown variable
    with pytest.raises(ValidationError, match="Unknown variables"):
        validate_record_data(
            dd,
            "exam",
            {"weight_kg": 72.45, "symptoms___1": 1, "nonexistent___1": 1},
        )

    # PHI masking on sensitive Multi Select indicator variable
    phi_dob_suffix = "1985_07_14"
    with pytest.raises(ValidationError) as exc_phi:
        validate_record_data(
            dd,
            "exam",
            {"weight_kg": 72.45, "symptoms___1": 1, f"DateOfBirth___{phi_dob_suffix}": 1},
        )
    assert MASKED_SENTINEL in str(exc_phi.value)
    assert phi_dob_suffix not in str(exc_phi.value)

    phi_report = validate_record_data(
        dd,
        "exam",
        {
            "weight_kg": 72.45,
            "symptoms___1": 1,
            f"DateOfBirth___{phi_dob_suffix}": MASKED_SENTINEL,
        },
        collect_errors=True,
    )
    assert phi_report.errors
    for issue in phi_report.errors:
        assert phi_dob_suffix not in issue.message
        assert issue.variable_name == f"DateOfBirth___{MASKED_SENTINEL}"


def test_schema_cache_populate_forms_disabled_isolation_and_readiness() -> None:
    """BaseSchemaCache.populate tracks zero-var & disabled forms per study and preserves offline required checks."""
    from imednet.models.forms import Form as SdkForm
    from imednet.models.variables import Variable as SdkVariable
    from imednet.utils.tabular import MASKED_SENTINEL
    from imednet.validation.cache import (
        SchemaCache,
        calculate_readiness_score,
        validate_record_data,
        validate_record_entry,
    )

    cache = SchemaCache()
    cache.populate(
        [
            SdkVariable.model_validate(
                {
                    "studyKey": "STUDY_A",
                    "formId": 11,
                    "formKey": "F_REQ",
                    "variableName": "V_MANDATORY",
                    "variableType": "Integer",
                    "required": "Yes",
                }
            ),
            SdkVariable.model_validate(
                {
                    "studyKey": "STUDY_A",
                    "formId": 11,
                    "formKey": "F_REQ",
                    "variableName": "V_AUTOQ",
                    "variableType": "Text",
                    "required": "Auto Query",
                }
            ),
            SdkVariable.model_validate(
                {
                    "studyKey": "STUDY_A",
                    "formId": 12,
                    "formKey": "F_DISABLED",
                    "variableName": "V_OLD_INT",
                    "variableType": "Integer",
                    "deleted": True,
                }
            ),
        ],
        forms=[
            SdkForm.model_validate(
                {
                    "studyKey": "STUDY_A",
                    "formId": 10,
                    "formKey": "F_ZERO",
                    "formName": "Zero Var Consent",
                    "disabled": False,
                }
            ),
            SdkForm.model_validate(
                {
                    "studyKey": "STUDY_A",
                    "formId": 12,
                    "formKey": "F_DISABLED",
                    "formName": "Retired Form",
                    "disabled": True,
                }
            ),
            SdkForm.model_validate(
                {
                    "studyKey": "STUDY_B",
                    "formId": 12,
                    "formKey": "F_DISABLED",
                    "formName": "Active In Study B",
                    "disabled": False,
                }
            ),
        ],
    )

    # Active zero-variable form passes and scores 100.0
    validate_record_data(cache, "F_ZERO", {}, study_key="STUDY_A")
    assert calculate_readiness_score(cache, "F_ZERO", {}, study_key="STUDY_A") == (100.0, [])

    # Offline populate() still enforces explicit Yes and Auto Query required policies
    offline_req = validate_record_data(cache, "F_REQ", {}, study_key="STUDY_A", collect_errors=True)
    assert offline_req is not None
    assert [e.rule_id for e in offline_req.errors] == ["required"]
    assert [w.rule_id for w in offline_req.warnings] == ["required_auto_query"]

    # Study-partitioned disabled form rejects new writes in STUDY_A, passes in STUDY_B, and errors on ambiguous lookup
    dis_report = validate_record_entry(
        cache, {"formId": 12, "data": {}}, study_key="STUDY_A", collect_errors=True
    )
    assert [e.rule_id for e in dis_report.errors] == ["disabled_form"]
    assert dis_report.errors[0].form_key == "F_DISABLED"

    validate_record_entry(cache, {"formId": 12, "data": {}}, study_key="STUDY_B")

    with pytest.raises(ValidationError, match="Ambiguous form"):
        validate_record_data(cache, "F_DISABLED", {})

    # Existing-record update on STUDY_A disabled form bypasses disabled_form but enforces masked_phi & retired types
    validate_record_entry(
        cache, {"recordId": 55, "formId": 12, "data": {"V_OLD_INT": 99}}, study_key="STUDY_A"
    )
    masked_upd = validate_record_entry(
        cache,
        {"recordId": 55, "formId": 12, "data": {"V_OLD_INT": MASKED_SENTINEL}},
        study_key="STUDY_A",
        collect_errors=True,
    )
    assert [e.rule_id for e in masked_upd.errors] == ["masked_phi"]
    bad_type_upd = validate_record_entry(
        cache,
        {"recordId": 55, "formId": 12, "data": {"V_OLD_INT": "not-an-int"}},
        study_key="STUDY_A",
        collect_errors=True,
    )
    assert [e.rule_id for e in bad_type_upd.errors] == ["type"]

    # Historical readiness score on disabled form remains 100.0 for valid historical data
    assert calculate_readiness_score(
        cache, "F_DISABLED", {"V_OLD_INT": 99}, study_key="STUDY_A"
    ) == (100.0, [])


def test_checkbox_indicator_readiness_formless_entry_validation_and_temporal_bounds() -> None:
    """calculate_readiness_score and formless validate_record_entry resolve var___<code> indicators and enforce temporal Hard/Soft bounds."""
    from imednet.datadict.logic import parse_logic_xml
    from imednet.datadict.models import BusinessLogicRule, Choice, DataDictionary, Form, Variable
    from imednet.utils.tabular import MASKED_SENTINEL
    from imednet.validation.cache import (
        calculate_readiness_score,
        validate_record_data,
        validate_record_entry,
    )

    rule_xml = """
    <rule>
        <conditions>
            <condition>
                <variable>symptoms</variable>
                <operator>==</operator>
                <value>1</value>
            </condition>
            <condition>
                <variable>fever_note</variable>
                <operator>==</operator>
                <value></value>
            </condition>
        </conditions>
        <actions>
            <action>
                <type>query</type>
                <message>Fever note required when Fever is checked</message>
            </action>
        </actions>
    </rule>
    """

    dd = DataDictionary(
        forms=[
            Form(
                formKey="TRIAGE",
                formId="101",
                variables=[
                    Variable(
                        variableName="symptoms",
                        variableType="Checkbox",
                        required="Yes",
                        choices=[
                            Choice(choiceValue="1", choiceText="Fever"),
                            Choice(choiceValue="2", choiceText="Cough"),
                        ],
                    ),
                    Variable(
                        variableName="fever_note",
                        variableType="Text",
                        required="No",
                    ),
                    Variable(
                        variableName="visit_dmy",
                        variableType="Date DMY",
                        required="Yes",
                        extraAttributes={
                            "rangeChecks": [
                                {
                                    "comparator": "GE",
                                    "softHard": "Hard",
                                    "checkValue": "01-03-2026",
                                },
                                {
                                    "comparator": "LE",
                                    "softHard": "Soft",
                                    "checkValue": "31-03-2026",
                                },
                            ],
                        },
                    ),
                    Variable(
                        variableName="DateOfBirth",
                        variableType="Checkbox",
                        choices=[Choice(choiceValue="1985", choiceText="1985")],
                    ),
                ],
                businessLogic=[
                    BusinessLogicRule(
                        id="R_FEVER_NOTE",
                        name="Fever Note Query",
                        form="TRIAGE",
                        logic=parse_logic_xml(rule_xml),
                    )
                ],
            )
        ]
    )

    # 1. calculate_readiness_score resolves var___<code> indicators for required Checkbox completeness
    score_ok, issues_ok = calculate_readiness_score(
        dd,
        "TRIAGE",
        {"symptoms___1": 1, "symptoms___2": 0, "fever_note": "38.9C", "visit_dmy": "15-03-2026"},
    )
    assert score_ok == 100.0
    assert issues_ok == []

    score_unchecked, missing_unchecked = calculate_readiness_score(
        dd,
        "TRIAGE",
        {"symptoms___1": 0, "symptoms___2": "0", "visit_dmy": "15-03-2026"},
    )
    assert score_unchecked < 100.0
    assert any("symptoms" in msg for msg in missing_unchecked)

    # 2. Hard vs Soft temporal bounds (hardMin -> error, softMax -> warning)
    hard_min_report = validate_record_data(
        dd,
        "TRIAGE",
        {"symptoms___2": 1, "visit_dmy": "15-02-2026"},
        collect_errors=True,
    )
    assert any(
        e.variable_name == "visit_dmy" and e.severity == "error" for e in hard_min_report.errors
    )

    soft_max_report = validate_record_data(
        dd,
        "TRIAGE",
        {"symptoms___2": 1, "visit_dmy": "15-04-2026"},
        collect_errors=True,
    )
    assert soft_max_report.errors == []
    assert any(
        w.variable_name == "visit_dmy" and w.severity == "warning" for w in soft_max_report.warnings
    )

    mixed_dd = DataDictionary(
        forms=[
            Form(
                formKey="MIXED",
                variables=[
                    Variable(
                        variableName="enroll_dt",
                        variableType="Date",
                        extraAttributes={
                            "hardMax": "2026-12-31",
                            "rangeChecks": [
                                {
                                    "comparator": "GE",
                                    "softHard": "Soft",
                                    "checkValue": "2026-01-01",
                                }
                            ],
                        },
                    )
                ],
            )
        ]
    )
    mixed_soft_report = validate_record_data(
        mixed_dd, "MIXED", {"enroll_dt": "2025-12-15"}, collect_errors=True
    )
    assert mixed_soft_report.errors == []
    assert any(w.variable_name == "enroll_dt" for w in mixed_soft_report.warnings)
    mixed_hard_report = validate_record_data(
        mixed_dd, "MIXED", {"enroll_dt": "2027-01-15"}, collect_errors=True
    )
    assert any(e.variable_name == "enroll_dt" for e in mixed_hard_report.errors)

    # 3. Rule evaluation synthesis for Checkbox indicators in calculate_readiness_score & validate_record_data
    _, rule_reasons = calculate_readiness_score(
        dd,
        "TRIAGE",
        {"symptoms___1": 1, "fever_note": "", "visit_dmy": "15-03-2026"},
    )
    assert any("Fever note required" in r for r in rule_reasons)

    # 4. Formless validate_record_entry (existing-record update with recordId) resolves var___<code> choice suffixes, types, and masked PHI
    formless_valid = validate_record_entry(
        dd,
        {
            "recordId": 55,
            "data": {"symptoms___1": 1, "fever_note": "Present", "visit_dmy": "15-03-2026"},
        },
        collect_errors=True,
    )
    assert formless_valid.errors == []

    formless_bad = validate_record_entry(
        dd,
        {
            "recordId": 55,
            "data": {
                "symptoms___1": 2,
                "symptoms___99": 1,
                "DateOfBirth___1985": MASKED_SENTINEL,
            },
        },
        collect_errors=True,
    )
    assert any(e.rule_id == "invalid_type" for e in formless_bad.errors)
    assert any(e.rule_id == "choice" for e in formless_bad.errors)
    assert any(
        e.rule_id == "masked_phi" and "1985" not in (e.variable_name or "")
        for e in formless_bad.errors
    )


def test_unified_soft_and_hard_bounds_across_loaders_odm_roundtrip_and_readiness() -> None:
    """CSV, REDCap, JSON, and CDISC ODM share identical soft/hard bound semantics and readiness scoring."""
    import io
    import json

    from imednet.datadict import (
        load_from_cdisc_odm,
        load_from_csv_files,
        load_from_redcap,
        to_odm_xml,
    )

    # 1. CSV loader with soft numeric + DMY temporal bounds, per-bound overrides, and dual hard/soft bounds
    forms_csv = "Form Key,Form Name\nVS,Vitals\n"
    questions_csv = (
        "Form Key,Variable Name,Label,Variable Type,softMin,softMax,hardMin,hardMax,"
        "minValue,maxValue,minBoundSeverity,maxBoundSeverity\n"
        "VS,HR,Heart Rate,Integer,40,,20,,,,,,\n"
        "VS,TEMP,Temperature,Float,,,,,35.0,42.0,Soft,Hard\n"
        "VS,VISIT_DMY,Visit Date,Date DMY,01-03-2026,31-03-2026,,,,,,\n"
    )
    choices_csv = "Form Key,Variable Name,Choice Value,Choice Text,Position\n"
    logic_csv = "ID,Name,Type,Status,Form,Sequence,Logic\n"
    dd_csv = load_from_csv_files(
        forms_file=io.StringIO(forms_csv),
        questions_file=io.StringIO(questions_csv),
        choices_file=io.StringIO(choices_csv),
        business_logic_file=io.StringIO(logic_csv),
    )

    # 2. JSON loader with equivalent soft/hard bounds
    dd_json = DataDictionary.model_validate_json(json.dumps(dd_csv.model_dump(mode="json")))

    # 3. CDISC ODM round-trip via to_odm_xml -> load_from_cdisc_odm
    odm_xml = to_odm_xml(dd_csv)
    dd_odm = load_from_cdisc_odm(odm_xml)

    # All three (CSV, JSON, ODM round-trip) must produce identical results on every scenario
    for label, schema_dd in (("csv", dd_csv), ("json", dd_json), ("odm", dd_odm)):
        # a) Dual hardMin=20 & softMin=40: value 30 warns and passes with 100.0 readiness
        soft_hr = validate_record_data(schema_dd, "VS", {"HR": 30}, collect_errors=True)
        assert soft_hr is not None, label
        assert soft_hr.is_valid is True, label
        assert soft_hr.errors == [], label
        assert len(soft_hr.warnings) == 1, label
        assert soft_hr.warnings[0].rule_id == "range_check_soft", label
        score_soft_hr, reasons_soft_hr = calculate_readiness_score(schema_dd, "VS", {"HR": 30})
        assert score_soft_hr == 100.0, label
        assert any("Soft RangeCheck warning" in r for r in reasons_soft_hr), label

        # b) Dual hardMin=20 & softMin=40: value 10 fails with blocking error & reduced readiness
        hard_hr = validate_record_data(schema_dd, "VS", {"HR": 10}, collect_errors=True)
        assert hard_hr is not None, label
        assert hard_hr.is_valid is False, label
        assert any(e.variable_name == "HR" and e.severity == "error" for e in hard_hr.errors), label
        score_hard_hr, _ = calculate_readiness_score(schema_dd, "VS", {"HR": 10})
        assert score_hard_hr < 100.0, label

        # c) Per-bound severity override: minBoundSeverity="Soft", maxBoundSeverity="Hard"
        soft_temp = validate_record_data(schema_dd, "VS", {"TEMP": 34.0}, collect_errors=True)
        assert soft_temp is not None and soft_temp.is_valid is True, label
        assert soft_temp.errors == [], label
        assert len(soft_temp.warnings) == 1 and soft_temp.warnings[0].rule_id == "range_check_soft"
        score_soft_temp, _ = calculate_readiness_score(schema_dd, "VS", {"TEMP": 34.0})
        assert score_soft_temp == 100.0, label

        hard_temp = validate_record_data(schema_dd, "VS", {"TEMP": 43.0}, collect_errors=True)
        assert hard_temp is not None and hard_temp.is_valid is False, label
        assert any(e.variable_name == "TEMP" for e in hard_temp.errors), label
        score_hard_temp, _ = calculate_readiness_score(schema_dd, "VS", {"TEMP": 43.0})
        assert score_hard_temp < 100.0, label

        # d) Soft DMY temporal bounds warn without blocking or penalizing readiness
        soft_dmy = validate_record_data(
            schema_dd, "VS", {"VISIT_DMY": "15-04-2026"}, collect_errors=True
        )
        assert soft_dmy is not None and soft_dmy.is_valid is True, label
        assert soft_dmy.errors == [], label
        assert len(soft_dmy.warnings) == 1 and soft_dmy.warnings[0].rule_id == "range_check_soft"
        score_soft_dmy, _ = calculate_readiness_score(schema_dd, "VS", {"VISIT_DMY": "15-04-2026"})
        assert score_soft_dmy == 100.0, label

    # 4. REDCap loader + ODM round-trip parity for soft numeric and DMY temporal bounds
    redcap_csv = (
        "Variable / Field Name,Form Name,Field Type,Field Label,"
        '"Choices, Calculations, or Slider Labels",Text Validation Type OR Show Slider Number,'
        "Text Validation Min,Text Validation Max,Required Field?\n"
        "pulse,vs,text,Pulse,,integer,40,180,\n"
        "visit_dmy,vs,text,Visit Date,,date_dmy,01-03-2026,31-03-2026,\n"
    )
    dd_redcap = load_from_redcap(redcap_csv, study_key="STUDY")
    dd_redcap_odm = load_from_cdisc_odm(to_odm_xml(dd_redcap))

    for label, schema_dd in (("redcap", dd_redcap), ("redcap_odm", dd_redcap_odm)):
        rep = validate_record_data(
            schema_dd,
            "vs",
            {"pulse": 25, "visit_dmy": "15-04-2026"},
            collect_errors=True,
        )
        assert rep is not None, label
        assert rep.is_valid is True, label
        assert rep.errors == [], label
        assert len(rep.warnings) == 2, label
        assert all(w.rule_id == "range_check_soft" for w in rep.warnings), label
        score, _ = calculate_readiness_score(
            schema_dd, "vs", {"pulse": 25, "visit_dmy": "15-04-2026"}
        )
        assert score == 100.0, label

    # 5. Combining explicit hardMax with an ODM rangeChecks entry evaluates both without duplicates
    combined_dd = DataDictionary(
        forms=[
            DDForm(
                formKey="LB",
                variables=[
                    DDVariable(
                        variableName="GLUC",
                        variableType="Float",
                        extraAttributes={
                            "hardMax": "200",
                            "rangeChecks": [
                                {"comparator": "GE", "softHard": "Soft", "checkValue": "70"},
                                {"comparator": "LE", "softHard": "Hard", "checkValue": "200"},
                            ],
                        },
                    )
                ],
            )
        ]
    )
    low_rep = validate_record_data(combined_dd, "LB", {"GLUC": 50}, collect_errors=True)
    assert low_rep is not None and low_rep.is_valid is True
    assert low_rep.errors == []
    assert len(low_rep.warnings) == 1

    high_rep = validate_record_data(combined_dd, "LB", {"GLUC": 250}, collect_errors=True)
    assert high_rep is not None and high_rep.is_valid is False
    assert len(high_rep.errors) == 1
    assert high_rep.warnings == []


def test_formless_updates_schema_cache_and_masked_phi_parity() -> None:
    """Formless updates enforce type, unknown-variable, and masked_phi checks across SchemaCache, DataDictionary, and RecordCreateOperation."""
    from imednet.core.endpoint.operations.record_create import RecordCreateOperation
    from imednet.utils.tabular import MASKED_SENTINEL

    cache = SchemaCache()
    cache.populate(
        [
            ApiVariable(
                studyKey="STUDY",
                variable_name="AGE",
                variable_type="Integer",
                form_id=10,
                form_key="F_DM",
            ),
            ApiVariable(
                studyKey="STUDY",
                variable_name="PATIENT_NAME",
                variable_type="Text",
                form_id=10,
                form_key="F_DM",
            ),
        ],
        study_key="STUDY",
    )
    dd = _sample_data_dictionary()
    empty_cache = SchemaCache()

    # 1. SchemaCache fail-fast & collect_errors parity on invalid type and unknown variable
    bad_type = {"recordId": 100, "data": {"AGE": "not-an-int"}}
    unknown_var = {"recordId": 100, "data": {"NO_SUCH_VAR": 1}}

    with pytest.raises(ValidationError, match="integer"):
        validate_record_entry(cache, bad_type, study_key="STUDY", collect_errors=False)
    bad_type_report = validate_record_entry(cache, bad_type, study_key="STUDY", collect_errors=True)
    assert not bad_type_report.is_valid
    assert [e.rule_id for e in bad_type_report.errors] == ["invalid_type"]

    with pytest.raises(ValidationError, match="Unknown variable NO_SUCH_VAR"):
        validate_record_entry(cache, unknown_var, study_key="STUDY", collect_errors=False)
    unknown_report = validate_record_entry(
        cache, unknown_var, study_key="STUDY", collect_errors=True
    )
    assert not unknown_report.is_valid
    assert [e.rule_id for e in unknown_report.errors] == ["unknown_variable"]

    # 2. RecordCreateOperation rejects invalid formless updates against SchemaCache
    for invalid_payload in (
        bad_type,
        unknown_var,
        {"recordId": 100, "data": {"PATIENT_NAME": MASKED_SENTINEL}},
    ):
        with pytest.raises(ValidationError):
            RecordCreateOperation(
                path="/api/v1/edc/studies/STUDY/records",
                records_data=[invalid_payload],
                schema=cache,
                study_key="STUDY",
            )

    # 3. Masked PHI sentinel on regular variables in formless updates across DataDictionary, SchemaCache, and empty SchemaCache
    dd_masked = {"recordId": 101, "data": {"SUBJID": MASKED_SENTINEL}}
    cache_masked = {"recordId": 101, "data": {"PATIENT_NAME": MASKED_SENTINEL}}
    empty_cache_masked = {"recordId": 101, "data": {"PATIENT_NAME": MASKED_SENTINEL}}
    empty_cache_sensitive_ind = {"recordId": 101, "data": {"DateOfBirth___1985": MASKED_SENTINEL}}

    for schema_obj, payload, study_arg, expected_var in (
        (dd, dd_masked, None, "SUBJID"),
        (cache, cache_masked, "STUDY", "PATIENT_NAME"),
        (empty_cache, empty_cache_masked, "STUDY", "PATIENT_NAME"),
        (empty_cache, empty_cache_sensitive_ind, "STUDY", f"DateOfBirth___{MASKED_SENTINEL}"),
    ):
        with pytest.raises(ValidationError, match="masked PHI sentinel"):
            validate_record_entry(schema_obj, payload, study_key=study_arg, collect_errors=False)
        rep = validate_record_entry(schema_obj, payload, study_key=study_arg, collect_errors=True)
        assert not rep.is_valid
        assert [e.rule_id for e in rep.errors] == ["masked_phi"]
        assert rep.errors[0].variable_name == expected_var
        if expected_var.startswith("DateOfBirth___"):
            assert "1985" not in (rep.errors[0].message or "")


def test_evaluate_readiness_structured_hard_errors_warnings_and_spi_exports() -> None:
    """Verify evaluate_readiness separates hard errors from warnings and exports cleanly."""
    import imednet.spi.validation as spi_validation
    import imednet.validation as pub_validation
    from imednet.validation import ReadinessEvaluation, evaluate_readiness

    assert pub_validation.ReadinessEvaluation is ReadinessEvaluation
    assert pub_validation.evaluate_readiness is evaluate_readiness
    assert spi_validation.ReadinessEvaluation is ReadinessEvaluation
    assert spi_validation.evaluate_readiness is evaluate_readiness
    assert spi_validation.calculate_readiness_score is calculate_readiness_score

    dd = DataDictionary(
        forms=[
            DDForm(
                formKey="F_RULES",
                formName="Rules Form",
                variables=[
                    DDVariable(
                        variableName="AGE",
                        variableType="Integer",
                        required="Yes",
                        extraAttributes={
                            "rangeChecks": [
                                {"comparator": "GE", "checkValues": ["18"], "softHard": "Soft"}
                            ]
                        },
                    ),
                    DDVariable(
                        variableName="NOTE",
                        variableType="Text",
                        required="Auto Query",
                    ),
                    DDVariable(
                        variableName="SEX",
                        variableType="Radio",
                        required="Yes",
                        choices=[
                            Choice(choiceText="Male", choiceValue="M"),
                            Choice(choiceText="Female", choiceValue="F"),
                        ],
                    ),
                    DDVariable(
                        variableName="PREG",
                        variableType="Radio",
                        required="No",
                        choices=[
                            Choice(choiceText="Yes", choiceValue="Yes"),
                            Choice(choiceText="No", choiceValue="No"),
                        ],
                    ),
                ],
                businessLogic=[
                    BusinessLogicRule(
                        id="BL_HARD",
                        name="Male Pregnancy Rule",
                        type="Form",
                        status="Active",
                        form="F_RULES",
                        logic=parse_logic_xml(
                            "<rule><conditions>"
                            "<condition><variable>SEX</variable><operator>==</operator><value>M</value><true/></condition>"
                            "<condition><variable>PREG</variable><operator>==</operator><value>Yes</value><true/></condition>"
                            "</conditions>"
                            "<actions><action><type>error</type><message>Male subject cannot be pregnant</message></action></actions>"
                            "</rule>"
                        ),
                    ),
                    BusinessLogicRule(
                        id="BL_QUERY",
                        name="Age Query",
                        type="Query",
                        status="Active",
                        form="F_RULES",
                        logic=parse_logic_xml(
                            "<rule><conditions>"
                            "<condition><variable>AGE</variable><operator>&lt;</operator><value>21</value><true/></condition>"
                            "</conditions>"
                            "<actions><action><type>query</type><message>Confirm young participant age</message></action></actions>"
                            "</rule>"
                        ),
                    ),
                ],
            )
        ],
    )

    # Warning-only record (Soft RangeCheck + Auto Query missing + query rule) scores 100.0 with empty hard_errors
    warn_eval = evaluate_readiness(dd, "F_RULES", {"AGE": 16, "SEX": "F", "PREG": "No"})
    assert isinstance(warn_eval, ReadinessEvaluation)
    assert warn_eval.score == pytest.approx(100.0)
    assert warn_eval.hard_errors == []
    assert any("Auto Query warning" in w for w in warn_eval.warnings)
    assert any("Soft RangeCheck warning" in w for w in warn_eval.warnings)
    assert any("Rule Age Query warning" in w for w in warn_eval.warnings)
    assert calculate_readiness_score(dd, "F_RULES", {"AGE": 16, "SEX": "F", "PREG": "No"}) == (
        warn_eval.score,
        warn_eval.reasons,
    )

    # Hard BusinessLogicRule failure penalizes score below 100.0 and populates hard_errors
    hard_rule_eval = evaluate_readiness(
        dd, "F_RULES", {"AGE": 30, "NOTE": "ok", "SEX": "M", "PREG": "Yes"}
    )
    assert hard_rule_eval.score == pytest.approx((4 / 5) * 100.0)
    assert hard_rule_eval.score < 100.0
    assert any("Male Pregnancy Rule" in e for e in hard_rule_eval.hard_errors)
    assert hard_rule_eval.warnings == []

    # Unknown variable penalizes score below 100.0 and populates hard_errors
    unknown_eval = evaluate_readiness(
        dd, "F_RULES", {"AGE": 30, "NOTE": "ok", "SEX": "F", "PREG": "No", "EXTRA_COL": "x"}
    )
    assert unknown_eval.score == pytest.approx((4 / 5) * 100.0)
    assert unknown_eval.score < 100.0
    assert any("Unknown variables: EXTRA_COL" in e for e in unknown_eval.hard_errors)


def test_redcap_checkbox_indicator_parity_between_validate_and_evaluate_readiness() -> None:
    """Both validate_record_data and evaluate_readiness synthesize parent Checkbox values for hard rules."""
    from imednet.validation import evaluate_readiness

    dd = DataDictionary(
        forms=[
            DDForm(
                formKey="F_CB",
                formName="Checkbox Form",
                variables=[
                    DDVariable(
                        variableName="SYMPTOMS",
                        variableType="Checkbox",
                        required="Yes",
                        choices=[
                            Choice(choiceText="Fever", choiceValue="1"),
                            Choice(choiceText="None", choiceValue="2"),
                        ],
                    ),
                    DDVariable(
                        variableName="NOTE",
                        variableType="Text",
                        required="No",
                    ),
                ],
                businessLogic=[
                    BusinessLogicRule(
                        id="BL_CB",
                        name="Mutually Exclusive Symptoms",
                        type="Form",
                        status="Active",
                        form="F_CB",
                        logic=parse_logic_xml(
                            "<rule><conditions>"
                            "<condition><variable>SYMPTOMS</variable><operator>==</operator><value>1`2</value><true/></condition>"
                            "</conditions>"
                            "<actions><action><type>error</type><message>Cannot select both Fever and None</message></action></actions>"
                            "</rule>"
                        ),
                    )
                ],
            )
        ],
    )

    payload = {"SYMPTOMS___1": 1, "SYMPTOMS___2": 1, "NOTE": "checked both"}

    # validate_record_data (fail-fast & collect_errors) catches the hard rule via synthesized parent value
    with pytest.raises(ValidationError, match="Cannot select both Fever and None"):
        validate_record_data(dd, "F_CB", payload)
    report = validate_record_data(dd, "F_CB", payload, collect_errors=True)
    assert report is not None
    assert not report.is_valid
    assert any("Mutually Exclusive Symptoms" in e.message for e in report.errors)

    # evaluate_readiness catches the identical hard rule and scores below 100.0
    evaluation = evaluate_readiness(dd, "F_CB", payload)
    assert evaluation.score < 100.0
    assert evaluation.score == pytest.approx((2 / 3) * 100.0)
    assert any("Mutually Exclusive Symptoms" in e for e in evaluation.hard_errors)
