"""Orchestrates readiness checks, previews and writes for one Study."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from filelock import FileLock, Timeout

from imednet.errors import ConfigurationError

from .._store_paths import ensure_secure_directory
from .client import (
    MAX_BATCH_SIZE,
    ObjectType,
    RowResult,
    VaultField,
    VaultObject,
    VeevaApiError,
    VeevaClient,
    VeevaError,
    vql_id,
    vql_name,
)
from .config import OBJECT_TYPE_FIELD, ObjectMapping, VeevaStudyConfig, save_config
from .planner import (
    COUNTRY_OBJECT,
    DATE_TYPES,
    SITE_OBJECT,
    STUDY_OBJECT,
    TEXT_TYPES,
    VISIT_DEFINITION_OBJECT,
    PlannedChange,
    SourceData,
    SyncAction,
    SyncPlan,
    VaultData,
    build_plan,
)

if TYPE_CHECKING:
    from imednet.spi.facade import AsyncImednetFacade, ImednetFacade

ProgressCallback = Callable[[int, int], None]

# Suggested only when the label exists in the Vault's own picklist.
STATUS_SUGGESTIONS = {
    "Screened": ("In Screening",),
    "Enrolled": ("Enrolled",),
    "Completed": ("Complete", "Completed"),
    "Withdrawn": ("Withdrawn",),
    "Screen Failed": ("Screen Failure", "Screen Failed"),
}
STATUS_FIELD_NAMES = ("subject_status__clin", "subject_status__v", "subject_status_clin")


class MappingError(ConfigurationError):
    """Raised when a mapping does not fit the Vault it points at."""


@dataclass(frozen=True, slots=True)
class ReadinessIssue:
    """A problem found by ``check``. Errors stop a sync; warnings do not."""

    level: Literal["error", "warning"]
    message: str


@dataclass(slots=True)
class SyncReport:
    """The outcome of applying a plan."""

    applied: list[PlannedChange] = field(default_factory=list)
    failed: list[tuple[PlannedChange, str]] = field(default_factory=list)
    blocked: int = 0
    unchanged: int = 0
    history_error: str | None = None

    @property
    def complete(self) -> bool:
        """Return True when nothing failed and nothing was blocked."""
        return not self.failed and not self.blocked


def fetch_source(sdk: ImednetFacade, study_key: str) -> SourceData:
    """Read Sites, Subjects and Visits from iMednet."""
    return SourceData(
        sites=sdk.get_sites(study_key),
        subjects=sdk.get_subjects(study_key),
        visits=sdk.get_visits(study_key),
    )


async def async_fetch_source(sdk: AsyncImednetFacade, study_key: str) -> SourceData:
    """Read Sites, Subjects and Visits from iMednet with an async SDK."""
    sites, subjects, visits = await asyncio.gather(
        sdk.get_sites(study_key),
        sdk.get_subjects(study_key),
        sdk.get_visits(study_key),
    )
    return SourceData(sites=sites, subjects=subjects, visits=visits)


def list_vault_studies(client: VeevaClient) -> dict[str, str]:
    """Return every Vault Study this user can see as ``{id: name}``."""
    rows = client.query("SELECT id, name__v FROM study__v")
    return {str(r["id"]): str(r.get("name__v") or r["id"]) for r in rows}


def find_status_field(meta: VaultObject) -> str | None:
    """Return the Subject status field, whose API name differs between Vaults."""
    return next((name for name in STATUS_FIELD_NAMES if name in meta.fields), None)


def adapt_mapping(mapping: ObjectMapping, meta: VaultObject) -> list[str]:
    """Drop default fields this Vault does not have or does not allow editing."""
    dropped = [
        name for name in mapping.fields if name not in meta.fields or not meta.fields[name].editable
    ]
    for name in dropped:
        del mapping.fields[name]
    return dropped


def field_problem(target: VaultField | None, source: str) -> str | None:
    """Explain why a Vault field cannot hold an iMednet attribute, or return None."""
    if target is None or not target.editable:
        return "does not exist or is not editable by this user."
    if source == "subject_status":
        supported = target.type == "Picklist"
    elif source.endswith("_date"):
        supported = target.type in DATE_TYPES
    else:
        supported = target.type in TEXT_TYPES
    return None if supported else f"is a {target.type} field and cannot hold '{source}'."


class VeevaConnector:
    """Previews and applies one Study's iMednet to Vault sync."""

    def __init__(
        self,
        client: VeevaClient,
        config: VeevaStudyConfig,
        *,
        state_path: Path | None = None,
        simulated: bool = False,
    ) -> None:
        """Bind a client and mapping. *state_path* locates the history and lock files."""
        self.simulated = simulated
        self.client = client
        self.config = config
        self._state_path = state_path
        self._meta: dict[str, VaultObject] = {}
        self._picklists: dict[str, dict[str, str]] = {}
        self._types: dict[str, tuple[ObjectType, ...]] | None = None

    def save_mapping(self) -> Path | None:
        """Save the mapping file. A simulated connector has none, so nothing is saved."""
        if self.simulated or self._state_path is None:
            return None
        save_config(self.config, self._state_path)
        return self._state_path

    def describe(self, object_name: str) -> VaultObject:
        """Return cached metadata for an object."""
        if object_name not in self._meta:
            self._meta[object_name] = self.client.describe(object_name)
        return self._meta[object_name]

    def picklist(self, name: str) -> dict[str, str]:
        """Return a picklist's cached values as ``{name: label}``."""
        if name not in self._picklists:
            self._picklists[name] = self.client.picklist(name)
        return self._picklists[name]

    def types(self, object_name: str) -> tuple[ObjectType, ...]:
        """Return an object's active types, or nothing when this user may not read them."""
        if self._types is None:
            try:
                self._types = self.client.object_types()
            except VeevaApiError:
                self._types = {}
        return tuple(t for t in self._types.get(object_name, ()) if t.active)

    def record_type(self, mapping: ObjectMapping) -> ObjectType | None:
        """Return the type that new records get: the mapped one, or the Vault's default."""
        types = self.types(mapping.object_name)
        chosen = mapping.constants.get(OBJECT_TYPE_FIELD)
        if chosen is None and "object_type__v" in mapping.constants:
            return None  # Set by record ID, which the type list does not include.
        return next((t for t in types if (t.name == chosen if chosen else t.default)), None)

    def names(self, object_name: str) -> dict[str, str]:
        """Return this Study's records of an object as ``{id: name}``."""
        study_field = self.describe(object_name).reference_field(STUDY_OBJECT)
        rows = self._rows(object_name, ("name__v",), study_field)
        return {str(row["id"]): str(row.get("name__v") or row["id"]) for row in rows}

    def unfilled_fields(self, mapping: ObjectMapping) -> list[VaultField]:
        """Return required fields that neither the mapping nor the connector fills in."""
        meta = self.describe(mapping.object_name)
        kind = self.record_type(mapping)
        linked = [STUDY_OBJECT, COUNTRY_OBJECT, SITE_OBJECT]
        if mapping is self.config.visits:
            linked += [self.config.subjects.object_name, VISIT_DEFINITION_OBJECT]
        supplied = {mapping.key_field, *mapping.fields, *mapping.constants}
        supplied |= {meta.reference_field(name) or "" for name in linked}
        return [
            target
            for name, target in meta.fields.items()
            if name not in supplied
            and name != "object_type__v"  # Vault falls back to the default type.
            and target.editable
            and (target.required or (kind is not None and kind.fields.get(name, False)))
        ]

    def check(self) -> list[ReadinessIssue]:
        """Compare the mapping with the Vault's live configuration. Read-only."""
        issues: list[ReadinessIssue] = []
        study_id = vql_id(self.config.vault_study_id)
        study_rows = self.client.query(
            f"SELECT id FROM {STUDY_OBJECT} WHERE id = '{study_id}'"  # noqa: S608 - names validated
        )
        if not any(str(row.get("id")) == study_id for row in study_rows):
            issues.append(
                ReadinessIssue("error", f"Vault Study {study_id} was not found or is not visible.")
            )
        issues += self._check_mapping(self.config.subjects, (STUDY_OBJECT, SITE_OBJECT))
        if self.config.visits is not None:
            issues += self._check_mapping(
                self.config.visits, (STUDY_OBJECT, self.config.subjects.object_name)
            )
        issues += self._check_statuses()
        return issues

    def _check_mapping(
        self, mapping: ObjectMapping, references: Sequence[str]
    ) -> Iterator[ReadinessIssue]:
        meta = self.describe(mapping.object_name)
        where = mapping.object_name
        key = meta.fields.get(mapping.key_field)
        if key is None or not key.unique or not key.editable:
            yield ReadinessIssue(
                "error",
                f"{where}.{mapping.key_field} must exist, be unique and be editable by this user.",
            )
        for name, source in mapping.fields.items():
            problem = field_problem(meta.fields.get(name), source)
            if problem:
                yield ReadinessIssue("error", f"{where}.{name} {problem}")
        yield from self._check_constants(mapping)
        for target_object in references:
            if meta.reference_field(target_object) is None:
                yield ReadinessIssue("error", f"{where} has no clear reference to {target_object}.")
        kind = self.record_type(mapping)
        for name in (mapping.key_field, *mapping.fields):
            if kind is not None and kind.fields and name not in kind.fields:
                yield ReadinessIssue(
                    "warning", f"{where}.{name} is not used by the object type '{kind.label}'."
                )
        for target in self.unfilled_fields(mapping):
            yield ReadinessIssue(
                "warning",
                f"{where}.{target.name} ({target.label}) is required in Vault but not mapped. "
                "Give it a value with 'imednet veeva map' unless Vault fills it in.",
            )

    def _check_constants(self, mapping: ObjectMapping) -> Iterator[ReadinessIssue]:
        meta = self.describe(mapping.object_name)
        types = self.types(mapping.object_name)
        for name, value in mapping.constants.items():
            if name == OBJECT_TYPE_FIELD:
                if types and value not in {t.name for t in types}:
                    yield ReadinessIssue(
                        "error", f"{meta.name} has no active object type '{value}'."
                    )
            elif name not in meta.fields:
                yield ReadinessIssue("error", f"{meta.name}.{name} (constant) does not exist.")

    def _check_statuses(self) -> Iterator[ReadinessIssue]:
        mapping = self.config.subjects
        meta = self.describe(mapping.object_name)
        for name, source in mapping.fields.items():
            target = meta.fields.get(name)
            if source != "subject_status" or target is None:
                continue
            if target.picklist is None:
                yield ReadinessIssue(
                    "warning", f"Vault did not report the picklist for {name}; values unchecked."
                )
                continue
            allowed = self.picklist(target.picklist)
            for status, value in self.config.status_map.items():
                if value and value not in allowed:
                    yield ReadinessIssue(
                        "error",
                        f"status_map: '{status}' maps to '{value}', which is not one of "
                        f"{', '.join(sorted(allowed))}.",
                    )

    def suggest_status_map(self) -> tuple[dict[str, str], dict[str, str]]:
        """Return ``(suggested map, all picklist values)`` using this Vault's labels."""
        meta = self.describe(self.config.subjects.object_name)
        name = find_status_field(meta)
        picklist = meta.fields[name].picklist if name else None
        if not picklist:
            return {}, {}
        values = self.picklist(picklist)
        by_label = {label.casefold(): value for value, label in values.items()}
        suggested = {
            status: by_label[label.casefold()]
            for status, labels in STATUS_SUGGESTIONS.items()
            for label in labels[::-1]
            if label.casefold() in by_label
        }
        return suggested, values

    def _rows(
        self, object_name: str, fields: Sequence[str | None], study_field: str | None
    ) -> list[dict[str, Any]]:
        columns = ", ".join(dict.fromkeys(vql_name(f) for f in ("id", *fields) if f))
        study = vql_id(self.config.vault_study_id)
        return list(
            self.client.query(
                f"SELECT {columns} FROM {vql_name(object_name)} "  # noqa: S608 - names validated
                f"WHERE {vql_name(study_field or STUDY_OBJECT)} = '{study}'"
            )
        )

    def _read_vault(self) -> VaultData:
        subjects = self.config.subjects
        subject_meta = self.describe(subjects.object_name)
        site_meta = self.describe(SITE_OBJECT)
        country = site_meta.reference_field(COUNTRY_OBJECT)
        sites = self._rows(
            SITE_OBJECT, ("name__v", country), site_meta.reference_field(STUDY_OBJECT)
        )
        if country:
            sites = [{**row, COUNTRY_OBJECT: row.get(country)} for row in sites]
        visit_meta: VaultObject | None = None
        visit_rows: list[dict[str, Any]] = []
        definitions: list[dict[str, Any]] = []
        if self.config.visits is not None:
            visits = self.config.visits
            visit_meta = self.describe(visits.object_name)
            definition_field = visit_meta.reference_field(VISIT_DEFINITION_OBJECT)
            visit_rows = self._rows(
                visits.object_name,
                (
                    "name__v",
                    visits.key_field,
                    visit_meta.reference_field(subjects.object_name),
                    definition_field,
                    *visits.fields,
                ),
                visit_meta.reference_field(STUDY_OBJECT),
            )
            if definition_field:
                definitions = self._rows(
                    VISIT_DEFINITION_OBJECT,
                    ("name__v",),
                    self.describe(VISIT_DEFINITION_OBJECT).reference_field(STUDY_OBJECT),
                )
        return VaultData(
            subject_meta=subject_meta,
            visit_meta=visit_meta,
            sites=sites,
            subjects=self._rows(
                subjects.object_name,
                (
                    "name__v",
                    subjects.key_field,
                    subject_meta.reference_field(SITE_OBJECT),
                    *subjects.fields,
                ),
                subject_meta.reference_field(STUDY_OBJECT),
            ),
            visits=visit_rows,
            visit_definitions=definitions,
        )

    def plan(self, source: SourceData) -> SyncPlan:
        """Build a preview. Raises MappingError when the mapping cannot work."""
        issues = self.check()
        errors = [issue.message for issue in issues if issue.level == "error"]
        if errors:
            raise MappingError("The Veeva mapping needs attention: " + " ".join(errors))
        plan = build_plan(self.config, source, self._read_vault())
        plan.warnings = [i.message for i in issues] + plan.warnings
        return plan

    @contextmanager
    def _lock(self) -> Iterator[None]:
        if self._state_path is None:
            yield
            return
        ensure_secure_directory(self._state_path.parent, harden_existing_leaf=False)
        try:
            with FileLock(self._state_path.with_suffix(".lock"), timeout=0):
                yield
        except Timeout:
            raise ConfigurationError(
                f"Another sync of Study '{self.config.study_key}' is already running."
            ) from None

    def apply(self, plan: SyncPlan, *, on_progress: ProgressCallback | None = None) -> SyncReport:
        """Write exactly the changes in *plan*, Subjects before Visits."""
        if plan.study_key != self.config.study_key:
            raise ConfigurationError("This preview belongs to a different Study.")
        counts = plan.counts
        report = SyncReport(
            blocked=counts[SyncAction.BLOCKED.value], unchanged=counts[SyncAction.UNCHANGED.value]
        )
        with self._lock():
            _Writer(self.client, self.config, plan, report, on_progress).run()
            if self._state_path is not None and plan.writes:
                try:
                    self._record_history(self._state_path, report)
                except OSError as exc:
                    report.history_error = type(exc).__name__
        return report

    def _record_history(self, path: Path, report: SyncReport) -> None:
        entry = {
            "finishedAt": datetime.now(UTC).isoformat(timespec="seconds"),
            "vaultId": self.config.vault_id,
            "applied": len(report.applied),
            "failed": len(report.failed),
            "blocked": report.blocked,
            "unchanged": report.unchanged,
            "records": [
                {
                    "key": change.key,
                    "action": change.action.value,
                    "vaultRecordId": change.record_id,
                    "fields": sorted(change.values),
                    "ok": ok,
                }
                for ok, changes in (
                    (True, report.applied),
                    (False, [change for change, _ in report.failed]),
                )
                for change in changes
            ],
        }
        fd = os.open(history_path(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry) + "\n")


def history_path(config_path: Path) -> Path:
    """Return the history file that sits next to a mapping file."""
    return config_path.with_suffix(".history.jsonl")


def read_history(config_path: Path) -> list[dict[str, Any]]:
    """Return past runs, oldest first."""
    try:
        text = history_path(config_path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    try:
        return [json.loads(line) for line in text.splitlines() if line.strip()]
    except ValueError:
        raise ConfigurationError(
            f"The history file {history_path(config_path)} is damaged."
        ) from None


class _Writer:
    """Sends a plan in batches and records the outcome of every row."""

    def __init__(
        self,
        client: VeevaClient,
        config: VeevaStudyConfig,
        plan: SyncPlan,
        report: SyncReport,
        on_progress: ProgressCallback | None,
    ) -> None:
        self.client = client
        self.config = config
        self.rows = plan.writes
        self.report = report
        self.on_progress = on_progress
        self.created: dict[str, str] = {}
        self.stopped: str | None = None

    def run(self) -> None:
        """Write Subjects, then the Visits that depend on them."""
        for kind, mapping in (("subject", self.config.subjects), ("visit", self.config.visits)):
            if mapping is None:
                continue
            rows = [r for r in self.rows if r.kind == kind and self._resolve_subject(r)]
            creates = [r for r in rows if r.action is SyncAction.CREATE]
            updates = [r for r in rows if r.action is not SyncAction.CREATE]
            for group, creating in ((creates, True), (updates, False)):
                for start in range(0, len(group), MAX_BATCH_SIZE):
                    self._send(mapping, group[start : start + MAX_BATCH_SIZE], creating)

    def _resolve_subject(self, row: PlannedChange) -> bool:
        if row.pending_subject is None:
            return True
        reference, subject_key = row.pending_subject
        record_id = self.created.get(subject_key)
        if record_id is None:
            self._finish(row, "Skipped because its Subject was not created.")
            return False
        row.values[reference] = record_id
        return True

    def _send(self, mapping: ObjectMapping, batch: list[PlannedChange], creating: bool) -> None:
        if self.stopped:
            for row in batch:
                self._finish(row, self.stopped)
            return
        try:
            results = (
                self.client.upsert(
                    mapping.object_name, mapping.key_field, [row.values for row in batch]
                )
                if creating
                else self.client.update(
                    mapping.object_name, [{"id": row.record_id, **row.values} for row in batch]
                )
            )
        except VeevaApiError as exc:
            results = [RowResult(ok=False, error=str(exc))] * len(batch)
        except VeevaError as exc:
            results = [
                RowResult(ok=False, error=f"{exc} Outcome unknown; run the sync again.")
            ] * len(batch)
            self.stopped = "Not attempted because the connection to Vault was lost."
        for row, result in zip(batch, results, strict=True):
            if result.ok and creating:
                row.record_id = result.record_id
                if result.record_id:
                    self.created[row.key] = result.record_id
            self._finish(row, None if result.ok else result.error or "Vault gave no reason.")

    def _finish(self, row: PlannedChange, error: str | None) -> None:
        if error is None:
            self.report.applied.append(row)
        else:
            self.report.failed.append((row, error))
        if self.on_progress:
            done = len(self.report.applied) + len(self.report.failed)
            self.on_progress(done, len(self.rows))
