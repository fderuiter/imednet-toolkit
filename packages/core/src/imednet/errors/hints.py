"""Shared recovery hints for SDK and CLI errors."""

from __future__ import annotations

from typing import Literal

MissingCredentialKind = Literal["both", "api_key", "security_key"]

_CONFIG_HINT_BOTH = (
    "IMEDNET_API_KEY and IMEDNET_SECURITY_KEY environment variables must be set. "
    "Alternatively, run `imednet auth login`, set IMEDNET_OIDC_TOKEN, or enable "
    "simulation_mode=True (IMEDNET_SIMULATION_MODE=true)."
)
_CONFIG_HINT_API_KEY = (
    "IMEDNET_API_KEY environment variable must be set alongside IMEDNET_SECURITY_KEY. "
    "Alternatively, run `imednet auth login`, set IMEDNET_OIDC_TOKEN, or enable "
    "simulation_mode=True (IMEDNET_SIMULATION_MODE=true)."
)
_CONFIG_HINT_SECURITY_KEY = (
    "IMEDNET_SECURITY_KEY environment variable must be set alongside IMEDNET_API_KEY. "
    "Alternatively, run `imednet auth login`, set IMEDNET_OIDC_TOKEN, or enable "
    "simulation_mode=True (IMEDNET_SIMULATION_MODE=true)."
)

AUTHENTICATION_RECOVERY_HINT = (
    "Verify your stored credentials (`imednet auth status` / `imednet auth login`) "
    "or IMEDNET_API_KEY and IMEDNET_SECURITY_KEY (or IMEDNET_OIDC_TOKEN) "
    "and confirm they have not expired."
)
AUTHORIZATION_RECOVERY_HINT = (
    "Verify that your account or API key has permission to access this study or resource."
)
NOT_FOUND_RECOVERY_HINT = (
    "Verify that the study key, resource identifier, and IMEDNET_BASE_URL are correct."
)
RATE_LIMIT_RECOVERY_HINT = (
    "Wait a moment before retrying, or reduce request concurrency and batch size."
)
NETWORK_RECOVERY_HINT = (
    "Check your network connection, DNS/proxy settings, and IMEDNET_BASE_URL, then retry."
)
CIRCUIT_BREAKER_RECOVERY_HINT = (
    "The API circuit breaker is open due to recent failures. "
    "Wait for the cooldown period before retrying."
)


def resolve_config_recovery_hint(missing: MissingCredentialKind = "both") -> str:
    """Return an actionable recovery hint for missing credential configuration."""
    if missing == "api_key":
        return _CONFIG_HINT_API_KEY
    if missing == "security_key":
        return _CONFIG_HINT_SECURITY_KEY
    return _CONFIG_HINT_BOTH


def resolve_http_recovery_hint(
    status_code: int | None,
    *,
    retry_after: float | None = None,
) -> str | None:
    """Return an actionable recovery hint for common HTTP error status codes."""
    if status_code == 401:
        return AUTHENTICATION_RECOVERY_HINT
    if status_code == 403:
        return AUTHORIZATION_RECOVERY_HINT
    if status_code == 404:
        return NOT_FOUND_RECOVERY_HINT
    if status_code == 429:
        if retry_after is not None and retry_after > 0:
            return f"Wait {retry_after:g}s before retrying, or reduce request concurrency."
        return RATE_LIMIT_RECOVERY_HINT
    return None


def resolve_recovery_hint(error: BaseException) -> str | None:
    """Resolve the best recovery hint for an SDK or transport exception."""
    explicit_hint = getattr(error, "hint", None)
    if isinstance(explicit_hint, str) and explicit_hint.strip():
        return explicit_hint.strip()

    from .api import (
        AuthenticationError,
        AuthorizationError,
        NotFoundError,
        RateLimitError,
    )
    from .network import CircuitBreakerError, RequestError

    retry_after = getattr(error, "retry_after", None)
    parsed_retry = retry_after if isinstance(retry_after, (int, float)) else None

    if isinstance(error, AuthenticationError):
        return AUTHENTICATION_RECOVERY_HINT
    if isinstance(error, AuthorizationError):
        return AUTHORIZATION_RECOVERY_HINT
    if isinstance(error, NotFoundError):
        return NOT_FOUND_RECOVERY_HINT
    if isinstance(error, RateLimitError):
        return resolve_http_recovery_hint(429, retry_after=parsed_retry)
    if isinstance(error, CircuitBreakerError):
        return CIRCUIT_BREAKER_RECOVERY_HINT
    if isinstance(error, RequestError):
        return NETWORK_RECOVERY_HINT

    status_code = getattr(error, "status_code", None)
    if isinstance(status_code, int):
        return resolve_http_recovery_hint(status_code, retry_after=parsed_retry)
    return None
