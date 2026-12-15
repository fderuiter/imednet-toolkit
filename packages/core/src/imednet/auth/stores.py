"""Persistent credential store backends (OS keyring and encrypted local vault)."""

from __future__ import annotations

import base64
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Literal

from imednet.auth.credentials import Credentials, CredentialStore
from imednet.errors.validation import ConfigurationError

CREDENTIAL_BACKEND_ENV = "IMEDNET_CREDENTIAL_BACKEND"
VAULT_KEY_ENV = "IMEDNET_VAULT_KEY"
VAULT_PATH_ENV = "IMEDNET_CREDENTIAL_VAULT_PATH"

DEFAULT_KEYRING_SERVICE = "imednet"
DEFAULT_KEYRING_ACCOUNT = "default"
_VAULT_ENVELOPE_VERSION = 1
_PBKDF2_ITERATIONS = 600_000
_VAULT_FILE_MODE = 0o600
_VAULT_DIR_MODE = 0o700

CredentialBackendName = Literal["auto", "keyring", "vault", "none"]

__all__ = [
    "CREDENTIAL_BACKEND_ENV",
    "DEFAULT_KEYRING_ACCOUNT",
    "DEFAULT_KEYRING_SERVICE",
    "VAULT_KEY_ENV",
    "VAULT_PATH_ENV",
    "CredentialBackendName",
    "EncryptedFileCredentialStore",
    "KeyringCredentialStore",
    "default_vault_path",
    "resolve_credential_store",
]


def default_vault_path() -> Path:
    """Return the default path for the encrypted local credential vault."""
    override = os.environ.get(VAULT_PATH_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    xdg_config = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base_dir = Path(xdg_config).expanduser() if xdg_config else (Path.home() / ".config")
    return base_dir / "imednet" / "credentials.vault"


def _serialize_credentials(credentials: Credentials) -> str:
    """Serialize a :class:`Credentials` snapshot to compact JSON."""
    payload: dict[str, str] = {}
    if credentials.api_key is not None and credentials.api_key.strip():
        payload["api_key"] = credentials.api_key.strip()
    if credentials.security_key is not None and credentials.security_key.strip():
        payload["security_key"] = credentials.security_key.strip()
    if credentials.oidc_token is not None and credentials.oidc_token.strip():
        payload["oidc_token"] = credentials.oidc_token.strip()
    return json.dumps(payload, separators=(",", ":"), sort_keys=True)


def _deserialize_credentials(raw: str) -> Credentials | None:
    """Deserialize JSON payload into a :class:`Credentials` snapshot."""
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("Stored credential payload must be a JSON object")
    api_key = data.get("api_key")
    security_key = data.get("security_key")
    oidc_token = data.get("oidc_token")
    for field_name, val in (
        ("api_key", api_key),
        ("security_key", security_key),
        ("oidc_token", oidc_token),
    ):
        if val is not None and not isinstance(val, str):
            raise ValueError(f"Stored credential field '{field_name}' must be a string")
    if api_key is None and security_key is None and oidc_token is None:
        return None
    return Credentials(
        api_key=api_key,
        security_key=security_key,
        oidc_token=oidc_token,
    )


def _import_keyring() -> Any:
    """Lazily import the optional ``keyring`` package."""
    try:
        import keyring
    except ImportError as exc:
        raise ConfigurationError(
            "OS keyring backend requires the optional 'keyring' extra: "
            "install with `pip install 'imednet[keyring]'`."
        ) from exc
    return keyring


def _is_usable_keyring_backend(backend: Any) -> bool:
    """Return True if *backend* is a usable persistent OS keyring backend."""
    if backend is None:
        return False
    cls = type(backend)
    module_name = getattr(cls, "__module__", "") or ""
    cls_name = getattr(cls, "__name__", "") or ""
    if "keyring.backends.fail" in module_name or "keyring.backends.null" in module_name:
        return False
    if cls_name.lower() in {"failkeyring", "nullkeyring", "chainerbackend"}:
        # ChainerBackend delegates to child backends; check if it has any usable child.
        if cls_name.lower() == "chainerbackend":
            backends = getattr(backend, "backends", None)
            if isinstance(backends, (list, tuple)):
                return any(_is_usable_keyring_backend(child) for child in backends)
        return False
    priority = getattr(backend, "priority", None)
    return not (isinstance(priority, (int, float)) and priority <= 0)


class KeyringCredentialStore:
    """Persistent :class:`CredentialStore` backed by the native OS keyring."""

    backend_name: str = "keyring"

    def __init__(
        self,
        *,
        service_name: str = DEFAULT_KEYRING_SERVICE,
        account: str = DEFAULT_KEYRING_ACCOUNT,
        keyring_module: Any = None,
    ) -> None:
        """Initialize an OS keyring credential store.

        Args:
            service_name: Keyring service namespace (defaults to ``"imednet"``).
            account: Keyring account/username key (defaults to ``"default"``).
            keyring_module: Optional injected keyring-compatible module for testing.
        """
        self._service_name = service_name
        self._account = account
        self._keyring_module = keyring_module

    def _get_keyring_module(self) -> Any:
        if self._keyring_module is not None:
            return self._keyring_module
        return _import_keyring()

    @classmethod
    def is_available(cls, *, keyring_module: Any = None) -> bool:
        """Return True when ``keyring`` is installed and has an active OS backend."""
        try:
            kr = keyring_module if keyring_module is not None else _import_keyring()
            get_keyring = getattr(kr, "get_keyring", None)
            if callable(get_keyring):
                return _is_usable_keyring_backend(get_keyring())
            return callable(getattr(kr, "get_password", None)) and callable(
                getattr(kr, "set_password", None)
            )
        except Exception:
            return False

    def get_credentials(self) -> Credentials | None:
        """Read credentials from the OS keyring, returning None when absent."""
        kr = self._get_keyring_module()
        raw = kr.get_password(self._service_name, self._account)
        if raw is None:
            return None
        if not isinstance(raw, str):
            raise ValueError("Keyring returned a non-string credential payload")
        return _deserialize_credentials(raw)

    def set_credentials(self, credentials: Credentials) -> None:
        """Persist credentials in the OS keyring."""
        kr = self._get_keyring_module()
        payload = _serialize_credentials(credentials)
        kr.set_password(self._service_name, self._account, payload)

    def clear(self) -> None:
        """Remove stored credentials from the OS keyring if present."""
        kr = self._get_keyring_module()
        try:
            kr.delete_password(self._service_name, self._account)
        except Exception as exc:
            errors_mod = getattr(kr, "errors", None)
            delete_err = getattr(errors_mod, "PasswordDeleteError", None)
            if delete_err is not None and isinstance(exc, delete_err):
                return
            if type(exc).__name__ == "PasswordDeleteError":
                return
            raise

    def __repr__(self) -> str:
        """Return a redacted description without exposing stored secrets."""
        return "KeyringCredentialStore(<redacted>)"


def _import_fernet() -> tuple[Any, Any]:
    """Lazily import Fernet and InvalidToken from ``cryptography``."""
    try:
        from cryptography.fernet import Fernet, InvalidToken
    except ImportError as exc:
        raise ConfigurationError(
            "Encrypted vault backend requires the optional 'crypto' extra: "
            "install with `pip install 'imednet[crypto]'`."
        ) from exc
    return Fernet, InvalidToken


def _is_raw_fernet_key(secret: str | bytes) -> bytes | None:
    """Return raw Fernet key bytes if *secret* is already a valid 32-byte urlsafe b64 key."""
    raw_bytes = secret.encode("utf-8") if isinstance(secret, str) else secret
    raw_bytes = raw_bytes.strip()
    if len(raw_bytes) != 44:
        return None
    try:
        decoded = base64.urlsafe_b64decode(raw_bytes)
    except Exception:
        return None
    if len(decoded) == 32 and base64.urlsafe_b64encode(decoded) == raw_bytes:
        return raw_bytes
    return None


def _derive_fernet_key_from_passphrase(
    passphrase: str | bytes,
    *,
    salt: bytes,
    iterations: int = _PBKDF2_ITERATIONS,
) -> bytes:
    """Derive a 32-byte urlsafe base64 Fernet key from *passphrase* via PBKDF2-HMAC-SHA256."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

    passphrase_bytes = passphrase.encode("utf-8") if isinstance(passphrase, str) else passphrase
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=iterations,
    )
    return base64.urlsafe_b64encode(kdf.derive(passphrase_bytes))


def _ensure_private_permissions(path: Path, mode: int) -> None:
    """Set POSIX permissions on *path* when supported by the host OS."""
    if os.name == "posix":
        os.chmod(path, mode)


class EncryptedFileCredentialStore:
    """Persistent :class:`CredentialStore` using a ``0600`` Fernet-encrypted local vault."""

    backend_name: str = "vault"

    def __init__(
        self,
        path: Path | str | None = None,
        *,
        vault_key: str | bytes | None = None,
    ) -> None:
        """Initialize an encrypted local vault store.

        Args:
            path: Vault file path (defaults to :func:`default_vault_path`).
            vault_key: Optional Fernet key or passphrase. When omitted, reads
                ``IMEDNET_VAULT_KEY`` from the environment on access.
        """
        self._path = Path(path).expanduser() if path is not None else default_vault_path()
        self._vault_key = vault_key

    @property
    def path(self) -> Path:
        """Return the filesystem path of the encrypted vault file."""
        return self._path

    def exists(self) -> bool:
        """Return True when the encrypted vault file currently exists on disk."""
        return self._path.is_file()

    @classmethod
    def is_available(cls) -> bool:
        """Return True when ``cryptography.fernet`` is installed."""
        try:
            _import_fernet()
            return True
        except ConfigurationError:
            return False

    def _resolve_secret(self) -> str | bytes:
        if self._vault_key is not None:
            if isinstance(self._vault_key, str) and not self._vault_key.strip():
                raise ValueError("Vault unlock key cannot be empty")
            if isinstance(self._vault_key, bytes) and not self._vault_key.strip():
                raise ValueError("Vault unlock key cannot be empty")
            return self._vault_key
        env_key = os.environ.get(VAULT_KEY_ENV, "")
        if env_key.strip():
            return env_key
        raise ValueError(
            f"Encrypted credential vault requires an unlock key ({VAULT_KEY_ENV} is not set)"
        )

    def get_credentials(self) -> Credentials | None:
        """Decrypt and return stored credentials, or None if the vault file does not exist."""
        if not self._path.is_file():
            return None
        fernet_cls, invalid_token_cls = _import_fernet()
        secret = self._resolve_secret()
        envelope = json.loads(self._path.read_text(encoding="utf-8"))
        if not isinstance(envelope, dict) or envelope.get("version") != _VAULT_ENVELOPE_VERSION:
            raise ValueError("Unsupported or corrupted credential vault format")
        kdf_name = envelope.get("kdf")
        ciphertext = envelope.get("ciphertext")
        if not isinstance(ciphertext, str) or not ciphertext:
            raise ValueError("Credential vault is missing ciphertext")

        if kdf_name == "raw-fernet":
            fernet_key = _is_raw_fernet_key(secret)
            if fernet_key is None:
                raise ValueError("Vault requires a valid Fernet key")
        elif kdf_name == "pbkdf2-sha256":
            salt_b64 = envelope.get("salt")
            iterations = envelope.get("iterations")
            if not isinstance(salt_b64, str) or not isinstance(iterations, int) or iterations <= 0:
                raise ValueError("Credential vault KDF metadata is invalid")
            salt = base64.urlsafe_b64decode(salt_b64.encode("ascii"))
            fernet_key = _derive_fernet_key_from_passphrase(
                secret, salt=salt, iterations=iterations
            )
        else:
            raise ValueError("Unsupported credential vault KDF")

        try:
            plaintext = fernet_cls(fernet_key).decrypt(ciphertext.encode("utf-8")).decode("utf-8")
        except invalid_token_cls as exc:
            raise ValueError("Failed to decrypt credential vault") from exc
        return _deserialize_credentials(plaintext)

    def set_credentials(self, credentials: Credentials) -> None:
        """Encrypt and atomically write *credentials* to the ``0600`` vault file."""
        fernet_cls, _ = _import_fernet()
        secret = self._resolve_secret()
        payload = _serialize_credentials(credentials).encode("utf-8")

        raw_key = _is_raw_fernet_key(secret)
        if raw_key is not None:
            token = fernet_cls(raw_key).encrypt(payload).decode("ascii")
            envelope: dict[str, Any] = {
                "version": _VAULT_ENVELOPE_VERSION,
                "kdf": "raw-fernet",
                "ciphertext": token,
            }
        else:
            salt = os.urandom(16)
            derived = _derive_fernet_key_from_passphrase(
                secret,
                salt=salt,
                iterations=_PBKDF2_ITERATIONS,
            )
            token = fernet_cls(derived).encrypt(payload).decode("ascii")
            envelope = {
                "version": _VAULT_ENVELOPE_VERSION,
                "kdf": "pbkdf2-sha256",
                "iterations": _PBKDF2_ITERATIONS,
                "salt": base64.urlsafe_b64encode(salt).decode("ascii"),
                "ciphertext": token,
            }

        parent = self._path.parent
        parent.mkdir(parents=True, exist_ok=True)
        _ensure_private_permissions(parent, _VAULT_DIR_MODE)

        encoded = json.dumps(envelope, indent=2, sort_keys=True) + "\n"
        fd, tmp_name = tempfile.mkstemp(prefix=".credentials.", suffix=".tmp", dir=str(parent))
        tmp_path = Path(tmp_name)
        try:
            _ensure_private_permissions(tmp_path, _VAULT_FILE_MODE)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(encoded)
            _ensure_private_permissions(tmp_path, _VAULT_FILE_MODE)
            os.replace(tmp_path, self._path)
            _ensure_private_permissions(self._path, _VAULT_FILE_MODE)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

    def clear(self) -> None:
        """Delete the encrypted vault file if it exists."""
        self._path.unlink(missing_ok=True)

    def __repr__(self) -> str:
        """Return a redacted description without exposing keys or secrets."""
        return "EncryptedFileCredentialStore(<redacted>)"


def resolve_credential_store(
    *,
    backend: str | None = None,
    vault_path: Path | str | None = None,
    vault_key: str | bytes | None = None,
    service_name: str = DEFAULT_KEYRING_SERVICE,
    account: str = DEFAULT_KEYRING_ACCOUNT,
    create_if_missing: bool = False,
    keyring_module: Any = None,
) -> CredentialStore | None:
    """Resolve the active persistent :class:`CredentialStore` backend.

    Selects the OS keyring when available and falls back to the encrypted local
    vault when configured or requested.

    Args:
        backend: Explicit backend selector (``"auto"``, ``"keyring"``, ``"vault"``,
            or ``"none"``). Defaults to ``IMEDNET_CREDENTIAL_BACKEND`` or ``"auto"``.
        vault_path: Optional path override for :class:`EncryptedFileCredentialStore`.
        vault_key: Optional unlock key or passphrase for the encrypted vault.
        service_name: Keyring service namespace.
        account: Keyring account identifier.
        create_if_missing: When True (e.g., during ``imednet auth login``), allow
            selecting the encrypted vault even before a vault file exists on disk.
        keyring_module: Optional injected keyring module for testing.

    Returns:
        A configured :class:`CredentialStore`, or ``None`` when disabled or no
        persistent store is available/configured.

    Raises:
        ConfigurationError: If an unknown backend is requested or an explicitly
            requested backend is unavailable.
    """
    raw_backend = backend if backend is not None else os.environ.get(CREDENTIAL_BACKEND_ENV, "auto")
    selected = raw_backend.strip().lower() or "auto"

    if selected in {"none", "disabled", "off"}:
        return None

    if selected == "keyring":
        if not KeyringCredentialStore.is_available(keyring_module=keyring_module):
            raise ConfigurationError(
                "OS keyring credential store is unavailable. "
                "Install `imednet[keyring]` on a desktop session or use `--backend vault`."
            )
        return KeyringCredentialStore(
            service_name=service_name,
            account=account,
            keyring_module=keyring_module,
        )

    if selected == "vault":
        if not EncryptedFileCredentialStore.is_available():
            raise ConfigurationError(
                "Encrypted vault credential store is unavailable. "
                "Install `imednet[crypto]` to enable encrypted local storage."
            )
        return EncryptedFileCredentialStore(path=vault_path, vault_key=vault_key)

    if selected != "auto":
        raise ConfigurationError(
            f"Invalid credential backend {raw_backend!r}; expected one of: auto, keyring, vault, none"
        )

    if KeyringCredentialStore.is_available(keyring_module=keyring_module):
        return KeyringCredentialStore(
            service_name=service_name,
            account=account,
            keyring_module=keyring_module,
        )

    vault_store = EncryptedFileCredentialStore(path=vault_path, vault_key=vault_key)
    has_vault_signal = (
        create_if_missing
        or vault_store.exists()
        or vault_key is not None
        or bool(os.environ.get(VAULT_KEY_ENV, "").strip())
        or bool(os.environ.get(VAULT_PATH_ENV, "").strip())
    )
    if has_vault_signal and EncryptedFileCredentialStore.is_available():
        return vault_store

    return None
