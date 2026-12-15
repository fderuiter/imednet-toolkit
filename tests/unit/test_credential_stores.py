"""Unit tests for pluggable CredentialStore backends, precedence, and secret redaction."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest
from cryptography.fernet import Fernet, InvalidToken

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
from imednet.utils.secrets import is_sensitive_key, redact_sensitive_payload


class FakePasswordDeleteError(Exception):
    """Fake keyring PasswordDeleteError matching keyring's exception class name."""


FakePasswordDeleteError.__name__ = "PasswordDeleteError"


class FakeKeyringBackend:
    """In-memory keyring backend for deterministic offline testing."""

    def __init__(self) -> None:
        self.storage: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, account: str) -> str | None:
        return self.storage.get((service, account))

    def set_password(self, service: str, account: str, password: str) -> None:
        self.storage[(service, account)] = password

    def delete_password(self, service: str, account: str) -> None:
        if (service, account) not in self.storage:
            raise FakePasswordDeleteError("entry not found")
        del self.storage[(service, account)]


@pytest.fixture(autouse=True)
def _clean_credential_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for key in (
        "IMEDNET_API_KEY",
        "IMEDNET_SECURITY_KEY",
        "IMEDNET_OIDC_TOKEN",
        "IMEDNET_SIMULATION_MODE",
        "IMEDNET_CREDENTIAL_BACKEND",
        "IMEDNET_VAULT_PATH",
        "IMEDNET_VAULT_KEY",
        "IMEDNET_VAULT_PASSPHRASE",
        "IMEDNET_CONFIG_ENCRYPTION_KEY",
        "IMEDNET_ENCRYPTION_KEY",
        "IMEDNET_OIDC_PUBLIC_KEY",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))


def test_credential_store_protocol_conformance(tmp_path: Path) -> None:
    """MemoryCredentialStore, KeyringCredentialStore, and EncryptedFileCredentialStore implement CredentialStore."""
    stores: list[Any] = [
        MemoryCredentialStore(),
        KeyringCredentialStore(backend=FakeKeyringBackend()),
        EncryptedFileCredentialStore(path=tmp_path / "vault.enc"),
    ]
    for store in stores:
        assert isinstance(store, CredentialSource)
        assert isinstance(store, CredentialStore)


def test_keyring_credential_store_crud_and_redacted_repr() -> None:
    """KeyringCredentialStore stores, retrieves, clears idempotently, and redacts repr."""
    backend = FakeKeyringBackend()
    store = KeyringCredentialStore(service_name="svc", account="acct", backend=backend)

    assert store.get_credentials() is None
    # Idempotent clear when empty
    store.clear()

    creds = Credentials(
        api_key="kr-api-secret-val",  # pragma: allowlist secret
        security_key="kr-sec-secret-val",  # pragma: allowlist secret
    )
    store.set_credentials(creds)
    assert store.get_credentials() == creds
    assert "kr-api-secret-val" not in repr(store)
    assert "kr-sec-secret-val" not in repr(store)
    assert "<redacted>" in repr(store)

    oidc_creds = Credentials(oidc_token="kr-oidc-secret-val")  # pragma: allowlist secret
    store.set_credentials(oidc_creds)
    assert store.get_credentials() == oidc_creds

    store.clear()
    assert store.get_credentials() is None
    store.clear()


def test_encrypted_file_store_fernet_key_crud_and_permissions(tmp_path: Path) -> None:
    """EncryptedFileCredentialStore encrypts with Fernet key and enforces 0600 permissions."""
    vault_path = tmp_path / "nested" / "credentials.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    store = EncryptedFileCredentialStore(path=vault_path, key=fernet_key)

    assert store.get_credentials() is None
    creds = Credentials(
        api_key="vault-api-secret-123",  # pragma: allowlist secret
        security_key="vault-sec-secret-456",  # pragma: allowlist secret
    )
    store.set_credentials(creds)

    assert vault_path.exists()
    raw_disk = vault_path.read_text(encoding="utf-8")
    assert "vault-api-secret-123" not in raw_disk
    assert "vault-sec-secret-456" not in raw_disk
    assert fernet_key not in repr(store)
    assert "<redacted>" in repr(store)

    if os.name == "posix":
        assert stat.S_IMODE(vault_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(vault_path.parent.stat().st_mode) == 0o700
        assert store.file_mode_octal() == "0600"

    assert store.get_credentials() == creds

    # Wrong key fails closed
    wrong_key = Fernet.generate_key().decode("ascii")
    wrong_store = EncryptedFileCredentialStore(path=vault_path, key=wrong_key)
    with pytest.raises(InvalidToken):
        wrong_store.get_credentials()

    # Clear removes file idempotently without needing key
    EncryptedFileCredentialStore(path=vault_path).clear()
    assert not vault_path.exists()
    EncryptedFileCredentialStore(path=vault_path).clear()


def test_encrypted_file_store_passphrase_crud_and_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """EncryptedFileCredentialStore supports PBKDF2 passphrase derivation and fails closed in load_config."""
    vault_path = tmp_path / "passphrase.enc"
    store = EncryptedFileCredentialStore(
        path=vault_path,
        passphrase="my-strong-vault-passphrase",  # pragma: allowlist secret
    )
    creds = Credentials(oidc_token="vault-oidc-token-xyz")  # pragma: allowlist secret
    store.set_credentials(creds)

    assert store.get_credentials() == creds

    # Wrong passphrase fails closed through load_config with generic ConfigurationError + cause_type
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(vault_path))
    monkeypatch.setenv("IMEDNET_VAULT_PASSPHRASE", "wrong-passphrase")

    with pytest.raises(ConfigurationError, match="Credential source lookup failed") as exc_info:
        load_config()
    assert exc_info.value.__suppress_context__ is True
    assert exc_info.value.cause_type is not None
    assert "wrong-passphrase" not in str(exc_info.value)
    assert "vault-oidc-token-xyz" not in str(exc_info.value)

    # Vault envelope with weakened PBKDF2 iteration count is rejected
    tampered = json.loads(vault_path.read_text(encoding="utf-8"))
    tampered["iterations"] = 1000
    vault_path.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid vault key derivation metadata"):
        store.get_credentials()


def test_resolve_credential_store_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """resolve_credential_store selects keyring when available and falls back to vault cleanly."""
    vault_path = tmp_path / "vault.enc"
    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(vault_path))

    # Disabled
    assert resolve_credential_store("none") is None

    # Invalid backend
    with pytest.raises(ConfigurationError, match="Invalid credential backend"):
        resolve_credential_store("unsupported-backend")

    # Auto mode with keyring available chooses keyring
    monkeypatch.setattr(KeyringCredentialStore, "is_available", classmethod(lambda cls, **kw: True))
    resolved = resolve_credential_store("auto")
    assert isinstance(resolved, KeyringCredentialStore)

    # Auto mode without keyring and without existing vault returns None for reads, vault for writes
    monkeypatch.setattr(
        KeyringCredentialStore, "is_available", classmethod(lambda cls, **kw: False)
    )
    assert resolve_credential_store("auto", for_write=False) is None
    write_store = resolve_credential_store("auto", for_write=True)
    assert isinstance(write_store, EncryptedFileCredentialStore)

    # Explicit vault backend
    explicit_vault = resolve_credential_store("vault", vault_path=vault_path)
    assert isinstance(explicit_vault, EncryptedFileCredentialStore)
    assert explicit_vault.path == vault_path


def test_load_config_four_tier_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Explicit args > caller CredentialSource > env vars > persistent CredentialStore."""
    vault_path = tmp_path / "precedence.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    vault_store = EncryptedFileCredentialStore(path=vault_path, key=fernet_key)
    vault_store.set_credentials(
        Credentials(
            api_key="stored-api",  # pragma: allowlist secret
            security_key="stored-sec",  # pragma: allowlist secret
        )
    )
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(vault_path))
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)

    # Tier 4: Persistent store alone
    cfg_stored = load_config()
    assert cfg_stored.api_key == "stored-api"  # pragma: allowlist secret
    assert cfg_stored.security_key == "stored-sec"  # pragma: allowlist secret

    # Tier 3: Env overrides persistent store
    monkeypatch.setenv("IMEDNET_API_KEY", "env-api")
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "env-sec")
    cfg_env = load_config()
    assert cfg_env.api_key == "env-api"  # pragma: allowlist secret
    assert cfg_env.security_key == "env-sec"  # pragma: allowlist secret

    # Tier 2: Caller CredentialSource overrides env and persistent store
    caller_source = MemoryCredentialStore(
        Credentials(
            api_key="caller-api",  # pragma: allowlist secret
            security_key="caller-sec",  # pragma: allowlist secret
        )
    )
    cfg_caller = load_config(credential_source=caller_source)
    assert cfg_caller.api_key == "caller-api"  # pragma: allowlist secret
    assert cfg_caller.security_key == "caller-sec"  # pragma: allowlist secret

    # Tier 1: Explicit args override caller source, env, and persistent store
    cfg_explicit = load_config(
        api_key="explicit-api",  # pragma: allowlist secret
        security_key="explicit-sec",  # pragma: allowlist secret
        credential_source=caller_source,
    )
    assert cfg_explicit.api_key == "explicit-api"  # pragma: allowlist secret
    assert cfg_explicit.security_key == "explicit-sec"  # pragma: allowlist secret

    # Explicit empty string suppresses fallback and fails validation
    with pytest.raises(ConfigurationError, match="API key is required"):
        load_config(api_key="", credential_source=caller_source)


def test_stored_oidc_token_does_not_override_env_api_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CI/Airflow env API keys must not be overridden by a locally stored OIDC token."""
    vault_path = tmp_path / "oidc_vault.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    vault_store = EncryptedFileCredentialStore(path=vault_path, key=fernet_key)
    vault_store.set_credentials(
        Credentials(oidc_token="local-stored-oidc-token")  # pragma: allowlist secret
    )

    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(vault_path))
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)
    monkeypatch.setenv("IMEDNET_API_KEY", "ci-api-key")
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "ci-sec-key")

    cfg = load_config()
    assert cfg.api_key == "ci-api-key"  # pragma: allowlist secret
    assert cfg.security_key == "ci-sec-key"  # pragma: allowlist secret
    assert cfg.oidc_token is None


def test_secret_redaction_covers_encryption_signing_oidc_and_vault_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """redact_sensitive_payload and _sanitize_cli_arg_error scrub encryption, signing, OIDC, and runtime secrets."""
    from imednet.cli.decorators import cli_secret_context, redact_cli_secrets
    from imednet.cli.utils.args import _sanitize_cli_arg_error

    # Payload redaction on string key=value pairs
    raw_text = (
        "IMEDNET_CONFIG_ENCRYPTION_KEY=cfg-enc-secret "
        "IMEDNET_ENCRYPTION_KEY=enc-secret "
        "IMEDNET_OIDC_PUBLIC_KEY=hmac-secret "
        "signing_key=sign-secret "
        "IMEDNET_VAULT_KEY=vault-key-secret "
        "IMEDNET_VAULT_PASSPHRASE=vault-pass-secret"  # pragma: allowlist secret
    )
    redacted = redact_sensitive_payload(raw_text)
    for secret in (
        "cfg-enc-secret",
        "enc-secret",
        "hmac-secret",
        "sign-secret",
        "vault-key-secret",
        "vault-pass-secret",
    ):
        assert secret not in redacted

    # Dict key classification
    for key_name in (
        "IMEDNET_CONFIG_ENCRYPTION_KEY",
        "IMEDNET_ENCRYPTION_KEY",
        "IMEDNET_OIDC_PUBLIC_KEY",
        "signing_key",
        "IMEDNET_VAULT_KEY",
        "IMEDNET_VAULT_PASSPHRASE",
    ):
        assert is_sensitive_key(key_name) is True

    # CLI env vars and runtime secrets in both redact_cli_secrets and _sanitize_cli_arg_error
    monkeypatch.setenv("IMEDNET_CONFIG_ENCRYPTION_KEY", "env-cfg-enc-999")
    monkeypatch.setenv("IMEDNET_ENCRYPTION_KEY", "env-enc-888")
    monkeypatch.setenv("IMEDNET_OIDC_PUBLIC_KEY", "env-oidc-hmac-777")
    monkeypatch.setenv("IMEDNET_VAULT_KEY", "env-vault-key-666")
    monkeypatch.setenv("IMEDNET_VAULT_PASSPHRASE", "env-vault-pass-555")

    with cli_secret_context("runtime-store-secret-444"):
        msg = (
            "Error with env-cfg-enc-999 and env-enc-888 and env-oidc-hmac-777 "
            "and env-vault-key-666 and env-vault-pass-555 and runtime-store-secret-444"
        )
        sanitized_arg = _sanitize_cli_arg_error(msg)
        sanitized_cli = redact_cli_secrets(msg)
        for token in (
            "env-cfg-enc-999",
            "env-enc-888",
            "env-oidc-hmac-777",
            "env-vault-key-666",
            "env-vault-pass-555",
            "runtime-store-secret-444",
        ):
            assert token not in sanitized_arg
            assert token not in sanitized_cli
