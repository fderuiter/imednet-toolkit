"""Credential snapshots, read-only sources, and pluggable credential store protocols."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable


@dataclass(frozen=True, repr=False)
class Credentials:
    """A credential snapshot whose representation never includes secret values."""

    api_key: str | None = field(default=None, repr=False)
    security_key: str | None = field(default=None, repr=False)
    oidc_token: str | None = field(default=None, repr=False)

    def __repr__(self) -> str:
        """Return only a redacted description."""
        return "Credentials(<redacted>)"


@runtime_checkable
class CredentialSource(Protocol):
    """Read a caller-owned credential snapshot; None permits environment fallback."""

    def get_credentials(self) -> Credentials | None:
        """Return current credentials without logging or persisting their contents."""
        ...


@runtime_checkable
class CredentialStore(CredentialSource, Protocol):
    """Pluggable credential store supporting read, write, clear, and redacted repr."""

    def set_credentials(self, credentials: Credentials) -> None:
        """Persist or replace the stored credential snapshot."""
        ...

    def clear(self) -> None:
        """Delete any stored credentials from this store."""
        ...

    def __repr__(self) -> str:
        """Return a redacted description that never includes secret values."""
        ...


class MemoryCredentialStore:
    """Caller-owned ephemeral store, with explicit overwrite and deletion.

    Reads return immutable snapshots. Clearing drops this store's reference;
    Python does not guarantee zeroization of strings or revoke existing clients.
    """

    def __init__(self, credentials: Credentials | None = None) -> None:
        """Initialize a store without reading the environment or touching disk."""
        self._credentials = credentials

    def get_credentials(self) -> Credentials | None:
        """Return the current immutable snapshot."""
        return self._credentials

    def set_credentials(self, credentials: Credentials) -> None:
        """Replace the snapshot for future client construction."""
        self._credentials = credentials

    def clear(self) -> None:
        """Delete this store's snapshot without changing existing clients."""
        self._credentials = None

    def __repr__(self) -> str:
        """Return a description without exposing the snapshot."""
        return "MemoryCredentialStore(<redacted>)"
