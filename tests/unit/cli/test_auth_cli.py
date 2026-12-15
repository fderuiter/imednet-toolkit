"""Unit and integration tests for `imednet auth login|status|logout` CLI commands."""

from __future__ import annotations

import io
import json
import os
import stat
import types
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

import pytest

from imednet.auth import EncryptedFileCredentialStore, KeyringCredentialStore
from imednet.cli import app


def _invoke_cli(args: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    exit_code = 0
    try:
        with redirect_stdout(out), redirect_stderr(err):
            app(args)
    except SystemExit as exc:
        exit_code = int(exc.code) if isinstance(exc.code, int) else (1 if exc.code else 0)
    return exit_code, out.getvalue(), err.getvalue()


class _FakePasswordDeleteError(Exception):
    pass


class _FakeKeyringBackend:
    priority = 5


class _FakeKeyringModule:
    def __init__(self) -> None:
        self.data: dict[tuple[str, str], str] = {}
        self.errors = types.SimpleNamespace(PasswordDeleteError=_FakePasswordDeleteError)

    def get_keyring(self) -> object:
        return _FakeKeyringBackend()

    def get_password(self, service: str, username: str) -> str | None:
        return self.data.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.data[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        key = (service, username)
        if key not in self.data:
            raise _FakePasswordDeleteError("missing")
        del self.data[key]


def test_auth_cli_vault_login_status_logout_from_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`imednet auth login|status|logout` works end-to-end against encrypted 0600 vault."""
    vault_file = tmp_path / "credentials.vault"
    vault_key = "cli-vault-passphrase-123"  # pragma: allowlist secret
    secret_api = "super-secret-api-value"  # pragma: allowlist secret
    secret_sec = "super-secret-sec-value"  # pragma: allowlist secret

    monkeypatch.setenv("IMEDNET_NON_INTERACTIVE", "1")
    monkeypatch.setenv("IMEDNET_VAULT_KEY", vault_key)
    monkeypatch.setenv("IMEDNET_API_KEY", secret_api)
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", secret_sec)
    monkeypatch.delenv("IMEDNET_OIDC_TOKEN", raising=False)

    rc, out, err = _invoke_cli(
        [
            "auth",
            "login",
            "--backend",
            "vault",
            "--vault-path",
            str(vault_file),
            "--from-env",
        ]
    )
    assert rc == 0, f"stderr={err}"
    assert "encrypted vault" in out
    assert secret_api not in out and secret_api not in err
    assert secret_sec not in out and secret_sec not in err
    assert vault_key not in out and vault_key not in err
    assert vault_file.is_file()
    if os.name == "posix":
        assert stat.S_IMODE(vault_file.stat().st_mode) == 0o600

    # Status (JSON and text) reports active backend without printing secrets
    rc_json, out_json, err_json = _invoke_cli(
        [
            "auth",
            "status",
            "--backend",
            "vault",
            "--vault-path",
            str(vault_file),
            "--format",
            "json",
        ]
    )
    assert rc_json == 0, f"stderr={err_json}"
    payload = json.loads(out_json)
    assert payload["activeBackend"] == "vault"
    assert payload["storedState"] == "stored"
    assert payload["storedAuthMode"] == "api-key"
    assert payload["vaultExists"] is True
    assert secret_api not in out_json
    assert secret_sec not in out_json
    assert vault_key not in out_json

    rc_txt, out_txt, _ = _invoke_cli(
        ["auth", "status", "--backend", "vault", "--vault-path", str(vault_file)]
    )
    assert rc_txt == 0
    assert "Active backend     : vault" in out_txt
    assert "stored (mode: api-key)" in out_txt
    assert secret_api not in out_txt
    assert secret_sec not in out_txt
    assert vault_key not in out_txt

    # Logout deletes the vault file
    rc_out, out_logout, err_logout = _invoke_cli(
        ["auth", "logout", "--backend", "vault", "--vault-path", str(vault_file)]
    )
    assert rc_out == 0, f"stderr={err_logout}"
    assert "Cleared stored credentials from vault backend." in out_logout
    assert not vault_file.exists()


def test_auth_cli_keyring_interactive_login_status_logout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`imednet auth login|status|logout` works against OS keyring backend via masked prompts."""
    fake_kr = _FakeKeyringModule()
    fake_store = KeyringCredentialStore(keyring_module=fake_kr)

    monkeypatch.delenv("IMEDNET_NON_INTERACTIVE", raising=False)
    monkeypatch.delenv("IMEDNET_API_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_SECURITY_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_OIDC_TOKEN", raising=False)

    import imednet.cli.auth as auth_cli_mod

    monkeypatch.setattr(auth_cli_mod, "supports_interactive_stdin", lambda: True)
    monkeypatch.setattr(
        auth_cli_mod,
        "resolve_credential_store",
        lambda **kwargs: fake_store,
    )
    monkeypatch.setattr(KeyringCredentialStore, "is_available", classmethod(lambda cls, **kw: True))
    monkeypatch.setattr(auth_cli_mod, "_prompt_choice", lambda prompt, default="1": "2")
    monkeypatch.setattr(auth_cli_mod, "_prompt_secret", lambda prompt: "oidc-secret-token-xyz")

    rc, out, err = _invoke_cli(["auth", "login", "--backend", "keyring"])
    assert rc == 0, f"stderr={err}"
    assert "keyring backend" in out
    assert "oidc-secret-token-xyz" not in out
    assert "oidc-secret-token-xyz" not in err

    rc_st, out_st, _ = _invoke_cli(["auth", "status", "--backend", "keyring", "--format", "json"])
    assert rc_st == 0
    payload = json.loads(out_st)
    assert payload["activeBackend"] == "keyring"
    assert payload["storedState"] == "stored"
    assert payload["storedAuthMode"] == "oidc"
    assert "oidc-secret-token-xyz" not in out_st

    rc_lo, out_lo, _ = _invoke_cli(["auth", "logout", "--backend", "keyring"])
    assert rc_lo == 0
    assert "Cleared stored credentials from keyring backend." in out_lo
    assert fake_store.get_credentials() is None


def test_auth_cli_non_interactive_never_hangs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-interactive login exits cleanly with code 1 instead of blocking on getpass/input."""
    monkeypatch.setenv("IMEDNET_NON_INTERACTIVE", "1")
    monkeypatch.delenv("IMEDNET_VAULT_KEY", raising=False)

    def _forbid_prompt(*args: Any, **kwargs: Any) -> str:
        raise AssertionError("Interactive prompt must not be called in non-interactive mode")

    import imednet.cli.auth as auth_cli_mod

    monkeypatch.setattr(auth_cli_mod, "_prompt_secret", _forbid_prompt)
    monkeypatch.setattr(auth_cli_mod, "_prompt_choice", _forbid_prompt)

    vault_file = tmp_path / "credentials.vault"
    rc, _, err = _invoke_cli(
        ["auth", "login", "--backend", "vault", "--vault-path", str(vault_file)]
    )
    assert rc == 1
    assert "IMEDNET_VAULT_KEY" in err

    # With vault key set but without --from-env, still refuses interactive credential prompt
    monkeypatch.setenv("IMEDNET_VAULT_KEY", "non-interactive-key")
    rc2, _, err2 = _invoke_cli(
        ["auth", "login", "--backend", "vault", "--vault-path", str(vault_file)]
    )
    assert rc2 == 1
    assert "--from-env" in err2

    # Locked vault status never prompts and reports locked state
    EncryptedFileCredentialStore(path=vault_file, vault_key="non-interactive-key").set_credentials(
        auth_cli_mod.Credentials(api_key="a", security_key="b")
    )
    monkeypatch.delenv("IMEDNET_VAULT_KEY", raising=False)
    rc3, out3, _ = _invoke_cli(
        [
            "auth",
            "status",
            "--backend",
            "vault",
            "--vault-path",
            str(vault_file),
            "--format",
            "json",
        ]
    )
    assert rc3 == 0
    assert json.loads(out3)["storedState"] == "locked"


def test_auth_cli_interactive_vault_login_passphrase_mismatch_and_logout_all(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Interactive vault login validates passphrase confirmation, stores API keys, and logout --backend all clears."""
    import imednet.cli.auth as auth_cli_mod

    vault_file = tmp_path / "interactive.vault"
    monkeypatch.delenv("IMEDNET_NON_INTERACTIVE", raising=False)
    monkeypatch.delenv("IMEDNET_VAULT_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_API_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_SECURITY_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_OIDC_TOKEN", raising=False)
    monkeypatch.setattr(auth_cli_mod, "supports_interactive_stdin", lambda: True)
    monkeypatch.setattr(
        KeyringCredentialStore, "is_available", classmethod(lambda cls, **kw: False)
    )

    # Passphrase mismatch fails cleanly
    mismatch_answers = iter(["pass-one", "pass-two"])
    monkeypatch.setattr(auth_cli_mod, "_prompt_secret", lambda prompt: next(mismatch_answers))
    rc_mm, _, err_mm = _invoke_cli(
        ["auth", "login", "--backend", "vault", "--vault-path", str(vault_file)]
    )
    assert rc_mm == 1
    assert "do not match" in err_mm

    # Matching passphrase + API key mode succeeds
    ok_answers = iter(["good-pass", "good-pass", "int-api-key", "int-sec-key"])
    monkeypatch.setattr(auth_cli_mod, "_prompt_choice", lambda prompt, default="1": "1")
    monkeypatch.setattr(auth_cli_mod, "_prompt_secret", lambda prompt: next(ok_answers))
    rc_ok, out_ok, err_ok = _invoke_cli(
        ["auth", "login", "--backend", "vault", "--vault-path", str(vault_file)]
    )
    assert rc_ok == 0, f"stderr={err_ok}"
    assert "api-key" in out_ok
    assert "good-pass" not in out_ok
    assert "int-api-key" not in out_ok

    # Logout --backend all clears vault
    rc_all, out_all, _ = _invoke_cli(
        ["auth", "logout", "--backend", "all", "--vault-path", str(vault_file)]
    )
    assert rc_all == 0
    assert "vault" in out_all
    assert not vault_file.exists()

    # Logout --backend all when already empty prints clean message
    rc_empty, out_empty, _ = _invoke_cli(
        ["auth", "logout", "--backend", "all", "--vault-path", str(vault_file)]
    )
    assert rc_empty == 0
    assert "No stored credentials found." in out_empty


def test_auth_cli_from_env_oidc_and_missing_env_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`imednet auth login --from-env` supports OIDC mode and errors clearly when env vars are missing."""
    vault_file = tmp_path / "oidc.vault"
    monkeypatch.setenv("IMEDNET_NON_INTERACTIVE", "1")
    monkeypatch.setenv("IMEDNET_VAULT_KEY", "oidc-vault-pass")
    monkeypatch.delenv("IMEDNET_API_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_SECURITY_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_OIDC_TOKEN", raising=False)

    # Missing API keys with --from-env
    rc_no_api, _, err_no_api = _invoke_cli(
        ["auth", "login", "--backend", "vault", "--vault-path", str(vault_file), "--from-env"]
    )
    assert rc_no_api == 1
    assert "IMEDNET_API_KEY" in err_no_api

    # Missing OIDC token with --auth-mode oidc --from-env
    rc_no_oidc, _, err_no_oidc = _invoke_cli(
        [
            "auth",
            "login",
            "--backend",
            "vault",
            "--vault-path",
            str(vault_file),
            "--auth-mode",
            "oidc",
            "--from-env",
        ]
    )
    assert rc_no_oidc == 1
    assert "IMEDNET_OIDC_TOKEN" in err_no_oidc

    # Valid OIDC token with --from-env succeeds
    monkeypatch.setenv("IMEDNET_OIDC_TOKEN", "env-oidc-token-abc")
    rc_ok, out_ok, err_ok = _invoke_cli(
        ["auth", "login", "--backend", "vault", "--vault-path", str(vault_file), "--from-env"]
    )
    assert rc_ok == 0, f"stderr={err_ok}"
    assert "oidc" in out_ok
    assert "env-oidc-token-abc" not in out_ok
