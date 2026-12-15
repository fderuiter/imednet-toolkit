"""Supported core capabilities for external export sink implementations."""

from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any

from imednet.integrations.enrichment import (
    CentralizedMapper,
    EnrichmentPipeline,
    resolve_enrichment_pipeline,
    resolve_sink_enrichment_pipeline,
    resolve_sink_phi_keys,
    resolve_study_configuration,
)
from imednet.integrations.sink_base import (
    _SDTM_RECORDS_SORT,
    DEFAULT_MAX_BUFFERED_RECORDS,
    STATE_PROVIDER_ENTRY_POINT_GROUP,
    AsyncBoundedFormBufferRouter,
    AsyncExportSink,
    BoundedFormBufferRouter,
    ExportSink,
    SdtmLineageSession,
    SinkConfig,
    StateProviderProtocol,
    _get_or_create_sdtm_lineage_session,
    _redact_uri,
    _require_optional_dep,
    apply_quality_gate,
    async_apply_quality_gate,
    async_commit_sdtm_lineage,
    async_flush_sdtm_lineage,
    async_iter_batches,
    async_iter_filtered_sdk_records,
    async_iter_subject_ordered_sdtm_records,
    async_run_streaming_export,
    bind_sdtm_stream_metadata,
    build_form_sdtm_domain_map,
    coalesce_sdtm_dm_row,
    commit_sdtm_lineage,
    deduplicate_sdtm_rows,
    evaluate_standards_readiness,
    extract_record_form_ref,
    extract_record_id,
    extract_record_timestamp,
    extract_sdtm_composite_key,
    filter_forms_by_sdtm_domain,
    flush_sdtm_lineage,
    get_state_provider,
    is_incremental_sink_config,
    is_record_deleted,
    iter_batches,
    iter_filtered_sdk_records,
    iter_subject_ordered_sdtm_records,
    merge_form_ids_into_record_filter,
    normalize_sink_value,
    record_matches_sdtm_domain,
    redact_batch_records,
    rehydrate_sdtm_lineage,
    resolve_effective_as_sdtm,
    resolve_form_sdtm_domain,
    resolve_max_buffered_records,
    resolve_voided_sdtm_keys,
    run_streaming_export,
    should_preserve_sdtm_record_id,
    validate_max_buffered_records,
)
from imednet.models.sdtm import (
    SDTM_DOMAIN_SPECS,
    VariableLabelIndex,
    format_nested_variable_name,
    format_variable_name,
    get_sdtm_domain_variables,
    is_variable_key_sensitive,
    normalize_naming_convention,
    prefix_colliding_variable_name,
    resolve_sdtm_domain,
    transform_records_to_sdtm,
    transform_records_to_sdtm_rows,
)

__all__ = [
    "DEFAULT_MAX_BUFFERED_RECORDS",
    "SDTM_DOMAIN_SPECS",
    "STATE_PROVIDER_ENTRY_POINT_GROUP",
    "_SDTM_RECORDS_SORT",
    "AsyncBoundedFormBufferRouter",
    "AsyncExportSink",
    "BoundedFormBufferRouter",
    "CentralizedMapper",
    "EnrichmentPipeline",
    "ExportSink",
    "SdtmLineageSession",
    "SinkConfig",
    "StateProviderProtocol",
    "VariableLabelIndex",
    "apply_quality_gate",
    "async_apply_quality_gate",
    "async_commit_sdtm_lineage",
    "async_flush_sdtm_lineage",
    "async_iter_batches",
    "async_iter_filtered_sdk_records",
    "async_iter_subject_ordered_sdtm_records",
    "async_run_streaming_export",
    "bind_sdtm_stream_metadata",
    "build_form_sdtm_domain_map",
    "build_sink_mapper",
    "coalesce_sdtm_dm_row",
    "commit_sdtm_lineage",
    "deduplicate_sdtm_rows",
    "evaluate_standards_readiness",
    "extract_record_form_ref",
    "extract_record_id",
    "extract_record_timestamp",
    "extract_sdtm_composite_key",
    "filter_forms_by_sdtm_domain",
    "flush_sdtm_lineage",
    "format_nested_variable_name",
    "format_variable_name",
    "get_or_build_sink_mapper",
    "get_or_create_sdtm_lineage_session",
    "get_sdtm_domain_variables",
    "get_state_provider",
    "is_incremental_sink_config",
    "is_record_deleted",
    "is_variable_key_sensitive",
    "iter_batches",
    "iter_filtered_sdk_records",
    "iter_subject_ordered_sdtm_records",
    "merge_form_ids_into_record_filter",
    "normalize_naming_convention",
    "normalize_sink_value",
    "prefix_colliding_variable_name",
    "record_matches_sdtm_domain",
    "redact_batch_records",
    "redact_uri",
    "rehydrate_sdtm_lineage",
    "require_optional_dep",
    "resolve_effective_as_sdtm",
    "resolve_enrichment_pipeline",
    "resolve_form_sdtm_domain",
    "resolve_max_buffered_records",
    "resolve_sdtm_domain",
    "resolve_sink_enrichment_pipeline",
    "resolve_sink_phi_keys",
    "resolve_study_configuration",
    "resolve_voided_sdtm_keys",
    "run_streaming_export",
    "should_preserve_sdtm_record_id",
    "transform_records_to_sdtm",
    "transform_records_to_sdtm_rows",
    "validate_max_buffered_records",
]


def build_sink_mapper(
    config: SinkConfig,
    *,
    mode: str = "document",
    post_processor: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    seq_counters: dict[str, int] | None = None,
    domain_seq_counters: dict[str, dict[str, int]] | None = None,
    form_domain_map: Mapping[Any, str] | None = None,
    seq_overrides: Mapping[str, int] | None = None,
    lineage_out: dict[str, dict[str, Any]] | None = None,
    record_seqs: dict[str, int] | None = None,
    preserve_record_id: bool | None = None,
    lineage_session: SdtmLineageSession | None = None,
    variable_label_index: VariableLabelIndex | None = None,
) -> CentralizedMapper:
    """Create a CentralizedMapper configured with SinkConfig PHI, SDTM, and naming rules."""
    extra = getattr(config, "extra", None)
    extra_dict = extra if isinstance(extra, dict) else {}
    effective_preserve_record_id = should_preserve_sdtm_record_id(config, preserve_record_id)
    resolved_domain_counters = (
        domain_seq_counters
        if domain_seq_counters is not None
        else (lineage_session.domain_seq_counters if lineage_session is not None else None)
    )
    resolved_seq_overrides = (
        seq_overrides
        if seq_overrides is not None
        else (lineage_session.seq_overrides if lineage_session is not None else None)
    )
    resolved_label_index = (
        variable_label_index
        if variable_label_index is not None
        else extra_dict.get("variable_label_index")
    )
    mapper = CentralizedMapper(
        mode=mode,
        post_processor=post_processor,
        mask_phi=getattr(config, "mask_phi", True),
        study_config=extra_dict.get("study_config"),
        naming_convention=getattr(config, "naming_convention", None),
        as_sdtm=resolve_effective_as_sdtm(config),
        sdtm_domain=getattr(config, "sdtm_domain", None),
        seq_counters=seq_counters,
        domain_seq_counters=resolved_domain_counters,
        form_domain_map=form_domain_map,
        seq_overrides=resolved_seq_overrides,
        lineage_out=lineage_out,
        record_seqs=record_seqs,
        preserve_record_id=effective_preserve_record_id,
        variable_label_index=resolved_label_index,
    )
    custom_pipeline = extra_dict.get("enrichment_pipeline")
    if custom_pipeline is not None and hasattr(custom_pipeline, "process"):
        mapper.register_pipeline(config.study_key, custom_pipeline)
    return mapper


def get_or_build_sink_mapper(
    sink: Any,
    config: SinkConfig,
    *,
    mode: str = "document",
    post_processor: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    seq_overrides: dict[str, int] | None = None,
    domain_seq_counters: dict[str, dict[str, int]] | None = None,
    mask_phi: bool | None = None,
    mapper_builder: Callable[..., CentralizedMapper] = build_sink_mapper,
) -> CentralizedMapper:
    """Return a reusable sink-scoped mapper synchronized for the active sink batch."""
    form_domain_map_ref = getattr(sink, "_form_domain_map_ref", None)
    if isinstance(form_domain_map_ref, dict):
        form_domain_map_ref.clear()
        active_map = getattr(sink, "_active_form_domain_map", None)
        if isinstance(active_map, Mapping):
            form_domain_map_ref.update(active_map)
    if seq_overrides is not None and getattr(sink, "_seq_overrides_ref", None) is not seq_overrides:
        sink._seq_overrides_ref = seq_overrides
    lineage_out_ref = getattr(sink, "_lineage_out_ref", None)
    if isinstance(lineage_out_ref, dict):
        lineage_out_ref.clear()

    effective_as_sdtm = resolve_effective_as_sdtm(config)
    sdtm_domain = getattr(config, "sdtm_domain", None)
    live_domain_counters = (
        domain_seq_counters
        if domain_seq_counters is not None
        else getattr(sink, "_domain_seq_counters", None)
    )
    sink_seq_counters = getattr(sink, "_seq_counters", None)
    live_seq_counters = (
        sink_seq_counters if (not effective_as_sdtm or sdtm_domain is not None) else None
    )

    effective_mask_phi = bool(getattr(config, "mask_phi", True) if mask_phi is None else mask_phi)
    extra = getattr(config, "extra", None)
    extra_dict = extra if isinstance(extra, dict) else {}
    explicit_label_index = extra_dict.get("variable_label_index")
    active_label_index = getattr(sink, "_active_variable_label_index", None)
    resolved_label_index = (
        explicit_label_index if explicit_label_index is not None else active_label_index
    )

    key = (
        mode,
        effective_mask_phi,
        effective_as_sdtm,
        sdtm_domain,
        getattr(config, "naming_convention", None),
        should_preserve_sdtm_record_id(config),
        id(extra_dict.get("study_config")),
        id(extra_dict.get("enrichment_pipeline")),
        id(resolved_label_index),
    )
    cached_mapper: CentralizedMapper | None = getattr(sink, "_mapper", None)
    cached_key = getattr(sink, "_mapper_key", None)
    if cached_mapper is None or cached_key != key:
        mapper_cfg = (
            replace(config, mask_phi=effective_mask_phi)
            if isinstance(config, SinkConfig) and config.mask_phi != effective_mask_phi
            else config
        )
        mapper = mapper_builder(
            mapper_cfg,
            mode=mode,
            post_processor=post_processor,
            seq_counters=live_seq_counters,
            domain_seq_counters=live_domain_counters if effective_as_sdtm else None,
            form_domain_map=form_domain_map_ref,
            seq_overrides=seq_overrides if effective_as_sdtm else None,
            lineage_out=lineage_out_ref if effective_as_sdtm else None,
            record_seqs=getattr(sink, "_record_seqs", None),
            variable_label_index=resolved_label_index,
        )
        sink._mapper = mapper
        sink._mapper_key = key
    else:
        mapper = cached_mapper
        mapper.post_processor = post_processor
        if effective_as_sdtm:
            mapper.bind_sdtm_lineage(
                domain_seq_counters=live_domain_counters,
                seq_overrides=seq_overrides,
                seq_counters=live_seq_counters,
            )
    return mapper


def get_or_create_sdtm_lineage_session(
    sink_or_config: Any,
    *,
    study_key: str | None = None,
    stream_name: str | None = None,
) -> SdtmLineageSession:
    """Return the active or newly hydrated :class:`SdtmLineageSession` for *sink_or_config*."""
    session, *_ = _get_or_create_sdtm_lineage_session(
        sink_or_config,
        study_key=study_key,
        stream_name=stream_name,
    )
    return session


def redact_uri(uri: str) -> str:
    """Return a destination URI with credentials masked."""
    return _redact_uri(uri)


def require_optional_dep(module_name: str, extra: str) -> Any:
    """Load a destination driver or raise the existing actionable install error."""
    return _require_optional_dep(module_name, extra)
