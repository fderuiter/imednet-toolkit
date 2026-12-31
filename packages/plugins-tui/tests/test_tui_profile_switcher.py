"""Textual pilot tests for profile-aware SDK rebinding, switcher modal, risk header, and session state."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from textual.color import Color
from textual.command import CommandInput, CommandList
from textual.widgets import Button, Header, ListView, Static

from imednet.auth.credentials import Credentials, MemoryCredentialStore
from imednet.errors import UnauthorizedError
from imednet.models.jobs import JobState, JobStatus
from imednet.models.sites import Site
from imednet.models.studies import Study
from imednet.models.subjects import Subject
from imednet.spi.cli import (
    AUTH_MODE_API_KEY,
    AUTH_MODE_OIDC,
    ProfileSpec,
    SessionStateStore,
)
from imednet_tui.app import (
    DashboardScreen,
    ImednetTuiApp,
    JobMonitor,
    ProfileSwitcherModal,
    SiteList,
    StudyList,
    SubjectTable,
)


async def _settle(pilot: Any) -> None:
    """Drain queued Textual messages and await active background workers."""
    await pilot.pause()
    for _ in range(8):
        active = [worker for worker in pilot.app.workers if not worker.is_finished]
        if not active:
            break
        await pilot.app.workers.wait_for_complete(active)
        await pilot.pause()


def _make_mock_sdk(
    *,
    base_url: str,
    studies: list[Study],
    sites: list[Site] | None = None,
    subjects: list[Subject] | None = None,
    jobs: dict[tuple[str, str], Any] | None = None,
    oidc_token: str | None = None,
    api_key: str | None = None,
    security_key: str | None = None,
    simulation_mode: bool = False,
) -> MagicMock:
    """Construct a mock AsyncImednetFacade with deterministic config and fixtures."""
    sdk = MagicMock()
    sdk.config = SimpleNamespace(
        base_url=base_url,
        oidc_token=oidc_token,
        api_key=api_key,
        security_key=security_key,
        simulation_mode=simulation_mode,
    )
    sdk.simulation_mode = simulation_mode
    sdk.get_studies = AsyncMock(return_value=list(studies))
    sdk.get_sites = AsyncMock(return_value=list(sites or []))
    sdk.get_subjects = AsyncMock(return_value=list(subjects or []))

    job_map = dict(jobs or {})

    async def _get_job(study_key: str, batch_id: str) -> Any:
        result = job_map.get((study_key, batch_id))
        if isinstance(result, Exception):
            raise result
        if result is not None:
            return result
        return JobStatus(
            job_id=f"job-{batch_id}",
            batch_id=batch_id,
            state=JobState.PROCESSING,
            progress=1,
            total=10,
            failed=0,
        )

    sdk.get_job = AsyncMock(side_effect=_get_job)
    sdk.close = MagicMock()
    return sdk


@pytest.mark.asyncio
async def test_rebind_sdk_swaps_all_panes_clears_phi_cache_closes_owned_sdk_and_partitions_jobs() -> (
    None
):
    """rebind_sdk swaps SDK on every pane, clears PHI cache, closes owned SDK, and partitions jobs."""
    uat_profile = ProfileSpec(
        name="uat",
        base_url="https://uat.imednetapi.com",
        environment="UAT",
        auth_mode=AUTH_MODE_OIDC,
    )
    prod_profile = ProfileSpec(
        name="prod",
        base_url="https://api.imednet.com",
        environment="PROD",
        auth_mode=AUTH_MODE_API_KEY,
    )

    uat_sdk = _make_mock_sdk(
        base_url="https://uat.imednetapi.com",
        oidc_token="uat-token",  # noqa: S106
        studies=[Study(study_key="UAT-STUDY-1", study_name="UAT Oncology")],
        sites=[Site(study_key="UAT-STUDY-1", site_id=10, site_name="UAT Site")],
        subjects=[Subject(study_key="UAT-STUDY-1", subject_key="UAT-SUB-1", site_id=10)],
    )
    prod_sdk = _make_mock_sdk(
        base_url="https://api.imednet.com",
        api_key="prod-key",  # pragma: allowlist secret
        security_key="prod-sec",  # pragma: allowlist secret
        studies=[Study(study_key="PROD-STUDY-1", study_name="Prod Trial")],
        sites=[Site(study_key="PROD-STUDY-1", site_id=99, site_name="Prod Site")],
        subjects=[Subject(study_key="PROD-STUDY-1", subject_key="PROD-SUB-1", site_id=99)],
    )

    app = ImednetTuiApp(
        uat_sdk,
        profile=uat_profile,
        available_profiles=[uat_profile, prod_profile],
        study_key="UAT-STUDY-1",
        batch_ids=["UAT-BATCH-1"],
        owns_sdk=True,
    )

    async with app.run_test(size=(120, 32)) as pilot:
        await _settle(pilot)
        dashboard = app.screen
        assert isinstance(dashboard, DashboardScreen)

        # Populate PHI cache before rebind
        dashboard.active_phi_registry("UAT-STUDY-1")
        assert dashboard._phi_cache.sdk is uat_sdk
        job_monitor = dashboard.query_one(JobMonitor)
        assert job_monitor.tracked_job_ids == ["UAT-BATCH-1"]
        assert job_monitor.tracked_job_ids_for_partition("uat", "UAT-STUDY-1") == ["UAT-BATCH-1"]

        # Rebind to PROD
        app.rebind_sdk(
            prod_sdk,
            profile=prod_profile,
            study_key="PROD-STUDY-1",
            batch_ids=["PROD-BATCH-9"],
            owns_sdk=True,
        )
        await _settle(pilot)

        # Previous app-owned SDK was closed; all widgets now point at prod_sdk
        uat_sdk.close.assert_called_once()
        assert app.sdk is prod_sdk
        assert dashboard.sdk is prod_sdk
        assert dashboard._phi_cache.sdk is prod_sdk
        assert dashboard.query_one(StudyList).sdk is prod_sdk
        assert dashboard.query_one(SiteList).sdk is prod_sdk
        assert dashboard.query_one(SubjectTable).sdk is prod_sdk
        assert job_monitor.sdk is prod_sdk

        # JobMonitor partitioned cleanly without cross-environment mixing
        assert job_monitor.tracked_job_ids == ["PROD-BATCH-9"]
        assert job_monitor.tracked_job_ids_for_partition("uat", "UAT-STUDY-1") == ["UAT-BATCH-1"]
        assert job_monitor.tracked_job_ids_for_partition("prod", "PROD-STUDY-1") == ["PROD-BATCH-9"]

        # Switch back to UAT and verify UAT tracked jobs are restored intact
        app.rebind_sdk(
            uat_sdk,
            profile=uat_profile,
            study_key="UAT-STUDY-1",
            owns_sdk=False,
        )
        await _settle(pilot)
        prod_sdk.close.assert_called_once()
        assert job_monitor.tracked_job_ids == ["UAT-BATCH-1"]


@pytest.mark.asyncio
async def test_profile_switcher_modal_prod_confirmation_and_risk_header_styling() -> None:
    """Switching to PROD requires explicit confirmation and applies distinct PROD header CSS."""
    uat_profile = ProfileSpec(
        name="uat",
        base_url="https://uat.imednetapi.com",
        environment="UAT",
        auth_mode=AUTH_MODE_OIDC,
    )
    prod_profile = ProfileSpec(
        name="prod",
        base_url="https://api.imednet.com",
        environment="PROD",
        auth_mode=AUTH_MODE_API_KEY,
    )

    uat_sdk = _make_mock_sdk(
        base_url="https://uat.imednetapi.com",
        oidc_token="uat-tok",  # noqa: S106
        studies=[Study(study_key="UAT-1", study_name="UAT Study")],
    )
    prod_sdk = _make_mock_sdk(
        base_url="https://api.imednet.com",
        api_key="prod-key",  # pragma: allowlist secret
        security_key="prod-sec",  # pragma: allowlist secret
        studies=[Study(study_key="PROD-1", study_name="Prod Study")],
    )

    def _builder(
        profile: ProfileSpec,
        *,
        credential_source: Any = None,
        simulation_override: bool | None = None,
    ) -> MagicMock:
        del credential_source, simulation_override
        return prod_sdk if profile.name == "prod" else uat_sdk

    app = ImednetTuiApp(
        uat_sdk,
        profile=uat_profile,
        available_profiles=[uat_profile, prod_profile],
        sdk_builder=_builder,
    )

    async with app.run_test(size=(120, 32)) as pilot:
        await _settle(pilot)
        dashboard = app.screen
        assert isinstance(dashboard, DashboardScreen)
        assert app.has_class("env-uat")
        assert "[UAT]" in app.sub_title
        uat_header_bg = dashboard.query_one(Header).styles.background

        # Open profile switcher modal via 'p'
        await pilot.press("p")
        await pilot.pause()
        assert isinstance(app.screen, ProfileSwitcherModal)
        modal = app.screen

        # Select 'prod' (second item in list) -> triggers PROD confirmation prompt
        list_view = modal.query_one("#profile-list", ListView)
        list_view.index = 1
        await pilot.press("enter")
        await pilot.pause()
        assert modal.awaiting_prod_confirmation is True
        assert modal.pending_prod_profile == prod_profile
        assert app.sdk is uat_sdk  # Not rebound yet!

        # Pressing 'n' cancels confirmation without rebinding
        await pilot.press("n")
        await pilot.pause()
        assert modal.awaiting_prod_confirmation is False
        assert app.sdk is uat_sdk

        # Select 'prod' again and confirm with 'y' -> rebinds SDK and applies PROD warning CSS
        list_view.index = 1
        await pilot.press("enter")
        await pilot.pause()
        assert modal.awaiting_prod_confirmation is True
        await pilot.press("y")
        await _settle(pilot)

        assert isinstance(app.screen, DashboardScreen)
        assert app.sdk is prod_sdk
        assert app.has_class("env-prod")
        assert not app.has_class("env-uat")
        assert "[PROD]" in app.sub_title
        assert "prod" in app.sub_title
        assert "API Key" in app.sub_title
        prod_header_bg = dashboard.query_one(Header).styles.background
        assert prod_header_bg != uat_header_bg

        # High-contrast mode preserves distinct PROD warning styling (black on white)
        await pilot.press("h")
        await pilot.pause()
        assert app.has_class("high-contrast")
        assert app.has_class("env-prod")
        header = dashboard.query_one(Header)
        assert header.styles.background == Color(255, 255, 255)
        assert header.styles.color == Color(0, 0, 0)


@pytest.mark.asyncio
async def test_reload_credentials_recovers_expired_oidc_token_preserving_jobs_and_logs() -> None:
    """Reload credentials reads fresh CredentialSource token and preserves jobs and logs."""
    uat_profile = ProfileSpec(
        name="uat",
        base_url="https://uat.imednetapi.com",
        environment="UAT",
        auth_mode=AUTH_MODE_OIDC,
    )
    cred_store = MemoryCredentialStore(Credentials(oidc_token="expired-token"))

    expired_sdk = _make_mock_sdk(
        base_url="https://uat.imednetapi.com",
        oidc_token="expired-token",  # noqa: S106
        studies=[Study(study_key="UAT-1", study_name="UAT Study")],
        jobs={("UAT-1", "BATCH-OIDC-1"): UnauthorizedError("401 token expired")},
    )
    fresh_sdk = _make_mock_sdk(
        base_url="https://uat.imednetapi.com",
        oidc_token="fresh-token",  # noqa: S106
        studies=[Study(study_key="UAT-1", study_name="UAT Study")],
        jobs={
            ("UAT-1", "BATCH-OIDC-1"): JobStatus(
                job_id="job-1",
                batch_id="BATCH-OIDC-1",
                state=JobState.COMPLETED,
                progress=5,
                total=5,
                failed=0,
            )
        },
    )

    seen_tokens: list[str | None] = []

    def _builder(
        profile: ProfileSpec,
        *,
        credential_source: Any = None,
        simulation_override: bool | None = None,
    ) -> MagicMock:
        del profile, simulation_override
        snap = credential_source.get_credentials() if credential_source else None
        token = snap.oidc_token if snap else None
        seen_tokens.append(token)
        return fresh_sdk if token == "fresh-token" else expired_sdk

    app = ImednetTuiApp(
        expired_sdk,
        profile=uat_profile,
        study_key="UAT-1",
        batch_ids=["BATCH-OIDC-1"],
        credential_source=cred_store,
        sdk_builder=_builder,
        owns_sdk=True,
    )

    async with app.run_test(size=(120, 32)) as pilot:
        await _settle(pilot)
        dashboard = app.screen
        assert isinstance(dashboard, DashboardScreen)
        dashboard.log_viewer.write_line("Pre-reload audit entry")
        pre_log_count = len(dashboard.get_searchable_logs())

        # Operator refreshes token in CredentialSource and invokes reload credentials
        cred_store.set_credentials(Credentials(oidc_token="fresh-token"))
        await pilot.press("p")
        await pilot.pause()
        assert isinstance(app.screen, ProfileSwitcherModal)
        app.screen.query_one("#btn-reload-creds", Button).press()
        await _settle(pilot)

        assert seen_tokens == ["fresh-token"]
        assert app.sdk is fresh_sdk
        expired_sdk.close.assert_called_once()
        job_monitor = dashboard.query_one(JobMonitor)
        assert job_monitor.tracked_job_ids == ["BATCH-OIDC-1"]
        assert dashboard.selected_study_key == "UAT-1"
        assert len(dashboard.get_searchable_logs()) >= pre_log_count
        assert any(
            "Pre-reload audit entry" in line for _, _, line in dashboard.get_searchable_logs()
        )


@pytest.mark.asyncio
async def test_command_palette_exposes_profile_simulation_and_reload_commands() -> None:
    """ImednetGlobalSearchProvider.discover lists profile, simulation, and reload commands."""
    uat_profile = ProfileSpec(
        name="uat",
        base_url="https://uat.imednetapi.com",
        environment="UAT",
        auth_mode=AUTH_MODE_OIDC,
    )
    uat_sdk = _make_mock_sdk(
        base_url="https://uat.imednetapi.com",
        oidc_token="tok",  # noqa: S106
        studies=[Study(study_key="UAT-1", study_name="UAT Study")],
    )
    app = ImednetTuiApp(uat_sdk, profile=uat_profile)

    async with app.run_test(size=(120, 32)) as pilot:
        await _settle(pilot)
        await pilot.press("ctrl+p")
        await pilot.pause()
        cmd_list = app.screen.query_one(CommandList)
        prompts = [
            str(cmd_list.get_option_at_index(i).prompt) for i in range(cmd_list.option_count)
        ]
        assert any("Switch Profile" in p for p in prompts)
        assert any("Toggle Simulation Mode" in p for p in prompts)
        assert any("Reload Credentials" in p for p in prompts)

        # Typing "reload" filters to Reload Credentials command
        inp = app.screen.query_one(CommandInput)
        inp.value = "reload"
        await pilot.pause()
        await pilot.pause()
        filtered = [
            str(cmd_list.get_option_at_index(i).prompt) for i in range(cmd_list.option_count)
        ]
        assert any("Reload Credentials" in p for p in filtered)


@pytest.mark.asyncio
async def test_header_updates_study_key_truncates_hostname_at_80_cols_and_persists_session(
    tmp_path: Path,
) -> None:
    """Active study selection updates header, drops hostname at 80 cols, and persists to disk."""
    session_store = SessionStateStore(tmp_path / "session.json")
    prod_profile = ProfileSpec(
        name="prod",
        base_url="https://very-long-production-hostname.imednetapi.com",
        environment="PROD",
        auth_mode=AUTH_MODE_API_KEY,
    )
    sdk = _make_mock_sdk(
        base_url="https://very-long-production-hostname.imednetapi.com",
        api_key="k",  # pragma: allowlist secret
        security_key="s",  # pragma: allowlist secret
        studies=[
            Study(study_key="STUDY-ONC-2026", study_name="Oncology Phase III"),
        ],
    )

    app = ImednetTuiApp(
        sdk,
        profile=prod_profile,
        session_store=session_store,
    )
    async with app.run_test(size=(80, 24)) as pilot:
        await _settle(pilot)
        dashboard = app.screen
        assert isinstance(dashboard, DashboardScreen)

        # Select the study -> header updates immediately and persists to session_store
        dashboard.select_study_from_search("STUDY-ONC-2026", "Oncology Phase III")
        await _settle(pilot)

        assert "[PROD]" in app.sub_title
        assert "STUDY-ONC-2026" in app.sub_title
        # Hostname is omitted on 80-column terminals so tier badge and study_key fit cleanly
        assert "very-long-production-hostname" not in app.sub_title
        assert session_store.resolve_study_key("prod") == "STUDY-ONC-2026"

        # Verify confirmation message widget exists when modal opens at 80x24
        await pilot.press("p")
        await pilot.pause()
        assert isinstance(app.screen, ProfileSwitcherModal)
        assert app.screen.query_one("#profile-modal-title", Static) is not None


@pytest.mark.asyncio
async def test_profile_switcher_modal_lists_config_toml_profiles_and_empty_prompt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ProfileSwitcherModal lists config.toml profiles and prompts imednet profile add when empty."""
    from imednet.profiles import CONFIG_FILE_ENV, ProfileConfig, upsert_profile

    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))

    # 1. Empty modal instructs user to run `imednet profile add` (config.toml)
    empty_modal = ProfileSwitcherModal(
        [],
        active_profile_name="default",
        active_tier="SIM",
        simulation_active=True,
    )
    sim_sdk = _make_mock_sdk(
        base_url="https://simulation.local",
        simulation_mode=True,
        studies=[Study(study_key="DEMO-STUDY", study_name="Demo Study")],
    )
    empty_app = ImednetTuiApp(sim_sdk)
    async with empty_app.run_test(size=(100, 28)) as pilot:
        await _settle(pilot)
        empty_app.push_screen(empty_modal)
        await pilot.pause()
        notice = str(empty_modal.query_one("#profile-empty-notice", Static).render())
        assert "imednet profile add" in notice
        assert "config.toml" in notice

    # 2. Switcher collects profiles written to config.toml
    upsert_profile(
        ProfileConfig(
            name="demo",
            simulation_mode=True,
            study_key="DEMO-STUDY",
        ),
        activate=True,
        path=cfg_path,
    )
    upsert_profile(
        ProfileConfig(
            name="prod",
            base_url="https://edc.prod.imednetapi.com",
            environment="PROD",
            auth_mode="api_key",
            study_key="PROD-STUDY",
        ),
        path=cfg_path,
    )

    app = ImednetTuiApp(sim_sdk)
    async with app.run_test(size=(100, 28)) as pilot:
        await _settle(pilot)
        await pilot.press("p")
        await pilot.pause()
        assert isinstance(app.screen, ProfileSwitcherModal)
        modal = app.screen
        names = [prof.name for prof in modal._item_profiles.values()]
        assert "demo" in names
        assert "prod" in names
        tiers = {prof.name: prof.resolved_tier for prof in modal._item_profiles.values()}
        assert tiers["demo"] == "SIM"
        assert tiers["prod"] == "PROD"


@pytest.mark.asyncio
async def test_rebind_sdk_prefers_config_toml_study_over_session_state(tmp_path: Path) -> None:
    """Switching to a config.toml profile prefers its study_key over stale session.json study."""
    session_store = SessionStateStore(tmp_path / "session.json")
    session_store.record_active_study("demo", "STALE-STUDY")
    session_store.record_batches("demo", "DEMO-STUDY", ["BATCH-99"])

    cfg_path = tmp_path / "config.toml"
    demo_profile = ProfileSpec(
        name="demo",
        simulation=True,
        default_study="DEMO-STUDY",
        config_source_path=cfg_path,
    )
    initial_sdk = _make_mock_sdk(
        base_url="https://uat.imednetapi.com",
        studies=[Study(study_key="UAT-1", study_name="UAT Study")],
    )
    demo_sdk = _make_mock_sdk(
        base_url="https://simulation.local",
        simulation_mode=True,
        studies=[Study(study_key="DEMO-STUDY", study_name="Demo Study")],
    )

    app = ImednetTuiApp(initial_sdk, session_store=session_store)
    async with app.run_test(size=(100, 28)) as pilot:
        await _settle(pilot)
        dashboard = app.screen
        assert isinstance(dashboard, DashboardScreen)

        app.rebind_sdk(demo_sdk, profile=demo_profile, preserve_state=False)
        await _settle(pilot)

        assert dashboard.selected_study_key == "DEMO-STUDY"
        assert dashboard.query_one(JobMonitor).tracked_job_ids == ["BATCH-99"]


@pytest.mark.asyncio
async def test_command_palette_blocked_over_profile_switcher_modal_and_prod_confirmation() -> None:
    """`ctrl+p` never stacks over ProfileSwitcherModal and preserves PROD y/n confirmation."""
    uat_profile = ProfileSpec(
        name="uat",
        base_url="https://uat.imednetapi.com",
        environment="UAT",
        auth_mode=AUTH_MODE_OIDC,
    )
    prod_profile = ProfileSpec(
        name="prod",
        base_url="https://api.imednet.com",
        environment="PROD",
        auth_mode=AUTH_MODE_API_KEY,
    )

    uat_sdk = _make_mock_sdk(
        base_url="https://uat.imednetapi.com",
        oidc_token="uat-tok",  # noqa: S106
        studies=[Study(study_key="UAT-1", study_name="UAT Study")],
    )
    prod_sdk = _make_mock_sdk(
        base_url="https://api.imednet.com",
        api_key="prod-key",  # pragma: allowlist secret
        security_key="prod-sec",  # pragma: allowlist secret
        studies=[Study(study_key="PROD-1", study_name="Prod Study")],
    )

    def _builder(
        profile: ProfileSpec,
        *,
        credential_source: Any = None,
        simulation_override: bool | None = None,
    ) -> MagicMock:
        del credential_source, simulation_override
        return prod_sdk if profile.name == "prod" else uat_sdk

    app = ImednetTuiApp(
        uat_sdk,
        profile=uat_profile,
        available_profiles=[uat_profile, prod_profile],
        sdk_builder=_builder,
    )

    async with app.run_test(size=(120, 32)) as pilot:
        await _settle(pilot)
        await pilot.press("p")
        await pilot.pause()
        assert isinstance(app.screen, ProfileSwitcherModal)
        modal = app.screen

        # ctrl+p is blocked while ProfileSwitcherModal is open
        assert app.check_action("command_palette", ()) is False
        await pilot.press("ctrl+p")
        await pilot.pause()
        assert app.screen is modal

        # Trigger PROD confirmation prompt and verify ctrl+p remains blocked
        list_view = modal.query_one("#profile-list", ListView)
        list_view.index = 1
        await pilot.press("enter")
        await pilot.pause()
        assert modal.awaiting_prod_confirmation is True

        assert app.check_action("command_palette", ()) is False
        await pilot.press("ctrl+p")
        await pilot.pause()
        assert app.screen is modal
        assert modal.awaiting_prod_confirmation is True

        # Direct invocation is also guarded
        app.action_command_palette()
        await pilot.pause()
        assert app.screen is modal
        assert modal.awaiting_prod_confirmation is True

        # 'n' still cancels confirmation cleanly
        await pilot.press("n")
        await pilot.pause()
        assert app.screen is modal
        assert modal.awaiting_prod_confirmation is False
        assert app.sdk is uat_sdk

        # Re-enter PROD confirmation, press ctrl+p, then confirm with 'y'
        list_view.index = 1
        await pilot.press("enter")
        await pilot.pause()
        assert modal.awaiting_prod_confirmation is True
        await pilot.press("ctrl+p")
        await pilot.pause()
        assert app.screen is modal
        assert modal.awaiting_prod_confirmation is True

        await pilot.press("y")
        await _settle(pilot)
        assert isinstance(app.screen, DashboardScreen)
        assert app.sdk is prod_sdk


@pytest.mark.asyncio
async def test_tui_initializes_active_profile_and_default_study_from_sdk() -> None:
    """ImednetTuiApp initializes active_profile from sdk.profile when no explicit profile is given."""
    sdk = _make_mock_sdk(
        base_url="https://uat.imednetapi.com",
        oidc_token="uat-tok",  # noqa: S106
        studies=[Study(study_key="STUDY-UAT-1", study_name="UAT Study")],
    )
    sdk.profile = "uat"
    sdk.default_study_key = "STUDY-UAT-1"

    app = ImednetTuiApp(sdk)
    assert app.active_profile.name == "uat"
    assert app.active_profile_name == "uat"
    assert app.active_profile.default_study == "STUDY-UAT-1"


@pytest.mark.asyncio
async def test_tui_reload_simulation_toggle_and_profile_switch_with_credential_store_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reload, simulation toggle, and profile switching succeed when creds exist only in v2 vault."""
    from cryptography.fernet import Fernet

    from imednet.auth.stores import EncryptedFileCredentialStore
    from imednet.profiles import CONFIG_FILE_ENV, ProfileConfig, upsert_profile
    from imednet.spi.cli import PROFILES_FILE_ENV, build_profile_sdk, load_profile_registry

    cfg_path = tmp_path / "config.toml"
    vault_path = tmp_path / "tui_vault.enc"
    fernet_key = Fernet.generate_key().decode("ascii")

    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv(PROFILES_FILE_ENV, str(tmp_path / "missing-profiles.toml"))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(vault_path))
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)
    for var in ("IMEDNET_API_KEY", "IMEDNET_SECURITY_KEY", "IMEDNET_OIDC_TOKEN"):
        monkeypatch.delenv(var, raising=False)

    uat_store = EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="uat")
    uat_store.set_credentials(
        Credentials(
            api_key="tui-uat-api-v1",  # pragma: allowlist secret
            security_key="tui-uat-sec-v1",  # pragma: allowlist secret
        )
    )
    staging_store = EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="staging")
    staging_store.set_credentials(
        Credentials(oidc_token="tui-staging-oidc-v1")  # pragma: allowlist secret
    )

    upsert_profile(
        ProfileConfig(
            name="uat",
            base_url="https://uat.imednetapi.com",
            environment="UAT",
            study_key="UAT-STUDY-01",
        ),
        activate=True,
        path=cfg_path,
    )
    upsert_profile(
        ProfileConfig(
            name="staging",
            base_url="https://staging.imednetapi.com",
            environment="STAGING",
            auth_mode="oidc",
            study_key="STAGING-STUDY-02",
        ),
        path=cfg_path,
    )

    registry = load_profile_registry()
    uat_profile = registry.get("uat")
    staging_profile = registry.get("staging")
    assert uat_profile is not None and staging_profile is not None

    def _real_config_builder(
        profile: ProfileSpec,
        *,
        credential_source: Any = None,
        simulation_override: bool | None = None,
    ) -> MagicMock:
        # Exercise the real build_profile_sdk + resolve_profile_config + CredentialStore pipeline
        with build_profile_sdk(
            profile,
            credential_source=credential_source,
            simulation_override=simulation_override,
        ) as real_sdk:
            cfg = real_sdk.config
        mock_sdk = _make_mock_sdk(
            base_url=cfg.base_url or "https://simulation.local",
            api_key=cfg.api_key,
            security_key=cfg.security_key,
            oidc_token=cfg.oidc_token,
            simulation_mode=cfg.simulation_mode,
            studies=[
                Study(
                    study_key=cfg.default_study_key or "SIM-STUDY",
                    study_name="Test Study",
                )
            ],
        )
        mock_sdk.config = cfg
        mock_sdk.profile = cfg.profile
        mock_sdk.default_study_key = cfg.default_study_key
        return mock_sdk

    initial_sdk = _real_config_builder(uat_profile)
    assert initial_sdk.config.api_key == "tui-uat-api-v1"  # pragma: allowlist secret
    assert initial_sdk.config.profile == "uat"
    assert initial_sdk.config.default_study_key == "UAT-STUDY-01"

    app = ImednetTuiApp(
        initial_sdk,
        profile=uat_profile,
        available_profiles=[uat_profile, staging_profile],
        study_key="UAT-STUDY-01",
        batch_ids=["BATCH-VAULT-1"],
        sdk_builder=_real_config_builder,
        owns_sdk=True,
    )

    async with app.run_test(size=(120, 32)) as pilot:
        await _settle(pilot)
        dashboard = app.screen
        assert isinstance(dashboard, DashboardScreen)

        # 1. Rotate credentials in v2 vault and invoke action_reload_credentials()
        uat_store.set_credentials(
            Credentials(
                api_key="tui-uat-api-v2",  # pragma: allowlist secret
                security_key="tui-uat-sec-v2",  # pragma: allowlist secret
            )
        )
        app.action_reload_credentials()
        await _settle(pilot)

        assert app.sdk.config.api_key == "tui-uat-api-v2"  # pragma: allowlist secret
        assert app.sdk.config.security_key == "tui-uat-sec-v2"  # pragma: allowlist secret
        assert app.sdk.config.profile == "uat"
        assert app.sdk.config.default_study_key == "UAT-STUDY-01"
        assert dashboard.query_one(JobMonitor).tracked_job_ids == ["BATCH-VAULT-1"]

        # 2. Toggle simulation ON and back OFF -> resolves uat from v2 vault with metadata intact
        app.action_toggle_simulation()
        await _settle(pilot)
        assert app.sdk.config.simulation_mode is True
        assert app.sdk.config.profile == "simulation"

        app.action_toggle_simulation()
        await _settle(pilot)
        assert app.sdk.config.simulation_mode is False
        assert app.sdk.config.api_key == "tui-uat-api-v2"  # pragma: allowlist secret
        assert app.sdk.config.profile == "uat"
        assert app.sdk.config.default_study_key == "UAT-STUDY-01"
        assert app.active_profile.config_source_path == cfg_path

        # 3. Switch to 'staging' profile -> resolves staging OIDC token from v2 vault
        app._apply_profile_switch(staging_profile, preserve_state=False)
        await _settle(pilot)
        assert app.sdk.config.oidc_token == "tui-staging-oidc-v1"  # noqa: S105
        assert app.sdk.config.api_key is None
        assert app.sdk.config.profile == "staging"
        assert app.sdk.config.default_study_key == "STAGING-STUDY-02"
        assert dashboard.selected_study_key == "STAGING-STUDY-02"


@pytest.mark.asyncio
async def test_tui_vault_named_profiles_ignore_cwd_dotenv_and_preserve_oidc_leeway(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TUI launch, reload, simulation toggle, and profile switch ignore CWD .env and keep oidc_leeway."""
    from cryptography.fernet import Fernet

    from imednet.auth.stores import EncryptedFileCredentialStore
    from imednet.profiles import CONFIG_FILE_ENV, ProfileConfig, upsert_profile
    from imednet.spi.cli import PROFILES_FILE_ENV, build_profile_sdk, load_profile_registry

    (tmp_path / ".env").write_text(
        "IMEDNET_API_KEY=cwd-api-override\n"  # pragma: allowlist secret
        "IMEDNET_SECURITY_KEY=cwd-sec-override\n"  # pragma: allowlist secret
        "IMEDNET_OIDC_TOKEN=cwd-oidc-override\n"  # pragma: allowlist secret
        "IMEDNET_BASE_URL=https://cwd.example.com\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    cfg_path = tmp_path / "config.toml"
    vault_path = tmp_path / "tui_cwd_vault.enc"
    fernet_key = Fernet.generate_key().decode("ascii")

    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv(PROFILES_FILE_ENV, str(tmp_path / "missing-profiles.toml"))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(vault_path))
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)
    for var in (
        "IMEDNET_API_KEY",
        "IMEDNET_SECURITY_KEY",
        "IMEDNET_OIDC_TOKEN",
        "IMEDNET_BASE_URL",
    ):
        monkeypatch.delenv(var, raising=False)

    uat_store = EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="uat")
    uat_store.set_credentials(
        Credentials(oidc_token="vault-uat-oidc-v1")  # pragma: allowlist secret
    )
    prod_store = EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="prod")
    prod_store.set_credentials(
        Credentials(
            api_key="vault-prod-api",  # pragma: allowlist secret
            security_key="vault-prod-sec",  # pragma: allowlist secret
        )
    )

    upsert_profile(
        ProfileConfig(
            name="uat",
            base_url="https://uat.imednetapi.com",
            environment="UAT",
            auth_mode="oidc",
            study_key="UAT-STUDY-01",
            oidc_leeway=30.0,
        ),
        activate=True,
        path=cfg_path,
    )
    upsert_profile(
        ProfileConfig(
            name="prod",
            environment="PROD",
            study_key="PROD-STUDY-01",
            oidc_leeway=45.0,
        ),
        path=cfg_path,
    )

    registry = load_profile_registry()
    uat_profile = registry.get("uat")
    prod_profile = registry.get("prod")
    assert uat_profile is not None and prod_profile is not None

    def _real_config_builder(
        profile: ProfileSpec,
        *,
        credential_source: Any = None,
        simulation_override: bool | None = None,
    ) -> MagicMock:
        with build_profile_sdk(
            profile,
            credential_source=credential_source,
            simulation_override=simulation_override,
        ) as real_sdk:
            cfg = real_sdk.config
        mock_sdk = _make_mock_sdk(
            base_url=cfg.base_url or "https://simulation.local",
            api_key=cfg.api_key,
            security_key=cfg.security_key,
            oidc_token=cfg.oidc_token,
            simulation_mode=cfg.simulation_mode,
            studies=[
                Study(
                    study_key=cfg.default_study_key or "SIM-STUDY",
                    study_name="Test Study",
                )
            ],
        )
        mock_sdk.config = cfg
        mock_sdk.profile = cfg.profile
        mock_sdk.default_study_key = cfg.default_study_key
        return mock_sdk

    initial_sdk = _real_config_builder(uat_profile)
    assert initial_sdk.config.oidc_token == "vault-uat-oidc-v1"  # noqa: S105
    assert initial_sdk.config.base_url == "https://uat.imednetapi.com"
    assert initial_sdk.config.oidc_verification is not None
    assert initial_sdk.config.oidc_verification.leeway == 30.0

    app = ImednetTuiApp(
        initial_sdk,
        profile=uat_profile,
        available_profiles=[uat_profile, prod_profile],
        study_key="UAT-STUDY-01",
        sdk_builder=_real_config_builder,
        owns_sdk=True,
    )

    async with app.run_test(size=(120, 32)) as pilot:
        await _settle(pilot)

        # 1. Reload credentials ignores CWD .env and preserves oidc_leeway
        uat_store.set_credentials(
            Credentials(oidc_token="vault-uat-oidc-v2")  # pragma: allowlist secret
        )
        app.action_reload_credentials()
        await _settle(pilot)
        assert app.sdk.config.oidc_token == "vault-uat-oidc-v2"  # noqa: S105
        assert app.sdk.config.base_url == "https://uat.imednetapi.com"
        assert app.sdk.config.oidc_verification is not None
        assert app.sdk.config.oidc_verification.leeway == 30.0

        # 2. Simulation toggle on/off returns to vault-backed UAT profile without CWD .env leakage
        app.action_toggle_simulation()
        await _settle(pilot)
        assert app.sdk.config.simulation_mode is True

        app.action_toggle_simulation()
        await _settle(pilot)
        assert app.sdk.config.simulation_mode is False
        assert app.sdk.config.oidc_token == "vault-uat-oidc-v2"  # noqa: S105
        assert app.sdk.config.base_url == "https://uat.imednetapi.com"
        assert app.sdk.config.oidc_verification is not None
        assert app.sdk.config.oidc_verification.leeway == 30.0

        # 3. Profile switch to 'prod' uses vault credentials, base_url=None, and oidc_leeway=45.0
        app._apply_profile_switch(prod_profile, preserve_state=False)
        await _settle(pilot)
        assert app.sdk.config.api_key == "vault-prod-api"  # pragma: allowlist secret
        assert app.sdk.config.security_key == "vault-prod-sec"  # pragma: allowlist secret
        assert app.sdk.config.base_url is None
        assert app.sdk.config.oidc_verification is not None
        assert app.sdk.config.oidc_verification.leeway == 45.0


@pytest.mark.asyncio
async def test_tui_modal_vault_unlock_worker_retry_cancel_reuse_prod_confirm_and_clear(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Modal vault unlock offloads to worker thread, retries on error, reuses key, and clears on lock/exit."""
    import threading

    from textual.widgets import Input

    from imednet.auth import stores as stores_mod
    from imednet.auth.stores import (
        CREDENTIAL_BACKEND_ENV,
        VAULT_KEY_ENV,
        VAULT_PASSPHRASE_ENV,
        VAULT_PATH_ENV,
        EncryptedFileCredentialStore,
    )
    from imednet.profiles import CONFIG_FILE_ENV, ProfileConfig, upsert_profile
    from imednet.spi.cli import (
        PROFILES_FILE_ENV,
        VaultUnlockSession,
        build_profile_sdk,
        load_profile_registry,
    )
    from imednet_tui.app import VaultUnlockModal

    vault_path = tmp_path / "credentials.enc"
    cfg_path = tmp_path / "config.toml"
    passphrase = "tui-modal-vault-passphrase"  # noqa: S105 # pragma: allowlist secret

    EncryptedFileCredentialStore(
        path=vault_path,
        passphrase=passphrase,
        profile="uat",
    ).set_credentials(
        Credentials(
            api_key="modal-uat-api",  # pragma: allowlist secret
            security_key="modal-uat-sec",  # pragma: allowlist secret
        )
    )
    EncryptedFileCredentialStore(
        path=vault_path,
        passphrase=passphrase,
        profile="prod",
    ).set_credentials(
        Credentials(
            oidc_token="modal-prod-oidc",  # noqa: S105 # pragma: allowlist secret
        )
    )

    upsert_profile(
        ProfileConfig(
            name="uat",
            base_url="https://uat.imednetapi.com",
            environment="UAT",
            auth_mode="api_key",
            study_key="UAT-STUDY-1",
        ),
        path=cfg_path,
    )
    upsert_profile(
        ProfileConfig(
            name="prod",
            base_url="https://api.imednet.com",
            environment="PROD",
            auth_mode="oidc",
            study_key="PROD-STUDY-1",
        ),
        path=cfg_path,
    )

    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv(PROFILES_FILE_ENV, str(tmp_path / "missing-profiles.toml"))
    monkeypatch.setenv(CREDENTIAL_BACKEND_ENV, "vault")
    monkeypatch.setenv(VAULT_PATH_ENV, str(vault_path))
    for var in (
        VAULT_PASSPHRASE_ENV,
        VAULT_KEY_ENV,
        "IMEDNET_API_KEY",
        "IMEDNET_SECURITY_KEY",
        "IMEDNET_OIDC_TOKEN",
    ):
        monkeypatch.delenv(var, raising=False)

    registry = load_profile_registry()
    uat_profile = registry.get("uat")
    prod_profile = registry.get("prod")
    assert uat_profile is not None and prod_profile is not None

    main_thread_id = threading.get_ident()
    builder_thread_ids: list[int] = []

    def _threaded_real_builder(
        profile: ProfileSpec,
        *,
        credential_source: Any = None,
        simulation_override: bool | None = None,
        unlock_session: VaultUnlockSession | None = None,
    ) -> MagicMock:
        builder_thread_ids.append(threading.get_ident())
        with build_profile_sdk(
            profile,
            credential_source=credential_source,
            simulation_override=simulation_override,
            unlock_session=unlock_session,
        ) as real_sdk:
            cfg = real_sdk.config
        mock_sdk = _make_mock_sdk(
            base_url=cfg.base_url or "https://simulation.local",
            api_key=cfg.api_key,
            security_key=cfg.security_key,
            oidc_token=cfg.oidc_token,
            simulation_mode=cfg.simulation_mode,
            studies=[Study(study_key=cfg.default_study_key or "SIM-1", study_name="Study")],
        )
        mock_sdk.config = cfg
        return mock_sdk

    sim_sdk = _make_mock_sdk(
        base_url="https://simulation.local",
        simulation_mode=True,
        studies=[Study(study_key="SIM-1", study_name="Sim Study")],
    )
    vault_session = VaultUnlockSession()
    app = ImednetTuiApp(
        sim_sdk,
        available_profiles=[uat_profile, prod_profile],
        sdk_builder=_threaded_real_builder,
        vault_session=vault_session,
        owns_sdk=True,
    )

    orig_derive = stores_mod._derive_fernet_key_from_passphrase
    derive_calls = 0

    def _counting_derive(*args: Any, **kwargs: Any) -> bytes:
        nonlocal derive_calls
        derive_calls += 1
        return orig_derive(*args, **kwargs)

    monkeypatch.setattr(stores_mod, "_derive_fernet_key_from_passphrase", _counting_derive)

    async with app.run_test(size=(120, 32)) as pilot:
        await _settle(pilot)

        # 1. Press 'p', select 'uat' -> locked vault opens VaultUnlockModal
        await pilot.press("p")
        await pilot.pause()
        assert isinstance(app.screen, ProfileSwitcherModal)
        list_view = app.screen.query_one("#profile-list", ListView)
        uat_idx = next(i for i, p in enumerate(app.screen._profiles) if p.name == "uat")
        list_view.index = uat_idx
        await pilot.press("enter")
        await _settle(pilot)

        assert isinstance(app.screen, VaultUnlockModal)
        secret_input = app.screen.query_one("#vault-secret-input", Input)
        assert secret_input.password is True

        # 2. Wrong passphrase preserves active simulation SDK and re-opens VaultUnlockModal for retry
        secret_input.value = "wrong-passphrase"  # pragma: allowlist secret
        await pilot.press("enter")
        await _settle(pilot)

        assert app.sdk is sim_sdk
        assert isinstance(app.screen, VaultUnlockModal)
        assert not vault_session.is_unlocked

        # 3. Escape cancels unlock cleanly and preserves simulation SDK
        await pilot.press("escape")
        await _settle(pilot)
        assert isinstance(app.screen, DashboardScreen)
        assert app.sdk is sim_sdk

        # 4. Select 'uat' again and enter valid passphrase -> unlocks off main thread and rebinds
        await pilot.press("p")
        await pilot.pause()
        assert isinstance(app.screen, ProfileSwitcherModal)
        app.screen.query_one("#profile-list", ListView).index = uat_idx
        await pilot.press("enter")
        await _settle(pilot)
        assert isinstance(app.screen, VaultUnlockModal)
        app.screen.query_one("#vault-secret-input", Input).value = passphrase
        await pilot.press("enter")
        await _settle(pilot)

        assert isinstance(app.screen, DashboardScreen)
        assert app.sdk.config.api_key == "modal-uat-api"  # pragma: allowlist secret
        assert app.sdk.config.security_key == "modal-uat-sec"  # pragma: allowlist secret
        assert vault_session.is_unlocked is True
        assert any(tid != main_thread_id for tid in builder_thread_ids)
        derive_calls_after_first_unlock = derive_calls

        # 5. Switch to 'prod' in same vault -> PROD confirmation FIRST, then reuses cached key (0 PBKDF2!)
        await pilot.press("p")
        await pilot.pause()
        assert isinstance(app.screen, ProfileSwitcherModal)
        # Lock Vault button is visible while unlocked
        assert app.screen.query_one("#btn-lock-vault", Button) is not None
        prod_idx = next(i for i, p in enumerate(app.screen._profiles) if p.name == "prod")
        app.screen.query_one("#profile-list", ListView).index = prod_idx
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, ProfileSwitcherModal)
        assert app.screen.awaiting_prod_confirmation is True

        await pilot.press("y")
        await _settle(pilot)
        assert isinstance(app.screen, DashboardScreen)
        assert app.sdk.config.oidc_token == "modal-prod-oidc"  # noqa: S105
        assert derive_calls == derive_calls_after_first_unlock

        # 6. Lock Vault action clears cached keys from memory
        await pilot.press("p")
        await pilot.pause()
        assert isinstance(app.screen, ProfileSwitcherModal)
        app.screen.query_one("#btn-lock-vault", Button).press()
        await _settle(pilot)
        assert vault_session.is_unlocked is False

        # Re-populate session to verify on_unmount clears it on TUI exit
        vault_session.unlock_vault(vault_path, passphrase=passphrase)
        assert vault_session.is_unlocked is True

    # Exiting TUI clears in-memory vault session
    assert vault_session.is_unlocked is False


@pytest.mark.asyncio
async def test_tui_switcher_refreshes_edited_config_toml_profile_specs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Editing a profile in config.toml while TUI is running updates ProfileSwitcherModal immediately."""
    from imednet.profiles import CONFIG_FILE_ENV, ProfileConfig, upsert_profile
    from imednet.spi.cli import PROFILES_FILE_ENV, load_profile_registry

    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv(PROFILES_FILE_ENV, str(tmp_path / "missing-profiles.toml"))

    upsert_profile(
        ProfileConfig(
            name="uat",
            base_url="https://uat-old.imednetapi.com",
            environment="UAT",
            study_key="OLD-STUDY",
            simulation_mode=True,
        ),
        path=cfg_path,
    )
    initial_registry = load_profile_registry()
    stale_uat = initial_registry.get("uat")
    assert stale_uat is not None
    assert stale_uat.base_url == "https://uat-old.imednetapi.com"
    assert stale_uat.default_study == "OLD-STUDY"

    sim_sdk = _make_mock_sdk(
        base_url="https://simulation.local",
        simulation_mode=True,
        studies=[Study(study_key="OLD-STUDY", study_name="Old")],
    )
    app = ImednetTuiApp(
        sim_sdk,
        profile=stale_uat,
        available_profiles=[stale_uat],
    )

    async with app.run_test(size=(120, 32)) as pilot:
        await _settle(pilot)

        # Edit config.toml while TUI is running
        upsert_profile(
            ProfileConfig(
                name="uat",
                base_url="https://uat-updated.imednetapi.com",
                environment="UAT",
                study_key="NEW-STUDY",
                simulation_mode=False,
            ),
            path=cfg_path,
        )

        refreshed = {spec.name: spec for spec in app._collect_switcher_profiles()}
        assert refreshed["uat"].base_url == "https://uat-updated.imednetapi.com"
        assert refreshed["uat"].default_study == "NEW-STUDY"
        assert refreshed["uat"].simulation is False

        await pilot.press("p")
        await pilot.pause()
        assert isinstance(app.screen, ProfileSwitcherModal)
        modal_uat = next(p for p in app.screen._profiles if p.name == "uat")
        assert modal_uat.base_url == "https://uat-updated.imednetapi.com"
        assert modal_uat.default_study == "NEW-STUDY"
