"""Regression tests for domain-scoped SDTM lineage, target watermarks, and DM sibling voids."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pandas as pd
import pytest

import imednet.integrations.enrichment as enrichment_mod
import imednet_sinks.document as doc_mod
import imednet_sinks.graph as graph_mod
import imednet_sinks.warehouse as wh_mod
from imednet.datadict.cdisc_builders import build_dataset_json_bundle
from imednet.integrations.cdisc_export import export_to_dataset_json as export_to_cdisc_dataset_json
from imednet.integrations.export import (
    TabularDuckDBSink,
    TabularSinkConfig,
    TabularSQLSink,
    _execute_chunked_sql_id_delete,
    export_to_csv,
    export_to_duckdb,
    export_to_duckdb_by_form,
    export_to_excel,
    export_to_json,
    export_to_parquet,
    export_to_sql,
    export_to_sql_by_form,
)
from imednet.integrations.parquet import export_to_hive_parquet
from imednet.integrations.sink_base import SinkConfig, run_streaming_export
from imednet.models.forms import Form
from imednet.models.intervals import FormSummary, Interval
from imednet.models.records import Record
from imednet.models.study_config import MappingRule, StudyConfiguration
from imednet.models.variables import Variable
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
from imednet_workflows.record_mapper import RecordMapper
from imednet_workflows.state_ledger import (
    AirflowStateProvider,
    ExtractionStateLedger,
    FileStateProvider,
)


def _make_clinical_sdk(
    upstream: dict[int, Record],
    *,
    study_key: str = "STUDY_SDTM",
    forms: list[Form] | None = None,
    variables: list[Variable] | None = None,
) -> MagicMock:
    """Build a stateful mock SDK with AE and DM forms/variables and incremental filtering."""
    resolved_forms = forms or [
        Form(
            form_id=301,
            form_key="AE",
            form_name="Adverse Events",
            form_type="Standard",
            date_created="2026-01-01T00:00:00Z",
            date_modified="2026-01-01T00:00:00Z",
        ),
        Form(
            form_id=310,
            form_key="DM_CORE",
            form_name="Demographics Core",
            form_type="Standard",
            date_created="2026-01-01T00:00:00Z",
            date_modified="2026-01-01T00:00:00Z",
        ),
        Form(
            form_id=311,
            form_key="DM_EXT",
            form_name="Demographics Extended",
            form_type="Standard",
            date_created="2026-01-01T00:00:00Z",
            date_modified="2026-01-01T00:00:00Z",
        ),
    ]
    resolved_vars = variables or [
        Variable(
            variable_id=1,
            variable_name="AETERM",
            label="Reported Term for the Adverse Event",
            variable_type="text",
            form_id=301,
            form_key="AE",
        ),
        Variable(
            variable_id=2,
            variable_name="SEX",
            label="Sex",
            variable_type="text",
            form_id=310,
            form_key="DM_CORE",
        ),
        Variable(
            variable_id=3,
            variable_name="AGE",
            label="Age",
            variable_type="integer",
            form_id=310,
            form_key="DM_CORE",
        ),
        Variable(
            variable_id=4,
            variable_name="RACE",
            label="Race",
            variable_type="text",
            form_id=311,
            form_key="DM_EXT",
        ),
    ]
    intervals = [
        Interval(
            interval_id=401,
            interval_name="Visit 1",
            interval_sequence=1,
            interval_description="Visit 1",
            interval_group_name="Core",
            date_created="2026-01-01T00:00:00Z",
            date_modified="2026-01-01T00:00:00Z",
            forms=[
                FormSummary(form_id=f.form_id, form_key=f.form_key, form_name=f.form_name)
                for f in resolved_forms
            ],
        )
    ]

    def _list_records(sk_arg: str | None = None, **kw: Any) -> Any:
        from imednet.integrations.sink_base import (
            extract_record_timestamp,
            normalize_watermark_datetime,
        )

        target_sk = str(sk_arg or kw.get("studyKey") or study_key)
        items = [r for r in upstream.values() if r.study_key == target_sk]
        if kw.get("deleted") is False:
            items = [r for r in items if not r.deleted]
        elif kw.get("deleted") is True:
            items = [r for r in items if r.deleted]
        if kw.get("formId") is not None:
            raw_fids = kw["formId"]
            if isinstance(raw_fids, tuple) and len(raw_fids) == 2 and raw_fids[0] in ("==", "="):
                fids = {int(raw_fids[1])}
            elif isinstance(raw_fids, (list, tuple, set)):
                fids = {int(x) for x in raw_fids}
            else:
                fids = {int(raw_fids)}
            items = [r for r in items if r.form_id in fids]
        raw_dm_bound = kw.get("dateModified") if "dateModified" in kw else kw.get("date_modified")
        if raw_dm_bound is not None:
            dm_bounds = list(raw_dm_bound) if isinstance(raw_dm_bound, list) else [raw_dm_bound]
            for bnd in dm_bounds:
                op, raw_ts = (
                    (bnd[0], bnd[1]) if isinstance(bnd, tuple) and len(bnd) == 2 else (">=", bnd)
                )
                wm_dt = normalize_watermark_datetime(raw_ts)
                if wm_dt is not None:
                    if op == ">=":
                        items = [
                            r
                            for r in items
                            if (ts := extract_record_timestamp(r)) is not None and ts >= wm_dt
                        ]
                    elif op == ">":
                        items = [
                            r
                            for r in items
                            if (ts := extract_record_timestamp(r)) is not None and ts > wm_dt
                        ]
        flt = str(kw.get("filter", "") or "")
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
        return iter([r.model_copy(deep=True) for r in items])

    sdk = MagicMock()
    sdk.get_forms.return_value = resolved_forms
    sdk.forms.list.return_value = resolved_forms
    sdk.get_intervals.return_value = intervals
    sdk.get_variables.return_value = resolved_vars
    sdk.variables.list.side_effect = lambda **kw: (
        [
            v
            for v in resolved_vars
            if v.form_id in (kw["formId"] if isinstance(kw["formId"], list) else [kw["formId"]])
        ]
        if "formId" in kw
        else list(resolved_vars)
    )
    sdk.records.list.side_effect = _list_records
    return sdk


class _InMemoryMongoCollection:
    """Stateful in-memory MongoDB collection supporting sync and async pymongo/motor operations."""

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

    def _apply_one_op(self, op: Any) -> None:
        op_name = type(op).__name__
        flt = getattr(op, "_filter", {})
        if op_name == "DeleteMany":
            to_del = [k for k, d in list(self.docs.items()) if self._matches(d, flt)]
            for k in to_del:
                del self.docs[k]
            return
        if op_name == "ReplaceOne":
            replacement = dict(getattr(op, "_doc", {}))
            matched_key = next((k for k, d in self.docs.items() if self._matches(d, flt)), None)
            if matched_key is None:
                matched_key = replacement.get("_id")
                if matched_key is None:
                    self._auto_id += 1
                    matched_key = f"auto_{self._auto_id}"
            replacement["_id"] = matched_key
            self.docs[matched_key] = replacement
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
                base_doc: dict[str, Any] = {
                    k: v for k, v in flt.items() if not str(k).startswith("$")
                }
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
            self._apply_one_op(op)
        res = MagicMock()
        res.upserted_count = len(ops)
        return res

    def delete_many(self, flt: dict[str, Any]) -> Any:
        to_del = [k for k, d in list(self.docs.items()) if self._matches(d, flt)]
        for k in to_del:
            del self.docs[k]
        res = MagicMock()
        res.deleted_count = len(to_del)
        return res

    def find(
        self, flt: dict[str, Any] | None = None, projection: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        matched = [dict(d) for d in self.docs.values() if not flt or self._matches(d, flt)]
        if not projection:
            return matched
        keep = {k for k, flag in projection.items() if flag}
        drop_id = projection.get("_id") == 0
        out: list[dict[str, Any]] = []
        for doc in matched:
            proj = {k: v for k, v in doc.items() if (not keep or k in keep or k == "_id")}
            if drop_id:
                proj.pop("_id", None)
            out.append(proj)
        return out


class _AsyncMongoCollectionAdapter:
    """Async adapter wrapping _InMemoryMongoCollection for AsyncMongoDbExportSink."""

    def __init__(self, inner: _InMemoryMongoCollection) -> None:
        self._inner = inner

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

        class _AsyncCursor:
            def __aiter__(self) -> Any:
                self._iter = iter(rows)
                return self

            async def __anext__(self) -> dict[str, Any]:
                try:
                    return next(self._iter)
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


def _build_fake_pymongo_and_motor(
    store: _InMemoryMongoCollection,
) -> tuple[Any, Any]:
    pymongo_mod = MagicMock()
    pymongo_mod.UpdateOne.side_effect = lambda flt, doc, upsert=False: _FakeMongoOp(
        "UpdateOne", flt, doc, upsert
    )
    pymongo_mod.ReplaceOne.side_effect = lambda flt, doc, upsert=False: _FakeMongoOp(
        "ReplaceOne", flt, doc, upsert
    )
    pymongo_mod.DeleteMany.side_effect = lambda flt: _FakeMongoOp("DeleteMany", flt)

    db_sync = MagicMock()
    db_sync.__getitem__.return_value = store
    client_sync = MagicMock()
    client_sync.__getitem__.return_value = db_sync
    pymongo_mod.MongoClient.return_value = client_sync

    async_col = _AsyncMongoCollectionAdapter(store)

    class _FakeAsyncAdmin:
        async def command(self, *_a: Any, **_kw: Any) -> dict[str, int]:
            return {"ok": 1}

    class _FakeAsyncDb:
        def __getitem__(self, _name: str) -> _AsyncMongoCollectionAdapter:
            return async_col

    class _FakeAsyncMongoClient:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            self.admin = _FakeAsyncAdmin()

        def __getitem__(self, _name: str) -> _FakeAsyncDb:
            return _FakeAsyncDb()

        async def close(self) -> None:
            return None

    pymongo_mod.AsyncMongoClient = _FakeAsyncMongoClient
    motor_mod = MagicMock()
    motor_mod.AsyncIOMotorClient = _FakeAsyncMongoClient
    return pymongo_mod, motor_mod


class _InMemoryNeo4jStore:
    """Stateful in-memory Neo4j node store supporting MERGE, SET, MAX(--SEQ), and DETACH DELETE."""

    def __init__(self) -> None:
        self.nodes: list[tuple[set[str], dict[str, Any]]] = []
        self.queries: list[str] = []

    def execute_cypher(self, query: str, **params: Any) -> list[dict[str, Any]]:
        self.queries.append(query)
        q_norm = " ".join(query.split())
        if q_norm.startswith("CREATE CONSTRAINT"):
            return []

        # Target watermark seeding query:
        # MATCH (r:Record {STUDYID: $study_key, DOMAIN: $domain}) ... RETURN r.USUBJID AS usubjid, max(r.AESEQ) AS max_seq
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
                iv = int(raw_val)
                grouped[str(usub)] = max(grouped.get(str(usub), 0), iv)
            return [{"usubjid": u, "max_seq": s} for u, s in grouped.items()]

        # Superseded / composite-key SDTM delete:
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

        # Reconcile delete (with or without CALL { ... UNION ... }):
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

        # Batch write query: UNWIND $rows AS row MERGE (r:...) / CREATE (r:Record) SET r += row or SET r = row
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


def _build_fake_neo4j_module(store: _InMemoryNeo4jStore) -> Any:
    class _SyncSession:
        def __enter__(self) -> _SyncSession:
            return self

        def __exit__(self, *_a: Any) -> bool:
            return False

        def run(self, query: str, **params: Any) -> list[dict[str, Any]]:
            return store.execute_cypher(query, **params)

    class _SyncDriver:
        def verify_connectivity(self) -> None:
            return None

        def session(self, **_kw: Any) -> _SyncSession:
            return _SyncSession()

        def close(self) -> None:
            return None

    class _AsyncResult:
        def __init__(self, rows: list[dict[str, Any]]) -> None:
            self._rows = rows

        def __aiter__(self) -> Any:
            self._it = iter(self._rows)
            return self

        async def __anext__(self) -> dict[str, Any]:
            try:
                return next(self._it)
            except StopIteration as exc:
                raise StopAsyncIteration from exc

    class _AsyncSession:
        async def __aenter__(self) -> _AsyncSession:
            return self

        async def __aexit__(self, *_a: Any) -> bool:
            return False

        async def run(self, query: str, **params: Any) -> _AsyncResult:
            return _AsyncResult(store.execute_cypher(query, **params))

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
    """SQLite-backed Snowflake emulator enforcing exact live column schemas (no phantom RECORD_ID)."""

    def __init__(self) -> None:
        import pyarrow.parquet as pq

        self._pq = pq
        self.conn = sqlite3.connect(":memory:", check_same_thread=False)
        self.staged_files: dict[str, Path] = {}
        self.executed_sql: list[str] = []

    def _table_columns(self, table_name: str) -> list[tuple[str, str]]:
        rows = self.conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
        return [(str(r[1]), str(r[2]) or "VARCHAR") for r in rows]

    def cursor(self) -> _SQLiteSnowflakeCursor:
        return _SQLiteSnowflakeCursor(self)

    def close(self) -> None:
        return None

    def read_table_df(self, table_name: str) -> pd.DataFrame:
        cols = self._table_columns(table_name)
        if not cols:
            return pd.DataFrame()
        return pd.read_sql_query(f'SELECT * FROM "{table_name}"', self.conn)


class _SQLiteSnowflakeCursor:
    def __init__(self, emu: _SQLiteSnowflakeEmulator) -> None:
        self._emu = emu
        self._rows: list[tuple[Any, ...]] = []
        self.rowcount: int = 0

    def close(self) -> None:
        return None

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)

    def execute(self, sql: str, params: tuple[Any, ...] | list[Any] | None = None) -> None:
        self._emu.executed_sql.append(sql)
        q = " ".join(sql.split())
        p_tuple = tuple(params or ())

        if "INFORMATION_SCHEMA.COLUMNS" in q:
            if p_tuple:
                tbl_name = str(p_tuple[-1])
            else:
                m_tn = re.search(r"TABLE_NAME\s*=\s*'([^']+)'", q)
                tbl_name = m_tn.group(1) if m_tn else ""
            self._rows = self._emu._table_columns(tbl_name)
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
                r'ALTER TABLE "[^"]+"\."[^"]+"\."([^"]+)" ADD COLUMN (IF NOT EXISTS )?"([^"]+)" ([A-Z0-9_()]+)',
                q,
            )
            assert m_alt is not None
            tbl_name, col_name, col_type = m_alt.group(1), m_alt.group(3), m_alt.group(4)
            existing = {c.upper() for c, _ in self._emu._table_columns(tbl_name)}
            if col_name.upper() not in existing:
                self._emu.conn.execute(
                    f'ALTER TABLE "{tbl_name}" ADD COLUMN "{col_name}" {col_type}'
                )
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
            df = self._emu._pq.read_table(staged_path).to_pandas()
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

        # Translate Snowflake three-part table name, TO_VARCHAR, and %s placeholders to SQLite
        sqlite_q = re.sub(r'"[^"]+"\."[^"]+"\."([^"]+)"', r'"\1"', q)
        sqlite_q = re.sub(r'TRY_TO_NUMBER\("([^"]+)"\)', r'CAST("\1" AS INTEGER)', sqlite_q)
        sqlite_q = re.sub(r'TO_VARCHAR\("([^"]+)"\)', r'CAST("\1" AS TEXT)', sqlite_q)
        sqlite_q = sqlite_q.replace("%s", "?")
        cur = self._emu.conn.execute(sqlite_q, p_tuple)
        if sqlite_q.lstrip().upper().startswith("SELECT"):
            self._rows = cur.fetchall()
            self.rowcount = len(self._rows)
        else:
            self._emu.conn.commit()
            self._rows = []
            self.rowcount = cur.rowcount


def test_full_to_incremental_sdtm_target_watermark_seeding_and_composite_reconcile(
    tmp_path: Path,
) -> None:
    """AC 1, Req 1, Req 2, Req 4: Full sync omits RECORD_ID; incremental seeds AESEQ=3 and reconciles baseline voids."""
    pytest.importorskip("pyarrow")
    pytest.importorskip("openpyxl")
    duckdb = pytest.importorskip("duckdb")
    import pyarrow.parquet as pq

    t1 = datetime(2026, 7, 1, 9, 0, tzinfo=UTC)
    t2 = datetime(2026, 7, 1, 10, 0, tzinfo=UTC)
    t3 = datetime(2026, 7, 1, 11, 0, tzinfo=UTC)

    upstream = {
        1: Record(
            record_id=1,
            study_key="STUDY_AC1",
            subject_key="SUBJ-01",
            visit_id=401,
            form_id=301,
            form_key="AE",
            deleted=False,
            date_created=t1,
            date_modified=t1,
            record_data={"AETERM": "Baseline Headache"},
        ),
        2: Record(
            record_id=2,
            study_key="STUDY_AC1",
            subject_key="SUBJ-01",
            visit_id=401,
            form_id=301,
            form_key="AE",
            deleted=False,
            date_created=t2,
            date_modified=t2,
            record_data={"AETERM": "Baseline Nausea"},
        ),
    }
    sdk = _make_clinical_sdk(upstream, study_key="STUDY_AC1")

    # --- Phase A: Standalone full sync (no ledger) omits RECORD_ID across all 7 file/SQL sinks + Dataset-JSON ---
    p_dir = tmp_path / "phase_ab"
    p_dir.mkdir()
    csv_p = p_dir / "ae.csv"
    xl_p = p_dir / "ae.xlsx"
    pq_p = p_dir / "ae.parquet"
    hive_p = p_dir / "hive"
    json_p = p_dir / "ae.json"
    sql_db = p_dir / "ae.sqlite"
    sql_uri = f"sqlite:///{sql_db}"
    ddb_p = p_dir / "ae.duckdb"
    dsjson_p = p_dir / "ae_dataset.json"

    full_kw: dict[str, Any] = {"as_sdtm": True, "sdtm_domain": "AE"}
    export_to_csv(sdk, "STUDY_AC1", str(csv_p), quality_gate_enabled=False, **full_kw)
    export_to_excel(sdk, "STUDY_AC1", str(xl_p), **full_kw)
    export_to_parquet(sdk, "STUDY_AC1", str(pq_p), **full_kw)
    export_to_hive_parquet(
        sdk,
        "STUDY_AC1",
        str(hive_p),
        config=SinkConfig(study_key="STUDY_AC1", as_sdtm=True, sdtm_domain="AE"),
    )
    export_to_json(sdk, "STUDY_AC1", str(json_p), **full_kw)
    export_to_sql(sdk, "STUDY_AC1", "ae", sql_uri, quality_gate_enabled=False, **full_kw)
    export_to_duckdb(sdk, "STUDY_AC1", str(ddb_p), "ae", **full_kw)
    export_to_cdisc_dataset_json(sdk, "STUDY_AC1", dsjson_p, domain="AE")

    def _read_all_seven() -> dict[str, pd.DataFrame]:
        hive_files = sorted((hive_p / "study_key=STUDY_AC1" / "form_key=AE").rglob("*.parquet"))
        with sqlite3.connect(sql_db) as s_con:
            sql_df = pd.read_sql_query("SELECT * FROM ae", s_con)
        with duckdb.connect(str(ddb_p)) as d_con:
            ddb_df = d_con.execute("SELECT * FROM ae").df()
        return {
            "csv": pd.read_csv(csv_p),
            "excel": pd.read_excel(xl_p),
            "parquet": pd.read_parquet(pq_p),
            "hive": pd.concat(
                [pq.read_table(f).to_pandas() for f in hive_files], ignore_index=True
            ),
            "json": pd.DataFrame(json.loads(json_p.read_text(encoding="utf-8"))),
            "sql": sql_df,
            "duckdb": ddb_df,
        }

    baseline_dfs = _read_all_seven()
    for sink_name, df in baseline_dfs.items():
        assert "RECORD_ID" not in df.columns, (
            f"{sink_name} leaked RECORD_ID on standalone full sync"
        )
        assert sorted(df["AESEQ"].astype(int).tolist()) == [1, 2], (
            f"{sink_name} baseline AESEQ mismatch"
        )

    # --- Phase B: Incremental sync after standalone full sync (fresh ledger with zero watermarks) ---
    upstream[3] = Record(
        record_id=3,
        study_key="STUDY_AC1",
        subject_key="SUBJ-01",
        visit_id=401,
        form_id=301,
        form_key="AE",
        deleted=False,
        date_created=t3,
        date_modified=t3,
        record_data={"AETERM": "Incremental Migraine"},
    )
    fresh_ledger_dir = p_dir / "fresh_ledgers"
    inc_kw: dict[str, Any] = {
        "as_sdtm": True,
        "sdtm_domain": "AE",
        "incremental": True,
        "modified_since": "2026-07-01T10:30:00Z",
        "ledger_path": str(fresh_ledger_dir),
    }
    export_to_csv(sdk, "STUDY_AC1", str(csv_p), quality_gate_enabled=False, **inc_kw)
    export_to_excel(sdk, "STUDY_AC1", str(xl_p), **inc_kw)
    export_to_parquet(sdk, "STUDY_AC1", str(pq_p), **inc_kw)
    export_to_hive_parquet(
        sdk,
        "STUDY_AC1",
        str(hive_p),
        config=SinkConfig(
            study_key="STUDY_AC1",
            as_sdtm=True,
            sdtm_domain="AE",
            incremental=True,
            modified_since="2026-07-01T10:30:00Z",
            state_provider=FileStateProvider(ledger_path=p_dir / "hive_fresh_ledger.json"),
        ),
    )
    export_to_json(sdk, "STUDY_AC1", str(json_p), **inc_kw)
    export_to_sql(sdk, "STUDY_AC1", "ae", sql_uri, quality_gate_enabled=False, **inc_kw)
    export_to_duckdb(sdk, "STUDY_AC1", str(ddb_p), "ae", **inc_kw)
    export_to_cdisc_dataset_json(
        sdk,
        "STUDY_AC1",
        dsjson_p,
        domain="AE",
        incremental=True,
        modified_since="2026-07-01T10:30:00Z",
        state_provider=FileStateProvider(ledger_path=p_dir / "dsjson_fresh_ledger.json"),
    )

    seeded_dfs = _read_all_seven()
    for sink_name, df in seeded_dfs.items():
        ordered = df.sort_values("AESEQ")
        assert ordered["AESEQ"].astype(int).tolist() == [1, 2, 3], (
            f"{sink_name} failed to preserve baseline AESEQ=[1,2] and assign AESEQ=3"
        )
        assert ordered["AETERM"].tolist() == [
            "Baseline Headache",
            "Baseline Nausea",
            "Incremental Migraine",
        ], f"{sink_name} corrupted AETERM values"

    ds_payload = json.loads(dsjson_p.read_text(encoding="utf-8"))
    ds_cols = [item["name"] for item in ds_payload["columns"]]
    ds_df = pd.DataFrame(ds_payload["rows"], columns=ds_cols).sort_values("AESEQ")
    assert ds_df["AESEQ"].astype(int).tolist() == [1, 2, 3]

    # --- Phase C: Full sync WITH state_provider persists lineage (Req 1), and incremental void deletes
    #     baseline RECORD_ID-less rows via composite SDTM keys without reusing voided AESEQ (Req 4) ---
    del upstream[3]
    c_dir = tmp_path / "phase_c"
    c_dir.mkdir()
    c_ledgers = c_dir / "ledgers"
    c_csv = c_dir / "ae.csv"
    c_pq = c_dir / "ae.parquet"
    c_xl = c_dir / "ae.xlsx"
    c_json = c_dir / "ae.json"
    c_hive = c_dir / "hive"
    c_sql_db = c_dir / "ae.sqlite"
    c_sql_uri = f"sqlite:///{c_sql_db}"
    c_ddb = c_dir / "ae.duckdb"
    hive_ledger = FileStateProvider(ledger_path=c_dir / "hive_full_ledger.json")

    full_stateful_kw: dict[str, Any] = {
        "as_sdtm": True,
        "sdtm_domain": "AE",
        "incremental": False,
        "ledger_path": str(c_ledgers),
    }
    export_to_csv(sdk, "STUDY_AC1", str(c_csv), quality_gate_enabled=False, **full_stateful_kw)
    export_to_parquet(sdk, "STUDY_AC1", str(c_pq), **full_stateful_kw)
    export_to_excel(sdk, "STUDY_AC1", str(c_xl), **full_stateful_kw)
    export_to_json(sdk, "STUDY_AC1", str(c_json), **full_stateful_kw)
    export_to_sql(sdk, "STUDY_AC1", "ae", c_sql_uri, quality_gate_enabled=False, **full_stateful_kw)
    export_to_duckdb(sdk, "STUDY_AC1", str(c_ddb), "ae", **full_stateful_kw)
    export_to_hive_parquet(
        sdk,
        "STUDY_AC1",
        str(c_hive),
        config=SinkConfig(
            study_key="STUDY_AC1",
            as_sdtm=True,
            sdtm_domain="AE",
            incremental=False,
            state_provider=hive_ledger,
        ),
    )

    # Verify Req 1: full sync omitted RECORD_ID from data rows while persisting lineage & watermarks!
    assert "RECORD_ID" not in pd.read_csv(c_csv).columns
    hive_state_bundle = hive_ledger.get_sdtm_lineage("STUDY_AC1", "hive_parquet_AE")
    assert hive_state_bundle["sdtm_seq_watermarks"] == {"AE:SUBJ-01": 2}
    assert set(hive_state_bundle["sdtm_lineage"]) == {"1", "2"}

    # Directly verify Req 4 helper return counts when RECORD_ID column is absent from baseline tables:
    sql_cfg = TabularSinkConfig(
        study_key="STUDY_AC1",
        as_sdtm=True,
        sdtm_domain="AE",
        incremental=True,
    )
    import sqlalchemy as sa

    sa_eng = sa.create_engine(c_sql_uri)
    try:
        with TabularSQLSink("ae", sa_eng, sql_cfg) as check_sql_sink:
            deleted_sql = _execute_chunked_sql_id_delete(
                check_sql_sink.engine,
                "ae",
                ("RECORD_ID", "record_id", "recordId"),
                ["1"],
                study_key="STUDY_AC1",
            )
            assert deleted_sql == 0
    finally:
        sa_eng.dispose()

    with TabularDuckDBSink(c_ddb, "ae", sql_cfg) as check_ddb_sink:
        assert check_ddb_sink._delete_record_ids([1]) == 0

    # Void baseline record_id=1 (AESEQ=1) and add record_id=3 -> must delete AESEQ=1 via composite
    # key fallback, retain AESEQ=2, and assign AESEQ=3 (never reusing voided AESEQ=1!).
    t4 = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)
    upstream[1] = upstream[1].model_copy(update={"deleted": True, "date_modified": t4})
    upstream[3] = Record(
        record_id=3,
        study_key="STUDY_AC1",
        subject_key="SUBJ-01",
        visit_id=401,
        form_id=301,
        form_key="AE",
        deleted=False,
        date_created=t4,
        date_modified=t4,
        record_data={"AETERM": "Post-Void Dizziness"},
    )
    inc_c_kw: dict[str, Any] = {
        "as_sdtm": True,
        "sdtm_domain": "AE",
        "incremental": True,
        "modified_since": "2026-07-01T11:30:00Z",
        "ledger_path": str(c_ledgers),
    }
    export_to_csv(sdk, "STUDY_AC1", str(c_csv), quality_gate_enabled=False, **inc_c_kw)
    export_to_parquet(sdk, "STUDY_AC1", str(c_pq), **inc_c_kw)
    export_to_excel(sdk, "STUDY_AC1", str(c_xl), **inc_c_kw)
    export_to_json(sdk, "STUDY_AC1", str(c_json), **inc_c_kw)
    export_to_sql(sdk, "STUDY_AC1", "ae", c_sql_uri, quality_gate_enabled=False, **inc_c_kw)
    export_to_duckdb(sdk, "STUDY_AC1", str(c_ddb), "ae", **inc_c_kw)
    export_to_hive_parquet(
        sdk,
        "STUDY_AC1",
        str(c_hive),
        config=SinkConfig(
            study_key="STUDY_AC1",
            as_sdtm=True,
            sdtm_domain="AE",
            incremental=True,
            modified_since="2026-07-01T11:30:00Z",
            state_provider=hive_ledger,
        ),
    )

    c_hive_files = sorted((c_hive / "study_key=STUDY_AC1" / "form_key=AE").rglob("*.parquet"))
    with sqlite3.connect(c_sql_db) as s_con:
        c_sql_df = pd.read_sql_query("SELECT * FROM ae", s_con)
    with duckdb.connect(str(c_ddb)) as d_con:
        c_ddb_df = d_con.execute("SELECT * FROM ae").df()
    c_results = {
        "csv": pd.read_csv(c_csv),
        "parquet": pd.read_parquet(c_pq),
        "excel": pd.read_excel(c_xl),
        "json": pd.DataFrame(json.loads(c_json.read_text(encoding="utf-8"))),
        "sql": c_sql_df,
        "duckdb": c_ddb_df,
        "hive": pd.concat([pq.read_table(f).to_pandas() for f in c_hive_files], ignore_index=True),
    }
    for sink_name, df in c_results.items():
        ordered = df.sort_values("AESEQ")
        assert ordered["AESEQ"].astype(int).tolist() == [2, 3], (
            f"{sink_name} failed composite void deletion or reused voided AESEQ=1"
        )
        assert ordered["AETERM"].tolist() == ["Baseline Nausea", "Post-Void Dizziness"]


@pytest.mark.parametrize("is_async", [False, True])
def test_plugin_sinks_full_to_incremental_seeding_and_composite_void_reconcile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    is_async: bool,
) -> None:
    """AC 2, Req 1, Req 2, Req 4: Neo4j, Snowflake, and MongoDB seed target watermarks and delete baseline voids."""
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")

    mongo_store = _InMemoryMongoCollection()
    pymongo_mod, motor_mod = _build_fake_pymongo_and_motor(mongo_store)
    monkeypatch.setattr(
        doc_mod,
        "_require_optional_dep",
        lambda pkg, _ex: motor_mod if "motor" in pkg else pymongo_mod,
    )

    neo_store = _InMemoryNeo4jStore()
    neo4j_mod = _build_fake_neo4j_module(neo_store)
    monkeypatch.setattr(graph_mod, "_require_optional_dep", lambda *_: neo4j_mod)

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

    t1 = datetime(2026, 7, 2, 9, 0, tzinfo=UTC)
    t2 = datetime(2026, 7, 2, 10, 0, tzinfo=UTC)
    t3 = datetime(2026, 7, 2, 11, 0, tzinfo=UTC)
    r1 = Record(
        record_id=1,
        study_key="STUDY_PLUG",
        subject_key="SUBJ-01",
        visit_id=401,
        form_id=301,
        form_key="AE",
        deleted=False,
        date_created=t1,
        date_modified=t1,
        record_data={"AETERM": "Baseline Chills"},
    )
    r2 = Record(
        record_id=2,
        study_key="STUDY_PLUG",
        subject_key="SUBJ-01",
        visit_id=401,
        form_id=301,
        form_key="AE",
        deleted=False,
        date_created=t2,
        date_modified=t2,
        record_data={"AETERM": "Baseline Cough"},
    )
    r3 = Record(
        record_id=3,
        study_key="STUDY_PLUG",
        subject_key="SUBJ-01",
        visit_id=401,
        form_id=301,
        form_key="AE",
        deleted=False,
        date_created=t3,
        date_modified=t3,
        record_data={"AETERM": "Incremental Fatigue"},
    )

    mongo_ledger = FileStateProvider(ledger_path=tmp_path / f"mongo_ledger_{is_async}.json")
    neo_ledger = FileStateProvider(ledger_path=tmp_path / f"neo_ledger_{is_async}.json")
    sf_ledger = FileStateProvider(ledger_path=tmp_path / f"sf_ledger_{is_async}.json")

    def _make_configs(
        *, incremental: bool, with_ledger: bool
    ) -> tuple[MongoDbSinkConfig, Neo4jSinkConfig, SnowflakeSinkConfig]:
        m_cfg = MongoDbSinkConfig(
            study_key="STUDY_PLUG",
            uri="mongodb://localhost:27017",
            database="clinical",
            collection="ae",
            as_sdtm=True,
            sdtm_domain="AE",
            incremental=incremental,
            state_provider=mongo_ledger if with_ledger else None,
        )
        n_cfg = Neo4jSinkConfig(
            study_key="STUDY_PLUG",
            uri="bolt://localhost:7687",
            auth=("neo4j", "pwd"),
            as_sdtm=True,
            sdtm_domain="AE",
            incremental=incremental,
            state_provider=neo_ledger if with_ledger else None,
        )
        s_cfg = SnowflakeSinkConfig(
            study_key="STUDY_PLUG",
            account="acct",
            user="usr",
            password="pwd",  # pragma: allowlist secret
            database="CLINICAL",
            schema="SDTM",
            warehouse="WH",
            stage="STG",
            table="AE",
            as_sdtm=True,
            sdtm_domain="AE",
            incremental=incremental,
            state_provider=sf_ledger if with_ledger else None,
            local_staging_dir=tmp_path / f"sf_stg_{is_async}",
        )
        return m_cfg, n_cfg, s_cfg

    def _drive_batch(
        m_cfg: MongoDbSinkConfig,
        n_cfg: Neo4jSinkConfig,
        s_cfg: SnowflakeSinkConfig,
        *,
        writes: list[Record],
        void_recs: list[Record],
    ) -> None:
        if not is_async:
            with MongoDbExportSink(m_cfg) as m_s:
                if writes:
                    m_s.write_batch(writes, batch_id="b1")
                if void_recs:
                    m_s.reconcile_deleted(void_recs, batch_id="b_del")
            with Neo4jExportSink(n_cfg) as n_s:
                if writes:
                    n_s.write_batch(writes, batch_id="b1")
                if void_recs:
                    n_s.reconcile_deleted(void_recs, batch_id="b_del")
            with SnowflakeExportSink(s_cfg) as s_s:
                if writes:
                    s_s.write_batch(writes, batch_id="b1")
                if void_recs:
                    s_s.reconcile_deleted(void_recs, batch_id="b_del")
            return

        async def _run_async() -> None:
            async with AsyncMongoDbExportSink(m_cfg) as am_s:
                if writes:
                    await am_s.write_batch(writes, batch_id="b1")
                if void_recs:
                    await am_s.reconcile_deleted(void_recs, batch_id="b_del")
            async with AsyncNeo4jExportSink(n_cfg) as an_s:
                if writes:
                    await an_s.write_batch(writes, batch_id="b1")
                if void_recs:
                    await an_s.reconcile_deleted(void_recs, batch_id="b_del")
            async with AsyncSnowflakeExportSink(s_cfg) as as_s:
                if writes:
                    await as_s.write_batch(writes, batch_id="b1")
                if void_recs:
                    await as_s.reconcile_deleted(void_recs, batch_id="b_del")

        asyncio.run(_run_async())

    # 1) Full sync WITH state_provider: omits RECORD_ID on baseline target rows/nodes/docs while persisting lineage!
    m_c1, n_c1, s_c1 = _make_configs(incremental=False, with_ledger=True)
    _drive_batch(m_c1, n_c1, s_c1, writes=[r1, r2], void_recs=[])

    assert len(mongo_store.docs) == 2
    assert len(neo_store.nodes) == 2
    assert all("RECORD_ID" not in d for d in mongo_store.docs.values())
    assert all("RECORD_ID" not in props for _, props in neo_store.nodes)
    sf_baseline_df = sf_emu.read_table_df("AE")
    assert "RECORD_ID" not in sf_baseline_df.columns
    assert sorted(sf_baseline_df["AESEQ"].astype(int).tolist()) == [1, 2]
    assert neo_ledger.get_sdtm_lineage("STUDY_PLUG", "records")["sdtm_seq_watermarks"] == {
        "AE:SUBJ-01": 2
    }

    # 2) Incremental void reconciliation after full sync: deletes baseline record_id=1 (AESEQ=1) without
    #    any SQL error on missing RECORD_ID in Snowflake or missing RECORD_ID property in Neo4j!
    m_c2, n_c2, s_c2 = _make_configs(incremental=True, with_ledger=True)
    _drive_batch(
        m_c2,
        n_c2,
        s_c2,
        writes=[],
        void_recs=[r1.model_copy(update={"deleted": True})],
    )

    assert [int(d["AESEQ"]) for d in mongo_store.docs.values()] == [2]
    assert [int(props["AESEQ"]) for _, props in neo_store.nodes] == [2]
    sf_after_void = sf_emu.read_table_df("AE")
    assert sf_after_void["AESEQ"].astype(int).tolist() == [2]
    # Verify Snowflake never issued `WHERE "RECORD_ID" IN` when RECORD_ID column did not exist!
    assert not any('WHERE "RECORD_ID" IN' in sql for sql in sf_emu.executed_sql)

    # 3) Target watermark seeding WITHOUT ledger watermarks: fresh incremental sinks against existing
    #    target state (max AESEQ=2) must seed AESEQ=2 from target and assign AESEQ=3 to r3!
    m_c3, n_c3, s_c3 = _make_configs(incremental=True, with_ledger=False)
    _drive_batch(m_c3, n_c3, s_c3, writes=[r3], void_recs=[])

    assert sorted(int(d["AESEQ"]) for d in mongo_store.docs.values()) == [2, 3]
    assert sorted(int(props["AESEQ"]) for _, props in neo_store.nodes) == [2, 3]
    sf_seeded = sf_emu.read_table_df("AE").sort_values("AESEQ")
    assert sf_seeded["AESEQ"].astype(int).tolist() == [2, 3]
    assert sf_seeded["AETERM"].tolist() == ["Baseline Cough", "Incremental Fatigue"]
    sf_emu.close()


def test_sibling_aware_dm_void_reconciliation_across_all_subject_sinks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC 3 & Req 5: Voiding 1 of 2 contributing DM Records prunes lineage and retains 1 updated DM row across all sinks."""
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    pytest.importorskip("openpyxl")
    duckdb = pytest.importorskip("duckdb")

    t1 = datetime(2026, 7, 3, 9, 0, tzinfo=UTC)
    t2 = datetime(2026, 7, 3, 10, 0, tzinfo=UTC)
    t3 = datetime(2026, 7, 3, 11, 0, tzinfo=UTC)

    upstream = {
        1: Record(
            record_id=1,
            study_key="STUDY_DM",
            subject_key="SUBJ-01",
            visit_id=401,
            form_id=310,
            form_key="DM_CORE",
            deleted=False,
            date_created=t1,
            date_modified=t1,
            record_data={"SEX": "F", "AGE": 41},
        ),
        2: Record(
            record_id=2,
            study_key="STUDY_DM",
            subject_key="SUBJ-01",
            visit_id=401,
            form_id=311,
            form_key="DM_EXT",
            deleted=False,
            date_created=t1,
            date_modified=t1,
            record_data={"RACE": "ASIAN"},
        ),
    }
    study_cfg_dm = StudyConfiguration(
        study_key="STUDY_DM",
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
        lambda sk: study_cfg_dm if sk == "STUDY_DM" else None,
    )
    sdk = _make_clinical_sdk(upstream, study_key="STUDY_DM")

    mongo_store = _InMemoryMongoCollection()
    pymongo_mod, _ = _build_fake_pymongo_and_motor(mongo_store)
    monkeypatch.setattr(doc_mod, "_require_optional_dep", lambda *_: pymongo_mod)

    neo_store = _InMemoryNeo4jStore()
    monkeypatch.setattr(
        graph_mod, "_require_optional_dep", lambda *_: _build_fake_neo4j_module(neo_store)
    )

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

    ledgers_dir = tmp_path / "dm_ledgers"
    csv_p = tmp_path / "dm.csv"
    xl_p = tmp_path / "dm.xlsx"
    pq_p = tmp_path / "dm.parquet"
    hive_p = tmp_path / "hive_dm"
    json_p = tmp_path / "dm.json"
    sql_db = tmp_path / "dm.sqlite"
    sql_uri = f"sqlite:///{sql_db}"
    ddb_p = tmp_path / "dm.duckdb"
    dsjson_p = tmp_path / "dm_dataset.json"

    hive_ledger = FileStateProvider(ledger_path=tmp_path / "hive_dm_ledger.json")
    dsjson_ledger = FileStateProvider(ledger_path=tmp_path / "dsjson_dm_ledger.json")
    mongo_ledger = FileStateProvider(ledger_path=tmp_path / "mongo_dm_ledger.json")
    neo_ledger = FileStateProvider(ledger_path=tmp_path / "neo_dm_ledger.json")
    sf_ledger = FileStateProvider(ledger_path=tmp_path / "sf_dm_ledger.json")

    def _sync_all_dm() -> None:
        common: dict[str, Any] = {
            "incremental": True,
            "ledger_path": str(ledgers_dir),
            "as_sdtm": True,
            "sdtm_domain": "DM",
        }
        export_to_csv(sdk, "STUDY_DM", str(csv_p), quality_gate_enabled=False, **common)
        export_to_excel(sdk, "STUDY_DM", str(xl_p), **common)
        export_to_parquet(sdk, "STUDY_DM", str(pq_p), **common)
        export_to_json(sdk, "STUDY_DM", str(json_p), **common)
        export_to_sql(sdk, "STUDY_DM", "dm", sql_uri, quality_gate_enabled=False, **common)
        export_to_duckdb(sdk, "STUDY_DM", str(ddb_p), "dm", **common)
        export_to_hive_parquet(
            sdk,
            "STUDY_DM",
            str(hive_p),
            config=SinkConfig(
                study_key="STUDY_DM",
                incremental=True,
                state_provider=hive_ledger,
                as_sdtm=True,
                sdtm_domain="DM",
            ),
        )
        export_to_cdisc_dataset_json(
            sdk,
            "STUDY_DM",
            dsjson_p,
            domain="DM",
            incremental=True,
            state_provider=dsjson_ledger,
        )
        m_cfg = MongoDbSinkConfig(
            study_key="STUDY_DM",
            uri="mongodb://localhost:27017",
            database="clinical",
            collection="dm",
            incremental=True,
            state_provider=mongo_ledger,
            as_sdtm=True,
            sdtm_domain="DM",
        )
        with MongoDbExportSink(m_cfg) as m_sink:
            run_streaming_export(sdk, "STUDY_DM", m_sink, config=m_cfg)

        n_cfg = Neo4jSinkConfig(
            study_key="STUDY_DM",
            uri="bolt://localhost:7687",
            auth=("neo4j", "pwd"),
            incremental=True,
            state_provider=neo_ledger,
            as_sdtm=True,
            sdtm_domain="DM",
        )
        with Neo4jExportSink(n_cfg) as n_sink:
            run_streaming_export(sdk, "STUDY_DM", n_sink, config=n_cfg)

        s_cfg = SnowflakeSinkConfig(
            study_key="STUDY_DM",
            account="acct",
            user="usr",
            password="pwd",  # pragma: allowlist secret
            database="CLINICAL",
            schema="SDTM",
            warehouse="WH",
            stage="STG",
            table="DM",
            incremental=True,
            state_provider=sf_ledger,
            as_sdtm=True,
            sdtm_domain="DM",
            local_staging_dir=tmp_path / "sf_dm_stg",
        )
        with SnowflakeExportSink(s_cfg) as s_sink:
            run_streaming_export(sdk, "STUDY_DM", s_sink, config=s_cfg)

    # Run 1: Both DM records active -> single coalesced DM row with SEX="F" and RACE="ASIAN"
    _sync_all_dm()
    assert set(mongo_ledger.get_sdtm_lineage("STUDY_DM", "records")["sdtm_lineage"]) == {
        "1",
        "2",
    }
    assert len(mongo_store.docs) == 1
    first_mongo_doc = next(iter(mongo_store.docs.values()))
    assert first_mongo_doc.get("SEX") == "F" and first_mongo_doc.get("RACE") == "ASIAN"

    # Run 2: Void record_id=2 (DM_EXT with RACE="ASIAN"), leaving record_id=1 (SEX="F") active!
    upstream[2] = upstream[2].model_copy(update={"deleted": True, "date_modified": t2})
    _sync_all_dm()

    # Verify sdtm_lineage pruned "2" and retained "1"
    for prov, stream in [
        (mongo_ledger, "records"),
        (neo_ledger, "records"),
        (sf_ledger, "records"),
        (dsjson_ledger, "dataset_json"),
    ]:
        assert set(prov.get_sdtm_lineage("STUDY_DM", stream)["sdtm_lineage"]) == {"1"}, (
            f"{stream} failed to prune voided DM record 2 from sdtm_lineage"
        )

    def _assert_single_active_sibling(df: pd.DataFrame, label: str) -> None:
        assert len(df) == 1, f"{label} expected 1 active DM row after partial void, got {len(df)}"
        row = df.iloc[0]
        assert row["USUBJID"] == "SUBJ-01"
        assert row["SEX"] == "F"
        if "RACE" in df.columns:
            val = row["RACE"]
            assert pd.isna(val) or val in ("", None, "None"), (
                f"{label} retained stale RACE={val!r} from voided DM sibling"
            )

    _assert_single_active_sibling(pd.read_csv(csv_p), "csv")
    _assert_single_active_sibling(pd.read_excel(xl_p), "excel")
    _assert_single_active_sibling(pd.read_parquet(pq_p), "parquet")
    _assert_single_active_sibling(
        pd.DataFrame(json.loads(json_p.read_text(encoding="utf-8"))), "json"
    )
    with sqlite3.connect(sql_db) as s_con:
        _assert_single_active_sibling(pd.read_sql_query("SELECT * FROM dm", s_con), "sql")
    with duckdb.connect(str(ddb_p)) as d_con:
        _assert_single_active_sibling(d_con.execute("SELECT * FROM dm").df(), "duckdb")

    hive_files = sorted((hive_p / "study_key=STUDY_DM").rglob("*.parquet"))
    hive_df = pd.concat([pq.read_table(f).to_pandas() for f in hive_files], ignore_index=True)
    _assert_single_active_sibling(hive_df, "hive")

    ds_payload = json.loads(dsjson_p.read_text(encoding="utf-8"))
    ds_cols = [c["name"] for c in ds_payload["columns"]]
    _assert_single_active_sibling(pd.DataFrame(ds_payload["rows"], columns=ds_cols), "dataset_json")

    assert len(mongo_store.docs) == 1
    upd_mongo_doc = next(iter(mongo_store.docs.values()))
    assert upd_mongo_doc["SEX"] == "F" and upd_mongo_doc.get("RACE") is None

    assert len(neo_store.nodes) == 1
    upd_neo_props = neo_store.nodes[0][1]
    assert upd_neo_props["SEX"] == "F" and upd_neo_props.get("RACE") is None

    _assert_single_active_sibling(sf_emu.read_table_df("DM"), "snowflake")

    # Run 3: Void remaining sibling record_id=1 -> all sinks must now delete the DM subject completely!
    upstream[1] = upstream[1].model_copy(update={"deleted": True, "date_modified": t3})
    _sync_all_dm()

    assert mongo_ledger.get_sdtm_lineage("STUDY_DM", "records")["sdtm_lineage"] == {}
    assert len(pd.read_csv(csv_p)) == 0
    assert len(pd.read_parquet(pq_p)) == 0
    assert len(json.loads(json_p.read_text(encoding="utf-8"))) == 0
    with sqlite3.connect(sql_db) as s_con:
        assert len(pd.read_sql_query("SELECT * FROM dm", s_con)) == 0
    with duckdb.connect(str(ddb_p)) as d_con:
        assert len(d_con.execute("SELECT * FROM dm").df()) == 0
    assert len(mongo_store.docs) == 0
    assert len(neo_store.nodes) == 0
    assert len(sf_emu.read_table_df("DM")) == 0
    sf_emu.close()


def test_domain_scoped_multi_form_sdtm_sequence_continuity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC 4 & Req 3: Multiple Forms mapped to AE share monotonic AESEQ=[1, 2] and seed AESEQ=3 incrementally."""
    pytest.importorskip("pyarrow")
    pytest.importorskip("openpyxl")
    duckdb = pytest.importorskip("duckdb")
    import pyarrow.parquet as pq

    forms = [
        Form(
            form_id=301,
            form_key="AE_INITIAL",
            form_name="Initial Adverse Events",
            form_type="Standard",
            date_created="2026-01-01T00:00:00Z",
            date_modified="2026-01-01T00:00:00Z",
        ),
        Form(
            form_id=302,
            form_key="AE_FOLLOWUP",
            form_name="Follow-up Adverse Events",
            form_type="Standard",
            date_created="2026-01-01T00:00:00Z",
            date_modified="2026-01-01T00:00:00Z",
        ),
    ]
    variables = [
        Variable(
            variable_id=1,
            variable_name="AETERM",
            label="Reported Term",
            variable_type="text",
            form_id=301,
            form_key="AE_INITIAL",
        ),
        Variable(
            variable_id=2,
            variable_name="AETERM",
            label="Reported Term",
            variable_type="text",
            form_id=302,
            form_key="AE_FOLLOWUP",
        ),
    ]
    t1 = datetime(2026, 7, 4, 9, 0, tzinfo=UTC)
    t2 = datetime(2026, 7, 4, 10, 0, tzinfo=UTC)
    t3 = datetime(2026, 7, 4, 11, 0, tzinfo=UTC)

    upstream = {
        1: Record(
            record_id=1,
            study_key="STUDY_MF",
            subject_key="SUBJ-01",
            visit_id=401,
            form_id=301,
            form_key="AE_INITIAL",
            deleted=False,
            date_created=t1,
            date_modified=t1,
            record_data={"AETERM": "Initial Rash"},
        ),
        2: Record(
            record_id=2,
            study_key="STUDY_MF",
            subject_key="SUBJ-01",
            visit_id=401,
            form_id=302,
            form_key="AE_FOLLOWUP",
            deleted=False,
            date_created=t2,
            date_modified=t2,
            record_data={"AETERM": "Followup Pruritus"},
        ),
    }
    study_cfg_mf = StudyConfiguration(
        study_key="STUDY_MF",
        mappings=[
            MappingRule(
                domain="AE",
                source_form_key="AE_INITIAL",
                source_variable_name="AETERM",
                target_field="AETERM",
            ),
            MappingRule(
                domain="AE",
                source_form_key="AE_FOLLOWUP",
                source_variable_name="AETERM",
                target_field="AETERM",
            ),
        ],
    )
    monkeypatch.setattr(
        enrichment_mod,
        "resolve_study_configuration",
        lambda sk: study_cfg_mf if sk == "STUDY_MF" else None,
    )
    sdk = _make_clinical_sdk(upstream, study_key="STUDY_MF", forms=forms, variables=variables)

    sql_db = tmp_path / "multiform.sqlite"
    sql_uri = f"sqlite:///{sql_db}"
    ddb_p = tmp_path / "multiform.duckdb"
    hive_p = tmp_path / "hive_mf"
    xl_p = tmp_path / "multiform.xlsx"

    # Standalone full sync across multi-form SQL, DuckDB, Hive-Parquet, and Excel:
    export_to_sql_by_form(
        sdk,
        "STUDY_MF",
        sql_uri,
        as_sdtm=True,
    )
    export_to_duckdb_by_form(
        sdk,
        "STUDY_MF",
        str(ddb_p),
        as_sdtm=True,
    )
    export_to_hive_parquet(
        sdk,
        "STUDY_MF",
        str(hive_p),
        config=SinkConfig(
            study_key="STUDY_MF",
            as_sdtm=True,
        ),
    )
    export_to_excel(
        sdk,
        "STUDY_MF",
        str(xl_p),
        as_sdtm=True,
    )

    with sqlite3.connect(sql_db) as s_con:
        sql_combined = pd.concat(
            [
                pd.read_sql_query("SELECT * FROM ae_initial", s_con),
                pd.read_sql_query("SELECT * FROM ae_followup", s_con),
            ],
            ignore_index=True,
        )
    assert sorted(sql_combined["AESEQ"].astype(int).tolist()) == [1, 2]

    with duckdb.connect(str(ddb_p)) as d_con:
        ddb_combined = pd.concat(
            [
                d_con.execute("SELECT * FROM ae_initial").df(),
                d_con.execute("SELECT * FROM ae_followup").df(),
            ],
            ignore_index=True,
        )
    assert sorted(ddb_combined["AESEQ"].astype(int).tolist()) == [1, 2]

    hive_files = sorted((hive_p / "study_key=STUDY_MF").rglob("*.parquet"))
    hive_combined = pd.concat([pq.read_table(f).to_pandas() for f in hive_files], ignore_index=True)
    assert sorted(hive_combined["AESEQ"].astype(int).tolist()) == [1, 2]

    xl_sheets = pd.read_excel(xl_p, sheet_name=None)
    xl_combined = pd.concat(list(xl_sheets.values()), ignore_index=True)
    assert sorted(xl_combined["AESEQ"].astype(int).tolist()) == [1, 2]

    # Direct CLI multi-form SQLite (`export sql`) dispatch:
    from imednet import cli as cli_mod

    cli_sql_db = tmp_path / "cli_multiform.sqlite"
    cli_sql_uri = f"sqlite:///{cli_sql_db}"
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", lambda *_a, **_kw: sdk)
    cli_mod.app(["export", "sql", "STUDY_MF", "records", cli_sql_uri, "--as-sdtm"])
    with sqlite3.connect(cli_sql_db) as c_con:
        cli_sql_combined = pd.concat(
            [
                pd.read_sql_query("SELECT * FROM ae_initial", c_con),
                pd.read_sql_query("SELECT * FROM ae_followup", c_con),
            ],
            ignore_index=True,
        )
    assert sorted(cli_sql_combined["AESEQ"].astype(int).tolist()) == [1, 2]

    # Incremental sync after standalone full sync (fresh ledger!) adding record_id=3 on AE_FOLLOWUP
    # must seed max(AESEQ)=2 across ALL sibling AE form tables/partitions and assign AESEQ=3!
    upstream[3] = Record(
        record_id=3,
        study_key="STUDY_MF",
        subject_key="SUBJ-01",
        visit_id=401,
        form_id=302,
        form_key="AE_FOLLOWUP",
        deleted=False,
        date_created=t3,
        date_modified=t3,
        record_data={"AETERM": "Third Followup Vertigo"},
    )
    fresh_ledgers = tmp_path / "mf_fresh_ledgers"
    export_to_sql_by_form(
        sdk,
        "STUDY_MF",
        sql_uri,
        as_sdtm=True,
        incremental=True,
        modified_since="2026-07-04T10:30:00Z",
        ledger_path=str(fresh_ledgers),
    )
    cli_fresh_ledgers = tmp_path / "cli_mf_fresh_ledgers"
    cli_mod.app(
        [
            "export",
            "sql",
            "STUDY_MF",
            "records",
            cli_sql_uri,
            "--as-sdtm",
            "--incremental",
            "--since",
            "2026-07-04T10:30:00Z",
            "--ledger-path",
            str(cli_fresh_ledgers),
        ]
    )
    export_to_duckdb_by_form(
        sdk,
        "STUDY_MF",
        str(ddb_p),
        as_sdtm=True,
        incremental=True,
        modified_since="2026-07-04T10:30:00Z",
        ledger_path=str(fresh_ledgers),
    )
    export_to_hive_parquet(
        sdk,
        "STUDY_MF",
        str(hive_p),
        config=SinkConfig(
            study_key="STUDY_MF",
            as_sdtm=True,
            incremental=True,
            modified_since="2026-07-04T10:30:00Z",
            state_provider=FileStateProvider(ledger_path=tmp_path / "hive_mf_fresh.json"),
        ),
    )

    with sqlite3.connect(sql_db) as s_con:
        sql_inc = pd.concat(
            [
                pd.read_sql_query("SELECT * FROM ae_initial", s_con),
                pd.read_sql_query("SELECT * FROM ae_followup", s_con),
            ],
            ignore_index=True,
        )
    assert sorted(sql_inc["AESEQ"].astype(int).tolist()) == [1, 2, 3]

    with sqlite3.connect(cli_sql_db) as c_con:
        cli_sql_inc = pd.concat(
            [
                pd.read_sql_query("SELECT * FROM ae_initial", c_con),
                pd.read_sql_query("SELECT * FROM ae_followup", c_con),
            ],
            ignore_index=True,
        )
    assert sorted(cli_sql_inc["AESEQ"].astype(int).tolist()) == [1, 2, 3]

    with duckdb.connect(str(ddb_p)) as d_con:
        ddb_inc = pd.concat(
            [
                d_con.execute("SELECT * FROM ae_initial").df(),
                d_con.execute("SELECT * FROM ae_followup").df(),
            ],
            ignore_index=True,
        )
    assert sorted(ddb_inc["AESEQ"].astype(int).tolist()) == [1, 2, 3]

    hive_inc_files = sorted((hive_p / "study_key=STUDY_MF").rglob("*.parquet"))
    hive_inc = pd.concat([pq.read_table(f).to_pandas() for f in hive_inc_files], ignore_index=True)
    assert sorted(hive_inc["AESEQ"].astype(int).tolist()) == [1, 2, 3]


def test_subject_key_reassignment_prunes_superseded_usubjid_across_sinks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC 5 & Req 5: Reassigning subjectKey prunes prior USUBJID row and writes only new USUBJID row."""
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    pytest.importorskip("openpyxl")
    duckdb = pytest.importorskip("duckdb")

    t1 = datetime(2026, 7, 5, 9, 0, tzinfo=UTC)
    t2 = datetime(2026, 7, 5, 10, 0, tzinfo=UTC)

    upstream = {
        1: Record(
            record_id=1,
            study_key="STUDY_REASSIGN",
            subject_key="SUBJ-OLD",
            visit_id=401,
            form_id=301,
            form_key="AE",
            deleted=False,
            date_created=t1,
            date_modified=t1,
            record_data={"AETERM": "Reassigned Headache"},
        )
    }
    sdk = _make_clinical_sdk(upstream, study_key="STUDY_REASSIGN")

    mongo_store = _InMemoryMongoCollection()
    pymongo_mod, _ = _build_fake_pymongo_and_motor(mongo_store)
    monkeypatch.setattr(doc_mod, "_require_optional_dep", lambda *_: pymongo_mod)

    neo_store = _InMemoryNeo4jStore()
    monkeypatch.setattr(
        graph_mod, "_require_optional_dep", lambda *_: _build_fake_neo4j_module(neo_store)
    )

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

    ledgers = tmp_path / "reassign_ledgers"
    csv_p = tmp_path / "ae.csv"
    xl_p = tmp_path / "ae.xlsx"
    pq_p = tmp_path / "ae.parquet"
    hive_p = tmp_path / "hive_ae"
    json_p = tmp_path / "ae.json"
    sql_db = tmp_path / "ae.sqlite"
    sql_uri = f"sqlite:///{sql_db}"
    ddb_p = tmp_path / "ae.duckdb"
    dsjson_p = tmp_path / "ae_dsjson.json"

    hive_ledger = FileStateProvider(ledger_path=tmp_path / "hive_reassign.json")
    dsjson_ledger = FileStateProvider(ledger_path=tmp_path / "dsjson_reassign.json")
    mongo_ledger = FileStateProvider(ledger_path=tmp_path / "mongo_reassign.json")
    neo_ledger = FileStateProvider(ledger_path=tmp_path / "neo_reassign.json")
    sf_ledger = FileStateProvider(ledger_path=tmp_path / "sf_reassign.json")

    def _run_all(*, incremental: bool) -> None:
        kw: dict[str, Any] = {
            "incremental": incremental,
            "ledger_path": str(ledgers),
            "as_sdtm": True,
            "sdtm_domain": "AE",
        }
        export_to_csv(sdk, "STUDY_REASSIGN", str(csv_p), quality_gate_enabled=False, **kw)
        export_to_excel(sdk, "STUDY_REASSIGN", str(xl_p), **kw)
        export_to_parquet(sdk, "STUDY_REASSIGN", str(pq_p), **kw)
        export_to_json(sdk, "STUDY_REASSIGN", str(json_p), **kw)
        export_to_sql(sdk, "STUDY_REASSIGN", "ae", sql_uri, quality_gate_enabled=False, **kw)
        export_to_duckdb(sdk, "STUDY_REASSIGN", str(ddb_p), "ae", **kw)
        export_to_hive_parquet(
            sdk,
            "STUDY_REASSIGN",
            str(hive_p),
            config=SinkConfig(
                study_key="STUDY_REASSIGN",
                incremental=incremental,
                state_provider=hive_ledger,
                as_sdtm=True,
                sdtm_domain="AE",
            ),
        )
        export_to_cdisc_dataset_json(
            sdk,
            "STUDY_REASSIGN",
            dsjson_p,
            domain="AE",
            incremental=incremental,
            state_provider=dsjson_ledger,
        )
        m_cfg = MongoDbSinkConfig(
            study_key="STUDY_REASSIGN",
            uri="mongodb://localhost:27017",
            database="clinical",
            collection="ae",
            incremental=incremental,
            state_provider=mongo_ledger,
            as_sdtm=True,
            sdtm_domain="AE",
        )
        with MongoDbExportSink(m_cfg) as m_s:
            run_streaming_export(sdk, "STUDY_REASSIGN", m_s, config=m_cfg)

        n_cfg = Neo4jSinkConfig(
            study_key="STUDY_REASSIGN",
            uri="bolt://localhost:7687",
            auth=("neo4j", "pwd"),
            incremental=incremental,
            state_provider=neo_ledger,
            as_sdtm=True,
            sdtm_domain="AE",
        )
        with Neo4jExportSink(n_cfg) as n_s:
            run_streaming_export(sdk, "STUDY_REASSIGN", n_s, config=n_cfg)

        s_cfg = SnowflakeSinkConfig(
            study_key="STUDY_REASSIGN",
            account="acct",
            user="usr",
            password="pwd",  # pragma: allowlist secret
            database="CLINICAL",
            schema="SDTM",
            warehouse="WH",
            stage="STG",
            table="AE",
            incremental=incremental,
            state_provider=sf_ledger,
            as_sdtm=True,
            sdtm_domain="AE",
            local_staging_dir=tmp_path / "sf_reassign_stg",
        )
        with SnowflakeExportSink(s_cfg) as s_s:
            run_streaming_export(sdk, "STUDY_REASSIGN", s_s, config=s_cfg)

    # Run 1 as full sync WITH state_provider (so baseline rows don't even have RECORD_ID!)
    _run_all(incremental=False)

    # Reassign subject_key from SUBJ-OLD to SUBJ-NEW and run incremental sync:
    upstream[1] = upstream[1].model_copy(update={"subject_key": "SUBJ-NEW", "date_modified": t2})
    _run_all(incremental=True)

    def _assert_only_new_subject(df: pd.DataFrame, label: str) -> None:
        assert df["USUBJID"].tolist() == ["SUBJ-NEW"], (
            f"{label} failed to prune superseded SUBJ-OLD: got {df['USUBJID'].tolist()}"
        )
        assert df["AESEQ"].astype(int).tolist() == [1]

    _assert_only_new_subject(pd.read_csv(csv_p), "csv")
    _assert_only_new_subject(pd.read_excel(xl_p), "excel")
    _assert_only_new_subject(pd.read_parquet(pq_p), "parquet")
    _assert_only_new_subject(pd.DataFrame(json.loads(json_p.read_text(encoding="utf-8"))), "json")
    with sqlite3.connect(sql_db) as s_con:
        _assert_only_new_subject(pd.read_sql_query("SELECT * FROM ae", s_con), "sql")
    with duckdb.connect(str(ddb_p)) as d_con:
        _assert_only_new_subject(d_con.execute("SELECT * FROM ae").df(), "duckdb")

    hive_files = sorted((hive_p / "study_key=STUDY_REASSIGN").rglob("*.parquet"))
    hive_df = pd.concat([pq.read_table(f).to_pandas() for f in hive_files], ignore_index=True)
    _assert_only_new_subject(hive_df, "hive")

    ds_payload = json.loads(dsjson_p.read_text(encoding="utf-8"))
    ds_cols = [c["name"] for c in ds_payload["columns"]]
    _assert_only_new_subject(pd.DataFrame(ds_payload["rows"], columns=ds_cols), "dataset_json")

    assert [d["USUBJID"] for d in mongo_store.docs.values()] == ["SUBJ-NEW"]
    assert [props["USUBJID"] for _, props in neo_store.nodes] == ["SUBJ-NEW"]
    _assert_only_new_subject(sf_emu.read_table_df("AE"), "snowflake")
    sf_emu.close()


def test_state_ledger_secret_like_keys_and_uppercase_sdtm_variables(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC 6, Req 6, Req 7, Constraints 3 & 4: Ledger preserves TOKEN/SECRET watermark keys; as_sdtm enforces uppercase."""
    ledger_file = tmp_path / "secret_keys_ledger.json"
    file_prov = FileStateProvider(ledger_path=ledger_file)
    ledger = ExtractionStateLedger(ledger_path=ledger_file)

    study_key = "STUDY_TOKEN_01"
    stream_name = "FORM_SECRET_AE"
    ts = datetime(2026, 7, 6, 12, 0, tzinfo=UTC)

    # Checkpoint structured SDTM watermarks & lineage with TOKEN/SECRET/PASSWORD substrings
    # alongside unstructured sensitive metadata and unmasked PHI inside dm_row!
    ledger.set_last_timestamp(
        study_key,
        stream_name,
        timestamp=ts,
        records_processed=5,
        force=True,
        metadata={
            "api_token": "tok-live-secret-999",
            "client_secret": "shh-do-not-persist",  # pragma: allowlist secret
            "sdtm_seq_watermarks": {
                "AE:SUBJ_TOKEN_01": 4,
                "AE:SUBJ_SECRET_02": 9,
                "AE:SUBJ_PASSWORD_03": 2,
            },
            "sdtm_lineage": {
                "token_rec_1": {
                    "domain": "DM",
                    "usubjid": "SUBJ_SECRET_02",
                    "seq_col": None,
                    "seq_val": None,
                    "dm_row": {
                        "STUDYID": study_key,
                        "DOMAIN": "DM",
                        "USUBJID": "SUBJ_SECRET_02",
                        "SEX": "F",
                        "BRTHDTC": "1985-04-12",
                        "PATIENTNAME": "Jane Secret Doe",
                    },
                },
                "202": {
                    "domain": "AE",
                    "usubjid": "SUBJ_TOKEN_01",
                    "seq_col": "AESEQ",
                    "seq_val": 4,
                },
            },
        },
    )

    # Verify integer watermarks and structured lineage keys survived intact!
    persisted_bundle = file_prov.get_sdtm_lineage(study_key, stream_name)
    watermarks = persisted_bundle["sdtm_seq_watermarks"]
    assert watermarks == {
        "AE:SUBJ_TOKEN_01": 4,
        "AE:SUBJ_SECRET_02": 9,
        "AE:SUBJ_PASSWORD_03": 2,
    }
    persisted_lineage = persisted_bundle["sdtm_lineage"]
    assert persisted_lineage["202"]["usubjid"] == "SUBJ_TOKEN_01"
    assert persisted_lineage["202"]["seq_val"] == 4
    dm_entry = persisted_lineage["token_rec_1"]
    assert dm_entry["usubjid"] == "SUBJ_SECRET_02"
    # Verify PHI masking is preserved inside dm_row (Constraint 3)
    assert dm_entry["dm_row"]["BRTHDTC"] == "***MASKED***"
    assert dm_entry["dm_row"]["PATIENTNAME"] == "***MASKED***"

    # Verify unstructured secret metadata values were redacted!
    raw_meta = file_prov.read_state().studies[study_key].streams[stream_name].metadata
    assert raw_meta["api_token"] != "tok-live-secret-999"
    assert raw_meta["client_secret"] != "shh-do-not-persist"  # pragma: allowlist secret

    # Verify AirflowStateProvider schema backward compatibility with secret-like keys (Constraint 4)
    airflow_vars: dict[str, dict[str, Any]] = {}
    af_prov = AirflowStateProvider(variable_prefix="imednet_test_state")
    monkeypatch.setattr(af_prov, "_airflow_available", lambda: True)
    monkeypatch.setattr(af_prov, "_has_active_task_sdk_comms", lambda: True)
    monkeypatch.setattr(
        af_prov,
        "_list_variable_keys",
        lambda prefix: sorted(k for k in airflow_vars if k.startswith(prefix)),
    )
    monkeypatch.setattr(af_prov, "_read_variable", lambda k: airflow_vars.get(k))
    monkeypatch.setattr(
        af_prov,
        "_write_variable",
        lambda k, v: airflow_vars.__setitem__(k, json.loads(json.dumps(v))),
    )
    af_prov.record_sdtm_lineage(
        study_key,
        stream_name,
        lineage_updates={
            "202": {"domain": "AE", "usubjid": "SUBJ_TOKEN_01", "seq_col": "AESEQ", "seq_val": 4}
        },
        seq_watermarks={"AE:SUBJ_TOKEN_01": 4, "AE:SUBJ_SECRET_02": 9},
    )
    af_bundle = af_prov.get_sdtm_lineage(study_key, stream_name)
    assert af_bundle["sdtm_seq_watermarks"] == {
        "AE:SUBJ_TOKEN_01": 4,
        "AE:SUBJ_SECRET_02": 9,
    }
    assert af_bundle["sdtm_lineage"]["202"]["usubjid"] == "SUBJ_TOKEN_01"

    # --- Req 7 & AC 6: as_sdtm=True with naming_convention='snake_case' / 'camelCase' emits
    #     deduplicated uppercase CDISC SDTM columns across builders, RecordMapper, CSV, and Dataset-JSON ---
    rec_a = Record(
        record_id=1,
        study_key="STUDY_CASE",
        subject_key="SUBJ-01",
        visit_id=401,
        form_id=301,
        form_key="AE",
        deleted=False,
        date_created=ts,
        date_modified=ts,
        record_data={
            "AETERM": "Headache",
            "ae_severity": "MILD",
            "ae_custom_note": "first",
        },
    )
    rec_b = Record(
        record_id=2,
        study_key="STUDY_CASE",
        subject_key="SUBJ-01",
        visit_id=401,
        form_id=301,
        form_key="AE",
        deleted=False,
        date_created=ts,
        date_modified=ts,
        record_data={
            "aeterm": "Nausea",
            "AE_SEVERITY": "MODERATE",
            "AE_CUSTOM_NOTE": "second",
        },
    )
    case_vars = [
        Variable(
            variable_id=1,
            variable_name="AETERM",
            label="Reported Term",
            variable_type="text",
            form_id=301,
            form_key="AE",
        ),
        Variable(
            variable_id=2,
            variable_name="ae_severity",
            label="Severity",
            variable_type="text",
            form_id=301,
            form_key="AE",
        ),
        Variable(
            variable_id=3,
            variable_name="ae_custom_note",
            label="Custom Note",
            variable_type="text",
            form_id=301,
            form_key="AE",
        ),
    ]

    bundle = build_dataset_json_bundle(
        "STUDY_CASE",
        records=[rec_a, rec_b],
        variables=case_vars,
        as_sdtm=True,
        sdtm_domain="AE",
        naming_convention="snake_case",
    )
    ae_env = bundle.datasets["IG.AE"]
    built_cols = [c.name for c in ae_env.columns]
    built_df = pd.DataFrame(ae_env.rows, columns=built_cols)
    assert all(col == col.upper() for col in built_df.columns)
    assert len(built_df.columns) == len(set(built_df.columns))
    assert built_df["AETERM"].tolist() == ["Headache", "Nausea"]
    assert built_df["AESEV"].tolist() == ["MILD", "MODERATE"]
    assert built_df["AECUSTOMNOTE"].tolist() == ["first", "second"]

    mapper = RecordMapper(
        _make_clinical_sdk({1: rec_a, 2: rec_b}, study_key="STUDY_CASE", variables=case_vars)
    )
    mapped_df = mapper.sdtm_dataframe(
        "STUDY_CASE",
        domain="AE",
        naming_convention="snake_case",
    )
    assert all(col == col.upper() for col in mapped_df.columns)
    assert len(mapped_df.columns) == len(set(mapped_df.columns))
    assert sorted(mapped_df["AESEQ"].astype(int).tolist()) == [1, 2]

    sdk_case = _make_clinical_sdk({1: rec_a, 2: rec_b}, study_key="STUDY_CASE", variables=case_vars)
    snake_csv = tmp_path / "snake_sdtm.csv"
    export_to_csv(
        sdk_case,
        "STUDY_CASE",
        str(snake_csv),
        as_sdtm=True,
        sdtm_domain="AE",
        naming_convention="snake_case",
        quality_gate_enabled=False,
    )
    csv_df = pd.read_csv(snake_csv)
    assert all(col == col.upper() for col in csv_df.columns)
    assert sorted(csv_df["AESEQ"].astype(int).tolist()) == [1, 2]

    # Seed a legacy Dataset-JSON file containing lowercase column names ("studyid", "domain", "usubjid", "aeseq", "aeterm"),
    # then run an incremental Dataset-JSON export with naming_convention="snake_case": must normalize to uppercase,
    # seed AESEQ=1 from the lowercase envelope, and assign AESEQ=2 without duplicating lowercase/uppercase columns!
    legacy_dsjson = tmp_path / "legacy_case_ae.json"
    legacy_dsjson.write_text(
        json.dumps(
            {
                "datasetJSONCreationDateTime": "2026-07-06T00:00:00Z",
                "datasetJSONVersion": "1.1.0",
                "itemGroupOID": "IG.AE",
                "name": "AE",
                "label": "Adverse Events",
                "records": 1,
                "columns": [
                    {
                        "itemOID": "IT.AE.STUDYID",
                        "name": "studyid",
                        "label": "Study",
                        "dataType": "string",
                    },
                    {
                        "itemOID": "IT.AE.DOMAIN",
                        "name": "domain",
                        "label": "Domain",
                        "dataType": "string",
                    },
                    {
                        "itemOID": "IT.AE.USUBJID",
                        "name": "usubjid",
                        "label": "Subject",
                        "dataType": "string",
                    },
                    {
                        "itemOID": "IT.AE.AESEQ",
                        "name": "aeseq",
                        "label": "Seq",
                        "dataType": "integer",
                    },
                    {
                        "itemOID": "IT.AE.AETERM",
                        "name": "aeterm",
                        "label": "Term",
                        "dataType": "string",
                    },
                ],
                "rows": [["STUDY_CASE", "AE", "SUBJ-01", 1, "Legacy Lowercase Event"]],
            }
        ),
        encoding="utf-8",
    )
    sdk_single = _make_clinical_sdk({2: rec_b}, study_key="STUDY_CASE", variables=case_vars)
    export_to_cdisc_dataset_json(
        sdk_single,
        "STUDY_CASE",
        legacy_dsjson,
        domain="AE",
        incremental=True,
        naming_convention="snake_case",
    )
    merged_ds = json.loads(legacy_dsjson.read_text(encoding="utf-8"))
    merged_col_names = [c["name"] for c in merged_ds["columns"]]
    assert all(c == c.upper() for c in merged_col_names)
    assert len(merged_col_names) == len(set(merged_col_names))
    merged_df = pd.DataFrame(merged_ds["rows"], columns=merged_col_names).sort_values("AESEQ")
    assert merged_df["AESEQ"].astype(int).tolist() == [1, 2]
    assert merged_df["AETERM"].tolist() == ["Legacy Lowercase Event", "Nausea"]
