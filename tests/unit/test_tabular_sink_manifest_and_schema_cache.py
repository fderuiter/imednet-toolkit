"""Unit tests for tabular sink manifest hashing gating and per-sink schema caches."""

from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd
import pytest
import sqlalchemy
from sqlalchemy import create_engine

from imednet.constants import MAX_SQLITE_COLUMNS
from imednet.integrations import export as export_mod
from imednet.integrations.export import (
    TabularCSVSink,
    TabularDuckDBSink,
    TabularSinkConfig,
    TabularSQLSink,
)


class _CountingDuckDBConnection:
    """Thin proxy around a real DuckDB connection that counts catalog queries."""

    def __init__(self, inner: duckdb.DuckDBPyConnection) -> None:
        self._inner = inner
        self.table_exists_queries = 0
        self.pragma_table_info_queries = 0
        self.fail_next_insert = False

    def execute(self, query: str, parameters: Any = None) -> Any:
        q_lower = query.lower()
        if "information_schema.tables" in q_lower:
            self.table_exists_queries += 1
        elif "pragma table_info" in q_lower:
            self.pragma_table_info_queries += 1
        elif self.fail_next_insert and q_lower.lstrip().startswith("insert into"):
            self.fail_next_insert = False
            raise RuntimeError("transient duckdb insert failure")
        if parameters is None:
            return self._inner.execute(query)
        return self._inner.execute(query, parameters)

    def register(self, view_name: str, python_object: Any) -> Any:
        return self._inner.register(view_name, python_object)

    def unregister(self, view_name: str) -> Any:
        return self._inner.unregister(view_name)

    def close(self) -> None:
        self._inner.close()


def test_sql_and_csv_sinks_skip_hashing_and_unused_to_csv_when_manifest_unset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SQL and CSV sinks skip sha256 and unused df.to_csv calls when manifest_path is None."""
    sha_calls = 0
    real_sha256 = hashlib.sha256

    def _counting_sha256(*args: Any, **kwargs: Any) -> Any:
        nonlocal sha_calls
        sha_calls += 1
        return real_sha256(*args, **kwargs)

    to_csv_calls = 0
    real_to_csv = pd.DataFrame.to_csv

    def _counting_to_csv(self: pd.DataFrame, *args: Any, **kwargs: Any) -> Any:
        nonlocal to_csv_calls
        to_csv_calls += 1
        return real_to_csv(self, *args, **kwargs)

    monkeypatch.setattr(export_mod.hashlib, "sha256", _counting_sha256)
    monkeypatch.setattr(pd.DataFrame, "to_csv", _counting_to_csv)

    # 1. TabularSQLSink with manifest_path=None
    engine = create_engine(f"sqlite:///{tmp_path / 'sql_no_manifest.sqlite'}")
    try:
        sql_cfg = TabularSinkConfig(study_key="ST1", mask_phi=False, manifest_path=None)
        with TabularSQLSink("records_tbl", engine, sql_cfg) as sink:
            assert sink.write_batch([{"recordId": 1, "HR": 70}], batch_id="b0") == 1
            assert sink.write_batch([{"recordId": 2, "HR": 75}], batch_id="b1") == 1
        assert sha_calls == 0
        assert to_csv_calls == 0
        out_df = pd.read_sql_query('SELECT * FROM "records_tbl" ORDER BY "recordId"', engine)
        assert list(out_df["recordId"]) == [1, 2]
    finally:
        engine.dispose()

    # 2. TabularCSVSink staged branch (incremental + idempotent, manifest_path=None)
    staged_csv = tmp_path / "staged.csv"
    staged_cfg = TabularSinkConfig(
        study_key="ST1",
        mask_phi=False,
        incremental=True,
        idempotent=True,
        manifest_path=None,
    )
    with TabularCSVSink(str(staged_csv), staged_cfg) as csv_sink:
        assert csv_sink.write_batch([{"recordId": 1, "HR": 70}], batch_id="s0") == 1
        assert csv_sink.write_batch([{"recordId": 2, "HR": 75}], batch_id="s1") == 1
        assert sha_calls == 0
        assert to_csv_calls == 0
        csv_sink.flush()
    assert sha_calls == 0
    assert to_csv_calls >= 1
    with open(staged_csv, encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    assert [r["recordId"] for r in rows] == ["1", "2"]

    # 3. TabularCSVSink direct-write branches (write_fresh, append, column expansion, empty existing)
    direct_csv = tmp_path / "direct.csv"
    direct_cfg = TabularSinkConfig(
        study_key="ST1",
        mask_phi=False,
        incremental=False,
        idempotent=True,
        manifest_path=None,
    )
    with TabularCSVSink(str(direct_csv), direct_cfg) as csv_sink:
        assert csv_sink.write_batch([{"recordId": 1, "HR": 70}], batch_id="d0") == 1
        assert csv_sink.write_batch([{"recordId": 2, "HR": 72}], batch_id="d1") == 1
        assert csv_sink.write_batch([{"recordId": 3, "HR": 74, "TEMP": 36.7}], batch_id="d2") == 1
    assert sha_calls == 0
    with open(direct_csv, encoding="utf-8", newline="") as f:
        direct_rows = list(csv.DictReader(f))
    assert [r["recordId"] for r in direct_rows] == ["1", "2", "3"]
    assert direct_rows[2]["TEMP"] == "36.7"


def test_sql_and_csv_sinks_preserve_exact_manifest_jsonl_and_sha256_when_configured(
    tmp_path: Path,
) -> None:
    """SQL and CSV sinks write exact JSONL manifest rows and SHA-256 checksums when configured."""
    # 1. TabularSQLSink manifest
    sql_manifest = tmp_path / "sql_manifest.jsonl"
    engine = create_engine(f"sqlite:///{tmp_path / 'sql_manifest.sqlite'}")
    try:
        sql_cfg = TabularSinkConfig(
            study_key="ST1",
            mask_phi=False,
            manifest_path=str(sql_manifest),
        )
        batch0 = [{"recordId": 1, "HR": 70}]
        batch1 = [{"recordId": 2, "HR": 75}]
        with TabularSQLSink("vitals", engine, sql_cfg) as sink:
            sink.write_batch(batch0, batch_id="sql-0")
            sink.write_batch(batch1, batch_id="sql-1")
    finally:
        engine.dispose()

    sql_entries = [
        json.loads(line) for line in sql_manifest.read_text(encoding="utf-8").splitlines()
    ]
    assert len(sql_entries) == 2
    expected_sql_0 = hashlib.sha256(
        pd.DataFrame(batch0).to_csv(index=False).encode("utf-8")
    ).hexdigest()
    expected_sql_1 = hashlib.sha256(
        pd.DataFrame(batch1).to_csv(index=False).encode("utf-8")
    ).hexdigest()
    assert sql_entries[0]["batch_id"] == "sql-0"
    assert sql_entries[0]["destination"] == "vitals"
    assert sql_entries[0]["row_count"] == 1
    assert sql_entries[0]["checksum"] == expected_sql_0
    assert sql_entries[1]["batch_id"] == "sql-1"
    assert sql_entries[1]["checksum"] == expected_sql_1

    # 2. TabularCSVSink staged branch manifest
    staged_csv = tmp_path / "staged_m.csv"
    staged_manifest = tmp_path / "staged_manifest.jsonl"
    staged_cfg = TabularSinkConfig(
        study_key="ST1",
        mask_phi=False,
        incremental=True,
        idempotent=True,
        manifest_path=str(staged_manifest),
    )
    with TabularCSVSink(str(staged_csv), staged_cfg) as csv_sink:
        csv_sink.write_batch(batch0, batch_id="stg-0")
        csv_sink.write_batch(batch1, batch_id="stg-1")
        csv_sink.flush()

    staged_entries = [
        json.loads(line) for line in staged_manifest.read_text(encoding="utf-8").splitlines()
    ]
    assert len(staged_entries) == 2
    assert (
        staged_entries[0]["checksum"]
        == hashlib.sha256(
            pd.DataFrame(batch0).to_csv(index=False, header=True).encode("utf-8")
        ).hexdigest()
    )
    assert (
        staged_entries[1]["checksum"]
        == hashlib.sha256(
            pd.DataFrame(batch1).to_csv(index=False, header=False).encode("utf-8")
        ).hexdigest()
    )

    # 3. TabularCSVSink direct-write branches manifest
    direct_csv = tmp_path / "direct_m.csv"
    direct_manifest = tmp_path / "direct_manifest.jsonl"
    direct_cfg = TabularSinkConfig(
        study_key="ST1",
        mask_phi=False,
        incremental=False,
        idempotent=True,
        manifest_path=str(direct_manifest),
    )
    batch2 = [{"recordId": 3, "HR": 80, "TEMP": 36.5}]
    with TabularCSVSink(str(direct_csv), direct_cfg) as csv_sink:
        csv_sink.write_batch(batch0, batch_id="dir-0")
        csv_sink.write_batch(batch1, batch_id="dir-1")
        csv_sink.write_batch(batch2, batch_id="dir-2")

    direct_entries = [
        json.loads(line) for line in direct_manifest.read_text(encoding="utf-8").splitlines()
    ]
    assert len(direct_entries) == 3
    assert (
        direct_entries[0]["checksum"]
        == hashlib.sha256(
            pd.DataFrame(batch0).to_csv(index=False, header=True).encode("utf-8")
        ).hexdigest()
    )
    assert (
        direct_entries[1]["checksum"]
        == hashlib.sha256(
            pd.DataFrame(batch1).to_csv(index=False, header=False).encode("utf-8")
        ).hexdigest()
    )
    assert (
        direct_entries[2]["checksum"]
        == hashlib.sha256(
            pd.DataFrame(batch2)
            .reindex(columns=["recordId", "HR", "TEMP"])
            .to_csv(index=False, header=False)
            .encode("utf-8")
        ).hexdigest()
    )


def test_tabular_sql_sink_caches_schema_across_steady_state_batches_and_deletes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Steady-state TabularSQLSink writes avoid repeated sqlalchemy.inspect calls."""
    engine = create_engine(f"sqlite:///{tmp_path / 'sql_cache.sqlite'}")
    inspect_calls = 0
    real_inspect = sqlalchemy.inspect

    def _counting_inspect(*args: Any, **kwargs: Any) -> Any:
        nonlocal inspect_calls
        if args and args[0] is engine:
            inspect_calls += 1
        return real_inspect(*args, **kwargs)

    monkeypatch.setattr(sqlalchemy, "inspect", _counting_inspect)
    try:
        # Non-incremental replace -> batch 1 populates cache directly, batches 2..5 hit cache
        cfg_full = TabularSinkConfig(study_key="ST1", mask_phi=False, idempotent=True)
        with TabularSQLSink("vitals", engine, cfg_full) as sink:
            for idx in range(5):
                sink.write_batch([{"recordId": idx + 1, "HR": 70 + idx}], batch_id=f"f{idx}")
            # SQLite replace on non-split table inspects once inside _to_sql_with_chunking
            # (to drop stale _part* tables) and zero times in TabularSQLSink steady-state appends.
            assert inspect_calls <= 1
        assert sink._schema_cache_loaded is False

        # Incremental idempotent run against existing table with deletes: 1 inspect total
        inspect_calls = 0
        cfg_inc = TabularSinkConfig(
            study_key="ST1",
            mask_phi=False,
            incremental=True,
            idempotent=True,
        )
        with TabularSQLSink("vitals", engine, cfg_inc) as inc_sink:
            for idx in range(5):
                inc_sink.write_batch(
                    [{"recordId": idx + 1, "HR": 80 + idx}],
                    batch_id=f"i{idx}",
                )
            assert inspect_calls == 1

        out_df = pd.read_sql_query('SELECT * FROM "vitals" ORDER BY "recordId"', engine)
        assert list(out_df["HR"]) == [80, 81, 82, 83, 84]
    finally:
        engine.dispose()


def test_tabular_sql_sink_schema_evolution_wide_part_split_and_retry_invalidation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SQL sink keeps cached schemas consistent across ALTER TABLE, wide splits, and retries."""
    engine = create_engine(f"sqlite:///{tmp_path / 'sql_evolve_cache.sqlite'}")
    inspect_calls = 0
    real_inspect = sqlalchemy.inspect

    def _counting_inspect(*args: Any, **kwargs: Any) -> Any:
        nonlocal inspect_calls
        if args and args[0] is engine:
            inspect_calls += 1
        return real_inspect(*args, **kwargs)

    monkeypatch.setattr(sqlalchemy, "inspect", _counting_inspect)
    try:
        # 1. ALTER TABLE ADD COLUMN updates cache in place without re-inspecting
        cfg = TabularSinkConfig(study_key="ST1", mask_phi=False, idempotent=True)
        with TabularSQLSink("evolve_tbl", engine, cfg) as sink:
            sink.write_batch([{"recordId": 1, "HR": 70}], batch_id="e0")
            inspect_after_b0 = inspect_calls
            sink.write_batch([{"recordId": 2, "HR": 72, "TEMP": 36.8}], batch_id="e1")
            sink.write_batch([{"recordId": 3, "HR": 74, "TEMP": 36.9}], batch_id="e2")
            assert inspect_calls == inspect_after_b0

        evolve_df = pd.read_sql_query('SELECT * FROM "evolve_tbl" ORDER BY "recordId"', engine)
        assert list(evolve_df["recordId"]) == [1, 2, 3]
        assert list(evolve_df["TEMP"].dropna()) == [pytest.approx(36.8), pytest.approx(36.9)]

        # 2. Wide SQLite _part* split migration and steady-state part appends
        wide_cfg = TabularSinkConfig(study_key="ST1", mask_phi=False, idempotent=True)
        base_cols = {f"C{i}": i for i in range(MAX_SQLITE_COLUMNS - 2)}
        with TabularSQLSink("wide_tbl", engine, wide_cfg) as wide_sink:
            wide_sink.write_batch([{"recordId": 1, **base_cols}], batch_id="w0")
            # Exceed MAX_SQLITE_COLUMNS on batch 2 -> triggers split migration to _part1/_part2
            extra_cols = {f"E{i}": i for i in range(5)}
            wide_sink.write_batch([{"recordId": 2, **base_cols, **extra_cols}], batch_id="w1")
            assert len(wide_sink._part_entries) >= 2
            inspect_after_split = inspect_calls

            # Batch 3 steady-state append to existing _part* tables -> 0 inspections
            wide_sink.write_batch([{"recordId": 3, **base_cols, **extra_cols}], batch_id="w2")
            assert inspect_calls == inspect_after_split

            # Batch 4 adds another column to _part2 -> 0 inspections, cache updated in place
            wide_sink.write_batch(
                [{"recordId": 4, **base_cols, **extra_cols, "E_NEW": 99}],
                batch_id="w3",
            )
            assert inspect_calls == inspect_after_split

        part1_df = pd.read_sql_query(
            'SELECT "recordId" FROM "wide_tbl_part1" ORDER BY "recordId"', engine
        )
        assert list(part1_df["recordId"]) == [1, 2, 3, 4]
        part2_cols = {c["name"] for c in real_inspect(engine).get_columns("wide_tbl_part2")}
        assert "E_NEW" in part2_cols

        # 3. Retry invalidates cached schema after a transient failure
        retry_cfg = TabularSinkConfig(
            study_key="ST1",
            mask_phi=False,
            idempotent=True,
            max_retries=1,
            retry_backoff=0.0,
        )
        real_to_sql = export_mod._to_sql_with_chunking
        failed_once = False

        def _flaky_to_sql(*args: Any, **kwargs: Any) -> None:
            nonlocal failed_once
            if kwargs.get("if_exists") == "append" and not failed_once:
                failed_once = True
                raise RuntimeError("transient sql write failure")
            real_to_sql(*args, **kwargs)

        monkeypatch.setattr(export_mod, "_to_sql_with_chunking", _flaky_to_sql)
        with TabularSQLSink("retry_tbl", engine, retry_cfg) as retry_sink:
            retry_sink.write_batch([{"recordId": 1, "HR": 70}], batch_id="r0")
            inspect_before_retry = inspect_calls
            retry_sink.write_batch([{"recordId": 2, "HR": 75}], batch_id="r1")
            assert failed_once is True
            # Retry invalidated cache and re-inspected live database metadata once
            assert inspect_calls == inspect_before_retry + 1

        retry_df = pd.read_sql_query('SELECT * FROM "retry_tbl" ORDER BY "recordId"', engine)
        assert list(retry_df["recordId"]) == [1, 2]
    finally:
        engine.dispose()


def test_tabular_duckdb_sink_caches_schema_evolves_types_and_invalidates_on_retry_flush_close() -> (
    None
):
    """DuckDB sink caches existence and table_info, evolves types in place, and invalidates safely."""
    raw_conn = duckdb.connect(":memory:", config={"threads": "1"})
    proxy = _CountingDuckDBConnection(raw_conn)
    try:
        # 1. Steady-state non-incremental 5-batch write
        cfg = TabularSinkConfig(study_key="ST1", mask_phi=False, idempotent=True)
        sink = TabularDuckDBSink(":memory:", "vitals", cfg, conn=proxy)
        for idx in range(5):
            sink.write_batch([{"recordId": idx + 1, "VAL": 10 + idx}], batch_id=f"d{idx}")
        assert proxy.table_exists_queries == 0
        assert proxy.pragma_table_info_queries == 1

        # 2. Schema evolution: new column + int64 -> float64 type widening without extra PRAGMA queries
        sink.write_batch([{"recordId": 6, "VAL": 15.5, "NOTE": "widened"}], batch_id="d5")
        sink.write_batch([{"recordId": 7, "VAL": 16.25, "NOTE": "steady"}], batch_id="d6")
        assert proxy.table_exists_queries == 0
        assert proxy.pragma_table_info_queries == 1

        col_types = {
            row[1]: row[2] for row in raw_conn.execute("PRAGMA table_info('vitals')").fetchall()
        }
        assert col_types["VAL"] == "DOUBLE"
        assert col_types["NOTE"] == "VARCHAR"

        # 3. Retry invalidation after transient INSERT failure
        retry_cfg = TabularSinkConfig(
            study_key="ST1",
            mask_phi=False,
            incremental=True,
            idempotent=True,
            max_retries=1,
            retry_backoff=0.0,
        )
        inc_sink = TabularDuckDBSink(":memory:", "vitals", retry_cfg, conn=proxy)
        proxy.table_exists_queries = 0
        proxy.pragma_table_info_queries = 0

        # Steady-state incremental batches with recordId deletes: 1 exists + 1 pragma total
        inc_sink.write_batch([{"recordId": 1, "VAL": 100.5, "NOTE": "u1"}], batch_id="inc0")
        inc_sink.write_batch([{"recordId": 2, "VAL": 200.5, "NOTE": "u2"}], batch_id="inc1")
        inc_sink.write_batch([{"recordId": 3, "VAL": 300.5, "NOTE": "u3"}], batch_id="inc2")
        assert proxy.table_exists_queries == 1
        assert proxy.pragma_table_info_queries == 1

        # Fail next insert -> cache invalidated before retry -> re-queries once on retry
        proxy.fail_next_insert = True
        inc_sink.write_batch([{"recordId": 4, "VAL": 400.5, "NOTE": "u4"}], batch_id="inc3")
        assert proxy.fail_next_insert is False
        assert proxy.table_exists_queries == 2
        assert proxy.pragma_table_info_queries == 2

        rows = raw_conn.execute(
            'SELECT "recordId", "VAL" FROM "vitals" WHERE "recordId" IN (1, 4, 6) ORDER BY "recordId"'
        ).fetchall()
        assert rows == [(1, 100.5), (4, 400.5), (6, 15.5)]

        # 4. close() clears cached schema
        inc_sink.close()
        assert inc_sink._cached_table_exists is None
        assert inc_sink._cached_table_info is None

        # 5. flush() empty-table replacement invalidates cached schema
        empty_sink = TabularDuckDBSink(
            ":memory:",
            "vitals",
            TabularSinkConfig(study_key="ST1", mask_phi=False, idempotent=True),
            conn=proxy,
        )
        assert empty_sink._table_exists() is True
        assert empty_sink._cached_table_exists is True
        empty_sink.flush()
        assert empty_sink._cached_table_exists is None
        assert empty_sink._cached_table_info is None
        assert raw_conn.execute('SELECT COUNT(*) FROM "vitals"').fetchone() == (0,)
    finally:
        raw_conn.close()
