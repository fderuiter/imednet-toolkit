"""Unit tests for target watermark seeding, composite void fallback, DM sibling voids, and reassignments in plugins-sinks."""

from __future__ import annotations

import asyncio
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

import imednet.integrations.enrichment as enrichment_mod
import imednet_sinks.document as doc_mod
import imednet_sinks.graph as graph_mod
import imednet_sinks.warehouse as wh_mod
from imednet.models.records import Record
from imednet.models.study_config import MappingRule, StudyConfiguration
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
from imednet_workflows.state_ledger import FileStateProvider


class _InMemoryMongoCollection:
    """In-memory MongoDB collection supporting UpdateOne ($set/$unset), DeleteMany, and find."""

    def __init__(self) -> None:
        self.docs: dict[Any, dict[str, Any]] = {}
        self._auto_id = 0

    def _matches(self, doc: dict[str, Any], flt: dict[str, Any]) -> bool:
        for key, cond in flt.items():
            if key == "$or":
                if not any(self._matches(doc, branch) for branch in cond):
                    return False
                continue
            val = doc.get(key)
            if isinstance(cond, dict):
                if "$in" in cond and val not in cond["$in"]:
                    return False
                if "$exists" in cond and (key in doc) != bool(cond["$exists"]):
                    return False
            elif val != cond:
                return False
        return True

    def _apply_op(self, op: Any) -> None:
        op_name = type(op).__name__
        flt = getattr(op, "_filter", {})
        if op_name == "DeleteMany":
            for k in [k for k, d in list(self.docs.items()) if self._matches(d, flt)]:
                del self.docs[k]
            return
        if op_name == "UpdateOne":
            upd = dict(getattr(op, "_doc", {}))
            matched_key = next((k for k, d in self.docs.items() if self._matches(d, flt)), None)
            if matched_key is None:
                if not getattr(op, "_upsert", False):
                    return
                set_payload = dict(upd.get("$set", {}))
                matched_key = flt.get("_id") or set_payload.get("_id")
                if matched_key is None:
                    self._auto_id += 1
                    matched_key = f"auto_{self._auto_id}"
                base_doc = {k: v for k, v in flt.items() if not str(k).startswith("$")}
                base_doc["_id"] = matched_key
                self.docs[matched_key] = base_doc
            target = self.docs[matched_key]
            for sk, sv in upd.get("$set", {}).items():
                target[sk] = sv
            for uk in upd.get("$unset", {}):
                target.pop(uk, None)

    def create_index(self, *_args: Any, **_kwargs: Any) -> str:
        return "idx_ok"

    def bulk_write(self, ops: list[Any], ordered: bool = False) -> Any:
        del ordered
        for op in ops:
            self._apply_op(op)
        res = MagicMock()
        res.upserted_count = len(ops)
        return res

    def insert_many(self, docs: list[dict[str, Any]], ordered: bool = False) -> Any:
        del ordered
        inserted_ids: list[Any] = []
        for doc in docs:
            doc_copy = dict(doc)
            doc_id = doc_copy.get("_id")
            if doc_id is None:
                self._auto_id += 1
                doc_id = f"auto_{self._auto_id}"
                doc_copy["_id"] = doc_id
            self.docs[doc_id] = doc_copy
            inserted_ids.append(doc_id)
        res = MagicMock()
        res.inserted_ids = inserted_ids
        return res

    def delete_many(self, flt: dict[str, Any]) -> Any:
        matched = [k for k, d in list(self.docs.items()) if self._matches(d, flt)]
        for k in matched:
            del self.docs[k]
        res = MagicMock()
        res.deleted_count = len(matched)
        return res

    def find(
        self, flt: dict[str, Any] | None = None, projection: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        matched = [dict(d) for d in self.docs.values() if not flt or self._matches(d, flt)]
        if not projection:
            return matched
        keep = {k for k, flag in projection.items() if flag}
        out: list[dict[str, Any]] = []
        for doc in matched:
            proj = {k: v for k, v in doc.items() if (not keep or k in keep or k == "_id")}
            if projection.get("_id") == 0:
                proj.pop("_id", None)
            out.append(proj)
        return out


class _AsyncMongoAdapter:
    def __init__(self, inner: _InMemoryMongoCollection, *, sync_iter_find: bool = False) -> None:
        self._inner = inner
        self._sync_iter_find = sync_iter_find

    async def create_index(self, *args: Any, **kwargs: Any) -> str:
        return self._inner.create_index(*args, **kwargs)

    async def bulk_write(self, ops: list[Any], ordered: bool = False) -> Any:
        return self._inner.bulk_write(ops, ordered=ordered)

    async def delete_many(self, flt: dict[str, Any]) -> Any:
        return self._inner.delete_many(flt)

    def find(
        self, flt: dict[str, Any] | None = None, projection: dict[str, Any] | None = None
    ) -> Any:
        rows = self._inner.find(flt, projection)
        if self._sync_iter_find:
            return rows

        class _AsyncCursor:
            def __aiter__(self) -> Any:
                self._it = iter(rows)
                return self

            async def __anext__(self) -> dict[str, Any]:
                try:
                    return next(self._it)
                except StopIteration as exc:
                    raise StopAsyncIteration from exc

        return _AsyncCursor()


class _FakeMongoOp:
    def __init__(
        self,
        name: str,
        flt: dict[str, Any],
        doc: dict[str, Any] | None = None,
        upsert: bool = False,
    ) -> None:
        self.__class__ = type(name, (), {})
        self._filter = flt
        self._doc = doc or {}
        self._upsert = upsert


def _build_fake_mongo_deps(
    store: _InMemoryMongoCollection,
    *,
    sync_iter_find: bool = False,
) -> tuple[Any, Any]:
    pymongo_mod = MagicMock()
    pymongo_mod.UpdateOne.side_effect = lambda flt, doc, upsert=False: _FakeMongoOp(
        "UpdateOne", flt, doc, upsert
    )
    pymongo_mod.DeleteMany.side_effect = lambda flt: _FakeMongoOp("DeleteMany", flt)

    db_sync = MagicMock()
    db_sync.__getitem__.return_value = store
    client_sync = MagicMock()
    client_sync.__getitem__.return_value = db_sync
    pymongo_mod.MongoClient.return_value = client_sync

    async_col = _AsyncMongoAdapter(store, sync_iter_find=sync_iter_find)

    class _FakeAdmin:
        async def command(self, *_a: Any, **_kw: Any) -> dict[str, int]:
            return {"ok": 1}

    class _FakeDb:
        def __getitem__(self, _name: str) -> _AsyncMongoAdapter:
            return async_col

    class _FakeAsyncClient:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            self.admin = _FakeAdmin()

        def __getitem__(self, _name: str) -> _FakeDb:
            return _FakeDb()

        async def close(self) -> None:
            return None

    pymongo_mod.AsyncMongoClient = _FakeAsyncClient
    motor_mod = MagicMock()
    motor_mod.AsyncIOMotorClient = _FakeAsyncClient
    return pymongo_mod, motor_mod


class _Neo4jRecordRow:
    """Non-Mapping Neo4j Record emulator exercising ``rec['usubjid']`` / ``rec['max_seq']`` indexing."""

    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    def __getitem__(self, key: str) -> Any:
        return self._data[key]


class _InMemoryNeo4jStore:
    def __init__(self, *, non_mapping_rows: bool = False) -> None:
        self.nodes: list[tuple[set[str], dict[str, Any]]] = []
        self.queries: list[str] = []
        self._non_mapping_rows = non_mapping_rows

    def execute_cypher(self, query: str, **params: Any) -> list[Any]:
        self.queries.append(query)
        q_norm = " ".join(query.split())
        if q_norm.startswith("CREATE CONSTRAINT"):
            return []

        if (
            " AS max_seq" in q_norm
            and "CASE r.DOMAIN" in q_norm
            and "r.DOMAIN IN $domains" in q_norm
        ):
            study_id = params.get("study_key") or params.get("study_id")
            domains = set(params.get("domains") or [])
            when_map = dict(re.findall(r"WHEN '([A-Z0-9_]+)' THEN r\.([A-Z0-9_]+)", q_norm))
            grouped_multi: dict[tuple[str, str], int] = {}
            for _labels, props in self.nodes:
                dom = props.get("DOMAIN")
                if props.get("STUDYID") != study_id or dom not in domains:
                    continue
                seq_col = when_map.get(str(dom), "")
                usub = props.get("USUBJID")
                raw_val = props.get(seq_col)
                if usub is None or raw_val is None:
                    continue
                key = (str(dom), str(usub))
                grouped_multi[key] = max(grouped_multi.get(key, 0), int(raw_val))
            out_multi = [
                {"domain": d, "usubjid": u, "max_seq": s} for (d, u), s in grouped_multi.items()
            ]
            return [_Neo4jRecordRow(r) for r in out_multi] if self._non_mapping_rows else out_multi

        if " AS max_seq" in q_norm and "max(" in q_norm:
            m_seq = re.search(r"max\((?:toInteger\()?r\.`?([A-Za-z0-9_]+)`?\)?\)", q_norm)
            seq_col = m_seq.group(1) if m_seq else ""
            study_id = params.get("study_key") or params.get("study_id")
            domain = params.get("domain")
            grouped: dict[str, int] = {}
            for _labels, props in self.nodes:
                if props.get("STUDYID") != study_id or props.get("DOMAIN") != domain:
                    continue
                usub = props.get("USUBJID")
                raw_val = props.get(seq_col)
                if usub is None or raw_val is None:
                    continue
                grouped[str(usub)] = max(grouped.get(str(usub), 0), int(raw_val))
            out = [{"usubjid": u, "max_seq": s} for u, s in grouped.items()]
            return [_Neo4jRecordRow(r) for r in out] if self._non_mapping_rows else out

        if "UNWIND $keys AS k" in q_norm and "DETACH DELETE r" in q_norm and "CALL {" not in q_norm:
            keys = params.get("keys", [])
            kept: list[tuple[set[str], dict[str, Any]]] = []
            for labels, props in self.nodes:
                hit = False
                for k in keys:
                    k_study = k.get("study_id") if "study_id" in k else k.get("STUDYID")
                    k_dom = k.get("domain") if "domain" in k else k.get("DOMAIN")
                    k_usub = k.get("usubjid") if "usubjid" in k else k.get("USUBJID")
                    if (
                        props.get("STUDYID") == k_study
                        and props.get("DOMAIN") == k_dom
                        and props.get("USUBJID") == k_usub
                    ):
                        if k.get("seq_col") and k.get("seq_val") is not None:
                            if props.get(k["seq_col"]) == k["seq_val"]:
                                hit = True
                        else:
                            hit = True
                if not hit:
                    kept.append((labels, props))
            self.nodes = kept
            return []

        if "DETACH DELETE r" in q_norm:
            rec_ids = set(params.get("record_ids", []))
            study_key = params.get("study_key")
            sdtm_keys = params.get("sdtm_keys", [])
            kept_nodes: list[tuple[set[str], dict[str, Any]]] = []
            for labels, props in self.nodes:
                by_rid = props.get("RECORD_ID") in rec_ids and (
                    props.get("study_key") == study_key or props.get("STUDYID") == study_key
                )
                by_sdtm = False
                if props.get("RECORD_ID") is None and sdtm_keys:
                    for k in sdtm_keys:
                        k_study = k.get("study_id") if "study_id" in k else k.get("STUDYID")
                        k_dom = k.get("domain") if "domain" in k else k.get("DOMAIN")
                        k_usub = k.get("usubjid") if "usubjid" in k else k.get("USUBJID")
                        if (
                            props.get("STUDYID") == k_study
                            and props.get("DOMAIN") == k_dom
                            and props.get("USUBJID") == k_usub
                        ):
                            sc = k.get("seq_col")
                            sv = k.get("seq_val")
                            if sc is None or sv is None or props.get(sc) == sv:
                                by_sdtm = True
                                break
                if not (by_rid or by_sdtm):
                    kept_nodes.append((labels, props))
            self.nodes = kept_nodes
            return []

        if ("UNWIND $rows AS row" in q_norm or "UNWIND $batch AS row" in q_norm) and (
            "MERGE (r:" in q_norm or "CREATE (r:" in q_norm
        ):
            rows_in = params.get("rows") if "rows" in params else params.get("batch", [])
            m_merge = re.search(r"MERGE \(r:([^\s{]+)\s*\{([^}]+)\}\)", q_norm)
            if m_merge is None:
                for row in rows_in:
                    self.nodes.append(({"Record"}, dict(row)))
                return []
            label_set = {lbl.strip("`") for lbl in m_merge.group(1).split(":") if lbl}
            key_fields = [
                part.split(":")[0].strip().strip("`")
                for part in m_merge.group(2).split(",")
                if ":" in part
            ]
            replace_all = "SET r = row" in q_norm
            for row in rows_in:
                matched_node: tuple[set[str], dict[str, Any]] | None = None
                for lbls, props in self.nodes:
                    if label_set.issubset(lbls) and all(
                        props.get(kf) == row.get(kf) for kf in key_fields
                    ):
                        matched_node = (lbls, props)
                        break
                if matched_node is None:
                    self.nodes.append((set(label_set), dict(row)))
                else:
                    matched_node[0].update(label_set)
                    if replace_all:
                        matched_node[1].clear()
                    matched_node[1].update(row)
            return []

        return []


def _build_fake_neo4j(store: _InMemoryNeo4jStore, *, sync_iter_async_result: bool = False) -> Any:
    class _SyncSession:
        def __enter__(self) -> _SyncSession:
            return self

        def __exit__(self, *_a: Any) -> bool:
            return False

        def run(self, query: str, **params: Any) -> list[Any]:
            return store.execute_cypher(query, **params)

    class _SyncDriver:
        def verify_connectivity(self) -> None:
            return None

        def session(self, **_kw: Any) -> _SyncSession:
            return _SyncSession()

        def close(self) -> None:
            return None

    class _AsyncResult:
        def __init__(self, rows: list[Any]) -> None:
            self._rows = rows

        def __aiter__(self) -> Any:
            self._it = iter(self._rows)
            return self

        async def __anext__(self) -> Any:
            try:
                return next(self._it)
            except StopIteration as exc:
                raise StopAsyncIteration from exc

        async def consume(self) -> None:
            return None

    class _AsyncSession:
        async def __aenter__(self) -> _AsyncSession:
            return self

        async def __aexit__(self, *_a: Any) -> bool:
            return False

        async def run(self, query: str, **params: Any) -> Any:
            rows = store.execute_cypher(query, **params)
            return rows if sync_iter_async_result else _AsyncResult(rows)

    class _AsyncDriver:
        async def verify_connectivity(self) -> None:
            return None

        def session(self, **_kw: Any) -> _AsyncSession:
            return _AsyncSession()

        async def close(self) -> None:
            return None

    neo4j_mod = MagicMock()
    neo4j_mod.GraphDatabase.driver.return_value = _SyncDriver()
    neo4j_mod.AsyncGraphDatabase.driver.return_value = _AsyncDriver()
    return neo4j_mod


class _SQLiteSnowflakeEmulator:
    """SQLite-backed Snowflake emulator enforcing exact live column schemas."""

    def __init__(self, *, dict_rows: bool = False) -> None:
        self.conn = sqlite3.connect(":memory:", check_same_thread=False)
        self.staged_files: dict[str, Path] = {}
        self.executed_sql: list[str] = []
        self.dict_rows = dict_rows

    def _table_columns(self, table_name: str) -> list[tuple[str, str]]:
        rows = self.conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
        return [(str(r[1]), str(r[2]) or "VARCHAR") for r in rows]

    def cursor(self) -> _SQLiteSnowflakeCursor:
        return _SQLiteSnowflakeCursor(self)

    def close(self) -> None:
        return None

    def read_table_df(self, table_name: str) -> pd.DataFrame:
        if not self._table_columns(table_name):
            return pd.DataFrame()
        return pd.read_sql_query(f'SELECT * FROM "{table_name}"', self.conn)


class _SQLiteSnowflakeCursor:
    def __init__(self, emu: _SQLiteSnowflakeEmulator) -> None:
        self._emu = emu
        self._rows: list[Any] = []
        self.rowcount: int = 0

    def close(self) -> None:
        return None

    def fetchall(self) -> list[Any]:
        return list(self._rows)

    def execute(self, sql: str, params: tuple[Any, ...] | list[Any] | None = None) -> None:
        self._emu.executed_sql.append(sql)
        q = " ".join(sql.split())
        p_tuple = tuple(params or ())

        if "INFORMATION_SCHEMA.COLUMNS" in q:
            tbl_name = (
                str(p_tuple[-1])
                if p_tuple
                else (
                    m.group(1)
                    if (m := re.search(r"TABLE_NAME\s*=\s*'([^']+)'", q)) is not None
                    else ""
                )
            )
            cols = self._emu._table_columns(tbl_name)
            self._rows = (
                [{"COLUMN_NAME": c, "DATA_TYPE": t} for c, t in cols]
                if self._emu.dict_rows and "DATA_TYPE" not in q
                else cols
            )
            self.rowcount = len(self._rows)
            return

        if q.startswith(("PUT file://", "PUT 'file://")):
            m_put = re.search(r"PUT '?file://([^\s']+)'?\s+'@[^/]+/([^']*)'", q)
            assert m_put is not None
            local_file = Path(m_put.group(1))
            prefix = m_put.group(2).rstrip("/")
            stage_key = f"{prefix}/{local_file.name}" if prefix else local_file.name
            persisted = local_file.parent / f".staged_{local_file.name}"
            persisted.write_bytes(local_file.read_bytes())
            self._emu.staged_files[stage_key] = persisted
            self._emu.staged_files[local_file.name] = persisted
            self._rows = []
            self.rowcount = 1
            return

        if q.startswith("REMOVE "):
            self._rows = []
            self.rowcount = 0
            return

        if "TEMPORARY TABLE " in q and " LIKE " in q:
            m_like = re.search(
                r'TEMPORARY TABLE "[^"]+"\."[^"]+"\."([^"]+)" LIKE "[^"]+"\."[^"]+"\."([^"]+)"',
                q,
            )
            assert m_like is not None
            tmp_tbl, target_tbl = m_like.group(1), m_like.group(2)
            cols = self._emu._table_columns(target_tbl)
            col_defs = ", ".join(f'"{c}" {t}' for c, t in cols)
            self._emu.conn.execute(f'DROP TABLE IF EXISTS "{tmp_tbl}"')
            self._emu.conn.execute(f'CREATE TABLE "{tmp_tbl}" ({col_defs})')
            self._emu.conn.commit()
            self._rows = []
            self.rowcount = 0
            return

        if q.startswith("DROP TABLE IF EXISTS "):
            m_drop = re.search(r'DROP TABLE IF EXISTS "[^"]+"\."[^"]+"\."([^"]+)"', q)
            if m_drop:
                self._emu.conn.execute(f'DROP TABLE IF EXISTS "{m_drop.group(1)}"')
                self._emu.conn.commit()
            self._rows = []
            self.rowcount = 0
            return

        if q.startswith("ALTER TABLE ") and " ADD COLUMN " in q:
            m_alt = re.search(
                r'ALTER TABLE "[^"]+"\."[^"]+"\."([^"]+)" ADD COLUMN (.*)$',
                q,
            )
            assert m_alt is not None
            tbl_name, rest = m_alt.group(1), m_alt.group(2)
            existing = {c.upper() for c, _ in self._emu._table_columns(tbl_name)}
            for col_name, col_type in re.findall(
                r'(?:IF NOT EXISTS\s+)?"([^"]+)"\s+([A-Z0-9_()]+)', rest
            ):
                if col_name.upper() not in existing:
                    self._emu.conn.execute(
                        f'ALTER TABLE "{tbl_name}" ADD COLUMN "{col_name}" {col_type}'
                    )
                    existing.add(col_name.upper())
            self._emu.conn.commit()
            self._rows = []
            self.rowcount = 0
            return

        if q.startswith("COPY INTO "):
            m_cp = re.search(
                r'COPY INTO "[^"]+"\."[^"]+"\."([^"]+)" FROM \'@[^/]+/([^\']+)\'',
                q,
            )
            assert m_cp is not None
            tbl_name, stage_key = m_cp.group(1), m_cp.group(2).lstrip("/")
            staged_path = (
                self._emu.staged_files.get(stage_key)
                or self._emu.staged_files[Path(stage_key).name]
            )
            df = pq.read_table(staged_path).to_pandas()
            existing_cols = [c for c, _ in self._emu._table_columns(tbl_name)]
            if existing_cols:
                col_map = {c.upper(): c for c in existing_cols}
                df = df.rename(columns={c: col_map.get(c.upper(), c) for c in df.columns})
                df = df[[c for c in df.columns if c in existing_cols]]
            df.to_sql(tbl_name, self._emu.conn, if_exists="append", index=False)
            self._emu.conn.commit()
            self._rows = []
            self.rowcount = len(df)
            return

        if q.startswith("MERGE INTO "):
            m_mg = re.search(
                r'MERGE INTO "[^"]+"\."[^"]+"\."([^"]+)" AS target USING \(.*?FROM "[^"]+"\."[^"]+"\."([^"]+)"(.*?)\) AS source ON (.+?) WHEN ',
                q,
            )
            assert m_mg is not None
            target_tbl, src_tbl, where_part, on_clause = (
                m_mg.group(1),
                m_mg.group(2),
                m_mg.group(3),
                m_mg.group(4),
            )
            join_cols = re.findall(r'target\."([^"]+)"\s*=\s*source\."[^"]+"', on_clause)
            src_df = self._emu.read_table_df(src_tbl)
            if '"DOMAIN" = %s' in where_part and p_tuple:
                src_df = src_df[src_df["DOMAIN"] == str(p_tuple[0])].copy()
            if not src_df.empty and join_cols:
                src_df = src_df.drop_duplicates(subset=join_cols, keep="last")
            tgt_df = self._emu.read_table_df(target_tbl)
            if tgt_df.empty:
                merged_df = src_df
            else:
                for _, s_row in src_df.iterrows():
                    mask = pd.Series([True] * len(tgt_df))
                    for jc in join_cols:
                        mask = mask & (tgt_df[jc].astype(str) == str(s_row[jc]))
                    if mask.any():
                        for col in src_df.columns:
                            if col not in join_cols:
                                tgt_df.loc[mask, col] = s_row[col]
                    else:
                        tgt_df = pd.concat([tgt_df, pd.DataFrame([s_row])], ignore_index=True)
                merged_df = tgt_df
            self._emu.conn.execute(f'DELETE FROM "{target_tbl}"')
            if not merged_df.empty:
                merged_df.to_sql(target_tbl, self._emu.conn, if_exists="append", index=False)
            self._emu.conn.commit()
            self._rows = []
            self.rowcount = len(src_df)
            return

        sqlite_q = re.sub(r'"[^"]+"\."[^"]+"\."([^"]+)"', r'"\1"', q)
        sqlite_q = re.sub(r'TRY_TO_NUMBER\("([^"]+)"\)', r'CAST("\1" AS INTEGER)', sqlite_q)
        sqlite_q = re.sub(r'TO_VARCHAR\("([^"]+)"\)', r'CAST("\1" AS TEXT)', sqlite_q)
        sqlite_q = sqlite_q.replace("%s", "?")
        cur = self._emu.conn.execute(sqlite_q, p_tuple)
        if sqlite_q.lstrip().upper().startswith("SELECT"):
            raw_fetched = cur.fetchall()
            if self._emu.dict_rows and cur.description:
                col_names = [d[0] for d in cur.description]
                self._rows = [dict(zip(col_names, r, strict=False)) for r in raw_fetched]
            else:
                self._rows = raw_fetched
            self.rowcount = len(self._rows)
        else:
            self._emu.conn.commit()
            self._rows = []
            self.rowcount = cur.rowcount


@pytest.mark.parametrize("is_async", [False, True])
def test_plugin_sinks_seeding_mixed_void_fallback_and_reassignment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    is_async: bool,
) -> None:
    """Sync & async MongoDB, Neo4j, and Snowflake seed watermarks, reconcile mixed baseline+incremental voids, and prune reassignments."""
    mongo_store = _InMemoryMongoCollection()
    pymongo_mod, motor_mod = _build_fake_mongo_deps(mongo_store, sync_iter_find=is_async)
    monkeypatch.setattr(
        doc_mod,
        "_require_optional_dep",
        lambda pkg, _ex: motor_mod if "motor" in pkg else pymongo_mod,
    )

    neo_store = _InMemoryNeo4jStore(non_mapping_rows=is_async)
    neo4j_mod = _build_fake_neo4j(neo_store, sync_iter_async_result=is_async)
    monkeypatch.setattr(graph_mod, "_require_optional_dep", lambda *_: neo4j_mod)

    sf_emu = _SQLiteSnowflakeEmulator(dict_rows=is_async)
    sf_mod = MagicMock()
    sf_mod.connect.return_value = sf_emu
    monkeypatch.setattr(
        wh_mod,
        "_require_optional_dep",
        lambda pkg, _ex: (
            sf_mod if pkg == "snowflake.connector" else (pq if "parquet" in pkg else pa)
        ),
    )

    t1 = datetime(2026, 8, 1, 9, 0, tzinfo=UTC)
    t2 = datetime(2026, 8, 1, 10, 0, tzinfo=UTC)
    t3 = datetime(2026, 8, 1, 11, 0, tzinfo=UTC)
    r1 = Record(
        record_id=1,
        study_key="S_PLUG",
        subject_key="SUBJ-01",
        visit_id=1,
        form_id=301,
        form_key="AE",
        deleted=False,
        date_created=t1,
        date_modified=t1,
        record_data={"AETERM": "Baseline 1"},
    )
    r2 = Record(
        record_id=2,
        study_key="S_PLUG",
        subject_key="SUBJ-01",
        visit_id=1,
        form_id=301,
        form_key="AE",
        deleted=False,
        date_created=t2,
        date_modified=t2,
        record_data={"AETERM": "Baseline 2"},
    )
    r3 = Record(
        record_id=3,
        study_key="S_PLUG",
        subject_key="SUBJ-01",
        visit_id=1,
        form_id=301,
        form_key="AE",
        deleted=False,
        date_created=t3,
        date_modified=t3,
        record_data={"AETERM": "Incremental 3"},
    )

    m_ledger = FileStateProvider(tmp_path / f"m_{is_async}.json")
    n_ledger = FileStateProvider(tmp_path / f"n_{is_async}.json")
    s_ledger = FileStateProvider(tmp_path / f"s_{is_async}.json")

    def _cfgs(
        *,
        incremental: bool,
        with_ledger: bool,
        sdtm_domain: str | None = None,
    ) -> tuple[MongoDbSinkConfig, Neo4jSinkConfig, SnowflakeSinkConfig]:
        return (
            MongoDbSinkConfig(
                study_key="S_PLUG",
                uri="mongodb://localhost:27017",
                database="clinical",
                collection="ae",
                as_sdtm=True,
                sdtm_domain=sdtm_domain,
                incremental=incremental,
                state_provider=m_ledger if with_ledger else None,
            ),
            Neo4jSinkConfig(
                study_key="S_PLUG",
                uri="bolt://localhost:7687",
                auth=("neo4j", "pwd"),  # pragma: allowlist secret
                as_sdtm=True,
                sdtm_domain=sdtm_domain,
                incremental=incremental,
                state_provider=n_ledger if with_ledger else None,
            ),
            SnowflakeSinkConfig(
                study_key="S_PLUG",
                account="acct",
                user="usr",
                password="pwd",  # pragma: allowlist secret
                database="CLINICAL",
                schema="SDTM",
                warehouse="WH",
                stage="STG",
                table="AE",
                as_sdtm=True,
                sdtm_domain=sdtm_domain,
                incremental=incremental,
                state_provider=s_ledger if with_ledger else None,
                local_staging_dir=tmp_path / f"sf_{is_async}",
            ),
        )

    def _exec(
        mc: MongoDbSinkConfig,
        nc: Neo4jSinkConfig,
        sc: SnowflakeSinkConfig,
        *,
        writes: list[Record],
        voids: list[Record],
    ) -> None:
        if not is_async:
            with MongoDbExportSink(mc) as ms:
                if writes:
                    ms.write_batch(writes, batch_id="b")
                if voids:
                    ms.reconcile_deleted(voids, batch_id="v")
            with Neo4jExportSink(nc) as ns:
                if writes:
                    ns.write_batch(writes, batch_id="b")
                if voids:
                    ns.reconcile_deleted(voids, batch_id="v")
            with SnowflakeExportSink(sc) as ss:
                if writes:
                    ss.write_batch(writes, batch_id="b")
                if voids:
                    ss.reconcile_deleted(voids, batch_id="v")
            return

        async def _run() -> None:
            async with AsyncMongoDbExportSink(mc) as ams:
                if writes:
                    await ams.write_batch(writes, batch_id="b")
                if voids:
                    await ams.reconcile_deleted(voids, batch_id="v")
            async with AsyncNeo4jExportSink(nc) as ans:
                if writes:
                    await ans.write_batch(writes, batch_id="b")
                if voids:
                    await ans.reconcile_deleted(voids, batch_id="v")
            async with AsyncSnowflakeExportSink(sc) as ass:
                if writes:
                    await ass.write_batch(writes, batch_id="b")
                if voids:
                    await ass.reconcile_deleted(voids, batch_id="v")

        asyncio.run(_run())

    # 1. Full sync (sdtm_domain=None so form domain inference runs!) omits RECORD_ID while persisting lineage
    mc1, nc1, sc1 = _cfgs(incremental=False, with_ledger=True, sdtm_domain=None)
    _exec(mc1, nc1, sc1, writes=[r1, r2], voids=[])
    assert "RECORD_ID" not in sf_emu.read_table_df("AE").columns

    # 2. Incremental write WITHOUT ledger seeds AESEQ=2 from target (with sdtm_domain=None!) and adds r3 with AESEQ=3
    #    (which also adds RECORD_ID column to Snowflake so baseline rows have RECORD_ID IS NULL!)
    mc2, nc2, sc2 = _cfgs(incremental=True, with_ledger=False, sdtm_domain=None)
    _exec(mc2, nc2, sc2, writes=[r3], voids=[])
    assert sorted(int(d["AESEQ"]) for d in mongo_store.docs.values()) == [1, 2, 3]
    assert sorted(int(p["AESEQ"]) for _, p in neo_store.nodes) == [1, 2, 3]
    assert sorted(sf_emu.read_table_df("AE")["AESEQ"].astype(int).tolist()) == [1, 2, 3]

    # 3. Incremental void of baseline r1 (which has RECORD_ID IS NULL in Snowflake & Neo4j!) WITH ledger:
    #    exercises adaptive RECORD_ID + RECORD_ID IS NULL composite fallback!
    mc3, nc3, sc3 = _cfgs(incremental=True, with_ledger=True, sdtm_domain="AE")
    _exec(mc3, nc3, sc3, writes=[], voids=[r1.model_copy(update={"deleted": True})])
    assert sorted(int(d["AESEQ"]) for d in mongo_store.docs.values()) == [2, 3]
    assert sorted(int(p["AESEQ"]) for _, p in neo_store.nodes) == [2, 3]
    assert sorted(sf_emu.read_table_df("AE")["AESEQ"].astype(int).tolist()) == [2, 3]

    # 4. Reassign subject_key on r2 from SUBJ-01 to SUBJ-02 -> prunes old (SUBJ-01, AESEQ=2) across all 3 plugin sinks!
    r2_moved = r2.model_copy(update={"subject_key": "SUBJ-02", "date_modified": t3})
    _exec(mc3, nc3, sc3, writes=[r2_moved], voids=[])
    assert sorted((d["USUBJID"], int(d["AESEQ"])) for d in mongo_store.docs.values()) == [
        ("SUBJ-01", 3),
        ("SUBJ-02", 1),
    ]
    assert sorted((p["USUBJID"], int(p["AESEQ"])) for _, p in neo_store.nodes) == [
        ("SUBJ-01", 3),
        ("SUBJ-02", 1),
    ]
    sf_final = sf_emu.read_table_df("AE")
    assert sorted(
        zip(sf_final["USUBJID"].tolist(), sf_final["AESEQ"].astype(int).tolist(), strict=False)
    ) == [("SUBJ-01", 3), ("SUBJ-02", 1)]


@pytest.mark.parametrize("is_async", [False, True])
def test_plugin_sinks_dm_sibling_void_stale_clearing_and_dm_reassignment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    is_async: bool,
) -> None:
    """Sync & async plugin sinks retain active DM sibling on partial void, clear stale fields, and handle DM subject reassignment."""
    study_cfg = StudyConfiguration(
        study_key="S_DM_PLUG",
        mappings=[
            MappingRule(
                domain="DM",
                source_form_key="DM_CORE",
                source_variable_name="SEX",
                target_field="SEX",
            ),
            MappingRule(
                domain="DM",
                source_form_key="DM_EXT",
                source_variable_name="RACE",
                target_field="RACE",
            ),
        ],
    )
    monkeypatch.setattr(
        enrichment_mod,
        "resolve_study_configuration",
        lambda sk: study_cfg if sk == "S_DM_PLUG" else None,
    )

    mongo_store = _InMemoryMongoCollection()
    pymongo_mod, motor_mod = _build_fake_mongo_deps(mongo_store)
    monkeypatch.setattr(
        doc_mod,
        "_require_optional_dep",
        lambda pkg, _ex: motor_mod if "motor" in pkg else pymongo_mod,
    )

    neo_store = _InMemoryNeo4jStore()
    monkeypatch.setattr(graph_mod, "_require_optional_dep", lambda *_: _build_fake_neo4j(neo_store))

    sf_emu = _SQLiteSnowflakeEmulator()
    sf_mod = MagicMock()
    sf_mod.connect.return_value = sf_emu
    monkeypatch.setattr(
        wh_mod,
        "_require_optional_dep",
        lambda pkg, _ex: (
            sf_mod if pkg == "snowflake.connector" else (pq if "parquet" in pkg else pa)
        ),
    )

    t1 = datetime(2026, 8, 2, 9, 0, tzinfo=UTC)
    dm1 = Record(
        record_id=10,
        study_key="S_DM_PLUG",
        subject_key="SUBJ-A",
        visit_id=1,
        form_id=310,
        form_key="DM_CORE",
        deleted=False,
        date_created=t1,
        date_modified=t1,
        record_data={"SEX": "F", "COUNTRY": "USA"},
    )
    dm2 = Record(
        record_id=11,
        study_key="S_DM_PLUG",
        subject_key="SUBJ-A",
        visit_id=1,
        form_id=311,
        form_key="DM_EXT",
        deleted=False,
        date_created=t1,
        date_modified=t1,
        record_data={"RACE": "ASIAN"},
    )

    m_cfg = MongoDbSinkConfig(
        study_key="S_DM_PLUG",
        uri="mongodb://localhost:27017",
        database="clinical",
        collection="dm",
        as_sdtm=True,
        sdtm_domain="DM",
        incremental=True,
        state_provider=FileStateProvider(tmp_path / f"dm_m_{is_async}.json"),
    )
    n_cfg = Neo4jSinkConfig(
        study_key="S_DM_PLUG",
        uri="bolt://localhost:7687",
        auth=("neo4j", "pwd"),  # pragma: allowlist secret
        as_sdtm=True,
        sdtm_domain="DM",
        incremental=True,
        state_provider=FileStateProvider(tmp_path / f"dm_n_{is_async}.json"),
    )
    s_cfg = SnowflakeSinkConfig(
        study_key="S_DM_PLUG",
        account="acct",
        user="usr",
        password="pwd",  # pragma: allowlist secret
        database="CLINICAL",
        schema="SDTM",
        warehouse="WH",
        stage="STG",
        table="DM",
        as_sdtm=True,
        sdtm_domain="DM",
        incremental=True,
        state_provider=FileStateProvider(tmp_path / f"dm_s_{is_async}.json"),
        local_staging_dir=tmp_path / f"dm_sf_{is_async}",
    )

    def _run_dm(*, writes: list[Record], voids: list[Record]) -> None:
        if not is_async:
            with MongoDbExportSink(m_cfg) as ms:
                if writes:
                    ms.write_batch(writes, batch_id="b")
                if voids:
                    ms.reconcile_deleted(voids, batch_id="v")
            with Neo4jExportSink(n_cfg) as ns:
                if writes:
                    ns.write_batch(writes, batch_id="b")
                if voids:
                    ns.reconcile_deleted(voids, batch_id="v")
            with SnowflakeExportSink(s_cfg) as ss:
                if writes:
                    ss.write_batch(writes, batch_id="b")
                if voids:
                    ss.reconcile_deleted(voids, batch_id="v")
            return

        async def _async_exec() -> None:
            async with AsyncMongoDbExportSink(m_cfg) as ams:
                if writes:
                    await ams.write_batch(writes, batch_id="b")
                if voids:
                    await ams.reconcile_deleted(voids, batch_id="v")
            async with AsyncNeo4jExportSink(n_cfg) as ans:
                if writes:
                    await ans.write_batch(writes, batch_id="b")
                if voids:
                    await ans.reconcile_deleted(voids, batch_id="v")
            async with AsyncSnowflakeExportSink(s_cfg) as ass:
                if writes:
                    await ass.write_batch(writes, batch_id="b")
                if voids:
                    await ass.reconcile_deleted(voids, batch_id="v")

        asyncio.run(_async_exec())

    # 1. Write both DM siblings -> coalesced single DM row
    _run_dm(writes=[dm1, dm2], voids=[])
    assert len(mongo_store.docs) == 1
    assert len(neo_store.nodes) == 1
    assert len(sf_emu.read_table_df("DM")) == 1

    # 2. Reassign dm2 from SUBJ-A to SUBJ-B while dm1 remains on SUBJ-A:
    #    re-projects SUBJ-A without RACE, and creates SUBJ-B with RACE="ASIAN"!
    dm2_to_b = dm2.model_copy(update={"subject_key": "SUBJ-B"})
    _run_dm(writes=[dm2_to_b], voids=[])
    mongo_by_sub = {d["USUBJID"]: d for d in mongo_store.docs.values()}
    assert set(mongo_by_sub) == {"SUBJ-A", "SUBJ-B"}
    assert mongo_by_sub["SUBJ-A"].get("RACE") is None and mongo_by_sub["SUBJ-A"]["SEX"] == "F"
    assert mongo_by_sub["SUBJ-B"]["RACE"] == "ASIAN"

    neo_by_sub = {p["USUBJID"]: p for _, p in neo_store.nodes}
    assert set(neo_by_sub) == {"SUBJ-A", "SUBJ-B"}
    assert neo_by_sub["SUBJ-A"].get("RACE") is None and neo_by_sub["SUBJ-A"]["SEX"] == "F"
    assert neo_by_sub["SUBJ-B"]["RACE"] == "ASIAN"

    # 3. Reassign dm2_to_b back to SUBJ-A (so SUBJ-B has zero remaining siblings and is deleted!),
    #    and update dm1 dropping COUNTRY (exercising in-batch stale DM field clearing!)
    dm1_no_country = dm1.model_copy(update={"record_data": {"SEX": "F"}})
    dm2_back_to_a = dm2.model_copy(update={"subject_key": "SUBJ-A"})
    _run_dm(writes=[dm1_no_country, dm2_back_to_a], voids=[])
    assert [d["USUBJID"] for d in mongo_store.docs.values()] == ["SUBJ-A"]
    assert next(iter(mongo_store.docs.values())).get("COUNTRY") is None
    assert [p["USUBJID"] for _, p in neo_store.nodes] == ["SUBJ-A"]
    assert neo_store.nodes[0][1].get("COUNTRY") is None
    assert sf_emu.read_table_df("DM")["USUBJID"].tolist() == ["SUBJ-A"]

    # 4. Partial void of dm2 -> retains SUBJ-A with SEX="F" and clears RACE!
    _run_dm(writes=[], voids=[dm2.model_copy(update={"deleted": True})])
    assert len(mongo_store.docs) == 1
    assert next(iter(mongo_store.docs.values())).get("RACE") is None
    assert len(neo_store.nodes) == 1
    assert neo_store.nodes[0][1].get("RACE") is None
    sf_after_partial = sf_emu.read_table_df("DM")
    assert len(sf_after_partial) == 1
    assert pd.isna(sf_after_partial.iloc[0].get("RACE"))

    # 5. Final void of dm1 -> deletes SUBJ-A completely!
    _run_dm(writes=[], voids=[dm1.model_copy(update={"deleted": True})])
    assert len(mongo_store.docs) == 0
    assert len(neo_store.nodes) == 0
    assert len(sf_emu.read_table_df("DM")) == 0


def test_non_dm_and_non_idempotent_batches_do_not_scan_dm_records(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """MongoDB, Neo4j, and Snowflake sinks must not iterate over session.dm_records on non-DM batches."""

    class _NoFullScanDict(dict[tuple[str, str], dict[str, dict[str, Any]]]):
        def __init__(self, initial: dict[tuple[str, str], dict[str, dict[str, Any]]]) -> None:
            super().__init__(initial)
            self.get_calls = 0

        def get(self, key: tuple[str, str], default: Any = None) -> Any:
            self.get_calls += 1
            return super().get(key, default)

        def items(self) -> Any:
            raise AssertionError("Unexpected full scan via dm_records.items()")

        def __iter__(self) -> Any:
            raise AssertionError("Unexpected full scan via iter(dm_records)")

        def keys(self) -> Any:
            raise AssertionError("Unexpected full scan via dm_records.keys()")

        def values(self) -> Any:
            raise AssertionError("Unexpected full scan via dm_records.values()")

    mongo_store = _InMemoryMongoCollection()
    pymongo_mod, motor_mod = _build_fake_mongo_deps(mongo_store)
    monkeypatch.setattr(
        doc_mod,
        "_require_optional_dep",
        lambda pkg, _ex: motor_mod if "motor" in pkg else pymongo_mod,
    )

    neo_store = _InMemoryNeo4jStore()
    monkeypatch.setattr(graph_mod, "_require_optional_dep", lambda *_: _build_fake_neo4j(neo_store))

    sf_emu = _SQLiteSnowflakeEmulator()
    sf_mod = MagicMock()
    sf_mod.connect.return_value = sf_emu
    monkeypatch.setattr(
        wh_mod,
        "_require_optional_dep",
        lambda pkg, _ex: (
            sf_mod if pkg == "snowflake.connector" else (pq if "parquet" in pkg else pa)
        ),
    )

    t1 = datetime(2026, 8, 2, 9, 0, tzinfo=UTC)
    dm_seed = [
        Record(
            record_id=i + 1,
            study_key="S_SCAN",
            subject_key=f"SUBJ-{i:03d}",
            visit_id=1,
            form_id=10,
            form_key="DM",
            deleted=False,
            date_created=t1,
            date_modified=t1,
            record_data={"SEX": "F", "COUNTRY": "USA"},
        )
        for i in range(10)
    ]
    ae_rec = Record(
        record_id=1001,
        study_key="S_SCAN",
        subject_key="SUBJ-000",
        visit_id=1,
        form_id=20,
        form_key="AE",
        deleted=False,
        date_created=t1,
        date_modified=t1,
        record_data={"AETERM": "Headache"},
    )
    ae_void = ae_rec.model_copy(update={"deleted": True})
    dm_update_drop_country = dm_seed[0].model_copy(update={"record_data": {"SEX": "F"}})

    def _guard_dm_records(
        sink: Any,
        *,
        seed: dict[tuple[str, str], dict[str, dict[str, Any]]] | None = None,
    ) -> _NoFullScanDict:
        session = doc_mod.get_or_create_sdtm_lineage_session(sink)
        initial = seed if seed is not None else session.dm_records
        assert len(initial) == 10
        guarded = _NoFullScanDict(initial)
        session.dm_records = guarded
        return guarded

    seeded_dm_map: dict[tuple[str, str], dict[str, dict[str, Any]]] = {
        ("S_SCAN", f"SUBJ-{i:03d}"): {
            str(i + 1): {
                "STUDYID": "S_SCAN",
                "DOMAIN": "DM",
                "USUBJID": f"SUBJ-{i:03d}",
                "SEX": "F",
                "COUNTRY": "USA",
            }
        }
        for i in range(10)
    }

    # 1. MongoDB: non-DM write_batch, non-DM reconcile_deleted, and dirty-subject DM update
    m_cfg = MongoDbSinkConfig(
        study_key="S_SCAN",
        uri="mongodb://localhost:27017",
        database="clinical",
        collection="sdtm",
        as_sdtm=True,
        incremental=True,
        state_provider=FileStateProvider(tmp_path / "scan_mongo.json"),
    )
    with MongoDbExportSink(m_cfg) as ms:
        ms.write_batch(dm_seed, batch_id="dm-seed")
        guarded = _guard_dm_records(ms)
        ms.write_batch([ae_rec], batch_id="ae-1")
        assert guarded.get_calls == 0
        ms.reconcile_deleted([ae_void], batch_id="ae-void")
        assert guarded.get_calls == 0
        ms.write_batch([dm_update_drop_country], batch_id="dm-upd")
        assert guarded.get_calls > 0
        assert "COUNTRY" not in mongo_store.docs["S_SCAN/DM/SUBJ-000"]

    # 2. MongoDB non-idempotent DM batch skips prior_dm_keys lookup completely
    m_non_idem_cfg = MongoDbSinkConfig(
        study_key="S_SCAN",
        uri="mongodb://localhost:27017",
        database="clinical",
        collection="sdtm_non_idem",
        as_sdtm=True,
        idempotent=False,
    )
    with MongoDbExportSink(m_non_idem_cfg) as ms_ni:
        guarded_ni = _guard_dm_records(ms_ni, seed=seeded_dm_map)
        ms_ni.write_batch([dm_update_drop_country], batch_id="dm-non-idem")
        assert guarded_ni.get_calls == 0

    # 3. Neo4j: non-DM write_batch, non-idempotent DM write_batch, and dirty-subject DM update
    n_cfg = Neo4jSinkConfig(
        study_key="S_SCAN",
        uri="bolt://localhost:7687",
        auth=("neo4j", "pwd"),  # pragma: allowlist secret
        as_sdtm=True,
        incremental=True,
        state_provider=FileStateProvider(tmp_path / "scan_neo.json"),
    )
    with Neo4jExportSink(n_cfg) as ns:
        ns.write_batch(dm_seed, batch_id="dm-seed")
        guarded_neo = _guard_dm_records(ns)
        ns.write_batch([ae_rec], batch_id="ae-1")
        assert guarded_neo.get_calls == 0
        ns.write_batch([dm_update_drop_country], batch_id="dm-upd")
        assert guarded_neo.get_calls > 0

    n_non_idem_cfg = Neo4jSinkConfig(
        study_key="S_SCAN",
        uri="bolt://localhost:7687",
        auth=("neo4j", "pwd"),  # pragma: allowlist secret
        as_sdtm=True,
        idempotent=False,
    )
    with Neo4jExportSink(n_non_idem_cfg) as ns_ni:
        guarded_neo_ni = _guard_dm_records(ns_ni, seed=seeded_dm_map)
        ns_ni.write_batch([dm_update_drop_country], batch_id="dm-non-idem")
        assert guarded_neo_ni.get_calls == 0

    # 4. Snowflake: non-DM write_batch and dirty-subject DM update
    s_cfg = SnowflakeSinkConfig(
        study_key="S_SCAN",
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
        state_provider=FileStateProvider(tmp_path / "scan_sf.json"),
        local_staging_dir=tmp_path / "scan_sf_stage",
    )
    with SnowflakeExportSink(s_cfg) as ss:
        ss.write_batch(dm_seed, batch_id="dm-seed")
        guarded_sf = _guard_dm_records(ss)
        ss.write_batch([ae_rec], batch_id="ae-1")
        assert guarded_sf.get_calls == 0
        ss.write_batch([dm_update_drop_country], batch_id="dm-upd")
        assert guarded_sf.get_calls > 0
