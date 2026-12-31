"""Preview and apply a Study's Veeva Vault sync from the terminal UI."""

from __future__ import annotations

import asyncio
import inspect
from importlib import import_module
from typing import TYPE_CHECKING, Any, ClassVar

from rich.text import Text
from textual.binding import Binding, BindingType
from textual.containers import Container, Horizontal, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, DataTable, Input, Static

from imednet.errors import ImednetError
from imednet.spi.cli import cli_secret_context, redact_cli_secrets
from imednet.spi.utils import SensitivityRegistry

from .veeva_mapping_modal import VeevaMappingModal

if TYPE_CHECKING:
    from textual.app import ComposeResult

    from imednet.spi.facade import AsyncImednetFacade, ImednetFacade

__all__ = ["VeevaSyncModal"]

MASK = "***MASKED***"
NOT_INSTALLED = (
    "The Veeva connector is not installed. To install it, see "
    "https://fderuiter.github.io/imednet-toolkit/how-to/install.html"
)
ACTION_LABELS = {
    "create": "Create",
    "link": "Link existing",
    "update": "Update",
    "unchanged": "In sync",
    "blocked": "Needs attention",
}


class VeevaSyncModal(ModalScreen[None]):
    """Shows what a sync would change, and writes only after confirmation."""

    DEFAULT_CSS = """
    VeevaSyncModal { align: center middle; background: $background 65%; }
    VeevaSyncModal #veeva-dialog {
        width: 110; max-width: 96%; height: 90%;
        background: $surface; color: $text; border: heavy $accent; padding: 1 2;
    }
    VeevaSyncModal #veeva-title { text-style: bold; color: $accent; height: auto; }
    VeevaSyncModal #veeva-status { height: auto; padding-bottom: 1; }
    VeevaSyncModal #veeva-table { height: 2fr; border: solid $primary; }
    VeevaSyncModal #veeva-detail {
        height: 1fr; min-height: 4; border: solid $primary; padding: 0 1;
    }
    VeevaSyncModal #veeva-login {
        display: none; height: auto; border: solid $primary; padding: 0 1;
    }
    VeevaSyncModal #veeva-login.visible { display: block; }
    VeevaSyncModal #veeva-save-credentials { height: auto; margin-top: 1; }
    VeevaSyncModal #veeva-save-credentials.hidden { display: none; }
    VeevaSyncModal #veeva-confirm {
        display: none; height: auto; border: heavy $warning; padding: 0 1;
    }
    VeevaSyncModal #veeva-confirm.visible { display: block; }
    VeevaSyncModal .veeva-buttons { height: auto; padding-top: 1; }
    VeevaSyncModal .veeva-buttons Button { margin-right: 1; }

    VeevaSyncModal.high-contrast { background: #000000 85%; }
    VeevaSyncModal.high-contrast #veeva-dialog {
        background: #000000; color: #FFFFFF; border: heavy #FFFFFF;
    }
    VeevaSyncModal.high-contrast #veeva-title { color: #FFFFFF; text-style: bold underline; }
    VeevaSyncModal.high-contrast #veeva-table,
    VeevaSyncModal.high-contrast #veeva-detail,
    VeevaSyncModal.high-contrast #veeva-login {
        background: #000000; color: #FFFFFF; border: solid #FFFFFF;
    }
    VeevaSyncModal.high-contrast #veeva-confirm {
        background: #FFFFFF; color: #000000; border: heavy #FFFFFF;
    }
    """

    # The first focusable widget is the hidden sign-in field, which would swallow the keys.
    AUTO_FOCUS: ClassVar[str | None] = "#veeva-table"

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "back", "Close"),
        Binding("a", "ask_apply", "Apply", show=False),
        Binding("m", "open_mapping", "Mapping", show=False),
        Binding("r", "refresh_preview", "Refresh", show=False),
        Binding("u", "toggle_unchanged", "Show in sync", show=False),
        Binding("y", "confirm", "Yes", show=False),
        Binding("n", "decline", "No", show=False),
    ]

    def __init__(
        self,
        sdk: ImednetFacade | AsyncImednetFacade,
        study_key: str,
        *,
        registry: SensitivityRegistry | None = None,
    ) -> None:
        """Initialize the screen. *registry* masks the Study's configured PHI fields."""
        super().__init__()
        self._sdk = sdk
        self._study_key = study_key
        self._registry = registry
        self._veeva: Any = None
        self._credentials: Any = None
        self._connector: Any = None
        self._source: Any = None
        self._plan: Any = None
        self._errors: dict[int, str] = {}
        self._written: set[int] = set()
        self._show_unchanged = False
        self._busy = False
        self._known_secrets: set[str] = set()
        self._target_vault: tuple[str, int] | None = None
        self._save_on_success = False

    def compose(self) -> ComposeResult:
        """Lay out the status, change table, detail pane, prompts and actions."""
        with Container(id="veeva-dialog"):
            yield Static(
                f"Sync {self._study_key} to Veeva Vault (experimental)",
                id="veeva-title",
                markup=False,
            )
            yield Static("Starting...", id="veeva-status", markup=False)
            with Container(id="veeva-login"):
                yield Static(
                    "Sign in to Vault. These are used once unless saved below.",
                    id="veeva-login-help",
                    markup=False,
                )
                yield Input(placeholder="Vault user name", id="veeva-username")
                yield Input(placeholder="Password", password=True, id="veeva-password")
                yield Checkbox(
                    "Save credentials for this profile",
                    value=False,
                    id="veeva-save-credentials",
                )
            yield DataTable(id="veeva-table", cursor_type="row", zebra_stripes=True)
            with VerticalScroll(id="veeva-detail"):
                yield Static("", id="veeva-detail-text", markup=False)
            with Container(id="veeva-confirm"):
                yield Static("", id="veeva-confirm-text", markup=False)
                with Horizontal(classes="veeva-buttons"):
                    yield Button("Write to Vault (y)", id="veeva-yes", variant="warning")
                    yield Button("Cancel (n)", id="veeva-no")
            with Horizontal(classes="veeva-buttons"):
                yield Button("Apply (a)", id="veeva-apply", variant="primary", disabled=True)
                yield Button("Mapping (m)", id="veeva-mapping", disabled=True)
                yield Button("Refresh (r)", id="veeva-refresh")
                yield Button("Show in sync (u)", id="veeva-unchanged")
                yield Button("Close (Esc)", id="veeva-close")

    def on_mount(self) -> None:
        """Load the connector plugin and start the first preview."""
        self.set_class(self.app.has_class("high-contrast"), "high-contrast")
        self.query_one(DataTable).add_columns("Action", "Type", "Subject", "Visit", "Result")
        try:
            self._veeva = import_module("imednet_workflows.veeva")
        except ImportError:
            self._set_status(NOT_INSTALLED)
            self.query_one("#veeva-refresh", Button).disabled = True
            return
        self.action_refresh_preview()

    async def on_unmount(self) -> None:
        """End the Vault session."""
        if self._connector is not None:
            await asyncio.to_thread(self._connector.client.close)

    # --- preview ---------------------------------------------------------------------------

    def action_refresh_preview(self) -> None:
        """Read both systems again and show the differences."""
        if self._veeva is None or self._busy:
            return
        self._set_visible("veeva-confirm", False)
        self._set_visible("veeva-login", False)
        self._plan = None
        self.query_one(DataTable).clear()
        self._set_detail("")
        self._set_busy(True, "Reading iMednet and Vault...")
        self.run_worker(self._preview(), exclusive=True, group="veeva")

    async def _preview(self) -> None:
        unlock_session = getattr(self.app, "_vault_session", None)
        save_notice: str | None = None
        try:
            source = self._source = await self._fetch_source()
            if self._connector is None:
                auth = self._veeva.VeevaSessionAuth(
                    explicit=self._credentials,
                    on_missing=self._require_sign_in,
                    store_options=self._veeva.VeevaStoreOptions(unlock_session=unlock_session),
                )
                self._connector = await asyncio.to_thread(
                    self._veeva.open_connector,
                    self._study_key,
                    source,
                    sdk=self._sdk,
                    credentials=auth,
                )
                self._record_connector_secrets()
            self._plan = await asyncio.to_thread(self._connector.plan, source)
            self._record_connector_secrets()
            if (
                self._save_on_success
                and self._credentials is not None
                and self._connector is not None
                and not self._connector.simulated
            ):
                save_notice = await self._save_entered_credentials(unlock_session)
        except _SignInNeededError:
            self._configure_login_prompt(unlock_session)
            self._set_busy(
                False,
                "Vault credentials are not saved for this profile or set in the environment.",
            )
            self._set_visible("veeva-login", True)
            self.query_one("#veeva-username", Input).focus()
            return
        except ImednetError as exc:
            self._record_connector_secrets()
            with cli_secret_context(*self._active_secrets()):
                message = f"Could not preview: {redact_cli_secrets(str(exc))}"
            if isinstance(exc, self._veeva.MappingError):
                message += " Press m to fix the mapping."  # Uses the open connection.
            else:
                await self._reset_connection()
            self._set_busy(False, message)
            return
        self._errors, self._written = {}, set()
        self._show_plan()
        summary = self._summary()
        if save_notice:
            summary = f"{summary}\n{save_notice}"
        self._set_busy(False, summary)
        self.query_one(DataTable).focus()

    async def _fetch_source(self) -> Any:
        if inspect.iscoroutinefunction(self._sdk.get_sites):
            return await self._veeva.async_fetch_source(self._sdk, self._study_key)
        return await asyncio.to_thread(self._veeva.fetch_source, self._sdk, self._study_key)

    def _record_secrets(self, *values: str | None) -> None:
        for value in values:
            if value:
                self._known_secrets.add(value)

    def _record_connector_secrets(self) -> None:
        if self._credentials is not None and hasattr(self._credentials, "secret_values"):
            self._record_secrets(*self._credentials.secret_values())
        client = getattr(self._connector, "client", None)
        if client is not None and hasattr(client, "active_secrets"):
            self._record_secrets(*client.active_secrets())

    def _active_secrets(self) -> tuple[str, ...]:
        self._record_connector_secrets()
        return tuple(sorted(self._known_secrets))

    def _can_save_credentials(self, unlock_session: Any) -> bool:
        if self._veeva is None or not hasattr(self._veeva, "can_save_veeva_credentials"):
            return False
        scope = None
        if self._target_vault is not None:
            host, vault_id = self._target_vault
            profile = self._veeva.resolve_veeva_profile(sdk=self._sdk)
            scope = self._veeva.VeevaCredentialScope(profile=profile, host=host, vault_id=vault_id)
        return bool(
            self._veeva.can_save_veeva_credentials(
                sdk=self._sdk,
                scope=scope,
                unlock_session=unlock_session,
            )
        )

    def _configure_login_prompt(self, unlock_session: Any) -> None:
        can_save = self._can_save_credentials(unlock_session)
        save_box = self.query_one("#veeva-save-credentials", Checkbox)
        save_box.value = False
        save_box.set_class(not can_save, "hidden")
        help_text = (
            "Sign in to Vault. These are used once unless you opt to save them below."
            if can_save
            else "Sign in to Vault. These are used once and not saved."
        )
        self.query_one("#veeva-login-help", Static).update(help_text)

    async def _save_entered_credentials(self, unlock_session: Any) -> str:
        self._save_on_success = False
        self.query_one("#veeva-save-credentials", Checkbox).value = False
        profile = self._veeva.resolve_veeva_profile(sdk=self._sdk)
        scope = self._veeva.VeevaCredentialScope(
            profile=profile,
            host=self._connector.config.vault_dns,
            vault_id=self._connector.config.vault_id,
        )
        try:
            await asyncio.to_thread(
                self._veeva.save_veeva_credentials,
                scope,
                self._credentials,
                unlock_session=unlock_session,
            )
        except Exception as exc:
            with cli_secret_context(*self._active_secrets()):
                return f"Warning: could not save credentials ({redact_cli_secrets(str(exc))})."
        return "Saved Vault credentials for this profile."

    async def _reset_connection(self) -> None:
        """Drop the connection and typed credentials so the next try starts clean."""
        self._record_connector_secrets()
        connector, self._connector, self._credentials = self._connector, None, None
        self._save_on_success = False
        if connector is not None:
            await asyncio.to_thread(connector.client.close)

    def _require_sign_in(self, host: str, vault_id: int) -> Any:
        self._target_vault = (host, vault_id)
        raise _SignInNeededError

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Move from the user name to the password, then sign in."""
        event.stop()
        username = self.query_one("#veeva-username", Input)
        password = self.query_one("#veeva-password", Input)
        if not username.value.strip():
            username.focus()
        elif not password.value:
            password.focus()
        else:
            self._credentials = self._veeva.VeevaCredentials(
                username=username.value.strip(), password=password.value
            )
            self._record_connector_secrets()
            save_box = self.query_one("#veeva-save-credentials", Checkbox)
            self._save_on_success = bool(save_box.value and not save_box.has_class("hidden"))
            password.value = ""
            self.action_refresh_preview()

    # --- apply -----------------------------------------------------------------------------

    def action_ask_apply(self) -> None:
        """Ask before writing."""
        if self._busy or self._plan is None or not self._pending():
            return
        host = self._connector.config.vault_dns
        self.query_one("#veeva-confirm-text", Static).update(
            f"Write {len(self._pending())} rows to {host}? iMednet is not changed."
        )
        self._set_visible("veeva-confirm", True)
        self.query_one("#veeva-no", Button).focus()

    def action_confirm(self) -> None:
        """Write the previewed changes."""
        if not self._is_visible("veeva-confirm") or self._busy:
            return
        self._set_visible("veeva-confirm", False)
        self._set_busy(True, "Writing to Vault...")
        self.run_worker(self._apply(), exclusive=True, group="veeva")

    async def _apply(self) -> None:
        def on_progress(done: int, total: int) -> None:
            self.app.call_from_thread(self._set_status, f"Writing to Vault: {done} of {total}")

        try:
            report = await asyncio.to_thread(
                self._connector.apply, self._plan, on_progress=on_progress
            )
        except ImednetError as exc:
            self._record_connector_secrets()
            with cli_secret_context(*self._active_secrets()):
                redacted = redact_cli_secrets(str(exc))
            self._set_busy(False, f"Nothing was written: {redacted}")
            return
        self._written = {id(change) for change in report.applied}
        self._errors = {id(change): error for change, error in report.failed}
        self._show_plan()
        message = (
            f"Written: {len(report.applied)}. Failed: {len(report.failed)}. "
            f"Needs attention: {report.blocked}. Press r to compare again."
        )
        if report.history_error:
            message += " The local history could not be saved."
        self._set_busy(False, message)
        self.query_one(DataTable).focus()

    def action_decline(self) -> None:
        """Dismiss the confirmation without writing."""
        if self._is_visible("veeva-confirm"):
            self._set_visible("veeva-confirm", False)
            self.query_one(DataTable).focus()

    # --- mapping ---------------------------------------------------------------------------

    def action_open_mapping(self) -> None:
        """Look at the Vault's setup and change what is matched to what."""
        if self._busy or self._connector is None or self._source is None:
            return
        self._set_visible("veeva-confirm", False)
        modal = VeevaMappingModal(self._connector, self._source, registry=self._registry)
        self.app.push_screen(modal, self._after_mapping)

    def _after_mapping(self, changed: bool | None) -> None:
        if changed:
            self.action_refresh_preview()

    # --- display ---------------------------------------------------------------------------

    def _pending(self) -> list[Any]:
        """Return the rows still to be written. Empty once the plan has been applied."""
        return [] if self._written or self._errors else self._plan.writes

    def _mask(self, attribute: str | None, value: str) -> str:
        registry = self._registry
        if registry is None or attribute is None or registry.is_exempt(attribute):
            return value
        return MASK if registry.is_sensitive(attribute) else value

    def _summary(self) -> str:
        counts = self._plan.counts
        text = ". ".join(f"{label}: {counts[name]}" for name, label in ACTION_LABELS.items())
        if self._connector.simulated:
            text = f"Simulation, no real Vault. {text}"
        return "\n".join([text, *self._plan.warnings])

    def _result(self, change: Any) -> str:
        if id(change) in self._errors:
            return "Failed"
        if id(change) in self._written:
            return "Written"
        return ""

    def _show_plan(self) -> None:
        table = self.query_one(DataTable)
        table.clear()
        for index, change in enumerate(self._plan.changes):
            if change.action == "unchanged" and not self._show_unchanged:
                continue
            cells = (
                ACTION_LABELS[change.action],
                change.kind.title(),
                self._mask("subject_key", change.subject_label),
                self._mask("interval_name", change.visit_label or ""),
                self._result(change),
            )
            table.add_row(*(Text(cell) for cell in cells), key=str(index))
        if not table.row_count:
            self._set_detail("Everything in iMednet already matches Vault.")

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        """Show the highlighted row's fields, before and after."""
        if self._plan is None or event.row_key is None or event.row_key.value is None:
            return
        change = self._plan.changes[int(event.row_key.value)]
        lines: list[str] = []
        reason = self._errors.get(id(change)) or change.reason
        if reason:
            lines.append(self._safe_reason(reason))
        for field in change.changes:
            before = self._mask(field.source, field.before) if field.before else "(empty)"
            lines.append(f"{field.label}: {before} -> {self._mask(field.source, field.after)}")
        if change.action == "link":
            lines.append("Adopts the matching Vault record instead of creating a duplicate.")
        if change.record_id:
            lines.append(f"Vault record: {change.record_id}")
        self._set_detail("\n".join(lines))

    def _safe_reason(self, reason: str) -> str:
        """Hide a reason that could quote a value the Study has marked as PHI."""
        quoted = ("site_name", "interval_name", "subject_status")
        hidden = any(self._mask(name, "x") != "x" for name in quoted)
        return "Details hidden because this Study masks them." if hidden else reason

    def action_toggle_unchanged(self) -> None:
        """Show or hide rows that already match."""
        if self._plan is None or self._busy:
            return
        self._show_unchanged = not self._show_unchanged
        label = "Hide in sync (u)" if self._show_unchanged else "Show in sync (u)"
        self.query_one("#veeva-unchanged", Button).label = label
        self._show_plan()

    def _set_status(self, text: str) -> None:
        self.query_one("#veeva-status", Static).update(text)

    def _set_detail(self, text: str) -> None:
        self.query_one("#veeva-detail-text", Static).update(text)

    def _set_busy(self, busy: bool, status: str) -> None:
        self._busy = busy
        self._set_status(status)
        can_apply = not busy and self._plan is not None and bool(self._pending())
        self.query_one("#veeva-apply", Button).disabled = not can_apply
        self.query_one("#veeva-refresh", Button).disabled = busy
        self.query_one("#veeva-mapping", Button).disabled = busy or self._connector is None

    def _set_visible(self, widget_id: str, visible: bool) -> None:
        self.query_one(f"#{widget_id}").set_class(visible, "visible")

    def _is_visible(self, widget_id: str) -> bool:
        return self.query_one(f"#{widget_id}").has_class("visible")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Route buttons to the same actions as the keys."""
        event.stop()
        actions = {
            "veeva-apply": self.action_ask_apply,
            "veeva-mapping": self.action_open_mapping,
            "veeva-refresh": self.action_refresh_preview,
            "veeva-unchanged": self.action_toggle_unchanged,
            "veeva-close": self.action_back,
            "veeva-yes": self.action_confirm,
            "veeva-no": self.action_decline,
        }
        action = actions.get(event.button.id or "")
        if action is not None:
            action()

    def action_back(self) -> None:
        """Cancel the confirmation, or close. Stays open while Vault is being written."""
        if self._is_visible("veeva-confirm"):
            self.action_decline()
        elif self._busy and self._plan is not None:
            self.notify("Wait for Vault to finish.", severity="warning")
        else:
            self.dismiss(None)


class _SignInNeededError(Exception):
    """Raised when no Vault credentials are available yet."""
