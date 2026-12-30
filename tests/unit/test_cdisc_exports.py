"""Core unit and integration tests for CDISC ODM 1.3.2 and Dataset-JSON v1.1 exports and CLI."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, NonCallableMock, patch

import pytest

from imednet.cli import app
from imednet.datadict import (
    DatasetJsonColumn,
    DatasetJsonEnvelope,
    DatasetJsonItem,
    OdmItemData,
    OdmItemGroupData,
    OdmReferenceData,
    build_dataset_json_envelope,
    load_dataset_json,
    load_odm_archive,
    to_dataset_json_file,
    to_odm_file,
    validate_dataset_json,
    validate_odm_xml,
)
from imednet.integrations import SinkConfig, export, export_to_dataset_json, export_to_odm
from imednet.integrations.cdisc_export import _safe_fetch_sdk_items
from imednet.integrations.sink_base import extract_record_timestamp, normalize_watermark_datetime
from imednet.models.forms import Form
from imednet.models.intervals import FormSummary, Interval
from imednet.models.queries import Query, QueryComment, QueryStatus
from imednet.models.record_revisions import RecordRevision
from imednet.models.records import Record
from imednet.models.sites import Site
from imednet.models.studies import Study
from imednet.models.subjects import Subject
from imednet.models.users import Role, User
from imednet.models.variables import Variable
from imednet.models.visits import Visit


def _build_stateful_cdisc_sdk(
    upstream_records: dict[int, Record],
    *,
    study_key: str = "CDISC_STUDY",
) -> MagicMock:
    """Create a stateful read-only mock SDK supporting incremental watermarks and voided records."""
    study = Study(
        study_key=study_key,
        study_name="Unified CDISC Study",
        study_description="ODM and Dataset-JSON validation study",
    )
    sites = [Site(site_id=1, site_name="Site Alpha", site_enrollment_status="Active")]
    users = [
        User(
            user_id="u-1",
            login="cra_user",
            first_name="Clinical",
            last_name="Monitor",
            email="cra@sponsor.example",
            roles=[Role(role_id="CRA", name="Clinical Research Associate", sites=[1])],
        )
    ]
    forms = [
        Form(form_id=101, form_key="DM", form_name="Demographics", form_type="Subject"),
        Form(form_id=102, form_key="VS", form_name="Vital Signs", form_type="Visit"),
    ]
    intervals = [
        Interval(
            interval_id=201,
            interval_name="Visit 1",
            interval_sequence=1,
            forms=[FormSummary(form_id=102, form_key="VS", form_name="Vital Signs")],
        )
    ]
    variables = [
        Variable(
            variable_id=1,
            variable_name="SUBJID",
            label="Subject ID",
            variable_type="text",
            form_id=101,
            form_key="DM",
            sequence=1,
        ),
        Variable(
            variable_id=2,
            variable_name="patientName",
            label="Patient Name",
            variable_type="text",
            form_id=101,
            form_key="DM",
            sequence=2,
        ),
        Variable(
            variable_id=3,
            variable_name="SEX",
            label="Sex",
            variable_type="text",
            form_id=101,
            form_key="DM",
            sequence=3,
        ),
        Variable(
            variable_id=4,
            variable_name="SYSBP",
            label="Systolic BP",
            variable_type="int",
            form_id=102,
            form_key="VS",
            sequence=1,
        ),
    ]
    subjects = [
        Subject(
            subject_id=500,
            subject_key="SUBJ-100",
            site_id=1,
            site_name="Site Alpha",
            subject_status="Active",
        )
    ]
    visits = [
        Visit(
            visit_id=600,
            interval_id=201,
            interval_name="Visit 1",
            subject_id=500,
            subject_key="SUBJ-100",
        )
    ]
    revisions = [
        RecordRevision(
            record_revision_id=901,
            record_id=2,
            record_revision=1,
            data_revision=1,
            subject_key="SUBJ-100",
            site_id=1,
            user="cra_user",
            reason_for_change="Initial vitals entry verified by cra@sponsor.example",
            date_created="2026-02-01T10:05:00Z",
        )
    ]
    queries = [
        Query(
            annotation_id=950,
            annotation_type="AutoCheck",
            record_id=2,
            subject_key="SUBJ-100",
            variable="SYSBP",
            description="Verify systolic BP units",
            status=QueryStatus.ANSWERED,
            query_comments=[
                QueryComment(
                    sequence=1,
                    user="cra_user",
                    comment="Confirmed mmHg with nurse@site.example",
                    closed=False,
                    date="2026-02-01T11:00:00Z",
                )
            ],
        )
    ]

    def _iter_records(*_args: Any, **kw: Any) -> Any:
        flt = str(kw.get("filter", "") or "")
        items = list(upstream_records.values())
        if kw.get("deleted") is False:
            items = [r for r in items if not r.deleted]
        elif kw.get("deleted") is True:
            items = [r for r in items if r.deleted]

        if kw.get("dateModified") is not None:
            dm = kw["dateModified"]
            if isinstance(dm, tuple) and len(dm) == 2:
                op_str, raw_ts = dm
                wm_dt = normalize_watermark_datetime(raw_ts)
                if wm_dt is not None:
                    if op_str == ">=":
                        items = [
                            r
                            for r in items
                            if (ts := extract_record_timestamp(r)) is not None and ts >= wm_dt
                        ]
                    elif op_str == ">":
                        items = [
                            r
                            for r in items
                            if (ts := extract_record_timestamp(r)) is not None and ts > wm_dt
                        ]
        for clause in (c.strip() for c in flt.split(";") if c.strip()):
            if clause == "deleted==false":
                items = [r for r in items if not r.deleted]
            elif clause == "deleted==true":
                items = [r for r in items if r.deleted]
            elif clause.startswith("dateModified>="):
                wm_dt = normalize_watermark_datetime(clause.split(">=", 1)[1])
                if wm_dt is not None:
                    items = [
                        r
                        for r in items
                        if (ts := extract_record_timestamp(r)) is not None and ts >= wm_dt
                    ]
        return iter([r.model_copy(deep=True) for r in items])

    sdk = MagicMock()
    sdk.studies.get.return_value = study
    sdk.studies.list.return_value = [study]
    sdk.get_studies.return_value = [study]
    sdk.forms.list.return_value = forms
    sdk.get_forms.return_value = forms
    sdk.intervals.list.return_value = intervals
    sdk.get_intervals.return_value = intervals
    sdk.variables.list.return_value = variables
    sdk.get_variables.return_value = variables
    sdk.sites.list.return_value = sites
    sdk.get_sites.return_value = sites
    sdk.users.list.return_value = users
    sdk.get_users.return_value = users
    sdk.subjects.list.return_value = subjects
    sdk.get_subjects.return_value = subjects
    sdk.visits.list.return_value = visits
    sdk.get_visits.return_value = visits
    sdk.record_revisions.list.return_value = revisions
    sdk.get_record_revisions.return_value = revisions
    sdk.queries.list.return_value = queries
    sdk.get_queries.return_value = queries
    sdk.records.iter.side_effect = _iter_records
    sdk.records.list.side_effect = lambda *a, **k: list(_iter_records(*a, **k))
    sdk.get_records.side_effect = lambda *a, **k: list(_iter_records(*a, **k))
    return sdk


def test_export_registry_odm_and_dataset_json_deterministic_incremental_and_phi_masked(
    tmp_path: Path,
) -> None:
    """ExportRegistry resolves odm and dataset_json with deterministic outputs, PHI masking, and incremental --since checkpoints."""
    records: dict[int, Record] = {
        1: Record(
            record_id=1,
            study_key="CDISC_STUDY",
            subject_id=500,
            subject_key="SUBJ-100",
            site_id=1,
            form_id=101,
            form_key="DM",
            date_modified="2026-02-01T10:00:00Z",
            record_data={"SUBJID": "100", "patientName": "John Secret", "SEX": "M"},
        ),
        2: Record(
            record_id=2,
            study_key="CDISC_STUDY",
            subject_id=500,
            subject_key="SUBJ-100",
            site_id=1,
            form_id=102,
            form_key="VS",
            visit_id=600,
            interval_id=201,
            interval_name="Visit 1",
            date_modified="2026-02-01T10:05:00Z",
            record_data={"SYSBP": 118},
        ),
    }
    sdk = _build_stateful_cdisc_sdk(records)

    odm_file = tmp_path / "export_1.xml"
    odm_file_repeat = tmp_path / "export_2.xml"
    ledger_path = tmp_path / "odm_ledger.json"
    manifest_path = tmp_path / "manifest.jsonl"

    ref_data = [
        OdmReferenceData(
            study_oid="CDISC_STUDY",
            metadata_version_oid="MDV.001",
            item_group_data=[
                OdmItemGroupData(
                    item_group_oid="IG.REF",
                    item_group_repeat_key="1",
                    items=[OdmItemData(item_oid="IT.REF_VAL", value="100")],
                )
            ],
        )
    ]

    # Initial incremental export via ExportRegistry
    export(
        "odm",
        sdk,
        "CDISC_STUDY",
        path=str(odm_file),
        incremental=True,
        ledger_path=ledger_path,
        stream_name="odm_stream",
        file_oid="OID.DET.01",
        creation_datetime="2026-02-02T00:00:00Z",
        reference_data=ref_data,
        manifest_path=str(manifest_path),
    )
    export_to_odm(
        sdk,
        "CDISC_STUDY",
        str(odm_file_repeat),
        file_oid="OID.DET.01",
        creation_datetime="2026-02-02T00:00:00Z",
        reference_data=ref_data,
    )

    xml_text = odm_file.read_text(encoding="utf-8")
    assert xml_text == odm_file_repeat.read_text(encoding="utf-8")
    assert validate_odm_xml(xml_text) == []
    assert manifest_path.is_file()
    assert "John Secret" not in xml_text
    assert "cra@sponsor.example" not in xml_text
    assert "nurse@site.example" not in xml_text
    assert "***MASKED***" in xml_text

    # Repeat incremental run when no records changed preserves existing archive deterministically
    export(
        "odm",
        sdk,
        "CDISC_STUDY",
        path=str(odm_file),
        incremental=True,
        ledger_path=ledger_path,
        stream_name="odm_stream",
        file_oid="OID.DET.01",
        creation_datetime="2026-02-02T00:00:00Z",
    )
    assert odm_file.read_text(encoding="utf-8") == xml_text

    # Mutate upstream: update Record 2 (SYSBP 118 -> 126) and void Record 1 (deleted=True)
    records[2] = records[2].model_copy(
        update={
            "date_modified": "2026-02-03T12:00:00Z",
            "record_data": {"SYSBP": 126},
        }
    )
    records[1] = records[1].model_copy(
        update={
            "deleted": True,
            "date_modified": "2026-02-03T12:05:00Z",
        }
    )

    export(
        "odm",
        sdk,
        "CDISC_STUDY",
        path=str(odm_file),
        incremental=True,
        ledger_path=ledger_path,
        stream_name="odm_stream",
        file_oid="OID.DET.01",
        creation_datetime="2026-02-04T00:00:00Z",
    )
    assert validate_odm_xml(odm_file) == []
    updated_archive = load_odm_archive(odm_file)
    subj = updated_archive.clinical_data[0].subjects[0]
    # Voided DM record 1 was pruned; ReferenceData & updated VS record 2 preserved
    assert subj.forms == ()
    assert len(updated_archive.reference_data) == 1
    vs_igs = subj.study_events[0].forms[0].item_group_data
    assert len(vs_igs) == 1
    assert vs_igs[0].items[0].value == "126"

    # Dataset-JSON v1.1 directory export via ExportRegistry
    records[1] = records[1].model_copy(
        update={"deleted": False, "date_modified": "2026-02-05T08:00:00Z"}
    )
    dj_dir = tmp_path / "dataset_json_out"
    dj_ledger = tmp_path / "dj_ledger.json"
    export(
        "dataset-json",
        sdk,
        "CDISC_STUDY",
        path=str(dj_dir),
        incremental=True,
        ledger_path=dj_ledger,
        stream_name="dj_stream",
        creation_datetime="2026-02-05T09:00:00Z",
        manifest_path=str(manifest_path),
    )
    dm_path = dj_dir / "dm.json"
    vs_path = dj_dir / "vs.json"
    assert dm_path.is_file()
    assert vs_path.is_file()
    assert validate_dataset_json(dm_path) == []
    assert validate_dataset_json(vs_path) == []
    assert "John Secret" not in dm_path.read_text(encoding="utf-8")

    # Void record 1 and update record 2 in directory Dataset-JSON incremental export
    records[1] = records[1].model_copy(
        update={"deleted": True, "date_modified": "2026-02-06T08:00:00Z"}
    )
    records[2] = records[2].model_copy(
        update={"date_modified": "2026-02-06T08:10:00Z", "record_data": {"SYSBP": 131}}
    )
    export(
        "dataset_json",
        sdk,
        "CDISC_STUDY",
        path=str(dj_dir),
        incremental=True,
        ledger_path=dj_ledger,
        stream_name="dj_stream",
        creation_datetime="2026-02-06T09:00:00Z",
    )
    assert validate_dataset_json(vs_path) == []
    vs_env = load_dataset_json(vs_path)
    assert vs_env.item_group_oid == "IG.VS"
    assert vs_env.records == 1
    sysbp_idx = [col.name for col in vs_env.columns].index("SYSBP")
    assert vs_env.rows[0][sysbp_idx] == 131
    dm_env_after = load_dataset_json(dm_path)
    assert dm_env_after.records == 0

    # Confirm zero write calls to upstream EDC endpoints
    sdk.records.create.assert_not_called()
    sdk.records.update.assert_not_called()
    sdk.queries.create.assert_not_called()


def test_single_file_dataset_json_sdtm_incremental_merge_and_sink_config_overrides(
    tmp_path: Path,
) -> None:
    """Single-file Dataset-JSON export supports SinkConfig overrides, SDTM composite-key pruning, and column widening."""
    records: dict[int, Record] = {
        10: Record(
            record_id=10,
            study_key="CDISC_STUDY",
            subject_id=500,
            subject_key="SUBJ-100",
            site_id=1,
            form_id=101,
            form_key="DM",
            date_modified="2026-02-01T10:00:00Z",
            record_data={"SUBJID": "100", "SEX": "M", "AGE": 45},
        ),
        20: Record(
            record_id=20,
            study_key="CDISC_STUDY",
            subject_id=501,
            subject_key="SUBJ-101",
            site_id=1,
            form_id=101,
            form_key="DM",
            date_modified="2026-02-01T10:05:00Z",
            record_data={"SUBJID": "101", "SEX": "F", "AGE": 52},
        ),
    }
    sdk = _build_stateful_cdisc_sdk(records)
    single_dj = tmp_path / "dm_sdtm.json"
    sdtm_ledger = tmp_path / "sdtm_ledger.json"

    base_cfg = SinkConfig(
        study_key="CDISC_STUDY",
        incremental=True,
        ledger_path=str(sdtm_ledger),
        stream_name="sdtm_dm_stream",
    )
    export_to_dataset_json(
        sdk,
        "CDISC_STUDY",
        single_dj,
        config=base_cfg,
        as_sdtm=True,
        sdtm_domain="DM",
        mask_phi=False,
        preserve_record_id=True,
        naming_convention="sdtm",
        custom_tag="v1",
    )
    assert validate_dataset_json(single_dj) == []
    env1 = load_dataset_json(single_dj)
    assert env1.item_group_oid == "IG.DM"
    assert env1.records == 2

    # Void SUBJ-100 DM record and update SUBJ-101 DM record with a new column + widened type
    records[10] = records[10].model_copy(
        update={"deleted": True, "date_modified": "2026-02-02T10:00:00Z"}
    )
    records[20] = records[20].model_copy(
        update={
            "date_modified": "2026-02-02T10:05:00Z",
            "record_data": {"SUBJID": "101", "SEX": "F", "AGE": "UNKNOWN", "RACE": "ASIAN"},
        }
    )
    export_to_dataset_json(
        sdk,
        "CDISC_STUDY",
        single_dj,
        config=base_cfg,
        as_sdtm=True,
        sdtm_domain="DM",
        mask_phi=False,
        preserve_record_id=True,
    )
    assert validate_dataset_json(single_dj) == []
    env2 = load_dataset_json(single_dj)
    assert env2.item_group_oid == "IG.DM"
    assert env2.records == 1
    col_names = [col.name for col in env2.columns]
    assert env2.rows[0][col_names.index("USUBJID")].endswith("SUBJ-101")


def test_whitelists_default_paths_and_safe_sdk_hydration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ODM and Dataset-JSON exports respect form/variable whitelists, default filenames, and unmocked/non-mock SDK fallbacks."""
    monkeypatch.chdir(tmp_path)
    records = {
        1: Record(
            record_id=1,
            study_key="CDISC_STUDY",
            subject_id=500,
            subject_key="SUBJ-100",
            site_id=1,
            form_id=101,
            form_key="DM",
            date_modified="2026-02-01T10:00:00Z",
            record_data={"SUBJID": "100", "patientName": "John", "SEX": "M"},
        ),
        2: Record(
            record_id=2,
            study_key="CDISC_STUDY",
            subject_id=500,
            subject_key="SUBJ-100",
            site_id=1,
            form_id=102,
            form_key="VS",
            visit_id=600,
            date_modified="2026-02-01T10:05:00Z",
            record_data={"SYSBP": 120, "DIABP": 80},
        ),
    }
    sdk = _build_stateful_cdisc_sdk(records)

    # Export with path=None (uses deterministic default path in cwd) + whitelists + no audit/annotations
    export_to_odm(
        sdk,
        "CDISC_STUDY",
        None,
        form_whitelist=[102],
        variable_whitelist=["SYSBP"],
        include_audit_trail=False,
        include_annotations=False,
    )
    default_odm = tmp_path / "cdisc_study.odm.xml"
    assert default_odm.is_file()
    assert validate_odm_xml(default_odm) == []
    odm_loaded = load_odm_archive(default_odm)
    assert {f.formKey for f in odm_loaded.data_dictionary.forms} == {"VS"}

    export_to_dataset_json(
        sdk,
        "CDISC_STUDY",
        None,
        form_whitelist=[101],
        variable_whitelist=["SUBJID", "SEX"],
        use_labels_as_columns=False,
        naming_convention="snake_case",
    )
    default_dj = tmp_path / "cdisc_study.dataset.json"
    assert default_dj.is_file()
    assert validate_dataset_json(default_dj) == []

    # Verify _safe_fetch_sdk_items graceful fallbacks on bare objects, failing endpoints, and NonCallableMock
    bare_mock = NonCallableMock()
    assert _safe_fetch_sdk_items(bare_mock, "S1", "forms", "get_forms") == []

    class _FacadeOnlySDK:
        def get_forms(self, study_key: str) -> list[dict[str, Any]]:
            return [{"formKey": f"F_{study_key}", "formId": 1}]

        def get_sites(self, study_key: str) -> list[Any]:
            raise RuntimeError("endpoint unavailable")

    facade_sdk = _FacadeOnlySDK()
    assert len(_safe_fetch_sdk_items(facade_sdk, "S1", "forms", "get_forms")) == 1
    assert _safe_fetch_sdk_items(facade_sdk, "S1", "sites", "get_sites") == []
    assert _safe_fetch_sdk_items(object(), "S1", "forms", "get_forms") == []

    # Scalar & collection coercions in Dataset-JSON builder
    coercion_env = build_dataset_json_envelope(
        "COERCE_STUDY",
        records=[
            {
                "recordId": 1,
                "subjectKey": "S-1",
                "formKey": "LAB",
                "dateModified": datetime(2026, 4, 1, 8, 30, tzinfo=UTC),
                "recordData": {
                    "FLAG_BOOL": True,
                    "DEC_VAL": Decimal("12.5"),
                    "NAN_VAL": float("nan"),
                    "COLLECT_DT": date(2026, 4, 1),
                    "STAMP_DT": datetime(2026, 4, 1, 9, 0, tzinfo=UTC),
                    "META_OBJ": {"unit": "mg/dL"},
                },
            }
        ],
        mask_phi=False,
    )
    assert validate_dataset_json(coercion_env) == []
    tmp_dsj = tmp_path / "coerce.json"
    to_dataset_json_file(coercion_env, tmp_dsj)
    assert load_dataset_json(json.loads(tmp_dsj.read_text(encoding="utf-8"))) == coercion_env

    # Corrupt prior file fallback during incremental merge logs warning and writes fresh valid file
    corrupt_dj = tmp_path / "corrupt.dataset.json"
    corrupt_dj.write_text("{not valid json", encoding="utf-8")
    export_to_dataset_json(
        sdk,
        "CDISC_STUDY",
        corrupt_dj,
        form_whitelist=[102],
        incremental=True,
        ledger_path=tmp_path / "corrupt_ledger.json",
    )
    assert validate_dataset_json(corrupt_dj) == []

    # Manual flat DatasetJsonEnvelope v1.1 validation via dict
    manual_env = DatasetJsonEnvelope(
        datasetJSONCreationDateTime="2026-01-01T00:00:00Z",
        studyOID="S1",
        metaDataVersionOID="MDV.1",
        itemGroupOID="IG.TEST",
        records=1,
        name="TEST",
        label="Test",
        columns=(
            DatasetJsonItem(
                itemOID="IT.TEST.SUBJID",
                name="SUBJID",
                label="Subject ID",
                dataType="string",
            ),
        ),
        rows=(("001",),),
    )
    assert validate_dataset_json(manual_env.to_json_dict()) == []


def test_cli_export_odm_and_dataset_json_and_datadict_archive(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """CLI commands imednet export odm, imednet export dataset-json, and datadict --archive produce valid CDISC outputs."""
    records = {
        1: Record(
            record_id=1,
            study_key="CDISC_STUDY",
            subject_id=500,
            subject_key="SUBJ-100",
            site_id=1,
            form_id=101,
            form_key="DM",
            date_modified="2026-02-01T10:00:00Z",
            record_data={"SUBJID": "100", "patientName": "Jane Patient", "SEX": "F"},
        ),
        2: Record(
            record_id=2,
            study_key="CDISC_STUDY",
            subject_id=500,
            subject_key="SUBJ-100",
            site_id=1,
            form_id=102,
            form_key="VS",
            visit_id=600,
            interval_id=201,
            interval_name="Visit 1",
            date_modified="2026-02-01T10:05:00Z",
            record_data={"SYSBP": 120},
        ),
    }
    sdk = _build_stateful_cdisc_sdk(records)

    odm_cli_out = tmp_path / "cli_study.xml"
    dj_cli_out = tmp_path / "cli_dj_sdtm.json"
    ledger_cli = tmp_path / "cli_state.json"

    with patch("imednet.cli.utils.context.get_sdk", return_value=sdk):
        app(
            [
                "export",
                "odm",
                "CDISC_STUDY",
                str(odm_cli_out),
                "--since",
                "2026-01-01T00:00:00Z",
                "--incremental",
                "--ledger-path",
                str(ledger_cli),
                "--file-oid",
                "OID.CLI.ODM",
                "--creation-datetime",
                "2026-02-10T00:00:00Z",
            ]
        )
        app(
            [
                "export",
                "dataset-json",
                "CDISC_STUDY",
                str(dj_cli_out),
                "--as-sdtm",
                "--sdtm-domain",
                "VS",
                "--since",
                "2026-01-01T00:00:00Z",
                "--file-oid",
                "OID.CLI.DJ",
                "--creation-datetime",
                "2026-02-10T00:00:00Z",
            ]
        )

    assert odm_cli_out.is_file()
    assert validate_odm_xml(odm_cli_out) == []
    assert "Jane Patient" not in odm_cli_out.read_text(encoding="utf-8")

    assert dj_cli_out.is_file()
    assert validate_dataset_json(dj_cli_out) == []
    sdtm_vs = load_dataset_json(dj_cli_out)
    assert sdtm_vs.item_group_oid == "IG.VS"

    # datadict from-odm --strict fails on ClinicalData
    with pytest.raises(SystemExit) as exc_info:
        app(["datadict", "from-odm", str(odm_cli_out), "--strict"])
    assert exc_info.value.code == 1
    assert "ClinicalData" in capsys.readouterr().err

    # datadict from-odm --archive + datadict to-odm round-trip
    archive_json_path = tmp_path / "archive.json"
    roundtrip_xml_path = tmp_path / "roundtrip.xml"
    app(["datadict", "from-odm", str(odm_cli_out), "--archive", "-o", str(archive_json_path)])
    assert archive_json_path.is_file()
    app(["datadict", "to-odm", str(archive_json_path), "-o", str(roundtrip_xml_path)])
    assert validate_odm_xml(roundtrip_xml_path) == []
    assert load_odm_archive(roundtrip_xml_path) == load_odm_archive(odm_cli_out)


def test_cdisc_sink_config_manifests_corrupt_recovery_and_schema_widening(tmp_path: Path) -> None:
    """Verify SinkConfig overrides, JSONL checksum manifests, corrupt archive recovery, and Dataset-JSON column widening."""
    from imednet.integrations.cdisc_export import (
        _build_cdisc_sink_config,
        _DatasetJsonSink,
        _merge_dataset_json_envelopes,
        _OdmArchiveSink,
    )

    base_cfg = SinkConfig(study_key="S1", mask_phi=True)
    overridden = _build_cdisc_sink_config(
        "S1",
        config=base_cfg,
        mask_phi=False,
        as_sdtm=True,
        sdtm_domain="AE",
        naming_convention="snake_case",
        preserve_record_id=True,
        kwargs={"batch_size": 25, "custom_tag": "v1"},
    )
    assert overridden.mask_phi is False
    assert overridden.as_sdtm is True
    assert overridden.sdtm_domain == "AE"
    assert overridden.naming_convention == "snake_case"
    assert overridden.preserve_record_id is True
    assert overridden.batch_size == 25
    assert overridden.extra["custom_tag"] == "v1"

    fresh_cfg = _build_cdisc_sink_config(
        "S1",
        config=None,
        mask_phi=True,
        as_sdtm=True,
        sdtm_domain="DM",
        naming_convention="camelCase",
        preserve_record_id=False,
        kwargs={"extra": {"seed": 1}, "another_opt": 2},
    )
    assert fresh_cfg.extra == {"seed": 1, "another_opt": 2}

    records = {
        1: Record(
            record_id=1,
            study_key="CDISC_STUDY",
            subject_id=500,
            subject_key="SUBJ-100",
            site_id=1,
            form_id=102,
            form_key="VS",
            visit_id=600,
            date_modified="2026-02-01T10:05:00Z",
            record_data={"SYSBP": 120, "DIABP": 80},
        )
    }
    sdk = _build_stateful_cdisc_sdk(records)

    # Corrupt ODM file recovery + manifest emission + dict/unkeyed batch staging + idempotent flush
    corrupt_odm = tmp_path / "corrupt.odm.xml"
    corrupt_odm.write_text("<<<corrupt xml", encoding="utf-8")
    manifest_jsonl = tmp_path / "manifests" / "cdisc.jsonl"

    inc_cfg = SinkConfig(study_key="CDISC_STUDY", incremental=True, idempotent=True)
    odm_sink = _OdmArchiveSink(
        sdk,
        "CDISC_STUDY",
        corrupt_odm,
        inc_cfg,
        variable_whitelist=["SYSBP"],
        manifest_path=str(manifest_jsonl),
    )
    assert (
        odm_sink.write_batch(
            [
                {
                    "recordId": 1,
                    "subjectKey": "SUBJ-100",
                    "formKey": "VS",
                    "recordData": {"SYSBP": 120, "DIABP": 80},
                },
                {
                    "subjectKey": "SUBJ-100",
                    "formKey": "VS",
                    "record_data": {"SYSBP": 118, "DIABP": 76},
                },
            ],
            batch_id="b1",
        )
        == 2
    )
    odm_sink.flush()
    odm_sink.flush()  # Second flush is a safe no-op
    odm_sink.close()
    assert validate_odm_xml(corrupt_odm) == []
    assert manifest_jsonl.is_file()

    # Empty incremental flush on existing ODM and Dataset-JSON files returns cleanly without rewriting
    noop_odm_sink = _OdmArchiveSink(sdk, "CDISC_STUDY", corrupt_odm, inc_cfg)
    noop_odm_sink.flush()

    dj_dir = tmp_path / "dj_domains"
    dj_dir.mkdir()
    (dj_dir / "broken.json").write_text("{not json", encoding="utf-8")
    dj_sink = _DatasetJsonSink(
        sdk,
        "CDISC_STUDY",
        dj_dir,
        inc_cfg,
        manifest_path=str(manifest_jsonl),
    )
    dj_sink.write_batch(
        [{"subjectKey": "SUBJ-100", "formKey": "VS", "recordData": {"SYSBP": 121}}],
        batch_id="dj-b1",
    )
    dj_sink.flush()
    dj_sink.flush()
    dj_sink.close()
    assert validate_dataset_json(dj_dir / "vs.json") == []

    noop_dj_sink = _DatasetJsonSink(sdk, "CDISC_STUDY", dj_dir / "vs.json", inc_cfg)
    noop_dj_sink.flush()

    # Verify _merge_dataset_json_envelopes widens mismatched column types to string and appends new columns
    prior_env = DatasetJsonEnvelope(
        datasetJSONCreationDateTime="2026-02-01T00:00:00Z",
        studyOID="CDISC_STUDY",
        metaDataVersionOID="MDV.001",
        itemGroupOID="IG.VS",
        records=1,
        name="VS",
        label="Vital Signs",
        columns=(
            DatasetJsonColumn(
                itemOID="IT.VS.recordId",
                name="recordId",
                label="ID",
                dataType="integer",
                keySequence=1,
            ),
            DatasetJsonColumn(itemOID="IT.VS.VAL", name="VAL", label="Val", dataType="integer"),
        ),
        rows=((10, 120),),
    )
    delta_env = DatasetJsonEnvelope(
        datasetJSONCreationDateTime="2026-02-02T00:00:00Z",
        studyOID="CDISC_STUDY",
        metaDataVersionOID="MDV.001",
        itemGroupOID="IG.VS",
        records=1,
        name="VS",
        label="Vital Signs",
        columns=(
            DatasetJsonColumn(
                itemOID="IT.VS.recordId",
                name="recordId",
                label="ID",
                dataType="integer",
                keySequence=1,
            ),
            DatasetJsonColumn(itemOID="IT.VS.VAL", name="VAL", label="Val", dataType="string"),
            DatasetJsonColumn(
                itemOID="IT.VS.NEW_COL", name="NEW_COL", label="New", dataType="string"
            ),
        ),
        rows=((11, "125+", "added"),),
    )
    merged_env = _merge_dataset_json_envelopes(
        prior_env,
        delta_env,
        voided_record_ids=set(),
        voided_sdtm_keys=set(),
    )
    merged_types = {col.name: col.data_type for col in merged_env.columns}
    assert merged_types["VAL"] == "string"
    assert "NEW_COL" in merged_types
    assert "ITEMGROUPDATASEQ" not in merged_types
    assert merged_env.records == 2


def test_two_step_incremental_sdtm_dataset_json_monotonic_seq_and_void_pruning_without_record_id(
    tmp_path: Path,
) -> None:
    """Two-step incremental export_to_dataset_json(..., as_sdtm=True, preserve_record_id=False) retains prior Subject Records, advances <DOM>SEQ monotonically, and prunes voided Records."""
    records: dict[int, Record] = {
        101: Record(
            record_id=101,
            study_key="CDISC_STUDY",
            subject_id=500,
            subject_key="SUBJ-100",
            site_id=1,
            form_id=102,
            form_key="VS",
            visit_id=600,
            date_modified="2026-03-01T10:00:00Z",
            record_data={"VSTESTCD": "SYSBP", "VSORRES": "118"},
        ),
        102: Record(
            record_id=102,
            study_key="CDISC_STUDY",
            subject_id=500,
            subject_key="SUBJ-100",
            site_id=1,
            form_id=102,
            form_key="VS",
            visit_id=600,
            date_modified="2026-03-01T10:01:00Z",
            record_data={"VSTESTCD": "DIABP", "VSORRES": "78"},
        ),
        103: Record(
            record_id=103,
            study_key="CDISC_STUDY",
            subject_id=501,
            subject_key="SUBJ-200",
            site_id=1,
            form_id=102,
            form_key="VS",
            visit_id=600,
            date_modified="2026-03-01T10:02:00Z",
            record_data={"VSTESTCD": "HR", "VSORRES": "70"},
        ),
    }
    sdk = _build_stateful_cdisc_sdk(records)
    out_file = tmp_path / "vs_sdtm.json"
    ledger_path = tmp_path / "vs_sdtm_ledger.json"

    # Step 1: Initial incremental sync with preserve_record_id=False
    export_to_dataset_json(
        sdk,
        "CDISC_STUDY",
        out_file,
        as_sdtm=True,
        sdtm_domain="VS",
        preserve_record_id=False,
        incremental=True,
        ledger_path=ledger_path,
        stream_name="vs_sdtm_inc",
    )
    assert validate_dataset_json(out_file) == []
    step1_env = load_dataset_json(out_file)
    step1_cols = [c.name for c in step1_env.columns]
    assert "RECORD_ID" not in step1_cols
    assert "recordId" not in step1_cols
    assert "ITEMGROUPDATASEQ" not in step1_cols
    assert step1_env.records == 3

    # Step 2: Modify record 101, void record 102 (deleted=True), and insert new record 104 for SUBJ-100
    records[101] = records[101].model_copy(
        update={
            "date_modified": "2026-03-02T11:00:00Z",
            "record_data": {"VSTESTCD": "SYSBP", "VSORRES": "124"},
        }
    )
    records[102] = records[102].model_copy(
        update={
            "deleted": True,
            "date_modified": "2026-03-02T11:01:00Z",
        }
    )
    records[104] = Record(
        record_id=104,
        study_key="CDISC_STUDY",
        subject_id=500,
        subject_key="SUBJ-100",
        site_id=1,
        form_id=102,
        form_key="VS",
        visit_id=600,
        date_modified="2026-03-02T11:02:00Z",
        record_data={"VSTESTCD": "PULSE", "VSORRES": "66"},
    )

    export_to_dataset_json(
        sdk,
        "CDISC_STUDY",
        out_file,
        as_sdtm=True,
        sdtm_domain="VS",
        preserve_record_id=False,
        incremental=True,
        ledger_path=ledger_path,
        stream_name="vs_sdtm_inc",
    )
    assert validate_dataset_json(out_file) == []
    step2_env = load_dataset_json(out_file)
    step2_cols = [c.name for c in step2_env.columns]
    assert "RECORD_ID" not in step2_cols
    row_dicts = [dict(zip(step2_cols, r, strict=False)) for r in step2_env.rows]
    # Prior untouched SUBJ-200 retained; SUBJ-100 pruned DIABP (VSSEQ=1), retained SYSBP (VSSEQ=2), and advanced PULSE monotonically (VSSEQ=3)
    assert len(row_dicts) == 3
    subj200_rows = [r for r in row_dicts if str(r["USUBJID"]).endswith("SUBJ-200")]
    assert len(subj200_rows) == 1
    assert subj200_rows[0]["VSSEQ"] == 1
    subj100_rows = sorted(
        [r for r in row_dicts if str(r["USUBJID"]).endswith("SUBJ-100")],
        key=lambda x: int(x["VSSEQ"]),
    )
    assert [r["VSSEQ"] for r in subj100_rows] == [2, 3]
    assert subj100_rows[0]["VSORRES"] == "124"
    assert subj100_rows[1]["VSORRES"] == "66"


def test_incremental_odm_preserves_scheduled_interval_without_repeat_key_and_filters_remove(
    tmp_path: Path,
) -> None:
    """Incremental export_to_odm preserves scheduled StudyEventOID placements without StudyEventRepeatKey and drops TransactionType=Remove items."""
    records: dict[int, Record] = {
        1: Record(
            record_id=1,
            study_key="CDISC_STUDY",
            subject_id=500,
            subject_key="SUBJ-100",
            site_id=1,
            form_id=102,
            form_key="VS",
            visit_id=None,
            interval_id=201,
            date_modified="2026-02-01T10:00:00Z",
            record_data={"SYSBP": 115},
        ),
    }
    sdk = _build_stateful_cdisc_sdk(records)
    odm_file = tmp_path / "interval_sync.odm.xml"
    ledger_path = tmp_path / "interval_odm_ledger.json"

    export_to_odm(
        sdk,
        "CDISC_STUDY",
        odm_file,
        incremental=True,
        ledger_path=ledger_path,
        stream_name="odm_interval_sync",
    )
    arch1 = load_odm_archive(odm_file, strict=True)
    se1 = arch1.clinical_data[0].subjects[0].study_events[0]
    assert se1.study_event_oid == "SE.Visit_1"
    assert se1.study_event_repeat_key is None

    # Inject a Transactional Remove ItemGroupData into the prior archive on disk to verify it cannot resurrect
    prior_subj = arch1.clinical_data[0].subjects[0]
    prior_form = prior_subj.study_events[0].forms[0]
    removed_ig = OdmItemGroupData(
        item_group_oid=prior_form.item_group_data[0].item_group_oid,
        itemGroupRepeatKey="999",
        transactionType="Remove",
        items=(OdmItemData(item_oid="SYSBP", value="999"),),
    )
    patched_form = prior_form.model_copy(
        update={"item_groups": (*prior_form.item_groups, removed_ig)}
    )
    patched_se = prior_subj.study_events[0].model_copy(update={"forms": (patched_form,)})
    patched_subj = prior_subj.model_copy(update={"study_events": (patched_se,)})
    patched_clin = arch1.clinical_data[0].model_copy(update={"subjects": (patched_subj,)})
    transactional_arch = arch1.model_copy(
        update={"file_type": "Transactional", "clinical_data": (patched_clin,)}
    )
    to_odm_file(transactional_arch, odm_file, mask_phi=False)
    assert validate_odm_xml(odm_file) == []

    # Step 2: Add a second Subject record; prior SUBJ-100 scheduled StudyEventOID without RepeatKey must be preserved and Remove item 999 dropped
    records[2] = Record(
        record_id=2,
        study_key="CDISC_STUDY",
        subject_id=501,
        subject_key="SUBJ-200",
        site_id=1,
        form_id=101,
        form_key="DM",
        visit_id=None,
        date_modified="2026-02-03T10:00:00Z",
        record_data={"SUBJID": "200", "SEX": "F"},
    )
    export_to_odm(
        sdk,
        "CDISC_STUDY",
        odm_file,
        incremental=True,
        ledger_path=ledger_path,
        stream_name="odm_interval_sync",
    )
    assert validate_odm_xml(odm_file) == []
    arch2 = load_odm_archive(odm_file, strict=True)
    assert arch2.file_type == "Snapshot"
    subjs_by_key = {s.subject_key: s for s in arch2.clinical_data[0].subjects}
    s100_events = subjs_by_key["SUBJ-100"].study_events
    assert len(s100_events) == 1
    assert s100_events[0].study_event_oid == "SE.Visit_1"
    assert s100_events[0].study_event_repeat_key is None
    repeat_keys = [ig.item_group_repeat_key for ig in s100_events[0].forms[0].item_groups]
    assert repeat_keys == ["1"]
    assert "999" not in repeat_keys


def test_incremental_odm_sink_preserves_f_prefixed_form_keys_unique_ids_and_xsd_gate(
    tmp_path: Path,
) -> None:
    """Incremental _OdmArchiveSink keeps Record items under FormDef OID='F.AE' without synthesizing 'AE', preserves unique xs:IDs, and aborts flush before replacing disk on XSD failure."""
    from defusedxml.ElementTree import fromstring

    from imednet.integrations.cdisc_export import _OdmArchiveSink

    records: dict[int, Record] = {
        1: Record(
            record_id=1,
            study_key="CDISC_STUDY",
            subject_id=500,
            subject_key="SUBJ-100",
            site_id=1,
            form_id=103,
            form_key="F.AE",
            visit_id=600,
            interval_id=201,
            date_modified="2026-02-01T10:00:00Z",
            record_data={"AETERM": "Nausea"},
        ),
    }
    sdk = _build_stateful_cdisc_sdk(records)
    custom_forms = [
        Form(form_id=101, form_key="DM", form_name="Demographics", form_type="Subject"),
        Form(form_id=103, form_key="F.AE", form_name="Adverse Events", form_type="Visit"),
    ]
    custom_vars = [
        Variable(
            variable_id=1,
            variable_name="SUBJID",
            label="Subject ID",
            variable_type="text",
            form_id=101,
            form_key="DM",
            sequence=1,
        ),
        Variable(
            variable_id=30,
            variable_name="AETERM",
            label="Reported Term for the Adverse Event",
            variable_type="text",
            form_id=103,
            form_key="F.AE",
            sequence=1,
        ),
    ]
    custom_intervals = [
        Interval(
            interval_id=201,
            interval_name="Visit 1",
            interval_sequence=1,
            forms=[FormSummary(form_id=103, form_key="F.AE", form_name="Adverse Events")],
        )
    ]
    custom_revs = [
        RecordRevision(
            record_revision_id=9001,
            record_id=1,
            record_revision=1,
            user="inv_jane",
            reason_for_change="Initial entry",
            date_created="2026-02-01T10:00:00Z",
        ),
        RecordRevision(
            record_revision_id=9002,
            record_id=1,
            record_revision=1,
            user="inv_jane",
            reason_for_change="Duplicate revision number",
            date_created="2026-02-01T10:05:00Z",
        ),
    ]
    custom_queries = [
        Query(
            annotation_id=7001,
            subject_key="SUBJ-100",
            record_id=1,
            variable="AETERM",
            description="Confirm severity",
            annotation_type="Open",
        ),
        Query(
            annotation_id=7001,
            subject_key="SUBJ-100",
            record_id=1,
            variable="AETERM",
            description="Follow-up query",
            annotation_type="Open",
        ),
    ]
    sdk.forms.list.return_value = custom_forms
    sdk.get_forms.return_value = custom_forms
    sdk.variables.list.return_value = custom_vars
    sdk.get_variables.return_value = custom_vars
    sdk.intervals.list.return_value = custom_intervals
    sdk.get_intervals.return_value = custom_intervals
    sdk.record_revisions.list.return_value = custom_revs
    sdk.get_record_revisions.return_value = custom_revs
    sdk.queries.list.return_value = custom_queries
    sdk.get_queries.return_value = custom_queries

    odm_file = tmp_path / "f_ae_incremental.odm.xml"
    ledger_path = tmp_path / "f_ae_ledger.json"

    # Run 1: initial sync of record 1 on Form(form_key="F.AE")
    export_to_odm(
        sdk,
        "CDISC_STUDY",
        odm_file,
        incremental=True,
        ledger_path=ledger_path,
        stream_name="f_ae_sync",
    )
    assert validate_odm_xml(odm_file) == []

    # Run 2: incremental sync adding record 2 on Form(form_key="F.AE")
    records[2] = Record(
        record_id=2,
        study_key="CDISC_STUDY",
        subject_id=500,
        subject_key="SUBJ-100",
        site_id=1,
        form_id=103,
        form_key="F.AE",
        visit_id=600,
        interval_id=201,
        date_modified="2026-02-02T12:00:00Z",
        record_data={"AETERM": "Fatigue"},
    )
    export_to_odm(
        sdk,
        "CDISC_STUDY",
        odm_file,
        incremental=True,
        ledger_path=ledger_path,
        stream_name="f_ae_sync",
    )
    xml_after_sync2 = odm_file.read_text(encoding="utf-8")
    assert validate_odm_xml(xml_after_sync2) == []

    root = fromstring(xml_after_sync2)
    ns = {"odm": "http://www.cdisc.org/ns/odm/v1.3"}
    form_def_oids = [el.attrib["OID"] for el in root.findall(".//odm:FormDef", ns)]
    assert "F.AE" in form_def_oids
    assert "AE" not in form_def_oids

    form_data_oids = [el.attrib["FormOID"] for el in root.findall(".//odm:FormData", ns)]
    assert form_data_oids == ["F.AE"]
    ae_terms = [
        el.attrib["Value"]
        for el in root.findall(".//odm:FormData[@FormOID='F.AE']//odm:ItemData", ns)
        if el.attrib["ItemOID"].endswith("AETERM")
    ]
    assert sorted(ae_terms) == ["Fatigue", "Nausea"]

    pool_ar_ids = [
        el.attrib["ID"]
        for el in root.findall(".//odm:ClinicalData/odm:AuditRecords/odm:AuditRecord", ns)
    ]
    pool_ann_ids = [
        el.attrib["ID"]
        for el in root.findall(".//odm:ClinicalData/odm:Annotations/odm:Annotation", ns)
    ]
    assert len(pool_ar_ids) == len(set(pool_ar_ids)) == 2
    assert len(pool_ann_ids) == len(set(pool_ann_ids)) == 2

    # Verify _OdmArchiveSink.flush validates once per flush (not twice via write_odm_xml_stream)
    import imednet.datadict.cdisc_builders as cdisc_builders_mod
    import imednet.integrations.cdisc_export as cdisc_export_mod

    recorded_sources: list[object] = []

    def _spy_validate_odm_xml(source: Any) -> list[str]:
        recorded_sources.append(source)
        return validate_odm_xml(source)

    with (
        patch.object(cdisc_export_mod, "validate_odm_xml", side_effect=_spy_validate_odm_xml),
        patch.object(cdisc_builders_mod, "validate_odm_xml", side_effect=_spy_validate_odm_xml),
    ):
        good_sink = _OdmArchiveSink(
            sdk,
            "CDISC_STUDY",
            odm_file,
            SinkConfig(study_key="CDISC_STUDY", incremental=True),
        )
        good_sink.write_batch([records[2]], batch_id="good-b1")
        good_sink.flush()
    assert len(recorded_sources) == 1
    assert isinstance(recorded_sources[0], Path)
    xml_after_sync2 = odm_file.read_text(encoding="utf-8")

    # Verify _OdmArchiveSink.flush raises ValueError before replacing target file when XSD validation fails
    bad_sink = _OdmArchiveSink(
        sdk,
        "CDISC_STUDY",
        odm_file,
        SinkConfig(study_key="CDISC_STUDY", incremental=True),
        creation_datetime="not-a-timestamp",
    )
    bad_sink.write_batch([records[2]], batch_id="bad-b1")
    with pytest.raises(ValueError, match="XSD validation"):
        bad_sink.flush()

    assert odm_file.read_text(encoding="utf-8") == xml_after_sync2
    assert list(tmp_path.glob("*.tmp")) == []
    assert list(tmp_path.glob(".*.tmp")) == []

    # Verify _OdmArchiveSink.flush validates staged tmp file once and cleans up when validate_odm_xml returns errors
    recorded_sources.clear()

    def _failing_validate_odm_xml(source: Any) -> list[str]:
        recorded_sources.append(source)
        return ["[line 2] synthetic XSD failure"]

    with (
        patch.object(cdisc_export_mod, "validate_odm_xml", side_effect=_failing_validate_odm_xml),
        patch.object(cdisc_builders_mod, "validate_odm_xml", side_effect=_failing_validate_odm_xml),
    ):
        xsd_err_sink = _OdmArchiveSink(
            sdk,
            "CDISC_STUDY",
            odm_file,
            SinkConfig(study_key="CDISC_STUDY", incremental=True),
        )
        xsd_err_sink.write_batch([records[2]], batch_id="xsd-err-b1")
        with pytest.raises(ValueError, match="ODM archive failed XSD validation before commit"):
            xsd_err_sink.flush()

    assert len(recorded_sources) == 1
    assert isinstance(recorded_sources[0], Path)
    assert odm_file.read_text(encoding="utf-8") == xml_after_sync2
    assert list(tmp_path.glob("*.tmp")) == []
    assert list(tmp_path.glob(".*.tmp")) == []

    # Verify temp file cleanup when validate_odm_xml raises an unexpected exception
    with patch.object(
        cdisc_export_mod,
        "validate_odm_xml",
        side_effect=RuntimeError("validator crashed"),
    ):
        err_sink = _OdmArchiveSink(
            sdk,
            "CDISC_STUDY",
            odm_file,
            SinkConfig(study_key="CDISC_STUDY", incremental=True),
        )
        err_sink.write_batch([records[2]], batch_id="err-b1")
        with pytest.raises(RuntimeError, match="validator crashed"):
            err_sink.flush()

    assert odm_file.read_text(encoding="utf-8") == xml_after_sync2
    assert list(tmp_path.glob("*.tmp")) == []
    assert list(tmp_path.glob(".*.tmp")) == []


def test_dataset_json_default_bundle_dir_single_file_guards_and_typed_incremental_merge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify 3-Form default <study>_dataset_json/ export, single-file ExportConfigurationError guards without checkpoint commits, and typed incremental merges."""
    from imednet.errors import ExportConfigurationError
    from imednet.integrations.cdisc_export import _DatasetJsonSink, _merge_dataset_json_envelopes

    monkeypatch.chdir(tmp_path)

    records: dict[int, Record] = {
        1: Record(
            record_id=1,
            study_key="S_DSJ",
            subject_id=500,
            subject_key="SUBJ-100",
            site_id=1,
            form_id=101,
            form_key="DM",
            date_modified="2026-03-01T10:00:00Z",
            record_data={"SUBJID": "100", "BRTHDAT": "1985-04-20", "SEX": "F"},
        ),
        2: Record(
            record_id=2,
            study_key="S_DSJ",
            subject_id=500,
            subject_key="SUBJ-100",
            site_id=1,
            form_id=102,
            form_key="VS",
            visit_id=600,
            interval_id=201,
            interval_name="Visit 1",
            date_modified="2026-03-01T10:05:00Z",
            record_data={"SYSBP": "120", "VSDAT": "03-15-2026"},
        ),
        3: Record(
            record_id=3,
            study_key="S_DSJ",
            subject_id=500,
            subject_key="SUBJ-100",
            site_id=1,
            form_id=103,
            form_key="AE",
            visit_id=600,
            interval_id=201,
            interval_name="Visit 1",
            date_modified="2026-03-01T10:10:00Z",
            record_data={"AETERM": "Headache"},
        ),
    }
    sdk = _build_stateful_cdisc_sdk(records, study_key="S_DSJ")
    three_forms = [
        Form(form_id=101, form_key="DM", form_name="Demographics", form_type="Subject"),
        Form(form_id=102, form_key="VS", form_name="Vital Signs", form_type="Visit"),
        Form(form_id=103, form_key="AE", form_name="Adverse Events", form_type="Visit"),
    ]
    three_vars = [
        Variable(
            variable_id=1,
            variable_name="SUBJID",
            label="Subject ID",
            variable_type="text",
            form_id=101,
            form_key="DM",
            sequence=1,
        ),
        Variable(
            variable_id=2,
            variable_name="BRTHDAT",
            label="Birth Date",
            variable_type="date",
            form_id=101,
            form_key="DM",
            sequence=2,
        ),
        Variable(
            variable_id=3,
            variable_name="SEX",
            label="Sex",
            variable_type="text",
            form_id=101,
            form_key="DM",
            sequence=3,
        ),
        Variable(
            variable_id=4,
            variable_name="SYSBP",
            label="Systolic BP",
            variable_type="int",
            form_id=102,
            form_key="VS",
            sequence=1,
        ),
        Variable(
            variable_id=5,
            variable_name="VSDAT",
            label="Vital Signs Date",
            variable_type="date",
            form_id=102,
            form_key="VS",
            sequence=2,
        ),
        Variable(
            variable_id=6,
            variable_name="AETERM",
            label="Adverse Event Term",
            variable_type="text",
            form_id=103,
            form_key="AE",
            sequence=1,
        ),
    ]
    sdk.forms.list.return_value = three_forms
    sdk.get_forms.return_value = three_forms
    sdk.variables.list.return_value = three_vars
    sdk.get_variables.return_value = three_vars

    # 1. Unscoped default path=None writes ae.json, dm.json, and vs.json under s_dsj_dataset_json/
    bundle_ledger = tmp_path / "bundle_ledger.json"
    export_to_dataset_json(
        sdk,
        "S_DSJ",
        incremental=True,
        ledger_path=bundle_ledger,
    )
    default_dir = tmp_path / "s_dsj_dataset_json"
    assert default_dir.is_dir()
    for fname in ("ae.json", "dm.json", "vs.json"):
        fpath = default_dir / fname
        assert fpath.is_file()
        assert validate_dataset_json(fpath) == []
        env = load_dataset_json(fpath)
        assert env.records == 1
    assert bundle_ledger.is_file()
    ledger_state = json.loads(bundle_ledger.read_text(encoding="utf-8"))
    study_streams = ledger_state.get("studies", {}).get("S_DSJ", {}).get("streams", {})
    assert study_streams
    assert next(iter(study_streams.values()))["records_processed"] == 3

    # Verify default PHI masking masked BRTHDAT on DM and coerced SYSBP/VSDAT on VS
    dm_env = load_dataset_json(default_dir / "dm.json")
    dm_row = dict(zip([c.name for c in dm_env.columns], dm_env.rows[0], strict=True))
    assert dm_row["BRTHDAT"] == "***MASKED***"

    vs_env = load_dataset_json(default_dir / "vs.json")
    vs_cols = {c.name: c for c in vs_env.columns}
    vs_row = dict(zip([c.name for c in vs_env.columns], vs_env.rows[0], strict=True))
    assert vs_cols["SYSBP"].data_type == "integer"
    assert vs_row["SYSBP"] == 120
    assert vs_cols["VSDAT"].data_type == "date"
    assert vs_row["VSDAT"] == "2026-03-15"

    # 2. Unscoped single .json file raises ExportConfigurationError before writing files or checkpoints
    ambig_file = tmp_path / "ambig_out.json"
    ambig_ledger = tmp_path / "ambig_ledger.json"
    with pytest.raises(ExportConfigurationError, match="resolved 3 datasets"):
        export_to_dataset_json(
            sdk,
            "S_DSJ",
            ambig_file,
            incremental=True,
            ledger_path=ambig_ledger,
            stream_name="ambig_stream",
        )
    assert not ambig_file.exists()
    ambig_state = json.loads(ambig_ledger.read_text(encoding="utf-8"))
    ambig_stream = ambig_state["studies"]["S_DSJ"]["streams"]["ambig_stream"]
    assert ambig_stream["last_timestamp"] is None
    assert ambig_stream["last_run_status"] == "failed"

    # CLI imednet export dataset-json with unscoped .json file exits 1 with ExportConfigurationError and no checkpoint
    cli_ambig_file = tmp_path / "cli_ambig.json"
    cli_ambig_ledger = tmp_path / "cli_ambig_ledger.json"
    with (
        patch("imednet.cli.utils.context.get_sdk", return_value=sdk),
        pytest.raises(SystemExit) as cli_exc,
    ):
        app(
            [
                "export",
                "dataset-json",
                "S_DSJ",
                str(cli_ambig_file),
                "--incremental",
                "--ledger-path",
                str(cli_ambig_ledger),
            ]
        )
    assert cli_exc.value.code == 1
    cli_err = capsys.readouterr().err
    assert "Export Configuration Error:" in cli_err
    assert not cli_ambig_file.exists()
    cli_ambig_state = json.loads(cli_ambig_ledger.read_text(encoding="utf-8"))
    for st in cli_ambig_state.get("studies", {}).get("S_DSJ", {}).get("streams", {}).values():
        assert st["last_timestamp"] is None
        assert st["last_run_status"] == "failed"

    # 3. Scoped single-file incremental merge coerces string "125" into integer [120, 125]
    vs_single_file = tmp_path / "vs_scoped.json"
    vs_single_ledger = tmp_path / "vs_scoped_ledger.json"
    export_to_dataset_json(
        sdk,
        "S_DSJ",
        vs_single_file,
        form_whitelist=[102],
        incremental=True,
        ledger_path=vs_single_ledger,
        stream_name="vs_scoped_stream",
    )
    records[4] = Record(
        record_id=4,
        study_key="S_DSJ",
        subject_id=501,
        subject_key="SUBJ-101",
        site_id=1,
        form_id=102,
        form_key="VS",
        visit_id=600,
        interval_id=201,
        interval_name="Visit 1",
        date_modified="2026-03-02T10:05:00Z",
        record_data={"SYSBP": "125", "VSDAT": "03-16-2026"},
    )
    export_to_dataset_json(
        sdk,
        "S_DSJ",
        vs_single_file,
        form_whitelist=[102],
        incremental=True,
        ledger_path=vs_single_ledger,
        stream_name="vs_scoped_stream",
    )
    merged_vs = load_dataset_json(vs_single_file)
    merged_vs_cols = {c.name: c for c in merged_vs.columns}
    assert merged_vs_cols["SYSBP"].data_type == "integer"
    sysbp_idx = [c.name for c in merged_vs.columns].index("SYSBP")
    assert [row[sysbp_idx] for row in merged_vs.rows] == [120, 125]

    # OID mismatch against prior_envelope raises ExportConfigurationError without clobbering vs_scoped.json or advancing ledger
    ledger_before_mismatch = json.loads(vs_single_ledger.read_text(encoding="utf-8"))
    prior_stream = ledger_before_mismatch["studies"]["S_DSJ"]["streams"]["vs_scoped_stream"]
    vs_before_mismatch = vs_single_file.read_text(encoding="utf-8")
    records[5] = Record(
        record_id=5,
        study_key="S_DSJ",
        subject_id=501,
        subject_key="SUBJ-101",
        site_id=1,
        form_id=103,
        form_key="AE",
        visit_id=600,
        date_modified="2026-03-03T10:00:00Z",
        record_data={"AETERM": "Dizziness"},
    )
    with pytest.raises(ExportConfigurationError, match="mismatches"):
        export_to_dataset_json(
            sdk,
            "S_DSJ",
            vs_single_file,
            form_whitelist=[103],
            incremental=True,
            ledger_path=vs_single_ledger,
            stream_name="vs_scoped_stream",
        )
    assert vs_single_file.read_text(encoding="utf-8") == vs_before_mismatch
    ledger_after_mismatch = json.loads(vs_single_ledger.read_text(encoding="utf-8"))
    after_stream = ledger_after_mismatch["studies"]["S_DSJ"]["streams"]["vs_scoped_stream"]
    assert after_stream["last_timestamp"] == prior_stream["last_timestamp"]
    assert after_stream["last_run_status"] == "failed"

    # Direct _merge_dataset_json_envelopes preserves integer + targetDataType on compatible string delta and widens on "UNKNOWN"
    prior_typed = DatasetJsonEnvelope(
        datasetJSONCreationDateTime="2026-03-01T00:00:00Z",
        studyOID="S_DSJ",
        metaDataVersionOID="MDV.001",
        itemGroupOID="IG.VS",
        records=1,
        name="VS",
        label="Vital Signs",
        columns=(
            DatasetJsonColumn(
                itemOID="IT.VS.recordId",
                name="recordId",
                label="Record ID",
                dataType="integer",
                keySequence=1,
            ),
            DatasetJsonColumn(
                itemOID="IT.VS.SYSBP",
                name="SYSBP",
                label="Systolic BP",
                dataType="integer",
            ),
            DatasetJsonColumn(
                itemOID="IT.VS.DOSE",
                name="DOSE",
                label="Dose",
                dataType="decimal",
                targetDataType="decimal",
            ),
        ),
        rows=((1, 120, "10.5"),),
    )
    delta_compatible = DatasetJsonEnvelope(
        datasetJSONCreationDateTime="2026-03-02T00:00:00Z",
        studyOID="S_DSJ",
        metaDataVersionOID="MDV.001",
        itemGroupOID="IG.VS",
        records=1,
        name="VS",
        label="Vital Signs",
        columns=(
            DatasetJsonColumn(
                itemOID="IT.VS.recordId",
                name="recordId",
                label="Record ID",
                dataType="integer",
                keySequence=1,
            ),
            DatasetJsonColumn(
                itemOID="IT.VS.SYSBP",
                name="SYSBP",
                label="Systolic BP",
                dataType="string",
            ),
            DatasetJsonColumn(
                itemOID="IT.VS.DOSE",
                name="DOSE",
                label="Dose",
                dataType="string",
            ),
        ),
        rows=((2, "125", "12.25"),),
    )
    merged_compat = _merge_dataset_json_envelopes(
        prior_typed,
        delta_compatible,
        voided_record_ids=set(),
        voided_sdtm_keys=set(),
    )
    compat_cols = {c.name: c for c in merged_compat.columns}
    assert compat_cols["SYSBP"].data_type == "integer"
    assert compat_cols["DOSE"].data_type == "decimal"
    assert compat_cols["DOSE"].target_data_type == "decimal"
    assert [r[1] for r in merged_compat.rows] == [120, 125]
    assert [r[2] for r in merged_compat.rows] == ["10.5", "12.25"]

    delta_unparseable = delta_compatible.model_copy(update={"rows": ((3, "UNKNOWN", "12.25"),)})
    merged_widened = _merge_dataset_json_envelopes(
        merged_compat,
        delta_unparseable,
        voided_record_ids=set(),
        voided_sdtm_keys=set(),
    )
    widened_cols = {c.name: c for c in merged_widened.columns}
    assert widened_cols["SYSBP"].data_type == "string"
    assert widened_cols["DOSE"].data_type == "decimal"
    assert [r[1] for r in merged_widened.rows] == ["120", "125", "UNKNOWN"]

    # _DatasetJsonSink.flush rejects malformed creation_datetime before writing files
    bad_dt_file = tmp_path / "bad_dt.json"
    bad_dt_sink = _DatasetJsonSink(
        sdk,
        "S_DSJ",
        bad_dt_file,
        SinkConfig(study_key="S_DSJ"),
        form_whitelist=[102],
        creation_datetime="not-a-valid-timestamp",
    )
    bad_dt_sink.write_batch([records[2]], batch_id="b-bad-dt")
    with pytest.raises(ValueError, match="ISO-8601"):
        bad_dt_sink.flush()
    assert not bad_dt_file.exists()


def test_merge_odm_archives_preserves_evidence_pools_mdvs_and_is_immutable() -> None:
    """merge_odm_archives preserves signatures, units, repeat keys, pools, and MDVs without mutating inputs."""
    from imednet.datadict import (
        DataDictionary,
        OdmAdminData,
        OdmAnnotation,
        OdmArchive,
        OdmAuditRecord,
        OdmClinicalData,
        OdmFormData,
        OdmLocation,
        OdmMetaDataVersion,
        OdmMetaDataVersionRef,
        OdmSignature,
        OdmSignatureDef,
        OdmStudyEventData,
        OdmSubjectData,
        OdmUser,
        merge_odm_archives,
    )
    from imednet.datadict.models import Form as DdForm
    from imednet.datadict.models import Metadata as DdMetadata
    from imednet.datadict.models import Variable as DdVariable

    dd_v1 = DataDictionary(
        metadata=DdMetadata(studyKey="S.MERGE"),
        forms=[
            DdForm(
                formKey="VS",
                formName="Vital Signs",
                variables=[
                    DdVariable(
                        variableName="WEIGHT",
                        label="Weight",
                        variableType="Float",
                        extraAttributes={"measurementUnits": [{"oid": "MU.KG", "name": "kg"}]},
                    )
                ],
            )
        ],
    )
    dd_v2 = DataDictionary(
        metadata=DdMetadata(studyKey="S.MERGE"),
        forms=[
            DdForm(
                formKey="VS",
                formName="Vital Signs v2",
                variables=[
                    DdVariable(variableName="WEIGHT", label="Weight", variableType="Float"),
                    DdVariable(variableName="SYSBP", label="Systolic BP", variableType="Integer"),
                ],
            )
        ],
    )

    sig_def = OdmSignatureDef(
        oid="SIGDEF.PI",
        meaning="PI Approval",
        legalReason="21 CFR Part 11",
        methodology="Electronic",
    )
    form_sig = OdmSignature(
        id="SIG.FORM.1",
        userOID="USR.PI",
        locationOID="LOC.1",
        signatureOID="SIGDEF.PI",
        dateTimeStamp="2026-02-01T12:00:00Z",
    )
    pool_sig = OdmSignature(
        id="SIG.POOL.1",
        userOID="USR.PI",
        locationOID="LOC.1",
        signatureOID="SIGDEF.PI",
        dateTimeStamp="2026-02-01T12:05:00Z",
    )
    pool_ar = OdmAuditRecord(
        id="AR.1",
        userOID="USR.PI",
        locationOID="LOC.1",
        dateTimeStamp="2026-02-01T10:00:00Z",
    )
    pool_ann = OdmAnnotation(id="ANN.1", seqNum=1, comment="Prior query")

    prior_archive = OdmArchive(
        fileOID="ODM.S.MERGE",
        creationDateTime="2026-02-01T12:00:00Z",
        metaDataVersionOID="MDV.001",
        metaDataVersionName="Protocol v1",
        dataDictionary=dd_v1,
        metaDataVersions=(
            OdmMetaDataVersion(oid="MDV.001", name="Protocol v1", dataDictionary=dd_v1),
            OdmMetaDataVersion(oid="MDV.002", name="Protocol v2", dataDictionary=dd_v2),
        ),
        adminData=(
            OdmAdminData(
                studyOID="S.MERGE",
                users=(OdmUser(oid="USR.PI", loginName="pi_user"),),
                locations=(
                    OdmLocation(
                        oid="LOC.1",
                        name="Site 1",
                        metaDataVersionRefs=(
                            OdmMetaDataVersionRef(studyOID="S.MERGE", metaDataVersionOID="MDV.001"),
                        ),
                    ),
                ),
                signatureDefs=(sig_def,),
            ),
        ),
        referenceData=(
            OdmReferenceData(
                studyOID="S.MERGE",
                metaDataVersionOID="MDV.001",
                itemGroups=(
                    OdmItemGroupData(
                        itemGroupOID="IG.REF",
                        itemGroupRepeatKey="1",
                        items=(OdmItemData(itemOID="IT.REF", value="A"),),
                    ),
                ),
                signatures=(pool_sig,),
            ),
        ),
        clinicalData=(
            OdmClinicalData(
                studyOID="S.MERGE",
                metaDataVersionOID="MDV.001",
                subjects=(
                    OdmSubjectData(
                        subjectKey="SUBJ-1",
                        siteLocationOID="LOC.1",
                        studyEvents=(
                            OdmStudyEventData(
                                studyEventOID="SE.VISIT_1",
                                studyEventRepeatKey="1",
                                forms=(
                                    OdmFormData(
                                        formOID="VS",
                                        formRepeatKey="FORM-REP-1",
                                        signature=form_sig,
                                        itemGroups=(
                                            OdmItemGroupData(
                                                itemGroupOID="IG_VS",
                                                itemGroupRepeatKey="10",
                                                items=(
                                                    OdmItemData(
                                                        itemOID="WEIGHT",
                                                        value="70",
                                                        measurementUnitOID="MU.KG",
                                                    ),
                                                ),
                                            ),
                                            OdmItemGroupData(
                                                itemGroupOID="IG_VS",
                                                itemGroupRepeatKey="11",
                                                items=(OdmItemData(itemOID="WEIGHT", value="72"),),
                                            ),
                                        ),
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
                auditRecords=(pool_ar,),
                signatures=(pool_sig,),
                annotations=(pool_ann,),
            ),
        ),
    )

    delta_ar = OdmAuditRecord(
        id="AR.2",
        userOID="USR.CRA",
        locationOID="LOC.2",
        dateTimeStamp="2026-02-02T10:00:00Z",
    )
    delta_archive = OdmArchive(
        fileOID="ODM.S.MERGE",
        creationDateTime="2026-02-02T12:00:00Z",
        metaDataVersionOID="MDV.001",
        metaDataVersionName="Protocol v1",
        dataDictionary=dd_v2,
        adminData=(
            OdmAdminData(
                studyOID="S.MERGE",
                users=(OdmUser(oid="USR.CRA", loginName="cra_user"),),
                locations=(OdmLocation(oid="LOC.2", name="Site 2"),),
            ),
        ),
        clinicalData=(
            OdmClinicalData(
                studyOID="S.MERGE",
                metaDataVersionOID="MDV.001",
                subjects=(
                    OdmSubjectData(
                        subjectKey="SUBJ-1",
                        siteLocationOID="LOC.1",
                        studyEvents=(
                            OdmStudyEventData(
                                studyEventOID="SE.VISIT_1",
                                studyEventRepeatKey="1",
                                forms=(
                                    OdmFormData(
                                        formOID="VS",
                                        formRepeatKey="FORM-REP-1",
                                        itemGroups=(
                                            OdmItemGroupData(
                                                itemGroupOID="IG_VS",
                                                itemGroupRepeatKey="12",
                                                items=(OdmItemData(itemOID="SYSBP", value="120"),),
                                            ),
                                        ),
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
                auditRecords=(pool_ar, delta_ar),
                signatures=(pool_sig,),
                annotations=(pool_ann,),
            ),
        ),
    )

    prior_snapshot = prior_archive.model_dump()
    delta_snapshot = delta_archive.model_dump()

    merged = merge_odm_archives(prior_archive, delta_archive, exclude_record_ids={"11"})

    # Inputs are never mutated
    assert prior_archive.model_dump() == prior_snapshot
    assert delta_archive.model_dump() == delta_snapshot

    # AdminData union preserves SignatureDef, prior User/Location, and adds delta User/Location
    assert [s.oid for s in merged.admin_data[0].signature_defs] == ["SIGDEF.PI"]
    assert {u.oid for u in merged.admin_data[0].users} == {"USR.PI", "USR.CRA"}
    assert {loc.oid for loc in merged.admin_data[0].locations} == {"LOC.1", "LOC.2"}

    # Historical MetaDataVersions preserved
    assert [m.oid for m in merged.metadata_versions] == ["MDV.001", "MDV.002"]

    # Clinical hierarchy preserves formRepeatKey, form Signature, MeasurementUnitOID, prunes 11, adds 12
    merged_form = merged.clinical_data[0].subjects[0].study_events[0].forms[0]
    assert merged_form.form_repeat_key == "FORM-REP-1"
    assert merged_form.signature == form_sig
    assert [ig.item_group_repeat_key for ig in merged_form.item_groups] == ["10", "12"]
    assert merged_form.item_groups[0].items[0].measurement_unit_oid == "MU.KG"

    # Pools unioned without duplicate IDs
    assert [ar.id for ar in merged.clinical_data[0].audit_records] == ["AR.1", "AR.2"]
    assert [s.id for s in merged.clinical_data[0].signatures] == ["SIG.POOL.1"]
    assert [a.id for a in merged.clinical_data[0].annotations] == ["ANN.1"]
    assert [s.id for s in merged.reference_data[0].signatures] == ["SIG.POOL.1"]


def test_merge_odm_archives_prefers_delta_metadata_pools_and_admin_updates() -> None:
    """merge_odm_archives applies delta metadata, pool replacements, and admin upserts while retaining omitted prior fields."""
    from imednet.datadict import (
        DataDictionary,
        OdmAdminData,
        OdmAnnotation,
        OdmArchive,
        OdmAuditRecord,
        OdmClinicalData,
        OdmFlag,
        OdmFormData,
        OdmLocation,
        OdmMetaDataVersionRef,
        OdmSignature,
        OdmSignatureDef,
        OdmStudyEventData,
        OdmSubjectData,
        OdmUser,
        merge_odm_archives,
    )
    from imednet.datadict.models import Form as DdForm
    from imednet.datadict.models import Metadata as DdMetadata
    from imednet.datadict.models import Variable as DdVariable

    dd = DataDictionary(
        metadata=DdMetadata(studyKey="S.DELTA"),
        forms=[
            DdForm(
                formKey="VS",
                formName="Vital Signs",
                variables=[DdVariable(variableName="WEIGHT", label="Weight", variableType="Float")],
            )
        ],
    )

    sig_old = OdmSignature(
        id="SIG.1",
        userOID="USR.PI",
        locationOID="LOC.S1",
        signatureOID="SIGDEF.PI",
        dateTimeStamp="2026-02-01T12:00:00Z",
    )
    sig_new = OdmSignature(
        id="SIG.1",
        userOID="USR.PI2",
        locationOID="LOC.S2",
        signatureOID="SIGDEF.PI",
        dateTimeStamp="2026-02-05T12:00:00Z",
    )
    ar_old = OdmAuditRecord(
        id="AR.1",
        userOID="USR.PI",
        locationOID="LOC.S1",
        dateTimeStamp="2026-02-01T10:00:00Z",
        reasonForChange="Initial entry",
    )
    ar_new = OdmAuditRecord(
        id="AR.1",
        userOID="USR.PI2",
        locationOID="LOC.S2",
        dateTimeStamp="2026-02-05T10:00:00Z",
        reasonForChange="Verified after transfer",
    )
    ann_open = OdmAnnotation(
        id="ANN_42_1",
        seqNum=1,
        comment="Weight out of range",
        sponsorOrSite="Sponsor",
        flags=(OdmFlag(flagValue="Open", flagValueCodeListOID="CL.IMEDNET_QUERY_STATUS"),),
    )
    ann_closed = OdmAnnotation(
        id="ANN_42_1",
        seqNum=1,
        comment="Confirmed by source",
        sponsorOrSite="Site",
        flags=(OdmFlag(flagValue="Closed", flagValueCodeListOID="CL.IMEDNET_QUERY_STATUS"),),
    )
    ann_unidentified_a = OdmAnnotation(id=None, seqNum=2, comment="Unidentified note A")
    ann_unidentified_b = OdmAnnotation(id=None, seqNum=3, comment="Unidentified note B")

    prior_archive = OdmArchive(
        fileOID="ODM.S.DELTA",
        creationDateTime="2026-02-01T12:00:00Z",
        metaDataVersionOID="MDV.001",
        metaDataVersionName="Protocol v1",
        dataDictionary=dd,
        adminData=(
            OdmAdminData(
                studyOID="S.DELTA",
                users=(
                    OdmUser(
                        oid="USR.PI",
                        loginName="pi_old",
                        displayName="Dr. Old",
                        email="old@example.org",
                        organization="Hospital A",
                        locationRefs=("LOC.S1",),
                        extraAttributes={"role": "PI", "legacy": "keep"},
                    ),
                ),
                locations=(
                    OdmLocation(
                        oid="LOC.S1",
                        name="Old Site Name",
                        locationType="Site",
                        metaDataVersionRefs=(
                            OdmMetaDataVersionRef(
                                studyOID="S.DELTA",
                                metaDataVersionOID="MDV.001",
                                effectiveDate="2026-01-01",
                            ),
                            OdmMetaDataVersionRef(
                                studyOID="S.DELTA",
                                metaDataVersionOID="MDV.000",
                                effectiveDate="2025-01-01",
                            ),
                        ),
                        extraAttributes={"country": "US", "active": "true"},
                    ),
                ),
                signatureDefs=(
                    OdmSignatureDef(
                        oid="SIGDEF.PI",
                        meaning="Old Meaning",
                        legalReason="Old Reason",
                        methodology="Electronic",
                        extraAttributes={"version": "1", "retained": "yes"},
                    ),
                    OdmSignatureDef(
                        oid="SIGDEF.CRA",
                        meaning="CRA Review",
                        legalReason="Monitoring",
                        methodology="Digital",
                    ),
                ),
            ),
        ),
        referenceData=(
            OdmReferenceData(
                studyOID="S.DELTA",
                metaDataVersionOID="MDV.001",
                auditRecords=(ar_old,),
                signatures=(sig_old,),
                annotations=(ann_open,),
            ),
        ),
        clinicalData=(
            OdmClinicalData(
                studyOID="S.DELTA",
                metaDataVersionOID="MDV.001",
                subjects=(
                    OdmSubjectData(
                        subjectKey="SUBJ-1",
                        transactionType="Insert",
                        investigatorUserOID="USR.PI",
                        siteLocationOID="LOC.S1",
                        signatureID="SIG.OLD",
                        auditRecord=ar_old,
                        signature=sig_old,
                        annotations=(ann_open, ann_unidentified_a),
                        studyEvents=(
                            OdmStudyEventData(
                                studyEventOID="SE.VISIT_1",
                                studyEventRepeatKey="1",
                                transactionType="Insert",
                                signatureID="SIG.OLD",
                                auditRecord=ar_old,
                                signature=sig_old,
                                annotations=(ann_open,),
                                forms=(
                                    OdmFormData(
                                        formOID="VS",
                                        formRepeatKey="1",
                                        transactionType="Insert",
                                        signatureID="SIG.OLD",
                                        auditRecord=ar_old,
                                        signature=sig_old,
                                        annotations=(ann_open,),
                                        itemGroups=(
                                            OdmItemGroupData(
                                                itemGroupOID="IG_VS",
                                                itemGroupRepeatKey="10",
                                                items=(OdmItemData(itemOID="WEIGHT", value="70"),),
                                            ),
                                        ),
                                    ),
                                ),
                            ),
                        ),
                    ),
                    OdmSubjectData(
                        subjectKey="SUBJ-2",
                        transactionType="Insert",
                        investigatorUserOID="USR.PI",
                        siteLocationOID="LOC.S1",
                        signatureID="SIG.KEEP",
                        auditRecord=ar_old,
                        signature=sig_old,
                        studyEvents=(
                            OdmStudyEventData(
                                studyEventOID="SE.VISIT_1",
                                studyEventRepeatKey="1",
                                transactionType="Insert",
                                signatureID="SIG.KEEP",
                                auditRecord=ar_old,
                                signature=sig_old,
                                forms=(
                                    OdmFormData(
                                        formOID="VS",
                                        formRepeatKey="1",
                                        transactionType="Insert",
                                        signatureID="SIG.KEEP",
                                        auditRecord=ar_old,
                                        signature=sig_old,
                                        itemGroups=(
                                            OdmItemGroupData(
                                                itemGroupOID="IG_VS",
                                                itemGroupRepeatKey="20",
                                                items=(OdmItemData(itemOID="WEIGHT", value="80"),),
                                            ),
                                        ),
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
                auditRecords=(ar_old,),
                signatures=(sig_old,),
                annotations=(ann_open, ann_unidentified_a),
            ),
        ),
    )

    delta_archive = OdmArchive(
        fileOID="ODM.S.DELTA",
        creationDateTime="2026-02-05T12:00:00Z",
        metaDataVersionOID="MDV.001",
        metaDataVersionName="Protocol v1",
        dataDictionary=dd,
        adminData=(
            OdmAdminData(
                studyOID="S.DELTA",
                users=(
                    OdmUser(
                        oid="USR.PI",
                        displayName="Dr. Updated",
                        email="updated@example.org",
                        locationRefs=("LOC.S2",),
                        extraAttributes={"role": "Lead PI"},
                    ),
                ),
                locations=(
                    OdmLocation(
                        oid="LOC.S1",
                        name="Renamed Site 1",
                        locationType="Lab",
                        metaDataVersionRefs=(
                            OdmMetaDataVersionRef(
                                studyOID="S.DELTA",
                                metaDataVersionOID="MDV.001",
                                effectiveDate="2026-02-01",
                            ),
                            OdmMetaDataVersionRef(
                                studyOID="S.DELTA",
                                metaDataVersionOID="MDV.002",
                                effectiveDate="2026-02-05",
                            ),
                        ),
                        extraAttributes={"active": "false", "region": "NA"},
                    ),
                ),
                signatureDefs=(
                    OdmSignatureDef(
                        oid="SIGDEF.PI",
                        meaning="Updated Meaning",
                        legalReason="21 CFR Part 11 Updated",
                        methodology="Digital",
                        extraAttributes={"version": "2"},
                    ),
                    OdmSignatureDef(
                        oid="SIGDEF.CRA",
                        meaning="CRA Review v2",
                        legalReason="Monitoring v2",
                        methodology=None,
                    ),
                ),
            ),
        ),
        referenceData=(
            OdmReferenceData(
                studyOID="S.DELTA",
                metaDataVersionOID="MDV.001",
                auditRecords=(ar_new,),
                signatures=(sig_new,),
                annotations=(ann_closed,),
            ),
        ),
        clinicalData=(
            OdmClinicalData(
                studyOID="S.DELTA",
                metaDataVersionOID="MDV.001",
                subjects=(
                    OdmSubjectData(
                        subjectKey="SUBJ-1",
                        transactionType="Update",
                        investigatorUserOID="USR.PI2",
                        siteLocationOID="LOC.S2",
                        signatureID="SIG.NEW",
                        auditRecord=ar_new,
                        signature=sig_new,
                        annotations=(ann_closed, ann_unidentified_a, ann_unidentified_b),
                        studyEvents=(
                            OdmStudyEventData(
                                studyEventOID="SE.VISIT_1",
                                studyEventRepeatKey="1",
                                transactionType="Update",
                                signatureID="SIG.NEW",
                                auditRecord=ar_new,
                                signature=sig_new,
                                annotations=(ann_closed,),
                                forms=(
                                    OdmFormData(
                                        formOID="VS",
                                        formRepeatKey="1",
                                        transactionType="Update",
                                        signatureID="SIG.NEW",
                                        auditRecord=ar_new,
                                        signature=sig_new,
                                        annotations=(ann_closed,),
                                        itemGroups=(
                                            OdmItemGroupData(
                                                itemGroupOID="IG_VS",
                                                itemGroupRepeatKey="10",
                                                items=(OdmItemData(itemOID="WEIGHT", value="71"),),
                                            ),
                                        ),
                                    ),
                                ),
                            ),
                        ),
                    ),
                    # Omitted (None) metadata fields must preserve populated prior values
                    OdmSubjectData(
                        subjectKey="SUBJ-2",
                        studyEvents=(
                            OdmStudyEventData(
                                studyEventOID="SE.VISIT_1",
                                studyEventRepeatKey="1",
                                forms=(
                                    OdmFormData(
                                        formOID="VS",
                                        formRepeatKey="1",
                                        itemGroups=(
                                            OdmItemGroupData(
                                                itemGroupOID="IG_VS",
                                                itemGroupRepeatKey="20",
                                                items=(OdmItemData(itemOID="WEIGHT", value="81"),),
                                            ),
                                        ),
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
                auditRecords=(ar_new,),
                signatures=(sig_new,),
                annotations=(ann_closed, ann_unidentified_a, ann_unidentified_b),
            ),
        ),
    )

    prior_snapshot = prior_archive.model_dump()
    delta_snapshot = delta_archive.model_dump()

    merged = merge_odm_archives(prior_archive, delta_archive)

    assert prior_archive.model_dump() == prior_snapshot
    assert delta_archive.model_dump() == delta_snapshot

    # Subject, StudyEvent, and Form metadata prefer non-null delta values
    subj1 = merged.clinical_data[0].subjects[0]
    assert subj1.transaction_type == "Update"
    assert subj1.investigator_user_oid == "USR.PI2"
    assert subj1.site_location_oid == "LOC.S2"
    assert subj1.signature_id == "SIG.NEW"
    assert subj1.audit_record == ar_new
    assert subj1.signature == sig_new
    assert subj1.annotations == (ann_closed, ann_unidentified_a, ann_unidentified_b)

    ev1 = subj1.study_events[0]
    assert ev1.transaction_type == "Update"
    assert ev1.signature_id == "SIG.NEW"
    assert ev1.audit_record == ar_new
    assert ev1.signature == sig_new
    assert ev1.annotations == (ann_closed,)

    form1 = ev1.forms[0]
    assert form1.transaction_type == "Update"
    assert form1.signature_id == "SIG.NEW"
    assert form1.audit_record == ar_new
    assert form1.signature == sig_new
    assert form1.annotations == (ann_closed,)
    assert form1.item_groups[0].items[0].value == "71"

    # Omitted (None) delta fields retain populated prior values
    subj2 = merged.clinical_data[0].subjects[1]
    assert subj2.transaction_type == "Insert"
    assert subj2.investigator_user_oid == "USR.PI"
    assert subj2.site_location_oid == "LOC.S1"
    assert subj2.signature_id == "SIG.KEEP"
    assert subj2.audit_record == ar_old
    assert subj2.signature == sig_old

    ev2 = subj2.study_events[0]
    assert ev2.transaction_type == "Insert"
    assert ev2.signature_id == "SIG.KEEP"
    assert ev2.audit_record == ar_old
    assert ev2.signature == sig_old

    form2 = ev2.forms[0]
    assert form2.transaction_type == "Insert"
    assert form2.signature_id == "SIG.KEEP"
    assert form2.audit_record == ar_old
    assert form2.signature == sig_old
    assert form2.item_groups[0].items[0].value == "81"

    # Clinical & Reference pools replace colliding IDs in place while deduplicating id=None by value
    assert merged.clinical_data[0].audit_records == (ar_new,)
    assert merged.clinical_data[0].signatures == (sig_new,)
    assert merged.clinical_data[0].annotations == (
        ann_closed,
        ann_unidentified_a,
        ann_unidentified_b,
    )
    assert merged.reference_data[0].audit_records == (ar_new,)
    assert merged.reference_data[0].signatures == (sig_new,)
    assert merged.reference_data[0].annotations == (ann_closed,)

    # AdminData upserts User, Location (including effective_date), and SignatureDef
    admin = merged.admin_data[0]
    user = admin.users[0]
    assert user.oid == "USR.PI"
    assert user.login_name == "pi_old"  # omitted in delta -> preserved
    assert user.organization == "Hospital A"  # omitted in delta -> preserved
    assert user.display_name == "Dr. Updated"
    assert user.email == "updated@example.org"
    assert user.location_refs == ("LOC.S1", "LOC.S2")
    assert user.extra_attributes == {"role": "Lead PI", "legacy": "keep"}

    loc = admin.locations[0]
    assert loc.oid == "LOC.S1"
    assert loc.name == "Renamed Site 1"
    assert loc.location_type == "Lab"
    assert loc.extra_attributes == {"country": "US", "active": "false", "region": "NA"}
    assert [(r.metadata_version_oid, r.effective_date) for r in loc.metadata_version_refs] == [
        ("MDV.001", "2026-02-01"),
        ("MDV.000", "2025-01-01"),
        ("MDV.002", "2026-02-05"),
    ]

    sig_def_pi = admin.signature_defs[0]
    assert sig_def_pi.meaning == "Updated Meaning"
    assert sig_def_pi.legal_reason == "21 CFR Part 11 Updated"
    assert sig_def_pi.methodology == "Digital"
    assert sig_def_pi.extra_attributes == {"version": "2", "retained": "yes"}

    sig_def_cra = admin.signature_defs[1]
    assert sig_def_cra.meaning == "CRA Review v2"
    assert sig_def_cra.legal_reason == "Monitoring v2"
    assert sig_def_cra.methodology == "Digital"  # omitted in delta -> preserved


def test_merge_odm_archives_upserts_item_groups_and_preserves_metadata() -> None:
    """merge_odm_archives upserts non-repeating and repeating item groups and retains omitted prior metadata."""
    import io

    from imednet.datadict import (
        DataDictionary,
        OdmAdminData,
        OdmAnnotation,
        OdmArchive,
        OdmAuditRecord,
        OdmClinicalData,
        OdmFormData,
        OdmLocation,
        OdmMetaDataVersionRef,
        OdmSignature,
        OdmSignatureDef,
        OdmStudyEventData,
        OdmSubjectData,
        OdmUser,
        merge_odm_archives,
        to_odm_xml,
        validate_odm_xml,
        write_odm_xml_stream,
    )
    from imednet.datadict.models import Form as DdForm
    from imednet.datadict.models import ItemGroup as DdItemGroup
    from imednet.datadict.models import Metadata as DdMetadata
    from imednet.datadict.models import Variable as DdVariable

    dd = DataDictionary(
        metadata=DdMetadata(studyKey="S.IGMERGE"),
        forms=[
            DdForm(
                formKey="DM",
                formName="Demographics",
                itemGroups=[
                    DdItemGroup(
                        oid="IG.DM",
                        name="Demographics",
                        repeating=False,
                        variables=[
                            DdVariable(variableName="AGE", label="Age", variableType="Integer"),
                        ],
                    ),
                    DdItemGroup(
                        oid="IG.AE",
                        name="Adverse Events",
                        repeating=True,
                        variables=[
                            DdVariable(variableName="AETERM", label="AE Term", variableType="Text"),
                        ],
                    ),
                    DdItemGroup(
                        oid="IG.LABREF",
                        name="Lab Reference",
                        repeating=False,
                        isReferenceData=True,
                        variables=[
                            DdVariable(
                                variableName="LABUNIT", label="Lab Unit", variableType="Text"
                            ),
                        ],
                    ),
                    DdItemGroup(
                        oid="IG.LABRNG",
                        name="Lab Ranges",
                        repeating=True,
                        isReferenceData=True,
                        variables=[
                            DdVariable(
                                variableName="LABLOW", label="Lab Low", variableType="Float"
                            ),
                        ],
                    ),
                ],
            )
        ],
    )

    ar_prior = OdmAuditRecord(
        id="AR.PRIOR",
        userOID="USR.PI",
        locationOID="LOC.S1",
        dateTimeStamp="2026-02-01T10:00:00Z",
        reasonForChange="Initial entry",
    )
    ar_delta = OdmAuditRecord(
        id="AR.DELTA",
        userOID="USR.PI",
        locationOID="LOC.S1",
        dateTimeStamp="2026-02-05T10:00:00Z",
        reasonForChange="Delta correction",
    )
    sig_prior = OdmSignature(
        id="SIG.PRIOR",
        userOID="USR.PI",
        locationOID="LOC.S1",
        signatureOID="SIGDEF.PI",
        dateTimeStamp="2026-02-01T12:00:00Z",
    )
    sig_delta = OdmSignature(
        id="SIG.DELTA",
        userOID="USR.PI",
        locationOID="LOC.S1",
        signatureOID="SIGDEF.PI",
        dateTimeStamp="2026-02-05T12:00:00Z",
    )
    ann_prior_dm = OdmAnnotation(id="ANN.DM.1", seqNum=1, comment="Prior DM note")
    ann_delta_dm = OdmAnnotation(id="ANN.DM.2", seqNum=1, comment="Delta DM note")
    ann_prior_ref = OdmAnnotation(id="ANN.REF.1", seqNum=1, comment="Prior Ref note")
    ann_delta_ref = OdmAnnotation(id="ANN.REF.2", seqNum=1, comment="Delta Ref note")

    admin_data = (
        OdmAdminData(
            studyOID="S.IGMERGE",
            users=(OdmUser(oid="USR.PI", loginName="pi_user"),),
            locations=(
                OdmLocation(
                    oid="LOC.S1",
                    name="Site 1",
                    locationType="Site",
                    metaDataVersionRefs=(
                        OdmMetaDataVersionRef(
                            studyOID="S.IGMERGE",
                            metaDataVersionOID="MDV.001",
                            effectiveDate="2026-01-01",
                        ),
                    ),
                ),
            ),
            signatureDefs=(
                OdmSignatureDef(
                    oid="SIGDEF.PI",
                    meaning="PI Approval",
                    legalReason="21 CFR Part 11",
                    methodology="Electronic",
                ),
            ),
        ),
    )

    prior_archive = OdmArchive(
        fileOID="ODM.S.IGMERGE",
        creationDateTime="2026-02-01T12:00:00Z",
        metaDataVersionOID="MDV.001",
        metaDataVersionName="Protocol v1",
        dataDictionary=dd,
        adminData=admin_data,
        referenceData=(
            OdmReferenceData(
                studyOID="S.IGMERGE",
                metaDataVersionOID="MDV.001",
                itemGroups=(
                    OdmItemGroupData(
                        itemGroupOID="IG.LABREF",
                        itemGroupRepeatKey=None,
                        transactionType="Insert",
                        signatureID="SIG.PRIOR",
                        auditRecord=ar_prior,
                        signature=sig_prior,
                        annotations=(ann_prior_ref,),
                        items=(OdmItemData(itemOID="LABUNIT", value="mg/dL"),),
                    ),
                    OdmItemGroupData(
                        itemGroupOID="IG.LABRNG",
                        itemGroupRepeatKey="1",
                        transactionType="Insert",
                        signatureID="SIG.PRIOR",
                        auditRecord=ar_prior,
                        signature=sig_prior,
                        items=(OdmItemData(itemOID="LABLOW", value="3.5"),),
                    ),
                ),
            ),
        ),
        clinicalData=(
            OdmClinicalData(
                studyOID="S.IGMERGE",
                metaDataVersionOID="MDV.001",
                subjects=(
                    OdmSubjectData(
                        subjectKey="SUBJ-1",
                        siteLocationOID="LOC.S1",
                        studyEvents=(
                            OdmStudyEventData(
                                studyEventOID="SE.VISIT_1",
                                forms=(
                                    OdmFormData(
                                        formOID="DM",
                                        itemGroups=(
                                            OdmItemGroupData(
                                                itemGroupOID="IG.DM",
                                                itemGroupRepeatKey=None,
                                                transactionType="Insert",
                                                signatureID="SIG.PRIOR",
                                                auditRecord=ar_prior,
                                                signature=sig_prior,
                                                annotations=(ann_prior_dm,),
                                                items=(OdmItemData(itemOID="AGE", value="42"),),
                                            ),
                                            OdmItemGroupData(
                                                itemGroupOID="IG.AE",
                                                itemGroupRepeatKey="1",
                                                transactionType="Insert",
                                                signatureID="SIG.PRIOR",
                                                auditRecord=ar_prior,
                                                signature=sig_prior,
                                                items=(
                                                    OdmItemData(itemOID="AETERM", value="Headache"),
                                                ),
                                            ),
                                            OdmItemGroupData(
                                                itemGroupOID="IG.AE",
                                                itemGroupRepeatKey="2",
                                                transactionType="Insert",
                                                signatureID="SIG.PRIOR",
                                                auditRecord=ar_prior,
                                                signature=sig_prior,
                                                items=(
                                                    OdmItemData(itemOID="AETERM", value="Fatigue"),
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

    delta_archive = OdmArchive(
        fileOID="ODM.S.IGMERGE",
        creationDateTime="2026-02-05T12:00:00Z",
        metaDataVersionOID="MDV.001",
        metaDataVersionName="Protocol v1",
        dataDictionary=dd,
        adminData=admin_data,
        referenceData=(
            OdmReferenceData(
                studyOID="S.IGMERGE",
                metaDataVersionOID="MDV.001",
                itemGroups=(
                    OdmItemGroupData(
                        itemGroupOID="IG.LABREF",
                        itemGroupRepeatKey=None,
                        annotations=(ann_delta_ref,),
                        items=(OdmItemData(itemOID="LABUNIT", value="mmol/L"),),
                    ),
                    OdmItemGroupData(
                        itemGroupOID="IG.LABRNG",
                        itemGroupRepeatKey="1",
                        items=(OdmItemData(itemOID="LABLOW", value="3.8"),),
                    ),
                ),
            ),
        ),
        clinicalData=(
            OdmClinicalData(
                studyOID="S.IGMERGE",
                metaDataVersionOID="MDV.001",
                subjects=(
                    OdmSubjectData(
                        subjectKey="SUBJ-1",
                        siteLocationOID="LOC.S1",
                        studyEvents=(
                            OdmStudyEventData(
                                studyEventOID="SE.VISIT_1",
                                forms=(
                                    OdmFormData(
                                        formOID="DM",
                                        itemGroups=(
                                            OdmItemGroupData(
                                                itemGroupOID="IG.DM",
                                                itemGroupRepeatKey=None,
                                                annotations=(ann_delta_dm,),
                                                items=(OdmItemData(itemOID="AGE", value="43"),),
                                            ),
                                            OdmItemGroupData(
                                                itemGroupOID="IG.AE",
                                                itemGroupRepeatKey="1",
                                                items=(
                                                    OdmItemData(itemOID="AETERM", value="Migraine"),
                                                ),
                                            ),
                                            OdmItemGroupData(
                                                itemGroupOID="IG.AE",
                                                itemGroupRepeatKey="2",
                                                transactionType="Update",
                                                signatureID="SIG.DELTA",
                                                auditRecord=ar_delta,
                                                signature=sig_delta,
                                                items=(
                                                    OdmItemData(itemOID="AETERM", value="Nausea"),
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

    prior_snapshot = prior_archive.model_dump()
    delta_snapshot = delta_archive.model_dump()

    merged = merge_odm_archives(prior_archive, delta_archive)

    assert prior_archive.model_dump() == prior_snapshot
    assert delta_archive.model_dump() == delta_snapshot

    clin_igs = merged.clinical_data[0].subjects[0].study_events[0].forms[0].item_groups
    assert [(ig.item_group_oid, ig.item_group_repeat_key) for ig in clin_igs] == [
        ("IG.DM", None),
        ("IG.AE", "1"),
        ("IG.AE", "2"),
    ]

    # Non-repeating clinical group upserted in place and retains omitted prior metadata
    dm_ig = clin_igs[0]
    assert dm_ig.items[0].value == "43"
    assert dm_ig.transaction_type == "Insert"
    assert dm_ig.signature_id == "SIG.PRIOR"
    assert dm_ig.audit_record == ar_prior
    assert dm_ig.signature == sig_prior
    assert [(a.id, a.seq_num) for a in dm_ig.annotations] == [("ANN.DM.1", 1), ("ANN.DM.2", 2)]

    # Repeating clinical group preserves omitted prior metadata
    ae1_ig = clin_igs[1]
    assert ae1_ig.items[0].value == "Migraine"
    assert ae1_ig.transaction_type == "Insert"
    assert ae1_ig.signature_id == "SIG.PRIOR"
    assert ae1_ig.audit_record == ar_prior
    assert ae1_ig.signature == sig_prior

    # Repeating clinical group prefers explicit delta metadata
    ae2_ig = clin_igs[2]
    assert ae2_ig.items[0].value == "Nausea"
    assert ae2_ig.transaction_type == "Update"
    assert ae2_ig.signature_id == "SIG.DELTA"
    assert ae2_ig.audit_record == ar_delta
    assert ae2_ig.signature == sig_delta

    # Non-repeating and repeating reference groups upserted in place and retain omitted prior metadata
    ref_igs = merged.reference_data[0].item_groups
    assert [(ig.item_group_oid, ig.item_group_repeat_key) for ig in ref_igs] == [
        ("IG.LABREF", None),
        ("IG.LABRNG", "1"),
    ]
    labref_ig = ref_igs[0]
    assert labref_ig.items[0].value == "mmol/L"
    assert labref_ig.transaction_type == "Insert"
    assert labref_ig.signature_id == "SIG.PRIOR"
    assert labref_ig.audit_record == ar_prior
    assert labref_ig.signature == sig_prior
    assert [(a.id, a.seq_num) for a in labref_ig.annotations] == [
        ("ANN.REF.1", 1),
        ("ANN.REF.2", 2),
    ]

    labrng_ig = ref_igs[1]
    assert labrng_ig.items[0].value == "3.8"
    assert labrng_ig.transaction_type == "Insert"
    assert labrng_ig.signature_id == "SIG.PRIOR"
    assert labrng_ig.audit_record == ar_prior
    assert labrng_ig.signature == sig_prior

    # Serialized XML (in-memory and streaming) is schema-valid
    xml_text = to_odm_xml(merged)
    assert validate_odm_xml(xml_text) == []
    buf = io.StringIO()
    write_odm_xml_stream(merged, buf)
    assert validate_odm_xml(buf.getvalue()) == []


def test_merge_odm_archives_renumbers_annotation_seqnum_and_preserves_ids_and_phi_masking() -> None:
    """merge_odm_archives assigns unique 1-based SeqNum per container while preserving IDs and PHI masking."""
    import io

    from imednet.datadict import (
        DataDictionary,
        OdmAnnotation,
        OdmArchive,
        OdmClinicalData,
        OdmFormData,
        OdmStudyEventData,
        OdmSubjectData,
        build_odm_archive,
        merge_odm_archives,
        to_odm_xml,
        validate_odm_xml,
        write_odm_xml_stream,
    )
    from imednet.datadict.models import Form as DdForm
    from imednet.datadict.models import Metadata as DdMetadata
    from imednet.datadict.models import Variable as DdVariable
    from imednet.models.queries import Query, QueryComment, QueryStatus

    # 1. Verify sequential 1-based SeqNum renumbering across ClinicalData, ReferenceData,
    #    SubjectData, StudyEventData, FormData, and ItemGroupData, with id=None deduplication.
    dd = DataDictionary(
        metadata=DdMetadata(studyKey="S.SEQ"),
        forms=[
            DdForm(
                formKey="VS",
                formName="Vital Signs",
                variables=[DdVariable(variableName="WEIGHT", label="Weight", variableType="Float")],
            )
        ],
    )
    unid_dup = OdmAnnotation(id=None, seqNum=2, comment="Shared unidentified note")
    unid_new = OdmAnnotation(id=None, seqNum=2, comment="New unidentified note")

    prior_manual = OdmArchive(
        fileOID="ODM.S.SEQ",
        creationDateTime="2026-02-01T12:00:00Z",
        metaDataVersionOID="MDV.001",
        dataDictionary=dd,
        referenceData=(
            OdmReferenceData(
                studyOID="S.SEQ",
                metaDataVersionOID="MDV.001",
                annotations=(
                    OdmAnnotation(id="ANN.REF.1", seqNum=1, comment="Ref prior"),
                    unid_dup,
                ),
            ),
        ),
        clinicalData=(
            OdmClinicalData(
                studyOID="S.SEQ",
                metaDataVersionOID="MDV.001",
                annotations=(
                    OdmAnnotation(id="ANN.CLIN.1", seqNum=1, comment="Clin prior"),
                    unid_dup,
                ),
                subjects=(
                    OdmSubjectData(
                        subjectKey="SUBJ-1",
                        annotations=(
                            OdmAnnotation(id="ANN.SUBJ.1", seqNum=1, comment="Subj prior"),
                        ),
                        studyEvents=(
                            OdmStudyEventData(
                                studyEventOID="SE.V1",
                                annotations=(
                                    OdmAnnotation(id="ANN.SE.1", seqNum=1, comment="SE prior"),
                                ),
                                forms=(
                                    OdmFormData(
                                        formOID="VS",
                                        annotations=(
                                            OdmAnnotation(
                                                id="ANN.FORM.1", seqNum=1, comment="Form prior"
                                            ),
                                        ),
                                        itemGroups=(
                                            OdmItemGroupData(
                                                itemGroupOID="IG.VS",
                                                annotations=(
                                                    OdmAnnotation(
                                                        id="ANN.IG.1", seqNum=1, comment="IG prior"
                                                    ),
                                                ),
                                                items=(
                                                    OdmItemData(
                                                        itemOID="WEIGHT",
                                                        value="70",
                                                        annotationID="ANN.CLIN.1",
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
        ),
    )

    delta_manual = OdmArchive(
        fileOID="ODM.S.SEQ",
        creationDateTime="2026-02-05T12:00:00Z",
        metaDataVersionOID="MDV.001",
        dataDictionary=dd,
        referenceData=(
            OdmReferenceData(
                studyOID="S.SEQ",
                metaDataVersionOID="MDV.001",
                annotations=(
                    OdmAnnotation(id="ANN.REF.2", seqNum=1, comment="Ref delta"),
                    unid_dup,
                    unid_new,
                ),
            ),
        ),
        clinicalData=(
            OdmClinicalData(
                studyOID="S.SEQ",
                metaDataVersionOID="MDV.001",
                annotations=(
                    OdmAnnotation(id="ANN.CLIN.2", seqNum=1, comment="Clin delta"),
                    unid_dup,
                    unid_new,
                ),
                subjects=(
                    OdmSubjectData(
                        subjectKey="SUBJ-1",
                        annotations=(
                            OdmAnnotation(id="ANN.SUBJ.2", seqNum=1, comment="Subj delta"),
                        ),
                        studyEvents=(
                            OdmStudyEventData(
                                studyEventOID="SE.V1",
                                annotations=(
                                    OdmAnnotation(id="ANN.SE.2", seqNum=1, comment="SE delta"),
                                ),
                                forms=(
                                    OdmFormData(
                                        formOID="VS",
                                        annotations=(
                                            OdmAnnotation(
                                                id="ANN.FORM.2", seqNum=1, comment="Form delta"
                                            ),
                                        ),
                                        itemGroups=(
                                            OdmItemGroupData(
                                                itemGroupOID="IG.VS",
                                                annotations=(
                                                    OdmAnnotation(
                                                        id="ANN.IG.2", seqNum=1, comment="IG delta"
                                                    ),
                                                ),
                                                items=(
                                                    OdmItemData(
                                                        itemOID="WEIGHT",
                                                        value="71",
                                                        annotationID="ANN.CLIN.2",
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
        ),
    )

    merged_manual = merge_odm_archives(prior_manual, delta_manual)

    assert [(a.id, a.seq_num) for a in merged_manual.clinical_data[0].annotations] == [
        ("ANN.CLIN.1", 1),
        (None, 2),
        ("ANN.CLIN.2", 3),
        (None, 4),
    ]
    assert [(a.id, a.seq_num) for a in merged_manual.reference_data[0].annotations] == [
        ("ANN.REF.1", 1),
        (None, 2),
        ("ANN.REF.2", 3),
        (None, 4),
    ]
    subj = merged_manual.clinical_data[0].subjects[0]
    ev = subj.study_events[0]
    form = ev.forms[0]
    ig = form.item_groups[0]
    assert [(a.id, a.seq_num) for a in subj.annotations] == [("ANN.SUBJ.1", 1), ("ANN.SUBJ.2", 2)]
    assert [(a.id, a.seq_num) for a in ev.annotations] == [("ANN.SE.1", 1), ("ANN.SE.2", 2)]
    assert [(a.id, a.seq_num) for a in form.annotations] == [("ANN.FORM.1", 1), ("ANN.FORM.2", 2)]
    assert [(a.id, a.seq_num) for a in ig.annotations] == [("ANN.IG.1", 1), ("ANN.IG.2", 2)]
    assert ig.items[0].annotation_id == "ANN.CLIN.2"
    assert validate_odm_xml(to_odm_xml(merged_manual)) == []

    # 2. Verify end-to-end build_odm_archive + merge_odm_archives renumbering and PHI masking parity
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

    prior_built = build_odm_archive(
        "S_SEQ_PHI",
        forms=forms,
        variables=variables,
        subjects=subjects,
        records=[
            Record(
                study_key="S_SEQ_PHI",
                record_id=10,
                subject_key="SUBJ-01",
                site_id=1,
                form_id=1,
                form_key="DM",
                record_data={"Q01": "Jane Doe"},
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
                    QueryComment(sequence=1, comment="First comment Jane Doe"),
                    QueryComment(sequence=2, comment="Second comment Jane Doe"),
                ],
            )
        ],
        mask_phi=False,
    )
    delta_built = build_odm_archive(
        "S_SEQ_PHI",
        forms=forms,
        variables=variables,
        subjects=subjects,
        records=[
            Record(
                study_key="S_SEQ_PHI",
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

    merged_built = merge_odm_archives(prior_built, delta_built)
    assert [(a.id, a.seq_num) for a in merged_built.clinical_data[0].annotations] == [
        ("ANN_500_1", 1),
        ("ANN_500_2", 2),
        ("ANN_600_1", 3),
    ]

    masked_xml = to_odm_xml(merged_built, mask_phi=True)
    assert validate_odm_xml(masked_xml) == []
    assert "Jane Doe" not in masked_xml
    assert "Routine protocol check passed" in masked_xml

    stream_buf = io.StringIO()
    write_odm_xml_stream(merged_built, stream_buf, mask_phi=True)
    stream_xml = stream_buf.getvalue()
    assert validate_odm_xml(stream_xml) == []
    assert "Jane Doe" not in stream_xml
    assert "Routine protocol check passed" in stream_xml


def test_incremental_export_to_odm_preserves_signatures_repeat_keys_units_and_multi_mdv(
    tmp_path: Path,
) -> None:
    """Incremental export_to_odm preserves SignatureDef, form Signature, FormRepeatKey, MeasurementUnitOID, and 2 MetaDataVersions with 0 XSD errors."""
    odm_file = tmp_path / "regulatory_archive.odm.xml"
    ledger_path = tmp_path / "reg_ledger.json"

    # Seed an existing ODM 1.3.2 archive on disk with all five regulatory features
    odm_file.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3" ODMVersion="1.3.2" '
        'FileType="Snapshot" FileOID="ODM.REG.01" CreationDateTime="2026-02-01T12:00:00Z">\n'
        '  <Study OID="CDISC_STUDY">\n'
        "    <GlobalVariables>\n"
        "      <StudyName>CDISC_STUDY</StudyName>\n"
        "      <StudyDescription>Regulatory Archive</StudyDescription>\n"
        "      <ProtocolName>CDISC_STUDY</ProtocolName>\n"
        "    </GlobalVariables>\n"
        "    <BasicDefinitions>\n"
        '      <MeasurementUnit OID="MU.KG" Name="Kilograms">\n'
        '        <Symbol><TranslatedText xml:lang="en">kg</TranslatedText></Symbol>\n'
        "      </MeasurementUnit>\n"
        "    </BasicDefinitions>\n"
        '    <MetaDataVersion OID="MDV.001" Name="Protocol v1">\n'
        "      <Protocol>\n"
        '        <StudyEventRef StudyEventOID="SE.Visit_1" OrderNumber="1" Mandatory="No"/>\n'
        "      </Protocol>\n"
        '      <StudyEventDef OID="SE.Visit_1" Name="Visit 1" Repeating="Yes" Type="Scheduled">\n'
        '        <FormRef FormOID="VS" OrderNumber="1" Mandatory="No"/>\n'
        "      </StudyEventDef>\n"
        '      <FormDef OID="VS" Name="Vital Signs" Repeating="Yes">\n'
        '        <ItemGroupRef ItemGroupOID="IG_VS" OrderNumber="1" Mandatory="No"/>\n'
        "      </FormDef>\n"
        '      <ItemGroupDef OID="IG_VS" Name="Vital Signs" Repeating="Yes">\n'
        '        <ItemRef ItemOID="SYSBP" OrderNumber="1" Mandatory="No"/>\n'
        '        <ItemRef ItemOID="WEIGHT" OrderNumber="2" Mandatory="No"/>\n'
        "      </ItemGroupDef>\n"
        '      <ItemDef OID="SYSBP" Name="SYSBP" DataType="integer">\n'
        '        <Question><TranslatedText xml:lang="en">Systolic BP</TranslatedText></Question>\n'
        "      </ItemDef>\n"
        '      <ItemDef OID="WEIGHT" Name="WEIGHT" DataType="float">\n'
        '        <Question><TranslatedText xml:lang="en">Weight</TranslatedText></Question>\n'
        '        <MeasurementUnitRef MeasurementUnitOID="MU.KG"/>\n'
        "      </ItemDef>\n"
        "    </MetaDataVersion>\n"
        '    <MetaDataVersion OID="MDV.002" Name="Protocol v2">\n'
        '      <Include StudyOID="CDISC_STUDY" MetaDataVersionOID="MDV.001"/>\n'
        "    </MetaDataVersion>\n"
        "  </Study>\n"
        '  <AdminData StudyOID="CDISC_STUDY">\n'
        '    <User OID="USR.PI" UserType="Investigator">\n'
        "      <LoginName>pi_user</LoginName>\n"
        "    </User>\n"
        '    <Location OID="LOC.1" Name="Site Alpha" LocationType="Site">\n'
        '      <MetaDataVersionRef StudyOID="CDISC_STUDY" MetaDataVersionOID="MDV.001" EffectiveDate="2026-01-01"/>\n'
        "    </Location>\n"
        '    <SignatureDef OID="SIGDEF.PI" Methodology="Electronic">\n'
        "      <Meaning>PI Sign-off</Meaning>\n"
        "      <LegalReason>21 CFR Part 11 Electronic Signature</LegalReason>\n"
        "    </SignatureDef>\n"
        "  </AdminData>\n"
        '  <ClinicalData StudyOID="CDISC_STUDY" MetaDataVersionOID="MDV.001">\n'
        '    <SubjectData SubjectKey="SUBJ-100">\n'
        '      <SiteRef LocationOID="LOC.1"/>\n'
        '      <StudyEventData StudyEventOID="SE.Visit_1" StudyEventRepeatKey="600">\n'
        '        <FormData FormOID="VS" FormRepeatKey="FORM-REP-1">\n'
        "          <Signature>\n"
        '            <UserRef UserOID="USR.PI"/>\n'
        '            <LocationRef LocationOID="LOC.1"/>\n'
        '            <SignatureRef SignatureOID="SIGDEF.PI"/>\n'
        "            <DateTimeStamp>2026-02-01T12:00:00Z</DateTimeStamp>\n"
        "          </Signature>\n"
        '          <ItemGroupData ItemGroupOID="IG_VS" ItemGroupRepeatKey="1">\n'
        '            <ItemData ItemOID="WEIGHT" Value="70.5">\n'
        '              <MeasurementUnitRef MeasurementUnitOID="MU.KG"/>\n'
        "            </ItemData>\n"
        "          </ItemGroupData>\n"
        "        </FormData>\n"
        "      </StudyEventData>\n"
        "    </SubjectData>\n"
        "  </ClinicalData>\n"
        "</ODM>\n",
        encoding="utf-8",
    )
    assert validate_odm_xml(odm_file) == []

    # Incremental export adds new Record 2 while Record 1 is not re-fetched
    records: dict[int, Record] = {
        2: Record(
            record_id=2,
            study_key="CDISC_STUDY",
            subject_id=500,
            subject_key="SUBJ-100",
            site_id=1,
            form_id=102,
            form_key="VS",
            visit_id=600,
            interval_id=201,
            interval_name="Visit 1",
            date_modified="2026-02-03T10:00:00Z",
            record_data={"SYSBP": 122},
        )
    }
    sdk = _build_stateful_cdisc_sdk(records)

    export_to_odm(
        sdk,
        "CDISC_STUDY",
        odm_file,
        incremental=True,
        ledger_path=ledger_path,
        stream_name="reg_stream",
        creation_datetime="2026-02-04T00:00:00Z",
    )

    assert validate_odm_xml(odm_file) == []
    merged = load_odm_archive(odm_file, strict=True)

    # 1. SignatureDef retained
    sig_defs = [sd for ad in merged.admin_data for sd in ad.signature_defs]
    assert len(sig_defs) == 1
    assert sig_defs[0].oid == "SIGDEF.PI"

    # 2. Both MetaDataVersions retained
    assert [m.oid for m in merged.metadata_versions] == ["MDV.001", "MDV.002"]

    # 3. FormRepeatKey, Form Signature, and MeasurementUnitOID retained on prior form
    se = merged.clinical_data[0].subjects[0].study_events[0]
    signed_form = next(f for f in se.forms if f.form_repeat_key == "FORM-REP-1")
    assert signed_form.signature is not None
    assert signed_form.signature.signature_oid == "SIGDEF.PI"
    weight_item = signed_form.item_groups[0].items[0]
    assert weight_item.item_oid == "WEIGHT"
    assert weight_item.value == "70.5"
    assert weight_item.measurement_unit_oid == "MU.KG"

    # 4. New record 2 was merged cleanly
    new_form = next(f for f in se.forms if f.form_repeat_key is None)
    assert new_form.item_groups[0].item_group_repeat_key == "2"
    assert new_form.item_groups[0].items[0].value == "122"


def test_incremental_export_to_odm_enrichment_runs_only_on_new_records(
    tmp_path: Path,
) -> None:
    """Incremental export_to_odm runs enrichment once on new records and never re-enriches prior rows."""

    class _TaggingPipeline:
        def __init__(self) -> None:
            self.seen_values: list[Any] = []

        def process(self, record: dict[str, Any]) -> dict[str, Any]:
            self.seen_values.append(record.get("SEX"))
            return {k: f"{v}_TAG" if v is not None else None for k, v in record.items()}

    records: dict[int, Record] = {
        1: Record(
            record_id=1,
            study_key="CDISC_STUDY",
            subject_id=500,
            subject_key="SUBJ-100",
            site_id=1,
            form_id=101,
            form_key="DM",
            date_modified="2026-01-15T10:00:00Z",
            record_data={"SEX": "70"},
        ),
        2: Record(
            record_id=2,
            study_key="CDISC_STUDY",
            subject_id=500,
            subject_key="SUBJ-100",
            site_id=1,
            form_id=101,
            form_key="DM",
            date_modified="2026-02-01T10:00:00Z",
            record_data={"SEX": "75"},
        ),
    }
    sdk = _build_stateful_cdisc_sdk(records)
    odm_file = tmp_path / "enriched_inc.odm.xml"
    ledger_path = tmp_path / "enriched_ledger.json"

    # Run 1: initial sync tags records 1 and 2, advancing watermark to 2026-02-01T10:00:00Z
    pipe_run1 = _TaggingPipeline()
    export_to_odm(
        sdk,
        "CDISC_STUDY",
        odm_file,
        incremental=True,
        ledger_path=ledger_path,
        stream_name="enrich_stream",
        enrichment_pipeline=pipe_run1,
    )
    assert sorted(pipe_run1.seen_values) == ["70", "75"]
    assert validate_odm_xml(odm_file) == []

    # Run 2: add record 3 after watermark; untouched record 1 ("70_TAG") is never re-enriched
    records[3] = Record(
        record_id=3,
        study_key="CDISC_STUDY",
        subject_id=500,
        subject_key="SUBJ-100",
        site_id=1,
        form_id=101,
        form_key="DM",
        date_modified="2026-02-05T10:00:00Z",
        record_data={"SEX": "80"},
    )
    pipe_run2 = _TaggingPipeline()
    export_to_odm(
        sdk,
        "CDISC_STUDY",
        odm_file,
        incremental=True,
        ledger_path=ledger_path,
        stream_name="enrich_stream",
        enrichment_pipeline=pipe_run2,
    )
    assert "70" not in pipe_run2.seen_values
    assert "70_TAG" not in pipe_run2.seen_values
    assert "80" in pipe_run2.seen_values
    assert validate_odm_xml(odm_file) == []

    arch = load_odm_archive(odm_file, strict=True)
    dm_igs = arch.clinical_data[0].subjects[0].study_events[0].forms[0].item_groups
    by_rec = {ig.item_group_repeat_key: {i.item_oid: i.value for i in ig.items} for ig in dm_igs}
    assert by_rec["1"]["SEX"] == "70_TAG"
    assert by_rec["2"]["SEX"] == "75_TAG"
    assert by_rec["3"]["SEX"] == "80_TAG"


def test_odm_sink_reconcile_deleted_prunes_only_voided_record_preserving_siblings_and_signatures(
    tmp_path: Path,
) -> None:
    """Voiding a record via _OdmArchiveSink.reconcile_deleted removes only that ItemGroupData and preserves siblings and signatures."""
    from imednet.integrations.cdisc_export import _OdmArchiveSink

    odm_file = tmp_path / "void_sibling.odm.xml"
    odm_file.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<ODM xmlns="http://www.cdisc.org/ns/odm/v1.3" ODMVersion="1.3.2" '
        'FileType="Snapshot" FileOID="ODM.VOID.01" CreationDateTime="2026-02-01T12:00:00Z">\n'
        '  <Study OID="CDISC_STUDY">\n'
        "    <GlobalVariables>\n"
        "      <StudyName>CDISC_STUDY</StudyName>\n"
        "      <StudyDescription>Void Test</StudyDescription>\n"
        "      <ProtocolName>CDISC_STUDY</ProtocolName>\n"
        "    </GlobalVariables>\n"
        '    <MetaDataVersion OID="MDV.001" Name="v1">\n'
        "      <Protocol>\n"
        '        <StudyEventRef StudyEventOID="SE.Visit_1" OrderNumber="1" Mandatory="No"/>\n'
        "      </Protocol>\n"
        '      <StudyEventDef OID="SE.Visit_1" Name="Visit 1" Repeating="Yes" Type="Scheduled">\n'
        '        <FormRef FormOID="VS" OrderNumber="1" Mandatory="No"/>\n'
        "      </StudyEventDef>\n"
        '      <FormDef OID="VS" Name="Vital Signs" Repeating="Yes">\n'
        '        <ItemGroupRef ItemGroupOID="IG_VS" OrderNumber="1" Mandatory="No"/>\n'
        "      </FormDef>\n"
        '      <ItemGroupDef OID="IG_VS" Name="Vital Signs" Repeating="Yes">\n'
        '        <ItemRef ItemOID="SYSBP" OrderNumber="1" Mandatory="No"/>\n'
        "      </ItemGroupDef>\n"
        '      <ItemDef OID="SYSBP" Name="SYSBP" DataType="integer"/>\n'
        "    </MetaDataVersion>\n"
        "  </Study>\n"
        '  <AdminData StudyOID="CDISC_STUDY">\n'
        '    <User OID="USR.PI" UserType="Investigator"><LoginName>pi</LoginName></User>\n'
        '    <Location OID="LOC.1" Name="Site 1" LocationType="Site">\n'
        '      <MetaDataVersionRef StudyOID="CDISC_STUDY" MetaDataVersionOID="MDV.001" EffectiveDate="2026-01-01"/>\n'
        "    </Location>\n"
        '    <SignatureDef OID="SIGDEF.PI" Methodology="Electronic">\n'
        "      <Meaning>Approval</Meaning>\n"
        "      <LegalReason>21 CFR Part 11</LegalReason>\n"
        "    </SignatureDef>\n"
        "  </AdminData>\n"
        '  <ClinicalData StudyOID="CDISC_STUDY" MetaDataVersionOID="MDV.001">\n'
        '    <SubjectData SubjectKey="SUBJ-100">\n'
        '      <SiteRef LocationOID="LOC.1"/>\n'
        '      <StudyEventData StudyEventOID="SE.Visit_1" StudyEventRepeatKey="600">\n'
        '        <FormData FormOID="VS" FormRepeatKey="FORM-REP-1">\n'
        "          <Signature>\n"
        '            <UserRef UserOID="USR.PI"/>\n'
        '            <LocationRef LocationOID="LOC.1"/>\n'
        '            <SignatureRef SignatureOID="SIGDEF.PI"/>\n'
        "            <DateTimeStamp>2026-02-01T12:00:00Z</DateTimeStamp>\n"
        "          </Signature>\n"
        '          <ItemGroupData ItemGroupOID="IG_VS" ItemGroupRepeatKey="101">\n'
        '            <ItemData ItemOID="SYSBP" Value="118"/>\n'
        "          </ItemGroupData>\n"
        '          <ItemGroupData ItemGroupOID="IG_VS" ItemGroupRepeatKey="102">\n'
        '            <ItemData ItemOID="SYSBP" Value="124"/>\n'
        "          </ItemGroupData>\n"
        "        </FormData>\n"
        "      </StudyEventData>\n"
        "    </SubjectData>\n"
        "  </ClinicalData>\n"
        "</ODM>\n",
        encoding="utf-8",
    )
    assert validate_odm_xml(odm_file) == []

    sdk = _build_stateful_cdisc_sdk({})
    sink = _OdmArchiveSink(
        sdk,
        "CDISC_STUDY",
        odm_file,
        SinkConfig(study_key="CDISC_STUDY", idempotent=True),
    )
    sink.reconcile_deleted([{"record_id": 102, "deleted": True}], batch_id="void-1")
    sink.flush()

    assert validate_odm_xml(odm_file) == []
    arch = load_odm_archive(odm_file, strict=True)
    form = arch.clinical_data[0].subjects[0].study_events[0].forms[0]
    assert form.form_repeat_key == "FORM-REP-1"
    assert form.signature is not None
    assert form.signature.signature_oid == "SIGDEF.PI"
    assert [ig.item_group_repeat_key for ig in form.item_groups] == ["101"]
    assert form.item_groups[0].items[0].value == "118"


def test_dataset_json_sink_file_oid_override_skips_row_revalidation(tmp_path: Path) -> None:
    """_DatasetJsonSink.flush preserves file_oid override without re-scanning rows in to_dataset_json."""
    from imednet.datadict import cdisc_builders as cb
    from imednet.integrations.cdisc_export import _DatasetJsonSink

    forms = [Form(form_id=10, form_key="VS", form_name="Vital Signs", form_type="Standard")]
    variables = [
        Variable(
            variable_id=101,
            variable_name="SYSBP",
            label="Systolic BP",
            variable_type="Number",
            form_id=10,
            form_key="VS",
        )
    ]
    records = [
        {
            "record_id": 1,
            "form_id": 10,
            "form_key": "VS",
            "subject_key": "SUBJ-001",
            "record_data": {"SYSBP": 120},
        }
    ]
    sdk = _build_stateful_cdisc_sdk({})
    sdk.forms.list.return_value = forms
    sdk.get_forms.return_value = forms
    sdk.variables.list.return_value = variables
    sdk.get_variables.return_value = variables
    sdk.visits.list.return_value = []

    out_file = tmp_path / "vs_custom_oid.json"
    sink = _DatasetJsonSink(
        sdk,
        "CDISC_STUDY",
        out_file,
        SinkConfig(study_key="CDISC_STUDY", idempotent=True),
        form_key="VS",
        file_oid="FILE.CUSTOM.VS.01",
    )
    sink.write_batch(records, batch_id="b-1")

    orig_full = cb._validate_dataset_json_mapping
    full_calls = 0

    def spy_full(data: Any) -> list[str]:
        nonlocal full_calls
        full_calls += 1
        return orig_full(data)

    with patch.object(cb, "_validate_dataset_json_mapping", side_effect=spy_full):
        sink.flush()

    assert full_calls == 0
    assert out_file.is_file()
    assert validate_dataset_json(out_file) == []
    loaded = load_dataset_json(out_file)
    assert loaded.file_oid == "FILE.CUSTOM.VS.01"
    assert loaded.records == 1


def test_export_to_dataset_json_sdtm_masks_label_identified_phi_single_file_and_dir(
    tmp_path: Path,
) -> None:
    """export_to_dataset_json in SDTM mode masks form-scoped label PHI in single-file and directory outputs."""
    forms = [
        Form(form_id=101, form_key="DM", form_name="Demographics", form_type="Enrollment"),
        Form(form_id=202, form_key="EX", form_name="Exposure", form_type="Standard"),
    ]
    variables = [
        Variable(
            variable_id=1,
            variable_name="Q_CUSTOM",
            label="Patient Name",
            variable_type="Text",
            form_id=101,
            form_key="DM",
        ),
        Variable(
            variable_id=2,
            variable_name="Q_CONTACT",
            label="Email",
            variable_type="Text",
            form_id=101,
            form_key="DM",
        ),
        Variable(
            variable_id=3,
            variable_name="BRTHDTC",
            label="Date of Birth",
            variable_type="Date",
            form_id=101,
            form_key="DM",
        ),
        Variable(
            variable_id=4,
            variable_name="Q_CUSTOM",
            label="Dose Unit",
            variable_type="Text",
            form_id=202,
            form_key="EX",
        ),
        Variable(
            variable_id=5,
            variable_name="EXTRT",
            label="Treatment",
            variable_type="Text",
            form_id=202,
            form_key="EX",
        ),
    ]
    records = [
        Record(
            study_key="CDISC_STUDY",
            record_id=1001,
            subject_key="SUBJ-001",
            form_id=101,
            form_key="DM",
            record_data={
                "Q_CUSTOM": "John Secret",
                "Q_CONTACT": "john.secret@example.org",
                "BRTHDTC": "1982-07-04",
                "SEX": "M",
            },
        ),
        Record(
            study_key="CDISC_STUDY",
            record_id=2001,
            subject_key="SUBJ-001",
            form_id=202,
            form_key="EX",
            record_data={
                "EXTRT": "Placebo",
                "Q_CUSTOM": "mL",
            },
        ),
    ]

    sdk = _build_stateful_cdisc_sdk({r.record_id: r for r in records if r.record_id is not None})
    sdk.forms.list.return_value = forms
    sdk.get_forms.return_value = forms
    sdk.variables.list.return_value = variables
    sdk.get_variables.return_value = variables
    sdk.visits.list.return_value = []
    sdk.get_visits.return_value = []

    # 1. Single-file SDTM DM export
    single_out = tmp_path / "dm_sdtm.json"
    export_to_dataset_json(
        sdk,
        "CDISC_STUDY",
        single_out,
        as_sdtm=True,
        sdtm_domain="DM",
        mask_phi=True,
    )
    assert single_out.is_file()
    raw_single = single_out.read_text(encoding="utf-8")
    for leak in ("John Secret", "john.secret@example.org", "1982-07-04"):
        assert leak not in raw_single
    dm_single = load_dataset_json(single_out)
    dm_single_row = dict(zip([c.name for c in dm_single.columns], dm_single.rows[0], strict=True))
    assert dm_single_row["Q_CUSTOM"] == "***MASKED***"
    assert dm_single_row["Q_CONTACT"] == "***MASKED***"
    assert dm_single_row["BRTHDTC"] == "1982"

    # 2. Multi-domain directory SDTM export
    bundle_dir = tmp_path / "sdtm_bundle"
    export_to_dataset_json(
        sdk,
        "CDISC_STUDY",
        bundle_dir,
        as_sdtm=True,
        mask_phi=True,
    )
    json_files = sorted(bundle_dir.glob("*.json"))
    assert len(json_files) == 2
    envelopes = {load_dataset_json(jf).name: load_dataset_json(jf) for jf in json_files}
    assert set(envelopes.keys()) == {"DM", "EX"}

    dm_dir_row = dict(
        zip([c.name for c in envelopes["DM"].columns], envelopes["DM"].rows[0], strict=True)
    )
    ex_dir_row = dict(
        zip([c.name for c in envelopes["EX"].columns], envelopes["EX"].rows[0], strict=True)
    )
    assert dm_dir_row["Q_CUSTOM"] == "***MASKED***"
    assert dm_dir_row["Q_CONTACT"] == "***MASKED***"
    assert dm_dir_row["BRTHDTC"] == "1982"
    assert ex_dir_row["Q_CUSTOM"] == "mL"
    assert ex_dir_row["EXTRT"] == "Placebo"

    all_text = "".join(jf.read_text(encoding="utf-8") for jf in json_files)
    for leak in ("John Secret", "john.secret@example.org", "1982-07-04"):
        assert leak not in all_text


def test_export_to_odm_whitelists_prune_out_of_scope_entities_and_pass_strict_load(
    tmp_path: Path,
) -> None:
    """Filtered export_to_odm prunes out-of-scope forms, vars, subjects, queries, and revisions."""
    forms = [
        Form(form_id=1, form_key="DM", form_name="Demographics", form_type="Subject"),
        Form(form_id=2, form_key="AE", form_name="Adverse Events", form_type="Visit"),
    ]
    variables = [
        Variable(
            variable_id=1,
            variable_name="AGE",
            label="Age",
            variable_type="integer",
            form_id=1,
            form_key="DM",
            sequence=1,
        ),
        Variable(
            variable_id=2,
            variable_name="EXCLUDED_VAR",
            label="Excluded Variable",
            variable_type="text",
            form_id=1,
            form_key="DM",
            sequence=2,
        ),
        Variable(
            variable_id=3,
            variable_name="AETERM",
            label="Adverse Event Term",
            variable_type="text",
            form_id=2,
            form_key="AE",
            sequence=1,
        ),
    ]
    intervals = [
        Interval(
            interval_id=10,
            interval_name="Screening",
            interval_sequence=1,
            forms=[
                FormSummary(form_id=1, form_key="DM", form_name="Demographics"),
                FormSummary(form_id=2, form_key="AE", form_name="Adverse Events"),
            ],
        )
    ]
    subjects = [
        Subject(subject_key="SUBJ-01", site_id=1, site_name="Site Alpha"),
        Subject(subject_key="SUBJ-02", site_id=99, site_name="Excluded Site"),
        Subject(subject_key="SUBJ-03", site_id=1, site_name="Site Alpha"),
    ]
    visits = [
        Visit(visit_id=100, subject_key="SUBJ-01", interval_id=10, interval_name="Screening"),
        Visit(visit_id=200, subject_key="SUBJ-02", interval_id=10, interval_name="Screening"),
    ]
    records = [
        Record(
            study_key="WHITELIST_STUDY",
            record_id=1,
            record_oid="REC-1",
            subject_key="SUBJ-01",
            site_id=1,
            site_name="Site Alpha",
            visit_id=100,
            interval_id=10,
            form_id=1,
            form_key="DM",
            record_data={"AGE": 42, "EXCLUDED_VAR": "excluded_value"},
            date_created=datetime(2025, 1, 10, 9, 0, tzinfo=UTC),
            date_modified=datetime(2025, 1, 10, 9, 5, tzinfo=UTC),
        ),
        Record(
            study_key="WHITELIST_STUDY",
            record_id=2,
            record_oid="REC-2",
            subject_key="SUBJ-02",
            site_id=99,
            site_name="Excluded Site",
            visit_id=200,
            interval_id=10,
            form_id=2,
            form_key="AE",
            record_data={"AETERM": "Headache"},
            date_created=datetime(2025, 1, 11, 9, 0, tzinfo=UTC),
            date_modified=datetime(2025, 1, 11, 9, 5, tzinfo=UTC),
        ),
    ]
    revisions = [
        RecordRevision(
            record_revision_id=101,
            record_id=1,
            record_revision=1,
            user="in_scope_cra",
            site_id=1,
            reason_for_change="Verified age",
            date_created=datetime(2025, 1, 10, 10, 0, tzinfo=UTC),
        ),
        RecordRevision(
            record_revision_id=102,
            record_id=2,
            record_revision=1,
            user="out_of_scope_cra",
            site_id=99,
            reason_for_change="Verified AE",
            date_created=datetime(2025, 1, 11, 10, 0, tzinfo=UTC),
        ),
    ]
    queries = [
        Query(
            annotation_id=9001,
            record_id=1,
            subject_key="SUBJ-01",
            variable="AGE",
            description="Confirm age",
            status=QueryStatus.OPEN,
            query_comments=[QueryComment(sequence=1, comment="Age confirmed", user="in_scope_dm")],
        ),
        Query(
            annotation_id=9002,
            record_id=1,
            subject_key="SUBJ-01",
            variable="EXCLUDED_VAR",
            description="Check excluded variable",
            status=QueryStatus.OPEN,
            query_comments=[
                QueryComment(sequence=1, comment="Excluded query", user="excluded_query_user")
            ],
        ),
        Query(
            annotation_id=9003,
            record_id=2,
            subject_key="SUBJ-02",
            variable="AETERM",
            description="Confirm AE term",
            status=QueryStatus.OPEN,
            query_comments=[QueryComment(sequence=1, comment="AE query", user="ae_query_user")],
        ),
        Query(
            annotation_id=9004,
            record_id=None,
            subject_key="SUBJ-02",
            variable=None,
            description="Excluded subject query",
            status=QueryStatus.OPEN,
        ),
        Query(
            annotation_id=9005,
            record_id=2,
            subject_key="SUBJ-02",
            variable=None,
            description="Excluded record query",
            status=QueryStatus.OPEN,
        ),
    ]

    sdk = _build_stateful_cdisc_sdk(
        {r.record_id: r for r in records if r.record_id is not None},
        study_key="WHITELIST_STUDY",
    )
    sdk.forms.list.return_value = forms
    sdk.get_forms.return_value = forms
    sdk.variables.list.return_value = variables
    sdk.get_variables.return_value = variables
    sdk.intervals.list.return_value = intervals
    sdk.get_intervals.return_value = intervals
    sdk.subjects.list.return_value = subjects
    sdk.get_subjects.return_value = subjects
    sdk.visits.list.return_value = visits
    sdk.get_visits.return_value = visits
    sdk.record_revisions.list.return_value = revisions
    sdk.get_record_revisions.return_value = revisions
    sdk.queries.list.return_value = queries
    sdk.get_queries.return_value = queries

    out_path = tmp_path / "scoped.odm.xml"
    export_to_odm(
        sdk,
        "WHITELIST_STUDY",
        out_path,
        form_whitelist=[1],
        variable_whitelist=["AGE"],
        mask_phi=False,
    )

    assert out_path.is_file()
    assert validate_odm_xml(out_path) == []
    loaded = load_odm_archive(out_path, strict=True)

    xml_text = out_path.read_text(encoding="utf-8")
    for forbidden in (
        "EXCLUDED_VAR",
        "excluded_value",
        "AETERM",
        "Headache",
        "SUBJ-02",
        "SUBJ-03",
        "9002",
        "9003",
        "9004",
        "9005",
        "AR.2",
        "AR_2",
        "out_of_scope_cra",
        "excluded_query_user",
        "ae_query_user",
        "LOC.99",
    ):
        assert forbidden not in xml_text

    assert [f.formKey for f in loaded.data_dictionary.forms] == ["DM"]
    assert [v.variableName for v in loaded.data_dictionary.forms[0].variables] == ["AGE"]
    assert len(loaded.clinical_data) == 1
    clinical = loaded.clinical_data[0]
    assert [s.subject_key for s in clinical.subjects] == ["SUBJ-01"]
    assert len(clinical.audit_records) == 1
    assert clinical.audit_records[0].id == "AR_1_1"
    assert len(clinical.annotations) == 1
    assert clinical.annotations[0].id == "ANN_9001_1"


def test_export_to_odm_include_deleted_emits_transactional_remove_and_validates_xsd(
    tmp_path: Path,
) -> None:
    """export_to_odm(include_deleted=True) emits FileType=Transactional with TransactionType=Remove, while default include_deleted=False emits Snapshot and filters removed records."""
    records: dict[int, Record] = {
        1: Record(
            record_id=1,
            study_key="CDISC_STUDY",
            subject_id=500,
            subject_key="SUBJ-100",
            site_id=1,
            form_id=101,
            form_key="DM",
            visit_id=None,
            date_modified="2026-02-01T10:00:00Z",
            deleted=False,
            record_data={"SUBJID": "100", "SEX": "F"},
        ),
        2: Record(
            record_id=2,
            study_key="CDISC_STUDY",
            subject_id=500,
            subject_key="SUBJ-100",
            site_id=1,
            form_id=102,
            form_key="VS",
            visit_id=600,
            interval_id=201,
            date_modified="2026-02-01T10:05:00Z",
            deleted=False,
            record_data={"SYSBP": 120},
        ),
        3: Record(
            record_id=3,
            study_key="CDISC_STUDY",
            subject_id=500,
            subject_key="SUBJ-100",
            site_id=1,
            form_id=102,
            form_key="VS",
            visit_id=600,
            interval_id=201,
            date_modified="2026-02-01T10:10:00Z",
            deleted=True,
            record_data={"SYSBP": 135},
        ),
    }
    sdk = _build_stateful_cdisc_sdk(records)

    # Full export with include_deleted=True retains deleted record with TransactionType="Remove"
    transactional_path = tmp_path / "full_with_deleted.odm.xml"
    export_to_odm(
        sdk,
        "CDISC_STUDY",
        transactional_path,
        include_deleted=True,
        mask_phi=False,
    )
    assert validate_odm_xml(transactional_path) == []
    xml_text = transactional_path.read_text(encoding="utf-8")
    assert 'FileType="Transactional"' in xml_text
    assert 'TransactionType="Remove"' in xml_text

    transactional_arch = load_odm_archive(transactional_path, strict=True)
    assert transactional_arch.file_type == "Transactional"
    subj = transactional_arch.clinical_data[0].subjects[0]
    vs_event = next(se for se in subj.study_events if se.study_event_oid == "SE.Visit_1")
    vs_groups = {ig.item_group_repeat_key: ig for ig in vs_event.forms[0].item_groups}
    assert set(vs_groups) == {"2", "3"}
    assert vs_groups["2"].transaction_type != "Remove"
    assert vs_groups["3"].transaction_type == "Remove"

    # Default include_deleted=False preserves FileType="Snapshot" and filters removed records
    snapshot_path = tmp_path / "full_snapshot_default.odm.xml"
    export_to_odm(
        sdk,
        "CDISC_STUDY",
        snapshot_path,
        mask_phi=False,
    )
    assert validate_odm_xml(snapshot_path) == []
    snapshot_xml = snapshot_path.read_text(encoding="utf-8")
    assert 'FileType="Snapshot"' in snapshot_xml
    assert 'TransactionType="Remove"' not in snapshot_xml

    snapshot_arch = load_odm_archive(snapshot_path, strict=True)
    assert snapshot_arch.file_type == "Snapshot"
    snap_subj = snapshot_arch.clinical_data[0].subjects[0]
    snap_vs_event = next(se for se in snap_subj.study_events if se.study_event_oid == "SE.Visit_1")
    snap_vs_groups = {ig.item_group_repeat_key: ig for ig in snap_vs_event.forms[0].item_groups}
    assert list(snap_vs_groups) == ["2"]
    assert snap_vs_groups["2"].transaction_type != "Remove"


def test_incremental_export_to_odm_include_deleted_preserves_remove_across_deltas(
    tmp_path: Path,
) -> None:
    """Incremental export_to_odm(include_deleted=True) preserves prior TransactionType=Remove records across delta batches without deleted records and when active records are later deleted."""
    records: dict[int, Record] = {
        1: Record(
            record_id=1,
            study_key="CDISC_STUDY",
            subject_id=500,
            subject_key="SUBJ-100",
            site_id=1,
            form_id=102,
            form_key="VS",
            visit_id=600,
            interval_id=201,
            date_modified="2026-02-01T10:00:00Z",
            deleted=False,
            record_data={"SYSBP": 118},
        ),
        2: Record(
            record_id=2,
            study_key="CDISC_STUDY",
            subject_id=500,
            subject_key="SUBJ-100",
            site_id=1,
            form_id=102,
            form_key="VS",
            visit_id=600,
            interval_id=201,
            date_modified="2026-02-01T10:05:00Z",
            deleted=True,
            record_data={"SYSBP": 132},
        ),
    }
    sdk = _build_stateful_cdisc_sdk(records)
    odm_file = tmp_path / "incremental_deleted.odm.xml"
    ledger_path = tmp_path / "incremental_deleted_ledger.json"

    # Step 1: Initial incremental export containing one active and one deleted record
    export_to_odm(
        sdk,
        "CDISC_STUDY",
        odm_file,
        incremental=True,
        include_deleted=True,
        ledger_path=ledger_path,
        stream_name="odm_deleted_sync",
        mask_phi=False,
    )
    assert validate_odm_xml(odm_file) == []
    arch1 = load_odm_archive(odm_file, strict=True)
    assert arch1.file_type == "Transactional"
    vs1 = {
        ig.item_group_repeat_key: ig
        for ig in arch1.clinical_data[0].subjects[0].study_events[0].forms[0].item_groups
    }
    assert set(vs1) == {"1", "2"}
    assert vs1["1"].transaction_type != "Remove"
    assert vs1["2"].transaction_type == "Remove"

    # Step 2: Delta batch with NO deleted records must still preserve prior Remove record 2
    records[3] = Record(
        record_id=3,
        study_key="CDISC_STUDY",
        subject_id=501,
        subject_key="SUBJ-200",
        site_id=1,
        form_id=101,
        form_key="DM",
        visit_id=None,
        date_modified="2026-02-02T10:00:00Z",
        deleted=False,
        record_data={"SUBJID": "200", "SEX": "M"},
    )
    export_to_odm(
        sdk,
        "CDISC_STUDY",
        odm_file,
        incremental=True,
        include_deleted=True,
        ledger_path=ledger_path,
        stream_name="odm_deleted_sync",
        mask_phi=False,
    )
    assert validate_odm_xml(odm_file) == []
    arch2 = load_odm_archive(odm_file, strict=True)
    assert arch2.file_type == "Transactional"
    subjs2 = {s.subject_key: s for s in arch2.clinical_data[0].subjects}
    assert set(subjs2) == {"SUBJ-100", "SUBJ-200"}
    vs2 = {
        ig.item_group_repeat_key: ig
        for ig in subjs2["SUBJ-100"].study_events[0].forms[0].item_groups
    }
    assert set(vs2) == {"1", "2"}
    assert vs2["1"].transaction_type != "Remove"
    assert vs2["2"].transaction_type == "Remove"

    # Step 3: Deleting previously active record 1 transitions it to Remove while keeping record 2 and SUBJ-200
    records[1] = records[1].model_copy(
        update={"deleted": True, "date_modified": "2026-02-03T10:00:00Z"}
    )
    export_to_odm(
        sdk,
        "CDISC_STUDY",
        odm_file,
        incremental=True,
        include_deleted=True,
        ledger_path=ledger_path,
        stream_name="odm_deleted_sync",
        mask_phi=False,
    )
    assert validate_odm_xml(odm_file) == []
    arch3 = load_odm_archive(odm_file, strict=True)
    assert arch3.file_type == "Transactional"
    subjs3 = {s.subject_key: s for s in arch3.clinical_data[0].subjects}
    vs3 = {
        ig.item_group_repeat_key: ig
        for ig in subjs3["SUBJ-100"].study_events[0].forms[0].item_groups
    }
    assert set(vs3) == {"1", "2"}
    assert vs3["1"].transaction_type == "Remove"
    assert vs3["2"].transaction_type == "Remove"
    dm3 = subjs3["SUBJ-200"].study_events[0].forms[0].item_groups
    assert len(dm3) == 1
    assert dm3[0].item_group_repeat_key == "3"
    assert dm3[0].transaction_type != "Remove"


def _make_single_value_envelope(
    *,
    creation_dt: str,
    record_id: int,
    col_name: str,
    data_type: Any,
    value: Any,
    target_data_type: Any = None,
) -> DatasetJsonEnvelope:
    """Build a minimal valid Dataset-JSON v1.1 envelope with ``recordId`` and one test column."""
    return DatasetJsonEnvelope(
        datasetJSONCreationDateTime=creation_dt,
        studyOID="CDISC_STUDY",
        metaDataVersionOID="MDV.001",
        itemGroupOID="IG.LB",
        records=1,
        name="LB",
        label="Laboratory",
        columns=(
            DatasetJsonColumn(
                itemOID="IT.LB.recordId",
                name="recordId",
                label="Record ID",
                dataType="integer",
                keySequence=1,
            ),
            DatasetJsonColumn(
                itemOID=f"IT.LB.{col_name}",
                name=col_name,
                label=col_name,
                dataType=data_type,
                targetDataType=target_data_type,
            ),
        ),
        rows=((record_id, value),),
    )


@pytest.mark.parametrize(
    (
        "col_name",
        "left_spec",
        "right_spec",
        "expected_type",
        "expected_target",
        "expected_values",
    ),
    [
        (
            "LBDTC",
            ("date", None, "2026-01-01"),
            ("datetime", None, "2026-01-02T14:30:00Z"),
            "datetime",
            None,
            ["2026-01-01T00:00:00Z", "2026-01-02T14:30:00Z"],
        ),
        (
            "LBVAL",
            ("integer", None, 10),
            ("float", None, 10.5),
            "float",
            None,
            [10.0, 10.5],
        ),
        (
            "LBVAL",
            ("integer", None, 10),
            ("double", None, 10.25),
            "double",
            None,
            [10.0, 10.25],
        ),
        (
            "LBDEC",
            ("integer", None, 10),
            ("decimal", "decimal", "10.50"),
            "decimal",
            "decimal",
            ["10", "10.50"],
        ),
        (
            "LBDEC",
            ("float", None, 10.5),
            ("decimal", "decimal", "10.25"),
            "decimal",
            "decimal",
            ["10.5", "10.25"],
        ),
        (
            "LBDEC",
            ("double", None, 10.5),
            ("decimal", "decimal", "10.25"),
            "decimal",
            "decimal",
            ["10.5", "10.25"],
        ),
        (
            "LBINT",
            ("integer", "integer", 10),
            ("integer", None, 20),
            "integer",
            "integer",
            [10, 20],
        ),
        (
            "LBVAL",
            ("integer", "integer", 10),
            ("float", None, 10.5),
            "float",
            None,
            [10.0, 10.5],
        ),
    ],
)
def test_merge_dataset_json_envelopes_symmetric_type_widening(
    col_name: str,
    left_spec: tuple[Any, Any, Any],
    right_spec: tuple[Any, Any, Any],
    expected_type: str,
    expected_target: str | None,
    expected_values: list[Any],
) -> None:
    """_merge_dataset_json_envelopes widens compatible temporal and numeric types symmetrically."""
    from imednet.integrations.cdisc_export import _merge_dataset_json_envelopes

    left_type, left_target, left_val = left_spec
    right_type, right_target, right_val = right_spec

    env_left = _make_single_value_envelope(
        creation_dt="2026-02-01T00:00:00Z",
        record_id=1,
        col_name=col_name,
        data_type=left_type,
        target_data_type=left_target,
        value=left_val,
    )
    env_right = _make_single_value_envelope(
        creation_dt="2026-02-02T00:00:00Z",
        record_id=2,
        col_name=col_name,
        data_type=right_type,
        target_data_type=right_target,
        value=right_val,
    )

    merged_fwd = _merge_dataset_json_envelopes(
        env_left,
        env_right,
        voided_record_ids=set(),
        voided_sdtm_keys=set(),
    )
    merged_rev = _merge_dataset_json_envelopes(
        env_right,
        env_left,
        voided_record_ids=set(),
        voided_sdtm_keys=set(),
    )

    for merged in (merged_fwd, merged_rev):
        assert validate_dataset_json(merged) == []
        cols = {c.name: c for c in merged.columns}
        assert cols[col_name].data_type == expected_type
        assert cols[col_name].target_data_type == expected_target
        assert [row[1] for row in merged.rows] == expected_values


def test_merge_dataset_json_envelopes_string_delta_widening_and_fallbacks() -> None:
    """String deltas promote date->datetime and integer->float, while masked/unparseable widen to string."""
    from imednet.integrations.cdisc_export import _merge_dataset_json_envelopes
    from imednet.utils.tabular import MASKED_SENTINEL

    # 1. String delta introducing ISO-8601 timestamp into a date column promotes to datetime
    prior_date = _make_single_value_envelope(
        creation_dt="2026-02-01T00:00:00Z",
        record_id=1,
        col_name="LBDTC",
        data_type="date",
        value="2026-01-01",
    )
    delta_str_ts = _make_single_value_envelope(
        creation_dt="2026-02-02T00:00:00Z",
        record_id=2,
        col_name="LBDTC",
        data_type="string",
        value="2026-01-02T14:30:00Z",
    )
    for merged_dt in (
        _merge_dataset_json_envelopes(
            prior_date, delta_str_ts, voided_record_ids=set(), voided_sdtm_keys=set()
        ),
        _merge_dataset_json_envelopes(
            delta_str_ts, prior_date, voided_record_ids=set(), voided_sdtm_keys=set()
        ),
    ):
        assert validate_dataset_json(merged_dt) == []
        col_dt = {c.name: c for c in merged_dt.columns}["LBDTC"]
        assert col_dt.data_type == "datetime"
        assert [r[1] for r in merged_dt.rows] == [
            "2026-01-01T00:00:00Z",
            "2026-01-02T14:30:00Z",
        ]

    # 2. String delta introducing decimal into an integer column promotes to float and clears targetDataType
    prior_int = _make_single_value_envelope(
        creation_dt="2026-02-01T00:00:00Z",
        record_id=1,
        col_name="LBVAL",
        data_type="integer",
        target_data_type="integer",
        value=10,
    )
    delta_str_dec = _make_single_value_envelope(
        creation_dt="2026-02-02T00:00:00Z",
        record_id=2,
        col_name="LBVAL",
        data_type="string",
        value="10.5",
    )
    merged_flt = _merge_dataset_json_envelopes(
        prior_int, delta_str_dec, voided_record_ids=set(), voided_sdtm_keys=set()
    )
    assert validate_dataset_json(merged_flt) == []
    col_flt = {c.name: c for c in merged_flt.columns}["LBVAL"]
    assert col_flt.data_type == "float"
    assert col_flt.target_data_type is None
    assert [r[1] for r in merged_flt.rows] == [10.0, 10.5]

    # 3. MASKED_SENTINEL and unparseable strings widen to string with targetDataType=None
    prior_dec = _make_single_value_envelope(
        creation_dt="2026-02-01T00:00:00Z",
        record_id=1,
        col_name="LBDEC",
        data_type="decimal",
        target_data_type="decimal",
        value="10.5",
    )
    delta_masked = _make_single_value_envelope(
        creation_dt="2026-02-02T00:00:00Z",
        record_id=2,
        col_name="LBDEC",
        data_type="string",
        value=MASKED_SENTINEL,
    )
    merged_masked = _merge_dataset_json_envelopes(
        prior_dec, delta_masked, voided_record_ids=set(), voided_sdtm_keys=set()
    )
    assert validate_dataset_json(merged_masked) == []
    col_masked = {c.name: c for c in merged_masked.columns}["LBDEC"]
    assert col_masked.data_type == "string"
    assert col_masked.target_data_type is None
    assert [r[1] for r in merged_masked.rows] == ["10.5", MASKED_SENTINEL]

    delta_bad = _make_single_value_envelope(
        creation_dt="2026-02-02T00:00:00Z",
        record_id=2,
        col_name="LBDEC",
        data_type="string",
        value="NOT_A_NUMBER",
    )
    merged_bad = _merge_dataset_json_envelopes(
        prior_dec, delta_bad, voided_record_ids=set(), voided_sdtm_keys=set()
    )
    assert validate_dataset_json(merged_bad) == []
    col_bad = {c.name: c for c in merged_bad.columns}["LBDEC"]
    assert col_bad.data_type == "string"
    assert col_bad.target_data_type is None
    assert [r[1] for r in merged_bad.rows] == ["10.5", "NOT_A_NUMBER"]

    # 4. Prior envelope with zero kept rows and string column adopts delta column type
    prior_str_voided = _make_single_value_envelope(
        creation_dt="2026-02-01T00:00:00Z",
        record_id=1,
        col_name="LBDEC",
        data_type="string",
        value="voided-text",
    )
    delta_dec = _make_single_value_envelope(
        creation_dt="2026-02-02T00:00:00Z",
        record_id=2,
        col_name="LBDEC",
        data_type="decimal",
        target_data_type="decimal",
        value="12.75",
    )
    merged_replaced = _merge_dataset_json_envelopes(
        prior_str_voided,
        delta_dec,
        voided_record_ids={"1"},
        voided_sdtm_keys=set(),
    )
    assert validate_dataset_json(merged_replaced) == []
    col_rep = {c.name: c for c in merged_replaced.columns}["LBDEC"]
    assert col_rep.data_type == "decimal"
    assert col_rep.target_data_type == "decimal"
    assert [r[1] for r in merged_replaced.rows] == ["12.75"]


@pytest.mark.parametrize("mode", ["directory", "single_file"])
def test_dataset_json_sink_incremental_flush_symmetric_widening(
    tmp_path: Path,
    mode: str,
) -> None:
    """End-to-end _DatasetJsonSink.flush widens date->datetime and integer->float/decimal in both modes."""
    from imednet.integrations.cdisc_export import _DatasetJsonSink

    study = Study(study_key="LAB_STUDY", study_name="Lab Study", study_description="Test")
    forms = [Form(form_id=201, form_key="LB", form_name="Laboratory", form_type="Visit")]
    phase1_vars = [
        Variable(
            variable_id=1,
            variable_name="LBDTC",
            label="Lab Date",
            variable_type="date",
            form_id=201,
            form_key="LB",
            sequence=1,
        ),
        Variable(
            variable_id=2,
            variable_name="LBVAL",
            label="Lab Value",
            variable_type="integer",
            form_id=201,
            form_key="LB",
            sequence=2,
        ),
        Variable(
            variable_id=3,
            variable_name="LBDEC",
            label="Lab Decimal",
            variable_type="integer",
            form_id=201,
            form_key="LB",
            sequence=3,
        ),
    ]
    phase2_vars = [
        Variable(
            variable_id=1,
            variable_name="LBDTC",
            label="Lab Date",
            variable_type="datetime",
            form_id=201,
            form_key="LB",
            sequence=1,
        ),
        Variable(
            variable_id=2,
            variable_name="LBVAL",
            label="Lab Value",
            variable_type="float",
            form_id=201,
            form_key="LB",
            sequence=2,
        ),
        Variable(
            variable_id=3,
            variable_name="LBDEC",
            label="Lab Decimal",
            variable_type="decimal",
            form_id=201,
            form_key="LB",
            sequence=3,
        ),
    ]
    active_vars: list[Variable] = list(phase1_vars)

    sdk = MagicMock()
    sdk.studies.list.return_value = [study]
    sdk.forms.list.return_value = forms
    sdk.variables.list.side_effect = lambda **_kwargs: list(active_vars)
    sdk.visits.list.return_value = []

    rec1 = Record(
        record_id=1,
        study_key="LAB_STUDY",
        subject_id=10,
        subject_key="SUBJ-1",
        site_id=1,
        form_id=201,
        form_key="LB",
        visit_id=None,
        date_modified="2026-02-01T10:00:00Z",
        deleted=False,
        record_data={"LBDTC": "2026-01-01", "LBVAL": 10, "LBDEC": 5},
    )
    rec2 = Record(
        record_id=2,
        study_key="LAB_STUDY",
        subject_id=10,
        subject_key="SUBJ-1",
        site_id=1,
        form_id=201,
        form_key="LB",
        visit_id=None,
        date_modified="2026-02-02T10:00:00Z",
        deleted=False,
        record_data={"LBDTC": "2026-01-02T14:30:00Z", "LBVAL": 10.5, "LBDEC": "5.25"},
    )

    dest = tmp_path / "dj_out" if mode == "directory" else tmp_path / "lb.json"
    cfg = SinkConfig(
        study_key="LAB_STUDY",
        incremental=True,
        idempotent=True,
        mask_phi=False,
    )

    sink1 = _DatasetJsonSink(sdk, "LAB_STUDY", dest, cfg, form_whitelist=[201])
    sink1.write_batch([rec1], batch_id="b1")
    sink1.flush()

    active_vars[:] = phase2_vars
    sink2 = _DatasetJsonSink(sdk, "LAB_STUDY", dest, cfg, form_whitelist=[201])
    sink2.write_batch([rec2], batch_id="b2")
    sink2.flush()

    out_file = dest / "lb.json" if mode == "directory" else dest
    assert out_file.exists()
    assert validate_dataset_json(out_file) == []

    env = load_dataset_json(out_file)
    cols = {c.name: c for c in env.columns}
    col_idx = {c.name: idx for idx, c in enumerate(env.columns)}

    assert cols["LBDTC"].data_type == "datetime"
    assert cols["LBVAL"].data_type == "float"
    assert cols["LBDEC"].data_type == "decimal"

    assert [r[col_idx["LBDTC"]] for r in env.rows] == [
        "2026-01-01T00:00:00Z",
        "2026-01-02T14:30:00Z",
    ]
    assert [r[col_idx["LBVAL"]] for r in env.rows] == [10.0, 10.5]
    assert [r[col_idx["LBDEC"]] for r in env.rows] == ["5", "5.25"]


def _assert_no_remove_nodes_in_odm_archive(archive: Any) -> None:
    """Assert that no clinical, reference, item, or annotation node has transaction_type=='Remove'."""
    for ref in archive.reference_data:
        assert all(ann.transaction_type != "Remove" for ann in ref.annotations)
        for ig in ref.item_groups:
            assert ig.transaction_type != "Remove"
            assert all(ann.transaction_type != "Remove" for ann in ig.annotations)
            for item in ig.items:
                assert item.transaction_type != "Remove"
                assert all(ann.transaction_type != "Remove" for ann in item.annotations)
    for cd in archive.clinical_data:
        assert all(ann.transaction_type != "Remove" for ann in cd.annotations)
        for subj in cd.subjects:
            assert subj.transaction_type != "Remove"
            assert all(ann.transaction_type != "Remove" for ann in subj.annotations)
            for se in subj.study_events:
                assert se.transaction_type != "Remove"
                assert all(ann.transaction_type != "Remove" for ann in se.annotations)
                for fd in se.forms:
                    assert fd.transaction_type != "Remove"
                    assert all(ann.transaction_type != "Remove" for ann in fd.annotations)
                    for ig in fd.item_groups:
                        assert ig.transaction_type != "Remove"
                        assert all(ann.transaction_type != "Remove" for ann in ig.annotations)
                        for item in ig.items:
                            assert item.transaction_type != "Remove"
                            assert all(ann.transaction_type != "Remove" for ann in item.annotations)
            for fd in subj.forms:
                assert fd.transaction_type != "Remove"
                assert all(ann.transaction_type != "Remove" for ann in fd.annotations)
                for ig in fd.item_groups:
                    assert ig.transaction_type != "Remove"
                    assert all(ann.transaction_type != "Remove" for ann in ig.annotations)
                    for item in ig.items:
                        assert item.transaction_type != "Remove"
                        assert all(ann.transaction_type != "Remove" for ann in item.annotations)


def test_merge_odm_archives_snapshot_filters_delta_remove_across_all_levels() -> None:
    """Snapshot merge deletes matched prior nodes and skips unmatched delta Remove nodes at every ODM level."""
    from imednet.datadict import (
        DataDictionary,
        OdmAnnotation,
        OdmArchive,
        OdmAuditRecord,
        OdmClinicalData,
        OdmFormData,
        OdmItemData,
        OdmItemGroupData,
        OdmReferenceData,
        OdmSignature,
        OdmStudyEventData,
        OdmSubjectData,
        merge_odm_archives,
        to_odm_xml,
        validate_odm_xml,
    )
    from imednet.datadict.models import Form as DdForm
    from imednet.datadict.models import Metadata as DdMetadata
    from imednet.datadict.models import Variable as DdVariable

    dd = DataDictionary(
        metadata=DdMetadata(studyKey="S.SNAP"),
        forms=[
            DdForm(
                formKey="VS",
                formName="Vital Signs",
                variables=[
                    DdVariable(variableName="WEIGHT", label="Weight", variableType="Float"),
                    DdVariable(variableName="HEIGHT", label="Height", variableType="Float"),
                ],
            ),
            DdForm(
                formKey="AE",
                formName="Adverse Events",
                variables=[
                    DdVariable(variableName="AETERM", label="Term", variableType="Text"),
                ],
            ),
        ],
    )
    audit_prior = OdmAuditRecord(
        id="AR.PRIOR",
        userOID="USR.1",
        locationOID="LOC.1",
        dateTimeStamp="2026-02-01T10:00:00Z",
        reasonForChange="Initial entry",
    )
    audit_delta = OdmAuditRecord(
        id="AR.DELTA",
        userOID="USR.2",
        locationOID="LOC.1",
        dateTimeStamp="2026-02-05T10:00:00Z",
        reasonForChange="Deletion audit",
    )
    sig_prior = OdmSignature(
        id="SIG.PRIOR",
        userOID="USR.1",
        locationOID="LOC.1",
        signatureOID="SD.1",
        dateTimeStamp="2026-02-01T10:05:00Z",
    )
    sig_delta = OdmSignature(
        id="SIG.DELTA",
        userOID="USR.2",
        locationOID="LOC.1",
        signatureOID="SD.1",
        dateTimeStamp="2026-02-05T10:05:00Z",
    )

    prior = OdmArchive(
        fileOID="ODM.S.SNAP",
        fileType="Snapshot",
        creationDateTime="2026-02-01T12:00:00Z",
        metaDataVersionOID="MDV.001",
        dataDictionary=dd,
        referenceData=(
            OdmReferenceData(
                studyOID="S.SNAP",
                metaDataVersionOID="MDV.001",
                auditRecords=(audit_prior,),
                signatures=(sig_prior,),
                annotations=(
                    OdmAnnotation(id="ANN.REF.KEEP", seqNum=1, comment="Ref keep"),
                    OdmAnnotation(id="ANN.REF.DEL", seqNum=2, comment="Ref delete"),
                    OdmAnnotation(id=None, seqNum=3, comment="Ref unid delete"),
                    OdmAnnotation(
                        id="ANN.REF.PRIOR_REM",
                        seqNum=4,
                        transactionType="Remove",
                        comment="Prior removed",
                    ),
                ),
                itemGroups=(
                    OdmItemGroupData(
                        itemGroupOID="IG.REF.REP",
                        itemGroupRepeatKey="R1",
                        items=(OdmItemData(itemOID="WEIGHT", value="10"),),
                    ),
                    OdmItemGroupData(
                        itemGroupOID="IG.REF.NONREP",
                        itemGroupRepeatKey=None,
                        items=(OdmItemData(itemOID="WEIGHT", value="20"),),
                    ),
                    OdmItemGroupData(
                        itemGroupOID="IG.REF.KEEP",
                        itemGroupRepeatKey="R2",
                        annotations=(
                            OdmAnnotation(id="ANN.RIG.KEEP", seqNum=1, comment="Keep"),
                            OdmAnnotation(
                                id="ANN.RIG.REM",
                                seqNum=2,
                                transactionType="Remove",
                                comment="Drop",
                            ),
                        ),
                        items=(
                            OdmItemData(itemOID="WEIGHT", value="30"),
                            OdmItemData(
                                itemOID="HEIGHT",
                                value="180",
                                transactionType="Remove",
                            ),
                        ),
                    ),
                ),
            ),
        ),
        clinicalData=(
            OdmClinicalData(
                studyOID="S.SNAP",
                metaDataVersionOID="MDV.001",
                auditRecords=(audit_prior,),
                signatures=(sig_prior,),
                annotations=(
                    OdmAnnotation(id="ANN.CLIN.KEEP", seqNum=1, comment="Keep"),
                    OdmAnnotation(id="ANN.CLIN.DEL", seqNum=2, comment="Delete by ID"),
                    OdmAnnotation(id=None, seqNum=3, comment="Delete by SeqNum"),
                    OdmAnnotation(
                        id="ANN.CLIN.PRIOR_REM",
                        seqNum=4,
                        transactionType="Remove",
                        comment="Prior remove",
                    ),
                ),
                subjects=(
                    OdmSubjectData(
                        subjectKey="SUBJ-DEL",
                        studyEvents=(
                            OdmStudyEventData(
                                studyEventOID="SE.V1",
                                forms=(
                                    OdmFormData(
                                        formOID="VS",
                                        itemGroups=(
                                            OdmItemGroupData(
                                                itemGroupOID="IG.VS",
                                                itemGroupRepeatKey="1",
                                                items=(OdmItemData(itemOID="WEIGHT", value="70"),),
                                            ),
                                        ),
                                    ),
                                ),
                            ),
                        ),
                    ),
                    OdmSubjectData(
                        subjectKey="SUBJ-KEEP",
                        annotations=(
                            OdmAnnotation(id="ANN.SUBJ.KEEP", seqNum=1, comment="Keep"),
                            OdmAnnotation(id="ANN.SUBJ.DEL", seqNum=2, comment="Del"),
                            OdmAnnotation(id=None, seqNum=3, comment="Subj unid del"),
                        ),
                        studyEvents=(
                            OdmStudyEventData(
                                studyEventOID="SE.DEL",
                                forms=(
                                    OdmFormData(
                                        formOID="VS",
                                        itemGroups=(
                                            OdmItemGroupData(
                                                itemGroupOID="IG.VS",
                                                itemGroupRepeatKey="2",
                                                items=(OdmItemData(itemOID="WEIGHT", value="65"),),
                                            ),
                                        ),
                                    ),
                                ),
                            ),
                            OdmStudyEventData(
                                studyEventOID="SE.KEEP",
                                forms=(
                                    OdmFormData(
                                        formOID="AE",
                                        itemGroups=(
                                            OdmItemGroupData(
                                                itemGroupOID="IG.AE",
                                                itemGroupRepeatKey="3",
                                                items=(
                                                    OdmItemData(itemOID="AETERM", value="Headache"),
                                                ),
                                            ),
                                        ),
                                    ),
                                    OdmFormData(
                                        formOID="VS",
                                        itemGroups=(
                                            OdmItemGroupData(
                                                itemGroupOID="IG.VS",
                                                itemGroupRepeatKey="10",
                                                items=(OdmItemData(itemOID="WEIGHT", value="71"),),
                                            ),
                                            OdmItemGroupData(
                                                itemGroupOID="IG.VS",
                                                itemGroupRepeatKey=None,
                                                items=(OdmItemData(itemOID="WEIGHT", value="72"),),
                                            ),
                                            OdmItemGroupData(
                                                itemGroupOID="IG.VS",
                                                itemGroupRepeatKey="11",
                                                annotations=(
                                                    OdmAnnotation(
                                                        id="ANN.IG.KEEP",
                                                        seqNum=1,
                                                        comment="Keep",
                                                    ),
                                                    OdmAnnotation(
                                                        id="ANN.IG.DEL",
                                                        seqNum=2,
                                                        comment="Delete",
                                                    ),
                                                ),
                                                items=(OdmItemData(itemOID="WEIGHT", value="73"),),
                                            ),
                                            OdmItemGroupData(
                                                itemGroupOID="IG.VS",
                                                itemGroupRepeatKey="12",
                                                annotations=(
                                                    OdmAnnotation(
                                                        id="ANN.PRIOR_IG.REM",
                                                        seqNum=1,
                                                        transactionType="Remove",
                                                        comment="Drop prior",
                                                    ),
                                                ),
                                                items=(
                                                    OdmItemData(
                                                        itemOID="WEIGHT",
                                                        value="74",
                                                        annotations=(
                                                            OdmAnnotation(
                                                                id="ANN.ITEM.REM",
                                                                seqNum=1,
                                                                transactionType="Remove",
                                                                comment="Drop item ann",
                                                            ),
                                                        ),
                                                    ),
                                                    OdmItemData(
                                                        itemOID="HEIGHT",
                                                        value="175",
                                                        transactionType="Remove",
                                                    ),
                                                ),
                                            ),
                                        ),
                                    ),
                                ),
                            ),
                        ),
                        forms=(
                            OdmFormData(
                                formOID="AE",
                                formRepeatKey="U1",
                                itemGroups=(
                                    OdmItemGroupData(
                                        itemGroupOID="IG.AE",
                                        itemGroupRepeatKey="20",
                                        items=(OdmItemData(itemOID="AETERM", value="Fever"),),
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            ),
        ),
    )

    delta = OdmArchive(
        fileOID="ODM.S.SNAP",
        fileType="Snapshot",
        creationDateTime="2026-02-05T12:00:00Z",
        metaDataVersionOID="MDV.001",
        dataDictionary=dd,
        referenceData=(
            OdmReferenceData(
                studyOID="S.SNAP",
                metaDataVersionOID="MDV.001",
                auditRecords=(audit_delta,),
                signatures=(sig_delta,),
                annotations=(
                    OdmAnnotation(id="ANN.REF.DEL", seqNum=1, transactionType="Remove"),
                    OdmAnnotation(id=None, seqNum=3, transactionType="Remove"),
                    OdmAnnotation(id="ANN.REF.GHOST", seqNum=2, transactionType="Remove"),
                ),
                itemGroups=(
                    OdmItemGroupData(
                        itemGroupOID="IG.REF.REP",
                        itemGroupRepeatKey="R1",
                        transactionType="Remove",
                    ),
                    OdmItemGroupData(
                        itemGroupOID="IG.REF.NONREP",
                        itemGroupRepeatKey=None,
                        transactionType="Remove",
                    ),
                    OdmItemGroupData(
                        itemGroupOID="IG.REF.GHOST",
                        itemGroupRepeatKey="R99",
                        transactionType="Remove",
                    ),
                ),
            ),
        ),
        clinicalData=(
            OdmClinicalData(
                studyOID="S.SNAP",
                metaDataVersionOID="MDV.001",
                auditRecords=(audit_delta,),
                signatures=(sig_delta,),
                annotations=(
                    OdmAnnotation(id="ANN.CLIN.DEL", seqNum=1, transactionType="Remove"),
                    OdmAnnotation(id=None, seqNum=3, transactionType="Remove"),
                    OdmAnnotation(id="ANN.CLIN.GHOST", seqNum=2, transactionType="Remove"),
                    OdmAnnotation(id=None, seqNum=99, transactionType="Remove"),
                ),
                subjects=(
                    OdmSubjectData(subjectKey="SUBJ-DEL", transactionType="Remove"),
                    OdmSubjectData(subjectKey="SUBJ-GHOST", transactionType="Remove"),
                    OdmSubjectData(
                        subjectKey="SUBJ-KEEP",
                        annotations=(
                            OdmAnnotation(id="ANN.SUBJ.DEL", seqNum=1, transactionType="Remove"),
                            OdmAnnotation(id=None, seqNum=3, transactionType="Remove"),
                            OdmAnnotation(id="ANN.SUBJ.GHOST", seqNum=2, transactionType="Remove"),
                        ),
                        studyEvents=(
                            OdmStudyEventData(studyEventOID="SE.DEL", transactionType="Remove"),
                            OdmStudyEventData(studyEventOID="SE.GHOST", transactionType="Remove"),
                            OdmStudyEventData(
                                studyEventOID="SE.KEEP",
                                forms=(
                                    OdmFormData(formOID="AE", transactionType="Remove"),
                                    OdmFormData(
                                        formOID="AE",
                                        formRepeatKey="GHOST",
                                        transactionType="Remove",
                                    ),
                                    OdmFormData(
                                        formOID="VS",
                                        itemGroups=(
                                            OdmItemGroupData(
                                                itemGroupOID="IG.VS",
                                                itemGroupRepeatKey="10",
                                                transactionType="Remove",
                                            ),
                                            OdmItemGroupData(
                                                itemGroupOID="IG.VS",
                                                itemGroupRepeatKey=None,
                                                transactionType="Remove",
                                            ),
                                            OdmItemGroupData(
                                                itemGroupOID="IG.VS",
                                                itemGroupRepeatKey="999",
                                                transactionType="Remove",
                                            ),
                                            OdmItemGroupData(
                                                itemGroupOID="IG.VS",
                                                itemGroupRepeatKey="11",
                                                annotations=(
                                                    OdmAnnotation(
                                                        id="ANN.IG.DEL",
                                                        seqNum=1,
                                                        transactionType="Remove",
                                                    ),
                                                    OdmAnnotation(
                                                        id="ANN.IG.GHOST",
                                                        seqNum=2,
                                                        transactionType="Remove",
                                                    ),
                                                ),
                                                items=(
                                                    OdmItemData(
                                                        itemOID="WEIGHT",
                                                        value="75",
                                                        annotations=(
                                                            OdmAnnotation(
                                                                id="ANN.DITEM.KEEP",
                                                                seqNum=1,
                                                                comment="Active item note",
                                                            ),
                                                            OdmAnnotation(
                                                                id="ANN.DITEM.REM",
                                                                seqNum=2,
                                                                transactionType="Remove",
                                                                comment="Removed item note",
                                                            ),
                                                        ),
                                                    ),
                                                    OdmItemData(
                                                        itemOID="HEIGHT",
                                                        value="180",
                                                        transactionType="Remove",
                                                    ),
                                                ),
                                            ),
                                        ),
                                    ),
                                ),
                            ),
                        ),
                        forms=(
                            OdmFormData(
                                formOID="AE",
                                formRepeatKey="U1",
                                transactionType="Remove",
                            ),
                            OdmFormData(
                                formOID="AE",
                                formRepeatKey="U_GHOST",
                                transactionType="Remove",
                            ),
                        ),
                    ),
                ),
            ),
        ),
    )

    prior_snapshot = prior.model_dump()
    delta_snapshot = delta.model_dump()

    merged = merge_odm_archives(prior, delta)

    # Inputs must never be mutated
    assert prior.model_dump() == prior_snapshot
    assert delta.model_dump() == delta_snapshot

    # Zero Remove nodes anywhere in Snapshot result
    _assert_no_remove_nodes_in_odm_archive(merged)

    # ClinicalData checks
    cd = merged.clinical_data[0]
    assert [ar.id for ar in cd.audit_records] == ["AR.PRIOR", "AR.DELTA"]
    assert [sig.id for sig in cd.signatures] == ["SIG.PRIOR", "SIG.DELTA"]
    assert [(a.id, a.seq_num) for a in cd.annotations] == [("ANN.CLIN.KEEP", 1)]
    assert [s.subject_key for s in cd.subjects] == ["SUBJ-KEEP"]

    subj = cd.subjects[0]
    assert [(a.id, a.seq_num) for a in subj.annotations] == [("ANN.SUBJ.KEEP", 1)]
    assert subj.forms == ()
    assert [se.study_event_oid for se in subj.study_events] == ["SE.KEEP"]

    se = subj.study_events[0]
    assert [fd.form_oid for fd in se.forms] == ["VS"]

    vs_form = se.forms[0]
    assert [(ig.item_group_oid, ig.item_group_repeat_key) for ig in vs_form.item_groups] == [
        ("IG.VS", "11"),
        ("IG.VS", "12"),
    ]
    ig11, ig12 = vs_form.item_groups
    assert [(a.id, a.seq_num) for a in ig11.annotations] == [("ANN.IG.KEEP", 1)]
    assert [it.item_oid for it in ig11.items] == ["WEIGHT"]
    assert [(a.id, a.seq_num) for a in ig11.items[0].annotations] == [("ANN.DITEM.KEEP", 1)]
    assert ig12.annotations == ()
    assert [it.item_oid for it in ig12.items] == ["WEIGHT"]
    assert ig12.items[0].annotations == ()

    # ReferenceData checks
    ref = merged.reference_data[0]
    assert [ar.id for ar in ref.audit_records] == ["AR.PRIOR", "AR.DELTA"]
    assert [sig.id for sig in ref.signatures] == ["SIG.PRIOR", "SIG.DELTA"]
    assert [(a.id, a.seq_num) for a in ref.annotations] == [("ANN.REF.KEEP", 1)]
    assert [(ig.item_group_oid, ig.item_group_repeat_key) for ig in ref.item_groups] == [
        ("IG.REF.KEEP", "R2")
    ]
    assert [(a.id, a.seq_num) for a in ref.item_groups[0].annotations] == [("ANN.RIG.KEEP", 1)]
    assert [it.item_oid for it in ref.item_groups[0].items] == ["WEIGHT"]

    assert validate_odm_xml(to_odm_xml(merged)) == []


def test_merge_odm_archives_snapshot_sanitizes_unmatched_active_delta_subtrees() -> None:
    """Snapshot merge recursively sanitizes unmatched active delta subtrees so nested Remove nodes never leak."""
    from imednet.datadict import (
        DataDictionary,
        OdmAnnotation,
        OdmArchive,
        OdmClinicalData,
        OdmFormData,
        OdmItemData,
        OdmItemGroupData,
        OdmReferenceData,
        OdmStudyEventData,
        OdmSubjectData,
        merge_odm_archives,
        to_odm_xml,
        validate_odm_xml,
    )
    from imednet.datadict.models import Form as DdForm
    from imednet.datadict.models import Metadata as DdMetadata
    from imednet.datadict.models import Variable as DdVariable

    dd = DataDictionary(
        metadata=DdMetadata(studyKey="S.SUBTREE"),
        forms=[
            DdForm(
                formKey="VS",
                formName="Vital Signs",
                variables=[
                    DdVariable(variableName="WEIGHT", label="Weight", variableType="Float"),
                    DdVariable(variableName="HEIGHT", label="Height", variableType="Float"),
                ],
            )
        ],
    )
    prior = OdmArchive(
        fileOID="ODM.S.SUBTREE",
        fileType="Snapshot",
        creationDateTime="2026-02-01T12:00:00Z",
        metaDataVersionOID="MDV.001",
        dataDictionary=dd,
    )
    delta = OdmArchive(
        fileOID="ODM.S.SUBTREE",
        fileType="Snapshot",
        creationDateTime="2026-02-05T12:00:00Z",
        metaDataVersionOID="MDV.001",
        dataDictionary=dd,
        referenceData=(
            OdmReferenceData(
                studyOID="S.SUBTREE",
                metaDataVersionOID="MDV.001",
                annotations=(
                    OdmAnnotation(id="ANN.R.KEEP", seqNum=1, comment="Keep"),
                    OdmAnnotation(id="ANN.R.REM", seqNum=2, transactionType="Remove"),
                ),
                itemGroups=(
                    OdmItemGroupData(
                        itemGroupOID="IG.REF.REM",
                        itemGroupRepeatKey="1",
                        transactionType="Remove",
                    ),
                    OdmItemGroupData(
                        itemGroupOID="IG.REF.ACT",
                        itemGroupRepeatKey="2",
                        annotations=(
                            OdmAnnotation(id="ANN.RIG.REM", seqNum=1, transactionType="Remove"),
                        ),
                        items=(
                            OdmItemData(itemOID="WEIGHT", value="50"),
                            OdmItemData(itemOID="HEIGHT", value="160", transactionType="Remove"),
                        ),
                    ),
                ),
            ),
            OdmReferenceData(
                studyOID="S.SUBTREE.EMPTY",
                metaDataVersionOID="MDV.001",
                annotations=(
                    OdmAnnotation(id="ANN.R.ONLY_REM", seqNum=1, transactionType="Remove"),
                ),
                itemGroups=(
                    OdmItemGroupData(
                        itemGroupOID="IG.REF.ONLY_REM",
                        itemGroupRepeatKey="1",
                        transactionType="Remove",
                    ),
                ),
            ),
        ),
        clinicalData=(
            OdmClinicalData(
                studyOID="S.SUBTREE",
                metaDataVersionOID="MDV.001",
                annotations=(
                    OdmAnnotation(id="ANN.C.KEEP", seqNum=1, comment="Keep"),
                    OdmAnnotation(id="ANN.C.REM", seqNum=2, transactionType="Remove"),
                ),
                subjects=(
                    OdmSubjectData(subjectKey="SUBJ-REM", transactionType="Remove"),
                    OdmSubjectData(
                        subjectKey="SUBJ-ACT",
                        annotations=(
                            OdmAnnotation(id="ANN.S.REM", seqNum=1, transactionType="Remove"),
                        ),
                        studyEvents=(
                            OdmStudyEventData(studyEventOID="SE.REM", transactionType="Remove"),
                            OdmStudyEventData(
                                studyEventOID="SE.EMPTY_AFTER_SANITIZE",
                                annotations=(
                                    OdmAnnotation(
                                        id="ANN.SE.REM", seqNum=1, transactionType="Remove"
                                    ),
                                ),
                                forms=(OdmFormData(formOID="VS", transactionType="Remove"),),
                            ),
                            OdmStudyEventData(
                                studyEventOID="SE.ACT",
                                forms=(
                                    OdmFormData(
                                        formOID="VS",
                                        formRepeatKey="REM",
                                        transactionType="Remove",
                                    ),
                                    OdmFormData(
                                        formOID="VS",
                                        formRepeatKey="ONLY_REM_IG",
                                        itemGroups=(
                                            OdmItemGroupData(
                                                itemGroupOID="IG.VS",
                                                itemGroupRepeatKey="99",
                                                transactionType="Remove",
                                            ),
                                        ),
                                    ),
                                    OdmFormData(
                                        formOID="VS",
                                        formRepeatKey="ACT",
                                        annotations=(
                                            OdmAnnotation(
                                                id="ANN.F.REM",
                                                seqNum=1,
                                                transactionType="Remove",
                                            ),
                                        ),
                                        itemGroups=(
                                            OdmItemGroupData(
                                                itemGroupOID="IG.VS",
                                                itemGroupRepeatKey="1",
                                                transactionType="Remove",
                                            ),
                                            OdmItemGroupData(
                                                itemGroupOID="IG.VS",
                                                itemGroupRepeatKey="2",
                                                annotations=(
                                                    OdmAnnotation(
                                                        id="ANN.IG.REM",
                                                        seqNum=1,
                                                        transactionType="Remove",
                                                    ),
                                                ),
                                                items=(
                                                    OdmItemData(
                                                        itemOID="WEIGHT",
                                                        value="60",
                                                        annotations=(
                                                            OdmAnnotation(
                                                                id="ANN.IT.REM",
                                                                seqNum=1,
                                                                transactionType="Remove",
                                                            ),
                                                        ),
                                                    ),
                                                    OdmItemData(
                                                        itemOID="HEIGHT",
                                                        value="170",
                                                        transactionType="Remove",
                                                    ),
                                                ),
                                            ),
                                        ),
                                    ),
                                ),
                            ),
                        ),
                        forms=(
                            OdmFormData(
                                formOID="VS",
                                formRepeatKey="U_REM",
                                transactionType="Remove",
                            ),
                        ),
                    ),
                ),
            ),
        ),
    )

    merged = merge_odm_archives(prior, delta)
    _assert_no_remove_nodes_in_odm_archive(merged)

    assert len(merged.reference_data) == 1
    ref = merged.reference_data[0]
    assert [(a.id, a.seq_num) for a in ref.annotations] == [("ANN.R.KEEP", 1)]
    assert [(ig.item_group_oid, ig.item_group_repeat_key) for ig in ref.item_groups] == [
        ("IG.REF.ACT", "2")
    ]
    assert [it.item_oid for it in ref.item_groups[0].items] == ["WEIGHT"]

    cd = merged.clinical_data[0]
    assert [(a.id, a.seq_num) for a in cd.annotations] == [("ANN.C.KEEP", 1)]
    assert [s.subject_key for s in cd.subjects] == ["SUBJ-ACT"]
    subj = cd.subjects[0]
    assert subj.annotations == ()
    assert subj.forms == ()
    assert [se.study_event_oid for se in subj.study_events] == ["SE.ACT"]
    forms = subj.study_events[0].forms
    assert [(f.form_oid, f.form_repeat_key) for f in forms] == [("VS", "ACT")]
    assert forms[0].annotations == ()
    assert [(ig.item_group_oid, ig.item_group_repeat_key) for ig in forms[0].item_groups] == [
        ("IG.VS", "2")
    ]
    assert [it.item_oid for it in forms[0].item_groups[0].items] == ["WEIGHT"]
    assert forms[0].item_groups[0].items[0].annotations == ()
    assert validate_odm_xml(to_odm_xml(merged)) == []


def test_merge_odm_archives_snapshot_empty_container_pruning_with_evidence() -> None:
    """Forms and events holding only removed annotations are pruned, while those with signatures or audit records stay intact."""
    from imednet.datadict import (
        DataDictionary,
        OdmAnnotation,
        OdmArchive,
        OdmAuditRecord,
        OdmClinicalData,
        OdmFormData,
        OdmItemData,
        OdmItemGroupData,
        OdmSignature,
        OdmStudyEventData,
        OdmSubjectData,
        merge_odm_archives,
    )
    from imednet.datadict.models import Form as DdForm
    from imednet.datadict.models import Metadata as DdMetadata
    from imednet.datadict.models import Variable as DdVariable

    dd = DataDictionary(
        metadata=DdMetadata(studyKey="S.EVID"),
        forms=[
            DdForm(
                formKey="VS",
                formName="Vital Signs",
                variables=[DdVariable(variableName="WEIGHT", label="Weight", variableType="Float")],
            )
        ],
    )
    audit = OdmAuditRecord(
        id="AR.1",
        userOID="USR.1",
        locationOID="LOC.1",
        dateTimeStamp="2026-02-01T10:00:00Z",
    )
    sig = OdmSignature(
        id="SIG.1",
        userOID="USR.1",
        locationOID="LOC.1",
        signatureOID="SD.1",
        dateTimeStamp="2026-02-01T10:05:00Z",
    )

    prior = OdmArchive(
        fileOID="ODM.S.EVID",
        fileType="Snapshot",
        creationDateTime="2026-02-01T12:00:00Z",
        metaDataVersionOID="MDV.001",
        dataDictionary=dd,
        clinicalData=(
            OdmClinicalData(
                studyOID="S.EVID",
                metaDataVersionOID="MDV.001",
                subjects=(
                    OdmSubjectData(
                        subjectKey="SUBJ-1",
                        studyEvents=(
                            # Unmatched prior event with only a Remove annotation -> pruned
                            OdmStudyEventData(
                                studyEventOID="SE.PRIOR_ONLY_REM_ANN",
                                annotations=(
                                    OdmAnnotation(
                                        id="ANN.SE.P", seqNum=1, transactionType="Remove"
                                    ),
                                ),
                            ),
                            # Matched event whose form & annotation are removed, no evidence -> pruned
                            OdmStudyEventData(
                                studyEventOID="SE.PRUNED",
                                annotations=(OdmAnnotation(id="ANN.SE.1", seqNum=1, comment="x"),),
                                forms=(
                                    OdmFormData(
                                        formOID="VS",
                                        formRepeatKey="F1",
                                        annotations=(
                                            OdmAnnotation(id="ANN.F.1", seqNum=1, comment="x"),
                                        ),
                                        itemGroups=(
                                            OdmItemGroupData(
                                                itemGroupOID="IG.VS",
                                                itemGroupRepeatKey="1",
                                                items=(OdmItemData(itemOID="WEIGHT", value="70"),),
                                            ),
                                        ),
                                    ),
                                ),
                            ),
                            # Matched event with audit_record and form with signature -> both kept
                            OdmStudyEventData(
                                studyEventOID="SE.KEPT_EVIDENCE",
                                auditRecord=audit,
                                annotations=(OdmAnnotation(id="ANN.SE.2", seqNum=1, comment="x"),),
                                forms=(
                                    # Unmatched prior form with only a Remove annotation -> pruned
                                    OdmFormData(
                                        formOID="VS",
                                        formRepeatKey="PRIOR_REM_ANN",
                                        annotations=(
                                            OdmAnnotation(
                                                id="ANN.F.P", seqNum=1, transactionType="Remove"
                                            ),
                                        ),
                                    ),
                                    # Matched form with signature -> kept even after IG & ann removed
                                    OdmFormData(
                                        formOID="VS",
                                        formRepeatKey="SIGNED",
                                        signature=sig,
                                        annotations=(
                                            OdmAnnotation(id="ANN.F.2", seqNum=1, comment="x"),
                                        ),
                                        itemGroups=(
                                            OdmItemGroupData(
                                                itemGroupOID="IG.VS",
                                                itemGroupRepeatKey="2",
                                                items=(OdmItemData(itemOID="WEIGHT", value="71"),),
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

    delta = OdmArchive(
        fileOID="ODM.S.EVID",
        fileType="Snapshot",
        creationDateTime="2026-02-05T12:00:00Z",
        metaDataVersionOID="MDV.001",
        dataDictionary=dd,
        clinicalData=(
            OdmClinicalData(
                studyOID="S.EVID",
                metaDataVersionOID="MDV.001",
                subjects=(
                    OdmSubjectData(
                        subjectKey="SUBJ-1",
                        studyEvents=(
                            OdmStudyEventData(
                                studyEventOID="SE.PRUNED",
                                annotations=(
                                    OdmAnnotation(
                                        id="ANN.SE.1", seqNum=1, transactionType="Remove"
                                    ),
                                ),
                                forms=(
                                    OdmFormData(
                                        formOID="VS",
                                        formRepeatKey="F1",
                                        annotations=(
                                            OdmAnnotation(
                                                id="ANN.F.1", seqNum=1, transactionType="Remove"
                                            ),
                                        ),
                                        itemGroups=(
                                            OdmItemGroupData(
                                                itemGroupOID="IG.VS",
                                                itemGroupRepeatKey="1",
                                                transactionType="Remove",
                                            ),
                                        ),
                                    ),
                                ),
                            ),
                            OdmStudyEventData(
                                studyEventOID="SE.KEPT_EVIDENCE",
                                annotations=(
                                    OdmAnnotation(
                                        id="ANN.SE.2", seqNum=1, transactionType="Remove"
                                    ),
                                ),
                                forms=(
                                    OdmFormData(
                                        formOID="VS",
                                        formRepeatKey="SIGNED",
                                        annotations=(
                                            OdmAnnotation(
                                                id="ANN.F.2", seqNum=1, transactionType="Remove"
                                            ),
                                        ),
                                        itemGroups=(
                                            OdmItemGroupData(
                                                itemGroupOID="IG.VS",
                                                itemGroupRepeatKey="2",
                                                transactionType="Remove",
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

    merged = merge_odm_archives(prior, delta)
    _assert_no_remove_nodes_in_odm_archive(merged)

    events = merged.clinical_data[0].subjects[0].study_events
    assert [se.study_event_oid for se in events] == ["SE.KEPT_EVIDENCE"]
    kept_se = events[0]
    assert kept_se.audit_record == audit
    assert kept_se.annotations == ()
    assert [(f.form_oid, f.form_repeat_key) for f in kept_se.forms] == [("VS", "SIGNED")]
    assert kept_se.forms[0].signature == sig
    assert kept_se.forms[0].annotations == ()
    assert kept_se.forms[0].item_groups == ()


def test_merge_odm_archives_transactional_retains_delta_remove_and_compliance_pools() -> None:
    """Transactional merges retain delta Remove nodes across clinical, reference, and annotation layers."""
    from imednet.datadict import (
        DataDictionary,
        OdmAnnotation,
        OdmArchive,
        OdmAuditRecord,
        OdmClinicalData,
        OdmFormData,
        OdmItemData,
        OdmItemGroupData,
        OdmReferenceData,
        OdmSignature,
        OdmStudyEventData,
        OdmSubjectData,
        merge_odm_archives,
        to_odm_xml,
        validate_odm_xml,
    )
    from imednet.datadict.models import Form as DdForm
    from imednet.datadict.models import Metadata as DdMetadata
    from imednet.datadict.models import Variable as DdVariable

    dd = DataDictionary(
        metadata=DdMetadata(studyKey="S.TX"),
        forms=[
            DdForm(
                formKey="VS",
                formName="Vital Signs",
                variables=[DdVariable(variableName="WEIGHT", label="Weight", variableType="Float")],
            )
        ],
    )
    audit = OdmAuditRecord(
        id="AR.TX.1",
        userOID="USR.1",
        locationOID="LOC.1",
        dateTimeStamp="2026-02-01T10:00:00Z",
    )
    sig = OdmSignature(
        id="SIG.TX.1",
        userOID="USR.1",
        locationOID="LOC.1",
        signatureOID="SD.1",
        dateTimeStamp="2026-02-01T10:05:00Z",
    )

    prior = OdmArchive(
        fileOID="ODM.S.TX",
        fileType="Transactional",
        creationDateTime="2026-02-01T12:00:00Z",
        metaDataVersionOID="MDV.001",
        dataDictionary=dd,
        referenceData=(
            OdmReferenceData(
                studyOID="S.TX",
                metaDataVersionOID="MDV.001",
                auditRecords=(audit,),
                signatures=(sig,),
                annotations=(OdmAnnotation(id="ANN.REF.1", seqNum=1, comment="Ref"),),
                itemGroups=(
                    OdmItemGroupData(
                        itemGroupOID="IG.REF",
                        itemGroupRepeatKey=None,
                        items=(OdmItemData(itemOID="WEIGHT", value="10"),),
                    ),
                ),
            ),
        ),
        clinicalData=(
            OdmClinicalData(
                studyOID="S.TX",
                metaDataVersionOID="MDV.001",
                auditRecords=(audit,),
                signatures=(sig,),
                annotations=(OdmAnnotation(id="ANN.C.1", seqNum=1, comment="Clin"),),
                subjects=(
                    OdmSubjectData(
                        subjectKey="SUBJ-1",
                        studyEvents=(
                            OdmStudyEventData(
                                studyEventOID="SE.V1",
                                forms=(
                                    OdmFormData(
                                        formOID="VS",
                                        itemGroups=(
                                            OdmItemGroupData(
                                                itemGroupOID="IG.VS",
                                                itemGroupRepeatKey="1",
                                                items=(OdmItemData(itemOID="WEIGHT", value="70"),),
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

    delta = OdmArchive(
        fileOID="ODM.S.TX",
        fileType="Transactional",
        creationDateTime="2026-02-05T12:00:00Z",
        metaDataVersionOID="MDV.001",
        dataDictionary=dd,
        referenceData=(
            OdmReferenceData(
                studyOID="S.TX",
                metaDataVersionOID="MDV.001",
                annotations=(OdmAnnotation(id="ANN.REF.1", seqNum=1, transactionType="Remove"),),
                itemGroups=(
                    OdmItemGroupData(
                        itemGroupOID="IG.REF",
                        itemGroupRepeatKey=None,
                        transactionType="Remove",
                    ),
                ),
            ),
        ),
        clinicalData=(
            OdmClinicalData(
                studyOID="S.TX",
                metaDataVersionOID="MDV.001",
                annotations=(OdmAnnotation(id="ANN.C.1", seqNum=1, transactionType="Remove"),),
                subjects=(
                    OdmSubjectData(subjectKey="SUBJ-1", transactionType="Remove"),
                    OdmSubjectData(subjectKey="SUBJ-2", transactionType="Remove"),
                ),
            ),
        ),
    )

    merged = merge_odm_archives(prior, delta)
    assert merged.file_type == "Transactional"
    cd = merged.clinical_data[0]
    assert [ar.id for ar in cd.audit_records] == ["AR.TX.1"]
    assert [s.id for s in cd.signatures] == ["SIG.TX.1"]
    assert [(a.id, a.transaction_type) for a in cd.annotations] == [("ANN.C.1", "Remove")]
    assert [(s.subject_key, s.transaction_type) for s in cd.subjects] == [
        ("SUBJ-1", "Remove"),
        ("SUBJ-2", "Remove"),
    ]
    ref = merged.reference_data[0]
    assert [(a.id, a.transaction_type) for a in ref.annotations] == [("ANN.REF.1", "Remove")]
    assert [(ig.item_group_oid, ig.transaction_type) for ig in ref.item_groups] == [
        ("IG.REF", "Remove")
    ]
    assert validate_odm_xml(to_odm_xml(merged)) == []


def test_count_odm_archive_item_groups_matches_emitted_xml() -> None:
    """_count_odm_archive_item_groups matches emitted ItemGroupData elements for unmerged, merged Snapshot, and Transactional archives."""
    import io
    import xml.etree.ElementTree as ET

    from imednet.datadict import (
        DataDictionary,
        OdmArchive,
        OdmClinicalData,
        OdmFormData,
        OdmItemData,
        OdmItemGroupData,
        OdmReferenceData,
        OdmStudyEventData,
        OdmSubjectData,
        merge_odm_archives,
        write_odm_xml_stream,
    )
    from imednet.datadict.models import Form as DdForm
    from imednet.datadict.models import Metadata as DdMetadata
    from imednet.datadict.models import Variable as DdVariable
    from imednet.integrations.cdisc_export import _count_odm_archive_item_groups

    dd = DataDictionary(
        metadata=DdMetadata(studyKey="S.CNT"),
        forms=[
            DdForm(
                formKey="VS",
                formName="Vital Signs",
                variables=[DdVariable(variableName="WEIGHT", label="Weight", variableType="Float")],
            )
        ],
    )
    ig_active = OdmItemGroupData(
        itemGroupOID="IG.VS",
        itemGroupRepeatKey="1",
        items=(OdmItemData(itemOID="WEIGHT", value="70"),),
    )
    ig_remove = OdmItemGroupData(
        itemGroupOID="IG.VS",
        itemGroupRepeatKey="2",
        transactionType="Remove",
        items=(OdmItemData(itemOID="WEIGHT", value="71"),),
    )

    unmerged_snapshot = OdmArchive(
        fileOID="ODM.S.CNT",
        fileType="Snapshot",
        creationDateTime="2026-02-01T12:00:00Z",
        metaDataVersionOID="MDV.001",
        dataDictionary=dd,
        referenceData=(
            OdmReferenceData(
                studyOID="S.CNT",
                metaDataVersionOID="MDV.001",
                itemGroups=(ig_active, ig_remove),
            ),
        ),
        clinicalData=(
            OdmClinicalData(
                studyOID="S.CNT",
                metaDataVersionOID="MDV.001",
                subjects=(
                    # Removed subject with active child IG -> 0 counted
                    OdmSubjectData(
                        subjectKey="SUBJ-REM",
                        transactionType="Remove",
                        studyEvents=(
                            OdmStudyEventData(
                                studyEventOID="SE.V1",
                                forms=(OdmFormData(formOID="VS", itemGroups=(ig_active,)),),
                            ),
                        ),
                    ),
                    OdmSubjectData(
                        subjectKey="SUBJ-ACT",
                        studyEvents=(
                            # Removed event with active child IG -> 0 counted
                            OdmStudyEventData(
                                studyEventOID="SE.REM",
                                transactionType="Remove",
                                forms=(OdmFormData(formOID="VS", itemGroups=(ig_active,)),),
                            ),
                            OdmStudyEventData(
                                studyEventOID="SE.ACT",
                                forms=(
                                    # Removed form with active child IG -> 0 counted
                                    OdmFormData(
                                        formOID="VS",
                                        formRepeatKey="REM",
                                        transactionType="Remove",
                                        itemGroups=(ig_active,),
                                    ),
                                    # Active form with 1 active + 1 Remove IG -> 1 counted
                                    OdmFormData(
                                        formOID="VS",
                                        formRepeatKey="ACT",
                                        itemGroups=(ig_active, ig_remove),
                                    ),
                                ),
                            ),
                        ),
                        forms=(
                            # Removed unscheduled form with active IG -> 0 counted
                            OdmFormData(
                                formOID="VS",
                                formRepeatKey="U_REM",
                                transactionType="Remove",
                                itemGroups=(ig_active,),
                            ),
                            # Active unscheduled form with 1 active + 1 Remove IG -> 1 counted
                            OdmFormData(
                                formOID="VS",
                                formRepeatKey="U_ACT",
                                itemGroups=(ig_active, ig_remove),
                            ),
                        ),
                    ),
                ),
            ),
        ),
    )

    def _emitted_ig_count(archive: OdmArchive) -> int:
        buf = io.StringIO()
        write_odm_xml_stream(archive, buf)
        root = ET.fromstring(buf.getvalue())
        return sum(1 for elem in root.iter() if elem.tag.endswith("}ItemGroupData"))

    # 1 reference active + 1 scheduled clinical active + 1 unscheduled clinical active = 3
    assert _count_odm_archive_item_groups(unmerged_snapshot) == 3
    assert _emitted_ig_count(unmerged_snapshot) == 3

    # Transactional counts every ItemGroupData (2 ref + 8 clinical = 10)
    unmerged_tx = unmerged_snapshot.model_copy(update={"file_type": "Transactional"})
    assert _count_odm_archive_item_groups(unmerged_tx) == 10
    assert _emitted_ig_count(unmerged_tx) == 10

    # Merged Snapshot where delta removes all prior records -> 0 counted and 0 emitted
    prior_repro = OdmArchive(
        fileOID="ODM.S.REPRO",
        fileType="Snapshot",
        creationDateTime="2026-02-01T12:00:00Z",
        metaDataVersionOID="MDV.001",
        dataDictionary=dd,
        referenceData=(
            OdmReferenceData(
                studyOID="S.CNT",
                metaDataVersionOID="MDV.001",
                itemGroups=(ig_active,),
            ),
        ),
        clinicalData=(
            OdmClinicalData(
                studyOID="S.CNT",
                metaDataVersionOID="MDV.001",
                subjects=(
                    OdmSubjectData(
                        subjectKey="SUBJ-1",
                        studyEvents=(
                            OdmStudyEventData(
                                studyEventOID="SE.V1",
                                forms=(OdmFormData(formOID="VS", itemGroups=(ig_active,)),),
                            ),
                        ),
                    ),
                ),
            ),
        ),
    )
    delta_repro = OdmArchive(
        fileOID="ODM.S.REPRO",
        fileType="Snapshot",
        creationDateTime="2026-02-05T12:00:00Z",
        metaDataVersionOID="MDV.001",
        dataDictionary=dd,
        referenceData=(
            OdmReferenceData(
                studyOID="S.CNT",
                metaDataVersionOID="MDV.001",
                itemGroups=(ig_active.model_copy(update={"transaction_type": "Remove"}),),
            ),
        ),
        clinicalData=(
            OdmClinicalData(
                studyOID="S.CNT",
                metaDataVersionOID="MDV.001",
                subjects=(
                    OdmSubjectData(
                        subjectKey="SUBJ-1",
                        studyEvents=(
                            OdmStudyEventData(
                                studyEventOID="SE.V1",
                                forms=(
                                    OdmFormData(
                                        formOID="VS",
                                        itemGroups=(
                                            ig_active.model_copy(
                                                update={"transaction_type": "Remove"}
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
    merged_repro = merge_odm_archives(prior_repro, delta_repro)
    _assert_no_remove_nodes_in_odm_archive(merged_repro)
    assert _count_odm_archive_item_groups(merged_repro) == 0
    assert _emitted_ig_count(merged_repro) == 0


def test_odm_archive_sink_flush_snapshot_manifest_row_count_matches_emitted_xml(
    tmp_path: Path,
) -> None:
    """_OdmArchiveSink.flush passes validate_odm_xml and writes manifest row_count matching emitted ItemGroupData count."""
    import json
    import xml.etree.ElementTree as ET

    from imednet.datadict import (
        OdmItemData,
        OdmItemGroupData,
        OdmReferenceData,
        validate_odm_xml,
    )
    from imednet.integrations.cdisc_export import _OdmArchiveSink

    study = Study(study_key="S_FLUSH_CNT", study_name="Flush Count Study")
    forms = [Form(form_id=1, form_key="VS", form_name="Vital Signs")]
    variables = [
        Variable(
            variable_id=1,
            variable_name="WEIGHT",
            label="Weight",
            variable_type="float",
            form_id=1,
            form_key="VS",
        )
    ]
    subjects = [Subject(subject_key="SUBJ-1", site_id=1, site_name="Site 1")]

    sdk = MagicMock()
    sdk.studies.list.return_value = [study]
    sdk.forms.list.return_value = forms
    sdk.variables.list.return_value = variables
    sdk.intervals.list.return_value = []
    sdk.sites.list.return_value = []
    sdk.users.list.return_value = []
    sdk.subjects.list.return_value = subjects
    sdk.visits.list.return_value = []
    sdk.record_revisions.list.return_value = []
    sdk.queries.list.return_value = []

    rec1 = Record(
        record_id=101,
        study_key="S_FLUSH_CNT",
        subject_key="SUBJ-1",
        site_id=1,
        form_id=1,
        form_key="VS",
        record_data={"WEIGHT": 70.5},
    )
    rec2 = Record(
        record_id=102,
        study_key="S_FLUSH_CNT",
        subject_key="SUBJ-1",
        site_id=1,
        form_id=1,
        form_key="VS",
        record_data={"WEIGHT": 72.0},
    )

    ref_prior = (
        OdmReferenceData(
            studyOID="S_FLUSH_CNT",
            metaDataVersionOID="MDV.001",
            itemGroups=(
                OdmItemGroupData(
                    itemGroupOID="IG.REF.LAB",
                    itemGroupRepeatKey="R1",
                    items=(OdmItemData(itemOID="WEIGHT", value="10"),),
                ),
            ),
        ),
    )
    ref_delta_remove = (
        OdmReferenceData(
            studyOID="S_FLUSH_CNT",
            metaDataVersionOID="MDV.001",
            itemGroups=(
                OdmItemGroupData(
                    itemGroupOID="IG.REF.LAB",
                    itemGroupRepeatKey="R1",
                    transactionType="Remove",
                ),
            ),
        ),
    )

    odm_path = tmp_path / "study.odm.xml"
    manifest_path = tmp_path / "manifest.jsonl"
    cfg = SinkConfig(
        study_key="S_FLUSH_CNT",
        incremental=True,
        idempotent=True,
        mask_phi=False,
        include_deleted=False,
    )

    sink1 = _OdmArchiveSink(
        sdk,
        "S_FLUSH_CNT",
        odm_path,
        cfg,
        reference_data=ref_prior,
        manifest_path=str(manifest_path),
    )
    sink1.write_batch([rec1, rec2], batch_id="b1")
    sink1.flush()

    # Incremental Snapshot flush: rec2 is voided and reference item group is removed by delta Remove
    sink2 = _OdmArchiveSink(
        sdk,
        "S_FLUSH_CNT",
        odm_path,
        cfg,
        reference_data=ref_delta_remove,
        manifest_path=str(manifest_path),
    )
    sink2.reconcile_deleted([rec2], batch_id="b2")
    sink2.flush()

    assert validate_odm_xml(odm_path) == []
    xml_text = odm_path.read_text(encoding="utf-8")
    assert 'FileType="Snapshot"' in xml_text
    assert 'TransactionType="Remove"' not in xml_text
    root = ET.fromstring(xml_text)
    emitted_ig_count = sum(1 for elem in root.iter() if elem.tag.endswith("}ItemGroupData"))
    assert emitted_ig_count == 1

    manifest_entries = [
        json.loads(line)
        for line in manifest_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(manifest_entries) == 2
    assert manifest_entries[-1]["row_count"] == emitted_ig_count
