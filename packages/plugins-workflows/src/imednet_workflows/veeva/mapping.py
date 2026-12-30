"""Reviews and edits a Study's mapping, using the Vault's own setup to suggest matches."""

from __future__ import annotations

import difflib
import re
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum

from imednet.errors import ConfigurationError

from .client import VaultField, VaultObject
from .config import (
    OBJECT_TYPE_FIELD,
    SUBJECT_SOURCES,
    VISIT_SOURCES,
    ObjectMapping,
    VeevaStudyConfig,
)
from .connector import STATUS_FIELD_NAMES, STATUS_SUGGESTIONS, VeevaConnector, field_problem
from .planner import SITE_OBJECT, VISIT_DEFINITION_OBJECT, SourceData, fold, index_by_name

STANDARD = "Standard Veeva field"
SAME_LABEL = "Same label"
SIMILAR_LABEL = "Similar label"
SAME_NAME = "Same name"
SIMILAR_NAME = "Similar name"

# Status fields that describe the Vault record itself, not the Subject.
_RECORD_STATUS_FIELDS = frozenset({"status__v", "state__v", "state_stage_id__sys"})
_STANDARD_FIELDS: dict[str, dict[str, tuple[str, ...]]] = {
    "subjects": {
        "subject_key": ("name__v",),
        "subject_status": STATUS_FIELD_NAMES,
        "enrollment_start_date": ("enrolled_date__v",),
    },
    "visits": {
        "interval_name": ("name__v",),
        "visit_date": ("visit_date__v",),
        "due_date": ("planned_date__v",),
    },
}
_LABELS: dict[str, tuple[str, ...]] = {
    "subject_key": ("subject key", "subject number", "screening number"),
    "subject_status": ("subject status",),
    "enrollment_start_date": ("enrollment date", "enrolled date", "date enrolled"),
    "subject_id": ("imednet subject id",),
    "subject_oid": ("subject oid",),
    "site_name": ("site name",),
    "interval_name": ("interval name", "visit name"),
    "visit_date": ("visit date", "actual visit date", "date of visit"),
    "due_date": ("due date", "planned date", "scheduled date", "target date"),
    "start_date": ("visit start date", "start date"),
    "end_date": ("visit end date", "end date"),
    "visit_id": ("imednet visit id",),
    "interval_id": ("imednet interval id",),
}
_WEAK_WORDS = frozenset({"date", "of", "the", "id", "name", "subject", "imednet"})


class MappingState(StrEnum):
    """How much attention a mapping item needs."""

    FIX = "fix"
    REVIEW = "review"
    OK = "ok"
    UNUSED = "unused"


@dataclass(frozen=True, slots=True)
class Choice:
    """A Vault value that could be used. *reason* is set when it is a suggestion."""

    value: str
    label: str
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class MappingItem:
    """One decision in the mapping, with what this Vault offers for it.

    ``section`` is ``subjects``, ``visits``, ``constants.subjects``, ``constants.visits``,
    ``status``, ``site`` or ``interval``. For constants ``key`` is the Vault field to fill.
    Everywhere else it is the iMednet value, and ``target`` is the Vault side.
    """

    section: str
    key: str
    label: str
    state: MappingState
    target: str | None = None
    target_label: str | None = None
    note: str = ""
    choices: tuple[Choice, ...] = ()

    @property
    def suggestion(self) -> Choice | None:
        """Return the best suggested choice that is not already in use."""
        return next((c for c in self.choices if c.reason and c.value != self.target), None)

    @property
    def needs_attention(self) -> bool:
        """Return True when a person should look at this item."""
        return self.state in {MappingState.FIX, MappingState.REVIEW}


def _words(text: str) -> frozenset[str]:
    return frozenset(re.findall(r"[a-z0-9]+", text.casefold()))


def _field_reason(entity: str, source: str, target: VaultField) -> str | None:
    """Explain why a Vault field looks like an iMednet value, or return None."""
    if target.name in _STANDARD_FIELDS[entity].get(source, ()):
        return STANDARD
    words = _words(target.label)
    known = [_words(label) for label in _LABELS[source]]
    if words in known:
        return SAME_LABEL
    strong = words - _WEAK_WORDS
    for label in known:
        wanted = label - _WEAK_WORDS
        if wanted and strong and len(wanted & strong) / len(wanted | strong) >= 0.5:
            return SIMILAR_LABEL
    return None


_REASON_ORDER = (STANDARD, SAME_LABEL, SAME_NAME, SIMILAR_LABEL, SIMILAR_NAME, None)


def _ranked(choices: Iterable[Choice]) -> tuple[Choice, ...]:
    return tuple(sorted(choices, key=lambda c: (_REASON_ORDER.index(c.reason), c.label.casefold())))


def field_choices(
    entity: str, source: str, meta: VaultObject, key_field: str
) -> tuple[Choice, ...]:
    """Return the Vault fields that can hold an iMednet value, best match first."""
    return _ranked(
        Choice(name, target.label, _field_reason(entity, source, target))
        for name, target in meta.fields.items()
        if name != key_field
        and name not in _RECORD_STATUS_FIELDS
        and field_problem(target, source) is None
    )


def confident_field(
    entity: str, source: str, meta: VaultObject, mapping: ObjectMapping
) -> str | None:
    """Return the one free field that clearly matches, or None when there is any doubt."""
    clear = [
        c
        for c in field_choices(entity, source, meta, mapping.key_field)
        if c.reason in {STANDARD, SAME_LABEL} and c.value not in mapping.fields
    ]
    best = [c for c in clear if c.reason == STANDARD] or clear
    return best[0].value if len(best) == 1 else None


def _name_choices(text: str, names: Mapping[str, str]) -> tuple[Choice, ...]:
    """Return records to match *text* with, similar names first."""

    def reason(name: str) -> str | None:
        if fold(name) == fold(text):
            return SAME_NAME
        close = difflib.SequenceMatcher(None, fold(name), fold(text)).ratio() >= 0.6
        return SIMILAR_NAME if close else None

    return _ranked(Choice(key, name, reason(name)) for key, name in names.items())


def _pick(choices: Iterable[Choice], text: str) -> str:
    """Return the value of the choice named *text*, by value or label."""
    items = list(choices)
    if any(c.value == text for c in items):
        return text
    named = [c.value for c in items if fold(c.label) == fold(text)]
    if len(named) == 1:
        return named[0]
    if named:
        raise ConfigurationError(
            f"'{text}' is used more than once. Pass one of: {', '.join(named)}."
        )
    known = {fold(name): name for c in items for name in (c.value, c.label)}
    close = [known[key] for key in difflib.get_close_matches(fold(text), known, n=3, cutoff=0.5)]
    raise ConfigurationError(
        f"This Vault has no '{text}' that fits here."
        + (f" Did you mean: {', '.join(close)}?" if close else "")
    )


class MappingEditor:
    """Shows what each part of a mapping points at, and changes it after checking the Vault.

    Only ``connector.config`` changes. Saving it is up to the caller, and Vault is only read.
    """

    def __init__(self, connector: VeevaConnector, source: SourceData) -> None:
        """Bind a connector and the Study's iMednet data."""
        self.connector = connector
        self.source = source
        self._names: dict[str, dict[str, str]] = {}

    @property
    def config(self) -> VeevaStudyConfig:
        """Return the mapping being edited."""
        return self.connector.config

    # --- review ------------------------------------------------------------------------------

    def review(self) -> list[MappingItem]:
        """Return every mapping decision and what this Vault offers for it."""
        items: list[MappingItem] = []
        for entity, mapping in self._entities():
            items += self._review_fields(entity, mapping)
            items += self._review_constants(entity, mapping)
        items += self._review_statuses()
        items += self._review_sites()
        items += self._review_intervals()
        return items

    def _entities(self) -> Iterator[tuple[str, ObjectMapping]]:
        yield "subjects", self.config.subjects
        if self.config.visits is not None:
            yield "visits", self.config.visits

    def _review_fields(self, entity: str, mapping: ObjectMapping) -> Iterator[MappingItem]:
        meta = self.connector.describe(mapping.object_name)
        unfilled = {f.name for f in self.connector.unfilled_fields(mapping)}
        kind = self.connector.record_type(mapping)
        on_type = set(kind.fields) if kind and kind.fields else set(meta.fields)
        for source, label in _sources(entity).items():
            choices = tuple(
                c
                for c in field_choices(entity, source, meta, mapping.key_field)
                if c.value in on_type and mapping.fields.get(c.value, source) == source
            )
            targets = [name for name, value in mapping.fields.items() if value == source]
            for name in targets:
                target = meta.fields.get(name)
                problem = field_problem(target, source)
                state = MappingState.FIX if problem else MappingState.OK
                note = f"{name} {problem}" if problem else ""
                if not problem and name not in on_type:
                    state = MappingState.REVIEW
                    note = "The object type for new records does not use this field."
                yield MappingItem(
                    entity,
                    source,
                    label,
                    state,
                    target=name,
                    target_label=target.label if target else None,
                    note=note,
                    choices=choices,
                )
            if targets:
                continue
            item = MappingItem(entity, source, label, MappingState.UNUSED, choices=choices)
            if item.suggestion is not None:
                needed = item.suggestion.value in unfilled
                item = replace(
                    item,
                    state=MappingState.REVIEW,
                    note="Vault requires this field." if needed else "Not synced yet.",
                )
            yield item

    def _review_constants(self, entity: str, mapping: ObjectMapping) -> Iterator[MappingItem]:
        meta = self.connector.describe(mapping.object_name)
        section = f"constants.{entity}"
        types = self.connector.types(mapping.object_name)
        for name, value in mapping.constants.items():
            field = meta.fields.get(name)
            choices = self._constant_choices(entity, name)
            known = name == OBJECT_TYPE_FIELD or field is not None
            valid = known and (not choices or str(value) in {c.value for c in choices})
            yield MappingItem(
                section,
                name,
                field.label if field else "Object type",
                MappingState.OK if valid else MappingState.FIX,
                target=str(value),
                target_label=next((c.label for c in choices if c.value == str(value)), None),
                note="" if valid else "This Vault does not have this field or value.",
                choices=choices,
            )
        if len(types) > 1 and not {OBJECT_TYPE_FIELD, "object_type__v"} & set(mapping.constants):
            default = self.connector.record_type(mapping)
            default_label = default.label if default else "unknown"
            yield MappingItem(
                section,
                OBJECT_TYPE_FIELD,
                "Object type",
                MappingState.REVIEW,
                note=f"New records get the default type, {default_label}.",
                choices=self._constant_choices(entity, OBJECT_TYPE_FIELD),
            )
        for field in self.connector.unfilled_fields(mapping):
            if not self._has_source(entity, field):
                yield MappingItem(
                    section,
                    field.name,
                    field.label,
                    MappingState.REVIEW,
                    note="Vault requires this. Set a fixed value unless Vault fills it in.",
                    choices=self._constant_choices(entity, field.name),
                )

    def _has_source(self, entity: str, field: VaultField) -> bool:
        """Return True when an unmapped iMednet value is suggested for this field."""
        used = set(self._mapping(entity).fields.values())
        return any(
            _field_reason(entity, source, field) and field_problem(field, source) is None
            for source in _sources(entity)
            if source not in used
        )

    def _constant_choices(self, entity: str, name: str) -> tuple[Choice, ...]:
        """Return the values a field accepts, or nothing when any text will do."""
        mapping = self._mapping(entity)
        if name == OBJECT_TYPE_FIELD:
            types = self.connector.types(mapping.object_name)
            return tuple(Choice(t.name, t.label) for t in types)
        field = self.connector.describe(mapping.object_name).fields.get(name)
        if field is None:
            return ()
        if field.type == "Boolean":
            return (Choice("True", "Yes"), Choice("False", "No"))
        if field.picklist:
            values = self.connector.picklist(field.picklist)
            return tuple(Choice(value, label) for value, label in values.items())
        return ()

    def _statuses(self) -> dict[str, str] | None:
        """Return the values of the mapped status field, or None when no status is synced."""
        meta = self.connector.describe(self.config.subjects.object_name)
        for name, source in self.config.subjects.fields.items():
            if source == "subject_status" and name in meta.fields:
                picklist = meta.fields[name].picklist
                return self.connector.picklist(picklist) if picklist else {}
        return None

    def _review_statuses(self) -> Iterator[MappingItem]:
        values = self._statuses()
        if values is None:
            return
        mapped = {fold(status): value for status, value in self.config.status_map.items()}
        in_use = Counter(
            str(s.subject_status)
            for s in self.source.subjects
            if s.subject_status and not s.is_deleted
        )
        names = {fold(name): name for name in (*in_use, *self.config.status_map)}
        for key, status in sorted(names.items()):
            wanted = {fold(status), *(fold(s) for s in STATUS_SUGGESTIONS.get(status, ()))}
            choices = _ranked(
                Choice(value, label, SAME_LABEL if fold(label) in wanted else None)
                for value, label in values.items()
            )
            target = mapped.get(key)
            state, note = MappingState.OK, ""
            if target is None:
                state = MappingState.FIX
                note = f"{_count(in_use[status], 'Subject')} with this status cannot sync."
            elif target == "":
                note = "The Vault status is left alone."
            elif values and target not in values:
                state, note = MappingState.FIX, f"This Vault has no status '{target}'."
            yield MappingItem(
                "status",
                status,
                status,
                state,
                target=target,
                target_label=values.get(target or ""),
                note=note,
                choices=choices,
            )

    def _records(self, object_name: str) -> dict[str, str]:
        if object_name not in self._names:
            self._names[object_name] = self.connector.names(object_name)
        return self._names[object_name]

    def _review_sites(self) -> Iterator[MappingItem]:
        names = self._records(SITE_OBJECT)
        counts = Counter(s.site_id for s in self.source.subjects if not s.is_deleted)
        for site in self.source.sites:
            if site.site_id is None:
                continue
            item = _match_record(
                "site", str(site.site_id), site.site_name or str(site.site_id),
                self.config.site_map.get(str(site.site_id)), names,
            )  # fmt: skip
            if item.target is None and not counts[site.site_id]:
                item = replace(item, state=MappingState.UNUSED, note="It has no Subjects yet.")
            elif item.target is None:
                note = f"{item.note} {_count(counts[site.site_id], 'Subject')} cannot sync."
                item = replace(item, note=note)
            yield item

    def _review_intervals(self) -> Iterator[MappingItem]:
        visits = self.config.visits
        if visits is None:
            return
        meta = self.connector.describe(visits.object_name)
        field = meta.fields.get(meta.reference_field(VISIT_DEFINITION_OBJECT) or "")
        if field is None:
            return
        names = self._records(VISIT_DEFINITION_OBJECT)
        used = {v.interval_name for v in self.source.visits if v.interval_name and not v.deleted}
        for interval in sorted(used | set(self.config.visit_definition_map)):
            explicit = self.config.visit_definition_map.get(interval)
            item = _match_record("interval", interval, interval, explicit, names)
            if item.target is None and not field.required:
                note = f"{item.note} Its Visits sync without a Visit Definition."
                item = replace(item, state=MappingState.REVIEW, note=note)
            yield item

    # --- edit --------------------------------------------------------------------------------

    def choose(self, item: MappingItem, value: str | None) -> None:
        """Point an item at a Vault value given by name or label. None clears it.

        Raises:
            ConfigurationError: If this Vault cannot accept the value. Nothing is changed.
        """
        section, key = item.section, item.key
        if section.startswith("constants."):
            entity = section.removeprefix("constants.")
            if value is None:
                self._mapping(entity).constants.pop(key, None)
            else:
                self.set_constant(entity, key, value)
        elif section in {"subjects", "visits"}:
            self._choose_field(item, value)
        elif section == "status":
            self.set_status(key, value or "")
        elif value is None:
            self._record_map(section).pop(key, None)
        else:
            self.set_record(section, key, value)

    def _choose_field(self, item: MappingItem, value: str | None) -> None:
        fields = self._mapping(item.section).fields
        if value is not None:
            value = self.set_field(item.section, value, item.key)
        if item.target is not None and item.target != value:
            fields.pop(item.target, None)

    def set_field(self, entity: str, field: str, source: str) -> str:
        """Fill a Vault field, given by name or label, from an iMednet value."""
        mapping = self._mapping(entity)
        if source not in _sources(entity):
            raise ConfigurationError(
                f"'{source}' is not an iMednet value for {entity}. "
                f"Choose from: {', '.join(_sources(entity))}."
            )
        meta = self.connector.describe(mapping.object_name)
        name = _pick((Choice(f.name, f.label) for f in meta.fields.values()), field)
        problem = field_problem(meta.fields[name], source)
        if name == mapping.key_field:
            problem = "holds the connector's own key."
        if problem:
            raise ConfigurationError(f"{meta.name}.{name} {problem}")
        mapping.fields[name] = source
        mapping.constants.pop(name, None)
        return name

    def set_constant(self, entity: str, name: str, value: str) -> None:
        """Give a Vault field a fixed value for new records."""
        mapping = self._mapping(entity)
        meta = self.connector.describe(mapping.object_name)
        if name in {mapping.key_field, *mapping.fields}:
            raise ConfigurationError(f"{meta.name}.{name} is already filled in.")
        choices = self._constant_choices(entity, name)
        if name != OBJECT_TYPE_FIELD:
            field = meta.fields.get(name)
            if field is None or not field.editable:
                raise ConfigurationError(f"{meta.name}.{name} does not exist or is read-only.")
            if field.max_length is not None and len(value) > field.max_length:
                raise ConfigurationError(
                    f"{field.label} accepts up to {field.max_length} characters."
                )
        picked = _pick(choices, value) if choices or name == OBJECT_TYPE_FIELD else value
        kind = meta.fields[name].type if name != OBJECT_TYPE_FIELD else ""
        if kind == "Boolean":
            mapping.constants[name] = picked == "True"
        else:
            mapping.constants[name] = (
                int(picked) if kind == "Number" and picked.isdecimal() else picked
            )

    def set_status(self, status: str, value: str) -> None:
        """Map an iMednet status to a Vault status. An empty value leaves Vault's alone."""
        if value:
            values = self._statuses()
            if values is None:
                raise ConfigurationError("Map subject_status to a Vault field first.")
            if values:
                value = _pick((Choice(name, label) for name, label in values.items()), value)
        for existing in [s for s in self.config.status_map if fold(s) == fold(status)]:
            del self.config.status_map[existing]
        self.config.status_map[status] = value

    def set_record(self, section: str, key: str, value: str) -> None:
        """Match an iMednet Site or interval to a Vault record, by ID or name."""
        if section == "site":
            key = self._site_id(key)
        elif key not in {v.interval_name for v in self.source.visits}:
            raise ConfigurationError(f"This Study has no Visits for the interval '{key}'.")
        target = SITE_OBJECT if section == "site" else VISIT_DEFINITION_OBJECT
        names = self._records(target)
        record = _pick((Choice(record, name) for record, name in names.items()), value)
        self._record_map(section)[key] = record

    def _site_id(self, text: str) -> str:
        sites = [Choice(str(s.site_id), s.site_name or "") for s in self.source.sites if s.site_id]
        try:
            return _pick(sites, text)
        except ConfigurationError:
            raise ConfigurationError(f"No single iMednet Site matches '{text}'.") from None

    def assign(self, text: str) -> None:
        """Apply one ``section.name=value`` setting, as typed on the command line."""
        path, separator, value = text.partition("=")
        section, dot, name = path.strip().partition(".")
        value = value.strip()
        if not separator or not dot or not name or section not in _SECTIONS:
            raise ConfigurationError(
                f"Cannot read '{text}'. Use SECTION.NAME=VALUE, where SECTION is one of: "
                f"{', '.join(_SECTIONS)}."
            )
        if section in {"subjects", "visits"}:
            self.set_field(section, name, value)
        elif section == "status":
            self.set_status(name, value)
        else:
            self.set_record(section, name, value)

    def assign_constant(self, text: str) -> None:
        """Apply one ``subjects.field=value`` or ``visits.field=value`` fixed value."""
        path, separator, value = text.partition("=")
        entity, dot, name = path.strip().partition(".")
        if not separator or not dot or not value.strip() or entity not in {"subjects", "visits"}:
            raise ConfigurationError(
                f"Cannot read '{text}'. Use subjects.FIELD=VALUE or visits.FIELD=VALUE."
            )
        self.set_constant(entity, name, value.strip())

    def remove(self, text: str) -> None:
        """Remove one ``section.name`` entry from the mapping."""
        section, _, name = text.strip().partition(".")
        stores: list[dict[str, str] | dict[str, str | bool | int]] = []
        if section in {"subjects", "visits"}:
            mapping = self._mapping(section)
            stores = [mapping.fields, mapping.constants]
        elif section in _SECTIONS:
            stores = [self._record_map(section)]
        for store in stores:
            if name in store:
                del store[name]
                return
        raise ConfigurationError(f"The mapping has no entry '{text}'.")

    def _mapping(self, entity: str) -> ObjectMapping:
        mapping = self.config.subjects if entity == "subjects" else self.config.visits
        if mapping is None:
            raise ConfigurationError("This mapping does not sync Visits.")
        return mapping

    def _record_map(self, section: str) -> dict[str, str]:
        return {
            "status": self.config.status_map,
            "site": self.config.site_map,
            "interval": self.config.visit_definition_map,
        }[section]


_SECTIONS = ("subjects", "visits", "status", "site", "interval")


def _sources(entity: str) -> dict[str, str]:
    return SUBJECT_SOURCES if entity == "subjects" else VISIT_SOURCES


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _match_record(
    section: str, key: str, label: str, explicit: str | None, names: Mapping[str, str]
) -> MappingItem:
    """Describe how a Site or interval matches a Vault record, the way a sync would."""
    choices = _name_choices(label, names)
    base = MappingItem(section, key, label, MappingState.FIX, choices=choices)
    if explicit:
        if explicit in names:
            return replace(
                base, state=MappingState.OK, target=explicit, target_label=names[explicit]
            )
        return replace(base, target=explicit, note=f"Vault record {explicit} was not found.")
    rows = [{"id": record, "name__v": name} for record, name in names.items()]
    found = index_by_name(rows).get(fold(label), [])
    if len(found) == 1:
        return replace(
            base,
            state=MappingState.OK,
            target=found[0],
            target_label=names[found[0]],
            note="Matched by name.",
        )
    note = (
        f"{len(found)} Vault records have this name." if found else "No Vault record has this name."
    )
    return replace(base, note=note)
