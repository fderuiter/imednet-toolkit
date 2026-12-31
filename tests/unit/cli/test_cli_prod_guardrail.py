"""Unit tests for the CLI PROD confirmation guardrail across write commands and profile use."""

from __future__ import annotations

import importlib
import io
import json
import re
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

from imednet import ImednetSDK, cli
from imednet.core.client import Client
from imednet.core.context import reset_strict_mode_context, set_strict_mode_context
from imednet.profiles import (
    CONFIG_FILE_ENV,
    PROFILE_ENV,
    ProfileConfig,
    load_config_registry,
    upsert_profile,
)
from imednet.simulation import SimulationState, SimulationTransport


@dataclass
class _CliResult:
    exit_code: int
    stdout: str
    stderr: str


class _FakeTtyStdin(io.StringIO):
    """StringIO stream that reports ``isatty() == True`` for interactive prompt tests."""

    def isatty(self) -> bool:
        return True


_ENDPOINT_FIELD_PATTERN = re.compile(r"endpoint='([^']+)'")


def _extract_guardrail_endpoint(stderr: str) -> str:
    """Extract the sanitized ``endpoint='...'`` value reported on stderr by the PROD guardrail."""
    match = _ENDPOINT_FIELD_PATTERN.search(stderr)
    assert match is not None, f"Expected endpoint field in stderr, got: {stderr!r}"
    return match.group(1)


def _invoke_cli(capsys: pytest.CaptureFixture[str], args: list[str]) -> _CliResult:
    capsys.readouterr()
    exit_code = 0
    try:
        cli.app(args)
    except SystemExit as exc:
        exit_code = int(exc.code) if isinstance(exc.code, int) else (0 if exc.code is None else 1)
    captured = capsys.readouterr()
    return _CliResult(exit_code=exit_code, stdout=captured.out, stderr=captured.err)


@pytest.fixture(autouse=True)
def _clean_env_and_cli(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Isolate config.toml, session state, env vars, and CLI module per test."""
    token = set_strict_mode_context(False)
    for key in (
        "IMEDNET_API_KEY",
        "IMEDNET_SECURITY_KEY",
        "IMEDNET_OIDC_TOKEN",
        "IMEDNET_BASE_URL",
        "IMEDNET_STUDY_KEY",
        "IMEDNET_SIMULATION_MODE",
        "IMEDNET_NON_INTERACTIVE",
        "IMEDNET_CLI_OUTPUT_FORMAT",
        PROFILE_ENV,
        CONFIG_FILE_ENV,
        "IMEDNET_SESSION_FILE",
        "XDG_CONFIG_HOME",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(CONFIG_FILE_ENV, str(tmp_path / "config.toml"))
    monkeypatch.setenv("IMEDNET_SESSION_FILE", str(tmp_path / "session.json"))
    monkeypatch.setenv("IMEDNET_API_KEY", "test-prod-api-key")  # pragma: allowlist secret
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "test-prod-sec-key")  # pragma: allowlist secret
    importlib.reload(cli)
    try:
        yield
    finally:
        importlib.reload(cli)
        reset_strict_mode_context(token)


def _install_spy_sdk(
    monkeypatch: pytest.MonkeyPatch,
    *,
    base_url: str = "https://edc.prod.imednetapi.com",
    simulation_mode: bool = False,
) -> tuple[ImednetSDK, list[httpx.Request]]:
    """Patch ``get_sdk`` to return an SDK backed by a recording transport."""
    state = SimulationState()
    base_transport = SimulationTransport(state=state)
    requests: list[httpx.Request] = []

    class _SpyTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return base_transport.handle_request(request)

    def _build() -> ImednetSDK:
        return ImednetSDK(
            client=Client(
                api_key="test-prod-api-key",  # pragma: allowlist secret
                security_key="test-prod-sec-key",  # pragma: allowlist secret
                base_url=base_url,
                transport=_SpyTransport(),
                simulation_mode=simulation_mode,
            )
        )

    sdk = _build()
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", lambda **_kwargs: _build())
    return sdk, requests


def _write_command_args(kind: str, tmp_path: Path) -> list[str]:
    """Return baseline CLI arguments for each of the four write commands."""
    if kind == "records_create":
        return [
            "records",
            "create",
            "STUDY",
            "--form-key",
            "F_DM",
            "--subject-key",
            "SUB1",
            "-d",
            "V_AGE=42",
        ]
    if kind == "records_update":
        return [
            "records",
            "update",
            "STUDY",
            "--record-id",
            "101",
            "-d",
            "V_AGE=43",
        ]
    if kind == "records_import":
        json_file = tmp_path / "import_records.json"
        json_file.write_text(
            json.dumps([{"formKey": "F_DM", "subjectKey": "SUB1", "data": {"V_AGE": 44}}]),
            encoding="utf-8",
        )
        return ["records", "import", "STUDY", str(json_file)]
    if kind == "subjects_register":
        return [
            "subjects",
            "register",
            "STUDY",
            "--form-key",
            "F_DM",
            "--site-name",
            "SITE",
            "--subject-key",
            "SUB-NEW-1",
            "-d",
            "V_AGE=45",
        ]
    raise AssertionError(f"Unknown command kind: {kind}")


@pytest.mark.parametrize(
    "kind",
    ["records_create", "records_update", "records_import", "subjects_register"],
)
def test_prod_write_interactive_confirm_and_decline(
    kind: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Interactive TTY prompts on stderr for PROD writes; decline aborts with zero HTTP calls."""
    upsert_profile(
        ProfileConfig(name="prod-main", base_url="https://edc.prod.imednetapi.com"),
        activate=True,
    )
    _, requests = _install_spy_sdk(monkeypatch, base_url="https://edc.prod.imednetapi.com")
    base_args = _write_command_args(kind, tmp_path)

    # Decline ('n') -> exit 1, zero HTTP requests, clean stdout, warning + prompt on stderr
    monkeypatch.setattr("sys.stdin", _FakeTtyStdin("n\n"))
    res_decline = _invoke_cli(capsys, base_args)
    assert res_decline.exit_code == 1
    assert res_decline.stdout == ""
    assert "PROD" in res_decline.stderr
    assert "prod-main" in res_decline.stderr
    assert _extract_guardrail_endpoint(res_decline.stderr) == "https://edc.prod.imednetapi.com"
    assert "STUDY" in res_decline.stderr
    assert "Continue against PROD?" in res_decline.stderr
    assert "Aborted" in res_decline.stderr
    assert requests == []

    # Empty Enter (default N) -> exit 1, zero HTTP requests
    monkeypatch.setattr("sys.stdin", _FakeTtyStdin("\n"))
    res_empty = _invoke_cli(capsys, base_args)
    assert res_empty.exit_code == 1
    assert res_empty.stdout == ""
    assert requests == []

    # EOF -> exit 1, zero HTTP requests, never hangs
    monkeypatch.setattr("sys.stdin", _FakeTtyStdin(""))
    res_eof = _invoke_cli(capsys, base_args)
    assert res_eof.exit_code == 1
    assert res_eof.stdout == ""
    assert requests == []

    # Confirm ('y') -> executes HTTP write request, prompt stays on stderr
    monkeypatch.setattr("sys.stdin", _FakeTtyStdin("y\n"))
    res_confirm = _invoke_cli(capsys, base_args)
    assert res_confirm.exit_code == 0, res_confirm.stderr
    assert "Continue against PROD?" in res_confirm.stderr
    assert "Continue against PROD?" not in res_confirm.stdout
    assert len(requests) >= 1


@pytest.mark.parametrize(
    "kind",
    ["records_create", "records_update", "records_import", "subjects_register"],
)
def test_prod_write_confirm_prod_flag_overrides_without_prompting(
    kind: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """--confirm-prod allows live PROD writes in non-interactive JSON and interactive sessions."""
    upsert_profile(
        ProfileConfig(name="prod-main", base_url="https://edc.prod.imednetapi.com"),
        activate=True,
    )
    _, requests = _install_spy_sdk(monkeypatch, base_url="https://edc.prod.imednetapi.com")
    base_args = _write_command_args(kind, tmp_path)

    # Non-interactive + JSON output stays valid JSON on stdout with --confirm-prod
    res_json = _invoke_cli(
        capsys,
        [*base_args, "--no-interactive", "--format", "json", "--confirm-prod"],
    )
    assert res_json.exit_code == 0, res_json.stderr
    payload = json.loads(res_json.stdout)
    assert payload["items"][0]["studyKey"] == "STUDY"
    assert "Continue against PROD?" not in res_json.stderr
    assert len(requests) >= 1

    # Interactive TTY with --confirm-prod does not prompt
    requests.clear()
    monkeypatch.setattr("sys.stdin", _FakeTtyStdin(""))
    res_tty = _invoke_cli(capsys, [*base_args, "--confirm-prod"])
    assert res_tty.exit_code == 0, res_tty.stderr
    assert "Continue against PROD?" not in res_tty.stderr
    assert len(requests) >= 1


@pytest.mark.parametrize(
    "kind",
    ["records_create", "records_update", "records_import", "subjects_register"],
)
def test_prod_write_non_interactive_modes_fail_fast_with_zero_http_calls(
    kind: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Non-TTY, --no-interactive, IMEDNET_NON_INTERACTIVE=1, and --format json fail fast on PROD."""
    upsert_profile(
        ProfileConfig(name="prod-ci", base_url="https://edc.prod.imednetapi.com"),
        activate=True,
    )
    _, requests = _install_spy_sdk(monkeypatch, base_url="https://edc.prod.imednetapi.com")
    base_args = _write_command_args(kind, tmp_path)

    # 1. Non-TTY stdin
    monkeypatch.setattr("sys.stdin", io.StringIO("y\n"))
    res_nontty = _invoke_cli(capsys, base_args)
    assert res_nontty.exit_code == 1
    assert res_nontty.stdout == ""
    assert "--confirm-prod" in res_nontty.stderr
    assert requests == []

    # 2. --no-interactive even on interactive TTY
    monkeypatch.setattr("sys.stdin", _FakeTtyStdin("y\n"))
    res_flag = _invoke_cli(capsys, [*base_args, "--no-interactive"])
    assert res_flag.exit_code == 1
    assert res_flag.stdout == ""
    assert "--confirm-prod" in res_flag.stderr
    assert requests == []

    # 3. IMEDNET_NON_INTERACTIVE=1 even on interactive TTY
    monkeypatch.setenv("IMEDNET_NON_INTERACTIVE", "1")
    monkeypatch.setattr("sys.stdin", _FakeTtyStdin("y\n"))
    res_env = _invoke_cli(capsys, base_args)
    monkeypatch.delenv("IMEDNET_NON_INTERACTIVE", raising=False)
    assert res_env.exit_code == 1
    assert res_env.stdout == ""
    assert "--confirm-prod" in res_env.stderr
    assert requests == []

    # 4. --format json even on interactive TTY
    monkeypatch.setattr("sys.stdin", _FakeTtyStdin("y\n"))
    res_json = _invoke_cli(capsys, [*base_args, "--format", "json"])
    assert res_json.exit_code == 1
    assert res_json.stdout == ""
    assert "--confirm-prod" in res_json.stderr
    assert requests == []


@pytest.mark.parametrize(
    ("argv", "stdin_payload"),
    [
        (
            ["records", "create", "STUDY", "--file", "-", "--format", "json"],
            json.dumps([{"formKey": "F_DM", "subjectKey": "SUB1", "data": {"V_AGE": 31}}]),
        ),
        (
            ["records", "update", "STUDY", "--file", "-", "--format", "json"],
            json.dumps([{"recordId": 101, "data": {"V_AGE": 32}}]),
        ),
        (
            ["records", "import", "STUDY", "-", "--format", "json"],
            json.dumps([{"formKey": "F_DM", "subjectKey": "SUB1", "data": {"V_AGE": 33}}]),
        ),
        (
            ["subjects", "register", "STUDY", "--file", "-", "--format", "json"],
            json.dumps(
                [
                    {
                        "formKey": "F_DM",
                        "siteName": "SITE",
                        "subjectKey": "SUB-PIPE-1",
                        "data": {"V_AGE": 34},
                    }
                ]
            ),
        ),
    ],
)
def test_prod_write_piped_stdin_dash_fails_fast_and_succeeds_with_confirm_prod(
    argv: list[str],
    stdin_payload: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Piped '-' payload fails fast on PROD without --confirm-prod and succeeds with it."""
    _, requests = _install_spy_sdk(monkeypatch, base_url="https://edc.prod.imednetapi.com")

    monkeypatch.setattr("sys.stdin", io.StringIO(stdin_payload))
    res_fail = _invoke_cli(capsys, argv)
    assert res_fail.exit_code == 1
    assert res_fail.stdout == ""
    assert "--confirm-prod" in res_fail.stderr
    assert requests == []

    monkeypatch.setattr("sys.stdin", io.StringIO(stdin_payload))
    res_ok = _invoke_cli(capsys, [*argv, "--confirm-prod"])
    assert res_ok.exit_code == 0, res_ok.stderr
    parsed = json.loads(res_ok.stdout)
    assert parsed["items"][0]["studyKey"] == "STUDY"
    assert len(requests) >= 1


@pytest.mark.parametrize(
    ("label", "profile_cfg", "base_url", "extra_flags"),
    [
        (
            "dry-run-on-prod",
            ProfileConfig(name="prod-dry", base_url="https://edc.prod.imednetapi.com"),
            "https://edc.prod.imednetapi.com",
            ["--dry-run"],
        ),
        (
            "cli-simulation-flag",
            ProfileConfig(name="prod-simflag", base_url="https://edc.prod.imednetapi.com"),
            "https://edc.prod.imednetapi.com",
            ["--simulation"],
        ),
        (
            "profile-simulation-mode",
            ProfileConfig(
                name="sim-prof",
                base_url="https://edc.prod.imednetapi.com",
                simulation_mode=True,
            ),
            "https://edc.prod.imednetapi.com",
            [],
        ),
        (
            "explicit-sim-tier",
            ProfileConfig(
                name="explicit-sim",
                base_url="https://edc.prod.imednetapi.com",
                environment="SIM",
            ),
            "https://edc.prod.imednetapi.com",
            [],
        ),
        (
            "uat-url",
            ProfileConfig(name="uat-prof", base_url="https://edc.uat.imednetapi.com"),
            "https://edc.uat.imednetapi.com",
            [],
        ),
        (
            "staging-url",
            ProfileConfig(name="staging-prof", base_url="https://edc.staging.imednetapi.com"),
            "https://edc.staging.imednetapi.com",
            [],
        ),
    ],
)
def test_prod_guardrail_bypasses_dry_run_simulation_and_non_prod_tiers(
    label: str,
    profile_cfg: ProfileConfig,
    base_url: str,
    extra_flags: list[str],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--dry-run, --simulation, SIM, STAGING, and UAT execute with zero prompts."""
    _ = label
    upsert_profile(profile_cfg, activate=True)
    _install_spy_sdk(monkeypatch, base_url=base_url)

    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    res = _invoke_cli(
        capsys,
        [
            "records",
            "create",
            "STUDY",
            "--form-key",
            "F_DM",
            "--subject-key",
            "SUB1",
            "-d",
            "V_AGE=40",
            "--format",
            "json",
            *extra_flags,
        ],
    )
    assert res.exit_code == 0, res.stderr
    assert "Continue against PROD?" not in res.stderr
    assert "--confirm-prod" not in res.stderr
    parsed = json.loads(res.stdout)
    assert parsed["items"][0]["studyKey"] == "STUDY"


def test_profile_use_prod_guardrail_interactive_non_interactive_and_bypasses(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """profile use gates PROD switches, preserves active profile on decline, and bypasses non-PROD."""
    upsert_profile(
        ProfileConfig(name="uat", base_url="https://edc.uat.imednetapi.com"),
        activate=True,
    )
    upsert_profile(
        ProfileConfig(name="staging", base_url="https://edc.staging.imednetapi.com"),
    )
    upsert_profile(
        ProfileConfig(
            name="sim-prof",
            base_url="https://edc.prod.imednetapi.com",
            simulation_mode=True,
        ),
    )
    upsert_profile(
        ProfileConfig(name="prod", base_url="https://edc.prod.imednetapi.com"),
    )
    upsert_profile(
        ProfileConfig(
            name="prod-explicit",
            base_url="https://test-gateway.internal",
            environment="PROD",
        ),
    )

    # 1. Non-PROD profiles (UAT, STAGING, SIM) switch immediately with zero prompts
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    for non_prod in ("staging", "sim-prof", "uat"):
        res = _invoke_cli(capsys, ["profile", "use", non_prod])
        assert res.exit_code == 0, res.stderr
        assert load_config_registry().active_profile == non_prod
        assert "Continue against PROD?" not in res.stderr

    # 2. --simulation flag bypasses PROD guardrail on profile use
    res_sim_flag = _invoke_cli(capsys, ["profile", "use", "prod", "--simulation"])
    assert res_sim_flag.exit_code == 0, res_sim_flag.stderr
    assert load_config_registry().active_profile == "prod"
    # Reset back to uat
    assert _invoke_cli(capsys, ["profile", "use", "uat"]).exit_code == 0

    # 3. Non-interactive PROD switch fails fast without mutating active_profile
    monkeypatch.setattr("sys.stdin", io.StringIO("y\n"))
    res_nontty = _invoke_cli(capsys, ["profile", "use", "prod"])
    assert res_nontty.exit_code == 1
    assert res_nontty.stdout == ""
    assert "--confirm-prod" in res_nontty.stderr
    assert load_config_registry().active_profile == "uat"

    # 4. --no-interactive and IMEDNET_NON_INTERACTIVE=1 fail fast even on TTY
    monkeypatch.setattr("sys.stdin", _FakeTtyStdin("y\n"))
    res_no_int = _invoke_cli(capsys, ["profile", "use", "prod", "--no-interactive"])
    assert res_no_int.exit_code == 1
    assert res_no_int.stdout == ""
    assert "--confirm-prod" in res_no_int.stderr
    assert load_config_registry().active_profile == "uat"

    monkeypatch.setenv("IMEDNET_NON_INTERACTIVE", "1")
    monkeypatch.setattr("sys.stdin", _FakeTtyStdin("y\n"))
    res_env_no_int = _invoke_cli(capsys, ["profile", "use", "prod"])
    monkeypatch.delenv("IMEDNET_NON_INTERACTIVE", raising=False)
    assert res_env_no_int.exit_code == 1
    assert load_config_registry().active_profile == "uat"

    # 5. Interactive TTY decline preserves active_profile
    monkeypatch.setattr("sys.stdin", _FakeTtyStdin("n\n"))
    res_decline = _invoke_cli(capsys, ["profile", "use", "prod"])
    assert res_decline.exit_code == 1
    assert res_decline.stdout == ""
    assert "prod" in res_decline.stderr
    assert _extract_guardrail_endpoint(res_decline.stderr) == "https://edc.prod.imednetapi.com"
    assert "Continue against PROD?" in res_decline.stderr
    assert load_config_registry().active_profile == "uat"

    # 6. Interactive TTY confirm activates profile and prints clear PROD notice
    monkeypatch.setattr("sys.stdin", _FakeTtyStdin("yes\n"))
    res_confirm = _invoke_cli(capsys, ["profile", "use", "prod-explicit"])
    assert res_confirm.exit_code == 0, res_confirm.stderr
    assert load_config_registry().active_profile == "prod-explicit"
    assert "PROD" in res_confirm.stdout
    assert "prod-explicit" in res_confirm.stdout
    assert "Continue against PROD?" in res_confirm.stderr
    assert "Continue against PROD?" not in res_confirm.stdout

    # 7. --confirm-prod activates immediately in non-interactive mode with clear PROD notice
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    res_override = _invoke_cli(capsys, ["profile", "use", "prod", "--confirm-prod"])
    assert res_override.exit_code == 0, res_override.stderr
    assert load_config_registry().active_profile == "prod"
    assert "PROD" in res_override.stdout
    assert "prod" in res_override.stdout
    assert "Continue against PROD?" not in res_override.stderr


def test_prod_guardrail_never_leaks_credentials_or_phi_and_sdk_remains_unblocked(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Guardrail warnings/errors never print credentials or PHI, and direct SDK calls stay unblocked."""
    secret_api = "ultra-secret-api-value-999"  # pragma: allowlist secret
    secret_sec = "ultra-secret-sec-value-888"  # pragma: allowlist secret
    phi_name = "Jane_Doe_DOB_1980_01_01"
    monkeypatch.setenv("IMEDNET_API_KEY", secret_api)
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", secret_sec)

    secret_url = (
        "https://user:pass@edc.prod.imednetapi.com?token=leakme"  # pragma: allowlist secret
    )
    upsert_profile(
        ProfileConfig(
            name="prod-secret",
            base_url=secret_url,
        ),
        activate=True,
    )
    _, requests = _install_spy_sdk(
        monkeypatch,
        base_url=secret_url,
    )

    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    res = _invoke_cli(
        capsys,
        [
            "records",
            "create",
            "STUDY",
            "--form-key",
            "F_DM",
            "--subject-key",
            "SUB1",
            "-d",
            f"V_PATIENT_NAME={phi_name}",
        ],
    )
    assert res.exit_code == 1
    combined = res.stdout + res.stderr
    for forbidden in (secret_api, secret_sec, phi_name, "user:pass", "leakme"):
        assert forbidden not in combined
    assert _extract_guardrail_endpoint(res.stderr) == "https://edc.prod.imednetapi.com"
    assert requests == []

    # Direct Python SDK write calls are never blocked by the CLI guardrail
    direct_sdk, direct_requests = _install_spy_sdk(
        monkeypatch,
        base_url="https://edc.prod.imednetapi.com",
    )
    summary = direct_sdk.records.create_batch(
        "STUDY",
        [{"formKey": "F_DM", "subjectKey": "SUB1", "data": {"V_AGE": 50}}],
    )
    assert summary.total_records == 1
    assert len(direct_requests) >= 1


def test_prod_guardrail_keyboard_interrupt_exits_130_with_zero_http_calls(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ctrl-C at the PROD confirmation prompt exits 130 with zero HTTP calls."""

    class _InterruptingTty:
        def isatty(self) -> bool:
            return True

        def readline(self) -> str:
            raise KeyboardInterrupt

    _, requests = _install_spy_sdk(monkeypatch, base_url="https://edc.prod.imednetapi.com")
    monkeypatch.setattr("sys.stdin", _InterruptingTty())
    res = _invoke_cli(
        capsys,
        [
            "records",
            "create",
            "STUDY",
            "--form-key",
            "F_DM",
            "--subject-key",
            "SUB1",
            "-d",
            "V_AGE=42",
        ],
    )
    assert res.exit_code == 130
    assert res.stdout == ""
    assert "Aborted by user" in res.stderr
    assert requests == []
