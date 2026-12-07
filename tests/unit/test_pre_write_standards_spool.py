"""Unit and acceptance tests for pre-write study standards readiness spooling."""

from __future__ import annotations

import json
import logging
import math
import sqlite3
import stat
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import Enum
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import duckdb
import pandas as pd
import pytest

import imednet.integrations.sink_base as sink_base_mod
from imednet import cli as root_cli
from imednet.errors import ExportError, StandardsValidationError
from imednet.errors.export import StandardsValidationError as DirectStandardsValidationError
from imednet.integrations.cdisc_export import export_to_dataset_json, export_to_odm
from imednet.integrations.export import (
    export_to_csv,
    export_to_duckdb,
    export_to_duckdb_by_form,
    export_to_excel,
    export_to_hive_parquet,
    export_to_parquet,
    export_to_sql,
    export_to_sql_by_form,
)
from imednet.integrations.sink_base import (
    AsyncExportSink,
    ExportSink,
    SinkConfig,
    _RecordSpool,
    async_run_streaming_export,
    evaluate_standards_readiness,
    get_state_provider,
    run_streaming_export,
)
from imednet.models import StandardsReadinessAccumulator
from imednet.models.forms import Form
from imednet.models.records import Record
from imednet.models.standards import (
    PROFILE_REGISTRY,
    StandardsReadinessValidator,
)
from imednet.models.study_config import StudyConfiguration
from imednet.models.variables import Variable
from imednet.spi.errors import StandardsValidationError as SpiStandardsValidationError


class _SampleStatusEnum(Enum):
    ACTIVE = "active"
    HELD = "held"


def _make_mock_study_sdk(
    records: list[Record],
    *,
    forms: list[Form],
    variables: list[Variable],
) -> MagicMock:
    """Create a stateful mock SDK supporting forms, variables, filters, and watermarks."""
    from imednet.integrations.sink_base import (
        extract_record_timestamp,
        normalize_watermark_datetime,
    )

    def _list_records(**kw: Any) -> Any:
        flt = str(kw.get("filter", "") or "")
        items = [r.model_copy(deep=True) for r in records]
        if kw.get("deleted") is False:
            items = [r for r in items if not r.deleted]
        elif kw.get("deleted") is True:
            items = [r for r in items if r.deleted]
        if kw.get("dateModified") is not None:
            dm = kw["dateModified"]
            if isinstance(dm, tuple) and len(dm) == 2:
                op_str, raw_ts = dm
                wm_dt = normalize_watermark_datetime(raw_ts)
                if wm_dt is not None and op_str == ">=":
                    items = [
                        r
                        for r in items
                        if (ts := extract_record_timestamp(r)) is not None and ts >= wm_dt
                    ]
        if kw.get("formId") is not None:
            raw_fids = kw["formId"]
            if isinstance(raw_fids, tuple) and len(raw_fids) == 2 and raw_fids[0] in ("==", "="):
                fids = {int(raw_fids[1])}
            elif isinstance(raw_fids, (list, tuple, set)):
                fids = {int(x) for x in raw_fids}
            else:
                fids = {int(raw_fids)}
            items = [r for r in items if r.form_id in fids]
        for clause in (c.strip() for c in flt.split(";") if c.strip()):
            if clause == "deleted==false":
                items = [r for r in items if not r.deleted]
            elif clause.startswith("dateModified>="):
                wm_dt = normalize_watermark_datetime(clause.split(">=", 1)[1])
                if wm_dt is not None:
                    items = [
                        r
                        for r in items
                        if (ts := extract_record_timestamp(r)) is not None and ts >= wm_dt
                    ]
            elif clause.startswith("formId=="):
                fid = int(clause.split("==", 1)[1])
                items = [r for r in items if r.form_id == fid]
        if kw.get("sort") == "subjectKey,asc;recordId,asc":
            items.sort(key=lambda r: (str(r.subject_key or ""), int(r.record_id or 0)))
        return iter(items)

    sdk = MagicMock()
    sdk.get_forms.return_value = list(forms)
    sdk.forms.list.return_value = list(forms)
    sdk.get_intervals.return_value = []
    sdk.visits.list.return_value = []
    sdk.get_variables.return_value = list(variables)
    sdk.variables.list.side_effect = lambda **kw: (
        [v for v in variables if v.form_id == int(kw["formId"])]
        if "formId" in kw
        else list(variables)
    )
    sdk.records.list.side_effect = _list_records
    sdk.get_records.side_effect = lambda _sk, **kw: list(_list_records(**kw))
    return sdk


def _build_ten_record_ae_study_90_percent() -> tuple[list[Form], list[Variable], list[Record]]:
    """Build a 10-record AE dataset scoring 90.0% overall (45/50 expected fields under 'general').

    Records 1..7 have all 5 expected fields (100% each).
    Records 8..9 miss 1 recommended field (80% each).
    Record 10 misses 3 fields? Wait: missing 2 recommended fields on Record 10 gives 3/5 = 60.0% < 80.0%,
    and missing 1 recommended field on Records 7, 8, 9 gives 3 + 2 = 5 missing recommended fields total:
    45 / 50 = 90.0% study score with ZERO ERROR violations, while Record 10 alone scores 60.0% (< 80.0%).
    """
    ae_form = Form(
        form_id=101,
        form_key="AE",
        form_name="Adverse Events",
        form_type="Standard",
        date_created="2026-01-01T00:00:00Z",
        date_modified="2026-01-01T00:00:00Z",
    )
    ae_vars = [
        Variable(
            variable_id=1,
            variable_name="aeTerm",
            label="AE Term",
            variable_type="text",
            form_id=101,
            form_key="AE",
        ),
        Variable(
            variable_id=2,
            variable_name="aeSeverity",
            label="AE Severity",
            variable_type="text",
            form_id=101,
            form_key="AE",
        ),
        Variable(
            variable_id=3,
            variable_name="aeDecod",
            label="AE Dictionary Term",
            variable_type="text",
            form_id=101,
            form_key="AE",
        ),
        Variable(
            variable_id=4,
            variable_name="aeRelationship",
            label="AE Causality",
            variable_type="text",
            form_id=101,
            form_key="AE",
        ),
    ]
    records: list[Record] = []
    for idx in range(1, 11):
        rec_data: dict[str, Any] = {
            "subjectKey": f"SUBJ-{idx:03d}",
            "aeTerm": f"Headache {idx}",
            "aeSeverity": "MILD",
        }
        if idx <= 6:
            rec_data["aeDecod"] = "Headache"
            rec_data["aeRelationship"] = "POSSIBLE"
        elif idx in (7, 8, 9):
            # Missing 1 recommended field -> 4/5 = 80.0%
            rec_data["aeDecod"] = "Headache"
        else:
            # Record 10: missing both recommended fields -> 3/5 = 60.0% (< 80.0% per-record!)
            pass
        records.append(
            Record(
                record_id=idx,
                form_id=101,
                form_key="AE",
                subject_id=idx,
                subject_key=f"SUBJ-{idx:03d}",
                date_created="2026-01-10T00:00:00Z",
                date_modified=f"2026-01-10T00:00:{idx:02d}Z",
                record_data=rec_data,
            )
        )
    return [ae_form], ae_vars, records


def test_standards_validation_error_hierarchy_and_exports() -> None:
    """Requirement 1: StandardsValidationError subclasses ExportError and is re-exported cleanly."""
    assert StandardsValidationError is DirectStandardsValidationError
    assert StandardsValidationError is SpiStandardsValidationError
    assert issubclass(StandardsValidationError, ExportError)

    err = StandardsValidationError(
        "Readiness failed",
        score=60.0,
        min_standards_score=80.0,
        profile="drug",
        violations=[],
    )
    assert isinstance(err, ExportError)
    assert err.score == 60.0
    assert err.min_standards_score == 80.0
    assert err.profile == "drug"
    assert err.violations == ()


def test_standards_readiness_accumulator_incremental_parity_and_direct_validator_defaults() -> None:
    """Requirements 2 & 5: Accumulator matches full-dataset scoring while score_records defaults to 'error'."""
    profile = PROFILE_REGISTRY.get("general")
    validator = StandardsReadinessValidator(profile=profile)

    _, _, ae_records = _build_ten_record_ae_study_90_percent()
    ae_dicts = [dict(r.record_data) for r in ae_records]

    acc = StandardsReadinessAccumulator(profile=profile)
    for payload in ae_dicts:
        acc.add_record("AE", payload)
    inc_report = acc.finalize()
    direct_report = validator.score_records(records_by_domain={"AE": ae_dicts})

    assert inc_report.score == pytest.approx(90.0)
    assert direct_report.score == pytest.approx(90.0)
    assert inc_report.successfully_validated_fields == 45
    assert inc_report.total_expected_fields == 50
    assert not any(v.severity == "ERROR" for v in inc_report.violations)
    assert inc_report.domain_scores == direct_report.domain_scores
    assert len(inc_report.violations) == len(direct_report.violations) == 5

    # Direct validator defaults to unconfigured_domain_policy="error" -> unmapped ECG zeroes study score
    mixed_by_domain = {
        "AE": ae_dicts,
        "ECG": [{"subjectKey": "SUBJ-001", "ecgHr": 72}],
    }
    strict_mixed = validator.score_records(records_by_domain=mixed_by_domain)
    assert strict_mixed.score == 0.0
    assert strict_mixed.is_ready is False

    # Warn policy keeps AE 90.0% and emits warning for unmapped ECG
    warn_mixed = validator.score_records(
        records_by_domain=mixed_by_domain,
        unconfigured_domain_policy="warn",
    )
    assert warn_mixed.score == pytest.approx(90.0)
    assert warn_mixed.domain_scores == {"AE": pytest.approx(90.0)}
    assert any("ECG" in w for w in warn_mixed.warnings)

    # Zero governed Variable rules matched across entire study must still score 0.0 under warn/ignore
    only_unmapped_warn = validator.score_records(
        records_by_domain={"ECG": [{"subjectKey": "SUBJ-001", "ecgHr": 72}]},
        unconfigured_domain_policy="warn",
    )
    assert only_unmapped_warn.score == 0.0
    assert only_unmapped_warn.total_expected_fields == 0
    assert only_unmapped_warn.is_ready is False


def test_record_spool_bounds_memory_spills_0600_and_cleans_up_on_exception() -> None:
    """Requirement 6 & Constraints: _RecordSpool caps memory, uses 0600 JSONL spill, and unlinks in finally."""
    captured_spill_path: Path | None = None
    sample_records = [
        Record(
            record_id=i,
            form_id=101,
            form_key="AE",
            subject_id=i,
            subject_key=f"SUBJ-{i:03d}",
            date_modified="2026-01-10T12:00:00Z",
            record_data={
                "subjectKey": f"SUBJ-{i:03d}",
                "visitDate": date(2026, 1, 10),
                "recordedAt": datetime(2026, 1, 10, 12, 0, tzinfo=UTC),
                "dose": Decimal("12.50"),
                "status": _SampleStatusEnum.ACTIVE,
                "tags": ("primary", "safety"),
                "flags": {"urgent"},
                "frozen": frozenset({"locked"}),
                "rawBytes": b"clinical-payload",
                "nanVal": float("nan"),
                "meta": SimpleNamespace(reviewer="auditor"),
            },
        )
        for i in range(1, 8)
    ]

    with _RecordSpool(max_buffered_records=2) as spool:
        for item in sample_records:
            spool.append(item)
            assert len(spool._buffer) <= 2

        captured_spill_path = spool.spill_path
        assert captured_spill_path is not None
        assert captured_spill_path.exists()
        mode = stat.S_IMODE(captured_spill_path.stat().st_mode)
        assert mode == 0o600
        assert spool.spilled_count == 6
        assert len(spool) == 7

        replayed_batches = list(spool.iter_batches(3))
        assert [len(b) for b in replayed_batches] == [3, 3, 1]
        replayed = [r for batch in replayed_batches for r in batch]
        assert [r.record_id for r in replayed] == list(range(1, 8))
        first_data = replayed[0].record_data
        assert first_data["visitDate"] == date(2026, 1, 10)
        assert first_data["recordedAt"] == datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
        assert first_data["dose"] == Decimal("12.50")
        assert first_data["status"] == _SampleStatusEnum.ACTIVE
        assert first_data["tags"] == ("primary", "safety")
        assert first_data["flags"] == {"urgent"}
        assert first_data["frozen"] == frozenset({"locked"})
        assert first_data["rawBytes"] == b"clinical-payload"
        assert math.isnan(first_data["nanVal"])
        assert first_data["meta"].reviewer == "auditor"

    assert captured_spill_path is not None
    assert not captured_spill_path.exists()

    # Verify finally cleanup when an exception occurs mid-flight
    err_spill_path: Path | None = None
    with pytest.raises(RuntimeError, match="simulated failure"):
        with _RecordSpool(max_buffered_records=1) as err_spool:
            err_spool.append({"id": 1})
            err_spool.append({"id": 2})
            err_spill_path = err_spool.spill_path
            assert err_spill_path is not None and err_spill_path.exists()
            raise RuntimeError("simulated failure")

    assert err_spill_path is not None
    assert not err_spill_path.exists()


def test_ungated_export_bypasses_record_spool(monkeypatch: pytest.MonkeyPatch) -> None:
    """Constraint: Bypass _RecordSpool when both standards_profile and min_standards_score are None."""
    forms, variables, records = _build_ten_record_ae_study_90_percent()
    sdk = _make_mock_study_sdk(records[:3], forms=forms, variables=variables)

    def _forbid_spool(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("_RecordSpool should not be instantiated for ungated exports")

    monkeypatch.setattr(sink_base_mod, "_RecordSpool", _forbid_spool)

    written_batches: list[list[Any]] = []

    class _DirectSink(ExportSink):
        def write_batch(self, batch: Any, *, batch_id: str) -> int:
            written_batches.append(list(batch))
            return len(batch)

        def flush(self) -> None:
            pass

        def close(self) -> None:
            pass

    cfg = SinkConfig(study_key="STUDY-BYPASS", batch_size=2)
    total = run_streaming_export(sdk, "STUDY-BYPASS", _DirectSink(cfg), cfg)
    assert total == 3
    assert [len(b) for b in written_batches] == [2, 1]


def test_ac1_ten_record_ae_90_percent_deterministic_across_batch_sizes_and_sinks(
    tmp_path: Path,
) -> None:
    """AC 1: 10-record AE dataset (90.0%) with min_standards_score=80.0 succeeds identically at batch_size=1 and 500."""
    forms, variables, records = _build_ten_record_ae_study_90_percent()
    sdk = _make_mock_study_sdk(records, forms=forms, variables=variables)

    report = evaluate_standards_readiness(records, study_key="STUDY-AC1")
    assert report.score == pytest.approx(90.0)
    assert not any(v.severity == "ERROR" for v in report.violations)

    for batch_size in (1, 500):
        sub_dir = tmp_path / f"bs_{batch_size}"
        sub_dir.mkdir(parents=True, exist_ok=True)

        csv_path = sub_dir / "ae.csv"
        export_to_csv(
            sdk,
            "STUDY-AC1",
            csv_path,
            min_standards_score=80.0,
            batch_size=batch_size,
            max_buffered_records=2,
        )
        assert len(pd.read_csv(csv_path)) == 10

        sqlite_path = sub_dir / "ae.sqlite"
        export_to_sql(
            sdk,
            "STUDY-AC1",
            "ae_records",
            f"sqlite:///{sqlite_path}",
            min_standards_score=80.0,
            batch_size=batch_size,
            max_buffered_records=2,
        )
        with sqlite3.connect(sqlite_path) as conn:
            row_count = conn.execute("SELECT COUNT(*) FROM ae_records").fetchone()[0]
        assert row_count == 10

        dsj_path = sub_dir / "ae.dataset.json"
        export_to_dataset_json(
            sdk,
            "STUDY-AC1",
            dsj_path,
            min_standards_score=80.0,
            batch_size=batch_size,
            max_buffered_records=2,
        )
        dsj_payload = json.loads(dsj_path.read_text(encoding="utf-8"))
        assert dsj_payload["records"] == 10

        by_form_sqlite = sub_dir / "by_form_ae.sqlite"
        export_to_sql_by_form(
            sdk,
            "STUDY-AC1",
            f"sqlite:///{by_form_sqlite}",
            min_standards_score=80.0,
            batch_size=batch_size,
            max_buffered_records=2,
        )
        with sqlite3.connect(by_form_sqlite) as conn:
            bf_count = conn.execute('SELECT COUNT(*) FROM "AE"').fetchone()[0]
        assert bf_count == 10

    # Verify byte/content parity between batch_size=1 and batch_size=500
    pd.testing.assert_frame_equal(
        pd.read_csv(tmp_path / "bs_1" / "ae.csv"),
        pd.read_csv(tmp_path / "bs_500" / "ae.csv"),
    )
    dsj_1 = json.loads((tmp_path / "bs_1" / "ae.dataset.json").read_text(encoding="utf-8"))
    dsj_500 = json.loads((tmp_path / "bs_500" / "ae.dataset.json").read_text(encoding="utf-8"))
    assert dsj_1["rows"] == dsj_500["rows"]


@pytest.mark.asyncio
async def test_ac2_failing_gate_writes_zero_files_zero_db_rows_and_leaves_checkpoints_unchanged(
    tmp_path: Path,
) -> None:
    """AC 2: Failing a readiness gate raises StandardsValidationError with zero partial writes or checkpoint mutations."""
    forms, variables, records = _build_ten_record_ae_study_90_percent()
    sdk = _make_mock_study_sdk(records, forms=forms, variables=variables)

    ledger_path = tmp_path / "checkpoints.json"
    provider = get_state_provider(ledger_path=str(ledger_path))
    initial_wm = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    provider.set_last_timestamp(
        "STUDY-FAIL",
        "csv",
        initial_wm,
        records_processed=5,
        metadata={"sentinel": "untouched"},
    )
    baseline_lineage = provider.get_sdtm_lineage("STUDY-FAIL", "csv")

    # 90.0% < min_standards_score=95.0 at batch_size=1 (even though first 6 records are 100%!)
    csv_path = tmp_path / "should_not_exist.csv"
    with pytest.raises(StandardsValidationError) as exc_info:
        export_to_csv(
            sdk,
            "STUDY-FAIL",
            csv_path,
            min_standards_score=95.0,
            batch_size=1,
            incremental=True,
            ledger_path=str(ledger_path),
            stream_name="csv",
        )
    assert isinstance(exc_info.value, ExportError)
    assert exc_info.value.score == pytest.approx(90.0)
    assert not csv_path.exists()
    assert provider.get_last_timestamp("STUDY-FAIL", "csv") == initial_wm
    assert provider.get_sdtm_lineage("STUDY-FAIL", "csv") == baseline_lineage

    sqlite_path = tmp_path / "should_not_exist.sqlite"
    with pytest.raises(StandardsValidationError):
        export_to_sql(
            sdk,
            "STUDY-FAIL",
            "ae_table",
            f"sqlite:///{sqlite_path}",
            min_standards_score=95.0,
            batch_size=1,
        )
    assert not sqlite_path.exists()

    sqlite_by_form_path = tmp_path / "by_form_should_not_exist.sqlite"
    with pytest.raises(StandardsValidationError):
        export_to_sql_by_form(
            sdk,
            "STUDY-FAIL",
            f"sqlite:///{sqlite_by_form_path}",
            min_standards_score=95.0,
            batch_size=1,
        )
    assert not sqlite_by_form_path.exists()

    duckdb_path = tmp_path / "should_not_exist.duckdb"
    with pytest.raises(StandardsValidationError):
        export_to_duckdb(
            sdk,
            "STUDY-FAIL",
            duckdb_path,
            "ae_table",
            min_standards_score=95.0,
            batch_size=1,
        )
    assert not duckdb_path.exists()

    duckdb_by_form_path = tmp_path / "by_form_should_not_exist.duckdb"
    with pytest.raises(StandardsValidationError):
        export_to_duckdb_by_form(
            sdk,
            "STUDY-FAIL",
            duckdb_by_form_path,
            min_standards_score=95.0,
            batch_size=1,
        )
    assert not duckdb_by_form_path.exists()

    parquet_path = tmp_path / "should_not_exist.parquet"
    with pytest.raises(StandardsValidationError):
        export_to_parquet(
            sdk,
            "STUDY-FAIL",
            parquet_path,
            min_standards_score=95.0,
            batch_size=1,
        )
    assert not parquet_path.exists()

    dsj_path = tmp_path / "should_not_exist.dataset.json"
    with pytest.raises(StandardsValidationError):
        export_to_dataset_json(
            sdk,
            "STUDY-FAIL",
            dsj_path,
            min_standards_score=95.0,
            batch_size=1,
        )
    assert not dsj_path.exists()

    odm_path = tmp_path / "should_not_exist.odm.xml"
    with pytest.raises(StandardsValidationError):
        export_to_odm(
            sdk,
            "STUDY-FAIL",
            odm_path,
            min_standards_score=95.0,
            batch_size=1,
        )
    assert not odm_path.exists()

    # Verify custom AsyncExportSink factory is never even instantiated/entered when gate fails
    sink_calls: list[str] = []

    class _SpyAsyncSink(AsyncExportSink):
        async def __aenter__(self) -> _SpyAsyncSink:
            sink_calls.append("enter")
            return self

        async def write_batch(self, batch: Any, *, batch_id: str) -> int:
            sink_calls.append(f"write:{batch_id}:{len(batch)}")
            return len(batch)

        async def reconcile_deleted(self, batch: Any, *, batch_id: str) -> int:
            sink_calls.append(f"reconcile:{batch_id}:{len(batch)}")
            return len(batch)

        async def flush(self) -> None:
            sink_calls.append("flush")

        async def close(self) -> None:
            sink_calls.append("close")

    def _sink_factory() -> AsyncExportSink:
        sink_calls.append("instantiate")
        return _SpyAsyncSink(SinkConfig(study_key="STUDY-FAIL", min_standards_score=95.0))

    async_cfg = SinkConfig(study_key="STUDY-FAIL", min_standards_score=95.0, batch_size=1)
    with pytest.raises(StandardsValidationError):
        await async_run_streaming_export(
            sdk,
            "STUDY-FAIL",
            _sink_factory,
            async_cfg,
            records_source=lambda _wm, _excl: iter(records),
        )
    assert sink_calls == []


def test_ac3_empty_full_exports_fail_with_zero_files_while_incremental_zero_delta_succeeds(
    tmp_path: Path,
) -> None:
    """AC 3 & Constraint: Empty full exports with min_standards_score > 0.0 fail; incremental 0-record deltas succeed."""
    forms, variables, all_records = _build_ten_record_ae_study_90_percent()
    empty_sdk = _make_mock_study_sdk([], forms=forms, variables=variables)

    # Full exports with 0 records fail with score=0.0 and write no empty CSV (even as_sdtm=True), SQL, or Dataset-JSON
    sdtm_csv = tmp_path / "empty_sdtm.csv"
    with pytest.raises(StandardsValidationError) as csv_exc:
        export_to_csv(
            empty_sdk,
            "STUDY-EMPTY",
            sdtm_csv,
            as_sdtm=True,
            sdtm_domain="AE",
            min_standards_score=80.0,
        )
    assert csv_exc.value.score == 0.0
    assert not sdtm_csv.exists()

    empty_sql = tmp_path / "empty.sqlite"
    with pytest.raises(StandardsValidationError) as sql_exc:
        export_to_sql(
            empty_sdk,
            "STUDY-EMPTY",
            "ae_empty",
            f"sqlite:///{empty_sql}",
            min_standards_score=80.0,
        )
    assert sql_exc.value.score == 0.0
    assert not empty_sql.exists()

    empty_dsj = tmp_path / "empty.dataset.json"
    with pytest.raises(StandardsValidationError) as dsj_exc:
        export_to_dataset_json(
            empty_sdk,
            "STUDY-EMPTY",
            empty_dsj,
            min_standards_score=80.0,
        )
    assert dsj_exc.value.score == 0.0
    assert not empty_dsj.exists()

    empty_by_form = tmp_path / "empty_by_form.sqlite"
    with pytest.raises(StandardsValidationError) as bf_exc:
        export_to_sql_by_form(
            empty_sdk,
            "STUDY-EMPTY",
            f"sqlite:///{empty_by_form}",
            min_standards_score=80.0,
        )
    assert bf_exc.value.score == 0.0
    assert not empty_by_form.exists()

    empty_hive = tmp_path / "empty_hive"
    with pytest.raises(StandardsValidationError) as hive_exc:
        export_to_hive_parquet(
            empty_sdk,
            "STUDY-EMPTY",
            empty_hive,
            min_standards_score=80.0,
        )
    assert hive_exc.value.score == 0.0
    assert not empty_hive.exists()

    # Incremental export: initial full load writes 10 valid records & commits checkpoint;
    # subsequent delta sync with 0 new records MUST succeed because a prior checkpoint exists!
    ledger_path = tmp_path / "incremental_ledger.json"
    inc_csv = tmp_path / "incremental_ae.csv"
    seeded_sdk = _make_mock_study_sdk(all_records, forms=forms, variables=variables)
    export_to_csv(
        seeded_sdk,
        "STUDY-INC",
        inc_csv,
        min_standards_score=80.0,
        incremental=True,
        ledger_path=str(ledger_path),
    )
    assert len(pd.read_csv(inc_csv)) == 10

    # Advance watermark past all records so delta sync sees 0 records
    provider = get_state_provider(ledger_path=str(ledger_path))
    provider.set_last_timestamp(
        "STUDY-INC",
        "csv",
        datetime(2026, 2, 1, 0, 0, tzinfo=UTC),
        records_processed=10,
    )

    export_to_csv(
        seeded_sdk,
        "STUDY-INC",
        inc_csv,
        min_standards_score=80.0,
        incremental=True,
        ledger_path=str(ledger_path),
    )
    assert len(pd.read_csv(inc_csv)) == 10


def test_ac4_dm_invalid_sex_blocks_export_and_cli_unless_allow_standards_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC 4 & Req 10: DM record with invalid CDISC SDTM v1.7 sex (score=83.3%, is_ready=False) fails unless allow_standards_errors=True."""
    dm_form = Form(
        form_id=201,
        form_key="DM",
        form_name="Demographics",
        form_type="Enrollment",
        date_created="2026-01-01T00:00:00Z",
        date_modified="2026-01-01T00:00:00Z",
    )
    dm_vars = [
        Variable(
            variable_id=11,
            variable_name="sex",
            label="Sex",
            variable_type="text",
            form_id=201,
            form_key="DM",
        ),
        Variable(
            variable_id=12,
            variable_name="birthDate",
            label="Birth Date",
            variable_type="text",
            form_id=201,
            form_key="DM",
        ),
        Variable(
            variable_id=13,
            variable_name="age",
            label="Age",
            variable_type="int",
            form_id=201,
            form_key="DM",
        ),
        Variable(
            variable_id=14,
            variable_name="race",
            label="Race",
            variable_type="text",
            form_id=201,
            form_key="DM",
        ),
        Variable(
            variable_id=15,
            variable_name="ethnicity",
            label="Ethnicity",
            variable_type="text",
            form_id=201,
            form_key="DM",
        ),
    ]
    dm_record = Record(
        record_id=1,
        form_id=201,
        form_key="DM",
        subject_id=1,
        subject_key="SUBJ-001",
        date_modified="2026-01-10T00:00:00Z",
        record_data={
            "subjectKey": "SUBJ-001",
            "sex": "INVALID_SEX",  # Violates CDISC SDTM v1.7 controlled terminology -> ERROR (5/6 = 83.3%)
            "birthDate": "1985-04-12",
            "age": 40,
            "race": "ASIAN",
            "ethnicity": "NOT HISPANIC OR LATINO",
        },
    )
    sdk = _make_mock_study_sdk([dm_record], forms=[dm_form], variables=dm_vars)

    report = evaluate_standards_readiness([dm_record], study_key="STUDY-DM")
    assert report.score == pytest.approx(83.3333, rel=1e-3)
    assert report.is_ready is False
    assert any(v.severity == "ERROR" and v.field == "sex" for v in report.violations)

    blocked_csv = tmp_path / "dm_blocked.csv"
    with pytest.raises(StandardsValidationError) as exc_info:
        export_to_csv(sdk, "STUDY-DM", blocked_csv, min_standards_score=80.0)
    assert exc_info.value.score == pytest.approx(report.score)
    assert not blocked_csv.exists()

    allowed_csv = tmp_path / "dm_allowed.csv"
    export_to_csv(
        sdk,
        "STUDY-DM",
        allowed_csv,
        min_standards_score=80.0,
        allow_standards_errors=True,
    )
    assert len(pd.read_csv(allowed_csv)) == 1

    # CLI parity: `imednet workflows validate-standards --min-score 80`
    monkeypatch.setenv("IMEDNET_API_KEY", "test-api-key")
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "test-security-key")
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", MagicMock(return_value=sdk))

    with pytest.raises(SystemExit) as blocked_cli:
        root_cli.app(
            [
                "workflows",
                "validate-standards",
                "STUDY-DM",
                "--min-score",
                "80",
                "--format",
                "json",
            ]
        )
    assert blocked_cli.value.code == 1

    root_cli.app(
        [
            "workflows",
            "validate-standards",
            "STUDY-DM",
            "--min-score",
            "80",
            "--allow-standards-errors",
            "--format",
            "json",
        ]
    )


def test_ac5_multiform_study_with_unmapped_ecg_scores_100_with_warning_and_respects_policies(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """AC 5 & Req 3-4: Multi-form Study with valid AE + unmapped ECG scores 100.0% with warning by default."""
    ae_form = Form(
        form_id=101,
        form_key="AE",
        form_name="Adverse Events",
        form_type="Standard",
    )
    ecg_form = Form(
        form_id=999,
        form_key="ECG",
        form_name="12-Lead Electrocardiogram",
        form_type="Standard",
    )
    variables = [
        Variable(
            variable_id=1,
            variable_name="aeTerm",
            label="AE Term",
            variable_type="text",
            form_id=101,
            form_key="AE",
        ),
        Variable(
            variable_id=2,
            variable_name="aeSeverity",
            label="AE Severity",
            variable_type="text",
            form_id=101,
            form_key="AE",
        ),
        Variable(
            variable_id=3,
            variable_name="aeDecod",
            label="AE Decod",
            variable_type="text",
            form_id=101,
            form_key="AE",
        ),
        Variable(
            variable_id=4,
            variable_name="aeRelationship",
            label="AE Rel",
            variable_type="text",
            form_id=101,
            form_key="AE",
        ),
        Variable(
            variable_id=5,
            variable_name="ecgHeartRate",
            label="ECG Heart Rate",
            variable_type="int",
            form_id=999,
            form_key="ECG",
        ),
    ]
    records = [
        Record(
            record_id=1,
            form_id=101,
            form_key="AE",
            subject_id=1,
            subject_key="SUBJ-001",
            record_data={
                "subjectKey": "SUBJ-001",
                "aeTerm": "Nausea",
                "aeSeverity": "MILD",
                "aeDecod": "Nausea",
                "aeRelationship": "POSSIBLE",
            },
        ),
        Record(
            record_id=2,
            form_id=999,
            form_key="ECG",
            subject_id=1,
            subject_key="SUBJ-001",
            record_data={
                "subjectKey": "SUBJ-001",
                "ecgHeartRate": 70,
            },
        ),
    ]
    sdk = _make_mock_study_sdk(records, forms=[ae_form, ecg_form], variables=variables)

    default_report = evaluate_standards_readiness(records, study_key="STUDY-MULTI")
    assert default_report.score == pytest.approx(100.0)
    assert default_report.is_ready is True
    assert default_report.domain_scores == {"AE": pytest.approx(100.0)}
    assert any("ECG" in w for w in default_report.warnings)

    ignore_report = evaluate_standards_readiness(
        records,
        study_key="STUDY-MULTI",
        unconfigured_domain_policy="ignore",
    )
    assert ignore_report.score == pytest.approx(100.0)
    assert not any("ECG" in w for w in ignore_report.warnings)

    error_report = evaluate_standards_readiness(
        records,
        study_key="STUDY-MULTI",
        unconfigured_domain_policy="error",
    )
    assert error_report.score == 0.0
    assert error_report.is_ready is False

    # Multi-form export succeeds by default (warn) and logs auxiliary warning
    by_form_out = tmp_path / "multiform_warn.sqlite"
    with caplog.at_level(logging.WARNING):
        export_to_sql_by_form(
            sdk,
            "STUDY-MULTI",
            f"sqlite:///{by_form_out}",
            min_standards_score=95.0,
            batch_size=1,
        )
    with sqlite3.connect(by_form_out) as conn:
        assert conn.execute('SELECT COUNT(*) FROM "AE"').fetchone()[0] == 1
        assert conn.execute('SELECT COUNT(*) FROM "ECG"').fetchone()[0] == 1
    assert any("ECG" in rec.message for rec in caplog.records)

    # Multi-form export with unconfigured_domain_policy="error" fails atomically with zero files
    by_form_err = tmp_path / "multiform_error.sqlite"
    excel_err = tmp_path / "multiform_error.xlsx"
    with pytest.raises(StandardsValidationError) as err_exc:
        export_to_sql_by_form(
            sdk,
            "STUDY-MULTI",
            f"sqlite:///{by_form_err}",
            min_standards_score=95.0,
            unconfigured_domain_policy="error",
            batch_size=1,
        )
    assert err_exc.value.score == 0.0
    assert not by_form_err.exists()

    with pytest.raises(StandardsValidationError):
        export_to_excel(
            sdk,
            "STUDY-MULTI",
            excel_err,
            min_standards_score=95.0,
            unconfigured_domain_policy="error",
            batch_size=1,
        )
    assert not excel_err.exists()


def test_phi_masking_in_warnings_and_standards_validation_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Constraint: Mask PHI in readiness warnings and StandardsValidationError details via SensitivityRegistry."""
    study_cfg = StudyConfiguration(
        study_key="STUDY-PHI",
        phi_fields=["patientFullName"],
    )
    cfg = SinkConfig(
        study_key="STUDY-PHI",
        standards_profile="drug",
        min_standards_score=90.0,
        mask_phi=True,
        extra={"study_config": study_cfg},
    )
    phi_record = {
        "record_id": 1,
        "form_key": "DM",
        "subjectKey": "SUBJ-001",
        "patientFullName": "Alice SecretPatient",
        "sex": "Alice SecretPatient 123-45-6789 alice@example.com",
    }

    with caplog.at_level(logging.WARNING), pytest.raises(StandardsValidationError) as exc_info:
        run_streaming_export(
            MagicMock(),
            "STUDY-PHI",
            MagicMock(spec=ExportSink),
            cfg,
            records_source=lambda _wm, _excl: iter([phi_record]),
        )

    err_text = str(exc_info.value)
    assert "Alice SecretPatient" not in err_text
    assert "123-45-6789" not in err_text
    assert "alice@example.com" not in err_text
    for violation in exc_info.value.violations:
        assert "Alice SecretPatient" not in violation.message
        assert "123-45-6789" not in violation.message
        assert "alice@example.com" not in violation.message
    for log_rec in caplog.records:
        assert "Alice SecretPatient" not in log_rec.message
        assert "123-45-6789" not in log_rec.message
        assert "alice@example.com" not in log_rec.message


def test_voided_records_spool_before_reconcile_deleted_and_duckdb_by_form(
    tmp_path: Path,
) -> None:
    """Req 7 & 9: Spooled active and voided batches replay into write_batch and reconcile_deleted only after gate passes."""
    forms, variables, base_records = _build_ten_record_ae_study_90_percent()
    voided_rec = Record(
        record_id=99,
        form_id=101,
        form_key="AE",
        subject_id=99,
        subject_key="SUBJ-099",
        deleted=True,
        date_modified="2026-01-10T01:00:00Z",
        record_data={"subjectKey": "SUBJ-099"},
    )
    sdk = _make_mock_study_sdk([*base_records, voided_rec], forms=forms, variables=variables)

    events: list[str] = []

    class _TrackingSink(ExportSink):
        reconciles_deleted_on_full_sync = True

        def write_batch(self, batch: Any, *, batch_id: str) -> int:
            events.append(f"write:{len(batch)}")
            return len(batch)

        def reconcile_deleted(self, batch: Any, *, batch_id: str) -> int:
            events.append(f"reconcile:{len(batch)}")
            return len(batch)

        def flush(self) -> None:
            events.append("flush")

        def close(self) -> None:
            events.append("close")

    fail_cfg = SinkConfig(study_key="STUDY-VOID", min_standards_score=95.0, batch_size=4)
    with pytest.raises(StandardsValidationError):
        run_streaming_export(sdk, "STUDY-VOID", lambda: _TrackingSink(fail_cfg), fail_cfg)
    assert events == []

    pass_cfg = SinkConfig(study_key="STUDY-VOID", min_standards_score=80.0, batch_size=4)
    written = run_streaming_export(sdk, "STUDY-VOID", lambda: _TrackingSink(pass_cfg), pass_cfg)
    assert written == 10
    assert events == ["write:4", "write:4", "write:2", "reconcile:1", "flush", "close"]

    # Also verify DuckDB by-form lazy connection passes and writes 10 rows when gate succeeds
    duck_path = tmp_path / "valid_by_form.duckdb"
    export_to_duckdb_by_form(
        sdk,
        "STUDY-VOID",
        duck_path,
        min_standards_score=80.0,
        batch_size=3,
    )
    with duckdb.connect(str(duck_path)) as conn:
        cnt = conn.execute('SELECT COUNT(*) FROM "AE"').fetchone()[0]
    assert cnt == 10
