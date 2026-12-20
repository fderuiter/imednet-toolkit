"""Unit and integration tests for ``imednet auth`` CLI commands and secret context."""

from __future__ import annotations

import io
import json
import os
import stat
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from cryptography.fernet import Fernet

from imednet.auth.credentials import Credentials
from imednet.auth.stores import EncryptedFileCredentialStore, KeyringCredentialStore
from imednet.cli import app
from imednet.errors.hints import resolve_config_recovery_hint


class _CliResult:
    def __init__(self, exit_code: int, stdout: str, stderr: str) -> None:
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr


def _run_cli(args: list[str]) -> _CliResult:
    out = io.StringIO()
    err = io.StringIO()
    exit_code = 0
    try:
        with redirect_stdout(out), redirect_stderr(err):
            app(args)
    except SystemExit as exc:
        exit_code = int(exc.code) if isinstance(exc.code, int) else (1 if exc.code else 0)
    return _CliResult(exit_code, out.getvalue(), err.getvalue())


class _FakePasswordDeleteError(Exception):
    pass


_FakePasswordDeleteError.__name__ = "PasswordDeleteError"


class _FakeKeyring:
    def __init__(self) -> None:
        self.data: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, account: str) -> str | None:
        return self.data.get((service, account))

    def set_password(self, service: str, account: str, password: str) -> None:
        self.data[(service, account)] = password

    def delete_password(self, service: str, account: str) -> None:
        if (service, account) not in self.data:
            raise _FakePasswordDeleteError("missing")
        del self.data[(service, account)]


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for key in (
        "IMEDNET_API_KEY",
        "IMEDNET_SECURITY_KEY",
        "IMEDNET_OIDC_TOKEN",
        "IMEDNET_SIMULATION_MODE",
        "IMEDNET_CREDENTIAL_BACKEND",
        "IMEDNET_VAULT_PATH",
        "IMEDNET_VAULT_KEY",
        "IMEDNET_VAULT_PASSPHRASE",
        "IMEDNET_NON_INTERACTIVE",
        "IMEDNET_CLI_OUTPUT_FORMAT",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))


def test_auth_cli_vault_login_status_logout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """imednet auth login/status/logout works end-to-end against an encrypted 0600 vault."""
    vault_path = tmp_path / "cli_vault.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)

    res_login = _run_cli(
        [
            "auth",
            "login",
            "--backend",
            "vault",
            "--vault-path",
            str(vault_path),
            "--api-key",
            "cli-vault-api-secret",
            "--security-key",
            "cli-vault-sec-secret",
            "--format",
            "json",
        ]
    )
    assert res_login.exit_code == 0, res_login.stderr
    assert "cli-vault-api-secret" not in res_login.stdout
    assert "cli-vault-sec-secret" not in res_login.stdout
    assert fernet_key not in res_login.stdout
    login_data = json.loads(res_login.stdout)
    assert login_data["items"][0]["backend"] == "vault"
    assert login_data["items"][0]["stored"] is True
    assert vault_path.exists()
    if os.name == "posix":
        assert stat.S_IMODE(vault_path.stat().st_mode) == 0o600

    res_status = _run_cli(
        [
            "auth",
            "status",
            "--backend",
            "vault",
            "--vault-path",
            str(vault_path),
            "--format",
            "json",
        ]
    )
    assert res_status.exit_code == 0, res_status.stderr
    assert "cli-vault-api-secret" not in res_status.stdout
    assert "cli-vault-sec-secret" not in res_status.stdout
    status_item = json.loads(res_status.stdout)["items"][0]
    assert status_item["active_source"] == "vault"
    assert status_item["auth_mode"] == "api-key"
    assert status_item["store_state"] == "configured"

    res_logout = _run_cli(
        [
            "auth",
            "logout",
            "--backend",
            "vault",
            "--vault-path",
            str(vault_path),
            "--format",
            "json",
        ]
    )
    assert res_logout.exit_code == 0, res_logout.stderr
    assert json.loads(res_logout.stdout)["items"][0]["cleared"] is True
    assert not vault_path.exists()


def test_auth_cli_keyring_login_status_logout(monkeypatch: pytest.MonkeyPatch) -> None:
    """imednet auth login/status/logout works against the OS keyring backend."""
    fake_kr = _FakeKeyring()
    monkeypatch.setattr(KeyringCredentialStore, "is_available", classmethod(lambda cls, **kw: True))
    monkeypatch.setattr(KeyringCredentialStore, "_resolve_backend", lambda self: fake_kr)

    res_login = _run_cli(
        [
            "auth",
            "login",
            "--backend",
            "keyring",
            "--oidc-token",
            "keyring-oidc-secret-token",
        ]
    )
    assert res_login.exit_code == 0, res_login.stderr
    assert "keyring" in res_login.stdout.lower()
    assert "keyring-oidc-secret-token" not in res_login.stdout

    res_status = _run_cli(["auth", "status", "--backend", "keyring", "--format", "json"])
    assert res_status.exit_code == 0, res_status.stderr
    assert "keyring-oidc-secret-token" not in res_status.stdout
    status_item = json.loads(res_status.stdout)["items"][0]
    assert status_item["active_source"] == "keyring"
    assert status_item["auth_mode"] == "oidc"
    assert status_item["store_state"] == "configured"

    res_logout = _run_cli(["auth", "logout", "--backend", "keyring"])
    assert res_logout.exit_code == 0, res_logout.stderr
    assert fake_kr.data == {}


def test_auth_login_non_interactive_never_hangs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Non-interactive login without flags fails fast instead of prompting."""
    monkeypatch.setenv("IMEDNET_NON_INTERACTIVE", "1")
    res = _run_cli(
        [
            "auth",
            "login",
            "--backend",
            "vault",
            "--vault-path",
            str(tmp_path / "no_prompt.enc"),
            "--no-interactive",
        ]
    )
    assert res.exit_code == 1
    assert "Interactive TTY required" in res.stderr


def test_with_sdk_registers_store_credentials_in_cli_secret_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Credentials loaded from a persistent store are scrubbed from CLI errors via cli_secret_context."""
    from imednet.cli.decorators import with_sdk
    from imednet.errors import ApiError

    vault_path = tmp_path / "runtime_vault.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    store = EncryptedFileCredentialStore(path=vault_path, key=fernet_key)
    store.set_credentials(
        Credentials(
            api_key="stored-runtime-api-secret-999",  # pragma: allowlist secret
            security_key="stored-runtime-sec-secret-888",  # pragma: allowlist secret
        )
    )
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(vault_path))
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)

    @with_sdk
    def failing_command(sdk: MagicMock) -> None:
        raise ApiError(
            f"Upstream rejected {sdk.config.api_key} and {sdk.config.security_key}",
            status_code=500,
        )

    err = io.StringIO()
    with pytest.raises(SystemExit) as exc_info, redirect_stderr(err):
        failing_command()
    assert exc_info.value.code == 1
    stderr_text = err.getvalue()
    assert "stored-runtime-api-secret-999" not in stderr_text
    assert "stored-runtime-sec-secret-888" not in stderr_text
    assert "********" in stderr_text


def test_config_recovery_hints_mention_auth_login() -> None:
    """Missing credential recovery hints mention 'imednet auth login'."""
    for kind in ("both", "api_key", "security_key"):
        hint = resolve_config_recovery_hint(kind)  # type: ignore[arg-type]
        assert "imednet auth login" in hint


def test_auth_status_respects_toml_profile_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """imednet auth status reports legacy config.toml profile credentials ahead of profile-scoped vault."""
    from imednet.profiles import CONFIG_FILE_ENV, ProfileConfig, upsert_profile

    cfg_path = tmp_path / "config.toml"
    vault_path = tmp_path / "status_vault.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)

    vault_uat = EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="uat-meta")
    vault_uat.set_credentials(
        Credentials(
            api_key="vault-status-api",  # pragma: allowlist secret
            security_key="vault-status-sec",  # pragma: allowlist secret
        )
    )

    # Legacy plaintext profile in config.toml still takes precedence with deprecation warning
    cfg_path.write_text(
        """
active_profile = "uat-creds"

[profiles.uat-creds]
api_key = "profile-status-api"  # pragma: allowlist secret
security_key = "profile-status-sec"
""",
        encoding="utf-8",
    )
    with pytest.warns(DeprecationWarning, match="deprecated plaintext credentials"):
        res_profile = _run_cli(
            [
                "auth",
                "status",
                "--backend",
                "vault",
                "--vault-path",
                str(vault_path),
                "--format",
                "json",
            ]
        )
    assert res_profile.exit_code == 0, res_profile.stderr
    assert "profile-status-api" not in res_profile.stdout
    assert "vault-status-api" not in res_profile.stdout
    item_profile = json.loads(res_profile.stdout)["items"][0]
    assert item_profile["active_source"] == "profile"
    assert item_profile["auth_mode"] == "api-key"
    assert item_profile["active_profile"] == "uat-creds"
    assert item_profile["profile"] == "uat-creds"

    # Metadata-only profile uses its own profile-scoped persistent vault slot
    cfg_path.unlink()
    upsert_profile(
        ProfileConfig(
            name="uat-meta",
            base_url="https://edc.uat.imednetapi.com",
            study_key="STUDY_UAT",
        ),
        activate=True,
    )
    res_meta = _run_cli(
        [
            "auth",
            "status",
            "--backend",
            "vault",
            "--vault-path",
            str(vault_path),
            "--format",
            "json",
        ]
    )
    assert res_meta.exit_code == 0, res_meta.stderr
    item_meta = json.loads(res_meta.stdout)["items"][0]
    assert item_meta["active_source"] == "vault"
    assert item_meta["auth_mode"] == "api-key"
    assert item_meta["active_profile"] == "uat-meta"
    assert item_meta["profile"] == "uat-meta"


def test_auth_cli_profile_scoping_login_status_logout_text_and_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """imednet auth login/status/logout --profile isolates uat vs prod and reports profile in text & JSON."""
    vault_path = tmp_path / "multi_profile.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)

    # Login for uat (JSON)
    res_uat_login = _run_cli(
        [
            "auth",
            "login",
            "--profile",
            "uat",
            "--backend",
            "vault",
            "--vault-path",
            str(vault_path),
            "--api-key",
            "uat-secret-api-1",
            "--security-key",
            "uat-secret-sec-1",
            "--format",
            "json",
        ]
    )
    assert res_uat_login.exit_code == 0, res_uat_login.stderr
    uat_login_item = json.loads(res_uat_login.stdout)["items"][0]
    assert uat_login_item["profile"] == "uat"
    assert uat_login_item["stored"] is True
    assert "uat-secret-api-1" not in res_uat_login.stdout

    # Login for prod (text)
    res_prod_login = _run_cli(
        [
            "auth",
            "login",
            "--profile",
            "prod",
            "--backend",
            "vault",
            "--vault-path",
            str(vault_path),
            "--oidc-token",
            "prod-secret-oidc-2",
        ]
    )
    assert res_prod_login.exit_code == 0, res_prod_login.stderr
    assert "for profile 'prod'" in res_prod_login.stdout
    assert "prod-secret-oidc-2" not in res_prod_login.stdout

    # Status for uat (text & JSON)
    res_uat_status_text = _run_cli(
        [
            "auth",
            "status",
            "--profile",
            "uat",
            "--backend",
            "vault",
            "--vault-path",
            str(vault_path),
        ]
    )
    assert res_uat_status_text.exit_code == 0, res_uat_status_text.stderr
    assert "Active profile:           uat" in res_uat_status_text.stdout
    assert "vault (api-key)" in res_uat_status_text.stdout
    assert "uat-secret-api-1" not in res_uat_status_text.stdout

    # Status for staging (unconfigured slot must not leak uat/prod)
    res_staging_status = _run_cli(
        [
            "auth",
            "status",
            "--profile",
            "staging",
            "--backend",
            "vault",
            "--vault-path",
            str(vault_path),
            "--format",
            "json",
        ]
    )
    assert res_staging_status.exit_code == 0, res_staging_status.stderr
    staging_item = json.loads(res_staging_status.stdout)["items"][0]
    assert staging_item["profile"] == "staging"
    assert staging_item["store_state"] == "empty"
    assert staging_item["active_source"] == "none"

    # Logout uat only (text); prod remains intact
    res_uat_logout = _run_cli(
        [
            "auth",
            "logout",
            "--profile",
            "uat",
            "--backend",
            "vault",
            "--vault-path",
            str(vault_path),
        ]
    )
    assert res_uat_logout.exit_code == 0, res_uat_logout.stderr
    assert "for profile 'uat'" in res_uat_logout.stdout
    assert vault_path.exists()
    assert (
        EncryptedFileCredentialStore(
            path=vault_path, key=fernet_key, profile="uat"
        ).get_credentials()
        is None
    )
    assert EncryptedFileCredentialStore(
        path=vault_path, key=fernet_key, profile="prod"
    ).get_credentials() == Credentials(oidc_token="prod-secret-oidc-2")  # pragma: allowlist secret

    # Logout prod via IMEDNET_PROFILE (JSON); vault file is now empty and deleted
    monkeypatch.setenv("IMEDNET_PROFILE", "prod")
    res_prod_logout = _run_cli(
        [
            "auth",
            "logout",
            "--backend",
            "vault",
            "--vault-path",
            str(vault_path),
            "--format",
            "json",
        ]
    )
    assert res_prod_logout.exit_code == 0, res_prod_logout.stderr
    prod_logout_item = json.loads(res_prod_logout.stdout)["items"][0]
    assert prod_logout_item["profile"] == "prod"
    assert prod_logout_item["cleared"] is True
    assert not vault_path.exists()


def test_auth_login_interactive_passphrase_preserves_profile_scoping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prompting for a vault passphrase during auth login preserves --profile scoping."""
    vault_path = tmp_path / "prompted_vault.enc"
    monkeypatch.setattr("imednet.cli.auth.supports_interactive_stdin", lambda: True)
    prompts = iter(["my-interactive-pass", "my-interactive-pass"])
    monkeypatch.setattr("imednet.cli.auth.getpass.getpass", lambda _prompt: next(prompts))

    res = _run_cli(
        [
            "auth",
            "login",
            "--profile",
            "uat",
            "--backend",
            "vault",
            "--vault-path",
            str(vault_path),
            "--oidc-token",
            "prompted-uat-oidc",
        ]
    )
    assert res.exit_code == 0, res.stderr
    assert "for profile 'uat'" in res.stdout
    assert "my-interactive-pass" not in res.stdout
    assert "prompted-uat-oidc" not in res.stdout

    # Credentials are stored in the 'uat' slot, NOT in the default slot
    default_store = EncryptedFileCredentialStore(
        path=vault_path,
        passphrase="my-interactive-pass",  # pragma: allowlist secret
    )
    uat_store = EncryptedFileCredentialStore(
        path=vault_path,
        passphrase="my-interactive-pass",  # pragma: allowlist secret
        profile="uat",
    )
    assert default_store.get_credentials() is None
    assert uat_store.get_credentials() == Credentials(
        oidc_token="prompted-uat-oidc"  # pragma: allowlist secret
    )


def test_auth_cli_auto_mode_vault_path_preserves_keyring_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """auth login/status/logout with --vault-path and default --backend auto targets vault without touching keyring."""
    vault_path = tmp_path / "auto_cli_vault.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)

    fake_kr = _FakeKeyring()
    keyring_creds = Credentials(
        api_key="keyring-existing-api",  # pragma: allowlist secret
        security_key="keyring-existing-sec",  # pragma: allowlist secret
    )
    KeyringCredentialStore(backend=fake_kr).set_credentials(keyring_creds)
    monkeypatch.setattr(KeyringCredentialStore, "is_available", classmethod(lambda cls, **kw: True))
    monkeypatch.setattr(KeyringCredentialStore, "_resolve_backend", lambda self: fake_kr)

    # Login with --vault-path and default --backend auto
    res_login = _run_cli(
        [
            "auth",
            "login",
            "--vault-path",
            str(vault_path),
            "--api-key",
            "auto-vault-api-secret",
            "--security-key",
            "auto-vault-sec-secret",
            "--format",
            "json",
        ]
    )
    assert res_login.exit_code == 0, res_login.stderr
    assert "auto-vault-api-secret" not in res_login.stdout
    assert "auto-vault-sec-secret" not in res_login.stdout
    login_item = json.loads(res_login.stdout)["items"][0]
    assert login_item["backend"] == "vault"
    assert login_item["vault_path"] == str(vault_path)
    assert vault_path.exists()
    assert KeyringCredentialStore(backend=fake_kr).get_credentials() == keyring_creds

    # Status in JSON output reports resolved vault backend accurately
    res_status_json = _run_cli(
        [
            "auth",
            "status",
            "--vault-path",
            str(vault_path),
            "--format",
            "json",
        ]
    )
    assert res_status_json.exit_code == 0, res_status_json.stderr
    assert "auto-vault-api-secret" not in res_status_json.stdout
    assert "auto-vault-sec-secret" not in res_status_json.stdout
    status_item = json.loads(res_status_json.stdout)["items"][0]
    assert status_item["backend"] == "vault"
    assert status_item["configured_backend"] == "auto"
    assert status_item["active_source"] == "vault"
    assert status_item["auth_mode"] == "api-key"
    assert status_item["store_state"] == "configured"
    assert status_item["vault_path"] == str(vault_path)

    # Status in human output reports resolved vault backend accurately
    res_status_text = _run_cli(
        [
            "auth",
            "status",
            "--vault-path",
            str(vault_path),
        ]
    )
    assert res_status_text.exit_code == 0, res_status_text.stderr
    assert "Active credential source: vault (api-key)" in res_status_text.stdout
    assert "Persistent backend:       vault (configured)" in res_status_text.stdout
    assert "auto-vault-api-secret" not in res_status_text.stdout

    # Status and logout with --vault-path alone (no IMEDNET_VAULT_KEY env var) still target vault
    monkeypatch.delenv("IMEDNET_VAULT_KEY")
    res_status_locked = _run_cli(
        [
            "auth",
            "status",
            "--vault-path",
            str(vault_path),
            "--format",
            "json",
        ]
    )
    assert res_status_locked.exit_code == 0, res_status_locked.stderr
    locked_item = json.loads(res_status_locked.stdout)["items"][0]
    assert locked_item["backend"] == "vault"
    assert locked_item["store_state"] == "locked"

    # Logout with --vault-path and default --backend auto deletes only the vault file
    res_logout = _run_cli(
        [
            "auth",
            "logout",
            "--vault-path",
            str(vault_path),
            "--format",
            "json",
        ]
    )
    assert res_logout.exit_code == 0, res_logout.stderr
    logout_item = json.loads(res_logout.stdout)["items"][0]
    assert logout_item["backend"] == "vault"
    assert logout_item["cleared"] is True
    assert not vault_path.exists()
    assert KeyringCredentialStore(backend=fake_kr).get_credentials() == keyring_creds


def test_auth_cli_auto_mode_vault_path_fails_fast_without_crypto(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """auth status --vault-path fails fast with imednet[crypto] guidance when cryptography is missing."""
    vault_path = tmp_path / "missing_crypto.enc"
    monkeypatch.setattr(KeyringCredentialStore, "is_available", classmethod(lambda cls, **kw: True))
    monkeypatch.setattr(
        EncryptedFileCredentialStore, "is_available", classmethod(lambda cls: False)
    )

    res = _run_cli(["auth", "status", "--vault-path", str(vault_path)])
    assert res.exit_code == 1
    assert "imednet[crypto]" in res.stderr
