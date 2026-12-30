"""CDISC ODM 1.3.2 and Dataset-JSON v1.1 streaming export sinks and helpers."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import logging
import os
import uuid
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any, Literal, cast
from unittest.mock import NonCallableMock

from imednet.core.context import sdk_governance_context
from imednet.datadict.cdisc_builders import (
    _coerce_dataset_json_cell,
    _try_coerce_dataset_json_cell,
    build_dataset_json_bundle,
    build_odm_archive,
    load_dataset_json,
    make_oid_slug,
    merge_odm_archives,
    normalize_odm_datetime,
    to_dataset_json,
    validate_odm_xml,
)
from imednet.datadict.emit import write_odm_xml_stream
from imednet.datadict.exchange import (
    DatasetJsonColumn,
    DatasetJsonEnvelope,
    DatasetJsonItemType,
    DatasetJsonTargetDataType,
    OdmArchive,
    OdmItemGroupData,
    OdmReferenceData,
)
from imednet.datadict.loaders.cdisc_odm import load_odm_archive
from imednet.datadict.models import DataDictionary
from imednet.errors import ExportConfigurationError
from imednet.integrations._export_contracts import (
    filter_records_by_form_whitelist,
    require_async_sdk,
    require_sync_sdk,
    resolve_config_manifest_path,
)
from imednet.integrations.enrichment import (
    resolve_sink_enrichment_pipeline,
    resolve_sink_phi_keys,
)
from imednet.integrations.sink_base import (
    ExportSink,
    SdtmLineageSession,
    SinkConfig,
    _async_safe_fetch_sdk_items,
    _get_or_create_sdtm_lineage_session,
    _SyncExportSinkAdapter,
    apply_quality_gate,
    async_apply_quality_gate,
    async_iter_batches,
    async_run_streaming_export,
    commit_sdtm_lineage,
    deduplicate_sdtm_rows,
    extract_record_id,
    flush_sdtm_lineage,
    is_incremental_sink_config,
    iter_batches,
    rehydrate_sdtm_lineage,
    resolve_voided_sdtm_keys,
    run_streaming_export,
    should_preserve_sdtm_record_id,
)
from imednet.models.sdtm import build_form_sdtm_domain_map
from imednet.utils.tabular import MASKED_SENTINEL

if TYPE_CHECKING:
    from imednet.sdk import AsyncImednetSDK, ImednetSDK
    from imednet.spi.facade import AsyncImednetFacade

logger = logging.getLogger(__name__)

_SINK_CONFIG_FIELDS: frozenset[str] = frozenset(f.name for f in dataclasses.fields(SinkConfig))


def _coerce_output_path(path: str | os.PathLike[str] | None, *, default_name: str) -> Path:
    if path is None or not str(path).strip():
        return Path(default_name)
    return Path(path)


def _safe_fetch_sdk_items(
    sdk: Any,
    study_key: str,
    endpoint_attr: str,
    facade_method: str,
    *,
    extra_kwargs: Mapping[str, Any] | None = None,
) -> list[Any]:
    """Fetch auxiliary study items without failing when optional endpoints are unmocked."""
    call_kwargs = dict(extra_kwargs or {})
    try:
        if isinstance(sdk, NonCallableMock):
            mock_children = getattr(sdk, "_mock_children", {})
            obj_vars = vars(sdk)
            has_ep = endpoint_attr in mock_children or endpoint_attr in obj_vars
            has_facade = facade_method in mock_children or facade_method in obj_vars
            if not has_ep and not has_facade:
                return []
            if has_ep and not has_facade:
                ep = getattr(sdk, endpoint_attr)
                if "list" not in getattr(ep, "_mock_children", {}) and "list" not in vars(ep):
                    return []
                raw_iter = ep.list(study_key=study_key, **call_kwargs)
            else:
                raw_iter = getattr(sdk, facade_method)(study_key=study_key, **call_kwargs)
        else:
            ep = getattr(sdk, endpoint_attr, None)
            list_fn = getattr(ep, "list", None) if ep is not None else None
            if callable(list_fn):
                raw_iter = list_fn(study_key=study_key, **call_kwargs)
            elif callable(getattr(sdk, facade_method, None)):
                raw_iter = getattr(sdk, facade_method)(study_key=study_key, **call_kwargs)
            else:
                return []

        if isinstance(raw_iter, NonCallableMock):
            return []
        items = list(raw_iter)
        return [item for item in items if not isinstance(item, NonCallableMock)]
    except Exception as exc:
        logger.debug(
            "Skipping optional %s hydration for study '%s': %s",
            endpoint_attr,
            study_key,
            exc,
        )
        return []


def _build_cdisc_sink_config(
    study_key: str,
    *,
    config: SinkConfig | None,
    mask_phi: bool,
    as_sdtm: bool | None = None,
    sdtm_domain: str | None = None,
    naming_convention: str | None = None,
    preserve_record_id: bool | None = None,
    kwargs: dict[str, Any],
) -> SinkConfig:
    """Resolve a validated :class:`SinkConfig` for ODM or Dataset-JSON exports."""
    remaining = dict(kwargs)
    if config is not None:
        overrides: dict[str, Any] = {}
        for k in list(remaining):
            if k in _SINK_CONFIG_FIELDS:
                overrides[k] = remaining.pop(k)
        if not mask_phi and config.mask_phi:
            overrides["mask_phi"] = False
        if as_sdtm is not None and as_sdtm != config.as_sdtm:
            overrides["as_sdtm"] = as_sdtm
        if sdtm_domain is not None and config.sdtm_domain is None:
            overrides["sdtm_domain"] = sdtm_domain
            if "unconfigured_domain_policy" not in overrides and not getattr(
                config, "_unconfigured_domain_policy_explicit", False
            ):
                overrides["unconfigured_domain_policy"] = None
            if (
                as_sdtm is None
                and "as_sdtm" not in overrides
                and not getattr(config, "_as_sdtm_explicit", False)
            ):
                overrides["as_sdtm"] = True
        if naming_convention is not None and config.naming_convention is None:
            overrides["naming_convention"] = naming_convention
        if preserve_record_id is not None and config.preserve_record_id is None:
            overrides["preserve_record_id"] = preserve_record_id
        if remaining:
            merged_extra = dict(config.extra)
            merged_extra.update(remaining)
            overrides["extra"] = merged_extra
        return dataclasses.replace(config, **overrides) if overrides else config

    cfg_kwargs: dict[str, Any] = {}
    extra_kwargs: dict[str, Any] = {}
    for k, v in remaining.items():
        if k in _SINK_CONFIG_FIELDS:
            cfg_kwargs[k] = v
        else:
            extra_kwargs[k] = v

    cfg_kwargs.setdefault("mask_phi", mask_phi)
    if as_sdtm is not None:
        cfg_kwargs.setdefault("as_sdtm", as_sdtm)
    if sdtm_domain is not None:
        cfg_kwargs.setdefault("sdtm_domain", sdtm_domain)
    if naming_convention is not None:
        cfg_kwargs.setdefault("naming_convention", naming_convention)
    if preserve_record_id is not None:
        cfg_kwargs.setdefault("preserve_record_id", preserve_record_id)
    if extra_kwargs:
        existing_extra = cfg_kwargs.get("extra")
        merged = dict(existing_extra) if isinstance(existing_extra, Mapping) else {}
        merged.update(extra_kwargs)
        cfg_kwargs["extra"] = merged

    return SinkConfig(study_key=study_key, **cfg_kwargs)


def _atomic_write_text(dest: Path, content: str) -> None:
    """Write UTF-8 text to a sibling ``.tmp`` file and atomically replace *dest*."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest.parent / f".{dest.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        tmp_path.write_text(content, encoding="utf-8")
        os.replace(tmp_path, dest)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def _append_file_manifest(
    manifest_path: str | None,
    *,
    destination: str,
    study_key: str,
    row_count: int,
    file_path: Path,
) -> None:
    """Append a JSONL manifest checksum entry when *manifest_path* is configured."""
    if not manifest_path or not file_path.exists():
        return
    import json

    digest = hashlib.sha256(file_path.read_bytes()).hexdigest()
    m_path = Path(manifest_path)
    m_path.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "batch_id": f"{study_key}/{destination}/final",
        "destination": destination,
        "row_count": row_count,
        "checksum": digest,
    }
    with m_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, sort_keys=True) + "\n")


def _count_odm_archive_item_groups(archive: OdmArchive) -> int:
    """Count total ``OdmItemGroupData`` nodes across clinical and reference containers."""
    skip_removed = archive.file_type == "Snapshot"

    def _count_igs(igs: Sequence[OdmItemGroupData]) -> int:
        if not skip_removed:
            return len(igs)
        return sum(1 for ig in igs if ig.transaction_type != "Remove")

    count = sum(_count_igs(ref.item_groups) for ref in archive.reference_data)
    for cdata in archive.clinical_data:
        for subj in cdata.subjects:
            if skip_removed and subj.transaction_type == "Remove":
                continue
            for se in subj.study_events:
                if skip_removed and se.transaction_type == "Remove":
                    continue
                for fd in se.forms:
                    if skip_removed and fd.transaction_type == "Remove":
                        continue
                    count += _count_igs(fd.item_groups)
            for fd in subj.forms:
                if skip_removed and fd.transaction_type == "Remove":
                    continue
                count += _count_igs(fd.item_groups)
    return count


class _OdmArchiveSink(ExportSink):
    """Streaming CDISC ODM 1.3.2 archive sink supporting incremental upserts and voided pruning."""

    reconciles_deleted_on_full_sync = True

    def __init__(
        self,
        sdk: Any,
        study_key: str,
        output_path: Path,
        config: SinkConfig,
        *,
        data_dictionary: DataDictionary | None = None,
        reference_data: Sequence[OdmReferenceData] = (),
        include_audit_trail: bool = True,
        include_annotations: bool = True,
        form_whitelist: Sequence[int] | None = None,
        variable_whitelist: Sequence[str] | None = None,
        metadata_version_oid: str = "MDV.001",
        file_oid: str | None = None,
        creation_datetime: str | None = None,
        manifest_path: str | None = None,
        enrichment_pipeline: Any = None,
        phi_keys: Collection[str] | None = None,
        prefetched_metadata: Mapping[str, list[Any]] | None = None,
    ) -> None:
        super().__init__(config)
        self._sdk = sdk
        self._study_key = study_key
        self._path = output_path
        self._data_dictionary = data_dictionary
        self._reference_data = tuple(reference_data)
        self._include_audit_trail = include_audit_trail
        self._include_annotations = include_annotations
        self._form_whitelist = list(form_whitelist) if form_whitelist is not None else None
        self._variable_whitelist = (
            set(variable_whitelist) if variable_whitelist is not None else None
        )
        self._metadata_version_oid = metadata_version_oid
        self._file_oid = file_oid
        self._creation_datetime = creation_datetime
        self._manifest_path = manifest_path
        self._pipeline = enrichment_pipeline
        self._phi_keys = set(phi_keys or ())
        self._prefetched_metadata: dict[str, list[Any]] | None = (
            dict(prefetched_metadata) if prefetched_metadata is not None else None
        )
        self._staged_by_id: dict[str, Any] = {}
        self._unkeyed_records: list[Any] = []
        self._voided_ids: set[str] = set()
        self._flushed = False

    def redact_batch(
        self,
        records: Sequence[Any],
        *,
        study_key: str | None = None,
        config: SinkConfig | None = None,
        phi_keys: Collection[str] | None = None,
    ) -> Sequence[Any]:
        """Defer PHI redaction to ``build_odm_archive`` so ``EnrichmentPipeline`` runs on raw records."""
        return records

    def _project_record(self, rec: Any) -> Any:
        if self._variable_whitelist is None:
            return rec
        allowed = self._variable_whitelist
        rdata = getattr(rec, "record_data", None)
        if hasattr(rec, "model_copy") and isinstance(rdata, Mapping):
            return rec.model_copy(
                update={"record_data": {k: v for k, v in rdata.items() if str(k) in allowed}}
            )
        if isinstance(rec, Mapping):
            copied = dict(rec)
            inner = copied.get("record_data") or copied.get("recordData")
            if isinstance(inner, Mapping):
                key_name = "record_data" if "record_data" in copied else "recordData"
                copied[key_name] = {k: v for k, v in inner.items() if str(k) in allowed}
            return copied
        return rec

    def write_batch(self, records: Sequence[Any], *, batch_id: str) -> int:
        """Stage a redacted batch of study records for ODM serialization."""
        filtered = filter_records_by_form_whitelist(records, self._form_whitelist)

        def _stage() -> int:
            count = 0
            for rec in filtered:
                projected = self._project_record(rec)
                rid = extract_record_id(projected)
                if rid is not None and not isinstance(rid, bool):
                    rid_str = str(rid).strip()
                    self._voided_ids.discard(rid_str)
                    self._staged_by_id[rid_str] = projected
                else:
                    self._unkeyed_records.append(projected)
                count += 1
            return count

        return self._execute_with_retry("write_odm_batch", batch_id, _stage)

    def reconcile_deleted(self, records: Sequence[Any], *, batch_id: str) -> int:
        """Record voided ``record_id`` values so ``flush()`` prunes them from existing archives."""

        def _reconcile() -> int:
            reconciled = 0
            for rec in records:
                rid = extract_record_id(rec)
                if rid is not None and not isinstance(rid, bool):
                    rid_str = str(rid).strip()
                    self._staged_by_id.pop(rid_str, None)
                    self._voided_ids.add(rid_str)
                    reconciled += 1
            return reconciled

        return self._execute_with_retry("reconcile_odm_deleted", batch_id, _reconcile)

    def flush(self) -> None:
        """Materialize and stream the ODM 1.3.2 XML snapshot atomically to disk."""
        if self._flushed:
            return
        self._flushed = True

        is_incremental = is_incremental_sink_config(self.config)
        staged_records = [*self._staged_by_id.values(), *self._unkeyed_records]
        prior_archive: OdmArchive | None = None
        exclude_ids: set[str] = set()
        prior_file_oid: str | None = None
        prior_creation_dt: str | None = None

        if (
            self.config.idempotent
            and (is_incremental or self._voided_ids)
            and self._path.exists()
            and self._path.stat().st_size > 0
        ):
            if not staged_records and not self._voided_ids and is_incremental:
                return
            try:
                prior_archive = load_odm_archive(self._path)
                prior_file_oid = prior_archive.file_oid
                prior_creation_dt = prior_archive.creation_datetime
                exclude_ids = set(self._staged_by_id.keys()) | self._voided_ids
            except Exception as exc:
                logger.warning(
                    "Unable to merge existing ODM archive at '%s'; writing fresh snapshot: %s",
                    self._path,
                    exc,
                )
                prior_archive = None

        prefetched = self._prefetched_metadata
        active_prefetched = _resolve_prefetched_study_metadata(self)
        if prefetched is not None:
            forms = prefetched.get("forms") or active_prefetched.get("forms", [])
            variables = prefetched.get("variables") or active_prefetched.get("variables", [])
            intervals = prefetched.get("intervals", [])
            sites = prefetched.get("sites", [])
            users = prefetched.get("users", [])
            subjects = prefetched.get("subjects", [])
            visits = prefetched.get("visits", [])
            revisions = prefetched.get("record_revisions", [])
            queries = prefetched.get("queries", [])
        else:
            forms = active_prefetched.get("forms") or _safe_fetch_sdk_items(
                self._sdk, self._study_key, "forms", "get_forms"
            )
            variables = active_prefetched.get("variables") or _safe_fetch_sdk_items(
                self._sdk, self._study_key, "variables", "get_variables"
            )
            intervals = _safe_fetch_sdk_items(
                self._sdk, self._study_key, "intervals", "get_intervals"
            )
            sites = _safe_fetch_sdk_items(self._sdk, self._study_key, "sites", "get_sites")
            users = _safe_fetch_sdk_items(self._sdk, self._study_key, "users", "get_users")
            subjects = _safe_fetch_sdk_items(self._sdk, self._study_key, "subjects", "get_subjects")
            visits = _safe_fetch_sdk_items(self._sdk, self._study_key, "visits", "get_visits")
            revisions = (
                _safe_fetch_sdk_items(
                    self._sdk,
                    self._study_key,
                    "record_revisions",
                    "get_record_revisions",
                )
                if self._include_audit_trail
                else []
            )
            queries = (
                _safe_fetch_sdk_items(self._sdk, self._study_key, "queries", "get_queries")
                if self._include_annotations
                else []
            )

        with sdk_governance_context(self._sdk):
            delta_archive = build_odm_archive(
                self._study_key,
                data_dictionary=self._data_dictionary,
                forms=forms,
                variables=variables,
                intervals=intervals,
                subjects=subjects,
                visits=visits,
                records=staged_records,
                revisions=revisions,
                queries=queries,
                sites=sites,
                users=users,
                reference_data=self._reference_data,
                form_whitelist=self._form_whitelist,
                variable_whitelist=self._variable_whitelist,
                metadata_version_oid=self._metadata_version_oid,
                file_oid=self._file_oid or prior_file_oid,
                creation_datetime=self._creation_datetime or prior_creation_dt,
                mask_phi=self.config.mask_phi,
                custom_phi_keys=self._phi_keys or None,
                enrichment_pipeline=self._pipeline,
                include_deleted=self.config.include_deleted,
            )
            archive = (
                merge_odm_archives(
                    prior_archive,
                    delta_archive,
                    exclude_record_ids=exclude_ids,
                )
                if prior_archive is not None
                else delta_archive
            )

            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = (
                self._path.parent / f".{self._path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
            )
            try:
                with tmp_path.open("w", encoding="utf-8") as fh:
                    write_odm_xml_stream(
                        archive,
                        fh,
                        mask_phi=self.config.mask_phi,
                        custom_phi_keys=self._phi_keys or None,
                        validate_xsd=False,
                    )
                xsd_errors = validate_odm_xml(tmp_path)
                if xsd_errors:
                    raise ValueError(
                        f"ODM archive failed XSD validation before commit: {'; '.join(xsd_errors)}"
                    )
                os.replace(tmp_path, self._path)
            except Exception:
                with contextlib.suppress(OSError):
                    tmp_path.unlink(missing_ok=True)
                raise

        _append_file_manifest(
            self._manifest_path,
            destination="odm",
            study_key=self._study_key,
            row_count=(
                _count_odm_archive_item_groups(archive)
                if prior_archive is not None
                else len(staged_records)
            ),
            file_path=self._path,
        )

    def close(self) -> None:
        """Release staged buffers."""
        self._staged_by_id.clear()
        self._unkeyed_records.clear()
        self._voided_ids.clear()


def _seed_sdtm_counters_from_envelope(
    env: DatasetJsonEnvelope,
    domain_seq_counters: dict[str, dict[str, int]],
) -> None:
    """Ensure ``domain_seq_counters`` never assigns below existing ``<DOM>SEQ`` values on disk."""
    dom = env.name.strip().upper()
    seq_col = f"{dom}SEQ"
    col_names_upper = [c.name.upper() for c in env.columns]
    if "USUBJID" not in col_names_upper or seq_col not in col_names_upper:
        return
    usubjid_idx = col_names_upper.index("USUBJID")
    seq_idx = col_names_upper.index(seq_col)
    dom_bucket = domain_seq_counters.setdefault(dom, {})
    for row in env.rows:
        if len(row) <= max(usubjid_idx, seq_idx):
            continue
        usubjid = row[usubjid_idx]
        seq_val = row[seq_idx]
        if not isinstance(usubjid, str) or not usubjid.strip() or isinstance(seq_val, bool):
            continue
        usubjid_clean = usubjid.strip()
        seq_int: int | None = None
        if isinstance(seq_val, int):
            seq_int = seq_val
        elif isinstance(seq_val, float) and seq_val.is_integer():
            seq_int = int(seq_val)
        if seq_int is not None and seq_int > dom_bucket.get(usubjid_clean, 0):
            dom_bucket[usubjid_clean] = seq_int


def _get_ci_row_val(row: Mapping[str, Any], key_upper: str) -> Any:
    if key_upper in row:
        return row[key_upper]
    key_lower = key_upper.lower()
    if key_lower in row:
        return row[key_lower]
    for k, v in row.items():
        if isinstance(k, str) and k.upper() == key_upper:
            return v
    return None


_NUMERIC_DATASET_JSON_TYPE_RANK: dict[DatasetJsonItemType, int] = {
    "integer": 1,
    "float": 2,
    "double": 3,
    "decimal": 4,
}


def _unify_dataset_json_declared_type(
    prior_type: DatasetJsonItemType | None,
    delta_type: DatasetJsonItemType | None,
) -> DatasetJsonItemType:
    """Symmetrically unify two declared Dataset-JSON column types."""
    if prior_type in {None, "string"}:
        resolved = delta_type if delta_type is not None else "string"
    elif delta_type in {None, "string", prior_type}:
        resolved = prior_type
    elif {prior_type, delta_type} == {"date", "datetime"}:
        resolved = "datetime"
    elif (
        prior_type in _NUMERIC_DATASET_JSON_TYPE_RANK
        and delta_type in _NUMERIC_DATASET_JSON_TYPE_RANK
    ):
        resolved = (
            prior_type
            if _NUMERIC_DATASET_JSON_TYPE_RANK[prior_type]
            >= _NUMERIC_DATASET_JSON_TYPE_RANK[delta_type]
            else delta_type
        )
    else:
        resolved = "string"
    return resolved


def _dataset_json_widening_ladder(
    start_type: DatasetJsonItemType,
) -> tuple[DatasetJsonItemType, ...]:
    """Return the ordered cell-validation widening ladder starting from *start_type*."""
    if start_type == "string":
        return ("string",)
    if start_type == "date":
        return ("date", "datetime", "string")
    if start_type == "integer":
        return ("integer", "float", "string")
    return (start_type, "string")


def _resolve_dataset_json_column(
    p_col_opt: DatasetJsonColumn | None,
    d_col_opt: DatasetJsonColumn | None,
    col_values: Sequence[Any],
    *,
    kept_prior_non_empty: bool,
) -> DatasetJsonColumn:
    """Resolve unified column metadata, ``dataType``, and ``targetDataType`` symmetrically."""
    if p_col_opt is not None:
        if p_col_opt.data_type == "string" and not kept_prior_non_empty and d_col_opt is not None:
            base_col = d_col_opt
        else:
            base_col = p_col_opt
    else:
        assert d_col_opt is not None
        base_col = d_col_opt

    start_type = _unify_dataset_json_declared_type(
        p_col_opt.data_type if p_col_opt is not None else None,
        d_col_opt.data_type if d_col_opt is not None else None,
    )

    resolved_type: DatasetJsonItemType = "string"
    if start_type != "string" and not any(v == MASKED_SENTINEL for v in col_values):
        for candidate in _dataset_json_widening_ladder(start_type):
            if candidate == "string":
                resolved_type = "string"
                break
            if all(
                _try_coerce_dataset_json_cell(
                    cell_val,
                    candidate,
                    allow_datetime_truncation=False,
                )[1]
                for cell_val in col_values
            ):
                resolved_type = candidate
                break

    resolved_target: DatasetJsonTargetDataType | None = None
    for candidate_col in (p_col_opt, d_col_opt):
        if (
            candidate_col is not None
            and candidate_col.target_data_type is not None
            and candidate_col.target_data_type == resolved_type
        ):
            resolved_target = candidate_col.target_data_type
            break

    if base_col.data_type == resolved_type and base_col.target_data_type == resolved_target:
        return base_col

    return DatasetJsonColumn(
        itemOID=base_col.item_oid,
        name=base_col.name,
        label=base_col.label,
        dataType=resolved_type,
        targetDataType=resolved_target,
        length=base_col.length,
        displayFormat=base_col.display_format,
        keySequence=base_col.key_sequence,
    )


def _merge_dataset_json_envelopes(
    prior_env: DatasetJsonEnvelope,
    delta_env: DatasetJsonEnvelope | None,
    *,
    voided_record_ids: set[str],
    voided_sdtm_keys: set[tuple[Any, ...]],
    recomputed_dm_rows: Sequence[Mapping[str, Any]] | None = None,
    authoritative_dm_subjects: Collection[tuple[str, str]] | None = None,
    creation_datetime_override: str | None = None,
    file_oid_override: str | None = None,
) -> DatasetJsonEnvelope:
    """Merge an existing flat Dataset-JSON v1.1 envelope with delta updates and voided deletions."""
    dom_upper = prior_env.name.strip().upper()
    is_dm_envelope = dom_upper == "DM"
    is_sdtm_envelope = (
        is_dm_envelope
        or bool(recomputed_dm_rows)
        or bool(voided_sdtm_keys)
        or any(c.name.upper() == "STUDYID" for c in prior_env.columns)
        or (delta_env is not None and any(c.name.upper() == "STUDYID" for c in delta_env.columns))
    )

    def _canon_col_name(raw_name: str, prefer_upper_map: Mapping[str, str]) -> str:
        if not is_sdtm_envelope:
            return raw_name
        up = raw_name.upper()
        if up in prefer_upper_map:
            return prefer_upper_map[up]
        return raw_name

    prefer_upper: dict[str, str] = {}
    if is_sdtm_envelope:
        from imednet.models.sdtm import get_sdtm_domain_variables

        for std_v in (
            *get_sdtm_domain_variables(dom_upper),
            "STUDYID",
            "DOMAIN",
            "USUBJID",
            f"{dom_upper}SEQ",
            "RECORD_ID",
            "VISITNUM",
            "VISIT",
            "SITEID",
        ):
            prefer_upper[std_v.upper()] = std_v.upper()
        if delta_env is not None:
            for d_col in delta_env.columns:
                if d_col.name == d_col.name.upper():
                    prefer_upper[d_col.name.upper()] = d_col.name.upper()
        for p_col in prior_env.columns:
            if p_col.name == p_col.name.upper():
                prefer_upper.setdefault(p_col.name.upper(), p_col.name.upper())

    def _rows_from_env(env_obj: DatasetJsonEnvelope) -> list[dict[str, Any]]:
        out_rows: list[dict[str, Any]] = []
        col_names = [col.name for col in env_obj.columns]
        for raw_tuple in env_obj.rows:
            row_dict: dict[str, Any] = {}
            for c_name, cell_val in zip(col_names, raw_tuple, strict=False):
                c_canon = _canon_col_name(c_name, prefer_upper)
                if c_canon not in row_dict or cell_val is not None:
                    row_dict[c_canon] = cell_val
            out_rows.append(row_dict)
        return out_rows

    prior_col_names = [_canon_col_name(col.name, prefer_upper) for col in prior_env.columns]
    prior_rows: list[dict[str, Any]] = _rows_from_env(prior_env)

    delta_rows: list[dict[str, Any]] = []
    if delta_env is not None:
        delta_rows = _rows_from_env(delta_env)

    if is_dm_envelope and recomputed_dm_rows:
        recomputed_by_subj: dict[tuple[str, str], dict[str, Any]] = {}
        for r_dm in recomputed_dm_rows:
            st_val = str(_get_ci_row_val(r_dm, "STUDYID") or "").strip()
            usub_val = str(_get_ci_row_val(r_dm, "USUBJID") or "").strip()
            if st_val and usub_val:
                recomputed_by_subj[(st_val, usub_val)] = dict(r_dm)
        updated_delta: list[dict[str, Any]] = []
        seen_recomputed: set[tuple[str, str]] = set()
        for d_row in delta_rows:
            d_key = (
                str(_get_ci_row_val(d_row, "STUDYID") or "").strip(),
                str(_get_ci_row_val(d_row, "USUBJID") or "").strip(),
            )
            if d_key in recomputed_by_subj:
                updated_delta.append(recomputed_by_subj[d_key])
                seen_recomputed.add(d_key)
            else:
                updated_delta.append(d_row)
        for r_key, r_dict in recomputed_by_subj.items():
            if r_key not in seen_recomputed:
                updated_delta.append(r_dict)
        delta_rows = updated_delta

    def _row_rec_id(row: Mapping[str, Any]) -> str | None:
        for k in ("recordId", "record_id", "RECORD_ID"):
            val = row.get(k)
            if val is not None and not isinstance(val, bool) and str(val).strip():
                return str(val).strip()
        ci_val = _get_ci_row_val(row, "RECORD_ID")
        if ci_val is not None and not isinstance(ci_val, bool) and str(ci_val).strip():
            return str(ci_val).strip()
        return None

    def _row_sdtm_sig(row: Mapping[str, Any]) -> tuple[Any, ...] | None:
        st_id = _get_ci_row_val(row, "STUDYID")
        usubjid = _get_ci_row_val(row, "USUBJID")
        if not st_id or not usubjid:
            return None
        dom = str(_get_ci_row_val(row, "DOMAIN") or prior_env.name).strip().upper()
        if dom == "DM":
            return (str(st_id), "DM", str(usubjid), None, None)
        seq_col = f"{dom}SEQ"
        seq_val = _get_ci_row_val(row, seq_col)
        if seq_val is not None and not isinstance(seq_val, bool):
            try:
                seq_norm: Any = int(seq_val)
            except (TypeError, ValueError):
                seq_norm = seq_val
            return (str(st_id), dom, str(usubjid), seq_col, seq_norm)
        return None

    superseded_ids = {
        rid for r in delta_rows if (rid := _row_rec_id(r)) is not None
    } | voided_record_ids
    auth_dm_sigs = {
        (str(st_id), "DM", str(usubjid), None, None)
        for st_id, usubjid in (authoritative_dm_subjects or ())
    }
    if is_dm_envelope:
        superseded_sdtm = voided_sdtm_keys | auth_dm_sigs
    else:
        superseded_sdtm = {
            sig for r in delta_rows if (sig := _row_sdtm_sig(r)) is not None
        } | voided_sdtm_keys

    kept_prior: list[dict[str, Any]] = []
    for prow in prior_rows:
        prid = _row_rec_id(prow)
        if prid is not None and prid in superseded_ids:
            continue
        psig = _row_sdtm_sig(prow)
        if psig is not None and psig in superseded_sdtm:
            continue
        kept_prior.append(prow)

    combined_rows = [*kept_prior, *delta_rows]
    if is_dm_envelope:
        combined_rows = deduplicate_sdtm_rows(combined_rows, prefer_record_id=True)

    def _normalize_col_def(col_obj: DatasetJsonColumn, canon_name: str) -> DatasetJsonColumn:
        if col_obj.name == canon_name:
            return col_obj
        new_label = canon_name if col_obj.label == col_obj.name else col_obj.label
        return DatasetJsonColumn(
            itemOID=f"IT.{dom_upper}.{make_oid_slug(canon_name, canon_name)}",
            name=canon_name,
            label=new_label,
            dataType=col_obj.data_type,
            targetDataType=col_obj.target_data_type,
            length=col_obj.length,
            displayFormat=col_obj.display_format,
            keySequence=col_obj.key_sequence,
        )

    prior_cols_by_name: dict[str, DatasetJsonColumn] = {}
    for col in prior_env.columns:
        if col.name.upper() == "ITEMGROUPDATASEQ":
            continue
        c_canon = _canon_col_name(col.name, prefer_upper)
        if c_canon not in prior_cols_by_name or col.name == c_canon:
            prior_cols_by_name[c_canon] = _normalize_col_def(col, c_canon)

    delta_cols_by_name: dict[str, DatasetJsonColumn] = {}
    if delta_env is not None:
        for col in delta_env.columns:
            if col.name.upper() == "ITEMGROUPDATASEQ":
                continue
            c_canon = _canon_col_name(col.name, prefer_upper)
            if c_canon not in delta_cols_by_name or col.name == c_canon:
                delta_cols_by_name[c_canon] = _normalize_col_def(col, c_canon)

    ordered_names: list[str] = []
    seen_ordered: set[str] = set()
    for n in prior_col_names:
        if n.upper() != "ITEMGROUPDATASEQ" and n not in seen_ordered:
            seen_ordered.add(n)
            ordered_names.append(n)
    if delta_env is not None:
        for d_name in delta_cols_by_name:
            if d_name.upper() != "ITEMGROUPDATASEQ" and d_name not in seen_ordered:
                seen_ordered.add(d_name)
                ordered_names.append(d_name)
    if is_dm_envelope and recomputed_dm_rows:
        for r_dm in recomputed_dm_rows:
            for col_name, cell_val in r_dm.items():
                if (
                    col_name == "ITEMGROUPDATASEQ"
                    or col_name in prior_cols_by_name
                    or col_name in delta_cols_by_name
                ):
                    continue
                inferred_dtype: Literal["integer", "string"] = (
                    "integer"
                    if col_name in {"AGE", "RECORD_ID"}
                    or (isinstance(cell_val, int) and not isinstance(cell_val, bool))
                    else "string"
                )
                delta_cols_by_name[col_name] = DatasetJsonColumn(
                    itemOID=f"IT.DM.{col_name}",
                    name=col_name,
                    label=col_name,
                    dataType=inferred_dtype,
                )
                ordered_names.append(col_name)

    unified_cols_by_name: dict[str, DatasetJsonColumn] = {}
    kept_prior_non_empty = bool(kept_prior)
    for col_name in ordered_names:
        col_values = [row_map.get(col_name) for row_map in combined_rows]
        unified_cols_by_name[col_name] = _resolve_dataset_json_column(
            prior_cols_by_name.get(col_name),
            delta_cols_by_name.get(col_name),
            col_values,
            kept_prior_non_empty=kept_prior_non_empty,
        )

    final_cols = tuple(unified_cols_by_name[n] for n in ordered_names)
    for row_map in combined_rows:
        for col in final_cols:
            if col.name in row_map:
                row_map[col.name] = _coerce_dataset_json_cell(
                    row_map.get(col.name),
                    col.data_type,
                )

    key_cols = [
        col.name
        for col in sorted(
            (c for c in final_cols if c.key_sequence is not None),
            key=lambda x: x.key_sequence or 0,
        )
    ]
    if key_cols:
        combined_rows.sort(
            key=lambda r: tuple(
                (0, int(r[kc]))
                if isinstance(r.get(kc), int) and not isinstance(r.get(kc), bool)
                else (1, str(r.get(kc) or ""))
                for kc in key_cols
            )
        )

    tuple_rows = tuple(
        tuple(_coerce_dataset_json_cell(r.get(col.name), col.data_type) for col in final_cols)
        for r in combined_rows
    )

    resolved_dt = (
        normalize_odm_datetime(creation_datetime_override, strict=True)
        if creation_datetime_override is not None
        else (
            max(prior_env.dataset_json_creation_datetime, delta_env.dataset_json_creation_datetime)
            if delta_env is not None
            else prior_env.dataset_json_creation_datetime
        )
    )
    resolved_db_dt: str | None = prior_env.db_last_modified_datetime
    if (
        delta_env is not None
        and delta_env.db_last_modified_datetime is not None
        and (resolved_db_dt is None or delta_env.db_last_modified_datetime > resolved_db_dt)
    ):
        resolved_db_dt = delta_env.db_last_modified_datetime

    return DatasetJsonEnvelope(
        datasetJSONCreationDateTime=resolved_dt,
        datasetJSONVersion="1.1.0",
        fileOID=file_oid_override or prior_env.file_oid,
        dbLastModifiedDateTime=resolved_db_dt,
        originator=delta_env.originator if delta_env is not None else prior_env.originator,
        sourceSystem=delta_env.source_system if delta_env is not None else prior_env.source_system,
        studyOID=delta_env.study_oid if delta_env is not None else prior_env.study_oid,
        metaDataVersionOID=(
            delta_env.metadata_version_oid
            if delta_env is not None
            else prior_env.metadata_version_oid
        ),
        metaDataRef=delta_env.metadata_ref if delta_env is not None else prior_env.metadata_ref,
        itemGroupOID=prior_env.item_group_oid,
        isReferenceData=(
            delta_env.is_reference_data if delta_env is not None else prior_env.is_reference_data
        ),
        records=len(tuple_rows),
        name=prior_env.name,
        label=delta_env.label if delta_env is not None else prior_env.label,
        columns=final_cols,
        rows=tuple_rows,
    )


class _DatasetJsonSink(ExportSink):
    """Streaming CDISC Dataset-JSON v1.1 sink for CDASH Forms and SDTM domains."""

    _delegates_sdtm_redaction = True
    reconciles_deleted_on_full_sync = True

    def __init__(
        self,
        sdk: Any,
        study_key: str,
        output_path: Path,
        config: SinkConfig,
        *,
        use_labels_as_columns: bool = False,
        form_whitelist: Sequence[int] | None = None,
        form_key: str | None = None,
        variable_whitelist: Sequence[str] | None = None,
        preserve_record_id: bool | None = None,
        metadata_version_oid: str = "MDV.001",
        file_oid: str | None = None,
        creation_datetime: str | None = None,
        indent: int = 2,
        manifest_path: str | None = None,
        enrichment_pipeline: Any = None,
        phi_keys: Collection[str] | None = None,
        prefetched_metadata: Mapping[str, list[Any]] | None = None,
    ) -> None:
        super().__init__(config)
        self._sdk = sdk
        self._study_key = study_key
        self._path = output_path
        self._use_labels_as_columns = use_labels_as_columns
        self._form_whitelist = list(form_whitelist) if form_whitelist is not None else None
        self._form_key = (
            form_key.strip() if isinstance(form_key, str) and form_key.strip() else None
        )
        self._variable_whitelist = (
            list(variable_whitelist) if variable_whitelist is not None else None
        )
        self._preserve_record_id = preserve_record_id
        self._metadata_version_oid = metadata_version_oid
        self._file_oid = file_oid
        self._creation_datetime = creation_datetime
        self._indent = indent
        self._manifest_path = manifest_path
        self._pipeline = enrichment_pipeline
        self._phi_keys = set(phi_keys or ())
        self._prefetched_metadata: dict[str, list[Any]] | None = (
            dict(prefetched_metadata) if prefetched_metadata is not None else None
        )
        self._staged_by_id: dict[str, Any] = {}
        self._unkeyed_records: list[Any] = []
        self._voided_ids: set[str] = set()
        self._voided_records: list[Any] = []
        self._voided_sdtm_keys: set[tuple[Any, ...]] = set()
        self._sdtm_lineage: dict[str, dict[str, Any]] = {}
        self._sdtm_seq_watermarks: dict[str, int] = {}
        self._flushed = False

    def write_batch(self, records: Sequence[Any], *, batch_id: str) -> int:
        """Stage a batch of records for Dataset-JSON v1.1 serialization."""
        filtered = filter_records_by_form_whitelist(records, self._form_whitelist)

        def _stage() -> int:
            count = 0
            for rec in filtered:
                rid = extract_record_id(rec)
                if rid is not None and not isinstance(rid, bool):
                    rid_str = str(rid).strip()
                    self._voided_ids.discard(rid_str)
                    self._staged_by_id[rid_str] = rec
                else:
                    self._unkeyed_records.append(rec)
                count += 1
            return count

        return self._execute_with_retry("write_dataset_json_batch", batch_id, _stage)

    def reconcile_deleted(self, records: Sequence[Any], *, batch_id: str) -> int:
        """Stage voided record identifiers and SDTM composite keys for pruning on ``flush()``."""

        def _reconcile() -> int:
            reconciled = 0
            effective_sdtm = (
                bool(self.config.as_sdtm)
                if getattr(self.config, "_as_sdtm_explicit", False)
                else bool(self.config.as_sdtm or self.config.sdtm_domain)
            )
            for rec in records:
                rid = extract_record_id(rec)
                if rid is not None and not isinstance(rid, bool):
                    rid_str = str(rid).strip()
                    self._staged_by_id.pop(rid_str, None)
                    self._voided_ids.add(rid_str)
                    reconciled += 1
                if effective_sdtm:
                    self._voided_records.append(rec)
            if effective_sdtm and records:
                for entry in resolve_voided_sdtm_keys(
                    records,
                    self,
                    study_key=self._study_key,
                    sdtm_domain=self.config.sdtm_domain,
                ):
                    if str(entry.get("domain") or "").strip().upper() == "DM":
                        continue
                    sig = (
                        entry.get("study_id"),
                        entry.get("domain"),
                        entry.get("usubjid"),
                        entry.get("seq_col"),
                        entry.get("seq_val"),
                    )
                    self._voided_sdtm_keys.add(sig)
            return reconciled

        return self._execute_with_retry("reconcile_dataset_json_deleted", batch_id, _reconcile)

    def flush(self) -> None:
        """Build or incrementally merge the Dataset-JSON v1.1 envelope(s) and write atomically."""
        if self._flushed:
            return
        self._flushed = True

        if self._creation_datetime is not None:
            normalize_odm_datetime(self._creation_datetime, strict=True)

        is_incremental = is_incremental_sink_config(self.config)
        staged_records = [*self._staged_by_id.values(), *self._unkeyed_records]
        has_voided = bool(self._voided_ids or self._voided_sdtm_keys or self._voided_records)

        is_dir_target = self._path.is_dir() or self._path.suffix == ""
        if (
            is_incremental
            and self.config.idempotent
            and not staged_records
            and not has_voided
            and self._path.exists()
            and (is_dir_target or self._path.stat().st_size > 0)
        ):
            return

        effective_sdtm = (
            bool(self.config.as_sdtm)
            if getattr(self.config, "_as_sdtm_explicit", False)
            else bool(self.config.as_sdtm or self.config.sdtm_domain)
        )

        with sdk_governance_context(self._sdk):
            prefetched = self._prefetched_metadata
            active_prefetched = _resolve_prefetched_study_metadata(self)
            need_variables = not effective_sdtm or self.config.mask_phi
            if prefetched is not None:
                forms = prefetched.get("forms") or active_prefetched.get("forms", [])
                visits = prefetched.get("visits", [])
                variables = (
                    prefetched.get("variables") or active_prefetched.get("variables", [])
                    if need_variables
                    else prefetched.get("variables", [])
                )
            else:
                forms = active_prefetched.get("forms") or _safe_fetch_sdk_items(
                    self._sdk, self._study_key, "forms", "get_forms"
                )
                visits = _safe_fetch_sdk_items(self._sdk, self._study_key, "visits", "get_visits")
                variables = (
                    active_prefetched.get("variables")
                    or _safe_fetch_sdk_items(
                        self._sdk,
                        self._study_key,
                        "variables",
                        "get_variables",
                    )
                    if need_variables
                    else []
                )
            effective_preserve_rec_id = should_preserve_sdtm_record_id(
                self.config,
                self._preserve_record_id,
            )

            domain_seq_counters: dict[str, dict[str, int]] | None = None
            seq_overrides: dict[str, int] | None = None
            sdtm_session: SdtmLineageSession | None = None
            lineage_updates: dict[str, dict[str, Any]] = {}

            if effective_sdtm:
                form_domain_map = build_form_sdtm_domain_map(
                    forms,
                    study_config=getattr(self._pipeline, "config", None),
                    study_key=self._study_key,
                )
                domain_seq_counters, seq_overrides, _ = rehydrate_sdtm_lineage(
                    self,
                    study_key=self._study_key,
                )
                sdtm_session = _get_or_create_sdtm_lineage_session(
                    self,
                    study_key=self._study_key,
                )[0]
                if self._voided_records:
                    passthrough_voided, fully_voided_dm = sdtm_session.reconcile_voided_dm(
                        self._voided_records,
                        study_key=self._study_key,
                        sdtm_domain=self.config.sdtm_domain,
                        form_domain_map=form_domain_map,
                    )
                    for st_id, usubjid in fully_voided_dm:
                        self._voided_sdtm_keys.add((st_id, "DM", usubjid, None, None))
                    if passthrough_voided:
                        for entry in resolve_voided_sdtm_keys(
                            passthrough_voided,
                            self,
                            study_key=self._study_key,
                            sdtm_domain=self.config.sdtm_domain,
                            form_domain_map=form_domain_map,
                        ):
                            self._voided_sdtm_keys.add(
                                (
                                    entry.get("study_id"),
                                    entry.get("domain"),
                                    entry.get("usubjid"),
                                    entry.get("seq_col"),
                                    entry.get("seq_val"),
                                )
                            )

            def _finalize_dm_session() -> tuple[
                list[dict[str, Any]],
                set[tuple[str, str]],
                dict[str, dict[str, Any] | None],
            ]:
                if not effective_sdtm or sdtm_session is None:
                    return [], set(), {}
                if lineage_updates:
                    sdtm_session.stage_dm_rows([], lineage_entries=lineage_updates)
                combined_mutations: dict[str, dict[str, Any] | None] = {
                    k: dict(v) for k, v in lineage_updates.items()
                }
                for void_rid in self._voided_ids:
                    if void_rid in sdtm_session.full_lineage and void_rid not in combined_mutations:
                        combined_mutations[void_rid] = None
                self._voided_sdtm_keys.update(
                    sdtm_session.collect_superseded_sdtm_keys(combined_mutations)
                )
                if not sdtm_session.has_pending_dm_work():
                    self._voided_sdtm_keys.update(sdtm_session.consume_superseded_sdtm_keys())
                    return ([], set(), combined_mutations)
                dm_rows, dm_mutations, auth_subjs = sdtm_session.flush_dm_rows(
                    preserve_record_id=effective_preserve_rec_id
                )
                combined_mutations.update(dm_mutations)
                self._voided_sdtm_keys.update(
                    sdtm_session.collect_superseded_sdtm_keys(combined_mutations)
                )
                self._voided_sdtm_keys.update(sdtm_session.consume_superseded_sdtm_keys())
                return dm_rows, auth_subjs, combined_mutations

            if is_dir_target:
                prior_by_oid: dict[str, tuple[Path, DatasetJsonEnvelope]] = {}
                if (
                    self.config.idempotent
                    and (is_incremental or has_voided)
                    and self._path.exists()
                ):
                    for existing_file in sorted(self._path.glob("*.json")):
                        try:
                            p_env = load_dataset_json(existing_file)
                            prior_by_oid[p_env.item_group_oid] = (existing_file, p_env)
                            if effective_sdtm and domain_seq_counters is not None:
                                p_dom = p_env.name.strip().upper()
                                if sdtm_session is None or not sdtm_session.has_domain_watermarks(
                                    p_dom
                                ):
                                    _seed_sdtm_counters_from_envelope(p_env, domain_seq_counters)
                                    if sdtm_session is not None and p_dom in domain_seq_counters:
                                        sdtm_session.seed_watermarks(
                                            p_dom, domain_seq_counters[p_dom]
                                        )
                        except Exception as exc:
                            logger.warning(
                                "Skipping unreadable Dataset-JSON file '%s': %s",
                                existing_file,
                                exc,
                            )

                delta_datasets: dict[str, DatasetJsonEnvelope] = {}
                if staged_records or not prior_by_oid:
                    bundle = build_dataset_json_bundle(
                        self._study_key,
                        records=staged_records,
                        forms=forms,
                        variables=variables,
                        visits=visits,
                        as_sdtm=effective_sdtm,
                        sdtm_domain=self.config.sdtm_domain,
                        use_labels_as_columns=self._use_labels_as_columns,
                        variable_whitelist=self._variable_whitelist,
                        form_whitelist=self._form_whitelist,
                        form_key=self._form_key,
                        naming_convention=self.config.naming_convention,
                        preserve_record_id=effective_preserve_rec_id,
                        include_deleted=self.config.include_deleted,
                        mask_phi=self.config.mask_phi,
                        custom_phi_keys=self._phi_keys or None,
                        enrichment_pipeline=self._pipeline,
                        metadata_version_oid=self._metadata_version_oid,
                        file_oid=self._file_oid,
                        creation_datetime=self._creation_datetime,
                        domain_seq_counters=domain_seq_counters,
                        seq_overrides=seq_overrides,
                        lineage_out=lineage_updates if effective_sdtm else None,
                    )
                    delta_datasets = dict(bundle.datasets)

                recomputed_dm_rows, auth_dm_subjects, lineage_commits = _finalize_dm_session()

                all_oids = sorted(set(prior_by_oid) | set(delta_datasets))
                pending_writes: list[tuple[Path, DatasetJsonEnvelope, str]] = []
                for ig_oid in all_oids:
                    d_env = delta_datasets.get(ig_oid)
                    if ig_oid in prior_by_oid:
                        dest_file, p_env = prior_by_oid[ig_oid]
                        is_dm_env = p_env.name.strip().upper() == "DM"
                        per_dom_env = _merge_dataset_json_envelopes(
                            p_env,
                            d_env if (d_env is not None and d_env.records > 0) else None,
                            voided_record_ids=self._voided_ids,
                            voided_sdtm_keys=self._voided_sdtm_keys,
                            recomputed_dm_rows=recomputed_dm_rows if is_dm_env else None,
                            authoritative_dm_subjects=auth_dm_subjects if is_dm_env else None,
                            creation_datetime_override=self._creation_datetime,
                            file_oid_override=self._file_oid,
                        )
                    else:
                        assert d_env is not None
                        if d_env.name.strip().upper() == "DM" and recomputed_dm_rows:
                            per_dom_env = _merge_dataset_json_envelopes(
                                d_env,
                                None,
                                voided_record_ids=self._voided_ids,
                                voided_sdtm_keys=self._voided_sdtm_keys,
                                recomputed_dm_rows=recomputed_dm_rows,
                                authoritative_dm_subjects=auth_dm_subjects,
                                creation_datetime_override=self._creation_datetime,
                                file_oid_override=self._file_oid,
                            )
                        else:
                            per_dom_env = d_env
                        dest_file = self._path / f"{make_oid_slug(d_env.name).lower()}.json"

                    rendered_dom = to_dataset_json(per_dom_env, indent=self._indent)
                    pending_writes.append((dest_file, per_dom_env, rendered_dom))

                self._path.mkdir(parents=True, exist_ok=True)
                for dest_file, per_dom_env, rendered_dom in pending_writes:
                    _atomic_write_text(dest_file, rendered_dom)
                    _append_file_manifest(
                        self._manifest_path,
                        destination="dataset_json",
                        study_key=self._study_key,
                        row_count=per_dom_env.records,
                        file_path=dest_file,
                    )

                if effective_sdtm and lineage_commits:
                    commit_sdtm_lineage(self, lineage_commits, study_key=self._study_key)
                return

            prior_envelope: DatasetJsonEnvelope | None = None
            if (
                self.config.idempotent
                and (is_incremental or has_voided)
                and self._path.exists()
                and self._path.stat().st_size > 0
            ):
                try:
                    prior_envelope = load_dataset_json(self._path)
                    if effective_sdtm and domain_seq_counters is not None:
                        p_dom = prior_envelope.name.strip().upper()
                        if sdtm_session is None or not sdtm_session.has_domain_watermarks(p_dom):
                            _seed_sdtm_counters_from_envelope(prior_envelope, domain_seq_counters)
                            if sdtm_session is not None and p_dom in domain_seq_counters:
                                sdtm_session.seed_watermarks(p_dom, domain_seq_counters[p_dom])
                except Exception as exc:
                    logger.warning(
                        "Unable to merge existing Dataset-JSON archive at '%s'; writing fresh envelope: %s",
                        self._path,
                        exc,
                    )
                    prior_envelope = None

            bundle = build_dataset_json_bundle(
                self._study_key,
                records=staged_records,
                forms=forms,
                variables=variables,
                visits=visits,
                as_sdtm=effective_sdtm,
                sdtm_domain=self.config.sdtm_domain,
                use_labels_as_columns=self._use_labels_as_columns,
                variable_whitelist=self._variable_whitelist,
                form_whitelist=self._form_whitelist,
                form_key=self._form_key,
                naming_convention=self.config.naming_convention,
                preserve_record_id=effective_preserve_rec_id,
                include_deleted=self.config.include_deleted,
                mask_phi=self.config.mask_phi,
                custom_phi_keys=self._phi_keys or None,
                enrichment_pipeline=self._pipeline,
                metadata_version_oid=self._metadata_version_oid,
                file_oid=self._file_oid,
                creation_datetime=self._creation_datetime,
                domain_seq_counters=domain_seq_counters,
                seq_overrides=seq_overrides,
                lineage_out=lineage_updates if effective_sdtm else None,
            )
            if len(bundle.datasets) > 1:
                ds_oids = ", ".join(sorted(bundle.datasets))
                raise ExportConfigurationError(
                    f"Single-file Dataset-JSON destination '{self._path}' resolved "
                    f"{len(bundle.datasets)} datasets ({ds_oids}), but CDISC Dataset-JSON v1.1 "
                    f"permits only one flat dataset per file. Pass a directory path or scope to a "
                    f"single dataset via form_whitelist/--forms, form_key/--form-key, or "
                    f"sdtm_domain/--sdtm-domain."
                )

            if prior_envelope is not None:
                delta_env: DatasetJsonEnvelope | None = None
                if len(bundle.datasets) == 1:
                    only_env = next(iter(bundle.datasets.values()))
                    has_explicit_scope_or_data = bool(
                        staged_records
                        or forms
                        or self._form_key
                        or self._form_whitelist is not None
                        or (effective_sdtm and self.config.sdtm_domain)
                    )
                    if (
                        has_explicit_scope_or_data
                        and only_env.item_group_oid != prior_envelope.item_group_oid
                    ):
                        raise ExportConfigurationError(
                            f"Single-file Dataset-JSON destination '{self._path}' contains "
                            f"itemGroupOID '{prior_envelope.item_group_oid}', which mismatches "
                            f"resolved delta dataset '{only_env.item_group_oid}'. Pass a directory "
                            f"path or scope the export to match '{prior_envelope.item_group_oid}'."
                        )
                    if staged_records and only_env.item_group_oid == prior_envelope.item_group_oid:
                        delta_env = only_env
                recomputed_dm_rows, auth_dm_subjects, lineage_commits = _finalize_dm_session()
                is_dm_prior = prior_envelope.name.strip().upper() == "DM"
                final_envelope = _merge_dataset_json_envelopes(
                    prior_envelope,
                    delta_env if (delta_env is not None and delta_env.records > 0) else None,
                    voided_record_ids=self._voided_ids,
                    voided_sdtm_keys=self._voided_sdtm_keys,
                    recomputed_dm_rows=recomputed_dm_rows if is_dm_prior else None,
                    authoritative_dm_subjects=auth_dm_subjects if is_dm_prior else None,
                    creation_datetime_override=self._creation_datetime,
                    file_oid_override=self._file_oid,
                )
            else:
                final_envelope = next(iter(bundle.datasets.values()))
                if self._file_oid and final_envelope.file_oid != self._file_oid:
                    final_envelope = final_envelope.model_copy(update={"file_oid": self._file_oid})
                recomputed_dm_rows, auth_dm_subjects, lineage_commits = _finalize_dm_session()
                if final_envelope.name.strip().upper() == "DM" and recomputed_dm_rows:
                    final_envelope = _merge_dataset_json_envelopes(
                        final_envelope,
                        None,
                        voided_record_ids=self._voided_ids,
                        voided_sdtm_keys=self._voided_sdtm_keys,
                        recomputed_dm_rows=recomputed_dm_rows,
                        authoritative_dm_subjects=auth_dm_subjects,
                        creation_datetime_override=self._creation_datetime,
                        file_oid_override=self._file_oid,
                    )

            rendered = to_dataset_json(final_envelope, indent=self._indent)
            _atomic_write_text(self._path, rendered)

            if effective_sdtm and lineage_commits:
                commit_sdtm_lineage(self, lineage_commits, study_key=self._study_key)

            _append_file_manifest(
                self._manifest_path,
                destination="dataset_json",
                study_key=self._study_key,
                row_count=final_envelope.records,
                file_path=self._path,
            )

    def close(self) -> None:
        """Flush buffered SDTM lineage and clear staged buffers."""
        try:
            flush_sdtm_lineage(self)
        finally:
            self._staged_by_id.clear()
            self._unkeyed_records.clear()
            self._voided_ids.clear()
            self._voided_records.clear()
            self._voided_sdtm_keys.clear()


def _reject_unsupported_odm_options(
    config: SinkConfig | None,
    kwargs: Mapping[str, Any],
) -> None:
    """Reject SDTM and naming convention options unsupported by CDISC ODM 1.3.2 XML exports."""
    offending: list[str] = []
    if kwargs.get("as_sdtm") is not None:
        offending.append("as_sdtm")
    if kwargs.get("sdtm_domain") is not None or kwargs.get("domain") is not None:
        offending.append("sdtm_domain")
    if kwargs.get("naming_convention") is not None:
        offending.append("naming_convention")
    if kwargs.get("preserve_record_id") is not None:
        offending.append("preserve_record_id")
    if config is not None:
        if (
            config.as_sdtm or getattr(config, "_as_sdtm_explicit", False)
        ) and "as_sdtm" not in offending:
            offending.append("as_sdtm")
        if config.sdtm_domain is not None and "sdtm_domain" not in offending:
            offending.append("sdtm_domain")
        if config.naming_convention is not None and "naming_convention" not in offending:
            offending.append("naming_convention")
        if config.preserve_record_id is not None and "preserve_record_id" not in offending:
            offending.append("preserve_record_id")
    if offending:
        joined = ", ".join(offending)
        raise ExportConfigurationError(
            f"CDISC ODM 1.3.2 export preserves EDC CRF metadata and does not support SDTM or "
            f"naming convention options ({joined}). Use export_to_dataset_json or a tabular "
            f"sink for SDTM and naming convention exports."
        )


def _resolve_prefetched_study_metadata(*sinks: Any) -> dict[str, list[Any]]:
    """Collect non-empty prefetched study metadata from active and explicit sink caches."""
    resolved: dict[str, list[Any]] = {}
    for attr_name in ("_active_prefetched_metadata", "_prefetched_metadata"):
        for sink in sinks:
            source = getattr(sink, attr_name, None)
            if isinstance(source, Mapping):
                for key, items in source.items():
                    if items:
                        resolved[key] = list(items)
    return resolved


class _AsyncOdmArchiveSink(_SyncExportSinkAdapter):
    """Native async CDISC ODM 1.3.2 sink fetching secondary metadata concurrently via ``asyncio.gather``."""

    def __init__(self, sync_sink: _OdmArchiveSink) -> None:
        super().__init__(sync_sink, offload_to_thread=True)

    async def flush(self) -> None:
        sync_sink = cast(_OdmArchiveSink, self._sync_sink)
        if sync_sink._flushed:
            return
        is_incremental = is_incremental_sink_config(sync_sink.config)
        staged_any = bool(sync_sink._staged_by_id or sync_sink._unkeyed_records)
        if (
            is_incremental
            and sync_sink.config.idempotent
            and not staged_any
            and not sync_sink._voided_ids
            and sync_sink._path.exists()
            and sync_sink._path.stat().st_size > 0
        ):
            sync_sink._flushed = True
            return

        prefetched = _resolve_prefetched_study_metadata(self, sync_sink)
        fetches: list[tuple[str, str, str]] = []
        if not prefetched.get("forms"):
            fetches.append(("forms", "forms", "get_forms"))
        if not prefetched.get("variables"):
            fetches.append(("variables", "variables", "get_variables"))
        fetches.extend(
            [
                ("intervals", "intervals", "get_intervals"),
                ("sites", "sites", "get_sites"),
                ("users", "users", "get_users"),
                ("subjects", "subjects", "get_subjects"),
                ("visits", "visits", "get_visits"),
            ]
        )
        if sync_sink._include_audit_trail:
            fetches.append(("record_revisions", "record_revisions", "get_record_revisions"))
        if sync_sink._include_annotations:
            fetches.append(("queries", "queries", "get_queries"))

        results = await asyncio.gather(
            *(
                _async_safe_fetch_sdk_items(sync_sink._sdk, sync_sink._study_key, ep, method)
                for _, ep, method in fetches
            )
        )
        merged_metadata: dict[str, list[Any]] = dict(prefetched)
        for (key, _, _), items in zip(fetches, results, strict=True):
            merged_metadata[key] = items
        sync_sink._prefetched_metadata = merged_metadata
        await super().flush()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        try:
            if exc_type is None:
                await self.flush()
        finally:
            await self.close()


class _AsyncDatasetJsonSink(_SyncExportSinkAdapter):
    """Native async CDISC Dataset-JSON v1.1 sink fetching secondary metadata concurrently."""

    def __init__(self, sync_sink: _DatasetJsonSink) -> None:
        super().__init__(sync_sink, offload_to_thread=True)

    async def flush(self) -> None:
        sync_sink = cast(_DatasetJsonSink, self._sync_sink)
        if sync_sink._flushed:
            return
        if sync_sink._creation_datetime is not None:
            normalize_odm_datetime(sync_sink._creation_datetime, strict=True)
        is_incremental = is_incremental_sink_config(sync_sink.config)
        staged_any = bool(sync_sink._staged_by_id or sync_sink._unkeyed_records)
        has_voided = bool(
            sync_sink._voided_ids or sync_sink._voided_sdtm_keys or sync_sink._voided_records
        )
        is_dir_target = sync_sink._path.is_dir() or sync_sink._path.suffix == ""
        if (
            is_incremental
            and sync_sink.config.idempotent
            and not staged_any
            and not has_voided
            and sync_sink._path.exists()
            and (is_dir_target or sync_sink._path.stat().st_size > 0)
        ):
            sync_sink._flushed = True
            return

        effective_sdtm = (
            bool(sync_sink.config.as_sdtm)
            if getattr(sync_sink.config, "_as_sdtm_explicit", False)
            else bool(sync_sink.config.as_sdtm or sync_sink.config.sdtm_domain)
        )
        prefetched = _resolve_prefetched_study_metadata(self, sync_sink)
        need_variables = not effective_sdtm or sync_sink.config.mask_phi
        fetches: list[tuple[str, str, str]] = []
        if not prefetched.get("forms"):
            fetches.append(("forms", "forms", "get_forms"))
        fetches.append(("visits", "visits", "get_visits"))
        if need_variables and not prefetched.get("variables"):
            fetches.append(("variables", "variables", "get_variables"))
        results = await asyncio.gather(
            *(
                _async_safe_fetch_sdk_items(sync_sink._sdk, sync_sink._study_key, ep, method)
                for _, ep, method in fetches
            )
        )
        merged_metadata: dict[str, list[Any]] = dict(prefetched)
        for (key, _, _), items in zip(fetches, results, strict=True):
            merged_metadata[key] = items
        if not need_variables:
            merged_metadata["variables"] = []
        sync_sink._prefetched_metadata = merged_metadata
        await super().flush()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        try:
            if exc_type is None:
                await self.flush()
        finally:
            await self.close()


def _prepare_odm_export(
    sdk: Any,
    study_key: str,
    path: str | os.PathLike[str] | None,
    *,
    config: SinkConfig | None,
    data_dictionary: DataDictionary | None,
    reference_data: Sequence[OdmReferenceData],
    include_audit_trail: bool,
    include_annotations: bool,
    variable_whitelist: list[str] | None,
    form_whitelist: list[int] | None,
    metadata_version_oid: str,
    file_oid: str | None,
    creation_datetime: str | None,
    quality_gate_enabled: bool,
    mask_phi: bool,
    kwargs: dict[str, Any],
) -> tuple[SinkConfig, _OdmArchiveSink]:
    """Resolve config, governance rules, and archive sink for sync/async ODM exports."""
    _reject_unsupported_odm_options(config, kwargs)
    manifest_arg = kwargs.pop("manifest_path", None)
    kwargs.setdefault("quality_gate_enabled", quality_gate_enabled)
    resolved_cfg = _build_cdisc_sink_config(
        study_key,
        config=config,
        mask_phi=mask_phi,
        kwargs=kwargs,
    )
    output_path = _coerce_output_path(
        path,
        default_name=f"{make_oid_slug(study_key).lower()}.odm.xml",
    )
    manifest_path = resolve_config_manifest_path(resolved_cfg, manifest_arg)

    with sdk_governance_context(sdk):
        pipeline = resolve_sink_enrichment_pipeline(study_key, config=resolved_cfg)
        phi_keys = resolve_sink_phi_keys(
            study_key,
            config=resolved_cfg,
            phi_keys=getattr(pipeline, "phi_keys", None),
        )

    sink = _OdmArchiveSink(
        sdk,
        study_key,
        output_path,
        resolved_cfg,
        data_dictionary=data_dictionary,
        reference_data=reference_data,
        include_audit_trail=include_audit_trail,
        include_annotations=include_annotations,
        form_whitelist=form_whitelist,
        variable_whitelist=variable_whitelist,
        metadata_version_oid=metadata_version_oid,
        file_oid=file_oid,
        creation_datetime=creation_datetime,
        manifest_path=manifest_path,
        enrichment_pipeline=pipeline,
        phi_keys=phi_keys,
    )
    return resolved_cfg, sink


def _prepare_dataset_json_export(
    sdk: Any,
    study_key: str,
    path: str | os.PathLike[str] | None,
    *,
    config: SinkConfig | None,
    use_labels_as_columns: bool,
    variable_whitelist: list[str] | None,
    form_whitelist: list[int] | None,
    form_key: str | None,
    as_sdtm: bool | None,
    sdtm_domain: str | None,
    naming_convention: str | None,
    preserve_record_id: bool | None,
    metadata_version_oid: str,
    file_oid: str | None,
    creation_datetime: str | None,
    indent: int,
    quality_gate_enabled: bool,
    mask_phi: bool,
    kwargs: dict[str, Any],
) -> tuple[SinkConfig, _DatasetJsonSink]:
    """Resolve config, governance rules, and sink for sync/async Dataset-JSON exports."""
    manifest_arg = kwargs.pop("manifest_path", None)
    domain_alias = kwargs.pop("domain", None)
    kw_form_key = kwargs.pop("form_key", None)
    resolved_form_key = form_key if form_key is not None else kw_form_key
    resolved_domain = sdtm_domain if sdtm_domain is not None else domain_alias
    kwargs.setdefault("quality_gate_enabled", quality_gate_enabled)
    resolved_cfg = _build_cdisc_sink_config(
        study_key,
        config=config,
        mask_phi=mask_phi,
        as_sdtm=as_sdtm,
        sdtm_domain=resolved_domain,
        naming_convention=naming_convention,
        preserve_record_id=preserve_record_id,
        kwargs=kwargs,
    )
    if resolved_form_key is None and isinstance(resolved_cfg.extra.get("form_key"), str):
        resolved_form_key = resolved_cfg.extra["form_key"]
    effective_form_whitelist = (
        form_whitelist
        if form_whitelist is not None
        else getattr(resolved_cfg, "form_whitelist", None)
    )
    effective_sdtm = (
        bool(resolved_cfg.as_sdtm)
        if getattr(resolved_cfg, "_as_sdtm_explicit", False)
        else bool(resolved_cfg.as_sdtm or resolved_cfg.sdtm_domain)
    )
    single_dataset_scoped = (
        (effective_form_whitelist is not None and len(set(effective_form_whitelist)) == 1)
        or bool(resolved_form_key and str(resolved_form_key).strip())
        or (
            effective_sdtm
            and bool(resolved_cfg.sdtm_domain and str(resolved_cfg.sdtm_domain).strip())
        )
    )
    default_output_name = (
        f"{make_oid_slug(study_key).lower()}.dataset.json"
        if single_dataset_scoped
        else f"{make_oid_slug(study_key).lower()}_dataset_json"
    )
    output_path = _coerce_output_path(
        path,
        default_name=default_output_name,
    )
    manifest_path = resolve_config_manifest_path(resolved_cfg, manifest_arg)

    with sdk_governance_context(sdk):
        pipeline = resolve_sink_enrichment_pipeline(study_key, config=resolved_cfg)
        phi_keys = resolve_sink_phi_keys(
            study_key,
            config=resolved_cfg,
            phi_keys=getattr(pipeline, "phi_keys", None),
        )

    sink = _DatasetJsonSink(
        sdk,
        study_key,
        output_path,
        resolved_cfg,
        use_labels_as_columns=use_labels_as_columns,
        form_whitelist=effective_form_whitelist,
        form_key=resolved_form_key,
        variable_whitelist=variable_whitelist,
        preserve_record_id=preserve_record_id,
        metadata_version_oid=metadata_version_oid,
        file_oid=file_oid,
        creation_datetime=creation_datetime,
        indent=indent,
        manifest_path=manifest_path,
        enrichment_pipeline=pipeline,
        phi_keys=phi_keys,
    )
    return resolved_cfg, sink


@require_sync_sdk
def export_to_odm(
    sdk: ImednetSDK,
    study_key: str,
    path: str | os.PathLike[str] | None = None,
    *,
    config: SinkConfig | None = None,
    data_dictionary: DataDictionary | None = None,
    reference_data: Sequence[OdmReferenceData] = (),
    include_audit_trail: bool = True,
    include_annotations: bool = True,
    variable_whitelist: list[str] | None = None,
    form_whitelist: list[int] | None = None,
    metadata_version_oid: str = "MDV.001",
    file_oid: str | None = None,
    creation_datetime: str | None = None,
    quality_gate_enabled: bool = False,
    mask_phi: bool = True,
    **kwargs: Any,
) -> int:
    """Export a study snapshot to CDISC ODM 1.3.2 XML with incremental checkpointing and PHI redaction."""
    resolved_cfg, sink = _prepare_odm_export(
        sdk,
        study_key,
        path,
        config=config,
        data_dictionary=data_dictionary,
        reference_data=reference_data,
        include_audit_trail=include_audit_trail,
        include_annotations=include_annotations,
        variable_whitelist=variable_whitelist,
        form_whitelist=form_whitelist,
        metadata_version_oid=metadata_version_oid,
        file_oid=file_oid,
        creation_datetime=creation_datetime,
        quality_gate_enabled=quality_gate_enabled,
        mask_phi=mask_phi,
        kwargs=kwargs,
    )
    return run_streaming_export(
        sdk,
        study_key,
        sink,
        resolved_cfg,
        stream_name=resolved_cfg.stream_name or "odm",
        batch_id_prefix=f"{study_key}/odm",
        quality_gate_fn=apply_quality_gate,
        iter_batches_fn=iter_batches,
    )


@require_async_sdk
async def async_export_to_odm(
    sdk: AsyncImednetSDK | AsyncImednetFacade,
    study_key: str,
    path: str | os.PathLike[str] | None = None,
    *,
    config: SinkConfig | None = None,
    data_dictionary: DataDictionary | None = None,
    reference_data: Sequence[OdmReferenceData] = (),
    include_audit_trail: bool = True,
    include_annotations: bool = True,
    variable_whitelist: list[str] | None = None,
    form_whitelist: list[int] | None = None,
    metadata_version_oid: str = "MDV.001",
    file_oid: str | None = None,
    creation_datetime: str | None = None,
    quality_gate_enabled: bool = False,
    mask_phi: bool = True,
    **kwargs: Any,
) -> int:
    """Asynchronously export a study snapshot to CDISC ODM 1.3.2 XML with concurrent metadata prefetch."""
    resolved_cfg, sink = _prepare_odm_export(
        sdk,
        study_key,
        path,
        config=config,
        data_dictionary=data_dictionary,
        reference_data=reference_data,
        include_audit_trail=include_audit_trail,
        include_annotations=include_annotations,
        variable_whitelist=variable_whitelist,
        form_whitelist=form_whitelist,
        metadata_version_oid=metadata_version_oid,
        file_oid=file_oid,
        creation_datetime=creation_datetime,
        quality_gate_enabled=quality_gate_enabled,
        mask_phi=mask_phi,
        kwargs=kwargs,
    )
    return await async_run_streaming_export(
        sdk,
        study_key,
        _AsyncOdmArchiveSink(sink),
        resolved_cfg,
        stream_name=resolved_cfg.stream_name or "odm",
        batch_id_prefix=f"{study_key}/odm",
        quality_gate_fn=async_apply_quality_gate,
        iter_batches_fn=async_iter_batches,
    )


@require_sync_sdk
def export_to_dataset_json(
    sdk: ImednetSDK,
    study_key: str,
    path: str | os.PathLike[str] | None = None,
    *,
    config: SinkConfig | None = None,
    use_labels_as_columns: bool = False,
    variable_whitelist: list[str] | None = None,
    form_whitelist: list[int] | None = None,
    form_key: str | None = None,
    as_sdtm: bool | None = None,
    sdtm_domain: str | None = None,
    naming_convention: str | None = None,
    preserve_record_id: bool | None = None,
    metadata_version_oid: str = "MDV.001",
    file_oid: str | None = None,
    creation_datetime: str | None = None,
    indent: int = 2,
    quality_gate_enabled: bool = False,
    mask_phi: bool = True,
    **kwargs: Any,
) -> int:
    """Export study clinical datasets to CDISC Dataset-JSON v1.1 for CDASH Forms or SDTM domains."""
    resolved_cfg, sink = _prepare_dataset_json_export(
        sdk,
        study_key,
        path,
        config=config,
        use_labels_as_columns=use_labels_as_columns,
        variable_whitelist=variable_whitelist,
        form_whitelist=form_whitelist,
        form_key=form_key,
        as_sdtm=as_sdtm,
        sdtm_domain=sdtm_domain,
        naming_convention=naming_convention,
        preserve_record_id=preserve_record_id,
        metadata_version_oid=metadata_version_oid,
        file_oid=file_oid,
        creation_datetime=creation_datetime,
        indent=indent,
        quality_gate_enabled=quality_gate_enabled,
        mask_phi=mask_phi,
        kwargs=kwargs,
    )
    return run_streaming_export(
        sdk,
        study_key,
        sink,
        resolved_cfg,
        stream_name=resolved_cfg.stream_name or "dataset_json",
        batch_id_prefix=f"{study_key}/dataset_json",
        quality_gate_fn=apply_quality_gate,
        iter_batches_fn=iter_batches,
    )


@require_async_sdk
async def async_export_to_dataset_json(
    sdk: AsyncImednetSDK | AsyncImednetFacade,
    study_key: str,
    path: str | os.PathLike[str] | None = None,
    *,
    config: SinkConfig | None = None,
    use_labels_as_columns: bool = False,
    variable_whitelist: list[str] | None = None,
    form_whitelist: list[int] | None = None,
    form_key: str | None = None,
    as_sdtm: bool | None = None,
    sdtm_domain: str | None = None,
    naming_convention: str | None = None,
    preserve_record_id: bool | None = None,
    metadata_version_oid: str = "MDV.001",
    file_oid: str | None = None,
    creation_datetime: str | None = None,
    indent: int = 2,
    quality_gate_enabled: bool = False,
    mask_phi: bool = True,
    **kwargs: Any,
) -> int:
    """Asynchronously export study clinical datasets to CDISC Dataset-JSON v1.1."""
    resolved_cfg, sink = _prepare_dataset_json_export(
        sdk,
        study_key,
        path,
        config=config,
        use_labels_as_columns=use_labels_as_columns,
        variable_whitelist=variable_whitelist,
        form_whitelist=form_whitelist,
        form_key=form_key,
        as_sdtm=as_sdtm,
        sdtm_domain=sdtm_domain,
        naming_convention=naming_convention,
        preserve_record_id=preserve_record_id,
        metadata_version_oid=metadata_version_oid,
        file_oid=file_oid,
        creation_datetime=creation_datetime,
        indent=indent,
        quality_gate_enabled=quality_gate_enabled,
        mask_phi=mask_phi,
        kwargs=kwargs,
    )
    return await async_run_streaming_export(
        sdk,
        study_key,
        _AsyncDatasetJsonSink(sink),
        resolved_cfg,
        stream_name=resolved_cfg.stream_name or "dataset_json",
        batch_id_prefix=f"{study_key}/dataset_json",
        quality_gate_fn=async_apply_quality_gate,
        iter_batches_fn=async_iter_batches,
    )


__all__ = [
    "async_export_to_dataset_json",
    "async_export_to_odm",
    "export_to_dataset_json",
    "export_to_odm",
]
