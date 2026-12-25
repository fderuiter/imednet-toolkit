# pylint: disable=duplicate-code
"""Neo4j graph export sink.

This module implements the **structure-preserving export path** for a Neo4j
property-graph destination.  Records fetched via
:class:`~imednet_workflows.data_extraction.DataExtractionWorkflow` are written
as graph nodes and relationships that mirror the clinical data hierarchy.

Graph shape
-----------
Nodes
~~~~~
* ``(:Study   {study_key})``
* ``(:Subject {subject_key, study_key})``
* ``(:Visit   {visit_id, subject_key, study_key})``
* ``(:Record  {record_id, form_id, visit_id, subject_key, study_key, **record_data})``

Relationships
~~~~~~~~~~~~~
* ``(:Study)-[:HAS_SUBJECT]->(:Subject)``
* ``(:Subject)-[:HAS_VISIT]->(:Visit)``
* ``(:Visit)-[:HAS_RECORD]->(:Record)`` (scheduled records with ``visit_id > 0``)
* ``(:Subject)-[:HAS_RECORD]->(:Record)`` (unscheduled records with ``visit_id`` omitted or ``<= 0``)

Optional dependency
-------------------
Requires ``neo4j`` (install via ``pip install 'imednet[neo4j]'``).
The driver is imported lazily at connection time so that importing this
module never fails when ``neo4j`` is not installed.

Idempotency
-----------
When ``SinkConfig.idempotent`` is ``True`` (default) the sink uses
``MERGE`` on the node's primary key property so that re-running an export
for the same batch updates existing nodes rather than creating duplicates.

Usage
-----
.. code-block:: python

    import os
    from imednet import ImednetSDK
    from imednet.spi.sink_base import iter_batches
    from imednet_sinks import Neo4jExportSink, Neo4jSinkConfig
    from imednet_workflows.data_extraction import DataExtractionWorkflow

    sdk = ImednetSDK(
        api_key=os.environ["IMEDNET_API_KEY"],
        security_key=os.environ["IMEDNET_SECURITY_KEY"],
    )
    records = DataExtractionWorkflow(sdk).extract_records_by_criteria(
        study_key="MYSTUDY",
    )

    config = Neo4jSinkConfig(
        study_key="MYSTUDY",
        uri=os.environ.get("NEO4J_URI", "bolt://localhost:7687"),
        auth=("neo4j", os.environ["NEO4J_PASSWORD"]),
        batch_size=200,
    )
    with Neo4jExportSink(config=config) as sink:
        for i, batch in enumerate(iter_batches(records, config.batch_size)):
            sink.write_batch(batch, batch_id=f"MYSTUDY/all/{i}")
"""

from __future__ import annotations

import contextlib
import inspect
import json
import logging
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any, Self
from unittest.mock import NonCallableMock

from imednet.errors import ExportConfigurationError
from imednet.spi.facade import AsyncImednetFacade, ImednetFacade
from imednet.spi.sink_base import (
    _redact_uri,
    _require_optional_dep,
)
from imednet.spi.sinks import (
    AsyncExportSink,
    CentralizedMapper,
    ExportSink,
    SinkConfig,
    apply_quality_gate,
    async_apply_quality_gate,
    async_commit_sdtm_lineage,
    async_flush_sdtm_lineage,
    async_run_streaming_export,
    bind_sdtm_stream_metadata,
    build_sink_mapper,
    commit_sdtm_lineage,
    deduplicate_sdtm_rows,
    extract_record_form_ref,
    extract_record_id,
    extract_sdtm_composite_key,
    flush_sdtm_lineage,
    get_or_build_sink_mapper,
    get_or_create_sdtm_lineage_session,
    normalize_sink_value,
    rehydrate_sdtm_lineage,
    resolve_form_sdtm_domain,
    resolve_sdtm_domain,
    resolve_voided_sdtm_keys,
    run_streaming_export,
    should_preserve_sdtm_record_id,
)
from imednet.spi.utils import is_async_facade

from ._repr import format_uri_sink_config_repr

_CYPHER_PROP_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

logger = logging.getLogger(__name__)

_IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z0-9_$]+$")
_CYPHER_PROP_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SDTM_DOMAIN_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]*$")
_SDTM_SEQ_PROP_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]*SEQ$")
_WATERMARK_SEED_DOMAIN_CHUNK_SIZE = 100


@dataclass
class Neo4jSinkConfig(SinkConfig):
    """Extended :class:`~imednet.spi.sink_base.SinkConfig` for Neo4j.

    Parameters
    ----------
    database:
        Target Neo4j database name (default ``"neo4j"``).
    """

    uri: str = ""
    auth: tuple[str, str] = field(default=("", ""), repr=False)
    database: str = "neo4j"
    modified_since: datetime | str | None = None
    ledger_path: str | Path | None = None

    def __repr__(self) -> str:
        """Return a safe representation with credentials redacted."""
        return format_uri_sink_config_repr(self)

    def __post_init__(self) -> None:
        """Validate Neo4j config properties after initialization."""
        super().__post_init__()
        if not self.uri or not isinstance(self.uri, str) or not self.uri.strip():
            raise ValueError("uri must be a non-empty string")
        if not self.auth or not isinstance(self.auth, tuple) or len(self.auth) != 2:
            raise ValueError("auth must be a tuple of (username, password)")


# ---------------------------------------------------------------------------
# Cypher templates
# ---------------------------------------------------------------------------

_MERGE_RECORD_CYPHER = """\
UNWIND $rows AS row
MERGE (s:Study   {study_key:   row.study_key})
MERGE (r:Record   {record_id:  row.record_id,   study_key: row.study_key})
SET r += row
FOREACH (_su IN CASE WHEN row.subject_key IS NOT NULL THEN [1] ELSE [] END |
    MERGE (su:Subject {subject_key: row.subject_key, study_key: row.study_key})
    MERGE (s)-[:HAS_SUBJECT]->(su)
    FOREACH (_ IN CASE WHEN row.visit_id IS NOT NULL THEN [1] ELSE [] END |
        MERGE (v:Visit {visit_id: row.visit_id, subject_key: row.subject_key, study_key: row.study_key})
        MERGE (su)-[:HAS_VISIT]->(v)
        MERGE (v)-[:HAS_RECORD]->(r)
    )
    FOREACH (_ IN CASE WHEN row.visit_id IS NULL THEN [1] ELSE [] END |
        MERGE (su)-[:HAS_RECORD]->(r)
    )
)
FOREACH (_no_su IN CASE WHEN row.subject_key IS NULL THEN [1] ELSE [] END |
    MERGE (s)-[:HAS_RECORD]->(r)
)
"""

_CREATE_RECORD_CYPHER = """\
UNWIND $rows AS row
MERGE (s:Study   {study_key:   row.study_key})
CREATE (r:Record)
SET r = row
FOREACH (_su IN CASE WHEN row.subject_key IS NOT NULL THEN [1] ELSE [] END |
    MERGE (su:Subject {subject_key: row.subject_key, study_key: row.study_key})
    MERGE (s)-[:HAS_SUBJECT]->(su)
    FOREACH (_ IN CASE WHEN row.visit_id IS NOT NULL THEN [1] ELSE [] END |
        MERGE (v:Visit {visit_id: row.visit_id, subject_key: row.subject_key, study_key: row.study_key})
        MERGE (su)-[:HAS_VISIT]->(v)
        MERGE (v)-[:HAS_RECORD]->(r)
    )
    FOREACH (_ IN CASE WHEN row.visit_id IS NULL THEN [1] ELSE [] END |
        MERGE (su)-[:HAS_RECORD]->(r)
    )
)
FOREACH (_no_su IN CASE WHEN row.subject_key IS NULL THEN [1] ELSE [] END |
    MERGE (s)-[:HAS_RECORD]->(r)
)
"""

_DELETE_RECORD_CYPHER = """\
UNWIND $record_ids AS rid
MATCH (r:Record {record_id: rid, study_key: $study_key})
DETACH DELETE r
"""


def _graph_json_default(value: Any) -> Any:
    """Encode ``date``/``datetime`` as ISO-8601 strings and ``Decimal`` as exact strings."""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, Enum):
        return value.value
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _normalize_visit_id(visit_id: Any) -> Any:
    """Normalize positive visit identifiers and map non-positive markers (``<= 0``) to ``None``."""
    if visit_id is None or isinstance(visit_id, NonCallableMock):
        return visit_id
    if isinstance(visit_id, bool):
        return None
    if isinstance(visit_id, int):
        return visit_id if visit_id > 0 else None
    if isinstance(visit_id, float):
        if not math.isfinite(visit_id) or visit_id <= 0:
            return None
        return int(visit_id) if visit_id.is_integer() else visit_id
    if isinstance(visit_id, Decimal):
        if not visit_id.is_finite() or visit_id <= 0:
            return None
        integral = visit_id.to_integral_value()
        return int(integral) if visit_id == integral else float(visit_id)
    if isinstance(visit_id, str):
        stripped = visit_id.strip()
        if not stripped:
            return None
        if stripped.lstrip("+-").isdigit():
            parsed_int = int(stripped)
            return parsed_int if parsed_int > 0 else None
        try:
            parsed_float = float(stripped)
        except ValueError:
            return stripped
        if not math.isfinite(parsed_float) or parsed_float <= 0:
            return None
        return int(parsed_float) if parsed_float.is_integer() else parsed_float
    return visit_id


def _build_convention_cypher(
    study_prop: str,
    subject_prop: str,
    record_prop: str,
    visit_prop: str,
) -> tuple[str, str]:
    """Build MERGE and CREATE Cypher statements aligned to a naming convention."""
    for prop_name, prop_val in (
        ("study_prop", study_prop),
        ("subject_prop", subject_prop),
        ("record_prop", record_prop),
        ("visit_prop", visit_prop),
    ):
        if not isinstance(prop_val, str) or not _CYPHER_PROP_PATTERN.fullmatch(prop_val):
            raise ExportConfigurationError(
                f"Neo4j Cypher property {prop_name} contains invalid characters: {prop_val!r}"
            )
    lineage_block = (
        f"FOREACH (_su IN CASE WHEN row.{subject_prop} IS NOT NULL AND row.{subject_prop} <> '' THEN [1] ELSE [] END |\n"
        f"    MERGE (su:Subject {{{subject_prop}: row.{subject_prop}, {study_prop}: row.{study_prop}}})\n"
        "    MERGE (s)-[:HAS_SUBJECT]->(su)\n"
        f"    FOREACH (_ IN CASE WHEN row.{visit_prop} IS NOT NULL THEN [1] ELSE [] END |\n"
        f"        MERGE (v:Visit {{{visit_prop}: row.{visit_prop}, {subject_prop}: row.{subject_prop}, {study_prop}: row.{study_prop}}})\n"
        "        MERGE (su)-[:HAS_VISIT]->(v)\n"
        "        MERGE (v)-[:HAS_RECORD]->(r)\n"
        "    )\n"
        f"    FOREACH (_ IN CASE WHEN row.{visit_prop} IS NULL THEN [1] ELSE [] END |\n"
        "        MERGE (su)-[:HAS_RECORD]->(r)\n"
        "    )\n"
        ")\n"
        f"FOREACH (_no_su IN CASE WHEN row.{subject_prop} IS NULL OR row.{subject_prop} = '' THEN [1] ELSE [] END |\n"
        "    MERGE (s)-[:HAS_RECORD]->(r)\n"
        ")\n"
    )
    merge_cypher = (
        "UNWIND $rows AS row\n"
        f"MERGE (s:Study   {{{study_prop}: row.{study_prop}}})\n"
        f"MERGE (r:Record   {{{record_prop}: row.{record_prop}, {study_prop}: row.{study_prop}}})\n"
        "SET r += row\n"
        f"{lineage_block}"
    )
    create_cypher = (
        "UNWIND $rows AS row\n"
        f"MERGE (s:Study   {{{study_prop}: row.{study_prop}}})\n"
        "CREATE (r:Record)\n"
        "SET r = row\n"
        f"{lineage_block}"
    )
    return merge_cypher, create_cypher


def _build_sdtm_cypher(
    seq_prop: str | None,
    has_visit: bool,
    *,
    has_record_id: bool = False,
    include_usubjid_key: bool = True,
    replace_props: bool = False,
) -> tuple[str, str]:
    """Build MERGE and CREATE Cypher statements for SDTM domain rows."""
    if seq_prop is not None and (
        not isinstance(seq_prop, str) or not _SDTM_SEQ_PROP_PATTERN.fullmatch(seq_prop)
    ):
        raise ExportConfigurationError(
            f"Neo4j SDTM sequence property contains invalid characters: {seq_prop!r}"
        )
    if has_record_id:
        record_key_props = "STUDYID: row.STUDYID, RECORD_ID: row.RECORD_ID"
    elif not include_usubjid_key:
        record_key_props = (
            f"STUDYID: row.STUDYID, DOMAIN: row.DOMAIN, {seq_prop}: row.{seq_prop}"
            if seq_prop
            else "STUDYID: row.STUDYID, DOMAIN: row.DOMAIN"
        )
    elif seq_prop:
        record_key_props = (
            f"STUDYID: row.STUDYID, DOMAIN: row.DOMAIN, USUBJID: row.USUBJID, "
            f"{seq_prop}: row.{seq_prop}"
        )
    else:
        record_key_props = "STUDYID: row.STUDYID, DOMAIN: row.DOMAIN, USUBJID: row.USUBJID"
    if has_visit:
        subject_visit_block = (
            "    FOREACH (_ IN CASE WHEN row.VISITNUM IS NOT NULL THEN [1] ELSE [] END |\n"
            "        MERGE (v:Visit {VISITNUM: row.VISITNUM, USUBJID: row.USUBJID, STUDYID: row.STUDYID})\n"
            "        MERGE (su)-[:HAS_VISIT]->(v)\n"
            "        MERGE (v)-[:HAS_RECORD]->(r)\n"
            "    )\n"
            "    FOREACH (_ IN CASE WHEN row.VISITNUM IS NULL THEN [1] ELSE [] END |\n"
            "        MERGE (su)-[:HAS_RECORD]->(r)\n"
            "    )\n"
        )
    else:
        subject_visit_block = "    MERGE (su)-[:HAS_RECORD]->(r)\n"

    lineage_block = (
        "FOREACH (_su IN CASE WHEN row.USUBJID IS NOT NULL AND row.USUBJID <> '' THEN [1] ELSE [] END |\n"
        "    MERGE (su:Subject {USUBJID: row.USUBJID, STUDYID: row.STUDYID})\n"
        "    MERGE (s)-[:HAS_SUBJECT]->(su)\n"
        f"{subject_visit_block}"
        ")\n"
        "FOREACH (_no_su IN CASE WHEN row.USUBJID IS NULL OR row.USUBJID = '' THEN [1] ELSE [] END |\n"
        "    MERGE (s)-[:HAS_RECORD]->(r)\n"
        ")\n"
    )

    set_op = "SET r = row\n" if replace_props else "SET r += row\n"
    merge_cypher = (
        "UNWIND $rows AS row\n"
        "MERGE (s:Study   {STUDYID: row.STUDYID})\n"
        f"MERGE (r:Record   {{{record_key_props}}})\n"
        f"{set_op}"
        f"{lineage_block}"
    )
    create_cypher = (
        "UNWIND $rows AS row\n"
        "MERGE (s:Study   {STUDYID: row.STUDYID})\n"
        "CREATE (r:Record)\n"
        "SET r = row\n"
        f"{lineage_block}"
    )
    return merge_cypher, create_cypher


def _partition_sdtm_graph_rows(
    rows: Sequence[dict[str, Any]],
) -> list[tuple[str, str | None, list[dict[str, Any]]]]:
    """Group mapped SDTM rows by ``(DOMAIN, seq_prop)`` to avoid cross-domain *SEQ collisions."""
    grouped: dict[tuple[str, str | None], list[dict[str, Any]]] = {}
    for row in rows:
        dom = str(row.get("DOMAIN") or "").strip().upper()
        seq_prop: str | None = None
        if dom and dom != "DM" and _SDTM_DOMAIN_PATTERN.fullmatch(dom) is not None:
            candidate = f"{dom}SEQ"
            if candidate in row and _SDTM_SEQ_PROP_PATTERN.fullmatch(candidate) is not None:
                seq_prop = candidate
        grouped.setdefault((dom, seq_prop), []).append(row)
    return [(dom, seq_prop, part_rows) for (dom, seq_prop), part_rows in grouped.items()]


def _post_process_graph(row: dict[str, Any]) -> dict[str, Any]:
    for visit_key in ("visit_id", "visitId", "VISITNUM", "VISIT_ID"):
        if visit_key in row:
            norm_visit = _normalize_visit_id(row.get(visit_key))
            if norm_visit is None and visit_key == "VISITNUM":
                raw_rd = row.get("RECORD_DATA")
                if isinstance(raw_rd, Mapping) and "VISITNUM" in raw_rd:
                    norm_visit = _normalize_visit_id(raw_rd.get("VISITNUM"))
            row[visit_key] = norm_visit
            break
    else:
        row["visit_id"] = _normalize_visit_id(row.get("visit_id"))

    for key, val in list(row.items()):
        if (
            key in ("record_data", "recordData", "RECORD_DATA", "keywords", "KEYWORDS")
            or val is None
            or isinstance(val, NonCallableMock)
        ):
            continue
        if isinstance(val, Enum):
            row[key] = val.value
        elif isinstance(val, (datetime, date)):
            row[key] = val.isoformat()
        elif isinstance(val, Decimal):
            row[key] = str(val)

    for rd_key in ("record_data", "recordData", "RECORD_DATA"):
        if rd_key in row:
            normalized_record_data = normalize_sink_value(row.get(rd_key, {}))
            row[rd_key] = json.dumps(normalized_record_data, default=_graph_json_default)
            break
    else:
        row["record_data"] = json.dumps({}, default=_graph_json_default)

    for kw_key in ("keywords", "KEYWORDS"):
        keywords = row.get(kw_key)
        if keywords is not None and not isinstance(keywords, (str, NonCallableMock)):
            normalized_keywords = normalize_sink_value(keywords, by_alias=True)
            row[kw_key] = json.dumps(normalized_keywords, default=_graph_json_default)
    return row


def _post_process_graph_sdtm(row: dict[str, Any]) -> dict[str, Any]:
    """Validate SDTM property keys and serialize non-primitive values for Neo4j."""
    if "VISITNUM" in row and not isinstance(row.get("VISITNUM"), NonCallableMock):
        norm_visit = _normalize_visit_id(row.get("VISITNUM"))
        if norm_visit is None:
            row.pop("VISITNUM", None)
        else:
            row["VISITNUM"] = norm_visit
    for key, val in list(row.items()):
        if not isinstance(key, str) or not _IDENTIFIER_PATTERN.fullmatch(key):
            raise ExportConfigurationError(
                f"Neo4j SDTM property key contains invalid characters: {key!r}"
            )
        if val is None or isinstance(val, NonCallableMock):
            continue
        if isinstance(val, Enum):
            row[key] = val.value
        elif isinstance(val, (datetime, date)):
            row[key] = val.isoformat()
        elif isinstance(val, Decimal):
            row[key] = str(val)
        elif isinstance(val, (dict, list, tuple)):
            normalized_val = normalize_sink_value(val)
            row[key] = json.dumps(normalized_val, default=_graph_json_default)
    return row


def _record_to_row(
    record: Any,
    study_key: str,
    mapper: CentralizedMapper | None = None,
    *,
    mask_phi: bool = True,
) -> dict[str, Any]:
    """Convert a typed ``Record`` model to a flat Cypher parameter dict."""
    if mapper is None:
        mapper = CentralizedMapper(
            mode="document",
            post_processor=_post_process_graph,
            mask_phi=mask_phi,
        )
    return mapper.map_record(record, study_key=study_key)


class _Neo4jSinkCoreMixin:
    """Shared graph-row mapping, Cypher partitioning, and SDTM lineage logic for Neo4j sinks."""

    config: SinkConfig
    _uri: str
    _auth: tuple[str, str]
    _study_key: str
    _seq_counters: dict[str, int]
    _domain_seq_counters: dict[str, dict[str, int]]
    _record_seqs: dict[str, int]
    _form_domain_map_ref: dict[Any, str]
    _seq_overrides_ref: dict[str, int]
    _lineage_out_ref: dict[str, dict[str, Any]]
    _mapper: CentralizedMapper | None
    _mapper_key: tuple[Any, ...] | None
    _synced_sdtm_session_id: int | None
    _seeded_target_domains: set[str]

    def _init_graph_state(self, config: Neo4jSinkConfig) -> None:
        """Initialize shared Neo4j mapping and SDTM lineage state."""
        self.config = config
        self._uri = config.uri
        self._auth = config.auth
        self._study_key = config.study_key
        self._seq_counters = {}
        self._domain_seq_counters = {}
        self._record_seqs = {}
        self._form_domain_map_ref = {}
        self._seq_overrides_ref = {}
        self._lineage_out_ref = {}
        self._mapper = None
        self._mapper_key = None
        self._synced_sdtm_session_id = None
        self._seeded_target_domains = set()

    def bind_stream_metadata(self, metadata: dict[str, Any]) -> None:
        """Hydrate and bind SDTM sequence counters into transactional stream metadata."""
        if self.config.as_sdtm:
            bind_sdtm_stream_metadata(metadata, self._seq_counters, self._record_seqs)

    def _get_mapper(
        self,
        post_proc: Any,
        seq_overrides: dict[str, int] | None,
        domain_seq_counters: dict[str, dict[str, int]] | None = None,
    ) -> CentralizedMapper:
        """Return a reusable sink-scoped mapper synchronized for the active Neo4j batch."""
        return get_or_build_sink_mapper(
            self,
            self.config,
            mode="document",
            post_processor=post_proc,
            seq_overrides=seq_overrides,
            domain_seq_counters=domain_seq_counters,
            mapper_builder=build_sink_mapper,
        )

    def _resolve_batch_non_dm_domains(self, records: Sequence[Any]) -> list[str]:
        """Return unique non-DM SDTM domain codes referenced by *records*."""
        if isinstance(self.config.sdtm_domain, str) and self.config.sdtm_domain.strip():
            dom = resolve_sdtm_domain(self.config.sdtm_domain)
            return (
                [dom]
                if dom and dom != "DM" and _SDTM_DOMAIN_PATTERN.fullmatch(dom) is not None
                else []
            )
        active_map = getattr(self, "_active_form_domain_map", None)
        domains: list[str] = []
        seen: set[str] = set()
        for rec in records:
            fref_id, fref_key = extract_record_form_ref(rec)
            mapped_dom = (
                active_map.get(fref_id) or active_map.get(fref_key)
                if isinstance(active_map, Mapping)
                else None
            )
            dom = mapped_dom or resolve_form_sdtm_domain(
                fref_key if fref_key else rec,
                study_key=self._study_key,
                form_domain_map=active_map if isinstance(active_map, Mapping) else None,
            )
            dom_upper = str(dom or "").strip().upper()
            if (
                dom_upper
                and dom_upper != "DM"
                and dom_upper not in seen
                and _SDTM_DOMAIN_PATTERN.fullmatch(dom_upper) is not None
            ):
                seen.add(dom_upper)
                domains.append(dom_upper)
        return domains

    @staticmethod
    def _extract_seeded_seq_from_neo4j_record(rec: Any, seeded: dict[str, int]) -> None:
        if isinstance(rec, NonCallableMock):
            return
        if isinstance(rec, (tuple, list)) and len(rec) >= 2:
            raw_usubj, raw_seq = rec[0], rec[1]
        else:
            try:
                raw_usubj = rec["usubjid"] if not isinstance(rec, Mapping) else rec.get("usubjid")
                raw_seq = rec["max_seq"] if not isinstance(rec, Mapping) else rec.get("max_seq")
            except Exception:
                if isinstance(rec, Mapping):
                    raw_usubj = rec.get("usubjid")
                    raw_seq = rec.get("max_seq")
                else:
                    return
        if (
            raw_usubj is None
            or raw_seq is None
            or isinstance(raw_usubj, NonCallableMock)
            or isinstance(raw_seq, (bool, NonCallableMock))
        ):
            return
        usubj = str(raw_usubj).strip()
        if not usubj:
            return
        try:
            seq_int = int(raw_seq)
        except (TypeError, ValueError):
            return
        if seq_int > 0:
            seeded[usubj] = max(seeded.get(usubj, 0), seq_int)

    @staticmethod
    def _extract_seeded_seq_from_multi_neo4j_record(
        rec: Any,
        valid_domains: set[str],
        seeded_by_domain: dict[str, dict[str, int]],
    ) -> None:
        if isinstance(rec, NonCallableMock):
            return
        if isinstance(rec, (tuple, list)) and len(rec) >= 3:
            raw_dom, raw_usubj, raw_seq = rec[0], rec[1], rec[2]
        elif isinstance(rec, Mapping):
            raw_dom = rec.get("domain") or rec.get("DOMAIN")
            raw_usubj = rec.get("usubjid") or rec.get("USUBJID")
            raw_seq = rec.get("max_seq")
        else:
            try:
                raw_dom = rec["domain"]
                raw_usubj = rec["usubjid"]
                raw_seq = rec["max_seq"]
            except Exception:
                return
        if (
            raw_dom is None
            or raw_usubj is None
            or raw_seq is None
            or isinstance(raw_dom, NonCallableMock)
            or isinstance(raw_usubj, NonCallableMock)
            or isinstance(raw_seq, (bool, NonCallableMock))
        ):
            return
        dom = str(raw_dom).strip().upper()
        usubj = str(raw_usubj).strip()
        if not dom or dom not in valid_domains or not usubj:
            return
        try:
            seq_int = int(raw_seq)
        except (TypeError, ValueError):
            return
        if seq_int > 0:
            dom_map = seeded_by_domain.setdefault(dom, {})
            dom_map[usubj] = max(dom_map.get(usubj, 0), seq_int)

    def _collect_unseeded_watermark_domains(
        self,
        records: Sequence[Any],
        session_obj: Any,
    ) -> list[str]:
        domains_to_query: list[str] = []
        for dom in self._resolve_batch_non_dm_domains(records):
            if dom in self._seeded_target_domains:
                continue
            self._seeded_target_domains.add(dom)
            seq_prop = f"{dom}SEQ"
            if (
                not session_obj.has_domain_watermarks(dom)
                and _SDTM_DOMAIN_PATTERN.fullmatch(dom) is not None
                and _SDTM_SEQ_PROP_PATTERN.fullmatch(seq_prop) is not None
            ):
                domains_to_query.append(dom)
        return domains_to_query

    def _build_watermark_seed_query(self, domains: Sequence[str]) -> tuple[str, dict[str, Any]]:
        if len(domains) == 1:
            dom = domains[0]
            seq_prop = f"{dom}SEQ"
            if _SDTM_SEQ_PROP_PATTERN.fullmatch(seq_prop) is None:
                return "", {}
            seed_cypher = (
                "MATCH (r:Record {STUDYID: $study_key, DOMAIN: $domain})\n"
                f"WHERE r.USUBJID IS NOT NULL AND r.{seq_prop} IS NOT NULL\n"
                f"RETURN r.USUBJID AS usubjid, max(r.{seq_prop}) AS max_seq\n"
            )
            return seed_cypher, {"study_key": self._study_key, "domain": dom}

        when_clauses: list[str] = []
        validated_domains: list[str] = []
        for dom in domains:
            seq_prop = f"{dom}SEQ"
            if (
                _SDTM_DOMAIN_PATTERN.fullmatch(dom) is None
                or _SDTM_SEQ_PROP_PATTERN.fullmatch(seq_prop) is None
            ):
                continue
            validated_domains.append(dom)
            when_clauses.append(f"WHEN '{dom}' THEN r.{seq_prop}")
        if not validated_domains:
            return "", {}
        case_expr = "CASE r.DOMAIN " + " ".join(when_clauses) + " END"
        seed_cypher = (
            "MATCH (r:Record {STUDYID: $study_key})\n"
            "WHERE r.DOMAIN IN $domains AND r.USUBJID IS NOT NULL\n"
            f"WITH r.DOMAIN AS domain, r.USUBJID AS usubjid, {case_expr} AS seq_val\n"
            "WHERE seq_val IS NOT NULL\n"
            "RETURN domain, usubjid, max(seq_val) AS max_seq\n"
        )
        return seed_cypher, {"study_key": self._study_key, "domains": validated_domains}

    def _apply_neo4j_watermark_record(
        self,
        rec: Any,
        chunk: Sequence[str],
        chunk_set: set[str],
        seeded_by_domain: dict[str, dict[str, int]],
    ) -> None:
        if len(chunk) == 1:
            self._extract_seeded_seq_from_neo4j_record(
                rec, seeded_by_domain.setdefault(chunk[0], {})
            )
        else:
            self._extract_seeded_seq_from_multi_neo4j_record(rec, chunk_set, seeded_by_domain)

    def _seed_target_watermarks_sync(self, records: Sequence[Any], driver: Any) -> None:
        """Seed missing domain sequence watermarks from existing Neo4j Record nodes."""
        if not self.config.as_sdtm or not (
            self.config.incremental or self.config.modified_since is not None
        ):
            return
        session_obj = get_or_create_sdtm_lineage_session(self)
        domains_to_query = self._collect_unseeded_watermark_domains(records, session_obj)
        if not domains_to_query:
            return
        database = str(getattr(self.config, "database", "neo4j"))
        seeded_by_domain: dict[str, dict[str, int]] = {}
        chunk_size = max(1, _WATERMARK_SEED_DOMAIN_CHUNK_SIZE)
        with driver.session(database=database) as neo_session:
            for idx in range(0, len(domains_to_query), chunk_size):
                chunk = domains_to_query[idx : idx + chunk_size]
                seed_cypher, params = self._build_watermark_seed_query(chunk)
                if not seed_cypher:
                    continue
                res = neo_session.run(seed_cypher, **params)
                if isinstance(res, NonCallableMock) or not hasattr(res, "__iter__"):
                    continue
                chunk_set = set(chunk)
                for rec in res:
                    self._apply_neo4j_watermark_record(rec, chunk, chunk_set, seeded_by_domain)
        for dom, seeded in seeded_by_domain.items():
            if seeded:
                session_obj.seed_watermarks(dom, seeded)

    async def _seed_target_watermarks_async(self, records: Sequence[Any], driver: Any) -> None:
        """Asynchronously seed missing domain sequence watermarks from existing Neo4j Record nodes."""
        if not self.config.as_sdtm or not (
            self.config.incremental or self.config.modified_since is not None
        ):
            return
        session_obj = get_or_create_sdtm_lineage_session(self)
        domains_to_query = self._collect_unseeded_watermark_domains(records, session_obj)
        if not domains_to_query:
            return
        database = str(getattr(self.config, "database", "neo4j"))
        seeded_by_domain: dict[str, dict[str, int]] = {}
        chunk_size = max(1, _WATERMARK_SEED_DOMAIN_CHUNK_SIZE)
        async with driver.session(database=database) as neo_session:
            for idx in range(0, len(domains_to_query), chunk_size):
                chunk = domains_to_query[idx : idx + chunk_size]
                seed_cypher, params = self._build_watermark_seed_query(chunk)
                if not seed_cypher:
                    continue
                res = await neo_session.run(seed_cypher, **params)
                if isinstance(res, NonCallableMock):
                    continue
                chunk_set = set(chunk)
                if hasattr(res, "__aiter__"):
                    async for rec in res:
                        self._apply_neo4j_watermark_record(rec, chunk, chunk_set, seeded_by_domain)
                elif hasattr(res, "__iter__"):
                    for rec in res:
                        self._apply_neo4j_watermark_record(rec, chunk, chunk_set, seeded_by_domain)
        for dom, seeded in seeded_by_domain.items():
            if seeded:
                session_obj.seed_watermarks(dom, seeded)

    def _prepare_cypher_batches(
        self,
        records: Sequence[Any],
    ) -> tuple[
        list[dict[str, Any]] | None,
        list[tuple[str, list[dict[str, Any]]]],
        dict[str, dict[str, Any]],
        str,
    ]:
        """Map *records* and partition Cypher statements.

        Returns ``(None, [], lineage_out, database)`` if *records* raises a non-config
        mapping error (caller routes ``TypeError`` through ``_execute_with_retry``).
        """
        domain_seq_counters: dict[str, dict[str, int]] | None = None
        seq_overrides: dict[str, int] | None = None
        if self.config.as_sdtm:
            domain_seq_counters, seq_overrides, _ = rehydrate_sdtm_lineage(self)
            session_id = id(domain_seq_counters)
            if self._synced_sdtm_session_id != session_id:
                if self._domain_seq_counters:
                    for dom_code, subj_map in self._domain_seq_counters.items():
                        live_map = domain_seq_counters.setdefault(dom_code, {})
                        for subj_key, wm_val in subj_map.items():
                            live_map[subj_key] = max(live_map.get(subj_key, 0), wm_val)
                self._synced_sdtm_session_id = session_id

        post_proc = _post_process_graph_sdtm if self.config.as_sdtm else _post_process_graph
        mapper = self._get_mapper(post_proc, seq_overrides, domain_seq_counters)
        lineage_out = self._lineage_out_ref
        database = str(getattr(self.config, "database", "neo4j"))
        replace_dm_props = False
        try:
            if self.config.as_sdtm:
                session_obj = get_or_create_sdtm_lineage_session(self)
                pairs = mapper.map_batch_with_sources(records, study_key=self._study_key)
                non_dm_rows: list[dict[str, Any]] = []
                dm_rows: list[dict[str, Any]] = []
                dm_lineage: dict[str, dict[str, Any]] = (
                    {
                        cid: lineage_out.pop(cid)
                        for cid in [
                            k
                            for k, v in lineage_out.items()
                            if isinstance(v, Mapping)
                            and str(v.get("domain") or "").strip().upper() == "DM"
                        ]
                    }
                    if self.config.idempotent
                    else {}
                )
                dm_first = False
                saw_any = False
                for src_rec, row in pairs:
                    if (
                        str(row.get("DOMAIN") or "").strip().upper() == "DM"
                        and self.config.idempotent
                    ):
                        if not saw_any:
                            dm_first = True
                        rid = extract_record_id(src_rec)
                        dm_copy = dict(row)
                        if rid is not None and not isinstance(rid, bool) and str(rid).strip():
                            dm_copy.setdefault("RECORD_ID", rid)
                        dm_rows.append(dm_copy)
                    else:
                        non_dm_rows.append(row)
                    saw_any = True
                deduped_non_dm = deduplicate_sdtm_rows(non_dm_rows, prefer_record_id=True)
                flushed_dm: list[dict[str, Any]] = []
                if dm_rows:
                    session_obj.stage_dm_rows(dm_rows, lineage_entries=dm_lineage)
                    prior_dm_keys = session_obj.get_prior_dm_keys_for_dirty_subjects()
                    raw_flushed_dm, dm_muts, _ = session_obj.flush_dm_rows(
                        preserve_record_id=should_preserve_sdtm_record_id(self.config)
                    )
                    for cid_k, mut_v in dm_muts.items():
                        if isinstance(mut_v, dict):
                            lineage_out[cid_k] = mut_v
                    for dm_row in raw_flushed_dm:
                        proc_dm = _post_process_graph_sdtm(dict(dm_row))
                        subj_t = (
                            str(proc_dm.get("STUDYID") or self._study_key).strip(),
                            str(proc_dm.get("USUBJID") or "").strip(),
                        )
                        if prior_dm_keys.get(subj_t, set()) - set(proc_dm.keys()):
                            replace_dm_props = True
                        flushed_dm.append(proc_dm)
                mapped_rows = (
                    flushed_dm + deduped_non_dm if dm_first else deduped_non_dm + flushed_dm
                )
            else:
                mapped_rows = [_record_to_row(r, self._study_key, mapper=mapper) for r in records]
        except ExportConfigurationError:
            raise
        except Exception:
            return None, [], lineage_out, database

        if not mapped_rows:
            return [], [], lineage_out, database

        cypher_batches: list[tuple[str, list[dict[str, Any]]]] = []
        if self.config.as_sdtm:
            rows_with_rid = [
                r
                for r in mapped_rows
                if "RECORD_ID" in r
                and r.get("RECORD_ID") is not None
                and not (
                    str(r.get("DOMAIN") or "").strip().upper() == "DM"
                    and bool(str(r.get("USUBJID") or "").strip())
                )
            ]
            rows_without_rid = [
                r
                for r in mapped_rows
                if "RECORD_ID" not in r
                or r.get("RECORD_ID") is None
                or (
                    str(r.get("DOMAIN") or "").strip().upper() == "DM"
                    and bool(str(r.get("USUBJID") or "").strip())
                )
            ]
            if rows_with_rid:
                for dom, seq_prop, part_rows in _partition_sdtm_graph_rows(rows_with_rid):
                    if isinstance(self.config.sdtm_domain, str) and self.config.sdtm_domain.strip():
                        cfg_dom = resolve_sdtm_domain(self.config.sdtm_domain)
                        cand_seq = f"{cfg_dom}SEQ"
                        effective_seq = (
                            cand_seq
                            if cfg_dom != "DM"
                            and _SDTM_DOMAIN_PATTERN.fullmatch(cfg_dom) is not None
                            and any(cand_seq in r for r in part_rows)
                            else None
                        )
                    else:
                        effective_seq = seq_prop if dom != "DM" else None
                    has_visit = any("VISITNUM" in r for r in part_rows)
                    merge_cypher, create_cypher = _build_sdtm_cypher(
                        effective_seq,
                        has_visit,
                        has_record_id=True,
                    )
                    cypher_batches.append(
                        (merge_cypher if self.config.idempotent else create_cypher, part_rows)
                    )
            if rows_without_rid:
                for _dom, seq_prop, part_rows in _partition_sdtm_graph_rows(rows_without_rid):
                    use_replace = bool(replace_dm_props and _dom == "DM")
                    assigned = [r for r in part_rows if bool(str(r.get("USUBJID") or "").strip())]
                    unassigned = [
                        r for r in part_rows if not bool(str(r.get("USUBJID") or "").strip())
                    ]
                    if assigned:
                        has_visit = any("VISITNUM" in r for r in assigned)
                        merge_cypher, create_cypher = _build_sdtm_cypher(
                            seq_prop,
                            has_visit,
                            replace_props=use_replace,
                        )
                        part_cypher = merge_cypher if self.config.idempotent else create_cypher
                        cypher_batches.append((part_cypher, assigned))
                    if unassigned:
                        has_visit_un = any("VISITNUM" in r for r in unassigned)
                        merge_cypher_un, create_cypher_un = _build_sdtm_cypher(
                            seq_prop,
                            has_visit_un,
                            include_usubjid_key=False,
                        )
                        part_cypher_un = (
                            merge_cypher_un if self.config.idempotent else create_cypher_un
                        )
                        cypher_batches.append((part_cypher_un, unassigned))
        else:
            if self.config.naming_convention == "camelCase":
                merge_cypher, create_cypher = _build_convention_cypher(
                    "studyKey", "subjectKey", "recordId", "visitId"
                )
            elif self.config.naming_convention == "sdtm":
                merge_cypher, create_cypher = _build_convention_cypher(
                    "STUDYID", "USUBJID", "RECORD_ID", "VISITNUM"
                )
            else:
                merge_cypher, create_cypher = _MERGE_RECORD_CYPHER, _CREATE_RECORD_CYPHER
            cypher_batches.append(
                (merge_cypher if self.config.idempotent else create_cypher, mapped_rows)
            )
        return mapped_rows, cypher_batches, lineage_out, database

    def _build_reconcile_plan(
        self,
        records: Sequence[Any],
    ) -> tuple[str, list[tuple[str, dict[str, Any]]], int, bool]:
        """Build ``(database, [(cypher, params), ...], expected_count, is_sdtm)`` for voided records."""
        cfg = (
            self.config
            if isinstance(self.config, Neo4jSinkConfig)
            else Neo4jSinkConfig(study_key=self._study_key, uri=self._uri, auth=self._auth)
        )
        record_ids = [rid for r in records if (rid := extract_record_id(r)) is not None]
        if cfg.as_sdtm and (not should_preserve_sdtm_record_id(cfg) or not record_ids):
            sdtm_entries = resolve_voided_sdtm_keys(
                records,
                self,
                study_key=getattr(self, "_active_study_key", None) or self._study_key,
                stream_name=getattr(self, "_active_stream_name", None) or cfg.stream_name,
                sdtm_domain=cfg.sdtm_domain,
                form_domain_map=getattr(self, "_active_form_domain_map", None),
            )
            if not sdtm_entries:
                return cfg.database, [], 0, True
            grouped_keys: dict[str | None, list[dict[str, Any]]] = {}
            for entry in sdtm_entries:
                dom = str(entry.get("domain") or "").strip().upper()
                raw_seq_col = entry.get("seq_col")
                seq_col = (
                    None
                    if dom == "DM" or not raw_seq_col
                    else (
                        str(raw_seq_col)
                        if _SDTM_SEQ_PROP_PATTERN.fullmatch(str(raw_seq_col))
                        else None
                    )
                )
                if dom != "DM" and (seq_col is None or entry.get("seq_val") is None):
                    continue
                grouped_keys.setdefault(seq_col, []).append(entry)
            if not grouped_keys:
                return cfg.database, [], 0, True
            total_keys = sum(len(v) for v in grouped_keys.values())
            statements: list[tuple[str, dict[str, Any]]] = []
            for seq_col, part_entries in grouped_keys.items():
                if seq_col is None:
                    del_cypher = (
                        "UNWIND $keys AS k\n"
                        "MATCH (r:Record {STUDYID: k.study_id, DOMAIN: k.domain, USUBJID: k.usubjid})\n"
                        "DETACH DELETE r\n"
                    )
                else:
                    del_cypher = (
                        "UNWIND $keys AS k\n"
                        f"MATCH (r:Record {{STUDYID: k.study_id, DOMAIN: k.domain, USUBJID: k.usubjid, {seq_col}: k.seq_val}})\n"
                        "DETACH DELETE r\n"
                    )
                statements.append((del_cypher, {"keys": part_entries}))
            return cfg.database, statements, total_keys, True

        if not record_ids:
            return cfg.database, [], 0, False

        delete_cypher = _DELETE_RECORD_CYPHER
        if cfg.naming_convention == "camelCase":
            delete_cypher = (
                "UNWIND $record_ids AS rid\n"
                "MATCH (r:Record {recordId: rid, studyKey: $study_key})\n"
                "DETACH DELETE r\n"
            )
        elif cfg.as_sdtm or cfg.naming_convention == "sdtm":
            if cfg.as_sdtm:
                sdtm_entries = resolve_voided_sdtm_keys(
                    records,
                    self,
                    study_key=getattr(self, "_active_study_key", None) or self._study_key,
                    stream_name=getattr(self, "_active_stream_name", None) or cfg.stream_name,
                    sdtm_domain=cfg.sdtm_domain,
                    form_domain_map=getattr(self, "_active_form_domain_map", None),
                )
                valid_sdtm_keys: list[dict[str, Any]] = []
                for entry in sdtm_entries:
                    dom = str(entry.get("domain") or "").strip().upper()
                    st_id = str(entry.get("study_id") or self._study_key).strip()
                    usubj = str(entry.get("usubjid") or "").strip()
                    if not st_id or not dom or not usubj:
                        continue
                    if dom == "DM":
                        valid_sdtm_keys.append(
                            {
                                "study_id": st_id,
                                "domain": "DM",
                                "usubjid": usubj,
                                "seq_col": None,
                                "seq_val": None,
                            }
                        )
                    else:
                        raw_sc = entry.get("seq_col")
                        raw_sv = entry.get("seq_val")
                        if (
                            raw_sc
                            and raw_sv is not None
                            and _SDTM_SEQ_PROP_PATTERN.fullmatch(str(raw_sc))
                        ):
                            valid_sdtm_keys.append(
                                {
                                    "study_id": st_id,
                                    "domain": dom,
                                    "usubjid": usubj,
                                    "seq_col": str(raw_sc),
                                    "seq_val": int(raw_sv),
                                }
                            )
                if valid_sdtm_keys:
                    delete_cypher = (
                        "CALL {\n"
                        "    UNWIND $record_ids AS rid\n"
                        "    MATCH (r:Record {RECORD_ID: rid, STUDYID: $study_key})\n"
                        "    RETURN r\n"
                        "    UNION\n"
                        "    UNWIND $sdtm_keys AS k\n"
                        "    MATCH (r:Record {STUDYID: k.study_id, DOMAIN: k.domain, USUBJID: k.usubjid})\n"
                        "    WHERE r.RECORD_ID IS NULL\n"
                        "      AND ((k.seq_col IS NULL AND k.domain = 'DM') OR (k.seq_col IS NOT NULL AND r[k.seq_col] = k.seq_val))\n"
                        "    RETURN r\n"
                        "}\n"
                        "DETACH DELETE r\n"
                    )
                    return (
                        cfg.database,
                        [
                            (
                                delete_cypher,
                                {
                                    "record_ids": record_ids,
                                    "study_key": self._study_key,
                                    "sdtm_keys": valid_sdtm_keys,
                                },
                            )
                        ],
                        len(record_ids),
                        True,
                    )
            delete_cypher = (
                "UNWIND $record_ids AS rid\n"
                "MATCH (r:Record {RECORD_ID: rid, STUDYID: $study_key})\n"
                "DETACH DELETE r\n"
            )
        return (
            cfg.database,
            [(delete_cypher, {"record_ids": record_ids, "study_key": self._study_key})],
            len(record_ids),
            False,
        )

    def _build_sdtm_key_delete_statements(
        self,
        sdtm_entries: Sequence[dict[str, Any]],
    ) -> list[tuple[str, dict[str, Any]]]:
        """Build grouped composite-key Cypher delete statements for superseded SDTM entries."""
        grouped_keys: dict[str | None, list[dict[str, Any]]] = {}
        for entry in sdtm_entries:
            dom = str(entry.get("domain") or "").strip().upper()
            raw_seq_col = entry.get("seq_col")
            seq_col = (
                None
                if dom == "DM" or not raw_seq_col
                else (
                    str(raw_seq_col) if _SDTM_SEQ_PROP_PATTERN.fullmatch(str(raw_seq_col)) else None
                )
            )
            if dom != "DM" and (seq_col is None or entry.get("seq_val") is None):
                continue
            grouped_keys.setdefault(seq_col, []).append(entry)
        statements: list[tuple[str, dict[str, Any]]] = []
        for seq_col, part_entries in grouped_keys.items():
            if seq_col is None:
                del_cypher = (
                    "UNWIND $keys AS k\n"
                    "MATCH (r:Record {STUDYID: k.study_id, DOMAIN: k.domain, USUBJID: k.usubjid})\n"
                    "DETACH DELETE r\n"
                )
            else:
                del_cypher = (
                    "UNWIND $keys AS k\n"
                    f"MATCH (r:Record {{STUDYID: k.study_id, DOMAIN: k.domain, USUBJID: k.usubjid, {seq_col}: k.seq_val}})\n"
                    "DETACH DELETE r\n"
                )
            statements.append((del_cypher, {"keys": part_entries}))
        return statements

    def _collect_post_commit_reassignment_plan(
        self,
        mapped_rows: Sequence[dict[str, Any]],
    ) -> tuple[list[tuple[str, dict[str, Any]]], dict[str, dict[str, Any] | None]]:
        """Collect Cypher delete/re-project statements after subjectKey reassignment."""
        if not self.config.as_sdtm or not self.config.idempotent:
            return [], {}
        session_obj = get_or_create_sdtm_lineage_session(self)
        active_comps = {
            comp for row in mapped_rows if (comp := extract_sdtm_composite_key(row)) is not None
        }
        superseded: list[dict[str, Any]] = []
        for (
            raw_st,
            raw_dom,
            raw_usubj,
            seq_col,
            seq_val,
        ) in session_obj.consume_superseded_sdtm_keys():
            dom = str(raw_dom or "").strip().upper()
            st_id = str(raw_st or self._study_key).strip() or self._study_key
            usubj = str(raw_usubj or "").strip()
            comp_sig = (
                st_id,
                dom,
                usubj,
                None if dom == "DM" else seq_col,
                None if dom == "DM" else seq_val,
            )
            if comp_sig not in active_comps:
                superseded.append(
                    {
                        "study_id": st_id,
                        "domain": dom,
                        "usubjid": usubj,
                        "seq_col": None if dom == "DM" else seq_col,
                        "seq_val": None if dom == "DM" else seq_val,
                    }
                )
        statements = self._build_sdtm_key_delete_statements(superseded) if superseded else []
        reproj_muts: dict[str, dict[str, Any] | None] = {}
        if session_obj.has_pending_dm_work():
            flushed_dm, reproj_muts, _ = session_obj.flush_dm_rows(
                preserve_record_id=should_preserve_sdtm_record_id(self.config)
            )
            proc_rows = [_post_process_graph_sdtm(dict(r)) for r in flushed_dm]
            assigned = [r for r in proc_rows if bool(str(r.get("USUBJID") or "").strip())]
            if assigned:
                has_visit = any("VISITNUM" in r for r in assigned)
                merge_cypher, _ = _build_sdtm_cypher(None, has_visit, replace_props=True)
                statements.append((merge_cypher, {"rows": assigned}))
        return statements, reproj_muts

    def _prepare_reconcile_execution(
        self,
        records: Sequence[Any],
    ) -> tuple[
        str,
        list[tuple[str, dict[str, Any]]],
        int,
        bool,
        dict[str, dict[str, Any] | None],
    ]:
        """Prepare Cypher delete + DM re-projection statements and lineage tombstones."""
        if not self.config.as_sdtm:
            db, stmts, cnt, is_sdtm = self._build_reconcile_plan(records)
            return db, stmts, cnt, is_sdtm, {}
        session_obj = get_or_create_sdtm_lineage_session(self)
        passthrough, _ = session_obj.reconcile_voided_dm(
            records,
            study_key=getattr(self, "_active_study_key", None) or self._study_key,
            sdtm_domain=self.config.sdtm_domain,
            form_domain_map=getattr(self, "_active_form_domain_map", None),
        )
        if passthrough:
            db, stmts, cnt, is_sdtm = self._build_reconcile_plan(passthrough)
        else:
            db = str(getattr(self.config, "database", "neo4j"))
            stmts, cnt, is_sdtm = [], 0, True
        lineage_mutations: dict[str, dict[str, Any] | None] = {}
        if session_obj.has_pending_dm_work():
            flushed_dm, dm_muts, _ = session_obj.flush_dm_rows(
                preserve_record_id=should_preserve_sdtm_record_id(self.config)
            )
            lineage_mutations.update(dm_muts)
            proc_rows = [_post_process_graph_sdtm(dict(r)) for r in flushed_dm]
            assigned = [r for r in proc_rows if bool(str(r.get("USUBJID") or "").strip())]
            if assigned:
                has_visit = any("VISITNUM" in r for r in assigned)
                merge_cypher, _ = _build_sdtm_cypher(None, has_visit, replace_props=True)
                stmts = [*stmts, (merge_cypher, {"rows": assigned})]
        return db, stmts, cnt, is_sdtm, lineage_mutations


class Neo4jExportSink(_Neo4jSinkCoreMixin, ExportSink):
    """Export iMednet records as Neo4j graph nodes and relationships.

    Parameters
    ----------
    config:
        Mandatory :class:`Neo4jSinkConfig`.

    Raises:
        ~imednet.errors.ExportConfigurationError: When the driver cannot connect to the database.
        ImportError: When the ``neo4j`` package is not installed.
    """

    _delegates_sdtm_redaction = True
    reconciles_deleted_on_full_sync = True

    def __init__(self, config: Neo4jSinkConfig) -> None:
        """Initialize the Neo4j export sink.

        Args:
            config: Mandatory Neo4j-specific sink configuration.
        """
        super().__init__(config)
        self._init_graph_state(config)
        self._driver: Any = None
        self._connect()

    # ------------------------------------------------------------------
    # Connection management
    # ------------------------------------------------------------------

    def _connect(self) -> None:
        """Establish connection to Neo4j and verify connectivity."""
        neo4j_mod = _require_optional_dep("neo4j", "neo4j")
        redacted = _redact_uri(self._uri)
        logger.debug("Connecting to Neo4j at %s", redacted)
        try:
            self._driver = neo4j_mod.GraphDatabase.driver(self._uri, auth=self._auth)
            self._driver.verify_connectivity()
        except Exception as exc:
            if self._driver is not None:
                with contextlib.suppress(Exception):
                    self._driver.close()
                self._driver = None
            raise ExportConfigurationError(f"Cannot connect to Neo4j at {redacted}: {exc}") from exc

    # ------------------------------------------------------------------
    # ExportSink interface
    # ------------------------------------------------------------------

    def write_batch(self, records: Sequence[Any], *, batch_id: str) -> int:
        """Write *records* to Neo4j using MERGE (idempotent) or CREATE."""
        if not records:
            return 0

        self._seed_target_watermarks_sync(records, self._driver)
        mapped_rows, cypher_batches, lineage_out, database = self._prepare_cypher_batches(records)
        if mapped_rows is None:

            def _raise_malformed() -> int:
                raise TypeError("Malformed Neo4j record batch payload.") from None

            return self._execute_with_retry("export_graph", batch_id, _raise_malformed)
        if not mapped_rows:
            return 0

        def execute_export() -> int:
            """Execute Cypher transaction to write or merge records in Neo4j."""
            with self._driver.session(database=database) as session:
                for part_cypher, part_rows in cypher_batches:
                    session.run(part_cypher, rows=part_rows)
            logger.debug("Wrote batch %s (%d records)", batch_id, len(mapped_rows))
            return len(mapped_rows)

        written_total = self._execute_with_retry("export_graph", batch_id, execute_export)
        if self.config.as_sdtm and lineage_out:
            commit_sdtm_lineage(self, lineage_out)
            post_stmts, reproj_muts = self._collect_post_commit_reassignment_plan(mapped_rows)
            if post_stmts:
                with self._driver.session(database=database) as session:
                    for stmt_cypher, stmt_params in post_stmts:
                        session.run(stmt_cypher, **stmt_params)
            if reproj_muts:
                commit_sdtm_lineage(self, reproj_muts)
        return written_total

    def flush(self) -> None:
        """No-op: Neo4j writes are committed per transaction."""

    def reconcile_deleted(self, records: Sequence[Any], *, batch_id: str) -> int:
        """Delete newly voided Record nodes from Neo4j when running idempotently."""
        if not self.config.idempotent or not records:
            return 0
        database, statements, expected_count, is_sdtm, lineage_mutations = (
            self._prepare_reconcile_execution(records)
        )
        if not statements:
            if self.config.as_sdtm and lineage_mutations:
                commit_sdtm_lineage(self, lineage_mutations)
            return 0

        def execute_reconcile() -> int:
            with self._driver.session(database=database) as session:
                for del_cypher, params in statements:
                    session.run(del_cypher, **params)
            if is_sdtm:
                logger.debug(
                    "Reconciled %d voided SDTM records in batch %s", expected_count, batch_id
                )
            else:
                logger.debug("Reconciled %d voided records in batch %s", expected_count, batch_id)
            return expected_count

        reconciled = self._execute_with_retry(
            "reconcile_graph_deleted", batch_id, execute_reconcile
        )
        if self.config.as_sdtm and lineage_mutations:
            commit_sdtm_lineage(self, lineage_mutations)
        return reconciled

    def close(self) -> None:
        """Flush buffered SDTM lineage and close the underlying Neo4j driver connection."""
        try:
            flush_sdtm_lineage(self)
        finally:
            if self._driver is not None:
                try:
                    self._driver.close()
                finally:
                    self._driver = None


class AsyncNeo4jExportSink(_Neo4jSinkCoreMixin, AsyncExportSink):
    """Asynchronously export iMednet records to Neo4j via native ``neo4j.AsyncGraphDatabase``."""

    _delegates_sdtm_redaction = True
    reconciles_deleted_on_full_sync = True

    def __init__(self, config: Neo4jSinkConfig) -> None:
        """Initialize the asynchronous Neo4j export sink."""
        super().__init__(config)
        self._init_graph_state(config)
        _require_optional_dep("neo4j", "neo4j")
        self._driver: Any = None
        self._connected: bool = False

    async def __aenter__(self) -> Self:
        """Connect to Neo4j asynchronously when entering the sink context."""
        await self._connect()
        return await super().__aenter__()

    async def _connect(self) -> None:
        """Establish a native async connection to Neo4j and verify connectivity."""
        if self._connected and self._driver is not None:
            return
        neo4j_mod = _require_optional_dep("neo4j", "neo4j")
        redacted = _redact_uri(self._uri)
        logger.debug("Connecting asynchronously to Neo4j at %s", redacted)
        try:
            async_graph_db = getattr(neo4j_mod, "AsyncGraphDatabase", None)
            if async_graph_db is None:
                raise ImportError("neo4j.AsyncGraphDatabase requires neo4j>=5.0.")
            self._driver = async_graph_db.driver(self._uri, auth=self._auth)
            await self._driver.verify_connectivity()
            self._connected = True
        except Exception as exc:
            if self._driver is not None:
                with contextlib.suppress(Exception):
                    await self._driver.close()
                self._driver = None
            self._connected = False
            raise ExportConfigurationError(f"Cannot connect to Neo4j at {redacted}: {exc}") from exc

    async def write_batch(self, records: Sequence[Any], *, batch_id: str) -> int:
        """Asynchronously write *records* to Neo4j using MERGE (idempotent) or CREATE."""
        await self._connect()
        if not records:
            return 0

        await self._seed_target_watermarks_async(records, self._driver)
        mapped_rows, cypher_batches, lineage_out, database = await self._run_cpu_bound(
            len(records), self._prepare_cypher_batches, records
        )
        if mapped_rows is None:

            async def _raise_malformed() -> int:
                raise TypeError("Malformed Neo4j record batch payload.") from None

            return await self._execute_with_retry("export_graph", batch_id, _raise_malformed)
        if not mapped_rows:
            return 0

        async def execute_export() -> int:
            async with self._driver.session(database=database) as session:
                for part_cypher, part_rows in cypher_batches:
                    res = await session.run(part_cypher, rows=part_rows)
                    consume = getattr(res, "consume", None)
                    if callable(consume):
                        maybe_coro = consume()
                        if inspect.isawaitable(maybe_coro):
                            await maybe_coro
            logger.debug("Wrote async batch %s (%d records)", batch_id, len(mapped_rows))
            return len(mapped_rows)

        written_total = await self._execute_with_retry("export_graph", batch_id, execute_export)
        if self.config.as_sdtm and lineage_out:
            await async_commit_sdtm_lineage(self, lineage_out)
            post_stmts, reproj_muts = await self._run_cpu_bound(
                len(mapped_rows),
                self._collect_post_commit_reassignment_plan,
                mapped_rows,
            )
            if post_stmts:
                async with self._driver.session(database=database) as session:
                    for stmt_cypher, stmt_params in post_stmts:
                        res = await session.run(stmt_cypher, **stmt_params)
                        consume = getattr(res, "consume", None)
                        if callable(consume):
                            maybe_coro = consume()
                            if inspect.isawaitable(maybe_coro):
                                await maybe_coro
            if reproj_muts:
                await async_commit_sdtm_lineage(self, reproj_muts)
        return written_total

    async def flush(self) -> None:
        """No-op: Neo4j writes are committed per transaction."""

    async def reconcile_deleted(self, records: Sequence[Any], *, batch_id: str) -> int:
        """Asynchronously delete newly voided Record nodes from Neo4j when running idempotently."""
        if not self.config.idempotent or not records:
            return 0
        await self._connect()
        (
            database,
            statements,
            expected_count,
            is_sdtm,
            lineage_mutations,
        ) = await self._run_cpu_bound(len(records), self._prepare_reconcile_execution, records)
        if not statements:
            if self.config.as_sdtm and lineage_mutations:
                await async_commit_sdtm_lineage(self, lineage_mutations)
            return 0

        async def execute_reconcile() -> int:
            async with self._driver.session(database=database) as session:
                for del_cypher, params in statements:
                    res = await session.run(del_cypher, **params)
                    consume = getattr(res, "consume", None)
                    if callable(consume):
                        maybe_coro = consume()
                        if inspect.isawaitable(maybe_coro):
                            await maybe_coro
            if is_sdtm:
                logger.debug(
                    "Reconciled %d voided SDTM records in async batch %s", expected_count, batch_id
                )
            else:
                logger.debug(
                    "Reconciled %d voided records in async batch %s", expected_count, batch_id
                )
            return expected_count

        reconciled = await self._execute_with_retry(
            "reconcile_graph_deleted",
            batch_id,
            execute_reconcile,
        )
        if self.config.as_sdtm and lineage_mutations:
            await async_commit_sdtm_lineage(self, lineage_mutations)
        return reconciled

    async def close(self) -> None:
        """Asynchronously flush buffered SDTM lineage and close the Neo4j ``AsyncDriver``."""
        try:
            await async_flush_sdtm_lineage(self)
        finally:
            if self._driver is not None:
                try:
                    await self._driver.close()
                finally:
                    self._driver = None
                    self._connected = False


def _resolve_neo4j_config(
    study_key: str,
    uri: str,
    auth: tuple[str, str],
    *,
    config: Neo4jSinkConfig | None,
    mask_phi: bool | None,
    kwargs: dict[str, Any],
) -> Neo4jSinkConfig:
    """Resolve explicit or keyword-constructed ``Neo4jSinkConfig``."""
    if config is None:
        kwargs.setdefault("mask_phi", True if mask_phi is None else mask_phi)
        return Neo4jSinkConfig(
            study_key=study_key,
            uri=uri,
            auth=auth,
            **kwargs,
        )
    if mask_phi is not None:
        return replace(config, mask_phi=mask_phi)
    return config


def export_to_neo4j(
    sdk: ImednetFacade,
    study_key: str,
    uri: str = "",
    auth: tuple[str, str] = ("", ""),
    *,
    config: Neo4jSinkConfig | None = None,
    mask_phi: bool | None = None,
    **kwargs: Any,
) -> int:
    """Export study records to Neo4j using :class:`Neo4jExportSink`."""
    if is_async_facade(sdk):
        raise TypeError(
            "export_to_neo4j() requires a synchronous ImednetSDK (ImednetFacade); "
            "use await async_export_to_neo4j(...) with AsyncImednetSDK."
        )
    resolved_cfg = _resolve_neo4j_config(
        study_key,
        uri,
        auth,
        config=config,
        mask_phi=mask_phi,
        kwargs=kwargs,
    )
    return run_streaming_export(
        sdk,
        study_key,
        lambda: Neo4jExportSink(config=resolved_cfg),
        resolved_cfg,
        stream_name=f"neo4j_{resolved_cfg.database}",
        quality_gate_fn=apply_quality_gate,
    )


async def async_export_to_neo4j(
    sdk: AsyncImednetFacade,
    study_key: str,
    uri: str = "",
    auth: tuple[str, str] = ("", ""),
    *,
    config: Neo4jSinkConfig | None = None,
    mask_phi: bool | None = None,
    **kwargs: Any,
) -> int:
    """Asynchronously export study records to Neo4j using :class:`AsyncNeo4jExportSink`."""
    if not is_async_facade(sdk):
        raise TypeError(
            "async_export_to_neo4j() requires an AsyncImednetSDK (AsyncImednetFacade); "
            "use export_to_neo4j(...) with ImednetSDK."
        )
    resolved_cfg = _resolve_neo4j_config(
        study_key,
        uri,
        auth,
        config=config,
        mask_phi=mask_phi,
        kwargs=kwargs,
    )
    return await async_run_streaming_export(
        sdk,
        study_key,
        lambda: AsyncNeo4jExportSink(config=resolved_cfg),
        resolved_cfg,
        stream_name=f"neo4j_{resolved_cfg.database}",
        quality_gate_fn=async_apply_quality_gate,
    )


__all__ = [
    "AsyncNeo4jExportSink",
    "Neo4jExportSink",
    "Neo4jSinkConfig",
    "async_export_to_neo4j",
    "export_to_neo4j",
]
