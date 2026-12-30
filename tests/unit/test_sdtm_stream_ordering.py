"""Unit, parity, and async responsiveness tests for SDTM lightweight ordering and stream orderer."""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from pydantic import BaseModel, ConfigDict, Field

from imednet.integrations.enrichment import EnrichmentPipeline
from imednet.models.forms import Form
from imednet.models.records import Record
from imednet.models.sdtm import (
    _MASKED_SENTINEL,
    VariableLabelIndex,
    _SdtmNormalizer,
    _SdtmSubjectStreamOrderer,
    async_iter_subject_ordered_sdtm_records,
    iter_subject_ordered_sdtm_records,
    transform_records_to_sdtm_rows,
)
from imednet.models.study_config import MappingRule, StudyConfiguration
from imednet.models.variables import Variable


def _make_synthetic_ae_records(count: int = 2000, *, subjects: int = 50) -> list[Record]:
    """Generate deterministic out-of-order synthetic AE Record instances."""
    rng = random.Random(42)
    records: list[Record] = []
    terms = ("Headache", "Nausea", "Fever", "Fatigue", "Rash", "Dizziness")
    severities = ("MILD", "MODERATE", "SEVERE")
    for idx in range(count):
        subj_num = rng.randint(1, subjects)
        day = rng.randint(1, 28)
        month = rng.randint(1, 12)
        records.append(
            Record(
                record_id=count - idx,
                study_key="STUDY_BENCH",
                subject_key=f"SUBJ-{subj_num:03d}",
                form_id=10,
                form_key="F_AE",
                date_created=datetime(2025, month, day, tzinfo=UTC),
                record_data={
                    "AETERM": rng.choice(terms),
                    "AEDECOD": rng.choice(terms).upper(),
                    "AESTDTC": f"2025-{month:02d}-{day:02d}",
                    "AEENDTC": f"2025-{month:02d}-{min(day + 1, 28):02d}",
                    "AESEV": rng.choice(severities),
                    "AESER": "N",
                    "AEOUT": "RECOVERED/RESOLVED",
                    "AEREL": "NOT RELATED",
                    "AEACN": "DOSE NOT CHANGED",
                    "PATIENT_NAME": f"Patient {subj_num}",
                },
            )
        )
    return records


def test_streaming_sdtm_export_invokes_prepare_record_once_per_record_sync_and_async() -> None:
    """Ordering uses lightweight keys so prepare_record runs once per record, not twice."""
    records = _make_synthetic_ae_records(2000, subjects=40)
    expected_rows = transform_records_to_sdtm_rows(
        records,
        domain="AE",
        study_key="STUDY_BENCH",
        mask_phi=True,
    )

    orig_prepare = _SdtmNormalizer.prepare_record
    sync_calls = 0

    def _counting_sync_prepare(self: _SdtmNormalizer, rec: Any, orig_idx: int) -> Any:
        nonlocal sync_calls
        sync_calls += 1
        return orig_prepare(self, rec, orig_idx)

    with patch.object(_SdtmNormalizer, "prepare_record", _counting_sync_prepare):
        ordered_sync = list(
            iter_subject_ordered_sdtm_records(
                records,
                study_key="STUDY_BENCH",
                sdtm_domain="AE",
                mask_phi=True,
                source_is_ordered=False,
            )
        )
        assert sync_calls == 0
        rows_sync = transform_records_to_sdtm_rows(
            ordered_sync,
            domain="AE",
            study_key="STUDY_BENCH",
            mask_phi=True,
        )
    assert sync_calls == 2000
    assert rows_sync == expected_rows

    async_calls = 0

    def _counting_async_prepare(self: _SdtmNormalizer, rec: Any, orig_idx: int) -> Any:
        nonlocal async_calls
        async_calls += 1
        return orig_prepare(self, rec, orig_idx)

    async def _collect_async() -> list[Any]:
        return [
            r
            async for r in async_iter_subject_ordered_sdtm_records(
                records,
                study_key="STUDY_BENCH",
                sdtm_domain="AE",
                mask_phi=True,
                source_is_ordered=False,
            )
        ]

    with patch.object(_SdtmNormalizer, "prepare_record", _counting_async_prepare):
        ordered_async = asyncio.run(_collect_async())
        assert async_calls == 0
        rows_async = transform_records_to_sdtm_rows(
            ordered_async,
            domain="AE",
            study_key="STUDY_BENCH",
            mask_phi=True,
        )
    assert async_calls == 2000
    assert rows_async == expected_rows


class _FlatAliasedAeModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    record_id: int = Field(alias="recordId")
    subject_key: str = Field(alias="subjectKey")
    ae_term: str = Field(alias="AETERM")
    ae_start: str = Field(alias="AESTDTC")


@pytest.mark.parametrize(
    ("domain", "payload"),
    [
        ("AE", {"AETERM": "Headache", "AESTDTC": "2025-03-01", "AESEV": "MILD"}),
        ("AE", {"aeterm": "Rash", "ae_start_date": "2025-02-15", "PATIENT_NAME": "Jane"}),
        ("AE", {"AETERM": "NoDate", "CUSTOM_DTC": "2025-04-05"}),
        ("AE", {"AETERM": "BirthFallback", "BRTHDTC": "1980-05-10"}),
        ("DM", {"SUBJID": "001", "RFSTDTC": "2025-01-01", "BRTHDTC": "1979-03-04", "SEX": "F"}),
        ("VS", {"VSTESTCD": "SYSBP", "VSTEST": "Systolic BP", "VSDTC": "2025-03-10T08:00:00Z"}),
        ("LB", {"LBTESTCD": "ALT", "LBDTC": "2025-03-11"}),
        ("CM", {"CMTRT": "Aspirin", "CMSTDTC": "2025-01-12"}),
        ("EX", {"EXTRT": "DrugA", "EXSTDTC": "2025-01-15"}),
        ("MH", {"MHTERM": "Asthma", "MHSTDTC": "2020-06-01"}),
        ("XX", {"XXTERM": "CustomTopic", "XXSTDTC": "2025-07-01", "EXTRA_DTC": "2025-08-01"}),
    ],
)
@pytest.mark.parametrize("mask_phi", [True, False])
def test_extract_ordering_key_matches_prepare_record_across_domains(
    domain: str,
    payload: dict[str, Any],
    mask_phi: bool,
) -> None:
    """Lightweight extract_ordering_key matches prepare_record across standard, DM, and custom domains."""
    norm = _SdtmNormalizer(
        domain=domain,
        study_key="STUDY_PARITY",
        include_deleted=False,
        mask_phi=mask_phi,
    )
    variants: list[Any] = [
        Record(
            record_id=101,
            study_key="STUDY_PARITY",
            subject_key="SUBJ-01",
            form_id=1,
            form_key=f"F_{domain}",
            record_data=dict(payload),
        ),
        {
            "recordId": 102,
            "subjectKey": "SUBJ-02",
            "formId": 1,
            "recordData": dict(payload),
        },
        {
            "record_id": 103,
            "subject_key": "SUBJ-03",
            "record_data": dict(payload),
        },
        {"recordId": 104, "subjectKey": "SUBJ-04", **payload},
        SimpleNamespace(record_id=105, subject_key="SUBJ-05", record_data=dict(payload)),
    ]
    for idx, rec in enumerate(variants):
        prepared = norm.prepare_record(rec, idx)
        extracted = norm.extract_ordering_key(rec, idx)
        assert prepared is not None and extracted is not None
        assert extracted == (prepared.usubjid, prepared.sort_key)

    deleted_rec = {"recordId": 999, "subjectKey": "SUBJ-DEL", "deleted": True, **payload}
    assert norm.prepare_record(deleted_rec, 99) is None
    assert norm.extract_ordering_key(deleted_rec, 99) is None


def test_extract_ordering_key_matches_prepare_record_for_flat_pydantic_model() -> None:
    """Flat BaseModel without record_data preserves exact parity with prepare_record."""
    norm = _SdtmNormalizer(
        domain="AE",
        study_key="STUDY_MODEL",
        include_deleted=True,
        mask_phi=True,
    )
    rec = _FlatAliasedAeModel(
        recordId=77,
        subjectKey="SUBJ-77",
        AETERM="Cough",
        AESTDTC="2025-05-05",
    )
    prepared = norm.prepare_record(rec, 3)
    extracted = norm.extract_ordering_key(rec, 3)
    assert prepared is not None and extracted is not None
    assert extracted == (prepared.usubjid, prepared.sort_key)


def test_extract_ordering_key_skips_non_ordering_enrichment_and_runs_ordering_rules() -> None:
    """EnrichmentPipeline.process runs only when active rules can change USUBJID, DTC, or topic_vars."""
    non_ordering_cfg = StudyConfiguration(
        study_key="STUDY_ENR",
        mappings=[
            MappingRule(
                source_form_key="F_AE",
                source_variable_name="RAW_SEV",
                target_field="AESEV",
                domain="AE",
            )
        ],
        terminology={"AE.AESEV": {"1": "MILD", "2": "SEVERE"}},
    )
    non_ordering_pipe = EnrichmentPipeline(non_ordering_cfg)
    norm_skip = _SdtmNormalizer(
        domain="AE",
        study_key="STUDY_ENR",
        include_deleted=True,
        mask_phi=True,
        pipeline=non_ordering_pipe,
    )
    rec = Record(
        record_id=10,
        study_key="STUDY_ENR",
        subject_key="SUBJ-01",
        form_key="F_AE",
        record_data={"AETERM": "Fever", "AESTDTC": "2025-01-10", "RAW_SEV": "1"},
    )
    prepared_skip = norm_skip.prepare_record(rec, 0)
    assert prepared_skip is not None

    with patch.object(non_ordering_pipe, "process", wraps=non_ordering_pipe.process) as process_spy:
        extracted_skip = norm_skip.extract_ordering_key(rec, 0)
        assert process_spy.call_count == 0
    assert extracted_skip == (prepared_skip.usubjid, prepared_skip.sort_key)

    ordering_cfg = StudyConfiguration(
        study_key="STUDY_ENR",
        mappings=[
            MappingRule(
                source_form_key="F_AE",
                source_variable_name="RAW_START",
                target_field="AESTDTC",
                domain="AE",
            ),
            MappingRule(
                source_form_key="F_AE",
                source_variable_name="RAW_TERM",
                target_field="AETERM",
                domain="AE",
            ),
        ],
        terminology={"AE.AETERM": {"100": "HEADACHE"}},
    )
    ordering_pipe = EnrichmentPipeline(ordering_cfg)
    norm_run = _SdtmNormalizer(
        domain="AE",
        study_key="STUDY_ENR",
        include_deleted=True,
        mask_phi=True,
        pipeline=ordering_pipe,
    )
    rec_ord = Record(
        record_id=11,
        study_key="STUDY_ENR",
        subject_key="SUBJ-02",
        form_key="F_AE",
        record_data={"RAW_TERM": "100", "RAW_START": "2025-02-20"},
    )
    prepared_run = norm_run.prepare_record(rec_ord, 1)
    assert prepared_run is not None

    with patch.object(ordering_pipe, "process", wraps=ordering_pipe.process) as run_spy:
        extracted_run = norm_run.extract_ordering_key(rec_ord, 1)
        assert run_spy.call_count == 1
    assert extracted_run == (prepared_run.usubjid, prepared_run.sort_key)

    class _DuckPipeline:
        def process(self, data: dict[str, Any], *, mask_phi: bool = False) -> dict[str, Any]:
            out = dict(data)
            out["AETERM"] = f"DUCK_{out.get('AETERM', '')}"
            return out

    duck_norm = _SdtmNormalizer(
        domain="AE",
        study_key="STUDY_ENR",
        include_deleted=True,
        mask_phi=True,
        pipeline=_DuckPipeline(),
    )
    duck_prep = duck_norm.prepare_record(rec, 2)
    duck_ext = duck_norm.extract_ordering_key(rec, 2)
    assert duck_prep is not None and duck_ext is not None
    assert duck_ext == (duck_prep.usubjid, duck_prep.sort_key)


def test_extract_ordering_key_label_aware_phi_and_sensitive_extra_dtc_parity() -> None:
    """Label-aware PHI masking matches prepare_record for remapped USUBJID and sensitive extra DTC."""
    forms = [Form(formId=10, formKey="AE_FORM", formName="Adverse Events")]
    variables = [
        Variable(variableId=1, formId=10, variableName="Q_01", label="Patient Name"),
        Variable(variableId=2, formId=10, variableName="Q_DTC", label="Patient SSN Date"),
    ]
    label_index = VariableLabelIndex.from_metadata(variables, forms)
    study_cfg = StudyConfiguration(
        study_key="STUDY_PHI",
        mappings=[
            MappingRule(
                source_form_key="AE_FORM",
                source_variable_name="Q_01",
                target_field="USUBJID",
                domain="AE",
            )
        ],
    )
    pipeline = EnrichmentPipeline(study_cfg)
    norm = _SdtmNormalizer(
        domain="AE",
        study_key="STUDY_PHI",
        include_deleted=True,
        mask_phi=True,
        pipeline=pipeline,
        variable_label_index=label_index,
    )
    rec = {
        "recordId": 5,
        "subjectKey": "SUBJ-A",
        "formId": 10,
        "recordData": {
            "Q_01": "Alice Smith",
            "Q_DTC": "2025-01-01",
            "FALLBACK_DTC": "2025-06-15",
            "AETERM": "Rash",
        },
    }
    prepared = norm.prepare_record(rec, 0)
    extracted = norm.extract_ordering_key(rec, 0)
    assert prepared is not None and extracted is not None
    assert extracted[0] == _MASKED_SENTINEL == prepared.usubjid
    assert extracted == (prepared.usubjid, prepared.sort_key)


def test_unified_stream_orderer_sync_async_parity_and_monotonic_guards() -> None:
    """Sync and async iterators share one state machine across ordered, fallback, and error paths."""
    records_out_of_order = [
        Record(
            record_id=2,
            study_key="STUDY_U",
            subject_key="S02",
            form_key="F_AE",
            record_data={"AETERM": "Second", "AESTDTC": "2025-02-01"},
        ),
        Record(
            record_id=1,
            study_key="STUDY_U",
            subject_key="S01",
            form_key="F_AE",
            record_data={"AETERM": "First", "AESTDTC": "2025-01-01"},
        ),
        Record(
            record_id=3,
            study_key="STUDY_U",
            subject_key="S01",
            form_key="F_AE",
            record_data={"AETERM": "Earlier", "AESTDTC": "2024-12-01"},
        ),
    ]

    def _sync_gen(items: list[Record]) -> Iterator[Record]:
        yield from items

    async def _async_gen(items: list[Record]) -> AsyncIterator[Record]:
        for item in items:
            yield item

    # Pre-yield out-of-order fallback when source_is_ordered=True
    sync_fallback = list(
        iter_subject_ordered_sdtm_records(
            _sync_gen(records_out_of_order),
            study_key="STUDY_U",
            sdtm_domain="AE",
            source_is_ordered=True,
        )
    )

    async def _run_async_fallback() -> list[Any]:
        return [
            r
            async for r in async_iter_subject_ordered_sdtm_records(
                _async_gen(records_out_of_order),
                study_key="STUDY_U",
                sdtm_domain="AE",
                source_is_ordered=True,
            )
        ]

    async_fallback = asyncio.run(_run_async_fallback())
    assert [r.record_id for r in sync_fallback] == [3, 1, 2]
    assert [r.record_id for r in async_fallback] == [3, 1, 2]

    # Post-yield non-monotonic violation raises ValueError in both sync and async
    violation_records = [
        Record(
            record_id=1,
            study_key="STUDY_U",
            subject_key="S01",
            form_key="F_AE",
            record_data={"AETERM": "A"},
        ),
        Record(
            record_id=2,
            study_key="STUDY_U",
            subject_key="S02",
            form_key="F_AE",
            record_data={"AETERM": "B"},
        ),
        Record(
            record_id=3,
            study_key="STUDY_U",
            subject_key="S01",
            form_key="F_AE",
            record_data={"AETERM": "Late"},
        ),
    ]
    with pytest.raises(ValueError, match="Non-monotonic USUBJID"):
        list(
            iter_subject_ordered_sdtm_records(
                _sync_gen(violation_records),
                study_key="STUDY_U",
                sdtm_domain="AE",
                source_is_ordered=True,
            )
        )

    async def _run_async_violation() -> list[Any]:
        return [
            r
            async for r in async_iter_subject_ordered_sdtm_records(
                _async_gen(violation_records),
                study_key="STUDY_U",
                sdtm_domain="AE",
                source_is_ordered=True,
            )
        ]

    with pytest.raises(ValueError, match="Non-monotonic USUBJID"):
        asyncio.run(_run_async_violation())

    # Large monotonic subject group crosses inline threshold for async thread-offloaded sort
    large_monotonic = [
        Record(
            record_id=idx,
            study_key="STUDY_U",
            subject_key="S01" if idx < 80 else "S02",
            form_key="F_AE",
            record_data={"AETERM": f"T{idx}", "AESTDTC": f"2025-01-{(idx % 28) + 1:02d}"},
        )
        for idx in range(90)
    ]
    sync_mono = list(
        iter_subject_ordered_sdtm_records(
            _sync_gen(large_monotonic),
            study_key="STUDY_U",
            sdtm_domain="AE",
            source_is_ordered=True,
        )
    )

    async def _run_async_mono() -> list[Any]:
        return [
            r
            async for r in async_iter_subject_ordered_sdtm_records(
                _sync_gen(large_monotonic),
                study_key="STUDY_U",
                sdtm_domain="AE",
                source_is_ordered=True,
            )
        ]

    async_mono = asyncio.run(_run_async_mono())
    assert [r.record_id for r in async_mono] == [r.record_id for r in sync_mono]

    # Guard on ingest_chunk when not buffering
    orderer = _SdtmSubjectStreamOrderer(
        study_key="STUDY_U",
        sdtm_domain="AE",
        source_is_ordered=True,
    )
    orderer.begin_stream(materialize_all=False)
    with pytest.raises(RuntimeError, match="buffering mode"):
        orderer.ingest_chunk([])


def test_async_iter_subject_ordered_sdtm_records_yields_to_event_loop_heartbeat() -> None:
    """Async ordering with source_is_ordered=False offloads chunks and avoids long loop stalls."""
    records = _make_synthetic_ae_records(2000, subjects=50)

    async def _run_with_heartbeat() -> tuple[int, int, float]:
        ticks = 0
        max_gap_ms = 0.0
        stop = asyncio.Event()

        async def _heartbeat() -> None:
            nonlocal ticks, max_gap_ms
            last = time.perf_counter()
            while not stop.is_set():
                await asyncio.sleep(0.002)
                now = time.perf_counter()
                gap_ms = (now - last) * 1000.0
                max_gap_ms = max(max_gap_ms, gap_ms)
                last = now
                ticks += 1

        hb_task = asyncio.create_task(_heartbeat())
        count = 0
        try:
            async for _ in async_iter_subject_ordered_sdtm_records(
                records,
                study_key="STUDY_BENCH",
                sdtm_domain="AE",
                mask_phi=True,
                source_is_ordered=False,
            ):
                count += 1
        finally:
            stop.set()
            await hb_task
        return count, ticks, max_gap_ms

    emitted_count, heartbeat_ticks, max_stall_ms = asyncio.run(_run_with_heartbeat())
    assert emitted_count == 2000
    assert heartbeat_ticks >= 2
    assert max_stall_ms < 50.0, f"Event loop stalled for {max_stall_ms:.2f} ms"
