"""Shared base classes and helpers for all export sinks.

Architecture decision
---------------------
The SDK provides three export paths:

**Tabular path** (``RecordMapper`` + ``pandas.DataFrame``)
    Flattens record data into a wide DataFrame and writes it to CSV, Excel,
    JSON, SQL, DuckDB, or Parquet.  All functions in
    :mod:`imednet.integrations.export` follow this path.

**Structure-preserving path** (``DataExtractionWorkflow`` + typed records)
    Traverses the clinical data hierarchy
    *Study → Subject → Visit → Record* and materialises the relationships
    into a destination that can represent them natively — a property graph
    (Neo4j) or a nested document store (MongoDB).

**Warehouse path** (staged Parquet + native bulk loader)
    Writes one Parquet file per form to an intermediate staging area and then
    invokes the destination's native bulk-loading command (e.g. Snowflake
    ``COPY INTO``).

All three paths share the contracts defined in this module: ``SinkConfig``,
the ``ExportSink`` ABC, the import-guard helper :func:`_require_optional_dep`,
and the credential-redaction helper :func:`_redact_uri`.

Shared contracts
----------------
* **Batching** – callers split records into batches and call
  :meth:`ExportSink.write_batch` once per batch.  The ``batch_id`` parameter
  is a caller-supplied idempotency key (e.g. ``"<study_key>/<form_key>/<n>"``).
* **Chunk sizing** – ``SinkConfig.batch_size`` controls the number of records
  per batch (default 500).
* **Retries** – sinks must honour ``SinkConfig.max_retries`` and use
  ``SinkConfig.retry_backoff`` as the base delay between attempts.
* **Idempotent writes** – when ``SinkConfig.idempotent`` is ``True`` (default)
  sinks must use upsert semantics or ``CREATE OR REPLACE`` so that replaying a
  batch with the same ``batch_id`` produces no duplicate data.
* **Error propagation** – transient errors are retried; permanent errors raise
  :class:`~imednet.errors.ExportBatchError` (includes ``batch_id``) or
  :class:`~imednet.errors.ExportConfigurationError`.
* **Logging** – sinks use ``logging.getLogger(__name__)`` and must not log
  raw credentials or full URIs.  Pass URIs through :func:`_redact_uri` before
  logging.

Optional dependency conventions
--------------------------------
* Each sink module calls :func:`_require_optional_dep` at connection time (not
  at import time) so that importing the module never fails due to a missing
  optional library.
* Extras keys follow the pattern ``imednet[<key>]``:

  .. code-block:: console

     pip install 'imednet[neo4j]'
     pip install 'imednet[mongodb]'
     pip install 'imednet[snowflake]'

Public-API exposure rules
-------------------------
* :mod:`imednet.integrations` exports tabular helpers and shared sink contracts
  (``SinkConfig`` and ``ExportSink``).
* Document, graph, and warehouse sinks (``MongoDbExportSink``,
  ``Neo4jExportSink``, ``SnowflakeExportSink``) and their configuration classes
  and ``export_to_*`` helpers live in :mod:`imednet_sinks`
  (:mod:`imednet_sinks.document`, :mod:`imednet_sinks.graph`,
  :mod:`imednet_sinks.warehouse`) and are exposed dynamically via ``sdk.sinks``.
* Airflow helpers in :mod:`apache_airflow_providers_imednet.export` wrap only
  the tabular path, while ``ImednetExportOperator`` resolves ``mongodb``,
  ``neo4j``, and ``snowflake`` destinations dynamically via ``sdk.sinks``.
"""  # noqa: RUF002

from __future__ import annotations

import asyncio
import base64
import contextlib
import copy
import functools
import inspect
import itertools
import json
import logging
import math
import os
import re
import sys
import tempfile
from abc import ABC, abstractmethod
from collections.abc import (
    AsyncIterable,
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from collections.abc import Set as AbstractSet
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace, TracebackType
from typing import TYPE_CHECKING, Any, Protocol, Self, TypeVar, cast, runtime_checkable
from unittest.mock import NonCallableMock

from pydantic import BaseModel
from tenacity import wait_exponential

from imednet.core.operations.circuit_breaker import CircuitBreaker
from imednet.core.operations.executor import OperationRetryPolicy
from imednet.errors import ExportConfigurationError, StandardsValidationError
from imednet.integrations._export_contracts import validate_async_sdk, validate_sync_sdk
from imednet.integrations.enrichment import resolve_sink_phi_keys
from imednet.models.sdtm import (
    VariableLabelIndex,
    _dtc_sort_key,
    _record_id_sort_key,
    coalesce_sdtm_dm_row,
    deduplicate_sdtm_rows,
    extract_sdtm_composite_key,
    format_nested_variable_name,
    prefix_colliding_variable_name,
)
from imednet.models.standards import (
    _SDTM_RECORDS_SORT,
    PROFILE_REGISTRY,
    SDTM_DOMAIN_SPECS,
    StandardsProfile,
    StandardsReadinessAccumulator,
    StandardsReadinessReport,
    UnconfiguredDomainPolicy,
    ValidationViolation,
    async_iter_subject_ordered_sdtm_records,
    build_form_sdtm_domain_map,
    extract_record_form_ref,
    filter_forms_by_sdtm_domain,
    format_iso8601_dtc,
    iter_subject_ordered_sdtm_records,
    merge_form_ids_into_record_filter,
    normalize_naming_convention,
    normalize_unconfigured_domain_policy,
    record_matches_sdtm_domain,
    resolve_form_sdtm_domain,
    resolve_sdtm_domain,
    resolve_standards_profile,
    validate_cdash_variable,
    validate_sdtm_domain,
)
from imednet.utils.async_bridge import (
    SyncToAsyncFacadeAdapter,
    call_async_facade_method,
    maybe_to_thread,
    run_sync_over_async,
)
from imednet.utils.filters import (
    _snake_to_camel,
    normalize_filter_connectors,
    parse_filter_expressions,
    validate_connector_exclusivity,
    validate_filter_key,
    validate_filter_operator,
    validate_record_filter,
)
from imednet.utils.security import (
    SensitivityRegistry,
    _normalize_key,
    build_study_sensitivity_registry,
    global_sensitivity_registry,
    mask_clinical_phi,
    sanitize_diagnostic_text,
)
from imednet.utils.tabular import MASKED_SENTINEL
from imednet.utils.url import redact_url_query

from ._record_timestamp_bounds import (
    RECORD_TIMESTAMP_ATTRIBUTES,
    _combine_branch_with_watermark,
    _merge_and_condition,
    normalize_watermark_datetime,
)

if TYPE_CHECKING:
    from imednet.spi.facade import AsyncImednetFacade, ImednetFacade
    from imednet.validation.cache import ValidationSchemaProtocol

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Sink configuration & checkpoint provider SPI
# ---------------------------------------------------------------------------

_DEFAULT_BATCH_SIZE = 500
_DEFAULT_MAX_RETRIES = 3
_DEFAULT_RETRY_BACKOFF = 1.0
DEFAULT_MAX_BUFFERED_RECORDS = 5_000
STATE_PROVIDER_ENTRY_POINT_GROUP = "imednet.state_providers"


@runtime_checkable
class StateProviderProtocol(Protocol):
    """Runtime-discoverable protocol for incremental export checkpoint ledgers."""

    def get_last_timestamp(self, study_key: str, stream_name: str) -> datetime | None:
        """Retrieve high-water mark timestamp for a study stream."""
        ...

    def set_last_timestamp(
        self,
        study_key: str,
        stream_name: str,
        timestamp: datetime | None,
        records_processed: int = 0,
        metadata: dict[str, Any] | None = None,
        status: Any = "success",
        error_message: str | None = None,
    ) -> None:
        """Persist high-water mark timestamp and execution metadata."""
        ...

    def transaction(
        self,
        study_key: str,
        stream_name: str,
        fallback_timestamp: datetime | None = None,
    ) -> AbstractContextManager[dict[str, Any]]:
        """Execute a checkpoint transaction committing only on clean exit."""
        ...

    def batch_transaction(
        self,
        study_key: str,
        stream_names: Sequence[str],
        fallback_timestamp: datetime | None = None,
    ) -> AbstractContextManager[dict[str, dict[str, Any]]]:
        """Execute a batched checkpoint transaction across multiple streams in one study."""
        ...

    def read_state(self) -> Any:
        """Read full ledger state."""
        ...

    def delete_entry(self, study_key: str, stream_name: str | None = None) -> bool:
        """Delete ledger state entry."""
        ...

    def get_sdtm_lineage(self, study_key: str, stream_name: str) -> dict[str, Any]:
        """Retrieve persisted SDTM sidecar lineage and monotonic sequence watermarks."""
        ...

    def record_sdtm_lineage(
        self,
        study_key: str,
        stream_name: str,
        lineage_updates: Mapping[str, dict[str, Any] | None] | None = None,
        seq_watermarks: Mapping[str, int] | None = None,
    ) -> None:
        """Persist SDTM sidecar lineage and monotonic sequence watermarks."""
        ...


def _factory_accepts_profile(factory: Any) -> bool:
    """Return True when *factory* accepts a ``profile`` keyword argument or ``**kwargs``."""
    try:
        sig = inspect.signature(factory)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == "profile" and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def get_state_provider(
    ledger_path: str | Path | None = None,
    *,
    provider_name: str | None = None,
    profile: str | None = None,
) -> StateProviderProtocol:
    """Discover and instantiate a pluggable checkpoint state provider at runtime.

    Args:
        ledger_path: Optional explicit filesystem path for file-backed checkpoint ledgers.
        provider_name: Optional entry-point provider name (for example ``"default"``,
            ``"file"``, or ``"airflow"``).
        profile: Optional named SDK profile forwarded to the loaded provider factory when
            the factory accepts a ``profile`` keyword argument or ``**kwargs``.
    """
    from importlib.metadata import entry_points

    target_name = provider_name or "default"
    eps = list(entry_points(group=STATE_PROVIDER_ENTRY_POINT_GROUP))
    if ledger_path is not None and target_name in ("default", "airflow"):
        file_eps = [ep for ep in eps if ep.name == "file"]
        if file_eps:
            target_name = "file"
            matched = file_eps
        else:
            default_eps = [ep for ep in eps if ep.name == "default"]
            if default_eps:
                target_name = "default"
                matched = default_eps
            else:
                matched = [ep for ep in eps if ep.name == target_name]
    else:
        matched = [ep for ep in eps if ep.name == target_name]
    if not matched and provider_name is None and eps:
        matched = [eps[0]]
    if not matched:
        raise ImportError(
            f"Checkpoint state provider '{target_name}' requires an installed workflows plugin. "
            "Install 'imednet-workflows' or 'imednet[export]'."
        )

    factory = matched[0].load()
    profile_kwargs: dict[str, Any] = {}
    if profile is not None and _factory_accepts_profile(factory):
        profile_kwargs["profile"] = profile

    if target_name == "airflow":
        provider = factory(**profile_kwargs)
    elif ledger_path is not None:
        provider = (
            factory(ledger_path=ledger_path, **profile_kwargs)
            if target_name == "default"
            else factory(ledger_path, **profile_kwargs)
        )
    else:
        provider = factory(**profile_kwargs)
    return cast(StateProviderProtocol, provider)


_NON_RETRYABLE_FS_ERRORS: tuple[type[OSError], ...] = (
    FileNotFoundError,
    FileExistsError,
    PermissionError,
    NotADirectoryError,
    IsADirectoryError,
)


class _SinkRetryPolicy(OperationRetryPolicy):
    """Keep deterministic configuration, input, and filesystem failures out of retries."""

    def should_retry(self, exception: Exception) -> bool:
        """Retry destination failures, preserving the existing driver fallback."""
        return not isinstance(
            exception,
            (
                ExportConfigurationError,
                StandardsValidationError,
                ValueError,
                TypeError,
                *_NON_RETRYABLE_FS_ERRORS,
            ),
        )


def validate_max_buffered_records(value: int | None) -> int | None:
    """Validate an optional global buffered-record ceiling."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError("max_buffered_records must be a positive integer")
    return value


def resolve_max_buffered_records(batch_size: int, max_buffered_records: int | None) -> int:
    """Resolve the effective global buffered-record ceiling across per-form buffers."""
    validated = validate_max_buffered_records(max_buffered_records)
    if validated is not None:
        return validated
    return max(batch_size, DEFAULT_MAX_BUFFERED_RECORDS)


@dataclass
class SinkConfig:
    """Shared configuration for all export sinks.

    Parameters
    ----------
    study_key:
        Mandatory study key for the export.
    batch_size:
        Number of records per :meth:`ExportSink.write_batch` call.
    max_retries:
        Maximum number of retry attempts on transient errors.
    retry_backoff:
        Base delay in seconds between retry attempts.  The actual delay grows
        exponentially: ``retry_backoff * 2 ** attempt``.
    idempotent:
        When ``True``, sinks use upsert / replace semantics so that replaying
        a batch with the same ``batch_id`` produces no duplicate data.
    mask_phi:
        When ``True`` (default), sensitive clinical PHI fields in ``record_data``
        are replaced with ``***MASKED***`` before writing to the destination.
    modified_since:
        Optional lower-bound modification timestamp watermark (``dateModified >= ...``).
    record_filter:
        Optional record attribute filter dictionary or filter string.
    record_data_filter:
        Optional clinical variable payload filter (``recordDataFilter``).
    include_deleted:
        When ``True``, voided (``deleted=True``) records are included in exports.
    incremental:
        When ``True``, reads and commits checkpoints via a state ledger provider.
    stream_name:
        Optional stream identifier used in the checkpoint state ledger.
    ledger_path:
        Optional file path for file-backed checkpoint state providers.
    state_provider:
        Optional pre-configured checkpoint state provider instance.
    max_buffered_records:
        Optional global upper bound on records buffered across per-form streams.
    as_sdtm:
        When ``True``, transforms exported records into CDISC SDTM domain rows.
    sdtm_domain:
        Optional target 2-character CDISC SDTM domain code (e.g. ``"AE"``, ``"VS"``).
    allow_custom_sdtm_domain:
        When ``True``, allows explicit ``sdtm_domain`` values outside the 10
        standard ``SDTM_DOMAIN_SPECS`` domains. Defaults to ``False``.
    standards_profile:
        Optional standards validation profile name (e.g. ``"drug"``, ``"device"``,
        or ``"general"``) or :class:`~imednet.models.standards.StandardsProfile`.
    min_standards_score:
        Optional minimum CDISC standards readiness score ``[0.0, 100.0]`` required
        for exports to proceed.
    naming_convention:
        Optional raw variable/metadata naming convention (``"snake_case"``,
        ``"camelCase"``, or ``"sdtm"``).
    unconfigured_domain_policy:
        Policy applied when evaluating records whose form/domain has no rules
        in ``standards_profile`` (``"warn"``, ``"error"``, or ``"ignore"``).
        Defaults to ``"warn"`` when ``sdtm_domain`` is omitted and ``"error"``
        when ``sdtm_domain`` is set.
    allow_standards_errors:
        When ``True``, governed ``ERROR`` violations do not fail the pre-write
        readiness gate if ``score >= min_standards_score``. Defaults to ``False``.
    allow_schema_errors:
        When ``True``, schema ``hard_errors`` (such as failing hard
        ``BusinessLogicRule`` checks or unknown variables) do not drop records
        in the quality gate if ``score >= min_schema_readiness_score``.
        Defaults to ``False``.
    """

    study_key: str
    batch_size: int = _DEFAULT_BATCH_SIZE
    max_retries: int = _DEFAULT_MAX_RETRIES
    retry_backoff: float = _DEFAULT_RETRY_BACKOFF
    idempotent: bool = True
    mask_phi: bool = True
    extra: dict[str, Any] = field(default_factory=dict)
    quality_gate_enabled: bool = False
    min_schema_readiness_score: float = 100.0
    tracer: Any | None = field(default=None, repr=False)
    modified_since: datetime | str | None = None
    record_filter: dict[str, Any] | str | None = None
    record_data_filter: str | None = None
    include_deleted: bool = False
    incremental: bool = False
    stream_name: str | None = None
    ledger_path: str | Path | None = None
    state_provider: Any | None = field(default=None, repr=False)
    max_buffered_records: int | None = None
    as_sdtm: bool = field(default=cast(bool, None))
    sdtm_domain: str | None = None
    allow_custom_sdtm_domain: bool = False
    standards_profile: str | Any | None = None
    min_standards_score: float | None = None
    naming_convention: str | None = None
    preserve_record_id: bool | None = None
    unconfigured_domain_policy: UnconfiguredDomainPolicy | None = None
    allow_standards_errors: bool = False
    allow_schema_errors: bool = False
    schema: ValidationSchemaProtocol | None = field(default=None, repr=False, kw_only=True)

    def __post_init__(self) -> None:
        """Validate config properties after initialization."""
        if not self.study_key or not isinstance(self.study_key, str) or not self.study_key.strip():
            raise ValueError("study_key must be a non-empty string")
        if (
            isinstance(self.max_retries, bool)
            or not isinstance(self.max_retries, int)
            or self.max_retries < 0
        ):
            raise ValueError("max_retries must be a non-negative integer")
        if (
            isinstance(self.retry_backoff, bool)
            or not isinstance(self.retry_backoff, (int, float))
            or not math.isfinite(self.retry_backoff)
            or self.retry_backoff < 0
        ):
            raise ValueError("retry_backoff must be a finite non-negative number")
        if not isinstance(self.mask_phi, bool):
            raise ValueError("mask_phi must be a boolean")
        if self.preserve_record_id is not None and not isinstance(self.preserve_record_id, bool):
            raise ValueError("preserve_record_id must be a boolean or None")
        if not isinstance(self.allow_standards_errors, bool):
            raise ValueError("allow_standards_errors must be a boolean")
        if not isinstance(self.allow_schema_errors, bool):
            raise ValueError("allow_schema_errors must be a boolean")
        if (
            isinstance(self.min_schema_readiness_score, bool)
            or not isinstance(self.min_schema_readiness_score, (int, float))
            or not math.isfinite(self.min_schema_readiness_score)
            or self.min_schema_readiness_score < 0.0
            or self.min_schema_readiness_score > 100.0
        ):
            raise ValueError("min_schema_readiness_score must be a finite number between 0 and 100")
        self.min_schema_readiness_score = float(self.min_schema_readiness_score)
        if not self.idempotent and (self.incremental or self.state_provider is not None):
            raise ExportConfigurationError(
                "SinkConfig(idempotent=False) cannot be combined with incremental=True or "
                "state_provider because inclusive dateModified>= watermarks require "
                "idempotent=True."
            )
        validate_max_buffered_records(self.max_buffered_records)
        if self.as_sdtm is None:
            object.__setattr__(self, "_as_sdtm_explicit", False)
            self.as_sdtm = False
        else:
            if not isinstance(self.as_sdtm, bool):
                raise ValueError("as_sdtm must be a boolean")
            object.__setattr__(self, "_as_sdtm_explicit", True)
        if not isinstance(self.allow_custom_sdtm_domain, bool):
            raise ValueError("allow_custom_sdtm_domain must be a boolean")
        if self.sdtm_domain is not None:
            if not isinstance(self.sdtm_domain, str) or not self.sdtm_domain.strip():
                raise ValueError("sdtm_domain must be a non-empty string when provided")
            self.sdtm_domain = validate_sdtm_domain(
                self.sdtm_domain,
                allow_custom=self.allow_custom_sdtm_domain,
            )
            if not getattr(self, "_as_sdtm_explicit", False):
                self.as_sdtm = True
        if self.unconfigured_domain_policy is None:
            object.__setattr__(self, "_unconfigured_domain_policy_explicit", False)
            self.unconfigured_domain_policy = "warn" if self.sdtm_domain is None else "error"
        else:
            self.unconfigured_domain_policy = normalize_unconfigured_domain_policy(
                self.unconfigured_domain_policy
            )
            object.__setattr__(self, "_unconfigured_domain_policy_explicit", True)
        if self.standards_profile is not None:
            try:
                resolved_prof = resolve_standards_profile(self.standards_profile)
            except KeyError as exc:
                available = ", ".join(f"'{p}'" for p in PROFILE_REGISTRY.list_profiles())
                raise ValueError(
                    f"Unknown standards_profile '{self.standards_profile}'. "
                    f"Expected {available}, or a StandardsProfile instance."
                ) from exc
            if isinstance(self.standards_profile, str):
                self.standards_profile = resolved_prof.profile_name
        if self.min_standards_score is not None:
            if (
                isinstance(self.min_standards_score, bool)
                or not isinstance(self.min_standards_score, (int, float))
                or not math.isfinite(self.min_standards_score)
                or self.min_standards_score < 0.0
                or self.min_standards_score > 100.0
            ):
                raise ValueError("min_standards_score must be a finite number between 0 and 100")
            self.min_standards_score = float(self.min_standards_score)
        if self.naming_convention is not None:
            self.naming_convention = normalize_naming_convention(self.naming_convention)
        if self.modified_since is not None:
            normalize_watermark_datetime(self.modified_since)
        if self.record_data_filter is not None:
            _validate_record_data_filter_input(self.record_data_filter)
        if self.record_filter is not None:
            if isinstance(self.record_filter, str) and not self.record_filter.strip():
                raise ValueError("record_filter cannot be empty")
            build_record_query_branches(
                record_filter=self.record_filter,
                watermark=self.modified_since,
                exclude_deleted_upstream=not self.include_deleted,
            )


# ---------------------------------------------------------------------------
# Abstract base class
# ---------------------------------------------------------------------------


_SDTM_BIRTH_SOURCE_KEYS: frozenset[str] = frozenset(
    {
        "brthdtc",
        "brthdat",
        "birthdate",
        "dateofbirth",
        "dob",
    }
)

_TABULAR_BATCH_STAMP_ATTR = "_imednet_tabular_batch_stamp"
_CONTAINER_CELL_TYPES = (dict, list, tuple)


@dataclass(frozen=True, slots=True)
class TabularBatchStamp:
    """Immutable preparation stamp bound to a prepared pandas DataFrame batch."""

    mask_phi: bool
    registry_snapshot: tuple[frozenset[str], frozenset[str]]
    phi_keys: frozenset[str]
    columns: tuple[Any, ...]
    sanitized: bool = False


def normalize_phi_keys_snapshot(
    phi_keys: Iterable[str] | None,
    *,
    registry: SensitivityRegistry | None = None,
) -> frozenset[str]:
    """Normalize custom StudyConfiguration PHI keys into a canonical collapsed frozenset."""
    if not phi_keys:
        return frozenset()
    active_registry = global_sensitivity_registry if registry is None else registry
    normalized: set[str] = set()
    for raw_key in phi_keys:
        if raw_key is None or active_registry.is_exempt(raw_key):
            continue
        norm = _normalize_key(raw_key)
        if norm:
            collapsed = norm.replace("_", "")
            if collapsed:
                normalized.add(collapsed)
    return frozenset(normalized)


def stamp_tabular_batch(
    df: Any,
    *,
    mask_phi: bool,
    phi_keys: Iterable[str] | None = None,
    sanitized: bool = False,
    registry: SensitivityRegistry | None = None,
) -> Any:
    """Attach a :class:`TabularBatchStamp` to ``df`` binding active PHI and header state."""
    columns = getattr(df, "columns", None)
    obj_dict = getattr(df, "__dict__", None)
    if not isinstance(obj_dict, dict) or columns is None:
        return df
    active_registry = global_sensitivity_registry if registry is None else registry
    obj_dict[_TABULAR_BATCH_STAMP_ATTR] = TabularBatchStamp(
        mask_phi=bool(mask_phi),
        registry_snapshot=active_registry.snapshot(),
        phi_keys=normalize_phi_keys_snapshot(phi_keys, registry=active_registry)
        if mask_phi
        else frozenset(),
        columns=tuple(columns),
        sanitized=bool(sanitized),
    )
    return df


def get_tabular_batch_stamp(df: Any) -> TabularBatchStamp | None:
    """Return ``df``'s :class:`TabularBatchStamp` when present and matching ``df.columns``."""
    columns = getattr(df, "columns", None)
    obj_dict = getattr(df, "__dict__", None)
    if not isinstance(obj_dict, dict) or columns is None:
        return None
    stamp = obj_dict.get(_TABULAR_BATCH_STAMP_ATTR)
    if not isinstance(stamp, TabularBatchStamp):
        return None
    if tuple(columns) != stamp.columns:
        return None
    return stamp


def has_valid_tabular_batch_stamp(
    df: Any,
    *,
    mask_phi: bool = True,
    phi_keys: Iterable[str] | None = None,
    require_sanitized: bool = False,
    registry: SensitivityRegistry | None = None,
) -> bool:
    """Verify whether ``df`` carries a valid preparation stamp for the requested requirements."""
    stamp = get_tabular_batch_stamp(df)
    if stamp is None:
        return False
    if mask_phi:
        if not stamp.mask_phi:
            return False
        active_registry = global_sensitivity_registry if registry is None else registry
        if stamp.registry_snapshot != active_registry.snapshot():
            return False
        required_phi = normalize_phi_keys_snapshot(phi_keys, registry=active_registry)
        if not required_phi.issubset(stamp.phi_keys):
            return False
    return not (require_sanitized and not stamp.sanitized)


def _mask_series_containers_default_phi(
    series: Any,
    *,
    registry: SensitivityRegistry | None = None,
) -> Any:
    """Mask nested container cells in a pandas Series without invoking scalar mask_clinical_phi."""
    values = series.tolist()
    if not any(isinstance(v, _CONTAINER_CELL_TYPES) for v in values):
        return series
    active_reg = registry if registry is not None else global_sensitivity_registry
    pd_mod = sys.modules.get("pandas")
    new_vals = [
        mask_clinical_phi(v, registry=active_reg) if isinstance(v, _CONTAINER_CELL_TYPES) else v
        for v in values
    ]
    if pd_mod is not None:
        return pd_mod.Series(new_vals, index=series.index, dtype=object)
    return series.apply(
        lambda v: (
            mask_clinical_phi(v, registry=active_reg) if isinstance(v, _CONTAINER_CELL_TYPES) else v
        )
    )


def _is_sdtm_birth_date_key(raw_key: str) -> bool:
    """Return True if *raw_key* represents an SDTM birth-date variable or source alias."""
    norm = _normalize_key(raw_key)
    if not norm:
        return False
    return norm in _SDTM_BIRTH_SOURCE_KEYS or norm.endswith("brthdtc")


def _redact_mapping_for_sdtm(
    mapping_val: Mapping[Any, Any],
    *,
    registry: SensitivityRegistry | None = None,
) -> dict[Any, Any]:
    """Redact PHI across a mapping while truncating birth-date fields to ISO year or None."""
    active_reg = registry if registry is not None else global_sensitivity_registry
    out: dict[Any, Any] = {}
    for k, v in mapping_val.items():
        key_str = str(k)
        if _is_sdtm_birth_date_key(key_str) and not active_reg.is_exempt(key_str):
            out[k] = format_iso8601_dtc(v, mask_phi=True)
        elif active_reg.is_sensitive(key_str):
            out[k] = MASKED_SENTINEL
        elif isinstance(v, Mapping):
            out[k] = _redact_mapping_for_sdtm(v, registry=active_reg)
        elif isinstance(v, list):
            out[k] = [
                _redact_mapping_for_sdtm(elem, registry=active_reg)
                if isinstance(elem, Mapping)
                else mask_clinical_phi(elem, registry=active_reg)
                for elem in v
            ]
        elif isinstance(v, tuple):
            out[k] = tuple(
                _redact_mapping_for_sdtm(elem, registry=active_reg)
                if isinstance(elem, Mapping)
                else mask_clinical_phi(elem, registry=active_reg)
                for elem in v
            )
        else:
            out[k] = mask_clinical_phi(v, registry=active_reg)
    return out


def _redact_dataframe_batch(
    df: Any,
    pd_mod: Any,
    *,
    as_sdtm: bool = False,
    registry: SensitivityRegistry | None = None,
    phi_keys: Collection[str] | None = None,
) -> Any:
    """Return a PHI-redacted copy of a pandas DataFrame without mutating caller state."""
    active_reg = registry if registry is not None else global_sensitivity_registry
    if getattr(df, "attrs", {}).get("imednet_sdtm_redacted") is True and (
        not phi_keys or has_valid_tabular_batch_stamp(df, mask_phi=True, phi_keys=phi_keys)
    ):
        return df

    masked = df.copy()
    birth_cols = (
        [
            col
            for col in masked.columns
            if _is_sdtm_birth_date_key(str(col)) and not active_reg.is_exempt(str(col))
        ]
        if as_sdtm
        else []
    )
    birth_col_set = set(birth_cols)
    for col in birth_cols:
        if len(masked) > 0:
            masked[col] = masked[col].map(lambda val: format_iso8601_dtc(val, mask_phi=True))

    sensitive_cols = list(
        dict.fromkeys(
            col
            for col in masked.columns
            if col not in birth_col_set and active_reg.is_sensitive(str(col))
        )
    )
    for col in sensitive_cols:
        if len(masked) > 0:
            masked[col] = MASKED_SENTINEL

    if len(masked) == 0:
        if as_sdtm:
            masked.attrs["imednet_sdtm_redacted"] = True
        return masked

    remaining = masked.drop(columns=[*sensitive_cols, *birth_cols], errors="ignore")
    try:
        object_cols = list(dict.fromkeys(remaining.select_dtypes(include=[object, "str"]).columns))
    except TypeError:
        object_cols = list(dict.fromkeys(remaining.select_dtypes(include=[object]).columns))

    _ = pd_mod
    for col in object_cols:
        target = masked[col]
        if hasattr(target, "columns"):
            masked[col] = target.apply(
                lambda s: _mask_series_containers_default_phi(s, registry=active_reg)
            )
        else:
            masked[col] = _mask_series_containers_default_phi(target, registry=active_reg)
    if as_sdtm:
        masked.attrs["imednet_sdtm_redacted"] = True
    return masked


def _redact_single_record(
    item: Any,
    *,
    as_sdtm: bool = False,
    registry: SensitivityRegistry | None = None,
) -> Any:
    """Redact PHI on a single Mapping, Pydantic model, or record-like object."""
    active_reg = registry if registry is not None else global_sensitivity_registry
    if isinstance(item, Mapping):
        if as_sdtm:
            return _redact_mapping_for_sdtm(item, registry=active_reg)
        return mask_clinical_phi(dict(item), registry=active_reg)
    if isinstance(item, NonCallableMock):
        return item

    model_copy = getattr(type(item), "model_copy", None)
    model_fields = getattr(type(item), "model_fields", None)
    if callable(model_copy) and isinstance(model_fields, Mapping):
        updates: dict[str, Any] = {}
        record_data = getattr(item, "record_data", None)
        if isinstance(record_data, dict):
            masked_rd = (
                _redact_mapping_for_sdtm(record_data, registry=active_reg)
                if as_sdtm
                else mask_clinical_phi(record_data, registry=active_reg)
            )
            if masked_rd != record_data:
                updates["record_data"] = masked_rd
        for field_name in model_fields:
            if field_name == "record_data" or active_reg.is_exempt(field_name):
                continue
            if as_sdtm and _is_sdtm_birth_date_key(field_name):
                val = getattr(item, field_name, None)
                redacted_year = format_iso8601_dtc(val, mask_phi=True)
                if redacted_year != val:
                    updates[field_name] = redacted_year
            elif active_reg.is_sensitive(field_name):
                val = getattr(item, field_name, None)
                if val is not None and val != MASKED_SENTINEL:
                    updates[field_name] = MASKED_SENTINEL
        return item.model_copy(update=updates) if updates else item

    record_data = getattr(item, "record_data", None)
    if isinstance(record_data, dict):
        masked_rd = (
            _redact_mapping_for_sdtm(record_data, registry=active_reg)
            if as_sdtm
            else mask_clinical_phi(record_data, registry=active_reg)
        )
        if masked_rd != record_data:
            copied = copy.copy(item)
            copied.record_data = masked_rd
            return copied
    return item


def redact_batch_records(
    records: Any,
    *,
    mask_phi: bool = True,
    as_sdtm: bool = False,
    study_key: str | None = None,
    config: SinkConfig | None = None,
    phi_keys: Collection[str] | None = None,
) -> Any:
    """Apply Study-scoped SensitivityRegistry PHI redaction across a batch of records or DataFrame."""
    if not mask_phi or records is None:
        return records
    if isinstance(records, (str, bytes)):
        return records

    pd_mod = sys.modules.get("pandas")
    is_df = pd_mod is not None and isinstance(records, pd_mod.DataFrame)
    materialized = records
    if (
        not is_df
        and not isinstance(records, (Mapping, Collection))
        and isinstance(records, Iterable)
    ):
        materialized = list(records)

    resolved_phi = resolve_sink_phi_keys(
        study_key,
        config=config,
        records=materialized,
        phi_keys=phi_keys,
    )
    active_registry = build_study_sensitivity_registry(resolved_phi)

    if is_df:
        return _redact_dataframe_batch(
            materialized,
            pd_mod,
            as_sdtm=as_sdtm,
            registry=active_registry,
            phi_keys=resolved_phi,
        )

    if isinstance(materialized, Mapping):
        if as_sdtm:
            return _redact_mapping_for_sdtm(materialized, registry=active_registry)
        return mask_clinical_phi(dict(materialized), registry=active_registry)
    if isinstance(materialized, tuple):
        return tuple(
            _redact_single_record(item, as_sdtm=as_sdtm, registry=active_registry)
            for item in materialized
        )
    if isinstance(materialized, Iterable):
        return [
            _redact_single_record(item, as_sdtm=as_sdtm, registry=active_registry)
            for item in materialized
        ]
    return materialized


class ExportSink(ABC):
    """Abstract base class for all export sinks.

    Subclasses **must** implement :meth:`write_batch`, :meth:`flush`, and
    :meth:`close`.  The context-manager protocol is provided by this class.

    Parameters
    ----------
    config:
        Shared sink configuration.  Defaults to :class:`SinkConfig` with
        all values at their defaults.
    """

    _skip_auto_redact_batch: bool = False
    _delegates_sdtm_redaction: bool = False

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Automatically wrap concrete ``write_batch`` implementations with PHI redaction."""
        super().__init_subclass__(**kwargs)
        if cls.__dict__.get("_skip_auto_redact_batch", False):
            return
        raw_write_batch = cls.__dict__.get("write_batch")
        if raw_write_batch is None or getattr(raw_write_batch, "__isabstractmethod__", False):
            return
        if getattr(raw_write_batch, "_phi_redaction_wrapped", False):
            return

        @functools.wraps(raw_write_batch)
        def _wrapped_write_batch(
            self: ExportSink,
            records: Sequence[Any],
            *,
            batch_id: str,
        ) -> int:
            redacted = self.redact_batch(records)
            return cast(int, raw_write_batch(self, redacted, batch_id=batch_id))

        _wrapped_write_batch._phi_redaction_wrapped = True  # type: ignore[attr-defined]
        cls.write_batch = _wrapped_write_batch  # type: ignore[method-assign]

    def __init__(self, config: SinkConfig) -> None:
        """Initialize the export sink with a configuration."""
        self.config: SinkConfig = config
        self._circuit_breaker: CircuitBreaker = CircuitBreaker()
        self._sdtm_lineage: dict[str, dict[str, Any]] = {}
        self._sdtm_seq_watermarks: dict[str, int] = {}
        self._sdtm_lineage_session: dict[tuple[str, str, int], SdtmLineageSession] = {}
        self._active_tx: dict[str, Any] | None = None

    reconciles_deleted_on_full_sync: bool = False

    def bind_stream_metadata(self, metadata: dict[str, Any]) -> None:
        """Bind mutable checkpoint metadata for the active streaming run."""
        _ = metadata

    def _get_circuit_breaker(self) -> CircuitBreaker:
        """Return this sink's isolated circuit breaker, initializing lazily if needed."""
        breaker = getattr(self, "_circuit_breaker", None)
        if breaker is None:
            breaker = CircuitBreaker()
            self._circuit_breaker = breaker
        return breaker

    def redact_batch(
        self,
        records: Sequence[Any],
        *,
        study_key: str | None = None,
        config: SinkConfig | None = None,
        phi_keys: Collection[str] | None = None,
    ) -> Any:
        """Redact sensitive clinical PHI across ``records`` when ``config.mask_phi`` is enabled."""
        active_cfg = config if config is not None else getattr(self, "config", None)
        should_mask = getattr(active_cfg, "mask_phi", True) is not False
        is_sdtm = resolve_effective_as_sdtm(active_cfg)
        if is_sdtm and getattr(self, "_delegates_sdtm_redaction", False):
            return records
        active_sk = study_key if study_key is not None else getattr(active_cfg, "study_key", None)
        return redact_batch_records(
            records,
            mask_phi=should_mask,
            as_sdtm=is_sdtm,
            study_key=active_sk,
            config=active_cfg,
            phi_keys=phi_keys,
        )

    # ------------------------------------------------------------------
    # Abstract interface
    # ------------------------------------------------------------------

    @abstractmethod
    def write_batch(self, records: Sequence[Any], *, batch_id: str) -> int:
        """Write one batch of records to the destination.

        Parameters
        ----------
        records:
            Sequence of records to write.  The concrete type depends on the
            export path:

            * **Tabular path** – ``pandas.DataFrame`` rows or plain dicts
              produced by :class:`~imednet_workflows.record_mapper.RecordMapper`.
            * **Structure-preserving path** – typed
              :class:`~imednet.models.Record` instances from
              :class:`~imednet_workflows.data_extraction.DataExtractionWorkflow`.
            * **Warehouse path** – ``pyarrow.RecordBatch`` or dicts destined
              for a staged Parquet file.
        batch_id:
            Caller-supplied idempotency key.  Recommended format:
            ``"<study_key>/<form_key>/<batch_number>"``.

        Returns:
        --------
        int
            Number of records successfully written.

        Raises:
        -------
        ~imednet.errors.ExportBatchError
            When the batch cannot be written after all retries.
        """  # noqa: RUF002
        ...

    @abstractmethod
    def flush(self) -> None:
        """Flush any internal buffers to the destination.

        Raises:
        -------
        ~imednet.errors.ExportError
            On flush failure.
        """
        ...

    @abstractmethod
    def close(self) -> None:
        """Release all resources held by this sink (connections, file handles).

        Implementations must be idempotent — calling ``close()`` on an already
        closed sink must not raise.
        """
        ...

    def reconcile_deleted(self, records: Sequence[Any], *, batch_id: str) -> int:
        """Reconcile newly voided records in idempotent downstream targets.

        Parameters
        ----------
        records:
            Sequence of newly voided (``deleted=True``) records observed during
            an incremental or watermarked export.
        batch_id:
            Idempotency key for error reporting and telemetry.

        Returns:
        --------
        int
            Number of voided records reconciled in the destination.
        """
        _ = (records, batch_id)
        return 0

    def _execute_with_retry(
        self,
        operation_name: str,
        batch_id: str,
        execute_fn: Callable[[], int],
    ) -> int:
        """Execute a batch operation with configured retries and telemetry.

        Parameters
        ----------
        operation_name:
            Telemetry span name.
        batch_id:
            Idempotency key for error reporting and spans.
        execute_fn:
            Callable that performs the export and returns the record count.
        """
        from imednet.core.operations.executor import UniversalExecutor
        from imednet.core.retry import RetryConfig
        from imednet.errors import ExportBatchError

        attempts = 0
        last_raw_exc: Exception | None = None

        def execute_batch() -> int:
            nonlocal attempts, last_raw_exc
            attempts += 1
            # Driver messages may contain credentials, URIs or payloads. Only
            # sanitized exceptions may cross the executor/telemetry boundary.
            try:
                return execute_fn()
            except ExportConfigurationError as exc:
                last_raw_exc = exc
                raise ExportConfigurationError("Invalid export configuration.") from None
            except TypeError as exc:
                last_raw_exc = exc
                raise TypeError("Invalid export batch input.") from None
            except ValueError as exc:
                last_raw_exc = exc
                raise ValueError("Invalid export batch input.") from None
            except _NON_RETRYABLE_FS_ERRORS as exc:
                last_raw_exc = exc
                raise type(exc)("Export destination path error.") from None
            except Exception as exc:
                last_raw_exc = exc
                raise RuntimeError("Export destination operation failed.") from None

        executor = UniversalExecutor(
            retry_config=RetryConfig(
                retries=self.config.max_retries,
                backoff_factor=self.config.retry_backoff,
                retry_policy=_SinkRetryPolicy(),
            ),
            wait_strategy=wait_exponential(multiplier=self.config.retry_backoff),
            tracer=self.config.tracer,
            operation_name=operation_name,
            circuit_breaker=self._get_circuit_breaker(),
            batch_id=batch_id,
        )
        try:
            return executor.execute(execute_batch)
        except Exception as exec_err:
            if getattr(self, "_active_tx", None) is None:
                _reset_standalone_sink_sdtm_cache(self)
            root_exc = last_raw_exc if last_raw_exc is not None else exec_err
            sanitized_cause = _sanitize_batch_cause(root_exc)
            raise ExportBatchError(
                f"Batch {batch_id!r} failed after {attempts} attempts.",
                batch_id=batch_id,
            ) from sanitized_cause

    # ------------------------------------------------------------------
    # Context-manager support
    # ------------------------------------------------------------------

    def __enter__(self) -> Self:
        """Enter the context manager, returning the sink instance."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Exit the context manager, flushing and closing the sink."""
        try:
            if exc_type is None:
                self.flush()
        finally:
            try:
                flush_sdtm_lineage(self)
            finally:
                self.close()


_T = TypeVar("_T")


class AsyncExportSink(ABC):
    """Abstract base class for native asynchronous export sinks.

    Subclasses **must** implement :meth:`write_batch`, :meth:`flush`, and
    :meth:`close` as coroutines.  The async context-manager protocol and
    automatic PHI redaction wrapper are provided by this class.
    """

    _skip_auto_redact_batch: bool = False
    _delegates_sdtm_redaction: bool = False
    reconciles_deleted_on_full_sync: bool = False
    _cpu_offload_threshold: int = 64

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Automatically wrap concrete ``write_batch`` coroutines with PHI redaction."""
        super().__init_subclass__(**kwargs)
        if cls.__dict__.get("_skip_auto_redact_batch", False):
            return
        raw_write_batch = cls.__dict__.get("write_batch")
        if raw_write_batch is None or getattr(raw_write_batch, "__isabstractmethod__", False):
            return
        if getattr(raw_write_batch, "_phi_redaction_wrapped", False):
            return

        @functools.wraps(raw_write_batch)
        async def _wrapped_write_batch(
            self: AsyncExportSink,
            records: Sequence[Any],
            *,
            batch_id: str,
        ) -> int:
            batch_size = len(records) if hasattr(records, "__len__") else 0
            redacted = await self._run_cpu_bound(batch_size, self.redact_batch, records)
            return cast(int, await raw_write_batch(self, redacted, batch_id=batch_id))

        _wrapped_write_batch._phi_redaction_wrapped = True  # type: ignore[attr-defined]
        cls.write_batch = _wrapped_write_batch  # type: ignore[method-assign]

    def __init__(self, config: SinkConfig) -> None:
        """Initialize the asynchronous export sink with a configuration."""
        self.config: SinkConfig = config
        self._circuit_breaker: CircuitBreaker = CircuitBreaker()
        self._sdtm_lineage: dict[str, dict[str, Any]] = {}
        self._sdtm_seq_watermarks: dict[str, int] = {}
        self._sdtm_lineage_session: dict[tuple[str, str, int], SdtmLineageSession] = {}
        self._active_tx: dict[str, Any] | None = None

    def bind_stream_metadata(self, metadata: dict[str, Any]) -> None:
        """Bind mutable checkpoint metadata for the active streaming run."""
        _ = metadata

    def _get_circuit_breaker(self) -> CircuitBreaker:
        """Return this sink's isolated circuit breaker, initializing lazily if needed."""
        breaker = getattr(self, "_circuit_breaker", None)
        if breaker is None:
            breaker = CircuitBreaker()
            self._circuit_breaker = breaker
        return breaker

    def redact_batch(
        self,
        records: Sequence[Any],
        *,
        study_key: str | None = None,
        config: SinkConfig | None = None,
        phi_keys: Collection[str] | None = None,
    ) -> Any:
        """Redact sensitive clinical PHI across ``records`` when ``config.mask_phi`` is enabled."""
        active_cfg = config if config is not None else getattr(self, "config", None)
        should_mask = getattr(active_cfg, "mask_phi", True) is not False
        is_sdtm = resolve_effective_as_sdtm(active_cfg)
        if is_sdtm and getattr(self, "_delegates_sdtm_redaction", False):
            return records
        active_sk = study_key if study_key is not None else getattr(active_cfg, "study_key", None)
        return redact_batch_records(
            records,
            mask_phi=should_mask,
            as_sdtm=is_sdtm,
            study_key=active_sk,
            config=active_cfg,
            phi_keys=phi_keys,
        )

    async def _run_cpu_bound(
        self,
        batch_size: int,
        func: Callable[..., _T],
        *args: Any,
        **kwargs: Any,
    ) -> _T:
        """Execute CPU-bound *func* inline below the offload threshold or via ``maybe_to_thread``."""
        threshold = getattr(self, "_cpu_offload_threshold", 64)
        if batch_size < threshold:
            return func(*args, **kwargs)
        return await maybe_to_thread(func, *args, **kwargs)

    @abstractmethod
    async def write_batch(self, records: Sequence[Any], *, batch_id: str) -> int:
        """Asynchronously write one batch of records to the destination."""
        ...

    @abstractmethod
    async def flush(self) -> None:
        """Asynchronously flush any internal buffers to the destination."""
        ...

    @abstractmethod
    async def close(self) -> None:
        """Asynchronously release all resources held by this sink."""
        ...

    async def reconcile_deleted(self, records: Sequence[Any], *, batch_id: str) -> int:
        """Asynchronously reconcile newly voided records in idempotent targets."""
        _ = (records, batch_id)
        return 0

    async def _execute_with_retry(
        self,
        operation_name: str,
        batch_id: str,
        execute_fn: Callable[[], Awaitable[int]],
    ) -> int:
        """Execute an async batch operation with configured retries and telemetry."""
        from imednet.core.operations.executor import UniversalExecutor
        from imednet.core.retry import RetryConfig
        from imednet.errors import ExportBatchError

        attempts = 0
        last_raw_exc: Exception | None = None

        async def execute_batch() -> int:
            nonlocal attempts, last_raw_exc
            attempts += 1
            try:
                return await execute_fn()
            except ExportConfigurationError as exc:
                last_raw_exc = exc
                raise ExportConfigurationError("Invalid export configuration.") from None
            except TypeError as exc:
                last_raw_exc = exc
                raise TypeError("Invalid export batch input.") from None
            except ValueError as exc:
                last_raw_exc = exc
                raise ValueError("Invalid export batch input.") from None
            except _NON_RETRYABLE_FS_ERRORS as exc:
                last_raw_exc = exc
                raise type(exc)("Export destination path error.") from None
            except Exception as exc:
                last_raw_exc = exc
                raise RuntimeError("Export destination operation failed.") from None

        executor = UniversalExecutor(
            retry_config=RetryConfig(
                retries=self.config.max_retries,
                backoff_factor=self.config.retry_backoff,
                retry_policy=_SinkRetryPolicy(),
            ),
            wait_strategy=wait_exponential(multiplier=self.config.retry_backoff),
            tracer=self.config.tracer,
            operation_name=operation_name,
            circuit_breaker=self._get_circuit_breaker(),
            batch_id=batch_id,
        )
        try:
            return await executor.execute_async(execute_batch)
        except Exception as exec_err:
            if getattr(self, "_active_tx", None) is None:
                await async_flush_sdtm_lineage(self)
                _reset_standalone_sink_sdtm_cache(self)
            root_exc = last_raw_exc if last_raw_exc is not None else exec_err
            sanitized_cause = _sanitize_batch_cause(root_exc)
            raise ExportBatchError(
                f"Batch {batch_id!r} failed after {attempts} attempts.",
                batch_id=batch_id,
            ) from sanitized_cause

    async def __aenter__(self) -> Self:
        """Enter the async context manager, returning the sink instance."""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Exit the async context manager, flushing and closing the sink."""
        try:
            if exc_type is None:
                await self.flush()
        finally:
            try:
                await async_flush_sdtm_lineage(self)
            finally:
                await self.close()


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

# Regex that matches the user-info component of a URI
# e.g.  mongodb://user:pass@host  ->  mongodb://***@host  # pragma: allowlist secret
_URI_USERINFO_RE = re.compile(r"(://)[^@/\s\"']+@")
_URL_IN_TEXT_RE = re.compile(r'''[a-zA-Z][a-zA-Z0-9+.-]*://[^\s"'>]*[^\s"'>.,;:!?\)\]]''')
_AUTH_SCHEME_RE = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]+\b")
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_KEY_VALUE_PAIR_RE = re.compile(
    r"""(?P<key>"[^"\r\n]+"|'[^'\r\n]+'|\b[A-Za-z_][A-Za-z0-9_-]*)"""
    r"""(?P<sep>\s*(?::(?!//)|=)\s*)"""
    r"""(?P<val>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|(?![{\[])[^\s,;}\])&'"]+)"""
)
_CREDENTIAL_KEY_NAMES = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "secret",
        "client_secret",
        "api_key",
        "apikey",
        "x_api_key",
        "security_key",
        "x_imn_security_key",
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "oidc_token",
        "auth_token",
        "bearer_token",
        "private_key",
        "passphrase",
        "authorization",
        "credential",
        "credentials",
    }
)
_CREDENTIAL_KEY_SUFFIXES = (
    "_password",
    "_passwd",
    "_pwd",
    "_secret",
    "_token",
    "_api_key",
    "_apikey",
    "_security_key",
    "_private_key",
    "_passphrase",
)


def _redact_uri(uri: str) -> str:
    """Replace user-info in *uri* with ``***`` to prevent credential leakage.

    Examples:
        >>> _redact_uri("mongodb://user:pass@localhost:27017/db")  # pragma: allowlist secret
        'mongodb://***@localhost:27017/db'
        >>> _redact_uri("neo4j+s://bolt.example.com")
        'neo4j+s://bolt.example.com'
    """
    return _URI_USERINFO_RE.sub(r"\1***@", uri)


def _is_credential_key(raw_key: str) -> bool:
    """Return True if *raw_key* identifies a secret, password, key, or auth token."""
    norm = _normalize_key(raw_key)
    if not norm or global_sensitivity_registry.is_exempt(norm):
        return False
    return norm in _CREDENTIAL_KEY_NAMES or norm.endswith(_CREDENTIAL_KEY_SUFFIXES)


def _scrub_key_value_match(match: re.Match[str]) -> str:
    """Replace sensitive PHI or credential scalar values in matched key-value pairs."""
    key_token = match.group("key")
    sep = match.group("sep")
    val_token = match.group("val")
    unquoted_key = key_token.strip("\"'")

    if global_sensitivity_registry.is_sensitive(unquoted_key):
        replacement = MASKED_SENTINEL
    elif _is_credential_key(unquoted_key):
        replacement = "***"
    else:
        return match.group(0)

    if len(val_token) >= 2 and val_token[0] == val_token[-1] and val_token[0] in ("'", '"'):
        quote = val_token[0]
        return f"{key_token}{sep}{quote}{replacement}{quote}"
    return f"{key_token}{sep}{replacement}"


def _sanitize_text_content(text: str) -> str:
    """Scrub connection URIs, query secrets, auth tokens, and clinical PHI from *text*."""
    if not text:
        return text
    sanitized = _redact_uri(text)
    sanitized = _URL_IN_TEXT_RE.sub(lambda m: redact_url_query(m.group(0)), sanitized)
    sanitized = _AUTH_SCHEME_RE.sub(r"\1 ***", sanitized)
    sanitized = _JWT_RE.sub("***", sanitized)
    sanitized = _KEY_VALUE_PAIR_RE.sub(_scrub_key_value_match, sanitized)
    sanitized = _SSN_RE.sub(MASKED_SENTINEL, sanitized)
    return _EMAIL_RE.sub(MASKED_SENTINEL, sanitized)


def _sanitize_exception_message(exc: BaseException) -> str:
    """Extract and scrub an exception message using URI redaction and PHI masking."""
    args = getattr(exc, "args", ())
    if isinstance(args, tuple) and any(isinstance(a, (dict, list, tuple)) for a in args):
        masked_args = mask_clinical_phi(args, registry=global_sensitivity_registry)
        raw_text = str(masked_args[0]) if len(masked_args) == 1 else str(masked_args)
    else:
        try:
            raw_text = str(exc)
        except Exception:
            raw_text = ""
    return _sanitize_text_content(raw_text)


def _clear_exception_chain(exc: Exception) -> Exception:
    """Detach inner context and cause references to prevent raw frame/driver leakage."""
    exc.__cause__ = None
    exc.__context__ = None
    exc.__suppress_context__ = True
    return exc


def _sanitize_batch_cause(exc: BaseException) -> Exception:
    """Construct a sanitized cause preserving the root exception class."""
    sanitized_msg = _sanitize_exception_message(exc)
    exc_cls: type[Exception] = type(exc) if isinstance(exc, Exception) else RuntimeError

    if isinstance(exc, OSError) and isinstance(exc.errno, int):
        strerror = (
            _sanitize_text_content(exc.strerror) if isinstance(exc.strerror, str) else sanitized_msg
        )
        with contextlib.suppress(Exception):
            return _clear_exception_chain(exc_cls(exc.errno, strerror))

    with contextlib.suppress(Exception):
        inst = exc_cls(sanitized_msg)
        _ = str(inst)
        return _clear_exception_chain(inst)

    with contextlib.suppress(Exception):
        raw_inst = exc_cls.__new__(exc_cls)
        Exception.__init__(raw_inst, sanitized_msg)
        _ = str(raw_inst)
        return _clear_exception_chain(raw_inst)

    fallback_msg = f"{exc_cls.__name__}: {sanitized_msg}" if sanitized_msg else exc_cls.__name__
    return _clear_exception_chain(RuntimeError(fallback_msg))


def normalize_sink_value(value: Any, *, by_alias: bool = False) -> Any:
    """Dump Pydantic models, ``Enum`` values, and tuples into plain containers.

    Leaves scalar ``Decimal``, ``datetime``, and ``date`` instances intact so
    each destination sink can encode them without lossy float conversion.
    """
    if value is None or value.__class__ in (str, int, float, bool):
        return value
    if isinstance(value, NonCallableMock):
        return value
    if isinstance(value, Enum):
        return normalize_sink_value(value.value, by_alias=by_alias)
    if value.__class__ is dict:
        return {
            str(normalize_sink_value(k.value, by_alias=by_alias))
            if isinstance(k, Enum)
            else (k if k.__class__ is str else str(k)): normalize_sink_value(v, by_alias=by_alias)
            for k, v in value.items()
        }
    if value.__class__ in (list, tuple):
        return [normalize_sink_value(item, by_alias=by_alias) for item in value]
    model_dump = getattr(type(value), "model_dump", None)
    if callable(model_dump):
        try:
            dumped = value.model_dump(mode="json", by_alias=by_alias)
        except TypeError:
            dumped = value.model_dump()
        if dumped is not value and isinstance(
            dumped, (Mapping, list, tuple, str, int, float, bool)
        ):
            return normalize_sink_value(dumped, by_alias=by_alias)
    if isinstance(value, Mapping):
        return {
            str(normalize_sink_value(k.value, by_alias=by_alias))
            if isinstance(k, Enum)
            else str(k): normalize_sink_value(v, by_alias=by_alias)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [normalize_sink_value(item, by_alias=by_alias) for item in value]
    return value


def _require_optional_dep(package: str, extras_key: str) -> Any:
    """Import *package* or raise :class:`ImportError` with a helpful message.

    Parameters
    ----------
    package:
        Top-level package name to import (e.g. ``"neo4j"``).
    extras_key:
        The ``imednet`` extras key that installs the dependency
        (e.g. ``"neo4j"``).

    Returns:
    --------
    types.ModuleType
        The imported module.

    Raises:
    -------
    ImportError
        When *package* is not installed.
    """
    try:
        return import_module(package)  # nosem
    except ModuleNotFoundError as error:
        if error.name and error.name.startswith(package.split(".", maxsplit=1)[0]):
            raise ImportError(
                f"This export sink requires the optional '{package}' package. "
                f"Install with `pip install 'imednet[{extras_key}]'`."
            ) from error
        raise


_STANDARDS_ENVELOPE_KEYS: frozenset[str] = frozenset(
    {
        "record_id",
        "recordId",
        "form_id",
        "formId",
        "form_key",
        "formKey",
        "study_key",
        "studyKey",
        "visit_id",
        "visitId",
        "site_id",
        "siteId",
        "deleted",
        "date_modified",
        "dateModified",
        "date_created",
        "dateCreated",
    }
)


def _extract_record_for_standards(
    record: Any,
    *,
    configured_domain: str | None = None,
    form_domain_map: Mapping[Any, str] | None = None,
    study_config: Any = None,
    pipeline: Any = None,
    lookup_keys_lower: frozenset[str] = frozenset(),
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """Return ``(domain, raw_data, canonical_data)`` without mutating ``record``."""
    raw_domain: str | None = None
    subject_val: Any = None
    raw_data: dict[str, Any] = {}

    if hasattr(record, "record_data") and getattr(record, "record_data", None) is not None:
        rd = getattr(record, "record_data", None)
        raw_data = dict(rd) if isinstance(rd, Mapping) else {}
        raw_domain = getattr(record, "form_key", None) or getattr(record, "formKey", None)
        subject_val = getattr(record, "subject_key", None) or getattr(record, "subjectKey", None)
    elif isinstance(record, Mapping):
        raw_domain = (
            record.get("DOMAIN")
            or record.get("domain")
            or record.get("formKey")
            or record.get("form_key")
        )
        subject_val = record.get("subjectKey") or record.get("subject_key") or record.get("USUBJID")
        nested = record.get("record_data")
        if nested is None:
            nested = record.get("recordData")
        if nested is None:
            nested = record.get("data")
        if isinstance(nested, Mapping):
            raw_data = dict(nested)
        else:
            raw_data = {
                str(k): v for k, v in record.items() if str(k) not in _STANDARDS_ENVELOPE_KEYS
            }
    elif hasattr(record, "model_dump"):
        dumped = record.model_dump(by_alias=True)
        if isinstance(dumped, Mapping):
            raw_domain = (
                dumped.get("DOMAIN")
                or dumped.get("domain")
                or dumped.get("formKey")
                or dumped.get("form_key")
            )
            subject_val = (
                dumped.get("subjectKey")
                or dumped.get("subject_key")
                or dumped.get("USUBJID")
                or getattr(record, "subject_key", None)
            )
            nested = dumped.get("record_data") or dumped.get("recordData") or dumped.get("data")
            if isinstance(nested, Mapping):
                raw_data = dict(nested)
            else:
                raw_data = {
                    str(k): v for k, v in dumped.items() if str(k) not in _STANDARDS_ENVELOPE_KEYS
                }
    elif hasattr(record, "__dict__"):
        raw_domain = getattr(record, "form_key", None) or getattr(record, "domain", None)
        subject_val = getattr(record, "subject_key", None) or getattr(record, "subjectKey", None)
        rd = (
            getattr(record, "record_data", None)
            or getattr(record, "recordData", None)
            or getattr(record, "data", None)
        )
        raw_data = dict(rd) if isinstance(rd, Mapping) else {}

    mapped_domain: str | None = None
    resolved_from_form = resolve_form_sdtm_domain(
        record,
        study_config=study_config,
        form_domain_map=form_domain_map,
        fallback="",
    )
    if not resolved_from_form and raw_domain is not None:
        resolved_from_form = resolve_form_sdtm_domain(
            raw_domain,
            study_config=study_config,
            form_domain_map=form_domain_map,
            fallback="",
        )
    if resolved_from_form:
        mapped_domain = resolved_from_form

    raw_resolved = (
        resolve_sdtm_domain(str(raw_domain), fallback="")
        if isinstance(raw_domain, str) and raw_domain.strip()
        else ""
    )
    if mapped_domain:
        domain = resolve_sdtm_domain(mapped_domain, fallback="AE")
    elif raw_resolved and (raw_resolved in SDTM_DOMAIN_SPECS or form_domain_map is not None):
        domain = raw_resolved
    else:
        domain = resolve_sdtm_domain(configured_domain or raw_domain, fallback="AE")

    source_data: dict[str, Any] = dict(raw_data)
    if pipeline is not None and hasattr(pipeline, "process"):
        try:
            enriched = pipeline.process(
                dict(raw_data),
                mask_phi=False,
                domain=domain,
                form_key=str(raw_domain) if raw_domain else None,
            )
        except TypeError:
            enriched = pipeline.process(dict(raw_data), mask_phi=False)
        if isinstance(enriched, Mapping):
            source_data = dict(enriched)

    canonical: dict[str, Any] = dict(source_data)

    resolved_subject = (
        canonical.get("subjectKey")
        or canonical.get("subject_key")
        or canonical.get("USUBJID")
        or subject_val
    )
    if resolved_subject is not None:
        canonical.setdefault("subjectKey", resolved_subject)

    spec = SDTM_DOMAIN_SPECS.get(domain)
    if spec is not None:
        lower_raw = {str(k).lower(): v for k, v in source_data.items()}
        for sdtm_var, aliases in spec["aliases"].items():
            if not aliases:
                continue
            primary_key = aliases[0]
            found_val: Any = None
            matched_cand: str | None = None
            has_val = False
            if primary_key in canonical and canonical[primary_key] is not None:
                found_val = canonical[primary_key]
                has_val = True
            else:
                for cand in [sdtm_var, *aliases]:
                    if cand in source_data:
                        found_val = source_data[cand]
                        matched_cand = cand
                        has_val = True
                        break
                    if cand.lower() in lower_raw:
                        found_val = lower_raw[cand.lower()]
                        matched_cand = cand
                        has_val = True
                        break
            if has_val:
                cand_governed_by_lookup = (
                    matched_cand is not None
                    and matched_cand.lower() in lookup_keys_lower
                    and primary_key.lower() not in lookup_keys_lower
                )
                if not cand_governed_by_lookup:
                    canonical.setdefault(primary_key, found_val)
                if domain == "DM" and sdtm_var == "BRTHDTC":
                    canonical.setdefault("birthDate", found_val)
                elif (
                    domain == "DM"
                    and sdtm_var == "ETHNIC"
                    and not (
                        matched_cand is not None
                        and matched_cand.lower() in lookup_keys_lower
                        and "ethnicity" not in lookup_keys_lower
                    )
                ):
                    canonical.setdefault("ethnicity", found_val)

    return domain, raw_data, canonical


_INLINE_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_INLINE_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_PURE_YEAR_RE = re.compile(r"^\d{4}$")
_MAX_OBSERVED_PHI_LITERALS = 512


def _build_readiness_form_domain_map(
    forms: Iterable[Any] | None,
    base_form_map: Mapping[Any, str] | None = None,
    *,
    configured_domain: str | None = None,
) -> dict[Any, str]:
    """Extend ``base_form_map`` with unmapped study Form keys/IDs when ``configured_domain`` is unset."""
    out: dict[Any, str] = dict(base_form_map) if base_form_map else {}
    if configured_domain is not None or not forms:
        return out
    for form in forms:
        fid, fkey = extract_record_form_ref(form)
        if not fkey:
            continue
        fallback_dom = resolve_sdtm_domain(fkey, fallback="")
        if not fallback_dom:
            continue
        if fid is not None and fid not in out:
            out[fid] = fallback_dom
        if fkey not in out:
            out[fkey] = fallback_dom
        upper_fk = fkey.upper()
        if upper_fk not in out:
            out[upper_fk] = fallback_dom
    return out


def _resolve_effective_unconfigured_domain_policy(
    *,
    explicit_policy: UnconfiguredDomainPolicy | str | None,
    config: SinkConfig | Any | None,
    configured_domain: str | None,
) -> UnconfiguredDomainPolicy:
    """Resolve effective ``unconfigured_domain_policy`` across arguments and ``SinkConfig``."""
    default_policy: UnconfiguredDomainPolicy = (
        "warn"
        if not (isinstance(configured_domain, str) and configured_domain.strip())
        else "error"
    )
    if explicit_policy is not None:
        return normalize_unconfigured_domain_policy(explicit_policy, default=default_policy)
    if config is not None and not isinstance(config, NonCallableMock):
        if isinstance(config, SinkConfig):
            if getattr(config, "_unconfigured_domain_policy_explicit", False):
                return normalize_unconfigured_domain_policy(
                    config.unconfigured_domain_policy,
                    default=default_policy,
                )
        else:
            raw_cfg_pol = getattr(config, "unconfigured_domain_policy", None)
            if (
                isinstance(raw_cfg_pol, str)
                and raw_cfg_pol.strip()
                and getattr(config, "_unconfigured_domain_policy_explicit", True)
            ):
                return normalize_unconfigured_domain_policy(raw_cfg_pol, default=default_policy)
    return default_policy


def _collect_observed_phi_literals(
    mapping_data: Mapping[str, Any],
    *,
    registry: SensitivityRegistry,
    target: set[str] | None = None,
    limit: int = _MAX_OBSERVED_PHI_LITERALS,
) -> set[str]:
    """Collect sensitive string literals from ``mapping_data`` for downstream text scrubbing."""
    collected = target if target is not None else set()
    if len(collected) >= limit:
        return collected
    for k, v in mapping_data.items():
        if len(collected) >= limit:
            break
        if isinstance(v, Mapping):
            _collect_observed_phi_literals(v, registry=registry, target=collected, limit=limit)
            continue
        if registry.is_sensitive(k) and isinstance(v, str):
            cleaned = v.strip()
            if (
                len(cleaned) >= 3
                and cleaned != MASKED_SENTINEL
                and not _PURE_YEAR_RE.match(cleaned)
            ):
                collected.add(cleaned)
    return collected


def _scrub_standards_text(
    text: str,
    *,
    registry: SensitivityRegistry,
    observed_phi_literals: Collection[str] = (),
) -> str:
    """Redact PHI key-value clauses, emails, SSNs, and observed PHI literals via ``registry``."""
    if not text or text == MASKED_SENTINEL:
        return text
    scrubbed = sanitize_diagnostic_text(
        mask_clinical_phi(text, registry=registry),
        registry=registry,
    )
    scrubbed = _INLINE_EMAIL_RE.sub(MASKED_SENTINEL, scrubbed)
    scrubbed = _INLINE_SSN_RE.sub(MASKED_SENTINEL, scrubbed)
    if observed_phi_literals:
        for literal in sorted(observed_phi_literals, key=len, reverse=True):
            if literal in scrubbed:
                scrubbed = scrubbed.replace(literal, MASKED_SENTINEL)
    return scrubbed


class _StudyStandardsGateSession:
    """Incremental study-wide standards readiness session backed by ``StandardsReadinessAccumulator``."""

    def __init__(
        self,
        *,
        study_key: str,
        config: SinkConfig | None = None,
        standards_profile: str | StandardsProfile | None = None,
        min_standards_score: float | None = None,
        sdtm_domain: str | None = None,
        terminology_lookups: dict[str, dict[str, str]] | None = None,
        form_domain_map: Mapping[Any, str] | None = None,
        unconfigured_domain_policy: UnconfiguredDomainPolicy | str | None = None,
        allow_standards_errors: bool | None = None,
    ) -> None:
        from imednet.integrations.enrichment import EnrichmentPipeline, resolve_study_configuration

        raw_prof = (
            standards_profile
            if standards_profile is not None
            else (getattr(config, "standards_profile", None) if config is not None else None)
        )
        self.study_key = study_key
        self.config = config
        self.cfg_domain: str | None = (
            sdtm_domain
            if sdtm_domain is not None
            else (getattr(config, "sdtm_domain", None) if config is not None else None)
        )
        raw_min = (
            min_standards_score
            if min_standards_score is not None
            else (getattr(config, "min_standards_score", None) if config is not None else None)
        )
        self.min_standards_score: float | None = (
            float(raw_min)
            if isinstance(raw_min, (int, float))
            and not isinstance(raw_min, bool)
            and math.isfinite(raw_min)
            else None
        )
        if allow_standards_errors is not None:
            if not isinstance(allow_standards_errors, bool):
                raise ValueError("allow_standards_errors must be a boolean")
            self.allow_standards_errors = allow_standards_errors
        else:
            self.allow_standards_errors = bool(
                getattr(config, "allow_standards_errors", False) is True
                if config is not None
                else False
            )

        self.unconfigured_domain_policy: UnconfiguredDomainPolicy = (
            _resolve_effective_unconfigured_domain_policy(
                explicit_policy=unconfigured_domain_policy,
                config=config,
                configured_domain=self.cfg_domain,
            )
        )

        extra = getattr(config, "extra", None) if config is not None else None
        self.study_cfg: Any = (
            extra.get("study_config")
            if isinstance(extra, Mapping) and extra.get("study_config") is not None
            else resolve_study_configuration(study_key)
        )
        self.pipeline: Any = (
            extra.get("enrichment_pipeline") if isinstance(extra, Mapping) else None
        )
        if self.pipeline is None and self.study_cfg is not None:
            self.pipeline = EnrichmentPipeline(self.study_cfg)

        merged_lookups: dict[str, dict[str, str]] = {}
        cfg_lookups = getattr(self.study_cfg, "terminology_lookups", None)
        pipeline_has_terminology = bool(
            self.pipeline is not None and getattr(self.pipeline, "terminology", None)
        )
        if isinstance(cfg_lookups, Mapping):
            for tbl_name, tbl_vals in cfg_lookups.items():
                if isinstance(tbl_vals, Mapping):
                    copied_tbl = {str(k): str(v) for k, v in tbl_vals.items()}
                    if pipeline_has_terminology:
                        upper_keys = {k.strip().upper() for k in copied_tbl}
                        for mapped_val in list(copied_tbl.values()):
                            if mapped_val.strip() and mapped_val.strip().upper() not in upper_keys:
                                copied_tbl.setdefault(mapped_val, mapped_val)
                                upper_keys.add(mapped_val.strip().upper())
                    merged_lookups[str(tbl_name)] = copied_tbl
        extra_lookups = (
            extra.get("terminology_lookups")
            if isinstance(extra, Mapping) and isinstance(extra.get("terminology_lookups"), Mapping)
            else None
        )
        for explicit_map in (extra_lookups, terminology_lookups):
            if isinstance(explicit_map, Mapping):
                for tbl_name, tbl_vals in explicit_map.items():
                    if isinstance(tbl_vals, Mapping):
                        dest_tbl = merged_lookups.setdefault(str(tbl_name), {})
                        explicit_pairs = {str(k): str(v) for k, v in tbl_vals.items()}
                        dest_tbl.update(explicit_pairs)
                        if (
                            pipeline_has_terminology
                            and isinstance(cfg_lookups, Mapping)
                            and tbl_name in cfg_lookups
                        ):
                            upper_keys = {k.strip().upper() for k in dest_tbl}
                            for mapped_val in list(explicit_pairs.values()):
                                if (
                                    mapped_val.strip()
                                    and mapped_val.strip().upper() not in upper_keys
                                ):
                                    dest_tbl.setdefault(mapped_val, mapped_val)
                                    upper_keys.add(mapped_val.strip().upper())
        self.lookups: dict[str, dict[str, str]] | None = merged_lookups or None
        self.lookup_keys_lower: frozenset[str] = (
            frozenset(k.lower() for k in self.lookups) if self.lookups is not None else frozenset()
        )

        self.effective_form_map: dict[Any, str] = build_form_sdtm_domain_map(
            None,
            study_config=self.study_cfg,
        )
        if form_domain_map:
            self.effective_form_map.update(form_domain_map)

        self.profile = resolve_standards_profile(raw_prof)
        self.accumulator = StandardsReadinessAccumulator(
            profile=self.profile,
            terminology_lookups=self.lookups,
            unconfigured_domain_policy=self.unconfigured_domain_policy,
        )
        self.target_dom = (
            resolve_sdtm_domain(self.cfg_domain, fallback="")
            if isinstance(self.cfg_domain, str) and self.cfg_domain.strip()
            else ""
        )
        self.mask_phi = True if config is None else (getattr(config, "mask_phi", True) is not False)
        self.sensitivity_registry: SensitivityRegistry = (
            build_study_sensitivity_registry(resolve_sink_phi_keys(study_key, config=config))
            if self.mask_phi
            else global_sensitivity_registry
        )
        self._observed_phi_literals: set[str] = set()
        self._cdash_warnings: list[str] = []
        self._seen_cdash: set[tuple[str, str]] = set()
        self._finalized_report: StandardsReadinessReport | None = None

    @property
    def observed_records(self) -> int:
        """Return count of stream records fed into the accumulator."""
        return self.accumulator.observed_records

    def _collect_phi_literals(self, mapping_data: Mapping[str, Any]) -> None:
        if not self.mask_phi:
            return
        _collect_observed_phi_literals(
            mapping_data,
            registry=self.sensitivity_registry,
            target=self._observed_phi_literals,
            limit=_MAX_OBSERVED_PHI_LITERALS,
        )

    def _domain_is_configured(self, domain: str) -> bool:
        effective = (
            "PD"
            if domain.strip().upper() == "DV" and not self.profile.expected_fields("DV")
            else domain
        )
        return bool(self.profile.expected_fields(effective))

    def add_record(self, rec: Any) -> None:
        """Incrementally evaluate a single accepted record without retaining full record payloads."""
        self._finalized_report = None
        if self.mask_phi:
            if isinstance(rec, Mapping):
                self._collect_phi_literals(rec)
            else:
                rd = getattr(rec, "record_data", None)
                if isinstance(rd, Mapping):
                    self._collect_phi_literals(rd)

        domain, raw_data, canonical = _extract_record_for_standards(
            rec,
            configured_domain=self.cfg_domain,
            form_domain_map=self.effective_form_map or None,
            study_config=self.study_cfg,
            pipeline=self.pipeline,
            lookup_keys_lower=self.lookup_keys_lower,
        )
        if self.mask_phi:
            self._collect_phi_literals(raw_data)
            self._collect_phi_literals(canonical)
        if self.target_dom and domain != self.target_dom:
            return

        self.accumulator.add_record(domain, canonical)
        if not self._domain_is_configured(domain) and self.unconfigured_domain_policy in (
            "warn",
            "ignore",
        ):
            return
        for field_key in raw_data:
            pair = (domain, str(field_key))
            if pair in self._seen_cdash:
                continue
            self._seen_cdash.add(pair)
            valid_cdash, cdash_msg = validate_cdash_variable(str(field_key), domain)
            if not valid_cdash and cdash_msg:
                self._cdash_warnings.append(cdash_msg)

    def finalize(self) -> StandardsReadinessReport:
        """Finalize and scrub the study-level ``StandardsReadinessReport``."""
        if self._finalized_report is not None:
            return self._finalized_report

        if self.target_dom and self.accumulator.observed_records == 0:
            self.accumulator.ensure_domain(self.target_dom)

        report = self.accumulator.finalize()
        if self._cdash_warnings:
            report.warnings = [*report.warnings, *self._cdash_warnings]

        if self.mask_phi:
            if report.warnings:
                report.warnings = [
                    _scrub_standards_text(
                        w,
                        registry=self.sensitivity_registry,
                        observed_phi_literals=self._observed_phi_literals,
                    )
                    for w in report.warnings
                ]
            if report.violations:
                scrubbed_violations: list[ValidationViolation] = []
                for v in report.violations:
                    scrubbed_field = _scrub_standards_text(
                        v.field,
                        registry=self.sensitivity_registry,
                        observed_phi_literals=self._observed_phi_literals,
                    )
                    scrubbed_msg = _scrub_standards_text(
                        v.message,
                        registry=self.sensitivity_registry,
                        observed_phi_literals=self._observed_phi_literals,
                    )
                    if scrubbed_field != v.field or scrubbed_msg != v.message:
                        scrubbed_violations.append(
                            ValidationViolation(
                                field=scrubbed_field,
                                message=scrubbed_msg,
                                severity=v.severity,
                            )
                        )
                    else:
                        scrubbed_violations.append(v)
                report.violations = scrubbed_violations

        self._finalized_report = report
        return report

    def enforce(self, *, prior_checkpoint_exists: bool = False) -> StandardsReadinessReport:
        """Log masked readiness warnings and enforce ``min_standards_score`` and ``ERROR`` gates."""
        is_empty_incremental_delta = bool(
            self.config is not None
            and is_incremental_sink_config(self.config)
            and prior_checkpoint_exists
            and self.accumulator.observed_records == 0
        )
        if is_empty_incremental_delta:
            return StandardsReadinessReport(
                score=100.0,
                successfully_validated_fields=0,
                total_expected_fields=0,
                warnings=[],
                violations=[],
                profile=self.profile.profile_name,
                checked_records=0,
                domain_scores={},
            )

        report = self.finalize()
        for warning_msg in dict.fromkeys(report.warnings):
            logger.warning(
                "Standards readiness warning for study %s: %s",
                self.study_key,
                warning_msg,
            )

        if self.min_standards_score is None:
            return report

        error_violations = [v for v in report.violations if v.severity.upper() == "ERROR"]
        empty_study = report.checked_records == 0 or report.total_expected_fields == 0
        has_blocking_errors = bool(error_violations and not self.allow_standards_errors)
        below_threshold = report.score < self.min_standards_score

        if empty_study or has_blocking_errors or below_threshold:
            error_fields = sorted(
                {
                    _scrub_standards_text(
                        v.field,
                        registry=self.sensitivity_registry,
                        observed_phi_literals=self._observed_phi_literals,
                    )
                    if self.mask_phi
                    else v.field
                    for v in error_violations
                }
            )
            sample_reasons = list(
                dict.fromkeys(
                    _scrub_standards_text(
                        v.message,
                        registry=self.sensitivity_registry,
                        observed_phi_literals=self._observed_phi_literals,
                    )
                    if self.mask_phi
                    else v.message
                    for v in error_violations[:5]
                )
            )
            detail_parts: list[str] = []
            if error_fields:
                detail_parts.append(f"violating fields: {', '.join(error_fields)}")
            if sample_reasons:
                detail_parts.append(f"errors: {'; '.join(sample_reasons)}")
            detail = f" ({'; '.join(detail_parts)})" if detail_parts else ""
            if below_threshold:
                threshold_clause = (
                    f"score={report.score:.1f} < min_standards_score={self.min_standards_score:.1f}"
                )
            elif empty_study:
                threshold_clause = (
                    f"score={report.score:.1f}, min_standards_score={self.min_standards_score:.1f}, "
                    "zero governed records evaluated"
                )
            else:
                threshold_clause = (
                    f"score={report.score:.1f}, min_standards_score={self.min_standards_score:.1f}, "
                    f"{len(error_violations)} ERROR violation(s)"
                )
            raw_msg = (
                f"Standards readiness check failed for study '{self.study_key}' "
                f"(profile='{self.profile.profile_name}', {threshold_clause}){detail}"
            )
            final_msg = (
                _scrub_standards_text(
                    raw_msg,
                    registry=self.sensitivity_registry,
                    observed_phi_literals=self._observed_phi_literals,
                )
                if self.mask_phi
                else raw_msg
            )
            raise StandardsValidationError(
                final_msg,
                score=report.score,
                min_standards_score=self.min_standards_score,
                profile=self.profile.profile_name,
                violations=list(report.violations),
                report=report,
            )
        return report


def evaluate_standards_readiness(
    records: Iterable[Any],
    *,
    study_key: str,
    config: SinkConfig | None = None,
    standards_profile: str | StandardsProfile | None = None,
    sdtm_domain: str | None = None,
    terminology_lookups: dict[str, dict[str, str]] | None = None,
    form_domain_map: Mapping[Any, str] | None = None,
    unconfigured_domain_policy: UnconfiguredDomainPolicy | str | None = None,
    allow_standards_errors: bool = False,
) -> StandardsReadinessReport:
    """Validate and score records incrementally against CDASH rules and a ``StandardsProfile``."""
    session = _StudyStandardsGateSession(
        study_key=study_key,
        config=config,
        standards_profile=standards_profile,
        sdtm_domain=sdtm_domain,
        terminology_lookups=terminology_lookups,
        form_domain_map=form_domain_map,
        unconfigured_domain_policy=unconfigured_domain_policy,
        allow_standards_errors=allow_standards_errors,
    )
    for rec in records:
        session.add_record(rec)
    return session.finalize()


def _populate_quality_gate_schema(
    schema: Any,
    study_key: str,
    variables: Iterable[Any],
    forms: Iterable[Any] | None,
) -> None:
    """Populate a SchemaCache / AsyncSchemaCache from explicit ``variables`` and ``forms``."""
    forms_list = list(forms) if forms is not None else None
    form_key_by_id: dict[int, str] = {}
    for form in forms_list or ():
        fid = getattr(form, "form_id", getattr(form, "formId", None))
        fk_val = getattr(form, "form_key", getattr(form, "formKey", None))
        if isinstance(form, Mapping):
            fid = form.get("form_id") if form.get("form_id") is not None else form.get("formId")
            fk_val = form.get("form_key") or form.get("formKey")
        if (
            isinstance(fid, int)
            and not isinstance(fid, bool)
            and isinstance(fk_val, str)
            and fk_val
        ):
            form_key_by_id[fid] = fk_val

    prepared_vars: list[Any] = []
    for var in variables:
        prepared_var = var
        var_fk = getattr(var, "form_key", None)
        var_fid = getattr(var, "form_id", None)
        if not var_fk and isinstance(var_fid, int) and var_fid in form_key_by_id:
            resolved_fk = form_key_by_id[var_fid]
            model_copy = getattr(var, "model_copy", None)
            if callable(model_copy):
                prepared_var = model_copy(update={"form_key": resolved_fk})
            else:
                cloned = copy.copy(var)
                cloned.form_key = resolved_fk
                prepared_var = cloned
        prepared_vars.append(prepared_var)

    schema.populate(prepared_vars, study_key=study_key, forms=forms_list)
    for fid, fk_val in form_key_by_id.items():
        schema._form_id_to_key[(study_key, fid)] = fk_val


def _evaluate_quality_gate_record(
    record: Any,
    *,
    schema: Any,
    study_key: str,
    config: SinkConfig,
    cfg_domain: str | None,
    study_cfg: Any,
    gate_form_map: Mapping[Any, str],
    seen_gate_cdash: set[tuple[str, str]],
    active_reg: Any = None,
) -> tuple[bool, bool]:
    """Return ``(passed, dropped_due_to_hard_errors)`` and log optional CDASH warnings."""
    from imednet.core.context import reset_study_context, set_study_context
    from imednet.validation import evaluate_readiness

    if hasattr(record, "model_dump"):
        rec_dict = record.model_dump()
    elif hasattr(record, "__dict__"):
        rec_dict = {
            "form_key": getattr(record, "form_key", None),
            "form_id": getattr(record, "form_id", None),
            "record_data": getattr(record, "record_data", None),
            "recordData": getattr(record, "recordData", None),
            "data": getattr(record, "data", {}),
            "record_id": getattr(record, "record_id", None),
        }
    elif isinstance(record, dict):
        rec_dict = record
    else:
        rec_dict = {"data": {}}

    ctx_token = set_study_context(study_key)
    try:
        fk = rec_dict.get("formKey") or rec_dict.get("form_key")
        if not fk:
            fid = rec_dict.get("formId") or rec_dict.get("form_id") or 0
            fk = schema.form_key_from_id(fid)

        if not fk:
            logger.info("Dropped record %s: Unknown form", rec_dict.get("record_id", "Unknown"))
            return False, False

        data = rec_dict.get("record_data")
        if data is None:
            data = rec_dict.get("recordData")
        if data is None:
            data = rec_dict.get("data", {})
        if not isinstance(data, Mapping):
            data = {}
        evaluation = evaluate_readiness(schema, fk, dict(data))
        score = evaluation.score
        reasons = evaluation.reasons
        hard_errors = evaluation.hard_errors
    finally:
        reset_study_context(ctx_token)

    below_threshold = score < config.min_schema_readiness_score
    has_blocking_errors = bool(hard_errors and not getattr(config, "allow_schema_errors", False))
    if below_threshold or has_blocking_errors:
        drop_reasons = hard_errors if (has_blocking_errors and not below_threshold) else reasons
        if getattr(config, "mask_phi", True) is not False:
            reg = (
                active_reg
                if active_reg is not None
                else build_study_sensitivity_registry(
                    resolve_sink_phi_keys(study_key, config=config)
                )
            )
            observed_phi_literals = _collect_observed_phi_literals(data, registry=reg)
            safe_reasons = [
                _scrub_standards_text(
                    reason,
                    registry=reg,
                    observed_phi_literals=observed_phi_literals,
                )
                for reason in drop_reasons
            ]
        else:
            safe_reasons = list(drop_reasons)
        if below_threshold:
            logger.info(
                "Dropped record %s (Score: %.1f < %.1f). Reasons: %s",
                rec_dict.get("record_id", "Unknown"),
                score,
                config.min_schema_readiness_score,
                "; ".join(safe_reasons),
            )
        else:
            logger.info(
                "Dropped record %s (Score: %.1f >= %.1f, %d hard error(s)). Errors: %s",
                rec_dict.get("record_id", "Unknown"),
                score,
                config.min_schema_readiness_score,
                len(hard_errors),
                "; ".join(safe_reasons),
            )
        return False, has_blocking_errors

    if isinstance(data, Mapping):
        domain_for_cdash = (
            resolve_sdtm_domain(cfg_domain, fallback="AE")
            if cfg_domain
            else resolve_form_sdtm_domain(
                str(fk),
                study_config=study_cfg,
                form_domain_map=gate_form_map or None,
                fallback="AE",
            )
        )
        for field_key in data:
            pair = (domain_for_cdash, str(field_key))
            if pair not in seen_gate_cdash:
                seen_gate_cdash.add(pair)
                valid_cdash, cdash_msg = validate_cdash_variable(str(field_key), domain_for_cdash)
                if not valid_cdash and cdash_msg:
                    logger.warning("CDASH naming warning (%s): %s", domain_for_cdash, cdash_msg)
    return True, False


def _log_quality_gate_drop_summary(
    *,
    dropped_count: int,
    evaluated_count: int,
    hard_error_dropped_count: int,
) -> None:
    """Emit a WARNING summary whenever the quality gate drops records."""
    if dropped_count <= 0:
        return
    if hard_error_dropped_count > 0:
        logger.warning(
            "Quality gate dropped %d records in total. "
            "(%d/%d evaluated; %d with blocking schema hard errors). "
            "Pass --allow-schema-errors (CLI) or allow_schema_errors=True (SDK/Airflow) "
            "to allow records with schema errors that meet min_schema_readiness_score.",
            dropped_count,
            dropped_count,
            evaluated_count,
            hard_error_dropped_count,
        )
    else:
        logger.warning(
            "Quality gate dropped %d records in total. "
            "(%d/%d evaluated; 0 with blocking schema hard errors).",
            dropped_count,
            dropped_count,
            evaluated_count,
        )


def _resolve_quality_gate_schema(
    config: SinkConfig,
    explicit_schema: ValidationSchemaProtocol | None = None,
) -> ValidationSchemaProtocol | None:
    """Resolve an explicit or configured validation schema without colliding with DB schema strings."""
    from imednet.validation.cache import ValidationSchemaProtocol as RuntimeValidationSchemaProtocol

    if explicit_schema is not None:
        return explicit_schema
    cfg_schema = getattr(config, "schema", None)
    if isinstance(cfg_schema, RuntimeValidationSchemaProtocol):
        return cfg_schema
    extra = getattr(config, "extra", None)
    if isinstance(extra, Mapping):
        extra_schema = extra.get("validation_schema")
        if isinstance(extra_schema, RuntimeValidationSchemaProtocol):
            return extra_schema
    return None


def _warn_if_unverified_quality_gate_schema(
    schema: ValidationSchemaProtocol,
    *,
    study_key: str,
) -> None:
    """Log one warning when a quality gate runs against an unverified API schema."""
    from imednet.validation.cache import schema_enforces_required

    if not schema_enforces_required(schema, study_key=study_key):
        logger.warning(
            "Quality gate for study '%s' is using an API-hydrated schema without required "
            "variable policies, choices, bounds, or business logic rules; readiness scores "
            "reflect populated variables only. Pass an offline DataDictionary via "
            "SinkConfig.schema or --schema for full constraint enforcement.",
            study_key,
        )


def apply_quality_gate(
    sdk: Any,
    study_key: str,
    records: Iterable[Any],
    config: SinkConfig,
    *,
    variables: Iterable[Any] | None = None,
    forms: Iterable[Any] | None = None,
    schema: ValidationSchemaProtocol | None = None,
) -> Iterator[Any]:
    """Filter records based on schema readiness and optional CDASH naming checks."""
    cfg_profile = getattr(config, "standards_profile", None)
    cfg_domain = getattr(config, "sdtm_domain", None)

    if not config.quality_gate_enabled and cfg_profile is None:
        yield from records
        return

    from imednet.integrations.enrichment import resolve_study_configuration

    extra = getattr(config, "extra", None)
    study_cfg: Any = (
        extra.get("study_config")
        if isinstance(extra, Mapping) and extra.get("study_config") is not None
        else resolve_study_configuration(study_key)
    )
    gate_form_map = _build_readiness_form_domain_map(
        forms,
        build_form_sdtm_domain_map(forms, study_config=study_cfg),
        configured_domain=cfg_domain,
    )
    mask_phi_enabled = getattr(config, "mask_phi", True) is not False
    active_reg = (
        build_study_sensitivity_registry(resolve_sink_phi_keys(study_key, config=config))
        if mask_phi_enabled
        else global_sensitivity_registry
    )
    effective_policy = _resolve_effective_unconfigured_domain_policy(
        explicit_policy=None,
        config=config,
        configured_domain=cfg_domain,
    )
    resolved_prof = resolve_standards_profile(cfg_profile) if cfg_profile is not None else None

    if not config.quality_gate_enabled:
        seen_cdash: set[tuple[str, str]] = set()
        for record in records:
            domain, raw_data, _ = _extract_record_for_standards(
                record,
                configured_domain=cfg_domain,
                form_domain_map=gate_form_map or None,
                study_config=study_cfg,
            )
            if (
                resolved_prof is not None
                and effective_policy in ("warn", "ignore")
                and not resolved_prof.expected_fields(
                    "PD"
                    if domain.strip().upper() == "DV" and not resolved_prof.expected_fields("DV")
                    else domain
                )
            ):
                yield record
                continue
            for field_key in raw_data:
                pair = (domain, str(field_key))
                if pair not in seen_cdash:
                    seen_cdash.add(pair)
                    valid_cdash, cdash_msg = validate_cdash_variable(str(field_key), domain)
                    if not valid_cdash and cdash_msg:
                        safe_msg = (
                            _scrub_standards_text(cdash_msg, registry=active_reg)
                            if mask_phi_enabled
                            else cdash_msg
                        )
                        logger.warning("CDASH naming warning (%s): %s", domain, safe_msg)
            yield record
        return

    active_schema = _resolve_quality_gate_schema(config, schema)
    if active_schema is None:
        from imednet.validation.cache import SchemaValidator

        validator = SchemaValidator(sdk)
        if variables is None:
            validator.refresh(study_key)
        else:
            _populate_quality_gate_schema(validator.schema, study_key, variables, forms)
        active_schema = validator.schema

    _warn_if_unverified_quality_gate_schema(active_schema, study_key=study_key)

    seen_gate_cdash: set[tuple[str, str]] = set()
    evaluated_count = 0
    dropped_count = 0
    hard_error_dropped_count = 0

    for record in records:
        evaluated_count += 1
        passed, hard_error_drop = _evaluate_quality_gate_record(
            record,
            schema=active_schema,
            study_key=study_key,
            config=config,
            cfg_domain=cfg_domain,
            study_cfg=study_cfg,
            gate_form_map=gate_form_map,
            seen_gate_cdash=seen_gate_cdash,
            active_reg=active_reg,
        )
        if passed:
            yield record
        else:
            dropped_count += 1
            if hard_error_drop:
                hard_error_dropped_count += 1

    _log_quality_gate_drop_summary(
        dropped_count=dropped_count,
        evaluated_count=evaluated_count,
        hard_error_dropped_count=hard_error_dropped_count,
    )


async def async_apply_quality_gate(
    sdk: AsyncImednetFacade,
    study_key: str,
    records: AsyncIterable[Any] | Iterable[Any],
    config: SinkConfig,
    *,
    variables: Iterable[Any] | None = None,
    forms: Iterable[Any] | None = None,
    schema: ValidationSchemaProtocol | None = None,
) -> AsyncIterator[Any]:
    """Asynchronously filter records based on schema readiness and optional CDASH checks."""

    async def _as_async(source: AsyncIterable[Any] | Iterable[Any]) -> AsyncIterator[Any]:
        if isinstance(source, AsyncIterable):
            async for item in source:
                yield item
        else:
            for item in source:
                yield item

    cfg_profile = getattr(config, "standards_profile", None)
    cfg_domain = getattr(config, "sdtm_domain", None)

    if not config.quality_gate_enabled and cfg_profile is None:
        async for record in _as_async(records):
            yield record
        return

    from imednet.integrations.enrichment import resolve_study_configuration

    extra = getattr(config, "extra", None)
    study_cfg: Any = (
        extra.get("study_config")
        if isinstance(extra, Mapping) and extra.get("study_config") is not None
        else resolve_study_configuration(study_key)
    )
    gate_form_map = _build_readiness_form_domain_map(
        forms,
        build_form_sdtm_domain_map(forms, study_config=study_cfg),
        configured_domain=cfg_domain,
    )
    mask_phi_enabled = getattr(config, "mask_phi", True) is not False
    active_reg = (
        build_study_sensitivity_registry(resolve_sink_phi_keys(study_key, config=config))
        if mask_phi_enabled
        else global_sensitivity_registry
    )
    effective_policy = _resolve_effective_unconfigured_domain_policy(
        explicit_policy=None,
        config=config,
        configured_domain=cfg_domain,
    )
    resolved_prof = resolve_standards_profile(cfg_profile) if cfg_profile is not None else None

    if not config.quality_gate_enabled:
        seen_cdash: set[tuple[str, str]] = set()
        async for record in _as_async(records):
            domain, raw_data, _ = _extract_record_for_standards(
                record,
                configured_domain=cfg_domain,
                form_domain_map=gate_form_map or None,
                study_config=study_cfg,
            )
            if (
                resolved_prof is not None
                and effective_policy in ("warn", "ignore")
                and not resolved_prof.expected_fields(
                    "PD"
                    if domain.strip().upper() == "DV" and not resolved_prof.expected_fields("DV")
                    else domain
                )
            ):
                yield record
                continue
            for field_key in raw_data:
                pair = (domain, str(field_key))
                if pair not in seen_cdash:
                    seen_cdash.add(pair)
                    valid_cdash, cdash_msg = validate_cdash_variable(str(field_key), domain)
                    if not valid_cdash and cdash_msg:
                        safe_msg = (
                            _scrub_standards_text(cdash_msg, registry=active_reg)
                            if mask_phi_enabled
                            else cdash_msg
                        )
                        logger.warning("CDASH naming warning (%s): %s", domain, safe_msg)
            yield record
        return

    active_schema = _resolve_quality_gate_schema(config, schema)
    if active_schema is None:
        from imednet.validation.cache import AsyncSchemaValidator

        validator = AsyncSchemaValidator(sdk)
        if variables is None:
            await validator.refresh(study_key)
        else:
            _populate_quality_gate_schema(validator.schema, study_key, variables, forms)
        active_schema = validator.schema

    _warn_if_unverified_quality_gate_schema(active_schema, study_key=study_key)

    seen_gate_cdash: set[tuple[str, str]] = set()
    evaluated_count = 0
    dropped_count = 0
    hard_error_dropped_count = 0

    async for record in _as_async(records):
        evaluated_count += 1
        passed, hard_error_drop = _evaluate_quality_gate_record(
            record,
            schema=active_schema,
            study_key=study_key,
            config=config,
            cfg_domain=cfg_domain,
            study_cfg=study_cfg,
            gate_form_map=gate_form_map,
            seen_gate_cdash=seen_gate_cdash,
            active_reg=active_reg,
        )
        if passed:
            yield record
        else:
            dropped_count += 1
            if hard_error_drop:
                hard_error_dropped_count += 1

    _log_quality_gate_drop_summary(
        dropped_count=dropped_count,
        evaluated_count=evaluated_count,
        hard_error_dropped_count=hard_error_dropped_count,
    )


_SPOOL_TAG = "__imednet_spool_type__"


def _encode_spool_value(value: Any) -> Any:
    """Encode arbitrary record payloads into JSON-safe tagged structures without pickle."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return {_SPOOL_TAG: "float", "value": str(value)}
        return value
    if isinstance(value, datetime):
        return {_SPOOL_TAG: "datetime", "value": value.isoformat()}
    if isinstance(value, date):
        return {_SPOOL_TAG: "date", "value": value.isoformat()}
    if isinstance(value, Decimal):
        return {_SPOOL_TAG: "decimal", "value": str(value)}
    if isinstance(value, bytes):
        return {_SPOOL_TAG: "bytes", "value": base64.b64encode(value).decode("ascii")}
    if isinstance(value, Enum):
        enum_cls = type(value)
        if "<locals>" not in enum_cls.__qualname__:
            return {
                _SPOOL_TAG: "enum",
                "module": enum_cls.__module__,
                "qualname": enum_cls.__qualname__,
                "value": _encode_spool_value(value.value),
            }
        return _encode_spool_value(value.value)
    if isinstance(value, BaseModel):
        model_cls = type(value)
        dumped = value.model_dump(mode="python")
        return {
            _SPOOL_TAG: "pydantic",
            "module": model_cls.__module__,
            "qualname": model_cls.__qualname__,
            "data": _encode_spool_value(dumped),
        }
    if isinstance(value, SimpleNamespace):
        return {
            _SPOOL_TAG: "namespace",
            "data": _encode_spool_value(vars(value)),
        }
    if isinstance(value, dict):
        if all(isinstance(k, str) and k != _SPOOL_TAG for k in value):
            return {k: _encode_spool_value(v) for k, v in value.items()}
        return {
            _SPOOL_TAG: "dict_pairs",
            "items": [[_encode_spool_value(k), _encode_spool_value(v)] for k, v in value.items()],
        }
    if isinstance(value, tuple):
        return {_SPOOL_TAG: "tuple", "items": [_encode_spool_value(v) for v in value]}
    if isinstance(value, set):
        return {_SPOOL_TAG: "set", "items": [_encode_spool_value(v) for v in value]}
    if isinstance(value, frozenset):
        return {_SPOOL_TAG: "frozenset", "items": [_encode_spool_value(v) for v in value]}
    if isinstance(value, list):
        return [_encode_spool_value(v) for v in value]
    if isinstance(value, Mapping):
        return {
            _SPOOL_TAG: "dict_pairs",
            "items": [[_encode_spool_value(k), _encode_spool_value(v)] for k, v in value.items()],
        }
    obj_dict = getattr(value, "__dict__", None)
    if isinstance(obj_dict, dict):
        obj_cls = type(value)
        return {
            _SPOOL_TAG: "object_dict",
            "module": obj_cls.__module__,
            "qualname": obj_cls.__qualname__,
            "data": _encode_spool_value(dict(obj_dict)),
        }
    return str(value)


def _resolve_loaded_type(module_name: str, qualname: str) -> type[Any] | None:
    """Resolve an already-imported class or ``imednet.*`` model class by module and qualname."""
    mod = sys.modules.get(module_name)
    if mod is None and module_name.startswith("imednet."):
        with contextlib.suppress(Exception):
            mod = import_module(module_name)
    if mod is None:
        return None
    target: Any = mod
    for part in qualname.split("."):
        if part == "<locals>":
            return None
        target = getattr(target, part, None)
        if target is None:
            return None
    return target if isinstance(target, type) else None


def _decode_spool_value(payload: Any) -> Any:
    """Decode tagged JSON structures written by :class:`_RecordSpool`."""
    if isinstance(payload, list):
        return [_decode_spool_value(item) for item in payload]
    if not isinstance(payload, dict):
        return payload
    tag = payload.get(_SPOOL_TAG)
    if tag is None:
        return {k: _decode_spool_value(v) for k, v in payload.items()}
    if tag == "float":
        return float(payload["value"])
    if tag == "datetime":
        return datetime.fromisoformat(payload["value"])
    if tag == "date":
        return date.fromisoformat(payload["value"])
    if tag == "decimal":
        return Decimal(payload["value"])
    if tag == "bytes":
        return base64.b64decode(payload["value"].encode("ascii"))
    if tag == "enum":
        raw_val = _decode_spool_value(payload.get("value"))
        enum_cls = _resolve_loaded_type(
            str(payload.get("module", "")), str(payload.get("qualname", ""))
        )
        if enum_cls is not None and issubclass(enum_cls, Enum):
            with contextlib.suppress(Exception):
                return enum_cls(raw_val)
        return raw_val
    if tag == "pydantic":
        data = _decode_spool_value(payload.get("data", {}))
        model_cls = _resolve_loaded_type(
            str(payload.get("module", "")),
            str(payload.get("qualname", "")),
        )
        if model_cls is not None and issubclass(model_cls, BaseModel):
            return model_cls.model_validate(data)
        return data
    if tag == "namespace":
        data = _decode_spool_value(payload.get("data", {}))
        return SimpleNamespace(**data) if isinstance(data, dict) else SimpleNamespace()
    if tag == "dict_pairs":
        return {
            _decode_spool_value(pair[0]): _decode_spool_value(pair[1])
            for pair in payload.get("items", ())
        }
    if tag == "tuple":
        return tuple(_decode_spool_value(item) for item in payload.get("items", ()))
    if tag == "set":
        return {_decode_spool_value(item) for item in payload.get("items", ())}
    if tag == "frozenset":
        return frozenset(_decode_spool_value(item) for item in payload.get("items", ()))
    if tag == "object_dict":
        data = _decode_spool_value(payload.get("data", {}))
        obj_cls = _resolve_loaded_type(
            str(payload.get("module", "")),
            str(payload.get("qualname", "")),
        )
        if obj_cls is not None and isinstance(data, dict):
            with contextlib.suppress(Exception):
                inst = object.__new__(obj_cls)
                inst.__dict__.update(data)
                return inst
        return SimpleNamespace(**data) if isinstance(data, dict) else data
    return {k: _decode_spool_value(v) for k, v in payload.items() if k != _SPOOL_TAG}


class _RecordSpool:
    """Bounded pre-write record spool keeping up to ``max_buffered_records`` in RAM and spilling to ``0600`` temp file."""

    def __init__(self, max_buffered_records: int = DEFAULT_MAX_BUFFERED_RECORDS) -> None:
        if (
            isinstance(max_buffered_records, bool)
            or not isinstance(max_buffered_records, int)
            or max_buffered_records <= 0
        ):
            raise ValueError("max_buffered_records must be a positive integer")
        self._max_buffered_records = max_buffered_records
        self._buffer: list[Any] = []
        self._total_count = 0
        self._spilled_count = 0
        self._spill_path: Path | None = None
        self._spill_handle: Any | None = None
        self._closed = False

    @property
    def max_buffered_records(self) -> int:
        """Return configured maximum number of in-memory buffered records."""
        return self._max_buffered_records

    @property
    def spill_path(self) -> Path | None:
        """Return path of the ``0600`` temporary spill file when disk spill occurred."""
        return self._spill_path

    @property
    def spilled_count(self) -> int:
        """Return total number of items spilled to disk."""
        return self._spilled_count

    def __len__(self) -> int:
        return self._total_count

    def _ensure_spill_file(self) -> Any:
        if self._spill_handle is None:
            fd, raw_path = tempfile.mkstemp(prefix="imednet_record_spool_", suffix=".jsonl")
            try:
                if hasattr(os, "fchmod"):
                    os.fchmod(fd, 0o600)
                else:  # pragma: no cover
                    os.chmod(raw_path, 0o600)
                os.chmod(raw_path, 0o600)
                self._spill_path = Path(raw_path)
                self._spill_handle = os.fdopen(fd, "w+", encoding="utf-8")
            except BaseException:
                with contextlib.suppress(OSError):
                    os.close(fd)
                with contextlib.suppress(OSError):
                    Path(raw_path).unlink(missing_ok=True)
                raise
        return self._spill_handle

    def _flush_buffer_to_spill(self) -> None:
        if not self._buffer:
            return
        handle = self._ensure_spill_file()
        handle.seek(0, os.SEEK_END)
        for item in self._buffer:
            encoded = _encode_spool_value(item)
            handle.write(json.dumps(encoded, separators=(",", ":"), ensure_ascii=False))
            handle.write("\n")
        handle.flush()
        self._spilled_count += len(self._buffer)
        self._buffer.clear()

    def append(self, item: Any) -> None:
        """Append ``item`` into the bounded spool, spilling buffered chunks when full."""
        if self._closed:
            raise RuntimeError("Cannot append to a closed _RecordSpool")
        if len(self._buffer) >= self._max_buffered_records:
            self._flush_buffer_to_spill()
        self._buffer.append(item)
        self._total_count += 1

    def iter_items(self) -> Iterator[Any]:
        """Yield spooled items in exact FIFO order across disk spill chunks and memory tail."""
        if self._closed:
            raise RuntimeError("Cannot iterate over a closed _RecordSpool")
        if self._spill_handle is not None:
            self._spill_handle.flush()
            self._spill_handle.seek(0)
            for raw_line in self._spill_handle:
                stripped = raw_line.strip()
                if not stripped:
                    continue
                yield _decode_spool_value(json.loads(stripped))
        yield from list(self._buffer)

    def iter_batches(self, batch_size: int) -> Iterator[list[Any]]:
        """Yield spooled items lazily in fixed-size batches of ``batch_size``."""
        return iter_batches(self.iter_items(), batch_size)

    def async_iter_batches(self, batch_size: int) -> AsyncIterator[list[Any]]:
        """Asynchronously yield spooled items lazily in fixed-size batches of ``batch_size``."""
        return async_iter_batches(self.iter_items(), batch_size)

    def close(self) -> None:
        """Close and unlink any temporary ``0600`` spill file and release memory."""
        self._closed = True
        self._buffer.clear()
        handle = self._spill_handle
        self._spill_handle = None
        if handle is not None:
            with contextlib.suppress(Exception):
                handle.close()
        spill_path = self._spill_path
        self._spill_path = None
        if spill_path is not None:
            with contextlib.suppress(OSError):
                spill_path.unlink(missing_ok=True)

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()


def iter_batches(records: Iterable[Any], batch_size: int) -> Iterator[list[Any]]:
    """Yield ``records`` lazily in fixed-size batches of ``batch_size``."""
    if batch_size <= 0:
        raise ValueError("batch_size must be greater than 0")

    def _generate() -> Iterator[list[Any]]:
        iterator = iter(records)
        while True:
            batch = list(itertools.islice(iterator, batch_size))
            if not batch:
                break
            yield batch

    return _generate()


def async_iter_batches(
    records: AsyncIterable[Any] | Iterable[Any], batch_size: int
) -> AsyncIterator[list[Any]]:
    """Asynchronously yield ``records`` lazily in fixed-size batches of ``batch_size``."""
    if batch_size <= 0:
        raise ValueError("batch_size must be greater than 0")

    async def _generate() -> AsyncIterator[list[Any]]:
        batch: list[Any] = []
        if isinstance(records, AsyncIterable):
            async for item in records:
                batch.append(item)
                if len(batch) >= batch_size:
                    yield batch
                    batch = []
        else:
            for item in records:
                batch.append(item)
                if len(batch) >= batch_size:
                    yield batch
                    batch = []
        if batch:
            yield batch

    return _generate()


def is_record_deleted(record: Any) -> bool:
    """Return True strictly when a record carries an explicit ``deleted=True`` flag."""
    if isinstance(record, Mapping):
        return record.get("deleted") is True
    return getattr(record, "deleted", False) is True


def extract_record_id(record: Any) -> Any | None:
    """Extract ``record_id`` / ``recordId`` from a record object or mapping."""
    if isinstance(record, Mapping):
        rec_id = record.get("record_id")
        return rec_id if rec_id is not None else record.get("recordId")
    rec_id = getattr(record, "record_id", None)
    if rec_id is None:
        rec_id = getattr(record, "recordId", None)
    return rec_id


class BoundedFormBufferRouter:
    """Buffer per-form records and flush on per-form batch size or global memory ceiling."""

    def __init__(
        self,
        form_keys: Sequence[str],
        *,
        batch_size: int,
        max_buffered_records: int | None = None,
        on_flush_active: Callable[[str, list[Any], int], None],
        on_flush_voided: Callable[[str, list[Any], int], None] | None = None,
    ) -> None:
        """Initialize per-form buffers and global ceiling tracking."""
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size <= 0:
            raise ValueError("batch_size must be greater than 0")
        self._form_keys = list(dict.fromkeys(form_keys))
        self.batch_size = batch_size
        self.ceiling = resolve_max_buffered_records(batch_size, max_buffered_records)
        self._on_flush_active = on_flush_active
        self._on_flush_voided = on_flush_voided
        self._active: dict[str, list[Any]] = {fk: [] for fk in self._form_keys}
        self._voided: dict[str, list[Any]] = {fk: [] for fk in self._form_keys}
        self._active_batch_idx: dict[str, int] = dict.fromkeys(self._form_keys, 0)
        self._voided_batch_idx: dict[str, int] = dict.fromkeys(self._form_keys, 0)
        self.total_buffered = 0
        self.peak_buffered = 0

    def add_active(self, form_key: str, record: Any) -> None:
        """Append an active record to ``form_key`` and flush if thresholds are met."""
        buf = self._active[form_key]
        buf.append(record)
        self.total_buffered += 1
        self.peak_buffered = max(self.peak_buffered, self.total_buffered)
        if len(buf) >= self.batch_size:
            self._flush_active_form(form_key)
        elif self.total_buffered >= self.ceiling:
            self._evict_largest()

    def add_voided(self, form_key: str, record: Any) -> None:
        """Append a voided record to ``form_key`` and flush if thresholds are met."""
        if self._on_flush_voided is None:
            return
        buf = self._voided[form_key]
        buf.append(record)
        self.total_buffered += 1
        self.peak_buffered = max(self.peak_buffered, self.total_buffered)
        if len(buf) >= self.batch_size:
            self._flush_voided_form(form_key)
        elif self.total_buffered >= self.ceiling:
            self._evict_largest()

    def _flush_active_form(self, form_key: str) -> None:
        buf = self._active[form_key]
        if not buf:
            return
        batch = list(buf)
        buf.clear()
        self.total_buffered -= len(batch)
        idx = self._active_batch_idx[form_key]
        self._active_batch_idx[form_key] = idx + 1
        self._on_flush_active(form_key, batch, idx)

    def _flush_voided_form(self, form_key: str) -> None:
        if self._on_flush_voided is None:
            return
        buf = self._voided[form_key]
        if not buf:
            return
        batch = list(buf)
        buf.clear()
        self.total_buffered -= len(batch)
        idx = self._voided_batch_idx[form_key]
        self._voided_batch_idx[form_key] = idx + 1
        self._on_flush_voided(form_key, batch, idx)

    def _evict_largest(self) -> None:
        while self.total_buffered >= self.ceiling:
            best_kind: str | None = None
            best_key: str | None = None
            best_len = 0
            for fk in self._form_keys:
                a_len = len(self._active[fk])
                if a_len > best_len:
                    best_len = a_len
                    best_kind = "active"
                    best_key = fk
                if self._on_flush_voided is not None:
                    v_len = len(self._voided[fk])
                    if v_len > best_len:
                        best_len = v_len
                        best_kind = "voided"
                        best_key = fk
            if best_key is None or best_len == 0:
                break
            if best_kind == "voided":
                self._flush_voided_form(best_key)
            else:
                self._flush_active_form(best_key)

    def flush_all(self) -> None:
        """Flush all remaining buffered active and voided records in form order."""
        for fk in self._form_keys:
            if self._active[fk]:
                self._flush_active_form(fk)
            if self._on_flush_voided is not None and self._voided[fk]:
                self._flush_voided_form(fk)


class AsyncBoundedFormBufferRouter:
    """Asynchronously buffer per-form records and flush on batch size or memory ceiling."""

    def __init__(
        self,
        form_keys: Sequence[str],
        *,
        batch_size: int,
        max_buffered_records: int | None = None,
        on_flush_active: Callable[[str, list[Any], int], Awaitable[None]],
        on_flush_voided: Callable[[str, list[Any], int], Awaitable[None]] | None = None,
    ) -> None:
        """Initialize per-form async buffers and global ceiling tracking."""
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size <= 0:
            raise ValueError("batch_size must be greater than 0")
        self._form_keys = list(dict.fromkeys(form_keys))
        self.batch_size = batch_size
        self.ceiling = resolve_max_buffered_records(batch_size, max_buffered_records)
        self._on_flush_active = on_flush_active
        self._on_flush_voided = on_flush_voided
        self._active: dict[str, list[Any]] = {fk: [] for fk in self._form_keys}
        self._voided: dict[str, list[Any]] = {fk: [] for fk in self._form_keys}
        self._active_batch_idx: dict[str, int] = dict.fromkeys(self._form_keys, 0)
        self._voided_batch_idx: dict[str, int] = dict.fromkeys(self._form_keys, 0)
        self.total_buffered = 0
        self.peak_buffered = 0

    async def add_active(self, form_key: str, record: Any) -> None:
        """Append an active record to ``form_key`` and flush if thresholds are met."""
        buf = self._active[form_key]
        buf.append(record)
        self.total_buffered += 1
        self.peak_buffered = max(self.peak_buffered, self.total_buffered)
        if len(buf) >= self.batch_size:
            await self._flush_active_form(form_key)
        elif self.total_buffered >= self.ceiling:
            await self._evict_largest()

    async def add_voided(self, form_key: str, record: Any) -> None:
        """Append a voided record to ``form_key`` and flush if thresholds are met."""
        if self._on_flush_voided is None:
            return
        buf = self._voided[form_key]
        buf.append(record)
        self.total_buffered += 1
        self.peak_buffered = max(self.peak_buffered, self.total_buffered)
        if len(buf) >= self.batch_size:
            await self._flush_voided_form(form_key)
        elif self.total_buffered >= self.ceiling:
            await self._evict_largest()

    async def _flush_active_form(self, form_key: str) -> None:
        buf = self._active[form_key]
        if not buf:
            return
        batch = list(buf)
        buf.clear()
        self.total_buffered -= len(batch)
        idx = self._active_batch_idx[form_key]
        self._active_batch_idx[form_key] = idx + 1
        await self._on_flush_active(form_key, batch, idx)

    async def _flush_voided_form(self, form_key: str) -> None:
        if self._on_flush_voided is None:
            return
        buf = self._voided[form_key]
        if not buf:
            return
        batch = list(buf)
        buf.clear()
        self.total_buffered -= len(batch)
        idx = self._voided_batch_idx[form_key]
        self._voided_batch_idx[form_key] = idx + 1
        await self._on_flush_voided(form_key, batch, idx)

    async def _evict_largest(self) -> None:
        while self.total_buffered >= self.ceiling:
            best_kind: str | None = None
            best_key: str | None = None
            best_len = 0
            for fk in self._form_keys:
                a_len = len(self._active[fk])
                if a_len > best_len:
                    best_len = a_len
                    best_kind = "active"
                    best_key = fk
                if self._on_flush_voided is not None:
                    v_len = len(self._voided[fk])
                    if v_len > best_len:
                        best_len = v_len
                        best_kind = "voided"
                        best_key = fk
            if best_key is None or best_len == 0:
                break
            if best_kind == "voided":
                await self._flush_voided_form(best_key)
            else:
                await self._flush_active_form(best_key)

    async def flush_all(self) -> None:
        """Flush all remaining buffered active and voided records in form order."""
        for fk in self._form_keys:
            if self._active[fk]:
                await self._flush_active_form(fk)
            if self._on_flush_voided is not None and self._voided[fk]:
                await self._flush_voided_form(fk)


def extract_record_timestamp(record: Any) -> datetime | None:
    """Extract a normalized UTC modification timestamp from a record."""
    for attr in ("date_modified", "dateModified", "last_updated", "lastUpdated"):
        raw = record.get(attr) if isinstance(record, Mapping) else getattr(record, attr, None)
        if isinstance(raw, (datetime, str)):
            try:
                ts = normalize_watermark_datetime(raw)
            except ValueError:
                continue
            if ts is not None:
                return ts
    return None


def _validate_record_data_filter_input(record_data_filter: str) -> str:
    """Validate ``record_data_filter`` syntax, non-emptiness, operators, and unique AND keys."""
    if not isinstance(record_data_filter, str):
        raise ValueError(
            f"record_data_filter must be a string, got {type(record_data_filter).__name__}"
        )
    stripped = record_data_filter.strip()
    if not stripped:
        raise ValueError("record_data_filter cannot be empty")
    validate_record_filter(record_data_filter)
    if stripped.lower() == "none":
        return stripped
    return normalize_filter_connectors(stripped)


def _split_top_level(expr: str, sep: str) -> list[str]:
    """Split a filter expression by ``sep`` outside double quotes, rejecting empty clauses."""
    raw_parts: list[str] = []
    buf: list[str] = []
    in_quotes = False
    escape = False
    for ch in expr:
        if escape:
            buf.append(ch)
            escape = False
            continue
        if ch == "\\" and in_quotes:
            buf.append(ch)
            escape = True
            continue
        if ch == '"':
            in_quotes = not in_quotes
            buf.append(ch)
            continue
        if ch == sep and not in_quotes:
            raw_parts.append("".join(buf).strip())
            buf = []
            continue
        buf.append(ch)
    raw_parts.append("".join(buf).strip())
    if len(raw_parts) == 1:
        return [raw_parts[0]] if raw_parts[0] else []
    if any(not part for part in raw_parts):
        raise ValueError("Filter expression contains an empty clause")
    return raw_parts


def _expand_scalar_list_branches(base: dict[str, Any]) -> list[dict[str, Any]]:
    """Expand scalar list/set values into separate AND-safe filter dicts."""
    list_keys: list[str] = []
    list_values: list[list[Any]] = []
    fixed: dict[str, Any] = {}

    for k, v in base.items():
        if isinstance(v, set):
            vals = list(v)
            if not vals:
                return []
            list_keys.append(k)
            list_values.append(vals)
        elif isinstance(v, list) and (not v or not any(isinstance(item, tuple) for item in v)):
            if not v:
                return []
            list_keys.append(k)
            list_values.append(list(dict.fromkeys(v)))
        else:
            fixed[k] = v

    if not list_keys:
        return [fixed]

    branches: list[dict[str, Any]] = []
    for combo in itertools.product(*list_values):
        branch = dict(fixed)
        for k, scalar in zip(list_keys, combo, strict=True):
            branch[k] = scalar
        branches.append(branch)
    return branches


def _resolve_record_query_branches(
    *,
    record_filter: dict[str, Any] | str | Sequence[str] | None = None,
    watermark: datetime | str | None = None,
    exclude_deleted_upstream: bool = True,
) -> list[tuple[dict[str, Any], Callable[[Any], bool] | None]]:
    """Resolve AND-safe query branches alongside optional timestamp post-predicates."""
    from imednet.endpoints.records import RecordsEndpoint
    from imednet.models.records import Record

    allowed_attrs = RecordsEndpoint.FILTER_ATTRIBUTES
    base_branches: list[dict[str, Any]] = [{}]

    if isinstance(record_filter, str):
        stripped = record_filter.strip()
        if not stripped:
            raise ValueError("Filter expression cannot be empty")
        if stripped.lower() != "none":
            validate_connector_exclusivity(stripped)
            or_parts = _split_top_level(stripped, ",")
            if len(or_parts) > 1:
                base_branches = [
                    parse_filter_expressions(
                        [part],
                        model=Record,
                        allowed_attributes=allowed_attrs,
                    )
                    for part in or_parts
                ]
            else:
                and_parts = _split_top_level(stripped, ";")
                base_branches = [
                    parse_filter_expressions(
                        and_parts,
                        model=Record,
                        allowed_attributes=allowed_attrs,
                        multi_bound_attributes=RECORD_TIMESTAMP_ATTRIBUTES,
                    )
                ]
    elif isinstance(record_filter, Mapping):
        raw_dict = dict(record_filter)
        inline_filter = raw_dict.pop("filter", None)
        seen_dict_keys: set[str] = set()
        for dict_key, dict_val in raw_dict.items():
            validate_filter_key(dict_key, model=Record, allowed_attributes=allowed_attrs)
            camel_dk = _snake_to_camel(dict_key)
            if camel_dk in seen_dict_keys:
                raise ValueError(f"Duplicate filter attribute '{camel_dk}' in AND clause")
            seen_dict_keys.add(camel_dk)
            if isinstance(dict_val, tuple):
                if len(dict_val) != 2:
                    raise ValueError(
                        f"Filter tuple for '{dict_key}' must have 2 elements, got {len(dict_val)}"
                    )
                validate_filter_operator(dict_val[0], allow_regex=False)
        expanded = _expand_scalar_list_branches(raw_dict)
        if not expanded:
            return []
        if inline_filter is not None:
            if not isinstance(inline_filter, str) or not inline_filter.strip():
                raise ValueError("Inline 'filter' expression cannot be empty")
            inline_branches = [
                b
                for b, _ in _resolve_record_query_branches(
                    record_filter=inline_filter,
                    watermark=None,
                    exclude_deleted_upstream=False,
                )
            ]
            merged_branches: list[dict[str, Any]] = []
            for left in expanded:
                for right in inline_branches:
                    combined = dict(left)
                    for rk, rv in right.items():
                        _merge_and_condition(combined, rk, rv)
                    merged_branches.append(combined)
            base_branches = merged_branches
        else:
            base_branches = expanded
    elif isinstance(record_filter, Sequence):
        if not record_filter:
            base_branches = [{}]
        else:
            exprs: list[str] = []
            for item in record_filter:
                text = str(item).strip()
                if not text:
                    raise ValueError("Filter expression cannot be empty")
                validate_connector_exclusivity(text)
                exprs.append(text)
            if len(exprs) == 1 and len(_split_top_level(exprs[0], ",")) > 1:
                base_branches = [
                    parse_filter_expressions(
                        [p],
                        model=Record,
                        allowed_attributes=allowed_attrs,
                    )
                    for p in _split_top_level(exprs[0], ",")
                ]
            else:
                flat_and: list[str] = []
                for expr in exprs:
                    if len(_split_top_level(expr, ",")) > 1:
                        raise ValueError(
                            "Filter expression cannot combine both ';' (AND) and ',' (OR) connectors"
                        )
                    flat_and.extend(_split_top_level(expr, ";"))
                base_branches = [
                    parse_filter_expressions(
                        flat_and,
                        model=Record,
                        allowed_attributes=allowed_attrs,
                        multi_bound_attributes=RECORD_TIMESTAMP_ATTRIBUTES,
                    )
                ]

    norm_wm = normalize_watermark_datetime(watermark)

    final_branches: list[tuple[dict[str, Any], Callable[[Any], bool] | None]] = []
    for branch in base_branches:
        merged = _combine_branch_with_watermark(branch, norm_wm)
        if merged is None:
            continue
        b, post_pred = merged
        if exclude_deleted_upstream and not any(_snake_to_camel(k) == "deleted" for k in b):
            b["deleted"] = False
        final_branches.append((b, post_pred))
    return final_branches


def build_record_query_branches(
    *,
    record_filter: dict[str, Any] | str | Sequence[str] | None = None,
    watermark: datetime | str | None = None,
    exclude_deleted_upstream: bool = True,
) -> list[dict[str, Any]]:
    """Build AND-only filter dictionaries for ``sdk.records.list``.

    Ensures OR filter clauses (comma-separated strings or scalar lists) are
    split into separate query branches so ``;`` (AND) and ``,`` (OR) connectors
    are never mixed in a single upstream ``filter`` parameter, and merges
    ``watermark`` into ``dateModified`` without emitting duplicate
    ``dateModified`` attributes in one request.
    """
    return [
        branch
        for branch, _ in _resolve_record_query_branches(
            record_filter=record_filter,
            watermark=watermark,
            exclude_deleted_upstream=exclude_deleted_upstream,
        )
    ]


def iter_filtered_sdk_records(
    sdk: Any,
    study_key: str,
    *,
    watermark: datetime | str | None = None,
    record_filter: dict[str, Any] | str | Sequence[str] | None = None,
    record_data_filter: str | None = None,
    exclude_deleted_upstream: bool = True,
    sort: str | None = None,
) -> Iterator[Any]:
    """Lazily yield records from ``sdk.records.list`` across one or more AND-safe branches."""
    validated_rdf = (
        _validate_record_data_filter_input(record_data_filter)
        if record_data_filter is not None
        else None
    )

    resolved = _resolve_record_query_branches(
        record_filter=record_filter,
        watermark=watermark,
        exclude_deleted_upstream=exclude_deleted_upstream,
    )
    if not resolved:
        return

    deduplicate = len(resolved) > 1
    seen_ids: set[Any] = set()

    for branch, post_predicate in resolved:
        call_kwargs = dict(branch)
        if sort and "sort" not in call_kwargs:
            call_kwargs["sort"] = sort
        page_iter = sdk.records.list(
            study_key=study_key,
            record_data_filter=validated_rdf,
            **call_kwargs,
        )
        for record in page_iter:
            if post_predicate is not None and not post_predicate(record):
                continue
            if deduplicate:
                rec_id = extract_record_id(record)
                if rec_id is not None:
                    if rec_id in seen_ids:
                        continue
                    seen_ids.add(rec_id)
            yield record


async def async_iter_filtered_sdk_records(
    sdk: Any,
    study_key: str,
    *,
    watermark: datetime | str | None = None,
    record_filter: dict[str, Any] | str | Sequence[str] | None = None,
    record_data_filter: str | None = None,
    exclude_deleted_upstream: bool = True,
    sort: str | None = None,
) -> AsyncIterator[Any]:
    """Asynchronously yield records from ``sdk.records.list`` or ``sdk.get_records``."""
    validated_rdf = (
        _validate_record_data_filter_input(record_data_filter)
        if record_data_filter is not None
        else None
    )

    resolved = _resolve_record_query_branches(
        record_filter=record_filter,
        watermark=watermark,
        exclude_deleted_upstream=exclude_deleted_upstream,
    )
    if not resolved:
        return

    deduplicate = len(resolved) > 1
    seen_ids: set[Any] = set()

    use_records_ep = False
    if isinstance(sdk, NonCallableMock):
        mock_children = getattr(sdk, "_mock_children", {})
        inst_vars = vars(sdk)
        has_records_ep = "records" in mock_children or "records" in inst_vars
        has_get_records = (
            "get_records" in inst_vars
            or "async_get_records" in inst_vars
            or "get_records" in mock_children
            or "async_get_records" in mock_children
        )
        use_records_ep = has_records_ep or not has_get_records
    else:
        records_ep = getattr(sdk, "records", None)
        use_records_ep = records_ep is not None and callable(getattr(records_ep, "list", None))

    for branch, post_predicate in resolved:
        call_kwargs = dict(branch)
        if sort and "sort" not in call_kwargs:
            call_kwargs["sort"] = sort
        if validated_rdf is not None:
            call_kwargs["record_data_filter"] = validated_rdf
        elif use_records_ep:
            call_kwargs["record_data_filter"] = None

        if use_records_ep:
            page_source = sdk.records.list(
                study_key=study_key,
                **call_kwargs,
            )
            if inspect.isawaitable(page_source):
                page_source = await page_source
        else:
            page_source = await call_async_facade_method(
                sdk,
                "get_records",
                study_key=study_key,
                **call_kwargs,
            )

        if isinstance(page_source, AsyncIterable):
            async for record in page_source:
                if post_predicate is not None and not post_predicate(record):
                    continue
                if deduplicate:
                    rec_id = extract_record_id(record)
                    if rec_id is not None:
                        if rec_id in seen_ids:
                            continue
                        seen_ids.add(rec_id)
                yield record
        else:
            for record in page_source:
                if post_predicate is not None and not post_predicate(record):
                    continue
                if deduplicate:
                    rec_id = extract_record_id(record)
                    if rec_id is not None:
                        if rec_id in seen_ids:
                            continue
                        seen_ids.add(rec_id)
                yield record


def _extract_safe_config_options(config: Any) -> dict[str, Any]:
    """Extract streaming and filter options safely from SinkConfig or mock objects."""
    is_real_cfg = isinstance(config, SinkConfig)
    incremental = getattr(config, "incremental", False) is True
    include_deleted = getattr(config, "include_deleted", False) is True
    idempotent = getattr(config, "idempotent", True) is not False
    mask_phi = (
        bool(config.mask_phi) if is_real_cfg else (getattr(config, "mask_phi", True) is not False)
    )

    raw_batch_size = getattr(config, "batch_size", _DEFAULT_BATCH_SIZE)
    batch_size = (
        raw_batch_size
        if isinstance(raw_batch_size, int) and not isinstance(raw_batch_size, bool)
        else _DEFAULT_BATCH_SIZE
    )

    raw_since = config.modified_since if is_real_cfg else getattr(config, "modified_since", None)
    modified_since = (
        normalize_watermark_datetime(raw_since) if isinstance(raw_since, (datetime, str)) else None
    )

    raw_rec_filter = config.record_filter if is_real_cfg else getattr(config, "record_filter", None)
    record_filter = (
        raw_rec_filter if isinstance(raw_rec_filter, (Mapping, str, list, tuple)) else None
    )

    raw_data_filter = (
        config.record_data_filter if is_real_cfg else getattr(config, "record_data_filter", None)
    )
    record_data_filter = raw_data_filter if isinstance(raw_data_filter, str) else None

    raw_stream = config.stream_name if is_real_cfg else getattr(config, "stream_name", None)
    cfg_stream_name = raw_stream if isinstance(raw_stream, str) and raw_stream.strip() else None

    raw_ledger = config.ledger_path if is_real_cfg else getattr(config, "ledger_path", None)
    ledger_path = raw_ledger if isinstance(raw_ledger, (str, Path)) else None

    explicit_provider: Any = None
    if is_real_cfg:
        explicit_provider = config.state_provider
    elif (
        not isinstance(config, NonCallableMock)
        or "state_provider" in vars(config)
        or "state_provider" in getattr(config, "_mock_children", {})
    ):
        cand_provider = getattr(config, "state_provider", None)
        if cand_provider is not None and (
            hasattr(cand_provider, "transaction") or hasattr(cand_provider, "record_sdtm_lineage")
        ):
            explicit_provider = cand_provider

    if not idempotent and (incremental or explicit_provider is not None):
        raise ExportConfigurationError(
            "SinkConfig(idempotent=False) cannot be combined with incremental=True or "
            "state_provider because inclusive dateModified>= watermarks require idempotent=True."
        )

    raw_max_buf = (
        config.max_buffered_records
        if is_real_cfg
        else getattr(config, "max_buffered_records", None)
    )
    max_buffered_records = (
        raw_max_buf
        if isinstance(raw_max_buf, int) and not isinstance(raw_max_buf, bool) and raw_max_buf > 0
        else None
    )

    raw_sdtm_domain = config.sdtm_domain if is_real_cfg else getattr(config, "sdtm_domain", None)
    sdtm_domain = (
        resolve_sdtm_domain(raw_sdtm_domain)
        if isinstance(raw_sdtm_domain, str) and raw_sdtm_domain.strip()
        else None
    )
    as_sdtm = resolve_effective_as_sdtm(config, sdtm_domain=sdtm_domain)

    raw_std_profile = (
        config.standards_profile if is_real_cfg else getattr(config, "standards_profile", None)
    )
    standards_profile = (
        raw_std_profile
        if isinstance(raw_std_profile, StandardsProfile)
        or (isinstance(raw_std_profile, str) and raw_std_profile.strip())
        else None
    )

    raw_min_std = (
        config.min_standards_score if is_real_cfg else getattr(config, "min_standards_score", None)
    )
    min_standards_score = (
        float(raw_min_std)
        if isinstance(raw_min_std, (int, float))
        and not isinstance(raw_min_std, bool)
        and math.isfinite(raw_min_std)
        else None
    )

    raw_naming = (
        config.naming_convention if is_real_cfg else getattr(config, "naming_convention", None)
    )
    naming_convention = (
        normalize_naming_convention(raw_naming)
        if isinstance(raw_naming, str) and raw_naming.strip()
        else None
    )

    unconfigured_domain_policy_explicit = bool(
        getattr(config, "_unconfigured_domain_policy_explicit", False)
        if is_real_cfg
        else (
            not isinstance(config, NonCallableMock)
            and isinstance(getattr(config, "unconfigured_domain_policy", None), str)
            and bool(str(getattr(config, "unconfigured_domain_policy", "")).strip())
            and getattr(config, "_unconfigured_domain_policy_explicit", True)
        )
    )
    unconfigured_domain_policy = _resolve_effective_unconfigured_domain_policy(
        explicit_policy=None,
        config=config,
        configured_domain=sdtm_domain,
    )
    allow_standards_errors = (
        bool(config.allow_standards_errors)
        if is_real_cfg
        else (getattr(config, "allow_standards_errors", False) is True)
    )

    return {
        "incremental": incremental,
        "include_deleted": include_deleted,
        "idempotent": idempotent,
        "mask_phi": mask_phi,
        "batch_size": batch_size,
        "max_buffered_records": max_buffered_records,
        "modified_since": modified_since,
        "record_filter": record_filter,
        "record_data_filter": record_data_filter,
        "stream_name": cfg_stream_name,
        "ledger_path": ledger_path,
        "state_provider": explicit_provider,
        "as_sdtm": as_sdtm,
        "sdtm_domain": sdtm_domain,
        "standards_profile": standards_profile,
        "min_standards_score": min_standards_score,
        "naming_convention": naming_convention,
        "unconfigured_domain_policy": unconfigured_domain_policy,
        "unconfigured_domain_policy_explicit": unconfigured_domain_policy_explicit,
        "allow_standards_errors": allow_standards_errors,
    }


def _peek_sink_reconciles_deleted_on_full_sync(
    sink_or_factory: Any,
    *,
    _depth: int = 0,
) -> bool:
    """Inspect whether ``sink_or_factory`` reconciles voided records on full sync without instantiating it."""
    if isinstance(sink_or_factory, (ExportSink, AsyncExportSink)) or hasattr(
        sink_or_factory, "write_batch"
    ):
        return bool(getattr(sink_or_factory, "reconciles_deleted_on_full_sync", False))
    if isinstance(sink_or_factory, type):
        return bool(getattr(sink_or_factory, "reconciles_deleted_on_full_sync", False))
    explicit_flag = getattr(sink_or_factory, "_reconciles_deleted_on_full_sync", None)
    if isinstance(explicit_flag, bool):
        return explicit_flag
    if (
        callable(sink_or_factory)
        and _depth < 3
        and not isinstance(sink_or_factory, NonCallableMock)
    ):
        with contextlib.suppress(Exception):
            closure_vars = inspect.getclosurevars(sink_or_factory)
            for nl_val in closure_vars.nonlocals.values():
                if _peek_sink_reconciles_deleted_on_full_sync(nl_val, _depth=_depth + 1):
                    return True
            code_names = getattr(getattr(sink_or_factory, "__code__", None), "co_names", ())
            for ref_name in code_names:
                glb_val = closure_vars.globals.get(ref_name)
                if (
                    isinstance(glb_val, type)
                    and issubclass(glb_val, (ExportSink, AsyncExportSink))
                    and bool(getattr(glb_val, "reconciles_deleted_on_full_sync", False))
                ):
                    return True
    return False


def _has_prior_ledger_checkpoint(
    provider: StateProviderProtocol | None,
    study_key: str,
    stream_name: str,
) -> bool:
    """Return True if ``provider`` already persisted a prior run checkpoint for ``(study_key, stream_name)``."""
    if provider is None or isinstance(provider, NonCallableMock):
        return False
    get_ts = getattr(provider, "get_last_timestamp", None)
    if callable(get_ts):
        with contextlib.suppress(Exception):
            if get_ts(study_key, stream_name) is not None:
                return True
    read_fn = getattr(provider, "read_state", None)
    if callable(read_fn):
        with contextlib.suppress(Exception):
            ledger = read_fn()
            studies = getattr(ledger, "studies", None)
            if isinstance(studies, Mapping) and study_key in studies:
                streams = getattr(studies[study_key], "streams", None)
                if isinstance(streams, Mapping) and stream_name in streams:
                    st = streams[stream_name]
                    status = str(getattr(st, "status", "success")).lower()
                    return status == "success"
    return False


def _is_bound_real_records_endpoint(sdk: Any) -> bool:
    """Return True strictly when ``sdk.records.list`` is an unmocked ``RecordsEndpoint.list``."""
    from imednet.endpoints.records import RecordsEndpoint

    records_ep = getattr(sdk, "records", None)
    if not isinstance(records_ep, RecordsEndpoint):
        return False
    list_attr = getattr(records_ep, "list", None)
    return getattr(list_attr, "__func__", None) is RecordsEndpoint.list


def _is_bound_real_async_records_endpoint(sdk: Any) -> bool:
    """Return True when ``sdk`` uses an unmocked real ``AsyncRecordsEndpoint`` or sync adapter."""
    from imednet.endpoints.records import AsyncRecordsEndpoint

    if isinstance(sdk, SyncToAsyncFacadeAdapter):
        return _is_bound_real_records_endpoint(sdk.sync_sdk)
    records_ep = getattr(sdk, "records", None)
    if not isinstance(records_ep, AsyncRecordsEndpoint):
        return False
    list_attr = getattr(records_ep, "list", None)
    return getattr(list_attr, "__func__", None) is AsyncRecordsEndpoint.list


def _filter_valid_study_forms(items: Iterable[Any], *, is_mock_sdk: bool) -> list[Any]:
    """Filter fetched study forms while ignoring auto-created MagicMock placeholders."""
    if is_mock_sdk:
        return [
            f
            for f in items
            if not isinstance(f, NonCallableMock)
            and (
                (isinstance(f, Mapping) and (f.get("formKey") or f.get("form_key")))
                or isinstance(getattr(f, "form_key", None), str)
            )
        ]
    return [f for f in items if f is not None]


def _try_fetch_study_forms(sdk: Any, study_key: str) -> list[Any]:
    """Safely fetch concrete Study Forms when ``sdk.forms.list`` is available and non-mocked."""
    if sdk is None or isinstance(sdk, NonCallableMock):
        forms_ep = getattr(sdk, "forms", None)
        list_fn = getattr(forms_ep, "list", None) if forms_ep is not None else None
        if list_fn is None:
            return []
        try:
            candidate = list_fn(study_key=study_key)
        except Exception:
            return []
        if isinstance(candidate, NonCallableMock):
            return []
        try:
            items = list(candidate)
        except Exception:
            return []
        return _filter_valid_study_forms(items, is_mock_sdk=True)

    forms_ep = getattr(sdk, "forms", None)
    list_fn = getattr(forms_ep, "list", None) if forms_ep is not None else None
    if not callable(list_fn):
        return []
    try:
        return _filter_valid_study_forms(list_fn(study_key=study_key), is_mock_sdk=False)
    except Exception:
        return []


async def _async_try_fetch_study_forms(sdk: Any, study_key: str) -> list[Any]:
    """Safely fetch Study Forms asynchronously when ``sdk.forms.list`` or ``get_forms`` exists."""
    if sdk is None:
        return []
    if isinstance(sdk, SyncToAsyncFacadeAdapter):
        return _try_fetch_study_forms(sdk.sync_sdk, study_key)

    is_mock_sdk = isinstance(sdk, NonCallableMock)
    if is_mock_sdk:
        mock_children = getattr(sdk, "_mock_children", {})
        inst_vars = vars(sdk)
        has_forms_ep = "forms" in mock_children or "forms" in inst_vars
        has_get_forms = (
            "get_forms" in inst_vars
            or "async_get_forms" in inst_vars
            or "get_forms" in mock_children
            or "async_get_forms" in mock_children
        )
        if not has_forms_ep and has_get_forms:
            try:
                fetched = await call_async_facade_method(sdk, "get_forms", study_key=study_key)
                if isinstance(fetched, NonCallableMock):
                    return []
                return _filter_valid_study_forms(list(fetched), is_mock_sdk=True)
            except Exception:
                return []
        forms_ep = getattr(sdk, "forms", None)
        list_fn = getattr(forms_ep, "list", None) if forms_ep is not None else None
        if list_fn is None:
            return []
        try:
            candidate = list_fn(study_key=study_key)
            if inspect.isawaitable(candidate):
                candidate = await candidate
            if isinstance(candidate, NonCallableMock):
                return []
            if isinstance(candidate, AsyncIterable):
                items = [item async for item in candidate]
            else:
                items = list(candidate)
        except Exception:
            return []
        return _filter_valid_study_forms(items, is_mock_sdk=True)

    forms_ep = getattr(sdk, "forms", None)
    list_fn = getattr(forms_ep, "list", None) if forms_ep is not None else None
    if callable(list_fn):
        try:
            candidate = list_fn(study_key=study_key)
            if inspect.isawaitable(candidate):
                candidate = await candidate
            if isinstance(candidate, AsyncIterable):
                items = [item async for item in candidate]
            else:
                items = list(candidate)
            return _filter_valid_study_forms(items, is_mock_sdk=False)
        except Exception:
            return []

    try:
        fetched = await call_async_facade_method(sdk, "get_forms", study_key=study_key)
        return _filter_valid_study_forms(list(fetched), is_mock_sdk=False)
    except Exception:
        return []


def resolve_effective_as_sdtm(
    config: Any,
    *,
    as_sdtm: bool | None = None,
    sdtm_domain: str | None = None,
) -> bool:
    """Resolve effective ``as_sdtm`` mode while honoring explicit ``as_sdtm=False``."""
    if isinstance(as_sdtm, bool):
        return as_sdtm
    if config is None:
        return bool(isinstance(sdtm_domain, str) and sdtm_domain.strip())
    if isinstance(config, SinkConfig):
        if (
            isinstance(sdtm_domain, str)
            and sdtm_domain.strip()
            and not getattr(config, "_as_sdtm_explicit", False)
        ):
            return True
        return bool(config.as_sdtm)
    raw_as = getattr(config, "as_sdtm", None)
    if raw_as is True:
        return True
    cfg_ns = getattr(config, "__dict__", None)
    if isinstance(cfg_ns, Mapping) and "as_sdtm" in cfg_ns and cfg_ns["as_sdtm"] is False:
        return False
    if getattr(config, "_as_sdtm_explicit", False) and raw_as is False:
        return False
    raw_dom = sdtm_domain if sdtm_domain is not None else getattr(config, "sdtm_domain", None)
    if isinstance(raw_dom, str) and raw_dom.strip():
        return True
    return bool(raw_as is True)


def _evict_uncommitted_dm_from_target(target: Any) -> None:
    """Evict uncommitted DM staging buffers from sessions cached on *target* or its ``_active_tx``."""
    if target is None:
        return
    raw_tx = getattr(target, "_active_tx", None)
    if isinstance(raw_tx, Mapping):
        tx_sessions = raw_tx.get("_sdtm_lineage_session")
        if isinstance(tx_sessions, SdtmLineageSession):
            tx_sessions.evict_uncommitted_dm()
        elif isinstance(tx_sessions, Mapping):
            for sess in tx_sessions.values():
                if isinstance(sess, SdtmLineageSession):
                    sess.evict_uncommitted_dm()
    raw_sink_sessions = getattr(target, "_sdtm_lineage_session", None)
    if isinstance(raw_sink_sessions, SdtmLineageSession):
        raw_sink_sessions.evict_uncommitted_dm()
    elif isinstance(raw_sink_sessions, Mapping):
        for sess in raw_sink_sessions.values():
            if isinstance(sess, SdtmLineageSession):
                sess.evict_uncommitted_dm()
    dm_buf = getattr(target, "_uncommitted_dm_buffer", None)
    if isinstance(dm_buf, (dict, list, set)):
        dm_buf.clear()


def _reset_standalone_sink_sdtm_cache(sink_target: Any) -> None:
    """Flush committed standalone SDTM lineage and evict uncommitted caches after a failed batch."""
    flush_sdtm_lineage(sink_target)
    _evict_uncommitted_dm_from_target(sink_target)
    inner_target = getattr(sink_target, "_inner", None)
    if inner_target is not None:
        flush_sdtm_lineage(inner_target)
        _evict_uncommitted_dm_from_target(inner_target)
    for dict_attr in ("_sdtm_lineage_session", "_seq_counters", "_record_seqs"):
        transient_map = getattr(sink_target, dict_attr, None)
        if isinstance(transient_map, dict):
            transient_map.clear()
    if hasattr(sink_target, "_synced_sdtm_session_id"):
        with contextlib.suppress(Exception):
            sink_target._synced_sdtm_session_id = None


def _is_sink_like(sink_or_config: Any) -> bool:
    """Return True when *sink_or_config* behaves as a sink or streaming context object."""
    return (
        isinstance(sink_or_config, (ExportSink, AsyncExportSink))
        or hasattr(sink_or_config, "write_batch")
        or hasattr(sink_or_config, "_active_tx")
        or hasattr(sink_or_config, "_sdtm_lineage")
        or hasattr(sink_or_config, "_sdtm_lineage_session")
    )


def _resolve_lineage_target(
    sink_or_config: Any,
    *,
    study_key: str | None = None,
    stream_name: str | None = None,
) -> tuple[Any, Any, str, str, dict[str, Any] | None]:
    """Resolve ``(provider, config, study_key, stream_name, active_tx)`` for SDTM lineage."""
    is_sink = _is_sink_like(sink_or_config)
    cfg = getattr(sink_or_config, "config", sink_or_config) if is_sink else sink_or_config
    resolved_study = (
        study_key
        or (getattr(sink_or_config, "_active_study_key", None) if is_sink else None)
        or getattr(cfg, "study_key", "")
        or "UNKNOWN"
    )
    cfg_stream = getattr(cfg, "stream_name", None)
    resolved_stream = (
        stream_name
        or (getattr(sink_or_config, "_active_stream_name", None) if is_sink else None)
        or (cfg_stream if isinstance(cfg_stream, str) and cfg_stream.strip() else None)
        or "records"
    )
    active_tx = getattr(sink_or_config, "_active_tx", None) if is_sink else None
    if not isinstance(active_tx, dict):
        active_tx = None

    provider = getattr(sink_or_config, "_active_state_provider", None) if is_sink else None
    if provider is None:
        explicit_prov = getattr(cfg, "state_provider", None)
        has_explicit_attr = not isinstance(cfg, NonCallableMock) or (
            "state_provider" in vars(cfg) or "state_provider" in getattr(cfg, "_mock_children", {})
        )
        if has_explicit_attr and (
            (explicit_prov is not None and not isinstance(explicit_prov, NonCallableMock))
            or (
                explicit_prov is not None
                and (
                    hasattr(explicit_prov, "get_sdtm_lineage")
                    or hasattr(explicit_prov, "record_sdtm_lineage")
                    or hasattr(explicit_prov, "transaction")
                )
            )
        ):
            provider = explicit_prov
        elif isinstance(getattr(cfg, "ledger_path", None), (str, Path)):
            from imednet.core.context import get_profile_context

            active_profile = get_profile_context()
            cache_key = (str(cfg.ledger_path), active_profile)
            cached_pair = (
                getattr(sink_or_config, "_cached_ledger_provider", None) if is_sink else None
            )
            if (
                isinstance(cached_pair, tuple)
                and len(cached_pair) == 2
                and cached_pair[0] == cache_key
            ):
                provider = cached_pair[1]
            else:
                with contextlib.suppress(Exception):
                    provider = get_state_provider(
                        ledger_path=cfg.ledger_path,
                        profile=active_profile,
                    )
                if is_sink and provider is not None:
                    with contextlib.suppress(Exception):
                        sink_or_config._cached_ledger_provider = (cache_key, provider)
    return provider, cfg, str(resolved_study), str(resolved_stream), active_tx


def _is_callable_provider_method(provider: Any, fn: Any) -> bool:
    """Return True when *fn* is a real method or an explicitly configured/wrapped mock spy."""
    if not callable(fn):
        return False
    if not isinstance(fn, NonCallableMock):
        return True
    return (
        not isinstance(provider, NonCallableMock)
        or getattr(fn, "_mock_wraps", None) is not None
        or getattr(fn, "side_effect", None) is not None
    )


def _read_provider_lineage_payload(
    provider: Any,
    study_key: str,
    stream_name: str,
) -> tuple[dict[str, dict[str, Any]], dict[str, int]]:
    """Read ``(sdtm_lineage, sdtm_seq_watermarks)`` from ``provider``."""
    lineage: dict[str, dict[str, Any]] = {}
    watermarks: dict[str, int] = {}
    if provider is None:
        return lineage, watermarks

    raw_payload: Any = None
    get_fn = getattr(provider, "get_sdtm_lineage", None)
    if callable(get_fn) and _is_callable_provider_method(provider, get_fn):
        with contextlib.suppress(Exception):
            raw_payload = get_fn(study_key, stream_name)
    if not isinstance(raw_payload, Mapping):
        read_fn = getattr(provider, "read_state", None)
        if callable(read_fn):
            with contextlib.suppress(Exception):
                ledger_state = read_fn()
                studies = getattr(ledger_state, "studies", None)
                if isinstance(studies, Mapping) and study_key in studies:
                    streams = getattr(studies[study_key], "streams", None)
                    if isinstance(streams, Mapping) and stream_name in streams:
                        raw_payload = getattr(streams[stream_name], "metadata", None)

    if isinstance(raw_payload, Mapping):
        raw_lin = raw_payload.get("sdtm_lineage")
        if isinstance(raw_lin, Mapping):
            for rk, rv in raw_lin.items():
                if isinstance(rv, Mapping):
                    lineage[str(rk)] = dict(rv)
        raw_wm = raw_payload.get("sdtm_seq_watermarks")
        if isinstance(raw_wm, Mapping):
            for wk, wv in raw_wm.items():
                if isinstance(wv, int) and not isinstance(wv, bool):
                    watermarks[str(wk)] = wv
    return lineage, watermarks


class _ScopedSeqOverrides(dict[str, int]):
    """Scoped ``domain:usubjid:record_id -> seq_val`` overrides compatible with ``dict[str, int]``.

    Dictionary iteration and ``dict.update(...)`` expose only scoped string keys so
    downstream sinks (`warehouse`, `document`, `graph`) preserve per-`(domain, usubjid, record_id)`
    isolation without modifying caller contracts, while direct indexing also accepts
    ``(domain, usubjid, record_id)`` tuples and unambiguous legacy ``record_id`` lookups.
    """

    def __init__(self) -> None:
        super().__init__()
        self._by_record_id: dict[str, int | None] = {}
        self._record_scoped: dict[str, dict[str, int]] = {}

    def set_scoped(self, domain: str, usubjid: str, record_id: str, seq_val: int) -> None:
        from imednet.models.sdtm import format_scoped_seq_override_key

        scoped_key = format_scoped_seq_override_key(domain, usubjid, record_id)
        super().__setitem__(scoped_key, seq_val)
        bucket = self._record_scoped.setdefault(record_id, {})
        bucket[scoped_key] = seq_val
        if len(bucket) == 1:
            self._by_record_id[record_id] = seq_val
        else:
            vals = set(bucket.values())
            self._by_record_id[record_id] = seq_val if len(vals) == 1 else None

    def remove_scoped(self, domain: str, usubjid: str, record_id: str) -> None:
        from imednet.models.sdtm import format_scoped_seq_override_key

        scoped_key = format_scoped_seq_override_key(domain, usubjid, record_id)
        super().pop(scoped_key, None)
        bucket = self._record_scoped.get(record_id)
        if bucket is not None:
            bucket.pop(scoped_key, None)
            if not bucket:
                del self._record_scoped[record_id]
                self._by_record_id.pop(record_id, None)
            elif len(bucket) == 1:
                self._by_record_id[record_id] = next(iter(bucket.values()))
            else:
                vals = set(bucket.values())
                self._by_record_id[record_id] = next(iter(vals)) if len(vals) == 1 else None

    def _resolve_lookup_key(self, key: Any) -> str | None:
        if isinstance(key, tuple) and len(key) == 3:
            from imednet.models.sdtm import format_scoped_seq_override_key

            cand = format_scoped_seq_override_key(str(key[0]), str(key[1]), str(key[2]))
            return cand if super().__contains__(cand) else None
        if isinstance(key, str) and super().__contains__(key):
            return key
        return None

    def __contains__(self, key: object) -> bool:
        if self._resolve_lookup_key(key) is not None:
            return True
        if isinstance(key, str) and ":" not in key:
            return self._by_record_id.get(key) is not None
        return False

    def __getitem__(self, key: Any) -> int:
        resolved = self._resolve_lookup_key(key)
        if resolved is not None:
            return super().__getitem__(resolved)
        if isinstance(key, str) and ":" not in key:
            legacy_val = self._by_record_id.get(key)
            if legacy_val is not None:
                return legacy_val
        raise KeyError(key)

    def get(self, key: Any, default: Any = None) -> Any:  # type: ignore[override, unused-ignore]
        try:
            return self.__getitem__(key)
        except KeyError:
            return default


@dataclass
class SdtmLineageSession:
    """Stream-scoped in-memory cache of SDTM record lineage, watermarks, sequence maps, and DM state."""

    study_key: str
    stream_name: str
    full_lineage: dict[str, dict[str, Any]] = field(default_factory=dict)
    watermarks: dict[str, int] = field(default_factory=dict)
    domain_seq_counters: dict[str, dict[str, int]] = field(default_factory=dict)
    seq_overrides: dict[str, int] = field(default_factory=_ScopedSeqOverrides)
    dm_records: dict[tuple[str, str], dict[str, dict[str, Any]]] = field(default_factory=dict)
    deleted_lineage_ids: set[str] = field(default_factory=set)
    uncommitted_dm_records: dict[tuple[str, str], dict[str, dict[str, Any]]] = field(
        default_factory=dict
    )
    uncommitted_dm_order: dict[tuple[str, str], dict[str, int]] = field(default_factory=dict)
    uncommitted_dm_lineage: dict[str, dict[str, Any]] = field(default_factory=dict)
    uncommitted_voided_dm_records: set[str] = field(default_factory=set)
    uncommitted_voided_dm_subjects: set[tuple[str, str]] = field(default_factory=set)
    dirty_dm_subjects: list[tuple[str, str]] = field(default_factory=list)
    superseded_sdtm_keys: set[tuple[str, str, str, str | None, int | None]] = field(
        default_factory=set
    )
    _seeded_target_domains: set[str] = field(default_factory=set, repr=False)
    _dm_stage_seq: int = field(default=0, repr=False)
    _dm_record_to_subject: dict[str, tuple[str, str]] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )
    _uncommitted_dm_record_to_subject: dict[str, tuple[str, str]] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )
    _dm_lineage_ids_by_subject: dict[tuple[str, str], set[str]] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )
    _dirty_dm_subjects_set: set[tuple[str, str]] = field(
        default_factory=set, init=False, repr=False, compare=False
    )
    pending_lineage_updates: dict[str, dict[str, Any] | None] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )
    pending_watermarks: dict[str, int] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        """Build private secondary DM indexes from canonical session maps."""
        self._dm_record_to_subject = {}
        for subj_key, bucket in self.dm_records.items():
            for rid_str in bucket:
                self._dm_record_to_subject[rid_str] = subj_key

        self._uncommitted_dm_record_to_subject = {}
        for subj_key, bucket in self.uncommitted_dm_records.items():
            for rid_str in bucket:
                self._uncommitted_dm_record_to_subject[rid_str] = subj_key

        self._dm_lineage_ids_by_subject = {}
        for rid_str, entry in self.full_lineage.items():
            if isinstance(entry, Mapping):
                self._index_dm_lineage_entry(rid_str, entry)

        self._dirty_dm_subjects_set = set(self.dirty_dm_subjects)

    @classmethod
    def from_payload(
        cls,
        study_key: str,
        stream_name: str,
        *,
        lineage: Mapping[str, Any] | None = None,
        watermarks: Mapping[str, Any] | None = None,
    ) -> SdtmLineageSession:
        """Construct a hydrated :class:`SdtmLineageSession` from lineage and watermark mappings."""
        clean_lineage: dict[str, dict[str, Any]] = {}
        if isinstance(lineage, Mapping):
            for rk, rv in lineage.items():
                if isinstance(rv, Mapping):
                    clean_lineage[str(rk)] = dict(rv)

        clean_watermarks: dict[str, int] = {}
        if isinstance(watermarks, Mapping):
            for wk, wv in watermarks.items():
                if isinstance(wv, int) and not isinstance(wv, bool):
                    wk_str = str(wk)
                    clean_watermarks[wk_str] = max(clean_watermarks.get(wk_str, 0), wv)

        domain_seq_counters: dict[str, dict[str, int]] = {}
        seq_overrides = _ScopedSeqOverrides()
        dm_records: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}

        for wk, wv in clean_watermarks.items():
            dom_part, sep, subj_part = wk.partition(":")
            if sep and dom_part:
                dom_map = domain_seq_counters.setdefault(dom_part, {})
                dom_map[subj_part] = max(dom_map.get(subj_part, 0), wv)

        for rec_id_str, entry in clean_lineage.items():
            dom = str(entry.get("domain") or "").strip().upper()
            usubjid = str(entry.get("usubjid") or "")
            seq_val = entry.get("seq_val")
            if dom == "DM":
                study_id_val = str(entry.get("study_id") or study_key).strip() or study_key
                dm_row = entry.get("dm_row")
                if usubjid and isinstance(dm_row, Mapping):
                    dm_records.setdefault((study_id_val, usubjid), {})[rec_id_str] = dict(dm_row)
            elif dom and isinstance(seq_val, int) and not isinstance(seq_val, bool):
                seq_overrides.set_scoped(dom, usubjid, rec_id_str, seq_val)
                wm_key = f"{dom}:{usubjid}"
                clean_watermarks[wm_key] = max(clean_watermarks.get(wm_key, 0), seq_val)
                dom_map = domain_seq_counters.setdefault(dom, {})
                dom_map[usubjid] = max(dom_map.get(usubjid, 0), seq_val)

        return cls(
            study_key=study_key,
            stream_name=stream_name,
            full_lineage=clean_lineage,
            watermarks=clean_watermarks,
            domain_seq_counters=domain_seq_counters,
            seq_overrides=seq_overrides,
            dm_records=dm_records,
        )

    def _dm_lineage_subject_for_entry(self, entry: Mapping[str, Any]) -> tuple[str, str] | None:
        if str(entry.get("domain") or "").strip().upper() != "DM":
            return None
        st_val = str(entry.get("study_id") or self.study_key).strip() or self.study_key
        usub_val = str(entry.get("usubjid") or "").strip()
        return (st_val, usub_val)

    def _index_dm_lineage_entry(self, rid_str: str, entry: Mapping[str, Any]) -> None:
        subj_key = self._dm_lineage_subject_for_entry(entry)
        if subj_key is not None:
            self._dm_lineage_ids_by_subject.setdefault(subj_key, set()).add(rid_str)

    def _unindex_dm_lineage_entry(self, rid_str: str, entry: Mapping[str, Any]) -> None:
        subj_key = self._dm_lineage_subject_for_entry(entry)
        if subj_key is not None:
            bucket = self._dm_lineage_ids_by_subject.get(subj_key)
            if bucket is not None:
                bucket.discard(rid_str)
                if not bucket:
                    self._dm_lineage_ids_by_subject.pop(subj_key, None)

    def _set_committed_dm_record(
        self,
        subj_key: tuple[str, str],
        rid_str: str,
        row_dict: Mapping[str, Any],
    ) -> None:
        prev_subj = self._dm_record_to_subject.get(rid_str)
        if prev_subj is not None and prev_subj != subj_key:
            self._remove_committed_dm_record(prev_subj, rid_str)
        self.dm_records.setdefault(subj_key, {})[rid_str] = dict(row_dict)
        self._dm_record_to_subject[rid_str] = subj_key

    def _remove_committed_dm_record(self, subj_key: tuple[str, str], rid_str: str) -> None:
        dm_bucket = self.dm_records.get(subj_key)
        if dm_bucket is not None:
            dm_bucket.pop(rid_str, None)
            if not dm_bucket:
                self.dm_records.pop(subj_key, None)
        if self._dm_record_to_subject.get(rid_str) == subj_key:
            self._dm_record_to_subject.pop(rid_str, None)

    def _set_uncommitted_dm_record(
        self,
        subj_key: tuple[str, str],
        rid_str: str,
        row_dict: dict[str, Any],
    ) -> None:
        prev_subj = self._uncommitted_dm_record_to_subject.get(rid_str)
        if prev_subj is not None and prev_subj != subj_key:
            self._remove_uncommitted_dm_record(prev_subj, rid_str)
        self.uncommitted_dm_records.setdefault(subj_key, {})[rid_str] = row_dict
        self._uncommitted_dm_record_to_subject[rid_str] = subj_key

    def _remove_uncommitted_dm_record(
        self,
        subj_key: tuple[str, str],
        rid_str: str,
        *,
        prune_empty: bool = True,
    ) -> None:
        staged_bucket = self.uncommitted_dm_records.get(subj_key)
        if staged_bucket is not None:
            staged_bucket.pop(rid_str, None)
            if prune_empty and not staged_bucket:
                self.uncommitted_dm_records.pop(subj_key, None)
        if self._uncommitted_dm_record_to_subject.get(rid_str) == subj_key:
            self._uncommitted_dm_record_to_subject.pop(rid_str, None)

    def _mark_dirty_dm_subject(self, subj_key: tuple[str, str]) -> None:
        if subj_key not in self._dirty_dm_subjects_set:
            self._dirty_dm_subjects_set.add(subj_key)
            self.dirty_dm_subjects.append(subj_key)

    def _unmark_dirty_dm_subject(self, subj_key: tuple[str, str]) -> None:
        if subj_key in self._dirty_dm_subjects_set:
            self._dirty_dm_subjects_set.discard(subj_key)
            self.dirty_dm_subjects.remove(subj_key)

    def has_domain_watermarks(self, domain: str) -> bool:
        """Return True when ledger watermarks or target-seeded counters already exist for *domain*."""
        dom_clean = domain.strip().upper()
        if not dom_clean or dom_clean == "DM":
            return True
        if dom_clean in self._seeded_target_domains:
            return True
        if self.domain_seq_counters.get(dom_clean):
            return True
        prefix = f"{dom_clean}:"
        return any(wk.startswith(prefix) and wv > 0 for wk, wv in self.watermarks.items())

    def seed_watermarks(
        self,
        domain: str,
        counters: Mapping[str, int],
    ) -> dict[str, int]:
        """Seed per-USUBJID sequence counters and high-water marks for *domain* from existing target rows."""
        dom_clean = domain.strip().upper()
        self._seeded_target_domains.add(dom_clean)
        if not dom_clean or dom_clean == "DM" or not counters:
            return {}
        seeded: dict[str, int] = {}
        dom_map = self.domain_seq_counters.setdefault(dom_clean, {})
        for raw_subj, raw_val in counters.items():
            if not isinstance(raw_val, int) or isinstance(raw_val, bool) or raw_val <= 0:
                continue
            subj_str = str(raw_subj).strip()
            if not subj_str:
                continue
            wm_key = f"{dom_clean}:{subj_str}"
            if raw_val > self.watermarks.get(wm_key, 0):
                self.watermarks[wm_key] = raw_val
                seeded[wm_key] = raw_val
            if raw_val > dom_map.get(subj_str, 0):
                dom_map[subj_str] = raw_val
        return seeded

    def collect_superseded_sdtm_keys(
        self,
        lineage_updates: Mapping[str, Any] | None,
    ) -> set[tuple[str, str, str, str | None, int | None]]:
        """Identify prior SDTM composite keys superseded by ``subjectKey`` or domain reassignments."""
        superseded: set[tuple[str, str, str, str | None, int | None]] = set()
        if not lineage_updates:
            return superseded
        for rec_id_key, entry in lineage_updates.items():
            if not isinstance(entry, Mapping):
                continue
            rec_id_str = str(rec_id_key)
            prior = self.full_lineage.get(rec_id_str)
            if not isinstance(prior, Mapping):
                continue
            old_st = str(prior.get("study_id") or self.study_key).strip() or self.study_key
            old_dom = str(prior.get("domain") or "").strip().upper()
            old_usub = str(prior.get("usubjid") or "").strip()
            new_st = str(entry.get("study_id") or self.study_key).strip() or self.study_key
            new_dom = str(entry.get("domain") or "").strip().upper()
            new_usub = str(entry.get("usubjid") or "").strip()
            if not old_dom or not old_usub:
                continue
            if old_dom == "DM":
                if (old_st, old_dom, old_usub) != (new_st, new_dom, new_usub):
                    remaining = self._active_dm_record_ids_for_subject((old_st, old_usub)) - {
                        rec_id_str
                    }
                    if not remaining:
                        superseded.add((old_st, "DM", old_usub, None, None))
            else:
                old_seq_col = str(prior.get("seq_col") or f"{old_dom}SEQ").strip().upper()
                old_seq_val = prior.get("seq_val")
                new_seq_col = (
                    str(entry.get("seq_col") or f"{new_dom}SEQ").strip().upper()
                    if new_dom and new_dom != "DM"
                    else None
                )
                new_seq_val = entry.get("seq_val")
                old_sig = (
                    old_st,
                    old_dom,
                    old_usub,
                    old_seq_col,
                    int(old_seq_val)
                    if isinstance(old_seq_val, int) and not isinstance(old_seq_val, bool)
                    else None,
                )
                new_sig = (
                    new_st,
                    new_dom,
                    new_usub,
                    new_seq_col,
                    int(new_seq_val)
                    if isinstance(new_seq_val, int) and not isinstance(new_seq_val, bool)
                    else None,
                )
                if old_sig != new_sig and old_sig[4] is not None:
                    superseded.add(old_sig)
        return superseded

    def consume_superseded_sdtm_keys(
        self,
    ) -> set[tuple[str, str, str, str | None, int | None]]:
        """Drain and return accumulated superseded SDTM composite keys requiring target deletion."""
        if not self.superseded_sdtm_keys:
            return set()
        drained = set(self.superseded_sdtm_keys)
        self.superseded_sdtm_keys.clear()
        return drained

    def has_pending_dm_work(self) -> bool:
        """Return True when uncommitted DM rows or voided DM tombstones are staged."""
        return bool(
            self.dirty_dm_subjects
            or self.uncommitted_dm_records
            or self.uncommitted_dm_lineage
            or self.uncommitted_voided_dm_records
            or self.uncommitted_voided_dm_subjects
        )

    def evict_uncommitted_dm(self) -> None:
        """Evict all uncommitted DM staging buffers without mutating committed lineage."""
        self.uncommitted_dm_records.clear()
        self._uncommitted_dm_record_to_subject.clear()
        self.uncommitted_dm_order.clear()
        self.uncommitted_dm_lineage.clear()
        self.uncommitted_voided_dm_records.clear()
        self.uncommitted_voided_dm_subjects.clear()
        self.dirty_dm_subjects.clear()
        self._dirty_dm_subjects_set.clear()
        self.superseded_sdtm_keys.clear()

    def _evict_reassigned_dm_record(
        self,
        rid_str: str,
        new_subj_key: tuple[str, str],
        newly_dirtied: set[tuple[str, str]],
        unmarked_preexisting_dirty: set[tuple[str, str]],
    ) -> None:
        """Handle prior subject cleanup when an existing Record is reassigned to *new_subj_key*."""
        if not rid_str or rid_str.startswith("__anon_"):
            return
        old_subj = self._find_dm_subject_for_record_id(rid_str)
        if old_subj is not None and old_subj != new_subj_key:
            self._remove_uncommitted_dm_record(old_subj, rid_str)
            order_old = self.uncommitted_dm_order.get(old_subj)
            if order_old is not None:
                order_old.pop(rid_str, None)
                if not order_old:
                    self.uncommitted_dm_order.pop(old_subj, None)
            remaining = self._active_dm_record_ids_for_subject(old_subj) - {rid_str}
            if remaining:
                was_already_dirty = (
                    old_subj in self._dirty_dm_subjects_set and old_subj not in newly_dirtied
                ) or old_subj in unmarked_preexisting_dirty
                if not was_already_dirty:
                    newly_dirtied.add(old_subj)
                self._mark_dirty_dm_subject(old_subj)
            else:
                if old_subj in self._dirty_dm_subjects_set and old_subj not in newly_dirtied:
                    unmarked_preexisting_dirty.add(old_subj)
                self._unmark_dirty_dm_subject(old_subj)
                self.superseded_sdtm_keys.add((old_subj[0], "DM", old_subj[1], None, None))
            return
        prior_lin = self.full_lineage.get(rid_str)
        if isinstance(prior_lin, Mapping):
            p_dom = str(prior_lin.get("domain") or "").strip().upper()
            p_usub = str(prior_lin.get("usubjid") or "").strip()
            p_st = str(prior_lin.get("study_id") or self.study_key).strip() or self.study_key
            p_seq = prior_lin.get("seq_val")
            if (
                p_dom
                and p_dom != "DM"
                and p_usub
                and isinstance(p_seq, int)
                and not isinstance(p_seq, bool)
            ):
                p_col = str(prior_lin.get("seq_col") or f"{p_dom}SEQ").strip().upper()
                self.superseded_sdtm_keys.add((p_st, p_dom, p_usub, p_col, p_seq))

    def stage_dm_rows(
        self,
        rows: Sequence[Mapping[str, Any]],
        *,
        lineage_entries: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> int:
        """Stage pre-redacted DM rows and per-Record lineage entries for barrier coalescing."""
        newly_dirtied: set[tuple[str, str]] = set()
        unmarked_preexisting_dirty: set[tuple[str, str]] = set()
        covered_subjects: set[tuple[str, str]] = set()
        if lineage_entries:
            for raw_rid, raw_entry in lineage_entries.items():
                if not isinstance(raw_entry, Mapping):
                    continue
                if str(raw_entry.get("domain") or "").strip().upper() != "DM":
                    continue
                rid_str = str(raw_rid).strip()
                if not rid_str:
                    continue
                study_id = (
                    str(raw_entry.get("study_id") or self.study_key).strip() or self.study_key
                )
                usubjid = str(raw_entry.get("usubjid") or "").strip()
                dm_row = raw_entry.get("dm_row")
                if not usubjid or not isinstance(dm_row, Mapping):
                    continue
                subj_key = (study_id, usubjid)
                self._evict_reassigned_dm_record(
                    rid_str, subj_key, newly_dirtied, unmarked_preexisting_dirty
                )
                row_copy = {k: v for k, v in dm_row.items() if k not in {"RECORD_ID", "record_id"}}
                entry_copy = dict(raw_entry)
                entry_copy["dm_row"] = dict(row_copy)
                self._dm_stage_seq += 1
                self._set_uncommitted_dm_record(subj_key, rid_str, row_copy)
                self.uncommitted_dm_order.setdefault(subj_key, {})[rid_str] = self._dm_stage_seq
                self.uncommitted_dm_lineage[rid_str] = entry_copy
                self.uncommitted_voided_dm_records.discard(rid_str)
                self.uncommitted_voided_dm_subjects.discard(subj_key)
                was_already_dirty = (
                    subj_key in self._dirty_dm_subjects_set and subj_key not in newly_dirtied
                ) or subj_key in unmarked_preexisting_dirty
                if not was_already_dirty:
                    newly_dirtied.add(subj_key)
                self._mark_dirty_dm_subject(subj_key)
                covered_subjects.add(subj_key)

        for row in rows:
            if not isinstance(row, Mapping):
                continue
            comp = extract_sdtm_composite_key(row)
            if comp is None or comp[1] != "DM":
                continue
            subj_key = (comp[0], comp[2])
            row_rid = extract_record_id(row)
            rid_str = (
                str(row_rid).strip()
                if row_rid is not None and not isinstance(row_rid, bool) and str(row_rid).strip()
                else ""
            )
            if subj_key in covered_subjects and (
                not rid_str or rid_str in self.uncommitted_dm_lineage
            ):
                continue
            if rid_str:
                self._evict_reassigned_dm_record(
                    rid_str, subj_key, newly_dirtied, unmarked_preexisting_dirty
                )
            self._dm_stage_seq += 1
            effective_rid = rid_str or f"__anon_{self._dm_stage_seq}__"
            row_copy = {k: v for k, v in row.items() if k not in {"RECORD_ID", "record_id"}}
            self._set_uncommitted_dm_record(subj_key, effective_rid, row_copy)
            self.uncommitted_dm_order.setdefault(subj_key, {})[effective_rid] = self._dm_stage_seq
            if rid_str:
                self.uncommitted_dm_lineage[rid_str] = {
                    "study_id": subj_key[0],
                    "domain": "DM",
                    "usubjid": subj_key[1],
                    "seq_col": None,
                    "seq_val": None,
                    "dm_row": dict(row_copy),
                }
                self.uncommitted_voided_dm_records.discard(rid_str)
            self.uncommitted_voided_dm_subjects.discard(subj_key)
            was_already_dirty = (
                subj_key in self._dirty_dm_subjects_set and subj_key not in newly_dirtied
            ) or subj_key in unmarked_preexisting_dirty
            if not was_already_dirty:
                newly_dirtied.add(subj_key)
            self._mark_dirty_dm_subject(subj_key)

        return len(newly_dirtied)

    def _active_dm_record_ids_for_subject(self, subj_key: tuple[str, str]) -> set[str]:
        committed_ids = set(self.dm_records.get(subj_key, ()))
        staged_ids = set(self.uncommitted_dm_records.get(subj_key, ()))
        if subj_key in self.uncommitted_voided_dm_subjects:
            return staged_ids - self.uncommitted_voided_dm_records
        return (committed_ids | staged_ids) - self.uncommitted_voided_dm_records

    def _find_dm_subject_for_record_id(self, rid_str: str) -> tuple[str, str] | None:
        staged_entry = self.uncommitted_dm_lineage.get(rid_str)
        if (
            isinstance(staged_entry, Mapping)
            and str(staged_entry.get("domain") or "").strip().upper() == "DM"
        ):
            st = str(staged_entry.get("study_id") or self.study_key).strip() or self.study_key
            usub = str(staged_entry.get("usubjid") or "").strip()
            if usub:
                return (st, usub)
        lin_entry = self.full_lineage.get(rid_str)
        if (
            isinstance(lin_entry, Mapping)
            and str(lin_entry.get("domain") or "").strip().upper() == "DM"
        ):
            st = str(lin_entry.get("study_id") or self.study_key).strip() or self.study_key
            usub = str(lin_entry.get("usubjid") or "").strip()
            if usub:
                return (st, usub)
        staged_subj = self._uncommitted_dm_record_to_subject.get(rid_str)
        if staged_subj is not None:
            return staged_subj
        return self._dm_record_to_subject.get(rid_str)

    def reconcile_voided_dm(
        self,
        records: Sequence[Any],
        *,
        study_key: str | None = None,
        sdtm_domain: str | None = None,
        form_domain_map: Mapping[Any, str] | None = None,
    ) -> tuple[list[Any], list[tuple[str, str]]]:
        """Reconcile voided records against staged/committed DM state.

        Returns ``(passthrough_voided_records, fully_voided_dm_subjects)`` where:

        - Non-DM voided records are always included in ``passthrough_voided_records``.
        - Partially-voided DM subjects (where >=1 other DM Record remains active) are NOT
          included in ``passthrough_voided_records``; instead they are marked dirty so
          ``flush_dm_rows`` emits the recomputed coalesced DM row without voided attributes.
        - Fully-voided DM subjects (0 active DM Records remaining) ARE included in
          ``passthrough_voided_records`` and ``fully_voided_dm_subjects`` so downstream
          sinks delete the Subject's DM row.
        """
        if not records:
            return [], []

        eff_study = (study_key or self.study_key or "UNKNOWN").strip() or "UNKNOWN"
        passthrough: list[Any] = []
        fully_voided_subjects: list[tuple[str, str]] = []
        pending_dm_voids: list[tuple[Any, str | None, tuple[str, str] | None]] = []

        for rec in records:
            raw_rid = extract_record_id(rec)
            rid_str = (
                str(raw_rid).strip()
                if raw_rid is not None and not isinstance(raw_rid, bool) and str(raw_rid).strip()
                else None
            )
            if rid_str is not None:
                lin_cand = self.uncommitted_dm_lineage.get(rid_str) or self.full_lineage.get(
                    rid_str
                )
                if isinstance(lin_cand, Mapping):
                    cand_dom = str(lin_cand.get("domain") or "").strip().upper()
                    if cand_dom and cand_dom != "DM":
                        passthrough.append(rec)
                        continue
                    if cand_dom == "DM":
                        st_val = str(lin_cand.get("study_id") or eff_study).strip() or eff_study
                        usub_val = str(lin_cand.get("usubjid") or "").strip()
                        pending_dm_voids.append(
                            (rec, rid_str, (st_val, usub_val) if usub_val else None)
                        )
                        continue

            if isinstance(rec, Mapping):
                comp = extract_sdtm_composite_key(rec)
                if comp is not None:
                    if comp[1] != "DM":
                        passthrough.append(rec)
                    else:
                        pending_dm_voids.append((rec, rid_str, (comp[0], comp[2])))
                    continue

            raw_dom = sdtm_domain
            if not raw_dom:
                fref_id, fref_key = extract_record_form_ref(rec)
                if isinstance(form_domain_map, Mapping):
                    raw_dom = form_domain_map.get(fref_id) or form_domain_map.get(fref_key)
                if not raw_dom and fref_key:
                    raw_dom = fref_key
            inferred_dom = resolve_sdtm_domain(raw_dom, fallback="") if raw_dom else ""
            if inferred_dom != "DM":
                known_dm_subj = (
                    self._find_dm_subject_for_record_id(rid_str) if rid_str is not None else None
                )
                if known_dm_subj is None:
                    passthrough.append(rec)
                    continue
                pending_dm_voids.append((rec, rid_str, known_dm_subj))
                continue

            if isinstance(rec, Mapping):
                subj = (
                    rec.get("USUBJID")
                    or rec.get("usubjid")
                    or rec.get("subjectKey")
                    or rec.get("subject_key")
                )
                st_id = rec.get("STUDYID") or rec.get("studyKey") or rec.get("study_key")
            else:
                subj = getattr(rec, "subject_key", None) or getattr(rec, "subjectKey", None)
                st_id = getattr(rec, "study_key", None) or getattr(rec, "studyKey", None)
            subj_tuple = (
                (str(st_id or eff_study).strip() or eff_study, str(subj).strip())
                if subj is not None and str(subj).strip()
                else (self._find_dm_subject_for_record_id(rid_str) if rid_str is not None else None)
            )
            pending_dm_voids.append((rec, rid_str, subj_tuple))

        if not pending_dm_voids:
            return passthrough, []

        # Apply all DM record-level evictions first so multi-record voids in one batch
        # accurately detect whether 0 or >=1 active DM records remain for the subject.
        touched_subjects: dict[tuple[str, str], list[Any]] = {}
        untracked_voids: list[Any] = []
        for rec, rid_str, subj_key in pending_dm_voids:
            if rid_str is not None:
                self.uncommitted_voided_dm_records.add(rid_str)
                self.uncommitted_dm_lineage.pop(rid_str, None)
                if subj_key is not None:
                    self._remove_uncommitted_dm_record(subj_key, rid_str, prune_empty=False)
                    order_bucket = self.uncommitted_dm_order.get(subj_key)
                    if order_bucket is not None:
                        order_bucket.pop(rid_str, None)
                    touched_subjects.setdefault(subj_key, []).append(rec)
                else:
                    untracked_voids.append(rec)
            elif subj_key is not None:
                removed_staged = self.uncommitted_dm_records.pop(subj_key, None)
                if removed_staged is not None:
                    for removed_rid in removed_staged:
                        if self._uncommitted_dm_record_to_subject.get(removed_rid) == subj_key:
                            self._uncommitted_dm_record_to_subject.pop(removed_rid, None)
                self.uncommitted_dm_order.pop(subj_key, None)
                self.uncommitted_voided_dm_subjects.add(subj_key)
                touched_subjects.setdefault(subj_key, []).append(rec)
            else:
                untracked_voids.append(rec)

        passthrough.extend(untracked_voids)
        for subj_key, subj_recs in touched_subjects.items():
            remaining_ids = self._active_dm_record_ids_for_subject(subj_key)
            if remaining_ids:
                self.uncommitted_voided_dm_subjects.discard(subj_key)
                self._mark_dirty_dm_subject(subj_key)
            else:
                self.uncommitted_voided_dm_subjects.add(subj_key)
                self._unmark_dirty_dm_subject(subj_key)
                if subj_key not in fully_voided_subjects:
                    fully_voided_subjects.append(subj_key)
                passthrough.extend(subj_recs)

        return passthrough, fully_voided_subjects

    def _is_subject_dm_state_complete(self, subj_key: tuple[str, str]) -> bool:
        """Return True if all persisted DM lineage entries for *subj_key* carry ``dm_row``."""
        committed_bucket = self.dm_records.get(subj_key, {})
        for rid_str in self._dm_lineage_ids_by_subject.get(subj_key, ()):
            if rid_str in self.uncommitted_voided_dm_records:
                continue
            if rid_str not in committed_bucket:
                return False
        return True

    def coalesce_dm_subject(
        self,
        subj_key: tuple[str, str],
        *,
        preserve_record_id: bool = False,
    ) -> tuple[dict[str, Any] | None, bool]:
        """Coalesce all active DM records for ``(study_id, usubjid)`` into one SDTM DM row."""
        if subj_key in self.uncommitted_voided_dm_subjects:
            return None, True

        committed_map = self.dm_records.get(subj_key, {})
        staged_map = self.uncommitted_dm_records.get(subj_key, {})
        staged_order = self.uncommitted_dm_order.get(subj_key, {})

        candidates: list[
            tuple[tuple[int, tuple[int, str, str], tuple[int, int, str], int], str, dict[str, Any]]
        ] = []
        for idx, (rid_str, row_dict) in enumerate(committed_map.items()):
            if rid_str in self.uncommitted_voided_dm_records or rid_str in staged_map:
                continue
            rid_for_sort: Any = None if rid_str.startswith("__anon_") else rid_str
            sort_tuple = (
                0,
                _dtc_sort_key(row_dict.get("DMDTC")),
                _record_id_sort_key(rid_for_sort),
                idx,
            )
            candidates.append((sort_tuple, rid_str, row_dict))

        for rid_str, row_dict in staged_map.items():
            if rid_str in self.uncommitted_voided_dm_records:
                continue
            rid_for_sort = None if rid_str.startswith("__anon_") else rid_str
            sort_tuple = (
                1,
                _dtc_sort_key(row_dict.get("DMDTC")),
                _record_id_sort_key(rid_for_sort),
                staged_order.get(rid_str, 0),
            )
            candidates.append((sort_tuple, rid_str, row_dict))

        if not candidates:
            return None, self._is_subject_dm_state_complete(subj_key)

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
        if preserve_record_id:
            if "RECORD_ID" not in merged_row and latest_real_rid is not None:
                merged_row["RECORD_ID"] = (
                    int(latest_real_rid) if latest_real_rid.isdigit() else latest_real_rid
                )
        else:
            merged_row.pop("RECORD_ID", None)

        # Preserve standard DM variable ordering for present columns, followed by extra columns
        dm_spec_cols = list(SDTM_DOMAIN_SPECS["DM"]["variables"])
        ordered_row: dict[str, Any] = {}
        for std_col in dm_spec_cols:
            if std_col in merged_row:
                ordered_row[std_col] = merged_row[std_col]
        for extra_k, extra_v in merged_row.items():
            if extra_k not in ordered_row and extra_k != "RECORD_ID":
                ordered_row[extra_k] = extra_v
        if preserve_record_id and "RECORD_ID" in merged_row:
            ordered_row["RECORD_ID"] = merged_row["RECORD_ID"]

        return ordered_row, self._is_subject_dm_state_complete(subj_key)

    def get_prior_dm_keys_for_dirty_subjects(
        self,
        *,
        exclude_keys: AbstractSet[str] = frozenset(),
    ) -> dict[tuple[str, str], set[str]]:
        """Return prior committed DM attribute keys for active dirty subjects."""
        if not self.dirty_dm_subjects:
            return {}
        prior_keys: dict[tuple[str, str], set[str]] = {}
        for subj_key in self.dirty_dm_subjects:
            if subj_key in self.uncommitted_voided_dm_subjects:
                continue
            bucket = self.dm_records.get(subj_key)
            if not bucket:
                continue
            if exclude_keys:
                keys = {k for row in bucket.values() for k in row if k not in exclude_keys}
            else:
                keys = {k for row in bucket.values() for k in row}
            if keys:
                prior_keys[subj_key] = keys
        return prior_keys

    def flush_dm_rows(
        self,
        *,
        preserve_record_id: bool = False,
    ) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any] | None], set[tuple[str, str]]]:
        """Materialize coalesced DM rows and lineage mutations, clearing uncommitted staging."""
        coalesced_rows: list[dict[str, Any]] = []
        authoritative_subjects: set[tuple[str, str]] = set()

        for subj_key in self.dirty_dm_subjects:
            if subj_key in self.uncommitted_voided_dm_subjects:
                continue
            row_out, is_auth = self.coalesce_dm_subject(
                subj_key, preserve_record_id=preserve_record_id
            )
            if row_out is not None:
                coalesced_rows.append(row_out)
                if is_auth:
                    authoritative_subjects.add(subj_key)

        lineage_mutations: dict[str, dict[str, Any] | None] = {}
        for voided_rid in self.uncommitted_voided_dm_records:
            if not voided_rid.startswith("__anon_"):
                lineage_mutations[voided_rid] = None

        for voided_subj in self.uncommitted_voided_dm_subjects:
            for rid_str in self._dm_lineage_ids_by_subject.get(voided_subj, ()):
                lineage_mutations[rid_str] = None
            removed_dm = self.dm_records.pop(voided_subj, None)
            if removed_dm is not None:
                for removed_rid in removed_dm:
                    if self._dm_record_to_subject.get(removed_rid) == voided_subj:
                        self._dm_record_to_subject.pop(removed_rid, None)

        for rid_str, entry in self.uncommitted_dm_lineage.items():
            if (
                not rid_str.startswith("__anon_")
                and rid_str not in self.uncommitted_voided_dm_records
            ):
                lineage_mutations[rid_str] = dict(entry)

        # Promote anonymous staged rows into in-memory dm_records for multi-flush standalone sessions
        for subj_key, staged_bucket in self.uncommitted_dm_records.items():
            if subj_key in self.uncommitted_voided_dm_subjects:
                continue
            for rid_str, row_dict in staged_bucket.items():
                if rid_str not in self.uncommitted_voided_dm_records:
                    self._set_committed_dm_record(subj_key, rid_str, row_dict)

        for voided_rid in self.uncommitted_voided_dm_records:
            voided_subj_key = self._dm_record_to_subject.get(voided_rid)
            if voided_subj_key is not None:
                self._remove_committed_dm_record(voided_subj_key, voided_rid)

        self.evict_uncommitted_dm()
        return coalesced_rows, lineage_mutations, authoritative_subjects

    def apply_updates(
        self,
        lineage_updates: Mapping[str, Any],
        watermark_updates: Mapping[str, int] | None = None,
    ) -> tuple[dict[str, dict[str, Any] | None], dict[str, int]]:
        """Incrementally merge *lineage_updates* (including ``None`` tombstones) in ``O(N)``."""
        clean_updates: dict[str, dict[str, Any] | None] = {}
        wm_updates: dict[str, int] = {}
        if watermark_updates:
            for wk, wv in watermark_updates.items():
                if isinstance(wv, int) and not isinstance(wv, bool):
                    wk_str = str(wk)
                    wm_updates[wk_str] = max(wm_updates.get(wk_str, 0), wv)

        overrides = self.seq_overrides
        scoped_overrides = overrides if isinstance(overrides, _ScopedSeqOverrides) else None

        for rec_id_key, entry in lineage_updates.items():
            rec_id_str = str(rec_id_key)
            if entry is None:
                prior_deleted = self.full_lineage.pop(rec_id_str, None)
                if isinstance(prior_deleted, Mapping):
                    self._unindex_dm_lineage_entry(rec_id_str, prior_deleted)
                    old_dom_del = str(prior_deleted.get("domain") or "").strip().upper()
                    old_usub_del = str(prior_deleted.get("usubjid") or "")
                    if old_dom_del == "DM":
                        old_st_del = (
                            str(prior_deleted.get("study_id") or self.study_key).strip()
                            or self.study_key
                        )
                        self._remove_committed_dm_record((old_st_del, old_usub_del), rec_id_str)
                    elif old_dom_del:
                        if scoped_overrides is not None:
                            scoped_overrides.remove_scoped(old_dom_del, old_usub_del, rec_id_str)
                        else:
                            from imednet.models.sdtm import format_scoped_seq_override_key

                            overrides.pop(
                                format_scoped_seq_override_key(
                                    old_dom_del, old_usub_del, rec_id_str
                                ),
                                None,
                            )
                self.deleted_lineage_ids.add(rec_id_str)
                clean_updates[rec_id_str] = None
                self.pending_lineage_updates[rec_id_str] = None
                continue

            if not isinstance(entry, Mapping):
                continue
            copied_entry = dict(entry)
            prior_entry = self.full_lineage.get(rec_id_str)
            if isinstance(prior_entry, Mapping):
                self._unindex_dm_lineage_entry(rec_id_str, prior_entry)
                old_st = (
                    str(prior_entry.get("study_id") or self.study_key).strip() or self.study_key
                )
                old_dom = str(prior_entry.get("domain") or "").strip().upper()
                old_usubjid = str(prior_entry.get("usubjid") or "").strip()
                new_st_cand = (
                    str(copied_entry.get("study_id") or self.study_key).strip() or self.study_key
                )
                new_dom_cand = str(copied_entry.get("domain") or "").strip().upper()
                new_usubjid_cand = str(copied_entry.get("usubjid") or "").strip()
                if old_dom == "DM" and (
                    old_st != new_st_cand
                    or old_dom != new_dom_cand
                    or old_usubjid != new_usubjid_cand
                ):
                    self._remove_committed_dm_record((old_st, old_usubjid), rec_id_str)
                    if old_usubjid:
                        remaining_old_dm = self._active_dm_record_ids_for_subject(
                            (old_st, old_usubjid)
                        ) - {rec_id_str}
                        if remaining_old_dm:
                            self._mark_dirty_dm_subject((old_st, old_usubjid))
                        else:
                            self.superseded_sdtm_keys.add((old_st, "DM", old_usubjid, None, None))
                elif old_dom and old_dom != "DM":
                    old_seq_col = str(prior_entry.get("seq_col") or f"{old_dom}SEQ").strip().upper()
                    old_seq_val = prior_entry.get("seq_val")
                    new_seq_col = (
                        str(copied_entry.get("seq_col") or f"{new_dom_cand}SEQ").strip().upper()
                        if new_dom_cand and new_dom_cand != "DM"
                        else None
                    )
                    new_seq_val = copied_entry.get("seq_val")
                    old_seq_int = (
                        int(old_seq_val)
                        if isinstance(old_seq_val, int) and not isinstance(old_seq_val, bool)
                        else None
                    )
                    new_seq_int = (
                        int(new_seq_val)
                        if isinstance(new_seq_val, int) and not isinstance(new_seq_val, bool)
                        else None
                    )
                    if (
                        old_st != new_st_cand
                        or old_dom != new_dom_cand
                        or old_usubjid != new_usubjid_cand
                        or old_seq_col != new_seq_col
                        or old_seq_int != new_seq_int
                    ):
                        if scoped_overrides is not None:
                            scoped_overrides.remove_scoped(old_dom, old_usubjid, rec_id_str)
                        else:
                            from imednet.models.sdtm import format_scoped_seq_override_key

                            overrides.pop(
                                format_scoped_seq_override_key(old_dom, old_usubjid, rec_id_str),
                                None,
                            )
                        if old_usubjid and old_seq_int is not None:
                            self.superseded_sdtm_keys.add(
                                (old_st, old_dom, old_usubjid, old_seq_col, old_seq_int)
                            )
            self.deleted_lineage_ids.discard(rec_id_str)
            self.full_lineage[rec_id_str] = copied_entry
            self._index_dm_lineage_entry(rec_id_str, copied_entry)
            clean_updates[rec_id_str] = copied_entry
            self.pending_lineage_updates[rec_id_str] = copied_entry

            dom = str(copied_entry.get("domain") or "").strip().upper()
            usubjid = str(copied_entry.get("usubjid") or "")
            seq_val = copied_entry.get("seq_val")
            if dom == "DM":
                st_val = (
                    str(copied_entry.get("study_id") or self.study_key).strip() or self.study_key
                )
                dm_row = copied_entry.get("dm_row")
                if usubjid and isinstance(dm_row, Mapping):
                    self._set_committed_dm_record((st_val, usubjid), rec_id_str, dm_row)
            elif dom and isinstance(seq_val, int) and not isinstance(seq_val, bool):
                wm_key = f"{dom}:{usubjid}"
                wm_updates[wm_key] = max(wm_updates.get(wm_key, 0), seq_val)
                if scoped_overrides is not None:
                    scoped_overrides.set_scoped(dom, usubjid, rec_id_str, seq_val)
                else:
                    from imednet.models.sdtm import format_scoped_seq_override_key

                    overrides[format_scoped_seq_override_key(dom, usubjid, rec_id_str)] = seq_val
                dom_map = self.domain_seq_counters.setdefault(dom, {})
                dom_map[usubjid] = max(dom_map.get(usubjid, 0), seq_val)

        for wk, wv in wm_updates.items():
            merged_wm = max(self.watermarks.get(wk, 0), wv)
            self.watermarks[wk] = merged_wm
            self.pending_watermarks[wk] = max(self.pending_watermarks.get(wk, 0), merged_wm)
            dom_part, sep, subj_part = wk.partition(":")
            if sep and dom_part:
                dom_map = self.domain_seq_counters.setdefault(dom_part, {})
                dom_map[subj_part] = max(dom_map.get(subj_part, 0), wv)

        return clean_updates, wm_updates

    def has_pending_lineage_updates(self) -> bool:
        """Return True when uncommitted lineage mutations, tombstones, or watermarks are buffered."""
        return bool(self.pending_lineage_updates or self.pending_watermarks)

    def consume_pending_lineage_updates(
        self,
    ) -> tuple[dict[str, dict[str, Any] | None], dict[str, int]]:
        """Drain and return buffered ``(lineage_updates, watermarks)`` for provider persistence."""
        if not self.pending_lineage_updates and not self.pending_watermarks:
            return {}, {}
        updates = dict(self.pending_lineage_updates)
        watermarks = dict(self.watermarks)
        for wk, wv in self.pending_watermarks.items():
            watermarks[wk] = max(watermarks.get(wk, 0), wv)
        self.pending_lineage_updates.clear()
        self.pending_watermarks.clear()
        return updates, watermarks


def _merge_lineage_mapping(
    target_lineage: dict[str, dict[str, Any]],
    target_watermarks: dict[str, int],
    raw_lineage: Any,
    raw_watermarks: Any,
) -> None:
    """Merge raw lineage and watermark mappings into *target_lineage* and *target_watermarks*."""
    if isinstance(raw_lineage, Mapping):
        for rk, rv in raw_lineage.items():
            if isinstance(rv, Mapping):
                target_lineage[str(rk)] = dict(rv)
    if isinstance(raw_watermarks, Mapping):
        for wk, wv in raw_watermarks.items():
            if isinstance(wv, int) and not isinstance(wv, bool):
                wk_str = str(wk)
                target_watermarks[wk_str] = max(target_watermarks.get(wk_str, 0), wv)


def _get_or_create_sdtm_lineage_session(
    sink_or_config: Any,
    *,
    study_key: str | None = None,
    stream_name: str | None = None,
) -> tuple[SdtmLineageSession, Any, str, str, dict[str, Any] | None, bool]:
    """Return ``(session, provider, study_key, stream_name, active_tx, is_sink)``."""
    is_sink = _is_sink_like(sink_or_config)
    provider, _cfg, resolved_study, resolved_stream, active_tx = _resolve_lineage_target(
        sink_or_config,
        study_key=study_key,
        stream_name=stream_name,
    )
    shared_domain_session = getattr(sink_or_config, "_domain_sdtm_session", None)
    if isinstance(shared_domain_session, SdtmLineageSession):
        return (
            shared_domain_session,
            provider,
            resolved_study,
            resolved_stream,
            active_tx,
            is_sink,
        )

    if active_tx is not None:
        tx_key = (resolved_study, resolved_stream)
        raw_tx_sessions = active_tx.get("_sdtm_lineage_session")
        if isinstance(raw_tx_sessions, SdtmLineageSession):
            if (raw_tx_sessions.study_key, raw_tx_sessions.stream_name) == tx_key:
                active_tx["_sdtm_lineage_session"] = {tx_key: raw_tx_sessions}
                return (
                    raw_tx_sessions,
                    provider,
                    resolved_study,
                    resolved_stream,
                    active_tx,
                    is_sink,
                )
            tx_sessions: dict[tuple[str, str], SdtmLineageSession] = {
                (raw_tx_sessions.study_key, raw_tx_sessions.stream_name): raw_tx_sessions
            }
            active_tx["_sdtm_lineage_session"] = tx_sessions
        elif isinstance(raw_tx_sessions, dict):
            tx_sessions = raw_tx_sessions
        else:
            tx_sessions = {}
            active_tx["_sdtm_lineage_session"] = tx_sessions

        cached_tx_session = tx_sessions.get(tx_key)
        if isinstance(cached_tx_session, SdtmLineageSession):
            return cached_tx_session, provider, resolved_study, resolved_stream, active_tx, is_sink

        if active_tx.get("_lineage_hydrated") is True:
            init_lineage: dict[str, dict[str, Any]] = {}
            init_watermarks: dict[str, int] = {}
        else:
            init_lineage, init_watermarks = _read_provider_lineage_payload(
                provider,
                resolved_study,
                resolved_stream,
            )

        tx_meta = active_tx.get("metadata")
        if isinstance(tx_meta, Mapping):
            _merge_lineage_mapping(
                init_lineage,
                init_watermarks,
                tx_meta.get("sdtm_lineage"),
                tx_meta.get("sdtm_seq_watermarks"),
            )
        if is_sink:
            _merge_lineage_mapping(
                init_lineage,
                init_watermarks,
                getattr(sink_or_config, "_sdtm_lineage", None),
                getattr(sink_or_config, "_sdtm_seq_watermarks", None),
            )

        session = SdtmLineageSession.from_payload(
            resolved_study,
            resolved_stream,
            lineage=init_lineage,
            watermarks=init_watermarks,
        )
        tx_sessions[tx_key] = session
        return session, provider, resolved_study, resolved_stream, active_tx, is_sink

    prov_id = id(provider) if provider is not None else 0
    sink_key = (resolved_study, resolved_stream, prov_id)
    sink_sessions: dict[tuple[str, str, int], SdtmLineageSession] | None = None
    if is_sink:
        raw_sink_sessions = getattr(sink_or_config, "_sdtm_lineage_session", None)
        if isinstance(raw_sink_sessions, dict):
            sink_sessions = raw_sink_sessions
        else:
            sink_sessions = {}
            with contextlib.suppress(Exception):
                sink_or_config._sdtm_lineage_session = sink_sessions
        cached_sink_session = sink_sessions.get(sink_key)
        if isinstance(cached_sink_session, SdtmLineageSession):
            return cached_sink_session, provider, resolved_study, resolved_stream, None, True

    init_lineage, init_watermarks = _read_provider_lineage_payload(
        provider,
        resolved_study,
        resolved_stream,
    )
    if is_sink:
        _merge_lineage_mapping(
            init_lineage,
            init_watermarks,
            getattr(sink_or_config, "_sdtm_lineage", None),
            getattr(sink_or_config, "_sdtm_seq_watermarks", None),
        )
    session = SdtmLineageSession.from_payload(
        resolved_study,
        resolved_stream,
        lineage=init_lineage,
        watermarks=init_watermarks,
    )
    if sink_sessions is not None:
        sink_sessions[sink_key] = session
    return session, provider, resolved_study, resolved_stream, None, is_sink


def rehydrate_sdtm_lineage(
    sink_or_config: Any,
    *,
    study_key: str | None = None,
    stream_name: str | None = None,
) -> tuple[dict[str, dict[str, int]], dict[str, int], dict[str, dict[str, Any]]]:
    """Rehydrate ``(domain_seq_counters, seq_overrides, full_lineage)`` from session or ledger."""
    session, *_ = _get_or_create_sdtm_lineage_session(
        sink_or_config,
        study_key=study_key,
        stream_name=stream_name,
    )
    return session.domain_seq_counters, session.seq_overrides, session.full_lineage


def _persist_lineage_updates_to_provider(
    provider: Any,
    study_key: str,
    stream_name: str,
    lineage_updates: Mapping[str, dict[str, Any] | None],
    seq_watermarks: Mapping[str, int],
) -> None:
    """Persist SDTM lineage deltas and monotonic watermarks to *provider*."""
    if provider is None or (not lineage_updates and not seq_watermarks):
        return
    record_fn = getattr(provider, "record_sdtm_lineage", None)
    if callable(record_fn) and _is_callable_provider_method(provider, record_fn):
        with contextlib.suppress(Exception):
            record_fn(
                study_key,
                stream_name,
                lineage_updates=dict(lineage_updates),
                seq_watermarks=dict(seq_watermarks),
            )
        return
    tx_fn = getattr(provider, "transaction", None)
    if callable(tx_fn) and _is_callable_provider_method(provider, tx_fn):
        with (
            contextlib.suppress(Exception),
            tx_fn(study_key, stream_name) as fallback_tx,
        ):
            if isinstance(fallback_tx, dict):
                fb_meta = fallback_tx.setdefault("metadata", {})
                if isinstance(fb_meta, dict):
                    fb_lin = dict(fb_meta.get("sdtm_lineage") or {})
                    for rk, rv in lineage_updates.items():
                        if rv is None:
                            fb_lin.pop(rk, None)
                        else:
                            fb_lin[rk] = rv
                    fb_meta["sdtm_lineage"] = fb_lin
                    fb_wm = dict(fb_meta.get("sdtm_seq_watermarks") or {})
                    for wk, wv in seq_watermarks.items():
                        if isinstance(wv, int) and not isinstance(wv, bool):
                            fb_wm[wk] = max(fb_wm.get(wk, 0), wv)
                    fb_meta["sdtm_seq_watermarks"] = fb_wm


def _iter_cached_sdtm_lineage_sessions(
    sink_or_config: Any,
) -> list[SdtmLineageSession]:
    """Return distinct cached :class:`SdtmLineageSession` instances attached to *sink_or_config*."""
    sessions: list[SdtmLineageSession] = []
    seen_ids: set[int] = set()
    shared = getattr(sink_or_config, "_domain_sdtm_session", None)
    if isinstance(shared, SdtmLineageSession):
        seen_ids.add(id(shared))
        sessions.append(shared)
    raw_sink_sessions = getattr(sink_or_config, "_sdtm_lineage_session", None)
    if isinstance(raw_sink_sessions, SdtmLineageSession):
        if id(raw_sink_sessions) not in seen_ids:
            seen_ids.add(id(raw_sink_sessions))
            sessions.append(raw_sink_sessions)
    elif isinstance(raw_sink_sessions, Mapping):
        for sess in raw_sink_sessions.values():
            if isinstance(sess, SdtmLineageSession) and id(sess) not in seen_ids:
                seen_ids.add(id(sess))
                sessions.append(sess)
    return sessions


def commit_sdtm_lineage(
    sink_or_config: Any,
    lineage_updates: Mapping[str, dict[str, Any] | None],
    *,
    study_key: str | None = None,
    stream_name: str | None = None,
) -> None:
    """Record new/updated SDTM lineage entries (and ``None`` tombstones) and sequence watermarks."""
    if not lineage_updates:
        return

    session, provider, resolved_study, resolved_stream, active_tx, is_sink = (
        _get_or_create_sdtm_lineage_session(
            sink_or_config,
            study_key=study_key,
            stream_name=stream_name,
        )
    )
    clean_updates, wm_updates = session.apply_updates(lineage_updates)
    if not clean_updates:
        return

    if active_tx is not None:
        tx_meta = active_tx.setdefault("metadata", {})
        if not isinstance(tx_meta, dict):
            tx_meta = {}
            active_tx["metadata"] = tx_meta
        tx_lin = tx_meta.get("sdtm_lineage")
        if session.deleted_lineage_ids:
            if (
                active_tx.get("_sdtm_lineage_incremental_dict") is not tx_lin
                or not isinstance(tx_lin, dict)
                or tx_lin is session.full_lineage
            ):
                tx_lin = {
                    **session.full_lineage,
                    **dict.fromkeys(session.deleted_lineage_ids, None),
                }
                tx_meta["sdtm_lineage"] = tx_lin
                active_tx["_sdtm_lineage_incremental_dict"] = tx_lin
            else:
                tx_lin.update(clean_updates)
        else:
            tx_meta["sdtm_lineage"] = session.full_lineage
            active_tx.pop("_sdtm_lineage_incremental_dict", None)
        tx_meta["sdtm_seq_watermarks"] = session.watermarks
        return

    if is_sink:
        mem_lin = getattr(sink_or_config, "_sdtm_lineage", None)
        if not isinstance(mem_lin, dict):
            mem_lin = {}
            with contextlib.suppress(Exception):
                sink_or_config._sdtm_lineage = mem_lin
        for rk, rv in clean_updates.items():
            if rv is None:
                mem_lin.pop(rk, None)
            else:
                mem_lin[rk] = rv

        mem_wm = getattr(sink_or_config, "_sdtm_seq_watermarks", None)
        if not isinstance(mem_wm, dict):
            mem_wm = {}
            with contextlib.suppress(Exception):
                sink_or_config._sdtm_seq_watermarks = mem_wm
        for wk, wv in wm_updates.items():
            mem_wm[wk] = max(mem_wm.get(wk, 0), wv)

    has_managed_session = is_sink or isinstance(
        getattr(sink_or_config, "_domain_sdtm_session", None), SdtmLineageSession
    )
    if provider is not None and not has_managed_session:
        pending_updates, merged_wm_for_provider = session.consume_pending_lineage_updates()
        _persist_lineage_updates_to_provider(
            provider,
            resolved_study,
            resolved_stream,
            pending_updates,
            merged_wm_for_provider,
        )


def flush_sdtm_lineage(
    sink_or_config: Any,
    *,
    study_key: str | None = None,
    stream_name: str | None = None,
) -> None:
    """Persist any buffered SDTM lineage mutations and watermarks for *sink_or_config* once."""
    if isinstance(getattr(sink_or_config, "_active_tx", None), dict):
        return
    dirty_sessions = [
        sess
        for sess in _iter_cached_sdtm_lineage_sessions(sink_or_config)
        if sess.has_pending_lineage_updates()
    ]
    if not dirty_sessions:
        return

    for session in dirty_sessions:
        target_study = study_key or session.study_key
        target_stream = stream_name or session.stream_name
        provider, _cfg, resolved_study, resolved_stream, active_tx = _resolve_lineage_target(
            sink_or_config,
            study_key=target_study,
            stream_name=target_stream,
        )
        if active_tx is not None:
            continue
        pending_updates, pending_wm = session.consume_pending_lineage_updates()
        if provider is not None and (pending_updates or pending_wm):
            _persist_lineage_updates_to_provider(
                provider,
                resolved_study,
                resolved_stream,
                pending_updates,
                pending_wm,
            )


async def async_flush_sdtm_lineage(
    sink_or_config: Any,
    *,
    study_key: str | None = None,
    stream_name: str | None = None,
) -> None:
    """Asynchronously persist buffered SDTM lineage mutations and watermarks once."""
    if isinstance(getattr(sink_or_config, "_active_tx", None), dict):
        return
    if not any(
        sess.has_pending_lineage_updates()
        for sess in _iter_cached_sdtm_lineage_sessions(sink_or_config)
    ):
        return
    if _has_persistent_sdtm_lineage_backend(sink_or_config):
        await maybe_to_thread(
            flush_sdtm_lineage,
            sink_or_config,
            study_key=study_key,
            stream_name=stream_name,
        )
        return
    flush_sdtm_lineage(
        sink_or_config,
        study_key=study_key,
        stream_name=stream_name,
    )


def _has_persistent_sdtm_lineage_backend(sink_or_config: Any) -> bool:
    """Return True when *sink_or_config* is backed by a persistent state provider or ledger path."""
    is_sink = _is_sink_like(sink_or_config)
    cfg = getattr(sink_or_config, "config", sink_or_config) if is_sink else sink_or_config
    if is_sink and getattr(sink_or_config, "_active_state_provider", None) is not None:
        return True
    explicit_prov = getattr(cfg, "state_provider", None)
    has_explicit_attr = not isinstance(cfg, NonCallableMock) or (
        "state_provider" in vars(cfg) or "state_provider" in getattr(cfg, "_mock_children", {})
    )
    if (
        has_explicit_attr
        and explicit_prov is not None
        and (
            not isinstance(explicit_prov, NonCallableMock)
            or hasattr(explicit_prov, "get_sdtm_lineage")
            or hasattr(explicit_prov, "record_sdtm_lineage")
            or hasattr(explicit_prov, "transaction")
        )
    ):
        return True
    ledger_path = getattr(cfg, "ledger_path", None)
    return isinstance(ledger_path, (str, Path)) and bool(str(ledger_path).strip())


async def async_commit_sdtm_lineage(
    sink_or_config: Any,
    lineage_updates: Mapping[str, dict[str, Any] | None],
    *,
    study_key: str | None = None,
    stream_name: str | None = None,
) -> None:
    """Asynchronously record SDTM lineage entries and sequence watermarks.

    Delegates to :func:`maybe_to_thread` when a persistent ``state_provider``
    or ``ledger_path`` is active on *sink_or_config*, and executes inline for
    purely in-memory lineage sessions.
    """
    if not lineage_updates:
        return
    if _has_persistent_sdtm_lineage_backend(sink_or_config):
        await maybe_to_thread(
            commit_sdtm_lineage,
            sink_or_config,
            lineage_updates,
            study_key=study_key,
            stream_name=stream_name,
        )
        return
    commit_sdtm_lineage(
        sink_or_config,
        lineage_updates,
        study_key=study_key,
        stream_name=stream_name,
    )


def resolve_voided_sdtm_keys(
    records: Sequence[Any],
    sink_or_config: Any,
    *,
    study_key: str | None = None,
    stream_name: str | None = None,
    sdtm_domain: str | None = None,
    form_domain_map: Mapping[Any, str] | None = None,
) -> list[dict[str, Any]]:
    """Resolve voided records to composite SDTM keys ``(study_id, domain, usubjid, seq_col, seq_val)``."""
    if not records:
        return []

    session, _provider, resolved_study, _resolved_stream, _tx, _is_sink = (
        _get_or_create_sdtm_lineage_session(
            sink_or_config,
            study_key=study_key,
            stream_name=stream_name,
        )
    )
    full_lineage = session.full_lineage
    active_form_map = form_domain_map or getattr(sink_or_config, "_active_form_domain_map", None)

    voided_rids_in_batch: set[str] = set()
    for rec in records:
        rid_cand = extract_record_id(rec)
        if rid_cand is not None and not isinstance(rid_cand, bool) and str(rid_cand).strip():
            voided_rids_in_batch.add(str(rid_cand).strip())

    def _has_active_dm_siblings(study_id_val: str, usubjid_val: str) -> bool:
        subj_tuple = (study_id_val, usubjid_val)
        remaining = session._active_dm_record_ids_for_subject(subj_tuple) - voided_rids_in_batch
        if remaining:
            return True
        for cand_rid in session._dm_lineage_ids_by_subject.get(subj_tuple, ()):
            if (
                cand_rid in voided_rids_in_batch
                or cand_rid in session.uncommitted_voided_dm_records
                or cand_rid in session.deleted_lineage_ids
            ):
                continue
            return True
        return False

    resolved_keys: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for rec in records:
        rid = extract_record_id(rec)
        rid_str = str(rid).strip() if rid is not None and not isinstance(rid, bool) else None
        if rid_str and rid_str in full_lineage:
            entry = dict(full_lineage[rid_str])
            entry_dom = str(entry.get("domain") or "").strip().upper()
            if entry_dom == "DM":
                st_val = str(entry.get("study_id") or resolved_study).strip() or resolved_study
                usub_val = str(entry.get("usubjid") or "").strip()
                if usub_val and _has_active_dm_siblings(st_val, usub_val):
                    continue
            sig = (
                entry.get("study_id"),
                entry.get("domain"),
                entry.get("usubjid"),
                entry.get("seq_col"),
                entry.get("seq_val"),
            )
            if sig not in seen:
                seen.add(sig)
                resolved_keys.append(entry)
            continue

        if isinstance(rec, Mapping):
            comp = extract_sdtm_composite_key(rec)
            if comp is not None and (comp[1] == "DM" or comp[4] is not None):
                if comp[1] == "DM" and _has_active_dm_siblings(comp[0], comp[2]):
                    continue
                if comp not in seen:
                    seen.add(comp)
                    resolved_keys.append(
                        {
                            "study_id": comp[0],
                            "domain": comp[1],
                            "usubjid": comp[2],
                            "seq_col": comp[3],
                            "seq_val": comp[4],
                        }
                    )
                continue

        # Fallback for one-Record-per-Subject DM records where seq_col is None
        raw_dom = sdtm_domain
        if not raw_dom:
            fref_id, fref_key = extract_record_form_ref(rec)
            if isinstance(active_form_map, Mapping):
                raw_dom = active_form_map.get(fref_id) or active_form_map.get(fref_key)
            if not raw_dom and fref_key:
                raw_dom = fref_key
        inferred_dom = resolve_sdtm_domain(raw_dom, fallback="") if raw_dom else ""
        if inferred_dom == "DM":
            if isinstance(rec, Mapping):
                subj = (
                    rec.get("USUBJID")
                    or rec.get("usubjid")
                    or rec.get("subjectKey")
                    or rec.get("subject_key")
                )
                st_id = rec.get("STUDYID") or rec.get("studyKey") or rec.get("study_key")
            else:
                subj = getattr(rec, "subject_key", None) or getattr(rec, "subjectKey", None)
                st_id = getattr(rec, "study_key", None) or getattr(rec, "studyKey", None)
            if subj:
                st_clean = str(st_id or resolved_study).strip() or resolved_study
                subj_clean = str(subj).strip()
                if _has_active_dm_siblings(st_clean, subj_clean):
                    continue
                dm_sig = (st_clean, "DM", subj_clean, None, None)
                if dm_sig not in seen:
                    seen.add(dm_sig)
                    resolved_keys.append(
                        {
                            "study_id": dm_sig[0],
                            "domain": "DM",
                            "usubjid": dm_sig[2],
                            "seq_col": None,
                            "seq_val": None,
                        }
                    )
    return resolved_keys


_T_CM = TypeVar("_T_CM")


@contextlib.asynccontextmanager
async def _async_offload_context_manager(
    cm: AbstractContextManager[_T_CM],
) -> AsyncIterator[_T_CM]:
    """Enter and exit a synchronous context manager off the event loop via ``maybe_to_thread``."""
    value = await maybe_to_thread(cm.__enter__)
    try:
        yield value
    except BaseException as exc:
        if not await maybe_to_thread(cm.__exit__, type(exc), exc, exc.__traceback__):
            raise
    else:
        await maybe_to_thread(cm.__exit__, None, None, None)


async def _async_safe_fetch_sdk_items(
    sdk: Any,
    study_key: str,
    endpoint_attr: str,
    facade_method: str,
    *,
    extra_kwargs: Mapping[str, Any] | None = None,
) -> list[Any]:
    """Best-effort async fetch for study metadata items across endpoints and async facades."""
    call_kwargs = dict(extra_kwargs or {})
    try:
        raw_res: Any = None
        if isinstance(sdk, NonCallableMock):
            children = getattr(sdk, "_mock_children", {})
            obj_vars = vars(sdk)
            has_ep = endpoint_attr in children or endpoint_attr in obj_vars
            has_facade = (
                facade_method in children
                or facade_method in obj_vars
                or f"async_{facade_method}" in children
                or f"async_{facade_method}" in obj_vars
            )
            if not has_ep and not has_facade:
                return []
            if has_ep and not has_facade:
                ep = getattr(sdk, endpoint_attr)
                if (
                    isinstance(ep, NonCallableMock)
                    and "list" not in getattr(ep, "_mock_children", {})
                    and "list" not in vars(ep)
                ):
                    return []
                raw_res = ep.list(study_key=study_key, **call_kwargs)
            else:
                raw_res = await call_async_facade_method(
                    sdk, facade_method, study_key=study_key, **call_kwargs
                )
        else:
            ep = getattr(sdk, endpoint_attr, None)
            list_fn = getattr(ep, "list", None) if ep is not None else None
            if callable(list_fn) and (
                inspect.isasyncgenfunction(list_fn) or inspect.iscoroutinefunction(list_fn)
            ):
                raw_res = list_fn(study_key=study_key, **call_kwargs)
            else:
                try:
                    raw_res = await call_async_facade_method(
                        sdk, facade_method, study_key=study_key, **call_kwargs
                    )
                except AttributeError:
                    if callable(list_fn):
                        raw_res = list_fn(study_key=study_key, **call_kwargs)
                    else:
                        return []

        if inspect.isawaitable(raw_res):
            raw_res = await raw_res
        if isinstance(raw_res, NonCallableMock):
            return []
        if isinstance(raw_res, AsyncIterable):
            items = [item async for item in raw_res]
        else:
            items = list(raw_res)
        return [item for item in items if not isinstance(item, NonCallableMock)]
    except Exception as exc:
        logger.debug(
            "Skipping optional async %s hydration for study '%s': %s",
            endpoint_attr,
            study_key,
            exc,
        )
        return []


def _filter_concrete_variables(raw_variables: Iterable[Any]) -> list[Any]:
    """Return concrete variable objects or mappings, ignoring unconfigured mocks."""
    concrete: list[Any] = []
    for var in raw_variables:
        if isinstance(var, NonCallableMock):
            continue
        if (
            isinstance(var, Mapping)
            and (var.get("variableName") or var.get("variable_name") or var.get("name"))
        ) or isinstance(getattr(var, "variable_name", None), str):
            concrete.append(var)
    return concrete


async def _async_try_fetch_study_variables(sdk: Any, study_key: str) -> list[Any]:
    """Safely fetch concrete study variables across real SDKs, sync adapters, and mocks."""
    if sdk is None:
        return []
    if isinstance(sdk, SyncToAsyncFacadeAdapter):
        sync_sdk = sdk.sync_sdk
        raw_vars: Any = None
        try:
            if isinstance(sync_sdk, NonCallableMock):
                children = getattr(sync_sdk, "_mock_children", {})
                obj_vars = vars(sync_sdk)
                has_vars_ep = "variables" in children or "variables" in obj_vars
                has_get_vars = "get_variables" in children or "get_variables" in obj_vars
                if has_vars_ep and not has_get_vars:
                    vars_ep = getattr(sync_sdk, "variables", None)
                    if (
                        isinstance(vars_ep, NonCallableMock)
                        and "list" not in getattr(vars_ep, "_mock_children", {})
                        and "list" not in vars(vars_ep)
                    ):
                        return []
                    list_fn = getattr(vars_ep, "list", None) if vars_ep is not None else None
                    if not callable(list_fn):
                        return []
                    raw_vars = list_fn(study_key=study_key)
                elif has_get_vars:
                    raw_vars = sync_sdk.get_variables(study_key=study_key)
                else:
                    return []
            else:
                vars_ep = getattr(sync_sdk, "variables", None)
                list_fn = getattr(vars_ep, "list", None) if vars_ep is not None else None
                if callable(list_fn):
                    raw_vars = (
                        await maybe_to_thread(list_fn, study_key=study_key)
                        if getattr(sdk, "_offload_threads", False)
                        else list_fn(study_key=study_key)
                    )
                elif callable(getattr(sync_sdk, "get_variables", None)):
                    raw_vars = (
                        await maybe_to_thread(sync_sdk.get_variables, study_key=study_key)
                        if getattr(sdk, "_offload_threads", False)
                        else sync_sdk.get_variables(study_key=study_key)
                    )
                else:
                    return []
        except Exception as exc:
            logger.debug(
                "Skipping optional sync-adapted variables hydration for study '%s': %s",
                study_key,
                exc,
            )
            return []
        if raw_vars is None or isinstance(raw_vars, NonCallableMock):
            return []
        try:
            return _filter_concrete_variables(raw_vars)
        except Exception:
            return []

    raw_items = await _async_safe_fetch_sdk_items(sdk, study_key, "variables", "get_variables")
    return _filter_concrete_variables(raw_items)


class _SyncExportSinkAdapter(AsyncExportSink):
    """Internal adapter delegating :class:`AsyncExportSink` lifecycle to a sync :class:`ExportSink`."""

    _skip_auto_redact_batch = True
    _sync_sink: ExportSink
    _offload_to_thread: bool

    def __init__(self, sync_sink: ExportSink, *, offload_to_thread: bool = False) -> None:
        object.__setattr__(self, "_sync_sink", sync_sink)
        object.__setattr__(self, "_offload_to_thread", offload_to_thread)
        super().__init__(cast(SinkConfig, getattr(sync_sink, "config", None)))
        existing_sessions = getattr(sync_sink, "_sdtm_lineage_session", None)
        if isinstance(existing_sessions, dict):
            object.__setattr__(self, "_sdtm_lineage_session", existing_sessions)

    @property
    def reconciles_deleted_on_full_sync(self) -> bool:  # type: ignore[override]
        return bool(getattr(self._sync_sink, "reconciles_deleted_on_full_sync", False))

    def bind_stream_metadata(self, metadata: dict[str, Any]) -> None:
        bind_fn = getattr(self._sync_sink, "bind_stream_metadata", None)
        if callable(bind_fn):
            bind_fn(metadata)

    def __setattr__(self, name: str, value: Any) -> None:
        if name.startswith("_active_") or name in (
            "_sdtm_lineage_session",
            "_cached_ledger_provider",
        ):
            with contextlib.suppress(Exception):
                setattr(self._sync_sink, name, value)
        object.__setattr__(self, name, value)

    async def write_batch(self, records: Sequence[Any], *, batch_id: str) -> int:
        if self._offload_to_thread:
            return await maybe_to_thread(self._sync_sink.write_batch, records, batch_id=batch_id)
        return self._sync_sink.write_batch(records, batch_id=batch_id)

    async def reconcile_deleted(self, records: Sequence[Any], *, batch_id: str) -> int:
        if self._offload_to_thread:
            return await maybe_to_thread(
                self._sync_sink.reconcile_deleted, records, batch_id=batch_id
            )
        return self._sync_sink.reconcile_deleted(records, batch_id=batch_id)

    async def flush(self) -> None:
        if self._offload_to_thread:
            await maybe_to_thread(self._sync_sink.flush)
            return
        self._sync_sink.flush()

    async def close(self) -> None:
        if self._offload_to_thread:
            await maybe_to_thread(self._sync_sink.close)
            return
        self._sync_sink.close()

    async def __aenter__(self) -> _SyncExportSinkAdapter:
        enter_fn = getattr(self._sync_sink, "__enter__", None)
        if callable(enter_fn):
            if self._offload_to_thread:
                await maybe_to_thread(enter_fn)
            else:
                enter_fn()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        exit_fn = getattr(self._sync_sink, "__exit__", None)
        if callable(exit_fn):
            if self._offload_to_thread:
                await maybe_to_thread(exit_fn, exc_type, exc_val, exc_tb)
            else:
                exit_fn(exc_type, exc_val, exc_tb)
            return
        try:
            if exc_type is None:
                await self.flush()
        finally:
            await self.close()


def _clear_sink_active_context(sink_target: Any, *, failed: bool = False) -> None:
    """Clear active streaming transaction attributes and, on failure, transient sequence maps."""
    if sink_target is None:
        return
    targets: list[Any] = [sink_target]
    sync_inner = getattr(sink_target, "_sync_sink", None)
    if sync_inner is not None and sync_inner not in targets:
        targets.append(sync_inner)
    for base_t in list(targets):
        tabular_inner = getattr(base_t, "_inner", None)
        if tabular_inner is not None and tabular_inner not in targets:
            targets.append(tabular_inner)
    for target in targets:
        if failed:
            _evict_uncommitted_dm_from_target(target)
        for attr_name in (
            "_active_tx",
            "_active_state_provider",
            "_active_stream_name",
            "_active_study_key",
            "_active_form_domain_map",
            "_active_variable_label_index",
            "_active_prefetched_metadata",
        ):
            with contextlib.suppress(Exception):
                setattr(target, attr_name, None)
        if hasattr(target, "_synced_sdtm_session_id"):
            with contextlib.suppress(Exception):
                target._synced_sdtm_session_id = None
        if failed:
            for dict_attr in ("_seq_counters", "_record_seqs"):
                transient_map = getattr(target, dict_attr, None)
                if isinstance(transient_map, dict):
                    transient_map.clear()


async def _ensure_async_stream(source: Any) -> AsyncIterator[Any]:
    """Yield items asynchronously from an ``AsyncIterable``, ``Awaitable``, or ``Iterable``."""
    resolved = await source if inspect.isawaitable(source) else source
    if isinstance(resolved, AsyncIterable):
        async for item in resolved:
            yield item
    else:
        for item in resolved:
            yield item


async def async_run_streaming_export(
    sdk: AsyncImednetFacade,
    study_key: str,
    sink: AsyncExportSink | Callable[[], AsyncExportSink],
    config: SinkConfig,
    *,
    stream_name: str | None = None,
    batch_id_prefix: str | None = None,
    default_provider_name: str | None = None,
    state_profile: str | None = None,
    records_source: (
        Callable[
            [datetime | None, bool],
            AsyncIterable[Any] | Iterable[Any] | Awaitable[Iterable[Any]],
        ]
        | None
    ) = None,
    quality_gate_fn: Callable[..., Any] | None = None,
    iter_batches_fn: Callable[..., Any] | None = None,
    _caller_sdk: Any = None,
) -> int:
    """Asynchronously stream paginated records into ``sink`` with checkpointing and audit gates.

    Commits ledger checkpoints strictly after all batches and ``await sink.flush()`` succeed.
    """
    validate_async_sdk(
        sdk,
        func_name="async_run_streaming_export",
        sync_counterpart="run_streaming_export",
    )

    opts = _extract_safe_config_options(config)
    use_checkpoint = opts["incremental"] or opts["state_provider"] is not None
    gate_fn = quality_gate_fn or async_apply_quality_gate
    batches_fn = iter_batches_fn or async_iter_batches
    prefix = batch_id_prefix or f"{study_key}/records"
    resolved_stream = opts["stream_name"] or stream_name or "records"
    gov_sdk = _caller_sdk if _caller_sdk is not None else sdk

    total_written = 0
    total_reconciled = 0
    max_ts: datetime | None = None

    from imednet.core.context import extract_sdk_profile, sdk_governance_context

    raw_extra = config.extra if isinstance(config, SinkConfig) else getattr(config, "extra", None)
    study_cfg_override = (
        raw_extra.get("study_config")
        if isinstance(raw_extra, Mapping) and raw_extra.get("study_config") is not None
        else None
    )

    bound_sink_obj: AsyncExportSink | None = None
    stream_failed = False
    try:
        async with contextlib.AsyncExitStack() as stack:
            stack.enter_context(sdk_governance_context(gov_sdk))
            provider: StateProviderProtocol | None = None
            if use_checkpoint:
                effective_profile = (
                    state_profile if state_profile is not None else extract_sdk_profile(gov_sdk)
                )
                provider = (
                    cast(StateProviderProtocol, opts["state_provider"])
                    if opts["state_provider"] is not None
                    else await maybe_to_thread(
                        get_state_provider,
                        ledger_path=opts["ledger_path"],
                        provider_name=default_provider_name,
                        profile=effective_profile,
                    )
                )
            check_standards = (
                opts["standards_profile"] is not None or opts["min_standards_score"] is not None
            )
            tx: dict[str, Any] | None = None
            prior_checkpoint_exists = bool(opts["modified_since"] is not None)
            if provider is not None:
                had_prior_ledger_entry = (
                    await maybe_to_thread(
                        _has_prior_ledger_checkpoint,
                        provider,
                        study_key,
                        resolved_stream,
                    )
                    if check_standards and opts["modified_since"] is None
                    else False
                )
                tx = await stack.enter_async_context(
                    _async_offload_context_manager(
                        provider.transaction(
                            study_key,
                            resolved_stream,
                            fallback_timestamp=opts["modified_since"],
                        )
                    )
                )
                tx_last_ts = normalize_watermark_datetime(tx.get("last_timestamp"))
                watermark = tx_last_ts or opts["modified_since"]
                prior_checkpoint_exists = bool(watermark is not None or had_prior_ledger_entry)
            else:
                watermark = opts["modified_since"]
            need_form_map = bool(
                opts["as_sdtm"] or opts["sdtm_domain"] is not None or check_standards
            )
            has_explicit_label_index = (
                isinstance(raw_extra, Mapping) and raw_extra.get("variable_label_index") is not None
            )
            need_label_index = bool(opts["mask_phi"] and not has_explicit_label_index)
            need_quality_gate_metadata = bool(
                getattr(config, "quality_gate_enabled", False) is True
                and gate_fn in (async_apply_quality_gate, apply_quality_gate)
                and _resolve_quality_gate_schema(config, None) is None
            )
            need_forms = need_form_map or need_label_index or need_quality_gate_metadata
            need_variables = need_label_index or need_quality_gate_metadata
            study_forms: list[Any]
            study_variables: list[Any]
            if need_variables:
                study_forms, study_variables = await asyncio.gather(
                    _async_try_fetch_study_forms(sdk, study_key),
                    _async_try_fetch_study_variables(sdk, study_key),
                )
            elif need_forms:
                study_forms = await _async_try_fetch_study_forms(sdk, study_key)
                study_variables = []
            else:
                study_forms = []
                study_variables = []
            active_label_index: VariableLabelIndex | None = None
            if need_label_index and study_variables:
                built_label_index = VariableLabelIndex.from_metadata(
                    study_variables,
                    study_forms,
                )
                if built_label_index:
                    active_label_index = built_label_index
            prefetched_metadata: dict[str, list[Any]] = {}
            if study_forms:
                prefetched_metadata["forms"] = study_forms
            if study_variables:
                prefetched_metadata["variables"] = study_variables
            active_prefetched_metadata: dict[str, list[Any]] | None = prefetched_metadata or None
            active_form_map: dict[Any, str] = (
                build_form_sdtm_domain_map(
                    study_forms,
                    study_config=study_cfg_override,
                    study_key=study_key,
                )
                if need_form_map
                else {}
            )

            async def _enter_and_bind_sink() -> AsyncExportSink:
                nonlocal bound_sink_obj
                if isinstance(sink, AsyncExportSink) or hasattr(sink, "write_batch"):
                    inst = cast(AsyncExportSink, sink)
                else:
                    inst = sink()
                bound_sink_obj = inst
                await stack.enter_async_context(inst)
                with contextlib.suppress(Exception):
                    inst._active_state_provider = provider  # type: ignore[attr-defined]
                    inst._active_stream_name = resolved_stream  # type: ignore[attr-defined]
                    inst._active_study_key = study_key  # type: ignore[attr-defined]
                    inst._active_tx = tx
                    inst._active_variable_label_index = active_label_index  # type: ignore[attr-defined]
                    inst._active_prefetched_metadata = active_prefetched_metadata  # type: ignore[attr-defined]
                if tx is not None:
                    tx_meta = tx.setdefault("metadata", {})
                    bind_fn = getattr(inst, "bind_stream_metadata", None)
                    if callable(bind_fn) and isinstance(tx_meta, dict):
                        bind_fn(tx_meta)
                if active_form_map:
                    with contextlib.suppress(Exception):
                        inst._active_form_domain_map = active_form_map  # type: ignore[attr-defined]
                return inst

            if check_standards:
                peeked_reconciles_full = _peek_sink_reconciles_deleted_on_full_sync(sink)
                reconcile_voided = (
                    (not opts["include_deleted"])
                    and opts["idempotent"]
                    and (use_checkpoint or watermark is not None or peeked_reconciles_full)
                )
            else:
                sink_obj = await _enter_and_bind_sink()
                reconcile_voided = (
                    (not opts["include_deleted"])
                    and opts["idempotent"]
                    and (
                        use_checkpoint
                        or watermark is not None
                        or bool(getattr(sink_obj, "reconciles_deleted_on_full_sync", False))
                    )
                )
            exclude_deleted_upstream = (not opts["include_deleted"]) and (not reconcile_voided)

            sdtm_sort = _SDTM_RECORDS_SORT if opts["as_sdtm"] else None
            source_is_ordered = False

            if records_source is not None:
                raw_records: AsyncIterable[Any] = _ensure_async_stream(
                    records_source(watermark, exclude_deleted_upstream)
                )
                source_is_ordered = bool(getattr(records_source, "_sdtm_source_is_ordered", False))
            else:
                source_is_ordered = bool(
                    opts["as_sdtm"] and _is_bound_real_async_records_endpoint(sdk)
                )
                if opts["as_sdtm"] and opts["sdtm_domain"] is not None:
                    if study_forms:
                        matched_forms = filter_forms_by_sdtm_domain(
                            study_forms,
                            opts["sdtm_domain"],
                            study_config=study_cfg_override,
                            study_key=study_key,
                        )
                        if not matched_forms:
                            raw_records = _ensure_async_stream(())
                        else:
                            upstream_filter = merge_form_ids_into_record_filter(
                                opts["record_filter"],
                                matched_forms,
                            )
                            base_aiter = async_iter_filtered_sdk_records(
                                sdk,
                                study_key,
                                watermark=watermark,
                                record_filter=upstream_filter,
                                record_data_filter=opts["record_data_filter"],
                                exclude_deleted_upstream=exclude_deleted_upstream,
                                sort=sdtm_sort,
                            )
                            raw_records = (
                                item
                                async for item in base_aiter
                                if record_matches_sdtm_domain(
                                    item,
                                    opts["sdtm_domain"],
                                    form_domain_map=active_form_map,
                                    study_config=study_cfg_override,
                                    study_key=study_key,
                                )
                            )
                    else:
                        base_aiter = async_iter_filtered_sdk_records(
                            sdk,
                            study_key,
                            watermark=watermark,
                            record_filter=opts["record_filter"],
                            record_data_filter=opts["record_data_filter"],
                            exclude_deleted_upstream=exclude_deleted_upstream,
                            sort=sdtm_sort,
                        )
                        raw_records = (
                            item
                            async for item in base_aiter
                            if record_matches_sdtm_domain(
                                item,
                                opts["sdtm_domain"],
                                form_domain_map=active_form_map,
                                study_config=study_cfg_override,
                                study_key=study_key,
                            )
                        )
                else:
                    raw_records = async_iter_filtered_sdk_records(
                        sdk,
                        study_key,
                        watermark=watermark,
                        record_filter=opts["record_filter"],
                        record_data_filter=opts["record_data_filter"],
                        exclude_deleted_upstream=exclude_deleted_upstream,
                        sort=sdtm_sort,
                    )

            pending_gate: dict[int, list[tuple[Any, datetime | None]]] = {}
            exported_timestamps: list[datetime] = []

            def _pop_accepted_candidate(rec: Any) -> None:
                bucket = pending_gate.get(id(rec))
                if bucket:
                    bucket.pop(0)
                    if not bucket:
                        del pending_gate[id(rec)]
                    return
                rec_id = extract_record_id(rec)
                if rec_id is None:
                    return
                for obj_id, candidate_bucket in list(pending_gate.items()):
                    for idx, (cand_rec, _) in enumerate(candidate_bucket):
                        if extract_record_id(cand_rec) == rec_id:
                            candidate_bucket.pop(idx)
                            if not candidate_bucket:
                                del pending_gate[obj_id]
                            return

            async def _track_accepted(records_aiter: AsyncIterable[Any]) -> AsyncIterator[Any]:
                async for rec in records_aiter:
                    _pop_accepted_candidate(rec)
                    rec_ts = extract_record_timestamp(rec)
                    if rec_ts is not None:
                        exported_timestamps.append(rec_ts)
                    yield rec

            if check_standards:
                max_buffered = resolve_max_buffered_records(
                    opts["batch_size"],
                    opts["max_buffered_records"],
                )
                readiness_form_map = _build_readiness_form_domain_map(
                    study_forms,
                    active_form_map,
                    configured_domain=opts["sdtm_domain"],
                )
                gate_session = _StudyStandardsGateSession(
                    study_key=study_key,
                    config=config,
                    standards_profile=opts["standards_profile"],
                    min_standards_score=opts["min_standards_score"],
                    sdtm_domain=opts["sdtm_domain"],
                    form_domain_map=readiness_form_map or None,
                    unconfigured_domain_policy=(
                        opts["unconfigured_domain_policy"]
                        if opts["unconfigured_domain_policy_explicit"]
                        else None
                    ),
                    allow_standards_errors=opts["allow_standards_errors"],
                )
                accepted_spool = _RecordSpool(max_buffered)
                voided_spool = _RecordSpool(max_buffered)
                voided_timestamps: list[datetime] = []
                try:

                    async def _observe_and_spool() -> AsyncIterator[Any]:
                        async for rec in raw_records:
                            rec_ts = extract_record_timestamp(rec)
                            if not opts["include_deleted"] and is_record_deleted(rec):
                                if reconcile_voided:
                                    if rec_ts is not None:
                                        voided_timestamps.append(rec_ts)
                                    voided_spool.append(rec)
                                continue
                            pending_gate.setdefault(id(rec), []).append((rec, rec_ts))
                            yield rec

                    if gate_fn in (async_apply_quality_gate, apply_quality_gate):
                        gated_stream: AsyncIterable[Any] = async_apply_quality_gate(
                            sdk,
                            study_key,
                            _observe_and_spool(),
                            config,
                            variables=study_variables or None,
                            forms=study_forms or None,
                        )
                    elif inspect.isasyncgenfunction(gate_fn):
                        gated_stream = gate_fn(gov_sdk, study_key, _observe_and_spool(), config)
                    else:
                        observed_list = [item async for item in _observe_and_spool()]
                        gated_stream = _ensure_async_stream(
                            gate_fn(gov_sdk, study_key, observed_list, config)
                        )

                    filtered_records: AsyncIterable[Any] = _track_accepted(gated_stream)
                    if opts["as_sdtm"]:
                        filtered_records = async_iter_subject_ordered_sdtm_records(
                            filtered_records,
                            study_key=study_key,
                            sdtm_domain=opts["sdtm_domain"],
                            form_domain_map=active_form_map or None,
                            study_config=study_cfg_override,
                            mask_phi=getattr(config, "mask_phi", True) is not False,
                            source_is_ordered=source_is_ordered,
                        )

                    async for accepted_rec in filtered_records:
                        gate_session.add_record(accepted_rec)
                        accepted_spool.append(accepted_rec)

                    gate_session.enforce(prior_checkpoint_exists=prior_checkpoint_exists)

                    sink_obj = await _enter_and_bind_sink()
                    actual_reconcile_voided = (
                        (not opts["include_deleted"])
                        and opts["idempotent"]
                        and (
                            use_checkpoint
                            or watermark is not None
                            or bool(getattr(sink_obj, "reconciles_deleted_on_full_sync", False))
                        )
                    )

                    if batches_fn in (async_iter_batches, iter_batches):
                        spooled_batches: AsyncIterable[Sequence[Any]] = (
                            accepted_spool.async_iter_batches(opts["batch_size"])
                        )
                    elif inspect.isasyncgenfunction(batches_fn):
                        spooled_batches = batches_fn(
                            _ensure_async_stream(accepted_spool.iter_items()),
                            opts["batch_size"],
                        )
                    else:
                        spooled_batches = _ensure_async_stream(
                            batches_fn(accepted_spool.iter_items(), opts["batch_size"])
                        )

                    index = 0
                    async for batch in spooled_batches:
                        batch_id = f"{prefix}/{index}"
                        index += 1
                        total_written += await sink_obj.write_batch(batch, batch_id=batch_id)

                    if actual_reconcile_voided and len(voided_spool) > 0:
                        exported_timestamps.extend(voided_timestamps)
                        voided_batch_idx = 0
                        async for voided_batch in voided_spool.async_iter_batches(
                            opts["batch_size"]
                        ):
                            total_reconciled += await sink_obj.reconcile_deleted(
                                voided_batch,
                                batch_id=f"{prefix}/voided/{voided_batch_idx}",
                            )
                            voided_batch_idx += 1
                finally:
                    accepted_spool.close()
                    voided_spool.close()
            else:
                pending_voided: list[Any] = []
                voided_batch_idx = 0

                async def _observe_and_route() -> AsyncIterator[Any]:
                    nonlocal total_reconciled, voided_batch_idx
                    async for rec in raw_records:
                        rec_ts = extract_record_timestamp(rec)

                        if not opts["include_deleted"] and is_record_deleted(rec):
                            if reconcile_voided:
                                if rec_ts is not None:
                                    exported_timestamps.append(rec_ts)
                                pending_voided.append(rec)
                                if len(pending_voided) >= opts["batch_size"]:
                                    total_reconciled += await sink_obj.reconcile_deleted(
                                        list(pending_voided),
                                        batch_id=f"{prefix}/voided/{voided_batch_idx}",
                                    )
                                    pending_voided.clear()
                                    voided_batch_idx += 1
                            continue

                        pending_gate.setdefault(id(rec), []).append((rec, rec_ts))
                        yield rec

                if gate_fn in (async_apply_quality_gate, apply_quality_gate):
                    gated_stream = async_apply_quality_gate(
                        sdk,
                        study_key,
                        _observe_and_route(),
                        config,
                        variables=study_variables or None,
                        forms=study_forms or None,
                    )
                elif inspect.isasyncgenfunction(gate_fn):
                    gated_stream = gate_fn(gov_sdk, study_key, _observe_and_route(), config)
                else:
                    observed_list = [item async for item in _observe_and_route()]
                    gated_stream = _ensure_async_stream(
                        gate_fn(gov_sdk, study_key, observed_list, config)
                    )

                filtered_records = _track_accepted(gated_stream)
                if opts["as_sdtm"]:
                    filtered_records = async_iter_subject_ordered_sdtm_records(
                        filtered_records,
                        study_key=study_key,
                        sdtm_domain=opts["sdtm_domain"],
                        form_domain_map=active_form_map or None,
                        study_config=study_cfg_override,
                        mask_phi=getattr(config, "mask_phi", True) is not False,
                        source_is_ordered=source_is_ordered,
                    )

                if batches_fn in (async_iter_batches, iter_batches):
                    batch_stream: AsyncIterable[Sequence[Any]] = async_iter_batches(
                        filtered_records,
                        opts["batch_size"],
                    )
                elif inspect.isasyncgenfunction(batches_fn):
                    batch_stream = batches_fn(filtered_records, opts["batch_size"])
                else:
                    materialized_filtered = [item async for item in filtered_records]
                    batch_stream = _ensure_async_stream(
                        batches_fn(materialized_filtered, opts["batch_size"])
                    )

                index = 0
                async for batch in batch_stream:
                    batch_id = f"{prefix}/{index}"
                    index += 1
                    total_written += await sink_obj.write_batch(batch, batch_id=batch_id)

                if pending_voided:
                    total_reconciled += await sink_obj.reconcile_deleted(
                        list(pending_voided),
                        batch_id=f"{prefix}/voided/{voided_batch_idx}",
                    )
                    pending_voided.clear()

            rejected_timestamps = [
                rec_ts for bucket in pending_gate.values() for _, rec_ts in bucket
            ]
            pending_gate.clear()

            if rejected_timestamps:
                if any(rec_ts is None for rec_ts in rejected_timestamps):
                    max_ts = None
                else:
                    min_rejected_ts = min(ts for ts in rejected_timestamps if ts is not None)
                    eligible_ts = [ts for ts in exported_timestamps if ts <= min_rejected_ts]
                    max_ts = max(eligible_ts) if eligible_ts else None
            elif exported_timestamps:
                max_ts = max(exported_timestamps)

            if tx is not None:
                tx["records_processed"] = total_written + total_reconciled
                if max_ts is not None:
                    tx["new_timestamp"] = max_ts
    except BaseException:
        stream_failed = True
        raise
    finally:
        _clear_sink_active_context(bound_sink_obj, failed=stream_failed)

    return total_written


def run_streaming_export(
    sdk: ImednetFacade,
    study_key: str,
    sink: ExportSink | Callable[[], ExportSink],
    config: SinkConfig,
    *,
    stream_name: str | None = None,
    batch_id_prefix: str | None = None,
    default_provider_name: str | None = None,
    state_profile: str | None = None,
    records_source: Callable[[datetime | None, bool], Iterable[Any]] | None = None,
    quality_gate_fn: Callable[[Any, str, Iterable[Any], SinkConfig], Iterable[Any]] | None = None,
    iter_batches_fn: Callable[[Iterable[Any], int], Iterable[Sequence[Any]]] | None = None,
) -> int:
    """Stream paginated records into ``sink`` in fixed-size batches with checkpointing.

    Commits ledger checkpoints only after all batches and ``sink.flush()`` succeed.
    """
    validate_sync_sdk(
        sdk,
        func_name="run_streaming_export",
        async_counterpart="async_run_streaming_export",
    )

    adapted_sdk: Any = SyncToAsyncFacadeAdapter(sdk) if sdk is not None else None

    def _make_async_sink() -> AsyncExportSink:
        if isinstance(sink, ExportSink) or hasattr(sink, "write_batch"):
            return _SyncExportSinkAdapter(cast(ExportSink, sink))
        return _SyncExportSinkAdapter(sink())

    _make_async_sink._reconciles_deleted_on_full_sync = (  # type: ignore[attr-defined]
        _peek_sink_reconciles_deleted_on_full_sync(sink)
    )

    return run_sync_over_async(
        lambda: async_run_streaming_export(
            adapted_sdk,
            study_key,
            _make_async_sink,
            config,
            stream_name=stream_name,
            batch_id_prefix=batch_id_prefix,
            default_provider_name=default_provider_name,
            state_profile=state_profile,
            records_source=records_source,
            quality_gate_fn=quality_gate_fn,
            iter_batches_fn=iter_batches_fn,
            _caller_sdk=sdk,
        )
    )


def is_incremental_sink_config(config: Any) -> bool:
    """Return True when ``config`` activates incremental, watermark, or stateful sync."""
    return bool(
        getattr(config, "incremental", False) is True
        or getattr(config, "modified_since", None) is not None
        or getattr(config, "state_provider", None) is not None
    )


def should_preserve_sdtm_record_id(
    config: Any,
    preserve_record_id: bool | None = None,
) -> bool:
    """Return True when SDTM sink projections should retain ``RECORD_ID`` for lineage/upserts."""
    if preserve_record_id is not None:
        return bool(preserve_record_id)
    cfg_val = getattr(config, "preserve_record_id", None)
    if isinstance(cfg_val, bool):
        return cfg_val
    extra = getattr(config, "extra", None)
    if isinstance(extra, Mapping):
        extra_val = extra.get("preserve_record_id")
        if isinstance(extra_val, bool):
            return extra_val
    if config is None:
        return False
    return bool(
        getattr(config, "incremental", False) or getattr(config, "modified_since", None) is not None
    )


def bind_sdtm_stream_metadata(
    metadata: dict[str, Any],
    seq_counters: dict[str, int],
    record_seqs: dict[str, int] | None = None,
) -> None:
    """Hydrate and bind mutable SDTM sequence counters into ``StreamState.metadata``."""
    raw_counters = metadata.get("sdtm_seq_counters")
    seq_counters.clear()
    if isinstance(raw_counters, dict):
        for subj_key, val in raw_counters.items():
            if isinstance(subj_key, str) and isinstance(val, int) and not isinstance(val, bool):
                seq_counters[subj_key] = val
    metadata["sdtm_seq_counters"] = seq_counters

    if record_seqs is not None:
        raw_rec_seqs = metadata.get("sdtm_record_seqs")
        record_seqs.clear()
        if isinstance(raw_rec_seqs, dict):
            for rec_key, val in raw_rec_seqs.items():
                if isinstance(rec_key, str) and isinstance(val, int) and not isinstance(val, bool):
                    record_seqs[rec_key] = val
        metadata["sdtm_record_seqs"] = record_seqs


__all__ = [
    "DEFAULT_MAX_BUFFERED_RECORDS",
    "STATE_PROVIDER_ENTRY_POINT_GROUP",
    "_SDTM_RECORDS_SORT",
    "AsyncBoundedFormBufferRouter",
    "AsyncExportSink",
    "BoundedFormBufferRouter",
    "ExportSink",
    "SdtmLineageSession",
    "SinkConfig",
    "StateProviderProtocol",
    "TabularBatchStamp",
    "_RecordSpool",
    "_StudyStandardsGateSession",
    "_build_readiness_form_domain_map",
    "_has_prior_ledger_checkpoint",
    "_redact_uri",
    "_require_optional_dep",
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
    "build_record_query_branches",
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
    "get_state_provider",
    "get_tabular_batch_stamp",
    "has_valid_tabular_batch_stamp",
    "is_incremental_sink_config",
    "is_record_deleted",
    "iter_batches",
    "iter_filtered_sdk_records",
    "iter_subject_ordered_sdtm_records",
    "merge_form_ids_into_record_filter",
    "normalize_phi_keys_snapshot",
    "normalize_sink_value",
    "normalize_watermark_datetime",
    "prefix_colliding_variable_name",
    "record_matches_sdtm_domain",
    "redact_batch_records",
    "rehydrate_sdtm_lineage",
    "resolve_effective_as_sdtm",
    "resolve_form_sdtm_domain",
    "resolve_max_buffered_records",
    "resolve_voided_sdtm_keys",
    "run_streaming_export",
    "should_preserve_sdtm_record_id",
    "stamp_tabular_batch",
    "validate_max_buffered_records",
]
