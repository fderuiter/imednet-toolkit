"""Shows a Vault's setup and a Study's mapping in the terminal, and asks for matches."""

from __future__ import annotations

import csv
import io
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any

from imednet.errors import ConfigurationError
from imednet.spi.cli import display_list, print_error, write_stdout
from imednet.spi.utils import sanitize_csv_formula

from .config import write_private_text
from .discovery import ObjectSetup, describe_limits, object_row
from .mapping import MappingEditor, MappingItem, MappingState

STATE_LABELS = {
    MappingState.FIX: "Fix",
    MappingState.REVIEW: "Review",
    MappingState.OK: "OK",
    MappingState.UNUSED: "Not synced",
}
SECTION_LABELS = {
    "subjects": "Subject",
    "visits": "Visit",
    "constants.subjects": "Subject, fixed value",
    "constants.visits": "Visit, fixed value",
    "status": "Status",
    "site": "Site",
    "interval": "Interval",
}
_MAX_CHOICES = 15


def print_objects(objects: Iterable[ObjectSetup]) -> None:
    """Print one line per object the connector uses."""
    rows = []
    for item in objects:
        row = object_row(item)
        access = row["access"]
        rows.append(
            {
                "object": row["object"],
                "label": row["label"],
                "use": row["use"] or "",
                "fields": row["fields"],
                "required": row["requiredFields"],
                "custom": row["customFields"],
                "types": ", ".join(row["types"]),
                "your access": "Unknown" if access is None else ", ".join(access) or "None",
            }
        )
    display_list(rows, "Vault objects", interactive=False, output_format="table")


def print_fields(rows: Sequence[dict[str, Any]], *, show_object: bool) -> None:
    """Print one line per Vault field."""
    table = []
    for row in rows:
        needed = row["required"] or row["requiredForTypes"]
        cells = {
            "field": row["field"],
            "label": row["label"],
            "type": row["type"],
            "required": "Yes" if needed else "",
            "accepts": describe_limits(row),
            "filled from": row["mappedFrom"] or "",
        }
        table.append({"object": row["object"], **cells} if show_object else cells)
    display_list(
        table,
        "Vault fields",
        empty_msg="No field matches.",
        interactive=False,
        output_format="table",
    )


def save_fields(rows: Sequence[dict[str, Any]], path: Path) -> None:
    """Save field descriptions as a CSV file for a spreadsheet."""
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    columns = list(rows[0]) if rows else ["object", "field"]
    writer.writerow(columns)
    for row in rows:
        writer.writerow([sanitize_csv_formula(_flat(row[name])) for name in columns])
    write_private_text(path, buffer.getvalue())


def _flat(value: Any) -> Any:
    if isinstance(value, dict):
        return "; ".join(f"{name} = {label}" for name, label in value.items())
    if isinstance(value, list):
        return "; ".join(str(part) for part in value)
    return "" if value is None else value


# --- mapping ---------------------------------------------------------------------------------


def item_row(item: MappingItem) -> dict[str, Any]:
    """Describe one mapping decision for JSON output."""
    best = item.suggestion if item.state is not MappingState.OK else None
    return {
        "section": item.section,
        "key": item.key,
        "label": item.label,
        "state": item.state.value,
        "vault": item.target,
        "vaultLabel": item.target_label,
        "note": item.note,
        "suggestion": best.value if best else None,
        "suggestionLabel": best.label if best else None,
        "suggestionReason": best.reason if best else None,
        "choices": [{"value": c.value, "label": c.label} for c in item.choices],
    }


def _vault_text(item: MappingItem) -> str:
    if item.section == "status" and item.target == "":
        return "(left alone)"
    if not item.target:
        return ""
    label = item.target_label
    return f"{label} ({item.target})" if label and label != item.target else item.target


def _advice(item: MappingItem) -> str:
    best = item.suggestion if item.state is not MappingState.OK else None
    hint = f"Suggested: {best.label} ({best.value}), {str(best.reason).lower()}." if best else ""
    return " ".join(filter(None, (item.note, hint)))


def print_review(items: Sequence[MappingItem], *, show_all: bool) -> None:
    """Print the mapping, leaving out matched Sites and intervals unless asked."""
    shown = [
        item
        for item in items
        if show_all or item.section not in {"site", "interval"} or item.needs_attention
    ]
    rows = [
        {
            "state": STATE_LABELS[item.state],
            "for": SECTION_LABELS[item.section],
            "imednet": "" if item.section.startswith("constants.") else item.label,
            "vault": _vault_text(item)
            if not item.section.startswith("constants.")
            else f"{item.label} ({item.key})" + (f" = {_vault_text(item)}" if item.target else ""),
            "details": _advice(item),
        }
        for item in shown
    ]
    display_list(rows, "mapping items", interactive=False, output_format="table")
    for section, noun in (("site", "Sites"), ("interval", "Intervals")):
        found = [item for item in items if item.section == section]
        if found:
            matched = sum(item.state is MappingState.OK for item in found)
            write_stdout(f"{noun} matched: {matched} of {len(found)}")
    counts = Counter(item.state for item in items)
    write_stdout(", ".join(f"{label}: {counts[state]}" for state, label in STATE_LABELS.items()))


def ask_for_matches(
    editor: MappingEditor, items: Iterable[MappingItem], ask: Callable[..., str]
) -> int:
    """Go through *items* with a person at the terminal. Return how many were changed."""
    changed = 0
    for item in items:
        write_stdout()
        write_stdout(f"{SECTION_LABELS[item.section]}: {item.label} ({item.key})")
        if item.target is not None:
            write_stdout(f"  Now: {_vault_text(item)}")
        if item.note:
            write_stdout(f"  {item.note}")
        for number, choice in enumerate(item.choices[:_MAX_CHOICES], start=1):
            reason = f"  <- {choice.reason}" if choice.reason else ""
            write_stdout(f"  {number}. {choice.label} ({choice.value}){reason}")
        if len(item.choices) > _MAX_CHOICES:
            write_stdout(
                f"  ...and {len(item.choices) - _MAX_CHOICES} more. Type a name to use it."
            )
        changed += _ask_one(editor, item, ask)
    return changed


def _ask_one(editor: MappingEditor, item: MappingItem, ask: Callable[..., str]) -> bool:
    prompt = "Number or name, - for none, Enter to skip"
    while True:
        answer = ask(prompt, default="", allow_clear=False).strip()
        if not answer:
            return False
        shown = item.choices[:_MAX_CHOICES]
        if answer.isdecimal() and 0 < int(answer) <= len(shown):
            answer = shown[int(answer) - 1].value
        try:
            editor.choose(item, None if answer == "-" else answer)
        except ConfigurationError as exc:
            print_error(str(exc))
            continue
        return True
