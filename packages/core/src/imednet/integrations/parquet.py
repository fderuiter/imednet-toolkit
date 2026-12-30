# pylint: disable=duplicate-code
"""Hive-partitioned Parquet integration helpers."""

from __future__ import annotations

import contextlib
import inspect
from collections.abc import Callable
from importlib import import_module
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any
from unittest.mock import NonCallableMock

from ..models.sdtm import (
    _dtc_sort_key,
    _record_id_sort_key,
    coalesce_sdtm_dm_row,
    normalize_sdtm_dataframe_columns,
)
from ..models.standards import (
    SDTM_DOMAIN_SPECS,
    resolve_sdtm_domain,
    transform_records_to_sdtm,
    transform_records_to_sdtm_rows,
)
from ..sdk import ImednetSDK
from ..utils import validate_partition_key
from ._export_contracts import (
    append_dataframe_manifest,
    delete_superseded_hive_files,
    require_async_sdk,
    require_sync_sdk,
    snapshot_hive_partition_files,
)
from .enrichment import resolve_sink_enrichment_pipeline, resolve_sink_phi_keys
from .export import (
    SdtmKeyTuple,
    TabularSinkConfig,
    _append_jsonl_manifest,
    _apply_naming_convention_to_df,
    _async_build_form_export_contexts,
    _async_stream_records_across_forms,
    _build_form_export_contexts,
    _build_tabular_sink_config,
    _canonical_record_id,
    _concat_tabular_frames,
    _config_has_streaming_options,
    _dedup_case_insensitive_columns,
    _dedupe_df_by_record_id,
    _dedupe_df_by_sdtm_key,
    _df_sdtm_keys,
    _extract_max_sdtm_seq_from_df,
    _filter_df_excluding_record_ids,
    _filter_df_excluding_sdtm_keys,
    _find_df_record_id_col,
    _FormExportContext,
    _is_incremental_config,
    _lineage_entry_to_sdtm_key,
    _mask_df,
    _project_records_whitelist,
    _record_mapper,
    _seed_mapper_enrichment,
    _stream_records_across_forms,
)
from .parquet_engine import PyArrowDatasetPartitionedStorageEngine
from .sink_base import (
    BoundedFormBufferRouter,
    _get_or_create_sdtm_lineage_session,
    commit_sdtm_lineage,
    extract_record_form_ref,
    extract_record_id,
    resolve_voided_sdtm_keys,
    should_preserve_sdtm_record_id,
    stamp_tabular_batch,
    validate_max_buffered_records,
)

if TYPE_CHECKING:
    from ..sdk import AsyncImednetSDK
    from ..spi.facade import AsyncImednetFacade

_HIVE_RAW_PARTITION_COLS: tuple[str, ...] = (
    "study_key",
    "studyKey",
    "STUDYID",
    "STUDY_KEY",
    "form_key",
    "formKey",
    "FORM_KEY",
    "FORMKEY",
)


_RECORD_ID_COLUMNS: tuple[str, ...] = ("recordId", "record_id", "RECORD_ID")


def _drop_hive_partition_columns(df: Any, *, as_sdtm: bool = False) -> Any:
    """Drop Hive directory partition columns from an in-memory partition DataFrame."""
    candidates = ("study_key", "form_key") if as_sdtm else _HIVE_RAW_PARTITION_COLS
    present = [col for col in candidates if col in df.columns]
    return df.drop(columns=present) if present else df


def _ensure_pyarrow() -> ModuleType:
    """Ensure PyArrow is installed and return the module.

    Returns:
        ModuleType: The pyarrow module.

    Raises:
        ImportError: If pyarrow is not installed.
    """
    try:
        return import_module("pyarrow")
    except ImportError as error:
        raise ImportError(
            "PyArrow is required for Hive Parquet export. Install with "
            "\"pip install 'imednet[export]'\"."
        ) from error


def _ensure_pyarrow_parquet() -> ModuleType:
    """Ensure ``pyarrow.parquet`` is installed and return the module.

    Returns:
        ModuleType: The ``pyarrow.parquet`` module.

    Raises:
        ImportError: If pyarrow is not installed.
    """
    try:
        return import_module("pyarrow.parquet")
    except ImportError as error:
        raise ImportError(
            "PyArrow is required for Hive Parquet export. Install with "
            "\"pip install 'imednet[export]'\"."
        ) from error


def _ensure_pandas() -> ModuleType:
    """Ensure pandas is installed and return the module.

    Returns:
        ModuleType: The pandas module.

    Raises:
        ImportError: If pandas is not installed.
    """
    try:
        return import_module("pandas")
    except ImportError as error:
        raise ImportError(
            "pandas is required for Hive Parquet export. Install with "
            "\"pip install 'imednet[export]'\"."
        ) from error


def _cached_records_loader() -> Any:
    """Lazy import and return the CachedRecordsLoader from plugins.

    Returns:
        Any: The CachedRecordsLoader class.

    Raises:
        ImportError: If no loader plugin is installed.
    """
    from importlib.metadata import entry_points

    loaders = list(entry_points(group="imednet.loaders", name="CachedRecordsLoader"))
    if not loaders:
        raise ImportError(
            "Record export requires an installed loader plugin. "
            "Please install a package that provides this capability."
        )
    return loaders[0].load()


def _build_record_mapper(
    sdk: ImednetSDK,
    *,
    chunk_size: int,
    mask_phi: bool = True,
) -> Any:
    """Build a workflows ``RecordMapper`` without importing the plugin at module import time."""
    mapper_cls = _record_mapper()
    parameters = inspect.signature(mapper_cls).parameters
    kwargs: dict[str, Any] = {}
    if "chunk_size" in parameters:
        kwargs["chunk_size"] = chunk_size
    if "loader" in parameters:
        kwargs["loader"] = _cached_records_loader()(sdk)
    if "mask_phi" in parameters:
        kwargs["mask_phi"] = mask_phi
    return mapper_cls(sdk, **kwargs)


def _write_hive_form_rows(
    rows: list[dict[str, Any]],
    *,
    mapper: Any,
    variable_keys: list[str],
    label_map: dict[str, Any],
    use_labels_as_columns: bool,
    mask_phi: bool,
    phi_keys: set[str],
    pyarrow_module: ModuleType,
    storage_engine: PyArrowDatasetPartitionedStorageEngine,
    base_dir: str,
    study_key: str,
    form_key: str,
    skip_empty: bool,
    naming_convention: str | None = None,
    sdtm_domain: str | None = None,
    dedupe_incremental: bool = False,
    manifest_path: str | None = None,
    batch_id: str | None = None,
) -> int:
    """Convert parsed form rows into an Arrow table and commit to the Hive partition."""
    df = mapper._build_dataframe(
        rows,
        variable_keys,
        label_map,
        use_labels_as_columns,
    )
    if skip_empty and df.empty:
        return 0
    df = _dedup_case_insensitive_columns(df, ensure_str_columns=True)
    if mask_phi and not df.empty and not bool(df.attrs.get("imednet_sdtm_redacted")):
        df = _mask_df(df, phi_keys=phi_keys)
    if not use_labels_as_columns and naming_convention is not None and not df.empty:
        df = _apply_naming_convention_to_df(
            df,
            naming_convention,
            domain=sdtm_domain,
            study_key=study_key,
        )
        if mask_phi:
            df = _mask_df(df, phi_keys=phi_keys)
    if dedupe_incremental and not df.empty:
        df, _ = _dedupe_df_by_record_id(df, study_key=study_key)
        if skip_empty and df.empty:
            return 0
    df = _drop_hive_partition_columns(df, as_sdtm=False)
    table = pyarrow_module.Table.from_pandas(df, preserve_index=False)
    storage_engine.write_form_table(
        table,
        base_dir=base_dir,
        study_key=study_key,
        form_key=form_key,
    )
    if manifest_path and len(df) > 0:
        dest_dir = str(Path(base_dir) / f"study_key={study_key}" / f"form_key={form_key}")
        append_dataframe_manifest(
            manifest_path,
            batch_id=batch_id or f"{study_key}/{form_key}/0",
            destination=dest_dir,
            df=df,
            append_fn=_append_jsonl_manifest,
        )
    return len(df)


def _schema_can_match_sdtm_keys(
    schema_names_upper: set[str],
    sdtm_keys: set[SdtmKeyTuple],
) -> bool:
    """Return True if a Parquet schema has the columns required for any key in ``sdtm_keys``."""
    if not sdtm_keys or not ({"STUDYID", "DOMAIN", "USUBJID"} <= schema_names_upper):
        return False
    return any(sk[3] is None or sk[3].upper() in schema_names_upper for sk in sdtm_keys)


def _prune_hive_partition_files(
    files: list[Path],
    *,
    excluded_record_ids: set[str] | None = None,
    always_sdtm_keys: set[SdtmKeyTuple] | None = None,
    legacy_sdtm_keys: set[SdtmKeyTuple] | None = None,
    pyarrow_module: ModuleType,
    storage_engine: PyArrowDatasetPartitionedStorageEngine,
    base_dir: str,
    study_key: str,
    form_key: str,
    as_sdtm: bool = False,
) -> set[Path]:
    """Prune superseded record IDs and SDTM keys from Hive partition files in a single pass.

    Inspects each file's Parquet footer schema via ``pyarrow.parquet.read_schema`` before
    reading row data, skips schema-ineligible files without loading them, applies all
    applicable filters in memory on a single DataFrame load, and rewrites each modified
    file at most once.

    Returns:
        set[Path]: Newly committed replacement Parquet file paths written during pruning.
    """
    rec_ids = excluded_record_ids or set()
    always_keys = always_sdtm_keys or set()
    legacy_keys = legacy_sdtm_keys or set()
    if not files or (not rec_ids and not always_keys and not legacy_keys):
        return set()

    pandas_module = _ensure_pandas()
    pyarrow_parquet = _ensure_pyarrow_parquet()
    partition_dir = Path(base_dir) / f"study_key={study_key}" / f"form_key={form_key}"
    rewritten_files: set[Path] = set()

    for pf in files:
        if not pf.exists():
            continue
        schema = pyarrow_parquet.read_schema(pf)
        schema_names = set(schema.names)
        schema_names_upper = {name.upper() for name in schema.names}
        has_record_id_col = any(col in schema_names for col in _RECORD_ID_COLUMNS)

        apply_record_ids = bool(rec_ids) and has_record_id_col
        applicable_sdtm_keys: set[SdtmKeyTuple] = set()
        if always_keys and _schema_can_match_sdtm_keys(schema_names_upper, always_keys):
            applicable_sdtm_keys.update(always_keys)
        if (
            not has_record_id_col
            and legacy_keys
            and _schema_can_match_sdtm_keys(schema_names_upper, legacy_keys)
        ):
            applicable_sdtm_keys.update(legacy_keys)

        if not apply_record_ids and not applicable_sdtm_keys:
            continue

        existing_df = pandas_module.read_parquet(pf, engine="pyarrow")
        filtered_df = existing_df
        if apply_record_ids:
            filtered_df = _filter_df_excluding_record_ids(
                filtered_df,
                rec_ids,
                study_key=study_key,
            )
        if applicable_sdtm_keys and not filtered_df.empty:
            filtered_df = _filter_df_excluding_sdtm_keys(
                filtered_df,
                applicable_sdtm_keys,
            )
        if len(filtered_df) == len(existing_df):
            continue

        if not filtered_df.empty:
            filtered_df = _drop_hive_partition_columns(filtered_df, as_sdtm=as_sdtm)
            replacement_table = pyarrow_module.Table.from_pandas(
                filtered_df.reset_index(drop=True),
                preserve_index=False,
            )
            before_write = (
                set(partition_dir.rglob("*.parquet")) if partition_dir.exists() else set()
            )
            storage_engine.write_form_table(
                replacement_table,
                base_dir=base_dir,
                study_key=study_key,
                form_key=form_key,
            )
            if partition_dir.exists():
                rewritten_files.update(set(partition_dir.rglob("*.parquet")) - before_write)
        pf.unlink(missing_ok=True)
        if pf.parent != partition_dir and pf.parent.exists() and not any(pf.parent.iterdir()):
            with contextlib.suppress(OSError):
                pf.parent.rmdir()

    if partition_dir.exists() and not any(partition_dir.rglob("*.parquet")):
        for child in sorted(partition_dir.rglob("*"), reverse=True):
            if child.is_dir():
                with contextlib.suppress(OSError):
                    child.rmdir()
        with contextlib.suppress(OSError):
            partition_dir.rmdir()

    return rewritten_files


def _prune_hive_partition_record_ids(
    files: list[Path],
    excluded_ids: set[str],
    *,
    pyarrow_module: ModuleType,
    storage_engine: PyArrowDatasetPartitionedStorageEngine,
    base_dir: str,
    study_key: str,
    form_key: str,
    as_sdtm: bool = False,
) -> None:
    """Prune superseded or voided record IDs from pre-existing Hive partition Parquet files."""
    _prune_hive_partition_files(
        files,
        excluded_record_ids=excluded_ids,
        pyarrow_module=pyarrow_module,
        storage_engine=storage_engine,
        base_dir=base_dir,
        study_key=study_key,
        form_key=form_key,
        as_sdtm=as_sdtm,
    )


def _prune_hive_partition_sdtm_keys(
    files: list[Path],
    excluded_keys: set[SdtmKeyTuple],
    *,
    pyarrow_module: ModuleType,
    storage_engine: PyArrowDatasetPartitionedStorageEngine,
    base_dir: str,
    study_key: str,
    form_key: str,
) -> None:
    """Prune superseded or voided SDTM composite keys from pre-existing Hive partition Parquet files."""
    _prune_hive_partition_files(
        files,
        always_sdtm_keys=excluded_keys,
        pyarrow_module=pyarrow_module,
        storage_engine=storage_engine,
        base_dir=base_dir,
        study_key=study_key,
        form_key=form_key,
        as_sdtm=True,
    )


def _prepare_hive_parquet_setup(
    sdk: Any,
    study_key: str,
    *,
    use_labels_as_columns: bool,
    variable_whitelist: list[str] | None,
    form_whitelist: list[int] | None,
    chunk_size: int,
    quality_gate_enabled: bool,
    mask_phi: bool,
    max_buffered_records: int | None,
    kwargs: dict[str, Any],
    func_name: str = "export_to_hive_parquet",
) -> tuple[
    ModuleType,
    TabularSinkConfig,
    Any,
    Any,
    set[str],
    bool,
    PyArrowDatasetPartitionedStorageEngine,
]:
    """Validate arguments and build shared configuration/mapper state for Hive Parquet exports."""
    pyarrow_module = _ensure_pyarrow()
    if isinstance(chunk_size, bool) or not isinstance(chunk_size, int) or chunk_size <= 0:
        raise ValueError("chunk_size must be greater than 0")
    validate_max_buffered_records(max_buffered_records)
    validate_partition_key(study_key)

    extra_kwargs = dict(kwargs)
    has_config_obj = "config" in extra_kwargs and extra_kwargs["config"] is not None
    if not has_config_obj:
        extra_kwargs.setdefault("quality_gate_enabled", quality_gate_enabled)
        extra_kwargs.setdefault("batch_size", chunk_size)
    elif chunk_size != 5_000 and "batch_size" not in extra_kwargs:
        extra_kwargs["batch_size"] = chunk_size
    if max_buffered_records is not None:
        extra_kwargs["max_buffered_records"] = max_buffered_records
    manifest_path = extra_kwargs.pop("manifest_path", None)
    config = _build_tabular_sink_config(
        study_key,
        extra_kwargs,
        use_labels_as_columns=use_labels_as_columns,
        variable_whitelist=variable_whitelist,
        form_whitelist=form_whitelist,
        manifest_path=manifest_path,
        default_quality_gate=quality_gate_enabled,
        mask_phi=mask_phi,
    )
    if has_config_obj and chunk_size != 5_000:
        config.batch_size = chunk_size
    if has_config_obj and max_buffered_records is not None:
        config.max_buffered_records = max_buffered_records
    if config.pandas_kwargs:
        unexpected = next(iter(config.pandas_kwargs))
        raise TypeError(f"{func_name}() got an unexpected keyword argument {unexpected!r}")

    from imednet.core.context import sdk_governance_context

    with sdk_governance_context(sdk):
        effective_mask_phi = config.mask_phi
        mapper = _build_record_mapper(
            sdk, chunk_size=config.batch_size, mask_phi=effective_mask_phi
        )
        pipeline = resolve_sink_enrichment_pipeline(study_key, config=config)
        _seed_mapper_enrichment(mapper, study_key, pipeline, config=config)
        phi_keys: set[str] = (
            resolve_sink_phi_keys(
                study_key,
                config=config,
                phi_keys=getattr(pipeline, "phi_keys", None),
            )
            or set()
        )
    has_native_enrichment = callable(getattr(mapper, "_get_enrichment_pipeline", None))
    storage_engine = PyArrowDatasetPartitionedStorageEngine()
    return (
        pyarrow_module,
        config,
        mapper,
        pipeline,
        phi_keys,
        has_native_enrichment,
        storage_engine,
    )


def _make_hive_streaming_callbacks(
    *,
    study_key: str,
    base_dir: str,
    config: TabularSinkConfig,
    contexts: list[_FormExportContext],
    preexisting_files: dict[str, list[Path]],
    mapper: Any,
    pipeline: Any,
    phi_keys: set[str],
    has_native_enrichment: bool,
    pyarrow_module: ModuleType,
    storage_engine: PyArrowDatasetPartitionedStorageEngine,
    preserve_rec_id: bool,
) -> tuple[
    Callable[[_FormExportContext, list[Any], int], int],
    Callable[[_FormExportContext, list[Any], int], int],
    Callable[[], None],
]:
    """Build active-batch, voided-batch, and pre-checkpoint reconciliation callbacks for Hive."""
    effective_mask_phi = config.mask_phi
    effective_use_labels = config.use_labels_as_columns
    is_incremental = _is_incremental_config(config)
    updated_ids: dict[str, set[str]] = {ctx.form_key: set() for ctx in contexts}
    voided_ids: dict[str, set[str]] = {ctx.form_key: set() for ctx in contexts}
    active_id_counts: dict[str, dict[str, int]] = {ctx.form_key: {} for ctx in contexts}
    superseded_sdtm_keys: dict[str, set[SdtmKeyTuple]] = {ctx.form_key: set() for ctx in contexts}
    reassigned_sdtm_keys: dict[str, set[SdtmKeyTuple]] = {ctx.form_key: set() for ctx in contexts}
    seeded_target_domains: set[str] = set()
    in_run_sdtm_keys: dict[str, set[SdtmKeyTuple]] = {ctx.form_key: set() for ctx in contexts}
    in_run_record_ids: dict[str, set[str]] = {ctx.form_key: set() for ctx in contexts}
    dm_touched_forms: set[str] = set()

    def _on_hive_active(ctx: _FormExportContext, batch: list[Any], batch_idx: int) -> int:
        if config.as_sdtm:
            if not batch:
                return 0
            batch_records: list[Any] = (
                _project_records_whitelist(batch, config.variable_whitelist)
                if config.variable_whitelist is not None
                else batch
            )
            target_domain = resolve_sdtm_domain(
                ctx.sdtm_domain or config.sdtm_domain or ctx.form_key,
                fallback="AE",
            )
            if target_domain == "DM":
                session, *_ = _get_or_create_sdtm_lineage_session(
                    ctx,
                    study_key=study_key,
                    stream_name=ctx.stream_name,
                )
                ctx._synced_sdtm_session_id = id(session.domain_seq_counters)
                dm_lineage_out: dict[str, dict[str, Any]] = {}
                dm_rows = transform_records_to_sdtm_rows(
                    batch_records,
                    domain="DM",
                    study_key=study_key,
                    include_deleted=config.include_deleted,
                    mask_phi=effective_mask_phi,
                    preserve_record_id=preserve_rec_id,
                    phi_keys=phi_keys,
                    pipeline=pipeline,
                    lineage_out=dm_lineage_out,
                    variable_label_index=ctx.variable_label_index,
                )
                if not dm_rows and not dm_lineage_out:
                    return 0
                dm_touched_forms.add(ctx.form_key)
                if is_incremental and config.idempotent:
                    for raw_rid in dm_lineage_out:
                        cid = _canonical_record_id(raw_rid)
                        if cid is not None:
                            updated_ids[ctx.form_key].add(cid)
                            voided_ids[ctx.form_key].discard(cid)
                return session.stage_dm_rows(dm_rows, lineage_entries=dm_lineage_out)

            session, *_ = _get_or_create_sdtm_lineage_session(
                ctx,
                study_key=study_key,
                stream_name=ctx.stream_name,
            )
            domain_counters = session.domain_seq_counters
            seq_overrides = session.seq_overrides
            session_id = id(domain_counters)
            if ctx._synced_sdtm_session_id != session_id:
                dom_wm = domain_counters.setdefault(target_domain, {})
                if target_domain != "DM":
                    for subj_key, wm_val in dom_wm.items():
                        ctx.seq_counters[subj_key] = max(
                            ctx.seq_counters.get(subj_key, 0),
                            wm_val,
                        )
                    domain_counters[target_domain] = ctx.seq_counters
                ctx._synced_sdtm_session_id = session_id
            if (
                (is_incremental or not config.idempotent)
                and target_domain not in seeded_target_domains
                and not session.has_domain_watermarks(target_domain)
            ):
                seeded_target_domains.add(target_domain)
                pandas_seed_mod = _ensure_pandas()
                seeded_wm: dict[str, int] = {}
                for sib_ctx in ctx.domain_group_contexts or [ctx]:
                    for pf in preexisting_files.get(sib_ctx.form_key, []):
                        if not pf.exists():
                            continue
                        with contextlib.suppress(Exception):
                            pf_df = pandas_seed_mod.read_parquet(pf, engine="pyarrow")
                            part_wm = _extract_max_sdtm_seq_from_df(
                                pf_df,
                                domain=target_domain,
                                study_key=study_key,
                            )
                            for usub, seq_val in part_wm.items():
                                if seq_val > seeded_wm.get(usub, 0):
                                    seeded_wm[usub] = seq_val
                if seeded_wm:
                    session.seed_watermarks(target_domain, seeded_wm)
                    for subj_key, wm_val in seeded_wm.items():
                        ctx.seq_counters[subj_key] = max(
                            ctx.seq_counters.get(subj_key, 0),
                            wm_val,
                        )
            lineage_out: dict[str, dict[str, Any]] = {}
            df = transform_records_to_sdtm(
                batch_records,
                domain=target_domain,
                study_key=study_key,
                include_deleted=config.include_deleted,
                mask_phi=effective_mask_phi,
                seq_counters=ctx.seq_counters,
                record_seqs=ctx.record_seqs,
                preserve_record_id=preserve_rec_id,
                phi_keys=phi_keys,
                pipeline=pipeline,
                seq_overrides=seq_overrides,
                lineage_out=lineage_out,
                variable_label_index=ctx.variable_label_index,
            )
            if config.naming_convention is not None and not df.empty:
                df = normalize_sdtm_dataframe_columns(
                    df,
                    domain=target_domain,
                    naming_convention=config.naming_convention,
                )
            if df.empty:
                return 0
            has_rec_id_col = _find_df_record_id_col(df) is not None
            if has_rec_id_col and config.idempotent:
                df, batch_cids = _dedupe_df_by_record_id(df, study_key=study_key)
                if df.empty:
                    return 0
            else:
                df, _ = _dedupe_df_by_sdtm_key(df)
                if df.empty:
                    return 0
                batch_cids = set()

            batch_skeys = {skey for skey in _df_sdtm_keys(df) if skey is not None}
            if not is_incremental and config.idempotent:
                part_dir = Path(base_dir) / f"study_key={study_key}" / f"form_key={ctx.form_key}"
                overlap_ids = batch_cids & in_run_record_ids[ctx.form_key]
                overlap_in_run = batch_skeys & in_run_sdtm_keys[ctx.form_key]
                if (overlap_ids or overlap_in_run) and part_dir.exists():
                    pre_set = set(preexisting_files.get(ctx.form_key, []))
                    current_run_files = [
                        p for p in sorted(part_dir.rglob("*.parquet")) if p not in pre_set
                    ]
                    if current_run_files:
                        overlap_dm_keys = {sk for sk in overlap_in_run if sk[1] == "DM"}
                        if overlap_dm_keys:
                            _prune_hive_partition_sdtm_keys(
                                current_run_files,
                                overlap_dm_keys,
                                pyarrow_module=pyarrow_module,
                                storage_engine=storage_engine,
                                base_dir=base_dir,
                                study_key=study_key,
                                form_key=ctx.form_key,
                            )
                            current_run_files = [
                                p for p in sorted(part_dir.rglob("*.parquet")) if p not in pre_set
                            ]
                        if overlap_ids and current_run_files:
                            _prune_hive_partition_record_ids(
                                current_run_files,
                                overlap_ids,
                                pyarrow_module=pyarrow_module,
                                storage_engine=storage_engine,
                                base_dir=base_dir,
                                study_key=study_key,
                                form_key=ctx.form_key,
                            )
                        elif overlap_in_run and current_run_files:
                            _prune_hive_partition_sdtm_keys(
                                current_run_files,
                                overlap_in_run,
                                pyarrow_module=pyarrow_module,
                                storage_engine=storage_engine,
                                base_dir=base_dir,
                                study_key=study_key,
                                form_key=ctx.form_key,
                            )

            stamp_tabular_batch(
                df,
                mask_phi=effective_mask_phi,
                phi_keys=phi_keys,
                sanitized=False,
            )
            table = pyarrow_module.Table.from_pandas(df, preserve_index=False)
            storage_engine.write_form_table(
                table,
                base_dir=base_dir,
                study_key=study_key,
                form_key=ctx.form_key,
            )
            if config.manifest_path and len(df) > 0:
                dest_dir = str(
                    Path(base_dir) / f"study_key={study_key}" / f"form_key={ctx.form_key}"
                )
                append_dataframe_manifest(
                    config.manifest_path,
                    batch_id=f"{study_key}/{ctx.form_key}/{batch_idx}",
                    destination=dest_dir,
                    df=df,
                    append_fn=_append_jsonl_manifest,
                )
            commit_sdtm_lineage(
                ctx,
                lineage_out,
                study_key=study_key,
                stream_name=ctx.stream_name,
            )
            reassigned_now = set(session.consume_superseded_sdtm_keys()) - batch_skeys
            if is_incremental and config.idempotent and reassigned_now:
                for sib_ctx in ctx.domain_group_contexts or [ctx]:
                    superseded_sdtm_keys[sib_ctx.form_key].update(reassigned_now)
                    reassigned_sdtm_keys[sib_ctx.form_key].update(reassigned_now)
            in_run_sdtm_keys[ctx.form_key].update(batch_skeys)
            in_run_record_ids[ctx.form_key].update(batch_cids)
            written = len(df)
            if is_incremental and config.idempotent and written > 0:
                superseded_sdtm_keys[ctx.form_key].update(batch_skeys)
                for cid in batch_cids:
                    updated_ids[ctx.form_key].add(cid)
                    voided_ids[ctx.form_key].discard(cid)
                    active_id_counts[ctx.form_key][cid] = (
                        active_id_counts[ctx.form_key].get(cid, 0) + 1
                    )
            return written

        parsed_rows, _ = mapper._parse_records(batch, ctx.record_model)
        rows = (
            [pipeline.process(r, mask_phi=effective_mask_phi) for r in parsed_rows]
            if pipeline is not None and not has_native_enrichment
            else parsed_rows
        )
        written = _write_hive_form_rows(
            rows,
            mapper=mapper,
            variable_keys=ctx.variable_keys,
            label_map=ctx.label_map,
            use_labels_as_columns=effective_use_labels,
            mask_phi=effective_mask_phi,
            phi_keys=phi_keys,
            pyarrow_module=pyarrow_module,
            storage_engine=storage_engine,
            base_dir=base_dir,
            study_key=study_key,
            form_key=ctx.form_key,
            skip_empty=True,
            naming_convention=config.naming_convention,
            sdtm_domain=ctx.sdtm_domain or config.sdtm_domain,
            dedupe_incremental=(is_incremental and config.idempotent),
            manifest_path=config.manifest_path,
            batch_id=f"{study_key}/{ctx.form_key}/{batch_idx}",
        )
        if is_incremental and config.idempotent and written > 0:
            seen_batch_cids: set[str] = set()
            for rec in batch:
                maybe_cid = _canonical_record_id(extract_record_id(rec))
                if maybe_cid is not None:
                    seen_batch_cids.add(maybe_cid)
            for cid in seen_batch_cids:
                updated_ids[ctx.form_key].add(cid)
                voided_ids[ctx.form_key].discard(cid)
                active_id_counts[ctx.form_key][cid] = active_id_counts[ctx.form_key].get(cid, 0) + 1
        return written

    def _on_hive_voided(ctx: _FormExportContext, batch: list[Any], _batch_idx: int) -> int:
        if not (is_incremental and config.idempotent):
            return 0
        cids = [
            cid
            for rec in batch
            if (cid := _canonical_record_id(extract_record_id(rec))) is not None
        ]
        voided_ids[ctx.form_key].update(cids)
        skeys: list[SdtmKeyTuple] = []
        if config.as_sdtm:
            target_domain = resolve_sdtm_domain(
                ctx.sdtm_domain or config.sdtm_domain or ctx.form_key,
                fallback="AE",
            )
            if target_domain == "DM":
                session, *_ = _get_or_create_sdtm_lineage_session(
                    ctx,
                    study_key=study_key,
                    stream_name=ctx.stream_name,
                )
                session.reconcile_voided_dm(
                    batch,
                    study_key=study_key,
                    sdtm_domain="DM",
                    form_domain_map=ctx._active_form_domain_map,
                )
                dm_touched_forms.add(ctx.form_key)
                return max(len(cids), len(batch))
            session, *_ = _get_or_create_sdtm_lineage_session(
                ctx,
                study_key=study_key,
                stream_name=ctx.stream_name,
            )
            entries = resolve_voided_sdtm_keys(
                batch,
                ctx,
                study_key=study_key,
                stream_name=ctx.stream_name,
                sdtm_domain=ctx.sdtm_domain,
                form_domain_map=ctx._active_form_domain_map,
            )
            skeys = [
                skey for entry in entries if (skey := _lineage_entry_to_sdtm_key(entry)) is not None
            ]
            for sib_ctx in ctx.domain_group_contexts or [ctx]:
                superseded_sdtm_keys[sib_ctx.form_key].update(skeys)
        return max(len(cids), len(skeys))

    def _flush_hive_dm_partitions() -> None:
        if not config.as_sdtm or not dm_touched_forms:
            return
        dm_contexts = [
            c
            for c in contexts
            if resolve_sdtm_domain(
                c.sdtm_domain or config.sdtm_domain or c.form_key,
                fallback="AE",
            )
            == "DM"
        ]
        if not dm_contexts:
            return
        raw_dm_sessions = [
            (
                dm_ctx,
                _get_or_create_sdtm_lineage_session(
                    dm_ctx,
                    study_key=study_key,
                    stream_name=dm_ctx.stream_name,
                )[0],
            )
            for dm_ctx in dm_contexts
        ]
        seen_session_ids: set[int] = set()
        dm_sessions: list[tuple[_FormExportContext, Any]] = []
        for dm_ctx, sess in raw_dm_sessions:
            if id(sess) not in seen_session_ids:
                seen_session_ids.add(id(sess))
                dm_sessions.append((dm_ctx, sess))
        touched_subjects: list[tuple[str, str]] = []
        seen_touched: set[tuple[str, str]] = set()
        for _, sess in dm_sessions:
            for skey in sess.dirty_dm_subjects:
                if skey not in seen_touched:
                    seen_touched.add(skey)
                    touched_subjects.append(skey)
            for skey in sess.uncommitted_voided_dm_subjects:
                if skey not in seen_touched:
                    seen_touched.add(skey)
                    touched_subjects.append(skey)

        coalesced_dm_rows: list[dict[str, Any]] = []
        affected_dm_skeys: set[SdtmKeyTuple] = set()
        dm_std_vars = list(SDTM_DOMAIN_SPECS["DM"]["variables"])

        for subj_key in touched_subjects:
            candidates: list[
                tuple[
                    tuple[int, tuple[int, str, str], tuple[int, int, str], int, int],
                    str,
                    dict[str, Any],
                ]
            ] = []
            for ctx_idx, (_, sess) in enumerate(dm_sessions):
                committed_map = sess.dm_records.get(subj_key, {})
                staged_map = sess.uncommitted_dm_records.get(subj_key, {})
                staged_order = sess.uncommitted_dm_order.get(subj_key, {})
                if subj_key not in sess.uncommitted_voided_dm_subjects:
                    for c_idx, (rid_str, row_dict) in enumerate(committed_map.items()):
                        if rid_str in sess.uncommitted_voided_dm_records or rid_str in staged_map:
                            continue
                        rid_sort: Any = None if rid_str.startswith("__anon_") else rid_str
                        candidates.append(
                            (
                                (
                                    0,
                                    _dtc_sort_key(row_dict.get("DMDTC")),
                                    _record_id_sort_key(rid_sort),
                                    ctx_idx,
                                    c_idx,
                                ),
                                rid_str,
                                row_dict,
                            )
                        )
                for rid_str, row_dict in staged_map.items():
                    if rid_str in sess.uncommitted_voided_dm_records:
                        continue
                    rid_sort = None if rid_str.startswith("__anon_") else rid_str
                    candidates.append(
                        (
                            (
                                1,
                                _dtc_sort_key(row_dict.get("DMDTC")),
                                _record_id_sort_key(rid_sort),
                                ctx_idx,
                                staged_order.get(rid_str, 0),
                            ),
                            rid_str,
                            row_dict,
                        )
                    )

            dm_skey: SdtmKeyTuple = (subj_key[0], "DM", subj_key[1], None, None)
            affected_dm_skeys.add(dm_skey)
            if not candidates:
                continue

            candidates.sort(key=lambda item: item[0])
            merged_row: dict[str, Any] | None = None
            latest_real_rid: str | None = None
            for _, rid_str, row_dict in candidates:
                if not rid_str.startswith("__anon_"):
                    latest_real_rid = rid_str
                if merged_row is None:
                    merged_row = dict(row_dict)
                else:
                    merged_row = coalesce_sdtm_dm_row(merged_row, row_dict, prefer_record_id=True)
            assert merged_row is not None
            merged_row.pop("record_id", None)
            if preserve_rec_id:
                if "RECORD_ID" not in merged_row and latest_real_rid is not None:
                    merged_row["RECORD_ID"] = (
                        int(latest_real_rid) if latest_real_rid.isdigit() else latest_real_rid
                    )
            else:
                merged_row.pop("RECORD_ID", None)

            ordered_row: dict[str, Any] = {}
            for std_col in dm_std_vars:
                if std_col in merged_row:
                    ordered_row[std_col] = merged_row[std_col]
            for extra_k, extra_v in merged_row.items():
                if extra_k not in ordered_row and extra_k != "RECORD_ID":
                    ordered_row[extra_k] = extra_v
            if preserve_rec_id and "RECORD_ID" in merged_row:
                ordered_row["RECORD_ID"] = merged_row["RECORD_ID"]
            coalesced_dm_rows.append(ordered_row)

        primary_dm_ctx = dm_contexts[0]
        if coalesced_dm_rows:
            pandas_mod = _ensure_pandas()
            raw_dm_df = pandas_mod.DataFrame(coalesced_dm_rows)
            cols = [c for c in dm_std_vars if c in raw_dm_df.columns]
            extra_cols = [c for c in raw_dm_df.columns if c not in dm_std_vars]
            dm_df = raw_dm_df[cols + extra_cols]
            if config.naming_convention is not None and not dm_df.empty:
                dm_df = normalize_sdtm_dataframe_columns(
                    dm_df,
                    domain="DM",
                    naming_convention=config.naming_convention,
                )
            stamp_tabular_batch(
                dm_df,
                mask_phi=effective_mask_phi,
                phi_keys=phi_keys,
                sanitized=False,
            )
            dm_table = pyarrow_module.Table.from_pandas(dm_df, preserve_index=False)
            storage_engine.write_form_table(
                dm_table,
                base_dir=base_dir,
                study_key=study_key,
                form_key=primary_dm_ctx.form_key,
            )
            primary_dm_ctx.wrote_any = True
            if config.manifest_path and len(dm_df) > 0:
                dest_dir = str(
                    Path(base_dir)
                    / f"study_key={study_key}"
                    / f"form_key={primary_dm_ctx.form_key}"
                )
                append_dataframe_manifest(
                    config.manifest_path,
                    batch_id=f"{study_key}/{primary_dm_ctx.form_key}/dm_flush",
                    destination=dest_dir,
                    df=dm_df,
                    append_fn=_append_jsonl_manifest,
                )

        for dm_ctx, sess in dm_sessions:
            reassigned_dm = set(sess.consume_superseded_sdtm_keys())
            if reassigned_dm:
                affected_dm_skeys.update(reassigned_dm)
            _, dm_mutations, _ = sess.flush_dm_rows(preserve_record_id=preserve_rec_id)
            if dm_mutations:
                commit_sdtm_lineage(
                    dm_ctx,
                    dm_mutations,
                    study_key=study_key,
                    stream_name=dm_ctx.stream_name,
                )

        if is_incremental and config.idempotent and affected_dm_skeys:
            for dm_ctx in dm_contexts:
                superseded_sdtm_keys[dm_ctx.form_key].update(affected_dm_skeys)

    def _reconcile_partitions_before_checkpoints() -> None:
        _flush_hive_dm_partitions()
        if not config.idempotent:
            return
        if not is_incremental:
            delete_superseded_hive_files(
                preexisting_files,
                base_dir=base_dir,
                study_key=study_key,
            )
            return
        for ctx in contexts:
            fk = ctx.form_key
            pre_files = preexisting_files.get(fk, [])
            pre_set = set(pre_files)
            excluded_record_ids = updated_ids[fk] | voided_ids[fk]
            if config.as_sdtm and superseded_sdtm_keys[fk]:
                dm_skeys = {sk for sk in superseded_sdtm_keys[fk] if sk[1] == "DM"}
                non_dm_skeys = {sk for sk in superseded_sdtm_keys[fk] if sk[1] != "DM"}
                reassigned_non_dm = (
                    {sk for sk in reassigned_sdtm_keys[fk] if sk[1] != "DM"}
                    if non_dm_skeys
                    else set()
                )
                legacy_non_dm = non_dm_skeys - reassigned_non_dm
            else:
                dm_skeys = set()
                reassigned_non_dm = set()
                legacy_non_dm = set()

            rewritten_pre_files = _prune_hive_partition_files(
                pre_files,
                excluded_record_ids=excluded_record_ids,
                always_sdtm_keys=dm_skeys | reassigned_non_dm,
                legacy_sdtm_keys=legacy_non_dm,
                pyarrow_module=pyarrow_module,
                storage_engine=storage_engine,
                base_dir=base_dir,
                study_key=study_key,
                form_key=fk,
                as_sdtm=config.as_sdtm,
            )
            pre_set.update(rewritten_pre_files)

            needs_run_dedup = (
                any(cnt > 1 for cnt in active_id_counts[fk].values())
                or bool(voided_ids[fk] & set(active_id_counts[fk]))
                or (
                    config.as_sdtm
                    and fk not in dm_touched_forms
                    and any(sk[1] == "DM" for sk in superseded_sdtm_keys[fk])
                )
            )
            if needs_run_dedup:
                part_dir = Path(base_dir) / f"study_key={study_key}" / f"form_key={fk}"
                run_files = (
                    [pf for pf in sorted(part_dir.rglob("*.parquet")) if pf not in pre_set]
                    if part_dir.exists()
                    else []
                )
                if run_files:
                    pandas_module = _ensure_pandas()
                    frames = [pandas_module.read_parquet(pf, engine="pyarrow") for pf in run_files]
                    combined_run = _concat_tabular_frames(frames)
                    dedup_run, _ = _dedupe_df_by_record_id(
                        combined_run,
                        exclude_ids=voided_ids[fk],
                        study_key=study_key,
                    )
                    dedup_run = _drop_hive_partition_columns(
                        dedup_run,
                        as_sdtm=config.as_sdtm,
                    )
                    if not dedup_run.empty:
                        storage_engine.write_form_table(
                            pyarrow_module.Table.from_pandas(
                                dedup_run.reset_index(drop=True),
                                preserve_index=False,
                            ),
                            base_dir=base_dir,
                            study_key=study_key,
                            form_key=fk,
                        )
                    for pf in run_files:
                        pf.unlink(missing_ok=True)
                        if (
                            pf.parent != part_dir
                            and pf.parent.exists()
                            and not any(pf.parent.iterdir())
                        ):
                            with contextlib.suppress(OSError):
                                pf.parent.rmdir()

    return _on_hive_active, _on_hive_voided, _reconcile_partitions_before_checkpoints


@require_sync_sdk
def export_to_hive_parquet(
    sdk: ImednetSDK,
    study_key: str,
    base_dir: str,
    *,
    use_labels_as_columns: bool = False,
    variable_whitelist: list[str] | None = None,
    form_whitelist: list[int] | None = None,
    chunk_size: int = 5_000,
    quality_gate_enabled: bool = False,
    mask_phi: bool = True,
    max_buffered_records: int | None = None,
    **kwargs: Any,
) -> None:
    """Export Study Records to a Hive-partitioned Parquet directory layout."""
    (
        pyarrow_module,
        config,
        mapper,
        pipeline,
        phi_keys,
        has_native_enrichment,
        storage_engine,
    ) = _prepare_hive_parquet_setup(
        sdk,
        study_key,
        use_labels_as_columns=use_labels_as_columns,
        variable_whitelist=variable_whitelist,
        form_whitelist=form_whitelist,
        chunk_size=chunk_size,
        quality_gate_enabled=quality_gate_enabled,
        mask_phi=mask_phi,
        max_buffered_records=max_buffered_records,
        kwargs=kwargs,
        func_name="export_to_hive_parquet",
    )
    effective_mask_phi = config.mask_phi
    effective_use_labels = config.use_labels_as_columns
    effective_var_whitelist = config.variable_whitelist
    effective_form_whitelist = config.form_whitelist

    if _config_has_streaming_options(config) or config.quality_gate_enabled or config.as_sdtm:
        preserve_rec_id = should_preserve_sdtm_record_id(config)
        contexts, all_variables = _build_form_export_contexts(
            sdk,
            study_key,
            mapper,
            use_labels_as_columns=effective_use_labels,
            variable_whitelist=effective_var_whitelist,
            form_whitelist=effective_form_whitelist,
            mask_phi=effective_mask_phi,
            pipeline=pipeline,
            stream_prefix="hive_parquet",
            custom_stream_prefix=config.stream_name,
            validate_form_key_fn=validate_partition_key,
            as_sdtm=config.as_sdtm,
            sdtm_domain=config.sdtm_domain,
            naming_convention=config.naming_convention,
            preserve_record_id=preserve_rec_id,
        )
        if not contexts:
            if config.standards_profile is not None or config.min_standards_score is not None:
                _stream_records_across_forms(
                    sdk,
                    study_key,
                    config,
                    contexts,
                    all_variables,
                    on_active_batch=lambda _ctx, _batch, _idx: 0,
                )
            return

        preexisting_files: dict[str, list[Path]] = (
            snapshot_hive_partition_files(
                base_dir,
                study_key,
                (ctx.form_key for ctx in contexts),
            )
            if config.idempotent
            else {}
        )
        on_active, on_voided, on_before_checkpoints = _make_hive_streaming_callbacks(
            study_key=study_key,
            base_dir=base_dir,
            config=config,
            contexts=contexts,
            preexisting_files=preexisting_files,
            mapper=mapper,
            pipeline=pipeline,
            phi_keys=phi_keys,
            has_native_enrichment=has_native_enrichment,
            pyarrow_module=pyarrow_module,
            storage_engine=storage_engine,
            preserve_rec_id=preserve_rec_id,
        )
        _stream_records_across_forms(
            sdk,
            study_key,
            config,
            contexts,
            all_variables,
            on_active_batch=on_active,
            on_voided_batch=on_voided,
            on_before_checkpoints=on_before_checkpoints,
        )
        return

    forms = list(sdk.forms.list(study_key=study_key))

    form_filter: dict[str, Any] = (
        {"formId": effective_form_whitelist} if effective_form_whitelist else {}
    )
    all_variables = (
        []
        if effective_form_whitelist is not None and len(effective_form_whitelist) == 0
        else list(sdk.variables.list(study_key=study_key, **form_filter))
    )
    variables_by_form: dict[int, list[Any]] = {}
    for variable in all_variables:
        if variable.form_id is not None:
            variables_by_form.setdefault(variable.form_id, []).append(variable)

    form_specs: list[dict[str, Any]] = []
    for form in forms:
        if form.form_id is None or form.form_key is None:
            continue
        if effective_form_whitelist is not None and form.form_id not in effective_form_whitelist:
            continue
        validate_partition_key(form.form_key)

        variables = variables_by_form.get(form.form_id, [])
        variable_keys = list(
            dict.fromkeys(
                variable.variable_name
                for variable in variables
                if variable.variable_name
                and (
                    effective_var_whitelist is None
                    or variable.variable_name in effective_var_whitelist
                )
            )
        )
        label_map = {
            variable.variable_name: variable.label
            for variable in variables
            if variable.variable_name in variable_keys
        }
        form_specs.append(
            {
                "form_id": form.form_id,
                "form_key": form.form_key,
                "variable_keys": variable_keys,
                "label_map": label_map,
                "record_model": mapper._build_record_model(variable_keys, label_map),
            }
        )

    if not form_specs:
        return

    full_preexisting_files = (
        snapshot_hive_partition_files(
            base_dir,
            study_key,
            (spec["form_key"] for spec in form_specs),
        )
        if config.idempotent
        else {}
    )

    iter_records = getattr(mapper, "_iter_records", None)
    can_stream_single_pass = (
        not isinstance(mapper, NonCallableMock)
        and callable(getattr(mapper, "_parse_records", None))
        and callable(getattr(mapper, "_parse_record", None))
    )
    if can_stream_single_pass and callable(iter_records):
        by_form_id = {spec["form_id"]: spec for spec in form_specs}
        by_form_key = {spec["form_key"]: spec for spec in form_specs}

        def _flush_hive_batch(form_key: str, batch: list[Any], batch_idx: int) -> None:
            spec = by_form_key[form_key]
            parsed_rows, _ = mapper._parse_records(batch, spec["record_model"])
            rows = (
                [pipeline.process(r, mask_phi=effective_mask_phi) for r in parsed_rows]
                if pipeline is not None and not has_native_enrichment
                else parsed_rows
            )
            _write_hive_form_rows(
                rows,
                mapper=mapper,
                variable_keys=spec["variable_keys"],
                label_map=spec["label_map"],
                use_labels_as_columns=effective_use_labels,
                mask_phi=effective_mask_phi,
                phi_keys=phi_keys,
                pyarrow_module=pyarrow_module,
                storage_engine=storage_engine,
                base_dir=base_dir,
                study_key=study_key,
                form_key=form_key,
                skip_empty=True,
                naming_convention=config.naming_convention,
                sdtm_domain=config.sdtm_domain,
                manifest_path=config.manifest_path,
                batch_id=f"{study_key}/{form_key}/{batch_idx}",
            )

        router = BoundedFormBufferRouter(
            [spec["form_key"] for spec in form_specs],
            batch_size=config.batch_size,
            max_buffered_records=config.max_buffered_records,
            on_flush_active=_flush_hive_batch,
        )
        study_extra_filters = (
            {"formId": [spec["form_id"] for spec in form_specs]}
            if effective_form_whitelist is not None
            else None
        )
        for rec in iter_records(study_key, extra_filters=study_extra_filters):
            fid, fk = extract_record_form_ref(rec)
            matched = (
                by_form_id.get(fid)
                if fid is not None and fid in by_form_id
                else (by_form_key.get(fk) if fk is not None else None)
            )
            if matched is not None:
                router.add_active(matched["form_key"], rec)
        router.flush_all()
        if config.idempotent:
            delete_superseded_hive_files(
                full_preexisting_files,
                base_dir=base_dir,
                study_key=study_key,
            )
        return

    iter_parsed_rows = getattr(mapper, "_iter_parsed_rows", None)
    for spec in form_specs:
        if callable(iter_records) and callable(iter_parsed_rows):
            records = iter_records(
                study_key,
                extra_filters={"formId": spec["form_id"]},
            )
            for batch_idx, (parsed_rows, _) in enumerate(
                iter_parsed_rows(records, spec["record_model"])
            ):
                rows = (
                    [pipeline.process(r, mask_phi=effective_mask_phi) for r in parsed_rows]
                    if pipeline is not None and not has_native_enrichment
                    else parsed_rows
                )
                _write_hive_form_rows(
                    rows,
                    mapper=mapper,
                    variable_keys=spec["variable_keys"],
                    label_map=spec["label_map"],
                    use_labels_as_columns=effective_use_labels,
                    mask_phi=effective_mask_phi,
                    phi_keys=phi_keys,
                    pyarrow_module=pyarrow_module,
                    storage_engine=storage_engine,
                    base_dir=base_dir,
                    study_key=study_key,
                    form_key=spec["form_key"],
                    skip_empty=True,
                    naming_convention=config.naming_convention,
                    sdtm_domain=config.sdtm_domain,
                    manifest_path=config.manifest_path,
                    batch_id=f"{study_key}/{spec['form_key']}/{batch_idx}",
                )
            continue

        records = mapper._fetch_records(
            study_key,
            extra_filters={"formId": spec["form_id"]},
        )
        parsed_rows, _ = mapper._parse_records(records, spec["record_model"])
        rows = (
            [pipeline.process(r, mask_phi=effective_mask_phi) for r in parsed_rows]
            if pipeline is not None and not has_native_enrichment
            else parsed_rows
        )
        _write_hive_form_rows(
            rows,
            mapper=mapper,
            variable_keys=spec["variable_keys"],
            label_map=spec["label_map"],
            use_labels_as_columns=effective_use_labels,
            mask_phi=effective_mask_phi,
            phi_keys=phi_keys,
            pyarrow_module=pyarrow_module,
            storage_engine=storage_engine,
            base_dir=base_dir,
            study_key=study_key,
            form_key=spec["form_key"],
            skip_empty=False,
            naming_convention=config.naming_convention,
            sdtm_domain=config.sdtm_domain,
            manifest_path=config.manifest_path,
            batch_id=f"{study_key}/{spec['form_key']}/0",
        )

    if config.idempotent:
        delete_superseded_hive_files(
            full_preexisting_files,
            base_dir=base_dir,
            study_key=study_key,
        )


@require_async_sdk
async def async_export_to_hive_parquet(
    sdk: AsyncImednetSDK | AsyncImednetFacade,
    study_key: str,
    base_dir: str,
    *,
    use_labels_as_columns: bool = False,
    variable_whitelist: list[str] | None = None,
    form_whitelist: list[int] | None = None,
    chunk_size: int = 5_000,
    quality_gate_enabled: bool = False,
    mask_phi: bool = True,
    max_buffered_records: int | None = None,
    **kwargs: Any,
) -> None:
    """Asynchronously export study records to a Hive-partitioned Parquet directory layout."""
    from ..utils.async_bridge import maybe_to_thread

    (
        pyarrow_module,
        config,
        mapper,
        pipeline,
        phi_keys,
        has_native_enrichment,
        storage_engine,
    ) = _prepare_hive_parquet_setup(
        sdk,
        study_key,
        use_labels_as_columns=use_labels_as_columns,
        variable_whitelist=variable_whitelist,
        form_whitelist=form_whitelist,
        chunk_size=chunk_size,
        quality_gate_enabled=quality_gate_enabled,
        mask_phi=mask_phi,
        max_buffered_records=max_buffered_records,
        kwargs=kwargs,
        func_name="async_export_to_hive_parquet",
    )
    preserve_rec_id = should_preserve_sdtm_record_id(config)
    contexts, all_variables = await _async_build_form_export_contexts(
        sdk,
        study_key,
        mapper,
        use_labels_as_columns=config.use_labels_as_columns,
        variable_whitelist=config.variable_whitelist,
        form_whitelist=config.form_whitelist,
        mask_phi=config.mask_phi,
        pipeline=pipeline,
        stream_prefix="hive_parquet",
        custom_stream_prefix=config.stream_name,
        validate_form_key_fn=validate_partition_key,
        as_sdtm=config.as_sdtm,
        sdtm_domain=config.sdtm_domain,
        naming_convention=config.naming_convention,
        preserve_record_id=preserve_rec_id,
    )
    if not contexts:
        if config.standards_profile is not None or config.min_standards_score is not None:
            await _async_stream_records_across_forms(
                sdk,
                study_key,
                config,
                contexts,
                all_variables,
                on_active_batch=lambda _ctx, _batch, _idx: 0,
            )
        return

    preexisting_files: dict[str, list[Path]] = (
        await maybe_to_thread(
            snapshot_hive_partition_files,
            base_dir,
            study_key,
            [ctx.form_key for ctx in contexts],
        )
        if config.idempotent
        else {}
    )
    on_active, on_voided, on_before_checkpoints = _make_hive_streaming_callbacks(
        study_key=study_key,
        base_dir=base_dir,
        config=config,
        contexts=contexts,
        preexisting_files=preexisting_files,
        mapper=mapper,
        pipeline=pipeline,
        phi_keys=phi_keys,
        has_native_enrichment=has_native_enrichment,
        pyarrow_module=pyarrow_module,
        storage_engine=storage_engine,
        preserve_rec_id=preserve_rec_id,
    )
    await _async_stream_records_across_forms(
        sdk,
        study_key,
        config,
        contexts,
        all_variables,
        on_active_batch=on_active,
        on_voided_batch=on_voided,
        on_before_checkpoints=on_before_checkpoints,
    )


def _validate_directory_path(path: str) -> None:
    """Validate directory path to reject null bytes and control characters."""
    if not isinstance(path, str) or not path.strip():
        raise ValueError("Directory path must be a non-empty string.")
    if any(ord(c) < 32 or ord(c) == 127 for c in path):
        raise ValueError(
            f"Invalid directory path: {path!r}. Path must not contain null bytes or control characters."
        )


def hive_parquet_query(base_dir: str) -> str:
    """Return the DuckDB read_parquet query string for the given Hive base directory."""
    _validate_directory_path(base_dir)
    clean_base_dir = base_dir.rstrip("/\\")
    if not clean_base_dir and base_dir.startswith(("/", "\\")):
        clean_base_dir = "/"
    escaped_base_dir = clean_base_dir.replace("'", "''")
    return (
        f"SELECT * FROM read_parquet('{escaped_base_dir}/**/*.parquet', "  # noqa: S608  # Validated and single-quote escaped path for DuckDB read_parquet
        "hive_partitioning = true, union_by_name = true)"
    )


__all__ = ["async_export_to_hive_parquet", "export_to_hive_parquet", "hive_parquet_query"]
