"""Unit tests for shared CDISC identifier PHI resolution across ODM and Dataset-JSON exports."""

from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

from defusedxml import ElementTree as DefusedET

from imednet.datadict import (
    DataDictionary,
    ItemGroup,
    OdmAnnotation,
    OdmItemData,
    OdmItemGroupData,
    OdmReferenceData,
    build_datadict_from_sdk_metadata,
    build_dataset_json_bundle,
    build_odm_archive,
    load_dataset_json,
    to_odm_xml,
    validate_dataset_json,
    validate_odm_xml,
    write_odm_xml_stream,
)
from imednet.datadict.emit import ODM_NS, _collect_cdisc_identifier_phi_keys
from imednet.datadict.models import Form as DictForm
from imednet.datadict.models import Metadata
from imednet.datadict.models import Variable as DictVar
from imednet.integrations import SinkConfig, export_to_dataset_json, export_to_odm
from imednet.integrations.enrichment import EnrichmentPipeline
from imednet.models.forms import Form
from imednet.models.queries import Query, QueryComment, QueryStatus
from imednet.models.records import Record
from imednet.models.sites import Site
from imednet.models.studies import Study
from imednet.models.study_config import MappingRule, StudyConfiguration
from imednet.models.subjects import Subject
from imednet.utils.tabular import MASKED_SENTINEL


def _sample_identifier_datadict() -> DataDictionary:
    """Build a DataDictionary with an identifier-flagged custom variable and an exempt key."""
    return DataDictionary(
        metadata=Metadata(studyKey="PHI_STUDY"),
        forms=[
            DictForm(
                formId=101,
                formKey="DM",
                formName="Demographics",
                formType="Subject",
                variables=[
                    DictVar(
                        variableName="SUBJID",
                        variableType="Text",
                        label="Subject Identifier",
                        sequence=1,
                        extraAttributes={"identifier": "y", "itemOID": "IT.DM.SUBJID"},
                    ),
                    DictVar(
                        variableName="CHART_NUM",
                        variableType="Text",
                        label="Hospital Chart Number",
                        sequence=2,
                        extraAttributes={"identifier": "y", "itemOID": "IT.DM.CHART_NUM"},
                    ),
                    DictVar(
                        variableName="AGE",
                        variableType="Integer",
                        label="Age",
                        sequence=3,
                        extraAttributes={"identifier": "n"},
                    ),
                ],
            )
        ],
    )


def _sample_records() -> list[Record]:
    return [
        Record(
            study_key="PHI_STUDY",
            record_id=1001,
            record_oid="REC-1001",
            subject_key="SUBJ-001",
            form_id=101,
            form_key="DM",
            record_data={
                "SUBJID": "SUBJ-001",
                "CHART_NUM": "CHART-998877",
                "AGE": 42,
            },
        )
    ]


def _sample_queries() -> list[Query]:
    return [
        Query(
            study_key="PHI_STUDY",
            annotation_id=501,
            annotation_type="Sponsor",
            record_id=1001,
            subject_key="SUBJ-001",
            variable="CHART_NUM",
            description="Verify chart number CHART-998877",
            status=QueryStatus.OPEN,
            query_comments=[
                QueryComment(
                    sequence=1,
                    comment="Confirm source value CHART-998877",
                    closed=False,
                )
            ],
        ),
        Query(
            study_key="PHI_STUDY",
            annotation_id=502,
            annotation_type="Sponsor",
            record_id=1001,
            subject_key="SUBJ-001",
            variable="AGE",
            description="Confirm subject age",
            status=QueryStatus.OPEN,
            query_comments=[
                QueryComment(
                    sequence=1,
                    comment="Please verify age entry",
                    closed=False,
                )
            ],
        ),
    ]


def test_collect_cdisc_identifier_phi_keys_covers_all_sources_and_truthy_values() -> None:
    dd = DataDictionary(
        metadata=Metadata(studyKey="PHI_STUDY"),
        forms=[
            DictForm(
                formKey="DM",
                formName="Demographics",
                variables=[
                    DictVar(
                        variableName="MRN_BOOL",
                        variableType="Text",
                        extraAttributes={"identifier": True, "itemOID": "IT.DM.MRN_BOOL"},
                    ),
                    DictVar(
                        variableName="MRN_Y",
                        variableType="Text",
                        extraAttributes={"identifier": "Y"},
                    ),
                    DictVar(
                        variableName="NON_PHI",
                        variableType="Text",
                        extraAttributes={"identifier": "n", "itemOID": "IT.DM.NON_PHI"},
                    ),
                    DictVar(
                        variableName="NON_PHI_BOOL",
                        variableType="Text",
                        extraAttributes={"identifier": False},
                    ),
                ],
                itemGroups=[
                    ItemGroup(
                        oid="IG.DM.SUB",
                        name="Subgroup",
                        variables=[
                            DictVar(
                                variableName="IG_IDENT",
                                variableType="Text",
                                extraAttributes={
                                    "identifier": "yes",
                                    "itemOID": "IT.DM.IG_IDENT",
                                },
                            )
                        ],
                    )
                ],
            )
        ],
        referenceItemGroups=[
            ItemGroup(
                oid="IG.REF",
                name="Reference",
                variables=[
                    DictVar(
                        variableName="REF_IDENT",
                        variableType="Text",
                        extraAttributes={
                            "identifier": "true",
                            "itemOID": "IT.REF.REF_IDENT",
                        },
                    )
                ],
            )
        ],
    )
    raw_vars: list[Any] = [
        {"variableName": "RAW_ONE", "identifier": "1", "itemOID": "IT.RAW.ONE"},
        {
            "variable_name": "RAW_EXTRA",
            "extraAttributes": {"identifier": "y", "itemOID": "IT.RAW.EXTRA"},
        },
        {"variableName": "RAW_ZERO", "identifier": "0", "itemOID": "IT.RAW.ZERO"},
        SimpleNamespace(
            variable_id=9,
            variable_name="SDK_IDENT",
            variable_oid="IT.SDK.IDENT",
            form_id=101,
            form_key="DM",
            identifier="yes",
        ),
    ]

    keys = _collect_cdisc_identifier_phi_keys(data_dictionary=dd, variables=raw_vars)

    assert {
        "MRN_BOOL",
        "IT.DM.MRN_BOOL",
        "MRN_Y",
        "IG_IDENT",
        "IT.DM.IG_IDENT",
        "REF_IDENT",
        "IT.REF.REF_IDENT",
        "RAW_ONE",
        "IT.RAW.ONE",
        "RAW_EXTRA",
        "IT.RAW.EXTRA",
        "SDK_IDENT",
        "IT.SDK.IDENT",
    }.issubset(keys)
    assert "NON_PHI" not in keys
    assert "IT.DM.NON_PHI" not in keys
    assert "NON_PHI_BOOL" not in keys
    assert "RAW_ZERO" not in keys
    assert "IT.RAW.ZERO" not in keys


def test_build_datadict_from_sdk_metadata_preserves_truthy_identifier_flags() -> None:
    dd = build_datadict_from_sdk_metadata(
        "PHI_STUDY",
        forms=[Form(form_id=101, form_key="DM", form_name="Demographics", form_type="Subject")],
        variables=[
            {"variableName": "CHART_NUM", "formKey": "DM", "identifier": "y"},
            {
                "variable_name": "BADGE_ID",
                "form_key": "DM",
                "extraAttributes": {"identifier": True},
            },
            {"variableName": "AGE", "formKey": "DM", "identifier": "n"},
        ],
    )
    vars_by_name = {v.variableName: v for v in dd.forms[0].variables}
    assert vars_by_name["CHART_NUM"].extraAttributes["identifier"] == "y"
    assert vars_by_name["BADGE_ID"].extraAttributes["identifier"] is True
    assert "identifier" not in vars_by_name["AGE"].extraAttributes


def test_build_dataset_json_bundle_masks_identifier_in_cdash_and_sdtm() -> None:
    dd = _sample_identifier_datadict()
    records = _sample_records()

    # CDASH with mask_phi=True masks CHART_NUM while preserving exempt SUBJID
    cdash_bundle = build_dataset_json_bundle(
        "PHI_STUDY",
        records=records,
        data_dictionary=dd,
        as_sdtm=False,
        mask_phi=True,
    )
    cdash_env = next(iter(cdash_bundle.datasets.values()))
    cdash_cols = [c.name for c in cdash_env.columns]
    cdash_row = dict(zip(cdash_cols, cdash_env.rows[0], strict=True))
    assert cdash_row["CHART_NUM"] == MASKED_SENTINEL
    assert cdash_row["SUBJID"] == "SUBJ-001"
    assert cdash_row["AGE"] == 42
    assert validate_dataset_json(cdash_env) == []

    # SDTM with mask_phi=True masks CHART_NUM while preserving exempt USUBJID / STUDYID
    sdtm_bundle = build_dataset_json_bundle(
        "PHI_STUDY",
        records=records,
        data_dictionary=dd,
        as_sdtm=True,
        sdtm_domain="DM",
        mask_phi=True,
    )
    sdtm_env = next(iter(sdtm_bundle.datasets.values()))
    sdtm_cols = [c.name for c in sdtm_env.columns]
    sdtm_row = dict(zip(sdtm_cols, sdtm_env.rows[0], strict=True))
    assert sdtm_row["CHART_NUM"] == MASKED_SENTINEL
    assert sdtm_row["STUDYID"] == "PHI_STUDY"
    assert sdtm_row["USUBJID"] == "SUBJ-001"
    assert validate_dataset_json(sdtm_env) == []

    # mask_phi=False preserves plaintext values
    unmasked_cdash = build_dataset_json_bundle(
        "PHI_STUDY",
        records=records,
        data_dictionary=dd,
        as_sdtm=False,
        mask_phi=False,
    )
    unmasked_env = next(iter(unmasked_cdash.datasets.values()))
    unmasked_row = dict(
        zip([c.name for c in unmasked_env.columns], unmasked_env.rows[0], strict=True)
    )
    assert unmasked_row["CHART_NUM"] == "CHART-998877"


def test_build_odm_archive_masks_identifier_items_enrichment_and_annotations() -> None:
    dd = _sample_identifier_datadict()
    records = _sample_records()
    queries = _sample_queries()
    pipeline = EnrichmentPipeline(
        StudyConfiguration(
            study_key="PHI_STUDY",
            mappings=[
                MappingRule(
                    domain="DM",
                    source_form_key="DM",
                    source_variable_name="CHART_NUM",
                    target_field="ALIAS_CHART",
                )
            ],
        )
    )

    masked_archive = build_odm_archive(
        "PHI_STUDY",
        data_dictionary=dd,
        records=records,
        queries=queries,
        enrichment_pipeline=pipeline,
        mask_phi=True,
    )
    ig_items = {
        item.item_oid: item
        for item in masked_archive.clinical_data[0]
        .subjects[0]
        .study_events[0]
        .forms[0]
        .item_groups[0]
        .items
    }
    assert ig_items["IT.DM.SUBJID"].value == "SUBJ-001"
    assert ig_items["ALIAS_CHART"].value == MASKED_SENTINEL
    assert ig_items["IT.DM.CHART_NUM"].annotations[0].comment == MASKED_SENTINEL
    assert ig_items["AGE"].annotations[0].comment == "Confirm subject age - Please verify age entry"

    pooled_comments = [ann.comment for ann in masked_archive.clinical_data[0].annotations]
    assert MASKED_SENTINEL in pooled_comments
    assert all("CHART-998877" not in (c or "") for c in pooled_comments)

    # mask_phi=False preserves plaintext values and comments
    unmasked_archive = build_odm_archive(
        "PHI_STUDY",
        data_dictionary=dd,
        records=records,
        queries=queries,
        mask_phi=False,
    )
    unmasked_items = {
        item.item_oid: item
        for item in unmasked_archive.clinical_data[0]
        .subjects[0]
        .study_events[0]
        .forms[0]
        .item_groups[0]
        .items
    }
    assert unmasked_items["IT.DM.CHART_NUM"].value == "CHART-998877"
    assert "CHART-998877" in (unmasked_items["IT.DM.CHART_NUM"].annotations[0].comment or "")


def test_odm_xml_emitter_masks_unmasked_archive_values_and_inline_and_pooled_annotations() -> None:
    dd = _sample_identifier_datadict()
    records = _sample_records()
    queries = _sample_queries()
    ref_ann = OdmAnnotation(
        id="ANN.REF.1",
        seqNum=99,
        comment="Reference chart CHART-998877",
        sponsorOrSite="Sponsor",
    )
    ref_data = [
        OdmReferenceData(
            studyOID="PHI_STUDY",
            metaDataVersionOID="MDV.001",
            itemGroups=[
                OdmItemGroupData(
                    itemGroupOID="IG.REF",
                    items=[
                        OdmItemData(
                            itemOID="IT.DM.CHART_NUM",
                            value="CHART-998877",
                            annotationID="ANN.REF.1",
                        )
                    ],
                )
            ],
            annotations=[ref_ann],
        )
    ]

    unmasked_archive = build_odm_archive(
        "PHI_STUDY",
        data_dictionary=dd,
        records=records,
        queries=queries,
        reference_data=ref_data,
        mask_phi=False,
    )

    # Standard to_odm_xml with mask_phi=True must mask all plaintext values & comments and pass XSD
    masked_xml = to_odm_xml(unmasked_archive, mask_phi=True, validate_xsd=True)
    assert "CHART-998877" not in masked_xml
    assert validate_odm_xml(masked_xml) == []

    root = DefusedET.fromstring(masked_xml)
    ns = {"odm": ODM_NS}
    chart_items = root.findall(".//odm:ItemData[@ItemOID='IT.DM.CHART_NUM']", ns)
    assert len(chart_items) == 2
    assert all(el.attrib.get("Value") == MASKED_SENTINEL for el in chart_items)
    inline_comments = [
        c.text for el in chart_items for c in el.findall("odm:Annotation/odm:Comment", ns)
    ]
    assert inline_comments == [MASKED_SENTINEL]

    # Pooled ClinicalData and ReferenceData annotations linked to CHART_NUM are masked
    pooled_clin_anns = root.findall(".//odm:ClinicalData/odm:Annotations/odm:Annotation", ns)
    assert any(
        (
            ann.find("odm:Comment", ns) is not None
            and ann.find("odm:Comment", ns).text == MASKED_SENTINEL
        )
        for ann in pooled_clin_anns
    )
    pooled_ref_anns = root.findall(".//odm:ReferenceData/odm:Annotations/odm:Annotation", ns)
    assert len(pooled_ref_anns) == 1
    ref_comment_el = pooled_ref_anns[0].find("odm:Comment", ns)
    assert ref_comment_el is not None
    assert ref_comment_el.text == MASKED_SENTINEL

    # Non-sensitive AGE annotation comment remains unmasked
    age_items = root.findall(".//odm:ItemData[@ItemOID='AGE']", ns)
    assert len(age_items) == 1
    age_comment = age_items[0].find("odm:Annotation/odm:Comment", ns)
    assert age_comment is not None
    assert age_comment.text == "Confirm subject age - Please verify age entry"

    # Streaming subject_stream mode also masks pooled annotations linked to sensitive items
    stream_buf = io.StringIO()
    write_odm_xml_stream(
        unmasked_archive,
        stream_buf,
        subject_stream=iter(unmasked_archive.clinical_data[0].subjects),
        mask_phi=True,
        validate_xsd=True,
    )
    streamed_xml = stream_buf.getvalue()
    assert "CHART-998877" not in streamed_xml
    assert validate_odm_xml(streamed_xml) == []

    # mask_phi=False preserves plaintext values and comments
    unmasked_xml = to_odm_xml(unmasked_archive, mask_phi=False, validate_xsd=True)
    assert "CHART-998877" in unmasked_xml


def test_export_to_odm_and_export_to_dataset_json_mask_identifier_variables(
    tmp_path: Path,
) -> None:
    sdk = MagicMock()
    sdk.studies.list.return_value = [Study(study_key="PHI_STUDY", study_name="PHI Study")]
    sdk.sites.list.return_value = [
        Site(site_id=1, site_name="Site 01", site_enrollment_status="Active")
    ]
    sdk.users.list.return_value = []
    sdk.forms.list.return_value = [
        Form(form_id=101, form_key="DM", form_name="Demographics", form_type="Subject")
    ]
    sdk.intervals.list.return_value = []
    sdk.variables.list.return_value = [
        {
            "variable_id": 1,
            "variable_name": "SUBJID",
            "label": "Subject ID",
            "variable_type": "text",
            "form_id": 101,
            "form_key": "DM",
            "sequence": 1,
        },
        {
            "variable_id": 2,
            "variable_name": "CHART_NUM",
            "label": "Hospital Chart Number",
            "variable_type": "text",
            "form_id": 101,
            "form_key": "DM",
            "sequence": 2,
            "identifier": "y",
        },
    ]
    sdk.subjects.list.return_value = [Subject(subject_key="SUBJ-001", site_id=1)]
    sdk.visits.list.return_value = []
    sdk.records.list.return_value = _sample_records()
    sdk.record_revisions.list.return_value = []
    sdk.queries.list.return_value = _sample_queries()

    odm_path = tmp_path / "study.odm.xml"
    export_to_odm(
        sdk, "PHI_STUDY", odm_path, config=SinkConfig(study_key="PHI_STUDY", mask_phi=True)
    )
    odm_text = odm_path.read_text(encoding="utf-8")
    assert "CHART-998877" not in odm_text
    assert MASKED_SENTINEL in odm_text
    assert validate_odm_xml(odm_path) == []

    dj_cdash_path = tmp_path / "dm_cdash.dataset.json"
    export_to_dataset_json(
        sdk,
        "PHI_STUDY",
        dj_cdash_path,
        config=SinkConfig(study_key="PHI_STUDY", mask_phi=True),
        as_sdtm=False,
    )
    cdash_env = load_dataset_json(dj_cdash_path)
    cdash_row = dict(zip([c.name for c in cdash_env.columns], cdash_env.rows[0], strict=True))
    assert cdash_row["CHART_NUM"] == MASKED_SENTINEL
    assert cdash_row["SUBJID"] == "SUBJ-001"

    dj_sdtm_path = tmp_path / "dm_sdtm.dataset.json"
    export_to_dataset_json(
        sdk,
        "PHI_STUDY",
        dj_sdtm_path,
        config=SinkConfig(study_key="PHI_STUDY", mask_phi=True, sdtm_domain="DM"),
        as_sdtm=True,
    )
    sdtm_env = load_dataset_json(dj_sdtm_path)
    sdtm_row = dict(zip([c.name for c in sdtm_env.columns], sdtm_env.rows[0], strict=True))
    assert sdtm_row["CHART_NUM"] == MASKED_SENTINEL
    assert sdtm_row["USUBJID"] == "SUBJ-001"


def test_odm_multi_mdv_phi_masking_with_colliding_pool_annotation_ids() -> None:
    """Colliding ANN.1 pool IDs across ClinicalData containers mask only PHI-linked annotations."""
    from imednet.datadict import (
        OdmArchive,
        OdmClinicalData,
        OdmFormData,
        OdmMetaDataVersion,
        OdmStudyEventData,
        OdmSubjectData,
    )

    dd = _sample_identifier_datadict()
    clin1 = OdmClinicalData(
        studyOID="PHI_STUDY",
        metaDataVersionOID="MDV.001",
        subjects=[
            OdmSubjectData(
                subjectKey="SUBJ-001",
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
                                                itemOID="IT.DM.CHART_NUM",
                                                value="CHART-111222",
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
        annotations=[
            OdmAnnotation(
                id="ANN.1",
                seqNum=1,
                comment="Confirm chart CHART-111222 at site",
                sponsorOrSite="Sponsor",
            )
        ],
    )
    clin2 = OdmClinicalData(
        studyOID="PHI_STUDY",
        metaDataVersionOID="MDV.002",
        subjects=[
            OdmSubjectData(
                subjectKey="SUBJ-002",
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
                                                itemOID="AGE",
                                                value="42",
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
        annotations=[
            OdmAnnotation(
                id="ANN.1",
                seqNum=1,
                comment="Routine age verification passed",
                sponsorOrSite="Site",
            )
        ],
    )
    archive = OdmArchive(
        dataDictionary=dd,
        metadata_versions=[
            OdmMetaDataVersion(oid="MDV.001", name="Version 1", dataDictionary=dd),
            OdmMetaDataVersion(oid="MDV.002", name="Version 2", dataDictionary=dd),
        ],
        clinicalData=[clin1, clin2],
    )

    def _assert_masked_multi_mdv(xml_text: str) -> None:
        assert "CHART-111222" not in xml_text
        assert validate_odm_xml(xml_text) == []
        root = DefusedET.fromstring(xml_text)
        ns = {"odm": ODM_NS}
        clins = root.findall("odm:ClinicalData", ns)
        assert len(clins) == 2

        mdv1_item = clins[0].find(".//odm:ItemData[@ItemOID='IT.DM.CHART_NUM']", ns)
        assert mdv1_item is not None
        assert mdv1_item.attrib.get("Value") == MASKED_SENTINEL
        assert mdv1_item.attrib.get("AnnotationID") == "ANN.1"
        mdv1_ann = clins[0].find("odm:Annotations/odm:Annotation", ns)
        assert mdv1_ann is not None and mdv1_ann.attrib.get("ID") == "ANN.1"
        mdv1_comment = mdv1_ann.find("odm:Comment", ns)
        assert mdv1_comment is not None and mdv1_comment.text == MASKED_SENTINEL

        mdv2_item = clins[1].find(".//odm:ItemData[@ItemOID='AGE']", ns)
        assert mdv2_item is not None
        assert mdv2_item.attrib.get("Value") == "42"
        assert mdv2_item.attrib.get("AnnotationID") == "ANN.1_2"
        mdv2_ann = clins[1].find("odm:Annotations/odm:Annotation", ns)
        assert mdv2_ann is not None and mdv2_ann.attrib.get("ID") == "ANN.1_2"
        mdv2_comment = mdv2_ann.find("odm:Comment", ns)
        assert mdv2_comment is not None and mdv2_comment.text == "Routine age verification passed"

    _assert_masked_multi_mdv(to_odm_xml(archive, mask_phi=True, validate_xsd=True))

    stream_buf = io.StringIO()
    write_odm_xml_stream(
        archive,
        stream_buf,
        subject_stream=iter(archive.clinical_data[0].subjects),
        mask_phi=True,
        validate_xsd=True,
    )
    _assert_masked_multi_mdv(stream_buf.getvalue())


def test_odm_reference_and_clinical_phi_masking_colliding_and_cross_container_ann_ids() -> None:
    """ReferenceData and ClinicalData mask exact colliding and cross-container sensitive annotations."""
    from imednet.datadict import (
        OdmArchive,
        OdmClinicalData,
        OdmFormData,
        OdmMetaDataVersion,
        OdmStudyEventData,
        OdmSubjectData,
    )

    dd = _sample_identifier_datadict()
    ref = OdmReferenceData(
        studyOID="PHI_STUDY",
        metaDataVersionOID="MDV.001",
        itemGroups=[
            OdmItemGroupData(
                itemGroupOID="IG.REF",
                items=[
                    OdmItemData(
                        itemOID="IT.DM.CHART_NUM",
                        value="CHART-REF-999",
                        annotationID="ANN.1",
                    ),
                    OdmItemData(
                        itemOID="IT.DM.CHART_NUM",
                        value="CHART-CROSS-777",
                        annotationID="ANN.CROSS",
                    ),
                ],
            )
        ],
        annotations=[
            OdmAnnotation(
                id="ANN.1",
                seqNum=1,
                comment="Reference chart CHART-REF-999",
                sponsorOrSite="Sponsor",
            )
        ],
    )
    clin1 = OdmClinicalData(
        studyOID="PHI_STUDY",
        metaDataVersionOID="MDV.001",
        subjects=[
            OdmSubjectData(
                subjectKey="SUBJ-001",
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
                                                itemOID="AGE",
                                                value="55",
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
        annotations=[
            OdmAnnotation(
                id="ANN.1",
                seqNum=1,
                comment="Benign clinical age comment",
                sponsorOrSite="Site",
            )
        ],
    )
    clin2 = OdmClinicalData(
        studyOID="PHI_STUDY",
        metaDataVersionOID="MDV.002",
        annotations=[
            OdmAnnotation(
                id="ANN.CROSS",
                seqNum=1,
                comment="Cross-container sensitive CHART-CROSS-777",
                sponsorOrSite="Sponsor",
            )
        ],
    )
    archive = OdmArchive(
        dataDictionary=dd,
        metadata_versions=[
            OdmMetaDataVersion(oid="MDV.001", name="Version 1", dataDictionary=dd),
            OdmMetaDataVersion(oid="MDV.002", name="Version 2", dataDictionary=dd),
        ],
        referenceData=[ref],
        clinicalData=[clin1, clin2],
    )

    xml_text = to_odm_xml(archive, mask_phi=True, validate_xsd=True)
    assert "CHART-REF-999" not in xml_text
    assert "CHART-CROSS-777" not in xml_text
    assert validate_odm_xml(xml_text) == []

    root = DefusedET.fromstring(xml_text)
    ns = {"odm": ODM_NS}

    ref_ann = root.find("odm:ReferenceData/odm:Annotations/odm:Annotation", ns)
    assert ref_ann is not None and ref_ann.attrib.get("ID") == "ANN.1"
    ref_comment = ref_ann.find("odm:Comment", ns)
    assert ref_comment is not None and ref_comment.text == MASKED_SENTINEL

    clins = root.findall("odm:ClinicalData", ns)
    assert len(clins) == 2
    c1_ann = clins[0].find("odm:Annotations/odm:Annotation", ns)
    assert c1_ann is not None and c1_ann.attrib.get("ID") == "ANN.1_2"
    c1_comment = c1_ann.find("odm:Comment", ns)
    assert c1_comment is not None and c1_comment.text == "Benign clinical age comment"

    c2_ann = clins[1].find("odm:Annotations/odm:Annotation", ns)
    assert c2_ann is not None and c2_ann.attrib.get("ID") == "ANN.CROSS"
    c2_comment = c2_ann.find("odm:Comment", ns)
    assert c2_comment is not None and c2_comment.text == MASKED_SENTINEL
