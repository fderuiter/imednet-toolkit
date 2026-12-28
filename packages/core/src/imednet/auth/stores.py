"""Pluggable persistent credential store backends (OS keyring and encrypted vault)."""

from __future__ import annotations

import base64
import contextlib
import importlib.util
import json
import os
import secrets
import stat
import sys
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

if sys.platform == "win32":  # pragma: no cover - Windows-only advisory locking
    import msvcrt
else:
    import fcntl

from imednet._profile_resolution import (
    NormalizedAuthMode,
    filter_credentials_for_auth_mode,
    normalize_auth_mode,
)
from imednet.auth.credentials import Credentials, CredentialStore
from imednet.errors.validation import ConfigurationError
from imednet.profiles import _validate_profile_name

CREDENTIAL_BACKEND_ENV = "IMEDNET_CREDENTIAL_BACKEND"
VAULT_PATH_ENV = "IMEDNET_VAULT_PATH"
VAULT_KEY_ENV = "IMEDNET_VAULT_KEY"
VAULT_PASSPHRASE_ENV = "IMEDNET_VAULT_PASSPHRASE"  # noqa: S105

DEFAULT_KEYRING_SERVICE = "imednet-toolkit"
DEFAULT_KEYRING_ACCOUNT = "default"
_PROFILE_KEYRING_PREFIX = "profile:"
_VAULT_PAYLOAD_VERSION = 2
_PBKDF2_ITERATIONS = 600_000
_MIN_PBKDF2_ITERATIONS = 100_000
_VALID_BACKENDS = ("auto", "keyring", "vault", "none")
_VAULT_THREAD_LOCKS_GUARD = threading.Lock()
_VAULT_THREAD_LOCKS: dict[Path, threading.Lock] = {}

__all__ = [
    "CREDENTIAL_BACKEND_ENV",
    "DEFAULT_KEYRING_ACCOUNT",
    "DEFAULT_KEYRING_SERVICE",
    "VAULT_KEY_ENV",
    "VAULT_PASSPHRASE_ENV",
    "VAULT_PATH_ENV",
    "CredentialStoreState",
    "CredentialStoreStatus",
    "EncryptedFileCredentialStore",
    "KeyringCredentialStore",
    "default_vault_path",
    "inspect_credential_store",
    "resolve_credential_store",
]

CredentialStoreState = Literal["configured", "locked", "empty", "unconfigured", "error"]


@dataclass(frozen=True)
class CredentialStoreStatus:
    """Non-secret inspection snapshot for a persistent :class:`CredentialStore`."""

    backend: str
    state: CredentialStoreState
    source: str
    auth_mode: str | None = None
    vault_permissions: str | None = None


def _default_vault_dir() -> Path:
    """Return the dedicated default ``imednet`` vault directory."""
    if sys.platform == "win32":
        appdata = os.getenv("APPDATA", "").strip()
        if appdata:
            return Path(appdata) / "imednet"
    xdg_config = os.getenv("XDG_CONFIG_HOME", "").strip()
    if xdg_config:
        return Path(xdg_config).expanduser() / "imednet"
    return Path.home() / ".config" / "imednet"


def _is_default_vault_dir(parent: Path) -> bool:
    """Return True when *parent* matches the dedicated default ``imednet`` vault directory."""
    try:
        return parent.resolve() == _default_vault_dir().resolve()
    except OSError:
        return False


def default_vault_path() -> Path:
    """Return the default path for the encrypted local credential vault."""
    env_path = os.getenv(VAULT_PATH_ENV, "").strip()
    if env_path:
        return Path(env_path).expanduser()
    return _default_vault_dir() / "credentials.enc"


def _has_module_spec(module_name: str) -> bool:
    """Return True when *module_name* can be located without importing it."""
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ModuleNotFoundError, ValueError):
        return False


def _normalize_store_profile(profile: str | None) -> str | None:
    """Validate and normalize an optional profile name for credential store scoping."""
    if profile is None:
        return None
    return _validate_profile_name(profile)


def _credentials_to_dict(credentials: Credentials) -> dict[str, str]:
    """Convert a :class:`Credentials` snapshot into a JSON-serializable dict."""
    payload: dict[str, str] = {}
    if credentials.api_key is not None:
        payload["api_key"] = credentials.api_key
    if credentials.security_key is not None:
        payload["security_key"] = credentials.security_key
    if credentials.oidc_token is not None:
        payload["oidc_token"] = credentials.oidc_token
    return payload


def _credentials_from_dict(data: Any) -> Credentials:
    """Validate and convert a raw mapping into an immutable :class:`Credentials` snapshot."""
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


def _serialize_credentials(credentials: Credentials) -> str:
    """Serialize a :class:`Credentials` snapshot to a compact JSON string."""
    return json.dumps(_credentials_to_dict(credentials), separators=(",", ":"))


def _deserialize_credentials(raw: str) -> Credentials:
    """Deserialize a JSON string into an immutable :class:`Credentials` snapshot."""
    return _credentials_from_dict(json.loads(raw))


def _serialize_vault_payload(
    default_creds: Credentials | None,
    profiles: dict[str, Credentials],
) -> str:
    """Serialize a version 2 multi-profile vault payload to compact JSON."""
    payload: dict[str, Any] = {
        "version": _VAULT_PAYLOAD_VERSION,
        "profiles": {name: _credentials_to_dict(creds) for name, creds in sorted(profiles.items())},
    }
    if default_creds is not None:
        payload["default"] = _credentials_to_dict(default_creds)
    return json.dumps(payload, separators=(",", ":"))


def _parse_vault_payload(raw: str) -> tuple[Credentials | None, dict[str, Credentials]]:
    """Parse a decrypted v1 flat or v2 multi-profile vault JSON payload."""
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("Stored credential payload must be a JSON object")
    version = data.get("version")
    if version == _VAULT_PAYLOAD_VERSION:
        raw_default = data.get("default")
        default_creds = _credentials_from_dict(raw_default) if raw_default is not None else None
        raw_profiles = data.get("profiles", {})
        if not isinstance(raw_profiles, dict):
            raise ValueError("Vault profiles section must be a JSON object")
        profiles: dict[str, Credentials] = {}
        for prof_name, prof_data in raw_profiles.items():
            if not isinstance(prof_name, str):
                raise ValueError("Vault profile name must be a string")
            cleaned = _validate_profile_name(prof_name)
            profiles[cleaned] = _credentials_from_dict(prof_data)
        return default_creds, profiles
    if version is not None:
        raise ValueError(f"Unsupported vault payload version: {version!r}")
    # Legacy v1 flat payload maps strictly to the unscoped default slot.
    return _credentials_from_dict(data), {}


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
        profile: str | None = None,
        backend: Any | None = None,
    ) -> None:
        """Initialize a keyring credential store.

        Args:
            service_name: Keyring service identifier.
            account: Keyring account identifier used when *profile* is ``None``.
            profile: Optional named profile; maps to ``profile:<name>`` in the keyring.
            backend: Optional keyring-compatible backend object (for testing or custom injection).
        """
        normalized_profile = _normalize_store_profile(profile)
        self._service_name = service_name
        self._profile = normalized_profile
        self._account = (
            f"{_PROFILE_KEYRING_PREFIX}{normalized_profile}"
            if normalized_profile is not None
            else account
        )
        self._backend = backend

    @property
    def service_name(self) -> str:
        """Return the configured keyring service name."""
        return self._service_name

    @property
    def account(self) -> str:
        """Return the configured keyring account name."""
        return self._account

    @property
    def profile(self) -> str | None:
        """Return the optional profile name scoping this keyring store."""
        return self._profile

    @classmethod
    def is_available(cls, *, backend: Any | None = None) -> bool:
        """Return True when the optional ``keyring`` extra and an OS backend are available."""
        if backend is not None:
            return True
        if not _has_module_spec("keyring"):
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


def _get_vault_thread_lock(lock_path: Path) -> threading.Lock:
    """Return a process-local threading lock keyed by normalized *lock_path*."""
    try:
        key = lock_path.resolve()
    except OSError:
        key = lock_path.absolute()
    with _VAULT_THREAD_LOCKS_GUARD:
        lock = _VAULT_THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _VAULT_THREAD_LOCKS[key] = lock
        return lock


def _acquire_os_lock(fd: int) -> None:
    """Acquire an exclusive OS advisory lock on open file descriptor *fd*."""
    if sys.platform == "win32":  # pragma: no cover - Windows-only advisory locking
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_EX)


def _release_os_lock(fd: int) -> None:
    """Release an OS advisory lock on open file descriptor *fd*."""
    if sys.platform == "win32":  # pragma: no cover - Windows-only advisory locking
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)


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
        profile: str | None = None,
    ) -> None:
        """Initialize an encrypted file credential store.

        Args:
            path: Path to the encrypted vault file. Defaults to :func:`default_vault_path`.
            key: Optional Fernet key (or ``IMEDNET_VAULT_KEY`` env var).
            passphrase: Optional passphrase for PBKDF2 key derivation (or ``IMEDNET_VAULT_PASSPHRASE``).
            profile: Optional named profile scoping reads, writes, and clears inside the vault.
        """
        self._path = Path(path).expanduser() if path is not None else default_vault_path()
        self._key = key
        self._passphrase = passphrase
        self._profile = _normalize_store_profile(profile)

    @property
    def path(self) -> Path:
        """Return the vault file path."""
        return self._path

    @property
    def profile(self) -> str | None:
        """Return the optional profile name scoping this encrypted vault store."""
        return self._profile

    @classmethod
    def is_available(cls) -> bool:
        """Return True when the optional ``cryptography`` extra is installed."""
        return _has_module_spec("cryptography.fernet")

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

    def _lock_path(self) -> Path:
        """Return the persistent sibling lock file path for this vault."""
        return self._path.with_name(f"{self._path.name}.lock")

    def _ensure_parent_dir(self) -> Path:
        """Create the vault parent directory and restrict mode to ``0700`` when appropriate."""
        parent = self._path.parent
        parent_existed = parent.exists()
        parent.mkdir(parents=True, exist_ok=True)
        if os.name == "posix" and (not parent_existed or _is_default_vault_dir(parent)):
            with contextlib.suppress(OSError):
                os.chmod(parent, 0o700)
        return parent

    @contextlib.contextmanager
    def _vault_lock(self) -> Iterator[None]:
        """Serialize vault mutations across threads and processes via a sibling ``.lock`` file."""
        lock_path = self._lock_path()
        with _get_vault_thread_lock(lock_path):
            self._ensure_parent_dir()
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                if os.name == "posix":
                    os.chmod(lock_path, 0o600)
                _acquire_os_lock(fd)
                try:
                    yield
                finally:
                    with contextlib.suppress(OSError):
                        _release_os_lock(fd)
            finally:
                os.close(fd)

    def _build_fernet_write_material(self) -> tuple[bytes, dict[str, Any]] | None:
        key_bytes = self._effective_key()
        if key_bytes is None:
            return None
        return key_bytes, {"version": _VAULT_PAYLOAD_VERSION, "kdf": "fernet"}

    def _build_pbkdf2_write_material(self) -> tuple[bytes, dict[str, Any]] | None:
        passphrase = self._effective_passphrase()
        if passphrase is None:
            return None
        salt = secrets.token_bytes(16)
        derived = _derive_fernet_key_from_passphrase(
            passphrase,
            salt=salt,
            iterations=_PBKDF2_ITERATIONS,
        )
        return derived, {
            "version": _VAULT_PAYLOAD_VERSION,
            "kdf": "pbkdf2-sha256",
            "iterations": _PBKDF2_ITERATIONS,
            "salt": base64.urlsafe_b64encode(salt).decode("ascii"),
        }

    def _resolve_write_material(
        self,
        *,
        preferred_kdf: str | None = None,
    ) -> tuple[bytes, dict[str, Any]]:
        if preferred_kdf == "pbkdf2-sha256":
            material = self._build_pbkdf2_write_material()
            if material is None:
                raise ConfigurationError(
                    f"Encrypted credential vault requires {VAULT_PASSPHRASE_ENV} to write."
                )
            return material
        if preferred_kdf == "fernet":
            material = self._build_fernet_write_material()
            if material is None:
                raise ConfigurationError(
                    f"Encrypted credential vault requires {VAULT_KEY_ENV} to write."
                )
            return material
        if preferred_kdf is not None:
            raise ValueError(f"Unsupported vault KDF: {preferred_kdf!r}")
        material = self._build_fernet_write_material() or self._build_pbkdf2_write_material()
        if material is not None:
            return material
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

    def _decrypt_vault_payload(self) -> tuple[Credentials | None, dict[str, Credentials], str]:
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
        kdf_name = str(envelope["kdf"])
        plaintext = (
            Fernet(key_bytes).decrypt(envelope["ciphertext"].encode("ascii")).decode("utf-8")
        )
        default_creds, profiles = _parse_vault_payload(plaintext)
        return default_creds, profiles, kdf_name

    def _write_vault_payload(
        self,
        default_creds: Credentials | None,
        profiles: dict[str, Credentials],
        *,
        preferred_kdf: str | None = None,
    ) -> None:
        try:
            from cryptography.fernet import Fernet
        except ImportError:
            raise ConfigurationError(
                "Encrypted vault backend requires the optional crypto extra. "
                "Install it with: pip install 'imednet[crypto]'"
            ) from None
        key_bytes, header = self._resolve_write_material(preferred_kdf=preferred_kdf)
        plaintext = _serialize_vault_payload(default_creds, profiles).encode("utf-8")
        ciphertext = Fernet(key_bytes).encrypt(plaintext).decode("ascii")
        envelope = {**header, "ciphertext": ciphertext}
        serialized = json.dumps(envelope, separators=(",", ":")) + "\n"

        parent = self._path.parent
        if not parent.exists():
            parent = self._ensure_parent_dir()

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

    def get_credentials(self) -> Credentials | None:
        """Decrypt and return stored credentials for this profile, or ``None`` if absent."""
        if not self._path.exists():
            return None
        try:
            default_creds, profiles, _ = self._decrypt_vault_payload()
        except FileNotFoundError:
            return None
        if self._profile is None:
            return default_creds
        return profiles.get(self._profile)

    def set_credentials(self, credentials: Credentials) -> None:
        """Encrypt *credentials* for this profile and atomically write the ``0600`` vault file."""
        with self._vault_lock():
            if self._path.exists():
                default_creds, profiles, existing_kdf = self._decrypt_vault_payload()
            else:
                default_creds, profiles, existing_kdf = None, {}, None
            if self._profile is None:
                default_creds = credentials
            else:
                profiles[self._profile] = credentials
            self._write_vault_payload(default_creds, profiles, preferred_kdf=existing_kdf)

    def clear(self) -> None:
        """Remove this profile's credentials and delete the vault file only when empty."""
        with self._vault_lock():
            if not self._path.exists():
                return
            if not self.has_unlock_material():
                raise ConfigurationError(
                    "Encrypted credential vault requires a key or passphrase to clear "
                    f"(set {VAULT_KEY_ENV} or {VAULT_PASSPHRASE_ENV}, or use clear_all() "
                    "to delete the entire vault file)."
                )
            default_creds, profiles, existing_kdf = self._decrypt_vault_payload()
            if self._profile is None:
                default_creds = None
            else:
                profiles.pop(self._profile, None)
            if default_creds is None and not profiles:
                self._path.unlink(missing_ok=True)
                return
            self._write_vault_payload(default_creds, profiles, preferred_kdf=existing_kdf)

    def clear_all(self) -> None:
        """Delete the entire encrypted vault file without requiring decryption."""
        with self._vault_lock():
            self._path.unlink(missing_ok=True)

    def file_mode_octal(self) -> str | None:
        """Return POSIX permission bits (e.g. ``'0600'``) if the vault file exists."""
        if not self._path.exists():
            return None
        mode = stat.S_IMODE(self._path.stat().st_mode)
        return f"{mode:04o}"

    def __repr__(self) -> str:
        """Return a redacted description without exposing keys or secret values."""
        if self._profile is not None:
            return (
                f"EncryptedFileCredentialStore(path={str(self._path)!r}, "
                f"profile={self._profile!r}, credentials=<redacted>)"
            )
        return f"EncryptedFileCredentialStore(path={str(self._path)!r}, credentials=<redacted>)"


def _has_active_env_vault_intent() -> bool:
    """Return True when vault env vars actively request or reference an existing vault."""
    env_vault_path = os.getenv(VAULT_PATH_ENV, "").strip()
    return (
        bool(os.getenv(VAULT_KEY_ENV, "").strip())
        or bool(os.getenv(VAULT_PASSPHRASE_ENV, ""))
        or (bool(env_vault_path) and Path(env_vault_path).expanduser().is_file())
    )


def _resolve_auto_credential_store(
    *,
    vault_path: Path | str | None,
    vault_key: str | bytes | None,
    vault_passphrase: str | None,
    service_name: str,
    account: str,
    normalized_profile: str | None,
    for_write: bool,
) -> CredentialStore | None:
    """Resolve the credential store for ``auto`` mode with explicit vault intent priority."""
    has_explicit_caller_vault_intent = (
        vault_path is not None or vault_key is not None or vault_passphrase is not None
    )
    if has_explicit_caller_vault_intent or _has_active_env_vault_intent():
        vault_store = EncryptedFileCredentialStore(
            path=vault_path,
            key=vault_key,
            passphrase=vault_passphrase,
            profile=normalized_profile,
        )
        if not vault_store.is_available():
            raise ConfigurationError(
                "Encrypted vault backend was requested via explicit vault options or environment "
                "variables, but requires the optional crypto extra. "
                "Install it with: pip install 'imednet[crypto]'"
            )
        return vault_store

    if KeyringCredentialStore.is_available():
        return KeyringCredentialStore(
            service_name=service_name,
            account=account,
            profile=normalized_profile,
        )

    vault_store = EncryptedFileCredentialStore(
        path=vault_path,
        key=vault_key,
        passphrase=vault_passphrase,
        profile=normalized_profile,
    )
    if vault_store.is_available() and (for_write or vault_store.path.exists()):
        return vault_store
    return None


def resolve_credential_store(
    backend: str | None = None,
    *,
    vault_path: Path | str | None = None,
    vault_key: str | bytes | None = None,
    vault_passphrase: str | None = None,
    service_name: str = DEFAULT_KEYRING_SERVICE,
    account: str = DEFAULT_KEYRING_ACCOUNT,
    profile: str | None = None,
    for_write: bool = False,
) -> CredentialStore | None:
    """Resolve the active persistent :class:`CredentialStore` backend.

    When *backend* resolves to ``auto``, explicit vault intent is evaluated before
    OS keyring availability: passing ``vault_path``, ``vault_key``, or
    ``vault_passphrase`` directly, setting non-empty ``IMEDNET_VAULT_KEY`` or
    ``IMEDNET_VAULT_PASSPHRASE``, or pointing ``IMEDNET_VAULT_PATH`` to an
    existing file on disk selects :class:`EncryptedFileCredentialStore` (failing
    fast with :class:`ConfigurationError` if ``imednet[crypto]`` is unavailable).
    Otherwise, ``auto`` selects the native OS keyring when available and falls
    back to the encrypted local vault when present on disk or requested for
    writing.

    Args:
        backend: Explicit backend override (``auto``, ``keyring``, ``vault``, ``none``).
            Defaults to ``IMEDNET_CREDENTIAL_BACKEND`` or ``auto``.
        vault_path: Optional override for the encrypted vault file path.
        vault_key: Optional Fernet key for the encrypted vault.
        vault_passphrase: Optional passphrase for the encrypted vault.
        service_name: Keyring service name.
        account: Keyring account name used when *profile* is ``None``.
        profile: Optional named profile to scope the credential store.
        for_write: When True in ``auto`` mode without explicit vault intent, allow
            falling back to the encrypted vault even if the vault file does not
            yet exist.

    Returns:
        A configured :class:`CredentialStore`, or ``None`` when disabled or unavailable.

    Raises:
        ConfigurationError: If an unknown backend name is supplied, *profile* is invalid,
            or an explicitly requested backend (including explicit vault intent in
            ``auto`` mode) is unavailable.
    """
    normalized_profile = _normalize_store_profile(profile)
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
        store = KeyringCredentialStore(
            service_name=service_name,
            account=account,
            profile=normalized_profile,
        )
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
            profile=normalized_profile,
        )
        if not vault_store.is_available():
            raise ConfigurationError(
                "Encrypted vault backend was explicitly requested but requires the optional "
                "crypto extra. Install it with: pip install 'imednet[crypto]'"
            )
        return vault_store

    return _resolve_auto_credential_store(
        vault_path=vault_path,
        vault_key=vault_key,
        vault_passphrase=vault_passphrase,
        service_name=service_name,
        account=account,
        normalized_profile=normalized_profile,
        for_write=for_write,
    )


def _describe_store_backend(store: CredentialStore | None) -> str:
    """Return a human-readable backend identifier without exposing secrets."""
    if isinstance(store, KeyringCredentialStore):
        return "keyring"
    if isinstance(store, EncryptedFileCredentialStore):
        return "vault"
    return "none"


def _select_credentials_auth_mode(
    api_key: str | None,
    security_key: str | None,
    oidc_token: str | None,
) -> str | None:
    """Return ``'oidc'``, ``'api-key'``, or ``None`` for a single credential tier."""
    if oidc_token:
        return "oidc"
    if api_key and security_key:
        return "api-key"
    return None


def _inspect_resolved_store(
    store: CredentialStore,
    *,
    normalized_mode: NormalizedAuthMode | None,
) -> CredentialStoreStatus:
    """Inspect a resolved non-None credential store without prompting or exposing secrets."""
    backend_name = _describe_store_backend(store)
    vault_permissions: str | None = None
    if isinstance(store, EncryptedFileCredentialStore):
        try:
            if not store.path.exists():
                return CredentialStoreStatus(backend=backend_name, state="empty", source="none")
            vault_permissions = store.file_mode_octal()
        except OSError:
            return CredentialStoreStatus(backend=backend_name, state="error", source="none")
        if not store.has_unlock_material():
            return CredentialStoreStatus(
                backend=backend_name,
                state="locked",
                source="none",
                vault_permissions=vault_permissions,
            )

    try:
        snapshot = store.get_credentials()
    except Exception:
        return CredentialStoreStatus(
            backend=backend_name,
            state="error",
            source="none",
            vault_permissions=vault_permissions,
        )

    if snapshot is None:
        return CredentialStoreStatus(
            backend=backend_name,
            state="empty",
            source="none",
            vault_permissions=vault_permissions,
        )

    filtered_api, filtered_sec, filtered_oidc = filter_credentials_for_auth_mode(
        snapshot.api_key,
        snapshot.security_key,
        snapshot.oidc_token,
        auth_mode=normalized_mode,
    )
    resolved_auth_mode = _select_credentials_auth_mode(
        filtered_api,
        filtered_sec,
        filtered_oidc,
    )
    source = backend_name if resolved_auth_mode is not None else "none"
    return CredentialStoreStatus(
        backend=backend_name,
        state="configured",
        source=source,
        auth_mode=resolved_auth_mode,
        vault_permissions=vault_permissions,
    )


def inspect_credential_store(
    backend: str | None = None,
    *,
    vault_path: Path | str | None = None,
    vault_key: str | bytes | None = None,
    vault_passphrase: str | None = None,
    service_name: str = DEFAULT_KEYRING_SERVICE,
    account: str = DEFAULT_KEYRING_ACCOUNT,
    profile: str | None = None,
    auth_mode: NormalizedAuthMode | str | None = None,
    raise_on_config_error: bool = False,
) -> CredentialStoreStatus:
    """Inspect a persistent credential store read-only without prompting or exposing secrets.

    Resolves the backend via :func:`resolve_credential_store` with ``for_write=False``.
    For an existing :class:`EncryptedFileCredentialStore` without unlock material, reports
    ``state="locked"`` without prompting. On backend/keyring read errors (or
    :class:`ConfigurationError` when *raise_on_config_error* is ``False``), reports
    ``state="error"``.
    """
    try:
        normalized_mode = normalize_auth_mode(auth_mode) if auth_mode is not None else None
        store = resolve_credential_store(
            backend=backend,
            vault_path=vault_path,
            vault_key=vault_key,
            vault_passphrase=vault_passphrase,
            service_name=service_name,
            account=account,
            profile=profile,
            for_write=False,
        )
    except ConfigurationError:
        if raise_on_config_error:
            raise
        return CredentialStoreStatus(backend="none", state="error", source="none")

    if store is None:
        return CredentialStoreStatus(backend="none", state="unconfigured", source="none")

    return _inspect_resolved_store(store, normalized_mode=normalized_mode)
