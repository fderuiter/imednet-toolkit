"""Pluggable persistent credential store backends (OS keyring and encrypted vault)."""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import secrets
import stat
import sys
from pathlib import Path
from typing import Any

from imednet.auth.credentials import Credentials, CredentialStore
from imednet.errors.validation import ConfigurationError

CREDENTIAL_BACKEND_ENV = "IMEDNET_CREDENTIAL_BACKEND"
VAULT_PATH_ENV = "IMEDNET_VAULT_PATH"
VAULT_KEY_ENV = "IMEDNET_VAULT_KEY"
VAULT_PASSPHRASE_ENV = "IMEDNET_VAULT_PASSPHRASE"  # noqa: S105

DEFAULT_KEYRING_SERVICE = "imednet-toolkit"
DEFAULT_KEYRING_ACCOUNT = "default"
_PBKDF2_ITERATIONS = 600_000
_MIN_PBKDF2_ITERATIONS = 100_000
_VALID_BACKENDS = ("auto", "keyring", "vault", "none")

__all__ = [
    "CREDENTIAL_BACKEND_ENV",
    "DEFAULT_KEYRING_ACCOUNT",
    "DEFAULT_KEYRING_SERVICE",
    "VAULT_KEY_ENV",
    "VAULT_PASSPHRASE_ENV",
    "VAULT_PATH_ENV",
    "EncryptedFileCredentialStore",
    "KeyringCredentialStore",
    "default_vault_path",
    "resolve_credential_store",
]


def default_vault_path() -> Path:
    """Return the default path for the encrypted local credential vault."""
    env_path = os.getenv(VAULT_PATH_ENV, "").strip()
    if env_path:
        return Path(env_path).expanduser()
    if sys.platform == "win32":
        appdata = os.getenv("APPDATA", "").strip()
        if appdata:
            return Path(appdata) / "imednet" / "credentials.enc"
    xdg_config = os.getenv("XDG_CONFIG_HOME", "").strip()
    if xdg_config:
        return Path(xdg_config).expanduser() / "imednet" / "credentials.enc"
    return Path.home() / ".config" / "imednet" / "credentials.enc"


def _serialize_credentials(credentials: Credentials) -> str:
    """Serialize a :class:`Credentials` snapshot to a compact JSON string."""
    payload: dict[str, str] = {}
    if credentials.api_key is not None:
        payload["api_key"] = credentials.api_key
    if credentials.security_key is not None:
        payload["security_key"] = credentials.security_key
    if credentials.oidc_token is not None:
        payload["oidc_token"] = credentials.oidc_token
    return json.dumps(payload, separators=(",", ":"))


def _deserialize_credentials(raw: str) -> Credentials:
    """Deserialize a JSON string into an immutable :class:`Credentials` snapshot."""
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("Stored credential payload must be a JSON object")
    api_key = data.get("api_key")
    security_key = data.get("security_key")
    oidc_token = data.get("oidc_token")
    if api_key is not None and not isinstance(api_key, str):
        raise ValueError("Stored api_key must be a string")
    if security_key is not None and not isinstance(security_key, str):
        raise ValueError("Stored security_key must be a string")
    if oidc_token is not None and not isinstance(oidc_token, str):
        raise ValueError("Stored oidc_token must be a string")
    return Credentials(
        api_key=api_key,
        security_key=security_key,
        oidc_token=oidc_token,
    )


def _is_usable_keyring_backend(kr: Any) -> bool:
    """Return True when *kr* is an operational OS keyring backend."""
    if kr is None:
        return False
    cls = type(kr)
    mod_name = getattr(cls, "__module__", "")
    cls_name = getattr(cls, "__name__", "")
    if mod_name in {"keyring.backends.fail", "keyring.backends.null"}:
        return False
    if cls_name == "ChainerBackend":
        chained = getattr(kr, "backends", None)
        if chained is not None:
            return any(_is_usable_keyring_backend(b) for b in chained)
    priority = getattr(kr, "priority", 1)
    return not (isinstance(priority, (int, float)) and priority <= 0)


class KeyringCredentialStore:
    """Persistent credential store backed by the native OS keyring."""

    backend_name: str = "keyring"

    def __init__(
        self,
        *,
        service_name: str = DEFAULT_KEYRING_SERVICE,
        account: str = DEFAULT_KEYRING_ACCOUNT,
        backend: Any | None = None,
    ) -> None:
        """Initialize a keyring credential store.

        Args:
            service_name: Keyring service identifier.
            account: Keyring account or profile identifier.
            backend: Optional keyring-compatible backend object (for testing or custom injection).
        """
        self._service_name = service_name
        self._account = account
        self._backend = backend

    @property
    def service_name(self) -> str:
        """Return the configured keyring service name."""
        return self._service_name

    @property
    def account(self) -> str:
        """Return the configured keyring account name."""
        return self._account

    @classmethod
    def is_available(cls, *, backend: Any | None = None) -> bool:
        """Return True when the optional ``keyring`` extra and an OS backend are available."""
        if backend is not None:
            return True
        if importlib.util.find_spec("keyring") is None:
            return False
        try:
            import keyring

            kr = keyring.get_keyring()
            return _is_usable_keyring_backend(kr)
        except Exception:
            return False

    def _resolve_backend(self) -> Any:
        """Return the active keyring backend or raise :class:`ConfigurationError`."""
        if self._backend is not None:
            return self._backend
        try:
            import keyring
        except ImportError:
            raise ConfigurationError(
                "OS keyring backend requires the optional keyring extra. "
                "Install it with: pip install 'imednet[keyring]'"
            ) from None
        try:
            kr = keyring.get_keyring()
        except Exception:
            kr = None
        if not _is_usable_keyring_backend(kr):
            raise ConfigurationError(
                "No operational OS keyring backend is available in this environment."
            )
        return keyring

    def get_credentials(self) -> Credentials | None:
        """Read and deserialize stored credentials from the OS keyring."""
        backend = self._resolve_backend()
        raw = backend.get_password(self._service_name, self._account)
        if not raw:
            return None
        return _deserialize_credentials(raw)

    def set_credentials(self, credentials: Credentials) -> None:
        """Persist *credentials* to the OS keyring."""
        backend = self._resolve_backend()
        payload = _serialize_credentials(credentials)
        backend.set_password(self._service_name, self._account, payload)

    def clear(self) -> None:
        """Delete stored credentials from the OS keyring if present."""
        backend = self._resolve_backend()
        try:
            backend.delete_password(self._service_name, self._account)
        except Exception as exc:
            if type(exc).__name__ == "PasswordDeleteError":
                return
            raise

    def __repr__(self) -> str:
        """Return a redacted description without exposing secret values."""
        return (
            f"KeyringCredentialStore(service_name={self._service_name!r}, "
            f"account={self._account!r}, credentials=<redacted>)"
        )


def _derive_fernet_key_from_passphrase(
    passphrase: str,
    *,
    salt: bytes,
    iterations: int = _PBKDF2_ITERATIONS,
) -> bytes:
    """Derive a URL-safe base64 32-byte Fernet key from *passphrase* and *salt*."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=iterations,
    )
    return base64.urlsafe_b64encode(kdf.derive(passphrase.encode("utf-8")))


class EncryptedFileCredentialStore:
    """Persistent credential store backed by a ``0600`` Fernet-encrypted local file."""

    backend_name: str = "vault"

    def __init__(
        self,
        path: Path | str | None = None,
        *,
        key: str | bytes | None = None,
        passphrase: str | None = None,
    ) -> None:
        """Initialize an encrypted file credential store.

        Args:
            path: Path to the encrypted vault file. Defaults to :func:`default_vault_path`.
            key: Optional Fernet key (or ``IMEDNET_VAULT_KEY`` env var).
            passphrase: Optional passphrase for PBKDF2 key derivation (or ``IMEDNET_VAULT_PASSPHRASE``).
        """
        self._path = Path(path).expanduser() if path is not None else default_vault_path()
        self._key = key
        self._passphrase = passphrase

    @property
    def path(self) -> Path:
        """Return the vault file path."""
        return self._path

    @classmethod
    def is_available(cls) -> bool:
        """Return True when the optional ``cryptography`` extra is installed."""
        return importlib.util.find_spec("cryptography.fernet") is not None

    def _effective_key(self) -> bytes | None:
        raw = self._key if self._key is not None else os.getenv(VAULT_KEY_ENV)
        if raw is None:
            return None
        if isinstance(raw, bytes):
            stripped = raw.strip()
            return stripped or None
        stripped_str = raw.strip()
        return stripped_str.encode("utf-8") if stripped_str else None

    def _effective_passphrase(self) -> str | None:
        raw = self._passphrase if self._passphrase is not None else os.getenv(VAULT_PASSPHRASE_ENV)
        if raw is None:
            return None
        return raw if raw else None

    def has_unlock_material(self) -> bool:
        """Return True when a Fernet key or passphrase is configured."""
        return self._effective_key() is not None or self._effective_passphrase() is not None

    def _resolve_write_material(self) -> tuple[bytes, dict[str, Any]]:
        key_bytes = self._effective_key()
        if key_bytes is not None:
            return key_bytes, {"version": 1, "kdf": "fernet"}
        passphrase = self._effective_passphrase()
        if passphrase is not None:
            salt = secrets.token_bytes(16)
            derived = _derive_fernet_key_from_passphrase(
                passphrase,
                salt=salt,
                iterations=_PBKDF2_ITERATIONS,
            )
            return derived, {
                "version": 1,
                "kdf": "pbkdf2-sha256",
                "iterations": _PBKDF2_ITERATIONS,
                "salt": base64.urlsafe_b64encode(salt).decode("ascii"),
            }
        raise ConfigurationError(
            "Encrypted credential vault requires a key or passphrase "
            f"(set {VAULT_KEY_ENV} or {VAULT_PASSPHRASE_ENV})."
        )

    def _resolve_read_key(self, envelope: dict[str, Any]) -> bytes:
        kdf_name = envelope.get("kdf")
        if kdf_name == "fernet":
            key_bytes = self._effective_key()
            if key_bytes is None:
                raise ConfigurationError(
                    f"Encrypted credential vault requires {VAULT_KEY_ENV} to unlock."
                )
            return key_bytes
        if kdf_name == "pbkdf2-sha256":
            passphrase = self._effective_passphrase()
            if passphrase is None:
                raise ConfigurationError(
                    f"Encrypted credential vault requires {VAULT_PASSPHRASE_ENV} to unlock."
                )
            salt_b64 = envelope.get("salt")
            iterations = envelope.get("iterations", _PBKDF2_ITERATIONS)
            if (
                not isinstance(salt_b64, str)
                or not isinstance(iterations, int)
                or iterations < _MIN_PBKDF2_ITERATIONS
            ):
                raise ValueError("Invalid vault key derivation metadata")
            salt = base64.urlsafe_b64decode(salt_b64.encode("ascii"))
            return _derive_fernet_key_from_passphrase(
                passphrase,
                salt=salt,
                iterations=iterations,
            )
        raise ValueError(f"Unsupported vault KDF: {kdf_name!r}")

    def get_credentials(self) -> Credentials | None:
        """Decrypt and return stored credentials, or ``None`` if the vault does not exist."""
        if not self._path.exists():
            return None
        raw_envelope = self._path.read_text(encoding="utf-8")
        envelope = json.loads(raw_envelope)
        if not isinstance(envelope, dict) or not isinstance(envelope.get("ciphertext"), str):
            raise ValueError("Invalid encrypted credential vault format")
        try:
            from cryptography.fernet import Fernet
        except ImportError:
            raise ConfigurationError(
                "Encrypted vault backend requires the optional crypto extra. "
                "Install it with: pip install 'imednet[crypto]'"
            ) from None
        key_bytes = self._resolve_read_key(envelope)
        plaintext = (
            Fernet(key_bytes).decrypt(envelope["ciphertext"].encode("ascii")).decode("utf-8")
        )
        return _deserialize_credentials(plaintext)

    def set_credentials(self, credentials: Credentials) -> None:
        """Encrypt *credentials* and atomically write the ``0600`` vault file."""
        try:
            from cryptography.fernet import Fernet
        except ImportError:
            raise ConfigurationError(
                "Encrypted vault backend requires the optional crypto extra. "
                "Install it with: pip install 'imednet[crypto]'"
            ) from None
        key_bytes, header = self._resolve_write_material()
        plaintext = _serialize_credentials(credentials).encode("utf-8")
        ciphertext = Fernet(key_bytes).encrypt(plaintext).decode("ascii")
        envelope = {**header, "ciphertext": ciphertext}
        serialized = json.dumps(envelope, separators=(",", ":")) + "\n"

        parent = self._path.parent
        parent.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            os.chmod(parent, 0o700)

        tmp_name = f".{self._path.name}.{secrets.token_hex(8)}.tmp"
        tmp_path = parent / tmp_name
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        fd_owned = False
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                fd_owned = True
                handle.write(serialized)
            if os.name == "posix":
                os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, self._path)
            if os.name == "posix":
                os.chmod(self._path, 0o600)
        except Exception:
            if not fd_owned:
                os.close(fd)
            tmp_path.unlink(missing_ok=True)
            raise

    def clear(self) -> None:
        """Delete the encrypted vault file if it exists."""
        self._path.unlink(missing_ok=True)

    def file_mode_octal(self) -> str | None:
        """Return POSIX permission bits (e.g. ``'0600'``) if the vault file exists."""
        if not self._path.exists():
            return None
        mode = stat.S_IMODE(self._path.stat().st_mode)
        return f"{mode:04o}"

    def __repr__(self) -> str:
        """Return a redacted description without exposing keys or secret values."""
        return f"EncryptedFileCredentialStore(path={str(self._path)!r}, credentials=<redacted>)"


def resolve_credential_store(
    backend: str | None = None,
    *,
    vault_path: Path | str | None = None,
    vault_key: str | bytes | None = None,
    vault_passphrase: str | None = None,
    service_name: str = DEFAULT_KEYRING_SERVICE,
    account: str = DEFAULT_KEYRING_ACCOUNT,
    for_write: bool = False,
) -> CredentialStore | None:
    """Resolve the active persistent :class:`CredentialStore` backend.

    Selects the native OS keyring when available and falls back to the encrypted
    local vault when configured, present on disk, or requested for writing.

    Args:
        backend: Explicit backend override (``auto``, ``keyring``, ``vault``, ``none``).
            Defaults to ``IMEDNET_CREDENTIAL_BACKEND`` or ``auto``.
        vault_path: Optional override for the encrypted vault file path.
        vault_key: Optional Fernet key for the encrypted vault.
        vault_passphrase: Optional passphrase for the encrypted vault.
        service_name: Keyring service name.
        account: Keyring account name.
        for_write: When True in ``auto`` mode, allow selecting the encrypted vault
            even if the vault file does not yet exist.

    Returns:
        A configured :class:`CredentialStore`, or ``None`` when disabled or unavailable.

    Raises:
        ConfigurationError: If an unknown backend name is supplied or an explicitly
            requested backend is unavailable.
    """
    raw_backend = backend if backend is not None else os.getenv(CREDENTIAL_BACKEND_ENV, "auto")
    normalized = (raw_backend or "auto").strip().lower().replace("-", "_")
    if normalized in {"encrypted_file", "file"}:
        normalized = "vault"
    if normalized == "disabled":
        normalized = "none"

    if normalized not in _VALID_BACKENDS:
        allowed = ", ".join(_VALID_BACKENDS)
        raise ConfigurationError(
            f"Invalid credential backend {raw_backend!r}; expected one of: {allowed}"
        )

    if normalized == "none":
        return None

    if normalized == "keyring":
        store = KeyringCredentialStore(service_name=service_name, account=account)
        if not store.is_available():
            raise ConfigurationError(
                "OS keyring backend was explicitly requested but is not available. "
                "Install 'imednet[keyring]' and ensure an OS keyring service is running, "
                "or use '--backend vault'."
            )
        return store

    if normalized == "vault":
        vault_store = EncryptedFileCredentialStore(
            path=vault_path,
            key=vault_key,
            passphrase=vault_passphrase,
        )
        if not vault_store.is_available():
            raise ConfigurationError(
                "Encrypted vault backend was explicitly requested but requires the optional "
                "crypto extra. Install it with: pip install 'imednet[crypto]'"
            )
        return vault_store

    # Auto mode: prefer OS keyring when available, then encrypted vault if present/configured.
    if KeyringCredentialStore.is_available():
        return KeyringCredentialStore(service_name=service_name, account=account)

    vault_store = EncryptedFileCredentialStore(
        path=vault_path,
        key=vault_key,
        passphrase=vault_passphrase,
    )
    if vault_store.is_available() and (
        for_write
        or vault_store.path.exists()
        or vault_store.has_unlock_material()
        or vault_path is not None
    ):
        return vault_store
    return None
