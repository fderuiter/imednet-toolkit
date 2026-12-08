"""Tests for CSV export data dictionary loader."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest

from imednet.datadict.loaders.csv_export import load_from_csv, load_from_csv_files

FIXTURES_DIR = Path(__file__).parent.parent.parent / "fixtures" / "data_dictionary"


def test_load_from_directory() -> None:
    """Test loading canonical DataDictionary from a directory."""
    dd = load_from_csv(FIXTURES_DIR)
    assert len(dd.forms) == 3
    form_ae = next(f for f in dd.forms if f.formKey == "AE")
    assert form_ae.formName == "Adverse Event"
    assert len(form_ae.variables) == 3
    assert len(form_ae.businessLogic) == 3


def test_load_from_zip() -> None:
    """Test loading canonical DataDictionary from in-memory ZIP buffer."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for fname in ["FORMS.csv", "QUESTIONS.csv", "CHOICES.csv", "BUSINESS_LOGIC.csv"]:
            zf.write(FIXTURES_DIR / fname, arcname=fname)
    buf.seek(0)

    dd = load_from_csv(buf)
    assert len(dd.forms) == 3
    expected = load_from_csv(FIXTURES_DIR)
    assert dd == expected


def test_csv_loader_with_xml_and_no_raw_xml() -> None:
    """Test parsing logic XML and testing no_raw_xml flag."""
    forms_csv = "Form Key,Form Name\nAE,Adverse Event\n"
    questions_csv = "Form,Variable Name\nAE,AESTDAT\n"
    choices_csv = "Form,Variable Name,Choice Text,Choice Value\n"
    rule_xml = "<rule><conditions><condition><variable>AESTDAT</variable><true/></condition></conditions></rule>"
    logic_csv = f'Type,Name,Status,ID,Form,Logic\nForm,Check Date,Active,101,AE,"{rule_xml}"\n'

    # 1. With raw XML preserved
    dd_raw = load_from_csv_files(
        forms_file=io.StringIO(forms_csv),
        questions_file=io.StringIO(questions_csv),
        choices_file=io.StringIO(choices_csv),
        business_logic_file=io.StringIO(logic_csv),
        no_raw_xml=False,
    )
    rule_raw = dd_raw.forms[0].businessLogic[0]
    assert rule_raw.logic is not None
    assert rule_raw.logic["conditions"]["condition"]["true"] is True
    assert rule_raw.logicRawXml == rule_xml

    # 2. With no_raw_xml=True
    dd_no_raw = load_from_csv_files(
        forms_file=io.StringIO(forms_csv),
        questions_file=io.StringIO(questions_csv),
        choices_file=io.StringIO(choices_csv),
        business_logic_file=io.StringIO(logic_csv),
        no_raw_xml=True,
    )
    rule_no_raw = dd_no_raw.forms[0].businessLogic[0]
    assert rule_no_raw.logic is not None
    assert rule_no_raw.logicRawXml is None


def test_csv_loader_rule_type_routing() -> None:
    """Test routing of 5 rule types: Form vs unassigned (Workflow, Query, Approval, Required)."""
    forms_csv = "Form Key,Form Name\nAE,Adverse Event\n"
    questions_csv = "Form,Variable Name\nAE,AESTDAT\n"
    choices_csv = "Form,Variable Name,Choice Text,Choice Value\n"
    logic_csv = (
        "Type,Name,Status,ID,Form\n"
        "Form,Form Rule,Active,1,AE\n"
        "Workflow,Workflow Rule,Active,2,AE\n"
        "Query,Query Rule,Active,3,\n"
        "Approval,Approval Rule,Active,4,\n"
        "Required,Required Rule,Active,5,\n"
    )

    dd = load_from_csv_files(
        forms_file=io.StringIO(forms_csv),
        questions_file=io.StringIO(questions_csv),
        choices_file=io.StringIO(choices_csv),
        business_logic_file=io.StringIO(logic_csv),
    )
    assert len(dd.forms[0].businessLogic) == 1
    assert dd.forms[0].businessLogic[0].name == "Form Rule"

    assert len(dd.unassignedBusinessLogic) == 4
    unassigned_types = {r.type for r in dd.unassignedBusinessLogic}
    assert unassigned_types == {"Workflow", "Query", "Approval", "Required"}


def test_csv_loader_strict_vs_non_strict() -> None:
    """Test strict mode raising error vs non-strict recording warnings."""
    forms_csv = "Form Key,Form Name\nAE,Adverse Event\n"
    # Variable references undefined form DM
    questions_csv = "Form,Variable Name\nDM,AGE\n"
    choices_csv = "Form,Variable Name,Choice Text,Choice Value\n"
    logic_csv = "Type,Name,Status,ID,Form\n"

    # Strict mode raises ValueError
    with pytest.raises(ValueError, match="references undefined form 'DM'"):
        load_from_csv_files(
            forms_file=io.StringIO(forms_csv),
            questions_file=io.StringIO(questions_csv),
            choices_file=io.StringIO(choices_csv),
            business_logic_file=io.StringIO(logic_csv),
            strict=True,
        )

    # Non-strict mode creates placeholder form and adds warning
    dd = load_from_csv_files(
        forms_file=io.StringIO(forms_csv),
        questions_file=io.StringIO(questions_csv),
        choices_file=io.StringIO(choices_csv),
        business_logic_file=io.StringIO(logic_csv),
        strict=False,
    )
    assert any(f.formKey == "DM" for f in dd.forms)
    assert any("references undefined form 'DM'" in w for w in dd.metadata.validationWarnings)


def test_csv_loader_unknown_columns_in_extra_attributes() -> None:
    """Test unknown columns are placed in extraAttributes and tracked in warnings."""
    forms_csv = "Form Key,Form Name,CustomFormAttribute\nAE,Adverse Event,ExtraVal\n"
    questions_csv = "Form,Variable Name,Patient Record Report\nAE,AESTDAT,PRR_Value\n"
    choices_csv = "Form,Variable Name,Choice Text,Choice Value\n"
    logic_csv = "Type,Name,Status,ID,Form\n"

    dd = load_from_csv_files(
        forms_file=io.StringIO(forms_csv),
        questions_file=io.StringIO(questions_csv),
        choices_file=io.StringIO(choices_csv),
        business_logic_file=io.StringIO(logic_csv),
    )
    assert dd.forms[0].extraAttributes.get("customFormAttribute") == "ExtraVal"
    assert dd.forms[0].variables[0].extraAttributes.get("patientRecordReport") == "PRR_Value"
    assert any(
        "Unknown column 'Custom Form Attribute'" in w or "Unknown column 'CustomFormAttribute'" in w
        for w in dd.metadata.validationWarnings
    )
    assert any(
        "Unknown column 'Patient Record Report'" in w for w in dd.metadata.validationWarnings
    )


def test_csv_loader_timestamp_validation() -> None:
    """Test asserting MM-DD-YYYY timestamps at parse time."""
    # 1. Valid timestamp succeeds
    forms_valid = "Form Key,Form Name,Created Date\nAE,Adverse Event,09-28-2026 12:00:00\n"
    q_csv = "Form,Variable Name\nAE,AESTDAT\n"
    c_csv = "Form,Variable Name,Choice Text,Choice Value\n"
    l_csv = "Type,Name,Status,ID,Form\n"

    dd_valid = load_from_csv_files(
        forms_file=io.StringIO(forms_valid),
        questions_file=io.StringIO(q_csv),
        choices_file=io.StringIO(c_csv),
        business_logic_file=io.StringIO(l_csv),
        strict=False,
    )
    assert dd_valid.forms[0].extraAttributes.get("createdDate") == "09-28-2026 12:00:00"
    assert not any(
        "timestamps must adhere to MM-DD-YYYY format" in w
        for w in dd_valid.metadata.validationWarnings
    )

    # 2. Invalid timestamp in strict mode raises ValueError
    forms_invalid = "Form Key,Form Name,Created Date\nAE,Adverse Event,2026-09-28\n"
    with pytest.raises(ValueError):
        load_from_csv_files(
            forms_file=io.StringIO(forms_invalid),
            questions_file=io.StringIO(q_csv),
            choices_file=io.StringIO(c_csv),
            business_logic_file=io.StringIO(l_csv),
            strict=True,
        )

    # 3. Invalid timestamp in non-strict mode records validation warning
    dd_warn = load_from_csv_files(
        forms_file=io.StringIO(forms_invalid),
        questions_file=io.StringIO(q_csv),
        choices_file=io.StringIO(c_csv),
        business_logic_file=io.StringIO(l_csv),
        strict=False,
    )
    assert any(
        "timestamps must adhere to MM-DD-YYYY format" in w
        for w in dd_warn.metadata.validationWarnings
    )


def test_csv_loader_crlf_and_bom() -> None:
    """Test handling mixed CRLF line endings and UTF-8 BOM."""
    forms_csv = "\ufeffForm Key,Form Name\r\nAE,Adverse Event\r\n"
    questions_csv = "\ufeffForm,Variable Name\r\nAE,AESTDAT\r\n"
    choices_csv = "\ufeffForm,Variable Name,Choice Text,Choice Value\r\n"
    logic_csv = "\ufeffType,Name,Status,ID,Form\r\n"

    dd = load_from_csv_files(
        forms_file=io.StringIO(forms_csv),
        questions_file=io.StringIO(questions_csv),
        choices_file=io.StringIO(choices_csv),
        business_logic_file=io.StringIO(logic_csv),
    )
    assert len(dd.forms) == 1
    assert dd.forms[0].formKey == "AE"
    assert dd.forms[0].variables[0].variableName == "AESTDAT"


def test_fixtures_directory_loads_cleanly_in_strict_mode() -> None:
    """tests/fixtures/data_dictionary loads with strict=True and zero warnings."""
    dd = load_from_csv(FIXTURES_DIR, strict=True)
    assert dd.metadata.validationWarnings == []
    assert {f.formKey for f in dd.forms} == {"AE", "AEACTEL", "AESDC"}
    ae_form = dd.form_for_key("AE")
    assert ae_form is not None
    aenum = next(v for v in ae_form.variables if v.variableName == "AENUM")
    assert [c.choiceValue for c in aenum.choices] == ["1", "2", "3"]


def test_csv_loader_updated_by_emits_no_timestamp_warning_while_date_modified_validates() -> None:
    """validate_timestamp runs only on explicit timestamp keys, ignoring updatedBy/createdBy."""
    forms_csv = "Form Key,Form Name,updatedBy,createdBy,dateModified\nAE,Adverse Event,jdoe,admin,09-28-2026\n"
    questions_csv = "Form,Variable Name,updatedBy\nAE,AESTDAT,clinician_01\n"
    choices_csv = "Form,Variable Name,Choice Text,Choice Value\n"
    logic_csv = "Type,Name,Status,ID,Form\n"

    dd = load_from_csv_files(
        forms_file=io.StringIO(forms_csv),
        questions_file=io.StringIO(questions_csv),
        choices_file=io.StringIO(choices_csv),
        business_logic_file=io.StringIO(logic_csv),
        strict=False,
    )
    assert not any("Invalid timestamp" in w for w in dd.metadata.validationWarnings)

    bad_ts_forms = "Form Key,Form Name,dateModified\nAE,Adverse Event,2026/99/99\n"
    dd_bad = load_from_csv_files(
        forms_file=io.StringIO(bad_ts_forms),
        questions_file=io.StringIO("Form,Variable Name\nAE,AESTDAT\n"),
        choices_file=io.StringIO(choices_csv),
        business_logic_file=io.StringIO(logic_csv),
        strict=False,
    )
    assert any(
        "dateModified" in w and "Invalid timestamp" in w for w in dd_bad.metadata.validationWarnings
    )


def test_csv_loader_recognizes_question_bound_columns_without_warnings() -> None:
    """Standard bound/length columns in QUESTIONS.csv populate extraAttributes without warnings."""
    from imednet.datadict import get_schema, to_json, validate

    forms_csv = "Form Key,Form Name,Form ID,Form Type\nF_DM,Demographics,301,Enrollment\n"
    questions_csv = (
        "Form Key,Variable Name,Label,Variable Type,Sequence,Required Field,Minimum,Maximum,Min Length,Max Length\n"
        "F_DM,V_AGE,Age at Consent,Integer,1,Yes,18,95,,\n"
        "F_DM,V_INIT,Initials,Text,2,Yes,,,2,3\n"
    )
    choices_csv = "Form Key,Variable Name,Choice Value,Choice Text,Position\n"
    logic_csv = "ID,Name,Type,Status,Form,Sequence,Logic\n"

    dd = load_from_csv_files(
        forms_file=io.StringIO(forms_csv),
        questions_file=io.StringIO(questions_csv),
        choices_file=io.StringIO(choices_csv),
        business_logic_file=io.StringIO(logic_csv),
        strict=True,
        study_key="STUDY",
    )
    assert dd.metadata.validationWarnings == []
    assert dd.forms[0].variables[0].extraAttributes["minimum"] == "18"
    assert dd.forms[0].variables[0].extraAttributes["maximum"] == "95"
    assert dd.forms[0].variables[1].extraAttributes["minLength"] == "2"
    assert dd.forms[0].variables[1].extraAttributes["maxLength"] == "3"
    assert validate(to_json(dd), schema=get_schema()) == []


def test_load_from_csv_reports_all_missing_files_in_dir_and_zip(tmp_path: Path) -> None:
    """load_from_csv inspects all four required CSV filenames before raising MissingCsvFilesError."""
    from imednet.datadict import MissingCsvFilesError

    partial_dir = tmp_path / "partial_dir"
    partial_dir.mkdir()
    (partial_dir / "FORMS.csv").write_text(
        "Form Key,Form Name\nDM,Demographics\n", encoding="utf-8"
    )

    with pytest.raises(MissingCsvFilesError) as exc_dir:
        load_from_csv(partial_dir)
    assert isinstance(exc_dir.value, FileNotFoundError)
    assert exc_dir.value.missing_files == ("QUESTIONS.csv", "CHOICES.csv", "BUSINESS_LOGIC.csv")
    assert "QUESTIONS.csv" in str(exc_dir.value)
    assert "CHOICES.csv" in str(exc_dir.value)
    assert "BUSINESS_LOGIC.csv" in str(exc_dir.value)

    single_missing_dir = tmp_path / "single_missing_dir"
    single_missing_dir.mkdir()
    for fname in ("FORMS.csv", "QUESTIONS.csv", "CHOICES.csv"):
        (single_missing_dir / fname).write_text("Form Key\nDM\n", encoding="utf-8")

    with pytest.raises(MissingCsvFilesError) as exc_single:
        load_from_csv(single_missing_dir)
    assert exc_single.value.missing_files == ("BUSINESS_LOGIC.csv",)
    assert (
        f"Required file 'BUSINESS_LOGIC.csv' not found in directory '{single_missing_dir}'"
        in str(exc_single.value)
    )

    partial_zip = io.BytesIO()
    with zipfile.ZipFile(partial_zip, "w") as zf:
        zf.writestr("FORMS.csv", "Form Key,Form Name\nDM,Demographics\n")
    partial_zip.seek(0)

    with pytest.raises(MissingCsvFilesError) as exc_zip:
        load_from_csv(partial_zip)
    assert isinstance(exc_zip.value, FileNotFoundError)
    assert exc_zip.value.missing_files == ("QUESTIONS.csv", "CHOICES.csv", "BUSINESS_LOGIC.csv")
    assert "ZIP archive" in str(exc_zip.value)
