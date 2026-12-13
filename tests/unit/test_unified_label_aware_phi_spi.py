"""Unit tests for the unified label-aware PHI normalization SPI contract."""

from __future__ import annotations

import asyncio
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

from imednet.datadict.cdisc_builders import build_dataset_json_bundle
from imednet.integrations.enrichment import CentralizedMapper, EnrichmentPipeline
from imednet.integrations.export import (
    TabularCSVSink,
    TabularSinkConfig,
    _build_form_export_contexts,
    _TabularTransformSink,
    async_export_to_csv,
    export_to_csv,
)
from imednet.integrations.parquet import export_to_hive_parquet
from imednet.models import VariableLabelIndex as ModelsVariableLabelIndex
from imednet.models.forms import Form
from imednet.models.records import Record
from imednet.models.sdtm import (
    VariableLabelIndex,
    _SdtmNormalizer,
    _SdtmSubjectStreamOrderer,
    async_iter_subject_ordered_sdtm_records,
    iter_subject_ordered_sdtm_records,
    transform_records_to_sdtm_rows,
)
from imednet.models.study_config import MappingRule, StudyConfiguration
from imednet.models.variables import Variable
from imednet.spi.models import VariableLabelIndex as SpiModelsVariableLabelIndex
from imednet.spi.sinks import (
    SinkConfig,
    build_sink_mapper,
)
from imednet.spi.sinks import (
    VariableLabelIndex as SpiSinksVariableLabelIndex,
)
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
