"""Unit tests for consolidated multi-domain watermark seeding across Snowflake, Neo4j, and MongoDB."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from test_sinks_domain_watermarks_and_dm_voids import (
    _build_fake_neo4j,
    _InMemoryNeo4jStore,
    _SQLiteSnowflakeEmulator,
)

import imednet_sinks.document as doc_mod
import imednet_sinks.graph as graph_mod
import imednet_sinks.warehouse as wh_mod
from imednet.models.records import Record
from imednet.spi.sinks import get_or_create_sdtm_lineage_session
from imednet_sinks.document import (
    AsyncMongoDbExportSink,
    MongoDbExportSink,
    MongoDbSinkConfig,
)
from imednet_sinks.graph import (
    AsyncNeo4jExportSink,
    Neo4jExportSink,
    Neo4jSinkConfig,
)
from imednet_sinks.warehouse import (
    AsyncSnowflakeExportSink,
    SnowflakeExportSink,
    SnowflakeSinkConfig,
)


def _make_record(
    *,
    record_id: int,
    study_key: str,
    subject_key: str,
    form_id: int,
    form_key: str,
    record_data: dict[str, Any],
) -> Record:
    ts = datetime(2026, 8, 1, 10, 0, tzinfo=UTC)
    return Record(
        record_id=record_id,
        study_key=study_key,
        subject_key=subject_key,
        visit_id=1,
        form_id=form_id,
        form_key=form_key,
        deleted=False,
        date_created=ts,
        date_modified=ts,
        record_data=record_data,
    )


def _multi_domain_records(study_key: str) -> list[Record]:
    return [
        _make_record(
            record_id=101,
            study_key=study_key,
            subject_key="SUBJ-01",
            form_id=1,
            form_key="AE",
            record_data={"AETERM": "Headache"},
        ),
        _make_record(
            record_id=102,
            study_key=study_key,
            subject_key="SUBJ-01",
            form_id=2,
            form_key="VS",
            record_data={"VSTESTCD": "SYSBP", "VSORRES": "120"},
        ),
        _make_record(
            record_id=103,
            study_key=study_key,
            subject_key="SUBJ-02",
            form_id=3,
            form_key="LB",
            record_data={"LBTESTCD": "ALT", "LBORRES": "22"},
        ),
    ]


class _AsyncCursor:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def __aiter__(self) -> Any:
        async def _gen() -> Any:
            for row in self._rows:
                yield row

        return _gen()


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("dict_rows", [False, True])
def test_snowflake_multidomain_watermark_seeding_single_query(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    is_async: bool,
    dict_rows: bool,
) -> None:
    """Sync & async Snowflake seed multiple domains in one query for both tuple and dict rows."""
    sf_emu = _SQLiteSnowflakeEmulator(dict_rows=dict_rows)
    sf_emu.conn.execute(
        'CREATE TABLE "SDTM_ALL" ('
        '"STUDYID" TEXT, "DOMAIN" TEXT, "USUBJID" TEXT, '
        '"AESEQ" INTEGER, "VSSEQ" INTEGER, "LBSEQ" INTEGER)'
    )
    sf_emu.conn.executemany(
        'INSERT INTO "SDTM_ALL" ("STUDYID", "DOMAIN", "USUBJID", "AESEQ", "VSSEQ", "LBSEQ") '
        "VALUES (?, ?, ?, ?, ?, ?)",
        [
            ("S_SF", "AE", "SUBJ-01", 2, None, None),
            ("S_SF", "AE", "SUBJ-01", 4, None, None),
            ("S_SF", "VS", "SUBJ-01", None, 3, None),
            ("S_SF", "LB", "SUBJ-02", None, None, 5),
            ("OTHER", "AE", "SUBJ-01", 99, None, None),
        ],
    )
    sf_emu.conn.commit()

    sf_mod = MagicMock()
    sf_mod.connect.return_value = sf_emu
    monkeypatch.setattr(
        wh_mod,
        "_require_optional_dep",
        lambda pkg, _ex: (
            sf_mod if pkg == "snowflake.connector" else (pq if "parquet" in pkg else pa)
        ),
    )

    cfg = SnowflakeSinkConfig(
        study_key="S_SF",
        account="acct",
        user="usr",
        password="pwd",  # pragma: allowlist secret
        database="CLINICAL",
        schema="SDTM",
        warehouse="WH",
        stage="STG",
        table="SDTM_ALL",
        as_sdtm=True,
        incremental=True,
        local_staging_dir=tmp_path / f"sf_{is_async}_{dict_rows}",
    )
    batch = _multi_domain_records("S_SF")

    if not is_async:
        with SnowflakeExportSink(cfg) as sink:
            sink.write_batch(batch, batch_id="b1")
            watermark_queries = [
                q for q in sf_emu.executed_sql if 'SELECT "USUBJID",' in q and "MAX(" in q
            ]
            assert len(watermark_queries) == 1
            assert 'CASE WHEN "DOMAIN" = %s' in watermark_queries[0]
            assert '"DOMAIN" IN (%s, %s, %s)' in watermark_queries[0]
            # Second batch for same domains must not re-query watermarks
            sink.write_batch(batch, batch_id="b2")
            watermark_queries_after = [
                q for q in sf_emu.executed_sql if 'SELECT "USUBJID",' in q and "MAX(" in q
            ]
            assert len(watermark_queries_after) == 1
    else:

        async def _run() -> None:
            async with AsyncSnowflakeExportSink(cfg) as sink:
                await sink.write_batch(batch, batch_id="b1")
                watermark_queries = [
                    q for q in sf_emu.executed_sql if 'SELECT "USUBJID",' in q and "MAX(" in q
                ]
                assert len(watermark_queries) == 1
                assert 'CASE WHEN "DOMAIN" = %s' in watermark_queries[0]
                assert '"DOMAIN" IN (%s, %s, %s)' in watermark_queries[0]

        asyncio.run(_run())

    df = sf_emu.read_table_df("SDTM_ALL")
    ae_seqs = sorted(int(v) for v in df[df["DOMAIN"] == "AE"]["AESEQ"].dropna().tolist())
    vs_seqs = sorted(int(v) for v in df[df["DOMAIN"] == "VS"]["VSSEQ"].dropna().tolist())
    lb_seqs = sorted(int(v) for v in df[df["DOMAIN"] == "LB"]["LBSEQ"].dropna().tolist())
    assert 5 in ae_seqs
    assert 4 in vs_seqs
    assert 6 in lb_seqs


@pytest.mark.parametrize("dict_rows", [False, True])
def test_snowflake_multidomain_watermark_seeding_without_domain_column(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dict_rows: bool,
) -> None:
    """Snowflake uses direct MAX(<dom>SEQ) projections when the table has no DOMAIN column."""
    sf_emu = _SQLiteSnowflakeEmulator(dict_rows=dict_rows)
    sf_emu.conn.execute(
        'CREATE TABLE "SDTM_NODOM" ("STUDYID" TEXT, "USUBJID" TEXT, "AESEQ" INTEGER, "VSSEQ" INTEGER)'
    )
    sf_emu.conn.executemany(
        'INSERT INTO "SDTM_NODOM" ("STUDYID", "USUBJID", "AESEQ", "VSSEQ") VALUES (?, ?, ?, ?)',
        [
            ("S_NODOM", "SUBJ-01", 3, None),
            ("S_NODOM", "SUBJ-01", None, 7),
            ("S_NODOM", "SUBJ-02", 2, 1),
        ],
    )
    sf_emu.conn.commit()

    sf_mod = MagicMock()
    sf_mod.connect.return_value = sf_emu
    monkeypatch.setattr(
        wh_mod,
        "_require_optional_dep",
        lambda pkg, _ex: (
            sf_mod if pkg == "snowflake.connector" else (pq if "parquet" in pkg else pa)
        ),
    )

    cfg = SnowflakeSinkConfig(
        study_key="S_NODOM",
        account="acct",
        user="usr",
        password="pwd",  # pragma: allowlist secret
        database="CLINICAL",
        schema="SDTM",
        warehouse="WH",
        stage="STG",
        table="SDTM_NODOM",
        as_sdtm=True,
        incremental=True,
        local_staging_dir=tmp_path / f"sf_nodom_{dict_rows}",
    )
    batch = _multi_domain_records("S_NODOM")[:2]  # AE and VS

    with SnowflakeExportSink(cfg) as sink:
        sink._seed_target_watermarks_sync(batch)
        session_obj = get_or_create_sdtm_lineage_session(sink)
        assert session_obj.domain_seq_counters["AE"] == {"SUBJ-01": 3, "SUBJ-02": 2}
        assert session_obj.domain_seq_counters["VS"] == {"SUBJ-01": 7, "SUBJ-02": 1}

    watermark_queries = [q for q in sf_emu.executed_sql if 'SELECT "USUBJID",' in q and "MAX(" in q]
    assert len(watermark_queries) == 1
    assert "CASE WHEN" not in watermark_queries[0]
    assert '"DOMAIN" IN' not in watermark_queries[0]
    assert 'MAX("AESEQ") AS "AESEQ"' in watermark_queries[0]
    assert 'MAX("VSSEQ") AS "VSSEQ"' in watermark_queries[0]


def test_snowflake_single_domain_compatibility_chunking_and_row_filtering(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Snowflake preserves single-domain SQL, chunks large domain lists, and ignores invalid values."""
    sf_emu = _SQLiteSnowflakeEmulator(dict_rows=False)
    sf_emu.conn.execute(
        'CREATE TABLE "SDTM_MIX" ('
        '"STUDYID" TEXT, "DOMAIN" TEXT, "USUBJID" TEXT, '
        '"AESEQ" INTEGER, "VSSEQ" INTEGER, "LBSEQ" INTEGER)'
    )
    sf_emu.conn.executemany(
        'INSERT INTO "SDTM_MIX" ("STUDYID", "DOMAIN", "USUBJID", "AESEQ", "VSSEQ", "LBSEQ") '
        "VALUES (?, ?, ?, ?, ?, ?)",
        [
            ("S_MIX", "AE", "SUBJ-01", 2, None, None),
            ("S_MIX", "VS", "SUBJ-01", None, 4, None),
            ("S_MIX", "LB", "SUBJ-02", None, None, 6),
        ],
    )
    sf_emu.conn.commit()

    sf_mod = MagicMock()
    sf_mod.connect.return_value = sf_emu
    monkeypatch.setattr(
        wh_mod,
        "_require_optional_dep",
        lambda pkg, _ex: (
            sf_mod if pkg == "snowflake.connector" else (pq if "parquet" in pkg else pa)
        ),
    )

    cfg = SnowflakeSinkConfig(
        study_key="S_MIX",
        account="acct",
        user="usr",
        password="pwd",  # pragma: allowlist secret
        database="CLINICAL",
        schema="SDTM",
        warehouse="WH",
        stage="STG",
        table="SDTM_MIX",
        as_sdtm=True,
        incremental=True,
        local_staging_dir=tmp_path / "sf_mix",
    )

    # 1. Single-domain query shape unchanged
    with SnowflakeExportSink(cfg) as sink_single:
        sink_single._seed_target_watermarks_sync(_multi_domain_records("S_MIX")[:1])
    single_qs = [q for q in sf_emu.executed_sql if 'SELECT "USUBJID",' in q and "MAX(" in q]
    assert len(single_qs) == 1
    assert single_qs[0] == (
        'SELECT "USUBJID", MAX("AESEQ") FROM "CLINICAL"."SDTM"."SDTM_MIX" '
        'WHERE "AESEQ" IS NOT NULL AND "USUBJID" IS NOT NULL '
        'AND "STUDYID" = %s AND "DOMAIN" = %s GROUP BY "USUBJID"'
    )

    # 2. Chunking 3 domains with chunk size 2 issues 2 queries
    sf_emu.executed_sql.clear()
    monkeypatch.setattr(wh_mod, "_WATERMARK_SEED_DOMAIN_CHUNK_SIZE", 2)
    with SnowflakeExportSink(cfg) as sink_chunked:
        sink_chunked._seed_target_watermarks_sync(_multi_domain_records("S_MIX"))
        session_obj = get_or_create_sdtm_lineage_session(sink_chunked)
        assert session_obj.domain_seq_counters["AE"] == {"SUBJ-01": 2}
        assert session_obj.domain_seq_counters["VS"] == {"SUBJ-01": 4}
        assert session_obj.domain_seq_counters["LB"] == {"SUBJ-02": 6}
    chunked_qs = [q for q in sf_emu.executed_sql if 'SELECT "USUBJID",' in q and "MAX(" in q]
    assert len(chunked_qs) == 2

    # 3. Row parser ignores null, bool, non-positive, non-numeric, and mock values
    seeded_map: dict[str, dict[str, int]] = {}
    wh_mod._SnowflakeSinkCoreMixin._extract_snowflake_watermark_rows(
        [
            ("SUBJ-1", 5, 0),
            ("SUBJ-1", True, -2),
            ("SUBJ-2", "bad", "7"),
            ("", 9, 9),
            (None, 9, 9),
            {"usubjid": "SUBJ-3", "aeseq": 4, "vsseq": None},
            {"USUBJID": MagicMock(), "AESEQ": 8, "VSSEQ": MagicMock()},
        ],
        [("AE", "AESEQ"), ("VS", "VSSEQ")],
        seeded_map,
    )
    assert seeded_map == {
        "AE": {"SUBJ-1": 5, "SUBJ-3": 4},
        "VS": {"SUBJ-2": 7},
    }


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("non_mapping_rows", [False, True])
def test_neo4j_multidomain_watermark_seeding_single_query(
    monkeypatch: pytest.MonkeyPatch,
    is_async: bool,
    non_mapping_rows: bool,
) -> None:
    """Sync & async Neo4j seed multiple domains in one Cypher query with zero thread offloading."""
    store = _InMemoryNeo4jStore(non_mapping_rows=non_mapping_rows)
    store.nodes.extend(
        [
            ({"Record"}, {"STUDYID": "S_NEO", "DOMAIN": "AE", "USUBJID": "SUBJ-01", "AESEQ": 3}),
            ({"Record"}, {"STUDYID": "S_NEO", "DOMAIN": "VS", "USUBJID": "SUBJ-01", "VSSEQ": 6}),
            ({"Record"}, {"STUDYID": "S_NEO", "DOMAIN": "LB", "USUBJID": "SUBJ-02", "LBSEQ": 2}),
        ]
    )
    neo4j_mod = _build_fake_neo4j(store, sync_iter_async_result=False)
    monkeypatch.setattr(graph_mod, "_require_optional_dep", lambda *_: neo4j_mod)

    cfg = Neo4jSinkConfig(
        study_key="S_NEO",
        uri="bolt://localhost:7687",
        auth=("neo4j", "pwd"),  # pragma: allowlist secret
        as_sdtm=True,
        incremental=True,
    )
    batch = _multi_domain_records("S_NEO")

    if not is_async:
        with Neo4jExportSink(cfg) as sink:
            sink.write_batch(batch, batch_id="b1")
    else:
        to_thread_calls: list[Any] = []

        async def _forbid_to_thread(*args: Any, **kwargs: Any) -> Any:
            to_thread_calls.append((args, kwargs))
            raise AssertionError("AsyncNeo4jExportSink must not offload to asyncio.to_thread")

        monkeypatch.setattr(asyncio, "to_thread", _forbid_to_thread)

        async def _run() -> None:
            async with AsyncNeo4jExportSink(cfg) as sink:
                await sink.write_batch(batch, batch_id="b1")

        asyncio.run(_run())
        assert to_thread_calls == []

    wm_queries = [q for q in store.queries if "AS max_seq" in q]
    assert len(wm_queries) == 1
    assert "r.DOMAIN IN $domains" in wm_queries[0]
    assert "CASE r.DOMAIN" in wm_queries[0]
    assert "WHEN 'AE' THEN r.AESEQ" in wm_queries[0]
    assert "WHEN 'VS' THEN r.VSSEQ" in wm_queries[0]
    assert "WHEN 'LB' THEN r.LBSEQ" in wm_queries[0]

    ae_seqs = sorted(int(p["AESEQ"]) for _, p in store.nodes if p.get("DOMAIN") == "AE")
    vs_seqs = sorted(int(p["VSSEQ"]) for _, p in store.nodes if p.get("DOMAIN") == "VS")
    lb_seqs = sorted(int(p["LBSEQ"]) for _, p in store.nodes if p.get("DOMAIN") == "LB")
    assert ae_seqs == [3, 4]
    assert vs_seqs == [6, 7]
    assert lb_seqs == [2, 3]


def test_neo4j_single_domain_compatibility_sequence_rows_and_chunking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Neo4j retains single-domain Cypher, parses tuple rows, and chunks large domain lists."""
    store = _InMemoryNeo4jStore()
    store.nodes.extend(
        [
            ({"Record"}, {"STUDYID": "S_N2", "DOMAIN": "AE", "USUBJID": "SUBJ-01", "AESEQ": 2}),
            ({"Record"}, {"STUDYID": "S_N2", "DOMAIN": "VS", "USUBJID": "SUBJ-01", "VSSEQ": 5}),
            ({"Record"}, {"STUDYID": "S_N2", "DOMAIN": "LB", "USUBJID": "SUBJ-02", "LBSEQ": 4}),
        ]
    )
    neo4j_mod = _build_fake_neo4j(store)
    monkeypatch.setattr(graph_mod, "_require_optional_dep", lambda *_: neo4j_mod)

    cfg = Neo4jSinkConfig(
        study_key="S_N2",
        uri="bolt://localhost:7687",
        auth=("neo4j", "pwd"),  # pragma: allowlist secret
        as_sdtm=True,
        incremental=True,
    )

    # 1. Single-domain Cypher shape unchanged
    with Neo4jExportSink(cfg) as sink_single:
        sink_single._seed_target_watermarks_sync(
            _multi_domain_records("S_N2")[:1], sink_single._driver
        )
    wm_qs = [q for q in store.queries if "AS max_seq" in q]
    assert len(wm_qs) == 1
    assert wm_qs[0] == (
        "MATCH (r:Record {STUDYID: $study_key, DOMAIN: $domain})\n"
        "WHERE r.USUBJID IS NOT NULL AND r.AESEQ IS NOT NULL\n"
        "RETURN r.USUBJID AS usubjid, max(r.AESEQ) AS max_seq\n"
    )

    # 2. Chunking 3 domains with chunk size 2 issues 2 queries
    store.queries.clear()
    monkeypatch.setattr(graph_mod, "_WATERMARK_SEED_DOMAIN_CHUNK_SIZE", 2)
    with Neo4jExportSink(cfg) as sink_chunked:
        sink_chunked._seed_target_watermarks_sync(
            _multi_domain_records("S_N2"), sink_chunked._driver
        )
        session_obj = get_or_create_sdtm_lineage_session(sink_chunked)
        assert session_obj.domain_seq_counters["AE"] == {"SUBJ-01": 2}
        assert session_obj.domain_seq_counters["VS"] == {"SUBJ-01": 5}
        assert session_obj.domain_seq_counters["LB"] == {"SUBJ-02": 4}
    assert len([q for q in store.queries if "AS max_seq" in q]) == 2

    # 3. Sequence/tuple rows and invalid values
    seeded_map: dict[str, dict[str, int]] = {}
    for row in [
        ("AE", "SUBJ-1", 8),
        ("VS", "SUBJ-1", 0),
        ("VS", "SUBJ-2", True),
        ("VS", "SUBJ-2", "bad"),
        ("LB", "SUBJ-2", 3),
        ("OTHER", "SUBJ-2", 9),
    ]:
        graph_mod._Neo4jSinkCoreMixin._extract_seeded_seq_from_multi_neo4j_record(
            row, {"AE", "VS", "LB"}, seeded_map
        )
    assert seeded_map == {"AE": {"SUBJ-1": 8}, "LB": {"SUBJ-2": 3}}


@pytest.mark.parametrize("is_async", [False, True])
def test_mongodb_multidomain_watermark_seeding_aggregate(
    monkeypatch: pytest.MonkeyPatch,
    is_async: bool,
) -> None:
    """Sync & async MongoDB run one multi-domain $switch aggregate pipeline with zero find calls."""
    agg_pipelines: list[list[dict[str, Any]]] = []
    find_calls: list[Any] = []
    agg_rows: list[Any] = [
        {"_id": {"domain": "AE", "usubjid": "SUBJ-01"}, "max_seq": 4},
        {"_id": {"domain": "VS", "usubjid": "SUBJ-01"}, "max_seq": 7},
        ("LB", "SUBJ-02", 6),
        {"_id": {"domain": "AE", "usubjid": "SUBJ-02"}, "max_seq": 0},
        {"_id": {"domain": "VS", "usubjid": "SUBJ-02"}, "max_seq": None},
        {"_id": {"domain": "LB", "usubjid": "SUBJ-03"}, "max_seq": True},
    ]

    class _SyncCol:
        def aggregate(self, pipeline: list[dict[str, Any]]) -> list[Any]:
            agg_pipelines.append(pipeline)
            return agg_rows

        def find(self, *args: Any, **kwargs: Any) -> list[Any]:
            find_calls.append((args, kwargs))
            return []

    class _AsyncCol:
        async def aggregate(self, pipeline: list[dict[str, Any]]) -> _AsyncCursor:
            agg_pipelines.append(pipeline)
            return _AsyncCursor(agg_rows)

        def find(self, *args: Any, **kwargs: Any) -> _AsyncCursor:
            find_calls.append((args, kwargs))
            return _AsyncCursor([])

    cfg = MongoDbSinkConfig(
        study_key="S_MONGO",
        uri="mongodb://user:secret@localhost:27017",  # pragma: allowlist secret
        database="clinical",
        collection="records",
        as_sdtm=True,
        incremental=True,
    )
    batch = _multi_domain_records("S_MONGO")
    monkeypatch.setattr(doc_mod, "_require_optional_dep", lambda *_: MagicMock())

    if not is_async:
        sink = MongoDbExportSink(cfg)
        sink._seed_target_watermarks_sync(batch, _SyncCol())
        session_obj = get_or_create_sdtm_lineage_session(sink)
    else:
        to_thread_calls: list[Any] = []

        async def _forbid_to_thread(*args: Any, **kwargs: Any) -> Any:
            to_thread_calls.append((args, kwargs))
            raise AssertionError("AsyncMongoDbExportSink must not offload to asyncio.to_thread")

        monkeypatch.setattr(asyncio, "to_thread", _forbid_to_thread)
        async_sink = AsyncMongoDbExportSink(cfg)
        asyncio.run(async_sink._seed_target_watermarks_async(batch, _AsyncCol()))
        assert to_thread_calls == []
        session_obj = get_or_create_sdtm_lineage_session(async_sink)

    assert len(agg_pipelines) == 1
    assert find_calls == []
    assert agg_pipelines[0] == [
        {"$match": {"STUDYID": "S_MONGO", "DOMAIN": {"$in": ["AE", "VS", "LB"]}}},
        {
            "$group": {
                "_id": {"domain": "$DOMAIN", "usubjid": "$USUBJID"},
                "max_seq": {
                    "$max": {
                        "$switch": {
                            "branches": [
                                {"case": {"$eq": ["$DOMAIN", "AE"]}, "then": "$AESEQ"},
                                {"case": {"$eq": ["$DOMAIN", "VS"]}, "then": "$VSSEQ"},
                                {"case": {"$eq": ["$DOMAIN", "LB"]}, "then": "$LBSEQ"},
                            ],
                            "default": None,
                        }
                    }
                },
            }
        },
    ]
    assert session_obj.domain_seq_counters["AE"] == {"SUBJ-01": 4}
    assert session_obj.domain_seq_counters["VS"] == {"SUBJ-01": 7}
    assert session_obj.domain_seq_counters["LB"] == {"SUBJ-02": 6}


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("failure_mode", ["raise", "mock"])
def test_mongodb_multidomain_watermark_seeding_find_fallback(
    monkeypatch: pytest.MonkeyPatch,
    is_async: bool,
    failure_mode: str,
) -> None:
    """Sync & async MongoDB fall back to one multi-domain find() when aggregate fails or returns a mock."""
    monkeypatch.setattr(doc_mod, "_require_optional_dep", lambda *_: MagicMock())
    find_calls: list[tuple[dict[str, Any], dict[str, Any]]] = []
    docs = [
        {"DOMAIN": "AE", "USUBJID": "SUBJ-01", "AESEQ": 2},
        {"DOMAIN": "AE", "USUBJID": "SUBJ-01", "AESEQ": 5},
        {"DOMAIN": "VS", "USUBJID": "SUBJ-01", "VSSEQ": 8},
        {"DOMAIN": "LB", "USUBJID": "SUBJ-02", "LBSEQ": 3},
        {"DOMAIN": "LB", "USUBJID": "SUBJ-02", "LBSEQ": None},
    ]

    class _SyncFallbackCol:
        def aggregate(self, _pipeline: list[dict[str, Any]]) -> Any:
            if failure_mode == "raise":
                raise RuntimeError("aggregate unsupported")
            return MagicMock()

        def find(self, flt: dict[str, Any], proj: dict[str, Any]) -> list[dict[str, Any]]:
            find_calls.append((flt, proj))
            return docs

    class _AsyncFallbackCol:
        async def aggregate(self, _pipeline: list[dict[str, Any]]) -> Any:
            if failure_mode == "raise":
                raise RuntimeError("aggregate unsupported")
            return MagicMock()

        def find(self, flt: dict[str, Any], proj: dict[str, Any]) -> _AsyncCursor:
            find_calls.append((flt, proj))
            return _AsyncCursor(docs)

    cfg = MongoDbSinkConfig(
        study_key="S_MFB",
        uri="mongodb://user:secret@localhost:27017",  # pragma: allowlist secret
        database="clinical",
        collection="records",
        as_sdtm=True,
        incremental=True,
    )
    batch = _multi_domain_records("S_MFB")

    if not is_async:
        sink = MongoDbExportSink(cfg)
        sink._seed_target_watermarks_sync(batch, _SyncFallbackCol())
        session_obj = get_or_create_sdtm_lineage_session(sink)
    else:
        async_sink = AsyncMongoDbExportSink(cfg)
        asyncio.run(async_sink._seed_target_watermarks_async(batch, _AsyncFallbackCol()))
        session_obj = get_or_create_sdtm_lineage_session(async_sink)

    assert find_calls == [
        (
            {"STUDYID": "S_MFB", "DOMAIN": {"$in": ["AE", "VS", "LB"]}},
            {"DOMAIN": 1, "USUBJID": 1, "AESEQ": 1, "VSSEQ": 1, "LBSEQ": 1},
        )
    ]
    assert session_obj.domain_seq_counters["AE"] == {"SUBJ-01": 5}
    assert session_obj.domain_seq_counters["VS"] == {"SUBJ-01": 8}
    assert session_obj.domain_seq_counters["LB"] == {"SUBJ-02": 3}


def test_mongodb_single_domain_compatibility_and_chunking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MongoDB preserves single-domain pipeline shape and chunks large domain lists."""
    monkeypatch.setattr(doc_mod, "_require_optional_dep", lambda *_: MagicMock())
    cfg = MongoDbSinkConfig(
        study_key="S_MCHUNK",
        uri="mongodb://user:secret@localhost:27017",  # pragma: allowlist secret
        database="clinical",
        collection="records",
        as_sdtm=True,
        incremental=True,
    )
    seen_pipelines: list[list[dict[str, Any]]] = []

    class _ChunkCol:
        def aggregate(self, pipeline: list[dict[str, Any]]) -> list[dict[str, Any]]:
            seen_pipelines.append(pipeline)
            match_dom = pipeline[0]["$match"]["DOMAIN"]
            if isinstance(match_dom, str):
                return [{"_id": "SUBJ-01", "max_seq": 3}]
            return [
                {"_id": {"domain": dom, "usubjid": "SUBJ-01"}, "max_seq": idx + 1}
                for idx, dom in enumerate(match_dom["$in"])
            ]

    # 1. Single-domain compatibility
    sink_single = MongoDbExportSink(cfg)
    sink_single._seed_target_watermarks_sync(_multi_domain_records("S_MCHUNK")[:1], _ChunkCol())
    assert seen_pipelines == [
        [
            {"$match": {"STUDYID": "S_MCHUNK", "DOMAIN": "AE"}},
            {"$group": {"_id": "$USUBJID", "max_seq": {"$max": "$AESEQ"}}},
        ]
    ]

    # 2. Chunking 3 domains with chunk size 2 issues 2 aggregate calls
    seen_pipelines.clear()
    monkeypatch.setattr(doc_mod, "_WATERMARK_SEED_DOMAIN_CHUNK_SIZE", 2)
    sink_chunked = MongoDbExportSink(cfg)
    sink_chunked._seed_target_watermarks_sync(_multi_domain_records("S_MCHUNK"), _ChunkCol())
    assert len(seen_pipelines) == 2
    session_obj = get_or_create_sdtm_lineage_session(sink_chunked)
    assert session_obj.domain_seq_counters["AE"] == {"SUBJ-01": 1}
    assert session_obj.domain_seq_counters["VS"] == {"SUBJ-01": 2}
    assert session_obj.domain_seq_counters["LB"] == {"SUBJ-01": 3}
