"""Unit tests for SyntheticRecordGenerator."""

from datetime import date
from unittest.mock import MagicMock

import pytest

from imednet_workflows.uat.generator import SyntheticRecordGenerator
from imednet_workflows.uat.inspector import StudySnapshot
from imednet_workflows.uat.models import (
    RecordTestType,
    UATFormSpec,
    UATSpecification,
    UATSubjectSpec,
    UATVariableSpec,
    VariableTestStrategy,
)


@pytest.fixture
def mock_snapshot():
    """Fixture for StudySnapshot mock."""
    snapshot = MagicMock(spec=StudySnapshot)
    snapshot.active_sites.return_value = [MagicMock(site_name="Test Site")]
    return snapshot


@pytest.fixture
def basic_spec():
    """Fixture for basic UATSpecification."""
    return UATSpecification(
        study_key="STUDY01",
        study_name="Test Study",
        subject_specs=[
            UATSubjectSpec(site_name="Test Site", subject_count=2, subject_key_prefix="SUBJ-")
        ],
        form_specs=[
            UATFormSpec(
                form_key="F_REG",
                form_name="Registration",
                form_type="Enrollment",
                test_type=RecordTestType.REGISTER_SUBJECT,
                subject_count=1,
                variables=[
                    UATVariableSpec(
                        variable_name="SUBJID",
                        variable_key="V1",
                        variable_type="Text",
                        form_key="F_REG",
                        strategy=VariableTestStrategy.SYNTHETIC,
                        max_length=5,
                    )
                ],
            )
        ],
    )


def test_generate_registration(basic_spec, mock_snapshot):
    """Test subject registration generation."""
    generator = SyntheticRecordGenerator(seed=42)
    results = generator.generate(basic_spec, mock_snapshot)

    assert len(results) == 1
    res = results[0]
    assert res.form_key == "F_REG"
    assert len(res.payloads) == 1
    assert res.payloads[0]["formKey"] == "F_REG"
    assert res.payloads[0]["siteName"] == "Test Site"
    assert res.payloads[0]["keywords"] == [{"keywordName": "UAT", "keywordKey": "UAT"}]
    assert "SUBJID" in res.payloads[0]["data"]
    assert len(res.payloads[0]["data"]["SUBJID"]) == 5


def test_fixed_strategy(mock_snapshot):
    """Test FIXED strategy generation."""
    spec = UATSpecification(
        study_key="S1",
        study_name="S1",
        form_specs=[
            UATFormSpec(
                form_key="F1",
                form_name="F1",
                form_type="Standard",
                test_type=RecordTestType.CREATE_NEW_RECORD,
                subject_count=1,
                variables=[
                    UATVariableSpec(
                        variable_name="VAR1",
                        variable_key="V1",
                        variable_type="Text",
                        form_key="F1",
                        strategy=VariableTestStrategy.FIXED,
                        fixed_value="FIXED_VAL",
                    )
                ],
            )
        ],
    )
    generator = SyntheticRecordGenerator()
    results = generator.generate(spec, mock_snapshot)
    assert results[0].payloads[0]["data"]["VAR1"] == "FIXED_VAL"


def test_skip_strategy(mock_snapshot):
    """Test SKIP strategy generation."""
    spec = UATSpecification(
        study_key="S1",
        study_name="S1",
        form_specs=[
            UATFormSpec(
                form_key="F1",
                form_name="F1",
                form_type="Standard",
                test_type=RecordTestType.CREATE_NEW_RECORD,
                subject_count=1,
                variables=[
                    UATVariableSpec(
                        variable_name="VAR1",
                        variable_key="V1",
                        variable_type="Text",
                        form_key="F1",
                        strategy=VariableTestStrategy.SKIP,
                    )
                ],
            )
        ],
    )
    generator = SyntheticRecordGenerator()
    results = generator.generate(spec, mock_snapshot)
    assert "VAR1" not in results[0].payloads[0]["data"]


def test_boundary_strategy(mock_snapshot):
    """Test BOUNDARY strategy generation."""
    spec = UATSpecification(
        study_key="S1",
        study_name="S1",
        form_specs=[
            UATFormSpec(
                form_key="F1",
                form_name="F1",
                form_type="Standard",
                test_type=RecordTestType.CREATE_NEW_RECORD,
                subject_count=1,  # Boundary generates 2 payloads regardless
                variables=[
                    UATVariableSpec(
                        variable_name="NUM",
                        variable_key="V1",
                        variable_type="Number",
                        form_key="F1",
                        strategy=VariableTestStrategy.BOUNDARY,
                        min_value=10,
                        max_value=20,
                    ),
                    UATVariableSpec(
                        variable_name="FLT",
                        variable_key="V2",
                        variable_type="Float",
                        form_key="F1",
                        strategy=VariableTestStrategy.BOUNDARY,
                        min_value=1.5,
                        max_value=9.5,
                    ),
                ],
            )
        ],
    )
    generator = SyntheticRecordGenerator()
    results = generator.generate(spec, mock_snapshot)
    assert len(results[0].payloads) == 2
    assert results[0].payloads[0]["data"]["NUM"] == 10
    assert isinstance(results[0].payloads[0]["data"]["NUM"], int)
    assert results[0].payloads[1]["data"]["NUM"] == 20
    assert isinstance(results[0].payloads[1]["data"]["NUM"], int)
    assert results[0].payloads[0]["data"]["FLT"] == pytest.approx(1.5)
    assert isinstance(results[0].payloads[0]["data"]["FLT"], float)
    assert results[0].payloads[1]["data"]["FLT"] == pytest.approx(9.5)
    assert isinstance(results[0].payloads[1]["data"]["FLT"], float)


def test_coded_all_strategy(mock_snapshot):
    """Test CODED_ALL strategy generation."""
    spec = UATSpecification(
        study_key="S1",
        study_name="S1",
        form_specs=[
            UATFormSpec(
                form_key="F1",
                form_name="F1",
                form_type="Standard",
                test_type=RecordTestType.CREATE_NEW_RECORD,
                subject_count=1,
                variables=[
                    UATVariableSpec(
                        variable_name="CODED",
                        variable_key="V1",
                        variable_type="Coded",
                        form_key="F1",
                        strategy=VariableTestStrategy.CODED_ALL,
                        coded_values=["A", "B", "C"],
                    )
                ],
            )
        ],
    )
    generator = SyntheticRecordGenerator()
    results = generator.generate(spec, mock_snapshot)
    assert len(results[0].payloads) == 3
    assert results[0].payloads[0]["data"]["CODED"] == "A"
    assert results[0].payloads[1]["data"]["CODED"] == "B"
    assert results[0].payloads[2]["data"]["CODED"] == "C"


def test_coded_all_warning(mock_snapshot):
    """Test CODED_ALL warning path."""
    spec = UATSpecification(
        study_key="S1",
        study_name="S1",
        form_specs=[
            UATFormSpec(
                form_key="F1",
                form_name="F1",
                form_type="Standard",
                test_type=RecordTestType.CREATE_NEW_RECORD,
                subject_count=1,
                variables=[
                    UATVariableSpec(
                        variable_name="C1",
                        variable_key="V1",
                        variable_type="Coded",
                        form_key="F1",
                        strategy=VariableTestStrategy.CODED_ALL,
                        coded_values=["A", "B"],
                    ),
                    UATVariableSpec(
                        variable_name="C2",
                        variable_key="V2",
                        variable_type="Coded",
                        form_key="F1",
                        strategy=VariableTestStrategy.CODED_ALL,
                        coded_values=["X", "Y"],
                    ),
                ],
            )
        ],
    )
    generator = SyntheticRecordGenerator()
    results = generator.generate(spec, mock_snapshot)
    assert len(results[0].warnings) > 0
    assert len(results[0].payloads) == 1  # Fallback to 1 subject


def test_seed_reproducibility(basic_spec, mock_snapshot):
    """Test reproducibility with random seed."""
    gen1 = SyntheticRecordGenerator(seed=123)
    res1 = gen1.generate(basic_spec, mock_snapshot)

    gen2 = SyntheticRecordGenerator(seed=123)
    res2 = gen2.generate(basic_spec, mock_snapshot)

    assert res1[0].payloads[0]["data"] == res2[0].payloads[0]["data"]


def test_various_types(mock_snapshot):
    """Test generation across various variable types."""
    spec = UATSpecification(
        study_key="S1",
        study_name="S1",
        global_date_value=date(2023, 1, 1),
        form_specs=[
            UATFormSpec(
                form_key="F1",
                form_name="F1",
                form_type="Standard",
                test_type=RecordTestType.CREATE_NEW_RECORD,
                subject_count=1,
                variables=[
                    UATVariableSpec(
                        variable_name="N", variable_key="V1", variable_type="Number", form_key="F1"
                    ),
                    UATVariableSpec(
                        variable_name="F", variable_key="V2", variable_type="Float", form_key="F1"
                    ),
                    UATVariableSpec(
                        variable_name="D", variable_key="V3", variable_type="Date", form_key="F1"
                    ),
                    UATVariableSpec(
                        variable_name="DT",
                        variable_key="V4",
                        variable_type="DateTime",
                        form_key="F1",
                    ),
                    UATVariableSpec(
                        variable_name="B", variable_key="V5", variable_type="Boolean", form_key="F1"
                    ),
                    UATVariableSpec(
                        variable_name="CB",
                        variable_key="V6",
                        variable_type="Checkbox",
                        form_key="F1",
                        coded_values=["X", "Y"],
                    ),
                    UATVariableSpec(
                        variable_name="TA",
                        variable_key="V7",
                        variable_type="TextArea",
                        form_key="F1",
                    ),
                ],
            )
        ],
    )
    generator = SyntheticRecordGenerator(seed=42)
    results = generator.generate(spec, mock_snapshot)
    data = results[0].payloads[0]["data"]

    assert isinstance(data["N"], int) and not isinstance(data["N"], bool)
    assert isinstance(data["F"], float)
    assert data["D"] == "2023-01-01"
    assert "T" in data["DT"]
    assert isinstance(data["B"], bool)
    assert any(c in data["CB"] for c in ("X", "Y"))
    assert len(data["TA"]) > 0


def test_subject_pool_logic(mock_snapshot):
    """Test subject pooling and wrap-around logic."""
    spec = UATSpecification(
        study_key="S1",
        study_name="S1",
        subject_specs=[UATSubjectSpec(site_name="S1", subject_count=3, subject_key_prefix="TEST-")],
        form_specs=[
            UATFormSpec(
                form_key="F1",
                form_name="F1",
                form_type="Standard",
                test_type=RecordTestType.UPDATE_SCHEDULED_RECORD,
                subject_count=5,  # Should wrap around pool
                variables=[],
            )
        ],
    )
    generator = SyntheticRecordGenerator()
    results = generator.generate(spec, mock_snapshot)
    res = results[0]
    assert res.subject_keys == ["TEST-001", "TEST-002", "TEST-003", "TEST-001", "TEST-002"]
    assert res.payloads[0]["subjectKey"] == "TEST-001"
    assert res.payloads[4]["subjectKey"] == "TEST-002"


def test_unrecognized_type(mock_snapshot, caplog):
    """Test handling of unrecognized variable types."""
    spec = UATSpecification(
        study_key="S1",
        study_name="S1",
        form_specs=[
            UATFormSpec(
                form_key="F1",
                form_name="F1",
                form_type="Standard",
                test_type=RecordTestType.CREATE_NEW_RECORD,
                subject_count=1,
                variables=[
                    UATVariableSpec(
                        variable_name="UNK",
                        variable_key="V1",
                        variable_type="UNKNOWN",
                        form_key="F1",
                    ),
                    UATVariableSpec(
                        variable_name="SIG",
                        variable_key="V2",
                        variable_type="Signature",
                        form_key="F1",
                    ),
                ],
            )
        ],
    )
    generator = SyntheticRecordGenerator()
    results = generator.generate(spec, mock_snapshot)
    assert "UNK" in results[0].payloads[0]["data"]
    assert results[0].payloads[0]["data"]["SIG"] == ""


def test_no_subjects_pool_default(mock_snapshot):
    """Test default subject pool when none provided."""
    spec = UATSpecification(
        study_key="S1",
        study_name="S1",
        subject_specs=[],
        form_specs=[
            UATFormSpec(
                form_key="F1",
                form_name="F1",
                form_type="Standard",
                test_type=RecordTestType.CREATE_NEW_RECORD,
                subject_count=1,
                variables=[],
            )
        ],
    )
    generator = SyntheticRecordGenerator()
    results = generator.generate(spec, mock_snapshot)
    assert results[0].subject_keys == ["UAT-TEST-001"]


def test_canonical_variable_types_and_datadictionary_enrichment(mock_snapshot):
    """SyntheticRecordGenerator emits valid values for Coded, Radio, Single Select, Checkbox, Multi Select, etc."""
    from imednet.datadict import Choice, DataDictionary
    from imednet.datadict import Form as DDForm
    from imednet.datadict import Variable as DDVariable

    dd = DataDictionary(
        forms=[
            DDForm(
                formKey="F_CANON",
                variables=[
                    DDVariable(
                        variableName="CODED_V",
                        variableType="Coded",
                        choices=[Choice(choiceText="One", choiceValue="C1")],
                    ),
                    DDVariable(
                        variableName="RADIO_V",
                        variableType="Radio",
                        choices=[
                            Choice(choiceText="Alpha", choiceValue="A"),
                            Choice(choiceText="Beta", choiceValue="B"),
                        ],
                    ),
                    DDVariable(
                        variableName="SINGLE_V",
                        variableType="Single Select",
                        choices=[Choice(choiceText="Option 1", choiceValue="OPT1")],
                    ),
                    DDVariable(
                        variableName="CHECK_V",
                        variableType="Checkbox",
                        choices=[
                            Choice(choiceText="K1", choiceValue="K1"),
                            Choice(choiceText="K2", choiceValue="K2"),
                        ],
                    ),
                    DDVariable(
                        variableName="MULTI_V",
                        variableType="Multi Select",
                        choices=[
                            Choice(choiceText="M1", choiceValue="M1"),
                            Choice(choiceText="M2", choiceValue="M2"),
                        ],
                    ),
                ],
            )
        ]
    )

    spec = UATSpecification(
        study_key="S1",
        study_name="S1",
        global_date_value=date(2026, 2, 15),
        form_specs=[
            UATFormSpec(
                form_key="F_CANON",
                form_name="Canonical",
                form_type="Standard",
                test_type=RecordTestType.CREATE_NEW_RECORD,
                subject_count=1,
                variables=[
                    UATVariableSpec(
                        variable_name="CODED_V",
                        variable_key="V1",
                        variable_type="Coded",
                        form_key="F_CANON",
                    ),
                    UATVariableSpec(
                        variable_name="RADIO_V",
                        variable_key="V2",
                        variable_type="Radio",
                        form_key="F_CANON",
                    ),
                    UATVariableSpec(
                        variable_name="SINGLE_V",
                        variable_key="V3",
                        variable_type="Single Select",
                        form_key="F_CANON",
                    ),
                    UATVariableSpec(
                        variable_name="CHECK_V",
                        variable_key="V4",
                        variable_type="Checkbox",
                        form_key="F_CANON",
                    ),
                    UATVariableSpec(
                        variable_name="MULTI_V",
                        variable_key="V5",
                        variable_type="Multi Select",
                        form_key="F_CANON",
                    ),
                    UATVariableSpec(
                        variable_name="DTP_V",
                        variable_key="V6",
                        variable_type="Date/Time Precision",
                        form_key="F_CANON",
                    ),
                    UATVariableSpec(
                        variable_name="CALC_V",
                        variable_key="V7",
                        variable_type="Calculation",
                        form_key="F_CANON",
                        min_value=10,
                        max_value=20,
                    ),
                    UATVariableSpec(
                        variable_name="YESNO_V",
                        variable_key="V8",
                        variable_type="Yes/No",
                        form_key="F_CANON",
                    ),
                ],
            )
        ],
    )

    generator = SyntheticRecordGenerator(seed=99, data_dictionary=dd)
    results = generator.generate(spec, mock_snapshot)
    data = results[0].payloads[0]["data"]

    assert data["CODED_V"] == "C1"
    assert data["RADIO_V"] in {"A", "B"}
    assert data["SINGLE_V"] == "OPT1"
    assert set(data["CHECK_V"].split("`")).issubset({"K1", "K2"})
    assert set(data["MULTI_V"].split("`")).issubset({"M1", "M2"})
    assert data["DTP_V"] == "2026-02-15"
    assert isinstance(data["CALC_V"], int)
    assert 10 <= data["CALC_V"] <= 20
    assert data["YESNO_V"] in {"Yes", "No"}


def test_dropdown_memo_keywords_and_schema_cache_and_datadict_validation(mock_snapshot):
    """Generated records attach keyword_tag and pass validate_record_entry on SchemaCache and DataDictionary."""
    from imednet.datadict import Choice, DataDictionary
    from imednet.datadict import Form as DDForm
    from imednet.datadict import Variable as DDVariable
    from imednet.models.variables import Variable as APIVariable
    from imednet.validation import SchemaCache, validate_record_entry

    dd = DataDictionary(
        forms=[
            DDForm(
                formKey="F_REG",
                variables=[
                    DDVariable(
                        variableName="AGE",
                        variableType="Integer",
                        required="Yes",
                        extraAttributes={"minValue": 18, "maxValue": 65},
                    ),
                    DDVariable(
                        variableName="SCORE",
                        variableType="Integer",
                        required="Yes",
                    ),
                    DDVariable(
                        variableName="WEIGHT",
                        variableType="Float",
                        required="Yes",
                    ),
                    DDVariable(
                        variableName="ACTIVE",
                        variableType="Boolean",
                        required="Yes",
                    ),
                    DDVariable(
                        variableName="CONSENT",
                        variableType="Yes/No",
                        required="Yes",
                        choices=[
                            Choice(choiceText="Yes", choiceValue="Yes"),
                            Choice(choiceText="No", choiceValue="No"),
                        ],
                    ),
                    DDVariable(
                        variableName="COUNTRY",
                        variableType="Dropdown",
                        required="Yes",
                        choices=[
                            Choice(choiceText="Netherlands", choiceValue="NL"),
                            Choice(choiceText="Germany", choiceValue="DE"),
                        ],
                    ),
                    DDVariable(
                        variableName="NOTES",
                        variableType="Memo",
                        required="No",
                    ),
                ],
            )
        ]
    )

    cache = SchemaCache()
    cache.populate(
        [
            APIVariable(form_key="F_REG", variable_name="AGE", variable_type="Integer"),
            APIVariable(form_key="F_REG", variable_name="SCORE", variable_type="Number"),
            APIVariable(form_key="F_REG", variable_name="WEIGHT", variable_type="Float"),
            APIVariable(form_key="F_REG", variable_name="ACTIVE", variable_type="Boolean"),
            APIVariable(form_key="F_REG", variable_name="CONSENT", variable_type="Yes/No"),
            APIVariable(form_key="F_REG", variable_name="COUNTRY", variable_type="Dropdown"),
            APIVariable(form_key="F_REG", variable_name="NOTES", variable_type="Memo"),
        ]
    )

    spec = UATSpecification(
        study_key="S1",
        study_name="S1",
        subject_specs=[
            UATSubjectSpec(
                site_name="Test Site",
                subject_count=2,
                subject_key_prefix="UAT-TEST-",
                keyword_tag="UAT-PRELIVE",
            )
        ],
        form_specs=[
            UATFormSpec(
                form_key="F_REG",
                form_name="Registration",
                form_type="Subject",
                test_type=RecordTestType.REGISTER_SUBJECT,
                subject_count=2,
                variables=[
                    UATVariableSpec(
                        variable_name="AGE",
                        variable_key="V1",
                        variable_type="Integer",
                        form_key="F_REG",
                        strategy=VariableTestStrategy.BOUNDARY,
                        min_value=18.0,
                        max_value=65.0,
                    ),
                    UATVariableSpec(
                        variable_name="SCORE",
                        variable_key="V2",
                        variable_type="Number",
                        form_key="F_REG",
                        strategy=VariableTestStrategy.FIXED,
                        fixed_value="42.0",
                    ),
                    UATVariableSpec(
                        variable_name="WEIGHT",
                        variable_key="V3",
                        variable_type="Float",
                        form_key="F_REG",
                    ),
                    UATVariableSpec(
                        variable_name="ACTIVE",
                        variable_key="V4",
                        variable_type="Boolean",
                        form_key="F_REG",
                    ),
                    UATVariableSpec(
                        variable_name="CONSENT",
                        variable_key="V5",
                        variable_type="Yes/No",
                        form_key="F_REG",
                    ),
                    UATVariableSpec(
                        variable_name="COUNTRY",
                        variable_key="V6",
                        variable_type="Dropdown",
                        form_key="F_REG",
                    ),
                    UATVariableSpec(
                        variable_name="NOTES",
                        variable_key="V7",
                        variable_type="Memo",
                        form_key="F_REG",
                        max_length=24,
                    ),
                ],
            )
        ],
    )

    generator = SyntheticRecordGenerator(seed=17, data_dictionary=dd)
    record_sets = generator.generate(spec, mock_snapshot)
    assert len(record_sets) == 1
    assert len(record_sets[0].payloads) == 2

    for idx, payload in enumerate(record_sets[0].payloads):
        assert payload["keywords"] == [{"keywordName": "UAT-PRELIVE", "keywordKey": "UAT-PRELIVE"}]
        data = payload["data"]
        assert data["AGE"] == (18 if idx == 0 else 65)
        assert isinstance(data["AGE"], int)
        assert data["SCORE"] == 42
        assert isinstance(data["SCORE"], int)
        assert isinstance(data["WEIGHT"], float)
        assert isinstance(data["ACTIVE"], bool)
        assert data["CONSENT"] in {"Yes", "No"}
        assert data["COUNTRY"] in {"NL", "DE"}
        assert isinstance(data["NOTES"], str) and 1 <= len(data["NOTES"]) <= 24
        validate_record_entry(cache, payload)
        validate_record_entry(dd, payload)


def test_seeded_datetime_determinism_and_locale_compat(mock_snapshot):
    """SyntheticRecordGenerator accepts legacy locale without storing dead _seed/_locale attributes."""
    spec = UATSpecification(
        study_key="S1",
        study_name="S1",
        form_specs=[
            UATFormSpec(
                form_key="F1",
                form_name="F1",
                form_type="Standard",
                test_type=RecordTestType.CREATE_NEW_RECORD,
                subject_count=1,
                variables=[
                    UATVariableSpec(
                        variable_name="DT",
                        variable_key="V1",
                        variable_type="DateTime",
                        form_key="F1",
                    )
                ],
            )
        ],
    )
    gen1 = SyntheticRecordGenerator(seed=123, locale="fr_FR")
    gen2 = SyntheticRecordGenerator(seed=123, locale="de_DE")
    assert not hasattr(gen1, "_seed")
    assert not hasattr(gen1, "_locale")
    res1 = gen1.generate(spec, mock_snapshot)
    res2 = gen2.generate(spec, mock_snapshot)
    assert res1[0].payloads[0]["data"]["DT"] == res2[0].payloads[0]["data"]["DT"]
    assert res1[0].payloads[0]["data"]["DT"].endswith("T12:00:00+00:00")


def test_register_subject_boundary_and_coded_all_unique_placeholders_and_1to1_resolution(
    mock_snapshot,
):
    """REGISTER_SUBJECT allocates unique placeholders when payloads exceed subject_pool and resolves 1-to-1."""
    spec = UATSpecification(
        study_key="STUDY",
        study_name="Study",
        subject_specs=[
            UATSubjectSpec(site_name="Test Site", subject_count=1, subject_key_prefix="UAT-TEST-")
        ],
        form_specs=[
            UATFormSpec(
                form_key="F_DM",
                form_name="Demographics",
                form_type="Enrollment",
                test_type=RecordTestType.REGISTER_SUBJECT,
                subject_count=1,
                variables=[
                    UATVariableSpec(
                        variable_name="V_AGE",
                        variable_key="V_AGE",
                        variable_type="Integer",
                        form_key="F_DM",
                        strategy=VariableTestStrategy.BOUNDARY,
                        min_value=18,
                        max_value=65,
                    )
                ],
            ),
            UATFormSpec(
                form_key="F_VS",
                form_name="Vitals",
                form_type="Standard",
                test_type=RecordTestType.CREATE_NEW_RECORD,
                subject_count=1,
                variables=[
                    UATVariableSpec(
                        variable_name="VISIT_CODE",
                        variable_key="VC",
                        variable_type="Integer",
                        form_key="F_VS",
                        strategy=VariableTestStrategy.CODED_ALL,
                        coded_values=["1", "2"],
                    )
                ],
            ),
        ],
    )

    gen = SyntheticRecordGenerator(seed=11)
    record_sets = gen.generate(spec, mock_snapshot)
    reg_rs, data_rs = record_sets
    assert reg_rs.subject_keys == ["UAT-TEST-001", "UAT-TEST-002"]
    assert all("subjectKey" not in p for p in reg_rs.payloads)
    assert [p["data"]["VISIT_CODE"] for p in data_rs.payloads] == [1, 2]
    assert all(isinstance(p["data"]["VISIT_CODE"], int) for p in data_rs.payloads)

    # 1-to-1 resolution retains both enrolled keys without dropping via setdefault
    gen.resolve_subject_keys(record_sets, ["SUBJ-1001", "SUBJ-1002"])
    assert reg_rs.subject_keys == ["SUBJ-1001", "SUBJ-1002"]
    assert data_rs.subject_keys == ["SUBJ-1001", "SUBJ-1002"]
    assert [p["subjectKey"] for p in data_rs.payloads] == ["SUBJ-1001", "SUBJ-1002"]

    # Also test CODED_ALL on REGISTER_SUBJECT (3 payloads vs subject_count=1) + explicit registration_placeholders queue
    spec_coded_reg = UATSpecification(
        study_key="STUDY",
        study_name="Study",
        subject_specs=[
            UATSubjectSpec(site_name="Test Site", subject_count=1, subject_key_prefix="ENR-")
        ],
        form_specs=[
            UATFormSpec(
                form_key="F_DM",
                form_name="Demographics",
                form_type="Enrollment",
                test_type=RecordTestType.REGISTER_SUBJECT,
                subject_count=1,
                variables=[
                    UATVariableSpec(
                        variable_name="ARM_NUM",
                        variable_key="ARM",
                        variable_type="Integer",
                        form_key="F_DM",
                        strategy=VariableTestStrategy.CODED_ALL,
                        coded_values=["10", "20", "30"],
                    )
                ],
            )
        ],
    )
    coded_rs = gen.generate(spec_coded_reg, mock_snapshot)
    assert coded_rs[0].subject_keys == ["ENR-001", "ENR-002", "ENR-003"]
    assert [p["data"]["ARM_NUM"] for p in coded_rs[0].payloads] == [10, 20, 30]

    # Duplicate placeholder queue in registration_placeholders binds 1-to-1 sequentially
    dup_data_rs = coded_rs[0].model_copy(
        update={
            "test_type": RecordTestType.CREATE_NEW_RECORD,
            "subject_keys": ["DUP-PH", "DUP-PH", "EXTRA-PH"],
            "payloads": [
                {"formKey": "F_VS", "subjectKey": "DUP-PH", "data": {"X": 1}},
                {"formKey": "F_VS", "subjectKey": "DUP-PH", "data": {"X": 2}},
                {"formKey": "F_VS", "subjectKey": "EXTRA-PH", "data": {"X": 3}},
            ],
        }
    )
    gen.resolve_subject_keys(
        [dup_data_rs],
        ["SUBJ-A", "SUBJ-B"],
        placeholder_keys=["DUP-PH", "DUP-PH"],
        preserved_keys={"EXTRA-PH"},
    )
    assert [p["subjectKey"] for p in dup_data_rs.payloads] == ["SUBJ-A", "SUBJ-B", "EXTRA-PH"]

    # Fallback mapping when placeholder_keys count differs from enrolled_subject_keys and extra subject_keys exist
    extra_keys_rs = dup_data_rs.model_copy(
        update={
            "subject_keys": ["P1", "P2", "P1"],
            "payloads": [{"formKey": "F_VS", "subjectKey": "P1", "data": {"X": 1}}],
        }
    )
    assert gen.resolve_subject_keys([extra_keys_rs], []) == {}
    gen.resolve_subject_keys(
        [extra_keys_rs],
        ["SUBJ-ONLY"],
        placeholder_keys=["P1", "P2"],
    )
    assert extra_keys_rs.subject_keys == ["SUBJ-ONLY", "SUBJ-ONLY", "SUBJ-ONLY"]


def test_generator_schema_only_enrichment_and_contracts_scalar_coercion_edges(mock_snapshot):
    """Enrich UATFormSpec from schema when data_dictionary is None and verify _contracts scalar/site helpers."""
    import math

    from imednet.datadict import Choice, DataDictionary
    from imednet.datadict import Form as DDForm
    from imednet.datadict import Variable as DDVariable
    from imednet_workflows.uat._contracts import (
        coerce_optional_bool,
        coerce_variable_scalar,
        extract_subject_site_id,
        is_enrollment_form_key,
        is_retired_variable_def,
        lookup_schema_form_variables,
        resolve_enriched_variable_type,
        subject_has_keyword,
        subject_matches_site,
    )

    schema_dd = DataDictionary(
        forms=[
            DDForm(
                formKey="F_SCHEMA",
                extraAttributes={"formType": "Enrollment"},
                variables=[
                    DDVariable(
                        variableName="INT_CHOICE",
                        variableType="Coded",
                        extraAttributes={"odmDataType": "integer"},
                        choices=[
                            Choice(choiceText="Low", choiceValue="1"),
                            Choice(choiceText="High", choiceValue="2"),
                        ],
                    ),
                    DDVariable(
                        variableName="FLT_CHOICE",
                        variableType="Float",
                        choices=[Choice(choiceText="Dose", choiceValue="5")],
                    ),
                    DDVariable(
                        variableName="BOOL_FIXED",
                        variableType="Boolean",
                    ),
                    DDVariable(
                        variableName="CALC_FIXED",
                        variableType="Calculation",
                    ),
                ],
            )
        ]
    )

    spec = UATSpecification(
        study_key="S1",
        study_name="S1",
        form_specs=[
            UATFormSpec(
                form_key="F_SCHEMA",
                form_name="Schema Form",
                form_type="Standard",
                test_type=RecordTestType.CREATE_NEW_RECORD,
                subject_count=1,
                variables=[
                    UATVariableSpec(
                        variable_name="INT_CHOICE",
                        variable_key="V1",
                        variable_type="Coded",
                        form_key="F_SCHEMA",
                        strategy=VariableTestStrategy.CODED_ALL,
                    ),
                    UATVariableSpec(
                        variable_name="FLT_CHOICE",
                        variable_key="V2",
                        variable_type="Float",
                        form_key="F_SCHEMA",
                        strategy=VariableTestStrategy.FIXED,
                        fixed_value="5",
                    ),
                    UATVariableSpec(
                        variable_name="BOOL_FIXED",
                        variable_key="V3",
                        variable_type="Boolean",
                        form_key="F_SCHEMA",
                        strategy=VariableTestStrategy.FIXED,
                        fixed_value="yes",
                    ),
                    UATVariableSpec(
                        variable_name="CALC_FIXED",
                        variable_key="V4",
                        variable_type="Calculation",
                        form_key="F_SCHEMA",
                        strategy=VariableTestStrategy.FIXED,
                        fixed_value="12.5",
                    ),
                ],
            )
        ],
    )

    gen = SyntheticRecordGenerator(seed=5)
    record_sets = gen.generate(spec, mock_snapshot, schema=schema_dd)
    assert len(record_sets[0].payloads) == 2
    p0, p1 = record_sets[0].payloads
    assert p0["data"]["INT_CHOICE"] == 1 and isinstance(p0["data"]["INT_CHOICE"], int)
    assert p1["data"]["INT_CHOICE"] == 2 and isinstance(p1["data"]["INT_CHOICE"], int)
    assert p0["data"]["FLT_CHOICE"] == 5 and isinstance(p0["data"]["FLT_CHOICE"], int)
    assert p0["data"]["BOOL_FIXED"] is True
    assert p0["data"]["CALC_FIXED"] == pytest.approx(12.5)

    # Edge branches in uat._contracts
    assert coerce_optional_bool("0") is False
    assert coerce_optional_bool("1") is True
    assert coerce_optional_bool(42) is None
    assert coerce_variable_scalar("Integer", None) == ""
    assert coerce_variable_scalar("Integer", "") == ""
    assert coerce_variable_scalar("Integer", True) == 1
    assert coerce_variable_scalar("Integer", 7.9) == 7
    assert coerce_variable_scalar("Integer", "not_int") == "not_int"
    assert coerce_variable_scalar("Float", True) is True
    assert coerce_variable_scalar("Float", 4, has_choices=False) == pytest.approx(4.0)
    assert coerce_variable_scalar("Float", 4, has_choices=True) == 4
    assert coerce_variable_scalar("Float", math.inf) == "inf"
    assert coerce_variable_scalar("Float", "bad") == "bad"
    assert coerce_variable_scalar("Boolean", 0) is False
    assert coerce_variable_scalar("Boolean", "false") is False
    assert coerce_variable_scalar("Boolean", "maybe") == "maybe"
    assert coerce_variable_scalar("Calculation", True) == pytest.approx(1.0)
    assert coerce_variable_scalar("Calculation", "99") == 99
    assert coerce_variable_scalar("Calculation", "bad") == "bad"
    assert coerce_variable_scalar("Checkbox", True) is True

    assert resolve_enriched_variable_type(None, None) == "Text"
    assert is_retired_variable_def({"extraAttributes": {"deleted": "Yes"}}) is True
    assert lookup_schema_form_variables(None, "F1") == {}
    assert is_enrollment_form_key("", None, schema_dd) is False
    assert is_enrollment_form_key("F_SCHEMA", None, schema_dd) is True
    assert subject_has_keyword({"keywords": ["OTHER", "UAT"]}, "UAT") is True
    assert extract_subject_site_id({"siteId": True}) is None
    assert extract_subject_site_id({"siteId": "104"}) == 104
    assert (
        subject_matches_site(
            {"siteName": "South Site", "siteId": 104}, site_name="South Site", site_id=104
        )
        is True
    )
    assert (
        subject_matches_site(
            {"siteName": "SITE", "siteId": 101}, site_name="South Site", site_id=104
        )
        is False
    )
    assert subject_matches_site({"siteId": 104}, site_id=104) is True


def test_temporal_bound_clamping_for_date_and_datetime_variables(mock_snapshot) -> None:
    """SyntheticRecordGenerator clamps Date, Date DMY, and DateTime values into temporal bounds."""
    from imednet.datadict.models import DataDictionary
    from imednet.datadict.models import Form as DDForm
    from imednet.datadict.models import Variable as DDVariable

    dd = DataDictionary(
        forms=[
            DDForm(
                formKey="F_TEMP",
                variables=[
                    DDVariable(
                        variableName="DOB",
                        variableType="Date",
                        extraAttributes={
                            "textValidationMin": "1900-01-01",
                            "textValidationMax": "2020-12-31",
                        },
                    ),
                    DDVariable(
                        variableName="VISIT_DMY",
                        variableType="Date DMY",
                        extraAttributes={
                            "hardMin": "15-03-2027",
                            "hardMax": "20-03-2027",
                            "odmDataType": "date",
                        },
                    ),
                    DDVariable(
                        variableName="DOSE_DT",
                        variableType="DateTime",
                        extraAttributes={
                            "lowerBound": "2024-01-01T08:00:00Z",
                            "upperBound": "2024-06-01T17:30:00Z",
                        },
                    ),
                ],
            )
        ]
    )
    spec = UATSpecification(
        study_key="S1",
        study_name="S1",
        global_date_value=date(2026, 7, 15),
        form_specs=[
            UATFormSpec(
                form_key="F_TEMP",
                form_name="Temporal Form",
                form_type="Standard",
                test_type=RecordTestType.CREATE_NEW_RECORD,
                subject_count=1,
                variables=[
                    UATVariableSpec(
                        variable_name="DOB",
                        variable_key="DOB",
                        variable_type="Date",
                        form_key="F_TEMP",
                    ),
                    UATVariableSpec(
                        variable_name="VISIT_DMY",
                        variable_key="VISIT_DMY",
                        variable_type="Date",
                        form_key="F_TEMP",
                    ),
                    UATVariableSpec(
                        variable_name="DOSE_DT",
                        variable_key="DOSE_DT",
                        variable_type="DateTime",
                        form_key="F_TEMP",
                    ),
                ],
            )
        ],
    )

    gen = SyntheticRecordGenerator(seed=11)
    record_sets = gen.generate(spec, mock_snapshot, data_dictionary=dd)
    row = record_sets[0].payloads[0]["data"]
    assert row["DOB"] == "2020-12-31"
    assert row["VISIT_DMY"] == "2027-03-15"
    assert row["DOSE_DT"] == "2024-06-01T17:30:00+00:00"
