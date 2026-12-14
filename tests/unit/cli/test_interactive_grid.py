"""Unit tests for interactive keyboard data grid with side panel inspection."""

from __future__ import annotations

import curses
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from imednet.cli.utils.grid import (
    InteractiveDataGrid,
    extract_item_details,
    is_interactive_terminal,
    run_interactive_grid,
    safe_addstr,
)
from imednet.cli.utils.output import display_list
from imednet.models.records import Record
from imednet.models.subjects import Subject, SubjectKeyword


class MockWindow:
    """Mock curses window for terminal UI testing."""

    def __init__(self, height: int = 24, width: int = 80) -> None:
        self.height = height
        self.width = width
        self.strings: list[tuple[int, int, str, int]] = []
        self.cursor_pos: tuple[int, int] = (0, 0)
        self.keypad_enabled: bool = False

    def getmaxyx(self) -> tuple[int, int]:
        return self.height, self.width

    def erase(self) -> None:
        self.strings.clear()

    def refresh(self) -> None:
        pass

    def keypad(self, flag: bool) -> None:
        self.keypad_enabled = flag

    def addstr(self, y: int, x: int, text: str, attr: int = 0) -> None:
        if y < 0 or y >= self.height or x < 0 or x >= self.width:
            raise curses.error("Out of bounds")
        if x + len(text) > self.width:
            raise curses.error("String exceeds line width")
        if y == self.height - 1 and x + len(text) == self.width:
            raise curses.error("Bottom-right corner write")
        self.strings.append((y, x, text, attr))

    def move(self, y: int, x: int) -> None:
        self.cursor_pos = (y, x)


def test_is_interactive_terminal_true() -> None:
    """is_interactive_terminal returns True when both stdout and stdin are tty and TERM is valid."""
    with (
        patch.dict("os.environ", {"TERM": "xterm-256color"}, clear=True),
        patch("sys.stdout.isatty", return_value=True),
        patch("sys.stdin.isatty", return_value=True),
    ):
        assert is_interactive_terminal() is True


def test_is_interactive_terminal_false_when_non_interactive_env() -> None:
    """is_interactive_terminal returns False when IMEDNET_NON_INTERACTIVE=1."""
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


def test_is_interactive_terminal_false_when_term_dumb() -> None:
    """is_interactive_terminal returns False when TERM is dumb or missing."""
    with (
        patch.dict("os.environ", {"TERM": "dumb"}, clear=True),
        patch("sys.stdout.isatty", return_value=True),
        patch("sys.stdin.isatty", return_value=True),
    ):
        assert is_interactive_terminal() is False


def test_is_interactive_terminal_false_when_piped_stdout() -> None:
    """is_interactive_terminal returns False when stdout is redirected / piped."""
    with (
        patch.dict("os.environ", {"TERM": "xterm-256color"}, clear=True),
        patch("sys.stdout.isatty", return_value=False),
        patch("sys.stdin.isatty", return_value=True),
    ):
        assert is_interactive_terminal() is False


def test_safe_addstr_bounds() -> None:
    """safe_addstr clips out-of-bound strings safely without error."""
    win = MockWindow(height=10, width=20)
    # Beyond vertical bound
    safe_addstr(win, 15, 0, "Test")
    # Beyond horizontal bound
    safe_addstr(win, 0, 25, "Test")
    # Truncated string at edge
    safe_addstr(win, 2, 15, "0123456789")
    rendered = [s for s in win.strings if s[0] == 2]
    assert len(rendered) == 1
    assert rendered[0][2] == "01234"


def test_extract_item_details_dict() -> None:
    """extract_item_details extracts metadata and form variables from dictionary."""
    item = {
        "record_id": 101,
        "subject_key": "SUBJ-1",
        "form_key": "DM",
        "record_status": "Completed",
        "record_data": {"age": 42, "gender": "F", "vitals": {"bp": "120/80"}},
    }
    meta, variables = extract_item_details(item)
    assert meta["record_id"] == 101
    assert meta["subject_key"] == "SUBJ-1"
    assert variables["age"] == 42
    assert variables["gender"] == "F"
    assert variables["vitals.bp"] == "120/80"


def test_extract_item_details_record_model() -> None:
    """extract_item_details handles Record pydantic models."""
    record = Record.model_construct(
        record_id=202,
        subject_key="SUBJ-2",
        form_key="AE",
        record_status="Active",
        record_data={"aeTerm": "Headache", "severity": "Mild"},
    )
    meta, variables = extract_item_details(record)
    assert meta["record_id"] == 202
    assert meta["subject_key"] == "SUBJ-2"
    assert variables["aeTerm"] == "Headache"
    assert variables["severity"] == "Mild"


def test_extract_item_details_subject_model() -> None:
    """extract_item_details handles Subject pydantic models."""
    subject = Subject.model_construct(
        subject_key="SUBJ-99",
        subject_status="Screened",
        site_name="Site 101",
        keywords=[SubjectKeyword.model_construct(keyword_name="Cohort A")],
    )
    meta, variables = extract_item_details(subject)
    assert meta["subject_key"] == "SUBJ-99"
    assert meta["subject_status"] == "Screened"
    assert meta["site_name"] == "Site 101"
    assert variables == {}


def test_grid_initialization_and_drawing() -> None:
    """InteractiveDataGrid renders table headers, status indicators, and rows."""
    win = MockWindow(height=20, width=80)
    items = [
        {"ID": 1, "Subject": "S1", "Form": "DM", "Status": "Completed", "Created": "2024-01-01"},
        {"ID": 2, "Subject": "S2", "Form": "AE", "Status": "Pending", "Created": "2024-01-02"},
    ]
    grid = InteractiveDataGrid(
        win, items=items, fields=["ID", "Subject", "Form", "Status", "Created"]
    )
    grid.draw()

    text_content = " ".join(s[2] for s in win.strings)
    assert "iMednet Records Review" in text_content
    assert "Subject" in text_content
    assert "S1" in text_content
    assert "S2" in text_content
    assert "Row 1/2" in text_content


def test_grid_navigation_keys() -> None:
    """InteractiveDataGrid navigates selection with arrows, page keys, and home/end."""
    win = MockWindow(height=10, width=80)
    items = [{"ID": i, "Subject": f"S{i}", "Status": "Active"} for i in range(10)]
    grid = InteractiveDataGrid(win, items=items, fields=["ID", "Subject", "Status"])
    assert grid.selected_idx == 0

    # Down arrow
    grid._handle_normal_input(curses.KEY_DOWN)
    assert grid.selected_idx == 1

    # 'j' key
    grid._handle_normal_input(ord("j"))
    assert grid.selected_idx == 2

    # Up arrow
    grid._handle_normal_input(curses.KEY_UP)
    assert grid.selected_idx == 1

    # 'k' key
    grid._handle_normal_input(ord("k"))
    assert grid.selected_idx == 0

    # Cannot go above 0
    grid._handle_normal_input(curses.KEY_UP)
    assert grid.selected_idx == 0

    # Page Down
    grid._handle_normal_input(curses.KEY_NPAGE)
    assert grid.selected_idx > 0

    # End key
    grid._handle_normal_input(curses.KEY_END)
    assert grid.selected_idx == 9

    # Home key
    grid._handle_normal_input(curses.KEY_HOME)
    assert grid.selected_idx == 0


def test_grid_side_panel_toggle_and_inspection() -> None:
    """Pressing space opens the side panel displaying form variables."""
    win = MockWindow(height=20, width=100)
    items = [
        {"ID": 100, "Subject": "SUBJ-A", "Form": "VS", "Status": "Completed"},
    ]
    details = [
        Record.model_construct(
            record_id=100,
            subject_key="SUBJ-A",
            form_key="VS",
            record_status="Completed",
            record_data={"PULSE": 72, "TEMP": 98.6},
        )
    ]
    grid = InteractiveDataGrid(
        win, items=items, fields=["ID", "Subject", "Form", "Status"], details=details
    )

    # Initially closed
    assert grid.side_panel_open is False
    grid.draw()
    text_content = " ".join(s[2] for s in win.strings)
    assert "RECORD INSPECTION" not in text_content

    # Toggle open with Space
    grid._handle_normal_input(ord(" "))
    assert grid.side_panel_open is True
    grid.draw()
    text_open = " ".join(s[2] for s in win.strings)
    assert "RECORD INSPECTION" in text_open
    assert "RECORD METADATA" in text_open
    assert "SUBMISSION METADATA" not in text_open
    assert "[[/]]" not in text_open
    assert "[ ]/{ } Scroll" in text_open
    assert "[Esc] Close" in text_open
    assert "PULSE" in text_open
    assert "72" in text_open
    assert "TEMP" in text_open

    # Toggle closed with Space
    grid._handle_normal_input(ord(" "))
    assert grid.side_panel_open is False


def test_grid_instant_search_filtering() -> None:
    """Pressing '/' activates real-time filter prompt and updates visible rows immediately."""
    win = MockWindow(height=20, width=80)
    items = [
        {"ID": 1, "Subject": "SUBJ-ALPHA", "Form": "DM"},
        {"ID": 2, "Subject": "SUBJ-BETA", "Form": "VS"},
        {"ID": 3, "Subject": "SUBJ-GAMMA", "Form": "AE"},
    ]
    details = [
        {"record_data": {"note": "baseline"}},
        {"record_data": {"note": "followup"}},
        {"record_data": {"note": "adverse event observed"}},
    ]
    grid = InteractiveDataGrid(win, items=items, fields=["ID", "Subject", "Form"], details=details)

    # Press '/' to open search
    grid._handle_normal_input(ord("/"))
    assert grid.is_searching is True

    # Type 'beta'
    for char in "beta":
        grid._handle_search_input(ord(char))
    assert grid.search_query == "beta"
    assert len(grid.filtered_entries) == 1
    assert grid.filtered_entries[0][0]["Subject"] == "SUBJ-BETA"

    # Backspace twice -> 'be'
    grid._handle_search_input(curses.KEY_BACKSPACE)
    grid._handle_search_input(curses.KEY_BACKSPACE)
    assert grid.search_query == "be"
    assert len(grid.filtered_entries) == 1

    # Enter commits search
    grid._handle_search_input(10)
    assert grid.is_searching is False
    assert grid.search_query == "be"

    # Search by variable content in details: press '/' and type 'adverse'
    grid._handle_normal_input(ord("/"))
    grid.search_query = ""
    for char in "adverse":
        grid._handle_search_input(ord(char))
    assert len(grid.filtered_entries) == 1
    assert grid.filtered_entries[0][0]["Subject"] == "SUBJ-GAMMA"

    # Escape in normal mode clears filter
    grid._handle_search_input(10)  # exit search mode
    grid._handle_normal_input(27)  # clear filter
    assert grid.search_query == ""
    assert len(grid.filtered_entries) == 3


def test_grid_80x24_adaptive_notices_fit_43_and_79_columns() -> None:
    """80x24 header (43 cols split, 80 cols full) and status bar (79 cols) keep truncated/[a]/--all visible."""
    for label, fields in (
        ("records", ["ID", "Subject", "Form", "Status", "Created"]),
        (
            "record revisions",
            [f"col_{i}" for i in range(19)],
        ),
    ):
        win = MockWindow(height=24, width=80)
        rows = [{f: f"val-{idx}-{f}" for f in fields} for idx in range(100)]
        grid = InteractiveDataGrid(
            win,
            items=rows,
            fields=fields,
            label=label,
            status_notice=f"Showing first 100 {label} (truncated; pass --all or --limit for more)",
            on_load_all=list,
        )
        grid.draw()

        top_bar = "".join(text for y, _, text, _ in win.strings if y == 0)
        bottom_bar = "".join(text for y, _, text, _ in win.strings if y == 23)
        for bar in (top_bar, bottom_bar):
            assert "truncated" in bar.lower()
            assert "[a]" in bar
            assert "--all" in bar

        # Open side panel on 80x24 -> grid_limit = 43, bar_width = 79
        grid._handle_normal_input(" ")
        assert grid.side_panel_open is True
        grid.draw()

        panel_x = int(80 * 0.55)
        assert panel_x == 44
        split_top = "".join(text for y, x, text, _ in win.strings if y == 0 and x < panel_x)
        split_bottom = "".join(text for y, _, text, _ in win.strings if y == 23)
        assert len(split_top) <= 43
        assert len(split_bottom) <= 79
        for bar in (split_top, split_bottom):
            assert "truncated" in bar.lower()
            assert "[a]" in bar
            assert "--all" in bar
        assert "[[/]]" not in split_bottom
        assert "[ ]/{ } Scroll" in split_bottom
        assert "[Esc] Close" in split_bottom


def test_grid_load_all_key_search_miss_warning_and_sdk_error_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[a] renders loading status before fetch, warns on truncated search misses, and catches SDK errors."""
    from imednet.errors import ApiError

    win = MockWindow(height=24, width=80)
    initial_rows = [{"ID": i, "Subject": f"SUBJ-{i:04d}"} for i in range(1, 101)]
    remaining_rows = [{"ID": i, "Subject": f"SUBJ-{i:04d}"} for i in range(101, 251)]
    observed_pre_fetch_banners: list[str] = []

    def _load_more() -> list[dict[str, object]]:
        observed_pre_fetch_banners.append(" ".join(text for _, _, text, _ in win.strings))
        return remaining_rows

    grid = InteractiveDataGrid(
        win,
        items=initial_rows,
        fields=["ID", "Subject"],
        label="records",
        truncated=True,
        on_load_all=_load_more,
    )

    # During '/' search, 'a' stays literal and does not trigger on_load_all
    grid._handle_normal_input("/")
    for ch in "a-0150":
        grid._handle_search_input(ch)
    assert grid.search_query == "a-0150"
    assert observed_pre_fetch_banners == []

    # Search for unloaded item SUBJ-0150 shows partial-dataset warning on both full and split 80x24 views
    grid.search_query = "SUBJ-0150"
    grid.filter_entries()
    grid._handle_search_input("\n")
    assert len(grid.filtered_entries) == 0

    grid.draw()
    miss_full = " ".join(text for y, _, text, _ in win.strings if 3 <= y < 23)
    assert "partial" in miss_full.lower() or "truncated" in miss_full.lower()
    assert "[a]" in miss_full
    assert "--all" in miss_full

    grid._handle_normal_input(" ")  # Split view (grid_limit=43) wraps warning without clipping cues
    grid.draw()
    miss_split = " ".join(text for y, x, text, _ in win.strings if 3 <= y < 23 and x < 44)
    assert "truncated" in miss_split.lower()
    assert "[a]" in miss_split
    assert "--all" in miss_split
    grid._handle_normal_input("\x1b")  # Close panel while keeping search_query="SUBJ-0150"
    assert grid.side_panel_open is False
    assert grid.search_query == "SUBJ-0150"

    # Pressing 'a' renders loading notice before fetching, appends 150 rows, and matches SUBJ-0150
    grid._handle_normal_input("a")
    assert len(observed_pre_fetch_banners) == 1
    assert "Loading all records..." in observed_pre_fetch_banners[0]
    assert len(grid.all_entries) == 250
    assert grid.truncated is False
    assert len(grid.filtered_entries) == 1
    assert grid.filtered_entries[0][0]["Subject"] == "SUBJ-0150"

    # Verify SDK exceptions during [a] are caught cleanly in curses with secret redaction
    monkeypatch.setenv("IMEDNET_API_KEY", "super-secret-api-key")  # pragma: allowlist secret

    def _failing_loader() -> list[dict[str, object]]:
        raise ApiError("Upstream 503 for token super-secret-api-key")

    err_grid = InteractiveDataGrid(
        win,
        items=initial_rows,
        fields=["ID", "Subject"],
        label="records",
        truncated=True,
        on_load_all=_failing_loader,
    )
    err_grid._handle_normal_input("a")
    err_grid.draw()
    rendered_err = " ".join(text for _, _, text, _ in win.strings)
    assert "Load all failed:" in rendered_err
    assert "super-secret-api-key" not in rendered_err
    assert "********" in rendered_err
    assert err_grid.truncated is True
    assert len(err_grid.all_entries) == 100


def test_grid_side_panel_overflow_cues_and_esc_precedence() -> None:
    """Overflowing side panel renders Lines X-Y of Z with ▲/▼ on max_y-2 and Esc closes panel before filter."""
    from imednet.cli.utils.output import _display_width

    win = MockWindow(height=24, width=80)
    many_vars = {f"VAR_{i:02d}": f"Value {i}" for i in range(1, 26)}
    rec = Record.model_construct(
        record_id=501,
        subject_key="SUBJ-501",
        form_key="LABS",
        record_status="Completed",
        record_data=many_vars,
    )
    grid = InteractiveDataGrid(
        win,
        items=[{"ID": 501, "Subject": "SUBJ-501", "Form": "LABS", "Status": "Completed"}],
        fields=["ID", "Subject", "Form", "Status"],
        details=[rec],
    )

    # Apply active filter, exit search mode, and open panel
    grid._handle_normal_input("/")
    for ch in "SUBJ-501":
        grid._handle_search_input(ch)
    grid._handle_search_input(10)
    grid._handle_normal_input(" ")
    assert grid.side_panel_open is True
    assert grid.search_query == "SUBJ-501"

    panel_x = int(80 * 0.55)
    content_x = panel_x + 2
    content_w = max(10, (80 - panel_x) - 3)

    # At top of overflowing panel: row max_y - 2 (22) shows Lines 1-19 of Z with ▼ only
    grid.draw()
    cue_top = [text for y, x, text, _ in win.strings if y == 22 and x == content_x]
    assert len(cue_top) == 1
    assert _display_width(cue_top[0]) == content_w
    assert "Lines 1-19 of " in cue_top[0]
    assert "▼" in cue_top[0]
    assert "▲" not in cue_top[0]

    # Scroll down one line with ']': both ▲ and ▼ appear
    grid._handle_normal_input("]")
    grid.draw()
    cue_mid = [text for y, x, text, _ in win.strings if y == 22 and x == content_x][0]
    assert "Lines 2-20 of " in cue_mid
    assert "▲" in cue_mid
    assert "▼" in cue_mid

    # Scroll past bottom: clamps at max_scroll and shows ▲ without ▼
    for _ in range(50):
        grid._handle_normal_input("]")
    grid.draw()
    cue_bottom = [text for y, x, text, _ in win.strings if y == 22 and x == content_x][0]
    assert "▲" in cue_bottom
    assert "▼" not in cue_bottom
    # Single '[' immediately scrolls up by 1 because downward scroll clamped at max_scroll
    bottom_scroll = grid.side_panel_scroll
    grid._handle_normal_input("[")
    assert grid.side_panel_scroll == bottom_scroll - 1

    # Reset to top and verify '{' and '}' step by visible_slots (max(1, 24 - 5) == 19)
    grid.side_panel_scroll = 0
    grid._handle_normal_input("}")
    assert grid.side_panel_scroll == min(bottom_scroll, 19)
    grid.draw()
    cue_page = [text for y, x, text, _ in win.strings if y == 22 and x == content_x][0]
    assert f"Lines {grid.side_panel_scroll + 1}-" in cue_page

    # First Esc closes side panel while preserving search_query; second Esc clears search_query
    grid._handle_normal_input(27)
    assert grid.side_panel_open is False
    assert grid.search_query == "SUBJ-501"

    # When side_panel_open is False, '{' and '}' are ignored
    grid._handle_normal_input("}")
    assert grid.side_panel_scroll == 0
    grid._handle_normal_input("{")
    assert grid.side_panel_scroll == 0

    grid._handle_normal_input(27)
    assert grid.search_query == ""


def test_grid_side_panel_brace_paging_resize_clamping_and_acronym_labels() -> None:
    """'{' and '}' step by visible_slots, clamp before initial draw or after KEY_RESIZE, stay literal in '/', and preserve ID/OID/URL/UTC labels."""
    win = MockWindow(height=24, width=80)
    many_vars = {f"VAR_{i:02d}": f"Value {i}" for i in range(1, 50)}
    rec = Record.model_construct(
        record_id=701,
        record_oid="REC-OID-701",
        subject_oid="SUBJ-OID-701",
        subject_key="SUBJ-701",
        form_key="VITALS",
        record_status="Completed",
        record_data=many_vars,
    )
    grid = InteractiveDataGrid(
        win,
        items=[
            {
                "record_id": 701,
                "record_oid": "REC-OID-701",
                "result_url": "https://example.test/701",
                "synced_utc": "2026-01-01T00:00:00Z",
            }
        ],
        fields=["record_id", "record_oid", "result_url", "synced_utc"],
        label="records",
        details=[rec],
    )

    # Open side panel WITHOUT calling draw() first (_side_panel_max_scroll is None)
    grid._handle_normal_input(" ")
    assert grid.side_panel_open is True
    assert grid._side_panel_max_scroll is None

    # On 80x24, visible_slots == max(1, 24 - 5) == 19
    grid._handle_normal_input("}")
    assert grid.side_panel_scroll == 19
    assert grid._side_panel_max_scroll is not None
    expected_max = grid._side_panel_max_scroll
    assert expected_max > 38

    grid._handle_normal_input("}")
    assert grid.side_panel_scroll == 38

    # Repeated '}' clamps cleanly at max_scroll even without draw()
    for _ in range(5):
        grid._handle_normal_input("}")
    assert grid.side_panel_scroll == expected_max

    # Single '{' steps back a full 19-line page from max_scroll
    grid._handle_normal_input("{")
    assert grid.side_panel_scroll == expected_max - 19

    # Simulate KEY_RESIZE to a taller window where max_scroll shrinks below current scroll
    win.height = 60
    grid._side_panel_max_scroll = None
    grid.side_panel_scroll = 99
    grid._handle_normal_input("}")
    tall_max = grid._side_panel_max_scroll
    assert tall_max is not None
    assert grid.side_panel_scroll == tall_max

    # Narrow terminal (24 <= width < 50) opens full-width detail modal and scrolls cleanly
    win.width = 40
    grid._side_panel_max_scroll = None
    grid.side_panel_scroll = 0
    grid._handle_normal_input("}")
    assert grid._side_panel_max_scroll is not None
    assert grid._side_panel_max_scroll > 0
    assert grid.side_panel_scroll == grid._side_panel_max_scroll

    # Below 24 columns (too small for grid or modal) resolves max_scroll to 0
    win.width = 20
    grid._side_panel_max_scroll = None
    grid.side_panel_scroll = 0
    grid._handle_normal_input("}")
    assert grid._side_panel_max_scroll == 0
    assert grid.side_panel_scroll == 0

    win.width = 80
    win.height = 24
    grid._side_panel_max_scroll = None
    grid.side_panel_scroll = 0
    grid.draw()

    # Verify uppercase ID, OID, URL, and UTC labels in table headers and side panel
    header_text = "".join(text for y, x, text, _ in win.strings if y == 1 and x < 44)
    assert "Record ID" in header_text
    assert "Record OID" in header_text

    panel_lines = "\n".join(line for line, _ in grid._build_side_panel_lines(content_w=33))
    assert "Record ID: 701" in panel_lines
    assert "Record OID: REC-OID-701" in panel_lines
    assert "Subject OID: SUBJ-OID-701" in panel_lines

    # During '/' search input, '{' and '}' remain literal characters without scrolling panel
    grid.side_panel_scroll = 19
    grid._handle_normal_input("/")
    for ch in "{test}":
        grid._handle_search_input(ch)
    assert grid.search_query == "{test}"
    assert grid._side_panel_max_scroll is None  # filter_entries resets scroll for new match set
    assert grid.side_panel_scroll == 0


def test_grid_status_colors_high_contrast(monkeypatch: pytest.MonkeyPatch) -> None:
    """Grid binds >= 7:1 foreground-and-background high-contrast pairs across 256-color and 16-color terminals."""
    win = MockWindow()
    items = [{"ID": 1, "Status": "Completed"}]
    grid_normal = InteractiveDataGrid(
        win, items=items, fields=["ID", "Status"], is_high_contrast=False
    )
    grid_normal.color_attrs = {"green": 10, "hc_success": 20}
    assert grid_normal._get_status_attr("Completed") == 10

    grid_hc = InteractiveDataGrid(win, items=items, fields=["ID", "Status"], is_high_contrast=True)
    grid_hc.color_attrs = {
        "green": 10,
        "hc_success": 20,
        "hc_warning": 21,
        "hc_danger": 22,
    }
    assert grid_hc._get_status_attr("Completed") == 20
    assert grid_hc._get_status_attr("Pending") == 21
    assert grid_hc._get_status_attr("Failed") == 22

    # Verify _setup_curses initializes custom RGB pairs when COLORS >= 256 and can_change_color() is True
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("COLORTERM", raising=False)
    init_pairs_rgb: list[tuple[int, int, int]] = []
    init_colors_rgb: list[tuple[int, int, int, int]] = []
    with (
        patch("curses.has_colors", return_value=True),
        patch("curses.start_color"),
        patch("curses.use_default_colors"),
        patch("curses.COLORS", 256, create=True),
        patch("curses.can_change_color", return_value=True, create=True),
        patch(
            "curses.init_color", side_effect=lambda i, r, g, b: init_colors_rgb.append((i, r, g, b))
        ),
        patch("curses.init_pair", side_effect=lambda p, fg, bg: init_pairs_rgb.append((p, fg, bg))),
        patch("curses.color_pair", side_effect=lambda p: p * 100),
    ):
        g_rgb = InteractiveDataGrid(
            win, items=items, fields=["ID", "Status"], is_high_contrast=True
        )
        assert (250, 0, 0, 0) in init_colors_rgb
        assert (251, 0, 1000, 400) in init_colors_rgb
        assert (252, 1000, 1000, 0) in init_colors_rgb
        assert (253, 1000, 600, 1000) in init_colors_rgb
        assert (7, 251, 250) in init_pairs_rgb
        assert (8, 252, 250) in init_pairs_rgb
        assert (9, 253, 250) in init_pairs_rgb
        assert g_rgb._get_status_attr("Active") == (700 | curses.A_BOLD)
        assert g_rgb._get_status_attr("Running") == (800 | curses.A_BOLD)
        assert g_rgb._get_status_attr("Error") == (900 | curses.A_BOLD | curses.A_UNDERLINE)

    # Verify _setup_curses falls back to xterm-256 cube indices when can_change_color() is False
    init_pairs_256: list[tuple[int, int, int]] = []
    with (
        patch("curses.has_colors", return_value=True),
        patch("curses.start_color"),
        patch("curses.use_default_colors"),
        patch("curses.COLORS", 256, create=True),
        patch("curses.can_change_color", return_value=False, create=True),
        patch("curses.init_pair", side_effect=lambda p, fg, bg: init_pairs_256.append((p, fg, bg))),
        patch("curses.color_pair", side_effect=lambda p: p * 100),
    ):
        InteractiveDataGrid(win, items=items, fields=["ID", "Status"], is_high_contrast=True)
        assert (7, 47, 16) in init_pairs_256
        assert (8, 226, 16) in init_pairs_256
        assert (9, 213, 16) in init_pairs_256

    # Verify _setup_curses binds explicit black-and-white pairs on 16-color terminals (never -1 background)
    monkeypatch.setenv("TERM", "xterm-16color")
    init_pairs_16: list[tuple[int, int, int]] = []
    with (
        patch("curses.has_colors", return_value=True),
        patch("curses.start_color"),
        patch("curses.use_default_colors"),
        patch("curses.COLORS", 16, create=True),
        patch("curses.init_pair", side_effect=lambda p, fg, bg: init_pairs_16.append((p, fg, bg))),
        patch("curses.color_pair", side_effect=lambda p: p * 100),
    ):
        g_16 = InteractiveDataGrid(win, items=items, fields=["ID", "Status"], is_high_contrast=True)
        assert (7, 15, curses.COLOR_BLACK) in init_pairs_16
        assert (8, curses.COLOR_BLACK, 15) in init_pairs_16
        assert (9, 15, curses.COLOR_BLACK) in init_pairs_16
        assert g_16._get_status_attr("Pending") == 800


def test_grid_exit_on_q() -> None:
    """Pressing 'q' or 'Q' signals exit."""
    win = MockWindow()
    items = [{"ID": 1}]
    grid = InteractiveDataGrid(win, items=items, fields=["ID"])
    assert grid._handle_normal_input(ord("q")) is True
    assert grid._handle_normal_input(ord("Q")) is True


def test_run_interactive_grid_wrapper() -> None:
    """run_interactive_grid wraps grid in curses.wrapper and handles curses.error gracefully."""
    items = [{"ID": 1, "Subject": "S1"}]
    with patch("curses.wrapper") as mock_wrapper:
        assert run_interactive_grid(items=items, fields=["ID", "Subject"]) is True
        mock_wrapper.assert_called_once()

    # When curses.wrapper raises curses.error
    with patch("curses.wrapper", side_effect=curses.error("Setup failed")):
        assert run_interactive_grid(items=items, fields=["ID", "Subject"]) is False


def test_display_list_interactive_mode() -> None:
    """display_list launches interactive grid when interactive=True."""
    items = [{"ID": 1, "Subject": "S1"}]
    with patch("imednet.cli.utils.grid.run_interactive_grid", return_value=True) as mock_run:
        display_list(items, "records", interactive=True)
        mock_run.assert_called_once()


def test_display_list_non_interactive_fallback(capfd: pytest.CaptureFixture[str]) -> None:
    """display_list emits standard table without launching curses when interactive=False."""
    items = [{"ID": 1, "Subject": "S1"}]
    with patch("imednet.cli.utils.grid.run_interactive_grid") as mock_run:
        display_list(items, "records", interactive=False)
        mock_run.assert_not_called()
        captured = capfd.readouterr()
        assert "Found 1 records:" in captured.out
        assert "S1" in captured.out


def test_records_list_cli_interactive(monkeypatch: pytest.MonkeyPatch) -> None:
    """Invoking 'records list' in interactive terminal invokes run_interactive_grid with full details."""
    from imednet import cli

    rec = Record.model_construct(
        record_id=42,
        subject_key="S-42",
        form_key="DM",
        record_status="Active",
        record_data={"AGE": 55},
    )

    mock_sdk = MagicMock()
    mock_sdk.records.list.return_value = [rec]
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", lambda: mock_sdk)
    monkeypatch.setattr("imednet.cli.utils.grid.is_interactive_terminal", lambda: True)

    with patch("imednet.cli.utils.grid.run_interactive_grid", return_value=True) as mock_grid:
        cli.app(["records", "list", "STUDY"])
        mock_grid.assert_called_once()
        _, kwargs = mock_grid.call_args
        assert kwargs["label"] == "records"
        assert kwargs["details"] == [rec]
        assert kwargs["items"][0]["ID"] == 42


def test_subjects_list_cli_interactive(monkeypatch: pytest.MonkeyPatch) -> None:
    """Invoking 'subjects list' in interactive terminal invokes run_interactive_grid with full details."""
    from imednet import cli

    subj = Subject.model_construct(
        subject_key="S-99",
        subject_status="Screened",
        site_name="Site 1",
        keywords=[],
    )

    mock_sdk = MagicMock()
    mock_sdk.subjects.list.return_value = [subj]
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", lambda: mock_sdk)
    monkeypatch.setattr("imednet.cli.utils.grid.is_interactive_terminal", lambda: True)

    with patch("imednet.cli.utils.grid.run_interactive_grid", return_value=True) as mock_grid:
        cli.app(["subjects", "list", "STUDY"])
        mock_grid.assert_called_once()
        _, kwargs = mock_grid.call_args
        assert kwargs["label"] == "subjects"
        assert kwargs["details"] == [subj]
        assert kwargs["items"][0]["subject_key"] == "S-99"


def test_grid_unavailable_when_curses_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """When curses is None, is_interactive_terminal and run_interactive_grid return False."""
    import imednet.cli.utils.grid as grid_mod

    monkeypatch.setattr(grid_mod, "curses", None)
    assert grid_mod.is_interactive_terminal() is False
    assert grid_mod.run_interactive_grid([], []) is False
    # safe_addstr is a no-op
    grid_mod.safe_addstr(MockWindow(), 0, 0, "test")
    # InteractiveDataGrid raises RuntimeError
    with pytest.raises(RuntimeError, match="curses module, which is unavailable"):
        grid_mod.InteractiveDataGrid(MockWindow(), items=[], fields=[])


def test_cli_help_without_curses(monkeypatch: pytest.MonkeyPatch) -> None:
    """CLI --help succeeds without error even when curses is unavailable."""
    import imednet.cli.utils.grid as grid_mod
    from imednet import cli

    monkeypatch.setattr(grid_mod, "curses", None)
    with pytest.raises(SystemExit) as exc_info:
        cli.app(["--help"])
    assert exc_info.value.code == 0


def test_display_list_fallback_when_curses_none(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """display_list falls back to plain table when curses is unavailable, even in a TTY."""
    import imednet.cli.utils.grid as grid_mod

    monkeypatch.setattr(grid_mod, "curses", None)
    with (
        patch("sys.stdout.isatty", return_value=True),
        patch("sys.stdin.isatty", return_value=True),
        patch.dict("os.environ", {"TERM": "xterm-256color"}),
    ):
        items = [{"ID": 10, "Status": "Active"}]
        display_list(items, "records")
        captured = capfd.readouterr()
        assert "Found 1 records:" in captured.out
        assert "Active" in captured.out


def test_records_list_cli_fallback_when_curses_none(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """records list falls back to plain table when curses is unavailable."""
    import imednet.cli.utils.grid as grid_mod
    from imednet import cli

    monkeypatch.setattr(grid_mod, "curses", None)
    with (
        patch("sys.stdout.isatty", return_value=True),
        patch("sys.stdin.isatty", return_value=True),
        patch.dict("os.environ", {"TERM": "xterm-256color"}),
    ):
        rec = Record.model_construct(
            record_id=101,
            subject_key="S-101",
            form_key="VS",
            record_status="Active",
            record_data={"SYSBP": 120},
        )
        mock_sdk = MagicMock()
        mock_sdk.records.list.return_value = [rec]
        monkeypatch.setattr("imednet.cli.utils.context.get_sdk", lambda: mock_sdk)

        cli.app(["records", "list", "STUDY"])
        captured = capfd.readouterr()
        assert "Found 1 records:" in captured.out
        assert "S-101" in captured.out


def test_records_list_cli_json_when_curses_none(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """records list with --format json succeeds without curses."""
    import json

    import imednet.cli.utils.grid as grid_mod
    from imednet import cli

    monkeypatch.setattr(grid_mod, "curses", None)
    rec = Record.model_construct(
        record_id=101,
        subject_key="S-101",
        form_key="VS",
        record_status="Active",
        record_data={"SYSBP": 120},
    )
    mock_sdk = MagicMock()
    mock_sdk.records.list.return_value = [rec]
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", lambda: mock_sdk)

    cli.app(["records", "list", "STUDY", "--format", "json"])
    captured = capfd.readouterr()
    payload = json.loads(captured.out)
    assert payload["schemaVersion"] == "1.0"
    assert payload["resource"] == "records"
    assert payload["count"] == 1


def test_subjects_list_cli_fallback_when_curses_none(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """subjects list falls back to plain table when curses is unavailable."""
    import imednet.cli.utils.grid as grid_mod
    from imednet import cli

    monkeypatch.setattr(grid_mod, "curses", None)
    with (
        patch("sys.stdout.isatty", return_value=True),
        patch("sys.stdin.isatty", return_value=True),
        patch.dict("os.environ", {"TERM": "xterm-256color"}),
    ):
        subj = Subject.model_construct(
            subject_key="S-202",
            subject_status="Active",
            site_name="Site A",
            keywords=[],
        )
        mock_sdk = MagicMock()
        mock_sdk.subjects.list.return_value = [subj]
        monkeypatch.setattr("imednet.cli.utils.context.get_sdk", lambda: mock_sdk)

        cli.app(["subjects", "list", "STUDY"])
        captured = capfd.readouterr()
        assert "Found 1 subjects:" in captured.out
        assert "S-202" in captured.out


def test_subjects_list_cli_json_when_curses_none(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """subjects list with --format json succeeds without curses."""
    import json

    import imednet.cli.utils.grid as grid_mod
    from imednet import cli

    monkeypatch.setattr(grid_mod, "curses", None)
    subj = Subject.model_construct(
        subject_key="S-202",
        subject_status="Active",
        site_name="Site A",
        keywords=[],
    )
    mock_sdk = MagicMock()
    mock_sdk.subjects.list.return_value = [subj]
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", lambda: mock_sdk)

    cli.app(["subjects", "list", "STUDY", "--format", "json"])
    captured = capfd.readouterr()
    payload = json.loads(captured.out)
    assert payload["schemaVersion"] == "1.0"
    assert payload["resource"] == "subjects"
    assert payload["count"] == 1


def test_display_list_defaults_details_to_full_items() -> None:
    """display_list forwards original items as details when details=None so non-summary attributes survive."""
    from imednet.models.forms import Form

    form = Form.model_construct(
        study_key="ST-1",
        form_id=10,
        form_key="DM",
        form_name="Demographics",
        form_type="Standard",
        disabled=False,
        epro_form=False,
        revision=0,
    )
    with patch("imednet.cli.utils.grid.run_interactive_grid", return_value=True) as mock_run:
        display_list(
            [form],
            "forms",
            fields=["form_id", "form_key"],
            interactive=True,
        )
        mock_run.assert_called_once()
        _, kwargs = mock_run.call_args
        assert kwargs["items"] == [{"form_id": 10, "form_key": "DM"}]
        assert kwargs["details"] == [form]


@pytest.mark.parametrize(
    ("argv", "sdk_setup", "expected_label"),
    [
        (["studies", "list"], "studies", "studies"),
        (["sites", "list", "STUDY"], "sites", "sites"),
        (["forms", "list", "STUDY"], "forms", "forms"),
        (["intervals", "list", "STUDY"], "intervals", "intervals"),
        (["variables", "list", "STUDY"], "variables", "variables"),
        (["visits", "list", "STUDY"], "visits", "visits"),
        (["queries", "list", "STUDY"], "queries", "queries"),
        (["record-revisions", "list", "STUDY"], "record_revisions", "record revisions"),
        (["codings", "list", "STUDY"], "codings", "codings"),
        (["users", "list", "STUDY"], "users", "users"),
    ],
)
def test_all_cli_list_commands_forward_full_details(
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    sdk_setup: str,
    expected_label: str,
) -> None:
    """Every CLI list command forwards full SDK domain models via details to run_interactive_grid."""
    from imednet import cli
    from imednet.models.studies import Study

    sentinel_model = Study.model_construct(
        study_key="STUDY",
        study_id=99,
        study_name=" Oncology Trial ",
        study_description="Hidden non-summary attribute",
        study_type="Phase II",
        sponsor_key="SPONSOR",
    )
    mock_sdk = MagicMock()
    getattr(mock_sdk, sdk_setup).list.return_value = [sentinel_model]
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", lambda: mock_sdk)
    monkeypatch.setattr("imednet.cli.utils.grid.is_interactive_terminal", lambda: True)

    with patch("imednet.cli.utils.grid.run_interactive_grid", return_value=True) as mock_grid:
        cli.app(argv)
        mock_grid.assert_called_once()
        _, kwargs = mock_grid.call_args
        assert kwargs["label"] == expected_label
        assert kwargs["details"] == [sentinel_model]


@pytest.mark.parametrize("subcmd", ["status", "wait"])
def test_jobs_cli_commands_forward_full_details(
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    subcmd: str,
) -> None:
    """jobs status and jobs wait forward details=[job] with interactive=False static output."""
    from imednet import cli
    from imednet.models.jobs import JobState, JobStatus

    job = JobStatus(
        batch_id="BATCH-1",
        job_id="JOB-1",
        state=JobState.COMPLETED,
        progress=0,
        result_url="https://example.test/results/1",
        results={"processed": 0, "errors": []},
    )
    mock_sdk = MagicMock()
    mock_sdk.get_job.return_value = job
    mock_sdk.poll_job.return_value = job
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", lambda: mock_sdk)
    monkeypatch.setattr("imednet.cli.utils.grid.is_interactive_terminal", lambda: True)

    with (
        patch("imednet.cli.jobs.display_list", wraps=display_list) as spy_display,
        patch("imednet.cli.utils.grid.run_interactive_grid", return_value=True) as mock_grid,
    ):
        cli.app(["jobs", subcmd, "STUDY", "BATCH-1"])
        spy_display.assert_called_once()
        args, kwargs = spy_display.call_args
        assert args[1] == "jobs"
        assert kwargs["details"] == [job]
        assert kwargs["interactive"] is False
        mock_grid.assert_not_called()
        captured = capfd.readouterr()
        assert "BATCH-1" in captured.out


def test_enum_unwrapping_and_nested_search_indexing() -> None:
    """_format_cell_value unwraps Enum.value and filter_entries indexes nested collections and enums."""
    from imednet.cli.utils.output import _format_cell_value
    from imednet.models.queries import Query, QueryComment, QueryStatus
    from imednet.models.users import Role, User

    assert _format_cell_value(QueryStatus.OPEN) == "OPEN"
    assert _format_cell_value([QueryStatus.OPEN, QueryStatus.CLOSED]) == "OPEN, CLOSED"

    win = MockWindow(height=20, width=100)
    q1 = Query.model_construct(
        annotation_id=1,
        description="Systolic check",
        subject_key="S-1",
        status=QueryStatus.OPEN,
        query_comments=[
            QueryComment.model_construct(
                sequence=0,
                closed=False,
                user="monitor_jane",
                comment="Verify cuff size",
            )
        ],
    )
    q2 = Query.model_construct(
        annotation_id=2,
        description="Lab date",
        subject_key="S-2",
        status=QueryStatus.ANSWERED,
        query_comments=[],
    )
    items = [
        {"description": "Systolic check", "subject_key": "S-1"},
        {"description": "Lab date", "subject_key": "S-2"},
    ]
    grid = InteractiveDataGrid(
        win,
        items=items,
        fields=["description", "subject_key"],
        label="queries",
        details=[q1, q2],
    )

    # Search nested QueryComment text
    grid.search_query = "cuff size"
    grid.filter_entries()
    assert len(grid.filtered_entries) == 1
    assert grid.filtered_entries[0][0]["subject_key"] == "S-1"

    # Search unwrapped Enum status value
    grid.search_query = "answered"
    grid.filter_entries()
    assert len(grid.filtered_entries) == 1
    assert grid.filtered_entries[0][0]["subject_key"] == "S-2"

    # Search nested Role inside User
    user = User.model_construct(
        user_id="U-1",
        login="asmith",
        first_name="Alice",
        last_name="Smith",
        email="alice@example.com",
        user_active_in_study=False,
        roles=[
            Role.model_construct(role_id="R-9", name="Biostatistician", level=0, inactive=False)
        ],
    )
    user_grid = InteractiveDataGrid(
        win,
        items=[{"user_id": "U-1", "login": "asmith"}],
        fields=["user_id", "login"],
        label="users",
        details=[user],
    )
    user_grid.search_query = "biostatistician"
    user_grid.filter_entries()
    assert len(user_grid.filtered_entries) == 1


def test_side_panel_renders_falsy_and_nested_collections_with_entity_headers() -> None:
    """_draw_side_panel preserves False, 0, list, and dict values and shows entity-specific headers."""
    from imednet.models.jobs import JobState, JobStatus
    from imednet.models.users import Role, User

    win = MockWindow(height=28, width=100)
    user = User.model_construct(
        user_id="U-7",
        login="inactive_reviewer",
        first_name="Bob",
        last_name="Jones",
        email="bob@example.com",
        user_active_in_study=False,
        roles=[Role.model_construct(role_id="R-0", name="Data Manager", level=0, inactive=False)],
    )
    grid = InteractiveDataGrid(
        win,
        items=[{"user_id": "U-7", "login": "inactive_reviewer"}],
        fields=["user_id", "login"],
        label="users",
        details=[user],
    )
    grid._handle_normal_input(ord(" "))
    grid.draw()

    panel_text = " ".join(s[2] for s in win.strings)
    assert "USERS DETAILS" in panel_text
    assert "USERS METADATA" in panel_text
    assert "FORM VARIABLES" not in panel_text
    assert "User Active In Study: No" in panel_text
    assert "Data Manager" in panel_text
    assert "level: 0" in panel_text
    assert "inactive: No" in panel_text

    # Verify dict and 0 progress on JobStatus
    job = JobStatus(
        batch_id="B-0",
        job_id="J-0",
        state=JobState.PENDING,
        progress=0,
        results={"updated_count": 0, "retryable": False, "warnings": []},
    )
    job_grid = InteractiveDataGrid(
        win,
        items=[{"batch_id": "B-0", "state": JobState.PENDING, "progress": 0}],
        fields=["batch_id", "state", "progress"],
        label="jobs",
        details=[job],
    )
    job_grid._handle_normal_input(ord(" "))
    job_grid.draw()
    job_panel_text = " ".join(s[2] for s in win.strings)
    assert "JOBS DETAILS" in job_panel_text
    assert "JOBS METADATA" in job_panel_text
    assert "State: PENDING" in job_panel_text
    assert "Progress: 0" in job_panel_text
    assert "updated_count: 0" in job_panel_text
    assert "retryable: No" in job_panel_text
    assert "warnings: []" in job_panel_text


def test_horizontal_scrolling_and_literal_search_keys() -> None:
    """KEY_LEFT, KEY_RIGHT, h, and l scroll columns in normal mode while / search keeps h and l literal."""
    from imednet.models.record_revisions import RecordRevision

    rev = RecordRevision.model_construct(
        study_key="STUDY-A",
        record_revision_id=5001,
        record_id=101,
        record_revision=0,
        data_revision=0,
        record_status="Active",
        subject_id=11,
        subject_key="SUBJ-001",
        site_id=2,
        form_key="VITALS",
        interval_id=3,
        deleted=False,
        date_created="2025-01-01",
        reason_for_change="Initial entry",
        record_oid="OID-101",
        role="Investigator",
        subject_oid="SOID-1",
        user="dr_house",
        last_updated="2025-01-02",
    )
    row = rev.model_dump()
    fields = list(row.keys())
    assert len(fields) == 19

    win = MockWindow(height=24, width=80)
    grid = InteractiveDataGrid(
        win,
        items=[row],
        fields=fields,
        label="record revisions",
        details=[rev],
    )
    grid.draw()

    # Initial offset shows full readable headers, never 4-char crushed stubs
    header_row = "".join(s[2] for s in win.strings if s[0] == 1)
    assert "Study Key" in header_row
    assert "Record Revision ID" in header_row
    assert "Last Updated" not in header_row

    # Scroll right with KEY_RIGHT and 'l'
    grid._handle_normal_input(curses.KEY_RIGHT)
    assert grid.col_offset == 1
    grid._handle_normal_input(ord("l"))
    assert grid.col_offset == 2

    # Scroll left with 'h' and KEY_LEFT
    grid._handle_normal_input(ord("h"))
    assert grid.col_offset == 1
    grid._handle_normal_input(curses.KEY_LEFT)
    assert grid.col_offset == 0
    grid._handle_normal_input(curses.KEY_LEFT)
    assert grid.col_offset == 0

    # Entering '/' search keeps 'h' and 'l' literal without scrolling columns
    grid._handle_normal_input(curses.KEY_RIGHT)
    assert grid.col_offset == 1
    grid._handle_normal_input(ord("/"))
    for ch in "hl":
        grid._handle_search_input(ord(ch))
    assert grid.search_query == "hl"
    assert grid.col_offset == 1
    grid._handle_search_input(10)  # Exit search
    grid._handle_normal_input(27)  # Clear filter

    # Scroll all the way to the rightmost attributes
    for _ in range(30):
        grid._handle_normal_input(curses.KEY_RIGHT)
    grid.draw()
    right_headers = "".join(s[2] for s in win.strings if s[0] == 1)
    assert "Last Updated" in right_headers
    assert "User" in right_headers


def test_record_revision_80_col_side_panel_strict_clipping_and_clamping() -> None:
    """19-attribute RecordRevision on 80-col terminal clips strictly before panel_x and clamps col_offset."""
    from imednet.models.record_revisions import RecordRevision

    rev = RecordRevision.model_construct(
        study_key="STUDY-LONG-KEY",
        record_revision_id=9001,
        record_id=202,
        record_revision=0,
        data_revision=0,
        record_status="Completed",
        subject_id=44,
        subject_key="SUBJ-044",
        site_id=5,
        form_key="AE_LOG",
        interval_id=0,
        deleted=False,
        date_created="2025-02-01",
        reason_for_change="Verified source",
        record_oid="REC-OID-202",
        role="Coordinator",
        subject_oid="SUBJ-OID-044",
        user="coord_lee",
        last_updated="2025-02-02",
    )
    row = rev.model_dump()
    fields = list(row.keys())

    win = MockWindow(height=24, width=80)
    grid = InteractiveDataGrid(
        win,
        items=[row],
        fields=fields,
        label="record revisions",
        details=[rev],
    )

    # Open side panel with Space on 80-col terminal (panel_x = int(80 * 0.55) = 44)
    grid.col_offset = 99  # Out-of-bounds offset should clamp when Space opens
    grid._handle_normal_input(ord(" "))
    assert grid.side_panel_open is True
    assert 0 <= grid.col_offset < len(fields)

    # Reset to col_offset 0 and draw to verify strict clipping before panel_x=44
    grid.col_offset = 0
    grid.draw()

    panel_x = int(80 * 0.55)
    assert panel_x == 44

    # Every write starting in the grid region (x < panel_x, rows 0..height-2) must end strictly before panel_x
    for y, x, text, _ in win.strings:
        assert x + len(text) <= 80
        if y < win.height - 1 and x < panel_x:
            assert x + len(text) < panel_x, (
                f"Grid write on row {y} bled into panel_x={panel_x}: x={x}, text={text!r}"
            )

    # Divider column is intact across all viewport rows
    dividers = [s for s in win.strings if 1 <= s[0] < win.height - 1 and s[1] == panel_x]
    assert len(dividers) == win.height - 2
    assert all(s[2].startswith("│") for s in dividers)

    # Side panel displays RecordRevision details including falsy 0, False, and uppercase ID/OID labels
    panel_strings = " ".join(s[2] for s in win.strings if s[1] >= panel_x)
    assert "RECORD REVISIONS DETAILS" in panel_strings
    assert "Record Revision ID: 9001" in panel_strings
    assert "Record Revision: 0" in panel_strings
    assert "Data Revision: 0" in panel_strings
    assert "Deleted: No" in panel_strings

    # Scroll to max offset with side panel open, then widen terminal and verify clamping on resize
    for _ in range(30):
        grid._handle_normal_input(ord("l"))
    narrow_offset = grid.col_offset
    assert narrow_offset > 0

    win.width = 400  # Partially wider viewport clamps col_offset down
    grid.draw()
    assert 0 < grid.col_offset < narrow_offset

    win.width = 500  # Wide enough for all 19 columns to fit in 55% grid pane
    grid.draw()
    assert grid.col_offset == 0


def test_narrow_24_char_viewport_clips_wide_single_attribute_before_panel_x() -> None:
    """Narrow ~24-char grid viewports clip single wide attributes cleanly without bleeding into panel_x."""
    # At width=50 with side panel open, grid_width = max(24, int(50 * 0.55)) = 27, grid_limit = 26
    win_split = MockWindow(height=15, width=50)
    wide_val = "VERY_WIDE_CLINICAL_ATTRIBUTE_VALUE_EXCEEDING_FIFTY_CHARS"
    items = [{"very_long_attribute_header_name": wide_val}]
    grid_split = InteractiveDataGrid(
        win_split,
        items=items,
        fields=["very_long_attribute_header_name"],
        label="records",
    )
    grid_split._handle_normal_input(ord(" "))
    grid_split.draw()

    panel_x = max(24, int(50 * 0.55))
    for y, x, text, _ in win_split.strings:
        if y < win_split.height - 1 and x < panel_x:
            assert x + len(text) < panel_x

    # At exact minimum terminal width=24 without side panel, single wide attribute clips cleanly to 24 chars
    win_24 = MockWindow(height=12, width=24)
    grid_24 = InteractiveDataGrid(
        win_24,
        items=items,
        fields=["very_long_attribute_header_name"],
        label="records",
    )
    grid_24.draw()
    for _y, x, text, _ in win_24.strings:
        assert x + len(text) <= 24


def test_grid_utf8_get_wch_search_and_function_key_filtering() -> None:
    """InteractiveDataGrid.run decodes UTF-8 strings from get_wch(), ignores function keys, and falls back to getch()."""
    from imednet.cli.utils.output import _display_width

    win = MockWindow(height=20, width=80)
    items = [
        {"ID": 1, "Site": "東京病院", "Unit": "m/s"},
        {"ID": 2, "Site": "大阪クリニック", "Unit": "kg/m²"},
        {"ID": 3, "Site": "Cafe\u0301 Central", "Unit": "mg"},
    ]
    keystrokes: list[int | str] = [
        "/",
        "東",
        "京",
        curses.KEY_UP,  # Must be ignored during search (not converted via chr(259) -> 'ă')
        curses.KEY_F1,  # Must be ignored during search
        "\t",  # Control char ignored during search
        "\n",  # Commit search
    ]
    observed_queries: list[str] = []
    observed_counts: list[int] = []
    idx = 0

    def fake_get_wch() -> int | str:
        nonlocal idx
        if idx < len(keystrokes):
            val = keystrokes[idx]
            idx += 1
            return val
        observed_queries.append(grid.search_query)
        observed_counts.append(len(grid.filtered_entries))
        return "q"

    win.get_wch = fake_get_wch  # type: ignore[attr-defined]
    grid = InteractiveDataGrid(win, items=items, fields=["ID", "Site", "Unit"])
    grid.run()

    assert observed_queries == ["東京"]
    assert observed_counts == [1]
    assert grid.filtered_entries[0][0]["Site"] == "東京病院"

    # Search superscript UTF-8 character '²' and verify cursor column uses display width
    grid._handle_normal_input("\x1b")  # Clear filter with string Escape
    assert grid.search_query == ""
    assert len(grid.filtered_entries) == 3

    grid._handle_normal_input("/")
    for ch in ("東", "京"):
        grid._handle_search_input(ch)
    grid.draw()
    expected_col = _display_width("Filter (type to search): 東京")
    assert win.cursor_pos == (19, expected_col)

    grid._handle_search_input("\x7f")  # String backspace removes '京'
    assert grid.search_query == "東"
    grid._handle_search_input("\b")  # String backspace removes '東'
    assert grid.search_query == ""
    grid._handle_search_input("²")
    assert len(grid.filtered_entries) == 1
    assert grid.filtered_entries[0][0]["ID"] == 2

    # Fallback to getch() when get_wch is unavailable on window
    win_legacy = MockWindow(height=20, width=80)
    legacy_keys = iter([ord("/"), ord("m"), ord("g"), 10, ord("q")])
    win_legacy.getch = lambda: next(legacy_keys)  # type: ignore[attr-defined]
    grid_legacy = InteractiveDataGrid(win_legacy, items=items, fields=["ID", "Site", "Unit"])
    grid_legacy.run()
    assert grid_legacy.search_query == "mg"
    assert len(grid_legacy.filtered_entries) == 1
    assert grid_legacy.filtered_entries[0][0]["ID"] == 3


def test_grid_boolean_yes_no_and_true_false_search_tokens() -> None:
    """_collect_search_tokens indexes Yes/No alongside True/False so filter_entries matches panel labels."""
    from imednet.models.users import Role, User

    win = MockWindow(height=20, width=80)
    u_active = User.model_construct(
        user_id="U-1",
        login="active_doc",
        first_name="Jane",
        last_name="Doe",
        email="jane@example.com",
        user_active_in_study=True,
        roles=[Role.model_construct(role_id="R-1", name="PI", level=1, inactive=False)],
    )
    u_inactive = User.model_construct(
        user_id="U-2",
        login="former_monitor",
        first_name="John",
        last_name="Roe",
        email="john@example.com",
        user_active_in_study=False,
        roles=[],
    )
    items = [
        {"user_id": "U-1", "login": "active_doc"},
        {"user_id": "U-2", "login": "former_monitor"},
    ]
    grid = InteractiveDataGrid(
        win,
        items=items,
        fields=["user_id", "login"],
        label="users",
        details=[u_active, u_inactive],
    )

    grid.search_query = "yes"
    grid.filter_entries()
    assert [row["user_id"] for row, _ in grid.filtered_entries] == ["U-1"]

    grid.search_query = "true"
    grid.filter_entries()
    assert [row["user_id"] for row, _ in grid.filtered_entries] == ["U-1"]

    grid.search_query = "no"
    grid.filter_entries()
    # Both U-1 (inactive=False -> No) and U-2 (user_active_in_study=False -> No) match "no"
    assert [row["user_id"] for row, _ in grid.filtered_entries] == ["U-1", "U-2"]

    # Record variable boolean lookup for /no vs /yes
    rec_grid = InteractiveDataGrid(
        win,
        items=[{"ID": 10}, {"ID": 20}],
        fields=["ID"],
        details=[
            {"record_data": {"serious": True}},
            {"record_data": {"serious": False}},
        ],
    )
    rec_grid.search_query = "no"
    rec_grid.filter_entries()
    assert [row["ID"] for row, _ in rec_grid.filtered_entries] == [20]

    rec_grid.search_query = "false"
    rec_grid.filter_entries()
    assert [row["ID"] for row, _ in rec_grid.filtered_entries] == [20]


def test_grid_cjk_alignment_overflow_padding_and_panel_wrapping() -> None:
    """Grid aligns CJK cells, pads 1 space when 2-cell glyphs overflow, and wraps multiline/CJK panel notes."""
    from imednet.cli.utils.output import _display_width

    win = MockWindow(height=22, width=80)
    items = [
        {
            "site_name": "東京大学医学部附属病院臨床研究センター",
            "note": "Line 1\r\nLine 2\tTabbed\x07",
            "status": "Active",
        },
        {
            "site_name": "Boston General",
            "note": "Normal note",
            "status": "Pending",
        },
    ]
    details = [
        {
            "site_name": "東京大学医学部附属病院臨床研究センター",
            "record_data": {
                "clinical_note": "First line\r\nSecond line\twith tab\rThird\x1b\x07line",
                "cjk_summary": "患者は安定した状態であり追加検査は不要と判定されたため経過観察を継続する",
            },
        },
        {
            "site_name": "Boston General",
            "record_data": {"clinical_note": "Routine visit"},
        },
    ]
    grid = InteractiveDataGrid(
        win,
        items=items,
        fields=["site_name", "note", "status"],
        label="records",
        details=details,
    )
    # Open side panel on 80-col terminal (panel_x = 44, grid_limit = 43)
    grid._handle_normal_input(" ")
    assert grid.side_panel_open is True
    grid.draw()

    panel_x = int(80 * 0.55)
    assert panel_x == 44

    # Verify every write respects display-width bounds and no control chars escape
    for y, x, text, _ in win.strings:
        assert "\n" not in text
        assert "\r" not in text
        assert "\t" not in text
        assert "\x07" not in text
        assert "\x1b" not in text
        assert x + _display_width(text) <= win.width, (
            f"Write overflowed terminal width on row {y}: x={x}, width={_display_width(text)}, text={text!r}"
        )
        if y < win.height - 1 and x < panel_x:
            assert x + _display_width(text) < panel_x, (
                f"Grid write bled into panel_x={panel_x} on row {y}: x={x}, text={text!r}"
            )

    # Verify " | " separators on rows 3 and 4 start at identical x display column
    sep_row_3 = [x for y, x, text, _ in win.strings if y == 3 and x < panel_x and "|" in text]
    sep_row_4 = [x for y, x, text, _ in win.strings if y == 4 and x < panel_x and "|" in text]
    assert sep_row_3 == sep_row_4

    # Verify side panel split multiline notes and wrapped CJK text within content_w
    content_x = panel_x + 2
    content_w = max(10, (80 - panel_x) - 3)
    panel_lines = [text for y, x, text, _ in win.strings if y >= 2 and x == content_x]
    for p_line in panel_lines:
        assert _display_width(p_line) == content_w
    panel_joined = "\n".join(panel_lines)
    assert "First line" in panel_joined
    assert "Second line" in panel_joined
    assert "with tab" in panel_joined
    assert "Third  line" in panel_joined
    assert "患者は安定した状態" in panel_joined


def test_run_interactive_grid_guards_locale_error() -> None:
    """run_interactive_grid suppresses locale.Error before launching curses.wrapper."""
    import locale

    items = [{"ID": 1}]
    with (
        patch("locale.setlocale", side_effect=locale.Error("unsupported locale setting")),
        patch("curses.wrapper") as mock_wrapper,
    ):
        assert run_interactive_grid(items=items, fields=["ID"]) is True
        mock_wrapper.assert_called_once()


def test_grid_clamps_top_idx_after_scrolling_to_100_and_filtering_to_10_matches() -> None:
    """AC 1 & Req 1: Scrolling to item 100 on 80x24 and filtering to 10 matches renders all 10 without blank leading lines."""
    win = MockWindow(height=24, width=80)
    rows = [
        {
            "ID": idx + 1,
            "Subject": f"SUBJ-{idx + 1:03d}",
            "Tag": "COHORT-TOP" if idx < 10 else ("COHORT-TAIL" if idx >= 90 else "OTHER"),
        }
        for idx in range(100)
    ]
    grid = InteractiveDataGrid(win, items=rows, fields=["ID", "Subject", "Tag"])

    for _ in range(99):
        grid._handle_normal_input(curses.KEY_DOWN)
    grid.draw()
    assert grid.selected_idx == 99
    assert grid.top_idx == 80

    for query, expected_first_subj, expected_last_subj in (
        ("cohort-tail", "SUBJ-091", "SUBJ-100"),
        ("cohort-top", "SUBJ-001", "SUBJ-010"),
    ):
        grid.search_query = ""
        grid.filter_entries()
        grid.selected_idx = 99
        grid.top_idx = 80
        grid._handle_normal_input("/")
        for ch in query:
            grid._handle_search_input(ch)
        grid._handle_search_input("\n")
        grid.draw()

        assert len(grid.filtered_entries) == 10
        assert grid.top_idx == 0
        row_texts = {
            y: "".join(text for ry, _, text, _ in win.strings if ry == y) for y in range(3, 13)
        }
        assert all(row_texts[y].strip() != "" for y in range(3, 13))
        assert expected_first_subj in row_texts[3]
        assert expected_last_subj in row_texts[12]


def test_grid_clamps_top_idx_when_terminal_expands_from_80x14_to_80x30() -> None:
    """AC 2 & Req 1: Expanding from 80x14 to 80x30 at the end of 20 items clamps top_idx to 0 and renders all 20 items."""
    win = MockWindow(height=14, width=80)
    rows = [{"ID": idx + 1, "Subject": f"SUBJ-{idx + 1:02d}"} for idx in range(20)]
    grid = InteractiveDataGrid(win, items=rows, fields=["ID", "Subject"])

    for _ in range(19):
        grid._handle_normal_input(curses.KEY_DOWN)
    grid.draw()
    assert grid.selected_idx == 19
    assert grid.top_idx == 10

    def _expand_on_resize() -> int | str:
        if not getattr(_expand_on_resize, "expanded", False):
            _expand_on_resize.expanded = True  # type: ignore[attr-defined]
            win.height = 30
            return curses.KEY_RESIZE
        return "q"

    win.get_wch = _expand_on_resize  # type: ignore[method-assign]
    grid.run()

    assert grid.top_idx == 0
    assert grid.selected_idx == 19
    rendered_subjects = [
        "".join(text for ry, _, text, _ in win.strings if ry == y) for y in range(3, 23)
    ]
    assert len(rendered_subjects) == 20
    assert "SUBJ-01" in rendered_subjects[0]
    assert "SUBJ-20" in rendered_subjects[19]


def test_grid_restores_anchored_selection_and_scroll_offset_on_typo_backspace_and_esc() -> None:
    """AC 3 & Req 2: Deleting a zero-match typo or pressing Esc in '/' search restores anchored selection and scroll offset."""
    win = MockWindow(height=24, width=80)
    rows = [
        {
            "ID": idx + 1,
            "Subject": f"SUBJ-{idx:03d}",
            "Status": "Active" if idx % 2 == 0 else "Pending",
        }
        for idx in range(100)
    ]
    grid = InteractiveDataGrid(win, items=rows, fields=["ID", "Subject", "Status"])

    # Position at row 55 with custom scroll offset (top_idx=40 -> offset=15)
    grid.selected_idx = 55
    grid.top_idx = 40
    grid.draw()
    assert grid.selected_idx == 55
    assert grid.top_idx == 40

    # 1. Narrow to SUBJ-05 (10 matches; SUBJ-055 is match index 5), type typo 'z' -> 0 matches, delete 'z'
    grid._handle_normal_input("/")
    for ch in "SUBJ-05":
        grid._handle_search_input(ch)
    assert len(grid.filtered_entries) == 10
    assert grid.selected_idx == 5
    assert grid.top_idx == 0

    grid._handle_search_input("z")
    assert len(grid.filtered_entries) == 0
    assert grid.selected_idx == 0
    assert grid.top_idx == 0

    grid._handle_search_input(curses.KEY_BACKSPACE)
    assert grid.search_query == "SUBJ-05"
    assert len(grid.filtered_entries) == 10
    assert grid.selected_idx == 5
    assert grid.top_idx == 0

    # Backspace remaining query -> restores exact unfiltered selection (55) and scroll offset (40)
    for _ in range(len("SUBJ-05")):
        grid._handle_search_input(curses.KEY_BACKSPACE)
    assert grid.search_query == ""
    assert grid.selected_idx == 55
    assert grid.top_idx == 40
    grid._handle_search_input("\n")

    # 2. Press '/' from (55, 40), type zero-match typo, and press Esc inside '/' search
    grid._handle_normal_input("/")
    for ch in "zzzz-typo":
        grid._handle_search_input(ch)
    assert len(grid.filtered_entries) == 0
    grid._handle_search_input(27)
    assert grid.is_searching is False
    assert grid.search_query == ""
    assert grid.selected_idx == 55
    assert grid.top_idx == 40

    # 3. Commit a filter ("Active" -> 50 matches), scroll to (30, 18), type typo in '/', press Esc in '/'
    grid._handle_normal_input("/")
    for ch in "Active":
        grid._handle_search_input(ch)
    grid._handle_search_input("\n")
    assert len(grid.filtered_entries) == 50
    grid.selected_idx = 30
    grid.top_idx = 18
    grid._record_manual_anchor(24)

    grid._handle_normal_input("/")
    for ch in "zzz":
        grid._handle_search_input(ch)
    assert len(grid.filtered_entries) == 0
    grid._handle_search_input("\x1b")
    assert grid.is_searching is False
    assert grid.search_query == "Active"
    assert len(grid.filtered_entries) == 50
    assert grid.selected_idx == 30
    assert grid.top_idx == 18


def test_grid_48x24_detail_modal_scrolling_resize_esc_and_phi_masking() -> None:
    """AC 4, Req 3 & Guardrail 3: Space on 48x24 opens full-width detail modal with [/] scrolling, resize adaptation, PHI masking, and two-step Esc."""
    from imednet.cli.utils.export import mask_cli_records
    from imednet.cli.utils.output import _display_width

    win = MockWindow(height=24, width=48)
    raw_vars = {f"VAR_{i:02d}": f"Observation {i}" for i in range(1, 35)}
    raw_vars["patient_name"] = "Jane Secret Doe"
    rec = Record.model_construct(
        record_id=901,
        study_key="STUDY-MODAL",
        subject_key="SUBJ-901",
        form_key="VITALS",
        record_status="Completed",
        record_data=raw_vars,
    )
    masked_records = mask_cli_records([rec], study_key="STUDY-MODAL", mask_phi=True)
    rows = [
        {
            "ID": 901,
            "Subject": "SUBJ-901",
            "Form": "VITALS",
            "Status": "Completed",
        }
    ]
    grid = InteractiveDataGrid(
        win,
        items=rows,
        fields=["ID", "Subject", "Form", "Status"],
        label="records",
        details=masked_records,
    )

    # Apply a search filter first so second Esc can be verified
    grid._handle_normal_input("/")
    for ch in "SUBJ-901":
        grid._handle_search_input(ch)
    grid._handle_search_input("\n")
    assert grid.search_query == "SUBJ-901"

    # Space on 48x24 opens full-width detail modal
    grid._handle_normal_input(" ")
    assert grid.side_panel_open is True
    grid.draw()

    screen_text = "\n".join(text for _, _, text, _ in win.strings)
    assert "DETAIL MODAL" in screen_text
    assert "RECORD METADATA" in screen_text
    assert "FORM VARIABLES" in screen_text
    assert "Jane Secret Doe" not in screen_text
    for y, x, text, _ in win.strings:
        assert x + _display_width(text) <= 48, f"Modal overflowed 48 cols on row {y}: {text!r}"

    # Scroll modal lines with ']', '}', and '[' (revealing masked PHI variable at end of sorted list)
    assert grid._side_panel_max_scroll is not None and grid._side_panel_max_scroll > 0
    grid._handle_normal_input("]")
    grid._handle_normal_input("]")
    assert grid.side_panel_scroll == 2
    grid.draw()
    scrolled_text = "\n".join(text for _, _, text, _ in win.strings)
    assert "Lines 3-" in scrolled_text

    grid._handle_normal_input("[")
    assert grid.side_panel_scroll == 1

    grid._handle_normal_input("}")
    grid._handle_normal_input("}")
    grid.draw()
    bottom_text = "\n".join(text for _, _, text, _ in win.strings)
    assert "***MASKED***" in bottom_text
    assert "Jane Secret Doe" not in bottom_text

    # Adapt cleanly across resizes: 48x24 (modal) -> 80x24 (side panel) -> 48x24 (modal)
    win.width = 80
    grid._side_panel_max_scroll = None
    grid.draw()
    wide_text = "\n".join(text for _, _, text, _ in win.strings)
    assert "[SIDE PANEL]" in wide_text
    assert "RECORD INSPECTION" in wide_text

    win.width = 48
    grid._side_panel_max_scroll = None
    grid.draw()
    narrow_text = "\n".join(text for _, _, text, _ in win.strings)
    assert "DETAIL MODAL" in narrow_text

    # First Esc closes modal; search_query stays active
    grid._handle_normal_input(27)
    assert grid.side_panel_open is False
    assert grid.search_query == "SUBJ-901"

    # Second Esc clears search_query
    grid._handle_normal_input(27)
    assert grid.search_query == ""


def test_grid_lazy_search_index_calls_extract_once_extends_on_load_all_and_fast_on_2000_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC 5, Req 4 & Metric 2: extract_item_details runs <=1 time per Record across 8-char search, extends cache on load_all, and runs <25 ms per repeat keystroke across 2,000 Records."""
    import time

    import imednet.cli.utils.grid as grid_mod

    real_extract = grid_mod.extract_item_details
    per_record_calls: dict[int, int] = {}

    def _spy_extract(detail: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        rec_id = getattr(detail, "record_id", id(detail))
        per_record_calls[rec_id] = per_record_calls.get(rec_id, 0) + 1
        return real_extract(detail)

    monkeypatch.setattr(grid_mod, "extract_item_details", _spy_extract)

    def _build_record(n: int) -> Record:
        return Record.model_construct(
            record_id=n,
            study_key="S1",
            subject_key=f"SUBJ-{n:04d}",
            form_key="AE",
            record_status="Completed",
            record_data={
                "AE_TERM": "hypertension" if n % 25 == 0 else "headache",
                "SEVERITY": "Moderate",
                "SITE_CODE": f"SITE-{n % 10}",
            },
        )

    initial_records = [_build_record(i) for i in range(1, 101)]
    more_records = [_build_record(i) for i in range(101, 251)]
    initial_rows = [
        {"ID": r.record_id, "Subject": r.subject_key, "Form": r.form_key} for r in initial_records
    ]
    more_rows = [
        {"ID": r.record_id, "Subject": r.subject_key, "Form": r.form_key} for r in more_records
    ]

    win = MockWindow(height=24, width=80)
    grid = InteractiveDataGrid(
        win,
        items=initial_rows,
        fields=["ID", "Subject", "Form"],
        label="records",
        details=initial_records,
        truncated=True,
        on_load_all=lambda: (more_rows, more_records),
    )

    assert per_record_calls == {}
    grid._handle_normal_input("/")
    for ch in "hypertns":  # 8-character search
        grid._handle_search_input(ch)

    assert len(per_record_calls) == 100
    assert max(per_record_calls.values()) == 1

    # Extend cache on action_load_all without re-extracting initial 100 records
    grid.search_query = "hypertension"
    grid.action_load_all()
    assert len(grid.all_entries) == 250
    assert len(grid._search_cache) == 250
    assert len(per_record_calls) == 250
    assert max(per_record_calls.values()) == 1
    assert len(grid.filtered_entries) == 10

    # Latency verification across 2,000 Record items (< 25 ms per repeat keystroke)
    monkeypatch.setattr(grid_mod, "extract_item_details", real_extract)
    records_2k = [_build_record(i) for i in range(1, 2001)]
    rows_2k = [
        {"ID": r.record_id, "Subject": r.subject_key, "Form": r.form_key} for r in records_2k
    ]
    grid_2k = InteractiveDataGrid(
        win,
        items=rows_2k,
        fields=["ID", "Subject", "Form"],
        label="records",
        details=records_2k,
    )
    grid_2k._handle_normal_input("/")
    grid_2k._handle_search_input("h")  # initial lazy index build

    for ch in "ypertension":
        t0 = time.perf_counter()
        grid_2k._handle_search_input(ch)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 25.0, f"Keystroke {ch!r} took {elapsed_ms:.2f} ms (>= 25 ms)"
    assert len(grid_2k.filtered_entries) == 80


@pytest.mark.parametrize("enter_key", [10, 13, curses.KEY_ENTER, "\n", "\r"])
def test_grid_enter_toggles_inspection_in_normal_mode_and_commits_search(
    enter_key: int | str,
) -> None:
    """AC 1 & Req 1: Enter toggles side_panel_open in normal mode while committing search mode."""
    win = MockWindow(height=24, width=80)
    items = [
        {"ID": 1, "Subject": "SUBJ-001", "Form": "DM"},
        {"ID": 2, "Subject": "SUBJ-002", "Form": "VS"},
    ]
    grid = InteractiveDataGrid(win, items=items, fields=["ID", "Subject", "Form"], label="records")

    assert grid.side_panel_open is False
    grid._handle_normal_input(enter_key)
    assert grid.side_panel_open is True

    grid._handle_normal_input(enter_key)
    assert grid.side_panel_open is False

    # In search mode, Enter commits the query without opening the inspection panel
    grid._handle_normal_input("/")
    assert grid.is_searching is True
    for ch in "SUBJ-002":
        grid._handle_search_input(ch)
    grid._handle_search_input(enter_key)
    assert grid.is_searching is False
    assert grid.search_query == "SUBJ-002"
    assert grid.side_panel_open is False


def test_grid_question_mark_toggles_shortcut_overlay_without_mutating_state() -> None:
    """AC 2 & Req 2: '?' toggles read-only shortcut overlay and Esc dismisses it first."""
    win = MockWindow(height=24, width=80)
    items = [{"ID": i, "Subject": f"SUBJ-{i:03d}", "Form": "DM"} for i in range(1, 6)]
    details = [
        Record.model_construct(
            record_id=i,
            subject_key=f"SUBJ-{i:03d}",
            form_key="DM",
            record_status="Complete",
            record_data={f"VAR_{j:02d}": f"val-{j}" for j in range(1, 30)},
        )
        for i in range(1, 6)
    ]
    grid = InteractiveDataGrid(
        win, items=items, fields=["ID", "Subject", "Form"], label="records", details=details
    )

    # Set up active filter, non-zero selection, open side panel, and non-zero scroll
    grid._handle_normal_input("/")
    for ch in "SUBJ-00":
        grid._handle_search_input(ch)
    grid._handle_search_input("\n")
    grid._handle_normal_input(curses.KEY_DOWN)
    grid._handle_normal_input(curses.KEY_DOWN)
    grid._handle_normal_input(10)  # Open side panel with Enter
    grid.draw()
    grid._handle_normal_input("]")
    grid._handle_normal_input("]")
    assert grid.selected_idx == 2
    assert grid.side_panel_open is True
    assert grid.side_panel_scroll == 2
    assert grid.search_query == "SUBJ-00"

    # '?' opens overlay without altering selection, scroll, panel, or search_query
    grid._handle_normal_input("?")
    assert grid.help_overlay_open is True
    assert grid.selected_idx == 2
    assert grid.side_panel_open is True
    assert grid.side_panel_scroll == 2
    assert grid.search_query == "SUBJ-00"
    grid.draw()
    overlay_text = "\n".join(text for _, _, text, _ in win.strings)
    assert "KEYBOARD SHORTCUTS" in overlay_text
    assert "Enter / Space" in overlay_text
    assert "[?]/[Esc] Close" in overlay_text

    # Navigation/mutation keys are ignored while read-only overlay is open
    grid._handle_normal_input(curses.KEY_DOWN)
    grid._handle_normal_input(ord(" "))
    grid._handle_normal_input("/")
    assert grid.selected_idx == 2
    assert grid.side_panel_open is True
    assert grid.side_panel_scroll == 2
    assert grid.is_searching is False

    # '?' closes overlay cleanly
    grid._handle_normal_input(ord("?"))
    assert grid.help_overlay_open is False
    assert grid.selected_idx == 2
    assert grid.side_panel_open is True
    assert grid.side_panel_scroll == 2
    assert grid.search_query == "SUBJ-00"

    # Re-open overlay and verify Esc dismisses overlay FIRST, then panel, then filter
    grid._handle_normal_input("?")
    assert grid.help_overlay_open is True
    grid._handle_normal_input(27)
    assert grid.help_overlay_open is False
    assert grid.side_panel_open is True
    assert grid.side_panel_scroll == 2
    assert grid.search_query == "SUBJ-00"

    grid._handle_normal_input(27)
    assert grid.side_panel_open is False
    assert grid.search_query == "SUBJ-00"

    grid._handle_normal_input(27)
    assert grid.search_query == ""


def test_grid_45x18_modal_routes_vertical_and_page_keys_without_changing_selection() -> None:
    """AC 3 & Req 3-4: At 45x18, vertical/page/home/end keys scroll modal text and keep selected_idx fixed."""
    win = MockWindow(height=18, width=45)
    items = [{"ID": i, "Subject": f"SUBJ-{i:03d}", "Form": "VS"} for i in range(1, 6)]
    details = [
        Record.model_construct(
            record_id=i,
            subject_key=f"SUBJ-{i:03d}",
            form_key="VS",
            record_status="Complete",
            record_data={f"VAR_{j:02d}": f"Observation {j}" for j in range(1, 35)},
        )
        for i in range(1, 6)
    ]
    grid = InteractiveDataGrid(
        win, items=items, fields=["ID", "Subject", "Form"], label="records", details=details
    )

    # Select row index 2 and open full-width detail modal with Enter
    grid._handle_normal_input(curses.KEY_DOWN)
    grid._handle_normal_input(curses.KEY_DOWN)
    assert grid.selected_idx == 2

    grid._handle_normal_input(10)
    assert grid.side_panel_open is True
    assert grid._is_modal_inspection(45) is True
    grid.draw()
    assert grid._side_panel_max_scroll is not None and grid._side_panel_max_scroll > 10

    modal_text = "\n".join(text for _, _, text, _ in win.strings)
    assert "[[/]]" not in modal_text
    assert "↑/↓" in modal_text

    # KEY_DOWN / j scroll down without changing selected_idx
    grid._handle_normal_input(curses.KEY_DOWN)
    assert grid.side_panel_scroll == 1
    assert grid.selected_idx == 2

    grid._handle_normal_input("j")
    assert grid.side_panel_scroll == 2
    assert grid.selected_idx == 2

    # KEY_UP / k scroll up without changing selected_idx
    grid._handle_normal_input(curses.KEY_UP)
    assert grid.side_panel_scroll == 1
    assert grid.selected_idx == 2

    grid._handle_normal_input(ord("k"))
    assert grid.side_panel_scroll == 0
    assert grid.selected_idx == 2

    # KEY_NPAGE / KEY_PPAGE scroll by modal page step without changing selected_idx
    grid._handle_normal_input(curses.KEY_NPAGE)
    page_step = max(1, 18 - 5)
    assert grid.side_panel_scroll == page_step
    assert grid.selected_idx == 2

    grid._handle_normal_input(curses.KEY_PPAGE)
    assert grid.side_panel_scroll == 0
    assert grid.selected_idx == 2

    # KEY_END / KEY_HOME jump to bottom / top of modal without changing selected_idx
    grid._handle_normal_input(curses.KEY_END)
    assert grid.side_panel_scroll == grid._side_panel_max_scroll
    assert grid.selected_idx == 2

    grid._handle_normal_input(curses.KEY_HOME)
    assert grid.side_panel_scroll == 0
    assert grid.selected_idx == 2

    # Close modal with Enter, Space, or Esc; selected_idx stays 2
    grid._handle_normal_input(13)
    assert grid.side_panel_open is False
    assert grid.selected_idx == 2


@pytest.mark.parametrize("load_key", ["a", "A", ord("a"), ord("A")])
def test_grid_40x12_modal_load_all_loads_pages_and_keeps_modal_open(
    load_key: int | str,
) -> None:
    """Pressing [a]/[A] inside a 40x12 truncated modal loads remaining pages and keeps modal open."""
    win = MockWindow(height=12, width=40)
    initial_items = [{"ID": i, "Subject": f"SUBJ-{i:03d}"} for i in range(1, 3)]
    initial_details = [
        Record.model_construct(
            record_id=i,
            subject_key=f"SUBJ-{i:03d}",
            form_key="VS",
            record_status="Complete",
            record_data={f"VAR_{j:02d}": f"Observation {j}" for j in range(1, 15)},
        )
        for i in range(1, 3)
    ]
    more_items = [{"ID": i, "Subject": f"SUBJ-{i:03d}"} for i in range(3, 6)]
    more_details = [
        Record.model_construct(
            record_id=i,
            subject_key=f"SUBJ-{i:03d}",
            form_key="VS",
            record_status="Complete",
            record_data={f"VAR_{j:02d}": f"Observation {j}" for j in range(1, 15)},
        )
        for i in range(3, 6)
    ]
    load_calls = 0

    def load_all() -> tuple[list[dict[str, object]], list[Record]]:
        nonlocal load_calls
        load_calls += 1
        return more_items, more_details

    grid = InteractiveDataGrid(
        win,
        items=initial_items,
        fields=["ID", "Subject"],
        label="records",
        details=initial_details,
        truncated=True,
        on_load_all=load_all,
    )

    grid._handle_normal_input(10)  # Open detail modal on 40x12
    assert grid.side_panel_open is True
    assert grid._is_modal_inspection(40) is True
    grid.draw()
    status_before = "".join(text for y, _, text, _ in win.strings if y == 11)
    assert "[a]/--all" in status_before

    # Scroll inside modal, then trigger load-all with [a]/[A]
    grid._handle_normal_input(curses.KEY_DOWN)
    assert grid.side_panel_scroll == 1
    should_exit = grid._handle_normal_input(load_key)
    assert should_exit is False
    assert load_calls == 1
    assert grid.truncated is False
    assert len(grid.all_entries) == 5
    assert len(grid.filtered_entries) == 5
    assert grid.side_panel_open is True
    assert grid._side_panel_max_scroll is None

    # Redraw refreshes bounds and clears truncation notice while keeping modal interactive
    grid.draw()
    assert grid._side_panel_max_scroll is not None and grid._side_panel_max_scroll > 0
    status_after = "".join(text for y, _, text, _ in win.strings if y == 11)
    assert "[a]/--all" not in status_after
    grid._handle_normal_input(curses.KEY_DOWN)
    assert grid.side_panel_scroll == 1


def test_grid_40x12_help_overlay_scrolls_overflow_without_mutating_grid_and_clamps_on_resize() -> (
    None
):
    """On 40x12, help overlay shows dim Lines X-Y of Z cue, scrolls cleanly, blocks mutations, and clamps on resize."""
    win = MockWindow(height=12, width=40)
    items = [{"ID": i, "Subject": f"SUBJ-{i:03d}", "Form": "DM"} for i in range(1, 6)]
    details = [
        Record.model_construct(
            record_id=i,
            subject_key=f"SUBJ-{i:03d}",
            form_key="DM",
            record_status="Complete",
            record_data={f"VAR_{j:02d}": f"val-{j}" for j in range(1, 20)},
        )
        for i in range(1, 6)
    ]
    load_called = False

    def on_load_all() -> list[dict[str, object]]:
        nonlocal load_called
        load_called = True
        return []

    grid = InteractiveDataGrid(
        win,
        items=items,
        fields=["ID", "Subject", "Form"],
        label="records",
        details=details,
        truncated=True,
        on_load_all=on_load_all,
    )

    # Establish non-default grid state before opening help overlay
    grid._handle_normal_input(curses.KEY_DOWN)
    grid._handle_normal_input(curses.KEY_DOWN)
    grid._handle_normal_input(10)  # Open narrow modal
    grid.draw()
    grid._handle_normal_input(curses.KEY_DOWN)
    assert grid.selected_idx == 2
    assert grid.side_panel_open is True
    assert grid.side_panel_scroll == 1

    # Open help overlay on 40x12 -> shortcuts overflow and render dim cue on row max_y - 2 (y=10)
    grid._handle_normal_input("?")
    assert grid.help_overlay_open is True
    assert grid.help_overlay_scroll == 0
    grid.draw()
    assert grid._help_overlay_max_scroll is not None and grid._help_overlay_max_scroll > 0
    max_scroll = grid._help_overlay_max_scroll

    cue_entries = [(text, attr) for y, _, text, attr in win.strings if y == 10 and text.strip()]
    assert cue_entries
    cue_text, cue_attr = cue_entries[-1]
    assert cue_attr & curses.A_DIM
    assert "Lines 1-8 of " in cue_text
    assert "▼" in cue_text
    assert "▲" not in cue_text

    # Grid mutation keys remain blocked while help overlay is open
    for blocked_key in (ord(" "), 10, "/", "a", curses.KEY_RIGHT):
        grid._handle_normal_input(blocked_key)
    assert grid.selected_idx == 2
    assert grid.side_panel_open is True
    assert grid.side_panel_scroll == 1
    assert grid.is_searching is False
    assert load_called is False

    # Line and page scroll keys adjust help_overlay_scroll without mutating grid state
    grid._handle_normal_input(curses.KEY_DOWN)
    assert grid.help_overlay_scroll == 1
    grid._handle_normal_input("j")
    assert grid.help_overlay_scroll == min(max_scroll, 2)
    grid._handle_normal_input("]")
    assert grid.help_overlay_scroll == min(max_scroll, 3)
    grid.draw()
    mid_cue = "".join(text for y, _, text, _ in win.strings if y == 10).strip()
    assert "▲" in mid_cue

    grid._handle_normal_input(curses.KEY_UP)
    grid._handle_normal_input("k")
    grid._handle_normal_input("[")
    assert grid.help_overlay_scroll == 0

    grid._handle_normal_input(curses.KEY_NPAGE)
    assert grid.help_overlay_scroll == min(max_scroll, 8)
    grid._handle_normal_input("{")
    assert grid.help_overlay_scroll == 0

    grid._handle_normal_input("}")
    assert grid.help_overlay_scroll == min(max_scroll, 8)
    grid._handle_normal_input(curses.KEY_PPAGE)
    assert grid.help_overlay_scroll == 0

    grid._handle_normal_input(curses.KEY_END)
    assert grid.help_overlay_scroll == max_scroll
    grid.draw()
    bottom_body = "\n".join(text for y, _, text, _ in win.strings if 2 <= y <= 9)
    bottom_cue = "".join(text for y, _, text, _ in win.strings if y == 10).strip()
    assert "Quit" in bottom_body
    assert "▲" in bottom_cue
    assert "▼" not in bottom_cue

    # KEY_RESIZE to a tall 80x24 terminal clamps help_overlay_scroll back to 0
    win.height = 24
    win.width = 80
    keys = iter([curses.KEY_RESIZE, ord("q")])
    win.get_wch = lambda: next(keys)  # type: ignore[attr-defined]
    grid.run()
    assert grid.help_overlay_scroll == 0
    assert grid._help_overlay_max_scroll == 0

    # Shrink back to 40x12, scroll down, and verify Esc and ? reset scroll state
    win.height = 12
    win.width = 40
    grid._help_overlay_max_scroll = None
    grid._handle_normal_input(curses.KEY_END)
    assert grid.help_overlay_scroll > 0
    grid._handle_normal_input(27)
    assert grid.help_overlay_open is False
    assert grid.help_overlay_scroll == 0
    assert grid._help_overlay_max_scroll is None

    grid._handle_normal_input("?")
    grid._handle_normal_input(curses.KEY_HOME)
    assert grid.help_overlay_scroll == 0
    grid._handle_normal_input(curses.KEY_END)
    assert grid.help_overlay_scroll > 0
    grid._handle_normal_input("?")
    assert grid.help_overlay_open is False
    assert grid.help_overlay_scroll == 0
    assert grid._help_overlay_max_scroll is None
    assert grid.selected_idx == 2
    assert grid.side_panel_open is True
    assert grid.side_panel_scroll == 1


def test_grid_40x12_and_narrow_search_bar_left_scrolls_tail_and_aligns_cursor() -> None:
    """Long search queries on 40x12 and very narrow widths left-scroll with visible tail and aligned cursor."""
    from imednet.cli.utils.output import _display_width

    win = MockWindow(height=12, width=40)
    items = [{"ID": 1, "Subject": "SUBJ-001"}]
    grid = InteractiveDataGrid(win, items=items, fields=["ID", "Subject"], label="records")

    grid._handle_normal_input("/")
    long_ascii = "CLINICAL-STUDY-SUBJECT-IDENTIFIER-987654"
    for ch in long_ascii:
        grid._handle_search_input(ch)
    grid.draw()

    bar_text = "".join(text for y, _, text, _ in win.strings if y == 11)
    assert _display_width(bar_text) <= 39
    assert bar_text.startswith("Filter: …")
    assert "987654_" in bar_text
    caret_idx = bar_text.index("_")
    expected_col = _display_width(bar_text[:caret_idx])
    assert win.cursor_pos == (11, expected_col)
    assert 0 <= win.cursor_pos[1] < 39

    # Wide Unicode graphemes on 40x12 keep the typed tail visible and cursor aligned
    grid.search_query = "東京病院データ確認テスト長文クエリ末尾"
    grid.draw()
    unicode_bar = "".join(text for y, _, text, _ in win.strings if y == 11)
    assert _display_width(unicode_bar) <= 39
    assert unicode_bar.startswith("Filter: …")
    assert "末尾_" in unicode_bar
    u_caret_idx = unicode_bar.index("_")
    assert win.cursor_pos == (11, _display_width(unicode_bar[:u_caret_idx]))

    # Very narrow panes (bar_width < 10) render safely with wide Unicode and combining marks
    for width in (9, 6, 4, 2):
        narrow_win = MockWindow(height=6, width=width)
        narrow_grid = InteractiveDataGrid(narrow_win, items=items, fields=["ID", "Subject"])
        narrow_grid.is_searching = True
        for query in ("abcdefghijkl", "東京病院e\u0301テスト"):
            narrow_grid.search_query = query
            narrow_win.strings.clear()
            narrow_grid._draw_status_bar(y=5, max_x=width, total_rows=1)
            rendered = "".join(text for y, _, text, _ in narrow_win.strings if y == 5)
            assert _display_width(rendered) <= max(1, width - 1)
            assert "_" in rendered
            c_idx = rendered.index("_")
            assert narrow_win.cursor_pos == (5, _display_width(rendered[:c_idx]))
            assert 0 <= narrow_win.cursor_pos[1] <= width - 1


def test_grid_80x24_split_panel_scroll_hints_and_wide_truncated_action_labels() -> None:
    """AC 4 & Req 5-6: No [[/]], split panel shows {/} hints, and 80x24 truncated bars keep action words."""
    win = MockWindow(height=24, width=80)
    fields = [f"col_{i}" for i in range(19)]
    items = [{f: f"val-{r}-{f}" for f in fields} for r in range(100)]
    details = [
        Record.model_construct(
            record_id=r,
            subject_key=f"SUBJ-{r:03d}",
            form_key="VS",
            record_status="Complete",
            record_data={f"VAR_{j:02d}": f"Value {j}" for j in range(1, 35)},
        )
        for r in range(100)
    ]
    grid = InteractiveDataGrid(
        win,
        items=items,
        fields=fields,
        label="records",
        details=details,
        truncated=True,
        on_load_all=list,
    )

    # Normal mode on 80x24 wide truncated table retains concise action words
    grid.draw()
    normal_bar = "".join(text for y, _, text, _ in win.strings if y == 23)
    assert "[[/]]" not in normal_bar
    assert len(normal_bar) <= 79
    for token in ("Find", "View", "Help", "Quit", "[a]", "--all", "truncated"):
        assert token in normal_bar, f"Missing {token!r} in 80x24 bar: {normal_bar!r}"

    # Split side panel shows plain [ ] / { } scroll hints in both footer and status bar, never [[/]]
    grid._handle_normal_input(10)
    grid.draw()
    all_text = "\n".join(text for _, _, text, _ in win.strings)
    footer_line = "".join(text for y, x, text, _ in win.strings if y == 22 and x >= 44)
    split_bar = "".join(text for y, _, text, _ in win.strings if y == 23)
    assert "[[/]]" not in all_text
    assert "{" in footer_line and "}" in footer_line
    assert "{" in split_bar and "}" in split_bar
    assert "Scroll" in split_bar
    assert "Close" in split_bar
    assert "Help" in split_bar
