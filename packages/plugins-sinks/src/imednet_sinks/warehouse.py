# pylint: disable=duplicate-code
"""Snowflake warehouse export sink.

This module implements the **warehouse export path** for a Snowflake
destination.  Study records are:

1. Written to Parquet files in a local staging directory (one file per batch).
2. Uploaded to the configured Snowflake internal stage via ``PUT``.
3. Bulk-loaded into the target table with ``COPY INTO ... FROM @<stage>``.

This two-phase approach decouples data preparation from bulk ingestion,
allows the Parquet files to be independently audited or re-uploaded, and
leverages Snowflake's native columnar loader for best throughput.

Manifest
--------
After each successful ``COPY INTO``, a manifest entry is appended to
``SinkConfig.extra["manifest_path"]`` (if provided):

.. code-block:: json

    {
        "batch_id":   "MYSTUDY/FORM1/0",
        "stage_path": "@MY_STAGE/imednet/MYSTUDY/FORM1/batch_0.parquet",
        "row_count":  500,
        "loaded_at":  "2024-01-15T12:00:00Z"
    }

Optional dependencies
---------------------
* ``snowflake-connector-python`` (``pip install 'imednet[snowflake]'``)
* ``pyarrow`` (included in ``imednet[snowflake]``)

Both are imported lazily at connection / write time.

Idempotency
-----------
When ``SinkConfig.idempotent`` is ``True`` (default) the sink overwrites
staged Parquet files (``PUT ... OVERWRITE = TRUE``), bulk-loads each batch
into a temporary staging table, and executes ``MERGE INTO`` keyed on
``(study_key, record_id)`` so that modified Study Records update in place
without creating duplicate rows.  Set ``idempotent = False`` to load batches
directly into the target table via ``COPY INTO ... FORCE = TRUE``.

Usage
-----
.. code-block:: python

    import os
    from imednet import ImednetSDK
    from imednet.spi.sink_base import iter_batches
    from imednet_sinks import SnowflakeExportSink, SnowflakeSinkConfig

    sdk = ImednetSDK(
        api_key=os.environ["IMEDNET_API_KEY"],
        security_key=os.environ["IMEDNET_SECURITY_KEY"],
    )
    records = list(sdk.records.list(study_key="MYSTUDY"))

    config = SnowflakeSinkConfig(
        study_key="MYSTUDY",
        account="myorg-myaccount",
        user="loader",
        password=os.environ["SNOWFLAKE_PASSWORD"],  # keep credentials out of source code
        database="IMEDNET_DB",
        schema="PUBLIC",
        warehouse="COMPUTE_WH",
        stage="MY_STAGE",
        table="RECORDS",
        stage_prefix="imednet",
        local_staging_dir="/tmp/imednet_stage",
    )
    with SnowflakeExportSink(config=config) as sink:
        for i, batch in enumerate(iter_batches(records, config.batch_size)):
            sink.write_batch(batch, batch_id=f"MYSTUDY/FORM1/{i}")
"""

from __future__ import annotations

import functools
import json
import logging
import os
import re
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any, Self
from unittest.mock import NonCallableMock

from imednet.errors import ExportBatchError, ExportConfigurationError
from imednet.spi.facade import AsyncImednetFacade, ImednetFacade
from imednet.spi.sink_base import _require_optional_dep, is_record_deleted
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
    format_nested_variable_name,
    format_variable_name,
    get_or_build_sink_mapper,
    get_or_create_sdtm_lineage_session,
    normalize_sink_value,
    prefix_colliding_variable_name,
    redact_batch_records,
    rehydrate_sdtm_lineage,
    resolve_form_sdtm_domain,
    resolve_sdtm_domain,
    resolve_sink_phi_keys,
    resolve_voided_sdtm_keys,
    run_streaming_export,
    should_preserve_sdtm_record_id,
)
from imednet.spi.utils import (
    SensitivityRegistry,
    build_study_sensitivity_registry,
    flatten,
    global_sensitivity_registry,
    is_async_facade,
    mask_clinical_phi,
    maybe_to_thread,
)

logger = logging.getLogger(__name__)

_IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z0-9_$]+$")
_FLATTENED_PART_PATTERN = re.compile(r"^([A-Za-z0-9_$]+)((?:\[\d+\])*)$")
_PREFIX_PATTERN = re.compile(r"^[A-Za-z0-9_./-]+$")
_BATCH_UNSAFE_PATTERN = re.compile(r"[^A-Za-z0-9_]+")
_FIRST_CAP_RE = re.compile(r"(.)([A-Z][a-z]+)")
_ALL_CAP_RE = re.compile(r"([a-z0-9])([A-Z])")
_WATERMARK_SEED_DOMAIN_CHUNK_SIZE = 100
_WAREHOUSE_RECORD_COLUMNS: tuple[str, ...] = (
    "study_key",
    "interval_id",
    "form_id",
    "form_key",
    "site_id",
    "record_id",
    "record_oid",
    "record_type",
    "record_status",
    "deleted",
    "date_created",
    "date_modified",
    "subject_id",
    "subject_oid",
    "subject_key",
    "visit_id",
    "parent_record_id",
    "record_data",
    "last_updated",
    "keywords",
)
_RECORD_METADATA_KEYS: frozenset[str] = frozenset(_WAREHOUSE_RECORD_COLUMNS)
_BIGINT_METADATA_COLUMNS: frozenset[str] = frozenset(
    {
        "interval_id",
        "form_id",
        "site_id",
        "record_id",
        "subject_id",
        "visit_id",
        "parent_record_id",
    }
)


def _quote_identifier(ident: str) -> str:
    """Safely quote a Snowflake SQL identifier with double quotes."""
    escaped = ident.replace('"', '""')
    return f'"{escaped}"'


@functools.lru_cache(maxsize=2048)
def _to_warehouse_snake_case(name: str) -> str:
    """Convert an identifier segment into lowercase snake_case."""
    s1 = _FIRST_CAP_RE.sub(r"\1_\2", name)
    return _ALL_CAP_RE.sub(r"\1_\2", s1).lower()


@dataclass
class SnowflakeSinkConfig(SinkConfig):
    """Configuration for :class:`SnowflakeExportSink`.

    Parameters
    ----------
    account:
        Snowflake account identifier (``<org>-<account>`` or legacy format).
    user:
        Snowflake user name.
    password:
        Snowflake password.  Never logged.
    database:
        Target database.
    schema:
        Target schema.
    warehouse:
        Virtual warehouse used for the ``COPY INTO`` command.
    stage:
        Snowflake internal stage name (e.g. ``"MY_STAGE"``).
    table:
        Destination table name inside *database*.*schema*.
    stage_prefix:
        Path prefix inside the stage (default ``"imednet"``).
    prefix:
        Optional alias for ``stage_prefix``.
    local_staging_dir:
        Local directory used to write Parquet files before ``PUT``.
        Defaults to a temporary directory created by :mod:`tempfile`.
    manifest_path:
        Optional path to a JSON-lines file where each loaded batch is
        recorded.
    hard_delete:
        When ``True`` (with ``idempotent=True`` and ``include_deleted=True``),
        matched records with ``deleted=True`` are deleted from the target table
        during ``MERGE INTO`` rather than retained as ``deleted=True`` tombstones.
        When ``include_deleted=False`` (default), voided records are routed to
        :meth:`SnowflakeExportSink.reconcile_deleted`.
    """

    account: str = ""
    user: str = ""
    password: str = field(default="", repr=False)
    database: str = ""
    schema: str = "PUBLIC"  # type: ignore[assignment]
    warehouse: str = ""
    stage: str = ""
    table: str = ""
    stage_prefix: str = "imednet"
    prefix: str | None = None
    local_staging_dir: str | os.PathLike[str] | None = None
    manifest_path: str | os.PathLike[str] | None = None
    hard_delete: bool = False

    def __post_init__(self) -> None:
        """Validate configuration parameters."""
        super().__post_init__()
        if not isinstance(self.hard_delete, bool):
            raise ExportConfigurationError(
                "SnowflakeSinkConfig parameter 'hard_delete' must be a boolean."
            )
        if self.prefix is not None:
            self.stage_prefix = self.prefix
        self.validate_identifiers(require_coordinates=False)

    def validate_identifiers(self, *, require_coordinates: bool = False) -> None:
        """Validate Snowflake database coordinates and stage prefix against strict patterns."""
        coordinates = {
            "database": self.database,
            "schema": self.schema,
            "warehouse": self.warehouse,
            "stage": self.stage,
            "table": self.table,
        }
        for name, value in coordinates.items():
            if value:
                if not _IDENTIFIER_PATTERN.match(value):
                    raise ExportConfigurationError(
                        f"SnowflakeSinkConfig parameter '{name}' contains invalid characters: {value!r}"
                    )
            elif require_coordinates:
                raise ExportConfigurationError(
                    f"SnowflakeSinkConfig parameter '{name}' must be non-empty."
                )

        prefix_val = self.stage_prefix
        if prefix_val:
            if not _PREFIX_PATTERN.match(prefix_val):
                raise ExportConfigurationError(
                    f"SnowflakeSinkConfig parameter 'stage_prefix' contains invalid characters: {prefix_val!r}"
                )
        elif require_coordinates:
            raise ExportConfigurationError(
                "SnowflakeSinkConfig parameter 'stage_prefix' must be non-empty."
            )

    _validate_identifiers = validate_identifiers


_SCALAR_CLASSES = (str, int, float, bool, type(None))


def _needs_warehouse_normalization(value: Any) -> bool:
    """Return True when *value* contains nested models, tuples, enums, or non-str dict keys."""
    cls = value.__class__
    if cls in _SCALAR_CLASSES:
        return False
    if cls is dict:
        for k, v in value.items():
            if k.__class__ is not str or (
                v.__class__ not in _SCALAR_CLASSES and _needs_warehouse_normalization(v)
            ):
                return True
        return False
    if cls is list:
        return any(
            item.__class__ not in _SCALAR_CLASSES and _needs_warehouse_normalization(item)
            for item in value
        )
    if cls is tuple or isinstance(value, Enum):
        return True
    if callable(getattr(cls, "model_dump", None)):
        return True
    return isinstance(value, (dict, list, tuple))


def _normalize_warehouse_value(value: Any) -> Any:
    """Recursively normalize Pydantic models, enums, and tuples into plain containers."""
    return normalize_sink_value(value)


@functools.lru_cache(maxsize=2048)
def _validate_variable_key_segments(raw_key: str) -> tuple[tuple[str, str], ...]:
    """Validate dot- and list-index-delimited variable key segments against ``_IDENTIFIER_PATTERN``."""
    if not isinstance(raw_key, str) or not raw_key:
        raise ExportConfigurationError(
            f"Warehouse column name contains invalid characters: {raw_key!r}"
        )
    parts = raw_key.split(".")
    if any(not part for part in parts):
        raise ExportConfigurationError(
            f"Warehouse column name contains invalid characters: {raw_key!r}"
        )
    parsed: list[tuple[str, str]] = []
    for part in parts:
        match = _FLATTENED_PART_PATTERN.match(part)
        if match is None:
            raise ExportConfigurationError(
                f"Warehouse column name contains invalid characters: {raw_key!r}"
            )
        base, indices = match.groups()
        parsed.append((base, indices))
    return tuple(parsed)


def _validate_nested_variable_keys(value: Any) -> None:
    """Validate all dictionary keys in *value* prior to flattening so empty unsafe keys still fail."""
    cls = value.__class__
    if cls is dict or isinstance(value, Mapping):
        for k, v in value.items():
            _validate_variable_key_segments(k if k.__class__ is str else str(k))
            v_cls = v.__class__
            if v_cls not in _SCALAR_CLASSES and (
                v_cls in (dict, list, tuple) or isinstance(v, Mapping)
            ):
                _validate_nested_variable_keys(v)
    elif cls in (list, tuple) or isinstance(value, (list, tuple)):
        for item in value:
            item_cls = item.__class__
            if item_cls not in _SCALAR_CLASSES and (
                item_cls in (dict, list, tuple) or isinstance(item, Mapping)
            ):
                _validate_nested_variable_keys(item)


@functools.lru_cache(maxsize=2048)
def _normalize_variable_column(raw_key: str, metadata_keys: frozenset[str]) -> str:
    """Normalize a flattened clinical variable key and prefix ``Record`` metadata collisions with ``var_``."""
    parsed = _validate_variable_key_segments(raw_key)
    if "$" in raw_key:
        normalized_parts: list[str] = []
        for base, indices in parsed:
            snake_base = _to_warehouse_snake_case(base)
            idx_suffix = indices.replace("[", "_").replace("]", "") if indices else ""
            normalized_parts.append(f"{snake_base}{idx_suffix}")
        base_col = "_".join(normalized_parts)
    else:
        base_col = format_nested_variable_name(raw_key, "snake_case")
    metadata_lower = frozenset(m.lower() for m in metadata_keys)
    col = prefix_colliding_variable_name(base_col, metadata_lower, convention="snake_case")
    if not _IDENTIFIER_PATTERN.match(col):
        raise ExportConfigurationError(
            f"Warehouse column name contains invalid characters: {raw_key!r}"
        )
    return col


@functools.lru_cache(maxsize=2048)
def _normalize_variable_column_for_convention(
    raw_key: str,
    metadata_keys: frozenset[str],
    naming_convention: str | None = None,
    sdtm_domain: str | None = None,
) -> str:
    """Normalize a flattened variable key according to *naming_convention*."""
    if naming_convention in (None, "snake_case"):
        return _normalize_variable_column(raw_key, metadata_keys)
    parsed = _validate_variable_key_segments(raw_key)
    if "$" in raw_key:
        parts: list[str] = []
        for idx, (base, indices) in enumerate(parsed):
            seg_dom = sdtm_domain if idx == len(parsed) - 1 else None
            conv_base = (
                base
                if "$" in base
                else format_variable_name(base, naming_convention, domain=seg_dom)
            )
            if naming_convention == "camelCase" and idx > 0 and conv_base:
                conv_base = conv_base[0].upper() + conv_base[1:]
            idx_suffix = indices.replace("[", "_").replace("]", "") if indices else ""
            parts.append(f"{conv_base}{idx_suffix}")
        base_col = "".join(parts) if naming_convention == "camelCase" else "_".join(parts)
    else:
        base_col = format_nested_variable_name(
            raw_key,
            naming_convention,
            domain=sdtm_domain,
        )
    metadata_lower = frozenset(m.lower() for m in metadata_keys)
    col = prefix_colliding_variable_name(
        base_col,
        metadata_lower,
        convention=naming_convention,
    )
    if not _IDENTIFIER_PATTERN.match(col):
        raise ExportConfigurationError(
            f"Warehouse column name contains invalid characters: {raw_key!r}"
        )
    return col


def _contains_empty_dict(value: dict[str, Any]) -> bool:
    """Return True when *value* is empty or recursively contains an empty dict."""
    if not value:
        return True
    return any(isinstance(v, dict) and _contains_empty_dict(v) for v in value.values())


def _omit_empty_structs(row: dict[str, Any]) -> dict[str, Any]:
    """Omit empty nested dictionaries so PyArrow never infers zero-field struct columns."""
    if not any(isinstance(v, dict) and _contains_empty_dict(v) for v in row.values()):
        return row
    cleaned: dict[str, Any] = {}
    for k, v in row.items():
        if isinstance(v, dict):
            if not v:
                continue
            nested = _omit_empty_structs(v)
            if not nested:
                continue
            cleaned[k] = nested
        else:
            cleaned[k] = v
    return cleaned


def _has_sensitive_record_metadata(registry: SensitivityRegistry | None = None) -> bool:
    """Return True if any canonical ``Record`` metadata key is marked sensitive."""
    active_registry = global_sensitivity_registry if registry is None else registry
    return any(active_registry.is_sensitive(k) for k in _RECORD_METADATA_KEYS if k != "record_data")


_DEFAULT_VAR_COL_CACHE: dict[str, str] = {}
_DEFAULT_PREFORMATTED_COL_CACHE: dict[str, tuple[str, str]] = {}


def _post_process_warehouse(
    row: dict[str, Any],
    *,
    mask_phi: bool = True,
    _record_data_masked: bool = False,
    _sensitive_metadata: bool | None = None,
    _record_data_validated: bool = False,
    _keys_already_formatted: bool = False,
    naming_convention: str | None = None,
    sdtm_domain: str | None = None,
    study_key: str | None = None,
    config: SinkConfig | None = None,
    registry: SensitivityRegistry | None = None,
) -> dict[str, Any]:
    """Apply PHI masking, flatten ``record_data`` variables, and protect metadata columns."""
    if naming_convention is None and "record_data" not in row:
        if "recordData" in row and ("studyKey" in row or "recordId" in row):
            naming_convention = "camelCase"
            rd_probe = row.get("recordData")
            if isinstance(rd_probe, Mapping) and all(
                isinstance(k, str)
                and "." not in k
                and "[" not in k
                and k == format_variable_name(k, "camelCase")
                for k in rd_probe
            ):
                _keys_already_formatted = True
        elif "RECORD_DATA" in row and ("STUDYID" in row or "RECORD_ID" in row):
            naming_convention = "sdtm"
            rd_probe = row.get("RECORD_DATA")
            if isinstance(rd_probe, Mapping) and all(
                isinstance(k, str)
                and "." not in k
                and "[" not in k
                and k == k.upper()
                and _IDENTIFIER_PATTERN.match(k) is not None
                for k in rd_probe
            ):
                _keys_already_formatted = True
    is_default_conv = naming_convention in (None, "snake_case")
    rd_key = (
        "record_data"
        if is_default_conv
        else ("recordData" if naming_convention == "camelCase" else "RECORD_DATA")
    )
    kw_key = "KEYWORDS" if naming_convention == "sdtm" else "keywords"

    has_nested_dict = False
    for k, v in row.items():
        if k == rd_key:
            continue
        v_cls = v.__class__
        if v_cls not in _SCALAR_CLASSES:
            if k == kw_key and v_cls is list and not v:
                row[k] = "[]"
                continue
            if isinstance(v, Enum):
                row[k] = v.value if v.value.__class__ is str else str(v)
                continue
            if _needs_warehouse_normalization(v):
                norm_v = _normalize_warehouse_value(v)
                row[k] = norm_v
                if k != kw_key and (norm_v.__class__ is dict or isinstance(norm_v, dict)):
                    has_nested_dict = True
            elif k != kw_key and (v_cls is dict or isinstance(v, dict)):
                has_nested_dict = True

    base_meta = (
        _RECORD_METADATA_KEYS
        if is_default_conv
        else frozenset(
            format_variable_name(c, naming_convention, is_metadata=True)
            for c in _WAREHOUSE_RECORD_COLUMNS
        )
    )
    extra_meta: list[str] = (
        []
        if row.keys() <= base_meta
        else [k for k in row if k not in base_meta and isinstance(k, str)]
    )

    active_registry: SensitivityRegistry | None = None
    need_row_mask = False
    if mask_phi:
        active_registry = (
            registry
            if registry is not None
            else build_study_sensitivity_registry(
                resolve_sink_phi_keys(study_key, config=config, records=[row])
            )
        )
        if not _record_data_masked:
            need_row_mask = True
        else:
            sensitive_meta = (
                _has_sensitive_record_metadata(active_registry)
                if _sensitive_metadata is None
                else _sensitive_metadata
            )
            need_row_mask = sensitive_meta or bool(
                extra_meta and any(active_registry.is_sensitive(k) for k in extra_meta)
            )

    rd_normalized = False
    if need_row_mask:
        rd_raw = row.get(rd_key)
        if (
            rd_raw is not None
            and rd_raw.__class__ not in _SCALAR_CLASSES
            and _needs_warehouse_normalization(rd_raw)
        ):
            row[rd_key] = _normalize_warehouse_value(rd_raw)
        rd_normalized = True
        masked_row: dict[str, Any] = mask_clinical_phi(row, registry=active_registry)
    else:
        masked_row = row

    metadata_keys = base_meta | frozenset(extra_meta) if extra_meta else base_meta

    has_nested_flat_vars = False
    raw_payload = masked_row.get(rd_key)
    flat_vars: dict[str, Any] = {}
    if raw_payload is None:
        masked_row[rd_key] = "{}"
    elif raw_payload.__class__ is str or isinstance(raw_payload, str):
        masked_row[rd_key] = raw_payload
        try:
            parsed_payload = json.loads(raw_payload)
        except ValueError:
            parsed_payload = None
        if isinstance(parsed_payload, Mapping) and parsed_payload:
            if mask_phi:
                masked_parsed = mask_clinical_phi(dict(parsed_payload), registry=active_registry)
                masked_row[rd_key] = json.dumps(masked_parsed, default=str)
            else:
                masked_parsed = dict(parsed_payload)
            _validate_nested_variable_keys(masked_parsed)
            has_nested_flat_vars = True
            flat_vars = flatten(masked_parsed)
    elif raw_payload.__class__ is dict or isinstance(raw_payload, Mapping):
        payload_dict: dict[str, Any] = (
            raw_payload if raw_payload.__class__ is dict else dict(raw_payload)
        )
        if payload_dict:
            has_nested_payload = False
            all_json_primitives = True
            needs_rd_norm = False
            for pk, pv in payload_dict.items():
                if not rd_normalized and pk.__class__ is not str:
                    needs_rd_norm = True
                pv_cls = pv.__class__
                if pv_cls not in _SCALAR_CLASSES:
                    all_json_primitives = False
                    if not rd_normalized and _needs_warehouse_normalization(pv):
                        needs_rd_norm = True
                    elif pv_cls in (dict, list, tuple) or isinstance(pv, Mapping):
                        has_nested_payload = True
            if needs_rd_norm:
                payload_dict = _normalize_warehouse_value(payload_dict)
                has_nested_payload = any(
                    v.__class__ not in _SCALAR_CLASSES
                    and (v.__class__ in (dict, list, tuple) or isinstance(v, Mapping))
                    for v in payload_dict.values()
                )
            if not _record_data_validated:
                _validate_nested_variable_keys(payload_dict)
            masked_row[rd_key] = (
                json.dumps(payload_dict)
                if all_json_primitives and not needs_rd_norm
                else json.dumps(payload_dict, default=str)
            )
            has_nested_flat_vars = has_nested_payload
            flat_vars = flatten(payload_dict) if has_nested_payload else payload_dict
        else:
            masked_row[rd_key] = "{}"
    else:
        if not rd_normalized and _needs_warehouse_normalization(raw_payload):
            raw_payload = _normalize_warehouse_value(raw_payload)
        masked_row[rd_key] = json.dumps(raw_payload, default=str)

    keywords = masked_row.get(kw_key)
    if keywords.__class__ not in _SCALAR_CLASSES and isinstance(keywords, (list, dict, tuple)):
        masked_row[kw_key] = json.dumps(keywords, default=str)

    is_default_base_meta = is_default_conv and not extra_meta
    metadata_lower = (
        _RECORD_METADATA_KEYS
        if is_default_base_meta
        else frozenset(m.lower() for m in metadata_keys)
    )
    used_lower: set[str] = (
        set(masked_row)
        if is_default_base_meta
        else {k.lower() for k in masked_row if isinstance(k, str)}
    )
    default_col_cache = _DEFAULT_VAR_COL_CACHE if is_default_base_meta else None
    default_preformatted_cache = _DEFAULT_PREFORMATTED_COL_CACHE if is_default_base_meta else None
    for var_key, var_val in flat_vars.items():
        if isinstance(var_val, dict) and not var_val:
            continue
        cached_pre = (
            default_preformatted_cache.get(var_key)
            if (
                default_preformatted_cache is not None
                and _keys_already_formatted
                and not has_nested_flat_vars
                and var_key.__class__ is str
            )
            else None
        )
        if cached_pre is not None:
            base_col, base_lower = cached_pre
            if base_lower not in used_lower:
                used_lower.add(base_lower)
                col_name = base_col
            else:
                col_name = prefix_colliding_variable_name(
                    var_key,
                    metadata_lower,
                    convention=naming_convention,
                    used_lower=used_lower,
                )
        elif (
            _keys_already_formatted
            and not has_nested_flat_vars
            and isinstance(var_key, str)
            and "." not in var_key
            and "[" not in var_key
        ):
            if not _IDENTIFIER_PATTERN.match(var_key):
                raise ExportConfigurationError(
                    f"Warehouse column name contains invalid characters: {var_key!r}"
                )
            if default_preformatted_cache is not None and var_key.__class__ is str:
                base_col = prefix_colliding_variable_name(
                    var_key,
                    metadata_lower,
                    convention=naming_convention,
                )
                if len(default_preformatted_cache) < 2048:
                    default_preformatted_cache[var_key] = (base_col, base_col.lower())
            col_name = prefix_colliding_variable_name(
                var_key,
                metadata_lower,
                convention=naming_convention,
                used_lower=used_lower,
            )
        else:
            if default_col_cache is not None:
                col_name_cached = default_col_cache.get(var_key)
                if col_name_cached is None:
                    base_col = _normalize_variable_column(var_key, _RECORD_METADATA_KEYS)
                    if len(default_col_cache) < 2048:
                        default_col_cache[var_key] = base_col
                else:
                    base_col = col_name_cached
            elif is_default_conv:
                base_col = _normalize_variable_column(var_key, metadata_keys)
            else:
                base_col = _normalize_variable_column_for_convention(
                    var_key,
                    metadata_keys,
                    naming_convention=naming_convention,
                    sdtm_domain=sdtm_domain,
                )
            if base_col.lower() in used_lower:
                col_name = prefix_colliding_variable_name(
                    base_col,
                    metadata_lower,
                    convention=naming_convention,
                    used_lower=used_lower,
                )
            else:
                used_lower.add(base_col.lower())
                col_name = base_col
        val_cls = var_val.__class__
        if val_cls in _SCALAR_CLASSES:
            masked_row[col_name] = var_val
        elif isinstance(var_val, Enum):
            masked_row[col_name] = var_val.value if var_val.value.__class__ is str else str(var_val)
        elif isinstance(var_val, (dict, list, tuple)):
            masked_row[col_name] = json.dumps(var_val, default=str)
        else:
            masked_row[col_name] = var_val

    if has_nested_dict:
        return _omit_empty_structs(masked_row)
    return masked_row


def _post_process_warehouse_sdtm(
    row: dict[str, Any],
    *,
    mask_phi: bool = True,
    _already_masked: bool = False,
) -> dict[str, Any]:
    """Normalize and validate an SDTM domain row for Snowflake Parquet staging."""
    normalized = _normalize_warehouse_value(row)
    if mask_phi and not _already_masked:
        normalized = redact_batch_records(normalized, mask_phi=True, as_sdtm=True)
    cleaned: dict[str, Any] = {}
    used_lower: set[str] = set()
    for col, val in normalized.items():
        if not isinstance(col, str) or not _IDENTIFIER_PATTERN.match(col):
            raise ExportConfigurationError(
                f"Warehouse column name contains invalid characters: {col!r}"
            )
        if isinstance(val, dict) and not val:
            continue
        unique_col = prefix_colliding_variable_name(
            col,
            convention="sdtm",
            used_lower=used_lower,
        )
        if isinstance(val, (dict, list, tuple)):
            cleaned[unique_col] = json.dumps(val, default=str)
        else:
            cleaned[unique_col] = val
    return _omit_empty_structs(cleaned)


def _post_process_warehouse_mapped(row: dict[str, Any]) -> dict[str, Any]:
    """Post-process a ``CentralizedMapper`` row whose ``record_data`` was already PHI-masked."""
    return _post_process_warehouse(row, mask_phi=True, _record_data_masked=True)


def _post_process_warehouse_unmasked(row: dict[str, Any]) -> dict[str, Any]:
    """Flatten ``record_data`` variables for Parquet staging without PHI masking."""
    return _post_process_warehouse(row, mask_phi=False)


def _scalar_family(value: Any) -> str:
    """Classify scalar values into Arrow-compatible type families."""
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, Decimal):
        return "decimal"
    if isinstance(value, (int, float)):
        return "num"
    if isinstance(value, str):
        return "str"
    if isinstance(value, datetime):
        return "datetime"
    if isinstance(value, date):
        return "date"
    if isinstance(value, (dict, list, tuple)):
        return "json"
    return "other"


_EXACT_SCALAR_FAMILIES: dict[type[Any], str] = {
    str: "str",
    int: "num",
    float: "num",
    bool: "bool",
    Decimal: "decimal",
    datetime: "datetime",
    date: "date",
    dict: "json",
    list: "json",
    tuple: "json",
}


def _coerce_cell_to_str(val: Any) -> str:
    """Convert a conflicting non-null cell value into a string for Arrow coercion."""
    if isinstance(val, (dict, list, tuple)):
        return json.dumps(val, default=str)
    if isinstance(val, Enum):
        return val.value if val.value.__class__ is str else str(val)
    return str(val)


_UNSEEN_CELL = object()
_MIXED_CELL_CLS = object()


def _harmonize_tabular_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Align column keys across heterogeneous form rows and coerce conflicting scalar types."""
    if not rows:
        return rows

    ordered_cols: list[str] = []
    col_exact_cls: dict[str, Any] = {}
    col_families: dict[str, str | None] = {}
    exact_families = _EXACT_SCALAR_FAMILIES
    unseen = _UNSEEN_CELL
    mixed_cls = _MIXED_CELL_CLS

    for row in rows:
        for col, val in row.items():
            expected_cls = col_exact_cls.get(col, unseen)
            if val is None:
                if expected_cls is unseen:
                    ordered_cols.append(col)
                    col_exact_cls[col] = None
                    col_families[col] = None
                continue
            v_cls = val.__class__
            if v_cls is expected_cls:
                continue
            if expected_cls is unseen:
                ordered_cols.append(col)
                fam = exact_families.get(v_cls)
                if fam is None:
                    fam = _scalar_family(val)
                    col_exact_cls[col] = mixed_cls
                elif fam == "json":
                    col_exact_cls[col] = mixed_cls
                else:
                    col_exact_cls[col] = v_cls
                col_families[col] = "coerce" if fam == "json" else fam
            elif expected_cls is None:
                fam = exact_families.get(v_cls)
                if fam is None:
                    fam = _scalar_family(val)
                    col_exact_cls[col] = mixed_cls
                elif fam == "json":
                    col_exact_cls[col] = mixed_cls
                else:
                    col_exact_cls[col] = v_cls
                col_families[col] = "coerce" if fam == "json" else fam
            else:
                col_exact_cls[col] = mixed_cls
                prev = col_families[col]
                if prev == "other":
                    continue
                fam = exact_families.get(v_cls)
                if fam is None:
                    fam = _scalar_family(val)
                if fam == "other":
                    col_families[col] = "other"
                elif prev != "coerce" and (fam == "json" or fam != prev):
                    col_families[col] = "coerce"

    coerce_to_str: set[str] = {col for col, state in col_families.items() if state == "coerce"}
    first_row = rows[0]
    needs_first_align = len(first_row) < len(ordered_cols)

    if not coerce_to_str:
        if not needs_first_align:
            return rows
        aligned_first = dict(first_row)
        for col in ordered_cols[len(first_row) :]:
            aligned_first[col] = None
        return [aligned_first, *rows[1:]]

    aligned_first = dict(first_row)
    for col in coerce_to_str:
        val = aligned_first.get(col)
        if val is not None and val.__class__ is not str:
            aligned_first[col] = _coerce_cell_to_str(val)
    if needs_first_align:
        for col in ordered_cols[len(first_row) :]:
            aligned_first[col] = None

    harmonized: list[dict[str, Any]] = [aligned_first]
    for row in rows[1:]:
        copied: dict[str, Any] | None = None
        for col in coerce_to_str:
            val = row.get(col)
            if val is not None and val.__class__ is not str:
                if copied is None:
                    copied = dict(row)
                copied[col] = _coerce_cell_to_str(val)
        harmonized.append(row if copied is None else copied)
    return harmonized


def _resolve_merge_columns(arrow_table: Any) -> list[str]:
    """Resolve and validate column identifiers from *arrow_table* for DDL and MERGE INTO generation."""
    raw_cols = getattr(arrow_table, "column_names", None)
    if (
        isinstance(raw_cols, (list, tuple))
        and raw_cols
        and all(isinstance(col, str) for col in raw_cols)
    ):
        columns = list(raw_cols)
    else:
        columns = list(_WAREHOUSE_RECORD_COLUMNS)

    deduped: list[str] = []
    seen_upper: set[str] = set()
    for col in columns:
        if not _IDENTIFIER_PATTERN.match(col):
            raise ExportConfigurationError(
                f"Warehouse column name contains invalid characters: {col!r}"
            )
        upper = col.upper()
        if upper not in seen_upper:
            seen_upper.add(upper)
            deduped.append(col)
    return deduped


def _resolve_column_types(arrow_table: Any, columns: Sequence[str]) -> dict[str, str]:
    """Map Arrow schema fields to Snowflake SQL column data types."""
    schema = getattr(arrow_table, "schema", None)
    field_lookup = getattr(schema, "field", None) if schema is not None else None
    resolved: dict[str, str] = {}

    for col in columns:
        sf_type: str | None = None
        if callable(field_lookup):
            try:
                arrow_field = field_lookup(col)
                raw_type = getattr(arrow_field, "type", None)
                type_name = str(raw_type).lower() if raw_type is not None else ""
            except Exception:
                type_name = ""

            if type_name == "bool":
                sf_type = "BOOLEAN"
            elif type_name.startswith(("int", "uint")):
                sf_type = "BIGINT"
            elif type_name.startswith("decimal"):
                scale = getattr(raw_type, "scale", None)
                if isinstance(scale, int) and 0 <= scale <= 37:
                    sf_type = f"NUMBER(38, {scale})"
                else:
                    sf_type = "NUMBER(38, 9)"
            elif type_name.startswith(("float", "double", "halffloat")):
                sf_type = "FLOAT"
            elif type_name.startswith("timestamp"):
                sf_type = "TIMESTAMP_TZ"
            elif type_name.startswith("date"):
                sf_type = "DATE"
            elif type_name in ("string", "large_string", "utf8", "large_utf8"):
                sf_type = "VARCHAR"

        if sf_type is None:
            if col == "deleted":
                sf_type = "BOOLEAN"
            elif col in _BIGINT_METADATA_COLUMNS or col == "RECORD_ID":
                sf_type = "BIGINT"
            else:
                sf_type = "VARCHAR"
        resolved[col] = sf_type

    return resolved


def _canonical_snowflake_type(dtype: str) -> str:
    """Normalize a Snowflake SQL or ``INFORMATION_SCHEMA`` ``DATA_TYPE`` into a canonical family."""
    upper = dtype.strip().upper()
    base = upper.split("(", 1)[0].strip()
    if base in {
        "VARCHAR",
        "TEXT",
        "STRING",
        "CHAR",
        "CHARACTER",
        "NVARCHAR",
        "NVARCHAR2",
        "CHAR VARYING",
        "CHARACTER VARYING",
    }:
        return "VARCHAR"
    if base in {"BOOLEAN", "BOOL"}:
        return "BOOLEAN"
    if base in {"FLOAT", "FLOAT4", "FLOAT8", "DOUBLE", "DOUBLE PRECISION", "REAL"}:
        return "FLOAT"
    if base == "DATE":
        return "DATE"
    if base.startswith("TIMESTAMP") or base == "DATETIME":
        return "TIMESTAMP_TZ"
    if base in {"INT", "INTEGER", "BIGINT", "SMALLINT", "TINYINT", "BYTEINT"}:
        return "BIGINT"
    if base in {"NUMBER", "NUMERIC", "DECIMAL", "DEC"}:
        if "(" not in upper:
            return "NUMBER"
        parts = upper.split("(", 1)[1].rstrip(")").split(",")
        if len(parts) == 2 and parts[1].strip() == "0":
            return "BIGINT"
        return "DECIMAL"
    return upper


def _is_null_arrow_column(arrow_table: Any, col: str) -> bool:
    """Return ``True`` when *col* in *arrow_table* has Arrow ``null`` type (all-null batch)."""
    schema = getattr(arrow_table, "schema", None)
    field_lookup = getattr(schema, "field", None) if schema is not None else None
    if not callable(field_lookup):
        return False
    try:
        raw_type = getattr(field_lookup(col), "type", None)
    except Exception:
        return False
    return raw_type is not None and str(raw_type).strip().lower() == "null"


def _should_widen_to_varchar(
    existing_dtype: str | None,
    desired_dtype: str,
    *,
    is_null_col: bool,
) -> bool:
    """Return ``True`` when an existing Snowflake column must be widened to ``VARCHAR``."""
    if existing_dtype is None or is_null_col:
        return False
    existing_canon = _canonical_snowflake_type(existing_dtype)
    if existing_canon == "VARCHAR":
        return False
    desired_canon = _canonical_snowflake_type(desired_dtype)
    if existing_canon == desired_canon:
        return False
    return not (existing_canon == "NUMBER" and desired_canon in {"BIGINT", "DECIMAL"})


def _resolve_merge_keys(
    columns: Sequence[str],
    *,
    as_sdtm: bool = False,
    naming_convention: str | None = None,
    sdtm_domain: str | None = None,
) -> tuple[str, ...]:
    """Resolve Snowflake ``MERGE INTO`` natural key columns for the active schema mode."""
    col_set = set(columns)
    if as_sdtm:
        dom_upper = sdtm_domain.strip().upper() if isinstance(sdtm_domain, str) else ""
        if dom_upper == "DM":
            dm_present = tuple(c for c in ("STUDYID", "DOMAIN", "USUBJID") if c in col_set)
            return dm_present if dm_present else (columns[0],)
        if "STUDYID" in col_set and "RECORD_ID" in col_set:
            return ("STUDYID", "RECORD_ID")
        if dom_upper and f"{dom_upper}SEQ" in col_set:
            seq_col: str | None = f"{dom_upper}SEQ"
        else:
            seq_col = next(
                (
                    c
                    for c in columns
                    if c.endswith("SEQ") and c not in ("STUDYID", "DOMAIN", "USUBJID", "DMSEQ")
                ),
                None,
            )
        candidates = (
            ("STUDYID", "DOMAIN", "USUBJID", seq_col)
            if seq_col is not None
            else ("STUDYID", "DOMAIN", "USUBJID")
        )
        present = tuple(c for c in candidates if c in col_set)
        return present if present else (columns[0],)
    if naming_convention == "camelCase":
        return ("studyKey", "recordId")
    if naming_convention == "sdtm":
        return ("STUDYID", "RECORD_ID")
    return ("study_key", "record_id")


def _resolve_sdtm_domain_merge_partitions(
    arrow_table: Any,
    merge_columns: Sequence[str],
    *,
    sdtm_domain: str | None = None,
) -> list[tuple[str | None, tuple[str, ...]]]:
    """Resolve ``(domain_filter, merge_keys)`` partitions for single- or mixed-domain SDTM merges."""
    domains_in_batch: list[str] = []
    seen_domains: set[str] = set()
    col_names = getattr(arrow_table, "column_names", ())
    if (
        isinstance(col_names, (list, tuple))
        and "DOMAIN" in col_names
        and hasattr(arrow_table, "column")
    ):
        try:
            for val in arrow_table.column("DOMAIN").to_pylist():
                if val is not None:
                    dom_str = str(val).strip().upper()
                    if dom_str and dom_str not in seen_domains:
                        seen_domains.add(dom_str)
                        domains_in_batch.append(dom_str)
        except Exception:
            domains_in_batch = []

    if len(domains_in_batch) <= 1:
        single_dom = domains_in_batch[0] if domains_in_batch else sdtm_domain
        return [
            (
                None,
                _resolve_merge_keys(
                    merge_columns,
                    as_sdtm=True,
                    sdtm_domain=single_dom,
                ),
            )
        ]

    if "DM" not in domains_in_batch and "STUDYID" in merge_columns and "RECORD_ID" in merge_columns:
        return [(None, ("STUDYID", "RECORD_ID"))]

    return [
        (
            dom,
            _resolve_merge_keys(
                merge_columns,
                as_sdtm=True,
                sdtm_domain=dom,
            ),
        )
        for dom in domains_in_batch
    ]


def _update_column_family(
    col: str,
    val: Any,
    v_cls: type[Any],
    expected_cls: Any,
    col_exact_cls: dict[str, Any],
    col_families: dict[str, str | None],
) -> None:
    """Update exact scalar type family state for *col* on first non-null or class transition."""
    if expected_cls is None:
        fam = _EXACT_SCALAR_FAMILIES.get(v_cls)
        if fam is None:
            fam = _scalar_family(val)
            col_exact_cls[col] = _MIXED_CELL_CLS
        elif fam == "json":
            col_exact_cls[col] = _MIXED_CELL_CLS
        else:
            col_exact_cls[col] = v_cls
        col_families[col] = "coerce" if fam == "json" else fam
        return

    col_exact_cls[col] = _MIXED_CELL_CLS
    prev = col_families[col]
    if prev == "other":
        return
    fam = _EXACT_SCALAR_FAMILIES.get(v_cls)
    if fam is None:
        fam = _scalar_family(val)
    if fam == "other":
        col_families[col] = "other"
    elif prev != "coerce" and (fam == "json" or fam != prev):
        col_families[col] = "coerce"


def _append_column_value(
    col: str,
    val: Any,
    row_idx: int,
    columns: dict[str, list[Any]],
    col_exact_cls: dict[str, Any],
    col_families: dict[str, str | None],
) -> None:
    """Append *val* to column *col* at *row_idx*, padding any prior missing rows with ``None``."""
    col_list = columns.get(col)
    if col_list is None:
        col_list = [None] * row_idx
        col_list.append(val)
        columns[col] = col_list
        if val is None:
            col_exact_cls[col] = None
            col_families[col] = None
        else:
            v_cls = val.__class__
            fam = _EXACT_SCALAR_FAMILIES.get(v_cls)
            if fam is None:
                fam = _scalar_family(val)
                col_exact_cls[col] = _MIXED_CELL_CLS
            elif fam == "json":
                col_exact_cls[col] = _MIXED_CELL_CLS
            else:
                col_exact_cls[col] = v_cls
            col_families[col] = "coerce" if fam == "json" else fam
        return

    gap = row_idx - len(col_list)
    if gap:
        col_list.extend([None] * gap)
    col_list.append(val)
    if val is not None:
        v_cls = val.__class__
        expected = col_exact_cls[col]
        if v_cls is not expected:
            _update_column_family(col, val, v_cls, expected, col_exact_cls, col_families)


def _process_complex_record_data(
    raw_rd: Any,
    *,
    row_idx: int,
    form_id: Any = None,
    form_key: Any,
    mask_phi: bool,
    has_active_rules: bool,
    active_pipeline: Any,
    batch_ctx: Any,
    active_conv: str | None,
    effective_conv: str | None,
    mapper_dom: str | None,
    is_default_conv: bool,
    metadata_keys: frozenset[str],
    metadata_lower: frozenset[str],
    columns: dict[str, list[Any]],
    col_exact_cls: dict[str, Any],
    col_families: dict[str, str | None],
) -> str:
    """Handle nested, non-scalar, or enrichment-rule ``record_data`` with exact row-path parity."""
    val: dict[str, Any] = dict(raw_rd or {})
    if mask_phi and val:
        val = mask_clinical_phi(val)
        if batch_ctx.has_label_index:
            val = batch_ctx.mask_label_sensitive_data(
                val,
                form_id=form_id,
                form_key=form_key,
                active_pipeline=active_pipeline,
            )
    if has_active_rules:
        val = batch_ctx.apply_active_rules(active_pipeline, val, form_key=form_key)
    if val:
        val = flatten(val)
    if not val:
        return "{}"

    to_snake = batch_ctx.to_snake_case
    formatted_val: dict[str, Any] = {}
    seen_var_lower: set[str] = set()
    for k, v in val.items():
        if active_conv is None:
            base_k = to_snake(k)
        else:
            base_k = format_nested_variable_name(k, active_conv, domain=mapper_dom)
        unique_k = prefix_colliding_variable_name(
            base_k,
            convention=active_conv,
            used_lower=seen_var_lower,
        )
        formatted_val[unique_k] = v

    has_nested_payload = False
    all_json_primitives = True
    needs_rd_norm = False
    for pk, pv in formatted_val.items():
        if pk.__class__ is not str:
            needs_rd_norm = True
        pv_cls = pv.__class__
        if pv_cls not in _SCALAR_CLASSES:
            all_json_primitives = False
            if _needs_warehouse_normalization(pv):
                needs_rd_norm = True
            elif pv_cls in (dict, list, tuple) or isinstance(pv, Mapping):
                has_nested_payload = True
    if needs_rd_norm:
        formatted_val = _normalize_warehouse_value(formatted_val)
        has_nested_payload = any(
            v.__class__ not in _SCALAR_CLASSES
            and (v.__class__ in (dict, list, tuple) or isinstance(v, Mapping))
            for v in formatted_val.values()
        )
    rd_json = (
        json.dumps(formatted_val)
        if all_json_primitives and not needs_rd_norm
        else json.dumps(formatted_val, default=str)
    )
    flat_vars = flatten(formatted_val) if has_nested_payload else formatted_val

    used_lower: set[str] = set(metadata_lower)
    for var_key, var_val in flat_vars.items():
        if isinstance(var_val, dict) and not var_val:
            continue
        if (
            not has_nested_payload
            and isinstance(var_key, str)
            and "." not in var_key
            and "[" not in var_key
        ):
            if not _IDENTIFIER_PATTERN.match(var_key):
                raise ExportConfigurationError(
                    f"Warehouse column name contains invalid characters: {var_key!r}"
                )
            col_name = prefix_colliding_variable_name(
                var_key,
                metadata_lower,
                convention=effective_conv,
                used_lower=used_lower,
            )
        else:
            if is_default_conv:
                base_col = _normalize_variable_column(var_key, metadata_keys)
            else:
                base_col = _normalize_variable_column_for_convention(
                    var_key,
                    metadata_keys,
                    naming_convention=effective_conv,
                    sdtm_domain=mapper_dom,
                )
            if base_col.lower() in used_lower:
                col_name = prefix_colliding_variable_name(
                    base_col,
                    metadata_lower,
                    convention=effective_conv,
                    used_lower=used_lower,
                )
            else:
                used_lower.add(base_col.lower())
                col_name = base_col
        cell_val = var_val
        val_cls = cell_val.__class__
        if val_cls not in _SCALAR_CLASSES:
            if isinstance(cell_val, Enum):
                ev = cell_val.value
                cell_val = ev if ev.__class__ is str else str(cell_val)
            elif isinstance(cell_val, (dict, list, tuple)):
                cell_val = json.dumps(cell_val, default=str)
        _append_column_value(col_name, cell_val, row_idx, columns, col_exact_cls, col_families)
    return rd_json


def _can_use_columnar_fast_path(mapper: Any | None, *, mapper_as_sdtm: bool) -> bool:
    """Return True when *_records_to_arrow_table* can execute the fused columnar builder."""
    if mapper_as_sdtm:
        return False
    if mapper is None:
        return True
    if type(mapper) is not CentralizedMapper or mapper.mode != "tabular":
        return False
    orig_post_proc = mapper.post_processor
    if orig_post_proc is None:
        return True
    if orig_post_proc is _post_process_warehouse_mapped:
        return bool(mapper.mask_phi)
    if orig_post_proc is _post_process_warehouse_unmasked:
        return not bool(mapper.mask_phi)
    if (
        isinstance(orig_post_proc, functools.partial)
        and orig_post_proc.func is _post_process_warehouse
        and not orig_post_proc.args
    ):
        return bool(orig_post_proc.keywords.get("mask_phi", True)) is bool(mapper.mask_phi)
    return False


def _records_to_arrow_table_columnar(
    pa: Any,
    records: Sequence[Any],
    mapper: CentralizedMapper,
    *,
    study_key: str | None = None,
    sdtm_domain: str | None = None,
    naming_convention: str | None = None,
) -> Any:
    """Fused single-pass tabular mapper and columnar ``pyarrow.Table`` builder."""
    n_records = len(records)
    if n_records == 0:
        return pa.Table.from_pylist([])

    batch_ctx = mapper.prepare_tabular_batch(study_key=study_key)
    triples = batch_ctx.triples
    active_conv = mapper.naming_convention
    effective_conv = active_conv if active_conv is not None else naming_convention
    is_default_conv = effective_conv in (None, "snake_case")
    mapper_dom = mapper.sdtm_domain or sdtm_domain
    mask_phi = bool(mapper.mask_phi)

    meta_snake_keys = tuple(snake_key for _, snake_key, _ in triples)
    meta_col_names = tuple(
        snake_key
        if active_conv is None or active_conv == "snake_case"
        else format_variable_name(snake_key, active_conv, domain=mapper_dom, is_metadata=True)
        for snake_key in meta_snake_keys
    )
    idx_by_snake = {snake_key: idx for idx, snake_key in enumerate(meta_snake_keys)}
    rd_idx = idx_by_snake["record_data"]
    kw_idx = idx_by_snake["keywords"]
    del_idx = idx_by_snake["deleted"]
    dm_idx = idx_by_snake["date_modified"]
    sk_idx = idx_by_snake["study_key"]
    fid_idx = idx_by_snake["form_id"]
    fk_idx = idx_by_snake["form_key"]
    rd_col_name = meta_col_names[rd_idx]
    meta_non_rd_indices = tuple(i for i in range(len(meta_snake_keys)) if i != rd_idx)

    columns: dict[str, list[Any]] = {}
    col_exact_cls: dict[str, Any] = {}
    col_families: dict[str, str | None] = {}
    for col_name in meta_col_names:
        if col_name not in columns:
            columns[col_name] = []
            col_exact_cls[col_name] = None
            col_families[col_name] = None

    meta_col_lists = tuple(columns[col_name] for col_name in meta_col_names)
    rd_col_list = columns[rd_col_name]
    metadata_keys = _RECORD_METADATA_KEYS if is_default_conv else frozenset(meta_col_names)
    metadata_lower = (
        _RECORD_METADATA_KEYS
        if is_default_conv
        else frozenset(col_name.lower() for col_name in meta_col_names)
    )

    uniform_state = batch_ctx.uniform_state
    resolve_study_state = batch_ctx.resolve_study_state
    compile_extractor = batch_ctx.compile_metadata_extractor
    phi_cache_get = batch_ctx.phi_cache_get
    is_sensitive = batch_ctx.is_sensitive
    has_label_index = batch_ctx.has_label_index
    is_label_sensitive = batch_ctx.is_label_sensitive
    to_snake = batch_ctx.to_snake_case
    masked_value = batch_ctx.masked_value
    scalar_classes = _SCALAR_CLASSES
    json_dumps = json.dumps
    ident_match = _IDENTIFIER_PATTERN.match
    exact_families = _EXACT_SCALAR_FAMILIES
    mixed_cls = _MIXED_CELL_CLS

    # Batch-local caches for flat variable key formatting and collision metadata
    conv_key_cache: dict[str, str] = {}
    col_meta_cache: dict[str, tuple[str, str, str]] = {}

    last_cls: type[Any] | None = None
    extractor: Any = None
    is_mapping_cls = False

    for row_idx, rec in enumerate(records):
        rec_cls = rec.__class__
        if rec_cls is not last_cls:
            last_cls = rec_cls
            extractor = compile_extractor(rec_cls)
            is_mapping_cls = issubclass(rec_cls, Mapping)

        vals = extractor(rec)

        if study_key is not None:
            rec_sk: Any = study_key
        else:
            rec_sk = vals[sk_idx]
            if not rec_sk and is_mapping_cls:
                rec_sk = rec.get("study_key") or rec.get("studyKey")

        if uniform_state is not None:
            active_pipeline, has_active_rules, masked_meta_fields = uniform_state
        else:
            active_pipeline, has_active_rules, masked_meta_fields = resolve_study_state(
                rec_sk or "UNKNOWN"
            )

        for idx in meta_non_rd_indices:
            v = vals[idx]
            if idx == del_idx:
                if v is None:
                    v = False
            elif idx == dm_idx:
                if is_mapping_cls and not v:
                    v = rec.get("date_modified") or rec.get("dateModified")
                if v is None:
                    v = datetime.now(tz=UTC).isoformat()
            elif idx == sk_idx:
                if study_key is not None:
                    v = study_key
                elif not v:
                    v = rec_sk

            if masked_meta_fields and v is not None and meta_snake_keys[idx] in masked_meta_fields:
                v = masked_value

            if v is not None:
                v_cls = v.__class__
                if v_cls not in scalar_classes:
                    if idx == kw_idx and v_cls is list and not v:
                        v = "[]"
                        v_cls = str
                    elif isinstance(v, Enum):
                        ev = v.value
                        v = ev if ev.__class__ is str else str(v)
                        v_cls = str
                    else:
                        if _needs_warehouse_normalization(v):
                            v = _normalize_warehouse_value(v)
                        if idx == kw_idx and isinstance(v, (list, dict, tuple)):
                            v = json_dumps(v, default=str)
                        elif isinstance(v, dict) and _contains_empty_dict(v):
                            v = _omit_empty_structs(v) if v else None
                            if v is not None and not v:
                                v = None
                        if v is not None:
                            v_cls = v.__class__
                if v is not None:
                    col_name = meta_col_names[idx]
                    expected = col_exact_cls[col_name]
                    if v_cls is not expected:
                        _update_column_family(
                            col_name, v, v_cls, expected, col_exact_cls, col_families
                        )
            meta_col_lists[idx].append(v)

        raw_rd = vals[rd_idx]
        if raw_rd is not None and (raw_rd.__class__ is dict or isinstance(raw_rd, Mapping)):
            _validate_nested_variable_keys(raw_rd)

        if not raw_rd:
            rd_json = "{}"
        elif raw_rd.__class__ is dict and not has_active_rules:
            is_flat = True
            for k, v in raw_rd.items():
                if (
                    k.__class__ is not str
                    or v.__class__ not in scalar_classes
                    or "." in k
                    or "[" in k
                ):
                    is_flat = False
                    break

            if is_flat:
                rd_json_dict: dict[str, Any] = {}
                seen_var_lower: set[str] = set()
                seen_col_lower: set[str] = set()
                rec_fid = vals[fid_idx]
                rec_fk = vals[fk_idx]
                for k, raw_v in raw_rd.items():
                    if mask_phi:
                        is_sens = phi_cache_get(k)
                        if is_sens is None:
                            is_sens = is_sensitive(k)
                        if not is_sens and has_label_index:
                            is_sens = is_label_sensitive(
                                k,
                                form_id=rec_fid,
                                form_key=rec_fk,
                                active_pipeline=active_pipeline,
                            )
                        v = masked_value if is_sens else raw_v
                    else:
                        v = raw_v

                    if active_conv is None:
                        base_k = to_snake(k)
                    else:
                        cached_ck = conv_key_cache.get(k)
                        if cached_ck is None:
                            base_k = format_nested_variable_name(k, active_conv, domain=mapper_dom)
                            conv_key_cache[k] = base_k
                        else:
                            base_k = cached_ck

                    meta_entry = col_meta_cache.get(base_k)
                    if meta_entry is None:
                        if not ident_match(base_k):
                            raise ExportConfigurationError(
                                f"Warehouse column name contains invalid characters: {base_k!r}"
                            )
                        base_k_lower = base_k.lower()
                        base_col = prefix_colliding_variable_name(
                            base_k,
                            metadata_lower,
                            convention=effective_conv,
                        )
                        meta_entry = (base_k_lower, base_col, base_col.lower())
                        col_meta_cache[base_k] = meta_entry

                    base_k_lower, base_col, base_col_lower = meta_entry
                    if base_k_lower not in seen_var_lower:
                        seen_var_lower.add(base_k_lower)
                        unique_k = base_k
                    else:
                        unique_k = prefix_colliding_variable_name(
                            base_k,
                            convention=active_conv,
                            used_lower=seen_var_lower,
                        )
                    rd_json_dict[unique_k] = v

                    if unique_k is base_k and base_col_lower not in seen_col_lower:
                        seen_col_lower.add(base_col_lower)
                        col_name = base_col
                    else:
                        used_lower = set(metadata_lower)
                        used_lower.update(seen_col_lower)
                        col_name = prefix_colliding_variable_name(
                            unique_k,
                            metadata_lower,
                            convention=effective_conv,
                            used_lower=used_lower,
                        )
                        seen_col_lower.add(col_name.lower())

                    col_list = columns.get(col_name)
                    if col_list is None:
                        col_list = [None] * row_idx
                        col_list.append(v)
                        columns[col_name] = col_list
                        if v is None:
                            col_exact_cls[col_name] = None
                            col_families[col_name] = None
                        else:
                            v_cls = v.__class__
                            fam = exact_families.get(v_cls)
                            if fam is None:
                                fam = _scalar_family(v)
                                col_exact_cls[col_name] = mixed_cls
                            elif fam == "json":
                                col_exact_cls[col_name] = mixed_cls
                            else:
                                col_exact_cls[col_name] = v_cls
                            col_families[col_name] = "coerce" if fam == "json" else fam
                    else:
                        gap = row_idx - len(col_list)
                        if gap:
                            col_list.extend([None] * gap)
                        col_list.append(v)
                        if v is not None:
                            v_cls = v.__class__
                            expected = col_exact_cls[col_name]
                            if v_cls is not expected:
                                _update_column_family(
                                    col_name, v, v_cls, expected, col_exact_cls, col_families
                                )
                rd_json = json_dumps(rd_json_dict)
            else:
                rd_json = _process_complex_record_data(
                    raw_rd,
                    row_idx=row_idx,
                    form_id=vals[fid_idx],
                    form_key=vals[fk_idx],
                    mask_phi=mask_phi,
                    has_active_rules=False,
                    active_pipeline=active_pipeline,
                    batch_ctx=batch_ctx,
                    active_conv=active_conv,
                    effective_conv=effective_conv,
                    mapper_dom=mapper_dom,
                    is_default_conv=is_default_conv,
                    metadata_keys=metadata_keys,
                    metadata_lower=metadata_lower,
                    columns=columns,
                    col_exact_cls=col_exact_cls,
                    col_families=col_families,
                )
        else:
            rd_json = _process_complex_record_data(
                raw_rd,
                row_idx=row_idx,
                form_id=vals[fid_idx],
                form_key=vals[fk_idx],
                mask_phi=mask_phi,
                has_active_rules=has_active_rules,
                active_pipeline=active_pipeline,
                batch_ctx=batch_ctx,
                active_conv=active_conv,
                effective_conv=effective_conv,
                mapper_dom=mapper_dom,
                is_default_conv=is_default_conv,
                metadata_keys=metadata_keys,
                metadata_lower=metadata_lower,
                columns=columns,
                col_exact_cls=col_exact_cls,
                col_families=col_families,
            )

        rd_col_list.append(rd_json)
        if str is not col_exact_cls[rd_col_name]:
            _update_column_family(
                rd_col_name, rd_json, str, col_exact_cls[rd_col_name], col_exact_cls, col_families
            )

    # Pad any dynamic columns that did not appear in the final row(s)
    for col_list in columns.values():
        gap = n_records - len(col_list)
        if gap:
            col_list.extend([None] * gap)

    # Coerce only columns with mixed scalar or JSON types in place
    for col, state in col_families.items():
        if state == "coerce":
            col_vals = columns[col]
            for i, v in enumerate(col_vals):
                if v is not None and v.__class__ is not str:
                    col_vals[i] = _coerce_cell_to_str(v)

    return pa.Table.from_pydict(columns)


def _records_to_arrow_table(
    records: Sequence[Any],
    *,
    mask_phi: bool = True,
    study_key: str | None = None,
    mapper: Any | None = None,
    as_sdtm: bool = False,
    sdtm_domain: str | None = None,
    naming_convention: str | None = None,
    config: SinkConfig | None = None,
) -> Any:
    """Convert *records* to a flattened tabular ``pyarrow.Table``."""
    pa = _require_optional_dep("pyarrow", "snowflake")
    mapper_as_sdtm = bool(as_sdtm or getattr(mapper, "as_sdtm", False))
    mapper_convention = getattr(mapper, "naming_convention", naming_convention)
    is_default_conv = mapper_convention in (None, "snake_case")

    if _can_use_columnar_fast_path(mapper, mapper_as_sdtm=mapper_as_sdtm):
        effective_mapper = (
            mapper
            if mapper is not None
            else CentralizedMapper(
                mode="tabular",
                mask_phi=mask_phi,
                sdtm_domain=sdtm_domain,
                naming_convention=None if is_default_conv else mapper_convention,
            )
        )
        return _records_to_arrow_table_columnar(
            pa,
            records,
            effective_mapper,
            study_key=study_key,
            sdtm_domain=sdtm_domain,
            naming_convention=mapper_convention,
        )

    last_model_cls: type[Any] | None = None
    for rec in records:
        rec_cls = rec.__class__
        if rec_cls is last_model_cls:
            raw_rd = rec.record_data
        elif rec_cls is dict or isinstance(rec, Mapping):
            raw_rd = rec.get("record_data")
        else:
            raw_rd = getattr(rec, "record_data", None)
            if "record_data" in getattr(rec_cls, "model_fields", ()):
                last_model_cls = rec_cls
        if raw_rd is not None and (raw_rd.__class__ is dict or isinstance(raw_rd, Mapping)):
            _validate_nested_variable_keys(raw_rd)

    def _make_mapped_post_proc(
        batch_sensitive: bool,
        conv: str | None = None,
        dom: str | None = None,
        *,
        already_formatted: bool = False,
    ) -> Any:
        def _batch_post_proc_mapped(row: dict[str, Any]) -> dict[str, Any]:
            return _post_process_warehouse(
                row,
                mask_phi=True,
                _record_data_masked=True,
                _sensitive_metadata=batch_sensitive,
                _record_data_validated=True,
                _keys_already_formatted=already_formatted,
                naming_convention=conv,
                sdtm_domain=dom,
            )

        return _batch_post_proc_mapped

    def _make_unmasked_post_proc(
        conv: str | None = None,
        dom: str | None = None,
        *,
        already_formatted: bool = False,
    ) -> Any:
        def _batch_post_proc_unmasked(row: dict[str, Any]) -> dict[str, Any]:
            return _post_process_warehouse(
                row,
                mask_phi=False,
                _record_data_validated=True,
                _keys_already_formatted=already_formatted,
                naming_convention=conv,
                sdtm_domain=dom,
            )

        return _batch_post_proc_unmasked

    if mapper is None:
        if mapper_as_sdtm:
            sdtm_proc = functools.partial(
                _post_process_warehouse_sdtm,
                mask_phi=mask_phi,
                _already_masked=mask_phi,
            )
            mapper = CentralizedMapper(
                mode="tabular",
                post_processor=sdtm_proc,
                mask_phi=mask_phi,
                as_sdtm=True,
                sdtm_domain=sdtm_domain,
            )
            raw_rows = deduplicate_sdtm_rows(
                mapper.map_batch(records, study_key=study_key),
                prefer_record_id=True,
            )
        else:
            post_proc = (
                _make_mapped_post_proc(
                    False,
                    mapper_convention,
                    sdtm_domain,
                    already_formatted=True,
                )
                if mask_phi
                else _make_unmasked_post_proc(
                    mapper_convention,
                    sdtm_domain,
                    already_formatted=True,
                )
            )
            mapper = CentralizedMapper(
                mode="tabular",
                post_processor=post_proc,
                mask_phi=mask_phi,
                sdtm_domain=sdtm_domain,
                naming_convention=None if is_default_conv else mapper_convention,
            )
            raw_rows = [mapper.map_record(r, study_key=study_key) for r in records]
    elif mapper_as_sdtm:
        if isinstance(mapper, CentralizedMapper):
            raw_sdtm = mapper.map_batch(records, study_key=study_key)
        else:
            raw_sdtm = [mapper.map_record(r, study_key=study_key) for r in records]
        orig_post_proc = getattr(mapper, "post_processor", None)
        if getattr(orig_post_proc, "func", orig_post_proc) is not _post_process_warehouse_sdtm:
            effective_mask = getattr(mapper, "mask_phi", mask_phi) is not False
            already_masked = bool(
                effective_mask and isinstance(mapper, CentralizedMapper) and mapper.mask_phi is True
            )
            raw_sdtm = [
                _post_process_warehouse_sdtm(
                    dict(row),
                    mask_phi=effective_mask,
                    _already_masked=already_masked,
                )
                for row in raw_sdtm
            ]
        raw_rows = deduplicate_sdtm_rows(raw_sdtm, prefer_record_id=True)
    else:
        mapper_dom = getattr(mapper, "sdtm_domain", None) or sdtm_domain
        orig_post_proc = getattr(mapper, "post_processor", None)
        if isinstance(mapper, CentralizedMapper) and orig_post_proc in (
            _post_process_warehouse_mapped,
            _post_process_warehouse_unmasked,
        ):
            already_fmt = mapper.mode == "tabular"
            mapper.post_processor = (
                _make_mapped_post_proc(
                    False if mapper.mask_phi else _has_sensitive_record_metadata(),
                    mapper_convention,
                    mapper_dom,
                    already_formatted=already_fmt,
                )
                if orig_post_proc is _post_process_warehouse_mapped
                else _make_unmasked_post_proc(
                    mapper_convention,
                    mapper_dom,
                    already_formatted=already_fmt,
                )
            )
            try:
                raw_rows = [mapper.map_record(r, study_key=study_key) for r in records]
            finally:
                mapper.post_processor = orig_post_proc
        else:
            mapped_rows = [mapper.map_record(r, study_key=study_key) for r in records]
            if (
                orig_post_proc
                in (
                    _post_process_warehouse,
                    _post_process_warehouse_mapped,
                    _post_process_warehouse_unmasked,
                )
                or getattr(orig_post_proc, "func", None) is _post_process_warehouse
            ):
                raw_rows = mapped_rows
            else:
                effective_mask = getattr(mapper, "mask_phi", mask_phi) is not False
                is_tabular_centralized = (
                    isinstance(mapper, CentralizedMapper) and mapper.mode == "tabular"
                )
                centralized_masked_meta = (
                    isinstance(mapper, CentralizedMapper) and mapper.mask_phi is True
                )
                batch_registry = (
                    build_study_sensitivity_registry(
                        resolve_sink_phi_keys(study_key, config=config, records=mapped_rows)
                    )
                    if effective_mask
                    else None
                )
                batch_sensitive = (
                    False
                    if (not effective_mask or centralized_masked_meta)
                    else _has_sensitive_record_metadata(batch_registry)
                )
                raw_rows = [
                    _post_process_warehouse(
                        dict(row),
                        mask_phi=effective_mask,
                        _record_data_masked=effective_mask and is_tabular_centralized,
                        _sensitive_metadata=batch_sensitive,
                        _record_data_validated=is_tabular_centralized,
                        _keys_already_formatted=is_tabular_centralized,
                        naming_convention=mapper_convention,
                        sdtm_domain=mapper_dom,
                        study_key=study_key,
                        config=config,
                        registry=batch_registry,
                    )
                    for row in mapped_rows
                ]

    rows = _harmonize_tabular_rows(raw_rows)
    return pa.Table.from_pylist(rows)


class _SnowflakeSinkCoreMixin:
    """Shared Snowflake staging, schema evolution, SQL generation, and SDTM lineage logic."""

    config: SinkConfig
    _cfg: SnowflakeSinkConfig
    _seq_counters: dict[str, int]
    _domain_seq_counters: dict[str, dict[str, int]]
    _record_seqs: dict[str, int]
    _form_domain_map_ref: dict[Any, str]
    _seq_overrides_ref: dict[str, int]
    _lineage_out_ref: dict[str, dict[str, Any]]
    _mapper: CentralizedMapper | None
    _mapper_key: tuple[Any, ...] | None
    _synced_sdtm_session_id: int | None
    _ensured_tables: set[str]
    _table_columns_cache: dict[str, set[str]]
    _table_schema_cache: dict[str, dict[str, tuple[str, str | None]]]
    _seeded_target_domains: set[str]
    _stale_dm_delete_entries: list[dict[str, Any]]
    _conn: Any
    _tmp_dir: tempfile.TemporaryDirectory[str] | None
    _staging_dir: str

    def _init_warehouse_state(self, config: SnowflakeSinkConfig) -> None:
        """Initialize shared Snowflake mapping, DDL cache, and connection attributes."""
        self._cfg = config
        self._seq_counters = {}
        self._domain_seq_counters = {}
        self._record_seqs = {}
        self._form_domain_map_ref = {}
        self._seq_overrides_ref = {}
        self._lineage_out_ref = {}
        self._mapper = None
        self._mapper_key = None
        self._synced_sdtm_session_id = None
        self._ensured_tables = set()
        self._table_columns_cache = {}
        self._table_schema_cache = {}
        self._seeded_target_domains = set()
        self._stale_dm_delete_entries = []
        self._conn = None
        self._tmp_dir = None

    def bind_stream_metadata(self, metadata: dict[str, Any]) -> None:
        """Hydrate and bind SDTM sequence counters into transactional stream metadata."""
        if self._cfg.as_sdtm:
            bind_sdtm_stream_metadata(metadata, self._seq_counters, self._record_seqs)

    def _validate_required_snowflake_config(self) -> None:
        """Validate mandatory Snowflake connection and staging parameters."""
        cfg = self._cfg
        missing = [
            name
            for name, val in [
                ("account", cfg.account),
                ("user", cfg.user),
                ("password", cfg.password),
                ("database", cfg.database),
                ("warehouse", cfg.warehouse),
                ("stage", cfg.stage),
                ("table", cfg.table),
            ]
            if not val
        ]
        if missing:
            raise ExportConfigurationError(
                f"SnowflakeSinkConfig is missing required fields: {missing}"
            )
        cfg.validate_identifiers(require_coordinates=True)

    def _connect(self) -> None:
        """Establish connection to Snowflake and initialize local staging."""
        self._validate_required_snowflake_config()
        cfg = self._cfg
        snowflake = _require_optional_dep("snowflake.connector", "snowflake")
        logger.debug("Connecting to Snowflake account=%s database=%s", cfg.account, cfg.database)
        try:
            self._conn = snowflake.connect(
                account=cfg.account,
                user=cfg.user,
                password=cfg.password,
                database=cfg.database,
                schema=cfg.schema,
                warehouse=cfg.warehouse,
            )
        except Exception as exc:
            raise ExportConfigurationError(
                f"Cannot connect to Snowflake account '{cfg.account}': {exc}"
            ) from exc

        if cfg.local_staging_dir:
            resolved_staging_dir = os.fspath(cfg.local_staging_dir)
            Path(resolved_staging_dir).mkdir(parents=True, exist_ok=True)
            self._staging_dir = resolved_staging_dir
        else:
            self._tmp_dir = tempfile.TemporaryDirectory()
            self._staging_dir = self._tmp_dir.name

    def _inspect_existing_table_columns(self, cur: Any, target_table: str) -> set[str] | None:
        """Return uppercase column names in *target_table*, ``set()`` if absent, or ``None`` on mock cursors."""
        cached = self._table_columns_cache.get(target_table)
        if cached is not None:
            return set(cached)
        cfg = self._cfg
        info_schema_cols = f"{_quote_identifier(cfg.database)}.INFORMATION_SCHEMA.COLUMNS"
        cur.execute(
            f"SELECT COLUMN_NAME FROM {info_schema_cols} "  # noqa: S608
            f"WHERE TABLE_SCHEMA = '{cfg.schema}' "
            f"AND TABLE_NAME = '{cfg.table}'"
        )  # nosem
        fetched = cur.fetchall()
        if isinstance(fetched, NonCallableMock):
            return None
        cols_upper: set[str] = set()
        if hasattr(fetched, "__iter__"):
            for item in fetched:
                raw_name: Any = None
                if isinstance(item, Mapping):
                    raw_name = item.get("COLUMN_NAME") or item.get("column_name")
                elif isinstance(item, (tuple, list)) and item:
                    raw_name = item[0]
                elif isinstance(item, str):
                    raw_name = item
                if raw_name is not None and not isinstance(raw_name, NonCallableMock):
                    name_str = str(raw_name).strip().upper()
                    if name_str:
                        cols_upper.add(name_str)
        if cols_upper:
            self._ensured_tables.add(target_table)
            self._table_columns_cache[target_table] = set(cols_upper)
        return cols_upper

    def _table_exists(self, cur: Any, target_table: str) -> bool:
        """Return ``True`` when *target_table* was ensured or exists in ``INFORMATION_SCHEMA``."""
        if target_table in self._ensured_tables:
            return True
        cols_upper = self._inspect_existing_table_columns(cur, target_table)
        if cols_upper is None:
            return True
        if cols_upper:
            return True
        logger.debug(
            "Skipping voided record reconciliation for %s (table does not exist yet)",
            target_table,
        )
        return False

    def _invalidate_table_schema_cache(self, target_table: str) -> None:
        """Evict cached DDL and column schema metadata for *target_table*."""
        self._table_schema_cache.pop(target_table, None)
        self._table_columns_cache.pop(target_table, None)
        self._ensured_tables.discard(target_table)

    def _ensure_table_schema(
        self,
        cur: Any,
        target_table: str,
        arrow_table: Any,
        columns: Sequence[str],
    ) -> None:
        """Create missing Snowflake destination table or evolve variable columns and types."""
        cfg = self._cfg
        col_types = _resolve_column_types(arrow_table, columns)
        cached_schema = self._table_schema_cache.get(target_table)
        fetched: Any = None
        if cached_schema is not None:
            existing_cols: dict[str, tuple[str, str | None]] = dict(cached_schema)
        else:
            info_schema_cols = f"{_quote_identifier(cfg.database)}.INFORMATION_SCHEMA.COLUMNS"
            cur.execute(
                f"SELECT COLUMN_NAME, DATA_TYPE FROM {info_schema_cols} "  # noqa: S608
                f"WHERE TABLE_SCHEMA = '{cfg.schema}' "
                f"AND TABLE_NAME = '{cfg.table}'"
            )  # nosem

            fetched = cur.fetchall()
            existing_cols = {}
            if hasattr(fetched, "__iter__"):
                for item in fetched:
                    raw_name: Any = None
                    raw_dtype: Any = None
                    if isinstance(item, Mapping):
                        if "COLUMN_NAME" in item:
                            raw_name = item["COLUMN_NAME"]
                        elif "column_name" in item:
                            raw_name = item["column_name"]
                        if "DATA_TYPE" in item:
                            raw_dtype = item["DATA_TYPE"]
                        elif "data_type" in item:
                            raw_dtype = item["data_type"]
                    elif isinstance(item, (tuple, list)) and item:
                        raw_name = item[0]
                        if len(item) >= 2:
                            raw_dtype = item[1]
                    elif isinstance(item, str):
                        raw_name = item
                    if raw_name is not None:
                        name_str = str(raw_name)
                        dtype_str = (
                            str(raw_dtype).strip().upper()
                            if isinstance(raw_dtype, str) and raw_dtype.strip()
                            else None
                        )
                        existing_cols[name_str.lower()] = (name_str, dtype_str)

        unique_cols: list[str] = []
        effective_col_types: dict[str, str] = {}
        seen_upper_cols: dict[str, str] = {}
        for col in columns:
            col_upper = col.upper()
            if col_upper not in seen_upper_cols:
                seen_upper_cols[col_upper] = col
                unique_cols.append(col)
                effective_col_types[col] = col_types[col]
            else:
                first_col = seen_upper_cols[col_upper]
                if _canonical_snowflake_type(
                    effective_col_types[first_col]
                ) != _canonical_snowflake_type(col_types[col]):
                    effective_col_types[first_col] = "VARCHAR"

        try:
            if not existing_cols:
                col_defs = ", ".join(
                    f"{_quote_identifier(col.upper())} {effective_col_types[col]}"
                    for col in unique_cols
                )
                cur.execute(f"CREATE TABLE IF NOT EXISTS {target_table} ({col_defs})")  # nosem
                self._ensured_tables.add(target_table)
                if not isinstance(fetched, NonCallableMock):
                    self._table_columns_cache[target_table] = {c.upper() for c in unique_cols}
                    self._table_schema_cache[target_table] = {
                        c.lower(): (c.upper(), effective_col_types[c].strip().upper())
                        for c in unique_cols
                    }
                return

            for col in unique_cols:
                col_lower = col.lower()
                if col_lower not in existing_cols:
                    continue
                actual_name, existing_dtype = existing_cols[col_lower]
                if _should_widen_to_varchar(
                    existing_dtype,
                    effective_col_types[col],
                    is_null_col=_is_null_arrow_column(arrow_table, col),
                ):
                    safe_existing = (
                        actual_name if _IDENTIFIER_PATTERN.match(actual_name) else col.upper()
                    )
                    quoted_existing = _quote_identifier(safe_existing)
                    quoted_target = _quote_identifier(col.upper())
                    quoted_swap = _quote_identifier(f"{col.upper()}__IMEDNET_TMP")
                    cur.execute(
                        f"ALTER TABLE {target_table} ADD COLUMN {quoted_swap} VARCHAR"
                    )  # nosem
                    cur.execute(
                        f"UPDATE {target_table} SET {quoted_swap} = TO_VARCHAR({quoted_existing})"  # noqa: S608
                    )  # nosem
                    cur.execute(
                        f"ALTER TABLE {target_table} DROP COLUMN {quoted_existing}"
                    )  # nosem
                    cur.execute(
                        f"ALTER TABLE {target_table} RENAME COLUMN {quoted_swap} TO {quoted_target}"
                    )  # nosem
                    existing_cols[col_lower] = (col.upper(), "VARCHAR")

            missing_cols = [col for col in unique_cols if col.lower() not in existing_cols]
            if missing_cols:
                add_defs = ", ".join(
                    f"{_quote_identifier(col.upper())} {effective_col_types[col]}"
                    for col in missing_cols
                )
                cur.execute(f"ALTER TABLE {target_table} ADD COLUMN {add_defs}")  # nosem
                for col in missing_cols:
                    existing_cols[col.lower()] = (
                        col.upper(),
                        effective_col_types[col].strip().upper(),
                    )
        except Exception:
            self._invalidate_table_schema_cache(target_table)
            raise

        self._ensured_tables.add(target_table)
        if not isinstance(fetched, NonCallableMock):
            self._table_schema_cache[target_table] = dict(existing_cols)
            self._table_columns_cache[target_table] = {
                name.upper() for name, _ in existing_cols.values()
            }

    def _get_mapper(
        self,
        post_proc: Any,
        seq_overrides: dict[str, int] | None,
        domain_seq_counters: dict[str, dict[str, int]] | None = None,
    ) -> CentralizedMapper:
        """Return a reusable sink-scoped mapper synchronized for the active warehouse batch."""
        return get_or_build_sink_mapper(
            self,
            self._cfg,
            mode="tabular",
            post_processor=post_proc,
            seq_overrides=seq_overrides,
            domain_seq_counters=domain_seq_counters,
            mask_phi=bool(self.config.mask_phi),
            mapper_builder=build_sink_mapper,
        )

    def _resolve_batch_non_dm_domains(self, records: Sequence[Any]) -> list[str]:
        """Return unique non-DM SDTM domain codes referenced by *records*."""
        cfg = self._cfg
        if isinstance(cfg.sdtm_domain, str) and cfg.sdtm_domain.strip():
            dom = resolve_sdtm_domain(cfg.sdtm_domain)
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
                study_key=cfg.study_key,
                form_domain_map=active_map if isinstance(active_map, Mapping) else None,
            )
            dom_upper = str(dom or "").strip().upper()
            if dom_upper and dom_upper != "DM" and dom_upper not in seen:
                seen.add(dom_upper)
                domains.append(dom_upper)
        return domains

    @staticmethod
    def _parse_positive_seq(raw_val: Any) -> int | None:
        if raw_val is None or isinstance(raw_val, (bool, NonCallableMock)):
            return None
        try:
            seq_int = int(raw_val)
        except (TypeError, ValueError):
            return None
        return seq_int if seq_int > 0 else None

    @classmethod
    def _extract_snowflake_watermark_rows(
        cls,
        rows: Any,
        chunk: Sequence[tuple[str, str]],
        seeded_by_domain: dict[str, dict[str, int]],
    ) -> None:
        if isinstance(rows, NonCallableMock) or not hasattr(rows, "__iter__"):
            return
        if len(chunk) == 1:
            dom = chunk[0][0]
            for row in rows:
                if isinstance(row, Mapping):
                    raw_u = row.get("USUBJID") or row.get("usubjid")
                    raw_s = next(
                        (v for k, v in row.items() if str(k).upper() != "USUBJID"),
                        None,
                    )
                elif isinstance(row, (tuple, list)) and len(row) >= 2:
                    raw_u, raw_s = row[0], row[1]
                else:
                    continue
                if raw_u is None or isinstance(raw_u, NonCallableMock):
                    continue
                usubj = str(raw_u).strip()
                seq_int = cls._parse_positive_seq(raw_s)
                if usubj and seq_int is not None:
                    dom_map = seeded_by_domain.setdefault(dom, {})
                    dom_map[usubj] = max(dom_map.get(usubj, 0), seq_int)
            return

        for row in rows:
            if isinstance(row, Mapping):
                row_upper = {str(k).upper(): v for k, v in row.items()}
                raw_u = row_upper.get("USUBJID")
                if raw_u is None or isinstance(raw_u, NonCallableMock):
                    continue
                usubj = str(raw_u).strip()
                if not usubj:
                    continue
                for dom, seq_col in chunk:
                    seq_int = cls._parse_positive_seq(row_upper.get(seq_col.upper()))
                    if seq_int is not None:
                        dom_map = seeded_by_domain.setdefault(dom, {})
                        dom_map[usubj] = max(dom_map.get(usubj, 0), seq_int)
            elif isinstance(row, (tuple, list)) and len(row) >= 2:
                raw_u = row[0]
                if raw_u is None or isinstance(raw_u, NonCallableMock):
                    continue
                usubj = str(raw_u).strip()
                if not usubj:
                    continue
                for idx, (dom, _seq_col) in enumerate(chunk, start=1):
                    if idx >= len(row):
                        break
                    seq_int = cls._parse_positive_seq(row[idx])
                    if seq_int is not None:
                        dom_map = seeded_by_domain.setdefault(dom, {})
                        dom_map[usubj] = max(dom_map.get(usubj, 0), seq_int)

    def _build_snowflake_watermark_query(
        self,
        target_table: str,
        chunk: Sequence[tuple[str, str]],
        *,
        has_study_col: bool,
        has_domain_col: bool,
    ) -> tuple[str, list[Any]]:
        cfg = self._cfg
        if len(chunk) == 1:
            dom, seq_col = chunk[0]
            q_seq = _quote_identifier(seq_col)
            where_parts: list[str] = [f"{q_seq} IS NOT NULL", '"USUBJID" IS NOT NULL']
            params: list[Any] = []
            if has_study_col:
                where_parts.append('"STUDYID" = %s')
                params.append(cfg.study_key)
            if has_domain_col:
                where_parts.append('"DOMAIN" = %s')
                params.append(dom)
            sql = (
                f'SELECT "USUBJID", MAX({q_seq}) FROM {target_table} '  # noqa: S608
                f"WHERE {' AND '.join(where_parts)} GROUP BY \"USUBJID\""
            )
            return sql, params

        select_parts: list[str] = ['"USUBJID"']
        params = []
        for dom, seq_col in chunk:
            q_seq = _quote_identifier(seq_col)
            if has_domain_col:
                select_parts.append(f'MAX(CASE WHEN "DOMAIN" = %s THEN {q_seq} END) AS {q_seq}')
                params.append(dom)
            else:
                select_parts.append(f"MAX({q_seq}) AS {q_seq}")

        where_parts = ['"USUBJID" IS NOT NULL']
        if has_study_col:
            where_parts.append('"STUDYID" = %s')
            params.append(cfg.study_key)
        if has_domain_col:
            placeholders = ", ".join(["%s"] * len(chunk))
            where_parts.append(f'"DOMAIN" IN ({placeholders})')
            params.extend(dom for dom, _ in chunk)
        else:
            non_null_seq = " OR ".join(
                f"{_quote_identifier(seq_col)} IS NOT NULL" for _, seq_col in chunk
            )
            where_parts.append(f"({non_null_seq})")

        sql = (
            f"SELECT {', '.join(select_parts)} FROM {target_table} "  # noqa: S608
            f"WHERE {' AND '.join(where_parts)} GROUP BY \"USUBJID\""
        )
        return sql, params

    def _seed_target_watermarks_sync(self, records: Sequence[Any]) -> None:
        """Seed missing domain sequence watermarks from existing Snowflake rows."""
        cfg = self._cfg
        if not cfg.as_sdtm or not (cfg.incremental or cfg.modified_since is not None):
            return
        session_obj = get_or_create_sdtm_lineage_session(self)
        domains_to_query: list[str] = []
        for dom in self._resolve_batch_non_dm_domains(records):
            if dom in self._seeded_target_domains:
                continue
            self._seeded_target_domains.add(dom)
            if not session_obj.has_domain_watermarks(dom) and _IDENTIFIER_PATTERN.match(
                f"{dom}SEQ"
            ):
                domains_to_query.append(dom)
        if not domains_to_query or self._conn is None:
            return
        target_table = (
            f"{_quote_identifier(cfg.database)}."
            f"{_quote_identifier(cfg.schema)}."
            f"{_quote_identifier(cfg.table)}"
        )
        cur = self._conn.cursor()
        try:
            cols_upper = self._inspect_existing_table_columns(cur, target_table)
            if not cols_upper or "USUBJID" not in cols_upper:
                return
            queryable_domains = [
                (dom, f"{dom}SEQ")
                for dom in domains_to_query
                if f"{dom}SEQ" in cols_upper and _IDENTIFIER_PATTERN.match(f"{dom}SEQ")
            ]
            if not queryable_domains:
                return
            has_domain_col = "DOMAIN" in cols_upper
            has_study_col = "STUDYID" in cols_upper
            seeded_by_domain: dict[str, dict[str, int]] = {}
            chunk_size = max(1, _WATERMARK_SEED_DOMAIN_CHUNK_SIZE)
            for idx in range(0, len(queryable_domains), chunk_size):
                chunk = queryable_domains[idx : idx + chunk_size]
                sql, params = self._build_snowflake_watermark_query(
                    target_table,
                    chunk,
                    has_study_col=has_study_col,
                    has_domain_col=has_domain_col,
                )
                cur.execute(sql, params)  # nosem
                self._extract_snowflake_watermark_rows(cur.fetchall(), chunk, seeded_by_domain)
            for dom, seeded in seeded_by_domain.items():
                if seeded:
                    session_obj.seed_watermarks(dom, seeded)
        finally:
            cur.close()

    def _prepare_arrow_batch(
        self,
        active_records: Sequence[Any],
    ) -> tuple[Any, list[str], dict[str, dict[str, Any]]]:
        """Map *active_records* into an Arrow table and return ``(arrow_table, merge_columns, lineage_out)``."""
        cfg = self._cfg
        self._stale_dm_delete_entries = []
        domain_seq_counters: dict[str, dict[str, int]] | None = None
        seq_overrides: dict[str, int] | None = None
        if cfg.as_sdtm:
            domain_seq_counters, seq_overrides, _ = rehydrate_sdtm_lineage(self)
            session_id = id(domain_seq_counters)
            if self._synced_sdtm_session_id != session_id:
                if self._domain_seq_counters:
                    for dom_code, subj_map in self._domain_seq_counters.items():
                        live_map = domain_seq_counters.setdefault(dom_code, {})
                        for subj_key, wm_val in subj_map.items():
                            live_map[subj_key] = max(live_map.get(subj_key, 0), wm_val)
                self._synced_sdtm_session_id = session_id
            post_proc: Any = functools.partial(
                _post_process_warehouse_sdtm,
                mask_phi=self.config.mask_phi,
                _already_masked=self.config.mask_phi,
            )
        elif cfg.naming_convention not in (None, "snake_case"):
            post_proc = functools.partial(
                _post_process_warehouse,
                mask_phi=self.config.mask_phi,
                _record_data_masked=self.config.mask_phi,
                _record_data_validated=True,
                _keys_already_formatted=True,
                naming_convention=cfg.naming_convention,
                sdtm_domain=cfg.sdtm_domain,
            )
        else:
            post_proc = (
                _post_process_warehouse_mapped
                if self.config.mask_phi
                else _post_process_warehouse_unmasked
            )
        mapper = self._get_mapper(post_proc, seq_overrides, domain_seq_counters)
        lineage_out = self._lineage_out_ref

        if cfg.as_sdtm and self.config.idempotent:
            pa = _require_optional_dep("pyarrow", "snowflake")
            for rec in active_records:
                raw_rd = (
                    rec.get("record_data")
                    if isinstance(rec, Mapping)
                    else getattr(rec, "record_data", None)
                )
                if raw_rd is not None and isinstance(raw_rd, Mapping):
                    _validate_nested_variable_keys(raw_rd)
            session_obj = get_or_create_sdtm_lineage_session(self)
            pairs = mapper.map_batch_with_sources(active_records, study_key=cfg.study_key)
            non_dm_rows: list[dict[str, Any]] = []
            dm_rows: list[dict[str, Any]] = []
            dm_lineage: dict[str, dict[str, Any]] = {
                cid: lineage_out.pop(cid)
                for cid in [
                    k
                    for k, v in lineage_out.items()
                    if isinstance(v, Mapping) and str(v.get("domain") or "").strip().upper() == "DM"
                ]
            }
            dm_first = False
            saw_any = False
            for src_rec, row in pairs:
                if str(row.get("DOMAIN") or "").strip().upper() == "DM":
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
                    preserve_record_id=should_preserve_sdtm_record_id(cfg)
                )
                for cid_k, mut_v in dm_muts.items():
                    if isinstance(mut_v, dict):
                        lineage_out[cid_k] = mut_v
                for dm_row in raw_flushed_dm:
                    proc_dm = _post_process_warehouse_sdtm(
                        dict(dm_row),
                        mask_phi=self.config.mask_phi,
                        _already_masked=True,
                    )
                    subj_t = (
                        str(proc_dm.get("STUDYID") or cfg.study_key).strip(),
                        str(proc_dm.get("USUBJID") or "").strip(),
                    )
                    if subj_t[1] and prior_dm_keys.get(subj_t, set()) - set(proc_dm.keys()):
                        self._stale_dm_delete_entries.append(
                            {
                                "study_id": subj_t[0],
                                "domain": "DM",
                                "usubjid": subj_t[1],
                                "seq_col": None,
                                "seq_val": None,
                            }
                        )
                    flushed_dm.append(proc_dm)
            combined_rows = flushed_dm + deduped_non_dm if dm_first else deduped_non_dm + flushed_dm
            arrow_table = pa.Table.from_pylist(_harmonize_tabular_rows(combined_rows))
        else:
            arrow_table = _records_to_arrow_table(
                active_records,
                mask_phi=self.config.mask_phi,
                study_key=cfg.study_key,
                mapper=mapper,
                as_sdtm=cfg.as_sdtm,
                sdtm_domain=cfg.sdtm_domain,
                naming_convention=cfg.naming_convention,
                config=self.config,
            )
        merge_columns = _resolve_merge_columns(arrow_table)
        return arrow_table, merge_columns, lineage_out

    def _execute_staged_load_sync(
        self,
        local_path: Path,
        stage_path: str,
        arrow_table: Any,
        merge_columns: list[str],
        active_record_count: int,
        batch_id: str,
    ) -> int:
        """Execute ``PUT``, schema evolution DDL, and staged ``MERGE INTO`` (or ``COPY INTO``) in Snowflake."""
        cfg = self._cfg
        cur = self._conn.cursor()
        try:
            cur.execute(
                f"PUT file://{local_path} '@{cfg.stage}/{cfg.stage_prefix}/' "
                f"AUTO_COMPRESS = FALSE OVERWRITE = TRUE"
            )  # nosem
            target_table = (
                f"{_quote_identifier(cfg.database)}."
                f"{_quote_identifier(cfg.schema)}."
                f"{_quote_identifier(cfg.table)}"
            )
            try:
                self._ensure_table_schema(cur, target_table, arrow_table, merge_columns)

                if self.config.idempotent:
                    staging_table = (
                        f"{_quote_identifier(cfg.database)}."
                        f"{_quote_identifier(cfg.schema)}."
                        f"{_quote_identifier(f'{cfg.table}__imednet_stage')}"
                    )
                    cur.execute(
                        f"CREATE OR REPLACE TEMPORARY TABLE {staging_table} LIKE {target_table}"
                    )  # nosem
                    cur.execute(
                        f"COPY INTO {staging_table} "
                        f"FROM '{stage_path}' "
                        f"FILE_FORMAT = (TYPE = PARQUET) "
                        f"MATCH_BY_COLUMN_NAME = CASE_INSENSITIVE "
                        f"FORCE = TRUE"
                    )  # nosem
                    insert_cols = ", ".join(_quote_identifier(col.upper()) for col in merge_columns)
                    insert_vals = ", ".join(
                        f"source.{_quote_identifier(col.upper())}" for col in merge_columns
                    )
                    deleted_col = next(
                        (c for c in ("deleted", "DELETED") if c in merge_columns),
                        None,
                    )
                    merge_partitions = (
                        _resolve_sdtm_domain_merge_partitions(
                            arrow_table,
                            merge_columns,
                            sdtm_domain=cfg.sdtm_domain,
                        )
                        if cfg.as_sdtm
                        else [
                            (
                                None,
                                _resolve_merge_keys(
                                    merge_columns,
                                    as_sdtm=False,
                                    naming_convention=cfg.naming_convention,
                                ),
                            )
                        ]
                    )
                    for domain_filter, merge_keys in merge_partitions:
                        non_key_cols = [col for col in merge_columns if col not in merge_keys]
                        if non_key_cols:
                            update_clause = ", ".join(
                                f"target.{_quote_identifier(col.upper())} = "
                                f"source.{_quote_identifier(col.upper())}"
                                for col in non_key_cols
                            )
                        else:
                            first_key = _quote_identifier(merge_keys[0].upper())
                            update_clause = f"target.{first_key} = source.{first_key}"

                        if not cfg.as_sdtm and cfg.naming_convention in (None, "snake_case"):
                            partition_expr = "study_key, record_id"
                            order_expr = (
                                "ORDER BY date_modified DESC NULLS LAST"
                                if "date_modified" in merge_columns
                                else "ORDER BY record_id"
                            )
                            on_expr = (
                                "target.study_key = source.study_key "
                                "AND target.record_id = source.record_id"
                            )
                        else:
                            partition_expr = ", ".join(
                                _quote_identifier(k.upper()) for k in merge_keys
                            )
                            modified_col = next(
                                (
                                    c
                                    for c in ("date_modified", "dateModified", "DATE_MODIFIED")
                                    if c in merge_columns
                                ),
                                None,
                            )
                            order_expr = (
                                f"ORDER BY {_quote_identifier(modified_col.upper())} DESC NULLS LAST"
                                if modified_col is not None
                                else f"ORDER BY {_quote_identifier(merge_keys[-1].upper())}"
                            )
                            on_expr = " AND ".join(
                                f"target.{_quote_identifier(k.upper())} = "
                                f"source.{_quote_identifier(k.upper())}"
                                for k in merge_keys
                            )
                        if cfg.hard_delete and deleted_col is not None:
                            quoted_del = _quote_identifier(deleted_col.upper())
                            matched_clause = (
                                f"WHEN MATCHED AND COALESCE(source.{quoted_del}, FALSE) = TRUE THEN DELETE "  # noqa: S608
                                f"WHEN MATCHED THEN UPDATE SET {update_clause} "
                                f"WHEN NOT MATCHED AND COALESCE(source.{quoted_del}, FALSE) = FALSE "
                                f"THEN INSERT ({insert_cols}) VALUES ({insert_vals})"
                            )
                        else:
                            matched_clause = (
                                f"WHEN MATCHED THEN UPDATE SET {update_clause} "  # noqa: S608
                                f"WHEN NOT MATCHED THEN INSERT ({insert_cols}) VALUES ({insert_vals})"
                            )
                        if domain_filter is None:
                            cur.execute(
                                f"MERGE INTO {target_table} AS target "  # noqa: S608
                                f"USING ("
                                f"SELECT * FROM {staging_table} "
                                f"QUALIFY ROW_NUMBER() OVER ("
                                f"PARTITION BY {partition_expr} {order_expr}"
                                f") = 1"
                                f") AS source "
                                f"ON {on_expr} "
                                f"{matched_clause}"
                            )  # nosem
                        else:
                            cur.execute(
                                f"MERGE INTO {target_table} AS target "  # noqa: S608
                                f"USING ("
                                f'SELECT * FROM {staging_table} WHERE "DOMAIN" = %s '
                                f"QUALIFY ROW_NUMBER() OVER ("
                                f"PARTITION BY {partition_expr} {order_expr}"
                                f") = 1"
                                f") AS source "
                                f"ON {on_expr} "
                                f"{matched_clause}",
                                [domain_filter],
                            )  # nosem
                else:
                    cur.execute(
                        f"COPY INTO {target_table} "
                        f"FROM '{stage_path}' "
                        f"FILE_FORMAT = (TYPE = PARQUET) "
                        f"MATCH_BY_COLUMN_NAME = CASE_INSENSITIVE "
                        f"FORCE = TRUE"
                    )  # nosem
            except Exception:
                self._invalidate_table_schema_cache(target_table)
                raise
            rows_loaded = getattr(arrow_table, "num_rows", active_record_count)
            if not isinstance(rows_loaded, int):
                rows_loaded = active_record_count
            logger.debug(
                "Loaded batch %s (%d rows) via stage %s",
                batch_id,
                rows_loaded,
                stage_path,
            )
            self._append_manifest(batch_id, stage_path, rows_loaded)
            return int(rows_loaded)
        finally:
            cur.close()

    _SDTM_DELETE_MAX_PARAMS = 500

    @classmethod
    def _delete_sdtm_entries_on_cursor(
        cls,
        cur: Any,
        target_table: str,
        sdtm_entries: Sequence[dict[str, Any]],
        *,
        only_when_record_id_null: bool = False,
    ) -> int:
        unsequenced_seen: dict[tuple[Any, str], set[Any]] = {}
        unsequenced: dict[tuple[Any, str], list[Any]] = {}
        sequenced_seen: dict[tuple[Any, str, str], dict[Any, set[int]]] = {}
        sequenced: dict[tuple[Any, str, str], dict[Any, list[int]]] = {}

        for entry in sdtm_entries:
            st_id = entry.get("study_id")
            dom = str(entry.get("domain") or "").strip().upper()
            usubj = entry.get("usubjid")
            seq_col = entry.get("seq_col")
            seq_val = entry.get("seq_val")
            if not st_id or not dom or not usubj:
                continue
            if dom == "DM" or seq_col is None:
                u_group = (st_id, dom)
                seen_subjects = unsequenced_seen.setdefault(u_group, set())
                if usubj not in seen_subjects:
                    seen_subjects.add(usubj)
                    unsequenced.setdefault(u_group, []).append(usubj)
            elif seq_val is not None and _IDENTIFIER_PATTERN.match(str(seq_col)):
                s_group = (st_id, dom, str(seq_col).upper())
                seq_int = int(seq_val)
                seen_by_subj = sequenced_seen.setdefault(s_group, {})
                seen_seqs = seen_by_subj.setdefault(usubj, set())
                if seq_int not in seen_seqs:
                    seen_seqs.add(seq_int)
                    sequenced.setdefault(s_group, {}).setdefault(usubj, []).append(seq_int)

        if not unsequenced and not sequenced:
            return 0

        max_params = cls._SDTM_DELETE_MAX_PARAMS
        max_body_params = max(2, max_params - 2)
        max_seqs_per_entry = max(1, max_body_params - 1)
        null_guard = ' AND "RECORD_ID" IS NULL' if only_when_record_id_null else ""
        deleted = 0

        for (st_id, dom), usubjids in unsequenced.items():
            for start in range(0, len(usubjids), max_body_params):
                u_chunk = usubjids[start : start + max_body_params]
                placeholders = ", ".join(["%s"] * len(u_chunk))
                cur.execute(
                    f"DELETE FROM {target_table} "  # noqa: S608
                    f'WHERE "STUDYID" = %s AND "DOMAIN" = %s '
                    f'AND "USUBJID" IN ({placeholders}){null_guard}',
                    [st_id, dom, *u_chunk],
                )  # nosem
                deleted += len(u_chunk)

        for (st_id, dom, seq_col_upper), by_usubjid in sequenced.items():
            q_seq = _quote_identifier(seq_col_upper)
            by_seq: dict[int, list[Any]] = {}
            for usubj_val, seq_vals in by_usubjid.items():
                for seq_int in seq_vals:
                    by_seq.setdefault(seq_int, []).append(usubj_val)
            if len(by_seq) < len(by_usubjid):
                grouped_items: list[tuple[Any, list[Any]]] = list(by_seq.items())
                q_lhs, q_rhs = q_seq, '"USUBJID"'
            else:
                grouped_items = list(by_usubjid.items())
                q_lhs, q_rhs = '"USUBJID"', q_seq

            chunk: list[tuple[Any, list[Any]]] = []
            used_params = 0

            def _flush_chunk(
                cur_chunk: list[tuple[Any, list[Any]]],
                *,
                _st_id: Any = st_id,
                _dom: str = dom,
                _q_lhs: str = q_lhs,
                _q_rhs: str = q_rhs,
            ) -> int:
                params: list[Any] = [_st_id, _dom]
                clauses: list[str] = []
                chunk_key_count = 0
                for lhs_val, rhs_vals in cur_chunk:
                    params.append(lhs_val)
                    chunk_key_count += len(rhs_vals)
                    if len(rhs_vals) == 1:
                        params.append(rhs_vals[0])
                        clauses.append(f"({_q_lhs} = %s AND {_q_rhs} = %s)")
                    else:
                        params.extend(rhs_vals)
                        placeholders = ", ".join(["%s"] * len(rhs_vals))
                        clauses.append(f"({_q_lhs} = %s AND {_q_rhs} IN ({placeholders}))")
                cur.execute(
                    f"DELETE FROM {target_table} "  # noqa: S608
                    f'WHERE "STUDYID" = %s AND "DOMAIN" = %s '
                    f"AND ({' OR '.join(clauses)}){null_guard}",
                    params,
                )  # nosem
                return chunk_key_count

            for lhs_val, rhs_vals in grouped_items:
                for start in range(0, len(rhs_vals), max_seqs_per_entry):
                    sub_vals = rhs_vals[start : start + max_seqs_per_entry]
                    entry_params = 1 + len(sub_vals)
                    if chunk and used_params + entry_params > max_body_params:
                        deleted += _flush_chunk(chunk)
                        chunk = []
                        used_params = 0
                    chunk.append((lhs_val, sub_vals))
                    used_params += entry_params
            if chunk:
                deleted += _flush_chunk(chunk)

        return deleted

    def _execute_sdtm_reconcile_sync(
        self,
        target_table: str,
        sdtm_entries: Sequence[dict[str, Any]],
        batch_id: str,
    ) -> int:
        """Delete voided SDTM rows from *target_table* synchronously."""
        cur = self._conn.cursor()
        try:
            if not self._table_exists(cur, target_table):
                return 0
            deleted = self._delete_sdtm_entries_on_cursor(cur, target_table, sdtm_entries)
            logger.debug("Reconciled %d voided SDTM records in batch %s", deleted, batch_id)
            return deleted
        except Exception as exc:
            if getattr(exc, "errno", None) == 2003 or getattr(exc, "sqlstate", None) == "42S02":
                logger.debug(
                    "Skipping voided SDTM record reconciliation for %s (table does not exist yet)",
                    target_table,
                )
                return 0
            raise
        finally:
            cur.close()

    def _execute_adaptive_sdtm_reconcile_sync(
        self,
        target_table: str,
        where_clause: str,
        record_ids: Sequence[Any],
        sdtm_entries: Sequence[dict[str, Any]],
        batch_id: str,
    ) -> int:
        """Delete voided SDTM rows by ``RECORD_ID`` when present, falling back to composite SDTM keys."""
        cur = self._conn.cursor()
        try:
            cols_upper = self._inspect_existing_table_columns(cur, target_table)
            if cols_upper is not None:
                if not cols_upper:
                    return 0
                if "RECORD_ID" not in cols_upper:
                    if not sdtm_entries:
                        return 0
                    deleted = self._delete_sdtm_entries_on_cursor(cur, target_table, sdtm_entries)
                    logger.debug(
                        "Reconciled %d voided SDTM records via composite keys in batch %s",
                        deleted,
                        batch_id,
                    )
                    return deleted
            cur.execute(
                f"DELETE FROM {target_table} "  # noqa: S608
                f"WHERE {where_clause}",
                [self._cfg.study_key, *record_ids],
            )  # nosem
            rc = getattr(cur, "rowcount", None)
            if (
                cols_upper is not None
                and sdtm_entries
                and isinstance(rc, int)
                and not isinstance(rc, bool)
                and rc < len(record_ids)
            ):
                self._delete_sdtm_entries_on_cursor(
                    cur,
                    target_table,
                    sdtm_entries,
                    only_when_record_id_null=True,
                )
            logger.debug("Reconciled %d voided records in batch %s", len(record_ids), batch_id)
            return len(record_ids)
        except Exception as exc:
            if getattr(exc, "errno", None) == 2003 or getattr(exc, "sqlstate", None) == "42S02":
                logger.debug(
                    "Skipping voided record reconciliation for %s (table does not exist yet)",
                    target_table,
                )
                return 0
            raise
        finally:
            cur.close()

    def _stage_and_load_dm_reprojection_sync(
        self,
        target_table: str,
        dm_rows: Sequence[dict[str, Any]],
        batch_id: str,
    ) -> None:
        """Replace stale DM rows for *dm_rows* subjects with re-projected active sibling rows."""
        if not dm_rows:
            return
        cfg = self._cfg
        pa = _require_optional_dep("pyarrow", "snowflake")
        pq = _require_optional_dep("pyarrow.parquet", "snowflake")
        proc_rows = [
            _post_process_warehouse_sdtm(
                dict(r),
                mask_phi=self.config.mask_phi,
                _already_masked=True,
            )
            for r in dm_rows
        ]
        del_entries = [
            {
                "study_id": str(r.get("STUDYID") or cfg.study_key).strip(),
                "domain": "DM",
                "usubjid": str(r.get("USUBJID") or "").strip(),
                "seq_col": None,
                "seq_val": None,
            }
            for r in proc_rows
            if str(r.get("USUBJID") or "").strip()
        ]
        if del_entries:
            self._execute_sdtm_reconcile_sync(target_table, del_entries, f"{batch_id}_dm_clear")
        arrow_tbl = pa.Table.from_pylist(_harmonize_tabular_rows(proc_rows))
        merge_cols = _resolve_merge_columns(arrow_tbl)
        safe_batch = (
            _BATCH_UNSAFE_PATTERN.sub("_", f"{batch_id}_dm_reproj").strip("_") or "dm_reproj"
        )
        local_path = Path(self._staging_dir) / f"{safe_batch}.parquet"
        pq.write_table(arrow_tbl, str(local_path))
        stage_path = f"@{cfg.stage}/{cfg.stage_prefix}/{safe_batch}.parquet"
        self._execute_staged_load_sync(
            local_path,
            stage_path,
            arrow_tbl,
            merge_cols,
            len(proc_rows),
            f"{batch_id}_dm_reproj",
        )

    def _collect_post_commit_reassignment_plan(
        self,
        arrow_table: Any,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, Any] | None]]:
        """Collect superseded composite keys and re-projected DM rows after subjectKey reassignment."""
        cfg = self._cfg
        if not cfg.as_sdtm or not self.config.idempotent:
            return [], [], {}
        session_obj = get_or_create_sdtm_lineage_session(self)
        superseded_keys = session_obj.consume_superseded_sdtm_keys()
        superseded: list[dict[str, Any]] = []
        if superseded_keys:
            active_comps: set[tuple[Any, ...]] = set()
            if hasattr(arrow_table, "to_pylist"):
                for row in arrow_table.to_pylist():
                    comp = extract_sdtm_composite_key(row)
                    if comp is not None:
                        active_comps.add(comp)
            for raw_st, raw_dom, raw_usubj, seq_col, seq_val in superseded_keys:
                dom = str(raw_dom or "").strip().upper()
                st_id = str(raw_st or cfg.study_key).strip() or cfg.study_key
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
        reproj_rows: list[dict[str, Any]] = []
        reproj_muts: dict[str, dict[str, Any] | None] = {}
        if session_obj.has_pending_dm_work():
            reproj_rows, reproj_muts, _ = session_obj.flush_dm_rows(
                preserve_record_id=should_preserve_sdtm_record_id(cfg)
            )
        return superseded, reproj_rows, reproj_muts

    def _prepare_sdtm_reconcile_plan(
        self,
        records: Sequence[Any],
    ) -> tuple[
        list[Any],
        list[dict[str, Any]],
        list[dict[str, Any]],
        dict[str, dict[str, Any] | None],
    ]:
        """Prepare ``(record_ids, sdtm_entries, reproj_dm_rows, lineage_mutations)`` for SDTM void reconciliation."""
        cfg = self._cfg
        session_obj = get_or_create_sdtm_lineage_session(self)
        passthrough, _ = session_obj.reconcile_voided_dm(
            records,
            study_key=getattr(self, "_active_study_key", None) or cfg.study_key,
            sdtm_domain=cfg.sdtm_domain,
            form_domain_map=getattr(self, "_active_form_domain_map", None),
        )
        record_ids = [rid for r in passthrough if (rid := extract_record_id(r)) is not None]
        sdtm_entries = (
            resolve_voided_sdtm_keys(
                passthrough,
                self,
                study_key=getattr(self, "_active_study_key", None) or cfg.study_key,
                stream_name=getattr(self, "_active_stream_name", None) or cfg.stream_name,
                sdtm_domain=cfg.sdtm_domain,
                form_domain_map=getattr(self, "_active_form_domain_map", None),
            )
            if passthrough
            else []
        )
        lineage_mutations: dict[str, dict[str, Any] | None] = {}
        reproj_dm_rows: list[dict[str, Any]] = []
        if session_obj.has_pending_dm_work():
            reproj_dm_rows, dm_muts, _ = session_obj.flush_dm_rows(
                preserve_record_id=should_preserve_sdtm_record_id(cfg)
            )
            lineage_mutations.update(dm_muts)
        return record_ids, sdtm_entries, reproj_dm_rows, lineage_mutations

    def _execute_record_reconcile_sync(
        self,
        target_table: str,
        where_clause: str,
        record_ids: Sequence[Any],
        batch_id: str,
    ) -> int:
        """Delete voided record rows by ``RECORD_ID`` from *target_table* synchronously."""
        cur = self._conn.cursor()
        try:
            if not self._table_exists(cur, target_table):
                return 0
            cur.execute(
                f"DELETE FROM {target_table} "  # noqa: S608
                f"WHERE {where_clause}",
                [self._cfg.study_key, *record_ids],
            )  # nosem
            logger.debug("Reconciled %d voided records in batch %s", len(record_ids), batch_id)
            return len(record_ids)
        except Exception as exc:
            if getattr(exc, "errno", None) == 2003 or getattr(exc, "sqlstate", None) == "42S02":
                logger.debug(
                    "Skipping voided record reconciliation for %s (table does not exist yet)",
                    target_table,
                )
                return 0
            raise
        finally:
            cur.close()

    def _close_sync(self) -> None:
        """Close the Snowflake connection and clean up temporary staging files."""
        self._table_schema_cache.clear()
        self._table_columns_cache.clear()
        self._ensured_tables.clear()
        if self._conn is not None:
            try:
                self._conn.close()
            finally:
                self._conn = None
        if self._tmp_dir is not None:
            try:
                self._tmp_dir.cleanup()
            finally:
                self._tmp_dir = None

    def _append_manifest(self, batch_id: str, stage_path: str, row_count: int) -> None:
        """Append a manifest entry for the loaded batch (JSON-lines format)."""
        manifest_path = self._cfg.manifest_path or self._cfg.extra.get("manifest_path")
        if not manifest_path:
            return
        entry = {
            "batch_id": batch_id,
            "stage_path": stage_path,
            "row_count": row_count,
            "loaded_at": datetime.now(tz=UTC).isoformat(),
        }
        with open(manifest_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + os.linesep)


class SnowflakeExportSink(_SnowflakeSinkCoreMixin, ExportSink):
    """Stage Parquet files and bulk-load them into Snowflake.

    Parameters
    ----------
    config:
        :class:`SnowflakeSinkConfig` containing all connection details and
        staging paths.

    Raises:
        ~imednet.errors.ExportConfigurationError: When the Snowflake connector cannot be initialised or the required
            configuration values are missing.
        ImportError: When ``snowflake-connector-python`` or ``pyarrow`` are not installed.
    """

    _delegates_sdtm_redaction = True
    reconciles_deleted_on_full_sync = True

    def __init__(self, config: SnowflakeSinkConfig) -> None:
        """Initialize the Snowflake export sink.

        Args:
            config: Mandatory Snowflake-specific sink configuration.
        """
        super().__init__(config)
        self._init_warehouse_state(config)
        self._connect()

    def write_batch(self, records: Sequence[Any], *, batch_id: str) -> int:
        """Write *records* to Snowflake via Parquet staging, DDL evolution, and MERGE INTO (or COPY INTO)."""
        if not records:
            return 0

        cfg = self._cfg
        cfg.validate_identifiers(require_coordinates=True)

        safe_batch = _BATCH_UNSAFE_PATTERN.sub("_", batch_id).strip("_")
        if not safe_batch:
            raise ExportBatchError(
                f"Batch identifier {batch_id!r} resolved to an empty string after sanitization.",
                batch_id=batch_id,
            )

        active_records: Sequence[Any] = records
        should_reconcile_in_batch = self.config.idempotent and (
            not cfg.include_deleted or (cfg.as_sdtm and cfg.hard_delete)
        )
        if should_reconcile_in_batch:
            voided_records = [r for r in records if is_record_deleted(r)]
            if voided_records:
                self.reconcile_deleted(voided_records, batch_id=batch_id)
                active_records = [r for r in records if not is_record_deleted(r)]
                if not active_records:
                    return 0
        elif not cfg.include_deleted:
            active_records = [r for r in records if not is_record_deleted(r)]
            if not active_records:
                return 0

        self._seed_target_watermarks_sync(active_records)
        arrow_table, merge_columns, lineage_out = self._prepare_arrow_batch(active_records)
        stale_dm_deletes = list(self._stale_dm_delete_entries)
        local_path = Path(self._staging_dir) / f"{safe_batch}.parquet"
        pq = _require_optional_dep("pyarrow.parquet", "snowflake")
        pq.write_table(arrow_table, str(local_path))

        stage_path = f"@{cfg.stage}/{cfg.stage_prefix}/{safe_batch}.parquet"
        target_table = (
            f"{_quote_identifier(cfg.database)}."
            f"{_quote_identifier(cfg.schema)}."
            f"{_quote_identifier(cfg.table)}"
        )

        def execute_export() -> int:
            if stale_dm_deletes:
                self._execute_sdtm_reconcile_sync(
                    target_table, stale_dm_deletes, f"{batch_id}_dm_stale"
                )
            return self._execute_staged_load_sync(
                local_path,
                stage_path,
                arrow_table,
                merge_columns,
                len(active_records),
                batch_id,
            )

        written_total = self._execute_with_retry("export_warehouse", batch_id, execute_export)
        if cfg.as_sdtm and lineage_out:
            commit_sdtm_lineage(self, lineage_out)
            superseded, reproj_rows, reproj_muts = self._collect_post_commit_reassignment_plan(
                arrow_table
            )
            if superseded:
                self._execute_with_retry(
                    "reconcile_warehouse_deleted",
                    f"{batch_id}_superseded",
                    lambda: self._execute_sdtm_reconcile_sync(
                        target_table, superseded, f"{batch_id}_superseded"
                    ),
                )
            if reproj_rows:

                def _reproj_dm_sync() -> int:
                    self._stage_and_load_dm_reprojection_sync(target_table, reproj_rows, batch_id)
                    return 0

                self._execute_with_retry(
                    "export_warehouse",
                    f"{batch_id}_dm_reproj",
                    _reproj_dm_sync,
                )
            if reproj_muts:
                commit_sdtm_lineage(self, reproj_muts)
        return written_total

    def flush(self) -> None:
        """No-op: each batch is committed individually."""

    def reconcile_deleted(self, records: Sequence[Any], *, batch_id: str) -> int:
        """Delete newly voided rows from Snowflake when running idempotently."""
        if not self.config.idempotent or not records:
            return 0
        cfg = self._cfg
        cfg.validate_identifiers(require_coordinates=True)
        target_table = (
            f"{_quote_identifier(cfg.database)}."
            f"{_quote_identifier(cfg.schema)}."
            f"{_quote_identifier(cfg.table)}"
        )

        if cfg.as_sdtm:
            record_ids, sdtm_entries, reproj_dm_rows, lineage_mutations = (
                self._prepare_sdtm_reconcile_plan(records)
            )
            preserve_rid = should_preserve_sdtm_record_id(cfg)

            def _run_sdtm_reconcile() -> int:
                reconciled_cnt = 0
                if not preserve_rid or not record_ids:
                    if sdtm_entries:
                        reconciled_cnt = self._execute_sdtm_reconcile_sync(
                            target_table, sdtm_entries, batch_id
                        )
                else:
                    placeholders = ", ".join(["%s"] * len(record_ids))
                    where_clause = f'"STUDYID" = %s AND "RECORD_ID" IN ({placeholders})'
                    reconciled_cnt = self._execute_adaptive_sdtm_reconcile_sync(
                        target_table,
                        where_clause,
                        record_ids,
                        sdtm_entries,
                        batch_id,
                    )
                if reproj_dm_rows:
                    self._stage_and_load_dm_reprojection_sync(
                        target_table, reproj_dm_rows, batch_id
                    )
                return reconciled_cnt

            if not record_ids and not sdtm_entries and not reproj_dm_rows:
                if lineage_mutations:
                    commit_sdtm_lineage(self, lineage_mutations)
                return 0
            reconciled = self._execute_with_retry(
                "reconcile_warehouse_deleted",
                batch_id,
                _run_sdtm_reconcile,
            )
            if lineage_mutations:
                commit_sdtm_lineage(self, lineage_mutations)
            return reconciled

        record_ids = [rid for r in records if (rid := extract_record_id(r)) is not None]
        if not record_ids:
            return 0

        placeholders = ", ".join(["%s"] * len(record_ids))
        if cfg.naming_convention == "sdtm":
            where_clause = f'"STUDYID" = %s AND "RECORD_ID" IN ({placeholders})'
        elif cfg.naming_convention == "camelCase":
            where_clause = f'"STUDYKEY" = %s AND "RECORDID" IN ({placeholders})'
        else:
            where_clause = f"STUDY_KEY = %s AND RECORD_ID IN ({placeholders})"

        return self._execute_with_retry(
            "reconcile_warehouse_deleted",
            batch_id,
            lambda: self._execute_record_reconcile_sync(
                target_table,
                where_clause,
                record_ids,
                batch_id,
            ),
        )

    def close(self) -> None:
        """Flush buffered SDTM lineage, close Snowflake connection, and clean up staging files."""
        try:
            flush_sdtm_lineage(self)
        finally:
            self._close_sync()


class AsyncSnowflakeExportSink(_SnowflakeSinkCoreMixin, AsyncExportSink):
    """Asynchronously stage Parquet files and bulk-load them into Snowflake without blocking the event loop."""

    _delegates_sdtm_redaction = True
    reconciles_deleted_on_full_sync = True

    def __init__(self, config: SnowflakeSinkConfig) -> None:
        """Initialize the asynchronous Snowflake export sink."""
        super().__init__(config)
        self._init_warehouse_state(config)
        self._validate_required_snowflake_config()
        _require_optional_dep("snowflake.connector", "snowflake")
        self._staging_dir = ""
        self._connected: bool = False

    async def __aenter__(self) -> Self:
        """Establish Snowflake connection and local staging without blocking the event loop."""
        await self._ensure_connected()
        return await super().__aenter__()

    async def _ensure_connected(self) -> None:
        """Lazily initialize the Snowflake connection and staging directory off the event loop."""
        if self._connected and self._conn is not None:
            return
        await maybe_to_thread(self._connect)
        self._connected = True

    async def write_batch(self, records: Sequence[Any], *, batch_id: str) -> int:
        """Asynchronously stage *records* to Parquet and execute Snowflake ``PUT`` + ``MERGE INTO``/``COPY INTO``."""
        await self._ensure_connected()
        if not records:
            return 0

        cfg = self._cfg
        cfg.validate_identifiers(require_coordinates=True)

        safe_batch = _BATCH_UNSAFE_PATTERN.sub("_", batch_id).strip("_")
        if not safe_batch:
            raise ExportBatchError(
                f"Batch identifier {batch_id!r} resolved to an empty string after sanitization.",
                batch_id=batch_id,
            )

        active_records: Sequence[Any] = records
        should_reconcile_in_batch = self.config.idempotent and (
            not cfg.include_deleted or (cfg.as_sdtm and cfg.hard_delete)
        )
        if should_reconcile_in_batch:
            voided_records = [r for r in records if is_record_deleted(r)]
            if voided_records:
                await self.reconcile_deleted(voided_records, batch_id=batch_id)
                active_records = [r for r in records if not is_record_deleted(r)]
                if not active_records:
                    return 0
        elif not cfg.include_deleted:
            active_records = [r for r in records if not is_record_deleted(r)]
            if not active_records:
                return 0

        await maybe_to_thread(self._seed_target_watermarks_sync, active_records)
        arrow_table, merge_columns, lineage_out = await self._run_cpu_bound(
            len(active_records), self._prepare_arrow_batch, active_records
        )
        stale_dm_deletes = list(self._stale_dm_delete_entries)
        local_path = Path(self._staging_dir) / f"{safe_batch}.parquet"

        def _stage_parquet_sync() -> None:
            pq = _require_optional_dep("pyarrow.parquet", "snowflake")
            pq.write_table(arrow_table, str(local_path))

        await maybe_to_thread(_stage_parquet_sync)

        stage_path = f"@{cfg.stage}/{cfg.stage_prefix}/{safe_batch}.parquet"
        target_table = (
            f"{_quote_identifier(cfg.database)}."
            f"{_quote_identifier(cfg.schema)}."
            f"{_quote_identifier(cfg.table)}"
        )

        async def execute_export() -> int:
            if stale_dm_deletes:
                await maybe_to_thread(
                    self._execute_sdtm_reconcile_sync,
                    target_table,
                    stale_dm_deletes,
                    f"{batch_id}_dm_stale",
                )
            return await maybe_to_thread(
                self._execute_staged_load_sync,
                local_path,
                stage_path,
                arrow_table,
                merge_columns,
                len(active_records),
                batch_id,
            )

        written_total = await self._execute_with_retry("export_warehouse", batch_id, execute_export)
        if cfg.as_sdtm and lineage_out:
            await async_commit_sdtm_lineage(self, lineage_out)
            superseded, reproj_rows, reproj_muts = await self._run_cpu_bound(
                len(active_records),
                self._collect_post_commit_reassignment_plan,
                arrow_table,
            )
            if superseded:

                async def _del_superseded() -> int:
                    return await maybe_to_thread(
                        self._execute_sdtm_reconcile_sync,
                        target_table,
                        superseded,
                        f"{batch_id}_superseded",
                    )

                await self._execute_with_retry(
                    "reconcile_warehouse_deleted",
                    f"{batch_id}_superseded",
                    _del_superseded,
                )
            if reproj_rows:

                async def _reproj_dm() -> int:
                    await maybe_to_thread(
                        self._stage_and_load_dm_reprojection_sync,
                        target_table,
                        reproj_rows,
                        batch_id,
                    )
                    return 0

                await self._execute_with_retry(
                    "export_warehouse",
                    f"{batch_id}_dm_reproj",
                    _reproj_dm,
                )
            if reproj_muts:
                await async_commit_sdtm_lineage(self, reproj_muts)
        return written_total

    async def flush(self) -> None:
        """No-op: each batch is committed individually."""

    async def reconcile_deleted(self, records: Sequence[Any], *, batch_id: str) -> int:
        """Asynchronously delete newly voided rows from Snowflake when running idempotently."""
        if not self.config.idempotent or not records:
            return 0
        await self._ensure_connected()
        cfg = self._cfg
        cfg.validate_identifiers(require_coordinates=True)
        target_table = (
            f"{_quote_identifier(cfg.database)}."
            f"{_quote_identifier(cfg.schema)}."
            f"{_quote_identifier(cfg.table)}"
        )

        if cfg.as_sdtm:
            record_ids, sdtm_entries, reproj_dm_rows, lineage_mutations = await self._run_cpu_bound(
                len(records), self._prepare_sdtm_reconcile_plan, records
            )
            preserve_rid = should_preserve_sdtm_record_id(cfg)
            if not record_ids and not sdtm_entries and not reproj_dm_rows:
                if lineage_mutations:
                    await async_commit_sdtm_lineage(self, lineage_mutations)
                return 0

            def _run_sdtm_reconcile_sync() -> int:
                reconciled_cnt = 0
                if not preserve_rid or not record_ids:
                    if sdtm_entries:
                        reconciled_cnt = self._execute_sdtm_reconcile_sync(
                            target_table, sdtm_entries, batch_id
                        )
                else:
                    placeholders = ", ".join(["%s"] * len(record_ids))
                    where_clause = f'"STUDYID" = %s AND "RECORD_ID" IN ({placeholders})'
                    reconciled_cnt = self._execute_adaptive_sdtm_reconcile_sync(
                        target_table,
                        where_clause,
                        record_ids,
                        sdtm_entries,
                        batch_id,
                    )
                if reproj_dm_rows:
                    self._stage_and_load_dm_reprojection_sync(
                        target_table, reproj_dm_rows, batch_id
                    )
                return reconciled_cnt

            async def execute_sdtm_reconcile() -> int:
                return await maybe_to_thread(_run_sdtm_reconcile_sync)

            reconciled = await self._execute_with_retry(
                "reconcile_warehouse_deleted",
                batch_id,
                execute_sdtm_reconcile,
            )
            if lineage_mutations:
                await async_commit_sdtm_lineage(self, lineage_mutations)
            return reconciled

        record_ids = [rid for r in records if (rid := extract_record_id(r)) is not None]
        if not record_ids:
            return 0

        placeholders = ", ".join(["%s"] * len(record_ids))
        if cfg.naming_convention == "sdtm":
            where_clause = f'"STUDYID" = %s AND "RECORD_ID" IN ({placeholders})'
        elif cfg.naming_convention == "camelCase":
            where_clause = f'"STUDYKEY" = %s AND "RECORDID" IN ({placeholders})'
        else:
            where_clause = f"STUDY_KEY = %s AND RECORD_ID IN ({placeholders})"

        async def execute_reconcile() -> int:
            return await maybe_to_thread(
                self._execute_record_reconcile_sync,
                target_table,
                where_clause,
                record_ids,
                batch_id,
            )

        return await self._execute_with_retry(
            "reconcile_warehouse_deleted",
            batch_id,
            execute_reconcile,
        )

    async def close(self) -> None:
        """Asynchronously flush buffered SDTM lineage, close Snowflake, and clean up staging."""
        try:
            await async_flush_sdtm_lineage(self)
        finally:
            await maybe_to_thread(self._close_sync)
            self._connected = False


def export_to_snowflake(
    sdk: ImednetFacade,
    study_key: str,
    *,
    config: SnowflakeSinkConfig,
    mask_phi: bool | None = None,
) -> int:
    """Export study records to Snowflake using :class:`SnowflakeExportSink`."""
    if is_async_facade(sdk):
        raise TypeError(
            "export_to_snowflake() requires a synchronous ImednetSDK (ImednetFacade); "
            "use await async_export_to_snowflake(...) with AsyncImednetSDK."
        )
    resolved_cfg = replace(config, mask_phi=mask_phi) if mask_phi is not None else config

    run_id = uuid.uuid4().hex[:12]
    return run_streaming_export(
        sdk,
        study_key,
        lambda: SnowflakeExportSink(config=resolved_cfg),
        resolved_cfg,
        stream_name=f"snowflake_{resolved_cfg.table}",
        batch_id_prefix=f"{study_key}/records/{run_id}",
        quality_gate_fn=apply_quality_gate,
    )


async def async_export_to_snowflake(
    sdk: AsyncImednetFacade,
    study_key: str,
    *,
    config: SnowflakeSinkConfig,
    mask_phi: bool | None = None,
) -> int:
    """Asynchronously export study records to Snowflake using :class:`AsyncSnowflakeExportSink`."""
    if not is_async_facade(sdk):
        raise TypeError(
            "async_export_to_snowflake() requires an AsyncImednetSDK (AsyncImednetFacade); "
            "use export_to_snowflake(...) with ImednetSDK."
        )
    resolved_cfg = replace(config, mask_phi=mask_phi) if mask_phi is not None else config

    run_id = uuid.uuid4().hex[:12]
    return await async_run_streaming_export(
        sdk,
        study_key,
        lambda: AsyncSnowflakeExportSink(config=resolved_cfg),
        resolved_cfg,
        stream_name=f"snowflake_{resolved_cfg.table}",
        batch_id_prefix=f"{study_key}/records/{run_id}",
        quality_gate_fn=async_apply_quality_gate,
    )


__all__ = [
    "AsyncSnowflakeExportSink",
    "SnowflakeExportSink",
    "SnowflakeSinkConfig",
    "async_export_to_snowflake",
    "export_to_snowflake",
]
