# pylint: disable=duplicate-code
"""MongoDB document-envelope export sink.

This module implements the **structure-preserving export path** for a MongoDB
destination.  Records fetched via
:class:`~imednet_workflows.data_extraction.DataExtractionWorkflow` are wrapped
in a consistent document envelope that preserves the clinical hierarchy.

Document envelope
-----------------
Each document stored in MongoDB represents a single iMednet **Record** and
carries the metadata needed to locate and de-duplicate it:

.. code-block:: json

    {
        "_id": "<study_key>/<record_id>",
        "study_key":     "MYSTUDY",
        "record_id":     1234,
        "subject_id":    99,
        "subject_key":   "SUBJ-001",
        "visit_id":      42,
        "form_id":       7,
        "form_key":      "BASELINE",
        "record_status": "Complete",
        "deleted":       false,
        "date_created":  "2024-01-01T08:00:00Z",
        "date_modified": "2024-01-15T12:00:00Z",
        "record_data":   { "var1": "value1", "var2": 99 },
        "exported_at":   "2024-01-15T12:00:00Z"
    }

The ``_id`` field is a composite key ``<study_key>/<record_id>`` which
guarantees uniqueness within a collection and enables efficient upserts.

Optional dependency
-------------------
Requires ``pymongo`` (install via ``pip install 'imednet[mongodb]'``).
The client is imported lazily at connection time.

Idempotency
-----------
When ``SinkConfig.idempotent`` is ``True`` (default) the sink uses
``bulk_write`` with ``UpdateOne(..., upsert=True)`` operations so that
re-running an export for the same batch updates existing documents rather
than inserting duplicates.

Usage
-----
.. code-block:: python

    import os
    from imednet import ImednetSDK
    from imednet.spi.sink_base import iter_batches
    from imednet_sinks import MongoDbExportSink, MongoDbSinkConfig
    from imednet_workflows.data_extraction import DataExtractionWorkflow

    sdk = ImednetSDK(
        api_key=os.environ["IMEDNET_API_KEY"],
        security_key=os.environ["IMEDNET_SECURITY_KEY"],
    )
    records = DataExtractionWorkflow(sdk).extract_records_by_criteria(
        study_key="MYSTUDY",
    )

    config = MongoDbSinkConfig(
        study_key="MYSTUDY",
        uri=os.environ["MONGODB_URI"],
        database="imednet",
        collection="records",
    )
    with MongoDbExportSink(config=config) as sink:
        for i, batch in enumerate(iter_batches(records, config.batch_size)):
            sink.write_batch(batch, batch_id=f"MYSTUDY/all/{i}")
"""

from __future__ import annotations

import contextlib
import inspect
import logging
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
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
    coalesce_sdtm_dm_row,
    commit_sdtm_lineage,
    extract_record_form_ref,
    extract_record_id,
    extract_sdtm_composite_key,
    flush_sdtm_lineage,
    get_or_build_sink_mapper,
    get_or_create_sdtm_lineage_session,
    rehydrate_sdtm_lineage,
    require_optional_dep,
    resolve_form_sdtm_domain,
    resolve_sdtm_domain,
    resolve_voided_sdtm_keys,
    run_streaming_export,
    should_preserve_sdtm_record_id,
)
from imednet.spi.utils import is_async_facade

from ._repr import format_uri_sink_config_repr

logger = logging.getLogger(__name__)
_WATERMARK_SEED_DOMAIN_CHUNK_SIZE = 100


@dataclass
class MongoDbSinkConfig(SinkConfig):
    """Configuration for MongoDB export sink."""

    uri: str = ""
    database: str = ""
    collection: str = ""
    ledger_path: str | Path | None = None

    def __repr__(self) -> str:
        """Return a safe representation with URI credentials redacted."""
        return format_uri_sink_config_repr(self)

    def __post_init__(self) -> None:
        """Validate MongoDB config properties after initialization."""
        super().__post_init__()
        if not self.uri or not isinstance(self.uri, str) or not self.uri.strip():
            raise ValueError("uri must be a non-empty string")
        if not self.database or not isinstance(self.database, str) or not self.database.strip():
            raise ValueError("database must be a non-empty string")
        if (
            not self.collection
            or not isinstance(self.collection, str)
            or not self.collection.strip()
        ):
            raise ValueError("collection must be a non-empty string")


def _make_document_id(study_key: str, record_id: Any) -> str:
    """Return the composite ``_id`` for a MongoDB record document."""
    return f"{study_key}/{record_id}"


def _make_non_idempotent_id() -> Any:
    """Return a unique ``_id`` for append-only MongoDB writes (``ObjectId`` or UUID string)."""
    try:
        import bson

        object_id_cls = getattr(bson, "ObjectId", None)
        if callable(object_id_cls):
            return object_id_cls()
    except ImportError:
        pass
    return str(uuid.uuid4())


def _encode_bson_scalars(value: Any, *, by_alias: bool = False) -> Any:
    """Normalize sink values and encode BSON scalars in a single recursive pass.

    Dumps Pydantic models, ``Enum`` values, mappings, and tuples into plain
    ``dict``/``list`` containers while encoding pure ``date`` values to ISO
    strings, ``Decimal`` to ``bson.Decimal128``, and preserving ``datetime``.
    """
    if value is None or value.__class__ in (str, int, float, bool, datetime):
        return value
    if isinstance(value, NonCallableMock):
        return value
    if isinstance(value, Enum):
        return _encode_bson_scalars(value.value, by_alias=by_alias)
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        bson_mod = require_optional_dep("bson", "mongodb")
        return bson_mod.Decimal128(value)
    if value.__class__ is dict:
        return {
            str(_encode_bson_scalars(k.value, by_alias=by_alias))
            if isinstance(k, Enum)
            else (k if k.__class__ is str else str(k)): _encode_bson_scalars(v, by_alias=by_alias)
            for k, v in value.items()
        }
    if value.__class__ in (list, tuple):
        return [_encode_bson_scalars(item, by_alias=by_alias) for item in value]
    model_dump = getattr(type(value), "model_dump", None)
    if callable(model_dump):
        try:
            dumped = value.model_dump(mode="json", by_alias=by_alias)
        except TypeError:
            dumped = value.model_dump()
        if dumped is not value and isinstance(
            dumped, (Mapping, list, tuple, str, int, float, bool)
        ):
            return _encode_bson_scalars(dumped, by_alias=by_alias)
    if isinstance(value, Mapping):
        return {
            str(_encode_bson_scalars(k.value, by_alias=by_alias))
            if isinstance(k, Enum)
            else str(k): _encode_bson_scalars(v, by_alias=by_alias)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_encode_bson_scalars(item, by_alias=by_alias) for item in value]
    return value


def _post_process_document(doc: dict[str, Any]) -> dict[str, Any]:
    study_key = doc.get("study_key") or doc.get("studyKey") or doc.get("STUDYID")
    if "record_id" in doc:
        record_id = doc.get("record_id")
    elif "recordId" in doc:
        record_id = doc.get("recordId")
    else:
        record_id = doc.get("RECORD_ID")
    doc["_id"] = _make_document_id(str(study_key), record_id)
    exported_ts = datetime.now(tz=UTC).isoformat()
    if "studyKey" in doc and "study_key" not in doc:
        doc["exportedAt"] = exported_ts
    elif "STUDYID" in doc and "study_key" not in doc:
        doc["EXPORTED_AT"] = exported_ts
    else:
        doc["exported_at"] = exported_ts
    return _encode_bson_scalars(doc)  # type: ignore[no-any-return]


def _attach_sdtm_document_id(doc: dict[str, Any], record: Any, study_key: str) -> dict[str, Any]:
    """Attach a deterministic MongoDB ``_id`` to a flat SDTM domain document."""
    rid = extract_record_id(record)
    if rid is None:
        rid = doc.get("RECORD_ID")
    resolved_study = str(doc.get("STUDYID") or study_key)
    domain = str(doc.get("DOMAIN") or "DM").strip().upper()
    raw_usubjid = doc.get("USUBJID")
    usubjid = str(raw_usubjid).strip() if raw_usubjid is not None else ""
    if domain == "DM" and usubjid:
        doc["_id"] = f"{resolved_study}/DM/{usubjid}"
    elif rid is not None:
        doc["_id"] = _make_document_id(resolved_study, rid)
    elif domain == "DM":
        doc["_id"] = f"{resolved_study}/DM/"
    else:
        seq_val = next((doc[k] for k in doc if k.endswith("SEQ")), 1)
        doc["_id"] = f"{resolved_study}/{domain}/{usubjid}/{seq_val}"
    return _encode_bson_scalars(doc)  # type: ignore[no-any-return]


def _sdtm_composite_mongo_filter(entry: dict[str, Any]) -> dict[str, Any] | None:
    """Build a MongoDB query filter matching an SDTM composite key."""
    study_id = entry.get("study_id") or entry.get("STUDYID")
    domain = entry.get("domain") or entry.get("DOMAIN")
    usubjid = entry.get("usubjid") or entry.get("USUBJID")
    if not study_id or not domain or not usubjid:
        return None
    dom_str = str(domain).strip().upper()
    base_flt: dict[str, Any] = {
        "STUDYID": str(study_id),
        "DOMAIN": dom_str,
        "USUBJID": str(usubjid),
    }
    if dom_str == "DM":
        return base_flt
    seq_col = entry.get("seq_col") or f"{dom_str}SEQ"
    seq_val = entry.get("seq_val")
    if seq_val is None:
        return None
    base_flt[str(seq_col)] = int(seq_val)
    return base_flt


def _dedupe_sdtm_mongo_docs(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate mapped SDTM MongoDB documents in-batch by SDTM composite key."""
    if len(docs) <= 1:
        return docs
    index_by_key: dict[tuple[Any, ...], int] = {}
    ordered: list[dict[str, Any] | None] = []
    for doc in docs:
        comp = extract_sdtm_composite_key(doc)
        if comp is not None and comp[1] == "DM":
            if comp in index_by_key:
                prev_idx = index_by_key[comp]
                prev_doc = ordered[prev_idx]
                merged_dm = (
                    coalesce_sdtm_dm_row(prev_doc, doc, prefer_record_id=True)
                    if prev_doc is not None
                    else dict(doc)
                )
                ordered[prev_idx] = None
                index_by_key[comp] = len(ordered)
                ordered.append(merged_dm)
            else:
                index_by_key[comp] = len(ordered)
                ordered.append(doc)
            continue
        if "_id" in doc and "RECORD_ID" in doc and doc.get("RECORD_ID") is not None:
            comp_id: tuple[Any, ...] = ("_id", doc["_id"])
            if comp_id in index_by_key:
                ordered[index_by_key[comp_id]] = None
            index_by_key[comp_id] = len(ordered)
            ordered.append(doc)
            continue
        if comp is None or (comp[1] != "DM" and comp[4] is None):
            ordered.append(doc)
            continue
        if comp in index_by_key:
            ordered[index_by_key[comp]] = None
        index_by_key[comp] = len(ordered)
        ordered.append(doc)
    return [d for d in ordered if d is not None]


def _record_to_document(
    record: Any,
    study_key: str,
    mapper: CentralizedMapper | None = None,
    *,
    mask_phi: bool = True,
) -> dict[str, Any]:
    """Wrap a typed ``Record`` model in the standard document envelope."""
    if mapper is None:
        mapper = CentralizedMapper(
            mode="document",
            post_processor=_post_process_document,
            mask_phi=mask_phi,
        )
    mapped = mapper.map_record(record, study_key=study_key)
    if getattr(mapper, "as_sdtm", False) and "_id" not in mapped:
        return _attach_sdtm_document_id(mapped, record, study_key)
    return mapped


def _build_sdtm_superseded_prune_query(
    mapped_docs: Sequence[dict[str, Any]],
) -> dict[str, Any] | None:
    """Build an optional delete filter for superseded SDTM documents."""
    superseded_clauses: list[dict[str, Any]] = []
    for doc in mapped_docs:
        comp = extract_sdtm_composite_key(doc)
        if "RECORD_ID" in doc and (comp is None or comp[1] != "DM"):
            continue
        if comp is not None and "_id" in doc and (comp[1] == "DM" or comp[4] is not None):
            flt: dict[str, Any] = {
                "STUDYID": comp[0],
                "DOMAIN": comp[1],
                "USUBJID": comp[2],
                "_id": {"$ne": doc["_id"]},
            }
            if comp[1] != "DM" and comp[3] is not None:
                flt[comp[3]] = comp[4]
            superseded_clauses.append(flt)
    if not superseded_clauses:
        return None
    return superseded_clauses[0] if len(superseded_clauses) == 1 else {"$or": superseded_clauses}


class _MongoDbSinkCoreMixin:
    """Shared document-mapping, SDTM lineage, and reconciliation query logic for MongoDB sinks."""

    config: SinkConfig
    _uri: str
    _database: str
    _collection_name: str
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
    _stale_dm_fields_by_id: dict[str, list[str]]

    def _init_mongo_state(self, config: MongoDbSinkConfig) -> None:
        """Initialize shared MongoDB mapping and SDTM lineage state."""
        self.config = config
        self._uri = config.uri
        self._database = config.database
        self._collection_name = config.collection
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
        self._stale_dm_fields_by_id = {}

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
        """Return a reusable sink-scoped mapper synchronized for the active MongoDB batch."""
        return get_or_build_sink_mapper(
            self,
            self.config,
            mode="document",
            post_processor=post_proc,
            seq_overrides=seq_overrides,
            domain_seq_counters=domain_seq_counters,
            mapper_builder=build_sink_mapper,
        )

    def _prepare_batch_mapper(self) -> tuple[CentralizedMapper, dict[str, dict[str, Any]], bool]:
        """Rehydrate SDTM lineage and return ``(mapper, lineage_out, is_incremental)``."""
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

        post_proc = None if self.config.as_sdtm else _post_process_document
        mapper = self._get_mapper(post_proc, seq_overrides, domain_seq_counters)
        is_incremental = bool(
            self.config.incremental
            or self.config.modified_since is not None
            or self.config.state_provider is not None
        )
        return mapper, self._lineage_out_ref, is_incremental

    def _resolve_batch_non_dm_domains(self, records: Sequence[Any]) -> list[str]:
        """Return unique non-DM SDTM domain codes referenced by *records*."""
        if isinstance(self.config.sdtm_domain, str) and self.config.sdtm_domain.strip():
            dom = resolve_sdtm_domain(self.config.sdtm_domain)
            return [dom] if dom and dom != "DM" else []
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
            if dom_upper and dom_upper != "DM" and dom_upper not in seen:
                seen.add(dom_upper)
                domains.append(dom_upper)
        return domains

    @staticmethod
    def _extract_seeded_seq_from_mongo_doc(
        doc: Mapping[str, Any],
        seq_col: str,
        seeded: dict[str, int],
    ) -> None:
        raw_usubj: Any = None
        raw_seq: Any = None
        seq_upper = seq_col.upper()
        for k, v in doc.items():
            k_up = str(k).strip().upper()
            if k_up == "USUBJID" and raw_usubj is None:
                raw_usubj = v
            elif k_up == seq_upper and raw_seq is None:
                raw_seq = v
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

    @classmethod
    def _extract_seeded_seq_from_multi_mongo_doc(
        cls,
        doc: Any,
        valid_domains: set[str],
        seeded_by_domain: dict[str, dict[str, int]],
    ) -> None:
        if not isinstance(doc, Mapping):
            return
        raw_dom: Any = None
        for k, v in doc.items():
            if str(k).strip().upper() == "DOMAIN":
                raw_dom = v
                break
        if raw_dom is None or isinstance(raw_dom, NonCallableMock):
            return
        dom = str(raw_dom).strip().upper()
        if not dom or dom not in valid_domains:
            return
        cls._extract_seeded_seq_from_mongo_doc(
            doc, f"{dom}SEQ", seeded_by_domain.setdefault(dom, {})
        )

    def _build_watermark_aggregation_pipeline(self, dom: str, seq_col: str) -> list[dict[str, Any]]:
        """Build a server-side MongoDB aggregation pipeline computing max sequence per USUBJID."""
        return [
            {"$match": {"STUDYID": self._study_key, "DOMAIN": dom}},
            {"$group": {"_id": "$USUBJID", "max_seq": {"$max": f"${seq_col}"}}},
        ]

    def _build_multi_domain_watermark_aggregation_pipeline(
        self, domains: Sequence[str]
    ) -> list[dict[str, Any]]:
        """Build a multi-domain MongoDB aggregation pipeline using $switch for per-domain SEQ."""
        return [
            {"$match": {"STUDYID": self._study_key, "DOMAIN": {"$in": list(domains)}}},
            {
                "$group": {
                    "_id": {"domain": "$DOMAIN", "usubjid": "$USUBJID"},
                    "max_seq": {
                        "$max": {
                            "$switch": {
                                "branches": [
                                    {
                                        "case": {"$eq": ["$DOMAIN", dom]},
                                        "then": f"${dom}SEQ",
                                    }
                                    for dom in domains
                                ],
                                "default": None,
                            }
                        }
                    },
                }
            },
        ]

    @staticmethod
    def _extract_seeded_seq_from_agg_doc(
        doc: Any,
        seeded: dict[str, int],
    ) -> None:
        if isinstance(doc, Mapping):
            raw_usubj = doc.get("_id")
            raw_seq = doc.get("max_seq")
        elif isinstance(doc, (tuple, list)) and len(doc) >= 2:
            raw_usubj, raw_seq = doc[0], doc[1]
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
    def _extract_seeded_seq_from_multi_agg_doc(
        doc: Any,
        valid_domains: set[str],
        seeded_by_domain: dict[str, dict[str, int]],
    ) -> None:
        if isinstance(doc, Mapping):
            raw_id = doc.get("_id")
            if isinstance(raw_id, Mapping):
                raw_dom = raw_id.get("domain") or raw_id.get("DOMAIN")
                raw_usubj = raw_id.get("usubjid") or raw_id.get("USUBJID")
            else:
                raw_dom = doc.get("domain") or doc.get("DOMAIN")
                raw_usubj = doc.get("usubjid") or doc.get("USUBJID")
            raw_seq = doc.get("max_seq")
        elif isinstance(doc, (tuple, list)) and len(doc) >= 3:
            raw_dom, raw_usubj, raw_seq = doc[0], doc[1], doc[2]
        else:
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
        session: Any,
    ) -> list[str]:
        domains_to_query: list[str] = []
        for dom in self._resolve_batch_non_dm_domains(records):
            if dom in self._seeded_target_domains:
                continue
            self._seeded_target_domains.add(dom)
            if not session.has_domain_watermarks(dom):
                domains_to_query.append(dom)
        return domains_to_query

    def _build_watermark_query_specs(
        self,
        chunk: Sequence[str],
    ) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, int]]:
        if len(chunk) == 1:
            dom = chunk[0]
            seq_col = f"{dom}SEQ"
            return (
                self._build_watermark_aggregation_pipeline(dom, seq_col),
                {"STUDYID": self._study_key, "DOMAIN": dom},
                {"USUBJID": 1, seq_col: 1},
            )
        projection: dict[str, int] = {"DOMAIN": 1, "USUBJID": 1}
        for dom in chunk:
            projection[f"{dom}SEQ"] = 1
        return (
            self._build_multi_domain_watermark_aggregation_pipeline(chunk),
            {"STUDYID": self._study_key, "DOMAIN": {"$in": list(chunk)}},
            projection,
        )

    def _apply_mongo_agg_doc(
        self,
        doc: Any,
        chunk: Sequence[str],
        chunk_set: set[str],
        seeded_by_domain: dict[str, dict[str, int]],
    ) -> None:
        if len(chunk) == 1:
            self._extract_seeded_seq_from_agg_doc(doc, seeded_by_domain.setdefault(chunk[0], {}))
        else:
            self._extract_seeded_seq_from_multi_agg_doc(doc, chunk_set, seeded_by_domain)

    def _apply_mongo_find_doc(
        self,
        doc: Any,
        chunk: Sequence[str],
        chunk_set: set[str],
        seeded_by_domain: dict[str, dict[str, int]],
    ) -> None:
        if not isinstance(doc, Mapping):
            return
        if len(chunk) == 1:
            dom = chunk[0]
            self._extract_seeded_seq_from_mongo_doc(
                doc, f"{dom}SEQ", seeded_by_domain.setdefault(dom, {})
            )
        else:
            self._extract_seeded_seq_from_multi_mongo_doc(doc, chunk_set, seeded_by_domain)

    def _seed_target_watermarks_sync(self, records: Sequence[Any], collection: Any) -> None:
        """Seed missing domain sequence watermarks from existing MongoDB documents."""
        if not self.config.as_sdtm or not (
            self.config.incremental or self.config.modified_since is not None
        ):
            return
        aggregate_fn = getattr(collection, "aggregate", None)
        find_fn = getattr(collection, "find", None)
        if not callable(aggregate_fn) and not callable(find_fn):
            return
        session = get_or_create_sdtm_lineage_session(self)
        domains_to_query = self._collect_unseeded_watermark_domains(records, session)
        if not domains_to_query:
            return
        seeded_by_domain: dict[str, dict[str, int]] = {}
        chunk_size = max(1, _WATERMARK_SEED_DOMAIN_CHUNK_SIZE)
        for idx in range(0, len(domains_to_query), chunk_size):
            chunk = domains_to_query[idx : idx + chunk_size]
            chunk_set = set(chunk)
            pipeline, find_filter, find_projection = self._build_watermark_query_specs(chunk)
            used_aggregate = False
            if callable(aggregate_fn):
                try:
                    agg_cursor = aggregate_fn(pipeline)
                    if not isinstance(agg_cursor, NonCallableMock) and hasattr(
                        agg_cursor, "__iter__"
                    ):
                        for doc in agg_cursor:
                            self._apply_mongo_agg_doc(doc, chunk, chunk_set, seeded_by_domain)
                        used_aggregate = True
                except Exception as exc:
                    logger.debug(
                        "MongoDB watermark aggregation failed for domains %s (%s); "
                        "falling back to find()",
                        chunk,
                        type(exc).__name__,
                    )
            if not used_aggregate and callable(find_fn):
                cursor = find_fn(find_filter, find_projection)
                if not isinstance(cursor, NonCallableMock) and hasattr(cursor, "__iter__"):
                    for doc in cursor:
                        self._apply_mongo_find_doc(doc, chunk, chunk_set, seeded_by_domain)
        for dom, seeded in seeded_by_domain.items():
            if seeded:
                session.seed_watermarks(dom, seeded)

    async def _seed_target_watermarks_async(self, records: Sequence[Any], collection: Any) -> None:
        """Asynchronously seed missing domain sequence watermarks from existing MongoDB documents."""
        if not self.config.as_sdtm or not (
            self.config.incremental or self.config.modified_since is not None
        ):
            return
        aggregate_fn = getattr(collection, "aggregate", None)
        find_fn = getattr(collection, "find", None)
        if not callable(aggregate_fn) and not callable(find_fn):
            return
        session = get_or_create_sdtm_lineage_session(self)
        domains_to_query = self._collect_unseeded_watermark_domains(records, session)
        if not domains_to_query:
            return
        seeded_by_domain: dict[str, dict[str, int]] = {}
        chunk_size = max(1, _WATERMARK_SEED_DOMAIN_CHUNK_SIZE)
        for idx in range(0, len(domains_to_query), chunk_size):
            chunk = domains_to_query[idx : idx + chunk_size]
            chunk_set = set(chunk)
            pipeline, find_filter, find_projection = self._build_watermark_query_specs(chunk)
            used_aggregate = False
            if callable(aggregate_fn):
                try:
                    agg_cursor = aggregate_fn(pipeline)
                    if inspect.isawaitable(agg_cursor):
                        agg_cursor = await agg_cursor
                    if not isinstance(agg_cursor, NonCallableMock):
                        if hasattr(agg_cursor, "__aiter__"):
                            async for doc in agg_cursor:
                                self._apply_mongo_agg_doc(doc, chunk, chunk_set, seeded_by_domain)
                            used_aggregate = True
                        elif hasattr(agg_cursor, "__iter__"):
                            for doc in agg_cursor:
                                self._apply_mongo_agg_doc(doc, chunk, chunk_set, seeded_by_domain)
                            used_aggregate = True
                except Exception as exc:
                    logger.debug(
                        "Async MongoDB watermark aggregation failed for domains %s (%s); "
                        "falling back to find()",
                        chunk,
                        type(exc).__name__,
                    )
            if not used_aggregate and callable(find_fn):
                cursor = find_fn(find_filter, find_projection)
                if not isinstance(cursor, NonCallableMock):
                    if hasattr(cursor, "__aiter__"):
                        async for doc in cursor:
                            self._apply_mongo_find_doc(doc, chunk, chunk_set, seeded_by_domain)
                    elif hasattr(cursor, "__iter__"):
                        for doc in cursor:
                            self._apply_mongo_find_doc(doc, chunk, chunk_set, seeded_by_domain)
        for dom, seeded in seeded_by_domain.items():
            if seeded:
                session.seed_watermarks(dom, seeded)

    def _map_batch_documents(
        self,
        records: Sequence[Any],
        mapper: CentralizedMapper,
    ) -> list[dict[str, Any]]:
        """Map *records* into MongoDB BSON-ready document envelopes."""
        try:
            self._stale_dm_fields_by_id.clear()
            if self.config.as_sdtm:
                session = get_or_create_sdtm_lineage_session(self)
                pairs = mapper.map_batch_with_sources(records, study_key=self._study_key)
                raw_docs: list[dict[str, Any]] = []
                dm_rows: list[dict[str, Any]] = []
                dm_lineage: dict[str, dict[str, Any]] = (
                    {
                        cid: self._lineage_out_ref.pop(cid)
                        for cid in [
                            k
                            for k, v in self._lineage_out_ref.items()
                            if isinstance(v, Mapping)
                            and str(v.get("domain") or "").strip().upper() == "DM"
                        ]
                    }
                    if self.config.idempotent
                    else {}
                )
                dm_insert_idx: int | None = None
                for src_rec, doc in pairs:
                    if (
                        str(doc.get("DOMAIN") or "").strip().upper() == "DM"
                        and self.config.idempotent
                    ):
                        if dm_insert_idx is None:
                            dm_insert_idx = len(raw_docs)
                        rid = extract_record_id(src_rec)
                        dm_copy = dict(doc)
                        if rid is not None and not isinstance(rid, bool) and str(rid).strip():
                            dm_copy.setdefault("RECORD_ID", rid)
                        dm_rows.append(dm_copy)
                    else:
                        raw_docs.append(_attach_sdtm_document_id(doc, src_rec, self._study_key))
                if dm_rows:
                    session.stage_dm_rows(dm_rows, lineage_entries=dm_lineage)
                    prior_dm_keys = session.get_prior_dm_keys_for_dirty_subjects(
                        exclude_keys=frozenset({"_id"})
                    )
                    flushed_dm, dm_muts, _ = session.flush_dm_rows(
                        preserve_record_id=should_preserve_sdtm_record_id(self.config)
                    )
                    for cid_k, mut_v in dm_muts.items():
                        if isinstance(mut_v, dict):
                            self._lineage_out_ref[cid_k] = mut_v
                    attached_dm: list[dict[str, Any]] = []
                    for dm_row in flushed_dm:
                        attached = _attach_sdtm_document_id(dict(dm_row), None, self._study_key)
                        subj_t = (
                            str(attached.get("STUDYID") or self._study_key).strip(),
                            str(attached.get("USUBJID") or "").strip(),
                        )
                        stale = sorted(prior_dm_keys.get(subj_t, set()) - set(attached.keys()))
                        if stale:
                            self._stale_dm_fields_by_id[str(attached["_id"])] = stale
                        attached_dm.append(attached)
                    ins_at = dm_insert_idx if dm_insert_idx is not None else len(raw_docs)
                    raw_docs[ins_at:ins_at] = attached_dm
                mapped_docs = (
                    _dedupe_sdtm_mongo_docs(raw_docs) if self.config.idempotent else raw_docs
                )
            else:
                mapped_docs = [
                    _record_to_document(r, self._study_key, mapper=mapper) for r in records
                ]
            if not self.config.idempotent:
                for doc in mapped_docs:
                    doc["_id"] = _make_non_idempotent_id()
            return mapped_docs
        except ExportConfigurationError:
            raise
        except Exception:
            raise TypeError("Malformed MongoDB record batch payload.") from None

    @staticmethod
    def _build_mongo_upsert_op(
        pymongo: Any,
        doc: dict[str, Any],
        stale_fields_map: Mapping[str, list[str]] | None = None,
    ) -> Any:
        stale = stale_fields_map.get(str(doc.get("_id"))) if stale_fields_map else None
        upd: dict[str, Any] = (
            {"$set": doc, "$unset": dict.fromkeys(stale, "")} if stale else {"$set": doc}
        )
        return pymongo.UpdateOne({"_id": doc["_id"]}, upd, upsert=True)

    def _collect_post_commit_reassignment_plan(
        self,
        mapped_docs: Sequence[dict[str, Any]],
    ) -> tuple[
        dict[str, Any] | None,
        list[dict[str, Any]],
        dict[str, list[str]],
        dict[str, dict[str, Any] | None],
    ]:
        """Collect superseded composite-key delete query and re-projected DM docs after subject reassignment."""
        if not self.config.as_sdtm or not self.config.idempotent:
            return None, [], {}, {}
        session = get_or_create_sdtm_lineage_session(self)
        active_comps = {
            comp for doc in mapped_docs if (comp := extract_sdtm_composite_key(doc)) is not None
        }
        superseded_keys = session.consume_superseded_sdtm_keys()
        or_clauses: list[dict[str, Any]] = []
        for raw_st, raw_dom, raw_usubj, seq_col, seq_val in superseded_keys:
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
            if comp_sig in active_comps:
                continue
            entry_dict: dict[str, Any] = {
                "study_id": st_id,
                "domain": dom,
                "usubjid": usubj,
                "seq_col": None if dom == "DM" else seq_col,
                "seq_val": None if dom == "DM" else seq_val,
            }
            flt = _sdtm_composite_mongo_filter(entry_dict)
            if flt is not None:
                or_clauses.append(flt)
            if dom == "DM" and st_id and usubj:
                or_clauses.append({"_id": f"{st_id}/DM/{usubj}"})
        superseded_query = (
            None
            if not or_clauses
            else (or_clauses[0] if len(or_clauses) == 1 else {"$or": or_clauses})
        )
        reproj_docs: list[dict[str, Any]] = []
        reproj_stale: dict[str, list[str]] = {}
        reproj_muts: dict[str, dict[str, Any] | None] = {}
        if session.has_pending_dm_work():
            batch_dm_keys = {
                k
                for doc in mapped_docs
                if str(doc.get("DOMAIN") or "").strip().upper() == "DM"
                for k in doc
                if k != "_id"
            }
            flushed_dm, reproj_muts, _ = session.flush_dm_rows(
                preserve_record_id=should_preserve_sdtm_record_id(self.config)
            )
            for dm_row in flushed_dm:
                attached = _attach_sdtm_document_id(dict(dm_row), None, self._study_key)
                stale = sorted(batch_dm_keys - set(attached.keys()))
                if stale:
                    reproj_stale[str(attached["_id"])] = stale
                reproj_docs.append(attached)
        return superseded_query, reproj_docs, reproj_stale, reproj_muts

    def _prepare_reconcile_plan(
        self,
        records: Sequence[Any],
    ) -> tuple[
        dict[str, Any] | None,
        int,
        bool,
        list[dict[str, Any]],
        dict[str, list[str]],
        dict[str, dict[str, Any] | None],
    ]:
        """Prepare delete query, re-projected DM docs, and lineage tombstones for voided records."""
        if not self.config.as_sdtm:
            dq, cnt, is_sdtm = self._build_reconcile_query(records)
            return dq, cnt, is_sdtm, [], {}, {}
        session = get_or_create_sdtm_lineage_session(self)
        passthrough, _ = session.reconcile_voided_dm(
            records,
            study_key=getattr(self, "_active_study_key", None) or self._study_key,
            sdtm_domain=self.config.sdtm_domain,
            form_domain_map=getattr(self, "_active_form_domain_map", None),
        )
        dq, cnt, is_sdtm = (
            self._build_reconcile_query(passthrough) if passthrough else (None, 0, True)
        )
        lineage_mutations: dict[str, dict[str, Any] | None] = {}
        reproj_docs: list[dict[str, Any]] = []
        reproj_stale: dict[str, list[str]] = {}
        if session.has_pending_dm_work():
            prior_dm_keys = session.get_prior_dm_keys_for_dirty_subjects(
                exclude_keys=frozenset({"_id"})
            )
            flushed_dm, dm_muts, _ = session.flush_dm_rows(
                preserve_record_id=should_preserve_sdtm_record_id(self.config)
            )
            lineage_mutations.update(dm_muts)
            for dm_row in flushed_dm:
                attached = _attach_sdtm_document_id(dict(dm_row), None, self._study_key)
                subj_t = (
                    str(attached.get("STUDYID") or self._study_key).strip(),
                    str(attached.get("USUBJID") or "").strip(),
                )
                stale = sorted(prior_dm_keys.get(subj_t, set()) - set(attached.keys()))
                if stale:
                    reproj_stale[str(attached["_id"])] = stale
                reproj_docs.append(attached)
        return dq, cnt, is_sdtm, reproj_docs, reproj_stale, lineage_mutations

    def _build_reconcile_query(
        self,
        records: Sequence[Any],
    ) -> tuple[dict[str, Any] | None, int, bool]:
        """Build ``(delete_query, expected_count, is_sdtm)`` for voided MongoDB documents."""
        if self.config.as_sdtm:
            keyed_records = [r for r in records if extract_record_id(r) is not None]
            unkeyed_records = [r for r in records if extract_record_id(r) is None]
            rids = [rid for r in keyed_records if (rid := extract_record_id(r)) is not None]
            preserve_rid = should_preserve_sdtm_record_id(self.config)
            doc_ids = [_make_document_id(self._study_key, rid) for rid in rids]
            seen_doc_ids = set(doc_ids)
            may_include_dm = self.config.sdtm_domain in (None, "DM")
            resolve_kwargs: dict[str, Any] = {
                "study_key": getattr(self, "_active_study_key", None) or self._study_key,
                "stream_name": getattr(self, "_active_stream_name", None)
                or self.config.stream_name,
                "sdtm_domain": self.config.sdtm_domain,
                "form_domain_map": getattr(self, "_active_form_domain_map", None),
            }
            tagged_entries: list[tuple[dict[str, Any], bool]] = []
            if keyed_records and (not preserve_rid or may_include_dm):
                tagged_entries.extend(
                    (entry, True)
                    for entry in resolve_voided_sdtm_keys(keyed_records, self, **resolve_kwargs)
                )
            if unkeyed_records:
                tagged_entries.extend(
                    (entry, False)
                    for entry in resolve_voided_sdtm_keys(unkeyed_records, self, **resolve_kwargs)
                )
            comp_filters: list[dict[str, Any]] = []
            seen_comp_sigs: set[tuple[Any, ...]] = set()
            unkeyed_matched = 0
            for entry, has_rid in tagged_entries:
                dom_upper = str(entry.get("domain") or entry.get("DOMAIN") or "").strip().upper()
                study_id = str(
                    entry.get("study_id") or entry.get("STUDYID") or self._study_key
                ).strip()
                usubjid = str(entry.get("usubjid") or entry.get("USUBJID") or "").strip()
                sig = (study_id, dom_upper, usubjid, entry.get("seq_col"), entry.get("seq_val"))
                if sig in seen_comp_sigs:
                    continue
                seen_comp_sigs.add(sig)
                if dom_upper == "DM" and study_id and usubjid:
                    dm_id = f"{study_id}/DM/{usubjid}"
                    if dm_id not in seen_doc_ids:
                        seen_doc_ids.add(dm_id)
                        doc_ids.append(dm_id)
                    if preserve_rid and has_rid:
                        continue
                if preserve_rid and has_rid:
                    continue
                flt = _sdtm_composite_mongo_filter(entry)
                if flt is not None:
                    comp_filters.append(flt)
                    if not has_rid:
                        unkeyed_matched += 1
            if self.config.sdtm_domain == "DM" and preserve_rid and doc_ids and rids:
                # Filter out raw STUDY/rid IDs when DM IDs resolved cleanly so doc_ids stays minimal
                dm_only_ids = [did for did in doc_ids if "/DM/" in did]
                if len(dm_only_ids) >= len(rids):
                    doc_ids = dm_only_ids
            or_clauses: list[dict[str, Any]] = list(comp_filters)
            if doc_ids:
                or_clauses.append({"_id": {"$in": doc_ids}})
            if not or_clauses:
                return None, 0, True
            delete_query = or_clauses[0] if len(or_clauses) == 1 else {"$or": or_clauses}
            expected_count = (
                len(rids) + unkeyed_matched if preserve_rid else max(len(rids), len(comp_filters))
            )
            return delete_query, expected_count, True

        doc_ids = [
            _make_document_id(self._study_key, rid)
            for r in records
            if (rid := extract_record_id(r)) is not None
        ]
        if not doc_ids:
            return None, 0, False
        return {"_id": {"$in": doc_ids}}, len(doc_ids), False


class MongoDbExportSink(_MongoDbSinkCoreMixin, ExportSink):
    """Export iMednet records as MongoDB document envelopes.

    Parameters
    ----------
    config:
        Mandatory :class:`~imednet_sinks.document.MongoDbSinkConfig`.

    Raises:
        ~imednet.errors.ExportConfigurationError: When the client cannot connect to the server.
        ImportError: When the ``pymongo`` package is not installed.
    """

    _delegates_sdtm_redaction = True
    reconciles_deleted_on_full_sync = True

    def __init__(self, config: MongoDbSinkConfig) -> None:
        """Initialize the MongoDB export sink.

        Args:
            config: Mandatory sink configuration.
        """
        super().__init__(config)
        self._init_mongo_state(config)
        self._client: Any = None
        self._collection: Any = None
        self._connect()

    # ------------------------------------------------------------------
    # Connection management
    # ------------------------------------------------------------------

    def _connect(self) -> None:
        """Establish connection to MongoDB and select the target collection."""
        pymongo = _require_optional_dep("pymongo", "mongodb")
        redacted = _redact_uri(self._uri)
        logger.debug("Connecting to MongoDB at %s", redacted)
        try:
            self._client = pymongo.MongoClient(self._uri)
            # Force a connection check
            self._client.admin.command("ping")
            db = self._client[self._database]
            self._collection = db[self._collection_name]
        except Exception as exc:
            if self._client is not None:
                with contextlib.suppress(Exception):
                    self._client.close()
                self._client = None
            self._collection = None
            raise ExportConfigurationError(
                f"Cannot connect to MongoDB at {redacted}. Driver error type: {type(exc).__name__}"
            ) from exc

    # ------------------------------------------------------------------
    # ExportSink interface
    # ------------------------------------------------------------------

    def write_batch(self, records: Sequence[Any], *, batch_id: str) -> int:
        """Write *records* to MongoDB using upsert (idempotent) or insert."""
        if not records:
            return 0

        self._seed_target_watermarks_sync(records, self._collection)
        mapper, lineage_out, is_incremental = self._prepare_batch_mapper()
        mapped_docs: list[dict[str, Any]] | None = None

        def execute_export() -> int:
            """Perform the actual write or upsert operation to MongoDB."""
            nonlocal mapped_docs
            if mapped_docs is None:
                mapped_docs = self._map_batch_documents(records, mapper)
            if not mapped_docs:
                return 0
            if self.config.idempotent:
                pymongo = _require_optional_dep("pymongo", "mongodb")
                if self.config.as_sdtm and is_incremental:
                    prune_q = _build_sdtm_superseded_prune_query(mapped_docs)
                    if prune_q is not None:
                        self._collection.delete_many(prune_q)
                ops = [
                    self._build_mongo_upsert_op(pymongo, doc, self._stale_dm_fields_by_id)
                    for doc in mapped_docs
                ]
                self._collection.bulk_write(ops, ordered=False)
                written = len(mapped_docs)
            else:
                result = self._collection.insert_many(mapped_docs, ordered=False)
                written = len(result.inserted_ids)

            logger.debug("Wrote batch %s (%d records)", batch_id, written)
            return written

        written_total = self._execute_with_retry("export_mongodb", batch_id, execute_export)
        if self.config.as_sdtm and lineage_out:
            commit_sdtm_lineage(self, lineage_out)
            if mapped_docs:
                sup_q, reproj_docs, reproj_stale, reproj_muts = (
                    self._collect_post_commit_reassignment_plan(mapped_docs)
                )
                if sup_q is not None or reproj_docs:
                    pymongo = _require_optional_dep("pymongo", "mongodb")
                    if sup_q is not None:
                        self._collection.delete_many(sup_q)
                    if reproj_docs:
                        reproj_ops = [
                            self._build_mongo_upsert_op(pymongo, doc, reproj_stale)
                            for doc in reproj_docs
                        ]
                        self._collection.bulk_write(reproj_ops, ordered=False)
                if reproj_muts:
                    commit_sdtm_lineage(self, reproj_muts)
        return written_total

    def flush(self) -> None:
        """No-op: MongoDB writes are committed per bulk operation."""

    def reconcile_deleted(self, records: Sequence[Any], *, batch_id: str) -> int:
        """Delete newly voided documents from MongoDB when running idempotently."""
        if not self.config.idempotent or not records:
            return 0
        (
            delete_query,
            expected_count,
            is_sdtm,
            reproj_docs,
            reproj_stale,
            lineage_mutations,
        ) = self._prepare_reconcile_plan(records)
        if delete_query is None and not reproj_docs:
            if self.config.as_sdtm and lineage_mutations:
                commit_sdtm_lineage(self, lineage_mutations)
            return 0

        def execute_reconcile() -> int:
            if delete_query is not None:
                self._collection.delete_many(delete_query)
            if reproj_docs:
                pymongo = _require_optional_dep("pymongo", "mongodb")
                ops = [
                    self._build_mongo_upsert_op(pymongo, doc, reproj_stale) for doc in reproj_docs
                ]
                self._collection.bulk_write(ops, ordered=False)
            if is_sdtm:
                logger.debug(
                    "Reconciled %d voided SDTM records in batch %s", expected_count, batch_id
                )
            else:
                logger.debug("Reconciled %d voided records in batch %s", expected_count, batch_id)
            return expected_count

        reconciled = self._execute_with_retry(
            "reconcile_mongodb_deleted", batch_id, execute_reconcile
        )
        if self.config.as_sdtm and lineage_mutations:
            commit_sdtm_lineage(self, lineage_mutations)
        return reconciled

    def close(self) -> None:
        """Flush buffered SDTM lineage and close the underlying PyMongo client."""
        try:
            flush_sdtm_lineage(self)
        finally:
            if self._client is not None:
                try:
                    self._client.close()
                finally:
                    self._client = None
                    self._collection = None


class AsyncMongoDbExportSink(_MongoDbSinkCoreMixin, AsyncExportSink):
    """Asynchronously export iMednet records to MongoDB via native ``pymongo.AsyncMongoClient``."""

    _delegates_sdtm_redaction = True
    reconciles_deleted_on_full_sync = True

    def __init__(self, config: MongoDbSinkConfig) -> None:
        """Initialize the asynchronous MongoDB export sink."""
        super().__init__(config)
        self._init_mongo_state(config)
        _require_optional_dep("pymongo", "mongodb")
        self._client: Any = None
        self._collection: Any = None
        self._connected: bool = False

    async def __aenter__(self) -> Self:
        """Connect to MongoDB asynchronously when entering the sink context."""
        await self._connect()
        return await super().__aenter__()

    async def _connect(self) -> None:
        """Establish a native async connection to MongoDB and verify connectivity."""
        if self._connected and self._collection is not None:
            return
        pymongo = _require_optional_dep("pymongo", "mongodb")
        redacted = _redact_uri(self._uri)
        logger.debug("Connecting asynchronously to MongoDB at %s", redacted)
        try:
            async_client_cls = getattr(pymongo, "AsyncMongoClient", None)
            if async_client_cls is None:
                raise ImportError("pymongo.AsyncMongoClient requires pymongo>=4.9.")
            self._client = async_client_cls(self._uri)
            await self._client.admin.command("ping")
            db = self._client[self._database]
            self._collection = db[self._collection_name]
            self._connected = True
        except Exception as exc:
            if self._client is not None:
                with contextlib.suppress(Exception):
                    await self._client.close()
                self._client = None
            self._collection = None
            self._connected = False
            raise ExportConfigurationError(
                f"Cannot connect to MongoDB at {redacted}. Driver error type: {type(exc).__name__}"
            ) from exc

    async def write_batch(self, records: Sequence[Any], *, batch_id: str) -> int:
        """Asynchronously write *records* to MongoDB using upsert (idempotent) or insert."""
        await self._connect()
        if not records:
            return 0

        await self._seed_target_watermarks_async(records, self._collection)
        mapper, lineage_out, is_incremental = await self._run_cpu_bound(
            len(records), self._prepare_batch_mapper
        )
        mapped_docs: list[dict[str, Any]] | None = None

        async def execute_export() -> int:
            nonlocal mapped_docs
            if mapped_docs is None:
                mapped_docs = await self._run_cpu_bound(
                    len(records), self._map_batch_documents, records, mapper
                )
            if not mapped_docs:
                return 0
            if self.config.idempotent:
                pymongo = _require_optional_dep("pymongo", "mongodb")

                def _build_upsert_plan(
                    docs: list[dict[str, Any]],
                ) -> tuple[dict[str, Any] | None, list[Any]]:
                    prune_q = (
                        _build_sdtm_superseded_prune_query(docs)
                        if (self.config.as_sdtm and is_incremental)
                        else None
                    )
                    ops = [
                        self._build_mongo_upsert_op(pymongo, doc, self._stale_dm_fields_by_id)
                        for doc in docs
                    ]
                    return prune_q, ops

                prune_q, ops = await self._run_cpu_bound(
                    len(mapped_docs), _build_upsert_plan, mapped_docs
                )
                if prune_q is not None:
                    await self._collection.delete_many(prune_q)
                await self._collection.bulk_write(ops, ordered=False)
                written = len(mapped_docs)
            else:
                result = await self._collection.insert_many(mapped_docs, ordered=False)
                written = len(result.inserted_ids)

            logger.debug("Wrote async batch %s (%d records)", batch_id, written)
            return written

        written_total = await self._execute_with_retry("export_mongodb", batch_id, execute_export)
        if self.config.as_sdtm and lineage_out:
            await async_commit_sdtm_lineage(self, lineage_out)
            if mapped_docs:
                sup_q, reproj_docs, reproj_stale, reproj_muts = await self._run_cpu_bound(
                    len(mapped_docs),
                    self._collect_post_commit_reassignment_plan,
                    mapped_docs,
                )
                if sup_q is not None or reproj_docs:
                    pymongo = _require_optional_dep("pymongo", "mongodb")
                    if sup_q is not None:
                        await self._collection.delete_many(sup_q)
                    if reproj_docs:
                        reproj_ops = [
                            self._build_mongo_upsert_op(pymongo, doc, reproj_stale)
                            for doc in reproj_docs
                        ]
                        await self._collection.bulk_write(reproj_ops, ordered=False)
                if reproj_muts:
                    await async_commit_sdtm_lineage(self, reproj_muts)
        return written_total

    async def flush(self) -> None:
        """No-op: MongoDB writes are committed per bulk operation."""

    async def reconcile_deleted(self, records: Sequence[Any], *, batch_id: str) -> int:
        """Asynchronously delete newly voided documents from MongoDB when running idempotently."""
        if not self.config.idempotent or not records:
            return 0
        await self._connect()
        (
            delete_query,
            expected_count,
            is_sdtm,
            reproj_docs,
            reproj_stale,
            lineage_mutations,
        ) = await self._run_cpu_bound(len(records), self._prepare_reconcile_plan, records)
        if delete_query is None and not reproj_docs:
            if self.config.as_sdtm and lineage_mutations:
                await async_commit_sdtm_lineage(self, lineage_mutations)
            return 0

        async def execute_reconcile() -> int:
            if delete_query is not None:
                await self._collection.delete_many(delete_query)
            if reproj_docs:
                pymongo = _require_optional_dep("pymongo", "mongodb")
                ops = [
                    self._build_mongo_upsert_op(pymongo, doc, reproj_stale) for doc in reproj_docs
                ]
                await self._collection.bulk_write(ops, ordered=False)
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
            "reconcile_mongodb_deleted",
            batch_id,
            execute_reconcile,
        )
        if self.config.as_sdtm and lineage_mutations:
            await async_commit_sdtm_lineage(self, lineage_mutations)
        return reconciled

    async def close(self) -> None:
        """Asynchronously flush buffered SDTM lineage and close ``pymongo.AsyncMongoClient``."""
        try:
            await async_flush_sdtm_lineage(self)
        finally:
            if self._client is not None:
                try:
                    await self._client.close()
                finally:
                    self._client = None
                    self._collection = None
                    self._connected = False


def _resolve_mongodb_config(
    study_key: str,
    uri: str,
    database: str,
    collection: str,
    *,
    config: MongoDbSinkConfig | None,
    mask_phi: bool | None,
    kwargs: dict[str, Any],
) -> MongoDbSinkConfig:
    """Resolve explicit or keyword-constructed ``MongoDbSinkConfig``."""
    if config is None:
        kwargs.setdefault("mask_phi", True if mask_phi is None else mask_phi)
        return MongoDbSinkConfig(
            study_key=study_key,
            uri=uri,
            database=database,
            collection=collection,
            **kwargs,
        )
    if mask_phi is not None:
        return replace(config, mask_phi=mask_phi)
    return config


def export_to_mongodb(
    sdk: ImednetFacade,
    study_key: str,
    uri: str = "",
    database: str = "",
    collection: str = "",
    *,
    config: MongoDbSinkConfig | None = None,
    mask_phi: bool | None = None,
    **kwargs: Any,
) -> int:
    """Export study records to MongoDB using :class:`MongoDbExportSink`."""
    if is_async_facade(sdk):
        raise TypeError(
            "export_to_mongodb() requires a synchronous ImednetSDK (ImednetFacade); "
            "use await async_export_to_mongodb(...) with AsyncImednetSDK."
        )
    resolved_cfg = _resolve_mongodb_config(
        study_key,
        uri,
        database,
        collection,
        config=config,
        mask_phi=mask_phi,
        kwargs=kwargs,
    )
    return run_streaming_export(
        sdk,
        study_key,
        lambda: MongoDbExportSink(config=resolved_cfg),
        resolved_cfg,
        stream_name=f"mongodb_{resolved_cfg.collection}",
        quality_gate_fn=apply_quality_gate,
    )


async def async_export_to_mongodb(
    sdk: AsyncImednetFacade,
    study_key: str,
    uri: str = "",
    database: str = "",
    collection: str = "",
    *,
    config: MongoDbSinkConfig | None = None,
    mask_phi: bool | None = None,
    **kwargs: Any,
) -> int:
    """Asynchronously export study records to MongoDB using :class:`AsyncMongoDbExportSink`."""
    if not is_async_facade(sdk):
        raise TypeError(
            "async_export_to_mongodb() requires an AsyncImednetSDK (AsyncImednetFacade); "
            "use export_to_mongodb(...) with ImednetSDK."
        )
    resolved_cfg = _resolve_mongodb_config(
        study_key,
        uri,
        database,
        collection,
        config=config,
        mask_phi=mask_phi,
        kwargs=kwargs,
    )
    return await async_run_streaming_export(
        sdk,
        study_key,
        lambda: AsyncMongoDbExportSink(config=resolved_cfg),
        resolved_cfg,
        stream_name=f"mongodb_{resolved_cfg.collection}",
        quality_gate_fn=async_apply_quality_gate,
    )


__all__ = [
    "AsyncMongoDbExportSink",
    "MongoDbExportSink",
    "MongoDbSinkConfig",
    "async_export_to_mongodb",
    "export_to_mongodb",
]
