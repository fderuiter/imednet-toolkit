"""Base models for the iMedNet SDK."""

from __future__ import annotations

import inspect
import logging
import types
from collections.abc import Callable
from datetime import datetime
from typing import (
    Any,
    ClassVar,
    Generic,
    Self,
    TypeVar,
    Union,
    get_args,
    get_origin,
)

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    GetCoreSchemaHandler,
    ValidationInfo,
    model_validator,
)
from pydantic_core import core_schema

from imednet.core.context import is_strict_mode
from imednet.utils.validators import (
    _guard_str_container,
    is_missing_value,
    parse_bool,
    parse_datetime,
    parse_dict_or_default,
    parse_int_or_default,
    parse_list_or_default,
    parse_str_or_default,
)

_NORMALIZERS: dict[type, dict[str, Callable[[Any], Any]]] = {}
_logger: logging.Logger = logging.getLogger(__name__)
_drift_logger: logging.Logger = logging.getLogger("imednet.drift")


def _identity(v: Any) -> Any:
    """Return the value as-is."""
    return v


def _optional_str(v: Any) -> Any:
    """Convert value to string, returning None if missing."""
    if type(v) is str:
        return None if not v or v.isspace() else v
    if v is None:
        return None
    if isinstance(v, str):
        return None if not v or v.isspace() else str(v)
    if isinstance(v, (list, dict)):
        _guard_str_container(v)
        return None
    return parse_str_or_default(v)


def _required_int(v: Any) -> int:
    """Convert value to int, converting OverflowError to ValueError for Pydantic validation."""
    if type(v) is int:
        return v
    try:
        return parse_int_or_default(v)
    except OverflowError as exc:
        raise ValueError(str(exc)) from exc


def _optional_int(v: Any) -> Any:
    """Convert value to int, returning None if missing."""
    if type(v) is int or v is None:
        return v
    strict = is_strict_mode()
    if not strict and is_missing_value(v):
        return None
    try:
        return parse_int_or_default(v, strict=strict)
    except OverflowError as exc:
        raise ValueError(str(exc)) from exc


def _optional_bool(v: Any) -> Any:
    """Convert value to bool, returning None if missing."""
    if type(v) is bool or v is None:
        return v
    strict = is_strict_mode()
    if not strict and is_missing_value(v):
        return None
    return parse_bool(v, strict=strict)


def _optional_datetime(v: Any) -> Any:
    """Convert value to datetime, returning None if missing."""
    if type(v) is datetime or v is None or isinstance(v, datetime):
        return v
    if type(v) is str and v and not v.isspace():
        return parse_datetime(v)
    strict = is_strict_mode()
    if not strict and is_missing_value(v):
        return None
    return parse_datetime(v, strict=strict)


def _optional_list(v: Any) -> Any:
    """Convert value to list, returning None if missing."""
    if type(v) is list or v is None or isinstance(v, list):
        return v
    strict = is_strict_mode()
    if not strict and is_missing_value(v):
        return None
    return parse_list_or_default(v, strict=strict)


def _optional_dict(v: Any) -> Any:
    """Convert value to dict, returning None if missing."""
    if type(v) is dict or v is None or isinstance(v, dict):
        return v
    strict = is_strict_mode()
    if not strict and is_missing_value(v):
        return None
    return parse_dict_or_default(v, strict=strict)


def _extract_single_item(v: Any) -> Any:
    """Extract the first item if a list is provided where an object was expected."""
    if type(v) is not list and not isinstance(v, list):
        return v
    if is_strict_mode():
        raise ValueError("Expected object, got list")
    if len(v) > 0 and isinstance(v[0], dict):
        _logger.warning(
            "Structural shift detected: API returned a list where an object was expected. Coercing by extracting the first item."
        )
        return v[0]
    return v


def _get_normalizer(cls: type[BaseModel], field_name: str) -> Callable[[Any], Any]:
    """Determine the appropriate normalization function for a model field.

    Analyzes type hints to select a parser for strings, integers, booleans,
    datetimes, or nested models.
    """
    if cls in _NORMALIZERS and field_name in _NORMALIZERS[cls]:
        return _NORMALIZERS[cls][field_name]

    field = cls.model_fields[field_name]
    annotation = field.annotation
    origin = get_origin(annotation)
    optional = False

    if origin is Union or origin is getattr(types, "UnionType", type(None)):
        args = [a for a in get_args(annotation) if a is not type(None)]
        if len(args) == 1:
            annotation = args[0]
            origin = get_origin(annotation)
            optional = True

    normalizer = _identity

    if origin is list:
        normalizer = _optional_list if optional else parse_list_or_default
    elif origin is dict:
        normalizer = _optional_dict if optional else parse_dict_or_default
    elif annotation is str:
        normalizer = _optional_str if optional else parse_str_or_default
    elif annotation is int:
        normalizer = _optional_int if optional else _required_int
    elif annotation is bool:
        normalizer = _optional_bool if optional else parse_bool
    elif annotation is datetime:
        normalizer = _optional_datetime if optional else parse_datetime
    elif isinstance(annotation, type) and issubclass(annotation, BaseModel):
        normalizer = _extract_single_item

    if cls not in _NORMALIZERS:
        _NORMALIZERS[cls] = {}
    _NORMALIZERS[cls][field_name] = normalizer
    return normalizer


_drift_reported: set[str] = set()
_FIELD_METADATA_CACHE: dict[type, tuple[set[str], list[tuple[str, str | None]]]] = {}
_WIRE_FIELD_METADATA_CACHE: dict[type, tuple[set[str], list[tuple[str, str | None]]]] = {}
_DRIFT_GATE_CACHE: dict[type, tuple[bool, bool]] = {}
_WIRE_NON_WIRE_KEYS_CACHE: dict[type, frozenset[str]] = {}
_HAS_VALIDATE_BY_ALIAS: bool = "by_alias" in inspect.signature(BaseModel.model_validate).parameters


def _probe_full_schema_serialization() -> bool:
    """Return True if pydantic-core accepts a full validation schema as ``serialization``."""
    import pydantic_core

    validate_fn = getattr(
        getattr(pydantic_core, "_pydantic_core", None),
        "validate_core_schema",
        None,
    )
    if validate_fn is None:
        return True
    list_schema: Any = core_schema.list_schema(core_schema.any_schema())
    try:
        validate_fn(core_schema.union_schema([list_schema], serialization=list_schema))
        return True
    except pydantic_core.SchemaError:
        return False


_SUPPORTS_FULL_SCHEMA_SERIALIZATION: bool = _probe_full_schema_serialization()

_OPTIONAL_SCHEMA_TYPES: dict[Callable[[Any], Any], str] = {
    _optional_int: "int",
    _optional_bool: "bool",
    _optional_datetime: "datetime",
    _optional_list: "list",
    _optional_dict: "dict",
}

_REQUIRED_SCHEMA_TYPES: dict[Callable[[Any], Any], str] = {
    parse_str_or_default: "str",
    _required_int: "int",
    parse_bool: "bool",
    parse_datetime: "datetime",
    parse_list_or_default: "list",
    parse_dict_or_default: "dict",
}

_WRAPPER_FIELD_SCHEMA_TYPES: frozenset[str] = frozenset(
    {"default", "function-before", "function-wrap", "function-after"}
)


def _find_model_fields_schema(
    schema: Any,
    target_cls: type[Any],
) -> dict[str, Any] | None:
    """Locate the ``model-fields`` core-schema node belonging to *target_cls*."""
    node: Any = schema
    while isinstance(node, dict):
        node_type = node.get("type")
        if node_type == "model-fields":
            return node
        if node_type == "model":
            if node.get("cls") is not target_cls:
                return None
            node = node.get("schema")
        elif node_type in {
            "definitions",
            "function-after",
            "function-before",
            "function-wrap",
            "default",
        }:
            node = node.get("schema")
        else:
            return None
    return None


_CONSTRAINED_SCHEMA_KEYS: frozenset[str] = frozenset(
    {"min_length", "max_length", "pattern", "gt", "ge", "lt", "le", "multiple_of"}
)


def _has_schema_constraints(schema: dict[str, Any]) -> bool:
    """Return True if *schema* carries Pydantic field constraints beyond its base type."""
    return not _CONSTRAINED_SCHEMA_KEYS.isdisjoint(schema)


def _build_fast_path_field_schema(
    cls: type[BaseModel],
    inner_schema: dict[str, Any],
    normalizer: Callable[[Any], Any],
) -> core_schema.CoreSchema:
    """Wrap *inner_schema* so clean native values validate in Rust before Python fallback."""
    fallback = core_schema.no_info_before_validator_function(
        normalizer,
        inner_schema,
    )

    def _js_preserve(
        _cs: core_schema.CoreSchema,
        js_handler: Any,
        _orig: dict[str, Any] = inner_schema,
    ) -> Any:
        return js_handler(_orig)

    js_meta: dict[str, Any] = {"pydantic_js_functions": [_js_preserve]}
    schema_type = inner_schema.get("type")
    inner_serialization: Any = (
        inner_schema if _SUPPORTS_FULL_SCHEMA_SERIALIZATION else inner_schema.get("serialization")
    )

    if normalizer is _optional_str:
        if (
            cls.model_config.get("str_strip_whitespace", False)
            and schema_type == "nullable"
            and isinstance(inner_schema.get("schema"), dict)
            and inner_schema["schema"].get("type") == "str"
        ):
            inner_str = inner_schema["schema"]
            if _has_schema_constraints(inner_str):
                fast_unconstrained_str = core_schema.str_schema(
                    strict=True,
                    strip_whitespace=True,
                    min_length=1,
                )
                return core_schema.chain_schema(
                    [
                        core_schema.union_schema(
                            [
                                core_schema.none_schema(),
                                fast_unconstrained_str,
                                core_schema.no_info_plain_validator_function(normalizer),
                            ],
                            mode="left_to_right",
                        ),
                        inner_schema,
                    ],
                    metadata=js_meta,
                    serialization=inner_serialization,
                )
            fast_str: dict[str, Any] = {
                **inner_str,
                "strict": True,
                "strip_whitespace": True,
                "min_length": 1,
            }
            return core_schema.union_schema(
                [core_schema.none_schema(), fast_str, fallback],
                mode="left_to_right",
                metadata=js_meta,
                serialization=inner_serialization,
            )
        return fallback

    opt_expected = _OPTIONAL_SCHEMA_TYPES.get(normalizer)
    if opt_expected is not None:
        if (
            schema_type == "nullable"
            and isinstance(inner_schema.get("schema"), dict)
            and inner_schema["schema"].get("type") == opt_expected
        ):
            inner_opt = inner_schema["schema"]
            if _has_schema_constraints(inner_opt):
                return core_schema.chain_schema(
                    [
                        core_schema.union_schema(
                            [
                                core_schema.none_schema(),
                                {"type": opt_expected, "strict": True},
                                core_schema.no_info_plain_validator_function(normalizer),
                            ],
                            mode="left_to_right",
                        ),
                        inner_schema,
                    ],
                    metadata=js_meta,
                    serialization=inner_serialization,
                )
            fast_inner: dict[str, Any] = {**inner_opt, "strict": True}
            return core_schema.union_schema(
                [core_schema.none_schema(), fast_inner, fallback],
                mode="left_to_right",
                metadata=js_meta,
                serialization=inner_serialization,
            )
        return fallback

    req_expected = _REQUIRED_SCHEMA_TYPES.get(normalizer)
    if req_expected is not None:
        if schema_type == req_expected:
            if _has_schema_constraints(inner_schema):
                return core_schema.chain_schema(
                    [
                        core_schema.union_schema(
                            [
                                {"type": req_expected, "strict": True},
                                core_schema.no_info_plain_validator_function(normalizer),
                            ],
                            mode="left_to_right",
                        ),
                        inner_schema,
                    ],
                    metadata=js_meta,
                    serialization=inner_serialization,
                )
            fast_req: dict[str, Any] = {**inner_schema, "strict": True}
            return core_schema.union_schema(
                [fast_req, fallback],
                mode="left_to_right",
                metadata=js_meta,
                serialization=inner_serialization,
            )
        return fallback

    if normalizer is _extract_single_item:
        return core_schema.union_schema(
            [inner_schema, fallback],
            mode="left_to_right",
            metadata=js_meta,
            serialization=inner_serialization,
        )

    return fallback


def _get_drift_gate(cls: type[BaseModel]) -> tuple[bool, bool]:
    """Return cached ``(warn_extra, has_required_fields)`` drift-gate flags for *cls*."""
    gate = _DRIFT_GATE_CACHE.get(cls)
    if gate is not None:
        return gate
    warn_extra = cls.model_config.get("extra") != "ignore"
    has_required = any(field.is_required() for field in cls.model_fields.values())
    gate = (warn_extra, has_required)
    _DRIFT_GATE_CACHE[cls] = gate
    return gate


def _get_wire_non_wire_keys(cls: type[BaseModel]) -> frozenset[str]:
    """Return cached model field names that are not valid wire keys for *cls*."""
    non_wire = _WIRE_NON_WIRE_KEYS_CACHE.get(cls)
    if non_wire is not None:
        return non_wire
    defined_fields, _ = _get_wire_metadata(cls)
    non_wire = frozenset(cls.model_fields.keys() - defined_fields)
    _WIRE_NON_WIRE_KEYS_CACHE[cls] = non_wire
    return non_wire


def _get_field_metadata(cls: type[BaseModel]) -> tuple[set[str], list[tuple[str, str | None]]]:
    """Retrieve or compute cached field metadata (defined fields and required fields) for a model class."""
    if cls in _FIELD_METADATA_CACHE:
        return _FIELD_METADATA_CACHE[cls]

    defined_fields = set(cls.model_fields.keys())
    required_fields: list[tuple[str, str | None]] = []

    for name, field in cls.model_fields.items():
        if field.alias:
            defined_fields.add(field.alias)
        if field.is_required():
            required_fields.append((name, field.alias))

    if hasattr(cls, "model_computed_fields"):
        defined_fields.update(cls.model_computed_fields.keys())

    meta = (defined_fields, required_fields)
    _FIELD_METADATA_CACHE[cls] = meta
    return meta


def _get_wire_metadata(
    cls: type[BaseModel],
) -> tuple[set[str], list[tuple[str, str | None]]]:
    """Retrieve or compute cached wire-only field metadata for ``from_json`` validation."""
    if cls in _WIRE_FIELD_METADATA_CACHE:
        return _WIRE_FIELD_METADATA_CACHE[cls]

    defined_fields: set[str] = set()
    required_fields: list[tuple[str, str | None]] = []

    for name, field in cls.model_fields.items():
        extra = field.json_schema_extra
        if isinstance(extra, dict) and extra.get("wire") is False:
            continue
        wire_key = field.alias or name
        defined_fields.add(wire_key)
        if field.is_required():
            required_fields.append((name, wire_key))

    meta = (defined_fields, required_fields)
    _WIRE_FIELD_METADATA_CACHE[cls] = meta
    return meta


class ImednetBaseModel(BaseModel):
    """Core base model for all iMedNet API responses.

    Design philosophy:
    extra='ignore' silently drops new undocumented fields the API introduces.
    populate_by_name allows models to be instantiated using either pythonic
    snake_case names or original API camelCase names via Field aliases.
    str_strip_whitespace trims leading and trailing whitespace from string values.
    """

    _drift_detection_enabled: ClassVar[bool] = True

    model_config = ConfigDict(
        extra="ignore",
        populate_by_name=True,
        str_strip_whitespace=True,
        hide_input_in_errors=True,
    )

    @classmethod
    def __pydantic_init_subclass__(cls, **kwargs: Any) -> None:
        """Precompile per-field normalizers when model annotations are resolved."""
        super().__pydantic_init_subclass__(**kwargs)
        _NORMALIZERS.pop(cls, None)
        _FIELD_METADATA_CACHE.pop(cls, None)
        _WIRE_FIELD_METADATA_CACHE.pop(cls, None)
        _DRIFT_GATE_CACHE.pop(cls, None)
        _WIRE_NON_WIRE_KEYS_CACHE.pop(cls, None)
        if getattr(cls, "__pydantic_complete__", False):
            _NORMALIZERS[cls] = {
                field_name: _get_normalizer(cls, field_name) for field_name in cls.model_fields
            }

    @classmethod
    def __get_pydantic_core_schema__(
        cls,
        source: Any,
        handler: GetCoreSchemaHandler,
    ) -> core_schema.CoreSchema:
        """Attach Rust fast-path field schemas with Python normalization fallbacks."""
        schema = handler(source)
        _DRIFT_GATE_CACHE.pop(cls, None)
        _WIRE_NON_WIRE_KEYS_CACHE.pop(cls, None)
        model_fields_schema = _find_model_fields_schema(schema, cls)
        if model_fields_schema is None:
            return schema
        fields_map = model_fields_schema.get("fields")
        if not isinstance(fields_map, dict):
            return schema

        for field_name, field_def in fields_map.items():
            if field_name not in cls.model_fields or not isinstance(field_def, dict):
                continue
            normalizer = _get_normalizer(cls, field_name)
            if normalizer is _identity:
                continue
            parent: dict[str, Any] = field_def
            key = "schema"
            current = parent.get(key)
            while isinstance(current, dict) and current.get("type") in _WRAPPER_FIELD_SCHEMA_TYPES:
                parent = current
                key = "schema"
                current = parent.get(key)
            if isinstance(current, dict):
                parent[key] = _build_fast_path_field_schema(cls, current, normalizer)
        return schema

    @classmethod
    def from_json(cls, data: Any) -> Self:
        """Validate data coming from JSON APIs."""
        if isinstance(data, list) and not is_strict_mode():
            if len(data) > 0 and isinstance(data[0], dict):
                _logger.warning(
                    f"Structural shift detected: API returned a list where an object ({cls.__name__}) was expected. Coercing by extracting the first item."
                )
                data = data[0]
            elif len(data) == 0:
                _logger.warning(
                    f"Structural shift detected: API returned an empty list where an object ({cls.__name__}) was expected. Coercing to empty dict."
                )
                data = {}

        try:
            if _HAS_VALIDATE_BY_ALIAS:
                return cls.model_validate(
                    data,
                    context={"wire": True},
                    by_alias=True,
                    by_name=False,
                )
            return cls.model_validate(
                data,
                context={"wire": True},
            )
        except Exception as e:
            msg = f"Drift detected (destructive): {cls.__name__} validation failed: {e}"
            if msg not in _drift_reported:
                _drift_reported.add(msg)
                _drift_logger.warning(msg)
            raise

    @model_validator(mode="before")
    @classmethod
    def _detect_drift(cls, data: Any, info: ValidationInfo) -> Any:
        """Compare incoming JSON data against the model definition to detect API drift."""
        if not cls._drift_detection_enabled:
            return data
        if type(data) is not dict and not isinstance(data, dict):
            return data

        gate = _DRIFT_GATE_CACHE.get(cls)
        if gate is None:
            gate = _get_drift_gate(cls)
        warn_extra, has_required = gate

        is_strict = is_strict_mode()
        debug_drift = _drift_logger.isEnabledFor(logging.DEBUG)
        check_additive = is_strict or warn_extra or debug_drift

        ctx = info.context
        is_wire = type(ctx) is dict and bool(ctx.get("wire"))

        if not check_additive and not has_required:
            if not is_wire:
                return data
            non_wire_keys = _WIRE_NON_WIRE_KEYS_CACHE.get(cls)
            if non_wire_keys is None:
                non_wire_keys = _get_wire_non_wire_keys(cls)
            if non_wire_keys and not non_wire_keys.isdisjoint(data):
                return {k: v for k, v in data.items() if k not in non_wire_keys}
            return data

        if is_wire:
            try:
                defined_fields, required_fields = _WIRE_FIELD_METADATA_CACHE[cls]
            except KeyError:
                defined_fields, required_fields = _get_wire_metadata(cls)
        else:
            try:
                defined_fields, required_fields = _FIELD_METADATA_CACHE[cls]
            except KeyError:
                defined_fields, required_fields = _get_field_metadata(cls)

        if check_additive:
            unexpected_fields = data.keys() - defined_fields
            if unexpected_fields:
                msg = f"Drift detected (additive): {cls.__name__} received unexpected fields: {', '.join(sorted(unexpected_fields))}"
                if is_strict:
                    raise ValueError(msg)
                if warn_extra:
                    if msg not in _drift_reported:
                        _drift_reported.add(msg)
                        _drift_logger.warning(msg)
                elif debug_drift and msg not in _drift_reported:
                    _drift_reported.add(msg)
                    _drift_logger.debug(msg)

        if required_fields:
            missing_fields: list[str] | None = None
            for name, alias in required_fields:
                present = (
                    (alias in data if alias else name in data)
                    if is_wire
                    else (name in data or bool(alias and alias in data))
                )
                if not present:
                    if missing_fields is None:
                        missing_fields = [name]
                    else:
                        missing_fields.append(name)
            if missing_fields:
                msg = f"Drift detected (destructive): {cls.__name__} missing required fields: {', '.join(sorted(missing_fields))}"
                if msg not in _drift_reported:
                    _drift_reported.add(msg)
                    _drift_logger.warning(msg)

        if is_wire:
            non_wire_keys = _WIRE_NON_WIRE_KEYS_CACHE.get(cls)
            if non_wire_keys is None:
                non_wire_keys = _get_wire_non_wire_keys(cls)
            if non_wire_keys and not non_wire_keys.isdisjoint(data):
                return {k: v for k, v in data.items() if k not in non_wire_keys}

        return data

    @classmethod
    def _normalise(cls, v: Any, info: Any) -> Any:
        """Normalize common primitive types before validation."""
        try:
            return _NORMALIZERS[cls][info.field_name](v)
        except KeyError:
            if not info.field_name:
                return v
            return _get_normalizer(cls, info.field_name)(v)


class SortField(ImednetBaseModel):
    """Sorting information for a field in a paginated response."""

    property: str = Field(..., description="Property to sort by")
    direction: str = Field(..., description="Sort direction (ASC or DESC)")


class Pagination(ImednetBaseModel):
    """Pagination information in an API response."""

    current_page: int = Field(0, alias="currentPage")
    size: int = Field(25, alias="size")
    total_pages: int = Field(0, alias="totalPages")
    total_elements: int = Field(0, alias="totalElements")
    sort: list[SortField] = Field(default_factory=list)


class ErrorField(ImednetBaseModel):
    """Offending request field details in an API error response."""

    attribute: str = Field(
        default="", description="Origination request attribute which caused the error"
    )
    variable: str = Field(default="", description="Origination variable which caused the error")
    value: str = Field(
        default="", description="The value of request attribute passed in the request"
    )


class Error(ImednetBaseModel):
    """Error information in an API response."""

    code: str = Field(default="", description="Error code")
    description: str = Field(default="", description="Error description message")
    message: str = Field(default="", description="Error message")
    field: ErrorField | None = Field(default=None, description="Offending request field details")
    details: dict[str, Any] = Field(default_factory=dict)


class Metadata(ImednetBaseModel):
    """Metadata information in an API response."""

    status: str = Field(default="", description="Response status")
    method: str = Field(default="", description="HTTP method")
    path: str = Field(default="", description="Request path")
    timestamp: datetime
    error: Error | list[Error] | None = Field(default_factory=lambda: Error())


T = TypeVar("T")


class ApiResponse(ImednetBaseModel, Generic[T]):
    """Generic API response model."""

    metadata: Metadata
    pagination: Pagination | None = None
    data: T | None = None
