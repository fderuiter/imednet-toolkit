"""Per-Study mapping between iMednet and Vault, stored without credentials."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from imednet.errors import ConfigurationError
from imednet.spi.utils import validate_partition_key

from .._store_paths import (
    compute_scoped_db_path,
    ensure_secure_directory,
    resolve_dynamic_home,
    resolve_effective_profile,
    resolve_store_origin,
)
from .client import DEFAULT_API_VERSION, validate_host, vql_id, vql_name

SUBJECT_SOURCES = {
    "subject_key": "Subject key",
    "subject_status": "Subject status",
    "enrollment_start_date": "Enrollment start date",
    "subject_id": "Subject ID",
    "subject_oid": "Subject OID",
    "site_name": "Site name",
}
VISIT_SOURCES = {
    "interval_name": "Interval name",
    "visit_date": "Visit date",
    "due_date": "Due date",
    "start_date": "Start date",
    "end_date": "End date",
    "visit_id": "Visit ID",
    "interval_id": "Interval ID",
    "subject_key": "Subject key",
}
# Vault accepts this dotted name for choosing the type of a new record.
OBJECT_TYPE_FIELD = "object_type__v.api_name__v"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ObjectMapping(_Strict):
    """How one iMednet entity maps onto one Vault object."""

    object_name: str
    key_field: str = "edc_id__v"
    fields: dict[str, str] = Field(description="Vault field name to iMednet attribute.")
    constants: dict[str, str | bool | int] = Field(
        default_factory=dict, description="Fixed values set only when a record is created."
    )

    @field_validator("object_name", "key_field")
    @classmethod
    def _check_name(cls, value: str) -> str:
        return vql_name(value)

    @field_validator("fields")
    @classmethod
    def _check_field_names(cls, value: dict[str, Any]) -> dict[str, Any]:
        for name in value:
            vql_name(name)
        return value

    @field_validator("constants")
    @classmethod
    def _check_constant_names(cls, value: dict[str, Any]) -> dict[str, Any]:
        for name in value:
            if name != OBJECT_TYPE_FIELD:
                vql_name(name)
        return value


def default_subject_mapping() -> ObjectMapping:
    """Return the standard Clinical Operations Subject mapping."""
    return ObjectMapping(
        object_name="subject__clin",
        fields={
            "name__v": "subject_key",
            "subject_status__clin": "subject_status",
            "enrolled_date__v": "enrollment_start_date",
        },
    )


def default_visit_mapping() -> ObjectMapping:
    """Return the standard Clinical Operations Subject Visit mapping."""
    return ObjectMapping(
        object_name="visit__v",
        fields={
            "name__v": "interval_name",
            "visit_date__v": "visit_date",
            "planned_date__v": "due_date",
        },
    )


class VeevaStudyConfig(_Strict):
    """Connection target and mapping for one Study."""

    study_key: str
    vault_dns: str
    vault_id: int
    vault_study_id: str
    api_version: str = DEFAULT_API_VERSION
    subjects: ObjectMapping = Field(default_factory=default_subject_mapping)
    visits: ObjectMapping | None = Field(default_factory=default_visit_mapping)
    status_map: dict[str, str] = Field(
        default_factory=dict,
        description="iMednet Subject status to Vault picklist name; '' leaves the status unset.",
    )
    site_map: dict[str, str] = Field(
        default_factory=dict, description="iMednet site ID to Vault Study Site record ID."
    )
    visit_definition_map: dict[str, str] = Field(
        default_factory=dict, description="iMednet interval name to Vault Visit Definition ID."
    )

    @field_validator("vault_dns")
    @classmethod
    def _check_dns(cls, value: str) -> str:
        return validate_host(value)

    @field_validator("vault_study_id")
    @classmethod
    def _check_study_id(cls, value: str) -> str:
        return vql_id(value)

    @field_validator("site_map", "visit_definition_map")
    @classmethod
    def _check_ids(cls, value: dict[str, str]) -> dict[str, str]:
        for record_id in value.values():
            vql_id(record_id)
        return value

    @field_validator("subjects")
    @classmethod
    def _check_subject_sources(cls, value: ObjectMapping) -> ObjectMapping:
        return _require_sources(value, SUBJECT_SOURCES)

    @field_validator("visits")
    @classmethod
    def _check_visit_sources(cls, value: ObjectMapping | None) -> ObjectMapping | None:
        return None if value is None else _require_sources(value, VISIT_SOURCES)


def _require_sources(mapping: ObjectMapping, allowed: Mapping[str, str]) -> ObjectMapping:
    unknown = sorted(set(mapping.fields.values()) - set(allowed))
    if unknown:
        raise ValueError(f"unknown iMednet attribute {unknown}; choose from {sorted(allowed)}")
    return mapping


def resolve_config_path(study_key: str, *, sdk: Any = None) -> Path:
    """Return the mapping path, kept separate per iMednet environment and profile."""
    validate_partition_key(study_key)
    profile = resolve_effective_profile(None, sdk=sdk)
    origin = resolve_store_origin(explicit_db_path=False, base_url=None, sdk=sdk, profile=profile)
    base = resolve_dynamic_home() / ".imednet" / "veeva" / f"{study_key}.json"
    return compute_scoped_db_path(base, origin, profile=profile)[0]


def load_config(path: Path) -> VeevaStudyConfig:
    """Load and validate a mapping file."""
    try:
        return VeevaStudyConfig.model_validate_json(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigurationError(
            f"No Veeva mapping found at {path}. Run 'imednet veeva setup STUDY' first."
        ) from None
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc']) or 'file'}: {err['msg']}"
            for err in exc.errors()
        )
        raise ConfigurationError(f"The Veeva mapping at {path} is invalid: {problems}") from None


def write_private_text(path: Path, text: str) -> None:
    """Atomically replace *path* with an owner-only file."""
    ensure_secure_directory(path.parent, harden_existing_leaf=False)
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
        handle.write(text)
    temp.replace(path)


def save_config(config: VeevaStudyConfig, path: Path) -> None:
    """Save a mapping file."""
    write_private_text(path, json.dumps(config.model_dump(), indent=2, ensure_ascii=False) + "\n")
