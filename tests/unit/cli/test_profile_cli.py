"""Unit tests for profile CLI commands, studies use, global --profile, and consolidated .env loading."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from imednet import cli
from imednet.profiles import CONFIG_FILE_ENV, PROFILE_ENV, load_config_registry


@dataclass
class _CliResult:
    exit_code: int
    stdout: str
    stderr: str


class _LocalCliRunner:
    def __init__(self, capsys: pytest.CaptureFixture[str]) -> None:
        self._capsys = capsys

    def invoke(self, app_fn: Any, args: list[str]) -> _CliResult:
        self._capsys.readouterr()
        exit_code = 0
        try:
            app_fn(args)
        except SystemExit as exc:
            exit_code = exc.code if isinstance(exc.code, int) else 1
        captured = self._capsys.readouterr()
        return _CliResult(exit_code=exit_code, stdout=captured.out, stderr=captured.err)


@pytest.fixture
def runner(capsys: pytest.CaptureFixture[str]) -> _LocalCliRunner:
    """Provide a lightweight CLI runner capturing stdout, stderr, and exit codes."""
    return _LocalCliRunner(capsys)


def _clear_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "IMEDNET_API_KEY",
        "IMEDNET_SECURITY_KEY",
        "IMEDNET_OIDC_TOKEN",
        "IMEDNET_BASE_URL",
        "IMEDNET_STUDY_KEY",
        "IMEDNET_SIMULATION_MODE",
        "IMEDNET_CLI_OUTPUT_FORMAT",
        PROFILE_ENV,
        CONFIG_FILE_ENV,
        "XDG_CONFIG_HOME",
    ):
        monkeypatch.delenv(key, raising=False)


def test_profile_cli_crud_and_secret_masking(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """profile add/list/show/use/remove store secrets in CredentialStore and never in config.toml."""
    from cryptography.fernet import Fernet

    from imednet.auth.credentials import Credentials
    from imednet.auth.stores import EncryptedFileCredentialStore

    _clear_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    vault_path = tmp_path / "profile_vault.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(vault_path))
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)

    # Add profile 'uat' with secrets -> stored in profile-scoped vault, never in config.toml
    res_add = runner.invoke(
        cli.app,
        [
            "profile",
            "add",
            "uat",
            "--base-url",
            "https://edc.uat.imednetapi.com",
            "--api-key",
            "super-secret-uat-api",
            "--security-key",
            "super-secret-uat-sec",
            "--study-key",
            "DEMO",
            "--simulation-mode",
            "--use",
        ],
    )
    assert res_add.exit_code == 0, res_add.stderr
    assert "super-secret-uat-api" not in res_add.stdout
    assert "super-secret-uat-sec" not in res_add.stdout

    raw_toml = cfg_path.read_text(encoding="utf-8")
    assert "super-secret-uat-api" not in raw_toml
    assert "super-secret-uat-sec" not in raw_toml
    assert "api_key" not in raw_toml
    assert "security_key" not in raw_toml

    assert EncryptedFileCredentialStore(
        path=vault_path, key=fernet_key, profile="uat"
    ).get_credentials() == Credentials(
        api_key="super-secret-uat-api",  # pragma: allowlist secret
        security_key="super-secret-uat-sec",  # pragma: allowlist secret
    )

    # Add second profile 'prod' with OIDC token
    res_add_prod = runner.invoke(
        cli.app,
        [
            "profile",
            "add",
            "prod",
            "--base-url",
            "https://edc.prod.imednetapi.com",
            "--oidc-token",
            "super-secret-prod-oidc",
        ],
    )
    assert res_add_prod.exit_code == 0, res_add_prod.stderr
    assert "super-secret-prod-oidc" not in res_add_prod.stdout
    assert "super-secret-prod-oidc" not in cfg_path.read_text(encoding="utf-8")
    assert EncryptedFileCredentialStore(
        path=vault_path, key=fernet_key, profile="prod"
    ).get_credentials() == Credentials(
        oidc_token="super-secret-prod-oidc"  # pragma: allowlist secret
    )

    # List profiles in JSON
    res_list = runner.invoke(cli.app, ["profile", "list", "--format", "json"])
    assert res_list.exit_code == 0, res_list.stderr
    listed = json.loads(res_list.stdout)["items"]
    assert [row["name"] for row in listed] == ["prod", "uat"]
    uat_row = next(row for row in listed if row["name"] == "uat")
    assert uat_row["active"] == "*"
    assert uat_row["study_key"] == "DEMO"

    # Show profile 'uat' never leaks secrets
    res_show = runner.invoke(cli.app, ["profile", "show", "--format", "json"])
    assert res_show.exit_code == 0, res_show.stderr
    shown = json.loads(res_show.stdout)
    assert shown["name"] == "uat"
    assert shown["api_key"] is None
    assert shown["security_key"] is None
    assert "super-secret-uat-api" not in res_show.stdout
    assert "super-secret-uat-sec" not in res_show.stdout

    # Switch active profile to 'prod'
    res_use = runner.invoke(cli.app, ["profile", "use", "prod"])
    assert res_use.exit_code == 0, res_use.stderr
    assert load_config_registry().active_profile == "prod"

    # Show 'prod' never leaks oidc_token
    res_show_prod = runner.invoke(cli.app, ["profile", "show", "prod", "--format", "json"])
    assert res_show_prod.exit_code == 0, res_show_prod.stderr
    assert json.loads(res_show_prod.stdout)["oidc_token"] is None
    assert "super-secret-prod-oidc" not in res_show_prod.stdout

    # Remove 'prod' clears active_profile
    res_rm = runner.invoke(cli.app, ["profile", "remove", "prod"])
    assert res_rm.exit_code == 0, res_rm.stderr
    assert load_config_registry().active_profile is None
    assert load_config_registry().get("prod") is None


def test_profile_add_secret_flags_without_unlocked_store_errors_cleanly(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """profile add with secrets and no unlocked store fails with auth login guidance and writes no secrets."""
    _clear_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "none")

    res = runner.invoke(
        cli.app,
        [
            "profile",
            "add",
            "staging",
            "--base-url",
            "https://edc.staging.imednetapi.com",
            "--api-key",
            "staging-secret-api",
            "--security-key",
            "staging-secret-sec",
        ],
    )
    assert res.exit_code == 1
    assert "imednet auth login --profile staging" in res.stderr
    assert "staging-secret-api" not in res.stderr
    assert "staging-secret-sec" not in res.stderr
    assert not cfg_path.exists()


def test_studies_use_persists_and_applies_to_subsequent_commands(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """imednet studies use <study_key> persists active study and applies to study-scoped commands."""
    _clear_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))

    # Add a simulation profile and activate it
    res_add = runner.invoke(
        cli.app,
        ["profile", "add", "sim", "--simulation-mode", "--use"],
    )
    assert res_add.exit_code == 0, res_add.stderr

    # Persist active study via `imednet studies use DEMO`
    res_use = runner.invoke(cli.app, ["studies", "use", "DEMO"])
    assert res_use.exit_code == 0, res_use.stderr
    assert load_config_registry().profiles["sim"].study_key == "DEMO"

    # Subsequent study-scoped command omits study_key and succeeds using persisted study
    res_subjects = runner.invoke(cli.app, ["subjects", "list", "--format", "json"])
    assert res_subjects.exit_code == 0, res_subjects.stderr
    subjects_payload = json.loads(res_subjects.stdout)
    assert subjects_payload["resource"] == "subjects"
    assert isinstance(subjects_payload["items"], list)


def test_global_profile_and_validate_standards_profile_do_not_collide() -> None:
    """imednet --profile uat workflows validate-standards --profile drug parses both flags."""
    parser = cli._build_scoped_parser(
        ["--profile", "uat", "workflows", "validate-standards", "--profile", "drug", "STUDY_001"]
    )
    parsed = parser.parse_args(
        ["--profile", "uat", "workflows", "validate-standards", "--profile", "drug", "STUDY_001"]
    )
    assert parsed.profile == "uat"
    assert parsed.standards_profile == "drug"
    assert parsed.study_key == "STUDY_001"


def test_cli_dotenv_single_load_cleanup_and_stdlib_fallback(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """CLI .env loading runs once, cleans up os.environ on exit, and works without python-dotenv."""
    _clear_env(monkeypatch)
    monkeypatch.setenv(CONFIG_FILE_ENV, str(tmp_path / "config.toml"))
    dotenv_file = tmp_path / ".env"
    dotenv_file.write_text(
        "# Comment line\n"
        "export IMEDNET_SIMULATION_MODE=true\n"
        'IMEDNET_STUDY_KEY="DEMO"\n'
        "IMEDNET_CUSTOM_DOTENV_MARKER=ephemeral_value # inline comment\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    # Simulate environment without optional python-dotenv installed
    monkeypatch.setitem(sys.modules, "dotenv", None)

    result = runner.invoke(cli.app, ["subjects", "list", "--format", "json"])
    assert result.exit_code == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["resource"] == "subjects"
    assert isinstance(payload["items"], list)

    # No leaked keys in os.environ after app() exits
    assert "IMEDNET_SIMULATION_MODE" not in os.environ
    assert "IMEDNET_STUDY_KEY" not in os.environ
    assert "IMEDNET_CUSTOM_DOTENV_MARKER" not in os.environ


def test_with_sdk_binds_profile_context_from_active_profile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """@with_sdk binds profile_context from sdk.config.profile and resets it on exit."""
    from imednet.cli.decorators import with_sdk
    from imednet.core.context import get_profile_context
    from imednet.profiles import ProfileConfig, upsert_profile

    _clear_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    upsert_profile(
        ProfileConfig(name="uat-cli", simulation_mode=True, study_key="DEMO"),
        activate=True,
        path=cfg_path,
    )

    observed: list[str | None] = []

    @with_sdk
    def _sample_cmd(sdk: Any) -> str | None:
        observed.append(get_profile_context())
        return sdk.profile

    assert get_profile_context() is None
    assert _sample_cmd() == "uat-cli"
    assert observed == ["uat-cli"]
    assert get_profile_context() is None


def test_profile_add_oidc_verification_flags_validation_and_preservation(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """profile add parses, validates, persists, and preserves all six OIDC verification flags."""
    _clear_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))

    res_add = runner.invoke(
        cli.app,
        [
            "profile",
            "add",
            "prod",
            "--base-url",
            "https://edc.prod.imednetapi.com",
            "--oidc-issuer",
            "https://prod.idp.example",
            "--oidc-audience",
            "imednet-prod",
            "--oidc-jwks-url",
            "https://prod.idp.example/.well-known/jwks.json",
            "--oidc-algorithms",
            "RS256, ES256",
            "--oidc-public-key-env",
            "PROD_OIDC_PUBLIC_KEY",
            "--oidc-leeway",
            "15.5",
        ],
    )
    assert res_add.exit_code == 0, res_add.stderr

    loaded = load_config_registry(cfg_path).get("prod")
    assert loaded is not None
    assert loaded.oidc_issuer == "https://prod.idp.example"
    assert loaded.oidc_audience == "imednet-prod"
    assert loaded.oidc_jwks_url == "https://prod.idp.example/.well-known/jwks.json"
    assert loaded.oidc_algorithms == ("RS256", "ES256")
    assert loaded.oidc_public_key_env == "PROD_OIDC_PUBLIC_KEY"
    assert loaded.oidc_leeway == 15.5

    # Show displays all six OIDC verification fields
    res_show = runner.invoke(cli.app, ["profile", "show", "prod", "--format", "json"])
    assert res_show.exit_code == 0, res_show.stderr
    shown = json.loads(res_show.stdout)
    assert shown["oidc_issuer"] == "https://prod.idp.example"
    assert shown["oidc_audience"] == "imednet-prod"
    assert shown["oidc_jwks_url"] == "https://prod.idp.example/.well-known/jwks.json"
    assert shown["oidc_algorithms"] == ["RS256", "ES256"]
    assert shown["oidc_public_key_env"] == "PROD_OIDC_PUBLIC_KEY"
    assert shown["oidc_leeway"] == 15.5

    # Updating an unrelated field preserves all existing oidc_* settings
    res_update = runner.invoke(cli.app, ["profile", "add", "prod", "--timeout", "45"])
    assert res_update.exit_code == 0, res_update.stderr
    preserved = load_config_registry(cfg_path).get("prod")
    assert preserved is not None
    assert preserved.timeout == 45.0
    assert preserved.oidc_issuer == "https://prod.idp.example"
    assert preserved.oidc_audience == "imednet-prod"
    assert preserved.oidc_jwks_url == "https://prod.idp.example/.well-known/jwks.json"
    assert preserved.oidc_algorithms == ("RS256", "ES256")
    assert preserved.oidc_public_key_env == "PROD_OIDC_PUBLIC_KEY"
    assert preserved.oidc_leeway == 15.5

    # Zero leeway is valid and updates only oidc_leeway
    res_zero = runner.invoke(cli.app, ["profile", "add", "prod", "--oidc-leeway", "0"])
    assert res_zero.exit_code == 0, res_zero.stderr
    zeroed = load_config_registry(cfg_path).get("prod")
    assert zeroed is not None
    assert zeroed.oidc_leeway == 0.0
    assert zeroed.oidc_issuer == "https://prod.idp.example"

    # Invalid --oidc-leeway values are rejected cleanly
    for invalid in ("-1", "nan", "inf", "-inf"):
        res_bad = runner.invoke(cli.app, ["profile", "add", "prod", f"--oidc-leeway={invalid}"])
        assert res_bad.exit_code == 1
        assert "non-negative finite" in res_bad.stderr
