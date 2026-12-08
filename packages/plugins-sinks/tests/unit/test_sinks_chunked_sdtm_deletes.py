"""Unit tests for chunked grouped parameterized SDTM deletes in Snowflake sink."""

from __future__ import annotations

import re
import sqlite3
from typing import Any
from unittest.mock import MagicMock

import pytest

from imednet_sinks.warehouse import _SnowflakeSinkCoreMixin


class _SqliteBackedSnowflakeCursor:
    """Minimal cursor executing Snowflake-style %s DELETE queries against an in-memory SQLite DB."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self.calls: list[tuple[str, list[Any]]] = []
        self.rowcount: int = 0

    def execute(self, sql: str, params: Any = None) -> None:
        p_list = list(params or [])
        self.calls.append((sql, p_list))
        sqlite_q = re.sub(r'"[^"]+"\."[^"]+"\."([^"]+)"', r'"\1"', sql).replace("%s", "?")
        cur = self._conn.execute(sqlite_q, p_list)
        self._conn.commit()
        self.rowcount = cur.rowcount


@pytest.mark.parametrize(
    ("num_subjects", "seqs_per_subject"),
    [
        (2000, 1),
        (100, 20),
        (1, 2000),
    ],
)
def test_snowflake_delete_sdtm_entries_2000_sequenced_keys_under_10_queries(
    num_subjects: int,
    seqs_per_subject: int,
) -> None:
    """2,000 sequenced SDTM entries execute in <= 10 cur.execute calls within param ceiling."""
    cur = MagicMock()
    entries = [
        {
            "study_id": "ST1",
            "domain": "AE",
            "usubjid": f"SUBJ-{subj_idx:04d}",
            "seq_col": "AESEQ",
            "seq_val": seq_idx,
        }
        for subj_idx in range(num_subjects)
        for seq_idx in range(1, seqs_per_subject + 1)
    ]

    deleted = _SnowflakeSinkCoreMixin._delete_sdtm_entries_on_cursor(
        cur,
        '"DB"."PUBLIC"."SDTM_AE"',
        entries,
    )

    assert deleted == 2000
    assert 1 <= cur.execute.call_count <= 10
    for call in cur.execute.call_args_list:
        sql, params = call.args
        assert sql.startswith('DELETE FROM "DB"."PUBLIC"."SDTM_AE"')
        assert len(params) <= _SnowflakeSinkCoreMixin._SDTM_DELETE_MAX_PARAMS


def test_snowflake_delete_sdtm_entries_2000_dm_keys_under_10_queries() -> None:
    """2,000 DM SDTM entries batch into <= 10 IN(...) cur.execute calls."""
    cur = MagicMock()
    entries = [
        {
            "study_id": "ST1",
            "domain": "DM",
            "usubjid": f"SUBJ-{idx:04d}",
            "seq_col": None,
            "seq_val": None,
        }
        for idx in range(2000)
    ]

    deleted = _SnowflakeSinkCoreMixin._delete_sdtm_entries_on_cursor(
        cur,
        '"DB"."PUBLIC"."SDTM_DM"',
        entries,
    )

    assert deleted == 2000
    assert 1 <= cur.execute.call_count <= 10
    for call in cur.execute.call_args_list:
        sql, params = call.args
        assert '"USUBJID" IN (' in sql
        assert len(params) <= _SnowflakeSinkCoreMixin._SDTM_DELETE_MAX_PARAMS


def test_snowflake_delete_sdtm_entries_identifier_guard_and_null_record_id_semantics() -> None:
    """Enforces _IDENTIFIER_PATTERN, deduplicates mixed batches, and respects only_when_record_id_null."""
    conn = sqlite3.connect(":memory:")
    conn.execute(
        """
        CREATE TABLE "SDTM_MIXED" (
            "STUDYID" TEXT,
            "DOMAIN" TEXT,
            "USUBJID" TEXT,
            "AESEQ" INTEGER,
            "VSSEQ" INTEGER,
            "RECORD_ID" INTEGER
        )
        """
    )
    conn.executemany(
        'INSERT INTO "SDTM_MIXED" VALUES (?, ?, ?, ?, ?, ?)',
        [
            ("ST1", "DM", "S01", None, None, None),
            ("ST1", "DM", "S02", None, None, 100),  # Has RECORD_ID -> preserved when guard=True
            ("ST1", "AE", "S01", 1, None, None),
            ("ST1", "AE", "S01", 2, None, None),
            ("ST1", "AE", "S01", 3, None, 200),  # Has RECORD_ID -> preserved when guard=True
            ("ST1", "VS", "S01", None, 1, None),
            ("ST1", "AE", "S99", 1, None, None),  # Untargeted -> preserved
        ],
    )
    conn.commit()
    cur = _SqliteBackedSnowflakeCursor(conn)

    entries = [
        {"study_id": "ST1", "domain": "dm", "usubjid": "S01", "seq_col": None, "seq_val": None},
        {"study_id": "ST1", "domain": "DM", "usubjid": "S01", "seq_col": None, "seq_val": None},
        {"study_id": "ST1", "domain": "DM", "usubjid": "S02", "seq_col": None, "seq_val": None},
        {"study_id": "ST1", "domain": "AE", "usubjid": "S01", "seq_col": "aeseq", "seq_val": "1"},
        {"study_id": "ST1", "domain": "AE", "usubjid": "S01", "seq_col": "AESEQ", "seq_val": 1},
        {"study_id": "ST1", "domain": "AE", "usubjid": "S01", "seq_col": "AESEQ", "seq_val": 2},
        {"study_id": "ST1", "domain": "AE", "usubjid": "S01", "seq_col": "AESEQ", "seq_val": 3},
        {"study_id": "ST1", "domain": "VS", "usubjid": "S01", "seq_col": "VSSEQ", "seq_val": 1},
        # Invalid seq_col (SQL injection attempt) must be rejected
        {
            "study_id": "ST1",
            "domain": "AE",
            "usubjid": "S99",
            "seq_col": "AESEQ; DROP TABLE SDTM_MIXED--",
            "seq_val": 1,
        },
        # Missing required fields / None seq_val must be skipped
        {"study_id": "", "domain": "AE", "usubjid": "S99", "seq_col": "AESEQ", "seq_val": 1},
        {"study_id": "ST1", "domain": "AE", "usubjid": "S99", "seq_col": "AESEQ", "seq_val": None},
    ]

    processed = _SnowflakeSinkCoreMixin._delete_sdtm_entries_on_cursor(
        cur,
        '"DB"."PUBLIC"."SDTM_MIXED"',
        entries,
        only_when_record_id_null=True,
    )

    # Deduplicated valid entries: 2 DM + 3 AE + 1 VS = 6
    assert processed == 6
    # 3 statements total: 1 for DM, 1 for AE, 1 for VS
    assert len(cur.calls) == 3
    for sql, _params in cur.calls:
        assert 'AND "RECORD_ID" IS NULL' in sql
        assert "DROP TABLE" not in sql

    remaining = conn.execute(
        'SELECT "DOMAIN", "USUBJID", "AESEQ", "RECORD_ID" FROM "SDTM_MIXED" ORDER BY "DOMAIN", "USUBJID"'
    ).fetchall()
    assert remaining == [
        ("AE", "S01", 3, 200),
        ("AE", "S99", 1, None),
        ("DM", "S02", None, 100),
    ]
    conn.close()
