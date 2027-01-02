"""Look at a Vault's setup and match it to iMednet from the terminal UI."""

from __future__ import annotations

import asyncio
from collections import Counter
from importlib import import_module
from typing import TYPE_CHECKING, Any, ClassVar

from rich.text import Text
from textual.binding import Binding, BindingType
from textual.containers import Container, Horizontal, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Input, OptionList, Static
from textual.widgets.option_list import Option

from imednet.errors import ImednetError
from imednet.spi.cli import redact_cli_secrets
from imednet.spi.utils import SensitivityRegistry

if TYPE_CHECKING:
    from textual.app import ComposeResult

__all__ = ["VeevaMappingModal"]

MASK = "***MASKED***"
NONE_LABELS = {
    "constants.subjects": "No fixed value",
    "constants.visits": "No fixed value",
    "status": "Leave the Vault status alone",
    "site": "Match by name only",
    "interval": "Match by name only",
}
_SENSITIVE = {"status": "subject_status", "site": "site_name", "interval": "interval_name"}


class VeevaMappingModal(ModalScreen[bool]):
    """Shows every match between iMednet and Vault, and lets a person change one.

    Returns True when the mapping changed. Vault itself is only read.
    """

    DEFAULT_CSS = """
    VeevaMappingModal { align: center middle; background: $background 65%; }
    VeevaMappingModal #mapping-dialog {
        width: 120; max-width: 98%; height: 92%;
        background: $surface; color: $text; border: heavy $accent; padding: 1 2;
    }
    VeevaMappingModal #mapping-title { text-style: bold; color: $accent; height: auto; }
    VeevaMappingModal #mapping-status { height: auto; padding-bottom: 1; }
    VeevaMappingModal #mapping-table { height: 2fr; border: solid $primary; }
    VeevaMappingModal #mapping-detail {
        height: 1fr; min-height: 4; border: solid $primary; padding: 0 1;
    }
    VeevaMappingModal #mapping-choices { display: none; height: 1fr; border: heavy $warning; }
    VeevaMappingModal #mapping-choices.visible { display: block; }
    VeevaMappingModal #mapping-filter { display: none; }
    VeevaMappingModal #mapping-filter.visible { display: block; }
    VeevaMappingModal .mapping-buttons { height: auto; padding-top: 1; }
    VeevaMappingModal .mapping-buttons Button { margin-right: 1; }

    VeevaMappingModal.high-contrast { background: #000000 85%; }
    VeevaMappingModal.high-contrast #mapping-dialog {
        background: #000000; color: #FFFFFF; border: heavy #FFFFFF;
    }
    VeevaMappingModal.high-contrast #mapping-title {
        color: #FFFFFF; text-style: bold underline;
    }
    VeevaMappingModal.high-contrast #mapping-table,
    VeevaMappingModal.high-contrast #mapping-detail,
    VeevaMappingModal.high-contrast #mapping-choices {
        background: #000000; color: #FFFFFF; border: solid #FFFFFF;
    }
    """

    AUTO_FOCUS: ClassVar[str | None] = "#mapping-table"

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "back", "Close"),
        Binding("f", "toggle_fields", "Vault fields", show=False),
        Binding("slash", "filter", "Filter", show=False),
    ]

    def __init__(
        self, connector: Any, source: Any, *, registry: SensitivityRegistry | None = None
    ) -> None:
        """Bind an open connector and the Study's iMednet data."""
        super().__init__()
        self._connector = connector
        self._discovery: Any = import_module("imednet_workflows.veeva.discovery")
        self._labels: Any = import_module("imednet_workflows.veeva.cli_mapping")
        self._editor: Any = import_module("imednet_workflows.veeva").MappingEditor(
            connector, source
        )
        self._registry = registry
        self._items: list[Any] = []
        self._fields: list[dict[str, Any]] = []
        self._shown_fields: list[dict[str, Any]] = []
        self._field_setup: Any = None
        self._field_objects: dict[str, str] | None = None
        self._show_fields = False
        self._chosen: Any = None
        self._changed = False
        self._busy = False

    def compose(self) -> ComposeResult:
        """Lay out the table, the details, the choices and the actions."""
        with Container(id="mapping-dialog"):
            yield Static(
                f"Match {self._connector.config.study_key} to Veeva Vault",
                id="mapping-title",
                markup=False,
            )
            yield Static("Reading the Vault's setup...", id="mapping-status", markup=False)
            yield Input(placeholder="Filter by name, label or choice", id="mapping-filter")
            yield DataTable(id="mapping-table", cursor_type="row", zebra_stripes=True)
            with VerticalScroll(id="mapping-detail"):
                yield Static("", id="mapping-detail-text", markup=False)
            yield OptionList(id="mapping-choices", markup=False)
            with Horizontal(classes="mapping-buttons"):
                yield Button("Change (Enter)", id="mapping-change", variant="primary")
                yield Button("Vault fields (f)", id="mapping-fields")
                yield Button("Close (Esc)", id="mapping-close")

    def on_mount(self) -> None:
        """Read the mapping."""
        self.set_class(self.app.has_class("high-contrast"), "high-contrast")
        self._start(self._load("Pick a row and press Enter to change it."))

    def _start(self, work: Any) -> None:
        self._busy = True
        self.run_worker(work, exclusive=True, group="veeva-mapping")

    async def _load(self, message: str) -> None:
        """Read the mapping again and show it, keeping the cursor where it was."""
        try:
            items = await asyncio.to_thread(self._editor.review)
        except ImednetError as exc:
            self._set_status(f"Could not read the setup: {redact_cli_secrets(str(exc))}")
            return
        finally:
            self._busy = False
        self._items = sorted(items, key=lambda item: not item.needs_attention)
        counts = Counter(item.state for item in items)
        summary = ". ".join(f"{name}: {counts[s]}" for s, name in self._labels.STATE_LABELS.items())
        self._set_status(f"{summary}\n{message}")
        if not self._show_fields:
            self._show_mapping()

    # --- tables ------------------------------------------------------------------------------

    def _hide(self, section: str, value: str) -> str:
        """Mask names that this Study treats as PHI."""
        attribute = _SENSITIVE.get(section)
        if self._registry is None or attribute is None or self._registry.is_exempt(attribute):
            return value
        return MASK if value and self._registry.is_sensitive(attribute) else value

    def _show_mapping(self) -> None:
        table = self.query_one(DataTable)
        row = table.cursor_row
        table.clear(columns=True)
        table.add_columns("State", "For", "Item", "Vault")
        for index, item in enumerate(self._items):
            cells = (
                self._labels.STATE_LABELS[item.state],
                self._labels.SECTION_LABELS[item.section],
                self._hide(item.section, item.label),
                self._hide(item.section, item.target_label or item.target or ""),
            )
            table.add_row(*(Text(cell) for cell in cells), key=str(index))
        table.move_cursor(row=min(row, max(len(self._items) - 1, 0)))

    def _show_field_rows(self) -> None:
        text = self.query_one("#mapping-filter", Input).value.strip()
        matches = self._discovery.matches_search
        self._shown_fields = [r for r in self._fields if not text or matches(r, text)]
        table = self.query_one(DataTable)
        table.clear(columns=True)
        table.add_columns("Object", "Label", "Field", "Type", "Required", "Filled from")
        for index, row in enumerate(self._shown_fields):
            needed = row["required"] or row["requiredForTypes"]
            cells = (
                row["objectLabel"],
                row["label"],
                row["field"],
                row["type"],
                "Yes" if needed else "",
                row["mappedFrom"] or "",
            )
            table.add_row(*(Text(cell) for cell in cells), key=str(index))
        if not self._shown_fields:
            self._set_detail("No Vault field matches.")

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        """Explain the highlighted row."""
        if event.row_key is None or event.row_key.value is None:
            return
        index = int(event.row_key.value)
        if self._show_fields:
            self._set_detail(self._describe_field(self._shown_fields[index]))
        else:
            self._set_detail(self._describe_item(self._items[index]))

    def _describe_item(self, item: Any) -> str:
        lines = [item.note] if item.note else []
        if item.target:
            lines.append(f"Vault name: {self._hide(item.section, item.target)}")
        best = item.suggestion if item.needs_attention else None
        if best is not None:
            label = self._hide(item.section, best.label)
            lines.append(f"Suggested: {label}. {best.reason}.")
        if item.choices:
            lines.append(f"Press Enter to choose. Matches in this Vault: {len(item.choices)}.")
        elif item.section.startswith("constants."):
            entity = item.section.removeprefix("constants.")
            study = self._connector.config.study_key
            lines.append(
                f"Set it with: imednet veeva map {study} --constant {entity}.{item.key}=VALUE"
            )
        return "\n".join(lines)

    def _describe_field(self, row: dict[str, Any]) -> str:
        lines = [f"{row['object']}.{row['field']}", self._discovery.describe_limits(row)]
        if row["help"]:
            lines.append(row["help"])
        lines += [f"{name}: {label}" for name, label in row["values"].items()]
        return "\n".join(filter(None, lines))

    # --- change ------------------------------------------------------------------------------

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        """Offer the choices for the selected row."""
        event.stop()
        self.action_change()

    def action_change(self) -> None:
        """List what the selected row can be matched to."""
        table = self.query_one(DataTable)
        if self._busy or self._show_fields or not self._items:
            return
        item = self._items[table.cursor_row]
        if not item.choices:
            return
        self._chosen = item
        options = self.query_one("#mapping-choices", OptionList)
        options.clear_options()
        for index, choice in enumerate(item.choices):
            label = self._hide(item.section, choice.label)
            name = MASK if label == MASK else f"{label} ({choice.value})"
            reason = f"  <- {choice.reason}" if choice.reason else ""
            options.add_option(Option(f"{name}{reason}", id=str(index)))
        options.add_option(Option(NONE_LABELS.get(item.section, "Do not sync"), id="none"))
        options.border_title = f"Match {self._hide(item.section, item.label)} to"
        options.highlighted = 0
        self._set_choosing(True)
        options.focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        """Use the selected choice and save the mapping."""
        event.stop()
        item, self._chosen = self._chosen, None
        self._set_choosing(False)
        self.query_one(DataTable).focus()
        if item is not None:
            picked = event.option.id or "none"
            value = None if picked == "none" else item.choices[int(picked)].value
            self._start(self._apply(item, value))

    async def _apply(self, item: Any, value: str | None) -> None:
        def change() -> Any:
            self._editor.choose(item, value)
            return self._connector.save_mapping()

        try:
            saved = await asyncio.to_thread(change)
        except (ImednetError, OSError) as exc:
            message = f"Not saved: {redact_cli_secrets(str(exc))}"
        else:
            self._changed = True
            message = "Saved." if saved else "Simulation: changed here, not saved."
        self._refresh_cached_fields()
        await self._load(message)

    def _build_fields(self, setup: Any, config: Any) -> list[dict[str, Any]]:
        return [r for o in setup.objects for r in self._discovery.field_rows(o, config)]

    def _refresh_cached_fields(self) -> None:
        if self._field_setup is None:
            self._fields = []
            return
        config = self._connector.config
        objects = self._discovery.connector_objects(config)
        if objects == self._field_objects:
            self._fields = self._build_fields(self._field_setup, config)
        else:
            self._field_setup = None
            self._field_objects = None
            self._fields = []

    # --- Vault fields ------------------------------------------------------------------------

    def action_toggle_fields(self) -> None:
        """Switch between the mapping and every field of the objects in use."""
        if self._busy or self._is_choosing():
            return
        self._show_fields = not self._show_fields
        self.query_one("#mapping-filter").set_class(self._show_fields, "visible")
        self.query_one("#mapping-change", Button).disabled = self._show_fields
        button = self.query_one("#mapping-fields", Button)
        button.label = "Mapping (f)" if self._show_fields else "Vault fields (f)"
        self._set_detail("")
        if not self._show_fields:
            self._show_mapping()
        elif self._fields and self._field_objects == self._discovery.connector_objects(
            self._connector.config
        ):
            self._show_field_rows()
        else:
            self._field_setup = None
            self._field_objects = None
            self._fields = []
            self.query_one(DataTable).clear(columns=True)
            self._set_detail("Reading the Vault's fields...")
            self._start(self._load_fields())
        self.query_one(DataTable).focus()

    async def _load_fields(self) -> None:
        config = self._connector.config
        objects = self._discovery.connector_objects(config)

        def read() -> Any:
            return self._discovery.inspect_vault(
                self._connector.client,
                objects,
                connector=self._connector,
                include_permissions=False,
            )

        try:
            setup = await asyncio.to_thread(read)
        except ImednetError as exc:
            self._set_detail(f"Could not read the fields: {redact_cli_secrets(str(exc))}")
            return
        finally:
            self._busy = False
        self._field_setup = setup
        self._field_objects = dict(objects)
        self._fields = self._build_fields(setup, config)
        self._show_field_rows()

    def action_filter(self) -> None:
        """Move to the field filter."""
        if self._show_fields:
            self.query_one("#mapping-filter", Input).focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        """Filter the fields while typing."""
        event.stop()
        if self._show_fields and self._fields:
            self._show_field_rows()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Return to the table."""
        event.stop()
        self.query_one(DataTable).focus()

    # --- display -----------------------------------------------------------------------------

    def _set_status(self, text: str) -> None:
        self.query_one("#mapping-status", Static).update(text)

    def _set_detail(self, text: str) -> None:
        self.query_one("#mapping-detail-text", Static).update(text)

    def _set_choosing(self, choosing: bool) -> None:
        self.query_one("#mapping-choices").set_class(choosing, "visible")
        self.query_one("#mapping-detail").display = not choosing

    def _is_choosing(self) -> bool:
        return self.query_one("#mapping-choices").has_class("visible")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Route buttons to the same actions as the keys."""
        event.stop()
        actions = {
            "mapping-change": self.action_change,
            "mapping-fields": self.action_toggle_fields,
            "mapping-close": self.action_back,
        }
        actions[event.button.id or "mapping-close"]()

    def action_back(self) -> None:
        """Leave the choices or the field list, or close."""
        if self._is_choosing():
            self._chosen = None
            self._set_choosing(False)
            self.query_one(DataTable).focus()
        elif self._busy:
            self.notify("Still reading the Vault.", severity="warning")
        elif self._show_fields:
            self.action_toggle_fields()
        else:
            self.dismiss(self._changed)
