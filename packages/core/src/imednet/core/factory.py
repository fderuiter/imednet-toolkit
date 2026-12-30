"""Factory for creating HTTP clients.

This module encapsulates the creation logic for `Client` and `AsyncClient`,
handling authentication, configuration, and retry policies.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from imednet.auth.api_key import ApiKeyAuth
from imednet.auth.strategy import AuthStrategy
from imednet.config import Config
from imednet.core.retry import RetryConfig

if TYPE_CHECKING:
    from imednet.core.async_client import AsyncClient
    from imednet.core.client import Client


def _is_simulation_transport(transport: Any) -> bool:
    """Return True when *transport* is a SimulationTransport instance."""
    if transport is None:
        return False
    from imednet.simulation.transport import SimulationTransport

    return isinstance(transport, SimulationTransport)


def _default_auth(
    config: Config, *, has_transport: bool = False, is_simulation: bool = False
) -> AuthStrategy:
    """Resolve the existing OIDC-before-key default policy once."""
    if config.oidc_token:
        from imednet.auth.oidc import build_oidc_auth

        return build_oidc_auth(
            config.oidc_token,
            api_key=config.api_key,
            security_key=config.security_key,
            verification=config.oidc_verification,
            allow_env_fallback=False,
            credential_source=config.credential_source,
        )
    if is_simulation:
        return ApiKeyAuth(
            config.api_key or "SIMULATED_KEY",
            config.security_key or "SIMULATED_KEY",
        )
    if has_transport and (not config.api_key or not config.security_key):
        return ApiKeyAuth(config.api_key or "", config.security_key or "")
    if not config.api_key and not config.security_key:
        raise ValueError("API key and security key are required")
    if not config.api_key:
        raise ValueError("API key is required")
    if not config.security_key:
        raise ValueError("Security key is required")
    return ApiKeyAuth(config.api_key, config.security_key)


class ClientFactory:
    """Factory for creating API clients."""

    @staticmethod
    def create_client(
        config: Config,
        timeout: float | None = None,
        retry_config: RetryConfig | None = None,
        transport: Any = None,
        auth: AuthStrategy | None = None,
    ) -> Client:
        """Create a synchronous client."""
        from imednet.core.client import Client

        if transport is None and config.simulation_mode:
            from imednet.simulation import create_simulation_transport

            transport = create_simulation_transport()
        if auth is None:
            auth = _default_auth(
                config,
                has_transport=transport is not None,
                is_simulation=config.simulation_mode or _is_simulation_transport(transport),
            )
        effective_timeout = config.timeout if timeout is None else timeout
        client = Client(
            timeout=effective_timeout,
            retry_config=retry_config,
            auth=auth,
            transport=transport,
            config=config,
        )
        client.auth = auth
        return client

    @staticmethod
    def create_async_client(
        config: Config,
        timeout: float | None = None,
        retry_config: RetryConfig | None = None,
        transport: Any = None,
        auth: AuthStrategy | None = None,
    ) -> AsyncClient:
        """Create an asynchronous client."""
        from imednet.core.async_client import AsyncClient

        if transport is None and config.simulation_mode:
            from imednet.simulation import create_simulation_transport

            transport = create_simulation_transport()
        if auth is None:
            auth = _default_auth(
                config,
                has_transport=transport is not None,
                is_simulation=config.simulation_mode or _is_simulation_transport(transport),
            )
        effective_timeout = config.timeout if timeout is None else timeout
        async_client = AsyncClient(
            timeout=effective_timeout,
            retry_config=retry_config,
            auth=auth,
            transport=transport,
            config=config,
        )
        async_client.auth = auth
        return async_client
