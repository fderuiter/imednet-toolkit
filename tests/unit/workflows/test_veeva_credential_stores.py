"""Unit tests for the profile-scoped Veeva Vault credential store."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from imednet.errors import ConfigurationError
from imednet.spi.cli import VaultLockedError, VaultUnlockSession
from imednet_workflows.veeva import (
    EncryptedFileVeevaCredentialStore,
    KeyringVeevaCredentialStore,
    VeevaCredentials,
    VeevaCredentialScope,
    VeevaStoreOptions,
    can_save_veeva_credentials,
    clear_veeva_credentials,
    default_veeva_vault_path,
    inspect_veeva_credential_store,
    load_stored_veeva_credentials,
    resolve_veeva_credential_store,
    resolve_veeva_credentials,
    save_veeva_credentials,
)

HOST_A = "sandbox-a.veevavault.com"
HOST_B = "prod-b.veevavault.com"


class FakePasswordDeleteError(Exception):
    """Mimics keyring.errors.PasswordDeleteError by class name."""


FakePasswordDeleteError.__name__ = "PasswordDeleteError"


class FakeKeyringBackend:
    """In-memory keyring backend for deterministic unit tests."""

    priority = 1

    def __init__(self) -> None:
        self.data: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, account: str) -> str | None:
        return self.data.get((service, account))

    def set_password(self, service: str, account: str, value: str) -> None:
        self.data[(service, account)] = value

    def delete_password(self, service: str, account: str) -> None:
        if (service, account) not in self.data:
            raise FakePasswordDeleteError("missing")
        del self.data[(service, account)]


@pytest.fixture(autouse=True)
def clean_veeva_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    for var in (
        "IMEDNET_CREDENTIAL_BACKEND",
        "IMEDNET_VAULT_KEY",
        "IMEDNET_VAULT_PASSPHRASE",
        "IMEDNET_VAULT_PATH",
        "IMEDNET_VEEVA_VAULT_PATH",
        "IMEDNET_VEEVA_ACCESS_TOKEN",
        "IMEDNET_VEEVA_USERNAME",
        "IMEDNET_VEEVA_PASSWORD",
        "IMEDNET_PROFILE",
    ):
        monkeypatch.delenv(var, raising=False)


def test_scope_normalization_validation_and_collision_prevention() -> None:
    scope_none = VeevaCredentialScope(
        profile=None, host="HTTPS://SandBox-A.VeevaVault.com/", vault_id=101
    )
    scope_default = VeevaCredentialScope(profile="default", host=HOST_A, vault_id=101)
    scope_staging = VeevaCredentialScope(profile="staging", host=HOST_A, vault_id=101)

    assert scope_none.host == HOST_A
    assert scope_none.storage_key != scope_default.storage_key
    assert scope_default.storage_key != scope_staging.storage_key

    with pytest.raises(ConfigurationError, match="Vault ID"):
        VeevaCredentialScope(profile="staging", host=HOST_A, vault_id=0)
    with pytest.raises(ConfigurationError, match="Vault ID"):
        VeevaCredentialScope(profile="staging", host=HOST_A, vault_id=True)
    with pytest.raises(ConfigurationError, match="Invalid Vault DNS"):
        VeevaCredentialScope(profile="staging", host="not a host", vault_id=101)


def test_keyring_store_isolates_profiles_and_vaults() -> None:
    backend = FakeKeyringBackend()
    scope_a_101 = VeevaCredentialScope(profile="profile-a", host=HOST_A, vault_id=101)
    scope_b_101 = VeevaCredentialScope(profile="profile-b", host=HOST_A, vault_id=101)
    scope_a_202 = VeevaCredentialScope(profile="profile-a", host=HOST_A, vault_id=202)
    scope_a_other_host = VeevaCredentialScope(profile="profile-a", host=HOST_B, vault_id=101)

    creds = VeevaCredentials(
        username="alice",
        password="alice-secret-password",  # noqa: S106  # pragma: allowlist secret
    )
    store_a_101 = KeyringVeevaCredentialStore(scope_a_101, backend=backend)
    store_a_101.set_credentials(creds)

    assert store_a_101.get_credentials() == creds
    assert "alice-secret-password" not in repr(store_a_101)
    assert KeyringVeevaCredentialStore(scope_b_101, backend=backend).get_credentials() is None
    assert KeyringVeevaCredentialStore(scope_a_202, backend=backend).get_credentials() is None
    assert (
        KeyringVeevaCredentialStore(scope_a_other_host, backend=backend).get_credentials() is None
    )

    store_a_101.clear()
    assert store_a_101.get_credentials() is None
    # Clearing an already-missing entry is a no-op.
    store_a_101.clear()


def test_encrypted_file_store_fernet_permissions_and_isolation(tmp_path: Path) -> None:
    vault_file = tmp_path / "veeva-credentials.enc"
    core_vault_file = tmp_path / "credentials.enc"
    key = Fernet.generate_key().decode("ascii")

    scope_a = VeevaCredentialScope(profile="staging", host=HOST_A, vault_id=101)
    scope_b = VeevaCredentialScope(profile="prod", host=HOST_A, vault_id=101)
    scope_202 = VeevaCredentialScope(profile="staging", host=HOST_A, vault_id=202)

    creds_a = VeevaCredentials(
        username="staging-user",
        password="staging-pw-secret",  # noqa: S106  # pragma: allowlist secret
    )
    creds_b = VeevaCredentials(
        access_token="prod-bearer-token-secret",  # noqa: S106  # pragma: allowlist secret
    )

    store_a = EncryptedFileVeevaCredentialStore(scope_a, path=vault_file, key=key)
    store_b = EncryptedFileVeevaCredentialStore(scope_b, path=vault_file, key=key)
    store_202 = EncryptedFileVeevaCredentialStore(scope_202, path=vault_file, key=key)

    store_a.set_credentials(creds_a)
    store_b.set_credentials(creds_b)

    assert vault_file.exists()
    assert not core_vault_file.exists()
    raw_disk = vault_file.read_text(encoding="utf-8")
    assert "staging-pw-secret" not in raw_disk
    assert "prod-bearer-token-secret" not in raw_disk
    if os.name == "posix":
        assert store_a.file_mode_octal() == "0600"

    assert store_a.get_credentials() == creds_a
    assert store_b.get_credentials() == creds_b
    assert store_202.get_credentials() is None
    assert "staging-pw-secret" not in repr(store_a)

    # Clear one scope without removing the other.
    store_a.clear()
    assert store_a.get_credentials() is None
    assert store_b.get_credentials() == creds_b
    assert vault_file.exists()

    # Clearing the last scope removes the file.
    store_b.clear()
    assert not vault_file.exists()


def test_encrypted_file_store_passphrase_locked_and_unlock_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault_file = tmp_path / "veeva-credentials.enc"
    scope = VeevaCredentialScope(profile="staging", host=HOST_A, vault_id=101)
    creds = VeevaCredentials(
        username="bob",
        password="bob-secret-value",  # noqa: S106  # pragma: allowlist secret
    )

    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VEEVA_VAULT_PATH", str(vault_file))
    monkeypatch.setenv("IMEDNET_VAULT_PASSPHRASE", "vault-pass-123")  # pragma: allowlist secret

    save_veeva_credentials(scope, creds)
    assert load_stored_veeva_credentials(scope) == creds

    # Remove passphrase: store is now locked.
    monkeypatch.delenv("IMEDNET_VAULT_PASSPHRASE")
    status = inspect_veeva_credential_store(scope)
    assert status.backend == "vault"
    assert status.state == "locked"
    assert status.auth_mode is None

    with pytest.raises(VaultLockedError):
        load_stored_veeva_credentials(scope)

    # Unlock via VaultUnlockSession caches derived key in memory.
    session = VaultUnlockSession()
    session.unlock_vault(vault_file, passphrase="vault-pass-123")  # pragma: allowlist secret
    assert load_stored_veeva_credentials(scope, unlock_session=session) == creds
    unlocked_status = inspect_veeva_credential_store(scope, unlock_session=session)
    assert unlocked_status.state == "configured"
    assert unlocked_status.auth_mode == "password"

    # clear_all deletes without decryption.
    EncryptedFileVeevaCredentialStore(path=vault_file).clear_all()
    assert not vault_file.exists()


def test_resolution_precedence_explicit_then_store_then_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault_file = tmp_path / "veeva-credentials.enc"
    key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VEEVA_VAULT_PATH", str(vault_file))
    monkeypatch.setenv("IMEDNET_VAULT_KEY", key)

    scope_a = VeevaCredentialScope(profile="staging", host=HOST_A, vault_id=101)
    stored_creds = VeevaCredentials(
        username="stored-user",
        password="stored-password",  # noqa: S106  # pragma: allowlist secret
    )
    save_veeva_credentials(scope_a, stored_creds)

    env_creds_token = "env-fallback-token"  # noqa: S105  # pragma: allowlist secret
    monkeypatch.setenv("IMEDNET_VEEVA_ACCESS_TOKEN", env_creds_token)

    explicit = VeevaCredentials(
        username="runtime-user",
        password="runtime-password",  # noqa: S106  # pragma: allowlist secret
    )

    staging_opts = VeevaStoreOptions(profile="staging")
    prod_opts = VeevaStoreOptions(profile="prod")

    # 1. Explicit runtime wins over store and env.
    assert (
        resolve_veeva_credentials(HOST_A, 101, explicit=explicit, options=staging_opts) == explicit
    )
    # 2. Profile-scoped store wins over env.
    assert resolve_veeva_credentials(HOST_A, 101, options=staging_opts) == stored_creds
    # 3. Different profile misses store and falls back to env.
    assert resolve_veeva_credentials(HOST_A, 101, options=prod_opts) == VeevaCredentials(
        access_token=env_creds_token
    )
    # 4. Different Vault ID misses store and falls back to env.
    assert resolve_veeva_credentials(HOST_A, 202, options=staging_opts) == VeevaCredentials(
        access_token=env_creds_token
    )

    clear_veeva_credentials(scope_a)
    monkeypatch.delenv("IMEDNET_VEEVA_ACCESS_TOKEN")
    assert resolve_veeva_credentials(HOST_A, 101, options=staging_opts) is None


def test_backend_none_and_can_save_checks(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    scope = VeevaCredentialScope(profile="staging", host=HOST_A, vault_id=101)
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "none")
    assert resolve_veeva_credential_store(scope, for_write=True) is None
    assert not can_save_veeva_credentials(scope=scope)

    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "invalid-backend")
    with pytest.raises(ConfigurationError, match="Invalid credential backend"):
        resolve_veeva_credential_store(scope)

    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VEEVA_VAULT_PATH", str(tmp_path / "veeva.enc"))
    assert not can_save_veeva_credentials(scope=scope)
    monkeypatch.setenv("IMEDNET_VAULT_KEY", Fernet.generate_key().decode("ascii"))
    assert can_save_veeva_credentials(scope=scope)


def test_default_veeva_vault_path_is_separate_from_core_vault(tmp_path: Path) -> None:
    path = default_veeva_vault_path()
    assert path.name == "veeva-credentials.enc"
    assert path.parent == tmp_path / "config" / "imednet"
