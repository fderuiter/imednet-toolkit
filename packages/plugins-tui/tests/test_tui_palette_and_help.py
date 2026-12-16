"""Headless Textual tests for command palette, server-backed lookup, pane jumps, and help modal."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from textual.command import CommandInput, CommandList, CommandPalette
from textual.widgets import Input, TabbedContent

from imednet.models.jobs import JobState, JobStatus
from imednet.models.sites import Site
from imednet.models.studies import Study
from imednet.models.subjects import Subject
from imednet.spi.facade import AsyncImednetFacade
from imednet_tui.app import (
    DEFAULT_FETCH_LIMIT,
    DashboardScreen,
    HelpModalScreen,
    ImednetCommandPalette,
    ImednetTuiApp,
    JobTable,
    LogViewer,
    SiteList,
    StudyList,
    SubjectTable,
)
from imednet_tui.palette import (
    ServerSearchCoordinator,
    parse_search_query,
    resolve_verified_filter_key,
)


async def _settle(pilot: Any) -> None:
    """Drain queued Textual messages and await active background workers."""
    await pilot.pause()
    for _ in range(6):
        active = [worker for worker in pilot.app.workers if not worker.is_finished]
        if not active:
            break
        await pilot.app.workers.wait_for_complete(active)
        await pilot.pause()


def _palette_option_texts(palette: CommandPalette) -> list[str]:
    """Return plain-text option prompts currently rendered in ``CommandList``."""
    cmd_list = palette.query_one(CommandList)
    texts: list[str] = []
    for idx in range(cmd_list.option_count):
        opt = cmd_list.get_option_at_index(idx)
        texts.append(str(opt.prompt))
    return texts


def _build_basic_sdk(
    *,
    studies: list[Study] | None = None,
    sites: list[Site] | None = None,
    subjects: list[Subject] | None = None,
) -> MagicMock:
    """Create a mock AsyncImednetFacade with deterministic study/site/subject fixtures."""
    study_rows = (
        studies
        if studies is not None
        else [
            Study(study_key="STUDY-A", study_name="Alpha Oncology"),
            Study(study_key="STUDY-B", study_name="Beta Cardiology"),
        ]
    )
    site_rows = (
        sites
        if sites is not None
        else [
            Site(study_key="STUDY-A", site_id=101, site_name="Boston General"),
            Site(study_key="STUDY-A", site_id=102, site_name="Chicago Clinic"),
        ]
    )
    subject_rows = (
        subjects
        if subjects is not None
        else [
            Subject(
                study_key="STUDY-A",
                subject_key="SUBJ-0001",
                site_id=101,
                site_name="Boston General",
                subject_status="Enrolled",
            ),
            Subject(
                study_key="STUDY-A",
                subject_key="SUBJ-0002",
                site_id=102,
                site_name="Chicago Clinic",
                subject_status="Screened",
            ),
        ]
    )

    sdk = MagicMock(spec=AsyncImednetFacade)
    sdk.get_studies = AsyncMock(return_value=list(study_rows))
    sdk.get_sites = AsyncMock(return_value=list(site_rows))
    sdk.get_subjects = AsyncMock(return_value=list(subject_rows))
    sdk.get_job = AsyncMock(
        return_value=JobStatus(
            job_id="JOB-1",
            batch_id="BATCH-001",
            state=JobState.COMPLETED,
        )
    )
    return sdk


def test_parse_search_query_and_verified_filter_keys() -> None:
    """Verify scope prefix parsing, field=value extraction, and verified SDK filter mapping."""
    parsed = parse_search_query("subject:SUBJ-0842")
    assert parsed.scope == "subject"
    assert parsed.term == "SUBJ-0842"
    assert parsed.field is None

    parsed_field = parse_search_query("SITE:site_id=101")
    assert parsed_field.scope == "site"
    assert parsed_field.field == "site_id"
    assert parsed_field.field_value == "101"

    parsed_default = parse_search_query("ERROR", default_scope="log")
    assert parsed_default.scope == "log"
    assert parsed_default.term == "ERROR"

    assert resolve_verified_filter_key("study", "studyKey") == "study_key"
    assert resolve_verified_filter_key("site", "site_name") == "site_name"
    assert resolve_verified_filter_key("subject", "subjectKey") == "subject_key"
    assert resolve_verified_filter_key("subject", "unverified_key") is None
    assert resolve_verified_filter_key("log", "level") is None


@pytest.mark.asyncio
async def test_scoped_slash_and_global_ctrl_p_palette_with_prefixes() -> None:
    """Pressing `/` scopes to the active pane; `ctrl+p` searches across all 5 panes and prefixes."""
    sdk = _build_basic_sdk()
    app = ImednetTuiApp(sdk, study_key="STUDY-A", batch_ids=["BATCH-001"])

    async with app.run_test(size=(120, 32)) as pilot:
        await _settle(pilot)
        dashboard = app._get_dashboard()
        assert isinstance(dashboard, DashboardScreen)
        dashboard.log_viewer.write_line("2026-01-01 - imednet - ERROR - Token refresh failed")

        # Focus SubjectTable via '3', then press '/' -> active-pane scoped palette
        await pilot.press("3")
        await pilot.pause()
        assert isinstance(app.focused, SubjectTable)

        await pilot.press("slash")
        await pilot.pause()
        assert isinstance(app.screen, ImednetCommandPalette)
        assert dashboard.pending_search_scope == "subject"

        cmd_input = app.screen.query_one(CommandInput)
        cmd_input.value = "SUBJ-0002"
        await pilot.pause(0.1)
        options = _palette_option_texts(app.screen)
        assert any("[Subject]" in opt and "SUBJ-0002" in opt for opt in options)
        assert not any("[Study]" in opt for opt in options)

        # Explicit prefix overrides scoped default even inside `/`
        cmd_input.value = "log:ERROR"
        await pilot.pause(0.1)
        log_options = _palette_option_texts(app.screen)
        assert any("[Log]" in opt and "Token refresh failed" in opt for opt in log_options)

        # Select the log hit -> switches to Logs tab and focuses LogViewer
        await pilot.press("enter")
        await pilot.pause()
        assert not isinstance(app.screen, CommandPalette)
        assert dashboard.query_one("#bottom-pane", TabbedContent).active == "logs-tab"
        assert app.focused is dashboard.log_viewer

        # Open global palette via ctrl+p and search jobs with job: prefix
        await pilot.press("ctrl+p")
        await pilot.pause()
        assert isinstance(app.screen, ImednetCommandPalette)
        assert dashboard.pending_search_scope is None

        global_input = app.screen.query_one(CommandInput)
        global_input.value = "job:BATCH-001"
        await pilot.pause(0.1)
        job_options = _palette_option_texts(app.screen)
        assert any("[Job]" in opt and "BATCH-001" in opt for opt in job_options)

        # Activate job hit -> switches to Jobs tab and focuses JobTable
        await pilot.press("enter")
        await pilot.pause()
        assert dashboard.query_one("#bottom-pane", TabbedContent).active == "jobs-tab"
        assert isinstance(app.focused, JobTable)


@pytest.mark.asyncio
async def test_truncated_subject_server_backed_lookup_selects_and_highlights_subject() -> None:
    """Searching beyond 100 rows on a truncated SubjectTable runs one debounced get_subjects call."""
    first_page = [
        Subject(
            study_key="STUDY-A",
            subject_key=f"SUBJ-{i:04d}",
            site_id=101,
            site_name="Boston General",
            subject_status="Enrolled",
        )
        for i in range(DEFAULT_FETCH_LIMIT + 5)
    ]
    distant_subject = Subject(
        study_key="STUDY-A",
        subject_key="SUBJ-0842",
        site_id=101,
        site_name="Boston General",
        subject_status="Completed",
    )

    server_calls: list[dict[str, Any]] = []

    async def _get_subjects(study_key: str, **filters: Any) -> list[Subject]:
        if "subject_key" in filters:
            server_calls.append({"study_key": study_key, **filters})
            if filters["subject_key"] == "SUBJ-0842":
                return [distant_subject]
            return []
        return list(first_page)

    sdk = _build_basic_sdk()
    sdk.get_subjects = AsyncMock(side_effect=_get_subjects)

    app = ImednetTuiApp(sdk, study_key="STUDY-A")
    async with app.run_test(size=(120, 32)) as pilot:
        await _settle(pilot)
        dashboard = app._get_dashboard()
        assert isinstance(dashboard, DashboardScreen)
        dashboard.search_coordinator.debounce_seconds = 0.05

        subject_table = dashboard.query_one(SubjectTable)
        assert subject_table.truncated is True
        assert subject_table.row_count == DEFAULT_FETCH_LIMIT

        await pilot.press("3")
        await pilot.press("slash")
        await pilot.pause()
        assert isinstance(app.screen, ImednetCommandPalette)

        cmd_input = app.screen.query_one(CommandInput)
        cmd_input.value = "SUBJ-0842"
        await pilot.pause(0.2)

        assert len(server_calls) == 1
        assert server_calls[0]["study_key"] == "STUDY-A"
        assert server_calls[0]["subject_key"] == "SUBJ-0842"

        options = _palette_option_texts(app.screen)
        assert any("[Subject · Server]" in opt and "SUBJ-0842" in opt for opt in options)

        # Activate server hit -> closes palette, appends & highlights SUBJ-0842 in SubjectTable
        await pilot.press("enter")
        await pilot.pause()
        assert not isinstance(app.screen, CommandPalette)
        assert app.focused is subject_table
        highlighted = subject_table.get_row_at(subject_table.cursor_row)
        assert highlighted[0].plain == "SUBJ-0842"


@pytest.mark.asyncio
async def test_debounce_cancellation_and_stale_request_id_discarding() -> None:
    """Rapid queries cancel superseded debounce timers and discard stale server responses."""
    coordinator = ServerSearchCoordinator(debounce_seconds=0.05)
    calls: list[str] = []

    req1 = coordinator.next_request_id()
    task1 = asyncio.create_task(
        coordinator.execute_debounced(req1, lambda: asyncio.sleep(0, result=["OLD"]))
    )
    await asyncio.sleep(0.01)

    # Supersede req1 before debounce expires
    req2 = coordinator.next_request_id()

    async def _fetch_new() -> list[str]:
        calls.append("NEW")
        return ["NEW"]

    result2 = await coordinator.execute_debounced(req2, _fetch_new)
    result1 = await task1

    assert result1.stale is True or result1.cancelled is True
    assert result1.items == ()
    assert result2.stale is False
    assert result2.items == ("NEW",)
    assert calls == ["NEW"]

    # Also test in-flight task cancellation when a newer request arrives mid-fetch
    slow_started = asyncio.Event()
    slow_gate = asyncio.Event()

    async def _slow_fetch() -> list[str]:
        slow_started.set()
        await slow_gate.wait()
        return ["STALE_INFLIGHT"]

    coordinator.debounce_seconds = 0.0
    req3 = coordinator.next_request_id()
    task3 = asyncio.create_task(coordinator.execute_debounced(req3, _slow_fetch))
    await slow_started.wait()

    req4 = coordinator.next_request_id()
    result4 = await coordinator.execute_debounced(
        req4,
        lambda: asyncio.sleep(0, result=["FRESH"]),
    )
    slow_gate.set()
    result3 = await task3

    assert result3.cancelled is True or result3.stale is True
    assert result3.items == ()
    assert result4.items == ("FRESH",)


@pytest.mark.asyncio
async def test_phi_masking_on_server_hits_and_blocking_sensitive_field_queries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Server hits pass through mask_cli_models + _StudyPhiRegistryCache; sensitive queries block."""
    import imednet_tui.app as tui_app_mod

    # Configure study-specific PHI field 'site_name'
    monkeypatch.setattr(
        tui_app_mod,
        "resolve_study_configuration",
        lambda _study_key: SimpleNamespace(phi_fields=["site_name"]),
    )

    first_page = [
        Subject(
            study_key="STUDY-PHI",
            subject_key=f"SUBJ-{i:04d}",
            site_id=101,
            site_name="Secret Clinic Name",
            subject_status="Enrolled",
        )
        for i in range(DEFAULT_FETCH_LIMIT + 2)
    ]
    server_subject = Subject(
        study_key="STUDY-PHI",
        subject_key="SUBJ-9999",
        site_id=101,
        site_name="Private Oncology Center",
        subject_status="Enrolled",
    )

    server_calls: list[dict[str, Any]] = []

    async def _get_subjects(study_key: str, **filters: Any) -> list[Subject]:
        if "subject_key" in filters or "email" in filters or "site_name" in filters:
            server_calls.append({"study_key": study_key, **filters})
            return [server_subject]
        return list(first_page)

    sdk = _build_basic_sdk(
        studies=[Study(study_key="STUDY-PHI", study_name="PHI Study")],
        sites=[Site(study_key="STUDY-PHI", site_id=101, site_name="Secret Clinic Name")],
    )
    sdk.get_subjects = AsyncMock(side_effect=_get_subjects)

    app = ImednetTuiApp(sdk, study_key="STUDY-PHI", mask_phi=True)
    async with app.run_test(size=(120, 32)) as pilot:
        await _settle(pilot)
        dashboard = app._get_dashboard()
        assert isinstance(dashboard, DashboardScreen)
        dashboard.search_coordinator.debounce_seconds = 0.02

        await pilot.press("3")
        await pilot.press("slash")
        await pilot.pause()
        assert isinstance(app.screen, ImednetCommandPalette)
        cmd_input = app.screen.query_one(CommandInput)

        # 1. Querying a default sensitive field (email) is blocked without hitting SDK
        cmd_input.value = "subject:email=alice@example.com"
        await pilot.pause(0.1)
        assert server_calls == []
        blocked_opts = _palette_option_texts(app.screen)
        assert any("[PHI Masked]" in opt and "email" in opt for opt in blocked_opts)

        # 2. Querying a study-configured sensitive field (site_name) is also blocked
        cmd_input.value = "subject:site_name=Private"
        await pilot.pause(0.1)
        assert server_calls == []
        blocked_custom = _palette_option_texts(app.screen)
        assert any("[PHI Masked]" in opt and "site_name" in opt for opt in blocked_custom)

        # 3. Querying non-sensitive subject_key returns server hit with site_name masked
        cmd_input.value = "SUBJ-9999"
        await pilot.pause(0.15)
        assert len(server_calls) == 1
        masked_opts = _palette_option_texts(app.screen)
        assert any("SUBJ-9999" in opt and "***MASKED***" in opt for opt in masked_opts)
        assert not any("Private Oncology Center" in opt for opt in masked_opts)


@pytest.mark.asyncio
async def test_api_error_fallback_shows_truncation_notice_and_in_memory_matches() -> None:
    """When server-backed lookup raises an API/network error, palette falls back cleanly."""
    first_page = [
        Subject(
            study_key="STUDY-A",
            subject_key=f"SUBJ-{i:04d}",
            site_id=101,
            site_name="Boston General",
            subject_status="Enrolled",
        )
        for i in range(DEFAULT_FETCH_LIMIT + 3)
    ]

    async def _get_subjects(study_key: str, **filters: Any) -> list[Subject]:
        if "subject_key" in filters:
            raise RuntimeError("400 Bad Request: unsupported filter")
        return list(first_page)

    sdk = _build_basic_sdk()
    sdk.get_subjects = AsyncMock(side_effect=_get_subjects)

    app = ImednetTuiApp(sdk, study_key="STUDY-A")
    async with app.run_test(size=(120, 32)) as pilot:
        await _settle(pilot)
        dashboard = app._get_dashboard()
        assert isinstance(dashboard, DashboardScreen)
        dashboard.search_coordinator.debounce_seconds = 0.02

        await pilot.press("3")
        await pilot.press("slash")
        await pilot.pause()
        assert isinstance(app.screen, ImednetCommandPalette)

        cmd_input = app.screen.query_one(CommandInput)
        cmd_input.value = "SUBJ-0001"
        await pilot.pause(0.15)

        options = _palette_option_texts(app.screen)
        # In-memory match still appears alongside the visible truncation/fallback notice
        assert any("[Subject]" in opt and "SUBJ-0001" in opt for opt in options)
        assert any("[Truncated]" in opt and "Server lookup unavailable" in opt for opt in options)


@pytest.mark.asyncio
async def test_log_viewer_bounded_ring_buffer_does_not_mutate_stream() -> None:
    """LogViewer retains a bounded ring buffer of sanitized entries without mutating Log output."""
    from textual.app import App, ComposeResult

    class _LogHarness(App[None]):
        def compose(self) -> ComposeResult:
            yield LogViewer(max_buffer_lines=3, id="bounded_log")

    harness = _LogHarness()
    async with harness.run_test() as pilot:
        viewer = harness.query_one("#bounded_log", LogViewer)
        viewer.write_line("INFO first line")
        viewer.write_line("WARNING second line")
        viewer.write_line("ERROR third line email=secret@example.com")
        viewer.write_line("DEBUG fourth line")
        await pilot.pause()

        assert len(viewer.log_buffer) == 3
        levels = [entry[1] for entry in viewer.log_buffer]
        texts = [entry[2] for entry in viewer.log_buffer]
        assert levels == ["WARNING", "ERROR", "DEBUG"]
        assert all("secret@example.com" not in text for text in texts)
        assert any("***MASKED***" in text for text in texts)
        # Underlying rendered Log stream is not mutated by searching the buffer
        assert viewer.line_count >= 4

    # Verify logging via TextualLogHandler also buffers without double-sanitizing
    sdk = _build_basic_sdk()
    app = ImednetTuiApp(sdk, study_key="STUDY-A")
    async with app.run_test(size=(100, 30)) as pilot:
        await _settle(pilot)
        dashboard = app._get_dashboard()
        assert isinstance(dashboard, DashboardScreen)
        before_count = dashboard.log_viewer.line_count
        logging.getLogger("imednet_tui").error("Sync timeout for batch BATCH-999")
        await pilot.pause()
        assert dashboard.log_viewer.line_count > before_count
        assert any(
            level == "ERROR" and "Sync timeout for batch BATCH-999" in text
            for _, level, text in dashboard.log_viewer.searchable_logs()
        )


@pytest.mark.asyncio
async def test_direct_pane_jumps_1_to_5_and_help_modal_preserves_state() -> None:
    """Pressing 1-5 focuses each pane directly; `?` opens HelpModalScreen without clearing state."""
    sdk = _build_basic_sdk()
    app = ImednetTuiApp(sdk, study_key="STUDY-A", batch_ids=["BATCH-001"])

    async with app.run_test(size=(120, 32)) as pilot:
        await _settle(pilot)
        dashboard = app._get_dashboard()
        assert isinstance(dashboard, DashboardScreen)

        # Apply a site filter so we can verify HelpModalScreen preserves it
        dashboard.on_site_list_site_selected(SiteList.SiteSelected("101", "Boston General"))
        await _settle(pilot)
        assert dashboard.selected_site_id == "101"

        # Jump 1 -> StudyList
        await pilot.press("1")
        await pilot.pause()
        assert isinstance(app.focused, StudyList)

        # Jump 2 -> SiteList
        await pilot.press("2")
        await pilot.pause()
        assert isinstance(app.focused, SiteList)

        # Jump 3 -> SubjectTable
        await pilot.press("3")
        await pilot.pause()
        assert isinstance(app.focused, SubjectTable)

        # Jump 4 -> Jobs tab + JobTable
        await pilot.press("4")
        await pilot.pause()
        assert dashboard.query_one("#bottom-pane", TabbedContent).active == "jobs-tab"
        assert isinstance(app.focused, JobTable)

        # Jump 5 -> Logs tab + LogViewer
        await pilot.press("5")
        await pilot.pause()
        assert dashboard.query_one("#bottom-pane", TabbedContent).active == "logs-tab"
        assert app.focused is dashboard.log_viewer

        # Open HelpModalScreen with '?'
        await pilot.press("question_mark")
        await pilot.pause()
        assert isinstance(app.screen, HelpModalScreen)

        # Close with '?' -> returns to dashboard with state intact
        await pilot.press("question_mark")
        await pilot.pause()
        assert isinstance(app.screen, DashboardScreen)
        assert dashboard.selected_study_key == "STUDY-A"
        assert dashboard.selected_site_id == "101"
        assert dashboard.query_one("#bottom-pane", TabbedContent).active == "logs-tab"

        # Open again with '?' and close with Escape -> state still intact
        await pilot.press("question_mark")
        await pilot.pause()
        assert isinstance(app.screen, HelpModalScreen)
        await pilot.press("escape")
        await pilot.pause()
        assert isinstance(app.screen, DashboardScreen)
        assert dashboard.selected_study_key == "STUDY-A"
        assert dashboard.selected_site_id == "101"


@pytest.mark.asyncio
async def test_check_action_gates_single_keys_in_batch_input_and_command_palette() -> None:
    """Single-key bindings are gated when Input#batch_id_input or CommandPalette input has focus."""
    sdk = _build_basic_sdk()
    app = ImednetTuiApp(sdk, study_key="STUDY-A")

    async with app.run_test(size=(120, 32)) as pilot:
        await _settle(pilot)
        dashboard = app._get_dashboard()
        assert isinstance(dashboard, DashboardScreen)

        # Focus batch_id_input on Jobs tab
        dashboard.query_one("#bottom-pane", TabbedContent).active = "jobs-tab"
        batch_input = dashboard.query_one("#batch_id_input", Input)
        batch_input.focus()
        await pilot.pause()

        for action in (
            "quit",
            "open_scoped_search",
            "toggle_help",
            "toggle_dark",
            "toggle_high_contrast",
            "refresh_data",
            "load_all",
            "jump_pane",
        ):
            assert app.check_action(action, ()) is False

        # Typing '1', '/', '?' into batch_id_input inserts text instead of firing actions
        await pilot.press("1", "slash", "question_mark")
        await pilot.pause()
        assert batch_input.value == "1/?"
        assert isinstance(app.screen, DashboardScreen)

        # Open CommandPalette via ctrl+p and verify all single-key actions are gated
        await pilot.press("ctrl+p")
        await pilot.pause()
        assert isinstance(app.screen, ImednetCommandPalette)
        for action in (
            "quit",
            "open_scoped_search",
            "toggle_help",
            "jump_pane",
            "refresh_data",
            "load_all",
        ):
            assert app.check_action(action, ()) is False


@pytest.mark.asyncio
async def test_load_all_reloads_only_truncated_or_unloaded_panes() -> None:
    """Pressing `a` reloads only truncated/unloaded panes, avoiding redundant get_sites calls."""
    studies = [Study(study_key="STUDY-A", study_name="Alpha")]
    sites = [Site(study_key="STUDY-A", site_id=101, site_name="Boston General")]
    subjects = [
        Subject(
            study_key="STUDY-A",
            subject_key=f"SUBJ-{i:04d}",
            site_id=101,
            site_name="Boston General",
        )
        for i in range(DEFAULT_FETCH_LIMIT + 10)
    ]

    sdk = _build_basic_sdk(studies=studies, sites=sites, subjects=subjects)
    app = ImednetTuiApp(sdk, study_key="STUDY-A")

    async with app.run_test(size=(120, 32)) as pilot:
        await _settle(pilot)
        dashboard = app._get_dashboard()
        assert isinstance(dashboard, DashboardScreen)

        study_list = dashboard.query_one(StudyList)
        site_list = dashboard.query_one(SiteList)
        subject_table = dashboard.query_one(SubjectTable)

        assert study_list.loaded is True and study_list.truncated is False
        assert site_list.loaded is True and site_list.truncated is False
        assert subject_table.loaded is True and subject_table.truncated is True

        studies_before = sdk.get_studies.await_count
        sites_before = sdk.get_sites.await_count
        subjects_before = sdk.get_subjects.await_count

        await pilot.press("a")
        await _settle(pilot)

        # Only SubjectTable (truncated=True) was reloaded
        assert sdk.get_studies.await_count == studies_before
        assert sdk.get_sites.await_count == sites_before
        assert sdk.get_subjects.await_count == subjects_before + 1
        assert subject_table.row_count == DEFAULT_FETCH_LIMIT + 10
        assert subject_table.truncated is False


@pytest.mark.asyncio
async def test_high_contrast_rendering_for_command_palette_and_help_modal() -> None:
    """High-contrast mode applies `.high-contrast` classes and monochrome styles to overlays."""
    sdk = _build_basic_sdk()
    app = ImednetTuiApp(sdk, study_key="STUDY-A", high_contrast=True)

    async with app.run_test(size=(100, 30)) as pilot:
        await _settle(pilot)

        # Verify HelpModalScreen high-contrast styling
        await pilot.press("question_mark")
        await pilot.pause()
        assert isinstance(app.screen, HelpModalScreen)
        assert app.screen.has_class("high-contrast")
        dialog = app.screen.query_one("#help-modal-dialog")
        assert dialog.styles.background.hex.upper() == "#000000"
        assert dialog.styles.color.hex.upper() == "#FFFFFF"
        await pilot.press("escape")
        await pilot.pause()

        # Verify CommandPalette high-contrast styling
        await pilot.press("ctrl+p")
        await pilot.pause()
        assert isinstance(app.screen, ImednetCommandPalette)
        assert app.screen.has_class("high-contrast")
        cmd_input = app.screen.query_one(CommandInput)
        assert cmd_input.styles.background.hex.upper() == "#000000"
        assert cmd_input.styles.color.hex.upper() == "#FFFFFF"


@pytest.mark.asyncio
async def test_truncated_study_and_site_server_lookups_and_verified_field_filters() -> None:
    """Truncated StudyList and SiteList perform debounced server lookups with verified filters."""
    studies_page = [
        Study(study_key=f"STUDY-{i:03d}", study_name=f"Study {i:03d}")
        for i in range(DEFAULT_FETCH_LIMIT + 4)
    ]
    distant_study = Study(study_key="STUDY-999", study_name="Distant Oncology")

    sites_page = [
        Site(study_key="STUDY-000", site_id=i, site_name=f"Site {i:03d}")
        for i in range(DEFAULT_FETCH_LIMIT + 4)
    ]
    distant_site = Site(study_key="STUDY-000", site_id=987, site_name="Zurich Research Center")

    study_server_calls: list[dict[str, Any]] = []
    site_server_calls: list[dict[str, Any]] = []

    async def _get_studies(**filters: Any) -> list[Study]:
        if "study_key" in filters or "study_name" in filters:
            study_server_calls.append(dict(filters))
            return [distant_study]
        return list(studies_page)

    async def _get_sites(study_key: str, **filters: Any) -> list[Site]:
        if "site_id" in filters or "site_name" in filters:
            site_server_calls.append({"study_key": study_key, **filters})
            return [distant_site]
        return list(sites_page)

    sdk = _build_basic_sdk()
    sdk.get_studies = AsyncMock(side_effect=_get_studies)
    sdk.get_sites = AsyncMock(side_effect=_get_sites)

    app = ImednetTuiApp(sdk, study_key="STUDY-000")
    async with app.run_test(size=(120, 32)) as pilot:
        await _settle(pilot)
        dashboard = app._get_dashboard()
        assert isinstance(dashboard, DashboardScreen)
        dashboard.search_coordinator.debounce_seconds = 0.02

        assert dashboard.query_one(StudyList).truncated is True
        assert dashboard.query_one(SiteList).truncated is True

        # 1. Server-backed lookup on truncated SiteList via explicit field=value filter
        await pilot.press("2")
        await pilot.press("slash")
        await pilot.pause()
        assert isinstance(app.screen, ImednetCommandPalette)
        cmd_input = app.screen.query_one(CommandInput)
        cmd_input.value = "site:site_id=987"
        await pilot.pause(0.15)
        assert len(site_server_calls) == 1
        assert site_server_calls[0]["site_id"] == "987"
        site_opts = _palette_option_texts(app.screen)
        assert any(
            "[Site · Server]" in opt and "Zurich Research Center" in opt for opt in site_opts
        )

        # Select server site hit -> applies site filter 987
        await pilot.press("enter")
        await _settle(pilot)
        assert dashboard.selected_site_id == "987"

        # 2. Server-backed lookup on truncated StudyList
        await pilot.press("1")
        await pilot.press("slash")
        await pilot.pause()
        assert isinstance(app.screen, ImednetCommandPalette)
        study_input = app.screen.query_one(CommandInput)
        study_input.value = "STUDY-999"
        await pilot.pause(0.15)
        assert len(study_server_calls) == 1
        assert study_server_calls[0]["study_key"] == "STUDY-999"
        study_opts = _palette_option_texts(app.screen)
        assert any("[Study · Server]" in opt and "Distant Oncology" in opt for opt in study_opts)

        # Select server study hit -> activates STUDY-999
        await pilot.press("enter")
        await _settle(pilot)
        assert dashboard.selected_study_key == "STUDY-999"


@pytest.mark.asyncio
async def test_global_palette_in_memory_study_and_site_selection() -> None:
    """Global `ctrl+p` palette selects in-memory studies and sites cleanly."""
    sdk = _build_basic_sdk()
    app = ImednetTuiApp(sdk, study_key="STUDY-A")

    async with app.run_test(size=(120, 32)) as pilot:
        await _settle(pilot)
        dashboard = app._get_dashboard()
        assert isinstance(dashboard, DashboardScreen)

        # Select in-memory site via ctrl+p
        await pilot.press("ctrl+p")
        await pilot.pause()
        assert isinstance(app.screen, ImednetCommandPalette)
        cmd_input = app.screen.query_one(CommandInput)
        cmd_input.value = "site:Chicago"
        await pilot.pause(0.1)
        assert any(
            "[Site]" in opt and "Chicago Clinic" in opt for opt in _palette_option_texts(app.screen)
        )
        await pilot.press("enter")
        await _settle(pilot)
        assert dashboard.selected_site_id == "102"

        # Select in-memory study via ctrl+p
        await pilot.press("ctrl+p")
        await pilot.pause()
        assert isinstance(app.screen, ImednetCommandPalette)
        cmd_input = app.screen.query_one(CommandInput)
        cmd_input.value = "study:Beta"
        await pilot.pause(0.1)
        assert any(
            "[Study]" in opt and "STUDY-B" in opt for opt in _palette_option_texts(app.screen)
        )
        await pilot.press("enter")
        await _settle(pilot)
        assert dashboard.selected_study_key == "STUDY-B"


@pytest.mark.asyncio
async def test_command_palette_blocked_over_help_modal_and_restored_after_escape() -> None:
    """`ctrl+p` is blocked while HelpModalScreen is active and resumes working after Escape."""
    sdk = _build_basic_sdk()
    app = ImednetTuiApp(sdk, study_key="STUDY-A")

    async with app.run_test(size=(120, 32)) as pilot:
        await _settle(pilot)
        assert isinstance(app.screen, DashboardScreen)

        await pilot.press("question_mark")
        await pilot.pause()
        assert isinstance(app.screen, HelpModalScreen)
        help_modal = app.screen
        assert app.check_action("command_palette", ()) is False

        # Pressing ctrl+p or calling palette actions directly must not stack over HelpModalScreen
        await pilot.press("ctrl+p")
        await pilot.pause()
        assert app.screen is help_modal

        app.action_command_palette()
        app.action_open_scoped_search()
        await pilot.pause()
        assert app.screen is help_modal

        # Dismissing HelpModalScreen with Escape restores ctrl+p command palette behavior
        await pilot.press("escape")
        await pilot.pause()
        assert isinstance(app.screen, DashboardScreen)
        assert app.check_action("command_palette", ()) is True

        await pilot.press("ctrl+p")
        await pilot.pause()
        assert isinstance(app.screen, ImednetCommandPalette)


@pytest.mark.asyncio
async def test_scoped_search_placeholder_uses_plural_labels_for_all_five_panes() -> None:
    """Scoped `/` search displays grammatically correct plural placeholders on all five panes."""
    sdk = _build_basic_sdk()
    app = ImednetTuiApp(sdk, study_key="STUDY-A", batch_ids=["BATCH-001"])

    expected_by_pane: tuple[tuple[str, str], ...] = (
        ("1", "studies"),
        ("2", "sites"),
        ("3", "subjects"),
        ("4", "jobs"),
        ("5", "logs"),
    )

    async with app.run_test(size=(120, 32)) as pilot:
        await _settle(pilot)
        for pane_key, plural_label in expected_by_pane:
            await pilot.press(pane_key)
            await pilot.pause()
            await pilot.press("slash")
            await pilot.pause()
            assert isinstance(app.screen, ImednetCommandPalette)
            cmd_input = app.screen.query_one(CommandInput)
            assert (
                cmd_input.placeholder
                == f"Search {plural_label} (or prefix study:/site:/subject:/job:/log:)..."
            )
            await pilot.press("escape")
            await pilot.pause()
            assert isinstance(app.screen, DashboardScreen)
