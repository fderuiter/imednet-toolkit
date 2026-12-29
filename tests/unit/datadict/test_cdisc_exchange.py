"""Unit tests for unified CDISC ODM 1.3.2 and Dataset-JSON v1.1 exchange."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import pytest
from defusedxml.common import DefusedXmlException
from pydantic import ValidationError

from imednet import spi
from imednet.datadict import (
    DatasetJsonBundle,
    DatasetJsonColumn,
    DatasetJsonEnvelope,
    DatasetJsonItem,
    DatasetJsonSourceSystem,
    OdmArchive,
    OdmItemData,
    OdmItemGroupData,
    OdmReferenceData,
    build_dataset_json_bundle,
    build_dataset_json_envelope,
    build_odm_archive,
    get_dataset_json_schema,
    load_cdisc_odm_archive,
    load_dataset_json,
    load_from_cdisc_odm,
    load_odm_archive,
    to_dataset_json,
    to_dataset_json_file,
    to_odm_file,
    to_odm_xml,
    validate_dataset_json,
    validate_odm_xml,
    write_odm_xml_stream,
)
from imednet.datadict.models import (
    Choice,
    DataDictionary,
    Metadata,
)
from imednet.datadict.models import (
    Form as DictForm,
)
from imednet.datadict.models import (
    Variable as DictVar,
)
from imednet.models.forms import Form
from imednet.models.queries import Query, QueryComment, QueryStatus
from imednet.models.record_revisions import RecordRevision
from imednet.models.records import Record
from imednet.models.sites import Site
from imednet.models.studies import Study
from imednet.models.subjects import Subject
from imednet.models.users import Role, User
from imednet.models.variables import Variable
from imednet.models.visits import Visit


def _sample_clinical_bundle() -> dict[str, object]:
    """Create a rich, deterministic clinical trial fixture covering all ODM 1.3.2 domains."""
    study = Study(
        study_key="ONCO_01",
        study_name="Oncology Phase II",
        study_description="Multicenter open-label trial",
    )
    sites = [
        Site(site_id=10, site_name="Memorial Site 01", site_enrollment_status="Active"),
    ]
    users = [
        User(
            user_id="usr-101",
            login="jinvestigator",
            first_name="Jane",
            last_name="Investigator",
            email="jane.investigator@hospital.example",
            roles=[Role(role_id="PI", name="Principal Investigator")],
        )
    ]
    forms = [
        Form(form_id=301, form_key="DM", form_name="Demographics", form_type="Subject"),
        Form(form_id=302, form_key="VS", form_name="Vital Signs", form_type="Visit"),
    ]
    variables = [
        Variable(
            variable_id=1,
            variable_name="SUBJID",
            label="Subject Identifier",
            variable_type="text",
            form_id=301,
            form_key="DM",
            sequence=1,
        ),
        Variable(
            variable_id=2,
            variable_name="patientName",
            label="Patient Full Name",
            variable_type="text",
            form_id=301,
            form_key="DM",
            sequence=2,
        ),
        Variable(
            variable_id=3,
            variable_name="BRTHDAT",
            label="Birth Date",
            variable_type="date",
            form_id=301,
            form_key="DM",
            sequence=3,
        ),
        Variable(
            variable_id=4,
            variable_name="SEX",
            label="Biological Sex",
            variable_type="radio",
            form_id=301,
            form_key="DM",
            sequence=4,
        ),
        Variable(
            variable_id=5,
            variable_name="SYSBP",
            label="Systolic Blood Pressure",
            variable_type="int",
            form_id=302,
            form_key="VS",
            sequence=1,
        ),
    ]
    subjects = [
        Subject(
            subject_id=1001,
            subject_key="SUBJ-001",
            site_id=10,
            site_name="Memorial Site 01",
            subject_status="Enrolled",
        )
    ]
    visits = [
        Visit(
            visit_id=501,
            interval_id=1,
            interval_name="Screening",
            subject_id=1001,
            subject_key="SUBJ-001",
        )
    ]
    records = [
        Record(
            record_id=9001,
            study_key="ONCO_01",
            subject_id=1001,
            subject_key="SUBJ-001",
            site_id=10,
            site_name="Memorial Site 01",
            form_id=301,
            form_key="DM",
            visit_id=None,
            date_modified="2026-03-01T12:00:00Z",
            record_data={
                "SUBJID": "001",
                "patientName": "Alice Example",
                "BRTHDAT": "1980-07-15",
                "SEX": "F",
            },
        ),
        Record(
            record_id=9002,
            study_key="ONCO_01",
            subject_id=1001,
            subject_key="SUBJ-001",
            site_id=10,
            site_name="Memorial Site 01",
            form_id=302,
            form_key="VS",
            visit_id=501,
            interval_id=1,
            interval_name="Screening",
            date_modified="2026-03-02T09:30:00Z",
            record_data={"SYSBP": 122},
        ),
    ]
    revisions = [
        RecordRevision(
            record_revision_id=7001,
            record_id=9002,
            record_revision=1,
            data_revision=1,
            subject_key="SUBJ-001",
            site_id=10,
            user="jinvestigator",
            role="Principal Investigator",
            reason_for_change="Corrected cuff reading per source chart jane@clinic.example",
            date_created="2026-03-02T09:35:00Z",
        )
    ]
    queries = [
        Query(
            annotation_id=8001,
            annotation_type="Monitor Query",
            record_id=9002,
            subject_key="SUBJ-001",
            variable="SYSBP",
            description="Confirm resting blood pressure measurement",
            status=QueryStatus.OPEN,
            query_comments=[
                QueryComment(
                    sequence=1,
                    user="jinvestigator",
                    comment="Verified against nurse vitals sheet john.doe@clinic.example",
                    closed=False,
                    date="2026-03-02T10:00:00Z",
                )
            ],
        )
    ]
    reference_data = [
        OdmReferenceData(
            study_oid="ONCO_01",
            metadata_version_oid="MDV.ONCO_01",
            item_group_data=[
                OdmItemGroupData(
                    item_group_oid="IG.REF_RANGES",
                    item_group_repeat_key="1",
                    items=[
                        OdmItemData(item_oid="IT.REF_HIGH", value="140"),
                        OdmItemData(item_oid="IT.REF_LOW", value="90"),
                    ],
                )
            ],
        )
    ]
    data_dict = DataDictionary(
        metadata=Metadata(
            studyKey="ONCO_01",
            extraAttributes={
                "studyName": "Oncology Phase II",
                "studyDescription": "Multicenter open-label trial",
                "protocolName": "ONCO-01",
                "metaDataVersionOID": "MDV.ONCO_01",
            },
        ),
        forms=[
            DictForm(
                formKey="DM",
                formName="Demographics",
                variables=[
                    DictVar(
                        variableName="SUBJID",
                        label="Subject Identifier",
                        variableType="Text",
                        sequence=1,
                    ),
                    DictVar(
                        variableName="patientName",
                        label="Patient Full Name",
                        variableType="Text",
                        sequence=2,
                    ),
                    DictVar(
                        variableName="BRTHDAT", label="Birth Date", variableType="Date", sequence=3
                    ),
                    DictVar(
                        variableName="SEX",
                        label="Biological Sex",
                        variableType="Radio",
                        sequence=4,
                        choices=[
                            Choice(choiceValue="F", choiceText="Female", position=1),
                            Choice(choiceValue="M", choiceText="Male", position=2),
                        ],
                    ),
                ],
            ),
            DictForm(
                formKey="VS",
                formName="Vital Signs",
                variables=[
                    DictVar(
                        variableName="SYSBP",
                        label="Systolic Blood Pressure",
                        variableType="Integer",
                        sequence=1,
                    ),
                ],
            ),
            DictForm(
                formKey="REF_RANGES",
                formName="Reference Ranges",
                extraAttributes={"itemGroupOID": "IG.REF_RANGES"},
                variables=[
                    DictVar(
                        variableName="REF_HIGH",
                        label="Reference High",
                        variableType="Integer",
                        sequence=1,
                        extraAttributes={"itemOID": "IT.REF_HIGH"},
                    ),
                    DictVar(
                        variableName="REF_LOW",
                        label="Reference Low",
                        variableType="Integer",
                        sequence=2,
                        extraAttributes={"itemOID": "IT.REF_LOW"},
                    ),
                ],
            ),
        ],
    )
    return {
        "study": study,
        "sites": sites,
        "users": users,
        "forms": forms,
        "variables": variables,
        "subjects": subjects,
        "visits": visits,
        "records": records,
        "revisions": revisions,
        "queries": queries,
        "reference_data": reference_data,
        "data_dictionary": data_dict,
    }


def test_exchange_models_are_frozen_and_exposed_on_spi() -> None:
    """Exchange models enforce read-only immutability, forbid extra keys, and resolve via imednet.spi."""
    assert spi.cdisc.OdmArchive is OdmArchive
    assert spi.cdisc.DatasetJsonEnvelope is DatasetJsonEnvelope
    assert spi.cdisc.DatasetJsonBundle is DatasetJsonBundle
    assert spi.cdisc.DatasetJsonColumn is DatasetJsonColumn
    assert spi.models.OdmArchive is OdmArchive
    assert spi.models.DatasetJsonEnvelope is DatasetJsonEnvelope
    assert spi.models.DatasetJsonBundle is DatasetJsonBundle

    item = OdmItemData(item_oid="IT.SYSBP", value="120")
    with pytest.raises(ValidationError):
        item.value = "130"  # type: ignore[misc]

    with pytest.raises(ValidationError):
        OdmItemData(item_oid="IT.SYSBP", value="120", unexpected_field="x")  # type: ignore[call-arg]

    dj_item = DatasetJsonItem(
        itemOID="IT.SYSBP",
        name="SYSBP",
        label="Systolic BP",
        dataType="integer",
    )
    with pytest.raises(ValidationError):
        dj_item.name = "DIABP"  # type: ignore[misc]

    # Flat DatasetJsonEnvelope v1.1 arity & records invariants
    with pytest.raises(ValidationError, match="records"):
        DatasetJsonEnvelope(
            datasetJSONCreationDateTime="2026-01-01T00:00:00Z",
            studyOID="S1",
            metaDataVersionOID="MDV.1",
            itemGroupOID="IG.VS",
            records=2,
            name="VS",
            label="Vitals",
            columns=(dj_item,),
            rows=((120,),),
        )

    with pytest.raises(ValidationError, match="row 0 length"):
        DatasetJsonEnvelope(
            datasetJSONCreationDateTime="2026-01-01T00:00:00Z",
            studyOID="S1",
            metaDataVersionOID="MDV.1",
            itemGroupOID="IG.VS",
            records=1,
            name="VS",
            label="Vitals",
            columns=(dj_item,),
            rows=((120, 80),),
        )

    with pytest.raises(ValidationError):
        DatasetJsonEnvelope(
            datasetJSONCreationDateTime="2026-01-01T00:00:00Z",
            itemGroupOID="IG.VS",
            records=0,
            name="VS",
            label="Vitals",
            columns=(),
            rows=(),
            clinicalData={},  # type: ignore[call-arg]
        )

    # Validator error branches on missing files, malformed payloads, and cell type mismatches
    assert validate_odm_xml(Path("/nonexistent/missing.xml"))
    assert validate_odm_xml(b"<NotODM/>")
    assert validate_dataset_json(Path("/nonexistent/missing.json"))
    assert validate_dataset_json("[]")
    with pytest.raises(ValidationError, match="does not match declared dataType"):
        DatasetJsonEnvelope(
            datasetJSONCreationDateTime="2026-01-01T00:00:00Z",
            sourceSystem=DatasetJsonSourceSystem(name="imednet-sdk", version="1.0.0"),
            studyOID="S1",
            metaDataVersionOID="MDV.1",
            itemGroupOID="IG.VS",
            records=1,
            name="VS",
            label="Vitals",
            columns=(dj_item,),
            rows=(("not_an_int",),),
        )
    mismatch_dict = DatasetJsonEnvelope(
        datasetJSONCreationDateTime="2026-01-01T00:00:00Z",
        sourceSystem=DatasetJsonSourceSystem(name="imednet-sdk", version="1.0.0"),
        studyOID="S1",
        metaDataVersionOID="MDV.1",
        itemGroupOID="IG.VS",
        records=1,
        name="VS",
        label="Vitals",
        columns=(dj_item,),
        rows=((120,),),
    ).to_json_dict()
    mismatch_dict["rows"] = [["not_an_int"]]
    assert any(
        "does not match declared dataType" in e for e in validate_dataset_json(mismatch_dict)
    )


def test_odm_132_round_trip_and_xsd_validation(tmp_path: Path) -> None:
    """Round-tripping an ODM 1.3.2 snapshot preserves metadata, AdminData, ReferenceData, ClinicalData, AuditRecords, and Annotations."""
    bundle = _sample_clinical_bundle()
    archive = build_odm_archive(
        study_key="ONCO_01",
        study=bundle["study"],  # type: ignore[arg-type]
        data_dictionary=bundle["data_dictionary"],  # type: ignore[arg-type]
        forms=bundle["forms"],  # type: ignore[arg-type]
        variables=bundle["variables"],  # type: ignore[arg-type]
        sites=bundle["sites"],  # type: ignore[arg-type]
        users=bundle["users"],  # type: ignore[arg-type]
        subjects=bundle["subjects"],  # type: ignore[arg-type]
        visits=bundle["visits"],  # type: ignore[arg-type]
        records=bundle["records"],  # type: ignore[arg-type]
        revisions=bundle["revisions"],  # type: ignore[arg-type]
        queries=bundle["queries"],  # type: ignore[arg-type]
        reference_data=bundle["reference_data"],  # type: ignore[arg-type]
        file_oid="OID.ONCO_01.SNAPSHOT",
        creation_datetime="2026-03-05T00:00:00Z",
        mask_phi=False,
    )

    xml_str = to_odm_xml(archive, mask_phi=False)
    assert 'ODMVersion="1.3.2"' in xml_str
    assert "<AdminData" in xml_str
    assert "<ReferenceData" in xml_str
    assert "<ClinicalData" in xml_str
    assert "<AuditRecord" in xml_str
    assert "<Annotation" in xml_str
    assert "vault" not in xml_str.lower()

    # Validate against bundled official CDISC ODM 1.3.2 XSD
    xsd_errors = validate_odm_xml(xml_str)
    assert xsd_errors == []

    # Test streaming writer produces identical schema-valid XML
    buf = io.StringIO()
    write_odm_xml_stream(archive, buf, mask_phi=False)
    assert buf.getvalue() == xml_str

    odm_path = tmp_path / "snapshot.xml"
    to_odm_file(archive, odm_path, mask_phi=False)
    assert validate_odm_xml(odm_path) == []

    # Full archive round-trip
    reloaded = load_odm_archive(odm_path, strict=True)
    assert load_cdisc_odm_archive(xml_str, strict=True) == reloaded
    assert reloaded.file_oid == "OID.ONCO_01.SNAPSHOT"
    assert reloaded.odm_version == "1.3.2"
    assert reloaded.data_dictionary.metadata.studyKey == "ONCO_01"
    assert {f.formKey for f in reloaded.data_dictionary.forms} == {"DM", "VS", "REF_RANGES"}

    # AdminData preserved
    assert len(reloaded.admin_data) == 1
    admin = reloaded.admin_data[0]
    assert len(admin.users) == 1
    assert admin.users[0].login_name == "jinvestigator"
    assert admin.users[0].first_name == "Jane"
    assert admin.users[0].last_name == "Investigator"
    assert len(admin.locations) == 1
    assert admin.locations[0].name == "Memorial Site 01"
    assert len(admin.locations[0].metadata_version_refs) == 1
    assert admin.locations[0].metadata_version_refs[0].metadata_version_oid == "MDV.ONCO_01"

    # ReferenceData preserved
    assert len(reloaded.reference_data) == 1
    ref_ig = reloaded.reference_data[0].item_group_data[0]
    assert ref_ig.item_group_oid == "IG.REF_RANGES"
    assert {it.item_oid: it.value for it in ref_ig.items} == {
        "IT.REF_HIGH": "140",
        "IT.REF_LOW": "90",
    }

    # ClinicalData, AuditRecords, and Annotations preserved
    assert len(reloaded.clinical_data) == 1
    clin = reloaded.clinical_data[0]
    assert len(clin.subjects) == 1
    subj = clin.subjects[0]
    assert subj.subject_key == "SUBJ-001"
    assert subj.site_location_oid == admin.locations[0].oid

    # Unscheduled / subject-level DM form wrapped in SE.UNSCHEDULED and scheduled Screening VS form
    assert subj.forms == ()
    events_by_oid = {se.study_event_oid: se for se in subj.study_events}
    assert "SE.UNSCHEDULED" in events_by_oid
    dm_form = events_by_oid["SE.UNSCHEDULED"].forms[0]
    assert dm_form.form_oid == "DM"
    dm_items = {it.item_oid: it.value for it in dm_form.item_group_data[0].items}
    assert dm_items["BRTHDAT"] == "1980-07-15"
    assert dm_items["patientName"] == "Alice Example"

    scheduled_events = [se for se in subj.study_events if se.study_event_oid != "SE.UNSCHEDULED"]
    assert len(scheduled_events) == 1
    vs_form = scheduled_events[0].forms[0]
    assert vs_form.form_oid == "VS"
    vs_ig = vs_form.item_group_data[0]
    assert vs_ig.items[0].value == "122"
    assert vs_ig.items[0].audit_record_id is not None
    assert vs_ig.items[0].annotation_id is not None

    # AuditRecord preserved (either nested or in AuditRecords pool)
    all_audits = list(clin.audit_records) + list(vs_ig.audit_records)
    if vs_ig.items[0].audit_record is not None:
        all_audits.append(vs_ig.items[0].audit_record)
    assert len(all_audits) >= 1
    audit = all_audits[0]
    assert audit.user_oid == admin.users[0].oid
    assert audit.location_oid == admin.locations[0].oid
    assert audit.datetime_stamp == "2026-03-02T09:35:00Z"
    assert "Corrected cuff reading" in (audit.reason_for_change or "")

    # Annotation preserved
    all_annots = list(clin.annotations) + list(vs_ig.annotations) + list(vs_ig.items[0].annotations)
    assert len(all_annots) >= 1
    annot = all_annots[0]
    assert "Confirm resting blood pressure" in (annot.comment or "")
    assert any(fl.flag_value == "OPEN" for fl in annot.flags)

    # Re-serializing reloaded archive is deterministic
    re_emitted = to_odm_xml(reloaded, mask_phi=False)
    assert validate_odm_xml(re_emitted) == []
    assert load_odm_archive(re_emitted, strict=True) == reloaded


@pytest.mark.parametrize(
    "extra_xml,expected_label",
    [
        (
            '<ClinicalData StudyOID="S1" MetaDataVersionOID="MDV1">'
            '<SubjectData SubjectKey="SUBJ1"/></ClinicalData>',
            "ClinicalData",
        ),
        (
            '<AdminData StudyOID="S1"><User OID="USR.1"><LoginName>u1</LoginName></User></AdminData>',
            "AdminData",
        ),
        (
            '<ReferenceData StudyOID="S1" MetaDataVersionOID="MDV1"/>',
            "ReferenceData",
        ),
        (
            "<Association/>",
            "Association",
        ),
    ],
)
def test_load_from_cdisc_odm_strict_rejects_unparsed_containers(
    extra_xml: str, expected_label: str
) -> None:
    """Calling load_from_cdisc_odm with strict=True raises ValueError on ClinicalData/AdminData/ReferenceData."""
    odm_doc = f"""<?xml version="1.0" encoding="UTF-8"?>
<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3" ODMVersion="1.3.2" FileType="Snapshot" FileOID="F1" CreationDateTime="2026-01-01T00:00:00Z">
  <Study OID="S1">
    <GlobalVariables>
      <StudyName>Study 1</StudyName>
      <StudyDescription>Desc</StudyDescription>
      <ProtocolName>P1</ProtocolName>
    </GlobalVariables>
    <MetaDataVersion OID="MDV1" Name="v1">
      <FormDef OID="F_DM" Name="Demographics" Repeating="No"/>
    </MetaDataVersion>
  </Study>
  {extra_xml}
</ODM>
"""
    with pytest.raises(ValueError, match=expected_label):
        load_from_cdisc_odm(odm_doc, strict=True)

    # Non-strict mode records an explicit warning instead of silently dropping containers
    with pytest.warns(UserWarning, match=expected_label):
        dd = load_from_cdisc_odm(odm_doc, strict=False)
    warnings_list = dd.metadata.validationWarnings
    assert any(expected_label in str(w) for w in warnings_list)
    assert any("load_odm_archive" in str(w) for w in warnings_list)


def test_load_odm_archive_strict_catches_broken_oid_references() -> None:
    """load_odm_archive(strict=True) rejects broken FormOID / UserOID references."""
    broken_xml = """<?xml version="1.0" encoding="UTF-8"?>
<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3" ODMVersion="1.3.2" FileType="Snapshot" FileOID="F1" CreationDateTime="2026-01-01T00:00:00Z">
  <Study OID="S1">
    <GlobalVariables>
      <StudyName>Study 1</StudyName>
      <StudyDescription>Desc</StudyDescription>
      <ProtocolName>P1</ProtocolName>
    </GlobalVariables>
    <MetaDataVersion OID="MDV1" Name="v1">
      <FormDef OID="F_DM" Name="Demographics" Repeating="No"/>
    </MetaDataVersion>
  </Study>
  <ClinicalData StudyOID="S1" MetaDataVersionOID="MDV1">
    <SubjectData SubjectKey="SUBJ1">
      <FormData FormOID="UNKNOWN_FORM"/>
    </SubjectData>
  </ClinicalData>
</ODM>
"""
    with pytest.raises(ValueError, match="UNKNOWN_FORM"):
        load_odm_archive(broken_xml, strict=True)


def test_defusedxml_rejects_xxe_across_odm_loaders_and_validator() -> None:
    """All inbound ODM XML entry points enforce defusedxml and block entity expansion / XXE."""
    xxe_payload = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE ODM [
  <!ENTITY xxe SYSTEM "file:///etc/passwd">
]>
<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3" ODMVersion="1.3.2" FileType="Snapshot" FileOID="F1" CreationDateTime="2026-01-01T00:00:00Z">
  <Study OID="S1">
    <GlobalVariables>
      <StudyName>&xxe;</StudyName>
      <StudyDescription>Desc</StudyDescription>
      <ProtocolName>P1</ProtocolName>
    </GlobalVariables>
    <MetaDataVersion OID="MDV1" Name="v1"/>
  </Study>
</ODM>
"""
    with pytest.raises(DefusedXmlException):
        load_from_cdisc_odm(xxe_payload)

    with pytest.raises(DefusedXmlException):
        load_odm_archive(xxe_payload)

    errors = validate_odm_xml(xxe_payload)
    assert errors and any(
        "DefusedXml" in err or "EntitiesForbidden" in err or "DTDForbidden" in err for err in errors
    )


def test_validate_odm_xml_detects_schema_violations() -> None:
    """validate_odm_xml reports XSD violations on malformed ODM 1.3.2 structures."""
    invalid_odm = """<?xml version="1.0" encoding="UTF-8"?>
<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3" ODMVersion="1.3.2" FileType="InvalidType" FileOID="F1" CreationDateTime="2026-01-01T00:00:00Z">
  <UnknownElement/>
</ODM>
"""
    errors = validate_odm_xml(invalid_odm)
    assert len(errors) >= 1


def test_validate_odm_xml_caches_compiled_xsd_schema_and_isolates_threads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """validate_odm_xml compiles the XSD once, isolates error_log across threads, and preserves XXE checks."""
    from concurrent.futures import ThreadPoolExecutor

    from lxml import etree as lxml_etree  # type: ignore[import-untyped]

    from imednet.datadict import cdisc_builders

    valid_odm = """<?xml version="1.0" encoding="UTF-8"?>
<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3" ODMVersion="1.3.2" FileType="Snapshot" FileOID="F1" CreationDateTime="2026-01-01T00:00:00Z">
  <Study OID="S1">
    <GlobalVariables>
      <StudyName>Study 1</StudyName>
      <StudyDescription>Desc</StudyDescription>
      <ProtocolName>P1</ProtocolName>
    </GlobalVariables>
    <MetaDataVersion OID="MDV1" Name="v1"/>
  </Study>
</ODM>
"""
    invalid_odm = """<?xml version="1.0" encoding="UTF-8"?>
<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3" ODMVersion="1.3.2" FileType="InvalidType" FileOID="F1" CreationDateTime="2026-01-01T00:00:00Z">
  <UnknownElement/>
</ODM>
"""
    xxe_payload = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE foo [ <!ENTITY xxe SYSTEM "file:///etc/passwd"> ]>
<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3" ODMVersion="1.3.2" FileType="Snapshot" FileOID="F1" CreationDateTime="2026-01-01T00:00:00Z">
  <Study OID="S1"><GlobalVariables><StudyName>&xxe;</StudyName><StudyDescription>D</StudyDescription><ProtocolName>P</ProtocolName></GlobalVariables></Study>
</ODM>
"""

    compile_calls = 0
    real_xml_schema = lxml_etree.XMLSchema

    def _counting_xml_schema(doc: Any) -> Any:
        nonlocal compile_calls
        compile_calls += 1
        return real_xml_schema(doc)

    monkeypatch.setattr(cdisc_builders, "_ODM_XSD_SCHEMA_CACHE", {})
    monkeypatch.setattr(lxml_etree, "XMLSchema", _counting_xml_schema)

    assert validate_odm_xml(valid_odm) == []
    assert len(validate_odm_xml(invalid_odm)) >= 1
    assert validate_odm_xml(valid_odm) == []
    assert compile_calls == 1

    payloads = [valid_odm if idx % 2 == 0 else invalid_odm for idx in range(16)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(validate_odm_xml, payloads))

    assert compile_calls == 1
    for idx, errs in enumerate(results):
        if idx % 2 == 0:
            assert errs == []
        else:
            assert len(errs) >= 1

    xxe_errors = validate_odm_xml(xxe_payload)
    assert xxe_errors and any(
        "DefusedXml" in err or "EntitiesForbidden" in err or "DTDForbidden" in err
        for err in xxe_errors
    )


def test_validate_odm_xml_skips_xsd_cleanly_when_lxml_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """validate_odm_xml skips XSD compilation cleanly when lxml raises ImportError."""
    import builtins

    valid_odm = """<?xml version="1.0" encoding="UTF-8"?>
<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3" ODMVersion="1.3.2" FileType="Snapshot" FileOID="F1" CreationDateTime="2026-01-01T00:00:00Z">
  <Study OID="S1">
    <GlobalVariables>
      <StudyName>Study 1</StudyName>
      <StudyDescription>Desc</StudyDescription>
      <ProtocolName>P1</ProtocolName>
    </GlobalVariables>
    <MetaDataVersion OID="MDV1" Name="v1"/>
  </Study>
</ODM>
"""
    real_import = builtins.__import__

    def _block_lxml(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "lxml" or name.startswith("lxml."):
            raise ImportError("No module named 'lxml'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _block_lxml)
    assert validate_odm_xml(valid_odm) == []


def test_dataset_json_v11_cdash_and_sdtm_schema_validation_and_roundtrip(tmp_path: Path) -> None:
    """Dataset-JSON v1.1 envelopes validate against official schema for both CDASH Forms and SDTM domains."""
    bundle = _sample_clinical_bundle()
    schema = get_dataset_json_schema()
    assert schema["$schema"].startswith("https://json-schema.org/draft/2020-12")

    # 1. CDASH Dataset-JSON envelope & multi-Form bundle
    cdash_bundle = build_dataset_json_bundle(
        study_key="ONCO_01",
        records=bundle["records"],  # type: ignore[arg-type]
        forms=bundle["forms"],  # type: ignore[arg-type]
        variables=bundle["variables"],  # type: ignore[arg-type]
        data_dictionary=bundle["data_dictionary"],  # type: ignore[arg-type]
        as_sdtm=False,
        mask_phi=True,
        creation_datetime="2026-03-05T00:00:00Z",
        file_oid="OID.DJ.CDASH",
    )
    assert set(cdash_bundle.datasets.keys()) == {"IG.DM", "IG.VS"}

    cdash_env = build_dataset_json_envelope(
        study_key="ONCO_01",
        records=bundle["records"],  # type: ignore[arg-type]
        forms=bundle["forms"],  # type: ignore[arg-type]
        variables=bundle["variables"],  # type: ignore[arg-type]
        data_dictionary=bundle["data_dictionary"],  # type: ignore[arg-type]
        form_whitelist=[301],
        as_sdtm=False,
        mask_phi=True,
        creation_datetime="2026-03-05T00:00:00Z",
        file_oid="OID.DJ.CDASH",
    )
    assert cdash_env.dataset_json_version == "1.1.0"
    assert validate_dataset_json(cdash_env) == []

    json_str = to_dataset_json(cdash_env)
    assert validate_dataset_json(json_str) == []
    assert "vault" not in json_str.lower()
    assert "ITEMGROUPDATASEQ" not in json_str

    dj_file = tmp_path / "cdash.dataset.json"
    to_dataset_json_file(cdash_env, dj_file)
    assert validate_dataset_json(dj_file) == []

    reloaded_env = load_dataset_json(dj_file)
    assert reloaded_env == cdash_env
    assert reloaded_env.item_group_oid == "IG.DM"
    assert reloaded_env.records == 1
    item_names = [col.name for col in reloaded_env.columns]
    assert "ITEMGROUPDATASEQ" not in item_names
    # PHI masked by default in CDASH Dataset-JSON while structural SUBJID/subjectKey/recordId remain unmasked
    pname_idx = item_names.index("patientName")
    brth_idx = item_names.index("BRTHDAT")
    subjid_idx = item_names.index("SUBJID")
    assert reloaded_env.rows[0][pname_idx] == "***MASKED***"
    assert reloaded_env.rows[0][brth_idx] == "***MASKED***"
    assert reloaded_env.rows[0][subjid_idx] == "001"

    # 2. SDTM Dataset-JSON envelope (DM and VS)
    sdtm_dm = build_dataset_json_envelope(
        study_key="ONCO_01",
        records=bundle["records"],  # type: ignore[arg-type]
        forms=bundle["forms"],  # type: ignore[arg-type]
        variables=bundle["variables"],  # type: ignore[arg-type]
        visits=bundle["visits"],  # type: ignore[arg-type]
        as_sdtm=True,
        sdtm_domain="DM",
        mask_phi=True,
        creation_datetime="2026-03-05T00:00:00Z",
    )
    assert validate_dataset_json(sdtm_dm) == []
    assert sdtm_dm.item_group_oid == "IG.DM"
    sdtm_cols = [col.name for col in sdtm_dm.columns]
    assert "ITEMGROUPDATASEQ" not in sdtm_cols
    assert "STUDYID" in sdtm_cols
    assert "DOMAIN" in sdtm_cols
    assert "USUBJID" in sdtm_cols
    if "BRTHDTC" in sdtm_cols:
        brthdtc_val = sdtm_dm.rows[0][sdtm_cols.index("BRTHDTC")]
        # SDTM BRTHDTC truncates birth date to 4-digit year under PHI masking
        assert brthdtc_val in ("1980", "***MASKED***")

    # Negative schema validation check: legacy v1.0 clinicalData.itemGroupData payload is rejected
    legacy_v10_payload = {
        "creationDateTime": "2026-03-05T00:00:00Z",
        "datasetJSONVersion": "1.1.0",
        "fileOID": "OID.LEGACY",
        "clinicalData": {
            "studyOID": "ONCO_01",
            "metaDataVersionOID": "MDV.ONCO_01",
            "itemGroupData": {
                "IG.DM": {
                    "records": 1,
                    "name": "DM",
                    "label": "Demographics",
                    "items": [
                        {
                            "OID": "ITEMGROUPDATASEQ",
                            "name": "ITEMGROUPDATASEQ",
                            "label": "Seq",
                            "type": "integer",
                        }
                    ],
                    "itemData": [[1]],
                }
            },
        },
    }
    schema_errs = validate_dataset_json(legacy_v10_payload)
    assert len(schema_errs) >= 1


def test_default_phi_masking_across_odm_clinical_audit_annotation_and_admin() -> None:
    """Default mask_phi=True scrubs PHI across ODM ItemData, AuditRecord reasons, Annotations, and AdminData."""
    bundle = _sample_clinical_bundle()
    masked_archive = build_odm_archive(
        study_key="ONCO_01",
        study=bundle["study"],  # type: ignore[arg-type]
        data_dictionary=bundle["data_dictionary"],  # type: ignore[arg-type]
        forms=bundle["forms"],  # type: ignore[arg-type]
        variables=bundle["variables"],  # type: ignore[arg-type]
        sites=bundle["sites"],  # type: ignore[arg-type]
        users=bundle["users"],  # type: ignore[arg-type]
        subjects=bundle["subjects"],  # type: ignore[arg-type]
        visits=bundle["visits"],  # type: ignore[arg-type]
        records=bundle["records"],  # type: ignore[arg-type]
        revisions=bundle["revisions"],  # type: ignore[arg-type]
        queries=bundle["queries"],  # type: ignore[arg-type]
        file_oid="OID.PHI.MASKED",
        creation_datetime="2026-03-05T00:00:00Z",
    )
    masked_xml = to_odm_xml(masked_archive)
    assert validate_odm_xml(masked_xml) == []
    assert "Alice Example" not in masked_xml
    assert "1980-07-15" not in masked_xml
    assert "jane.investigator@hospital.example" not in masked_xml
    assert "jane@clinic.example" not in masked_xml
    assert "john.doe@clinic.example" not in masked_xml
    assert "***MASKED***" in masked_xml


def test_cdisc_builder_edge_cases_coercions_and_validators(tmp_path: Path) -> None:
    """Exercise OID/datetime helpers, fallback metadata, commentless queries, coercions, and validator error paths."""
    from datetime import UTC, date, datetime
    from decimal import Decimal

    from imednet.datadict.cdisc_builders import (
        UNSCHEDULED_EVENT_OID,
        _coerce_dataset_json_cell,
        build_datadict_from_sdk_metadata,
        make_oid_slug,
        make_study_event_oid,
        make_xml_ncname,
        map_queries_to_annotations,
        map_sites_and_users_to_admin_data,
        normalize_odm_datetime,
    )

    assert make_oid_slug(None, fallback="DEF") == "DEF"
    assert make_xml_ncname("9BAD", "part:1") == "ID_9BAD_part_1"
    assert make_study_event_oid(None) == UNSCHEDULED_EVENT_OID
    assert make_study_event_oid("0") == UNSCHEDULED_EVENT_OID
    assert make_study_event_oid("SE.CUSTOM") == "SE.CUSTOM"

    assert normalize_odm_datetime(None, fallback="EPOCH") == "EPOCH"
    assert normalize_odm_datetime("   ", fallback="EPOCH") == "EPOCH"
    assert normalize_odm_datetime(date(2026, 5, 1)) == "2026-05-01T00:00:00Z"
    assert normalize_odm_datetime("05-13-2026 14:06:50") == "2026-05-13T14:06:50Z"
    assert normalize_odm_datetime("2026-05-13") == "2026-05-13T00:00:00Z"
    assert normalize_odm_datetime("not-a-timestamp") == "not-a-timestamp"

    # Metadata builder with choices, formId-only variables, and orphan formKey variables
    dd = build_datadict_from_sdk_metadata(
        "EDGE_STUDY",
        forms=[
            {"formId": 10, "formName": "IdOnlyForm"},
            {"formKey": "", "formId": None},
            {"formKey": "FORM_10", "formId": 10},
        ],
        variables=[
            {"variableName": ""},
            {
                "variableName": "STATUS_CD",
                "variableType": " integer ",
                "formId": 10,
                "choices": [
                    {"value": 1, "label": "Active"},
                    {"value": 2},
                ],
            },
            {
                "variableName": "ORPHAN_VAR",
                "variableType": "float",
                "formKey": "ORPHAN_FORM",
            },
        ],
        intervals=[
            {"intervalName": None, "intervalId": None},
            {"intervalName": "Screening", "forms": [{"formKey": "FORM_10"}]},
            {"intervalName": "Screening", "forms": []},
        ],
    )
    form_keys = {f.formKey for f in dd.forms}
    assert {"FORM_10", "ORPHAN_FORM"} <= form_keys

    # AdminData default fallback when no sites/users provided, plus inferred tokens
    empty_admin = map_sites_and_users_to_admin_data("EDGE_STUDY")
    assert empty_admin.locations[0].oid == "LOC.DEFAULT_SITE"
    assert empty_admin.users[0].oid == "USR.SYSTEM"

    inferred_admin = map_sites_and_users_to_admin_data(
        "EDGE_STUDY",
        sites=[{"siteId": None, "siteName": None}],
        users=[{"login": None, "userId": None}],
        inferred_site_tokens=[(None, None), ("SITE_99", "Site Ninety-Nine")],
        inferred_user_tokens=[None, "   ", "auditor_bot"],
    )
    assert any(loc.oid == "LOC.SITE_99" for loc in inferred_admin.locations)
    assert any(u.oid == "USR.auditor_bot" for u in inferred_admin.users)

    # Queries without comments across record+var, record-only, subject-only, and unattached scopes
    by_rv, by_r, by_s, unattached = map_queries_to_annotations(
        [
            {"annotationId": 1, "recordId": 10, "variable": "V1", "description": "Check V1"},
            {"annotationId": 2, "recordId": 10, "description": "Record query"},
            {"annotationId": 3, "subjectKey": "SUBJ-1", "description": ""},
            {"annotationId": 4, "description": "Study-level note", "type": "Manual"},
        ],
        mask_phi=True,
    )
    assert (10, "V1") in by_rv
    assert 10 in by_r
    assert "SUBJ-1" in by_s
    assert len(unattached) == 1

    # Archive with undeclared forms/vars, scalar formatting, and include_deleted=True
    edge_archive = build_odm_archive(
        "EDGE_STUDY",
        records=[
            {
                "recordId": 10,
                "subjectKey": "SUBJ-1",
                "formKey": "NEW_FORM",
                "visitId": 77,
                "deleted": True,
                "recordData": {
                    "BOOL_F": False,
                    "NAN_F": float("nan"),
                    "DT_F": datetime(2026, 3, 1, 12, 0, tzinfo=UTC),
                    "DATE_F": date(2026, 3, 1),
                    "OBJ_F": ["a", "b"],
                    "EMPTY_F": "",
                },
            }
        ],
        queries=[
            {"annotationId": 11, "recordId": 10, "description": "Record level"},
            {"annotationId": 12, "subjectKey": "SUBJ-2", "description": "Subject level"},
        ],
        include_deleted=True,
        mask_phi=False,
    )
    assert edge_archive.file_type == "Transactional"
    subj1 = next(s for s in edge_archive.clinical_data[0].subjects if s.subject_key == "SUBJ-1")
    subj1_forms = [f for se in subj1.study_events for f in se.forms]
    assert len(subj1_forms) == 1
    assert subj1_forms[0].form_oid == "NEW_FORM"
    assert subj1_forms[0].item_groups[0].transaction_type == "Remove"
    xml_bytes = to_odm_xml(edge_archive).encode("utf-8")
    assert validate_odm_xml(xml_bytes) == []

    # Coercion helpers across boolean/integer/float/string edge cases
    assert _coerce_dataset_json_cell("yes", "boolean") is True
    assert _coerce_dataset_json_cell("no", "boolean") is False
    assert _coerce_dataset_json_cell("unknown", "boolean") is None
    assert _coerce_dataset_json_cell(True, "integer") == 1
    assert _coerce_dataset_json_cell(4.0, "integer") == 4
    assert _coerce_dataset_json_cell("42", "integer") == 42
    assert _coerce_dataset_json_cell("bad", "integer") is None
    assert _coerce_dataset_json_cell(True, "float") == 1.0
    assert _coerce_dataset_json_cell(Decimal("2.5"), "float") == 2.5
    assert _coerce_dataset_json_cell("3.25", "float") == 3.25
    assert _coerce_dataset_json_cell("bad", "float") is None

    # Auto-domain SDTM Dataset-JSON (with records and empty-records fallback) + labels/enrichment CDASH
    auto_sdtm = build_dataset_json_envelope(
        "EDGE_STUDY",
        records=[
            {
                "recordId": 1,
                "subjectKey": "SUBJ-1",
                "formKey": "VS",
                "recordData": {"VSTESTCD": "HR", "VSORRES": "72"},
            }
        ],
        as_sdtm=True,
        preserve_record_id=True,
        variable_whitelist=["STUDYID", "DOMAIN", "USUBJID", "VSSEQ", "RECORD_ID"],
    )
    assert validate_dataset_json(auto_sdtm) == []

    empty_sdtm = build_dataset_json_envelope("EDGE_STUDY", records=[], as_sdtm=True)
    assert empty_sdtm.item_group_oid == "IG.DM"

    class _DummyPipeline:
        def process(self, data: dict[str, object], *, mask_phi: bool = True) -> dict[str, object]:
            return {**data, "DERIVED_COL": "ok" if mask_phi else "raw"}

    labeled_cdash = build_dataset_json_envelope(
        "EDGE_STUDY",
        data_dictionary=dd,
        records=[
            {
                "recordId": 5,
                "subjectKey": "SUBJ-1",
                "formKey": "FORM_10",
                "recordData": {"STATUS_CD": "non_int_fallback"},
            }
        ],
        use_labels_as_columns=True,
        enrichment_pipeline=_DummyPipeline(),
    )
    assert validate_dataset_json(labeled_cdash) == []
    assert "DERIVED_COL" in [c.name for c in labeled_cdash.columns]

    # Negative validation paths for validate_dataset_json and validate_odm_xml
    assert validate_dataset_json(tmp_path / "missing.json")
    assert validate_dataset_json("[1, 2, 3]") == ["Dataset-JSON root must be a JSON object"]
    assert validate_dataset_json(12345)  # type: ignore[arg-type]
    assert validate_dataset_json({"datasetJSONVersion": "1.1.0"})

    mismatch_dict = auto_sdtm.to_json_dict()
    vsseq_idx = [c["name"] for c in mismatch_dict["columns"]].index("VSSEQ")
    mismatch_dict["rows"][0][vsseq_idx] = "not-an-int"
    assert any(
        "does not match declared dataType" in e for e in validate_dataset_json(mismatch_dict)
    )

    assert validate_odm_xml(tmp_path / "missing.xml")
    assert validate_odm_xml("<<<not xml")
    assert validate_odm_xml("<WrongRoot/>") == ["Root element must be ODM, got 'WrongRoot'"]
    assert validate_odm_xml(12345)  # type: ignore[arg-type]


def test_custom_keyed_sdtm_forms_and_post_enrichment_cdash_variables() -> None:
    """build_dataset_json_envelope maps custom-keyed Forms via formName and discovers post-enrichment CDASH variables without ITEMGROUPDATASEQ."""
    from imednet.integrations.enrichment import EnrichmentPipeline
    from imednet.models.study_config import StudyConfiguration

    custom_forms = [
        Form(form_id=501, form_key="ECRF_01", form_name="Vital Signs", form_type="Visit"),
    ]
    custom_vars = [
        Variable(
            variable_id=11,
            variable_name="RAW_BP",
            label="Raw Systolic BP",
            variable_type="int",
            form_id=501,
            form_key="ECRF_01",
            sequence=1,
        )
    ]
    records = [
        Record(
            record_id=701,
            study_key="CUSTOM_ST",
            subject_id=10,
            subject_key="SUBJ-01",
            site_id=1,
            form_id=501,
            form_key="ECRF_01",
            visit_id=1,
            record_data={"RAW_BP": 128, "VSTESTCD": "SYSBP", "VSORRES": "128"},
        )
    ]

    sdtm_env = build_dataset_json_envelope(
        "CUSTOM_ST",
        records=records,
        forms=custom_forms,
        as_sdtm=True,
    )
    assert validate_dataset_json(sdtm_env) == []
    assert sdtm_env.item_group_oid == "IG.VS"
    assert sdtm_env.name == "VS"
    assert sdtm_env.records == 1
    sdtm_col_names = [c.name for c in sdtm_env.columns]
    assert "VSSEQ" in sdtm_col_names
    assert "ITEMGROUPDATASEQ" not in sdtm_col_names

    from imednet.models.study_config import MappingRule

    cfg = StudyConfiguration(
        study_key="CUSTOM_ST",
        mappings=[
            MappingRule(
                domain="VS",
                source_form_key="ECRF_01",
                source_variable_name="RAW_BP",
                target_field="MAPPED_SYSBP",
            )
        ],
    )
    pipeline = EnrichmentPipeline(cfg)
    cdash_env = build_dataset_json_envelope(
        "CUSTOM_ST",
        records=records,
        forms=custom_forms,
        variables=custom_vars,
        as_sdtm=False,
        enrichment_pipeline=pipeline,
    )
    assert validate_dataset_json(cdash_env) == []
    cdash_col_names = [c.name for c in cdash_env.columns]
    assert "MAPPED_SYSBP" in cdash_col_names
    assert "ITEMGROUPDATASEQ" not in cdash_col_names
    mapped_idx = cdash_col_names.index("MAPPED_SYSBP")
    assert cdash_env.rows[0][mapped_idx] == 128


def test_odm_132_rejects_direct_subject_formdata_and_snapshot_remove_and_preserves_forward_ids() -> (
    None
):
    """validate_odm_xml rejects direct SubjectData/FormData and Snapshot TransactionType=Remove while preserving forward AuditRecordID/AnnotationID."""
    direct_formdata_xml = """<?xml version="1.0" encoding="UTF-8"?>
<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3" ODMVersion="1.3.2" FileType="Snapshot" FileOID="F1" CreationDateTime="2026-01-01T00:00:00Z">
  <Study OID="S1">
    <GlobalVariables>
      <StudyName>S1</StudyName>
      <StudyDescription>D</StudyDescription>
      <ProtocolName>P1</ProtocolName>
    </GlobalVariables>
    <MetaDataVersion OID="MDV.1" Name="v1">
      <FormDef OID="DM" Name="Demographics" Repeating="No">
        <ItemGroupRef ItemGroupOID="IG.DM" Mandatory="No"/>
      </FormDef>
      <ItemGroupDef OID="IG.DM" Name="DM" Repeating="No">
        <ItemRef ItemOID="IT.SUBJID" Mandatory="No"/>
      </ItemGroupDef>
      <ItemDef OID="IT.SUBJID" Name="SUBJID" DataType="text"/>
    </MetaDataVersion>
  </Study>
  <ClinicalData StudyOID="S1" MetaDataVersionOID="MDV.1">
    <SubjectData SubjectKey="SUBJ-1">
      <FormData FormOID="DM">
        <ItemGroupData ItemGroupOID="IG.DM">
          <ItemData ItemOID="IT.SUBJID" Value="001"/>
        </ItemGroupData>
      </FormData>
    </SubjectData>
  </ClinicalData>
</ODM>
"""
    assert validate_odm_xml(direct_formdata_xml) != []

    snapshot_remove_xml = """<?xml version="1.0" encoding="UTF-8"?>
<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3" ODMVersion="1.3.2" FileType="Snapshot" FileOID="F1" CreationDateTime="2026-01-01T00:00:00Z">
  <Study OID="S1">
    <GlobalVariables>
      <StudyName>S1</StudyName>
      <StudyDescription>D</StudyDescription>
      <ProtocolName>P1</ProtocolName>
    </GlobalVariables>
    <MetaDataVersion OID="MDV.1" Name="v1">
      <StudyEventDef OID="SE.UNSCHEDULED" Name="Unscheduled" Repeating="Yes" Type="Unscheduled">
        <FormRef FormOID="DM" Mandatory="No"/>
      </StudyEventDef>
      <FormDef OID="DM" Name="Demographics" Repeating="No">
        <ItemGroupRef ItemGroupOID="IG.DM" Mandatory="No"/>
      </FormDef>
      <ItemGroupDef OID="IG.DM" Name="DM" Repeating="No">
        <ItemRef ItemOID="IT.SUBJID" Mandatory="No"/>
      </ItemGroupDef>
      <ItemDef OID="IT.SUBJID" Name="SUBJID" DataType="text"/>
    </MetaDataVersion>
  </Study>
  <ClinicalData StudyOID="S1" MetaDataVersionOID="MDV.1">
    <SubjectData SubjectKey="SUBJ-1">
      <StudyEventData StudyEventOID="SE.UNSCHEDULED">
        <FormData FormOID="DM">
          <ItemGroupData ItemGroupOID="IG.DM" TransactionType="Remove"/>
        </FormData>
      </StudyEventData>
    </SubjectData>
  </ClinicalData>
</ODM>
"""
    remove_errs = validate_odm_xml(snapshot_remove_xml)
    assert any('TransactionType="Remove"' in e for e in remove_errs)
    transactional_xml = snapshot_remove_xml.replace(
        'FileType="Snapshot"', 'FileType="Transactional"'
    )
    assert validate_odm_xml(transactional_xml) == []

    # Verify build_odm_archive + write_odm_xml_stream preserve forward AuditRecordID and AnnotationID
    bundle = _sample_clinical_bundle()
    archive = build_odm_archive(
        study_key="ONCO_01",
        study=bundle["study"],  # type: ignore[arg-type]
        data_dictionary=bundle["data_dictionary"],  # type: ignore[arg-type]
        forms=bundle["forms"],  # type: ignore[arg-type]
        variables=bundle["variables"],  # type: ignore[arg-type]
        sites=bundle["sites"],  # type: ignore[arg-type]
        users=bundle["users"],  # type: ignore[arg-type]
        subjects=bundle["subjects"],  # type: ignore[arg-type]
        visits=bundle["visits"],  # type: ignore[arg-type]
        records=bundle["records"],  # type: ignore[arg-type]
        revisions=bundle["revisions"],  # type: ignore[arg-type]
        queries=bundle["queries"],  # type: ignore[arg-type]
    )
    buf = io.StringIO()
    write_odm_xml_stream(archive, buf)
    streamed_xml = buf.getvalue()
    assert validate_odm_xml(streamed_xml) == []
    assert 'AuditRecordID="AR_9002_1"' in streamed_xml
    assert 'AnnotationID="ANN_8001_1"' in streamed_xml
    assert 'ID="AR_9002_1"' in streamed_xml
    assert 'ID="ANN_8001_1"' in streamed_xml


def test_odm_roundtrip_preserves_prefixed_ig_and_item_oids_and_masks_phi() -> None:
    """Round-tripping an ODM 1.3.2 archive with IG.DM and IT.DM.* OIDs preserves OIDs under strict=True and masks IT.DM.PATNAME and IT.DM.SSN."""
    inbound_odm = """<?xml version="1.0" encoding="UTF-8"?>
<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3" ODMVersion="1.3.2" FileType="Snapshot" FileOID="OID.EXT.DM" CreationDateTime="2026-03-10T00:00:00Z">
  <Study OID="EXT_STUDY">
    <GlobalVariables>
      <StudyName>External ODM Study</StudyName>
      <StudyDescription>Prefixed OID round-trip</StudyDescription>
      <ProtocolName>EXT-01</ProtocolName>
    </GlobalVariables>
    <MetaDataVersion OID="MDV.EXT" Name="v1">
      <StudyEventDef OID="SE.BASELINE" Name="Baseline" Repeating="No" Type="Scheduled">
        <FormRef FormOID="F.DM" Mandatory="Yes"/>
      </StudyEventDef>
      <FormDef OID="F.DM" Name="Demographics" Repeating="No">
        <ItemGroupRef ItemGroupOID="IG.DM" Mandatory="Yes"/>
      </FormDef>
      <ItemGroupDef OID="IG.DM" Name="Demographics" Repeating="No">
        <ItemRef ItemOID="IT.DM.SUBJID" Mandatory="Yes" OrderNumber="1"/>
        <ItemRef ItemOID="IT.DM.PATNAME" Mandatory="No" OrderNumber="2"/>
        <ItemRef ItemOID="IT.DM.SSN" Mandatory="No" OrderNumber="3"/>
        <ItemRef ItemOID="IT.DM.SEX" Mandatory="No" OrderNumber="4"/>
      </ItemGroupDef>
      <ItemDef OID="IT.DM.SUBJID" Name="SUBJID" DataType="text">
        <Question><TranslatedText>Subject Identifier</TranslatedText></Question>
      </ItemDef>
      <ItemDef OID="IT.DM.PATNAME" Name="PATNAME" DataType="text">
        <Question><TranslatedText>Patient Legal Name</TranslatedText></Question>
      </ItemDef>
      <ItemDef OID="IT.DM.SSN" Name="SSN" DataType="text">
        <Question><TranslatedText>Social Security Number</TranslatedText></Question>
      </ItemDef>
      <ItemDef OID="IT.DM.SEX" Name="SEX" DataType="text">
        <Question><TranslatedText>Sex</TranslatedText></Question>
      </ItemDef>
    </MetaDataVersion>
  </Study>
  <ClinicalData StudyOID="EXT_STUDY" MetaDataVersionOID="MDV.EXT">
    <SubjectData SubjectKey="SUBJ-777">
      <StudyEventData StudyEventOID="SE.BASELINE">
        <FormData FormOID="F.DM">
          <ItemGroupData ItemGroupOID="IG.DM" ItemGroupRepeatKey="1">
            <ItemData ItemOID="IT.DM.SUBJID" Value="777"/>
            <ItemData ItemOID="IT.DM.PATNAME" Value="RobertSensitive"/>
            <ItemData ItemOID="IT.DM.SSN" Value="123-45-6789"/>
            <ItemData ItemOID="IT.DM.SEX" Value="M"/>
          </ItemGroupData>
        </FormData>
      </StudyEventData>
    </SubjectData>
  </ClinicalData>
</ODM>
"""
    loaded_arch = load_odm_archive(inbound_odm, strict=True)
    dm_form = loaded_arch.data_dictionary.forms[0]
    assert dm_form.extraAttributes.get("itemGroupOID") == "IG.DM"
    var_oids = {v.variableName: v.extraAttributes.get("itemOID") for v in dm_form.variables}
    assert var_oids["PATNAME"] == "IT.DM.PATNAME"
    assert var_oids["SSN"] == "IT.DM.SSN"

    re_emitted_masked = to_odm_xml(loaded_arch, mask_phi=True)
    assert validate_odm_xml(re_emitted_masked) == []
    assert "RobertSensitive" not in re_emitted_masked
    assert "123-45-6789" not in re_emitted_masked

    strict_reloaded = load_odm_archive(re_emitted_masked, strict=True)
    ig = strict_reloaded.clinical_data[0].subjects[0].study_events[0].forms[0].item_group_data[0]
    assert ig.item_group_oid == "IG.DM"
    masked_items = {it.item_oid: it.value for it in ig.items}
    assert masked_items["IT.DM.SUBJID"] == "777"
    assert masked_items["IT.DM.PATNAME"] == "***MASKED***"
    assert masked_items["IT.DM.SSN"] == "***MASKED***"
    assert masked_items["IT.DM.SEX"] == "M"


def test_odm_132_xsd_temporal_comparator_softhard_facets_and_mm_dd_yyyy_normalization() -> None:
    """validate_odm_xml rejects non-ISO dates and invalid Comparator/SoftHard while normalize_odm_datetime parses MM-DD-YYYY."""
    from imednet.datadict.cdisc_builders import normalize_odm_datetime

    assert normalize_odm_datetime("03-15-2026") == "2026-03-15T00:00:00Z"
    assert normalize_odm_datetime("03/15/2026") == "2026-03-15T00:00:00Z"
    assert normalize_odm_datetime("not-a-timestamp") == "not-a-timestamp"

    valid_xml = """<?xml version="1.0" encoding="UTF-8"?>
<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3" ODMVersion="1.3.2" FileType="Snapshot" FileOID="OID.FACET" CreationDateTime="2026-03-15T00:00:00Z" AsOfDateTime="2026-03-15T12:30:00+00:00">
  <Study OID="S_FACET">
    <GlobalVariables>
      <StudyName>S_FACET</StudyName>
      <StudyDescription>Facet checks</StudyDescription>
      <ProtocolName>P_FACET</ProtocolName>
    </GlobalVariables>
    <MetaDataVersion OID="MDV.1" Name="v1">
      <StudyEventDef OID="SE.1" Name="Visit 1" Repeating="No" Type="Scheduled">
        <FormRef FormOID="F.VS" Mandatory="Yes"/>
      </StudyEventDef>
      <FormDef OID="F.VS" Name="Vital Signs" Repeating="No">
        <ItemGroupRef ItemGroupOID="IG.VS" Mandatory="Yes"/>
      </FormDef>
      <ItemGroupDef OID="IG.VS" Name="VS" Repeating="No">
        <ItemRef ItemOID="IT.HR" Mandatory="Yes"/>
      </ItemGroupDef>
      <ItemDef OID="IT.HR" Name="HR" DataType="integer">
        <RangeCheck Comparator="GE" SoftHard="Soft">
          <CheckValue>40</CheckValue>
        </RangeCheck>
      </ItemDef>
    </MetaDataVersion>
  </Study>
  <AdminData StudyOID="S_FACET">
    <User OID="USR.1"><FullName>Auditor</FullName></User>
    <Location OID="LOC.1" Name="Site 1" LocationType="Site">
      <MetaDataVersionRef StudyOID="S_FACET" MetaDataVersionOID="MDV.1" EffectiveDate="2026-03-15"/>
    </Location>
  </AdminData>
  <ClinicalData StudyOID="S_FACET" MetaDataVersionOID="MDV.1">
    <AuditRecords>
      <AuditRecord ID="AR_1">
        <UserRef UserOID="USR.1"/>
        <LocationRef LocationOID="LOC.1"/>
        <DateTimeStamp>2026-03-15T08:00:00Z</DateTimeStamp>
      </AuditRecord>
    </AuditRecords>
  </ClinicalData>
</ODM>
"""
    assert validate_odm_xml(valid_xml) == []

    assert (
        validate_odm_xml(
            valid_xml.replace(
                'CreationDateTime="2026-03-15T00:00:00Z"', 'CreationDateTime="03-15-2026"'
            )
        )
        != []
    )
    assert (
        validate_odm_xml(
            valid_xml.replace(
                'AsOfDateTime="2026-03-15T12:30:00+00:00"', 'AsOfDateTime="03-15-2026"'
            )
        )
        != []
    )
    assert (
        validate_odm_xml(
            valid_xml.replace(
                "<DateTimeStamp>2026-03-15T08:00:00Z</DateTimeStamp>",
                "<DateTimeStamp>03-15-2026</DateTimeStamp>",
            )
        )
        != []
    )
    assert (
        validate_odm_xml(
            valid_xml.replace('EffectiveDate="2026-03-15"', 'EffectiveDate="03-15-2026"')
        )
        != []
    )
    assert validate_odm_xml(valid_xml.replace('Comparator="GE"', 'Comparator="APPROX"')) != []
    assert validate_odm_xml(valid_xml.replace('SoftHard="Soft"', 'SoftHard="Medium"')) != []


def test_duplicate_xs_id_collision_suffixes_and_reference_updates() -> None:
    """make_xml_ncname, build_odm_archive, and emit deduplicate colliding xs:IDs and update AuditRecordID/AnnotationID."""
    from defusedxml.ElementTree import fromstring

    from imednet.datadict.cdisc_builders import make_xml_ncname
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
        OdmStudyEventData,
        OdmSubjectData,
        OdmUser,
    )

    seen_ids: set[str] = set()
    assert make_xml_ncname("AR", "10_1", used_ids=seen_ids) == "AR_10_1"
    assert make_xml_ncname("AR", "10:1", used_ids=seen_ids) == "AR_10_1_2"
    assert make_xml_ncname("AR", "10/1", used_ids=seen_ids) == "AR_10_1_3"

    # Colliding revisions and queries in build_odm_archive receive unique IDs and matching ItemData refs
    colliding_archive = build_odm_archive(
        "COLLIDE_STUDY",
        records=[
            {
                "recordId": 10,
                "subjectKey": "SUBJ-1",
                "formKey": "VS",
                "recordData": {"HR": 70, "BP": 120},
            }
        ],
        revisions=[
            {
                "recordRevisionId": 500,
                "recordId": 10,
                "recordRevision": 1,
                "user": "u1",
                "dateCreated": "03-15-2026",
            },
            {
                "recordRevisionId": 501,
                "recordId": 10,
                "recordRevision": 1,
                "user": "u1",
                "dateCreated": "03-16-2026",
            },
        ],
        queries=[
            {
                "annotationId": "700_1",
                "recordId": 10,
                "variable": "HR",
                "description": "First query",
            },
            {
                "annotationId": "700:1",
                "recordId": 10,
                "variable": "BP",
                "description": "Second query",
            },
        ],
    )
    xml_built = to_odm_xml(colliding_archive)
    assert validate_odm_xml(xml_built) == []
    reloaded_built = load_odm_archive(xml_built, strict=True)
    pool_ar_ids = [ar.id for ar in reloaded_built.clinical_data[0].audit_records]
    pool_ann_ids = [ann.id for ann in reloaded_built.clinical_data[0].annotations]
    assert len(pool_ar_ids) == len(set(pool_ar_ids)) == 2
    assert len(pool_ann_ids) == len(set(pool_ann_ids)) == 2

    # Direct emission with duplicate pool and inline IDs deduplicates all xs:IDs and updates ItemData pointers
    from imednet.datadict.models import Form as DdForm
    from imednet.datadict.models import Metadata
    from imednet.datadict.models import Variable as DdVariable

    dd = DataDictionary(
        metadata=Metadata(studyKey="DUP_EMIT", source="cdisc_odm"),
        forms=[
            DdForm(
                formKey="VS",
                formName="Vital Signs",
                variables=[
                    DdVariable(variableName="HR", label="HR", variableType="Integer", sequence=1),
                    DdVariable(variableName="BP", label="BP", variableType="Integer", sequence=2),
                ],
            )
        ],
    )
    dup_arch = OdmArchive(
        fileOID="OID.DUP",
        creationDateTime="2026-03-15T00:00:00Z",
        metaDataVersionOID="MDV.1",
        dataDictionary=dd,
        adminData=(
            OdmAdminData(
                studyOID="DUP_EMIT",
                users=(OdmUser(oid="USR.1", fullName="User 1"),),
                locations=(OdmLocation(oid="LOC.1", name="Site 1"),),
            ),
        ),
        clinicalData=(
            OdmClinicalData(
                studyOID="DUP_EMIT",
                metaDataVersionOID="MDV.1",
                subjects=(
                    OdmSubjectData(
                        subjectKey="SUBJ-1",
                        auditRecord=OdmAuditRecord(
                            id="AR_DUP",
                            userOID="USR.1",
                            locationOID="LOC.1",
                            dateTimeStamp="2026-03-15T01:00:00Z",
                        ),
                        annotations=(
                            OdmAnnotation(seqNum=1, id="ANN_DUP", comment="Inline subj note"),
                        ),
                        studyEvents=(
                            OdmStudyEventData(
                                studyEventOID="SE.UNSCHEDULED",
                                forms=(
                                    OdmFormData(
                                        formOID="VS",
                                        itemGroups=(
                                            OdmItemGroupData(
                                                itemGroupOID="IG_VS",
                                                items=(
                                                    OdmItemData(
                                                        itemOID="HR",
                                                        value="72",
                                                        auditRecordID="AR_DUP",
                                                        annotationID="ANN_DUP",
                                                    ),
                                                ),
                                            ),
                                        ),
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
                auditRecords=(
                    OdmAuditRecord(
                        id="AR_DUP",
                        userOID="USR.1",
                        locationOID="LOC.1",
                        dateTimeStamp="2026-03-15T02:00:00Z",
                    ),
                    OdmAuditRecord(
                        id="AR_DUP",
                        userOID="USR.1",
                        locationOID="LOC.1",
                        dateTimeStamp="2026-03-15T03:00:00Z",
                    ),
                ),
                annotations=(
                    OdmAnnotation(seqNum=1, id="ANN_DUP", comment="Pool 1"),
                    OdmAnnotation(seqNum=2, id="ANN_DUP", comment="Pool 2"),
                ),
            ),
        ),
    )
    emitted_dup_xml = to_odm_xml(dup_arch, mask_phi=False)
    assert validate_odm_xml(emitted_dup_xml) == []
    root = fromstring(emitted_dup_xml)
    all_ids = [el.attrib["ID"] for el in root.iter() if "ID" in el.attrib]
    assert len(all_ids) == len(set(all_ids)) == 6
    assert {"AR_DUP", "AR_DUP_2", "AR_DUP_3", "ANN_DUP", "ANN_DUP_2", "ANN_DUP_3"} == set(all_ids)
    hr_el = root.find(".//{http://www.cdisc.org/ns/odm/v1.3}ItemData[@ItemOID='HR']")
    assert hr_el is not None
    assert hr_el.attrib["AuditRecordID"] == "AR_DUP_2"
    assert hr_el.attrib["AnnotationID"] == "ANN_DUP_2"
    load_odm_archive(emitted_dup_xml, strict=True)


def test_dataset_json_scalar_types_coercion_strict_timestamps_and_single_pass_validation(
    tmp_path: Path,
) -> None:
    """Verify Variable type mapping, targetDataType propagation, string scalar coercion, strict creation_datetime, multi-dataset ValueError guards, and single-pass validation."""
    import json
    from datetime import time

    from imednet.datadict.cdisc_builders import (
        _infer_dataset_json_type_from_variable_type,
        build_dataset_json_bundle,
        build_dataset_json_envelope,
        load_dataset_json,
        normalize_odm_datetime,
        to_dataset_json,
        validate_dataset_json,
    )

    assert _infer_dataset_json_type_from_variable_type("Integer") == "integer"
    assert _infer_dataset_json_type_from_variable_type("Float") == "float"
    assert _infer_dataset_json_type_from_variable_type("Boolean") == "boolean"
    assert _infer_dataset_json_type_from_variable_type("Date") == "date"
    assert _infer_dataset_json_type_from_variable_type("DateTime") == "datetime"
    assert _infer_dataset_json_type_from_variable_type("Time") == "time"
    assert _infer_dataset_json_type_from_variable_type("File") == "URI"
    assert _infer_dataset_json_type_from_variable_type("Decimal") == "decimal"
    assert _infer_dataset_json_type_from_variable_type("double") == "double"
    assert _infer_dataset_json_type_from_variable_type("URI") == "URI"

    # normalize_odm_datetime converts MM-DD-YYYY dates/timestamps and offsets to UTC ISO-8601
    assert normalize_odm_datetime("03-15-2026") == "2026-03-15T00:00:00Z"
    assert normalize_odm_datetime("03/15/2026 09:30:15") == "2026-03-15T09:30:15Z"
    assert normalize_odm_datetime("2026-03-15T16:30:00+02:00") == "2026-03-15T14:30:00Z"
    assert normalize_odm_datetime("2026-03-15T10:30:00-0400") == "2026-03-15T14:30:00Z"
    with pytest.raises(ValueError, match="ISO-8601"):
        normalize_odm_datetime("not-a-timestamp", strict=True)
    with pytest.raises(ValueError, match="ISO-8601"):
        normalize_odm_datetime("   ", strict=True)
    with pytest.raises(ValueError, match="ISO-8601"):
        build_dataset_json_bundle("S_BAD_DT", creation_datetime="invalid-dt")
    with pytest.raises(ValueError, match="XSD validation"):
        build_odm_archive("S_BAD_DT", creation_datetime="invalid-dt")

    forms = [
        {"formId": 1, "formKey": "EMPTY_F", "formName": "Empty Form"},
        {"formId": 2, "formKey": "VS", "formName": "Vital Signs"},
    ]
    variables = [
        {
            "variableName": "HR",
            "label": "Heart Rate",
            "variableType": "Integer",
            "formId": 2,
            "formKey": "VS",
            "sequence": 1,
        },
        {
            "variableName": "TEMP",
            "label": "Temperature",
            "variableType": "Float",
            "formId": 2,
            "formKey": "VS",
            "sequence": 2,
        },
        {
            "variableName": "FASTING",
            "label": "Fasting",
            "variableType": "Boolean",
            "formId": 2,
            "formKey": "VS",
            "sequence": 3,
        },
        {
            "variableName": "VSDAT",
            "label": "Assessment Date",
            "variableType": "Date",
            "formId": 2,
            "formKey": "VS",
            "sequence": 4,
        },
        {
            "variableName": "VSDTM",
            "label": "Assessment DateTime",
            "variableType": "DateTime",
            "formId": 2,
            "formKey": "VS",
            "sequence": 5,
        },
        {
            "variableName": "VSTIM",
            "label": "Assessment Time",
            "variableType": "Time",
            "formId": 2,
            "formKey": "VS",
            "sequence": 6,
        },
        {
            "variableName": "ECG_DOC",
            "label": "ECG Attachment",
            "variableType": "File",
            "formId": 2,
            "formKey": "VS",
            "sequence": 7,
        },
        {
            "variableName": "DOSE_DEC",
            "label": "Exact Dose",
            "variableType": "Decimal",
            "formId": 2,
            "formKey": "VS",
            "sequence": 8,
            "extraAttributes": {"targetDataType": "decimal"},
        },
        {
            "variableName": "BRTHDAT",
            "label": "Birth Date",
            "variableType": "Date",
            "formId": 2,
            "formKey": "VS",
            "sequence": 9,
            "extraAttributes": {"targetDataType": "integer"},
        },
        {
            "variableName": "BAD_NUM",
            "label": "Unparseable Integer",
            "variableType": "Integer",
            "formId": 2,
            "formKey": "VS",
            "sequence": 10,
            "extraAttributes": {"targetDataType": "integer"},
        },
    ]
    records = [
        {
            "recordId": 100,
            "subjectKey": "SUBJ-01",
            "formId": 2,
            "formKey": "VS",
            "dateModified": "03-15-2026 14:30:00",
            "recordData": {
                "HR": "72",
                "TEMP": "98.6",
                "FASTING": "true",
                "VSDAT": "03-15-2026",
                "VSDTM": "03-15-2026 08:15:30",
                "VSTIM": time(8, 15, 30),
                "ECG_DOC": "https://edc.example/files/ecg-100.pdf",
                "DOSE_DEC": "12.50",
                "BRTHDAT": "1980-07-15",
                "BAD_NUM": "UNKNOWN",
            },
        }
    ]

    # Unscoped multi-Form call to build_dataset_json_envelope must raise ValueError even if first Form is empty
    with pytest.raises(ValueError, match="datasets"):
        build_dataset_json_envelope(
            "S_TYPED",
            records=records,
            forms=forms,
            variables=variables,
        )

    vs_env = build_dataset_json_envelope(
        "S_TYPED",
        records=records,
        forms=forms,
        variables=variables,
        form_key="VS",
        creation_datetime="03-16-2026",
    )
    assert vs_env.dataset_json_creation_datetime == "2026-03-16T00:00:00Z"
    assert validate_dataset_json(vs_env) == []

    cols_by_name = {c.name: c for c in vs_env.columns}
    row_dict = dict(zip([c.name for c in vs_env.columns], vs_env.rows[0], strict=True))

    assert cols_by_name["HR"].data_type == "integer"
    assert row_dict["HR"] == 72
    assert cols_by_name["TEMP"].data_type == "float"
    assert row_dict["TEMP"] == 98.6
    assert cols_by_name["FASTING"].data_type == "boolean"
    assert row_dict["FASTING"] is True
    assert cols_by_name["VSDAT"].data_type == "date"
    assert row_dict["VSDAT"] == "2026-03-15"
    assert cols_by_name["VSDTM"].data_type == "datetime"
    assert row_dict["VSDTM"] == "2026-03-15T08:15:30Z"
    assert cols_by_name["VSTIM"].data_type == "time"
    assert row_dict["VSTIM"] == "08:15:30"
    assert cols_by_name["ECG_DOC"].data_type == "URI"
    assert row_dict["ECG_DOC"] == "https://edc.example/files/ecg-100.pdf"
    assert cols_by_name["DOSE_DEC"].data_type == "decimal"
    assert cols_by_name["DOSE_DEC"].target_data_type == "decimal"
    assert row_dict["DOSE_DEC"] == "12.50"

    # Default PHI masking turns BRTHDAT into ***MASKED*** and widens only that column to string
    assert cols_by_name["BRTHDAT"].data_type == "string"
    assert cols_by_name["BRTHDAT"].target_data_type is None
    assert row_dict["BRTHDAT"] == "***MASKED***"

    # Unparseable integer cell widens BAD_NUM to string and clears targetDataType
    assert cols_by_name["BAD_NUM"].data_type == "string"
    assert cols_by_name["BAD_NUM"].target_data_type is None
    assert row_dict["BAD_NUM"] == "UNKNOWN"

    # Single-pass validate_dataset_json reports schema/timestamp, duplicate column name/itemOID, and mistyped cells together
    broken_payload = vs_env.to_json_dict()
    broken_payload["datasetJSONCreationDateTime"] = "03-16-2026"
    dup_col = dict(broken_payload["columns"][0])
    broken_payload["columns"].append(dup_col)
    broken_payload["rows"] = [[*broken_payload["rows"][0], 12345]]

    all_errors = validate_dataset_json(broken_payload)
    assert any("datasetJSONCreationDateTime" in err for err in all_errors)
    assert any("Duplicate column name" in err for err in all_errors)
    assert any("Duplicate itemOID" in err for err in all_errors)
    assert any("does not match declared dataType" in err for err in all_errors)

    # load_dataset_json and to_dataset_json reject invalid documents
    broken_file = tmp_path / "broken.dataset.json"
    broken_file.write_text(json.dumps(broken_payload), encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid CDISC Dataset-JSON v1.1"):
        load_dataset_json(broken_file)

    bypassed_env = DatasetJsonEnvelope.model_construct(
        dataset_json_creation_datetime="not-iso",
        dataset_json_version="1.1.0",
        item_group_oid="IG.VS",
        records=1,
        name="VS",
        label="Vital Signs",
        columns=(
            DatasetJsonColumn(itemOID="IT.VS.HR", name="HR", label="HR", dataType="integer"),
            DatasetJsonColumn(itemOID="IT.VS.HR", name="HR", label="HR", dataType="integer"),
        ),
        rows=(("bad", "bad"),),
    )
    with pytest.raises(ValueError, match="Invalid CDISC Dataset-JSON v1.1"):
        to_dataset_json(bypassed_env)


def test_lossless_odm_archive_multi_mdv_signatures_refdata_codelists_and_spi_exports() -> None:
    """load_odm_archive and to_odm_xml round-trip multiple MetaDataVersions, <Include>, multi-group forms, typed ReferenceData + audits/annotations, 21 CFR Part 11 signatures, CodeList Rank/SASFormatName, and CDASH Aliases."""
    from imednet.datadict import (
        Alias,
        CodeList,
        ItemGroup,
        OdmMetaDataVersion,
        OdmMetaDataVersionInclude,
        OdmSignature,
        OdmSignatureDef,
        load_odm_archive,
        to_odm_xml,
        validate_odm_xml,
    )
    from imednet.spi import cdisc as spi_cdisc
    from imednet.spi import models as spi_models

    # Verify SPI re-exports match core models
    for sym in (
        "OdmArchive",
        "OdmMetaDataVersion",
        "OdmMetaDataVersionInclude",
        "OdmSignature",
        "OdmSignatureDef",
    ):
        assert getattr(spi_cdisc, sym) is not None
        assert getattr(spi_models, sym) is not None
    assert Alias is not None and CodeList is not None and ItemGroup is not None
    assert (
        OdmMetaDataVersion is not None
        and OdmMetaDataVersionInclude is not None
        and OdmSignature is not None
        and OdmSignatureDef is not None
    )

    rich_odm_xml = """<?xml version="1.0" encoding="UTF-8"?>
<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3"
     FileType="Transactional"
     FileOID="FILE.LOSSLESS.01"
     CreationDateTime="2026-04-01T12:00:00Z"
     ODMVersion="1.3.2">
  <Study OID="STUDY.LOSSLESS">
    <GlobalVariables>
      <StudyName>Lossless Exchange Study</StudyName>
      <StudyDescription>Full ODM 1.3.2 Archive</StudyDescription>
      <ProtocolName>PROTO-LOSSLESS</ProtocolName>
    </GlobalVariables>
    <MetaDataVersion OID="MDV.1.0" Name="Protocol v1.0" Description="Initial">
      <Protocol>
        <Description><TranslatedText xml:lang="en">Protocol Desc</TranslatedText></Description>
        <StudyEventRef StudyEventOID="SE.BASE" OrderNumber="1" Mandatory="Yes"/>
        <Alias Context="CDASH" Name="PROT_ALIAS"/>
      </Protocol>
      <StudyEventDef OID="SE.BASE" Name="Baseline" Repeating="No" Type="Scheduled">
        <Description><TranslatedText xml:lang="en">Baseline Visit</TranslatedText></Description>
        <FormRef FormOID="FORM.PE" OrderNumber="1" Mandatory="Yes"/>
        <Alias Context="SDTM" Name="VISIT1"/>
      </StudyEventDef>
      <FormDef OID="FORM.PE" Name="Physical Exam" Repeating="No">
        <Description><TranslatedText xml:lang="en">Multi-group PE form</TranslatedText></Description>
        <ItemGroupRef ItemGroupOID="IG.PE.HEADER" OrderNumber="1" Mandatory="Yes"/>
        <ItemGroupRef ItemGroupOID="IG.PE.VITALS" OrderNumber="2" Mandatory="No"/>
        <Alias Context="CDASH" Name="PE"/>
      </FormDef>
      <ItemGroupDef OID="IG.PE.HEADER" Name="Exam Header" Repeating="No" SASDatasetName="PEHDR" Origin="CRF" Role="Header" Purpose="Tabulation" Comment="Header group">
        <Description><TranslatedText xml:lang="en">PE Header</TranslatedText></Description>
        <ItemRef ItemOID="IT.PEDAT" OrderNumber="1" Mandatory="Yes" Role="Timing"/>
        <Alias Context="CDASH" Name="PE_HDR"/>
      </ItemGroupDef>
      <ItemGroupDef OID="IG.PE.VITALS" Name="Exam Vitals" Repeating="Yes" Domain="VS" Origin="eDT" Role="Measurement">
        <ItemRef ItemOID="IT.SYSBP" OrderNumber="1" Mandatory="Yes"/>
        <ItemRef ItemOID="IT.POS" OrderNumber="2" Mandatory="No"/>
      </ItemGroupDef>
      <ItemGroupDef OID="IG.REF.NORMAL" Name="Lab Normal Ranges" Repeating="Yes" Origin="Assigned" Role="Reference">
        <Description><TranslatedText xml:lang="en">Standalone Reference Table</TranslatedText></Description>
        <ItemRef ItemOID="IT.REF.TEST" OrderNumber="1" Mandatory="Yes"/>
        <ItemRef ItemOID="IT.REF.ULN" OrderNumber="2" Mandatory="Yes"/>
      </ItemGroupDef>
      <ItemDef OID="IT.PEDAT" Name="PEDAT" DataType="date" SASFieldName="PEDAT">
        <Question><TranslatedText xml:lang="en">Exam Date</TranslatedText></Question>
        <RangeCheck Comparator="GE" SoftHard="Soft">
          <CheckValue>2026-01-01</CheckValue>
          <ErrorMessage><TranslatedText xml:lang="en">Before 2026</TranslatedText></ErrorMessage>
        </RangeCheck>
        <Alias Context="CDASH" Name="PEDAT"/>
      </ItemDef>
      <ItemDef OID="IT.SYSBP" Name="SYSBP" DataType="integer" Length="3">
        <Question><TranslatedText xml:lang="en">Systolic BP</TranslatedText></Question>
        <RangeCheck Comparator="GE" SoftHard="Hard">
          <CheckValue>50</CheckValue>
        </RangeCheck>
        <RangeCheck Comparator="LE" SoftHard="Soft">
          <CheckValue>220</CheckValue>
        </RangeCheck>
      </ItemDef>
      <ItemDef OID="IT.POS" Name="VSPOS" DataType="text" Length="10">
        <Question><TranslatedText xml:lang="en">Position</TranslatedText></Question>
        <CodeListRef CodeListOID="CL.POS"/>
      </ItemDef>
      <ItemDef OID="IT.REF.TEST" Name="LBTESTCD" DataType="text" Length="8">
        <CodeListRef CodeListOID="CL.EXT.LOINC"/>
      </ItemDef>
      <ItemDef OID="IT.REF.ULN" Name="LBSTNRHI" DataType="float" Length="8" SignificantDigits="2"/>
      <CodeList OID="CL.POS" Name="Body Position" DataType="text" SASFormatName="$POSFMT">
        <Description><TranslatedText xml:lang="en">Measurement position</TranslatedText></Description>
        <CodeListItem CodedValue="SITTING" Rank="0.00001" OrderNumber="1">
          <Decode><TranslatedText xml:lang="en">Sitting</TranslatedText></Decode>
          <Alias Context="NCI" Name="C62122"/>
        </CodeListItem>
        <CodeListItem CodedValue="STANDING" Rank="2" OrderNumber="2">
          <Decode><TranslatedText xml:lang="en">Standing</TranslatedText></Decode>
        </CodeListItem>
        <Alias Context="SDTM" Name="POSITION"/>
      </CodeList>
      <CodeList OID="CL.EXT.LOINC" Name="LOINC Dictionary" DataType="text">
        <ExternalCodeList Dictionary="LOINC" Version="2.77" href="https://loinc.org"/>
      </CodeList>
    </MetaDataVersion>
    <MetaDataVersion OID="MDV.2.0" Name="Protocol v2.0">
      <Include StudyOID="STUDY.LOSSLESS" MetaDataVersionOID="MDV.1.0"/>
      <FormDef OID="FORM.ADDON" Name="Amendment Form" Repeating="No">
        <ItemGroupRef ItemGroupOID="IG.ADDON" OrderNumber="1" Mandatory="Yes"/>
      </FormDef>
      <ItemGroupDef OID="IG.ADDON" Name="Amendment Group" Repeating="No">
        <ItemRef ItemOID="IT.ADDON" OrderNumber="1" Mandatory="Yes"/>
      </ItemGroupDef>
      <ItemDef OID="IT.ADDON" Name="ADDON_NOTE" DataType="text" Length="100"/>
    </MetaDataVersion>
  </Study>
  <AdminData StudyOID="STUDY.LOSSLESS">
    <User OID="USR.PI" UserType="Investigator">
      <LoginName>dr_smith</LoginName>
      <DisplayName>Dr. Smith</DisplayName>
    </User>
    <Location OID="LOC.01" Name="General Hospital" LocationType="Site">
      <MetaDataVersionRef StudyOID="STUDY.LOSSLESS" MetaDataVersionOID="MDV.1.0" EffectiveDate="2026-01-01"/>
      <MetaDataVersionRef StudyOID="STUDY.LOSSLESS" MetaDataVersionOID="MDV.2.0" EffectiveDate="2026-03-01"/>
    </Location>
    <SignatureDef OID="SIGDEF.1" Methodology="Electronic">
      <Meaning>Investigator Approval</Meaning>
      <LegalReason>I attest that the data are accurate per 21 CFR Part 11.</LegalReason>
    </SignatureDef>
  </AdminData>
  <ReferenceData StudyOID="STUDY.LOSSLESS" MetaDataVersionOID="MDV.1.0">
    <ItemGroupData ItemGroupOID="IG.REF.NORMAL" ItemGroupRepeatKey="1" TransactionType="Insert">
      <AuditRecord ID="AUD.REF.1">
        <UserRef UserOID="USR.PI"/>
        <LocationRef LocationOID="LOC.01"/>
        <DateTimeStamp>2026-01-10T08:00:00Z</DateTimeStamp>
        <ReasonForChange>Initial reference load</ReasonForChange>
      </AuditRecord>
      <Signature ID="SIG.REF.INLINE">
        <UserRef UserOID="USR.PI"/>
        <LocationRef LocationOID="LOC.01"/>
        <SignatureRef SignatureOID="SIGDEF.1"/>
        <DateTimeStamp>2026-01-10T08:05:00Z</DateTimeStamp>
      </Signature>
      <Annotation SeqNum="1" ID="ANN.REF.1">
        <Comment>Verified reference range</Comment>
      </Annotation>
      <ItemData ItemOID="IT.REF.TEST" Value="GLUC" AuditRecordID="AUD.REF.1" SignatureID="SIG.REF.POOL" AnnotationID="ANN.REF.1"/>
      <ItemData ItemOID="IT.REF.ULN" Value="110.25"/>
    </ItemGroupData>
    <AuditRecords>
      <AuditRecord ID="AUD.REF.POOL">
        <UserRef UserOID="USR.PI"/>
        <LocationRef LocationOID="LOC.01"/>
        <DateTimeStamp>2026-01-10T08:00:00Z</DateTimeStamp>
      </AuditRecord>
    </AuditRecords>
    <Signatures>
      <Signature ID="SIG.REF.POOL">
        <UserRef UserOID="USR.PI"/>
        <LocationRef LocationOID="LOC.01"/>
        <SignatureRef SignatureOID="SIGDEF.1"/>
        <DateTimeStamp>2026-01-10T08:06:00Z</DateTimeStamp>
      </Signature>
    </Signatures>
    <Annotations>
      <Annotation SeqNum="1" ID="ANN.REF.POOL">
        <Comment>Pool annotation</Comment>
      </Annotation>
    </Annotations>
  </ReferenceData>
  <ClinicalData StudyOID="STUDY.LOSSLESS" MetaDataVersionOID="MDV.2.0">
    <SubjectData SubjectKey="SUBJ-101">
      <StudyEventData StudyEventOID="SE.BASE">
        <FormData FormOID="FORM.PE">
          <Signature ID="SIG.FORM.1">
            <UserRef UserOID="USR.PI"/>
            <LocationRef LocationOID="LOC.01"/>
            <SignatureRef SignatureOID="SIGDEF.1"/>
            <DateTimeStamp>2026-03-15T15:00:00Z</DateTimeStamp>
          </Signature>
          <ItemGroupData ItemGroupOID="IG.PE.HEADER">
            <ItemData ItemOID="IT.PEDAT" Value="2026-03-15"/>
          </ItemGroupData>
          <ItemGroupData ItemGroupOID="IG.PE.VITALS" ItemGroupRepeatKey="1">
            <ItemData ItemOID="IT.SYSBP" Value="122" SignatureID="SIG.CLIN.POOL"/>
            <ItemData ItemOID="IT.POS" Value="SITTING"/>
          </ItemGroupData>
        </FormData>
        <FormData FormOID="FORM.ADDON">
          <ItemGroupData ItemGroupOID="IG.ADDON">
            <ItemData ItemOID="IT.ADDON" Value="Amendment recorded"/>
          </ItemGroupData>
        </FormData>
      </StudyEventData>
    </SubjectData>
    <Signatures>
      <Signature ID="SIG.CLIN.POOL">
        <UserRef UserOID="USR.PI"/>
        <LocationRef LocationOID="LOC.01"/>
        <SignatureRef SignatureOID="SIGDEF.1"/>
        <DateTimeStamp>2026-03-15T15:05:00Z</DateTimeStamp>
      </Signature>
    </Signatures>
  </ClinicalData>
</ODM>"""

    assert validate_odm_xml(rich_odm_xml) == []
    archive = load_odm_archive(rich_odm_xml)

    # 1. Multiple MetaDataVersions + <Include>
    assert len(archive.metadata_versions) == 2
    mdv1, mdv2 = archive.metadata_versions
    assert mdv1.oid == "MDV.1.0"
    assert mdv2.oid == "MDV.2.0"
    assert mdv2.include is not None
    assert mdv2.include.study_oid == "STUDY.LOSSLESS"
    assert mdv2.include.metadata_version_oid == "MDV.1.0"

    # 2. Multi-ItemGroup form + standalone ReferenceData definitions + CodeLists + Aliases
    pe_form = next(f for f in mdv1.data_dictionary.forms if f.formKey == "FORM.PE")
    assert len(pe_form.itemGroups) == 2
    assert [ig.oid for ig in pe_form.itemGroups] == ["IG.PE.HEADER", "IG.PE.VITALS"]
    assert pe_form.itemGroups[0].origin == "CRF"
    assert pe_form.itemGroups[0].role == "Header"
    assert [v.variableName for v in pe_form.variables] == ["IT.PEDAT", "IT.SYSBP", "IT.POS"]
    assert any(a.name == "PE" and a.context == "CDASH" for a in pe_form.aliases)

    assert len(mdv1.data_dictionary.referenceItemGroups) == 1
    ref_ig = mdv1.data_dictionary.referenceItemGroups[0]
    assert ref_ig.oid == "IG.REF.NORMAL"
    assert [v.variableName for v in ref_ig.variables] == ["IT.REF.TEST", "IT.REF.ULN"]

    cl_by_oid = {cl.oid: cl for cl in mdv1.data_dictionary.codeLists}
    assert cl_by_oid["CL.POS"].sasFormatName == "$POSFMT"
    assert cl_by_oid["CL.POS"].choices[0].rank == pytest.approx(0.00001)
    assert cl_by_oid["CL.EXT.LOINC"].externalCodeList is not None
    assert (
        cl_by_oid["CL.EXT.LOINC"].externalCodeList.get("dictionary")
        or cl_by_oid["CL.EXT.LOINC"].externalCodeList.get("Dictionary")
    ) == "LOINC"

    # 3. 21 CFR Part 11 signatures & ReferenceData audits/annotations
    assert len(archive.admin_data[0].signature_defs) == 1
    assert archive.admin_data[0].signature_defs[0].oid == "SIGDEF.1"
    assert len(archive.reference_data[0].signatures) == 1
    assert len(archive.reference_data[0].audit_records) == 1
    assert len(archive.reference_data[0].annotations) == 1
    assert archive.reference_data[0].item_group_data[0].signature is not None
    assert archive.reference_data[0].item_group_data[0].items[0].signature_id == "SIG.REF.POOL"
    assert len(archive.clinical_data[0].signatures) == 1

    # 4. Serialize back to ODM XML and verify lossless XSD + semantic round-trip
    emitted_xml = to_odm_xml(archive, mask_phi=False)
    assert validate_odm_xml(emitted_xml) == []
    assert 'Rank="0.00001"' in emitted_xml
    assert "1e-05" not in emitted_xml
    assert 'SASFormatName="$POSFMT"' in emitted_xml

    reloaded = load_odm_archive(emitted_xml)
    assert len(reloaded.metadata_versions) == 2
    assert reloaded.metadata_versions[1].include == mdv2.include
    assert len(reloaded.admin_data[0].signature_defs) == 1
    assert len(reloaded.reference_data[0].signatures) == 1
    assert len(reloaded.clinical_data[0].signatures) == 1
    reloaded_pe = next(
        f for f in reloaded.metadata_versions[0].data_dictionary.forms if f.formKey == "FORM.PE"
    )
    assert [ig.oid for ig in reloaded_pe.itemGroups] == ["IG.PE.HEADER", "IG.PE.VITALS"]
    assert len(reloaded.metadata_versions[0].data_dictionary.referenceItemGroups) == 1


def test_redcap_to_odm_roundtrip_preserves_dmy_checkbox_identifier_phi_masking_and_rules() -> None:
    """REDCap DataDictionary round-trips through to_odm_xml and load_from_cdisc_odm preserving Date DMY, DateTime DMY, Checkbox, identifier PHI masking, branchingLogic, and calculation."""
    import io

    from imednet.datadict import (
        build_odm_archive,
        load_from_cdisc_odm,
        load_from_redcap,
        load_odm_archive,
        to_odm_xml,
        validate_odm_xml,
    )

    redcap_csv = (
        "Variable / Field Name,Form Name,Section Header,Field Type,Field Label,"
        "\"Choices, Calculations, OR Slider Labels\",Field Note,Text Validation Type OR Show Slider Number,"
        "Text Validation Min,Text Validation Max,Identifier?,Branching Logic (Show field only if...),"
        "Required Field?,Custom Alignment,Question Number (surveys only),Matrix Group Name,"
        "Matrix Ranking?,Field Annotation\n"
        "national_code,enrollment,,text,National Code,,,,,,"
        "y,,y,,,,,\n"
        "visit_dmy,enrollment,,text,Visit Date (DMY),,,date_dmy,01-01-2026,31-12-2026,"
        ",,,y,,,,\n"
        "dose_dtm_dmy,enrollment,,text,Dose DateTime (DMY),,,datetime_dmy,,,"
        ",,,,,,@READONLY\n"
        "symptoms,enrollment,,checkbox,Symptoms,\"1, Fever | 2, Cough\",,,,,"
        ",[visit_dmy] != '',y,,,,,\n"
        "bmi_calc,enrollment,,calc,BMI,[weight] / ([height]*[height]),,,,,"
        ",,,,,,,\n"
    )
    dd = load_from_redcap(io.StringIO(redcap_csv), strict=True)
    vars_by_name = {v.variableName: v for v in dd.forms[0].variables}
    assert vars_by_name["visit_dmy"].variableType == "Date DMY"
    assert vars_by_name["dose_dtm_dmy"].variableType == "DateTime DMY"
    assert vars_by_name["symptoms"].variableType == "Checkbox"
    assert vars_by_name["national_code"].extraAttributes.get("identifier") == "y"

    # Build ODM archive with clinical record containing custom identifier="y" field; default mask_phi=True masks it!
    archive_with_clin = build_odm_archive(
        "S.REDCAP",
        data_dictionary=dd,
        records=[
            {
                "recordId": 1,
                "subjectKey": "SUBJ-RC1",
                "formKey": "enrollment",
                "recordData": {
                    "national_code": "SECRET-ID-9988",
                    "visit_dmy": "2026-05-25",
                },
            }
        ],
    )
    masked_xml = to_odm_xml(archive_with_clin)  # default mask_phi=True
    assert validate_odm_xml(masked_xml) == []
    assert "SECRET-ID-9988" not in masked_xml
    assert "***MASKED***" in masked_xml

    roundtripped_archive = load_odm_archive(masked_xml)
    rt_vars = {v.variableName: v for v in roundtripped_archive.data_dictionary.forms[0].variables}
    assert rt_vars["visit_dmy"].variableType == "Date DMY"
    assert rt_vars["dose_dtm_dmy"].variableType == "DateTime DMY"
    assert rt_vars["symptoms"].variableType == "Checkbox"
    assert rt_vars["national_code"].extraAttributes.get("identifier") == "y"
    assert rt_vars["symptoms"].extraAttributes.get("branchingLogic") == "[visit_dmy] != ''"
    assert (
        rt_vars["bmi_calc"].extraAttributes.get("calculation") == "[weight] / ([height]*[height])"
    )

    # Pure metadata ODM XML also round-trips cleanly via load_from_cdisc_odm
    meta_only_dd = load_from_cdisc_odm(to_odm_xml(dd))
    assert {v.variableName: v.variableType for v in meta_only_dd.forms[0].variables}[
        "symptoms"
    ] == "Checkbox"


def test_dataset_json_validation_deduplication_and_cached_schema(tmp_path: Path) -> None:
    """Dataset-JSON envelope construction, bundling, serialization, loading, and schema caching avoid redundant work."""
    from unittest.mock import patch

    from imednet.datadict import cdisc_builders as cb
    from imednet.datadict.exchange import DatasetJsonBundle, DatasetJsonColumn, DatasetJsonEnvelope

    cb._load_dataset_json_schema.cache_clear()
    cb._get_dataset_json_validator.cache_clear()

    orig_validate = cb._validate_dataset_json_mapping
    orig_validate_meta = cb._validate_dataset_json_metadata_mapping
    orig_to_json_dict = DatasetJsonEnvelope.to_json_dict
    orig_read_text = Path.read_text

    validate_calls = 0
    meta_validate_calls = 0
    dump_calls = 0
    schema_reads = 0

    def spy_validate(data: Any) -> list[str]:
        nonlocal validate_calls
        validate_calls += 1
        return orig_validate(data)

    def spy_validate_meta(data: Any) -> list[str]:
        nonlocal meta_validate_calls
        meta_validate_calls += 1
        return orig_validate_meta(data)

    def spy_to_json_dict(self: DatasetJsonEnvelope) -> dict[str, Any]:
        nonlocal dump_calls
        dump_calls += 1
        return orig_to_json_dict(self)

    def spy_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        nonlocal schema_reads
        if self == cb.DATASET_JSON_110_SCHEMA_PATH:
            schema_reads += 1
        return orig_read_text(self, *args, **kwargs)

    with (
        patch.object(cb, "_validate_dataset_json_mapping", side_effect=spy_validate),
        patch.object(cb, "_validate_dataset_json_metadata_mapping", side_effect=spy_validate_meta),
        patch.object(DatasetJsonEnvelope, "to_json_dict", spy_to_json_dict),
        patch.object(Path, "read_text", spy_read_text),
    ):
        env = DatasetJsonEnvelope(
            datasetJSONCreationDateTime="2026-04-01T12:00:00Z",
            itemGroupOID="IG.DM",
            records=1,
            name="DM",
            label="Demographics",
            columns=(
                DatasetJsonColumn(
                    itemOID="IT.DM.USUBJID",
                    name="USUBJID",
                    label="Unique Subject Identifier",
                    dataType="string",
                ),
            ),
            rows=(("SUBJ-001",),),
        )
        assert env._metadata_validated is True
        assert env._rows_validated is True
        assert env._schema_validated is True
        assert validate_calls == 0
        assert meta_validate_calls == 1
        assert dump_calls == 0
        assert schema_reads == 1

        # Bundling validated envelopes must not re-run schema validation
        bundle = DatasetJsonBundle(
            studyOID="STUDY1",
            datasetJSONCreationDateTime="2026-04-01T12:00:00Z",
            datasets={"IG.DM": env},
        )
        assert bundle.datasets["IG.DM"] is env
        assert validate_calls == 0
        assert meta_validate_calls == 1
        assert dump_calls == 0

        # to_dataset_json on a validated envelope dumps once and skips re-validation
        rendered = to_dataset_json(env)
        assert validate_calls == 0
        assert meta_validate_calls == 1
        assert dump_calls == 1

        # Writing and reloading via load_dataset_json validates only once
        dj_file = tmp_path / "dm.json"
        dj_file.write_text(rendered, encoding="utf-8")
        validate_calls = 0
        meta_validate_calls = 0
        loaded = load_dataset_json(dj_file)
        assert loaded._metadata_validated is True
        assert loaded._rows_validated is True
        assert loaded._schema_validated is True
        assert validate_calls == 1
        assert meta_validate_calls == 1
        assert schema_reads == 1

        # Metadata-only model_copy clears only _metadata_validated and skips row validation
        validate_calls = 0
        meta_validate_calls = 0
        dump_calls = 0
        copied_valid = env.model_copy(update={"file_oid": "FILE.CUSTOM.01"})
        assert copied_valid._metadata_validated is False
        assert copied_valid._rows_validated is True
        assert copied_valid._schema_validated is False
        to_dataset_json(copied_valid)
        assert validate_calls == 0
        assert meta_validate_calls == 1
        assert dump_calls == 1

        # Invalid metadata-only model_copy(update=...) is rejected by to_dataset_json
        copied_invalid = env.model_copy(update={"dataset_json_creation_datetime": "not-iso"})
        assert copied_invalid._metadata_validated is False
        assert copied_invalid._rows_validated is True
        assert copied_invalid._schema_validated is False
        with pytest.raises(ValueError, match="Invalid CDISC Dataset-JSON v1.1"):
            to_dataset_json(copied_invalid)

        # Row/column/records model_copy updates clear _rows_validated and trigger full validation
        validate_calls = 0
        meta_validate_calls = 0
        copied_rows_valid = env.model_copy(update={"rows": (("SUBJ-002",),)})
        assert copied_rows_valid._rows_validated is False
        assert copied_rows_valid._schema_validated is False
        to_dataset_json(copied_rows_valid)
        assert validate_calls == 1
        assert meta_validate_calls == 1

        copied_rows_invalid = env.model_copy(update={"rows": ((12345,),)})
        assert copied_rows_invalid._rows_validated is False
        with pytest.raises(ValueError, match="does not match declared dataType"):
            to_dataset_json(copied_rows_invalid)

        copied_records_invalid = env.model_copy(update={"records": 5})
        assert copied_records_invalid._rows_validated is False
        assert copied_records_invalid._metadata_validated is False
        with pytest.raises(ValueError, match="does not match rows length"):
            to_dataset_json(copied_records_invalid)

        copied_cols_invalid = env.model_copy(
            update={
                "columns": (
                    DatasetJsonColumn(
                        itemOID="IT.DM.USUBJID",
                        name="USUBJID",
                        label="Unique Subject Identifier",
                        dataType="integer",
                    ),
                )
            }
        )
        assert copied_cols_invalid._rows_validated is False
        assert copied_cols_invalid._metadata_validated is False
        with pytest.raises(ValueError, match="does not match declared dataType"):
            to_dataset_json(copied_cols_invalid)

        # Invalid model_construct(...) is rejected by to_dataset_json
        constructed_invalid = DatasetJsonEnvelope.model_construct(
            dataset_json_creation_datetime="not-iso",
            dataset_json_version="1.1.0",
            item_group_oid="IG.DM",
            records=1,
            name="DM",
            label="Demographics",
            columns=env.columns,
            rows=env.rows,
        )
        with pytest.raises(ValueError, match="Invalid CDISC Dataset-JSON v1.1"):
            to_dataset_json(constructed_invalid)

        # Mutating get_dataset_json_schema() output does not affect cached schema or validator
        schema_copy = get_dataset_json_schema()
        schema_copy["properties"]["records"]["type"] = "boolean"
        schema_copy["required"].clear()
        schema_copy["mutated"] = True
        fresh_schema = get_dataset_json_schema()
        assert "mutated" not in fresh_schema
        assert fresh_schema["properties"]["records"]["type"] == "integer"
        assert "records" in fresh_schema["required"]
        assert validate_dataset_json(env) == []
        assert schema_reads == 1


def test_validate_dataset_json_rows_structure_and_scalar_rules() -> None:
    """validate_dataset_json enforces missing rows, non-list rows, non-list row items, and non-scalar cells."""
    base_payload: dict[str, Any] = {
        "datasetJSONCreationDateTime": "2026-04-01T12:00:00Z",
        "datasetJSONVersion": "1.1.0",
        "itemGroupOID": "IG.DM",
        "records": 1,
        "name": "DM",
        "label": "Demographics",
        "columns": [
            {
                "itemOID": "IT.DM.USUBJID",
                "name": "USUBJID",
                "label": "Unique Subject Identifier",
                "dataType": "string",
            },
            {
                "itemOID": "IT.DM.AGE",
                "name": "AGE",
                "label": "Age",
                "dataType": "integer",
            },
        ],
        "rows": [["SUBJ-001", 42]],
    }
    assert validate_dataset_json(base_payload) == []

    # Missing required 'rows' property
    missing_rows = dict(base_payload)
    del missing_rows["rows"]
    missing_errs = validate_dataset_json(missing_rows)
    assert any("rows" in e for e in missing_errs)

    # Non-list 'rows' values
    for bad_rows in (None, 123, "not-a-list", {"a": 1}, (("SUBJ-001", 42),)):
        bad_payload = {**base_payload, "rows": bad_rows}
        errs = validate_dataset_json(bad_payload)
        assert any("[rows]" in e and "array" in e for e in errs), (bad_rows, errs)

    # Non-list row elements
    for bad_row in ("not-a-row", 123, {"a": 1}, None, ("SUBJ-001", 42)):
        bad_payload = {**base_payload, "rows": [bad_row]}
        errs = validate_dataset_json(bad_payload)
        assert any("[rows.0]" in e and "array" in e for e in errs), (bad_row, errs)

    # Non-scalar cell values (dict, list, tuple)
    for bad_cell in ({"nested": 1}, ["nested"], ("nested",)):
        bad_payload = {**base_payload, "rows": [[bad_cell, 42]]}
        errs = validate_dataset_json(bad_payload)
        assert any("[rows.0.0]" in e and "not of type" in e for e in errs), (bad_cell, errs)

    # Fused pass catches both row arity mismatch and cell dataType mismatch together
    fused_payload = {**base_payload, "rows": [["SUBJ-001", "not-an-int", "extra"]]}
    fused_errs = validate_dataset_json(fused_payload)
    assert any("[rows.0]" in e and "does not match columns count" in e for e in fused_errs)
    assert any("[rows.0.1]" in e and "does not match declared dataType" in e for e in fused_errs)


def test_dataset_json_file_oid_propagation_skips_row_revalidation() -> None:
    """Overriding file_oid via build_dataset_json_envelope avoids full row re-validation in to_dataset_json."""
    from unittest.mock import patch

    from imednet.datadict import cdisc_builders as cb

    forms = [
        Form(form_id=1, form_key="DM", form_name="Demographics", form_type="Standard"),
        Form(form_id=2, form_key="VS", form_name="Vital Signs", form_type="Standard"),
    ]
    variables = [
        Variable(
            variable_id=1,
            variable_name="AGE",
            label="Age",
            variable_type="Number",
            form_id=1,
            form_key="DM",
        ),
        Variable(
            variable_id=2,
            variable_name="HR",
            label="Heart Rate",
            variable_type="Number",
            form_id=2,
            form_key="VS",
        ),
    ]
    records = [
        {
            "record_id": 1,
            "form_id": 1,
            "form_key": "DM",
            "subject_key": "SUBJ-01",
            "record_data": {"AGE": 35},
        },
        {
            "record_id": 2,
            "form_id": 2,
            "form_key": "VS",
            "subject_key": "SUBJ-01",
            "record_data": {"HR": 72},
        },
    ]

    orig_validate = cb._validate_dataset_json_mapping
    orig_validate_meta = cb._validate_dataset_json_metadata_mapping
    full_calls = 0
    meta_calls = 0

    def spy_full(data: Any) -> list[str]:
        nonlocal full_calls
        full_calls += 1
        return orig_validate(data)

    def spy_meta(data: Any) -> list[str]:
        nonlocal meta_calls
        meta_calls += 1
        return orig_validate_meta(data)

    with (
        patch.object(cb, "_validate_dataset_json_mapping", side_effect=spy_full),
        patch.object(cb, "_validate_dataset_json_metadata_mapping", side_effect=spy_meta),
    ):
        env = build_dataset_json_envelope(
            "STUDY1",
            records=records,
            forms=forms,
            variables=variables,
            form_key="DM",
            file_oid="FILE.OVERRIDE.DM",
        )
        assert env.file_oid == "FILE.OVERRIDE.DM"
        assert env._rows_validated is True
        full_calls = 0
        meta_calls = 0
        rendered = to_dataset_json(env)
        assert '"fileOID": "FILE.OVERRIDE.DM"' in rendered
        assert full_calls == 0
        assert meta_calls <= 1


def test_dataset_json_dmy_date_and_datetime_coercion() -> None:
    """Date DMY and DateTime DMY variables preserve DMY ordering without transposing or widening."""
    forms = [Form(form_id=601, form_key="VIS", form_name="Visit Dates", form_type="Visit")]
    variables = [
        Variable(
            variable_id=1,
            variable_name="VISDAT_DMY",
            label="Visit Date DMY",
            variable_type="Date DMY",
            form_id=601,
            form_key="VIS",
            sequence=1,
        ),
        Variable(
            variable_id=2,
            variable_name="VISDTM_DMY",
            label="Visit DateTime DMY",
            variable_type="Date/Time DMY",
            form_id=601,
            form_key="VIS",
            sequence=2,
        ),
        Variable(
            variable_id=3,
            variable_name="VISDAT_MDY",
            label="Visit Date MDY",
            variable_type="Date",
            form_id=601,
            form_key="VIS",
            sequence=3,
        ),
        Variable(
            variable_id=4,
            variable_name="VISDTM_MDY",
            label="Visit DateTime MDY",
            variable_type="DateTime",
            form_id=601,
            form_key="VIS",
            sequence=4,
        ),
    ]
    records = [
        Record(
            study_key="STUDY_DMY",
            record_id=1,
            subject_key="SUBJ-01",
            site_id=1,
            form_id=601,
            form_key="VIS",
            visit_id=1,
            record_data={
                "VISDAT_DMY": "05-03-2026",
                "VISDTM_DMY": "05-03-2026 14:30:00",
                "VISDAT_MDY": "05-03-2026",
                "VISDTM_MDY": "05-03-2026 14:30:00",
            },
        ),
        Record(
            study_key="STUDY_DMY",
            record_id=2,
            subject_key="SUBJ-02",
            site_id=1,
            form_id=601,
            form_key="VIS",
            visit_id=1,
            record_data={
                "VISDAT_DMY": "05/03/2026",
                "VISDTM_DMY": "05/03/2026 14:30:00+02:00",
                "VISDAT_MDY": "05/03/2026",
                "VISDTM_MDY": "05/03/2026 14:30:00Z",
            },
        ),
        Record(
            study_key="STUDY_DMY",
            record_id=3,
            subject_key="SUBJ-03",
            site_id=1,
            form_id=601,
            form_key="VIS",
            visit_id=1,
            record_data={
                "VISDAT_DMY": "25-03-2026",
                "VISDTM_DMY": "25-03-2026 09:15:00",
                "VISDAT_MDY": "03-25-2026",
                "VISDTM_MDY": "03-25-2026 09:15:00",
            },
        ),
        Record(
            study_key="STUDY_DMY",
            record_id=4,
            subject_key="SUBJ-04",
            site_id=1,
            form_id=601,
            form_key="VIS",
            visit_id=1,
            record_data={
                "VISDAT_DMY": "25/03/2026",
                "VISDTM_DMY": "25/03/2026",
                "VISDAT_MDY": "03/25/2026",
                "VISDTM_MDY": "03/25/2026",
            },
        ),
        Record(
            study_key="STUDY_DMY",
            record_id=5,
            subject_key="SUBJ-05",
            site_id=1,
            form_id=601,
            form_key="VIS",
            visit_id=1,
            record_data={
                "VISDAT_DMY": "15/04/2026 08:30:00",
                "VISDTM_DMY": "05-03-2026",
                "VISDAT_MDY": "2026-04-15",
                "VISDTM_MDY": "2026-03-05T14:30:00Z",
            },
        ),
        Record(
            study_key="STUDY_DMY",
            record_id=6,
            subject_key="SUBJ-06",
            site_id=1,
            form_id=601,
            form_key="VIS",
            visit_id=1,
            record_data={
                "VISDAT_DMY": "2026-03-05",
                "VISDTM_DMY": "2026/03/05 14:30:00",
                "VISDAT_MDY": "2026/03/05",
                "VISDTM_MDY": "2026/03/05 14:30:00",
            },
        ),
        Record(
            study_key="STUDY_DMY",
            record_id=7,
            subject_key="SUBJ-07",
            site_id=1,
            form_id=601,
            form_key="VIS",
            visit_id=1,
            record_data={
                "VISDAT_DMY": "2026-03-05T14:30:00Z",
                "VISDTM_DMY": "2026-03-05T14:30:00Z",
                "VISDAT_MDY": "05-04-2026 08:30:00",
                "VISDTM_MDY": "05-04-2026",
            },
        ),
    ]

    bundle = build_dataset_json_bundle(
        "STUDY_DMY",
        records=records,
        forms=forms,
        variables=variables,
        as_sdtm=False,
        mask_phi=False,
    )
    env = bundle.datasets["IG.VIS"]
    assert validate_dataset_json(env) == []

    col_types = {col.name: col.data_type for col in env.columns}
    assert col_types["VISDAT_DMY"] == "date"
    assert col_types["VISDTM_DMY"] == "datetime"
    assert col_types["VISDAT_MDY"] == "date"
    assert col_types["VISDTM_MDY"] == "datetime"

    col_idx = {col.name: idx for idx, col in enumerate(env.columns)}
    rows_by_subj = {row[col_idx["subjectKey"]]: row for row in env.rows}

    assert rows_by_subj["SUBJ-01"][col_idx["VISDAT_DMY"]] == "2026-03-05"
    assert rows_by_subj["SUBJ-01"][col_idx["VISDTM_DMY"]] == "2026-03-05T14:30:00Z"
    assert rows_by_subj["SUBJ-01"][col_idx["VISDAT_MDY"]] == "2026-05-03"
    assert rows_by_subj["SUBJ-01"][col_idx["VISDTM_MDY"]] == "2026-05-03T14:30:00Z"

    assert rows_by_subj["SUBJ-02"][col_idx["VISDAT_DMY"]] == "2026-03-05"
    assert rows_by_subj["SUBJ-02"][col_idx["VISDTM_DMY"]] == "2026-03-05T12:30:00Z"
    assert rows_by_subj["SUBJ-02"][col_idx["VISDAT_MDY"]] == "2026-05-03"
    assert rows_by_subj["SUBJ-02"][col_idx["VISDTM_MDY"]] == "2026-05-03T14:30:00Z"

    assert rows_by_subj["SUBJ-03"][col_idx["VISDAT_DMY"]] == "2026-03-25"
    assert rows_by_subj["SUBJ-03"][col_idx["VISDTM_DMY"]] == "2026-03-25T09:15:00Z"
    assert rows_by_subj["SUBJ-03"][col_idx["VISDAT_MDY"]] == "2026-03-25"
    assert rows_by_subj["SUBJ-03"][col_idx["VISDTM_MDY"]] == "2026-03-25T09:15:00Z"

    assert rows_by_subj["SUBJ-04"][col_idx["VISDAT_DMY"]] == "2026-03-25"
    assert rows_by_subj["SUBJ-04"][col_idx["VISDTM_DMY"]] == "2026-03-25T00:00:00Z"
    assert rows_by_subj["SUBJ-04"][col_idx["VISDAT_MDY"]] == "2026-03-25"
    assert rows_by_subj["SUBJ-04"][col_idx["VISDTM_MDY"]] == "2026-03-25T00:00:00Z"

    assert rows_by_subj["SUBJ-05"][col_idx["VISDAT_DMY"]] == "2026-04-15"
    assert rows_by_subj["SUBJ-05"][col_idx["VISDTM_DMY"]] == "2026-03-05T00:00:00Z"
    assert rows_by_subj["SUBJ-05"][col_idx["VISDAT_MDY"]] == "2026-04-15"
    assert rows_by_subj["SUBJ-05"][col_idx["VISDTM_MDY"]] == "2026-03-05T14:30:00Z"

    assert rows_by_subj["SUBJ-06"][col_idx["VISDAT_DMY"]] == "2026-03-05"
    assert rows_by_subj["SUBJ-06"][col_idx["VISDTM_DMY"]] == "2026-03-05T14:30:00Z"
    assert rows_by_subj["SUBJ-06"][col_idx["VISDAT_MDY"]] == "2026-03-05"
    assert rows_by_subj["SUBJ-06"][col_idx["VISDTM_MDY"]] == "2026-03-05T14:30:00Z"

    assert rows_by_subj["SUBJ-07"][col_idx["VISDAT_DMY"]] == "2026-03-05"
    assert rows_by_subj["SUBJ-07"][col_idx["VISDTM_DMY"]] == "2026-03-05T14:30:00Z"
    assert rows_by_subj["SUBJ-07"][col_idx["VISDAT_MDY"]] == "2026-05-04"
    assert rows_by_subj["SUBJ-07"][col_idx["VISDTM_MDY"]] == "2026-05-04T00:00:00Z"


def test_dataset_json_dmy_renamed_variables_preserve_date_order() -> None:
    """Enrichment-renamed Date DMY and DateTime DMY variables inherit DMY date order."""
    from imednet.integrations.enrichment import EnrichmentPipeline
    from imednet.models.study_config import MappingRule, StudyConfiguration

    forms = [Form(form_id=602, form_key="ECRF_DMY", form_name="DMY Form", form_type="Visit")]
    variables = [
        Variable(
            variable_id=10,
            variable_name="RAW_DT",
            label="Raw Date",
            variable_type="Date DMY",
            form_id=602,
            form_key="ECRF_DMY",
            sequence=1,
        ),
        Variable(
            variable_id=11,
            variable_name="RAW_DTM",
            label="Raw DateTime",
            variable_type="DateTime DMY",
            form_id=602,
            form_key="ECRF_DMY",
            sequence=2,
        ),
    ]
    records = [
        Record(
            study_key="STUDY_RENAME_DMY",
            record_id=1,
            subject_key="SUBJ-01",
            site_id=1,
            form_id=602,
            form_key="ECRF_DMY",
            visit_id=1,
            record_data={
                "RAW_DT": "04-07-2026",
                "RAW_DTM": "04/07/2026 10:20:30",
            },
        ),
        Record(
            study_key="STUDY_RENAME_DMY",
            record_id=2,
            subject_key="SUBJ-02",
            site_id=1,
            form_id=602,
            form_key="ECRF_DMY",
            visit_id=1,
            record_data={
                "RAW_DT": "28-07-2026",
                "RAW_DTM": "28/07/2026 10:20:30",
            },
        ),
    ]

    cfg = StudyConfiguration(
        study_key="STUDY_RENAME_DMY",
        mappings=[
            MappingRule(
                domain="VS",
                source_form_key="ECRF_DMY",
                source_variable_name="RAW_DT",
                target_field="RENAMED_DT",
            ),
            MappingRule(
                domain="VS",
                source_form_key="ECRF_DMY",
                source_variable_name="RAW_DTM",
                target_field="RENAMED_DTM",
            ),
        ],
    )
    pipeline = EnrichmentPipeline(cfg)
    env = build_dataset_json_envelope(
        "STUDY_RENAME_DMY",
        records=records,
        forms=forms,
        variables=variables,
        as_sdtm=False,
        mask_phi=False,
        enrichment_pipeline=pipeline,
    )
    assert validate_dataset_json(env) == []
    col_types = {col.name: col.data_type for col in env.columns}
    assert col_types["RENAMED_DT"] == "date"
    assert col_types["RENAMED_DTM"] == "datetime"

    col_idx = {col.name: idx for idx, col in enumerate(env.columns)}
    rows_by_subj = {row[col_idx["subjectKey"]]: row for row in env.rows}
    assert rows_by_subj["SUBJ-01"][col_idx["RENAMED_DT"]] == "2026-07-04"
    assert rows_by_subj["SUBJ-01"][col_idx["RENAMED_DTM"]] == "2026-07-04T10:20:30Z"
    assert rows_by_subj["SUBJ-02"][col_idx["RENAMED_DT"]] == "2026-07-28"
    assert rows_by_subj["SUBJ-02"][col_idx["RENAMED_DTM"]] == "2026-07-28T10:20:30Z"


def test_dataset_json_dmy_invalid_dates_and_masked_values_widen_to_string() -> None:
    """Invalid DMY dates and MASKED_SENTINEL widen columns to string and remain schema-valid."""
    from imednet.utils.tabular import MASKED_SENTINEL

    forms = [Form(form_id=603, form_key="DMY_ERR", form_name="DMY Edge Cases", form_type="Visit")]
    variables = [
        Variable(
            variable_id=20,
            variable_name="BAD_DATE_DMY",
            label="Bad Date DMY",
            variable_type="Date DMY",
            form_id=603,
            form_key="DMY_ERR",
            sequence=1,
        ),
        Variable(
            variable_id=21,
            variable_name="BAD_DTM_DMY",
            label="Bad DateTime DMY",
            variable_type="DateTime DMY",
            form_id=603,
            form_key="DMY_ERR",
            sequence=2,
        ),
        Variable(
            variable_id=22,
            variable_name="BRTHDAT",
            label="Birth Date",
            variable_type="Date DMY",
            form_id=603,
            form_key="DMY_ERR",
            sequence=3,
        ),
    ]
    records = [
        Record(
            study_key="STUDY_DMY_ERR",
            record_id=1,
            subject_key="SUBJ-01",
            site_id=1,
            form_id=603,
            form_key="DMY_ERR",
            visit_id=1,
            record_data={
                "BAD_DATE_DMY": "31-02-2026",
                "BAD_DTM_DMY": "31/02/2026 10:00:00",
                "BRTHDAT": "15-06-1985",
            },
        ),
        Record(
            study_key="STUDY_DMY_ERR",
            record_id=2,
            subject_key="SUBJ-02",
            site_id=1,
            form_id=603,
            form_key="DMY_ERR",
            visit_id=1,
            record_data={
                "BAD_DATE_DMY": "05-03-2026",
                "BAD_DTM_DMY": "05-15-2026 10:00:00",
                "BRTHDAT": "05-03-1990",
            },
        ),
    ]

    env = build_dataset_json_envelope(
        "STUDY_DMY_ERR",
        records=records,
        forms=forms,
        variables=variables,
        as_sdtm=False,
        mask_phi=True,
    )
    assert validate_dataset_json(env) == []

    col_types = {col.name: col.data_type for col in env.columns}
    assert col_types["BAD_DATE_DMY"] == "string"
    assert col_types["BAD_DTM_DMY"] == "string"
    assert col_types["BRTHDAT"] == "string"

    col_idx = {col.name: idx for idx, col in enumerate(env.columns)}
    rows_by_subj = {row[col_idx["subjectKey"]]: row for row in env.rows}
    assert rows_by_subj["SUBJ-01"][col_idx["BAD_DATE_DMY"]] == "31-02-2026"
    assert rows_by_subj["SUBJ-01"][col_idx["BAD_DTM_DMY"]] == "31/02/2026 10:00:00"
    assert rows_by_subj["SUBJ-01"][col_idx["BRTHDAT"]] == MASKED_SENTINEL
    assert rows_by_subj["SUBJ-02"][col_idx["BAD_DATE_DMY"]] == "05-03-2026"
    assert rows_by_subj["SUBJ-02"][col_idx["BAD_DTM_DMY"]] == "05-15-2026 10:00:00"
    assert rows_by_subj["SUBJ-02"][col_idx["BRTHDAT"]] == MASKED_SENTINEL


def _build_multi_container_odm_helpers() -> tuple[DataDictionary, Any, Any, Any, Any]:
    """Return shared DataDictionary and AdminData/Audit/Signature/Annotation factories."""
    from imednet.datadict import (
        OdmAdminData,
        OdmAnnotation,
        OdmAuditRecord,
        OdmLocation,
        OdmSignature,
        OdmSignatureDef,
        OdmUser,
    )

    dd = DataDictionary(
        metadata=Metadata(studyKey="STUDY.SCOPE"),
        forms=[
            DictForm(
                formId=1,
                formKey="DM",
                formName="Demographics",
                formType="Subject",
                variables=[
                    DictVar(
                        variableName="AGE",
                        variableType="Integer",
                        label="Age",
                        sequence=1,
                        extraAttributes={"itemOID": "IT.DM.AGE"},
                    ),
                    DictVar(
                        variableName="SEX",
                        variableType="Text",
                        label="Sex",
                        sequence=2,
                        extraAttributes={"itemOID": "IT.DM.SEX"},
                    ),
                ],
            )
        ],
    )
    admin = OdmAdminData(
        studyOID="STUDY.SCOPE",
        users=[OdmUser(oid="USR.PI", loginName="pi")],
        locations=[OdmLocation(oid="LOC.01", name="Site 01")],
        signatureDefs=[
            OdmSignatureDef(
                oid="SIGDEF.1",
                methodology="Electronic",
                meaning="Approval",
                legalReason="21 CFR Part 11 attestation",
            )
        ],
    )

    def make_ar(ar_id: str, reason: str) -> OdmAuditRecord:
        return OdmAuditRecord(
            id=ar_id,
            userOID="USR.PI",
            locationOID="LOC.01",
            dateTimeStamp="2026-01-10T08:00:00Z",
            reasonForChange=reason,
        )

    def make_sig(sig_id: str, ts: str = "2026-01-10T08:05:00Z") -> OdmSignature:
        return OdmSignature(
            id=sig_id,
            userOID="USR.PI",
            locationOID="LOC.01",
            signatureOID="SIGDEF.1",
            dateTimeStamp=ts,
        )

    def make_ann(ann_id: str, comment: str, seq_num: int = 1) -> OdmAnnotation:
        return OdmAnnotation(id=ann_id, seqNum=seq_num, comment=comment)

    return dd, admin, make_ar, make_sig, make_ann


def test_odm_multi_mdv_colliding_pool_ids_resolve_per_container_and_stream() -> None:
    """Multi-MDV ClinicalData containers with colliding pool IDs resolve locally in batch and stream modes."""
    from defusedxml import ElementTree as DefusedET

    from imednet.datadict import (
        OdmClinicalData,
        OdmFormData,
        OdmMetaDataVersion,
        OdmStudyEventData,
        OdmSubjectData,
    )
    from imednet.datadict.emit import ODM_NS

    dd, admin, make_ar, make_sig, make_ann = _build_multi_container_odm_helpers()

    def _make_clin(mdv_oid: str, subj_key: str, age_val: str, label: str) -> OdmClinicalData:
        return OdmClinicalData(
            studyOID="STUDY.SCOPE",
            metaDataVersionOID=mdv_oid,
            subjects=[
                OdmSubjectData(
                    subjectKey=subj_key,
                    signatureID="SIG.1",
                    studyEvents=[
                        OdmStudyEventData(
                            studyEventOID="SE.BASE",
                            signatureID="SIG.1",
                            forms=[
                                OdmFormData(
                                    formOID="FORM.DM",
                                    signatureID="SIG.1",
                                    itemGroups=[
                                        OdmItemGroupData(
                                            itemGroupOID="IG.DM",
                                            signatureID="SIG.1",
                                            items=[
                                                OdmItemData(
                                                    itemOID="IT.DM.AGE",
                                                    value=age_val,
                                                    auditRecordID="AR.1",
                                                    signatureID="SIG.1",
                                                    annotationID="ANN.1",
                                                )
                                            ],
                                        )
                                    ],
                                )
                            ],
                        )
                    ],
                )
            ],
            auditRecords=[make_ar("AR.1", f"Audit {label}")],
            signatures=[make_sig("SIG.1")],
            annotations=[make_ann("ANN.1", f"Comment {label}")],
        )

    archive = OdmArchive(
        dataDictionary=dd,
        metadata_versions=[
            OdmMetaDataVersion(oid="MDV.001", name="Version 1", dataDictionary=dd),
            OdmMetaDataVersion(oid="MDV.002", name="Version 2", dataDictionary=dd),
        ],
        adminData=[admin],
        clinicalData=[
            _make_clin("MDV.001", "SUBJ-1", "30", "MDV1"),
            _make_clin("MDV.002", "SUBJ-2", "40", "MDV2"),
        ],
    )

    def _assert_scoped_xml(xml_text: str) -> None:
        assert validate_odm_xml(xml_text) == []
        root = DefusedET.fromstring(xml_text)
        ns = {"odm": ODM_NS}
        clins = root.findall("odm:ClinicalData", ns)
        assert len(clins) == 2

        for clin_el, expected_ar, expected_sig, expected_ann in [
            (clins[0], "AR.1", "SIG.1", "ANN.1"),
            (clins[1], "AR.1_2", "SIG.1_2", "ANN.1_2"),
        ]:
            subj_el = clin_el.find("odm:SubjectData", ns)
            assert subj_el is not None
            assert subj_el.attrib.get("SignatureID") == expected_sig
            se_el = subj_el.find("odm:StudyEventData", ns)
            assert se_el is not None
            assert se_el.attrib.get("SignatureID") == expected_sig
            form_el = se_el.find("odm:FormData", ns)
            assert form_el is not None
            assert form_el.attrib.get("SignatureID") == expected_sig
            ig_el = form_el.find("odm:ItemGroupData", ns)
            assert ig_el is not None
            assert ig_el.attrib.get("SignatureID") == expected_sig
            item_el = ig_el.find("odm:ItemData", ns)
            assert item_el is not None
            assert item_el.attrib.get("AuditRecordID") == expected_ar
            assert item_el.attrib.get("SignatureID") == expected_sig
            assert item_el.attrib.get("AnnotationID") == expected_ann

            pool_ar = clin_el.find("odm:AuditRecords/odm:AuditRecord", ns)
            pool_sig = clin_el.find("odm:Signatures/odm:Signature", ns)
            pool_ann = clin_el.find("odm:Annotations/odm:Annotation", ns)
            assert pool_ar is not None and pool_ar.attrib.get("ID") == expected_ar
            assert pool_sig is not None and pool_sig.attrib.get("ID") == expected_sig
            assert pool_ann is not None and pool_ann.attrib.get("ID") == expected_ann

    batch_xml = to_odm_xml(archive, validate_xsd=True)
    _assert_scoped_xml(batch_xml)

    stream_buf = io.StringIO()
    write_odm_xml_stream(
        archive,
        stream_buf,
        subject_stream=iter(archive.clinical_data[0].subjects),
        validate_xsd=True,
    )
    _assert_scoped_xml(stream_buf.getvalue())


def test_odm_combined_reference_and_clinical_colliding_pool_ids() -> None:
    """Combined ReferenceData and ClinicalData with colliding pool IDs resolve strictly to own pools."""
    from defusedxml import ElementTree as DefusedET

    from imednet.datadict import (
        OdmClinicalData,
        OdmFormData,
        OdmStudyEventData,
        OdmSubjectData,
    )
    from imednet.datadict.emit import ODM_NS

    dd, admin, make_ar, make_sig, make_ann = _build_multi_container_odm_helpers()

    ref = OdmReferenceData(
        studyOID="STUDY.SCOPE",
        metaDataVersionOID="MDV.001",
        itemGroups=[
            OdmItemGroupData(
                itemGroupOID="IG.REF",
                signatureID="SIG.1",
                items=[
                    OdmItemData(
                        itemOID="IT.DM.AGE",
                        value="25",
                        auditRecordID="AR.1",
                        signatureID="SIG.1",
                        annotationID="ANN.1",
                    )
                ],
            )
        ],
        auditRecords=[make_ar("AR.1", "Ref audit")],
        signatures=[make_sig("SIG.1")],
        annotations=[make_ann("ANN.1", "Ref comment")],
    )
    clin = OdmClinicalData(
        studyOID="STUDY.SCOPE",
        metaDataVersionOID="MDV.001",
        subjects=[
            OdmSubjectData(
                subjectKey="SUBJ-1",
                signatureID="SIG.1",
                studyEvents=[
                    OdmStudyEventData(
                        studyEventOID="SE.BASE",
                        forms=[
                            OdmFormData(
                                formOID="FORM.DM",
                                itemGroups=[
                                    OdmItemGroupData(
                                        itemGroupOID="IG.DM",
                                        items=[
                                            OdmItemData(
                                                itemOID="IT.DM.AGE",
                                                value="31",
                                                auditRecordID="AR.1",
                                                signatureID="SIG.1",
                                                annotationID="ANN.1",
                                            )
                                        ],
                                    )
                                ],
                            )
                        ],
                    )
                ],
            )
        ],
        auditRecords=[make_ar("AR.1", "Clin audit")],
        signatures=[make_sig("SIG.1")],
        annotations=[make_ann("ANN.1", "Clin comment")],
    )

    archive = OdmArchive(
        dataDictionary=dd,
        adminData=[admin],
        referenceData=[ref],
        clinicalData=[clin],
    )
    xml_text = to_odm_xml(archive, validate_xsd=True)
    assert validate_odm_xml(xml_text) == []

    root = DefusedET.fromstring(xml_text)
    ns = {"odm": ODM_NS}

    ref_el = root.find("odm:ReferenceData", ns)
    assert ref_el is not None
    ref_ig = ref_el.find("odm:ItemGroupData", ns)
    assert ref_ig is not None and ref_ig.attrib.get("SignatureID") == "SIG.1"
    ref_item = ref_ig.find("odm:ItemData", ns)
    assert ref_item is not None
    assert ref_item.attrib.get("AuditRecordID") == "AR.1"
    assert ref_item.attrib.get("SignatureID") == "SIG.1"
    assert ref_item.attrib.get("AnnotationID") == "ANN.1"

    clin_el = root.find("odm:ClinicalData", ns)
    assert clin_el is not None
    clin_subj = clin_el.find("odm:SubjectData", ns)
    assert clin_subj is not None and clin_subj.attrib.get("SignatureID") == "SIG.1_2"
    clin_item = clin_el.find(".//odm:ItemData", ns)
    assert clin_item is not None
    assert clin_item.attrib.get("AuditRecordID") == "AR.1_2"
    assert clin_item.attrib.get("SignatureID") == "SIG.1_2"
    assert clin_item.attrib.get("AnnotationID") == "ANN.1_2"


def test_odm_inline_id_collisions_and_unambiguous_cross_container_idref() -> None:
    """Inline IDs resolve local-first per container while valid cross-container raw IDREFs still work."""
    from defusedxml import ElementTree as DefusedET

    from imednet.datadict import (
        OdmClinicalData,
        OdmFormData,
        OdmMetaDataVersion,
        OdmStudyEventData,
        OdmSubjectData,
    )
    from imednet.datadict.emit import ODM_NS

    dd, admin, make_ar, make_sig, make_ann = _build_multi_container_odm_helpers()

    clin1 = OdmClinicalData(
        studyOID="STUDY.SCOPE",
        metaDataVersionOID="MDV.001",
        subjects=[
            OdmSubjectData(
                subjectKey="SUBJ-1",
                studyEvents=[
                    OdmStudyEventData(
                        studyEventOID="SE.BASE",
                        forms=[
                            OdmFormData(
                                formOID="FORM.DM",
                                auditRecord=make_ar("AR.INL", "Inline AR 1"),
                                signature=make_sig("SIG.INL"),
                                annotations=[make_ann("ANN.INL", "Inline Ann 1")],
                                itemGroups=[
                                    OdmItemGroupData(
                                        itemGroupOID="IG.DM",
                                        items=[
                                            OdmItemData(
                                                itemOID="IT.DM.AGE",
                                                value="30",
                                                auditRecordID="AR.INL",
                                                signature=make_sig("SIG.POOL"),
                                                signatureID="SIG.POOL",
                                                annotationID="ANN.INL",
                                            ),
                                            OdmItemData(
                                                itemOID="IT.DM.SEX",
                                                value="F",
                                                signatureID="SIG.POOL",
                                            ),
                                        ],
                                    )
                                ],
                            )
                        ],
                    )
                ],
            )
        ],
        auditRecords=[make_ar("AR.SHARED", "Shared pool audit")],
        signatures=[make_sig("SIG.POOL")],
    )
    clin2 = OdmClinicalData(
        studyOID="STUDY.SCOPE",
        metaDataVersionOID="MDV.002",
        subjects=[
            OdmSubjectData(
                subjectKey="SUBJ-2",
                studyEvents=[
                    OdmStudyEventData(
                        studyEventOID="SE.BASE",
                        forms=[
                            OdmFormData(
                                formOID="FORM.DM",
                                auditRecord=make_ar("AR.INL", "Inline AR 2"),
                                signature=make_sig("SIG.INL"),
                                annotations=[make_ann("ANN.INL", "Inline Ann 2")],
                                itemGroups=[
                                    OdmItemGroupData(
                                        itemGroupOID="IG.DM",
                                        items=[
                                            OdmItemData(
                                                itemOID="IT.DM.AGE",
                                                value="41",
                                                auditRecordID="AR.INL",
                                                signatureID="SIG.INL",
                                                annotationID="ANN.INL",
                                            ),
                                            OdmItemData(
                                                itemOID="IT.DM.SEX",
                                                value="M",
                                                auditRecordID="AR.SHARED",
                                            ),
                                        ],
                                    )
                                ],
                            )
                        ],
                    )
                ],
            )
        ],
    )

    archive = OdmArchive(
        dataDictionary=dd,
        metadata_versions=[
            OdmMetaDataVersion(oid="MDV.001", name="Version 1", dataDictionary=dd),
            OdmMetaDataVersion(oid="MDV.002", name="Version 2", dataDictionary=dd),
        ],
        adminData=[admin],
        clinicalData=[clin1, clin2],
    )
    xml_text = to_odm_xml(archive, validate_xsd=True)
    assert validate_odm_xml(xml_text) == []

    root = DefusedET.fromstring(xml_text)
    ns = {"odm": ODM_NS}
    clins = root.findall("odm:ClinicalData", ns)
    assert len(clins) == 2

    c1_items = clins[0].findall(".//odm:ItemData", ns)
    assert c1_items[0].attrib.get("AuditRecordID") == "AR.INL"
    # Inline Signature on ItemData collides with pool SIG.POOL -> local-first resolves to SIG.POOL_2
    assert c1_items[0].attrib.get("SignatureID") == "SIG.POOL_2"
    assert c1_items[0].attrib.get("AnnotationID") == "ANN.INL"
    # Sibling ItemData still resolves SIG.POOL to the container pool SIG.POOL
    assert c1_items[1].attrib.get("SignatureID") == "SIG.POOL"

    c2_items = clins[1].findall(".//odm:ItemData", ns)
    # Colliding inline IDs in MDV.002 resolve to MDV.002's own _2 inline elements
    assert c2_items[0].attrib.get("AuditRecordID") == "AR.INL_2"
    assert c2_items[0].attrib.get("SignatureID") == "SIG.INL_2"
    assert c2_items[0].attrib.get("AnnotationID") == "ANN.INL_2"
    # Unambiguous cross-container reference resolves to MDV.001's AR.SHARED pool element
    assert c2_items[1].attrib.get("AuditRecordID") == "AR.SHARED"


def test_dataset_json_sdtm_form_scoped_variable_labels_and_enrichment_phi_masking() -> None:
    """build_dataset_json_bundle(as_sdtm=True, mask_phi=True) masks form-scoped sensitive labels without cross-form false positives."""
    from imednet.integrations.enrichment import EnrichmentPipeline
    from imednet.models.study_config import MappingRule, StudyConfiguration
    from imednet.utils.security import global_sensitivity_registry

    forms = [
        {"formId": 101, "formKey": "DM", "formName": "Demographics"},
        {"formId": 202, "formKey": "EX", "formName": "Exposure"},
    ]
    variables = [
        {
            "variableName": "Q_CUSTOM",
            "label": "Patient Name",
            "variableType": "Text",
            "formId": 101,
            "formKey": "DM",
        },
        {
            "variableName": "Q_CONTACT",
            "label": "Email",
            "variableType": "Text",
            "formId": 101,
            "formKey": "DM",
        },
        {
            "variableName": "Q_MAPPED",
            "label": "Email",
            "variableType": "Text",
            "formId": 101,
            "formKey": "DM",
        },
        {
            "variableName": "Q_EXEMPT",
            "label": "Patient Name",
            "variableType": "Text",
            "formId": 101,
            "formKey": "DM",
        },
        {
            "variableName": "BRTHDTC",
            "label": "Date of Birth",
            "variableType": "Date",
            "formId": 101,
            "formKey": "DM",
        },
        {
            "variableName": "Q_CUSTOM",
            "label": "Dose Unit",
            "variableType": "Text",
            "formId": 202,
            "formKey": "EX",
        },
        {
            "variableName": "EXTRT",
            "label": "Treatment",
            "variableType": "Text",
            "formId": 202,
            "formKey": "EX",
        },
    ]
    records = [
        {
            "studyKey": "STUDY_SDTM_LBL",
            "recordId": 1,
            "subjectKey": "SUBJ-001",
            "formId": 101,
            "formKey": "DM",
            "recordData": {
                "Q_CUSTOM": "Alice Smith",
                "Q_CONTACT": "alice@example.org",
                "Q_MAPPED": "mapped@example.org",
                "Q_EXEMPT": "Keep Me",
                "BRTHDTC": "1985-03-15",
                "SEX": "F",
            },
        },
        {
            "studyKey": "STUDY_SDTM_LBL",
            "recordId": 2,
            "subjectKey": "SUBJ-001",
            "formId": 202,
            "formKey": "EX",
            "recordData": {
                "EXTRT": "Drug A",
                "Q_CUSTOM": "mg",
            },
        },
    ]

    pipeline = EnrichmentPipeline(
        StudyConfiguration(
            study_key="STUDY_SDTM_LBL",
            mappings=[
                MappingRule(
                    source_form_key="DM",
                    source_variable_name="Q_MAPPED",
                    target_field="ARM",
                    domain="DM",
                )
            ],
        )
    )

    global_sensitivity_registry.add_exempt_key("Q_EXEMPT")
    try:
        bundle = build_dataset_json_bundle(
            "STUDY_SDTM_LBL",
            forms=forms,
            variables=variables,
            records=records,
            as_sdtm=True,
            mask_phi=True,
            enrichment_pipeline=pipeline,
        )
    finally:
        global_sensitivity_registry.remove_exempt_key("Q_EXEMPT")
    assert set(bundle.keys()) == {"IG.DM", "IG.EX"}

    dm_env = bundle["IG.DM"]
    ex_env = bundle["IG.EX"]
    assert validate_dataset_json(dm_env) == []
    assert validate_dataset_json(ex_env) == []

    dm_cols = [c.name for c in dm_env.columns]
    dm_row = dict(zip(dm_cols, dm_env.rows[0], strict=True))
    assert dm_row["Q_CUSTOM"] == "***MASKED***"
    assert dm_row["Q_CONTACT"] == "***MASKED***"
    assert dm_row["ARM"] == "***MASKED***"
    assert dm_row["Q_EXEMPT"] == "Keep Me"
    assert dm_row["BRTHDTC"] == "1985"
    assert dm_row["SEX"] == "F"

    ex_cols = [c.name for c in ex_env.columns]
    ex_row = dict(zip(ex_cols, ex_env.rows[0], strict=True))
    assert ex_row["EXTRT"] == "Drug A"
    assert ex_row["Q_CUSTOM"] == "mg"

    serialized = to_dataset_json(dm_env) + to_dataset_json(ex_env)
    for leak in ("Alice Smith", "alice@example.org", "mapped@example.org", "1985-03-15"):
        assert leak not in serialized


def test_build_odm_archive_whitelists_with_caller_data_dictionary_and_strict_load(
    tmp_path: Path,
) -> None:
    """Direct build_odm_archive scopes caller DataDictionary, clinical entities, and AdminData."""
    from imednet.datadict.models import ItemGroup

    dm_age = DictVar(variableName="AGE", variableType="Integer", label="Age", sequence=1)
    dm_excluded = DictVar(
        variableName="EXCLUDED_VAR", variableType="Text", label="Excluded", sequence=2
    )
    ae_term = DictVar(variableName="AETERM", variableType="Text", label="AE Term", sequence=1)
    dd = DataDictionary(
        metadata=Metadata(
            extraAttributes={
                "studyName": "Whitelist Direct Study",
                "visits": [
                    {
                        "oid": "SE.SCREENING",
                        "name": "Screening",
                        "repeating": "Yes",
                        "type": "Scheduled",
                        "forms": [
                            {"formOid": "DM", "orderNumber": 1, "mandatory": "No"},
                            {"formOid": "AE", "orderNumber": 2, "mandatory": "No"},
                        ],
                    }
                ],
            },
        ),
        forms=[
            DictForm(
                formId=1,
                formKey="DM",
                formName="Demographics",
                variables=[dm_age, dm_excluded],
                itemGroups=[
                    ItemGroup(oid="IG_DM", name="DM Group", variables=[dm_age, dm_excluded])
                ],
            ),
            DictForm(
                formId=2,
                formKey="AE",
                formName="Adverse Events",
                variables=[ae_term],
            ),
        ],
    )
    records = [
        Record(
            study_key="S_DIRECT_WL",
            record_id=1,
            subject_key="SUBJ-01",
            site_id=1,
            visit_id=10,
            form_id=1,
            form_key="DM",
            record_data={"AGE": 35, "EXCLUDED_VAR": "excluded-value"},
        ),
        Record(
            study_key="S_DIRECT_WL",
            record_id=2,
            subject_key="SUBJ-02",
            site_id=2,
            visit_id=20,
            form_id=2,
            form_key="AE",
            record_data={"AETERM": "Fever"},
        ),
    ]
    subjects = [
        Subject(subject_key="SUBJ-01", site_id=1, site_name="Site 1"),
        Subject(subject_key="SUBJ-02", site_id=2, site_name="Site 2"),
    ]
    visits = [
        Visit(visit_id=10, subject_key="SUBJ-01", interval_name="Screening"),
        Visit(visit_id=20, subject_key="SUBJ-02", interval_name="Screening"),
    ]
    revisions = [
        RecordRevision(record_revision_id=1, record_id=1, record_revision=1, user="cra_in"),
        RecordRevision(record_revision_id=2, record_id=2, record_revision=1, user="cra_out"),
        {"recordRevisionId": 3, "subjectKey": "SUBJ-02", "user": "subj_rev_out"},
        {"recordRevisionId": 4, "user": "unattached_rev_out"},
    ]
    queries = [
        Query(
            annotation_id=9001,
            record_id=1,
            subject_key="SUBJ-01",
            variable="AGE",
            description="Check age",
            status=QueryStatus.OPEN,
            query_comments=[QueryComment(sequence=1, comment="OK", user="dm_in")],
        ),
        Query(
            annotation_id=9002,
            record_id=1,
            subject_key="SUBJ-01",
            variable="EXCLUDED_VAR",
            description="Check excluded",
            status=QueryStatus.OPEN,
            query_comments=[QueryComment(sequence=1, comment="Leak", user="dm_excluded")],
        ),
        Query(
            annotation_id=9003,
            record_id=None,
            subject_key="SUBJ-02",
            variable=None,
            description="Excluded subj query",
            status=QueryStatus.OPEN,
        ),
        Query(
            annotation_id=9004,
            record_id=None,
            subject_key=None,
            variable=None,
            description="Unattached query",
            status=QueryStatus.OPEN,
        ),
    ]

    archive = build_odm_archive(
        "S_DIRECT_WL",
        data_dictionary=dd,
        subjects=subjects,
        visits=visits,
        records=records,
        revisions=revisions,
        queries=queries,
        form_whitelist=[1],
        variable_whitelist=["AGE"],
        mask_phi=False,
    )

    out_path = tmp_path / "direct_scoped.odm.xml"
    to_odm_file(archive, out_path, mask_phi=False)
    assert validate_odm_xml(out_path) == []
    loaded = load_odm_archive(out_path, strict=True)

    xml_text = out_path.read_text(encoding="utf-8")
    for forbidden in (
        "EXCLUDED_VAR",
        "excluded-value",
        "AETERM",
        "Fever",
        "SUBJ-02",
        "9002",
        "9003",
        "9004",
        "AR.2",
        "AR_2",
        "cra_out",
        "subj_rev_out",
        "unattached_rev_out",
        "dm_excluded",
        "LOC.2",
    ):
        assert forbidden not in xml_text

    assert [f.formKey for f in loaded.data_dictionary.forms] == ["DM"]
    assert [v.variableName for v in loaded.data_dictionary.forms[0].variables] == ["AGE"]
    assert [s.subject_key for s in loaded.clinical_data[0].subjects] == ["SUBJ-01"]
    assert [ar.id for ar in loaded.clinical_data[0].audit_records] == ["AR_1_1"]
    assert [ann.id for ann in loaded.clinical_data[0].annotations] == ["ANN_9001_1"]


def test_build_odm_archive_whitelist_variants_and_empty_whitelist(tmp_path: Path) -> None:
    """Verify variable-only, form-only, and empty whitelists maintain strict ODM validity."""
    forms = [
        Form(form_id=1, form_key="DM", form_name="Demographics"),
        Form(form_id=2, form_key="VS", form_name="Vital Signs"),
    ]
    variables = [
        Variable(variable_id=1, variable_name="AGE", label="Age", form_id=1, form_key="DM"),
        Variable(variable_id=2, variable_name="HR", label="Heart Rate", form_id=2, form_key="VS"),
    ]
    records = [
        Record(
            study_key="S_VARIANTS",
            record_id=1,
            subject_key="SUBJ-01",
            form_id=1,
            form_key="DM",
            record_data={"AGE": 50},
        ),
        Record(
            study_key="S_VARIANTS",
            record_id=2,
            subject_key="SUBJ-02",
            form_id=2,
            form_key="VS",
            record_data={"HR": 72},
        ),
    ]
    # Query targeting an undeclared variable on record 1 (not in metadata or record_data)
    queries = [
        Query(
            annotation_id=11,
            record_id=1,
            subject_key="SUBJ-01",
            variable="UNDECLARED_QVAR",
            description="Query on undeclared var",
            status=QueryStatus.OPEN,
        )
    ]

    # 1. form_whitelist only: UNDECLARED_QVAR is not in item_oid_lookup, so ItemData is omitted
    form_only = build_odm_archive(
        "S_VARIANTS",
        forms=forms,
        variables=variables,
        records=records,
        queries=queries,
        form_whitelist=[1],
        mask_phi=False,
    )
    form_only_path = tmp_path / "form_only.odm.xml"
    to_odm_file(form_only, form_only_path, mask_phi=False)
    assert validate_odm_xml(form_only_path) == []
    loaded_form_only = load_odm_archive(form_only_path, strict=True)
    assert [s.subject_key for s in loaded_form_only.clinical_data[0].subjects] == ["SUBJ-01"]
    assert "UNDECLARED_QVAR" not in form_only_path.read_text(encoding="utf-8")

    # 2. variable_whitelist only
    var_only = build_odm_archive(
        "S_VARIANTS",
        forms=forms,
        variables=variables,
        records=records,
        queries=queries,
        variable_whitelist=["AGE"],
        mask_phi=False,
    )
    var_only_path = tmp_path / "var_only.odm.xml"
    to_odm_file(var_only, var_only_path, mask_phi=False)
    assert validate_odm_xml(var_only_path) == []
    loaded_var_only = load_odm_archive(var_only_path, strict=True)
    assert [v.variableName for f in loaded_var_only.data_dictionary.forms for v in f.variables] == [
        "AGE"
    ]

    # 3. Empty form_whitelist
    empty_wl = build_odm_archive(
        "S_VARIANTS",
        forms=forms,
        variables=variables,
        records=records,
        queries=queries,
        form_whitelist=[],
        mask_phi=False,
    )
    empty_path = tmp_path / "empty_wl.odm.xml"
    to_odm_file(empty_wl, empty_path, mask_phi=False)
    assert validate_odm_xml(empty_path) == []
    loaded_empty = load_odm_archive(empty_path, strict=True)
    assert loaded_empty.clinical_data[0].subjects == ()
    assert loaded_empty.data_dictionary.forms == []


def test_build_odm_archive_unfiltered_declares_queried_only_variable_in_metadata(
    tmp_path: Path,
) -> None:
    """Unfiltered build_odm_archive declares queried-only variables in MetaDataVersion and preserves empty subjects."""
    forms = [Form(form_id=1, form_key="DM", form_name="Demographics")]
    variables = [
        Variable(variable_id=1, variable_name="AGE", label="Age", form_id=1, form_key="DM"),
    ]
    subjects = [
        Subject(subject_key="SUBJ-01", site_id=1, site_name="Site 1"),
        Subject(subject_key="SUBJ-NO-RECORDS", site_id=1, site_name="Site 1"),
    ]
    records = [
        Record(
            study_key="S_QUERIED_ONLY",
            record_id=10,
            subject_key="SUBJ-01",
            site_id=1,
            form_id=1,
            form_key="DM",
            record_data={"AGE": 42},
        )
    ]
    queries = [
        Query(
            annotation_id=7001,
            record_id=10,
            subject_key="SUBJ-01",
            variable="QUERIED_EMPTY_VAR",
            description="Please provide missing value",
            status=QueryStatus.OPEN,
        )
    ]

    archive = build_odm_archive(
        "S_QUERIED_ONLY",
        forms=forms,
        variables=variables,
        subjects=subjects,
        records=records,
        queries=queries,
        mask_phi=False,
    )

    out_path = tmp_path / "unfiltered_queried_only.odm.xml"
    to_odm_file(archive, out_path, mask_phi=False)
    assert validate_odm_xml(out_path) == []
    loaded = load_odm_archive(out_path, strict=True)

    dd_vars = {v.variableName for v in loaded.data_dictionary.forms[0].variables}
    assert dd_vars == {"AGE", "QUERIED_EMPTY_VAR"}
    assert {s.subject_key for s in loaded.clinical_data[0].subjects} == {
        "SUBJ-01",
        "SUBJ-NO-RECORDS",
    }
    subj_01 = next(s for s in loaded.clinical_data[0].subjects if s.subject_key == "SUBJ-01")
    items = subj_01.study_events[0].forms[0].item_groups[0].items
    queried_items = [it for it in items if it.item_oid == "QUERIED_EMPTY_VAR"]
    assert len(queried_items) == 1
    assert queried_items[0].is_null is True
    assert queried_items[0].annotation_id == "ANN_7001_1"


def test_map_queries_to_annotations_variable_label_and_record_sensitivity() -> None:
    """map_queries_to_annotations propagates form-scoped labels, fallback labels, and inherited sensitivity."""
    from imednet.datadict.cdisc_builders import map_queries_to_annotations

    queries = [
        Query(
            annotation_id=501,
            record_id=10,
            subject_key="SUBJ-01",
            variable="Q01",
            description="Check spelling",
            status=QueryStatus.OPEN,
            query_comments=[
                QueryComment(sequence=1, comment="Initial text mentions John Doe"),
                QueryComment(sequence=2, comment="Confirmed John Doe on source"),
            ],
        ),
        Query(
            annotation_id=502,
            record_id=11,
            subject_key="SUBJ-01",
            variable="Q01",
            description="Confirm John Doe middle initial",
            status=QueryStatus.OPEN,
        ),
        Query(
            annotation_id=503,
            record_id=20,
            subject_key="SUBJ-02",
            variable="Q01",
            status=QueryStatus.OPEN,
            query_comments=[QueryComment(sequence=1, comment="Favorite color is Blue")],
        ),
        Query(
            annotation_id=504,
            record_id=21,
            subject_key="SUBJ-03",
            variable="Q01",
            status=QueryStatus.OPEN,
            query_comments=[QueryComment(sequence=1, comment="Unlabeled form note Green")],
        ),
        Query(
            annotation_id=505,
            record_id=30,
            subject_key="SUBJ-04",
            variable="DERIVED_CODE",
            status=QueryStatus.OPEN,
            query_comments=[QueryComment(sequence=1, comment="Inherited sensitive Jane Roe")],
        ),
    ]

    by_rec_var, _, _, _ = map_queries_to_annotations(
        queries,
        mask_phi=True,
        variable_labels={"Q01": "Patient Name", "DERIVED_CODE": "Derived Code"},
        record_variable_labels={(20, "Q01"): "Favorite Color", (21, "Q01"): None},
        sensitive_record_variables={(30, "DERIVED_CODE")},
    )

    assert [a.comment for a in by_rec_var[(10, "Q01")]] == ["***MASKED***", "***MASKED***"]
    assert [a.comment for a in by_rec_var[(11, "Q01")]] == ["***MASKED***"]
    assert [a.comment for a in by_rec_var[(20, "Q01")]] == ["Favorite color is Blue"]
    assert [a.comment for a in by_rec_var[(21, "Q01")]] == ["Unlabeled form note Green"]
    assert [a.comment for a in by_rec_var[(30, "DERIVED_CODE")]] == ["***MASKED***"]

    unmasked_by_rec_var, _, _, _ = map_queries_to_annotations(
        queries,
        mask_phi=False,
        variable_labels={"Q01": "Patient Name"},
        record_variable_labels={(20, "Q01"): "Favorite Color"},
        sensitive_record_variables={(30, "DERIVED_CODE")},
    )
    assert "John Doe" in (unmasked_by_rec_var[(10, "Q01")][0].comment or "")
    assert "John Doe" in (unmasked_by_rec_var[(10, "Q01")][1].comment or "")
    assert "Jane Roe" in (unmasked_by_rec_var[(30, "DERIVED_CODE")][0].comment or "")


def test_build_odm_archive_masks_coded_phi_variable_query_annotations_and_colliding_forms() -> None:
    """build_odm_archive masks multi-comment queries on coded PHI variables while avoiding false positives on colliding forms."""
    forms = [
        Form(form_id=1, form_key="AAA_SURVEY", form_name="Participant Survey"),
        Form(form_id=2, form_key="DM", form_name="Demographics"),
    ]
    variables = [
        Variable(
            variable_id=1,
            variable_name="Q01",
            label="Favorite Color",
            form_id=1,
            form_key="AAA_SURVEY",
        ),
        Variable(
            variable_id=2, variable_name="Q01", label="Patient Name", form_id=2, form_key="DM"
        ),
        Variable(variable_id=3, variable_name="AGE", label="Age", form_id=2, form_key="DM"),
    ]
    subjects = [Subject(subject_key="SUBJ-01", site_id=1, site_name="Site 1")]
    records = [
        Record(
            study_key="S_CODED_PHI",
            record_id=10,
            subject_key="SUBJ-01",
            site_id=1,
            form_id=2,
            form_key="DM",
            record_data={"Q01": "John Doe", "AGE": 42},
        ),
        Record(
            study_key="S_CODED_PHI",
            record_id=20,
            subject_key="SUBJ-01",
            site_id=1,
            form_id=1,
            form_key="AAA_SURVEY",
            record_data={"Q01": "Navy Blue"},
        ),
    ]
    queries = [
        Query(
            annotation_id=500,
            record_id=10,
            subject_key="SUBJ-01",
            variable="Q01",
            description="Verify name",
            status=QueryStatus.OPEN,
            query_comments=[
                QueryComment(sequence=1, comment="First comment mentions John Doe"),
                QueryComment(sequence=2, comment="Second comment confirms John Doe"),
            ],
        ),
        Query(
            annotation_id=501,
            record_id=20,
            subject_key="SUBJ-01",
            variable="Q01",
            status=QueryStatus.OPEN,
            query_comments=[
                QueryComment(sequence=1, comment="Clarify color Blue"),
                QueryComment(sequence=2, comment="Confirmed Navy Blue"),
            ],
        ),
        Query(
            annotation_id=502,
            record_id=10,
            subject_key="SUBJ-01",
            variable="AGE",
            status=QueryStatus.OPEN,
            query_comments=[QueryComment(sequence=1, comment="Verify age 42")],
        ),
        Query(
            annotation_id=503,
            record_id=999,
            subject_key="SUBJ-01",
            variable="Q01",
            status=QueryStatus.OPEN,
            query_comments=[QueryComment(sequence=1, comment="Orphan query mentions Alice Smith")],
        ),
    ]

    masked_archive = build_odm_archive(
        "S_CODED_PHI",
        forms=forms,
        variables=variables,
        subjects=subjects,
        records=records,
        queries=queries,
        mask_phi=True,
    )

    pool_by_id = {ann.id: ann.comment for ann in masked_archive.clinical_data[0].annotations}
    assert pool_by_id["ANN_500_1"] == "***MASKED***"
    assert pool_by_id["ANN_500_2"] == "***MASKED***"
    assert pool_by_id["ANN_503_1"] == "***MASKED***"
    assert pool_by_id["ANN_501_1"] == "Clarify color Blue"
    assert pool_by_id["ANN_501_2"] == "Confirmed Navy Blue"
    assert pool_by_id["ANN_502_1"] == "Verify age 42"

    xml_str = to_odm_xml(masked_archive, mask_phi=True)
    assert validate_odm_xml(xml_str) == []
    assert "John Doe" not in xml_str
    assert "Alice Smith" not in xml_str
    assert "Confirmed Navy Blue" in xml_str
    assert "Verify age 42" in xml_str

    stream_buf = io.StringIO()
    write_odm_xml_stream(masked_archive, stream_buf, mask_phi=True)
    stream_xml = stream_buf.getvalue()
    assert validate_odm_xml(stream_xml) == []
    assert "John Doe" not in stream_xml
    assert "Alice Smith" not in stream_xml
    assert "Confirmed Navy Blue" in stream_xml

    unmasked_archive = build_odm_archive(
        "S_CODED_PHI",
        forms=forms,
        variables=variables,
        subjects=subjects,
        records=records,
        queries=queries,
        mask_phi=False,
    )
    unmasked_xml = to_odm_xml(unmasked_archive, mask_phi=False)
    assert validate_odm_xml(unmasked_xml) == []
    assert "John Doe" in unmasked_xml
    assert "Alice Smith" in unmasked_xml


def test_odm_xml_reemit_and_merge_mask_multi_comment_sensitive_pools_without_seqnum_overmask() -> (
    None
):
    """Re-emitting unmasked and merged archives with mask_phi=True masks all sensitive pooled comments without over-masking colliding seq_num values."""
    from imednet.datadict.cdisc_builders import merge_odm_archives

    forms = [Form(form_id=1, form_key="DM", form_name="Demographics")]
    variables = [
        Variable(
            variable_id=1, variable_name="Q01", label="Patient Name", form_id=1, form_key="DM"
        ),
        Variable(
            variable_id=2, variable_name="NOTE", label="Clinical Note", form_id=1, form_key="DM"
        ),
    ]
    subjects = [Subject(subject_key="SUBJ-01", site_id=1, site_name="Site 1")]

    prior_unmasked = build_odm_archive(
        "S_MERGE_PHI",
        forms=forms,
        variables=variables,
        subjects=subjects,
        records=[
            Record(
                study_key="S_MERGE_PHI",
                record_id=10,
                subject_key="SUBJ-01",
                site_id=1,
                form_id=1,
                form_key="DM",
                record_data={"Q01": "John Doe"},
            )
        ],
        queries=[
            Query(
                annotation_id=500,
                record_id=10,
                subject_key="SUBJ-01",
                variable="Q01",
                status=QueryStatus.OPEN,
                query_comments=[
                    QueryComment(sequence=1, comment="First comment John Doe"),
                    QueryComment(sequence=2, comment="Second comment John Doe"),
                ],
            )
        ],
        mask_phi=False,
    )

    # Confirm the unmasked archive contains the raw PHI comments and only links the final annotation ID.
    prior_pool = {a.id: a for a in prior_unmasked.clinical_data[0].annotations}
    assert prior_pool["ANN_500_1"].seq_num == 1
    assert "John Doe" in (prior_pool["ANN_500_1"].comment or "")
    assert "John Doe" in (prior_pool["ANN_500_2"].comment or "")

    # Re-emitting the unmasked archive with mask_phi=True must mask both pooled comments.
    reemitted_xml = to_odm_xml(prior_unmasked, mask_phi=True)
    assert validate_odm_xml(reemitted_xml) == []
    assert "John Doe" not in reemitted_xml

    reemitted_buf = io.StringIO()
    write_odm_xml_stream(prior_unmasked, reemitted_buf, mask_phi=True)
    assert validate_odm_xml(reemitted_buf.getvalue()) == []
    assert "John Doe" not in reemitted_buf.getvalue()

    # Build a delta archive with an unrelated non-sensitive comment that also has seq_num=1.
    delta_unmasked = build_odm_archive(
        "S_MERGE_PHI",
        forms=forms,
        variables=variables,
        subjects=subjects,
        records=[
            Record(
                study_key="S_MERGE_PHI",
                record_id=11,
                subject_key="SUBJ-01",
                site_id=1,
                form_id=1,
                form_key="DM",
                record_data={"NOTE": "Routine visit"},
            )
        ],
        queries=[
            Query(
                annotation_id=600,
                record_id=11,
                subject_key="SUBJ-01",
                variable="NOTE",
                status=QueryStatus.OPEN,
                query_comments=[
                    QueryComment(sequence=1, comment="Routine protocol check passed"),
                ],
            )
        ],
        mask_phi=False,
    )
    assert delta_unmasked.clinical_data[0].annotations[0].seq_num == 1

    merged = merge_odm_archives(prior_unmasked, delta_unmasked)
    merged_xml = to_odm_xml(merged, mask_phi=True)
    assert validate_odm_xml(merged_xml) == []
    assert "John Doe" not in merged_xml
    assert "Routine protocol check passed" in merged_xml

    merged_buf = io.StringIO()
    write_odm_xml_stream(merged, merged_buf, mask_phi=True)
    merged_stream_xml = merged_buf.getvalue()
    assert validate_odm_xml(merged_stream_xml) == []
    assert "John Doe" not in merged_stream_xml
    assert "Routine protocol check passed" in merged_stream_xml

    # Also verify ReferenceData pooled annotations mask all sensitive inline comments without over-masking.
    ref_ann_1 = prior_pool["ANN_500_1"]
    ref_ann_2 = prior_pool["ANN_500_2"]
    ref_ann_safe = delta_unmasked.clinical_data[0].annotations[0]
    ref_archive = prior_unmasked.model_copy(
        update={
            "clinical_data": (),
            "reference_data": (
                OdmReferenceData(
                    studyOID="S_MERGE_PHI",
                    metaDataVersionOID="MDV.001",
                    itemGroups=(
                        OdmItemGroupData(
                            itemGroupOID="IG_DM",
                            itemGroupRepeatKey="10",
                            items=(
                                OdmItemData(
                                    itemOID="Q01",
                                    value="John Doe",
                                    annotationID="ANN_500_2",
                                    annotations=(
                                        ref_ann_1.model_copy(update={"id": "ANN_500_1"}),
                                        ref_ann_2.model_copy(update={"id": None}),
                                    ),
                                ),
                                OdmItemData(
                                    itemOID="NOTE",
                                    value="Routine visit",
                                    annotationID="ANN_600_1",
                                    annotations=(ref_ann_safe.model_copy(update={"id": None}),),
                                ),
                            ),
                        ),
                    ),
                    annotations=(ref_ann_1, ref_ann_2, ref_ann_safe),
                ),
            ),
        }
    )
    ref_xml = to_odm_xml(ref_archive, mask_phi=True)
    assert validate_odm_xml(ref_xml) == []
    assert "John Doe" not in ref_xml
    assert "Routine protocol check passed" in ref_xml


def test_build_odm_archive_file_type_resolution_and_snapshot_conflict() -> None:
    """build_odm_archive resolves file_type from include_deleted and rejects Snapshot conflicts."""
    active_record = {
        "recordId": 1,
        "subjectKey": "SUBJ-1",
        "formKey": "DM",
        "visitId": 10,
        "deleted": False,
        "recordData": {"AGE": 42},
    }
    deleted_record = {
        "recordId": 2,
        "subjectKey": "SUBJ-2",
        "formKey": "DM",
        "visitId": 10,
        "deleted": True,
        "recordData": {"AGE": 55},
    }

    # 1. Default Snapshot exclusion (include_deleted=False, file_type=None)
    default_snapshot = build_odm_archive(
        "FT_STUDY",
        records=[active_record, deleted_record],
        mask_phi=False,
    )
    assert default_snapshot.file_type == "Snapshot"
    snapshot_subjects = {s.subject_key: s for s in default_snapshot.clinical_data[0].subjects}
    assert set(snapshot_subjects.keys()) == {"SUBJ-1"}
    assert validate_odm_xml(to_odm_xml(default_snapshot)) == []

    # 2. Implicit Transactional promotion (include_deleted=True, file_type=None)
    implicit_tx = build_odm_archive(
        "FT_STUDY",
        records=[active_record, deleted_record],
        include_deleted=True,
        mask_phi=False,
    )
    assert implicit_tx.file_type == "Transactional"
    tx_subjects = {s.subject_key: s for s in implicit_tx.clinical_data[0].subjects}
    assert set(tx_subjects.keys()) == {"SUBJ-1", "SUBJ-2"}
    subj1_ig = tx_subjects["SUBJ-1"].study_events[0].forms[0].item_groups[0]
    subj2_ig = tx_subjects["SUBJ-2"].study_events[0].forms[0].item_groups[0]
    assert subj1_ig.transaction_type is None
    assert subj2_ig.transaction_type == "Remove"
    assert validate_odm_xml(to_odm_xml(implicit_tx)) == []

    # 3. Explicit file_type="Transactional" with include_deleted=False excludes deleted records
    explicit_tx_no_del = build_odm_archive(
        "FT_STUDY",
        records=[active_record, deleted_record],
        file_type="Transactional",
        include_deleted=False,
        mask_phi=False,
    )
    assert explicit_tx_no_del.file_type == "Transactional"
    tx_no_del_subjects = {s.subject_key: s for s in explicit_tx_no_del.clinical_data[0].subjects}
    assert set(tx_no_del_subjects.keys()) == {"SUBJ-1"}
    assert validate_odm_xml(to_odm_xml(explicit_tx_no_del)) == []

    # 4. ValueError on file_type="Snapshot" with include_deleted=True across record inputs
    for case_records in ([active_record, deleted_record], [active_record], []):
        with pytest.raises(ValueError, match="Snapshot"):
            build_odm_archive(
                "FT_STUDY",
                records=case_records,
                file_type="Snapshot",
                include_deleted=True,
                mask_phi=False,
            )


def test_build_odm_archive_multi_variable_queries_and_null_item_whitelist(
    tmp_path: Path,
) -> None:
    """build_odm_archive handles multi-variable queries on one record and whitelisted queried-only null items."""
    forms = [Form(form_id=1, form_key="DM", form_name="Demographics")]
    variables = [
        Variable(variable_id=1, variable_name="AGE", label="Age", form_id=1, form_key="DM"),
        Variable(
            variable_id=2,
            variable_name="BMI",
            label="Body Mass Index",
            form_id=1,
            form_key="DM",
        ),
        Variable(variable_id=3, variable_name="SEX", label="Sex", form_id=1, form_key="DM"),
        Variable(
            variable_id=4,
            variable_name="WEIGHT",
            label="Weight",
            form_id=1,
            form_key="DM",
        ),
    ]
    records = [
        Record(
            study_key="S_MULTI_Q",
            record_id=101,
            subject_key="SUBJ-01",
            site_id=1,
            form_id=1,
            form_key="DM",
            record_data={"SEX": "F", "AGE": 34},
        )
    ]
    queries = [
        Query(
            annotation_id=8001,
            record_id=101,
            subject_key="SUBJ-01",
            variable="WEIGHT",
            description="Missing weight value",
            status=QueryStatus.OPEN,
        ),
        Query(
            annotation_id=8002,
            record_id=101,
            subject_key="SUBJ-01",
            variable="AGE",
            description="Confirm age",
            status=QueryStatus.OPEN,
        ),
        Query(
            annotation_id=8003,
            record_id=101,
            subject_key="SUBJ-01",
            variable="BMI",
            description="Missing BMI value",
            status=QueryStatus.OPEN,
        ),
    ]

    # 1. Unfiltered archive: preserves sorted variable ordering and emits IsNull="Yes" for absent queried vars
    archive = build_odm_archive(
        "S_MULTI_Q",
        forms=forms,
        variables=variables,
        records=records,
        queries=queries,
        mask_phi=False,
    )
    out_path = tmp_path / "multi_q.odm.xml"
    to_odm_file(archive, out_path, mask_phi=False)
    assert validate_odm_xml(out_path) == []
    loaded = load_odm_archive(out_path, strict=True)

    items = loaded.clinical_data[0].subjects[0].study_events[0].forms[0].item_groups[0].items
    assert [it.item_oid for it in items] == ["AGE", "BMI", "SEX", "WEIGHT"]
    by_oid = {it.item_oid: it for it in items}
    assert by_oid["AGE"].value == "34"
    assert by_oid["AGE"].is_null is False
    assert by_oid["AGE"].annotation_id == "ANN_8002_1"
    assert by_oid["BMI"].value is None
    assert by_oid["BMI"].is_null is True
    assert by_oid["BMI"].annotation_id == "ANN_8003_1"
    assert by_oid["SEX"].value == "F"
    assert by_oid["SEX"].is_null is False
    assert by_oid["SEX"].annotation_id is None
    assert by_oid["WEIGHT"].value is None
    assert by_oid["WEIGHT"].is_null is True
    assert by_oid["WEIGHT"].annotation_id == "ANN_8001_1"
    global_ann_ids = {ann.id for ann in loaded.clinical_data[0].annotations}
    assert {"ANN_8001_1", "ANN_8002_1", "ANN_8003_1"}.issubset(global_ann_ids)

    # 2. Whitelisted export: retains whitelisted queried-only null item and filters unlisted queried var
    wl_archive = build_odm_archive(
        "S_MULTI_Q",
        forms=forms,
        variables=variables,
        records=records,
        queries=queries,
        variable_whitelist=["AGE", "BMI"],
        mask_phi=False,
    )
    wl_path = tmp_path / "multi_q_wl.odm.xml"
    to_odm_file(wl_archive, wl_path, mask_phi=False)
    assert validate_odm_xml(wl_path) == []
    loaded_wl = load_odm_archive(wl_path, strict=True)
    wl_items = loaded_wl.clinical_data[0].subjects[0].study_events[0].forms[0].item_groups[0].items
    assert [it.item_oid for it in wl_items] == ["AGE", "BMI"]
    wl_by_oid = {it.item_oid: it for it in wl_items}
    assert wl_by_oid["BMI"].is_null is True
    assert wl_by_oid["BMI"].annotation_id == "ANN_8003_1"
    assert wl_by_oid["AGE"].annotation_id == "ANN_8002_1"


def test_build_odm_archive_non_integer_and_boolean_record_ids_skip_query_index(
    tmp_path: Path,
) -> None:
    """Records with None, string, or boolean record_id skip queried_vars_by_rec lookup cleanly."""
    records: list[dict[str, Any]] = [
        {
            "recordId": 0,
            "subjectKey": "SUBJ-INT-0",
            "formKey": "DM",
            "recordData": {"AGE": 20},
        },
        {
            "recordId": 1,
            "subjectKey": "SUBJ-INT-1",
            "formKey": "DM",
            "recordData": {"AGE": 21},
        },
        {
            "recordId": False,
            "subjectKey": "SUBJ-BOOL-FALSE",
            "formKey": "DM",
            "recordData": {"AGE": 22},
        },
        {
            "recordId": True,
            "subjectKey": "SUBJ-BOOL-TRUE",
            "formKey": "DM",
            "recordData": {"AGE": 23},
        },
        {
            "recordId": "1",
            "subjectKey": "SUBJ-STR-1",
            "formKey": "DM",
            "recordData": {"AGE": 24},
        },
        {
            "recordId": None,
            "subjectKey": "SUBJ-NONE",
            "formKey": "DM",
            "recordData": {"AGE": 25},
        },
    ]
    queries = [
        Query(
            annotation_id=9000,
            record_id=0,
            subject_key="SUBJ-INT-0",
            variable="Q_FOR_ZERO",
            description="Query for integer record 0",
            status=QueryStatus.OPEN,
        ),
        Query(
            annotation_id=9001,
            record_id=1,
            subject_key="SUBJ-INT-1",
            variable="Q_FOR_ONE",
            description="Query for integer record 1",
            status=QueryStatus.OPEN,
        ),
    ]

    archive = build_odm_archive(
        "S_EDGE_RIDS",
        records=records,
        queries=queries,
        mask_phi=False,
    )
    out_path = tmp_path / "edge_rids.odm.xml"
    to_odm_file(archive, out_path, mask_phi=False)
    assert validate_odm_xml(out_path) == []

    by_subj = {s.subject_key: s for s in archive.clinical_data[0].subjects}

    def _item_map(subj_key: str) -> dict[str, Any]:
        ig = by_subj[subj_key].study_events[0].forms[0].item_groups[0]
        return {it.item_oid: it for it in ig.items}

    int0_items = _item_map("SUBJ-INT-0")
    assert set(int0_items) == {"AGE", "Q_FOR_ZERO"}
    assert int0_items["Q_FOR_ZERO"].is_null is True
    assert int0_items["Q_FOR_ZERO"].annotation_id == "ANN_9000_1"

    int1_items = _item_map("SUBJ-INT-1")
    assert set(int1_items) == {"AGE", "Q_FOR_ONE"}
    assert int1_items["Q_FOR_ONE"].is_null is True
    assert int1_items["Q_FOR_ONE"].annotation_id == "ANN_9001_1"

    for non_int_subj in ("SUBJ-BOOL-FALSE", "SUBJ-BOOL-TRUE", "SUBJ-STR-1", "SUBJ-NONE"):
        non_int_items = _item_map(non_int_subj)
        assert set(non_int_items) == {"AGE"}
        assert non_int_items["AGE"].annotation_id is None


def test_build_odm_archive_preindexed_queried_vars_many_records() -> None:
    """build_odm_archive accurately attaches queried variables across many queried records."""
    record_count = 600
    forms = [Form(form_id=1, form_key="VS", form_name="Vital Signs")]
    variables = [
        Variable(variable_id=1, variable_name="HR", label="Heart Rate", form_id=1, form_key="VS"),
        Variable(
            variable_id=2,
            variable_name="SBP",
            label="Systolic BP",
            form_id=1,
            form_key="VS",
        ),
        Variable(
            variable_id=3,
            variable_name="TEMP",
            label="Temperature",
            form_id=1,
            form_key="VS",
        ),
    ]
    records = [
        Record(
            study_key="S_SCALE",
            record_id=idx,
            subject_key=f"SUBJ-{idx:04d}",
            site_id=1,
            form_id=1,
            form_key="VS",
            record_data={"HR": 60 + (idx % 40)},
        )
        for idx in range(1, record_count + 1)
    ]
    queries: list[Query] = []
    for idx in range(1, record_count + 1):
        # Every record has a query on absent SBP; every 5th also has a query on absent TEMP
        queries.append(
            Query(
                annotation_id=10_000 + idx * 2,
                record_id=idx,
                subject_key=f"SUBJ-{idx:04d}",
                variable="SBP",
                description=f"Provide SBP for {idx}",
                status=QueryStatus.OPEN,
            )
        )
        if idx % 5 == 0:
            queries.append(
                Query(
                    annotation_id=10_000 + idx * 2 + 1,
                    record_id=idx,
                    subject_key=f"SUBJ-{idx:04d}",
                    variable="TEMP",
                    description=f"Provide TEMP for {idx}",
                    status=QueryStatus.OPEN,
                )
            )

    archive = build_odm_archive(
        "S_SCALE",
        forms=forms,
        variables=variables,
        records=records,
        queries=queries,
        mask_phi=False,
    )

    subjects = archive.clinical_data[0].subjects
    assert len(subjects) == record_count
    assert len(archive.clinical_data[0].annotations) == len(queries)

    for idx, subj in enumerate(subjects, 1):
        assert subj.subject_key == f"SUBJ-{idx:04d}"
        items = subj.study_events[0].forms[0].item_groups[0].items
        expected_oids = ["HR", "SBP", "TEMP"] if idx % 5 == 0 else ["HR", "SBP"]
        assert [it.item_oid for it in items] == expected_oids
        by_oid = {it.item_oid: it for it in items}
        assert by_oid["HR"].is_null is False
        assert by_oid["SBP"].is_null is True
        assert by_oid["SBP"].annotation_id == f"ANN_{10_000 + idx * 2}_1"
        if idx % 5 == 0:
            assert by_oid["TEMP"].is_null is True
            assert by_oid["TEMP"].annotation_id == f"ANN_{10_000 + idx * 2 + 1}_1"


def test_snapshot_odm_omits_removed_nodes_across_all_levels_and_apis(tmp_path: Path) -> None:
    """Snapshot ODM emission omits Remove nodes across all 6 ODM types, pools, and metadata scans."""
    import xml.etree.ElementTree as ET

    from imednet.datadict.emit import ODM_NS
    from imednet.datadict.exchange import (
        OdmAnnotation,
        OdmClinicalData,
        OdmFlag,
        OdmFormData,
        OdmStudyEventData,
        OdmSubjectData,
    )

    dd = DataDictionary(
        metadata=Metadata(studyKey="SNAP_TEST"),
        forms=[
            DictForm(
                formKey="AE",
                formName="Adverse Events",
                variables=[
                    DictVar(variableName="AETERM", label="AE Term", variableType="text"),
                    DictVar(variableName="AESEV", label="AE Severity", variableType="text"),
                ],
            ),
            DictForm(
                formKey="DM",
                formName="Demographics",
                variables=[
                    DictVar(variableName="SEX", label="Sex", variableType="text"),
                ],
            ),
        ],
    )

    subjects = (
        OdmSubjectData(
            subjectKey="SUBJ-REMOVED",
            transactionType="Remove",
            annotations=(
                OdmAnnotation(
                    seqNum=1,
                    id="ANN_REMOVED_SUBJ",
                    comment="Removed subject note",
                    flags=(
                        OdmFlag(
                            flagValue="DEL",
                            flagValueCodeListOID="CL.FLAG.REMOVED_SUBJ",
                        ),
                    ),
                ),
            ),
            studyEvents=(
                OdmStudyEventData(
                    studyEventOID="SE.REMOVED_SUBJ",
                    forms=(
                        OdmFormData(
                            formOID="DM",
                            itemGroups=(
                                OdmItemGroupData(
                                    itemGroupOID="IG.DM",
                                    items=(OdmItemData(itemOID="SEX", value="F"),),
                                ),
                            ),
                        ),
                    ),
                ),
            ),
        ),
        OdmSubjectData(
            subjectKey="SUBJ-ACTIVE",
            transactionType="Upsert",
            annotations=(
                OdmAnnotation(
                    seqNum=1,
                    id="ANN_SUBJ_REM",
                    transactionType="Remove",
                    comment="Removed subject annotation",
                    flags=(
                        OdmFlag(
                            flagValue="REM",
                            flagValueCodeListOID="CL.FLAG.SUBJ_REM",
                        ),
                    ),
                ),
                OdmAnnotation(
                    seqNum=2,
                    id="ANN_SUBJ_LIVE",
                    transactionType="Insert",
                    comment="Active subject annotation",
                ),
            ),
            studyEvents=(
                OdmStudyEventData(
                    studyEventOID="SE.REMOVED_VISIT",
                    transactionType="Remove",
                    forms=(
                        OdmFormData(
                            formOID="DM",
                            itemGroups=(
                                OdmItemGroupData(
                                    itemGroupOID="IG.DM",
                                    items=(OdmItemData(itemOID="SEX", value="M"),),
                                ),
                            ),
                        ),
                    ),
                ),
                OdmStudyEventData(
                    studyEventOID="SE.BASELINE",
                    transactionType="Update",
                    forms=(
                        OdmFormData(
                            formOID="DM",
                            transactionType="Remove",
                            itemGroups=(
                                OdmItemGroupData(
                                    itemGroupOID="IG.DM",
                                    items=(OdmItemData(itemOID="SEX", value="X"),),
                                ),
                            ),
                        ),
                        OdmFormData(
                            formOID="AE",
                            transactionType="Context",
                            itemGroups=(
                                OdmItemGroupData(
                                    itemGroupOID="IG.AE",
                                    itemGroupRepeatKey="2",
                                    transactionType="Remove",
                                    items=(OdmItemData(itemOID="AETERM", value="Voided IG"),),
                                ),
                                OdmItemGroupData(
                                    itemGroupOID="IG.AE",
                                    itemGroupRepeatKey="1",
                                    items=(
                                        OdmItemData(
                                            itemOID="AETERM",
                                            value="Headache (VOIDED)",
                                            transactionType="Remove",
                                        ),
                                        OdmItemData(
                                            itemOID="AETERM",
                                            value="Fatigue",
                                            annotationID="ANN_POOL_CLIN_LIVE",
                                        ),
                                        OdmItemData(
                                            itemOID="AESEV",
                                            value="Moderate",
                                            annotationID="ANN_POOL_CLIN_REM",
                                            annotations=(
                                                OdmAnnotation(
                                                    seqNum=1,
                                                    id="ANN_INLINE_REM",
                                                    transactionType="Remove",
                                                    comment="Removed inline annotation",
                                                ),
                                                OdmAnnotation(
                                                    seqNum=2,
                                                    id="ANN_INLINE_LIVE",
                                                    comment="Active inline annotation",
                                                ),
                                            ),
                                        ),
                                        OdmItemData(
                                            itemOID="AESEV",
                                            value="Mild",
                                            annotationID="ANN_INLINE_REM_SELF",
                                            annotations=(
                                                OdmAnnotation(
                                                    seqNum=1,
                                                    id="ANN_INLINE_REM_SELF",
                                                    transactionType="Remove",
                                                    comment="Removed self-referenced inline note",
                                                ),
                                            ),
                                        ),
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            ),
        ),
    )

    archive = OdmArchive(
        fileOID="ODM_SNAP_REMOVE",
        fileType="Transactional",
        creationDateTime="2026-01-01T00:00:00Z",
        dataDictionary=dd,
        referenceData=(
            OdmReferenceData(
                studyOID="SNAP_TEST",
                metaDataVersionOID="MDV.001",
                itemGroups=(
                    OdmItemGroupData(
                        itemGroupOID="IG.REF_REMOVED",
                        transactionType="Remove",
                        items=(OdmItemData(itemOID="IT.REF_REMOVED", value="OLD"),),
                    ),
                    OdmItemGroupData(
                        itemGroupOID="IG.REF_LIVE",
                        items=(
                            OdmItemData(
                                itemOID="IT.REF_LIVE",
                                value="ACTIVE_REF",
                                annotationID="ANN_POOL_REF_REM",
                            ),
                            OdmItemData(
                                itemOID="IT.REF_ITEM_REM",
                                value="REMOVED_REF_ITEM",
                                transactionType="Remove",
                            ),
                        ),
                    ),
                ),
                annotations=(
                    OdmAnnotation(
                        seqNum=1,
                        id="ANN_POOL_REF_REM",
                        transactionType="Remove",
                        comment="Removed reference pool note",
                        flags=(
                            OdmFlag(
                                flagValue="REF_REM",
                                flagValueCodeListOID="CL.FLAG.POOL_REF_REM",
                            ),
                        ),
                    ),
                    OdmAnnotation(
                        seqNum=2,
                        id="ANN_POOL_REF_LIVE",
                        comment="Active reference pool note",
                    ),
                ),
            ),
        ),
        clinicalData=(
            OdmClinicalData(
                studyOID="SNAP_TEST",
                metaDataVersionOID="MDV.001",
                subjects=subjects,
                annotations=(
                    OdmAnnotation(
                        seqNum=1,
                        id="ANN_POOL_CLIN_REM",
                        transactionType="Remove",
                        comment="Removed clinical pool note",
                        flags=(
                            OdmFlag(
                                flagValue="CLIN_REM",
                                flagValueCodeListOID="CL.FLAG.POOL_CLIN_REM",
                            ),
                        ),
                    ),
                    OdmAnnotation(
                        seqNum=2,
                        id="ANN_POOL_CLIN_LIVE",
                        comment="Active clinical pool note",
                    ),
                ),
            ),
        ),
    )

    snap_xml = to_odm_xml(archive, file_type="Snapshot", mask_phi=False, validate_xsd=True)
    snap_file = tmp_path / "snapshot_omitted.odm.xml"
    to_odm_file(archive, snap_file, file_type="Snapshot", mask_phi=False, validate_xsd=True)
    assert snap_file.read_text(encoding="utf-8") == snap_xml

    stream_archive = archive.model_copy(
        update={
            "clinical_data": (archive.clinical_data[0].model_copy(update={"subjects": ()}),),
        }
    )
    stream_buf = io.StringIO()
    write_odm_xml_stream(
        stream_archive,
        stream_buf,
        file_type="Snapshot",
        subject_stream=iter(subjects),
        mask_phi=False,
        validate_xsd=True,
    )
    stream_snap_xml = stream_buf.getvalue()
    assert stream_snap_xml == snap_xml

    for xml_text in (snap_xml, stream_snap_xml):
        assert validate_odm_xml(xml_text) == []
        assert 'TransactionType="Remove"' not in xml_text
        for forbidden in (
            "SUBJ-REMOVED",
            "SE.REMOVED_SUBJ",
            "SE.REMOVED_VISIT",
            "Headache (VOIDED)",
            "Voided IG",
            "ANN_REMOVED_SUBJ",
            "ANN_SUBJ_REM",
            "ANN_INLINE_REM",
            "ANN_INLINE_REM_SELF",
            "ANN_POOL_CLIN_REM",
            "ANN_POOL_REF_REM",
            "IG.REF_REMOVED",
            "IT.REF_REMOVED",
            "IT.REF_ITEM_REM",
            "CL.FLAG.REMOVED_SUBJ",
            "CL.FLAG.SUBJ_REM",
            "CL.FLAG.POOL_CLIN_REM",
            "CL.FLAG.POOL_REF_REM",
        ):
            assert forbidden not in xml_text

        root = ET.fromstring(xml_text)
        ns = {"odm": ODM_NS}
        # Non-Remove TransactionTypes are preserved
        subj_el = root.find(".//odm:SubjectData[@SubjectKey='SUBJ-ACTIVE']", ns)
        assert subj_el is not None
        assert subj_el.attrib.get("TransactionType") == "Upsert"
        se_el = subj_el.find("odm:StudyEventData[@StudyEventOID='SE.BASELINE']", ns)
        assert se_el is not None
        assert se_el.attrib.get("TransactionType") == "Update"
        form_el = se_el.find("odm:FormData[@FormOID='AE']", ns)
        assert form_el is not None
        assert form_el.attrib.get("TransactionType") == "Context"
        subj_ann = subj_el.find("odm:Annotation[@ID='ANN_SUBJ_LIVE']", ns)
        assert subj_ann is not None
        assert subj_ann.attrib.get("TransactionType") == "Insert"
        # Active pooled reference works; removed pooled and inline references are not dangling
        fatigue_el = form_el.find(".//odm:ItemData[@Value='Fatigue']", ns)
        assert fatigue_el is not None
        assert fatigue_el.attrib.get("AnnotationID") == "ANN_POOL_CLIN_LIVE"
        mod_el = form_el.find(".//odm:ItemData[@Value='Moderate']", ns)
        assert mod_el is not None
        assert "AnnotationID" not in mod_el.attrib
        assert mod_el.find("odm:Annotation[@ID='ANN_INLINE_LIVE']", ns) is not None
        mild_el = form_el.find(".//odm:ItemData[@Value='Mild']", ns)
        assert mild_el is not None
        assert "AnnotationID" not in mild_el.attrib
        ref_live = root.find(".//odm:ReferenceData//odm:ItemData[@ItemOID='IT.REF_LIVE']", ns)
        assert ref_live is not None
        assert "AnnotationID" not in ref_live.attrib
        assert (
            root.find(
                ".//odm:ReferenceData/odm:Annotations/odm:Annotation[@ID='ANN_POOL_REF_LIVE']", ns
            )
            is not None
        )

    # Transactional parity: all Remove nodes, TransactionType="Remove", and metadata defs remain
    tx_xml = to_odm_xml(archive, file_type="Transactional", mask_phi=False, validate_xsd=True)
    tx_stream_buf = io.StringIO()
    write_odm_xml_stream(
        stream_archive,
        tx_stream_buf,
        file_type="Transactional",
        subject_stream=iter(subjects),
        mask_phi=False,
        validate_xsd=True,
    )
    assert tx_stream_buf.getvalue() == tx_xml
    assert validate_odm_xml(tx_xml) == []
    for expected in (
        'TransactionType="Remove"',
        "SUBJ-REMOVED",
        "SE.REMOVED_SUBJ",
        "SE.REMOVED_VISIT",
        "Headache (VOIDED)",
        "Voided IG",
        "ANN_SUBJ_REM",
        "ANN_INLINE_REM",
        "ANN_INLINE_REM_SELF",
        "ANN_POOL_CLIN_REM",
        "ANN_POOL_REF_REM",
        'AnnotationID="ANN_POOL_CLIN_REM"',
        'AnnotationID="ANN_POOL_REF_REM"',
        'AnnotationID="ANN_INLINE_REM_SELF"',
        "IG.REF_REMOVED",
        "IT.REF_REMOVED",
        "IT.REF_ITEM_REM",
        "CL.FLAG.REMOVED_SUBJ",
        "CL.FLAG.SUBJ_REM",
        "CL.FLAG.POOL_CLIN_REM",
        "CL.FLAG.POOL_REF_REM",
    ):
        assert expected in tx_xml


def test_snapshot_odm_omits_empty_unscheduled_event_and_empty_annotations_wrappers() -> None:
    """Snapshot mode omits empty SE.UNSCHEDULED and empty <Annotations> wrappers."""
    import xml.etree.ElementTree as ET

    from imednet.datadict.emit import ODM_NS
    from imednet.datadict.exchange import (
        OdmAnnotation,
        OdmClinicalData,
        OdmFormData,
        OdmSubjectData,
    )

    dd = DataDictionary(
        metadata=Metadata(studyKey="SNAP_EMPTY"),
        forms=[
            DictForm(
                formKey="DM",
                formName="Demographics",
                variables=[DictVar(variableName="SEX", label="Sex", variableType="text")],
            ),
        ],
    )

    unscheduled_subj = OdmSubjectData(
        subjectKey="SUBJ-UNSCHED",
        forms=(
            OdmFormData(
                formOID="DM",
                transactionType="Remove",
                itemGroups=(
                    OdmItemGroupData(
                        itemGroupOID="IG.DM",
                        items=(OdmItemData(itemOID="SEX", value="M"),),
                    ),
                ),
            ),
        ),
    )

    archive = OdmArchive(
        fileOID="ODM_SNAP_EMPTY",
        fileType="Transactional",
        creationDateTime="2026-01-01T00:00:00Z",
        dataDictionary=dd,
        referenceData=(
            OdmReferenceData(
                studyOID="SNAP_EMPTY",
                metaDataVersionOID="MDV.001",
                annotations=(
                    OdmAnnotation(
                        seqNum=1,
                        id="ANN_REF_ONLY_REM",
                        transactionType="Remove",
                        comment="Only ref annotation is removed",
                    ),
                ),
            ),
        ),
        clinicalData=(
            OdmClinicalData(
                studyOID="SNAP_EMPTY",
                metaDataVersionOID="MDV.001",
                subjects=(unscheduled_subj,),
                annotations=(
                    OdmAnnotation(
                        seqNum=1,
                        id="ANN_CLIN_ONLY_REM",
                        transactionType="Remove",
                        comment="Only clinical annotation is removed",
                    ),
                ),
            ),
        ),
    )

    snap_xml = to_odm_xml(archive, file_type="Snapshot", mask_phi=False, validate_xsd=True)
    stream_archive = archive.model_copy(
        update={
            "clinical_data": (archive.clinical_data[0].model_copy(update={"subjects": ()}),),
        }
    )
    stream_buf = io.StringIO()
    write_odm_xml_stream(
        stream_archive,
        stream_buf,
        file_type="Snapshot",
        subject_stream=iter((unscheduled_subj,)),
        mask_phi=False,
        validate_xsd=True,
    )
    assert stream_buf.getvalue() == snap_xml
    assert validate_odm_xml(snap_xml) == []
    assert "SE.UNSCHEDULED" not in snap_xml
    root = ET.fromstring(snap_xml)
    ns = {"odm": ODM_NS}
    assert root.find(".//odm:StudyEventData", ns) is None
    assert root.find(".//odm:Annotations", ns) is None

    # All-removed subjects in buffered and streamed Snapshot mode emit empty ClinicalData cleanly
    all_removed_subj = OdmSubjectData(subjectKey="SUBJ-ONLY-REM", transactionType="Remove")
    all_removed_archive = archive.model_copy(
        update={
            "reference_data": (),
            "clinical_data": (
                OdmClinicalData(
                    studyOID="SNAP_EMPTY",
                    metaDataVersionOID="MDV.001",
                    subjects=(all_removed_subj,),
                    annotations=(
                        OdmAnnotation(seqNum=1, id="ANN_ONLY_REM", transactionType="Remove"),
                    ),
                ),
            ),
        }
    )
    empty_clin_xml = to_odm_xml(
        all_removed_archive, file_type="Snapshot", mask_phi=False, validate_xsd=True
    )
    empty_clin_stream = io.StringIO()
    write_odm_xml_stream(
        all_removed_archive.model_copy(
            update={
                "clinical_data": (
                    all_removed_archive.clinical_data[0].model_copy(update={"subjects": ()}),
                ),
            }
        ),
        empty_clin_stream,
        file_type="Snapshot",
        subject_stream=iter((all_removed_subj,)),
        mask_phi=False,
        validate_xsd=True,
    )
    assert empty_clin_stream.getvalue() == empty_clin_xml
    assert validate_odm_xml(empty_clin_xml) == []
    assert "SUBJ-ONLY-REM" not in empty_clin_xml
    assert "<Annotations" not in empty_clin_xml
    assert '<ClinicalData StudyOID="SNAP_EMPTY" MetaDataVersionOID="MDV.001" />' in empty_clin_xml

    # Transactional mode retains SE.UNSCHEDULED and <Annotations> wrappers
    tx_xml = to_odm_xml(archive, file_type="Transactional", mask_phi=False, validate_xsd=True)
    assert validate_odm_xml(tx_xml) == []
    tx_root = ET.fromstring(tx_xml)
    assert tx_root.find(".//odm:StudyEventData[@StudyEventOID='SE.UNSCHEDULED']", ns) is not None
    assert len(tx_root.findall(".//odm:Annotations", ns)) == 2


def test_typed_item_data_clinical_reference_validate_and_round_trip() -> None:
    """All 22 CDISC ODM 1.3.2 typed ItemData* elements validate, parse, and round-trip."""
    typed_specs: list[tuple[str, str, str, str]] = [
        ("ItemDataAny", "IT.ANY", "string", "any-val"),
        ("ItemDataBoolean", "IT.BOOL", "boolean", "true"),
        ("ItemDataInteger", "IT.INT", "integer", "42"),
        ("ItemDataFloat", "IT.FLT", "float", "72.5"),
        ("ItemDataDouble", "IT.DBL", "double", "3.14159"),
        ("ItemDataString", "IT.STR", "string", "Jane"),
        ("ItemDataDate", "IT.DATE", "date", "2026-03-15"),
        ("ItemDataTime", "IT.TIME", "time", "09:30:00"),
        ("ItemDataDatetime", "IT.DT", "datetime", "2026-03-15T09:30:00Z"),
        ("ItemDataPartialDate", "IT.PDATE", "partialDate", "2026-03"),
        ("ItemDataPartialTime", "IT.PTIME", "partialTime", "09:30"),
        ("ItemDataPartialDatetime", "IT.PDT", "partialDatetime", "2026-03-15T09"),
        ("ItemDataDurationDatetime", "IT.DUR", "durationDatetime", "P1DT2H"),
        ("ItemDataIntervalDatetime", "IT.INTV", "intervalDatetime", "2026-03-01/2026-03-15"),
        ("ItemDataIncompleteDatetime", "IT.IDT", "incompleteDatetime", "2026---15T09:30:00"),
        ("ItemDataIncompleteDate", "IT.IDATE", "incompleteDate", "2026---15"),
        ("ItemDataIncompleteTime", "IT.ITIME", "incompleteTime", "09:-:00"),
        ("ItemDataHexBinary", "IT.HBIN", "string", "4A616E65"),
        ("ItemDataBase64Binary", "IT.B64BIN", "string", "SmFuZQ=="),
        ("ItemDataHexFloat", "IT.HFLT", "float", "42910000"),
        ("ItemDataBase64Float", "IT.B64FLT", "float", "QpEAAA=="),
        ("ItemDataURI", "IT.URI", "URI", "https://example.org/crf/1"),
    ]
    assert len(typed_specs) == 22

    item_refs_xml = "\n".join(
        f'        <ItemRef ItemOID="{oid}" OrderNumber="{idx}" Mandatory="No"/>'
        for idx, (_, oid, _, _) in enumerate(typed_specs, 1)
    )
    item_defs_xml = "\n".join(
        f'      <ItemDef OID="{oid}" Name="{oid}" DataType="{dtype}"/>'
        for _, oid, dtype, _ in typed_specs
    )

    clinical_elements: list[str] = []
    for tag, oid, _, val in typed_specs:
        attrs = f'ItemOID="{oid}"'
        if tag == "ItemDataFloat":
            attrs += ' MeasurementUnitOID="MU.KG" AuditRecordID="AR.1"'
        elif tag == "ItemDataString":
            attrs += ' SignatureID="SIG.1" AnnotationID="ANN.1"'
        clinical_elements.append(f"            <{tag} {attrs}>{val}</{tag}>")

    # Also include null / empty-string edge cases in document order
    clinical_elements.extend(
        [
            '            <ItemDataString ItemOID="IT.STR" IsNull="Yes"/>',
            '            <ItemDataString ItemOID="IT.STR" IsNull="Yes">\n              </ItemDataString>',
            '            <ItemDataString ItemOID="IT.STR" IsNull="No"/>',
            '            <ItemDataString ItemOID="IT.STR" IsNull="No">explicit-non-null</ItemDataString>',
            '            <ItemDataInteger ItemOID="IT.INT"/>',
        ]
    )
    clinical_items_xml = "\n".join(clinical_elements)

    odm_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3"
     ODMVersion="1.3.2"
     FileType="Snapshot"
     FileOID="FILE.TYPED.001"
     CreationDateTime="2026-03-15T10:00:00Z">
  <Study OID="STUDY.TYPED">
    <GlobalVariables>
      <StudyName>Typed ODM Study</StudyName>
      <StudyDescription>Typed ItemData test study</StudyDescription>
      <ProtocolName>PROTO-TYPED</ProtocolName>
    </GlobalVariables>
    <BasicDefinitions>
      <MeasurementUnit OID="MU.KG" Name="Kilograms">
        <Symbol><TranslatedText xml:lang="en">kg</TranslatedText></Symbol>
      </MeasurementUnit>
    </BasicDefinitions>
    <MetaDataVersion OID="MDV.1" Name="v1">
      <Protocol>
        <StudyEventRef StudyEventOID="SE.1" OrderNumber="1" Mandatory="Yes"/>
      </Protocol>
      <StudyEventDef OID="SE.1" Name="Baseline" Repeating="No" Type="Scheduled">
        <FormRef FormOID="F.1" OrderNumber="1" Mandatory="Yes"/>
      </StudyEventDef>
      <FormDef OID="F.1" Name="Typed Form" Repeating="No">
        <ItemGroupRef ItemGroupOID="IG.CLIN" OrderNumber="1" Mandatory="Yes"/>
      </FormDef>
      <ItemGroupDef OID="IG.CLIN" Name="Clinical Typed Group" Repeating="No">
{item_refs_xml}
      </ItemGroupDef>
      <ItemGroupDef OID="IG.REF" Name="Reference Typed Group" Repeating="No" IsReferenceData="Yes">
        <ItemRef ItemOID="IT.STR" OrderNumber="1" Mandatory="Yes"/>
        <ItemRef ItemOID="IT.FLT" OrderNumber="2" Mandatory="No"/>
        <ItemRef ItemOID="IT.INT" OrderNumber="3" Mandatory="No"/>
      </ItemGroupDef>
{item_defs_xml}
    </MetaDataVersion>
  </Study>
  <AdminData StudyOID="STUDY.TYPED">
    <User OID="USR.1">
      <LoginName>jinvestigator</LoginName>
    </User>
    <Location OID="LOC.1" Name="Site 01" LocationType="Site">
      <MetaDataVersionRef StudyOID="STUDY.TYPED" MetaDataVersionOID="MDV.1" EffectiveDate="2026-01-01"/>
    </Location>
    <SignatureDef OID="SIGDEF.1" Methodology="Electronic">
      <Meaning>Approved</Meaning>
      <LegalReason>Electronic signature</LegalReason>
    </SignatureDef>
  </AdminData>
  <ReferenceData StudyOID="STUDY.TYPED" MetaDataVersionOID="MDV.1">
    <ItemGroupData ItemGroupOID="IG.REF" ItemGroupRepeatKey="1">
      <ItemDataString ItemOID="IT.STR">REF-LAB-1</ItemDataString>
      <ItemDataFloat ItemOID="IT.FLT" MeasurementUnitOID="MU.KG">55.0</ItemDataFloat>
      <ItemDataInteger ItemOID="IT.INT" IsNull="Yes"/>
    </ItemGroupData>
  </ReferenceData>
  <ClinicalData StudyOID="STUDY.TYPED" MetaDataVersionOID="MDV.1">
    <SubjectData SubjectKey="SUBJ-001">
      <StudyEventData StudyEventOID="SE.1">
        <FormData FormOID="F.1">
          <ItemGroupData ItemGroupOID="IG.CLIN">
{clinical_items_xml}
          </ItemGroupData>
        </FormData>
      </StudyEventData>
    </SubjectData>
    <AuditRecords>
      <AuditRecord ID="AR.1">
        <UserRef UserOID="USR.1"/>
        <LocationRef LocationOID="LOC.1"/>
        <DateTimeStamp>2026-03-15T10:00:00Z</DateTimeStamp>
      </AuditRecord>
    </AuditRecords>
    <Signatures>
      <Signature ID="SIG.1">
        <UserRef UserOID="USR.1"/>
        <LocationRef LocationOID="LOC.1"/>
        <SignatureRef SignatureOID="SIGDEF.1"/>
        <DateTimeStamp>2026-03-15T10:05:00Z</DateTimeStamp>
      </Signature>
    </Signatures>
    <Annotations>
      <Annotation SeqNum="1" ID="ANN.1">
        <Comment>Verified typed item</Comment>
      </Annotation>
    </Annotations>
  </ClinicalData>
</ODM>
"""

    assert validate_odm_xml(odm_xml) == []

    archive_non_strict = load_odm_archive(odm_xml, strict=False)
    assert archive_non_strict.validation_warnings == ()

    archive = load_odm_archive(odm_xml, strict=True)
    assert archive == archive_non_strict

    clin_items = archive.clinical_data[0].subjects[0].study_events[0].forms[0].item_groups[0].items
    assert len(clin_items) == 27
    for idx, (_, oid, _, expected_val) in enumerate(typed_specs):
        assert clin_items[idx].item_oid == oid
        assert clin_items[idx].value == expected_val
        assert clin_items[idx].is_null is False

    float_item = clin_items[3]
    assert float_item.measurement_unit_oid == "MU.KG"
    assert float_item.audit_record_id == "AR.1"

    str_item = clin_items[5]
    assert str_item.signature_id == "SIG.1"
    assert str_item.annotation_id == "ANN.1"

    # Edge-case items at indices 22..26
    assert clin_items[22].is_null is True
    assert clin_items[22].value is None
    assert clin_items[23].is_null is True
    assert clin_items[23].value is None
    assert clin_items[24].is_null is False
    assert clin_items[24].value == ""
    assert clin_items[25].is_null is False
    assert clin_items[25].value == "explicit-non-null"
    assert clin_items[26].is_null is True
    assert clin_items[26].value is None

    ref_items = archive.reference_data[0].item_groups[0].items
    assert len(ref_items) == 3
    assert ref_items[0].item_oid == "IT.STR"
    assert ref_items[0].value == "REF-LAB-1"
    assert ref_items[1].item_oid == "IT.FLT"
    assert ref_items[1].value == "55.0"
    assert ref_items[1].measurement_unit_oid == "MU.KG"
    assert ref_items[2].item_oid == "IT.INT"
    assert ref_items[2].is_null is True
    assert ref_items[2].value is None

    # Round-trip through to_odm_xml emits valid untyped <ItemData> and reloads identically
    re_emitted = to_odm_xml(archive, mask_phi=False, validate_xsd=True)
    assert validate_odm_xml(re_emitted) == []
    reloaded = load_odm_archive(re_emitted, strict=True)
    assert reloaded.clinical_data == archive.clinical_data
    assert reloaded.reference_data == archive.reference_data


def test_validate_odm_xml_rejects_unknown_typed_item_data_tag() -> None:
    """validate_odm_xml rejects unknown ItemData* tags outside the 22 ODM 1.3.2 typed elements."""
    bad_xml = """<?xml version="1.0" encoding="UTF-8"?>
<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3"
     ODMVersion="1.3.2"
     FileType="Snapshot"
     FileOID="FILE.BAD.TYPED"
     CreationDateTime="2026-03-15T10:00:00Z">
  <Study OID="S1">
    <GlobalVariables>
      <StudyName>S1</StudyName>
      <StudyDescription>D1</StudyDescription>
      <ProtocolName>P1</ProtocolName>
    </GlobalVariables>
    <MetaDataVersion OID="MDV.1" Name="v1">
      <StudyEventDef OID="SE.1" Name="V1" Repeating="No" Type="Scheduled">
        <FormRef FormOID="F.1" Mandatory="No"/>
      </StudyEventDef>
      <FormDef OID="F.1" Name="F1" Repeating="No">
        <ItemGroupRef ItemGroupOID="IG.1" Mandatory="No"/>
      </FormDef>
      <ItemGroupDef OID="IG.1" Name="IG1" Repeating="No">
        <ItemRef ItemOID="IT.1" Mandatory="No"/>
      </ItemGroupDef>
      <ItemDef OID="IT.1" Name="IT1" DataType="string"/>
    </MetaDataVersion>
  </Study>
  <ClinicalData StudyOID="S1" MetaDataVersionOID="MDV.1">
    <SubjectData SubjectKey="SUBJ-1">
      <StudyEventData StudyEventOID="SE.1">
        <FormData FormOID="F.1">
          <ItemGroupData ItemGroupOID="IG.1">
            <ItemDataBogus ItemOID="IT.1">oops</ItemDataBogus>
          </ItemGroupData>
        </FormData>
      </StudyEventData>
    </SubjectData>
  </ClinicalData>
</ODM>
"""
    errors = validate_odm_xml(bad_xml)
    assert errors
    assert any("ItemDataBogus" in err for err in errors)


def test_dataset_json_date_coercion_strict_truncation_flag() -> None:
    """_normalize_dataset_json_date and _try_coerce_dataset_json_cell respect allow_datetime_truncation."""
    from datetime import UTC, date, datetime

    from imednet.datadict.cdisc_builders import (
        _normalize_dataset_json_date,
        _try_coerce_dataset_json_cell,
    )

    dt_obj = datetime(2026, 1, 15, 14, 30, 0, tzinfo=UTC)
    iso_dt_str = "2026-01-15T14:30:00Z"
    iso_space_dt_str = "2026-01-15 14:30:00"
    mdy_dt_str = "01/15/2026 14:30:00"
    dmy_dt_str = "15-01-2026 14:30:00"

    # Default (allow_datetime_truncation=True) preserves existing single-batch truncation
    assert _normalize_dataset_json_date(dt_obj) == "2026-01-15"
    assert _normalize_dataset_json_date(iso_dt_str) == "2026-01-15"
    assert _normalize_dataset_json_date(iso_space_dt_str) == "2026-01-15"
    assert _normalize_dataset_json_date(mdy_dt_str) == "2026-01-15"
    assert _normalize_dataset_json_date(dmy_dt_str, date_order="DMY") == "2026-01-15"
    assert _try_coerce_dataset_json_cell(iso_dt_str, "date") == ("2026-01-15", True)

    # Strict mode (allow_datetime_truncation=False) rejects datetime values while keeping pure dates
    assert _normalize_dataset_json_date(dt_obj, allow_datetime_truncation=False) is None
    assert _normalize_dataset_json_date(iso_dt_str, allow_datetime_truncation=False) is None
    assert _normalize_dataset_json_date(iso_space_dt_str, allow_datetime_truncation=False) is None
    assert _normalize_dataset_json_date(mdy_dt_str, allow_datetime_truncation=False) is None
    assert (
        _normalize_dataset_json_date(dmy_dt_str, date_order="DMY", allow_datetime_truncation=False)
        is None
    )
    assert _try_coerce_dataset_json_cell(dt_obj, "date", allow_datetime_truncation=False) == (
        None,
        False,
    )
    assert _try_coerce_dataset_json_cell(iso_dt_str, "date", allow_datetime_truncation=False) == (
        None,
        False,
    )
    assert _try_coerce_dataset_json_cell(mdy_dt_str, "date", allow_datetime_truncation=False) == (
        None,
        False,
    )

    # Pure dates still succeed in strict mode
    assert _normalize_dataset_json_date(date(2026, 1, 15), allow_datetime_truncation=False) == (
        "2026-01-15"
    )
    assert _normalize_dataset_json_date("2026-01-15", allow_datetime_truncation=False) == (
        "2026-01-15"
    )
    assert _normalize_dataset_json_date("01/15/2026", allow_datetime_truncation=False) == (
        "2026-01-15"
    )
    assert (
        _normalize_dataset_json_date(
            "15-01-2026", date_order="DMY", allow_datetime_truncation=False
        )
        == "2026-01-15"
    )
    assert _try_coerce_dataset_json_cell("2026-01-15", "date", allow_datetime_truncation=False) == (
        "2026-01-15",
        True,
    )
    assert _try_coerce_dataset_json_cell(
        iso_dt_str, "datetime", allow_datetime_truncation=False
    ) == ("2026-01-15T14:30:00Z", True)
