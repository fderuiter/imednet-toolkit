"""Unit tests for duckdb ingestion workflow."""

from __future__ import annotations

import sys
from builtins import __import__ as builtin_import
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from imednet.models.record_revisions import RecordRevision
from imednet.models.records import RecordStatus
from imednet_workflows.data_extraction import AsyncDataExtractionWorkflow, DataExtractionWorkflow
from imednet_workflows.duckdb_centralizer import (
    AsyncDuckDBIngestionWorkflow,
    DuckDBIngestionWorkflow,
)


def test_ingest_revisions_append_mode() -> None:
    """Test that ingest revisions append mode."""
    pytest.importorskip("duckdb")

    workflow = DuckDBIngestionWorkflow(MagicMock(), ":memory:")
    first = [
        RecordRevision(
            record_revision_id=1,
            record_id=1,
            form_key="DEMO",
            record_revision=1,
            user="alice",
            reason_for_change="Initial",
            date_created="2024-01-01T10:00:00Z",
        )
    ]
    second = [
        RecordRevision(
            record_revision_id=2,
            record_id=2,
            form_key="DEMO",
            record_revision=1,
            user="bob",
            reason_for_change="Initial",
            date_created="2024-01-02T10:00:00Z",
        )
    ]

    with patch.object(DataExtractionWorkflow, "extract_audit_trail", side_effect=[first, second]):
        workflow.ingest_revisions("STUDY", mode="append")
        workflow.ingest_revisions("STUDY", mode="append")

    count = workflow._connection.execute("SELECT COUNT(*) FROM bronze_revisions").fetchone()[0]
    assert count == 2


def test_ingest_revisions_replace_mode() -> None:
    """Test that ingest revisions replace mode."""
    pytest.importorskip("duckdb")

    workflow = DuckDBIngestionWorkflow(MagicMock(), ":memory:")
    old_row = [
        RecordRevision(
            record_revision_id=1,
            record_id=1,
            form_key="DEMO",
            record_revision=1,
            user="alice",
            date_created="2024-01-01T10:00:00Z",
        )
    ]
    new_row = [
        RecordRevision(
            record_revision_id=9,
            record_id=9,
            form_key="VITALS",
            record_revision=1,
            user="bob",
            date_created="2024-01-02T10:00:00Z",
        )
    ]

    with patch.object(
        DataExtractionWorkflow,
        "extract_audit_trail",
        side_effect=[old_row, new_row],
    ):
        workflow.ingest_revisions("STUDY", mode="append")
        workflow.ingest_revisions("STUDY", mode="replace")

    rows = workflow._connection.execute(
        "SELECT record_id, form_key FROM bronze_revisions ORDER BY record_id"
    ).fetchall()
    assert rows == [(9, "VITALS")]


def test_build_silver_view_deduplication() -> None:
    """Test that build_silver_view deduplicates by record_id keeping highest record_revision."""
    pytest.importorskip("duckdb")

    workflow = DuckDBIngestionWorkflow(MagicMock(), ":memory:")
    revisions = [
        RecordRevision(
            record_revision_id=701,
            record_id=7,
            form_key="VITALS",
            record_revision=1,
            user="alice",
            reason_for_change="Initial",
            date_created="2024-01-01T10:00:00Z",
        ),
        RecordRevision(
            record_revision_id=702,
            record_id=7,
            form_key="VITALS",
            record_revision=2,
            user="bob",
            reason_for_change="Updated height",
            date_created="2024-01-02T10:00:00Z",
        ),
    ]

    with patch.object(DataExtractionWorkflow, "extract_audit_trail", return_value=revisions):
        workflow.ingest_revisions("STUDY", mode="append")

    workflow.build_silver_view("STUDY")
    silver_rows = workflow._connection.execute(
        'SELECT record_id, form_key, record_revision, "user", reason_for_change, date_created '
        "FROM silver_current_state"
    ).fetchall()

    assert silver_rows == [
        (7, "VITALS", 2, "bob", "Updated height", datetime(2024, 1, 2, 10, 0, 0))
    ]


def test_ingest_revisions_returns_row_count() -> None:
    """Test that ingest revisions returns row count."""
    pytest.importorskip("duckdb")

    workflow = DuckDBIngestionWorkflow(MagicMock(), ":memory:")
    revisions = [
        RecordRevision(
            record_revision_id=1,
            record_id=1,
            form_key="F1",
            record_revision=1,
            user="alice",
            date_created="2024-01-01T10:00:00Z",
        ),
        RecordRevision(
            record_revision_id=2,
            record_id=2,
            form_key="F1",
            record_revision=1,
            user="bob",
            date_created="2024-01-01T11:00:00Z",
        ),
        RecordRevision(
            record_revision_id=3,
            record_id=3,
            form_key="F1",
            record_revision=1,
            user="carol",
            date_created="2024-01-01T12:00:00Z",
        ),
    ]

    with patch.object(DataExtractionWorkflow, "extract_audit_trail", return_value=revisions):
        assert workflow.ingest_revisions("STUDY", mode="append") == 3


def test_duckdb_workflow_import_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that duckdb workflow import error."""

    def fake_import(
        name: str,
        globals_arg: Any = None,
        locals_arg: Any = None,
        fromlist: tuple[str, ...] = (),
        level: int = 0,
    ) -> Any:
        """Helper function to fake import."""
        if name == "duckdb":
            raise ImportError("No module named duckdb")
        return builtin_import(name, globals_arg, locals_arg, fromlist, level)

    monkeypatch.delitem(sys.modules, "duckdb", raising=False)
    monkeypatch.setattr("builtins.__import__", fake_import)

    with pytest.raises(ImportError, match=r"pip install"):
        DuckDBIngestionWorkflow(MagicMock(), ":memory:")


def test_ingest_revisions_bulk_staging_calls_and_empty_batch() -> None:
    """Test bulk ingestion registers/unregisters once per non-empty batch and skips empty."""
    pytest.importorskip("duckdb")

    workflow = DuckDBIngestionWorkflow(MagicMock(), ":memory:")
    real_conn = workflow._connection
    spy_conn = MagicMock(wraps=real_conn)
    workflow._connection = spy_conn

    revisions = [
        RecordRevision(
            record_revision_id=1,
            record_id=1,
            form_key="F1",
            record_revision=1,
            user="alice",
            date_created="2024-01-01T10:00:00Z",
        ),
        RecordRevision(
            record_revision_id=2,
            record_id=2,
            form_key="F1",
            record_revision=1,
            user="bob",
            date_created="2024-01-01T11:00:00Z",
        ),
    ]

    with patch.object(
        DataExtractionWorkflow,
        "extract_audit_trail",
        side_effect=[[], revisions],
    ):
        assert workflow.ingest_revisions("STUDY", mode="replace") == 0
        spy_conn.register.assert_not_called()
        spy_conn.unregister.assert_not_called()

        assert workflow.ingest_revisions("STUDY", mode="append") == 2
        spy_conn.register.assert_called_once()
        spy_conn.unregister.assert_called_once()
        spy_conn.executemany.assert_not_called()


def test_ingest_revisions_bigint_aware_timestamps_and_pandas_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test 64-bit BIGINTs, aware datetimes, RecordStatus enums, and pandas fallback."""
    pytest.importorskip("duckdb")
    import pandas as pd

    def fake_import(
        name: str,
        globals_arg: Any = None,
        locals_arg: Any = None,
        fromlist: tuple[str, ...] = (),
        level: int = 0,
    ) -> Any:
        if name == "pyarrow" or name.startswith("pyarrow."):
            raise ImportError("No module named pyarrow")
        return builtin_import(name, globals_arg, locals_arg, fromlist, level)

    monkeypatch.delitem(sys.modules, "pyarrow", raising=False)
    monkeypatch.setattr("builtins.__import__", fake_import)

    workflow = DuckDBIngestionWorkflow(MagicMock(), ":memory:")
    big_id = (1 << 54) + 99
    revisions = [
        SimpleNamespace(
            study_key="STUDY",
            record_revision_id=big_id,
            record_id=big_id + 1,
            record_oid="OID-BIG",
            form_key="VITALS",
            subject_key="SUBJ-9",
            site_id=big_id + 2,
            interval_id=big_id + 3,
            record_status=RecordStatus.LOCKED,
            record_revision=3,
            data_revision=2,
            user="alice",
            role="CRC",
            reason_for_change="Bulk insert check",
            deleted=False,
            date_created=datetime(2024, 3, 15, 15, 30, 0, tzinfo=timezone(timedelta(hours=3))),
            last_updated="   ",
        )
    ]

    rows = list(workflow._to_rows("STUDY", revisions))
    staging_df = workflow._build_staging_relation(rows)
    assert isinstance(staging_df, pd.DataFrame)

    with patch.object(DataExtractionWorkflow, "extract_audit_trail", return_value=revisions):
        assert workflow.ingest_revisions("STUDY", mode="replace") == 1

    result = workflow._connection.execute(
        "SELECT record_revision_id, record_id, site_id, interval_id, "
        "record_status, date_created, last_updated FROM bronze_revisions"
    ).fetchone()
    assert result == (
        big_id,
        big_id + 1,
        big_id + 2,
        big_id + 3,
        "Locked",
        datetime(2024, 3, 15, 12, 30, 0),
        None,
    )


def test_ingest_revisions_cst_timestamps_and_inclusive_boundary_deduplication() -> None:
    """Test RecordRevision -06:00 timestamps and deduplication across inclusive extract_audit_trail bounds."""
    pytest.importorskip("duckdb")

    sdk = MagicMock()
    boundary_rev = RecordRevision(
        studyKey="STUDY",
        recordRevisionId=901,
        recordId=42,
        recordOid="REC-42",
        formKey="VITALS",
        recordRevision=1,
        dataRevision=1,
        user="crc_user",
        reasonForChange="Initial entry in CST",
        deleted=False,
        dateCreated="2026-01-31T18:00:00-06:00",
        lastUpdated="2026-01-31T18:05:00-06:00",
    )
    feb_rev = RecordRevision(
        studyKey="STUDY",
        recordRevisionId=902,
        recordId=42,
        recordOid="REC-42",
        formKey="VITALS",
        recordRevision=2,
        dataRevision=1,
        user="pi_user",
        reasonForChange="Investigator sign-off",
        deleted=False,
        dateCreated="2026-02-01T09:30:00-06:00",
        lastUpdated="2026-02-01T09:30:00-06:00",
    )
    sdk.get_record_revisions.side_effect = [
        [boundary_rev],
        [boundary_rev, feb_rev],
    ]

    with DuckDBIngestionWorkflow(sdk, ":memory:") as workflow:
        assert (
            workflow.ingest_revisions(
                "STUDY",
                start_date="2026-01-01",
                end_date="2026-02-01",
                mode="append",
            )
            == 1
        )
        assert (
            workflow.ingest_revisions(
                "STUDY",
                start_date="2026-02-01",
                end_date="2026-02-28",
                mode="append",
            )
            == 1
        )

        bronze_rows = workflow._connection.execute(
            "SELECT record_revision_id, date_created, last_updated "
            "FROM bronze_revisions ORDER BY record_revision_id"
        ).fetchall()
        assert bronze_rows == [
            (901, datetime(2026, 2, 1, 0, 0, 0), datetime(2026, 2, 1, 0, 5, 0)),
            (902, datetime(2026, 2, 1, 15, 30, 0), datetime(2026, 2, 1, 15, 30, 0)),
        ]


def test_silver_view_deleted_oid_multi_study_and_close_on_exception(tmp_path) -> None:
    """Test voided record exclusion, record_oid fallback, multi-Study views, and context manager exception exit."""
    duckdb = pytest.importorskip("duckdb")
    db_path = str(tmp_path / "workflow_test.duckdb")

    revisions_s1 = [
        RecordRevision(
            study_key="S1",
            record_revision_id=10,
            record_id=1,
            record_oid="OID-1",
            form_key="F1",
            record_revision=1,
            deleted=False,
            date_created="2026-01-01T00:00:00Z",
        ),
        RecordRevision(
            study_key="S1",
            record_revision_id=11,
            record_id=1,
            record_oid="OID-1",
            form_key="F1",
            record_revision=2,
            deleted=True,
            date_created="2026-01-02T00:00:00Z",
        ),
        RecordRevision(
            study_key="S1",
            record_revision_id=12,
            record_id=None,
            record_oid="OID-NULL-ID",
            form_key="F2",
            record_revision=1,
            deleted=False,
            date_created="2026-01-03T00:00:00Z",
        ),
        RecordRevision(
            study_key="S1",
            record_revision_id=13,
            record_id=None,
            record_oid="OID-NULL-ID",
            form_key="F2",
            record_revision=2,
            deleted=False,
            date_created="2026-01-04T00:00:00Z",
        ),
    ]
    revisions_s2 = [
        RecordRevision(
            study_key="S2",
            record_revision_id=20,
            record_id=1,
            record_oid="OID-1",
            form_key="F1",
            record_revision=1,
            deleted=False,
            date_created="2026-01-05T00:00:00Z",
        )
    ]

    with (
        patch.object(
            DataExtractionWorkflow,
            "extract_audit_trail",
            side_effect=[revisions_s1, revisions_s2],
        ),
        pytest.raises(RuntimeError, match="caller failure"),
    ):
        with DuckDBIngestionWorkflow(MagicMock(), db_path) as workflow:
            workflow.ingest_revisions("S1", mode="replace")
            workflow.ingest_revisions("S2", mode="append")
            workflow.build_silver_view("S1")
            workflow.build_silver_view("S2")
            raise RuntimeError("caller failure")

    # Connection must be closed despite exception inside with-block
    conn = duckdb.connect(db_path, read_only=True)
    try:
        rows = conn.execute(
            "SELECT study_key, record_revision_id, record_oid "
            "FROM silver_current_state ORDER BY study_key, record_revision_id"
        ).fetchall()
        assert rows == [
            ("S1", 13, "OID-NULL-ID"),
            ("S2", 20, "OID-1"),
        ]
    finally:
        conn.close()


def test_duckdb_replace_study_isolation_phi_masking_and_history_transition_diffs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify Study-scoped replace, close() idempotency, default PHI masking, and silver_records_history LAG() diffs."""
    pytest.importorskip("duckdb")
    from imednet.models.study_config import StudyConfiguration

    study_cfg = StudyConfiguration(studyKey="STUDY_PHI", phiFields=["role"])
    monkeypatch.setattr(
        "imednet.integrations.enrichment.resolve_study_configuration",
        lambda sk: study_cfg if sk == "STUDY_PHI" else None,
    )

    if True:
        study_other = [
            RecordRevision(
                studyKey="STUDY_KEEP",
                recordRevisionId=100,
                recordId=1,
                recordOid="REC-KEEP",
                formKey="DM",
                subjectKey="SUBJ-KEEP",
                recordRevision=1,
                dataRevision=1,
                recordStatus="Record Complete",
                user="unconfigured_actor",
                role="CRC",
                reasonForChange="Unconfigured normal note",
                deleted=False,
                dateCreated="2026-01-01T08:00:00Z",
            )
        ]

        study_phi_revs = [
            RecordRevision(
                studyKey="STUDY_PHI",
                recordRevisionId=201,
                recordId=55,
                recordOid="REC-55",
                formKey="VS",
                subjectKey="SUBJ-55",
                recordRevision=1,
                dataRevision=1,
                recordStatus="Record Incomplete",
                user="crc_actor",
                role="Secret Coordinator Role",
                reasonForChange='Initial capture patientName="Jane Hidden"',
                deleted=False,
                dateCreated="2026-01-10T09:00:00Z",
            ),
            RecordRevision(
                studyKey="STUDY_PHI",
                recordRevisionId=202,
                recordId=55,
                recordOid="REC-55",
                formKey="VS",
                subjectKey="SUBJ-55",
                recordRevision=2,
                dataRevision=2,
                recordStatus="Record Complete",
                user="crc_actor",
                role="Secret Coordinator Role",
                reasonForChange="Updated systolic BP",
                deleted=False,
                dateCreated="2026-01-11T09:00:00Z",
            ),
            RecordRevision(
                studyKey="STUDY_PHI",
                recordRevisionId=203,
                recordId=55,
                recordOid="REC-55",
                formKey="VS",
                subjectKey="SUBJ-55",
                recordRevision=3,
                dataRevision=2,
                recordStatus="Verified",
                user="pi_actor",
                role="Secret PI Role",
                reasonForChange="21 CFR Part 11 sign-off",
                deleted=False,
                dateCreated="2026-01-12T09:00:00Z",
            ),
            RecordRevision(
                studyKey="STUDY_PHI",
                recordRevisionId=204,
                recordId=55,
                recordOid="REC-55",
                formKey="VS",
                subjectKey="SUBJ-55",
                recordRevision=4,
                dataRevision=2,
                recordStatus="Verified",
                user="dm_actor",
                role="Secret DM Role",
                reasonForChange="Administrative comment review",
                deleted=False,
                dateCreated="2026-01-13T09:00:00Z",
            ),
            RecordRevision(
                studyKey="STUDY_PHI",
                recordRevisionId=205,
                recordId=55,
                recordOid="REC-55",
                formKey="VS",
                subjectKey="SUBJ-55",
                recordRevision=5,
                dataRevision=2,
                recordStatus="Verified",
                user="dm_actor",
                role="Secret DM Role",
                reasonForChange="Duplicate visit voided",
                deleted=True,
                dateCreated="2026-01-14T09:00:00Z",
            ),
        ]

        workflow = DuckDBIngestionWorkflow(MagicMock(), ":memory:")
        try:
            with patch.object(
                DataExtractionWorkflow,
                "extract_audit_trail",
                side_effect=[study_other, study_phi_revs],
            ):
                assert workflow.ingest_revisions("STUDY_KEEP", mode="append") == 1
                assert workflow.ingest_revisions("STUDY_PHI", mode="replace") == 5

            # 1. STUDY_KEEP is preserved when STUDY_PHI runs with mode="replace"
            keep_row = workflow._connection.execute(
                'SELECT study_key, "user", role, reason_for_change '
                "FROM bronze_revisions WHERE study_key = 'STUDY_KEEP'"
            ).fetchone()
            assert keep_row == (
                "STUDY_KEEP",
                "unconfigured_actor",
                "CRC",
                "Unconfigured normal note",
            )

            # 2. Default mask_phi=True masks Study-configured `role` and inline PHI in `reason_for_change`
            #    while keeping unconfigured `user`, `subject_key`, and `deleted=True` tombstones intact
            phi_rows = workflow._connection.execute(
                'SELECT record_revision, subject_key, "user", role, reason_for_change, deleted '
                "FROM bronze_revisions WHERE study_key = 'STUDY_PHI' ORDER BY record_revision"
            ).fetchall()
            assert phi_rows[0][1] == "SUBJ-55"
            assert phi_rows[0][2] == "crc_actor"
            assert phi_rows[0][3] == "***MASKED***"
            assert "Jane Hidden" not in phi_rows[0][4]
            assert "***MASKED***" in phi_rows[0][4]
            assert phi_rows[4][5] is True

            # 3. silver_records_history computes accurate LAG() transition diff columns
            workflow.build_silver_view("STUDY_KEEP")
            workflow.build_silver_view("STUDY_PHI")
            diffs = workflow._connection.execute(
                "SELECT record_revision, prev_record_status, prev_data_revision, prev_deleted, "
                "data_changed, change_type, is_current "
                "FROM silver_records_history WHERE study_key = 'STUDY_PHI' ORDER BY record_revision"
            ).fetchall()
            assert diffs == [
                (1, None, None, None, True, "created", False),
                (2, "Record Incomplete", 1, False, True, "data_updated", False),
                (3, "Record Complete", 2, False, False, "status_changed", False),
                (4, "Verified", 2, False, False, "metadata_updated", False),
                (5, "Verified", 2, False, False, "deleted", True),
            ]

            # 4. Explicit mask_phi=False preserves raw Study-configured fields when requested
            with patch.object(
                DataExtractionWorkflow,
                "extract_audit_trail",
                return_value=[study_phi_revs[0]],
            ):
                workflow.ingest_revisions("STUDY_PHI", mode="replace", mask_phi=False)
            unmasked = workflow._connection.execute(
                "SELECT role, reason_for_change FROM bronze_revisions WHERE study_key = 'STUDY_PHI'"
            ).fetchone()
            assert unmasked is not None
            assert unmasked[0] == "Secret Coordinator Role"
            assert "Jane Hidden" in unmasked[1]
        finally:
            workflow.close()
            workflow.close()  # Idempotent close()

    def test_init_defaults_and_17_attribute_bronze_schema_preserved(self) -> None:
        """DuckDBIngestionWorkflow and AsyncDuckDBIngestionWorkflow keep db_path=':memory:' and 17 columns."""
        import inspect

        assert (
            inspect.signature(DuckDBIngestionWorkflow.__init__).parameters["db_path"].default
            == ":memory:"
        )
        assert (
            inspect.signature(AsyncDuckDBIngestionWorkflow.__init__).parameters["db_path"].default
            == ":memory:"
        )

        sdk = MagicMock()
        sdk.is_async = False
        with DuckDBIngestionWorkflow(sdk) as workflow:
            workflow._ensure_bronze_table()
            cols = [
                (row[1], row[2])
                for row in workflow._connection.execute(
                    "PRAGMA table_info('bronze_revisions')"
                ).fetchall()
            ]
            assert len(cols) == 17
            assert ("site_id", "BIGINT") in cols
            assert ("interval_id", "BIGINT") in cols

    def test_silver_records_history_window_baseline_and_initial_created_labels(self) -> None:
        """Unanchored revisions > 1 emit window_baseline with null data_changed and zero extra REST calls."""
        sdk = MagicMock()
        sdk.is_async = False
        bounded_revs = [
            RecordRevision(
                study_key="STUDY",
                record_revision_id=1002,
                record_id=10,
                record_revision=2,
                data_revision=1,
                record_status="Verified",
                deleted=False,
                date_created=datetime(2026, 1, 12, 9, 0, tzinfo=timezone.utc),
            ),
            RecordRevision(
                study_key="STUDY",
                record_revision_id=1003,
                record_id=10,
                record_revision=3,
                data_revision=2,
                record_status="Verified",
                deleted=False,
                date_created=datetime(2026, 1, 13, 9, 0, tzinfo=timezone.utc),
            ),
            RecordRevision(
                study_key="STUDY",
                record_revision_id=2001,
                record_id=20,
                record_revision=1,
                data_revision=1,
                record_status="Complete",
                deleted=False,
                date_created=datetime(2026, 1, 12, 10, 0, tzinfo=timezone.utc),
            ),
            RecordRevision.model_construct(
                study_key="STUDY",
                record_revision_id=3001,
                record_id=30,
                record_revision=None,
                data_revision=0,
                record_status="Incomplete",
                deleted=False,
                date_created=datetime(2026, 1, 12, 11, 0, tzinfo=timezone.utc),
            ),
        ]
        sdk.get_record_revisions.return_value = bounded_revs

        with DuckDBIngestionWorkflow(sdk) as workflow:
            inserted = workflow.ingest_revisions("STUDY", start_date="2026-01-12")
            assert inserted == 4
            workflow.build_silver_view("STUDY")
            assert sdk.get_record_revisions.call_count == 1

            rows = workflow._connection.execute(
                "SELECT record_id, record_revision, data_changed, change_type "
                "FROM silver_records_history WHERE study_key = 'STUDY' "
                "ORDER BY record_id ASC, record_revision ASC NULLS FIRST"
            ).fetchall()
            assert rows == [
                (10, 2, None, "window_baseline"),
                (10, 3, True, "data_updated"),
                (20, 1, True, "created"),
                (30, None, False, "created"),
            ]

    @pytest.mark.asyncio
    async def test_validate_chain_single_fetch_and_rollback_sync_and_async(self) -> None:
        """Sync and async ingest_revisions(validate_chain=True) fetch once and roll back tombstone violations."""
        rev_deleted = RecordRevision(
            study_key="STUDY",
            record_revision_id=502,
            record_id=50,
            record_revision=2,
            data_revision=1,
            record_status="Verified",
            deleted=True,
            date_created=datetime(2026, 1, 10, 10, 0, tzinfo=timezone.utc),
        )
        rev_resurrected = RecordRevision(
            study_key="STUDY",
            record_revision_id=505,
            record_id=50,
            record_revision=5,
            data_revision=1,
            record_status="Verified",
            deleted=False,
            date_created=datetime(2026, 1, 15, 10, 0, tzinfo=timezone.utc),
        )

        # 1. Synchronous workflow
        sync_sdk = MagicMock()
        sync_sdk.is_async = False
        sync_sdk.get_record_revisions.return_value = [rev_deleted]
        with DuckDBIngestionWorkflow(sync_sdk) as sync_wf:
            assert sync_wf.ingest_revisions("STUDY", start_date="2026-01-10") == 1
            sync_sdk.get_record_revisions.reset_mock()
            sync_sdk.get_record_revisions.return_value = [rev_resurrected]
            with pytest.raises(ValueError, match="Irreversible deletion"):
                sync_wf.ingest_revisions(
                    "STUDY",
                    start_date="2026-01-15",
                    validate_chain=True,
                )
            assert sync_sdk.get_record_revisions.call_count == 1
            persisted = sync_wf._connection.execute(
                "SELECT record_revision, deleted FROM bronze_revisions WHERE study_key = 'STUDY'"
            ).fetchall()
            assert persisted == [(2, True)]

        # 2. Asynchronous workflow
        async_sdk = MagicMock()
        async_sdk.is_async = True
        async_sdk.get_record_revisions = AsyncMock(return_value=[rev_deleted])
        async with AsyncDuckDBIngestionWorkflow(async_sdk) as async_wf:
            assert await async_wf.ingest_revisions("STUDY", start_date="2026-01-10") == 1
            async_sdk.get_record_revisions.reset_mock()
            async_sdk.get_record_revisions.return_value = [rev_resurrected]
            with pytest.raises(ValueError, match="Irreversible deletion"):
                await async_wf.ingest_revisions(
                    "STUDY",
                    start_date="2026-01-15",
                    validate_chain=True,
                )
            assert async_sdk.get_record_revisions.call_count == 1
            persisted_async = async_wf._connection.execute(
                "SELECT record_revision, deleted FROM bronze_revisions WHERE study_key = 'STUDY'"
            ).fetchall()
            assert persisted_async == [(2, True)]

    @pytest.mark.asyncio
    async def test_training_origin_phi_redacts_mixed_case_and_site_id_sync_and_async(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """Training base_url PHI config redacts recordOid, siteId, V_AGE, and aeTerm across sync/async DuckDB."""
        from imednet import AsyncImednetSDK, ImednetSDK
        from imednet.models.study_config import StudyConfiguration
        from imednet.simulation import SimulationState, create_simulation_transport
        from imednet_workflows.config_version_control import ConfigVersionStore

        monkeypatch.delenv("IMEDNET_ENCRYPTION_KEY", raising=False)
        monkeypatch.delenv("IMEDNET_SECURITY_KEY", raising=False)
        monkeypatch.delenv("IMEDNET_BASE_URL", raising=False)
        monkeypatch.setenv("IMEDNET_CONFIG_DB_PATH", str(tmp_path / "origin_cfg" / "store.sqlite3"))

        state = SimulationState()
        transport = create_simulation_transport(state)
        trn_sdk = ImednetSDK(
            api_key="trn-api-key",  # pragma: allowlist secret
            security_key="trn-sec-key",  # pragma: allowlist secret
            base_url="https://edc.trn.imednetapi.com",
            transport=transport,
            simulation_mode=True,
        )
        ConfigVersionStore(sdk=trn_sdk).commit_config(
            "STUDY",
            StudyConfiguration(
                study_key="STUDY",
                phi_fields=["V_AGE", "aeTerm", "recordOid", "siteId", "subjectKey"],
            ),
            desc="Commit training PHI rules",
            sdk=trn_sdk,
        )

        rev = RecordRevision(
            study_key="STUDY",
            record_revision_id=801,
            record_id=601,
            record_oid="REC-OID-77",
            subject_key="SUBJ-77",
            site_id=201,
            interval_id=401,
            form_key="F_AE",
            record_status="Verified",
            record_revision=1,
            data_revision=1,
            user="crc_trn",
            role="CRC",
            reason_for_change="Captured V_AGE=61 aeTerm=Rash recordOid=REC-OID-77 siteId=201",
            deleted=False,
            date_created=datetime(2026, 2, 10, 8, 0, tzinfo=timezone.utc),
        )

        with trn_sdk, DuckDBIngestionWorkflow(trn_sdk) as sync_wf:
            with patch.object(
                DataExtractionWorkflow,
                "extract_audit_trail",
                return_value=[rev],
            ):
                assert sync_wf.ingest_revisions("STUDY") == 1
            row = sync_wf._connection.execute(
                "SELECT record_id, record_oid, subject_key, site_id, interval_id, reason_for_change "
                "FROM bronze_revisions WHERE study_key = 'STUDY'"
            ).fetchone()
            assert row is not None
            assert row[0] == 601
            assert row[1] == "***MASKED***"
            assert row[2] == "SUBJ-77"
            assert row[3] is None
            assert row[4] == 401
            for secret in ("61", "Rash", "REC-OID-77", "201"):
                assert secret not in row[5]

        trn_async_sdk = AsyncImednetSDK(
            api_key="trn-api-key",  # pragma: allowlist secret
            security_key="trn-sec-key",  # pragma: allowlist secret
            base_url="https://edc.trn.imednetapi.com",
            transport=transport,
            simulation_mode=True,
        )
        async with trn_async_sdk, AsyncDuckDBIngestionWorkflow(trn_async_sdk) as async_wf:
            with patch.object(
                AsyncDataExtractionWorkflow,
                "extract_audit_trail",
                AsyncMock(return_value=[rev]),
            ):
                assert await async_wf.ingest_revisions("STUDY") == 1
            async_row = async_wf._connection.execute(
                "SELECT record_oid, subject_key, site_id, reason_for_change "
                "FROM bronze_revisions WHERE study_key = 'STUDY'"
            ).fetchone()
            assert async_row is not None
            assert async_row[0] == "***MASKED***"
            assert async_row[1] == "SUBJ-77"
            assert async_row[2] is None
            for secret in ("61", "Rash", "REC-OID-77", "201"):
                assert secret not in async_row[3]

        # Unconfigured production origin must remain isolated from training PHI rules
        prod_sdk = ImednetSDK(
            api_key="prod-api-key",  # pragma: allowlist secret
            security_key="prod-sec-key",  # pragma: allowlist secret
            base_url="https://edc.prod.imednetapi.com",
            transport=transport,
            simulation_mode=True,
        )
        with prod_sdk, DuckDBIngestionWorkflow(prod_sdk) as prod_wf:
            with patch.object(
                DataExtractionWorkflow,
                "extract_audit_trail",
                return_value=[rev],
            ):
                assert prod_wf.ingest_revisions("STUDY") == 1
            prod_row = prod_wf._connection.execute(
                "SELECT record_oid, site_id FROM bronze_revisions WHERE study_key = 'STUDY'"
            ).fetchone()
            assert prod_row == ("REC-OID-77", 201)


@pytest.mark.asyncio
async def test_async_ingest_revisions_validate_chain_rolls_back_and_builds_window_baseline() -> (
    None
):
    """AsyncDuckDBIngestionWorkflow validates merged chains after one fetch and builds window_baseline."""
    pytest.importorskip("duckdb")
    from unittest.mock import AsyncMock

    from imednet_workflows.data_extraction import AsyncDataExtractionWorkflow
    from imednet_workflows.duckdb_centralizer import AsyncDuckDBIngestionWorkflow

    initial_window = [
        RecordRevision(
            record_revision_id=501,
            study_key="STUDY",
            record_id=55,
            form_key="DEMO",
            record_revision=3,
            deleted=False,
            user="alice",
            reason_for_change="Baseline rev 3",
            date_created="2024-03-01T10:00:00Z",
        ),
        RecordRevision(
            record_revision_id=502,
            study_key="STUDY",
            record_id=55,
            form_key="DEMO",
            record_revision=4,
            deleted=True,
            user="bob",
            reason_for_change="Voided",
            date_created="2024-03-02T10:00:00Z",
        ),
    ]
    resurrected = [
        RecordRevision(
            record_revision_id=503,
            study_key="STUDY",
            record_id=55,
            form_key="DEMO",
            record_revision=5,
            deleted=False,
            user="mallory",
            reason_for_change="Resurrected",
            date_created="2024-03-03T10:00:00Z",
        ),
    ]

    async with AsyncDuckDBIngestionWorkflow(MagicMock()) as async_wf:
        first_mock = AsyncMock(return_value=initial_window)
        with patch.object(AsyncDataExtractionWorkflow, "extract_audit_trail", first_mock):
            inserted = await async_wf.ingest_revisions(
                "STUDY",
                start_date="2024-03-01T00:00:00Z",
                validate_chain=True,
            )
        assert inserted == 2
        assert first_mock.await_count == 1

        second_mock = AsyncMock(return_value=resurrected)
        with patch.object(AsyncDataExtractionWorkflow, "extract_audit_trail", second_mock):
            with pytest.raises(ValueError, match="deleted"):
                await async_wf.ingest_revisions(
                    "STUDY",
                    start_date="2024-03-03T00:00:00Z",
                    validate_chain=True,
                )
        assert second_mock.await_count == 1
        assert (
            async_wf._connection.execute(
                "SELECT COUNT(*) FROM bronze_revisions WHERE study_key = 'STUDY'"
            ).fetchone()[0]
            == 2
        )

        await async_wf.build_silver_view("STUDY", include_deleted=True)
        rows = async_wf._connection.execute(
            "SELECT record_revision, change_type, data_changed "
            "FROM silver_records_history WHERE study_key = 'STUDY' ORDER BY record_revision"
        ).fetchall()
        assert rows == [(3, "window_baseline", None), (4, "deleted", False)]


@pytest.mark.asyncio
async def test_duckdb_late_record_oid_incremental_append_and_mm_dd_yyyy_sync_and_async() -> None:
    """Verify late recordOid assignment, split delta/merged partial flags, and MM-DD-YYYY UTC handling across sync and async DuckDB workflows."""
    pytest.importorskip("duckdb")

    rev1_no_oid = RecordRevision(
        study_key="STUDY",
        record_revision_id=901,
        record_id=77,
        record_oid=None,
        form_key="VS",
        record_revision=1,
        data_revision=1,
        record_status="Record Complete",
        deleted=False,
        date_created="01-10-2026 09:00:00",
        last_updated="01-10-2026 09:00:00",
    )
    rev2_signed_with_oid = RecordRevision(
        study_key="STUDY",
        record_revision_id=902,
        record_id=77,
        record_oid="REC-77",
        form_key="VS",
        record_revision=2,
        data_revision=1,
        record_status="Signed",
        deleted=False,
        date_created="01-11-2026 10:30:00",
        last_updated="01-11-2026 10:30:00",
    )
    rev3_contiguous = RecordRevision(
        study_key="STUDY",
        record_revision_id=903,
        record_id=77,
        record_oid="REC-77",
        form_key="VS",
        record_revision=3,
        data_revision=2,
        record_status="Verified",
        deleted=False,
        date_created="01-12-2026 11:15:00",
        last_updated="01-12-2026 11:15:00",
    )
    rev5_gapped = RecordRevision(
        study_key="STUDY",
        record_revision_id=905,
        record_id=77,
        record_oid="REC-77",
        form_key="VS",
        record_revision=5,
        data_revision=3,
        record_status="Verified",
        deleted=False,
        date_created="01-14-2026 12:00:00",
        last_updated="01-14-2026 12:00:00",
    )
    rev4_backdated_mdy = RecordRevision(
        study_key="STUDY",
        record_revision_id=904,
        record_id=77,
        record_oid="REC-77",
        form_key="VS",
        record_revision=4,
        data_revision=2,
        record_status="Verified",
        deleted=False,
        date_created="01-12-2026 08:00:00",
        last_updated="01-12-2026 08:00:00",
    )

    # 1. Synchronous DuckDBIngestionWorkflow
    sync_sdk = MagicMock()
    sync_sdk.is_async = False
    with DuckDBIngestionWorkflow(sync_sdk) as sync_wf:
        # Late recordOid assignment (rev 1 recordOid=None -> rev 2 recordOid='REC-77') commits
        sync_sdk.get_record_revisions.return_value = [rev1_no_oid, rev2_signed_with_oid]
        assert sync_wf.ingest_revisions("STUDY", mode="replace", validate_chain=True) == 2

        # Day 2 contiguous append batch commits even under explicit allow_partial=False
        sync_sdk.get_record_revisions.return_value = [rev3_contiguous]
        assert (
            sync_wf.ingest_revisions(
                "STUDY",
                start_date="2026-01-12",
                end_date="2026-01-12",
                mode="append",
                validate_chain=True,
                allow_partial=False,
            )
            == 1
        )

        # Backdated MM-DD-YYYY revision rolls back cleanly
        sync_sdk.get_record_revisions.return_value = [rev4_backdated_mdy]
        with pytest.raises(ValueError, match="Backdated date_created"):
            sync_wf.ingest_revisions(
                "STUDY",
                mode="append",
                validate_chain=True,
            )

        # Gapped merge (rev 3 -> rev 5) rolls back by default even when date-bounded
        sync_sdk.get_record_revisions.return_value = [rev5_gapped]
        with pytest.raises(ValueError, match="Missing record_revision in chain"):
            sync_wf.ingest_revisions(
                "STUDY",
                start_date="2026-01-14",
                mode="append",
                validate_chain=True,
            )

        stored_sync = sync_wf._connection.execute(
            "SELECT record_revision, record_oid, date_created "
            "FROM bronze_revisions WHERE study_key = 'STUDY' ORDER BY record_revision"
        ).fetchall()
        assert stored_sync == [
            (1, None, datetime(2026, 1, 10, 9, 0, 0)),
            (2, "REC-77", datetime(2026, 1, 11, 10, 30, 0)),
            (3, "REC-77", datetime(2026, 1, 12, 11, 15, 0)),
        ]

        # Explicit allow_partial=True permits gapped merge
        assert (
            sync_wf.ingest_revisions(
                "STUDY",
                start_date="2026-01-14",
                mode="append",
                validate_chain=True,
                allow_partial=True,
            )
            == 1
        )

        # Unparseable non-empty timestamp string raises ValueError
        with pytest.raises(ValueError, match="Invalid revision timestamp"):
            sync_wf._optional_timestamp("not-a-valid-timestamp")

    # 2. Asynchronous AsyncDuckDBIngestionWorkflow
    async_sdk = MagicMock()
    async_sdk.is_async = True
    async_sdk.get_record_revisions = AsyncMock(return_value=[rev1_no_oid, rev2_signed_with_oid])
    async with AsyncDuckDBIngestionWorkflow(async_sdk) as async_wf:
        assert await async_wf.ingest_revisions("STUDY", mode="replace", validate_chain=True) == 2

        async_sdk.get_record_revisions.return_value = [rev3_contiguous]
        assert (
            await async_wf.ingest_revisions(
                "STUDY",
                start_date="2026-01-12",
                end_date="2026-01-12",
                mode="append",
                validate_chain=True,
                allow_partial=False,
            )
            == 1
        )

        async_sdk.get_record_revisions.return_value = [rev5_gapped]
        with pytest.raises(ValueError, match="Missing record_revision in chain"):
            await async_wf.ingest_revisions(
                "STUDY",
                start_date="2026-01-14",
                mode="append",
                validate_chain=True,
            )

        stored_async = async_wf._connection.execute(
            "SELECT record_revision, record_oid FROM bronze_revisions "
            "WHERE study_key = 'STUDY' ORDER BY record_revision"
        ).fetchall()
        assert stored_async == [(1, None), (2, "REC-77"), (3, "REC-77")]

        assert (
            await async_wf.ingest_revisions(
                "STUDY",
                start_date="2026-01-14",
                mode="append",
                validate_chain=True,
                allow_partial=True,
            )
            == 1
        )


def test_silver_records_history_sorts_null_revisions_and_ties_first() -> None:
    """Drafts (record_revision=None) and null data_revision ties sort before numbered revisions."""
    sdk = MagicMock()
    sdk.is_async = False
    t0 = datetime(2026, 1, 10, 8, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 1, 11, 8, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 1, 12, 8, 0, tzinfo=timezone.utc)

    revs = [
        # Record 101: mixed draft (record_revision=None) + numbered revisions 1 and 2
        RecordRevision.model_construct(
            study_key="STUDY",
            record_revision_id=1010,
            record_id=101,
            record_revision=None,
            data_revision=0,
            record_status="Incomplete",
            deleted=False,
            date_created=t0,
            last_updated=t0,
        ),
        RecordRevision(
            study_key="STUDY",
            record_revision_id=1011,
            record_id=101,
            record_revision=1,
            data_revision=1,
            record_status="Complete",
            deleted=False,
            date_created=t1,
            last_updated=t1,
        ),
        RecordRevision(
            study_key="STUDY",
            record_revision_id=1012,
            record_id=101,
            record_revision=2,
            data_revision=2,
            record_status="Verified",
            deleted=False,
            date_created=t2,
            last_updated=t2,
        ),
        # Record 102: draft followed by numbered revision and then voided (deleted=True)
        RecordRevision.model_construct(
            study_key="STUDY",
            record_revision_id=1020,
            record_id=102,
            record_revision=None,
            data_revision=0,
            record_status="Incomplete",
            deleted=False,
            date_created=t0,
            last_updated=t0,
        ),
        RecordRevision(
            study_key="STUDY",
            record_revision_id=1021,
            record_id=102,
            record_revision=1,
            data_revision=1,
            record_status="Complete",
            deleted=False,
            date_created=t1,
            last_updated=t1,
        ),
        RecordRevision(
            study_key="STUDY",
            record_revision_id=1022,
            record_id=102,
            record_revision=2,
            data_revision=1,
            record_status="Complete",
            deleted=True,
            date_created=t2,
            last_updated=t2,
        ),
        # Record 103: same record_revision with null vs non-null data_revision tie
        RecordRevision.model_construct(
            study_key="STUDY",
            record_revision_id=1030,
            record_id=103,
            record_revision=1,
            data_revision=None,
            record_status="Incomplete",
            deleted=False,
            date_created=t0,
            last_updated=t0,
        ),
        RecordRevision(
            study_key="STUDY",
            record_revision_id=1031,
            record_id=103,
            record_revision=1,
            data_revision=1,
            record_status="Complete",
            deleted=False,
            date_created=t1,
            last_updated=t1,
        ),
        # Record 104: standalone draft-only record keeps created/valid_to=None/is_current=True
        RecordRevision.model_construct(
            study_key="STUDY",
            record_revision_id=1040,
            record_id=104,
            record_revision=None,
            data_revision=0,
            record_status="Incomplete",
            deleted=False,
            date_created=t0,
            last_updated=t0,
        ),
    ]
    sdk.get_record_revisions.return_value = revs

    with DuckDBIngestionWorkflow(sdk) as workflow:
        assert workflow.ingest_revisions("STUDY") == 9
        workflow.build_silver_view("STUDY", include_deleted=False)

        t0_naive = t0.replace(tzinfo=None)
        t1_naive = t1.replace(tzinfo=None)
        t2_naive = t2.replace(tzinfo=None)

        # 1. Mixed draft + numbered chain: draft is earliest, rev 2 is current
        rec101_history = workflow._connection.execute(
            "SELECT record_revision_id, record_revision, data_changed, change_type, "
            "valid_from, valid_to, is_current "
            "FROM silver_records_history WHERE study_key = 'STUDY' AND record_id = 101 "
            "ORDER BY record_revision ASC NULLS FIRST, data_revision ASC NULLS FIRST"
        ).fetchall()
        assert rec101_history == [
            (1010, None, False, "created", t0_naive, t1_naive, False),
            (1011, 1, True, "data_updated", t1_naive, t2_naive, False),
            (1012, 2, True, "data_updated", t2_naive, None, True),
        ]

        # 2. Voided record with draft: deleted rev 2 is current, draft is NOT resurrected
        rec102_history = workflow._connection.execute(
            "SELECT record_revision_id, record_revision, deleted, change_type, "
            "valid_from, valid_to, is_current "
            "FROM silver_records_history WHERE study_key = 'STUDY' AND record_id = 102 "
            "ORDER BY record_revision ASC NULLS FIRST, data_revision ASC NULLS FIRST"
        ).fetchall()
        assert rec102_history == [
            (1020, None, False, "created", t0_naive, t1_naive, False),
            (1021, 1, False, "data_updated", t1_naive, t2_naive, False),
            (1022, 2, True, "deleted", t2_naive, None, True),
        ]

        # 3. Null data_revision tie: null data_revision precedes numbered data_revision
        rec103_history = workflow._connection.execute(
            "SELECT record_revision_id, record_revision, data_revision, data_changed, "
            "change_type, valid_from, valid_to, is_current "
            "FROM silver_records_history WHERE study_key = 'STUDY' AND record_id = 103 "
            "ORDER BY record_revision ASC NULLS FIRST, data_revision ASC NULLS FIRST"
        ).fetchall()
        assert rec103_history == [
            (1030, 1, None, False, "created", t0_naive, t1_naive, False),
            (1031, 1, 1, True, "data_updated", t1_naive, None, True),
        ]

        # 4. Standalone draft-only record keeps created, valid_to=None, is_current=True
        rec104_history = workflow._connection.execute(
            "SELECT record_revision_id, record_revision, data_changed, change_type, "
            "valid_from, valid_to, is_current "
            "FROM silver_records_history WHERE study_key = 'STUDY' AND record_id = 104"
        ).fetchall()
        assert rec104_history == [
            (1040, None, False, "created", t0_naive, None, True),
        ]

        # 5. silver_current_state matches the is_current=True rows (excluding deleted rec 102)
        current_ids = workflow._connection.execute(
            "SELECT record_id, record_revision_id "
            "FROM silver_current_state WHERE study_key = 'STUDY' "
            "ORDER BY record_id ASC"
        ).fetchall()
        assert current_ids == [(101, 1012), (103, 1031), (104, 1040)]

        history_active_current_ids = workflow._connection.execute(
            "SELECT record_id, record_revision_id "
            "FROM silver_records_history "
            "WHERE study_key = 'STUDY' AND is_current AND NOT COALESCE(deleted, FALSE) "
            "ORDER BY record_id ASC"
        ).fetchall()
        assert history_active_current_ids == current_ids


@pytest.mark.asyncio
async def test_silver_views_preserve_distinct_null_record_id_rows_with_phi_masked_record_oid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Null-record_id revisions with PHI-masked record_oid stay separate in sync and async silver views."""
    pytest.importorskip("duckdb")
    from imednet.spi.utils import MASKED_SENTINEL
    from imednet_workflows.data_extraction import AsyncDataExtractionWorkflow

    monkeypatch.setattr(
        "imednet_workflows.duckdb_centralizer.resolve_cli_phi_fields",
        lambda study_key, sdk=None: ["record_oid"] if study_key == "STUDY1" else [],
    )

    t0 = datetime(2026, 3, 1, 9, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 3, 1, 10, 0, tzinfo=timezone.utc)
    revisions = [
        RecordRevision(
            study_key="STUDY1",
            record_revision_id=1001,
            record_id=None,
            record_oid="OID-ALPHA",
            form_key="AE",
            record_status="Record Incomplete",
            record_revision=1,
            data_revision=1,
            deleted=False,
            date_created=t0,
            last_updated=t0,
        ),
        RecordRevision(
            study_key="STUDY1",
            record_revision_id=1002,
            record_id=None,
            record_oid="OID-BETA",
            form_key="AE",
            record_status="Record Complete",
            record_revision=1,
            data_revision=1,
            deleted=False,
            date_created=t1,
            last_updated=t1,
        ),
    ]

    expected_current = [
        (1001, None, MASKED_SENTINEL, "Record Incomplete"),
        (1002, None, MASKED_SENTINEL, "Record Complete"),
    ]
    expected_history = [
        (1001, MASKED_SENTINEL, "Record Incomplete", None, "created", None, True),
        (1002, MASKED_SENTINEL, "Record Complete", None, "created", None, True),
    ]

    def _assert_views(conn: Any) -> None:
        for current_view in ("silver_current_state_STUDY1", "silver_current_state"):
            rows = conn.execute(
                f"SELECT record_revision_id, record_id, record_oid, record_status "
                f"FROM {current_view} WHERE study_key = 'STUDY1' "
                f"ORDER BY record_revision_id ASC"
            ).fetchall()
            assert rows == expected_current

        for history_view in ("silver_records_history_STUDY1", "silver_records_history"):
            rows = conn.execute(
                f"SELECT record_revision_id, record_oid, record_status, prev_record_status, "
                f"change_type, valid_to, is_current "
                f"FROM {history_view} WHERE study_key = 'STUDY1' "
                f"ORDER BY record_revision_id ASC"
            ).fetchall()
            assert rows == expected_history

    sync_sdk = MagicMock()
    sync_sdk.is_async = False
    with DuckDBIngestionWorkflow(sync_sdk, ":memory:", mask_phi=True) as sync_wf:
        with patch.object(DataExtractionWorkflow, "extract_audit_trail", return_value=revisions):
            assert sync_wf.ingest_revisions("STUDY1", mode="replace", validate_chain=True) == 2
        sync_wf.build_silver_view("STUDY1")
        _assert_views(sync_wf._connection)

    async_sdk = MagicMock()
    async_sdk.is_async = True
    async with AsyncDuckDBIngestionWorkflow(async_sdk, ":memory:", mask_phi=True) as async_wf:
        with patch.object(
            AsyncDataExtractionWorkflow,
            "extract_audit_trail",
            AsyncMock(return_value=revisions),
        ):
            assert (
                await async_wf.ingest_revisions("STUDY1", mode="replace", validate_chain=True) == 2
            )
        await async_wf.build_silver_view("STUDY1")
        _assert_views(async_wf._connection)


def test_silver_views_preserve_unmasked_oid_record_id_and_namespace_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unmasked OIDs, non-null record_ids, and id/oid/rev namespaces stay isolated."""
    pytest.importorskip("duckdb")
    from imednet.spi.utils import MASKED_SENTINEL
    from imednet_workflows.duckdb_centralizer import _build_record_identity_sql_expr

    # Single quotes inside a sentinel literal must be SQL-escaped.
    quoted_expr = _build_record_identity_sql_expr("O'MASKED")
    assert "''O''MASKED''" not in quoted_expr
    assert "'O''MASKED'" in quoted_expr

    monkeypatch.setattr(
        "imednet_workflows.duckdb_centralizer.resolve_cli_phi_fields",
        lambda study_key, sdk=None: ["record_oid"] if study_key == "STUDY_MASKED_ID" else [],
    )

    t0 = datetime(2026, 3, 2, 8, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 3, 2, 9, 0, tzinfo=timezone.utc)

    # 1. STUDY_NS: unmasked record_oid grouping + numeric id/oid/rev namespace isolation
    ns_revisions = [
        # Unmasked record_oid chain with null record_id -> should group into one record
        RecordRevision(
            study_key="STUDY_NS",
            record_revision_id=201,
            record_id=None,
            record_oid="OID-SHARED",
            form_key="VS",
            record_status="Record Incomplete",
            record_revision=1,
            data_revision=1,
            deleted=False,
            date_created=t0,
            last_updated=t0,
        ),
        RecordRevision(
            study_key="STUDY_NS",
            record_revision_id=202,
            record_id=None,
            record_oid="OID-SHARED",
            form_key="VS",
            record_status="Record Complete",
            record_revision=2,
            data_revision=1,
            deleted=False,
            date_created=t1,
            last_updated=t1,
        ),
        # Numeric collision check: record_id=100 vs record_oid='100' vs record_revision_id=100
        RecordRevision(
            study_key="STUDY_NS",
            record_revision_id=401,
            record_id=100,
            record_oid="OID-REC100",
            form_key="DM",
            record_status="Record Incomplete",
            record_revision=1,
            data_revision=1,
            deleted=False,
            date_created=t0,
            last_updated=t0,
        ),
        RecordRevision(
            study_key="STUDY_NS",
            record_revision_id=402,
            record_id=None,
            record_oid="100",
            form_key="DM",
            record_status="Record Complete",
            record_revision=1,
            data_revision=1,
            deleted=False,
            date_created=t0,
            last_updated=t0,
        ),
        RecordRevision.model_construct(
            study_key="STUDY_NS",
            record_revision_id=100,
            record_id=None,
            record_oid="",
            form_key="DM",
            record_status="Verified",
            record_revision=1,
            data_revision=1,
            deleted=False,
            date_created=t0,
            last_updated=t0,
        ),
    ]

    # 2. STUDY_MASKED_ID: non-null record_id still groups revisions even when record_oid is masked
    masked_id_revisions = [
        RecordRevision(
            study_key="STUDY_MASKED_ID",
            record_revision_id=301,
            record_id=55,
            record_oid="OID-55",
            form_key="AE",
            record_status="Record Incomplete",
            record_revision=1,
            data_revision=1,
            deleted=False,
            date_created=t0,
            last_updated=t0,
        ),
        RecordRevision(
            study_key="STUDY_MASKED_ID",
            record_revision_id=302,
            record_id=55,
            record_oid="OID-55",
            form_key="AE",
            record_status="Record Complete",
            record_revision=2,
            data_revision=1,
            deleted=False,
            date_created=t1,
            last_updated=t1,
        ),
    ]

    sdk = MagicMock()
    sdk.is_async = False
    with DuckDBIngestionWorkflow(sdk, ":memory:", mask_phi=True) as workflow:
        with patch.object(
            DataExtractionWorkflow,
            "extract_audit_trail",
            side_effect=[ns_revisions, masked_id_revisions],
        ):
            assert workflow.ingest_revisions("STUDY_NS", mode="replace", validate_chain=True) == 5
            assert (
                workflow.ingest_revisions("STUDY_MASKED_ID", mode="replace", validate_chain=True)
                == 2
            )

        workflow.build_silver_view("STUDY_NS")
        workflow.build_silver_view("STUDY_MASKED_ID")

        # STUDY_NS current state has 4 distinct records (202 for OID-SHARED, plus 100, 401, 402)
        ns_current = workflow._connection.execute(
            "SELECT record_revision_id, record_id, record_oid, record_status "
            "FROM silver_current_state_STUDY_NS ORDER BY record_revision_id ASC"
        ).fetchall()
        assert ns_current == [
            (100, None, "", "Verified"),
            (202, None, "OID-SHARED", "Record Complete"),
            (401, 100, "OID-REC100", "Record Incomplete"),
            (402, None, "100", "Record Complete"),
        ]

        # Unmasked OID-SHARED forms a 2-revision chain with status_changed transition
        oid_history = workflow._connection.execute(
            "SELECT record_revision_id, prev_record_status, change_type, is_current "
            "FROM silver_records_history_STUDY_NS WHERE record_oid = 'OID-SHARED' "
            "ORDER BY record_revision_id ASC"
        ).fetchall()
        assert oid_history == [
            (201, None, "created", False),
            (202, "Record Incomplete", "status_changed", True),
        ]

        # Numeric id/oid/rev rows stay isolated as independent created/is_current records
        ns_isolated = workflow._connection.execute(
            "SELECT record_revision_id, prev_record_status, change_type, is_current "
            "FROM silver_records_history_STUDY_NS WHERE record_revision_id IN (100, 401, 402) "
            "ORDER BY record_revision_id ASC"
        ).fetchall()
        assert ns_isolated == [
            (100, None, "created", True),
            (401, None, "created", True),
            (402, None, "created", True),
        ]

        # STUDY_MASKED_ID groups both revisions of record_id=55 despite masked record_oid
        masked_id_current = workflow._connection.execute(
            "SELECT record_revision_id, record_id, record_oid, record_status "
            "FROM silver_current_state_STUDY_MASKED_ID"
        ).fetchall()
        assert masked_id_current == [(302, 55, MASKED_SENTINEL, "Record Complete")]

        masked_id_history = workflow._connection.execute(
            "SELECT record_revision_id, prev_record_status, change_type, is_current "
            "FROM silver_records_history_STUDY_MASKED_ID ORDER BY record_revision_id ASC"
        ).fetchall()
        assert masked_id_history == [
            (301, None, "created", False),
            (302, "Record Incomplete", "status_changed", True),
        ]


@pytest.mark.asyncio
async def test_scoped_chain_validation_skips_untouched_records_sync_and_async() -> None:
    """Incremental append validates only touched Record chains while empty-batch keeps full-study validation."""
    pytest.importorskip("duckdb")
    import imednet_workflows.duckdb_centralizer as dc_mod
    from imednet_workflows.data_extraction import AsyncDataExtractionWorkflow

    t0 = datetime(2026, 4, 1, 8, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 4, 2, 8, 0, tzinfo=timezone.utc)

    seed_revisions = [
        RecordRevision(
            study_key="STUDY_SCOPE",
            record_revision_id=101,
            record_id=10,
            record_oid="OID-10",
            form_key="VS",
            record_revision=1,
            data_revision=1,
            record_status="Incomplete",
            deleted=False,
            date_created=t0,
            last_updated=t0,
        ),
        RecordRevision(
            study_key="STUDY_SCOPE",
            record_revision_id=201,
            record_id=20,
            record_oid="OID-20",
            form_key="VS",
            record_revision=1,
            data_revision=1,
            record_status="Incomplete",
            deleted=False,
            date_created=t0,
            last_updated=t0,
        ),
        RecordRevision(
            study_key="STUDY_SCOPE",
            record_revision_id=301,
            record_id=30,
            record_oid="OID-30",
            form_key="VS",
            record_revision=1,
            data_revision=1,
            record_status="Incomplete",
            deleted=False,
            date_created=t0,
            last_updated=t0,
        ),
    ]
    append_rec20 = [
        RecordRevision(
            study_key="STUDY_SCOPE",
            record_revision_id=202,
            record_id=20,
            record_oid="OID-20",
            form_key="VS",
            record_revision=2,
            data_revision=2,
            record_status="Complete",
            deleted=False,
            date_created=t1,
            last_updated=t1,
        )
    ]

    orig_validate = dc_mod.validate_record_revision_chain

    # 1. Synchronous workflow
    sync_sdk = MagicMock()
    sync_sdk.is_async = False
    with DuckDBIngestionWorkflow(sync_sdk, ":memory:") as sync_wf:
        with patch.object(
            DataExtractionWorkflow, "extract_audit_trail", return_value=seed_revisions
        ):
            assert sync_wf.ingest_revisions("STUDY_SCOPE", mode="replace", validate_chain=True) == 3

        merged_calls: list[list[dict[str, Any]]] = []

        def spy_validate(revisions: Any, **kwargs: Any) -> Any:
            if revisions and isinstance(revisions[0], dict):
                merged_calls.append(list(revisions))
            return orig_validate(revisions, **kwargs)

        with (
            patch.object(dc_mod, "validate_record_revision_chain", side_effect=spy_validate),
            patch.object(DataExtractionWorkflow, "extract_audit_trail", return_value=append_rec20),
        ):
            assert sync_wf.ingest_revisions("STUDY_SCOPE", mode="append", validate_chain=True) == 1

        assert len(merged_calls) == 1
        assert [(row["record_id"], row["record_revision"]) for row in merged_calls[0]] == [
            (20, 1),
            (20, 2),
        ]

        # Empty-batch call retains full-study validation (all 3 records fetched)
        merged_calls.clear()
        with (
            patch.object(dc_mod, "validate_record_revision_chain", side_effect=spy_validate),
            patch.object(DataExtractionWorkflow, "extract_audit_trail", return_value=[]),
        ):
            assert sync_wf.ingest_revisions("STUDY_SCOPE", mode="append", validate_chain=True) == 0

        assert len(merged_calls) == 1
        assert {row["record_id"] for row in merged_calls[0]} == {10, 20, 30}

    # 2. Asynchronous workflow
    async_sdk = MagicMock()
    async_sdk.is_async = True
    async with AsyncDuckDBIngestionWorkflow(async_sdk, ":memory:") as async_wf:
        with patch.object(
            AsyncDataExtractionWorkflow,
            "extract_audit_trail",
            AsyncMock(return_value=seed_revisions),
        ):
            assert (
                await async_wf.ingest_revisions("STUDY_SCOPE", mode="replace", validate_chain=True)
                == 3
            )

        async_merged_calls: list[list[dict[str, Any]]] = []

        def spy_validate_async(revisions: Any, **kwargs: Any) -> Any:
            if revisions and isinstance(revisions[0], dict):
                async_merged_calls.append(list(revisions))
            return orig_validate(revisions, **kwargs)

        with (
            patch.object(dc_mod, "validate_record_revision_chain", side_effect=spy_validate_async),
            patch.object(
                AsyncDataExtractionWorkflow,
                "extract_audit_trail",
                AsyncMock(return_value=append_rec20),
            ),
        ):
            assert (
                await async_wf.ingest_revisions("STUDY_SCOPE", mode="append", validate_chain=True)
                == 1
            )

        assert len(async_merged_calls) == 1
        assert [(row["record_id"], row["record_revision"]) for row in async_merged_calls[0]] == [
            (20, 1),
            (20, 2),
        ]


@pytest.mark.asyncio
async def test_scoped_chain_validation_four_identity_tiers_and_rollbacks_sync_and_async(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All four Record identity tiers validate accurately and roll back violations in sync and async workflows."""
    pytest.importorskip("duckdb")
    import imednet_workflows.duckdb_centralizer as dc_mod
    from imednet_workflows.data_extraction import AsyncDataExtractionWorkflow

    monkeypatch.setattr(
        "imednet_workflows.duckdb_centralizer.resolve_cli_phi_fields",
        lambda study_key, sdk=None: ["record_oid"] if study_key == "STUDY_TIER3" else [],
    )

    t0 = datetime(2026, 4, 10, 8, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 4, 11, 8, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 4, 12, 8, 0, tzinfo=timezone.utc)

    # Seed across Tier 1 (record_id), Tier 2 (unmasked record_oid), and Tier 4 (unkeyed)
    seed_mixed = [
        # Tier 1: record_id=10 with late record_oid assignment
        RecordRevision(
            study_key="STUDY_TIERS",
            record_revision_id=1001,
            record_id=10,
            record_oid=None,
            form_key="DM",
            record_revision=1,
            data_revision=1,
            record_status="Incomplete",
            deleted=False,
            date_created=t0,
            last_updated=t0,
        ),
        # Tier 2: record_id=None, unmasked record_oid='OID-TIER2'
        RecordRevision(
            study_key="STUDY_TIERS",
            record_revision_id=2001,
            record_id=None,
            record_oid="OID-TIER2",
            form_key="VS",
            record_revision=1,
            data_revision=1,
            record_status="Incomplete",
            deleted=False,
            date_created=t0,
            last_updated=t0,
        ),
        # Tier 4: completely unkeyed (record_id=None, record_oid=None, record_revision_id=None)
        RecordRevision.model_construct(
            study_key="STUDY_TIERS",
            record_revision_id=None,
            record_id=None,
            record_oid=None,
            form_key="AE",
            record_revision=1,
            data_revision=1,
            record_status="Incomplete",
            deleted=False,
            date_created=t0,
            last_updated=t0,
        ),
    ]

    tier1_late_oid_rev2 = RecordRevision(
        study_key="STUDY_TIERS",
        record_revision_id=1002,
        record_id=10,
        record_oid="OID-10-LATE",
        form_key="DM",
        record_revision=2,
        data_revision=2,
        record_status="Complete",
        deleted=False,
        date_created=t1,
        last_updated=t1,
    )
    tier2_deleted_rev2 = RecordRevision(
        study_key="STUDY_TIERS",
        record_revision_id=2002,
        record_id=None,
        record_oid="OID-TIER2",
        form_key="VS",
        record_revision=2,
        data_revision=2,
        record_status="Verified",
        deleted=True,
        date_created=t1,
        last_updated=t1,
    )
    tier2_resurrected_rev3 = RecordRevision(
        study_key="STUDY_TIERS",
        record_revision_id=2003,
        record_id=None,
        record_oid="OID-TIER2",
        form_key="VS",
        record_revision=3,
        data_revision=2,
        record_status="Verified",
        deleted=False,
        date_created=t2,
        last_updated=t2,
    )
    tier4_unkeyed_rev2 = RecordRevision.model_construct(
        study_key="STUDY_TIERS",
        record_revision_id=None,
        record_id=None,
        record_oid=None,
        form_key="AE",
        record_revision=2,
        data_revision=2,
        record_status="Complete",
        deleted=False,
        date_created=t1,
        last_updated=t1,
    )
    tier4_unkeyed_gapped_rev4 = RecordRevision.model_construct(
        study_key="STUDY_TIERS",
        record_revision_id=None,
        record_id=None,
        record_oid=None,
        form_key="AE",
        record_revision=4,
        data_revision=3,
        record_status="Verified",
        deleted=False,
        date_created=t2,
        last_updated=t2,
    )
    tier4_unkeyed_backdated_rev3 = RecordRevision.model_construct(
        study_key="STUDY_TIERS",
        record_revision_id=None,
        record_id=None,
        record_oid=None,
        form_key="AE",
        record_revision=3,
        data_revision=2,
        record_status="Verified",
        deleted=False,
        date_created=t0,
        last_updated=t0,
    )

    # Tier 3: record_id=None, PHI-masked record_oid, isolated by rev:{record_revision_id}
    tier3_rev_a = RecordRevision(
        study_key="STUDY_TIER3",
        record_revision_id=3001,
        record_id=None,
        record_oid="SECRET-OID-A",
        form_key="LB",
        record_revision=1,
        data_revision=1,
        record_status="Complete",
        deleted=False,
        date_created=t0,
        last_updated=t0,
    )
    tier3_rev_b = RecordRevision(
        study_key="STUDY_TIER3",
        record_revision_id=3002,
        record_id=None,
        record_oid="SECRET-OID-B",
        form_key="LB",
        record_revision=1,
        data_revision=1,
        record_status="Complete",
        deleted=False,
        date_created=t1,
        last_updated=t1,
    )

    orig_validate = dc_mod.validate_record_revision_chain

    # 1. Synchronous workflow
    sync_sdk = MagicMock()
    sync_sdk.is_async = False
    with DuckDBIngestionWorkflow(sync_sdk, ":memory:", mask_phi=True) as sync_wf:
        with patch.object(DataExtractionWorkflow, "extract_audit_trail", return_value=seed_mixed):
            assert sync_wf.ingest_revisions("STUDY_TIERS", mode="replace", validate_chain=True) == 3

        # Tier 1 late record_oid append validates only record_id=10 (does not fetch Tier 2 or Tier 4)
        merged_calls: list[list[dict[str, Any]]] = []

        def spy_validate(revisions: Any, **kwargs: Any) -> Any:
            if revisions and isinstance(revisions[0], dict):
                merged_calls.append(list(revisions))
            return orig_validate(revisions, **kwargs)

        with (
            patch.object(dc_mod, "validate_record_revision_chain", side_effect=spy_validate),
            patch.object(
                DataExtractionWorkflow, "extract_audit_trail", return_value=[tier1_late_oid_rev2]
            ),
        ):
            assert sync_wf.ingest_revisions("STUDY_TIERS", mode="append", validate_chain=True) == 1
        assert [(r["record_id"], r["record_revision"]) for r in merged_calls[-1]] == [
            (10, 1),
            (10, 2),
        ]

        # Tier 2 append tombstone + rollback on resurrection
        with patch.object(
            DataExtractionWorkflow, "extract_audit_trail", return_value=[tier2_deleted_rev2]
        ):
            assert sync_wf.ingest_revisions("STUDY_TIERS", mode="append", validate_chain=True) == 1
        with (
            patch.object(
                DataExtractionWorkflow, "extract_audit_trail", return_value=[tier2_resurrected_rev3]
            ),
            pytest.raises(ValueError, match="Irreversible deletion"),
        ):
            sync_wf.ingest_revisions("STUDY_TIERS", mode="append", validate_chain=True)

        # Tier 4 unkeyed append validates against existing unkeyed row and rolls back gap/backdate
        merged_calls.clear()
        with (
            patch.object(dc_mod, "validate_record_revision_chain", side_effect=spy_validate),
            patch.object(
                DataExtractionWorkflow, "extract_audit_trail", return_value=[tier4_unkeyed_rev2]
            ),
        ):
            assert sync_wf.ingest_revisions("STUDY_TIERS", mode="append", validate_chain=True) == 1
        assert [
            (r["record_id"], r["record_oid"], r["record_revision"]) for r in merged_calls[-1]
        ] == [
            (None, None, 1),
            (None, None, 2),
        ]
        with (
            patch.object(
                DataExtractionWorkflow,
                "extract_audit_trail",
                return_value=[tier4_unkeyed_gapped_rev4],
            ),
            pytest.raises(ValueError, match="Missing record_revision in chain"),
        ):
            sync_wf.ingest_revisions("STUDY_TIERS", mode="append", validate_chain=True)
        with (
            patch.object(
                DataExtractionWorkflow,
                "extract_audit_trail",
                return_value=[tier4_unkeyed_backdated_rev3],
            ),
            pytest.raises(ValueError, match="Backdated date_created"),
        ):
            sync_wf.ingest_revisions("STUDY_TIERS", mode="append", validate_chain=True)

        unkeyed_revs = sync_wf._connection.execute(
            "SELECT record_revision FROM bronze_revisions "
            "WHERE study_key = 'STUDY_TIERS' AND record_id IS NULL AND record_oid IS NULL "
            "ORDER BY record_revision"
        ).fetchall()
        assert unkeyed_revs == [(1,), (2,)]

        # Tier 3 rev:{record_revision_id} isolation
        with patch.object(
            DataExtractionWorkflow, "extract_audit_trail", return_value=[tier3_rev_a]
        ):
            assert sync_wf.ingest_revisions("STUDY_TIER3", mode="replace", validate_chain=True) == 1
        merged_calls.clear()
        with (
            patch.object(dc_mod, "validate_record_revision_chain", side_effect=spy_validate),
            patch.object(DataExtractionWorkflow, "extract_audit_trail", return_value=[tier3_rev_b]),
        ):
            assert sync_wf.ingest_revisions("STUDY_TIER3", mode="append", validate_chain=True) == 1
        assert [(r["record_revision_id"], r["record_oid"]) for r in merged_calls[-1]] == [
            (3002, "rev:3002")
        ]

    # 2. Asynchronous workflow parity for Tier 2 rollback and Tier 4 unkeyed rollback
    async_sdk = MagicMock()
    async_sdk.is_async = True
    async with AsyncDuckDBIngestionWorkflow(async_sdk, ":memory:", mask_phi=True) as async_wf:
        with patch.object(
            AsyncDataExtractionWorkflow,
            "extract_audit_trail",
            AsyncMock(return_value=seed_mixed),
        ):
            assert (
                await async_wf.ingest_revisions("STUDY_TIERS", mode="replace", validate_chain=True)
                == 3
            )
        with patch.object(
            AsyncDataExtractionWorkflow,
            "extract_audit_trail",
            AsyncMock(return_value=[tier2_deleted_rev2]),
        ):
            assert (
                await async_wf.ingest_revisions("STUDY_TIERS", mode="append", validate_chain=True)
                == 1
            )
        with (
            patch.object(
                AsyncDataExtractionWorkflow,
                "extract_audit_trail",
                AsyncMock(return_value=[tier2_resurrected_rev3]),
            ),
            pytest.raises(ValueError, match="Irreversible deletion"),
        ):
            await async_wf.ingest_revisions("STUDY_TIERS", mode="append", validate_chain=True)
        with (
            patch.object(
                AsyncDataExtractionWorkflow,
                "extract_audit_trail",
                AsyncMock(return_value=[tier4_unkeyed_gapped_rev4]),
            ),
            pytest.raises(ValueError, match="Missing record_revision in chain"),
        ):
            await async_wf.ingest_revisions("STUDY_TIERS", mode="append", validate_chain=True)


def test_to_rows_cached_phi_mask_flags_parity_and_single_study_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_to_rows caches per-Study PHI mask flags once and produces exact masked/unmasked tuples."""
    pytest.importorskip("duckdb")
    from imednet.spi.utils import (
        MASKED_SENTINEL,
        SensitivityRegistry,
        global_sensitivity_registry,
    )

    # Configure STUDY_CUSTOM to mask all configurable columns plus exempt subject_key
    custom_phi_fields = [
        "record_oid",
        "form_key",
        "subject_key",
        "record_status",
        "user",
        "role",
        "reason_for_change",
        "record_revision_id",
        "site_id",
        "interval_id",
        "date_created",
        "last_updated",
    ]
    monkeypatch.setattr(
        "imednet_workflows.duckdb_centralizer.resolve_cli_phi_fields",
        lambda study_key, sdk=None: custom_phi_fields if study_key == "STUDY_CUSTOM" else [],
    )

    t0 = datetime(2026, 4, 15, 10, 30, 0, tzinfo=timezone.utc)
    revisions = [
        RecordRevision(
            study_key="STUDY_DEFAULT",
            record_revision_id=1,
            record_id=11,
            record_oid="OID-11",
            form_key="VS",
            subject_key="SUBJ-11",
            site_id=101,
            interval_id=201,
            record_status="Verified",
            record_revision=1,
            data_revision=1,
            user="alice",
            role="CRC",
            reason_for_change="Updated patient email=a@b.com",
            deleted=False,
            date_created=t0,
            last_updated=t0,
        ),
        RecordRevision(
            study_key="STUDY_DEFAULT",
            record_revision_id=2,
            record_id=12,
            record_oid="OID-12",
            form_key="VS",
            subject_key="SUBJ-12",
            site_id=102,
            interval_id=202,
            record_status="Verified",
            record_revision=1,
            data_revision=1,
            user="bob",
            role="PI",
            reason_for_change=MASKED_SENTINEL,
            deleted=False,
            date_created=t0,
            last_updated=t0,
        ),
        RecordRevision(
            study_key="STUDY_CUSTOM",
            record_revision_id=3,
            record_id=13,
            record_oid="OID-13",
            form_key="AE",
            subject_key="SUBJ-13",
            site_id=103,
            interval_id=203,
            record_status="Signed",
            record_revision=1,
            data_revision=1,
            user="carol",
            role="DM",
            reason_for_change="Sensitive reason",
            deleted=False,
            date_created=t0,
            last_updated=t0,
        ),
        RecordRevision(
            study_key="STUDY_CUSTOM",
            record_revision_id=4,
            record_id=14,
            record_oid=None,
            form_key=None,
            subject_key=None,
            site_id=104,
            interval_id=204,
            record_status=None,
            record_revision=1,
            data_revision=1,
            user=None,
            role=None,
            reason_for_change=None,
            deleted=False,
            date_created=t0,
            last_updated=t0,
        ),
    ]

    sdk = MagicMock()
    sdk.is_async = False
    with DuckDBIngestionWorkflow(sdk, ":memory:", mask_phi=True) as wf:
        # 1. mask_phi=False preserves all raw fields identically
        unmasked_rows = list(wf._to_rows("STUDY_DEFAULT", revisions, mask_phi=False))
        assert unmasked_rows[0] == (
            "STUDY_DEFAULT",
            1,
            11,
            "OID-11",
            "VS",
            "SUBJ-11",
            101,
            201,
            "Verified",
            1,
            1,
            "alice",
            "CRC",
            "Updated patient email=a@b.com",
            False,
            "2026-04-15T10:30:00",
            "2026-04-15T10:30:00",
        )
        assert unmasked_rows[2] == (
            "STUDY_CUSTOM",
            3,
            13,
            "OID-13",
            "AE",
            "SUBJ-13",
            103,
            203,
            "Signed",
            1,
            1,
            "carol",
            "DM",
            "Sensitive reason",
            False,
            "2026-04-15T10:30:00",
            "2026-04-15T10:30:00",
        )

        # 2. mask_phi=True resolves is_sensitive once per column per unique study
        orig_is_sensitive = SensitivityRegistry.is_sensitive
        checked_columns: list[str] = []

        def spy_is_sensitive(self_reg: SensitivityRegistry, key: Any) -> bool:
            checked_columns.append(str(key))
            return orig_is_sensitive(self_reg, key)

        with (
            patch.object(SensitivityRegistry, "is_sensitive", new=spy_is_sensitive),
            patch.object(
                global_sensitivity_registry,
                "is_sensitive",
                new=lambda key: spy_is_sensitive(global_sensitivity_registry, key),
            ),
        ):
            masked_rows = list(wf._to_rows("STUDY_DEFAULT", revisions, mask_phi=True))

        # 12 columns * 2 unique studies = 24 plan lookups (+ any diagnostic text lookups)
        plan_column_checks = [c for c in checked_columns if c in custom_phi_fields]
        assert len(plan_column_checks) == 24

        # Default study: non-sensitive columns intact, reason_for_change sanitized, pre-masked preserved
        assert masked_rows[0][:13] == (
            "STUDY_DEFAULT",
            1,
            11,
            "OID-11",
            "VS",
            "SUBJ-11",
            101,
            201,
            "Verified",
            1,
            1,
            "alice",
            "CRC",
        )
        assert "a@b.com" not in masked_rows[0][13]
        assert masked_rows[1][13] == MASKED_SENTINEL

        # Custom study: all non-exempt string fields -> MASKED_SENTINEL, subject_key exempt, non-string -> None
        assert masked_rows[2] == (
            "STUDY_CUSTOM",
            None,
            13,
            MASKED_SENTINEL,
            MASKED_SENTINEL,
            "SUBJ-13",
            None,
            None,
            MASKED_SENTINEL,
            1,
            1,
            MASKED_SENTINEL,
            MASKED_SENTINEL,
            MASKED_SENTINEL,
            False,
            None,
            None,
        )
        # Custom study with None string fields: None stays None (not replaced with MASKED_SENTINEL)
        assert masked_rows[3] == (
            "STUDY_CUSTOM",
            None,
            14,
            None,
            None,
            None,
            None,
            None,
            None,
            1,
            1,
            None,
            None,
            None,
            False,
            None,
            None,
        )
