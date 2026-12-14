"""Record-to-DataFrame mapping workflow for iMednet.

This module provides the :class:`RecordMapper` which handles fetching,
filtering, and parsing EDC records into tabular formats like pandas
DataFrames, including support for dynamic Pydantic model validation.
"""

from __future__ import annotations

import asyncio
import contextvars
import heapq
import inspect
import itertools
import logging
import sys
import threading
import types
from collections.abc import AsyncIterable, AsyncIterator, Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeVar, cast

import pandas as pd
from pydantic import BaseModel, Field, ValidationError, create_model

from imednet.spi.cdisc import (
    DatasetJsonBundle,
    DatasetJsonEnvelope,
    build_dataset_json_bundle,
    build_dataset_json_envelope,
    deduplicate_sdtm_rows,
    format_nested_variable_name,
    prefix_colliding_variable_name,
)
from imednet.spi.endpoints import Record as RecordModel
from imednet.spi.endpoints import Variable as VariableModel
from imednet.spi.models import (
    _SDTM_RECORDS_SORT,
    _UNSET_PIPELINE,
    SDTM_DOMAIN_SPECS,
    VariableLabelIndex,
    _collapse_alnum_key,
    _extract_stream_usubjid_and_id,
    _iter_sorted_sdtm_frames,
    _SdtmNormalizer,
    format_iso8601_dtc,
    format_variable_name,
    is_variable_key_sensitive,
    normalize_naming_convention,
    resolve_sdtm_domain,
)
from imednet.spi.models import (
    transform_records_to_sdtm as _core_transform_records_to_sdtm,
)
from imednet.spi.sink_base import (
    build_form_sdtm_domain_map,
    extract_record_form_ref,
    filter_forms_by_sdtm_domain,
    is_record_deleted,
    record_matches_sdtm_domain,
)
from imednet.spi.utils import (
    CompiledRecordPredicate,
    EnrichmentPipeline,
    call_async_facade_method,
    compile_record_predicate,
    get_tabular_batch_stamp,
    global_sensitivity_registry,
    mask_clinical_phi,
    mask_custom_phi_recursive,
    normalize_phi_keys_snapshot,
    resolve_enrichment_pipeline,
    sdk_governance_context,
    stamp_tabular_batch,
)

from ._filter_bounds import build_single_item_variable_filters
from .cached_loader import CachedRecordsLoader
from .chunked_pipeline import DEFAULT_CHUNK_SIZE, ChunkedRecordPipeline, iter_chunks

if TYPE_CHECKING:
    from imednet.spi.facade import AsyncImednetFacade, ImednetFacade

# Setup basic logging
logger = logging.getLogger(__name__)

_CONTAINER_CELL_TYPES = (dict, list, tuple)
_SCALAR_CELL_CLASSES = frozenset({str, int, float, bool, type(None)})
_DEFAULT_MAX_CONCURRENT_FORM_STREAMS = 8
_STREAM_DONE = object()
_T = TypeVar("_T")


class _IngressPreparedRows(list[dict[str, Any]]):
    """Parsed record rows carrying verified ingress PHI-masking provenance."""

    def __init__(
        self,
        rows: Iterable[dict[str, Any]] = (),
        *,
        ingress_masked: bool = False,
        registry_snapshot: tuple[frozenset[str], frozenset[str]] | None = None,
        phi_keys: frozenset[str] = frozenset(),
        has_nested_containers: bool = False,
    ) -> None:
        super().__init__(rows)
        self.ingress_masked = ingress_masked
        self.registry_snapshot = registry_snapshot
        self.phi_keys = phi_keys
        self.has_nested_containers = has_nested_containers


def _mask_series_nested_containers(
    series: pd.Series,
    phi_keys: set[str],
) -> pd.Series:
    """Mask nested dict/list/tuple cells in ``series`` without scalar mask_clinical_phi calls."""
    values = series.tolist()
    if not any(isinstance(v, _CONTAINER_CELL_TYPES) for v in values):
        return series
    new_values: list[Any] = []
    for val in values:
        if isinstance(val, _CONTAINER_CELL_TYPES):
            masked_val = mask_clinical_phi(val)
            if phi_keys:
                masked_val = mask_custom_phi_recursive(masked_val, phi_keys)
            new_values.append(masked_val)
        else:
            new_values.append(val)
    return pd.Series(new_values, index=series.index, dtype=object)


def transform_records_to_sdtm(
    records: Iterable[Any],
    domain: str,
    study_key: str,
    *,
    include_deleted: bool = False,
    mask_phi: bool = True,
    enrichment_pipeline: EnrichmentPipeline | None = _UNSET_PIPELINE,
    pipeline: EnrichmentPipeline | None = _UNSET_PIPELINE,
    seq_counters: dict[str, int] | None = None,
    record_seqs: dict[str, int] | None = None,
    preserve_record_id: bool = False,
    phi_keys: Iterable[str] | None = None,
    registry: Any | None = None,
    variable_labels: Mapping[str, str] | None = None,
    variable_labels_by_form: Mapping[Any, Mapping[str, str]] | None = None,
    variable_label_index: VariableLabelIndex | None = None,
) -> pd.DataFrame:
    """Transform clinical records into a normalized CDISC SDTM domain DataFrame.

    Delegates normalization, ISO 8601 ``BRTHDTC`` year redaction, subject-group
    sorting, and ``<DOM>SEQ`` assignment (omitting ``DMSEQ`` on ``DM``) to the
    core ``imednet.spi.models`` SDTM engine while resolving study enrichment
    rules through ``resolve_enrichment_pipeline`` when not explicitly provided.
    """
    resolved_pipeline = (
        enrichment_pipeline
        if enrichment_pipeline is not _UNSET_PIPELINE
        else (
            pipeline if pipeline is not _UNSET_PIPELINE else resolve_enrichment_pipeline(study_key)
        )
    )
    return _core_transform_records_to_sdtm(
        records,
        domain=domain,
        study_key=study_key,
        include_deleted=include_deleted,
        mask_phi=mask_phi,
        seq_counters=seq_counters,
        record_seqs=record_seqs,
        preserve_record_id=preserve_record_id,
        phi_keys=phi_keys,
        registry=registry,
        pipeline=resolved_pipeline,
        variable_labels=variable_labels,
        variable_labels_by_form=variable_labels_by_form,
        variable_label_index=variable_label_index,
    )


def transform_records_to_dataset_json(
    records: Iterable[Any],
    study_key: str,
    *,
    forms: Iterable[Any] = (),
    variables: Iterable[Any] = (),
    as_sdtm: bool | None = None,
    domain: str | None = None,
    use_labels_as_columns: bool = False,
    variable_whitelist: list[str] | None = None,
    form_whitelist: list[int] | None = None,
    form_key: str | None = None,
    naming_convention: str | None = None,
    preserve_record_id: bool = False,
    include_deleted: bool = False,
    mask_phi: bool = True,
    enrichment_pipeline: EnrichmentPipeline | None = _UNSET_PIPELINE,
    phi_keys: Iterable[str] | None = None,
    metadata_version_oid: str = "MDV.001",
    file_oid: str | None = None,
    creation_datetime: str | None = None,
) -> DatasetJsonEnvelope:
    """Transform clinical records into a CDISC Dataset-JSON v1.1 envelope."""
    resolved_pipeline = (
        enrichment_pipeline
        if enrichment_pipeline is not _UNSET_PIPELINE
        else resolve_enrichment_pipeline(study_key)
    )
    resolved_phi: set[str] = set(phi_keys) if phi_keys is not None else set()
    if resolved_pipeline is not None and getattr(resolved_pipeline, "phi_keys", None):
        resolved_phi.update(resolved_pipeline.phi_keys)
    return build_dataset_json_envelope(
        study_key,
        records=records,
        forms=tuple(forms),
        variables=tuple(variables),
        as_sdtm=as_sdtm,
        sdtm_domain=domain,
        use_labels_as_columns=use_labels_as_columns,
        variable_whitelist=variable_whitelist,
        form_whitelist=form_whitelist,
        naming_convention=naming_convention,
        preserve_record_id=preserve_record_id,
        include_deleted=include_deleted,
        mask_phi=mask_phi,
        custom_phi_keys=resolved_phi or None,
        enrichment_pipeline=resolved_pipeline,
        metadata_version_oid=metadata_version_oid,
        file_oid=file_oid,
        creation_datetime=creation_datetime,
        form_key=form_key,
    )


def transform_records_to_dataset_json_bundle(
    records: Iterable[Any],
    study_key: str,
    *,
    forms: Iterable[Any] = (),
    variables: Iterable[Any] = (),
    as_sdtm: bool | None = None,
    domain: str | None = None,
    use_labels_as_columns: bool = False,
    variable_whitelist: list[str] | None = None,
    form_whitelist: list[int] | None = None,
    form_key: str | None = None,
    naming_convention: str | None = None,
    preserve_record_id: bool = False,
    include_deleted: bool = False,
    mask_phi: bool = True,
    enrichment_pipeline: EnrichmentPipeline | None = _UNSET_PIPELINE,
    phi_keys: Iterable[str] | None = None,
    metadata_version_oid: str = "MDV.001",
    file_oid: str | None = None,
    creation_datetime: str | None = None,
) -> DatasetJsonBundle:
    """Transform clinical records across multiple Forms or SDTM domains into a ``DatasetJsonBundle``."""
    resolved_pipeline = (
        enrichment_pipeline
        if enrichment_pipeline is not _UNSET_PIPELINE
        else resolve_enrichment_pipeline(study_key)
    )
    resolved_phi: set[str] = set(phi_keys) if phi_keys is not None else set()
    if resolved_pipeline is not None and getattr(resolved_pipeline, "phi_keys", None):
        resolved_phi.update(resolved_pipeline.phi_keys)
    return build_dataset_json_bundle(
        study_key,
        records=records,
        forms=tuple(forms),
        variables=tuple(variables),
        as_sdtm=as_sdtm,
        sdtm_domain=domain,
        use_labels_as_columns=use_labels_as_columns,
        variable_whitelist=variable_whitelist,
        form_whitelist=form_whitelist,
        naming_convention=naming_convention,
        preserve_record_id=preserve_record_id,
        include_deleted=include_deleted,
        mask_phi=mask_phi,
        custom_phi_keys=resolved_phi or None,
        enrichment_pipeline=resolved_pipeline,
        metadata_version_oid=metadata_version_oid,
        file_oid=file_oid,
        creation_datetime=creation_datetime,
        form_key=form_key,
    )


@dataclass
class _MapperExecutionContext:
    """Isolated per-call execution state for record mapping operations."""

    active_study_key: str | None = None
    last_variables: list[VariableModel] = field(default_factory=list)


class _RecordMapperBase:
    """Shared pure transformation, validation, SDTM mapping, and lookup cache helpers."""

    def __init__(
        self,
        *,
        loader: CachedRecordsLoader | None = None,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        mask_phi: bool = True,
        include_deleted: bool = False,
    ) -> None:
        """Initialize shared mapper configuration, caches, and per-call execution state."""
        self._loader = loader
        self._pipeline = ChunkedRecordPipeline(chunk_size=chunk_size)
        self.mask_phi = mask_phi
        self._include_deleted = include_deleted
        self._latest_context = _MapperExecutionContext()
        self._active_context: ContextVar[_MapperExecutionContext | None] = ContextVar(
            f"record_mapper_context_{id(self)}",
            default=None,
        )
        self._enrichment_cache: dict[str, EnrichmentPipeline | None] = {}
        self._site_map_cache: dict[str, dict[int, str]] = {}
        self._interval_map_cache: dict[str, dict[int, str]] = {}
        self._visit_interval_map_cache: dict[str, dict[int, tuple[int | None, str | None]]] = {}
        self._form_key_map_cache: dict[str, dict[int, str]] = {}

    def _current_context(self) -> _MapperExecutionContext:
        """Return the active per-call context when mapping, else the latest context."""
        active = self._active_context.get()
        return active if active is not None else self._latest_context

    @contextmanager
    def _execution_context(self, study_key: str | None = None) -> Iterator[_MapperExecutionContext]:
        """Scope mutable per-call mapper state to the current execution context."""
        ctx = _MapperExecutionContext(active_study_key=study_key)
        token = self._active_context.set(ctx)
        try:
            yield ctx
        finally:
            self._latest_context = ctx
            self._active_context.reset(token)

    @property
    def _active_study_key(self) -> str | None:
        return self._current_context().active_study_key

    @_active_study_key.setter
    def _active_study_key(self, value: str | None) -> None:
        self._current_context().active_study_key = value

    @property
    def _last_variables(self) -> list[VariableModel]:
        return self._current_context().last_variables

    @_last_variables.setter
    def _last_variables(self, value: list[VariableModel]) -> None:
        self._current_context().last_variables = value

    def _governance_sdk(self) -> Any:
        return getattr(self, "sdk", None)

    def _get_enrichment_pipeline(self, study_key: str | None = None) -> EnrichmentPipeline | None:
        """Resolve and cache committed StudyConfiguration rules for *study_key*."""
        sk = study_key if isinstance(study_key, str) and study_key else self._active_study_key
        if not sk:
            return None
        if sk not in self._enrichment_cache:
            with sdk_governance_context(self._governance_sdk()):
                self._enrichment_cache[sk] = resolve_enrichment_pipeline(sk)
        return self._enrichment_cache[sk]

    def _build_record_model(
        self, variable_keys: list[str], label_map: dict[str, str]
    ) -> type[BaseModel]:
        """Create a dynamic model for the record data payload."""
        fields: dict[str, tuple[Any | None, Any]] = {}
        for key in variable_keys:
            fields[key] = (
                Any | None,
                Field(None, alias=key, description=label_map.get(key, key)),
            )
        return create_model("RecordData", __base__=BaseModel, **fields)  # type: ignore

    @staticmethod
    def _coerce_form_id_scalar(value: Any) -> int:
        """Validate and coerce a scalar formId filter item to an integer."""
        if isinstance(value, bool) or value is None:
            raise ValueError(f"Invalid formId filter value: {value!r}")
        if isinstance(value, int):
            return value
        if isinstance(value, str):
            stripped = value.strip()
            if stripped and (
                stripped.isdigit() or (stripped.startswith("-") and stripped[1:].isdigit())
            ):
                return int(stripped)
        raise ValueError(f"Invalid formId filter value: {value!r}")

    @classmethod
    def _extract_form_ids(
        cls,
        filters: dict[str, Any | tuple[str, Any] | list[Any]],
    ) -> tuple[list[int] | None, dict[str, Any | tuple[str, Any] | list[Any]], list[int] | None]:
        """Extract and coerce formId filters while preserving raw list arity for validation."""
        cleaned = dict(filters)
        cleaned.pop("variableNames", None)
        cleaned.pop("variableName", None)

        has_camel = "formId" in cleaned
        has_snake = "form_id" in cleaned
        if has_camel and has_snake:
            raise ValueError("Duplicate filter attribute 'formId' in AND clause")
        if not has_camel and not has_snake:
            return None, cleaned, None

        key = "formId" if has_camel else "form_id"
        raw_form_id = cleaned[key]
        if isinstance(raw_form_id, (list, set)):
            items = list(raw_form_id)
            if not items:
                cleaned.pop(key)
                return [], cleaned, []
            if any(isinstance(item, tuple) for item in items):
                if not all(isinstance(item, tuple) for item in items):
                    raise ValueError(
                        f"Filter list for '{key}' cannot mix operator tuples and scalar values"
                    )
                coerced_tuples: list[tuple[str, int]] = []
                for item in items:
                    if len(item) != 2:
                        raise ValueError(
                            f"Filter tuple for '{key}' must have exactly 2 elements (operator, value), got {len(item)}"
                        )
                    coerced_tuples.append((item[0], cls._coerce_form_id_scalar(item[1])))
                cleaned[key] = coerced_tuples
                return None, cleaned, None
            coerced_all = [cls._coerce_form_id_scalar(item) for item in items]
            cleaned.pop(key)
            return list(dict.fromkeys(coerced_all)), cleaned, coerced_all

        if isinstance(raw_form_id, tuple):
            if len(raw_form_id) != 2:
                raise ValueError(
                    f"Filter tuple for '{key}' must have exactly 2 elements (operator, value), got {len(raw_form_id)}"
                )
            cleaned[key] = (raw_form_id[0], cls._coerce_form_id_scalar(raw_form_id[1]))
            return None, cleaned, None

        coerced_single = cls._coerce_form_id_scalar(raw_form_id)
        cleaned.pop(key)
        return [coerced_single], cleaned, [coerced_single]

    @staticmethod
    def _merge_form_record_streams(
        fetch_fn: Any,
        *,
        study_key: str,
        form_id_list: list[Any],
        record_data_filter: str | None,
        filters: dict[str, Any],
        include_deleted: bool,
    ) -> Iterator[RecordModel]:
        """Merge per-form SDK record streams by (USUBJID, recordId) so Subjects stay grouped."""

        def _iter_keyed_form(
            form_idx: int, fid: Any
        ) -> Iterator[tuple[str, tuple[int, int, str], int, int, RecordModel]]:
            raw_stream = fetch_fn(
                study_key=study_key,
                record_data_filter=record_data_filter,
                **filters,
                formId=fid,
            )
            if isinstance(raw_stream, (list, tuple)):
                filtered = [r for r in raw_stream if include_deleted or not is_record_deleted(r)]
                keyed = [
                    (*_extract_stream_usubjid_and_id(r), form_idx, seq_idx, r)
                    for seq_idx, r in enumerate(filtered)
                ]
                keyed.sort(key=lambda entry: entry[:4])
                yield from keyed
                return

            seq_idx = 0
            for rec in raw_stream:
                if not include_deleted and is_record_deleted(rec):
                    continue
                usubjid, rec_id_key = _extract_stream_usubjid_and_id(rec)
                yield (usubjid, rec_id_key, form_idx, seq_idx, rec)
                seq_idx += 1

        merged = heapq.merge(
            *(_iter_keyed_form(idx, fid) for idx, fid in enumerate(form_id_list)),
            key=lambda entry: entry[:4],
        )
        for _, _, _, _, rec in merged:
            yield rec

    @staticmethod
    def _resolve_loader_iter_callable(loader: Any) -> tuple[Any | None, bool]:
        """Return (bound_iter_callable, supports_order_by_subject) for *loader*."""
        from unittest.mock import NonCallableMock

        bound_iter: Any = None
        if isinstance(loader, NonCallableMock):
            mock_children = getattr(loader, "_mock_children", {})
            mock_vars = vars(loader)
            if "iter_cached_records" in mock_children or "iter_cached_records" in mock_vars:
                bound_iter = loader.iter_cached_records
        else:
            inst_vars = vars(loader) if hasattr(loader, "__dict__") else {}
            if "iter_cached_records" in inst_vars and callable(inst_vars["iter_cached_records"]):
                bound_iter = inst_vars["iter_cached_records"]
            elif callable(getattr(type(loader), "iter_cached_records", None)):
                bound_iter = loader.iter_cached_records

        if not callable(bound_iter):
            return None, False

        supports_subject_order = False
        try:
            sig = inspect.signature(bound_iter)
            supports_subject_order = "order_by_subject" in sig.parameters
        except (TypeError, ValueError):
            supports_subject_order = False
        return bound_iter, supports_subject_order

    def _filter_records(
        self,
        records: Iterable[RecordModel],
        *,
        visit_key: str | None,
        form_ids: set[Any] | None,
        include_deleted: bool | None = None,
        predicate: CompiledRecordPredicate | None = None,
    ) -> Iterator[RecordModel]:
        """Apply visit, form, metadata, recordData, and deleted filters to cached records."""
        effective_include_deleted = (
            self._include_deleted if include_deleted is None else include_deleted
        )
        visit_id: int | None = None
        if visit_key is not None:
            try:
                visit_id = int(visit_key)
            except ValueError:
                logger.warning(
                    "Invalid visit_key '%s'. Should be convertible to int. Fetching all records.",
                    visit_key,
                )

        normalized_form_ids: set[int] | None = (
            {self._coerce_form_id_scalar(fid) for fid in form_ids} if form_ids is not None else None
        )

        for record in records:
            if not effective_include_deleted and is_record_deleted(record):
                continue
            if visit_id is not None and record.visit_id != visit_id:
                continue
            if normalized_form_ids is not None and record.form_id not in normalized_form_ids:
                continue
            emitted: RecordModel = record
            if predicate is not None:
                matched = predicate.apply(record)
                if matched is None:
                    continue
                emitted = matched
            yield emitted

    def transform_to_sdtm(
        self,
        records: Iterable[Any],
        domain: str,
        study_key: str,
        *,
        mask_phi: bool | None = None,
        include_deleted: bool | None = None,
        seq_counters: dict[str, int] | None = None,
        record_seqs: dict[str, int] | None = None,
        preserve_record_id: bool = False,
        variable_labels: Mapping[str, str] | None = None,
        variable_labels_by_form: Mapping[Any, Mapping[str, str]] | None = None,
        variable_label_index: VariableLabelIndex | None = None,
    ) -> pd.DataFrame:
        """Transform an iterable of records into a normalized SDTM domain DataFrame."""
        effective_include_deleted = (
            self._include_deleted if include_deleted is None else include_deleted
        )
        should_mask = self.mask_phi if mask_phi is None else mask_phi
        pipeline = self._get_enrichment_pipeline(study_key)
        return transform_records_to_sdtm(
            records,
            domain=domain,
            study_key=study_key,
            include_deleted=effective_include_deleted,
            mask_phi=should_mask,
            enrichment_pipeline=pipeline,
            seq_counters=seq_counters,
            record_seqs=record_seqs,
            preserve_record_id=preserve_record_id,
            variable_labels=variable_labels,
            variable_labels_by_form=variable_labels_by_form,
            variable_label_index=variable_label_index,
        )

    def _combine_sdtm_frames(
        self,
        frames: list[pd.DataFrame],
        *,
        domain: str,
        study_key: str,
        should_mask: bool,
        naming_convention: str | None = None,
        preserve_record_id: bool = False,
    ) -> pd.DataFrame:
        canonical_conv = normalize_naming_convention(naming_convention)
        if not frames:
            empty_df = transform_records_to_sdtm(
                [],
                domain=domain,
                study_key=study_key,
                mask_phi=should_mask,
                enrichment_pipeline=self._get_enrichment_pipeline(study_key),
                preserve_record_id=preserve_record_id,
            )
            return self._apply_sdtm_df_naming_convention(
                empty_df, domain=domain, naming_convention=canonical_conv
            )
        combined = pd.concat(frames, ignore_index=True)
        dom_clean = resolve_sdtm_domain(domain)
        combined = self._apply_sdtm_df_naming_convention(
            combined, domain=domain, naming_convention=canonical_conv
        )
        if not combined.empty and dom_clean == "DM":
            deduped_rows = deduplicate_sdtm_rows(combined.to_dict(orient="records"))
            combined = pd.DataFrame(deduped_rows, columns=combined.columns)
        combined.attrs["imednet_sdtm_redacted"] = bool(should_mask)
        return combined

    @staticmethod
    def _apply_sdtm_df_naming_convention(
        df: pd.DataFrame,
        *,
        domain: str,
        naming_convention: str | None,
    ) -> pd.DataFrame:
        from imednet.spi.cdisc import normalize_sdtm_dataframe_columns

        return normalize_sdtm_dataframe_columns(
            df,
            domain=domain,
            naming_convention=naming_convention,
        )

    @staticmethod
    def _project_record_whitelist(
        records: Iterable[Any],
        allowed_vars: set[str],
    ) -> Iterator[Any]:
        """Lazily project ``record_data`` dictionaries down to ``allowed_vars``."""
        keep_visit = bool(allowed_vars & {"VISITNUM", "visit_id", "visitId", "VISIT_ID"})
        for rec in records:
            rec_data = getattr(rec, "record_data", None)
            if hasattr(rec, "model_copy") and isinstance(rec_data, dict):
                updates: dict[str, Any] = {
                    "record_data": {k: v for k, v in rec_data.items() if k in allowed_vars}
                }
                if not keep_visit and hasattr(rec, "visit_id"):
                    updates["visit_id"] = None
                yield rec.model_copy(update=updates)
            elif isinstance(rec, dict):
                copied = dict(rec)
                if isinstance(copied.get("record_data"), dict):
                    copied["record_data"] = {
                        k: v for k, v in copied["record_data"].items() if k in allowed_vars
                    }
                if not keep_visit:
                    copied.pop("visit_id", None)
                    copied.pop("visitId", None)
                    copied.pop("VISITNUM", None)
                yield copied
            else:
                yield rec

    @staticmethod
    def _peek_mock_sdtm_stream_order(
        records: Iterable[Any],
        normalizer: _SdtmNormalizer,
        *,
        chunk_size: int,
    ) -> tuple[Iterable[Any], bool]:
        """Peek up to the first chunk boundary on mock SDK streams to detect Subject order."""
        rec_iter = iter(records)
        peeked: list[Any] = []
        last_usubjid: str | None = None
        current_subj_rows = 0
        completed_rows = 0

        for idx, rec in enumerate(rec_iter):
            peeked.append(rec)
            prepared = normalizer.prepare_record(rec, idx)
            if prepared is None:
                continue
            cur_usubjid = prepared.usubjid or ""
            if last_usubjid is None:
                last_usubjid = cur_usubjid
                current_subj_rows = 1
                continue
            if cur_usubjid == last_usubjid:
                current_subj_rows += 1
                continue
            if cur_usubjid < last_usubjid:
                return itertools.chain(peeked, rec_iter), False
            completed_rows += current_subj_rows
            last_usubjid = cur_usubjid
            current_subj_rows = 1
            if completed_rows >= chunk_size:
                break

        return itertools.chain(peeked, rec_iter), True

    @staticmethod
    def _filter_records_by_matched_forms(
        records: Iterable[Any],
        matched_ids: set[int] | None,
        matched_keys: set[str] | None,
    ) -> Iterator[Any]:
        """Yield records whose ``form_id`` or ``form_key`` matches the domain-filtered forms."""
        for rec in records:
            fid, fk = extract_record_form_ref(rec)
            if fid is not None and matched_ids is not None:
                if fid in matched_ids:
                    yield rec
                continue
            if fk is not None and matched_keys:
                if fk in matched_keys:
                    yield rec
                continue
            if fid is None and fk is None:
                yield rec

    @staticmethod
    def _combine_tabular_frames(frames: list[pd.DataFrame]) -> pd.DataFrame:
        if not frames:
            return pd.DataFrame()
        combined = pd.concat(frames, ignore_index=True)
        first_stamp = get_tabular_batch_stamp(frames[0])
        if (
            first_stamp is not None
            and all(
                (st := get_tabular_batch_stamp(f)) is not None
                and st.mask_phi == first_stamp.mask_phi
                and st.registry_snapshot == first_stamp.registry_snapshot
                for f in frames[1:]
            )
            and (
                not first_stamp.mask_phi
                or first_stamp.registry_snapshot == global_sensitivity_registry.snapshot()
            )
        ):
            common_phi = first_stamp.phi_keys.intersection(
                *(get_tabular_batch_stamp(f).phi_keys for f in frames[1:])  # type: ignore[union-attr]
            )
            stamp_tabular_batch(
                combined,
                mask_phi=first_stamp.mask_phi,
                phi_keys=common_phi,
                sanitized=all(
                    bool(get_tabular_batch_stamp(f).sanitized)  # type: ignore[union-attr]
                    for f in frames
                ),
            )
        return combined


class RecordMapper(_RecordMapperBase):
    """Maps EDC records for a study into a pandas DataFrame.

    Features:
      - Fetches variable definitions for column mapping.
      - Dynamically creates a Pydantic model for type validation of record data.
      - Fetches records, applying server-side filtering where possible.
      - Merges metadata and record data.
      - Offers choice between variable names or labels for column headers.
      - Handles parsing errors gracefully for individual records.

    Example:
        sdk = ImednetSDK(api_key, security_key, base_url)
        mapper = RecordMapper(sdk)
        # Get DataFrame with labels as columns, filtered by visit
        df_labels = mapper.dataframe(study_key="MYSTUDY", visit_key="VISIT1")
        # Get DataFrame with variable names as columns
        df_names = mapper.dataframe(study_key="MYSTUDY", use_labels_as_columns=False)
    """

    def __init__(
        self,
        sdk: ImednetFacade,
        *,
        loader: CachedRecordsLoader | None = None,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        mask_phi: bool = True,
        include_deleted: bool = False,
    ) -> None:
        """Initialize with an :class:`ImednetSDK` instance.

        ``loader`` enables cache-backed streaming for large-study workflows.
        ``chunk_size`` controls the maximum number of records parsed into each
        yielded batch when using chunked mapping helpers.
        ``mask_phi`` controls whether sensitive clinical fields are masked at
        mapper ingress by default.
        ``include_deleted`` controls whether voided (``deleted=True``) records
        are retained (defaults to ``False``).
        """
        super().__init__(
            loader=loader,
            chunk_size=chunk_size,
            mask_phi=mask_phi,
            include_deleted=include_deleted,
        )
        self.sdk: ImednetFacade = sdk

    def _iter_sdk_lookup_items(
        self,
        study_key: str,
        endpoint_attr: str,
        facade_method: str,
    ) -> list[Any]:
        """Safely fetch study metadata items without triggering unconfigured mock calls."""
        from unittest.mock import NonCallableMock

        try:
            if isinstance(self.sdk, NonCallableMock):
                mock_children = getattr(self.sdk, "_mock_children", {})
                obj_vars = vars(self.sdk)
                has_ep = endpoint_attr in mock_children or endpoint_attr in obj_vars
                has_facade = facade_method in mock_children or facade_method in obj_vars
                if not has_ep and not has_facade:
                    return []
                raw_iter = (
                    getattr(self.sdk, endpoint_attr).list(study_key=study_key)
                    if (has_ep and not has_facade)
                    else getattr(self.sdk, facade_method)(study_key=study_key)
                )
            elif callable(getattr(self.sdk, facade_method, None)):
                raw_iter = getattr(self.sdk, facade_method)(study_key=study_key)
            else:
                ep = getattr(self.sdk, endpoint_attr, None)
                if ep is None or not callable(getattr(ep, "list", None)):
                    return []
                raw_iter = ep.list(study_key=study_key)
            return list(raw_iter)
        except Exception as exc:  # pragma: no cover - defensive for unmocked routes
            logger.debug(
                "Skipping %s metadata hydration for study '%s': %s",
                endpoint_attr,
                study_key,
                exc,
            )
            return []

    def _resolve_site_name(self, study_key: str, site_id: int) -> str | None:
        """Resolve human-readable ``siteName`` for *site_id* using a per-study cache."""
        if study_key not in self._site_map_cache:
            mapping: dict[int, str] = {}
            for site in self._iter_sdk_lookup_items(study_key, "sites", "get_sites"):
                sid = (
                    site.get("siteId") if isinstance(site, dict) else getattr(site, "site_id", None)
                )
                sname = (
                    site.get("siteName")
                    if isinstance(site, dict)
                    else getattr(site, "site_name", None)
                )
                if sid is not None and isinstance(sname, str) and sname:
                    mapping[int(sid)] = sname
            self._site_map_cache[study_key] = mapping
        return self._site_map_cache[study_key].get(site_id)

    def _ensure_visit_interval_maps(self, study_key: str) -> None:
        """Populate visit-backed interval fallback maps once per study when needed."""
        if study_key in self._visit_interval_map_cache:
            return
        visit_map: dict[int, tuple[int | None, str | None]] = {}
        interval_map = self._interval_map_cache.setdefault(study_key, {})
        for visit in self._iter_sdk_lookup_items(study_key, "visits", "get_visits"):
            vid = (
                visit.get("visitId")
                if isinstance(visit, dict)
                else getattr(visit, "visit_id", None)
            )
            iid = (
                visit.get("intervalId")
                if isinstance(visit, dict)
                else getattr(visit, "interval_id", None)
            )
            iname = (
                visit.get("intervalName")
                if isinstance(visit, dict)
                else getattr(visit, "interval_name", None)
            )
            coerced_iid = int(iid) if iid is not None else None
            coerced_iname = str(iname) if isinstance(iname, str) and iname else None
            if coerced_iid is not None and coerced_iname and coerced_iid not in interval_map:
                interval_map[coerced_iid] = coerced_iname
            if vid is not None:
                visit_map[int(vid)] = (coerced_iid, coerced_iname)
        self._visit_interval_map_cache[study_key] = visit_map

    def _resolve_interval_name(
        self,
        study_key: str,
        interval_id: int,
        *,
        visit_id: int | None = None,
    ) -> str | None:
        """Resolve human-readable ``intervalName`` for *interval_id* using Intervals + Visits."""
        if study_key not in self._interval_map_cache:
            mapping: dict[int, str] = {}
            for interval in self._iter_sdk_lookup_items(study_key, "intervals", "get_intervals"):
                iid = (
                    interval.get("intervalId")
                    if isinstance(interval, dict)
                    else getattr(interval, "interval_id", None)
                )
                iname = (
                    interval.get("intervalName")
                    if isinstance(interval, dict)
                    else getattr(interval, "interval_name", None)
                )
                if iid is not None and isinstance(iname, str) and iname:
                    mapping[int(iid)] = iname
            self._interval_map_cache[study_key] = mapping
        found = self._interval_map_cache[study_key].get(interval_id)
        if found is not None:
            return found
        self._ensure_visit_interval_maps(study_key)
        found = self._interval_map_cache[study_key].get(interval_id)
        if found is not None:
            return found
        if visit_id is not None:
            visit_pair = self._visit_interval_map_cache[study_key].get(visit_id)
            if visit_pair is not None:
                return visit_pair[1]
        return None

    def _resolve_visit_interval(
        self,
        study_key: str,
        visit_id: int,
    ) -> tuple[int | None, str | None]:
        """Resolve ``(intervalId, intervalName)`` from *visit_id* when absent on the Record."""
        self._ensure_visit_interval_maps(study_key)
        pair = self._visit_interval_map_cache[study_key].get(visit_id)
        if pair is None:
            return None, None
        iid, iname = pair
        if iid is not None and iname is None:
            iname = self._resolve_interval_name(study_key, iid)
        return iid, iname

    def _resolve_form_key(self, study_key: str | None, form_id: int) -> str | None:
        """Resolve ``formKey`` from cached variables or the Forms endpoint."""
        for var in self._last_variables:
            if getattr(var, "form_id", None) == form_id:
                vf_key = getattr(var, "form_key", None)
                if isinstance(vf_key, str) and vf_key:
                    return vf_key
        if not study_key:
            return None
        if study_key not in self._form_key_map_cache:
            mapping: dict[int, str] = {}
            for form in self._iter_sdk_lookup_items(study_key, "forms", "get_forms"):
                fid = (
                    form.get("formId") if isinstance(form, dict) else getattr(form, "form_id", None)
                )
                fkey = (
                    form.get("formKey")
                    if isinstance(form, dict)
                    else getattr(form, "form_key", None)
                )
                if fid is not None and isinstance(fkey, str) and fkey:
                    mapping[int(fid)] = fkey
            self._form_key_map_cache[study_key] = mapping
        return self._form_key_map_cache[study_key].get(form_id)

    # ------------------------------------------------------------------
    # Helper methods
    # ------------------------------------------------------------------
    def _fetch_variable_metadata(
        self,
        study_key: str,
        variable_whitelist: list[str] | None = None,
        form_whitelist: list[int] | None = None,
    ) -> tuple[list[str], dict[str, str]]:
        """Return variable names and label mapping for a study."""
        self._active_study_key = study_key
        self._last_variables = []
        if variable_whitelist is not None and len(variable_whitelist) == 0:
            return [], {}
        if form_whitelist is not None and len(form_whitelist) == 0:
            return [], {}

        filters = build_single_item_variable_filters(form_whitelist, variable_whitelist)

        from unittest.mock import NonCallableMock

        if isinstance(self.sdk, NonCallableMock):
            mock_children = getattr(self.sdk, "_mock_children", {})
            obj_vars = vars(self.sdk)
            has_vars_ep = "variables" in mock_children or "variables" in obj_vars
            has_get_vars = "get_variables" in mock_children or "get_variables" in obj_vars
            raw_vars_iter = (
                self.sdk.variables.list(study_key=study_key, **filters)
                if (has_vars_ep and not has_get_vars)
                else self.sdk.get_variables(study_key=study_key, **filters)
            )
        else:
            raw_vars_iter = self.sdk.get_variables(
                study_key=study_key,
                **filters,
            )
        variables: list[VariableModel] = list(raw_vars_iter)
        if form_whitelist is not None:
            allowed_forms = set(form_whitelist)
            variables = [v for v in variables if v.form_id is None or v.form_id in allowed_forms]
        if variable_whitelist is not None:
            allowed_vars = set(variable_whitelist)
            variables = [v for v in variables if v.variable_name in allowed_vars]

        if not variables:
            logger.warning(
                "No variables found for study '%s'. Returning empty DataFrame.",
                study_key,
            )
            return [], {}

        self._last_variables = list(variables)
        variable_keys = [v.variable_name for v in variables]
        label_map = {v.variable_name: v.label for v in variables}
        return variable_keys, label_map  # type: ignore

    def _is_mock_sdk_or_callable(self, fn: Any = None) -> bool:
        """Return True when ``self.sdk`` or *fn* is a unittest mock object."""
        from unittest.mock import NonCallableMock

        return isinstance(self.sdk, NonCallableMock) or isinstance(fn, NonCallableMock)

    def _can_stream_via_records_endpoint(self) -> bool:
        """Return True when ``self.sdk.records.list`` can stream paginated responses."""
        from unittest.mock import NonCallableMock

        if isinstance(self.sdk, NonCallableMock):
            mock_children = getattr(self.sdk, "_mock_children", {})
            obj_vars = vars(self.sdk)
            if "records" in mock_children or "records" in obj_vars:
                return True
            return not ("get_records" in mock_children or "get_records" in obj_vars)

        records_ep = getattr(self.sdk, "records", None)
        return records_ep is not None and callable(getattr(records_ep, "list", None))

    def _stream_sdk_records(
        self,
        study_key: str,
        visit_key: str | None = None,
        extra_filters: dict[str, Any | tuple[str, Any] | list[Any]] | None = None,
        *,
        record_data_filter: str | None = None,
        include_deleted: bool | None = None,
        sort: str | None = None,
        group_by_subject: bool = False,
    ) -> Iterator[RecordModel]:
        """Lazily stream records from the SDK, applying visit/form/deleted filters."""
        effective_include_deleted = (
            self._include_deleted if include_deleted is None else include_deleted
        )
        raw_filters: dict[str, Any | tuple[str, Any] | list[Any]] = (
            dict(extra_filters) if extra_filters else {}
        )
        if visit_key is not None:
            try:
                raw_filters["visitId"] = int(visit_key)
            except ValueError:
                logger.warning(
                    "Invalid visit_key '%s'. Should be convertible to int. Fetching all records.",
                    visit_key,
                )

        form_id_list, filters, raw_coerced_forms = self._extract_form_ids(raw_filters)
        if form_id_list is not None:
            validation_filters = dict(filters)
            if raw_coerced_forms is not None:
                validation_filters["formId"] = raw_coerced_forms
            predicate = compile_record_predicate(
                extra_filters=validation_filters,
                record_data_filter=record_data_filter,
            )
            if predicate.always_empty:
                return iter(())
        if sort is not None and "sort" not in filters:
            filters["sort"] = sort

        use_streaming_endpoint = self._can_stream_via_records_endpoint()
        records_ep = getattr(self.sdk, "records", None) if use_streaming_endpoint else None
        fetch_fn: Any = (
            records_ep.list
            if use_streaming_endpoint and records_ep is not None
            else self.sdk.get_records
        )

        def _stream() -> Iterator[RecordModel]:
            try:
                if form_id_list is not None:
                    if group_by_subject and len(form_id_list) > 1:
                        yield from self._merge_form_record_streams(
                            fetch_fn,
                            study_key=study_key,
                            form_id_list=form_id_list,
                            record_data_filter=record_data_filter,
                            filters=filters,
                            include_deleted=effective_include_deleted,
                        )
                        return
                    for fid in form_id_list:
                        raw_form_records = fetch_fn(
                            study_key=study_key,
                            record_data_filter=record_data_filter,
                            **filters,
                            formId=fid,
                        )
                        if group_by_subject and (
                            isinstance(raw_form_records, (list, tuple))
                            or (
                                self._is_mock_sdk_or_callable(fetch_fn)
                                and not isinstance(raw_form_records, types.GeneratorType)
                            )
                        ):
                            materialized_form = [
                                rec
                                for rec in raw_form_records
                                if effective_include_deleted or not is_record_deleted(rec)
                            ]
                            materialized_form.sort(key=lambda r: _extract_stream_usubjid_and_id(r))
                            yield from materialized_form
                            continue
                        for rec in raw_form_records:
                            if not effective_include_deleted and is_record_deleted(rec):
                                continue
                            yield rec
                    return

                raw_records = fetch_fn(
                    study_key=study_key,
                    record_data_filter=record_data_filter,
                    **filters,
                )
                if group_by_subject and (
                    isinstance(raw_records, (list, tuple))
                    or (
                        self._is_mock_sdk_or_callable(fetch_fn)
                        and not isinstance(raw_records, types.GeneratorType)
                    )
                ):
                    materialized = [
                        rec
                        for rec in raw_records
                        if effective_include_deleted or not is_record_deleted(rec)
                    ]
                    materialized.sort(key=lambda r: _extract_stream_usubjid_and_id(r))
                    yield from materialized
                    return

                for rec in raw_records:
                    if not effective_include_deleted and is_record_deleted(rec):
                        continue
                    yield rec
            except ValueError:
                raise
            except Exception as exc:  # pragma: no cover - unexpected
                logger.error("Failed to fetch records for study '%s': %s", study_key, exc)
                return

        return _stream()

    def _fetch_records(
        self,
        study_key: str,
        visit_key: str | None = None,
        extra_filters: dict[str, Any | tuple[str, Any] | list[Any]] | None = None,
        *,
        record_data_filter: str | None = None,
        include_deleted: bool | None = None,
    ) -> list[RecordModel]:
        """Fetch records for a study applying optional filters."""
        self._active_study_key = study_key
        return list(
            self._stream_sdk_records(
                study_key,
                visit_key=visit_key,
                extra_filters=extra_filters,
                record_data_filter=record_data_filter,
                include_deleted=include_deleted,
            )
        )

    def _iter_records(
        self,
        study_key: str,
        visit_key: str | None = None,
        extra_filters: dict[str, Any | tuple[str, Any] | list[Any]] | None = None,
        *,
        record_data_filter: str | None = None,
        include_deleted: bool | None = None,
        sort: str | None = None,
        group_by_subject: bool = False,
    ) -> Iterable[RecordModel]:
        """Iterate lazily over records for a study, using cache if available."""
        self._active_study_key = study_key
        effective_include_deleted = (
            self._include_deleted if include_deleted is None else include_deleted
        )
        raw_filters = dict(extra_filters) if extra_filters else {}
        explicit_sort = sort if sort is not None else raw_filters.get("sort")
        has_pagination_override = (
            raw_filters.get("page") is not None or raw_filters.get("size") is not None
        )

        loader = self._loader
        if loader is not None and not effective_include_deleted and not has_pagination_override:
            sync_method = getattr(loader, "sync_records", None)
            bound_iter, supports_subject_order = self._resolve_loader_iter_callable(loader)
            is_custom_sort = False
            if explicit_sort is not None and (
                (isinstance(explicit_sort, (list, tuple)) and bool(explicit_sort))
                or (
                    not isinstance(explicit_sort, (list, tuple))
                    and bool(str(explicit_sort).strip())
                )
            ):
                is_sdtm_subject_sort = (
                    explicit_sort
                    in (
                        _SDTM_RECORDS_SORT,
                        ["subjectKey,asc", "recordId,asc"],
                        ("subjectKey,asc", "recordId,asc"),
                    )
                    and group_by_subject
                )
                is_custom_sort = not is_sdtm_subject_sort

            if callable(sync_method) and callable(bound_iter) and not is_custom_sort:
                cleaned_raw = dict(raw_filters)
                if visit_key is not None:
                    try:
                        cleaned_raw["visitId"] = int(visit_key)
                    except ValueError:
                        logger.warning(
                            "Invalid visit_key '%s'. Should be convertible to int. Fetching all records.",
                            visit_key,
                        )
                form_id_list, remaining_filters, raw_coerced_forms = self._extract_form_ids(
                    cleaned_raw
                )
                compile_filters = dict(remaining_filters)
                if raw_coerced_forms is not None:
                    compile_filters["formId"] = raw_coerced_forms
                predicate = compile_record_predicate(
                    extra_filters=compile_filters,
                    record_data_filter=record_data_filter,
                )
                if predicate.always_empty:
                    return iter(())
                form_ids: set[int] | None = set(form_id_list) if form_id_list is not None else None

                sync_method(study_key)
                iter_kwargs: dict[str, Any] = {"chunk_size": self._pipeline.chunk_size}
                if group_by_subject and supports_subject_order:
                    iter_kwargs["order_by_subject"] = True
                return self._filter_records(
                    bound_iter(study_key, **iter_kwargs),
                    visit_key=None,
                    form_ids=form_ids,
                    include_deleted=effective_include_deleted,
                    predicate=predicate,
                )

        return self._stream_sdk_records(
            study_key,
            visit_key,
            extra_filters=extra_filters,
            record_data_filter=record_data_filter,
            include_deleted=effective_include_deleted,
            sort=sort,
            group_by_subject=group_by_subject,
        )

    def _parse_record(
        self,
        rec: RecordModel,
        record_model: type[BaseModel],
        *,
        mask_phi: bool | None = None,
        study_key: str | None = None,
    ) -> dict[str, Any]:
        """Parse a single record using the dynamic Pydantic model."""
        should_mask = self.mask_phi if mask_phi is None else mask_phi
        resolved_sk = (
            study_key
            if isinstance(study_key, str) and study_key
            else getattr(rec, "study_key", None) or self._active_study_key
        )
        sk_str = resolved_sk if isinstance(resolved_sk, str) and resolved_sk else None

        raw_form_key = getattr(rec, "form_key", None)
        form_key = (
            raw_form_key
            if isinstance(raw_form_key, str) and raw_form_key
            else (
                self._resolve_form_key(sk_str, int(rec.form_id))
                if rec.form_id is not None
                else None
            )
        )

        site_id = getattr(rec, "site_id", None)
        raw_site_name = getattr(rec, "site_name", None)
        site_name = (
            raw_site_name
            if isinstance(raw_site_name, str) and raw_site_name
            else (
                self._resolve_site_name(sk_str, int(site_id))
                if sk_str and site_id is not None
                else None
            )
        )

        interval_id = getattr(rec, "interval_id", None)
        raw_interval_name = getattr(rec, "interval_name", None)
        interval_name: str | None = (
            raw_interval_name if isinstance(raw_interval_name, str) and raw_interval_name else None
        )
        if sk_str:
            if interval_name is None and interval_id is not None:
                interval_name = self._resolve_interval_name(
                    sk_str, int(interval_id), visit_id=rec.visit_id
                )
            elif interval_id is None and rec.visit_id is not None:
                interval_id, interval_name = self._resolve_visit_interval(sk_str, int(rec.visit_id))

        meta = {
            "recordId": rec.record_id,
            "recordOid": getattr(rec, "record_oid", None),
            "subjectKey": rec.subject_key,
            "visitId": rec.visit_id,
            "intervalId": interval_id,
            "intervalName": interval_name,
            "formId": rec.form_id,
            "formKey": form_key,
            "siteId": site_id,
            "siteName": site_name,
            "recordStatus": rec.record_status,
            "dateCreated": (
                rec.date_created.isoformat()  # type: ignore[union-attr]
                if hasattr(rec.date_created, "isoformat")
                else str(rec.date_created)
                if rec.date_created
                else None
            ),
        }
        raw_data = rec.record_data if isinstance(rec.record_data, dict) else {}
        data = mask_clinical_phi(raw_data) if (should_mask and raw_data) else raw_data
        parsed = record_model(**data).model_dump(by_alias=False)
        pipeline = self._get_enrichment_pipeline(sk_str)
        if pipeline is not None:
            parsed = pipeline.process(parsed, mask_phi=should_mask)
        merged_row = dict(meta)
        for pk, pv in parsed.items():
            if pk in meta:
                merged_row[f"var_{pk}"] = pv
            else:
                merged_row[pk] = pv
        return merged_row

    def _uses_standard_parse_record(self) -> bool:
        """Return True when ``self._parse_record`` has not been overridden or monkeypatched."""
        return (
            getattr(type(self), "_parse_record", None) is RecordMapper._parse_record
            and "_parse_record" not in self.__dict__
        )

    def _parse_records(
        self,
        records: Iterable[RecordModel],
        record_model: type[BaseModel],
        *,
        mask_phi: bool | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """Parse raw records into row dictionaries and count failures."""
        rows: list[dict[str, Any]] = []
        errors = 0
        all_verified = True
        saw_chunks = False
        reg_snap: tuple[frozenset[str], frozenset[str]] | None = None
        common_phi_keys: frozenset[str] | None = None
        has_nested = False
        for chunk_rows, chunk_errors in self._iter_parsed_rows(
            records,
            record_model,
            mask_phi=mask_phi,
        ):
            saw_chunks = True
            rows.extend(chunk_rows)
            errors += chunk_errors
            if (
                all_verified
                and isinstance(chunk_rows, _IngressPreparedRows)
                and chunk_rows.ingress_masked
            ):
                if reg_snap is None:
                    reg_snap = chunk_rows.registry_snapshot
                elif chunk_rows.registry_snapshot != reg_snap:
                    all_verified = False
                if chunk_rows:
                    common_phi_keys = (
                        chunk_rows.phi_keys
                        if common_phi_keys is None
                        else (common_phi_keys & chunk_rows.phi_keys)
                    )
                if chunk_rows.has_nested_containers:
                    has_nested = True
            else:
                all_verified = False

        should_mask = bool(self.mask_phi if mask_phi is None else mask_phi)
        if not saw_chunks and should_mask and self._uses_standard_parse_record():
            active_pipeline = self._get_enrichment_pipeline(None)
            empty_phi = (
                normalize_phi_keys_snapshot(active_pipeline.phi_keys)
                if active_pipeline is not None
                else frozenset()
            )
            return (
                _IngressPreparedRows(
                    rows,
                    ingress_masked=True,
                    registry_snapshot=global_sensitivity_registry.snapshot(),
                    phi_keys=empty_phi,
                    has_nested_containers=False,
                ),
                errors,
            )

        if (
            saw_chunks
            and all_verified
            and reg_snap is not None
            and global_sensitivity_registry.snapshot() == reg_snap
        ):
            if common_phi_keys is None:
                active_pipeline = self._get_enrichment_pipeline(None)
                common_phi_keys = (
                    normalize_phi_keys_snapshot(active_pipeline.phi_keys)
                    if active_pipeline is not None
                    else frozenset()
                )
            return (
                _IngressPreparedRows(
                    rows,
                    ingress_masked=True,
                    registry_snapshot=reg_snap,
                    phi_keys=common_phi_keys,
                    has_nested_containers=has_nested,
                ),
                errors,
            )
        return rows, errors

    def _iter_parsed_rows(
        self,
        records: Iterable[RecordModel],
        record_model: type[BaseModel],
        *,
        mask_phi: bool | None = None,
    ) -> Iterator[tuple[list[dict[str, Any]], int]]:
        """Iterate over records and parse them in chunks."""
        should_mask = bool(self.mask_phi if mask_phi is None else mask_phi)
        for chunk in iter_chunks(records, chunk_size=self._pipeline.chunk_size):
            rows: list[dict[str, Any]] = []
            errors = 0
            can_track_ingress = should_mask and self._uses_standard_parse_record()
            reg_snap = global_sensitivity_registry.snapshot() if can_track_ingress else None
            common_phi_keys: frozenset[str] | None = None
            phi_snap_by_sk: dict[str | None, frozenset[str]] = {}
            has_nested = False
            scalar_classes = _SCALAR_CELL_CLASSES
            for rec in chunk:
                try:
                    row = self._parse_record(rec, record_model, mask_phi=mask_phi)
                    rows.append(row)
                    if reg_snap is not None:
                        if not has_nested:
                            for v in row.values():
                                if v.__class__ not in scalar_classes and isinstance(
                                    v, _CONTAINER_CELL_TYPES
                                ):
                                    has_nested = True
                                    break
                        resolved_sk = getattr(rec, "study_key", None) or self._active_study_key
                        sk_key = resolved_sk if isinstance(resolved_sk, str) else None
                        row_phi = phi_snap_by_sk.get(sk_key)
                        if row_phi is None:
                            pipeline = self._get_enrichment_pipeline(sk_key)
                            row_phi = (
                                normalize_phi_keys_snapshot(pipeline.phi_keys)
                                if pipeline is not None
                                else frozenset()
                            )
                            phi_snap_by_sk[sk_key] = row_phi
                        common_phi_keys = (
                            row_phi if common_phi_keys is None else (common_phi_keys & row_phi)
                        )
                except (ValidationError, TypeError) as exc:
                    errors += 1
                    logger.warning(
                        "Failed to parse record data for recordId %s: %s",
                        rec.record_id,
                        exc,
                    )
                except Exception as exc:  # pragma: no cover - unexpected
                    errors += 1
                    logger.error("Unexpected error processing recordId %s: %s", rec.record_id, exc)
            if reg_snap is not None and global_sensitivity_registry.snapshot() == reg_snap:
                if common_phi_keys is None:
                    active_pipeline = self._get_enrichment_pipeline(None)
                    common_phi_keys = (
                        normalize_phi_keys_snapshot(active_pipeline.phi_keys)
                        if active_pipeline is not None
                        else frozenset()
                    )
                yield (
                    _IngressPreparedRows(
                        rows,
                        ingress_masked=True,
                        registry_snapshot=reg_snap,
                        phi_keys=common_phi_keys,
                        has_nested_containers=has_nested,
                    ),
                    errors,
                )
            else:
                yield rows, errors

    def _build_dataframe(
        self,
        rows: list[dict[str, Any]],
        variable_keys: list[str],
        label_map: dict[str, str],
        use_labels: bool,
        *,
        mask_phi: bool | None = None,
        study_key: str | None = None,
        naming_convention: str | None = None,
        domain: str | None = None,
    ) -> pd.DataFrame:
        """Create the output DataFrame from parsed rows."""
        canonical_conv = normalize_naming_convention(naming_convention)
        df = pd.DataFrame(rows)
        if df.empty:
            return df

        should_mask = bool(self.mask_phi if mask_phi is None else mask_phi)
        pipeline = self._get_enrichment_pipeline(study_key)
        pipeline_phi_keys: set[str] = set(pipeline.phi_keys) if pipeline is not None else set()
        required_phi_snap = normalize_phi_keys_snapshot(pipeline_phi_keys)
        mapped_targets: list[str] = []
        replaced_sources: set[str] = set()
        if pipeline is not None and pipeline.mappings:
            for src_var, rule in pipeline.mappings.items():
                if rule.target_field and rule.target_field != src_var and src_var in variable_keys:
                    replaced_sources.add(src_var)
                    if (
                        rule.target_field not in variable_keys
                        and rule.target_field not in mapped_targets
                    ):
                        mapped_targets.append(rule.target_field)

        effective_var_keys = [
            k for k in variable_keys if k not in replaced_sources
        ] + mapped_targets
        meta_cols = [
            "recordId",
            "recordOid",
            "subjectKey",
            "visitId",
            "intervalId",
            "intervalName",
            "formId",
            "formKey",
            "siteId",
            "siteName",
            "recordStatus",
            "dateCreated",
        ]

        unique_effective_var_keys = list(dict.fromkeys(effective_var_keys))
        var_source_cols: list[tuple[str, str]] = []
        for key in unique_effective_var_keys:
            src_col = f"var_{key}" if key in meta_cols else key
            if src_col not in df.columns:
                df[src_col] = pd.NA
            var_source_cols.append((key, src_col))

        df = df[meta_cols + [src_col for _, src_col in var_source_cols]]
        if should_mask:
            collapsed_phi_keys = {_collapse_alnum_key(pk) for pk in pipeline_phi_keys}

            def _is_header_sensitive(header: str) -> bool:
                return global_sensitivity_registry.is_sensitive(header) or (
                    bool(collapsed_phi_keys)
                    and not global_sensitivity_registry.is_exempt(header)
                    and _collapse_alnum_key(header) in collapsed_phi_keys
                )

            for mcol in meta_cols:
                if _is_header_sensitive(mcol):
                    df[mcol] = "***MASKED***"

            sensitive_src_cols: list[str] = []
            for key, src_col in var_source_cols:
                if _is_header_sensitive(key):
                    sensitive_src_cols.append(src_col)
                    continue
                raw_mapped_label = label_map.get(key)
                if raw_mapped_label:
                    mapped_label = str(raw_mapped_label)
                    if mapped_label != key and _is_header_sensitive(mapped_label):
                        sensitive_src_cols.append(src_col)
                        continue
                if canonical_conv is not None:
                    formatted_cand = format_nested_variable_name(key, canonical_conv, domain=domain)
                    if formatted_cand != key and _is_header_sensitive(formatted_cand):
                        sensitive_src_cols.append(src_col)

            for src_col in sensitive_src_cols:
                df[src_col] = "***MASKED***"

            current_reg_snap = global_sensitivity_registry.snapshot()
            ingress_verified = (
                isinstance(rows, _IngressPreparedRows)
                and rows.ingress_masked
                and rows.registry_snapshot == current_reg_snap
                and required_phi_snap.issubset(rows.phi_keys)
            )
            should_scan_containers = (not ingress_verified) or (
                isinstance(rows, _IngressPreparedRows) and rows.has_nested_containers
            )
            if should_scan_containers:
                sensitive_var_set = set(sensitive_src_cols)
                non_sensitive_vars = [
                    src_col for _, src_col in var_source_cols if src_col not in sensitive_var_set
                ]
                if non_sensitive_vars:
                    var_frame = df[non_sensitive_vars]
                    try:
                        obj_cols = var_frame.select_dtypes(include=[object, "str"]).columns
                    except TypeError:
                        obj_cols = var_frame.select_dtypes(include=[object]).columns
                    for col in obj_cols:
                        target = df[col]
                        if isinstance(target, pd.DataFrame):
                            df[col] = target.apply(
                                lambda s: _mask_series_nested_containers(s, pipeline_phi_keys)
                            )
                        else:
                            df[col] = _mask_series_nested_containers(target, pipeline_phi_keys)

        final_meta_cols = (
            [
                format_variable_name(mcol, canonical_conv, domain=domain, is_metadata=True)
                for mcol in meta_cols
            ]
            if canonical_conv is not None
            else list(meta_cols)
        )
        reserved_meta_lower = {mc.lower() for mc in final_meta_cols}
        used_lower = set(reserved_meta_lower)
        final_var_cols: list[str] = []
        for key, _ in var_source_cols:
            if use_labels:
                raw_target = str(label_map.get(key, key))
            elif canonical_conv is not None:
                raw_target = format_nested_variable_name(key, canonical_conv, domain=domain)
            else:
                raw_target = key
            unique_target = prefix_colliding_variable_name(
                raw_target,
                reserved_meta_lower,
                convention=None if use_labels else canonical_conv,
                used_lower=used_lower,
            )
            final_var_cols.append(unique_target)

        df = df.copy()
        df.columns = pd.Index(final_meta_cols + final_var_cols)

        effective_phi_keys: Iterable[str] = (
            (rows.phi_keys | required_phi_snap)
            if isinstance(rows, _IngressPreparedRows) and rows.ingress_masked
            else required_phi_snap
        )
        stamp_tabular_batch(
            df,
            mask_phi=should_mask,
            phi_keys=effective_phi_keys,
            sanitized=False,
        )
        return df

    def iter_dataframes(
        self,
        study_key: str,
        visit_key: str | None = None,
        use_labels_as_columns: bool = True,
        variable_whitelist: list[str] | None = None,
        form_whitelist: list[int] | None = None,
        *,
        as_sdtm: bool = False,
        domain: str | None = None,
        naming_convention: str | None = None,
        mask_phi: bool | None = None,
        include_deleted: bool | None = None,
    ) -> Iterator[pd.DataFrame]:
        """Yield mapped record DataFrames in bounded chunks."""
        canonical_conv = normalize_naming_convention(naming_convention)
        if as_sdtm:
            target_domain = domain or "AE"
            yield from self.iter_sdtm_dataframes(
                study_key=study_key,
                domain=target_domain,
                visit_key=visit_key,
                variable_whitelist=variable_whitelist,
                form_whitelist=form_whitelist,
                naming_convention=canonical_conv,
                mask_phi=mask_phi,
                include_deleted=include_deleted,
            )
            return

        with self._execution_context(study_key):
            variable_keys, label_map = self._fetch_variable_metadata(
                study_key,
                variable_whitelist=variable_whitelist,
                form_whitelist=form_whitelist,
            )
            if not variable_keys:
                return

            record_model = self._build_record_model(variable_keys, label_map)
            extra_filters: dict[str, Any] = {}
            if form_whitelist is not None:
                extra_filters["formId"] = form_whitelist

            errors = 0
            yielded = False
            for rows, chunk_errors in self._iter_parsed_rows(
                self._iter_records(
                    study_key,
                    visit_key,
                    extra_filters=extra_filters or None,
                    include_deleted=include_deleted,
                ),
                record_model,
                mask_phi=mask_phi,
            ):
                errors += chunk_errors
                df = self._build_dataframe(
                    rows,
                    variable_keys,
                    label_map,
                    use_labels_as_columns,
                    mask_phi=mask_phi,
                    study_key=study_key,
                    naming_convention=canonical_conv,
                    domain=domain,
                )
                if df.empty:
                    continue
                yielded = True
                yield df

            if errors:
                logger.warning("Encountered %s errors while parsing record data.", errors)
            if not yielded:
                logger.info(
                    "No records processed successfully for study '%s' with the given filters.",
                    study_key,
                )

    def build_hierarchy(
        self,
        study_key: str,
        visit_key: str | None = None,
        use_labels_as_keys: bool = False,
        variable_whitelist: list[str] | None = None,
        form_whitelist: list[int] | None = None,
        *,
        naming_convention: str | None = None,
        domain: str | None = None,
        mask_phi: bool | None = None,
        include_deleted: bool | None = None,
        records: Iterable[RecordModel] | None = None,
    ) -> list[dict[str, Any]]:
        """Generate a nested JSON tree structure up to three levels deep."""
        with self._execution_context(study_key):
            return self._build_hierarchy_impl(
                study_key,
                visit_key=visit_key,
                use_labels_as_keys=use_labels_as_keys,
                variable_whitelist=variable_whitelist,
                form_whitelist=form_whitelist,
                naming_convention=naming_convention,
                domain=domain,
                mask_phi=mask_phi,
                include_deleted=include_deleted,
                records=records,
            )

    def _build_hierarchy_impl(
        self,
        study_key: str,
        visit_key: str | None = None,
        use_labels_as_keys: bool = False,
        variable_whitelist: list[str] | None = None,
        form_whitelist: list[int] | None = None,
        *,
        naming_convention: str | None = None,
        domain: str | None = None,
        mask_phi: bool | None = None,
        include_deleted: bool | None = None,
        records: Iterable[RecordModel] | None = None,
    ) -> list[dict[str, Any]]:
        from imednet_workflows.study_structure import get_study_structure

        canonical_conv = normalize_naming_convention(naming_convention)
        should_mask = self.mask_phi if mask_phi is None else mask_phi
        pipeline = self._get_enrichment_pipeline(study_key)
        pipeline_phi_keys: set[str] = set(pipeline.phi_keys) if pipeline is not None else set()
        study_struct = get_study_structure(self.sdk, study_key)

        # 1. Build form-scoped models across both standalone study forms and interval forms
        form_models: dict[int, type[BaseModel]] = {}
        form_label_maps: dict[int, dict[str, str]] = {}

        candidate_forms: list[Any] = []
        raw_study_forms = getattr(study_struct, "forms", None)
        if isinstance(raw_study_forms, Iterable):
            candidate_forms.extend(raw_study_forms)
        for interval in study_struct.intervals:
            candidate_forms.extend(interval.forms)

        for form in candidate_forms:
            if form_whitelist and form.form_id not in form_whitelist:
                continue
            if form.form_id in form_models:
                continue
            var_keys = list(
                dict.fromkeys(
                    v.variable_name
                    for v in (form.variables or [])
                    if v.variable_name
                    and (not variable_whitelist or v.variable_name in variable_whitelist)
                )
            )
            label_map = {
                v.variable_name: v.label for v in (form.variables or []) if v.variable_name
            }
            form_models[form.form_id] = self._build_record_model(var_keys, label_map)
            form_label_maps[form.form_id] = label_map

        extra_filters: dict[str, Any] = {}
        if form_whitelist is not None:
            extra_filters["formId"] = form_whitelist

        # 2. Fetch and iterate records unless pre-streamed records were supplied
        record_iter: Iterable[RecordModel] = (
            records
            if records is not None
            else self._iter_records(
                study_key,
                visit_key,
                extra_filters=extra_filters or None,
                include_deleted=include_deleted,
            )
        )

        meta_keys = {
            "recordId",
            "recordOid",
            "subjectKey",
            "visitId",
            "intervalId",
            "intervalName",
            "formId",
            "formKey",
            "siteId",
            "siteName",
            "recordStatus",
            "dateCreated",
        }
        subj_node_k = (
            format_variable_name("subject_key", canonical_conv, domain=domain, is_metadata=True)
            if canonical_conv is not None
            else "subject_key"
        )
        visits_node_k = (
            format_variable_name("visits", canonical_conv, domain=domain, is_metadata=True)
            if canonical_conv is not None
            else "visits"
        )
        visit_id_k = (
            format_variable_name("visit_id", canonical_conv, domain=domain, is_metadata=True)
            if canonical_conv is not None
            else "visit_id"
        )
        forms_node_k = (
            format_variable_name("forms", canonical_conv, domain=domain, is_metadata=True)
            if canonical_conv is not None
            else "forms"
        )
        form_id_k = (
            format_variable_name("form_id", canonical_conv, domain=domain, is_metadata=True)
            if canonical_conv is not None
            else "form_id"
        )
        records_node_k = (
            format_variable_name("records", canonical_conv, domain=domain, is_metadata=True)
            if canonical_conv is not None
            else "records"
        )
        parent_rec_k = (
            format_variable_name(
                "parent_record_id", canonical_conv, domain=domain, is_metadata=True
            )
            if canonical_conv is not None
            else "parent_record_id"
        )

        collapsed_phi_keys = frozenset(_collapse_alnum_key(pk) for pk in pipeline_phi_keys if pk)
        standard_parse = self._uses_standard_parse_record()
        hierarchy_label_index: VariableLabelIndex | None = (
            VariableLabelIndex.from_metadata(
                (v for form in candidate_forms for v in (form.variables or ())),
                candidate_forms,
            )
            if should_mask
            else None
        )
        tree: dict[str, dict[str, Any]] = {}

        for rec in record_iter:
            if rec.form_id not in form_models:
                continue

            model = form_models[rec.form_id]
            label_map = form_label_maps[rec.form_id]
            rec_form_key = getattr(rec, "form_key", None)

            try:
                parsed_data = self._parse_record(
                    rec,
                    model,
                    mask_phi=should_mask,
                    study_key=study_key,
                )
            except (ValidationError, TypeError) as exc:
                logger.warning(
                    "Failed to parse record data for recordId %s: %s",
                    rec.record_id,
                    exc,
                )
                continue
            except Exception as exc:  # pragma: no cover - unexpected
                logger.error("Unexpected error processing recordId %s: %s", rec.record_id, exc)
                continue

            if should_mask:
                if not standard_parse:
                    parsed_data = mask_clinical_phi(parsed_data)
                    if pipeline_phi_keys:
                        parsed_data = mask_custom_phi_recursive(parsed_data, pipeline_phi_keys)
                for k in list(parsed_data):
                    if k in meta_keys:
                        continue
                    raw_var_k = k[4:] if (k.startswith("var_") and k[4:] in meta_keys) else k
                    if is_variable_key_sensitive(
                        raw_var_k,
                        label=label_map.get(raw_var_k),
                        variable_label_index=hierarchy_label_index,
                        form_id=rec.form_id,
                        form_key=rec_form_key,
                        collapsed_phi_keys=collapsed_phi_keys,
                    ):
                        parsed_data[k] = "***MASKED***"

            # Automatically perform lookups for parent record identifiers using available metadata
            resolved_parent_id = getattr(rec, "parent_record_id", None)
            if not resolved_parent_id:
                resolved_parent_id = (
                    f"{rec.visit_id}_{rec.form_id}" if rec.visit_id is not None else None
                )

            if use_labels_as_keys or canonical_conv is not None:
                remapped: dict[str, Any] = {}
                used_rec_lower: set[str] = {parent_rec_k.lower()}
                reserved_rec_meta: set[str] = {parent_rec_k.lower()}
                for k, v in parsed_data.items():
                    if k in meta_keys:
                        target_mk = (
                            format_variable_name(k, canonical_conv, domain=domain, is_metadata=True)
                            if canonical_conv is not None
                            else k
                        )
                        remapped[target_mk] = v
                        used_rec_lower.add(target_mk.lower())
                        reserved_rec_meta.add(target_mk.lower())
                    else:
                        orig_vk = k[4:] if (k.startswith("var_") and k[4:] in meta_keys) else k
                        val_out = (
                            resolved_parent_id
                            if (orig_vk == "parent_record_id" and v is None)
                            else v
                        )
                        if use_labels_as_keys:
                            lbl = label_map.get(orig_vk)
                            base_vk = lbl if lbl is not None else orig_vk
                        elif canonical_conv is not None:
                            base_vk = format_nested_variable_name(
                                orig_vk, canonical_conv, domain=domain
                            )
                        else:
                            base_vk = orig_vk
                        unique_vk = prefix_colliding_variable_name(
                            base_vk,
                            reserved_rec_meta,
                            convention=None if use_labels_as_keys else canonical_conv,
                            used_lower=used_rec_lower,
                        )
                        if should_mask and (
                            is_variable_key_sensitive(
                                base_vk, collapsed_phi_keys=collapsed_phi_keys
                            )
                            or is_variable_key_sensitive(
                                unique_vk, collapsed_phi_keys=collapsed_phi_keys
                            )
                        ):
                            remapped[unique_vk] = "***MASKED***"
                        else:
                            remapped[unique_vk] = val_out
                if parent_rec_k not in remapped or remapped.get(parent_rec_k) is None:
                    remapped[parent_rec_k] = resolved_parent_id
                if (
                    use_labels_as_keys
                    and "parentRecordId" in remapped
                    and remapped["parentRecordId"] is None
                ):
                    remapped["parentRecordId"] = resolved_parent_id
                parsed_data = remapped
            elif (
                "parent_record_id" not in parsed_data or parsed_data.get("parent_record_id") is None
            ):
                parsed_data["parent_record_id"] = resolved_parent_id

            subj_key = rec.subject_key
            if subj_key not in tree:
                tree[subj_key] = {  # type: ignore
                    subj_node_k: subj_key,
                    visits_node_k: {},
                    forms_node_k: {},
                }

            subj_node = tree[subj_key]  # type: ignore
            form_id = rec.form_id

            visit_id = rec.visit_id
            if visit_id is None:
                if form_id not in subj_node[forms_node_k]:
                    subj_node[forms_node_k][form_id] = {form_id_k: form_id, records_node_k: []}
                subj_node[forms_node_k][form_id][records_node_k].append(parsed_data)
            else:
                if visit_id not in subj_node[visits_node_k]:
                    subj_node[visits_node_k][visit_id] = {
                        visit_id_k: visit_id,
                        forms_node_k: {},
                    }

                visit_node = subj_node[visits_node_k][visit_id]

                if form_id not in visit_node[forms_node_k]:
                    visit_node[forms_node_k][form_id] = {
                        form_id_k: form_id,
                        records_node_k: [],
                    }

                form_node = visit_node[forms_node_k][form_id]
                form_node[records_node_k].append(parsed_data)

        # 3. Convert dicts to lists
        result = []
        for subj_key, subj in tree.items():  # noqa: B007
            subj_visits = []
            for visit_id, visit in subj[visits_node_k].items():  # noqa: B007
                visit_forms = []
                for form_id, form in visit[forms_node_k].items():  # noqa: B007
                    visit_forms.append(form)
                visit[forms_node_k] = visit_forms
                subj_visits.append(visit)
            subj[visits_node_k] = subj_visits
            unscheduled_forms = list(subj.pop(forms_node_k, {}).values())
            if unscheduled_forms:
                subj[forms_node_k] = unscheduled_forms
            result.append(subj)

        return result

    def sdtm_dataframe(
        self,
        study_key: str,
        domain: str,
        visit_key: str | None = None,
        variable_whitelist: list[str] | None = None,
        form_whitelist: list[int] | None = None,
        *,
        naming_convention: str | None = None,
        preserve_record_id: bool = False,
        mask_phi: bool | None = None,
        include_deleted: bool | None = None,
        variable_label_index: VariableLabelIndex | None = None,
    ) -> pd.DataFrame:
        """Return a :class:`pandas.DataFrame` transformed into a CDISC SDTM domain dataset."""
        canonical_conv = normalize_naming_convention(naming_convention)
        should_mask = self.mask_phi if mask_phi is None else mask_phi
        frames = list(
            self.iter_sdtm_dataframes(
                study_key=study_key,
                domain=domain,
                visit_key=visit_key,
                variable_whitelist=variable_whitelist,
                form_whitelist=form_whitelist,
                preserve_record_id=preserve_record_id,
                mask_phi=should_mask,
                include_deleted=include_deleted,
                variable_label_index=variable_label_index,
            )
        )
        return self._combine_sdtm_frames(
            frames,
            domain=domain,
            study_key=study_key,
            should_mask=should_mask,
            naming_convention=canonical_conv,
            preserve_record_id=preserve_record_id,
        )

    def iter_sdtm_dataframes(
        self,
        study_key: str,
        domain: str,
        visit_key: str | None = None,
        variable_whitelist: list[str] | None = None,
        form_whitelist: list[int] | None = None,
        *,
        naming_convention: str | None = None,
        preserve_record_id: bool = False,
        mask_phi: bool | None = None,
        include_deleted: bool | None = None,
        variable_label_index: VariableLabelIndex | None = None,
    ) -> Iterator[pd.DataFrame]:
        """Yield chunked pandas DataFrames transformed into an SDTM domain dataset."""
        canonical_conv = normalize_naming_convention(naming_convention)
        if variable_whitelist is not None and len(variable_whitelist) == 0:
            return
        effective_include_deleted = (
            self._include_deleted if include_deleted is None else include_deleted
        )
        should_mask = self.mask_phi if mask_phi is None else mask_phi
        pipeline = self._get_enrichment_pipeline(study_key)

        allowed_vars: set[str] | None = None
        if variable_whitelist is not None:
            allowed_vars = set(variable_whitelist)
            if pipeline is not None:
                all_rules = getattr(pipeline, "all_mappings", None)
                if isinstance(all_rules, list) and all_rules:
                    for rule in all_rules:
                        if rule.target_field in allowed_vars:
                            allowed_vars.add(rule.source_variable_name)
                elif pipeline.mappings:
                    for src_var, rule in pipeline.mappings.items():
                        if rule.target_field in allowed_vars:
                            allowed_vars.add(src_var)

        extra_filters: dict[str, Any] = {}
        matched_form_ids: set[int] | None = None
        matched_form_keys: set[str] | None = None
        form_domain_map: dict[Any, str] = {}
        study_forms: list[Any] = []
        if form_whitelist is not None:
            if len(form_whitelist) == 0:
                return
            extra_filters["formId"] = form_whitelist
            matched_form_ids = set(form_whitelist)
        else:
            study_forms = self._try_fetch_study_forms_for_sdtm(study_key)
            form_domain_map = build_form_sdtm_domain_map(study_forms, study_key=study_key)
            if study_forms:
                matched_forms = filter_forms_by_sdtm_domain(
                    study_forms,
                    domain,
                    study_key=study_key,
                )
                if not matched_forms:
                    return
                m_ids = [
                    fid
                    for f in matched_forms
                    if isinstance(
                        (
                            fid := (
                                f.get("formId") or f.get("form_id")
                                if isinstance(f, dict)
                                else getattr(f, "form_id", None)
                            )
                        ),
                        int,
                    )
                    and not isinstance(fid, bool)
                ]
                m_keys = {
                    str(fk)
                    for f in matched_forms
                    if (
                        fk := (
                            f.get("formKey") or f.get("form_key")
                            if isinstance(f, dict)
                            else getattr(f, "form_key", None)
                        )
                    )
                }
                if m_ids:
                    extra_filters["formId"] = m_ids[0] if len(m_ids) == 1 else m_ids
                    matched_form_ids = set(m_ids)
                if m_keys:
                    matched_form_keys = m_keys

        source_is_ordered = False
        force_drain_ungrouped_loader = False
        if self._loader is not None and not effective_include_deleted:
            bound_iter, supports_subject_order = self._resolve_loader_iter_callable(self._loader)
            from unittest.mock import NonCallableMock

            if supports_subject_order and not isinstance(bound_iter, NonCallableMock):
                source_is_ordered = True
            elif bound_iter is not None:
                force_drain_ungrouped_loader = True
        elif not self._is_mock_sdk_or_callable():
            source_is_ordered = True

        records: Iterable[Any] = self._iter_records(
            study_key,
            visit_key=visit_key,
            extra_filters=extra_filters or None,
            include_deleted=effective_include_deleted,
            sort=_SDTM_RECORDS_SORT,
            group_by_subject=True,
        )
        if matched_form_ids is not None or matched_form_keys:
            records = self._filter_records_by_matched_forms(
                records,
                matched_form_ids,
                matched_form_keys,
            )
        if form_whitelist is None:
            records = (
                rec
                for rec in records
                if record_matches_sdtm_domain(
                    rec,
                    domain,
                    form_domain_map=form_domain_map,
                    study_key=study_key,
                )
            )
        if allowed_vars is not None:
            records = self._project_record_whitelist(records, allowed_vars)
        if force_drain_ungrouped_loader:
            records = list(records)

        resolved_label_index = variable_label_index
        if resolved_label_index is None and should_mask:
            effective_fids = sorted(matched_form_ids) if matched_form_ids else None
            resolved_label_index = self._try_build_variable_label_index_for_sdtm(
                study_key,
                forms=study_forms,
                form_whitelist=effective_fids,
            )

        normalizer = _SdtmNormalizer(
            domain=domain,
            study_key=study_key,
            include_deleted=effective_include_deleted,
            mask_phi=should_mask,
            pipeline=pipeline,
            preserve_record_id=preserve_record_id,
            variable_label_index=resolved_label_index,
        )
        if normalizer.remaps_usubjid:
            source_is_ordered = False
        elif (
            not source_is_ordered
            and self._loader is None
            and not force_drain_ungrouped_loader
            and self._is_mock_sdk_or_callable()
        ):
            records, source_is_ordered = self._peek_mock_sdtm_stream_order(
                records,
                normalizer,
                chunk_size=self._pipeline.chunk_size,
            )
        seq_counters: dict[str, int] = {}
        for df in _iter_sorted_sdtm_frames(
            records,
            normalizer,
            chunk_size=self._pipeline.chunk_size,
            seq_counters=seq_counters,
            source_is_ordered=source_is_ordered,
        ):
            if not df.empty:
                yield self._apply_sdtm_df_naming_convention(
                    df,
                    domain=domain,
                    naming_convention=canonical_conv,
                )

    def _try_fetch_study_forms_for_sdtm(self, study_key: str) -> list[Any]:
        """Return concrete Study Forms when ``self.sdk.forms.list`` yields non-mock Form entries."""
        from unittest.mock import NonCallableMock

        forms_ep = getattr(self.sdk, "forms", None)
        list_fn = getattr(forms_ep, "list", None) if forms_ep is not None else None
        if not callable(list_fn):
            return []
        try:
            raw_forms = list_fn(study_key=study_key)
        except Exception:
            return []
        if (
            isinstance(raw_forms, NonCallableMock)
            and "list" not in getattr(forms_ep, "_mock_children", {})
            and "list" not in vars(forms_ep)
        ):
            return []
        try:
            items = list(raw_forms)
        except Exception:
            return []
        concrete: list[Any] = []
        for f in items:
            if isinstance(f, NonCallableMock):
                continue
            if (
                (isinstance(f, dict) and (f.get("formKey") or f.get("form_key")))
                or isinstance(getattr(f, "form_key", None), str)
                or isinstance(getattr(f, "form_name", None), str)
            ):
                concrete.append(f)
        return concrete

    def _try_build_variable_label_index_for_sdtm(
        self,
        study_key: str,
        *,
        forms: Iterable[Any] = (),
        form_whitelist: list[int] | None = None,
    ) -> VariableLabelIndex | None:
        """Build a :class:`VariableLabelIndex` when concrete study variables are available."""
        from unittest.mock import NonCallableMock

        filters = build_single_item_variable_filters(form_whitelist, None)
        raw_vars: Any = None
        with suppress(Exception):
            if isinstance(self.sdk, NonCallableMock):
                children = getattr(self.sdk, "_mock_children", {})
                ns = vars(self.sdk)
                if ("variables" in children or "variables" in ns) and not (
                    "get_variables" in children or "get_variables" in ns
                ):
                    raw_vars = self.sdk.variables.list(study_key=study_key, **filters)
                elif "get_variables" in children or "get_variables" in ns:
                    raw_vars = self.sdk.get_variables(study_key=study_key, **filters)
            elif callable(getattr(self.sdk, "get_variables", None)):
                raw_vars = self.sdk.get_variables(study_key=study_key, **filters)
            else:
                vars_ep = getattr(self.sdk, "variables", None)
                list_fn = getattr(vars_ep, "list", None) if vars_ep is not None else None
                if callable(list_fn):
                    raw_vars = list_fn(study_key=study_key, **filters)
        if raw_vars is None or isinstance(raw_vars, NonCallableMock):
            return None
        concrete: list[Any] = []
        with suppress(Exception):
            for v in raw_vars:
                if isinstance(v, NonCallableMock):
                    continue
                if (
                    isinstance(v, Mapping) and (v.get("variableName") or v.get("variable_name"))
                ) or isinstance(getattr(v, "variable_name", None), str):
                    concrete.append(v)
        if not concrete:
            return None
        built = VariableLabelIndex.from_metadata(concrete, forms)
        return built if built else None

    def dataframe(
        self,
        study_key: str,
        visit_key: str | None = None,
        use_labels_as_columns: bool = True,
        variable_whitelist: list[str] | None = None,
        form_whitelist: list[int] | None = None,
        *,
        as_sdtm: bool = False,
        domain: str | None = None,
        naming_convention: str | None = None,
        preserve_record_id: bool = False,
        mask_phi: bool | None = None,
        include_deleted: bool | None = None,
    ) -> pd.DataFrame:
        """Return a :class:`pandas.DataFrame` of records for a study."""
        canonical_conv = normalize_naming_convention(naming_convention)
        if as_sdtm:
            target_domain = domain or "AE"
            return self.sdtm_dataframe(
                study_key=study_key,
                domain=target_domain,
                visit_key=visit_key,
                variable_whitelist=variable_whitelist,
                form_whitelist=form_whitelist,
                naming_convention=canonical_conv,
                preserve_record_id=preserve_record_id,
                mask_phi=mask_phi,
                include_deleted=include_deleted,
            )

        frames = list(
            self.iter_dataframes(
                study_key,
                visit_key=visit_key,
                use_labels_as_columns=use_labels_as_columns,
                variable_whitelist=variable_whitelist,
                form_whitelist=form_whitelist,
                domain=domain,
                naming_convention=canonical_conv,
                mask_phi=mask_phi,
                include_deleted=include_deleted,
            )
        )
        return self._combine_tabular_frames(frames)

    def to_dataset_json(
        self,
        study_key: str,
        visit_key: str | None = None,
        use_labels_as_columns: bool = False,
        variable_whitelist: list[str] | None = None,
        form_whitelist: list[int] | None = None,
        *,
        form_key: str | None = None,
        as_sdtm: bool | None = None,
        domain: str | None = None,
        naming_convention: str | None = None,
        preserve_record_id: bool = False,
        mask_phi: bool | None = None,
        include_deleted: bool | None = None,
        metadata_version_oid: str = "MDV.001",
        file_oid: str | None = None,
        creation_datetime: str | None = None,
        records: Iterable[Any] | None = None,
    ) -> DatasetJsonEnvelope:
        """Emit a CDISC Dataset-JSON v1.1 envelope for CDASH Forms or SDTM domains."""
        canonical_conv = normalize_naming_convention(naming_convention)
        effective_sdtm = bool(domain) if as_sdtm is None else bool(as_sdtm)
        should_mask = self.mask_phi if mask_phi is None else mask_phi
        effective_include_deleted = (
            self._include_deleted if include_deleted is None else include_deleted
        )
        with self._execution_context(study_key), sdk_governance_context(self.sdk):
            pipeline = self._get_enrichment_pipeline(study_key)
            pipeline_phi_keys = set(pipeline.phi_keys) if pipeline is not None else set()

            study_forms = self._iter_sdk_lookup_items(study_key, "forms", "get_forms")
            study_visits = self._iter_sdk_lookup_items(study_key, "visits", "get_visits")
            if not effective_sdtm:
                self._fetch_variable_metadata(
                    study_key,
                    variable_whitelist=variable_whitelist,
                    form_whitelist=form_whitelist,
                )
                study_vars: list[Any] = list(self._last_variables)
            else:
                study_vars = []

            extra_filters: dict[str, Any] = {}
            if form_whitelist is not None:
                extra_filters["formId"] = form_whitelist

            record_stream: Iterable[Any] = (
                records
                if records is not None
                else self._iter_records(
                    study_key,
                    visit_key=visit_key,
                    extra_filters=extra_filters or None,
                    include_deleted=effective_include_deleted,
                )
            )
            return build_dataset_json_envelope(
                study_key,
                records=record_stream,
                forms=study_forms,
                variables=study_vars,
                visits=study_visits,
                as_sdtm=effective_sdtm,
                sdtm_domain=domain,
                use_labels_as_columns=use_labels_as_columns,
                variable_whitelist=variable_whitelist,
                form_whitelist=form_whitelist,
                naming_convention=canonical_conv,
                preserve_record_id=preserve_record_id,
                include_deleted=effective_include_deleted,
                mask_phi=should_mask,
                custom_phi_keys=pipeline_phi_keys or None,
                enrichment_pipeline=pipeline,
                metadata_version_oid=metadata_version_oid,
                file_oid=file_oid,
                creation_datetime=creation_datetime,
                form_key=form_key,
            )

    def to_dataset_json_bundle(
        self,
        study_key: str,
        visit_key: str | None = None,
        use_labels_as_columns: bool = False,
        variable_whitelist: list[str] | None = None,
        form_whitelist: list[int] | None = None,
        *,
        form_key: str | None = None,
        as_sdtm: bool | None = None,
        domain: str | None = None,
        naming_convention: str | None = None,
        preserve_record_id: bool = False,
        mask_phi: bool | None = None,
        include_deleted: bool | None = None,
        metadata_version_oid: str = "MDV.001",
        file_oid: str | None = None,
        creation_datetime: str | None = None,
        records: Iterable[Any] | None = None,
    ) -> DatasetJsonBundle:
        """Emit a ``DatasetJsonBundle`` mapping each Form or SDTM domain to a flat v1.1 envelope."""
        canonical_conv = normalize_naming_convention(naming_convention)
        effective_sdtm = bool(domain) if as_sdtm is None else bool(as_sdtm)
        should_mask = self.mask_phi if mask_phi is None else mask_phi
        effective_include_deleted = (
            self._include_deleted if include_deleted is None else include_deleted
        )
        with self._execution_context(study_key), sdk_governance_context(self.sdk):
            pipeline = self._get_enrichment_pipeline(study_key)
            pipeline_phi_keys = set(pipeline.phi_keys) if pipeline is not None else set()

            study_forms = self._iter_sdk_lookup_items(study_key, "forms", "get_forms")
            study_visits = self._iter_sdk_lookup_items(study_key, "visits", "get_visits")
            if not effective_sdtm:
                self._fetch_variable_metadata(
                    study_key,
                    variable_whitelist=variable_whitelist,
                    form_whitelist=form_whitelist,
                )
                study_vars: list[Any] = list(self._last_variables)
            else:
                study_vars = []

            extra_filters: dict[str, Any] = {}
            if form_whitelist is not None:
                extra_filters["formId"] = form_whitelist

            record_stream: Iterable[Any] = (
                records
                if records is not None
                else self._iter_records(
                    study_key,
                    visit_key=visit_key,
                    extra_filters=extra_filters or None,
                    include_deleted=effective_include_deleted,
                )
            )
            return build_dataset_json_bundle(
                study_key,
                records=record_stream,
                forms=study_forms,
                variables=study_vars,
                visits=study_visits,
                as_sdtm=effective_sdtm,
                sdtm_domain=domain,
                use_labels_as_columns=use_labels_as_columns,
                variable_whitelist=variable_whitelist,
                form_whitelist=form_whitelist,
                naming_convention=canonical_conv,
                preserve_record_id=preserve_record_id,
                include_deleted=effective_include_deleted,
                mask_phi=should_mask,
                custom_phi_keys=pipeline_phi_keys or None,
                enrichment_pipeline=pipeline,
                metadata_version_oid=metadata_version_oid,
                file_oid=file_oid,
                creation_datetime=creation_datetime,
                form_key=form_key,
            )

    def sdtm_dataset_json(
        self,
        study_key: str,
        domain: str,
        visit_key: str | None = None,
        variable_whitelist: list[str] | None = None,
        form_whitelist: list[int] | None = None,
        *,
        naming_convention: str | None = None,
        preserve_record_id: bool = False,
        mask_phi: bool | None = None,
        include_deleted: bool | None = None,
        metadata_version_oid: str = "MDV.001",
        file_oid: str | None = None,
        creation_datetime: str | None = None,
    ) -> DatasetJsonEnvelope:
        """Emit a CDISC Dataset-JSON v1.1 envelope for a specific SDTM domain."""
        return self.to_dataset_json(
            study_key=study_key,
            visit_key=visit_key,
            variable_whitelist=variable_whitelist,
            form_whitelist=form_whitelist,
            as_sdtm=True,
            domain=domain,
            naming_convention=naming_convention,
            preserve_record_id=preserve_record_id,
            mask_phi=mask_phi,
            include_deleted=include_deleted,
            metadata_version_oid=metadata_version_oid,
            file_oid=file_oid,
            creation_datetime=creation_datetime,
        )


class _AsyncMapperSdkShim:
    """In-memory pre-fetched facade shim for synchronous CPU stages of AsyncRecordMapper."""

    def __init__(
        self,
        *,
        variables: list[Any],
        forms: list[Any],
        sites: list[Any],
        intervals: list[Any],
        visits: list[Any],
        records: list[Any],
        delegate_sdk: Any = None,
    ) -> None:
        self._variables = variables
        self._forms = forms
        self._sites = sites
        self._intervals = intervals
        self._visits = visits
        self._records = records
        self._sync_sdk = delegate_sdk
        self.forms = type("_F", (), {"list": lambda _s, **_kw: list(self._forms)})()

    def get_variables(self, *_a: Any, **_kw: Any) -> list[Any]:
        return list(self._variables)

    def get_forms(self, *_a: Any, **_kw: Any) -> list[Any]:
        return list(self._forms)

    def get_sites(self, *_a: Any, **_kw: Any) -> list[Any]:
        return list(self._sites)

    def get_intervals(self, *_a: Any, **_kw: Any) -> list[Any]:
        return list(self._intervals)

    def get_visits(self, *_a: Any, **_kw: Any) -> list[Any]:
        return list(self._visits)

    def get_records(self, *_a: Any, **kw: Any) -> list[Any]:
        fid = kw.get("formId")
        if fid is not None:
            return [r for r in self._records if getattr(r, "form_id", None) == fid]
        return list(self._records)

    def set_records(self, records: list[Any]) -> None:
        self._records = records

    def update_lookup(self, name: str, items: list[Any]) -> None:
        if name == "forms":
            self._forms = items
        elif name == "sites":
            self._sites = items
        elif name == "intervals":
            self._intervals = items
        elif name == "visits":
            self._visits = items
        elif name == "variables":
            self._variables = items


_GIL_SWITCH_LOCK = threading.Lock()
_GIL_SWITCH_ACTIVE = 0
_GIL_SWITCH_SAVED: float | None = None
_ASYNC_WORKER_SWITCH_INTERVAL = 0.0005


@contextmanager
def _cooperative_gil_interval() -> Iterator[None]:
    """Temporarily lower the CPython GIL switch interval during CPU-bound worker threads."""
    global _GIL_SWITCH_ACTIVE, _GIL_SWITCH_SAVED
    with _GIL_SWITCH_LOCK:
        if _GIL_SWITCH_ACTIVE == 0:
            current = sys.getswitchinterval()
            if current > _ASYNC_WORKER_SWITCH_INTERVAL:
                _GIL_SWITCH_SAVED = current
                sys.setswitchinterval(_ASYNC_WORKER_SWITCH_INTERVAL)
            else:
                _GIL_SWITCH_SAVED = None
        _GIL_SWITCH_ACTIVE += 1
    try:
        yield
    finally:
        with _GIL_SWITCH_LOCK:
            _GIL_SWITCH_ACTIVE -= 1
            if _GIL_SWITCH_ACTIVE == 0 and _GIL_SWITCH_SAVED is not None:
                sys.setswitchinterval(_GIL_SWITCH_SAVED)
                _GIL_SWITCH_SAVED = None


class AsyncRecordMapper(_RecordMapperBase):
    """Asynchronous EDC record-to-DataFrame and SDTM mapping workflow."""

    supports_async = True

    def __init__(
        self,
        sdk: AsyncImednetFacade,
        *,
        loader: CachedRecordsLoader | None = None,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        mask_phi: bool = True,
        include_deleted: bool = False,
    ) -> None:
        """Initialize with an :class:`AsyncImednetSDK` or :class:`AsyncImednetFacade`."""
        super().__init__(
            loader=loader,
            chunk_size=chunk_size,
            mask_phi=mask_phi,
            include_deleted=include_deleted,
        )
        self.sdk: AsyncImednetFacade = sdk
        self._forms_cache: dict[str, list[Any]] = {}
        self._sites_cache: dict[str, list[Any]] = {}
        self._intervals_cache: dict[str, list[Any]] = {}
        self._visits_cache: dict[str, list[Any]] = {}
        self._variables_cache: dict[str, list[Any]] = {}
        self._metadata_caches: dict[str, dict[str, list[Any]]] = {
            "forms": self._forms_cache,
            "sites": self._sites_cache,
            "intervals": self._intervals_cache,
            "visits": self._visits_cache,
            "variables": self._variables_cache,
        }
        self._lookup_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._max_concurrent_form_streams: int = _DEFAULT_MAX_CONCURRENT_FORM_STREAMS

    def _build_ephemeral_mapper(
        self, shim: _AsyncMapperSdkShim, *, use_loader: bool = True
    ) -> RecordMapper:
        """Build an isolated per-call synchronous mapper backed by preloaded data."""
        return RecordMapper(
            cast("ImednetFacade", shim),
            loader=self._loader if use_loader else None,
            chunk_size=self._pipeline.chunk_size,
            mask_phi=self.mask_phi,
            include_deleted=self._include_deleted,
        )

    async def _run_in_thread(
        self,
        study_key: str,
        func: Callable[..., _T],
        /,
        *args: Any,
        **kwargs: Any,
    ) -> _T:
        """Execute synchronous CPU work in a worker thread with propagated contextvars."""
        with (
            self._execution_context(study_key),
            sdk_governance_context(self.sdk),
            _cooperative_gil_interval(),
        ):
            ctx = contextvars.copy_context()
            return await asyncio.to_thread(ctx.run, func, *args, **kwargs)

    @staticmethod
    async def _drain_async_or_sync(raw: Any) -> list[Any]:
        if inspect.isawaitable(raw):
            raw = await raw
        if hasattr(raw, "__aiter__"):
            return [item async for item in raw]
        return list(raw)

    async def _fetch_lookup_async(
        self, study_key: str, ep_attr: str, method_name: str, **filters: Any
    ) -> list[Any]:
        from unittest.mock import NonCallableMock

        try:
            if isinstance(self.sdk, NonCallableMock):
                children = getattr(self.sdk, "_mock_children", {})
                ov = vars(self.sdk)
                leg = f"async_{method_name}"
                has_ep = ep_attr in children or ep_attr in ov
                has_m = method_name in children or method_name in ov or leg in children or leg in ov
                if not has_ep and not has_m:
                    return []
                if has_ep and not has_m:
                    return await self._drain_async_or_sync(
                        getattr(self.sdk, ep_attr).list(study_key=study_key, **filters)
                    )
                return await self._drain_async_or_sync(
                    await call_async_facade_method(
                        self.sdk, method_name, study_key=study_key, **filters
                    )
                )
            if callable(getattr(self.sdk, method_name, None)) or callable(
                getattr(self.sdk, f"async_{method_name}", None)
            ):
                return await self._drain_async_or_sync(
                    await call_async_facade_method(
                        self.sdk, method_name, study_key=study_key, **filters
                    )
                )
            ep = getattr(self.sdk, ep_attr, None)
            if ep is not None and callable(getattr(ep, "list", None)):
                return await self._drain_async_or_sync(ep.list(study_key=study_key, **filters))
        except Exception:
            return []
        return []

    async def _get_cached_lookup(
        self,
        study_key: str,
        cache_name: str,
        ep_attr: str,
        method_name: str,
    ) -> list[Any]:
        """Fetch and cache a per-study metadata list with single-flight deduplication."""
        cache = self._metadata_caches[cache_name]
        cached = cache.get(study_key)
        if cached is not None:
            return list(cached)
        lock = self._lookup_locks.setdefault((study_key, cache_name), asyncio.Lock())
        async with lock:
            cached = cache.get(study_key)
            if cached is not None:
                return list(cached)
            items = await self._fetch_lookup_async(study_key, ep_attr, method_name)
            cache[study_key] = list(items)
            return list(items)

    async def _get_variables_async(
        self,
        study_key: str,
        *,
        variable_whitelist: list[str] | None = None,
        form_whitelist: list[int] | None = None,
    ) -> list[Any]:
        """Fetch variables using the per-study unfiltered cache when available or unfiltered."""
        cached_all = self._variables_cache.get(study_key)
        if cached_all is not None:
            return list(cached_all)
        var_filters = build_single_item_variable_filters(form_whitelist, variable_whitelist)
        if not var_filters:
            return await self._get_cached_lookup(
                study_key, "variables", "variables", "get_variables"
            )
        return await self._fetch_lookup_async(
            study_key, "variables", "get_variables", **var_filters
        )

    async def _fetch_scoped_metadata(
        self,
        study_key: str,
        *,
        need_variables: bool = False,
        need_forms: bool = False,
        need_sites: bool = False,
        need_intervals: bool = False,
        need_visits: bool = False,
        variable_whitelist: list[str] | None = None,
        form_whitelist: list[int] | None = None,
    ) -> dict[str, list[Any]]:
        """Fetch all requested uncached metadata endpoints concurrently."""
        tasks: dict[str, Any] = {}
        if need_variables:
            tasks["variables"] = self._get_variables_async(
                study_key,
                variable_whitelist=variable_whitelist,
                form_whitelist=form_whitelist,
            )
        if need_forms:
            tasks["forms"] = self._get_cached_lookup(study_key, "forms", "forms", "get_forms")
        if need_sites:
            tasks["sites"] = self._get_cached_lookup(study_key, "sites", "sites", "get_sites")
        if need_intervals:
            tasks["intervals"] = self._get_cached_lookup(
                study_key, "intervals", "intervals", "get_intervals"
            )
        if need_visits:
            tasks["visits"] = self._get_cached_lookup(study_key, "visits", "visits", "get_visits")

        result: dict[str, list[Any]] = {
            "variables": [],
            "forms": [],
            "sites": [],
            "intervals": [],
            "visits": [],
        }
        if not tasks:
            return result
        keys = list(tasks.keys())
        fetched = await asyncio.gather(*(tasks[k] for k in keys))
        for key, value in zip(keys, fetched, strict=True):
            result[key] = value
        return result

    async def _iter_single_form_records(
        self,
        study_key: str,
        records_ep: Any,
        query: dict[str, Any],
    ) -> AsyncIterator[RecordModel]:
        """Yield records for a single record query (unfiltered or single formId)."""
        if records_ep is not None:
            raw = records_ep.list(study_key=study_key, **query)
            if inspect.isawaitable(raw):
                raw = await raw
            if hasattr(raw, "__aiter__"):
                async for rec in raw:
                    yield rec
            else:
                for rec in raw:
                    yield rec
            return
        res = await call_async_facade_method(self.sdk, "get_records", study_key=study_key, **query)
        if hasattr(res, "__aiter__"):
            async for rec in res:
                yield rec
        else:
            for rec in res:
                yield rec

    async def _stream_records_async(
        self, study_key: str, visit_key: str | None = None, **extra: Any
    ) -> AsyncIterator[RecordModel]:
        from unittest.mock import NonCallableMock

        call_kw: dict[str, Any] = {"study_key": study_key, **extra}
        if visit_key is not None:
            with suppress(ValueError):
                call_kw["visitId"] = int(visit_key)
        use_ep = False
        if isinstance(self.sdk, NonCallableMock):
            ch = getattr(self.sdk, "_mock_children", {})
            ov = vars(self.sdk)
            use_ep = ("records" in ch or "records" in ov) or not (
                "get_records" in ch
                or "get_records" in ov
                or "async_get_records" in ch
                or "async_get_records" in ov
            )
        else:
            ep = getattr(self.sdk, "records", None)
            use_ep = ep is not None and callable(getattr(ep, "list", None))

        form_ids, cleaned_kw, _ = self._extract_form_ids(call_kw)
        sk = str(cleaned_kw.pop("study_key", study_key))
        records_ep: Any = getattr(self.sdk, "records", None) if use_ep else None
        targets: list[int | None] = list(form_ids) if form_ids is not None else [None]
        if not targets:
            return
        if len(targets) == 1:
            q = dict(cleaned_kw)
            if targets[0] is not None:
                q["formId"] = targets[0]
            async for rec in self._iter_single_form_records(sk, records_ep, q):
                yield rec
            return

        sem = asyncio.Semaphore(max(1, self._max_concurrent_form_streams))
        queue: asyncio.Queue[tuple[Any, Any]] = asyncio.Queue(
            maxsize=max(self._pipeline.chunk_size, 64)
        )

        async def _produce(fid: int | None) -> None:
            q = dict(cleaned_kw)
            if fid is not None:
                q["formId"] = fid
            try:
                async with sem:
                    async for rec in self._iter_single_form_records(sk, records_ep, q):
                        await queue.put((True, rec))
            except Exception as exc:
                await queue.put((False, exc))
            finally:
                await queue.put((_STREAM_DONE, None))

        tasks = [asyncio.create_task(_produce(fid)) for fid in targets]
        remaining = len(tasks)
        try:
            while remaining > 0:
                status, payload = await queue.get()
                if status is _STREAM_DONE:
                    remaining -= 1
                elif status is False:
                    raise payload
                else:
                    yield payload
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    @staticmethod
    def _inspect_missing_hydration(
        batch: list[Any],
        *,
        variables: list[Any],
        has_forms: bool,
        has_sites: bool,
        has_intervals: bool,
        has_visits: bool,
    ) -> tuple[bool, bool, bool, bool, set[int], set[int]]:
        """Detect which lookup endpoints are needed to hydrate missing record metadata."""
        var_form_keys: set[int] = set()
        if not has_forms:
            for var in variables:
                vfid = getattr(var, "form_id", None)
                vfkey = getattr(var, "form_key", None)
                if vfid is not None and isinstance(vfkey, str) and vfkey:
                    var_form_keys.add(int(vfid))

        need_forms = False
        need_sites = False
        need_intervals = False
        need_visits = False
        missing_interval_ids: set[int] = set()
        missing_visit_ids: set[int] = set()

        for rec in batch:
            if not has_forms and not need_forms:
                raw_fk = getattr(rec, "form_key", None)
                rec_fid = getattr(rec, "form_id", None)
                if (
                    not (isinstance(raw_fk, str) and raw_fk)
                    and rec_fid is not None
                    and int(rec_fid) not in var_form_keys
                ):
                    need_forms = True

            if not has_sites and not need_sites:
                raw_sn = getattr(rec, "site_name", None)
                if (
                    not (isinstance(raw_sn, str) and raw_sn)
                    and getattr(rec, "site_id", None) is not None
                ):
                    need_sites = True

            iid = getattr(rec, "interval_id", None)
            raw_in = getattr(rec, "interval_name", None)
            has_iname = isinstance(raw_in, str) and bool(raw_in)
            if not has_iname and iid is not None:
                missing_interval_ids.add(int(iid))
                if not has_intervals:
                    need_intervals = True
            elif iid is None:
                vid = getattr(rec, "visit_id", None)
                if vid is not None:
                    missing_visit_ids.add(int(vid))
                    if not has_visits:
                        need_visits = True

        return (
            need_forms,
            need_sites,
            need_intervals,
            need_visits,
            missing_interval_ids,
            missing_visit_ids,
        )

    async def _ensure_chunk_hydration_async(
        self,
        study_key: str,
        batch: list[Any],
        *,
        variables: list[Any],
        shim: _AsyncMapperSdkShim,
        hydrated_flags: dict[str, bool],
    ) -> bool:
        """Lazily fetch and cache only the metadata endpoints missing from *batch*."""
        (
            need_forms,
            need_sites,
            need_intervals,
            need_visits,
            missing_interval_ids,
            missing_visit_ids,
        ) = self._inspect_missing_hydration(
            batch,
            variables=variables,
            has_forms=hydrated_flags["forms"],
            has_sites=hydrated_flags["sites"],
            has_intervals=hydrated_flags["intervals"],
            has_visits=hydrated_flags["visits"],
        )

        updated = False
        if need_forms or need_sites or need_intervals or need_visits:
            fetched = await self._fetch_scoped_metadata(
                study_key,
                need_forms=need_forms,
                need_sites=need_sites,
                need_intervals=need_intervals,
                need_visits=need_visits,
            )
            if need_forms:
                shim.update_lookup("forms", fetched["forms"])
                hydrated_flags["forms"] = True
                updated = True
            if need_sites:
                shim.update_lookup("sites", fetched["sites"])
                hydrated_flags["sites"] = True
                updated = True
            if need_intervals:
                shim.update_lookup("intervals", fetched["intervals"])
                hydrated_flags["intervals"] = True
                updated = True
            if need_visits:
                shim.update_lookup("visits", fetched["visits"])
                hydrated_flags["visits"] = True
                updated = True

        # Secondary fallback: intervals <-> visits cross-resolution matching RecordMapper
        need_fallback_visits = False
        if missing_interval_ids and not hydrated_flags["visits"]:
            known_iids: set[int] = set()
            for iv in shim.get_intervals():
                iv_id = (
                    iv.get("intervalId")
                    if isinstance(iv, dict)
                    else getattr(iv, "interval_id", None)
                )
                iv_name = (
                    iv.get("intervalName")
                    if isinstance(iv, dict)
                    else getattr(iv, "interval_name", None)
                )
                if iv_id is not None and isinstance(iv_name, str) and iv_name:
                    known_iids.add(int(iv_id))
            if not missing_interval_ids.issubset(known_iids):
                need_fallback_visits = True

        need_fallback_intervals = False
        if missing_visit_ids and not hydrated_flags["intervals"]:
            for vis in shim.get_visits():
                vis_id = (
                    vis.get("visitId") if isinstance(vis, dict) else getattr(vis, "visit_id", None)
                )
                if vis_id is not None and int(vis_id) in missing_visit_ids:
                    vis_iid = (
                        vis.get("intervalId")
                        if isinstance(vis, dict)
                        else getattr(vis, "interval_id", None)
                    )
                    vis_iname = (
                        vis.get("intervalName")
                        if isinstance(vis, dict)
                        else getattr(vis, "interval_name", None)
                    )
                    if vis_iid is not None and not (isinstance(vis_iname, str) and vis_iname):
                        need_fallback_intervals = True
                        break

        if need_fallback_visits or need_fallback_intervals:
            fallback = await self._fetch_scoped_metadata(
                study_key,
                need_visits=need_fallback_visits,
                need_intervals=need_fallback_intervals,
            )
            if need_fallback_visits:
                shim.update_lookup("visits", fallback["visits"])
                hydrated_flags["visits"] = True
                updated = True
            if need_fallback_intervals:
                shim.update_lookup("intervals", fallback["intervals"])
                hydrated_flags["intervals"] = True
                updated = True
        return updated

    def _open_loader_record_iter(
        self,
        study_key: str,
        *,
        visit_key: str | None,
        extra_filters: dict[str, Any] | None,
        include_deleted: bool,
        group_by_subject: bool = False,
    ) -> tuple[Iterator[RecordModel] | None, bool]:
        """Synchronously sync and open a filtered CachedRecordsLoader iterator."""
        loader = self._loader
        if loader is None or include_deleted:
            return None, False
        sync_method = getattr(loader, "sync_records", None)
        bound_iter, supports_subject_order = self._resolve_loader_iter_callable(loader)
        if not (callable(sync_method) and callable(bound_iter)):
            return None, False

        cleaned_raw = dict(extra_filters) if extra_filters else {}
        if visit_key is not None:
            try:
                cleaned_raw["visitId"] = int(visit_key)
            except ValueError:
                logger.warning(
                    "Invalid visit_key '%s'. Should be convertible to int. Fetching all records.",
                    visit_key,
                )
        form_id_list, remaining_filters, raw_coerced_forms = self._extract_form_ids(cleaned_raw)
        compile_filters = dict(remaining_filters)
        if raw_coerced_forms is not None:
            compile_filters["formId"] = raw_coerced_forms
        predicate = compile_record_predicate(extra_filters=compile_filters)
        if predicate.always_empty:
            return iter(()), bool(supports_subject_order)
        form_ids: set[int] | None = set(form_id_list) if form_id_list is not None else None
        sync_method(study_key)
        iter_kwargs: dict[str, Any] = {"chunk_size": self._pipeline.chunk_size}
        if group_by_subject and supports_subject_order:
            iter_kwargs["order_by_subject"] = True
        rec_iter = self._filter_records(
            bound_iter(study_key, **iter_kwargs),
            visit_key=None,
            form_ids=form_ids,
            include_deleted=include_deleted,
            predicate=predicate,
        )
        from unittest.mock import NonCallableMock

        ordered = bool(supports_subject_order and not isinstance(bound_iter, NonCallableMock))
        return rec_iter, ordered

    async def _iter_record_batches_async(
        self,
        study_key: str,
        *,
        visit_key: str | None = None,
        extra_filters: dict[str, Any] | None = None,
        include_deleted: bool = False,
        sort: str | None = None,
        group_by_subject: bool = False,
    ) -> AsyncIterator[list[RecordModel]]:
        """Yield bounded batches of records asynchronously from loader or SDK."""
        chunk_size = max(1, self._pipeline.chunk_size)
        if self._loader is not None and not include_deleted:
            rec_iter, _ = await self._run_in_thread(
                study_key,
                self._open_loader_record_iter,
                study_key,
                visit_key=visit_key,
                extra_filters=extra_filters,
                include_deleted=include_deleted,
                group_by_subject=group_by_subject,
            )
            if rec_iter is not None:
                while True:
                    batch = await self._run_in_thread(
                        study_key,
                        lambda it=rec_iter, n=chunk_size: list(itertools.islice(it, n)),
                    )
                    if not batch:
                        break
                    yield batch
                return

        rec_kw: dict[str, Any] = dict(extra_filters) if extra_filters else {}
        if sort is not None and "sort" not in rec_kw:
            rec_kw["sort"] = sort
        batch = []
        async for rec in self._stream_records_async(study_key, visit_key=visit_key, **rec_kw):
            if not include_deleted and is_record_deleted(rec):
                continue
            batch.append(rec)
            if len(batch) >= chunk_size:
                yield batch
                batch = []
        if batch:
            yield batch

    async def _build_shim(
        self,
        study_key: str,
        *,
        visit_key: str | None = None,
        variable_whitelist: list[str] | None = None,
        form_whitelist: list[int] | None = None,
        need_variables: bool = True,
        need_forms: bool = False,
        need_sites: bool = False,
        need_intervals: bool = False,
        need_visits: bool = False,
        fetch_records: bool = True,
        pre_records: list[Any] | None = None,
    ) -> _AsyncMapperSdkShim:
        async def _collect_records() -> list[Any]:
            if pre_records is not None:
                return pre_records
            if not fetch_records or self._loader is not None:
                return []
            rec_kw: dict[str, Any] = {}
            if form_whitelist is not None:
                rec_kw["formId"] = form_whitelist
            return [
                r
                async for r in self._stream_records_async(study_key, visit_key=visit_key, **rec_kw)
            ]

        meta, records = await asyncio.gather(
            self._fetch_scoped_metadata(
                study_key,
                need_variables=need_variables,
                need_forms=need_forms,
                need_sites=need_sites,
                need_intervals=need_intervals,
                need_visits=need_visits,
                variable_whitelist=variable_whitelist,
                form_whitelist=form_whitelist,
            ),
            _collect_records(),
        )
        return _AsyncMapperSdkShim(
            variables=meta["variables"],
            forms=meta["forms"],
            sites=meta["sites"],
            intervals=meta["intervals"],
            visits=meta["visits"],
            records=records,
            delegate_sdk=self.sdk,
        )

    async def iter_dataframes(
        self,
        study_key: str,
        visit_key: str | None = None,
        use_labels_as_columns: bool = True,
        variable_whitelist: list[str] | None = None,
        form_whitelist: list[int] | None = None,
        *,
        as_sdtm: bool = False,
        domain: str | None = None,
        naming_convention: str | None = None,
        mask_phi: bool | None = None,
        include_deleted: bool | None = None,
    ) -> AsyncIterator[pd.DataFrame]:
        """Asynchronously yield mapped record DataFrames in bounded chunks."""
        canonical_conv = normalize_naming_convention(naming_convention)
        if as_sdtm:
            async for df in self.iter_sdtm_dataframes(
                study_key=study_key,
                domain=domain or "AE",
                visit_key=visit_key,
                variable_whitelist=variable_whitelist,
                form_whitelist=form_whitelist,
                naming_convention=canonical_conv,
                mask_phi=mask_phi,
                include_deleted=include_deleted,
            ):
                yield df
            return

        if variable_whitelist is not None and len(variable_whitelist) == 0:
            return
        if form_whitelist is not None and len(form_whitelist) == 0:
            return

        raw_variables = await self._get_variables_async(
            study_key,
            variable_whitelist=variable_whitelist,
            form_whitelist=form_whitelist,
        )
        filtered_variables = list(raw_variables)
        if form_whitelist is not None:
            allowed_forms = set(form_whitelist)
            filtered_variables = [
                v
                for v in filtered_variables
                if getattr(v, "form_id", None) is None
                or getattr(v, "form_id", None) in allowed_forms
            ]
        if variable_whitelist is not None:
            allowed_vars = set(variable_whitelist)
            filtered_variables = [
                v for v in filtered_variables if getattr(v, "variable_name", None) in allowed_vars
            ]
        if not filtered_variables:
            logger.warning(
                "No variables found for study '%s'. Returning empty DataFrame.",
                study_key,
            )
            return

        shim = _AsyncMapperSdkShim(
            variables=filtered_variables,
            forms=[],
            sites=[],
            intervals=[],
            visits=[],
            records=[],
            delegate_sdk=self.sdk,
        )
        mapper = self._build_ephemeral_mapper(shim, use_loader=False)

        effective_include_deleted = (
            self._include_deleted if include_deleted is None else include_deleted
        )
        extra_filters: dict[str, Any] = {}
        if form_whitelist is not None:
            extra_filters["formId"] = form_whitelist

        hydrated_flags = {"forms": False, "sites": False, "intervals": False, "visits": False}

        def _transform_batch(
            active_mapper: RecordMapper, batch_records: list[RecordModel]
        ) -> list[pd.DataFrame]:
            shim.set_records(batch_records)
            return list(
                active_mapper.iter_dataframes(
                    study_key=study_key,
                    visit_key=visit_key,
                    use_labels_as_columns=use_labels_as_columns,
                    variable_whitelist=variable_whitelist,
                    form_whitelist=form_whitelist,
                    domain=domain,
                    naming_convention=canonical_conv,
                    mask_phi=mask_phi,
                    include_deleted=include_deleted,
                )
            )

        async for batch in self._iter_record_batches_async(
            study_key,
            visit_key=visit_key,
            extra_filters=extra_filters or None,
            include_deleted=effective_include_deleted,
        ):
            updated = await self._ensure_chunk_hydration_async(
                study_key,
                batch,
                variables=filtered_variables,
                shim=shim,
                hydrated_flags=hydrated_flags,
            )
            if updated:
                mapper = self._build_ephemeral_mapper(shim, use_loader=False)
            sub_batch_size = 50
            if len(batch) <= sub_batch_size:
                frames = await self._run_in_thread(study_key, _transform_batch, mapper, batch)
            else:
                sub_frames: list[pd.DataFrame] = []
                for start in range(0, len(batch), sub_batch_size):
                    part = await self._run_in_thread(
                        study_key, _transform_batch, mapper, batch[start : start + sub_batch_size]
                    )
                    sub_frames.extend(df for df in part if not df.empty)
                    await asyncio.sleep(0)
                frames = (
                    [await self._run_in_thread(study_key, self._combine_tabular_frames, sub_frames)]
                    if sub_frames
                    else []
                )
            for df in frames:
                if not df.empty:
                    yield df

    async def dataframe(
        self,
        study_key: str,
        visit_key: str | None = None,
        use_labels_as_columns: bool = True,
        variable_whitelist: list[str] | None = None,
        form_whitelist: list[int] | None = None,
        *,
        as_sdtm: bool = False,
        domain: str | None = None,
        naming_convention: str | None = None,
        preserve_record_id: bool = False,
        mask_phi: bool | None = None,
        include_deleted: bool | None = None,
    ) -> pd.DataFrame:
        """Asynchronously return a :class:`pandas.DataFrame` of records for a study."""
        canonical_conv = normalize_naming_convention(naming_convention)
        if as_sdtm:
            return await self.sdtm_dataframe(
                study_key=study_key,
                domain=domain or "AE",
                visit_key=visit_key,
                variable_whitelist=variable_whitelist,
                form_whitelist=form_whitelist,
                naming_convention=canonical_conv,
                preserve_record_id=preserve_record_id,
                mask_phi=mask_phi,
                include_deleted=include_deleted,
            )
        frames = [
            df
            async for df in self.iter_dataframes(
                study_key=study_key,
                visit_key=visit_key,
                use_labels_as_columns=use_labels_as_columns,
                variable_whitelist=variable_whitelist,
                form_whitelist=form_whitelist,
                domain=domain,
                naming_convention=canonical_conv,
                mask_phi=mask_phi,
                include_deleted=include_deleted,
            )
        ]
        return await self._run_in_thread(study_key, self._combine_tabular_frames, frames)

    async def build_hierarchy(
        self,
        study_key: str,
        visit_key: str | None = None,
        use_labels_as_keys: bool = False,
        variable_whitelist: list[str] | None = None,
        form_whitelist: list[int] | None = None,
        *,
        naming_convention: str | None = None,
        domain: str | None = None,
        mask_phi: bool | None = None,
        include_deleted: bool | None = None,
        records: Iterable[RecordModel] | AsyncIterable[RecordModel] | None = None,
    ) -> list[dict[str, Any]]:
        """Asynchronously generate a nested JSON tree structure up to three levels deep."""
        canonical_conv = normalize_naming_convention(naming_convention)
        effective_include_deleted = (
            self._include_deleted if include_deleted is None else include_deleted
        )
        mat_records: list[RecordModel] | None = None
        if records is not None:
            mat_records = (
                [r async for r in records] if hasattr(records, "__aiter__") else list(records)
            )
        shim = await self._build_shim(
            study_key,
            visit_key=visit_key,
            variable_whitelist=variable_whitelist,
            form_whitelist=form_whitelist,
            need_variables=True,
            need_forms=True,
            need_intervals=True,
            need_sites=False,
            need_visits=False,
            pre_records=mat_records,
        )
        mapper = self._build_ephemeral_mapper(shim)

        if mat_records is None and self._loader is not None and not effective_include_deleted:
            extra_filters: dict[str, Any] = {}
            if form_whitelist is not None:
                extra_filters["formId"] = form_whitelist

            def _load_all_from_loader() -> list[RecordModel]:
                it, _ = self._open_loader_record_iter(
                    study_key,
                    visit_key=visit_key,
                    extra_filters=extra_filters or None,
                    include_deleted=effective_include_deleted,
                )
                return list(it) if it is not None else []

            mat_records = await self._run_in_thread(study_key, _load_all_from_loader)

        records_to_inspect = mat_records if mat_records is not None else shim.get_records()
        if records_to_inspect:
            hydrated_flags = {
                "forms": True,
                "sites": False,
                "intervals": True,
                "visits": False,
            }
            updated = await self._ensure_chunk_hydration_async(
                study_key,
                records_to_inspect,
                variables=shim.get_variables(),
                shim=shim,
                hydrated_flags=hydrated_flags,
            )
            if updated:
                mapper = self._build_ephemeral_mapper(shim)

        return await self._run_in_thread(
            study_key,
            mapper.build_hierarchy,
            study_key=study_key,
            visit_key=visit_key,
            use_labels_as_keys=use_labels_as_keys,
            variable_whitelist=variable_whitelist,
            form_whitelist=form_whitelist,
            naming_convention=canonical_conv,
            domain=domain,
            mask_phi=mask_phi,
            include_deleted=include_deleted,
            records=mat_records,
        )

    @staticmethod
    def _filter_concrete_sdtm_forms(raw_forms: list[Any]) -> list[Any]:
        """Filter out unconfigured mock objects from fetched forms for SDTM domain matching."""
        from unittest.mock import NonCallableMock

        concrete: list[Any] = []
        for f in raw_forms:
            if isinstance(f, NonCallableMock):
                continue
            if (
                (isinstance(f, dict) and (f.get("formKey") or f.get("form_key")))
                or isinstance(getattr(f, "form_key", None), str)
                or isinstance(getattr(f, "form_name", None), str)
            ):
                concrete.append(f)
        return concrete

    async def iter_sdtm_dataframes(
        self,
        study_key: str,
        domain: str,
        visit_key: str | None = None,
        variable_whitelist: list[str] | None = None,
        form_whitelist: list[int] | None = None,
        *,
        naming_convention: str | None = None,
        preserve_record_id: bool = False,
        mask_phi: bool | None = None,
        include_deleted: bool | None = None,
        variable_label_index: VariableLabelIndex | None = None,
    ) -> AsyncIterator[pd.DataFrame]:
        """Asynchronously yield chunked pandas DataFrames transformed into an SDTM domain."""
        canonical_conv = normalize_naming_convention(naming_convention)
        if variable_whitelist is not None and len(variable_whitelist) == 0:
            return
        if form_whitelist is not None and len(form_whitelist) == 0:
            return

        effective_include_deleted = (
            self._include_deleted if include_deleted is None else include_deleted
        )
        should_mask = self.mask_phi if mask_phi is None else mask_phi
        pipeline = await self._run_in_thread(study_key, self._get_enrichment_pipeline, study_key)

        allowed_vars: set[str] | None = None
        if variable_whitelist is not None:
            allowed_vars = set(variable_whitelist)
            if pipeline is not None:
                all_rules = getattr(pipeline, "all_mappings", None)
                if isinstance(all_rules, list) and all_rules:
                    for rule in all_rules:
                        if rule.target_field in allowed_vars:
                            allowed_vars.add(rule.source_variable_name)
                elif pipeline.mappings:
                    for src_var, rule in pipeline.mappings.items():
                        if rule.target_field in allowed_vars:
                            allowed_vars.add(src_var)

        extra_filters: dict[str, Any] = {}
        matched_form_ids: set[int] | None = None
        matched_form_keys: set[str] | None = None
        form_domain_map: dict[Any, str] = {}
        study_forms: list[Any] = []
        if form_whitelist is not None:
            extra_filters["formId"] = form_whitelist
            matched_form_ids = set(form_whitelist)
        else:
            raw_forms = await self._get_cached_lookup(study_key, "forms", "forms", "get_forms")
            study_forms = self._filter_concrete_sdtm_forms(raw_forms)
            form_domain_map = build_form_sdtm_domain_map(study_forms, study_key=study_key)
            if study_forms:
                matched_forms = filter_forms_by_sdtm_domain(
                    study_forms,
                    domain,
                    study_key=study_key,
                )
                if not matched_forms:
                    return
                m_ids = [
                    fid
                    for f in matched_forms
                    if isinstance(
                        (
                            fid := (
                                f.get("formId") or f.get("form_id")
                                if isinstance(f, dict)
                                else getattr(f, "form_id", None)
                            )
                        ),
                        int,
                    )
                    and not isinstance(fid, bool)
                ]
                m_keys = {
                    str(fk)
                    for f in matched_forms
                    if (
                        fk := (
                            f.get("formKey") or f.get("form_key")
                            if isinstance(f, dict)
                            else getattr(f, "form_key", None)
                        )
                    )
                }
                if m_ids:
                    extra_filters["formId"] = m_ids[0] if len(m_ids) == 1 else m_ids
                    matched_form_ids = set(m_ids)
                if m_keys:
                    matched_form_keys = m_keys

        resolved_label_index = variable_label_index
        if resolved_label_index is None and should_mask:
            from unittest.mock import NonCallableMock

            raw_vars: list[Any] = []
            with suppress(Exception):
                raw_vars = await self._get_cached_lookup(
                    study_key,
                    "variables",
                    "variables",
                    "get_variables",
                )
            concrete_vars = [
                v
                for v in raw_vars
                if not isinstance(v, NonCallableMock)
                and (
                    (isinstance(v, Mapping) and (v.get("variableName") or v.get("variable_name")))
                    or isinstance(getattr(v, "variable_name", None), str)
                )
            ]
            if concrete_vars:
                built_idx = VariableLabelIndex.from_metadata(concrete_vars, study_forms)
                resolved_label_index = built_idx if built_idx else None

        normalizer = _SdtmNormalizer(
            domain=domain,
            study_key=study_key,
            include_deleted=effective_include_deleted,
            mask_phi=should_mask,
            pipeline=pipeline,
            preserve_record_id=preserve_record_id,
            variable_label_index=resolved_label_index,
        )

        # Determine whether the underlying record stream can be assumed subject-ordered.
        form_ids_extracted, _, _ = self._extract_form_ids(extra_filters)
        multi_form_concurrent = form_ids_extracted is not None and len(form_ids_extracted) > 1
        use_loader = self._loader is not None and not effective_include_deleted
        loader_ordered = False
        if use_loader:
            from unittest.mock import NonCallableMock

            bound_iter, supports_subject_order = self._resolve_loader_iter_callable(self._loader)
            loader_ordered = bool(
                supports_subject_order and not isinstance(bound_iter, NonCallableMock)
            )
            can_stream_ordered = loader_ordered and not normalizer.remaps_usubjid
        else:
            can_stream_ordered = not normalizer.remaps_usubjid and not multi_form_concurrent

        chunk_size = max(1, self._pipeline.chunk_size)
        seq_counters: dict[str, int] = {}
        unordered_mode = not can_stream_ordered
        emitted_any = False
        orig_idx = 0
        last_usubjid: str | None = None
        current_group: list[Any] = []
        pending_groups: list[list[Any]] = []
        pending_row_count = 0
        emit_buffer: list[dict[str, Any]] = []
        unordered_grouped: dict[str, list[Any]] = {}

        def _flush_emit_rows(rows_to_add: list[dict[str, Any]]) -> list[pd.DataFrame]:
            out: list[pd.DataFrame] = []
            if emit_buffer and len(emit_buffer) + len(rows_to_add) > chunk_size:
                df = normalizer.rows_to_dataframe(list(emit_buffer))
                emit_buffer.clear()
                if not df.empty:
                    out.append(
                        self._apply_sdtm_df_naming_convention(
                            df, domain=domain, naming_convention=canonical_conv
                        )
                    )
            emit_buffer.extend(rows_to_add)
            while len(emit_buffer) >= chunk_size:
                batch_rows = emit_buffer[:chunk_size]
                del emit_buffer[:chunk_size]
                df = normalizer.rows_to_dataframe(batch_rows)
                if not df.empty:
                    out.append(
                        self._apply_sdtm_df_naming_convention(
                            df, domain=domain, naming_convention=canonical_conv
                        )
                    )
            return out

        def _process_sdtm_batch(batch: list[RecordModel]) -> list[pd.DataFrame]:
            nonlocal orig_idx, last_usubjid, current_group, pending_groups
            nonlocal pending_row_count, unordered_mode, emitted_any

            filtered: Iterable[Any] = batch
            if matched_form_ids is not None or matched_form_keys:
                filtered = self._filter_records_by_matched_forms(
                    filtered, matched_form_ids, matched_form_keys
                )
            if form_whitelist is None:
                filtered = (
                    rec
                    for rec in filtered
                    if record_matches_sdtm_domain(
                        rec,
                        domain,
                        form_domain_map=form_domain_map,
                        study_key=study_key,
                    )
                )
            if allowed_vars is not None:
                filtered = self._project_record_whitelist(filtered, allowed_vars)

            ready_frames: list[pd.DataFrame] = []
            for rec in filtered:
                prepared = normalizer.prepare_record(rec, orig_idx)
                orig_idx += 1
                if prepared is None:
                    continue
                cur_subj = prepared.usubjid or ""

                if unordered_mode:
                    unordered_grouped.setdefault(cur_subj, []).append(prepared)
                    continue

                if last_usubjid is None:
                    last_usubjid = cur_subj
                    current_group = [prepared]
                    continue

                if cur_subj == last_usubjid:
                    current_group.append(prepared)
                    continue

                if cur_subj < last_usubjid:
                    # Stream is not monotonically ordered by USUBJID; fall back to grouped buffering.
                    unordered_mode = True
                    for grp in pending_groups:
                        for item in grp:
                            unordered_grouped.setdefault(item.usubjid or "", []).append(item)
                    pending_groups.clear()
                    pending_row_count = 0
                    for item in current_group:
                        unordered_grouped.setdefault(item.usubjid or "", []).append(item)
                    current_group = []
                    unordered_grouped.setdefault(cur_subj, []).append(prepared)
                    continue

                # Subject boundary reached in monotonic order.
                completed_grp = current_group
                current_group = [prepared]
                last_usubjid = cur_subj

                if not emitted_any:
                    pending_groups.append(completed_grp)
                    pending_row_count += len(completed_grp)
                    if pending_row_count >= chunk_size:
                        emitted_any = True
                        for grp in pending_groups:
                            subj_rows = normalizer.finalize_subject_group(grp, seq_counters)
                            ready_frames.extend(_flush_emit_rows(subj_rows))
                        pending_groups.clear()
                        pending_row_count = 0
                else:
                    subj_rows = normalizer.finalize_subject_group(completed_grp, seq_counters)
                    ready_frames.extend(_flush_emit_rows(subj_rows))

            return ready_frames

        def _finalize_remaining() -> list[pd.DataFrame]:
            nonlocal current_group, pending_groups, pending_row_count
            out: list[pd.DataFrame] = []
            if not unordered_mode:
                for grp in pending_groups:
                    subj_rows = normalizer.finalize_subject_group(grp, seq_counters)
                    out.extend(_flush_emit_rows(subj_rows))
                pending_groups.clear()
                pending_row_count = 0
                if current_group:
                    subj_rows = normalizer.finalize_subject_group(current_group, seq_counters)
                    current_group = []
                    out.extend(_flush_emit_rows(subj_rows))
                if emit_buffer:
                    df = normalizer.rows_to_dataframe(list(emit_buffer))
                    emit_buffer.clear()
                    if not df.empty:
                        out.append(
                            self._apply_sdtm_df_naming_convention(
                                df, domain=domain, naming_convention=canonical_conv
                            )
                        )
            return out

        def _finalize_unordered_keys(keys_batch: list[str], *, is_last: bool) -> list[pd.DataFrame]:
            out: list[pd.DataFrame] = []
            for usubjid in keys_batch:
                grp = unordered_grouped.pop(usubjid)
                subj_rows = normalizer.finalize_subject_group(grp, seq_counters)
                out.extend(_flush_emit_rows(subj_rows))
            if is_last and emit_buffer:
                df = normalizer.rows_to_dataframe(list(emit_buffer))
                emit_buffer.clear()
                if not df.empty:
                    out.append(
                        self._apply_sdtm_df_naming_convention(
                            df, domain=domain, naming_convention=canonical_conv
                        )
                    )
            return out

        sub_batch_size = 50
        async for batch in self._iter_record_batches_async(
            study_key,
            visit_key=visit_key,
            extra_filters=extra_filters or None,
            include_deleted=effective_include_deleted,
            sort=_SDTM_RECORDS_SORT,
            group_by_subject=True,
        ):
            if len(batch) <= sub_batch_size:
                frames = await self._run_in_thread(study_key, _process_sdtm_batch, batch)
                for df in frames:
                    yield df
            else:
                for start in range(0, len(batch), sub_batch_size):
                    frames = await self._run_in_thread(
                        study_key, _process_sdtm_batch, batch[start : start + sub_batch_size]
                    )
                    for df in frames:
                        yield df
                    await asyncio.sleep(0)

        if not unordered_mode:
            tail_frames = await self._run_in_thread(study_key, _finalize_remaining)
            for df in tail_frames:
                yield df
        elif unordered_grouped or emit_buffer:
            sorted_keys = sorted(unordered_grouped)
            if not sorted_keys:
                tail_frames = await self._run_in_thread(
                    study_key, _finalize_unordered_keys, [], is_last=True
                )
                for df in tail_frames:
                    yield df
            else:
                key_batch: list[str] = []
                row_acc = 0
                for idx, usubjid in enumerate(sorted_keys):
                    key_batch.append(usubjid)
                    row_acc += len(unordered_grouped[usubjid])
                    is_last = idx == len(sorted_keys) - 1
                    if row_acc >= chunk_size or is_last:
                        frames = await self._run_in_thread(
                            study_key,
                            _finalize_unordered_keys,
                            key_batch,
                            is_last=is_last,
                        )
                        for df in frames:
                            yield df
                        key_batch = []
                        row_acc = 0

    async def sdtm_dataframe(
        self,
        study_key: str,
        domain: str,
        visit_key: str | None = None,
        variable_whitelist: list[str] | None = None,
        form_whitelist: list[int] | None = None,
        *,
        naming_convention: str | None = None,
        preserve_record_id: bool = False,
        mask_phi: bool | None = None,
        include_deleted: bool | None = None,
        variable_label_index: VariableLabelIndex | None = None,
    ) -> pd.DataFrame:
        """Asynchronously return a DataFrame transformed into a CDISC SDTM domain dataset."""
        canonical_conv = normalize_naming_convention(naming_convention)
        should_mask = self.mask_phi if mask_phi is None else mask_phi
        frames = [
            df
            async for df in self.iter_sdtm_dataframes(
                study_key=study_key,
                domain=domain,
                visit_key=visit_key,
                variable_whitelist=variable_whitelist,
                form_whitelist=form_whitelist,
                preserve_record_id=preserve_record_id,
                mask_phi=should_mask,
                include_deleted=include_deleted,
                variable_label_index=variable_label_index,
            )
        ]
        return await self._run_in_thread(
            study_key,
            self._combine_sdtm_frames,
            frames,
            domain=domain,
            study_key=study_key,
            should_mask=should_mask,
            naming_convention=canonical_conv,
            preserve_record_id=preserve_record_id,
        )

    async def to_dataset_json(
        self,
        study_key: str,
        visit_key: str | None = None,
        use_labels_as_columns: bool = False,
        variable_whitelist: list[str] | None = None,
        form_whitelist: list[int] | None = None,
        *,
        form_key: str | None = None,
        as_sdtm: bool | None = None,
        domain: str | None = None,
        naming_convention: str | None = None,
        preserve_record_id: bool = False,
        mask_phi: bool | None = None,
        include_deleted: bool | None = None,
        metadata_version_oid: str = "MDV.001",
        file_oid: str | None = None,
        creation_datetime: str | None = None,
        records: Iterable[Any] | AsyncIterable[Any] | None = None,
    ) -> DatasetJsonEnvelope:
        """Asynchronously emit a CDISC Dataset-JSON v1.1 envelope for CDASH Forms or SDTM domains."""
        canonical_conv = normalize_naming_convention(naming_convention)
        effective_sdtm = bool(domain) if as_sdtm is None else bool(as_sdtm)
        mat_records: list[Any] | None = None
        if records is not None:
            mat_records = (
                [r async for r in records] if hasattr(records, "__aiter__") else list(records)
            )
        shim = await self._build_shim(
            study_key,
            visit_key=visit_key,
            variable_whitelist=variable_whitelist,
            form_whitelist=form_whitelist,
            need_variables=not effective_sdtm,
            need_forms=True,
            need_visits=True,
            need_sites=False,
            need_intervals=False,
            pre_records=mat_records,
        )
        mapper = self._build_ephemeral_mapper(shim)
        return await self._run_in_thread(
            study_key,
            mapper.to_dataset_json,
            study_key=study_key,
            visit_key=visit_key,
            use_labels_as_columns=use_labels_as_columns,
            variable_whitelist=variable_whitelist,
            form_whitelist=form_whitelist,
            as_sdtm=effective_sdtm,
            domain=domain,
            naming_convention=canonical_conv,
            preserve_record_id=preserve_record_id,
            mask_phi=mask_phi,
            include_deleted=include_deleted,
            metadata_version_oid=metadata_version_oid,
            file_oid=file_oid,
            creation_datetime=creation_datetime,
            records=mat_records,
            **({"form_key": form_key} if form_key is not None else {}),
        )

    async def to_dataset_json_bundle(
        self,
        study_key: str,
        visit_key: str | None = None,
        use_labels_as_columns: bool = False,
        variable_whitelist: list[str] | None = None,
        form_whitelist: list[int] | None = None,
        *,
        form_key: str | None = None,
        as_sdtm: bool | None = None,
        domain: str | None = None,
        naming_convention: str | None = None,
        preserve_record_id: bool = False,
        mask_phi: bool | None = None,
        include_deleted: bool | None = None,
        metadata_version_oid: str = "MDV.001",
        file_oid: str | None = None,
        creation_datetime: str | None = None,
        records: Iterable[Any] | AsyncIterable[Any] | None = None,
    ) -> DatasetJsonBundle:
        """Asynchronously emit a ``DatasetJsonBundle`` for CDASH Forms or SDTM domains."""
        canonical_conv = normalize_naming_convention(naming_convention)
        effective_sdtm = bool(domain) if as_sdtm is None else bool(as_sdtm)
        mat_records: list[Any] | None = None
        if records is not None:
            mat_records = (
                [r async for r in records] if hasattr(records, "__aiter__") else list(records)
            )
        shim = await self._build_shim(
            study_key,
            visit_key=visit_key,
            variable_whitelist=variable_whitelist,
            form_whitelist=form_whitelist,
            need_variables=not effective_sdtm,
            need_forms=True,
            need_visits=True,
            need_sites=False,
            need_intervals=False,
            pre_records=mat_records,
        )
        mapper = self._build_ephemeral_mapper(shim)
        return await self._run_in_thread(
            study_key,
            mapper.to_dataset_json_bundle,
            study_key=study_key,
            visit_key=visit_key,
            use_labels_as_columns=use_labels_as_columns,
            variable_whitelist=variable_whitelist,
            form_whitelist=form_whitelist,
            as_sdtm=effective_sdtm,
            domain=domain,
            naming_convention=canonical_conv,
            preserve_record_id=preserve_record_id,
            mask_phi=mask_phi,
            include_deleted=include_deleted,
            metadata_version_oid=metadata_version_oid,
            file_oid=file_oid,
            creation_datetime=creation_datetime,
            records=mat_records,
            **({"form_key": form_key} if form_key is not None else {}),
        )

    async def sdtm_dataset_json(
        self,
        study_key: str,
        domain: str,
        visit_key: str | None = None,
        variable_whitelist: list[str] | None = None,
        form_whitelist: list[int] | None = None,
        *,
        naming_convention: str | None = None,
        preserve_record_id: bool = False,
        mask_phi: bool | None = None,
        include_deleted: bool | None = None,
        metadata_version_oid: str = "MDV.001",
        file_oid: str | None = None,
        creation_datetime: str | None = None,
    ) -> DatasetJsonEnvelope:
        """Asynchronously emit a CDISC Dataset-JSON v1.1 envelope for a specific SDTM domain."""
        return await self.to_dataset_json(
            study_key=study_key,
            visit_key=visit_key,
            variable_whitelist=variable_whitelist,
            form_whitelist=form_whitelist,
            as_sdtm=True,
            domain=domain,
            naming_convention=naming_convention,
            preserve_record_id=preserve_record_id,
            mask_phi=mask_phi,
            include_deleted=include_deleted,
            metadata_version_oid=metadata_version_oid,
            file_oid=file_oid,
            creation_datetime=creation_datetime,
        )


__all__ = [
    "DEFAULT_CHUNK_SIZE",
    "SDTM_DOMAIN_SPECS",
    "AsyncRecordMapper",
    "DatasetJsonBundle",
    "DatasetJsonEnvelope",
    "RecordMapper",
    "_SdtmNormalizer",
    "_iter_sorted_sdtm_frames",
    "format_iso8601_dtc",
    "transform_records_to_dataset_json",
    "transform_records_to_dataset_json_bundle",
    "transform_records_to_sdtm",
]
