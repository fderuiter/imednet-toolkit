"""Unit tests for pluggable CredentialStore backends, precedence, and secret redaction."""

from __future__ import annotations

import importlib.util
import json
import multiprocessing
import os
import stat
import threading
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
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

    # Clear without unlock material fails closed and preserves the vault file
    with pytest.raises(ConfigurationError):
        EncryptedFileCredentialStore(path=vault_path).clear()
    assert vault_path.exists()
    assert store.get_credentials() == creds

    # Keyed clear removes the vault file once empty and is idempotent
    store.clear()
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


def test_resolve_credential_store_auto_prefers_explicit_vault_intent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Auto mode selects encrypted vault ahead of OS keyring on explicit args or active vault env."""
    monkeypatch.setattr(KeyringCredentialStore, "is_available", classmethod(lambda cls, **kw: True))
    missing_vault = tmp_path / "missing.enc"
    existing_vault = tmp_path / "existing.enc"
    existing_vault.write_text("{}", encoding="utf-8")

    # Explicit caller arguments override available OS keyring
    by_path = resolve_credential_store("auto", vault_path=missing_vault)
    assert isinstance(by_path, EncryptedFileCredentialStore)
    assert by_path.path == missing_vault

    by_key = resolve_credential_store("auto", vault_key="caller-key")  # pragma: allowlist secret
    assert isinstance(by_key, EncryptedFileCredentialStore)

    by_pass = resolve_credential_store(
        "auto",
        vault_passphrase="caller-pass",  # pragma: allowlist secret
    )
    assert isinstance(by_pass, EncryptedFileCredentialStore)

    # Active env unlock material overrides available OS keyring
    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(missing_vault))
    monkeypatch.setenv("IMEDNET_VAULT_KEY", "env-key-value")
    env_key_store = resolve_credential_store("auto")
    assert isinstance(env_key_store, EncryptedFileCredentialStore)
    assert env_key_store.path == missing_vault
    monkeypatch.delenv("IMEDNET_VAULT_KEY")

    monkeypatch.setenv("IMEDNET_VAULT_PASSPHRASE", "env-passphrase-value")
    env_pass_store = resolve_credential_store("auto")
    assert isinstance(env_pass_store, EncryptedFileCredentialStore)
    monkeypatch.delenv("IMEDNET_VAULT_PASSPHRASE")

    # Existing IMEDNET_VAULT_PATH file overrides available OS keyring
    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(existing_vault))
    env_existing_store = resolve_credential_store("auto")
    assert isinstance(env_existing_store, EncryptedFileCredentialStore)
    assert env_existing_store.path == existing_vault

    # Non-existent IMEDNET_VAULT_PATH without unlock material keeps keyring-first selection
    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(missing_vault))
    assert isinstance(resolve_credential_store("auto"), KeyringCredentialStore)

    # Explicit backend="keyring" and backend="none" still override vault arguments/env
    monkeypatch.setenv("IMEDNET_VAULT_KEY", "env-key-value")
    assert isinstance(
        resolve_credential_store("keyring", vault_path=existing_vault),
        KeyringCredentialStore,
    )
    assert resolve_credential_store("none", vault_path=existing_vault) is None


def test_resolve_credential_store_auto_explicit_vault_fails_fast_without_crypto(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explicit vault intent in auto mode raises ConfigurationError when cryptography is missing."""
    vault_path = tmp_path / "no_crypto.enc"
    monkeypatch.setattr(KeyringCredentialStore, "is_available", classmethod(lambda cls, **kw: True))
    monkeypatch.setattr(
        EncryptedFileCredentialStore, "is_available", classmethod(lambda cls: False)
    )

    with pytest.raises(ConfigurationError, match=r"imednet\[crypto\]"):
        resolve_credential_store("auto", vault_path=vault_path)

    monkeypatch.setenv("IMEDNET_VAULT_KEY", "env-key-value")
    with pytest.raises(ConfigurationError, match=r"imednet\[crypto\]"):
        resolve_credential_store("auto")


def test_load_config_auto_mode_reads_vault_when_keyring_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """load_config() reads encrypted vault in auto mode when vault unlock material is set."""
    vault_path = tmp_path / "auto_vault.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    vault_store = EncryptedFileCredentialStore(path=vault_path, key=fernet_key)
    vault_store.set_credentials(
        Credentials(
            api_key="vault-auto-api",  # pragma: allowlist secret
            security_key="vault-auto-sec",  # pragma: allowlist secret
        )
    )

    fake_kr = FakeKeyringBackend()
    KeyringCredentialStore(backend=fake_kr).set_credentials(
        Credentials(
            api_key="keyring-other-api",  # pragma: allowlist secret
            security_key="keyring-other-sec",  # pragma: allowlist secret
        )
    )
    monkeypatch.setattr(KeyringCredentialStore, "is_available", classmethod(lambda cls, **kw: True))
    monkeypatch.setattr(KeyringCredentialStore, "_resolve_backend", lambda self: fake_kr)

    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(vault_path))
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)

    cfg = load_config()
    assert cfg.api_key == "vault-auto-api"  # pragma: allowlist secret
    assert cfg.security_key == "vault-auto-sec"  # pragma: allowlist secret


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


def test_keyring_profile_scoping_and_validation() -> None:
    """KeyringCredentialStore isolates default, named profiles, and rejects invalid names."""
    backend = FakeKeyringBackend()
    default_store = KeyringCredentialStore(backend=backend)
    uat_store = KeyringCredentialStore(profile="uat", backend=backend)
    prod_store = KeyringCredentialStore(profile="prod", backend=backend)
    named_default_store = KeyringCredentialStore(profile="default", backend=backend)

    assert default_store.account == "default"
    assert default_store.profile is None
    assert uat_store.account == "profile:uat"
    assert uat_store.profile == "uat"
    assert prod_store.account == "profile:prod"
    assert named_default_store.account == "profile:default"

    default_creds = Credentials(
        api_key="default-api",  # pragma: allowlist secret
        security_key="default-sec",  # pragma: allowlist secret
    )
    uat_creds = Credentials(
        api_key="uat-api",  # pragma: allowlist secret
        security_key="uat-sec",  # pragma: allowlist secret
    )
    prod_creds = Credentials(oidc_token="prod-oidc-token")  # pragma: allowlist secret
    named_default_creds = Credentials(oidc_token="named-default-oidc")  # pragma: allowlist secret

    default_store.set_credentials(default_creds)
    uat_store.set_credentials(uat_creds)
    prod_store.set_credentials(prod_creds)
    named_default_store.set_credentials(named_default_creds)

    assert default_store.get_credentials() == default_creds
    assert uat_store.get_credentials() == uat_creds
    assert prod_store.get_credentials() == prod_creds
    assert named_default_store.get_credentials() == named_default_creds

    # Clearing uat leaves default, prod, and named "default" untouched
    uat_store.clear()
    assert uat_store.get_credentials() is None
    assert default_store.get_credentials() == default_creds
    assert prod_store.get_credentials() == prod_creds
    assert named_default_store.get_credentials() == named_default_creds

    for bad_profile in ("", "   ", "../escape", "a/b", "a\\b"):
        with pytest.raises(ConfigurationError):
            KeyringCredentialStore(profile=bad_profile, backend=backend)
        with pytest.raises(ConfigurationError):
            resolve_credential_store("none", profile=bad_profile)


def test_encrypted_vault_v2_profile_isolation_clear_and_permissions(tmp_path: Path) -> None:
    """Version 2 vault isolates profiles, preserves 0600/0700, and deletes file only when empty."""
    vault_path = tmp_path / "vault_dir" / "credentials.enc"
    fernet_key = Fernet.generate_key().decode("ascii")

    default_store = EncryptedFileCredentialStore(path=vault_path, key=fernet_key)
    uat_store = EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="uat")
    prod_store = EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="prod")
    named_default = EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="default")

    assert "profile='uat'" in repr(uat_store)
    assert fernet_key not in repr(uat_store)

    default_creds = Credentials(
        api_key="vault-def-api",  # pragma: allowlist secret
        security_key="vault-def-sec",  # pragma: allowlist secret
    )
    uat_creds = Credentials(
        api_key="vault-uat-api",  # pragma: allowlist secret
        security_key="vault-uat-sec",  # pragma: allowlist secret
    )
    prod_creds = Credentials(oidc_token="vault-prod-oidc")  # pragma: allowlist secret
    named_def_creds = Credentials(oidc_token="vault-named-def-oidc")  # pragma: allowlist secret

    default_store.set_credentials(default_creds)
    uat_store.set_credentials(uat_creds)
    prod_store.set_credentials(prod_creds)
    named_default.set_credentials(named_def_creds)

    assert default_store.get_credentials() == default_creds
    assert uat_store.get_credentials() == uat_creds
    assert prod_store.get_credentials() == prod_creds
    assert named_default.get_credentials() == named_def_creds
    assert (
        EncryptedFileCredentialStore(
            path=vault_path, key=fernet_key, profile="staging"
        ).get_credentials()
        is None
    )

    # Clear single profile: file stays intact with 0600/0700 and other slots preserved
    uat_store.clear()
    assert vault_path.exists()
    assert uat_store.get_credentials() is None
    assert default_store.get_credentials() == default_creds
    assert prod_store.get_credentials() == prod_creds
    assert named_default.get_credentials() == named_def_creds
    if os.name == "posix":
        assert stat.S_IMODE(vault_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(vault_path.parent.stat().st_mode) == 0o700

    # Clear named profile without unlock material fails closed
    with pytest.raises(ConfigurationError):
        EncryptedFileCredentialStore(path=vault_path, profile="prod").clear()
    assert prod_store.get_credentials() == prod_creds

    # Removing remaining profiles deletes the vault file only when empty
    prod_store.clear()
    named_default.clear()
    assert vault_path.exists()
    assert default_store.get_credentials() == default_creds

    default_store.clear()
    assert not vault_path.exists()

    for bad_profile in ("", "../bad", "a/b"):
        with pytest.raises(ConfigurationError):
            EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile=bad_profile)


def test_encrypted_vault_v2_unscoped_clear_requires_unlock_and_clear_all_resets(
    tmp_path: Path,
) -> None:
    """Unscoped clear() fails closed without unlock material; clear_all() resets idempotently."""
    vault_path = tmp_path / "reset_dir" / "credentials.enc"
    fernet_key = Fernet.generate_key().decode("ascii")

    default_store = EncryptedFileCredentialStore(path=vault_path, key=fernet_key)
    uat_store = EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="uat")
    prod_store = EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="prod")

    default_creds = Credentials(
        api_key="reset-def-api",  # pragma: allowlist secret
        security_key="reset-def-sec",  # pragma: allowlist secret
    )
    uat_creds = Credentials(
        api_key="reset-uat-api",  # pragma: allowlist secret
        security_key="reset-uat-sec",  # pragma: allowlist secret
    )
    prod_creds = Credentials(oidc_token="reset-prod-oidc")  # pragma: allowlist secret

    default_store.set_credentials(default_creds)
    uat_store.set_credentials(uat_creds)
    prod_store.set_credentials(prod_creds)

    # Unscoped clear without unlock material fails closed and keeps all slots intact
    with pytest.raises(ConfigurationError, match="clear_all"):
        EncryptedFileCredentialStore(path=vault_path, profile=None).clear()
    assert vault_path.exists()
    assert default_store.get_credentials() == default_creds
    assert uat_store.get_credentials() == uat_creds
    assert prod_store.get_credentials() == prod_creds

    # Unscoped clear with unlock material clears only default and preserves named profiles
    default_store.clear()
    assert vault_path.exists()
    assert default_store.get_credentials() is None
    assert uat_store.get_credentials() == uat_creds
    assert prod_store.get_credentials() == prod_creds
    if os.name == "posix":
        assert stat.S_IMODE(vault_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(vault_path.parent.stat().st_mode) == 0o700

    # Explicit clear_all() unlinks the whole vault without unlock material and is idempotent
    EncryptedFileCredentialStore(path=vault_path).clear_all()
    assert not vault_path.exists()
    EncryptedFileCredentialStore(path=vault_path).clear_all()


def test_encrypted_vault_v1_compatibility_non_leakage_and_migration(tmp_path: Path) -> None:
    """Legacy v1 flat payload reads only as default, never leaks to named profiles, and migrates to v2."""
    vault_path = tmp_path / "legacy_v1.enc"
    fernet_key = Fernet.generate_key().decode("ascii")

    # Write a legacy version 1 flat payload directly
    v1_plaintext = json.dumps(
        {
            "api_key": "v1-default-api",  # pragma: allowlist secret
            "security_key": "v1-default-sec",  # pragma: allowlist secret
        }
    ).encode("utf-8")
    v1_envelope = {
        "version": 1,
        "kdf": "fernet",
        "ciphertext": Fernet(fernet_key.encode("ascii")).encrypt(v1_plaintext).decode("ascii"),
    }
    vault_path.write_text(json.dumps(v1_envelope) + "\n", encoding="utf-8")

    default_store = EncryptedFileCredentialStore(path=vault_path, key=fernet_key)
    uat_store = EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="uat")
    named_default = EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="default")

    # Legacy v1 reads strictly as default (profile=None) and never leaks into named profiles
    assert default_store.get_credentials() == Credentials(
        api_key="v1-default-api",  # pragma: allowlist secret
        security_key="v1-default-sec",  # pragma: allowlist secret
    )
    assert uat_store.get_credentials() is None
    assert named_default.get_credentials() is None

    # Writing a named profile migrates vault to v2 without losing default credentials
    uat_creds = Credentials(
        api_key="v2-uat-api",  # pragma: allowlist secret
        security_key="v2-uat-sec",  # pragma: allowlist secret
    )
    uat_store.set_credentials(uat_creds)

    migrated_envelope = json.loads(vault_path.read_text(encoding="utf-8"))
    assert migrated_envelope["version"] == 2
    assert default_store.get_credentials() == Credentials(
        api_key="v1-default-api",  # pragma: allowlist secret
        security_key="v1-default-sec",  # pragma: allowlist secret
    )
    assert uat_store.get_credentials() == uat_creds


def test_load_config_strict_profile_isolation_and_no_partial_key_mixing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Named profiles never fall back to default slot and partial keys never mix across tiers."""
    from imednet.profiles import CONFIG_FILE_ENV, ProfileConfig, upsert_profile

    cfg_path = tmp_path / "config.toml"
    vault_path = tmp_path / "isolated_vault.enc"
    fernet_key = Fernet.generate_key().decode("ascii")

    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(vault_path))
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)

    # Store valid default and prod credentials, but nothing for staging
    EncryptedFileCredentialStore(path=vault_path, key=fernet_key).set_credentials(
        Credentials(
            api_key="default-api",  # pragma: allowlist secret
            security_key="default-sec",  # pragma: allowlist secret
        )
    )
    EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="prod").set_credentials(
        Credentials(
            api_key="prod-api",  # pragma: allowlist secret
            security_key="prod-sec",  # pragma: allowlist secret
        )
    )
    upsert_profile(ProfileConfig(name="prod", base_url="https://edc.prod.example"))
    upsert_profile(ProfileConfig(name="staging", base_url="https://edc.staging.example"))

    # Named profile 'prod' loads its own slot
    cfg_prod = load_config(profile="prod")
    assert cfg_prod.api_key == "prod-api"  # pragma: allowlist secret
    assert cfg_prod.security_key == "prod-sec"  # pragma: allowlist secret

    # Named profile 'staging' with no stored credentials raises instead of falling back to default
    with pytest.raises(ConfigurationError, match="API key and security key are required"):
        load_config(profile="staging")

    # Partial key in env never mixes with persistent store security_key
    monkeypatch.setenv("IMEDNET_API_KEY", "partial-env-api")
    with pytest.raises(ConfigurationError, match="Security key is required"):
        load_config(profile="prod")
    monkeypatch.delenv("IMEDNET_API_KEY", raising=False)

    # Legacy profile defining only api_key never combines with security_key from persistent store
    partial_cfg_path = tmp_path / "partial_config.toml"
    partial_cfg_path.write_text(
        '[profiles.prod]\nbase_url = "https://edc.prod.example"\n'
        'api_key = "partial-profile-api"\n',  # pragma: allowlist secret
        encoding="utf-8",
    )
    monkeypatch.setenv(CONFIG_FILE_ENV, str(partial_cfg_path))
    with (
        pytest.warns(DeprecationWarning, match="deprecated plaintext credentials"),
        pytest.raises(ConfigurationError, match="Security key is required"),
    ):
        load_config(profile="prod")


@pytest.mark.parametrize(
    "probe_error",
    [
        ModuleNotFoundError("No module named 'cryptography'"),
        ValueError("cryptography.__spec__ is None"),
    ],
)
def test_vault_probe_handles_missing_parent_package_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    probe_error: Exception,
) -> None:
    """Dotted find_spec errors for cryptography.fernet degrade cleanly to unavailable."""
    original_find_spec = importlib.util.find_spec

    def fake_find_spec(name: str, package: str | None = None) -> Any:
        if name == "cryptography.fernet":
            raise probe_error
        return original_find_spec(name, package)

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    monkeypatch.setattr(
        KeyringCredentialStore, "is_available", classmethod(lambda cls, **kw: False)
    )
    monkeypatch.chdir(tmp_path)

    assert EncryptedFileCredentialStore.is_available() is False
    assert resolve_credential_store("auto", for_write=False) is None

    with pytest.raises(ConfigurationError, match=r"imednet\[crypto\]"):
        resolve_credential_store("vault")

    with pytest.raises(ConfigurationError, match="API key and security key are required"):
        load_config()

    from imednet.config import dotenv_fallback_context

    with dotenv_fallback_context(
        {
            "IMEDNET_API_KEY": "dotenv-fallback-api",  # pragma: allowlist secret
            "IMEDNET_SECURITY_KEY": "dotenv-fallback-sec",  # pragma: allowlist secret
        }
    ):
        cfg = load_config()
    assert cfg.api_key == "dotenv-fallback-api"  # pragma: allowlist secret
    assert cfg.security_key == "dotenv-fallback-sec"  # pragma: allowlist secret


@pytest.mark.skipif(os.name != "posix", reason="POSIX file permission semantics")
def test_encrypted_file_store_preserves_preexisting_shared_parent_permissions(
    tmp_path: Path,
) -> None:
    """Writing and clearing a vault keeps pre-existing 0755 parent permissions and 0600 file mode."""
    shared_dir = tmp_path / "shared_parent"
    shared_dir.mkdir(mode=0o755)
    os.chmod(shared_dir, 0o755)
    vault_path = shared_dir / "credentials.enc"
    fernet_key = Fernet.generate_key().decode("ascii")

    default_store = EncryptedFileCredentialStore(path=vault_path, key=fernet_key)
    uat_store = EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="uat")

    default_creds = Credentials(
        api_key="shared-def-api",  # pragma: allowlist secret
        security_key="shared-def-sec",  # pragma: allowlist secret
    )
    uat_creds = Credentials(
        api_key="shared-uat-api",  # pragma: allowlist secret
        security_key="shared-uat-sec",  # pragma: allowlist secret
    )

    default_store.set_credentials(default_creds)
    uat_store.set_credentials(uat_creds)

    assert stat.S_IMODE(shared_dir.stat().st_mode) == 0o755
    assert stat.S_IMODE(vault_path.stat().st_mode) == 0o600

    # Clearing one profile rewrites the vault while preserving shared parent permissions
    uat_store.clear()
    assert vault_path.exists()
    assert default_store.get_credentials() == default_creds
    assert uat_store.get_credentials() is None
    assert stat.S_IMODE(shared_dir.stat().st_mode) == 0o755
    assert stat.S_IMODE(vault_path.stat().st_mode) == 0o600

    # Clearing the last remaining slot unlinks the vault without altering parent permissions
    default_store.clear()
    assert not vault_path.exists()
    assert stat.S_IMODE(shared_dir.stat().st_mode) == 0o755


@pytest.mark.skipif(os.name != "posix", reason="POSIX file permission semantics")
def test_encrypted_file_store_suppresses_parent_chmod_oserror_but_not_file_chmod(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PermissionError/OSError on parent chmod does not fail writes or clears; file chmod stays fatal."""
    # Use the dedicated default imednet vault directory so parent os.chmod is attempted on every write
    default_dir = tmp_path / "xdg" / "imednet"
    default_dir.mkdir(parents=True, mode=0o755)
    os.chmod(default_dir, 0o755)
    fernet_key = Fernet.generate_key().decode("ascii")

    default_store = EncryptedFileCredentialStore(key=fernet_key)
    uat_store = EncryptedFileCredentialStore(key=fernet_key, profile="uat")
    vault_path = default_store.path
    assert vault_path.parent.resolve() == default_dir.resolve()

    real_chmod = os.chmod
    parent_chmod_attempts = 0

    def chmod_denying_parent(path: os.PathLike[str] | str | int, mode: int) -> None:
        nonlocal parent_chmod_attempts
        if isinstance(path, (str, os.PathLike)) and Path(path).resolve() == default_dir.resolve():
            parent_chmod_attempts += 1
            raise PermissionError(1, "Operation not permitted", str(path))
        real_chmod(path, mode)

    monkeypatch.setattr(os, "chmod", chmod_denying_parent)

    default_creds = Credentials(
        api_key="nonowned-def-api",  # pragma: allowlist secret
        security_key="nonowned-def-sec",  # pragma: allowlist secret
    )
    uat_creds = Credentials(
        api_key="nonowned-uat-api",  # pragma: allowlist secret
        security_key="nonowned-uat-sec",  # pragma: allowlist secret
    )

    default_store.set_credentials(default_creds)
    uat_store.set_credentials(uat_creds)
    assert parent_chmod_attempts == 2
    assert default_store.get_credentials() == default_creds
    assert uat_store.get_credentials() == uat_creds
    assert stat.S_IMODE(vault_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(default_dir.stat().st_mode) == 0o755

    # Clearing one profile rewrites the vault and still suppresses parent PermissionError
    uat_store.clear()
    assert parent_chmod_attempts == 3
    assert default_store.get_credentials() == default_creds
    assert uat_store.get_credentials() is None
    assert stat.S_IMODE(vault_path.stat().st_mode) == 0o600

    # Vault file chmod failure remains fatal so credentials are never written with lax permissions
    def chmod_denying_file(path: os.PathLike[str] | str | int, mode: int) -> None:
        if isinstance(path, (str, os.PathLike)) and Path(path).resolve() != default_dir.resolve():
            raise PermissionError(1, "Operation not permitted", str(path))
        real_chmod(path, mode)

    monkeypatch.setattr(os, "chmod", chmod_denying_file)
    with pytest.raises(PermissionError):
        uat_store.set_credentials(uat_creds)


@pytest.mark.skipif(os.name != "posix", reason="POSIX file permission semantics")
def test_encrypted_file_store_secures_new_subdirs_and_default_vault_dir(
    tmp_path: Path,
) -> None:
    """Newly created subdirectories and the dedicated default imednet dir receive 0700 permissions."""
    fernet_key = Fernet.generate_key().decode("ascii")

    # 1. Newly created custom subdirectory gets 0700 parent and 0600 file
    new_subdir_vault = tmp_path / "brand_new" / "nested" / "credentials.enc"
    custom_store = EncryptedFileCredentialStore(path=new_subdir_vault, key=fernet_key)
    custom_store.set_credentials(
        Credentials(
            api_key="new-dir-api",  # pragma: allowlist secret
            security_key="new-dir-sec",  # pragma: allowlist secret
        )
    )
    assert stat.S_IMODE(new_subdir_vault.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(new_subdir_vault.stat().st_mode) == 0o600

    # 2. Dedicated default imednet vault directory gets 0700 even if pre-existing with 0755
    default_dir = tmp_path / "xdg" / "imednet"
    default_dir.mkdir(parents=True, mode=0o755)
    os.chmod(default_dir, 0o755)
    assert stat.S_IMODE(default_dir.stat().st_mode) == 0o755

    default_store = EncryptedFileCredentialStore(key=fernet_key)
    assert default_store.path.parent.resolve() == default_dir.resolve()
    default_store.set_credentials(
        Credentials(
            api_key="default-dir-api",  # pragma: allowlist secret
            security_key="default-dir-sec",  # pragma: allowlist secret
        )
    )
    assert stat.S_IMODE(default_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(default_store.path.stat().st_mode) == 0o600


def _mp_vault_set_worker(
    vault_path_str: str,
    fernet_key: str,
    profiles: list[str],
) -> None:
    """Subprocess worker that writes distinct profiles to a shared encrypted vault."""
    for profile in profiles:
        store = EncryptedFileCredentialStore(
            path=Path(vault_path_str),
            key=fernet_key,
            profile=profile,
        )
        store.set_credentials(
            Credentials(
                api_key=f"mp-api-{profile}",  # pragma: allowlist secret
                security_key=f"mp-sec-{profile}",  # pragma: allowlist secret
            )
        )


def _mp_vault_clear_worker(
    vault_path_str: str,
    fernet_key: str,
    profile: str,
) -> None:
    """Subprocess worker that clears a single profile from a shared encrypted vault."""
    EncryptedFileCredentialStore(
        path=Path(vault_path_str),
        key=fernet_key,
        profile=profile,
    ).clear()


def test_encrypted_vault_concurrent_threads_set_and_clear(tmp_path: Path) -> None:
    """Concurrent multi-thread set_credentials, clear, and clear_all serialize cleanly."""
    vault_path = tmp_path / "threaded" / "credentials.enc"
    lock_path = tmp_path / "threaded" / "credentials.enc.lock"
    fernet_key = Fernet.generate_key().decode("ascii")

    profile_names = [f"prof-{idx}" for idx in range(12)]
    barrier = threading.Barrier(len(profile_names))

    def _write_profile(name: str) -> None:
        barrier.wait()
        EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile=name).set_credentials(
            Credentials(
                api_key=f"thread-api-{name}",  # pragma: allowlist secret
                security_key=f"thread-sec-{name}",  # pragma: allowlist secret
            )
        )

    with ThreadPoolExecutor(max_workers=len(profile_names)) as executor:
        futures = [executor.submit(_write_profile, name) for name in profile_names]
        for future in futures:
            future.result()

    for name in profile_names:
        stored = EncryptedFileCredentialStore(
            path=vault_path, key=fernet_key, profile=name
        ).get_credentials()
        assert stored == Credentials(
            api_key=f"thread-api-{name}",  # pragma: allowlist secret
            security_key=f"thread-sec-{name}",  # pragma: allowlist secret
        )

    assert lock_path.exists()
    if os.name == "posix":
        assert stat.S_IMODE(vault_path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(lock_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(vault_path.stat().st_mode) == 0o600

    # Concurrent clears of half the profiles + writes of new profiles
    to_clear = profile_names[:6]
    to_keep = profile_names[6:]
    to_add = [f"prof-extra-{idx}" for idx in range(4)]
    mixed_barrier = threading.Barrier(len(to_clear) + len(to_add))

    def _clear_profile(name: str) -> None:
        mixed_barrier.wait()
        EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile=name).clear()

    def _add_profile(name: str) -> None:
        mixed_barrier.wait()
        EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile=name).set_credentials(
            Credentials(oidc_token=f"thread-oidc-{name}")  # pragma: allowlist secret
        )

    with ThreadPoolExecutor(max_workers=len(to_clear) + len(to_add)) as executor:
        futures = [executor.submit(_clear_profile, name) for name in to_clear] + [
            executor.submit(_add_profile, name) for name in to_add
        ]
        for future in futures:
            future.result()

    for name in to_clear:
        assert (
            EncryptedFileCredentialStore(
                path=vault_path, key=fernet_key, profile=name
            ).get_credentials()
            is None
        )
    for name in to_keep:
        assert EncryptedFileCredentialStore(
            path=vault_path, key=fernet_key, profile=name
        ).get_credentials() == Credentials(
            api_key=f"thread-api-{name}",  # pragma: allowlist secret
            security_key=f"thread-sec-{name}",  # pragma: allowlist secret
        )
    for name in to_add:
        assert EncryptedFileCredentialStore(
            path=vault_path, key=fernet_key, profile=name
        ).get_credentials() == Credentials(
            oidc_token=f"thread-oidc-{name}",  # pragma: allowlist secret
        )

    # Concurrent final clears and clear_all never raise FileNotFoundError
    remaining = to_keep + to_add
    final_barrier = threading.Barrier(len(remaining) + 1)

    def _final_clear(name: str) -> None:
        final_barrier.wait()
        EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile=name).clear()

    def _final_clear_all() -> None:
        final_barrier.wait()
        EncryptedFileCredentialStore(path=vault_path).clear_all()

    with ThreadPoolExecutor(max_workers=len(remaining) + 1) as executor:
        futures = [executor.submit(_final_clear, name) for name in remaining]
        futures.append(executor.submit(_final_clear_all))
        for future in futures:
            future.result()

    assert not vault_path.exists()
    assert lock_path.exists()


def test_encrypted_vault_concurrent_processes_set_and_clear(tmp_path: Path) -> None:
    """Concurrent multi-process set_credentials and clear do not drop profiles or race on unlink."""
    vault_path = tmp_path / "multiproc" / "credentials.enc"
    lock_path = tmp_path / "multiproc" / "credentials.enc.lock"
    fernet_key = Fernet.generate_key().decode("ascii")

    batches = [[f"proc-{worker}-{slot}" for slot in range(2)] for worker in range(6)]
    all_profiles = [name for batch in batches for name in batch]
    mp_ctx = multiprocessing.get_context("spawn")

    with ProcessPoolExecutor(max_workers=6, mp_context=mp_ctx) as executor:
        futures = [
            executor.submit(_mp_vault_set_worker, str(vault_path), fernet_key, batch)
            for batch in batches
        ]
        for future in futures:
            future.result()

    for name in all_profiles:
        assert EncryptedFileCredentialStore(
            path=vault_path, key=fernet_key, profile=name
        ).get_credentials() == Credentials(
            api_key=f"mp-api-{name}",  # pragma: allowlist secret
            security_key=f"mp-sec-{name}",  # pragma: allowlist secret
        )

    # Concurrently clear half the profiles across processes
    first_half = all_profiles[:6]
    second_half = all_profiles[6:]
    with ProcessPoolExecutor(max_workers=6, mp_context=mp_ctx) as executor:
        futures = [
            executor.submit(_mp_vault_clear_worker, str(vault_path), fernet_key, name)
            for name in first_half
        ]
        for future in futures:
            future.result()

    for name in first_half:
        assert (
            EncryptedFileCredentialStore(
                path=vault_path, key=fernet_key, profile=name
            ).get_credentials()
            is None
        )
    for name in second_half:
        assert EncryptedFileCredentialStore(
            path=vault_path, key=fernet_key, profile=name
        ).get_credentials() == Credentials(
            api_key=f"mp-api-{name}",  # pragma: allowlist secret
            security_key=f"mp-sec-{name}",  # pragma: allowlist secret
        )

    # Concurrently clear the remaining profiles across processes
    with ProcessPoolExecutor(max_workers=6, mp_context=mp_ctx) as executor:
        futures = [
            executor.submit(_mp_vault_clear_worker, str(vault_path), fernet_key, name)
            for name in second_half
        ]
        for future in futures:
            future.result()

    assert not vault_path.exists()
    assert lock_path.exists()
    if os.name == "posix":
        assert stat.S_IMODE(lock_path.stat().st_mode) == 0o600


def test_encrypted_vault_preserves_pbkdf2_kdf_when_both_env_vars_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Updating or clearing a pbkdf2-sha256 vault with both env vars set preserves KDF and rotates salt."""
    vault_path = tmp_path / "pbkdf2_preserve.enc"
    passphrase = "vault-pbkdf2-passphrase"  # pragma: allowlist secret
    fernet_key = Fernet.generate_key().decode("ascii")

    alpha_creds = Credentials(
        api_key="pbkdf2-alpha-api",  # pragma: allowlist secret
        security_key="pbkdf2-alpha-sec",  # pragma: allowlist secret
    )
    beta_creds = Credentials(
        api_key="pbkdf2-beta-api",  # pragma: allowlist secret
        security_key="pbkdf2-beta-sec",  # pragma: allowlist secret
    )

    monkeypatch.setenv("IMEDNET_VAULT_PASSPHRASE", passphrase)
    EncryptedFileCredentialStore(path=vault_path, profile="alpha").set_credentials(alpha_creds)

    env_after_create = json.loads(vault_path.read_text(encoding="utf-8"))
    assert env_after_create["kdf"] == "pbkdf2-sha256"
    salt_1 = env_after_create["salt"]

    # Set both IMEDNET_VAULT_KEY and IMEDNET_VAULT_PASSPHRASE; write must keep pbkdf2-sha256
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)
    EncryptedFileCredentialStore(path=vault_path, profile="beta").set_credentials(beta_creds)

    env_after_update = json.loads(vault_path.read_text(encoding="utf-8"))
    assert env_after_update["kdf"] == "pbkdf2-sha256"
    salt_2 = env_after_update["salt"]
    assert salt_2 != salt_1

    # Clearing one profile with both env vars set also keeps pbkdf2-sha256 with a fresh salt
    EncryptedFileCredentialStore(path=vault_path, profile="alpha").clear()

    env_after_clear = json.loads(vault_path.read_text(encoding="utf-8"))
    assert env_after_clear["kdf"] == "pbkdf2-sha256"
    salt_3 = env_after_clear["salt"]
    assert salt_3 != salt_2

    # Unset IMEDNET_VAULT_KEY to prove the vault is still unlockable with passphrase alone
    monkeypatch.delenv("IMEDNET_VAULT_KEY")
    assert EncryptedFileCredentialStore(path=vault_path, profile="alpha").get_credentials() is None
    assert (
        EncryptedFileCredentialStore(path=vault_path, profile="beta").get_credentials()
        == beta_creds
    )


def test_encrypted_vault_preserves_fernet_kdf_and_new_vault_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """New vaults prefer IMEDNET_VAULT_KEY over passphrase, and fernet vaults keep fernet KDF."""
    vault_path = tmp_path / "fernet_preserve.enc"
    passphrase = "vault-secondary-passphrase"  # pragma: allowlist secret
    fernet_key = Fernet.generate_key().decode("ascii")

    alpha_creds = Credentials(
        api_key="fernet-alpha-api",  # pragma: allowlist secret
        security_key="fernet-alpha-sec",  # pragma: allowlist secret
    )
    beta_creds = Credentials(
        api_key="fernet-beta-api",  # pragma: allowlist secret
        security_key="fernet-beta-sec",  # pragma: allowlist secret
    )

    # Creating a brand-new vault with both env vars set prefers Fernet key
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)
    monkeypatch.setenv("IMEDNET_VAULT_PASSPHRASE", passphrase)
    EncryptedFileCredentialStore(path=vault_path, profile="alpha").set_credentials(alpha_creds)

    env_after_create = json.loads(vault_path.read_text(encoding="utf-8"))
    assert env_after_create["kdf"] == "fernet"

    # Subsequent update and partial clear keep fernet KDF
    EncryptedFileCredentialStore(path=vault_path, profile="beta").set_credentials(beta_creds)
    assert json.loads(vault_path.read_text(encoding="utf-8"))["kdf"] == "fernet"

    EncryptedFileCredentialStore(path=vault_path, profile="alpha").clear()
    assert json.loads(vault_path.read_text(encoding="utf-8"))["kdf"] == "fernet"

    # Unset passphrase to verify vault remains unlockable with Fernet key alone
    monkeypatch.delenv("IMEDNET_VAULT_PASSPHRASE")
    assert EncryptedFileCredentialStore(path=vault_path, profile="alpha").get_credentials() is None
    assert (
        EncryptedFileCredentialStore(path=vault_path, profile="beta").get_credentials()
        == beta_creds
    )


def test_encrypted_vault_resolve_write_material_validation(tmp_path: Path) -> None:
    """_resolve_write_material fails closed when preferred_kdf material is missing or unsupported."""
    vault_path = tmp_path / "validation.enc"
    fernet_key = Fernet.generate_key().decode("ascii")

    key_only = EncryptedFileCredentialStore(path=vault_path, key=fernet_key)
    with pytest.raises(ConfigurationError, match="IMEDNET_VAULT_PASSPHRASE"):
        key_only._resolve_write_material(preferred_kdf="pbkdf2-sha256")

    pass_only = EncryptedFileCredentialStore(
        path=vault_path,
        passphrase="only-passphrase",  # pragma: allowlist secret
    )
    with pytest.raises(ConfigurationError, match="IMEDNET_VAULT_KEY"):
        pass_only._resolve_write_material(preferred_kdf="fernet")

    with pytest.raises(ValueError, match="Unsupported vault KDF"):
        key_only._resolve_write_material(preferred_kdf="argon2id")


def test_inspect_credential_store_vault_states_and_auth_mode_filtering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """inspect_credential_store reports empty, configured, locked, unconfigured, and error states safely."""
    from imednet.auth.stores import CredentialStoreStatus, inspect_credential_store

    vault_path = tmp_path / "inspect_vault.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    wrong_key = Fernet.generate_key().decode("ascii")

    # 1. Disabled backend -> unconfigured
    assert inspect_credential_store(backend="none", profile="uat") == CredentialStoreStatus(
        backend="none",
        state="unconfigured",
        source="none",
        auth_mode=None,
        vault_permissions=None,
    )

    # 2. Missing vault file -> empty
    assert inspect_credential_store(
        backend="vault", vault_path=vault_path, profile="uat"
    ) == CredentialStoreStatus(
        backend="vault",
        state="empty",
        source="none",
        auth_mode=None,
        vault_permissions=None,
    )

    # Populate vault with api-key for uat and oidc for prod
    EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="uat").set_credentials(
        Credentials(
            api_key="inspect-uat-api-secret",  # pragma: allowlist secret
            security_key="inspect-uat-sec-secret",  # pragma: allowlist secret
        )
    )
    EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="prod").set_credentials(
        Credentials(
            oidc_token="inspect-prod-oidc-secret",  # pragma: allowlist secret
        )
    )

    # 3. Unlocked vault -> configured with resolved auth_mode
    uat_status = inspect_credential_store(
        backend="vault", vault_path=vault_path, vault_key=fernet_key, profile="uat"
    )
    assert uat_status.backend == "vault"
    assert uat_status.state == "configured"
    assert uat_status.source == "vault"
    assert uat_status.auth_mode == "api-key"
    assert "inspect-uat-api-secret" not in repr(uat_status)

    prod_status = inspect_credential_store(
        backend="vault", vault_path=vault_path, vault_key=fernet_key, profile="prod"
    )
    assert prod_status.backend == "vault"
    assert prod_status.state == "configured"
    assert prod_status.source == "vault"
    assert prod_status.auth_mode == "oidc"
    assert "inspect-prod-oidc-secret" not in repr(prod_status)

    # 4. Profile absent from existing unlocked vault -> empty (preserving vault_permissions)
    missing_prof = inspect_credential_store(
        backend="vault", vault_path=vault_path, vault_key=fernet_key, profile="staging"
    )
    assert missing_prof.backend == "vault"
    assert missing_prof.state == "empty"
    assert missing_prof.source == "none"
    assert missing_prof.auth_mode is None
    assert missing_prof.vault_permissions is not None

    # 5. Auth mode mismatch filters out stored credentials -> configured state, source none
    filtered_status = inspect_credential_store(
        backend="vault",
        vault_path=vault_path,
        vault_key=fernet_key,
        profile="uat",
        auth_mode="oidc",
    )
    assert filtered_status.state == "configured"
    assert filtered_status.source == "none"
    assert filtered_status.auth_mode is None

    # 6. Locked vault (no key/passphrase) -> locked without prompting
    locked_status = inspect_credential_store(backend="vault", vault_path=vault_path, profile="uat")
    assert locked_status.backend == "vault"
    assert locked_status.state == "locked"
    assert locked_status.source == "none"
    assert locked_status.auth_mode is None
    assert locked_status.vault_permissions is not None

    # 7. Wrong key -> error
    error_status = inspect_credential_store(
        backend="vault", vault_path=vault_path, vault_key=wrong_key, profile="uat"
    )
    assert error_status.backend == "vault"
    assert error_status.state == "error"
    assert error_status.source == "none"
    assert error_status.auth_mode is None

    # 8. Invalid backend ConfigurationError -> error when raise_on_config_error=False, raises when True
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "bogus-backend")
    bad_cfg_status = inspect_credential_store(profile="uat")
    assert bad_cfg_status == CredentialStoreStatus(
        backend="none",
        state="error",
        source="none",
        auth_mode=None,
        vault_permissions=None,
    )
    with pytest.raises(ConfigurationError, match="Invalid credential backend"):
        inspect_credential_store(profile="uat", raise_on_config_error=True)


def test_inspect_credential_store_keyring_configured_empty_and_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """inspect_credential_store handles keyring configured, empty, and runtime read errors."""
    from imednet.auth.stores import inspect_credential_store

    fake_kr = FakeKeyringBackend()
    monkeypatch.setattr(KeyringCredentialStore, "is_available", classmethod(lambda cls, **kw: True))
    monkeypatch.setattr(KeyringCredentialStore, "_resolve_backend", lambda self: fake_kr)

    empty = inspect_credential_store(backend="keyring", profile="uat")
    assert empty.backend == "keyring"
    assert empty.state == "empty"
    assert empty.source == "none"
    assert empty.auth_mode is None

    KeyringCredentialStore(profile="uat", backend=fake_kr).set_credentials(
        Credentials(
            api_key="kr-inspect-api",  # pragma: allowlist secret
            security_key="kr-inspect-sec",  # pragma: allowlist secret
        )
    )
    configured = inspect_credential_store(backend="keyring", profile="uat")
    assert configured.backend == "keyring"
    assert configured.state == "configured"
    assert configured.source == "keyring"
    assert configured.auth_mode == "api-key"

    def _boom(_self: KeyringCredentialStore) -> Credentials | None:
        raise RuntimeError("keyring daemon locked")

    monkeypatch.setattr(KeyringCredentialStore, "get_credentials", _boom)
    errored = inspect_credential_store(backend="keyring", profile="uat")
    assert errored.backend == "keyring"
    assert errored.state == "error"
    assert errored.source == "none"
    assert errored.auth_mode is None


def test_vault_unlock_session_derives_once_caches_reuses_and_clears(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """VaultUnlockSession derives once, reuses cached Fernet key across profiles, and clears cleanly."""
    from cryptography.fernet import InvalidToken

    from imednet.auth import stores as stores_mod
    from imednet.auth.stores import (
        _PBKDF2_ITERATIONS,
        VAULT_KEY_ENV,
        VAULT_PASSPHRASE_ENV,
        EncryptedFileCredentialStore,
        VaultLockedError,
        VaultUnlockSession,
        inspect_credential_store,
        read_vault_kdf,
    )

    assert _PBKDF2_ITERATIONS >= 600_000

    vault_path = tmp_path / "credentials.enc"
    passphrase = "correct-horse-battery-staple"  # noqa: S105 # pragma: allowlist secret
    monkeypatch.delenv(VAULT_PASSPHRASE_ENV, raising=False)
    monkeypatch.delenv(VAULT_KEY_ENV, raising=False)

    EncryptedFileCredentialStore(
        path=vault_path,
        passphrase=passphrase,
        profile="uat",
    ).set_credentials(
        Credentials(
            api_key="uat-vault-api",  # pragma: allowlist secret
            security_key="uat-vault-sec",  # pragma: allowlist secret
        )
    )
    EncryptedFileCredentialStore(
        path=vault_path,
        passphrase=passphrase,
        profile="prod",
    ).set_credentials(
        Credentials(
            oidc_token="prod-vault-oidc",  # noqa: S105 # pragma: allowlist secret
        )
    )

    assert read_vault_kdf(vault_path) == "pbkdf2-sha256"

    session = VaultUnlockSession()
    assert not session.is_unlocked
    assert (
        inspect_credential_store(
            backend="vault",
            vault_path=vault_path,
            profile="uat",
            unlock_session=session,
        ).state
        == "locked"
    )

    # Reading a locked vault raises VaultLockedError (a ConfigurationError subclass)
    with pytest.raises(VaultLockedError) as exc_info:
        EncryptedFileCredentialStore(
            path=vault_path,
            profile="uat",
            unlock_session=session,
        ).get_credentials()
    assert exc_info.value.vault_path == vault_path
    assert exc_info.value.kdf == "pbkdf2-sha256"

    # Wrong passphrase raises InvalidToken and is never cached
    with pytest.raises(InvalidToken):
        session.unlock_vault(vault_path, passphrase="wrong-passphrase")  # noqa: S106
    assert not session.is_unlocked

    env_before = dict(os.environ)
    session.unlock_vault(vault_path, passphrase=passphrase)
    assert session.is_unlocked
    assert dict(os.environ) == env_before
    assert VAULT_PASSPHRASE_ENV not in os.environ
    assert passphrase not in repr(session)
    assert str(vault_path) not in repr(session)

    # Spy on PBKDF2 derivation: subsequent reads across both profiles must NOT re-run PBKDF2
    orig_derive = stores_mod._derive_fernet_key_from_passphrase
    derive_calls = 0

    def _counting_derive(*args: Any, **kwargs: Any) -> bytes:
        nonlocal derive_calls
        derive_calls += 1
        return orig_derive(*args, **kwargs)

    monkeypatch.setattr(stores_mod, "_derive_fernet_key_from_passphrase", _counting_derive)

    uat_creds = EncryptedFileCredentialStore(
        path=vault_path,
        profile="uat",
        unlock_session=session,
    ).get_credentials()
    prod_creds = EncryptedFileCredentialStore(
        path=vault_path,
        profile="prod",
        unlock_session=session,
    ).get_credentials()
    assert uat_creds == Credentials(
        api_key="uat-vault-api",  # pragma: allowlist secret
        security_key="uat-vault-sec",  # pragma: allowlist secret
    )
    assert prod_creds == Credentials(
        oidc_token="prod-vault-oidc",  # noqa: S105 # pragma: allowlist secret
    )
    assert derive_calls == 0

    status = inspect_credential_store(
        backend="vault",
        vault_path=vault_path,
        profile="uat",
        unlock_session=session,
    )
    assert status.state == "configured"
    assert derive_calls == 0

    # Explicit override without touching os.environ
    override_session = VaultUnlockSession()
    override_session.set_passphrase(vault_path, passphrase)
    assert override_session.has_material(vault_path)
    assert (
        EncryptedFileCredentialStore(
            path=vault_path,
            profile="uat",
            unlock_session=override_session,
        ).get_credentials()
        == uat_creds
    )
    assert derive_calls == 1
    # Derived key is now cached and passphrase override was dropped
    assert override_session.get_passphrase_override(vault_path) is None
    assert (
        EncryptedFileCredentialStore(
            path=vault_path,
            profile="prod",
            unlock_session=override_session,
        ).get_credentials()
        == prod_creds
    )
    assert derive_calls == 1

    # Clearing removes all key material and returns vault to locked state
    session.clear()
    assert not session.is_unlocked
    assert not session.has_material(vault_path)
    assert (
        inspect_credential_store(
            backend="vault",
            vault_path=vault_path,
            profile="uat",
            unlock_session=session,
        ).state
        == "locked"
    )


def test_pyodide_compatibility_no_fcntl_and_lazy_credential_source_import(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Ensure config loading avoids eager auth.stores import and locking tolerates missing fcntl."""
    import sys

    from imednet.auth import stores as stores_mod
    from imednet.config import _read_credential_source

    # 1. _read_credential_source(None) returns empty Credentials without importing imednet.auth.stores
    monkeypatch.setitem(sys.modules, "imednet.auth.stores", None)
    assert _read_credential_source(None) == Credentials()

    # 2. _acquire_os_lock and _release_os_lock are no-ops when fcntl is unavailable (e.g. Pyodide)
    monkeypatch.setattr(stores_mod, "fcntl", None)
    lock_file = tmp_path / "pyodide.lock"
    with lock_file.open("wb") as handle:
        stores_mod._acquire_os_lock(handle.fileno())
        stores_mod._release_os_lock(handle.fileno())
