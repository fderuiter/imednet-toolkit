"""Airflow operator for exporting study records."""

from __future__ import annotations

import inspect
import logging
import uuid
import warnings
from collections.abc import Mapping, Sequence
from contextlib import closing
from typing import Any
from urllib.parse import quote_plus, urlsplit

from imednet import ImednetSDK
from imednet.spi import sink_base
from imednet.spi.sinks import redact_uri
from imednet.spi.utils import extract_sdk_profile, redact_sensitive_text

from .. import export
from .._airflow_compat import AirflowException, BaseOperator, Context
from .._guards import (
    has_embedded_uri_credentials,
    has_inline_secret_tokens,
    validate_resolved_study_key,
)
from ..hooks import ImednetHook
from . import _stream_naming

logger = logging.getLogger(__name__)

# Fallback mapping for tabular exports if the user explicitly needs them or backward compatibility
_TABULAR_EXPORTS = {
    "csv": export.export_to_csv,
    "dataset_json": export.export_to_dataset_json,
    "parquet": export.export_to_parquet,
    "hive_parquet": export.export_to_hive_parquet,
    "excel": export.export_to_excel,
    "json": export.export_to_json,
    "odm": export.export_to_odm,
    "sql": export.export_to_sql,
    "sql_by_form": export.export_to_sql_by_form,
    "long_sql": export.export_to_long_sql,
    "duckdb": export.export_to_duckdb,
    "duckdb_by_form": export.export_to_duckdb_by_form,
}

_SINK_DESTINATIONS = frozenset({"snowflake", "neo4j", "mongodb"})
_KNOWN_DESTINATIONS = frozenset(_TABULAR_EXPORTS) | _SINK_DESTINATIONS


def _normalize_target_token(raw: str) -> str:
    """Normalize a ``destination`` or legacy ``export_func`` token to a canonical target name."""
    token = str(raw).strip().lower()
    if token.startswith("export_to_"):
        token = token.removeprefix("export_to_").strip()
    elif token.startswith("export-to-"):
        token = token.removeprefix("export-to-").strip()
    alias = token.replace("-", "_")
    if alias in _KNOWN_DESTINATIONS:
        return alias
    return token


_SECRET_EXPORT_KEYS = frozenset(
    {
        "access_token",
        "api_key",
        "auth",
        "auth_token",
        "authorization",
        "client_secret",
        "credentials",
        "oidc_token",
        "passphrase",
        "passwd",
        "password",
        "private_key",
        "private_key_passphrase",
        "pwd",
        "refresh_token",
        "secret",
        "secret_key",
        "security_key",
        "token",
        "x-api-key",
        "x-imn-security-key",
    }
)

_TABULAR_OPTION_DEFAULTS: dict[str, Any] = {
    "batch_size": 500,
    "max_retries": 3,
    "idempotent": True,
    "mask_phi": True,
    "quality_gate_enabled": False,
    "min_schema_readiness_score": 100.0,
    "allow_schema_errors": False,
    "as_sdtm": False,
    "sdtm_domain": None,
    "standards_profile": None,
    "min_standards_score": None,
    "unconfigured_domain_policy": None,
    "allow_standards_errors": False,
    "naming_convention": None,
}


def _is_allowed_auth_none(key_norm: str, item: Any) -> bool:
    """Return True when ``export_kwargs`` explicitly disables auth via ``auth='none'``."""
    return key_norm == "auth" and isinstance(item, str) and item.strip().lower() == "none"


def _validate_no_secrets_in_value(
    value: Any,
    *,
    field_name: str = "export_kwargs",
    check_secret_keys: bool | None = None,
) -> None:
    """Reject secret keys or embedded credentials in templated operator fields."""
    enforce_keys = field_name == "export_kwargs" if check_secret_keys is None else check_secret_keys
    if isinstance(value, str):
        if has_embedded_uri_credentials(value):
            raise AirflowException(
                f"Plaintext URI credentials are not allowed in '{field_name}'. "
                "Configure an Airflow Connection and pass 'destination_conn_id' instead."
            )
        if has_inline_secret_tokens(value):
            raise AirflowException(
                f"Embedded credentials or secret tokens are not allowed in '{field_name}'. "
                "Configure an Airflow Connection instead."
            )
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            key_norm = str(key).strip().lower()
            if (
                enforce_keys
                and key_norm in _SECRET_EXPORT_KEYS
                and not _is_allowed_auth_none(key_norm, item)
            ):
                raise AirflowException(
                    f"Secret key '{key}' is not allowed in '{field_name}'. "
                    "Configure an Airflow Connection and pass 'destination_conn_id' instead."
                )
            _validate_no_secrets_in_value(
                item,
                field_name=field_name,
                check_secret_keys=enforce_keys,
            )
        return
    if isinstance(value, (list, tuple, set)):
        for item in value:
            _validate_no_secrets_in_value(
                item,
                field_name=field_name,
                check_secret_keys=enforce_keys,
            )


def _load_openlineage_types() -> tuple[Any, Any] | None:
    """Lazily import OpenLineage ``OperatorLineage`` and ``Dataset`` when available."""
    try:
        from airflow.providers.openlineage.extractors import OperatorLineage
    except (ImportError, ModuleNotFoundError):
        return None
    try:
        from airflow.providers.common.compat.openlineage.facet import Dataset
    except (ImportError, ModuleNotFoundError):
        try:
            from openlineage.client.event_v2 import Dataset
        except (ImportError, ModuleNotFoundError):
            return None
    if OperatorLineage is None or Dataset is None:
        return None
    return OperatorLineage, Dataset


def _sanitize_lineage_text(value: str) -> str:
    """Redact credentials and sensitive query parameters from OpenLineage identifiers."""
    return redact_sensitive_text(redact_uri(value))


def _lineage_authority(uri: str, *, normalize_sql_scheme: bool = False) -> str:
    """Extract canonical ``scheme://host[:port]`` namespace with zero userinfo or query params."""
    parsed = urlsplit(uri.strip())
    if not parsed.scheme or not parsed.hostname:
        return _sanitize_lineage_text(uri.strip())
    scheme = parsed.scheme.lower()
    if normalize_sql_scheme:
        scheme = scheme.split("+", 1)[0]
        if scheme == "postgresql":
            scheme = "postgres"
    host = parsed.hostname.lower()
    try:
        port = parsed.port
    except ValueError:
        port = None
    authority = f"{host}:{port}" if port is not None else host
    return f"{scheme}://{authority}"


def _inject_uri_credentials(uri: str, user: str | None, password: str | None) -> str:
    """Inject URL-encoded credentials into a credential-free URI when present."""
    if not uri or not user or "://" not in uri or "@" in uri:
        return uri
    scheme, remainder = uri.split("://", 1)
    userinfo = (
        f"{quote_plus(user)}:{quote_plus(password)}@"
        if password is not None
        else f"{quote_plus(user)}@"
    )
    return f"{scheme}://{userinfo}{remainder}"


class _ValidatedExportKwargs(dict[str, Any]):
    """Dictionary wrapper that rejects secret keys or embedded URI credentials on mutation."""

    def __init__(self, initial: Mapping[str, Any] | None = None) -> None:
        """Initialize and validate export keyword arguments."""
        data = dict(initial or {})
        _validate_no_secrets_in_value(data, field_name="export_kwargs")
        super().__init__(data)

    def __setitem__(self, key: str, value: Any) -> None:
        """Validate key and value before setting an item."""
        _validate_no_secrets_in_value({key: value}, field_name="export_kwargs")
        super().__setitem__(key, value)

    def update(self, *args: Any, **kwargs: Any) -> None:
        """Validate all items before updating the mapping."""
        candidate = dict(*args, **kwargs)
        _validate_no_secrets_in_value(candidate, field_name="export_kwargs")
        super().update(candidate)

    def setdefault(self, key: str, default: Any = None) -> Any:
        """Validate default before inserting a missing key."""
        if key not in self:
            _validate_no_secrets_in_value({key: default}, field_name="export_kwargs")
        return super().setdefault(key, default)


_STREAMING_EXPORT_KEYS = (
    "modified_since",
    "record_filter",
    "record_data_filter",
    "include_deleted",
    "incremental",
    "stream_name",
    "ledger_path",
    "state_provider",
)


class ImednetExportOperator(BaseOperator):
    """Unified Airflow operator for exporting study records to any destination."""

    # Fields intended for Airflow `.partial().expand()` runtime mapping.
    mapped_runtime_fields: Sequence[str] = ("study_key", "output_path", "export_kwargs")
    template_fields: Sequence[str] = (
        *mapped_runtime_fields,
        "modified_since",
        "record_filter",
        "record_data_filter",
        "stream_name",
        "imednet_conn_id",
        "destination_conn_id",
    )
    template_fields_renderers = {"export_kwargs": "json"}  # noqa: RUF012
    _explicit_tabular_options: frozenset[str] = frozenset()

    def __new__(cls, *args: Any, **kwargs: Any) -> ImednetExportOperator:
        """Record explicitly supplied operational flags prior to default binding."""
        instance = super().__new__(cls)
        object.__setattr__(
            instance,
            "_explicit_tabular_options",
            frozenset(key for key in (*_TABULAR_OPTION_DEFAULTS, "domain") if key in kwargs),
        )
        return instance

    def __init__(
        self,
        *,
        study_key: str | None = None,
        destination: str | None = None,
        output_path: str | None = None,
        export_func: str | None = None,
        export_kwargs: Mapping[str, Any] | None = None,
        imednet_conn_id: str = "imednet_default",
        destination_conn_id: str | None = None,
        batch_size: int = 500,
        max_retries: int = 3,
        idempotent: bool = True,
        mask_phi: bool = True,
        quality_gate_enabled: bool = False,
        min_schema_readiness_score: float = 100.0,
        allow_schema_errors: bool = False,
        as_sdtm: bool = False,
        domain: str | None = None,
        sdtm_domain: str | None = None,
        standards_profile: str | None = None,
        min_standards_score: float | None = None,
        unconfigured_domain_policy: str | None = None,
        allow_standards_errors: bool = False,
        naming_convention: str | None = None,
        preserve_record_id: bool | None = None,
        modified_since: Any = None,
        record_filter: Any = None,
        record_data_filter: str | None = None,
        include_deleted: bool = False,
        incremental: bool = False,
        stream_name: str | None = None,
        ledger_path: Any = None,
        state_provider: Any = None,
        **kwargs: Any,
    ) -> None:
        """Initialize the operator.

        :param study_key: Optional study key identifier; falls back to the Airflow connection's
            default ``study_key`` at runtime when omitted.
        :param destination: The destination sink format or database.
        :param output_path: The filesystem path or SQL table target to export to (if applicable).
        :param export_func: Deprecated legacy export function name (retained in 1.x; use ``destination`` instead).
        :param export_kwargs: Extra non-secret keyword arguments passed to the sink/export function.
        :param imednet_conn_id: Airflow connection ID to use for iMednet API credentials.
        :param destination_conn_id: Optional Airflow connection ID to resolve destination credentials at runtime.
        :param batch_size: Number of records to read and write per batch.
        :param max_retries: Maximum number of export attempts.
        :param idempotent: Whether the export execution should be safely repeatable, automatically deduplicating or replacing existing outputs as appropriate.
        :param mask_phi: Whether to replace sensitive PHI values with ``***MASKED***`` by default.
        :param quality_gate_enabled: Whether to filter records through the schema readiness quality gate prior to export.
        :param min_schema_readiness_score: Minimum schema readiness score (0-100) required when the quality gate is enabled.
        :param allow_schema_errors: Whether to allow hard schema validation errors when the quality gate is enabled and the record score meets ``min_schema_readiness_score``.
        :param preserve_record_id: Optional override controlling whether ``RECORD_ID`` is retained in SDTM outputs (defaults to retaining it only when ``incremental=True``).
        :param kwargs: Additional Airflow BaseOperator arguments.
        """
        super().__init__(**kwargs)
        if not getattr(self, "task_id", None) and isinstance(kwargs.get("task_id"), str):
            self.task_id = kwargs["task_id"]
        self.study_key = study_key
        self.destination = destination
        self.output_path = output_path
        self.export_func = export_func
        if export_func is not None:
            warnings.warn(
                "'export_func' is deprecated and will be removed in "
                "apache-airflow-providers-imednet 2.0.0; use 'destination' instead.",
                DeprecationWarning,
                stacklevel=2,
            )
        self._validate_target_conflict()
        self.export_kwargs = _ValidatedExportKwargs(export_kwargs)
        self.imednet_conn_id = imednet_conn_id
        self.destination_conn_id = destination_conn_id

        # Common operational parameters
        self.batch_size: int = batch_size
        self.max_retries = max_retries
        self.idempotent = idempotent
        self.mask_phi = mask_phi
        self.quality_gate_enabled = quality_gate_enabled
        self.min_schema_readiness_score = min_schema_readiness_score
        self.allow_schema_errors = allow_schema_errors
        self.domain = domain
        self.sdtm_domain = sdtm_domain if sdtm_domain is not None else domain
        explicit_opts: frozenset[str] = getattr(self, "_explicit_tabular_options", frozenset())
        self.as_sdtm = (
            bool(as_sdtm)
            if "as_sdtm" in explicit_opts and as_sdtm is not None
            else bool(as_sdtm or self.sdtm_domain is not None)
        )
        self.standards_profile = standards_profile
        self.min_standards_score = min_standards_score
        self.unconfigured_domain_policy = unconfigured_domain_policy
        self.allow_standards_errors = allow_standards_errors
        self.naming_convention = naming_convention
        self.preserve_record_id = preserve_record_id
        self.modified_since = modified_since
        self.record_filter = record_filter
        self.record_data_filter = record_data_filter
        self.include_deleted = include_deleted
        self.incremental = incremental
        self.stream_name = stream_name
        self.ledger_path = ledger_path
        self.state_provider = state_provider

    @property
    def study_key(self) -> str | None:
        """Return the configured study key."""
        return getattr(self, "_study_key", None)

    @study_key.setter
    def study_key(self, value: str | None) -> None:
        """Validate and set study_key, rejecting embedded credentials."""
        if value is not None:
            _validate_no_secrets_in_value(value, field_name="study_key")
        self._study_key = value

    @property
    def output_path(self) -> str | None:
        """Return the configured output path."""
        return getattr(self, "_output_path", None)

    @output_path.setter
    def output_path(self, value: str | None) -> None:
        """Validate and set output_path, rejecting embedded URI credentials."""
        if value is not None:
            _validate_no_secrets_in_value(value, field_name="output_path")
        self._output_path = value

    @property
    def modified_since(self) -> Any:
        """Return the configured modified_since watermark."""
        return getattr(self, "_modified_since", None)

    @modified_since.setter
    def modified_since(self, value: Any) -> None:
        """Validate and set modified_since, rejecting embedded credentials."""
        if value is not None:
            _validate_no_secrets_in_value(value, field_name="modified_since")
        self._modified_since = value

    @property
    def record_filter(self) -> Any:
        """Return the configured record_filter."""
        return getattr(self, "_record_filter", None)

    @record_filter.setter
    def record_filter(self, value: Any) -> None:
        """Validate and set record_filter, rejecting embedded credentials."""
        if value is not None:
            _validate_no_secrets_in_value(value, field_name="record_filter")
        self._record_filter = value

    @property
    def record_data_filter(self) -> str | None:
        """Return the configured record_data_filter."""
        return getattr(self, "_record_data_filter", None)

    @record_data_filter.setter
    def record_data_filter(self, value: str | None) -> None:
        """Validate and set record_data_filter, rejecting embedded credentials."""
        if value is not None:
            _validate_no_secrets_in_value(value, field_name="record_data_filter")
        self._record_data_filter = value

    @property
    def stream_name(self) -> str | None:
        """Return the configured stream_name."""
        return getattr(self, "_stream_name", None)

    @stream_name.setter
    def stream_name(self, value: str | None) -> None:
        """Validate and set stream_name, rejecting embedded credentials."""
        if value is not None:
            _validate_no_secrets_in_value(value, field_name="stream_name")
        self._stream_name = value

    @property
    def export_kwargs(self) -> dict[str, Any]:
        """Return validated non-secret export keyword arguments."""
        current = getattr(self, "_export_kwargs", None)
        if current is None:
            current = _ValidatedExportKwargs()
            self._export_kwargs = current
        return current

    @export_kwargs.setter
    def export_kwargs(self, value: Mapping[str, Any] | None) -> None:
        """Validate and store export_kwargs without persisting raw credentials."""
        self._export_kwargs = _ValidatedExportKwargs(value)

    def _validate_templated_attributes(self) -> None:
        """Validate all templated operator attributes prior to execution or lineage emission."""
        for field_name in (
            "study_key",
            "output_path",
            "modified_since",
            "record_filter",
            "record_data_filter",
            "stream_name",
        ):
            val = getattr(self, field_name, None)
            if val is not None:
                _validate_no_secrets_in_value(val, field_name=field_name)
        _validate_no_secrets_in_value(self.export_kwargs, field_name="export_kwargs")

    def _validate_target_conflict(self) -> tuple[str | None, str | None]:
        """Validate and return normalized ``(destination, export_func)`` targets."""
        norm_dest = (
            _normalize_target_token(self.destination) if self.destination is not None else None
        )
        norm_func = (
            _normalize_target_token(self.export_func) if self.export_func is not None else None
        )
        if norm_dest is not None and norm_func is not None and norm_dest != norm_func:
            raise AirflowException(
                f"Conflicting export targets: destination={self.destination!r} resolves to "
                f"{norm_dest!r}, while export_func={self.export_func!r} resolves to "
                f"{norm_func!r}. Configure 'destination' only."
            )
        return norm_dest, norm_func

    def _effective_destination(self) -> str:
        """Return normalized destination identifier from ``destination`` or ``export_func``."""
        norm_dest, norm_func = self._validate_target_conflict()
        if norm_dest is not None:
            return norm_dest
        if norm_func is not None:
            return norm_func
        return "csv"

    def _resolve_custom_export_callable(self) -> Any:
        """Resolve a public callable custom export function from ``export_func`` when present."""
        if self.export_func is None:
            return None
        func_name = str(self.export_func).strip()
        if not func_name or func_name.startswith("_"):
            return None
        candidate = getattr(export, func_name, None)
        if candidate is None or candidate is Any or not callable(candidate):
            return None
        return candidate

    def _unsupported_target_error(self, dest: str) -> AirflowException:
        """Build a validation error naming ``destination`` unless ``export_func`` was configured."""
        if self.export_func is not None:
            return AirflowException(
                f"Unsupported export_func '{self.export_func}'. "
                "Expected a valid destination or public callable export function."
            )
        raw_dest = self.destination if self.destination is not None else dest
        return AirflowException(
            f"Unsupported destination '{raw_dest}'. Expected a valid destination format or sink."
        )

    def _get_sdk(self) -> ImednetSDK:
        """Resolve the SDK client from the configured Airflow connection at execute time."""
        return ImednetHook(self.imednet_conn_id).get_sdk_client()

    def _resolve_study_key(self, *, hook: ImednetHook | None = None) -> str:
        """Resolve and validate ``study_key`` from the operator or Airflow connection default."""
        raw_study_key = self.study_key
        if raw_study_key is None:
            resolved_hook = hook if hook is not None else ImednetHook(self.imednet_conn_id)
            raw_study_key = resolved_hook.get_default_study_key()
        return validate_resolved_study_key(
            raw_study_key,
            conn_id=self.imednet_conn_id,
            parameter_kind="operator parameter",
        )

    def _resolve_destination_connection(self, destination: str) -> dict[str, Any]:
        """Resolve destination credentials at runtime from ``destination_conn_id`` if configured."""
        if not self.destination_conn_id:
            return {}
        return ImednetHook.resolve_destination_connection(self.destination_conn_id, destination)

    def _get_runtime_export_kwargs(self) -> dict[str, Any]:
        """Return a validated defensive copy of export kwargs for mapped task isolation."""
        _validate_no_secrets_in_value(self.export_kwargs, field_name="export_kwargs")
        return dict(self.export_kwargs)

    def _collect_streaming_options(self, runtime_kwargs: Mapping[str, Any]) -> dict[str, Any]:
        """Collect non-default streaming, filtering, and checkpoint options."""
        opts: dict[str, Any] = {}
        defaults: dict[str, Any] = {
            "modified_since": None,
            "record_filter": None,
            "record_data_filter": None,
            "include_deleted": False,
            "incremental": False,
            "stream_name": None,
            "ledger_path": None,
            "state_provider": None,
        }
        for key, default_val in defaults.items():
            attr_val = getattr(self, key, default_val)
            if (
                key in ("modified_since", "stream_name")
                and isinstance(attr_val, str)
                and not attr_val.strip()
            ):
                attr_val = None
            if attr_val != default_val:
                opts[key] = attr_val
            elif key in runtime_kwargs and runtime_kwargs[key] != default_val:
                kw_val = runtime_kwargs[key]
                if (
                    key in ("modified_since", "stream_name")
                    and isinstance(kw_val, str)
                    and not kw_val.strip()
                ):
                    kw_val = None
                if kw_val != default_val:
                    opts[key] = kw_val
        effective_mask_phi = (
            bool(runtime_kwargs["mask_phi"])
            if "mask_phi" in runtime_kwargs
            else bool(getattr(self, "mask_phi", True))
        )
        explicit: frozenset[str] = getattr(self, "_explicit_tabular_options", frozenset())
        if not effective_mask_phi or "mask_phi" in runtime_kwargs or "mask_phi" in explicit:
            opts["mask_phi"] = effective_mask_phi

        resolved_domain = (
            runtime_kwargs.get("sdtm_domain")
            or runtime_kwargs.get("domain")
            or getattr(self, "sdtm_domain", None)
            or getattr(self, "domain", None)
        )
        if "as_sdtm" in runtime_kwargs and runtime_kwargs["as_sdtm"] is not None:
            effective_as_sdtm = bool(runtime_kwargs["as_sdtm"])
        elif "as_sdtm" in explicit:
            effective_as_sdtm = bool(getattr(self, "as_sdtm", False))
        else:
            effective_as_sdtm = bool(getattr(self, "as_sdtm", False) or resolved_domain is not None)
        if effective_as_sdtm or "as_sdtm" in runtime_kwargs or "as_sdtm" in explicit:
            opts["as_sdtm"] = effective_as_sdtm
        if resolved_domain is not None:
            opts["sdtm_domain"] = str(resolved_domain)
        resolved_profile = runtime_kwargs.get(
            "standards_profile", getattr(self, "standards_profile", None)
        )
        if resolved_profile is not None:
            opts["standards_profile"] = str(resolved_profile)
        raw_min_std = runtime_kwargs.get(
            "min_standards_score", getattr(self, "min_standards_score", None)
        )
        if raw_min_std is not None:
            opts["min_standards_score"] = float(raw_min_std)
        resolved_unconf_policy = runtime_kwargs.get(
            "unconfigured_domain_policy",
            getattr(self, "unconfigured_domain_policy", None),
        )
        if resolved_unconf_policy is not None:
            opts["unconfigured_domain_policy"] = str(resolved_unconf_policy)
        effective_allow_std_errors = (
            bool(runtime_kwargs["allow_standards_errors"])
            if "allow_standards_errors" in runtime_kwargs
            else bool(getattr(self, "allow_standards_errors", False))
        )
        if (
            effective_allow_std_errors
            or "allow_standards_errors" in runtime_kwargs
            or "allow_standards_errors" in explicit
        ):
            opts["allow_standards_errors"] = effective_allow_std_errors
        effective_allow_schema_errors = (
            bool(runtime_kwargs["allow_schema_errors"])
            if "allow_schema_errors" in runtime_kwargs
            else bool(getattr(self, "allow_schema_errors", False))
        )
        if (
            effective_allow_schema_errors
            or "allow_schema_errors" in runtime_kwargs
            or "allow_schema_errors" in explicit
        ):
            opts["allow_schema_errors"] = effective_allow_schema_errors
        resolved_convention = runtime_kwargs.get(
            "naming_convention", getattr(self, "naming_convention", None)
        )
        if resolved_convention is not None:
            opts["naming_convention"] = str(resolved_convention)
        raw_preserve_rec_id = runtime_kwargs.get(
            "preserve_record_id", getattr(self, "preserve_record_id", None)
        )
        if raw_preserve_rec_id is not None:
            opts["preserve_record_id"] = bool(raw_preserve_rec_id)
        return opts

    def _default_airflow_stream_name(
        self,
        dest: str,
        *,
        sink_prefix: bool = False,
        context: Context | Mapping[str, Any] | None = None,
        runtime_kwargs: Mapping[str, Any] | None = None,
        conn_settings: Mapping[str, Any] | None = None,
    ) -> str:
        """Return a target-scoped default stream name invariant across mapped task indexes."""
        return _stream_naming.build_default_airflow_stream_name(
            self,
            dest,
            sink_prefix=sink_prefix,
            context=context,
            runtime_kwargs=runtime_kwargs,
            conn_settings=conn_settings,
        )

    def _connection_checkpoint_profile(self) -> str | None:
        """Derive the effective checkpoint profile for this operator's iMednet connection."""
        return _stream_naming.resolve_connection_profile(self)

    def _build_tabular_kwargs(
        self,
        runtime_kwargs: dict[str, Any],
        *,
        dest: str = "records",
        context: Context | Mapping[str, Any] | None = None,
        conn_settings: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Merge operational parameters and deterministic quality-gate state into tabular kwargs."""
        merged = dict(runtime_kwargs)
        if "domain" in merged and "sdtm_domain" not in merged:
            merged["sdtm_domain"] = merged.pop("domain")
        else:
            merged.pop("domain", None)
        explicit: frozenset[str] = getattr(self, "_explicit_tabular_options", frozenset())
        for key, default_val in _TABULAR_OPTION_DEFAULTS.items():
            current_val = getattr(self, key)
            if key not in merged and (key in explicit or current_val != default_val):
                merged[key] = current_val
        if "quality_gate_enabled" in merged:
            merged["quality_gate_enabled"] = bool(merged["quality_gate_enabled"])
        else:
            merged["quality_gate_enabled"] = bool(getattr(self, "quality_gate_enabled", False))
        for key, val in self._collect_streaming_options(runtime_kwargs).items():
            merged.setdefault(key, val)
        use_checkpoint = bool(merged.get("incremental") or merged.get("state_provider") is not None)
        if use_checkpoint:
            if "state_provider" not in merged and "ledger_path" not in merged:
                merged["state_provider"] = sink_base.get_state_provider(
                    provider_name="airflow",
                    profile=self._connection_checkpoint_profile(),
                )
            if "stream_name" not in merged:
                merged["stream_name"] = self._default_airflow_stream_name(
                    dest,
                    context=context,
                    runtime_kwargs=merged,
                    conn_settings=conn_settings,
                )
        return merged

    @staticmethod
    def _filter_callable_kwargs(
        export_callable: Any,
        tabular_kwargs: dict[str, Any],
        *,
        implicit_quality_gate: bool,
    ) -> dict[str, Any]:
        """Omit implicit ``quality_gate_enabled`` only when a custom callable rejects sink kwargs."""
        if not implicit_quality_gate or "quality_gate_enabled" not in tabular_kwargs:
            return tabular_kwargs
        try:
            params = inspect.signature(export_callable).parameters
        except (TypeError, ValueError):
            return tabular_kwargs
        if "quality_gate_enabled" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        ):
            return tabular_kwargs
        filtered = dict(tabular_kwargs)
        filtered.pop("quality_gate_enabled", None)
        return filtered

    def _resolve_sink(self, config: sink_base.SinkConfig, sdk: ImednetSDK | None = None) -> Any:
        """Dynamically load and configure the target sink from the SDK, handling dependencies lazily."""
        dest = self._effective_destination()

        if dest not in _SINK_DESTINATIONS:
            return None

        if sdk is None:
            with closing(self._get_sdk()) as resolved_sdk:
                return self._resolve_sink(config, sdk=resolved_sdk)

        sinks = getattr(sdk, "sinks", None)
        if sinks is None:
            raise AirflowException(
                f"The sinks plugin is required for destination '{dest}' but is not installed. "
                "Please install it using: pip install imednet-plugins-sinks"
            )

        runtime_kwargs = self._get_runtime_export_kwargs()
        conn_settings = self._resolve_destination_connection(dest)
        stream_opts = self._collect_streaming_options(runtime_kwargs)
        if not config.mask_phi and "mask_phi" not in stream_opts:
            stream_opts["mask_phi"] = False
        if config.max_buffered_records is not None:
            stream_opts["max_buffered_records"] = config.max_buffered_records

        if dest == "snowflake":
            sink_cls = getattr(sinks, "SnowflakeExportSink", None)
            config_cls = getattr(sinks, "SnowflakeSinkConfig", None)
            if sink_cls is None or config_cls is None:
                raise AirflowException(
                    "Snowflake sink is not available in the installed sinks plugin. "
                    "Please install the required sink dependencies: pip install 'imednet-plugins-sinks[snowflake]'"
                )
            hard_delete_kw: dict[str, Any] = {}
            if "hard_delete" in runtime_kwargs and runtime_kwargs["hard_delete"] is not None:
                hard_delete_kw["hard_delete"] = runtime_kwargs["hard_delete"]
            elif "hard_delete" in conn_settings and conn_settings["hard_delete"] is not None:
                hard_delete_kw["hard_delete"] = conn_settings["hard_delete"]
            snowflake_config = config_cls(
                study_key=config.study_key,
                batch_size=config.batch_size,
                max_retries=config.max_retries,
                retry_backoff=config.retry_backoff,
                idempotent=config.idempotent,
                extra=config.extra,
                quality_gate_enabled=config.quality_gate_enabled,
                min_schema_readiness_score=config.min_schema_readiness_score,
                account=runtime_kwargs.get("account") or conn_settings.get("account", ""),
                user=runtime_kwargs.get("user") or conn_settings.get("user", ""),
                password=conn_settings.get("password", ""),
                database=runtime_kwargs.get("database") or conn_settings.get("database", ""),
                schema=runtime_kwargs.get("schema") or conn_settings.get("schema", "PUBLIC"),
                warehouse=runtime_kwargs.get("warehouse") or conn_settings.get("warehouse", ""),
                stage=runtime_kwargs.get("stage") or conn_settings.get("stage", ""),
                table=runtime_kwargs.get("table") or conn_settings.get("table", ""),
                stage_prefix=(
                    runtime_kwargs.get("stage_prefix")
                    or runtime_kwargs.get("prefix")
                    or conn_settings.get("stage_prefix", "imednet")
                ),
                prefix=runtime_kwargs.get("prefix"),
                local_staging_dir=(
                    runtime_kwargs.get("local_staging_dir")
                    or conn_settings.get("local_staging_dir")
                ),
                manifest_path=(
                    runtime_kwargs.get("manifest_path") or conn_settings.get("manifest_path")
                ),
                **hard_delete_kw,
                **stream_opts,
            )
            return sink_cls(config=snowflake_config)

        if dest == "neo4j":
            sink_cls = getattr(sinks, "Neo4jExportSink", None)
            config_cls = getattr(sinks, "Neo4jSinkConfig", None)
            if sink_cls is None or config_cls is None:
                raise AirflowException(
                    "Neo4j sink is not available in the installed sinks plugin. "
                    "Please install the required sink dependencies: pip install 'imednet-plugins-sinks[neo4j]'"
                )
            neo4j_auth = (
                ("", "")
                if _is_allowed_auth_none("auth", runtime_kwargs.get("auth"))
                else conn_settings.get("auth", ("", ""))
            )
            neo4j_config = config_cls(
                study_key=config.study_key,
                batch_size=config.batch_size,
                max_retries=config.max_retries,
                retry_backoff=config.retry_backoff,
                idempotent=config.idempotent,
                extra=config.extra,
                quality_gate_enabled=config.quality_gate_enabled,
                min_schema_readiness_score=config.min_schema_readiness_score,
                uri=runtime_kwargs.get("uri") or conn_settings.get("uri", ""),
                auth=neo4j_auth,
                database=runtime_kwargs.get("database") or conn_settings.get("database", "neo4j"),
                **stream_opts,
            )
            return sink_cls(config=neo4j_config)

        if dest == "mongodb":
            sink_cls = getattr(sinks, "MongoDbExportSink", None)
            config_cls = getattr(sinks, "MongoDbSinkConfig", None)
            if sink_cls is None or config_cls is None:
                raise AirflowException(
                    "MongoDB sink is not available in the installed sinks plugin. "
                    "Please install the required sink dependencies: pip install 'imednet-plugins-sinks[mongodb]'"
                )
            kw_uri = runtime_kwargs.get("uri")
            if isinstance(kw_uri, str) and kw_uri:
                mongo_uri = _inject_uri_credentials(
                    kw_uri,
                    conn_settings.get("user"),
                    conn_settings.get("password"),
                )
            else:
                mongo_uri = conn_settings.get("uri", "")
            mongo_config = config_cls(
                study_key=config.study_key,
                batch_size=config.batch_size,
                max_retries=config.max_retries,
                retry_backoff=config.retry_backoff,
                idempotent=config.idempotent,
                extra=config.extra,
                quality_gate_enabled=config.quality_gate_enabled,
                min_schema_readiness_score=config.min_schema_readiness_score,
                uri=mongo_uri,
                database=runtime_kwargs.get("database") or conn_settings.get("database", ""),
                collection=runtime_kwargs.get("collection") or conn_settings.get("collection", ""),
                **stream_opts,
            )
            return sink_cls(config=mongo_config)

        return None

    def _build_openlineage_datasets(self, dataset_cls: Any) -> tuple[list[Any], list[Any]]:
        """Construct redacted OpenLineage source and destination datasets."""
        hook = ImednetHook(self.imednet_conn_id)
        source_namespace = _lineage_authority(hook.get_base_url())
        raw_study_key = self.study_key
        if raw_study_key is None:
            try:
                raw_study_key = hook.get_default_study_key()
            except Exception:
                raw_study_key = None
        source_study = _sanitize_lineage_text(str(raw_study_key or "unknown"))
        inputs = [dataset_cls(namespace=source_namespace, name=f"study.{source_study}.records")]

        dest = self._effective_destination()
        runtime_kwargs = dict(self.export_kwargs)
        try:
            conn_settings = self._resolve_destination_connection(dest)
        except Exception:
            conn_settings = {}

        outputs: list[Any] = []
        if dest == "snowflake":
            account = str(
                runtime_kwargs.get("account") or conn_settings.get("account") or "unknown"
            ).strip()
            raw_ns = account if "://" in account else f"snowflake://{account}"
            namespace = _lineage_authority(raw_ns)
            db = str(runtime_kwargs.get("database") or conn_settings.get("database") or "").strip()
            schema = str(
                runtime_kwargs.get("schema") or conn_settings.get("schema") or "PUBLIC"
            ).strip()
            table = str(
                runtime_kwargs.get("table")
                or conn_settings.get("table")
                or self.output_path
                or source_study
            ).strip()
            name = _sanitize_lineage_text(".".join(part for part in (db, schema, table) if part))
            outputs.append(dataset_cls(namespace=namespace, name=name))
        elif dest == "neo4j":
            raw_uri = str(
                runtime_kwargs.get("uri") or conn_settings.get("uri") or "neo4j://localhost"
            ).strip()
            namespace = _lineage_authority(raw_uri)
            database = str(
                runtime_kwargs.get("database") or conn_settings.get("database") or "neo4j"
            ).strip()
            label = str(
                runtime_kwargs.get("label") or conn_settings.get("label") or source_study
            ).strip()
            name = _sanitize_lineage_text(f"{database}.{label}")
            outputs.append(dataset_cls(namespace=namespace, name=name))
        elif dest == "mongodb":
            raw_uri = str(
                runtime_kwargs.get("uri") or conn_settings.get("uri") or "mongodb://localhost"
            ).strip()
            namespace = _lineage_authority(raw_uri)
            database = str(
                runtime_kwargs.get("database") or conn_settings.get("database") or ""
            ).strip()
            collection = str(
                runtime_kwargs.get("collection") or conn_settings.get("collection") or source_study
            ).strip()
            raw_name = f"{database}.{collection}" if database else collection
            outputs.append(dataset_cls(namespace=namespace, name=_sanitize_lineage_text(raw_name)))
        elif dest in {"duckdb", "duckdb_by_form"}:
            raw_db_path = str(
                self.output_path
                or runtime_kwargs.get("db_path")
                or runtime_kwargs.get("path")
                or conn_settings.get("db_path")
                or ":memory:"
            ).strip()
            safe_db_path = _sanitize_lineage_text(raw_db_path)
            table_target = str(
                runtime_kwargs.get("table_name")
                or runtime_kwargs.get("table")
                or conn_settings.get("table_name")
                or ("forms" if dest == "duckdb_by_form" else "records")
            ).strip()
            raw_name = f"{safe_db_path}.{table_target}" if safe_db_path else table_target
            outputs.append(dataset_cls(namespace="duckdb", name=_sanitize_lineage_text(raw_name)))
        elif dest in {"sql", "sql_by_form", "long_sql"}:
            raw_conn = str(
                conn_settings.get("conn_str")
                or runtime_kwargs.get("conn_str")
                or (
                    self.output_path
                    if isinstance(self.output_path, str) and "://" in self.output_path
                    else ""
                )
                or "sql://database"
            ).strip()
            safe_conn = _sanitize_lineage_text(raw_conn)
            table_target = str(
                (
                    self.output_path
                    if isinstance(self.output_path, str) and "://" not in self.output_path
                    else None
                )
                or runtime_kwargs.get("table")
                or runtime_kwargs.get("table_name")
                or conn_settings.get("table")
                or ("records" if dest == "sql_by_form" else source_study)
            ).strip()
            if safe_conn.startswith("sqlite:"):
                sqlite_path = safe_conn.split(":///", 1)[-1] if ":///" in safe_conn else ":memory:"
                namespace = "sqlite"
                raw_name = f"{sqlite_path}.{table_target}" if sqlite_path else table_target
            elif "://" in raw_conn:
                parsed_sql = urlsplit(raw_conn)
                namespace = _lineage_authority(raw_conn, normalize_sql_scheme=True)
                db_path = parsed_sql.path.lstrip("/")
                raw_name = (
                    f"{db_path}.{table_target}"
                    if db_path and not table_target.startswith(f"{db_path}.")
                    else table_target
                )
            else:
                namespace = "sql"
                raw_name = table_target
            outputs.append(dataset_cls(namespace=namespace, name=_sanitize_lineage_text(raw_name)))
        elif dest == "hive_parquet":
            raw_base_dir = str(
                self.output_path
                or runtime_kwargs.get("base_dir")
                or runtime_kwargs.get("path")
                or conn_settings.get("base_dir")
                or ""
            ).strip()
            if raw_base_dir:
                if "://" in raw_base_dir:
                    parsed_out = urlsplit(raw_base_dir)
                    namespace = _lineage_authority(raw_base_dir)
                    name = parsed_out.path.lstrip("/") or _sanitize_lineage_text(raw_base_dir)
                else:
                    namespace = "file"
                    name = _sanitize_lineage_text(raw_base_dir)
                outputs.append(dataset_cls(namespace=namespace, name=_sanitize_lineage_text(name)))
        elif self.output_path:
            raw_target = str(self.output_path)
            if "://" in raw_target:
                parsed_out = urlsplit(raw_target)
                namespace = _lineage_authority(raw_target)
                name = parsed_out.path.lstrip("/") or _sanitize_lineage_text(raw_target)
            else:
                namespace = "file"
                name = _sanitize_lineage_text(raw_target)
            outputs.append(dataset_cls(namespace=namespace, name=_sanitize_lineage_text(name)))

        return inputs, outputs

    def get_openlineage_facets_on_start(self) -> Any:
        """Return OpenLineage source and destination datasets prior to execution."""
        lineage_types = _load_openlineage_types()
        if lineage_types is None:
            return None
        operator_lineage_cls, dataset_cls = lineage_types
        inputs, outputs = self._build_openlineage_datasets(dataset_cls)
        return operator_lineage_cls(inputs=inputs, outputs=outputs)

    def get_openlineage_facets_on_complete(self, task_instance: Any = None) -> Any:
        """Return OpenLineage source and destination datasets after execution completes."""
        _ = task_instance
        lineage_types = _load_openlineage_types()
        if lineage_types is None:
            return None
        operator_lineage_cls, dataset_cls = lineage_types
        inputs, outputs = self._build_openlineage_datasets(dataset_cls)
        return operator_lineage_cls(inputs=inputs, outputs=outputs)

    def execute(self, context: Context) -> str | None:
        """Execute the export task."""
        _ = context
        # Validate templated fields at runtime prior to any export work.
        self._validate_templated_attributes()
        resolved_study_key: str | None = None
        if self.study_key is not None:
            resolved_study_key = self._resolve_study_key()
        runtime_kwargs = self._get_runtime_export_kwargs()
        # Resolve destination early to fail fast on invalid configs before opening an SDK client.
        dest = self._effective_destination()

        export_callable = None
        if dest in _TABULAR_EXPORTS:
            candidate = getattr(export, f"export_to_{dest}", _TABULAR_EXPORTS[dest])
            if candidate is not Any and callable(candidate):
                export_callable = candidate
        elif dest not in _SINK_DESTINATIONS:
            export_callable = self._resolve_custom_export_callable()

        if export_callable is None and dest not in _SINK_DESTINATIONS:
            raise self._unsupported_target_error(dest)

        hook: ImednetHook | None = None
        if resolved_study_key is None:
            hook = ImednetHook(self.imednet_conn_id)
            resolved_study_key = self._resolve_study_key(hook=hook)

        stream_opts = self._collect_streaming_options(runtime_kwargs)
        sink_stream_opts = {
            k: v for k, v in stream_opts.items() if k not in ("mask_phi", "allow_schema_errors")
        }

        config = sink_base.SinkConfig(
            study_key=resolved_study_key,
            batch_size=int(runtime_kwargs.get("batch_size", self.batch_size)),
            max_buffered_records=runtime_kwargs.get("max_buffered_records"),
            max_retries=int(runtime_kwargs.get("max_retries", self.max_retries)),
            retry_backoff=float(runtime_kwargs.get("retry_backoff", 1.0)),
            idempotent=bool(runtime_kwargs.get("idempotent", self.idempotent)),
            mask_phi=bool(runtime_kwargs.get("mask_phi", self.mask_phi)),
            extra=runtime_kwargs,
            quality_gate_enabled=bool(
                runtime_kwargs.get("quality_gate_enabled", self.quality_gate_enabled)
            ),
            min_schema_readiness_score=float(
                runtime_kwargs.get(
                    "min_schema_readiness_score",
                    self.min_schema_readiness_score,
                )
            ),
            allow_schema_errors=bool(
                runtime_kwargs.get("allow_schema_errors", self.allow_schema_errors)
            ),
            **sink_stream_opts,
        )

        sdk_client = (
            hook.get_sdk_client()
            if hook is not None
            and "_get_sdk" not in self.__dict__
            and getattr(type(self), "_get_sdk", None)
            is getattr(ImednetExportOperator, "_get_sdk", None)
            else self._get_sdk()
        )
        with closing(sdk_client) as sdk:
            sink = None
            if export_callable is None:
                sink = self._resolve_sink(config, sdk=sdk)
                if not sink:
                    raise self._unsupported_target_error(dest)

            if sink:
                run_token = uuid.uuid4().hex[:12]
                if isinstance(context, Mapping):
                    raw_run_id = context.get("run_id") or context.get("ts_nodash")
                    if isinstance(raw_run_id, str) and raw_run_id.strip():
                        run_token = f"{raw_run_id.strip()}/{uuid.uuid4().hex[:8]}"
                conn_profile = extract_sdk_profile(sdk)
                if conn_profile is None:
                    conn_profile = self._connection_checkpoint_profile()
                default_sink_stream = self._default_airflow_stream_name(
                    dest,
                    sink_prefix=True,
                    context=context,
                    runtime_kwargs=runtime_kwargs,
                )
                default_provider_name = "file" if config.ledger_path is not None else "airflow"
                if config.stream_name is None and (
                    config.incremental or config.state_provider is not None
                ):
                    seeded_sink_ts = _stream_naming.seed_pre_upgrade_watermark(
                        self,
                        dest=dest,
                        scoped_stream=default_sink_stream,
                        state_provider=config.state_provider,
                        ledger_path=config.ledger_path,
                        default_provider_name=default_provider_name,
                        study_key=resolved_study_key,
                        profile=conn_profile,
                    )
                    if seeded_sink_ts is not None and config.modified_since is None:
                        config.modified_since = seeded_sink_ts
                sink_base.run_streaming_export(
                    sdk,
                    resolved_study_key,
                    sink,
                    config,
                    stream_name=default_sink_stream,
                    batch_id_prefix=f"{resolved_study_key}/batch/{run_token}",
                    quality_gate_fn=sink_base.apply_quality_gate,
                    default_provider_name=default_provider_name,
                    state_profile=conn_profile,
                )
            else:
                # Execution path for tabular functions (dispatch via getattr so test mocks are preserved)
                if export_callable is None:
                    raise self._unsupported_target_error(dest)

                explicit_opts: frozenset[str] = getattr(
                    self, "_explicit_tabular_options", frozenset()
                )
                implicit_gate = (
                    "quality_gate_enabled" not in runtime_kwargs
                    and "quality_gate_enabled" not in explicit_opts
                    and not bool(getattr(self, "quality_gate_enabled", False))
                )
                built_tabular_kwargs = self._build_tabular_kwargs(
                    runtime_kwargs,
                    dest=dest,
                    context=context,
                )
                if (
                    "stream_name" not in stream_opts
                    and "stream_name" in built_tabular_kwargs
                    and (
                        built_tabular_kwargs.get("incremental")
                        or built_tabular_kwargs.get("state_provider") is not None
                    )
                ):
                    default_tab_provider = (
                        "file" if built_tabular_kwargs.get("ledger_path") is not None else "airflow"
                    )
                    seeded_tab_ts = _stream_naming.seed_pre_upgrade_watermark(
                        self,
                        dest=dest,
                        scoped_stream=str(built_tabular_kwargs["stream_name"]),
                        state_provider=built_tabular_kwargs.get("state_provider"),
                        ledger_path=built_tabular_kwargs.get("ledger_path"),
                        default_provider_name=default_tab_provider,
                        study_key=resolved_study_key,
                        profile=self._connection_checkpoint_profile(),
                    )
                    if seeded_tab_ts is not None and "modified_since" not in built_tabular_kwargs:
                        built_tabular_kwargs["modified_since"] = seeded_tab_ts
                tabular_kwargs = self._filter_callable_kwargs(
                    export_callable,
                    built_tabular_kwargs,
                    implicit_quality_gate=implicit_gate,
                )
                if dest == "duckdb_by_form":
                    conn_settings = self._resolve_destination_connection(dest)
                    tabular_kwargs.pop("table_name", None)
                    tabular_kwargs.pop("table", None)
                    db_path_arg = (
                        self.output_path
                        or tabular_kwargs.pop("db_path", None)
                        or tabular_kwargs.pop("path", None)
                        or conn_settings.get("db_path")
                    )
                    if db_path_arg is not None:
                        _validate_no_secrets_in_value(db_path_arg, field_name="output_path")
                    export_callable(
                        sdk,
                        resolved_study_key,
                        db_path_arg,
                        **tabular_kwargs,
                    )
                    return redact_uri(str(db_path_arg)) if db_path_arg is not None else None
                if dest == "hive_parquet":
                    conn_settings = self._resolve_destination_connection(dest)
                    base_dir_arg = (
                        self.output_path
                        or tabular_kwargs.pop("base_dir", None)
                        or tabular_kwargs.pop("path", None)
                        or conn_settings.get("base_dir")
                    )
                    if not base_dir_arg:
                        raise AirflowException(
                            "hive_parquet destination requires output_path, export_kwargs['base_dir'], "
                            "or destination_conn_id with a configured base_dir."
                        )
                    _validate_no_secrets_in_value(base_dir_arg, field_name="output_path")
                    export_callable(
                        sdk,
                        resolved_study_key,
                        base_dir_arg,
                        **tabular_kwargs,
                    )
                    return redact_uri(str(base_dir_arg))
                if dest == "duckdb":
                    conn_settings = self._resolve_destination_connection(dest)
                    db_path_arg = (
                        self.output_path
                        or tabular_kwargs.pop("db_path", None)
                        or tabular_kwargs.pop("path", None)
                        or conn_settings.get("db_path")
                    )
                    if db_path_arg is not None:
                        _validate_no_secrets_in_value(db_path_arg, field_name="output_path")
                    table_name_arg = (
                        tabular_kwargs.pop("table_name", None)
                        or tabular_kwargs.pop("table", None)
                        or conn_settings.get("table_name")
                        or "records"
                    )
                    export_callable(
                        sdk,
                        resolved_study_key,
                        db_path_arg,
                        table_name_arg,
                        **tabular_kwargs,
                    )
                    return redact_uri(str(db_path_arg)) if db_path_arg is not None else None
                if dest in ("sql", "sql_by_form", "long_sql"):
                    conn_settings = self._resolve_destination_connection(dest)
                    if dest == "sql_by_form":
                        kw_conn_str = tabular_kwargs.pop("conn_str", None)
                        conn_str_arg = (
                            self.output_path or kw_conn_str or conn_settings.get("conn_str")
                        )
                        export_callable(sdk, resolved_study_key, conn_str_arg, **tabular_kwargs)
                        return redact_uri(str(conn_str_arg)) if conn_str_arg is not None else None
                    kw_table = tabular_kwargs.pop("table", None)
                    kw_table_name = tabular_kwargs.pop("table_name", None)
                    table_arg = (
                        self.output_path or kw_table or kw_table_name or conn_settings.get("table")
                    )
                    if "conn_str" not in tabular_kwargs and conn_settings.get("conn_str"):
                        tabular_kwargs["conn_str"] = conn_settings["conn_str"]
                    export_callable(sdk, resolved_study_key, table_arg, **tabular_kwargs)
                    if self.output_path is not None:
                        return redact_uri(self.output_path)
                    return redact_uri(str(table_arg)) if table_arg is not None else None
                export_callable(sdk, resolved_study_key, self.output_path, **tabular_kwargs)
            return redact_uri(self.output_path) if self.output_path is not None else None


__all__ = ["ImednetExportOperator"]
