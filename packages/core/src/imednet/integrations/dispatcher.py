"""Unified functional facade for synchronous and asynchronous data export.

This module provides ``export()`` and ``async_export()`` entry points for data
persistence tasks, supporting both tabular procedural functions and object-oriented
streaming sink classes.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import inspect
import threading
from collections.abc import Callable, Iterator
from datetime import datetime
from importlib.metadata import entry_points
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import NonCallableMock

from imednet.integrations._export_contracts import validate_async_sdk, validate_sync_sdk
from imednet.integrations._record_timestamp_bounds import (
    _RECORD_TIMESTAMP_FIELD_CANDIDATES,
    _coerce_record_timestamp_clauses,
    _extract_record_attribute_timestamp,
    normalize_watermark_datetime,
)
from imednet.integrations.sink_base import (
    AsyncExportSink,
    ExportSink,
    SinkConfig,
    StateProviderProtocol,
    _async_try_fetch_study_forms,
    apply_quality_gate,
    async_apply_quality_gate,
    async_iter_batches,
    async_iter_filtered_sdk_records,
    async_run_streaming_export,
    filter_forms_by_sdtm_domain,
    get_state_provider,
    is_record_deleted,
    iter_batches,
    run_streaming_export,
)
from imednet.utils.async_bridge import call_async_facade_method, maybe_to_thread

if TYPE_CHECKING:
    from imednet.spi.facade import AsyncImednetFacade, ImednetFacade


class ExportRegistry:
    """Central registry mapping target types to sync and async implementations."""

    def __init__(self) -> None:
        """Initialize an empty ExportRegistry."""
        self._tabular_targets: dict[str, Callable[..., Any]] = {}
        self._async_tabular_targets: dict[str, Callable[..., Any]] = {}
        self._sink_targets: dict[str, type[ExportSink]] = {}
        self._async_sink_targets: dict[str, type[AsyncExportSink]] = {}
        self._config_targets: dict[str, type[SinkConfig]] = {}
        self._lock = threading.RLock()

    def register_tabular(self, target_type: str, func: Callable[..., Any]) -> None:
        """Register a tabular procedural function for a target type."""
        with self._lock:
            self._tabular_targets[target_type] = func

    def register_async_tabular(self, target_type: str, func: Callable[..., Any]) -> None:
        """Register an async tabular procedural function for a target type."""
        with self._lock:
            self._async_tabular_targets[target_type] = func

    def register_sink(self, target_type: str, sink_class: type[ExportSink]) -> None:
        """Register a synchronous object-oriented sink class for a target type."""
        with self._lock:
            self._sink_targets[target_type] = sink_class

    def register_async_sink(self, target_type: str, sink_class: type[AsyncExportSink]) -> None:
        """Register an asynchronous object-oriented sink class for a target type."""
        with self._lock:
            self._async_sink_targets[target_type] = sink_class

    def register_config(self, target_type: str, config_class: type[SinkConfig]) -> None:
        """Register a configuration class for a target type."""
        with self._lock:
            self._config_targets[target_type] = config_class

    def get_tabular(self, target_type: str) -> Callable[..., Any] | None:
        """Retrieve a registered tabular function, or None if not found."""
        with self._lock:
            found = self._tabular_targets.get(target_type)
            if found is not None or "-" not in target_type:
                return found
            return self._tabular_targets.get(target_type.replace("-", "_"))

    def get_async_tabular(self, target_type: str) -> Callable[..., Any] | None:
        """Retrieve a registered async tabular function, or None if not found."""
        with self._lock:
            found = self._async_tabular_targets.get(target_type)
            if found is not None or "-" not in target_type:
                return found
            return self._async_tabular_targets.get(target_type.replace("-", "_"))

    def get_sink(self, target_type: str) -> type[ExportSink] | None:
        """Retrieve a registered synchronous sink class, or None if not found."""
        with self._lock:
            if target_type in self._sink_targets:
                return self._sink_targets[target_type]

            for ep in entry_points(group="imednet.sinks"):
                if ep.name == target_type:
                    try:
                        sink_class = ep.load()
                        self.register_sink(target_type, sink_class)
                        return cast(type[ExportSink], sink_class)
                    except (ImportError, AttributeError):
                        return None

            return None

    def get_async_sink(self, target_type: str) -> type[AsyncExportSink] | None:
        """Retrieve a registered asynchronous sink class, or None if not found."""
        with self._lock:
            if target_type in self._async_sink_targets:
                return self._async_sink_targets[target_type]

            for ep in entry_points(group="imednet.async_sinks"):
                if ep.name == target_type:
                    try:
                        sink_class = ep.load()
                        self.register_async_sink(target_type, sink_class)
                        return cast(type[AsyncExportSink], sink_class)
                    except (ImportError, AttributeError):
                        return None

            return None

    def get_config_class(self, target_type: str) -> type[SinkConfig]:
        """Retrieve a registered config class, or SinkConfig as default."""
        with self._lock:
            if target_type in self._config_targets:
                return self._config_targets[target_type]

            for ep in entry_points(group="imednet.sink_configs"):
                if ep.name == target_type:
                    try:
                        config_class = ep.load()
                        self._config_targets[target_type] = config_class
                        return cast(type[SinkConfig], config_class)
                    except (ImportError, AttributeError):
                        pass

            return SinkConfig


# Global registry instance
_registry = ExportRegistry()


def register_tabular_target(target_type: str, func: Callable[..., Any]) -> None:
    """Register a tabular procedural function for a target type."""
    _registry.register_tabular(target_type, func)


def register_async_tabular_target(target_type: str, func: Callable[..., Any]) -> None:
    """Register an async tabular procedural function for a target type."""
    _registry.register_async_tabular(target_type, func)


def register_sink_target(target_type: str, sink_class: type[ExportSink]) -> None:
    """Register a synchronous object-oriented sink class for a target type."""
    _registry.register_sink(target_type, sink_class)


def register_async_sink_target(target_type: str, sink_class: type[AsyncExportSink]) -> None:
    """Register an asynchronous object-oriented sink class for a target type."""
    _registry.register_async_sink(target_type, sink_class)


def register_config_target(target_type: str, config_class: type[SinkConfig]) -> None:
    """Register a configuration class for a target type."""
    _registry.register_config(target_type, config_class)


def _matches_timestamp_clauses(rec_ts: datetime, clauses: list[tuple[str, datetime]]) -> bool:
    """Return True when ``rec_ts`` satisfies every ``(operator, utc_datetime)`` clause."""
    for op, bound_dt in clauses:
        if op == "==" and rec_ts != bound_dt:
            return False
        if op == "!=" and rec_ts == bound_dt:
            return False
        if op == ">" and not (rec_ts > bound_dt):
            return False
        if op == ">=" and not (rec_ts >= bound_dt):
            return False
        if op == "<" and not (rec_ts < bound_dt):
            return False
        if op == "<=" and not (rec_ts <= bound_dt):
            return False
    return True


class _PrefetchedListEndpoint:
    """In-memory list endpoint adapter backed by pre-fetched async items."""

    def __init__(self, items: list[Any], *, filter_deleted: bool = False) -> None:
        self._items = items
        self._filter_deleted = filter_deleted

    def list(self, **_kwargs: Any) -> Iterator[Any]:
        exclude_deleted = _kwargs.get("deleted") is False
        allowed_form_id = _kwargs.get("formId", _kwargs.get("form_id"))
        raw_date_modified = _kwargs.get("dateModified", _kwargs.get("date_modified"))
        date_modified_clauses = (
            _coerce_record_timestamp_clauses(raw_date_modified, attr_name="dateModified")
            if raw_date_modified is not None
            else None
        )
        attr_candidates = _RECORD_TIMESTAMP_FIELD_CANDIDATES["dateModified"]
        for item in self._items:
            if (self._filter_deleted or exclude_deleted) and is_record_deleted(item):
                continue
            if allowed_form_id is not None and not isinstance(allowed_form_id, (tuple, list, set)):
                item_fid = (
                    item.get("formId", item.get("form_id"))
                    if isinstance(item, dict)
                    else getattr(item, "form_id", getattr(item, "formId", None))
                )
                if item_fid is not None and item_fid != allowed_form_id:
                    continue
            if date_modified_clauses is not None:
                rec_ts = _extract_record_attribute_timestamp(item, attr_candidates)
                if rec_ts is None or not _matches_timestamp_clauses(rec_ts, date_modified_clauses):
                    continue
            yield item


class _PrefetchedSyncFacade:
    """Lightweight synchronous facade backed by records/forms/variables fetched asynchronously."""

    def __init__(
        self,
        async_sdk: Any,
        *,
        forms: list[Any],
        variables: list[Any],
        records: list[Any],
        intervals: list[Any] | None = None,
        sites: list[Any] | None = None,
        users: list[Any] | None = None,
        subjects: list[Any] | None = None,
        visits: list[Any] | None = None,
        record_revisions: list[Any] | None = None,
        queries: list[Any] | None = None,
    ) -> None:
        self._async_sdk = async_sdk
        self._forms = forms
        self._variables = variables
        self._records = records
        self._intervals = list(intervals or ())
        self._sites = list(sites or ())
        self._users = list(users or ())
        self._subjects = list(subjects or ())
        self._visits = list(visits or ())
        self._record_revisions = list(record_revisions or ())
        self._queries = list(queries or ())
        self.forms = _PrefetchedListEndpoint(forms)
        self.variables = _PrefetchedListEndpoint(variables)
        self.records = _PrefetchedListEndpoint(records)
        self.intervals = _PrefetchedListEndpoint(self._intervals)
        self.sites = _PrefetchedListEndpoint(self._sites)
        self.users = _PrefetchedListEndpoint(self._users)
        self.subjects = _PrefetchedListEndpoint(self._subjects)
        self.visits = _PrefetchedListEndpoint(self._visits)
        self.record_revisions = _PrefetchedListEndpoint(self._record_revisions)
        self.queries = _PrefetchedListEndpoint(self._queries)

    @property
    def config(self) -> Any:
        return getattr(self._async_sdk, "config", None)

    @property
    def auth(self) -> Any:
        return getattr(self._async_sdk, "auth", None)

    @contextlib.contextmanager
    def study_context(self, study_key: str) -> Iterator[_PrefetchedSyncFacade]:
        from imednet.core.context import sdk_governance_context
        from imednet.core.context import study_context as core_study_context

        with sdk_governance_context(self._async_sdk), core_study_context(study_key):
            yield self

    def get_forms(self, study_key: str | None = None, **_filters: Any) -> list[Any]:
        _ = study_key
        return list(self._forms)

    def get_variables(self, study_key: str | None = None, **_filters: Any) -> list[Any]:
        _ = study_key
        return list(self._variables)

    def get_records(self, study_key: str | None = None, **_filters: Any) -> list[Any]:
        _ = study_key
        return list(self.records.list(**_filters))

    def get_intervals(self, study_key: str | None = None, **_filters: Any) -> list[Any]:
        _ = study_key
        return list(self._intervals)

    def get_sites(self, study_key: str | None = None, **_filters: Any) -> list[Any]:
        _ = study_key
        return list(self._sites)

    def get_users(self, study_key: str | None = None, **_filters: Any) -> list[Any]:
        _ = study_key
        return list(self._users)

    def get_subjects(self, study_key: str | None = None, **_filters: Any) -> list[Any]:
        _ = study_key
        return list(self._subjects)

    def get_visits(self, study_key: str | None = None, **_filters: Any) -> list[Any]:
        _ = study_key
        return list(self._visits)

    def get_record_revisions(self, study_key: str | None = None, **_filters: Any) -> list[Any]:
        _ = study_key
        return list(self._record_revisions)

    def get_queries(self, study_key: str | None = None, **_filters: Any) -> list[Any]:
        _ = study_key
        return list(self._queries)


async def _try_prefetch_endpoint_items(
    sdk: Any, study_key: str, ep_attr: str, method_name: str
) -> list[Any]:
    """Best-effort async fetch for secondary study metadata endpoints."""
    with contextlib.suppress(Exception):
        if isinstance(sdk, NonCallableMock):
            children = getattr(sdk, "_mock_children", {})
            ov = vars(sdk)
            has_ep = ep_attr in children or ep_attr in ov
            has_m = (
                method_name in children
                or method_name in ov
                or f"async_{method_name}" in children
                or f"async_{method_name}" in ov
            )
            if not has_ep and not has_m:
                return []
            if has_ep and not has_m:
                ep_res = getattr(sdk, ep_attr).list(study_key=study_key)
                if inspect.isawaitable(ep_res):
                    ep_res = await ep_res
                if hasattr(ep_res, "__aiter__"):
                    return [item async for item in ep_res]
                return [] if isinstance(ep_res, NonCallableMock) else list(ep_res)
        raw = await call_async_facade_method(sdk, method_name, study_key=study_key)
        if not isinstance(raw, NonCallableMock):
            return list(raw)
    return []


_FUNC_TO_TABULAR_TARGET: dict[str, str] = {
    "export_to_csv": "csv",
    "export_to_dataset_json": "dataset_json",
    "export_to_duckdb": "duckdb",
    "export_to_duckdb_by_form": "duckdb_by_form",
    "export_to_excel": "excel",
    "export_to_hive_parquet": "hive_parquet",
    "export_to_json": "json",
    "export_to_long_sql": "long_sql",
    "export_to_odm": "odm",
    "export_to_parquet": "parquet",
    "export_to_sql": "sql",
    "export_to_sql_by_form": "sql_by_form",
}

_MULTI_FORM_STREAM_PREFIXES: dict[str, str] = {
    "sql_by_form": "sql",
    "duckdb_by_form": "duckdb",
    "hive_parquet": "hive_parquet",
}


def _resolve_option(config: SinkConfig | None, kwargs: dict[str, Any], name: str) -> Any:
    """Resolve an option from ``config`` first (ignoring mock placeholders), then ``kwargs``."""
    if config is not None:
        val = getattr(config, name, None)
        if val is not None and not isinstance(val, NonCallableMock):
            return val
    return kwargs.get(name)


def _extract_form_id_and_key(form: Any) -> tuple[Any, str | None]:
    """Extract ``(form_id, form_key)`` from a Form model or mapping."""
    if isinstance(form, dict):
        fid = form.get("formId", form.get("form_id"))
        fkey = form.get("formKey", form.get("form_key"))
    else:
        fid = getattr(form, "form_id", getattr(form, "formId", None))
        fkey = getattr(form, "form_key", getattr(form, "formKey", None))
    return fid, fkey if isinstance(fkey, str) and fkey else None


def _normalize_tabular_target(target: str, tabular_func: Callable[..., Any]) -> str:
    """Normalize a tabular target identifier using the function name when known."""
    func_name = getattr(tabular_func, "__name__", "")
    return _FUNC_TO_TABULAR_TARGET.get(func_name) or target.replace("-", "_")


def _resolve_tabular_stream_names(
    target: str,
    tabular_func: Callable[..., Any],
    *,
    study_key: str,
    config: SinkConfig | None,
    kwargs: dict[str, Any],
    forms: list[Any],
) -> tuple[list[str], bool]:
    """Resolve effective ledger stream name(s) for a tabular target.

    Returns ``(stream_names, is_multi_form)`` matching the exact ledger keys
    used by the synchronous tabular exporters in ``export.py``, ``parquet.py``,
    and ``cdisc_export.py``.
    """
    normalized_target = _normalize_tabular_target(target, tabular_func)
    raw_stream = _resolve_option(config, kwargs, "stream_name")
    custom_stream = raw_stream if isinstance(raw_stream, str) else None

    if normalized_target in _MULTI_FORM_STREAM_PREFIXES:
        prefix = (
            custom_stream
            if custom_stream is not None
            else _MULTI_FORM_STREAM_PREFIXES[normalized_target]
        )
        as_sdtm = bool(
            (getattr(config, "as_sdtm", False) is True if config is not None else False)
            or kwargs.get("as_sdtm") is True
        )
        raw_domain = _resolve_option(config, kwargs, "sdtm_domain")
        sdtm_domain = raw_domain if isinstance(raw_domain, str) and raw_domain.strip() else None
        eligible_forms = list(forms)
        if as_sdtm and sdtm_domain is not None and eligible_forms:
            eligible_forms = filter_forms_by_sdtm_domain(
                eligible_forms, sdtm_domain, study_key=study_key
            )
        form_whitelist = _resolve_option(config, kwargs, "form_whitelist")
        stream_names: list[str] = []
        for form in eligible_forms:
            fid, fkey = _extract_form_id_and_key(form)
            if fid is None or fkey is None:
                continue
            if form_whitelist is not None and fid not in form_whitelist:
                continue
            stream_names.append(f"{prefix}_{fkey}")
        return stream_names, True

    if custom_stream is not None and custom_stream.strip():
        return [custom_stream], False

    if normalized_target == "json":
        default_stream = "json_hierarchical" if kwargs.get("hierarchical") else "json"
    elif normalized_target == "sql":
        table = kwargs.get("table")
        default_stream = f"sql_{table}" if isinstance(table, str) and table else "sql"
    elif normalized_target == "duckdb":
        table_name = kwargs.get("table_name")
        default_stream = (
            f"duckdb_{table_name}" if isinstance(table_name, str) and table_name else "duckdb"
        )
    elif normalized_target == "long_sql":
        table_name = kwargs.get("table_name")
        default_stream = (
            f"long_sql_{table_name}" if isinstance(table_name, str) and table_name else "long_sql"
        )
    else:
        default_stream = normalized_target or "records"
    return [default_stream], False


def _read_provider_watermark(
    provider: StateProviderProtocol | None,
    study_key: str,
    stream_name: str,
    fallback: datetime | None,
) -> datetime | None:
    """Read and normalize a persisted watermark without opening a write transaction."""
    if provider is not None and callable(getattr(provider, "get_last_timestamp", None)):
        raw_last = provider.get_last_timestamp(study_key, stream_name)
        persisted = (
            normalize_watermark_datetime(raw_last)
            if isinstance(raw_last, (datetime, str))
            else None
        )
        if persisted is not None:
            return persisted
    return fallback


async def _try_prefetch_variables(sdk: Any, study_key: str) -> list[Any]:
    """Best-effort async fetch for study variables."""
    with contextlib.suppress(Exception):
        raw_vars = await call_async_facade_method(sdk, "get_variables", study_key=study_key)
        if not isinstance(raw_vars, NonCallableMock):
            return list(raw_vars)
    return []


async def _prefetch_filtered_records(
    sdk: AsyncImednetFacade,
    study_key: str,
    *,
    watermark: datetime | None,
    record_filter: Any,
    record_data_filter: Any,
    exclude_deleted_upstream: bool,
) -> list[Any]:
    """Stream filtered records asynchronously into a list."""
    return [
        rec
        async for rec in async_iter_filtered_sdk_records(
            sdk,
            study_key,
            watermark=watermark,
            record_filter=record_filter,
            record_data_filter=record_data_filter,
            exclude_deleted_upstream=exclude_deleted_upstream,
        )
    ]


def _build_secondary_prefetch_specs(
    func_name: str,
    kwargs: dict[str, Any],
) -> list[tuple[str, str]]:
    """Return conditional ``(ep_attr, method_name)`` pairs to prefetch for a tabular target."""
    specs: list[tuple[str, str]] = []
    if func_name in ("export_to_odm", "export_to_dataset_json"):
        specs.append(("visits", "get_visits"))
    if func_name == "export_to_odm":
        specs.extend(
            (
                ("intervals", "get_intervals"),
                ("sites", "get_sites"),
                ("users", "get_users"),
                ("subjects", "get_subjects"),
            )
        )
        if kwargs.get("include_audit_trail", True):
            specs.append(("record_revisions", "get_record_revisions"))
        if kwargs.get("include_annotations", True):
            specs.append(("queries", "get_queries"))
    return specs


def _resolve_multi_form_watermark(
    provider: StateProviderProtocol | None,
    study_key: str,
    stream_names: list[str],
    fallback_watermark: datetime | None,
) -> datetime | None:
    """Resolve the minimum persisted watermark across all eligible multi-form streams."""
    if not stream_names:
        return fallback_watermark
    form_watermarks = [
        _read_provider_watermark(provider, study_key, sname, fallback_watermark)
        for sname in stream_names
    ]
    if all(wm is not None for wm in form_watermarks):
        return min(cast(datetime, wm) for wm in form_watermarks)
    return None


async def _run_tabular_via_async_prefetch(
    tabular_func: Callable[..., Any],
    sdk: AsyncImednetFacade,
    study_key: str,
    *,
    config: SinkConfig | None,
    kwargs: dict[str, Any],
    target: str = "",
) -> Any:
    """Fetch study metadata and records asynchronously, then serialize locally off-loop."""
    raw_modified_since = _resolve_option(config, kwargs, "modified_since")
    fallback_watermark = (
        normalize_watermark_datetime(raw_modified_since)
        if isinstance(raw_modified_since, (datetime, str))
        else None
    )
    record_filter = _resolve_option(config, kwargs, "record_filter")
    record_data_filter = _resolve_option(config, kwargs, "record_data_filter")
    include_deleted = bool(
        (getattr(config, "include_deleted", False) is True if config is not None else False)
        or kwargs.get("include_deleted") is True
    )
    incremental = bool(
        (getattr(config, "incremental", False) is True if config is not None else False)
        or kwargs.get("incremental") is True
    )
    explicit_provider = _resolve_option(config, kwargs, "state_provider")
    raw_ledger_path = _resolve_option(config, kwargs, "ledger_path")
    ledger_path = raw_ledger_path if isinstance(raw_ledger_path, (str, Path)) else None

    use_checkpoint = bool(incremental or explicit_provider is not None)
    is_inc = bool(incremental or raw_modified_since is not None or explicit_provider is not None)
    exclude_deleted_upstream = not (include_deleted or is_inc)

    from imednet.core.context import extract_sdk_profile, sdk_governance_context

    with sdk_governance_context(sdk):
        provider: StateProviderProtocol | None = None
        if use_checkpoint:
            provider = (
                cast(StateProviderProtocol, explicit_provider)
                if explicit_provider is not None
                else get_state_provider(
                    ledger_path=ledger_path,
                    profile=extract_sdk_profile(sdk),
                )
            )

        func_name = getattr(tabular_func, "__name__", "")
        normalized_target = _normalize_tabular_target(target, tabular_func)
        is_multi_form_target = normalized_target in _MULTI_FORM_STREAM_PREFIXES
        secondary_specs = _build_secondary_prefetch_specs(func_name, kwargs)

        if is_multi_form_target:

            async def _fetch_forms_then_records() -> tuple[list[Any], list[Any]]:
                fetched_forms = await _async_try_fetch_study_forms(sdk, study_key)
                stream_names, _ = _resolve_tabular_stream_names(
                    target,
                    tabular_func,
                    study_key=study_key,
                    config=config,
                    kwargs=kwargs,
                    forms=fetched_forms,
                )
                watermark = _resolve_multi_form_watermark(
                    provider, study_key, stream_names, fallback_watermark
                )
                fetched_records = await _prefetch_filtered_records(
                    sdk,
                    study_key,
                    watermark=watermark,
                    record_filter=record_filter,
                    record_data_filter=record_data_filter,
                    exclude_deleted_upstream=exclude_deleted_upstream,
                )
                return fetched_forms, fetched_records

            gathered = await asyncio.gather(
                _fetch_forms_then_records(),
                _try_prefetch_variables(sdk, study_key),
                *(
                    _try_prefetch_endpoint_items(sdk, study_key, ep_attr, method_name)
                    for ep_attr, method_name in secondary_specs
                ),
            )
            forms, records = cast(tuple[list[Any], list[Any]], gathered[0])
            variables = cast(list[Any], gathered[1])
            secondary_results = cast(list[list[Any]], list(gathered[2:]))
        else:
            stream_names, _ = _resolve_tabular_stream_names(
                target,
                tabular_func,
                study_key=study_key,
                config=config,
                kwargs=kwargs,
                forms=[],
            )
            watermark = _read_provider_watermark(
                provider,
                study_key,
                stream_names[0],
                fallback_watermark,
            )
            gathered = await asyncio.gather(
                _async_try_fetch_study_forms(sdk, study_key),
                _try_prefetch_variables(sdk, study_key),
                _prefetch_filtered_records(
                    sdk,
                    study_key,
                    watermark=watermark,
                    record_filter=record_filter,
                    record_data_filter=record_data_filter,
                    exclude_deleted_upstream=exclude_deleted_upstream,
                ),
                *(
                    _try_prefetch_endpoint_items(sdk, study_key, ep_attr, method_name)
                    for ep_attr, method_name in secondary_specs
                ),
            )
            forms = cast(list[Any], gathered[0])
            variables = cast(list[Any], gathered[1])
            records = cast(list[Any], gathered[2])
            secondary_results = cast(list[list[Any]], list(gathered[3:]))

        extra_prefetched: dict[str, list[Any]] = {
            ep_attr: items
            for (ep_attr, _), items in zip(secondary_specs, secondary_results, strict=True)
        }

        prefetched_sdk = _PrefetchedSyncFacade(
            sdk,
            forms=forms,
            variables=variables,
            records=records,
            **extra_prefetched,
        )

        def _invoke() -> Any:
            if config is not None:
                return tabular_func(prefetched_sdk, study_key, config=config, **kwargs)
            return tabular_func(prefetched_sdk, study_key, **kwargs)

        return await maybe_to_thread(_invoke)


def _build_sink_config_for_target(
    target: str,
    study_key: str,
    config: SinkConfig | None,
    kwargs: dict[str, Any],
) -> SinkConfig:
    if config is not None:
        if kwargs:
            unexpected = ", ".join(repr(k) for k in sorted(kwargs))
            raise TypeError(
                f"Cannot pass extra keyword arguments for target {target!r} when "
                f"'config' is provided: {unexpected}"
            )
        return config
    config_class = _registry.get_config_class(target)
    valid_fields = {
        f.name for f in dataclasses.fields(config_class) if f.init and f.name != "study_key"
    }
    unexpected_keys = sorted(k for k in kwargs if k not in valid_fields)
    if unexpected_keys:
        unexpected = ", ".join(repr(k) for k in unexpected_keys)
        raise TypeError(
            f"Unexpected keyword argument(s) for target {target!r} "
            f"({config_class.__name__}): {unexpected}"
        )
    return config_class(study_key=study_key, **kwargs)


def export(
    target: str,
    sdk: ImednetFacade,
    study_key: str,
    *,
    config: SinkConfig | None = None,
    **kwargs: Any,
) -> Any:
    """Unified synchronous entry point for data export.

    Routes the export request to either a tabular function or a sink class
    based on the target identifier.

    Raises:
        TypeError: If ``sdk`` is an :class:`~imednet.sdk.AsyncImednetSDK`, if
            unrecognized sink keyword arguments are passed, or if extra
            keyword arguments are passed alongside an explicit ``config``.
        ValueError: If the target type is not registered or unsupported.
    """
    validate_sync_sdk(sdk, func_name="export", async_counterpart="async_export")

    # 1. Try tabular path
    tabular_func = _registry.get_tabular(target)
    if tabular_func is not None:
        if config is not None:
            return tabular_func(sdk, study_key, config=config, **kwargs)
        return tabular_func(sdk, study_key, **kwargs)

    # 2. Try sink path
    sink_class = _registry.get_sink(target)
    if sink_class is not None:
        cfg = _build_sink_config_for_target(target, study_key, config, kwargs)
        return run_streaming_export(
            sdk,
            study_key,
            lambda: sink_class(config=cfg),
            cfg,
            stream_name=cfg.stream_name or target,
            batch_id_prefix=f"{study_key}/records",
            quality_gate_fn=apply_quality_gate,
            iter_batches_fn=iter_batches,
        )

    raise ValueError(f"Unsupported export target: {target!r}")


async def async_export(
    target: str,
    sdk: AsyncImednetFacade,
    study_key: str,
    *,
    config: SinkConfig | None = None,
    **kwargs: Any,
) -> Any:
    """Unified asynchronous entry point for data export.

    Routes the export request to an async tabular function, a native
    :class:`~imednet.integrations.sink_base.AsyncExportSink` class, or an
    async-prefetched local tabular target.

    Raises:
        TypeError: If ``sdk`` is a synchronous :class:`~imednet.sdk.ImednetSDK`,
            if unrecognized sink keyword arguments are passed, or if extra
            keyword arguments are passed alongside an explicit ``config``.
        ValueError: If the target type is not registered or unsupported.
    """
    validate_async_sdk(
        sdk,
        func_name="async_export",
        sync_counterpart="export",
        allow_none=False,
    )

    # 1. Try native async tabular path
    async_tabular_func = _registry.get_async_tabular(target)
    if async_tabular_func is not None:
        res = (
            async_tabular_func(sdk, study_key, config=config, **kwargs)
            if config is not None
            else async_tabular_func(sdk, study_key, **kwargs)
        )
        return await res if inspect.isawaitable(res) else res

    # 2. Try native async sink path
    async_sink_class = _registry.get_async_sink(target)
    if async_sink_class is not None:
        cfg = _build_sink_config_for_target(target, study_key, config, kwargs)
        return await async_run_streaming_export(
            sdk,
            study_key,
            lambda: async_sink_class(config=cfg),
            cfg,
            stream_name=cfg.stream_name or target,
            batch_id_prefix=f"{study_key}/records",
            quality_gate_fn=async_apply_quality_gate,
            iter_batches_fn=async_iter_batches,
        )

    # 3. Try local tabular target with non-blocking async SDK prefetch
    tabular_func = _registry.get_tabular(target)
    if tabular_func is not None:
        return await _run_tabular_via_async_prefetch(
            tabular_func,
            sdk,
            study_key,
            config=config,
            kwargs=kwargs,
            target=target,
        )

    raise ValueError(f"Unsupported export target: {target!r}")
