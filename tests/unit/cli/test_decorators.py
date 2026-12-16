"""Unit tests for decorators."""

from unittest.mock import MagicMock

import pytest


class Result:
    def __init__(self, exit_code, stdout, stderr=""):
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr
        self.output = stdout + stderr


class CliRunner:
    def invoke(self, app, args):
        import io
        from contextlib import redirect_stderr, redirect_stdout

        out = io.StringIO()
        err = io.StringIO()
        exit_code = 0
        try:
            with redirect_stdout(out), redirect_stderr(err):
                if hasattr(app, "parse_args"):
                    pass
                app(args)
        except SystemExit as e:
            exit_code = e.code or 0
        except Exception:
            import traceback

            err.write(traceback.format_exc())
            exit_code = 1

        # We also need to catch argparse sys.exit(2)
        return Result(exit_code, out.getvalue(), err.getvalue())


from imednet import cli


def test_decorator_handles_unexpected_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that decorator handles unexpected error."""
    runner = CliRunner()
    monkeypatch.setenv("IMEDNET_API_KEY", "k")
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "s")
    sdk = MagicMock()
    sdk.studies.list.side_effect = RuntimeError("boom")
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", MagicMock(return_value=sdk))

    result = runner.invoke(cli.app, ["studies", "list"])

    assert result.exit_code == 1
    assert "Unexpected error" in result.stderr
    assert "Unexpected error" not in result.stdout


def test_cli_execution_guard_clears_line_and_exits_130(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """cli_execution_guard clears active status line, prints Aborted by user., and exits 130."""
    from unittest.mock import patch

    from imednet.spi.cli import cli_execution_guard

    with (
        patch("imednet.cli.utils.output.clear_line") as mock_clear,
        pytest.raises(SystemExit) as exc_info,
        cli_execution_guard(),
    ):
        raise KeyboardInterrupt()

    assert exc_info.value.code == 130
    mock_clear.assert_called_once()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Aborted by user." in captured.err


def test_positive_int_validator() -> None:
    """positive_int accepts strictly positive integers and rejects <= 0 or non-integers."""
    import argparse

    from imednet.spi.cli import positive_int

    assert positive_int("1") == 1
    assert positive_int("900") == 900

    for invalid in ("0", "-1", "abc", "1.5", True, False):
        with pytest.raises(argparse.ArgumentTypeError):
            positive_int(invalid)  # type: ignore[arg-type]


def test_get_sdk_redacts_secrets_on_init_failure(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """get_sdk redacts environment secrets if SDK initialization fails unexpectedly."""
    from unittest.mock import patch

    from imednet.cli.utils.context import get_sdk

    oidc_val = "oidc_secret_init_token_777"  # pragma: allowlist secret
    monkeypatch.setenv("IMEDNET_OIDC_TOKEN", oidc_val)
    with (
        patch("imednet.cli.utils.context.load_config", return_value=MagicMock()),
        patch(
            "imednet.cli.utils.context.ImednetSDK",
            side_effect=RuntimeError(f"bad token {oidc_val}"),
        ),
        pytest.raises(SystemExit) as exc_info,
    ):
        get_sdk()

    assert exc_info.value.code == 1
    err = capsys.readouterr().err
    assert oidc_val not in err
    assert "********" in err


@pytest.mark.parametrize(
    ("raised_exc", "expected_prefix", "forbidden_prefix"),
    [
        (
            "local_validation",
            "Validation Error: Offline field V_AGE is required",
            "API Error:",
        ),
        (
            "unknown_var",
            "Validation Error: CustomClinicalWidget",
            "API Error:",
        ),
        (
            "local_client",
            "Error: Local client configuration invalid",
            "API Error:",
        ),
        (
            "http_bad_request",
            "API Error: Invalid filter expression (Status Code: 400",
            "Validation Error:",
        ),
    ],
)
def test_with_sdk_distinguishes_local_client_errors_from_http_api_errors(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    raised_exc: str,
    expected_prefix: str,
    forbidden_prefix: str,
) -> None:
    """with_sdk reports local ClientError/ValidationError (status_code=None) without HTTP API labels."""
    from imednet.cli.decorators import with_sdk
    from imednet.errors import (
        BadRequestError,
        ClientError,
        UnknownVariableTypeError,
        ValidationError,
    )

    fake_sdk = MagicMock()
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", lambda: fake_sdk)

    exc_map = {
        "local_validation": ValidationError("Offline field V_AGE is required"),
        "unknown_var": UnknownVariableTypeError("CustomClinicalWidget"),
        "local_client": ClientError("Local client configuration invalid", status_code=None),
        "http_bad_request": BadRequestError({"message": "Invalid filter expression"}),
    }

    @with_sdk
    def cmd(_sdk: object) -> None:
        raise exc_map[raised_exc]

    with pytest.raises(SystemExit) as exc_info:
        cmd()

    assert exc_info.value.code == 1
    err = capsys.readouterr().err
    assert expected_prefix in err
    assert forbidden_prefix not in err
    assert "Unexpected error:" not in err


@pytest.mark.parametrize(
    ("exc_factory", "expected_label"),
    [
        ("request_error", "Network Error:"),
        ("circuit_breaker", "Network Error:"),
        ("config_error", "Configuration Error:"),
        ("export_config_error", "Export Configuration Error:"),
    ],
)
@pytest.mark.parametrize("raise_in_get_sdk", [False, True])
def test_with_sdk_maps_network_and_config_errors_and_catches_custom_get_sdk(
    capsys: pytest.CaptureFixture[str],
    exc_factory: str,
    expected_label: str,
    raise_in_get_sdk: bool,
) -> None:
    """@with_sdk catches custom get_sdk() failures inside try and maps network/config errors to plain labels."""
    from imednet.cli.decorators import with_sdk
    from imednet.errors import (
        CircuitBreakerError,
        ConfigurationError,
        ExportConfigurationError,
        RequestError,
    )

    exc_map = {
        "request_error": RequestError("Connection timed out"),
        "circuit_breaker": CircuitBreakerError("Circuit breaker open"),
        "config_error": ConfigurationError("Missing API key"),
        "export_config_error": ExportConfigurationError("Invalid export target"),
    }
    exc_to_raise = exc_map[exc_factory]

    fake_sdk = MagicMock()

    def custom_get_sdk() -> object:
        if raise_in_get_sdk:
            raise exc_to_raise
        return fake_sdk

    custom_get_sdk.__module__ = "custom.cli.module"

    def _cmd_body(_sdk: object) -> None:
        raise exc_to_raise

    _cmd_body.__globals__["get_sdk"] = custom_get_sdk
    try:
        wrapped = with_sdk(_cmd_body)
        with pytest.raises(SystemExit) as exc_info:
            wrapped()
    finally:
        _cmd_body.__globals__.pop("get_sdk", None)

    assert exc_info.value.code == 1
    err = capsys.readouterr().err
    assert expected_label in err
    assert "Unexpected error:" not in err
    assert "ExportConfigurationError:" not in err


def test_with_sdk_displays_redacted_export_error_cause(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """@with_sdk appends a redacted __cause__ summary for ExportError when present."""
    from imednet.cli.decorators import with_sdk
    from imednet.errors import ExportBatchError

    secret_val = "export_cause_secret_token_999"  # pragma: allowlist secret
    monkeypatch.setenv("IMEDNET_OIDC_TOKEN", secret_val)
    fake_sdk = MagicMock()
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", lambda: fake_sdk)

    @with_sdk
    def cmd(_sdk: object) -> None:
        cause = PermissionError(13, f"Permission denied for {secret_val}")
        raise ExportBatchError(
            f"Batch 'b0' failed after 1 attempts with {secret_val}.",
            batch_id="b0",
        ) from cause

    with pytest.raises(SystemExit) as exc_info:
        cmd()

    assert exc_info.value.code == 1
    err = capsys.readouterr().err
    assert "Export Error:" in err
    assert "Batch 'b0' failed after 1 attempts" in err
    assert "Permission denied" in err
    assert secret_val not in err
    assert "********" in err


def test_with_sdk_export_error_without_cause_omits_parentheses(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """@with_sdk prints plain ExportError message when __cause__ is None."""
    from imednet.cli.decorators import with_sdk
    from imednet.errors import ExportError

    fake_sdk = MagicMock()
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", lambda: fake_sdk)

    @with_sdk
    def cmd(_sdk: object) -> None:
        raise ExportError("Export aborted")

    with pytest.raises(SystemExit) as exc_info:
        cmd()

    assert exc_info.value.code == 1
    err = capsys.readouterr().err
    assert "Export Error: Export aborted" in err
    assert "()" not in err


@pytest.mark.parametrize(
    ("exc_factory", "expected_prefix"),
    [
        (
            lambda: __import__("imednet.errors", fromlist=["UnauthorizedError"]).UnauthorizedError(
                {"metadata": {"status": "UNAUTHORIZED"}}, status_code=401
            ),
            "Authentication Failed:",
        ),
        (
            lambda: __import__("imednet.errors", fromlist=["ForbiddenError"]).ForbiddenError(
                {"metadata": {"status": "FORBIDDEN"}}, status_code=403
            ),
            "Permission Denied:",
        ),
        (
            lambda: __import__("imednet.errors", fromlist=["NotFoundError"]).NotFoundError(
                {"metadata": {"status": "NOT_FOUND"}}, status_code=404
            ),
            "Not Found:",
        ),
        (
            lambda: __import__("imednet.errors", fromlist=["RateLimitError"]).RateLimitError(
                {"metadata": {"status": "TOO_MANY_REQUESTS"}},
                status_code=429,
                diagnostic_context=__import__(
                    "imednet.errors", fromlist=["DiagnosticContext"]
                ).DiagnosticContext(retry_after=15.0),
            ),
            "Rate Limit Exceeded:",
        ),
        (
            lambda: __import__("imednet.errors", fromlist=["RequestError"]).RequestError(
                "Connection reset"
            ),
            "Network Error:",
        ),
        (
            lambda: __import__(
                "imednet.errors", fromlist=["CircuitBreakerError"]
            ).CircuitBreakerError("Circuit open"),
            "Network Error:",
        ),
    ],
)
def test_with_sdk_prints_redacted_hint_for_http_and_network_errors(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    exc_factory: object,
    expected_prefix: str,
) -> None:
    """@with_sdk prints existing error prefix plus a redacted Hint: line and exits 1."""
    from imednet.cli.decorators import with_sdk

    fake_sdk = MagicMock()
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", lambda: fake_sdk)

    @with_sdk
    def cmd(_sdk: object) -> None:
        raise exc_factory()  # type: ignore[operator]

    with pytest.raises(SystemExit) as exc_info:
        cmd()

    assert exc_info.value.code == 1
    err = capsys.readouterr().err
    assert expected_prefix in err
    assert "Hint:" in err
    assert "{'metadata':" not in err


def test_with_sdk_redacts_secrets_in_error_hint(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """@with_sdk runs rendered Hint: lines through _redact_secrets."""
    from imednet.cli.decorators import with_sdk
    from imednet.errors import UnauthorizedError

    secret_token = "super-secret-hint-token-12345"  # pragma: allowlist secret
    monkeypatch.setenv("IMEDNET_OIDC_TOKEN", secret_token)
    fake_sdk = MagicMock()
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", lambda: fake_sdk)

    @with_sdk
    def cmd(_sdk: object) -> None:
        raise UnauthorizedError(
            "Invalid credentials",
            status_code=401,
            hint=f"Check token {secret_token} before retrying.",
        )

    with pytest.raises(SystemExit) as exc_info:
        cmd()

    assert exc_info.value.code == 1
    err = capsys.readouterr().err
    assert "Authentication Failed:" in err
    assert "Hint:" in err
    assert secret_token not in err
    assert "********" in err


def test_with_sdk_handles_import_error_as_dependency_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """@with_sdk prints a clean Dependency Error for ImportError instead of Unexpected error."""
    from imednet.cli.decorators import with_sdk

    secret_token = "import-error-secret-token-456"  # pragma: allowlist secret
    vault_passphrase = "import-error-vault-passphrase-789"  # pragma: allowlist secret
    monkeypatch.setenv("IMEDNET_OIDC_TOKEN", secret_token)
    monkeypatch.setenv("IMEDNET_VAULT_PASSPHRASE", vault_passphrase)
    fake_sdk = MagicMock()
    fake_sdk.config.api_key = None
    fake_sdk.config.security_key = None
    fake_sdk.config.oidc_token = None
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", lambda: fake_sdk)

    @with_sdk
    def cmd(_sdk: object) -> None:
        raise ImportError(
            f"Record export requires an installed mapper plugin ({secret_token} / {vault_passphrase}). "
            'Install with: pip install "imednet[export]"'
        )

    with pytest.raises(SystemExit) as exc_info:
        cmd()

    assert exc_info.value.code == 1
    err = capsys.readouterr().err
    assert "Dependency Error:" in err
    assert 'pip install "imednet[export]"' in err
    assert "Unexpected error:" not in err
    assert secret_token not in err
    assert vault_passphrase not in err
    assert "********" in err
    fake_sdk.close.assert_called_once()


def test_cli_utils_lazy_get_sdk_does_not_cache_temporary_context_patch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lazy re-export of get_sdk on imednet.cli.utils never caches a temporary context patch."""
    import imednet.cli.utils as cli_utils
    import imednet.cli.utils.context as cli_context

    original_get_sdk = cli_context._UNPATCHED_EXPORTS["get_sdk"]
    monkeypatch.delitem(cli_utils.__dict__, "get_sdk", raising=False)
    temporary_mock = MagicMock(name="temp_get_sdk")
    monkeypatch.setattr(cli_context, "get_sdk", temporary_mock)

    resolved = cli_utils.get_sdk

    assert resolved is original_get_sdk
    assert resolved is not temporary_mock
    assert cli_utils.__dict__["get_sdk"] is original_get_sdk
