"""Base models for the iMedNet SDK."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any, ClassVar, Generic, Self, TypeVar

from pydantic import BaseModel, Field, GetCoreSchemaHandler, ValidationInfo, model_validator
from pydantic_core import core_schema

_NORMALIZERS: dict[type, dict[str, Callable[[Any], Any]]]
_logger: logging.Logger
_drift_logger: logging.Logger

def _identity(v: Any) -> Any: ...
def _optional_str(v: Any) -> Any: ...
def _required_int(v: Any) -> int: ...
def _optional_int(v: Any) -> Any: ...
def _optional_bool(v: Any) -> Any: ...
def _optional_datetime(v: Any) -> Any: ...
def _optional_list(v: Any) -> Any: ...
def _optional_dict(v: Any) -> Any: ...
def _extract_single_item(v: Any) -> Any: ...
def _get_normalizer(cls: type[BaseModel], field_name: str) -> Callable[[Any], Any]: ...

_drift_reported: set[str]
_FIELD_METADATA_CACHE: dict[type, tuple[set[str], list[tuple[str, str | None]]]]
_WIRE_FIELD_METADATA_CACHE: dict[type, tuple[set[str], list[tuple[str, str | None]]]]
_DRIFT_GATE_CACHE: dict[type, tuple[bool, bool]]
_WIRE_NON_WIRE_KEYS_CACHE: dict[type, frozenset[str]]
_HAS_VALIDATE_BY_ALIAS: bool

def _probe_full_schema_serialization() -> bool: ...

_SUPPORTS_FULL_SCHEMA_SERIALIZATION: bool
_OPTIONAL_SCHEMA_TYPES: dict[Callable[[Any], Any], str]
_REQUIRED_SCHEMA_TYPES: dict[Callable[[Any], Any], str]
_WRAPPER_FIELD_SCHEMA_TYPES: frozenset[str]

def _find_model_fields_schema(schema: Any, target_cls: type[Any]) -> dict[str, Any] | None: ...

_CONSTRAINED_SCHEMA_KEYS: frozenset[str]

def _has_schema_constraints(schema: dict[str, Any]) -> bool: ...
def _build_fast_path_field_schema(
    cls: type[BaseModel], inner_schema: dict[str, Any], normalizer: Callable[[Any], Any]
) -> core_schema.CoreSchema: ...
def _get_drift_gate(cls: type[BaseModel]) -> tuple[bool, bool]: ...
def _get_wire_non_wire_keys(cls: type[BaseModel]) -> frozenset[str]: ...
def _get_field_metadata(cls: type[BaseModel]) -> tuple[set[str], list[tuple[str, str | None]]]: ...
def _get_wire_metadata(cls: type[BaseModel]) -> tuple[set[str], list[tuple[str, str | None]]]: ...

class ImednetBaseModel(BaseModel):
    """Core base model for all iMedNet API responses.

    Design philosophy:
    extra='ignore' silently drops new undocumented fields the API introduces.
    populate_by_name allows models to be instantiated using either pythonic
    snake_case names or original API camelCase names via Field aliases.
    str_strip_whitespace trims leading and trailing whitespace from string values.
    """

    _drift_detection_enabled: ClassVar[bool] = True

    @classmethod
    def __pydantic_init_subclass__(cls, **kwargs: Any) -> None: ...
    @classmethod
    def __get_pydantic_core_schema__(
        cls, source: Any, handler: GetCoreSchemaHandler
    ) -> core_schema.CoreSchema: ...
    @classmethod
    def from_json(cls, data: Any) -> Self: ...
    @model_validator(mode="before")
    @classmethod
    def _detect_drift(cls, data: Any, info: ValidationInfo) -> Any: ...
    @classmethod
    def _normalise(cls, v: Any, info: Any) -> Any: ...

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

    def __init__(
        self,
        *,
        current_page: int = 0,
        currentPage: int = 0,
        size: int = 25,
        total_pages: int = 0,
        totalPages: int = 0,
        total_elements: int = 0,
        totalElements: int = 0,
        sort: list[SortField] = ...,
    ) -> None: ...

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
