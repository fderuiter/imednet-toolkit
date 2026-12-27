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
