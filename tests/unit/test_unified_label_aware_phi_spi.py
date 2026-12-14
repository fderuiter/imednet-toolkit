"""Unit tests for the unified label-aware PHI normalization SPI contract."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from imednet.datadict.cdisc_builders import build_dataset_json_bundle
from imednet.integrations.enrichment import CentralizedMapper, EnrichmentPipeline
from imednet.integrations.export import (
    TabularCSVSink,
    TabularSinkConfig,
    _build_form_export_contexts,
    _LongSQLSink,
    _TabularTransformSink,
    _unpack_long_sql_rows,
    async_export_to_csv,
    async_export_to_json,
    async_export_to_long_sql,
    export_to_csv,
    export_to_json,
    export_to_long_sql,
)
from imednet.integrations.parquet import export_to_hive_parquet
from imednet.models import (
    VariableLabelIndex as ModelsVariableLabelIndex,
)
from imednet.models import (
    is_variable_key_sensitive as models_is_variable_key_sensitive,
)
from imednet.models.forms import Form
from imednet.models.intervals import Interval
from imednet.models.records import Record
from imednet.models.sdtm import (
    VariableLabelIndex,
    _SdtmNormalizer,
    _SdtmSubjectStreamOrderer,
    async_iter_subject_ordered_sdtm_records,
    is_variable_key_sensitive,
    iter_subject_ordered_sdtm_records,
    transform_records_to_sdtm_rows,
)
from imednet.models.study_config import MappingRule, StudyConfiguration
from imednet.models.variables import Variable
from imednet.spi.models import (
    VariableLabelIndex as SpiModelsVariableLabelIndex,
)
from imednet.spi.models import (
    is_variable_key_sensitive as spi_models_is_variable_key_sensitive,
)
from imednet.spi.sinks import (
    SinkConfig,
    build_sink_mapper,
)
from imednet.spi.sinks import (
    VariableLabelIndex as SpiSinksVariableLabelIndex,
)
from imednet.spi.sinks import (
    is_variable_key_sensitive as spi_sinks_is_variable_key_sensitive,
)
from imednet.utils.security import SensitivityRegistry, global_sensitivity_registry
from imednet_workflows.record_mapper import (
    AsyncRecordMapper,
    RecordMapper,
)
from imednet_workflows.record_mapper import (
    transform_records_to_sdtm as workflows_transform_records_to_sdtm,
)

MASKED = "***MASKED***"


def _coded_forms() -> list[Form]:
    return [
        Form(study_key="STUDY1", form_id=10, form_key="AE_FORM", form_name="Adverse Events"),
        Form(study_key="STUDY1", form_id=20, form_key="DM_FORM", form_name="Demographics"),
    ]


def _coded_variables() -> list[Variable]:
    return [
        Variable(
            study_key="STUDY1",
            form_id=10,
            variable_id=1,
            variable_name="Q_01",
            label="Patient Name",
            variable_type="text",
        ),
        Variable(
            study_key="STUDY1",
            form_id=10,
            variable_id=2,
            variable_name="Q_02",
            label="Date of Birth",
            variable_type="date",
        ),
        Variable(
            study_key="STUDY1",
            form_id=10,
            variable_id=3,
            variable_name="AETERM",
            label="Adverse Event Term",
            variable_type="text",
        ),
        Variable(
            study_key="STUDY1",
            form_id=20,
            variable_id=4,
            variable_name="Q_01",
            label="Patient Name",
            variable_type="text",
        ),
        Variable(
            study_key="STUDY1",
            form_id=20,
            variable_id=5,
            variable_name="Q_02",
            label="Date of Birth",
            variable_type="date",
        ),
    ]


def _coded_ae_record(*, include_form_key: bool = True) -> Record:
    return Record(
        study_key="STUDY1",
        record_id=101,
        subject_key="SUBJ-001",
        form_id=10,
        form_key="AE_FORM" if include_form_key else "",
        record_data={
            "Q_01": "Jane Doe",
            "Q_02": "1985-04-12",
            "AETERM": "Headache",
        },
    )


def _coded_dm_record(*, include_form_key: bool = True) -> Record:
    return Record(
        study_key="STUDY1",
        record_id=201,
        subject_key="SUBJ-001",
        form_id=20,
        form_key="DM_FORM" if include_form_key else "",
        record_data={
            "Q_01": "Jane Doe",
            "Q_02": "1985-04-12",
            "SEX": "F",
        },
    )


def test_variable_label_index_spi_exports_and_immutability() -> None:
    """VariableLabelIndex is exported via core and SPI modules and is deeply immutable."""
    assert VariableLabelIndex is ModelsVariableLabelIndex
    assert VariableLabelIndex is SpiModelsVariableLabelIndex
    assert VariableLabelIndex is SpiSinksVariableLabelIndex

    empty = VariableLabelIndex.empty()
    assert not empty
    assert empty.resolve_label("Q_01") is None

    idx = VariableLabelIndex.from_metadata(_coded_variables(), _coded_forms())
    assert bool(idx)
    assert idx.resolve_label("Q_01", form_key="AE_FORM") == "Patient Name"
    assert idx.resolve_label("q_02", form_id=10) == "Date of Birth"
    assert idx.resolve_label("Q_01") == "Patient Name"
    assert idx.resolve_form_key(form_id=10) == "AE_FORM"

    with pytest.raises(FrozenInstanceError):
        idx.global_labels = {}  # type: ignore[misc]
    with pytest.raises(TypeError):
        idx.global_labels["Q_99"] = "Injected"  # type: ignore[index]

    updated = idx.with_updates(variable_labels={"Q_03": "Social Security Number"})
    assert idx.resolve_label("Q_03") is None
    assert updated.resolve_label("Q_03") == "Social Security Number"
    assert updated.resolve_label("Q_01", form_id=10) == "Patient Name"


def test_sdtm_normalizer_form_id_only_and_legacy_compat() -> None:
    """_SdtmNormalizer resolves form-scoped labels for form_id-only records and legacy kwargs."""
    forms = [
        Form(study_key="STUDY1", form_id=10, form_key="SENS_FORM", form_name="Sensitive Form"),
        Form(study_key="STUDY1", form_id=30, form_key="SAFE_FORM", form_name="Safe Form"),
    ]
    variables = [
        Variable(
            study_key="STUDY1",
            form_id=10,
            variable_id=1,
            variable_name="Q_01",
            label="Patient Name",
            variable_type="text",
        ),
        Variable(
            study_key="STUDY1",
            form_id=30,
            variable_id=2,
            variable_name="Q_01",
            label="Visit Status",
            variable_type="text",
        ),
        Variable(
            study_key="STUDY1",
            form_id=10,
            variable_id=3,
            variable_name="Q_02",
            label="Date of Birth",
            variable_type="date",
        ),
    ]
    idx = VariableLabelIndex.from_metadata(variables, forms)

    # Record carrying ONLY form_id (no form_key)
    rec_sens = {
        "recordId": 1,
        "subjectKey": "SUBJ-001",
        "formId": 10,
        "recordData": {"Q_01": "Jane Doe", "Q_02": "1985-04-12", "AETERM": "Headache"},
    }
    rec_safe = {
        "recordId": 2,
        "subjectKey": "SUBJ-002",
        "formId": 30,
        "recordData": {"Q_01": "Completed", "AETERM": "Fatigue"},
    }
    rows = transform_records_to_sdtm_rows(
        [rec_sens, rec_safe],
        domain="AE",
        study_key="STUDY1",
        mask_phi=True,
        variable_label_index=idx,
    )
    by_subj = {r["USUBJID"]: r for r in rows}
    assert by_subj["SUBJ-001"]["Q_01"] == MASKED
    assert by_subj["SUBJ-001"]["Q_02"] == MASKED
    assert by_subj["SUBJ-001"]["AETERM"] == "Headache"
    assert by_subj["SUBJ-002"]["Q_01"] == "Completed"

    # Backward compatibility with variable_labels & variable_labels_by_form
    legacy_rows = transform_records_to_sdtm_rows(
        [rec_sens],
        domain="AE",
        study_key="STUDY1",
        mask_phi=True,
        variable_labels={"Q_02": "Date of Birth"},
        variable_labels_by_form={10: {"Q_01": "Patient Name"}},
    )
    assert legacy_rows[0]["Q_01"] == MASKED
    assert legacy_rows[0]["Q_02"] == MASKED

    # Opt-out mask_phi=False preserves plaintext
    unmasked_rows = transform_records_to_sdtm_rows(
        [rec_sens],
        domain="AE",
        study_key="STUDY1",
        mask_phi=False,
        variable_label_index=idx,
    )
    assert unmasked_rows[0]["Q_01"] == "Jane Doe"
    assert unmasked_rows[0]["Q_02"] == "1985-04-12"


def test_sdtm_subject_stream_orderer_masks_remapped_coded_usubjid() -> None:
    """_SdtmSubjectStreamOrderer matches _SdtmNormalizer masked USUBJID grouping and sort keys."""
    study_cfg = StudyConfiguration(
        study_key="STUDY1",
        mappings=[
            MappingRule(
                source_form_key="AE_FORM",
                source_variable_name="Q_01",
                target_field="USUBJID",
                domain="AE",
            )
        ],
    )
    idx = VariableLabelIndex.from_metadata(_coded_variables(), _coded_forms())
    rec_a = {
        "recordId": 2,
        "subjectKey": "SUBJ-B",
        "formId": 10,
        "recordData": {"Q_01": "Bob Smith", "AESTDTC": "2025-02-01", "AETERM": "Fever"},
    }
    rec_b = {
        "recordId": 1,
        "subjectKey": "SUBJ-A",
        "formId": 10,
        "recordData": {"Q_01": "Alice Jones", "AESTDTC": "2025-01-01", "AETERM": "Rash"},
    }

    pipeline = EnrichmentPipeline(study_cfg)
    orderer = _SdtmSubjectStreamOrderer(
        study_key="STUDY1",
        sdtm_domain="AE",
        study_config=study_cfg,
        pipeline=pipeline,
        mask_phi=True,
        variable_label_index=idx,
    )
    entry_a = orderer.prepare_entry(rec_a, 0)
    entry_b = orderer.prepare_entry(rec_b, 1)

    norm = _SdtmNormalizer(
        domain="AE",
        study_key="STUDY1",
        include_deleted=True,
        mask_phi=True,
        pipeline=pipeline,
        variable_label_index=idx,
    )
    prep_a = norm.prepare_record(rec_a, 0)
    prep_b = norm.prepare_record(rec_b, 1)
    assert prep_a is not None and prep_b is not None
    assert entry_a[0] == MASKED == prep_a.usubjid
    assert entry_b[0] == MASKED == prep_b.usubjid
    assert entry_a[2] == prep_a.sort_key
    assert entry_b[2] == prep_b.sort_key

    ordered_sync = list(
        iter_subject_ordered_sdtm_records(
            [rec_a, rec_b],
            study_key="STUDY1",
            sdtm_domain="AE",
            study_config=study_cfg,
            pipeline=pipeline,
            mask_phi=True,
            variable_label_index=idx,
        )
    )
    assert [r["recordId"] for r in ordered_sync] == [1, 2]

    async def _run_async() -> list[Any]:
        return [
            r
            async for r in async_iter_subject_ordered_sdtm_records(
                [rec_a, rec_b],
                study_key="STUDY1",
                sdtm_domain="AE",
                study_config=study_cfg,
                pipeline=pipeline,
                mask_phi=True,
                variable_label_index=idx,
            )
        ]

    ordered_async = asyncio.run(_run_async())
    assert [r["recordId"] for r in ordered_async] == [1, 2]


def test_build_dataset_json_bundle_masks_coded_phi_via_index() -> None:
    """build_dataset_json_bundle masks coded variables including form_id-only records."""
    bundle = build_dataset_json_bundle(
        study_key="STUDY1",
        records=[_coded_ae_record(include_form_key=False)],
        forms=_coded_forms(),
        variables=_coded_variables(),
        as_sdtm=True,
        sdtm_domain="AE",
        mask_phi=True,
    )
    ae_ds = next(iter(bundle.datasets.values()))
    col_names = [c.name for c in ae_ds.columns]
    row = dict(zip(col_names, ae_ds.rows[0], strict=True))
    assert row["Q_01"] == MASKED
    assert row["Q_02"] == MASKED
    assert row["AETERM"] == "Headache"


def test_record_mapper_dataframe_and_sdtm_mask_coded_phi() -> None:
    """RecordMapper masks coded PHI in default dataframe, sdtm_dataframe, and wrappers."""
    sdk = MagicMock()
    sdk.forms.list.return_value = _coded_forms()
    sdk.variables.list.return_value = _coded_variables()
    sdk.get_variables.return_value = _coded_variables()
    sdk.records.list.return_value = [_coded_ae_record(include_form_key=False)]
    sdk.get_records.return_value = [_coded_ae_record(include_form_key=False)]
    sdk.get_sites.return_value = []
    sdk.get_intervals.return_value = []
    sdk.get_visits.return_value = []

    mapper = RecordMapper(sdk, mask_phi=True)

    # 1. Default tabular dataframe with use_labels_as_columns=False
    raw_df = mapper.dataframe("STUDY1", use_labels_as_columns=False)
    assert raw_df.loc[0, "Q_01"] == MASKED
    assert raw_df.loc[0, "Q_02"] == MASKED
    assert raw_df.loc[0, "AETERM"] == "Headache"

    # 2. RecordMapper.sdtm_dataframe
    sdtm_df = mapper.sdtm_dataframe("STUDY1", domain="AE")
    assert sdtm_df.loc[0, "Q_01"] == MASKED
    assert sdtm_df.loc[0, "Q_02"] == MASKED
    assert sdtm_df.loc[0, "AETERM"] == "Headache"

    # 3. Caller-provided variable_label_index avoids extra variable SDK calls
    idx = VariableLabelIndex.from_metadata(_coded_variables(), _coded_forms())
    sdk.get_variables.reset_mock()
    sdk.variables.list.reset_mock()
    sdtm_with_idx = mapper.sdtm_dataframe("STUDY1", domain="AE", variable_label_index=idx)
    assert sdtm_with_idx.loc[0, "Q_01"] == MASKED
    assert sdtm_with_idx.loc[0, "Q_02"] == MASKED
    assert sdk.get_variables.call_count == 0
    assert sdk.variables.list.call_count == 0

    # 4. mask_phi=False skips variable fetch and preserves plaintext
    sdtm_unmasked = mapper.sdtm_dataframe("STUDY1", domain="AE", mask_phi=False)
    assert sdtm_unmasked.loc[0, "Q_01"] == "Jane Doe"
    assert sdtm_unmasked.loc[0, "Q_02"] == "1985-04-12"
    assert sdk.get_variables.call_count == 0
    assert sdk.variables.list.call_count == 0

    # 5. Wrapper functions accept VariableLabelIndex
    wrapped_df = workflows_transform_records_to_sdtm(
        [_coded_ae_record(include_form_key=False)],
        domain="AE",
        study_key="STUDY1",
        mask_phi=True,
        variable_label_index=idx,
    )
    assert wrapped_df.loc[0, "Q_01"] == MASKED
    assert wrapped_df.loc[0, "Q_02"] == MASKED

    method_df = mapper.transform_to_sdtm(
        [_coded_ae_record(include_form_key=False)],
        domain="AE",
        study_key="STUDY1",
        mask_phi=True,
        variable_label_index=idx,
    )
    assert method_df.loc[0, "Q_01"] == MASKED
    assert method_df.loc[0, "Q_02"] == MASKED


def test_async_record_mapper_iter_sdtm_dataframes_masks_coded_phi() -> None:
    """AsyncRecordMapper.iter_sdtm_dataframes masks coded PHI and skips fetch when opt-out."""
    async_sdk = MagicMock()
    async_sdk.forms.list = AsyncMock(return_value=_coded_forms())
    async_sdk.variables.list = AsyncMock(return_value=_coded_variables())
    async_sdk.records.list = AsyncMock(return_value=[_coded_ae_record(include_form_key=False)])

    async def _run() -> tuple[list[pd.DataFrame], list[pd.DataFrame], int]:
        amapper = AsyncRecordMapper(async_sdk, mask_phi=True)
        masked_frames = [df async for df in amapper.iter_sdtm_dataframes("STUDY1", domain="AE")]

        # Fresh mapper with mask_phi=False should not fetch variables
        async_sdk.variables.list.reset_mock()
        amapper_unmasked = AsyncRecordMapper(async_sdk, mask_phi=False)
        unmasked_frames = [
            df async for df in amapper_unmasked.iter_sdtm_dataframes("STUDY1", domain="AE")
        ]
        return masked_frames, unmasked_frames, async_sdk.variables.list.call_count

    masked_frames, unmasked_frames, unmasked_var_calls = asyncio.run(_run())
    assert len(masked_frames) == 1
    assert masked_frames[0].loc[0, "Q_01"] == MASKED
    assert masked_frames[0].loc[0, "Q_02"] == MASKED
    assert masked_frames[0].loc[0, "AETERM"] == "Headache"

    assert len(unmasked_frames) == 1
    assert unmasked_frames[0].loc[0, "Q_01"] == "Jane Doe"
    assert unmasked_frames[0].loc[0, "Q_02"] == "1985-04-12"
    assert unmasked_var_calls == 0


def test_export_to_csv_and_async_csv_as_sdtm_mask_coded_phi(tmp_path: Path) -> None:
    """export_to_csv(as_sdtm=True) and async_export_to_csv(as_sdtm=True) mask coded PHI."""
    sdk = MagicMock()
    sdk.forms.list.return_value = _coded_forms()
    sdk.variables.list.return_value = _coded_variables()
    sdk.records.list.return_value = [_coded_ae_record(include_form_key=False)]

    csv_path = tmp_path / "ae_sdtm.csv"
    export_to_csv(sdk, "STUDY1", csv_path, as_sdtm=True, sdtm_domain="AE", mask_phi=True)
    df = pd.read_csv(csv_path)
    assert df.loc[0, "Q_01"] == MASKED
    assert df.loc[0, "Q_02"] == MASKED
    assert df.loc[0, "AETERM"] == "Headache"

    # mask_phi=False avoids variable fetch
    sdk.variables.list.reset_mock()
    csv_unmasked = tmp_path / "ae_sdtm_unmasked.csv"
    export_to_csv(sdk, "STUDY1", csv_unmasked, as_sdtm=True, sdtm_domain="AE", mask_phi=False)
    df_unmasked = pd.read_csv(csv_unmasked)
    assert df_unmasked.loc[0, "Q_01"] == "Jane Doe"
    assert sdk.variables.list.call_count == 0

    # Async CSV export
    async_sdk = MagicMock()
    async_sdk.forms.list = AsyncMock(return_value=_coded_forms())
    async_sdk.variables.list = AsyncMock(return_value=_coded_variables())
    async_sdk.records.list = AsyncMock(return_value=[_coded_ae_record(include_form_key=False)])
    async_csv_path = tmp_path / "ae_sdtm_async.csv"
    asyncio.run(
        async_export_to_csv(
            async_sdk, "STUDY1", async_csv_path, as_sdtm=True, sdtm_domain="AE", mask_phi=True
        )
    )
    df_async = pd.read_csv(async_csv_path)
    assert df_async.loc[0, "Q_01"] == MASKED
    assert df_async.loc[0, "Q_02"] == MASKED


def test_export_to_hive_parquet_as_sdtm_masks_coded_phi_and_builds_index_once(
    tmp_path: Path,
) -> None:
    """export_to_hive_parquet(as_sdtm=True) builds VariableLabelIndex once and masks DM and AE."""
    sdk = MagicMock()
    sdk.forms.list.return_value = _coded_forms()
    sdk.variables.list.return_value = _coded_variables()
    sdk.records.list.return_value = [
        _coded_ae_record(include_form_key=False),
        _coded_dm_record(include_form_key=False),
    ]

    # Verify _build_form_export_contexts builds one shared VariableLabelIndex instance
    contexts, _ = _build_form_export_contexts(
        sdk,
        "STUDY1",
        RecordMapper(sdk),
        use_labels_as_columns=False,
        variable_whitelist=None,
        form_whitelist=None,
        mask_phi=True,
        pipeline=None,
        stream_prefix="hive_parquet",
        custom_stream_prefix=None,
        as_sdtm=True,
    )
    assert len(contexts) == 2
    assert contexts[0].variable_label_index is not None
    assert contexts[0].variable_label_index is contexts[1].variable_label_index

    export_to_hive_parquet(sdk, "STUDY1", tmp_path / "hive", as_sdtm=True, mask_phi=True)

    parquet_files = sorted((tmp_path / "hive").rglob("*.parquet"))
    assert len(parquet_files) == 2
    by_domain: dict[str, pd.DataFrame] = {}
    for pf in parquet_files:
        pdf = pd.read_parquet(pf)
        by_domain[str(pdf.loc[0, "DOMAIN"])] = pdf
    ae_df = by_domain["AE"]
    dm_df = by_domain["DM"]
    assert ae_df.loc[0, "Q_01"] == MASKED
    assert ae_df.loc[0, "Q_02"] == MASKED
    assert ae_df.loc[0, "AETERM"] == "Headache"
    assert dm_df.loc[0, "Q_01"] == MASKED
    assert dm_df.loc[0, "Q_02"] == MASKED


def test_tabular_transform_sink_refreshes_variable_label_index(tmp_path: Path) -> None:
    """_TabularTransformSink._maybe_refresh_added_variables refreshes VariableLabelIndex."""
    cfg = TabularSinkConfig(study_key="STUDY1", as_sdtm=False, mask_phi=True)
    inner = TabularCSVSink(tmp_path / "out.csv", cfg)
    mapper = MagicMock()
    mapper._last_variables = [
        Variable(
            study_key="STUDY1",
            form_id=10,
            variable_id=9,
            variable_name="Q_NEW",
            label="Patient Name",
            variable_type="text",
        )
    ]

    def _refresh() -> tuple[list[str], dict[str, str], Any]:
        return ["Q_01", "Q_NEW"], {"Q_01": "Adverse Event Term", "Q_NEW": "Patient Name"}, None

    sink = _TabularTransformSink(
        inner,
        mapper,
        None,
        ["Q_01"],
        {"Q_01": "Adverse Event Term"},
        cfg,
        sanitize=False,
        refresh_variables_fn=_refresh,
    )
    assert sink._variable_label_index is not None
    assert sink._variable_label_index.resolve_label("Q_NEW") is None

    sink._maybe_refresh_added_variables(
        [Record(study_key="STUDY1", record_id=1, form_id=10, record_data={"Q_NEW": "Jane Doe"})]
    )
    assert sink._variable_label_index is not None
    assert sink._variable_label_index.resolve_label("Q_NEW", form_id=10) == "Patient Name"


def test_centralized_mapper_and_build_sink_mapper_forward_variable_label_index() -> None:
    """CentralizedMapper and build_sink_mapper mask coded PHI in SDTM and tabular modes."""
    idx = VariableLabelIndex.from_metadata(_coded_variables(), _coded_forms())
    rec = _coded_ae_record(include_form_key=False)

    # 1. CentralizedMapper(as_sdtm=True) single record & batch
    sdtm_mapper = CentralizedMapper(
        mode="document",
        as_sdtm=True,
        sdtm_domain="AE",
        mask_phi=True,
        variable_label_index=idx,
    )
    single_row = sdtm_mapper.map_record(rec, study_key="STUDY1")
    assert single_row["Q_01"] == MASKED
    assert single_row["Q_02"] == MASKED
    assert single_row["AETERM"] == "Headache"

    batch_rows = sdtm_mapper.map_batch([rec], study_key="STUDY1")
    assert len(batch_rows) == 1
    assert batch_rows[0]["Q_01"] == MASKED
    assert batch_rows[0]["Q_02"] == MASKED

    # 2. CentralizedMapper(mode="tabular", as_sdtm=False)
    tab_mapper = CentralizedMapper(
        mode="tabular",
        as_sdtm=False,
        mask_phi=True,
        variable_label_index=idx,
    )
    tab_row = tab_mapper.map_record(rec, study_key="STUDY1")
    assert tab_row["record_data"]["q_01"] == MASKED
    assert tab_row["record_data"]["q_02"] == MASKED
    assert tab_row["record_data"]["aeterm"] == "Headache"

    # 3. build_sink_mapper via explicit kwarg and config.extra
    sink_cfg = SinkConfig(study_key="STUDY1", as_sdtm=True, sdtm_domain="AE", mask_phi=True)
    built_direct = build_sink_mapper(sink_cfg, variable_label_index=idx)
    assert built_direct.variable_label_index is idx
    mapped_direct = built_direct.map_record(rec, study_key="STUDY1")
    assert mapped_direct["Q_01"] == MASKED
    assert mapped_direct["Q_02"] == MASKED

    sink_cfg_extra = SinkConfig(
        study_key="STUDY1",
        as_sdtm=True,
        sdtm_domain="AE",
        mask_phi=True,
        extra={"variable_label_index": idx},
    )
    built_extra = build_sink_mapper(sink_cfg_extra)
    assert built_extra.variable_label_index is idx
    mapped_extra = built_extra.map_record(rec, study_key="STUDY1")
    assert mapped_extra["Q_01"] == MASKED
    assert mapped_extra["Q_02"] == MASKED


# ---------------------------------------------------------------------------
# Shared SPI helper, hierarchical JSON, and long-format SQL masking tests
# ---------------------------------------------------------------------------


def _hier_forms() -> list[Form]:
    return [
        Form(study_key="STUDY1", form_id=10, form_key="DM_FORM", form_name="Demographics"),
        Form(study_key="STUDY1", form_id=20, form_key="VS_FORM", form_name="Vitals"),
    ]


def _hier_intervals() -> list[Interval]:
    return [
        Interval(
            study_key="STUDY1",
            interval_id=1,
            interval_name="Screening",
            forms=[
                {"formId": 10, "formKey": "DM_FORM", "formName": "Demographics"},
                {"formId": 20, "formKey": "VS_FORM", "formName": "Vitals"},
            ],
        )
    ]


def _hier_variables(*, include_colliding_meta: bool = False) -> list[Variable]:
    variables = [
        Variable(
            study_key="STUDY1",
            form_id=10,
            variable_id=1,
            variable_name="Q01",
            label="Patient Name",
            variable_type="text",
        ),
        Variable(
            study_key="STUDY1",
            form_id=10,
            variable_id=2,
            variable_name="Q02",
            label="SSN",
            variable_type="text",
        ),
        Variable(
            study_key="STUDY1",
            form_id=10,
            variable_id=3,
            variable_name="Q03",
            label="Vital Status",
            variable_type="text",
        ),
        # Form 20 reuses Q01 with a non-sensitive label to test form-scoped overrides
        Variable(
            study_key="STUDY1",
            form_id=20,
            variable_id=4,
            variable_name="Q01",
            label="Vital Status",
            variable_type="text",
        ),
        Variable(
            study_key="STUDY1",
            form_id=20,
            variable_id=5,
            variable_name="Q04",
            label="Custom Secret Code",
            variable_type="text",
        ),
    ]
    if include_colliding_meta:
        variables.append(
            Variable(
                study_key="STUDY1",
                form_id=10,
                variable_id=6,
                variable_name="formKey",
                label="Patient Name",
                variable_type="text",
            )
        )
    return variables


def _hier_records(*, include_colliding_meta: bool = False) -> list[Record]:
    dm_data: dict[str, Any] = {
        "Q01": "John Doe",
        "Q02": "123-45-6789",
        "Q03": "Alive",
    }
    if include_colliding_meta:
        dm_data["formKey"] = "Secret Patient Alias"
    return [
        Record(
            study_key="STUDY1",
            record_id=1001,
            subject_key="SUBJ-01",
            visit_id=1,
            interval_id=1,
            form_id=10,
            form_key="DM_FORM",
            site_name="Boston General",
            record_data=dm_data,
        ),
        Record(
            study_key="STUDY1",
            record_id=1002,
            subject_key="SUBJ-01",
            visit_id=1,
            interval_id=1,
            form_id=20,
            form_key="VS_FORM",
            site_name="Boston General",
            record_data={
                "Q01": "Stable",
                "Q04": "TOP-SECRET-42",
            },
        ),
    ]


def _make_sync_study_sdk(
    *,
    forms: list[Form] | None = None,
    variables: list[Variable] | None = None,
    intervals: list[Interval] | None = None,
    records: list[Record] | None = None,
) -> MagicMock:
    resolved_forms = forms if forms is not None else _hier_forms()
    resolved_vars = variables if variables is not None else _hier_variables()
    resolved_intervals = intervals if intervals is not None else _hier_intervals()
    resolved_records = records if records is not None else _hier_records()
    sdk = MagicMock(
        spec=[
            "_is_async",
            "forms",
            "variables",
            "intervals",
            "records",
            "visits",
            "sites",
            "get_forms",
            "get_variables",
            "get_intervals",
            "get_records",
        ]
    )
    sdk._is_async = False
    sdk.forms = MagicMock(spec=["list"])
    sdk.forms.list.return_value = resolved_forms
    sdk.variables = MagicMock(spec=["list"])
    sdk.variables.list.return_value = resolved_vars
    sdk.intervals = MagicMock(spec=["list"])
    sdk.intervals.list.return_value = resolved_intervals
    sdk.records = MagicMock(spec=["list"])
    sdk.records.list.return_value = resolved_records
    sdk.visits = MagicMock(spec=["list"])
    sdk.visits.list.return_value = []
    sdk.sites = MagicMock(spec=["list"])
    sdk.sites.list.return_value = []
    sdk.get_forms = MagicMock(return_value=resolved_forms)
    sdk.get_variables = MagicMock(return_value=resolved_vars)
    sdk.get_intervals = MagicMock(return_value=resolved_intervals)
    sdk.get_records = MagicMock(return_value=resolved_records)
    return sdk


def _make_async_study_sdk(
    *,
    forms: list[Form] | None = None,
    variables: list[Variable] | None = None,
    intervals: list[Interval] | None = None,
    records: list[Record] | None = None,
) -> MagicMock:
    sdk = MagicMock(
        spec=["_is_async", "forms", "variables", "intervals", "records", "visits", "sites"]
    )
    sdk._is_async = True
    sdk.forms = MagicMock(spec=["list"])
    sdk.forms.list = AsyncMock(return_value=forms if forms is not None else _hier_forms())
    sdk.variables = MagicMock(spec=["list"])
    sdk.variables.list = AsyncMock(
        return_value=variables if variables is not None else _hier_variables()
    )
    sdk.intervals = MagicMock(spec=["list"])
    sdk.intervals.list = AsyncMock(
        return_value=intervals if intervals is not None else _hier_intervals()
    )
    sdk.records = MagicMock(spec=["list"])
    sdk.records.list = AsyncMock(return_value=records if records is not None else _hier_records())
    sdk.visits = MagicMock(spec=["list"])
    sdk.visits.list = AsyncMock(return_value=[])
    sdk.sites = MagicMock(spec=["list"])
    sdk.sites.list = AsyncMock(return_value=[])
    return sdk


def _extract_hierarchy_records(
    tree: list[dict[str, Any]],
    *,
    snake_case: bool = False,
) -> dict[int, dict[str, Any]]:
    visits_k = "visits"
    forms_k = "forms"
    records_k = "records"
    form_id_k = "form_id" if snake_case else "formId"
    out: dict[int, dict[str, Any]] = {}
    for subj in tree:
        visits = subj.get(visits_k, [])
        visit_iter = visits.values() if isinstance(visits, dict) else visits
        for visit in visit_iter:
            v_forms = visit.get(forms_k, [])
            form_iter = v_forms.values() if isinstance(v_forms, dict) else v_forms
            for form in form_iter:
                for rec in form.get(records_k, []):
                    out[int(rec[form_id_k])] = rec
        s_forms = subj.get(forms_k, [])
        s_form_iter = s_forms.values() if isinstance(s_forms, dict) else s_forms
        for form in s_form_iter:
            for rec in form.get(records_k, []):
                out[int(rec[form_id_k])] = rec
    return out


def _read_sqlite_long_rows(db_path: Path, table: str) -> dict[tuple[int, str], Any]:
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(f"SELECT form_id, variable_name, value FROM {table}").fetchall()
    return {(int(fid), str(var)): val for fid, var, val in rows}


def test_shared_spi_sensitivity_helper_reexports_and_rules() -> None:
    """is_variable_key_sensitive is re-exported across SPI modules and enforces unified rules."""
    assert models_is_variable_key_sensitive is is_variable_key_sensitive
    assert spi_models_is_variable_key_sensitive is is_variable_key_sensitive
    assert spi_sinks_is_variable_key_sensitive is is_variable_key_sensitive

    idx = VariableLabelIndex.from_metadata(_hier_variables(), _hier_forms())
    reg = SensitivityRegistry()

    # Raw key sensitivity
    assert is_variable_key_sensitive("patient_name", registry=reg) is True
    assert is_variable_key_sensitive("", registry=reg) is False

    # Form-scoped overrides vs study-wide fallback
    assert idx.is_key_sensitive("Q01", form_id=10, registry=reg) is True
    assert idx.is_key_sensitive("Q01", form_id=20, registry=reg) is False
    assert idx.is_key_sensitive("Q02", form_id=10, registry=reg) is True
    assert idx.is_key_sensitive("Q03", form_id=10, registry=reg) is False
    # Study-wide fallback when no form_id is given
    assert idx.is_key_sensitive("Q02", registry=reg) is True

    # Custom phi_keys matching both raw key and resolved label
    assert is_variable_key_sensitive("Q04", phi_keys={"q04"}, registry=reg) is True
    assert (
        idx.is_key_sensitive("Q04", form_id=20, phi_keys={"Custom Secret Code"}, registry=reg)
        is True
    )
    assert idx.is_key_sensitive("Q04", form_id=20, registry=reg) is False

    # Exemptions on raw key and on resolved label take precedence
    reg.add_exempt_key("Q01")
    assert idx.is_key_sensitive("Q01", form_id=10, phi_keys={"Q01"}, registry=reg) is False
    reg.add_exempt_key("SSN")
    assert idx.is_key_sensitive("Q02", form_id=10, phi_keys={"SSN"}, registry=reg) is False
    assert is_variable_key_sensitive("subject_key", label="Patient Name", registry=reg) is False


def test_sync_build_hierarchy_masks_coded_phi_across_modes_and_overrides() -> None:
    """RecordMapper.build_hierarchy masks coded PHI across default, naming_convention, labels, and custom _parse_record."""
    sdk = _make_sync_study_sdk(
        variables=_hier_variables(include_colliding_meta=True),
        records=_hier_records(include_colliding_meta=True),
    )

    # 1. Default settings (use_labels_as_keys=False, mask_phi=True)
    mapper = RecordMapper(sdk, mask_phi=True)
    tree_default = mapper.build_hierarchy("STUDY1")
    recs_default = _extract_hierarchy_records(tree_default)
    assert recs_default[10]["Q01"] == MASKED
    assert recs_default[10]["Q02"] == MASKED
    assert recs_default[10]["Q03"] == "Alive"
    # Metadata key formKey is preserved while colliding var_formKey is evaluated on "formKey" -> "Patient Name"
    assert recs_default[10]["formKey"] == "DM_FORM"
    assert recs_default[10]["var_formKey"] == MASKED
    assert recs_default[10]["subjectKey"] == "SUBJ-01"
    # Form-scoped override: Q01 on Form 20 has label "Vital Status" -> NOT masked
    assert recs_default[20]["Q01"] == "Stable"
    assert recs_default[20]["Q04"] == "TOP-SECRET-42"

    # 2. naming_convention="snake_case"
    tree_snake = mapper.build_hierarchy("STUDY1", naming_convention="snake_case")
    recs_snake = _extract_hierarchy_records(tree_snake, snake_case=True)
    assert recs_snake[10]["q01"] == MASKED
    assert recs_snake[10]["q02"] == MASKED
    assert recs_snake[10]["q03"] == "Alive"
    assert recs_snake[10]["form_key"] == "DM_FORM"
    assert recs_snake[10]["var_form_key"] == MASKED
    assert recs_snake[20]["q01"] == "Stable"

    # 3. use_labels_as_keys=True
    tree_labels = mapper.build_hierarchy("STUDY1", use_labels_as_keys=True)
    recs_labels = _extract_hierarchy_records(tree_labels)
    assert recs_labels[10]["Patient Name"] == MASKED
    assert recs_labels[10]["SSN"] == MASKED
    assert recs_labels[10]["Vital Status"] == "Alive"
    assert recs_labels[20]["Vital Status"] == "Stable"

    # 4. Overridden _parse_record subclass (not standard_parse branch)
    class _CustomRecordMapper(RecordMapper):
        def _parse_record(
            self,
            record: Any,
            model: Any,
            *,
            mask_phi: bool | None = None,
            study_key: str | None = None,
        ) -> dict[str, Any]:
            return super()._parse_record(record, model, mask_phi=mask_phi, study_key=study_key)

    custom_mapper = _CustomRecordMapper(sdk, mask_phi=True)
    tree_custom = custom_mapper.build_hierarchy("STUDY1")
    recs_custom = _extract_hierarchy_records(tree_custom)
    assert recs_custom[10]["Q01"] == MASKED
    assert recs_custom[10]["Q02"] == MASKED
    assert recs_custom[10]["Q03"] == "Alive"
    assert recs_custom[10]["formKey"] == "DM_FORM"
    assert recs_custom[10]["var_formKey"] == MASKED
    assert recs_custom[20]["Q01"] == "Stable"

    # 5. Custom phi_keys via EnrichmentPipeline
    custom_pipe = EnrichmentPipeline(
        StudyConfiguration(study_key="STUDY1", phi_fields=["Custom Secret Code"])
    )
    mapper_phi = RecordMapper(sdk, mask_phi=True)
    mapper_phi._enrichment_cache["STUDY1"] = custom_pipe
    recs_phi = _extract_hierarchy_records(mapper_phi.build_hierarchy("STUDY1"))
    assert recs_phi[20]["Q04"] == MASKED
    assert recs_phi[20]["Q01"] == "Stable"

    # 6. global_sensitivity_registry exemption
    global_sensitivity_registry.add_exempt_key("Q01")
    try:
        recs_exempt = _extract_hierarchy_records(mapper.build_hierarchy("STUDY1"))
        assert recs_exempt[10]["Q01"] == "John Doe"
        assert recs_exempt[10]["Q02"] == MASKED
    finally:
        global_sensitivity_registry._exempt_keys.discard("q01")
        global_sensitivity_registry._sync_collapsed_sets()

    # 7. mask_phi=False leaves values unmasked
    recs_unmasked = _extract_hierarchy_records(mapper.build_hierarchy("STUDY1", mask_phi=False))
    assert recs_unmasked[10]["Q01"] == "John Doe"
    assert recs_unmasked[10]["Q02"] == "123-45-6789"
    assert recs_unmasked[10]["var_formKey"] == "Secret Patient Alias"


def test_async_build_hierarchy_and_json_exports_mask_coded_phi(tmp_path: Path) -> None:
    """AsyncRecordMapper.build_hierarchy, export_to_json(hierarchical=True), and async_export_to_json(hierarchical=True) mask coded PHI."""
    # 1. AsyncRecordMapper.build_hierarchy
    async_sdk = _make_async_study_sdk()
    async_mapper = AsyncRecordMapper(async_sdk, mask_phi=True)
    async_tree = asyncio.run(async_mapper.build_hierarchy("STUDY1"))
    async_recs = _extract_hierarchy_records(async_tree)
    assert async_recs[10]["Q01"] == MASKED
    assert async_recs[10]["Q02"] == MASKED
    assert async_recs[10]["Q03"] == "Alive"
    assert async_recs[20]["Q01"] == "Stable"

    async_tree_unmasked = asyncio.run(async_mapper.build_hierarchy("STUDY1", mask_phi=False))
    async_recs_unmasked = _extract_hierarchy_records(async_tree_unmasked)
    assert async_recs_unmasked[10]["Q01"] == "John Doe"
    assert async_recs_unmasked[10]["Q02"] == "123-45-6789"

    # 2. Sync export_to_json(hierarchical=True)
    sync_sdk = _make_sync_study_sdk()
    sync_out = tmp_path / "hier_sync.json"
    export_to_json(sync_sdk, "STUDY1", sync_out, hierarchical=True, mask_phi=True)
    sync_json_recs = _extract_hierarchy_records(json.loads(sync_out.read_text(encoding="utf-8")))
    assert sync_json_recs[10]["Q01"] == MASKED
    assert sync_json_recs[10]["Q02"] == MASKED
    assert sync_json_recs[10]["Q03"] == "Alive"
    assert sync_json_recs[20]["Q01"] == "Stable"

    sync_out_unmasked = tmp_path / "hier_sync_unmasked.json"
    export_to_json(sync_sdk, "STUDY1", sync_out_unmasked, hierarchical=True, mask_phi=False)
    sync_unmasked_recs = _extract_hierarchy_records(
        json.loads(sync_out_unmasked.read_text(encoding="utf-8"))
    )
    assert sync_unmasked_recs[10]["Q01"] == "John Doe"
    assert sync_unmasked_recs[10]["Q02"] == "123-45-6789"

    # 3. Async async_export_to_json(hierarchical=True)
    async_out = tmp_path / "hier_async.json"
    asyncio.run(
        async_export_to_json(async_sdk, "STUDY1", async_out, hierarchical=True, mask_phi=True)
    )
    async_json_recs = _extract_hierarchy_records(json.loads(async_out.read_text(encoding="utf-8")))
    assert async_json_recs[10]["Q01"] == MASKED
    assert async_json_recs[10]["Q02"] == MASKED
    assert async_json_recs[10]["Q03"] == "Alive"
    assert async_json_recs[20]["Q01"] == "Stable"

    async_out_unmasked = tmp_path / "hier_async_unmasked.json"
    asyncio.run(
        async_export_to_json(
            async_sdk, "STUDY1", async_out_unmasked, hierarchical=True, mask_phi=False
        )
    )
    async_unmasked_recs = _extract_hierarchy_records(
        json.loads(async_out_unmasked.read_text(encoding="utf-8"))
    )
    assert async_unmasked_recs[10]["Q01"] == "John Doe"
    assert async_unmasked_recs[10]["Q02"] == "123-45-6789"


def test_long_sql_unpack_and_sync_async_exports_mask_coded_phi(tmp_path: Path) -> None:
    """_unpack_long_sql_rows, legacy/streaming export_to_long_sql, and async_export_to_long_sql mask coded PHI."""
    idx = VariableLabelIndex.from_metadata(_hier_variables(), _hier_forms())
    records = _hier_records()

    # 1. _unpack_long_sql_rows with VariableLabelIndex, custom phi_keys, exemptions, and mask_phi=False
    rows_masked = _unpack_long_sql_rows(
        records,
        mask_phi=True,
        pipeline=None,
        phi_keys={"Custom Secret Code"},
        variable_label_index=idx,
    )
    by_key = {(r["form_id"], r["variable_name"]): r["value"] for r in rows_masked}
    assert by_key[(10, "Q01")] == MASKED
    assert by_key[(10, "Q02")] == MASKED
    assert by_key[(10, "Q03")] == "Alive"
    assert by_key[(20, "Q01")] == "Stable"
    assert by_key[(20, "Q04")] == MASKED

    global_sensitivity_registry.add_exempt_key("Q01")
    try:
        rows_exempt = _unpack_long_sql_rows(
            records,
            mask_phi=True,
            pipeline=None,
            phi_keys=None,
            variable_label_index=idx,
        )
        by_key_exempt = {(r["form_id"], r["variable_name"]): r["value"] for r in rows_exempt}
        assert by_key_exempt[(10, "Q01")] == "John Doe"
        assert by_key_exempt[(10, "Q02")] == MASKED
    finally:
        global_sensitivity_registry._exempt_keys.discard("q01")
        global_sensitivity_registry._sync_collapsed_sets()

    rows_unmasked = _unpack_long_sql_rows(
        records,
        mask_phi=False,
        pipeline=None,
        phi_keys={"Custom Secret Code"},
        variable_label_index=idx,
    )
    by_key_unmasked = {(r["form_id"], r["variable_name"]): r["value"] for r in rows_unmasked}
    assert by_key_unmasked[(10, "Q01")] == "John Doe"
    assert by_key_unmasked[(10, "Q02")] == "123-45-6789"
    assert by_key_unmasked[(20, "Q04")] == "TOP-SECRET-42"

    # 2. Streaming export_to_long_sql (default mask_phi=True, as_sdtm=False)
    sync_sdk = _make_sync_study_sdk()
    stream_db = tmp_path / "long_stream.db"
    export_to_long_sql(sync_sdk, "STUDY1", "long_vars", f"sqlite:///{stream_db}", mask_phi=True)
    stream_rows = _read_sqlite_long_rows(stream_db, "long_vars")
    assert stream_rows[(10, "Q01")] == MASKED
    assert stream_rows[(10, "Q02")] == MASKED
    assert stream_rows[(10, "Q03")] == "Alive"
    assert stream_rows[(20, "Q01")] == "Stable"
    assert sync_sdk.variables.list.call_count + sync_sdk.get_variables.call_count == 1

    # 3. Streaming export_to_long_sql honors pre-supplied extra["variable_label_index"] without fetching variables
    sync_sdk_extra = _make_sync_study_sdk()
    extra_db = tmp_path / "long_extra.db"
    export_to_long_sql(
        sync_sdk_extra,
        "STUDY1",
        "long_vars",
        f"sqlite:///{extra_db}",
        mask_phi=True,
        extra={"variable_label_index": idx},
    )
    extra_rows = _read_sqlite_long_rows(extra_db, "long_vars")
    assert extra_rows[(10, "Q01")] == MASKED
    assert extra_rows[(10, "Q02")] == MASKED
    assert extra_rows[(20, "Q01")] == "Stable"
    assert sync_sdk_extra.variables.list.call_count + sync_sdk_extra.get_variables.call_count == 0

    # 4. Streaming export_to_long_sql with mask_phi=False skips variable fetches and does not mask
    sync_sdk_nomask = _make_sync_study_sdk()
    nomask_db = tmp_path / "long_nomask.db"
    export_to_long_sql(
        sync_sdk_nomask, "STUDY1", "long_vars", f"sqlite:///{nomask_db}", mask_phi=False
    )
    nomask_rows = _read_sqlite_long_rows(nomask_db, "long_vars")
    assert nomask_rows[(10, "Q01")] == "John Doe"
    assert nomask_rows[(10, "Q02")] == "123-45-6789"
    assert sync_sdk_nomask.variables.list.call_count + sync_sdk_nomask.get_variables.call_count == 0

    # 5. Legacy mock _fetch_records path in export_to_long_sql
    legacy_sdk = _make_sync_study_sdk()
    legacy_mapper = MagicMock()
    legacy_mapper._fetch_records = MagicMock(return_value=records)
    legacy_db = tmp_path / "long_legacy.db"
    with patch("imednet.integrations.export._create_record_mapper", return_value=legacy_mapper):
        export_to_long_sql(
            legacy_sdk, "STUDY1", "long_vars", f"sqlite:///{legacy_db}", mask_phi=True
        )
    legacy_rows = _read_sqlite_long_rows(legacy_db, "long_vars")
    assert legacy_rows[(10, "Q01")] == MASKED
    assert legacy_rows[(10, "Q02")] == MASKED
    assert legacy_rows[(10, "Q03")] == "Alive"
    assert legacy_rows[(20, "Q01")] == "Stable"

    # 6. Async async_export_to_long_sql (mask_phi=True, pre-supplied index, and mask_phi=False)
    async_sdk = _make_async_study_sdk()
    async_db = tmp_path / "long_async.db"
    asyncio.run(
        async_export_to_long_sql(
            async_sdk, "STUDY1", "long_vars", f"sqlite:///{async_db}", mask_phi=True
        )
    )
    async_rows = _read_sqlite_long_rows(async_db, "long_vars")
    assert async_rows[(10, "Q01")] == MASKED
    assert async_rows[(10, "Q02")] == MASKED
    assert async_rows[(10, "Q03")] == "Alive"
    assert async_rows[(20, "Q01")] == "Stable"
    assert async_sdk.variables.list.call_count == 1

    async_sdk_nomask = _make_async_study_sdk()
    async_nomask_db = tmp_path / "long_async_nomask.db"
    asyncio.run(
        async_export_to_long_sql(
            async_sdk_nomask, "STUDY1", "long_vars", f"sqlite:///{async_nomask_db}", mask_phi=False
        )
    )
    async_nomask_rows = _read_sqlite_long_rows(async_nomask_db, "long_vars")
    assert async_nomask_rows[(10, "Q01")] == "John Doe"
    assert async_nomask_rows[(10, "Q02")] == "123-45-6789"
    assert async_sdk_nomask.variables.list.call_count == 0

    # 7. Missing or failing variable endpoints degrade safely to raw-key masking
    raw_phi_rec = Record(
        study_key="STUDY1",
        record_id=2001,
        subject_key="SUBJ-02",
        form_id=10,
        record_data={"patient_name": "Jane Roe", "Q03": "Alive"},
    )
    failing_sync_sdk = MagicMock()
    failing_sync_sdk._is_async = False
    failing_sync_sdk.variables.list.side_effect = RuntimeError("variables unavailable")
    failing_sync_sdk.records.list.return_value = [raw_phi_rec]
    degraded_sync_db = tmp_path / "long_degraded_sync.db"
    export_to_long_sql(
        failing_sync_sdk, "STUDY1", "long_vars", f"sqlite:///{degraded_sync_db}", mask_phi=True
    )
    degraded_sync_rows = _read_sqlite_long_rows(degraded_sync_db, "long_vars")
    assert degraded_sync_rows[(10, "patient_name")] == MASKED
    assert degraded_sync_rows[(10, "Q03")] == "Alive"

    failing_async_sdk = MagicMock()
    failing_async_sdk._is_async = True
    failing_async_sdk.variables.list = AsyncMock(side_effect=RuntimeError("variables unavailable"))
    failing_async_sdk.records.list = AsyncMock(return_value=[raw_phi_rec])
    degraded_async_db = tmp_path / "long_degraded_async.db"
    asyncio.run(
        async_export_to_long_sql(
            failing_async_sdk,
            "STUDY1",
            "long_vars",
            f"sqlite:///{degraded_async_db}",
            mask_phi=True,
        )
    )
    degraded_async_rows = _read_sqlite_long_rows(degraded_async_db, "long_vars")
    assert degraded_async_rows[(10, "patient_name")] == MASKED
    assert degraded_async_rows[(10, "Q03")] == "Alive"

    # 8. Direct _LongSQLSink honors config.extra["variable_label_index"]
    sink_cfg = TabularSinkConfig(
        study_key="STUDY1",
        mask_phi=True,
        extra={"variable_label_index": idx},
    )
    sink_db = tmp_path / "long_sink_direct.db"
    from sqlalchemy import create_engine

    sink_engine = create_engine(f"sqlite:///{sink_db}")
    sink = _LongSQLSink(
        "long_vars",
        sink_engine,
        sink_cfg,
        chunk_size=100,
        pipeline=None,
    )
    try:
        sink.write_batch(records, batch_id="b0")
    finally:
        sink.close()
    sink_rows = _read_sqlite_long_rows(sink_db, "long_vars")
    assert sink_rows[(10, "Q01")] == MASKED
    assert sink_rows[(10, "Q02")] == MASKED
    assert sink_rows[(20, "Q01")] == "Stable"
