"""Unit tests for credential redaction."""

import logging
from unittest.mock import MagicMock

import pytest
import respx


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


from imednet.auth.api_key import ApiKeyAuth
from imednet.core.client import Client
from imednet.errors import ApiError, AuthenticationError, RateLimitError


def test_api_key_auth_repr_and_str_mask_secrets() -> None:
    """Test that api key auth repr and str mask secrets."""
    auth = ApiKeyAuth(api_key="plain-api-key", security_key="plain-security-key")

    assert "plain-api-key" not in repr(auth)
    assert "plain-security-key" not in repr(auth)
    assert "plain-api-key" not in str(auth)
    assert "plain-security-key" not in str(auth)
    assert "********" in repr(auth)


@pytest.mark.parametrize("error_cls", [AuthenticationError, RateLimitError])
def test_api_errors_mask_sensitive_values(error_cls: type[ApiError]) -> None:
    """Test that api errors mask sensitive values."""
    secret_api_key = "very-secret-api-key"
    secret_token = "very-secret-token"
    secret_auth = "Bearer very-secret-authorization"
    error = error_cls(
        {
            "api_key": secret_api_key,
            "token": secret_token,
            "Authorization": secret_auth,
            "detail": f"Authorization: {secret_auth}",
            "nested": {"x-imn-security-key": "very-secret-security-key"},
        },
        status_code=401,
    )

    text = str(error)
    assert secret_api_key not in text
    assert secret_token not in text
    assert secret_auth not in text
    assert "x-imn-security-key" in text
    assert "***" in text


def test_http_client_never_logs_authorization_header(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test that http client never logs authorization header."""
    monkeypatch.setenv("IMEDNET_API_KEY", "api")
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "security")
    caplog.set_level("DEBUG")
    caplog.set_level("DEBUG", logger="httpx")
    caplog.set_level("DEBUG", logger="httpcore")
    httpx_logger = logging.getLogger("httpx")
    httpcore_logger = logging.getLogger("httpcore")
    original_httpx_level = httpx_logger.level
    original_httpcore_level = httpcore_logger.level

    with respx.mock(assert_all_mocked=True, assert_all_called=True) as router:
        router.get("https://api.test/secure").respond(200, json={"ok": True})
        client = Client(api_key="api", security_key="security", base_url="https://api.test")
        client.get("/secure", headers={"Authorization": "Bearer leaked-token"})

    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert "Authorization" not in messages
    assert "leaked-token" not in messages
    assert httpx_logger.level == original_httpx_level
    assert httpcore_logger.level == original_httpcore_level


def test_cli_surfaces_redacted_authentication_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that cli surfaces redacted authentication errors."""
    from importlib import import_module

    runner = CliRunner()
    monkeypatch.setenv("IMEDNET_API_KEY", "api")
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "security")

    sdk = MagicMock()
    sdk.studies.list.side_effect = AuthenticationError(
        {
            "api_key": "very-secret-api-key",
            "Authorization": "Bearer very-secret-authorization",
        },
        status_code=401,
    )

    # Use the active modules registered in sys.modules
    context_module = import_module("imednet.cli.utils.context")
    monkeypatch.setattr(context_module, "get_sdk", MagicMock(return_value=sdk))

    cli_module = import_module("imednet.cli")
    result = runner.invoke(cli_module.app, ["studies", "list"])

    assert result.exit_code == 1
    assert "Authentication Failed" in result.stderr
    assert "very-secret-api-key" not in result.stderr
    assert "very-secret-authorization" not in result.stderr
    assert "very-secret-api-key" not in result.stdout
    assert "very-secret-authorization" not in result.stdout


def test_redact_sensitive_payload_preserves_clinical_equality_and_regex_filters() -> None:
    """redact_sensitive_payload leaves TOKEN==1 and TOKEN=~pos intact while redacting token=secret."""
    from imednet.utils.secrets import redact_sensitive_payload

    payload = {
        "eq_filter": "TOKEN==1",
        "regex_filter": "TOKEN=~pos",
        "quoted_regex": "'TOKEN'=~'pos'",
        "mixed": "TOKEN==1;TOKEN=~pos;token=secret",  # pragma: allowlist secret
    }
    redacted = redact_sensitive_payload(payload)
    assert redacted == {
        "eq_filter": "TOKEN==1",
        "regex_filter": "TOKEN=~pos",
        "quoted_regex": "'TOKEN'=~'pos'",
        "mixed": "TOKEN==1;TOKEN=~pos;token=***",
    }


def test_is_sensitive_key_cache_hits_and_unhashable_fallback() -> None:
    """Verify is_sensitive_key uses bounded LRU cache and safely falls back on unhashable inputs."""
    from imednet.utils.secrets import _is_sensitive_key_uncached, is_sensitive_key

    is_sensitive_key.cache_clear()
    info_start = is_sensitive_key.cache_info()
    assert info_start.hits == 0
    assert info_start.misses == 0
    assert info_start.maxsize == 4096

    sample_keys = [
        "api_key",
        "x-imn-security-key",
        "subject_key",
        "SYS_BP",
        "accessToken",
        "token_count",
        "patient_name",
    ]
    for _ in range(5):
        for key in sample_keys:
            assert is_sensitive_key(key) == _is_sensitive_key_uncached(key)

    info_after = is_sensitive_key.cache_info()
    assert info_after.misses == len(sample_keys)
    assert info_after.hits == len(sample_keys) * 4

    # Unhashable inputs must fall back cleanly without TypeError
    for unhashable in (["api_key"], {"password": 1}, {"token"}):
        assert is_sensitive_key(unhashable) == _is_sensitive_key_uncached(unhashable)


def test_redact_sensitive_payload_masks_encryption_signing_vault_and_oidc_keys() -> None:
    """redact_sensitive_payload masks encryption, signing, vault, and OIDC public keys."""
    from imednet.utils.secrets import redact_sensitive_payload

    raw = (
        "IMEDNET_CONFIG_ENCRYPTION_KEY=cfg-enc-secret "
        "IMEDNET_ENCRYPTION_KEY=enc-secret "
        "IMEDNET_OIDC_PUBLIC_KEY=hmac-oidc-secret "
        "IMEDNET_VAULT_KEY=vault-unlock-secret "
        "IMEDNET_VAULT_PASSPHRASE=vault-passphrase-secret "
        "signing_key: sig-secret"
    )
    redacted = redact_sensitive_payload(raw)
    for secret in (
        "cfg-enc-secret",
        "enc-secret",
        "hmac-oidc-secret",
        "vault-unlock-secret",
        "vault-passphrase-secret",
        "sig-secret",
    ):
        assert secret not in redacted
    assert "***" in redacted

    dict_redacted = redact_sensitive_payload(
        {
            "IMEDNET_CONFIG_ENCRYPTION_KEY": "cfg-enc-secret",
            "IMEDNET_ENCRYPTION_KEY": "enc-secret",
            "IMEDNET_OIDC_PUBLIC_KEY": "hmac-oidc-secret",
            "IMEDNET_VAULT_KEY": "vault-unlock-secret",
            "IMEDNET_VAULT_PASSPHRASE": "vault-passphrase-secret",
            "signing_key": "sig-secret",
        }
    )
    assert all(val == "***" for val in dict_redacted.values())


def test_sanitize_cli_arg_error_masks_encryption_oidc_and_runtime_store_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_sanitize_cli_arg_error reuses _CLI_SECRET_ENV_VARS and scrubs _CLI_RUNTIME_SECRETS."""
    from imednet.cli.decorators import cli_secret_context
    from imednet.cli.utils.args import _sanitize_cli_arg_error

    monkeypatch.setenv("IMEDNET_CONFIG_ENCRYPTION_KEY", "cfg-enc-val-999")
    monkeypatch.setenv("IMEDNET_ENCRYPTION_KEY", "enc-val-888")
    monkeypatch.setenv("IMEDNET_OIDC_PUBLIC_KEY", "oidc-hmac-777")
    monkeypatch.setenv("IMEDNET_VAULT_KEY", "vault-unlock-666")
    monkeypatch.setenv("IMEDNET_VAULT_PASSPHRASE", "vault-pass-333")

    with cli_secret_context("store-resolved-api-555", "store-resolved-sec-444"):
        msg = (
            "Invalid filter containing cfg-enc-val-999 enc-val-888 "
            "oidc-hmac-777 vault-unlock-666 vault-pass-333 "
            "store-resolved-api-555 store-resolved-sec-444"
        )
        sanitized = _sanitize_cli_arg_error(msg)

    for leaked in (
        "cfg-enc-val-999",
        "enc-val-888",
        "oidc-hmac-777",
        "vault-unlock-666",
        "vault-pass-333",
        "store-resolved-api-555",
        "store-resolved-sec-444",
    ):
        assert leaked not in sanitized
    assert "********" in sanitized


def test_with_sdk_registers_store_resolved_credentials_in_cli_secret_context(
    tmp_path: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """with_sdk registers credentials loaded from a persistent CredentialStore in cli_secret_context."""
    from pathlib import Path

    from imednet.auth import Credentials, EncryptedFileCredentialStore
    from imednet.cli.decorators import with_sdk
    from imednet.errors import ApiError

    vault_file = Path(str(tmp_path)) / "credentials.enc"
    vault_passphrase = "runtime-redaction-vault-passphrase"  # pragma: allowlist secret
    stored_api = "stored-runtime-api-12345"  # pragma: allowlist secret
    stored_sec = "stored-runtime-sec-67890"  # pragma: allowlist secret
    EncryptedFileCredentialStore(path=vault_file, passphrase=vault_passphrase).set_credentials(
        Credentials(api_key=stored_api, security_key=stored_sec)
    )

    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(vault_file))
    monkeypatch.setenv("IMEDNET_VAULT_PASSPHRASE", vault_passphrase)
    monkeypatch.delenv("IMEDNET_API_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_SECURITY_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_OIDC_TOKEN", raising=False)
    monkeypatch.delenv("IMEDNET_SIMULATION_MODE", raising=False)

    @with_sdk
    def _failing_cmd(sdk: object) -> None:
        raise ApiError(f"leaked {stored_api} and {stored_sec}", status_code=500)

    import io
    from contextlib import redirect_stderr

    err_buf = io.StringIO()
    with pytest.raises(SystemExit) as exc_info, redirect_stderr(err_buf):
        _failing_cmd()
    assert exc_info.value.code == 1
    stderr_text = err_buf.getvalue()
    assert stored_api not in stderr_text
    assert stored_sec not in stderr_text
    assert "********" in stderr_text


def test_legacy_encryption_keys_redacted_in_payload_and_cli_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """IMEDNET_LEGACY_ENCRYPTION_KEYS values are masked both inline and per delimited token."""
    from imednet.cli.decorators import redact_cli_secrets
    from imednet.cli.utils.args import _sanitize_cli_arg_error
    from imednet.utils.secrets import redact_sensitive_payload

    legacy_a = "retired-fernet-passphrase-alpha"  # pragma: allowlist secret
    legacy_b = "retired-fernet-passphrase-beta"  # pragma: allowlist secret
    legacy_c = "retired-fernet-passphrase-gamma"  # pragma: allowlist secret
    monkeypatch.setenv("IMEDNET_LEGACY_ENCRYPTION_KEYS", f"{legacy_a}, {legacy_b}\n{legacy_c}")

    payload_redacted = redact_sensitive_payload(f"IMEDNET_LEGACY_ENCRYPTION_KEYS={legacy_a}")
    assert legacy_a not in payload_redacted
    assert "***" in payload_redacted

    cli_redacted = redact_cli_secrets(f"decrypt failed with {legacy_a}, {legacy_b}, and {legacy_c}")
    arg_redacted = _sanitize_cli_arg_error(f"bad option leaking {legacy_b} and {legacy_c}")
    for leaked in (legacy_a, legacy_b, legacy_c):
        assert leaked not in cli_redacted
    assert legacy_b not in arg_redacted
    assert legacy_c not in arg_redacted
    assert "********" in cli_redacted
    assert "********" in arg_redacted


def test_with_sdk_redacts_credentials_from_sdk_client_config_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """with_sdk scrubs credentials from sdk.client.config when sdk.config is absent."""
    import io
    from contextlib import redirect_stderr
    from types import SimpleNamespace

    from imednet.cli.decorators import with_sdk
    from imednet.errors import ApiError

    client_api = "client-fallback-api-secret-9001"  # pragma: allowlist secret
    client_sec = "client-fallback-sec-secret-9002"  # pragma: allowlist secret
    fake_sdk = SimpleNamespace(
        client=SimpleNamespace(
            config=SimpleNamespace(
                api_key=client_api,
                security_key=client_sec,
                oidc_token=None,
                simulation_mode=False,
            )
        )
    )

    from importlib import import_module

    context_module = import_module("imednet.cli.utils.context")
    monkeypatch.setattr(context_module, "get_sdk", lambda: fake_sdk)

    @with_sdk
    def _failing_cmd(sdk: object) -> None:
        raise ApiError(f"leaked {client_api} and {client_sec}", status_code=500)

    err_buf = io.StringIO()
    with pytest.raises(SystemExit) as exc_info, redirect_stderr(err_buf):
        _failing_cmd()
    assert exc_info.value.code == 1
    stderr_text = err_buf.getvalue()
    assert client_api not in stderr_text
    assert client_sec not in stderr_text
    assert "********" in stderr_text
