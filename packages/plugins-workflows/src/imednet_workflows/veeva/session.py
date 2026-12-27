"""Opens a connector for a Study, shared by the CLI and the terminal UI."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from imednet.errors import ConfigurationError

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


def environment_credentials() -> VeevaCredentials:
    """Return credentials from the environment, or explain which variables to set."""
    found = VeevaCredentials.from_env()
    if found is None:
        raise ConfigurationError(
            f"Vault credentials are missing. Set {ACCESS_TOKEN_ENV}, "
            f"or both {USERNAME_ENV} and {PASSWORD_ENV}."
        )
    return found


def open_connector(
    study_key: str,
    source: SourceData,
    *,
    sdk: Any = None,
    credentials: Callable[[], VeevaCredentials] = environment_credentials,
    config_path: Path | None = None,
) -> VeevaConnector:
    """Connect a Study to its Vault. In simulation mode the Vault is an in-memory one.

    Args:
        study_key: The iMednet Study.
        source: The Study's iMednet data, used to build the simulated Vault.
        sdk: The iMednet SDK, which decides the mapping file and simulation mode.
        credentials: Called only when a real Vault is used.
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
    client = VeevaClient(
        config.vault_dns, config.vault_id, credentials(), api_version=config.api_version
    )
    return VeevaConnector(client, config, state_path=path)
