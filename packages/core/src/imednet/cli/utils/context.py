"""CLI context and SDK initialization helpers."""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from imednet.config import load_config
from imednet.utils.validators import parse_bool

from .output import Status, console, print_error
from .terminal import SIMULATION_MODE_ENV

if TYPE_CHECKING:
    import httpx

    from imednet.sdk import ImednetSDK

_OFFLINE_DRY_RUN_CTX: ContextVar[bool] = ContextVar("imednet_offline_dry_run", default=False)


def is_offline_schema_dry_run(*, dry_run: bool, schema_source: str | None) -> bool:
    """Return True when ``--dry-run`` is paired with a local ``--schema`` path."""
    if not dry_run or not schema_source:
        return False
    normalized = schema_source.strip()
    return bool(normalized) and normalized.lower() != "api"


@contextmanager
def offline_dry_run_context(enabled: bool = False) -> Iterator[None]:
    """Mark the active CLI invocation as an offline schema dry-run requiring zero credentials."""
    if not enabled:
        yield
        return
    token = _OFFLINE_DRY_RUN_CTX.set(True)
    try:
        yield
    finally:
        _OFFLINE_DRY_RUN_CTX.reset(token)


def _forbid_offline_http(request: httpx.Request) -> httpx.Response:
    raise RuntimeError(
        f"Unexpected HTTP request during offline --dry-run: {request.method} {request.url}"
    )


def _load_sdk_cls() -> type[ImednetSDK]:
    """Import and cache ImednetSDK in module globals on first access."""
    from imednet.sdk import ImednetSDK

    globals()["ImednetSDK"] = ImednetSDK
    return ImednetSDK


if not TYPE_CHECKING:

    def __getattr__(name: str) -> Any:
        """Lazily load ImednetSDK on demand while supporting module-level mock patching."""
        if name == "ImednetSDK":
            return _load_sdk_cls()
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


@contextmanager
def simulation_mode_context(enabled: bool = False) -> Iterator[None]:
    """Temporarily enable ``IMEDNET_SIMULATION_MODE`` and restore prior environment on exit."""
    if not enabled:
        yield
        return
    previous = os.environ.get(SIMULATION_MODE_ENV)
    os.environ[SIMULATION_MODE_ENV] = "1"
    try:
        yield
    finally:
        if previous is not None:
            os.environ[SIMULATION_MODE_ENV] = previous
        else:
            os.environ.pop(SIMULATION_MODE_ENV, None)


def _format_config_error(exc: ValueError) -> str:
    from imednet.errors.validation import ConfigurationError

    from .._redaction import redact_cli_secrets

    cli_tip = "Tip: Pass --simulation or set IMEDNET_SIMULATION_MODE=true for offline simulation."
    if isinstance(exc, ConfigurationError):
        base = redact_cli_secrets(exc.message.strip())
        hint = redact_cli_secrets(exc.hint.strip()) if exc.hint else ""
        if base and hint:
            return f"Error: {hint} ({base})\n{cli_tip}"
        if hint:
            return f"Error: {hint}\n{cli_tip}"
        if base:
            return f"Error: {base}\n{cli_tip}"
    detail = redact_cli_secrets(str(exc))
    return f"Error: {detail}. {cli_tip}"


def get_sdk() -> ImednetSDK:
    """Initialize and return the SDK instance using :func:`load_config`."""
    sdk_cls: type[ImednetSDK]
    if _OFFLINE_DRY_RUN_CTX.get() and not parse_bool(
        os.getenv(SIMULATION_MODE_ENV, "false"), strict=False
    ):
        try:
            import httpx

            sdk_cls = globals()["ImednetSDK"] if "ImednetSDK" in globals() else _load_sdk_cls()
            return sdk_cls(
                api_key="offline-dry-run",  # pragma: allowlist secret
                security_key="offline-dry-run",  # pragma: allowlist secret
                transport=httpx.MockTransport(_forbid_offline_http),
            )
        except Exception as exc:  # pragma: no cover - defensive
            from .._redaction import redact_cli_secrets

            print_error(f"Error initializing SDK: {redact_cli_secrets(str(exc))}")
            sys.exit(1)

    try:
        config = load_config()
    except ValueError as exc:
        print_error(_format_config_error(exc))
        sys.exit(1)

    from .._redaction import (
        _extract_config_secrets,
        cli_secret_context,
        redact_cli_secrets,
        register_cli_secret_env_vars,
        set_active_profile_secrets,
    )

    if config.profile:
        from contextlib import suppress

        from imednet.profiles import load_config_registry

        with suppress(Exception):
            active_profile = load_config_registry().get(config.profile)
            if active_profile is not None:
                register_cli_secret_env_vars(*active_profile.secret_env_vars)

    config_secrets = _extract_config_secrets(config)
    set_active_profile_secrets(*config_secrets)

    with cli_secret_context(*config_secrets):
        try:
            sdk_cls = globals()["ImednetSDK"] if "ImednetSDK" in globals() else _load_sdk_cls()
            return sdk_cls(config=config)
        except Exception as exc:  # pragma: no cover - defensive
            print_error(f"Error initializing SDK: {redact_cli_secrets(str(exc))}")
            sys.exit(1)


@contextmanager
def fetching_status(name: str, study_key: str | None = None) -> Iterator[Status]:
    """Context manager to show a spinner while fetching data."""
    if study_key:  # noqa: SIM108
        msg = f"Fetching {name} for study '{study_key}'..."
    else:
        msg = f"Fetching {name}..."
    with console.status(msg) as status:
        yield status


_UNPATCHED_EXPORTS: dict[str, Any] = {
    "fetching_status": fetching_status,
    "get_sdk": get_sdk,
    "simulation_mode_context": simulation_mode_context,
}
