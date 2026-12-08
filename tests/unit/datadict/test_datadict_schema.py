"""Tests for JSON schema generation and validation."""

from __future__ import annotations

from pathlib import Path

from imednet.datadict.models import DataDictionary, Form, Variable
from imednet.datadict.schema import get_schema, validate


def test_get_schema() -> None:
    """Test JSON Schema generation."""
    schema = get_schema()
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert schema["title"] == "iMednet Data Dictionary Schema"
    assert schema["version"] == "1.0.0"
    assert "properties" in schema
    assert "forms" in schema["properties"]


def test_validate_valid_dictionary() -> None:
    """Test validating a valid DataDictionary instance."""
    dd = DataDictionary(forms=[Form(formKey="F1", variables=[Variable(variableName="V1")])])
    errors = validate(dd)
    assert errors == []


def test_validate_invalid_dictionary() -> None:
    """Test validating an invalid dictionary payload missing required formKey."""
    invalid_data = {"forms": [{"formName": "Missing Form Key"}]}
    errors = validate(invalid_data)
    assert len(errors) > 0
    assert any("formKey" in err for err in errors)


def test_validate_committed_schema_file() -> None:
    """Test validating against the committed schema file."""
    schema_path = (
        Path(__file__).parent.parent.parent.parent
        / "packages"
        / "core"
        / "src"
        / "imednet"
        / "datadict"
        / "resources"
        / "data-dictionary-1.0.0.schema.json"
    )
    assert schema_path.exists()
    schema = get_schema()

    valid_dict = {
        "metadata": {"schemaVersion": "1.0.0"},
        "forms": [{"formKey": "AE", "variables": []}],
        "unassignedBusinessLogic": [],
    }
    errors = validate(valid_dict, schema=schema)
    assert errors == []


def test_validate_missing_file_path() -> None:
    """Test validating a missing Path object returns FileNotFoundError."""
    missing_path = Path("nonexistent.json")
    errors = validate(missing_path)
    assert errors == [f"FileNotFoundError: Target file '{missing_path}' does not exist"]


def test_validate_missing_file_string() -> None:
    """Test validating missing string file paths returns FileNotFoundError."""
    for filename in [
        "nonexistent.json",
        "missing_file.xml",
        "missing_data.csv",
        "nested/path/to/missing.json",
        "some/path/nonexistent",
    ]:
        errors = validate(filename)
        assert errors == [f"FileNotFoundError: Target file '{filename}' does not exist"]


def test_validate_raw_json_string() -> None:
    """Test validating raw JSON strings parses normally."""
    # Valid raw JSON string
    raw_json = '{"forms": [{"formKey": "F1", "variables": []}]}'
    errors = validate(raw_json)
    assert errors == []

    # Valid raw JSON string containing path separators in values
    raw_json_with_slash = (
        '{"forms": [{"formKey": "F1", "variables": '
        '[{"variableName": "V1", "extraAttributes": {"uri": "http://example.com/api"}}]}]}'
    )
    errors = validate(raw_json_with_slash)
    assert errors == []

    # Invalid raw JSON string
    invalid_raw_json = '{"forms": [{"formName": "Missing Key"}]}'
    errors = validate(invalid_raw_json)
    assert len(errors) > 0
    assert any("formKey" in err for err in errors)

    # Malformed JSON string
    malformed_json = "not a valid json"
    errors = validate(malformed_json)
    assert len(errors) == 1
    assert "Failed to parse JSON string" in errors[0]


def test_validate_existing_file(tmp_path: Path) -> None:
    """Test validating an existing JSON file via Path and str."""
    data_file = tmp_path / "valid.json"
    data_file.write_text('{"forms": [{"formKey": "F1", "variables": []}]}', encoding="utf-8")

    # Path
    assert validate(data_file) == []

    # Str
    assert validate(str(data_file)) == []


def test_validate_catches_duplicate_keys_broken_references_and_inverted_bounds() -> None:
    """datadict.schema.validate catches duplicate keys, broken references, and inverted bounds."""
    from imednet.datadict.logic import parse_logic_xml
    from imednet.datadict.models import BusinessLogicRule, Choice

    # 1. Duplicate formKey, formId, variableName, choiceValue, and rule id
    dup_dd = DataDictionary(
        forms=[
            Form(
                formKey="DM",
                formId="10",
                variables=[
                    Variable(
                        variableName="SEX",
                        choices=[
                            Choice(choiceValue="M", choiceText="Male"),
                            Choice(choiceValue="M", choiceText="Duplicate Male"),
                        ],
                    ),
                    Variable(variableName="SEX"),
                ],
                businessLogic=[BusinessLogicRule(id="R1", name="Rule 1", form="DM")],
            ),
            Form(
                formKey="DM",
                formId="10",
                variables=[],
                businessLogic=[BusinessLogicRule(id="R1", name="Rule 1 Dup", form="DM")],
            ),
        ]
    )
    dup_errors = "\n".join(validate(dup_dd))
    assert "Duplicate formKey 'DM'" in dup_errors
    assert "Duplicate formId '10'" in dup_errors
    assert "Duplicate variableName 'SEX'" in dup_errors
    assert "Duplicate choiceValue 'M'" in dup_errors
    assert "Duplicate business logic rule id 'R1'" in dup_errors

    # 2. Broken form, variable, methodOid, and condition references
    broken_dd = DataDictionary(
        forms=[
            Form(
                formKey="VS",
                extraAttributes={"collectionExceptionConditionOid": "MISSING_COND"},
                variables=[
                    Variable(
                        variableName="SYSBP",
                        extraAttributes={"methodOid": "MISSING_METH"},
                    )
                ],
                businessLogic=[
                    BusinessLogicRule(
                        id="R_BROKEN_VAR",
                        name="Broken Var Ref",
                        form="VS",
                        logic=parse_logic_xml(
                            "<rule><conditions><condition><variable>NONEXISTENT_VAR</variable>"
                            "<operator>==</operator><value>1</value></condition></conditions></rule>"
                        ),
                    )
                ],
            )
        ],
        unassignedBusinessLogic=[
            BusinessLogicRule(id="R_BROKEN_FORM", name="Missing Form", form="NO_SUCH_FORM")
        ],
    )
    broken_errors = "\n".join(validate(broken_dd, schema=get_schema()))
    assert "MISSING_COND" in broken_errors
    assert "MISSING_METH" in broken_errors
    assert "NONEXISTENT_VAR" in broken_errors
    assert "NO_SUCH_FORM" in broken_errors

    # 3. Inverted numeric bounds (minValue > maxValue) and length bounds (minLength > maxLength)
    inverted_dd = DataDictionary(
        forms=[
            Form(
                formKey="LB",
                variables=[
                    Variable(
                        variableName="GLUC",
                        variableType="Float",
                        extraAttributes={"minValue": 200, "maxValue": 50},
                    ),
                    Variable(
                        variableName="SUBJID",
                        variableType="Text",
                        extraAttributes={"minLength": 12, "maxLength": 6},
                    ),
                ],
            )
        ]
    )
    inv_errors = "\n".join(validate(inverted_dd, schema=get_schema()))
    assert "minValue (200.0) > maxValue (50.0)" in inv_errors
    assert "minLength (12) > maxLength (6)" in inv_errors


def test_validate_requires_root_forms_and_rejects_undeclared_keys() -> None:
    """validate() rejects payloads missing forms or containing misspelled/undeclared keys."""
    import json

    from imednet.datadict.schema import SCHEMA_PATH

    committed_schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    assert get_schema() == committed_schema

    for schema_arg in (None, committed_schema):
        empty_errors = "\n".join(validate({}, schema=schema_arg))
        assert "forms" in empty_errors

        foo_errors = "\n".join(validate('{"foo": "bar"}', schema=schema_arg))
        assert "forms" in foo_errors

        typo_payload = {
            "metadata": {"schemaVersion": "1.0.0", "study_key": "TYPO"},
            "forms": [
                {
                    "formKey": "F1",
                    "formkey_typo": "bad",
                    "variables": [
                        {
                            "variableName": "V1",
                            "varType": "Text",
                            "choices": [{"choiceValue": "1", "choiceText": "Yes", "pos": 1}],
                        }
                    ],
                }
            ],
        }
        typo_errors = "\n".join(validate(typo_payload, schema=schema_arg))
        assert typo_errors != ""


def test_validate_catches_malformed_business_logic_xml_and_csv_rules() -> None:
    """validate() fails on malformed rule.logicRawXml and broken BUSINESS_LOGIC.csv XML."""
    import io

    from imednet.datadict import load_from_csv_files
    from imednet.datadict.models import BusinessLogicRule

    bad_rule_dd = DataDictionary(
        forms=[
            Form(
                formKey="F1",
                variables=[Variable(variableName="V1")],
                businessLogic=[
                    BusinessLogicRule(
                        id="R_MALFORMED",
                        name="Malformed XML",
                        type="Form",
                        form="F1",
                        logic=None,
                        logicRawXml="<rule><conditions><unclosed>",
                    )
                ],
            )
        ]
    )
    errs = "\n".join(validate(bad_rule_dd, schema=get_schema()))
    assert "logicRawXml" in errs
    assert "Malformed business logic XML" in errs

    forms_csv = "Form Key,Form Name\nF1,Form 1\n"
    questions_csv = "Form Key,Variable Name,Label,Variable Type\nF1,V1,Var 1,Text\n"
    choices_csv = "Form Key,Variable Name,Choice Value,Choice Text,Position\n"
    broken_logic_csv = (
        "ID,Name,Type,Status,Form,Sequence,Logic\n"
        '99,Broken Check,Form,Active,F1,1,"<rule><conditions><broken>"\n'
    )

    for no_raw in (False, True):
        compiled = load_from_csv_files(
            forms_file=io.StringIO(forms_csv),
            questions_file=io.StringIO(questions_csv),
            choices_file=io.StringIO(choices_csv),
            business_logic_file=io.StringIO(broken_logic_csv),
            strict=False,
            no_raw_xml=no_raw,
        )
        compiled_errors = "\n".join(validate(compiled, schema=get_schema()))
        assert compiled_errors != ""
        assert "Malformed" in compiled_errors or "logic" in compiled_errors


def test_validate_reports_validation_warnings_inverted_temporal_bounds_and_itemgroup_codelist_invariants() -> (
    None
):
    """validate() reports metadata.validationWarnings (exempting API partial-metadata notice), inverted temporal bounds, and itemGroups/codeLists integrity errors."""
    from imednet.datadict.models import Choice, CodeList, ItemGroup, Metadata
    from imednet.datadict.schema import _API_PARTIAL_METADATA_NOTICE

    # Standard API partial-metadata notice is exempted when source == "api"
    api_dd = DataDictionary(
        metadata=Metadata(
            source="api",
            validationWarnings=[_API_PARTIAL_METADATA_NOTICE],
        ),
        forms=[Form(formKey="DM", variables=[Variable(variableName="SUBJID")])],
    )
    assert validate(api_dd) == []

    # Non-API loader warnings in metadata.validationWarnings are surfaced as validation errors
    warn_dd = DataDictionary(
        metadata=Metadata(
            source="csv",
            validationWarnings=["Invalid MM-DD-YYYY timestamp '99-99-2026' in FORMS.csv"],
        ),
        forms=[Form(formKey="DM", variables=[Variable(variableName="SUBJID")])],
    )
    warn_errors = "\n".join(validate(warn_dd))
    assert "Invalid MM-DD-YYYY timestamp" in warn_errors

    # Inverted temporal bounds (ISO and DMY) are flagged
    temporal_dd = DataDictionary(
        forms=[
            Form(
                formKey="VS",
                variables=[
                    Variable(
                        variableName="VSDAT",
                        variableType="Date",
                        extraAttributes={"minValue": "2026-06-01", "maxValue": "2026-01-01"},
                    ),
                    Variable(
                        variableName="VSDAT_DMY",
                        variableType="Date DMY",
                        extraAttributes={"minValue": "25-05-2026", "maxValue": "10-05-2026"},
                    ),
                ],
            )
        ]
    )
    temp_errors = "\n".join(validate(temporal_dd))
    assert "VSDAT" in temp_errors
    assert "VSDAT_DMY" in temp_errors

    # Coexisting hard and soft bounds validate each severity independently (softMin > hardMin is valid)
    dual_valid_dd = DataDictionary(
        forms=[
            Form(
                formKey="VS",
                variables=[
                    Variable(
                        variableName="HR",
                        variableType="Integer",
                        extraAttributes={
                            "hardMin": "20",
                            "softMin": "40",
                            "softMax": "180",
                            "hardMax": "260",
                        },
                    ),
                    Variable(
                        variableName="VISIT_DMY",
                        variableType="Date DMY",
                        extraAttributes={
                            "hardMin": "01-01-2026",
                            "softMin": "01-03-2026",
                            "softMax": "01-06-2026",
                            "hardMax": "31-12-2026",
                        },
                    ),
                ],
            )
        ]
    )
    assert validate(dual_valid_dd) == []

    # Inverted soft bounds are caught even when outer hard bounds are ordered
    dual_inv_soft_dd = DataDictionary(
        forms=[
            Form(
                formKey="VS",
                variables=[
                    Variable(
                        variableName="HR_BAD_SOFT",
                        variableType="Integer",
                        extraAttributes={
                            "hardMin": "20",
                            "softMin": "190",
                            "softMax": "180",
                            "hardMax": "260",
                        },
                    ),
                    Variable(
                        variableName="VISIT_BAD_SOFT",
                        variableType="Date DMY",
                        extraAttributes={
                            "hardMin": "01-01-2026",
                            "softMin": "01-06-2026",
                            "softMax": "01-03-2026",
                            "hardMax": "31-12-2026",
                        },
                    ),
                ],
            )
        ]
    )
    dual_inv_errors = "\n".join(validate(dual_inv_soft_dd))
    assert "HR_BAD_SOFT" in dual_inv_errors
    assert "VISIT_BAD_SOFT" in dual_inv_errors

    # Form automatically unions itemGroups variables into Form.variables, while duplicate ItemGroup/CodeList OIDs are flagged
    auto_union_form = Form(
        formKey="AE",
        variables=[Variable(variableName="AETERM")],
        itemGroups=[
            ItemGroup(
                oid="IG.AE.1",
                name="AE 1",
                variables=[Variable(variableName="AETERM"), Variable(variableName="AESEV")],
            ),
            ItemGroup(
                oid="IG.AE.1",
                name="AE Dup OID",
                variables=[],
            ),
        ],
    )
    assert [v.variableName for v in auto_union_form.variables] == ["AETERM", "AESEV"]

    inv_struct_dd = DataDictionary(
        forms=[auto_union_form],
        referenceItemGroups=[
            ItemGroup(oid="IG.REF", name="Ref 1", variables=[]),
            ItemGroup(oid="IG.REF", name="Ref Dup", variables=[]),
        ],
        codeLists=[
            CodeList(
                oid="CL.YN",
                name="YesNo",
                choices=[Choice(choiceValue="Y", choiceText="Yes")],
            ),
            CodeList(
                oid="CL.YN",
                name="YesNo Dup",
                choices=[Choice(choiceValue="N", choiceText="No")],
            ),
        ],
    )
    struct_errors = "\n".join(validate(inv_struct_dd))
    assert "IG.AE.1" in struct_errors
    assert "IG.REF" in struct_errors
    assert "CL.YN" in struct_errors


def test_validate_odm_archive_valid_and_invalid(tmp_path: Path) -> None:
    """validate_odm_archive validates model structure, nested dictionaries, MDVs, and signature references."""
    import json

    from imednet.datadict import (
        OdmAdminData,
        OdmArchive,
        OdmClinicalData,
        OdmFormData,
        OdmItemData,
        OdmItemGroupData,
        OdmMetaDataVersion,
        OdmSignature,
        OdmSignatureDef,
        OdmStudyEventData,
        OdmSubjectData,
        validate_odm_archive,
    )

    valid_dd = DataDictionary(forms=[Form(formKey="DM", variables=[Variable(variableName="SEX")])])
    sig_def = OdmSignatureDef(
        oid="SIGDEF.PI",
        meaning="Approval",
        legalReason="21 CFR Part 11",
    )
    valid_sig = OdmSignature(
        id="SIG.1",
        userOID="USR.1",
        locationOID="LOC.1",
        signatureOID="SIGDEF.PI",
        dateTimeStamp="2026-02-01T12:00:00Z",
    )
    archive = OdmArchive(
        fileOID="ODM.TEST",
        metaDataVersionOID="MDV.1",
        dataDictionary=valid_dd,
        metaDataVersions=(OdmMetaDataVersion(oid="MDV.1", name="v1", dataDictionary=valid_dd),),
        adminData=(OdmAdminData(studyOID="S1", signatureDefs=(sig_def,)),),
        clinicalData=(
            OdmClinicalData(
                studyOID="S1",
                metaDataVersionOID="MDV.1",
                subjects=(
                    OdmSubjectData(
                        subjectKey="SUBJ-1",
                        studyEvents=(
                            OdmStudyEventData(
                                studyEventOID="SE.1",
                                forms=(
                                    OdmFormData(
                                        formOID="DM",
                                        signature=valid_sig,
                                        itemGroups=(
                                            OdmItemGroupData(
                                                itemGroupOID="IG_DM",
                                                items=(OdmItemData(itemOID="SEX", value="M"),),
                                            ),
                                        ),
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
                signatures=(valid_sig,),
            ),
        ),
    )

    # 1. Valid OdmArchive instance, dict, JSON string, and JSON file
    assert validate_odm_archive(archive) == []
    payload = archive.model_dump(mode="json", by_alias=True, exclude_none=True)
    assert validate_odm_archive(payload) == []
    assert validate_odm_archive(json.dumps(payload)) == []
    archive_file = tmp_path / "valid_archive.json"
    archive_file.write_text(json.dumps(payload), encoding="utf-8")
    assert validate_odm_archive(archive_file) == []
    assert validate_odm_archive(archive_file, schema=get_schema()) == []

    # 2. Missing file & unsupported target type
    missing_errs = validate_odm_archive(tmp_path / "does_not_exist.json")
    assert len(missing_errs) == 1
    assert "FileNotFoundError" in missing_errs[0]
    type_errs = validate_odm_archive(12345)  # type: ignore[arg-type]
    assert "Unsupported target type" in type_errs[0]

    # 3. Structural error (missing required dataDictionary)
    missing_dd_errs = validate_odm_archive({"fileOID": "ODM.BAD", "metaDataVersions": []})
    assert any("dataDictionary" in err for err in missing_dd_errs)

    # 4. Invalid nested dataDictionary and invalid metadata_versions entry
    dup_dd = DataDictionary(
        forms=[
            Form(formKey="DM", variables=[]),
            Form(formKey="DM", variables=[]),
        ]
    )
    bad_dd_archive = archive.model_copy(
        update={
            "data_dictionary": dup_dd,
            "metadata_versions": (
                OdmMetaDataVersion(oid="MDV.1", name="v1", dataDictionary=dup_dd),
            ),
        }
    )
    bad_dd_errs = validate_odm_archive(bad_dd_archive)
    assert any("[dataDictionary]" in err and "Duplicate formKey 'DM'" in err for err in bad_dd_errs)
    assert any(
        "[metaDataVersions.0.dataDictionary]" in err and "Duplicate formKey 'DM'" in err
        for err in bad_dd_errs
    )

    # 5. Broken signatureOID references (both inline form signature and clinical pool signature)
    broken_sig = valid_sig.model_copy(update={"signature_oid": "SIGDEF.MISSING"})
    broken_form = (
        archive.clinical_data[0]
        .subjects[0]
        .study_events[0]
        .forms[0]
        .model_copy(update={"signature": broken_sig})
    )
    broken_se = (
        archive.clinical_data[0]
        .subjects[0]
        .study_events[0]
        .model_copy(update={"forms": (broken_form,)})
    )
    broken_subj = (
        archive.clinical_data[0].subjects[0].model_copy(update={"study_events": (broken_se,)})
    )
    broken_clin = archive.clinical_data[0].model_copy(
        update={"subjects": (broken_subj,), "signatures": (broken_sig,)}
    )
    broken_sig_archive = archive.model_copy(update={"clinical_data": (broken_clin,)})
    sig_errs = validate_odm_archive(broken_sig_archive)
    assert len(sig_errs) == 2
    assert any("clinicalData.0.signatures.0.signatureOID" in err for err in sig_errs)
    assert any("forms.0.signature.signatureOID" in err for err in sig_errs)
