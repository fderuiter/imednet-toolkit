"""Tests for deterministic JSON emission."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from defusedxml.ElementTree import fromstring
from tests.unit.datadict.test_datadict_cdisc_odm_loader import SAMPLE_ODM_XML

from imednet.datadict.emit import (
    sort_data_dictionary,
    to_file,
    to_json,
    to_odm_file,
    to_odm_xml,
    write_odm_xml_stream,
)
from imednet.datadict.loaders.cdisc_odm import load_from_cdisc_odm, load_odm_archive
from imednet.datadict.models import (
    BusinessLogicRule,
    Choice,
    DataDictionary,
    Form,
    Metadata,
    Variable,
)


def test_sort_data_dictionary_deterministic() -> None:
    """Test deterministic ordering of forms, variables, choices, and rules."""
    form_z = Form(
        formKey="Z_FORM",
        variables=[
            Variable(variableName="B_VAR", sequence=2),
            Variable(variableName="A_VAR", sequence=1),
        ],
    )
    form_a = Form(
        formKey="A_FORM",
        variables=[
            Variable(
                variableName="V1",
                choices=[
                    Choice(choiceText="Two", choiceValue="2", position=2),
                    Choice(choiceText="One", choiceValue="1", position=1),
                ],
            )
        ],
        businessLogic=[
            BusinessLogicRule(id=200, name="Rule B", sequence=2),
            BusinessLogicRule(id=100, name="Rule A", sequence=1),
        ],
    )

    dd = DataDictionary(
        forms=[form_z, form_a],
        unassignedBusinessLogic=[
            BusinessLogicRule(id=999, name="Unassigned B", sequence=2),
            BusinessLogicRule(id=888, name="Unassigned A", sequence=1),
        ],
    )

    sorted_dd = sort_data_dictionary(dd)

    # Forms ordered by formKey
    assert [f.formKey for f in sorted_dd.forms] == ["A_FORM", "Z_FORM"]

    # Variables ordered by sequence
    assert [v.variableName for v in sorted_dd.forms[1].variables] == ["A_VAR", "B_VAR"]

    # Choices ordered by position
    assert [c.choiceValue for c in sorted_dd.forms[0].variables[0].choices] == ["1", "2"]

    # Form rules ordered by sequence
    assert [r.id for r in sorted_dd.forms[0].businessLogic] == [100, 200]

    # Unassigned rules ordered by sequence
    assert [r.id for r in sorted_dd.unassignedBusinessLogic] == [888, 999]


def test_to_json_exclude_generated_at() -> None:
    """Test to_json emission with and without generatedAt."""
    dd = DataDictionary(
        metadata=Metadata(studyKey="TEST", generatedAt="09-28-2026 12:00:00"),
        forms=[Form(formKey="F1")],
    )

    json_with_time = to_json(dd, exclude_generated_at=False)
    assert "generatedAt" in json_with_time
    assert "09-28-2026 12:00:00" in json_with_time

    json_without_time = to_json(dd, exclude_generated_at=True)
    assert "generatedAt" not in json_without_time
    assert "studyKey" in json_without_time


def test_to_file(tmp_path: Path) -> None:
    """Test writing canonical JSON to file."""
    dd = DataDictionary(
        metadata=Metadata(studyKey="TEST"),
        forms=[Form(formKey="F1", formName="Form One")],
    )
    dest = tmp_path / "subdir" / "datadict.json"
    to_file(dd, dest)

    assert dest.exists()
    content = dest.read_text(encoding="utf-8")
    loaded = json.loads(content)
    assert loaded["forms"][0]["formKey"] == "F1"


def test_to_odm_xml_basic() -> None:
    """Test serializing DataDictionary to valid CDISC ODM 1.3 XML."""
    dd = DataDictionary(
        metadata=Metadata(
            studyKey="STUDY_001",
            extraAttributes={"studyName": "Phase 1 Trial", "studyDescription": "Dose escalation"},
        ),
        forms=[
            Form(
                formKey="DM",
                formName="Demographics",
                variables=[
                    Variable(
                        variableName="BRTHDAT",
                        label="Date of Birth",
                        variableType="Date",
                        sequence=1,
                        required="Yes",
                    ),
                    Variable(
                        variableName="SEX",
                        label="Sex",
                        variableType="Radio",
                        sequence=2,
                        required="Yes",
                        choices=[
                            Choice(choiceValue="M", choiceText="Male", position=1),
                            Choice(choiceValue="F", choiceText="Female", position=2),
                        ],
                    ),
                ],
            )
        ],
    )

    xml_str = to_odm_xml(dd, file_oid="TEST_FILE_01", creation_datetime="2026-11-16T12:00:00")
    assert 'xmlns="http://www.cdisc.org/ns/odm/v1.3"' in xml_str
    assert 'ODMVersion="1.3"' in xml_str
    assert 'FileOID="TEST_FILE_01"' in xml_str
    assert 'CreationDateTime="2026-11-16T12:00:00"' in xml_str
    assert '<Study OID="STUDY_001">' in xml_str
    assert "<StudyName>Phase 1 Trial</StudyName>" in xml_str
    assert '<FormDef OID="DM"' in xml_str
    assert '<ItemGroupRef ItemGroupOID="IG_DM"' in xml_str
    assert '<ItemGroupDef OID="IG_DM"' in xml_str
    assert '<ItemRef ItemOID="BRTHDAT"' in xml_str
    assert '<ItemDef OID="BRTHDAT" Name="BRTHDAT" DataType="date"' in xml_str
    assert '<ItemDef OID="SEX" Name="SEX" DataType="text"' in xml_str
    assert '<CodeList OID="CL_SEX"' in xml_str
    assert '<CodeListItem CodedValue="M"' in xml_str
    assert "<TranslatedText" in xml_str


def test_to_odm_xml_immutability() -> None:
    """Verify to_odm_xml does not mutate the input DataDictionary instance."""
    dd = DataDictionary(
        metadata=Metadata(studyKey="STUDY_IMMUTABLE"),
        forms=[
            Form(
                formKey="Z_FORM",
                variables=[
                    Variable(variableName="VAR_B", sequence=2),
                    Variable(variableName="VAR_A", sequence=1),
                ],
            ),
            Form(formKey="A_FORM", variables=[]),
        ],
    )

    dd_clone = copy.deepcopy(dd)
    _ = to_odm_xml(dd)

    # Forms and variables retain their original ordering and identity
    assert [f.formKey for f in dd.forms] == [f.formKey for f in dd_clone.forms]
    assert [v.variableName for v in dd.forms[0].variables] == [
        v.variableName for v in dd_clone.forms[0].variables
    ]
    assert dd == dd_clone


def test_to_odm_file(tmp_path: Path) -> None:
    """Test writing CDISC ODM XML to a file on disk."""
    dd = DataDictionary(
        metadata=Metadata(studyKey="STUDY_FILE_TEST"),
        forms=[Form(formKey="AE", formName="Adverse Events", variables=[])],
    )
    dest = tmp_path / "exports" / "study_odm.xml"
    to_odm_file(dd, dest, file_oid="TEST_FILE_WRITE")

    assert dest.exists()
    content = dest.read_text(encoding="utf-8")
    assert "<ODM" in content
    assert '<Study OID="STUDY_FILE_TEST">' in content


def test_odm_round_trip_fidelity() -> None:
    """Verify round-trip fidelity between load_from_cdisc_odm and to_odm_xml."""
    # 1. Load canonical test fixture
    dd_initial = load_from_cdisc_odm(SAMPLE_ODM_XML)

    # 2. Serialize to ODM XML
    xml_output = to_odm_xml(dd_initial)

    # 3. Reload from serialized ODM XML in strict mode
    dd_reloaded = load_from_cdisc_odm(xml_output, strict=True)

    # 4. Verify equivalent study schemas
    assert dd_reloaded.metadata.studyKey == dd_initial.metadata.studyKey
    assert len(dd_reloaded.forms) == len(dd_initial.forms)

    initial_forms = {f.formKey: f for f in dd_initial.forms}
    reloaded_forms = {f.formKey: f for f in dd_reloaded.forms}
    assert set(initial_forms.keys()) == set(reloaded_forms.keys())

    for key, f_init in initial_forms.items():
        f_reloaded = reloaded_forms[key]
        assert f_reloaded.formName == f_init.formName
        assert len(f_reloaded.variables) == len(f_init.variables)

        init_vars = {v.variableName: v for v in f_init.variables}
        reloaded_vars = {v.variableName: v for v in f_reloaded.variables}
        assert set(init_vars.keys()) == set(reloaded_vars.keys())

        for var_name, v_init in init_vars.items():
            v_reloaded = reloaded_vars[var_name]
            assert v_reloaded.label == v_init.label
            assert v_reloaded.variableType == v_init.variableType
            assert v_reloaded.required == v_init.required
            assert len(v_reloaded.choices) == len(v_init.choices)

            for c_init, c_reloaded in zip(v_init.choices, v_reloaded.choices):
                assert c_reloaded.choiceValue == c_init.choiceValue
                assert c_reloaded.choiceText == c_init.choiceText
                assert c_reloaded.position == c_init.position


def test_to_odm_xml_sdtm_attributes_emission() -> None:
    """Verify emission of SDTM attributes on ItemGroupDef and ItemDef elements."""
    dd = DataDictionary(
        metadata=Metadata(studyKey="STUDY_SDTM"),
        forms=[
            Form(
                formKey="DM",
                formName="Demographics",
                extraAttributes={"Domain": "DM", "SASDatasetName": "DM"},
                variables=[
                    Variable(
                        variableName="SUBJID",
                        label="Subject Identifier",
                        variableType="Text",
                        sequence=1,
                        extraAttributes={
                            "SDSVarName": "SUBJID",
                            "SASFieldName": "SUBJID",
                            "Origin": "CRF",
                            "Comment": "Subject Identifier",
                        },
                    ),
                    Variable(
                        variableName="AGE",
                        label="Age",
                        variableType="Integer",
                        sequence=2,
                        extraAttributes={
                            "SDSVarName": "AGE",
                            "SASFieldName": "AGE",
                            "Origin": "Assigned",
                            "Comment": "Age in years",
                        },
                    ),
                    Variable(
                        variableName="BLANK_SDTM",
                        label="Blank SDTM Attributes",
                        variableType="Text",
                        sequence=3,
                        extraAttributes={
                            "SDSVarName": "",
                            "SASFieldName": "   ",
                            "Origin": None,
                            "Comment": "",
                        },
                    ),
                ],
            )
        ],
    )

    xml_str = to_odm_xml(dd)
    root = fromstring(xml_str)
    ns = {"odm": "http://www.cdisc.org/ns/odm/v1.3"}

    # ItemGroupDef attributes
    ig_elem = root.find(".//odm:ItemGroupDef[@OID='IG_DM']", ns)
    assert ig_elem is not None
    assert ig_elem.attrib.get("Domain") == "DM"
    assert ig_elem.attrib.get("SASDatasetName") == "DM"

    # ItemDef attributes for SUBJID
    subjid_elem = root.find(".//odm:ItemDef[@OID='SUBJID']", ns)
    assert subjid_elem is not None
    assert subjid_elem.attrib.get("SDSVarName") == "SUBJID"
    assert subjid_elem.attrib.get("SASFieldName") == "SUBJID"
    assert subjid_elem.attrib.get("Origin") == "CRF"
    assert subjid_elem.attrib.get("Comment") == "Subject Identifier"

    # ItemDef attributes for AGE
    age_elem = root.find(".//odm:ItemDef[@OID='AGE']", ns)
    assert age_elem is not None
    assert age_elem.attrib.get("SDSVarName") == "AGE"
    assert age_elem.attrib.get("SASFieldName") == "AGE"
    assert age_elem.attrib.get("Origin") == "Assigned"
    assert age_elem.attrib.get("Comment") == "Age in years"

    # ItemDef for BLANK_SDTM: null, empty, and whitespace attributes must be omitted
    blank_elem = root.find(".//odm:ItemDef[@OID='BLANK_SDTM']", ns)
    assert blank_elem is not None
    assert "SDSVarName" not in blank_elem.attrib
    assert "SASFieldName" not in blank_elem.attrib
    assert "Origin" not in blank_elem.attrib
    assert "Comment" not in blank_elem.attrib


def test_to_odm_xml_sdtm_fallback_to_child_variables() -> None:
    """Verify fallback to child variables when form metadata lacks dataset attributes."""
    dd = DataDictionary(
        metadata=Metadata(studyKey="STUDY_FALLBACK"),
        forms=[
            Form(
                formKey="VS",
                formName="Vital Signs",
                extraAttributes={},
                variables=[
                    Variable(
                        variableName="SYSBP",
                        label="Systolic Blood Pressure",
                        variableType="Integer",
                        sequence=1,
                        extraAttributes={
                            "Domain": "VS",
                            "SASDatasetName": "VS",
                            "SDSVarName": "SYSBP",
                        },
                    )
                ],
            ),
            Form(
                formKey="EMPTY_FORM",
                formName="Form Without Variables",
                extraAttributes={"Domain": "   ", "SASDatasetName": ""},
                variables=[],
            ),
        ],
    )

    xml_str = to_odm_xml(dd)
    root = fromstring(xml_str)
    ns = {"odm": "http://www.cdisc.org/ns/odm/v1.3"}

    # VS ItemGroupDef should populate Domain and SASDatasetName from child variable
    vs_ig = root.find(".//odm:ItemGroupDef[@OID='IG_VS']", ns)
    assert vs_ig is not None
    assert vs_ig.attrib.get("Domain") == "VS"
    assert vs_ig.attrib.get("SASDatasetName") == "VS"

    # EMPTY_FORM ItemGroupDef should omit Domain and SASDatasetName cleanly
    empty_ig = root.find(".//odm:ItemGroupDef[@OID='IG_EMPTY_FORM']", ns)
    assert empty_ig is not None
    assert "Domain" not in empty_ig.attrib
    assert "SASDatasetName" not in empty_ig.attrib


def test_odm_round_trip_sdtm_preservation() -> None:
    """Verify round-trip preservation of all six SDTM attributes between loader and emitter."""
    sdtm_source_xml = """<?xml version="1.0" encoding="UTF-8"?>
<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3" ODMVersion="1.3" FileType="Snapshot" FileOID="SDTM_RT_01" CreationDateTime="2026-11-16T12:00:00">
  <Study OID="STUDY_SDTM_RT">
    <MetaDataVersion OID="MDV_001" Name="SDTM Round Trip Version">
      <FormDef OID="DM" Name="Demographics">
        <ItemGroupRef ItemGroupOID="IG_DM" OrderNumber="1"/>
      </FormDef>
      <ItemGroupDef OID="IG_DM" Name="Demographics Details" Domain="DM" SASDatasetName="DM">
        <ItemRef ItemOID="SUBJID" OrderNumber="1"/>
        <ItemRef ItemOID="AGE" OrderNumber="2"/>
      </ItemGroupDef>
      <ItemDef OID="SUBJID" Name="Subject ID" DataType="text"
               SDSVarName="SUBJID" SASFieldName="SUBJID" Origin="CRF" Comment="Subject Identifier"/>
      <ItemDef OID="AGE" Name="Age" DataType="integer"
               SDSVarName="AGE" SASFieldName="AGE" Origin="Assigned" Comment="Age in years"/>
    </MetaDataVersion>
  </Study>
</ODM>"""

    # 1. Load initial XML with strict=True
    dd_initial = load_from_cdisc_odm(sdtm_source_xml, strict=True)
    assert dd_initial.metadata.validationWarnings == []

    # 2. Serialize to ODM XML
    exported_xml = to_odm_xml(dd_initial)

    # 3. Reload exported XML with strict=True
    dd_reloaded = load_from_cdisc_odm(exported_xml, strict=True)
    assert dd_reloaded.metadata.validationWarnings == []

    # 4. Verify all six SDTM attributes preserved on reloaded model
    form_dm = next(f for f in dd_reloaded.forms if f.formKey == "DM")
    assert form_dm.extraAttributes.get("Domain") == "DM"
    assert form_dm.extraAttributes.get("SASDatasetName") == "DM"

    v_subjid = next(v for v in form_dm.variables if v.variableName == "SUBJID")
    assert v_subjid.extraAttributes.get("Domain") == "DM"
    assert v_subjid.extraAttributes.get("SASDatasetName") == "DM"
    assert v_subjid.extraAttributes.get("SDSVarName") == "SUBJID"
    assert v_subjid.extraAttributes.get("SASFieldName") == "SUBJID"
    assert v_subjid.extraAttributes.get("Origin") == "CRF"
    assert v_subjid.extraAttributes.get("Comment") == "Subject Identifier"

    v_age = next(v for v in form_dm.variables if v.variableName == "AGE")
    assert v_age.extraAttributes.get("Domain") == "DM"
    assert v_age.extraAttributes.get("SASDatasetName") == "DM"
    assert v_age.extraAttributes.get("SDSVarName") == "AGE"
    assert v_age.extraAttributes.get("SASFieldName") == "AGE"
    assert v_age.extraAttributes.get("Origin") == "Assigned"
    assert v_age.extraAttributes.get("Comment") == "Age in years"


def test_odm_round_trip_scoped_shared_variables_and_required_policy() -> None:
    """Round-tripping two Forms with distinct STATUS variables preserves definitions and Auto Query."""
    dd = DataDictionary(
        metadata=Metadata(studyKey="STUDY_SCOPED_STATUS"),
        forms=[
            Form(
                formKey="DM",
                formName="Demographics",
                extraAttributes={"Domain": "DM", "SASDatasetName": "DM"},
                variables=[
                    Variable(
                        variableName="STATUS",
                        label="Enrollment Status",
                        variableType="Radio",
                        sequence=1,
                        required="Auto Query",
                        choices=[
                            Choice(choiceValue="1", choiceText="Enrolled", position=1),
                            Choice(choiceValue="2", choiceText="Screen Failure", position=2),
                        ],
                        extraAttributes={
                            "Domain": "DM",
                            "SASDatasetName": "DM",
                            "SDSVarName": "DMSTAT",
                            "SASFieldName": "DMSTAT",
                            "Origin": "CRF",
                            "Comment": "Demographics enrollment status",
                        },
                    )
                ],
            ),
            Form(
                formKey="DV",
                formName="Protocol Deviations",
                extraAttributes={"Domain": "DV", "SASDatasetName": "DV"},
                variables=[
                    Variable(
                        variableName="STATUS",
                        label="Deviation Resolution Status",
                        variableType="Single Select",
                        sequence=1,
                        required="Yes",
                        choices=[
                            Choice(choiceValue="OPEN", choiceText="Open", position=1),
                            Choice(choiceValue="CLOSED", choiceText="Closed", position=2),
                        ],
                        extraAttributes={
                            "Domain": "DV",
                            "SASDatasetName": "DV",
                            "SDSVarName": "DVSTAT",
                            "SASFieldName": "DVSTAT",
                            "Origin": "Assigned",
                            "Comment": "Deviation workflow status",
                        },
                    )
                ],
            ),
        ],
    )

    xml_str = to_odm_xml(dd)
    root = fromstring(xml_str)
    ns = {
        "odm": "http://www.cdisc.org/ns/odm/v1.3",
        "imednet": "http://www.imednet.com/ns/odm/metadata",
    }

    # Scoped ItemDef and CodeList identifiers per Form
    assert root.find(".//odm:ItemDef[@OID='IT.DM.STATUS']", ns) is not None
    assert root.find(".//odm:ItemDef[@OID='IT.DV.STATUS']", ns) is not None
    assert root.find(".//odm:ItemDef[@OID='STATUS']", ns) is None
    assert root.find(".//odm:CodeList[@OID='CL.DM.STATUS']", ns) is not None
    assert root.find(".//odm:CodeList[@OID='CL.DV.STATUS']", ns) is not None

    # Vendor RequiredPolicy attribute preserved alongside ODM Mandatory="No"
    dm_ref = root.find(".//odm:ItemGroupDef[@OID='IG_DM']/odm:ItemRef[@ItemOID='IT.DM.STATUS']", ns)
    assert dm_ref is not None
    assert dm_ref.attrib.get("Mandatory") == "No"
    assert dm_ref.attrib.get("{http://www.imednet.com/ns/odm/metadata}RequiredPolicy") == (
        "Auto Query"
    )

    reloaded = load_from_cdisc_odm(xml_str, strict=True)
    assert reloaded.metadata.validationWarnings == []

    dm_form = next(f for f in reloaded.forms if f.formKey == "DM")
    dv_form = next(f for f in reloaded.forms if f.formKey == "DV")

    dm_status = dm_form.variables[0]
    assert dm_status.variableName == "STATUS"
    assert dm_status.label == "Enrollment Status"
    assert dm_status.variableType == "Radio"
    assert dm_status.required == "Auto Query"
    assert [(c.choiceValue, c.choiceText) for c in dm_status.choices] == [
        ("1", "Enrolled"),
        ("2", "Screen Failure"),
    ]
    assert dm_status.extraAttributes["Domain"] == "DM"
    assert dm_status.extraAttributes["SASDatasetName"] == "DM"
    assert dm_status.extraAttributes["SDSVarName"] == "DMSTAT"
    assert dm_status.extraAttributes["SASFieldName"] == "DMSTAT"
    assert dm_status.extraAttributes["Origin"] == "CRF"
    assert dm_status.extraAttributes["Comment"] == "Demographics enrollment status"

    dv_status = dv_form.variables[0]
    assert dv_status.variableName == "STATUS"
    assert dv_status.label == "Deviation Resolution Status"
    assert dv_status.variableType == "Single Select"
    assert dv_status.required == "Yes"
    assert [(c.choiceValue, c.choiceText) for c in dv_status.choices] == [
        ("OPEN", "Open"),
        ("CLOSED", "Closed"),
    ]
    assert dv_status.extraAttributes["Domain"] == "DV"
    assert dv_status.extraAttributes["SASDatasetName"] == "DV"
    assert dv_status.extraAttributes["SDSVarName"] == "DVSTAT"
    assert dv_status.extraAttributes["SASFieldName"] == "DVSTAT"
    assert dv_status.extraAttributes["Origin"] == "Assigned"
    assert dv_status.extraAttributes["Comment"] == "Deviation workflow status"


def test_to_odm_xml_retains_unprefixed_oids_for_unique_and_identical_shared_variables() -> None:
    """Unique or identical shared Variables retain unprefixed ItemDef and CodeList OIDs."""
    shared_choices = [
        Choice(choiceValue="Y", choiceText="Yes", position=1),
        Choice(choiceValue="N", choiceText="No", position=2),
    ]
    dd = DataDictionary(
        metadata=Metadata(studyKey="STUDY_UNPREFIXED"),
        forms=[
            Form(
                formKey="VS_BASE",
                formName="Baseline Vitals",
                variables=[
                    Variable(
                        variableName="PERF",
                        label="Was assessment performed?",
                        variableType="Radio",
                        sequence=1,
                        required="Yes",
                        choices=copy.deepcopy(shared_choices),
                    ),
                    Variable(
                        variableName="SUBJID",
                        label="Subject ID",
                        variableType="Text",
                        sequence=2,
                    ),
                ],
            ),
            Form(
                formKey="VS_WK4",
                formName="Week 4 Vitals",
                variables=[
                    Variable(
                        variableName="PERF",
                        label="Was assessment performed?",
                        variableType="Radio",
                        sequence=1,
                        required="Auto Query",
                        choices=copy.deepcopy(shared_choices),
                    ),
                ],
            ),
        ],
    )

    xml_str = to_odm_xml(dd)
    root = fromstring(xml_str)
    ns = {"odm": "http://www.cdisc.org/ns/odm/v1.3"}

    assert root.find(".//odm:ItemDef[@OID='PERF']", ns) is not None
    assert root.find(".//odm:ItemDef[@OID='SUBJID']", ns) is not None
    assert root.find(".//odm:CodeList[@OID='CL_PERF']", ns) is not None
    assert root.find(".//odm:ItemDef[@OID='IT.VS_BASE.PERF']", ns) is None
    assert root.find(".//odm:ItemDef[@OID='IT.VS_WK4.PERF']", ns) is None
    assert root.find(".//odm:CodeList[@OID='CL.VS_BASE.PERF']", ns) is None


def test_to_odm_xml_serializes_bounds_and_measurement_units() -> None:
    """Normalized bounds and units serialize into BasicDefinitions, MeasurementUnitRef, and RangeCheck."""
    dd = DataDictionary(
        metadata=Metadata(studyKey="STUDY_UNITS_BOUNDS"),
        forms=[
            Form(
                formKey="VS",
                formName="Vital Signs",
                variables=[
                    Variable(
                        variableName="SYSBP",
                        label="Systolic Blood Pressure",
                        variableType="Integer",
                        sequence=1,
                        precision=None,
                        extraAttributes={
                            "unit": "mmHg",
                            "textValidationMin": "70",
                            "textValidationMax": "250",
                        },
                    )
                ],
            )
        ],
    )

    xml_str = to_odm_xml(dd)
    assert "SignificantDigits" not in xml_str

    root = fromstring(xml_str)
    ns = {"odm": "http://www.cdisc.org/ns/odm/v1.3"}

    mu_elem = root.find(".//odm:BasicDefinitions/odm:MeasurementUnit[@OID='MU.mmHg']", ns)
    assert mu_elem is not None
    assert mu_elem.attrib.get("Name") == "mmHg"

    item_elem = root.find(".//odm:ItemDef[@OID='SYSBP']", ns)
    assert item_elem is not None
    mu_ref = item_elem.find("odm:MeasurementUnitRef", ns)
    assert mu_ref is not None
    assert mu_ref.attrib.get("MeasurementUnitOID") == "MU.mmHg"

    range_checks = item_elem.findall("odm:RangeCheck", ns)
    assert len(range_checks) == 2
    assert range_checks[0].attrib.get("Comparator") == "GE"
    assert range_checks[0].findtext("odm:CheckValue", namespaces=ns) == "70"
    assert range_checks[1].attrib.get("Comparator") == "LE"
    assert range_checks[1].findtext("odm:CheckValue", namespaces=ns) == "250"

    reloaded = load_from_cdisc_odm(xml_str, strict=True)
    reloaded_var = reloaded.forms[0].variables[0]
    assert reloaded_var.precision is None
    assert reloaded_var.extraAttributes["measurementUnits"] == [
        {"oid": "MU.mmHg", "name": "mmHg", "symbol": "mmHg"}
    ]
    assert reloaded_var.extraAttributes["rangeChecks"] == [
        {"comparator": "GE", "softHard": "Soft", "checkValue": "70"},
        {"comparator": "LE", "softHard": "Soft", "checkValue": "250"},
    ]


def test_odm_round_trip_scoped_and_raw_variable_name_collision() -> None:
    """Scoped AGE across F1/F2 and raw F1.AGE emit three distinct ItemDefs and round-trip cleanly."""
    dd = DataDictionary(
        metadata=Metadata(studyKey="STUDY_SCOPED_RAW_COLLISION"),
        forms=[
            Form(
                formKey="F1",
                formName="Form One",
                variables=[
                    Variable(
                        variableName="AGE",
                        label="Screening Age (Years)",
                        variableType="Integer",
                        sequence=1,
                        required="Yes",
                        choices=[
                            Choice(choiceValue="18", choiceText="Adult 18", position=1),
                        ],
                    ),
                    Variable(
                        variableName="F1.AGE",
                        label="Legacy Imported F1.AGE",
                        variableType="Text",
                        sequence=2,
                        required="Auto Query",
                        choices=[
                            Choice(choiceValue="RAW", choiceText="Raw Value", position=1),
                        ],
                    ),
                ],
            ),
            Form(
                formKey="F2",
                formName="Form Two",
                variables=[
                    Variable(
                        variableName="AGE",
                        label="Exact Follow-up Age",
                        variableType="Float",
                        precision="1",
                        sequence=1,
                        required="No",
                    ),
                ],
            ),
        ],
    )

    xml_str = to_odm_xml(dd)
    root = fromstring(xml_str)
    ns = {"odm": "http://www.cdisc.org/ns/odm/v1.3"}

    item_defs = root.findall(".//odm:ItemDef", ns)
    assert len(item_defs) == 3
    item_oids = [elem.attrib["OID"] for elem in item_defs]
    assert len(set(item_oids)) == 3

    f1_refs = root.findall(".//odm:ItemGroupDef[@OID='IG_F1']/odm:ItemRef", ns)
    assert len(f1_refs) == 2
    assert f1_refs[0].attrib["ItemOID"] != f1_refs[1].attrib["ItemOID"]

    codelists = root.findall(".//odm:CodeList", ns)
    assert len(codelists) == 2
    assert len({cl.attrib["OID"] for cl in codelists}) == 2

    reloaded = load_from_cdisc_odm(xml_str, strict=True)
    assert reloaded.metadata.validationWarnings == []

    forms_by_key = {f.formKey: f for f in reloaded.forms}
    f1_vars = {v.variableName: v for v in forms_by_key["F1"].variables}
    assert list(f1_vars.keys()) == ["AGE", "F1.AGE"]
    assert f1_vars["AGE"].label == "Screening Age (Years)"
    assert f1_vars["AGE"].variableType == "Integer"
    assert f1_vars["AGE"].required == "Yes"
    assert [(c.choiceValue, c.choiceText) for c in f1_vars["AGE"].choices] == [("18", "Adult 18")]

    assert f1_vars["F1.AGE"].label == "Legacy Imported F1.AGE"
    assert f1_vars["F1.AGE"].variableType == "Text"
    assert f1_vars["F1.AGE"].required == "Auto Query"
    assert [(c.choiceValue, c.choiceText) for c in f1_vars["F1.AGE"].choices] == [
        ("RAW", "Raw Value")
    ]

    f2_vars = {v.variableName: v for v in forms_by_key["F2"].variables}
    assert list(f2_vars.keys()) == ["AGE"]
    assert f2_vars["AGE"].label == "Exact Follow-up Age"
    assert f2_vars["AGE"].variableType == "Float"
    assert f2_vars["AGE"].precision == "1"


def test_odm_round_trip_multi_level_oid_disambiguation_and_shared_prefixed_raw_name() -> None:
    """Fallback indexed OIDs and shared prefixed raw names preserve all definitions across forms."""
    dd = DataDictionary(
        metadata=Metadata(studyKey="STUDY_MULTI_COLLISION"),
        forms=[
            Form(
                formKey="F0",
                formName="Form Zero",
                variables=[
                    Variable(
                        variableName="F1.AGE",
                        label="Shared Dotted F1.AGE",
                        variableType="Text",
                        sequence=1,
                    ),
                ],
            ),
            Form(
                formKey="F1",
                formName="Form One",
                variables=[
                    Variable(
                        variableName="AGE",
                        label="F1 Scoped Age",
                        variableType="Integer",
                        sequence=1,
                    ),
                    Variable(
                        variableName="F1.AGE",
                        label="Shared Dotted F1.AGE",
                        variableType="Text",
                        sequence=2,
                    ),
                    Variable(
                        variableName="IT.F1.AGE",
                        label="Raw IT.F1.AGE",
                        variableType="Date",
                        sequence=3,
                    ),
                ],
            ),
            Form(
                formKey="F2",
                formName="Form Two",
                variables=[
                    Variable(
                        variableName="AGE",
                        label="F2 Scoped Age",
                        variableType="Float",
                        sequence=1,
                    ),
                ],
            ),
        ],
    )

    xml_str = to_odm_xml(dd)
    root = fromstring(xml_str)
    ns = {"odm": "http://www.cdisc.org/ns/odm/v1.3"}

    item_defs = root.findall(".//odm:ItemDef", ns)
    assert len(item_defs) == 4
    assert len({elem.attrib["OID"] for elem in item_defs}) == 4

    reloaded = load_from_cdisc_odm(xml_str, strict=True)
    assert reloaded.metadata.validationWarnings == []
    forms_by_key = {f.formKey: f for f in reloaded.forms}

    assert [(v.variableName, v.label, v.variableType) for v in forms_by_key["F0"].variables] == [
        ("F1.AGE", "Shared Dotted F1.AGE", "Text"),
    ]
    assert [(v.variableName, v.label, v.variableType) for v in forms_by_key["F1"].variables] == [
        ("AGE", "F1 Scoped Age", "Integer"),
        ("F1.AGE", "Shared Dotted F1.AGE", "Text"),
        ("IT.F1.AGE", "Raw IT.F1.AGE", "Date"),
    ]
    assert [(v.variableName, v.label, v.variableType) for v in forms_by_key["F2"].variables] == [
        ("AGE", "F2 Scoped Age", "Float"),
    ]


def test_odm_round_trip_when_both_unprefixed_and_prefixed_raw_names_are_scoped() -> None:
    """When both AGE and F1.AGE have distinct definitions across forms, all 4 ItemDefs round-trip."""
    dd = DataDictionary(
        metadata=Metadata(studyKey="STUDY_DUAL_SCOPED_COLLISION"),
        forms=[
            Form(
                formKey="F1",
                formName="Form One",
                variables=[
                    Variable(
                        variableName="AGE",
                        label="F1 Age Integer",
                        variableType="Integer",
                        sequence=1,
                        extraAttributes={"SDSVarName": "AGE_F1"},
                    ),
                    Variable(
                        variableName="F1.AGE",
                        label="F1 Dotted Age Text",
                        variableType="Text",
                        sequence=2,
                        choices=[Choice(choiceValue="A", choiceText="Alpha", position=1)],
                    ),
                ],
            ),
            Form(
                formKey="F2",
                formName="Form Two",
                variables=[
                    Variable(
                        variableName="AGE",
                        label="F1 Age Integer",
                        variableType="Integer",
                        sequence=1,
                        extraAttributes={"SDSVarName": "AGE_F2"},
                    ),
                    Variable(
                        variableName="F1.AGE",
                        label="F2 Dotted Age Date",
                        variableType="Date",
                        sequence=2,
                    ),
                ],
            ),
        ],
    )

    xml_str = to_odm_xml(dd)
    root = fromstring(xml_str)
    ns = {"odm": "http://www.cdisc.org/ns/odm/v1.3"}

    item_defs = root.findall(".//odm:ItemDef", ns)
    assert len(item_defs) == 4
    item_oids = [elem.attrib["OID"] for elem in item_defs]
    assert len(set(item_oids)) == 4
    # Scoped OID for (F1, AGE) must not hijack the raw variable name F1.AGE
    assert "F1.AGE" not in item_oids

    reloaded = load_from_cdisc_odm(xml_str, strict=True)
    assert reloaded.metadata.validationWarnings == []
    forms_by_key = {f.formKey: f for f in reloaded.forms}

    assert [(v.variableName, v.label, v.variableType) for v in forms_by_key["F1"].variables] == [
        ("AGE", "F1 Age Integer", "Integer"),
        ("F1.AGE", "F1 Dotted Age Text", "Text"),
    ]
    assert forms_by_key["F1"].variables[0].extraAttributes["SDSVarName"] == "AGE_F1"
    assert [(c.choiceValue, c.choiceText) for c in forms_by_key["F1"].variables[1].choices] == [
        ("A", "Alpha")
    ]

    assert [(v.variableName, v.label, v.variableType) for v in forms_by_key["F2"].variables] == [
        ("AGE", "F1 Age Integer", "Integer"),
        ("F1.AGE", "F2 Dotted Age Date", "Date"),
    ]
    assert forms_by_key["F2"].variables[0].extraAttributes["SDSVarName"] == "AGE_F2"


def test_odm_round_trip_divergent_visdat_sex_comments_zero_diff() -> None:
    """Multi-Form Study with divergent VISDAT, SEX, and COMMENTS round-trips with zero diffs."""
    from imednet.datadict.diff import diff

    dd = DataDictionary(
        metadata=Metadata(
            studyKey="STUDY_DIVERGENT_MULTI",
            source="cdisc_odm",
            extraAttributes={
                "studyName": "STUDY_DIVERGENT_MULTI",
                "protocolName": "STUDY_DIVERGENT_MULTI",
            },
        ),
        forms=[
            Form(
                formKey="FOLLOWUP",
                formName="Follow-up Visit",
                formType="Subject",
                variables=[
                    Variable(
                        variableName="COMMENTS",
                        label="Extended Follow-up Clinical Notes",
                        variableType="Text",
                        sequence=3,
                        required="Auto Query",
                        format="500",
                    ),
                    Variable(
                        variableName="VISDAT",
                        label="Follow-up Visit Date",
                        variableType="Date",
                        sequence=1,
                        required="Auto Query",
                        format="DD-MMM-YYYY",
                        precision="Day",
                    ),
                    Variable(
                        variableName="SEX",
                        label="Administrative Sex Category",
                        variableType="Single Select",
                        sequence=2,
                        required="No",
                        choices=[
                            Choice(choiceValue="M", choiceText="Male", position=1),
                            Choice(choiceValue="F", choiceText="Female", position=2),
                            Choice(choiceValue="U", choiceText="Unknown", position=3),
                        ],
                    ),
                ],
            ),
            Form(
                formKey="SCREEN",
                formName="Screening Visit",
                formType="Subject",
                variables=[
                    Variable(
                        variableName="VISDAT",
                        label="Screening Visit Date",
                        variableType="Date",
                        sequence=1,
                        required="Yes",
                        format="YYYY-MM-DD",
                    ),
                    Variable(
                        variableName="SEX",
                        label="Biological Sex at Birth",
                        variableType="Radio",
                        sequence=2,
                        required="Yes",
                        choices=[
                            Choice(choiceValue="M", choiceText="Male", position=1),
                            Choice(choiceValue="F", choiceText="Female", position=2),
                        ],
                    ),
                    Variable(
                        variableName="COMMENTS",
                        label="Screening Notes",
                        variableType="Text",
                        sequence=3,
                        required="No",
                        format="200",
                    ),
                ],
            ),
        ],
    )

    dd_before = copy.deepcopy(dd)
    xml_str = to_odm_xml(dd, file_oid="DIV_001", creation_datetime="2026-11-19T12:00:00")
    assert dd == dd_before

    root = fromstring(xml_str)
    ns = {
        "odm": "http://www.cdisc.org/ns/odm/v1.3",
        "imednet": "http://www.imednet.com/ns/odm/metadata",
    }

    for fk in ("SCREEN", "FOLLOWUP"):
        for vn in ("VISDAT", "SEX", "COMMENTS"):
            item_elem = root.find(f".//odm:ItemDef[@OID='IT.{fk}.{vn}']", ns)
            assert item_elem is not None
            assert item_elem.attrib["Name"] == vn
        assert root.find(f".//odm:CodeList[@OID='CL.{fk}.SEX']", ns) is not None

    assert root.find(".//odm:ItemDef[@OID='VISDAT']", ns) is None
    assert root.find(".//odm:ItemDef[@OID='SEX']", ns) is None
    assert root.find(".//odm:ItemDef[@OID='COMMENTS']", ns) is None
    assert root.find(".//odm:CodeList[@OID='CL_SEX']", ns) is None

    fu_visdat_ref = root.find(
        ".//odm:ItemGroupDef[@OID='IG_FOLLOWUP']/odm:ItemRef[@ItemOID='IT.FOLLOWUP.VISDAT']", ns
    )
    assert fu_visdat_ref is not None
    assert fu_visdat_ref.attrib["Mandatory"] == "No"
    assert fu_visdat_ref.attrib["{http://www.imednet.com/ns/odm/metadata}RequiredPolicy"] == (
        "Auto Query"
    )
    assert 'imednet:RequiredPolicy="Auto Query"' in xml_str

    reloaded = load_from_cdisc_odm(xml_str, strict=True)
    assert reloaded.metadata.validationWarnings == []

    report = diff(dd, reloaded)
    assert not report.has_changes, report.to_text()
    assert report.items == []


def test_to_odm_xml_shares_identical_sex_and_codelist_across_forms() -> None:
    """Identical SEX Variables across Forms emit one <ItemDef OID='SEX'> and one <CodeList OID='CL_SEX'>."""
    from imednet.datadict.diff import diff

    sex_choices = [
        Choice(choiceValue="M", choiceText="Male", position=1),
        Choice(choiceValue="F", choiceText="Female", position=2),
    ]
    dd = DataDictionary(
        metadata=Metadata(
            studyKey="STUDY_SHARED_SEX",
            source="cdisc_odm",
            extraAttributes={
                "studyName": "STUDY_SHARED_SEX",
                "protocolName": "STUDY_SHARED_SEX",
            },
        ),
        forms=[
            Form(
                formKey="DM",
                formName="Demographics",
                variables=[
                    Variable(
                        variableName="SEX",
                        label="Sex",
                        variableType="Radio",
                        sequence=1,
                        required="Yes",
                        choices=copy.deepcopy(sex_choices),
                    )
                ],
            ),
            Form(
                formKey="SCREEN",
                formName="Screening",
                variables=[
                    Variable(
                        variableName="SEX",
                        label="Sex",
                        variableType="Radio",
                        sequence=1,
                        required="Auto Query",
                        choices=copy.deepcopy(sex_choices),
                    )
                ],
            ),
        ],
    )

    xml_str = to_odm_xml(dd)
    root = fromstring(xml_str)
    ns = {"odm": "http://www.cdisc.org/ns/odm/v1.3"}

    item_defs = root.findall(".//odm:ItemDef", ns)
    assert len(item_defs) == 1
    assert item_defs[0].attrib["OID"] == "SEX"
    assert item_defs[0].attrib["Name"] == "SEX"

    codelists = root.findall(".//odm:CodeList", ns)
    assert len(codelists) == 1
    assert codelists[0].attrib["OID"] == "CL_SEX"

    reloaded = load_from_cdisc_odm(xml_str, strict=True)
    assert reloaded.metadata.validationWarnings == []
    assert not diff(dd, reloaded).has_changes


def test_to_odm_xml_shares_codelist_when_only_item_attributes_diverge() -> None:
    """Divergent SEX ItemDefs with identical choices share a single <CodeList OID='CL_SEX'>."""
    from imednet.datadict.diff import diff

    sex_choices = [
        Choice(choiceValue="M", choiceText="Male", position=1),
        Choice(choiceValue="F", choiceText="Female", position=2),
    ]
    dd = DataDictionary(
        metadata=Metadata(
            studyKey="STUDY_SHARED_CODELIST",
            source="cdisc_odm",
            extraAttributes={
                "studyName": "STUDY_SHARED_CODELIST",
                "protocolName": "STUDY_SHARED_CODELIST",
            },
        ),
        forms=[
            Form(
                formKey="DM",
                formName="Demographics",
                variables=[
                    Variable(
                        variableName="SEX",
                        label="Biological Sex at Birth",
                        variableType="Radio",
                        sequence=1,
                        required="Yes",
                        choices=copy.deepcopy(sex_choices),
                    )
                ],
            ),
            Form(
                formKey="SV",
                formName="Subject Visit",
                variables=[
                    Variable(
                        variableName="SEX",
                        label="Participant Reported Sex",
                        variableType="Single Select",
                        sequence=1,
                        required="Conditional",
                        choices=copy.deepcopy(sex_choices),
                    )
                ],
            ),
        ],
    )

    xml_str = to_odm_xml(dd)
    root = fromstring(xml_str)
    ns = {"odm": "http://www.cdisc.org/ns/odm/v1.3"}

    dm_item = root.find(".//odm:ItemDef[@OID='IT.DM.SEX']", ns)
    sv_item = root.find(".//odm:ItemDef[@OID='IT.SV.SEX']", ns)
    assert dm_item is not None and dm_item.attrib["Name"] == "SEX"
    assert sv_item is not None and sv_item.attrib["Name"] == "SEX"

    codelists = root.findall(".//odm:CodeList", ns)
    assert len(codelists) == 1
    assert codelists[0].attrib["OID"] == "CL_SEX"
    assert dm_item.find("odm:CodeListRef", ns).attrib["CodeListOID"] == "CL_SEX"  # type: ignore[union-attr]
    assert sv_item.find("odm:CodeListRef", ns).attrib["CodeListOID"] == "CL_SEX"  # type: ignore[union-attr]

    reloaded = load_from_cdisc_odm(xml_str, strict=True)
    assert reloaded.metadata.validationWarnings == []
    assert not diff(dd, reloaded).has_changes


def test_odm_13_full_fidelity_round_trip_types_rules_form_ids_and_metadata() -> None:
    """to_odm_xml and load_from_cdisc_odm round-trip formIds, all types, 5 CSV rule types, and ODM 1.3 attributes."""
    import io

    from imednet.datadict import BusinessLogicRule, parse_logic_xml
    from imednet.datadict.diff import diff
    from imednet.datadict.schema import get_schema, validate

    dd = DataDictionary(
        metadata=Metadata(
            studyKey="ODM_FIDELITY_01",
            source="cdisc_odm",
            extraAttributes={
                "studyName": "ODM Fidelity Study",
                "protocolName": "PROTO-ODM-01",
                "roleCodeLists": [
                    {
                        "oid": "CL_ROLE_STD",
                        "name": "Standard Roles",
                        "dataType": "text",
                        "items": [
                            {
                                "choiceValue": "IDENTIFIER",
                                "choiceText": "Subject Identifier",
                                "position": 1,
                            },
                            {
                                "choiceValue": "TIMING",
                                "choiceText": "Timing Variable",
                                "position": 2,
                            },
                        ],
                    }
                ],
            },
        ),
        forms=[
            Form(
                formKey="DM",
                formName="Demographics",
                formId=10101,
                formType="Subject",
                extraAttributes={
                    "Purpose": "Tabulation",
                },
                variables=[
                    Variable(
                        variableName="SUBJID",
                        label="Subject ID",
                        variableType="Text",
                        sequence=1,
                        required="Yes",
                        extraAttributes={
                            "Role": "IDENTIFIER",
                            "RoleCodeListOID": "CL_ROLE_STD",
                            "Origin": "CRF",
                            "originSource": "Investigator",
                            "originDescription": "Recorded on screening form",
                        },
                    ),
                    Variable(
                        variableName="BMI_CALC",
                        label="Calculated BMI",
                        variableType="Calculation",
                        precision="2",
                        sequence=2,
                        required="No",
                        extraAttributes={"Origin": "Derived"},
                    ),
                    Variable(
                        variableName="PAIN_SLIDER",
                        label="Pain VAS Slider",
                        variableType="Slider",
                        sequence=3,
                        required="No",
                    ),
                    Variable(
                        variableName="CONSENT_PDF",
                        label="Signed Consent Upload",
                        variableType="File",
                        sequence=4,
                        required="No",
                    ),
                    Variable(
                        variableName="SECT_HDR",
                        label="Section Instructions",
                        variableType="Descriptive",
                        sequence=5,
                        required="No",
                    ),
                    Variable(
                        variableName="ONSET_PARTIAL",
                        label="Partial Onset Date",
                        variableType="Date/Time Precision",
                        sequence=6,
                        required="No",
                        extraAttributes={"odmDataType": "partialDate"},
                    ),
                ],
                businessLogic=[
                    BusinessLogicRule(
                        id="R_FORM_1",
                        name="Form Edit Check",
                        type="Form",
                        status="Active",
                        form="DM",
                        sequence=1,
                        extraAttributes={
                            "description": "Pain slider high check",
                            "targetVariables": ["PAIN_SLIDER"],
                        },
                        logic=parse_logic_xml(
                            "<rule><conditions><condition><variable>PAIN_SLIDER</variable>"
                            "<operator>&gt;</operator><value>8</value></condition></conditions></rule>"
                        ),
                    ),
                    BusinessLogicRule(
                        id="R_WF_1",
                        name="Workflow Trigger",
                        type="Workflow",
                        status="Active",
                        form="DM",
                        sequence=2,
                        extraAttributes={"description": "Route high BMI"},
                        logic=parse_logic_xml(
                            "<rule><conditions><condition><variable>BMI_CALC</variable>"
                            "<operator>&gt;=</operator><value>35</value></condition></conditions></rule>"
                        ),
                    ),
                    BusinessLogicRule(
                        id="R_QRY_1",
                        name="Auto Query Rule",
                        type="Query",
                        status="Inactive",
                        form="DM",
                        sequence=3,
                        extraAttributes={"description": "Missing consent upload check"},
                        logic=parse_logic_xml(
                            "<rule><conditions><condition><variable>CONSENT_PDF</variable>"
                            "<operator>==</operator><value/></condition></conditions></rule>"
                        ),
                    ),
                    BusinessLogicRule(
                        id="R_APPR_1",
                        name="Medical Monitor Approval",
                        type="Approval",
                        status="Active",
                        form="DM",
                        sequence=4,
                        extraAttributes={
                            "description": "Requires approval",
                            "rawLogic": "PAIN_SLIDER > 9",
                        },
                    ),
                    BusinessLogicRule(
                        id="R_REQ_1",
                        name="Conditional Required Rule",
                        type="Required",
                        status="Active",
                        form="DM",
                        sequence=5,
                        extraAttributes={
                            "description": "Require partial date when pain > 5",
                            "targetVariables": ["ONSET_PARTIAL"],
                        },
                    ),
                ],
            ),
            Form(
                formKey="AE",
                formName="Adverse Events",
                formId="FRM_AE_CUSTOM",
                formType="Subject",
                extraAttributes={
                    "collectionExceptionConditionOid": "COND.IG_AE_ACTIVE",
                    "Purpose": "Analysis",
                    "repeating": "Yes",
                },
                variables=[
                    Variable(
                        variableName="AESTDTC",
                        label="AE Start Partial Date",
                        variableType="Text",
                        sequence=1,
                        required="No",
                        extraAttributes={"odmDataType": "partialDate"},
                    )
                ],
                businessLogic=[
                    BusinessLogicRule(
                        id="COND.IG_AE_ACTIVE",
                        name="AE Collection Condition",
                        type="Form",
                        status="Active",
                        form="AE",
                        sequence=1,
                        logic={
                            "odmElement": "ConditionDef",
                            "description": "Collect AE when enrolled",
                            "formalExpressions": [
                                {"context": "XPath", "expression": "../DM/ENROLLED = 'Y'"}
                            ],
                        },
                        extraAttributes={
                            "odmElement": "ConditionDef",
                            "description": "Collect AE when enrolled",
                        },
                    )
                ],
            ),
        ],
        unassignedBusinessLogic=[
            BusinessLogicRule(
                id="R_CROSS_UNASSIGNED",
                name="Cross-Form Timing Rule",
                type="Query",
                status="Active",
                form=None,
                sequence=7,
                extraAttributes={"description": "Cross form check"},
                logic=parse_logic_xml(
                    "<rule><conditions><condition><variable>AE.AESTDTC</variable>"
                    "<operator>&lt;</operator><compareVariable>DM.ONSET_PARTIAL</compareVariable>"
                    "</condition></conditions></rule>"
                ),
            )
        ],
    )

    xml_str = to_odm_xml(dd)
    root = fromstring(xml_str)
    ns = {
        "odm": "http://www.cdisc.org/ns/odm/v1.3",
        "imednet": "http://www.imednet.com/ns/odm/metadata",
    }

    # Verify standard ODM 1.3 child ordering in MetaDataVersion (ConditionDef before MethodDef)
    mdv = root.find(".//odm:MetaDataVersion", ns)
    assert mdv is not None
    mdv_tags = [elem.tag.split("}", 1)[-1] for elem in list(mdv)]
    if "ConditionDef" in mdv_tags and "MethodDef" in mdv_tags:
        assert max(i for i, t in enumerate(mdv_tags) if t == "ConditionDef") < min(
            i for i, t in enumerate(mdv_tags) if t == "MethodDef"
        )

    # Verify ItemGroupRef CollectionExceptionConditionOID, Purpose, partialDate, Origin, RoleCodeListOID
    ae_ig_ref = root.find(".//odm:FormDef[@OID='AE']/odm:ItemGroupRef", ns)
    assert ae_ig_ref is not None
    assert ae_ig_ref.attrib.get("CollectionExceptionConditionOID") == "COND.IG_AE_ACTIVE"

    dm_form_def = root.find(".//odm:FormDef[@OID='DM']", ns)
    assert dm_form_def is not None
    assert dm_form_def.attrib.get("{http://www.imednet.com/ns/odm/metadata}FormId") == "10101"

    dm_ig = root.find(".//odm:ItemGroupDef[@OID='IG_DM']", ns)
    assert dm_ig is not None
    assert dm_ig.attrib.get("Purpose") == "Tabulation"

    subjid_ref = root.find(".//odm:ItemGroupDef[@OID='IG_DM']/odm:ItemRef[@ItemOID='SUBJID']", ns)
    assert subjid_ref is not None
    assert subjid_ref.attrib.get("Role") == "IDENTIFIER"
    assert subjid_ref.attrib.get("RoleCodeListOID") == "CL_ROLE_STD"

    subjid_item = root.find(".//odm:ItemDef[@OID='SUBJID']", ns)
    assert subjid_item is not None
    origin_el = subjid_item.find("odm:Origin", ns)
    assert origin_el is not None
    assert origin_el.attrib.get("Type") == "CRF"
    assert origin_el.attrib.get("Source") == "Investigator"

    bmi_item = root.find(".//odm:ItemDef[@OID='BMI_CALC']", ns)
    assert bmi_item is not None
    assert bmi_item.attrib.get("Origin") == "Derived"

    partial_item = root.find(".//odm:ItemDef[@OID='ONSET_PARTIAL']", ns)
    assert partial_item is not None
    assert partial_item.attrib.get("DataType") == "partialDate"

    # Reload via io.StringIO and verify zero degradations, zero dropped rules, matching formIds
    reloaded = load_from_cdisc_odm(io.StringIO(xml_str), strict=True)
    assert reloaded.metadata.validationWarnings == []
    assert validate(reloaded, schema=get_schema()) == []

    reloaded_dm = reloaded.form_for_key("DM")
    reloaded_ae = reloaded.form_for_key("AE")
    assert reloaded_dm is not None and reloaded_dm.formId == 10101
    assert reloaded_ae is not None and reloaded_ae.formId == "FRM_AE_CUSTOM"
    assert reloaded_dm.extraAttributes.get("Purpose") == "Tabulation"
    assert reloaded_ae.extraAttributes.get("collectionExceptionConditionOid") == "COND.IG_AE_ACTIVE"

    dm_var_types = {v.variableName: v.variableType for v in reloaded_dm.variables}
    assert dm_var_types == {
        "SUBJID": "Text",
        "BMI_CALC": "Calculation",
        "PAIN_SLIDER": "Slider",
        "CONSENT_PDF": "File",
        "SECT_HDR": "Descriptive",
        "ONSET_PARTIAL": "DateTime",
    }
    reloaded_subjid = next(v for v in reloaded_dm.variables if v.variableName == "SUBJID")
    assert reloaded_subjid.extraAttributes.get("Role") == "IDENTIFIER"
    assert reloaded_subjid.extraAttributes.get("RoleCodeListOID") == "CL_ROLE_STD"
    assert reloaded_subjid.extraAttributes.get("Origin") == "CRF"
    assert reloaded_subjid.extraAttributes.get("originSource") == "Investigator"
    assert reloaded_subjid.extraAttributes.get("originDescription") == "Recorded on screening form"
    reloaded_bmi = next(v for v in reloaded_dm.variables if v.variableName == "BMI_CALC")
    assert reloaded_bmi.extraAttributes.get("Origin") == "Derived"

    assert [r.type for r in reloaded_dm.businessLogic] == [
        "Form",
        "Workflow",
        "Query",
        "Approval",
        "Required",
    ]
    assert [r.id for r in reloaded.unassignedBusinessLogic] == ["R_CROSS_UNASSIGNED"]

    report_no_raw = diff(
        dd,
        load_from_cdisc_odm(io.StringIO(xml_str), strict=True, no_raw_xml=True),
    )
    assert not report_no_raw.has_changes, f"Unexpected diff changes: {report_no_raw}"

    reloaded_twice = load_from_cdisc_odm(io.StringIO(to_odm_xml(reloaded)), strict=True)
    report_idempotent = diff(reloaded, reloaded_twice)
    assert not report_idempotent.has_changes, f"Unexpected idempotent diff: {report_idempotent}"


def test_emit_booleans_and_native_rules_without_description_or_context_pass_xsd() -> None:
    """Boolean Repeating/Mandatory/IsReferenceData and native rules omitting description/context emit valid ODM XML."""
    from imednet.datadict import BusinessLogicRule
    from imednet.datadict.cdisc_builders import validate_odm_xml

    dd = DataDictionary(
        metadata=Metadata(
            studyKey="BOOL_RULES_01",
            source="cdisc_odm",
            extraAttributes={
                "studyName": "Boolean & Rule Defaults Study",
                "protocolName": "PROTO-BOOL-01",
                "protocol": {
                    "studyEventRefs": [
                        {"studyEventOid": "SE.SCREEN", "orderNumber": 1, "mandatory": True},
                        {"studyEventOid": "SE.FOLLOWUP", "orderNumber": 2, "mandatory": False},
                    ]
                },
                "visits": [
                    {
                        "oid": "SE.SCREEN",
                        "name": "Screening",
                        "repeating": False,
                        "type": "Scheduled",
                        "forms": [{"formOid": "DM", "orderNumber": 1, "mandatory": True}],
                    },
                    {
                        "oid": "SE.FOLLOWUP",
                        "name": "Follow-Up",
                        "repeating": True,
                        "type": "Scheduled",
                        "forms": [{"formOid": "AE", "orderNumber": 1, "mandatory": False}],
                    },
                ],
            },
        ),
        forms=[
            Form(
                formKey="DM",
                formName="Demographics",
                extraAttributes={"repeating": False, "isReferenceData": False},
                variables=[
                    Variable(
                        variableName="AGE",
                        label="Age",
                        variableType="Integer",
                        sequence=1,
                        required="Yes",
                    )
                ],
                businessLogic=[
                    BusinessLogicRule(
                        id="COND.ADULT",
                        name="Adult Check",
                        type="Form",
                        status="Active",
                        form="DM",
                        sequence=1,
                        logic={
                            "odmElement": "ConditionDef",
                            "formalExpressions": [{"expression": "../DM/AGE >= 18"}],
                            "aliases": [{"name": "ADULT_COND"}],
                        },
                        extraAttributes={"odmElement": "ConditionDef"},
                    )
                ],
            ),
            Form(
                formKey="AE",
                formName="Adverse Events",
                extraAttributes={
                    "repeating": True,
                    "isReferenceData": True,
                    "collectionExceptionConditionOid": "COND.ADULT",
                },
                variables=[
                    Variable(
                        variableName="AESCORE",
                        label="AE Score",
                        variableType="Float",
                        sequence=1,
                        required="No",
                        extraAttributes={"methodOid": "METH.SCORE"},
                    )
                ],
                businessLogic=[
                    BusinessLogicRule(
                        id="METH.SCORE",
                        name="",
                        type="Form",
                        status="Active",
                        form="AE",
                        sequence=1,
                        logic={
                            "odmElement": "MethodDef",
                            "methodType": "Computation",
                            "formalExpressions": [{"context": "", "expression": "1 + 1"}],
                        },
                        extraAttributes={"odmElement": "MethodDef"},
                    )
                ],
            ),
        ],
    )

    xml_str = to_odm_xml(dd)
    assert validate_odm_xml(xml_str) == []
    assert 'Mandatory="True"' not in xml_str
    assert 'Mandatory="False"' not in xml_str
    assert 'Repeating="True"' not in xml_str
    assert 'Repeating="False"' not in xml_str
    assert 'IsReferenceData="True"' not in xml_str
    assert 'IsReferenceData="False"' not in xml_str

    root = fromstring(xml_str)
    ns = {"odm": "http://www.cdisc.org/ns/odm/v1.3"}
    cond_el = root.find(".//odm:ConditionDef[@OID='COND.ADULT']", ns)
    assert cond_el is not None
    cond_desc = cond_el.find("odm:Description/odm:TranslatedText", ns)
    assert cond_desc is not None and cond_desc.text == "Adult Check"
    cond_fe = cond_el.find("odm:FormalExpression", ns)
    assert cond_fe is not None and cond_fe.attrib["Context"] == "XPath"
    cond_alias = cond_el.find("odm:Alias", ns)
    assert cond_alias is not None and cond_alias.attrib["Context"] == "CDISC"

    meth_el = root.find(".//odm:MethodDef[@OID='METH.SCORE']", ns)
    assert meth_el is not None
    meth_desc = meth_el.find("odm:Description/odm:TranslatedText", ns)
    assert meth_desc is not None and meth_desc.text == "METH.SCORE"
    meth_fe = meth_el.find("odm:FormalExpression", ns)
    assert meth_fe is not None and meth_fe.attrib["Context"] == "XPath"

    reloaded = load_from_cdisc_odm(xml_str, strict=True)
    assert reloaded.metadata.validationWarnings == []


def test_write_odm_xml_stream_spools_subject_stream_and_emits_only_referenced_defs() -> None:
    """write_odm_xml_stream spools single-pass subject_stream to emit referenced StudyEventDef and Flag CodeList before <Study>."""
    import io
    from collections.abc import Iterator

    from imednet.datadict.cdisc_builders import validate_odm_xml
    from imednet.datadict.exchange import (
        OdmAdminData,
        OdmAnnotation,
        OdmArchive,
        OdmClinicalData,
        OdmFlag,
        OdmFormData,
        OdmItemData,
        OdmItemGroupData,
        OdmLocation,
        OdmStudyEventData,
        OdmSubjectData,
        OdmUser,
    )

    dd = DataDictionary(
        metadata=Metadata(studyKey="STREAM_STUDY", source="cdisc_odm"),
        forms=[
            Form(
                formKey="AE",
                formName="Adverse Events",
                variables=[
                    Variable(
                        variableName="AETERM",
                        label="AE Term",
                        variableType="Text",
                        sequence=1,
                    ),
                    Variable(
                        variableName="PATNAME",
                        label="Patient Legal Name",
                        variableType="Text",
                        sequence=2,
                    ),
                ],
            )
        ],
    )
    # Archive pre-populates an unreferenced clinical subject event/flag that subject_stream overrides
    stale_clin = OdmClinicalData(
        studyOID="STREAM_STUDY",
        metaDataVersionOID="MDV.STREAM",
        subjects=(
            OdmSubjectData(
                subjectKey="STALE-SUBJ",
                studyEvents=(
                    OdmStudyEventData(
                        studyEventOID="SE.STALE_UNREFERENCED",
                        forms=(
                            OdmFormData(
                                formOID="AE",
                                itemGroups=(
                                    OdmItemGroupData(
                                        itemGroupOID="IG_AE",
                                        items=(OdmItemData(itemOID="AETERM", value="Old"),),
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
                annotations=(
                    OdmAnnotation(
                        seqNum=1,
                        id="ANN_STALE",
                        comment="Stale",
                        flags=(
                            OdmFlag(
                                flagValue="Stale",
                                flagValueCodeListOID="CL.STALE_UNREFERENCED",
                            ),
                        ),
                    ),
                ),
            ),
        ),
    )
    archive = OdmArchive(
        fileOID="OID.STREAM.01",
        creationDateTime="2026-03-15T12:00:00Z",
        metaDataVersionOID="MDV.STREAM",
        dataDictionary=dd,
        adminData=(
            OdmAdminData(
                studyOID="STREAM_STUDY",
                users=(OdmUser(oid="USR.SYS", fullName="System"),),
                locations=(OdmLocation(oid="LOC.SITE1", name="Site 1"),),
            ),
        ),
        clinicalData=(stale_clin,),
    )

    consumed_once = False

    def _single_pass_subjects() -> Iterator[OdmSubjectData]:
        nonlocal consumed_once
        assert not consumed_once, "subject_stream must only be consumed once"
        consumed_once = True
        yield OdmSubjectData(
            subjectKey="SUBJ-001",
            siteLocationOID="LOC.SITE1",
            forms=(
                OdmFormData(
                    formOID="AE",
                    itemGroups=(
                        OdmItemGroupData(
                            itemGroupOID="IG_AE",
                            itemGroupRepeatKey="1",
                            items=(
                                OdmItemData(itemOID="AETERM", value="Headache"),
                                OdmItemData(itemOID="PATNAME", value="Alice Stream"),
                            ),
                        ),
                    ),
                ),
            ),
            annotations=(
                OdmAnnotation(
                    seqNum=1,
                    id="ANN_STREAM_1",
                    comment="Check patient Alice Stream",
                    flags=(
                        OdmFlag(
                            flagValue="Open",
                            flagValueCodeListOID="CL.IMEDNET_QUERY_STATUS",
                        ),
                    ),
                ),
            ),
        )

    out = io.StringIO()
    write_odm_xml_stream(archive, out, subject_stream=_single_pass_subjects())
    xml_out = out.getvalue()

    assert consumed_once
    assert validate_odm_xml(xml_out) == []
    assert "Alice Stream" not in xml_out
    assert "***MASKED***" in xml_out

    root = fromstring(xml_out)
    ns = {"odm": "http://www.cdisc.org/ns/odm/v1.3"}
    se_oids = {el.attrib["OID"] for el in root.findall(".//odm:StudyEventDef", ns)}
    cl_oids = {el.attrib["OID"] for el in root.findall(".//odm:CodeList", ns)}
    assert se_oids == {"SE.UNSCHEDULED"}
    assert "SE.STALE_UNREFERENCED" not in se_oids
    assert cl_oids == {"CL.IMEDNET_QUERY_STATUS"}
    assert "CL.STALE_UNREFERENCED" not in cl_oids

    reloaded = load_odm_archive(xml_out, strict=True)
    assert len(reloaded.clinical_data[0].subjects) == 1
    assert reloaded.clinical_data[0].subjects[0].subject_key == "SUBJ-001"


def test_odm_emitters_enforce_default_xsd_gate_before_committing_output(tmp_path: Path) -> None:
    """to_odm_xml, to_odm_file, and write_odm_xml_stream raise ValueError before writing output when XSD validation fails."""
    import io

    from imednet.datadict.exchange import OdmArchive

    dd = DataDictionary(
        metadata=Metadata(studyKey="GATE_STUDY", source="cdisc_odm"),
        forms=[Form(formKey="DM", formName="Demographics", variables=[])],
    )

    with pytest.raises(ValueError, match="XSD validation"):
        to_odm_xml(dd, file_type="InvalidType")

    # Non-existent file must not be created on XSD failure
    new_target = tmp_path / "should_not_exist.xml"
    with pytest.raises(ValueError, match="XSD validation"):
        to_odm_file(dd, new_target, file_type="InvalidType")
    assert not new_target.exists()

    # Existing file must keep prior content untouched on XSD failure
    existing_target = tmp_path / "existing.xml"
    existing_target.write_text("<prior/>", encoding="utf-8")
    bad_archive = OdmArchive(
        fileOID="OID.BAD",
        creationDateTime="03-15-2026",
        metaDataVersionOID="MDV.1",
        dataDictionary=dd,
    )
    with pytest.raises(ValueError, match="XSD validation"):
        write_odm_xml_stream(bad_archive, existing_target)
    assert existing_target.read_text(encoding="utf-8") == "<prior/>"

    # Stream handles (StringIO and BytesIO) must remain untouched when validation fails
    str_buf = io.StringIO()
    with pytest.raises(ValueError, match="XSD validation"):
        write_odm_xml_stream(dd, str_buf, file_type="InvalidType")
    assert str_buf.getvalue() == ""

    bin_buf = io.BytesIO()
    with pytest.raises(ValueError, match="XSD validation"):
        write_odm_xml_stream(dd, bin_buf, file_type="InvalidType")
    assert bin_buf.getvalue() == b""

    # Explicit validate_xsd=False bypasses XSD gate when requested
    raw_unvalidated = to_odm_xml(dd, file_type="InvalidType", validate_xsd=False)
    assert 'FileType="InvalidType"' in raw_unvalidated


def test_write_odm_xml_stream_resolves_forward_pool_idrefs_and_masks_phi() -> None:
    """write_odm_xml_stream resolves forward AuditRecordID, SignatureID, and AnnotationID pool refs in both in-memory and streamed modes."""
    import io

    from imednet.datadict.cdisc_builders import validate_odm_xml
    from imednet.datadict.exchange import (
        OdmAdminData,
        OdmAnnotation,
        OdmArchive,
        OdmAuditRecord,
        OdmClinicalData,
        OdmFormData,
        OdmItemData,
        OdmItemGroupData,
        OdmLocation,
        OdmSignature,
        OdmSignatureDef,
        OdmStudyEventData,
        OdmSubjectData,
        OdmUser,
    )

    dd = DataDictionary(
        metadata=Metadata(studyKey="POOL_STUDY", source="cdisc_odm"),
        forms=[
            Form(
                formKey="AE",
                formName="Adverse Events",
                variables=[
                    Variable(
                        variableName="AETERM",
                        label="AE Term",
                        variableType="Text",
                        sequence=1,
                    ),
                    Variable(
                        variableName="PATNAME",
                        label="Patient Legal Name",
                        variableType="Text",
                        sequence=2,
                    ),
                ],
            )
        ],
    )
    subject = OdmSubjectData(
        subjectKey="SUBJ-001",
        siteLocationOID="LOC.1",
        signatureID="SIG_SUBJ",
        studyEvents=(
            OdmStudyEventData(
                studyEventOID="SE.VISIT1",
                signatureID="SIG_SE",
                forms=(
                    OdmFormData(
                        formOID="AE",
                        signatureID="SIG_FORM",
                        itemGroups=(
                            OdmItemGroupData(
                                itemGroupOID="IG_AE",
                                itemGroupRepeatKey="1",
                                signatureID="SIG_IG",
                                items=(
                                    OdmItemData(
                                        itemOID="AETERM",
                                        value="Headache",
                                        auditRecordID="AR_POOL_1",
                                        signatureID="SIG_ITEM",
                                        annotationID="ANN_POOL_1",
                                    ),
                                    OdmItemData(
                                        itemOID="PATNAME",
                                        value="Jane Secret",
                                        annotationID="ANN_SENSITIVE_1",
                                    ),
                                    OdmItemData(
                                        itemOID="AETERM",
                                        value="NoRefs",
                                    ),
                                    OdmItemData(
                                        itemOID="AETERM",
                                        value="DanglingRefs",
                                        auditRecordID="AR_MISSING",
                                        signatureID="SIG_MISSING",
                                        annotationID="ANN_MISSING",
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            ),
        ),
    )
    pool_audits = (
        OdmAuditRecord(
            id="AR_POOL_1",
            userOID="USR.1",
            locationOID="LOC.1",
            dateTimeStamp="2026-03-15T12:00:00Z",
            reasonForChange="Verified source",
        ),
    )
    pool_sigs = tuple(
        OdmSignature(
            id=sig_id,
            userOID="USR.1",
            locationOID="LOC.1",
            signatureOID="SIGDEF.1",
            dateTimeStamp="2026-03-15T12:05:00Z",
        )
        for sig_id in ("SIG_SUBJ", "SIG_SE", "SIG_FORM", "SIG_IG", "SIG_ITEM")
    )
    pool_anns = (
        OdmAnnotation(seqNum=1, id="ANN_POOL_1", comment="General query note"),
        OdmAnnotation(seqNum=2, id="ANN_SENSITIVE_1", comment="Sensitive PHI note"),
    )
    admin = (
        OdmAdminData(
            studyOID="POOL_STUDY",
            users=(OdmUser(oid="USR.1", fullName="Investigator One"),),
            locations=(OdmLocation(oid="LOC.1", name="Site One"),),
            signatureDefs=(
                OdmSignatureDef(
                    oid="SIGDEF.1",
                    meaning="Approval",
                    legalReason="Electronic signature",
                ),
            ),
        ),
    )
    archive = OdmArchive(
        fileOID="OID.POOL.01",
        creationDateTime="2026-03-15T12:00:00Z",
        metaDataVersionOID="MDV.POOL",
        dataDictionary=dd,
        adminData=admin,
        clinicalData=(
            OdmClinicalData(
                studyOID="POOL_STUDY",
                metaDataVersionOID="MDV.POOL",
                subjects=(subject,),
                auditRecords=pool_audits,
                signatures=pool_sigs,
                annotations=pool_anns,
            ),
        ),
    )

    mem_buf = io.StringIO()
    write_odm_xml_stream(archive, mem_buf)
    mem_xml = mem_buf.getvalue()

    stream_buf = io.StringIO()
    write_odm_xml_stream(archive, stream_buf, subject_stream=iter([subject]))
    stream_xml = stream_buf.getvalue()

    assert mem_xml == stream_xml
    assert validate_odm_xml(mem_xml) == []

    root = fromstring(mem_xml)
    ns = {"odm": "http://www.cdisc.org/ns/odm/v1.3"}
    subj_el = root.find(".//odm:SubjectData", ns)
    se_el = root.find(".//odm:StudyEventData", ns)
    form_el = root.find(".//odm:FormData", ns)
    ig_el = root.find(".//odm:ItemGroupData", ns)
    item_els = root.findall(".//odm:ItemData", ns)

    assert subj_el is not None and subj_el.attrib.get("SignatureID") == "SIG_SUBJ"
    assert se_el is not None and se_el.attrib.get("SignatureID") == "SIG_SE"
    assert form_el is not None and form_el.attrib.get("SignatureID") == "SIG_FORM"
    assert ig_el is not None and ig_el.attrib.get("SignatureID") == "SIG_IG"

    assert item_els[0].attrib.get("AuditRecordID") == "AR_POOL_1"
    assert item_els[0].attrib.get("SignatureID") == "SIG_ITEM"
    assert item_els[0].attrib.get("AnnotationID") == "ANN_POOL_1"
    assert item_els[1].attrib.get("Value") == "***MASKED***"
    assert item_els[1].attrib.get("AnnotationID") == "ANN_SENSITIVE_1"
    assert "AuditRecordID" not in item_els[2].attrib
    assert "SignatureID" not in item_els[2].attrib
    assert "AnnotationID" not in item_els[2].attrib
    assert "AuditRecordID" not in item_els[3].attrib
    assert "SignatureID" not in item_els[3].attrib
    assert "AnnotationID" not in item_els[3].attrib

    comments_by_id = {
        el.attrib["ID"]: (
            el.find("odm:Comment", ns).text if el.find("odm:Comment", ns) is not None else None
        )
        for el in root.findall(".//odm:Annotations/odm:Annotation", ns)
    }
    assert comments_by_id["ANN_POOL_1"] == "General query note"
    assert comments_by_id["ANN_SENSITIVE_1"] == "***MASKED***"

    reloaded = load_odm_archive(mem_xml, strict=True)
    assert len(reloaded.clinical_data[0].subjects) == 1


def test_write_odm_xml_stream_scales_linearly_with_large_unreferenced_pools() -> None:
    """write_odm_xml_stream avoids quadratic slowdown when emitting many ItemData elements alongside large audit/annotation pools."""
    import io
    import time

    from imednet.datadict.exchange import (
        OdmAdminData,
        OdmAnnotation,
        OdmArchive,
        OdmAuditRecord,
        OdmClinicalData,
        OdmFormData,
        OdmItemData,
        OdmItemGroupData,
        OdmLocation,
        OdmSignature,
        OdmSignatureDef,
        OdmStudyEventData,
        OdmSubjectData,
        OdmUser,
    )

    dd = DataDictionary(
        metadata=Metadata(studyKey="SCALE_STUDY", source="cdisc_odm"),
        forms=[
            Form(
                formKey="AE",
                formName="Adverse Events",
                variables=[
                    Variable(
                        variableName="AETERM",
                        label="AE Term",
                        variableType="Text",
                        sequence=1,
                    ),
                ],
            )
        ],
    )
    admin = (
        OdmAdminData(
            studyOID="SCALE_STUDY",
            users=(OdmUser(oid="USR.1", fullName="User One"),),
            locations=(OdmLocation(oid="LOC.1", name="Site One"),),
            signatureDefs=(
                OdmSignatureDef(
                    oid="SIGDEF.1",
                    meaning="Approval",
                    legalReason="Electronic signature",
                ),
            ),
        ),
    )

    def _emit_elapsed(pool_size: int) -> tuple[float, str]:
        audits = tuple(
            OdmAuditRecord(
                id=f"AR_{i}",
                userOID="USR.1",
                locationOID="LOC.1",
                dateTimeStamp="2026-03-15T12:00:00Z",
            )
            for i in range(pool_size)
        )
        sigs = (
            (
                OdmSignature(
                    id="SIG_0",
                    userOID="USR.1",
                    locationOID="LOC.1",
                    signatureOID="SIGDEF.1",
                    dateTimeStamp="2026-03-15T12:00:00Z",
                ),
            )
            if pool_size > 0
            else ()
        )
        anns = tuple(
            OdmAnnotation(seqNum=i + 1, id=f"ANN_{i}", comment=f"Note {i}")
            for i in range(min(pool_size, 500))
        )
        items = tuple(
            OdmItemData(
                itemOID="AETERM",
                value=f"Term {i}",
                auditRecordID="AR_0" if (i == 0 and pool_size > 0) else None,
                signatureID="SIG_0" if (i == 0 and pool_size > 0) else None,
                annotationID="ANN_0" if (i == 0 and pool_size > 0) else None,
            )
            for i in range(5000)
        )
        subj = OdmSubjectData(
            subjectKey="SUBJ-1",
            studyEvents=(
                OdmStudyEventData(
                    studyEventOID="SE.1",
                    forms=(
                        OdmFormData(
                            formOID="AE",
                            itemGroups=(OdmItemGroupData(itemGroupOID="IG_AE", items=items),),
                        ),
                    ),
                ),
            ),
        )
        archive = OdmArchive(
            fileOID="OID.SCALE",
            creationDateTime="2026-03-15T12:00:00Z",
            metaDataVersionOID="MDV.1",
            dataDictionary=dd,
            adminData=admin,
            clinicalData=(
                OdmClinicalData(
                    studyOID="SCALE_STUDY",
                    metaDataVersionOID="MDV.1",
                    subjects=(subj,),
                    auditRecords=audits,
                    signatures=sigs,
                    annotations=anns,
                ),
            ),
        )
        buf = io.StringIO()
        start = time.perf_counter()
        write_odm_xml_stream(archive, buf, validate_xsd=False)
        return time.perf_counter() - start, buf.getvalue()

    # Warm up and measure M=0 baseline vs M=4,000 unreferenced pool
    base_elapsed, _ = _emit_elapsed(0)
    large_elapsed, large_xml = _emit_elapsed(4000)

    assert 'AuditRecordID="AR_0"' in large_xml
    assert 'SignatureID="SIG_0"' in large_xml
    assert 'AnnotationID="ANN_0"' in large_xml
    # Quadratic set unions made M=4,000 ~25-30x slower; linear emission stays well within a modest bound
    assert large_elapsed < max(base_elapsed * 10.0, 2.0), (
        f"Expected linear scaling with large pool, got base={base_elapsed:.3f}s, large={large_elapsed:.3f}s"
    )
