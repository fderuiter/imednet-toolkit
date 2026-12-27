"""Internal CLI secret registry, collection, and redaction helpers."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from typing import Any

from imednet.utils.security import sanitize_diagnostic_text

_CLI_SECRET_ENV_VARS: tuple[str, ...] = (
    "IMEDNET_API_KEY",
    "IMEDNET_SECURITY_KEY",
    "IMEDNET_OIDC_TOKEN",
    "IMEDNET_OIDC_PUBLIC_KEY",
    "IMEDNET_CONFIG_ENCRYPTION_KEY",
    "IMEDNET_ENCRYPTION_KEY",
    "IMEDNET_VAULT_KEY",
    "IMEDNET_VAULT_PASSPHRASE",
    "IMEDNET_SQL_CONNECTION_STRING",
    "IMEDNET_MONGODB_URI",
    "IMEDNET_NEO4J_PASSWORD",
    "IMEDNET_SNOWFLAKE_PASSWORD",
    "IMEDNET_VEEVA_ACCESS_TOKEN",
    "IMEDNET_VEEVA_PASSWORD",
)
_SIMULATION_PLACEHOLDER_SECRETS: frozenset[str] = frozenset(
    {"simulated_api_key", "simulated_security_key"}
)
_CLI_RUNTIME_SECRETS: ContextVar[tuple[str, ...]] = ContextVar("_CLI_RUNTIME_SECRETS", default=())
_CLI_ACTIVE_PROFILE_SECRETS: ContextVar[tuple[str, ...]] = ContextVar(
    "_CLI_ACTIVE_PROFILE_SECRETS", default=()
)
_CLI_DYNAMIC_SECRET_ENV_VARS: set[str] = set()


def register_cli_secret_env_vars(*var_names: str | None) -> None:
    """Register custom profile secret environment variable names for dynamic CLI redaction."""
    for name in var_names:
        if isinstance(name, str):
            cleaned = name.strip()
            if cleaned:
                _CLI_DYNAMIC_SECRET_ENV_VARS.add(cleaned)


def set_active_profile_secrets(*secrets: str | None) -> None:
    """Record active resolved profile credential values for dynamic CLI/TUI error redaction."""
    cleaned = tuple(
        s
        for s in secrets
        if isinstance(s, str) and s.strip() and s.strip() not in _SIMULATION_PLACEHOLDER_SECRETS
    )
    _CLI_ACTIVE_PROFILE_SECRETS.set(cleaned)


@contextmanager
def preserve_active_profile_secrets() -> Iterator[None]:
    """Save and restore active profile secrets across a scoped CLI command invocation."""
    token = _CLI_ACTIVE_PROFILE_SECRETS.set(_CLI_ACTIVE_PROFILE_SECRETS.get())
    try:
        yield
    finally:
        _CLI_ACTIVE_PROFILE_SECRETS.reset(token)


@contextmanager
def cli_secret_context(*secrets: str | None) -> Iterator[None]:
    """Register transient CLI secret values so error/log redaction scrubs them."""
    additions = tuple(s for s in secrets if isinstance(s, str) and s)
    if not additions:
        yield
        return
    current = _CLI_RUNTIME_SECRETS.get()
    token = _CLI_RUNTIME_SECRETS.set(current + additions)
    try:
        yield
    finally:
        _CLI_RUNTIME_SECRETS.reset(token)


def _collect_profile_secret_env_vars() -> set[str]:
    """Collect custom ``*_env`` secret variable names from registered and configured profiles."""
    env_vars: set[str] = set(_CLI_DYNAMIC_SECRET_ENV_VARS)
    with suppress(Exception):
        from imednet.profiles import load_config_registry

        config_registry = load_config_registry()
        for cfg_profile in config_registry.profiles.values():
            env_vars.update(cfg_profile.secret_env_vars)
    with suppress(Exception):
        from .utils.profiles import load_profile_registry

        registry = load_profile_registry(emit_deprecation_warning=False)
        for profile in registry.profiles.values():
            env_vars.update(profile.secret_env_vars)
    return env_vars


def _collect_config_profile_secrets() -> list[str]:
    """Collect non-placeholder credential values stored in ``config.toml`` profiles."""
    secrets: list[str] = []
    with suppress(Exception):
        from imednet.profiles import load_config_registry

        registry = load_config_registry()
        for profile in registry.profiles.values():
            for attr in ("api_key", "security_key", "oidc_token"):
                val = getattr(profile, attr, None)
                if (
                    isinstance(val, str)
                    and val.strip()
                    and val.strip() not in _SIMULATION_PLACEHOLDER_SECRETS
                ):
                    secrets.append(val)
    return secrets


def _extract_config_secrets(cfg: Any) -> list[str]:
    """Extract active non-placeholder credential strings from a ``Config``-like object."""
    if cfg is None:
        return []
    is_sim = getattr(cfg, "simulation_mode", False) is True
    secrets: list[str] = []
    for attr in ("api_key", "security_key", "oidc_token"):
        val = getattr(cfg, attr, None)
        if not isinstance(val, str) or not val.strip():
            continue
        if is_sim and val.strip() in _SIMULATION_PLACEHOLDER_SECRETS:
            continue
        secrets.append(val)
    oidc_verification = getattr(cfg, "oidc_verification", None)
    oidc_public_key = getattr(oidc_verification, "public_key", None)
    if isinstance(oidc_public_key, str) and oidc_public_key.strip():
        secrets.append(oidc_public_key)
    return secrets


def _extract_sdk_config_secrets(sdk: Any) -> list[str]:
    """Extract active non-placeholder credential strings from ``sdk.config`` or ``sdk.client.config``."""
    if sdk is None:
        return []
    sdk_config = getattr(sdk, "config", None) or getattr(
        getattr(sdk, "client", None), "config", None
    )
    return _extract_config_secrets(sdk_config)


def _collect_cli_secret_values(*, sdk: Any = None) -> list[str]:
    """Return active CLI secret values from environment, dotenv, profile, SDK config, and runtime context."""
    from imednet.config import get_dotenv_context

    secret_values: list[str] = []
    env_vars: list[str] = list(_CLI_SECRET_ENV_VARS)
    for dynamic_var in sorted(_collect_profile_secret_env_vars()):
        if dynamic_var not in env_vars:
            env_vars.append(dynamic_var)
    dotenv_values = get_dotenv_context()
    for env_var in env_vars:
        val = os.environ.get(env_var)
        if val:
            secret_values.append(val)
        dotenv_val = dotenv_values.get(env_var)
        if dotenv_val:
            secret_values.append(dotenv_val)
    secret_values.extend(_CLI_RUNTIME_SECRETS.get())
    secret_values.extend(_CLI_ACTIVE_PROFILE_SECRETS.get())
    secret_values.extend(_collect_config_profile_secrets())
    secret_values.extend(_extract_sdk_config_secrets(sdk))
    return sorted(set(secret_values), key=len, reverse=True)


def _redact_env_and_runtime_secrets(msg: str, *, sdk: Any = None) -> str:
    """Replace active environment, profile, SDK config, and runtime CLI secrets with ``********``."""
    redacted = msg
    for val in _collect_cli_secret_values(sdk=sdk):
        if val in redacted:
            redacted = redacted.replace(val, "********")
        stripped = val.strip()
        if stripped and stripped in redacted:
            redacted = redacted.replace(stripped, "********")
    return redacted


def redact_cli_secrets(msg: str, *, sdk: Any = None) -> str:
    """Redact environment secrets, credentials, and inline clinical PHI from CLI messages."""
    from imednet.core.context import resolve_active_study_sensitivity_registry

    redacted = _redact_env_and_runtime_secrets(msg, sdk=sdk)
    registry = resolve_active_study_sensitivity_registry(sdk=sdk)
    return sanitize_diagnostic_text(redacted, registry=registry)
