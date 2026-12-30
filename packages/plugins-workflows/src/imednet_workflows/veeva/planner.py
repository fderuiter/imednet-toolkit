"""Pure comparison of iMednet data with Vault data. Nothing here does I/O."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Any, Literal

from imednet.spi.models import Site, Subject, Visit

from .client import VaultField, VaultObject
from .config import ObjectMapping, VeevaStudyConfig

DATE_TYPES = frozenset({"Date"})
TEXT_TYPES = frozenset({"String", "LongText"})
STUDY_OBJECT = "study__v"
COUNTRY_OBJECT = "study_country__v"
SITE_OBJECT = "site__v"
VISIT_DEFINITION_OBJECT = "visit_def__v"

DELETED_REASON = "Deleted in iMednet but still live in Vault. Resolve in Vault."
MOVED_REASON = "Subject moved to another Site. Use Vault's Subject transfer."

EntityKind = Literal["subject", "visit"]


class SyncAction(StrEnum):
    """What the sync will do with one iMednet row."""

    CREATE = "create"
    LINK = "link"
    UPDATE = "update"
    UNCHANGED = "unchanged"
    BLOCKED = "blocked"


WRITE_ACTIONS = frozenset({SyncAction.CREATE, SyncAction.LINK, SyncAction.UPDATE})


@dataclass(frozen=True, slots=True)
class FieldChange:
    """One Vault field that would change."""

    field: str
    label: str
    before: str | None
    after: str
    source: str | None = None


@dataclass(slots=True)
class PlannedChange:
    """The decision for one iMednet Subject or Visit."""

    kind: EntityKind
    action: SyncAction
    key: str
    subject_label: str
    visit_label: str | None = None
    site_label: str | None = None
    record_id: str | None = None
    values: dict[str, Any] = field(default_factory=dict)
    changes: list[FieldChange] = field(default_factory=list)
    reason: str | None = None
    pending_subject: tuple[str, str] | None = None
    """``(reference field, Subject key)`` when the Subject is created in the same run."""


@dataclass(slots=True)
class SyncPlan:
    """Every decision for one Study, in the order it will be applied."""

    study_key: str
    changes: list[PlannedChange]
    warnings: list[str] = field(default_factory=list)
    vault_subjects: dict[int, int] = field(default_factory=dict)
    """Subjects already in Vault, counted per matched iMednet site ID."""
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    @property
    def counts(self) -> dict[str, int]:
        """Return the number of rows per action, including zeros."""
        tally = Counter(change.action for change in self.changes)
        return {action.value: tally[action] for action in SyncAction}

    @property
    def writes(self) -> list[PlannedChange]:
        """Return only the rows that would be written."""
        return [c for c in self.changes if c.action in WRITE_ACTIONS]


@dataclass(frozen=True, slots=True)
class SourceData:
    """The iMednet side of the comparison."""

    sites: Sequence[Site]
    subjects: Sequence[Subject]
    visits: Sequence[Visit]


@dataclass(frozen=True, slots=True)
class VaultData:
    """The Vault side of the comparison, limited to one Study."""

    subject_meta: VaultObject
    visit_meta: VaultObject | None
    sites: Sequence[Mapping[str, Any]]
    subjects: Sequence[Mapping[str, Any]]
    visits: Sequence[Mapping[str, Any]]
    visit_definitions: Sequence[Mapping[str, Any]]


class _BlockedError(Exception):
    """Internal signal that a row cannot be synced safely."""


@dataclass(frozen=True, slots=True)
class _Target:
    """A Vault object together with how iMednet maps onto it."""

    mapping: ObjectMapping
    meta: VaultObject


@dataclass(frozen=True, slots=True)
class _VisitIndex:
    """Vault visits and definitions arranged for matching."""

    target: _Target
    subject_field: str
    definition_field: str | None
    by_key: Mapping[str | None, Mapping[str, Any]]
    by_subject: Mapping[str | None, list[Mapping[str, Any]]]
    definitions: Mapping[str, list[str]]


def record_key(study_key: str, kind: str, source_id: int) -> str:
    """Return the stable EDC ID written to Vault."""
    return f"imednet:{study_key}:{kind}:{source_id}"


def scalar(value: Any) -> str | None:
    """Flatten a VQL value: picklists arrive as lists, blanks as None or ''."""
    if isinstance(value, list):
        if len(value) > 1:
            return ",".join(str(v) for v in value)
        value = value[0] if value else None
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return str(value).lower()
    return str(value)


def fold(value: Any) -> str:
    """Ignore capitals and extra spaces when comparing names."""
    return " ".join(str(value or "").split()).casefold()


def index_by_name(rows: Iterable[Mapping[str, Any]]) -> dict[str, list[str]]:
    """Return ``{folded name: record IDs}``. More than one ID means the name is ambiguous."""
    found: dict[str, list[str]] = defaultdict(list)
    for row in rows:
        found[fold(row.get("name__v"))].append(str(row["id"]))
    return found


def _fit(value: Any, target: VaultField) -> str:
    """Convert an iMednet value for a Vault field, or block the row."""
    text = str(value).strip()
    if target.type in DATE_TYPES:
        try:
            return date.fromisoformat(text[:10]).isoformat()
        except ValueError:
            raise _BlockedError(f"{target.label}: iMednet value is not a date.") from None
    if target.max_length is not None and len(text) > target.max_length:
        raise _BlockedError(f"{target.label}: longer than Vault's limit of {target.max_length}.")
    return text


class _Planner:
    def __init__(self, config: VeevaStudyConfig, source: SourceData, vault: VaultData) -> None:
        self.config = config
        self.source = source
        self.vault = vault
        self.warnings: list[str] = []
        self.claimed: set[str] = set()
        self.unmatched_intervals: set[str] = set()
        self.status_map = {fold(k): v for k, v in config.status_map.items()}
        self.site_rows = {str(row["id"]): row for row in vault.sites}

    def match_sites(self) -> dict[int, str]:
        """Match iMednet Sites to Vault Study Sites by explicit map, then by name."""
        by_name = index_by_name(self.vault.sites)
        matched: dict[int, str] = {}
        for site in self.source.sites:
            if site.site_id is None:
                continue
            explicit = self.config.site_map.get(str(site.site_id))
            if explicit:
                if explicit in self.site_rows:
                    matched[site.site_id] = explicit
                continue
            candidates = by_name.get(fold(site.site_name), [])
            if site.site_name and len(candidates) == 1:
                matched[site.site_id] = candidates[0]
        return matched

    def desired(self, target: _Target, row: Subject | Visit) -> dict[str, tuple[str, str]]:
        """Return ``{vault field: (value, iMednet attribute)}``, leaving out blanks."""
        result: dict[str, tuple[str, str]] = {}
        for name, source_attr in target.mapping.fields.items():
            value = getattr(row, source_attr)
            if value is None or not str(value).strip():
                continue
            if source_attr == "subject_status":
                mapped = self.status_map.get(fold(value))
                if mapped is None:
                    raise _BlockedError(f"Status '{value}' has no mapping. Add it to status_map.")
                if not mapped:
                    continue
                value = mapped
            result[name] = (_fit(value, target.meta.fields[name]), source_attr)
        return result

    def decide(
        self,
        change: PlannedChange,
        target: _Target,
        desired: Mapping[str, tuple[str, str]],
        existing: Mapping[str, Any] | None,
        references: Mapping[str, str],
    ) -> None:
        """Fill in *change* as a create, link, update or unchanged row."""
        mapping, meta = target.mapping, target.meta
        if existing is None:
            missing = [
                meta.fields[name].label
                for name in mapping.fields
                if name not in desired and meta.fields[name].required
            ]
            if missing:
                raise _BlockedError(
                    f"Vault requires {', '.join(missing)}, which is empty in iMednet."
                )
            change.action = SyncAction.CREATE
            key = _fit(change.key, meta.fields[mapping.key_field])
            change.values = {**mapping.constants, **references, mapping.key_field: key}
        else:
            change.record_id = str(existing["id"])
            self.claimed.add(change.record_id)
            change.action = SyncAction.UPDATE
            if scalar(existing.get(mapping.key_field)) is None:
                change.action = SyncAction.LINK
                change.values[mapping.key_field] = _fit(change.key, meta.fields[mapping.key_field])
        for name, (value, source_attr) in desired.items():
            before = scalar(existing.get(name)) if existing is not None else None
            if before != value:
                change.values[name] = value
                change.changes.append(
                    FieldChange(name, meta.fields[name].label, before, value, source_attr)
                )
        if not change.values:
            change.action = SyncAction.UNCHANGED

    def pick_unlinked(
        self, rows: Iterable[Mapping[str, Any]], key_field: str, what: str
    ) -> Mapping[str, Any] | None:
        """Choose the single existing record to adopt, or block when it is unclear."""
        free = [r for r in rows if str(r["id"]) not in self.claimed]
        unlinked = [r for r in free if scalar(r.get(key_field)) is None]
        if len(unlinked) > 1:
            raise _BlockedError(f"{len(unlinked)} unlinked Vault records match this {what}.")
        return unlinked[0] if unlinked else None

    def plan_subjects(self, sites: Mapping[int, str]) -> dict[int, PlannedChange]:
        """Plan every Subject and return the decisions by iMednet Subject ID."""
        target = _Target(self.config.subjects, self.vault.subject_meta)
        key_field = target.mapping.key_field
        site_field = target.meta.reference_field(SITE_OBJECT) or SITE_OBJECT
        by_key = {scalar(r.get(key_field)): r for r in self.vault.subjects}
        by_site_name: dict[tuple[str | None, str], list[Mapping[str, Any]]] = defaultdict(list)
        for record in self.vault.subjects:
            by_site_name[scalar(record.get(site_field)), fold(record.get("name__v"))].append(record)
        planned: dict[int, PlannedChange] = {}
        for subject in self.source.subjects:
            if subject.subject_id is None or subject.subject_id in planned:
                self.warnings.append("Skipped a Subject row with a missing or repeated ID.")
                continue
            key = record_key(self.config.study_key, "subject", subject.subject_id)
            existing = by_key.get(key)
            if subject.is_deleted and existing is None:
                continue
            change = PlannedChange(
                kind="subject",
                action=SyncAction.BLOCKED,
                key=key,
                subject_label=subject.subject_key or str(subject.subject_id),
                site_label=subject.site_name,
                record_id=str(existing["id"]) if existing else None,
            )
            planned[subject.subject_id] = change
            try:
                site_id = self.subject_site(subject, sites)
                if existing is None:
                    existing = self.pick_unlinked(
                        by_site_name[site_id, fold(subject.subject_key)], key_field, "Subject"
                    )
                elif scalar(existing.get(site_field)) != site_id:
                    raise _BlockedError(MOVED_REASON)
                references = self.parent_references(target.meta, site_id)
                self.decide(change, target, self.desired(target, subject), existing, references)
            except _BlockedError as exc:
                _block(change, exc)
        return planned

    @staticmethod
    def subject_site(subject: Subject, sites: Mapping[int, str]) -> str:
        """Return the Vault Study Site for a live Subject, or block the row."""
        if subject.is_deleted:
            raise _BlockedError(DELETED_REASON)
        site_id = sites.get(subject.site_id or 0)
        if site_id is None:
            raise _BlockedError(
                f"Site '{subject.site_name}' has no matching Vault Study Site. Add it to site_map."
            )
        return site_id

    def parent_references(self, meta: VaultObject, site_id: str) -> dict[str, str]:
        """Return the Study, Study Country and Study Site references an object supports."""
        values = {
            STUDY_OBJECT: self.config.vault_study_id,
            COUNTRY_OBJECT: scalar(self.site_rows[site_id].get(COUNTRY_OBJECT)),
            SITE_OBJECT: site_id,
        }
        result: dict[str, str] = {}
        for target, value in values.items():
            name = meta.reference_field(target)
            if name and value and name in meta.fields and meta.fields[name].editable:
                result[name] = value
        return result

    def index_visits(self, target: _Target) -> _VisitIndex:
        """Arrange the Vault's visits by key and Subject, and its definitions by name."""
        subject_field = target.meta.reference_field(self.config.subjects.object_name) or ""
        by_subject: dict[str | None, list[Mapping[str, Any]]] = defaultdict(list)
        for record in self.vault.visits:
            by_subject[scalar(record.get(subject_field))].append(record)
        return _VisitIndex(
            target=target,
            subject_field=subject_field,
            definition_field=target.meta.reference_field(VISIT_DEFINITION_OBJECT),
            by_key={scalar(r.get(target.mapping.key_field)): r for r in self.vault.visits},
            by_subject=by_subject,
            definitions=index_by_name(self.vault.visit_definitions),
        )

    def plan_visits(
        self, sites: Mapping[int, str], subjects: Mapping[int, PlannedChange]
    ) -> list[PlannedChange]:
        """Plan every Visit whose Subject is, or will be, in Vault."""
        if self.config.visits is None or self.vault.visit_meta is None:
            return []
        index = self.index_visits(_Target(self.config.visits, self.vault.visit_meta))
        by_id = {s.subject_id: s for s in self.source.subjects}
        seen: set[int] = set()
        result: list[PlannedChange] = []
        for visit in self.source.visits:
            if visit.visit_id is None or visit.visit_id in seen:
                self.warnings.append("Skipped a Visit row with a missing or repeated ID.")
                continue
            seen.add(visit.visit_id)
            key = record_key(self.config.study_key, "visit", visit.visit_id)
            existing = index.by_key.get(key)
            subject = by_id.get(visit.subject_id)
            if (visit.deleted and existing is None) or (subject and subject.is_deleted):
                continue
            change = PlannedChange(
                kind="visit",
                action=SyncAction.BLOCKED,
                key=key,
                subject_label=visit.subject_key or str(visit.subject_id),
                site_label=subject.site_name if subject else None,
                visit_label=visit.interval_name or str(visit.visit_id),
                record_id=str(existing["id"]) if existing else None,
            )
            result.append(change)
            try:
                parent = subjects.get(visit.subject_id or 0)
                site_id = sites.get(subject.site_id or 0) if subject else None
                if visit.deleted:
                    raise _BlockedError(DELETED_REASON)
                if parent is None or site_id is None or not _will_exist(parent):
                    raise _BlockedError(
                        "Its Subject is not in Vault yet. Resolve the Subject first."
                    )
                if parent.reason == MOVED_REASON:
                    # A new Visit would carry the new Site while its Subject has the old one.
                    raise _BlockedError("Its Subject moved to another Site. Resolve that first.")
                self.plan_visit(change, visit, index, (parent, site_id), existing)
            except _BlockedError as exc:
                _block(change, exc)
        if self.unmatched_intervals:
            names = ", ".join(sorted(self.unmatched_intervals))
            self.warnings.append(f"No Vault Visit Definition matches: {names}.")
        return result

    def plan_visit(
        self,
        change: PlannedChange,
        visit: Visit,
        index: _VisitIndex,
        parent: tuple[PlannedChange, str],
        existing: Mapping[str, Any] | None,
    ) -> None:
        """Decide one Visit, given its planned Subject and that Subject's Vault Site."""
        subject, site_id = parent
        meta = index.target.meta
        definition = self.match_definition(visit, index.definitions)
        definition_meta = meta.fields.get(index.definition_field or "")
        if definition is None and definition_meta is not None:
            if definition_meta.required and existing is None:
                raise _BlockedError(
                    f"'{visit.interval_name}' has no matching Vault Visit Definition. "
                    "Add it to visit_definition_map."
                )
            self.unmatched_intervals.add(str(visit.interval_name))
        desired = self.desired(index.target, visit)
        if existing is None and subject.record_id:
            same = self.same_visit(
                index.by_subject.get(subject.record_id, []),
                index.definition_field,
                definition,
                desired,
            )
            existing = self.pick_unlinked(same, index.target.mapping.key_field, "Visit")
        references = self.parent_references(meta, site_id)
        if definition and index.definition_field:
            references[index.definition_field] = definition
        if subject.record_id:
            references[index.subject_field] = subject.record_id
        self.decide(change, index.target, desired, existing, references)
        if change.action is SyncAction.CREATE and not subject.record_id:
            change.pending_subject = (index.subject_field, subject.key)

    def match_definition(self, visit: Visit, definitions: Mapping[str, list[str]]) -> str | None:
        """Match an iMednet interval to a Vault Visit Definition."""
        explicit = self.config.visit_definition_map.get(visit.interval_name or "")
        if explicit:
            return explicit
        found = definitions.get(fold(visit.interval_name), [])
        return found[0] if visit.interval_name and len(found) == 1 else None

    @staticmethod
    def same_visit(
        records: Sequence[Mapping[str, Any]],
        definition_field: str | None,
        definition: str | None,
        desired: Mapping[str, tuple[str, str]],
    ) -> list[Mapping[str, Any]]:
        """Return this Subject's Vault visits that represent the same clinical visit."""
        if definition and definition_field:
            same = [r for r in records if scalar(r.get(definition_field)) == definition]
        elif "name__v" in desired:
            same = [r for r in records if fold(r.get("name__v")) == fold(desired["name__v"][0])]
        else:
            return []
        dated = next((name for name, (_, src) in desired.items() if src == "visit_date"), None)
        if dated is None:
            return same
        # Never adopt a visit that Vault records on a different day.
        exact = [r for r in same if scalar(r.get(dated)) == desired[dated][0]]
        return exact or [r for r in same if scalar(r.get(dated)) is None]


def _will_exist(change: PlannedChange) -> bool:
    return change.action is not SyncAction.BLOCKED or change.record_id is not None


def _block(change: PlannedChange, exc: _BlockedError) -> None:
    change.action = SyncAction.BLOCKED
    change.reason = str(exc)
    change.values = {}
    change.changes = []


def build_plan(config: VeevaStudyConfig, source: SourceData, vault: VaultData) -> SyncPlan:
    """Compare both sides and return one decision per iMednet Subject and Visit."""
    planner = _Planner(config, source, vault)
    sites = planner.match_sites()
    subjects = planner.plan_subjects(sites)
    visits = planner.plan_visits(sites, subjects)
    site_field = vault.subject_meta.reference_field(SITE_OBJECT) or SITE_OBJECT
    per_site = Counter(scalar(row.get(site_field)) for row in vault.subjects)
    return SyncPlan(
        study_key=config.study_key,
        changes=[*subjects.values(), *visits],
        warnings=list(dict.fromkeys(planner.warnings)),
        vault_subjects={site: per_site[vault_site] for site, vault_site in sites.items()},
    )
