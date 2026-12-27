"""Command palette providers, debounced server lookup, and keyboard help modal for iMednet TUI."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Protocol, runtime_checkable

from rich.text import Text
from textual.binding import Binding, BindingType
from textual.command import CommandPalette, DiscoveryHit, Hit, Hits, Provider
from textual.containers import Container, VerticalScroll
from textual.content import Content
from textual.screen import ModalScreen
from textual.widgets import Static

from imednet.spi.cli import mask_cli_models, resolve_cli_sensitivity_registry
from imednet.spi.utils import SensitivityRegistry, sanitize_diagnostic_text

if TYPE_CHECKING:
    from textual.app import ComposeResult

__all__ = [
    "DEFAULT_SEARCH_DEBOUNCE_SECONDS",
    "HelpModalScreen",
    "ImednetCommandPalette",
    "ImednetGlobalSearchProvider",
    "ImednetScopedSearchProvider",
    "ImednetSearchProvider",
    "ParsedSearchQuery",
    "SearchScope",
    "ServerSearchCoordinator",
    "parse_search_query",
]

SearchScope = Literal["study", "site", "subject", "job", "log"]

ALL_SEARCH_SCOPES: tuple[SearchScope, ...] = ("study", "site", "subject", "job", "log")

DEFAULT_SEARCH_DEBOUNCE_SECONDS: float = 0.3
SERVER_SEARCH_RESULT_LIMIT: int = 25

_SCOPE_PREFIX_RE = re.compile(r"^(study|site|subject|job|log):(.*)$", re.IGNORECASE)
_FIELD_EXPR_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*==?\s*(.+)$")
_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")

# Verified SDK filter attributes mapped from canonical snake_case -> SDK filter key
STUDY_FILTER_KEYS: dict[str, str] = {
    "sponsor_key": "sponsor_key",
    "sponsorkey": "sponsor_key",
    "study_key": "study_key",
    "studykey": "study_key",
    "study_id": "study_id",
    "studyid": "study_id",
    "study_name": "study_name",
    "studyname": "study_name",
    "study_description": "study_description",
    "studydescription": "study_description",
    "study_type": "study_type",
    "studytype": "study_type",
    "date_created": "date_created",
    "datecreated": "date_created",
    "date_modified": "date_modified",
    "datemodified": "date_modified",
    "last_updated": "last_updated",
    "lastupdated": "last_updated",
}

SITE_FILTER_KEYS: dict[str, str] = {
    "site_id": "site_id",
    "siteid": "site_id",
    "site_name": "site_name",
    "sitename": "site_name",
    "site_enrollment_status": "site_enrollment_status",
    "siteenrollmentstatus": "site_enrollment_status",
    "date_created": "date_created",
    "datecreated": "date_created",
    "date_modified": "date_modified",
    "datemodified": "date_modified",
    "last_updated": "last_updated",
    "lastupdated": "last_updated",
}

SUBJECT_FILTER_KEYS: dict[str, str] = {
    "subject_id": "subject_id",
    "subjectid": "subject_id",
    "subject_oid": "subject_oid",
    "subjectoid": "subject_oid",
    "subject_key": "subject_key",
    "subjectkey": "subject_key",
    "subject_status": "subject_status",
    "subjectstatus": "subject_status",
    "site_id": "site_id",
    "siteid": "site_id",
    "site_name": "site_name",
    "sitename": "site_name",
    "deleted": "deleted",
    "enrollment_start_date": "enrollment_start_date",
    "enrollmentstartdate": "enrollment_start_date",
    "date_created": "date_created",
    "datecreated": "date_created",
    "date_modified": "date_modified",
    "datemodified": "date_modified",
    "last_updated": "last_updated",
    "lastupdated": "last_updated",
}

_VERIFIED_FILTERS_BY_SCOPE: dict[str, dict[str, str]] = {
    "study": STUDY_FILTER_KEYS,
    "site": SITE_FILTER_KEYS,
    "subject": SUBJECT_FILTER_KEYS,
}

_SCOPE_LABELS: dict[SearchScope, str] = {
    "study": "Studies",
    "site": "Sites",
    "subject": "Subjects",
    "job": "Jobs",
    "log": "Logs",
}


@dataclass(frozen=True)
class ParsedSearchQuery:
    """Structured representation of a command palette search query."""

    raw: str
    scope: SearchScope | None
    term: str
    field: str | None = None
    field_value: str | None = None


def _to_snake_case(name: str) -> str:
    """Convert a camelCase or mixed identifier to lowercase snake_case."""
    return _CAMEL_BOUNDARY_RE.sub(r"\1_\2", name).lower()


def _to_camel_case(name: str) -> str:
    """Convert a snake_case identifier to camelCase."""
    parts = [part for part in name.split("_") if part]
    if not parts:
        return name
    return parts[0].lower() + "".join(part.capitalize() for part in parts[1:])


def parse_search_query(
    raw_query: str,
    *,
    default_scope: SearchScope | None = None,
) -> ParsedSearchQuery:
    """Parse optional scope prefixes and ``field=value`` filter expressions from ``raw_query``.

    Supports ``study:``, ``site:``, ``subject:``, ``job:``, and ``log:`` prefixes.
    """
    stripped = raw_query.strip()
    scope: SearchScope | None = default_scope
    remainder = stripped

    prefix_match = _SCOPE_PREFIX_RE.match(stripped)
    if prefix_match is not None:
        matched_scope = prefix_match.group(1).lower()
        scope = matched_scope  # type: ignore[assignment]
        remainder = prefix_match.group(2).strip()

    field: str | None = None
    field_value: str | None = None
    field_match = _FIELD_EXPR_RE.match(remainder)
    if field_match is not None:
        field = field_match.group(1).strip()
        field_value = field_match.group(2).strip()

    return ParsedSearchQuery(
        raw=raw_query,
        scope=scope,
        term=remainder,
        field=field,
        field_value=field_value,
    )


def is_sensitive_filter_field(
    field_name: str,
    registry: SensitivityRegistry | None,
    *,
    mask_phi: bool,
) -> bool:
    """Return True when ``field_name`` is marked sensitive in ``registry`` under ``mask_phi``."""
    if not mask_phi or registry is None or not field_name:
        return False
    snake = _to_snake_case(field_name)
    camel = _to_camel_case(snake)
    candidates = {field_name, field_name.lower(), snake, camel}
    if any(registry.is_exempt(candidate) for candidate in candidates):
        return False
    return any(registry.is_sensitive(candidate) for candidate in candidates)


def resolve_verified_filter_key(scope: SearchScope, field_name: str) -> str | None:
    """Map ``field_name`` to a verified SDK filter key for ``scope``, or ``None`` if unsupported."""
    allowed = _VERIFIED_FILTERS_BY_SCOPE.get(scope)
    if not allowed:
        return None
    normalized = _to_snake_case(field_name)
    if normalized in allowed:
        return allowed[normalized]
    compact = field_name.lower().replace("_", "")
    return allowed.get(compact)


@dataclass(frozen=True)
class ServerLookupResult:
    """Outcome of a debounced server-backed search call."""

    items: tuple[Any, ...] = ()
    error_notice: str | None = None
    stale: bool = False
    cancelled: bool = False


class ServerSearchCoordinator:
    """Coordinates debounced server-backed lookups with cancellation and stale-response guarding."""

    def __init__(self, *, debounce_seconds: float = DEFAULT_SEARCH_DEBOUNCE_SECONDS) -> None:
        """Initialize the coordinator with a configurable debounce interval."""
        self.debounce_seconds = max(0.0, float(debounce_seconds))
        self._request_id: int = 0
        self._active_task: asyncio.Task[Any] | None = None

    @property
    def current_request_id(self) -> int:
        """Return the latest monotonic search request ID."""
        return self._request_id

    def next_request_id(self) -> int:
        """Increment and return a new request ID while cancelling any superseded server task."""
        self._request_id += 1
        self.cancel_pending()
        return self._request_id

    def cancel_pending(self) -> None:
        """Cancel any in-flight server lookup task."""
        task = self._active_task
        self._active_task = None
        if task is not None and not task.done():
            task.cancel()

    async def execute_debounced(
        self,
        request_id: int,
        fetch_coro_factory: Callable[[], Any],
        *,
        registry: SensitivityRegistry | None = None,
    ) -> ServerLookupResult:
        """Wait for the debounce window, invoke ``fetch_coro_factory``, and discard stale results."""
        if self.debounce_seconds > 0:
            try:
                await asyncio.sleep(self.debounce_seconds)
            except asyncio.CancelledError:
                return ServerLookupResult(cancelled=True)

        if request_id != self._request_id:
            return ServerLookupResult(stale=True)

        task: asyncio.Task[Any] = asyncio.create_task(fetch_coro_factory())
        self._active_task = task
        try:
            raw_result = await task
        except asyncio.CancelledError:
            return ServerLookupResult(cancelled=True)
        except Exception as exc:
            if request_id != self._request_id:
                return ServerLookupResult(stale=True)
            sanitized_err = sanitize_diagnostic_text(exc, registry=registry)
            logging.getLogger("imednet_tui").warning(
                "Server-backed palette search failed; falling back to in-memory matches: %s",
                sanitized_err,
            )
            return ServerLookupResult(
                error_notice=(
                    f"Server lookup unavailable ({sanitized_err}); showing in-memory matches only."
                )
            )
        finally:
            if self._active_task is task:
                self._active_task = None

        if request_id != self._request_id:
            return ServerLookupResult(stale=True)

        items = raw_result[0] if isinstance(raw_result, tuple) else raw_result
        return ServerLookupResult(items=tuple(items))


@runtime_checkable
class _SearchableDashboard(Protocol):
    """Protocol describing the dashboard surface consumed by command palette providers."""

    sdk: Any
    mask_phi: bool
    selected_study_key: str | None
    selected_site_id: str | None
    search_coordinator: ServerSearchCoordinator
    pending_search_scope: SearchScope | None

    def active_phi_registry(self, study_key: str | None = None) -> SensitivityRegistry: ...

    def active_search_scope(self) -> SearchScope: ...

    def get_searchable_studies(self) -> list[tuple[str, str]]: ...

    def get_searchable_sites(self) -> list[tuple[str, str, str]]: ...

    def get_searchable_subjects(self) -> list[tuple[int, str, str, str, str]]: ...

    def get_searchable_jobs(self) -> list[tuple[str, str, str]]: ...

    def get_searchable_logs(self) -> list[tuple[int, str, str]]: ...

    def is_scope_truncated(self, scope: SearchScope) -> bool: ...

    async def fetch_server_search_items(
        self,
        scope: SearchScope,
        filters: dict[str, Any],
        *,
        limit: int = SERVER_SEARCH_RESULT_LIMIT,
    ) -> list[Any]: ...

    def select_study_from_search(self, study_key: str, study_name: str) -> None: ...

    def select_site_from_search(
        self,
        site_id: str,
        site_name: str,
        display_site_id: str | None = None,
    ) -> None: ...

    def select_subject_from_search(
        self,
        subject_key: str,
        site_label: str,
        status: str,
        created: str,
    ) -> None: ...

    def select_job_from_search(self, job_id: str) -> None: ...

    def select_log_from_search(self, line_index: int) -> None: ...

    def format_masked_server_study(self, study: Any) -> tuple[str, str]: ...

    def format_masked_server_site(
        self, raw_site: Any, masked_site: Any
    ) -> tuple[str, str, str]: ...

    def format_masked_server_subject(
        self,
        masked_subject: Any,
        registry: SensitivityRegistry,
    ) -> tuple[str, str, str, str]: ...

    def jump_to_pane(self, pane_number: int) -> None: ...


class ImednetCommandPalette(CommandPalette):
    """CommandPalette subclass that mirrors the application's high-contrast class."""

    def on_mount(self) -> None:
        """Synchronize high-contrast class with the parent application on mount."""
        if getattr(self.app, "high_contrast_enabled", False) or "high-contrast" in self.app.classes:
            self.add_class("high-contrast")


class ImednetSearchProvider(Provider):
    """Base Textual CommandPalette Provider for cross-pane and scoped iMednet search."""

    default_scope: ClassVar[SearchScope | None] = None

    def _dashboard(self) -> _SearchableDashboard | None:
        """Return the calling dashboard screen if it satisfies ``_SearchableDashboard``."""
        if isinstance(self.screen, _SearchableDashboard):
            return self.screen
        return None

    def _effective_default_scope(self, dashboard: _SearchableDashboard) -> SearchScope | None:
        """Resolve the default scope for unprefixed queries."""
        del dashboard
        return self.default_scope

    def _noop(self) -> None:
        """No-op command callback for informational notices."""

    def _profile_commands(self) -> tuple[tuple[str, str, Callable[[], Any]], ...]:
        """Return profile/environment management commands exposed by the parent app."""
        commands: list[tuple[str, str, Callable[[], Any]]] = []
        open_switcher = getattr(self.app, "action_open_profile_switcher", None)
        if callable(open_switcher):
            commands.append(
                (
                    "Switch Profile / Environment (p)",
                    "Open profile switcher modal to change environments or confirm PROD switch",
                    open_switcher,
                )
            )
        open_veeva = getattr(self.app, "action_open_veeva_sync", None)
        if callable(open_veeva):
            commands.append(
                (
                    "Sync Study to Veeva Vault (v)",
                    "Preview the selected Study's Subject and Visit changes before writing to Vault",
                    open_veeva,
                )
            )
        toggle_sim = getattr(self.app, "action_toggle_simulation", None)
        if callable(toggle_sim):
            commands.append(
                (
                    "Toggle Simulation Mode",
                    "Switch between Simulation mode and the active live profile in place",
                    toggle_sim,
                )
            )
        reload_creds = getattr(self.app, "action_reload_credentials", None)
        if callable(reload_creds):
            commands.append(
                (
                    "Reload Credentials",
                    "Re-read credentials from CredentialSource, environment, or .env and rebind SDK",
                    reload_creds,
                )
            )
        return tuple(commands)

    async def discover(self) -> Hits:
        """Yield quick-jump hints, profile commands, and scope prefixes when the palette opens empty."""
        dashboard = self._dashboard()
        if dashboard is None:
            return
        default_scope = self._effective_default_scope(dashboard)
        if default_scope is not None:
            label = _SCOPE_LABELS[default_scope]
            yield DiscoveryHit(
                Text(
                    f"[{label}] Type to search {label.lower()} "
                    "(or use study:/site:/subject:/job:/log:)"
                ),
                self._noop,
                help=f"Scoped to {label}. Prefix with another scope to search elsewhere.",
            )
        else:
            for title, help_text, callback in self._profile_commands():
                yield DiscoveryHit(
                    Text(title),
                    callback,
                    help=help_text,
                )
            pane_shortcuts: tuple[tuple[int, str, str], ...] = (
                (1, "Jump to Studies (1)", "Focus Studies pane or type 'study:<query>'"),
                (2, "Jump to Sites (2)", "Focus Sites pane or type 'site:<query>'"),
                (3, "Jump to Subjects (3)", "Focus Subjects pane or type 'subject:<query>'"),
                (4, "Jump to Jobs (4)", "Switch to Jobs tab or type 'job:<query>'"),
                (5, "Jump to Logs (5)", "Switch to Logs tab or type 'log:<query>'"),
            )
            for pane_num, title, help_text in pane_shortcuts:
                yield DiscoveryHit(
                    Text(title),
                    functools.partial(dashboard.jump_to_pane, pane_num),
                    help=help_text,
                )

    def _build_server_filters(
        self,
        dashboard: _SearchableDashboard,
        scope: SearchScope,
        parsed: ParsedSearchQuery,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Build verified SDK filters for ``scope`` or return a PHI-block/unsupported message."""
        if scope not in _VERIFIED_FILTERS_BY_SCOPE:
            return None, None
        study_key = dashboard.selected_study_key
        if scope in ("site", "subject") and not study_key:
            return None, None
        reg = dashboard.active_phi_registry(study_key if scope != "study" else None)

        if parsed.field is not None and parsed.field_value is not None:
            if is_sensitive_filter_field(parsed.field, reg, mask_phi=dashboard.mask_phi):
                return (
                    None,
                    f"[PHI Masked] Querying sensitive field '{parsed.field}' is blocked "
                    "while PHI masking is enabled.",
                )
            verified_key = resolve_verified_filter_key(scope, parsed.field)
            if verified_key is None:
                return None, None
            filters: dict[str, Any] = {verified_key: parsed.field_value}
            if (
                scope == "subject"
                and dashboard.selected_site_id is not None
                and verified_key != "site_id"
            ):
                filters["site_id"] = dashboard.selected_site_id
            return filters, None

        term = parsed.term.strip()
        if not term:
            return None, None

        if scope == "study":
            candidate_key = "study_key"
        elif scope == "site":
            candidate_key = "site_id" if term.isdigit() else "site_name"
        else:
            candidate_key = "subject_key"

        if is_sensitive_filter_field(candidate_key, reg, mask_phi=dashboard.mask_phi):
            return (
                None,
                f"[PHI Masked] Querying sensitive field '{candidate_key}' is blocked "
                "while PHI masking is enabled.",
            )

        filters = {candidate_key: term}
        if scope == "subject" and dashboard.selected_site_id is not None:
            filters["site_id"] = dashboard.selected_site_id
        return filters, None

    def _score_match(self, needle: str, haystack: str) -> float:
        """Compute a deterministic match score between ``needle`` and ``haystack``."""
        if not needle:
            return 0.5
        lowered_needle = needle.lower()
        lowered_haystack = haystack.lower()
        if lowered_needle == lowered_haystack:
            return 1.0
        if lowered_haystack.startswith(lowered_needle):
            return 0.9
        if lowered_needle in lowered_haystack:
            return 0.75
        matcher = self.matcher(needle)
        return float(matcher.match(haystack))

    def _format_hit_display(
        self,
        tag: str,
        text: str,
        matcher: Any | None = None,
    ) -> Content:
        """Build a literal Textual ``Content`` label with optional match highlighting."""
        highlighted = matcher.highlight(text) if matcher is not None else Content(text)
        return Content.assemble((f"[{tag}] ", "bold"), highlighted)

    def _yield_in_memory_hits(
        self,
        dashboard: _SearchableDashboard,
        scopes: tuple[SearchScope, ...],
        needle: str,
    ) -> tuple[list[Hit], set[tuple[str, str]]]:
        """Search masked in-memory records across ``scopes`` for instant feedback."""
        hits: list[Hit] = []
        seen: set[tuple[str, str]] = set()
        matcher = self.matcher(needle) if needle else None

        for scope in scopes:
            if scope == "study":
                for study_key, study_name in dashboard.get_searchable_studies():
                    text = f"{study_name} ({study_key})"
                    score = self._score_match(needle, text)
                    if score <= 0:
                        continue
                    seen.add(("study", study_key))
                    hits.append(
                        Hit(
                            score,
                            self._format_hit_display("Study", text, matcher),
                            functools.partial(
                                dashboard.select_study_from_search,
                                study_key,
                                study_name,
                            ),
                            text=text,
                            help=f"Select study {study_key}",
                        )
                    )
            elif scope == "site":
                for site_id, site_name, display_site_id in dashboard.get_searchable_sites():
                    text = f"{site_name} ({display_site_id})"
                    score = self._score_match(needle, text)
                    if score <= 0:
                        continue
                    seen.add(("site", site_id))
                    hits.append(
                        Hit(
                            score,
                            self._format_hit_display("Site", text, matcher),
                            functools.partial(
                                dashboard.select_site_from_search,
                                site_id,
                                site_name,
                                display_site_id,
                            ),
                            text=text,
                            help=f"Filter subjects by site {display_site_id}",
                        )
                    )
            elif scope == "subject":
                for (
                    _idx,
                    sub_key,
                    site_label,
                    status,
                    created,
                ) in dashboard.get_searchable_subjects():
                    text = f"{sub_key} | {site_label} | {status}"
                    score = self._score_match(needle, text)
                    if score <= 0:
                        continue
                    seen.add(("subject", sub_key))
                    hits.append(
                        Hit(
                            score,
                            self._format_hit_display("Subject", text, matcher),
                            functools.partial(
                                dashboard.select_subject_from_search,
                                sub_key,
                                site_label,
                                status,
                                created,
                            ),
                            text=text,
                            help=f"Focus subject {sub_key} ({status})",
                        )
                    )
            elif scope == "job":
                for job_id, batch_id, state in dashboard.get_searchable_jobs():
                    text = f"{batch_id} [{state}]"
                    score = self._score_match(needle, text)
                    if score <= 0:
                        continue
                    seen.add(("job", job_id))
                    hits.append(
                        Hit(
                            score,
                            self._format_hit_display("Job", text, matcher),
                            functools.partial(dashboard.select_job_from_search, job_id),
                            text=text,
                            help=f"Jump to Jobs tab and focus {batch_id}",
                        )
                    )
            elif scope == "log":
                for line_idx, level, log_text in dashboard.get_searchable_logs():
                    searchable = f"[{level}] {log_text}"
                    score = self._score_match(needle, searchable)
                    if score <= 0:
                        continue
                    seen.add(("log", str(line_idx)))
                    preview = log_text if len(log_text) <= 96 else f"{log_text[:93]}..."
                    display_text = f"[{level}] {preview}"
                    hits.append(
                        Hit(
                            score,
                            self._format_hit_display("Log", display_text, matcher),
                            functools.partial(dashboard.select_log_from_search, line_idx),
                            text=searchable,
                            help=f"Jump to Logs tab (line {line_idx + 1})",
                        )
                    )
        return hits, seen

    async def search(self, query: str) -> Hits:
        """Search masked in-memory records immediately, then perform debounced server lookup."""
        dashboard = self._dashboard()
        if dashboard is None:
            return

        default_scope = self._effective_default_scope(dashboard)
        parsed = parse_search_query(query, default_scope=default_scope)
        target_scopes: tuple[SearchScope, ...] = (
            (parsed.scope,) if parsed.scope is not None else ALL_SEARCH_SCOPES
        )

        # Always check explicit field sensitivity before yielding in-memory or server hits
        if parsed.field is not None:
            reg = dashboard.active_phi_registry()
            if is_sensitive_filter_field(parsed.field, reg, mask_phi=dashboard.mask_phi):
                dashboard.search_coordinator.cancel_pending()
                yield Hit(
                    1.0,
                    Text(f"[PHI Masked] Querying sensitive field '{parsed.field}' is blocked"),
                    self._noop,
                    help="Disable PHI masking (--no-mask-phi) only in authorized environments.",
                )
                return

        needle = parsed.field_value if parsed.field_value is not None else parsed.term
        if default_scope is None and parsed.scope is None and needle:
            cmd_matcher = self.matcher(needle)
            for title, help_text, callback in self._profile_commands():
                score = self._score_match(needle, title)
                if score <= 0:
                    continue
                yield Hit(
                    score,
                    self._format_hit_display("Command", title, cmd_matcher),
                    callback,
                    text=title,
                    help=help_text,
                )
        in_memory_hits, seen = self._yield_in_memory_hits(dashboard, target_scopes, needle)
        for hit in in_memory_hits:
            yield hit

        # Determine which truncated scopes qualify for debounced server-backed lookup
        server_scopes: list[tuple[SearchScope, dict[str, Any]]] = []
        blocked_notices: list[str] = []
        if parsed.term:
            for scope in target_scopes:
                if scope not in _VERIFIED_FILTERS_BY_SCOPE:
                    continue
                if not dashboard.is_scope_truncated(scope):
                    continue
                filters, block_notice = self._build_server_filters(dashboard, scope, parsed)
                if block_notice is not None:
                    blocked_notices.append(block_notice)
                elif filters:
                    server_scopes.append((scope, filters))

        for notice in blocked_notices:
            yield Hit(
                0.95,
                Text(notice),
                self._noop,
                help="Sensitive fields cannot be queried while PHI masking is enabled.",
            )

        if not server_scopes:
            return

        coordinator = dashboard.search_coordinator
        request_id = coordinator.next_request_id()

        for scope, filters in server_scopes:
            study_key = dashboard.selected_study_key if scope != "study" else None
            reg = dashboard.active_phi_registry(study_key)

            fetch_factory = functools.partial(
                dashboard.fetch_server_search_items,
                scope,
                filters,
                limit=SERVER_SEARCH_RESULT_LIMIT,
            )

            result = await coordinator.execute_debounced(
                request_id,
                fetch_factory,
                registry=reg,
            )
            if result.cancelled or result.stale:
                return
            if result.error_notice is not None:
                yield Hit(
                    0.4,
                    Text(f"[Truncated] {_SCOPE_LABELS[scope]}: {result.error_notice}"),
                    self._noop,
                    help="Showing cached in-memory matches only; press 'a' on dashboard to load all.",
                )
                continue

            if not result.items:
                continue

            if scope == "study":
                secrets_only_reg = resolve_cli_sensitivity_registry(mask_phi=False)
                for raw_study in result.items:
                    raw_key = getattr(raw_study, "study_key", None)
                    eff_key = str(raw_key).strip() if raw_key else None
                    study_reg = (
                        dashboard.active_phi_registry(eff_key)
                        if dashboard.mask_phi
                        else secrets_only_reg
                    )
                    masked_study = mask_cli_models(
                        [raw_study],
                        study_key=eff_key,
                        mask_phi=dashboard.mask_phi,
                        sdk=dashboard.sdk,
                        custom_phi_fields=study_reg.snapshot()[0] if dashboard.mask_phi else None,
                    )[0]
                    s_key, s_name = dashboard.format_masked_server_study(masked_study)
                    if ("study", s_key) in seen:
                        continue
                    seen.add(("study", s_key))
                    label = f"{s_name} ({s_key})"
                    yield Hit(
                        0.95,
                        self._format_hit_display("Study · Server", label),
                        functools.partial(dashboard.select_study_from_search, s_key, s_name),
                        text=label,
                        help=f"Server match for study {s_key}",
                    )
            elif scope == "site":
                masked_sites = mask_cli_models(
                    list(result.items),
                    study_key=study_key,
                    mask_phi=dashboard.mask_phi,
                    sdk=dashboard.sdk,
                    custom_phi_fields=reg.snapshot()[0] if dashboard.mask_phi else None,
                )
                for raw_site, masked_site in zip(result.items, masked_sites, strict=False):
                    site_id, site_name, display_site_id = dashboard.format_masked_server_site(
                        raw_site,
                        masked_site,
                    )
                    if ("site", site_id) in seen:
                        continue
                    seen.add(("site", site_id))
                    label = f"{site_name} ({display_site_id})"
                    yield Hit(
                        0.95,
                        self._format_hit_display("Site · Server", label),
                        functools.partial(
                            dashboard.select_site_from_search,
                            site_id,
                            site_name,
                            display_site_id,
                        ),
                        text=label,
                        help=f"Server match — filter subjects by site {display_site_id}",
                    )
            elif scope == "subject":
                masked_subjects = mask_cli_models(
                    list(result.items),
                    study_key=study_key,
                    mask_phi=dashboard.mask_phi,
                    sdk=dashboard.sdk,
                    custom_phi_fields=reg.snapshot()[0] if dashboard.mask_phi else None,
                )
                for masked_sub in masked_subjects:
                    sub_key, site_label, status, created = dashboard.format_masked_server_subject(
                        masked_sub,
                        reg,
                    )
                    if ("subject", sub_key) in seen:
                        continue
                    seen.add(("subject", sub_key))
                    label = f"{sub_key} | {site_label} | {status}"
                    yield Hit(
                        0.95,
                        self._format_hit_display("Subject · Server", label),
                        functools.partial(
                            dashboard.select_subject_from_search,
                            sub_key,
                            site_label,
                            status,
                            created,
                        ),
                        text=label,
                        help=f"Server match — focus subject {sub_key} ({status})",
                    )


class ImednetGlobalSearchProvider(ImednetSearchProvider):
    """Global cross-pane CommandPalette provider bound to ``ctrl+p``."""

    default_scope: ClassVar[SearchScope | None] = None


class ImednetScopedSearchProvider(ImednetSearchProvider):
    """Active-pane CommandPalette provider bound to ``/``."""

    def _effective_default_scope(self, dashboard: _SearchableDashboard) -> SearchScope | None:
        """Use the scope captured when ``/`` was pressed, falling back to active focus."""
        if dashboard.pending_search_scope is not None:
            return dashboard.pending_search_scope
        return dashboard.active_search_scope()


_HELP_CONTENT = """\
SEARCH & COMMAND PALETTE
  /          Open search scoped to the active pane
  Ctrl+P     Open global cross-pane command palette
  Prefixes   study:<q>  site:<q>  subject:<q>  job:<q>  log:<q>
  Filters    Use field=value (e.g. subject:site_id=101) on truncated panes

DIRECT PANE NAVIGATION
  1          Focus Studies pane
  2          Focus Sites pane
  3          Focus Subjects table
  4          Switch to Jobs tab and focus Job table
  5          Switch to Logs tab and focus Log viewer
  Tab        Cycle focus forward (Shift+Tab backward)

DASHBOARD ACTIONS
  Enter/Spc  Select Study, toggle Site filter, or inspect Job detail
  a          Load all remaining rows for truncated or unloaded panes
  r          Refresh Studies and active Study/Site/Job data
  v          Preview and sync the selected Study to Veeva Vault
  Esc        Exit batch input, close Job detail panel, or clear Site filter
  Delete/BS  Untrack selected Job (when Job table is focused)

DISPLAY & APPLICATION
  p          Open profile / environment switcher and credential reload modal
  ?          Show or close this keyboard shortcuts help modal
  h          Toggle high-contrast accessibility mode
  d          Toggle dark / light theme (disabled in high-contrast mode)
  q          Quit iMednet Mission Control
"""


class HelpModalScreen(ModalScreen[None]):
    """Scrollable keyboard shortcut reference modal closed via ``?`` or ``Escape``."""

    DEFAULT_CSS = """
    HelpModalScreen {
        align: center middle;
        background: $background 65%;
    }

    HelpModalScreen #help-modal-dialog {
        width: 82;
        max-width: 94%;
        height: auto;
        max-height: 85%;
        background: $surface;
        color: $text;
        border: heavy $accent;
        padding: 1 2;
    }

    HelpModalScreen #help-modal-title {
        width: 1fr;
        text-style: bold;
        color: $accent;
        padding-bottom: 1;
    }

    HelpModalScreen #help-modal-scroll {
        height: 1fr;
        max-height: 22;
        overflow-y: auto;
    }

    HelpModalScreen #help-modal-body {
        width: 1fr;
        height: auto;
    }

    HelpModalScreen #help-modal-footer {
        width: 1fr;
        padding-top: 1;
        color: $text-muted;
        text-style: italic;
    }

    HelpModalScreen.high-contrast,
    .high-contrast HelpModalScreen {
        background: #000000 85%;
    }

    HelpModalScreen.high-contrast #help-modal-dialog,
    .high-contrast HelpModalScreen #help-modal-dialog {
        background: #000000;
        color: #FFFFFF;
        border: heavy #FFFFFF;
    }

    HelpModalScreen.high-contrast #help-modal-title,
    .high-contrast HelpModalScreen #help-modal-title {
        background: #000000;
        color: #FFFFFF;
        text-style: bold underline;
    }

    HelpModalScreen.high-contrast #help-modal-scroll,
    .high-contrast HelpModalScreen #help-modal-scroll,
    HelpModalScreen.high-contrast #help-modal-body,
    .high-contrast HelpModalScreen #help-modal-body {
        background: #000000;
        color: #FFFFFF;
    }

    HelpModalScreen.high-contrast #help-modal-footer,
    .high-contrast HelpModalScreen #help-modal-footer {
        background: #FFFFFF;
        color: #000000;
        text-style: bold;
    }
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "dismiss_help", "Close", show=True),
        Binding("question_mark", "dismiss_help", "Close", show=False),
        Binding("?", "dismiss_help", "Close", show=False),
    ]

    def compose(self) -> ComposeResult:
        """Compose the centered scrollable keyboard help dialog."""
        with Container(id="help-modal-dialog"):
            yield Static("iMednet Mission Control — Keyboard Shortcuts", id="help-modal-title")
            with VerticalScroll(id="help-modal-scroll"):
                yield Static(_HELP_CONTENT, id="help-modal-body", markup=False)
            yield Static(
                "Press ? or Esc to close (Up/Down/PageUp/PageDown to scroll)",
                id="help-modal-footer",
            )

    def on_mount(self) -> None:
        """Sync high-contrast styling and focus the scrollable region on mount."""
        if getattr(self.app, "high_contrast_enabled", False) or "high-contrast" in self.app.classes:
            self.add_class("high-contrast")
        with contextlib.suppress(Exception):
            self.query_one("#help-modal-scroll", VerticalScroll).focus()

    def action_dismiss_help(self) -> None:
        """Close the help modal without modifying underlying dashboard state."""
        self.dismiss(None)
