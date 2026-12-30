"""Unit tests for Hive Parquet full-refresh idempotency, rollback safety, and JSONL manifests."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import httpx
import pandas as pd
import pytest
import respx

import imednet.integrations.parquet as parquet_mod
from imednet.integrations.parquet import async_export_to_hive_parquet, export_to_hive_parquet
from imednet.integrations.parquet_engine import PyArrowDatasetPartitionedStorageEngine
from imednet.integrations.sink_base import SinkConfig
from imednet.models.forms import Form
from imednet.models.records import Record
from imednet.models.variables import Variable
from imednet.sdk import ImednetSDK


def _read_manifest_entries(manifest_path: Path) -> list[dict[str, Any]]:
    """Parse JSONL manifest records written by export_to_hive_parquet."""
    assert manifest_path.exists()
    lines = [ln for ln in manifest_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    return [json.loads(ln) for ln in lines]


@respx.mock
def test_hive_parquet_single_pass_router_idempotency_sibling_isolation_and_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify full idempotent=True reruns replace prior partition batches, remove vanished forms, keep sibling studies, and log JSONL manifests."""
    pytest.importorskip("pyarrow")
    import imednet_workflows.cached_loader as cached_loader_mod

    monkeypatch.setattr(cached_loader_mod, "DEFAULT_CACHE_DIR", tmp_path / "loader_cache")
    base_dir = tmp_path / "hive_lake"
    manifest_file = tmp_path / "audit" / "hive.manifest.jsonl"

    # Seed a sibling study partition to ensure STUDY_A cleanup never touches STUDY_B.
    sibling_part = base_dir / "study_key=STUDY_B" / "form_key=DM"
    sibling_part.mkdir(parents=True)
    sibling_file = sibling_part / "STUDY_B_DM_batch_0.parquet"
    pd.DataFrame([{"recordId": 999, "AGE": 77}]).to_parquet(sibling_file, index=False)

    current_forms: list[dict[str, Any]] = [
        {"studyKey": "STUDY_A", "formId": 10, "formKey": "DM", "formName": "Demographics"},
        {"studyKey": "STUDY_A", "formId": 20, "formKey": "VS", "formName": "Vitals"},
    ]
    current_records: list[dict[str, Any]] = [
        {
            "studyKey": "STUDY_A",
            "recordId": 1,
            "subjectId": 1,
            "subjectKey": "S01",
            "formId": 10,
            "formKey": "DM",
            "deleted": False,
            "dateModified": "2026-06-01 10:00:00",
            "recordData": {"AGE": 35, "patientName": "Unmasked Name"},
        },
        {
            "studyKey": "STUDY_A",
            "recordId": 2,
            "subjectId": 1,
            "subjectKey": "S01",
            "formId": 20,
            "formKey": "VS",
            "deleted": False,
            "dateModified": "2026-06-01 10:05:00",
            "recordData": {"HR": 64},
        },
    ]

    respx.get("https://edc.prod.imednetapi.com/api/v1/edc/studies/STUDY_A/forms").mock(
        side_effect=lambda _req: httpx.Response(200, json={"data": current_forms})
    )
    respx.get("https://edc.prod.imednetapi.com/api/v1/edc/studies/STUDY_A/variables").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "studyKey": "STUDY_A",
                        "variableId": 1,
                        "variableName": "AGE",
                        "label": "Age",
                        "formId": 10,
                        "formKey": "DM",
                    },
                    {
                        "studyKey": "STUDY_A",
                        "variableId": 2,
                        "variableName": "patientName",
                        "label": "Name",
                        "formId": 10,
                        "formKey": "DM",
                    },
                    {
                        "studyKey": "STUDY_A",
                        "variableId": 3,
                        "variableName": "HR",
                        "label": "Heart Rate",
                        "formId": 20,
                        "formKey": "VS",
                    },
                ]
            },
        )
    )
    respx.get("https://edc.prod.imednetapi.com/api/v1/edc/studies/STUDY_A/intervals").mock(
        return_value=httpx.Response(200, json={"data": []})
    )
    respx.get("https://edc.prod.imednetapi.com/api/v1/edc/studies/STUDY_A/records").mock(
        side_effect=lambda _req: httpx.Response(
            200,
            json={
                "pagination": {
                    "currentPage": 0,
                    "size": 25,
                    "totalPages": 1,
                    "totalElements": len(current_records),
                },
                "data": current_records,
            },
        )
    )

    cfg = SinkConfig(
        study_key="STUDY_A",
        mask_phi=False,
        extra={"manifest_path": str(manifest_file)},
    )

    with ImednetSDK(api_key="k", security_key="s") as sdk:
        export_to_hive_parquet(sdk, "STUDY_A", str(base_dir), config=cfg)

        dm_part = base_dir / "study_key=STUDY_A" / "form_key=DM"
        vs_part = base_dir / "study_key=STUDY_A" / "form_key=VS"
        run1_dm_files = sorted(dm_part.rglob("*.parquet"))
        run1_vs_files = sorted(vs_part.rglob("*.parquet"))
        assert len(run1_dm_files) == 1
        assert len(run1_vs_files) == 1
        assert pd.read_parquet(run1_dm_files[0])["patientName"].iloc[0] == "Unmasked Name"

        # Run 2: update AGE and void VS record -> old DM batch replaced and empty VS partition removed.
        current_records[:] = [
            {
                "studyKey": "STUDY_A",
                "recordId": 1,
                "subjectId": 1,
                "subjectKey": "S01",
                "formId": 10,
                "formKey": "DM",
                "deleted": False,
                "dateModified": "2026-06-02 10:00:00",
                "recordData": {"AGE": 36, "patientName": "Unmasked Name"},
            },
            {
                "studyKey": "STUDY_A",
                "recordId": 2,
                "subjectId": 1,
                "subjectKey": "S01",
                "formId": 20,
                "formKey": "VS",
                "deleted": True,
                "dateModified": "2026-06-02 10:05:00",
                "recordData": {"HR": 64},
            },
        ]
        export_to_hive_parquet(sdk, "STUDY_A", str(base_dir), config=cfg)

    run2_dm_files = sorted(dm_part.rglob("*.parquet"))
    assert len(run2_dm_files) == 1
    assert run2_dm_files[0] != run1_dm_files[0]
    assert not run1_dm_files[0].exists()
    assert int(pd.read_parquet(run2_dm_files[0])["AGE"].iloc[0]) == 36
    assert not vs_part.exists()
    assert sibling_file.exists()

    entries = _read_manifest_entries(manifest_file)
    assert len(entries) == 3  # Run 1 wrote DM + VS; Run 2 wrote DM
    for entry in entries:
        assert set(entry) >= {"batch_id", "destination", "row_count", "checksum", "loaded_at"}
        assert entry["row_count"] == 1
        assert len(entry["checksum"]) == 64


@respx.mock
def test_hive_parquet_rollback_safety_preserves_prior_batches_on_mid_run_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify pre-existing Parquet files remain intact when a mid-run error aborts export_to_hive_parquet."""
    pytest.importorskip("pyarrow")
    import imednet_workflows.cached_loader as cached_loader_mod

    monkeypatch.setattr(cached_loader_mod, "DEFAULT_CACHE_DIR", tmp_path / "loader_cache")
    base_dir = tmp_path / "hive_rollback"

    respx.get("https://edc.prod.imednetapi.com/api/v1/edc/studies/STUDY_RB/forms").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "studyKey": "STUDY_RB",
                        "formId": 10,
                        "formKey": "DM",
                        "formName": "Demographics",
                    }
                ]
            },
        )
    )
    respx.get("https://edc.prod.imednetapi.com/api/v1/edc/studies/STUDY_RB/variables").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "studyKey": "STUDY_RB",
                        "variableId": 1,
                        "variableName": "AGE",
                        "label": "Age",
                        "formId": 10,
                        "formKey": "DM",
                    }
                ]
            },
        )
    )
    respx.get("https://edc.prod.imednetapi.com/api/v1/edc/studies/STUDY_RB/intervals").mock(
        return_value=httpx.Response(200, json={"data": []})
    )
    respx.get("https://edc.prod.imednetapi.com/api/v1/edc/studies/STUDY_RB/records").mock(
        return_value=httpx.Response(
            200,
            json={
                "pagination": {"currentPage": 0, "size": 25, "totalPages": 1, "totalElements": 1},
                "data": [
                    {
                        "studyKey": "STUDY_RB",
                        "recordId": 1,
                        "subjectId": 1,
                        "subjectKey": "S01",
                        "formId": 10,
                        "formKey": "DM",
                        "deleted": False,
                        "recordData": {"AGE": 50},
                    }
                ],
            },
        )
    )

    with ImednetSDK(api_key="k", security_key="s") as sdk:
        export_to_hive_parquet(sdk, "STUDY_RB", str(base_dir))
        dm_part = base_dir / "study_key=STUDY_RB" / "form_key=DM"
        initial_files = sorted(dm_part.rglob("*.parquet"))
        assert len(initial_files) == 1

        def _boom(*_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("simulated disk error during batch write")

        monkeypatch.setattr(PyArrowDatasetPartitionedStorageEngine, "write_form_table", _boom)
        with pytest.raises(RuntimeError, match="simulated disk error"):
            export_to_hive_parquet(sdk, "STUDY_RB", str(base_dir))

    assert initial_files[0].exists()
    assert int(pd.read_parquet(initial_files[0])["AGE"].iloc[0]) == 50


def test_hive_parquet_streaming_and_sdtm_full_reruns_preserve_record_id_contract(
    tmp_path: Path,
) -> None:
    """Verify Branch 2 (quality_gate_enabled + as_sdtm) replaces prior batches and honors preserve_record_id."""
    pytest.importorskip("pyarrow")
    study_key = "STUDY_SDTM_HIVE"
    forms = [Form(form_id=10, form_key="DM", form_name="Demographics", form_type="Enrollment")]
    variables = [
        Variable(
            variable_id=1, variable_name="AGE", variable_type="integer", form_id=10, form_key="DM"
        )
    ]
    current_age = [41]

    sdk = MagicMock(sinks=None)
    sdk.forms.list.return_value = forms
    sdk.get_forms.return_value = forms
    sdk.variables.list.return_value = variables
    sdk.get_variables.return_value = variables
    sdk.get_intervals.return_value = []
    sdk.records.list.side_effect = lambda **_kw: iter(
        [
            Record(
                record_id=77,
                study_key=study_key,
                subject_key="S01",
                form_id=10,
                form_key="DM",
                deleted=False,
                date_modified=dt.datetime(2026, 6, 1, 12, 0, tzinfo=dt.UTC),
                record_data={"AGE": current_age[0]},
            )
        ]
    )

    sdtm_dir = tmp_path / "hive_sdtm"
    manifest_sdtm = tmp_path / "sdtm.manifest.jsonl"

    export_to_hive_parquet(
        sdk,
        study_key,
        str(sdtm_dir),
        as_sdtm=True,
        quality_gate_enabled=True,
        manifest_path=str(manifest_sdtm),
    )
    dm_part = sdtm_dir / f"study_key={study_key}" / "form_key=DM"
    files_r1 = sorted(dm_part.rglob("*.parquet"))
    assert len(files_r1) == 1
    df_r1 = pd.read_parquet(files_r1[0])
    assert "RECORD_ID" not in df_r1.columns

    # Rerun with updated AGE and preserve_record_id=True via SinkConfig
    current_age[0] = 42
    export_to_hive_parquet(
        sdk,
        study_key,
        str(sdtm_dir),
        config=SinkConfig(
            study_key=study_key,
            as_sdtm=True,
            preserve_record_id=True,
            quality_gate_enabled=True,
            extra={"manifest_path": str(manifest_sdtm)},
        ),
    )
    files_r2 = sorted(dm_part.rglob("*.parquet"))
    assert len(files_r2) == 1
    assert not files_r1[0].exists()
    df_r2 = pd.read_parquet(files_r2[0])
    assert "RECORD_ID" in df_r2.columns
    assert "recordId" not in df_r2.columns
    assert int(df_r2["AGE"].iloc[0]) == 42
    assert len(_read_manifest_entries(manifest_sdtm)) == 2


def test_hive_parquet_iter_parsed_rows_and_fetch_records_fallbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify Branch 3 (_iter_parsed_rows) and Branch 4 (_fetch_records) idempotent reruns vs append mode."""
    pytest.importorskip("pyarrow")
    sdk = MagicMock()
    sdk.forms.list.return_value = [SimpleNamespace(form_id=10, form_key="DM")]
    sdk.variables.list.return_value = [
        SimpleNamespace(form_id=10, variable_name="AGE", label="Age")
    ]

    # Branch 3: mapper with _iter_records + _iter_parsed_rows (without _parse_record)
    iter_val = [21]

    class IterRowsMapper:
        def __init__(self, _sdk: Any) -> None:
            pass

        def _build_record_model(self, vkeys: list[str], lmap: dict[str, str]) -> Any:
            return (vkeys, lmap)

        def _iter_records(
            self, _study_key: str, extra_filters: dict[str, Any] | None = None
        ) -> list[dict[str, Any]]:
            _ = extra_filters
            return [{"recordId": 1, "AGE": iter_val[0]}]

        def _iter_parsed_rows(self, records: list[dict[str, Any]], _model: Any) -> Any:
            yield records, len(records)

        def _build_dataframe(
            self,
            rows: list[dict[str, Any]],
            _vkeys: list[str],
            _lmap: dict[str, str],
            _use_labels: bool,
        ) -> pd.DataFrame:
            return pd.DataFrame(rows)

    monkeypatch.setattr(parquet_mod, "_record_mapper", lambda: IterRowsMapper)
    b3_dir = tmp_path / "hive_b3"
    b3_manifest = tmp_path / "b3.manifest.jsonl"

    export_to_hive_parquet(sdk, "STUDY_B3", str(b3_dir), manifest_path=str(b3_manifest))
    iter_val[0] = 22
    export_to_hive_parquet(sdk, "STUDY_B3", str(b3_dir), manifest_path=str(b3_manifest))

    b3_files = sorted((b3_dir / "study_key=STUDY_B3" / "form_key=DM").rglob("*.parquet"))
    assert len(b3_files) == 1
    assert int(pd.read_parquet(b3_files[0])["AGE"].iloc[0]) == 22
    assert len(_read_manifest_entries(b3_manifest)) == 2

    # Branch 4: mapper with _fetch_records only (idempotent=True replaces, idempotent=False appends)
    fetch_val = [31]

    class FetchOnlyMapper:
        def __init__(self, _sdk: Any) -> None:
            pass

        def _build_record_model(self, vkeys: list[str], lmap: dict[str, str]) -> Any:
            return (vkeys, lmap)

        def _fetch_records(
            self, _study_key: str, extra_filters: dict[str, Any] | None = None
        ) -> list[dict[str, Any]]:
            _ = extra_filters
            return [{"recordId": 1, "AGE": fetch_val[0]}]

        def _parse_records(
            self, records: list[dict[str, Any]], _model: Any
        ) -> tuple[list[dict[str, Any]], int]:
            return records, len(records)

        def _build_dataframe(
            self,
            rows: list[dict[str, Any]],
            _vkeys: list[str],
            _lmap: dict[str, str],
            _use_labels: bool,
        ) -> pd.DataFrame:
            return pd.DataFrame(rows)

    monkeypatch.setattr(parquet_mod, "_record_mapper", lambda: FetchOnlyMapper)
    b4_dir = tmp_path / "hive_b4"
    b4_manifest = tmp_path / "b4.manifest.jsonl"

    export_to_hive_parquet(
        sdk, "STUDY_B4", str(b4_dir), idempotent=True, manifest_path=str(b4_manifest)
    )
    fetch_val[0] = 32
    export_to_hive_parquet(
        sdk, "STUDY_B4", str(b4_dir), idempotent=True, manifest_path=str(b4_manifest)
    )

    b4_part = b4_dir / "study_key=STUDY_B4" / "form_key=DM"
    assert len(list(b4_part.rglob("*.parquet"))) == 1
    assert int(pd.read_parquet(next(b4_part.rglob("*.parquet")))["AGE"].iloc[0]) == 32

    # idempotent=False retains prior files and appends a second batch file
    fetch_val[0] = 33
    export_to_hive_parquet(
        sdk, "STUDY_B4", str(b4_dir), idempotent=False, manifest_path=str(b4_manifest)
    )
    assert len(list(b4_part.rglob("*.parquet"))) == 2
    assert len(_read_manifest_entries(b4_manifest)) == 3


def _read_all_partition_rows(partition_dir: Path) -> pd.DataFrame:
    """Read and concatenate all Parquet files under a Hive partition directory."""
    files = sorted(partition_dir.rglob("*.parquet"))
    assert files, f"Expected Parquet files in {partition_dir}"
    return pd.concat([pd.read_parquet(pf, engine="pyarrow") for pf in files], ignore_index=True)


def _make_sync_or_async_sdk(
    *,
    mode: str,
    forms: list[Form],
    variables: list[Variable],
    records_fn: Any,
) -> Any:
    """Build a minimal sync or async SDK mock for Hive Parquet streaming tests."""
    sdk = MagicMock(sinks=None)
    sdk.forms.list.return_value = forms
    sdk.get_forms.return_value = forms
    sdk.variables.list.return_value = variables
    sdk.get_variables.return_value = variables
    sdk.get_intervals.return_value = []
    sdk.records.list.side_effect = lambda **_kw: iter(records_fn())
    if mode == "async":

        async def _async_forms(*_a: Any, **_kw: Any) -> list[Form]:
            return list(forms)

        async def _async_vars(*_a: Any, **_kw: Any) -> list[Variable]:
            return list(variables)

        async def _async_records(*_a: Any, **_kw: Any) -> list[Record]:
            return list(records_fn())

        async def _async_empty(*_a: Any, **_kw: Any) -> list[Any]:
            return []

        sdk.forms.async_list = _async_forms
        sdk.variables.async_list = _async_vars
        sdk.records.async_list = _async_records
        sdk.async_get_forms = _async_forms
        sdk.async_get_variables = _async_vars
        sdk.async_get_intervals = _async_empty
        sdk.studies.async_list = _async_empty
        sdk.async_get_studies = _async_empty
    return sdk


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_hive_parquet_incremental_dm_stale_row_repro_sync_and_async(
    tmp_path: Path, mode: str
) -> None:
    """Verify incremental DM reconciliation removes both updated RECORD_ID and coalesced STUDY1-S2 rows in one pass."""
    pytest.importorskip("pyarrow")
    study_key = "STUDY1"
    forms = [Form(form_id=10, form_key="DM", form_name="Demographics", form_type="Enrollment")]
    variables = [
        Variable(
            variable_id=1, variable_name="AGE", variable_type="integer", form_id=10, form_key="DM"
        ),
    ]
    current_records: list[Record] = [
        Record(
            record_id=101,
            study_key=study_key,
            subject_key="STUDY1-S1",
            form_id=10,
            form_key="DM",
            deleted=False,
            date_modified=dt.datetime(2026, 6, 1, 10, 0, tzinfo=dt.UTC),
            record_data={"AGE": 30},
        ),
        Record(
            record_id=102,
            study_key=study_key,
            subject_key="STUDY1-S2",
            form_id=10,
            form_key="DM",
            deleted=False,
            date_modified=dt.datetime(2026, 6, 1, 10, 1, tzinfo=dt.UTC),
            record_data={"AGE": 40},
        ),
        Record(
            record_id=103,
            study_key=study_key,
            subject_key="STUDY1-S3",
            form_id=10,
            form_key="DM",
            deleted=False,
            date_modified=dt.datetime(2026, 6, 1, 10, 2, tzinfo=dt.UTC),
            record_data={"AGE": 50},
        ),
    ]
    sdk = _make_sync_or_async_sdk(
        mode=mode, forms=forms, variables=variables, records_fn=lambda: current_records
    )
    base_dir = tmp_path / f"dm_{mode}"
    ledger_path = tmp_path / f"dm_{mode}_ledger.json"

    def _run_export(incremental: bool) -> None:
        kwargs: dict[str, Any] = {
            "as_sdtm": True,
            "idempotent": True,
            "incremental": incremental,
            "preserve_record_id": True,
            "mask_phi": False,
            "ledger_path": str(ledger_path),
        }
        if mode == "async":
            asyncio.run(async_export_to_hive_parquet(sdk, study_key, str(base_dir), **kwargs))
        else:
            export_to_hive_parquet(sdk, study_key, str(base_dir), **kwargs)

    # Run 1: initial incremental export writes S1, S2, S3 into one pre-existing DM Parquet file.
    _run_export(incremental=True)
    dm_part = base_dir / f"study_key={study_key}" / "form_key=DM"
    assert len(list(dm_part.rglob("*.parquet"))) == 1

    # Run 2: update S1 (RECORD_ID=101 -> triggers record ID pruning) and add a new DM record 202
    # for S2 (coalesces STUDY1-S2 without putting 102 in updated_ids).
    current_records[:] = [
        Record(
            record_id=101,
            study_key=study_key,
            subject_key="STUDY1-S1",
            form_id=10,
            form_key="DM",
            deleted=False,
            date_modified=dt.datetime(2026, 6, 2, 10, 0, tzinfo=dt.UTC),
            record_data={"AGE": 31},
        ),
        Record(
            record_id=202,
            study_key=study_key,
            subject_key="STUDY1-S2",
            form_id=10,
            form_key="DM",
            deleted=False,
            date_modified=dt.datetime(2026, 6, 2, 10, 5, tzinfo=dt.UTC),
            record_data={"AGE": 45},
        ),
    ]
    _run_export(incremental=True)

    dm_df = _read_all_partition_rows(dm_part)
    assert len(dm_df) == 3
    s2_rows = dm_df[dm_df["USUBJID"] == "STUDY1-S2"]
    assert len(s2_rows) == 1
    assert int(s2_rows.iloc[0]["AGE"]) == 45
    assert int(dm_df[dm_df["USUBJID"] == "STUDY1-S1"].iloc[0]["AGE"]) == 31
    assert int(dm_df[dm_df["USUBJID"] == "STUDY1-S3"].iloc[0]["AGE"]) == 50


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_hive_parquet_incremental_ae_reassigned_key_stale_row_repro_sync_and_async(
    tmp_path: Path, mode: str
) -> None:
    """Verify incremental AE reconciliation prunes updated RECORD_ID and reassigned AESEQ=1 from the same file."""
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    study_key = "STUDY1"
    forms = [Form(form_id=20, form_key="AE", form_name="Adverse Events", form_type="Standard")]
    variables = [
        Variable(
            variable_id=1, variable_name="AETERM", variable_type="text", form_id=20, form_key="AE"
        ),
    ]
    current_records: list[Record] = [
        Record(
            record_id=301,
            study_key=study_key,
            subject_key="STUDY1-S1",
            form_id=20,
            form_key="AE",
            deleted=False,
            date_modified=dt.datetime(2026, 6, 1, 10, 0, tzinfo=dt.UTC),
            record_data={"AETERM": "Headache"},
        ),
        Record(
            record_id=302,
            study_key=study_key,
            subject_key="STUDY1-S1",
            form_id=20,
            form_key="AE",
            deleted=False,
            date_modified=dt.datetime(2026, 6, 1, 10, 1, tzinfo=dt.UTC),
            record_data={"AETERM": "Nausea"},
        ),
        Record(
            record_id=303,
            study_key=study_key,
            subject_key="STUDY1-S2",
            form_id=20,
            form_key="AE",
            deleted=False,
            date_modified=dt.datetime(2026, 6, 1, 10, 2, tzinfo=dt.UTC),
            record_data={"AETERM": "Fatigue"},
        ),
    ]
    sdk = _make_sync_or_async_sdk(
        mode=mode, forms=forms, variables=variables, records_fn=lambda: current_records
    )
    base_dir = tmp_path / f"ae_{mode}"
    ledger_path = tmp_path / f"ae_{mode}_ledger.json"

    def _run_export() -> None:
        kwargs: dict[str, Any] = {
            "as_sdtm": True,
            "idempotent": True,
            "incremental": True,
            "preserve_record_id": True,
            "mask_phi": False,
            "ledger_path": str(ledger_path),
        }
        if mode == "async":
            asyncio.run(async_export_to_hive_parquet(sdk, study_key, str(base_dir), **kwargs))
        else:
            export_to_hive_parquet(sdk, study_key, str(base_dir), **kwargs)

    # Run 1: seed AE partition and lineage (301 -> STUDY1-S1 AESEQ=1, 302 -> STUDY1-S1 AESEQ=2, 303 -> STUDY1-S2 AESEQ=1).
    _run_export()
    ae_part = base_dir / f"study_key={study_key}" / "form_key=AE"
    run1_files = sorted(ae_part.rglob("*.parquet"))
    assert len(run1_files) == 1

    # Give the pre-existing STUDY1-S1 AESEQ=1 row a non-matching RECORD_ID (999) so record-ID
    # pruning alone cannot remove it; only reassigned_non_dm SDTM key pruning removes it.
    seeded_df = pd.read_parquet(run1_files[0], engine="pyarrow")
    seeded_df.loc[
        (seeded_df["USUBJID"] == "STUDY1-S1") & (seeded_df["AESEQ"] == 1),
        "RECORD_ID",
    ] = 999
    pq.write_table(pa.Table.from_pandas(seeded_df, preserve_index=False), run1_files[0])

    # Run 2: update 302 (triggers record-ID rewrite on the file) and reassign 301 from S1 to S2
    # (emits ("STUDY1", "AE", "STUDY1-S1", "AESEQ", 1) in reassigned_non_dm).
    current_records[:] = [
        Record(
            record_id=302,
            study_key=study_key,
            subject_key="STUDY1-S1",
            form_id=20,
            form_key="AE",
            deleted=False,
            date_modified=dt.datetime(2026, 6, 2, 10, 0, tzinfo=dt.UTC),
            record_data={"AETERM": "Nausea updated"},
        ),
        Record(
            record_id=301,
            study_key=study_key,
            subject_key="STUDY1-S2",
            form_id=20,
            form_key="AE",
            deleted=False,
            date_modified=dt.datetime(2026, 6, 2, 10, 5, tzinfo=dt.UTC),
            record_data={"AETERM": "Headache reassigned"},
        ),
    ]
    _run_export()

    ae_df = _read_all_partition_rows(ae_part)
    stale_s1_seq1 = ae_df[(ae_df["USUBJID"] == "STUDY1-S1") & (ae_df["AESEQ"] == 1)]
    assert stale_s1_seq1.empty
    assert len(ae_df) == 3
    s1_seq2 = ae_df[(ae_df["USUBJID"] == "STUDY1-S1") & (ae_df["AESEQ"] == 2)]
    assert len(s1_seq2) == 1
    assert s1_seq2.iloc[0]["AETERM"] == "Nausea updated"
    s2_rows = ae_df[ae_df["USUBJID"] == "STUDY1-S2"].sort_values("AESEQ")
    assert s2_rows["AETERM"].tolist() == ["Fatigue", "Headache reassigned"]


def test_hive_parquet_single_pass_pruning_read_count_and_schema_skip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify multi-file pruning reads each eligible file at most once and skips ineligible files and empty rule sets."""
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")

    base_dir = tmp_path / "hive_reads"
    part_dir = base_dir / "study_key=STUDY1" / "form_key=AE"
    part_dir.mkdir(parents=True)

    candidate_files: list[Path] = []
    for idx in range(3):
        pf = part_dir / f"cand_{idx}.parquet"
        df = pd.DataFrame(
            [
                {
                    "STUDYID": "STUDY1",
                    "DOMAIN": "AE",
                    "USUBJID": f"STUDY1-S{idx + 1}",
                    "AESEQ": 1,
                    "AETERM": f"Keep {idx}",
                    "RECORD_ID": 100 + idx,
                },
                {
                    "STUDYID": "STUDY1",
                    "DOMAIN": "AE",
                    "USUBJID": f"STUDY1-S{idx + 1}",
                    "AESEQ": 2,
                    "AETERM": f"Drop {idx}",
                    "RECORD_ID": 200 + idx,
                },
            ]
        )
        pq.write_table(pa.Table.from_pandas(df, preserve_index=False), pf)
        candidate_files.append(pf)

    ineligible_files: list[Path] = []
    for idx in range(2):
        pf = part_dir / f"ineligible_{idx}.parquet"
        df = pd.DataFrame([{"UNRELATED_COL": f"val_{idx}", "SCORE": idx}])
        pq.write_table(pa.Table.from_pandas(df, preserve_index=False), pf)
        ineligible_files.append(pf)

    read_paths: list[Path] = []
    orig_read_parquet = pd.read_parquet

    def _spy_read_parquet(path: Any, *args: Any, **kwargs: Any) -> pd.DataFrame:
        read_paths.append(Path(path))
        return orig_read_parquet(path, *args, **kwargs)

    schema_paths: list[Path] = []
    orig_read_schema = pq.read_schema

    def _spy_read_schema(path: Any, *args: Any, **kwargs: Any) -> Any:
        schema_paths.append(Path(path))
        return orig_read_schema(path, *args, **kwargs)

    monkeypatch.setattr(pd, "read_parquet", _spy_read_parquet)
    monkeypatch.setattr(pq, "read_schema", _spy_read_schema)

    engine = PyArrowDatasetPartitionedStorageEngine()
    all_files = candidate_files + ineligible_files

    # Empty pruning sets must skip the partition with 0 schema reads and 0 data reads.
    rewritten_empty = parquet_mod._prune_hive_partition_files(
        all_files,
        excluded_record_ids=set(),
        always_sdtm_keys=set(),
        legacy_sdtm_keys=set(),
        pyarrow_module=pa,
        storage_engine=engine,
        base_dir=str(base_dir),
        study_key="STUDY1",
        form_key="AE",
        as_sdtm=True,
    )
    assert rewritten_empty == set()
    assert read_paths == []
    assert schema_paths == []

    # Active pruning sets across all categories must read each candidate at most once and skip ineligible files.
    rewritten = parquet_mod._prune_hive_partition_files(
        all_files,
        excluded_record_ids={"200"},
        always_sdtm_keys={
            ("STUDY1", "DM", "STUDY1-S9", None, None),
            ("STUDY1", "AE", "STUDY1-S2", "AESEQ", 2),
        },
        legacy_sdtm_keys={("STUDY1", "AE", "STUDY1-S3", "AESEQ", 2)},
        pyarrow_module=pa,
        storage_engine=engine,
        base_dir=str(base_dir),
        study_key="STUDY1",
        form_key="AE",
        as_sdtm=True,
    )
    assert len(read_paths) == len(candidate_files)
    assert set(read_paths) == set(candidate_files)
    assert all(pf not in read_paths for pf in ineligible_files)
    # Candidate 0 pruned by record ID 200; Candidate 1 pruned by always_sdtm_keys; Candidate 2 untouched.
    assert len(rewritten) == 2
    assert not candidate_files[0].exists()
    assert not candidate_files[1].exists()
    assert candidate_files[2].exists()
    assert all(pf.exists() for pf in ineligible_files)


def test_hive_parquet_legacy_sdtm_pruning_skips_modern_files_with_record_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify legacy_non_dm prunes legacy files without RECORD_ID while skipping modern files with RECORD_ID."""
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")

    base_dir = tmp_path / "hive_legacy"
    part_dir = base_dir / "study_key=STUDY1" / "form_key=AE"
    part_dir.mkdir(parents=True)

    legacy_file = part_dir / "legacy_no_rid.parquet"
    pq.write_table(
        pa.Table.from_pandas(
            pd.DataFrame(
                [
                    {
                        "STUDYID": "STUDY1",
                        "DOMAIN": "AE",
                        "USUBJID": "STUDY1-S1",
                        "AESEQ": 1,
                        "AETERM": "Legacy Drop",
                    },
                    {
                        "STUDYID": "STUDY1",
                        "DOMAIN": "AE",
                        "USUBJID": "STUDY1-S1",
                        "AESEQ": 2,
                        "AETERM": "Legacy Keep",
                    },
                ]
            ),
            preserve_index=False,
        ),
        legacy_file,
    )

    modern_file = part_dir / "modern_with_rid.parquet"
    pq.write_table(
        pa.Table.from_pandas(
            pd.DataFrame(
                [
                    {
                        "STUDYID": "STUDY1",
                        "DOMAIN": "AE",
                        "USUBJID": "STUDY1-S1",
                        "AESEQ": 1,
                        "AETERM": "Modern Keep",
                        "RECORD_ID": 501,
                    },
                ]
            ),
            preserve_index=False,
        ),
        modern_file,
    )

    read_paths: list[Path] = []
    orig_read_parquet = pd.read_parquet

    def _spy_read_parquet(path: Any, *args: Any, **kwargs: Any) -> pd.DataFrame:
        read_paths.append(Path(path))
        return orig_read_parquet(path, *args, **kwargs)

    monkeypatch.setattr(pd, "read_parquet", _spy_read_parquet)

    engine = PyArrowDatasetPartitionedStorageEngine()
    parquet_mod._prune_hive_partition_files(
        [legacy_file, modern_file],
        excluded_record_ids=set(),
        always_sdtm_keys=set(),
        legacy_sdtm_keys={("STUDY1", "AE", "STUDY1-S1", "AESEQ", 1)},
        pyarrow_module=pa,
        storage_engine=engine,
        base_dir=str(base_dir),
        study_key="STUDY1",
        form_key="AE",
        as_sdtm=True,
    )

    # Modern file with RECORD_ID must be skipped without reading its row data.
    assert read_paths == [legacy_file]
    assert modern_file.exists()
    assert not legacy_file.exists()

    combined = _read_all_partition_rows(part_dir)
    assert set(combined["AETERM"].tolist()) == {"Legacy Keep", "Modern Keep"}


def test_hive_parquet_needs_run_dedup_preserves_rewritten_preexisting_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify needs_run_dedup does not double-process or lose surviving rows from rewritten pre-existing files."""
    pytest.importorskip("pyarrow")
    study_key = "STUDY_DEDUP"
    forms = [Form(form_id=10, form_key="DM", form_name="Demographics", form_type="Enrollment")]
    variables = [
        Variable(
            variable_id=1, variable_name="AGE", variable_type="integer", form_id=10, form_key="DM"
        ),
    ]
    current_records: list[Record] = [
        Record(
            record_id=1,
            study_key=study_key,
            subject_key="S1",
            form_id=10,
            form_key="DM",
            deleted=False,
            date_modified=dt.datetime(2026, 6, 1, 10, 0, tzinfo=dt.UTC),
            record_data={"AGE": 20},
        ),
        Record(
            record_id=99,
            study_key=study_key,
            subject_key="S99",
            form_id=10,
            form_key="DM",
            deleted=False,
            date_modified=dt.datetime(2026, 6, 1, 10, 1, tzinfo=dt.UTC),
            record_data={"AGE": 77},
        ),
    ]
    sdk = _make_sync_or_async_sdk(
        mode="sync", forms=forms, variables=variables, records_fn=lambda: current_records
    )
    base_dir = tmp_path / "hive_dedup"
    ledger_path = tmp_path / "hive_dedup_ledger.json"

    export_to_hive_parquet(
        sdk,
        study_key,
        str(base_dir),
        incremental=True,
        idempotent=True,
        mask_phi=False,
        ledger_path=str(ledger_path),
    )
    dm_part = base_dir / f"study_key={study_key}" / "form_key=DM"
    pre_files = sorted(dm_part.rglob("*.parquet"))
    assert len(pre_files) == 1

    # Run 2: deliver record 1 twice across separate batches (chunk_size=1) so needs_run_dedup=True,
    # while pre_files[0] is rewritten to retain record 99.
    current_records[:] = [
        Record(
            record_id=1,
            study_key=study_key,
            subject_key="S1",
            form_id=10,
            form_key="DM",
            deleted=False,
            date_modified=dt.datetime(2026, 6, 2, 10, 0, tzinfo=dt.UTC),
            record_data={"AGE": 21},
        ),
        Record(
            record_id=1,
            study_key=study_key,
            subject_key="S1",
            form_id=10,
            form_key="DM",
            deleted=False,
            date_modified=dt.datetime(2026, 6, 2, 10, 5, tzinfo=dt.UTC),
            record_data={"AGE": 22},
        ),
    ]
    read_paths: list[Path] = []
    orig_read_parquet = pd.read_parquet

    def _spy_read_parquet(path: Any, *args: Any, **kwargs: Any) -> pd.DataFrame:
        read_paths.append(Path(path))
        return orig_read_parquet(path, *args, **kwargs)

    monkeypatch.setattr(pd, "read_parquet", _spy_read_parquet)

    export_to_hive_parquet(
        sdk,
        study_key,
        str(base_dir),
        incremental=True,
        idempotent=True,
        mask_phi=False,
        chunk_size=1,
        ledger_path=str(ledger_path),
    )

    # Pre-existing file was read once; its rewritten replacement was NOT re-read by needs_run_dedup.
    assert read_paths.count(pre_files[0]) == 1
    assert not pre_files[0].exists()
    # Final files: 1 rewritten pre-existing file (record 99) + 1 deduped run file (record 1).
    final_files = sorted(dm_part.rglob("*.parquet"))
    assert len(final_files) == 2
    # The rewritten pre-existing file (still on disk) must not have been read during needs_run_dedup.
    assert all(pf not in read_paths for pf in final_files)

    monkeypatch.setattr(pd, "read_parquet", orig_read_parquet)
    result_df = _read_all_partition_rows(dm_part)
    assert len(result_df) == 2
    by_id = dict(zip(result_df["recordId"].astype(int), result_df["AGE"].astype(int), strict=True))
    assert set(by_id) == {1, 99}
    assert by_id[99] == 77
    assert by_id[1] in {21, 22}
