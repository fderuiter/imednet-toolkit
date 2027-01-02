"""Pilot tests for the Veeva Vault sync screen, against the simulated Vault."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from textual.widgets import Button, DataTable, Input, OptionList, Static

from imednet import AsyncImednetSDK, ImednetSDK
from imednet.errors import ImednetError
from imednet.spi.utils import SensitivityRegistry
from imednet_tui import veeva_modal
from imednet_tui.app import DashboardScreen, ImednetTuiApp
from imednet_tui.veeva_mapping_modal import VeevaMappingModal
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


# --- mapping screen --------------------------------------------------------------------------


async def open_mapping(pilot: Any, settle_pilot: Settle) -> None:
    await settle_pilot(pilot)
    await pilot.press("v")
    await settle_pilot(pilot)
    await pilot.press("m")
    await settle_pilot(pilot)
    assert isinstance(pilot.app.screen, VeevaMappingModal)


async def test_mapping_can_be_changed_and_the_preview_follows(settle_pilot: Settle) -> None:
    app = make_app()
    async with app.run_test(size=(120, 40)) as pilot:
        await open_mapping(pilot, settle_pilot)
        assert "Review: 2" in text(app, "mapping-status")
        assert rows(app)[0] == ["Review", "Subject", "Subject OID", ""]
        assert "Suggested: Subject OID. Same label." in text(app, "mapping-detail-text")

        await pilot.press("enter", "escape")
        assert app.screen.query_one("#mapping-detail").display
        await pilot.press("enter", "f", "enter")
        await settle_pilot(pilot)
        assert "Review: 1" in text(app, "mapping-status")
        assert "not saved" in text(app, "mapping-status")
        assert ["OK", "Subject", "Subject OID", "Subject OID"] in rows(app)

        await pilot.press("enter", "end", "enter")
        await settle_pilot(pilot)
        assert "Review: 1" in text(app, "mapping-status")
        await pilot.press("escape")
        await settle_pilot(pilot)
        assert isinstance(app.screen, VeevaSyncModal)
        assert text(app, "veeva-status").startswith("Simulation")
        await pilot.click("#veeva-mapping")
        await settle_pilot(pilot)
        await pilot.click("#mapping-close")
        assert isinstance(app.screen, VeevaSyncModal)


async def test_vault_fields_can_be_browsed_and_filtered(settle_pilot: Settle) -> None:
    app = make_app(high_contrast=True)
    async with app.run_test(size=(120, 40)) as pilot:
        await open_mapping(pilot, settle_pilot)
        assert app.screen.has_class("high-contrast")
        await pilot.press("slash", "f")
        await settle_pilot(pilot)
        total = len(rows(app))
        assert total > 20
        await pilot.press("slash", *"withdrawn", "enter")
        assert len(rows(app)) == 1
        assert "enrolled__v: Enrolled" in text(app, "mapping-detail-text")
        await pilot.press("enter")
        assert not app.screen.query_one("#mapping-choices").has_class("visible")
        await pilot.press("slash", "z", "enter")
        assert "No Vault field matches." in text(app, "mapping-detail-text")
        await pilot.press("escape")
        assert rows(app)[0][0] == "Review"
        await pilot.press("f")
        assert rows(app) == []


async def test_mapping_modal_reuses_vault_setup_across_edits_and_invalidates_on_object_change(
    settle_pilot: Settle, monkeypatch: pytest.MonkeyPatch
) -> None:
    with ImednetSDK(simulation_mode=True) as sdk:
        source = veeva.fetch_source(sdk, "DEMO-STUDY")
    vault = SimulatedVault.for_source(source)
    connector = veeva.VeevaConnector(vault.client(), simulated_config("DEMO-STUDY"), simulated=True)
    inspect_calls = 0
    original_inspect = veeva.discovery.inspect_vault

    def spy_inspect(*args: Any, **kwargs: Any) -> Any:
        nonlocal inspect_calls
        inspect_calls += 1
        return original_inspect(*args, **kwargs)

    monkeypatch.setattr("imednet_workflows.veeva.discovery.inspect_vault", spy_inspect)

    app = make_app()
    async with app.run_test(size=(120, 40)) as pilot:
        await settle_pilot(pilot)
        app.push_screen(VeevaMappingModal(connector, source))
        await settle_pilot(pilot)

        await pilot.press("f")
        await settle_pilot(pilot)
        assert inspect_calls == 1
        assert not any(path == "/objects/users/me/permissions" for _method, path in vault.requests)
        subject_oid_row = next(row for row in rows(app) if row[2] == "subject_oid__c")
        assert subject_oid_row[5] == ""

        await pilot.press("f")
        vault.requests.clear()
        await pilot.press("enter", "enter")
        await settle_pilot(pilot)
        await pilot.press("f")
        await settle_pilot(pilot)

        assert inspect_calls == 1
        metadata_requests = [
            path
            for _method, path in vault.requests
            if path.startswith(
                (
                    "/metadata/",
                    "/objects/picklists/",
                    "/configuration/Objecttype",
                    "/objects/users/me/permissions",
                )
            )
        ]
        assert metadata_requests == []
        updated_row = next(row for row in rows(app) if row[2] == "subject_oid__c")
        assert updated_row[5] == "subject_oid"

        await pilot.press("f")
        connector.config.visits = None
        await pilot.press("f")
        await settle_pilot(pilot)

        assert inspect_calls == 2
        assert all(row[0] != "Subject Visit" for row in rows(app))


async def test_a_broken_mapping_can_be_fixed_here(
    settle_pilot: Settle, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with ImednetSDK(simulation_mode=True) as sdk:
        vault = SimulatedVault.for_source(veeva.fetch_source(sdk, "DEMO-STUDY"))
    for field in vault.schema["subject__clin"]["fields"]:
        if field["name"] == "subject_oid__c":
            field.update(name="code__c", label="Code", required=True, help_content="A code.")
    config = simulated_config("DEMO-STUDY")
    config.subjects.fields["gone__c"] = "enrollment_start_date"
    path = tmp_path / "map.json"
    veeva.save_config(config, path)
    monkeypatch.setenv("IMEDNET_VEEVA_ACCESS_TOKEN", "token")
    monkeypatch.setattr(session_module, "is_simulation_mode_active", lambda _sdk: False)
    monkeypatch.setattr(session_module, "resolve_config_path", lambda *_a, **_k: path)
    monkeypatch.setattr(session_module, "VeevaClient", lambda *_a, **_k: vault.client())
    app = make_app()
    async with app.run_test(size=(120, 40)) as pilot:
        await settle_pilot(pilot)
        await pilot.press("v")
        await settle_pilot(pilot)
        assert "Press m to fix the mapping." in text(app, "veeva-status")
        await pilot.press("m")
        await settle_pilot(pilot)
        table = app.screen.query_one(DataTable)
        states = {row[2]: index for index, row in enumerate(rows(app)) if row[0] != "OK"}
        table.move_cursor(row=states["Code"])
        await pilot.pause()
        assert "--constant subjects.code__c=VALUE" in text(app, "mapping-detail-text")
        await pilot.press("enter")
        assert not app.screen.query_one("#mapping-choices").has_class("visible")
        table.move_cursor(row=states["Enrollment start date"])
        await pilot.press("enter", "end", "enter")
        await settle_pilot(pilot)
        assert "Saved." in text(app, "mapping-status")
        assert "gone__c" not in veeva.load_config(path).subjects.fields
        await pilot.press("escape")
        await settle_pilot(pilot)
        assert "Link existing: 1" in text(app, "veeva-status")
    assert vault.writes == []


async def test_mapping_errors_are_shown(
    settle_pilot: Settle, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_args: Any, **_kwargs: Any) -> Any:
        raise ImednetError("Vault is down.")

    app = make_app()
    async with app.run_test(size=(120, 40)) as pilot:
        await open_mapping(pilot, settle_pilot)
        with monkeypatch.context() as patch:
            patch.setattr(veeva.MappingEditor, "choose", fail)
            await pilot.press("enter", "enter")
            await settle_pilot(pilot)
            assert "Not saved: Vault is down." in text(app, "mapping-status")
        with monkeypatch.context() as patch:
            patch.setattr("imednet_workflows.veeva.discovery.inspect_vault", fail)
            await pilot.press("f")
            await settle_pilot(pilot)
            assert "Could not read the fields" in text(app, "mapping-detail-text")
            await pilot.press("f", "escape")
        with monkeypatch.context() as patch:
            patch.setattr(veeva.MappingEditor, "review", fail)
            await pilot.press("m")
            await settle_pilot(pilot)
            assert "Could not read the setup" in text(app, "mapping-status")
            await pilot.press("enter")


async def test_mapping_masks_study_configured_phi(settle_pilot: Settle) -> None:
    registry = SensitivityRegistry()
    registry.add_sensitive_key("site_name")
    registry.add_sensitive_key("subject_status")
    app = make_app()
    async with app.run_test(size=(120, 40)) as pilot:
        await settle_pilot(pilot)
        app.push_screen(VeevaSyncModal(app.sdk, "DEMO-STUDY", registry=registry))
        await settle_pilot(pilot)
        await pilot.press("m")
        await settle_pilot(pilot)
        shown = {(row[1], row[2]) for row in rows(app)}
        assert ("Site", "***MASKED***") in shown
        assert ("Interval", "Baseline") in shown
        table = app.screen.query_one(DataTable)
        table.move_cursor(row=[row[1] for row in rows(app)].index("Status"))
        await pilot.press("enter")
        choices = app.screen.query_one(OptionList)
        labels = [str(choices.get_option_at_index(n).prompt) for n in range(choices.option_count)]
        assert labels[-1] == "Leave the Vault status alone"
        assert all(label.startswith("***MASKED***") for label in labels[:-1])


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
        assert "how-to/install.html" in text(app, "veeva-status")
        await pilot.press("r", "escape")
        await settle_pilot(pilot)
        dashboard = app.screen
        assert isinstance(dashboard, DashboardScreen)
        dashboard.selected_study_key = None
        await pilot.press("v")
        app.action_open_veeva_sync()
        await settle_pilot(pilot)
        assert isinstance(app.screen, DashboardScreen)


async def test_modal_reuses_saved_profile_scoped_credentials_and_opt_in_save(
    settle_pilot: Settle, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from cryptography.fernet import Fernet
    from textual.widgets import Checkbox

    vault_file = tmp_path / "veeva-credentials.enc"
    config_toml = tmp_path / "imednet-config.toml"
    config_toml.write_text(
        '[profiles.staging]\nsimulation_mode = true\n\n[profiles.prod]\nsimulation_mode = true\n',
        encoding="utf-8",
    )
    key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("IMEDNET_CONFIG_FILE", str(config_toml))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VEEVA_VAULT_PATH", str(vault_file))
    monkeypatch.setenv("IMEDNET_VAULT_KEY", key)
    monkeypatch.setenv("IMEDNET_PROFILE", "staging")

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

    # First open: opt in to saving credentials via the checkbox.
    app = make_app()
    async with app.run_test(size=(120, 40)) as pilot:
        await settle_pilot(pilot)
        await pilot.press("v")
        await settle_pilot(pilot)
        assert app.screen.query_one("#veeva-login").has_class("visible")
        save_box = app.screen.query_one("#veeva-save-credentials", Checkbox)
        assert not save_box.has_class("hidden")
        assert save_box.value is False
        save_box.value = True
        await pilot.press("m", "e", "enter", "s", "3", "enter")
        await settle_pilot(pilot)
        assert (used[0].username, used[0].password) == ("me", "s3")
        assert "Saved Vault credentials for this profile." in text(app, "veeva-status")
        await pilot.press("escape")
        await settle_pilot(pilot)

        # Second open under same profile: reuses saved credentials without prompting.
        await pilot.press("v")
        await settle_pilot(pilot)
        assert not app.screen.query_one("#veeva-login").has_class("visible")
        assert (used[1].username, used[1].password) == ("me", "s3")
        await pilot.press("escape")
        await settle_pilot(pilot)

        # Switching to a 'prod' profile SDK does NOT reuse 'staging' credentials.
        monkeypatch.setenv("IMEDNET_PROFILE", "prod")
        prod_sdk = ImednetSDK(simulation_mode=True)
        app.push_screen(VeevaSyncModal(prod_sdk, "DEMO-STUDY"))
        await settle_pilot(pilot)
        assert app.screen.query_one("#veeva-login").has_class("visible")
        prod_sdk.close()


async def test_modal_redacts_interactive_password_and_session_token_in_errors(
    settle_pilot: Settle, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "none")
    with ImednetSDK(simulation_mode=True) as sdk:
        vault = SimulatedVault.for_source(veeva.fetch_source(sdk, "DEMO-STUDY"))
    path = tmp_path / "map.json"
    veeva.save_config(simulated_config("DEMO-STUDY"), path)

    interactive_pw = "tui-secret-pw-42"  # noqa: S105  # pragma: allowlist secret
    runtime_session = "simulated-session"

    def fail_after_login(self: Any, *_args: Any, **_kwargs: Any) -> Any:
        self.client.login()
        raise ImednetError(f"Failure leaking {interactive_pw} and {runtime_session}")

    monkeypatch.setattr(session_module, "is_simulation_mode_active", lambda _sdk: False)
    monkeypatch.setattr(session_module, "resolve_config_path", lambda *_a, **_k: path)
    monkeypatch.setattr(session_module, "VeevaClient", lambda *_a, **_k: vault.client())
    monkeypatch.setattr(connector_module.VeevaConnector, "plan", fail_after_login)

    app = make_app()
    async with app.run_test(size=(120, 40)) as pilot:
        await settle_pilot(pilot)
        await pilot.press("v")
        await settle_pilot(pilot)
        app.screen.query_one("#veeva-username", Input).value = "me"
        pw_input = app.screen.query_one("#veeva-password", Input)
        pw_input.value = interactive_pw
        pw_input.focus()
        await pilot.press("enter")
        await settle_pilot(pilot)
        status = text(app, "veeva-status")
        assert interactive_pw not in status
        assert runtime_session not in status
        assert "********" in status
