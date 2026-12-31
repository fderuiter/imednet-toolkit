"""Unit and integration tests for ``imednet auth`` CLI commands and secret context."""

from __future__ import annotations

import importlib.util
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

    # Non-interactive logout without unlock material fails closed and preserves vault + keyring
    monkeypatch.setenv("IMEDNET_NON_INTERACTIVE", "1")
    res_logout_locked = _run_cli(
        [
            "auth",
            "logout",
            "--vault-path",
            str(vault_path),
            "--format",
            "json",
        ]
    )
    assert res_logout_locked.exit_code == 1
    assert "Configuration Error:" in res_logout_locked.stderr
    assert "--all-profiles" in res_logout_locked.stderr
    assert vault_path.exists()
    assert KeyringCredentialStore(backend=fake_kr).get_credentials() == keyring_creds

    # Logout with --vault-path and --vault-key in default --backend auto deletes only the vault file
    res_logout = _run_cli(
        [
            "auth",
            "logout",
            "--vault-path",
            str(vault_path),
            f"--vault-key={fernet_key}",  # A random key can start with "-"
            "--format",
            "json",
        ]
    )
    assert res_logout.exit_code == 0, res_logout.stderr
    assert fernet_key not in res_logout.stdout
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


def test_auth_status_exits_one_on_missing_profile_dangling_active_and_malformed_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """auth status exits 1 with redacted stderr on missing --profile, dangling active_profile, and malformed config.toml."""
    from imednet.profiles import CONFIG_FILE_ENV

    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("IMEDNET_API_KEY", "ambient-secret-api-token")  # pragma: allowlist secret

    # Missing --profile when config.toml defines another profile
    cfg_path.write_text(
        """
[profiles.uat]
base_url = "https://edc.uat.imednetapi.com"
""",
        encoding="utf-8",
    )
    res_missing = _run_cli(["auth", "status", "--profile", "does-not-exist"])
    assert res_missing.exit_code == 1
    assert "Configuration Error:" in res_missing.stderr
    assert "does-not-exist" in res_missing.stderr
    assert "ambient-secret-api-token" not in res_missing.stderr

    # Dangling active_profile in config.toml
    cfg_path.write_text(
        """
active_profile = "ghost-profile"

[profiles.uat]
base_url = "https://edc.uat.imednetapi.com"
""",
        encoding="utf-8",
    )
    res_dangling = _run_cli(["auth", "status"])
    assert res_dangling.exit_code == 1
    assert "Configuration Error:" in res_dangling.stderr
    assert "ghost-profile" in res_dangling.stderr
    assert "ambient-secret-api-token" not in res_dangling.stderr

    # Malformed config.toml
    cfg_path.write_text("[profiles.broken\nbase_url = ", encoding="utf-8")
    res_malformed = _run_cli(["auth", "status"])
    assert res_malformed.exit_code == 1
    assert "Configuration Error:" in res_malformed.stderr
    assert "Failed to read config file" in res_malformed.stderr
    assert "ambient-secret-api-token" not in res_malformed.stderr


def test_auth_status_exits_one_on_missing_env_file_with_redacted_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """auth status exits 1 with a redacted error when a profile's env_file does not exist."""
    from imednet.profiles import CONFIG_FILE_ENV

    cfg_path = tmp_path / "config.toml"
    secret_segment = "super-secret-env-path-token"  # pragma: allowlist secret
    missing_env_file = tmp_path / f"{secret_segment}.env"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("IMEDNET_API_KEY", secret_segment)

    cfg_path.write_text(
        f"""
active_profile = "uat"

[profiles.uat]
base_url = "https://edc.uat.imednetapi.com"
env_file = "{missing_env_file.as_posix()}"
""",
        encoding="utf-8",
    )

    res = _run_cli(["auth", "status"])
    assert res.exit_code == 1
    assert "Configuration Error:" in res.stderr
    assert "env_file does not exist" in res.stderr
    assert secret_segment not in res.stderr
    assert "********" in res.stderr


def test_auth_status_resolves_env_backed_api_key_partial_pair_and_oidc_profiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """auth status detects api_key_env+security_key_env and oidc_token_env, and rejects partial pairs."""
    from imednet.profiles import CONFIG_FILE_ENV

    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setattr(
        KeyringCredentialStore, "is_available", classmethod(lambda cls, **kw: False)
    )

    cfg_path.write_text(
        """
[profiles.uat-api]
api_key_env = "UAT_STATUS_API_KEY"  # pragma: allowlist secret
security_key_env = "UAT_STATUS_SEC_KEY"  # pragma: allowlist secret

[profiles.uat-partial-config]
api_key_env = "UAT_STATUS_API_KEY"  # pragma: allowlist secret

[profiles.uat-oidc]
oidc_token_env = "UAT_STATUS_OIDC_TOKEN"  # pragma: allowlist secret
""",
        encoding="utf-8",
    )

    api_secret = "uat-env-api-secret-value"  # pragma: allowlist secret
    sec_secret = "uat-env-sec-secret-value"  # pragma: allowlist secret
    oidc_secret = "uat-env-oidc-secret-value"  # pragma: allowlist secret
    monkeypatch.setenv("UAT_STATUS_API_KEY", api_secret)
    monkeypatch.setenv("UAT_STATUS_SEC_KEY", sec_secret)
    monkeypatch.setenv("UAT_STATUS_OIDC_TOKEN", oidc_secret)

    # Full api_key_env + security_key_env (text & JSON)
    res_api_text = _run_cli(["auth", "status", "--profile", "uat-api"])
    assert res_api_text.exit_code == 0, res_api_text.stderr
    assert "Active credential source: profile (api-key)" in res_api_text.stdout
    assert "Active profile:           uat-api" in res_api_text.stdout
    assert api_secret not in res_api_text.stdout
    assert sec_secret not in res_api_text.stdout

    res_api_json = _run_cli(["auth", "status", "--profile", "uat-api", "--format", "json"])
    assert res_api_json.exit_code == 0, res_api_json.stderr
    assert api_secret not in res_api_json.stdout
    assert sec_secret not in res_api_json.stdout
    api_item = json.loads(res_api_json.stdout)["items"][0]
    assert api_item["active_source"] == "profile"
    assert api_item["auth_mode"] == "api-key"
    assert api_item["profile"] == "uat-api"

    # Partial env pair: profile only sets api_key_env (no security_key_env)
    res_partial_cfg = _run_cli(
        ["auth", "status", "--profile", "uat-partial-config", "--format", "json"]
    )
    assert res_partial_cfg.exit_code == 0, res_partial_cfg.stderr
    partial_cfg_item = json.loads(res_partial_cfg.stdout)["items"][0]
    assert partial_cfg_item["active_source"] == "none"
    assert partial_cfg_item["auth_mode"] == "unconfigured"

    # Partial env pair: both *_env configured, but security_key_env is unset
    monkeypatch.delenv("UAT_STATUS_SEC_KEY")
    res_partial_env = _run_cli(["auth", "status", "--profile", "uat-api", "--format", "json"])
    assert res_partial_env.exit_code == 0, res_partial_env.stderr
    partial_env_item = json.loads(res_partial_env.stdout)["items"][0]
    assert partial_env_item["active_source"] == "none"
    assert partial_env_item["auth_mode"] == "unconfigured"

    # oidc_token_env (text & JSON)
    res_oidc_text = _run_cli(["auth", "status", "--profile", "uat-oidc"])
    assert res_oidc_text.exit_code == 0, res_oidc_text.stderr
    assert "Active credential source: profile (oidc)" in res_oidc_text.stdout
    assert oidc_secret not in res_oidc_text.stdout

    res_oidc_json = _run_cli(["auth", "status", "--profile", "uat-oidc", "--format", "json"])
    assert res_oidc_json.exit_code == 0, res_oidc_json.stderr
    assert oidc_secret not in res_oidc_json.stdout
    oidc_item = json.loads(res_oidc_json.stdout)["items"][0]
    assert oidc_item["active_source"] == "profile"
    assert oidc_item["auth_mode"] == "oidc"


def test_auth_status_resolves_env_file_profiles_without_mutating_os_environ(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """auth status reads env_file (standard IMEDNET_* and custom *_env) and honors auth_mode without mutating os.environ."""
    from imednet.profiles import CONFIG_FILE_ENV

    cfg_path = tmp_path / "config.toml"
    std_env_file = tmp_path / "std.env"
    custom_env_file = tmp_path / "custom.env"
    dual_env_file = tmp_path / "dual.env"

    std_api = "envfile-std-api-secret"  # pragma: allowlist secret
    std_sec = "envfile-std-sec-secret"  # pragma: allowlist secret
    custom_api = "envfile-custom-api-secret"  # pragma: allowlist secret
    custom_sec = "envfile-custom-sec-secret"  # pragma: allowlist secret
    dual_oidc = "envfile-dual-oidc-secret"  # pragma: allowlist secret

    std_env_file.write_text(
        f"IMEDNET_API_KEY={std_api}\nIMEDNET_SECURITY_KEY={std_sec}\n",
        encoding="utf-8",
    )
    custom_env_file.write_text(
        f"CUSTOM_API_KEY={custom_api}\nCUSTOM_SECURITY_KEY={custom_sec}\n",
        encoding="utf-8",
    )
    dual_env_file.write_text(
        f"IMEDNET_API_KEY={std_api}\nIMEDNET_SECURITY_KEY={std_sec}\nIMEDNET_OIDC_TOKEN={dual_oidc}\n",
        encoding="utf-8",
    )

    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setattr(
        KeyringCredentialStore, "is_available", classmethod(lambda cls, **kw: False)
    )

    cfg_path.write_text(
        f"""
[profiles.std-file]
env_file = "{std_env_file.as_posix()}"

[profiles.custom-file]
env_file = "{custom_env_file.as_posix()}"
api_key_env = "CUSTOM_API_KEY"  # pragma: allowlist secret
security_key_env = "CUSTOM_SECURITY_KEY"  # pragma: allowlist secret

[profiles.dual-api-only]
env_file = "{dual_env_file.as_posix()}"
auth_mode = "api_key"

[profiles.sim-mode]
auth_mode = "sim"
""",
        encoding="utf-8",
    )

    # Standard IMEDNET_* keys in env_file (text & JSON), os.environ untouched
    res_std_text = _run_cli(["auth", "status", "--profile", "std-file"])
    assert res_std_text.exit_code == 0, res_std_text.stderr
    assert "Active credential source: profile (api-key)" in res_std_text.stdout
    assert std_api not in res_std_text.stdout
    assert std_sec not in res_std_text.stdout
    assert "IMEDNET_API_KEY" not in os.environ
    assert "IMEDNET_SECURITY_KEY" not in os.environ

    res_std_json = _run_cli(["auth", "status", "--profile", "std-file", "--format", "json"])
    assert res_std_json.exit_code == 0, res_std_json.stderr
    assert std_api not in res_std_json.stdout
    assert std_sec not in res_std_json.stdout
    std_item = json.loads(res_std_json.stdout)["items"][0]
    assert std_item["active_source"] == "profile"
    assert std_item["auth_mode"] == "api-key"
    assert std_item["env_api_key_set"] is False
    assert std_item["env_security_key_set"] is False
    assert "IMEDNET_API_KEY" not in os.environ

    # Custom *_env keys in env_file (JSON)
    res_custom = _run_cli(["auth", "status", "--profile", "custom-file", "--format", "json"])
    assert res_custom.exit_code == 0, res_custom.stderr
    assert custom_api not in res_custom.stdout
    assert custom_sec not in res_custom.stdout
    custom_item = json.loads(res_custom.stdout)["items"][0]
    assert custom_item["active_source"] == "profile"
    assert custom_item["auth_mode"] == "api-key"
    assert "CUSTOM_API_KEY" not in os.environ

    # Explicit auth_mode = "api_key" overrides OIDC token present in env_file
    res_dual = _run_cli(["auth", "status", "--profile", "dual-api-only", "--format", "json"])
    assert res_dual.exit_code == 0, res_dual.stderr
    assert dual_oidc not in res_dual.stdout
    dual_item = json.loads(res_dual.stdout)["items"][0]
    assert dual_item["active_source"] == "profile"
    assert dual_item["auth_mode"] == "api-key"

    # Explicit auth_mode = "sim" activates simulation mode
    res_sim = _run_cli(["auth", "status", "--profile", "sim-mode", "--format", "json"])
    assert res_sim.exit_code == 0, res_sim.stderr
    sim_item = json.loads(res_sim.stdout)["items"][0]
    assert sim_item["active_source"] == "simulation"
    assert sim_item["auth_mode"] == "simulation"
    assert sim_item["simulation_mode"] is True


def test_auth_status_and_logout_succeed_without_cryptography(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """imednet auth status and logout exit 0 when cryptography is absent."""
    original_find_spec = importlib.util.find_spec

    def fake_find_spec(name: str, package: str | None = None) -> object | None:
        if name == "cryptography.fernet":
            raise ModuleNotFoundError("No module named 'cryptography'")
        return original_find_spec(name, package)

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    monkeypatch.setattr(
        KeyringCredentialStore, "is_available", classmethod(lambda cls, **kw: False)
    )

    res_status = _run_cli(["auth", "status"])
    assert res_status.exit_code == 0, res_status.stderr

    res_status_json = _run_cli(["auth", "status", "--format", "json"])
    assert res_status_json.exit_code == 0, res_status_json.stderr
    status_payload = json.loads(res_status_json.stdout)
    assert status_payload["items"][0]["active_source"] == "none"

    res_logout = _run_cli(["auth", "logout"])
    assert res_logout.exit_code == 0, res_logout.stderr


def test_auth_logout_interactive_passphrase_clears_single_profile_and_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Interactive TTY logout prompts once for the passphrase and clears only the targeted slot."""
    vault_path = tmp_path / "tty_logout.enc"
    vault_pass = "tty-logout-vault-passphrase"  # pragma: allowlist secret
    default_creds = Credentials(
        api_key="tty-def-api",  # pragma: allowlist secret
        security_key="tty-def-sec",  # pragma: allowlist secret
    )
    uat_creds = Credentials(
        api_key="tty-uat-api",  # pragma: allowlist secret
        security_key="tty-uat-sec",  # pragma: allowlist secret
    )
    prod_creds = Credentials(oidc_token="tty-prod-oidc")  # pragma: allowlist secret

    EncryptedFileCredentialStore(path=vault_path, passphrase=vault_pass).set_credentials(
        default_creds
    )
    EncryptedFileCredentialStore(
        path=vault_path, passphrase=vault_pass, profile="uat"
    ).set_credentials(uat_creds)
    EncryptedFileCredentialStore(
        path=vault_path, passphrase=vault_pass, profile="prod"
    ).set_credentials(prod_creds)

    prompt_calls: list[str] = []

    def fake_getpass(prompt: str) -> str:
        prompt_calls.append(prompt)
        return vault_pass

    monkeypatch.setattr("imednet.cli.auth.supports_interactive_stdin", lambda: True)
    monkeypatch.setattr("imednet.cli.auth.getpass.getpass", fake_getpass)

    # Profile-scoped interactive logout clears only 'uat'
    res_uat = _run_cli(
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
    assert res_uat.exit_code == 0, res_uat.stderr
    assert len(prompt_calls) == 1
    assert "for profile 'uat'" in res_uat.stdout
    assert vault_pass not in res_uat.stdout
    assert vault_pass not in res_uat.stderr
    assert (
        EncryptedFileCredentialStore(
            path=vault_path, passphrase=vault_pass, profile="uat"
        ).get_credentials()
        is None
    )
    assert (
        EncryptedFileCredentialStore(path=vault_path, passphrase=vault_pass).get_credentials()
        == default_creds
    )
    assert (
        EncryptedFileCredentialStore(
            path=vault_path, passphrase=vault_pass, profile="prod"
        ).get_credentials()
        == prod_creds
    )

    # Unscoped interactive logout clears only 'default' and keeps 'prod' intact
    prompt_calls.clear()
    res_default = _run_cli(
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
    assert res_default.exit_code == 0, res_default.stderr
    assert len(prompt_calls) == 1
    assert vault_pass not in res_default.stdout
    item = json.loads(res_default.stdout)["items"][0]
    assert item["cleared"] is True
    assert item["scope"] == "default"
    assert item["all_profiles"] is False
    assert (
        EncryptedFileCredentialStore(path=vault_path, passphrase=vault_pass).get_credentials()
        is None
    )
    assert (
        EncryptedFileCredentialStore(
            path=vault_path, passphrase=vault_pass, profile="prod"
        ).get_credentials()
        == prod_creds
    )


def test_auth_logout_non_interactive_locked_vault_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Non-interactive logout without unlock material fails closed and keeps all vault slots."""
    vault_path = tmp_path / "locked_logout.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    uat_creds = Credentials(oidc_token="locked-uat-oidc")  # pragma: allowlist secret
    prod_creds = Credentials(oidc_token="locked-prod-oidc")  # pragma: allowlist secret

    EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="uat").set_credentials(
        uat_creds
    )
    EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="prod").set_credentials(
        prod_creds
    )

    monkeypatch.setenv("IMEDNET_NON_INTERACTIVE", "1")

    for extra_args in ([], ["--profile", "uat"]):
        res = _run_cli(
            [
                "auth",
                "logout",
                *extra_args,
                "--backend",
                "vault",
                "--vault-path",
                str(vault_path),
            ]
        )
        assert res.exit_code == 1
        assert "Configuration Error:" in res.stderr
        assert "--vault-key-stdin" in res.stderr
        assert "--vault-passphrase-stdin" in res.stderr
        assert "IMEDNET_VAULT_KEY" in res.stderr
        assert "IMEDNET_VAULT_PASSPHRASE" in res.stderr
        assert "--vault-key/" not in res.stderr
        assert "--all-profiles" in res.stderr

    assert vault_path.exists()
    assert (
        EncryptedFileCredentialStore(
            path=vault_path, key=fernet_key, profile="uat"
        ).get_credentials()
        == uat_creds
    )
    assert (
        EncryptedFileCredentialStore(
            path=vault_path, key=fernet_key, profile="prod"
        ).get_credentials()
        == prod_creds
    )


def test_auth_logout_cli_unlock_flags_and_secret_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--vault-key and --vault-passphrase unlock targeted clears and redact secrets on errors."""
    key_vault = tmp_path / "key_vault.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    uat_creds = Credentials(oidc_token="flag-uat-oidc")  # pragma: allowlist secret
    prod_creds = Credentials(oidc_token="flag-prod-oidc")  # pragma: allowlist secret

    EncryptedFileCredentialStore(path=key_vault, key=fernet_key, profile="uat").set_credentials(
        uat_creds
    )
    EncryptedFileCredentialStore(path=key_vault, key=fernet_key, profile="prod").set_credentials(
        prod_creds
    )

    # Clear uat with --vault-key
    res_key = _run_cli(
        [
            "auth",
            "logout",
            "--profile",
            "uat",
            "--backend",
            "vault",
            "--vault-path",
            str(key_vault),
            f"--vault-key={fernet_key}",  # A random key can start with "-"
        ]
    )
    assert res_key.exit_code == 0, res_key.stderr
    assert fernet_key not in res_key.stdout
    assert (
        EncryptedFileCredentialStore(
            path=key_vault, key=fernet_key, profile="uat"
        ).get_credentials()
        is None
    )
    assert (
        EncryptedFileCredentialStore(
            path=key_vault, key=fernet_key, profile="prod"
        ).get_credentials()
        == prod_creds
    )

    # Clear uat with --vault-passphrase
    pass_vault = tmp_path / "pass_vault.enc"
    vault_pass = "cli-flag-vault-passphrase"  # pragma: allowlist secret
    EncryptedFileCredentialStore(
        path=pass_vault, passphrase=vault_pass, profile="uat"
    ).set_credentials(uat_creds)
    EncryptedFileCredentialStore(
        path=pass_vault, passphrase=vault_pass, profile="prod"
    ).set_credentials(prod_creds)

    res_pass = _run_cli(
        [
            "auth",
            "logout",
            "--profile",
            "uat",
            "--backend",
            "vault",
            "--vault-path",
            str(pass_vault),
            "--vault-passphrase",
            vault_pass,
        ]
    )
    assert res_pass.exit_code == 0, res_pass.stderr
    assert vault_pass not in res_pass.stdout
    assert (
        EncryptedFileCredentialStore(
            path=pass_vault, passphrase=vault_pass, profile="uat"
        ).get_credentials()
        is None
    )
    assert (
        EncryptedFileCredentialStore(
            path=pass_vault, passphrase=vault_pass, profile="prod"
        ).get_credentials()
        == prod_creds
    )

    # Error redaction for --vault-key, --vault-passphrase, and prompted passphrase
    leaked_key = "super-secret-cli-vault-key-999"  # pragma: allowlist secret
    leaked_pass = "super-secret-cli-vault-pass-888"  # pragma: allowlist secret
    prompted_pass = "super-secret-prompted-pass-777"  # pragma: allowlist secret

    def _boom_clear(self: EncryptedFileCredentialStore) -> None:
        raise RuntimeError(f"failed with {self._key or self._passphrase}")

    monkeypatch.setattr(EncryptedFileCredentialStore, "clear", _boom_clear)

    res_err_key = _run_cli(
        [
            "auth",
            "logout",
            "--backend",
            "vault",
            "--vault-path",
            str(key_vault),
            f"--vault-key={leaked_key}",  # A random key can start with "-"
        ]
    )
    assert res_err_key.exit_code == 1
    assert leaked_key not in res_err_key.stderr
    assert "********" in res_err_key.stderr

    res_err_pass = _run_cli(
        [
            "auth",
            "logout",
            "--backend",
            "vault",
            "--vault-path",
            str(pass_vault),
            "--vault-passphrase",
            leaked_pass,
        ]
    )
    assert res_err_pass.exit_code == 1
    assert leaked_pass not in res_err_pass.stderr
    assert "********" in res_err_pass.stderr

    monkeypatch.setattr("imednet.cli.auth.supports_interactive_stdin", lambda: True)
    monkeypatch.setattr("imednet.cli.auth.getpass.getpass", lambda _prompt: prompted_pass)
    res_err_prompt = _run_cli(
        [
            "auth",
            "logout",
            "--backend",
            "vault",
            "--vault-path",
            str(pass_vault),
        ]
    )
    assert res_err_prompt.exit_code == 1
    assert prompted_pass not in res_err_prompt.stderr
    assert "********" in res_err_prompt.stderr


def test_auth_logout_all_profiles_resets_vault_and_rejects_conflicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--all-profiles deletes the whole vault without unlock material and rejects --profile/keyring."""
    vault_path = tmp_path / "all_profiles_vault.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    uat_creds = Credentials(oidc_token="all-uat-oidc")  # pragma: allowlist secret
    prod_creds = Credentials(oidc_token="all-prod-oidc")  # pragma: allowlist secret

    EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="uat").set_credentials(
        uat_creds
    )
    EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="prod").set_credentials(
        prod_creds
    )

    # Rejects conflicting --profile flag without touching the vault
    res_conflict = _run_cli(
        [
            "auth",
            "logout",
            "--all-profiles",
            "--profile",
            "uat",
            "--backend",
            "vault",
            "--vault-path",
            str(vault_path),
        ]
    )
    assert res_conflict.exit_code == 1
    assert "Cannot combine --all-profiles with --profile" in res_conflict.stderr
    assert vault_path.exists()

    # Rejects --all-profiles on OS keyring backend
    fake_kr = _FakeKeyring()
    monkeypatch.setattr(KeyringCredentialStore, "is_available", classmethod(lambda cls, **kw: True))
    monkeypatch.setattr(KeyringCredentialStore, "_resolve_backend", lambda self: fake_kr)
    res_keyring = _run_cli(["auth", "logout", "--all-profiles", "--backend", "keyring"])
    assert res_keyring.exit_code == 1
    assert "encrypted vault backend" in res_keyring.stderr

    # Deletes entire vault without unlock material (JSON output)
    monkeypatch.setenv("IMEDNET_NON_INTERACTIVE", "1")
    res_json = _run_cli(
        [
            "auth",
            "logout",
            "--all-profiles",
            "--backend",
            "vault",
            "--vault-path",
            str(vault_path),
            "--format",
            "json",
        ]
    )
    assert res_json.exit_code == 0, res_json.stderr
    item = json.loads(res_json.stdout)["items"][0]
    assert item["cleared"] is True
    assert item["all_profiles"] is True
    assert item["scope"] == "all-profiles"
    assert item["profile"] is None
    assert item["vault_path"] == str(vault_path)
    assert not vault_path.exists()

    # Deletes entire vault without unlock material (text output)
    EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="prod").set_credentials(
        prod_creds
    )
    assert vault_path.exists()
    res_text = _run_cli(
        [
            "auth",
            "logout",
            "--all-profiles",
            "--backend",
            "vault",
            "--vault-path",
            str(vault_path),
        ]
    )
    assert res_text.exit_code == 0, res_text.stderr
    assert "Cleared all stored credentials" in res_text.stdout
    assert not vault_path.exists()


@pytest.mark.parametrize("auth_mode", ["api-key", "oidc"])
def test_auth_login_fails_before_prompting_when_no_backend_available(
    auth_mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """imednet auth login fails fast before prompting when no persistent backend is installed."""
    monkeypatch.setattr(
        KeyringCredentialStore, "is_available", classmethod(lambda cls, **kw: False)
    )
    monkeypatch.setattr(
        EncryptedFileCredentialStore, "is_available", classmethod(lambda cls: False)
    )
    monkeypatch.setattr("imednet.cli.auth.supports_interactive_stdin", lambda: True)

    prompt_mock = MagicMock(side_effect=AssertionError("_prompt_secret should not be called"))
    getpass_mock = MagicMock(side_effect=AssertionError("getpass.getpass should not be called"))
    monkeypatch.setattr("imednet.cli.auth._prompt_secret", prompt_mock)
    monkeypatch.setattr("imednet.cli.auth.getpass.getpass", getpass_mock)

    res = _run_cli(["auth", "login", "--auth-mode", auth_mode])
    assert res.exit_code == 1
    assert "Configuration Error:" in res.stderr
    assert "No persistent credential backend is available" in res.stderr
    assert "imednet[keyring]" in res.stderr
    assert "imednet[crypto]" in res.stderr
    prompt_mock.assert_not_called()
    getpass_mock.assert_not_called()


@pytest.mark.parametrize(
    ("backend", "expected_extra"),
    [
        ("keyring", "imednet[keyring]"),
        ("vault", "imednet[crypto]"),
    ],
)
@pytest.mark.parametrize("auth_mode", ["api-key", "oidc"])
def test_auth_login_explicit_unavailable_backend_fails_before_prompting(
    backend: str,
    expected_extra: str,
    auth_mode: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit --backend keyring or --backend vault fails before prompting when unavailable."""
    monkeypatch.setattr(
        KeyringCredentialStore, "is_available", classmethod(lambda cls, **kw: False)
    )
    monkeypatch.setattr(
        EncryptedFileCredentialStore, "is_available", classmethod(lambda cls: False)
    )
    monkeypatch.setattr("imednet.cli.auth.supports_interactive_stdin", lambda: True)

    prompt_mock = MagicMock(side_effect=AssertionError("_prompt_secret should not be called"))
    getpass_mock = MagicMock(side_effect=AssertionError("getpass.getpass should not be called"))
    monkeypatch.setattr("imednet.cli.auth._prompt_secret", prompt_mock)
    monkeypatch.setattr("imednet.cli.auth.getpass.getpass", getpass_mock)

    res = _run_cli(["auth", "login", "--backend", backend, "--auth-mode", auth_mode])
    assert res.exit_code == 1
    assert "Configuration Error:" in res.stderr
    assert expected_extra in res.stderr
    prompt_mock.assert_not_called()
    getpass_mock.assert_not_called()


def test_auth_login_non_interactive_env_var_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Non-interactive auth login reads IMEDNET_API_KEY, IMEDNET_SECURITY_KEY, and IMEDNET_OIDC_TOKEN."""
    vault_path = tmp_path / "env_login.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("IMEDNET_NON_INTERACTIVE", "1")
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)
    monkeypatch.setenv("IMEDNET_API_KEY", "env-login-api-secret")
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "env-login-sec-secret")

    res_api = _run_cli(
        [
            "auth",
            "login",
            "--backend",
            "vault",
            "--vault-path",
            str(vault_path),
            "--format",
            "json",
        ]
    )
    assert res_api.exit_code == 0, res_api.stderr
    assert res_api.stderr == ""
    assert "env-login-api-secret" not in res_api.stdout
    assert "env-login-sec-secret" not in res_api.stdout
    api_item = json.loads(res_api.stdout)["items"][0]
    assert api_item["auth_mode"] == "api-key"
    assert api_item["stored"] is True
    assert EncryptedFileCredentialStore(path=vault_path, key=fernet_key).get_credentials() == (
        Credentials(
            api_key="env-login-api-secret",  # pragma: allowlist secret
            security_key="env-login-sec-secret",  # pragma: allowlist secret
        )
    )

    # Explicit --auth-mode oidc reads IMEDNET_OIDC_TOKEN even when API key env vars are set
    monkeypatch.setenv("IMEDNET_OIDC_TOKEN", "env-login-oidc-secret")
    res_oidc_explicit = _run_cli(
        [
            "auth",
            "login",
            "--auth-mode",
            "oidc",
            "--backend",
            "vault",
            "--vault-path",
            str(vault_path),
            "--profile",
            "oidc-explicit",
            "--format",
            "json",
        ]
    )
    assert res_oidc_explicit.exit_code == 0, res_oidc_explicit.stderr
    assert res_oidc_explicit.stderr == ""
    assert "env-login-oidc-secret" not in res_oidc_explicit.stdout
    assert json.loads(res_oidc_explicit.stdout)["items"][0]["auth_mode"] == "oidc"
    assert EncryptedFileCredentialStore(
        path=vault_path, key=fernet_key, profile="oidc-explicit"
    ).get_credentials() == Credentials(
        oidc_token="env-login-oidc-secret"  # pragma: allowlist secret
    )

    # Inferred OIDC mode when only IMEDNET_OIDC_TOKEN is set
    monkeypatch.delenv("IMEDNET_API_KEY")
    monkeypatch.delenv("IMEDNET_SECURITY_KEY")
    res_oidc_inferred = _run_cli(
        [
            "auth",
            "login",
            "--backend",
            "vault",
            "--vault-path",
            str(vault_path),
            "--profile",
            "oidc-inferred",
            "--format",
            "json",
        ]
    )
    assert res_oidc_inferred.exit_code == 0, res_oidc_inferred.stderr
    assert res_oidc_inferred.stderr == ""
    assert json.loads(res_oidc_inferred.stdout)["items"][0]["auth_mode"] == "oidc"
    assert EncryptedFileCredentialStore(
        path=vault_path, key=fernet_key, profile="oidc-inferred"
    ).get_credentials() == Credentials(
        oidc_token="env-login-oidc-secret"  # pragma: allowlist secret
    )


def test_auth_login_stdin_flags_and_vault_unlock_stdin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """auth login supports --*-stdin for API, security, OIDC, vault key, and vault passphrase."""
    vault_path = tmp_path / "stdin_vault.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("IMEDNET_NON_INTERACTIVE", "1")
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)

    # 1. --oidc-token-stdin infers oidc mode with no deprecation warning
    monkeypatch.setattr("sys.stdin", io.StringIO("stdin-oidc-token-value\n"))
    res_oidc = _run_cli(
        [
            "auth",
            "login",
            "--backend",
            "vault",
            "--vault-path",
            str(vault_path),
            "--profile",
            "oidc-stdin",
            "--oidc-token-stdin",
            "--format",
            "json",
        ]
    )
    assert res_oidc.exit_code == 0, res_oidc.stderr
    assert res_oidc.stderr == ""
    assert "stdin-oidc-token-value" not in res_oidc.stdout
    assert json.loads(res_oidc.stdout)["items"][0]["auth_mode"] == "oidc"
    assert EncryptedFileCredentialStore(
        path=vault_path, key=fernet_key, profile="oidc-stdin"
    ).get_credentials() == Credentials(
        oidc_token="stdin-oidc-token-value"  # pragma: allowlist secret
    )

    # 2. --api-key-stdin combined with IMEDNET_SECURITY_KEY
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "env-sec-for-stdin")
    monkeypatch.setattr("sys.stdin", io.StringIO("stdin-api-key-value\r\n"))
    res_api = _run_cli(
        [
            "auth",
            "login",
            "--backend",
            "vault",
            "--vault-path",
            str(vault_path),
            "--profile",
            "api-stdin",
            "--api-key-stdin",
        ]
    )
    assert res_api.exit_code == 0, res_api.stderr
    assert res_api.stderr == ""
    assert EncryptedFileCredentialStore(
        path=vault_path, key=fernet_key, profile="api-stdin"
    ).get_credentials() == Credentials(
        api_key="stdin-api-key-value",  # pragma: allowlist secret
        security_key="env-sec-for-stdin",  # pragma: allowlist secret
    )

    # 3. --security-key-stdin combined with IMEDNET_API_KEY
    monkeypatch.delenv("IMEDNET_SECURITY_KEY")
    monkeypatch.setenv("IMEDNET_API_KEY", "env-api-for-stdin")
    monkeypatch.setattr("sys.stdin", io.StringIO("stdin-sec-key-value\n"))
    res_sec = _run_cli(
        [
            "auth",
            "login",
            "--backend",
            "vault",
            "--vault-path",
            str(vault_path),
            "--profile",
            "sec-stdin",
            "--security-key-stdin",
        ]
    )
    assert res_sec.exit_code == 0, res_sec.stderr
    assert res_sec.stderr == ""
    assert EncryptedFileCredentialStore(
        path=vault_path, key=fernet_key, profile="sec-stdin"
    ).get_credentials() == Credentials(
        api_key="env-api-for-stdin",  # pragma: allowlist secret
        security_key="stdin-sec-key-value",  # pragma: allowlist secret
    )

    # 4. --vault-key-stdin resolved before store selection (auto backend selects vault)
    key_vault = tmp_path / "vault_key_stdin.enc"
    monkeypatch.delenv("IMEDNET_VAULT_KEY")
    monkeypatch.setenv("IMEDNET_API_KEY", "vk-stdin-api")
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "vk-stdin-sec")
    monkeypatch.setattr("sys.stdin", io.StringIO(f"{fernet_key}\n"))
    res_vk = _run_cli(
        [
            "auth",
            "login",
            "--vault-path",
            str(key_vault),
            "--vault-key-stdin",
            "--format",
            "json",
        ]
    )
    assert res_vk.exit_code == 0, res_vk.stderr
    assert res_vk.stderr == ""
    assert fernet_key not in res_vk.stdout
    assert json.loads(res_vk.stdout)["items"][0]["backend"] == "vault"
    assert EncryptedFileCredentialStore(path=key_vault, key=fernet_key).get_credentials() == (
        Credentials(
            api_key="vk-stdin-api",  # pragma: allowlist secret
            security_key="vk-stdin-sec",  # pragma: allowlist secret
        )
    )

    # 5. --vault-passphrase-stdin resolved before store selection
    pass_vault = tmp_path / "vault_pass_stdin.enc"
    vault_pass = "stdin-vault-passphrase-123"  # pragma: allowlist secret
    monkeypatch.delenv("IMEDNET_API_KEY")
    monkeypatch.delenv("IMEDNET_SECURITY_KEY")
    monkeypatch.setenv("IMEDNET_OIDC_TOKEN", "vp-stdin-oidc")
    monkeypatch.setattr("sys.stdin", io.StringIO(f"{vault_pass}\n"))
    res_vp = _run_cli(
        [
            "auth",
            "login",
            "--vault-path",
            str(pass_vault),
            "--vault-passphrase-stdin",
            "--format",
            "json",
        ]
    )
    assert res_vp.exit_code == 0, res_vp.stderr
    assert res_vp.stderr == ""
    assert vault_pass not in res_vp.stdout
    assert json.loads(res_vp.stdout)["items"][0]["backend"] == "vault"
    assert EncryptedFileCredentialStore(
        path=pass_vault, passphrase=vault_pass
    ).get_credentials() == Credentials(oidc_token="vp-stdin-oidc")  # pragma: allowlist secret


@pytest.mark.parametrize(
    ("flag_name", "stdin_flag"),
    [
        ("--api-key", "--api-key-stdin"),
        ("--security-key", "--security-key-stdin"),
        ("--oidc-token", "--oidc-token-stdin"),
        ("--vault-key", "--vault-key-stdin"),
        ("--vault-passphrase", "--vault-passphrase-stdin"),
    ],
)
def test_auth_login_rejects_conflicting_flag_and_stdin(
    flag_name: str,
    stdin_flag: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """auth login rejects combining any plaintext secret flag with its --*-stdin counterpart."""
    monkeypatch.setattr("sys.stdin", io.StringIO("stdin-value\n"))
    res = _run_cli(
        [
            "auth",
            "login",
            "--backend",
            "vault",
            "--vault-path",
            str(tmp_path / "conflict.enc"),
            flag_name,
            "flag-secret-value",
            stdin_flag,
        ]
    )
    assert res.exit_code == 1
    assert "Configuration Error:" in res.stderr
    assert f"Cannot combine {flag_name} with {stdin_flag}" in res.stderr
    assert "flag-secret-value" not in res.stderr


def test_auth_login_rejects_multiple_stdin_flags_and_empty_stdin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """auth login rejects multiple --*-stdin flags and empty stdin payloads."""
    vault_path = tmp_path / "stdin_errors.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)

    res_multi = _run_cli(
        [
            "auth",
            "login",
            "--backend",
            "vault",
            "--vault-path",
            str(vault_path),
            "--api-key-stdin",
            "--security-key-stdin",
        ]
    )
    assert res_multi.exit_code == 1
    assert "Configuration Error:" in res_multi.stderr
    assert "Cannot combine multiple stdin secret flags" in res_multi.stderr

    res_multi_vault = _run_cli(
        [
            "auth",
            "login",
            "--backend",
            "vault",
            "--vault-path",
            str(vault_path),
            "--vault-key-stdin",
            "--oidc-token-stdin",
        ]
    )
    assert res_multi_vault.exit_code == 1
    assert "Cannot combine multiple stdin secret flags" in res_multi_vault.stderr

    for stdin_flag, stdin_payload in (
        ("--oidc-token-stdin", ""),
        ("--api-key-stdin", "   \n"),
        ("--vault-key-stdin", "\r\n"),
        ("--vault-passphrase-stdin", ""),
    ):
        monkeypatch.setattr("sys.stdin", io.StringIO(stdin_payload))
        res_empty = _run_cli(
            [
                "auth",
                "login",
                "--backend",
                "vault",
                "--vault-path",
                str(vault_path),
                stdin_flag,
            ]
        )
        assert res_empty.exit_code == 1
        assert "Configuration Error:" in res_empty.stderr
        assert stdin_flag in res_empty.stderr


def test_auth_login_plaintext_warnings_and_stdin_secret_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plaintext secret flags emit stderr deprecation warnings; stdin secrets are redacted on errors."""
    vault_path = tmp_path / "warn_vault.enc"
    fernet_key = Fernet.generate_key().decode("ascii")

    res_warn = _run_cli(
        [
            "auth",
            "login",
            "--backend",
            "vault",
            "--vault-path",
            str(vault_path),
            f"--vault-key={fernet_key}",
            "--api-key",
            "warn-api-secret",
            "--security-key",
            "warn-sec-secret",
            "--format",
            "json",
        ]
    )
    assert res_warn.exit_code == 0, res_warn.stderr
    assert "Warning:" in res_warn.stderr
    assert "--vault-key" in res_warn.stderr
    assert "--api-key" in res_warn.stderr
    assert "--security-key" in res_warn.stderr
    assert "warn-api-secret" not in res_warn.stderr
    assert "warn-sec-secret" not in res_warn.stderr
    assert fernet_key not in res_warn.stderr
    assert json.loads(res_warn.stdout)["items"][0]["stored"] is True

    # Stdin secrets are registered in cli_secret_context and redacted if store write fails
    leaked_stdin_oidc = "super-secret-stdin-oidc-999"  # pragma: allowlist secret
    leaked_stdin_vault_pass = "super-secret-stdin-vpass-888"  # pragma: allowlist secret

    def _boom_set(self: EncryptedFileCredentialStore, creds: Credentials) -> None:
        raise RuntimeError(f"write failed for {creds.oidc_token} / {self._passphrase}")

    monkeypatch.setattr(EncryptedFileCredentialStore, "set_credentials", _boom_set)

    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)
    monkeypatch.setattr("sys.stdin", io.StringIO(f"{leaked_stdin_oidc}\n"))
    res_err_oidc = _run_cli(
        [
            "auth",
            "login",
            "--backend",
            "vault",
            "--vault-path",
            str(vault_path),
            "--oidc-token-stdin",
        ]
    )
    assert res_err_oidc.exit_code == 1
    assert leaked_stdin_oidc not in res_err_oidc.stderr
    assert "********" in res_err_oidc.stderr

    monkeypatch.delenv("IMEDNET_VAULT_KEY")
    monkeypatch.setenv("IMEDNET_OIDC_TOKEN", "env-oidc-token")
    monkeypatch.setattr("sys.stdin", io.StringIO(f"{leaked_stdin_vault_pass}\n"))
    res_err_vpass = _run_cli(
        [
            "auth",
            "login",
            "--backend",
            "vault",
            "--vault-path",
            str(vault_path),
            "--vault-passphrase-stdin",
        ]
    )
    assert res_err_vpass.exit_code == 1
    assert leaked_stdin_vault_pass not in res_err_vpass.stderr
    assert "********" in res_err_vpass.stderr


def test_auth_status_enforces_auth_mode_over_shell_and_store_and_isolates_partial_tiers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """auth status matches load_config for auth_mode filtering and non-mixing partial tiers."""
    from cryptography.fernet import Fernet

    from imednet.profiles import CONFIG_FILE_ENV

    cfg_path = tmp_path / "config.toml"
    vault_path = tmp_path / "vault.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(vault_path))
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)
    monkeypatch.setattr(
        KeyringCredentialStore, "is_available", classmethod(lambda cls, **kw: False)
    )

    api_env_file = tmp_path / "api.env"
    api_env_file.write_text(
        "IMEDNET_API_KEY=file-api-val\nIMEDNET_SECURITY_KEY=file-sec-val\n",  # pragma: allowlist secret
        encoding="utf-8",
    )
    partial_env_file = tmp_path / "partial.env"
    partial_env_file.write_text(
        "STATUS_PARTIAL_API=only-api-in-file\n",
        encoding="utf-8",
    )

    cfg_path.write_text(
        f"""
[profiles.api-only]
auth_mode = "api-key"
env_file = "{api_env_file.as_posix()}"

[profiles.oidc-store-only]
auth_mode = "oidc"

[profiles.partial-split]
env_file = "{partial_env_file.as_posix()}"
api_key_env = "STATUS_PARTIAL_API"  # pragma: allowlist secret
security_key_env = "STATUS_PARTIAL_SEC"  # pragma: allowlist secret
""",
        encoding="utf-8",
    )

    # Store API keys in vault for oidc-store-only -> must be filtered out by auth_mode="oidc"
    EncryptedFileCredentialStore(
        path=vault_path, key=fernet_key, profile="oidc-store-only"
    ).set_credentials(
        Credentials(
            api_key="vault-api-ignored",  # pragma: allowlist secret
            security_key="vault-sec-ignored",  # pragma: allowlist secret
        )
    )

    # 1. Shell IMEDNET_OIDC_TOKEN is filtered out by auth_mode="api-key", so profile env_file wins
    monkeypatch.setenv("IMEDNET_OIDC_TOKEN", "shell-oidc-ignored")
    res_api = _run_cli(["auth", "status", "--profile", "api-only", "--format", "json"])
    assert res_api.exit_code == 0, res_api.stderr
    api_item = json.loads(res_api.stdout)["items"][0]
    assert api_item["active_source"] == "profile"
    assert api_item["auth_mode"] == "api-key"
    monkeypatch.delenv("IMEDNET_OIDC_TOKEN", raising=False)

    # 2. Vault API keys are filtered out by auth_mode="oidc" -> reports unconfigured
    res_oidc = _run_cli(["auth", "status", "--profile", "oidc-store-only", "--format", "json"])
    assert res_oidc.exit_code == 0, res_oidc.stderr
    oidc_item = json.loads(res_oidc.stdout)["items"][0]
    assert oidc_item["active_source"] == "none"
    assert oidc_item["auth_mode"] == "unconfigured"

    # 3. Partial credentials split across env_file and os.environ NEVER mix
    monkeypatch.setenv("STATUS_PARTIAL_SEC", "shell-sec-must-not-mix")
    res_partial = _run_cli(["auth", "status", "--profile", "partial-split", "--format", "json"])
    assert res_partial.exit_code == 0, res_partial.stderr
    partial_item = json.loads(res_partial.stdout)["items"][0]
    assert partial_item["active_source"] == "none"
    assert partial_item["auth_mode"] == "unconfigured"


def test_auth_status_reports_active_study_in_json_and_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """imednet auth status reports active_study for unprofiled, profiled, env, and unset states."""
    from imednet.profiles import (
        CONFIG_FILE_ENV,
        ProfileConfig,
        clear_active_profile,
        clear_active_study,
        set_active_study,
        upsert_profile,
    )

    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "none")
    monkeypatch.delenv("IMEDNET_STUDY_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_PROFILE", raising=False)
    monkeypatch.chdir(tmp_path)

    # 1. No active study -> JSON active_study is None, text omits Active study line
    res_empty_json = _run_cli(["auth", "status", "--format", "json"])
    assert res_empty_json.exit_code == 0, res_empty_json.stderr
    empty_item = json.loads(res_empty_json.stdout)["items"][0]
    assert empty_item["active_study"] is None

    res_empty_text = _run_cli(["auth", "status"])
    assert res_empty_text.exit_code == 0, res_empty_text.stderr
    assert "Active study:" not in res_empty_text.stdout

    # 2. Unprofiled top-level active_study
    set_active_study("DEMO-STUDY")
    res_unprof_json = _run_cli(["auth", "status", "--format", "json"])
    assert res_unprof_json.exit_code == 0, res_unprof_json.stderr
    assert json.loads(res_unprof_json.stdout)["items"][0]["active_study"] == "DEMO-STUDY"

    res_unprof_text = _run_cli(["auth", "status"])
    assert res_unprof_text.exit_code == 0, res_unprof_text.stderr
    assert "Active study:" in res_unprof_text.stdout
    assert "DEMO-STUDY" in res_unprof_text.stdout

    # 3. Profiled study_key (and strict isolation when profile has no study_key)
    upsert_profile(
        ProfileConfig(name="uat", simulation_mode=True, study_key="UAT-STUDY"),
        activate=True,
    )
    res_prof_json = _run_cli(["auth", "status", "--format", "json"])
    assert res_prof_json.exit_code == 0, res_prof_json.stderr
    prof_item = json.loads(res_prof_json.stdout)["items"][0]
    assert prof_item["active_profile"] == "uat"
    assert prof_item["active_study"] == "UAT-STUDY"

    res_prof_text = _run_cli(["auth", "status"])
    assert res_prof_text.exit_code == 0, res_prof_text.stderr
    assert "Active profile:" in res_prof_text.stdout
    assert "Active study:" in res_prof_text.stdout
    assert "UAT-STUDY" in res_prof_text.stdout

    # Clearing profile study_key -> strict isolation (does NOT inherit DEMO-STUDY)
    clear_active_study()
    res_isolated = _run_cli(["auth", "status", "--format", "json"])
    assert res_isolated.exit_code == 0, res_isolated.stderr
    assert json.loads(res_isolated.stdout)["items"][0]["active_study"] is None

    # 4. IMEDNET_STUDY_KEY env override takes precedence
    monkeypatch.setenv("IMEDNET_STUDY_KEY", "ENV-STUDY-99")
    res_env = _run_cli(["auth", "status", "--format", "json"])
    assert res_env.exit_code == 0, res_env.stderr
    assert json.loads(res_env.stdout)["items"][0]["active_study"] == "ENV-STUDY-99"
    monkeypatch.delenv("IMEDNET_STUDY_KEY", raising=False)

    # 5. Clearing active_profile returns to unprofiled top-level DEMO-STUDY
    clear_active_profile()
    res_back = _run_cli(["auth", "status", "--format", "json"])
    assert res_back.exit_code == 0, res_back.stderr
    back_item = json.loads(res_back.stdout)["items"][0]
    assert back_item["active_profile"] is None
    assert back_item["active_study"] == "DEMO-STUDY"


def test_auth_logout_help_documents_stdin_and_deprecated_vault_flags() -> None:
    """auth logout --help documents --vault-*-stdin and deprecation notices on plaintext flags."""
    res = _run_cli(["auth", "logout", "--help"])
    assert res.exit_code == 0
    assert "--vault-key-stdin" in res.stdout
    assert "--vault-passphrase-stdin" in res.stdout
    assert "Deprecated: Fernet key" in res.stdout
    assert "Deprecated: Passphrase" in res.stdout


def test_auth_logout_stdin_unlock_deprecation_warnings_conflicts_and_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """auth logout supports --vault-*-stdin, warns on plaintext flags, rejects conflicts, and redacts errors."""
    monkeypatch.setenv("IMEDNET_NON_INTERACTIVE", "1")
    fernet_key = Fernet.generate_key().decode("ascii")
    vault_pass = "logout-stdin-passphrase-123"  # pragma: allowlist secret
    uat_creds = Credentials(oidc_token="logout-uat-oidc")  # pragma: allowlist secret
    prod_creds = Credentials(oidc_token="logout-prod-oidc")  # pragma: allowlist secret

    # 1. --vault-key-stdin unlocks and clears target profile without deprecation warning
    key_vault = tmp_path / "logout_key_stdin.enc"
    EncryptedFileCredentialStore(path=key_vault, key=fernet_key, profile="uat").set_credentials(
        uat_creds
    )
    EncryptedFileCredentialStore(path=key_vault, key=fernet_key, profile="prod").set_credentials(
        prod_creds
    )
    monkeypatch.setattr("sys.stdin", io.StringIO(f"{fernet_key}\n"))
    res_key_stdin = _run_cli(
        [
            "auth",
            "logout",
            "--profile",
            "uat",
            "--backend",
            "vault",
            "--vault-path",
            str(key_vault),
            "--vault-key-stdin",
        ]
    )
    assert res_key_stdin.exit_code == 0, res_key_stdin.stderr
    assert res_key_stdin.stderr == ""
    assert fernet_key not in res_key_stdin.stdout
    assert (
        EncryptedFileCredentialStore(
            path=key_vault, key=fernet_key, profile="uat"
        ).get_credentials()
        is None
    )
    assert (
        EncryptedFileCredentialStore(
            path=key_vault, key=fernet_key, profile="prod"
        ).get_credentials()
        == prod_creds
    )

    # 2. --vault-passphrase-stdin unlocks and clears target profile without deprecation warning
    pass_vault = tmp_path / "logout_pass_stdin.enc"
    EncryptedFileCredentialStore(
        path=pass_vault, passphrase=vault_pass, profile="uat"
    ).set_credentials(uat_creds)
    EncryptedFileCredentialStore(
        path=pass_vault, passphrase=vault_pass, profile="prod"
    ).set_credentials(prod_creds)
    monkeypatch.setattr("sys.stdin", io.StringIO(f"{vault_pass}\r\n"))
    res_pass_stdin = _run_cli(
        [
            "auth",
            "logout",
            "--profile",
            "uat",
            "--backend",
            "vault",
            "--vault-path",
            str(pass_vault),
            "--vault-passphrase-stdin",
        ]
    )
    assert res_pass_stdin.exit_code == 0, res_pass_stdin.stderr
    assert res_pass_stdin.stderr == ""
    assert vault_pass not in res_pass_stdin.stdout
    assert (
        EncryptedFileCredentialStore(
            path=pass_vault, passphrase=vault_pass, profile="uat"
        ).get_credentials()
        is None
    )

    # 3. Plaintext --vault-key and --vault-passphrase emit process-listing deprecation warnings
    res_warn_key = _run_cli(
        [
            "auth",
            "logout",
            "--profile",
            "prod",
            "--backend",
            "vault",
            "--vault-path",
            str(key_vault),
            f"--vault-key={fernet_key}",
        ]
    )
    assert res_warn_key.exit_code == 0, res_warn_key.stderr
    assert "Warning:" in res_warn_key.stderr
    assert "--vault-key" in res_warn_key.stderr
    assert "--vault-key-stdin" in res_warn_key.stderr
    assert fernet_key not in res_warn_key.stderr

    res_warn_pass = _run_cli(
        [
            "auth",
            "logout",
            "--profile",
            "prod",
            "--backend",
            "vault",
            "--vault-path",
            str(pass_vault),
            "--vault-passphrase",
            vault_pass,
        ]
    )
    assert res_warn_pass.exit_code == 0, res_warn_pass.stderr
    assert "Warning:" in res_warn_pass.stderr
    assert "--vault-passphrase" in res_warn_pass.stderr
    assert "--vault-passphrase-stdin" in res_warn_pass.stderr
    assert vault_pass not in res_warn_pass.stderr

    # 4. Conflicting flag + stdin pairs and multiple stdin flags fail cleanly
    for flag_name, stdin_flag in (
        ("--vault-key", "--vault-key-stdin"),
        ("--vault-passphrase", "--vault-passphrase-stdin"),
    ):
        monkeypatch.setattr("sys.stdin", io.StringIO("stdin-secret\n"))
        res_conflict = _run_cli(
            [
                "auth",
                "logout",
                "--backend",
                "vault",
                "--vault-path",
                str(key_vault),
                flag_name,
                "flag-secret",
                stdin_flag,
            ]
        )
        assert res_conflict.exit_code == 1
        assert f"Cannot combine {flag_name} with {stdin_flag}" in res_conflict.stderr
        assert "flag-secret" not in res_conflict.stderr

    res_multi = _run_cli(
        [
            "auth",
            "logout",
            "--backend",
            "vault",
            "--vault-path",
            str(key_vault),
            "--vault-key-stdin",
            "--vault-passphrase-stdin",
        ]
    )
    assert res_multi.exit_code == 1
    assert "Cannot combine multiple stdin secret flags" in res_multi.stderr

    # 5. Empty stdin raises ConfigurationError
    for stdin_flag, payload in (("--vault-key-stdin", ""), ("--vault-passphrase-stdin", "  \n")):
        monkeypatch.setattr("sys.stdin", io.StringIO(payload))
        res_empty = _run_cli(
            [
                "auth",
                "logout",
                "--backend",
                "vault",
                "--vault-path",
                str(key_vault),
                stdin_flag,
            ]
        )
        assert res_empty.exit_code == 1
        assert "Configuration Error:" in res_empty.stderr
        assert stdin_flag in res_empty.stderr

    # 6. Stdin vault secret is redacted on store failure
    leaked_stdin_pass = "super-secret-logout-stdin-pass-999"  # pragma: allowlist secret
    EncryptedFileCredentialStore(path=pass_vault, passphrase=vault_pass).set_credentials(uat_creds)

    def _boom_clear(self: EncryptedFileCredentialStore) -> None:
        raise RuntimeError(f"logout clear failed for {self._passphrase}")

    monkeypatch.setattr(EncryptedFileCredentialStore, "clear", _boom_clear)
    monkeypatch.setattr("sys.stdin", io.StringIO(f"{leaked_stdin_pass}\n"))
    res_redact = _run_cli(
        [
            "auth",
            "logout",
            "--backend",
            "vault",
            "--vault-path",
            str(pass_vault),
            "--vault-passphrase-stdin",
        ]
    )
    assert res_redact.exit_code == 1
    assert leaked_stdin_pass not in res_redact.stderr
    assert "********" in res_redact.stderr


def test_auth_login_interactive_prompts_confirm_only_for_new_vault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """auth login prompts twice when creating a new vault and once when unlocking an existing vault."""
    vault_path = tmp_path / "interactive_login_vault.enc"
    vault_pass = "shared-interactive-pass-123"  # pragma: allowlist secret
    monkeypatch.setattr("imednet.cli.auth.supports_interactive_stdin", lambda: True)

    # 1. New vault prompts twice; mismatch aborts without creating vault
    mismatch_prompts: list[str] = []
    mismatch_answers = iter(["first-pass", "second-pass"])

    def _mismatch_getpass(prompt: str) -> str:
        mismatch_prompts.append(prompt)
        return next(mismatch_answers)

    monkeypatch.setattr("imednet.cli.auth.getpass.getpass", _mismatch_getpass)
    res_mismatch = _run_cli(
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
            "uat-oidc-secret",
        ]
    )
    assert res_mismatch.exit_code == 1
    assert "do not match" in res_mismatch.stderr
    assert len(mismatch_prompts) == 2
    assert not vault_path.exists()

    # 2. New vault with matching passphrases prompts twice and writes uat slot
    new_prompts: list[str] = []
    new_answers = iter([vault_pass, vault_pass])

    def _new_getpass(prompt: str) -> str:
        new_prompts.append(prompt)
        return next(new_answers)

    monkeypatch.setattr("imednet.cli.auth.getpass.getpass", _new_getpass)
    res_new = _run_cli(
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
            "uat-oidc-secret",
        ]
    )
    assert res_new.exit_code == 0, res_new.stderr
    assert len(new_prompts) == 2
    assert vault_path.exists()

    # 3. Existing vault prompts only once and preserves uat while adding prod
    existing_prompts: list[str] = []

    def _existing_getpass(prompt: str) -> str:
        existing_prompts.append(prompt)
        return vault_pass

    monkeypatch.setattr("imednet.cli.auth.getpass.getpass", _existing_getpass)
    res_existing = _run_cli(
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
            "prod-oidc-secret",
        ]
    )
    assert res_existing.exit_code == 0, res_existing.stderr
    assert len(existing_prompts) == 1
    assert EncryptedFileCredentialStore(
        path=vault_path, passphrase=vault_pass, profile="uat"
    ).get_credentials() == Credentials(oidc_token="uat-oidc-secret")  # pragma: allowlist secret
    assert EncryptedFileCredentialStore(
        path=vault_path, passphrase=vault_pass, profile="prod"
    ).get_credentials() == Credentials(oidc_token="prod-oidc-secret")  # pragma: allowlist secret
