"""Terminal user interface application for iMednet."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import inspect
import logging
import os
import re
import threading
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from enum import Enum
from pathlib import Path
from typing import Any, ClassVar, Self, cast
from unittest.mock import NonCallableMock
from urllib.parse import urlparse

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.command import CommandPalette, Provider
from textual.containers import Container, VerticalScroll
from textual.events import Resize
from textual.message import Message
from textual.screen import ModalScreen, Screen
from textual.timer import Timer
from textual.widgets import (
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    ListItem,
    ListView,
    Log,
    Static,
    TabbedContent,
    TabPane,
)

from imednet.config import ResultResolutionPolicy, should_resolve_results
from imednet.spi.cli import (
    AUTH_MODE_API_KEY,
    AUTH_MODE_OIDC,
    AUTH_MODE_SIM,
    DEFAULT_PROFILE_NAME,
    SESSION_FILE_ENV,
    AuthMode,
    CredentialSource,
    EnvironmentTier,
    ProfileSpec,
    SessionStateStore,
    VaultLockedError,
    VaultUnlockSession,
    build_profile_sdk,
    infer_auth_mode,
    infer_environment_tier,
    load_profile_registry,
    mask_cli_models,
    redact_cli_secrets,
    resolve_cli_sensitivity_registry,
)
from imednet.spi.constants import DEFAULT_BASE_URL, MAX_PAGE_SIZE
from imednet.spi.errors import NotFoundError
from imednet.spi.facade import AsyncImednetFacade, ImednetFacade
from imednet.spi.models import JobState, JobStatus, Subject, is_valid_job_transition
from imednet.spi.utils import (
    InvalidJobStateError,
    InvalidJobTransitionError,
    JobFailedError,
    PathTraversalValidationError,
    SensitivityRegistry,
    evaluate_job_state,
    extract_record_errors,
    fetch_terminal_job_result,
    fetch_terminal_job_result_async,
    format_record_error_line,
    global_sensitivity_registry,
    is_fetchable_result_url,
    resolve_active_study_sensitivity_registry,
    resolve_study_configuration,
    sanitize_diagnostic_payload,
    sanitize_diagnostic_text,
    sdk_governance_context,
    validate_path_segment,
)

from .palette import (
    _SCOPE_LABELS,
    SERVER_SEARCH_RESULT_LIMIT,
    HelpModalScreen,
    ImednetCommandPalette,
    ImednetGlobalSearchProvider,
    ImednetScopedSearchProvider,
    SearchScope,
    ServerSearchCoordinator,
)
from .profiles_modal import ProfileSwitchAction, ProfileSwitcherModal, VaultUnlockModal
from .terminal import is_interactive_terminal
from .veeva_modal import VeevaSyncModal

__all__ = [
    "DEFAULT_FETCH_LIMIT",
    "DEFAULT_LOG_BUFFER_SIZE",
    "DashboardScreen",
    "HelpModalScreen",
    "ImednetCommandPalette",
    "ImednetGlobalSearchProvider",
    "ImednetScopedSearchProvider",
    "ImednetTuiApp",
    "JobDetailPanel",
    "JobMonitor",
    "JobTable",
    "LogViewer",
    "ProfileSwitchAction",
    "ProfileSwitcherModal",
    "SiteList",
    "StudyList",
    "SubjectTable",
    "TextualLogHandler",
    "VaultUnlockModal",
    "is_interactive_terminal",
    "run_tui",
]

DEFAULT_FETCH_LIMIT = 100
DEFAULT_LOG_BUFFER_SIZE = 1000

_INVALID_ID_CHARS_RE = re.compile(r"[^A-Za-z0-9_-]")
_VALID_ID_START_RE = re.compile(r"^[A-Za-z_]")
_BATCH_TOKEN_SPLIT_RE = re.compile(r"[\s,]+")
_LOG_LEVEL_RE = re.compile(r"\b(CRITICAL|ERROR|WARNING|WARN|INFO|DEBUG)\b")
_SUCCESS_STATE_NAMES: frozenset[str] = frozenset({"COMPLETED", "COMPLETE", "SUCCESS"})
_ACTIVE_STATE_NAMES: frozenset[str] = frozenset(
    {"CREATED", "PROCESSING", "PENDING", "RUNNING", "QUEUED", "OPEN", "ACTIVE", "POLL_ERROR"}
)
_ORIG_RESOLVE_STUDY_CONFIG = resolve_study_configuration


class _StudyPhiRegistryCache:
    """Session-scoped cache resolving study-scoped ``SensitivityRegistry`` instances."""

    def __init__(self, sdk: object | None = None) -> None:
        """Initialize the per-study sensitivity registry cache."""
        self.sdk = sdk
        self._lock = threading.RLock()
        self._phi_fields_by_study: dict[str, tuple[str, ...]] = {}
        self._registry_by_study: dict[str, SensitivityRegistry] = {}
        self._registry_cache: dict[
            tuple[str, frozenset[str], frozenset[str]],
            SensitivityRegistry,
        ] = {}

    def clear(self) -> None:
        """Invalidate cached per-study ``phi_fields`` and isolated registries."""
        with self._lock:
            self._phi_fields_by_study.clear()
            self._registry_by_study.clear()
            self._registry_cache.clear()

    def rebind_sdk(self, sdk: object | None) -> None:
        """Bind a new SDK instance and clear all cached study registries."""
        with self._lock:
            self.sdk = sdk
            self._phi_fields_by_study.clear()
            self._registry_by_study.clear()
            self._registry_cache.clear()

    def _resolve_phi_fields(self, study_key: str) -> tuple[str, ...]:
        """Resolve committed ``StudyConfiguration.phi_fields`` once per study key."""
        with self._lock:
            cached = self._phi_fields_by_study.get(study_key)
        if cached is not None:
            return cached
        fields: tuple[str, ...] = ()
        try:
            if self.sdk is not None:
                with sdk_governance_context(self.sdk):
                    cfg = resolve_study_configuration(study_key)
            else:
                cfg = resolve_study_configuration(study_key)
            raw_fields = getattr(cfg, "phi_fields", None) if cfg is not None else None
            if raw_fields:
                fields = tuple(str(field_name) for field_name in raw_fields if field_name)
        except Exception:
            fields = ()
        with self._lock:
            self._phi_fields_by_study[study_key] = fields
        return fields

    def registry_for(self, study_key: str | None) -> SensitivityRegistry:
        """Return an isolated ``SensitivityRegistry`` for ``study_key`` without global mutation."""
        cleaned_study = (
            study_key.strip() if isinstance(study_key, str) and study_key.strip() else None
        )
        if cleaned_study is None:
            return global_sensitivity_registry
        if resolve_study_configuration is _ORIG_RESOLVE_STUDY_CONFIG:
            with self._lock:
                cached_reg = self._registry_by_study.get(cleaned_study)
            if cached_reg is not None:
                return cached_reg
            resolved_reg = cast(
                SensitivityRegistry,
                resolve_active_study_sensitivity_registry(cleaned_study, sdk=self.sdk),
            )
            with self._lock:
                return self._registry_by_study.setdefault(cleaned_study, resolved_reg)
        phi_fields = self._resolve_phi_fields(cleaned_study)
        if not phi_fields:
            return global_sensitivity_registry
        sens_snap, exempt_snap = global_sensitivity_registry.snapshot()
        cache_key = (cleaned_study, sens_snap, exempt_snap)
        with self._lock:
            existing = self._registry_cache.get(cache_key)
        if existing is not None:
            return existing
        reg = SensitivityRegistry()
        for key in sens_snap:
            reg.add_sensitive_key(key)
        for key in exempt_snap:
            reg.add_exempt_key(key)
        for custom_key in phi_fields:
            if not reg.is_exempt(custom_key):
                reg.add_sensitive_key(custom_key)
        with self._lock:
            return self._registry_cache.setdefault(cache_key, reg)


def _sanitize_structured_payload(
    value: Any,
    *,
    registry: SensitivityRegistry | None = None,
) -> Any:
    """Apply clinical PHI masking and credential redaction via core diagnostic sanitizer."""
    return sanitize_diagnostic_payload(value, registry=registry)


def _sanitize_text(
    value: Any,
    *,
    registry: SensitivityRegistry | None = None,
) -> str:
    """Redact credentials, URL query filters, JSON, and clinical PHI via core sanitizer."""
    return sanitize_diagnostic_text(value, registry=registry)


def _get_configured_attr(obj: object, name: str) -> Any:
    """Read ``name`` from ``obj`` without auto-creating unconfigured mock attributes."""
    if obj is None:
        return None
    if isinstance(obj, NonCallableMock):
        return vars(obj).get(name)
    return getattr(obj, name, None)


def _get_configured_callable(obj: object, name: str) -> Callable[..., Any] | None:
    """Resolve a public callable from ``obj`` while ignoring unconfigured mock methods."""
    if obj is None:
        return None
    if isinstance(obj, NonCallableMock):
        direct = vars(obj).get(name)
        if callable(direct):
            return cast(Callable[..., Any], direct)
        try:
            cand = getattr(obj, name, None)
        except Exception:
            return None
        if not callable(cand):
            return None
        if type(cand).__module__.startswith("unittest.mock"):
            if getattr(cand, "side_effect", None) is not None:
                return cast(Callable[..., Any], cand)
            ret = getattr(cand, "return_value", None)
            if not type(ret).__module__.startswith("unittest.mock"):
                return cast(Callable[..., Any], cand)
            return None
        return cast(Callable[..., Any], cand)
    try:
        cand = getattr(obj, name, None)
    except Exception:
        return None
    return cast(Callable[..., Any], cand) if callable(cand) else None


def _build_supported_kwargs(
    fn: Callable[..., Any], candidate_kwargs: dict[str, Any]
) -> dict[str, Any]:
    """Filter ``candidate_kwargs`` down to parameters accepted by ``fn``."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return dict(candidate_kwargs)
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return dict(candidate_kwargs)
    return {k: v for k, v in candidate_kwargs.items() if k in params}


def _resolve_sdk_endpoint(sdk: object) -> tuple[bool, str]:
    """Resolve ``(is_simulation, base_url)`` using only public SDK/config/client attributes."""
    config = _get_configured_attr(sdk, "config")
    clients = [_get_configured_attr(sdk, attr) for attr in ("client", "async_client")]
    is_sim = (
        _get_configured_attr(config, "simulation_mode") is True
        or _get_configured_attr(sdk, "simulation_mode") is True
        or any(_get_configured_attr(client, "simulation_mode") is True for client in clients)
    )
    if is_sim:
        return True, DEFAULT_BASE_URL

    config_url = _get_configured_attr(config, "base_url")
    if isinstance(config_url, str) and config_url.strip():
        return False, _sanitize_text(config_url.strip())

    for client in clients:
        client_url = _get_configured_attr(client, "base_url")
        if isinstance(client_url, str) and client_url.strip():
            return False, _sanitize_text(client_url.strip())

    return False, DEFAULT_BASE_URL


def _resolve_sdk_profile_name(sdk: object) -> str | None:
    """Resolve an optional profile name from ``sdk.profile`` or ``sdk.config.profile``."""
    config = _get_configured_attr(sdk, "config")
    for candidate in (
        _get_configured_attr(sdk, "profile"),
        _get_configured_attr(config, "profile"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return None


def _resolve_sdk_default_study(sdk: object) -> str | None:
    """Resolve an optional default study key from ``sdk.default_study_key`` or ``sdk.config.default_study_key``."""
    config = _get_configured_attr(sdk, "config")
    for candidate in (
        _get_configured_attr(sdk, "default_study_key"),
        _get_configured_attr(config, "default_study_key"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return None


def _resolve_sdk_auth_mode(
    sdk: object,
    *,
    profile: ProfileSpec | None = None,
    simulation: bool = False,
) -> AuthMode:
    """Resolve display auth mode (``OIDC``, ``API Key``, or ``Sim``) from SDK/profile."""
    if simulation:
        return AUTH_MODE_SIM
    config = _get_configured_attr(sdk, "config")
    oidc_token = _get_configured_attr(config, "oidc_token")
    api_key = _get_configured_attr(config, "api_key")
    security_key = _get_configured_attr(config, "security_key")
    if isinstance(oidc_token, str) and oidc_token.strip():
        return AUTH_MODE_OIDC
    if (isinstance(api_key, str) and api_key.strip()) or (
        isinstance(security_key, str) and security_key.strip()
    ):
        return AUTH_MODE_API_KEY
    if profile is not None:
        return profile.resolved_auth_mode
    return infer_auth_mode(simulation=simulation)


def _extract_display_host(base_url: str | None) -> str | None:
    """Extract a concise sanitized hostname from *base_url* for wide headers."""
    if not base_url or not base_url.strip():
        return None
    cleaned = _sanitize_text(base_url.strip())
    parsed = urlparse(cleaned if "://" in cleaned else f"https://{cleaned}")
    host = parsed.netloc or parsed.path
    return host.strip("/") or None


def _format_header_subtitle(
    *,
    tier: EnvironmentTier,
    profile_name: str,
    auth_mode: AuthMode,
    study_key: str | None = None,
    base_url: str | None = None,
    mask_phi: bool = True,
    width: int = 120,
) -> str:
    """Format the dynamic header subtitle, prioritizing tier badge and ``study_key`` on 80 cols."""
    tier_badge = f"[{tier}]"
    safe_profile = _sanitize_text(profile_name.strip() or DEFAULT_PROFILE_NAME)
    safe_study = _sanitize_text(study_key.strip()) if study_key and study_key.strip() else None
    host = None if tier == "SIM" else _extract_display_host(base_url)

    # Approximate horizontal budget for sub_title inside Textual Header
    # (Header title "iMednet Mission Control" + separator + icon/padding ~= 30 cols)
    effective_width = width if width > 0 else 120
    budget = max(36, effective_width - 30)

    lead = f"{tier_badge} Study: {safe_study}" if safe_study else tier_badge
    phi_suffix = " | PHI UNMASKED" if not mask_phi else ""

    segments = [lead, safe_profile, auth_mode]
    candidate = " | ".join(segments) + phi_suffix
    if host is not None:
        with_host = " | ".join([*segments, host]) + phi_suffix
        if len(with_host) <= budget:
            return with_host
    if len(candidate) <= budget:
        return candidate

    # Narrow terminal fallback: prioritize tier badge, active study_key, and PHI warning
    compact_segments = [lead, auth_mode]
    compact = " | ".join(compact_segments) + phi_suffix
    if len(compact) <= budget:
        return compact
    return lead + phi_suffix


def _resolve_env_subtitle(
    sdk: object,
    *,
    profile: ProfileSpec | None = None,
    profile_name: str | None = None,
    study_key: str | None = None,
    mask_phi: bool = True,
    width: int = 120,
) -> str:
    """Resolve the dynamic header subtitle from SDK, profile metadata, study, and width."""
    is_sim, base_url = _resolve_sdk_endpoint(sdk)
    explicit_env = profile.environment if profile is not None else None
    tier = infer_environment_tier(base_url, simulation=is_sim, explicit=explicit_env)
    auth_mode = _resolve_sdk_auth_mode(sdk, profile=profile, simulation=is_sim)
    eff_profile = (
        profile_name.strip()
        if profile_name and profile_name.strip()
        else (
            profile.name
            if profile is not None
            else ("simulation" if is_sim else DEFAULT_PROFILE_NAME)
        )
    )
    return _format_header_subtitle(
        tier=tier,
        profile_name=eff_profile,
        auth_mode=auth_mode,
        study_key=study_key,
        base_url=base_url,
        mask_phi=mask_phi,
        width=width,
    )


def _normalize_batch_ids(raw_values: Sequence[str] | str | None) -> list[str]:
    """Parse one or more batch ID strings into a deduplicated ordered list."""
    if raw_values is None:
        return []
    entries = [raw_values] if isinstance(raw_values, str) else list(raw_values)
    normalized: list[str] = []
    seen: set[str] = set()
    for entry in entries:
        for token in _BATCH_TOKEN_SPLIT_RE.split(str(entry)):
            cleaned = token.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                normalized.append(cleaned)
    return normalized


def _sanitize_dom_id(prefix: str, raw_value: object, used_ids: set[str]) -> str:
    """Build a unique Textual DOM identifier matching ``[A-Za-z_][A-Za-z0-9_-]*``.

    Args:
        prefix: Leading namespace prefix such as ``study`` or ``site``.
        raw_value: Raw SDK identifier value that may contain dots or symbols.
        used_ids: Set of already-allocated DOM IDs within the parent widget.

    Returns:
        Sanitized, collision-free DOM identifier string.
    """
    cleaned_prefix = _INVALID_ID_CHARS_RE.sub("_", prefix) or "item"
    if not _VALID_ID_START_RE.match(cleaned_prefix):
        cleaned_prefix = f"_{cleaned_prefix}"
    cleaned_value = _INVALID_ID_CHARS_RE.sub("_", str(raw_value)) or "item"
    base_id = f"{cleaned_prefix}-{cleaned_value}"
    candidate = base_id
    suffix = 2
    while candidate in used_ids:
        candidate = f"{base_id}-{suffix}"
        suffix += 1
    used_ids.add(candidate)
    return candidate


def _clean_scalar(value: object) -> str | None:
    """Convert scalar SDK/mock values to non-empty strings while preserving ``0``."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        return value if value.strip() else None
    if isinstance(value, Enum):
        text = str(value.value)
        return text if text.strip() else None
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (datetime, date)):
        return str(value)
    return None


def _extract_subject_status(sub: object) -> str:
    """Resolve effective subject status across SDK ``Subject`` instances and test mocks."""
    if isinstance(sub, Subject):
        raw_effective = sub.effective_status
        if isinstance(raw_effective, Enum):
            text = str(raw_effective.value)
            return text if text.strip() else "-"
        if isinstance(raw_effective, str) and raw_effective.strip():
            return raw_effective
        return "-"
    if getattr(sub, "deleted", None) is True:
        return "DELETED"
    for attr in ("effective_status", "subject_status", "status"):
        candidate = getattr(sub, attr, None)
        if isinstance(candidate, Enum):
            text = str(candidate.value)
            if text.strip():
                return text
        elif isinstance(candidate, str) and candidate.strip():
            return candidate
    return "-"


def _format_masked_attr(
    obj: object,
    attrs: Sequence[str],
    *,
    registry: SensitivityRegistry | None,
    mask_phi: bool,
    fallback: str,
) -> str:
    """Extract a scalar display value from ``obj``, applying PHI masking and secret redaction."""
    for attr in attrs:
        raw_val = _clean_scalar(_get_configured_attr(obj, attr))
        if raw_val is None:
            continue
        if (
            mask_phi
            and registry is not None
            and not registry.is_exempt(attr)
            and registry.is_sensitive(attr)
        ):
            return "***MASKED***"
        if registry is not None:
            return _sanitize_text(raw_val, registry=registry)
        return raw_val
    return fallback


def _format_subject_row(
    sub: object,
    *,
    registry: SensitivityRegistry | None = None,
    mask_phi: bool = False,
) -> tuple[Text, Text, Text, Text]:
    """Format a subject record into literal Rich ``Text`` cells for ``SubjectTable``."""
    sub_label = _format_masked_attr(
        sub,
        ("subject_key", "subject_id"),
        registry=registry,
        mask_phi=mask_phi,
        fallback="-",
    )
    site_label = _format_masked_attr(
        sub,
        ("site_name", "site_id"),
        registry=registry,
        mask_phi=mask_phi,
        fallback="-",
    )
    status_str = _extract_subject_status(sub)
    if (
        mask_phi
        and registry is not None
        and status_str != "-"
        and any(
            not registry.is_exempt(attr) and registry.is_sensitive(attr)
            for attr in ("subject_status", "status", "effective_status")
        )
    ):
        status_str = "***MASKED***"
    elif registry is not None and status_str != "-":
        status_str = _sanitize_text(status_str, registry=registry)
    created_str = _format_masked_attr(
        sub,
        ("date_created",),
        registry=registry,
        mask_phi=mask_phi,
        fallback="-",
    )
    return (Text(sub_label), Text(site_label), Text(status_str), Text(created_str))


async def _fetch_bounded_facade_items(
    sdk: ImednetFacade | AsyncImednetFacade,
    method_name: str,
    *args: Any,
    limit: int | None = None,
    **filters: Any,
) -> tuple[list[Any], bool]:
    """Fetch items through the typed async or sync SPI facade with bounded pagination."""
    req_filters: dict[str, Any] = dict(filters)
    if limit is not None:
        req_filters["limit"] = min(limit + 1, MAX_PAGE_SIZE)

    facade_fn: Callable[..., Any] = getattr(sdk, method_name)
    if inspect.iscoroutinefunction(facade_fn):
        raw_items = await facade_fn(*args, **req_filters)
    else:
        raw_items = await asyncio.to_thread(facade_fn, *args, **req_filters)

    items = list(raw_items)
    if limit is None:
        return items, False
    truncated = len(items) > limit
    return items[:limit], truncated


def _resolve_widget_phi_registry(widget: Any) -> SensitivityRegistry | None:
    """Resolve the active study ``SensitivityRegistry`` when ``widget`` is on a dashboard."""
    with contextlib.suppress(Exception):
        screen: Any = widget.screen
        if isinstance(screen, DashboardScreen):
            return screen.active_phi_registry()
    return None


def _sync_pane_state(widget: Any) -> None:
    """Synchronize the parent pane placeholder and missing-Study notice on ``DashboardScreen``."""
    with contextlib.suppress(Exception):
        screen: Any = widget.screen
        if isinstance(screen, DashboardScreen):
            screen.sync_pane_placeholder(widget)


def _sync_widget_truncation(widget: Any, count: int, truncated: bool) -> None:
    """Update parent container subtitle and dashboard truncation banner."""
    with contextlib.suppress(Exception):
        screen: Any = widget.screen
        if isinstance(screen, DashboardScreen):
            screen.sync_container_chrome()
            screen.refresh_truncation_notice()
            return
        if isinstance(widget.parent, Container):
            widget.parent.border_subtitle = (
                f"First {count} shown (press 'a' for all)" if truncated else ""
            )


def _fallback_item_label(item: ListItem, default: str) -> str:
    """Extract human-readable text from a ``ListItem`` when unmapped."""
    try:
        label_widget = item.query_one(Label)
        rendered = getattr(label_widget, "renderable", None) or label_widget.render()
        return str(rendered)
    except Exception:
        return default


class TextualLogHandler(logging.Handler):
    """Logging handler routing records to a Textual Log widget."""

    def __init__(
        self,
        log_widget: Log,
        *,
        registry_resolver: Callable[[], SensitivityRegistry | None] | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
        app_thread_id: int | None = None,
    ) -> None:
        """Initialize handler with target Log widget.

        Args:
            log_widget: The Textual Log widget to write to.
            registry_resolver: Optional callable returning the active study registry.
            loop: Optional asyncio event loop owning the Textual application.
            app_thread_id: Optional OS thread identifier running the Textual event loop.
        """
        super().__init__()
        self.log_widget = log_widget
        self._registry_resolver = registry_resolver
        if loop is None or app_thread_id is None:
            with contextlib.suppress(Exception):
                widget_app = getattr(log_widget, "app", None)
                if loop is None:
                    candidate_loop = getattr(widget_app, "_loop", None)
                    if isinstance(candidate_loop, asyncio.AbstractEventLoop):
                        loop = candidate_loop
                if app_thread_id is None:
                    candidate_tid = getattr(widget_app, "_thread_id", None)
                    if isinstance(candidate_tid, int):
                        app_thread_id = candidate_tid
        self._loop = loop
        self._app_thread_id = app_thread_id

    def _is_worker_thread(self) -> bool:
        """Return True when executing off the Textual app event-loop thread."""
        return (
            self._loop is not None
            and self._app_thread_id is not None
            and threading.get_ident() != self._app_thread_id
        )

    def _active_registry(self) -> SensitivityRegistry | None:
        """Resolve the active SensitivityRegistry for the target log widget."""
        if self._registry_resolver is not None:
            return self._registry_resolver()
        if (
            self._is_worker_thread()
            and getattr(self.log_widget, "_registry_resolver", None) is None
        ):
            return None
        resolver = getattr(self.log_widget, "active_registry", None)
        if callable(resolver):
            return cast("SensitivityRegistry | None", resolver())
        return None

    def _write_sanitized_message(self, msg: str) -> None:
        """Write an already-sanitized log message directly to the target widget."""
        if isinstance(self.log_widget, LogViewer):
            self.log_widget.write_sanitized_line(msg)
        else:
            self.log_widget.write_line(msg)

    def _deliver_on_app_thread(self, msg: str) -> None:
        """Write a pre-sanitized log message on the app event loop if still attached."""
        if not getattr(self.log_widget, "is_attached", False):
            return
        self._write_sanitized_message(msg)

    def emit(self, record: logging.LogRecord) -> None:
        """Format, redact, mask clinical PHI, and write log record to widget.

        Args:
            record: The logging LogRecord to emit.
        """
        try:
            reg = self._active_registry()
            sanitized_record = copy.copy(record)
            if isinstance(record.msg, (dict, list, tuple)):
                sanitized_record.msg = _sanitize_structured_payload(record.msg, registry=reg)
            if isinstance(record.args, dict):
                sanitized_record.args = _sanitize_structured_payload(record.args, registry=reg)
            elif isinstance(record.args, tuple):
                sanitized_record.args = tuple(
                    _sanitize_structured_payload(arg, registry=reg)
                    if isinstance(arg, (dict, list, tuple))
                    else arg
                    for arg in record.args
                )
            msg = _sanitize_text(self.format(sanitized_record), registry=reg)
            if self._is_worker_thread():
                loop = self._loop
                if loop is None or loop.is_closed():
                    return
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(self._deliver_on_app_thread, msg)
                return
            self._write_sanitized_message(msg)
        except Exception:
            self.handleError(record)


class StudyList(ListView):
    """List of available clinical studies."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("space", "select_cursor", "Select", show=False),
    ]

    class StudySelected(Message):
        """Event emitted when a study is selected."""

        def __init__(self, study_key: str, study_name: str) -> None:
            """Initialize the study selected event.

            Args:
                study_key: Unique identifier of the study.
                study_name: Human-readable study name.
            """
            self.study_key = study_key
            self.study_name = study_name
            super().__init__()

    def __init__(
        self,
        sdk: ImednetFacade | AsyncImednetFacade,
        *,
        preferred_study_key: str | None = None,
        phi_cache: _StudyPhiRegistryCache | None = None,
        mask_phi: bool = True,
        **kwargs: Any,
    ) -> None:
        """Initialize the StudyList widget.

        Args:
            sdk: Active iMednet SDK facade instance.
            preferred_study_key: Optional study key to highlight when initially loaded.
            phi_cache: Optional shared per-study ``SensitivityRegistry`` cache.
            mask_phi: When True, mask default and Study-configured PHI values.
            **kwargs: Additional widget arguments.
        """
        super().__init__(**kwargs)
        self.sdk = sdk
        self.preferred_study_key = preferred_study_key
        self._phi_cache = phi_cache if phi_cache is not None else _StudyPhiRegistryCache(sdk)
        self.mask_phi = bool(mask_phi)
        self.loaded = False
        self.load_all_active = False
        self.truncated = False
        self.status_notice = ""
        self.pane_state: str = "unselected"
        self.error_message: str = ""
        self.item_count: int = 0
        self._study_items: dict[str, tuple[str, str]] = {}
        self._request_id = 0

    def searchable_studies(self) -> list[tuple[str, str]]:
        """Return masked in-memory ``(study_key, study_name)`` pairs for search."""
        return list(self._study_items.values())

    def rebind_sdk(
        self,
        sdk: ImednetFacade | AsyncImednetFacade,
        *,
        preferred_study_key: str | None = None,
        reset_data: bool = True,
    ) -> None:
        """Swap the SDK reference and invalidate any in-flight study fetch."""
        self._request_id += 1
        self.sdk = sdk
        if reset_data:
            self.preferred_study_key = preferred_study_key
            self.loaded = False
            self.load_all_active = False
            self.truncated = False
            self.status_notice = ""
            self.pane_state = "unselected"
            self.error_message = ""
            self.item_count = 0
            self._study_items.clear()
            if self.is_attached:
                with contextlib.suppress(Exception):
                    self.clear()
            _sync_pane_state(self)

    def sync_selected_study(self, study_key: str | None) -> None:
        """Synchronize highlighted study index with ``study_key`` when loaded."""
        if not self.loaded or not self.is_attached or not study_key:
            return
        target_index: int | None = None
        for idx, (_, (key, _)) in enumerate(self._study_items.items()):
            if key == study_key:
                target_index = idx
                break
        self._initial_index = target_index
        self.index = target_index

    async def on_mount(self) -> None:
        """Load studies automatically upon mounting the widget."""
        with contextlib.suppress(Exception):
            screen_obj: Any = self.screen
            if isinstance(screen_obj, DashboardScreen) and not screen_obj.has_log_handler:
                return
        await self.load_studies()

    async def load_studies(self, *, load_all: bool = False) -> None:
        """Fetch and populate study items from the SDK facade asynchronously.

        Args:
            load_all: When True, fetch all pages instead of the initial bounded batch.
        """
        self._request_id += 1
        request_id = self._request_id
        self.load_all_active = bool(load_all)
        was_loaded = self.loaded
        prev_index = self.index if was_loaded else None
        self.loading = True
        self.pane_state = "loading"
        self.error_message = ""
        _sync_pane_state(self)
        limit = None if load_all else DEFAULT_FETCH_LIMIT
        try:
            studies, truncated = await _fetch_bounded_facade_items(
                self.sdk,
                "get_studies",
                limit=limit,
            )
            if request_id != self._request_id:
                return

            used_ids: set[str] = set()
            items: list[ListItem] = []
            study_map: dict[str, tuple[str, str]] = {}
            secrets_only_reg = resolve_cli_sensitivity_registry(mask_phi=False)
            for study in studies:
                key = _clean_scalar(getattr(study, "study_key", None)) or "no-key"
                eff_study_key = key if key != "no-key" else None
                reg = (
                    self._phi_cache.registry_for(eff_study_key)
                    if self.mask_phi
                    else secrets_only_reg
                )
                masked_study = mask_cli_models(
                    [study],
                    study_key=eff_study_key,
                    mask_phi=self.mask_phi,
                    sdk=self.sdk,
                    custom_phi_fields=reg.snapshot()[0] if self.mask_phi else None,
                )[0]
                name = _format_masked_attr(
                    masked_study,
                    ("study_name", "name"),
                    registry=reg,
                    mask_phi=self.mask_phi,
                    fallback="Unknown Study",
                )
                item_id = _sanitize_dom_id("study", key, used_ids)
                study_map[item_id] = (key, name)
                items.append(ListItem(Label(f"{name} ({key})", markup=False), id=item_id))

            self._study_items = study_map
            if self.is_attached:
                if self.children:
                    await self.clear()
                if request_id != self._request_id:
                    return
                target_index: int | None = None
                if items:
                    active_study_key: str | None = None
                    with contextlib.suppress(Exception):
                        screen_obj: Any = self.screen
                        if isinstance(screen_obj, DashboardScreen):
                            active_study_key = screen_obj.selected_study_key
                    match_key = active_study_key or self.preferred_study_key
                    if match_key:
                        for idx, (_, (key, _)) in enumerate(study_map.items()):
                            if key == match_key:
                                target_index = idx
                                break
                    elif prev_index is not None:
                        target_index = min(prev_index, len(items) - 1)
                    else:
                        target_index = 0
                self._initial_index = target_index
                await self.extend(items)
                if request_id != self._request_id:
                    return
                self.index = target_index
            self.loaded = True
            self.item_count = len(items)
            self.pane_state = "ready" if items else "empty"
            self.error_message = ""
            self.truncated = truncated
            self.status_notice = (
                f"Showing first {len(items)} studies (truncated — press 'a' to load all)"
                if truncated
                else ""
            )
            _sync_pane_state(self)
            _sync_widget_truncation(self, len(items), truncated)
        except Exception as e:
            if request_id == self._request_id:
                reg = _resolve_widget_phi_registry(self) or (
                    self._phi_cache.registry_for(None)
                    if self.mask_phi
                    else resolve_cli_sensitivity_registry(mask_phi=False)
                )
                sanitized_err = _sanitize_text(e, registry=reg)
                self.pane_state = "error"
                self.error_message = f"Error loading Studies — Press 'r' to retry: {sanitized_err}"
                self.truncated = False
                self.status_notice = ""
                logging.getLogger("imednet_tui").error(
                    "Error loading Studies: %s",
                    sanitized_err,
                )
                _sync_pane_state(self)
                _sync_widget_truncation(self, self.item_count, False)
                if hasattr(self.app, "notify"):
                    self.app.notify(
                        f"Error loading studies: {sanitized_err}",
                        severity="error",
                        markup=False,
                    )
        finally:
            if request_id == self._request_id:
                self.loading = False

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        """Handle selection event in the list view.

        Args:
            event: The ListView selection event.
        """
        if event.item and event.item.id:
            mapped = self._study_items.get(event.item.id)
            if mapped is not None:
                study_key, study_name = mapped
            else:
                study_key = event.item.id.removeprefix("study-")
                study_name = _fallback_item_label(event.item, study_key)
            self.post_message(self.StudySelected(study_key, study_name))


class SiteList(ListView):
    """List of sites for a selected study."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("space", "select_cursor", "Select", show=False),
    ]

    class SiteSelected(Message):
        """Event emitted when a site is selected."""

        def __init__(
            self,
            site_id: str,
            site_name: str,
            display_site_id: str | None = None,
        ) -> None:
            """Initialize the site selected event.

            Args:
                site_id: Identifier of the site.
                site_name: Human-readable site name.
                display_site_id: Optional masked display identifier for the site.
            """
            self.site_id = site_id
            self.site_name = site_name
            self.display_site_id = display_site_id
            super().__init__()

    def __init__(
        self,
        sdk: ImednetFacade | AsyncImednetFacade,
        *,
        phi_cache: _StudyPhiRegistryCache | None = None,
        mask_phi: bool = True,
        **kwargs: Any,
    ) -> None:
        """Initialize the SiteList widget.

        Args:
            sdk: Active iMednet SDK facade instance.
            phi_cache: Optional shared per-study ``SensitivityRegistry`` cache.
            mask_phi: When True, mask default and Study-configured PHI values.
            **kwargs: Additional widget arguments.
        """
        super().__init__(**kwargs)
        self.sdk = sdk
        self._phi_cache = phi_cache if phi_cache is not None else _StudyPhiRegistryCache(sdk)
        self.mask_phi = bool(mask_phi)
        self.current_study_key: str | None = None
        self.active_site_id: str | None = None
        self.loaded = False
        self.load_all_active = False
        self.truncated = False
        self.status_notice = ""
        self.pane_state: str = "unselected"
        self.error_message: str = ""
        self.item_count: int = 0
        self.study_not_found: bool = False
        self._site_items: dict[str, tuple[str, str]] = {}
        self._site_display_ids: dict[str, str] = {}
        self._request_id = 0

    def searchable_sites(self) -> list[tuple[str, str, str]]:
        """Return masked in-memory ``(site_id, site_name, display_site_id)`` tuples."""
        return [
            (site_id, site_name, self._site_display_ids.get(item_id, site_id))
            for item_id, (site_id, site_name) in self._site_items.items()
        ]

    def rebind_sdk(
        self,
        sdk: ImednetFacade | AsyncImednetFacade,
        *,
        reset_data: bool = True,
    ) -> None:
        """Swap the SDK reference and optionally clear site state for a new profile."""
        self._request_id += 1
        self.sdk = sdk
        if reset_data:
            self.current_study_key = None
            self.active_site_id = None
            self.loaded = False
            self.load_all_active = False
            self.truncated = False
            self.status_notice = ""
            self.pane_state = "unselected"
            self.error_message = ""
            self.item_count = 0
            self.study_not_found = False
            self._site_items.clear()
            self._site_display_ids.clear()
            if self.is_attached:
                with contextlib.suppress(Exception):
                    self.clear()
            _sync_pane_state(self)

    def _format_site_label(
        self,
        site_id: str,
        site_name: str,
        *,
        display_site_id: str | None = None,
    ) -> str:
        """Format a Site row label with an explicit marker when filtered."""
        shown_id = display_site_id if display_site_id is not None else site_id
        if self.active_site_id is not None and site_id == self.active_site_id:
            return f"[Filter] {site_name} ({shown_id})"
        return f"{site_name} ({shown_id})"

    def set_active_site(self, site_id: str | None) -> None:
        """Mark or clear the active Site filter badge across rendered Site items."""
        self.active_site_id = site_id
        for child in self.children:
            if not isinstance(child, ListItem) or not child.id:
                continue
            mapped = self._site_items.get(child.id)
            if mapped is None:
                continue
            item_site_id, item_site_name = mapped
            is_active = site_id is not None and item_site_id == site_id
            child.set_class(is_active, "active-site-filter")
            with contextlib.suppress(Exception):
                child.query_one(Label).update(
                    self._format_site_label(
                        item_site_id,
                        item_site_name,
                        display_site_id=self._site_display_ids.get(child.id),
                    )
                )

    async def load_sites(self, study_key: str, *, load_all: bool = False) -> None:
        """Fetch and populate site items for a given study key.

        Args:
            study_key: Study key to load sites for.
            load_all: When True, fetch all pages instead of the initial bounded batch.
        """
        self._request_id += 1
        request_id = self._request_id
        same_study = self.current_study_key == study_key
        prev_index = self.index if same_study else None
        self.current_study_key = study_key
        self.load_all_active = bool(load_all)
        self.loading = True
        self.pane_state = "loading"
        self.error_message = ""
        self.study_not_found = False
        _sync_pane_state(self)
        limit = None if load_all else DEFAULT_FETCH_LIMIT
        try:
            if not same_study:
                self.loaded = False
                if self.children:
                    await self.clear()
                if request_id != self._request_id or self.current_study_key != study_key:
                    return
                self._site_items.clear()
                self._site_display_ids.clear()

            sites, truncated = await _fetch_bounded_facade_items(
                self.sdk,
                "get_sites",
                study_key,
                limit=limit,
            )
            if request_id != self._request_id or self.current_study_key != study_key:
                return

            reg = (
                self._phi_cache.registry_for(study_key)
                if self.mask_phi
                else resolve_cli_sensitivity_registry(mask_phi=False)
            )
            masked_sites = mask_cli_models(
                sites,
                study_key=study_key,
                mask_phi=self.mask_phi,
                sdk=self.sdk,
                custom_phi_fields=reg.snapshot()[0] if self.mask_phi else None,
            )

            used_ids: set[str] = set()
            items: list[ListItem] = []
            site_map: dict[str, tuple[str, str]] = {}
            site_display_ids: dict[str, str] = {}
            for raw_site, site in zip(sites, masked_sites, strict=False):
                raw_site_id = getattr(raw_site, "site_id", None)
                cleaned_site_id = _clean_scalar(raw_site_id) if raw_site_id is not None else None
                site_id = cleaned_site_id if cleaned_site_id is not None else "no-id"
                display_site_id = _format_masked_attr(
                    site,
                    ("site_id",),
                    registry=reg,
                    mask_phi=self.mask_phi,
                    fallback="no-id",
                )
                name = _format_masked_attr(
                    site,
                    ("site_name",),
                    registry=reg,
                    mask_phi=self.mask_phi,
                    fallback="Unknown Site",
                )
                item_id = _sanitize_dom_id("site", site_id, used_ids)
                site_map[item_id] = (site_id, name)
                site_display_ids[item_id] = display_site_id
                is_active = self.active_site_id is not None and site_id == self.active_site_id
                item = ListItem(
                    Label(
                        self._format_site_label(site_id, name, display_site_id=display_site_id),
                        markup=False,
                    ),
                    id=item_id,
                    classes="active-site-filter" if is_active else "",
                )
                items.append(item)

            self._site_items = site_map
            self._site_display_ids = site_display_ids
            if self.is_attached:
                if self.children:
                    await self.clear()
                if request_id != self._request_id or self.current_study_key != study_key:
                    return
                target_index = (
                    min(prev_index, len(items) - 1)
                    if items and prev_index is not None
                    else (0 if items else None)
                )
                self._initial_index = target_index
                await self.extend(items)
                if request_id != self._request_id or self.current_study_key != study_key:
                    return
                if items:
                    self.index = target_index
            self.loaded = True
            self.item_count = len(items)
            self.pane_state = "ready" if items else "empty"
            self.error_message = ""
            self.study_not_found = False
            self.truncated = truncated
            self.status_notice = (
                f"Showing first {len(items)} sites (truncated — press 'a' to load all)"
                if truncated
                else ""
            )
            _sync_pane_state(self)
            _sync_widget_truncation(self, len(items), truncated)
            with contextlib.suppress(Exception):
                screen_obj: Any = self.screen
                if isinstance(screen_obj, DashboardScreen):
                    screen_obj.sync_study_missing_state(study_key)
        except Exception as e:
            if request_id == self._request_id and self.current_study_key == study_key:
                reg = _resolve_widget_phi_registry(self) or (
                    self._phi_cache.registry_for(study_key)
                    if self.mask_phi
                    else resolve_cli_sensitivity_registry(mask_phi=False)
                )
                sanitized_err = _sanitize_text(e, registry=reg)
                safe_study = _sanitize_text(study_key, registry=reg)
                self.pane_state = "error"
                self.error_message = f"Error loading Sites — Press 'r' to retry: {sanitized_err}"
                self.study_not_found = isinstance(e, NotFoundError)
                self.truncated = False
                self.status_notice = ""
                logging.getLogger("imednet_tui").error(
                    "Error loading Sites for Study '%s': %s",
                    safe_study,
                    sanitized_err,
                )
                _sync_pane_state(self)
                _sync_widget_truncation(self, self.item_count, False)
                with contextlib.suppress(Exception):
                    screen_obj = self.screen
                    if isinstance(screen_obj, DashboardScreen):
                        screen_obj.sync_study_missing_state(study_key, detail=sanitized_err)
                if hasattr(self.app, "notify"):
                    self.app.notify(
                        f"Error loading sites: {sanitized_err}",
                        severity="error",
                        markup=False,
                    )
        finally:
            if request_id == self._request_id:
                self.loading = False

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        """Handle selection event in the site list view.

        Args:
            event: The ListView selection event.
        """
        if event.item and event.item.id:
            mapped = self._site_items.get(event.item.id)
            if mapped is not None:
                site_id, site_name = mapped
            else:
                site_id = event.item.id.removeprefix("site-")
                site_name = _fallback_item_label(event.item, site_id)
            display_site_id = self._site_display_ids.get(event.item.id)
            self.post_message(
                self.SiteSelected(site_id, site_name, display_site_id=display_site_id)
            )


class SubjectTable(DataTable[Text]):
    """Interactive table displaying subjects."""

    def __init__(
        self,
        sdk: ImednetFacade | AsyncImednetFacade,
        *,
        phi_cache: _StudyPhiRegistryCache | None = None,
        mask_phi: bool = True,
        **kwargs: Any,
    ) -> None:
        """Initialize the SubjectTable widget.

        Args:
            sdk: Active iMednet SDK facade instance.
            phi_cache: Optional shared per-study ``SensitivityRegistry`` cache.
            mask_phi: When True, mask default and Study-configured PHI values.
            **kwargs: Additional widget arguments.
        """
        super().__init__(**kwargs)
        self.sdk = sdk
        self._phi_cache = phi_cache if phi_cache is not None else _StudyPhiRegistryCache(sdk)
        self.mask_phi = bool(mask_phi)
        self.cursor_type = "row"
        self.current_study_key: str | None = None
        self.current_site_id: str | None = None
        self.loaded = False
        self.load_all_active = False
        self.truncated = False
        self.status_notice = ""
        self.pane_state: str = "unselected"
        self.error_message: str = ""
        self.item_count: int = 0
        self.study_not_found: bool = False
        self._masked_rows: list[tuple[str, str, str, str]] = []
        self._request_id = 0

    def searchable_subjects(self) -> list[tuple[int, str, str, str, str]]:
        """Return masked in-memory ``(row_index, subject_key, site, status, created)`` tuples."""
        return [(idx, *row) for idx, row in enumerate(self._masked_rows)]

    def rebind_sdk(
        self,
        sdk: ImednetFacade | AsyncImednetFacade,
        *,
        reset_data: bool = True,
    ) -> None:
        """Swap the SDK reference and optionally clear subject state for a new profile."""
        self._request_id += 1
        self.sdk = sdk
        if reset_data:
            self.current_study_key = None
            self.current_site_id = None
            self.loaded = False
            self.load_all_active = False
            self.truncated = False
            self.status_notice = ""
            self.pane_state = "unselected"
            self.error_message = ""
            self.item_count = 0
            self.study_not_found = False
            self._masked_rows.clear()
            if self.is_mounted:
                with contextlib.suppress(Exception):
                    self.clear()
            _sync_pane_state(self)

    def select_or_add_subject(
        self,
        subject_key: str,
        site_label: str,
        status: str,
        created: str,
    ) -> int:
        """Highlight an existing subject row or append a masked server match and focus it."""
        for idx, (existing_key, _, _, _) in enumerate(self._masked_rows):
            if existing_key == subject_key:
                if self.is_mounted and idx < self.row_count:
                    self.move_cursor(row=idx)
                return idx
        if not self.columns:
            self.add_columns("Subject Key", "Site", "Status", "Created")
        row_tuple = (subject_key, site_label, status, created)
        self._masked_rows.append(row_tuple)
        self.add_row(Text(subject_key), Text(site_label), Text(status), Text(created))
        self.item_count = len(self._masked_rows)
        self.pane_state = "ready"
        _sync_pane_state(self)
        new_idx = len(self._masked_rows) - 1
        if self.is_mounted and new_idx < self.row_count:
            self.move_cursor(row=new_idx)
        return new_idx

    def on_mount(self) -> None:
        """Initialize table columns when widget is mounted."""
        if not self.columns:
            self.add_columns("Subject Key", "Site", "Status", "Created")

    async def load_subjects(
        self,
        study_key: str,
        site_id: str | None = None,
        *,
        load_all: bool = False,
    ) -> None:
        """Fetch and populate subject rows for a study with optional site filtering.

        Args:
            study_key: Study key to query subjects from.
            site_id: Optional site identifier to filter results directly via the SDK facade.
            load_all: When True, fetch all pages instead of the initial bounded batch.
        """
        self._request_id += 1
        request_id = self._request_id
        same_scope = self.current_study_key == study_key and self.current_site_id == site_id
        self.current_study_key = study_key
        self.current_site_id = site_id
        self.load_all_active = bool(load_all)
        if not same_scope:
            self.loaded = False
            self._masked_rows.clear()
            if self.is_mounted:
                self.clear()
        self.loading = True
        self.pane_state = "loading"
        self.error_message = ""
        self.study_not_found = False
        _sync_pane_state(self)
        limit = None if load_all else DEFAULT_FETCH_LIMIT
        try:
            filters: dict[str, Any] = {}
            if site_id is not None:
                filters["site_id"] = site_id
            subjects, truncated = await _fetch_bounded_facade_items(
                self.sdk,
                "get_subjects",
                study_key,
                limit=limit,
                **filters,
            )
            if (
                request_id != self._request_id
                or self.current_study_key != study_key
                or self.current_site_id != site_id
            ):
                return

            reg = (
                self._phi_cache.registry_for(study_key)
                if self.mask_phi
                else resolve_cli_sensitivity_registry(mask_phi=False)
            )
            masked_subjects = mask_cli_models(
                subjects,
                study_key=study_key,
                mask_phi=self.mask_phi,
                sdk=self.sdk,
                custom_phi_fields=reg.snapshot()[0] if self.mask_phi else None,
            )
            rows = [
                _format_subject_row(sub, registry=reg, mask_phi=self.mask_phi)
                for sub in masked_subjects
            ]
            if self.is_mounted:
                self.clear()
            self._masked_rows = [
                (row[0].plain, row[1].plain, row[2].plain, row[3].plain) for row in rows
            ]
            self.add_rows(rows)
            self.loaded = True
            self.item_count = len(rows)
            self.pane_state = "ready" if rows else "empty"
            self.error_message = ""
            self.study_not_found = False
            self.truncated = truncated
            self.status_notice = (
                f"Showing first {len(rows)} subjects (truncated — press 'a' to load all)"
                if truncated
                else ""
            )
            _sync_pane_state(self)
            _sync_widget_truncation(self, len(rows), truncated)
            with contextlib.suppress(Exception):
                screen_obj: Any = self.screen
                if isinstance(screen_obj, DashboardScreen):
                    screen_obj.sync_study_missing_state(study_key)
        except Exception as e:
            if (
                request_id == self._request_id
                and self.current_study_key == study_key
                and self.current_site_id == site_id
            ):
                reg = _resolve_widget_phi_registry(self) or (
                    self._phi_cache.registry_for(study_key)
                    if self.mask_phi
                    else resolve_cli_sensitivity_registry(mask_phi=False)
                )
                sanitized_err = _sanitize_text(e, registry=reg)
                safe_study = _sanitize_text(study_key, registry=reg)
                self.pane_state = "error"
                self.error_message = f"Error loading Subjects — Press 'r' to retry: {sanitized_err}"
                self.study_not_found = isinstance(e, NotFoundError)
                self.truncated = False
                self.status_notice = ""
                logging.getLogger("imednet_tui").error(
                    "Error loading Subjects for Study '%s': %s",
                    safe_study,
                    sanitized_err,
                )
                _sync_pane_state(self)
                _sync_widget_truncation(self, self.item_count, False)
                with contextlib.suppress(Exception):
                    screen_obj = self.screen
                    if isinstance(screen_obj, DashboardScreen):
                        screen_obj.sync_study_missing_state(study_key, detail=sanitized_err)
                if hasattr(self.app, "notify"):
                    self.app.notify(
                        f"Error loading subjects: {sanitized_err}",
                        severity="error",
                        markup=False,
                    )
        finally:
            if request_id == self._request_id:
                self.loading = False


class _TrackedJobPlaceholder:
    """Representation for tracked jobs whose status could not be retrieved."""

    def __init__(
        self,
        job_id: str,
        status: str = "FAILED",
        *,
        is_terminal: bool = False,
        non_retryable: bool = False,
    ) -> None:
        """Initialize placeholder with job ID, status, and terminal flag.

        Args:
            job_id: Identifier of the tracked job.
            status: Status display string, such as POLL_ERROR, FAILED, NOT_FOUND, INVALID, or UNKNOWN.
            is_terminal: Whether background polling should treat this placeholder as terminal.
            non_retryable: Whether manual refreshes should skip re-polling this placeholder.
        """
        self.job_id = job_id
        self.batch_id = job_id
        self.job_type = "Job"
        self.state = status
        self.status = status
        self.job_status = status
        self.date_created = ""
        self.is_terminal = is_terminal
        self.non_retryable = non_retryable


@dataclass
class _TrackedJobEntry:
    """Per-study tracked job state for monotonic evaluation and terminal freezing."""

    job_id: str
    last_job: Any = None
    last_state: JobState | str | None = None
    is_terminal: bool = False
    warning: str | None = None
    record_errors: list[dict[str, Any]] | None = None
    result_resolved: bool = False
    resolving_result: bool = False


def _extract_entry_row(entry: _TrackedJobEntry) -> tuple[str, str, str, str, str, str]:
    """Extract ``(batch_id, state, progress, total, failed, created)`` strings for an entry."""
    job = entry.last_job
    if job is None:
        batch_id = entry.job_id.strip() if entry.job_id.strip() else "-"
        state_str = "WARNING" if entry.warning else "ACTIVE"
        return (batch_id, state_str, "-", "-", "-", "-")

    batch_id = ""
    for attr in ("batch_id", "job_id"):
        raw_id = getattr(job, attr, None)
        if isinstance(raw_id, str) and raw_id.strip():
            batch_id = raw_id.strip()
            break
        if isinstance(raw_id, int) and not isinstance(raw_id, bool):
            batch_id = str(raw_id)
            break
    if not batch_id:
        batch_id = entry.job_id.strip() if entry.job_id.strip() else "-"

    raw_state = getattr(job, "state", None)
    if raw_state is None and not isinstance(job, _TrackedJobPlaceholder):
        raw_state = getattr(job, "status", None) or getattr(job, "job_status", None)

    if raw_state is None:
        state_str = "ACTIVE"
    elif isinstance(raw_state, Enum):
        state_str = str(raw_state.value)
    else:
        cleaned_state = str(raw_state).strip()
        state_str = cleaned_state if cleaned_state else "ACTIVE"

    state_upper = state_str.upper()
    raw_progress = getattr(job, "progress", None)
    if isinstance(raw_progress, (int, float)) and not isinstance(raw_progress, bool):
        progress_str = f"{int(raw_progress)}%"
    elif isinstance(raw_progress, str) and raw_progress.strip():
        cleaned_prog = raw_progress.strip()
        progress_str = cleaned_prog if cleaned_prog.endswith("%") else f"{cleaned_prog}%"
    elif state_upper in _SUCCESS_STATE_NAMES:
        progress_str = "100%"
    else:
        progress_str = "-"

    if isinstance(job, _TrackedJobPlaceholder):
        total_str = "-"
        failed_str = "-"
    else:
        raw_total = getattr(job, "total_records", getattr(job, "record_total_count", None))
        total_str = (
            str(raw_total)
            if isinstance(raw_total, int) and not isinstance(raw_total, bool)
            else "-"
        )
        raw_failed = getattr(job, "failed_records", getattr(job, "record_failure_count", None))
        if raw_failed is None and entry.record_errors:
            raw_failed = len(entry.record_errors)
        failed_str = (
            str(raw_failed)
            if isinstance(raw_failed, int) and not isinstance(raw_failed, bool)
            else "-"
        )

    raw_created = getattr(job, "date_created", None)
    created_str = (
        raw_created.strip() if isinstance(raw_created, str) and raw_created.strip() else "-"
    )

    return (batch_id, state_str, progress_str, total_str, failed_str, created_str)


_JOB_STATUS_PALETTES: dict[str, dict[str, str]] = {
    "dark": {
        "success": "#4EBF71",
        "warning": "#FEA62B",
        "error": "#FF6B81",
    },
    "light": {
        "success": "#0B5E28",
        "warning": "#7A4100",
        "error": "#9E1624",
    },
    "high_contrast": {
        "success": "bold #5CFF8A",
        "warning": "bold #FFE066",
        "error": "bold #FF8080",
    },
}


def _resolve_job_status_style(tone: str, theme_mode: str = "dark") -> str:
    """Resolve a WCAG-compliant Rich style for ``tone`` under ``theme_mode``."""
    palette = _JOB_STATUS_PALETTES.get(theme_mode, _JOB_STATUS_PALETTES["dark"])
    return palette.get(tone, palette["error"])


def _resolve_entry_state_color(
    entry: _TrackedJobEntry,
    state_str: str,
    *,
    theme_mode: str = "dark",
) -> str:
    """Resolve theme-aware Rich style for a tracked job entry's state."""
    job = entry.last_job
    if job is None:
        return _resolve_job_status_style("warning", theme_mode)
    upper_status = state_str.upper()
    raw_failed = getattr(job, "failed_records", getattr(job, "record_failure_count", 0))
    has_failed_records = (
        not isinstance(job, _TrackedJobPlaceholder)
        and isinstance(raw_failed, int)
        and not isinstance(raw_failed, bool)
        and raw_failed > 0
    )
    if (
        getattr(job, "is_failed", False)
        or has_failed_records
        or bool(entry.record_errors)
        or bool(getattr(job, "result_error", None))
    ):
        return _resolve_job_status_style("error", theme_mode)
    if upper_status in _SUCCESS_STATE_NAMES:
        return _resolve_job_status_style("success", theme_mode)
    if upper_status in _ACTIVE_STATE_NAMES:
        return _resolve_job_status_style("warning", theme_mode)
    return _resolve_job_status_style("error", theme_mode)


def _extract_job_record_error_lines(
    entry: _TrackedJobEntry,
    *,
    registry: SensitivityRegistry | None = None,
) -> list[str]:
    """Extract sanitized per-Record error lines via canonical SPI ``extract_record_errors``."""
    job = entry.last_job
    raw_items: list[Any] = (
        list(extract_record_errors(job, registry=registry))
        if job is not None and not isinstance(job, _TrackedJobPlaceholder)
        else []
    )
    if not raw_items and entry.record_errors:
        raw_items.extend(entry.record_errors)

    lines: list[str] = []
    for idx, item in enumerate(raw_items, start=1):
        if item is None:
            continue
        line = format_record_error_line(
            item,
            index=idx,
            registry=registry,
            preserve_ident_keys=True,
        )
        lines.append(f"- {_sanitize_text(line, registry=registry)}")
    return lines


def _read_job_metadata_field(
    job: object,
    *names: str,
    registry: SensitivityRegistry | None = None,
) -> str | None:
    """Read and sanitize the first non-empty scalar field from ``job``."""
    for name in names:
        cleaned = _clean_scalar(_get_configured_attr(job, name))
        if cleaned is not None:
            return _sanitize_text(cleaned, registry=registry)
    return None


class JobTable(DataTable[Text]):
    """Keyboard-scrollable table displaying tracked background study jobs."""

    BINDINGS: ClassVar[list[BindingType]] = [
        ("enter,space", "toggle_job_detail", "Inspect"),
        ("delete,backspace", "untrack_selected_job", "Untrack"),
    ]

    JOB_COLUMNS: ClassVar[tuple[str, ...]] = (
        "Batch ID",
        "State",
        "Progress",
        "Total",
        "Failed",
        "Created",
    )

    def __init__(self, **kwargs: Any) -> None:
        """Initialize the JobTable widget."""
        super().__init__(**kwargs)
        self.cursor_type = "row"

    def allow_focus(self) -> bool:
        """Allow focus only while all ancestor containers and tab panes are displayed."""
        return self.can_focus and all(ancestor.display for ancestor in self.ancestors_with_self)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Hide row-level JobTable shortcuts when no job rows are present."""
        del parameters
        if action in {"toggle_job_detail", "untrack_selected_job"}:
            return self.row_count > 0
        return True

    def on_mount(self) -> None:
        """Initialize job table columns on mount."""
        self._ensure_columns()

    def _ensure_columns(self) -> None:
        """Ensure job columns exist before populating rows."""
        if not self.columns:
            self.add_columns(*self.JOB_COLUMNS)

    def set_job_rows(
        self,
        rows: Sequence[Sequence[str | Text]],
        *,
        preserve_cursor: bool = True,
    ) -> None:
        """Replace displayed job rows while optionally preserving cursor position."""
        self._ensure_columns()
        prev_row = self.cursor_row if preserve_cursor else 0
        self.clear()
        if rows:
            self.add_rows(
                [
                    tuple(cell.copy() if isinstance(cell, Text) else Text(cell) for cell in row)
                    for row in rows
                ]
            )
            if preserve_cursor and prev_row > 0:
                self.move_cursor(row=min(prev_row, len(rows) - 1))
        with contextlib.suppress(Exception):
            self.app.refresh_bindings()

    def _selected_batch_id(self) -> tuple[int, str] | None:
        """Return ``(row_idx, batch_id)`` for the currently highlighted job row, if any."""
        if not self.is_mounted or self.row_count <= 0:
            return None
        row_idx = self.cursor_row
        if row_idx < 0 or row_idx >= self.row_count:
            return None
        batch_id = str(self.get_row_at(row_idx)[0]).strip()
        return row_idx, batch_id

    def action_toggle_job_detail(self) -> None:
        """Toggle the inline ``#job_detail_panel`` for the currently highlighted job row."""
        selected = self._selected_batch_id()
        if selected is None:
            return
        row_idx, batch_id = selected
        for ancestor in self.ancestors:
            if isinstance(ancestor, JobMonitor):
                if batch_id and batch_id != "-":
                    ancestor.toggle_job_detail(batch_id)
                elif 0 <= row_idx < len(ancestor.tracked_job_ids):
                    ancestor.toggle_job_detail(ancestor.tracked_job_ids[row_idx])
                break

    def action_untrack_selected_job(self) -> None:
        """Remove the currently highlighted job row from the enclosing JobMonitor."""
        selected = self._selected_batch_id()
        if selected is None:
            return
        row_idx, batch_id = selected
        for ancestor in self.ancestors:
            if isinstance(ancestor, JobMonitor):
                if batch_id and batch_id != "-":
                    ancestor.untrack_job(batch_id)
                elif 0 <= row_idx < len(ancestor.tracked_job_ids):
                    ancestor.untrack_job(ancestor.tracked_job_ids[row_idx])
                break


class JobDetailPanel(VerticalScroll):
    """Focusable, keyboard-scrollable split pane displaying sanitized job metadata and errors."""

    can_focus = True
    can_focus_children = False

    def __init__(
        self,
        content: str = "",
        *,
        markup: bool = False,
        **kwargs: Any,
    ) -> None:
        """Initialize the scrollable job detail pane."""
        super().__init__(**kwargs)
        self._content_text = content
        self._markup = markup

    def allow_focus(self) -> bool:
        """Allow keyboard focus only when visible inside an active displayed tab pane."""
        return (
            self.can_focus
            and self.has_class("visible")
            and all(ancestor.display for ancestor in self.ancestors_with_self)
        )

    def compose(self) -> ComposeResult:
        """Compose inner Static body inside the scrollable viewport."""
        yield Static(self._content_text, id="job_detail_body", markup=self._markup)

    def update(self, content: str = "") -> None:
        """Update rendered detail text inside the scrollable viewport."""
        self._content_text = content
        if self.is_mounted:
            with contextlib.suppress(Exception):
                self.query_one("#job_detail_body", Static).update(content)

    def render(self) -> Text:
        """Return Rich Text snapshot of detail content for inspection."""
        return Text(self._content_text)


class JobMonitor(Container):
    """Widget registering, polling, and displaying study background jobs."""

    DEFAULT_CSS = """
    JobMonitor {
        layout: vertical;
        height: 1fr;
        background: $surface;
        border: none;
    }

    JobMonitor #batch_id_input {
        height: 1;
        border: none;
        padding: 0 1;
        background: $boost;
        color: $text;
    }

    JobMonitor #batch_id_input:focus {
        background: $panel;
        text-style: bold;
    }

    JobMonitor #job_monitor_notice {
        height: 1;
        max-height: 1;
        overflow: hidden;
        text-overflow: ellipsis;
        text-wrap: nowrap;
        padding: 0 1;
        color: $text;
    }

    JobMonitor #job_split_pane {
        layout: horizontal;
        width: 1fr;
        height: 1fr;
    }

    JobMonitor #job_table {
        width: 1fr;
        height: 1fr;
    }

    JobMonitor #job_detail_panel {
        display: none;
        width: 1fr;
        height: 1fr;
        overflow-x: auto;
        overflow-y: auto;
        padding: 0 1;
        background: $panel;
        color: $text;
        border-left: solid $primary;
    }

    JobMonitor #job_detail_panel:focus {
        border-left: double $accent;
    }

    JobMonitor #job_detail_panel > #job_detail_body {
        width: 1fr;
        height: auto;
        min-height: 100%;
    }

    JobMonitor #job_detail_panel.visible {
        display: block;
    }
    """

    MAX_CONCURRENT_POLLS: ClassVar[int] = 5
    REFRESH_WORKER_GROUP: ClassVar[str] = "refresh-jobs"

    def __init__(
        self,
        sdk: ImednetFacade | AsyncImednetFacade,
        *,
        max_concurrency: int = MAX_CONCURRENT_POLLS,
        phi_cache: _StudyPhiRegistryCache | None = None,
        mask_phi: bool = True,
        profile_id: str = DEFAULT_PROFILE_NAME,
        **kwargs: Any,
    ) -> None:
        """Initialize the JobMonitor widget.

        Args:
            sdk: Active iMednet SDK facade instance.
            max_concurrency: Maximum number of concurrent status polling requests.
            phi_cache: Optional shared per-study ``SensitivityRegistry`` cache.
            mask_phi: When True, mask default and Study-configured PHI values.
            profile_id: Initial profile partition key for tracked jobs.
            **kwargs: Additional widget arguments.
        """
        super().__init__(**kwargs)
        self.sdk = sdk
        self.max_concurrency = max_concurrency
        self._phi_cache = phi_cache if phi_cache is not None else _StudyPhiRegistryCache(sdk)
        self.mask_phi = bool(mask_phi)
        self.current_profile_id: str = (
            profile_id or DEFAULT_PROFILE_NAME
        ).strip() or DEFAULT_PROFILE_NAME
        self._semaphore: asyncio.Semaphore | None = None
        self.timer: Timer | None = None
        self._polling_active = False
        self.current_study_key: str | None = None
        self._jobs_by_profile: dict[str, dict[str, dict[str, _TrackedJobEntry]]] = {
            self.current_profile_id: {}
        }
        self._missing_studies_by_profile: dict[str, dict[str, str]] = {self.current_profile_id: {}}
        self._unassigned_jobs_by_profile: dict[str, list[str]] = {self.current_profile_id: []}
        self._study_jobs: dict[str, dict[str, _TrackedJobEntry]] = self._jobs_by_profile[
            self.current_profile_id
        ]
        self._missing_studies: dict[str, str] = self._missing_studies_by_profile[
            self.current_profile_id
        ]
        self._unassigned_job_ids: list[str] = self._unassigned_jobs_by_profile[
            self.current_profile_id
        ]
        self._rendered_study_key: str | None = None
        self._inspected_job_id: str | None = None
        self._detail_text: str = ""
        self._detail_tasks: set[asyncio.Task[Any]] = set()
        self._summary_renderable = Text("Job Monitor: Select a study to view background jobs.")
        self._summary_text = self._summary_renderable.markup

    def tracked_job_ids_for_partition(self, profile_id: str, study_key: str) -> list[str]:
        """Return tracked job IDs stored under ``(profile_id, study_key)``."""
        prof_jobs = self._jobs_by_profile.get(profile_id, {})
        return list(prof_jobs.get(study_key, ()))

    def _notify_batches_changed(self, study_key: str | None) -> None:
        """Notify the parent app when tracked batch IDs change for session persistence."""
        if not study_key:
            return
        with contextlib.suppress(Exception):
            handler = getattr(self.app, "_on_study_batches_changed", None)
            if callable(handler):
                handler(
                    self.current_profile_id, study_key, list(self._study_jobs.get(study_key, ()))
                )

    def rebind_sdk(
        self,
        sdk: ImednetFacade | AsyncImednetFacade,
        *,
        profile_id: str | None = None,
        preserve_state: bool = False,
    ) -> None:
        """Cancel active polling/detail tasks, swap ``sdk``, and partition jobs by profile."""
        self._pause_timer()
        for task in list(self._detail_tasks):
            if not task.done():
                task.cancel()
        self._detail_tasks.clear()
        with contextlib.suppress(Exception):
            self.workers.cancel_group(self, self.REFRESH_WORKER_GROUP)
        with contextlib.suppress(Exception):
            self.screen.workers.cancel_group(self, self.REFRESH_WORKER_GROUP)

        self.sdk = sdk
        target_profile = (
            (profile_id.strip() or DEFAULT_PROFILE_NAME)
            if profile_id is not None
            else self.current_profile_id
        )
        self.current_profile_id = target_profile
        self._study_jobs = self._jobs_by_profile.setdefault(target_profile, {})
        self._missing_studies = self._missing_studies_by_profile.setdefault(target_profile, {})
        self._unassigned_job_ids = self._unassigned_jobs_by_profile.setdefault(target_profile, [])

        if preserve_state:
            if self.current_study_key:
                self._sync_timer_for_study(self.current_study_key)
                self.schedule_refresh(retry_placeholders=True)
            return

        self.current_study_key = None
        self._rendered_study_key = None
        self._inspected_job_id = None
        self._detail_text = ""
        with contextlib.suppress(Exception):
            self.query_one("#job_detail_panel", JobDetailPanel).remove_class("visible")
        self._render_unassigned_jobs()

    def searchable_jobs(self) -> list[tuple[str, str, str]]:
        """Return sanitized ``(job_id, batch_id, status)`` tuples for tracked jobs."""
        reg = self._active_registry()
        if self.current_study_key is None:
            return [
                (jid, _sanitize_text(jid, registry=reg), "QUEUED")
                for jid in self._unassigned_job_ids
            ]
        entries = self._study_jobs.get(self.current_study_key, {})
        results: list[tuple[str, str, str]] = []
        for job_id, entry in entries.items():
            batch_id, state_str, _, _, _, _ = _extract_entry_row(entry)
            results.append(
                (
                    job_id,
                    _sanitize_text(batch_id, registry=reg),
                    _sanitize_text(state_str, registry=reg),
                )
            )
        return results

    def focus_job(self, job_id: str) -> bool:
        """Focus ``#job_table`` and move the cursor to the tracked job matching ``job_id``."""
        with contextlib.suppress(Exception):
            table = self.query_one("#job_table", JobTable)
            table.focus()
            target_ids = self.tracked_job_ids
            for idx, tracked_id in enumerate(target_ids):
                if tracked_id == job_id and idx < table.row_count:
                    table.move_cursor(row=idx)
                    return True
            for idx in range(table.row_count):
                if str(table.get_row_at(idx)[0]).strip() == job_id:
                    table.move_cursor(row=idx)
                    return True
            return True
        return False

    def _active_registry(self, study_key: str | None = None) -> SensitivityRegistry:
        """Return the isolated ``SensitivityRegistry`` for ``study_key`` or active study."""
        if not self.mask_phi:
            return resolve_cli_sensitivity_registry(mask_phi=False)
        target = study_key if study_key is not None else self.current_study_key
        return self._phi_cache.registry_for(target)

    @property
    def semaphore(self) -> asyncio.Semaphore:
        """Asyncio semaphore bounding simultaneous job status queries."""
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(self.max_concurrency)
        return self._semaphore

    @property
    def tracked_job_ids(self) -> list[str]:
        """Return tracked job IDs in registration order for the active study."""
        if self.current_study_key is not None:
            return list(self._study_jobs.get(self.current_study_key, ()))
        return list(self._unassigned_job_ids)

    @tracked_job_ids.setter
    def tracked_job_ids(self, value: Sequence[str]) -> None:
        normalized = _normalize_batch_ids(list(value))
        if self.current_study_key is not None:
            existing = self._study_jobs.get(self.current_study_key, {})
            self._study_jobs[self.current_study_key] = {
                jid: existing.get(jid, _TrackedJobEntry(job_id=jid)) for jid in normalized
            }
        else:
            self._unassigned_job_ids = normalized

    @property
    def is_polling_active(self) -> bool:
        """Return True when the background refresh timer is unpaused."""
        return self._polling_active

    def _pause_timer(self) -> None:
        """Pause the background polling timer if initialized."""
        self._polling_active = False
        if self.timer is not None:
            self.timer.pause()

    def _resume_timer(self) -> None:
        """Resume the background polling timer if initialized."""
        if self.timer is not None:
            self.timer.resume()
            self._polling_active = True

    def _entries_for_study(self, study_key: str) -> dict[str, _TrackedJobEntry]:
        """Return the ordered tracked-job map for ``study_key``."""
        entries = self._study_jobs.setdefault(study_key, {})
        if self._unassigned_job_ids and study_key == self.current_study_key:
            for jid in self._unassigned_job_ids:
                entries.setdefault(jid, _TrackedJobEntry(job_id=jid))
            self._unassigned_job_ids.clear()
        return entries

    def _has_active_tracked_jobs(self, study_key: str) -> bool:
        """Return True if ``study_key`` has unpolled or non-terminal tracked jobs."""
        entries = self._study_jobs.get(study_key)
        if not entries:
            return False
        return any(not entry.is_terminal for entry in entries.values())

    def _sync_timer_for_study(self, study_key: str | None) -> None:
        """Resume polling timer only when active jobs exist; pause otherwise."""
        if self.timer is None:
            self._polling_active = False
            return
        if not study_key:
            self._pause_timer()
            return
        if self._has_active_tracked_jobs(study_key):
            self._resume_timer()
        else:
            self._pause_timer()

    def compose(self) -> ComposeResult:
        """Compose inline batch input, status notice, and bounded horizontal split pane."""
        yield Input(
            placeholder="Enter batch ID(s) to track (e.g. BATCH-001) and press Enter...",
            id="batch_id_input",
        )
        yield Static(self._summary_renderable.plain, id="job_monitor_notice", markup=False)
        with Container(id="job_split_pane"):
            yield JobTable(id="job_table")
            yield JobDetailPanel("", id="job_detail_panel", markup=False)

    def _resolve_entry_for_detail(self, job_id: str) -> _TrackedJobEntry | None:
        """Resolve a ``_TrackedJobEntry`` for ``job_id`` in the active study."""
        if self.current_study_key is None:
            return None
        entries = self._study_jobs.get(self.current_study_key, {})
        if job_id in entries:
            return entries[job_id]
        for entry in entries.values():
            if _extract_entry_row(entry)[0] == job_id:
                return entry
        return None

    def _format_job_detail_text(self, job_id: str) -> str | None:
        """Build sanitized inline detail text for ``job_id``, or None if untracked."""
        reg = self._active_registry()
        if self.current_study_key is None:
            if job_id not in self._unassigned_job_ids:
                return None
            safe_id = _sanitize_text(job_id, registry=reg)
            return "\n".join(
                [
                    f"Job Details: {safe_id} [QUEUED]",
                    "Job ID: -",
                    f"Batch ID: {safe_id}",
                    "Status: QUEUED",
                    "Created: -",
                    "Started: -",
                    "Finished: -",
                    "Note: Queued — select a study to bind and poll this batch.",
                ]
            )

        entry = self._resolve_entry_for_detail(job_id)
        if entry is None:
            return None

        batch_id, state_str, progress_str, total_str, failed_str, _ = _extract_entry_row(entry)
        safe_batch_id = _sanitize_text(batch_id, registry=reg)
        safe_state = _sanitize_text(state_str, registry=reg)
        job = entry.last_job
        is_placeholder = job is None or isinstance(job, _TrackedJobPlaceholder)
        resolved_job_id = (
            "-"
            if is_placeholder
            else (_read_job_metadata_field(job, "job_id", "jobId", registry=reg) or "-")
        )
        resolved_batch_id = (
            safe_batch_id
            if is_placeholder
            else (
                _read_job_metadata_field(job, "batch_id", "batchId", registry=reg) or safe_batch_id
            )
        )
        resolved_created = (
            "-"
            if is_placeholder
            else (_read_job_metadata_field(job, "date_created", "dateCreated", registry=reg) or "-")
        )
        resolved_started = (
            "-"
            if is_placeholder
            else (_read_job_metadata_field(job, "date_started", "dateStarted", registry=reg) or "-")
        )
        resolved_finished = (
            "-"
            if is_placeholder
            else (
                _read_job_metadata_field(job, "date_finished", "dateFinished", registry=reg) or "-"
            )
        )
        resolved_result_url = (
            None
            if is_placeholder
            else _read_job_metadata_field(job, "result_url", "resultUrl", registry=reg)
        )

        lines = [
            f"Job Details: {safe_batch_id} [{safe_state}] "
            f"(progress={progress_str}, total={total_str}, failed={failed_str})",
            f"Job ID: {resolved_job_id}",
            f"Batch ID: {resolved_batch_id}",
            f"Status: {safe_state}",
            f"Created: {resolved_created}",
            f"Started: {resolved_started}",
            f"Finished: {resolved_finished}",
        ]
        if resolved_result_url:
            lines.append(f"Result URL: {resolved_result_url}")

        has_diagnostic = False
        raw_res_err = getattr(job, "result_error", None) if job is not None else None
        sanitized_res_err = (
            _sanitize_text(raw_res_err.strip(), registry=reg)
            if isinstance(raw_res_err, str) and raw_res_err.strip()
            else None
        )
        if sanitized_res_err:
            lines.append(f"Result Error: {sanitized_res_err}")
            has_diagnostic = True

        record_error_lines = _extract_job_record_error_lines(entry, registry=reg)
        if record_error_lines:
            lines.append(f"Record Errors ({len(record_error_lines)}):")
            lines.extend(record_error_lines)
            has_diagnostic = True

        if entry.warning:
            sanitized_warn = _sanitize_text(entry.warning, registry=reg)
            if sanitized_warn != sanitized_res_err:
                lines.append(f"Diagnostic: {sanitized_warn}")
                has_diagnostic = True

        if not has_diagnostic:
            upper_state = state_str.upper()
            raw_result_url = (
                None
                if is_placeholder
                else (
                    _get_configured_attr(job, "result_url")
                    or _get_configured_attr(job, "resultUrl")
                )
            )
            has_unresolved_result_url = (
                not is_placeholder
                and bool(entry.is_terminal or upper_state in _SUCCESS_STATE_NAMES)
                and _get_configured_attr(job, "results") is None
                and is_fetchable_result_url(raw_result_url)
            )
            if upper_state == "NOT_FOUND" or entry.last_state == "NOT_FOUND":
                safe_study = _sanitize_text(self.current_study_key, registry=reg)
                lines.append(
                    f"Diagnostic: Batch '{resolved_batch_id}' was not found in study '{safe_study}'."
                )
            elif upper_state == "POLL_ERROR":
                lines.append(
                    "Diagnostic: Transient poll error occurred; polling will retry automatically."
                )
            elif (
                entry.is_terminal and upper_state in {"INVALID", "FAILED", "CANCELLED", "TIMEOUT"}
            ) or bool(getattr(job, "is_failed", False)):
                lines.append(f"Diagnostic: Job entered terminal state {safe_state}.")
            elif has_unresolved_result_url:
                if entry.resolving_result:
                    lines.append("Notice: Resolving resultUrl record diagnostics on demand...")
                else:
                    lines.append(
                        "Notice: Unresolved resultUrl — per-record diagnostics have not been fetched yet."
                    )
            else:
                lines.append("No errors reported.")
        return "\n".join(lines)

    def _sync_job_detail_panel(self, *, reset_scroll: bool = False) -> None:
        """Synchronize ``#job_detail_panel`` content and visibility with ``_inspected_job_id``."""
        if self._inspected_job_id is None:
            self._detail_text = ""
        else:
            rendered = self._format_job_detail_text(self._inspected_job_id)
            if rendered is None:
                self._inspected_job_id = None
                self._detail_text = ""
            else:
                self._detail_text = rendered

        if not self.is_mounted:
            return
        with contextlib.suppress(Exception):
            panel = self.query_one("#job_detail_panel", JobDetailPanel)
            panel.update(self._detail_text)
            panel.set_class(bool(self._inspected_job_id), "visible")
            if reset_scroll:
                panel.scroll_home(animate=False)
        with contextlib.suppress(Exception):
            self.app.refresh_bindings()

    def _resolve_sdk_result_policy(self) -> ResultResolutionPolicy:
        """Return the active ``ResultResolutionPolicy`` from public facade attributes or default."""
        policy = _get_configured_attr(self.sdk, "result_resolution_policy")
        if isinstance(policy, ResultResolutionPolicy):
            return policy
        cfg = _get_configured_attr(self.sdk, "config")
        cfg_policy = _get_configured_attr(cfg, "result_resolution_policy")
        if isinstance(cfg_policy, ResultResolutionPolicy):
            return cfg_policy
        return ResultResolutionPolicy.IF_RESULT_URL

    def _should_resolve_job_results(self, resolve_results: bool | None = None) -> bool:
        """Return whether ``JobMonitor`` should resolve ``resultUrl`` for the active SDK policy."""
        return should_resolve_results(self._resolve_sdk_result_policy(), resolve_results)

    def _resolve_on_demand_strategy(self) -> tuple[str, Callable[..., Any]] | None:
        """Return ``('poll_job', fn)`` or ``('fetch_result', fn)`` from public facade members."""
        poll_job_fn = _get_configured_callable(self.sdk, "poll_job")
        if poll_job_fn is not None:
            return ("poll_job", poll_job_fn)
        jobs_ep = _get_configured_attr(self.sdk, "jobs")
        if jobs_ep is not None:
            fetch_fn = _get_configured_callable(jobs_ep, "fetch_result")
            if fetch_fn is not None:
                return ("fetch_result", fetch_fn)
        return None

    @staticmethod
    def _entry_needs_result_resolution(entry: _TrackedJobEntry | None) -> bool:
        """Return True when ``entry`` is terminal with an unfetched, fetchable ``resultUrl``."""
        if entry is None or entry.result_resolved or entry.resolving_result:
            return False
        job = entry.last_job
        if job is None or isinstance(job, _TrackedJobPlaceholder):
            return False
        if not entry.is_terminal and not bool(getattr(job, "is_terminal", False)):
            return False
        if _get_configured_attr(job, "results") is not None:
            return False
        if _get_configured_attr(job, "result_error") is not None:
            return False
        raw_url = _get_configured_attr(job, "result_url") or _get_configured_attr(job, "resultUrl")
        return is_fetchable_result_url(raw_url)

    async def resolve_job_result(
        self,
        job_id: str,
        *,
        study_key: str | None = None,
        resolve_results: bool | None = None,
    ) -> bool:
        """Resolve ``resultUrl`` once on demand for a terminal tracked job via the SPI facade."""
        if not self._should_resolve_job_results(resolve_results):
            return False
        target_study = study_key if study_key is not None else self.current_study_key
        if not target_study:
            return False
        entry = (
            self._resolve_entry_for_detail(job_id)
            if target_study == self.current_study_key
            else self._entries_for_study(target_study).get(job_id.strip())
        )
        if not self._entry_needs_result_resolution(entry):
            return False
        assert entry is not None
        strategy = self._resolve_on_demand_strategy()
        if strategy is None:
            return False

        mode, fn = strategy
        entry.resolving_result = True
        if target_study == self.current_study_key:
            self._sync_job_detail_panel()

        reg = self._active_registry(target_study)
        batch_id = _extract_entry_row(entry)[0]
        if not batch_id or batch_id == "-":
            batch_id = entry.job_id.strip()

        try:
            async with self.semaphore:
                if mode == "poll_job":
                    poll_candidates: dict[str, Any] = {
                        "interval": 0.0,
                        "timeout": 30.0,
                    }
                    if resolve_results is not None:
                        poll_candidates["resolve_results"] = resolve_results
                    call_kwargs = _build_supported_kwargs(fn, poll_candidates)
                    if inspect.iscoroutinefunction(fn):
                        resolved = await fn(target_study, batch_id, **call_kwargs)
                    else:
                        maybe_coro = await asyncio.to_thread(
                            fn, target_study, batch_id, **call_kwargs
                        )
                        resolved = (
                            await maybe_coro if inspect.isawaitable(maybe_coro) else maybe_coro
                        )
                else:
                    cloned_job = copy.deepcopy(entry.last_job)
                    if inspect.iscoroutinefunction(fn):
                        resolved = await fetch_terminal_job_result_async(
                            cloned_job,
                            fn,
                            batch_id=batch_id,
                            registry=reg,
                        )
                    else:
                        resolved = await asyncio.to_thread(
                            fetch_terminal_job_result,
                            cloned_job,
                            fn,
                            batch_id=batch_id,
                            registry=reg,
                        )
                    evaluate_job_state(resolved, registry=reg)
        except JobFailedError as err:
            resolved_status = getattr(err, "status", None) or entry.last_job
            entry.last_job = resolved_status
            raw_state = getattr(resolved_status, "state", None)
            if raw_state is not None:
                entry.last_state = raw_state
            entry.is_terminal = True
            entry.result_resolved = True
            entry.resolving_result = False
            extracted = (
                extract_record_errors(resolved_status, registry=reg)
                if resolved_status is not None
                else []
            )
            entry.record_errors = (
                extracted if extracted else (list(err.record_errors) if err.record_errors else None)
            )
            entry.warning = _sanitize_text(err, registry=reg)
        except Exception as err:
            sanitized_err = _sanitize_text(err, registry=reg)
            logging.getLogger("imednet_tui").error(
                "Error resolving Job result for %s: %s",
                _sanitize_text(entry.job_id, registry=reg),
                sanitized_err,
            )
            entry.result_resolved = True
            entry.resolving_result = False
            if entry.last_job is not None and isinstance(entry.last_job, JobStatus):
                entry.last_job.result_error = sanitized_err
            entry.warning = sanitized_err
        else:
            entry.result_resolved = True
            entry.resolving_result = False
            if resolved is not None and not isinstance(resolved, NonCallableMock):
                entry.last_job = resolved
                raw_state = getattr(resolved, "state", None)
                if raw_state is not None:
                    entry.last_state = raw_state
                extracted = extract_record_errors(resolved, registry=reg)
                entry.record_errors = extracted if extracted else None
                raw_failed = getattr(resolved, "failed_records", 0)
                res_err = getattr(resolved, "result_error", None)
                if (isinstance(raw_failed, int) and raw_failed > 0) or extracted or res_err:
                    synth_err = JobFailedError(
                        f"Job {batch_id} ended in state {getattr(resolved, 'state', 'COMPLETED')}",
                        resolved,
                        registry=reg,
                    )
                    entry.warning = _sanitize_text(synth_err, registry=reg)

        if target_study == self.current_study_key:
            self._render_study_entries(target_study, self._entries_for_study(target_study))
        return True

    def _schedule_result_resolution_if_needed(self, job_id: str) -> None:
        """Schedule background on-demand ``resultUrl`` resolution when inspecting ``job_id``."""
        if not self._should_resolve_job_results():
            return
        study_key = self.current_study_key
        if not study_key:
            return
        entry = self._resolve_entry_for_detail(job_id)
        if not self._entry_needs_result_resolution(entry):
            return
        if self._resolve_on_demand_strategy() is None:
            return
        assert entry is not None
        entry.resolving_result = True
        self._sync_job_detail_panel()

        async def _runner() -> None:
            entry.resolving_result = False
            await self.resolve_job_result(job_id, study_key=study_key)

        if self.is_mounted:
            self.run_worker(
                cast(Any, _runner),
                exclusive=False,
                group=f"{self.REFRESH_WORKER_GROUP}_detail",
            )
            return
        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(_runner())
            self._detail_tasks.add(task)
            task.add_done_callback(self._detail_tasks.discard)
        except RuntimeError:
            entry.resolving_result = False

    def toggle_job_detail(self, job_id: str) -> bool:
        """Toggle inline ``#job_detail_panel`` for ``job_id``; return True when open."""
        cleaned = job_id.strip()
        if not cleaned:
            return False
        if self._inspected_job_id == cleaned:
            self._inspected_job_id = None
            self._sync_job_detail_panel(reset_scroll=True)
            return False
        self._inspected_job_id = cleaned
        self._sync_job_detail_panel(reset_scroll=True)
        if self._inspected_job_id is not None:
            self._schedule_result_resolution_if_needed(cleaned)
        return self._inspected_job_id is not None

    @property
    def is_detail_open(self) -> bool:
        """Return True when ``#job_detail_panel`` is currently open for a tracked job."""
        return self._inspected_job_id is not None

    def close_job_detail(self) -> bool:
        """Close ``#job_detail_panel`` if open; return True when a panel was closed."""
        if self._inspected_job_id is None:
            return False
        self._inspected_job_id = None
        self._sync_job_detail_panel(reset_scroll=True)
        return True

    def update(self, content: str | Text = "") -> None:
        """Store summary text or renderable for non-composited inspection and testing."""
        if isinstance(content, Text):
            self._summary_renderable = content.copy()
            self._summary_text = content.markup
        else:
            self._summary_text = content
            self._summary_renderable = Text(content)

    def render(self) -> Text:
        """Return summary text representation for non-composited inspection."""
        return self._summary_renderable.copy()

    def _update_ui(
        self,
        *,
        summary: Text | str,
        notice_text: str | None = None,
        rows: Sequence[Sequence[str | Text]] = (),
        preserve_cursor: bool = True,
    ) -> None:
        """Synchronize summary renderable, notice banner, and table rows when mounted."""
        summary_renderable = summary.copy() if isinstance(summary, Text) else Text(summary)
        self.update(summary_renderable.markup if isinstance(summary, Text) else summary)
        self._summary_renderable = summary_renderable
        if not self.is_mounted:
            self._sync_job_detail_panel()
            return
        with contextlib.suppress(Exception):
            notice = self.query_one("#job_monitor_notice", Static)
            notice.update(notice_text if notice_text is not None else summary_renderable.plain)
        with contextlib.suppress(Exception):
            table = self.query_one("#job_table", JobTable)
            table.set_job_rows(rows, preserve_cursor=preserve_cursor)
        self._sync_job_detail_panel()

    def _active_theme_mode(self) -> str:
        """Resolve active palette mode: ``'high_contrast'``, ``'light'``, or ``'dark'``."""
        with contextlib.suppress(Exception):
            app = self.app
            if getattr(app, "high_contrast_enabled", False) or "high-contrast" in app.classes:
                return "high_contrast"
            with contextlib.suppress(Exception):
                if "high-contrast" in self.screen.classes:
                    return "high_contrast"
            current_theme = getattr(app, "current_theme", None)
            if current_theme is not None and not getattr(current_theme, "dark", True):
                return "light"
        return "dark"

    def rerender_for_theme(self) -> None:
        """Re-render tracked job status cells and summary for the active theme."""
        if self.current_study_key:
            entries = self._study_jobs.get(self.current_study_key, {})
            if entries:
                self._render_study_entries(self.current_study_key, entries)
        elif self._unassigned_job_ids:
            self._render_unassigned_jobs()

    def _render_unassigned_jobs(self) -> None:
        """Render queued CLI batch IDs prior to study selection without starting polling."""
        self._pause_timer()
        self._rendered_study_key = None
        if not self._unassigned_job_ids:
            self._update_ui(
                summary=Text("Job Monitor: Select a study to view background jobs."),
                notice_text="Select a study, then enter batch ID(s) above to track jobs.",
                rows=(),
                preserve_cursor=False,
            )
            return

        theme_mode = self._active_theme_mode()
        queued_style = _resolve_job_status_style("warning", theme_mode)
        rows: list[tuple[Text, Text, Text, Text, Text, Text]] = []
        summary_parts: list[str | Text | tuple[str, str]] = [
            (f"Queued Jobs ({len(self._unassigned_job_ids)})", "bold")
        ]
        sanitized_ids: list[str] = []
        for jid in self._unassigned_job_ids:
            safe_id = _sanitize_text(jid)
            sanitized_ids.append(safe_id)
            rows.append(
                (
                    Text(safe_id),
                    Text("QUEUED", style=queued_style),
                    Text("-"),
                    Text("-"),
                    Text("-"),
                    Text("-"),
                )
            )
            summary_parts.extend(["\n", ("QUEUED", queued_style), f" - Job ({safe_id})"])
        prefix = f"Queued Jobs ({len(rows)}): "
        suffix = " — select a study"
        joined_ids = ", ".join(sanitized_ids)
        max_ids_len = max(12, 73 - len(prefix) - len(suffix))
        if len(joined_ids) > max_ids_len:
            joined_ids = f"{joined_ids[: max_ids_len - 1]}…"
        notice_text = f"{prefix}{joined_ids}{suffix}"
        self._update_ui(
            summary=Text.assemble(*summary_parts),
            notice_text=notice_text,
            rows=rows,
            preserve_cursor=True,
        )

    def _render_missing_study_jobs(self, study_key: str) -> None:
        """Pause background polling and mark ``study_key`` as missing (not found)."""
        self._pause_timer()
        self._rendered_study_key = study_key
        reg = self._active_registry(study_key)
        safe_study = _sanitize_text(study_key, registry=reg)
        detail = self._missing_studies.get(study_key, "")
        detail_suffix = f" ({detail})" if detail else ""
        missing_msg = (
            f"Job Monitor: Study '{safe_study}' was not found (missing){detail_suffix}. "
            "Press 'r' to retry or select an available Study."
        )
        err_style = _resolve_job_status_style("error", self._active_theme_mode())
        self._update_ui(
            summary=Text.assemble((missing_msg, err_style)),
            notice_text=missing_msg,
            rows=(),
            preserve_cursor=False,
        )

    def mark_study_missing(self, study_key: str, *, detail: str = "") -> None:
        """Mark ``study_key`` as missing when Study endpoints return ``NotFoundError``."""
        reg = self._active_registry(study_key)
        self._missing_studies[study_key] = _sanitize_text(detail, registry=reg) if detail else ""
        if self.current_study_key != study_key:
            return
        entries = self._entries_for_study(study_key)
        if not entries:
            self._render_missing_study_jobs(study_key)
        else:
            self._render_study_entries(study_key, entries)

    def clear_study_missing(self, study_key: str) -> None:
        """Clear any missing-Study marker for ``study_key`` after a successful fetch."""
        if study_key not in self._missing_studies:
            return
        del self._missing_studies[study_key]
        if self.current_study_key != study_key:
            return
        entries = self._entries_for_study(study_key)
        if not entries:
            self._render_empty_study_jobs(study_key)
        else:
            self._render_study_entries(study_key, entries)

    def _render_empty_study_jobs(self, study_key: str) -> None:
        """Pause background polling and display the empty-study batch prompt."""
        if study_key in self._missing_studies:
            self._render_missing_study_jobs(study_key)
            return
        self._pause_timer()
        self._rendered_study_key = study_key
        empty_msg = "No jobs tracked yet. Enter batch ID(s) above and press Enter."
        self._update_ui(
            summary=Text(empty_msg),
            notice_text=empty_msg,
            rows=(),
            preserve_cursor=False,
        )

    def _on_poll_timer(self) -> None:
        """Trigger an exclusive background refresh on interval timer ticks."""
        self.schedule_refresh()

    def schedule_refresh(self, *, retry_placeholders: bool = False) -> None:
        """Schedule job polling through a single exclusive worker group when mounted."""
        if not self.is_mounted:
            return

        async def _runner() -> None:
            await self.refresh_jobs(retry_placeholders=retry_placeholders)

        self.run_worker(
            cast(Any, _runner),
            exclusive=True,
            group=self.REFRESH_WORKER_GROUP,
        )

    def on_mount(self) -> None:
        """Set up status message and interval polling timer on mount."""
        self.timer = self.set_interval(10.0, self._on_poll_timer, pause=True)
        self._polling_active = False
        if self.current_study_key:
            self._sync_timer_for_study(self.current_study_key)
            self.schedule_refresh()
        else:
            self._render_unassigned_jobs()

    def track_jobs(
        self,
        job_ids: Sequence[str] | str,
        *,
        study_key: str | None = None,
        refresh: bool = True,
    ) -> list[str]:
        """Register one or more batch/job IDs for a study.

        Args:
            job_ids: Batch ID string or sequence of batch IDs to register.
            study_key: Study key to partition the IDs under; defaults to active study.
            refresh: When True, trigger an immediate poll if the study is active.

        Returns:
            Normalized batch IDs processed from ``job_ids``.
        """
        parsed_ids = _normalize_batch_ids(job_ids)
        if not parsed_ids:
            return []

        target_study = study_key if study_key is not None else self.current_study_key
        if target_study:
            entries = self._entries_for_study(target_study)
            for jid in parsed_ids:
                existing = entries.get(jid)
                if existing is None:
                    entries[jid] = _TrackedJobEntry(job_id=jid)
                elif (
                    isinstance(existing.last_job, _TrackedJobPlaceholder)
                    and not existing.last_job.non_retryable
                ):
                    existing.last_job = None
                    existing.is_terminal = False
                    existing.warning = None
                    if not isinstance(existing.last_state, JobState):
                        existing.last_state = None
        else:
            for jid in parsed_ids:
                if jid not in self._unassigned_job_ids:
                    self._unassigned_job_ids.append(jid)
            if self.current_study_key is None:
                self._render_unassigned_jobs()

        if refresh and target_study and target_study == self.current_study_key:
            self._sync_timer_for_study(target_study)
            self.schedule_refresh()
        self._notify_batches_changed(target_study)
        return parsed_ids

    def track_job(self, job_id: str, study_key: str | None = None) -> None:
        """Register a known job ID to monitor for the specified or active study.

        Args:
            job_id: Known background job or batch identifier.
            study_key: Optional study key override; defaults to ``current_study_key``.
        """
        self.track_jobs(job_id, study_key=study_key, refresh=True)

    def untrack_job(self, job_id: str, study_key: str | None = None) -> bool:
        """Remove a tracked batch/job ID from the specified or active study.

        Args:
            job_id: Batch or job identifier to stop tracking.
            study_key: Optional study key override; defaults to ``current_study_key``.

        Returns:
            True if a tracked job entry was removed; False otherwise.
        """
        cleaned = job_id.strip()
        if not cleaned:
            return False

        target_study = study_key if study_key is not None else self.current_study_key
        if target_study:
            entries = self._entries_for_study(target_study)
            removed_key = cleaned if cleaned in entries else None
            if removed_key is None:
                for key, entry in entries.items():
                    if _extract_entry_row(entry)[0] == cleaned:
                        removed_key = key
                        break
            if removed_key is None:
                return False
            del entries[removed_key]
            if self._inspected_job_id in {cleaned, removed_key}:
                self._inspected_job_id = None
            if target_study == self.current_study_key:
                self._sync_timer_for_study(target_study)
                if entries:
                    self._render_study_entries(target_study, entries)
                else:
                    self._render_empty_study_jobs(target_study)
            self._notify_batches_changed(target_study)
            return True

        if cleaned in self._unassigned_job_ids:
            self._unassigned_job_ids.remove(cleaned)
            if self._inspected_job_id == cleaned:
                self._inspected_job_id = None
            if self.current_study_key is None:
                self._render_unassigned_jobs()
            return True
        return False

    def _show_validation_warning(self, warning_message: str) -> None:
        """Display an immediate sanitized validation warning without starting background polls."""
        reg = self._active_registry()
        sanitized = _sanitize_text(warning_message, registry=reg)
        logging.getLogger("imednet_tui").warning("Invalid batch ID input: %s", sanitized)
        notice_msg = f"Validation Warning: {sanitized}"
        warn_style = _resolve_job_status_style("warning", self._active_theme_mode())
        self.update(Text.assemble((notice_msg, warn_style)))
        if self.is_mounted:
            with contextlib.suppress(Exception):
                self.query_one("#job_monitor_notice", Static).update(notice_msg)
            if hasattr(self.app, "notify"):
                self.app.notify(sanitized, severity="warning", markup=False)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Validate and stage/register batch IDs submitted from ``#batch_id_input``."""
        if event.input.id != "batch_id_input":
            return
        batch_ids = _normalize_batch_ids(event.value)
        if not batch_ids:
            event.input.value = ""
            with contextlib.suppress(Exception):
                self.query_one("#job_table", JobTable).focus()
            return
        reg = self._active_registry()
        invalid_messages: list[str] = []
        for token in batch_ids:
            try:
                validate_path_segment(token, name="batch_id")
            except PathTraversalValidationError as err:
                invalid_messages.append(_sanitize_text(err, registry=reg))
        if invalid_messages:
            self._show_validation_warning("; ".join(invalid_messages))
            return
        event.input.value = ""
        self.track_jobs(batch_ids, study_key=self.current_study_key, refresh=True)
        with contextlib.suppress(Exception):
            self.query_one("#job_table", JobTable).focus()

    def cancel_batch_input(self) -> None:
        """Clear ``#batch_id_input``, dismiss any validation warning, and focus ``#job_table``."""
        with contextlib.suppress(Exception):
            self.query_one("#batch_id_input", Input).value = ""

        has_validation_warning = self._summary_text.startswith("Validation Warning:")
        if not has_validation_warning and self.is_mounted:
            with contextlib.suppress(Exception):
                notice_text = str(self.query_one("#job_monitor_notice", Static).render())
                has_validation_warning = notice_text.startswith("Validation Warning:")

        if has_validation_warning:
            if self.current_study_key:
                entries = self._study_jobs.get(self.current_study_key, {})
                if entries:
                    self._render_study_entries(self.current_study_key, entries)
                else:
                    self._render_empty_study_jobs(self.current_study_key)
            else:
                self._render_unassigned_jobs()

        with contextlib.suppress(Exception):
            self.query_one("#job_table", JobTable).focus()

    def set_study(self, study_key: str) -> None:
        """Set the active study key, display cached study jobs, and trigger refresh.

        Args:
            study_key: Active study key to track jobs for.
        """
        self.current_study_key = study_key
        entries = self._entries_for_study(study_key)
        self._sync_timer_for_study(study_key)
        if entries and any(
            e.last_job is not None or e.warning is not None for e in entries.values()
        ):
            self._render_study_entries(study_key, entries)
        else:
            loading_msg = "Loading tracked jobs..."
            self._update_ui(
                summary=Text(loading_msg),
                notice_text=loading_msg,
                rows=(),
                preserve_cursor=False,
            )
        self.schedule_refresh()

    async def _fetch_job_status(self, study_key: str, jid: str) -> Any:
        """Retrieve a single job status through the async or sync SPI facade."""
        get_job_fn: Callable[..., Any] = self.sdk.get_job
        if inspect.iscoroutinefunction(get_job_fn):
            return await get_job_fn(study_key, jid)
        return await asyncio.to_thread(get_job_fn, study_key, jid)

    def _apply_job_evaluation(self, entry: _TrackedJobEntry, job: Any) -> None:
        """Evaluate ``job`` monotonically via ``evaluate_job_state`` and update ``entry``."""
        reg = self._active_registry()
        if entry.is_terminal:
            curr_state = getattr(job, "state", None)
            if (
                job is None
                or entry.last_state is None
                or curr_state is None
                or not getattr(job, "is_terminal", False)
                or not is_valid_job_transition(entry.last_state, curr_state)
            ):
                logging.getLogger("imednet_tui").warning(
                    "Ignoring stale response for job %s (state=%s); terminal state %s preserved",
                    entry.job_id,
                    _sanitize_text(repr(curr_state), registry=reg),
                    _sanitize_text(entry.last_state, registry=reg),
                )
            return

        if job is None:
            if entry.last_job is None or isinstance(entry.last_job, _TrackedJobPlaceholder):
                entry.last_job = _TrackedJobPlaceholder(entry.job_id, "UNKNOWN", is_terminal=False)
                entry.warning = None
            else:
                entry.warning = "Poll returned empty job status"
            return

        raw_state = getattr(job, "state", None)
        prev_state: JobState | str | None = (
            entry.last_state if entry.last_state != "NOT_FOUND" else None
        )
        if prev_state is not None and raw_state is None:
            missing_msg = f"Ignoring missing job state update after {_sanitize_text(prev_state, registry=reg)}"
            logging.getLogger("imednet_tui").warning(
                "Invalid job state update for %s: %s",
                entry.job_id,
                missing_msg,
            )
            entry.warning = missing_msg
            return

        try:
            is_done = evaluate_job_state(job, previous_state=prev_state, registry=reg)
        except JobFailedError as err:
            if prev_state is not None and (
                raw_state is None or not is_valid_job_transition(prev_state, raw_state)
            ):
                trans_msg = _sanitize_text(
                    f"Invalid job state transition from {prev_state} to {raw_state}",
                    registry=reg,
                )
                logging.getLogger("imednet_tui").warning(
                    "Invalid job state update for %s: %s", entry.job_id, trans_msg
                )
                entry.warning = trans_msg
                return
            entry.last_job = job
            if raw_state is not None:
                entry.last_state = raw_state
            entry.is_terminal = True
            entry.record_errors = list(err.record_errors) if err.record_errors else None
            entry.warning = _sanitize_text(err, registry=reg)
        except (InvalidJobStateError, InvalidJobTransitionError) as err:
            sanitized_err = _sanitize_text(err, registry=reg)
            logging.getLogger("imednet_tui").warning(
                "Invalid job state update for %s: %s", entry.job_id, sanitized_err
            )
            entry.warning = sanitized_err
        else:
            if (
                prev_state is not None
                and raw_state is not None
                and not is_valid_job_transition(prev_state, raw_state)
            ):
                trans_msg = _sanitize_text(
                    f"Invalid job state transition from {prev_state} to {raw_state}",
                    registry=reg,
                )
                logging.getLogger("imednet_tui").warning(
                    "Invalid job state update for %s: %s", entry.job_id, trans_msg
                )
                entry.warning = trans_msg
                return
            entry.last_job = job
            if raw_state is not None:
                entry.last_state = raw_state
            entry.record_errors = None
            entry.warning = None
            if is_done:
                entry.is_terminal = True

    async def _poll_tracked_entry(
        self,
        study_key: str,
        entry: _TrackedJobEntry,
    ) -> None:
        """Poll status for a single non-terminal tracked job under the concurrency semaphore."""
        if entry.is_terminal:
            return
        reg = self._active_registry(study_key)
        async with self.semaphore:
            if entry.is_terminal:
                return
            try:
                job = await self._fetch_job_status(study_key, entry.job_id)
            except Exception as err:
                sanitized_err = _sanitize_text(err, registry=reg)
                if entry.is_terminal:
                    logging.getLogger("imednet_tui").warning(
                        "Ignoring transient error for terminal job %s: %s",
                        entry.job_id,
                        sanitized_err,
                    )
                    return
                if isinstance(err, PathTraversalValidationError):
                    logging.getLogger("imednet_tui").warning(
                        "Invalid batch ID segment for %s: %s",
                        _sanitize_text(entry.job_id, registry=reg),
                        sanitized_err,
                    )
                    entry.last_job = _TrackedJobPlaceholder(
                        entry.job_id,
                        "INVALID",
                        is_terminal=True,
                        non_retryable=True,
                    )
                    entry.last_state = "INVALID"
                    entry.is_terminal = True
                    entry.warning = sanitized_err
                    return
                if isinstance(err, NotFoundError):
                    not_found_msg = (
                        sanitized_err
                        if sanitized_err.strip()
                        else (
                            f"Batch '{_sanitize_text(entry.job_id, registry=reg)}' was not found "
                            f"in study '{_sanitize_text(study_key, registry=reg)}'."
                        )
                    )
                    logging.getLogger("imednet_tui").warning(
                        "Job %s not found: %s",
                        entry.job_id,
                        not_found_msg,
                    )
                    entry.last_job = _TrackedJobPlaceholder(
                        entry.job_id, "NOT_FOUND", is_terminal=True
                    )
                    entry.last_state = "NOT_FOUND"
                    entry.is_terminal = True
                    entry.warning = not_found_msg
                    return
                if (
                    isinstance(err, (InvalidJobStateError, InvalidJobTransitionError))
                    or err.__class__.__name__ == "ValidationError"
                    or "Invalid job state" in str(err)
                ):
                    logging.getLogger("imednet_tui").warning(
                        "Invalid job state update for %s: %s", entry.job_id, sanitized_err
                    )
                    entry.warning = sanitized_err
                    return
                logging.getLogger("imednet_tui").warning(
                    "Failed to poll job %s: %s", entry.job_id, sanitized_err
                )
                entry.is_terminal = False
                if entry.last_job is None or isinstance(entry.last_job, _TrackedJobPlaceholder):
                    entry.last_job = _TrackedJobPlaceholder(
                        entry.job_id, "POLL_ERROR", is_terminal=False
                    )
                poll_detail = (
                    sanitized_err.strip()
                    if sanitized_err.strip()
                    else "Transient poll error; polling will retry."
                )
                entry.warning = f"Poll error: {poll_detail}"
                return

            self._apply_job_evaluation(entry, job)

    @staticmethod
    def _format_entry_line(
        entry: _TrackedJobEntry,
        *,
        registry: SensitivityRegistry | None = None,
        theme_mode: str = "dark",
    ) -> Text:
        """Format a single tracked job entry into a styled Rich ``Text`` line."""
        warn_style = _resolve_job_status_style("warning", theme_mode)
        job = entry.last_job
        if job is None:
            if entry.warning:
                return Text.assemble(
                    ("WARNING", warn_style),
                    f" - Job ({entry.job_id}) (Warning: {_sanitize_text(entry.warning, registry=registry)})",
                )
            return Text.assemble(("ACTIVE", warn_style), f" - Job ({entry.job_id})")

        batch_id, state_str, progress_str, total_str, failed_str, created_str = _extract_entry_row(
            entry
        )
        raw_type = getattr(job, "job_type", None)
        type_label = raw_type.strip() if isinstance(raw_type, str) and raw_type.strip() else "Job"
        color = _resolve_entry_state_color(entry, state_str, theme_mode=theme_mode)

        label = f"{type_label} ({batch_id})" if batch_id != "-" else type_label
        metrics_suffix = (
            ""
            if isinstance(job, _TrackedJobPlaceholder)
            else f" [{progress_str}, total={total_str}, failed={failed_str}]"
        )
        created_suffix = f" ({created_str})" if created_str != "-" else ""
        parts: list[str | tuple[str, str]] = [
            (state_str, color),
            f" - {label}{metrics_suffix}{created_suffix}",
        ]
        if entry.warning:
            parts.extend(
                [
                    " ",
                    (f"(Warning: {_sanitize_text(entry.warning, registry=registry)})", warn_style),
                ]
            )
        return Text.assemble(*parts)

    def _render_study_entries(
        self,
        study_key: str,
        entries: dict[str, _TrackedJobEntry],
    ) -> None:
        """Render styled summary, notice banner, and table rows for ``entries``."""
        reg = self._active_registry(study_key)
        theme_mode = self._active_theme_mode()
        entry_list = list(entries.values())
        rows: list[tuple[Text, Text, Text, Text, Text, Text]] = []
        summary_parts: list[str | Text | tuple[str, str]] = [
            (f"Active & Recent Jobs ({len(entry_list)})", "bold")
        ]
        active_count = 0
        warnings: list[str] = []
        for entry in entry_list:
            batch_id, state_str, progress_str, total_str, failed_str, created_str = (
                _extract_entry_row(entry)
            )
            state_color = _resolve_entry_state_color(entry, state_str, theme_mode=theme_mode)
            rows.append(
                (
                    Text(batch_id),
                    Text(state_str, style=state_color),
                    Text(progress_str),
                    Text(total_str),
                    Text(failed_str),
                    Text(created_str),
                )
            )
            summary_parts.extend(
                ["\n", self._format_entry_line(entry, registry=reg, theme_mode=theme_mode)]
            )
            if not entry.is_terminal:
                active_count += 1
            if entry.warning:
                warnings.append(f"{entry.job_id}: {_sanitize_text(entry.warning, registry=reg)}")

        same_study = self._rendered_study_key == study_key
        self._rendered_study_key = study_key
        polling_note = f"{active_count} active" if active_count else "polling paused (all terminal)"
        notice_text = f"Active & Recent Jobs ({len(rows)}) — {polling_note}"
        if study_key in self._missing_studies:
            safe_study = _sanitize_text(study_key, registry=reg)
            notice_text = f"Study '{safe_study}' not found (missing) | {notice_text}"
        if warnings:
            notice_text = f"{notice_text} | Warning: {'; '.join(warnings)}"
        self._update_ui(
            summary=Text.assemble(*summary_parts),
            notice_text=notice_text,
            rows=rows,
            preserve_cursor=same_study,
        )

    async def refresh_jobs(self, *, retry_placeholders: bool = False) -> None:
        """Poll active jobs and update the job table and summary for the active study.

        Args:
            retry_placeholders: When True, re-poll cached placeholder entries (such as
                ``NOT_FOUND``) during manual user-initiated refreshes.
        """
        study_key = self.current_study_key
        profile_id = self.current_profile_id
        if not study_key:
            self._render_unassigned_jobs()
            return

        try:
            entries = self._entries_for_study(study_key)
            if not entries:
                if self.current_profile_id != profile_id or self.current_study_key != study_key:
                    return
                self._render_empty_study_jobs(study_key)
                return

            if retry_placeholders:
                for entry in entries.values():
                    if (
                        isinstance(entry.last_job, _TrackedJobPlaceholder)
                        and not entry.last_job.non_retryable
                    ):
                        entry.is_terminal = False
                        entry.warning = None
                        if not isinstance(entry.last_state, JobState):
                            entry.last_state = None

            active_entries = [entry for entry in entries.values() if not entry.is_terminal]
            if active_entries:
                await asyncio.gather(
                    *(self._poll_tracked_entry(study_key, entry) for entry in active_entries)
                )

            if self.current_profile_id != profile_id or self.current_study_key != study_key:
                return

            current_entries = self._entries_for_study(study_key)
            if not current_entries:
                self._render_empty_study_jobs(study_key)
                return

            if any(not entry.is_terminal for entry in current_entries.values()):
                self._resume_timer()
            else:
                self._pause_timer()

            self._render_study_entries(study_key, current_entries)
        except Exception as e:
            reg = self._active_registry(study_key)
            sanitized_err = _sanitize_text(e, registry=reg)
            logging.getLogger("imednet_tui").error(
                "Error fetching Jobs for Study '%s': %s",
                _sanitize_text(study_key, registry=reg),
                sanitized_err,
            )
            if self.current_study_key == study_key or not self.is_mounted:
                err_msg = f"Error fetching jobs: {sanitized_err} — Press 'r' to retry"
                err_style = _resolve_job_status_style("error", self._active_theme_mode())
                self._update_ui(
                    summary=Text.assemble((err_msg, err_style)),
                    notice_text=err_msg,
                    rows=(),
                    preserve_cursor=False,
                )


class LogViewer(Log):
    """Log viewer widget for auditing actions and SDK events."""

    DEFAULT_CSS = """
    LogViewer {
        height: 1fr;
        background: $surface;
        border: solid $primary;
    }
    """

    def __init__(
        self,
        *,
        registry_resolver: Callable[[], SensitivityRegistry | None] | None = None,
        max_buffer_lines: int = DEFAULT_LOG_BUFFER_SIZE,
        **kwargs: Any,
    ) -> None:
        """Initialize the LogViewer widget.

        Args:
            registry_resolver: Optional callable resolving the active study registry.
            max_buffer_lines: Maximum sanitized log entries retained for search.
            **kwargs: Additional widget arguments.
        """
        super().__init__(**kwargs)
        self.border_title = "Logs"
        self._registry_resolver = registry_resolver
        self._log_buffer: deque[tuple[int, str, str]] = deque(maxlen=max(1, int(max_buffer_lines)))

    @property
    def log_buffer(self) -> tuple[tuple[int, str, str], ...]:
        """Return an immutable snapshot of buffered ``(line_index, level, text)`` entries."""
        return tuple(self._log_buffer)

    def searchable_logs(self) -> list[tuple[int, str, str]]:
        """Return buffered sanitized log entries for command palette search."""
        return list(self._log_buffer)

    @staticmethod
    def _extract_log_level(line: str) -> str:
        """Extract normalized severity level from a sanitized log line."""
        match = _LOG_LEVEL_RE.search(line)
        if match is not None:
            level = match.group(1)
            return "WARNING" if level == "WARN" else level
        return "INFO"

    def _record_sanitized_text(self, sanitized: str, *, start_line: int) -> None:
        """Append already-sanitized log line(s) to the bounded search ring buffer."""
        if not sanitized:
            return
        for offset, line in enumerate(sanitized.splitlines()):
            if line:
                self._log_buffer.append((start_line + offset, self._extract_log_level(line), line))

    def write_sanitized_line(self, line: str, *, scroll_end: bool | None = None) -> Self:
        """Buffer and write an already-sanitized log line without double-sanitizing."""
        start_line = self.line_count
        self._record_sanitized_text(line, start_line=start_line)
        return Log.write_lines(self, [line], scroll_end=scroll_end)

    def active_registry(self) -> SensitivityRegistry | None:
        """Resolve active study ``SensitivityRegistry`` when attached to a dashboard."""
        if self._registry_resolver is not None:
            return self._registry_resolver()
        with contextlib.suppress(Exception):
            screen_obj: Any = self.screen
            if isinstance(screen_obj, DashboardScreen):
                return screen_obj.active_phi_registry()
        return None

    def write(self, data: str, scroll_end: bool | None = None) -> Self:
        """Sanitize and write raw text to the log widget."""
        sanitized = _sanitize_text(data, registry=self.active_registry()) if data else data
        if sanitized:
            self._record_sanitized_text(sanitized, start_line=self.line_count)
        return super().write(sanitized, scroll_end=scroll_end)

    def write_lines(self, lines: Iterable[str], scroll_end: bool | None = None) -> Self:
        """Sanitize and write an iterable of lines to the log widget."""
        raw_list = list(lines)
        if not raw_list:
            return super().write_lines(raw_list, scroll_end=scroll_end)
        combined = "\n".join(str(line) for line in raw_list)
        sanitized = _sanitize_text(combined, registry=self.active_registry())
        self._record_sanitized_text(sanitized, start_line=self.line_count)
        return super().write_lines([sanitized], scroll_end=scroll_end)


class DashboardScreen(Screen[None]):
    """Main interactive study exploration dashboard."""

    CSS = """
    DashboardScreen {
        layout: vertical;
    }

    #dashboard-grid {
        layout: grid;
        grid-size: 3 2;
        grid-columns: 38 3fr 8fr;
        grid-rows: 1fr 1fr;
        height: 1fr;
    }

    SubjectTable {
        height: 1fr;
    }

    #studies-box,
    #sites-box,
    #subjects-box {
        border: solid $primary;
        overflow-y: auto;
    }

    #studies-box:focus-within,
    #sites-box:focus-within,
    #subjects-box:focus-within {
        border: heavy $accent;
    }

    #sites-box.filter-active,
    #subjects-box.filter-active {
        border-title-style: bold;
    }

    #bottom-pane {
        column-span: 3;
        height: 100%;
        border-top: solid $primary;
    }

    #bottom-pane > ContentSwitcher {
        height: 1fr;
    }

    #bottom-pane TabPane {
        height: 1fr;
        padding: 0;
    }

    #bottom-pane JobMonitor,
    #bottom-pane LogViewer {
        height: 1fr;
    }

    DashboardScreen.compact #dashboard-grid {
        grid-size: 2 3;
        grid-columns: 1fr 1fr;
        grid-rows: 1fr 1fr 2fr;
    }

    DashboardScreen.compact #subjects-box {
        column-span: 2;
    }

    DashboardScreen.compact #bottom-pane {
        column-span: 2;
    }

    DashboardScreen.compact JobMonitor #job_split_pane {
        layout: vertical;
    }

    DashboardScreen.compact JobMonitor #job_table {
        min-height: 3;
    }

    DashboardScreen.compact JobMonitor #job_detail_panel {
        border-left: none;
        border-top: solid $primary;
    }

    DashboardScreen.compact JobMonitor #job_detail_panel:focus {
        border-left: none;
        border-top: double $accent;
    }

    #truncation-notice {
        display: none;
        height: 1;
        max-height: 1;
        overflow: hidden;
        text-overflow: ellipsis;
        text-wrap: nowrap;
        padding: 0 1;
        background: $warning 20%;
        color: $text;
    }

    #truncation-notice.visible {
        display: block;
    }

    .pane-placeholder {
        display: none;
        height: auto;
        padding: 0 1;
        color: $text-muted;
    }

    .pane-placeholder.visible {
        display: block;
    }

    .pane-placeholder.error {
        height: auto;
        overflow-y: auto;
        background: $error 20%;
        color: $text;
        text-style: bold;
    }

    #sites-box ListItem.active-site-filter {
        text-style: bold;
    }

    /* High contrast mode styles */
    DashboardScreen.high-contrast {
        background: #000000;
        color: #FFFFFF;
    }

    DashboardScreen.high-contrast .pane-placeholder {
        background: #000000;
        color: #FFFFFF;
    }

    DashboardScreen.high-contrast .pane-placeholder.error {
        background: #FFFFFF;
        color: #000000;
        text-style: bold;
    }

    DashboardScreen.high-contrast #sites-box ListItem.active-site-filter {
        background: #000000;
        color: #FFFFFF;
        text-style: bold underline;
    }

    DashboardScreen.high-contrast #sites-box ListItem.active-site-filter:focus,
    DashboardScreen.high-contrast #sites-box ListView > ListItem.active-site-filter.-highlight,
    DashboardScreen.high-contrast #sites-box ListView:focus > ListItem.active-site-filter.-highlight {
        background: #FFFFFF;
        color: #000000;
        text-style: bold underline;
    }

    DashboardScreen.high-contrast #truncation-notice {
        height: 1;
        max-height: 1;
        background: #FFFFFF;
        color: #000000;
        border: none;
    }

    DashboardScreen.high-contrast #studies-box,
    DashboardScreen.high-contrast #sites-box,
    DashboardScreen.high-contrast #subjects-box {
        border: heavy white;
        background: black;
        color: white;
    }

    DashboardScreen.high-contrast #studies-box:focus-within,
    DashboardScreen.high-contrast #sites-box:focus-within,
    DashboardScreen.high-contrast #subjects-box:focus-within {
        border: double white;
    }

    DashboardScreen.high-contrast.compact JobMonitor #job_detail_panel {
        border-left: none;
        border-top: heavy white;
    }

    DashboardScreen.high-contrast.compact JobMonitor #job_detail_panel:focus {
        border-left: none;
        border-top: double white;
    }

    DashboardScreen.high-contrast #bottom-pane {
        border-top: heavy white;
        background: black;
        color: white;
    }

    DashboardScreen.high-contrast #sites-box.filter-active,
    DashboardScreen.high-contrast #subjects-box.filter-active {
        border-title-background: #FFFFFF;
        border-title-color: #000000;
        border-title-style: bold;
    }

    DashboardScreen.high-contrast ListView {
        background: #000000;
        color: #FFFFFF;
    }

    DashboardScreen.high-contrast ListView:focus {
        background-tint: #000000 0%;
    }

    DashboardScreen.high-contrast ListItem {
        color: #FFFFFF;
        background: #000000;
    }

    DashboardScreen.high-contrast ListView > ListItem.-highlight,
    DashboardScreen.high-contrast ListView:focus > ListItem.-highlight,
    DashboardScreen.high-contrast ListItem.--highlight {
        background: #FFFFFF;
        color: #000000;
        text-style: bold;
    }

    DashboardScreen.high-contrast ListView:focus > ListItem.-highlight {
        text-style: bold underline;
    }

    DashboardScreen.high-contrast DataTable {
        color: #FFFFFF;
        background: #000000;
        background-tint: #000000 0%;
    }

    DashboardScreen.high-contrast DataTable > .datatable--header {
        background: #000000;
        color: #FFFFFF;
        text-style: bold;
    }

    DashboardScreen.high-contrast DataTable > .datatable--cursor {
        background: #FFFFFF;
        color: #000000;
    }

    DashboardScreen.high-contrast JobMonitor {
        border: none;
        background: #000000;
        color: #FFFFFF;
    }

    DashboardScreen.high-contrast LogViewer,
    DashboardScreen.high-contrast LogViewer:focus {
        border: heavy white;
        background: #000000;
        color: #FFFFFF;
        text-opacity: 100%;
        background-tint: #000000 0%;
    }

    DashboardScreen.high-contrast JobMonitor #batch_id_input {
        background: #000000;
        color: #FFFFFF;
    }

    DashboardScreen.high-contrast JobMonitor #batch_id_input:focus {
        background: #000000;
        color: #FFFFFF;
        text-style: bold underline;
    }

    DashboardScreen.high-contrast Input > .input--placeholder {
        color: #FFFFFF;
        background: #000000;
    }

    DashboardScreen.high-contrast Input > .input--cursor {
        background: #FFFFFF;
        color: #000000;
    }

    DashboardScreen.high-contrast JobMonitor #job_monitor_notice {
        background: #000000;
        color: #FFFFFF;
    }

    DashboardScreen.high-contrast JobMonitor #job_detail_panel,
    DashboardScreen.high-contrast JobMonitor #job_detail_panel:focus,
    DashboardScreen.high-contrast JobMonitor #job_detail_panel > #job_detail_body {
        background: #000000;
        color: #FFFFFF;
    }

    DashboardScreen.high-contrast JobMonitor #job_detail_panel {
        border-left: heavy white;
    }

    DashboardScreen.high-contrast JobMonitor #job_detail_panel:focus {
        border-left: double white;
    }

    DashboardScreen.high-contrast Tabs,
    DashboardScreen.high-contrast ContentTabs {
        background: #000000;
        color: #FFFFFF;
    }

    DashboardScreen.high-contrast Tab,
    DashboardScreen.high-contrast ContentTab {
        background: #000000;
        color: #FFFFFF;
    }

    DashboardScreen.high-contrast ContentTabs ContentTab.-active,
    DashboardScreen.high-contrast ContentTabs:focus ContentTab.-active,
    DashboardScreen.high-contrast Tabs Tab.-active,
    DashboardScreen.high-contrast Tabs:focus Tab.-active {
        background: #FFFFFF;
        color: #000000;
        text-style: bold;
    }

    DashboardScreen.high-contrast Underline,
    DashboardScreen.high-contrast Underline > .underline--bar,
    DashboardScreen.high-contrast Tabs:focus .underline--bar,
    DashboardScreen.high-contrast ContentTabs:focus Underline > .underline--bar,
    DashboardScreen.high-contrast TabUnderline {
        background: #000000;
        color: #FFFFFF;
    }

    DashboardScreen.high-contrast Header,
    DashboardScreen.high-contrast HeaderTitle,
    DashboardScreen.high-contrast HeaderIcon {
        background: #000000;
        color: #FFFFFF;
        text-style: bold;
    }

    DashboardScreen.high-contrast Footer,
    DashboardScreen.high-contrast FooterKey,
    DashboardScreen.high-contrast FooterLabel {
        background: #000000;
        color: #FFFFFF;
    }

    DashboardScreen.high-contrast FooterKey .footer-key--key {
        background: #FFFFFF;
        color: #000000;
        text-style: bold;
    }

    DashboardScreen.high-contrast FooterKey .footer-key--description {
        background: #000000;
        color: #FFFFFF;
    }

    DashboardScreen.high-contrast FooterKey.-command-palette {
        border-left: vkey #FFFFFF;
    }
    """

    def __init__(
        self,
        sdk: ImednetFacade | AsyncImednetFacade,
        *,
        initial_study_key: str | None = None,
        initial_batch_ids: Sequence[str] | None = None,
        mask_phi: bool = True,
        profile_id: str = DEFAULT_PROFILE_NAME,
        **kwargs: Any,
    ) -> None:
        """Initialize the DashboardScreen.

        Args:
            sdk: Active iMednet SDK facade instance.
            initial_study_key: Optional initial study key to select upon mount.
            initial_batch_ids: Optional initial batch IDs to register upon mount.
            mask_phi: When True, mask default and Study-configured PHI values across panes.
            profile_id: Active profile identifier for JobMonitor partitioning.
            **kwargs: Additional screen arguments.
        """
        super().__init__(**kwargs)
        self.sdk = sdk
        self.mask_phi = bool(mask_phi)
        self.current_profile_id: str = (
            profile_id or DEFAULT_PROFILE_NAME
        ).strip() or DEFAULT_PROFILE_NAME
        self._phi_cache = _StudyPhiRegistryCache(sdk)
        self.log_viewer = LogViewer(registry_resolver=self.active_phi_registry)
        self.initial_study_key = (
            initial_study_key.strip() if initial_study_key and initial_study_key.strip() else None
        )
        self.initial_batch_ids = _normalize_batch_ids(initial_batch_ids)
        self._pending_batch_ids = [] if self.initial_study_key else list(self.initial_batch_ids)
        self.selected_study_key: str | None = None
        self.selected_site_id: str | None = None
        self.selected_site_display_id: str | None = None
        self.selected_site_name: str | None = None
        self._log_handler: TextualLogHandler | None = None
        self._previous_logger_settings: dict[str, tuple[int, bool]] = {}
        self._app_thread_id: int | None = None
        self.search_coordinator = ServerSearchCoordinator()
        self.pending_search_scope: SearchScope | None = None

    def _is_app_thread(self) -> bool:
        """Return True when executing on the Textual application thread."""
        app_thread_id = self._app_thread_id
        if app_thread_id is None:
            with contextlib.suppress(Exception):
                candidate_tid = getattr(self.app, "_thread_id", None)
                if isinstance(candidate_tid, int):
                    app_thread_id = candidate_tid
        if app_thread_id is None:
            return True
        return threading.get_ident() == app_thread_id

    def active_phi_registry(self, study_key: str | None = None) -> SensitivityRegistry:
        """Resolve the isolated ``SensitivityRegistry`` for ``study_key`` or the active study."""
        if not self.mask_phi:
            return resolve_cli_sensitivity_registry(mask_phi=False)
        target_study_key = study_key if study_key is not None else self.selected_study_key
        if not target_study_key and self._is_app_thread():
            with contextlib.suppress(Exception):
                target_study_key = self.query_one(JobMonitor).current_study_key
        if not target_study_key:
            target_study_key = self.initial_study_key
        return self._phi_cache.registry_for(target_study_key)

    def invalidate_phi_cache(self) -> None:
        """Clear cached per-study ``phi_fields`` registries on explicit refresh."""
        self._phi_cache.clear()

    def cancel_active_workers(self) -> None:
        """Cancel all in-flight dashboard data, search, and job refresh workers."""
        self.search_coordinator.cancel_pending()
        for group in ("load-all", "load-studies", "load-sites", "load-subjects", "refresh-jobs"):
            with contextlib.suppress(Exception):
                self.workers.cancel_group(self, group)
            with contextlib.suppress(Exception):
                self.app.workers.cancel_group(self, group)

    def rebind_sdk(
        self,
        sdk: ImednetFacade | AsyncImednetFacade,
        *,
        profile_id: str | None = None,
        study_key: str | None = None,
        batch_ids: Sequence[str] | None = None,
        preserve_state: bool = False,
    ) -> None:
        """Cancel in-flight workers, clear PHI cache, and swap ``sdk`` across all panes."""
        self.cancel_active_workers()
        self.sdk = sdk
        self._phi_cache.rebind_sdk(sdk)

        target_profile = (
            (profile_id.strip() or DEFAULT_PROFILE_NAME)
            if profile_id is not None
            else self.current_profile_id
        )
        self.current_profile_id = target_profile

        study_list = self.query_one(StudyList)
        site_list = self.query_one(SiteList)
        subject_table = self.query_one(SubjectTable)
        job_monitor = self.query_one(JobMonitor)

        if preserve_state:
            study_list.rebind_sdk(sdk, reset_data=False)
            site_list.rebind_sdk(sdk, reset_data=False)
            subject_table.rebind_sdk(sdk, reset_data=False)
            job_monitor.rebind_sdk(sdk, profile_id=target_profile, preserve_state=True)
            self.run_worker(
                study_list.load_studies(load_all=True)
                if study_list.load_all_active
                else study_list.load_studies(),
                exclusive=True,
                group="load-studies",
            )
            active_study = (
                self.selected_study_key
                or site_list.current_study_key
                or job_monitor.current_study_key
            )
            if active_study:
                self.run_worker(
                    site_list.load_sites(active_study, load_all=True)
                    if site_list.load_all_active
                    else site_list.load_sites(active_study),
                    exclusive=True,
                    group="load-sites",
                )
                self.run_worker(
                    subject_table.load_subjects(active_study, self.selected_site_id, load_all=True)
                    if subject_table.load_all_active
                    else subject_table.load_subjects(active_study, self.selected_site_id),
                    exclusive=True,
                    group="load-subjects",
                )
            return

        cleaned_study = study_key.strip() if study_key and study_key.strip() else None
        normalized_batches = _normalize_batch_ids(batch_ids)

        self.selected_study_key = None
        self.selected_site_id = None
        self.selected_site_display_id = None
        self.selected_site_name = None
        self.initial_study_key = cleaned_study
        self.initial_batch_ids = normalized_batches
        self._pending_batch_ids = [] if cleaned_study else list(normalized_batches)

        study_list.rebind_sdk(sdk, preferred_study_key=cleaned_study, reset_data=True)
        site_list.rebind_sdk(sdk, reset_data=True)
        subject_table.rebind_sdk(sdk, reset_data=True)
        job_monitor.rebind_sdk(sdk, profile_id=target_profile, preserve_state=False)

        self.sync_container_chrome()
        self.refresh_truncation_notice()

        self.run_worker(
            study_list.load_studies(),
            exclusive=True,
            group="load-studies",
        )
        if cleaned_study:
            if normalized_batches:
                job_monitor.track_jobs(
                    normalized_batches,
                    study_key=cleaned_study,
                    refresh=False,
                )
            self._activate_study(cleaned_study, cleaned_study)
        elif self._pending_batch_ids:
            job_monitor.track_jobs(
                self._pending_batch_ids,
                study_key=None,
                refresh=False,
            )
            self._pending_batch_ids.clear()

    def compose(self) -> ComposeResult:
        """Compose children widgets for the dashboard screen.

        Yields:
            Header, status banner, containers, grid panels, tab panes, and footer.
        """
        yield Header()
        yield Static("", id="truncation-notice", markup=False)
        studies_box = Container(
            Static("", id="studies-placeholder", classes="pane-placeholder", markup=False),
            StudyList(
                self.sdk,
                preferred_study_key=self.initial_study_key,
                phi_cache=self._phi_cache,
                mask_phi=self.mask_phi,
                id="study_list",
            ),
            id="studies-box",
        )
        studies_box.border_title = "Studies"
        sites_box = Container(
            Static(
                "Press Enter or Space on a Study to load Sites and Subjects",
                id="sites-placeholder",
                classes="pane-placeholder visible",
                markup=False,
            ),
            SiteList(
                self.sdk,
                phi_cache=self._phi_cache,
                mask_phi=self.mask_phi,
                id="site_list",
            ),
            id="sites-box",
        )
        sites_box.border_title = "Sites"
        subjects_box = Container(
            Static(
                "Press Enter or Space on a Study to load Sites and Subjects",
                id="subjects-placeholder",
                classes="pane-placeholder visible",
                markup=False,
            ),
            SubjectTable(
                self.sdk,
                phi_cache=self._phi_cache,
                mask_phi=self.mask_phi,
                id="subject_table",
            ),
            id="subjects-box",
        )
        subjects_box.border_title = "Subjects"

        with Container(id="dashboard-grid"):
            yield studies_box
            yield sites_box
            yield subjects_box

            with TabbedContent(id="bottom-pane"):
                with TabPane("Jobs", id="jobs-tab"):
                    yield JobMonitor(
                        self.sdk,
                        phi_cache=self._phi_cache,
                        mask_phi=self.mask_phi,
                        profile_id=self.current_profile_id,
                        id="job_monitor",
                    )
                with TabPane("Logs", id="logs-tab"):
                    yield self.log_viewer
        yield Footer(compact=True)

    def sync_pane_placeholder(self, widget: Any) -> None:
        """Render explicit unselected, loading, empty, or error placeholder text for a pane."""
        studies_empty = False
        if isinstance(widget, (SiteList, SubjectTable)) and self.selected_study_key is None:
            with contextlib.suppress(Exception):
                studies_empty = (
                    getattr(self.query_one(StudyList), "pane_state", "unselected") == "empty"
                )

        if isinstance(widget, StudyList):
            placeholder_id = "#studies-placeholder"
            entity_label = "Studies"
            unselected_text = "No Study selected."
            empty_text = "No Studies found."
        elif isinstance(widget, SiteList):
            placeholder_id = "#sites-placeholder"
            entity_label = "Sites"
            unselected_text = (
                "No Studies available."
                if studies_empty
                else "Press Enter or Space on a Study to load Sites and Subjects"
            )
            empty_text = "No Sites found for this Study."
        elif isinstance(widget, SubjectTable):
            placeholder_id = "#subjects-placeholder"
            entity_label = "Subjects"
            unselected_text = (
                "No Studies available."
                if studies_empty
                else "Press Enter or Space on a Study to load Sites and Subjects"
            )
            empty_text = (
                "No Subjects found matching the Site filter."
                if widget.current_site_id is not None
                else "No Subjects found matching the criteria."
            )
        else:
            return

        with contextlib.suppress(Exception):
            placeholder = self.query_one(placeholder_id, Static)
            state = getattr(widget, "pane_state", "unselected")
            if state == "ready":
                placeholder.update("")
                placeholder.remove_class("visible")
                placeholder.remove_class("error")
            elif state == "error":
                placeholder.update(
                    getattr(widget, "error_message", "")
                    or f"Error loading {entity_label} — Press 'r' to retry"
                )
                placeholder.add_class("visible")
                placeholder.add_class("error")
            elif state == "loading":
                placeholder.update(f"Loading {entity_label}...")
                placeholder.add_class("visible")
                placeholder.remove_class("error")
            elif state == "empty":
                placeholder.update(empty_text)
                placeholder.add_class("visible")
                placeholder.remove_class("error")
            else:
                placeholder.update(unselected_text)
                placeholder.add_class("visible")
                placeholder.remove_class("error")

        if isinstance(widget, StudyList) and self.selected_study_key is None:
            for dependent_cls in (SiteList, SubjectTable):
                with contextlib.suppress(Exception):
                    dependent = self.query_one(dependent_cls)
                    if getattr(dependent, "pane_state", "unselected") == "unselected":
                        self.sync_pane_placeholder(dependent)

    def _format_display_site_id(
        self,
        site_id: str | None,
        *,
        display_site_id: str | None = None,
        registry: SensitivityRegistry | None = None,
    ) -> str | None:
        """Format ``site_id`` for chrome and logs, honoring PHI masking and secret redaction."""
        if site_id is None:
            return None
        reg = registry if registry is not None else self.active_phi_registry()
        if self.mask_phi and not reg.is_exempt("site_id") and reg.is_sensitive("site_id"):
            return "***MASKED***"
        candidate = (
            display_site_id
            if display_site_id is not None and display_site_id != "***MASKED***"
            else site_id
        )
        return _sanitize_text(candidate, registry=reg)

    def sync_container_chrome(self) -> None:
        """Coordinate container ``border_title`` filter badges and ``border_subtitle`` notices."""
        reg = self.active_phi_registry()
        safe_site_id = self._format_display_site_id(
            self.selected_site_id,
            display_site_id=self.selected_site_display_id,
            registry=reg,
        )
        safe_site_name = (
            _sanitize_text(self.selected_site_name, registry=reg)
            if self.selected_site_name
            else None
        )

        with contextlib.suppress(Exception):
            study_list = self.query_one(StudyList)
            studies_box = self.query_one("#studies-box", Container)
            studies_box.border_title = "Studies"
            studies_box.border_subtitle = (
                f"First {study_list.item_count} shown (press 'a' for all)"
                if study_list.truncated
                else ""
            )

        with contextlib.suppress(Exception):
            site_list = self.query_one(SiteList)
            sites_box = self.query_one("#sites-box", Container)
            if safe_site_id is not None:
                sites_box.border_title = f"Sites [*{safe_site_id}]"
                sites_box.add_class("filter-active")
                subtitle_parts = ["Press Esc to clear filter"]
                if site_list.truncated:
                    subtitle_parts.append(f"First {site_list.item_count} shown (press 'a' for all)")
                sites_box.border_subtitle = " | ".join(subtitle_parts)
            else:
                sites_box.border_title = "Sites"
                sites_box.remove_class("filter-active")
                sites_box.border_subtitle = (
                    f"First {site_list.item_count} shown (press 'a' for all)"
                    if site_list.truncated
                    else ""
                )

        with contextlib.suppress(Exception):
            subject_table = self.query_one(SubjectTable)
            subjects_box = self.query_one("#subjects-box", Container)
            if safe_site_id is not None:
                site_badge = (
                    f"{safe_site_name} ({safe_site_id})"
                    if safe_site_name and safe_site_name != safe_site_id
                    else safe_site_id
                )
                subjects_box.border_title = f"Subjects [Site: {site_badge}]"
                subjects_box.add_class("filter-active")
                subtitle_parts = [f"Site filter: {safe_site_id} (Esc to clear)"]
                if subject_table.truncated:
                    subtitle_parts.append(
                        f"First {subject_table.item_count} shown (press 'a' for all)"
                    )
                subjects_box.border_subtitle = " | ".join(subtitle_parts)
            else:
                subjects_box.border_title = "Subjects"
                subjects_box.remove_class("filter-active")
                subjects_box.border_subtitle = (
                    f"First {subject_table.item_count} shown (press 'a' for all)"
                    if subject_table.truncated
                    else ""
                )

        with contextlib.suppress(Exception):
            self.app.refresh_bindings()

    def sync_study_missing_state(self, study_key: str, *, detail: str = "") -> None:
        """Synchronize missing-Study state in ``JobMonitor`` based on Study fetch outcomes."""
        with contextlib.suppress(Exception):
            site_list = self.query_one(SiteList)
            subject_table = self.query_one(SubjectTable)
            job_monitor = self.query_one(JobMonitor)
            site_missing = site_list.current_study_key == study_key and site_list.study_not_found
            subject_missing = (
                subject_table.current_study_key == study_key and subject_table.study_not_found
            )
            if site_missing or subject_missing:
                job_monitor.mark_study_missing(study_key, detail=detail)
            else:
                job_monitor.clear_study_missing(study_key)

    def _activate_study(self, study_key: str, study_name: str) -> None:
        """Activate ``study_key`` across sites, subjects, and job monitor panes."""
        with contextlib.suppress(Exception):
            self.workers.cancel_group(self, "load-all")
        self.selected_study_key = study_key
        self.selected_site_id = None
        self.selected_site_display_id = None
        self.selected_site_name = None
        self.log_viewer.write_line(f"Selected Study: {study_name} ({study_key})")
        with contextlib.suppress(Exception):
            self.query_one(StudyList).sync_selected_study(study_key)
        site_list = self.query_one(SiteList)
        site_list.load_all_active = False
        site_list.set_active_site(None)
        self.sync_container_chrome()
        self.run_worker(site_list.load_sites(study_key), exclusive=True, group="load-sites")

        subject_table = self.query_one(SubjectTable)
        subject_table.load_all_active = False
        self.run_worker(
            subject_table.load_subjects(study_key),
            exclusive=True,
            group="load-subjects",
        )

        job_monitor = self.query_one(JobMonitor)
        if self._pending_batch_ids:
            job_monitor.track_jobs(
                self._pending_batch_ids,
                study_key=study_key,
                refresh=False,
            )
            self._pending_batch_ids.clear()
        job_monitor.set_study(study_key)
        with contextlib.suppress(Exception):
            handler = getattr(self.app, "_on_active_study_changed", None)
            if callable(handler):
                handler(study_key)

    def _sync_compact_layout(self, width: int) -> None:
        """Toggle compact 2-column grid layout when terminal width drops below 120."""
        self.set_class(width < 120, "compact")

    def on_resize(self, event: Resize) -> None:
        """Reflow dashboard grid responsively when terminal dimensions change.

        Args:
            event: Textual resize event carrying updated viewport dimensions.
        """
        self._sync_compact_layout(event.size.width)
        with contextlib.suppress(Exception):
            sync_header = getattr(self.app, "_sync_header", None)
            if callable(sync_header):
                sync_header(width=event.size.width)

    @property
    def has_log_handler(self) -> bool:
        """Return True once ``TextualLogHandler`` has been attached for this mount."""
        return self._log_handler is not None

    def ensure_log_handler_attached(self) -> None:
        """Attach ``TextualLogHandler`` to SDK and TUI loggers once per mount lifecycle."""
        if self._log_handler is not None:
            return
        app_loop = getattr(self.app, "_loop", None)
        if not isinstance(app_loop, asyncio.AbstractEventLoop):
            with contextlib.suppress(RuntimeError):
                app_loop = asyncio.get_running_loop()
        app_thread_id = getattr(self.app, "_thread_id", None)
        if not isinstance(app_thread_id, int):
            app_thread_id = threading.get_ident()
        self._app_thread_id = app_thread_id
        handler = TextualLogHandler(
            self.log_viewer,
            registry_resolver=self.active_phi_registry,
            loop=app_loop if isinstance(app_loop, asyncio.AbstractEventLoop) else None,
            app_thread_id=app_thread_id,
        )
        formatter = logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
        handler.setFormatter(formatter)
        self._previous_logger_settings.clear()
        for logger_name in ("imednet", "imednet_tui"):
            target_logger = logging.getLogger(logger_name)
            self._previous_logger_settings[logger_name] = (
                target_logger.level,
                target_logger.propagate,
            )
            if target_logger.level == logging.NOTSET or target_logger.level > logging.INFO:
                target_logger.setLevel(logging.INFO)
            target_logger.propagate = False
            target_logger.addHandler(handler)
        self._log_handler = handler

    def on_mount(self) -> None:
        """Sync high-contrast mode, attach SDK log handler, and apply initial CLI options."""
        if self.app.size.width > 0:
            self._sync_compact_layout(self.app.size.width)
        if getattr(self.app, "high_contrast_enabled", False) or "high-contrast" in self.app.classes:
            self.add_class("high-contrast")

        self.ensure_log_handler_attached()

        with contextlib.suppress(Exception):
            study_list = self.query_one(StudyList)
            if not study_list.loaded and study_list.pane_state == "unselected":
                self.run_worker(
                    study_list.load_studies(),
                    exclusive=True,
                    group="load-studies",
                )

        if self.initial_batch_ids:
            with contextlib.suppress(Exception):
                bottom_pane = self.query_one("#bottom-pane", TabbedContent)
                bottom_pane.active = "jobs-tab"

        if self.initial_study_key:
            job_monitor = self.query_one(JobMonitor)
            if self.initial_batch_ids:
                job_monitor.track_jobs(
                    self.initial_batch_ids,
                    study_key=self.initial_study_key,
                    refresh=False,
                )
            self._activate_study(self.initial_study_key, self.initial_study_key)
        elif self._pending_batch_ids:
            job_monitor = self.query_one(JobMonitor)
            job_monitor.track_jobs(
                self._pending_batch_ids,
                study_key=None,
                refresh=False,
            )
            self._pending_batch_ids.clear()

    def on_unmount(self) -> None:
        """Detach the SDK/TUI log handler, cancel pending searches, and restore logger settings."""
        self.search_coordinator.cancel_pending()
        for logger_name, (prev_level, prev_propagate) in self._previous_logger_settings.items():
            target_logger = logging.getLogger(logger_name)
            if self._log_handler is not None:
                target_logger.removeHandler(self._log_handler)
            target_logger.setLevel(prev_level)
            target_logger.propagate = prev_propagate
        self._previous_logger_settings.clear()
        self._log_handler = None

    def refresh_truncation_notice(self) -> None:
        """Update the dashboard truncation status banner based on widget state."""
        notices: list[str] = []
        with contextlib.suppress(Exception):
            study_list = self.query_one(StudyList)
            if study_list.truncated and study_list.status_notice:
                notices.append(study_list.status_notice)
        with contextlib.suppress(Exception):
            site_list = self.query_one(SiteList)
            if site_list.truncated and site_list.status_notice:
                notices.append(site_list.status_notice)
        with contextlib.suppress(Exception):
            subject_table = self.query_one(SubjectTable)
            if subject_table.truncated and subject_table.status_notice:
                notices.append(subject_table.status_notice)

        with contextlib.suppress(Exception):
            banner = self.query_one("#truncation-notice", Static)
            if notices:
                banner.update(" | ".join(notices))
                banner.add_class("visible")
            else:
                banner.update("")
                banner.remove_class("visible")
        with contextlib.suppress(Exception):
            self.app.refresh_bindings()

    def has_truncated_views(self) -> bool:
        """Return True when any dashboard list or table is currently truncated."""
        for widget_cls in (StudyList, SiteList, SubjectTable):
            with contextlib.suppress(Exception):
                if getattr(self.query_one(widget_cls), "truncated", False):
                    return True
        return False

    def on_tabbed_content_tab_activated(
        self,
        _event: TabbedContent.TabActivated,
    ) -> None:
        """Refresh footer bindings when switching between Jobs and Logs tabs."""
        with contextlib.suppress(Exception):
            self.app.refresh_bindings()

    def active_search_scope(self) -> SearchScope:
        """Resolve the active search scope corresponding to the currently focused pane."""
        focused = self.focused
        if focused is not None:
            for node in focused.ancestors_with_self:
                if isinstance(node, StudyList) or getattr(node, "id", None) == "studies-box":
                    return "study"
                if isinstance(node, SiteList) or getattr(node, "id", None) == "sites-box":
                    return "site"
                if isinstance(node, SubjectTable) or getattr(node, "id", None) == "subjects-box":
                    return "subject"
                if isinstance(node, (JobMonitor, JobTable, JobDetailPanel)) or (
                    getattr(node, "id", None) == "jobs-tab"
                ):
                    return "job"
                if isinstance(node, LogViewer) or getattr(node, "id", None) == "logs-tab":
                    return "log"
        return "study"

    def jump_to_pane(self, pane_number: int) -> None:
        """Focus one of the 5 dashboard panes directly (switching bottom tabs for 4 and 5)."""
        with contextlib.suppress(Exception):
            if pane_number == 1:
                self.query_one(StudyList).focus()
            elif pane_number == 2:
                self.query_one(SiteList).focus()
            elif pane_number == 3:
                self.query_one(SubjectTable).focus()
            elif pane_number == 4:
                self.query_one("#bottom-pane", TabbedContent).active = "jobs-tab"
                self.query_one("#job_table", JobTable).focus()
            elif pane_number == 5:
                self.query_one("#bottom-pane", TabbedContent).active = "logs-tab"
                self.log_viewer.focus()

    def get_searchable_studies(self) -> list[tuple[str, str]]:
        """Return masked in-memory studies for command palette search."""
        with contextlib.suppress(Exception):
            return self.query_one(StudyList).searchable_studies()
        return []

    def get_searchable_sites(self) -> list[tuple[str, str, str]]:
        """Return masked in-memory sites for command palette search."""
        with contextlib.suppress(Exception):
            return self.query_one(SiteList).searchable_sites()
        return []

    def get_searchable_subjects(self) -> list[tuple[int, str, str, str, str]]:
        """Return masked in-memory subjects for command palette search."""
        with contextlib.suppress(Exception):
            return self.query_one(SubjectTable).searchable_subjects()
        return []

    def get_searchable_jobs(self) -> list[tuple[str, str, str]]:
        """Return sanitized tracked jobs for command palette search."""
        with contextlib.suppress(Exception):
            return self.query_one(JobMonitor).searchable_jobs()
        return []

    def get_searchable_logs(self) -> list[tuple[int, str, str]]:
        """Return buffered sanitized log entries for command palette search."""
        return self.log_viewer.searchable_logs()

    def is_scope_truncated(self, scope: SearchScope) -> bool:
        """Return True when the widget corresponding to ``scope`` is truncated."""
        with contextlib.suppress(Exception):
            if scope == "study":
                return bool(self.query_one(StudyList).truncated)
            if scope == "site":
                return bool(self.query_one(SiteList).truncated)
            if scope == "subject":
                return bool(self.query_one(SubjectTable).truncated)
        return False

    async def fetch_server_search_items(
        self,
        scope: SearchScope,
        filters: dict[str, Any],
        *,
        limit: int = SERVER_SEARCH_RESULT_LIMIT,
    ) -> list[Any]:
        """Issue a bounded server-backed lookup for ``scope`` using verified SDK filters."""
        if scope == "study":
            items, _ = await _fetch_bounded_facade_items(
                self.sdk,
                "get_studies",
                limit=limit,
                **filters,
            )
            return items
        study_key = self.selected_study_key
        if not study_key:
            return []
        if scope == "site":
            items, _ = await _fetch_bounded_facade_items(
                self.sdk,
                "get_sites",
                study_key,
                limit=limit,
                **filters,
            )
            return items
        if scope == "subject":
            items, _ = await _fetch_bounded_facade_items(
                self.sdk,
                "get_subjects",
                study_key,
                limit=limit,
                **filters,
            )
            return items
        return []

    def format_masked_server_study(self, study: Any) -> tuple[str, str]:
        """Format a masked server ``Study`` model into ``(study_key, study_name)``."""
        key = _clean_scalar(getattr(study, "study_key", None)) or "no-key"
        eff_key = key if key != "no-key" else None
        reg = (
            self._phi_cache.registry_for(eff_key)
            if self.mask_phi
            else resolve_cli_sensitivity_registry(mask_phi=False)
        )
        name = _format_masked_attr(
            study,
            ("study_name", "name"),
            registry=reg,
            mask_phi=self.mask_phi,
            fallback="Unknown Study",
        )
        return key, name

    def format_masked_server_site(self, raw_site: Any, masked_site: Any) -> tuple[str, str, str]:
        """Format a masked server ``Site`` model into ``(site_id, site_name, display_site_id)``."""
        reg = self.active_phi_registry()
        raw_site_id = getattr(raw_site, "site_id", None)
        cleaned_site_id = _clean_scalar(raw_site_id) if raw_site_id is not None else None
        site_id = cleaned_site_id if cleaned_site_id is not None else "no-id"
        display_site_id = _format_masked_attr(
            masked_site,
            ("site_id",),
            registry=reg,
            mask_phi=self.mask_phi,
            fallback="no-id",
        )
        name = _format_masked_attr(
            masked_site,
            ("site_name",),
            registry=reg,
            mask_phi=self.mask_phi,
            fallback="Unknown Site",
        )
        return site_id, name, display_site_id

    def format_masked_server_subject(
        self,
        masked_subject: Any,
        registry: SensitivityRegistry,
    ) -> tuple[str, str, str, str]:
        """Format a masked server ``Subject`` model into 4 display cell strings."""
        row = _format_subject_row(masked_subject, registry=registry, mask_phi=self.mask_phi)
        return (row[0].plain, row[1].plain, row[2].plain, row[3].plain)

    def select_study_from_search(self, study_key: str, study_name: str) -> None:
        """Focus ``StudyList`` and activate ``study_key`` from a command palette hit."""
        self.jump_to_pane(1)
        self._activate_study(study_key, study_name)

    def select_site_from_search(
        self,
        site_id: str,
        site_name: str,
        display_site_id: str | None = None,
    ) -> None:
        """Focus ``SiteList`` and apply the selected site filter from a command palette hit."""
        self.jump_to_pane(2)
        if self.selected_site_id != site_id:
            self.on_site_list_site_selected(
                SiteList.SiteSelected(site_id, site_name, display_site_id=display_site_id)
            )

    def select_subject_from_search(
        self,
        subject_key: str,
        site_label: str,
        status: str,
        created: str,
    ) -> None:
        """Focus ``SubjectTable`` and highlight (or append) the matching subject row."""
        with contextlib.suppress(Exception):
            subject_table = self.query_one(SubjectTable)
            subject_table.select_or_add_subject(subject_key, site_label, status, created)
            subject_table.focus()

    def select_job_from_search(self, job_id: str) -> None:
        """Switch to the Jobs tab, focus ``JobTable``, and highlight ``job_id``."""
        with contextlib.suppress(Exception):
            self.query_one("#bottom-pane", TabbedContent).active = "jobs-tab"
            self.query_one(JobMonitor).focus_job(job_id)

    def select_log_from_search(self, line_index: int) -> None:
        """Switch to the Logs tab, focus ``LogViewer``, and scroll to ``line_index``."""
        with contextlib.suppress(Exception):
            self.query_one("#bottom-pane", TabbedContent).active = "logs-tab"
            self.log_viewer.focus()
            self.log_viewer.scroll_to(y=max(0, line_index), animate=False)

    async def load_all_data(self) -> None:
        """Fetch remaining pages only for truncated or unloaded Study, Site, and Subject views."""
        self.log_viewer.write_line("Loading all items for truncated or unloaded views...")
        study_list = self.query_one(StudyList)
        site_list = self.query_one(SiteList)
        subject_table = self.query_one(SubjectTable)
        target_study_key = self.selected_study_key

        tasks = []
        if study_list.truncated or not study_list.loaded:
            tasks.append(study_list.load_studies(load_all=True))
        if site_list.current_study_key and (site_list.truncated or not site_list.loaded):
            tasks.append(site_list.load_sites(site_list.current_study_key, load_all=True))
        if subject_table.current_study_key and (
            subject_table.truncated or not subject_table.loaded
        ):
            tasks.append(
                subject_table.load_subjects(
                    subject_table.current_study_key,
                    subject_table.current_site_id,
                    load_all=True,
                )
            )
        if tasks:
            await asyncio.gather(*tasks)
        if self.selected_study_key == target_study_key:
            self.refresh_truncation_notice()

    def clear_site_filter(self) -> bool:
        """Clear any active site filter and reload unfiltered study subjects."""
        if self.selected_site_id is None:
            return False
        cleared_site = self._format_display_site_id(
            self.selected_site_id,
            display_site_id=self.selected_site_display_id,
        )
        self.selected_site_id = None
        self.selected_site_display_id = None
        self.selected_site_name = None
        self.log_viewer.write_line(f"Cleared Site Filter (ID: {cleared_site})")
        with contextlib.suppress(Exception):
            self.workers.cancel_group(self, "load-all")
        site_list = self.query_one(SiteList)
        site_list.set_active_site(None)
        self.sync_container_chrome()
        study_key = self.selected_study_key or site_list.current_study_key
        if study_key:
            subject_table = self.query_one(SubjectTable)
            subject_table.load_all_active = False
            self.run_worker(
                subject_table.load_subjects(study_key, None),
                exclusive=True,
                group="load-subjects",
            )
        return True

    def on_study_list_study_selected(self, message: StudyList.StudySelected) -> None:
        """Handle study selection by populating sites, subjects, and jobs.

        Args:
            message: Study selection event containing study details.
        """
        self._activate_study(message.study_key, message.study_name)

    def on_site_list_site_selected(self, message: SiteList.SiteSelected) -> None:
        """Handle site selection by filtering displayed subjects or toggling off active filter.

        Args:
            message: Site selection event containing site details.
        """
        if self.selected_site_id == message.site_id:
            self.clear_site_filter()
            return
        with contextlib.suppress(Exception):
            self.workers.cancel_group(self, "load-all")
        self.selected_site_id = message.site_id
        self.selected_site_display_id = message.display_site_id
        self.selected_site_name = message.site_name
        safe_site_id = self._format_display_site_id(
            message.site_id,
            display_site_id=message.display_site_id,
        )
        self.log_viewer.write_line(f"Selected Site: {message.site_name} (ID: {safe_site_id})")
        site_list = self.query_one(SiteList)
        site_list.set_active_site(message.site_id)
        self.sync_container_chrome()
        study_key = self.selected_study_key or site_list.current_study_key
        if study_key:
            subject_table = self.query_one(SubjectTable)
            subject_table.load_all_active = False
            self.run_worker(
                subject_table.load_subjects(study_key, message.site_id),
                exclusive=True,
                group="load-subjects",
            )


class ImednetTuiApp(App[None]):
    """The iMednet TUI Application."""

    CSS = """
    Screen {
        background: $surface;
    }

    .high-contrast {
        background: #000000;
        color: #FFFFFF;
    }

    .high-contrast #truncation-notice {
        height: 1;
        max-height: 1;
        background: #FFFFFF;
        color: #000000;
        border: none;
    }

    .high-contrast LogViewer,
    .high-contrast LogViewer:focus {
        background: #000000;
        color: #FFFFFF;
        text-opacity: 100%;
        background-tint: #000000 0%;
    }

    .high-contrast #job_detail_panel,
    .high-contrast #job_detail_panel:focus,
    .high-contrast #job_detail_panel > #job_detail_body {
        background: #000000;
        color: #FFFFFF;
    }

    .high-contrast #job_detail_panel {
        border-left: heavy white;
    }

    .high-contrast #job_detail_panel:focus {
        border-left: double white;
    }

    .high-contrast Underline,
    .high-contrast Underline > .underline--bar,
    .high-contrast Tabs:focus .underline--bar,
    .high-contrast ContentTabs:focus Underline > .underline--bar,
    .high-contrast TabUnderline {
        background: #000000;
        color: #FFFFFF;
    }

    .high-contrast Header,
    .high-contrast HeaderTitle,
    .high-contrast HeaderIcon {
        background: #000000;
        color: #FFFFFF;
        text-style: bold;
    }

    .env-uat Header,
    .env-uat HeaderTitle,
    .env-uat HeaderIcon {
        background: $primary-darken-1;
        color: $text;
    }

    .env-staging Header,
    .env-staging HeaderTitle,
    .env-staging HeaderIcon {
        background: $accent-darken-1;
        color: $text;
    }

    .env-prod Header,
    .env-prod HeaderTitle,
    .env-prod HeaderIcon {
        background: $error;
        color: #FFFFFF;
        text-style: bold;
    }

    .phi-unmasked Header,
    .phi-unmasked HeaderTitle,
    .phi-unmasked HeaderIcon {
        background: $warning;
        color: #000000;
        text-style: bold;
    }

    .env-prod.phi-unmasked Header,
    .env-prod.phi-unmasked HeaderTitle,
    .env-prod.phi-unmasked HeaderIcon {
        background: $error;
        color: #FFFFFF;
        text-style: bold underline;
    }

    .high-contrast.env-prod Header,
    .high-contrast.env-prod HeaderTitle,
    .high-contrast.env-prod HeaderIcon {
        background: #FFFFFF;
        color: #000000;
        text-style: bold underline;
    }

    .high-contrast.phi-unmasked Header,
    .high-contrast.phi-unmasked HeaderTitle,
    .high-contrast.phi-unmasked HeaderIcon {
        background: #FFFFFF;
        color: #000000;
        text-style: bold;
    }

    .high-contrast Footer,
    .high-contrast FooterKey,
    .high-contrast FooterLabel {
        background: #000000;
        color: #FFFFFF;
    }

    .high-contrast FooterKey .footer-key--key {
        background: #FFFFFF;
        color: #000000;
        text-style: bold;
    }

    .high-contrast FooterKey .footer-key--description {
        background: #000000;
        color: #FFFFFF;
    }

    .high-contrast FooterKey.-command-palette {
        border-left: vkey #FFFFFF;
    }

    CommandPalette.high-contrast,
    .high-contrast CommandPalette {
        background: #000000 85%;
        color: #FFFFFF;
    }

    CommandPalette.high-contrast > Vertical,
    .high-contrast CommandPalette > Vertical,
    CommandPalette.high-contrast #--container,
    .high-contrast CommandPalette #--container {
        background: #000000;
        color: #FFFFFF;
        border: heavy #FFFFFF;
    }

    CommandPalette.high-contrast #--input,
    .high-contrast CommandPalette #--input,
    CommandPalette.high-contrast CommandInput,
    .high-contrast CommandPalette CommandInput {
        background: #000000;
        color: #FFFFFF;
        border: heavy #FFFFFF;
    }

    CommandPalette.high-contrast CommandList,
    .high-contrast CommandPalette CommandList {
        background: #000000;
        color: #FFFFFF;
        border: solid #FFFFFF;
    }

    CommandPalette.high-contrast CommandList > .option-list--option-highlighted,
    .high-contrast CommandPalette CommandList > .option-list--option-highlighted {
        background: #FFFFFF;
        color: #000000;
        text-style: bold;
    }

    CommandPalette.high-contrast > .command-palette--highlight,
    .high-contrast CommandPalette > .command-palette--highlight {
        text-style: bold underline;
    }

    CommandPalette.high-contrast > .command-palette--help-text,
    .high-contrast CommandPalette > .command-palette--help-text {
        text-style: italic;
    }

    CommandPalette.high-contrast LoadingIndicator,
    .high-contrast CommandPalette LoadingIndicator {
        background: #000000;
        color: #FFFFFF;
    }
    """

    COMMANDS: ClassVar[set[type[Provider] | Callable[[], type[Provider]]]] = App.COMMANDS | {
        ImednetGlobalSearchProvider
    }

    BINDINGS: ClassVar[list[BindingType]] = [
        ("q", "quit", "Quit"),
        ("/", "open_scoped_search", "Search"),
        ("p", "open_profile_switcher", "Profile"),
        ("?", "toggle_help", "Help"),
        ("d", "toggle_dark", "Dark"),
        ("h", "toggle_high_contrast", "Contrast"),
        ("r", "refresh_data", "Refresh"),
        ("a", "load_all", "All"),
        ("escape", "handle_escape", "Clear"),
        Binding("v", "open_veeva_sync", "Veeva Vault", show=False),
        Binding("1", "jump_pane(1)", "Studies", show=False),
        Binding("2", "jump_pane(2)", "Sites", show=False),
        Binding("3", "jump_pane(3)", "Subjects", show=False),
        Binding("4", "jump_pane(4)", "Jobs", show=False),
        Binding("5", "jump_pane(5)", "Logs", show=False),
    ]

    _SINGLE_KEY_ACTIONS: ClassVar[frozenset[str]] = frozenset(
        {
            "quit",
            "open_scoped_search",
            "open_profile_switcher",
            "open_veeva_sync",
            "toggle_help",
            "toggle_dark",
            "toggle_high_contrast",
            "refresh_data",
            "load_all",
            "jump_pane",
        }
    )

    _ENV_RISK_CLASSES: ClassVar[tuple[str, ...]] = (
        "env-prod",
        "env-uat",
        "env-staging",
        "env-sim",
    )

    def __init__(
        self,
        sdk: ImednetFacade | AsyncImednetFacade,
        *,
        high_contrast: bool | None = None,
        study_key: str | None = None,
        batch_ids: Sequence[str] | None = None,
        mask_phi: bool = True,
        profile: ProfileSpec | None = None,
        profile_name: str | None = None,
        available_profiles: Sequence[ProfileSpec] | None = None,
        credential_source: CredentialSource | None = None,
        session_store: SessionStateStore | None = None,
        owns_sdk: bool = False,
        sdk_builder: Callable[..., ImednetFacade | AsyncImednetFacade] | None = None,
        vault_session: VaultUnlockSession | None = None,
        **kwargs: Any,
    ) -> None:
        """Initialize the iMednet TUI application.

        Args:
            sdk: Active iMednet SDK facade instance.
            high_contrast: Optional explicit high-contrast toggle; defaults to reading
                ``IMEDNET_HIGH_CONTRAST=1`` from ``os.environ`` without modifying it.
            study_key: Optional initial study key to select on launch.
            batch_ids: Optional initial batch IDs to register in the Jobs tab.
            mask_phi: When True, mask default and Study-configured PHI across dashboard panes.
            profile: Optional active ``ProfileSpec`` metadata for the bound SDK.
            profile_name: Optional active profile name override.
            available_profiles: Optional sequence of configured profiles for the switcher modal.
            credential_source: Optional ``CredentialSource`` used for in-place credential reload.
            session_store: Optional ``SessionStateStore`` for persisting active profile/study.
            owns_sdk: When True, ``ImednetTuiApp`` closes the current SDK on rebind and exit.
            sdk_builder: Optional factory ``(profile, *, credential_source, simulation_override) -> sdk``.
            vault_session: Optional in-memory :class:`VaultUnlockSession` caching derived vault keys.
            **kwargs: Additional application arguments.
        """
        super().__init__(**kwargs)
        self.sdk = sdk
        self._owns_sdk = bool(owns_sdk)
        self._closing_sdk_tasks: set[asyncio.Task[Any]] = set()
        self._credential_source = credential_source
        self._sdk_builder = sdk_builder if sdk_builder is not None else build_profile_sdk
        self._vault_session: VaultUnlockSession = (
            vault_session if vault_session is not None else VaultUnlockSession()
        )
        self._session_store: SessionStateStore | None = (
            session_store
            if session_store is not None
            else (SessionStateStore() if os.environ.get(SESSION_FILE_ENV, "").strip() else None)
        )
        is_sim, base_url = _resolve_sdk_endpoint(sdk)
        sdk_profile_name = _resolve_sdk_profile_name(sdk)
        sdk_default_study = _resolve_sdk_default_study(sdk)
        resolved_profile_name = (
            profile_name.strip()
            if profile_name and profile_name.strip()
            else (
                profile.name
                if profile is not None
                else (sdk_profile_name or ("simulation" if is_sim else DEFAULT_PROFILE_NAME))
            )
        )
        self._available_profiles: dict[str, ProfileSpec] = {}
        if available_profiles is not None:
            for spec in available_profiles:
                self._available_profiles[spec.name] = spec
        self.active_profile: ProfileSpec = (
            profile
            if profile is not None
            else self._available_profiles.get(
                resolved_profile_name,
                ProfileSpec(
                    name=resolved_profile_name,
                    base_url=None if is_sim else base_url,
                    default_study=sdk_default_study,
                    simulation=is_sim,
                ),
            )
        )
        self.active_profile_name: str = self.active_profile.name
        self._last_live_profile: ProfileSpec | None = (
            None if self.active_profile.simulation else self.active_profile
        )
        self._available_profiles.setdefault(self.active_profile.name, self.active_profile)

        self.initial_study_key = study_key.strip() if study_key and study_key.strip() else None
        self.initial_batch_ids = _normalize_batch_ids(batch_ids)
        self.mask_phi = bool(mask_phi)
        self.high_contrast_enabled = (
            bool(high_contrast)
            if high_contrast is not None
            else os.environ.get("IMEDNET_HIGH_CONTRAST") == "1"
        )

    def _is_palette_open(self) -> bool:
        """Return True when Textual's CommandPalette screen is currently open."""
        return CommandPalette.is_open(cast(App[object], self))

    def _is_modal_open(self) -> bool:
        """Return True when any Textual ModalScreen is currently active."""
        return isinstance(self.screen, ModalScreen)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Gate single-key shortcuts while typing and hide inactive Load All / Escape bindings."""
        del parameters
        if action in self._SINGLE_KEY_ACTIONS and (
            isinstance(self.focused, Input) or self._is_palette_open()
        ):
            return False
        if self._is_modal_open() and (
            action == "command_palette" or action in self._SINGLE_KEY_ACTIONS
        ):
            return False
        if action == "toggle_dark" and self.high_contrast_enabled:
            return False
        if action == "open_veeva_sync":
            screen = self._get_dashboard()
            return screen is not None and screen.selected_study_key is not None
        if action == "load_all":
            screen = self._get_dashboard()
            return screen is not None and screen.has_truncated_views()
        if action == "handle_escape":
            if isinstance(self.focused, Input) and self.focused.id == "batch_id_input":
                return True
            screen = self._get_dashboard()
            if screen is None:
                return False
            if screen.selected_site_id is not None:
                return True
            with contextlib.suppress(Exception):
                if (
                    screen.query_one("#bottom-pane", TabbedContent).active == "jobs-tab"
                    and screen.query_one(JobMonitor).is_detail_open
                ):
                    return True
            return False
        return True

    def _rerender_job_monitors(self) -> None:
        """Re-render mounted JobMonitor widgets after a theme or contrast change."""
        for screen in self.screen_stack:
            if isinstance(screen, DashboardScreen):
                with contextlib.suppress(Exception):
                    screen.query_one(JobMonitor).rerender_for_theme()

    def watch_theme(self, _theme: str) -> None:
        """Re-render JobMonitor status styles when the active Textual theme changes."""
        self._rerender_job_monitors()

    def _sync_high_contrast_classes(self) -> None:
        """Synchronize the ``high-contrast`` class across the app and all active screens."""
        self.set_class(self.high_contrast_enabled, "high-contrast")
        for screen in self.screen_stack:
            if isinstance(
                screen,
                (
                    DashboardScreen,
                    HelpModalScreen,
                    ProfileSwitcherModal,
                    VaultUnlockModal,
                    CommandPalette,
                ),
            ):
                screen.set_class(self.high_contrast_enabled, "high-contrast")
        self._rerender_job_monitors()
        with contextlib.suppress(Exception):
            self.refresh_bindings()

    def _active_environment_tier(self) -> EnvironmentTier:
        """Return the effective environment risk tier for the bound SDK and profile."""
        is_sim, base_url = _resolve_sdk_endpoint(self.sdk)
        explicit_env = self.active_profile.environment if self.active_profile else None
        return infer_environment_tier(base_url, simulation=is_sim, explicit=explicit_env)

    def _sync_env_classes(self, dashboard: DashboardScreen | None = None) -> None:
        """Apply environment risk tier CSS classes to the app and active dashboard."""
        tier = self._active_environment_tier()
        target_class = f"env-{tier.lower()}"
        targets: list[Any] = [self]
        dash = dashboard if dashboard is not None else self._get_dashboard()
        if dash is not None:
            targets.append(dash)
        for target in targets:
            for cls_name in self._ENV_RISK_CLASSES:
                target.set_class(cls_name == target_class, cls_name)

    def _sync_header(
        self,
        *,
        study_key: str | None = None,
        width: int | None = None,
        dashboard: DashboardScreen | None = None,
    ) -> None:
        """Update header subtitle and risk styling for the active profile, study, and width."""
        dash = dashboard if dashboard is not None else self._get_dashboard()
        effective_study = (
            study_key
            if study_key is not None
            else (dash.selected_study_key if dash is not None else self.initial_study_key)
        )
        effective_width = (
            width
            if width is not None and width > 0
            else (self.size.width if self.size.width > 0 else 120)
        )
        self.sub_title = _resolve_env_subtitle(
            self.sdk,
            profile=self.active_profile,
            profile_name=self.active_profile_name,
            study_key=effective_study,
            mask_phi=self.mask_phi,
            width=effective_width,
        )
        self._sync_env_classes(dashboard=dash)

    def _on_active_study_changed(self, study_key: str) -> None:
        """Update header immediately and persist active study for the active profile."""
        self._sync_header(study_key=study_key)
        if self._session_store is not None:
            with contextlib.suppress(Exception):
                self._session_store.record_active_study(self.active_profile_name, study_key)

    def _on_study_batches_changed(
        self,
        profile_id: str,
        study_key: str,
        batch_ids: list[str],
    ) -> None:
        """Persist non-PHI batch IDs for ``(profile_id, study_key)`` when store is enabled."""
        if self._session_store is not None:
            with contextlib.suppress(Exception):
                self._session_store.record_batches(profile_id, study_key, batch_ids)

    def _close_sdk_safely(self, sdk: object | None) -> None:
        """Close an app-owned SDK instance without raising on cleanup."""
        if sdk is None:
            return
        close_fn = _get_configured_callable(sdk, "close")
        if close_fn is not None:
            with contextlib.suppress(Exception):
                close_fn()
            return
        aclose_fn = _get_configured_callable(sdk, "aclose")
        if aclose_fn is not None:
            with contextlib.suppress(Exception):
                coro = aclose_fn()
                if inspect.iscoroutine(coro):
                    loop = asyncio.get_running_loop()
                    task: asyncio.Task[Any] = loop.create_task(coro)
                    self._closing_sdk_tasks.add(task)
                    task.add_done_callback(self._closing_sdk_tasks.discard)

    def on_mount(self) -> None:
        """Configure application title, contrast mode, risk styling, and dashboard screen."""
        self.title = "iMednet Mission Control"

        dashboard = DashboardScreen(
            self.sdk,
            initial_study_key=self.initial_study_key,
            initial_batch_ids=self.initial_batch_ids,
            mask_phi=self.mask_phi,
            profile_id=self.active_profile_name,
        )
        if not self.mask_phi:
            self.add_class("phi-unmasked")
            dashboard.add_class("phi-unmasked")
        if self.high_contrast_enabled:
            self.add_class("high-contrast")
            dashboard.add_class("high-contrast")

        self._sync_header(study_key=self.initial_study_key, dashboard=dashboard)
        self.push_screen(dashboard)

    def on_unmount(self) -> None:
        """Clear cached vault keys and close any app-owned SDK instance cleanly on exit."""
        self._vault_session.clear()
        if self._owns_sdk:
            old_sdk = self.sdk
            self._owns_sdk = False
            self._close_sdk_safely(old_sdk)

    def rebind_sdk(
        self,
        new_sdk: ImednetFacade | AsyncImednetFacade,
        *,
        profile: ProfileSpec | None = None,
        profile_name: str | None = None,
        study_key: str | None = None,
        batch_ids: Sequence[str] | None = None,
        preserve_state: bool = False,
        owns_sdk: bool = True,
    ) -> None:
        """Cancel active workers, close previous app-owned SDK, and rebind all panes in place."""
        dashboard = self._get_dashboard()
        if dashboard is not None:
            dashboard.cancel_active_workers()

        old_sdk = self.sdk
        old_owned = self._owns_sdk

        is_sim, base_url = _resolve_sdk_endpoint(new_sdk)
        if profile is not None:
            next_profile = profile
        elif profile_name is not None and profile_name.strip() in self._available_profiles:
            next_profile = self._available_profiles[profile_name.strip()]
        elif preserve_state:
            next_profile = self.active_profile
        else:
            next_name = (
                profile_name.strip()
                if profile_name and profile_name.strip()
                else ("simulation" if is_sim else DEFAULT_PROFILE_NAME)
            )
            next_profile = ProfileSpec(
                name=next_name,
                base_url=None if is_sim else base_url,
                simulation=is_sim,
            )

        self.sdk = new_sdk
        self._owns_sdk = bool(owns_sdk)
        self.active_profile = next_profile
        self.active_profile_name = next_profile.name
        if not next_profile.simulation:
            self._last_live_profile = next_profile
        self._available_profiles.setdefault(next_profile.name, next_profile)

        resolved_study = study_key
        resolved_batches: list[str] = _normalize_batch_ids(batch_ids)
        if not preserve_state:
            if (
                resolved_study is None
                and getattr(next_profile, "config_source_path", None) is not None
                and next_profile.default_study
            ):
                resolved_study = next_profile.default_study
            if resolved_study is None and self._session_store is not None:
                resolved_study = self._session_store.resolve_study_key(next_profile.name)
            if resolved_study is None:
                resolved_study = next_profile.default_study
            if not resolved_batches and resolved_study and self._session_store is not None:
                resolved_batches = self._session_store.load().batches_for(
                    next_profile.name,
                    resolved_study,
                )

        if dashboard is not None:
            dashboard.rebind_sdk(
                new_sdk,
                profile_id=next_profile.name,
                study_key=resolved_study,
                batch_ids=resolved_batches,
                preserve_state=preserve_state,
            )
            action_desc = "Reloaded credentials" if preserve_state else "Switched profile"
            dashboard.log_viewer.write_line(
                f"{action_desc}: [{self._active_environment_tier()}] {next_profile.name}"
            )

        if old_owned and old_sdk is not new_sdk:
            self._close_sdk_safely(old_sdk)

        self._sync_header(
            study_key=dashboard.selected_study_key if dashboard is not None else resolved_study,
            dashboard=dashboard,
        )
        if self._session_store is not None and not preserve_state:
            with contextlib.suppress(Exception):
                self._session_store.record_active_profile(next_profile.name)

    def _collect_switcher_profiles(self) -> list[ProfileSpec]:
        """Collect configured profiles from memory and config.toml, refreshing stale entries."""
        merged: dict[str, ProfileSpec] = dict(self._available_profiles)
        with contextlib.suppress(Exception):
            registry = load_profile_registry()
            for name, spec in registry.profiles.items():
                merged[name] = spec
                self._available_profiles[name] = spec
        merged.setdefault(self.active_profile.name, self.active_profile)
        return list(merged.values())

    def _invoke_sdk_builder(
        self,
        target_profile: ProfileSpec,
        *,
        simulation_override: bool | None = None,
    ) -> ImednetFacade | AsyncImednetFacade:
        """Invoke ``self._sdk_builder`` passing ``unlock_session`` when accepted."""
        kwargs: dict[str, Any] = {
            "credential_source": self._credential_source,
            "simulation_override": simulation_override,
        }
        try:
            params = inspect.signature(self._sdk_builder).parameters
            accepts_unlock_session = "unlock_session" in params or any(
                param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
            )
        except (TypeError, ValueError):
            accepts_unlock_session = False
        if accepts_unlock_session:
            kwargs["unlock_session"] = self._vault_session
        return self._sdk_builder(target_profile, **kwargs)

    def _complete_profile_switch(
        self,
        new_sdk: ImednetFacade | AsyncImednetFacade,
        *,
        target_profile: ProfileSpec,
        preserve_state: bool,
        simulation_override: bool | None,
    ) -> None:
        """Rebind the TUI in place after a background SDK build completes."""
        effective_profile = target_profile
        if simulation_override is not None and target_profile.simulation != simulation_override:
            effective_profile = replace(
                target_profile,
                name="simulation" if simulation_override else target_profile.name,
                base_url=None if simulation_override else target_profile.base_url,
                environment="SIM" if simulation_override else target_profile.environment,
                auth_mode=AUTH_MODE_SIM if simulation_override else target_profile.auth_mode,
                simulation=simulation_override,
            )

        self.rebind_sdk(
            new_sdk,
            profile=effective_profile,
            preserve_state=preserve_state,
            owns_sdk=True,
        )

    def _report_sdk_switch_error(self, target_profile: ProfileSpec, exc: Exception) -> None:
        """Log and toast a sanitized SDK switch failure without leaking secrets."""
        dashboard = self._get_dashboard()
        reg = dashboard.active_phi_registry() if dashboard is not None else None
        sanitized = _sanitize_text(redact_cli_secrets(str(exc), sdk=self.sdk), registry=reg)
        logging.getLogger("imednet_tui").error(
            "Failed to switch/reload SDK for profile '%s': %s",
            target_profile.name,
            sanitized,
        )
        self.notify(f"SDK switch failed: {sanitized}", severity="error", markup=False)

    def _prompt_vault_unlock(
        self,
        target_profile: ProfileSpec,
        *,
        vault_path: Path,
        kdf: str,
        preserve_state: bool,
        simulation_override: bool | None,
        error_message: str | None = None,
    ) -> None:
        """Open ``VaultUnlockModal`` and schedule background unlock + rebind on submission."""
        modal = VaultUnlockModal(
            profile_name=target_profile.name,
            kdf=kdf,
            error_message=error_message,
        )
        if self.high_contrast_enabled:
            modal.add_class("high-contrast")

        def _on_secret_entered(secret: str | None) -> None:
            if not secret:
                self.notify("Vault unlock cancelled.", severity="warning", markup=False)
                return
            self.run_worker(
                self._run_vault_unlock_and_switch_worker(
                    target_profile,
                    vault_path=vault_path,
                    kdf=kdf,
                    secret=secret,
                    preserve_state=preserve_state,
                    simulation_override=simulation_override,
                ),
                exclusive=True,
                group="profile-switch",
            )

        self.push_screen(modal, _on_secret_entered)

    def _unlock_and_build_sdk(
        self,
        target_profile: ProfileSpec,
        *,
        vault_path: Path,
        kdf: str,
        secret: str,
        simulation_override: bool | None,
    ) -> ImednetFacade | AsyncImednetFacade:
        """Unlock the encrypted vault into the in-memory session and construct the SDK."""
        if kdf == "fernet":
            self._vault_session.unlock_vault(vault_path, key=secret)
        else:
            self._vault_session.unlock_vault(vault_path, passphrase=secret)
        return self._invoke_sdk_builder(
            target_profile,
            simulation_override=simulation_override,
        )

    async def _run_vault_unlock_and_switch_worker(
        self,
        target_profile: ProfileSpec,
        *,
        vault_path: Path,
        kdf: str,
        secret: str,
        preserve_state: bool,
        simulation_override: bool | None,
    ) -> None:
        """Derive the vault key and build the SDK off the UI thread, retrying on bad secret."""
        self.notify(
            f"Unlocking vault for '{target_profile.name}'...",
            severity="information",
            markup=False,
        )
        try:
            new_sdk = await asyncio.to_thread(
                self._unlock_and_build_sdk,
                target_profile,
                vault_path=vault_path,
                kdf=kdf,
                secret=secret,
                simulation_override=simulation_override,
            )
        except Exception as exc:
            is_invalid_secret = type(exc).__name__ == "InvalidToken" or isinstance(exc, ValueError)
            if is_invalid_secret:
                label = "Fernet key" if kdf == "fernet" else "passphrase"
                message = f"Incorrect vault {label}. Please try again or press Esc to cancel."
                logging.getLogger("imednet_tui").error(
                    "Failed to unlock vault for profile '%s': invalid %s",
                    target_profile.name,
                    label,
                )
                self.notify(
                    f"Vault unlock failed: invalid {label}.",
                    severity="error",
                    markup=False,
                )
                self._prompt_vault_unlock(
                    target_profile,
                    vault_path=vault_path,
                    kdf=kdf,
                    preserve_state=preserve_state,
                    simulation_override=simulation_override,
                    error_message=message,
                )
                return
            self._report_sdk_switch_error(target_profile, exc)
            return

        self._complete_profile_switch(
            new_sdk,
            target_profile=target_profile,
            preserve_state=preserve_state,
            simulation_override=simulation_override,
        )

    async def _run_profile_switch_worker(
        self,
        target_profile: ProfileSpec,
        *,
        preserve_state: bool,
        simulation_override: bool | None,
    ) -> None:
        """Build a fresh SDK off the UI thread, prompting for vault unlock when locked."""
        try:
            new_sdk = await asyncio.to_thread(
                self._invoke_sdk_builder,
                target_profile,
                simulation_override=simulation_override,
            )
        except VaultLockedError as exc:
            self._prompt_vault_unlock(
                target_profile,
                vault_path=exc.vault_path,
                kdf=exc.kdf,
                preserve_state=preserve_state,
                simulation_override=simulation_override,
            )
            return
        except Exception as exc:
            self._report_sdk_switch_error(target_profile, exc)
            return

        self._complete_profile_switch(
            new_sdk,
            target_profile=target_profile,
            preserve_state=preserve_state,
            simulation_override=simulation_override,
        )

    def _apply_profile_switch(
        self,
        target_profile: ProfileSpec,
        *,
        preserve_state: bool = False,
        simulation_override: bool | None = None,
    ) -> None:
        """Offload SDK construction for *target_profile* to an exclusive Textual worker."""
        self.run_worker(
            self._run_profile_switch_worker(
                target_profile,
                preserve_state=preserve_state,
                simulation_override=simulation_override,
            ),
            exclusive=True,
            group="profile-switch",
        )

    def action_lock_vault(self) -> None:
        """Clear all cached derived vault keys from the in-memory session."""
        self._vault_session.clear()
        self.notify(
            "Encrypted vault locked; cached keys cleared from memory.",
            severity="information",
            markup=False,
        )

    def _handle_profile_switch_action(self, action: ProfileSwitchAction | None) -> None:
        """Dispatch the confirmed action returned by ``ProfileSwitcherModal``."""
        if action is None:
            return
        if action.kind == "reload_credentials":
            self.action_reload_credentials()
            return
        if action.kind == "toggle_simulation":
            self.action_toggle_simulation()
            return
        if action.kind == "lock_vault":
            self.action_lock_vault()
            return
        if action.kind == "switch_profile" and action.profile_name:
            profiles = {spec.name: spec for spec in self._collect_switcher_profiles()}
            target = profiles.get(action.profile_name)
            if target is None:
                self.notify(
                    f"Profile '{action.profile_name}' not found.",
                    severity="error",
                    markup=False,
                )
                return
            self._apply_profile_switch(target, preserve_state=False)

    def action_open_profile_switcher(self) -> None:
        """Open the profile/environment switcher and credential reload modal (``p``)."""
        current_screen: object = self.screen
        if isinstance(current_screen, ProfileSwitcherModal):
            current_screen.dismiss(None)
            return
        profiles = self._collect_switcher_profiles()
        is_sim, _ = _resolve_sdk_endpoint(self.sdk)
        modal = ProfileSwitcherModal(
            profiles,
            active_profile_name=self.active_profile_name,
            active_tier=self._active_environment_tier(),
            simulation_active=is_sim,
            vault_unlocked=self._vault_session.is_unlocked,
        )
        if self.high_contrast_enabled:
            modal.add_class("high-contrast")
        self.push_screen(modal, self._handle_profile_switch_action)

    def action_reload_credentials(self) -> None:
        """Re-read credentials for the active profile and rebind SDK without losing jobs/logs."""
        is_sim, _ = _resolve_sdk_endpoint(self.sdk)
        profiles = {spec.name: spec for spec in self._collect_switcher_profiles()}
        target_profile = profiles.get(self.active_profile.name, self.active_profile)
        self._apply_profile_switch(
            target_profile,
            preserve_state=True,
            simulation_override=is_sim,
        )

    def action_toggle_simulation(self) -> None:
        """Toggle between offline Simulation mode and the active live profile in place."""
        is_sim, _ = _resolve_sdk_endpoint(self.sdk)
        if not is_sim:
            self._last_live_profile = self.active_profile
            sim_profile = ProfileSpec(
                name="simulation",
                environment="SIM",
                auth_mode=AUTH_MODE_SIM,
                simulation=True,
            )
            self._apply_profile_switch(sim_profile, preserve_state=False, simulation_override=True)
            return

        target_live = self._last_live_profile or ProfileSpec(
            name=DEFAULT_PROFILE_NAME,
            simulation=False,
        )
        if target_live.resolved_tier == "PROD":
            # Require explicit confirmation when toggling back into a PROD target
            modal = ProfileSwitcherModal(
                self._collect_switcher_profiles(),
                active_profile_name=self.active_profile_name,
                active_tier=self._active_environment_tier(),
                simulation_active=True,
            )
            if self.high_contrast_enabled:
                modal.add_class("high-contrast")
            self.push_screen(modal, self._handle_profile_switch_action)
            modal.call_after_refresh(modal.prompt_prod_confirmation, target_live)
            return

        self._apply_profile_switch(target_live, preserve_state=False, simulation_override=False)

    def _get_dashboard(self) -> DashboardScreen | None:
        """Return the active DashboardScreen instance from the screen stack."""
        if isinstance(self.screen, DashboardScreen):
            return self.screen
        for screen in self.screen_stack:
            if isinstance(screen, DashboardScreen):
                return screen
        return None

    def action_toggle_high_contrast(self) -> None:
        """Toggle accessibility high contrast mode without mutating ``os.environ``."""
        self.high_contrast_enabled = not self.high_contrast_enabled
        self._sync_high_contrast_classes()

    def action_handle_escape(self) -> None:
        """Exit batch input, close the job detail panel on the Jobs tab, or clear site filter."""
        screen = self._get_dashboard()
        if screen is None:
            return
        jobs_tab_active = False
        with contextlib.suppress(Exception):
            jobs_tab_active = screen.query_one("#bottom-pane", TabbedContent).active == "jobs-tab"
        if jobs_tab_active:
            if isinstance(self.focused, Input) and self.focused.id == "batch_id_input":
                with contextlib.suppress(Exception):
                    screen.query_one(JobMonitor).cancel_batch_input()
                return
            with contextlib.suppress(Exception):
                detail_was_focused = isinstance(self.focused, JobDetailPanel)
                if screen.query_one(JobMonitor).close_job_detail():
                    if detail_was_focused:
                        with contextlib.suppress(Exception):
                            screen.query_one("#job_table", JobTable).focus()
                    return
        screen.clear_site_filter()

    def action_refresh_data(self) -> None:
        """Refresh studies and any active study/site panes on the dashboard screen."""
        screen = self._get_dashboard()
        if screen is None:
            return

        screen.invalidate_phi_cache()
        screen.active_phi_registry()

        with contextlib.suppress(Exception):
            screen.workers.cancel_group(screen, "load-all")

        study_list = screen.query_one(StudyList)
        screen.run_worker(
            study_list.load_studies(load_all=True)
            if study_list.load_all_active
            else study_list.load_studies(),
            exclusive=True,
            group="load-studies",
        )

        site_list = screen.query_one(SiteList)
        job_monitor = screen.query_one(JobMonitor)
        study_key = (
            screen.selected_study_key
            or site_list.current_study_key
            or job_monitor.current_study_key
        )
        if study_key:
            screen.run_worker(
                site_list.load_sites(study_key, load_all=True)
                if site_list.load_all_active
                else site_list.load_sites(study_key),
                exclusive=True,
                group="load-sites",
            )
            subject_table = screen.query_one(SubjectTable)
            screen.run_worker(
                subject_table.load_subjects(study_key, screen.selected_site_id, load_all=True)
                if subject_table.load_all_active
                else subject_table.load_subjects(study_key, screen.selected_site_id),
                exclusive=True,
                group="load-subjects",
            )
            job_monitor.schedule_refresh(retry_placeholders=True)

    def action_command_palette(self) -> None:
        """Open the global cross-pane command palette (``ctrl+p``)."""
        if not self.use_command_palette or self._is_palette_open() or self._is_modal_open():
            return
        dashboard = self._get_dashboard()
        if dashboard is not None:
            dashboard.pending_search_scope = None
        palette = ImednetCommandPalette(
            placeholder="Search studies, sites, subjects, jobs, logs (or use study:/site:/subject:/job:/log:)...",
            id="--command-palette",
        )
        if self.high_contrast_enabled:
            palette.add_class("high-contrast")
        self.push_screen(palette)

    def action_open_scoped_search(self) -> None:
        """Open the command palette scoped to the active dashboard pane (``/``)."""
        if not self.use_command_palette or self._is_palette_open() or self._is_modal_open():
            return
        dashboard = self._get_dashboard()
        if dashboard is None:
            return
        scope = dashboard.active_search_scope()
        dashboard.pending_search_scope = scope
        scope_label = _SCOPE_LABELS[scope].lower()
        palette = ImednetCommandPalette(
            providers=[ImednetScopedSearchProvider],
            placeholder=f"Search {scope_label} (or prefix study:/site:/subject:/job:/log:)...",
            id="--command-palette",
        )
        if self.high_contrast_enabled:
            palette.add_class("high-contrast")
        self.push_screen(palette)

    def action_toggle_help(self) -> None:
        """Open or close the scrollable keyboard shortcuts help modal (``?``)."""
        current_screen: object = self.screen
        if isinstance(current_screen, HelpModalScreen):
            current_screen.dismiss(None)
            return
        modal = HelpModalScreen()
        if self.high_contrast_enabled:
            modal.add_class("high-contrast")
        self.push_screen(modal)

    def action_open_veeva_sync(self) -> None:
        """Preview the selected Study's Veeva Vault sync (``v``)."""
        dashboard = self._get_dashboard()
        if dashboard is None or self._is_modal_open():
            return
        study_key = dashboard.selected_study_key
        if study_key is None:
            self.notify("Select a Study first.", severity="warning")
            return
        registry = dashboard.active_phi_registry() if self.mask_phi else None
        self.push_screen(VeevaSyncModal(self.sdk, study_key, registry=registry))

    def action_jump_pane(self, pane_number: int) -> None:
        """Jump focus directly to dashboard pane ``1`` through ``5``."""
        dashboard = self._get_dashboard()
        if dashboard is not None:
            dashboard.jump_to_pane(pane_number)

    def action_load_all(self) -> None:
        """Load all remaining items across bounded Study, Site, and Subject views."""
        dashboard = self._get_dashboard()
        if dashboard is not None:
            dashboard.run_worker(dashboard.load_all_data(), exclusive=True, group="load-all")


def run_tui(
    sdk: ImednetFacade | AsyncImednetFacade,
    force: bool = False,
    *,
    high_contrast: bool | None = None,
    study_key: str | None = None,
    batch_ids: Sequence[str] | None = None,
    mask_phi: bool = True,
    profile: ProfileSpec | None = None,
    profile_name: str | None = None,
    available_profiles: Sequence[ProfileSpec] | None = None,
    credential_source: CredentialSource | None = None,
    session_store: SessionStateStore | None = None,
    owns_sdk: bool = False,
    vault_session: VaultUnlockSession | None = None,
) -> None:
    """Run the TUI application.

    Args:
        sdk: Active iMednet SDK facade instance.
        force: If True, bypass stream interactivity checks and launch the TUI unconditionally.
        high_contrast: Optional explicit high-contrast mode flag.
        study_key: Optional initial study key to select on launch.
        batch_ids: Optional initial batch IDs to track in the Jobs tab.
        mask_phi: When True, mask default and Study-configured PHI across dashboard panes.
        profile: Optional active ``ProfileSpec`` metadata for the bound SDK.
        profile_name: Optional active profile name override.
        available_profiles: Optional configured profiles for in-session switching.
        credential_source: Optional ``CredentialSource`` for credential reload.
        session_store: Optional ``SessionStateStore``; defaults to user-local session store.
        owns_sdk: When True, ``ImednetTuiApp`` closes the SDK on rebind and exit.
        vault_session: Optional in-memory :class:`VaultUnlockSession` caching derived vault keys.

    Raises:
        RuntimeError: If stdin or stdout is not connected to an interactive TTY and force is False.
    """
    if not force and not is_interactive_terminal():
        raise RuntimeError("Interactive terminal required to run the TUI interface.")
    effective_store = session_store if session_store is not None else SessionStateStore()
    app = ImednetTuiApp(
        sdk,
        high_contrast=high_contrast,
        study_key=study_key,
        batch_ids=batch_ids,
        mask_phi=mask_phi,
        profile=profile,
        profile_name=profile_name,
        available_profiles=available_profiles,
        credential_source=credential_source,
        session_store=effective_store,
        owns_sdk=owns_sdk,
        vault_session=vault_session,
    )
    app.run()
