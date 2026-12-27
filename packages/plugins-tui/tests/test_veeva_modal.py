"""Pilot tests for the Veeva Vault sync screen, against the simulated Vault."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from textual.widgets import Button, DataTable, Input, Static

from imednet import AsyncImednetSDK, ImednetSDK
from imednet.errors import ImednetError
from imednet.spi.utils import SensitivityRegistry
from imednet_tui import veeva_modal
from imednet_tui.app import DashboardScreen, ImednetTuiApp
from imednet_tui.veeva_modal import VeevaSyncModal
from imednet_workflows import veeva
from imednet_workflows.veeva import connector as connector_module
from imednet_workflows.veeva import session as session_module
from imednet_workflows.veeva.simulation import SimulatedVault, simulated_config

Settle = Callable[[Any], Awaitable[None]]


@pytest.fixture(autouse=True)
def simulation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("IMEDNET_SIMULATION_MODE", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("USERNAME", "PASSWORD", "ACCESS_TOKEN"):
        monkeypatch.delenv(f"IMEDNET_VEEVA_{name}", raising=False)


def make_app(sdk: Any = None, **kwargs: Any) -> ImednetTuiApp:
    sdk = sdk or ImednetSDK(simulation_mode=True)
    return ImednetTuiApp(sdk, study_key="DEMO-STUDY", **kwargs)


def text(app: ImednetTuiApp, widget_id: str) -> str:
    return str(app.screen.query_one(f"#{widget_id}", Static).render())


def rows(app: ImednetTuiApp) -> list[list[str]]:
    table = app.screen.query_one(DataTable)
    return [[str(cell) for cell in table.get_row(key)] for key in table.rows]


@pytest.mark.parametrize("sdk_type", [ImednetSDK, AsyncImednetSDK])
async def test_preview_confirm_apply_and_recheck(settle_pilot: Settle, sdk_type: Any) -> None:
    app = make_app(sdk_type(simulation_mode=True))
    async with app.run_test(size=(120, 40)) as pilot:
        await settle_pilot(pilot)
        await pilot.press("v")
        await settle_pilot(pilot)
        assert isinstance(app.screen, VeevaSyncModal)
        assert "Simulation, no real Vault. Create: 2. Link existing: 1" in text(app, "veeva-status")
        assert rows(app)[0][:3] == ["Link existing", "Subject", "SUBJ-001"]
        assert "in_screening__v -> enrolled__v" in text(app, "veeva-detail-text")

        await pilot.press("y")
        assert rows(app)[0][4] == ""
        await pilot.press("a", "n")
        assert not app.screen.query_one("#veeva-confirm").has_class("visible")
        await pilot.press("a")
        assert "Write 3 rows" in text(app, "veeva-confirm-text")
        await pilot.press("y")
        await settle_pilot(pilot)
        assert "Written: 3. Failed: 0" in text(app, "veeva-status")
        assert [row[4] for row in rows(app)] == ["Written"] * 3
        assert app.screen.query_one("#veeva-apply", Button).disabled

        await pilot.press("r")
        await settle_pilot(pilot)
        assert rows(app) == []
        assert "already matches" in text(app, "veeva-detail-text")
        await pilot.press("u")
        assert len(rows(app)) == 3
        await pilot.press("escape")
        await settle_pilot(pilot)
        assert isinstance(app.screen, DashboardScreen)


async def test_buttons_and_escape_from_confirmation(settle_pilot: Settle) -> None:
    app = make_app(high_contrast=True)
    async with app.run_test(size=(120, 40)) as pilot:
        await settle_pilot(pilot)
        await pilot.press("v")
        await settle_pilot(pilot)
        assert app.screen.has_class("high-contrast")
        await pilot.click("#veeva-apply")
        await pilot.press("escape")
        assert isinstance(app.screen, VeevaSyncModal)
        assert not app.screen.query_one("#veeva-confirm").has_class("visible")
        await pilot.click("#veeva-close")
        await settle_pilot(pilot)
        assert isinstance(app.screen, DashboardScreen)


async def test_failed_rows_show_the_reason(
    settle_pilot: Settle, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: Any) -> dict[str, Any]:
        return {"responseStatus": "FAILURE", "errors": [{"type": "X", "message": "Rejected."}]}

    monkeypatch.setattr(SimulatedVault, "_write", refuse)
    app = make_app()
    async with app.run_test(size=(120, 40)) as pilot:
        await settle_pilot(pilot)
        await pilot.press("v")
        await settle_pilot(pilot)
        await pilot.press("a", "y")
        await settle_pilot(pilot)
        assert "Failed: 3" in text(app, "veeva-status")
        assert rows(app)[0][4] == "Failed"
        assert "X: Rejected." in text(app, "veeva-detail-text")


async def test_errors_are_shown_and_can_be_retried(
    settle_pilot: Settle, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_args: Any, **_kwargs: Any) -> Any:
        raise ImednetError("Vault is down.")

    app = make_app()
    async with app.run_test(size=(120, 40)) as pilot:
        await settle_pilot(pilot)
        with monkeypatch.context() as patch:
            patch.setattr(connector_module.VeevaConnector, "plan", fail)
            await pilot.press("v")
            await settle_pilot(pilot)
            assert "Could not preview: Vault is down." in text(app, "veeva-status")
            await pilot.press("a", "u")
        with monkeypatch.context() as patch:
            patch.setattr(connector_module.VeevaConnector, "apply", fail)
            await pilot.press("r")
            await settle_pilot(pilot)
            await pilot.press("a", "y")
            await settle_pilot(pilot)
            assert "Nothing was written: Vault is down." in text(app, "veeva-status")


async def test_sign_in_when_credentials_are_not_set(
    settle_pilot: Settle, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with ImednetSDK(simulation_mode=True) as sdk:
        vault = SimulatedVault.for_source(veeva.fetch_source(sdk, "DEMO-STUDY"))
    path = tmp_path / "map.json"
    veeva.save_config(simulated_config("DEMO-STUDY"), path)
    used: list[Any] = []

    def connect(_host: str, _vault_id: int, credentials: Any, **_kwargs: Any) -> Any:
        used.append(credentials)
        return vault.client()

    monkeypatch.setattr(session_module, "is_simulation_mode_active", lambda _sdk: False)
    monkeypatch.setattr(session_module, "resolve_config_path", lambda *_a, **_k: path)
    monkeypatch.setattr(session_module, "VeevaClient", connect)
    app = make_app()
    async with app.run_test(size=(120, 40)) as pilot:
        await settle_pilot(pilot)
        await pilot.press("v")
        await settle_pilot(pilot)
        assert app.screen.query_one("#veeva-login").has_class("visible")
        await pilot.press("enter", "m", "e", "enter", "s", "3", "enter")
        await settle_pilot(pilot)
        assert (used[0].username, used[0].password) == ("me", "s3")
        assert app.screen.query_one("#veeva-password", Input).value == ""
        assert not app.screen.query_one("#veeva-login").has_class("visible")
        assert text(app, "veeva-status").startswith("Create: 2")


async def test_masks_study_configured_phi(settle_pilot: Settle) -> None:
    registry = SensitivityRegistry()
    registry.add_sensitive_key("interval_name")
    registry.add_sensitive_key("subject_status")
    async with make_app().run_test(size=(120, 40)) as pilot:
        await settle_pilot(pilot)
        app = pilot.app
        modal = VeevaSyncModal(app.sdk, "DEMO-STUDY", registry=registry)  # type: ignore[attr-defined]
        app.push_screen(modal)
        await settle_pilot(pilot)
        assert rows(app)[1][3] == "***MASKED***"  # type: ignore[arg-type]
        assert "enrolled__v" not in text(app, "veeva-detail-text")  # type: ignore[arg-type]
        assert "hidden" in modal._safe_reason("Status 'Active' has no mapping.")


async def test_missing_plugin_and_missing_study(
    settle_pilot: Settle, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing(_name: str) -> Any:
        raise ImportError

    monkeypatch.setattr(veeva_modal, "import_module", missing)
    app = make_app()
    async with app.run_test(size=(120, 40)) as pilot:
        await settle_pilot(pilot)
        await pilot.press("v")
        await settle_pilot(pilot)
        assert "pip install imednet-workflows" in text(app, "veeva-status")
        await pilot.press("r", "escape")
        await settle_pilot(pilot)
        dashboard = app.screen
        assert isinstance(dashboard, DashboardScreen)
        dashboard.selected_study_key = None
        await pilot.press("v")
        app.action_open_veeva_sync()
        await settle_pilot(pilot)
        assert isinstance(app.screen, DashboardScreen)
