"""Reads how a Vault is set up: its objects, fields, types, picklists and permissions."""

from __future__ import annotations

import difflib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from imednet.errors import ConfigurationError

from .client import ObjectSummary, ObjectType, VaultObject, VeevaApiError, VeevaClient
from .config import VeevaStudyConfig
from .planner import COUNTRY_OBJECT, SITE_OBJECT, STUDY_OBJECT, VISIT_DEFINITION_OBJECT

if TYPE_CHECKING:
    from .connector import VeevaConnector

# The object name differs between Vaults. The first one that exists is used.
SUBJECT_OBJECTS = ("subject__clin", "subject__v")
VISIT_OBJECTS = ("visit__v", "event__v")

LINKED = "Linked to"
WRITTEN = "Written to"


@dataclass(frozen=True, slots=True)
class ObjectSetup:
    """Everything the connector can learn about one object."""

    meta: VaultObject
    use: str | None
    types: tuple[ObjectType, ...]
    permissions: Mapping[str, bool] | None
    picklists: Mapping[str, Mapping[str, str]]


@dataclass(slots=True)
class VaultSetup:
    """A read-only picture of a Vault's configuration."""

    objects: list[ObjectSetup] = field(default_factory=list)
    missing: dict[str, str] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)


def find_objects(catalog: Iterable[ObjectSummary]) -> tuple[str | None, str | None]:
    """Return this Vault's Subject and Subject Visit objects, where they exist."""
    names = {item.name for item in catalog if item.active}
    subject = next((name for name in SUBJECT_OBJECTS if name in names), None)
    visit = next((name for name in VISIT_OBJECTS if name in names), None)
    return subject, visit


def connector_objects(
    config: VeevaStudyConfig | None, catalog: Iterable[ObjectSummary] = ()
) -> dict[str, str]:
    """Return ``{object name: how the connector uses it}`` for a mapping or a new Vault."""
    if config is not None:
        subject: str | None = config.subjects.object_name
        visit = config.visits.object_name if config.visits else None
    else:
        subject, visit = find_objects(catalog)
    uses = dict.fromkeys((STUDY_OBJECT, COUNTRY_OBJECT, SITE_OBJECT), LINKED)
    uses[subject or SUBJECT_OBJECTS[0]] = WRITTEN
    if visit or config is None:
        uses[VISIT_DEFINITION_OBJECT] = LINKED
        uses[visit or VISIT_OBJECTS[0]] = WRITTEN
    return uses


def resolve_object(catalog: Iterable[ObjectSummary], text: str) -> str:
    """Return the object called *text*, by name or label, or suggest similar ones."""
    items = list(catalog)
    if any(item.name == text for item in items):
        return text
    labelled = [item.name for item in items if item.label.casefold() == text.casefold()]
    if len(labelled) == 1:
        return labelled[0]
    known = {key.casefold(): item.name for item in items for key in (item.name, item.label)}
    close = difflib.get_close_matches(text.casefold(), known, n=3, cutoff=0.5)
    similar = ", ".join(dict.fromkeys([*labelled, *(known[key] for key in close)]))
    raise ConfigurationError(
        f"This Vault has no single object called '{text}'."
        + (f" Did you mean: {similar}?" if similar else "")
    )


def inspect_vault(
    client: VeevaClient,
    names: Mapping[str, str | None],
    *,
    on_object: Callable[[str], None] | None = None,
    connector: VeevaConnector | None = None,
    include_permissions: bool = True,
) -> VaultSetup:
    """Read the setup of the given objects. Nothing in the Vault is changed.

    Args:
        client: Connected Vault client.
        names: Object names, each with how the connector uses it, or None.
        on_object: Called with each object name before it is read.
        connector: Optional open connector whose metadata caches should be reused.
        include_permissions: Whether to query per-object permissions.

    Returns:
        The objects found, those that could not be read with the reason, and notes on
        anything this user may not see.
    """
    setup = VaultSetup()
    types: dict[str, tuple[ObjectType, ...]] = {}
    if connector is None:
        try:
            types = client.object_types()
        except VeevaApiError as exc:
            setup.notes.append(f"Object types could not be read: {exc.vault_message}")
    picklists: dict[str, Mapping[str, str]] = {}
    for name, use in names.items():
        if on_object:
            on_object(name)
        try:
            meta = connector.describe(name) if connector is not None else client.describe(name)
        except VeevaApiError as exc:
            setup.missing[name] = exc.vault_message
            continue
        for picklist in {f.picklist for f in meta.fields.values() if f.picklist} - set(picklists):
            try:
                picklists[picklist] = (
                    connector.picklist(picklist)
                    if connector is not None
                    else client.picklist(picklist)
                )
            except VeevaApiError as exc:
                picklists[picklist] = {}
                setup.notes.append(f"Picklist {picklist} could not be read: {exc.vault_message}")
        object_types = (
            connector.types(name)
            if connector is not None
            else tuple(t for t in types.get(name, ()) if t.active)
        )
        setup.objects.append(
            ObjectSetup(
                meta=meta,
                use=use,
                types=object_types,
                permissions=_permissions(client, name) if include_permissions else None,
                picklists={
                    f.picklist: picklists[f.picklist] for f in meta.fields.values() if f.picklist
                },
            )
        )
    return setup


def _permissions(client: VeevaClient, name: str) -> Mapping[str, bool] | None:
    try:
        return client.permissions(name) or None
    except VeevaApiError:
        return None


def object_row(item: ObjectSetup) -> dict[str, Any]:
    """Summarize one object."""
    fields = item.meta.fields.values()
    allowed = item.permissions
    return {
        "object": item.meta.name,
        "label": item.meta.label,
        "use": item.use,
        "fields": len(fields),
        "requiredFields": sum(f.required for f in fields),
        "customFields": sum(f.custom for f in fields),
        "types": [t.label for t in item.types],
        "access": None if allowed is None else [name for name, ok in allowed.items() if ok],
    }


def mapped_from(config: VeevaStudyConfig | None, object_name: str, field_name: str) -> str | None:
    """Return what fills a Vault field: an iMednet value, a fixed value or the key."""
    if config is None:
        return None
    for mapping in filter(None, (config.subjects, config.visits)):
        if mapping.object_name != object_name:
            continue
        if field_name == mapping.key_field:
            return "connector key"
        if field_name in mapping.constants:
            return f"fixed value: {mapping.constants[field_name]}"
        return mapping.fields.get(field_name)
    return None


def field_rows(item: ObjectSetup, config: VeevaStudyConfig | None = None) -> list[dict[str, Any]]:
    """Describe every field of an object, ready for JSON or a spreadsheet."""
    targets: dict[str, list[str]] = {}
    for target, names in item.meta.references.items():
        for name in names:
            targets.setdefault(name, []).append(target)
    return [
        {
            "object": item.meta.name,
            "objectLabel": item.meta.label,
            "field": f.name,
            "label": f.label,
            "type": f.type,
            "required": f.required,
            "requiredForTypes": [t.label for t in item.types if t.fields.get(f.name)],
            "editable": f.editable,
            "unique": f.unique,
            "custom": f.custom,
            "maxLength": f.max_length,
            "picklist": f.picklist,
            "values": dict(item.picklists.get(f.picklist or "", {})),
            "linksTo": targets.get(f.name, []),
            "help": f.help_text,
            "mappedFrom": mapped_from(config, item.meta.name, f.name),
        }
        for f in item.meta.fields.values()
    ]


def matches_search(row: Mapping[str, Any], text: str) -> bool:
    """Return True when a field's name, label, help or choices contain *text*."""
    wanted = text.casefold()
    values = row["values"]
    haystack = (row["field"], row["label"], row["help"] or "", *values, *values.values())
    return any(wanted in str(value).casefold() for value in haystack)


def describe_limits(row: Mapping[str, Any]) -> str:
    """Say in a few words what a field accepts."""
    parts: list[str] = []
    if not row["editable"]:
        parts.append("Read-only")
    if row["unique"]:
        parts.append("Unique")
    if row["maxLength"]:
        parts.append(f"Up to {row['maxLength']} characters")
    if row["linksTo"]:
        parts.append(f"Links to {', '.join(row['linksTo'])}")
    if row["values"]:
        shown = list(row["values"].values())
        extra = f" and {len(shown) - 6} more" if len(shown) > 6 else ""
        parts.append(f"Choices: {', '.join(shown[:6])}{extra}")
    return ". ".join(parts)
