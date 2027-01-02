"""Exports a Study's Vault records as CSV files for BI tools."""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from imednet.spi.utils import sanitize_csv_formula

from .client import VaultObject, VeevaApiError, VeevaClient, vql_id, vql_name
from .config import VeevaStudyConfig, write_private_text
from .planner import STUDY_OBJECT, scalar

EXPORT_OBJECTS = (
    "study__v",
    "study_country__v",
    "site__v",
    "subject__clin",
    "visit_def__v",
    "visit__v",
    "enrollment_status__ctms",
    "metrics__ctms",
    "metrics_over_time__v",
    "milestone__v",
    "monitoring_event__ctms",
    "pdv__ctms",
    "procedure__v",
    "quality_issue__v",
)
MASKED = "***MASKED***"
_SKIPPED_TYPES = frozenset({"LongText", "RichText", "Attachment"})
# Anything not listed here is treated as free text and masked on Subject-level objects.
_UNMASKED_TYPES = frozenset(
    {"ID", "Number", "Date", "DateTime", "Time", "Boolean", "Picklist", "Object", "ParentObject"}
)


@dataclass(slots=True)
class ExportResult:
    """What an export wrote, and what this Vault did not offer."""

    rows: dict[str, int] = field(default_factory=dict)
    skipped: dict[str, str] = field(default_factory=dict)


def _is_subject_level(meta: VaultObject, subject_object: str) -> bool:
    return meta.name == subject_object or bool(meta.references.get(subject_object))


def _to_csv(
    meta: VaultObject, columns: list[str], rows: list[dict[str, Any]], *, mask: bool
) -> str:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(columns)
    hidden = {
        name
        for name in columns
        if mask and name != "id" and meta.fields[name].type not in _UNMASKED_TYPES
    }
    for row in rows:
        values = ((name, scalar(row.get(name))) for name in columns)
        writer.writerow(
            [
                MASKED if value is not None and name in hidden else sanitize_csv_formula(value)
                for name, value in values
            ]
        )
    return buffer.getvalue()


def export_vault(
    client: VeevaClient,
    config: VeevaStudyConfig,
    output_dir: Path,
    *,
    mask_phi: bool = True,
    on_object: Callable[[str], None] | None = None,
) -> ExportResult:
    """Write one CSV per Vault object plus a ``manifest.json``. Vault is only read.

    Args:
        client: Connected Vault client.
        config: The Study's mapping, which selects the Vault Study.
        output_dir: Directory that receives the files.
        mask_phi: Replace every text value on Subject-level objects. Vault record IDs, dates,
            statuses and numbers are kept so the files still join and aggregate.
        on_object: Called with each object name before it is read.

    Returns:
        The rows written per object, and the objects skipped with the reason.
    """
    result = ExportResult()
    study_id = vql_id(config.vault_study_id)
    objects = (
        *EXPORT_OBJECTS,
        config.subjects.object_name,
        *((config.visits.object_name,) if config.visits is not None else ()),
    )
    for name in dict.fromkeys(objects):
        if on_object:
            on_object(name)
        try:
            meta = client.describe(name)
            study_field = "id" if name == STUDY_OBJECT else meta.reference_field(STUDY_OBJECT)
            if study_field is None:
                result.skipped[name] = "It has no reference to a Study."
                continue
            columns = ["id"] + [
                f.name
                for f in meta.fields.values()
                if f.type not in _SKIPPED_TYPES and f.name != "id"
            ]
            rows = list(
                client.query(
                    f"SELECT {', '.join(map(vql_name, columns))} FROM {name} "  # noqa: S608 - names validated
                    f"WHERE {vql_name(study_field)} = '{study_id}'"
                )
            )
        except VeevaApiError as exc:
            result.skipped[name] = exc.vault_message
            continue
        mask = mask_phi and _is_subject_level(meta, config.subjects.object_name)
        write_private_text(output_dir / f"{name}.csv", _to_csv(meta, columns, rows, mask=mask))
        result.rows[name] = len(rows)
    manifest = {
        "studyKey": config.study_key,
        "vaultId": config.vault_id,
        "exportedAt": datetime.now(UTC).isoformat(timespec="seconds"),
        "masked": mask_phi,
        "rows": result.rows,
        "skipped": result.skipped,
    }
    write_private_text(output_dir / "manifest.json", json.dumps(manifest, indent=2) + "\n")
    return result
