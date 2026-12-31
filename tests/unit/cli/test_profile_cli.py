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
    res_use = runner.invoke(cli.app, ["profile", "use", "prod", "--confirm-prod"])
    assert res_use.exit_code == 0, res_use.stderr
    assert load_config_registry().active_profile == "prod"

    # Show 'prod' never leaks oidc_token
    res_show_prod = runner.invoke(cli.app, ["profile", "show", "prod", "--format", "json"])
    assert res_show_prod.exit_code == 0, res_show_prod.stderr
    assert json.loads(res_show_prod.stdout)["oidc_token"] is None
    assert "super-secret-prod-oidc" not in res_show_prod.stdout

    # Remove 'prod' clears active_profile and purges prod's vault entry while keeping uat intact
    res_rm = runner.invoke(cli.app, ["profile", "remove", "prod"])
    assert res_rm.exit_code == 0, res_rm.stderr
    assert "cleared stored credentials from vault backend" in res_rm.stdout
    assert load_config_registry().active_profile is None
    assert load_config_registry().get("prod") is None
    assert (
        EncryptedFileCredentialStore(
            path=vault_path, key=fernet_key, profile="prod"
        ).get_credentials()
        is None
    )
    assert EncryptedFileCredentialStore(
        path=vault_path, key=fernet_key, profile="uat"
    ).get_credentials() == Credentials(
        api_key="super-secret-uat-api",  # pragma: allowlist secret
        security_key="super-secret-uat-sec",  # pragma: allowlist secret
    )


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


def test_cli_named_profile_without_study_key_does_not_inherit_top_level_active_study(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Study-scoped CLI commands with an active or --profile named profile do not inherit top-level active_study."""
    _clear_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.chdir(tmp_path)

    # Set top-level active_study in unprofiled mode
    res_use_top = runner.invoke(cli.app, ["studies", "use", "PROD-STUDY-01"])
    assert res_use_top.exit_code == 0, res_use_top.stderr
    assert load_config_registry().active_study == "PROD-STUDY-01"

    # Add a named profile without a study_key (not yet active)
    res_add = runner.invoke(
        cli.app,
        ["profile", "add", "uat", "--simulation-mode"],
    )
    assert res_add.exit_code == 0, res_add.stderr
    assert load_config_registry().active_study == "PROD-STUDY-01"

    # Explicit --profile uat must not inherit PROD-STUDY-01 and must fail with missing study key
    res_flag = runner.invoke(
        cli.app,
        ["--profile", "uat", "subjects", "list", "--format", "json"],
    )
    assert res_flag.exit_code != 0
    assert "study key" in res_flag.stderr.lower() or "study_key" in res_flag.stderr.lower()
    assert "PROD-STUDY-01" not in res_flag.stdout

    # Activate uat (still without study_key) -> implicit active profile must not inherit PROD-STUDY-01
    res_activate = runner.invoke(cli.app, ["profile", "use", "uat"])
    assert res_activate.exit_code == 0, res_activate.stderr
    assert load_config_registry().active_study == "PROD-STUDY-01"

    res_active = runner.invoke(cli.app, ["subjects", "list", "--format", "json"])
    assert res_active.exit_code != 0
    assert "study key" in res_active.stderr.lower() or "study_key" in res_active.stderr.lower()
    assert "PROD-STUDY-01" not in res_active.stdout

    # Higher-precedence explicit study key and IMEDNET_STUDY_KEY still succeed under active uat profile
    res_explicit = runner.invoke(cli.app, ["subjects", "list", "DEMO", "--format", "json"])
    assert res_explicit.exit_code == 0, res_explicit.stderr
    assert json.loads(res_explicit.stdout)["resource"] == "subjects"

    monkeypatch.setenv("IMEDNET_STUDY_KEY", "DEMO")
    res_env = runner.invoke(cli.app, ["subjects", "list", "--format", "json"])
    assert res_env.exit_code == 0, res_env.stderr
    assert json.loads(res_env.stdout)["resource"] == "subjects"


def test_global_profile_and_validate_standards_profile_do_not_collide() -> None:
    """imednet --profile uat workflows validate-standards --standards-profile drug parses both flags."""
    argv = [
        "--profile",
        "uat",
        "workflows",
        "validate-standards",
        "--standards-profile",
        "drug",
        "STUDY_001",
    ]
    parser = cli._build_scoped_parser(argv)
    parsed = parser.parse_args(argv)
    assert parsed.profile == "uat"
    assert parsed.standards_profile == "drug"
    assert parsed.study_key == "STUDY_001"


def test_validate_standards_accepts_global_profile_after_subcommand() -> None:
    """imednet workflows validate-standards --profile uat --standards-profile drug parses both flags."""
    argv = [
        "workflows",
        "validate-standards",
        "--profile",
        "uat",
        "--standards-profile",
        "drug",
        "STUDY_001",
    ]
    parser = cli._build_scoped_parser(argv)
    parsed = parser.parse_args(argv)
    assert parsed.profile == "uat"
    assert parsed.standards_profile == "drug"
    assert parsed.study_key == "STUDY_001"

    argv_default_standards = [
        "workflows",
        "validate-standards",
        "--profile",
        "uat",
        "STUDY_001",
    ]
    parser_default = cli._build_scoped_parser(argv_default_standards)
    parsed_default = parser_default.parse_args(argv_default_standards)
    assert parsed_default.profile == "uat"
    assert parsed_default.standards_profile == "general"
    assert parsed_default.study_key == "STUDY_001"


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


def test_cli_profile_and_store_beat_ambient_dotenv_without_env_leak(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """--profile, IMEDNET_PROFILE, and CredentialStore take precedence over ambient .env files."""
    from cryptography.fernet import Fernet

    from imednet.auth.credentials import Credentials
    from imednet.auth.stores import EncryptedFileCredentialStore
    from imednet.config import Config, load_config
    from imednet.profiles import ProfileConfig, upsert_profile

    _clear_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    vault_path = tmp_path / "cli_vault.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(vault_path))
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)

    upsert_profile(
        ProfileConfig(
            name="uat",
            base_url="https://edc.uat.imednetapi.com",
            study_key="UAT_STUDY",
            timeout=12.0,
        ),
        activate=False,
        path=cfg_path,
    )
    EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="uat").set_credentials(
        Credentials(
            api_key="uat-profile-api",  # pragma: allowlist secret
            security_key="uat-profile-sec",  # pragma: allowlist secret
        )
    )
    EncryptedFileCredentialStore(path=vault_path, key=fernet_key).set_credentials(
        Credentials(
            api_key="store-default-api",  # pragma: allowlist secret
            security_key="store-default-sec",  # pragma: allowlist secret
        )
    )

    # Create a production .env in a parent directory and run from a nested child directory
    (tmp_path / ".env").write_text(
        "\n".join(
            [
                "IMEDNET_API_KEY=prod-dotenv-api",
                "IMEDNET_SECURITY_KEY=prod-dotenv-sec",  # pragma: allowlist secret
                "IMEDNET_BASE_URL=https://edc.prod.imednetapi.com",
                "IMEDNET_STUDY_KEY=PROD_STUDY",
                "IMEDNET_TIMEOUT=99",
                "",
            ]
        ),
        encoding="utf-8",
    )
    nested_dir = tmp_path / "subdir"
    nested_dir.mkdir()
    monkeypatch.chdir(nested_dir)

    observed_configs: list[Config] = []

    class _RecordingSDK:
        def __init__(self, config: Config) -> None:
            observed_configs.append(config)
            self.config = config
            self.profile = config.profile
            self.studies = type("_Studies", (), {"list": lambda self: []})()

        def close(self) -> None:
            return None

    monkeypatch.setattr("imednet.cli.utils.context.ImednetSDK", _RecordingSDK)

    # 1. Explicit --profile uat ignores parent production .env
    res_flag = runner.invoke(cli.app, ["--profile", "uat", "studies", "list", "--format", "json"])
    assert res_flag.exit_code == 0, res_flag.stderr
    assert observed_configs[-1].profile == "uat"
    assert observed_configs[-1].api_key == "uat-profile-api"  # pragma: allowlist secret
    assert observed_configs[-1].security_key == "uat-profile-sec"  # pragma: allowlist secret
    assert observed_configs[-1].base_url == "https://edc.uat.imednetapi.com"
    assert observed_configs[-1].default_study_key == "UAT_STUDY"
    assert observed_configs[-1].timeout == 12.0

    # 2. Shell IMEDNET_PROFILE=uat + explicit shell IMEDNET_TIMEOUT=60
    monkeypatch.setenv(PROFILE_ENV, "uat")
    monkeypatch.setenv("IMEDNET_TIMEOUT", "60")
    res_env_profile = runner.invoke(cli.app, ["studies", "list", "--format", "json"])
    assert res_env_profile.exit_code == 0, res_env_profile.stderr
    assert observed_configs[-1].profile == "uat"
    assert observed_configs[-1].api_key == "uat-profile-api"  # pragma: allowlist secret
    assert observed_configs[-1].base_url == "https://edc.uat.imednetapi.com"
    assert observed_configs[-1].timeout == 60.0
    monkeypatch.delenv(PROFILE_ENV, raising=False)
    monkeypatch.delenv("IMEDNET_TIMEOUT", raising=False)

    # 3. Unprofiled CLI invocation with persistent CredentialStore beats ambient .env
    res_store = runner.invoke(cli.app, ["studies", "list", "--format", "json"])
    assert res_store.exit_code == 0, res_store.stderr
    assert observed_configs[-1].profile is None
    assert observed_configs[-1].api_key == "store-default-api"  # pragma: allowlist secret
    assert observed_configs[-1].security_key == "store-default-sec"  # pragma: allowlist secret

    # Zero .env keys leaked into os.environ after exit
    assert "IMEDNET_API_KEY" not in os.environ
    assert "IMEDNET_SECURITY_KEY" not in os.environ
    assert "IMEDNET_BASE_URL" not in os.environ
    assert "IMEDNET_STUDY_KEY" not in os.environ
    assert load_config(require_credentials=False).api_key is None


def test_cli_auth_status_reports_dotenv_distinct_from_env_profile_and_store(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """imednet auth status reports dotenv below environment, profile, and persistent stores."""
    from cryptography.fernet import Fernet

    from imednet.auth.credentials import Credentials
    from imednet.auth.stores import EncryptedFileCredentialStore
    from imednet.profiles import ProfileConfig, upsert_profile

    _clear_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    vault_path = tmp_path / "status_dotenv_vault.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "none")
    monkeypatch.chdir(tmp_path)

    (tmp_path / ".env").write_text(
        "IMEDNET_API_KEY=dotenv-api-secret\nIMEDNET_SECURITY_KEY=dotenv-sec-secret\n",  # pragma: allowlist secret
        encoding="utf-8",
    )

    # 1. Only .env configured -> active_source == "dotenv"
    res_dotenv = runner.invoke(cli.app, ["auth", "status", "--format", "json"])
    assert res_dotenv.exit_code == 0, res_dotenv.stderr
    dotenv_item = json.loads(res_dotenv.stdout)["items"][0]
    assert dotenv_item["active_source"] == "dotenv"
    assert dotenv_item["auth_mode"] == "api-key"
    assert dotenv_item["env_api_key_set"] is False
    assert dotenv_item["env_security_key_set"] is False
    assert "dotenv-api-secret" not in res_dotenv.stdout

    # 2. Named profile selected with no profile/store creds -> isolated from .env (active_source == "none")
    upsert_profile(
        ProfileConfig(name="uat", base_url="https://edc.uat.imednetapi.com"), path=cfg_path
    )
    res_isolated = runner.invoke(
        cli.app, ["--profile", "uat", "auth", "status", "--format", "json"]
    )
    assert res_isolated.exit_code == 0, res_isolated.stderr
    isolated_item = json.loads(res_isolated.stdout)["items"][0]
    assert isolated_item["profile"] == "uat"
    assert isolated_item["active_source"] == "none"

    # 3. Persistent vault configured -> active_source == "vault" (beats .env)
    EncryptedFileCredentialStore(path=vault_path, key=fernet_key).set_credentials(
        Credentials(
            api_key="vault-api-secret",  # pragma: allowlist secret
            security_key="vault-sec-secret",  # pragma: allowlist secret
        )
    )
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(vault_path))
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)
    res_vault = runner.invoke(cli.app, ["auth", "status", "--format", "json"])
    assert res_vault.exit_code == 0, res_vault.stderr
    vault_item = json.loads(res_vault.stdout)["items"][0]
    assert vault_item["active_source"] == "vault"
    assert vault_item["auth_mode"] == "api-key"

    # 4. Real shell env var beats vault and .env -> active_source == "environment"
    monkeypatch.setenv("IMEDNET_OIDC_TOKEN", "shell-oidc-secret")
    res_shell = runner.invoke(cli.app, ["auth", "status", "--format", "json"])
    assert res_shell.exit_code == 0, res_shell.stderr
    shell_item = json.loads(res_shell.stdout)["items"][0]
    assert shell_item["active_source"] == "environment"
    assert shell_item["auth_mode"] == "oidc"
    assert shell_item["env_oidc_token_set"] is True
    monkeypatch.delenv("IMEDNET_OIDC_TOKEN", raising=False)

    # 5. Legacy config.toml profile credentials beat vault and .env -> active_source == "profile"
    cfg_path.write_text(
        'active_profile = "legacy"\n\n[profiles.legacy]\n'
        'api_key = "legacy-api"\nsecurity_key = "legacy-sec"\n',  # pragma: allowlist secret
        encoding="utf-8",
    )
    with pytest.warns(DeprecationWarning, match="deprecated plaintext credentials"):
        res_profile = runner.invoke(cli.app, ["auth", "status", "--format", "json"])
    assert res_profile.exit_code == 0, res_profile.stderr
    profile_item = json.loads(res_profile.stdout)["items"][0]
    assert profile_item["active_source"] == "profile"
    assert profile_item["auth_mode"] == "api-key"

    assert "IMEDNET_API_KEY" not in os.environ
    assert "IMEDNET_SECURITY_KEY" not in os.environ


def test_cli_display_defaults_from_dotenv_respect_shell_and_flags(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """CLI preserves IMEDNET_CLI_OUTPUT_FORMAT, IMEDNET_HIGH_CONTRAST, and IMEDNET_NON_INTERACTIVE from .env."""
    _clear_env(monkeypatch)
    monkeypatch.delenv("IMEDNET_HIGH_CONTRAST", raising=False)
    monkeypatch.delenv("IMEDNET_NON_INTERACTIVE", raising=False)
    monkeypatch.setenv(CONFIG_FILE_ENV, str(tmp_path / "config.toml"))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "none")
    monkeypatch.chdir(tmp_path)

    (tmp_path / ".env").write_text(
        "\n".join(
            [
                "IMEDNET_CLI_OUTPUT_FORMAT=json",
                "IMEDNET_HIGH_CONTRAST=1",
                "IMEDNET_NON_INTERACTIVE=1",
                "IMEDNET_SIMULATION_MODE=true",
                "",
            ]
        ),
        encoding="utf-8",
    )

    observed_display: dict[str, str | None] = {}

    original_resolve = cli.auth.resolve_output_format

    def _capture_resolve(explicit: str | None) -> str:
        observed_display["high_contrast"] = os.environ.get("IMEDNET_HIGH_CONTRAST")
        observed_display["non_interactive"] = os.environ.get("IMEDNET_NON_INTERACTIVE")
        observed_display["output_format"] = os.environ.get("IMEDNET_CLI_OUTPUT_FORMAT")
        observed_display["sim_in_environ"] = os.environ.get("IMEDNET_SIMULATION_MODE")
        return original_resolve(explicit)

    monkeypatch.setattr("imednet.cli.auth.resolve_output_format", _capture_resolve)

    # Without flags or shell env, .env display defaults apply (and output is JSON)
    res_default = runner.invoke(cli.app, ["auth", "status"])
    assert res_default.exit_code == 0, res_default.stderr
    assert json.loads(res_default.stdout)["resource"] == "auth"
    assert observed_display == {
        "high_contrast": "1",
        "non_interactive": "1",
        "output_format": "json",
        "sim_in_environ": None,
    }

    # Zero leakage after exit
    assert "IMEDNET_CLI_OUTPUT_FORMAT" not in os.environ
    assert "IMEDNET_HIGH_CONTRAST" not in os.environ
    assert "IMEDNET_NON_INTERACTIVE" not in os.environ
    assert "IMEDNET_SIMULATION_MODE" not in os.environ


def test_profile_add_stdin_flags_and_backend_vault_path_overrides(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """profile add supports --*-stdin flags along with --backend and --vault-path overrides."""
    import io

    from cryptography.fernet import Fernet

    from imednet.auth.credentials import Credentials
    from imednet.auth.stores import EncryptedFileCredentialStore

    _clear_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    custom_vault = tmp_path / "custom_profile_vault.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    # Set env backend to 'none' to verify CLI --backend vault overrides it
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "none")
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)

    monkeypatch.setattr("sys.stdin", io.StringIO("profile-stdin-oidc-secret\n"))
    res_oidc = runner.invoke(
        cli.app,
        [
            "profile",
            "add",
            "uat",
            "--base-url",
            "https://edc.uat.imednetapi.com",
            "--oidc-token-stdin",
            "--backend",
            "vault",
            "--vault-path",
            str(custom_vault),
        ],
    )
    assert res_oidc.exit_code == 0, res_oidc.stderr
    assert res_oidc.stderr == ""
    assert "profile-stdin-oidc-secret" not in res_oidc.stdout
    assert "profile-stdin-oidc-secret" not in cfg_path.read_text(encoding="utf-8")
    assert EncryptedFileCredentialStore(
        path=custom_vault, key=fernet_key, profile="uat"
    ).get_credentials() == Credentials(
        oidc_token="profile-stdin-oidc-secret"  # pragma: allowlist secret
    )

    # --api-key-stdin with plaintext --security-key warns only for --security-key
    monkeypatch.setattr("sys.stdin", io.StringIO("profile-stdin-api-secret\r\n"))
    res_api = runner.invoke(
        cli.app,
        [
            "profile",
            "add",
            "prod",
            "--base-url",
            "https://edc.prod.imednetapi.com",
            "--api-key-stdin",
            "--security-key",
            "profile-flag-sec-secret",
            "--backend",
            "vault",
            "--vault-path",
            str(custom_vault),
        ],
    )
    assert res_api.exit_code == 0, res_api.stderr
    assert "--security-key" in res_api.stderr
    assert "--api-key " not in res_api.stderr
    assert "profile-stdin-api-secret" not in res_api.stderr
    assert "profile-flag-sec-secret" not in res_api.stderr
    assert EncryptedFileCredentialStore(
        path=custom_vault, key=fernet_key, profile="prod"
    ).get_credentials() == Credentials(
        api_key="profile-stdin-api-secret",  # pragma: allowlist secret
        security_key="profile-flag-sec-secret",  # pragma: allowlist secret
    )


def test_profile_add_plaintext_warnings_conflicts_empty_stdin_and_redaction(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """profile add warns on plaintext flags, rejects invalid stdin combinations, and redacts errors."""
    import io

    from cryptography.fernet import Fernet

    from imednet.auth.credentials import Credentials
    from imednet.auth.stores import EncryptedFileCredentialStore
    from imednet.errors.validation import ConfigurationError

    _clear_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    vault_path = tmp_path / "warn_profile.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(vault_path))
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)

    res_warn = runner.invoke(
        cli.app,
        [
            "profile",
            "add",
            "warned",
            "--oidc-token",
            "plaintext-profile-oidc",
        ],
    )
    assert res_warn.exit_code == 0, res_warn.stderr
    assert "Warning:" in res_warn.stderr
    assert "--oidc-token" in res_warn.stderr
    assert "--oidc-token-stdin" in res_warn.stderr
    assert "plaintext-profile-oidc" not in res_warn.stderr

    # Conflicting flag + stdin pair
    for flag_name, stdin_flag in (
        ("--api-key", "--api-key-stdin"),
        ("--security-key", "--security-key-stdin"),
        ("--oidc-token", "--oidc-token-stdin"),
    ):
        monkeypatch.setattr("sys.stdin", io.StringIO("stdin-val\n"))
        res_conflict = runner.invoke(
            cli.app,
            ["profile", "add", "bad", flag_name, "flag-val", stdin_flag],
        )
        assert res_conflict.exit_code == 1
        assert f"Cannot combine {flag_name} with {stdin_flag}" in res_conflict.stderr

    # Multiple stdin flags
    res_multi = runner.invoke(
        cli.app,
        ["profile", "add", "bad", "--api-key-stdin", "--security-key-stdin"],
    )
    assert res_multi.exit_code == 1
    assert "Cannot combine multiple stdin secret flags" in res_multi.stderr

    # Empty stdin
    monkeypatch.setattr("sys.stdin", io.StringIO("   \n"))
    res_empty = runner.invoke(
        cli.app,
        ["profile", "add", "bad", "--oidc-token-stdin"],
    )
    assert res_empty.exit_code == 1
    assert "--oidc-token-stdin" in res_empty.stderr

    # Stdin secret is redacted if credential storage raises ConfigurationError
    leaked_stdin_secret = "super-secret-profile-stdin-777"  # pragma: allowlist secret

    def _boom_set(self: EncryptedFileCredentialStore, creds: Credentials) -> None:
        raise ConfigurationError(f"cannot persist {creds.oidc_token}")

    monkeypatch.setattr(EncryptedFileCredentialStore, "set_credentials", _boom_set)
    monkeypatch.setattr("sys.stdin", io.StringIO(f"{leaked_stdin_secret}\n"))
    res_redact = runner.invoke(
        cli.app,
        ["profile", "add", "redact-me", "--oidc-token-stdin"],
    )
    assert res_redact.exit_code == 1
    assert leaked_stdin_secret not in res_redact.stderr
    assert "********" in res_redact.stderr


def test_profile_add_does_not_auto_read_ambient_credential_env_vars(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Non-secret profile add updates never read ambient IMEDNET_* credential env vars."""
    from cryptography.fernet import Fernet

    from imednet.auth.stores import EncryptedFileCredentialStore

    _clear_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    vault_path = tmp_path / "ambient_check.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("IMEDNET_API_KEY", "ambient-api-secret")
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "ambient-sec-secret")
    monkeypatch.setenv("IMEDNET_OIDC_TOKEN", "ambient-oidc-secret")

    # 1. Succeeds even when credential backend is 'none'
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "none")
    res_none = runner.invoke(
        cli.app,
        ["profile", "add", "uat", "--base-url", "https://edc.uat.imednetapi.com"],
    )
    assert res_none.exit_code == 0, res_none.stderr
    assert res_none.stderr == ""

    # 2. Does not store ambient env secrets when updating metadata with an unlocked vault configured
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(vault_path))
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)
    res_update = runner.invoke(
        cli.app,
        ["profile", "add", "uat", "--timeout", "30"],
    )
    assert res_update.exit_code == 0, res_update.stderr
    assert res_update.stderr == ""
    assert not vault_path.exists()
    assert (
        EncryptedFileCredentialStore(
            path=vault_path, key=fernet_key, profile="uat"
        ).get_credentials()
        is None
    )


def test_profile_use_and_add_sync_session_state_and_isolate_cli_study_resolution(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """profile use/add --use sync SessionStateStore and CLI study fallback isolates empty profiles."""
    import argparse

    from imednet.cli.utils.args import add_study_key_args, resolve_study_key
    from imednet.cli.utils.profiles import SESSION_FILE_ENV, SessionState, SessionStateStore
    from imednet.config import dotenv_fallback_context

    _clear_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    session_path = tmp_path / "session.json"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv(SESSION_FILE_ENV, str(session_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.chdir(tmp_path)

    # Seed local .env and stale UAT session state
    (tmp_path / ".env").write_text("IMEDNET_STUDY_KEY=DEV-DOTENV-STUDY\n", encoding="utf-8")
    store = SessionStateStore(session_path)
    store.record_active_study("uat", "UAT-STUDY-99")

    # Add uat (with study) and prod (without study)
    res_uat = runner.invoke(
        cli.app,
        ["profile", "add", "uat", "--simulation-mode", "--study-key", "UAT-STUDY-99"],
    )
    assert res_uat.exit_code == 0, res_uat.stderr

    res_prod = runner.invoke(
        cli.app,
        ["profile", "add", "prod", "--simulation-mode", "--use"],
    )
    assert res_prod.exit_code == 0, res_prod.stderr
    assert store.load().active_profile == "prod"

    # Explicit profile key required when allow_active_fallback=False
    stale_state = SessionState(active_profile="uat", study_by_profile={"uat": "UAT-STUDY-99"})
    assert stale_state.study_for(None, allow_active_fallback=False) is None
    assert stale_state.study_for("prod", allow_active_fallback=False) is None
    assert stale_state.study_for("uat", allow_active_fallback=False) == "UAT-STUDY-99"

    # Switch back to uat then to prod via `profile use` -> syncs SessionStateStore
    res_use_uat = runner.invoke(cli.app, ["profile", "use", "uat"])
    assert res_use_uat.exit_code == 0, res_use_uat.stderr
    assert store.load().active_profile == "uat"

    # Simulate stale session pointing to uat, then switch to prod with `profile use`
    res_use_prod = runner.invoke(cli.app, ["profile", "use", "prod"])
    assert res_use_prod.exit_code == 0, res_use_prod.stderr
    assert store.load().active_profile == "prod"

    # Even if session.json still had active_profile="uat" (e.g. read-only FS), CLI ignores it and .env
    store.record_active_study("uat", "UAT-STUDY-99")
    parser = argparse.ArgumentParser()
    add_study_key_args(parser)
    parser.add_argument("--profile", dest="profile", default=None)

    with dotenv_fallback_context({"IMEDNET_STUDY_KEY": "DEV-DOTENV-STUDY"}):
        # 1. Active profile in config.toml ("prod") ignores stale UAT session and .env
        assert resolve_study_key(parser, parser.parse_args([]), required=False) is None
        # 2. Explicit --profile prod ignores stale UAT session and .env
        assert (
            resolve_study_key(parser, parser.parse_args(["--profile", "prod"]), required=False)
            is None
        )
        # 3. IMEDNET_PROFILE=prod ignores stale UAT session and .env
        monkeypatch.setenv(PROFILE_ENV, "prod")
        assert resolve_study_key(parser, parser.parse_args([]), required=False) is None
        monkeypatch.delenv(PROFILE_ENV, raising=False)

    # Read-only SessionStateStore write error during `profile use` is handled gracefully
    def _raise_readonly(self: SessionStateStore, _profile_name: str) -> SessionState:
        raise PermissionError("read-only session file")

    monkeypatch.setattr(SessionStateStore, "record_active_profile", _raise_readonly)
    res_readonly = runner.invoke(cli.app, ["profile", "use", "prod"])
    assert res_readonly.exit_code == 0, res_readonly.stderr
    assert load_config_registry().active_profile == "prod"


def test_profile_add_auth_mode_env_file_and_custom_env_flags_validate_preserve_and_clear(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """profile add persists, validates, preserves when omitted, and clears with '' auth/env flags."""
    _clear_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    env_file = tmp_path / "uat.env"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "none")

    # 1. Create profile with all 5 new flags
    res_add = runner.invoke(
        cli.app,
        [
            "profile",
            "add",
            "uat",
            "--base-url",
            "https://edc.uat.imednetapi.com",
            "--auth-mode",
            "api_key",
            "--env-file",
            str(env_file),
            "--api-key-env",
            "UAT_API_KEY",
            "--security-key-env",
            "UAT_SEC_KEY",
            "--oidc-token-env",
            "UAT_OIDC_TOKEN",
        ],
    )
    assert res_add.exit_code == 0, res_add.stderr
    prof = load_config_registry().get("uat")
    assert prof is not None
    assert prof.auth_mode == "api-key"
    assert prof.env_file == str(env_file)
    assert prof.api_key_env == "UAT_API_KEY"  # pragma: allowlist secret
    assert prof.security_key_env == "UAT_SEC_KEY"  # pragma: allowlist secret
    assert prof.oidc_token_env == "UAT_OIDC_TOKEN"  # pragma: allowlist secret

    # 2. Updating another field preserves omitted auth_mode, env_file, and *_env fields
    res_update = runner.invoke(
        cli.app,
        ["profile", "add", "uat", "--study-key", "STUDY1"],
    )
    assert res_update.exit_code == 0, res_update.stderr
    prof_preserved = load_config_registry().get("uat")
    assert prof_preserved is not None
    assert prof_preserved.study_key == "STUDY1"
    assert prof_preserved.auth_mode == "api-key"
    assert prof_preserved.env_file == str(env_file)
    assert prof_preserved.api_key_env == "UAT_API_KEY"  # pragma: allowlist secret
    assert prof_preserved.security_key_env == "UAT_SEC_KEY"  # pragma: allowlist secret
    assert prof_preserved.oidc_token_env == "UAT_OIDC_TOKEN"  # pragma: allowlist secret

    # 3. Validation rejects invalid auth_mode and invalid *_env names
    res_bad_mode = runner.invoke(
        cli.app,
        ["profile", "add", "uat", "--auth-mode", "basic-auth"],
    )
    assert res_bad_mode.exit_code == 1
    assert "Invalid profile auth_mode" in res_bad_mode.stderr

    for bad_flag, bad_val in (
        ("--api-key-env", "123_INVALID"),
        ("--security-key-env", "BAD=VALUE"),
        ("--oidc-token-env", "has space"),
    ):
        res_bad_env = runner.invoke(cli.app, ["profile", "add", "uat", bad_flag, bad_val])
        assert res_bad_env.exit_code == 1
        assert "valid environment variable name" in res_bad_env.stderr

    # 4. Passing empty string clears each field
    res_clear = runner.invoke(
        cli.app,
        [
            "profile",
            "add",
            "uat",
            "--auth-mode",
            "",
            "--env-file",
            "",
            "--api-key-env",
            "",
            "--security-key-env",
            "",
            "--oidc-token-env",
            "",
        ],
    )
    assert res_clear.exit_code == 0, res_clear.stderr
    prof_cleared = load_config_registry().get("uat")
    assert prof_cleared is not None
    assert prof_cleared.auth_mode is None
    assert prof_cleared.env_file is None
    assert prof_cleared.api_key_env is None
    assert prof_cleared.security_key_env is None
    assert prof_cleared.oidc_token_env is None


def test_get_sdk_resolves_profile_env_file_and_registers_cli_redaction(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """CLI get_sdk() loads profile env_file/custom *_env and registers secrets for CLI redaction."""
    from imednet.cli.decorators import redact_cli_secrets
    from imednet.cli.utils.context import get_sdk
    from imednet.profiles import ProfileConfig, upsert_profile

    _clear_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "none")

    secret_api = "cli-envfile-api-secret-xyz"  # pragma: allowlist secret
    secret_sec = "cli-envfile-sec-secret-xyz"  # pragma: allowlist secret
    env_file = tmp_path / "cli_uat.env"
    env_file.write_text(
        f"CLI_UAT_API={secret_api}\nCLI_UAT_SEC={secret_sec}\nIMEDNET_BASE_URL=https://edc.uat.imednetapi.com\n",
        encoding="utf-8",
    )

    upsert_profile(
        ProfileConfig(
            name="cli-uat",
            env_file=str(env_file),
            api_key_env="CLI_UAT_API",  # pragma: allowlist secret
            security_key_env="CLI_UAT_SEC",  # pragma: allowlist secret
            auth_mode="api-key",
        ),
        activate=True,
        path=cfg_path,
    )

    sdk = get_sdk()
    try:
        assert sdk.config.profile == "cli-uat"
        assert sdk.config.api_key == secret_api
        assert sdk.config.security_key == secret_sec
        assert sdk.config.base_url == "https://edc.uat.imednetapi.com"
        assert "CLI_UAT_API" not in os.environ

        redacted = redact_cli_secrets(f"Request failed with {secret_api} and {secret_sec}")
        assert secret_api not in redacted
        assert secret_sec not in redacted
        assert "********" in redacted
    finally:
        sdk.close()


def test_with_sdk_and_cli_execution_guard_do_not_leak_active_profile_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Active profile secrets set inside with_sdk or cli_execution_guard do not leak after exit."""
    from imednet.cli._redaction import set_active_profile_secrets
    from imednet.cli.decorators import cli_execution_guard, redact_cli_secrets, with_sdk

    _clear_env(monkeypatch)
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "none")
    monkeypatch.setenv("IMEDNET_API_KEY", "key")
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "sec-val-123")

    @with_sdk
    def _dummy_cmd(sdk: object) -> str:
        assert sdk is not None
        return redact_cli_secrets("active keys: 1")

    # During command execution, the active API key is redacted.
    during_out = _dummy_cmd()
    assert "active keys: 1" not in during_out

    # After @with_sdk exits and env var is removed, 'key' must NOT remain in active secrets.
    monkeypatch.delenv("IMEDNET_API_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_SECURITY_KEY", raising=False)
    assert redact_cli_secrets("active keys: 1") == "active keys: 1"

    # Similarly, cli_execution_guard restores active profile secrets on exit.
    with cli_execution_guard():
        set_active_profile_secrets("transient-secret-token")
        assert "transient-secret-token" not in redact_cli_secrets("transient-secret-token")

    assert redact_cli_secrets("transient-secret-token") == "transient-secret-token"


def _clear_credential_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    for key in (
        "IMEDNET_CREDENTIAL_BACKEND",
        "IMEDNET_VAULT_PATH",
        "IMEDNET_VAULT_KEY",
        "IMEDNET_VAULT_PASSPHRASE",
        "IMEDNET_NON_INTERACTIVE",
    ):
        monkeypatch.delenv(key, raising=False)


def test_profile_remove_purges_vault_credentials_preserving_other_profiles_and_default(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """profile remove purges only the target profile's vault slot and preserves other slots."""
    from cryptography.fernet import Fernet

    from imednet.auth.credentials import Credentials
    from imednet.auth.stores import EncryptedFileCredentialStore
    from imednet.profiles import ProfileConfig, upsert_profile

    _clear_credential_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    vault_path = tmp_path / "multi_vault.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "none")

    upsert_profile(ProfileConfig(name="prod", base_url="https://prod.example"), path=cfg_path)
    upsert_profile(ProfileConfig(name="uat", base_url="https://uat.example"), path=cfg_path)
    upsert_profile(ProfileConfig(name="empty", base_url="https://empty.example"), path=cfg_path)

    default_creds = Credentials(
        api_key="def-api-key",  # pragma: allowlist secret
        security_key="def-sec-key",  # pragma: allowlist secret
    )
    prod_creds = Credentials(oidc_token="prod-oidc-token")  # pragma: allowlist secret
    uat_creds = Credentials(
        api_key="uat-api-key",  # pragma: allowlist secret
        security_key="uat-sec-key",  # pragma: allowlist secret
    )
    EncryptedFileCredentialStore(path=vault_path, key=fernet_key).set_credentials(default_creds)
    EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="prod").set_credentials(
        prod_creds
    )
    EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="uat").set_credentials(
        uat_creds
    )

    # Remove 'prod' using explicit --backend, --vault-path, --vault-key flags
    res_prod = runner.invoke(
        cli.app,
        [
            "profile",
            "remove",
            "prod",
            "--backend",
            "vault",
            "--vault-path",
            str(vault_path),
            f"--vault-key={fernet_key}",  # A random key can start with "-"
        ],
    )
    assert res_prod.exit_code == 0, res_prod.stderr
    assert "Removed profile 'prod'" in res_prod.stdout
    assert "vault backend" in res_prod.stdout
    assert fernet_key not in res_prod.stdout
    assert fernet_key not in res_prod.stderr
    assert load_config_registry(cfg_path).get("prod") is None
    assert (
        EncryptedFileCredentialStore(
            path=vault_path, key=fernet_key, profile="prod"
        ).get_credentials()
        is None
    )
    assert (
        EncryptedFileCredentialStore(path=vault_path, key=fernet_key).get_credentials()
        == default_creds
    )
    assert (
        EncryptedFileCredentialStore(
            path=vault_path, key=fernet_key, profile="uat"
        ).get_credentials()
        == uat_creds
    )

    # Removing a profile with no entry in the vault succeeds cleanly
    res_empty = runner.invoke(
        cli.app,
        [
            "profile",
            "remove",
            "empty",
            "--backend",
            "vault",
            "--vault-path",
            str(vault_path),
            f"--vault-key={fernet_key}",  # A random key can start with "-"
        ],
    )
    assert res_empty.exit_code == 0, res_empty.stderr
    assert load_config_registry(cfg_path).get("empty") is None
    assert (
        EncryptedFileCredentialStore(
            path=vault_path, key=fernet_key, profile="uat"
        ).get_credentials()
        == uat_creds
    )


def test_profile_remove_purges_keyring_credentials_and_ignores_missing_entry(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """profile remove deletes profile:<name> in OS keyring, preserves others, and ignores missing entries."""
    import types

    from imednet.auth.credentials import Credentials
    from imednet.auth.stores import DEFAULT_KEYRING_ACCOUNT, DEFAULT_KEYRING_SERVICE
    from imednet.profiles import ProfileConfig, upsert_profile

    _clear_credential_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "keyring")

    class PasswordDeleteError(Exception):
        pass

    stored: dict[tuple[str, str], str] = {
        (
            DEFAULT_KEYRING_SERVICE,
            DEFAULT_KEYRING_ACCOUNT,
        ): '{"api_key":"def","security_key":"sec"}',
        (DEFAULT_KEYRING_SERVICE, "profile:prod"): '{"oidc_token":"prod-kr-token"}',
        (DEFAULT_KEYRING_SERVICE, "profile:uat"): '{"oidc_token":"uat-kr-token"}',
    }

    class _FakeKeyringBackend:
        priority = 10

    fake_keyring = types.ModuleType("keyring")
    fake_keyring.get_keyring = lambda: _FakeKeyringBackend()  # type: ignore[attr-defined]
    fake_keyring.get_password = lambda svc, acct: stored.get((svc, acct))  # type: ignore[attr-defined]

    def _delete_password(svc: str, acct: str) -> None:
        if (svc, acct) not in stored:
            raise PasswordDeleteError("not found")
        del stored[(svc, acct)]

    fake_keyring.delete_password = _delete_password  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "keyring", fake_keyring)
    monkeypatch.setattr("imednet.auth.stores._has_module_spec", lambda name: name == "keyring")

    upsert_profile(ProfileConfig(name="prod", base_url="https://prod.example"), path=cfg_path)
    upsert_profile(ProfileConfig(name="uat", base_url="https://uat.example"), path=cfg_path)
    upsert_profile(ProfileConfig(name="orphan", base_url="https://orphan.example"), path=cfg_path)

    res_prod = runner.invoke(cli.app, ["profile", "remove", "prod"])
    assert res_prod.exit_code == 0, res_prod.stderr
    assert "Removed profile 'prod'" in res_prod.stdout
    assert "keyring backend" in res_prod.stdout
    assert load_config_registry(cfg_path).get("prod") is None
    assert (DEFAULT_KEYRING_SERVICE, "profile:prod") not in stored
    assert (DEFAULT_KEYRING_SERVICE, "profile:uat") in stored
    assert (DEFAULT_KEYRING_SERVICE, DEFAULT_KEYRING_ACCOUNT) in stored

    # Missing keyring entry for 'orphan' is ignored cleanly
    res_orphan = runner.invoke(cli.app, ["profile", "remove", "orphan"])
    assert res_orphan.exit_code == 0, res_orphan.stderr
    assert load_config_registry(cfg_path).get("orphan") is None
    assert (DEFAULT_KEYRING_SERVICE, "profile:uat") in stored
    assert (
        Credentials(oidc_token="uat-kr-token").oidc_token == "uat-kr-token"
    )  # pragma: allowlist secret


def test_profile_remove_without_store_or_vault_file_succeeds(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """profile remove succeeds cleanly when no persistent store is configured or vault file is absent."""
    from imednet.profiles import ProfileConfig, upsert_profile

    _clear_credential_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "none")

    upsert_profile(ProfileConfig(name="nostore", base_url="https://ns.example"), path=cfg_path)
    res_none = runner.invoke(cli.app, ["profile", "remove", "nostore"])
    assert res_none.exit_code == 0, res_none.stderr
    assert "Removed profile 'nostore'" in res_none.stdout
    assert "no persistent credential store configured" in res_none.stdout
    assert load_config_registry(cfg_path).get("nostore") is None

    # Vault backend explicitly requested, but vault file does not exist on disk
    missing_vault = tmp_path / "does_not_exist.enc"
    upsert_profile(ProfileConfig(name="novault", base_url="https://nv.example"), path=cfg_path)
    res_novault = runner.invoke(
        cli.app,
        [
            "profile",
            "remove",
            "novault",
            "--backend",
            "vault",
            "--vault-path",
            str(missing_vault),
        ],
    )
    assert res_novault.exit_code == 0, res_novault.stderr
    assert "Removed profile 'novault'" in res_novault.stdout
    assert "no stored credentials found in vault backend" in res_novault.stdout
    assert load_config_registry(cfg_path).get("novault") is None


def test_profile_remove_keep_credentials_skips_store_and_preserves_locked_vault(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """profile remove --keep-credentials removes only config.toml and leaves locked vault credentials intact."""
    from cryptography.fernet import Fernet

    from imednet.auth.credentials import Credentials
    from imednet.auth.stores import EncryptedFileCredentialStore
    from imednet.profiles import ProfileConfig, upsert_profile

    _clear_credential_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    vault_path = tmp_path / "keep_vault.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(vault_path))
    monkeypatch.setenv("IMEDNET_NON_INTERACTIVE", "1")

    upsert_profile(ProfileConfig(name="prod", base_url="https://prod.example"), path=cfg_path)
    prod_creds = Credentials(oidc_token="keep-prod-oidc")  # pragma: allowlist secret
    EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="prod").set_credentials(
        prod_creds
    )

    # Even without unlock material in non-interactive mode, --keep-credentials succeeds
    res = runner.invoke(cli.app, ["profile", "remove", "prod", "--keep-credentials"])
    assert res.exit_code == 0, res.stderr
    assert "Removed profile 'prod'" in res.stdout
    assert "kept intact" in res.stdout
    assert load_config_registry(cfg_path).get("prod") is None
    assert (
        EncryptedFileCredentialStore(
            path=vault_path, key=fernet_key, profile="prod"
        ).get_credentials()
        == prod_creds
    )


def test_profile_remove_locked_vault_non_interactive_and_wrong_key_preserve_config(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Locked vault or decryption error in non-interactive mode fails cleanly and leaves config.toml unchanged."""
    from cryptography.fernet import Fernet

    from imednet.auth.credentials import Credentials
    from imednet.auth.stores import EncryptedFileCredentialStore
    from imednet.profiles import ProfileConfig, upsert_profile

    _clear_credential_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    vault_path = tmp_path / "locked_vault.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    wrong_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(vault_path))
    monkeypatch.setenv("IMEDNET_NON_INTERACTIVE", "1")

    upsert_profile(
        ProfileConfig(name="prod", base_url="https://prod.example"),
        activate=True,
        path=cfg_path,
    )
    prod_creds = Credentials(oidc_token="locked-prod-oidc")  # pragma: allowlist secret
    EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="prod").set_credentials(
        prod_creds
    )
    original_toml = cfg_path.read_text(encoding="utf-8")

    # 1. Non-interactive locked vault fails before touching config.toml
    res_locked = runner.invoke(cli.app, ["profile", "remove", "prod"])
    assert res_locked.exit_code == 1
    assert "--vault-key-stdin" in res_locked.stderr
    assert "--vault-passphrase-stdin" in res_locked.stderr
    assert "IMEDNET_VAULT_KEY" in res_locked.stderr
    assert "IMEDNET_VAULT_PASSPHRASE" in res_locked.stderr
    assert "--vault-key/" not in res_locked.stderr
    assert "--keep-credentials" in res_locked.stderr
    assert cfg_path.read_text(encoding="utf-8") == original_toml
    assert load_config_registry(cfg_path).get("prod") is not None
    assert (
        EncryptedFileCredentialStore(
            path=vault_path, key=fernet_key, profile="prod"
        ).get_credentials()
        == prod_creds
    )

    # 2. Wrong --vault-key fails decryption and leaves config.toml unchanged without leaking key
    res_wrong = runner.invoke(
        cli.app,
        [
            "profile",
            "remove",
            "prod",
            f"--vault-key={wrong_key}",  # A random key can start with "-"
        ],
    )
    assert res_wrong.exit_code == 1
    assert wrong_key not in res_wrong.stderr
    assert wrong_key not in res_wrong.stdout
    assert cfg_path.read_text(encoding="utf-8") == original_toml
    assert load_config_registry(cfg_path).get("prod") is not None

    # 3. Secret redaction when store.clear raises an error containing the CLI secret flag
    leaked_pass = "super-secret-remove-pass-999"  # pragma: allowlist secret

    def _boom_clear(self: EncryptedFileCredentialStore) -> None:
        raise RuntimeError(f"decrypt failed using {self._passphrase}")

    monkeypatch.setattr(EncryptedFileCredentialStore, "clear", _boom_clear)
    res_boom = runner.invoke(
        cli.app,
        ["profile", "remove", "prod", "--vault-passphrase", leaked_pass],
    )
    assert res_boom.exit_code == 1
    assert leaked_pass not in res_boom.stderr
    assert "********" in res_boom.stderr
    assert cfg_path.read_text(encoding="utf-8") == original_toml


def test_profile_remove_locked_vault_interactive_prompt_and_secret_redaction(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Interactive TTY profile remove prompts once for passphrase, clears target slot, and redacts on error."""
    from imednet.auth.credentials import Credentials
    from imednet.auth.stores import EncryptedFileCredentialStore
    from imednet.profiles import ProfileConfig, upsert_profile

    _clear_credential_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    vault_path = tmp_path / "tty_remove_vault.enc"
    vault_pass = "tty-profile-remove-passphrase"  # pragma: allowlist secret
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(vault_path))

    upsert_profile(ProfileConfig(name="prod", base_url="https://prod.example"), path=cfg_path)
    upsert_profile(ProfileConfig(name="uat", base_url="https://uat.example"), path=cfg_path)

    prod_creds = Credentials(oidc_token="tty-prod-oidc")  # pragma: allowlist secret
    uat_creds = Credentials(oidc_token="tty-uat-oidc")  # pragma: allowlist secret
    EncryptedFileCredentialStore(
        path=vault_path, passphrase=vault_pass, profile="prod"
    ).set_credentials(prod_creds)
    EncryptedFileCredentialStore(
        path=vault_path, passphrase=vault_pass, profile="uat"
    ).set_credentials(uat_creds)

    prompt_calls: list[str] = []

    def _fake_getpass(prompt: str) -> str:
        prompt_calls.append(prompt)
        return vault_pass

    monkeypatch.setattr("imednet.cli.auth.supports_interactive_stdin", lambda: True)
    monkeypatch.setattr("imednet.cli.auth.getpass.getpass", _fake_getpass)

    res = runner.invoke(cli.app, ["profile", "remove", "prod"])
    assert res.exit_code == 0, res.stderr
    assert len(prompt_calls) == 1
    assert vault_pass not in res.stdout
    assert vault_pass not in res.stderr
    assert "Removed profile 'prod'" in res.stdout
    assert "vault backend" in res.stdout
    assert load_config_registry(cfg_path).get("prod") is None
    assert (
        EncryptedFileCredentialStore(
            path=vault_path, passphrase=vault_pass, profile="prod"
        ).get_credentials()
        is None
    )
    assert (
        EncryptedFileCredentialStore(
            path=vault_path, passphrase=vault_pass, profile="uat"
        ).get_credentials()
        == uat_creds
    )

    # Empty passphrase aborts without removing 'uat' from config.toml
    monkeypatch.setattr("imednet.cli.auth.getpass.getpass", lambda _prompt: "")
    res_empty = runner.invoke(cli.app, ["profile", "remove", "uat"])
    assert res_empty.exit_code == 1
    assert "cannot be empty" in res_empty.stderr
    assert load_config_registry(cfg_path).get("uat") is not None


def test_profile_remove_nonexistent_profile_does_not_touch_credential_store(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """profile remove validates profile existence in config.toml before touching any credential store."""
    from cryptography.fernet import Fernet

    from imednet.auth.credentials import Credentials
    from imednet.auth.stores import EncryptedFileCredentialStore

    _clear_credential_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    vault_path = tmp_path / "orphan_vault.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(vault_path))
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)

    ghost_creds = Credentials(oidc_token="ghost-oidc-token")  # pragma: allowlist secret
    EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="ghost").set_credentials(
        ghost_creds
    )

    res = runner.invoke(cli.app, ["profile", "remove", "ghost"])
    assert res.exit_code == 1
    assert "is not defined" in res.stderr
    # Store entry was NOT touched because 'ghost' did not exist in config.toml
    assert (
        EncryptedFileCredentialStore(
            path=vault_path, key=fernet_key, profile="ghost"
        ).get_credentials()
        == ghost_creds
    )


def test_profile_remove_reused_name_does_not_inherit_stale_credentials(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Re-adding a profile with a previously removed name does not inherit stale credentials on load_config."""
    from cryptography.fernet import Fernet

    from imednet.config import load_config
    from imednet.errors.validation import ConfigurationError

    _clear_credential_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    vault_path = tmp_path / "reuse_vault.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(vault_path))
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)

    res_add = runner.invoke(
        cli.app,
        [
            "profile",
            "add",
            "prod",
            "--base-url",
            "https://old.prod.example",
            "--api-key",
            "old-prod-api-key",
            "--security-key",
            "old-prod-sec-key",
        ],
    )
    assert res_add.exit_code == 0, res_add.stderr

    before = load_config(profile="prod")
    assert before.api_key == "old-prod-api-key"  # pragma: allowlist secret
    assert before.security_key == "old-prod-sec-key"  # pragma: allowlist secret

    res_rm = runner.invoke(cli.app, ["profile", "remove", "prod"])
    assert res_rm.exit_code == 0, res_rm.stderr

    res_readd = runner.invoke(
        cli.app,
        [
            "profile",
            "add",
            "prod",
            "--base-url",
            "https://new.prod.example",
        ],
    )
    assert res_readd.exit_code == 0, res_readd.stderr

    with pytest.raises(ConfigurationError):
        load_config(profile="prod")


def test_profile_add_environment_flag_preserve_clear_and_validation(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """profile add supports --environment, preserves it on update, clears via --clear-environment, and rejects invalid tiers."""
    _clear_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))

    # 1. Invalid --environment fails cleanly before writing config.toml
    res_bad = runner.invoke(
        cli.app,
        [
            "profile",
            "add",
            "prod-custom",
            "--base-url",
            "https://test-gateway.internal",
            "--environment",
            "production-eu",
        ],
    )
    assert res_bad.exit_code == 1
    for tier in ("PROD", "UAT", "STAGING", "SIM"):
        assert tier in res_bad.stderr
    assert not cfg_path.exists()

    # 2. Valid alias normalizes to canonical uppercase in config.toml
    res_add = runner.invoke(
        cli.app,
        [
            "profile",
            "add",
            "prod-custom",
            "--base-url",
            "https://test-gateway.internal",
            "--environment",
            "production",
        ],
    )
    assert res_add.exit_code == 0, res_add.stderr
    assert load_config_registry(cfg_path).profiles["prod-custom"].environment == "PROD"
    assert 'environment = "PROD"' in cfg_path.read_text(encoding="utf-8")

    # 3. Subsequent update omitting --environment preserves the existing tier
    res_update = runner.invoke(
        cli.app,
        ["profile", "add", "prod-custom", "--timeout", "30"],
    )
    assert res_update.exit_code == 0, res_update.stderr
    preserved = load_config_registry(cfg_path).profiles["prod-custom"]
    assert preserved.environment == "PROD"
    assert preserved.timeout == 30.0

    # 4. Updating --environment with another alias updates canonical tier
    res_change = runner.invoke(
        cli.app,
        ["profile", "add", "prod-custom", "--environment", "val"],
    )
    assert res_change.exit_code == 0, res_change.stderr
    assert load_config_registry(cfg_path).profiles["prod-custom"].environment == "UAT"

    # 5. Combining --environment and --clear-environment is rejected cleanly
    res_conflict = runner.invoke(
        cli.app,
        [
            "profile",
            "add",
            "prod-custom",
            "--environment",
            "PROD",
            "--clear-environment",
        ],
    )
    assert res_conflict.exit_code == 1
    assert "--clear-environment" in res_conflict.stderr
    assert load_config_registry(cfg_path).profiles["prod-custom"].environment == "UAT"

    # 6. --clear-environment removes explicit tier and omits `environment` from config.toml
    res_clear = runner.invoke(
        cli.app,
        ["profile", "add", "prod-custom", "--clear-environment"],
    )
    assert res_clear.exit_code == 0, res_clear.stderr
    assert load_config_registry(cfg_path).profiles["prod-custom"].environment is None
    assert "environment =" not in cfg_path.read_text(encoding="utf-8")


def test_profile_list_and_show_display_explicit_and_inferred_environment_with_redaction(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """profile list (table/CSV/JSON) and profile show display effective tier and source while masking secrets."""
    import csv
    import io

    _clear_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))

    # Create explicit PROD (with misleading test hostname), inferred UAT, and inferred SIM profiles
    assert (
        runner.invoke(
            cli.app,
            [
                "profile",
                "add",
                "prod-custom",
                "--base-url",
                "https://test-gateway.internal",
                "--environment",
                "PROD",
                "--use",
            ],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            cli.app,
            [
                "profile",
                "add",
                "uat-auto",
                "--base-url",
                "https://edc.uat.imednetapi.com",
            ],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            cli.app,
            [
                "profile",
                "add",
                "sim-auto",
                "--simulation-mode",
            ],
        ).exit_code
        == 0
    )

    # 1. profile list --format table
    res_table = runner.invoke(cli.app, ["profile", "list", "--format", "table"])
    assert res_table.exit_code == 0, res_table.stderr
    assert "Environment" in res_table.stdout
    assert "UAT (inferred)" in res_table.stdout
    assert "SIM (inferred)" in res_table.stdout
    assert "PROD (inferred)" not in res_table.stdout
    assert "PROD" in res_table.stdout

    # 2. profile list --format csv
    res_csv = runner.invoke(cli.app, ["profile", "list", "--format", "csv"])
    assert res_csv.exit_code == 0, res_csv.stderr
    csv_rows = list(csv.DictReader(io.StringIO(res_csv.stdout)))
    by_name_csv = {row["name"]: row for row in csv_rows}
    assert by_name_csv["prod-custom"]["environment"] == "PROD"
    assert by_name_csv["uat-auto"]["environment"] == "UAT (inferred)"
    assert by_name_csv["sim-auto"]["environment"] == "SIM (inferred)"

    # 3. profile list --format json
    res_json = runner.invoke(cli.app, ["profile", "list", "--format", "json"])
    assert res_json.exit_code == 0, res_json.stderr
    by_name_json = {row["name"]: row for row in json.loads(res_json.stdout)["items"]}
    assert by_name_json["prod-custom"]["environment"] == "PROD"
    assert by_name_json["prod-custom"]["environment_source"] == "explicit"
    assert by_name_json["uat-auto"]["environment"] == "UAT"
    assert by_name_json["uat-auto"]["environment_source"] == "inferred"
    assert by_name_json["sim-auto"]["environment"] == "SIM"
    assert by_name_json["sim-auto"]["environment_source"] == "inferred"

    # 4. profile show (explicit profile, JSON and table)
    res_show_explicit_json = runner.invoke(
        cli.app, ["profile", "show", "prod-custom", "--format", "json"]
    )
    assert res_show_explicit_json.exit_code == 0, res_show_explicit_json.stderr
    shown_explicit = json.loads(res_show_explicit_json.stdout)
    assert shown_explicit["environment"] == "PROD"
    assert shown_explicit["environment_source"] == "explicit"

    res_show_explicit_table = runner.invoke(
        cli.app, ["profile", "show", "prod-custom", "--format", "table"]
    )
    assert res_show_explicit_table.exit_code == 0, res_show_explicit_table.stderr
    assert "environment" in res_show_explicit_table.stdout
    assert "PROD" in res_show_explicit_table.stdout
    assert "explicit" in res_show_explicit_table.stdout

    # 5. profile show (inferred profile with legacy plaintext credentials -> effective tier shown, secrets masked)
    cfg_path.write_text(
        cfg_path.read_text(encoding="utf-8")
        + '\n[profiles.legacy-secret]\nbase_url = "https://edc.staging.imednetapi.com"\n'
        + 'api_key = "legacy-raw-api-secret"\nsecurity_key = "legacy-raw-sec-secret"\n',  # pragma: allowlist secret
        encoding="utf-8",
    )
    with pytest.warns(DeprecationWarning, match="deprecated plaintext credentials"):
        res_show_inferred_json = runner.invoke(
            cli.app, ["profile", "show", "legacy-secret", "--format", "json"]
        )
    assert res_show_inferred_json.exit_code == 0, res_show_inferred_json.stderr
    shown_inferred = json.loads(res_show_inferred_json.stdout)
    assert shown_inferred["environment"] == "STAGING"
    assert shown_inferred["environment_source"] == "inferred"
    assert shown_inferred["api_key"] == "********"  # pragma: allowlist secret
    assert shown_inferred["security_key"] == "********"  # pragma: allowlist secret
    assert "legacy-raw-api-secret" not in res_show_inferred_json.stdout
    assert "legacy-raw-sec-secret" not in res_show_inferred_json.stdout

    with pytest.warns(DeprecationWarning, match="deprecated plaintext credentials"):
        res_show_inferred_table = runner.invoke(
            cli.app, ["profile", "show", "legacy-secret", "--format", "table"]
        )
    assert res_show_inferred_table.exit_code == 0, res_show_inferred_table.stderr
    assert "STAGING" in res_show_inferred_table.stdout
    assert "inferred" in res_show_inferred_table.stdout
    assert "********" in res_show_inferred_table.stdout
    assert "legacy-raw-api-secret" not in res_show_inferred_table.stdout
    assert "legacy-raw-sec-secret" not in res_show_inferred_table.stdout


def test_profile_show_and_list_surface_unlocked_vault_credentials_without_leaking_secrets(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """profile show and list display credential_backend, credential_state, credential_source, and auth_mode across table, CSV, and JSON."""
    import csv
    import io

    from cryptography.fernet import Fernet

    from imednet.auth.credentials import Credentials
    from imednet.auth.stores import EncryptedFileCredentialStore

    _clear_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    vault_path = tmp_path / "profile_status_vault.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(vault_path))
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)

    api_secret = "vault-show-uat-api-secret"  # pragma: allowlist secret
    sec_secret = "vault-show-uat-sec-secret"  # pragma: allowlist secret
    oidc_secret = "vault-show-prod-oidc-secret"  # pragma: allowlist secret

    assert (
        runner.invoke(
            cli.app,
            [
                "profile",
                "add",
                "uat",
                "--base-url",
                "https://edc.uat.imednetapi.com",
                "--use",
            ],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            cli.app,
            [
                "profile",
                "add",
                "prod",
                "--base-url",
                "https://edc.prod.imednetapi.com",
            ],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            cli.app,
            [
                "profile",
                "add",
                "empty-prof",
                "--base-url",
                "https://edc.staging.imednetapi.com",
            ],
        ).exit_code
        == 0
    )

    EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="uat").set_credentials(
        Credentials(api_key=api_secret, security_key=sec_secret)
    )
    EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="prod").set_credentials(
        Credentials(oidc_token=oidc_secret)
    )

    # ProfileConfig.to_redacted_dict() remains free of store I/O
    uat_cfg = load_config_registry(cfg_path).get("uat")
    assert uat_cfg is not None
    raw_redacted = uat_cfg.to_redacted_dict(active=True)
    assert "credential_backend" not in raw_redacted
    assert "credential_state" not in raw_redacted
    assert "credential_source" not in raw_redacted

    # 1. profile show JSON for api-key profile
    res_show_uat_json = runner.invoke(cli.app, ["profile", "show", "uat", "--format", "json"])
    assert res_show_uat_json.exit_code == 0, res_show_uat_json.stderr
    shown_uat = json.loads(res_show_uat_json.stdout)
    assert shown_uat["credential_backend"] == "vault"
    assert shown_uat["credential_state"] == "configured"
    assert shown_uat["credential_source"] == "vault"
    assert shown_uat["auth_mode"] == "api-key"
    assert shown_uat["environment"] == "UAT"
    assert shown_uat["environment_source"] == "inferred"
    assert api_secret not in res_show_uat_json.stdout
    assert sec_secret not in res_show_uat_json.stdout

    # 2. profile show table for api-key profile
    res_show_uat_table = runner.invoke(cli.app, ["profile", "show", "uat", "--format", "table"])
    assert res_show_uat_table.exit_code == 0, res_show_uat_table.stderr
    assert "credential_backend" in res_show_uat_table.stdout
    assert "credential_state" in res_show_uat_table.stdout
    assert "credential_source" in res_show_uat_table.stdout
    assert "configured" in res_show_uat_table.stdout
    assert "api-key" in res_show_uat_table.stdout
    assert api_secret not in res_show_uat_table.stdout
    assert sec_secret not in res_show_uat_table.stdout

    # 3. profile show JSON for oidc profile
    res_show_prod_json = runner.invoke(cli.app, ["profile", "show", "prod", "--format", "json"])
    assert res_show_prod_json.exit_code == 0, res_show_prod_json.stderr
    shown_prod = json.loads(res_show_prod_json.stdout)
    assert shown_prod["credential_backend"] == "vault"
    assert shown_prod["credential_state"] == "configured"
    assert shown_prod["credential_source"] == "vault"
    assert shown_prod["auth_mode"] == "oidc"
    assert oidc_secret not in res_show_prod_json.stdout

    # 4. profile list JSON
    res_list_json = runner.invoke(cli.app, ["profile", "list", "--format", "json"])
    assert res_list_json.exit_code == 0, res_list_json.stderr
    by_name = {row["name"]: row for row in json.loads(res_list_json.stdout)["items"]}
    assert by_name["uat"]["credential_backend"] == "vault"
    assert by_name["uat"]["credential_state"] == "configured"
    assert by_name["uat"]["credential_source"] == "vault"
    assert by_name["prod"]["credential_backend"] == "vault"
    assert by_name["prod"]["credential_state"] == "configured"
    assert by_name["prod"]["credential_source"] == "vault"
    assert by_name["empty-prof"]["credential_backend"] == "vault"
    assert by_name["empty-prof"]["credential_state"] == "empty"
    assert by_name["empty-prof"]["credential_source"] == "none"
    for secret in (api_secret, sec_secret, oidc_secret, fernet_key):
        assert secret not in res_list_json.stdout

    # 5. profile list CSV
    res_list_csv = runner.invoke(cli.app, ["profile", "list", "--format", "csv"])
    assert res_list_csv.exit_code == 0, res_list_csv.stderr
    csv_by_name = {row["name"]: row for row in csv.DictReader(io.StringIO(res_list_csv.stdout))}
    assert csv_by_name["uat"]["credential_backend"] == "vault"
    assert csv_by_name["uat"]["credential_state"] == "configured"
    assert csv_by_name["uat"]["credential_source"] == "vault"
    assert csv_by_name["empty-prof"]["credential_state"] == "empty"
    assert csv_by_name["empty-prof"]["credential_source"] == "none"
    for secret in (api_secret, sec_secret, oidc_secret, fernet_key):
        assert secret not in res_list_csv.stdout

    # 6. profile list table
    res_list_table = runner.invoke(cli.app, ["profile", "list", "--format", "table"])
    assert res_list_table.exit_code == 0, res_list_table.stderr
    assert "Credential Backend" in res_list_table.stdout
    assert "Credential State" in res_list_table.stdout
    assert "Credential Source" in res_list_table.stdout
    assert "configured" in res_list_table.stdout
    assert "empty" in res_list_table.stdout
    for secret in (api_secret, sec_secret, oidc_secret, fernet_key):
        assert secret not in res_list_table.stdout


def test_profile_show_and_list_locked_vault_disabled_backend_and_errors(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """profile show and list handle locked vaults without prompting, disabled backends, and per-profile errors."""
    import csv
    import io

    from cryptography.fernet import Fernet

    from imednet.auth.credentials import Credentials
    from imednet.auth.stores import EncryptedFileCredentialStore, KeyringCredentialStore

    _clear_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    vault_path = tmp_path / "locked_vault.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    wrong_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(vault_path))
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)

    locked_secret = "locked-vault-secret-token"  # pragma: allowlist secret
    assert (
        runner.invoke(
            cli.app,
            [
                "profile",
                "add",
                "uat",
                "--base-url",
                "https://edc.uat.imednetapi.com",
                "--use",
            ],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            cli.app,
            [
                "profile",
                "add",
                "prod",
                "--base-url",
                "https://edc.prod.imednetapi.com",
            ],
        ).exit_code
        == 0
    )
    EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="uat").set_credentials(
        Credentials(oidc_token=locked_secret)
    )

    # 1. Locked vault: remove unlock key, ensure getpass is never invoked
    monkeypatch.delenv("IMEDNET_VAULT_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_VAULT_PASSPHRASE", raising=False)

    def _forbid_prompt(_prompt: str = "") -> str:
        raise AssertionError("profile show/list must never prompt to unlock a vault")

    monkeypatch.setattr("getpass.getpass", _forbid_prompt)

    res_locked_show = runner.invoke(cli.app, ["profile", "show", "uat", "--format", "json"])
    assert res_locked_show.exit_code == 0, res_locked_show.stderr
    locked_show = json.loads(res_locked_show.stdout)
    assert locked_show["credential_backend"] == "vault"
    assert locked_show["credential_state"] == "locked"
    assert locked_show["credential_source"] == "none"
    assert locked_show["auth_mode"] is None
    assert locked_secret not in res_locked_show.stdout

    res_locked_list_json = runner.invoke(cli.app, ["profile", "list", "--format", "json"])
    assert res_locked_list_json.exit_code == 0, res_locked_list_json.stderr
    locked_rows = {row["name"]: row for row in json.loads(res_locked_list_json.stdout)["items"]}
    assert locked_rows["uat"]["credential_backend"] == "vault"
    assert locked_rows["uat"]["credential_state"] == "locked"
    assert locked_rows["uat"]["credential_source"] == "none"
    assert locked_secret not in res_locked_list_json.stdout

    res_locked_list_table = runner.invoke(cli.app, ["profile", "list", "--format", "table"])
    assert res_locked_list_table.exit_code == 0, res_locked_list_table.stderr
    assert "locked" in res_locked_list_table.stdout

    res_locked_list_csv = runner.invoke(cli.app, ["profile", "list", "--format", "csv"])
    assert res_locked_list_csv.exit_code == 0, res_locked_list_csv.stderr
    locked_csv = {
        row["name"]: row for row in csv.DictReader(io.StringIO(res_locked_list_csv.stdout))
    }
    assert locked_csv["uat"]["credential_state"] == "locked"

    # 2. Disabled backend -> unconfigured
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "none")
    res_disabled_show = runner.invoke(cli.app, ["profile", "show", "uat", "--format", "json"])
    assert res_disabled_show.exit_code == 0, res_disabled_show.stderr
    disabled_show = json.loads(res_disabled_show.stdout)
    assert disabled_show["credential_backend"] == "none"
    assert disabled_show["credential_state"] == "unconfigured"
    assert disabled_show["credential_source"] == "none"

    res_disabled_list = runner.invoke(cli.app, ["profile", "list", "--format", "json"])
    assert res_disabled_list.exit_code == 0, res_disabled_list.stderr
    disabled_rows = {row["name"]: row for row in json.loads(res_disabled_list.stdout)["items"]}
    assert disabled_rows["uat"]["credential_backend"] == "none"
    assert disabled_rows["uat"]["credential_state"] == "unconfigured"
    assert disabled_rows["uat"]["credential_source"] == "none"

    # 3. Vault read error (wrong key) -> credential_state == "error", command succeeds
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VAULT_KEY", wrong_key)
    res_wrong_key_show = runner.invoke(cli.app, ["profile", "show", "uat", "--format", "json"])
    assert res_wrong_key_show.exit_code == 0, res_wrong_key_show.stderr
    wrong_key_show = json.loads(res_wrong_key_show.stdout)
    assert wrong_key_show["credential_backend"] == "vault"
    assert wrong_key_show["credential_state"] == "error"
    assert wrong_key_show["credential_source"] == "none"

    # 4. ConfigurationError from invalid backend -> credential_state == "error" per profile
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "invalid-backend")
    res_bad_backend_list = runner.invoke(cli.app, ["profile", "list", "--format", "json"])
    assert res_bad_backend_list.exit_code == 0, res_bad_backend_list.stderr
    bad_rows = {row["name"]: row for row in json.loads(res_bad_backend_list.stdout)["items"]}
    assert bad_rows["uat"]["credential_backend"] == "none"
    assert bad_rows["uat"]["credential_state"] == "error"
    assert bad_rows["uat"]["credential_source"] == "none"
    assert bad_rows["prod"]["credential_state"] == "error"

    # 5. Per-profile keyring read error isolates failing profile without failing healthy profile
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "keyring")
    monkeypatch.setattr(KeyringCredentialStore, "is_available", classmethod(lambda cls, **kw: True))

    def _per_profile_keyring_read(self: KeyringCredentialStore) -> Credentials | None:
        if self.profile == "prod":
            raise RuntimeError("keyring entry unreadable")
        return Credentials(
            api_key="kr-uat-api-secret",  # pragma: allowlist secret
            security_key="kr-uat-sec-secret",  # pragma: allowlist secret
        )

    monkeypatch.setattr(KeyringCredentialStore, "get_credentials", _per_profile_keyring_read)
    res_partial_err = runner.invoke(cli.app, ["profile", "list", "--format", "json"])
    assert res_partial_err.exit_code == 0, res_partial_err.stderr
    partial_rows = {row["name"]: row for row in json.loads(res_partial_err.stdout)["items"]}
    assert partial_rows["uat"]["credential_backend"] == "keyring"
    assert partial_rows["uat"]["credential_state"] == "configured"
    assert partial_rows["uat"]["credential_source"] == "keyring"
    assert partial_rows["prod"]["credential_backend"] == "keyring"
    assert partial_rows["prod"]["credential_state"] == "error"
    assert partial_rows["prod"]["credential_source"] == "none"
    assert "kr-uat-api-secret" not in res_partial_err.stdout
    assert "kr-uat-sec-secret" not in res_partial_err.stdout


def test_studies_and_profile_help_list_symmetric_status_and_clear(runner: Any) -> None:
    """studies --help and profile --help list symmetric status/clear subcommands."""
    res_studies = runner.invoke(cli.app, ["studies", "--help"])
    assert res_studies.exit_code == 0, res_studies.stderr
    for subcmd in ("list", "use", "status", "clear"):
        assert subcmd in res_studies.stdout

    res_profile = runner.invoke(cli.app, ["profile", "--help"])
    assert res_profile.exit_code == 0, res_profile.stderr
    for subcmd in ("list", "show", "add", "use", "clear", "remove"):
        assert subcmd in res_profile.stdout


def test_studies_status_and_clear_unprofiled_env_dotenv_session_and_missing_profile(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """imednet studies status/clear handle unprofiled, env, dotenv, session, none, and missing profile."""
    from imednet.cli.utils.profiles import SESSION_FILE_ENV, SessionStateStore

    _clear_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    session_path = tmp_path / "session.json"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv(SESSION_FILE_ENV, str(session_path))
    monkeypatch.chdir(tmp_path)

    # 1. Unconfigured -> source == "none"
    res_none = runner.invoke(cli.app, ["studies", "status", "--format", "json"])
    assert res_none.exit_code == 0, res_none.stderr
    payload_none = json.loads(res_none.stdout)
    assert payload_none == {
        "config_path": str(cfg_path),
        "profile": None,
        "source": "none",
        "study_key": None,
    }

    # Idempotent clear when no study is set
    res_clear_empty = runner.invoke(cli.app, ["studies", "clear"])
    assert res_clear_empty.exit_code == 0, res_clear_empty.stderr
    assert "No active study is set." in res_clear_empty.stdout

    # 2. Unprofiled `studies use DEMO-STUDY` -> source == "config" in table & JSON
    res_use = runner.invoke(cli.app, ["studies", "use", "DEMO-STUDY"])
    assert res_use.exit_code == 0, res_use.stderr

    res_status_json = runner.invoke(cli.app, ["studies", "status", "--format", "json"])
    assert res_status_json.exit_code == 0, res_status_json.stderr
    payload_cfg = json.loads(res_status_json.stdout)
    assert payload_cfg["study_key"] == "DEMO-STUDY"
    assert payload_cfg["source"] == "config"
    assert payload_cfg["profile"] is None
    assert payload_cfg["config_path"] == str(cfg_path)

    res_status_table = runner.invoke(cli.app, ["studies", "status"])
    assert res_status_table.exit_code == 0, res_status_table.stderr
    assert "DEMO-STUDY" in res_status_table.stdout
    assert "config" in res_status_table.stdout

    # 3. IMEDNET_STUDY_KEY env override -> source == "env"
    monkeypatch.setenv("IMEDNET_STUDY_KEY", "ENV-STUDY")
    res_env = runner.invoke(cli.app, ["studies", "status", "--format", "json"])
    assert res_env.exit_code == 0, res_env.stderr
    payload_env = json.loads(res_env.stdout)
    assert payload_env["study_key"] == "ENV-STUDY"
    assert payload_env["source"] == "env"
    monkeypatch.delenv("IMEDNET_STUDY_KEY", raising=False)

    # 4. Clear top-level active_study
    res_clear = runner.invoke(cli.app, ["studies", "clear"])
    assert res_clear.exit_code == 0, res_clear.stderr
    assert "DEMO-STUDY" in res_clear.stdout
    assert load_config_registry().active_study is None

    # 5. Session fallback -> source == "session"
    SessionStateStore(session_path).record_active_study("default", "SESSION-STUDY")
    res_session = runner.invoke(cli.app, ["studies", "status", "--format", "json"])
    assert res_session.exit_code == 0, res_session.stderr
    payload_session = json.loads(res_session.stdout)
    assert payload_session["study_key"] == "SESSION-STUDY"
    assert payload_session["source"] == "session"
    session_path.unlink()

    # 6. Dotenv fallback (unprofiled) -> source == "dotenv"
    (tmp_path / ".env").write_text("IMEDNET_STUDY_KEY=DOTENV-STUDY\n", encoding="utf-8")
    res_dotenv = runner.invoke(cli.app, ["studies", "status", "--format", "json"])
    assert res_dotenv.exit_code == 0, res_dotenv.stderr
    payload_dotenv = json.loads(res_dotenv.stdout)
    assert payload_dotenv["study_key"] == "DOTENV-STUDY"
    assert payload_dotenv["source"] == "dotenv"

    # 7. Missing explicit --profile -> exit code 1
    res_missing_status = runner.invoke(
        cli.app, ["studies", "status", "--profile", "nonexistent", "--format", "json"]
    )
    assert res_missing_status.exit_code == 1
    assert "not defined" in res_missing_status.stderr

    res_missing_clear = runner.invoke(cli.app, ["studies", "clear", "--profile", "nonexistent"])
    assert res_missing_clear.exit_code == 1
    assert "not defined" in res_missing_clear.stderr


def test_studies_status_clear_and_profile_clear_profiled_workflow(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Profiled studies status/clear and profile clear preserve profiles and vault credentials."""
    from cryptography.fernet import Fernet

    from imednet.auth.credentials import Credentials
    from imednet.auth.stores import EncryptedFileCredentialStore

    _clear_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    vault_path = tmp_path / "vault.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(vault_path))
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)
    monkeypatch.chdir(tmp_path)

    # Store vault credentials for uat to verify profile clear leaves them untouched
    store = EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="uat")
    store.set_credentials(
        Credentials(
            api_key="uat-keep-api",  # pragma: allowlist secret
            security_key="uat-keep-sec",  # pragma: allowlist secret
        )
    )

    # Add and activate profile uat with study_key UAT-1
    res_add = runner.invoke(
        cli.app,
        ["profile", "add", "uat", "--simulation-mode", "--study-key", "UAT-1", "--use"],
    )
    assert res_add.exit_code == 0, res_add.stderr

    # studies status reports UAT-1 with source "profile" for uat
    res_status = runner.invoke(cli.app, ["studies", "status", "--format", "json"])
    assert res_status.exit_code == 0, res_status.stderr
    payload = json.loads(res_status.stdout)
    assert payload == {
        "config_path": str(cfg_path),
        "profile": "uat",
        "source": "profile",
        "study_key": "UAT-1",
    }

    # studies clear removes only profiles.uat.study_key
    res_clear_study = runner.invoke(cli.app, ["studies", "clear"])
    assert res_clear_study.exit_code == 0, res_clear_study.stderr
    assert "UAT-1" in res_clear_study.stdout
    assert "uat" in res_clear_study.stdout
    reg_after_study = load_config_registry()
    assert reg_after_study.active_profile == "uat"
    assert reg_after_study.profiles["uat"].study_key is None
    assert reg_after_study.profiles["uat"].simulation_mode is True

    # Idempotent studies clear on active profile with no study_key
    res_clear_study_again = runner.invoke(cli.app, ["studies", "clear"])
    assert res_clear_study_again.exit_code == 0, res_clear_study_again.stderr
    assert "No active study is set for profile 'uat'." in res_clear_study_again.stdout

    # profile clear unsets active_profile while preserving [profiles.uat] and vault credentials
    res_clear_profile = runner.invoke(cli.app, ["profile", "clear"])
    assert res_clear_profile.exit_code == 0, res_clear_profile.stderr
    assert "uat" in res_clear_profile.stdout
    reg_after_prof = load_config_registry()
    assert reg_after_prof.active_profile is None
    assert "uat" in reg_after_prof.profiles
    stored_creds = store.get_credentials()
    assert stored_creds is not None
    assert stored_creds.api_key == "uat-keep-api"  # pragma: allowlist secret

    # Idempotent profile clear when no profile is active
    res_clear_profile_again = runner.invoke(cli.app, ["profile", "clear"])
    assert res_clear_profile_again.exit_code == 0, res_clear_profile_again.stderr
    assert "No active profile is set." in res_clear_profile_again.stdout


def test_studies_clear_syncs_session_state_profiled_unprofiled_and_session_only(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """studies clear removes session.json studies for profiled, unprofiled, and session-only cases."""
    from imednet.cli.utils.profiles import SESSION_FILE_ENV, SessionStateStore

    _clear_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    session_path = tmp_path / "session.json"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv(SESSION_FILE_ENV, str(session_path))
    monkeypatch.chdir(tmp_path)

    # Setup profiled uat with study in both config.toml and session.json, plus unrelated prod study
    res_add = runner.invoke(
        cli.app,
        ["profile", "add", "uat", "--simulation-mode", "--study-key", "UAT-1", "--use"],
    )
    assert res_add.exit_code == 0, res_add.stderr
    store = SessionStateStore(session_path)
    store.record_active_study("prod", "PROD-1")
    store.record_active_study("uat", "UAT-1")

    # 1. Profiled studies clear removes study from both config.toml and session.json
    res_clear = runner.invoke(cli.app, ["studies", "clear"])
    assert res_clear.exit_code == 0, res_clear.stderr
    assert "Cleared active study 'UAT-1' for profile 'uat'." in res_clear.stdout
    assert load_config_registry().profiles["uat"].study_key is None
    assert store.load().study_for("uat") is None
    assert store.load().study_for("prod") == "PROD-1"

    res_status = runner.invoke(cli.app, ["studies", "status", "--format", "json"])
    assert res_status.exit_code == 0, res_status.stderr
    assert json.loads(res_status.stdout)["study_key"] is None
    assert json.loads(res_status.stdout)["source"] == "none"

    # 2. Profiled studies clear when study exists only in session.json (e.g. set via TUI)
    store.record_active_study("uat", "TUI-UAT-ONLY")
    res_clear_session_only = runner.invoke(cli.app, ["studies", "clear"])
    assert res_clear_session_only.exit_code == 0, res_clear_session_only.stderr
    assert "Cleared active study 'TUI-UAT-ONLY' for profile 'uat'." in res_clear_session_only.stdout
    assert store.load().study_for("uat") is None
    assert store.load().study_for("prod") == "PROD-1"

    res_status_after = runner.invoke(cli.app, ["studies", "status", "--format", "json"])
    assert res_status_after.exit_code == 0, res_status_after.stderr
    assert json.loads(res_status_after.stdout)["study_key"] is None
    assert json.loads(res_status_after.stdout)["source"] == "none"

    # 3. Unprofiled studies clear when study exists only in session.json
    res_prof_clear = runner.invoke(cli.app, ["profile", "clear"])
    assert res_prof_clear.exit_code == 0, res_prof_clear.stderr
    store.record_active_study("default", "TUI-DEFAULT-ONLY")
    store.clear_active_profile()

    res_clear_default = runner.invoke(cli.app, ["studies", "clear"])
    assert res_clear_default.exit_code == 0, res_clear_default.stderr
    assert "Cleared active study 'TUI-DEFAULT-ONLY'." in res_clear_default.stdout
    assert store.load().study_for("default") is None
    assert store.load().study_for("prod") == "PROD-1"

    res_status_default = runner.invoke(cli.app, ["studies", "status", "--format", "json"])
    assert res_status_default.exit_code == 0, res_status_default.stderr
    assert json.loads(res_status_default.stdout)["study_key"] is None
    assert json.loads(res_status_default.stdout)["source"] == "none"


def test_profile_clear_and_remove_sync_session_state_and_preserve_other_profiles(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """profile clear and profile remove synchronize SessionStateStore without touching other profiles."""
    from imednet.cli.utils.profiles import SESSION_FILE_ENV, SessionStateStore

    _clear_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    session_path = tmp_path / "session.json"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv(SESSION_FILE_ENV, str(session_path))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "none")
    monkeypatch.chdir(tmp_path)

    for name in ("uat", "prod", "staging"):
        res = runner.invoke(cli.app, ["profile", "add", name, "--simulation-mode"])
        assert res.exit_code == 0, res.stderr

    assert runner.invoke(cli.app, ["profile", "use", "uat"]).exit_code == 0

    store = SessionStateStore(session_path)
    store.record_active_study("prod", "PROD-1")
    store.record_batches("prod", "PROD-1", ["B-PROD"])
    store.record_active_study("staging", "STAGING-1")
    store.record_batches("staging", "STAGING-1", ["B-STAGING"])
    store.record_active_study("uat", "UAT-1")
    store.record_batches("uat", "UAT-1", ["B-UAT"])

    # 1. profile clear clears active_profile in config.toml and session.json, preserving studies/batches
    res_clear = runner.invoke(cli.app, ["profile", "clear"])
    assert res_clear.exit_code == 0, res_clear.stderr
    assert load_config_registry().active_profile is None
    state_after_clear = store.load()
    assert state_after_clear.active_profile is None
    assert state_after_clear.study_by_profile == {
        "prod": "PROD-1",
        "staging": "STAGING-1",
        "uat": "UAT-1",
    }
    assert state_after_clear.batches_for("uat", "UAT-1") == ["B-UAT"]

    # Unprofiled studies status must not resurrect UAT-1 after profile clear
    res_status = runner.invoke(cli.app, ["studies", "status", "--format", "json"])
    assert res_status.exit_code == 0, res_status.stderr
    assert json.loads(res_status.stdout)["study_key"] is None
    assert json.loads(res_status.stdout)["source"] == "none"

    # 2. profile remove on active profile removes active_profile, study_by_profile, and batches_by_profile
    assert runner.invoke(cli.app, ["profile", "use", "uat"]).exit_code == 0
    assert store.load().active_profile == "uat"

    res_rm_uat = runner.invoke(cli.app, ["profile", "remove", "uat"])
    assert res_rm_uat.exit_code == 0, res_rm_uat.stderr
    state_after_rm_uat = store.load()
    assert state_after_rm_uat.active_profile is None
    assert "uat" not in state_after_rm_uat.study_by_profile
    assert "uat" not in state_after_rm_uat.batches_by_profile
    assert state_after_rm_uat.study_for("prod") == "PROD-1"
    assert state_after_rm_uat.batches_for("prod", "PROD-1") == ["B-PROD"]

    # 3. profile remove on inactive profile preserves active_profile
    assert runner.invoke(cli.app, ["profile", "use", "prod", "--confirm-prod"]).exit_code == 0
    res_rm_staging = runner.invoke(cli.app, ["profile", "remove", "staging"])
    assert res_rm_staging.exit_code == 0, res_rm_staging.stderr
    state_after_rm_staging = store.load()
    assert state_after_rm_staging.active_profile == "prod"
    assert "staging" not in state_after_rm_staging.study_by_profile
    assert "staging" not in state_after_rm_staging.batches_by_profile
    assert state_after_rm_staging.study_for("prod") == "PROD-1"
    assert state_after_rm_staging.batches_for("prod", "PROD-1") == ["B-PROD"]


def test_cli_clear_and_remove_tolerate_readonly_session_state_store(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Read-only SessionStateStore OSErrors never break studies clear, profile clear, or profile remove."""
    from imednet.cli.utils.profiles import SESSION_FILE_ENV, SessionStateStore

    _clear_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    session_path = tmp_path / "session.json"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv(SESSION_FILE_ENV, str(session_path))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "none")
    monkeypatch.chdir(tmp_path)

    res_add = runner.invoke(
        cli.app,
        ["profile", "add", "uat", "--simulation-mode", "--study-key", "UAT-1", "--use"],
    )
    assert res_add.exit_code == 0, res_add.stderr

    def _raise_study(self: SessionStateStore, _profile: str | None = None) -> str | None:
        raise PermissionError("read-only session file")

    def _raise_profile(self: SessionStateStore) -> str | None:
        raise PermissionError("read-only session file")

    def _raise_remove(self: SessionStateStore, _profile: str) -> bool:
        raise PermissionError("read-only session file")

    monkeypatch.setattr(SessionStateStore, "clear_active_study", _raise_study)
    monkeypatch.setattr(SessionStateStore, "clear_active_profile", _raise_profile)
    monkeypatch.setattr(SessionStateStore, "remove_profile", _raise_remove)

    res_clear_study = runner.invoke(cli.app, ["studies", "clear"])
    assert res_clear_study.exit_code == 0, res_clear_study.stderr
    assert load_config_registry().profiles["uat"].study_key is None

    res_clear_profile = runner.invoke(cli.app, ["profile", "clear"])
    assert res_clear_profile.exit_code == 0, res_clear_profile.stderr
    assert load_config_registry().active_profile is None

    res_remove = runner.invoke(cli.app, ["profile", "remove", "uat"])
    assert res_remove.exit_code == 0, res_remove.stderr
    assert load_config_registry().get("uat") is None


def test_profile_add_and_remove_help_document_stdin_and_deprecated_vault_flags(
    runner: Any,
) -> None:
    """profile add --help and profile remove --help document --vault-*-stdin and deprecations."""
    for subcmd in ("add", "remove"):
        res = runner.invoke(cli.app, ["profile", subcmd, "--help"])
        assert res.exit_code == 0
        assert "--vault-key-stdin" in res.stdout
        assert "--vault-passphrase-stdin" in res.stdout
        assert "Deprecated: Fernet key" in res.stdout
        assert "Deprecated: Passphrase" in res.stdout


def test_profile_remove_stdin_unlock_deprecation_warnings_conflicts_and_redaction(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """profile remove supports --vault-*-stdin, warns on plaintext flags, rejects conflicts, and redacts errors."""
    import io

    from cryptography.fernet import Fernet

    from imednet.auth.credentials import Credentials
    from imednet.auth.stores import EncryptedFileCredentialStore
    from imednet.profiles import ProfileConfig, upsert_profile

    _clear_credential_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_NON_INTERACTIVE", "1")

    fernet_key = Fernet.generate_key().decode("ascii")
    vault_pass = "profile-remove-stdin-pass-123"  # pragma: allowlist secret
    uat_creds = Credentials(oidc_token="rm-uat-oidc")  # pragma: allowlist secret
    prod_creds = Credentials(oidc_token="rm-prod-oidc")  # pragma: allowlist secret

    # 1. --vault-key-stdin unlocks and purges target profile with no stderr warning
    key_vault = tmp_path / "rm_key_stdin.enc"
    upsert_profile(ProfileConfig(name="uat", base_url="https://uat.example"), path=cfg_path)
    upsert_profile(ProfileConfig(name="prod", base_url="https://prod.example"), path=cfg_path)
    EncryptedFileCredentialStore(path=key_vault, key=fernet_key, profile="uat").set_credentials(
        uat_creds
    )
    EncryptedFileCredentialStore(path=key_vault, key=fernet_key, profile="prod").set_credentials(
        prod_creds
    )
    monkeypatch.setattr("sys.stdin", io.StringIO(f"{fernet_key}\n"))
    res_key_stdin = runner.invoke(
        cli.app,
        [
            "profile",
            "remove",
            "uat",
            "--vault-path",
            str(key_vault),
            "--vault-key-stdin",
        ],
    )
    assert res_key_stdin.exit_code == 0, res_key_stdin.stderr
    assert res_key_stdin.stderr == ""
    assert fernet_key not in res_key_stdin.stdout
    assert load_config_registry(cfg_path).get("uat") is None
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

    # 2. --vault-passphrase-stdin unlocks and purges target profile with no stderr warning
    pass_vault = tmp_path / "rm_pass_stdin.enc"
    upsert_profile(ProfileConfig(name="staging", base_url="https://staging.example"), path=cfg_path)
    EncryptedFileCredentialStore(
        path=pass_vault, passphrase=vault_pass, profile="staging"
    ).set_credentials(uat_creds)
    monkeypatch.setattr("sys.stdin", io.StringIO(f"{vault_pass}\r\n"))
    res_pass_stdin = runner.invoke(
        cli.app,
        [
            "profile",
            "remove",
            "staging",
            "--vault-path",
            str(pass_vault),
            "--vault-passphrase-stdin",
        ],
    )
    assert res_pass_stdin.exit_code == 0, res_pass_stdin.stderr
    assert res_pass_stdin.stderr == ""
    assert vault_pass not in res_pass_stdin.stdout
    assert load_config_registry(cfg_path).get("staging") is None

    # 3. Plaintext --vault-key emits deprecation warning without leaking secret
    res_warn_key = runner.invoke(
        cli.app,
        [
            "profile",
            "remove",
            "prod",
            "--vault-path",
            str(key_vault),
            f"--vault-key={fernet_key}",
        ],
    )
    assert res_warn_key.exit_code == 0, res_warn_key.stderr
    assert "Warning:" in res_warn_key.stderr
    assert "--vault-key" in res_warn_key.stderr
    assert "--vault-key-stdin" in res_warn_key.stderr
    assert fernet_key not in res_warn_key.stderr

    # 4. Conflicting flags, multiple stdin flags, and empty stdin fail and keep config.toml intact
    upsert_profile(ProfileConfig(name="keepme", base_url="https://keepme.example"), path=cfg_path)
    original_toml = cfg_path.read_text(encoding="utf-8")

    for flag_name, stdin_flag in (
        ("--vault-key", "--vault-key-stdin"),
        ("--vault-passphrase", "--vault-passphrase-stdin"),
    ):
        monkeypatch.setattr("sys.stdin", io.StringIO("stdin-val\n"))
        res_conflict = runner.invoke(
            cli.app,
            [
                "profile",
                "remove",
                "keepme",
                "--vault-path",
                str(pass_vault),
                flag_name,
                "flag-secret-val",
                stdin_flag,
            ],
        )
        assert res_conflict.exit_code == 1
        assert f"Cannot combine {flag_name} with {stdin_flag}" in res_conflict.stderr
        assert "flag-secret-val" not in res_conflict.stderr
        assert cfg_path.read_text(encoding="utf-8") == original_toml

    res_multi = runner.invoke(
        cli.app,
        [
            "profile",
            "remove",
            "keepme",
            "--vault-path",
            str(pass_vault),
            "--vault-key-stdin",
            "--vault-passphrase-stdin",
        ],
    )
    assert res_multi.exit_code == 1
    assert "Cannot combine multiple stdin secret flags" in res_multi.stderr

    for stdin_flag, payload in (("--vault-key-stdin", ""), ("--vault-passphrase-stdin", " \n")):
        monkeypatch.setattr("sys.stdin", io.StringIO(payload))
        res_empty = runner.invoke(
            cli.app,
            ["profile", "remove", "keepme", "--vault-path", str(pass_vault), stdin_flag],
        )
        assert res_empty.exit_code == 1
        assert stdin_flag in res_empty.stderr
        assert cfg_path.read_text(encoding="utf-8") == original_toml

    # 5. Stdin vault secret is redacted on store failure
    leaked_stdin_pass = "super-secret-rm-stdin-pass-999"  # pragma: allowlist secret
    EncryptedFileCredentialStore(
        path=pass_vault, passphrase=vault_pass, profile="keepme"
    ).set_credentials(uat_creds)

    def _boom_clear(self: EncryptedFileCredentialStore) -> None:
        raise RuntimeError(f"purge failed with {self._passphrase}")

    monkeypatch.setattr(EncryptedFileCredentialStore, "clear", _boom_clear)
    monkeypatch.setattr("sys.stdin", io.StringIO(f"{leaked_stdin_pass}\n"))
    res_redact = runner.invoke(
        cli.app,
        [
            "profile",
            "remove",
            "keepme",
            "--vault-path",
            str(pass_vault),
            "--vault-passphrase-stdin",
        ],
    )
    assert res_redact.exit_code == 1
    assert leaked_stdin_pass not in res_redact.stderr
    assert "********" in res_redact.stderr
    assert cfg_path.read_text(encoding="utf-8") == original_toml


def test_profile_add_vault_unlock_flags_stdin_warnings_conflicts_and_redaction(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """profile add supports --vault-*-stdin and deprecated plaintext vault flags with validation and redaction."""
    import io

    from cryptography.fernet import Fernet

    from imednet.auth.credentials import Credentials
    from imednet.auth.stores import EncryptedFileCredentialStore

    _clear_credential_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("IMEDNET_NON_INTERACTIVE", "1")

    fernet_key = Fernet.generate_key().decode("ascii")
    vault_pass = "profile-add-stdin-pass-456"  # pragma: allowlist secret

    # 1. --vault-key-stdin unlocks vault for profile add
    key_vault = tmp_path / "add_key_stdin.enc"
    monkeypatch.setattr("sys.stdin", io.StringIO(f"{fernet_key}\n"))
    res_vk_stdin = runner.invoke(
        cli.app,
        [
            "profile",
            "add",
            "uat",
            "--base-url",
            "https://uat.example",
            "--oidc-token",
            "add-vk-oidc-token",
            "--backend",
            "vault",
            "--vault-path",
            str(key_vault),
            "--vault-key-stdin",
        ],
    )
    assert res_vk_stdin.exit_code == 0, res_vk_stdin.stderr
    assert "--vault-key " not in res_vk_stdin.stderr
    assert fernet_key not in res_vk_stdin.stdout
    assert fernet_key not in res_vk_stdin.stderr
    assert EncryptedFileCredentialStore(
        path=key_vault, key=fernet_key, profile="uat"
    ).get_credentials() == Credentials(oidc_token="add-vk-oidc-token")  # pragma: allowlist secret

    # 2. --vault-passphrase-stdin unlocks vault for profile add
    pass_vault = tmp_path / "add_pass_stdin.enc"
    monkeypatch.setattr("sys.stdin", io.StringIO(f"{vault_pass}\r\n"))
    res_vp_stdin = runner.invoke(
        cli.app,
        [
            "profile",
            "add",
            "staging",
            "--base-url",
            "https://staging.example",
            "--oidc-token",
            "add-vp-oidc-token",
            "--backend",
            "vault",
            "--vault-path",
            str(pass_vault),
            "--vault-passphrase-stdin",
        ],
    )
    assert res_vp_stdin.exit_code == 0, res_vp_stdin.stderr
    assert "--vault-passphrase " not in res_vp_stdin.stderr
    assert vault_pass not in res_vp_stdin.stdout
    assert vault_pass not in res_vp_stdin.stderr
    assert EncryptedFileCredentialStore(
        path=pass_vault, passphrase=vault_pass, profile="staging"
    ).get_credentials() == Credentials(oidc_token="add-vp-oidc-token")  # pragma: allowlist secret

    # 3. Plaintext --vault-key and --vault-passphrase emit deprecation warnings
    res_warn_vk = runner.invoke(
        cli.app,
        [
            "profile",
            "add",
            "prod",
            "--base-url",
            "https://prod.example",
            "--oidc-token",
            "add-warn-oidc",
            "--backend",
            "vault",
            "--vault-path",
            str(key_vault),
            f"--vault-key={fernet_key}",
        ],
    )
    assert res_warn_vk.exit_code == 0, res_warn_vk.stderr
    assert "--vault-key" in res_warn_vk.stderr
    assert "--vault-key-stdin" in res_warn_vk.stderr
    assert fernet_key not in res_warn_vk.stderr

    # 4. Conflicting flag + stdin pairs and cross-category multiple stdin flags are rejected
    for flag_name, stdin_flag in (
        ("--vault-key", "--vault-key-stdin"),
        ("--vault-passphrase", "--vault-passphrase-stdin"),
    ):
        monkeypatch.setattr("sys.stdin", io.StringIO("stdin-val\n"))
        res_conflict = runner.invoke(
            cli.app,
            ["profile", "add", "bad", flag_name, "flag-val", stdin_flag],
        )
        assert res_conflict.exit_code == 1
        assert f"Cannot combine {flag_name} with {stdin_flag}" in res_conflict.stderr

    for stdin_pair in (
        ("--oidc-token-stdin", "--vault-key-stdin"),
        ("--api-key-stdin", "--vault-passphrase-stdin"),
        ("--vault-key-stdin", "--vault-passphrase-stdin"),
    ):
        res_multi = runner.invoke(cli.app, ["profile", "add", "bad", *stdin_pair])
        assert res_multi.exit_code == 1
        assert "Cannot combine multiple stdin secret flags" in res_multi.stderr

    # 5. Empty stdin for vault flags raises ConfigurationError
    for stdin_flag, payload in (("--vault-key-stdin", ""), ("--vault-passphrase-stdin", "   \n")):
        monkeypatch.setattr("sys.stdin", io.StringIO(payload))
        res_empty = runner.invoke(
            cli.app,
            [
                "profile",
                "add",
                "bad",
                "--backend",
                "vault",
                "--vault-path",
                str(pass_vault),
                stdin_flag,
            ],
        )
        assert res_empty.exit_code == 1
        assert stdin_flag in res_empty.stderr

    # 6. Stdin vault secret is redacted on store failure and profile is not saved
    leaked_stdin_vpass = "super-secret-add-stdin-vpass-999"  # pragma: allowlist secret

    def _boom_set(self: EncryptedFileCredentialStore, _creds: Credentials) -> None:
        raise RuntimeError(f"write failed using {self._passphrase}")

    monkeypatch.setattr(EncryptedFileCredentialStore, "set_credentials", _boom_set)
    monkeypatch.setattr("sys.stdin", io.StringIO(f"{leaked_stdin_vpass}\n"))
    res_redact = runner.invoke(
        cli.app,
        [
            "profile",
            "add",
            "never-saved",
            "--oidc-token",
            "add-redact-oidc",
            "--backend",
            "vault",
            "--vault-path",
            str(pass_vault),
            "--vault-passphrase-stdin",
        ],
    )
    assert res_redact.exit_code == 1
    assert leaked_stdin_vpass not in res_redact.stderr
    assert "********" in res_redact.stderr
    assert load_config_registry(cfg_path).get("never-saved") is None


def test_profile_add_interactive_tty_vault_prompt_new_vs_existing_and_non_interactive_error(
    runner: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """profile add prompts on TTY for locked vaults (confirm on new, once on existing) and fails with hardened guidance when non-interactive."""
    from imednet.auth.credentials import Credentials
    from imednet.auth.stores import EncryptedFileCredentialStore

    _clear_credential_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    vault_path = tmp_path / "tty_profile_add.enc"
    vault_pass = "tty-profile-add-pass-789"  # pragma: allowlist secret
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(vault_path))

    # 1. Non-interactive locked vault fails with hardened guidance and writes no config.toml
    monkeypatch.setenv("IMEDNET_NON_INTERACTIVE", "1")
    res_locked = runner.invoke(
        cli.app,
        [
            "profile",
            "add",
            "uat",
            "--base-url",
            "https://uat.example",
            "--oidc-token",
            "locked-add-oidc",
        ],
    )
    assert res_locked.exit_code == 1
    assert "--vault-key-stdin" in res_locked.stderr
    assert "--vault-passphrase-stdin" in res_locked.stderr
    assert "IMEDNET_VAULT_KEY" in res_locked.stderr
    assert "IMEDNET_VAULT_PASSPHRASE" in res_locked.stderr
    assert "locked-add-oidc" not in res_locked.stderr
    assert not cfg_path.exists()

    # 2. Interactive profile add WITHOUT credentials never prompts for vault passphrase
    monkeypatch.delenv("IMEDNET_NON_INTERACTIVE", raising=False)
    monkeypatch.setattr("imednet.cli.auth.supports_interactive_stdin", lambda: True)

    def _forbid_getpass(_prompt: str) -> str:
        raise AssertionError("getpass.getpass should not be called without credentials")

    monkeypatch.setattr("imednet.cli.auth.getpass.getpass", _forbid_getpass)
    res_no_creds = runner.invoke(
        cli.app,
        ["profile", "add", "meta-only", "--base-url", "https://meta.example"],
    )
    assert res_no_creds.exit_code == 0, res_no_creds.stderr
    assert not vault_path.exists()

    # 3. Interactive profile add creating a NEW vault prompts twice (with confirmation)
    new_prompts: list[str] = []
    new_answers = iter([vault_pass, vault_pass])

    def _new_getpass(prompt: str) -> str:
        new_prompts.append(prompt)
        return next(new_answers)

    monkeypatch.setattr("imednet.cli.auth.getpass.getpass", _new_getpass)
    res_new = runner.invoke(
        cli.app,
        [
            "profile",
            "add",
            "uat",
            "--base-url",
            "https://uat.example",
            "--oidc-token",
            "tty-uat-oidc-secret",
        ],
    )
    assert res_new.exit_code == 0, res_new.stderr
    assert len(new_prompts) == 2
    assert vault_pass not in res_new.stdout
    assert vault_pass not in res_new.stderr
    assert "tty-uat-oidc-secret" not in cfg_path.read_text(encoding="utf-8")
    assert EncryptedFileCredentialStore(
        path=vault_path, passphrase=vault_pass, profile="uat"
    ).get_credentials() == Credentials(oidc_token="tty-uat-oidc-secret")  # pragma: allowlist secret

    # 4. Interactive profile add updating an EXISTING vault prompts only once
    existing_prompts: list[str] = []

    def _existing_getpass(prompt: str) -> str:
        existing_prompts.append(prompt)
        return vault_pass

    monkeypatch.setattr("imednet.cli.auth.getpass.getpass", _existing_getpass)
    res_existing = runner.invoke(
        cli.app,
        [
            "profile",
            "add",
            "prod",
            "--base-url",
            "https://prod.example",
            "--api-key",
            "tty-prod-api-secret",
            "--security-key",
            "tty-prod-sec-secret",
        ],
    )
    assert res_existing.exit_code == 0, res_existing.stderr
    assert len(existing_prompts) == 1
    assert EncryptedFileCredentialStore(
        path=vault_path, passphrase=vault_pass, profile="uat"
    ).get_credentials() == Credentials(oidc_token="tty-uat-oidc-secret")  # pragma: allowlist secret
    assert EncryptedFileCredentialStore(
        path=vault_path, passphrase=vault_pass, profile="prod"
    ).get_credentials() == Credentials(
        api_key="tty-prod-api-secret",  # pragma: allowlist secret
        security_key="tty-prod-sec-secret",  # pragma: allowlist secret
    )
