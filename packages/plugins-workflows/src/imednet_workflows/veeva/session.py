"""Opens a connector for a Study, shared by the CLI and the terminal UI."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from imednet.errors import ConfigurationError
from imednet.spi.cli import VaultLockedError

from .._store_paths import resolve_effective_profile
from .._workflow_helpers import is_simulation_mode_active
from .client import (
    ACCESS_TOKEN_ENV,
    PASSWORD_ENV,
    USERNAME_ENV,
    VeevaClient,
    VeevaCredentials,
)
from .config import load_config, resolve_config_path
from .connector import VeevaConnector
from .planner import SourceData
from .simulation import SimulatedVault, simulated_config
from .stores import VeevaCredentialScope, VeevaStoreOptions, load_stored_veeva_credentials


@dataclass(frozen=True, slots=True)
class VeevaSessionAuth:
    """Credential resolution options for :func:`open_connector`."""

    explicit: VeevaCredentials | Callable[[], VeevaCredentials] | None = None
    on_missing: Callable[[str, int], VeevaCredentials] | None = None
    store_options: VeevaStoreOptions | None = None


def environment_credentials() -> VeevaCredentials:
    """Return credentials from the environment, or explain which variables to set."""
    found = VeevaCredentials.from_env()
    if found is None:
        raise ConfigurationError(
            "Vault credentials are missing. Run 'imednet veeva auth login', or set "
            f"{ACCESS_TOKEN_ENV}, or both {USERNAME_ENV} and {PASSWORD_ENV}."
        )
    return found


def resolve_veeva_credentials(
    host: str,
    vault_id: int,
    *,
    sdk: Any = None,
    explicit: VeevaCredentials | None = None,
    options: VeevaStoreOptions | None = None,
) -> VeevaCredentials | None:
    """Resolve Vault credentials: explicit runtime -> profile-scoped store -> environment."""
    if explicit is not None:
        return explicit
    opts = options or VeevaStoreOptions()
    effective_profile = resolve_effective_profile(opts.profile, sdk=sdk)
    scope = VeevaCredentialScope(profile=effective_profile, host=host, vault_id=vault_id)
    try:
        stored = load_stored_veeva_credentials(scope, options=opts)
    except VaultLockedError:
        env_creds = VeevaCredentials.from_env()
        if env_creds is not None:
            return env_creds
        raise
    if stored is not None:
        return stored
    return VeevaCredentials.from_env()


def open_connector(
    study_key: str,
    source: SourceData,
    *,
    sdk: Any = None,
    credentials: VeevaCredentials | Callable[[], VeevaCredentials] | VeevaSessionAuth | None = None,
    config_path: Path | None = None,
) -> VeevaConnector:
    """Connect a Study to its Vault. In simulation mode the Vault is an in-memory one.

    Args:
        study_key: The iMednet Study.
        source: The Study's iMednet data, used to build the simulated Vault.
        sdk: The iMednet SDK, which decides the mapping file and simulation mode.
        credentials: Explicit runtime credentials, a callable providing them, or a
            :class:`VeevaSessionAuth` bundle with fallback and vault-unlock options.
        config_path: Mapping file to use instead of the default.

    Returns:
        A connector. Call ``connector.client.close()`` when done.
    """
    if is_simulation_mode_active(sdk):
        client = SimulatedVault.for_source(source).client()
        return VeevaConnector(client, simulated_config(study_key), simulated=True)
    path = config_path or resolve_config_path(study_key, sdk=sdk)
    config = load_config(path)
    if config.study_key != study_key:
        raise ConfigurationError(f"The mapping at {path} is for Study '{config.study_key}'.")

    auth = (
        credentials
        if isinstance(credentials, VeevaSessionAuth)
        else VeevaSessionAuth(explicit=credentials)
    )
    resolved_creds: VeevaCredentials | None
    if isinstance(auth.explicit, VeevaCredentials):
        resolved_creds = auth.explicit
    elif callable(auth.explicit):
        resolved_creds = auth.explicit()
    else:
        resolved_creds = resolve_veeva_credentials(
            config.vault_dns,
            config.vault_id,
            sdk=sdk,
            options=auth.store_options,
        )
        if resolved_creds is None:
            if auth.on_missing is not None:
                resolved_creds = auth.on_missing(config.vault_dns, config.vault_id)
            else:
                resolved_creds = environment_credentials()

    client = VeevaClient(
        config.vault_dns, config.vault_id, resolved_creds, api_version=config.api_version
    )
    return VeevaConnector(client, config, state_path=path)
