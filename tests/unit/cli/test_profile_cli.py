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
    """profile add/list/show/use/remove manage config.toml cleanly and redact secrets."""
    _clear_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))

    # Add profile 'uat' with secrets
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

    # Add second profile 'prod'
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

    # List profiles in JSON
    res_list = runner.invoke(cli.app, ["profile", "list", "--format", "json"])
    assert res_list.exit_code == 0, res_list.stderr
    listed = json.loads(res_list.stdout)["items"]
    assert [row["name"] for row in listed] == ["prod", "uat"]
    uat_row = next(row for row in listed if row["name"] == "uat")
    assert uat_row["active"] == "*"
    assert uat_row["study_key"] == "DEMO"

    # Show profile 'uat' masks secrets in both JSON and table output
    res_show = runner.invoke(cli.app, ["profile", "show", "--format", "json"])
    assert res_show.exit_code == 0, res_show.stderr
    shown = json.loads(res_show.stdout)
    assert shown["name"] == "uat"
    assert shown["api_key"] == "********"  # pragma: allowlist secret
    assert shown["security_key"] == "********"  # pragma: allowlist secret
    assert "super-secret-uat-api" not in res_show.stdout
    assert "super-secret-uat-sec" not in res_show.stdout

    # Switch active profile to 'prod'
    res_use = runner.invoke(cli.app, ["profile", "use", "prod"])
    assert res_use.exit_code == 0, res_use.stderr
    assert load_config_registry().active_profile == "prod"

    # Show 'prod' masks oidc_token
    res_show_prod = runner.invoke(cli.app, ["profile", "show", "prod", "--format", "json"])
    assert res_show_prod.exit_code == 0, res_show_prod.stderr
    assert json.loads(res_show_prod.stdout)["oidc_token"] == "********"
    assert "super-secret-prod-oidc" not in res_show_prod.stdout

    # Remove 'prod' clears active_profile
    res_rm = runner.invoke(cli.app, ["profile", "remove", "prod"])
    assert res_rm.exit_code == 0, res_rm.stderr
    assert load_config_registry().active_profile is None
    assert load_config_registry().get("prod") is None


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
