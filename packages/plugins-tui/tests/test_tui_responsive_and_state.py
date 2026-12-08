"""Tests for TUI responsive CSS reflow, theme-aware focus, and state coordination."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from textual.containers import Container
from textual.widgets import Input, Static

from imednet.models.jobs import JobState, JobStatus
from imednet.models.studies import Study
from imednet.spi.facade import AsyncImednetFacade
from imednet_tui.app import (
    DashboardScreen,
    ImednetTuiApp,
    JobDetailPanel,
    JobMonitor,
    JobTable,
    SiteList,
    StudyList,
    SubjectTable,
)


@pytest.mark.asyncio
async def test_compact_100x24_site_list_width_and_unclipped_filter_chrome(
    settle_pilot: Callable[[Any], Awaitable[None]],
) -> None:
    """At 100x24, compact activates, #site_list is >= 44 cols wide, and active filter chrome fits."""
    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    sdk.get_studies = AsyncMock(
        return_value=[MagicMock(study_key="STUDY-100", study_name="Compact 100 Trial")]
    )
    sdk.get_sites = AsyncMock(
        return_value=[MagicMock(site_id="SITE-404", site_name="North Regional Clinic")]
    )
    sdk.get_subjects = AsyncMock(
        return_value=[
            MagicMock(
                subject_id="SUBJ-100",
                site_id="SITE-404",
                subject_status="Enrolled",
                date_created="2026-04-01T08:00:00Z",
            )
        ]
    )

    app = ImednetTuiApp(sdk, study_key="STUDY-100")
    async with app.run_test(size=(100, 24)) as pilot:
        await settle_pilot(pilot)
        assert isinstance(app.screen, DashboardScreen)
        dashboard = app.screen
        assert "compact" in dashboard.classes

        site_list = dashboard.query_one("#site_list", SiteList)
        sites_box = dashboard.query_one("#sites-box", Container)
        subjects_box = dashboard.query_one("#subjects-box", Container)
        subject_table = dashboard.query_one(SubjectTable)

        assert site_list.region.width >= 44
        assert subject_table.content_region.width >= 53

        site_list.post_message(SiteList.SiteSelected("SITE-404", "North Regional Clinic"))
        await settle_pilot(pilot)

        sites_title = str(sites_box.border_title)
        sites_subtitle = str(sites_box.border_subtitle)
        subjects_title = str(subjects_box.border_title)
        subjects_subtitle = str(subjects_box.border_subtitle)

        assert "SITE-404" in sites_title
        assert "Press Esc to clear filter" in sites_subtitle
        assert len(sites_title) <= sites_box.content_region.width
        assert len(sites_subtitle) <= sites_box.content_region.width
        assert len(subjects_title) <= subjects_box.content_region.width
        assert len(subjects_subtitle) <= subjects_box.content_region.width


@pytest.mark.asyncio
@pytest.mark.parametrize("viewport", [(80, 24), (60, 20)])
async def test_compact_job_split_pane_vertical_and_unclipped_job_table(
    viewport: tuple[int, int],
    settle_pilot: Callable[[Any], Awaitable[None]],
) -> None:
    """At 80x24 and 60x20, #job_split_pane stacks vertically and #job_detail_panel uses border-top."""
    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    sdk.get_studies = AsyncMock(
        return_value=[Study(study_key="STUDY-SPLIT", study_name="Split Study")]
    )
    sdk.get_sites = AsyncMock(return_value=[])
    sdk.get_subjects = AsyncMock(return_value=[])
    sdk.get_job = AsyncMock(
        return_value=JobStatus(
            job_id="J-SPLIT-1",
            batch_id="BATCH-SPLIT-1",
            state=JobState.COMPLETED,
            progress=100,
            total_records=10,
            failed_records=0,
            date_created="2026-04-01T09:00:00Z",
        )
    )

    app = ImednetTuiApp(sdk, study_key="STUDY-SPLIT", batch_ids=["BATCH-SPLIT-1"])
    async with app.run_test(size=viewport) as pilot:
        await settle_pilot(pilot)
        assert isinstance(app.screen, DashboardScreen)
        dashboard = app.screen
        assert "compact" in dashboard.classes

        split_pane = dashboard.query_one("#job_split_pane", Container)
        job_table = dashboard.query_one("#job_table", JobTable)
        detail_panel = dashboard.query_one("#job_detail_panel", JobDetailPanel)

        job_table.focus()
        job_table.move_cursor(row=0)
        await pilot.pause()
        await pilot.press("enter")
        await settle_pilot(pilot)

        assert split_pane.styles.layout is not None
        assert split_pane.styles.layout.name == "vertical"
        assert detail_panel.has_class("visible")
        assert detail_panel.styles.border.left[0] in ("", "none")
        assert detail_panel.styles.border.top[0] == "solid"
        assert job_table.region.width == split_pane.content_region.width
        if viewport == (80, 24):
            assert job_table.content_region.width >= job_table.virtual_size.width

        # Verify high-contrast compact mode also switches border from left to top
        await pilot.press("h")
        await settle_pilot(pilot)
        assert detail_panel.styles.border.left[0] in ("", "none")
        assert detail_panel.styles.border.top[0] == "heavy"

        detail_panel.focus()
        await pilot.pause()
        assert detail_panel.styles.border.left[0] in ("", "none")
        assert detail_panel.styles.border.top[0] == "double"


@pytest.mark.asyncio
async def test_long_sdk_error_placeholder_expands_and_scrolls_vertically(
    settle_pilot: Callable[[Any], Awaitable[None]],
) -> None:
    """A 191-character SDK error in .pane-placeholder.error is not capped at 3 lines and scrolls."""
    long_error = (
        "Gateway timeout while contacting iMednet API endpoint /api/v1/edc/studies "
        "after automatic retry attempts exhausted; verify network connectivity, "
        "TLS proxy configurations, and API credentials."
    )
    assert len(long_error) == 191

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    sdk.get_studies = AsyncMock(side_effect=RuntimeError(long_error))

    app = ImednetTuiApp(sdk)
    async with app.run_test(size=(80, 24)) as pilot:
        await settle_pilot(pilot)
        assert isinstance(app.screen, DashboardScreen)
        studies_box = app.screen.query_one("#studies-box", Container)
        studies_ph = app.screen.query_one("#studies-placeholder", Static)

        assert "visible" in studies_ph.classes
        assert "error" in studies_ph.classes
        assert studies_ph.styles.overflow_y == "auto"
        assert studies_ph.styles.max_height is None
        assert long_error in str(studies_ph.render())
        assert studies_ph.virtual_size.height > 3
        assert studies_box.max_scroll_y > 0


@pytest.mark.asyncio
async def test_pane_focus_within_border_transitions_across_dark_light_and_high_contrast(
    settle_pilot: Callable[[Any], Awaitable[None]],
) -> None:
    """Focusing #study_list, #site_list, or #subject_table updates parent border in all themes."""
    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    sdk.get_studies = AsyncMock(
        return_value=[MagicMock(study_key="STUDY-FOCUS", study_name="Focus Trial")]
    )
    sdk.get_sites = AsyncMock(return_value=[MagicMock(site_id="SITE-1", site_name="Focus Site")])
    sdk.get_subjects = AsyncMock(return_value=[])

    app = ImednetTuiApp(sdk, study_key="STUDY-FOCUS")
    async with app.run_test(size=(120, 30)) as pilot:
        await settle_pilot(pilot)
        assert isinstance(app.screen, DashboardScreen)
        dashboard = app.screen

        panes = [
            (
                dashboard.query_one("#study_list", StudyList),
                dashboard.query_one("#studies-box", Container),
            ),
            (
                dashboard.query_one("#site_list", SiteList),
                dashboard.query_one("#sites-box", Container),
            ),
            (
                dashboard.query_one("#subject_table", SubjectTable),
                dashboard.query_one("#subjects-box", Container),
            ),
        ]

        async def _assert_focus_borders(
            expected_focused_type: str, expected_unfocused_type: str
        ) -> None:
            for active_widget, active_box in panes:
                active_widget.focus()
                await pilot.pause()
                assert active_box.styles.border.top[0] == expected_focused_type
                for other_widget, other_box in panes:
                    if other_widget is not active_widget:
                        assert other_box.styles.border.top[0] == expected_unfocused_type
                        assert active_box.styles.border.top != other_box.styles.border.top

        # Dark mode
        assert app.current_theme.dark is True
        await _assert_focus_borders("heavy", "solid")

        # Light mode
        await pilot.press("d")
        await settle_pilot(pilot)
        assert app.current_theme.dark is False
        await _assert_focus_borders("heavy", "solid")

        # High-contrast mode
        await pilot.press("h")
        await settle_pilot(pilot)
        assert app.high_contrast_enabled is True
        await _assert_focus_borders("double", "heavy")


@pytest.mark.asyncio
async def test_toggle_dark_gated_under_high_contrast_and_refreshes_bindings(
    settle_pilot: Callable[[Any], Awaitable[None]],
) -> None:
    """Pressing 'd' under high contrast does not mutate app.theme and check_action returns False."""
    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    sdk.get_studies = AsyncMock(return_value=[])

    app = ImednetTuiApp(sdk, high_contrast=True)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle_pilot(pilot)
        initial_theme = app.theme
        assert app.high_contrast_enabled is True
        assert app.check_action("toggle_dark", ()) is False

        await pilot.press("d")
        await pilot.pause()
        assert app.theme == initial_theme

        # Disabling high contrast re-enables toggle_dark and allows theme toggle
        await pilot.press("h")
        await pilot.pause()
        assert app.high_contrast_enabled is False
        assert app.check_action("toggle_dark", ()) is True

        await pilot.press("d")
        await pilot.pause()
        assert app.theme != initial_theme


@pytest.mark.asyncio
async def test_empty_studies_cascades_placeholder_and_restores_on_reload(
    settle_pilot: Callable[[Any], Awaitable[None]],
) -> None:
    """Empty study list sets #sites/#subjects placeholders to 'No Studies available.' and restores on load."""
    studies_response: list[Any] = []

    async def _get_studies(**_filters: Any) -> list[Any]:
        return list(studies_response)

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    sdk.get_studies = AsyncMock(side_effect=_get_studies)

    app = ImednetTuiApp(sdk)
    async with app.run_test(size=(100, 24)) as pilot:
        await settle_pilot(pilot)
        assert isinstance(app.screen, DashboardScreen)
        dashboard = app.screen

        studies_ph = dashboard.query_one("#studies-placeholder", Static)
        sites_ph = dashboard.query_one("#sites-placeholder", Static)
        subjects_ph = dashboard.query_one("#subjects-placeholder", Static)

        assert str(studies_ph.render()) == "No Studies found."
        assert str(sites_ph.render()) == "No Studies available."
        assert str(subjects_ph.render()) == "No Studies available."

        # Refresh after studies become available -> restores normal unselected prompt
        studies_response.append(MagicMock(study_key="STUDY-NEW", study_name="New Study"))
        await pilot.press("r")
        await settle_pilot(pilot)

        assert "visible" not in studies_ph.classes
        assert (
            str(sites_ph.render()) == "Press Enter or Space on a Study to load Sites and Subjects"
        )
        assert (
            str(subjects_ph.render())
            == "Press Enter or Space on a Study to load Sites and Subjects"
        )


@pytest.mark.asyncio
async def test_escape_in_batch_input_clears_invalid_input_warning_and_focuses_job_table(
    settle_pilot: Callable[[Any], Awaitable[None]],
) -> None:
    """Submitting invalid batch ID and pressing Escape clears input, warning notice, and focuses #job_table."""
    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    sdk.get_studies = AsyncMock(
        return_value=[Study(study_key="STUDY-ESC", study_name="Escape Study")]
    )
    sdk.get_sites = AsyncMock(return_value=[])
    sdk.get_subjects = AsyncMock(return_value=[])
    sdk.get_job = AsyncMock()

    # Case 1: With a selected study
    app_with_study = ImednetTuiApp(sdk, study_key="STUDY-ESC")
    async with app_with_study.run_test(size=(100, 24)) as pilot:
        await settle_pilot(pilot)
        job_monitor = app_with_study.screen.query_one(JobMonitor)
        batch_input = job_monitor.query_one("#batch_id_input", Input)
        notice = job_monitor.query_one("#job_monitor_notice", Static)
        job_table = job_monitor.query_one("#job_table", JobTable)

        batch_input.focus()
        batch_input.value = "../bad-batch"
        await pilot.press("enter")
        await pilot.pause()

        assert "Validation Warning:" in str(notice.render())
        assert batch_input.value == "../bad-batch"

        await pilot.press("escape")
        await pilot.pause()

        assert batch_input.value == ""
        assert "Validation Warning:" not in str(notice.render())
        assert "Validation Warning:" not in str(job_monitor.render())
        assert app_with_study.focused is job_table

    # Case 2: Without a selected study (unassigned state)
    app_unassigned = ImednetTuiApp(sdk)
    async with app_unassigned.run_test(size=(100, 24)) as pilot:
        await settle_pilot(pilot)
        job_monitor = app_unassigned.screen.query_one(JobMonitor)
        batch_input = job_monitor.query_one("#batch_id_input", Input)
        notice = job_monitor.query_one("#job_monitor_notice", Static)
        job_table = job_monitor.query_one("#job_table", JobTable)

        batch_input.focus()
        batch_input.value = "BATCH?bad=1"
        await pilot.press("enter")
        await pilot.pause()

        assert "Validation Warning:" in str(notice.render())

        await pilot.press("escape")
        await pilot.pause()

        assert batch_input.value == ""
        assert "Validation Warning:" not in str(notice.render())
        assert "Select a study" in str(notice.render())
        assert app_unassigned.focused is job_table
