"""Dedicated profile-scoped persistent credential store for the Veeva Vault connector."""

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
from typing import Any, Literal, Protocol, runtime_checkable

from imednet.errors import ConfigurationError
from imednet.spi.cli import VaultLockedError, VaultUnlockSession, default_vault_path

from .._store_paths import ensure_secure_directory, resolve_effective_profile, validate_profile_name
from .client import VeevaCredentials, validate_host

CREDENTIAL_BACKEND_ENV = "IMEDNET_CREDENTIAL_BACKEND"
VEEVA_VAULT_PATH_ENV = "IMEDNET_VEEVA_VAULT_PATH"
VAULT_KEY_ENV = "IMEDNET_VAULT_KEY"
VAULT_PASSPHRASE_ENV = "IMEDNET_VAULT_PASSPHRASE"  # noqa: S105

DEFAULT_VEEVA_KEYRING_SERVICE = "imednet-toolkit-veeva"
_VEEVA_VAULT_FILENAME = "veeva-credentials.enc"
_VEEVA_PAYLOAD_VERSION = 1
_PBKDF2_ITERATIONS = 600_000
_MIN_PBKDF2_ITERATIONS = 100_000
_VALID_BACKENDS = ("auto", "keyring", "vault", "none")

_LOCK_TABLE_GUARD = threading.Lock()
_LOCK_TABLE: dict[Path, threading.Lock] = {}

VeevaCredentialStoreState = Literal["configured", "locked", "empty", "unconfigured", "error"]

__all__ = [
    "CREDENTIAL_BACKEND_ENV",
    "DEFAULT_VEEVA_KEYRING_SERVICE",
    "VAULT_KEY_ENV",
    "VAULT_PASSPHRASE_ENV",
    "VEEVA_VAULT_PATH_ENV",
    "EncryptedFileVeevaCredentialStore",
    "KeyringVeevaCredentialStore",
    "VeevaCredentialScope",
    "VeevaCredentialStore",
    "VeevaCredentialStoreState",
    "VeevaCredentialStoreStatus",
    "VeevaStoreOptions",
    "can_save_veeva_credentials",
    "clear_veeva_credentials",
    "default_veeva_vault_path",
    "inspect_veeva_credential_store",
    "load_stored_veeva_credentials",
    "resolve_veeva_credential_store",
    "resolve_veeva_profile",
    "save_veeva_credentials",
]


@dataclass(frozen=True, slots=True)
class VeevaCredentialScope:
    """Identifies a Vault credential slot scoped to an iMednet profile and target Vault."""

    profile: str | None
    host: str
    vault_id: int

    def __post_init__(self) -> None:
        """Normalize and validate profile, Vault DNS host, and numeric Vault ID."""
        normalized_profile = validate_profile_name(self.profile)
        normalized_host = validate_host(self.host)
        if isinstance(self.vault_id, bool) or not isinstance(self.vault_id, int):
            raise ConfigurationError("The Vault ID must be a positive integer.")
        if self.vault_id <= 0:
            raise ConfigurationError("The Vault ID must be a positive integer.")
        object.__setattr__(self, "profile", normalized_profile)
        object.__setattr__(self, "host", normalized_host)

    @property
    def storage_key(self) -> str:
        """Return an unambiguous storage key preventing cross-profile or cross-Vault collisions."""
        prefix = f"profile:{self.profile}" if self.profile is not None else "default"
        return f"{prefix}:{self.host}:{self.vault_id}"


@dataclass(frozen=True, slots=True)
class VeevaStoreOptions:
    """Backend, path, and unlock options for resolving a persistent Veeva credential store."""

    backend: str | None = None
    vault_path: Path | str | None = None
    vault_key: str | bytes | None = None
    vault_passphrase: str | None = None
    service_name: str = DEFAULT_VEEVA_KEYRING_SERVICE
    keyring_backend: Any | None = None
    unlock_session: VaultUnlockSession | None = None
    profile: str | None = None


@dataclass(frozen=True, slots=True)
class VeevaCredentialStoreStatus:
    """Non-secret inspection snapshot for a persistent Veeva credential store."""

    backend: str
    state: VeevaCredentialStoreState
    source: str
    auth_mode: str | None = None
    vault_permissions: str | None = None
    vault_path: str | None = None
    entry_count: int | None = None


@runtime_checkable
class VeevaCredentialStore(Protocol):
    """Protocol implemented by persistent Veeva credential store backends."""

    backend_name: str

    def get_credentials(self) -> VeevaCredentials | None:
        """Load stored Vault credentials for the store's scope, or return None."""
        ...

    def set_credentials(self, credentials: VeevaCredentials) -> None:
        """Persist Vault credentials for the store's scope."""
        ...

    def clear(self) -> None:
        """Delete stored Vault credentials for the store's scope."""
        ...


def resolve_veeva_profile(*, sdk: Any = None, profile: str | None = None) -> str | None:
    """Resolve the effective iMednet profile name used to scope Veeva credentials."""
    return resolve_effective_profile(profile, sdk=sdk)


def default_veeva_vault_path() -> Path:
    """Return the default path for the encrypted local Veeva credential vault."""
    env_path = os.getenv(VEEVA_VAULT_PATH_ENV, "").strip()
    if env_path:
        return Path(env_path).expanduser()
    return default_vault_path().parent / _VEEVA_VAULT_FILENAME


def _module_available(module_name: str) -> bool:
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ModuleNotFoundError, ValueError):
        return False


def _normalize_key(key: str | bytes | None) -> bytes | None:
    if key is None:
        return None
    if isinstance(key, bytes):
        stripped = key.strip()
        return stripped or None
    stripped_str = key.strip()
    return stripped_str.encode("utf-8") if stripped_str else None


def _encode_veeva_credentials(credentials: VeevaCredentials) -> dict[str, str]:
    if credentials.access_token:
        return {"access_token": credentials.access_token}
    if credentials.username and credentials.password:
        return {"username": credentials.username, "password": credentials.password}
    raise ConfigurationError(
        "Vault credentials must contain either an access token or both username and password."
    )


def _decode_veeva_credentials(data: Any) -> VeevaCredentials:
    if not isinstance(data, dict):
        raise ValueError("Stored Veeva credential entry must be a JSON object.")
    access_token = data.get("access_token")
    username = data.get("username")
    password = data.get("password")
    if access_token is not None:
        if not isinstance(access_token, str) or not access_token.strip():
            raise ValueError("Stored Veeva access_token must be a non-empty string.")
        return VeevaCredentials(access_token=access_token)
    if isinstance(username, str) and username.strip() and isinstance(password, str) and password:
        return VeevaCredentials(username=username.strip(), password=password)
    raise ValueError("Stored Veeva credential entry is incomplete.")


def _usable_keyring(kr: Any) -> bool:
    if kr is None:
        return False
    cls = type(kr)
    if getattr(cls, "__module__", "") in {"keyring.backends.fail", "keyring.backends.null"}:
        return False
    if getattr(cls, "__name__", "") == "ChainerBackend":
        backends = getattr(kr, "backends", None)
        if backends is not None:
            return any(_usable_keyring(item) for item in backends)
    priority = getattr(kr, "priority", 1)
    return not (isinstance(priority, (int, float)) and priority <= 0)


def _thread_lock_for(lock_path: Path) -> threading.Lock:
    try:
        key = lock_path.resolve()
    except OSError:
        key = lock_path.absolute()
    with _LOCK_TABLE_GUARD:
        lock = _LOCK_TABLE.get(key)
        if lock is None:
            lock = threading.Lock()
            _LOCK_TABLE[key] = lock
        return lock


def _lock_fd(fd: int, *, acquire: bool) -> None:
    """Acquire or release an OS advisory lock lazily without eager POSIX-only imports."""
    if sys.platform == "win32":  # pragma: no cover - Windows-only advisory locking
        import msvcrt

        if acquire and os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_LOCK if acquire else msvcrt.LK_UNLCK, 1)
        return
    try:
        import fcntl
    except ImportError:  # pragma: no cover - Emscripten/Pyodide lack fcntl
        return
    fcntl.flock(fd, fcntl.LOCK_EX if acquire else fcntl.LOCK_UN)


def _import_fernet() -> tuple[Any, Any]:
    try:
        from cryptography.fernet import Fernet, InvalidToken
    except ImportError:
        raise ConfigurationError(
            "Encrypted vault backend requires the optional crypto extra. "
            "Install it with: pip install 'imednet[crypto]'"
        ) from None
    return Fernet, InvalidToken


def _atomic_write_secure_file(target: Path, content: str) -> None:
    """Atomically write *content* to *target* with owner-only ``0600`` permissions."""
    ensure_secure_directory(target.parent, harden_existing_leaf=False)
    staging = target.with_name(f".{target.name}.{secrets.token_hex(8)}.tmp")
    raw_fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(raw_fd, "w", encoding="utf-8") as stream:
            raw_fd = -1
            stream.write(content)
        if os.name == "posix":
            os.chmod(staging, 0o600)
        os.replace(staging, target)
        if os.name == "posix":
            os.chmod(target, 0o600)
    except Exception:
        if raw_fd >= 0:
            os.close(raw_fd)
        staging.unlink(missing_ok=True)
        raise


def _derive_pbkdf2_key(
    passphrase: str,
    *,
    salt: bytes,
    iterations: int = _PBKDF2_ITERATIONS,
) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=iterations,
    )
    return base64.urlsafe_b64encode(kdf.derive(passphrase.encode("utf-8")))


class KeyringVeevaCredentialStore:
    """Profile- and Vault-scoped Veeva credential store backed by the native OS keyring."""

    backend_name: str = "keyring"

    def __init__(
        self,
        scope: VeevaCredentialScope,
        *,
        service_name: str = DEFAULT_VEEVA_KEYRING_SERVICE,
        backend: Any | None = None,
    ) -> None:
        """Initialize a keyring-backed Veeva credential store for *scope*."""
        self._scope = scope
        self._service_name = service_name
        self._backend = backend

    @property
    def scope(self) -> VeevaCredentialScope:
        """Return the active profile/host/vault_id scope."""
        return self._scope

    @property
    def service_name(self) -> str:
        """Return the keyring service name."""
        return self._service_name

    @property
    def account(self) -> str:
        """Return the scoped keyring account identifier."""
        return self._scope.storage_key

    @classmethod
    def is_available(cls, *, backend: Any | None = None) -> bool:
        """Return True when the optional ``keyring`` extra and a usable backend exist."""
        if backend is not None:
            return True
        if not _module_available("keyring"):
            return False
        try:
            import keyring

            return _usable_keyring(keyring.get_keyring())
        except Exception:
            return False

    def _resolve_backend(self) -> Any:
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
            active = keyring.get_keyring()
        except Exception:
            active = None
        if not _usable_keyring(active):
            raise ConfigurationError(
                "No operational OS keyring backend is available in this environment."
            )
        return keyring

    def get_credentials(self) -> VeevaCredentials | None:
        """Read and deserialize stored Vault credentials for this scope."""
        raw = self._resolve_backend().get_password(self._service_name, self.account)
        if not raw:
            return None
        return _decode_veeva_credentials(json.loads(raw))

    def set_credentials(self, credentials: VeevaCredentials) -> None:
        """Persist *credentials* to the OS keyring under this scope."""
        payload = json.dumps(_encode_veeva_credentials(credentials), separators=(",", ":"))
        self._resolve_backend().set_password(self._service_name, self.account, payload)

    def clear(self) -> None:
        """Delete stored credentials for this scope from the OS keyring if present."""
        backend = self._resolve_backend()
        try:
            backend.delete_password(self._service_name, self.account)
        except Exception as exc:
            if type(exc).__name__ == "PasswordDeleteError":
                return
            raise

    def __repr__(self) -> str:
        """Return a redacted summary without exposing secret values."""
        return (
            f"KeyringVeevaCredentialStore(service_name={self._service_name!r}, "
            f"account={self.account!r}, credentials=<redacted>)"
        )


class EncryptedFileVeevaCredentialStore:
    """Profile- and Vault-scoped Veeva credential store backed by a ``0600`` Fernet vault."""

    backend_name: str = "vault"

    def __init__(
        self,
        scope: VeevaCredentialScope | None = None,
        *,
        path: Path | str | None = None,
        key: str | bytes | None = None,
        passphrase: str | None = None,
        unlock_session: VaultUnlockSession | None = None,
    ) -> None:
        """Initialize an encrypted file Veeva credential store."""
        self._scope = scope
        self._path = Path(path).expanduser() if path is not None else default_veeva_vault_path()
        self._key = key
        self._passphrase = passphrase
        self._unlock_session = unlock_session

    @property
    def scope(self) -> VeevaCredentialScope | None:
        """Return the optional profile/host/vault_id scope."""
        return self._scope

    @property
    def path(self) -> Path:
        """Return the encrypted Veeva vault file path."""
        return self._path

    @classmethod
    def is_available(cls) -> bool:
        """Return True when the optional ``cryptography`` extra is installed."""
        return _module_available("cryptography.fernet")

    def _effective_key(self) -> bytes | None:
        if self._key is not None:
            return _normalize_key(self._key)
        if self._unlock_session is not None:
            override = self._unlock_session.get_key_override(self._path)
            if override is not None:
                return override
        return _normalize_key(os.getenv(VAULT_KEY_ENV))

    def _effective_passphrase(self) -> str | None:
        if self._passphrase is not None:
            return self._passphrase or None
        if self._unlock_session is not None:
            override = self._unlock_session.get_passphrase_override(self._path)
            if override:
                return override
        raw = os.getenv(VAULT_PASSPHRASE_ENV)
        return raw if raw else None

    def has_unlock_material(self) -> bool:
        """Return True when a Fernet key, passphrase, or cached session key is available."""
        return (
            self._effective_key() is not None
            or self._effective_passphrase() is not None
            or (self._unlock_session is not None and self._unlock_session.has_material(self._path))
        )

    @contextlib.contextmanager
    def _file_lock(self) -> Iterator[None]:
        lock_path = self._path.with_name(f"{self._path.name}.lock")
        with _thread_lock_for(lock_path):
            ensure_secure_directory(self._path.parent, harden_existing_leaf=False)
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                if os.name == "posix":
                    with contextlib.suppress(OSError):
                        os.chmod(lock_path, 0o600)
                _lock_fd(fd, acquire=True)
                try:
                    yield
                finally:
                    with contextlib.suppress(OSError):
                        _lock_fd(fd, acquire=False)
            finally:
                os.close(fd)

    def _require_scope(self) -> VeevaCredentialScope:
        if self._scope is None:
            raise ConfigurationError("A target Vault scope (profile, host, vault_id) is required.")
        return self._scope

    def _resolve_read_key(self, envelope: dict[str, Any]) -> tuple[bytes, bool]:
        kdf_name = envelope.get("kdf")
        if kdf_name == "fernet":
            if self._unlock_session is not None:
                cached = self._unlock_session.get_cached_key(self._path, kdf="fernet")
                if cached is not None:
                    return cached, True
            key_bytes = self._effective_key()
            if key_bytes is None:
                raise VaultLockedError(
                    f"Encrypted Veeva credential vault requires {VAULT_KEY_ENV} to unlock.",
                    vault_path=self._path,
                    kdf="fernet",
                )
            return key_bytes, False
        if kdf_name == "pbkdf2-sha256":
            salt_b64 = envelope.get("salt")
            iterations = envelope.get("iterations", _PBKDF2_ITERATIONS)
            if (
                not isinstance(salt_b64, str)
                or not isinstance(iterations, int)
                or iterations < _MIN_PBKDF2_ITERATIONS
            ):
                raise ValueError("Invalid Veeva vault key derivation metadata.")
            if self._unlock_session is not None:
                cached = self._unlock_session.get_cached_key(
                    self._path,
                    kdf="pbkdf2-sha256",
                    salt_b64=salt_b64,
                    iterations=iterations,
                )
                if cached is not None:
                    return cached, True
            passphrase = self._effective_passphrase()
            if passphrase is None:
                raise VaultLockedError(
                    f"Encrypted Veeva credential vault requires {VAULT_PASSPHRASE_ENV} to unlock.",
                    vault_path=self._path,
                    kdf="pbkdf2-sha256",
                )
            salt = base64.urlsafe_b64decode(salt_b64.encode("ascii"))
            return _derive_pbkdf2_key(passphrase, salt=salt, iterations=iterations), False
        raise ValueError(f"Unsupported Veeva vault KDF: {kdf_name!r}")

    def _fernet_write_material(self) -> tuple[bytes, dict[str, Any]] | None:
        key_bytes = self._effective_key()
        if key_bytes is None:
            return None
        return key_bytes, {"version": _VEEVA_PAYLOAD_VERSION, "kdf": "fernet"}

    def _pbkdf2_write_material(self) -> tuple[bytes, dict[str, Any]] | None:
        passphrase = self._effective_passphrase()
        if passphrase is None:
            return None
        salt = secrets.token_bytes(16)
        return _derive_pbkdf2_key(passphrase, salt=salt, iterations=_PBKDF2_ITERATIONS), {
            "version": _VEEVA_PAYLOAD_VERSION,
            "kdf": "pbkdf2-sha256",
            "iterations": _PBKDF2_ITERATIONS,
            "salt": base64.urlsafe_b64encode(salt).decode("ascii"),
        }

    def _resolve_write_material(
        self, *, preferred_kdf: str | None = None
    ) -> tuple[bytes, dict[str, Any]]:
        if preferred_kdf == "fernet":
            material = self._fernet_write_material()
            if material is None:
                raise ConfigurationError(
                    f"Encrypted Veeva credential vault requires {VAULT_KEY_ENV} to write."
                )
            return material
        if preferred_kdf == "pbkdf2-sha256":
            material = self._pbkdf2_write_material()
            if material is None:
                raise ConfigurationError(
                    f"Encrypted Veeva credential vault requires {VAULT_PASSPHRASE_ENV} to write."
                )
            return material
        if preferred_kdf is not None:
            raise ValueError(f"Unsupported Veeva vault KDF: {preferred_kdf!r}")
        material = self._fernet_write_material() or self._pbkdf2_write_material()
        if material is not None:
            return material
        raise ConfigurationError(
            "Encrypted Veeva credential vault requires a key or passphrase "
            f"(set {VAULT_KEY_ENV} or {VAULT_PASSPHRASE_ENV})."
        )

    def _cache_session_key(self, envelope: dict[str, Any], key_bytes: bytes, kdf_name: str) -> None:
        if self._unlock_session is None:
            return
        salt = envelope.get("salt") if kdf_name == "pbkdf2-sha256" else None
        raw_iters = envelope.get("iterations", _PBKDF2_ITERATIONS)
        iters = raw_iters if (kdf_name == "pbkdf2-sha256" and isinstance(raw_iters, int)) else None
        self._unlock_session.cache_derived_key(
            self._path,
            key_bytes,
            kdf=kdf_name,
            salt_b64=salt if isinstance(salt, str) else None,
            iterations=iters,
        )

    def _decrypt_entries(self) -> tuple[dict[str, VeevaCredentials], str]:
        envelope = json.loads(self._path.read_text(encoding="utf-8"))
        if not isinstance(envelope, dict) or not isinstance(envelope.get("ciphertext"), str):
            raise ValueError("Invalid encrypted Veeva credential vault format.")
        fernet_cls, invalid_token_err = _import_fernet()
        key_bytes, from_cache = self._resolve_read_key(envelope)
        kdf_name = str(envelope["kdf"])
        try:
            decrypted = fernet_cls(key_bytes).decrypt(envelope["ciphertext"].encode("ascii"))
            plaintext = decrypted.decode("utf-8")
        except invalid_token_err:
            if from_cache and self._unlock_session is not None:
                self._unlock_session.evict(self._path)
            raise
        if not from_cache:
            self._cache_session_key(envelope, key_bytes, kdf_name)
        payload = json.loads(plaintext)
        if not isinstance(payload, dict) or payload.get("version") != _VEEVA_PAYLOAD_VERSION:
            raise ValueError("Unsupported Veeva credential vault payload version.")
        raw_entries = payload.get("entries")
        if not isinstance(raw_entries, dict):
            raise ValueError("Veeva credential vault entries must be a JSON object.")
        entries: dict[str, VeevaCredentials] = {}
        for key_name, raw_value in raw_entries.items():
            if not isinstance(key_name, str) or not key_name:
                raise ValueError("Veeva credential vault entry key must be a non-empty string.")
            entries[key_name] = _decode_veeva_credentials(raw_value)
        return entries, kdf_name

    def _write_entries(
        self, entries: dict[str, VeevaCredentials], *, preferred_kdf: str | None = None
    ) -> None:
        fernet_cls, _ = _import_fernet()
        key_bytes, header = self._resolve_write_material(preferred_kdf=preferred_kdf)
        body = {
            "version": _VEEVA_PAYLOAD_VERSION,
            "entries": {k: _encode_veeva_credentials(v) for k, v in sorted(entries.items())},
        }
        ciphertext = (
            fernet_cls(key_bytes)
            .encrypt(json.dumps(body, separators=(",", ":")).encode("utf-8"))
            .decode("ascii")
        )
        serialized = json.dumps({**header, "ciphertext": ciphertext}, separators=(",", ":")) + "\n"
        _atomic_write_secure_file(self._path, serialized)

    def list_keys(self) -> list[str]:
        """Return the sorted non-secret scope keys stored in this vault file."""
        if not self._path.exists():
            return []
        entries, _ = self._decrypt_entries()
        return sorted(entries)

    def get_credentials(self) -> VeevaCredentials | None:
        """Decrypt and return stored Vault credentials for this scope, or None."""
        scope = self._require_scope()
        if not self._path.exists():
            return None
        try:
            entries, _ = self._decrypt_entries()
        except FileNotFoundError:
            return None
        return entries.get(scope.storage_key)

    def set_credentials(self, credentials: VeevaCredentials) -> None:
        """Encrypt *credentials* for this scope and atomically write the ``0600`` vault."""
        scope = self._require_scope()
        _encode_veeva_credentials(credentials)
        with self._file_lock():
            if self._path.exists():
                entries, existing_kdf = self._decrypt_entries()
            else:
                entries, existing_kdf = {}, None
            entries[scope.storage_key] = credentials
            self._write_entries(entries, preferred_kdf=existing_kdf)

    def clear(self) -> None:
        """Remove this scope's credentials and delete the vault file when empty."""
        scope = self._require_scope()
        with self._file_lock():
            if not self._path.exists():
                return
            if not self.has_unlock_material():
                raise ConfigurationError(
                    "Encrypted Veeva credential vault requires a key or passphrase to clear "
                    f"(set {VAULT_KEY_ENV} or {VAULT_PASSPHRASE_ENV}, or pass --all "
                    "to delete the entire vault file)."
                )
            entries, existing_kdf = self._decrypt_entries()
            entries.pop(scope.storage_key, None)
            if not entries:
                self._path.unlink(missing_ok=True)
                return
            self._write_entries(entries, preferred_kdf=existing_kdf)

    def clear_all(self) -> None:
        """Delete the entire encrypted Veeva vault file without requiring decryption."""
        with self._file_lock():
            self._path.unlink(missing_ok=True)

    def file_mode_octal(self) -> str | None:
        """Return POSIX permission bits (e.g. ``'0600'``) if the vault file exists."""
        if not self._path.exists():
            return None
        return f"{stat.S_IMODE(self._path.stat().st_mode):04o}"

    def __repr__(self) -> str:
        """Return a redacted summary without exposing keys or secret values."""
        scope_key = self._scope.storage_key if self._scope is not None else None
        return (
            f"EncryptedFileVeevaCredentialStore(path={str(self._path)!r}, "
            f"scope={scope_key!r}, credentials=<redacted>)"
        )


def _has_env_vault_intent() -> bool:
    env_path = os.getenv(VEEVA_VAULT_PATH_ENV, "").strip()
    return (
        bool(os.getenv(VAULT_KEY_ENV, "").strip())
        or bool(os.getenv(VAULT_PASSPHRASE_ENV, ""))
        or (bool(env_path) and Path(env_path).expanduser().is_file())
    )


def _normalize_backend_name(raw_backend: str | None) -> str:
    effective = (
        raw_backend if raw_backend is not None else os.getenv(CREDENTIAL_BACKEND_ENV, "auto")
    )
    normalized = (effective or "auto").strip().lower().replace("-", "_")
    if normalized in {"encrypted_file", "file"}:
        normalized = "vault"
    elif normalized == "disabled":
        normalized = "none"
    if normalized not in _VALID_BACKENDS:
        allowed = ", ".join(_VALID_BACKENDS)
        raise ConfigurationError(
            f"Invalid credential backend {effective!r}; expected one of: {allowed}"
        )
    return normalized


def _build_encrypted_store(
    scope: VeevaCredentialScope | None, opts: VeevaStoreOptions
) -> EncryptedFileVeevaCredentialStore:
    return EncryptedFileVeevaCredentialStore(
        scope,
        path=opts.vault_path,
        key=opts.vault_key,
        passphrase=opts.vault_passphrase,
        unlock_session=opts.unlock_session,
    )


def _resolve_explicit_backend(
    normalized: str, scope: VeevaCredentialScope | None, opts: VeevaStoreOptions
) -> VeevaCredentialStore | None:
    if normalized == "none":
        return None
    if normalized == "keyring":
        if scope is None:
            raise ConfigurationError("OS keyring backend requires a Vault DNS host and Vault ID.")
        if not KeyringVeevaCredentialStore.is_available(backend=opts.keyring_backend):
            raise ConfigurationError(
                "OS keyring backend was explicitly requested but is not available. "
                "Install 'imednet[keyring]' and ensure an OS keyring service is running, "
                "or use '--backend vault'."
            )
        return KeyringVeevaCredentialStore(
            scope, service_name=opts.service_name, backend=opts.keyring_backend
        )
    store = _build_encrypted_store(scope, opts)
    if not store.is_available():
        raise ConfigurationError(
            "Encrypted vault backend was explicitly requested but requires the optional "
            "crypto extra. Install it with: pip install 'imednet[crypto]'"
        )
    return store


def _resolve_auto_backend(
    scope: VeevaCredentialScope | None, opts: VeevaStoreOptions, *, for_write: bool
) -> VeevaCredentialStore | None:
    target_path = opts.vault_path if opts.vault_path is not None else default_veeva_vault_path()
    has_session_intent = opts.unlock_session is not None and opts.unlock_session.has_material(
        target_path
    )
    explicit_vault_intent = (
        opts.vault_path is not None
        or opts.vault_key is not None
        or opts.vault_passphrase is not None
        or has_session_intent
        or _has_env_vault_intent()
    )
    if explicit_vault_intent:
        store = _build_encrypted_store(scope, opts)
        if not store.is_available():
            raise ConfigurationError(
                "Encrypted vault backend was requested via explicit vault options or environment "
                "variables, but requires the optional crypto extra. "
                "Install it with: pip install 'imednet[crypto]'"
            )
        return store
    if scope is not None and KeyringVeevaCredentialStore.is_available(backend=opts.keyring_backend):
        return KeyringVeevaCredentialStore(
            scope, service_name=opts.service_name, backend=opts.keyring_backend
        )
    store = _build_encrypted_store(scope, opts)
    if store.is_available() and (for_write or store.path.exists()):
        return store
    return None


def _coerce_options(
    options: VeevaStoreOptions | None, unlock_session: VaultUnlockSession | None = None
) -> VeevaStoreOptions:
    if options is not None:
        if unlock_session is None or options.unlock_session is not None:
            return options
        return VeevaStoreOptions(
            backend=options.backend,
            vault_path=options.vault_path,
            vault_key=options.vault_key,
            vault_passphrase=options.vault_passphrase,
            service_name=options.service_name,
            keyring_backend=options.keyring_backend,
            unlock_session=unlock_session,
            profile=options.profile,
        )
    return VeevaStoreOptions(unlock_session=unlock_session)


def resolve_veeva_credential_store(
    scope: VeevaCredentialScope | None = None,
    *,
    options: VeevaStoreOptions | None = None,
    for_write: bool = False,
) -> VeevaCredentialStore | None:
    """Resolve the active persistent Veeva credential store backend."""
    opts = options or VeevaStoreOptions()
    normalized = _normalize_backend_name(opts.backend)
    if normalized != "auto":
        return _resolve_explicit_backend(normalized, scope, opts)
    return _resolve_auto_backend(scope, opts, for_write=for_write)


def _inspect_encrypted_vault(
    store: EncryptedFileVeevaCredentialStore, scope: VeevaCredentialScope | None
) -> VeevaCredentialStoreStatus | tuple[str | None, str]:
    backend_name = store.backend_name
    resolved_vault_path = str(store.path)
    try:
        if not store.path.exists():
            return VeevaCredentialStoreStatus(
                backend=backend_name,
                state="empty",
                source="none",
                vault_path=resolved_vault_path,
            )
        vault_permissions = store.file_mode_octal()
    except OSError:
        return VeevaCredentialStoreStatus(
            backend=backend_name,
            state="error",
            source="none",
            vault_path=resolved_vault_path,
        )
    if not store.has_unlock_material():
        return VeevaCredentialStoreStatus(
            backend=backend_name,
            state="locked",
            source="none",
            vault_permissions=vault_permissions,
            vault_path=resolved_vault_path,
        )
    if scope is not None:
        return vault_permissions, resolved_vault_path
    try:
        keys = store.list_keys()
    except Exception:
        return VeevaCredentialStoreStatus(
            backend=backend_name,
            state="error",
            source="none",
            vault_permissions=vault_permissions,
            vault_path=resolved_vault_path,
        )
    return VeevaCredentialStoreStatus(
        backend=backend_name,
        state="configured" if keys else "empty",
        source=backend_name if keys else "none",
        vault_permissions=vault_permissions,
        vault_path=resolved_vault_path,
        entry_count=len(keys),
    )


def inspect_veeva_credential_store(
    scope: VeevaCredentialScope | None = None,
    *,
    options: VeevaStoreOptions | None = None,
    raise_on_config_error: bool = False,
    unlock_session: VaultUnlockSession | None = None,
) -> VeevaCredentialStoreStatus:
    """Inspect the persistent Veeva credential store read-only without exposing secrets."""
    opts = _coerce_options(options, unlock_session)
    try:
        store = resolve_veeva_credential_store(scope, options=opts, for_write=False)
    except ConfigurationError:
        if raise_on_config_error:
            raise
        return VeevaCredentialStoreStatus(backend="none", state="error", source="none")

    if store is None:
        return VeevaCredentialStoreStatus(backend="none", state="unconfigured", source="none")

    backend_name = store.backend_name
    vault_permissions: str | None = None
    resolved_vault_path: str | None = None
    if isinstance(store, EncryptedFileVeevaCredentialStore):
        inspected = _inspect_encrypted_vault(store, scope)
        if isinstance(inspected, VeevaCredentialStoreStatus):
            return inspected
        vault_permissions, resolved_vault_path = inspected

    try:
        creds = store.get_credentials()
    except Exception:
        return VeevaCredentialStoreStatus(
            backend=backend_name,
            state="error",
            source="none",
            vault_permissions=vault_permissions,
            vault_path=resolved_vault_path,
        )
    if creds is None:
        return VeevaCredentialStoreStatus(
            backend=backend_name,
            state="empty",
            source="none",
            vault_permissions=vault_permissions,
            vault_path=resolved_vault_path,
        )
    return VeevaCredentialStoreStatus(
        backend=backend_name,
        state="configured",
        source=backend_name,
        auth_mode=creds.auth_mode,
        vault_permissions=vault_permissions,
        vault_path=resolved_vault_path,
    )


def load_stored_veeva_credentials(
    scope: VeevaCredentialScope,
    *,
    options: VeevaStoreOptions | None = None,
    unlock_session: VaultUnlockSession | None = None,
) -> VeevaCredentials | None:
    """Load stored Vault credentials for *scope*, returning None when no store or entry exists."""
    opts = _coerce_options(options, unlock_session)
    store = resolve_veeva_credential_store(scope, options=opts, for_write=False)
    if store is None:
        return None
    return store.get_credentials()


def save_veeva_credentials(
    scope: VeevaCredentialScope,
    credentials: VeevaCredentials,
    *,
    options: VeevaStoreOptions | None = None,
    unlock_session: VaultUnlockSession | None = None,
) -> VeevaCredentialStore:
    """Save *credentials* for *scope* in the active persistent Veeva credential store."""
    opts = _coerce_options(options, unlock_session)
    store = resolve_veeva_credential_store(scope, options=opts, for_write=True)
    if store is None:
        raise ConfigurationError(
            "No persistent Veeva credential backend is available. Install "
            "'imednet[keyring]' for OS keyring support or 'imednet[crypto]' "
            "for encrypted vault fallback."
        )
    store.set_credentials(credentials)
    return store


def clear_veeva_credentials(
    scope: VeevaCredentialScope,
    *,
    options: VeevaStoreOptions | None = None,
    unlock_session: VaultUnlockSession | None = None,
) -> VeevaCredentialStore | None:
    """Clear stored Vault credentials for *scope* from the active persistent store."""
    opts = _coerce_options(options, unlock_session)
    store = resolve_veeva_credential_store(scope, options=opts, for_write=False)
    if store is None:
        return None
    store.clear()
    return store


def can_save_veeva_credentials(
    *,
    sdk: Any = None,
    scope: VeevaCredentialScope | None = None,
    options: VeevaStoreOptions | None = None,
    unlock_session: VaultUnlockSession | None = None,
) -> bool:
    """Return True when saving Veeva credentials can succeed without extra unlock prompts."""
    opts = _coerce_options(options, unlock_session)
    try:
        if scope is None:
            effective_profile = resolve_effective_profile(opts.profile, sdk=sdk)
            scope = VeevaCredentialScope(
                profile=effective_profile, host="example.veevavault.com", vault_id=1
            )
        store = resolve_veeva_credential_store(scope, options=opts, for_write=True)
    except (ConfigurationError, ValueError):
        return False
    if store is None:
        return False
    if isinstance(store, EncryptedFileVeevaCredentialStore):
        return store.has_unlock_material()
    return True
