"""Unit and integration tests for the imednet-tui plugin."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import select
import subprocess
import sys
import threading
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import respx
from textual.app import App
from textual.containers import Container
from textual.widgets import Input, ListItem, ListView, Static

import imednet.spi.cli as spi_cli
import imednet_tui.app as tui_app_mod
import imednet_tui.cli as tui_cli_mod
import imednet_tui.terminal as tui_terminal_mod
from imednet.endpoints.jobs import JobsEndpoint
from imednet.models.jobs import JobState, JobStatus
from imednet.models.subjects import Subject
from imednet.sdk import AsyncImednetSDK, ImednetSDK
from imednet.spi.constants import DEFAULT_BASE_URL
from imednet.spi.errors import NotFoundError
from imednet.spi.facade import AsyncImednetFacade, ImednetFacade
from imednet_tui.app import (
    DashboardScreen,
    ImednetTuiApp,
    JobDetailPanel,
    JobMonitor,
    JobTable,
    LogViewer,
    SiteList,
    StudyList,
    SubjectTable,
    TextualLogHandler,
    is_interactive_terminal,
    run_tui,
)
from imednet_tui.cli import setup_parser


@pytest.fixture(autouse=True)
def reset_high_contrast_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent IMEDNET_HIGH_CONTRAST state leaks across tests."""
    monkeypatch.delenv("IMEDNET_HIGH_CONTRAST", raising=False)


async def _settle(pilot: Any) -> None:
    """Drain queued Textual messages and await all active background workers."""
    await pilot.pause()
    for _ in range(5):
        active = [worker for worker in pilot.app.workers if not worker.is_finished]
        if not active:
            break
        await pilot.app.workers.wait_for_complete(active)
        await pilot.pause()


@pytest.fixture
def mock_sdk() -> MagicMock:
    """Return a contract-verified AsyncImednetFacade mock."""
    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock()
    sdk.config.base_url = "https://edc.test.imednetapi.com"

    mock_study = MagicMock()
    mock_study.study_name = "Oncology Phase III"
    mock_study.study_key = "STUDY-ONC-01"
    sdk.get_studies = AsyncMock(return_value=[mock_study])

    mock_site = MagicMock()
    mock_site.site_id = "SITE-101"
    mock_site.site_name = "Memorial Hospital"
    sdk.get_sites = AsyncMock(return_value=[mock_site])

    mock_subj1 = MagicMock()
    mock_subj1.subject_id = "SUBJ-001"
    mock_subj1.site_id = "SITE-101"
    mock_subj1.subject_status = "Enrolled"
    mock_subj1.date_created = "2026-01-10T08:00:00Z"

    mock_subj2 = MagicMock()
    mock_subj2.subject_id = "SUBJ-002"
    mock_subj2.site_id = "SITE-102"
    mock_subj2.subject_status = "Screened"
    mock_subj2.date_created = "2026-01-11T09:00:00Z"

    async def _get_subjects(study_key: str, **filters: Any) -> list[Any]:
        assert study_key
        items = [mock_subj1, mock_subj2]
        site_filter = filters.get("site_id")
        if site_filter is not None:
            items = [item for item in items if str(item.site_id) == str(site_filter)]
        limit = filters.get("limit")
        return items[:limit] if limit is not None else items

    sdk.get_subjects = AsyncMock(side_effect=_get_subjects)

    mock_job = JobStatus(
        batch_id="BATCH-DEFAULT-1",
        state=JobState.COMPLETED,
        date_created="2026-01-12T10:00:00Z",
    )
    sdk.get_job = AsyncMock(return_value=mock_job)

    return sdk


def test_public_exports_preserved() -> None:
    """Preserve all public symbols in imednet_tui.app.__all__."""
    expected = {
        "ImednetTuiApp",
        "DashboardScreen",
        "StudyList",
        "SiteList",
        "SubjectTable",
        "JobMonitor",
        "TextualLogHandler",
        "is_interactive_terminal",
        "run_tui",
    }
    assert expected.issubset(set(tui_app_mod.__all__))


def test_terminal_helper_imported_from_spi_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify imednet_tui.terminal delegates is_interactive_terminal to imednet.spi.cli.supports_fullscreen_ui."""
    assert tui_terminal_mod.supports_fullscreen_ui is spi_cli.supports_fullscreen_ui
    assert tui_app_mod.is_interactive_terminal is tui_terminal_mod.is_interactive_terminal
    assert tui_cli_mod.is_interactive_terminal is tui_terminal_mod.is_interactive_terminal

    class _TTYStream:
        def isatty(self) -> bool:
            return True

    tty_in = _TTYStream()
    tty_out = _TTYStream()

    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("IMEDNET_NON_INTERACTIVE", raising=False)
    monkeypatch.delenv("IMEDNET_CLI_OUTPUT_FORMAT", raising=False)
    monkeypatch.setattr("sys.argv", ["imednet", "tui"])
    assert tui_terminal_mod.is_interactive_terminal(stdin=tty_in, stdout=tty_out) is True

    # Truthy IMEDNET_NON_INTERACTIVE values ("1", "true", "yes", case-insensitive) block TUI
    for truthy_val in ("1", "true", "TRUE", "yes", "YES"):
        monkeypatch.setenv("IMEDNET_NON_INTERACTIVE", truthy_val)
        assert tui_terminal_mod.is_interactive_terminal(stdin=tty_in, stdout=tty_out) is False
    monkeypatch.delenv("IMEDNET_NON_INTERACTIVE", raising=False)

    # Case-insensitive TERM=DUMB and empty TERM block TUI
    for bad_term in ("dumb", "DUMB", "  DUMB  ", ""):
        monkeypatch.setenv("TERM", bad_term)
        assert tui_terminal_mod.is_interactive_terminal(stdin=tty_in, stdout=tty_out) is False
    monkeypatch.setenv("TERM", "xterm-256color")

    # JSON output mode blocks TUI
    monkeypatch.setenv("IMEDNET_CLI_OUTPUT_FORMAT", "json")
    assert tui_terminal_mod.is_interactive_terminal(stdin=tty_in, stdout=tty_out) is False


def test_app_instantiation_and_base_url_reads_sdk_config(mock_sdk: MagicMock) -> None:
    """Test that ImednetTuiApp instantiates and reads sdk.config.base_url without _base_url."""

    class _StrictFacade:
        def __init__(self) -> None:
            self.config = MagicMock(base_url="https://strict.imednetapi.com")

        @property
        def _base_url(self) -> str:
            raise AssertionError("ImednetTuiApp must not access private sdk._base_url")

        def get_studies(self, **filters: Any) -> list[Any]:
            return []

    strict_sdk: Any = _StrictFacade()
    app = ImednetTuiApp(strict_sdk)
    assert app.sdk is strict_sdk
    assert isinstance(app, App)
    assert app.high_contrast_enabled is False
    assert mock_sdk.config.base_url == "https://edc.test.imednetapi.com"


@pytest.mark.asyncio
async def test_app_subtitle_uses_sdk_config_base_url() -> None:
    """Verify mounted app subtitle displays sdk.config.base_url and never touches _base_url."""

    class _StrictAsyncFacade:
        def __init__(self) -> None:
            self.config = MagicMock(base_url="https://strict-async.imednetapi.com")

        @property
        def _base_url(self) -> str:
            raise AssertionError("Private _base_url accessed")

        async def get_studies(self, **filters: Any) -> list[Any]:
            return []

    sdk: Any = _StrictAsyncFacade()
    app = ImednetTuiApp(sdk)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert app.sub_title == "Env: https://strict-async.imednetapi.com"


def test_high_contrast_mode_detection(mock_sdk: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that app honors IMEDNET_HIGH_CONTRAST environment variable and explicit flag."""
    monkeypatch.setenv("IMEDNET_HIGH_CONTRAST", "1")
    app = ImednetTuiApp(mock_sdk)
    assert app.high_contrast_enabled is True

    app_override = ImednetTuiApp(mock_sdk, high_contrast=False)
    assert app_override.high_contrast_enabled is False

    monkeypatch.delenv("IMEDNET_HIGH_CONTRAST", raising=False)
    app2 = ImednetTuiApp(mock_sdk)
    assert app2.high_contrast_enabled is False

    app3 = ImednetTuiApp(mock_sdk, high_contrast=True)
    assert app3.high_contrast_enabled is True
    assert "IMEDNET_HIGH_CONTRAST" not in os.environ


def test_toggle_high_contrast_action_leaves_os_environ_unchanged(
    mock_sdk: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test toggling high contrast dynamically without mutating os.environ."""
    monkeypatch.delenv("IMEDNET_HIGH_CONTRAST", raising=False)
    env_snapshot = dict(os.environ)

    app = ImednetTuiApp(mock_sdk)
    assert app.high_contrast_enabled is False

    app.action_toggle_high_contrast()
    assert app.high_contrast_enabled is True
    assert "IMEDNET_HIGH_CONTRAST" not in os.environ
    assert dict(os.environ) == env_snapshot

    app.action_toggle_high_contrast()
    assert app.high_contrast_enabled is False
    assert "IMEDNET_HIGH_CONTRAST" not in os.environ
    assert dict(os.environ) == env_snapshot

    # Also verify preset environment variables are never deleted or overwritten
    monkeypatch.setenv("IMEDNET_HIGH_CONTRAST", "1")
    preset_app = ImednetTuiApp(mock_sdk)
    assert preset_app.high_contrast_enabled is True
    preset_app.action_toggle_high_contrast()
    assert preset_app.high_contrast_enabled is False
    assert os.environ.get("IMEDNET_HIGH_CONTRAST") == "1"


@pytest.mark.asyncio
async def test_app_study_and_subject_flow(mock_sdk: MagicMock) -> None:
    """Test interactive dashboard study selection, site loading, and site-filtered subjects."""
    app = ImednetTuiApp(mock_sdk)
    async with app.run_test() as pilot:
        await _settle(pilot)

        study_list = app.screen.query_one(StudyList)
        assert len(study_list.children) == 1

        study_list.post_message(StudyList.StudySelected("STUDY-ONC-01", "Oncology Phase III"))
        await _settle(pilot)

        site_list = app.screen.query_one(SiteList)
        assert len(site_list.children) == 1

        subject_table = app.screen.query_one(SubjectTable)
        assert subject_table.row_count == 2

        job_monitor = app.screen.query_one(JobMonitor)
        assert job_monitor.current_study_key == "STUDY-ONC-01"
        mock_sdk.get_job.return_value = JobStatus(
            batch_id="BATCH-Active-1",
            state=JobState.RUNNING,
        )
        job_monitor.track_job("BATCH-Active-1")
        await _settle(pilot)

        # Simulate selecting a site to filter subjects via facade site_id parameter
        site_list.post_message(SiteList.SiteSelected("SITE-101", "Memorial Hospital"))
        await _settle(pilot)

        assert subject_table.row_count == 1
        assert mock_sdk.get_subjects.await_args_list[-1].kwargs.get("site_id") == "SITE-101"

        # Trigger refresh action
        app.action_refresh_data()
        await _settle(pilot)
        assert mock_sdk.get_studies.await_count >= 2
        assert mock_sdk.get_sites.await_count >= 2
        assert mock_sdk.get_subjects.await_count >= 3
        assert mock_sdk.get_job.await_count >= 2


@pytest.mark.asyncio
async def test_app_list_view_selection_events(mock_sdk: MagicMock) -> None:
    """Test on_list_view_selected event handlers for StudyList and SiteList."""
    app = ImednetTuiApp(mock_sdk)
    async with app.run_test() as pilot:
        await _settle(pilot)

        study_list = app.screen.query_one(StudyList)
        item = study_list.children[0]
        assert isinstance(item, ListItem)

        event = ListView.Selected(study_list, item, 0)
        study_list.on_list_view_selected(event)
        await _settle(pilot)

        site_list = app.screen.query_one(SiteList)
        site_item = site_list.children[0]
        assert isinstance(site_item, ListItem)
        site_event = ListView.Selected(site_list, site_item, 0)
        site_list.on_list_view_selected(site_event)
        await _settle(pilot)


@pytest.mark.asyncio
async def test_app_sync_sdk_facade_offloads_to_thread() -> None:
    """Test that synchronous ImednetFacade methods execute via asyncio.to_thread."""
    sync_sdk = MagicMock(spec=ImednetFacade)
    sync_sdk.config = MagicMock(base_url="https://sync.imednetapi.com")

    mock_study = MagicMock()
    mock_study.study_name = None
    mock_study.name = "Sync Study"
    mock_study.study_key = "SYNC-01"
    sync_sdk.get_studies = MagicMock(return_value=[mock_study])

    mock_site = MagicMock()
    mock_site.site_id = "SITE-SYNC"
    mock_site.site_name = "Sync Site"
    sync_sdk.get_sites = MagicMock(return_value=[mock_site])

    mock_subj = MagicMock()
    mock_subj.subject_id = "SUB-SYNC"
    mock_subj.site_id = "SITE-SYNC"
    mock_subj.subject_status = "Active"
    mock_subj.date_created = "2026-02-01"
    sync_sdk.get_subjects = MagicMock(return_value=[mock_subj])

    mock_job = JobStatus(
        batch_id="SYNC-JOB-1",
        state=JobState.RUNNING,
        date_created="2026-02-01T00:00:00Z",
    )
    sync_sdk.get_job = MagicMock(return_value=mock_job)

    with patch("imednet_tui.app.asyncio.to_thread", wraps=asyncio.to_thread) as spy_to_thread:
        app = ImednetTuiApp(sync_sdk)
        async with app.run_test() as pilot:
            await _settle(pilot)

            study_list = app.screen.query_one(StudyList)
            assert len(study_list.children) == 1

            study_list.post_message(StudyList.StudySelected("SYNC-01", "Sync Study"))
            await _settle(pilot)

            site_list = app.screen.query_one(SiteList)
            assert len(site_list.children) == 1

            subject_table = app.screen.query_one(SubjectTable)
            assert subject_table.row_count == 1

            job_monitor = app.screen.query_one(JobMonitor)
            assert "No jobs tracked yet" in str(job_monitor.render())

            job_monitor.track_job("SYNC-JOB-1")
            await _settle(pilot)
            sync_sdk.get_job.assert_called_with("SYNC-01", "SYNC-JOB-1")
            assert "SYNC-JOB-1" in str(job_monitor.render())

            site_list.post_message(SiteList.SiteSelected("SITE-SYNC", "Sync Site"))
            await _settle(pilot)
            assert subject_table.row_count == 1
            assert sync_sdk.get_subjects.call_args.kwargs.get("site_id") == "SITE-SYNC"

        assert spy_to_thread.await_count >= 4


@pytest.mark.asyncio
async def test_app_error_notifications(mock_sdk: MagicMock) -> None:
    """Test error handling in sites, subjects, and jobs."""
    mock_sdk.get_sites = AsyncMock(side_effect=RuntimeError("Site failure"))
    mock_sdk.get_subjects = AsyncMock(side_effect=RuntimeError("Subject failure"))
    mock_sdk.get_job = AsyncMock(side_effect=RuntimeError("Job failure"))

    app = ImednetTuiApp(mock_sdk)
    async with app.run_test() as pilot:
        await _settle(pilot)

        study_list = app.screen.query_one(StudyList)
        study_list.post_message(StudyList.StudySelected("STUDY-ONC-01", "Oncology Phase III"))
        await _settle(pilot)

        site_list = app.screen.query_one(SiteList)
        assert site_list.loading is False
        subject_table = app.screen.query_one(SubjectTable)
        assert subject_table.loading is False


@pytest.mark.asyncio
async def test_app_handles_study_load_error(mock_sdk: MagicMock) -> None:
    """Test that app gracefully handles study listing errors on mount."""
    mock_sdk.get_studies = AsyncMock(side_effect=RuntimeError("Connection refused"))
    app = ImednetTuiApp(mock_sdk)
    async with app.run_test() as pilot:
        await _settle(pilot)

        study_list = app.screen.query_one(StudyList)
        assert study_list.loading is False
        assert len(study_list.children) == 0


@pytest.mark.asyncio
async def test_app_high_contrast_class_applied(
    mock_sdk: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that high contrast CSS class and heavy white borders apply to DashboardScreen."""
    monkeypatch.setenv("IMEDNET_HIGH_CONTRAST", "1")
    app = ImednetTuiApp(mock_sdk)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert "high-contrast" in app.classes
        assert isinstance(app.screen, DashboardScreen)
        assert "high-contrast" in app.screen.classes

        studies_box = app.screen.query_one("#studies-box", Container)
        sites_box = app.screen.query_one("#sites-box", Container)
        subjects_box = app.screen.query_one("#subjects-box", Container)
        assert studies_box.styles.border.top[0] == "double"
        assert sites_box.styles.border.top[0] == "heavy"
        assert subjects_box.styles.border.top[0] == "heavy"

        await pilot.press("h")
        await pilot.pause()
        assert "high-contrast" not in app.classes
        assert "high-contrast" not in app.screen.classes
        assert studies_box.styles.border.top[0] == "heavy"
        assert sites_box.styles.border.top[0] == "solid"
        assert subjects_box.styles.border.top[0] == "solid"
        assert os.environ.get("IMEDNET_HIGH_CONTRAST") == "1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "initial_level",
    [logging.WARNING, logging.ERROR, logging.NOTSET, logging.DEBUG],
)
async def test_dashboard_unmount_restores_imednet_logger_level(
    mock_sdk: MagicMock,
    initial_level: int,
) -> None:
    """Unmounting DashboardScreen restores logging.getLogger('imednet').level and handlers."""
    imednet_logger = logging.getLogger("imednet")
    saved_level = imednet_logger.level
    baseline_handlers = list(imednet_logger.handlers)
    imednet_logger.setLevel(initial_level)
    try:
        app = ImednetTuiApp(mock_sdk)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert isinstance(app.screen, DashboardScreen)
            assert imednet_logger.level <= logging.INFO
            imednet_logger.info("Verification message during mounted session")
            await pilot.pause()
            log_text = "\n".join(str(line) for line in app.screen.log_viewer.lines)
            assert "Verification message during mounted session" in log_text

        assert imednet_logger.level == initial_level
        leaked = [
            h
            for h in imednet_logger.handlers
            if isinstance(h, TextualLogHandler) and h not in baseline_handlers
        ]
        assert leaked == []
    finally:
        imednet_logger.setLevel(saved_level)


@pytest.mark.asyncio
async def test_job_monitor_without_study_key(mock_sdk: MagicMock) -> None:
    """Test JobMonitor refresh when no study is selected."""
    monitor = JobMonitor(mock_sdk)
    monitor.current_study_key = None
    await monitor.refresh_jobs()


def test_textual_log_handler() -> None:
    """Test TextualLogHandler emits formatted log to Log widget and handles errors."""
    mock_log = MagicMock()
    handler = TextualLogHandler(mock_log)
    formatter = logging.Formatter("%(levelname)s - %(message)s")
    handler.setFormatter(formatter)

    record = logging.LogRecord("test", logging.INFO, "test.py", 10, "Test log message", (), None)
    handler.emit(record)

    mock_log.write_line.assert_called_once_with("INFO - Test log message")

    mock_log.write_line.side_effect = RuntimeError("Write error")
    with patch.object(handler, "handleError") as mock_handle_error:
        handler.emit(record)
        mock_handle_error.assert_called_once()


def test_run_tui_helper(mock_sdk: MagicMock) -> None:
    """Test that run_tui starts the app when terminal is interactive."""
    with (
        patch("imednet_tui.app.is_interactive_terminal", return_value=True),
        patch.object(ImednetTuiApp, "run") as mock_run,
    ):
        run_tui(mock_sdk)
        mock_run.assert_called_once()


@pytest.mark.asyncio
async def test_subject_table_with_real_sdk_subject_instance() -> None:
    """Test that SubjectTable correctly renders real SDK Subject model subject_status."""
    real_subj = Subject(
        subject_id=42,
        site_id=10,
        subject_status="Enrolled",
        date_created="2026-03-01T12:00:00Z",
    )
    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    sdk.get_studies = AsyncMock(return_value=[])
    sdk.get_subjects = AsyncMock(return_value=[real_subj])

    app = ImednetTuiApp(sdk)
    async with app.run_test() as pilot:
        await pilot.pause()
        table = app.screen.query_one(SubjectTable)
        await table.load_subjects("STUDY-01")
        assert table.row_count == 1
        row_data = [str(cell) for cell in table.get_row_at(0)]
        assert "Enrolled" in row_data
        assert "42" in row_data


@pytest.mark.asyncio
async def test_job_monitor_with_real_facade_job_contract() -> None:
    """Test JobMonitor with real ImednetFacade get_job contract."""
    sdk = MagicMock(spec=ImednetFacade)
    real_job = JobStatus(
        batch_id="BATCH-999",
        state=JobState.COMPLETED,
        date_created="2026-03-01T12:00:00Z",
    )
    sdk.get_job = MagicMock(return_value=real_job)

    monitor = JobMonitor(sdk)
    monitor.current_study_key = "STUDY-REAL"

    await monitor.refresh_jobs()
    assert "No jobs tracked yet" in str(monitor.render())

    monitor.track_job("BATCH-999")
    await monitor.refresh_jobs()
    sdk.get_job.assert_called_once_with("STUDY-REAL", "BATCH-999")
    rendered = str(monitor.render())
    assert "BATCH-999" in rendered
    assert "COMPLETED" in rendered


@pytest.mark.asyncio
async def test_job_monitor_terminal_states_stop_polling_and_ignore_later_updates(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Terminal jobs (success or JobFailedError) stop polling and ignore stale/transient updates."""
    sdk = MagicMock(spec=AsyncImednetFacade)
    call_counts: dict[str, int] = {"JOB-DONE": 0, "JOB-FAILED": 0, "JOB-CANCEL": 0, "JOB-PROG": 0}

    async def _get_job(study_key: str, batch_id: str) -> JobStatus:
        assert study_key == "STUDY-TERM"
        call_counts[batch_id] += 1
        if batch_id == "JOB-DONE":
            if call_counts[batch_id] > 1:
                raise RuntimeError("Transient failure after completion")
            return JobStatus(batch_id=batch_id, state=JobState.COMPLETED)
        if batch_id == "JOB-FAILED":
            if call_counts[batch_id] > 1:
                return JobStatus(batch_id=batch_id, state=JobState.RUNNING)
            return JobStatus(batch_id=batch_id, state=JobState.FAILED)
        if batch_id == "JOB-CANCEL":
            return JobStatus(batch_id=batch_id, state=JobState.CANCELLED)
        # JOB-PROG transitions RUNNING -> COMPLETED on second poll
        if call_counts[batch_id] == 1:
            return JobStatus(batch_id=batch_id, state=JobState.RUNNING)
        return JobStatus(batch_id=batch_id, state=JobState.COMPLETED)

    sdk.get_job = AsyncMock(side_effect=_get_job)

    monitor = JobMonitor(sdk)
    monitor.current_study_key = "STUDY-TERM"
    for jid in ("JOB-DONE", "JOB-FAILED", "JOB-CANCEL", "JOB-PROG"):
        monitor.track_job(jid)

    # First tick polls all 4 jobs; 3 become terminal immediately, JOB-PROG stays RUNNING
    await monitor.refresh_jobs()
    assert call_counts == {"JOB-DONE": 1, "JOB-FAILED": 1, "JOB-CANCEL": 1, "JOB-PROG": 1}
    rendered_tick1 = str(monitor.render())
    assert "COMPLETED - Job (JOB-DONE)" in rendered_tick1
    assert "FAILED - Job (JOB-FAILED)" in rendered_tick1
    assert "CANCELLED - Job (JOB-CANCEL)" in rendered_tick1
    assert "RUNNING - Job (JOB-PROG)" in rendered_tick1

    # Second tick polls ONLY non-terminal JOB-PROG; terminal jobs are never re-polled
    await monitor.refresh_jobs()
    assert call_counts == {"JOB-DONE": 1, "JOB-FAILED": 1, "JOB-CANCEL": 1, "JOB-PROG": 2}
    rendered_tick2 = str(monitor.render())
    assert "COMPLETED - Job (JOB-PROG)" in rendered_tick2

    # Third tick issues zero network calls because all jobs are now terminal
    await monitor.refresh_jobs()
    assert call_counts == {"JOB-DONE": 1, "JOB-FAILED": 1, "JOB-CANCEL": 1, "JOB-PROG": 2}

    # Verify overlapping in-flight stale active response and transient error after completion
    race_sdk = MagicMock(spec=AsyncImednetFacade)
    both_in_flight = asyncio.Event()
    first_completed = asyncio.Event()
    race_counts: dict[str, int] = {"JOB-STALE-RACE": 0, "JOB-ERR-RACE": 0}

    async def _race_get_job(study_key: str, batch_id: str) -> JobStatus:
        assert study_key == "STUDY-RACE"
        race_counts[batch_id] += 1
        attempt = race_counts[batch_id]
        if sum(race_counts.values()) >= 4:
            both_in_flight.set()
        await both_in_flight.wait()
        if attempt == 1:
            return JobStatus(batch_id=batch_id, state=JobState.COMPLETED)
        await first_completed.wait()
        if batch_id == "JOB-STALE-RACE":
            return JobStatus(batch_id=batch_id, state=JobState.RUNNING)
        raise RuntimeError("Transient gateway glitch after terminal state")

    race_sdk.get_job = AsyncMock(side_effect=_race_get_job)
    race_monitor = JobMonitor(race_sdk)
    race_monitor.current_study_key = "STUDY-RACE"
    race_monitor.track_job("JOB-STALE-RACE")
    race_monitor.track_job("JOB-ERR-RACE")

    with caplog.at_level(logging.WARNING, logger="imednet_tui"):
        first_refresh = asyncio.create_task(race_monitor.refresh_jobs())
        second_refresh = asyncio.create_task(race_monitor.refresh_jobs())
        await first_refresh
        first_completed.set()
        await second_refresh

    rendered_race = str(race_monitor.render())
    assert "COMPLETED - Job (JOB-STALE-RACE)" in rendered_race
    assert "COMPLETED - Job (JOB-ERR-RACE)" in rendered_race
    assert "RUNNING" not in rendered_race
    assert any(
        "Ignoring stale response for job JOB-STALE-RACE" in rec.message for rec in caplog.records
    )
    assert any(
        "Ignoring transient error for terminal job JOB-ERR-RACE" in rec.message
        for rec in caplog.records
    )


@pytest.mark.asyncio
async def test_job_monitor_set_study_isolates_jobs_and_retains_cached_states() -> None:
    """JobMonitor.set_study polls and displays only the active Study's Jobs and retains cache."""
    sdk = MagicMock(spec=AsyncImednetFacade)
    polled: list[tuple[str, str]] = []

    async def _get_job(study_key: str, batch_id: str) -> JobStatus:
        polled.append((study_key, batch_id))
        if study_key == "STUDY-A" and batch_id == "JOB-A-DONE":
            return JobStatus(batch_id=batch_id, state=JobState.COMPLETED)
        if study_key == "STUDY-A" and batch_id == "JOB-A-RUN":
            return JobStatus(batch_id=batch_id, state=JobState.RUNNING)
        if study_key == "STUDY-B" and batch_id == "JOB-B-ONLY":
            return JobStatus(batch_id=batch_id, state=JobState.QUEUED)
        raise AssertionError(f"Unexpected poll {(study_key, batch_id)}")

    sdk.get_job = AsyncMock(side_effect=_get_job)

    monitor = JobMonitor(sdk)
    monitor.track_job("JOB-A-DONE", study_key="STUDY-A")
    monitor.track_job("JOB-A-RUN", study_key="STUDY-A")
    monitor.track_job("JOB-B-ONLY", study_key="STUDY-B")

    monitor.set_study("STUDY-A")
    assert monitor.tracked_job_ids == ["JOB-A-DONE", "JOB-A-RUN"]
    await monitor.refresh_jobs()

    rendered_a = str(monitor.render())
    assert "JOB-A-DONE" in rendered_a
    assert "JOB-A-RUN" in rendered_a
    assert "JOB-B-ONLY" not in rendered_a
    assert polled == [("STUDY-A", "JOB-A-DONE"), ("STUDY-A", "JOB-A-RUN")]

    # Switch to STUDY-B: only STUDY-B's job is displayed and polled
    polled.clear()
    monitor.set_study("STUDY-B")
    assert monitor.tracked_job_ids == ["JOB-B-ONLY"]
    await monitor.refresh_jobs()

    rendered_b = str(monitor.render())
    assert "JOB-B-ONLY" in rendered_b
    assert "QUEUED" in rendered_b
    assert "JOB-A-DONE" not in rendered_b
    assert "JOB-A-RUN" not in rendered_b
    assert polled == [("STUDY-B", "JOB-B-ONLY")]

    # Switch back to STUDY-A: cached states render immediately before refresh_jobs() runs
    polled.clear()
    monitor.set_study("STUDY-A")
    cached_render_a = str(monitor.render())
    assert "COMPLETED - Job (JOB-A-DONE)" in cached_render_a
    assert "RUNNING - Job (JOB-A-RUN)" in cached_render_a
    assert "JOB-B-ONLY" not in cached_render_a

    # Refreshing STUDY-A polls only active JOB-A-RUN; terminal JOB-A-DONE stays cached
    await monitor.refresh_jobs()
    assert polled == [("STUDY-A", "JOB-A-RUN")]


@pytest.mark.asyncio
async def test_job_monitor_missing_invalid_and_backward_transition_states(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Missing state renders ACTIVE; invalid states and backward transitions warn safely."""
    sdk = MagicMock(spec=AsyncImednetFacade)

    # Step 1: Missing state (state=None) renders as [yellow]ACTIVE[/yellow]
    missing_state_job = JobStatus(batch_id="JOB-MISSING", state=None)
    # Step 2: Valid active state RUNNING
    running_job = JobStatus(batch_id="JOB-TRANSITION", state=JobState.RUNNING)
    # Step 3: Invalid wire state on an unvalidated object triggers InvalidJobStateError
    bogus_job = MagicMock()
    bogus_job.batch_id = "JOB-TRANSITION"
    bogus_job.job_id = None
    bogus_job.job_type = "Job"
    bogus_job.date_created = ""
    bogus_job.state = "MYSTERY_WIRE_STATE"
    bogus_job.is_terminal = False
    bogus_job.is_failed = False
    # Step 4: Backward transition RUNNING -> PENDING triggers InvalidJobTransitionError
    regressed_job = JobStatus(batch_id="JOB-TRANSITION", state=JobState.PENDING)
    # Step 5: Valid forward completion RUNNING -> COMPLETED clears warning and freezes
    completed_job = JobStatus(batch_id="JOB-TRANSITION", state=JobState.COMPLETED)

    responses: dict[str, list[Any]] = {
        "JOB-MISSING": [
            missing_state_job,
            JobStatus(batch_id="JOB-MISSING", state=JobState.COMPLETED),
        ],
        "JOB-TRANSITION": [running_job, bogus_job, regressed_job, completed_job],
    }

    async def _get_job(study_key: str, batch_id: str) -> Any:
        assert study_key == "STUDY-STATES"
        return responses[batch_id].pop(0)

    sdk.get_job = AsyncMock(side_effect=_get_job)

    monitor = JobMonitor(sdk)
    monitor.current_study_key = "STUDY-STATES"
    monitor.track_job("JOB-MISSING")
    monitor.track_job("JOB-TRANSITION")

    # Poll 1: JOB-MISSING -> ACTIVE (warning palette), JOB-TRANSITION -> RUNNING
    with patch.object(monitor, "update", wraps=monitor.update) as spy_update:
        await monitor.refresh_jobs()
        markup_1 = str(spy_update.call_args.args[0])
    assert "[#FEA62B]ACTIVE[/#FEA62B] - Job (JOB-MISSING)" in markup_1
    rendered_1 = str(monitor.render())
    assert "ACTIVE - Job (JOB-MISSING)" in rendered_1
    assert "RUNNING - Job (JOB-TRANSITION)" in rendered_1

    # Poll 2: JOB-MISSING completes; JOB-TRANSITION sees bogus state -> warning, keeps RUNNING
    with caplog.at_level(logging.WARNING, logger="imednet_tui"):
        await monitor.refresh_jobs()
    rendered_2 = str(monitor.render())
    assert "COMPLETED - Job (JOB-MISSING)" in rendered_2
    assert "RUNNING - Job (JOB-TRANSITION)" in rendered_2
    assert "Warning:" in rendered_2
    assert "MYSTERY_WIRE_STATE" in rendered_2

    # Poll 3: JOB-TRANSITION attempts backward RUNNING -> PENDING -> warning, keeps RUNNING
    with caplog.at_level(logging.WARNING, logger="imednet_tui"):
        await monitor.refresh_jobs()
    rendered_3 = str(monitor.render())
    assert "RUNNING - Job (JOB-TRANSITION)" in rendered_3
    assert "Invalid job state transition from RUNNING to PENDING" in rendered_3

    # Poll 4: JOB-TRANSITION cleanly advances from preserved RUNNING -> COMPLETED
    await monitor.refresh_jobs()
    rendered_4 = str(monitor.render())
    assert "COMPLETED - Job (JOB-TRANSITION)" in rendered_4
    assert "Warning:" not in rendered_4


@pytest.mark.asyncio
async def test_job_monitor_wire_payload_missing_and_invalid_state_via_async_sdk(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify real AsyncImednetSDK HTTP wire responses with omitted and unrecognized state."""
    with respx.mock(assert_all_called=False) as router:
        router.get("https://api.jobs.test/api/v1/edc/studies/ST-WIRE/jobs/BATCH-OMIT").mock(
            return_value=httpx.Response(200, json={"batchId": "BATCH-OMIT", "progress": 25})
        )
        router.get("https://api.jobs.test/api/v1/edc/studies/ST-WIRE/jobs/BATCH-BAD").mock(
            return_value=httpx.Response(
                200,
                json={"batchId": "BATCH-BAD", "state": "BOGUS_WIRE_ENUM"},
            )
        )

        async with AsyncImednetSDK(
            api_key="wire-key",  # pragma: allowlist secret
            security_key="wire-secret",  # pragma: allowlist secret
            base_url="https://api.jobs.test",
        ) as async_sdk:
            monitor = JobMonitor(async_sdk)
            monitor.current_study_key = "ST-WIRE"
            monitor.track_job("BATCH-OMIT")
            monitor.track_job("BATCH-BAD")

            with (
                caplog.at_level(logging.WARNING, logger="imednet_tui"),
                patch.object(monitor, "update", wraps=monitor.update) as spy_update,
            ):
                await monitor.refresh_jobs()
                wire_markup = str(spy_update.call_args.args[0])

            assert "[#FEA62B]ACTIVE[/#FEA62B] - Job (BATCH-OMIT)" in wire_markup
            assert "[#FEA62B]WARNING[/#FEA62B] - Job (BATCH-BAD)" in wire_markup

            rendered = str(monitor.render())
            assert "ACTIVE - Job (BATCH-OMIT)" in rendered
            assert "WARNING - Job (BATCH-BAD)" in rendered
            assert "BOGUS_WIRE_ENUM" in rendered
            assert any(
                "Invalid job state update for BATCH-BAD" in rec.message for rec in caplog.records
            )


@pytest.mark.asyncio
async def test_job_monitor_tracked_job_failure_retains_failed_state() -> None:
    """Test that a tracked job whose get_job() raises is retained as POLL_ERROR rather than dropped."""
    sdk = MagicMock(spec=ImednetFacade)
    sdk.get_job = MagicMock(side_effect=RuntimeError("Internal job lookup error"))

    monitor = JobMonitor(sdk)
    monitor.current_study_key = "STUDY-ERR"
    monitor.track_job("BATCH-ERR-101")
    await monitor.refresh_jobs()

    rendered = str(monitor.render())
    assert "Active & Recent Jobs (1)" in rendered
    assert "Active & Recent Jobs (0)" not in rendered
    assert "BATCH-ERR-101" in rendered
    assert "POLL_ERROR" in rendered
    assert "Poll error: Internal job lookup error" in rendered


@pytest.mark.asyncio
async def test_job_monitor_tracked_job_unknown_state() -> None:
    """Test that tracked job with unretrievable/None result is displayed as UNKNOWN."""
    sdk = MagicMock(spec=ImednetFacade)
    sdk.get_job = MagicMock(return_value=None)

    monitor = JobMonitor(sdk)
    monitor.current_study_key = "STUDY-UNK"
    monitor.track_job("BATCH-UNK-202")
    await monitor.refresh_jobs()

    rendered = str(monitor.render())
    assert "Active & Recent Jobs (1)" in rendered
    assert "BATCH-UNK-202" in rendered
    assert "UNKNOWN" in rendered


@pytest.mark.asyncio
async def test_job_monitor_sync_get_offloaded_to_thread() -> None:
    """Test that synchronous ImednetFacade.get_job is offloaded to a worker thread."""
    main_thread = threading.current_thread()
    called_in_worker_thread = False

    def sync_get_job(study_key: str, batch_id: str) -> JobStatus:
        nonlocal called_in_worker_thread
        assert study_key == "STUDY-ASYNC"
        if threading.current_thread() != main_thread:
            called_in_worker_thread = True
        return JobStatus(batch_id=batch_id, state=JobState.RUNNING)

    sdk = MagicMock(spec=ImednetFacade)
    sdk.get_job = sync_get_job

    monitor = JobMonitor(sdk)
    monitor.current_study_key = "STUDY-ASYNC"
    monitor.track_job("BATCH-THREAD-1")
    await monitor.refresh_jobs()

    assert called_in_worker_thread is True
    rendered = str(monitor.render())
    assert "Active & Recent Jobs (1)" in rendered
    assert "BATCH-THREAD-1" in rendered
    assert "RUNNING" in rendered


@pytest.mark.asyncio
async def test_job_monitor_with_real_jobs_endpoint_via_facade() -> None:
    """Test JobMonitor when ImednetFacade.get_job delegates to a real JobsEndpoint."""
    mock_client = MagicMock()
    mock_client.get.side_effect = RuntimeError("Connection timed out")
    real_endpoint = JobsEndpoint(mock_client)

    sdk = MagicMock(spec=ImednetFacade)
    sdk.get_job = real_endpoint.get

    monitor = JobMonitor(sdk)
    monitor.current_study_key = "STUDY-REAL-EP"
    monitor.track_job("BATCH-REAL-ERR")
    await monitor.refresh_jobs()

    rendered = str(monitor.render())
    assert "Active & Recent Jobs (1)" in rendered
    assert "POLL_ERROR" in rendered
    assert "Poll error: Connection timed out" in rendered
    assert "BATCH-REAL-ERR" in rendered


@pytest.mark.asyncio
async def test_job_monitor_sync_get_responsiveness_regression_heartbeat() -> None:
    """Responsiveness regression: synchronous get_job() does not block event loop heartbeat."""
    heartbeat_ticks = 0
    stop_heartbeat = False

    async def heartbeat() -> None:
        nonlocal heartbeat_ticks
        while not stop_heartbeat:
            await asyncio.sleep(0.01)
            heartbeat_ticks += 1

    def slow_sync_get_job(study_key: str, batch_id: str) -> JobStatus:
        assert study_key == "STUDY-HEARTBEAT"
        time.sleep(0.20)
        return JobStatus(batch_id=batch_id, state=JobState.COMPLETED)

    sdk = MagicMock(spec=ImednetFacade)
    sdk.get_job = slow_sync_get_job

    monitor = JobMonitor(sdk)
    monitor.current_study_key = "STUDY-HEARTBEAT"
    monitor.track_job("BATCH-HEARTBEAT-1")

    heartbeat_task = asyncio.create_task(heartbeat())
    try:
        await monitor.refresh_jobs()
    finally:
        stop_heartbeat = True
        await heartbeat_task

    assert heartbeat_ticks >= 4
    rendered = str(monitor.render())
    assert "Active & Recent Jobs (1)" in rendered
    assert "COMPLETED" in rendered
    assert "BATCH-HEARTBEAT-1" in rendered


def test_is_interactive_terminal_true() -> None:
    """Verify is_interactive_terminal returns True when streams are TTY and TERM is valid."""
    with (
        patch.dict("os.environ", {"TERM": "xterm-256color"}, clear=True),
        patch("sys.stdout.isatty", return_value=True),
        patch("sys.stdin.isatty", return_value=True),
    ):
        assert is_interactive_terminal() is True


def test_is_interactive_terminal_false_when_non_interactive_env() -> None:
    """Verify is_interactive_terminal returns False when IMEDNET_NON_INTERACTIVE=1."""
    with (
        patch.dict(
            "os.environ",
            {"IMEDNET_NON_INTERACTIVE": "1", "TERM": "xterm-256color"},
            clear=True,
        ),
        patch("sys.stdout.isatty", return_value=True),
        patch("sys.stdin.isatty", return_value=True),
    ):
        assert is_interactive_terminal() is False


@pytest.mark.parametrize("term_val", ["dumb", "", "   "])
def test_is_interactive_terminal_false_when_term_dumb_or_empty(term_val: str) -> None:
    """Verify is_interactive_terminal returns False when TERM is dumb, empty, or whitespace."""
    with (
        patch.dict("os.environ", {"TERM": term_val}, clear=True),
        patch("sys.stdout.isatty", return_value=True),
        patch("sys.stdin.isatty", return_value=True),
    ):
        assert is_interactive_terminal() is False


def test_is_interactive_terminal_false_when_non_tty_stdout() -> None:
    """Verify is_interactive_terminal returns False when stdout is redirected / non-tty."""
    with (
        patch.dict("os.environ", {"TERM": "xterm-256color"}, clear=True),
        patch("sys.stdout.isatty", return_value=False),
        patch("sys.stdin.isatty", return_value=True),
    ):
        assert is_interactive_terminal() is False


def test_is_interactive_terminal_false_when_non_tty_stdin() -> None:
    """Verify is_interactive_terminal returns False when stdin is piped / non-tty."""
    with (
        patch.dict("os.environ", {"TERM": "xterm-256color"}, clear=True),
        patch("sys.stdout.isatty", return_value=True),
        patch("sys.stdin.isatty", return_value=False),
    ):
        assert is_interactive_terminal() is False


@pytest.mark.parametrize(
    "exc_type",
    [OSError("Closed"), ValueError("Invalid"), AttributeError("No isatty")],
)
def test_is_interactive_terminal_false_on_stream_exception(exc_type: Exception) -> None:
    """Verify is_interactive_terminal safely returns False on stream inspection exceptions."""
    with (
        patch.dict("os.environ", {"TERM": "xterm-256color"}, clear=True),
        patch("sys.stdout.isatty", side_effect=exc_type),
        patch("sys.stdin.isatty", return_value=True),
    ):
        assert is_interactive_terminal() is False


def test_is_interactive_terminal_false_when_stream_is_none() -> None:
    """Verify is_interactive_terminal safely handles None streams."""
    with (
        patch.dict("os.environ", {"TERM": "xterm-256color"}, clear=True),
        patch("sys.stdout", None),
    ):
        assert is_interactive_terminal() is False


def test_run_tui_headless_raises_runtime_error(mock_sdk: MagicMock) -> None:
    """Verify run_tui raises RuntimeError when terminal is non-interactive and force is False."""
    with (
        patch("imednet_tui.app.is_interactive_terminal", return_value=False),
        patch.object(ImednetTuiApp, "run") as mock_run,
    ):
        with pytest.raises(RuntimeError, match="Interactive terminal required to run the TUI"):
            run_tui(mock_sdk, force=False)
        mock_run.assert_not_called()


def test_run_tui_force_flag_bypasses_check(mock_sdk: MagicMock) -> None:
    """Verify run_tui runs app when force=True even in non-interactive environment."""
    with (
        patch("imednet_tui.app.is_interactive_terminal", return_value=False),
        patch.object(ImednetTuiApp, "run") as mock_run,
    ):
        run_tui(mock_sdk, force=True, high_contrast=True)
        mock_run.assert_called_once()
        assert "IMEDNET_HIGH_CONTRAST" not in os.environ


def test_cli_run_tui_command_interactive_success(mock_sdk: MagicMock) -> None:
    """Verify CLI run_tui_command launches run_tui when terminal is interactive."""
    subparsers = MagicMock()
    mock_parser = MagicMock()
    subparsers.add_parser.return_value = mock_parser

    setup_parser(subparsers)
    command_func = mock_parser.set_defaults.call_args[1]["func"]

    args = argparse.Namespace(high_contrast=False, force=False)
    with (
        patch("imednet.cli.utils.context.get_sdk", return_value=mock_sdk),
        patch("imednet_tui.cli.is_interactive_terminal", return_value=True),
        patch("imednet_tui.app.run_tui") as mock_run_tui,
    ):
        command_func(args)
        mock_run_tui.assert_called_once_with(mock_sdk, force=False)


def test_cli_run_tui_command_headless_exits(
    mock_sdk: MagicMock,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify CLI run_tui_command prints error and exits with code 1 in headless/non-tty runs."""
    subparsers = MagicMock()
    mock_parser = MagicMock()
    subparsers.add_parser.return_value = mock_parser

    setup_parser(subparsers)
    command_func = mock_parser.set_defaults.call_args[1]["func"]

    args = argparse.Namespace(high_contrast=False, force=False)
    with (
        patch("imednet.cli.utils.context.get_sdk", return_value=mock_sdk) as mock_get_sdk,
        patch("imednet_tui.cli.is_interactive_terminal", return_value=False),
        pytest.raises(SystemExit) as exc_info,
    ):
        command_func(args)

    assert exc_info.value.code == 1
    _, err = capsys.readouterr()
    assert "Error: Interactive terminal required to run the TUI interface." in err
    mock_get_sdk.assert_not_called()


def test_cli_run_tui_command_headless_skips_sdk_initialization(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify headless execution emits terminal diagnostic and skips SDK initialization entirely."""
    subparsers = MagicMock()
    mock_parser = MagicMock()
    subparsers.add_parser.return_value = mock_parser

    setup_parser(subparsers)
    command_func = mock_parser.set_defaults.call_args[1]["func"]

    args = argparse.Namespace(high_contrast=False, force=False)
    with (
        patch(
            "imednet.cli.utils.context.get_sdk",
            side_effect=RuntimeError("SDK credentials missing in headless environment"),
        ) as mock_get_sdk,
        patch("imednet_tui.cli.is_interactive_terminal", return_value=False),
        pytest.raises(SystemExit) as exc_info,
    ):
        command_func(args)

    assert exc_info.value.code == 1
    _, err = capsys.readouterr()
    assert "Error: Interactive terminal required to run the TUI interface." in err
    mock_get_sdk.assert_not_called()


def test_cli_run_tui_command_non_interactive_env_exits(
    mock_sdk: MagicMock,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify CLI run_tui_command exits cleanly with code 1 when IMEDNET_NON_INTERACTIVE=1."""
    subparsers = MagicMock()
    mock_parser = MagicMock()
    subparsers.add_parser.return_value = mock_parser

    setup_parser(subparsers)
    command_func = mock_parser.set_defaults.call_args[1]["func"]

    args = argparse.Namespace(high_contrast=False, force=False)
    with (
        patch("imednet.cli.utils.context.get_sdk", return_value=mock_sdk) as mock_get_sdk,
        patch.dict(
            "os.environ", {"IMEDNET_NON_INTERACTIVE": "1", "TERM": "xterm-256color"}, clear=True
        ),
        patch("sys.stdout.isatty", return_value=True),
        patch("sys.stdin.isatty", return_value=True),
        pytest.raises(SystemExit) as exc_info,
    ):
        command_func(args)

    assert exc_info.value.code == 1
    _, err = capsys.readouterr()
    assert "Interactive terminal required" in err
    mock_get_sdk.assert_not_called()


def test_cli_run_tui_command_term_dumb_or_missing_exits(
    mock_sdk: MagicMock,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify CLI run_tui_command exits cleanly with code 1 when TERM is dumb or missing."""
    subparsers = MagicMock()
    mock_parser = MagicMock()
    subparsers.add_parser.return_value = mock_parser

    setup_parser(subparsers)
    command_func = mock_parser.set_defaults.call_args[1]["func"]

    args = argparse.Namespace(high_contrast=False, force=False)
    with (
        patch("imednet.cli.utils.context.get_sdk", return_value=mock_sdk) as mock_get_sdk,
        patch.dict("os.environ", {"TERM": "dumb"}, clear=True),
        patch("sys.stdout.isatty", return_value=True),
        patch("sys.stdin.isatty", return_value=True),
        pytest.raises(SystemExit) as exc_info,
    ):
        command_func(args)

    assert exc_info.value.code == 1
    _, err = capsys.readouterr()
    assert "Interactive terminal required" in err
    mock_get_sdk.assert_not_called()


def test_cli_run_tui_command_force_flag_bypasses(mock_sdk: MagicMock) -> None:
    """Verify CLI run_tui_command bypasses interactivity guard when --force is set."""
    subparsers = MagicMock()
    mock_parser = MagicMock()
    subparsers.add_parser.return_value = mock_parser

    setup_parser(subparsers)
    command_func = mock_parser.set_defaults.call_args[1]["func"]

    args = argparse.Namespace(high_contrast=False, force=True)
    with (
        patch("imednet.cli.utils.context.get_sdk", return_value=mock_sdk),
        patch("imednet_tui.cli.is_interactive_terminal", return_value=False),
        patch("imednet_tui.app.run_tui") as mock_run_tui,
    ):
        command_func(args)
        mock_run_tui.assert_called_once_with(mock_sdk, force=True)


def test_cli_run_tui_command_high_contrast_leaves_environ_unchanged(
    mock_sdk: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify CLI run_tui_command passes high_contrast=True without mutating os.environ."""
    monkeypatch.delenv("IMEDNET_HIGH_CONTRAST", raising=False)
    env_before = dict(os.environ)

    subparsers = MagicMock()
    mock_parser = MagicMock()
    subparsers.add_parser.return_value = mock_parser

    setup_parser(subparsers)
    command_func = mock_parser.set_defaults.call_args[1]["func"]

    args = argparse.Namespace(high_contrast=True, force=False)
    with (
        patch("imednet.cli.utils.context.get_sdk", return_value=mock_sdk),
        patch("imednet_tui.cli.is_interactive_terminal", return_value=True),
        patch("imednet_tui.app.run_tui") as mock_run_tui,
    ):
        command_func(args)
        mock_run_tui.assert_called_once_with(mock_sdk, force=False, high_contrast=True)
        assert "IMEDNET_HIGH_CONTRAST" not in os.environ
        assert dict(os.environ) == env_before


@pytest.mark.asyncio
async def test_job_monitor_bounded_concurrent_polling_duration_and_limit() -> None:
    """Verify tracked jobs execute concurrently within one round-trip window bounded by semaphore."""
    current_concurrent = 0
    max_concurrent_seen = 0
    lock = asyncio.Lock()
    all_in_flight = asyncio.Event()

    async def _get_job_async(study_key: str, batch_id: str) -> JobStatus:
        nonlocal current_concurrent, max_concurrent_seen
        assert study_key == "STUDY-CONCURRENT"
        async with lock:
            current_concurrent += 1
            max_concurrent_seen = max(max_concurrent_seen, current_concurrent)
            if current_concurrent == 5:
                all_in_flight.set()
        await asyncio.wait_for(all_in_flight.wait(), timeout=2.0)
        await asyncio.sleep(0.02)
        async with lock:
            current_concurrent -= 1
        return JobStatus(batch_id=batch_id, state=JobState.COMPLETED)

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.get_job = _get_job_async

    monitor = JobMonitor(sdk)
    monitor.current_study_key = "STUDY-CONCURRENT"
    job_ids = [f"BATCH-CONC-{i}" for i in range(5)]
    for jid in job_ids:
        monitor.track_job(jid)

    start = time.monotonic()
    await monitor.refresh_jobs()
    elapsed = time.monotonic() - start

    assert elapsed < 1.5
    assert max_concurrent_seen == JobMonitor.MAX_CONCURRENT_POLLS

    rendered = str(monitor.render())
    assert "Active & Recent Jobs (5)" in rendered
    for jid in job_ids:
        assert jid in rendered


@pytest.mark.asyncio
async def test_job_monitor_semaphore_bounds_maximum_concurrency() -> None:
    """Verify that tracking more than MAX_CONCURRENT_POLLS jobs never exceeds concurrency limit."""
    current_concurrent = 0
    max_concurrent_seen = 0
    lock = asyncio.Lock()

    async def _get_job_async(study_key: str, batch_id: str) -> JobStatus:
        nonlocal current_concurrent, max_concurrent_seen
        assert study_key == "STUDY-BOUND"
        async with lock:
            current_concurrent += 1
            max_concurrent_seen = max(max_concurrent_seen, current_concurrent)
        await asyncio.sleep(0.05)
        async with lock:
            current_concurrent -= 1
        return JobStatus(batch_id=batch_id, state=JobState.RUNNING)

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.get_job = _get_job_async

    monitor = JobMonitor(sdk)
    monitor.current_study_key = "STUDY-BOUND"
    job_ids = [f"BATCH-BOUND-{i}" for i in range(12)]
    for jid in job_ids:
        monitor.track_job(jid)

    await monitor.refresh_jobs()

    assert max_concurrent_seen == JobMonitor.MAX_CONCURRENT_POLLS


@pytest.mark.asyncio
async def test_job_monitor_partial_network_timeout_does_not_abort_batch(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Network timeout on one tracked job displays POLL_ERROR while sibling jobs succeed."""

    async def _get_job_async(study_key: str, batch_id: str) -> JobStatus:
        assert study_key == "STUDY-PARTIAL-FAIL"
        if batch_id == "BATCH-TIMEOUT":
            raise TimeoutError("Gateway timeout connecting to iMednet Jobs API")
        return JobStatus(batch_id=batch_id, state=JobState.COMPLETED)

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.get_job = _get_job_async

    monitor = JobMonitor(sdk)
    monitor.current_study_key = "STUDY-PARTIAL-FAIL"
    monitor.track_job("BATCH-OK-1")
    monitor.track_job("BATCH-TIMEOUT")
    monitor.track_job("BATCH-OK-2")

    with caplog.at_level(logging.WARNING, logger="imednet_tui"):
        await monitor.refresh_jobs()

    rendered = str(monitor.render())
    assert "Active & Recent Jobs (3)" in rendered
    assert "BATCH-OK-1" in rendered
    assert "BATCH-TIMEOUT" in rendered
    assert "BATCH-OK-2" in rendered
    assert "POLL_ERROR" in rendered
    assert "FAILED" not in rendered
    assert "Poll error: Gateway timeout connecting to iMednet Jobs API" in rendered
    assert "COMPLETED" in rendered

    timeout_entry = monitor._entries_for_study("STUDY-PARTIAL-FAIL")["BATCH-TIMEOUT"]
    assert timeout_entry.is_terminal is False
    assert timeout_entry.warning == "Poll error: Gateway timeout connecting to iMednet Jobs API"

    assert any("Failed to poll job BATCH-TIMEOUT" in record.message for record in caplog.records)


@pytest.mark.asyncio
async def test_job_monitor_preserves_registration_order() -> None:
    """Verify refresh_jobs preserves exact registration order despite varying completion times."""
    delays = {
        "BATCH-FIRST": 0.08,
        "BATCH-SECOND": 0.01,
        "BATCH-THIRD": 0.05,
    }

    async def _get_job_async(study_key: str, batch_id: str) -> JobStatus:
        assert study_key == "STUDY-ORDER"
        await asyncio.sleep(delays[batch_id])
        return JobStatus(batch_id=batch_id, state=JobState.COMPLETED)

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.get_job = _get_job_async

    monitor = JobMonitor(sdk)
    monitor.current_study_key = "STUDY-ORDER"
    for jid in ["BATCH-FIRST", "BATCH-SECOND", "BATCH-THIRD"]:
        monitor.track_job(jid)

    await monitor.refresh_jobs()

    rendered = str(monitor.render())
    pos1 = rendered.index("BATCH-FIRST")
    pos2 = rendered.index("BATCH-SECOND")
    pos3 = rendered.index("BATCH-THIRD")
    assert pos1 < pos2 < pos3


@pytest.mark.asyncio
async def test_job_monitor_sync_facade_bounded_concurrency() -> None:
    """Verify synchronous get_job() facade calls execute concurrently across worker threads."""
    barrier = threading.Barrier(5, timeout=2.0)

    def sync_get_job(study_key: str, batch_id: str) -> JobStatus:
        assert study_key == "STUDY-SYNC-CONC"
        barrier.wait()
        return JobStatus(batch_id=batch_id, state=JobState.RUNNING)

    sdk = MagicMock(spec=ImednetFacade)
    sdk.get_job = sync_get_job

    monitor = JobMonitor(sdk)
    monitor.current_study_key = "STUDY-SYNC-CONC"
    job_ids = [f"BATCH-SYNC-{i}" for i in range(5)]
    for jid in job_ids:
        monitor.track_job(jid)

    start = time.monotonic()
    await monitor.refresh_jobs()
    elapsed = time.monotonic() - start

    assert elapsed < 2.0
    rendered = str(monitor.render())
    assert "Active & Recent Jobs (5)" in rendered
    for jid in job_ids:
        assert jid in rendered


@pytest.mark.asyncio
async def test_subject_table_2500_study_issues_single_http_request_and_loads_all() -> None:
    """SubjectTable issues 1 HTTP request via ImednetSDK facade on a 2,500-item Study."""

    def _sites_initial_handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params.get("page", 0))
        size = int(request.url.params.get("size", 100))
        total = 150
        start = page * size
        count = max(0, min(size, total - start))
        total_pages = (total + size - 1) // size
        return httpx.Response(
            200,
            json={
                "data": [
                    {"siteId": start + i + 1, "siteName": f"Site {start + i + 1}"}
                    for i in range(count)
                ],
                "pagination": {
                    "page": page,
                    "size": size,
                    "totalPages": total_pages,
                    "totalItems": total,
                },
            },
        )

    def _subjects_initial_handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params.get("page", 0))
        size = int(request.url.params.get("size", 100))
        total = 2500
        start = page * size
        count = max(0, min(size, total - start))
        total_pages = (total + size - 1) // size
        data = [
            {
                "subjectId": start + idx + 1,
                "subjectKey": f"SUB-{start + idx + 1:04d}",
                "siteId": 1,
                "subjectStatus": "Enrolled",
                "dateCreated": "2026-02-01T00:00:00Z",
            }
            for idx in range(count)
        ]
        return httpx.Response(
            200,
            json={
                "data": data,
                "pagination": {
                    "page": page,
                    "size": size,
                    "totalPages": total_pages,
                    "totalItems": total,
                },
            },
        )

    with respx.mock(assert_all_called=False) as router:
        studies_route = router.get("https://api.test/api/v1/edc/studies").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": [{"studyKey": "LARGE-01", "studyName": "Large Trial"}],
                    "pagination": {"page": 0, "size": 101, "totalPages": 1, "totalItems": 1},
                },
            )
        )
        sites_route = router.get("https://api.test/api/v1/edc/studies/LARGE-01/sites").mock(
            side_effect=_sites_initial_handler
        )
        subjects_route = router.get("https://api.test/api/v1/edc/studies/LARGE-01/subjects").mock(
            side_effect=_subjects_initial_handler
        )

        sdk = ImednetSDK(
            api_key="test-key",  # pragma: allowlist secret
            security_key="test-secret",  # pragma: allowlist secret
            base_url="https://api.test",
        )

        app = ImednetTuiApp(sdk)
        async with app.run_test() as pilot:
            await _settle(pilot)
            assert studies_route.call_count == 1

            study_list = app.screen.query_one(StudyList)
            study_list.post_message(StudyList.StudySelected("LARGE-01", "Large Trial"))
            await _settle(pilot)

            assert subjects_route.call_count == 1
            assert sites_route.call_count == 1

            subject_table = app.screen.query_one(SubjectTable)
            assert subject_table.row_count == 100
            assert subject_table.truncated is True

            site_list = app.screen.query_one(SiteList)
            assert len(site_list.children) == 100
            assert site_list.truncated is True

            banner = app.screen.query_one("#truncation-notice", Static)
            assert "visible" in banner.classes
            assert "Showing first 100 subjects" in str(banner.render())
            subjects_box = app.screen.query_one("#subjects-box", Container)
            assert "100" in str(subjects_box.border_subtitle)

            # Replace routes with smaller 2-page total so Load All ('a') finishes fast
            sites_route.mock(
                side_effect=lambda req: httpx.Response(
                    200,
                    json={
                        "data": [
                            {"siteId": int(req.url.params["page"]) * 100 + i, "siteName": f"S{i}"}
                            for i in range(1, 51 if int(req.url.params["page"]) == 1 else 101)
                        ],
                        "pagination": {
                            "page": int(req.url.params["page"]),
                            "size": 100,
                            "totalPages": 2,
                        },
                    },
                )
            )
            subjects_route.mock(
                side_effect=lambda req: httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "subjectId": int(req.url.params["page"]) * 100 + i,
                                "siteId": 1,
                                "subjectStatus": "Enrolled",
                            }
                            for i in range(1, 21 if int(req.url.params["page"]) == 1 else 101)
                        ],
                        "pagination": {
                            "page": int(req.url.params["page"]),
                            "size": 100,
                            "totalPages": 2,
                        },
                    },
                )
            )

            await pilot.press("a")
            await _settle(pilot)

            assert subject_table.row_count == 120
            assert subject_table.truncated is False
            assert len(site_list.children) == 150
            assert site_list.truncated is False
            assert "visible" not in banner.classes
            assert subjects_box.border_subtitle == ""


@pytest.mark.asyncio
async def test_study_list_bounded_truncation_and_load_all() -> None:
    """Verify StudyList bounds initial studies to 100 items and action_load_all loads remaining."""
    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    many_studies = [
        MagicMock(study_name=f"Study {i}", study_key=f"ST-{i:03d}") for i in range(1, 136)
    ]

    async def _get_studies(**filters: Any) -> list[Any]:
        limit = filters.get("limit")
        return many_studies[:limit] if limit is not None else list(many_studies)

    sdk.get_studies = AsyncMock(side_effect=_get_studies)

    app = ImednetTuiApp(sdk)
    async with app.run_test() as pilot:
        await _settle(pilot)

        study_list = app.screen.query_one(StudyList)
        assert len(study_list.children) == 100
        assert study_list.truncated is True
        assert "Showing first 100 studies" in study_list.status_notice

        app.action_load_all()
        await _settle(pilot)

        assert len(study_list.children) == 135
        assert study_list.truncated is False
        assert study_list.status_notice == ""


@pytest.mark.asyncio
async def test_pilot_sync_simulation_sdk_selection_logs_refresh_and_contrast() -> None:
    """ImednetSDK(simulation_mode=True) loads Studies, Sites, and Site-filtered Subjects cleanly."""
    imednet_logger = logging.getLogger("imednet")
    saved_level = imednet_logger.level
    imednet_logger.setLevel(logging.WARNING)
    baseline_handlers = list(imednet_logger.handlers)

    try:
        with (
            ImednetSDK(simulation_mode=True) as sdk,
            patch("imednet_tui.app.asyncio.to_thread", wraps=asyncio.to_thread) as spy_to_thread,
        ):
            app = ImednetTuiApp(sdk)
            async with app.run_test() as pilot:
                await _settle(pilot)
                assert isinstance(app.screen, DashboardScreen)
                dashboard = app.screen

                study_list = dashboard.query_one(StudyList)
                assert len(study_list.children) >= 1
                study_list.focus()
                await pilot.pause()

                # Select first study via Enter
                await pilot.press("enter")
                await _settle(pilot)

                site_list = dashboard.query_one(SiteList)
                subject_table = dashboard.query_one(SubjectTable)
                job_monitor = dashboard.query_one(JobMonitor)
                assert dashboard.selected_study_key == "DEMO-STUDY"
                assert len(site_list.children) == 1
                assert subject_table.row_count == 1
                assert job_monitor.current_study_key == "DEMO-STUDY"

                # Select site via Enter -> filters subjects by site_id via ImednetFacade
                site_list.focus()
                await pilot.pause()
                await pilot.press("enter")
                await _settle(pilot)
                assert dashboard.selected_site_id == "102"
                assert subject_table.row_count == 1

                # Verify SDK logger routes into DashboardScreen.log_viewer
                imednet_logger.info("Sync simulation audit log")
                await pilot.pause()
                log_text = "\n".join(str(line) for line in dashboard.log_viewer.lines)
                assert "Selected Study: Demo Oncology Trial (DEMO-STUDY)" in log_text
                assert "Selected Site: North Site (ID: 102)" in log_text
                assert "Sync simulation audit log" in log_text

                # Verify 'r' refreshes studies and active panes
                with (
                    patch.object(
                        study_list, "load_studies", wraps=study_list.load_studies
                    ) as spy_studies,
                    patch.object(site_list, "load_sites", wraps=site_list.load_sites) as spy_sites,
                    patch.object(
                        subject_table, "load_subjects", wraps=subject_table.load_subjects
                    ) as spy_subjects,
                    patch.object(
                        job_monitor, "refresh_jobs", wraps=job_monitor.refresh_jobs
                    ) as spy_jobs,
                ):
                    await pilot.press("r")
                    await _settle(pilot)
                    spy_studies.assert_called_once()
                    spy_sites.assert_called_once_with("DEMO-STUDY")
                    spy_subjects.assert_called_once_with("DEMO-STUDY", "102")
                    spy_jobs.assert_called_once()

                # Verify 'h' toggles high-contrast styling without mutating os.environ
                studies_box = dashboard.query_one("#studies-box", Container)
                assert studies_box.styles.border.top[0] == "solid"
                await pilot.press("h")
                await pilot.pause()
                assert "high-contrast" in app.classes
                assert "high-contrast" in dashboard.classes
                assert studies_box.styles.border.top[0] == "heavy"
                assert "IMEDNET_HIGH_CONTRAST" not in os.environ

            # Sync facade calls were offloaded via asyncio.to_thread
            assert spy_to_thread.await_count >= 4

        # Verify TextualLogHandler detached and logger level restored on unmount
        remaining_textual_handlers = [
            h
            for h in imednet_logger.handlers
            if isinstance(h, TextualLogHandler) and h not in baseline_handlers
        ]
        assert remaining_textual_handlers == []
        assert imednet_logger.level == logging.WARNING
    finally:
        imednet_logger.setLevel(saved_level)


@pytest.mark.asyncio
async def test_pilot_sync_simulation_sdk_batch_launch_warnings_and_refresh() -> None:
    """Sync ImednetSDK --batch launch, #batch_id_input warnings, and 'r' refresh never deadlock."""
    imednet_logger = logging.getLogger("imednet")
    tui_logger = logging.getLogger("imednet_tui")
    saved_imednet_level = imednet_logger.level
    saved_tui_level = tui_logger.level

    async def _exercise() -> None:
        with ImednetSDK(simulation_mode=True) as sdk:
            app = ImednetTuiApp(
                sdk,
                study_key="DEMO-STUDY",
                batch_ids=["BATCH", "MISSING-BATCH"],
            )
            async with app.run_test(size=(100, 30)) as pilot:
                await _settle(pilot)
                assert isinstance(app.screen, DashboardScreen)
                dashboard = app.screen
                job_monitor = dashboard.query_one(JobMonitor)
                assert dashboard.selected_study_key == "DEMO-STUDY"
                assert job_monitor.current_study_key == "DEMO-STUDY"

                # Submit invalid and missing batch IDs through #batch_id_input to trigger
                # main-loop warnings concurrently with worker-thread HTTP RequestMonitor logs.
                batch_input = dashboard.query_one("#batch_id_input", Input)
                batch_input.focus()
                await pilot.pause()
                batch_input.value = "../bad-segment"
                await pilot.press("enter")
                await _settle(pilot)

                batch_input.value = "MISSING-INPUT-BATCH"
                await pilot.press("enter")
                await _settle(pilot)

                # Exit input focus and trigger full study/job refresh via 'r'
                await pilot.press("escape")
                await pilot.pause()
                await pilot.press("r")
                await _settle(pilot)

                log_text = "\n".join(str(line) for line in dashboard.log_viewer.lines)
                assert "http_request" in log_text
                assert "not found" in log_text.lower() or "invalid" in log_text.lower()

    try:
        await asyncio.wait_for(_exercise(), timeout=15.0)
    finally:
        imednet_logger.setLevel(saved_imednet_level)
        tui_logger.setLevel(saved_tui_level)


@pytest.mark.asyncio
async def test_textual_log_handler_cross_thread_sanitization_detach_and_closed_loop() -> None:
    """Worker-thread log records sanitize before delivery and safely ignore detached/closed state."""
    from imednet.spi.utils import SensitivityRegistry

    loop = asyncio.get_running_loop()
    app_thread_id = threading.get_ident()

    reg_study_a = SensitivityRegistry()
    reg_study_a.add_sensitive_key("customSecretField")
    reg_study_b = SensitivityRegistry()
    active_reg = reg_study_a

    class _FakeAttachedWidget(LogViewer):
        def __init__(self) -> None:
            super().__init__()
            self._attached = True
            self.written: list[str] = []

        @property
        def is_attached(self) -> bool:  # type: ignore[override]
            return self._attached

    widget = _FakeAttachedWidget()
    recorded: list[str] = []

    def _capture_write_lines(self: Any, lines: Any, scroll_end: Any = None) -> Any:
        recorded.extend(str(line) for line in lines)
        return self

    handler = TextualLogHandler(
        widget,
        registry_resolver=lambda: active_reg,
        loop=loop,
        app_thread_id=app_thread_id,
    )
    handler.setFormatter(logging.Formatter("%(message)s"))

    with patch.object(tui_app_mod.Log, "write_lines", _capture_write_lines):
        # Emit from a worker thread while Study A (masking customSecretField) is active,
        # then switch to Study B before the event loop runs the scheduled callback.
        done = threading.Event()

        def _worker_log() -> None:
            rec = logging.LogRecord(
                name="imednet.test",
                level=logging.INFO,
                pathname=__file__,
                lineno=1,
                msg="payload customSecretField=TOP-SECRET-123",
                args=(),
                exc_info=None,
            )
            handler.emit(rec)
            done.set()

        worker = threading.Thread(target=_worker_log)
        worker.start()
        assert done.wait(timeout=5.0)
        worker.join(timeout=5.0)

        # Switch active registry before event loop drains call_soon_threadsafe
        active_reg = reg_study_b
        await asyncio.sleep(0)

        assert len(recorded) == 1
        assert "TOP-SECRET-123" not in recorded[0]
        assert "***MASKED***" in recorded[0]

        # Detached widget ignores scheduled delivery
        widget._attached = False
        done.clear()
        worker2 = threading.Thread(target=_worker_log)
        worker2.start()
        assert done.wait(timeout=5.0)
        worker2.join(timeout=5.0)
        await asyncio.sleep(0)
        assert len(recorded) == 1

    # Closed loop does not raise RuntimeError
    closed_loop = asyncio.new_event_loop()
    closed_loop.close()
    closed_handler = TextualLogHandler(
        widget,
        registry_resolver=lambda: reg_study_a,
        loop=closed_loop,
        app_thread_id=app_thread_id,
    )
    closed_errors: list[BaseException] = []

    def _worker_closed() -> None:
        try:
            rec = logging.LogRecord(
                name="imednet.test",
                level=logging.INFO,
                pathname=__file__,
                lineno=1,
                msg="after close",
                args=(),
                exc_info=None,
            )
            closed_handler.emit(rec)
        except BaseException as exc:  # pragma: no cover
            closed_errors.append(exc)

    worker3 = threading.Thread(target=_worker_closed)
    worker3.start()
    worker3.join(timeout=5.0)
    assert closed_errors == []

    # DashboardScreen.active_phi_registry skips query_one on worker threads
    with ImednetSDK(simulation_mode=True) as sdk:
        screen = DashboardScreen(sdk, initial_study_key="DEMO-STUDY")
        screen._app_thread_id = app_thread_id
        with patch.object(screen, "query_one", side_effect=AssertionError("must not query_one")):
            worker_reg: list[Any] = []

            def _worker_registry() -> None:
                worker_reg.append(screen.active_phi_registry())

            t_reg = threading.Thread(target=_worker_registry)
            t_reg.start()
            t_reg.join(timeout=5.0)
            assert len(worker_reg) == 1


@pytest.mark.asyncio
async def test_pilot_async_simulation_sdk_selection_logs_refresh_and_zero_to_thread() -> None:
    """AsyncImednetSDK(simulation_mode=True) executes with zero asyncio.to_thread invocations."""
    imednet_logger = logging.getLogger("imednet")
    saved_level = imednet_logger.level
    imednet_logger.setLevel(logging.WARNING)
    baseline_handlers = list(imednet_logger.handlers)

    try:
        async with AsyncImednetSDK(simulation_mode=True) as sdk:
            created_job = await sdk.create_record(
                "DEMO-STUDY",
                [{"formKey": "DEMO_FORM", "siteId": 999, "data": {"AGE": 45}}],
            )
            with patch(
                "imednet_tui.app.asyncio.to_thread",
                wraps=asyncio.to_thread,
            ) as spy_to_thread:
                app = ImednetTuiApp(sdk)
                async with app.run_test() as pilot:
                    await _settle(pilot)
                    assert isinstance(app.screen, DashboardScreen)
                    dashboard = app.screen

                    study_list = dashboard.query_one(StudyList)
                    assert len(study_list.children) >= 1
                    study_list.focus()
                    await pilot.pause()

                    # Select study via Enter -> awaits AsyncImednetFacade coroutines directly
                    await pilot.press("enter")
                    await _settle(pilot)

                    site_list = dashboard.query_one(SiteList)
                    subject_table = dashboard.query_one(SubjectTable)
                    job_monitor = dashboard.query_one(JobMonitor)
                    assert dashboard.selected_study_key == "DEMO-STUDY"
                    assert len(site_list.children) == 1
                    # Study has 2 subjects (initial subject on site 102 + synthesized record subject)
                    assert subject_table.row_count == 2
                    assert job_monitor.current_study_key == "DEMO-STUDY"

                    # Track simulated job on AsyncImednetSDK
                    if created_job.batch_id:
                        job_monitor.track_job(created_job.batch_id)
                        await _settle(pilot)
                        assert created_job.batch_id in str(job_monitor.render())

                    # Select site via Enter -> filters down to the 1 subject on site 102
                    site_list.focus()
                    await pilot.pause()
                    await pilot.press("enter")
                    await _settle(pilot)
                    assert dashboard.selected_site_id == "102"
                    assert subject_table.row_count == 1

                    imednet_logger.info("Async simulation audit log")
                    await pilot.pause()
                    log_text = "\n".join(str(line) for line in dashboard.log_viewer.lines)
                    assert "Async simulation audit log" in log_text

                    # Refresh via 'r', Load All via 'a', and toggle contrast via 'h'
                    await pilot.press("r")
                    await _settle(pilot)
                    assert subject_table.row_count == 1

                    await pilot.press("a")
                    await _settle(pilot)
                    assert subject_table.row_count == 1

                    await pilot.press("h")
                    await pilot.pause()
                    studies_box = dashboard.query_one("#studies-box", Container)
                    assert "high-contrast" in dashboard.classes
                    assert studies_box.styles.border.top[0] == "heavy"
                    assert "IMEDNET_HIGH_CONTRAST" not in os.environ

                # Crucial Acceptance Criterion 1: ZERO asyncio.to_thread invocations!
                assert spy_to_thread.call_count == 0
                assert spy_to_thread.await_count == 0

        remaining_textual_handlers = [
            h
            for h in imednet_logger.handlers
            if isinstance(h, TextualLogHandler) and h not in baseline_handlers
        ]
        assert remaining_textual_handlers == []
        assert imednet_logger.level == logging.WARNING
    finally:
        from imednet.simulation import reset_default_simulation_state

        reset_default_simulation_state()
        imednet_logger.setLevel(saved_level)


@pytest.mark.asyncio
async def test_pilot_simulation_my_study_site_filter_and_cross_study_job_isolation() -> None:
    """Selecting Main Site (103) in MY_STUDY keeps matching Subjects and isolates cross-Study Jobs."""
    from imednet.simulation import SimulationState, SimulationTransport

    sim_state = SimulationState()
    transport = SimulationTransport(state=sim_state)

    async with AsyncImednetSDK(simulation_mode=True, transport=transport) as sdk:
        study_batch = await sdk.create_record(
            "STUDY",
            [{"subjectKey": "SUB1", "formKey": "F_VS", "data": {"V_WEIGHT": 71.0}}],
        )
        assert study_batch.batch_id is not None

        # Advance JOB-1002 to COMPLETED in DEMO-STUDY before inspecting MY_STUDY
        polled_demo = await sdk.jobs.poll("DEMO-STUDY", "JOB-1002", interval=0.001, timeout=5.0)
        assert str(polled_demo.state) == "COMPLETED"

        app = ImednetTuiApp(sdk, study_key="MY_STUDY")
        async with app.run_test() as pilot:
            await _settle(pilot)
            assert isinstance(app.screen, DashboardScreen)
            dashboard = app.screen
            site_list = dashboard.query_one(SiteList)
            subject_table = dashboard.query_one(SubjectTable)
            job_monitor = dashboard.query_one(JobMonitor)

            assert dashboard.selected_study_key == "MY_STUDY"
            assert len(site_list.children) == 1
            assert subject_table.row_count == 1

            # Select Main Site (103) via Enter -> retains matching MY_STUDY subject
            site_list.focus()
            await pilot.pause()
            await pilot.press("enter")
            await _settle(pilot)
            assert dashboard.selected_site_id == "103"
            assert subject_table.row_count == 1
            assert str(subject_table.get_row_at(0)[0]) == "SUB1"
            assert str(subject_table.get_row_at(0)[1]) == "Main Site"

            # Foreign STUDY BATCH-* job resolves to NOT_FOUND in MY_STUDY, while JOB-1002 stays RUNNING (50%)
            job_monitor.track_job(study_batch.batch_id)
            job_monitor.track_job("JOB-1002")
            await _settle(pilot)

            job_table = job_monitor.query_one(JobTable)
            rows_by_batch = {
                str(job_table.get_row_at(idx)[0]): [str(cell) for cell in job_table.get_row_at(idx)]
                for idx in range(job_table.row_count)
            }
            assert rows_by_batch[study_batch.batch_id][1] == "NOT_FOUND"
            assert rows_by_batch["JOB-1002"][1] == "RUNNING"
            assert rows_by_batch["JOB-1002"][2] == "50%"


@pytest.mark.asyncio
async def test_pilot_dotted_and_colliding_keys_preserve_raw_sdk_keys() -> None:
    """Verify STUDY.01/STUDY_01 and SITE.01/SITE_01 deduplicate DOM IDs and preserve raw keys."""
    sdk = MagicMock(spec=ImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")

    study_dot = MagicMock(study_key="STUDY.01", study_name="Dotted Study")
    study_under = MagicMock(study_key="STUDY_01", study_name="Underscore Study")
    sdk.get_studies = MagicMock(side_effect=lambda **_kw: [study_dot, study_under])

    site_dot = MagicMock(site_id="SITE.01", site_name="Dotted Site")
    site_under = MagicMock(site_id="SITE_01", site_name="Underscore Site")
    sdk.get_sites = MagicMock(side_effect=lambda _key, **_kw: [site_dot, site_under])

    subj_dot = MagicMock(
        subject_id="SUB-01",
        site_id="SITE.01",
        subject_status="Enrolled",
        date_created="2026-04-01",
    )
    subj_under = MagicMock(
        subject_id="SUB-02",
        site_id="SITE_01",
        subject_status="Screened",
        date_created="2026-04-02",
    )

    def _get_subjects(_key: str, **filters: Any) -> list[Any]:
        sid = filters.get("site_id")
        if sid == "SITE.01":
            return [subj_dot]
        if sid == "SITE_01":
            return [subj_under]
        return [subj_dot, subj_under]

    sdk.get_subjects = MagicMock(side_effect=_get_subjects)

    app = ImednetTuiApp(sdk)
    async with app.run_test() as pilot:
        await _settle(pilot)
        assert isinstance(app.screen, DashboardScreen)
        dashboard = app.screen

        study_list = dashboard.query_one(StudyList)
        study_dom_ids = [child.id for child in study_list.children]
        assert study_dom_ids == ["study-STUDY_01", "study-STUDY_01-2"]

        # Select STUDY.01 via Enter
        study_list.focus()
        await pilot.pause()
        await pilot.press("enter")
        await _settle(pilot)

        assert sdk.get_sites.call_args.args == ("STUDY.01",)
        assert sdk.get_subjects.call_args.args == ("STUDY.01",)

        site_list = dashboard.query_one(SiteList)
        site_dom_ids = [child.id for child in site_list.children]
        assert site_dom_ids == ["site-SITE_01", "site-SITE_01-2"]

        # Select SITE.01 via Enter
        site_list.focus()
        await pilot.pause()
        await pilot.press("enter")
        await _settle(pilot)
        assert sdk.get_subjects.call_args.args == ("STUDY.01",)
        assert sdk.get_subjects.call_args.kwargs.get("site_id") == "SITE.01"

        subject_table = dashboard.query_one(SubjectTable)
        assert subject_table.row_count == 1
        assert str(subject_table.get_row_at(0)[0]) == "SUB-01"

        # Move down to colliding SITE_01 and select via Enter
        await pilot.press("down", "enter")
        await _settle(pilot)
        assert sdk.get_subjects.call_args.args == ("STUDY.01",)
        assert sdk.get_subjects.call_args.kwargs.get("site_id") == "SITE_01"
        assert str(subject_table.get_row_at(0)[0]) == "SUB-02"

        # Move down in StudyList to colliding STUDY_01 and select via Enter
        study_list.focus()
        await pilot.pause()
        await pilot.press("down", "enter")
        await _settle(pilot)
        assert sdk.get_sites.call_args.args == ("STUDY_01",)


@pytest.mark.asyncio
async def test_async_sdk_bounded_initial_fetch_site_filter_and_load_all() -> None:
    """AsyncImednetSDK TUI bounds initial fetch to 1 request, filters by site_id, and loads all."""

    def _paged_subjects(req: httpx.Request) -> httpx.Response:
        page_idx = int(req.url.params.get("page", 0))
        req_size = int(req.url.params.get("size", 100))
        filter_param = req.url.params.get("filter", "")
        if "siteId==10" in filter_param:
            rows = [
                {
                    "subjectId": 1,
                    "subjectKey": "ASUB-1",
                    "siteId": 10,
                    "subjectStatus": "Screened",
                    "dateCreated": "2026-03-01T00:00:00Z",
                }
            ]
            return httpx.Response(
                200,
                json={
                    "data": rows,
                    "pagination": {"page": 0, "size": req_size, "totalPages": 1, "totalItems": 1},
                },
            )

        total = 135
        offset = page_idx * req_size
        batch_len = max(0, min(req_size, total - offset))
        total_pages = (total + req_size - 1) // req_size
        rows = [
            {
                "subjectId": offset + n,
                "subjectKey": f"ASUB-{offset + n}",
                "siteId": 10,
                "subjectStatus": "Screened",
                "dateCreated": "2026-03-01T00:00:00Z",
            }
            for n in range(1, batch_len + 1)
        ]
        return httpx.Response(
            200,
            json={
                "data": rows,
                "pagination": {
                    "page": page_idx,
                    "size": req_size,
                    "totalPages": total_pages,
                    "totalItems": total,
                },
            },
        )

    with respx.mock(assert_all_called=False) as router:
        router.get("https://api.async-tui.test/api/v1/edc/studies").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": [{"studyKey": "ASYNC-01", "studyName": "Async Study"}],
                    "pagination": {"page": 0, "size": 101, "totalPages": 1},
                },
            )
        )
        router.get("https://api.async-tui.test/api/v1/edc/studies/ASYNC-01/sites").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": [{"siteId": 10, "siteName": "Async Site"}],
                    "pagination": {"page": 0, "size": 101, "totalPages": 1},
                },
            )
        )
        subj_route = router.get(
            "https://api.async-tui.test/api/v1/edc/studies/ASYNC-01/subjects"
        ).mock(side_effect=_paged_subjects)

        async with AsyncImednetSDK(
            api_key="async-key",  # pragma: allowlist secret
            security_key="async-secret",  # pragma: allowlist secret
            base_url="https://api.async-tui.test",
        ) as async_sdk:
            with patch(
                "imednet_tui.app.asyncio.to_thread",
                wraps=asyncio.to_thread,
            ) as spy_to_thread:
                app = ImednetTuiApp(async_sdk)
                async with app.run_test() as pilot:
                    await _settle(pilot)
                    study_view = app.screen.query_one(StudyList)
                    study_view.post_message(StudyList.StudySelected("ASYNC-01", "Async Study"))
                    await _settle(pilot)

                    assert subj_route.call_count == 1
                    assert dict(subj_route.calls[0].request.url.params) == {
                        "page": "0",
                        "size": "101",
                    }
                    subj_table = app.screen.query_one(SubjectTable)
                    assert subj_table.row_count == 100
                    assert subj_table.truncated is True

                    await pilot.press("a")
                    await _settle(pilot)

                    assert subj_table.row_count == 135
                    assert subj_table.truncated is False

                    # Selecting a site filters directly via site_id -> filter=siteId==10
                    site_view = app.screen.query_one(SiteList)
                    site_view.post_message(SiteList.SiteSelected("10", "Async Site"))
                    await _settle(pilot)
                    assert subj_table.row_count == 1
                    assert "siteId==10" in subj_route.calls[-1].request.url.params.get("filter", "")

                assert spy_to_thread.call_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("viewport", [(80, 24), (100, 30), (120, 40)])
async def test_jobs_tab_positive_content_height_across_viewports(viewport: tuple[int, int]) -> None:
    """Acceptance Criterion 1 & Req 1/8: Jobs tab and table have positive visible height across viewports."""
    from textual.widgets import Input, Static, TabbedContent, TabPane

    from imednet_tui.app import JobTable

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    study = MagicMock(study_key="VP-STUDY", study_name="Viewport Study")
    sdk.get_studies = AsyncMock(return_value=[study])
    sdk.get_sites = AsyncMock(return_value=[])
    sdk.get_subjects = AsyncMock(return_value=[])

    app = ImednetTuiApp(sdk)
    async with app.run_test(size=viewport) as pilot:
        await _settle(pilot)

        bottom_pane = app.screen.query_one("#bottom-pane", TabbedContent)
        jobs_tab = app.screen.query_one("#jobs-tab", TabPane)
        job_monitor = app.screen.query_one(JobMonitor)
        batch_input = app.screen.query_one("#batch_id_input", Input)
        notice = app.screen.query_one("#job_monitor_notice", Static)
        job_table = app.screen.query_one("#job_table", JobTable)

        assert bottom_pane.size.height > 0
        assert jobs_tab.content_size.height > 0
        assert job_monitor.content_size.height > 0
        assert batch_input.size.height > 0
        assert job_table.content_size.height > 0

        # Select study with zero tracked jobs and verify empty-view prompt & positive heights
        study_list = app.screen.query_one(StudyList)
        study_list.post_message(StudyList.StudySelected("VP-STUDY", "Viewport Study"))
        await _settle(pilot)

        notice_rendered = str(notice.render())
        assert "No jobs tracked yet." in notice_rendered
        assert "Enter batch ID(s) above" in notice_rendered
        assert len(notice_rendered) < 74
        assert job_monitor.content_size.height > 0
        assert job_table.content_size.height > 0


@pytest.mark.asyncio
async def test_launch_tui_with_initial_study_and_batches_polls_and_renders_table() -> None:
    """Acceptance Criterion 2 & Req 2/5: Launching with study and batch options selects study and polls."""
    from textual.widgets import TabbedContent

    from imednet_tui.app import JobTable

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    s1 = MagicMock(study_key="STUDY-ALPHA", study_name="Alpha Study")
    s2 = MagicMock(study_key="STUDY-BETA", study_name="Beta Study")
    sdk.get_studies = AsyncMock(return_value=[s1, s2])
    sdk.get_sites = AsyncMock(return_value=[])
    sdk.get_subjects = AsyncMock(return_value=[])

    jobs_by_id = {
        "BATCH-01": JobStatus(
            batch_id="BATCH-01",
            state=JobState.RUNNING,
            progress=45,
            total_records=120,
            failed_records=2,
            date_created="2026-05-01T10:00:00Z",
        ),
        "BATCH-02": JobStatus(
            batch_id="BATCH-02",
            state=JobState.COMPLETED,
            progress=100,
            total_records=80,
            failed_records=0,
            date_created="2026-05-01T09:30:00Z",
        ),
    }
    sdk.get_job = AsyncMock(side_effect=lambda sk, bid: jobs_by_id[bid])

    app = ImednetTuiApp(
        sdk,
        study_key="STUDY-BETA",
        batch_ids=["BATCH-01", "BATCH-02"],
    )
    async with app.run_test(size=(100, 30)) as pilot:
        await _settle(pilot)

        assert isinstance(app.screen, DashboardScreen)
        assert app.screen.selected_study_key == "STUDY-BETA"

        study_list = app.screen.query_one(StudyList)
        assert study_list.index == 1

        bottom_pane = app.screen.query_one("#bottom-pane", TabbedContent)
        assert bottom_pane.active == "jobs-tab"

        job_table = app.screen.query_one("#job_table", JobTable)
        assert job_table.row_count == 2
        row0 = [str(c) for c in job_table.get_row_at(0)]
        row1 = [str(c) for c in job_table.get_row_at(1)]
        assert row0 == ["BATCH-01", "RUNNING", "45%", "120", "2", "2026-05-01T10:00:00Z"]
        assert row1 == ["BATCH-02", "COMPLETED", "100%", "80", "0", "2026-05-01T09:30:00Z"]


def test_run_tui_forwards_study_key_and_batch_ids(mock_sdk: MagicMock) -> None:
    """Verify run_tui passes study_key, batch_ids, and high_contrast into ImednetTuiApp."""
    with (
        patch("imednet_tui.app.is_interactive_terminal", return_value=True),
        patch.object(ImednetTuiApp, "run") as mock_run,
    ):
        captured: list[ImednetTuiApp] = []
        orig_init = ImednetTuiApp.__init__

        def spy_init(self: ImednetTuiApp, *args: Any, **kwargs: Any) -> None:
            orig_init(self, *args, **kwargs)
            captured.append(self)

        with patch.object(ImednetTuiApp, "__init__", spy_init):
            run_tui(
                mock_sdk,
                high_contrast=True,
                study_key="STUDY-CLI",
                batch_ids=["B-1", "B-2"],
            )

        mock_run.assert_called_once()
        assert len(captured) == 1
        assert captured[0].initial_study_key == "STUDY-CLI"
        assert captured[0].initial_batch_ids == ["B-1", "B-2"]
        assert captured[0].high_contrast_enabled is True


@pytest.mark.asyncio
async def test_inline_batch_input_suppresses_shortcuts_and_polls_immediately() -> None:
    """Acceptance Criteria 3 & 4: Focused batch input types q/d/h/r/a and polls immediately on Enter."""
    from textual.widgets import Input

    from imednet_tui.app import JobTable

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    sdk.get_studies = AsyncMock(
        return_value=[MagicMock(study_key="STUDY-INP", study_name="Input Study")]
    )
    sdk.get_sites = AsyncMock(return_value=[])
    sdk.get_subjects = AsyncMock(return_value=[])
    sdk.get_job = AsyncMock(
        side_effect=lambda sk, bid: JobStatus(
            batch_id=bid,
            state=JobState.COMPLETED,
            progress=100,
            total_records=25,
            failed_records=3,
            date_created="2026-06-01T12:00:00Z",
        )
    )

    app = ImednetTuiApp(sdk, study_key="STUDY-INP")
    async with app.run_test(size=(100, 30)) as pilot:
        await _settle(pilot)

        batch_input = app.screen.query_one("#batch_id_input", Input)
        job_table = app.screen.query_one("#job_table", JobTable)

        # Submit while no text entered does nothing and returns focus to #job_table
        batch_input.focus()
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert job_table.row_count == 0
        assert app.focused is job_table

        initial_dark = app.theme
        initial_hc = app.high_contrast_enabled

        # Re-focus #batch_id_input and verify check_action suppresses single-key shortcuts
        batch_input.focus()
        await pilot.pause()
        assert app.check_action("quit", ()) is False
        assert app.check_action("toggle_dark", ()) is False
        assert app.check_action("toggle_high_contrast", ()) is False
        assert app.check_action("refresh_data", ()) is False
        assert app.check_action("load_all", ()) is False

        # Press q, d, h, r, a inside the focused batch input
        for ch in "qdhra-batch-1, qdrh-batch-2":
            await pilot.press(ch)
        await pilot.pause()

        assert app.is_running is True
        assert app.theme == initial_dark
        assert app.high_contrast_enabled == initial_hc
        assert batch_input.value == "qdhra-batch-1, qdrh-batch-2"

        # Submit batch IDs via Enter
        await pilot.press("enter")
        await _settle(pilot)

        assert batch_input.value == ""
        assert job_table.row_count == 2
        row0 = [str(c) for c in job_table.get_row_at(0)]
        row1 = [str(c) for c in job_table.get_row_at(1)]
        assert row0 == ["qdhra-batch-1", "COMPLETED", "100%", "25", "3", "2026-06-01T12:00:00Z"]
        assert row1 == ["qdrh-batch-2", "COMPLETED", "100%", "25", "3", "2026-06-01T12:00:00Z"]

        # Valid submit returns focus to JobTable so single-key shortcuts work immediately
        assert app.focused is job_table
        assert app.check_action("toggle_high_contrast", ()) is True
        await pilot.press("h")
        await pilot.pause()
        assert app.high_contrast_enabled is True


@pytest.mark.asyncio
async def test_study_switching_isolates_tracked_batches_and_retains_prior_list() -> None:
    """Acceptance Criterion 5 & Req 6: Study switching isolates batch lists and never polls foreign IDs."""
    from textual.widgets import Input

    from imednet_tui.app import JobTable

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    s1 = MagicMock(study_key="STUDY-ONE", study_name="Study One")
    s2 = MagicMock(study_key="STUDY-TWO", study_name="Study Two")
    sdk.get_studies = AsyncMock(return_value=[s1, s2])
    sdk.get_sites = AsyncMock(return_value=[])
    sdk.get_subjects = AsyncMock(return_value=[])

    polled_pairs: list[tuple[str, str]] = []

    async def mock_get(study_key: str, batch_id: str) -> JobStatus:
        polled_pairs.append((study_key, batch_id))
        return JobStatus(
            batch_id=batch_id,
            state=JobState.RUNNING,
            progress=30,
            total_records=10,
            failed_records=0,
            date_created="2026-06-02T08:00:00Z",
        )

    sdk.get_job = mock_get

    app = ImednetTuiApp(sdk, study_key="STUDY-ONE")
    async with app.run_test(size=(100, 30)) as pilot:
        await _settle(pilot)

        batch_input = app.screen.query_one("#batch_id_input", Input)
        job_table = app.screen.query_one("#job_table", JobTable)
        study_list = app.screen.query_one(StudyList)

        # Register two jobs in STUDY-ONE
        batch_input.focus()
        await pilot.pause()
        batch_input.value = "S1-BATCH-A, S1-BATCH-B"
        await pilot.press("enter")
        await _settle(pilot)

        assert job_table.row_count == 2
        assert [str(job_table.get_row_at(0)[0]), str(job_table.get_row_at(1)[0])] == [
            "S1-BATCH-A",
            "S1-BATCH-B",
        ]

        # Switch to STUDY-TWO: must show empty table and must NOT poll S1 batches under STUDY-TWO
        study_list.post_message(StudyList.StudySelected("STUDY-TWO", "Study Two"))
        await _settle(pilot)

        assert job_table.row_count == 0
        assert ("STUDY-TWO", "S1-BATCH-A") not in polled_pairs
        assert ("STUDY-TWO", "S1-BATCH-B") not in polled_pairs

        # Add a job in STUDY-TWO
        batch_input.focus()
        await pilot.pause()
        batch_input.value = "S2-BATCH-ONLY"
        await pilot.press("enter")
        await _settle(pilot)

        assert job_table.row_count == 1
        assert str(job_table.get_row_at(0)[0]) == "S2-BATCH-ONLY"
        assert ("STUDY-ONE", "S2-BATCH-ONLY") not in polled_pairs

        # Return to STUDY-ONE: prior tracked jobs are preserved and displayed
        study_list.post_message(StudyList.StudySelected("STUDY-ONE", "Study One"))
        await _settle(pilot)

        assert job_table.row_count == 2
        assert [str(job_table.get_row_at(0)[0]), str(job_table.get_row_at(1)[0])] == [
            "S1-BATCH-A",
            "S1-BATCH-B",
        ]


@pytest.mark.asyncio
async def test_terminal_jobs_stop_polling_and_pause_timer() -> None:
    """Acceptance Criterion 6 & Req 7: Terminal jobs stop polling and pause background refresh timer."""
    from imednet_tui.app import JobTable

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    sdk.get_studies = AsyncMock(
        return_value=[MagicMock(study_key="STUDY-TERM", study_name="Terminal Study")]
    )
    sdk.get_sites = AsyncMock(return_value=[])
    sdk.get_subjects = AsyncMock(return_value=[])

    call_counts = {"BATCH-ACTIVE": 0, "BATCH-FINISHED": 0}

    async def mock_get(study_key: str, batch_id: str) -> JobStatus:
        call_counts[batch_id] += 1
        if batch_id == "BATCH-FINISHED":
            return JobStatus(
                batch_id=batch_id,
                state=JobState.COMPLETED,
                progress=100,
                total_records=40,
                failed_records=0,
                date_created="2026-06-03T10:00:00Z",
            )
        # BATCH-ACTIVE is RUNNING on poll 1, then transitions to COMPLETED on poll 2
        if call_counts[batch_id] == 1:
            return JobStatus(
                batch_id=batch_id,
                state=JobState.RUNNING,
                progress=50,
                total_records=40,
                failed_records=0,
                date_created="2026-06-03T10:05:00Z",
            )
        return JobStatus(
            batch_id=batch_id,
            state=JobState.COMPLETED,
            progress=100,
            total_records=40,
            failed_records=1,
            date_created="2026-06-03T10:05:00Z",
        )

    sdk.get_job = mock_get

    app = ImednetTuiApp(
        sdk,
        study_key="STUDY-TERM",
        batch_ids=["BATCH-ACTIVE", "BATCH-FINISHED"],
    )
    async with app.run_test(size=(100, 30)) as pilot:
        await _settle(pilot)

        job_monitor = app.screen.query_one(JobMonitor)
        job_table = app.screen.query_one("#job_table", JobTable)

        # Poll 1: BATCH-ACTIVE is RUNNING, BATCH-FINISHED is COMPLETED -> timer remains active
        assert call_counts == {"BATCH-ACTIVE": 1, "BATCH-FINISHED": 1}
        assert job_monitor.timer is not None
        assert job_monitor.is_polling_active is True

        # Replace interval with a fast 0.05s timer to verify real background timer ticks!
        job_monitor.timer.stop()
        job_monitor.timer = job_monitor.set_interval(0.05, job_monitor.refresh_jobs, pause=False)

        # Wait deterministically for the timer tick that transitions BATCH-ACTIVE to COMPLETED
        for _ in range(40):
            await asyncio.sleep(0.03)
            await _settle(pilot)
            if not job_monitor.is_polling_active:
                break

        # Only BATCH-ACTIVE was polled on tick 2 (BATCH-FINISHED was already terminal!)
        assert call_counts == {"BATCH-ACTIVE": 2, "BATCH-FINISHED": 1}

        # Now every tracked job is terminal -> background timer automatically paused itself!
        assert job_monitor.is_polling_active is False
        assert [str(c) for c in job_table.get_row_at(0)] == [
            "BATCH-ACTIVE",
            "COMPLETED",
            "100%",
            "40",
            "1",
            "2026-06-03T10:05:00Z",
        ]

        # Wait through multiple 0.05s timer intervals: zero additional job requests are sent!
        await asyncio.sleep(0.15)
        await _settle(pilot)
        await job_monitor.refresh_jobs()
        assert call_counts == {"BATCH-ACTIVE": 2, "BATCH-FINISHED": 1}


@pytest.mark.asyncio
async def test_more_than_15_jobs_rendered_and_keyboard_scrollable() -> None:
    """Acceptance Criterion 7 & Req 4: >15 jobs render without truncation and scroll via keyboard."""
    from textual.widgets import Input

    from imednet_tui.app import JobTable

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    sdk.get_studies = AsyncMock(
        return_value=[MagicMock(study_key="STUDY-MANY", study_name="Many Jobs Study")]
    )
    sdk.get_sites = AsyncMock(return_value=[])
    sdk.get_subjects = AsyncMock(return_value=[])

    batch_ids = [f"BATCH-{idx:02d}" for idx in range(1, 23)]  # 22 jobs (> 15)
    sdk.get_job = AsyncMock(
        side_effect=lambda sk, bid: JobStatus(
            batch_id=bid,
            state=JobState.COMPLETED,
            progress=100,
            total_records=10 + int(bid.split("-")[1]),
            failed_records=int(bid.split("-")[1]) % 2,
            date_created="2026-06-04T11:00:00Z",
        )
    )

    app = ImednetTuiApp(sdk, study_key="STUDY-MANY", batch_ids=batch_ids)
    async with app.run_test(size=(100, 30)) as pilot:
        await _settle(pilot)

        job_monitor = app.screen.query_one(JobMonitor)
        batch_input = app.screen.query_one("#batch_id_input", Input)
        job_table = app.screen.query_one("#job_table", JobTable)

        assert job_table.row_count == 22
        rendered_summary = str(job_monitor.render())
        for bid in batch_ids:
            assert bid in rendered_summary

        # Focus batch_input, press Tab to move into JobTable, and scroll to the 22nd row via Down arrow
        batch_input.focus()
        await pilot.pause()
        await pilot.press("tab")
        await pilot.pause()
        assert app.focused is job_table
        assert job_table.cursor_row == 0

        for _ in range(21):
            await pilot.press("down")
        await pilot.pause()

        assert job_table.cursor_row == 21
        last_row = [str(c) for c in job_table.get_row_at(21)]
        assert last_row[0] == "BATCH-22"
        assert last_row[3] == "32"
        assert last_row[4] == "0"


@pytest.mark.asyncio
async def test_batch_submission_without_study_stages_queued_and_pending_cli_batches_attach() -> (
    None
):
    """Verify submitting valid batch IDs before study selection stages QUEUED rows and attaches on select."""
    from textual.widgets import Input

    from imednet_tui.app import JobTable

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    sdk.get_studies = AsyncMock(
        return_value=[MagicMock(study_key="STUDY-DEFER", study_name="Deferred Study")]
    )
    sdk.get_sites = AsyncMock(return_value=[])
    sdk.get_subjects = AsyncMock(return_value=[])
    sdk.get_job = AsyncMock(
        side_effect=lambda sk, bid: JobStatus(batch_id=bid, state=JobState.COMPLETED, progress=100)
    )

    app = ImednetTuiApp(sdk, batch_ids=["PENDING-BATCH-1"])
    async with app.run_test(size=(100, 30)) as pilot:
        await _settle(pilot)

        # Before selecting a study, no poll happens and submitting in Input stages QUEUED entry
        sdk.get_job.assert_not_called()
        batch_input = app.screen.query_one("#batch_id_input", Input)
        job_table = app.screen.query_one("#job_table", JobTable)
        batch_input.focus()
        await pilot.pause()
        batch_input.value = "EARLY-BATCH"
        await pilot.press("enter")
        await _settle(pilot)
        assert batch_input.value == ""
        sdk.get_job.assert_not_called()
        assert job_table.row_count == 2
        assert [str(c) for c in job_table.get_row_at(0)[:2]] == ["PENDING-BATCH-1", "QUEUED"]
        assert [str(c) for c in job_table.get_row_at(1)[:2]] == ["EARLY-BATCH", "QUEUED"]

        # Selecting a study attaches both CLI and staged batch IDs
        study_list = app.screen.query_one(StudyList)
        study_list.post_message(StudyList.StudySelected("STUDY-DEFER", "Deferred Study"))
        await _settle(pilot)

        assert job_table.row_count == 2
        assert str(job_table.get_row_at(0)[0]) == "PENDING-BATCH-1"
        assert str(job_table.get_row_at(1)[0]) == "EARLY-BATCH"


@pytest.mark.asyncio
@pytest.mark.parametrize("viewport", [(80, 24), (80, 30), (120, 40)])
async def test_pilot_viewport_geometry_tab_stability_and_unclipped_subject_table(
    viewport: tuple[int, int],
) -> None:
    """Verify JobMonitor height, #bottom-pane tab stability, LogViewer border, and SubjectTable width."""
    from textual.widgets import TabbedContent

    from imednet_tui.app import JobTable, LogViewer

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    study = MagicMock(study_key="STUDY-GEO-01", study_name="Geometry Study")
    site = MagicMock(site_id="SITE-101", site_name="Central Clinic")
    subject = MagicMock(
        subject_id="SUBJ-001",
        site_id="SITE-101",
        subject_status="Enrolled",
        date_created="2026-01-10T08:00:00Z",
    )
    sdk.get_studies = AsyncMock(return_value=[study])
    sdk.get_sites = AsyncMock(return_value=[site])
    sdk.get_subjects = AsyncMock(return_value=[subject])
    sdk.get_job = AsyncMock(
        return_value=JobStatus(
            batch_id="BATCH-GEO-1",
            state=JobState.RUNNING,
            progress=60,
            total_records=50,
            failed_records=0,
            date_created="2026-01-12T10:00:00Z",
        )
    )

    app = ImednetTuiApp(sdk, study_key="STUDY-GEO-01", batch_ids=["BATCH-GEO-1"])
    async with app.run_test(size=viewport) as pilot:
        await _settle(pilot)

        assert isinstance(app.screen, DashboardScreen)
        dashboard = app.screen
        expect_compact = viewport[0] < 120
        assert ("compact" in dashboard.classes) is expect_compact

        bottom_pane = dashboard.query_one("#bottom-pane", TabbedContent)
        job_monitor = dashboard.query_one(JobMonitor)
        job_table = dashboard.query_one("#job_table", JobTable)
        subject_table = dashboard.query_one(SubjectTable)
        log_viewer = dashboard.query_one(LogViewer)

        assert job_monitor.content_region.height > 0
        assert job_table.content_region.height > 0
        assert subject_table.content_region.height > 0
        assert subject_table.content_region.width >= 53
        assert subject_table.content_region.width >= subject_table.virtual_size.width

        jobs_pane_region = bottom_pane.region
        jobs_pane_height = bottom_pane.size.height
        assert job_monitor.styles.border.top[0] in ("", "none")

        # Switch to Logs tab and verify #bottom-pane height and outer region do not shift
        bottom_pane.active = "logs-tab"
        await _settle(pilot)

        assert bottom_pane.region == jobs_pane_region
        assert bottom_pane.size.height == jobs_pane_height
        assert log_viewer.border_title == "Logs"
        assert log_viewer.styles.border.top[0] == "solid"

        # Verify high-contrast mode keeps JobMonitor borderless and applies heavy border on LogViewer
        await pilot.press("h")
        await _settle(pilot)
        assert log_viewer.styles.border.top[0] == "heavy"
        assert bottom_pane.size.height == jobs_pane_height

        bottom_pane.active = "jobs-tab"
        await _settle(pilot)
        assert job_monitor.styles.border.top[0] in ("", "none")
        assert bottom_pane.size.height == jobs_pane_height


@pytest.mark.asyncio
async def test_dynamic_resize_across_compact_threshold_preserves_state_and_scrolls_jobs() -> None:
    """Resizing across width 100 reflows #dashboard-grid while preserving Study/Site state and scrolling >15 jobs."""
    from textual.widgets import Input, TabbedContent

    from imednet_tui.app import JobTable

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    study = MagicMock(study_key="STUDY-RESIZE", study_name="Resize Trial")
    site = MagicMock(site_id="SITE-202", site_name="West Campus")
    subject = MagicMock(
        subject_id="SUBJ-202",
        site_id="SITE-202",
        subject_status="Enrolled",
        date_created="2026-07-01T14:30:00Z",
    )
    sdk.get_studies = AsyncMock(return_value=[study])
    sdk.get_sites = AsyncMock(return_value=[site])
    sdk.get_subjects = AsyncMock(return_value=[subject])

    batch_ids = [f"BATCH-R-{idx:02d}" for idx in range(1, 19)]
    sdk.get_job = AsyncMock(
        side_effect=lambda sk, bid: JobStatus(
            batch_id=bid,
            state=JobState.COMPLETED,
            progress=100,
            total_records=20,
            failed_records=0,
            date_created="2026-07-01T15:00:00Z",
        )
    )

    app = ImednetTuiApp(sdk, study_key="STUDY-RESIZE", batch_ids=batch_ids)
    async with app.run_test(size=(120, 40)) as pilot:
        await _settle(pilot)

        assert isinstance(app.screen, DashboardScreen)
        dashboard = app.screen
        site_list = dashboard.query_one(SiteList)
        subject_table = dashboard.query_one(SubjectTable)
        subjects_box = dashboard.query_one("#subjects-box", Container)
        bottom_pane = dashboard.query_one("#bottom-pane", TabbedContent)
        batch_input = dashboard.query_one("#batch_id_input", Input)
        job_table = dashboard.query_one("#job_table", JobTable)

        site_list.post_message(SiteList.SiteSelected("SITE-202", "West Campus"))
        await _settle(pilot)

        assert "compact" not in dashboard.classes
        assert dashboard.selected_study_key == "STUDY-RESIZE"
        assert dashboard.selected_site_id == "SITE-202"
        assert subject_table.row_count == 1
        assert job_table.row_count == 18

        # Narrow to 80x24 -> compact 2x3 grid activates, preserving study/site selection and scrolling >15 jobs
        await pilot.resize_terminal(80, 24)
        await _settle(pilot)

        assert "compact" in dashboard.classes
        assert dashboard.selected_study_key == "STUDY-RESIZE"
        assert dashboard.selected_site_id == "SITE-202"
        assert subject_table.row_count == 1
        assert subjects_box.region.width == 80
        assert bottom_pane.region.width == 80
        assert subject_table.content_region.width >= subject_table.virtual_size.width

        batch_input.focus()
        await pilot.pause()
        await pilot.press("tab")
        await pilot.pause()
        for _ in range(17):
            await pilot.press("down")
        await pilot.pause()
        assert job_table.cursor_row == 17
        assert str(job_table.get_row_at(17)[0]) == "BATCH-R-18"

        # Expand to boundary width 120 -> exits compact layout cleanly
        await pilot.resize_terminal(120, 30)
        await _settle(pilot)
        assert "compact" not in dashboard.classes
        assert dashboard.selected_study_key == "STUDY-RESIZE"
        assert dashboard.selected_site_id == "SITE-202"

        # Shrink to width 119 -> re-enters compact layout without state loss
        await pilot.resize_terminal(119, 30)
        await _settle(pilot)
        assert "compact" in dashboard.classes
        assert dashboard.selected_study_key == "STUDY-RESIZE"
        assert dashboard.selected_site_id == "SITE-202"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("viewport", "min_job_table_height"),
    [
        ((80, 20), 4),  # >= 4 height (header + at least 3 visible data rows)
        ((80, 24), 6),  # >= 6 height (header + at least 5 visible data rows)
    ],
)
async def test_high_contrast_compact_truncated_job_table_rows_and_logviewer_contrast(
    viewport: tuple[int, int],
    min_job_table_height: int,
) -> None:
    """Verify JobTable height >= 4 on 80x20 and >= 6 on 80x24, inverted 1-line #truncation-notice, and 21:1 LogViewer."""
    from textual.color import Color
    from textual.widgets import Static, TabbedContent

    from imednet_tui.app import DEFAULT_FETCH_LIMIT, JobTable, LogViewer

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    # Trigger truncation across studies, sites, and subjects (DEFAULT_FETCH_LIMIT + 1 items)
    studies = [
        MagicMock(study_key=f"STUDY-{i:03d}", study_name=f"Clinical Study {i:03d}")
        for i in range(DEFAULT_FETCH_LIMIT + 5)
    ]
    sites = [
        MagicMock(site_id=f"SITE-{i:03d}", site_name=f"Clinical Site {i:03d}")
        for i in range(DEFAULT_FETCH_LIMIT + 5)
    ]
    subjects = [
        MagicMock(
            subject_id=f"SUBJ-{i:03d}",
            site_id="SITE-000",
            subject_status="Enrolled",
            date_created="2026-03-01T09:00:00Z",
        )
        for i in range(DEFAULT_FETCH_LIMIT + 5)
    ]
    sdk.get_studies = AsyncMock(return_value=studies)
    sdk.get_sites = AsyncMock(return_value=sites)
    sdk.get_subjects = AsyncMock(return_value=subjects)

    batch_ids = [f"BATCH-HC-{i:02d}" for i in range(1, 8)]
    sdk.get_job = AsyncMock(
        side_effect=lambda sk, bid: JobStatus(
            batch_id=bid,
            state=JobState.RUNNING,
            progress=45,
            total_records=100,
            failed_records=0,
            date_created="2026-03-01T10:00:00Z",
        )
    )

    app = ImednetTuiApp(
        sdk,
        high_contrast=True,
        study_key="STUDY-000",
        batch_ids=batch_ids,
    )
    async with app.run_test(size=viewport) as pilot:
        await _settle(pilot)

        assert isinstance(app.screen, DashboardScreen)
        dashboard = app.screen
        assert "high-contrast" in dashboard.classes
        assert "compact" in dashboard.classes

        trunc_notice = dashboard.query_one("#truncation-notice", Static)
        assert "visible" in trunc_notice.classes
        assert trunc_notice.size.height == 1
        assert trunc_notice.region.height == 1
        assert trunc_notice.styles.border.bottom[0] in ("", "none")
        assert trunc_notice.styles.background == Color(255, 255, 255)
        assert trunc_notice.styles.color == Color(0, 0, 0)

        job_monitor = dashboard.query_one(JobMonitor)
        job_notice = dashboard.query_one("#job_monitor_notice", Static)
        job_notice.update(
            "Tracking 7 asynchronous clinical batch jobs with extended diagnostic message that must remain capped to 1 line"
        )
        await _settle(pilot)

        assert job_monitor.styles.border.top[0] in ("", "none")
        assert job_notice.size.height == 1

        job_table = dashboard.query_one("#job_table", JobTable)
        assert job_table.row_count == 7
        assert job_table.size.height >= min_job_table_height

        # Switch to Logs tab and verify LogViewer renders #000000 bg and #FFFFFF fg (21:1) unfocused & focused
        bottom_pane = dashboard.query_one("#bottom-pane", TabbedContent)
        log_viewer = dashboard.query_one(LogViewer)
        log_viewer.write_line("High-contrast audit log entry")
        bottom_pane.active = "logs-tab"
        await _settle(pilot)

        assert log_viewer.styles.background == Color(0, 0, 0)
        assert log_viewer.styles.color == Color(255, 255, 255)
        unfocused_segments = list(log_viewer.render_line(0))
        assert unfocused_segments
        for seg in unfocused_segments:
            assert seg.style is not None
            assert seg.style.bgcolor is not None
            assert seg.style.bgcolor.triplet == (0, 0, 0)
            assert seg.style.color is not None
            assert seg.style.color.triplet == (255, 255, 255)

        log_viewer.focus()
        await _settle(pilot)
        focused_segments = list(log_viewer.render_line(0))
        assert focused_segments
        for seg in focused_segments:
            assert seg.style is not None
            assert seg.style.bgcolor is not None
            assert seg.style.bgcolor.triplet == (0, 0, 0)
            assert seg.style.color is not None
            assert seg.style.color.triplet == (255, 255, 255)


@pytest.mark.asyncio
async def test_pilot_literal_bracketed_strings_and_error_notifications_across_all_panes() -> None:
    """Render bracketed clinical strings literally across all 5 panes and notifications without MarkupError."""
    from textual.widgets import Label, TabbedContent

    from imednet_tui.app import JobTable, LogViewer

    study_name = r"Oncology [Arm 1/2] [/] \[Cohort"
    study_key = "ST-[1/2][/]"
    site_name = r"Central [Unit A/B] [/] \[0]"
    subj_status = r"Cohort [A/B] [/] \[open"
    created_raw = r"2026-08-01 [UTC][/] \[t]"
    good_batch = r"BATCH-[1/2][/]\[x]"
    bad_batch = "BATCH-WARN-[/]"

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    sdk.get_studies = AsyncMock(
        return_value=[MagicMock(study_key=study_key, study_name=study_name)]
    )
    sdk.get_sites = AsyncMock(return_value=[MagicMock(site_id=0, site_name=site_name)])
    sdk.get_subjects = AsyncMock(
        return_value=[
            Subject(
                subject_id=0,
                site_id=0,
                subject_status=subj_status,
                date_created=created_raw,
            )
        ]
    )

    bogus_job = MagicMock()
    bogus_job.batch_id = bad_batch
    bogus_job.job_id = None
    bogus_job.job_type = r"Export [/] [unclosed"
    bogus_job.date_created = created_raw
    bogus_job.state = r"BAD_WIRE_[/]_[unclosed"
    bogus_job.is_terminal = False
    bogus_job.is_failed = False

    async def _get_job(_sk: str, bid: str) -> Any:
        if bid == good_batch:
            return JobStatus(
                batch_id=good_batch,
                state=JobState.COMPLETED,
                progress=100,
                total_records=5,
                failed_records=0,
                date_created=created_raw,
            )
        return bogus_job

    sdk.get_job = AsyncMock(side_effect=_get_job)

    app = ImednetTuiApp(sdk, study_key=study_key, batch_ids=[good_batch, bad_batch])
    async with app.run_test(size=(120, 40)) as pilot:
        await _settle(pilot)
        assert isinstance(app.screen, DashboardScreen)
        dashboard = app.screen

        # Pane 1: StudyList
        study_list = dashboard.query_one(StudyList)
        study_label = str(study_list.children[0].query_one(Label).render())
        assert study_label == f"{study_name} ({study_key})"

        # Pane 2: SiteList
        site_list = dashboard.query_one(SiteList)
        site_label = str(site_list.children[0].query_one(Label).render())
        assert site_label == f"{site_name} (0)"

        # Pane 3: SubjectTable
        subject_table = dashboard.query_one(SubjectTable)
        assert [str(c) for c in subject_table.get_row_at(0)] == [
            "0",
            "0",
            subj_status,
            created_raw,
        ]

        # Pane 4: JobMonitor summary, notice, and JobTable
        job_monitor = dashboard.query_one(JobMonitor)
        job_table = dashboard.query_one("#job_table", JobTable)
        job_notice = dashboard.query_one("#job_monitor_notice", Static)
        rendered_summary = str(job_monitor.render())
        assert good_batch in rendered_summary
        assert bad_batch in rendered_summary
        assert r"BAD_WIRE_[/]_[unclosed" in rendered_summary
        assert r"BAD_WIRE_[/]_[unclosed" in str(job_notice.render())
        assert str(job_table.get_row_at(0)[0]) == good_batch

        # Pane 5: LogViewer
        bottom_pane = dashboard.query_one("#bottom-pane", TabbedContent)
        bottom_pane.active = "logs-tab"
        logging.getLogger("imednet").info(r"Audit log [/] [unclosed \[msg]")
        await _settle(pilot)
        log_viewer = dashboard.query_one(LogViewer)
        assert any(r"Audit log [/] [unclosed \[msg]" in str(line) for line in log_viewer.lines)

        # Error notify(markup=False) paths with malformed markup
        err_payload = r"Failure [/] [unclosed \[detail]"
        sdk.get_studies = AsyncMock(side_effect=RuntimeError(err_payload))
        sdk.get_sites = AsyncMock(side_effect=RuntimeError(err_payload))
        sdk.get_subjects = AsyncMock(side_effect=RuntimeError(err_payload))
        app.action_refresh_data()
        await _settle(pilot)


@pytest.mark.asyncio
async def test_pilot_site_zero_effective_status_and_none_fallbacks() -> None:
    """Preserve site_id=0, Subject.effective_status, mock deleted=True, and clean None fallbacks."""
    from textual.widgets import Label

    from imednet.models.sites import Site
    from imednet.models.studies import Study

    study_zero = Study(study_key="ST-ZERO", study_name="Site Zero Trial")
    study_empty = Study()
    site_zero = Site(site_id=0, site_name="Central Coordinating")
    site_empty = Site()

    subj_deleted = Subject(
        subject_id=101,
        site_id=0,
        subject_status="Enrolled",
        deleted=True,
        date_created="2026-08-02T00:00:00Z",
    )
    subj_empty = Subject()

    mock_deleted = MagicMock(
        subject_id="M-DEL",
        site_id=0,
        subject_status="Active",
        deleted=True,
        date_created="2026-08-03",
    )
    mock_unspec = MagicMock(
        subject_id="M-PLAIN",
        site_id=10,
        subject_status="Screened",
        date_created="2026-08-04",
    )
    mock_bare = MagicMock()

    all_subjects: list[Any] = [subj_deleted, subj_empty, mock_deleted, mock_unspec, mock_bare]

    async def _get_subjects(_sk: str, **filters: Any) -> list[Any]:
        site_filter = filters.get("site_id")
        if site_filter is not None:
            return [
                s
                for s in all_subjects
                if isinstance(getattr(s, "site_id", None), (int, str))
                and str(s.site_id) == str(site_filter)
            ]
        return list(all_subjects)

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    sdk.get_studies = AsyncMock(return_value=[study_zero, study_empty])
    sdk.get_sites = AsyncMock(return_value=[site_zero, site_empty])
    sdk.get_subjects = AsyncMock(side_effect=_get_subjects)

    app = ImednetTuiApp(sdk, study_key="ST-ZERO")
    async with app.run_test(size=(120, 40)) as pilot:
        await _settle(pilot)
        assert isinstance(app.screen, DashboardScreen)
        dashboard = app.screen

        study_list = dashboard.query_one(StudyList)
        study_labels = [str(item.query_one(Label).render()) for item in study_list.children]
        assert study_labels == ["Site Zero Trial (ST-ZERO)", "Unknown Study (no-key)"]

        site_list = dashboard.query_one(SiteList)
        site_labels = [str(item.query_one(Label).render()) for item in site_list.children]
        assert site_labels == ["Central Coordinating (0)", "Unknown Site (no-id)"]

        subject_table = dashboard.query_one(SubjectTable)
        rows = [
            [str(c) for c in subject_table.get_row_at(i)] for i in range(subject_table.row_count)
        ]
        assert rows == [
            ["101", "0", "DELETED", "2026-08-02T00:00:00Z"],
            ["-", "-", "-", "-"],
            ["M-DEL", "0", "DELETED", "2026-08-03"],
            ["M-PLAIN", "10", "Screened", "2026-08-04"],
            ["-", "-", "-", "-"],
        ]

        # Selecting Site 0 filters subjects by site_id="0"
        site_list.focus()
        await pilot.pause()
        await pilot.press("enter")
        await _settle(pilot)
        assert dashboard.selected_site_id == "0"
        assert sdk.get_subjects.await_args_list[-1].kwargs.get("site_id") == "0"
        filtered_rows = [
            [str(c) for c in subject_table.get_row_at(i)] for i in range(subject_table.row_count)
        ]
        assert filtered_rows == [
            ["101", "0", "DELETED", "2026-08-02T00:00:00Z"],
            ["M-DEL", "0", "DELETED", "2026-08-03"],
        ]


@pytest.mark.asyncio
async def test_pilot_load_all_cancelled_and_discarded_on_study_switch() -> None:
    """Cancel group='load-all' and discard stale to_thread/async results when switching studies."""
    from textual.widgets import Label

    load_all_entered = threading.Event()
    release_stale_thread = threading.Event()

    studies = [
        MagicMock(study_key="ST-A", study_name="Study A"),
        MagicMock(study_key="ST-B", study_name="Study B"),
    ]

    def _get_studies(**filters: Any) -> list[Any]:
        limit = filters.get("limit")
        return studies[:limit] if limit is not None else list(studies)

    def _get_sites(study_key: str, **filters: Any) -> list[Any]:
        limit = filters.get("limit")
        if study_key == "ST-A":
            if limit is None:
                load_all_entered.set()
                release_stale_thread.wait(timeout=2.0)
                return [MagicMock(site_id=i, site_name=f"Site A-{i}") for i in range(1, 106)]
            return [MagicMock(site_id=i, site_name=f"Site A-{i}") for i in range(1, 102)]
        return [MagicMock(site_id=200, site_name="Site B-Only")]

    def _get_subjects(study_key: str, **filters: Any) -> list[Any]:
        limit = filters.get("limit")
        if study_key == "ST-A":
            if limit is None:
                load_all_entered.set()
                release_stale_thread.wait(timeout=2.0)
                return [
                    Subject(subject_id=i, site_id=1, subject_status="Active") for i in range(1, 106)
                ]
            return [
                Subject(subject_id=i, site_id=1, subject_status="Active") for i in range(1, 102)
            ]
        return [Subject(subject_id=999, site_id=200, subject_status="Completed")]

    sdk = MagicMock(spec=ImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    sdk.get_studies = MagicMock(side_effect=_get_studies)
    sdk.get_sites = MagicMock(side_effect=_get_sites)
    sdk.get_subjects = MagicMock(side_effect=_get_subjects)

    app = ImednetTuiApp(sdk, study_key="ST-A")
    async with app.run_test(size=(120, 40)) as pilot:
        await _settle(pilot)
        assert isinstance(app.screen, DashboardScreen)
        dashboard = app.screen
        study_list = dashboard.query_one(StudyList)
        site_list = dashboard.query_one(SiteList)
        subject_table = dashboard.query_one(SubjectTable)

        assert site_list.truncated is True
        assert subject_table.truncated is True

        # Start slow 'a' (load-all) on ST-A, then switch to ST-B while ST-A threads are blocked
        await pilot.press("a")
        for _ in range(50):
            if load_all_entered.is_set():
                break
            await asyncio.sleep(0.01)
        assert load_all_entered.is_set()

        study_list.post_message(StudyList.StudySelected("ST-B", "Study B"))
        release_stale_thread.set()
        await _settle(pilot)

        # Also await direct stale coroutines against superseded widgets to verify request-id guards
        stale_sites_task = asyncio.create_task(site_list.load_sites("ST-A"))
        fresh_sites_task = asyncio.create_task(site_list.load_sites("ST-B"))
        await asyncio.gather(stale_sites_task, fresh_sites_task)

        assert dashboard.selected_study_key == "ST-B"
        assert len(study_list.children) == 2
        assert len(site_list.children) == 1
        assert str(site_list.children[0].query_one(Label).render()) == "Site B-Only (200)"
        assert subject_table.row_count == 1
        assert [str(c) for c in subject_table.get_row_at(0)][:3] == ["999", "200", "Completed"]
        assert site_list.loading is False
        assert subject_table.loading is False


@pytest.mark.asyncio
async def test_pilot_study_option_past_100_and_absent_alignment() -> None:
    """Align StudyList.index=None when --study is past 100 or absent, then highlight after load-all."""
    many_studies = [
        MagicMock(study_name=f"Trial {i}", study_key=f"ST-{i:03d}") for i in range(1, 136)
    ]

    async def _get_studies(**filters: Any) -> list[Any]:
        limit = filters.get("limit")
        return many_studies[:limit] if limit is not None else list(many_studies)

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    sdk.get_studies = AsyncMock(side_effect=_get_studies)
    sdk.get_sites = AsyncMock(return_value=[])
    sdk.get_subjects = AsyncMock(return_value=[])

    # Target study ST-125 is beyond the initial 100-study page
    app = ImednetTuiApp(sdk, study_key="ST-125")
    async with app.run_test(size=(100, 30)) as pilot:
        await _settle(pilot)
        assert isinstance(app.screen, DashboardScreen)
        study_list = app.screen.query_one(StudyList)
        assert app.screen.selected_study_key == "ST-125"
        assert len(study_list.children) == 100
        assert study_list.index is None

        await pilot.press("a")
        await _settle(pilot)
        assert len(study_list.children) == 135
        assert study_list.index == 124

    # Absent study key keeps StudyList.index=None even after load-all
    absent_app = ImednetTuiApp(sdk, study_key="ST-DOES-NOT-EXIST")
    async with absent_app.run_test(size=(100, 30)) as pilot:
        await _settle(pilot)
        study_list = absent_app.screen.query_one(StudyList)
        assert study_list.index is None
        await pilot.press("a")
        await _settle(pilot)
        assert study_list.index is None


@pytest.mark.asyncio
async def test_pilot_escape_exits_batch_input_and_clears_site_filter_plus_reselect() -> None:
    """Escape moves focus from #batch_id_input to #job_table, then clears site filter; reselect toggles."""
    from textual.widgets import Input

    from imednet_tui.app import JobTable

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    sdk.get_studies = AsyncMock(
        return_value=[MagicMock(study_key="ST-NAV", study_name="Navigation Study")]
    )
    sdk.get_sites = AsyncMock(
        return_value=[
            MagicMock(site_id=0, site_name="Central Site"),
            MagicMock(site_id=101, site_name="Regional Site"),
        ]
    )
    subjects = [
        Subject(subject_id=1, site_id=0, subject_status="Enrolled"),
        Subject(subject_id=2, site_id=101, subject_status="Screened"),
    ]

    async def _get_subjects(_sk: str, **filters: Any) -> list[Any]:
        site_filter = filters.get("site_id")
        if site_filter is not None:
            return [s for s in subjects if str(s.site_id) == str(site_filter)]
        return list(subjects)

    sdk.get_subjects = AsyncMock(side_effect=_get_subjects)

    app = ImednetTuiApp(sdk, study_key="ST-NAV")
    async with app.run_test(size=(100, 30)) as pilot:
        await _settle(pilot)
        assert isinstance(app.screen, DashboardScreen)
        dashboard = app.screen
        site_list = dashboard.query_one(SiteList)
        subject_table = dashboard.query_one(SubjectTable)
        batch_input = dashboard.query_one("#batch_id_input", Input)
        job_table = dashboard.query_one("#job_table", JobTable)

        assert subject_table.row_count == 2

        # Filter by Site 0
        site_list.focus()
        await pilot.pause()
        await pilot.press("enter")
        await _settle(pilot)
        assert dashboard.selected_site_id == "0"
        assert subject_table.row_count == 1

        # Focus #batch_id_input -> Escape moves focus to #job_table without clearing site filter yet
        batch_input.focus()
        await pilot.pause()
        assert app.focused is batch_input
        assert app.check_action("quit", ()) is False
        assert app.check_action("handle_escape", ()) is True

        await pilot.press("escape")
        await _settle(pilot)
        assert app.focused is job_table
        assert app.check_action("quit", ()) is True
        assert dashboard.selected_site_id == "0"
        assert subject_table.row_count == 1

        # Pressing Escape again clears selected_site_id and reloads all study subjects
        await pilot.press("escape")
        await _settle(pilot)
        assert dashboard.selected_site_id is None
        assert subject_table.row_count == 2

        # Re-selecting the active site in SiteList also toggles off selected_site_id
        site_list.focus()
        await pilot.pause()
        await pilot.press("enter")
        await _settle(pilot)
        assert dashboard.selected_site_id == "0"
        assert subject_table.row_count == 1

        await pilot.press("enter")
        await _settle(pilot)
        assert dashboard.selected_site_id is None
        assert subject_table.row_count == 2


@pytest.mark.asyncio
async def test_transient_poll_errors_stay_retryable_and_recover() -> None:
    """Verify transient poll errors remain non-terminal and recover on subsequent polls."""
    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    sdk.get_studies = AsyncMock(
        return_value=[MagicMock(study_key="STUDY-RETRY", study_name="Retry Study")]
    )
    sdk.get_sites = AsyncMock(return_value=[])
    sdk.get_subjects = AsyncMock(return_value=[])

    attempts = {"BATCH-FLAKY": 0, "BATCH-ACTIVE-ERR": 0}

    async def _get_job(_study_key: str, batch_id: str) -> JobStatus:
        attempts[batch_id] += 1
        step = attempts[batch_id]
        if batch_id == "BATCH-FLAKY":
            if step == 1:
                raise RuntimeError("503 Gateway Timeout")
            if step == 2:
                return JobStatus(batch_id=batch_id, state=JobState.RUNNING, progress=60)
            return JobStatus(
                batch_id=batch_id,
                state=JobState.COMPLETED,
                progress=100,
                record_total_count=12,
                record_failure_count=0,
            )
        if step == 1:
            return JobStatus(batch_id=batch_id, state=JobState.RUNNING, progress=25)
        if step == 2:
            raise RuntimeError("Temporary socket reset")
        return JobStatus(
            batch_id=batch_id,
            state=JobState.COMPLETED,
            progress=100,
            record_total_count=8,
            record_failure_count=0,
        )

    sdk.get_job = AsyncMock(side_effect=_get_job)

    app = ImednetTuiApp(
        sdk,
        study_key="STUDY-RETRY",
        batch_ids=["BATCH-FLAKY", "BATCH-ACTIVE-ERR"],
    )
    async with app.run_test(size=(100, 30)) as pilot:
        await _settle(pilot)
        job_monitor = app.screen.query_one(JobMonitor)
        job_table = app.screen.query_one("#job_table", JobTable)
        notice = job_monitor.query_one("#job_monitor_notice", Static)
        detail_panel = job_monitor.query_one("#job_detail_panel", JobDetailPanel)

        # Poll 1: BATCH-FLAKY failed transiently -> non-terminal POLL_ERROR placeholder, timer active
        assert attempts == {"BATCH-FLAKY": 1, "BATCH-ACTIVE-ERR": 1}
        assert job_monitor.is_polling_active is True
        flaky_state_cell = job_table.get_row_at(0)[1]
        assert str(flaky_state_cell) == "POLL_ERROR"
        assert str(job_table.get_row_at(1)[1]) == "RUNNING"
        notice_poll1 = str(notice.render())
        assert "2 active" in notice_poll1
        assert "Poll error: 503 Gateway Timeout" in notice_poll1

        # Inspect BATCH-FLAKY in JobDetailPanel -> shows gateway error, not terminal FAILED state
        job_table.focus()
        job_table.move_cursor(row=0)
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert detail_panel.has_class("visible")
        panel_poll1 = str(detail_panel.render())
        assert "Status: POLL_ERROR" in panel_poll1
        assert "Diagnostic: Poll error: 503 Gateway Timeout" in panel_poll1
        assert "terminal state" not in panel_poll1
        assert "FAILED" not in panel_poll1

        # Poll 2 (background refresh): BATCH-FLAKY recovers to RUNNING and clears warning;
        # BATCH-ACTIVE-ERR hits a transient error while preserving RUNNING and staying non-terminal
        await job_monitor.refresh_jobs()
        await _settle(pilot)
        assert attempts == {"BATCH-FLAKY": 2, "BATCH-ACTIVE-ERR": 2}
        assert job_monitor.is_polling_active is True
        assert str(job_table.get_row_at(0)[1]) == "RUNNING"
        assert str(job_table.get_row_at(1)[1]) == "RUNNING"
        panel_poll2 = str(detail_panel.render())
        assert "Status: RUNNING" in panel_poll2
        assert "503 Gateway Timeout" not in panel_poll2
        assert "No errors reported." in panel_poll2
        notice_poll2 = str(notice.render())
        assert "BATCH-ACTIVE-ERR: Poll error: Temporary socket reset" in notice_poll2
        assert "503 Gateway Timeout" not in notice_poll2

        # Poll 3 (background refresh): both finish COMPLETED -> timer pauses automatically
        await job_monitor.refresh_jobs()
        await _settle(pilot)
        assert attempts == {"BATCH-FLAKY": 3, "BATCH-ACTIVE-ERR": 3}
        assert job_monitor.is_polling_active is False
        assert str(job_table.get_row_at(0)[1]) == "COMPLETED"
        assert str(job_table.get_row_at(1)[1]) == "COMPLETED"
        assert "Warning:" not in str(notice.render())


@pytest.mark.asyncio
async def test_initial_transient_poll_error_empty_message_and_detail_fallbacks() -> None:
    """Verify empty transient error fallback, warning styling, and guarded terminal diagnostics."""
    from imednet_tui.app import (
        _resolve_entry_state_color,
        _resolve_job_status_style,
        _TrackedJobEntry,
        _TrackedJobPlaceholder,
    )

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.get_job = AsyncMock(side_effect=RuntimeError("   "))

    monitor = JobMonitor(sdk)
    monitor.current_study_key = "STUDY-EMPTY-ERR"
    monitor.track_job("BATCH-BLANK")
    await monitor.refresh_jobs()

    entry = monitor._entries_for_study("STUDY-EMPTY-ERR")["BATCH-BLANK"]
    assert entry.is_terminal is False
    assert isinstance(entry.last_job, _TrackedJobPlaceholder)
    assert entry.last_job.state == "POLL_ERROR"
    assert entry.warning is not None
    assert entry.warning.startswith("Poll error: ")
    assert _resolve_entry_state_color(entry, "POLL_ERROR", theme_mode="dark") == (
        _resolve_job_status_style("warning", "dark")
    )

    detail_with_warning = monitor._format_job_detail_text("BATCH-BLANK")
    assert detail_with_warning is not None
    assert "Diagnostic: Poll error:" in detail_with_warning
    assert "No errors reported." not in detail_with_warning

    # Clearing warning on a POLL_ERROR placeholder still emits retry diagnostic fallback
    entry.warning = None
    detail_poll_error_fallback = monitor._format_job_detail_text("BATCH-BLANK")
    assert detail_poll_error_fallback is not None
    assert "polling will retry" in detail_poll_error_fallback.lower()
    assert "terminal state" not in detail_poll_error_fallback

    # Non-terminal FAILED placeholder must not emit a terminal-state diagnostic
    non_terminal_failed = _TrackedJobEntry(
        job_id="BATCH-NONTERM",
        last_job=_TrackedJobPlaceholder("BATCH-NONTERM", "FAILED", is_terminal=False),
        is_terminal=False,
        warning=None,
    )
    monitor._entries_for_study("STUDY-EMPTY-ERR")["BATCH-NONTERM"] = non_terminal_failed
    detail_non_terminal = monitor._format_job_detail_text("BATCH-NONTERM")
    assert detail_non_terminal is not None
    assert "terminal state" not in detail_non_terminal


@pytest.mark.asyncio
async def test_not_found_placeholder_pauses_timer_retries_on_r_and_untracks_via_keys() -> None:
    """Verify 404 batches pause timers, retry on manual r, and untrack only from JobTable."""
    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    sdk.get_studies = AsyncMock(
        return_value=[MagicMock(study_key="STUDY-404", study_name="Study 404")]
    )
    sdk.get_sites = AsyncMock(return_value=[])
    sdk.get_subjects = AsyncMock(return_value=[])

    calls = {"BATCH-MISTYPED": 0, "BATCH-DONE": 0}
    allow_mistyped_recovery = False

    async def _get_job(_study_key: str, batch_id: str) -> JobStatus:
        calls[batch_id] += 1
        if batch_id == "BATCH-MISTYPED":
            if not allow_mistyped_recovery:
                raise NotFoundError("Batch BATCH-MISTYPED not found", status_code=404)
            return JobStatus(
                batch_id=batch_id,
                state=JobState.COMPLETED,
                progress=100,
                record_total_count=5,
                record_failure_count=0,
            )
        return JobStatus(
            batch_id=batch_id,
            state=JobState.COMPLETED,
            progress=100,
            record_total_count=10,
            record_failure_count=0,
        )

    sdk.get_job = AsyncMock(side_effect=_get_job)

    # Also verify untrack_job behavior on unmounted / unassigned / foreign study entries
    standalone = JobMonitor(sdk)
    standalone.track_jobs(["UNASSIGNED-1", "UNASSIGNED-2"], refresh=False)
    assert standalone.untrack_job("   ") is False
    assert standalone.untrack_job("MISSING-ID") is False
    assert standalone.untrack_job("UNASSIGNED-1") is True
    standalone.track_jobs(["FOREIGN-1"], study_key="OTHER-STUDY", refresh=False)
    assert standalone.untrack_job("FOREIGN-1", study_key="OTHER-STUDY") is True
    assert standalone.untrack_job("FOREIGN-1", study_key="OTHER-STUDY") is False

    app = ImednetTuiApp(
        sdk,
        study_key="STUDY-404",
        batch_ids=["BATCH-MISTYPED", "BATCH-DONE"],
    )
    async with app.run_test(size=(100, 30)) as pilot:
        await _settle(pilot)
        job_monitor = app.screen.query_one(JobMonitor)
        job_table = app.screen.query_one("#job_table", JobTable)
        batch_input = app.screen.query_one("#batch_id_input", Input)

        # Initial poll marks BATCH-MISTYPED as terminal NOT_FOUND and pauses background timer
        assert calls == {"BATCH-MISTYPED": 1, "BATCH-DONE": 1}
        assert job_monitor.is_polling_active is False
        assert str(job_table.get_row_at(0)[1]) == "NOT_FOUND"
        assert job_table.get_row_at(0)[1].style == "#FF6B81"

        # Background timer refresh does NOT re-poll terminal NOT_FOUND placeholder
        await job_monitor.refresh_jobs()
        await _settle(pilot)
        assert calls == {"BATCH-MISTYPED": 1, "BATCH-DONE": 1}

        # Pressing manual 'r' retries placeholders without re-polling completed JobStatus entries
        await pilot.press("r")
        await _settle(pilot)
        assert calls == {"BATCH-MISTYPED": 2, "BATCH-DONE": 1}
        assert str(job_table.get_row_at(0)[1]) == "NOT_FOUND"
        assert job_monitor.is_polling_active is False

        # Focused #batch_id_input handles Backspace and Delete normally without untracking rows
        batch_input.focus()
        await pilot.pause()
        for ch in "12X34":
            await pilot.press(ch)
        await pilot.press("left", "left", "backspace", "delete")
        await pilot.pause()
        assert batch_input.value == "124"
        assert job_table.row_count == 2

        # Clear draft input and focus JobTable to untrack rows via Delete and Backspace
        batch_input.value = ""
        job_table.focus()
        await pilot.pause()
        assert app.focused is job_table

        # Cursor starts at row 0 (BATCH-MISTYPED); pressing Delete removes it
        await pilot.press("delete")
        await _settle(pilot)
        assert job_table.row_count == 1
        assert str(job_table.get_row_at(0)[0]) == "BATCH-DONE"
        assert "BATCH-MISTYPED" not in job_monitor.tracked_job_ids

        # Re-add BATCH-MISTYPED after upstream job becomes available -> recovers on track
        allow_mistyped_recovery = True
        job_monitor.track_job("BATCH-MISTYPED")
        await _settle(pilot)
        assert job_table.row_count == 2
        assert str(job_table.get_row_at(1)[1]) == "COMPLETED"

        # Remove both rows with Backspace and Delete -> empty-study prompt returns
        await pilot.press("backspace")
        await _settle(pilot)
        assert job_table.row_count == 1
        await pilot.press("delete")
        await _settle(pilot)
        assert job_table.row_count == 0
        assert job_monitor.tracked_job_ids == []
        notice = app.screen.query_one("#job_monitor_notice", Static)
        assert "Enter batch ID(s) above" in str(notice.render())


@pytest.mark.asyncio
async def test_terminal_job_skips_result_url_fetches_and_renders_dash_for_unknown_counts() -> None:
    """Verify AsyncImednetSDK and ImednetSDK never fetch resultUrl and render '-' for unknown counts."""
    base_url = "https://edc.result-test.imednetapi.com"

    with respx.mock(base_url=base_url, assert_all_called=False) as router:
        router.get("/api/v1/edc/studies").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": [{"studyKey": "ST_RES", "studyName": "Six-Field Job Study"}],
                    "pagination": {"page": 0, "size": 100, "totalPages": 1, "totalItems": 1},
                },
            )
        )
        router.get("/api/v1/edc/studies/ST_RES/sites").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": [],
                    "pagination": {"page": 0, "size": 100, "totalPages": 1, "totalItems": 0},
                },
            )
        )
        router.get("/api/v1/edc/studies/ST_RES/subjects").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": [],
                    "pagination": {"page": 0, "size": 100, "totalPages": 1, "totalItems": 0},
                },
            )
        )
        router.get("/api/v1/edc/studies/ST_RES/jobs/B_SIX_FIELD").mock(
            return_value=httpx.Response(
                200,
                json={
                    "jobId": "J_SIX",
                    "batchId": "B_SIX_FIELD",
                    "state": "COMPLETED",
                    "dateCreated": "2026-07-01T10:00:00Z",
                    "dateStarted": "2026-07-01T10:00:02Z",
                    "dateFinished": "2026-07-01T10:00:09Z",
                },
            )
        )
        router.get("/api/v1/edc/studies/ST_RES/jobs/B_WITH_URL").mock(
            return_value=httpx.Response(
                200,
                json={
                    "jobId": "J_URL",
                    "batchId": "B_WITH_URL",
                    "state": "COMPLETED",
                    "resultUrl": f"{base_url}/api/v1/edc/studies/ST_RES/jobs/B_WITH_URL/results",
                    "dateCreated": "2026-07-01T10:05:00Z",
                },
            )
        )
        unbacked_res_route = router.get("/api/v1/edc/studies/ST_RES/jobs/B_WITH_URL/results").mock(
            return_value=httpx.Response(500, json={"message": "Should never be called"})
        )

        router.get("/api/v1/edc/studies/ST_RES/jobs/B_PARTIAL").mock(
            return_value=httpx.Response(
                200,
                json={
                    "batchId": "B_PARTIAL",
                    "state": "COMPLETED",
                    "totalRecords": 3,
                    "failedRecords": 2,
                    "dateCreated": "2026-07-01T10:10:00Z",
                },
            )
        )

        async with AsyncImednetSDK(
            api_key="test-key",  # pragma: allowlist secret
            security_key="test-sec",  # pragma: allowlist secret
            base_url=base_url,
            retries=0,
        ) as async_sdk:
            with patch("asyncio.to_thread", wraps=asyncio.to_thread) as spy_to_thread:
                app = ImednetTuiApp(
                    async_sdk,
                    study_key="ST_RES",
                    batch_ids=["B_SIX_FIELD", "B_WITH_URL", "B_PARTIAL"],
                )
                async with app.run_test(size=(110, 32)) as pilot:
                    await _settle(pilot)
                    job_monitor = app.screen.query_one(JobMonitor)
                    job_table = app.screen.query_one("#job_table", JobTable)

                    assert spy_to_thread.call_count == 0
                    assert unbacked_res_route.call_count == 0

                    # Row 0: Six-field upstream COMPLETED payload -> Total='-', Failed='-', styled success
                    row_six = job_table.get_row_at(0)
                    assert [str(c) for c in row_six[:5]] == [
                        "B_SIX_FIELD",
                        "COMPLETED",
                        "100%",
                        "-",
                        "-",
                    ]
                    assert row_six[1].style == "#4EBF71"

                    # Row 1: Payload with resultUrl is NOT fetched -> Total='-', Failed='-', styled success
                    row_url = job_table.get_row_at(1)
                    assert [str(c) for c in row_url[:5]] == [
                        "B_WITH_URL",
                        "COMPLETED",
                        "100%",
                        "-",
                        "-",
                    ]
                    assert row_url[1].style == "#4EBF71"

                    # Row 2: Explicit failedRecords > 0 still styles error
                    row_partial = job_table.get_row_at(2)
                    assert [str(c) for c in row_partial[:5]] == [
                        "B_PARTIAL",
                        "COMPLETED",
                        "100%",
                        "3",
                        "2",
                    ]
                    assert row_partial[1].style == "#FF6B81"

                    summary_renderable = job_monitor.render()
                    summary_plain = summary_renderable.plain
                    assert "total=-, failed=-" in summary_plain
                    assert "total=0, failed=0" not in summary_plain
                    assert "[0%," not in summary_plain

        # Verify synchronous ImednetSDK also renders '-' for unknown counts and never fetches resultUrl
        with ImednetSDK(
            api_key="test-key",  # pragma: allowlist secret
            security_key="test-sec",  # pragma: allowlist secret
            base_url=base_url,
            retries=0,
        ) as sync_sdk:
            sync_app = ImednetTuiApp(
                sync_sdk,
                study_key="ST_RES",
                batch_ids=["B_SIX_FIELD", "B_WITH_URL"],
            )
            async with sync_app.run_test(size=(100, 30)) as pilot:
                await _settle(pilot)
                sync_table = sync_app.screen.query_one("#job_table", JobTable)
                sync_row = sync_table.get_row_at(0)
                assert [str(c) for c in sync_row[:5]] == [
                    "B_SIX_FIELD",
                    "COMPLETED",
                    "100%",
                    "-",
                    "-",
                ]
                assert sync_row[1].style == "#4EBF71"
                assert unbacked_res_route.call_count == 0


@pytest.mark.asyncio
async def test_result_url_edge_cases_skip_fetch_safely() -> None:
    """Skip resultUrl fetch when inline results exist, URL is empty/<...>, or mock lacks client."""
    # Case 1: Bare MagicMock facade without client or jobs endpoint never auto-creates mocks
    bare_sdk = MagicMock(spec=AsyncImednetFacade)
    bare_sdk.get_job = AsyncMock(
        side_effect=[
            JobStatus(
                batch_id="B-INLINE",
                state=JobState.COMPLETED,
                result_url="https://edc.test.imednetapi.com/results/inline",
                results=[{"status": "SUCCESS"}],
            ),
            JobStatus(
                batch_id="B-EMPTY",
                state=JobState.COMPLETED,
                result_url="   ",
            ),
            JobStatus(
                batch_id="B-PLACEHOLDER",
                state=JobState.COMPLETED,
                result_url="<resultUrl>",
            ),
            JobStatus(
                batch_id="B-NO-CLIENT",
                state=JobState.COMPLETED,
                result_url="https://edc.test.imednetapi.com/results/noclient",
            ),
        ]
    )
    monitor = JobMonitor(bare_sdk)
    monitor.current_study_key = "STUDY-EDGE"
    monitor.track_jobs(
        ["B-INLINE", "B-EMPTY", "B-PLACEHOLDER", "B-NO-CLIENT"],
        refresh=False,
    )
    await monitor.refresh_jobs()
    rendered = str(monitor.render())
    assert "Active & Recent Jobs (4)" in rendered
    assert "B-INLINE" in rendered
    assert "total=1, failed=0" in rendered

    # Case 2: Configured jobs.fetch_result spy is NOT called for inline, empty, or <...> URLs
    fetch_spy = AsyncMock(return_value=[{"status": "SUCCESS"}])
    configured_sdk = MagicMock(spec=AsyncImednetFacade)
    configured_sdk.jobs = MagicMock(fetch_result=fetch_spy)
    configured_sdk.get_job = AsyncMock(
        side_effect=[
            JobStatus(
                batch_id="B-HAS-RESULTS",
                state=JobState.COMPLETED,
                result_url="https://edc.test.imednetapi.com/results/1",
                results=[{"status": "SUCCESS"}, {"status": "FAILED"}],
            ),
            JobStatus(
                batch_id="B-TEMPLATE",
                state=JobState.COMPLETED,
                result_url="<https://placeholder>",
            ),
            JobStatus(
                batch_id="B-NONE",
                state=JobState.COMPLETED,
                result_url=None,
            ),
        ]
    )
    monitor2 = JobMonitor(configured_sdk)
    monitor2.current_study_key = "STUDY-EDGE-2"
    monitor2.track_jobs(["B-HAS-RESULTS", "B-TEMPLATE", "B-NONE"], refresh=False)
    await monitor2.refresh_jobs()
    assert fetch_spy.await_count == 0


@pytest.mark.asyncio
async def test_job_transition_guards_and_exclusive_refresh_worker_group() -> None:
    """Guard job cache against state regressions and route refreshes via one exclusive group."""
    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    sdk.get_studies = AsyncMock(
        return_value=[
            MagicMock(study_key="STUDY-GUARD-1", study_name="Guard Study 1"),
            MagicMock(study_key="STUDY-GUARD-2", study_name="Guard Study 2"),
        ]
    )
    sdk.get_sites = AsyncMock(return_value=[])
    sdk.get_subjects = AsyncMock(return_value=[])

    # Verify unit-level transition guards against regression and missing states
    poll_step = 0

    async def _guard_get_job(_sk: str, batch_id: str) -> Any:
        nonlocal poll_step
        poll_step += 1
        if poll_step == 1:
            return JobStatus(batch_id=batch_id, state=JobState.RUNNING, progress=50)
        if poll_step == 2:
            # Regression from RUNNING -> QUEUED must be rejected by transition guard
            return JobStatus(batch_id=batch_id, state=JobState.QUEUED, progress=10)
        if poll_step == 3:
            # Missing state after RUNNING must be rejected without clobbering RUNNING
            state_less = MagicMock()
            state_less.batch_id = batch_id
            state_less.state = None
            state_less.is_terminal = False
            return state_less
        return JobStatus(
            batch_id=batch_id,
            state=JobState.COMPLETED,
            progress=100,
            record_total_count=6,
            record_failure_count=0,
        )

    sdk.get_job = AsyncMock(side_effect=_guard_get_job)

    unit_monitor = JobMonitor(sdk)
    unit_monitor.current_study_key = "STUDY-GUARD-1"
    unit_monitor.track_jobs(["BATCH-GUARD"], refresh=False)

    await unit_monitor.refresh_jobs()
    assert "RUNNING" in str(unit_monitor.render())

    # Poll 2: RUNNING -> QUEUED rejected; RUNNING preserved with warning
    await unit_monitor.refresh_jobs()
    rendered_after_reg = str(unit_monitor.render())
    assert "RUNNING" in rendered_after_reg
    assert "QUEUED - Job" not in rendered_after_reg
    assert "Warning:" in rendered_after_reg

    # Poll 3: RUNNING -> state=None rejected; RUNNING preserved with warning
    await unit_monitor.refresh_jobs()
    rendered_after_missing = str(unit_monitor.render())
    assert "RUNNING" in rendered_after_missing
    assert "Ignoring missing job state update" in rendered_after_missing

    # Poll 4: RUNNING -> COMPLETED succeeds and locks terminal entry
    await unit_monitor.refresh_jobs()
    assert "COMPLETED" in str(unit_monitor.render())

    # Verify Pilot worker scheduling routes mount, track_jobs, set_study, timer, and 'r'
    # through JobMonitor's single exclusive='True', group='refresh-jobs' worker group.
    sdk.get_job = AsyncMock(
        return_value=JobStatus(batch_id="B-WORK", state=JobState.RUNNING, progress=20)
    )
    app = ImednetTuiApp(sdk, study_key="STUDY-GUARD-1", batch_ids=["B-WORK"])
    async with app.run_test(size=(100, 30)) as pilot:
        await _settle(pilot)
        job_monitor = app.screen.query_one(JobMonitor)

        recorded_calls: list[tuple[bool, str]] = []
        orig_run_worker = job_monitor.run_worker

        def _spy_run_worker(coro: Any, *args: Any, **kwargs: Any) -> Any:
            recorded_calls.append((bool(kwargs.get("exclusive")), str(kwargs.get("group", ""))))
            return orig_run_worker(coro, *args, **kwargs)

        with patch.object(job_monitor, "run_worker", side_effect=_spy_run_worker):
            job_monitor.track_job("B-WORK-2")
            job_monitor.set_study("STUDY-GUARD-2")
            if job_monitor.timer is not None:
                job_monitor.schedule_refresh()
            await pilot.press("r")
            await _settle(pilot)

        assert len(recorded_calls) >= 4
        assert all(
            exclusive is True and group == JobMonitor.REFRESH_WORKER_GROUP
            for exclusive, group in recorded_calls
        )


@pytest.mark.asyncio
async def test_log_viewer_captures_imednet_and_tui_logs_redacts_secrets_and_restores_loggers() -> (
    None
):
    """Attach TextualLogHandler to imednet & imednet_tui, redact secrets, and restore on unmount."""
    raw_api_key = "imn-live-api-key-778899"  # pragma: allowlist secret
    raw_bearer = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.secretpayload"  # pragma: allowlist secret
    raw_query_pw = "Hunter2QuerySecret!"  # pragma: allowlist secret

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    sdk.get_studies = AsyncMock(
        return_value=[MagicMock(study_key="STUDY-LOG", study_name="Log Study")]
    )
    sdk.get_sites = AsyncMock(
        side_effect=RuntimeError(
            f"Site error for Authorization: Bearer {raw_bearer} url=https://api.example/sites?password={raw_query_pw}"
        )
    )
    sdk.get_subjects = AsyncMock(
        side_effect=RuntimeError({"message": "Subject failure", "x-api-key": raw_api_key})
    )
    sdk.get_job = AsyncMock(
        side_effect=RuntimeError(
            f"Job poll failed with api_key={raw_api_key} and token={raw_query_pw}"
        )
    )

    imednet_logger = logging.getLogger("imednet")
    tui_logger = logging.getLogger("imednet_tui")
    orig_imednet_state = (
        imednet_logger.level,
        imednet_logger.propagate,
        list(imednet_logger.handlers),
    )
    orig_tui_state = (
        tui_logger.level,
        tui_logger.propagate,
        list(tui_logger.handlers),
    )
    imednet_logger.setLevel(logging.WARNING)
    imednet_logger.propagate = True
    tui_logger.setLevel(logging.ERROR)
    tui_logger.propagate = True

    notifications: list[str] = []

    try:
        app = ImednetTuiApp(
            sdk,
            study_key="STUDY-LOG",
            batch_ids=["BATCH-SECRET-ERR"],
        )
        orig_notify = app.notify

        def _capture_notify(message: Any, *args: Any, **kwargs: Any) -> None:
            notifications.append(str(message))
            orig_notify(message, *args, **kwargs)

        with patch.object(app, "notify", side_effect=_capture_notify):
            async with app.run_test(size=(100, 30)) as pilot:
                await _settle(pilot)
                log_viewer = app.screen.query_one(LogViewer)
                job_monitor = app.screen.query_one(JobMonitor)

                # While mounted, both loggers have TextualLogHandler attached and propagate=False
                assert imednet_logger.propagate is False
                assert tui_logger.propagate is False
                assert imednet_logger.level == logging.INFO
                assert tui_logger.level == logging.INFO
                assert any(isinstance(h, TextualLogHandler) for h in imednet_logger.handlers)
                assert any(isinstance(h, TextualLogHandler) for h in tui_logger.handlers)

                # Emit records directly on both loggers with raw credentials
                imednet_logger.info(
                    "SDK request headers={'x-api-key': '%s'} Authorization: Bearer %s",
                    raw_api_key,
                    raw_bearer,
                )
                imednet_logger.info(
                    "SDK structured headers=%s",
                    {"x-imn-security-key": raw_api_key},
                )
                tui_logger.warning(
                    "TUI poll https://edc.test.imednetapi.com/jobs?token=%s",
                    raw_query_pw,
                )
                await pilot.pause()

                combined_logs = "\n".join(log_viewer.lines)
                assert "imednet - INFO" in combined_logs
                assert "imednet_tui - WARNING" in combined_logs
                assert "BATCH-SECRET-ERR" in combined_logs
                assert "***" in combined_logs

                for secret_val in (raw_api_key, raw_bearer, raw_query_pw):
                    assert secret_val not in combined_logs
                    assert all(secret_val not in note for note in notifications)
                    assert secret_val not in str(job_monitor.render())

        # On unmount, handlers are detached and level + propagate are restored on both loggers
        assert imednet_logger.level == logging.WARNING
        assert imednet_logger.propagate is True
        assert tui_logger.level == logging.ERROR
        assert tui_logger.propagate is True
        assert [
            h
            for h in imednet_logger.handlers
            if isinstance(h, TextualLogHandler) and h not in orig_imednet_state[2]
        ] == []
        assert [
            h
            for h in tui_logger.handlers
            if isinstance(h, TextualLogHandler) and h not in orig_tui_state[2]
        ] == []
    finally:
        imednet_logger.setLevel(orig_imednet_state[0])
        imednet_logger.propagate = orig_imednet_state[1]
        tui_logger.setLevel(orig_tui_state[0])
        tui_logger.propagate = orig_tui_state[1]


@pytest.mark.asyncio
async def test_app_env_subtitle_resolution_simulation_client_and_default_fallback() -> None:
    """Resolve Env subtitle from simulation_mode, client base_url, or DEFAULT_BASE_URL."""
    # 1. Sync simulation SDK -> Env: Simulation
    with ImednetSDK(simulation_mode=True) as sim_sdk:
        sim_app = ImednetTuiApp(sim_sdk)
        async with sim_app.run_test() as pilot:
            await pilot.pause()
            assert sim_app.sub_title == "Env: Simulation"

    # 2. Async simulation SDK -> Env: Simulation
    async with AsyncImednetSDK(simulation_mode=True) as async_sim_sdk:
        async_sim_app = ImednetTuiApp(async_sim_sdk)
        async with async_sim_app.run_test() as pilot:
            await pilot.pause()
            assert async_sim_app.sub_title == "Env: Simulation"

    # 3. Client base_url when config.base_url is None (e.g. default ImednetSDK construction)
    class _ClientUrlFacade:
        def __init__(self) -> None:
            self.config = MagicMock(base_url=None, simulation_mode=False)
            self.client = MagicMock(
                base_url="https://staging.imednetapi.com",
                simulation_mode=False,
            )

        @property
        def _base_url(self) -> str:
            raise AssertionError("Must not read private _base_url")

        async def get_studies(self, **_filters: Any) -> list[Any]:
            return []

    client_sdk: Any = _ClientUrlFacade()
    client_app = ImednetTuiApp(client_sdk)
    async with client_app.run_test() as pilot:
        await pilot.pause()
        assert client_app.sub_title == "Env: https://staging.imednetapi.com"

    # 4. Bare facade without config or client -> DEFAULT_BASE_URL (never None or Unknown)
    class _BareFacade:
        @property
        def _base_url(self) -> str:
            raise AssertionError("Must not read private _base_url")

        async def get_studies(self, **_filters: Any) -> list[Any]:
            return []

    bare_sdk: Any = _BareFacade()
    bare_app = ImednetTuiApp(bare_sdk)
    async with bare_app.run_test() as pilot:
        await pilot.pause()
        assert bare_app.sub_title == f"Env: {DEFAULT_BASE_URL}"
        assert "None" not in bare_app.sub_title
        assert "Unknown" not in bare_app.sub_title


@pytest.mark.asyncio
async def test_job_monitor_facade_only_no_private_probes_and_skips_unbacked_result_url() -> None:
    """AC 8 & Req 10: JobMonitor uses ImednetFacade without private probes and skips unbacked resultUrl."""
    import re
    from pathlib import Path

    # 1. Verify zero private attribute or deprecated async_get_* probe tokens in imednet_tui source
    tui_src_dir = Path(__file__).resolve().parents[1] / "src" / "imednet_tui"
    forbidden_probes = (
        "_fetch_result_url",
        "_async_client",
        "_client",
        "_mock_children",
        "__self__",
    )
    for py_file in tui_src_dir.rglob("*.py"):
        content = py_file.read_text(encoding="utf-8")
        for probe in forbidden_probes:
            pattern = rf"(?<![A-Za-z0-9_]){re.escape(probe)}(?![A-Za-z0-9_])"
            assert re.search(pattern, content) is None, (
                f"Forbidden private probe {probe!r} found in {py_file}"
            )
        assert re.search(r"(?<![A-Za-z0-9_])async_get_[A-Za-z0-9_]+", content) is None, (
            f"Deprecated async_get_* probe found in {py_file}"
        )

    # 2. Strict custom AsyncImednetFacade that raises AssertionError on any private attribute probe
    class _StrictAsyncFacade:
        def __init__(self) -> None:
            self.get_job_calls = 0
            self.fetch_calls = 0

        def __getattr__(self, name: str) -> Any:
            if name.startswith("_"):
                raise AssertionError(f"Private attribute probe {name!r} is forbidden")
            raise AttributeError(name)

        async def get_job(self, study_key: str, batch_id: str) -> JobStatus:
            assert study_key == "STUDY-STRICT"
            self.get_job_calls += 1
            return JobStatus(
                batch_id=batch_id,
                state=JobState.COMPLETED,
                result_url=f"https://results.strict.example/{batch_id}",
            )

    strict_facade: Any = _StrictAsyncFacade()
    monitor = JobMonitor(strict_facade)
    monitor.current_study_key = "STUDY-STRICT"
    monitor.track_jobs(["B-STRICT"], refresh=False)

    # First refresh: polls get_job via SPI without private probes or unbacked resultUrl calls
    await monitor.refresh_jobs()
    assert strict_facade.get_job_calls == 1
    assert strict_facade.fetch_calls == 0
    entry = monitor._entries_for_study("STUDY-STRICT")["B-STRICT"]  # noqa: SLF001
    assert entry.is_terminal is True
    assert entry.last_job.total_records is None
    assert entry.last_job.failed_records is None
    assert "total=-, failed=-" in str(monitor.render())

    # Second refresh: terminal entry stays frozen without redundant polling
    await monitor.refresh_jobs()
    assert strict_facade.get_job_calls == 1
    assert strict_facade.fetch_calls == 0


@pytest.mark.asyncio
async def test_job_monitor_preserves_failure_warning_and_toggles_inline_detail_panel() -> None:
    """Preserve JobFailedError warnings and inspect sanitized result/record errors inline."""
    from textual.color import Color

    from imednet.models.jobs import JobState, JobStatus
    from imednet.models.sites import Site
    from imednet.models.studies import Study

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.get_studies = AsyncMock(
        return_value=[Study(study_key="STUDY-DETAIL", study_name="Detail Study")]
    )
    sdk.get_sites = AsyncMock(
        return_value=[Site(study_key="STUDY-DETAIL", site_id=10, site_name="Site Ten")]
    )
    sdk.get_subjects = AsyncMock(return_value=[])

    res_err_job = JobStatus(
        job_id="BATCH-RES-ERR",
        batch_id="BATCH-RES-ERR",
        state=JobState.COMPLETED,
        progress=100,
        total_records=5,
        failed_records=0,
        result_error="502 Bad Gateway x-api-key: raw-res-secret patient_name=Alice Smith",
    )
    rec_err_job = JobStatus(
        job_id="BATCH-REC-ERR",
        batch_id="BATCH-REC-ERR",
        state=JobState.COMPLETED,
        progress=100,
        total_records=4,
        failed_records=2,
        results=[
            {
                "status": "FAILED",
                "recordId": 42,
                "subjectKey": "SUBJ-007",
                "formKey": "AE",
                "patient_name": "Jane Doe",
                "api_key": "sk-secret-inline",  # pragma: allowlist secret
                "error": "Invalid onset date for ssn=123-45-6789",
            },
            {
                "status": "ERROR",
                "record_id": 43,
                "subject_key": "SUBJ-008",
                "errors": ["Missing AE severity for email=jane@example.com"],
            },
        ],
    )
    clean_job = JobStatus(
        job_id="BATCH-OK",
        batch_id="BATCH-OK",
        state=JobState.COMPLETED,
        progress=100,
        total_records=3,
        failed_records=0,
    )

    jobs_by_id = {
        "BATCH-RES-ERR": res_err_job,
        "BATCH-REC-ERR": rec_err_job,
        "BATCH-OK": clean_job,
    }
    sdk.get_job = AsyncMock(side_effect=lambda _sk, jid: jobs_by_id[jid])
    sdk.async_client = MagicMock()
    sdk.async_client.fetch_external_url = AsyncMock(
        side_effect=RuntimeError(
            "502 Bad Gateway x-api-key: raw-res-secret patient_name=Alice Smith"
        )
    )

    app = ImednetTuiApp(
        sdk,
        high_contrast=True,
        study_key="STUDY-DETAIL",
        batch_ids=["BATCH-RES-ERR", "BATCH-REC-ERR", "BATCH-OK"],
    )
    async with app.run_test(size=(120, 32)) as pilot:
        await pilot.pause()
        await pilot.pause()

        dashboard = app.screen
        assert isinstance(dashboard, DashboardScreen)
        job_monitor = dashboard.query_one(JobMonitor)
        notice = job_monitor.query_one("#job_monitor_notice", Static)
        job_table = job_monitor.query_one("#job_table", JobTable)
        detail_panel = job_monitor.query_one("#job_detail_panel", JobDetailPanel)

        rendered_summary = str(job_monitor.render())
        assert "502 Bad Gateway" in rendered_summary
        assert "raw-res-secret" not in rendered_summary
        assert "Alice Smith" not in rendered_summary
        assert "***MASKED***" in rendered_summary
        assert "failed_records=2" in rendered_summary
        assert "Jane Doe" not in rendered_summary
        assert "123-45-6789" not in rendered_summary

        notice_text = str(notice.render())
        assert "Warning:" in notice_text
        assert "BATCH-RES-ERR" in notice_text
        assert "BATCH-REC-ERR" in notice_text
        assert "raw-res-secret" not in notice_text
        assert "Alice Smith" not in notice_text
        assert "Jane Doe" not in notice_text

        # Detail panel is hidden initially (no modal overlays)
        assert not detail_panel.has_class("visible")
        assert len(app.screen_stack) <= 2

        # Activate a site filter so we can verify Escape closes #job_detail_panel first
        dashboard.on_site_list_site_selected(SiteList.SiteSelected("10", "Site Ten"))
        await pilot.pause()
        assert dashboard.selected_site_id == "10"

        # Press Enter on row 0 (BATCH-RES-ERR) -> opens inline #job_detail_panel
        job_table.focus()
        job_table.move_cursor(row=0)
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()

        assert detail_panel.has_class("visible")
        assert detail_panel.styles.background == Color.parse("#000000")
        assert detail_panel.styles.color == Color.parse("#FFFFFF")
        panel_text_res = str(detail_panel.render())
        assert "BATCH-RES-ERR" in panel_text_res
        assert "Result Error:" in panel_text_res
        assert "502 Bad Gateway" in panel_text_res
        assert "raw-res-secret" not in panel_text_res
        assert "Alice Smith" not in panel_text_res
        assert "***MASKED***" in panel_text_res

        # Move to row 1 (BATCH-REC-ERR) and press Space -> switches inline panel to BATCH-REC-ERR
        job_table.move_cursor(row=1)
        await pilot.pause()
        await pilot.press("space")
        await pilot.pause()

        assert detail_panel.has_class("visible")
        panel_text_rec = str(detail_panel.render())
        assert "BATCH-REC-ERR" in panel_text_rec
        assert "Record Errors (2):" in panel_text_rec
        assert "recordId=42" in panel_text_rec
        assert "subjectKey=SUBJ-007" in panel_text_rec
        assert "SUBJ-008" in panel_text_rec
        assert "Jane Doe" not in panel_text_rec
        assert "123-45-6789" not in panel_text_rec
        assert "jane@example.com" not in panel_text_rec
        assert "sk-secret-inline" not in panel_text_rec
        assert "***MASKED***" in panel_text_rec

        # Pressing Space again on the same row toggles #job_detail_panel closed
        await pilot.press("space")
        await pilot.pause()
        assert not detail_panel.has_class("visible")

        # Re-open on clean job (row 2) -> shows "No errors reported."
        job_table.move_cursor(row=2)
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert detail_panel.has_class("visible")
        assert "No errors reported." in str(detail_panel.render())

        # First Escape closes #job_detail_panel without clearing active site filter
        await pilot.press("escape")
        await pilot.pause()
        assert not detail_panel.has_class("visible")
        assert dashboard.selected_site_id == "10"

        # Second Escape clears active site filter
        await pilot.press("escape")
        await pilot.pause()
        assert dashboard.selected_site_id is None


@pytest.mark.asyncio
async def test_batch_input_preflight_validation_and_terminal_path_traversal_error() -> None:
    """Reject invalid #batch_id_input segments before polling and mark PathTraversalValidationError terminal."""
    from imednet.models.studies import Study
    from imednet.spi.utils import PathTraversalValidationError

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.get_studies = AsyncMock(
        return_value=[Study(study_key="STUDY-SAFE", study_name="Safe Study")]
    )
    sdk.get_sites = AsyncMock(return_value=[])
    sdk.get_subjects = AsyncMock(return_value=[])
    sdk.get_job = AsyncMock()

    notifications: list[tuple[str, str]] = []
    app = ImednetTuiApp(sdk, study_key="STUDY-SAFE")
    orig_notify = app.notify

    def _capture_notify(message: Any, *args: Any, **kwargs: Any) -> Any:
        notifications.append((str(message), str(kwargs.get("severity", "information"))))
        return orig_notify(message, *args, **kwargs)

    app.notify = _capture_notify  # type: ignore[method-assign]

    async with app.run_test(size=(120, 30)) as pilot:
        await pilot.pause()
        job_monitor = app.screen.query_one(JobMonitor)
        notice = job_monitor.query_one("#job_monitor_notice", Static)
        batch_input = job_monitor.query_one("#batch_id_input", Input)
        job_table = job_monitor.query_one("#job_table", JobTable)

        for bad_token in ("../bad-segment", "BATCH?foo=1"):
            notifications.clear()
            batch_input.focus()
            batch_input.value = bad_token
            await pilot.press("enter")
            await pilot.pause()

            assert batch_input.value == bad_token
            assert job_table.row_count == 0
            assert "Validation Warning:" in str(notice.render())
            assert any(sev == "warning" for _, sev in notifications)
            sdk.get_job.assert_not_called()

        # Also verify _poll_tracked_entry marks PathTraversalValidationError terminal without re-polling
        sdk.get_job = AsyncMock(
            side_effect=PathTraversalValidationError("batch_id must not contain '..'")
        )
        job_monitor.track_jobs(["../forced-bad"], study_key="STUDY-SAFE", refresh=False)
        await job_monitor.refresh_jobs()
        assert sdk.get_job.call_count == 1
        assert [str(c) for c in job_table.get_row_at(0)[:2]] == ["../forced-bad", "INVALID"]
        assert "batch_id" in str(notice.render())
        assert job_monitor.is_polling_active is False

        # Neither interval refresh nor manual retry_placeholders refresh re-polls it
        await job_monitor.refresh_jobs()
        await job_monitor.refresh_jobs(retry_placeholders=True)
        assert sdk.get_job.call_count == 1


@pytest.mark.asyncio
async def test_unassigned_cli_batches_render_queued_and_poll_on_study_selection() -> None:
    """Show CLI batch_ids as QUEUED when study_key=None and poll upon Study selection."""
    from imednet.models.jobs import JobState, JobStatus
    from imednet.models.studies import Study

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.get_studies = AsyncMock(
        return_value=[Study(study_key="STUDY-Q", study_name="Queued Study")]
    )
    sdk.get_sites = AsyncMock(return_value=[])
    sdk.get_subjects = AsyncMock(return_value=[])
    sdk.get_job = AsyncMock(
        side_effect=lambda _sk, jid: JobStatus(
            job_id=jid,
            batch_id=jid,
            state=JobState.COMPLETED,
            progress=100,
            total_records=8,
            failed_records=0,
        )
    )

    app = ImednetTuiApp(sdk, batch_ids=["BATCH-01", "BATCH-02"], study_key=None)
    async with app.run_test(size=(120, 30)) as pilot:
        await pilot.pause()
        dashboard = app.screen
        assert isinstance(dashboard, DashboardScreen)
        job_monitor = dashboard.query_one(JobMonitor)
        notice = job_monitor.query_one("#job_monitor_notice", Static)
        job_table = job_monitor.query_one("#job_table", JobTable)
        detail_panel = job_monitor.query_one("#job_detail_panel", JobDetailPanel)

        assert job_table.row_count == 2
        assert [str(c) for c in job_table.get_row_at(0)[:2]] == ["BATCH-01", "QUEUED"]
        assert [str(c) for c in job_table.get_row_at(1)[:2]] == ["BATCH-02", "QUEUED"]
        assert "Queued Jobs (2)" in str(notice.render())
        assert "BATCH-01" in str(notice.render())
        assert job_monitor.is_polling_active is False
        sdk.get_job.assert_not_called()

        # Inspecting a QUEUED job opens #job_detail_panel cleanly
        job_table.focus()
        job_table.move_cursor(row=0)
        await pilot.press("enter")
        await pilot.pause()
        assert detail_panel.has_class("visible")
        assert "BATCH-01 [QUEUED]" in str(detail_panel.render())

        # Untracking BATCH-02 while queued updates the table to 1 queued row
        job_table.move_cursor(row=1)
        await pilot.press("delete")
        await pilot.pause()
        assert job_table.row_count == 1
        assert str(job_table.get_row_at(0)[0]) == "BATCH-01"

        # Selecting a Study binds and polls BATCH-01 immediately
        study_list = dashboard.query_one(StudyList)
        study_list.focus()
        study_list.index = 0
        await pilot.press("enter")
        await pilot.pause()
        await pilot.pause()

        sdk.get_job.assert_called_once_with("STUDY-Q", "BATCH-01")
        assert job_table.row_count == 1
        assert [str(c) for c in job_table.get_row_at(0)[:2]] == ["BATCH-01", "COMPLETED"]


@pytest.mark.asyncio
async def test_textual_log_handler_and_sanitize_text_mask_phi_and_preserve_relational_keys() -> (
    None
):
    """Mask Subject PHI dicts and key-value substrings to ***MASKED*** while preserving relational keys."""
    from imednet.spi.utils import global_sensitivity_registry
    from imednet_tui.app import LogViewer, _sanitize_text

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.get_studies = AsyncMock(return_value=[])

    global_sensitivity_registry.add_sensitive_key("custom_mrn")
    try:
        app = ImednetTuiApp(sdk)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            imednet_logger = logging.getLogger("imednet")

            # 1. Structured dict payload via logger
            imednet_logger.info(
                {
                    "study_key": "STUDY-REL-1",
                    "subject_key": "SUBJ-REL-2",
                    "record_id": "REC-REL-3",
                    "usubjid": "USUBJ-REL-4",
                    "subjid": "SUBJID-REL-5",
                    "studyid": "STUDYID-REL-6",
                    "patient_name": "Jane Doe",
                    "ssn": "123-45-6789",
                    "dob": "1980-04-15",
                    "email": "jane.doe@example.com",
                    "brthdtc": "1980-04-15",
                    "custom_mrn": "MRN-998877",
                }
            )

            # 2. Formatted key-value text payload via logger
            imednet_logger.warning(
                "Subject audit study_key=STUDY-REL-1 subject_key=SUBJ-REL-2 "
                "patient_name='John Roe' ssn=987-65-4321, dob: 1975-12-31; "
                "email=john.roe@example.org brthdtc=1975-12-31 custom_mrn=\"MRN-112233\""
            )
            await pilot.pause()

            log_viewer = app.screen.query_one(LogViewer)
            rendered_logs = "\n".join(str(line) for line in log_viewer.lines)

            assert "***MASKED***" in rendered_logs
            for leaked_phi in (
                "Jane Doe",
                "John Roe",
                "123-45-6789",
                "987-65-4321",
                "1980-04-15",
                "1975-12-31",
                "jane.doe@example.com",
                "john.roe@example.org",
                "MRN-998877",
                "MRN-112233",
            ):
                assert leaked_phi not in rendered_logs

            for relational_id in (
                "STUDY-REL-1",
                "SUBJ-REL-2",
                "REC-REL-3",
                "USUBJ-REL-4",
                "SUBJID-REL-5",
                "STUDYID-REL-6",
            ):
                assert relational_id in rendered_logs

            direct = _sanitize_text(
                RuntimeError(
                    "Failed record_id=77 patient_name= Clara Oswald & email=clara@tardis.uk"
                )
            )
            assert "record_id=77" in direct
            assert "Clara Oswald" not in direct
            assert "clara@tardis.uk" not in direct
            assert "***MASKED***" in direct
    finally:
        global_sensitivity_registry.remove_sensitive_key("custom_mrn")


@pytest.mark.asyncio
async def test_split_job_detail_panel_80x24_retains_table_rows_and_keyboard_scrolls() -> None:
    """AC 1: On 80x24 Pilot viewport, opening #job_detail_panel retains >= 2 #job_table rows and Tab + PageDown scrolls."""
    from imednet.models.jobs import JobState, JobStatus
    from imednet.models.studies import Study
    from imednet_tui.app import JobDetailPanel, JobTable

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.get_studies = AsyncMock(
        return_value=[Study(study_key="STUDY-80X24", study_name="Compact Split Study")]
    )
    sdk.get_sites = AsyncMock(return_value=[])
    sdk.get_subjects = AsyncMock(return_value=[])

    many_errors = [
        {
            "status": "FAILED",
            "recordId": idx,
            "subjectKey": f"SUBJ-{idx:03d}",
            "formKey": "AE",
            "error": f"Validation failure #{idx} for ssn==123-45-{idx:04d}",
        }
        for idx in range(1, 25)
    ]

    async def _get_job(_sk: str, bid: str) -> JobStatus:
        return JobStatus(
            job_id=f"J-{bid}",
            batch_id=bid,
            state=JobState.COMPLETED,
            date_created="2026-11-24 09:00:00",
            date_started="2026-11-24 09:00:05",
            date_finished="2026-11-24 09:01:10",
            progress=100,
            total_records=24,
            failed_records=24 if bid == "BATCH-1" else 0,
            results=many_errors if bid == "BATCH-1" else [],
        )

    sdk.get_job = AsyncMock(side_effect=_get_job)

    app = ImednetTuiApp(
        sdk,
        study_key="STUDY-80X24",
        batch_ids=["BATCH-1", "BATCH-2", "BATCH-3", "BATCH-4"],
    )
    async with app.run_test(size=(80, 24)) as pilot:
        await _settle(pilot)
        job_table = app.screen.query_one("#job_table", JobTable)
        detail_panel = app.screen.query_one("#job_detail_panel", JobDetailPanel)

        job_table.focus()
        job_table.move_cursor(row=0)
        await pilot.pause()
        await pilot.press("enter")
        await _settle(pilot)

        assert detail_panel.has_class("visible")
        # Header consumes 1 row inside JobTable; verify >= 2 data rows remain visible on 80x24
        visible_data_rows = job_table.content_size.height - 1
        assert visible_data_rows >= 2
        assert job_table.row_count == 4

        # Tab focuses #job_detail_panel and PageDown advances scroll_y > 0.0
        await pilot.press("tab")
        await pilot.pause()
        assert app.focused is detail_panel
        assert detail_panel.scroll_y == 0.0

        await pilot.press("pagedown")
        await pilot.pause()
        assert detail_panel.scroll_y > 0.0
        after_pagedown = detail_panel.scroll_y

        await pilot.press("down")
        await pilot.pause()
        assert detail_panel.scroll_y >= after_pagedown

        await pilot.press("end")
        await pilot.pause()
        assert detail_panel.scroll_y == detail_panel.max_scroll_y > 0.0

        await pilot.press("up")
        await pilot.pause()
        assert detail_panel.scroll_y < detail_panel.max_scroll_y

        await pilot.press("pageup")
        await pilot.pause()
        await pilot.press("home")
        await pilot.pause()
        assert detail_panel.scroll_y == 0.0


@pytest.mark.asyncio
async def test_job_detail_panel_renders_six_field_metadata_and_explicit_not_found_diagnostic() -> (
    None
):
    """AC 2: #job_detail_panel renders all six Job fields, sanitized resultUrl/Record errors, and explicit NOT_FOUND diagnostic."""
    from imednet.models.jobs import JobState, JobStatus
    from imednet.models.studies import Study
    from imednet_tui.app import JobDetailPanel, JobTable

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.get_studies = AsyncMock(
        return_value=[Study(study_key="STUDY-META", study_name="Metadata Study")]
    )
    sdk.get_sites = AsyncMock(return_value=[])
    sdk.get_subjects = AsyncMock(return_value=[])

    full_job = JobStatus(
        jobId="JOB-9001",
        batchId="BATCH-META-1",
        state=JobState.COMPLETED,
        dateCreated="2026-11-24 08:00:00",
        dateStarted="2026-11-24 08:00:02",
        dateFinished="2026-11-24 08:00:19",
        progress=100,
        totalRecords=2,
        failedRecords=1,
        resultUrl=(
            "https://edc.test.imednetapi.com/api/v1/edc/results/BATCH-META-1"
            "?api_key=sec-url-token&filter=ssn%3D%3D123-45-6789"  # pragma: allowlist secret
        ),
        results=[
            {
                "status": "FAILED",
                "recordId": 101,
                "subjectKey": "SUBJ-101",
                "error": 'Rejected patientName=="Alice Wonderland"',
            }
        ],
    )

    async def _get_job(_sk: str, bid: str) -> JobStatus:
        if bid == "BATCH-MISSING-MSG":
            raise NotFoundError("Batch BATCH-MISSING-MSG not found", status_code=404)
        if bid == "BATCH-MISSING-EMPTY":
            raise NotFoundError("", status_code=404)
        return full_job

    sdk.get_job = AsyncMock(side_effect=_get_job)

    app = ImednetTuiApp(
        sdk,
        study_key="STUDY-META",
        batch_ids=["BATCH-META-1", "BATCH-MISSING-MSG", "BATCH-MISSING-EMPTY"],
    )
    async with app.run_test(size=(100, 30)) as pilot:
        await _settle(pilot)
        job_table = app.screen.query_one("#job_table", JobTable)
        detail_panel = app.screen.query_one("#job_detail_panel", JobDetailPanel)

        job_table.focus()
        job_table.move_cursor(row=0)
        await pilot.press("enter")
        await pilot.pause()

        rendered_meta = str(detail_panel.render())
        assert "Job ID: JOB-9001" in rendered_meta
        assert "Batch ID: BATCH-META-1" in rendered_meta
        assert "Status: COMPLETED" in rendered_meta
        assert "Created: 2026-11-24 08:00:00" in rendered_meta
        assert "Started: 2026-11-24 08:00:02" in rendered_meta
        assert "Finished: 2026-11-24 08:00:19" in rendered_meta
        assert "Result URL: https://edc.test.imednetapi.com/api/v1/edc/results/BATCH-META-1" in (
            rendered_meta
        )
        assert "api_key=***" in rendered_meta
        assert "Record Errors (1):" in rendered_meta
        assert "SUBJ-101" in rendered_meta
        assert "sec-url-token" not in rendered_meta
        assert "123-45-6789" not in rendered_meta
        assert "Alice Wonderland" not in rendered_meta
        assert "***MASKED***" in rendered_meta

        # Row 1 & Row 2: NOT_FOUND entries render explicit diagnostics and NEVER "No errors reported."
        for missing_row_idx, expected_bid in (
            (1, "BATCH-MISSING-MSG"),
            (2, "BATCH-MISSING-EMPTY"),
        ):
            job_table.move_cursor(row=missing_row_idx)
            await pilot.press("space")
            await pilot.pause()
            not_found_text = str(detail_panel.render())
            assert f"Batch ID: {expected_bid}" in not_found_text
            assert "Status: NOT_FOUND" in not_found_text
            assert "Job ID: -" in not_found_text
            assert "Created: -" in not_found_text
            assert "Started: -" in not_found_text
            assert "Finished: -" in not_found_text
            assert "Diagnostic:" in not_found_text
            assert "No errors reported." not in not_found_text


@pytest.mark.asyncio
async def test_batch_input_stages_queued_before_study_and_preserves_invalid_input() -> None:
    """AC 4: Submitting valid batch IDs before Study selection stages QUEUED rows; invalid input preserves text."""
    from textual.widgets import Input

    from imednet_tui.app import JobTable

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.get_studies = AsyncMock(return_value=[])
    sdk.get_sites = AsyncMock(return_value=[])
    sdk.get_subjects = AsyncMock(return_value=[])
    sdk.get_job = AsyncMock()

    app = ImednetTuiApp(sdk, study_key=None)
    async with app.run_test(size=(100, 28)) as pilot:
        await _settle(pilot)
        batch_input = app.screen.query_one("#batch_id_input", Input)
        job_table = app.screen.query_one("#job_table", JobTable)

        batch_input.focus()
        batch_input.value = "BATCH-001 BATCH-002"
        await pilot.press("enter")
        await pilot.pause()

        assert batch_input.value == ""
        assert job_table.row_count == 2
        assert [str(c) for c in job_table.get_row_at(0)[:2]] == ["BATCH-001", "QUEUED"]
        assert [str(c) for c in job_table.get_row_at(1)[:2]] == ["BATCH-002", "QUEUED"]
        sdk.get_job.assert_not_called()

        # Mixed valid + invalid input preserves text in #batch_id_input without adding BATCH-GOOD-1
        batch_input.focus()
        await pilot.pause()
        batch_input.value = "BATCH-GOOD-1 ../bad"
        await pilot.press("enter")
        await pilot.pause()

        assert app.focused is batch_input
        assert batch_input.value == "BATCH-GOOD-1 ../bad"
        assert job_table.row_count == 2
        assert "BATCH-GOOD-1" not in [
            str(job_table.get_row_at(i)[0]) for i in range(job_table.row_count)
        ]


@pytest.mark.asyncio
async def test_escape_on_logs_tab_clears_site_filter_first_while_job_detail_open() -> None:
    """AC 5: Pressing Escape on #logs-tab clears selected_site_id on the first keypress even if #job_detail_panel is open."""
    from textual.widgets import TabbedContent

    from imednet.models.jobs import JobState, JobStatus
    from imednet.models.sites import Site
    from imednet.models.studies import Study
    from imednet_tui.app import JobDetailPanel, JobTable

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.get_studies = AsyncMock(
        return_value=[Study(study_key="STUDY-ESC", study_name="Escape Study")]
    )
    sdk.get_sites = AsyncMock(
        return_value=[Site(study_key="STUDY-ESC", site_id=10, site_name="Site Ten")]
    )
    sdk.get_subjects = AsyncMock(return_value=[])
    sdk.get_job = AsyncMock(
        return_value=JobStatus(batch_id="BATCH-ESC", state=JobState.COMPLETED, progress=100)
    )

    app = ImednetTuiApp(sdk, study_key="STUDY-ESC", batch_ids=["BATCH-ESC"])
    async with app.run_test(size=(100, 30)) as pilot:
        await _settle(pilot)
        dashboard = app.screen
        assert isinstance(dashboard, DashboardScreen)
        job_table = dashboard.query_one("#job_table", JobTable)
        detail_panel = dashboard.query_one("#job_detail_panel", JobDetailPanel)
        bottom_pane = dashboard.query_one("#bottom-pane", TabbedContent)

        # Open #job_detail_panel on #jobs-tab and activate a Site filter
        job_table.focus()
        await pilot.press("enter")
        await pilot.pause()
        assert detail_panel.has_class("visible")

        dashboard.on_site_list_site_selected(SiteList.SiteSelected("10", "Site Ten"))
        await _settle(pilot)
        assert dashboard.selected_site_id == "10"

        # Switch to #logs-tab and press Escape ONCE -> clears selected_site_id immediately
        bottom_pane.active = "logs-tab"
        await pilot.pause()
        await pilot.press("escape")
        await _settle(pilot)
        assert dashboard.selected_site_id is None
        assert detail_panel.has_class("visible")

        # Switch back to #jobs-tab, focus #job_detail_panel, press Escape -> closes panel and restores focus to #job_table
        bottom_pane.active = "jobs-tab"
        detail_panel.focus()
        await pilot.pause()
        assert app.focused is detail_panel
        await pilot.press("escape")
        await pilot.pause()
        assert not detail_panel.has_class("visible")
        assert app.focused is job_table


@pytest.mark.asyncio
async def test_tui_sanitizers_delegate_to_core_with_cached_study_phi_fields_without_global_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC 6: TUI masks URL/plain filters, multiline address JSON, and per-Study phi_fields without mutating global registry."""
    from imednet.models.jobs import JobState, JobStatus
    from imednet.models.studies import Study
    from imednet.models.study_config import StudyConfiguration
    from imednet.spi.utils import global_sensitivity_registry
    from imednet_tui import app as tui_app_mod
    from imednet_tui.app import JobDetailPanel, JobTable, LogViewer

    resolve_calls: list[str] = []

    def _fake_resolve(study_key: str | None) -> StudyConfiguration | None:
        if study_key:
            resolve_calls.append(study_key)
        if study_key == "STUDY-PHI-A":
            return StudyConfiguration(
                studyKey="STUDY-PHI-A",
                version="1.0",
                reportingProfile="general",
                phiFields=["customChartNumber", "subject_key"],
            )
        return None

    monkeypatch.setattr(tui_app_mod, "resolve_study_configuration", _fake_resolve)

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    sdk.get_studies = AsyncMock(
        return_value=[
            Study(study_key="STUDY-PHI-A", study_name="PHI Study A"),
            Study(study_key="STUDY-PHI-B", study_name="PHI Study B"),
        ]
    )
    sdk.get_sites = AsyncMock(return_value=[])
    sdk.get_subjects = AsyncMock(return_value=[])
    sdk.get_job = AsyncMock(
        return_value=JobStatus(
            jobId="J-PHI-1",
            batchId="BATCH-PHI-1",
            state=JobState.COMPLETED,
            progress=100,
            totalRecords=1,
            failedRecords=1,
            resultUrl=(
                "https://edc.test.imednetapi.com/api/v1/edc/studies/STUDY-PHI-A/records"
                "?filter=ssn%3D%3D123-45-6789%3BcustomChartNumber%3D%3DCHART-A-777"
                "&recordDataFilter=patientName%3D%3D%22Jane+Doe%22%3Bemail%3D~jane%40example.com"
            ),
            results=[
                {
                    "status": "FAILED",
                    "recordId": 501,
                    "subjectKey": "SUBJ-EXEMPT-1",
                    "error": (
                        'Plain filter customChartNumber==CHART-A-888;ssn!=123-45-6789 '
                        'payload={\n  "study_key": "STUDY-PHI-A",\n  "usubjid": "USUBJ-9",\n'
                        '  "subjid": "SUBJID-9",\n  "studyid": "STUDY-PHI-A",\n'
                        '  "address": {\n    "street": "742 Evergreen Terrace",\n    "city": "Springfield"\n  }\n}'
                    ),
                }
            ],
        )
    )

    sens_before, exempt_before = global_sensitivity_registry.snapshot()

    app = ImednetTuiApp(sdk, study_key="STUDY-PHI-A", batch_ids=["BATCH-PHI-1"])
    async with app.run_test(size=(110, 30)) as pilot:
        await _settle(pilot)
        dashboard = app.screen
        assert isinstance(dashboard, DashboardScreen)
        log_viewer = dashboard.query_one(LogViewer)
        job_table = dashboard.query_one("#job_table", JobTable)
        detail_panel = dashboard.query_one("#job_detail_panel", JobDetailPanel)

        imednet_logger = logging.getLogger("imednet")
        imednet_logger.warning(
            "Request GET https://edc.test.imednetapi.com/api/v1/edc/studies/STUDY-PHI-A/records"
            "?filter=ssn%3D%3D123-45-6789%3Bsubject_key%3D%3DSUBJ-EXEMPT-1 "
            "plain customChartNumber: CHART-A-999; email=~jane@example.com; record_id=501"
        )
        log_viewer.write_lines(
            [
                "{",
                '  "study_key": "STUDY-PHI-A",',
                '  "subject_key": "SUBJ-EXEMPT-1",',
                '  "record_id": "501",',
                '  "usubjid": "USUBJ-9",',
                '  "subjid": "SUBJID-9",',
                '  "studyid": "STUDY-PHI-A",',
                '  "custom_chart_number": "CHART-A-555",',
                '  "address": {',
                '    "street": "742 Evergreen Terrace",',
                '    "city": "Springfield"',
                "  }",
                "}",
            ]
        )
        await pilot.pause()

        # Inspect job detail panel as well
        job_table.focus()
        await pilot.press("enter")
        await pilot.pause()

        logs_text = "\n".join(str(line) for line in log_viewer.lines)
        detail_text = str(detail_panel.render())

        for target in (logs_text, detail_text):
            assert "***MASKED***" in target
            for leaked in (
                "123-45-6789",
                "Jane",
                "Doe",
                "jane@example.com",
                "jane%40example.com",
                "742 Evergreen Terrace",
                "Springfield",
                "CHART-A-777",
                "CHART-A-888",
                "CHART-A-999",
                "CHART-A-555",
            ):
                assert leaked not in target

        for exempt_val in (
            "STUDY-PHI-A",
            "SUBJ-EXEMPT-1",
            "501",
            "USUBJ-9",
            "SUBJID-9",
        ):
            assert exempt_val in logs_text

        # Cached once per study across multiple log + detail renders
        assert resolve_calls.count("STUDY-PHI-A") == 1

        # Global registry was never mutated
        assert global_sensitivity_registry.snapshot() == (sens_before, exempt_before)
        assert not global_sensitivity_registry.is_sensitive("customChartNumber")

        # Switching to STUDY-PHI-B (which has no custom phiFields) does not mask customChartNumber
        study_list = dashboard.query_one(StudyList)
        study_list.post_message(StudyList.StudySelected("STUDY-PHI-B", "PHI Study B"))
        await _settle(pilot)
        imednet_logger.info("Study B audit customChartNumber=CHART-B-VISIBLE ssn=123-45-6789")
        await pilot.pause()
        updated_logs = "\n".join(str(line) for line in log_viewer.lines)
        assert "CHART-B-VISIBLE" in updated_logs
        assert "123-45-6789" not in updated_logs

        # Pressing 'r' invalidates per-study cache and re-resolves active study once
        calls_before_refresh = len(resolve_calls)
        await pilot.press("r")
        await _settle(pilot)
        assert len(resolve_calls) >= calls_before_refresh + 1


@pytest.mark.asyncio
async def test_tui_selective_result_url_resolution_and_unresolved_notice() -> None:
    """AC 1 & AC 2: Background polling skips resultUrl; inspecting resolves once, extracts REJECTED/variableErrors, and updates Failed/red styling."""
    import asyncio

    from imednet import AsyncImednetSDK
    from imednet.models.jobs import JobState, JobStatus
    from imednet.models.sites import Site
    from imednet.models.studies import Study
    from imednet.simulation import SimulationState, create_simulation_transport

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.get_studies = AsyncMock(
        return_value=[Study(study_key="STUDY-SEL", study_name="Selective Study")]
    )
    sdk.get_sites = AsyncMock(
        return_value=[Site(study_key="STUDY-SEL", site_id=1, site_name="Site One")]
    )
    sdk.get_subjects = AsyncMock(return_value=[])

    unresolved_job = JobStatus(
        job_id="BATCH-SEL-1",
        batch_id="BATCH-SEL-1",
        state=JobState.COMPLETED,
        progress=100,
        total_records=3,
        successful_records=3,
        failed_records=0,
        result_url="https://edc.example.test/api/v1/edc/studies/STUDY-SEL/jobs/BATCH-SEL-1/results",
    )
    resolved_job = JobStatus(
        job_id="BATCH-SEL-1",
        batch_id="BATCH-SEL-1",
        state=JobState.COMPLETED,
        progress=100,
        total_records=3,
        successful_records=1,
        failed_records=2,
        result_url=unresolved_job.result_url,
        results=[
            {"recordId": 101, "subjectKey": "SUBJ-01", "formKey": "F_DM", "status": "SUCCESS"},
            {
                "recordId": None,
                "subjectKey": "SUBJ-02",
                "formKey": "F_AE",
                "status": "REJECTED",
                "error": "Onset date invalid for ssn=123-45-6789 api_key=sk-tui-secret",  # pragma: allowlist secret
            },
            {
                "recordId": None,
                "subjectKey": "SUBJ-03",
                "formKey": "F_VS",
                "status": "COMPLETED",
                "variableErrors": [
                    {
                        "variable": "V_SYSBP",
                        "message": "Out of range email=patient@example.com",
                    }
                ],
            },
        ],
    )

    sdk.get_job = AsyncMock(return_value=unresolved_job)
    gate = asyncio.Event()

    async def _gated_poll_job(
        study_key: str,
        batch_id: str,
        *,
        interval: int = 5,
        timeout: int = 300,
        resolve_results: bool = False,
    ) -> JobStatus:
        assert study_key == "STUDY-SEL"
        assert batch_id == "BATCH-SEL-1"
        assert resolve_results is True
        await gate.wait()
        return resolved_job

    sdk.poll_job = AsyncMock(side_effect=_gated_poll_job)

    app = ImednetTuiApp(sdk, study_key="STUDY-SEL", batch_ids=["BATCH-SEL-1"])
    async with app.run_test(size=(110, 30)) as pilot:
        await _settle(pilot)
        dashboard = app.screen
        assert isinstance(dashboard, DashboardScreen)
        job_monitor = dashboard.query_one("#job_monitor", JobMonitor)
        job_table = dashboard.query_one("#job_table", JobTable)
        detail_panel = dashboard.query_one("#job_detail_panel", JobDetailPanel)

        # 1. Background polling called get_job ONLY and never fetched resultUrl
        assert sdk.get_job.await_count == 1
        assert sdk.poll_job.await_count == 0
        await job_monitor.refresh_jobs()
        assert sdk.get_job.await_count == 1
        assert sdk.poll_job.await_count == 0

        # 2. Opening JobDetailPanel while resultUrl is unresolved never claims "No errors reported."
        job_table.focus()
        await pilot.press("enter")
        await pilot.pause()
        pending_detail = str(detail_panel.render())
        assert detail_panel.display is True
        assert "No errors reported." not in pending_detail
        assert "resultUrl" in pending_detail

        # 3. Release resultUrl resolution: extracts REJECTED + variableErrors, masks PHI/secrets, updates Failed=2 and red state
        gate.set()
        await _settle(pilot)

        assert sdk.poll_job.await_count == 1
        resolved_detail = str(detail_panel.render())
        assert "No errors reported." not in resolved_detail
        assert "SUBJ-02" in resolved_detail
        assert "F_AE" in resolved_detail
        assert "SUBJ-03" in resolved_detail
        assert "V_SYSBP: Out of range" in resolved_detail
        for leaked in ("123-45-6789", "sk-tui-secret", "patient@example.com"):
            assert leaked not in resolved_detail

        row_cells = job_table.get_row_at(0)
        state_cell = row_cells[1]
        failed_cell = row_cells[4]
        assert str(failed_cell) == "2"
        assert state_cell.style == "#FF6B81"

        # 4. Re-toggling detail panel does NOT re-fetch resultUrl
        await pilot.press("enter")
        await pilot.pause()
        assert detail_panel.display is False
        await pilot.press("enter")
        await _settle(pilot)
        assert detail_panel.display is True
        assert sdk.poll_job.await_count == 1

    # 5. End-to-end simulation mode verification: SimulationState omits inline results until TUI inspects
    sim_state = SimulationState()
    sim_state.jobs["BATCH-SIM-TUI"] = {
        "jobId": "BATCH-SIM-TUI",
        "batchId": "BATCH-SIM-TUI",
        "studyKey": "STUDY",
        "state": "COMPLETED",
        "progress": 100,
        "totalRecords": 2,
        "successfulRecords": 2,
        "failedRecords": 0,
        "_results": [
            {"recordId": 801, "subjectKey": "SUB1", "formKey": "F_VS", "status": "SUCCESS"},
            {
                "recordId": None,
                "subjectKey": "SUB1",
                "formKey": "F_VS",
                "status": "REJECTED",
                "variableErrors": [{"variable": "V_WEIGHT", "message": "Must be positive"}],
            },
        ],
    }
    sim_transport = create_simulation_transport(sim_state)
    async with AsyncImednetSDK(transport=sim_transport, simulation_mode=True) as sim_sdk:
        sim_app = ImednetTuiApp(sim_sdk, study_key="STUDY", batch_ids=["BATCH-SIM-TUI"])
        async with sim_app.run_test(size=(110, 30)) as pilot:
            await _settle(pilot)
            sim_dash = sim_app.screen
            assert isinstance(sim_dash, DashboardScreen)
            sim_table = sim_dash.query_one("#job_table", JobTable)
            sim_detail = sim_dash.query_one("#job_detail_panel", JobDetailPanel)

            # Before inspect, inline results were omitted so Failed shows 0
            assert str(sim_table.get_row_at(0)[4]) == "0"
            sim_table.focus()
            await pilot.press("enter")
            await _settle(pilot)

            assert str(sim_table.get_row_at(0)[4]) == "1"
            sim_detail_text = str(sim_detail.render())
            assert "V_WEIGHT: Must be positive" in sim_detail_text
            assert "No errors reported." not in sim_detail_text


def test_tui_lazy_package_exports_and_callable_helpers() -> None:
    """Cover lazy imednet_tui package exports and callable/kwarg resolution helpers."""
    import imednet_tui
    from imednet.models.jobs import JobState, JobStatus
    from imednet_tui.app import (
        _build_supported_kwargs,
        _extract_entry_row,
        _extract_job_record_error_lines,
        _get_configured_callable,
        _TrackedJobEntry,
    )

    saved = imednet_tui.__dict__.pop("JobTable", None)
    try:
        resolved_cls = imednet_tui.JobTable
        assert resolved_cls.__name__ == "JobTable"
        assert "JobTable" in imednet_tui.__dict__
    finally:
        if saved is not None:
            imednet_tui.__dict__["JobTable"] = saved

    with pytest.raises(AttributeError):
        _ = imednet_tui.NonExistentTuiSymbol  # type: ignore[attr-defined]

    exported = dir(imednet_tui)
    assert set(imednet_tui.__all__).issubset(set(exported))

    # _get_configured_callable edge cases across None, mocks, non-callables, and property errors
    assert _get_configured_callable(None, "poll_job") is None

    mock_sdk = MagicMock(spec=ImednetFacade)
    # Unconfigured mock child -> ignored
    assert _get_configured_callable(mock_sdk, "poll_job") is None

    # Configured child mock via return_value
    sample_status = JobStatus(batch_id="B-1", state=JobState.COMPLETED)
    mock_sdk_ret = MagicMock(spec=ImednetFacade)
    mock_sdk_ret.poll_job.return_value = sample_status
    assert callable(_get_configured_callable(mock_sdk_ret, "poll_job"))

    # Configured child mock via side_effect
    mock_sdk_se = MagicMock(spec=ImednetFacade)
    mock_sdk_se.poll_job.side_effect = lambda *_a, **_k: sample_status
    assert callable(_get_configured_callable(mock_sdk_se, "poll_job"))

    # Non-callable attribute on mock
    mock_non_callable = MagicMock()
    type(mock_non_callable).not_a_fn = property(lambda _self: 123)
    assert _get_configured_callable(mock_non_callable, "not_a_fn") is None

    # Property raising RuntimeError on mock and plain object
    mock_broken = MagicMock()
    type(mock_broken).boom = property(
        lambda _self: (_ for _ in ()).throw(RuntimeError("broken attr"))
    )
    assert _get_configured_callable(mock_broken, "boom") is None

    class _MethodMock(MagicMock):
        def custom_fn(self) -> str:
            return "ok"

    assert callable(_get_configured_callable(_MethodMock(), "custom_fn"))

    class _BrokenObj:
        @property
        def poll_job(self) -> Any:
            raise RuntimeError("boom")

    assert _get_configured_callable(_BrokenObj(), "poll_job") is None

    # _build_supported_kwargs with uninspectable callable, **kwargs, and fixed kwargs
    class _UninspectableCallable:
        __signature__ = "invalid-signature"

        def __call__(self, *_args: Any, **_kwargs: Any) -> None:
            return None

    candidate = {"interval": 0.0, "timeout": 30.0, "resolve_results": True}
    assert _build_supported_kwargs(_UninspectableCallable(), candidate) == candidate
    assert _build_supported_kwargs(lambda *_a, **_kw: None, candidate) == candidate
    assert _build_supported_kwargs(
        lambda study_key, batch_id, *, resolve_results=False: (
            study_key,
            batch_id,
            resolve_results,
        ),
        candidate,
    ) == {"resolve_results": True}

    # _extract_entry_row failed_records fallback to len(entry.record_errors) & _extract_job_record_error_lines
    raw_job = JobStatus(batch_id="B-ROW", state=JobState.COMPLETED, failed_records=None)
    row_entry = _TrackedJobEntry(
        job_id="B-ROW",
        last_job=raw_job,
        last_state=JobState.COMPLETED,
        is_terminal=True,
        record_errors=[None, {"subjectKey": "SUBJ-9", "formKey": "F_AE", "error": "Bad date"}],  # type: ignore[list-item]
    )
    assert _extract_entry_row(row_entry)[4] == "2"
    err_lines = _extract_job_record_error_lines(row_entry)
    assert len(err_lines) == 1
    assert "SUBJ-9" in err_lines[0]

    # Non-mounted RuntimeError fallback in _schedule_result_resolution_if_needed outside event loop
    class _SyncFetchFacade:
        def get_job(self, study_key: str, batch_id: str) -> JobStatus:
            return JobStatus(
                batch_id=batch_id,
                state=JobState.COMPLETED,
                result_url=f"https://edc.example.test/{study_key}/{batch_id}/results",
            )

        def poll_job(
            self,
            study_key: str,
            batch_id: str,
            *,
            resolve_results: bool = False,
        ) -> JobStatus:
            return JobStatus(
                batch_id=batch_id,
                state=JobState.COMPLETED,
                results=[],
            )

    sync_monitor = JobMonitor(_SyncFetchFacade())
    sync_monitor.current_study_key = "STUDY-SYNC-LOOP"
    no_loop_entry = sync_monitor._entries_for_study("STUDY-SYNC-LOOP")["B-NOLOOP"] = (
        _TrackedJobEntry(
            job_id="B-NOLOOP",
            last_job=JobStatus(
                batch_id="B-NOLOOP",
                state=JobState.COMPLETED,
                result_url="https://edc.example.test/STUDY-SYNC-LOOP/B-NOLOOP/results",
            ),
            last_state=JobState.COMPLETED,
            is_terminal=True,
        )
    )
    assert sync_monitor.toggle_job_detail("   ") is False
    assert sync_monitor.toggle_job_detail("B-NOLOOP") is True
    assert no_loop_entry.resolving_result is False
    assert no_loop_entry.result_resolved is False


@pytest.mark.asyncio
async def test_tui_on_demand_resolution_sync_poll_fetch_result_fallbacks_and_errors() -> None:
    """Exercise sync poll_job, sync/async jobs.fetch_result fallbacks, JobFailedError, and transport errors."""
    import asyncio

    from imednet.models.jobs import JobState, JobStatus
    from imednet.spi.utils import JobFailedError

    # 1. Guards: empty study_key, non-terminal job, existing result_error, and unbacked facade
    class _UnbackedFacade:
        async def get_job(self, study_key: str, batch_id: str) -> JobStatus:
            if batch_id == "B-PROC":
                return JobStatus(
                    batch_id=batch_id,
                    state=JobState.PROCESSING,
                    result_url=f"https://edc.example.test/{study_key}/{batch_id}/results",
                )
            if batch_id == "B-RESERR":
                return JobStatus(
                    batch_id=batch_id,
                    state=JobState.COMPLETED,
                    result_url=f"https://edc.example.test/{study_key}/{batch_id}/results",
                    result_error="502 Bad Gateway",
                )
            return JobStatus(
                batch_id=batch_id,
                state=JobState.COMPLETED,
                result_url=f"https://edc.example.test/{study_key}/{batch_id}/results",
            )

    unbacked_monitor = JobMonitor(_UnbackedFacade())
    assert await unbacked_monitor.resolve_job_result("B-TERM", study_key="") is False
    unbacked_monitor.current_study_key = "STUDY-GUARD"
    unbacked_monitor.track_jobs(["B-PROC", "B-RESERR", "B-TERM"], refresh=False)
    await unbacked_monitor.refresh_jobs()

    assert await unbacked_monitor.resolve_job_result("B-PROC") is False
    assert await unbacked_monitor.resolve_job_result("B-RESERR") is False
    assert await unbacked_monitor.resolve_job_result("B-TERM") is False
    assert unbacked_monitor.toggle_job_detail("B-TERM") is True
    assert "Unresolved resultUrl" in unbacked_monitor._detail_text

    # Resolving notice while resolving_result=True
    term_entry = unbacked_monitor._entries_for_study("STUDY-GUARD")["B-TERM"]
    term_entry.resolving_result = True
    unbacked_monitor._sync_job_detail_panel()
    assert "Resolving resultUrl record diagnostics on demand..." in unbacked_monitor._detail_text

    # 2. Sync poll_job (to_thread) covering clean JobStatus, JobFailedError, and unexpected Exception
    class _SyncPollFacade:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, bool]] = []

        def get_job(self, study_key: str, batch_id: str) -> JobStatus:
            return JobStatus(
                batch_id=None if batch_id == "B-NO-ATTR-ID" else batch_id,
                job_id=None if batch_id == "B-NO-ATTR-ID" else batch_id,
                state=JobState.COMPLETED,
                result_url=f"https://edc.example.test/{study_key}/{batch_id}/results",
            )

        def poll_job(
            self,
            study_key: str,
            batch_id: str,
            *,
            interval: float = 5.0,
            timeout: float = 300.0,
            resolve_results: bool = False,
        ) -> JobStatus:
            self.calls.append((study_key, batch_id, resolve_results))
            if batch_id == "B-CLEAN":
                return JobStatus(
                    batch_id=batch_id,
                    state=JobState.COMPLETED,
                    total_records=1,
                    successful_records=1,
                    failed_records=0,
                    results=[{"recordId": 1, "status": "SUCCESS"}],
                )
            if batch_id == "B-NO-ATTR-ID":
                failed_status = JobStatus(
                    batch_id=batch_id,
                    state=JobState.COMPLETED,
                    total_records=1,
                    successful_records=0,
                    failed_records=1,
                    results=[
                        {
                            "subjectKey": "SUBJ-ERR",
                            "formKey": "F_DM",
                            "status": "REJECTED",
                            "error": "Rejected ssn=123-45-6789",
                        }
                    ],
                )
                raise JobFailedError("Batch failed", failed_status)
            raise RuntimeError(
                "Connection reset api_key=sk-transport-secret email=bob@example.com"  # pragma: allowlist secret
            )

    sync_facade = _SyncPollFacade()
    sync_mon = JobMonitor(sync_facade)
    sync_mon.current_study_key = "STUDY-SYNC"
    sync_mon.track_jobs(["B-CLEAN", "B-NO-ATTR-ID", "B-BOOM"], refresh=False)
    await sync_mon.refresh_jobs()

    # Unmounted toggle_job_detail schedules background task onto running event loop
    assert sync_mon.toggle_job_detail("B-CLEAN") is True
    if sync_mon._detail_tasks:
        await asyncio.gather(*list(sync_mon._detail_tasks))
    assert ("STUDY-SYNC", "B-CLEAN", True) in sync_facade.calls
    assert "No errors reported." in sync_mon._detail_text

    # Sync poll_job raising JobFailedError with batch_id fallback from entry.job_id
    assert await sync_mon.resolve_job_result("B-NO-ATTR-ID") is True
    err_entry = sync_mon._entries_for_study("STUDY-SYNC")["B-NO-ATTR-ID"]
    assert err_entry.result_resolved is True
    assert err_entry.record_errors is not None
    assert err_entry.warning is not None
    assert "123-45-6789" not in err_entry.warning

    # Sync poll_job raising unexpected RuntimeError redacts secrets and PHI into result_error/warning
    assert await sync_mon.resolve_job_result("B-BOOM") is True
    boom_entry = sync_mon._entries_for_study("STUDY-SYNC")["B-BOOM"]
    assert boom_entry.result_resolved is True
    assert isinstance(boom_entry.last_job, JobStatus)
    assert boom_entry.last_job.result_error is not None
    assert "sk-transport-secret" not in boom_entry.last_job.result_error
    assert "bob@example.com" not in boom_entry.last_job.result_error

    # 3. Fallback jobs.fetch_result (async and sync) when poll_job is absent, plus off-study resolution
    class _AsyncJobsEndpoint:
        def __init__(self) -> None:
            self.urls: list[str] = []

        async def fetch_result(self, url: str) -> list[dict[str, Any]]:
            self.urls.append(url)
            return [{"recordId": 10, "subjectKey": "SUBJ-10", "status": "SUCCESS"}]

    class _AsyncFetchFacade:
        def __init__(self) -> None:
            self.jobs = _AsyncJobsEndpoint()

        async def get_job(self, study_key: str, batch_id: str) -> JobStatus:
            return JobStatus(
                batch_id=batch_id,
                state=JobState.COMPLETED,
                result_url=f"https://edc.example.test/{study_key}/{batch_id}/results",
            )

    async_fetch_facade = _AsyncFetchFacade()
    async_fetch_mon = JobMonitor(async_fetch_facade)
    async_fetch_mon.current_study_key = "STUDY-AFETCH"
    async_fetch_mon.track_jobs(["B-AFETCH"], refresh=False)
    await async_fetch_mon.refresh_jobs()
    assert await async_fetch_mon.resolve_job_result("B-AFETCH") is True
    assert len(async_fetch_facade.jobs.urls) == 1

    class _SyncJobsEndpoint:
        def __init__(self) -> None:
            self.urls: list[str] = []

        def fetch_result(self, url: str) -> list[dict[str, Any]]:
            self.urls.append(url)
            return [
                {
                    "subjectKey": "SUBJ-SFETCH",
                    "formKey": "F_VS",
                    "status": "REJECTED",
                    "variableErrors": [{"variable": "V_HR", "message": "Too high"}],
                }
            ]

    class _SyncFetchOnlyFacade:
        def __init__(self) -> None:
            self.jobs = _SyncJobsEndpoint()

        def get_job(self, study_key: str, batch_id: str) -> JobStatus:
            return JobStatus(
                batch_id=batch_id,
                state=JobState.COMPLETED,
                result_url=f"https://edc.example.test/{study_key}/{batch_id}/results",
            )

    sync_fetch_facade = _SyncFetchOnlyFacade()
    sync_fetch_mon = JobMonitor(sync_fetch_facade)
    sync_fetch_mon.current_study_key = "STUDY-SFETCH"
    sync_fetch_mon.track_jobs(["B-SFETCH"], refresh=False)
    await sync_fetch_mon.refresh_jobs()
    sync_fetch_mon.current_study_key = "OTHER-ACTIVE-STUDY"
    assert await sync_fetch_mon.resolve_job_result("B-SFETCH", study_key="STUDY-SFETCH") is True
    sfetch_entry = sync_fetch_mon._entries_for_study("STUDY-SFETCH")["B-SFETCH"]
    assert sfetch_entry.result_resolved is True
    assert sfetch_entry.record_errors is not None
    assert len(sync_fetch_facade.jobs.urls) == 1


@pytest.mark.asyncio
async def test_tui_job_monitor_created_lifecycle_and_study_scoped_phi_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC 1 & AC 5: JobMonitor tracks CREATED jobs as active and masks study-scoped PHI during resolve_job_result."""
    from imednet.models.study_config import StudyConfiguration

    study_cfg = StudyConfiguration(
        study_key="STUDY-TUI-PHI",
        phi_fields=["CUSTOM_PATIENT_TAG"],
    )
    monkeypatch.setattr(
        "imednet.integrations.enrichment.resolve_study_configuration",
        lambda sk: study_cfg if sk == "STUDY-TUI-PHI" else None,
    )

    class _CreatedToCompletedJobs:
        def fetch_result(self, _url: str) -> dict[str, Any]:
            return {
                "items": [
                    {
                        "recordId": 901,
                        "subjectKey": "SUBJ-901",
                        "status": "REJECTED",
                        "CUSTOM_PATIENT_TAG": "RAW-TUI-TAG-SECRET",
                        "variableErrors": [
                            {
                                "variable": "CUSTOM_PATIENT_TAG",
                                "value": "RAW-TUI-INDIRECT-TAG",
                                "message": "Invalid tag format",
                            }
                        ],
                    }
                ]
            }

    class _CreatedLifecycleFacade:
        def __init__(self) -> None:
            self.jobs = _CreatedToCompletedJobs()
            self._step = 0

        def get_job(self, study_key: str, batch_id: str) -> JobStatus:
            self._step += 1
            if self._step == 1:
                return JobStatus(batch_id=batch_id, study_key=study_key, state="created")
            if self._step == 2:
                return JobStatus(
                    batch_id=batch_id, study_key=study_key, state=JobState.PROCESSING, progress=50
                )
            return JobStatus(
                batch_id=batch_id,
                study_key=study_key,
                state=JobState.COMPLETED,
                progress=100,
                result_url=f"https://edc.example.test/{study_key}/{batch_id}/results",
            )

    mon = JobMonitor(_CreatedLifecycleFacade())
    mon.current_study_key = "STUDY-TUI-PHI"
    mon.track_jobs(["B-CREATED-PHI"], refresh=False)

    # Step 1: CREATED state is active, not terminal
    await mon.refresh_jobs()
    entry = mon._entries_for_study("STUDY-TUI-PHI")["B-CREATED-PHI"]
    assert entry.last_state is JobState.CREATED
    assert entry.is_terminal is False

    # Step 2: CREATED -> PROCESSING
    await mon.refresh_jobs()
    assert entry.last_state is JobState.PROCESSING
    assert entry.is_terminal is False

    # Step 3: PROCESSING -> COMPLETED
    await mon.refresh_jobs()
    assert entry.last_state is JobState.COMPLETED
    assert entry.is_terminal is True

    # On-demand resultUrl resolution applies study SensitivityRegistry
    assert await mon.resolve_job_result("B-CREATED-PHI") is True
    assert entry.result_resolved is True
    assert entry.record_errors is not None
    assert len(entry.record_errors) == 1
    assert entry.record_errors[0]["CUSTOM_PATIENT_TAG"] == "***MASKED***"
    assert entry.record_errors[0]["variableErrors"][0]["value"] == "***MASKED***"
    assert entry.record_errors[0]["subjectKey"] == "SUBJ-901"
    assert entry.warning is not None
    assert "RAW-TUI-TAG-SECRET" not in entry.warning
    assert "RAW-TUI-INDIRECT-TAG" not in entry.warning

    assert mon.toggle_job_detail("B-CREATED-PHI") is True
    assert "RAW-TUI-TAG-SECRET" not in mon._detail_text
    assert "RAW-TUI-INDIRECT-TAG" not in mon._detail_text
    assert "SUBJ-901" in mon._detail_text


def _wcag_contrast_ratio(fg_rgb: tuple[int, int, int], bg_rgb: tuple[int, int, int]) -> float:
    """Compute WCAG 2.2 relative luminance contrast ratio between two sRGB triplets."""

    def _rel_luminance(rgb: tuple[int, int, int]) -> float:
        channels: list[float] = []
        for component in rgb:
            norm = component / 255.0
            channels.append(norm / 12.92 if norm <= 0.03928 else ((norm + 0.055) / 1.055) ** 2.4)
        return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]

    lum_fg = _rel_luminance(fg_rgb)
    lum_bg = _rel_luminance(bg_rgb)
    lighter, darker = max(lum_fg, lum_bg), min(lum_fg, lum_bg)
    return (lighter + 0.05) / (darker + 0.05)


@pytest.mark.asyncio
async def test_high_contrast_focus_cues_chrome_and_theme_aware_job_palettes() -> None:
    """Verify >=7:1 high-contrast focus/chrome, >=3:1 primary border, and >=4.5:1 Job palettes."""
    from rich.style import Style
    from textual.color import Color
    from textual.widgets import Footer, Header, ListItem, TabbedContent
    from textual.widgets._footer import FooterKey
    from textual.widgets._header import HeaderTitle
    from textual.widgets._tabbed_content import ContentTab
    from textual.widgets._tabs import Underline

    from imednet_tui.app import JobTable

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    sdk.get_studies = AsyncMock(
        return_value=[MagicMock(study_key="STUDY-HC-01", study_name="Oncology Phase III")]
    )
    sdk.get_sites = AsyncMock(
        return_value=[MagicMock(site_id="SITE-101", site_name="Boston Medical")]
    )
    sdk.get_subjects = AsyncMock(return_value=[])

    jobs_by_id = {
        "B-OK": JobStatus(batch_id="B-OK", state=JobState.COMPLETED, progress=100),
        "B-RUN": JobStatus(batch_id="B-RUN", state=JobState.RUNNING, progress=40),
        "B-FAIL": JobStatus(batch_id="B-FAIL", state=JobState.FAILED, progress=0),
    }
    sdk.get_job = AsyncMock(side_effect=lambda _sk, bid: jobs_by_id[bid])

    app = ImednetTuiApp(
        sdk,
        high_contrast=True,
        study_key="STUDY-HC-01",
        batch_ids=["B-OK", "B-RUN", "B-FAIL"],
    )
    async with app.run_test(size=(120, 40)) as pilot:
        await _settle(pilot)
        assert isinstance(app.screen, DashboardScreen)
        dashboard = app.screen
        study_list = dashboard.query_one(StudyList)
        study_list.focus()
        await pilot.pause()

        # 1. High-contrast focus highlight on ListView > ListItem.-highlight >= 7:1
        highlighted_item = study_list.query_one("ListItem.-highlight", ListItem)
        assert highlighted_item.styles.background == Color(255, 255, 255)
        assert highlighted_item.styles.color == Color(0, 0, 0)
        assert (
            _wcag_contrast_ratio(
                highlighted_item.styles.color.rgb, highlighted_item.styles.background.rgb
            )
            >= 7.0
        )

        # 2. High-contrast active ContentTab, Underline bar, Header, and Footer >= 7:1
        active_tab = dashboard.query_one("ContentTab.-active", ContentTab)
        assert (
            _wcag_contrast_ratio(active_tab.styles.color.rgb, active_tab.styles.background.rgb)
            >= 7.0
        )
        underline = dashboard.query_one(Underline)
        underline_bar = underline.get_component_styles("underline--bar")
        assert _wcag_contrast_ratio(underline_bar.color.rgb, underline_bar.background.rgb) >= 7.0

        header = dashboard.query_one(Header)
        header_title = dashboard.query_one(HeaderTitle)
        assert _wcag_contrast_ratio(header.styles.color.rgb, header.styles.background.rgb) >= 7.0
        assert (
            _wcag_contrast_ratio(header_title.styles.color.rgb, header_title.styles.background.rgb)
            >= 7.0
        )

        footer = dashboard.query_one(Footer)
        assert _wcag_contrast_ratio(footer.styles.color.rgb, footer.styles.background.rgb) >= 7.0
        footer_keys = list(dashboard.query(FooterKey))
        assert footer_keys
        for fk in footer_keys:
            key_style = fk.get_component_styles("footer-key--key")
            desc_style = fk.get_component_styles("footer-key--description")
            assert _wcag_contrast_ratio(key_style.color.rgb, key_style.background.rgb) >= 7.0
            assert _wcag_contrast_ratio(desc_style.color.rgb, desc_style.background.rgb) >= 7.0

        # 3. High-contrast Job status colors >= 7.0:1 on #000000 panel background
        job_table = dashboard.query_one("#job_table", JobTable)
        for row_idx in range(3):
            parsed = Style.parse(str(job_table.get_row_at(row_idx)[1].style))
            assert parsed.color is not None and parsed.color.triplet is not None
            fg_rgb = tuple(parsed.color.triplet)
            assert _wcag_contrast_ratio(fg_rgb, (0, 0, 0)) >= 7.0

        # 4. Disable high-contrast ('h') -> dark mode >= 4.5:1 & #bottom-pane border >= 3.0:1
        await pilot.press("h")
        await _settle(pilot)
        assert "high-contrast" not in dashboard.classes

        bottom_pane = dashboard.query_one("#bottom-pane", TabbedContent)
        dark_surface = Color.parse(app.current_theme.to_color_system().generate()["surface"])
        dark_border = bottom_pane.styles.border.top[1]
        assert _wcag_contrast_ratio(dark_border.rgb, dark_surface.rgb) >= 3.0

        dark_styles = [str(job_table.get_row_at(i)[1].style) for i in range(3)]
        for style_str in dark_styles:
            fg = Color.parse(style_str)
            assert _wcag_contrast_ratio(fg.rgb, dark_surface.rgb) >= 4.5

        # 5. Toggle to light mode ('d') -> Job status cells re-render with >= 4.5:1 contrast
        await pilot.press("d")
        await _settle(pilot)
        assert app.current_theme.dark is False

        light_surface = Color.parse(app.current_theme.to_color_system().generate()["surface"])
        light_border = bottom_pane.styles.border.top[1]
        assert _wcag_contrast_ratio(light_border.rgb, light_surface.rgb) >= 3.0

        light_styles = [str(job_table.get_row_at(i)[1].style) for i in range(3)]
        assert light_styles != dark_styles
        for style_str in light_styles:
            fg = Color.parse(style_str)
            assert _wcag_contrast_ratio(fg.rgb, light_surface.rgb) >= 4.5


@pytest.mark.asyncio
@pytest.mark.parametrize("viewport", [(80, 24), (100, 30), (120, 40)])
async def test_study_key_legibility_site_filter_markers_and_footer_gating_across_viewports(
    viewport: tuple[int, int],
) -> None:
    """Assert unclipped Study keys, marked Site filters preserving truncation subtitle, and 80-col Footer gating."""
    from textual.widgets import Footer, Input, Label, TabbedContent
    from textual.widgets._footer import FooterKey

    from imednet_tui.app import DEFAULT_FETCH_LIMIT, JobTable

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    study_label = "Cardiology Trial (CARDIO-2026-01)"
    sdk.get_studies = AsyncMock(
        return_value=[MagicMock(study_key="CARDIO-2026-01", study_name="Cardiology Trial")]
    )
    sdk.get_sites = AsyncMock(
        return_value=[MagicMock(site_id="SITE-404", site_name="North Clinic")]
    )

    # Return > DEFAULT_FETCH_LIMIT subjects so truncation subtitle is active
    many_subjects = [
        MagicMock(
            subject_id=f"SUBJ-{i:03d}",
            site_id="SITE-404",
            subject_status="Enrolled",
            date_created="2026-04-01T08:00:00Z",
        )
        for i in range(DEFAULT_FETCH_LIMIT + 3)
    ]

    async def _get_subjects(_study_key: str, **filters: Any) -> list[Any]:
        limit = filters.get("limit")
        return many_subjects[:limit] if limit is not None else list(many_subjects)

    sdk.get_subjects = AsyncMock(side_effect=_get_subjects)
    sdk.get_job = AsyncMock(
        return_value=JobStatus(batch_id="BATCH-FT-1", state=JobState.COMPLETED, progress=100)
    )

    app = ImednetTuiApp(sdk)
    async with app.run_test(size=viewport) as pilot:
        await _settle(pilot)
        assert isinstance(app.screen, DashboardScreen)
        dashboard = app.screen

        # 1. Study key is unclipped in #studies-box across 80x24, 100x30, and 120x40
        studies_box = dashboard.query_one("#studies-box", Container)
        study_list = dashboard.query_one(StudyList)
        first_label = study_list.children[0].query_one(Label)
        assert str(first_label.render()) == study_label
        assert studies_box.content_region.width >= len(study_label)

        # 2. Inactive load_all and handle_escape are gated out before truncation/filter/detail
        assert app.check_action("load_all", ()) is False
        assert app.check_action("handle_escape", ()) is False

        footer = dashboard.query_one(Footer)
        visible_footer_keys = [fk for fk in footer.query(FooterKey) if fk.display]
        total_footer_width = sum(fk.region.width for fk in visible_footer_keys)
        assert total_footer_width <= viewport[0]

        # 3. Focusing #batch_id_input enables handle_escape
        batch_input = dashboard.query_one("#batch_id_input", Input)
        batch_input.focus()
        await pilot.pause()
        assert app.check_action("handle_escape", ()) is True
        assert app.check_action("quit", ()) is False

        # Escape exits batch input back to job_table
        await pilot.press("escape")
        await pilot.pause()
        assert app.check_action("handle_escape", ()) is False

        # 4. Select Study -> subjects are truncated -> load_all becomes active
        study_list.post_message(StudyList.StudySelected("CARDIO-2026-01", "Cardiology Trial"))
        await _settle(pilot)
        assert app.check_action("load_all", ()) is True

        sites_box = dashboard.query_one("#sites-box", Container)
        subjects_box = dashboard.query_one("#subjects-box", Container)
        assert "First 100 shown" in str(subjects_box.border_subtitle)

        # 5. Select Site -> #sites-box & #subjects-box mark active filter, preserving border_subtitle
        site_list = dashboard.query_one(SiteList)
        site_list.post_message(SiteList.SiteSelected("SITE-404", "North Clinic"))
        await _settle(pilot)

        assert "SITE-404" in str(sites_box.border_title)
        assert "filter-active" in sites_box.classes
        assert "SITE-404" in str(subjects_box.border_title)
        assert "North Clinic" in str(subjects_box.border_title)
        assert "filter-active" in subjects_box.classes
        assert "First 100 shown" in str(subjects_box.border_subtitle)
        assert app.check_action("handle_escape", ()) is True

        # Even with all 6 bindings active, Footer keys stay within viewport width
        active_footer_keys = [fk for fk in footer.query(FooterKey) if fk.display]
        assert sum(fk.region.width for fk in active_footer_keys) <= viewport[0]

        # 6. Clear Site filter via Escape -> markers reset and handle_escape deactivates
        await pilot.press("escape")
        await _settle(pilot)
        assert sites_box.border_title == "Sites"
        assert subjects_box.border_title == "Subjects"
        assert "filter-active" not in sites_box.classes
        assert "filter-active" not in subjects_box.classes
        assert app.check_action("handle_escape", ()) is False

        # 7. Opening JobDetailPanel on Jobs tab enables handle_escape; switching to Logs disables it
        job_monitor = dashboard.query_one(JobMonitor)
        job_monitor.track_job("BATCH-FT-1")
        await _settle(pilot)
        job_table = dashboard.query_one("#job_table", JobTable)
        job_table.focus()
        await pilot.press("enter")
        await pilot.pause()
        assert app.check_action("handle_escape", ()) is True

        bottom_pane = dashboard.query_one("#bottom-pane", TabbedContent)
        bottom_pane.active = "logs-tab"
        await pilot.pause()
        assert app.check_action("handle_escape", ()) is False


@pytest.mark.asyncio
async def test_tui_app_panes_mask_default_and_study_phi_and_honor_no_mask_phi(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Headless ImednetTuiApp masks StudyList, SiteList, and SubjectTable PHI by default and honors mask_phi=False."""
    from types import SimpleNamespace

    from textual.widgets import Label, ListItem

    from imednet.models.study_config import StudyConfiguration

    study_cfg = StudyConfiguration(
        study_key="STUDY-PHI-1",
        phi_fields=["study_name", "site_name", "subject_status"],
    )
    monkeypatch.setattr(
        "imednet_tui.app.resolve_study_configuration",
        lambda sk: study_cfg if sk == "STUDY-PHI-1" else None,
    )
    monkeypatch.setattr(
        "imednet.cli.utils.export.resolve_study_configuration",
        lambda sk: study_cfg if sk == "STUDY-PHI-1" else None,
    )

    class _PhiPanesFacade:
        def get_studies(self, **_kw: Any) -> list[Any]:
            return [
                SimpleNamespace(
                    study_key="STUDY-PHI-1",
                    study_name="Confidential Oncology Trial",
                ),
                SimpleNamespace(
                    study_key="STUDY-DEF-2",
                    study_name="Default Trial email=lead@clinic.example",
                ),
            ]

        def get_sites(self, study_key: str, **_kw: Any) -> list[Any]:
            if study_key == "STUDY-PHI-1":
                return [SimpleNamespace(site_id=101, site_name="Secret Clinic Alpha")]
            return [SimpleNamespace(site_id=202, site_name="Clinic ssn=123-45-6789")]

        def get_subjects(self, study_key: str, **_kw: Any) -> list[Any]:
            return [
                SimpleNamespace(
                    subject_id=501,
                    subject_key="SUBJ-501",
                    site_id=101,
                    subject_status="SENSITIVE-COHORT-X",
                    date_created="2026-01-01",
                )
            ]

        def get_job(self, study_key: str, batch_id: str) -> JobStatus:
            return JobStatus(
                batch_id=batch_id,
                study_key=study_key,
                state=JobState.COMPLETED,
                progress=100,
            )

    def _list_labels(widget: Any) -> list[str]:
        return [
            str(item.query_one(Label).render())
            for item in widget.children
            if isinstance(item, ListItem)
        ]

    # 1. Default mask_phi=True masks Study-configured and default inline PHI across all panes
    masked_app = ImednetTuiApp(_PhiPanesFacade(), study_key="STUDY-PHI-1")
    async with masked_app.run_test() as pilot:
        await pilot.pause(0.15)
        dash = masked_app._get_dashboard()
        assert dash is not None
        study_labels = _list_labels(dash.query_one(StudyList))
        assert any("***MASKED*** (STUDY-PHI-1)" in lbl for lbl in study_labels)
        assert all("Confidential Oncology Trial" not in lbl for lbl in study_labels)
        assert all("lead@clinic.example" not in lbl for lbl in study_labels)

        site_labels = _list_labels(dash.query_one(SiteList))
        assert any("***MASKED*** (101)" in lbl for lbl in site_labels)
        assert all("Secret Clinic Alpha" not in lbl for lbl in site_labels)

        subject_table = dash.query_one(SubjectTable)
        assert subject_table.row_count == 1
        row_cells = [str(cell) for cell in subject_table.get_row_at(0)]
        assert row_cells[2] == "***MASKED***"
        assert "SENSITIVE-COHORT-X" not in " ".join(row_cells)

    # 2. mask_phi=False restores raw PHI values while keeping credential redaction active
    unmasked_app = ImednetTuiApp(_PhiPanesFacade(), study_key="STUDY-PHI-1", mask_phi=False)
    async with unmasked_app.run_test() as pilot:
        await pilot.pause(0.15)
        dash = unmasked_app._get_dashboard()
        assert dash is not None
        study_labels = _list_labels(dash.query_one(StudyList))
        assert any("Confidential Oncology Trial (STUDY-PHI-1)" in lbl for lbl in study_labels)
        assert any("lead@clinic.example" in lbl for lbl in study_labels)

        site_labels = _list_labels(dash.query_one(SiteList))
        assert any("Secret Clinic Alpha (101)" in lbl for lbl in site_labels)

        subject_table = dash.query_one(SubjectTable)
        assert subject_table.row_count == 1
        row_cells = [str(cell) for cell in subject_table.get_row_at(0)]
        assert row_cells[2] == "SENSITIVE-COHORT-X"

        # Credential redaction remains active in LogViewer / active_phi_registry under --no-mask-phi
        from imednet.utils.security import sanitize_diagnostic_text

        reg = dash.active_phi_registry()
        sanitized = sanitize_diagnostic_text(
            "email=lead@clinic.example token=tok-tui-secret",  # pragma: allowlist secret
            registry=reg,
        )
        assert "lead@clinic.example" in sanitized
        assert "tok-tui-secret" not in sanitized  # pragma: allowlist secret


@pytest.mark.asyncio
async def test_tui_selected_site_id_masked_in_chrome_and_logs_and_honors_no_mask_phi(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Selected site_id is masked in container chrome and LogViewer while preserving raw SDK filtering."""
    from types import SimpleNamespace

    from textual.widgets import Label, ListItem

    from imednet.models.study_config import StudyConfiguration

    active_phi_fields: list[str] = ["site_id"]

    def _resolve_cfg(study_key: str) -> StudyConfiguration | None:
        if study_key == "STUDY-SITE-PHI":
            return StudyConfiguration(
                study_key="STUDY-SITE-PHI", phi_fields=list(active_phi_fields)
            )
        return None

    monkeypatch.setattr("imednet_tui.app.resolve_study_configuration", _resolve_cfg)
    monkeypatch.setattr("imednet.cli.utils.export.resolve_study_configuration", _resolve_cfg)

    subject_calls: list[tuple[str, str | None]] = []

    class _SitePhiFacade:
        def get_studies(self, **_kw: Any) -> list[Any]:
            return [SimpleNamespace(study_key="STUDY-SITE-PHI", study_name="Site PHI Study")]

        def get_sites(self, _study_key: str, **_kw: Any) -> list[Any]:
            return [SimpleNamespace(site_id="SITE-PHI-901", site_name="Clinic Alpha")]

        def get_subjects(self, study_key: str, **filters: Any) -> list[Any]:
            subject_calls.append((study_key, filters.get("site_id")))
            return [
                SimpleNamespace(
                    subject_id=701,
                    subject_key="SUBJ-701",
                    site_id="SITE-PHI-901",
                    site_name="Clinic Alpha",
                    subject_status="Enrolled",
                    date_created="2026-01-01",
                )
            ]

        def get_job(self, study_key: str, batch_id: str) -> JobStatus:
            return JobStatus(
                batch_id=batch_id,
                study_key=study_key,
                state=JobState.COMPLETED,
                progress=100,
            )

    def _site_labels(widget: SiteList) -> list[str]:
        return [
            str(item.query_one(Label).render())
            for item in widget.children
            if isinstance(item, ListItem)
        ]

    # 1. Default mask_phi=True masks site_id across all 5 chrome & LogViewer surfaces
    masked_app = ImednetTuiApp(_SitePhiFacade(), study_key="STUDY-SITE-PHI")
    async with masked_app.run_test(size=(120, 40)) as pilot:
        await _settle(pilot)
        dash = masked_app._get_dashboard()
        assert dash is not None
        site_list = dash.query_one(SiteList)
        sites_box = dash.query_one("#sites-box", Container)
        subjects_box = dash.query_one("#subjects-box", Container)

        assert _site_labels(site_list) == ["Clinic Alpha (***MASKED***)"]

        # Select site via SiteList UI interaction
        site_list.focus()
        await pilot.press("enter")
        await _settle(pilot)

        assert dash.selected_site_id == "SITE-PHI-901"
        assert ("STUDY-SITE-PHI", "SITE-PHI-901") in subject_calls
        assert _site_labels(site_list) == ["[Filter] Clinic Alpha (***MASKED***)"]
        assert str(sites_box.border_title) == "Sites [****MASKED***]"
        assert str(subjects_box.border_title) == "Subjects [Site: Clinic Alpha (***MASKED***)]"
        assert "Site filter: ***MASKED*** (Esc to clear)" in str(subjects_box.border_subtitle)
        assert "SITE-PHI-901" not in str(sites_box.border_title)
        assert "SITE-PHI-901" not in str(subjects_box.border_title)
        assert "SITE-PHI-901" not in str(subjects_box.border_subtitle)

        log_text = "\n".join(str(line) for line in dash.log_viewer.lines)
        assert "Selected Site: Clinic Alpha (ID: ***MASKED***)" in log_text
        assert "SITE-PHI-901" not in log_text

        # Clear site filter via Escape -> cleared log entry also masks site_id
        await pilot.press("escape")
        await _settle(pilot)
        assert dash.selected_site_id is None
        assert str(sites_box.border_title) == "Sites"
        assert str(subjects_box.border_title) == "Subjects"
        log_text = "\n".join(str(line) for line in dash.log_viewer.lines)
        assert "Cleared Site Filter (ID: ***MASKED***)" in log_text
        assert "SITE-PHI-901" not in log_text

        # Direct two-argument SiteSelected dispatch still masks site_id via active_phi_registry()
        site_list.post_message(SiteList.SiteSelected("SITE-PHI-902", "Clinic Beta"))
        await _settle(pilot)
        assert dash.selected_site_id == "SITE-PHI-902"
        assert ("STUDY-SITE-PHI", "SITE-PHI-902") in subject_calls
        assert str(sites_box.border_title) == "Sites [****MASKED***]"
        assert str(subjects_box.border_title) == "Subjects [Site: Clinic Beta (***MASKED***)]"
        assert "SITE-PHI-902" not in str(subjects_box.border_subtitle)
        log_text = "\n".join(str(line) for line in dash.log_viewer.lines)
        assert "Selected Site: Clinic Beta (ID: ***MASKED***)" in log_text
        assert "SITE-PHI-902" not in log_text

        # Clear filter, then enable both site_name and site_id masking -> badge collapses
        await pilot.press("escape")
        await _settle(pilot)
        active_phi_fields[:] = ["site_id", "site_name"]
        masked_app.action_refresh_data()
        await _settle(pilot)

        site_list.focus()
        await pilot.press("enter")
        await _settle(pilot)
        assert str(subjects_box.border_title) == "Subjects [Site: ***MASKED***]"

        # Removing site_id from phi_fields + refresh updates chrome on active filter
        active_phi_fields[:] = []
        masked_app.action_refresh_data()
        await _settle(pilot)
        assert "SITE-PHI-901" in str(sites_box.border_title)
        assert "SITE-PHI-901" in str(subjects_box.border_title)
        assert "SITE-PHI-901" in str(subjects_box.border_subtitle)

    # 2. mask_phi=False shows raw site_id in chrome and logs
    active_phi_fields[:] = ["site_id"]
    unmasked_app = ImednetTuiApp(_SitePhiFacade(), study_key="STUDY-SITE-PHI", mask_phi=False)
    async with unmasked_app.run_test(size=(120, 40)) as pilot:
        await _settle(pilot)
        dash = unmasked_app._get_dashboard()
        assert dash is not None
        site_list = dash.query_one(SiteList)
        sites_box = dash.query_one("#sites-box", Container)
        subjects_box = dash.query_one("#subjects-box", Container)

        site_list.focus()
        await pilot.press("enter")
        await _settle(pilot)

        assert str(sites_box.border_title) == "Sites [*SITE-PHI-901]"
        assert str(subjects_box.border_title) == "Subjects [Site: Clinic Alpha (SITE-PHI-901)]"
        assert "Site filter: SITE-PHI-901 (Esc to clear)" in str(subjects_box.border_subtitle)
        log_text = "\n".join(str(line) for line in dash.log_viewer.lines)
        assert "Selected Site: Clinic Alpha (ID: SITE-PHI-901)" in log_text

        await pilot.press("escape")
        await _settle(pilot)
        log_text = "\n".join(str(line) for line in dash.log_viewer.lines)
        assert "Cleared Site Filter (ID: SITE-PHI-901)" in log_text


@pytest.mark.asyncio
async def test_default_startup_unselected_vs_loading_vs_empty_states_at_80x24() -> None:
    """Default startup without --study shows distinct unselected, loading, and empty states at 80x24."""
    sites_gate = asyncio.Event()
    subjects_gate = asyncio.Event()

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    sdk.get_studies = AsyncMock(
        return_value=[MagicMock(study_key="EMPTY-STUDY", study_name="Empty Study")]
    )

    async def _gated_sites(study_key: str, **filters: Any) -> list[Any]:
        await sites_gate.wait()
        return []

    async def _gated_subjects(study_key: str, **filters: Any) -> list[Any]:
        await subjects_gate.wait()
        return []

    sdk.get_sites = AsyncMock(side_effect=_gated_sites)
    sdk.get_subjects = AsyncMock(side_effect=_gated_subjects)

    app = ImednetTuiApp(sdk)
    async with app.run_test(size=(80, 24)) as pilot:
        await _settle(pilot)
        assert isinstance(app.screen, DashboardScreen)
        dashboard = app.screen
        study_list = dashboard.query_one(StudyList)
        site_list = dashboard.query_one(SiteList)
        subject_table = dashboard.query_one(SubjectTable)

        # Unselected state on launch without --study
        assert study_list.pane_state == "ready"
        assert study_list.index == 0
        assert dashboard.selected_study_key is None
        assert site_list.pane_state == "unselected"
        assert subject_table.pane_state == "unselected"

        studies_ph = dashboard.query_one("#studies-placeholder", Static)
        sites_ph = dashboard.query_one("#sites-placeholder", Static)
        subjects_ph = dashboard.query_one("#subjects-placeholder", Static)
        assert "visible" not in studies_ph.classes
        assert "visible" in sites_ph.classes
        assert "visible" in subjects_ph.classes
        assert (
            str(sites_ph.render()) == "Press Enter or Space on a Study to load Sites and Subjects"
        )
        assert (
            str(subjects_ph.render())
            == "Press Enter or Space on a Study to load Sites and Subjects"
        )

        # Activate zero-item Study -> enters loading state before gates release
        study_list.post_message(StudyList.StudySelected("EMPTY-STUDY", "Empty Study"))
        await pilot.pause()
        assert site_list.pane_state == "loading"
        assert subject_table.pane_state == "loading"
        assert "Loading Sites..." in str(sites_ph.render())
        assert "Loading Subjects..." in str(subjects_ph.render())

        # Release gates -> transitions to empty state distinct from unselected guidance
        sites_gate.set()
        subjects_gate.set()
        await _settle(pilot)

        assert site_list.pane_state == "empty"
        assert subject_table.pane_state == "empty"
        assert "visible" in sites_ph.classes
        assert "visible" in subjects_ph.classes
        assert str(sites_ph.render()) == "No Sites found for this Study."
        assert str(subjects_ph.render()) == "No Subjects found matching the criteria."
        assert (
            str(sites_ph.render()) != "Press Enter or Space on a Study to load Sites and Subjects"
        )
        assert (
            str(subjects_ph.render())
            != "Press Enter or Space on a Study to load Sites and Subjects"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "error_cls"),
    [
        (401, "UnauthorizedError"),
        (404, "NotFoundError"),
        (500, "ServerError"),
    ],
)
async def test_api_errors_persist_inline_and_log_after_5_5s_and_clear_on_retry_at_80x24(
    status_code: int,
    error_cls: str,
) -> None:
    """401/404/500 errors keep inline retry banners and sanitized LogViewer lines after 5.5s, and 'r' clears them."""
    from imednet.errors.api import NotFoundError as CoreNotFoundError
    from imednet.errors.api import ServerError, UnauthorizedError

    err_map = {
        "UnauthorizedError": UnauthorizedError,
        "NotFoundError": CoreNotFoundError,
        "ServerError": ServerError,
    }
    exc_type = err_map[error_cls]
    secret_token = "tok_live_SECRET_REDACT_999"  # pragma: allowlist secret
    err_instance = exc_type(
        f"HTTP {status_code} failure api_key={secret_token}",
        status_code=status_code,
    )

    should_fail = True

    async def _get_studies(**filters: Any) -> list[Any]:
        if should_fail:
            raise err_instance
        return [MagicMock(study_key="ST-RECOVER", study_name="Recovered Study")]

    async def _get_sites(study_key: str, **filters: Any) -> list[Any]:
        if should_fail:
            raise err_instance
        return [MagicMock(site_id="101", site_name="Recovered Site")]

    async def _get_subjects(study_key: str, **filters: Any) -> list[Any]:
        if should_fail:
            raise err_instance
        return [
            Subject(
                subject_id=201,
                subject_key="SUB-REC-1",
                site_id=101,
                site_name="Recovered Site",
                subject_status="Enrolled",
            )
        ]

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    sdk.get_studies = AsyncMock(side_effect=_get_studies)
    sdk.get_sites = AsyncMock(side_effect=_get_sites)
    sdk.get_subjects = AsyncMock(side_effect=_get_subjects)

    app = ImednetTuiApp(sdk, study_key="ST-RECOVER")
    async with app.run_test(size=(80, 24)) as pilot:
        await _settle(pilot)
        assert isinstance(app.screen, DashboardScreen)
        dashboard = app.screen

        # Wait 5.5s so Textual's 5-second toast expires; inline notices and LogViewer must persist
        await asyncio.sleep(5.5)
        await pilot.pause()

        study_list = dashboard.query_one(StudyList)
        site_list = dashboard.query_one(SiteList)
        subject_table = dashboard.query_one(SubjectTable)
        job_monitor = dashboard.query_one(JobMonitor)

        assert study_list.pane_state == "error"
        assert site_list.pane_state == "error"
        assert subject_table.pane_state == "error"

        studies_ph = dashboard.query_one("#studies-placeholder", Static)
        sites_ph = dashboard.query_one("#sites-placeholder", Static)
        subjects_ph = dashboard.query_one("#subjects-placeholder", Static)
        for ph in (studies_ph, sites_ph, subjects_ph):
            assert "visible" in ph.classes
            assert "error" in ph.classes
            rendered = str(ph.render())
            assert "Press 'r' to retry" in rendered
            assert secret_token not in rendered

        log_text = "\n".join(str(line) for line in dashboard.log_viewer.lines)
        assert "Error loading Studies:" in log_text
        assert "Error loading Sites for Study 'ST-RECOVER':" in log_text
        assert "Error loading Subjects for Study 'ST-RECOVER':" in log_text
        assert secret_token not in log_text

        job_notice = str(dashboard.query_one("#job_monitor_notice", Static).render())
        if status_code == 404:
            assert "was not found (missing)" in job_notice
            assert "ST-RECOVER" in job_notice

        # Recover on retry ('r') via action_refresh_data
        should_fail = False
        await pilot.press("r")
        await _settle(pilot)

        assert study_list.pane_state == "ready"
        assert site_list.pane_state == "ready"
        assert subject_table.pane_state == "ready"
        for ph in (studies_ph, sites_ph, subjects_ph):
            assert "visible" not in ph.classes
            assert "error" not in ph.classes
        assert "was not found (missing)" not in str(job_monitor.render())


@pytest.mark.asyncio
async def test_site_filter_badges_persist_on_cursor_move_and_clear_on_escape_at_80x24() -> None:
    """Selecting Site 101 and moving cursor to Site 102 keeps filter badges visible until Escape clears them."""
    from textual.widgets import Label

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    sdk.get_studies = AsyncMock(
        return_value=[MagicMock(study_key="ST-FILTER", study_name="Filter Study")]
    )
    sdk.get_sites = AsyncMock(
        return_value=[
            MagicMock(site_id="101", site_name="North Site"),
            MagicMock(site_id="102", site_name="South Site"),
        ]
    )

    all_subjects = [
        Subject(
            subject_id=1,
            subject_key="SUB-101",
            site_id=101,
            site_name="North Site",
            subject_status="Enrolled",
        ),
        Subject(
            subject_id=2,
            subject_key="SUB-102",
            site_id=102,
            site_name="South Site",
            subject_status="Screened",
        ),
    ]

    async def _get_subjects(study_key: str, **filters: Any) -> list[Any]:
        site_id = filters.get("site_id")
        if site_id is not None:
            return [s for s in all_subjects if str(s.site_id) == str(site_id)]
        return list(all_subjects)

    sdk.get_subjects = AsyncMock(side_effect=_get_subjects)

    app = ImednetTuiApp(sdk, study_key="ST-FILTER")
    async with app.run_test(size=(80, 24)) as pilot:
        await _settle(pilot)
        assert isinstance(app.screen, DashboardScreen)
        dashboard = app.screen
        site_list = dashboard.query_one(SiteList)
        sites_box = dashboard.query_one("#sites-box", Container)
        subjects_box = dashboard.query_one("#subjects-box", Container)

        # Select Site 101
        site_list.focus()
        await pilot.pause()
        await pilot.press("enter")
        await _settle(pilot)

        assert dashboard.selected_site_id == "101"
        assert "101" in str(sites_box.border_title)
        assert "Esc" in str(sites_box.border_subtitle)
        assert "101" in str(subjects_box.border_title)
        assert "101" in str(subjects_box.border_subtitle)
        site_101_item = site_list.children[0]
        assert "active-site-filter" in site_101_item.classes
        assert str(site_101_item.query_one(Label).render()) == "[Filter] North Site (101)"

        # Move cursor to Site 102 without activating -> badges remain visible
        await pilot.press("down")
        await pilot.pause()
        assert site_list.index == 1
        assert dashboard.selected_site_id == "101"
        assert "101" in str(sites_box.border_title)
        assert "101" in str(subjects_box.border_title)
        assert "101" in str(subjects_box.border_subtitle)
        assert "active-site-filter" in site_101_item.classes
        assert str(site_101_item.query_one(Label).render()) == "[Filter] North Site (101)"

        # Escape clears the filter and restores default borders/labels
        await pilot.press("escape")
        await _settle(pilot)
        assert dashboard.selected_site_id is None
        assert sites_box.border_title == "Sites"
        assert sites_box.border_subtitle == ""
        assert subjects_box.border_title == "Subjects"
        assert subjects_box.border_subtitle == ""
        assert "active-site-filter" not in site_101_item.classes
        assert str(site_101_item.query_one(Label).render()) == "North Site (101)"


@pytest.mark.asyncio
async def test_simulation_study_displays_subject_key_and_site_name_in_high_contrast_at_80x24() -> (
    None
):
    """Loading simulation Study STUDY displays subject_key SUB1 and site_name SITE with high-contrast styling."""
    from textual.color import Color

    from imednet.simulation import SimulationState, SimulationTransport

    sim_state = SimulationState()
    transport = SimulationTransport(state=sim_state)

    async with AsyncImednetSDK(simulation_mode=True, transport=transport) as sdk:
        app = ImednetTuiApp(sdk, study_key="STUDY", high_contrast=True)
        async with app.run_test(size=(80, 24)) as pilot:
            await _settle(pilot)
            assert isinstance(app.screen, DashboardScreen)
            dashboard = app.screen
            assert "high-contrast" in dashboard.classes
            assert "compact" in dashboard.classes

            subject_table = dashboard.query_one(SubjectTable)
            col_labels = [str(col.label) for col in subject_table.columns.values()]
            assert col_labels == ["Subject Key", "Site", "Status", "Created"]
            assert subject_table.row_count == 1
            row = [str(cell) for cell in subject_table.get_row_at(0)]
            assert row[0] == "SUB1"
            assert row[1] == "SITE"
            assert row[2] == "Enrolled"

            # Verify high-contrast monochrome legibility on placeholders (normal + error)
            subjects_ph = dashboard.query_one("#subjects-placeholder", Static)
            assert subjects_ph.styles.background == Color(0, 0, 0)
            assert subjects_ph.styles.color == Color(255, 255, 255)
            subjects_ph.add_class("visible")
            subjects_ph.add_class("error")
            await pilot.pause()
            assert subjects_ph.styles.background == Color(255, 255, 255)
            assert subjects_ph.styles.color == Color(0, 0, 0)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX PTY test requires pty module")
def test_posix_pty_imednet_tui_batch_exits_cleanly_on_q() -> None:
    """Launching `imednet tui --simulation --batch` in a real POSIX PTY exits 0 on 'q'."""
    import pty

    master_fd, slave_fd = pty.openpty()
    env = os.environ.copy()
    env["TERM"] = "xterm-256color"
    env["COLUMNS"] = "100"
    env["LINES"] = "30"
    env.pop("CI", None)
    env.pop("IMEDNET_NO_INTERACTIVE", None)

    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys; from imednet.cli import app; app(sys.argv[1:])",
            "tui",
            "--simulation",
            "--study",
            "DEMO-STUDY",
            "--batch",
            "BATCH",
            "--batch",
            "MISSING-BATCH",
        ],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        env=env,
        close_fds=True,
    )
    os.close(slave_fd)

    try:
        output_chunks: list[bytes] = []
        deadline = time.monotonic() + 12.0
        quit_sent_at: float | None = None
        first_output_at: float | None = None

        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            ready, _, _ = select.select([master_fd], [], [], 0.1)
            if ready:
                try:
                    chunk = os.read(master_fd, 4096)
                except OSError:
                    break
                if chunk:
                    output_chunks.append(chunk)
                    if first_output_at is None:
                        first_output_at = time.monotonic()

            now = time.monotonic()
            if (
                first_output_at is not None
                and quit_sent_at is None
                and now - first_output_at >= 0.8
            ):
                os.write(master_fd, b"q")
                quit_sent_at = now
            elif quit_sent_at is not None and now - quit_sent_at >= 1.5:
                os.write(master_fd, b"q")
                quit_sent_at = now

        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
            pytest.fail(
                "imednet tui --simulation --batch deadlocked in POSIX PTY and required SIGKILL"
            )

        assert proc.returncode == 0
    finally:
        os.close(master_fd)


@pytest.mark.asyncio
async def test_space_selects_study_and_site_and_toggles_site_filter() -> None:
    """Space selects items in StudyList and SiteList and toggles the active site filter."""
    from imednet.models.sites import Site
    from imednet.models.studies import Study
    from imednet.models.subjects import Subject

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.get_studies = AsyncMock(
        return_value=[Study(study_key="STUDY-SPACE", study_name="Space Study")]
    )
    sdk.get_sites = AsyncMock(
        return_value=[Site(study_key="STUDY-SPACE", site_id=10, site_name="Site Ten")]
    )

    async def _get_subjects(study_key: str, **filters: Any) -> list[Subject]:
        assert study_key == "STUDY-SPACE"
        all_subjects = [
            Subject(
                study_key="STUDY-SPACE", subject_key="SUB-10", site_id=10, site_name="Site Ten"
            ),
            Subject(
                study_key="STUDY-SPACE", subject_key="SUB-20", site_id=20, site_name="Site Twenty"
            ),
        ]
        if "site_id" in filters:
            return [s for s in all_subjects if str(s.site_id) == str(filters["site_id"])]
        return all_subjects

    sdk.get_subjects = AsyncMock(side_effect=_get_subjects)

    app = ImednetTuiApp(sdk)
    async with app.run_test(size=(100, 30)) as pilot:
        await _settle(pilot)
        dashboard = app.screen
        assert isinstance(dashboard, DashboardScreen)
        study_list = dashboard.query_one(StudyList)
        site_list = dashboard.query_one(SiteList)
        subject_table = dashboard.query_one(SubjectTable)

        study_list.focus()
        await pilot.pause()
        await pilot.press("space")
        await _settle(pilot)
        assert dashboard.selected_study_key == "STUDY-SPACE"
        assert site_list.item_count == 1
        assert subject_table.row_count == 2

        site_list.focus()
        await pilot.pause()
        await pilot.press("space")
        await _settle(pilot)
        assert dashboard.selected_site_id == "10"
        assert subject_table.row_count == 1

        # Re-pressing Space on the active site toggles off the site filter
        await pilot.press("space")
        await _settle(pilot)
        assert dashboard.selected_site_id is None
        assert subject_table.row_count == 2


@pytest.mark.asyncio
async def test_batch_input_submit_focus_and_escape_draft_clear() -> None:
    """Valid/empty submit returns focus to #job_table; invalid keeps focus; Escape clears draft."""
    from imednet.models.jobs import JobState, JobStatus
    from imednet.models.studies import Study
    from imednet_tui.app import JobTable

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.get_studies = AsyncMock(
        return_value=[Study(study_key="STUDY-FOCUS", study_name="Focus Study")]
    )
    sdk.get_sites = AsyncMock(return_value=[])
    sdk.get_subjects = AsyncMock(return_value=[])
    sdk.get_job = AsyncMock(
        return_value=JobStatus(batch_id="BATCH-OK", state=JobState.COMPLETED, progress=100)
    )

    app = ImednetTuiApp(sdk, study_key="STUDY-FOCUS")
    async with app.run_test(size=(100, 30)) as pilot:
        await _settle(pilot)
        dashboard = app.screen
        assert isinstance(dashboard, DashboardScreen)
        batch_input = dashboard.query_one("#batch_id_input", Input)
        job_table = dashboard.query_one("#job_table", JobTable)

        # Valid submit clears input, tracks job, returns focus to #job_table, and re-enables shortcuts
        batch_input.focus()
        await pilot.pause()
        assert app.focused is batch_input
        assert app.check_action("quit", ()) is False
        batch_input.value = "BATCH-OK"
        await pilot.press("enter")
        await _settle(pilot)
        assert batch_input.value == ""
        assert app.focused is job_table
        assert app.check_action("quit", ()) is True
        assert job_table.row_count == 1

        # Empty submit returns focus to #job_table
        batch_input.focus()
        await pilot.pause()
        batch_input.value = "   "
        await pilot.press("enter")
        await pilot.pause()
        assert batch_input.value == ""
        assert app.focused is job_table

        # Invalid submit keeps focus and text in #batch_id_input
        batch_input.focus()
        await pilot.pause()
        batch_input.value = "../invalid"
        await pilot.press("enter")
        await pilot.pause()
        assert app.focused is batch_input
        assert batch_input.value == "../invalid"

        # Escape clears draft text and moves focus to #job_table
        await pilot.press("escape")
        await pilot.pause()
        assert batch_input.value == ""
        assert app.focused is job_table
        assert app.check_action("quit", ()) is True


@pytest.mark.asyncio
async def test_refresh_preserves_load_all_and_resets_on_scope_change() -> None:
    """Manual refresh preserves load_all=True state, while switching study or site filter resets it."""
    from imednet.models.sites import Site
    from imednet.models.studies import Study
    from imednet.models.subjects import Subject
    from imednet_tui.app import DEFAULT_FETCH_LIMIT

    total_items = DEFAULT_FETCH_LIMIT + 5
    studies = [
        Study(study_key=f"STUDY-{i:03d}", study_name=f"Study {i:03d}") for i in range(total_items)
    ]
    sites_by_study = {
        "STUDY-000": [
            Site(study_key="STUDY-000", site_id=i, site_name=f"Site {i:03d}")
            for i in range(total_items)
        ],
        "STUDY-001": [
            Site(study_key="STUDY-001", site_id=i, site_name=f"Other Site {i:03d}")
            for i in range(total_items)
        ],
    }

    async def _get_studies(**_filters: Any) -> list[Study]:
        return list(studies)

    async def _get_sites(study_key: str, **_filters: Any) -> list[Site]:
        return list(sites_by_study.get(study_key, []))

    async def _get_subjects(study_key: str, **filters: Any) -> list[Subject]:
        site_id = int(filters["site_id"]) if "site_id" in filters else 0
        return [
            Subject(
                study_key=study_key,
                subject_key=f"{study_key}-S{site_id}-SUB-{i:03d}",
                site_id=site_id,
                site_name=f"Site {site_id:03d}",
            )
            for i in range(total_items)
        ]

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.get_studies = AsyncMock(side_effect=_get_studies)
    sdk.get_sites = AsyncMock(side_effect=_get_sites)
    sdk.get_subjects = AsyncMock(side_effect=_get_subjects)

    app = ImednetTuiApp(sdk, study_key="STUDY-000")
    async with app.run_test(size=(100, 30)) as pilot:
        await _settle(pilot)
        dashboard = app.screen
        assert isinstance(dashboard, DashboardScreen)
        study_list = dashboard.query_one(StudyList)
        site_list = dashboard.query_one(SiteList)
        subject_table = dashboard.query_one(SubjectTable)

        # Initial load is bounded to DEFAULT_FETCH_LIMIT
        assert study_list.item_count == DEFAULT_FETCH_LIMIT
        assert site_list.item_count == DEFAULT_FETCH_LIMIT
        assert subject_table.row_count == DEFAULT_FETCH_LIMIT
        assert study_list.load_all_active is False
        assert site_list.load_all_active is False
        assert subject_table.load_all_active is False

        # Press 'a' -> expands all three panes
        await pilot.press("a")
        await _settle(pilot)
        assert study_list.item_count == total_items
        assert site_list.item_count == total_items
        assert subject_table.row_count == total_items
        assert study_list.load_all_active is True
        assert site_list.load_all_active is True
        assert subject_table.load_all_active is True

        # Press 'r' -> preserves expanded state across all three panes
        await pilot.press("r")
        await _settle(pilot)
        assert study_list.item_count == total_items
        assert site_list.item_count == total_items
        assert subject_table.row_count == total_items
        assert study_list.load_all_active is True
        assert site_list.load_all_active is True
        assert subject_table.load_all_active is True

        # Selecting a site filter resets subject_table.load_all_active to False
        dashboard.on_site_list_site_selected(SiteList.SiteSelected("0", "Site 000"))
        await _settle(pilot)
        assert subject_table.load_all_active is False
        assert subject_table.row_count == DEFAULT_FETCH_LIMIT
        assert site_list.load_all_active is True

        # Expand filtered subjects, then clear site filter -> resets subject_table.load_all_active
        await pilot.press("a")
        await _settle(pilot)
        assert subject_table.load_all_active is True
        assert subject_table.row_count == total_items

        dashboard.clear_site_filter()
        await _settle(pilot)
        assert subject_table.load_all_active is False
        assert subject_table.row_count == DEFAULT_FETCH_LIMIT

        # Switching to another study resets site_list and subject_table load_all_active
        dashboard.on_study_list_study_selected(StudyList.StudySelected("STUDY-001", "Study 001"))
        await _settle(pilot)
        assert study_list.load_all_active is True
        assert site_list.load_all_active is False
        assert subject_table.load_all_active is False
        assert site_list.item_count == DEFAULT_FETCH_LIMIT
        assert subject_table.row_count == DEFAULT_FETCH_LIMIT


@pytest.mark.asyncio
async def test_unmasked_phi_header_chrome_and_high_contrast() -> None:
    """mask_phi=False appends PHI UNMASKED subtitle and applies warning header styling."""
    from textual.color import Color
    from textual.widgets import Header

    with ImednetSDK(simulation_mode=True) as sim_sdk:
        # Default mask_phi=True keeps subtitle and classes unchanged
        masked_app = ImednetTuiApp(sim_sdk)
        async with masked_app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            dashboard = masked_app.screen
            assert isinstance(dashboard, DashboardScreen)
            assert masked_app.sub_title == "Env: Simulation"
            assert not masked_app.has_class("phi-unmasked")
            assert not dashboard.has_class("phi-unmasked")
            default_header_bg = dashboard.query_one(Header).styles.background

        # mask_phi=False appends subtitle warning and applies .phi-unmasked styles
        unmasked_app = ImednetTuiApp(sim_sdk, mask_phi=False)
        async with unmasked_app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            dashboard = unmasked_app.screen
            assert isinstance(dashboard, DashboardScreen)
            assert unmasked_app.sub_title == "Env: Simulation | PHI UNMASKED"
            assert unmasked_app.has_class("phi-unmasked")
            assert dashboard.has_class("phi-unmasked")
            header = dashboard.query_one(Header)
            assert header.styles.background != default_header_bg
            assert header.styles.color == Color(0, 0, 0)

            # Toggling high-contrast switches to inverted monochrome warning header
            await pilot.press("h")
            await pilot.pause()
            assert unmasked_app.has_class("high-contrast")
            assert unmasked_app.has_class("phi-unmasked")
            assert header.styles.background == Color(255, 255, 255)
            assert header.styles.color == Color(0, 0, 0)


@pytest.mark.asyncio
async def test_compact_100x24_site_list_width_and_unclipped_filter_chrome() -> None:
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
        await _settle(pilot)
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
        await _settle(pilot)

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
) -> None:
    """At 80x24 and 60x20, #job_split_pane stacks vertically and #job_detail_panel uses border-top."""
    from imednet.models.jobs import JobState, JobStatus
    from imednet.models.studies import Study
    from imednet_tui.app import JobDetailPanel, JobTable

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
        await _settle(pilot)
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
        await _settle(pilot)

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
        await _settle(pilot)
        assert detail_panel.styles.border.left[0] in ("", "none")
        assert detail_panel.styles.border.top[0] == "heavy"

        detail_panel.focus()
        await pilot.pause()
        assert detail_panel.styles.border.left[0] in ("", "none")
        assert detail_panel.styles.border.top[0] == "double"


@pytest.mark.asyncio
async def test_long_sdk_error_placeholder_expands_and_scrolls_vertically() -> None:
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
        await _settle(pilot)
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
async def test_pane_focus_within_border_transitions_across_dark_light_and_high_contrast() -> None:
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
        await _settle(pilot)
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
        await _settle(pilot)
        assert app.current_theme.dark is False
        await _assert_focus_borders("heavy", "solid")

        # High-contrast mode
        await pilot.press("h")
        await _settle(pilot)
        assert app.high_contrast_enabled is True
        await _assert_focus_borders("double", "heavy")


@pytest.mark.asyncio
async def test_toggle_dark_gated_under_high_contrast_and_refreshes_bindings() -> None:
    """Pressing 'd' under high contrast does not mutate app.theme and check_action returns False."""
    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    sdk.get_studies = AsyncMock(return_value=[])

    app = ImednetTuiApp(sdk, high_contrast=True)
    async with app.run_test(size=(100, 24)) as pilot:
        await _settle(pilot)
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
async def test_empty_studies_cascades_placeholder_and_restores_on_reload() -> None:
    """Empty study list sets #sites/#subjects placeholders to 'No Studies available.' and restores on load."""
    studies_response: list[Any] = []

    async def _get_studies(**_filters: Any) -> list[Any]:
        return list(studies_response)

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.config = MagicMock(base_url="https://edc.test.imednetapi.com")
    sdk.get_studies = AsyncMock(side_effect=_get_studies)

    app = ImednetTuiApp(sdk)
    async with app.run_test(size=(100, 24)) as pilot:
        await _settle(pilot)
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
        await _settle(pilot)

        assert "visible" not in studies_ph.classes
        assert (
            str(sites_ph.render()) == "Press Enter or Space on a Study to load Sites and Subjects"
        )
        assert (
            str(subjects_ph.render())
            == "Press Enter or Space on a Study to load Sites and Subjects"
        )


@pytest.mark.asyncio
async def test_escape_in_batch_input_clears_invalid_input_warning_and_focuses_job_table() -> None:
    """Submitting invalid batch ID and pressing Escape clears input, warning notice, and focuses #job_table."""
    from textual.widgets import Input

    from imednet.models.studies import Study
    from imednet_tui.app import JobTable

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
        await _settle(pilot)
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
        await _settle(pilot)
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
