"""Unit tests for standards validation."""

from typing import Any

import pytest

from imednet.models.standards import (
    NORMALIZATION_TERMINOLOGY,
    DrugSafetyProfile,
    GeneralClinicalProfile,
)
from imednet_workflows.standards_validation import (
    CategoricalNormalizer,
    NormalizationResult,
    StandardsReadinessValidator,
)


def test_categorical_normalizer_translates_lookup_values_and_yes_no_booleans() -> None:
    """Test that categorical normalizer translates lookup values and yes no booleans."""
    normalizer = CategoricalNormalizer(boolean_fields={"aeSerious"})
    result = normalizer.normalize_record(
        {
            "subjectKey": "S004",
            "AE_SEV": "2",
            "aeSerious": "YES",
        },
        terminology_lookups={"AE_SEV": {"1": "MILD", "2": "MODERATE", "3": "SEVERE"}},
    )

    assert result.normalized_record["AE_SEV"] == "MODERATE"
    assert result.normalized_record["aeSerious"] is True
    assert result.warnings == []


def test_standards_readiness_validator_scores_records() -> None:
    """Test that standards readiness validator scores records."""
    validator = StandardsReadinessValidator(profile=DrugSafetyProfile())
    report = validator.score_records(
        records_by_domain={
            "AE": [
                {
                    "subjectKey": "S001",
                    "aeTerm": "Headache",
                    "aeSeverity": "3",
                    "aeDecod": "HEADACHE",
                    "aeRelationship": "RELATED",
                    "aeActionTaken": "NONE",
                    "aeOutcome": "RECOVERED",
                },
                {
                    "subjectKey": "S004",
                    "aeTerm": "Nausea",
                    "aeSeverity": "9",
                    "aeDecod": "",
                    "aeRelationship": "",
                },
            ]
        },
        terminology_lookups={"aeSeverity": {"1": "1", "2": "2", "3": "3", "4": "4", "5": "5"}},
    )

    assert report.total_expected_fields == 14
    assert report.successfully_validated_fields == 9
    assert report.score == pytest.approx((9 / 14) * 100)
    assert "Subject S004 record aeSeverity is unmapped" in report.warnings
    assert {(violation.field, violation.severity) for violation in report.violations} == {
        ("aeActionTaken", "WARNING"),
        ("aeDecod", "ERROR"),
        ("aeOutcome", "WARNING"),
        ("aeRelationship", "ERROR"),
        ("aeSeverity", "ERROR"),
    }


def test_categorical_normalizer_precomputed_lookups_match_legacy_lookups() -> None:
    """Test that precomputed lookups produce identical results to legacy terminology_lookups."""
    normalizer = CategoricalNormalizer(boolean_fields={"aeSerious"})
    record = {
        "subjectKey": "S005",
        "AE_SEV": " 2 ",
        "aeSerious": "YES",
        "aeStatus": "UNKNOWN",
    }
    raw_lookups = {
        "AE_SEV": {" 1 ": "MILD", " 2 ": "MODERATE", " 3 ": "SEVERE"},
        "aeStatus": {"RESOLVED": "COMPLETED"},
    }

    legacy_result = normalizer.normalize_record(record, terminology_lookups=raw_lookups)

    precomputed = normalizer._normalize_lookups(raw_lookups)
    precomputed_result = normalizer.normalize_record(record, normalized_lookups=precomputed)

    assert precomputed_result.normalized_record == legacy_result.normalized_record
    assert precomputed_result.warnings == legacy_result.warnings
    assert precomputed_result.normalized_record["AE_SEV"] == "MODERATE"
    assert precomputed_result.normalized_record["aeSerious"] is True
    assert "Subject S005 record aeStatus is unmapped" in precomputed_result.warnings


def test_categorical_normalizer_handles_none_and_empty_lookups() -> None:
    """Test that normalizer handles None and empty lookups gracefully."""
    normalizer = CategoricalNormalizer(boolean_fields={"aeSerious"})
    record = {"subjectKey": "S006", "aeSerious": "NO", "rawField": "ABC"}

    assert normalizer._normalize_lookups(None) == {}
    assert normalizer._normalize_lookups({}) == {}

    result_none = normalizer.normalize_record(record, terminology_lookups=None)
    assert result_none.normalized_record["aeSerious"] is False
    assert result_none.normalized_record["rawField"] == "ABC"
    assert result_none.warnings == []

    result_empty = normalizer.normalize_record(record, terminology_lookups={})
    assert result_empty.normalized_record == result_none.normalized_record

    result_omitted = normalizer.normalize_record(record)
    assert result_omitted.normalized_record == result_none.normalized_record


def test_categorical_normalizer_case_and_whitespace_normalization() -> None:
    """Test case insensitivity and whitespace handling with precomputed lookups."""
    normalizer = CategoricalNormalizer()
    lookups = {"fieldA": {" low ": "L", "Medium": "M", "HIGH": "H"}}
    precomputed = normalizer._normalize_lookups(lookups)

    assert precomputed == {"fieldA": {"LOW": "L", "MEDIUM": "M", "HIGH": "H"}}

    record = {"fieldA": "  low  "}
    res = normalizer.normalize_record(record, normalized_lookups=precomputed)
    assert res.normalized_record["fieldA"] == "L"


def test_standards_readiness_validator_without_terminology_lookups() -> None:
    """Test that standards readiness validator works without terminology lookups."""
    validator = StandardsReadinessValidator(profile=DrugSafetyProfile())
    records = {
        "AE": [
            {
                "subjectKey": "S001",
                "aeTerm": "Headache",
                "aeSeverity": "MODERATE",
                "aeDecod": "HEADACHE",
                "aeRelationship": "RELATED",
                "aeActionTaken": "NONE",
                "aeOutcome": "RECOVERED",
            }
        ]
    }

    report_none = validator.score_records(records_by_domain=records, terminology_lookups=None)
    report_empty = validator.score_records(records_by_domain=records, terminology_lookups={})

    assert report_none.score == report_empty.score
    assert report_none.successfully_validated_fields == report_empty.successfully_validated_fields
    assert report_none.violations == report_empty.violations
    assert report_none.warnings == report_empty.warnings


def test_standards_readiness_validator_matches_direct_normalizer_pipeline() -> None:
    """Test that validator pipeline produces identical normalized records and warnings as normalizer."""
    normalizer = CategoricalNormalizer()
    validator = StandardsReadinessValidator(profile=DrugSafetyProfile(), normalizer=normalizer)

    lookups = {"aeSeverity": {"1": "MILD", "2": "MODERATE", "3": "SEVERE"}}
    records = [
        {
            "subjectKey": "S001",
            "aeTerm": "Headache",
            "aeSeverity": "2",
            "aeDecod": "HEADACHE",
            "aeRelationship": "RELATED",
            "aeActionTaken": "NONE",
            "aeOutcome": "RECOVERED",
        },
        {
            "subjectKey": "S002",
            "aeTerm": "Fever",
            "aeSeverity": "9",
            "aeDecod": "",
            "aeRelationship": "",
        },
    ]

    report = validator.score_records(
        records_by_domain={"AE": records},
        terminology_lookups=lookups,
    )

    precomputed = normalizer._normalize_lookups(lookups)
    direct_warnings = []
    for record in records:
        direct_result = normalizer.normalize_record(record, normalized_lookups=precomputed)
        direct_warnings.extend(direct_result.warnings)

    assert report.warnings == direct_warnings


def test_standards_readiness_validator_custom_normalizer_without_normalize_lookups() -> None:
    """Test validator when custom normalizer lacks normalize_lookups."""

    class LegacyCustomNormalizer:
        def normalize_record(
            self,
            record: dict[str, Any],
            *,
            terminology_lookups: dict[str, dict[str, str]] | None = None,
            normalized_lookups: dict[str, dict[str, str]] | None = None,
        ) -> NormalizationResult:
            return NormalizationResult(normalized_record=record, warnings=[])

    validator = StandardsReadinessValidator(
        profile=DrugSafetyProfile(),
        normalizer=LegacyCustomNormalizer(),  # type: ignore[arg-type]
    )
    report = validator.score_records(
        records_by_domain={"AE": [{"subjectKey": "S001"}]},
        terminology_lookups={"aeSeverity": {"1": "MILD"}},
    )
    assert report.successfully_validated_fields == 1
    assert report.total_expected_fields == 7


def test_standards_readiness_validator_scores_demographics_records() -> None:
    """Test that validator scores Demographics records and detects missing required/recommended fields."""
    validator = StandardsReadinessValidator(profile=GeneralClinicalProfile())
    report = validator.score_records(
        records_by_domain={
            "DM": [
                {
                    "subjectKey": "S001",
                    "sex": "M",
                    "birthDate": "1990-01-01",
                    "age": 34,
                    "race": "White",
                    "ethnicity": "Not Hispanic or Latino",
                },
                {
                    "subjectKey": "S002",
                    # missing sex (required) and birthDate, age (recommended)
                    "race": "Asian",
                    "ethnicity": "Not Hispanic or Latino",
                },
            ]
        }
    )

    # 6 expected fields per DM record in general profile = 12 total expected
    assert report.total_expected_fields == 12
    # Record 1: all 6 valid. Record 2: subjectKey, race, ethnicity valid = 3 valid. Total = 9
    assert report.successfully_validated_fields == 9
    assert report.score == pytest.approx((9 / 12) * 100)
    assert {(v.field, v.severity) for v in report.violations} == {
        ("sex", "ERROR"),
        ("birthDate", "WARNING"),
        ("age", "WARNING"),
    }


def test_standards_readiness_validator_scores_vital_signs_records() -> None:
    """Test that validator scores Vital Signs records and detects missing attributes."""
    validator = StandardsReadinessValidator(profile=GeneralClinicalProfile())
    report = validator.score_records(
        records_by_domain={
            "VS": [
                {
                    "subjectKey": "S001",
                    "vsTest": "Systolic Blood Pressure",
                    "vsTestCd": "SYSBP",
                    "vsResult": 120,
                    "vsUnit": "mmHg",
                    "vsDate": "2024-01-01T10:00:00",
                },
                {
                    "subjectKey": "S002",
                    "vsTest": "Pulse",
                    # missing vsResult, vsDate (required), missing vsTestCd, vsUnit (recommended)
                },
            ]
        }
    )

    # 6 expected fields per VS record (4 required + 2 recommended) = 12 total expected
    assert report.total_expected_fields == 12
    # Record 1: 6 valid. Record 2: subjectKey, vsTest valid = 2 valid. Total = 8
    assert report.successfully_validated_fields == 8
    assert report.score == pytest.approx((8 / 12) * 100)
    assert {(v.field, v.severity) for v in report.violations} == {
        ("vsResult", "ERROR"),
        ("vsDate", "ERROR"),
        ("vsTestCd", "WARNING"),
        ("vsUnit", "WARNING"),
    }


def test_standards_readiness_validator_scores_combined_clinical_domains() -> None:
    """Test that validator scores combined datasets with AE, DM, and VS records."""
    validator = StandardsReadinessValidator(profile=GeneralClinicalProfile())
    records = {
        "AE": [
            {
                "subjectKey": "S001",
                "aeTerm": "Headache",
                "aeSeverity": "MILD",
                "aeDecod": "HEADACHE",
                "aeRelationship": "NOT RELATED",
            }
        ],
        "DM": [
            {
                "subjectKey": "S001",
                "sex": "F",
                "birthDate": "1985-06-20",
                "age": 39,
                "race": "Black",
                "ethnicity": "Not Hispanic or Latino",
            }
        ],
        "VS": [
            {
                "subjectKey": "S001",
                "vsTest": "Heart Rate",
                "vsTestCd": "HR",
                "vsResult": 72,
                "vsUnit": "bpm",
                "vsDate": "2024-01-01T10:00:00",
            }
        ],
    }

    report = validator.score_records(records_by_domain=records)
    # AE: 5 expected (3 req + 2 rec)
    # DM: 6 expected (2 req + 4 rec)
    # VS: 6 expected (4 req + 2 rec)
    # Total expected = 17, all valid = 17
    assert report.total_expected_fields == 17
    assert report.successfully_validated_fields == 17
    assert report.score == 100.0
    assert report.violations == []
    assert report.warnings == []


def test_standards_readiness_validator_handles_domain_aliases() -> None:
    """Test that validator handles domain aliases such as Demographics and Vital Signs."""
    validator = StandardsReadinessValidator(profile=GeneralClinicalProfile())

    report_canonical = validator.score_records(
        records_by_domain={
            "DM": [{"subjectKey": "S001", "sex": "M"}],
            "VS": [
                {"subjectKey": "S001", "vsTest": "SYSBP", "vsResult": 120, "vsDate": "2024-01-01"}
            ],
        }
    )

    report_aliased = validator.score_records(
        records_by_domain={
            "Demographics": [{"subjectKey": "S001", "sex": "M"}],
            "Vital Signs": [
                {"subjectKey": "S001", "vsTest": "SYSBP", "vsResult": 120, "vsDate": "2024-01-01"}
            ],
        }
    )

    assert report_canonical.score == report_aliased.score
    assert (
        report_canonical.successfully_validated_fields
        == report_aliased.successfully_validated_fields
    )
    assert report_canonical.total_expected_fields == report_aliased.total_expected_fields


def test_standards_readiness_validator_terminology_normalization_and_warnings() -> None:
    """Test that categorical normalizer maps terminology and flags unmapped values as warnings."""
    validator = StandardsReadinessValidator(profile=DrugSafetyProfile())
    lookups = {
        "sex": {"MALE": "M", "FEMALE": "F"},
        "vsTestCd": {"BLOOD_PRESSURE": "SYSBP"},
        "vsUnit": {"MILLIMETERS_OF_MERCURY": "mmHg"},
    }

    records = {
        "DM": [
            {
                "subjectKey": "S001",
                "sex": "MALE",
                "birthDate": "1990-01-01",
                "age": 34,
                "race": "White",
                "ethnicity": "Not Hispanic",
            },
            {
                "subjectKey": "S002",
                "sex": "UNKNOWN_OTHER",  # unmapped
                "birthDate": "1992-01-01",
                "age": 32,
                "race": "White",
                "ethnicity": "Not Hispanic",
            },
        ],
        "VS": [
            {
                "subjectKey": "S001",
                "vsTest": "Blood Pressure",
                "vsTestCd": "BLOOD_PRESSURE",  # mapped to SYSBP
                "vsResult": 120,
                "vsUnit": "MILLIMETERS_OF_MERCURY",  # mapped to mmHg
                "vsDate": "2024-01-01T00:00:00",
            },
            {
                "subjectKey": "S002",
                "vsTest": "Blood Pressure",
                "vsTestCd": "UNMAPPED_CD",  # unmapped
                "vsResult": 120,
                "vsUnit": "LIGHT_YEARS",  # unmapped and invalid constraint
                "vsDate": "2024-01-01T00:00:00",
            },
        ],
    }

    report = validator.score_records(records_by_domain=records, terminology_lookups=lookups)

    assert "Subject S002 record sex is unmapped" in report.warnings
    assert "Subject S002 record vsTestCd is unmapped" in report.warnings
    assert "Subject S002 record vsUnit is unmapped" in report.warnings
    # S002 has sex and vsUnit constraint error violations
    error_fields = {v.field for v in report.violations if v.severity == "ERROR"}
    assert "sex" in error_fields
    assert "vsUnit" in error_fields


def test_categorical_normalizer_normalizes_cdisc_ct() -> None:
    """Test that CategoricalNormalizer normalizes valid CDISC CT values case-insensitively."""
    normalizer = CategoricalNormalizer(
        NORMALIZATION_TERMINOLOGY,
        date_fields={
            "aeDate",
            "date_ymd",
            "date_mdy",
            "date_cdisc",
            "date_compact",
            "datetime_str",
        },
    )
    result = normalizer.normalize_record(
        {
            "subjectKey": "  S001  ",
            "aeSeverity": "mild",
            "aeRelationship": "related",
            "aeActionTaken": "none",
            "aeOutcome": "recovered",
            "aeDate": "2024/03/15",
        }
    )

    assert result.normalized_record["subjectKey"] == "S001"
    assert result.normalized_record["aeSeverity"] == "MILD"
    assert result.normalized_record["aeRelationship"] == "RELATED"
    assert result.normalized_record["aeActionTaken"] == "NONE"
    assert result.normalized_record["aeOutcome"] == "RECOVERED"
    assert result.normalized_record["aeDate"] == "2024-03-15"
    assert result.warnings == []


def test_categorical_normalizer_flags_unmapped_cdisc_ct_value() -> None:
    """Test that values not in CDISC CT generate detailed warnings."""
    normalizer = CategoricalNormalizer(
        NORMALIZATION_TERMINOLOGY,
        date_fields={
            "aeDate",
            "date_ymd",
            "date_mdy",
            "date_cdisc",
            "date_compact",
            "datetime_str",
        },
    )
    result = normalizer.normalize_record(
        {
            "subjectKey": "S002",
            "aeSeverity": "EXTREME_PAIN",
            "aeRelationship": "MAYBE_RELATED",
        }
    )

    assert result.normalized_record["aeSeverity"] == "EXTREME_PAIN"
    assert any(
        "Field aeSeverity is outside the configured terminology" in w for w in result.warnings
    )
    assert any(
        "Field aeRelationship is outside the configured terminology" in w for w in result.warnings
    )


def test_categorical_normalizer_canonicalizes_usubjid_with_study_key() -> None:
    """Test canonical unique subject identifier formatting across records."""
    normalizer = CategoricalNormalizer(
        NORMALIZATION_TERMINOLOGY,
        date_fields={
            "aeDate",
            "date_ymd",
            "date_mdy",
            "date_cdisc",
            "date_compact",
            "datetime_str",
        },
    )
    result = normalizer.normalize_record(
        {
            "studyKey": "STUDY-001",
            "subjectKey": "  SUBJ-123  ",
            "USUBJID": "",
        },
        study_key="STUDY-001",
    )

    assert result.normalized_record["subjectKey"] == "SUBJ-123"
    assert result.normalized_record["USUBJID"] == "STUDY-001-SUBJ-123"


def test_categorical_normalizer_transforms_various_date_formats() -> None:
    """Test that various date formats are transformed into ISO 8601 strings."""
    normalizer = CategoricalNormalizer(
        NORMALIZATION_TERMINOLOGY,
        date_fields={
            "aeDate",
            "date_ymd",
            "date_mdy",
            "date_cdisc",
            "date_compact",
            "datetime_str",
        },
    )
    record = {
        "date_ymd": "2024/03/15",
        "date_mdy": "03/15/2024",
        "date_cdisc": "15-MAR-2024",
        "date_compact": "20240315",
        "datetime_str": "2024-03-15 12:30:00",
        "non_date": "Headache",
    }
    result = normalizer.normalize_record(record)
    assert result.normalized_record["date_ymd"] == "2024-03-15"
    assert result.normalized_record["date_mdy"] == "2024-03-15"
    assert result.normalized_record["date_cdisc"] == "2024-03-15"
    assert result.normalized_record["date_compact"] == "2024-03-15"
    assert result.normalized_record["datetime_str"] == "2024-03-15T12:30:00"
    assert result.normalized_record["non_date"] == "Headache"


def test_standards_readiness_validator_records_cdisc_ct_violations() -> None:
    """Test that readiness report records CDISC CT violations and calculates accurate score."""
    validator = StandardsReadinessValidator(
        profile=DrugSafetyProfile(), normalizer=CategoricalNormalizer(NORMALIZATION_TERMINOLOGY)
    )
    report = validator.score_records(
        records_by_domain={
            "AE": [
                {
                    "subjectKey": "S001",
                    "aeTerm": "Headache",
                    "aeSeverity": "3",
                    "aeDecod": "HEADACHE",
                    "aeRelationship": "NOT_A_VALID_RELATIONSHIP",  # CDISC CT violation
                    "aeActionTaken": "NONE",
                    "aeOutcome": "RECOVERED",
                }
            ]
        }
    )

    # 7 expected fields, 1 error violation -> 6 successfully validated fields
    assert report.total_expected_fields == 7
    assert report.successfully_validated_fields == 6
    assert report.score == pytest.approx((6 / 7) * 100)
    assert any(
        v.field == "aeRelationship" and "outside the configured terminology" in v.message
        for v in report.violations
    )


@pytest.mark.performance
def test_normalization_performance_under_two_milliseconds_per_record() -> None:
    """Verify that record normalization completes in under 2 milliseconds per record."""
    import time

    normalizer = CategoricalNormalizer(
        NORMALIZATION_TERMINOLOGY,
        date_fields={
            "aeDate",
            "date_ymd",
            "date_mdy",
            "date_cdisc",
            "date_compact",
            "datetime_str",
        },
    )
    record = {
        "studyKey": "STUDY-PERF",
        "subjectKey": "  SUBJ-001  ",
        "aeTerm": "Headache",
        "aeSeverity": "mild",
        "aeRelationship": "related",
        "aeActionTaken": "none",
        "aeOutcome": "recovered",
        "aeDate": "15-MAR-2024",
    }

    start = time.perf_counter()
    iterations = 500
    for _ in range(iterations):
        normalizer.normalize_record(record)
    elapsed_ms = (time.perf_counter() - start) * 1000
    ms_per_record = elapsed_ms / iterations

    # Constraint: under 2 ms per record
    assert ms_per_record < 2.0


def test_validator_scores_unsupported_zero_rule_and_empty_domains_at_zero() -> None:
    """Unsupported domains, zero-rule domains, empty domain lists, and empty studies score 0.0."""
    from imednet.models.standards import StandardsProfile

    validator = StandardsReadinessValidator(profile=DrugSafetyProfile())

    # 1. Empty study
    empty_study = validator.score_records(records_by_domain={})
    assert empty_study.score == 0.0
    assert empty_study.is_ready is False
    assert any(v.severity == "ERROR" for v in empty_study.violations)

    # 2. Unsupported domain
    unknown_dom = validator.score_records(records_by_domain={"UNKNOWN_DOM": [{"subjectKey": "S1"}]})
    assert unknown_dom.score == 0.0
    assert unknown_dom.is_ready is False
    assert any(v.severity == "ERROR" and v.field == "UNKNOWN_DOM" for v in unknown_dom.violations)

    # 3. Configured domain with zero records
    empty_dom = validator.score_records(records_by_domain={"LB": []})
    assert empty_dom.score == 0.0
    assert empty_dom.is_ready is False
    assert any(v.severity == "ERROR" and v.field == "LB" for v in empty_dom.violations)

    # 4. Zero-rule profile domain
    zero_rule_validator = StandardsReadinessValidator(
        profile=StandardsProfile(profile_name="zero_rules")
    )
    zero_rule_report = zero_rule_validator.score_records(
        records_by_domain={"AE": [{"subjectKey": "S1"}]}
    )
    assert zero_rule_report.score == 0.0
    assert zero_rule_report.is_ready is False
    assert any(v.severity == "ERROR" for v in zero_rule_report.violations)


def test_evaluate_standards_readiness_filters_by_form_domain_without_relabeling() -> None:
    """evaluate_standards_readiness resolves form domains first and preserves single-form unmapped streams."""
    from imednet.integrations.sink_base import evaluate_standards_readiness
    from imednet.models.records import Record

    records = [
        Record(
            record_id=1,
            study_key="S1",
            form_id=10,
            form_key="F_DM",
            subject_key="SUB1",
            record_data={"sex": "F", "birthDate": "1990-01-01", "age": 36},
        ),
        Record(
            record_id=2,
            study_key="S1",
            form_id=20,
            form_key="F_LB",
            subject_key="SUB1",
            record_data={
                "lbTest": "Hemoglobin",
                "lbTestCd": "HGB",
                "lbResult": 13.8,
                "lbUnit": "g/dL",
                "lbDate": "2026-03-01",
            },
        ),
    ]
    report = evaluate_standards_readiness(
        records,
        standards_profile="biologic",
        sdtm_domain="LB",
        study_key="S1",
        form_domain_map={"10": "DM", "F_DM": "DM", "20": "LB", "F_LB": "LB"},
    )
    assert report is not None
    assert report.score == 100.0
    assert report.is_ready is True

    # Single-form unmapped custom stream still maps to explicit sdtm_domain
    custom_stream = [
        Record(
            record_id=3,
            study_key="S1",
            form_id=99,
            form_key="CUSTOM_LAB_SHEET",
            subject_key="SUB1",
            record_data={
                "lbTest": "Glucose",
                "lbTestCd": "GLUC",
                "lbResult": 92,
                "lbUnit": "mg/dL",
                "lbDate": "2026-03-01",
            },
        )
    ]
    single_report = evaluate_standards_readiness(
        custom_stream,
        standards_profile="vaccine",
        sdtm_domain="LB",
        study_key="S1",
    )
    assert single_report is not None
    assert single_report.score == 100.0
    assert single_report.is_ready is True


def test_validate_standards_cli_mask_phi_parity_and_form_name_domain_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """validate-standards CLI resolves Form.formName to DM, applies lookups, matches --no-mask-phi scores, and scrubs PHI."""
    import io
    import json
    from contextlib import redirect_stderr, redirect_stdout
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    import imednet_workflows.cli as wf_cli
    from imednet import cli as root_cli
    from imednet.models.forms import Form
    from imednet.models.records import Record
    from imednet.models.study_config import StudyConfiguration
    from imednet.models.variables import Variable

    def _invoke(args: list[str]) -> SimpleNamespace:
        out, err = io.StringIO(), io.StringIO()
        code = 0
        try:
            with redirect_stdout(out), redirect_stderr(err):
                root_cli.app(args)
        except SystemExit as exc:
            code = int(exc.code or 0)
        return SimpleNamespace(exit_code=code, stdout=out.getvalue(), stderr=err.getvalue())

    sdk = MagicMock()
    sdk.forms.list.return_value = [Form(formId=42, formKey="CRF_01", formName="Demographics")]
    sdk.variables.list.return_value = [
        Variable(variableId=1, formId=42, variableName="BRTHDAT"),
        Variable(variableId=2, formId=42, variableName="SEX"),
    ]
    sdk.records.list.return_value = [
        Record(
            recordId=1,
            studyKey="STUDY_WF_CLI",
            formId=42,
            subjectKey="SUBJ-PHI-778899",
            recordData={
                "SEX": "F_CODE",
                "BRTHDAT": "1979-11-23",
                "AGE": "46",
                "RACE": "WHITE",
                "ETHNIC": "NOT HISPANIC OR LATINO",
                "dmNotes": "patient.phi@clinic.example",
            },
        )
    ]
    study_cfg = StudyConfiguration(
        studyKey="STUDY_WF_CLI",
        version="1.0.0",
        reportingProfile="drug",
        phiFields=["subjectKey", "dmNotes"],
        terminologyLookups={"sex": {"F_CODE": "F"}},
        mappings=[],
    )
    monkeypatch.setenv("IMEDNET_API_KEY", "dummy-key")
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "dummy-sec")
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", lambda *_a, **_kw: sdk)
    monkeypatch.setattr(wf_cli, "resolve_study_configuration", lambda _sk: study_cfg)
    monkeypatch.setattr(
        "imednet.integrations.enrichment.resolve_study_configuration",
        lambda _sk: study_cfg,
    )

    masked = _invoke(
        [
            "workflows",
            "validate-standards",
            "STUDY_WF_CLI",
            "--standards-profile",
            "drug",
            "--mask-phi",
        ]
    )
    unmasked = _invoke(
        [
            "workflows",
            "validate-standards",
            "STUDY_WF_CLI",
            "--standards-profile",
            "drug",
            "--no-mask-phi",
        ]
    )
    assert masked.exit_code == unmasked.exit_code == 0
    assert "DM: 100.00" in masked.stdout

    sdk.records.list.return_value[0].record_data["SEX"] = "UNKNOWN_SEX_TOKEN"
    masked_fail = _invoke(
        [
            "workflows",
            "validate-standards",
            "STUDY_WF_CLI",
            "--standards-profile",
            "drug",
            "--mask-phi",
            "--format",
            "json",
        ]
    )
    unmasked_fail = _invoke(
        [
            "workflows",
            "validate-standards",
            "STUDY_WF_CLI",
            "--standards-profile",
            "drug",
            "--no-mask-phi",
            "--format",
            "json",
        ]
    )
    assert masked_fail.exit_code == unmasked_fail.exit_code == 1
    assert (
        json.loads(masked_fail.stdout)["items"][0]["score"]
        == json.loads(unmasked_fail.stdout)["items"][0]["score"]
    )
    for secret in ("SUBJ-PHI-778899", "1979-11-23", "patient.phi@clinic.example"):
        assert secret not in masked_fail.stdout
