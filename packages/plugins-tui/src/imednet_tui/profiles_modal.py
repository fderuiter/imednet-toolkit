"""Profile switcher modal with production confirmation and credential reload actions."""

from __future__ import annotations

import contextlib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from textual.binding import Binding, BindingType
from textual.containers import Container, Horizontal
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, ListItem, ListView, Static

from imednet.spi.cli import EnvironmentTier, ProfileSpec

if TYPE_CHECKING:
    from textual.app import ComposeResult

__all__ = [
    "ProfileSwitchAction",
    "ProfileSwitcherModal",
    "VaultUnlockModal",
]

SwitchActionKind = Literal[
    "switch_profile", "toggle_simulation", "reload_credentials", "lock_vault"
]


@dataclass(frozen=True)
class ProfileSwitchAction:
    """Action returned when the operator confirms a selection in ``ProfileSwitcherModal``."""

    kind: SwitchActionKind
    profile_name: str | None = None


class ProfileSwitcherModal(ModalScreen[ProfileSwitchAction | None]):
    """Modal screen for switching profiles, toggling simulation mode, or reloading credentials."""

    DEFAULT_CSS = """
    ProfileSwitcherModal {
        align: center middle;
        background: $background 65%;
    }

    ProfileSwitcherModal #profile-modal-dialog {
        width: 78;
        max-width: 94%;
        height: auto;
        max-height: 92%;
        overflow-y: auto;
        background: $surface;
        color: $text;
        border: heavy $accent;
        padding: 1 2;
    }

    ProfileSwitcherModal #profile-modal-title {
        width: 1fr;
        text-style: bold;
        color: $accent;
        padding-bottom: 0;
    }

    ProfileSwitcherModal #profile-modal-subtitle {
        width: 1fr;
        color: $text-muted;
        padding-bottom: 1;
    }

    ProfileSwitcherModal #profile-list {
        height: auto;
        max-height: 8;
        border: solid $primary;
        margin-bottom: 1;
    }

    ProfileSwitcherModal #profile-modal-actions {
        height: auto;
        width: 1fr;
        align: left middle;
    }

    ProfileSwitcherModal #profile-modal-actions Button {
        margin-right: 1;
    }

    ProfileSwitcherModal #prod-confirm-box {
        display: none;
        width: 1fr;
        height: auto;
        border: heavy $error;
        background: $error 18%;
        padding: 0 1;
        margin-top: 1;
    }

    ProfileSwitcherModal #prod-confirm-box.visible {
        display: block;
    }

    ProfileSwitcherModal #prod-confirm-message {
        width: 1fr;
        color: $text;
        text-style: bold;
        padding-bottom: 1;
    }

    ProfileSwitcherModal #prod-confirm-buttons {
        width: 1fr;
        height: auto;
    }

    ProfileSwitcherModal #prod-confirm-buttons Button {
        margin-right: 1;
    }

    ProfileSwitcherModal #profile-modal-footer {
        width: 1fr;
        padding-top: 1;
        color: $text-muted;
        text-style: italic;
    }

    ProfileSwitcherModal.high-contrast,
    .high-contrast ProfileSwitcherModal {
        background: #000000 85%;
    }

    ProfileSwitcherModal.high-contrast #profile-modal-dialog,
    .high-contrast ProfileSwitcherModal #profile-modal-dialog {
        background: #000000;
        color: #FFFFFF;
        border: heavy #FFFFFF;
    }

    ProfileSwitcherModal.high-contrast #profile-modal-title,
    .high-contrast ProfileSwitcherModal #profile-modal-title {
        background: #000000;
        color: #FFFFFF;
        text-style: bold underline;
    }

    ProfileSwitcherModal.high-contrast #profile-list,
    .high-contrast ProfileSwitcherModal #profile-list {
        background: #000000;
        color: #FFFFFF;
        border: solid #FFFFFF;
    }

    ProfileSwitcherModal.high-contrast #prod-confirm-box,
    .high-contrast ProfileSwitcherModal #prod-confirm-box {
        background: #FFFFFF;
        color: #000000;
        border: heavy #FFFFFF;
    }

    ProfileSwitcherModal.high-contrast #prod-confirm-message,
    .high-contrast ProfileSwitcherModal #prod-confirm-message {
        background: #FFFFFF;
        color: #000000;
        text-style: bold;
    }
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "cancel_or_close", "Cancel", show=True),
        Binding("y", "confirm_prod", "Confirm PROD", show=False),
        Binding("n", "cancel_prod", "Cancel PROD", show=False),
    ]

    def __init__(
        self,
        profiles: Sequence[ProfileSpec],
        *,
        active_profile_name: str,
        active_tier: EnvironmentTier,
        simulation_active: bool = False,
        vault_unlocked: bool = False,
        **kwargs: Any,
    ) -> None:
        """Initialize the profile switcher modal."""
        super().__init__(**kwargs)
        self._profiles: list[ProfileSpec] = list(profiles)
        self._active_profile_name = active_profile_name
        self._active_tier: EnvironmentTier = active_tier
        self._simulation_active = simulation_active
        self._vault_unlocked = vault_unlocked
        self._item_profiles: dict[str, ProfileSpec] = {}
        self._pending_prod_profile: ProfileSpec | None = None

    @property
    def awaiting_prod_confirmation(self) -> bool:
        """Return True when the modal is displaying the production confirmation prompt."""
        return self._pending_prod_profile is not None

    @property
    def pending_prod_profile(self) -> ProfileSpec | None:
        """Return the production profile awaiting explicit operator confirmation."""
        return self._pending_prod_profile

    def compose(self) -> ComposeResult:
        """Compose the profile list, quick actions, and inline production confirmation box."""
        sim_label = "Exit Simulation Mode" if self._simulation_active else "Switch to Simulation"
        with Container(id="profile-modal-dialog"):
            yield Static("Switch Profile / Environment", id="profile-modal-title")
            yield Static(
                f"Active: [{self._active_tier}] {self._active_profile_name}",
                id="profile-modal-subtitle",
                markup=False,
            )
            items: list[ListItem] = []
            self._item_profiles.clear()
            for idx, prof in enumerate(self._profiles):
                item_id = f"profile-opt-{idx}"
                self._item_profiles[item_id] = prof
                tier = prof.resolved_tier
                auth = prof.resolved_auth_mode
                target = "Simulation" if prof.simulation else (prof.base_url or "default endpoint")
                marker = " (active)" if prof.name == self._active_profile_name else ""
                label = f"[{tier}] {prof.name}{marker} — {auth} — {target}"
                items.append(ListItem(Label(label, markup=False), id=item_id))

            if items:
                yield ListView(*items, id="profile-list")
            else:
                yield Static(
                    "No named profiles configured. Run 'imednet profile add' (config.toml) or use Reload / Simulation below.",
                    id="profile-empty-notice",
                    markup=False,
                )

            with Horizontal(id="profile-modal-actions"):
                yield Button("Reload Credentials", id="btn-reload-creds", variant="primary")
                yield Button(sim_label, id="btn-toggle-sim", variant="default")
                if self._vault_unlocked:
                    yield Button("Lock Vault", id="btn-lock-vault", variant="warning")
                yield Button("Cancel", id="btn-cancel-modal", variant="default")

            with Container(id="prod-confirm-box"):
                yield Static("", id="prod-confirm-message", markup=False)
                with Horizontal(id="prod-confirm-buttons"):
                    yield Button(
                        "Confirm Switch to PROD (y)",
                        id="btn-confirm-prod",
                        variant="error",
                    )
                    yield Button(
                        "Cancel (n)",
                        id="btn-cancel-prod",
                        variant="default",
                    )

            yield Static(
                "Enter to select profile • Tab to actions • Esc to close",
                id="profile-modal-footer",
                markup=False,
            )

    def on_mount(self) -> None:
        """Sync high-contrast styling and focus the profile list or reload button."""
        if getattr(self.app, "high_contrast_enabled", False) or "high-contrast" in self.app.classes:
            self.add_class("high-contrast")
        with contextlib.suppress(Exception):
            if self._profiles:
                self.query_one("#profile-list", ListView).focus()
            else:
                self.query_one("#btn-reload-creds", Button).focus()

    def prompt_prod_confirmation(self, profile: ProfileSpec) -> None:
        """Display the inline production warning confirmation prompt."""
        self._pending_prod_profile = profile
        target = profile.base_url or "default production endpoint"
        with contextlib.suppress(Exception):
            self.query_one("#prod-confirm-message", Static).update(
                f"WARNING: Switching to PRODUCTION profile '{profile.name}' ({target}). "
                "Confirm before rebinding SDK?"
            )
            self.query_one("#prod-confirm-box", Container).add_class("visible")
            self.query_one("#btn-confirm-prod", Button).focus()

    def _hide_prod_confirmation(self) -> None:
        """Dismiss the inline production confirmation prompt without switching."""
        self._pending_prod_profile = None
        with contextlib.suppress(Exception):
            self.query_one("#prod-confirm-box", Container).remove_class("visible")
            if self._profiles:
                self.query_one("#profile-list", ListView).focus()

    def _select_profile(self, profile: ProfileSpec) -> None:
        """Handle selection of *profile*, requiring explicit confirmation for PROD targets."""
        needs_prod_confirm = profile.resolved_tier == "PROD" and (
            self._active_tier != "PROD"
            or self._simulation_active
            or profile.name != self._active_profile_name
        )
        if needs_prod_confirm:
            self.prompt_prod_confirmation(profile)
            return
        self.dismiss(ProfileSwitchAction(kind="switch_profile", profile_name=profile.name))

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        """Handle pressing Enter on a profile entry."""
        if event.item is None or not event.item.id:
            return
        profile = self._item_profiles.get(event.item.id)
        if profile is not None:
            self._select_profile(profile)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Handle quick action and production confirmation buttons."""
        btn_id = event.button.id
        if btn_id == "btn-reload-creds":
            self.dismiss(ProfileSwitchAction(kind="reload_credentials"))
        elif btn_id == "btn-toggle-sim":
            self.dismiss(ProfileSwitchAction(kind="toggle_simulation"))
        elif btn_id == "btn-lock-vault":
            self.dismiss(ProfileSwitchAction(kind="lock_vault"))
        elif btn_id == "btn-cancel-modal":
            self.dismiss(None)
        elif btn_id == "btn-confirm-prod":
            self.action_confirm_prod()
        elif btn_id == "btn-cancel-prod":
            self.action_cancel_prod()

    def action_confirm_prod(self) -> None:
        """Confirm switching into the pending production profile."""
        if self._pending_prod_profile is None:
            return
        target = self._pending_prod_profile
        self._pending_prod_profile = None
        self.dismiss(ProfileSwitchAction(kind="switch_profile", profile_name=target.name))

    def action_cancel_prod(self) -> None:
        """Cancel the pending production confirmation and return to profile selection."""
        if self._pending_prod_profile is not None:
            self._hide_prod_confirmation()

    def action_cancel_or_close(self) -> None:
        """Cancel pending production prompt or close the modal."""
        if self._pending_prod_profile is not None:
            self._hide_prod_confirmation()
            return
        self.dismiss(None)


class VaultUnlockModal(ModalScreen[str | None]):
    """Modal screen prompting for a masked passphrase or Fernet key to unlock a vault."""

    DEFAULT_CSS = """
    VaultUnlockModal {
        align: center middle;
        background: $background 65%;
    }

    VaultUnlockModal #vault-unlock-dialog {
        width: 72;
        max-width: 92%;
        height: auto;
        background: $surface;
        color: $text;
        border: heavy $accent;
        padding: 1 2;
    }

    VaultUnlockModal #vault-unlock-title {
        width: 1fr;
        text-style: bold;
        color: $accent;
        padding-bottom: 0;
    }

    VaultUnlockModal #vault-unlock-subtitle {
        width: 1fr;
        color: $text-muted;
        padding-bottom: 1;
    }

    VaultUnlockModal #vault-unlock-error {
        display: none;
        width: 1fr;
        color: $error;
        text-style: bold;
        padding-bottom: 1;
    }

    VaultUnlockModal #vault-unlock-error.visible {
        display: block;
    }

    VaultUnlockModal #vault-secret-input {
        width: 1fr;
        margin-bottom: 1;
    }

    VaultUnlockModal #vault-unlock-buttons {
        width: 1fr;
        height: auto;
    }

    VaultUnlockModal #vault-unlock-buttons Button {
        margin-right: 1;
    }

    VaultUnlockModal #vault-unlock-footer {
        width: 1fr;
        padding-top: 1;
        color: $text-muted;
        text-style: italic;
    }

    VaultUnlockModal.high-contrast,
    .high-contrast VaultUnlockModal {
        background: #000000 85%;
    }

    VaultUnlockModal.high-contrast #vault-unlock-dialog,
    .high-contrast VaultUnlockModal #vault-unlock-dialog {
        background: #000000;
        color: #FFFFFF;
        border: heavy #FFFFFF;
    }

    VaultUnlockModal.high-contrast #vault-unlock-title,
    .high-contrast VaultUnlockModal #vault-unlock-title {
        background: #000000;
        color: #FFFFFF;
        text-style: bold underline;
    }

    VaultUnlockModal.high-contrast #vault-secret-input,
    .high-contrast VaultUnlockModal #vault-secret-input {
        background: #000000;
        color: #FFFFFF;
        border: solid #FFFFFF;
    }
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "cancel", "Cancel", show=True),
    ]

    def __init__(
        self,
        *,
        profile_name: str,
        kdf: str = "pbkdf2-sha256",
        error_message: str | None = None,
        **kwargs: Any,
    ) -> None:
        """Initialize the masked vault unlock modal."""
        super().__init__(**kwargs)
        self._profile_name = profile_name
        self._kdf = kdf
        self._error_message = error_message

    @property
    def profile_name(self) -> str:
        """Return the target profile name requesting vault unlock."""
        return self._profile_name

    @property
    def kdf(self) -> str:
        """Return the vault KDF mode (``pbkdf2-sha256`` or ``fernet``)."""
        return self._kdf

    def compose(self) -> ComposeResult:
        """Compose the masked passphrase/key input, error banner, and action buttons."""
        prompt_label = "Fernet vault key" if self._kdf == "fernet" else "vault passphrase"
        with Container(id="vault-unlock-dialog"):
            yield Static("Unlock Encrypted Credential Vault", id="vault-unlock-title")
            yield Static(
                f"Enter {prompt_label} for profile '{self._profile_name}'. "
                "The derived key is cached in memory for this TUI session only.",
                id="vault-unlock-subtitle",
                markup=False,
            )
            error_widget = Static(
                self._error_message or "",
                id="vault-unlock-error",
                markup=False,
            )
            if self._error_message:
                error_widget.add_class("visible")
            yield error_widget
            yield Input(
                placeholder=f"Enter {prompt_label}...",
                password=True,
                id="vault-secret-input",
            )
            with Horizontal(id="vault-unlock-buttons"):
                yield Button("Unlock", id="btn-vault-unlock", variant="primary")
                yield Button("Cancel", id="btn-vault-cancel", variant="default")
            yield Static(
                "Enter to unlock • Esc to cancel",
                id="vault-unlock-footer",
                markup=False,
            )

    def on_mount(self) -> None:
        """Sync high-contrast styling and focus the masked input."""
        if getattr(self.app, "high_contrast_enabled", False) or "high-contrast" in self.app.classes:
            self.add_class("high-contrast")
        with contextlib.suppress(Exception):
            self.query_one("#vault-secret-input", Input).focus()

    def _submit_secret(self) -> None:
        """Validate non-empty secret, clear the input widget, and dismiss with the secret."""
        secret_input = self.query_one("#vault-secret-input", Input)
        raw_value = secret_input.value
        cleaned = raw_value.strip() if self._kdf == "fernet" else raw_value
        if not cleaned:
            err = self.query_one("#vault-unlock-error", Static)
            label = "Fernet vault key" if self._kdf == "fernet" else "Vault passphrase"
            err.update(f"{label} cannot be empty.")
            err.add_class("visible")
            secret_input.focus()
            return
        secret_input.value = ""
        self.dismiss(cleaned)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Submit the entered secret when pressing Enter inside the masked input."""
        if event.input.id == "vault-secret-input":
            self._submit_secret()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Handle Unlock and Cancel buttons."""
        if event.button.id == "btn-vault-unlock":
            self._submit_secret()
        elif event.button.id == "btn-vault-cancel":
            self.action_cancel()

    def action_cancel(self) -> None:
        """Clear any typed input and cancel vault unlock."""
        with contextlib.suppress(Exception):
            self.query_one("#vault-secret-input", Input).value = ""
        self.dismiss(None)
