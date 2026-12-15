"""Unit and integration tests for pluggable CredentialStore backends and precedence."""

from __future__ import annotations

import os
import stat
import types
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from imednet.auth import (
    Credentials,
    CredentialSource,
    CredentialStore,
    EncryptedFileCredentialStore,
    KeyringCredentialStore,
    MemoryCredentialStore,
    resolve_credential_store,
)
from imednet.config import load_config
from imednet.errors import ConfigurationError


class _FakePasswordDeleteError(Exception):
    """Fake keyring.errors.PasswordDeleteError."""


class _FakeKeyringBackend:
    priority = 5


class _FakeFailKeyringBackend:
    priority = 0


class _FakeKeyringModule:
    """In-memory stand-in for the optional `keyring` module."""

    def __init__(self, *, available: bool = True, fail_on_get: bool = False) -> None:
        self._data: dict[tuple[str, str], str] = {}
        self._available = available
        self._fail_on_get = fail_on_get
        self.errors = types.SimpleNamespace(PasswordDeleteError=_FakePasswordDeleteError)

    def get_keyring(self) -> object:
        return _FakeKeyringBackend() if self._available else _FakeFailKeyringBackend()

    def get_password(self, service: str, username: str) -> str | None:
        if self._fail_on_get:
            raise RuntimeError("keyring daemon unavailable: secret-token-should-not-leak")
        return self._data.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self._data[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        key = (service, username)
        if key not in self._data:
            raise _FakePasswordDeleteError("not found")
        del self._data[key]


def test_credential_store_protocol_conformance() -> None:
    """MemoryCredentialStore, KeyringCredentialStore, and EncryptedFileCredentialStore satisfy CredentialStore."""
    mem = MemoryCredentialStore(Credentials(api_key="mem-api", security_key="mem-sec"))
    kr = KeyringCredentialStore(keyring_module=_FakeKeyringModule())
    vault = EncryptedFileCredentialStore(path="/tmp/unused-imednet-test.vault", vault_key="pass")

    for store in (mem, kr, vault):
        assert isinstance(store, CredentialSource)
        assert isinstance(store, CredentialStore)
        assert "<redacted>" in repr(store)
        assert "mem-api" not in repr(store)
        assert "mem-sec" not in repr(store)
        assert "pass" not in repr(store)


def test_keyring_credential_store_roundtrip_and_clear() -> None:
    """KeyringCredentialStore persists, reads, clears, and redacts credentials."""
    fake_kr = _FakeKeyringModule(available=True)
    assert KeyringCredentialStore.is_available(keyring_module=fake_kr) is True

    store = KeyringCredentialStore(keyring_module=fake_kr)
    assert store.get_credentials() is None

    creds = Credentials(api_key="kr-api-key", security_key="kr-security-key")
    store.set_credentials(creds)
    loaded = store.get_credentials()
    assert loaded == creds
    assert "kr-api-key" not in repr(store)
    assert "kr-security-key" not in repr(store)

    store.clear()
    assert store.get_credentials() is None
    # Idempotent clear when already absent
    store.clear()


def test_keyring_credential_store_unavailable_backend() -> None:
    """KeyringCredentialStore.is_available returns False for fail/priority-0 backends."""
    fake_fail = _FakeKeyringModule(available=False)
    assert KeyringCredentialStore.is_available(keyring_module=fake_fail) is False


@pytest.mark.parametrize(
    "vault_secret",
    [
        "my-strong-vault-passphrase",  # pragma: allowlist secret
        Fernet.generate_key().decode("ascii"),
    ],
)
def test_encrypted_file_credential_store_roundtrip_and_0600_permissions(
    tmp_path: Path,
    vault_secret: str,
) -> None:
    """EncryptedFileCredentialStore encrypts with Fernet, enforces 0600, and clears cleanly."""
    vault_file = tmp_path / "nested" / "credentials.vault"
    store = EncryptedFileCredentialStore(path=vault_file, vault_key=vault_secret)
    assert store.get_credentials() is None
    assert not store.exists()

    creds = Credentials(
        api_key="vault-api-secret",  # pragma: allowlist secret
        security_key="vault-sec-secret",  # pragma: allowlist secret
    )
    store.set_credentials(creds)
    assert store.exists()

    if os.name == "posix":
        mode = stat.S_IMODE(vault_file.stat().st_mode)
        assert mode == 0o600

    # Raw file on disk must not contain plaintext secrets
    raw_disk = vault_file.read_text(encoding="utf-8")
    assert "vault-api-secret" not in raw_disk
    assert "vault-sec-secret" not in raw_disk

    loaded = store.get_credentials()
    assert loaded == creds
    assert "vault-api-secret" not in repr(store)
    assert str(vault_secret) not in repr(store)

    # Wrong key fails decryption
    wrong_store = EncryptedFileCredentialStore(path=vault_file, vault_key="wrong-passphrase")
    with pytest.raises(ValueError, match="Failed to decrypt|valid Fernet key"):
        wrong_store.get_credentials()

    store.clear()
    assert not store.exists()
    assert store.get_credentials() is None


def test_resolve_credential_store_auto_prefers_keyring_and_falls_back_to_vault(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resolver selects keyring when available and falls back to encrypted vault on headless hosts."""
    monkeypatch.delenv("IMEDNET_CREDENTIAL_BACKEND", raising=False)
    monkeypatch.delenv("IMEDNET_VAULT_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_CREDENTIAL_VAULT_PATH", raising=False)

    fake_kr = _FakeKeyringModule(available=True)
    chosen_kr = resolve_credential_store(keyring_module=fake_kr, create_if_missing=True)
    assert isinstance(chosen_kr, KeyringCredentialStore)

    fake_headless = _FakeKeyringModule(available=False)
    vault_path = tmp_path / "credentials.vault"
    chosen_vault = resolve_credential_store(
        keyring_module=fake_headless,
        vault_path=vault_path,
        create_if_missing=True,
    )
    assert isinstance(chosen_vault, EncryptedFileCredentialStore)
    assert chosen_vault.path == vault_path

    # Without create_if_missing or existing vault file, auto returns None on headless host
    assert (
        resolve_credential_store(
            keyring_module=fake_headless,
            vault_path=vault_path,
            create_if_missing=False,
        )
        is None
    )

    # Backend=none disables persistent store
    assert resolve_credential_store(backend="none", keyring_module=fake_kr) is None

    # Unknown backend raises ConfigurationError
    with pytest.raises(ConfigurationError, match="Invalid credential backend"):
        resolve_credential_store(backend="invalid-backend")


def test_load_config_four_tier_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit args > caller CredentialSource > IMEDNET_* env vars > persistent store."""
    vault_path = tmp_path / "credentials.vault"
    vault_key = "precedence-test-passphrase"  # pragma: allowlist secret
    vault = EncryptedFileCredentialStore(path=vault_path, vault_key=vault_key)
    vault.set_credentials(
        Credentials(
            api_key="stored-api",  # pragma: allowlist secret
            security_key="stored-sec",  # pragma: allowlist secret
        )
    )

    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_CREDENTIAL_VAULT_PATH", str(vault_path))
    monkeypatch.setenv("IMEDNET_VAULT_KEY", vault_key)
    monkeypatch.delenv("IMEDNET_API_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_SECURITY_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_OIDC_TOKEN", raising=False)
    monkeypatch.delenv("IMEDNET_SIMULATION_MODE", raising=False)

    # Tier 4: persistent stored credentials used when nothing higher is set
    cfg_stored = load_config()
    assert cfg_stored.api_key == "stored-api"  # pragma: allowlist secret
    assert cfg_stored.security_key == "stored-sec"  # pragma: allowlist secret

    # Tier 3: env vars override persistent stored credentials
    monkeypatch.setenv("IMEDNET_API_KEY", "env-api")
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "env-sec")
    cfg_env = load_config()
    assert cfg_env.api_key == "env-api"  # pragma: allowlist secret
    assert cfg_env.security_key == "env-sec"  # pragma: allowlist secret

    # Tier 2: caller-provided CredentialSource overrides env vars and persistent store
    caller_source = MemoryCredentialStore(
        Credentials(
            api_key="caller-api",  # pragma: allowlist secret
            security_key="caller-sec",  # pragma: allowlist secret
        )
    )
    cfg_caller = load_config(credential_source=caller_source)
    assert cfg_caller.api_key == "caller-api"  # pragma: allowlist secret
    assert cfg_caller.security_key == "caller-sec"  # pragma: allowlist secret

    # Tier 1: explicit arguments override caller CredentialSource, env vars, and persistent store
    cfg_explicit = load_config(
        api_key="explicit-api",  # pragma: allowlist secret
        security_key="explicit-sec",  # pragma: allowlist secret
        credential_source=caller_source,
    )
    assert cfg_explicit.api_key == "explicit-api"  # pragma: allowlist secret
    assert cfg_explicit.security_key == "explicit-sec"  # pragma: allowlist secret


def test_load_config_env_overrides_locked_or_stale_persistent_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CI/Airflow env credentials never fail or get overridden by a locked or OIDC local vault."""
    vault_path = tmp_path / "credentials.vault"
    vault = EncryptedFileCredentialStore(path=vault_path, vault_key="correct-key")
    vault.set_credentials(Credentials(oidc_token="stale-local-oidc-token"))

    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_CREDENTIAL_VAULT_PATH", str(vault_path))
    monkeypatch.delenv("IMEDNET_VAULT_KEY", raising=False)  # Vault is locked!
    monkeypatch.setenv("IMEDNET_API_KEY", "ci-api-key")
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "ci-security-key")
    monkeypatch.delenv("IMEDNET_OIDC_TOKEN", raising=False)

    cfg = load_config()
    assert cfg.api_key == "ci-api-key"  # pragma: allowlist secret
    assert cfg.security_key == "ci-security-key"  # pragma: allowlist secret
    assert cfg.oidc_token is None


def test_load_config_fails_closed_on_persistent_store_lookup_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Persistent backend errors fail closed with generic ConfigurationError and cause_type."""
    vault_path = tmp_path / "credentials.vault"
    vault = EncryptedFileCredentialStore(path=vault_path, vault_key="correct-key")
    vault.set_credentials(
        Credentials(
            api_key="stored-api",  # pragma: allowlist secret
            security_key="stored-sec",  # pragma: allowlist secret
        )
    )

    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_CREDENTIAL_VAULT_PATH", str(vault_path))
    monkeypatch.setenv("IMEDNET_VAULT_KEY", "wrong-key-value")
    monkeypatch.delenv("IMEDNET_API_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_SECURITY_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_OIDC_TOKEN", raising=False)

    with pytest.raises(ConfigurationError, match="Credential source lookup failed") as exc_info:
        load_config()
    assert exc_info.value.__suppress_context__ is True
    assert exc_info.value.cause_type == "ValueError"
    assert "wrong-key-value" not in str(exc_info.value)
    assert "stored-api" not in str(exc_info.value)


def test_missing_credential_hints_mention_imednet_auth_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing credential ConfigurationError hints direct users to `imednet auth login`."""
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "none")
    monkeypatch.delenv("IMEDNET_API_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_SECURITY_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_OIDC_TOKEN", raising=False)
    monkeypatch.delenv("IMEDNET_SIMULATION_MODE", raising=False)

    with pytest.raises(ConfigurationError) as exc_info:
        load_config()
    assert exc_info.value.hint is not None
    assert "imednet auth login" in exc_info.value.hint


def test_encrypted_vault_corrupted_payloads_and_empty_keys(tmp_path: Path) -> None:
    """EncryptedFileCredentialStore rejects empty keys and malformed vault envelopes."""
    vault_file = tmp_path / "bad.vault"
    with pytest.raises(ValueError, match="cannot be empty"):
        EncryptedFileCredentialStore(path=vault_file, vault_key="   ").set_credentials(
            Credentials(oidc_token="tok")
        )

    vault_file.write_text('{"version": 99}', encoding="utf-8")
    with pytest.raises(ValueError, match="Unsupported or corrupted"):
        EncryptedFileCredentialStore(path=vault_file, vault_key="pw").get_credentials()

    vault_file.write_text('{"version": 1, "kdf": "unknown", "ciphertext": "abc"}', encoding="utf-8")
    with pytest.raises(ValueError, match="Unsupported credential vault KDF"):
        EncryptedFileCredentialStore(path=vault_file, vault_key="pw").get_credentials()

    vault_file.write_text(
        '{"version": 1, "kdf": "pbkdf2-sha256", "ciphertext": ""}', encoding="utf-8"
    )
    with pytest.raises(ValueError, match="missing ciphertext"):
        EncryptedFileCredentialStore(path=vault_file, vault_key="pw").get_credentials()

    vault_file.write_text(
        '{"version": 1, "kdf": "pbkdf2-sha256", "ciphertext": "abc", "salt": 123}',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="KDF metadata is invalid"):
        EncryptedFileCredentialStore(path=vault_file, vault_key="pw").get_credentials()


def test_resolve_credential_store_explicit_unavailable_backends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicitly requesting an unavailable backend raises ConfigurationError."""
    fake_fail = _FakeKeyringModule(available=False)
    with pytest.raises(ConfigurationError, match="OS keyring credential store is unavailable"):
        resolve_credential_store(backend="keyring", keyring_module=fake_fail)

    monkeypatch.setattr(
        EncryptedFileCredentialStore, "is_available", classmethod(lambda cls: False)
    )
    with pytest.raises(ConfigurationError, match="Encrypted vault credential store is unavailable"):
        resolve_credential_store(backend="vault")
