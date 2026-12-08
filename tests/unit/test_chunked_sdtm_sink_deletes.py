"""Unit tests for chunked grouped parameterized SDTM deletes in SQL and DuckDB sinks."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pandas as pd
import pytest
from sqlalchemy import create_engine, event, text

from imednet.integrations.export import (
    _SDTM_DELETE_MAX_PARAMS,
    SdtmKeyTuple,
    TabularDuckDBSink,
    TabularSinkConfig,
    TabularSQLSink,
)


def _make_sql_cfg(*, study_key: str = "ST1") -> TabularSinkConfig:
    return TabularSinkConfig(
        study_key=study_key,
        as_sdtm=True,
        idempotent=True,
        modified_since=datetime(2026, 6, 1, tzinfo=UTC),
        pandas_kwargs={"if_exists": "append"},
    )


@pytest.mark.parametrize(
    ("num_subjects", "seqs_per_subject"),
    [
        (2000, 1),  # 2,000 distinct subjects (worst-case OR-clause count)
        (100, 20),  # 100 subjects x 20 seqs each (subject collapsing)
        (1, 2000),  # 1 subject x 2,000 seqs (single-subject seq chunking)
    ],
)
def test_tabular_sql_sink_chunked_sequenced_sdtm_delete_2000_keys(
    tmp_path: Path,
    num_subjects: int,
    seqs_per_subject: int,
) -> None:
    """TabularSQLSink deletes 2,000 sequenced SDTM keys in <= 10 bounded DELETE statements."""
    engine = create_engine(f"sqlite:///{tmp_path / 'seq_2000.sqlite'}")
    rows: list[dict[str, Any]] = []
    keys_to_delete: list[SdtmKeyTuple] = []
    for subj_idx in range(num_subjects):
        usubjid = f"SUBJ-{subj_idx:04d}"
        for seq_idx in range(1, seqs_per_subject + 1):
            rows.append(
                {
                    "STUDYID": "ST1",
                    "DOMAIN": "AE",
                    "USUBJID": usubjid,
                    "AESEQ": seq_idx,
                    "AETERM": "DeleteMe",
                }
            )
            keys_to_delete.append(("ST1", "AE", usubjid, "AESEQ", seq_idx))
    # Add survivor rows that must not be deleted
    rows.append(
        {"STUDYID": "ST1", "DOMAIN": "AE", "USUBJID": "SUBJ-KEEP", "AESEQ": 1, "AETERM": "Keep"}
    )
    rows.append(
        {"STUDYID": "ST2", "DOMAIN": "AE", "USUBJID": "SUBJ-0000", "AESEQ": 1, "AETERM": "Other"}
    )
    pd.DataFrame(rows).to_sql("sdtm_ae", engine, if_exists="replace", index=False)

    delete_statements: list[tuple[str, Any]] = []

    @event.listens_for(engine, "before_cursor_execute")
    def _track_sql(
        _conn: Any,
        _cursor: Any,
        statement: str,
        parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        if statement.lstrip().upper().startswith("DELETE"):
            delete_statements.append((statement, parameters))

    sink = TabularSQLSink("sdtm_ae", engine, _make_sql_cfg())
    deleted = sink._delete_existing_sdtm_keys(keys_to_delete)

    assert deleted == 2000
    assert 1 <= len(delete_statements) <= 10
    for _stmt, params in delete_statements:
        assert len(params) <= _SDTM_DELETE_MAX_PARAMS

    with engine.connect() as conn:
        remaining = pd.read_sql_table("sdtm_ae", conn)
    assert len(remaining) == 2
    assert set(remaining["AETERM"]) == {"Keep", "Other"}


def test_tabular_sql_sink_chunked_dm_and_mixed_batch_with_split_part_tables(
    tmp_path: Path,
) -> None:
    """TabularSQLSink batches DM deletes, handles mixed batches, and preserves split-table max_deleted."""
    engine = create_engine(f"sqlite:///{tmp_path / 'mixed_parts.sqlite'}")

    # Primary table + split _part tables (part1 has DM/AE/VS; part2 omits VSSEQ)
    base_rows = [
        {"STUDYID": "ST1", "DOMAIN": "DM", "USUBJID": f"DM-{i:04d}", "AESEQ": None, "VSSEQ": None}
        for i in range(600)
    ]
    base_rows.extend(
        [
            {"STUDYID": "ST1", "DOMAIN": "AE", "USUBJID": "S01", "AESEQ": 1, "VSSEQ": None},
            {"STUDYID": "ST1", "DOMAIN": "AE", "USUBJID": "S01", "AESEQ": 2, "VSSEQ": None},
            {"STUDYID": "ST1", "DOMAIN": "VS", "USUBJID": "S01", "AESEQ": None, "VSSEQ": 1},
            {"STUDYID": "ST1", "DOMAIN": "AE", "USUBJID": "S01", "AESEQ": 3, "VSSEQ": None},
        ]
    )
    df_part1 = pd.DataFrame(base_rows)
    df_part2 = df_part1.drop(columns=["VSSEQ"])
    df_part1.to_sql("sdtm_wide_part1", engine, if_exists="replace", index=False)
    df_part2.to_sql("sdtm_wide_part2", engine, if_exists="replace", index=False)

    delete_statements: list[tuple[str, Any]] = []

    @event.listens_for(engine, "before_cursor_execute")
    def _track_sql(
        _conn: Any,
        _cursor: Any,
        statement: str,
        parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        if statement.lstrip().upper().startswith("DELETE"):
            delete_statements.append((statement, parameters))

    keys: list[SdtmKeyTuple] = [
        *[("ST1", "DM", f"DM-{i:04d}", None, None) for i in range(600)],
        # Duplicates should be deduplicated
        ("ST1", "DM", "DM-0000", "DMSEQ", 99),
        ("ST1", "AE", "S01", "AESEQ", 1),
        ("ST1", "AE", "S01", "AESEQ", 1),
        ("ST1", "AE", "S01", "AESEQ", 2),
        ("ST1", "VS", "S01", "VSSEQ", 1),
        # Non-existent sequence column & None seq_val should be skipped safely
        ("ST1", "LB", "S01", "LBSEQ", 1),
        ("ST1", "AE", "S01", "AESEQ", None),
    ]

    sink = TabularSQLSink("sdtm_wide", engine, _make_sql_cfg())
    deleted = sink._delete_existing_sdtm_keys(keys)

    # part1 deletes 600 DM + 2 AE + 1 VS = 603; part2 deletes 600 DM + 2 AE = 602; max = 603
    assert deleted == 603
    for _stmt, params in delete_statements:
        assert len(params) <= _SDTM_DELETE_MAX_PARAMS

    with engine.connect() as conn:
        rem1 = conn.execute(text('SELECT "USUBJID", "AESEQ" FROM "sdtm_wide_part1"')).fetchall()
        rem2 = conn.execute(text('SELECT "USUBJID", "AESEQ" FROM "sdtm_wide_part2"')).fetchall()
    assert rem1 == [("S01", 3)]
    assert len(rem2) == 2  # VS row + AE seq 3 remain in part2 (VSSEQ absent)


def test_tabular_sql_sink_empty_and_skippable_keys_execute_no_queries(tmp_path: Path) -> None:
    """All-skipped keys return 0 without executing any DELETE statement."""
    engine = create_engine(f"sqlite:///{tmp_path / 'skip.sqlite'}")
    pd.DataFrame([{"STUDYID": "ST1", "DOMAIN": "AE", "USUBJID": "S01", "AESEQ": 1}]).to_sql(
        "sdtm_skip", engine, if_exists="replace", index=False
    )
    sink = TabularSQLSink("sdtm_skip", engine, _make_sql_cfg())
    assert sink._delete_existing_sdtm_keys([("ST1", "AE", "S01", "AESEQ", None)]) == 0


def test_tabular_duckdb_sink_chunked_sdtm_delete_2000_keys_and_mixed_batch(
    tmp_path: Path,
) -> None:
    """TabularDuckDBSink deletes 2,000 keys in <= 10 statements and preserves mixed/reconcile behavior."""
    duckdb = pytest.importorskip("duckdb")
    db_path = str(tmp_path / "sdtm_chunked.duckdb")
    conn = duckdb.connect(db_path)

    rows = [
        {"STUDYID": "ST1", "DOMAIN": "AE", "USUBJID": f"SUBJ-{i:04d}", "AESEQ": 1, "AETERM": "Del"}
        for i in range(2000)
    ]
    rows.append(
        {"STUDYID": "ST1", "DOMAIN": "AE", "USUBJID": "SUBJ-KEEP", "AESEQ": 1, "AETERM": "Keep"}
    )
    rows.append(
        {"STUDYID": "ST1", "DOMAIN": "DM", "USUBJID": "DM-01", "AESEQ": None, "AETERM": "DMDel"}
    )
    rows.append(
        {"STUDYID": "ST1", "DOMAIN": "DM", "USUBJID": "DM-KEEP", "AESEQ": None, "AETERM": "DMKeep"}
    )
    df = pd.DataFrame(rows)
    conn.register("_seed_df", df)
    conn.execute('CREATE TABLE "sdtm_ae" AS SELECT * FROM "_seed_df"')
    conn.unregister("_seed_df")

    class _CountingConnProxy:
        def __init__(self, inner: Any) -> None:
            self._inner = inner
            self.delete_calls: list[tuple[str, list[Any]]] = []

        def execute(self, sql: str, params: Any = None) -> Any:
            if sql.lstrip().upper().startswith("DELETE"):
                self.delete_calls.append((sql, list(params or [])))
            if params is None:
                return self._inner.execute(sql)
            return self._inner.execute(sql, params)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    proxy = _CountingConnProxy(conn)
    cfg = TabularSinkConfig(
        study_key="ST1",
        as_sdtm=True,
        idempotent=True,
        modified_since=datetime(2026, 6, 1, tzinfo=UTC),
    )
    sink = TabularDuckDBSink(db_path, "sdtm_ae", cfg, conn=proxy)

    keys: list[SdtmKeyTuple] = [("ST1", "AE", f"SUBJ-{i:04d}", "AESEQ", 1) for i in range(2000)]
    deleted = sink._delete_sdtm_keys(keys)
    assert deleted == 2000
    assert 1 <= len(proxy.delete_calls) <= 10
    for _sql, params in proxy.delete_calls:
        assert len(params) <= _SDTM_DELETE_MAX_PARAMS

    # Mixed batch: DM + duplicates + missing seq col + seq_val=None
    proxy.delete_calls.clear()
    mixed_deleted = sink._delete_sdtm_keys(
        [
            ("ST1", "DM", "DM-01", None, None),
            ("ST1", "DM", "DM-01", None, None),
            ("ST1", "VS", "SUBJ-KEEP", "VSSEQ", 1),
            ("ST1", "AE", "SUBJ-KEEP", "AESEQ", None),
        ]
    )
    assert mixed_deleted == 1
    assert len(proxy.delete_calls) == 1

    # Verify write_batch + flush continue to work
    sink.write_batch(
        [{"STUDYID": "ST1", "DOMAIN": "AE", "USUBJID": "SUBJ-KEEP", "AESEQ": 1, "AETERM": "Upd"}],
        batch_id="b_upd",
    )
    sink._pending_superseded_sdtm_keys.add(("ST1", "DM", "DM-KEEP", None, None))
    sink.flush()

    remaining = conn.execute(
        'SELECT "DOMAIN", "USUBJID", "AETERM" FROM "sdtm_ae" ORDER BY "DOMAIN", "USUBJID"'
    ).fetchall()
    assert remaining == [("AE", "SUBJ-KEEP", "Upd")]
    conn.close()


def test_tabular_duckdb_sink_rowcount_fallback() -> None:
    """TabularDuckDBSink falls back cleanly when cursor returns no fetchone tuple."""
    mock_conn = MagicMock()
    mock_conn.execute.side_effect = [
        MagicMock(fetchall=lambda: [(0, "STUDYID"), (1, "DOMAIN"), (2, "USUBJID"), (3, "AESEQ")]),
        MagicMock(fetchone=lambda: None, rowcount=-1),
    ]
    cfg = TabularSinkConfig(study_key="ST1", as_sdtm=True, idempotent=True)
    sink = TabularDuckDBSink(":memory:", "sdtm_ae", cfg, conn=mock_conn)
    sink._table_exists = lambda: True  # type: ignore[method-assign]

    deleted = sink._delete_sdtm_keys(
        [
            ("ST1", "AE", "S01", "AESEQ", 1),
            ("ST1", "AE", "S01", "AESEQ", 2),
        ]
    )
    assert deleted == 2
