"""Thread- and task-local study, base URL, security key, and strict-mode context helpers."""

from __future__ import annotations

import contextvars
import inspect
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Literal, overload
from unittest.mock import NonCallableMock

from imednet.errors.validation import ConfigurationError
from imednet.utils.security import validate_profile_name
from imednet.utils.url import sanitize_base_url, validate_path_segment
from imednet.utils.validators import parse_bool

_active_study: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "active_study", default=None
)
_active_base_url: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "active_base_url", default=None
)
_active_security_key: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "active_security_key", default=None
)
_active_strict_mode: contextvars.ContextVar[bool | None] = contextvars.ContextVar(
    "active_strict_mode", default=None
)
_active_profile: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "active_profile", default=None
)


def set_study_context(study_key: str) -> contextvars.Token[str | None]:
    """Set the active study key for the current thread/task context."""
    return _active_study.set(study_key)


def reset_study_context(token: contextvars.Token[str | None]) -> None:
    """Reset the active study key using a token from :func:`set_study_context`."""
    _active_study.reset(token)


def set_base_url_context(base_url: str | None) -> contextvars.Token[str | None]:
    """Set the active base URL for the current thread/task context."""
    return _active_base_url.set(base_url)


def reset_base_url_context(token: contextvars.Token[str | None]) -> None:
    """Reset the active base URL using a token from :func:`set_base_url_context`."""
    _active_base_url.reset(token)


def get_base_url_context() -> str | None:
    """Get the current base URL for the active thread/task context."""
    return _active_base_url.get()


@contextmanager
def base_url_context(base_url: str | None) -> Iterator[None]:
    """Temporarily set the active base URL for the current thread/task context."""
    token = set_base_url_context(base_url)
    try:
        yield
    finally:
        reset_base_url_context(token)


def set_security_key_context(security_key: str | None) -> contextvars.Token[str | None]:
    """Set the active SDK security key for the current thread/task context."""
    return _active_security_key.set(security_key)


def reset_security_key_context(token: contextvars.Token[str | None]) -> None:
    """Reset the active SDK security key using a token from :func:`set_security_key_context`."""
    _active_security_key.reset(token)


def get_security_key_context() -> str | None:
    """Get the current SDK security key for the active thread/task context."""
    return _active_security_key.get()


@contextmanager
def security_key_context(security_key: str | None) -> Iterator[None]:
    """Temporarily set the active SDK security key for the current thread/task context."""
    token = set_security_key_context(security_key)
    try:
        yield
    finally:
        reset_security_key_context(token)


def _validate_profile_value(profile: str | None) -> str | None:
    """Validate an optional profile identifier against empty values and path traversal."""
    return validate_profile_name(profile)


def set_profile_context(profile: str | None) -> contextvars.Token[str | None]:
    """Set the active profile name for the current thread/task context."""
    validated = _validate_profile_value(profile)
    return _active_profile.set(validated)


def reset_profile_context(token: contextvars.Token[str | None]) -> None:
    """Reset the active profile name using a token from :func:`set_profile_context`."""
    _active_profile.reset(token)


def get_profile_context() -> str | None:
    """Get the current profile name for the active thread/task context."""
    return _active_profile.get()


@contextmanager
def profile_context(profile: str | None) -> Iterator[None]:
    """Temporarily set the active profile name for the current thread/task context."""
    token = set_profile_context(profile)
    try:
        yield
    finally:
        reset_profile_context(token)


def _safe_context_attr(obj: Any, attr: str) -> Any:
    """Read an attribute without invoking ``__getattr__`` on private names or spawning child mocks."""
    if obj is None:
        return None
    if isinstance(obj, NonCallableMock):
        try:
            obj_dict = object.__getattribute__(obj, "__dict__")
        except AttributeError:
            return None
        mock_children = obj_dict.get("_mock_children") or {}
        if attr not in obj_dict and attr not in mock_children:
            return None
        return getattr(obj, attr, None)
    if attr.startswith("_"):
        try:
            obj_dict = object.__getattribute__(obj, "__dict__")
        except AttributeError:
            obj_dict = None
        if isinstance(obj_dict, dict) and attr in obj_dict:
            return obj_dict[attr]
        for cls in type(obj).__mro__:
            if attr in cls.__dict__:
                return getattr(obj, attr, None)
        return None
    return getattr(obj, attr, None)


def extract_sdk_base_url(sdk: Any) -> str | None:
    """Extract a normalized string base URL from an SDK or client instance, if present."""
    if sdk is None:
        return None
    candidates = (
        _safe_context_attr(sdk, "_base_url"),
        _safe_context_attr(sdk, "base_url"),
        _safe_context_attr(_safe_context_attr(sdk, "config"), "base_url"),
        _safe_context_attr(_safe_context_attr(sdk, "_client"), "base_url"),
        _safe_context_attr(_safe_context_attr(sdk, "_async_client"), "base_url"),
        _safe_context_attr(_safe_context_attr(sdk, "client"), "base_url"),
        _safe_context_attr(_safe_context_attr(sdk, "async_client"), "base_url"),
    )
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            try:
                return sanitize_base_url(candidate)
            except Exception:  # noqa: S112
                continue
    wrapped_sync = _safe_context_attr(sdk, "_sync_sdk")
    if wrapped_sync is not None and wrapped_sync is not sdk:
        return extract_sdk_base_url(wrapped_sync)
    return None


def extract_sdk_security_key(sdk: Any) -> str | None:
    """Extract a non-empty governance secret from an SDK or client instance, if present.

    Precedence follows ADR-0005 when explicit encryption env vars are unset:
    explicit/configured ``security_key``, then OIDC bearer ``token``, then ``api_key``.
    """
    if sdk is None:
        return None
    cfg = _safe_context_attr(sdk, "config")
    sdk_auth = _safe_context_attr(sdk, "auth")
    sync_client = _safe_context_attr(sdk, "_client")
    async_client = _safe_context_attr(sdk, "_async_client")
    pub_client = _safe_context_attr(sdk, "client")
    pub_async = _safe_context_attr(sdk, "async_client")
    sync_client_auth = _safe_context_attr(sync_client, "auth")
    async_client_auth = _safe_context_attr(async_client, "auth")
    pub_client_auth = _safe_context_attr(pub_client, "auth")
    pub_async_auth = _safe_context_attr(pub_async, "auth")

    security_candidates = (
        _safe_context_attr(sdk, "_security_key"),
        _safe_context_attr(cfg, "security_key"),
        _safe_context_attr(sdk_auth, "security_key"),
        _safe_context_attr(sync_client_auth, "security_key"),
        _safe_context_attr(async_client_auth, "security_key"),
        _safe_context_attr(pub_client_auth, "security_key"),
        _safe_context_attr(pub_async_auth, "security_key"),
        _safe_context_attr(sync_client, "security_key"),
        _safe_context_attr(async_client, "security_key"),
        _safe_context_attr(pub_client, "security_key"),
        _safe_context_attr(pub_async, "security_key"),
    )
    oidc_candidates = (
        _safe_context_attr(sdk_auth, "token"),
        _safe_context_attr(sync_client_auth, "token"),
        _safe_context_attr(async_client_auth, "token"),
        _safe_context_attr(pub_client_auth, "token"),
        _safe_context_attr(pub_async_auth, "token"),
        _safe_context_attr(cfg, "oidc_token"),
    )
    api_key_candidates = (
        _safe_context_attr(sdk, "_api_key"),
        _safe_context_attr(cfg, "api_key"),
        _safe_context_attr(sdk_auth, "api_key"),
        _safe_context_attr(sync_client_auth, "api_key"),
        _safe_context_attr(async_client_auth, "api_key"),
        _safe_context_attr(pub_client_auth, "api_key"),
        _safe_context_attr(pub_async_auth, "api_key"),
        _safe_context_attr(sync_client, "api_key"),
        _safe_context_attr(async_client, "api_key"),
        _safe_context_attr(pub_client, "api_key"),
        _safe_context_attr(pub_async, "api_key"),
    )

    simulated_placeholders = {"SIMULATED_KEY", "simulated_security_key", "simulated_api_key"}
    simulated_fallback: str | None = None
    for candidate in (*security_candidates, *oidc_candidates, *api_key_candidates):
        if isinstance(candidate, str) and candidate.strip():
            if candidate in simulated_placeholders:
                if simulated_fallback is None:
                    simulated_fallback = candidate
                continue
            return candidate
    wrapped_sync = _safe_context_attr(sdk, "_sync_sdk")
    if wrapped_sync is not None and wrapped_sync is not sdk:
        wrapped_key = extract_sdk_security_key(wrapped_sync)
        if wrapped_key is not None:
            return wrapped_key
    return simulated_fallback


def extract_sdk_profile(sdk: Any) -> str | None:
    """Extract a validated profile name from an SDK or client instance, if present."""
    if sdk is None:
        return None
    cfg = _safe_context_attr(sdk, "config")
    candidates = (
        _safe_context_attr(sdk, "profile"),
        _safe_context_attr(cfg, "profile"),
        _safe_context_attr(_safe_context_attr(sdk, "_client"), "profile"),
        _safe_context_attr(_safe_context_attr(sdk, "client"), "profile"),
    )
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return _validate_profile_value(candidate.strip())
    wrapped_sync = _safe_context_attr(sdk, "_sync_sdk")
    if wrapped_sync is not None and wrapped_sync is not sdk:
        return extract_sdk_profile(wrapped_sync)
    return None


_MISSING = object()


def _has_profile_attr(obj: Any) -> bool:
    """Return True if *obj* exposes a ``profile`` attribute without spawning child mocks."""
    if obj is None:
        return False
    if isinstance(obj, NonCallableMock):
        try:
            obj_dict = object.__getattribute__(obj, "__dict__")
        except AttributeError:
            return False
        return "profile" in obj_dict
    return inspect.getattr_static(obj, "profile", _MISSING) is not _MISSING


def _is_bare_client_or_endpoint(obj: Any) -> bool:
    """Return True if *obj* is a bare transport client or an endpoint instance."""
    base_client_mod = sys.modules.get("imednet.core.base_client")
    if base_client_mod is not None:
        base_client_cls = getattr(base_client_mod, "BaseClient", None)
        if isinstance(base_client_cls, type) and isinstance(obj, base_client_cls):
            return True
    endpoint_mod = sys.modules.get("imednet.core.endpoint.abc")
    if endpoint_mod is not None:
        endpoint_cls = getattr(endpoint_mod, "EndpointABC", None)
        if isinstance(endpoint_cls, type) and isinstance(obj, endpoint_cls):
            return True
    return False


def _has_sdk_profile_surface(obj: Any, *, _seen: set[int] | None = None) -> bool:
    """Return True if *obj* exposes an SDK profile surface (rather than an endpoint or bare client)."""
    if obj is None or _is_bare_client_or_endpoint(obj):
        return False
    seen = _seen if _seen is not None else set()
    obj_id = id(obj)
    if obj_id in seen:
        return False
    seen.add(obj_id)

    if _has_profile_attr(obj):
        return True
    cfg = _safe_context_attr(obj, "config")
    if _has_profile_attr(cfg):
        return True
    wrapped_sync = _safe_context_attr(obj, "_sync_sdk")
    if wrapped_sync is not None and wrapped_sync is not obj:
        return _has_sdk_profile_surface(wrapped_sync, _seen=seen)
    return False


@contextmanager
def sdk_governance_context(sdk: Any) -> Iterator[None]:
    """Bind normalized ``base_url``, ``security_key``, and ``profile`` context from *sdk*."""
    resolved_base = extract_sdk_base_url(sdk)
    resolved_sec = extract_sdk_security_key(sdk)
    resolved_profile = extract_sdk_profile(sdk)
    bind_profile = resolved_profile is not None or _has_sdk_profile_surface(sdk)
    token_base: contextvars.Token[str | None] | None = None
    token_sec: contextvars.Token[str | None] | None = None
    token_profile: contextvars.Token[str | None] | None = None
    try:
        if resolved_base is not None:
            token_base = set_base_url_context(resolved_base)
        if resolved_sec is not None:
            token_sec = set_security_key_context(resolved_sec)
        if bind_profile:
            token_profile = set_profile_context(resolved_profile)
        yield
    finally:
        if token_profile is not None:
            reset_profile_context(token_profile)
        if token_sec is not None:
            reset_security_key_context(token_sec)
        if token_base is not None:
            reset_base_url_context(token_base)


def set_strict_mode_context(strict_mode: bool) -> contextvars.Token[bool | None]:
    """Set the active strict validation mode for the current thread/task context."""
    return _active_strict_mode.set(strict_mode)


def reset_strict_mode_context(token: contextvars.Token[bool | None]) -> None:
    """Reset the active strict validation mode using a token from :func:`set_strict_mode_context`."""
    _active_strict_mode.reset(token)


_DEFAULT_ENVIRON = os.environ
_ENVIRON_DATA: dict[Any, Any] | None = getattr(_DEFAULT_ENVIRON, "_data", None)
_STRICT_ENV_KEY = "IMEDNET_STRICT_MODE"
_ENCODED_STRICT_KEY: Any = (
    _DEFAULT_ENVIRON.encodekey(_STRICT_ENV_KEY)
    if hasattr(_DEFAULT_ENVIRON, "encodekey")
    else _STRICT_ENV_KEY
)
_STRICT_ENV_CACHE: dict[Any, bool] = {}


def is_strict_mode() -> bool:
    """Return whether strict validation mode is enabled in the active context or environment."""
    active = _active_strict_mode.get()
    if active is not None:
        return active
    env = os.environ
    if env is _DEFAULT_ENVIRON and _ENVIRON_DATA is not None:
        raw = _ENVIRON_DATA.get(_ENCODED_STRICT_KEY)
        if raw is None:
            return False
        cached = _STRICT_ENV_CACHE.get(raw)
        if cached is not None:
            return cached
        decoded = _DEFAULT_ENVIRON.decodevalue(raw)
        val = parse_bool(decoded, strict=False)
        if len(_STRICT_ENV_CACHE) > 32:
            _STRICT_ENV_CACHE.clear()
        _STRICT_ENV_CACHE[raw] = val
        return val

    raw_str = env.get(_STRICT_ENV_KEY)
    if raw_str is None:
        return False
    cached = _STRICT_ENV_CACHE.get(raw_str)
    if cached is not None:
        return cached
    val = parse_bool(raw_str, strict=False)
    if len(_STRICT_ENV_CACHE) > 32:
        _STRICT_ENV_CACHE.clear()
    _STRICT_ENV_CACHE[raw_str] = val
    return val


@contextmanager
def strict_mode_context(strict_mode: bool) -> Iterator[None]:
    """Temporarily set the active strict validation mode for the current thread/task context."""
    token = set_strict_mode_context(strict_mode)
    try:
        yield
    finally:
        reset_strict_mode_context(token)


def clear_study_context() -> None:
    """Clear the active study key for the current thread/task context."""
    _active_study.set(None)


def get_study_context() -> str | None:
    """Get the current study key for the active thread/task context."""
    return _active_study.get()


def get_current_study() -> str:
    """Get the current study key or raise when no study context is set."""
    study = _active_study.get()
    if not study:
        raise ConfigurationError(
            "No study key provided. You must either pass 'study_key' explicitly "
            "to the endpoint method or set it using ImednetSDK.study_context(...)."
        )
    return study


_UNSET_ARG: Any = object()


def require_bound_argument(value: Any, *, name: str, method: str) -> Any:
    """Validate that an optional-positional argument was bound by the caller."""
    if value is _UNSET_ARG:
        raise TypeError(f"{method}() missing 1 required argument: '{name}'")
    return value


@overload
def resolve_study_key(
    study_key: Any = None,
    *,
    requires_study_key: Literal[True] = True,
    allow_missing: Literal[False] = False,
    validate: bool = True,
    default_study_key: str | None = None,
    profile: str | None = None,
) -> str: ...


@overload
def resolve_study_key(
    study_key: Any = None,
    *,
    requires_study_key: bool = True,
    allow_missing: bool = False,
    validate: bool = True,
    default_study_key: str | None = None,
    profile: str | None = None,
) -> str | None: ...


def resolve_study_key(  # noqa: PLR0913
    study_key: Any = None,
    *,
    requires_study_key: bool = True,
    allow_missing: bool = False,
    validate: bool = True,
    default_study_key: str | None = None,
    profile: str | None = None,
) -> str | None:
    """Resolve and validate a study key from explicit arg, active context, SDK default, or env.

    Precedence when ``requires_study_key`` is ``True``:
    1. Explicit ``study_key`` argument
    2. Active ``_active_study`` ContextVar (:func:`get_study_context`)
    3. ``default_study_key`` (e.g. from SDK ``Config.default_study_key`` / profile)
    4. ``IMEDNET_STUDY_KEY`` environment variable
    5. Scoped ``.env`` ``IMEDNET_STUDY_KEY`` (only in unprofiled mode)

    When ``requires_study_key`` is ``False``, ambient study context, SDK defaults,
    and environment variables are never consulted so study-independent endpoints remain exempt.
    """
    if requires_study_key:
        candidate: Any = study_key
        if candidate is None:
            candidate = get_study_context()
        if candidate is None and isinstance(default_study_key, str) and default_study_key.strip():
            candidate = default_study_key.strip()
        if candidate is None:
            env_study = os.getenv("IMEDNET_STUDY_KEY")
            if isinstance(env_study, str) and env_study.strip():
                candidate = env_study.strip()
        if candidate is None:
            from imednet.profiles import resolve_profile_aware_study_key

            candidate = resolve_profile_aware_study_key(
                profile=profile,
                include_registry=False,
            )
        if candidate is None:
            if allow_missing:
                return None
            raise ConfigurationError(
                "No study key provided. You must either pass 'study_key' explicitly "
                "to the endpoint method, set it using ImednetSDK.study_context(...), "
                "configure default_study_key/profile, or set IMEDNET_STUDY_KEY."
            )
        if validate:
            validate_path_segment(candidate, name="study_key")
        return candidate if isinstance(candidate, str) else str(candidate)

    if study_key is None:
        return None

    if isinstance(study_key, (list, tuple, set, frozenset)):
        if validate:
            for item in study_key:
                validate_path_segment(item, name="study_key")
        return None

    if validate:
        validate_path_segment(study_key, name="study_key")
    return study_key if isinstance(study_key, str) else str(study_key)


@contextmanager
def study_context(study_key: str) -> Iterator[None]:
    """Temporarily set the active study key for the current thread/task context."""
    token = set_study_context(study_key)
    try:
        yield
    finally:
        reset_study_context(token)


def resolve_active_study_sensitivity_registry(
    study_key: str | None = None,
    *,
    status: Any = None,
    sdk: Any = None,
) -> Any:
    """Resolve the active Study's :class:`SensitivityRegistry`, falling back to the global registry."""
    from collections.abc import Mapping
    from importlib import import_module

    security_mod = import_module("imednet.utils.security")  # nosem
    global_reg = security_mod.global_sensitivity_registry

    candidate_key = study_key
    if not candidate_key and status is not None:
        if isinstance(status, Mapping):
            raw_sk = status.get("study_key") or status.get("studyKey")
        else:
            raw_sk = _safe_context_attr(status, "study_key") or _safe_context_attr(
                status, "studyKey"
            )
        if isinstance(raw_sk, str) and raw_sk.strip():
            candidate_key = raw_sk.strip()
    if not candidate_key:
        candidate_key = get_study_context()

    if not isinstance(candidate_key, str) or not candidate_key.strip():
        return global_reg

    cleaned_key = candidate_key.strip()
    try:
        enrichment_mod = import_module("imednet.integrations.enrichment")  # nosem
        resolve_cfg = enrichment_mod.resolve_study_configuration
        if sdk is not None:
            with sdk_governance_context(sdk):
                cfg = resolve_cfg(cleaned_key)
        else:
            cfg = resolve_cfg(cleaned_key)
        if cfg is not None and cfg.phi_fields:
            return security_mod.build_study_sensitivity_registry(cfg.phi_fields)
    except Exception:
        return global_reg
    return global_reg


_active_simulated_record_keywords: contextvars.ContextVar[list[list[Any] | None] | None] = (
    contextvars.ContextVar("active_simulated_record_keywords", default=None)
)


def extract_sequence_keywords(records_data: Any) -> list[list[Any] | None] | None:
    """Extract per-item ``keywords`` lists from mapping sequences for simulation subject tagging."""
    from collections.abc import Mapping, Sequence

    if not isinstance(records_data, Sequence) or isinstance(records_data, (str, bytes, bytearray)):
        return None
    extracted: list[list[Any] | None] = []
    has_any = False
    for item in records_data:
        if isinstance(item, Mapping):
            raw_kw = item.get("keywords")
            if isinstance(raw_kw, list) and raw_kw:
                extracted.append(list(raw_kw))
                has_any = True
                continue
        extracted.append(None)
    return extracted if has_any else None


def get_simulated_record_keywords_context() -> list[list[Any] | None] | None:
    """Return active per-item simulated enrollment keywords for the current execution context."""
    return _active_simulated_record_keywords.get()


@contextmanager
def simulated_record_keywords_context(
    keywords: list[list[Any] | None] | None,
) -> Iterator[None]:
    """Bind per-item simulated enrollment keywords without mutating canonical wire JSON."""
    if keywords is None:
        yield
        return
    token = _active_simulated_record_keywords.set(keywords)
    try:
        yield
    finally:
        _active_simulated_record_keywords.reset(token)
