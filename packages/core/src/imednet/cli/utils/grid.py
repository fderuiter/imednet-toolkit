"""Interactive keyboard data grid with side panel inspection using curses."""

from __future__ import annotations

import contextlib

try:
    import curses
except ImportError:
    curses = None  # type: ignore[assignment]

_CURSES_ERROR: tuple[type[BaseException], ...] = (curses.error,) if curses is not None else ()
import locale
import os
import unicodedata
from collections.abc import Callable, Sequence
from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel

from ..decorators import _redact_secrets
from .output import (
    _HC_STATUS_COLOR_MAP,
    _STATUS_COLOR_MAP,
    _center_display_width,
    _display_width,
    _fit_display_width,
    _format_cell_value,
    _format_header_label,
    _is_16_color_terminal,
    _iter_graphemes,
    _sanitize_cell_text,
    _slice_display_width,
)
from .terminal import supports_fullscreen_ui

_MIN_READABLE_CELL_WIDTH = 12
_MAX_SCROLL_COL_WIDTH = 36


def _normalize_nested_value(val: Any) -> Any:
    """Recursively normalize Pydantic models and tuples into plain dicts and lists."""
    if isinstance(val, BaseModel):
        return _normalize_nested_value(val.model_dump(by_alias=False, warnings=False))
    if isinstance(val, dict):
        return {k: _normalize_nested_value(v) for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [_normalize_nested_value(x) for x in val]
    return val


def _flatten_variables(prefix: str, source: dict[str, Any], out: dict[str, Any]) -> None:
    """Recursively flatten nested variable dictionaries using dot notation."""
    for k, v in source.items():
        full_key = f"{prefix}.{k}" if prefix else str(k)
        if isinstance(v, dict) and v:
            _flatten_variables(full_key, v, out)
        else:
            out[full_key] = v


def _collect_search_tokens(val: Any) -> list[str]:
    """Recursively extract searchable strings from scalars, enums, models, and collections."""
    if val is None:
        return []
    if isinstance(val, bool):
        return ["Yes", "True"] if val else ["No", "False"]
    if isinstance(val, Enum):
        return _collect_search_tokens(val.value)
    if isinstance(val, BaseModel):
        return _collect_search_tokens(val.model_dump(by_alias=False, warnings=False))
    if isinstance(val, dict):
        tokens: list[str] = []
        for k, v in val.items():
            if v is None or v == "":
                continue
            tokens.append(str(k))
            tokens.extend(_collect_search_tokens(v))
        return tokens
    if isinstance(val, (list, tuple, set)):
        seq_tokens: list[str] = []
        for item in val:
            seq_tokens.extend(_collect_search_tokens(item))
        return seq_tokens
    if isinstance(val, datetime):
        return [val.strftime("%Y-%m-%d %H:%M"), val.isoformat()]
    raw_str = str(val)
    clean_str = _sanitize_cell_text(raw_str)
    if clean_str != raw_str:
        return [raw_str, clean_str]
    return [raw_str]


def is_interactive_terminal() -> bool:
    """Determine if stdout and stdin are connected to an active interactive TTY.

    Returns:
        True if interactive curses mode should be used, False if output should
        be emitted as plain tabular text.
    """
    if curses is None:
        return False
    return supports_fullscreen_ui()


def safe_addstr(win: Any, y: int, x: int, text: str, attr: int = 0) -> None:
    """Safely write a string to a curses window without boundary exceptions.

    Args:
        win: The curses window.
        y: Target line row.
        x: Target line column.
        text: String to render.
        attr: Optional curses text attribute.
    """
    if curses is None:
        return

    try:
        max_y, max_x = win.getmaxyx()
    except _CURSES_ERROR:
        return

    if y < 0 or y >= max_y or x < 0 or x >= max_x:
        return

    # Prevent curses error when writing to bottom-right cell
    limit = (max_x - x - 1) if y == max_y - 1 else (max_x - x)
    if limit <= 0:
        return

    if _display_width(text) > limit:
        text = _slice_display_width(text, limit)

    if not text:
        return

    try:
        win.addstr(y, x, text, attr)
    except _CURSES_ERROR:
        if len(text) > limit:
            with contextlib.suppress(*_CURSES_ERROR):
                win.addstr(y, x, text[:limit], attr)


def extract_item_details(detail: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """Extract metadata and form variables from any domain model or dictionary.

    Args:
        detail: A Pydantic model, dictionary, or data object.

    Returns:
        A tuple of (metadata_dict, form_variables_dict).
    """
    if detail is None:
        return {}, {}

    data_dict: dict[str, Any] = {}
    if isinstance(detail, BaseModel):
        data_dict = detail.model_dump(by_alias=False, warnings=False)
    elif isinstance(detail, dict):
        data_dict = dict(detail)
    elif hasattr(detail, "model_dump") and callable(detail.model_dump):
        try:
            dumped = detail.model_dump(by_alias=False, warnings=False)
        except TypeError:
            dumped = detail.model_dump()
        if isinstance(dumped, dict):
            data_dict = dumped
        else:
            data_dict = {k: v for k, v in vars(detail).items() if not k.startswith("_")}
    else:
        data_dict = {k: v for k, v in vars(detail).items() if not k.startswith("_")}

    data_dict = {k: _normalize_nested_value(v) for k, v in data_dict.items()}

    raw_vars = data_dict.pop("record_data", None)
    if raw_vars is None:
        raw_vars = data_dict.pop("recordData", None)
    if raw_vars is None:
        raw_vars = data_dict.pop("data", None)

    variables: dict[str, Any] = {}
    if isinstance(raw_vars, dict):
        variables = dict(raw_vars)
    elif hasattr(raw_vars, "root") and isinstance(raw_vars.root, dict):
        variables = _normalize_nested_value(dict(raw_vars.root))
    elif hasattr(raw_vars, "model_dump"):
        try:
            dumped_vars = raw_vars.model_dump(by_alias=False, warnings=False)
        except TypeError:
            dumped_vars = raw_vars.model_dump(by_alias=False)
        variables = _normalize_nested_value(dumped_vars)

    flattened_vars: dict[str, Any] = {}
    _flatten_variables("", variables, flattened_vars)

    return data_dict, flattened_vars


class InteractiveDataGrid:
    """Curses-driven scrollable data grid with real-time search and side panel inspection."""

    def __init__(
        self,
        stdscr: Any,
        items: Sequence[dict[str, Any]],
        fields: list[str],
        label: str = "records",
        details: Sequence[Any] | None = None,
        is_high_contrast: bool | None = None,
        status_notice: str | None = None,
        truncated: bool | None = None,
        on_load_all: Callable[[], Any] | None = None,
        entity_kind: str | None = None,
    ) -> None:
        """Initialize the interactive data grid.

        Args:
            stdscr: Curses screen window.
            items: List of dictionary rows for table rendering.
            fields: Column headers to display.
            label: Name of the resource being reviewed (e.g. 'records', 'subjects').
            details: Full domain objects corresponding to each row.
            is_high_contrast: Whether high-contrast clinical status mode is active.
            status_notice: Optional notice displayed when results are truncated/bounded.
            truncated: Whether initial rows represent a truncated subset of server items.
            on_load_all: Optional callback draining remaining pages on ``[a]``.
            entity_kind: Optional canonical entity kind (e.g. 'records') for side-panel layout.
        """
        if curses is None:
            raise RuntimeError(
                "Interactive data grid requires the curses module, which is unavailable."
            )
        self.stdscr = stdscr
        self.fields = fields
        self.label = label
        self.entity_kind = entity_kind
        self.status_notice = status_notice
        self.on_load_all = on_load_all
        self.truncated: bool = (
            truncated
            if truncated is not None
            else (on_load_all is not None or ("truncated" in (status_notice or "").lower()))
        )
        self._transient_notice: str | None = None
        self._side_panel_max_scroll: int | None = None
        self.is_high_contrast = (
            is_high_contrast
            if is_high_contrast is not None
            else (os.environ.get("IMEDNET_HIGH_CONTRAST") == "1")
        )

        detail_list = list(details) if details is not None else list(items)
        self.all_entries: list[tuple[dict[str, Any], Any]] = list(
            zip(items, detail_list, strict=False)
        )
        self.filtered_entries: list[tuple[dict[str, Any], Any]] = list(self.all_entries)
        self._search_cache: list[str | None] = [None] * len(self.all_entries)

        self.selected_idx: int = 0
        self.top_idx: int = 0
        self.col_offset: int = 0
        self.side_panel_open: bool = False
        self.side_panel_scroll: int = 0
        self.help_overlay_open: bool = False
        self.help_overlay_scroll: int = 0
        self._help_overlay_max_scroll: int | None = None

        self.is_searching: bool = False
        self.search_query: str = ""
        self._search_start_query: str = ""
        self._active_query_normalized: str = ""
        initial_entry = self.filtered_entries[0] if self.filtered_entries else None
        self._session_anchor: tuple[tuple[dict[str, Any], Any], int, int] | None = (
            (initial_entry, 0, 0) if initial_entry is not None else None
        )
        self._last_match_anchor: tuple[tuple[dict[str, Any], Any], int, int] | None = (
            self._session_anchor
        )
        self._manual_nav_in_filter: bool = False

        self.color_attrs: dict[str, int] = {}
        self._setup_curses()

    def _setup_curses(self) -> None:
        """Configure curses environment and colors."""
        with contextlib.suppress(curses.error):
            curses.curs_set(0)

        with contextlib.suppress(AttributeError, curses.error):
            self.stdscr.keypad(True)

        with contextlib.suppress(AttributeError, curses.error):
            curses.set_escdelay(25)

        with contextlib.suppress(curses.error):
            if curses.has_colors():
                curses.start_color()
                curses.use_default_colors()
                curses.init_pair(1, curses.COLOR_GREEN, -1)
                curses.init_pair(2, curses.COLOR_YELLOW, -1)
                curses.init_pair(3, curses.COLOR_RED, -1)
                curses.init_pair(4, curses.COLOR_BLUE, -1)
                curses.init_pair(5, curses.COLOR_MAGENTA, -1)
                curses.init_pair(6, curses.COLOR_CYAN, -1)

                self.color_attrs["green"] = curses.color_pair(1)
                self.color_attrs["yellow"] = curses.color_pair(2)
                self.color_attrs["red"] = curses.color_pair(3)
                self.color_attrs["blue"] = curses.color_pair(4)
                self.color_attrs["magenta"] = curses.color_pair(5)
                self.color_attrs["cyan"] = curses.color_pair(6)

                colors_count = getattr(curses, "COLORS", 0)
                if colors_count >= 256 and not _is_16_color_terminal():
                    bg_black = 16
                    fg_success = 47
                    fg_warning = 226
                    fg_danger = 213
                    can_change = getattr(curses, "can_change_color", None)
                    init_color = getattr(curses, "init_color", None)
                    if callable(can_change) and callable(init_color) and can_change():
                        with contextlib.suppress(curses.error):
                            init_color(250, 0, 0, 0)
                            init_color(251, 0, 1000, 400)
                            init_color(252, 1000, 1000, 0)
                            init_color(253, 1000, 600, 1000)
                            bg_black = 250
                            fg_success = 251
                            fg_warning = 252
                            fg_danger = 253
                    curses.init_pair(7, fg_success, bg_black)
                    curses.init_pair(8, fg_warning, bg_black)
                    curses.init_pair(9, fg_danger, bg_black)
                    self.color_attrs["hc_success"] = curses.color_pair(7) | curses.A_BOLD
                    self.color_attrs["hc_warning"] = curses.color_pair(8) | curses.A_BOLD
                    self.color_attrs["hc_danger"] = (
                        curses.color_pair(9) | curses.A_BOLD | curses.A_UNDERLINE
                    )
                else:
                    bright_white = 15 if colors_count >= 16 else curses.COLOR_WHITE
                    curses.init_pair(7, bright_white, curses.COLOR_BLACK)
                    curses.init_pair(8, curses.COLOR_BLACK, bright_white)
                    curses.init_pair(9, bright_white, curses.COLOR_BLACK)
                    self.color_attrs["hc_success"] = curses.color_pair(7) | curses.A_BOLD
                    self.color_attrs["hc_warning"] = curses.color_pair(8)
                    self.color_attrs["hc_danger"] = (
                        curses.color_pair(9) | curses.A_BOLD | curses.A_UNDERLINE
                    )

    def _get_status_attr(self, status_val: str) -> int:
        """Return the curses color attribute for a clinical status value."""
        val = str(status_val).lower().strip()
        color_name = (
            _HC_STATUS_COLOR_MAP.get(val) if self.is_high_contrast else _STATUS_COLOR_MAP.get(val)
        )
        if color_name and color_name in self.color_attrs:
            return self.color_attrs[color_name]
        return 0

    def _viewport_height(self, max_y: int | None = None) -> int:
        """Return visible row capacity for the current terminal height."""
        if max_y is None:
            try:
                max_y, _ = self.stdscr.getmaxyx()
            except _CURSES_ERROR:
                return 1
        return max(1, max_y - 4)

    def _clamp_viewport(self, max_y: int | None = None) -> None:
        """Clamp selected_idx and top_idx to current filtered rows and viewport capacity."""
        total = len(self.filtered_entries)
        if total <= 0:
            self.selected_idx = 0
            self.top_idx = 0
            return
        self.selected_idx = max(0, min(self.selected_idx, total - 1))
        viewport_height = self._viewport_height(max_y)
        if self.selected_idx < self.top_idx:
            self.top_idx = self.selected_idx
        elif self.selected_idx >= self.top_idx + viewport_height:
            self.top_idx = self.selected_idx - viewport_height + 1
        max_top = max(0, total - viewport_height)
        self.top_idx = max(0, min(self.top_idx, max_top))

    @staticmethod
    def _find_entry_index(
        entries: Sequence[tuple[dict[str, Any], Any]],
        target: tuple[dict[str, Any], Any],
    ) -> int | None:
        """Find index of ``target`` in ``entries`` by object identity."""
        target_row, target_detail = target
        for idx, (row_dict, detail_obj) in enumerate(entries):
            if row_dict is target_row and detail_obj is target_detail:
                return idx
        return None

    def _record_manual_anchor(self, max_y: int | None = None) -> None:
        """Clamp viewport after manual cursor navigation and refresh selection anchors."""
        self._clamp_viewport(max_y)
        if self.filtered_entries and 0 <= self.selected_idx < len(self.filtered_entries):
            entry = self.filtered_entries[self.selected_idx]
            offset = max(0, self.selected_idx - self.top_idx)
            self._last_match_anchor = (entry, offset, self.top_idx)
            if not self.search_query.strip():
                self._session_anchor = (entry, offset, self.top_idx)
                self._manual_nav_in_filter = False
            else:
                self._manual_nav_in_filter = True

    def _get_search_text(self, idx: int) -> str:
        """Build and cache normalized lowercase search text once for ``all_entries[idx]``."""
        if idx >= len(self._search_cache):
            self._search_cache.extend([None] * (idx + 1 - len(self._search_cache)))
        cached = self._search_cache[idx]
        if cached is not None:
            return cached

        row_dict, detail_obj = self.all_entries[idx]
        row_tokens: list[str] = []
        for k, v in row_dict.items():
            row_tokens.append(self._format_cell(v, key=str(k)))
            row_tokens.extend(_collect_search_tokens(v))
        meta, variables = extract_item_details(detail_obj)
        detail_tokens = _collect_search_tokens(meta) + _collect_search_tokens(variables)
        normalized = f"{' '.join(row_tokens)}\n{' '.join(detail_tokens)}".lower()
        self._search_cache[idx] = normalized
        return normalized

    def filter_entries(self) -> None:
        """Filter in-memory entries immediately based on current search query."""
        prev_query = self._active_query_normalized
        prev_entries = self.filtered_entries
        if prev_entries and 0 <= self.selected_idx < len(prev_entries):
            curr_entry = prev_entries[self.selected_idx]
            curr_offset = max(0, self.selected_idx - self.top_idx)
            self._last_match_anchor = (curr_entry, curr_offset, self.top_idx)
            if not prev_query:
                self._session_anchor = (curr_entry, curr_offset, self.top_idx)
                self._manual_nav_in_filter = False

        query = self.search_query.strip().lower()
        self._active_query_normalized = query
        if not query:
            self.filtered_entries = list(self.all_entries)
        else:
            cache = self._search_cache
            all_entries = self.all_entries
            if len(cache) < len(all_entries):
                cache.extend([None] * (len(all_entries) - len(cache)))
            if None in cache:
                for idx in range(len(all_entries)):
                    if cache[idx] is None:
                        self._get_search_text(idx)
            self.filtered_entries = [
                entry
                for entry, text in zip(all_entries, cache, strict=False)
                if text and query in text
            ]

        total = len(self.filtered_entries)
        if total == 0:
            self.selected_idx = 0
            self.top_idx = 0
        else:
            restored = False
            candidates = (
                (self._session_anchor, self._last_match_anchor)
                if (not query and not self._manual_nav_in_filter)
                else (self._last_match_anchor, self._session_anchor)
            )
            for anchor in candidates:
                if anchor is None:
                    continue
                anchor_entry, anchor_offset, anchor_top = anchor
                found_idx = self._find_entry_index(self.filtered_entries, anchor_entry)
                if found_idx is not None:
                    self.selected_idx = found_idx
                    if (
                        not query
                        and anchor is self._session_anchor
                        and not self._manual_nav_in_filter
                    ):
                        self.top_idx = anchor_top
                    else:
                        self.top_idx = max(0, found_idx - anchor_offset)
                    restored = True
                    break
            if not restored and len(prev_entries) == 0:
                self.selected_idx = 0
                self.top_idx = 0
            self._clamp_viewport()
            if not query:
                curr_entry = self.filtered_entries[self.selected_idx]
                curr_offset = max(0, self.selected_idx - self.top_idx)
                self._session_anchor = (curr_entry, curr_offset, self.top_idx)
                self._last_match_anchor = self._session_anchor
                self._manual_nav_in_filter = False

        self.side_panel_scroll = 0
        self._side_panel_max_scroll = None
        if self.col_offset > 0:
            self.col_offset = max(0, min(self.col_offset, self._max_col_offset()))
        else:
            self.col_offset = 0

    def action_load_all(self) -> None:
        """Load all remaining pages via ``on_load_all`` and re-run ``filter_entries``."""
        if not self.truncated or self.on_load_all is None:
            return

        self._transient_notice = f"Loading all {self.label}..."
        self.draw()

        try:
            loaded = self.on_load_all()
        except Exception as exc:
            redacted = _sanitize_cell_text(_redact_secrets(str(exc))).strip()
            reason = redacted or type(exc).__name__
            self._transient_notice = f"Load all failed: {reason}"
            return

        new_entries: list[tuple[dict[str, Any], Any]] = []
        if (
            isinstance(loaded, tuple)
            and len(loaded) == 2
            and not isinstance(loaded[0], (str, bytes, dict))
        ):
            more_rows, more_details = list(loaded[0]), list(loaded[1])
            for idx, raw_row in enumerate(more_rows):
                detail_obj = more_details[idx] if idx < len(more_details) else raw_row
                row_dict = (
                    dict(raw_row)
                    if isinstance(raw_row, dict)
                    else {f: getattr(raw_row, f, None) for f in self.fields}
                )
                new_entries.append((row_dict, detail_obj))
        elif loaded is not None:
            for entry in loaded:
                if isinstance(entry, dict):
                    new_entries.append((dict(entry), entry))
                elif hasattr(entry, "model_dump") and not self.fields:
                    try:
                        dumped = entry.model_dump(warnings=False)
                    except TypeError:
                        dumped = entry.model_dump()
                    new_entries.append((dumped if isinstance(dumped, dict) else {}, entry))
                else:
                    new_entries.append(({f: getattr(entry, f, None) for f in self.fields}, entry))

        self.all_entries.extend(new_entries)
        self._search_cache.extend([None] * len(new_entries))
        self.truncated = False
        self.on_load_all = None
        self.status_notice = None
        self._transient_notice = None
        self.filter_entries()

    def _format_cell(self, value: Any, key: str | None = None) -> str:
        """Format a single cell value for table display."""
        return _format_cell_value(value, key=key)

    def _is_modal_inspection(self, max_x: int) -> bool:
        """Return True when inspection renders as a full-width detail modal (24..49 cols)."""
        return self.side_panel_open and 24 <= max_x < 50

    def _inspection_content_width(self, max_x: int) -> int:
        """Return wrapped content width for the active detail modal or side panel."""
        if not self.side_panel_open or max_x < 24:
            return 0
        if max_x < 50:
            return max(10, max_x - 2)
        _, _, _, panel_width = self._layout_bounds(max_x)
        return max(10, panel_width - 3) if panel_width > 0 else 0

    def _layout_bounds(self, max_x: int) -> tuple[int, int, int, int]:
        """Compute (grid_width, grid_limit, panel_x, panel_width) for terminal width max_x."""
        if self.side_panel_open and max_x >= 50:
            grid_width = max(24, int(max_x * 0.55))
            panel_x = grid_width
            panel_width = max_x - panel_x
            grid_limit = max(1, panel_x - 1)
        else:
            grid_width = max_x
            panel_x = max_x
            panel_width = 0
            grid_limit = max(1, max_x)
        return grid_width, grid_limit, panel_x, panel_width

    def _compute_col_widths(self, grid_limit: int) -> tuple[list[str], list[int]]:
        """Compute formatted headers and readable column widths without crushing headers."""
        headers = [_format_header_label(f) for f in self.fields]
        num_cols = len(self.fields)
        if num_cols == 0:
            return headers, []

        natural_widths = [_display_width(h) for h in headers]
        sample_entries = self.filtered_entries[:100]
        for row_dict, _ in sample_entries:
            for idx, col in enumerate(self.fields):
                val_str = self._format_cell(row_dict.get(col), key=str(col))
                natural_widths[idx] = max(natural_widths[idx], _display_width(val_str))

        min_widths = [
            max(_display_width(headers[idx]), min(natural_widths[idx], _MIN_READABLE_CELL_WIDTH))
            for idx in range(num_cols)
        ]
        sep_len = 3 * (num_cols - 1)
        total_natural = sum(natural_widths) + sep_len

        if total_natural <= grid_limit:
            return headers, natural_widths

        total_min = sum(min_widths) + sep_len
        if total_min <= grid_limit:
            extra_budget = grid_limit - total_min
            slack = [natural_widths[i] - min_widths[i] for i in range(num_cols)]
            total_slack = sum(slack)
            if total_slack > 0:
                col_widths = [
                    min_widths[i] + int(extra_budget * slack[i] / total_slack)
                    for i in range(num_cols)
                ]
                return headers, col_widths
            return headers, min_widths

        # Wide table: preserve full header readability and allow horizontal scrolling
        col_widths = [
            max(min_widths[i], min(natural_widths[i], _MAX_SCROLL_COL_WIDTH))
            for i in range(num_cols)
        ]
        return headers, col_widths

    @staticmethod
    def _max_offset_for_widths(col_widths: list[int], grid_limit: int) -> int:
        """Return the maximum column offset where remaining columns fill or exceed grid_limit."""
        num_cols = len(col_widths)
        if num_cols <= 1:
            return 0
        total_all = sum(col_widths) + 3 * (num_cols - 1)
        if total_all <= grid_limit:
            return 0
        for start in range(num_cols):
            rem = sum(col_widths[start:]) + 3 * (num_cols - 1 - start)
            if rem <= grid_limit:
                return start
        return num_cols - 1

    def _max_col_offset(self) -> int:
        """Compute current maximum valid horizontal column offset."""
        if not self.fields:
            return 0
        try:
            _, max_x = self.stdscr.getmaxyx()
        except _CURSES_ERROR:
            return 0
        _, grid_limit, _, _ = self._layout_bounds(max_x)
        _, col_widths = self._compute_col_widths(grid_limit)
        return self._max_offset_for_widths(col_widths, grid_limit)

    def draw(self) -> None:
        """Render the complete data grid and inspection panel."""
        self.stdscr.erase()
        max_y, max_x = self.stdscr.getmaxyx()

        if max_y < 5 or max_x < 24:
            safe_addstr(self.stdscr, 0, 0, "Terminal window too small.")
            self.stdscr.refresh()
            return

        total_rows = len(self.filtered_entries)
        viewport_height = self._viewport_height(max_y)
        self._clamp_viewport(max_y)

        _, grid_limit, panel_x, panel_width = self._layout_bounds(max_x)
        modal_open = self._is_modal_inspection(max_x)

        if self.help_overlay_open:
            help_title = self._format_header_bar(
                max_x,
                total_rows,
                0,
                modal_open=False,
                help_open=True,
            )
            safe_addstr(self.stdscr, 0, 0, _slice_display_width(help_title, max_x), curses.A_BOLD)
            self._draw_help_overlay(max_x, max_y)
            self._draw_status_bar(max_y - 1, max_x, total_rows, 0)
            self.stdscr.refresh()
            return

        # Title / header bar at line 0
        title = self._format_header_bar(grid_limit, total_rows, panel_width, modal_open=modal_open)
        safe_addstr(self.stdscr, 0, 0, _slice_display_width(title, grid_limit), curses.A_BOLD)

        num_cols = len(self.fields)
        max_col_offset = 0

        if modal_open:
            if num_cols > 0:
                _, col_widths = self._compute_col_widths(grid_limit)
                max_col_offset = self._max_offset_for_widths(col_widths, grid_limit)
                self.col_offset = max(0, min(self.col_offset, max_col_offset))
            self._draw_detail_modal(max_x, max_y)
            self._draw_status_bar(max_y - 1, max_x, total_rows, max_col_offset)
            self.stdscr.refresh()
            return

        if num_cols > 0:
            headers, col_widths = self._compute_col_widths(grid_limit)
            max_col_offset = self._max_offset_for_widths(col_widths, grid_limit)
            self.col_offset = max(0, min(self.col_offset, max_col_offset))

            # Render Table Headers (line 1) and Separator (line 2), strictly clipped to grid_limit
            header_parts: list[str] = []
            sep_parts: list[str] = []
            used_x = 0
            for col_idx in range(self.col_offset, num_cols):
                if used_x >= grid_limit:
                    break
                if col_idx > self.col_offset:
                    sep_avail = grid_limit - used_x
                    if sep_avail <= 0:
                        break
                    header_parts.append(" | "[:sep_avail])
                    sep_parts.append("-+-"[:sep_avail])
                    used_x += min(3, sep_avail)
                if used_x >= grid_limit:
                    break
                w = col_widths[col_idx]
                cell_avail = min(w, grid_limit - used_x)
                header_parts.append(_fit_display_width(headers[col_idx], cell_avail))
                sep_parts.append("-" * cell_avail)
                used_x += cell_avail

            safe_addstr(self.stdscr, 1, 0, "".join(header_parts), curses.A_BOLD)
            safe_addstr(self.stdscr, 2, 0, "".join(sep_parts))

            # Render table rows in viewport, strictly clipped before panel_x (at grid_limit)
            for v_idx in range(viewport_height):
                row_idx = self.top_idx + v_idx
                y = 3 + v_idx
                if row_idx >= total_rows:
                    if total_rows == 0 and v_idx == 0:
                        note_avail = max(0, grid_limit - 2)
                        if note_avail > 0:
                            if self.search_query and self.truncated:
                                loaded_count = len(self.all_entries)
                                full_warn = _sanitize_cell_text(
                                    f"No matches in first {loaded_count} {self.label} "
                                    f"(partial/truncated). Press [a] or pass --all."
                                )
                                compact_warn = _sanitize_cell_text(
                                    f"0 matches in {loaded_count} (truncated: [a]/--all)"
                                )
                                if viewport_height == 1 and _display_width(full_warn) > note_avail:
                                    warn_lines = [compact_warn]
                                else:
                                    warn_lines = self._wrap_single_panel_line(
                                        full_warn, note_avail, ""
                                    )
                                for w_idx, w_line in enumerate(warn_lines[:viewport_height]):
                                    safe_addstr(
                                        self.stdscr,
                                        y + w_idx,
                                        2,
                                        _slice_display_width(w_line, note_avail),
                                        curses.A_DIM,
                                    )
                            else:
                                empty_note = (
                                    "No matching records found."
                                    if self.search_query
                                    else f"No {self.label} found."
                                )
                                safe_addstr(
                                    self.stdscr,
                                    y,
                                    2,
                                    _slice_display_width(empty_note, note_avail),
                                    curses.A_DIM,
                                )
                    break

                row_dict, _ = self.filtered_entries[row_idx]
                is_selected = row_idx == self.selected_idx
                base_attr = (curses.A_REVERSE | curses.A_BOLD) if is_selected else 0

                curr_x = 0
                for col_idx in range(self.col_offset, num_cols):
                    if curr_x >= grid_limit:
                        break
                    if col_idx > self.col_offset:
                        sep_avail = grid_limit - curr_x
                        if sep_avail <= 0:
                            break
                        sep_str = " | "[:sep_avail]
                        safe_addstr(self.stdscr, y, curr_x, sep_str, base_attr)
                        curr_x += len(sep_str)
                    if curr_x >= grid_limit:
                        break

                    col = self.fields[col_idx]
                    w = col_widths[col_idx]
                    raw_val = row_dict.get(col)
                    cell_text = self._format_cell(raw_val, key=str(col))
                    cell_avail = min(w, grid_limit - curr_x)
                    formatted_cell = _fit_display_width(cell_text, cell_avail)

                    col_attr = base_attr
                    if any(s in col.lower() for s in ("status", "state")):
                        status_attr = self._get_status_attr(cell_text)
                        if status_attr:
                            col_attr = base_attr | status_attr

                    safe_addstr(self.stdscr, y, curr_x, formatted_cell, col_attr)
                    curr_x += _display_width(formatted_cell)

        # Draw Side Inspection Panel if open
        if self.side_panel_open and panel_width > 0:
            self._draw_side_panel(panel_x, panel_width, max_y)

        # Draw Bottom Status / Filter Bar at line max_y - 1
        self._draw_status_bar(max_y - 1, max_x, total_rows, max_col_offset)

        self.stdscr.refresh()

    @staticmethod
    def _wrap_single_panel_line(line: str, max_w: int, eff_indent: str) -> list[str]:
        """Wrap a sanitized single line to max_w terminal display columns."""
        if not line or _display_width(line) <= max_w:
            return [line]

        clusters = list(_iter_graphemes(line))
        n = len(clusters)
        indent_w = _display_width(eff_indent)
        wrapped: list[str] = []
        pos = 0

        while pos < n:
            if not wrapped:
                prefix = ""
                avail = max_w
            else:
                prefix = eff_indent
                avail = max(1, max_w - indent_w)
                while pos < n and clusters[pos][0] == " ":
                    pos += 1
                if pos >= n:
                    break

            used = 0
            end = pos
            last_space_idx = -1
            seen_non_space = False
            while end < n:
                c_str, c_w = clusters[end]
                if used + c_w > avail:
                    break
                if c_str == " ":
                    if seen_non_space:
                        last_space_idx = end
                else:
                    seen_non_space = True
                used += c_w
                end += 1

            if end == n:
                chunk = "".join(c for c, _ in clusters[pos:end]).rstrip(" ")
                wrapped.append(f"{prefix}{chunk}")
                break

            if end == pos:
                wrapped.append(f"{prefix}{clusters[pos][0]}")
                pos += 1
            elif clusters[end][0] == " ":
                chunk = "".join(c for c, _ in clusters[pos:end]).rstrip(" ")
                wrapped.append(f"{prefix}{chunk}")
                pos = end
            elif last_space_idx != -1:
                chunk = "".join(c for c, _ in clusters[pos:last_space_idx]).rstrip(" ")
                wrapped.append(f"{prefix}{chunk}")
                pos = last_space_idx + 1
            else:
                chunk = "".join(c for c, _ in clusters[pos:end])
                wrapped.append(f"{prefix}{chunk}")
                pos = end

        return wrapped if wrapped else [_slice_display_width(line, max_w)]

    def _wrap_panel_line(
        self, text: str, content_w: int, attr: int = 0, cont_indent: str = "    "
    ) -> list[tuple[str, int]]:
        """Expand tabs, split line breaks, and wrap panel text within content_w display width."""
        if not text:
            return [("", attr)]

        max_w = max(1, content_w)
        eff_indent = cont_indent if max_w > _display_width(cont_indent) + 4 else ""
        normalized = (
            text.replace("\r\n", "\n")
            .replace("\r", "\n")
            .replace("\u2028", "\n")
            .replace("\u2029", "\n")
        )
        logical_lines = normalized.splitlines()
        if not logical_lines:
            return [("", attr)]

        result: list[tuple[str, int]] = []
        for idx, raw_line in enumerate(logical_lines):
            clean_line = _sanitize_cell_text(raw_line.expandtabs(4))
            if idx > 0:
                if not clean_line.strip():
                    result.append(("", attr))
                    continue
                clean_line = f"{eff_indent}{clean_line}"
            for wrapped_line in self._wrap_single_panel_line(clean_line, max_w, eff_indent):
                result.append((wrapped_line, attr))

        return result if result else [("", attr)]

    def _format_panel_scalar(self, val: Any, key: str | None = None) -> str:
        """Format scalar, boolean, datetime, or enum value while sanitizing C* controls."""
        if isinstance(val, Enum):
            val = val.value
        if val is None or val == "":
            return "-"
        if isinstance(val, bool):
            return "Yes" if val else "No"
        if isinstance(val, datetime):
            return val.strftime("%Y-%m-%d %H:%M")
        raw = str(val).replace("\r\n", "\n").replace("\r", "\n")
        return "".join(
            ch if (ch in ("\n", "\t") or not unicodedata.category(ch).startswith("C")) else " "
            for ch in raw
        )

    def _append_panel_value(
        self,
        lines: list[tuple[str, int]],
        display_key: str,
        value: Any,
        raw_key: str,
        content_w: int,
        indent: str = "  ",
    ) -> None:
        """Append formatted scalar or nested list/dict lines to the side panel."""
        if isinstance(value, dict):
            non_empty = {k: v for k, v in value.items() if v is not None and v != ""}
            if not non_empty:
                empty_dict_marker = "{}" if indent == "  " else "-"
                lines.extend(
                    self._wrap_panel_line(f"{indent}{display_key}: {empty_dict_marker}", content_w)
                )
                return
            lines.extend(self._wrap_panel_line(f"{indent}{display_key}:", content_w))
            for sub_k, sub_v in non_empty.items():
                self._append_panel_value(
                    lines,
                    str(sub_k),
                    sub_v,
                    str(sub_k),
                    content_w,
                    indent=indent + "  ",
                )
            return

        if isinstance(value, list):
            if not value:
                lines.extend(self._wrap_panel_line(f"{indent}{display_key}: []", content_w))
                return
            if all(isinstance(x, (str, int, float, bool, Enum, datetime)) for x in value):
                joined = ", ".join(self._format_panel_scalar(x) for x in value)
                lines.extend(
                    self._wrap_panel_line(
                        f"{indent}{display_key}: {joined}",
                        content_w,
                        cont_indent=indent + "  ",
                    )
                )
                return
            lines.extend(self._wrap_panel_line(f"{indent}{display_key}:", content_w))
            for entry in value:
                if isinstance(entry, dict):
                    entry_items = [
                        (ek, ev)
                        for ek, ev in entry.items()
                        if ev is not None and ev not in ("", [], {})
                    ]
                    if not entry_items:
                        lines.extend(self._wrap_panel_line(f"{indent}  - -", content_w))
                    elif len(entry_items) <= 4 and all(
                        isinstance(ev, (str, int, float, bool, Enum, datetime))
                        for _, ev in entry_items
                    ):
                        entry_pairs = [
                            f"{ek}: {self._format_panel_scalar(ev, key=str(ek))}"
                            for ek, ev in entry_items
                        ]
                        lines.extend(
                            self._wrap_panel_line(
                                f"{indent}  - {', '.join(entry_pairs)}",
                                content_w,
                                cont_indent=indent + "    ",
                            )
                        )
                    else:
                        first_k, first_v = entry_items[0]
                        if isinstance(first_v, (dict, list)):
                            lines.extend(self._wrap_panel_line(f"{indent}  -", content_w))
                            self._append_panel_value(
                                lines,
                                str(first_k),
                                first_v,
                                str(first_k),
                                content_w,
                                indent=indent + "    ",
                            )
                        else:
                            first_str = self._format_panel_scalar(first_v, key=str(first_k))
                            lines.extend(
                                self._wrap_panel_line(
                                    f"{indent}  - {first_k}: {first_str}",
                                    content_w,
                                    cont_indent=indent + "    ",
                                )
                            )
                        for ek, ev in entry_items[1:]:
                            self._append_panel_value(
                                lines,
                                str(ek),
                                ev,
                                str(ek),
                                content_w,
                                indent=indent + "    ",
                            )
                elif isinstance(entry, list):
                    self._append_panel_value(
                        lines,
                        "-",
                        entry,
                        "-",
                        content_w,
                        indent=indent + "  ",
                    )
                else:
                    lines.extend(
                        self._wrap_panel_line(
                            f"{indent}  - {self._format_panel_scalar(entry)}",
                            content_w,
                            cont_indent=indent + "    ",
                        )
                    )
            return

        v_str = self._format_panel_scalar(value, key=raw_key)
        lines.extend(
            self._wrap_panel_line(
                f"{indent}{display_key}: {v_str}",
                content_w,
                cont_indent=indent + "  ",
            )
        )

    @staticmethod
    def _is_record_detail(detail_obj: Any) -> bool:
        """Return True if *detail_obj* represents a clinical Record model or mapping."""
        if detail_obj is None:
            return False
        if type(detail_obj).__name__ == "Record" or hasattr(detail_obj, "record_data"):
            return True
        if isinstance(detail_obj, dict):
            return "record_data" in detail_obj or "recordData" in detail_obj
        return False

    def _is_records_view(self) -> bool:
        """Return True when the side panel should use clinical Record inspection headers."""
        if self.entity_kind is not None:
            return self.entity_kind.strip().lower() == "records"
        if self.label == "records":
            return True
        if self.filtered_entries and 0 <= self.selected_idx < len(self.filtered_entries):
            return self._is_record_detail(self.filtered_entries[self.selected_idx][1])
        if self.all_entries:
            return self._is_record_detail(self.all_entries[0][1])
        return False

    def _build_side_panel_lines(self, content_w: int) -> list[tuple[str, int]]:
        """Build wrapped metadata and variable lines for the selected side-panel entry."""
        is_records = self._is_records_view()
        _, detail_obj = self.filtered_entries[self.selected_idx]
        meta, variables = extract_item_details(detail_obj)

        lines: list[tuple[str, int]] = []
        primary_header = "RECORD METADATA" if is_records else f"{self.label.upper()} METADATA"
        lines.append((primary_header, curses.A_BOLD))

        record_primary_keys = [
            "record_id",
            "subject_key",
            "form_key",
            "record_status",
            "subject_status",
            "site_name",
            "date_created",
            "date_modified",
            "enrollment_start_date",
        ]
        if is_records:
            priority_keys = record_primary_keys
        else:
            seen_keys: set[str] = set()
            priority_keys = []
            for candidate in (*self.fields, *record_primary_keys):
                if candidate not in seen_keys:
                    seen_keys.add(candidate)
                    priority_keys.append(candidate)

        rendered_meta: set[str] = set()
        for k in priority_keys:
            if k in meta and meta[k] is not None and meta[k] != "":
                self._append_panel_value(
                    lines,
                    _format_header_label(k),
                    meta[k],
                    k,
                    content_w,
                )
                rendered_meta.add(k)

        other_meta = [
            (k, v) for k, v in meta.items() if k not in rendered_meta and v is not None and v != ""
        ]

        # If no priority keys matched for a non-record entity, show attributes directly under main header
        if not rendered_meta and not is_records and other_meta:
            for k, v in other_meta:
                self._append_panel_value(
                    lines,
                    _format_header_label(k),
                    v,
                    k,
                    content_w,
                )
                rendered_meta.add(k)
            other_meta = []

        if is_records or variables:
            lines.append(("", 0))
            lines.append(("FORM VARIABLES", curses.A_BOLD))
            if not variables:
                lines.append(("  (No submitted variables recorded)", curses.A_DIM))
            else:
                for var_key, var_val in sorted(variables.items()):
                    if var_val is None or var_val == "":
                        lines.extend(self._wrap_panel_line(f"  {var_key}: -", content_w))
                    else:
                        self._append_panel_value(lines, var_key, var_val, var_key, content_w)

        if other_meta:
            lines.append(("", 0))
            lines.append(("ADDITIONAL INFO", curses.A_BOLD))
            for k, v in other_meta:
                self._append_panel_value(
                    lines,
                    _format_header_label(k),
                    v,
                    k,
                    content_w,
                )

        return lines

    def _resolve_side_panel_max_scroll(self, max_y: int, max_x: int) -> int:
        """Return cached or freshly computed maximum side-panel or detail-modal scroll offset."""
        if self._side_panel_max_scroll is not None:
            return self._side_panel_max_scroll
        content_w = self._inspection_content_width(max_x)
        if (
            max_y < 5
            or content_w <= 0
            or not self.filtered_entries
            or not (0 <= self.selected_idx < len(self.filtered_entries))
        ):
            self._side_panel_max_scroll = 0
            return 0
        visible_slots = max(1, max_y - 5)
        lines = self._build_side_panel_lines(content_w)
        max_scroll = max(0, len(lines) - visible_slots)
        self._side_panel_max_scroll = max_scroll
        return max_scroll

    def _render_inspection_body(
        self,
        content_x: int,
        content_w: int,
        max_y: int,
        *,
        modal: bool = False,
    ) -> None:
        """Render scrollable metadata and variable lines inside a side panel or detail modal."""
        viewport_lines = max_y - 3
        is_records = self._is_records_view()
        if modal:
            long_title = _sanitize_cell_text(
                " RECORD DETAIL MODAL " if is_records else f" {self.label.upper()} DETAIL MODAL "
            )
            short_title = _sanitize_cell_text(
                " RECORD DETAILS " if is_records else f" {self.label.upper()} DETAILS "
            )
            panel_title = long_title if _display_width(long_title) <= content_w else short_title
        else:
            panel_title = _sanitize_cell_text(
                " RECORD INSPECTION " if is_records else f" {self.label.upper()} DETAILS "
            )
        safe_addstr(
            self.stdscr,
            1,
            content_x,
            _center_display_width(panel_title, content_w, "─"),
            curses.A_BOLD,
        )

        if not self.filtered_entries:
            empty_sel = "No record selected." if is_records else f"No {self.label} selected."
            safe_addstr(self.stdscr, 3, content_x, _slice_display_width(empty_sel, content_w))
            self._side_panel_max_scroll = 0
            self.side_panel_scroll = 0
            return

        lines = self._build_side_panel_lines(content_w)

        visible_slots = max(1, viewport_lines - 2)
        total_lines = len(lines)
        max_scroll = max(0, total_lines - visible_slots)
        self._side_panel_max_scroll = max_scroll
        self.side_panel_scroll = max(0, min(self.side_panel_scroll, max_scroll))

        for idx in range(visible_slots):
            line_idx = self.side_panel_scroll + idx
            y = 2 + idx
            if line_idx >= total_lines:
                break
            text, attr = lines[line_idx]
            safe_addstr(self.stdscr, y, content_x, _fit_display_width(text, content_w), attr)

        if max_scroll > 0 and max_y - 2 > 1:
            start_line = self.side_panel_scroll + 1
            end_line = min(total_lines, self.side_panel_scroll + visible_slots)
            up_cue = "▲ " if self.side_panel_scroll > 0 else ""
            down_cue = " ▼" if self.side_panel_scroll < max_scroll else ""
            range_cue = f"{up_cue}Lines {start_line}-{end_line} of {total_lines}{down_cue}"
            if modal:
                cue_candidates = [
                    f"{range_cue} (↑/↓, PgUp/PgDn)",
                    f"{range_cue} (↑/↓)",
                    range_cue,
                ]
            else:
                cue_candidates = [
                    f"{range_cue} ([ ] line, {{ }} page)",
                    f"{range_cue} ([ ]/{{ }})",
                    range_cue,
                ]
            cue_text = range_cue
            for candidate in cue_candidates:
                if _display_width(candidate) <= content_w:
                    cue_text = candidate
                    break
            safe_addstr(
                self.stdscr,
                max_y - 2,
                content_x,
                _fit_display_width(cue_text, content_w),
                curses.A_DIM,
            )

    def _build_help_overlay_lines(self, content_w: int) -> list[tuple[str, int]]:
        """Build wrapped shortcut lines for the read-only keyboard help overlay."""
        shortcuts: list[tuple[str, str]] = [
            ("Up/Down, k/j, PgUp/PgDn, Home/End", "Navigate rows (scrolls narrow modal)"),
            ("Left/Right, h/l", "Scroll wide table columns"),
            ("Enter / Space", "Toggle inspection panel or modal"),
            ("[ / ]  { / }", "Scroll split panel by line or page"),
            ("/", "Live search (Enter commits, Esc cancels)"),
            ("a", "Load all remaining pages when truncated"),
            ("?", "Toggle this shortcut overlay"),
            ("Esc", "Dismiss overlay, close panel, or clear filter"),
            ("q", "Quit"),
        ]

        wrapped_lines: list[tuple[str, int]] = []
        for keys, desc in shortcuts:
            wrapped_lines.extend(
                self._wrap_panel_line(f"  {keys}: {desc}", content_w, cont_indent="    ")
            )
        return wrapped_lines

    def _resolve_help_overlay_max_scroll(self, max_y: int, max_x: int) -> int:
        """Return cached or freshly computed maximum scroll offset for the help overlay."""
        if self._help_overlay_max_scroll is not None:
            return self._help_overlay_max_scroll
        if max_y < 5 or max_x < 24:
            self._help_overlay_max_scroll = 0
            return 0
        content_w = max(10, max_x - 2)
        wrapped_lines = self._build_help_overlay_lines(content_w)
        full_slots = max(1, max_y - 3)
        if len(wrapped_lines) <= full_slots:
            max_scroll = 0
        else:
            visible_slots = max(1, max_y - 4)
            max_scroll = max(0, len(wrapped_lines) - visible_slots)
        self._help_overlay_max_scroll = max_scroll
        return max_scroll

    def _draw_help_overlay(self, max_x: int, max_y: int) -> None:
        """Render a compact read-only keyboard shortcut overlay."""
        blank_row = " " * max_x
        for y in range(1, max_y - 1):
            safe_addstr(self.stdscr, y, 0, blank_row)

        content_x = 1
        content_w = max(10, max_x - 2)
        long_title = " KEYBOARD SHORTCUTS "
        short_title = " SHORTCUTS "
        title = long_title if _display_width(long_title) <= content_w else short_title
        safe_addstr(
            self.stdscr,
            1,
            content_x,
            _center_display_width(title, content_w, "─"),
            curses.A_BOLD,
        )

        wrapped_lines = self._build_help_overlay_lines(content_w)
        total_lines = len(wrapped_lines)
        full_slots = max(1, max_y - 3)
        overflows = total_lines > full_slots
        visible_slots = max(1, max_y - 4) if overflows else full_slots
        max_scroll = max(0, total_lines - visible_slots) if overflows else 0
        self._help_overlay_max_scroll = max_scroll
        self.help_overlay_scroll = max(0, min(self.help_overlay_scroll, max_scroll))

        for idx in range(visible_slots):
            line_idx = self.help_overlay_scroll + idx
            y = 2 + idx
            if line_idx >= total_lines or y >= max_y - 1:
                break
            text, attr = wrapped_lines[line_idx]
            safe_addstr(self.stdscr, y, content_x, _fit_display_width(text, content_w), attr)

        if max_scroll > 0 and max_y - 2 > 1:
            start_line = self.help_overlay_scroll + 1
            end_line = min(total_lines, self.help_overlay_scroll + visible_slots)
            up_cue = "▲ " if self.help_overlay_scroll > 0 else ""
            down_cue = " ▼" if self.help_overlay_scroll < max_scroll else ""
            range_cue = f"{up_cue}Lines {start_line}-{end_line} of {total_lines}{down_cue}"
            cue_candidates = [
                f"{range_cue} (↑/↓, PgUp/PgDn)",
                f"{range_cue} (↑/↓)",
                range_cue,
            ]
            cue_text = range_cue
            for candidate in cue_candidates:
                if _display_width(candidate) <= content_w:
                    cue_text = candidate
                    break
            safe_addstr(
                self.stdscr,
                max_y - 2,
                content_x,
                _fit_display_width(cue_text, content_w),
                curses.A_DIM,
            )

    def _draw_detail_modal(self, max_x: int, max_y: int) -> None:
        """Render the full-width detail modal for narrow 24..49-column terminal panes."""
        blank_row = " " * max_x
        for y in range(1, max_y - 1):
            safe_addstr(self.stdscr, y, 0, blank_row)
        content_x = 1
        content_w = max(10, max_x - 2)
        self._render_inspection_body(content_x, content_w, max_y, modal=True)

    def _draw_side_panel(self, panel_x: int, panel_width: int, max_y: int) -> None:
        """Render the side inspection panel displaying variables and metadata."""
        safe_addstr(self.stdscr, 0, panel_x, " " * panel_width)
        blank_row = "│" + (" " * max(0, panel_width - 1))
        for y in range(1, max_y - 1):
            safe_addstr(self.stdscr, y, panel_x, blank_row)
        content_x = panel_x + 2
        content_w = max(10, panel_width - 3)
        self._render_inspection_body(content_x, content_w, max_y, modal=False)

    def _full_truncation_notice(self) -> str:
        """Return a descriptive single-line truncation notice including [a] and --all."""
        raw = _sanitize_cell_text(self.status_notice) if self.status_notice else ""
        if raw and all(tok in raw for tok in ("truncated", "[a]", "--all")):
            return raw
        return (
            f"Showing first {len(self.all_entries)} {self.label} "
            f"(truncated; press [a] or pass --all)"
        )

    def _format_header_bar(
        self,
        grid_limit: int,
        total_rows: int,
        panel_width: int,
        *,
        modal_open: bool = False,
        help_open: bool = False,
    ) -> str:
        """Format line 0 title bar so truncation recovery cues fit narrow 43-col panes."""
        label_title = _sanitize_cell_text(self.label.title())
        mode_str = " [SEARCH MODE]" if self.is_searching else ""
        hc_str = " [HIGH-CONTRAST]" if self.is_high_contrast else ""
        if help_open:
            panel_str = " [SHORTCUTS]"
        elif modal_open:
            panel_str = " [DETAIL MODAL]"
        elif self.side_panel_open and panel_width > 0:
            panel_str = " [SIDE PANEL]"
        else:
            panel_str = ""
        filter_status = (
            _sanitize_cell_text(f' [Filter: "{self.search_query}"]') if self.search_query else ""
        )

        if self._transient_notice:
            clean_transient = _sanitize_cell_text(self._transient_notice)
            transient_candidates = [
                f"iMednet {label_title} Review ({total_rows} items) [{clean_transient}]"
                f"{filter_status}{panel_str}{mode_str}{hc_str}",
                f"{label_title} ({total_rows}) [{clean_transient}]",
                f"[{clean_transient}]",
            ]
            for candidate in transient_candidates:
                if _display_width(candidate) <= grid_limit:
                    return candidate
            return transient_candidates[-1]

        if self.truncated:
            full_notice = self._full_truncation_notice()
            candidates = [
                f"iMednet {label_title} Review ({total_rows} items) [{full_notice}]"
                f"{filter_status}{panel_str}{mode_str}{hc_str}",
                f"iMednet {label_title} Review ({total_rows} items) "
                f"[truncated: press [a] or --all]{filter_status}{panel_str}{mode_str}{hc_str}",
                f"iMednet {label_title} ({total_rows}) "
                f"[truncated: [a] load all | --all]{filter_status}{mode_str}{hc_str}",
                f"{label_title} ({total_rows}) [truncated: [a] | --all]{filter_status}",
                f"{label_title} ({total_rows}) [truncated: [a]/--all]",
                f"{label_title}:{total_rows} [truncated [a]/--all]",
                f"{total_rows} [truncated [a]/--all]",
            ]
            for candidate in candidates:
                if _display_width(candidate) <= grid_limit:
                    return candidate
            return candidates[-1]

        notice_str = f" [{_sanitize_cell_text(self.status_notice)}]" if self.status_notice else ""
        header_candidates = [
            f"iMednet {label_title} Review ({total_rows} items)"
            f"{notice_str}{filter_status}{panel_str}{mode_str}{hc_str}",
            f"{label_title} ({total_rows}){notice_str}{filter_status}{panel_str}{mode_str}{hc_str}",
            f"{label_title} ({total_rows}){panel_str}{mode_str}",
        ]
        for candidate in header_candidates:
            sanitized_cand = _sanitize_cell_text(candidate)
            if _display_width(sanitized_cand) <= grid_limit:
                return sanitized_cand
        return _sanitize_cell_text(header_candidates[0])

    @staticmethod
    def _slice_tail_display_width(text: str, max_width: int) -> str:
        """Slice text from the right by grapheme cluster without exceeding max_width."""
        if max_width <= 0 or not text:
            return ""
        tail_clusters: list[str] = []
        used = 0
        for cluster, width in reversed(list(_iter_graphemes(text))):
            if used + width > max_width:
                break
            tail_clusters.append(cluster)
            used += width
        tail_clusters.reverse()
        return "".join(tail_clusters)

    def _format_search_bar(self, bar_width: int) -> tuple[str, int]:
        """Format search prompt and cursor column so the typed tail stays visible."""
        clean_query = _sanitize_cell_text(self.search_query)
        query_w = _display_width(clean_query)
        full_label = "Filter (type to search): "

        if _display_width(full_label) + query_w + 1 <= bar_width or bar_width >= 50:
            label = full_label
        elif bar_width >= 17:
            label = "Filter: "
        elif bar_width >= 4:
            label = "/"
        else:
            label = ""

        avail_query_w = max(0, bar_width - _display_width(label) - 1)
        if query_w <= avail_query_w:
            visible_query = clean_query
        elif avail_query_w <= 0:
            visible_query = ""
        else:
            tail = self._slice_tail_display_width(clean_query, avail_query_w - 1)
            visible_query = f"…{tail}"

        prefix = f"{label}{visible_query}"
        prompt = f"{prefix}_"
        cursor_col = min(max(0, bar_width - 1), _display_width(prefix))
        return prompt, cursor_col

    def _draw_status_bar(
        self, y: int, max_x: int, total_rows: int, max_col_offset: int = 0
    ) -> None:
        """Render the status or filter input bar at the bottom of the screen."""
        bar_width = max(1, max_x - 1)
        if self.is_searching:
            prompt, cursor_col = self._format_search_bar(bar_width)
            safe_addstr(self.stdscr, y, 0, _fit_display_width(prompt, bar_width), curses.A_REVERSE)
            cursor_col = min(max(0, max_x - 1), cursor_col)
            with contextlib.suppress(curses.error):
                curses.curs_set(1)
            with contextlib.suppress(curses.error):
                self.stdscr.move(y, cursor_col)
        else:
            with contextlib.suppress(curses.error):
                curses.curs_set(0)
            pos_info = f"Row {self.selected_idx + 1}/{total_rows}" if total_rows > 0 else "0/0"
            num_cols = len(self.fields)
            has_cols = num_cols > 0 and (max_col_offset > 0 or self.col_offset > 0)
            col_info = f"  Col {self.col_offset + 1}/{num_cols}" if has_cols else ""
            col_compact = f" Col {self.col_offset + 1}/{num_cols}" if has_cols else ""

            if self.help_overlay_open:
                candidates = [
                    "[?]/[Esc] Close Help  [q] Quit",
                    "[?]/[Esc] Close [q] Quit",
                    "[?]/[Esc] [q]",
                ]
            elif self._transient_notice:
                clean_transient = _sanitize_cell_text(self._transient_notice)
                candidates = [
                    f"[↑/↓/←/→] Navigate  [/] Search  [Enter/Space] Inspect  [?] Help  [q] Quit  "
                    f"{pos_info}{col_info}  [{clean_transient}]",
                    f"[/] Find [?] Help [q] Quit {pos_info}{col_compact} [{clean_transient}]",
                    f"[{clean_transient}] {pos_info}",
                ]
            elif self._is_modal_inspection(max_x) and self.truncated:
                candidates = [
                    "↑/↓ PgUp/PgDn Scroll  [Esc] Close  [?] Help  [q] Quit  [truncated [a]/--all]",
                    "↑/↓ Scroll [Esc] Close [?] Help [q] [truncated [a]/--all]",
                    "↑/↓ Scroll [Esc] Close [q] [a]/--all",
                    "↑/↓ [Esc] Close [q]",
                ]
            elif self._is_modal_inspection(max_x):
                candidates = [
                    "↑/↓ PgUp/PgDn Scroll  [Esc] Close  [?] Help  [q] Quit",
                    "↑/↓ Scroll [Esc] Close [?] Help [q] Quit",
                    "↑/↓ Scroll [Esc] Close [?] [q]",
                    "↑/↓ [Esc] Close [q]",
                ]
            elif self.side_panel_open and self.truncated:
                full_notice = self._full_truncation_notice()
                candidates = [
                    f"[↑/↓/←/→] Navigate  [/] Search  [ ] line {{ }} page Scroll  "
                    f"[Esc] Close Panel  [?] Help  [a] Load All  [q] Quit  "
                    f"{pos_info}{col_info}  [{full_notice}]",
                    f"[ ]/{{ }} Scroll [Esc] Close ? Help q Quit {pos_info} [truncated [a]/--all]",
                    f"[ ]/{{ }} Scroll [Esc] Close ? Help q {pos_info}{col_compact} "
                    f"[truncated [a]/--all]",
                    f"[ ]/{{ }} Scroll [Esc] Close {pos_info} [truncated [a]/--all]",
                ]
            elif self.side_panel_open:
                extra = (
                    f"  [{_sanitize_cell_text(self.status_notice)}]" if self.status_notice else ""
                )
                candidates = [
                    f"[↑/↓/←/→] Navigate  [/] Search  [ ] line {{ }} page Scroll  "
                    f"[Esc] Close Panel  [?] Help  [q] Quit  {pos_info}{col_info}{extra}",
                    f"[/] Search  [ ]/{{ }} Scroll  [Esc] Close  [?] Help  "
                    f"[q] Quit  {pos_info}{col_compact}{extra}",
                    f"[/] Find [ ]/{{ }} Scroll [Esc] Close ? Help q Quit "
                    f"{pos_info}{col_compact}{extra}",
                    f"[ ]/{{ }} Scroll [Esc] Close [?] Help [q] Quit {pos_info}{extra}",
                    f"[ ]/{{ }} Scroll [Esc] Close [q] {pos_info}",
                ]
            elif self.truncated:
                full_notice = self._full_truncation_notice()
                candidates = [
                    f"[↑/↓/←/→] Navigate  [/] Search  [Enter/Space] Inspect  [?] Help  "
                    f"[a] Load All  [q] Quit  {pos_info}{col_info}  [{full_notice}]",
                    f"[/] Search [Enter] Inspect [?] Help [q] Quit {pos_info}{col_compact} "
                    f"[truncated: [a]/--all]",
                    f"/ Find Enter View ? Help q Quit {pos_info}{col_compact} "
                    f"[truncated [a]/--all]",
                    f"/ Find Enter View ? Help q Quit {pos_info} [truncated [a]/--all]",
                    f"/ Find ? Help q Quit {pos_info} [truncated [a]/--all]",
                ]
            else:
                notice_suffix = (
                    f"  [{_sanitize_cell_text(self.status_notice)}]" if self.status_notice else ""
                )
                candidates = [
                    f"[↑/↓/←/→] Navigate  [/] Search  [Enter/Space] Inspect  [?] Help  [q] Quit  "
                    f"{pos_info}{col_info}{notice_suffix}",
                    f"[/] Search [Enter] Inspect [?] Help [q] Quit "
                    f"{pos_info}{col_compact}{notice_suffix}",
                    f"/ Find Enter View ? Help q Quit {pos_info}{col_compact}{notice_suffix}",
                    f"[/] Find [Enter] Info [?] Help [q] Quit {pos_info}",
                    f"[/] [Enter] [?] [q] {pos_info}",
                ]

            help_text = candidates[-1]
            for candidate in candidates:
                if _display_width(candidate) <= bar_width:
                    help_text = candidate
                    break
            safe_addstr(
                self.stdscr, y, 0, _fit_display_width(help_text, bar_width), curses.A_REVERSE
            )

    def run(self) -> None:
        """Execute the interactive event loop until the user exits with 'q'."""
        while True:
            self.draw()
            try:
                get_wch = getattr(self.stdscr, "get_wch", None)
                if callable(get_wch):
                    ch = get_wch()
                    if not isinstance(ch, (int, str)):
                        ch = self.stdscr.getch()
                else:
                    ch = self.stdscr.getch()
            except AttributeError:
                try:
                    ch = self.stdscr.getch()
                except KeyboardInterrupt:
                    break
                except curses.error:
                    continue
            except KeyboardInterrupt:
                break
            except (curses.error, ValueError):
                continue

            if ch == curses.KEY_RESIZE:
                self._side_panel_max_scroll = None
                self._help_overlay_max_scroll = None
                self._clamp_viewport()
                with contextlib.suppress(*_CURSES_ERROR):
                    res_y, res_x = self.stdscr.getmaxyx()
                    if self.side_panel_open and res_y >= 5 and res_x >= 24:
                        max_scroll = self._resolve_side_panel_max_scroll(res_y, res_x)
                        self.side_panel_scroll = max(0, min(self.side_panel_scroll, max_scroll))
                    if self.help_overlay_open and res_y >= 5 and res_x >= 24:
                        help_max_scroll = self._resolve_help_overlay_max_scroll(res_y, res_x)
                        self.help_overlay_scroll = max(
                            0, min(self.help_overlay_scroll, help_max_scroll)
                        )
                self.col_offset = max(0, min(self.col_offset, self._max_col_offset()))
                continue

            if self.is_searching:
                self._handle_search_input(ch)
            else:
                should_exit = self._handle_normal_input(ch)
                if should_exit:
                    break

    def _handle_search_input(self, ch: int | str) -> None:
        """Handle keystrokes while search input mode is active."""
        if ch in (10, 13, curses.KEY_ENTER, "\n", "\r"):
            self.is_searching = False
            self._search_start_query = self.search_query
            with contextlib.suppress(curses.error):
                curses.curs_set(0)
        elif ch in (27, "\x1b"):
            self.is_searching = False
            with contextlib.suppress(curses.error):
                curses.curs_set(0)
            if self.search_query != self._search_start_query:
                self.search_query = self._search_start_query
                self.filter_entries()
            if not self.filtered_entries and self.search_query:
                self.search_query = ""
                self._search_start_query = ""
                self.filter_entries()
        elif ch in (curses.KEY_BACKSPACE, 127, 8, "\x7f", "\b"):
            if self.search_query:
                self.search_query = self.search_query[:-1]
                self.filter_entries()
        elif isinstance(ch, str):
            if ch and all(
                c.isprintable() and not unicodedata.category(c).startswith("C") for c in ch
            ):
                self.search_query += ch
                self.filter_entries()
        elif 32 <= ch <= 126:  # Printable ASCII code from getch() fallback
            self.search_query += chr(ch)
            self.filter_entries()

    def _handle_normal_input(self, ch: int | str) -> bool:
        """Handle keystrokes in normal navigation mode.

        Returns:
            True if loop should exit, False otherwise.
        """
        max_y, max_x = self.stdscr.getmaxyx()
        viewport_height = max(1, max_y - 4)
        total = len(self.filtered_entries)

        if ch in (ord("q"), ord("Q"), "q", "Q"):
            return True

        if ch in (ord("?"), "?"):
            self.help_overlay_open = not self.help_overlay_open
            self.help_overlay_scroll = 0
            self._help_overlay_max_scroll = None
            return False

        if self.help_overlay_open:
            if ch in (27, "\x1b"):
                self.help_overlay_open = False
                self.help_overlay_scroll = 0
                self._help_overlay_max_scroll = None
                return False

            max_scroll = self._resolve_help_overlay_max_scroll(max_y, max_x)
            clamped = max(0, min(self.help_overlay_scroll, max_scroll))
            page_step = max(1, max_y - 4)

            if ch in (curses.KEY_UP, ord("k"), "k", ord("["), "["):
                self.help_overlay_scroll = max(0, clamped - 1)
            elif ch in (curses.KEY_DOWN, ord("j"), "j", ord("]"), "]"):
                self.help_overlay_scroll = min(max_scroll, clamped + 1)
            elif ch in (curses.KEY_PPAGE, ord("{"), "{"):
                self.help_overlay_scroll = max(0, clamped - page_step)
            elif ch in (curses.KEY_NPAGE, ord("}"), "}"):
                self.help_overlay_scroll = min(max_scroll, clamped + page_step)
            elif ch in (curses.KEY_HOME, 362):
                self.help_overlay_scroll = 0
            elif ch in (curses.KEY_END, 385):
                self.help_overlay_scroll = max_scroll
            return False

        if ch in (ord(" "), " ", 10, 13, curses.KEY_ENTER, "\n", "\r"):
            self.side_panel_open = not self.side_panel_open
            self.side_panel_scroll = 0
            self._side_panel_max_scroll = None
            self.col_offset = max(0, min(self.col_offset, self._max_col_offset()))
            return False

        if self._is_modal_inspection(max_x):
            if ch in (27, "\x1b"):
                self._transient_notice = None
                self.side_panel_open = False
                self.side_panel_scroll = 0
                self._side_panel_max_scroll = None
                self.col_offset = max(0, min(self.col_offset, self._max_col_offset()))
                return False

            if ch in (ord("a"), ord("A"), "a", "A"):
                self.action_load_all()
                self._side_panel_max_scroll = None
                return False

            max_scroll = self._resolve_side_panel_max_scroll(max_y, max_x)
            clamped = max(0, min(self.side_panel_scroll, max_scroll))
            page_step = max(1, max_y - 5)

            if ch in (curses.KEY_UP, ord("k"), "k", ord("["), "["):
                self.side_panel_scroll = max(0, clamped - 1)
            elif ch in (curses.KEY_DOWN, ord("j"), "j", ord("]"), "]"):
                self.side_panel_scroll = min(max_scroll, clamped + 1)
            elif ch in (curses.KEY_PPAGE, ord("{"), "{"):
                self.side_panel_scroll = max(0, clamped - page_step)
            elif ch in (curses.KEY_NPAGE, ord("}"), "}"):
                self.side_panel_scroll = min(max_scroll, clamped + page_step)
            elif ch in (curses.KEY_HOME, 362):
                self.side_panel_scroll = 0
            elif ch in (curses.KEY_END, 385):
                self.side_panel_scroll = max_scroll
            return False

        if ch in (ord("/"), "/"):
            self._transient_notice = None
            if self.filtered_entries and 0 <= self.selected_idx < len(self.filtered_entries):
                curr_entry = self.filtered_entries[self.selected_idx]
                curr_offset = max(0, self.selected_idx - self.top_idx)
                self._last_match_anchor = (curr_entry, curr_offset, self.top_idx)
                if not self.search_query.strip():
                    self._session_anchor = (curr_entry, curr_offset, self.top_idx)
                    self._manual_nav_in_filter = False
            self._search_start_query = self.search_query
            self.is_searching = True
            return False

        if ch in (ord("a"), ord("A"), "a", "A"):
            self.action_load_all()
            return False

        if ch in (27, "\x1b"):  # Escape closes open panel/modal first, then clears active filter
            self._transient_notice = None
            if self.side_panel_open:
                self.side_panel_open = False
                self.side_panel_scroll = 0
                self._side_panel_max_scroll = None
                self.col_offset = max(0, min(self.col_offset, self._max_col_offset()))
                return False
            if self.search_query:
                self.search_query = ""
                self._search_start_query = ""
                self.filter_entries()
            return False

        if ch in (curses.KEY_UP, ord("k"), "k"):
            if total > 0 and self.selected_idx > 0:
                self.selected_idx -= 1
                self.side_panel_scroll = 0
                self._side_panel_max_scroll = None
                self._record_manual_anchor(max_y)

        elif ch in (curses.KEY_DOWN, ord("j"), "j"):
            if total > 0 and self.selected_idx < total - 1:
                self.selected_idx += 1
                self.side_panel_scroll = 0
                self._side_panel_max_scroll = None
                self._record_manual_anchor(max_y)

        elif ch in (curses.KEY_LEFT, ord("h"), "h"):
            if self.col_offset > 0:
                self.col_offset = min(self.col_offset - 1, self._max_col_offset())

        elif ch in (curses.KEY_RIGHT, ord("l"), "l"):
            max_col = self._max_col_offset()
            if self.col_offset < max_col:
                self.col_offset += 1
            else:
                self.col_offset = max_col

        elif ch == curses.KEY_PPAGE:  # Page Up
            if total > 0:
                self.selected_idx = max(0, self.selected_idx - viewport_height)
                self.side_panel_scroll = 0
                self._side_panel_max_scroll = None
                self._record_manual_anchor(max_y)

        elif ch == curses.KEY_NPAGE:  # Page Down
            if total > 0:
                self.selected_idx = min(total - 1, self.selected_idx + viewport_height)
                self.side_panel_scroll = 0
                self._side_panel_max_scroll = None
                self._record_manual_anchor(max_y)

        elif ch in (curses.KEY_HOME, 362):  # Home
            if total > 0:
                self.selected_idx = 0
                self.side_panel_scroll = 0
                self._side_panel_max_scroll = None
                self._record_manual_anchor(max_y)

        elif ch in (curses.KEY_END, 385):  # End
            if total > 0:
                self.selected_idx = total - 1
                self.side_panel_scroll = 0
                self._side_panel_max_scroll = None
                self._record_manual_anchor(max_y)

        elif (
            ch in (ord("["), ord("]"), ord("{"), ord("}"), "[", "]", "{", "}")
            and self.side_panel_open
        ):
            max_scroll = self._resolve_side_panel_max_scroll(max_y, max_x)
            clamped = max(0, min(self.side_panel_scroll, max_scroll))
            step = max(1, max_y - 5) if ch in (ord("{"), ord("}"), "{", "}") else 1
            if ch in (ord("["), ord("{"), "[", "{"):
                self.side_panel_scroll = max(0, clamped - step)
            else:
                self.side_panel_scroll = min(max_scroll, clamped + step)

        return False


def run_interactive_grid(
    items: Sequence[dict[str, Any]],
    fields: list[str],
    label: str = "records",
    details: Sequence[Any] | None = None,
    is_high_contrast: bool | None = None,
    status_notice: str | None = None,
    truncated: bool | None = None,
    on_load_all: Callable[[], Any] | None = None,
    entity_kind: str | None = None,
) -> bool:
    """Launch the curses interactive data grid.

    Args:
        items: List of dictionary rows for table columns.
        fields: Column field names.
        label: Entity label (e.g. 'records', 'subjects').
        details: Optional list of full domain models for variable inspection.
        is_high_contrast: Optional high-contrast mode override.
        status_notice: Optional truncation/status notice to render in the grid bars.
        truncated: Whether initial rows represent a truncated subset of server items.
        on_load_all: Optional callback draining remaining pages on ``[a]``.
        entity_kind: Optional canonical entity kind (e.g. 'records') for side-panel layout.

    Returns:
        True if the interactive grid ran and exited normally, False if curses
        could not be initialized.
    """
    if curses is None:
        return False

    with contextlib.suppress(locale.Error):
        locale.setlocale(locale.LC_ALL, "")

    try:

        def _curses_main(stdscr: Any) -> None:
            grid = InteractiveDataGrid(
                stdscr,
                items=items,
                fields=fields,
                label=label,
                details=details,
                is_high_contrast=is_high_contrast,
                status_notice=status_notice,
                truncated=truncated,
                on_load_all=on_load_all,
                entity_kind=entity_kind,
            )
            grid.run()

        curses.wrapper(_curses_main)
        return True
    except _CURSES_ERROR:
        return False
    except Exception:
        # Guarantee terminal restoration if any unexpected error occurs
        if curses is not None:
            with contextlib.suppress(*_CURSES_ERROR):
                curses.endwin()
        return False
