"""Unit tests for config."""

import pytest

from imednet.config import Config, load_config


def test_load_config_from_env(monkeypatch):
    """Test that load config from env."""
    monkeypatch.setenv("IMEDNET_API_KEY", "env_key")
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "env_secret")
    monkeypatch.setenv("IMEDNET_BASE_URL", " https://example.com ")

    cfg = load_config()
    assert cfg == Config(
        api_key="env_key", security_key="env_secret", base_url="https://example.com"
    )


def test_load_config_overrides_env(monkeypatch):
    """Test that load config overrides env."""
    monkeypatch.setenv("IMEDNET_API_KEY", "env_key")
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "env_secret")
    cfg = load_config(api_key="arg_key", security_key="arg_sec", base_url="https://override")
    assert cfg == Config(api_key="arg_key", security_key="arg_sec", base_url="https://override")


def test_load_config_missing(monkeypatch):
    """Test that load config missing."""
    monkeypatch.delenv("IMEDNET_API_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_SECURITY_KEY", raising=False)
    with pytest.raises(ValueError, match="API key and security key are required"):
        load_config()


@pytest.mark.parametrize(
    ("api_key", "security_key", "expected_error"),
    [
        ("   ", "valid", "API key is required"),
        ("valid", "   ", "Security key is required"),
        ("   ", "   ", "API key and security key are required"),
        ("", "valid", "API key is required"),
        ("valid", "", "Security key is required"),
    ],
)
def test_load_config_whitespace_args(monkeypatch, api_key, security_key, expected_error):
    """Test that whitespace/empty arguments raise ValueError."""
    # Ensure no environment variables interfere
    monkeypatch.delenv("IMEDNET_API_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_SECURITY_KEY", raising=False)

    with pytest.raises(ValueError, match=expected_error):
        load_config(api_key=api_key, security_key=security_key)


@pytest.mark.parametrize(
    ("env_api_key", "env_security_key", "expected_error"),
    [
        ("   ", "valid", "API key is required"),
        ("valid", "   ", "Security key is required"),
    ],
)
def test_load_config_whitespace_env(monkeypatch, env_api_key, env_security_key, expected_error):
    """Test that whitespace environment variables raise ValueError."""
    monkeypatch.setenv("IMEDNET_API_KEY", env_api_key)
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", env_security_key)
    with pytest.raises(ValueError, match=expected_error):
        load_config()


def test_config_rejects_obsolete_a11y_fields():
    """Test that Config and load_config reject removed accessibility fields."""
    cfg = Config(api_key="key", security_key="sec")
    assert not hasattr(cfg, "vpat_path")
    assert not hasattr(cfg, "a11y_report_path")

    with pytest.raises(TypeError):
        Config(api_key="key", security_key="sec", vpat_path="/custom/vpat.md")  # type: ignore[call-arg]

    with pytest.raises(TypeError):
        Config(api_key="key", security_key="sec", a11y_report_path="/custom/a11y.json")  # type: ignore[call-arg]

    with pytest.raises(TypeError):
        load_config(api_key="key", security_key="sec", vpat_path="/custom/vpat.md")  # type: ignore[call-arg]

    with pytest.raises(TypeError):
        load_config(api_key="key", security_key="sec", a11y_report_path="/custom/a11y.json")  # type: ignore[call-arg]


def test_load_config_ignores_obsolete_env_vars(monkeypatch):
    """Test that load_config ignores obsolete accessibility environment variables."""
    monkeypatch.setenv("IMEDNET_API_KEY", "env_key")
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "env_secret")
    monkeypatch.setenv("IMEDNET_VPAT_PATH", "/custom/vpat.md")
    monkeypatch.setenv("IMEDNET_A11Y_REPORT_PATH", "/custom/a11y.json")

    cfg = load_config()
    assert not hasattr(cfg, "vpat_path")
    assert not hasattr(cfg, "a11y_report_path")


def test_load_config_does_not_mutate_strict_mode_env(monkeypatch):
    """load_config resolves strict_mode without mutating os.environ."""
    import os

    monkeypatch.delenv("IMEDNET_STRICT_MODE", raising=False)
    cfg = load_config(api_key="key", security_key="sec", strict_mode=True)
    assert cfg.strict_mode is True
    assert "IMEDNET_STRICT_MODE" not in os.environ

    monkeypatch.setenv("IMEDNET_STRICT_MODE", "false")
    cfg2 = load_config(api_key="key", security_key="sec", strict_mode=True)
    assert cfg2.strict_mode is True
    assert os.environ["IMEDNET_STRICT_MODE"] == "false"


def test_merge_config_overrides_preserves_and_overrides_without_env(monkeypatch):
    """merge_config_overrides preserves fields, applies explicit overrides, and ignores env."""
    from imednet.auth import Credentials, MemoryCredentialStore
    from imednet.config import merge_config_overrides

    monkeypatch.setenv("IMEDNET_API_KEY", "env_ignored")
    monkeypatch.setenv("IMEDNET_TIMEOUT", "999")
    monkeypatch.setenv("IMEDNET_STRICT_MODE", "true")

    base = Config(
        api_key="base_key",  # pragma: allowlist secret
        security_key="base_sec",  # pragma: allowlist secret
        base_url="https://base.imednet.com",
        oidc_token="base_oidc",
        timeout=45.0,
        strict_mode=False,
        simulation_mode=False,
    )
    same = merge_config_overrides(base)
    assert same is base

    overridden = merge_config_overrides(base, timeout=12.5, strict_mode=True)
    assert overridden.timeout == 12.5
    assert overridden.strict_mode is True
    assert overridden.oidc_token == "base_oidc"
    assert overridden.api_key == "base_key"  # pragma: allowlist secret

    store = MemoryCredentialStore(Credentials(oidc_token="source_oidc"))
    from_source = merge_config_overrides(
        Config(base_url="https://source.imednet.com"),
        credential_source=store,
    )
    assert from_source.oidc_token == "source_oidc"

    sim = merge_config_overrides(Config(simulation_mode=True))
    assert sim.simulation_mode is True
    assert sim.api_key == "simulated_api_key"  # pragma: allowlist secret
    assert sim.security_key == "simulated_security_key"  # pragma: allowlist secret

    with pytest.raises(ValueError, match="Either OIDC token or both API key and security key"):
        merge_config_overrides(Config())


def test_load_config_and_merge_raise_configuration_error(monkeypatch):
    """load_config and merge_config_overrides raise ConfigurationError (ClientError & ValueError)."""
    from imednet.config import merge_config_overrides
    from imednet.errors import ClientError, ConfigurationError, ImednetError

    assert issubclass(ConfigurationError, ClientError)
    assert issubclass(ConfigurationError, ImednetError)
    assert issubclass(ConfigurationError, ValueError)

    monkeypatch.delenv("IMEDNET_API_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_SECURITY_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_OIDC_TOKEN", raising=False)

    with pytest.raises(
        ConfigurationError, match="API key and security key are required"
    ) as exc_info:
        load_config()
    assert isinstance(exc_info.value, ImednetError)
    assert isinstance(exc_info.value, ValueError)

    with pytest.raises(ConfigurationError, match="Either OIDC token or both API key"):
        merge_config_overrides(Config())

    class BrokenCredentialSource:
        def get_credentials(self):
            raise KeyError("missing_vault_secret")

    with pytest.raises(ConfigurationError, match="Credential source lookup failed") as source_exc:
        load_config(credential_source=BrokenCredentialSource())
    assert source_exc.value.__suppress_context__ is True
    assert source_exc.value.cause_type == "KeyError"


@pytest.mark.parametrize(
    ("api_key", "security_key", "expected_msg"),
    [
        (None, None, "Either OIDC token or both API key and security key are required"),
        (None, "sec_only", "API key is required when not using OIDC"),
        ("api_only", None, "Security key is required when not using OIDC"),
    ],
)
def test_configuration_error_attaches_recovery_hint_and_includes_in_str(
    monkeypatch, api_key, security_key, expected_msg
):
    """ConfigurationError exposes structured hint and includes it in str() while preserving message."""
    from imednet.errors import ConfigurationError, resolve_recovery_hint
    from imednet.sdk import ImednetSDK

    monkeypatch.delenv("IMEDNET_API_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_SECURITY_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_OIDC_TOKEN", raising=False)
    monkeypatch.delenv("IMEDNET_SIMULATION_MODE", raising=False)

    with pytest.raises(ConfigurationError) as exc_info:
        load_config(api_key=api_key, security_key=security_key)

    err = exc_info.value
    assert err.message == expected_msg
    assert err.hint is not None
    assert resolve_recovery_hint(err) == err.hint
    for token in (
        "IMEDNET_API_KEY",
        "IMEDNET_SECURITY_KEY",
        "IMEDNET_OIDC_TOKEN",
        "simulation_mode=True",
        "IMEDNET_SIMULATION_MODE=true",
    ):
        assert token in err.hint
        assert token in str(err)
    assert expected_msg in str(err)

    if api_key is None and security_key is None:
        with pytest.raises(ConfigurationError) as sdk_exc:
            ImednetSDK()
        assert sdk_exc.value.hint is not None
        assert "IMEDNET_OIDC_TOKEN" in str(sdk_exc.value)
        assert "simulation_mode=True" in str(sdk_exc.value)


def test_dotenv_fallback_context_scoping_and_no_env_mutation(monkeypatch):
    """dotenv_fallback_context binds values without mutating os.environ and resets cleanly."""
    import os

    from imednet.config import dotenv_fallback_context, get_dotenv_context

    monkeypatch.delenv("IMEDNET_API_KEY", raising=False)
    assert dict(get_dotenv_context()) == {}

    with dotenv_fallback_context({"IMEDNET_API_KEY": "outer-key"}):  # pragma: allowlist secret
        assert get_dotenv_context()["IMEDNET_API_KEY"] == "outer-key"  # pragma: allowlist secret
        assert "IMEDNET_API_KEY" not in os.environ
        with dotenv_fallback_context({"IMEDNET_API_KEY": "inner-key"}):  # pragma: allowlist secret
            assert (
                get_dotenv_context()["IMEDNET_API_KEY"] == "inner-key"  # pragma: allowlist secret
            )
        assert get_dotenv_context()["IMEDNET_API_KEY"] == "outer-key"  # pragma: allowlist secret
        with dotenv_fallback_context(None):
            assert dict(get_dotenv_context()) == {}

    assert dict(get_dotenv_context()) == {}
    assert "IMEDNET_API_KEY" not in os.environ


def test_load_config_seven_tier_precedence_and_profile_isolation(monkeypatch, tmp_path):
    """load_config enforces 7-tier precedence and isolates named profiles from ambient .env."""
    from cryptography.fernet import Fernet

    from imednet.auth.credentials import Credentials, MemoryCredentialStore
    from imednet.auth.stores import EncryptedFileCredentialStore
    from imednet.config import (
        OIDCVerificationConfig,
        ResultResolutionPolicy,
        dotenv_fallback_context,
    )
    from imednet.errors import ConfigurationError
    from imednet.profiles import CONFIG_FILE_ENV, PROFILE_ENV, ProfileConfig, upsert_profile

    for key in (
        "IMEDNET_API_KEY",
        "IMEDNET_SECURITY_KEY",
        "IMEDNET_OIDC_TOKEN",
        "IMEDNET_BASE_URL",
        "IMEDNET_STUDY_KEY",
        "IMEDNET_TIMEOUT",
        "IMEDNET_STRICT_MODE",
        "IMEDNET_SIMULATION_MODE",
        "IMEDNET_RESULT_RESOLUTION_POLICY",
        "IMEDNET_OIDC_ISSUER",
        "IMEDNET_OIDC_AUDIENCE",
        "IMEDNET_OIDC_JWKS_URL",
        "IMEDNET_OIDC_PUBLIC_KEY",
        "IMEDNET_OIDC_ALGORITHMS",
        "IMEDNET_CREDENTIAL_BACKEND",
        PROFILE_ENV,
    ):
        monkeypatch.delenv(key, raising=False)

    cfg_path = tmp_path / "config.toml"
    vault_path = tmp_path / "vault.enc"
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
            timeout=15.0,
            strict_mode=True,
            simulation_mode=False,
            result_resolution_policy="never",
        ),
        activate=False,
        path=cfg_path,
    )
    upsert_profile(
        ProfileConfig(
            name="isolated-empty",
            study_key="ISO_STUDY",
        ),
        activate=False,
        path=cfg_path,
    )

    # Store credentials in profile-scoped vault for uat and unprofiled default slot
    EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="uat").set_credentials(
        Credentials(
            api_key="uat-vault-api",  # pragma: allowlist secret
            security_key="uat-vault-sec",  # pragma: allowlist secret
        )
    )
    EncryptedFileCredentialStore(path=vault_path, key=fernet_key).set_credentials(
        Credentials(
            api_key="default-vault-api",  # pragma: allowlist secret
            security_key="default-vault-sec",  # pragma: allowlist secret
        )
    )

    prod_dotenv = {
        "IMEDNET_API_KEY": "prod-dotenv-api",  # pragma: allowlist secret
        "IMEDNET_SECURITY_KEY": "prod-dotenv-sec",  # pragma: allowlist secret
        "IMEDNET_BASE_URL": "https://edc.prod.imednetapi.com",
        "IMEDNET_STUDY_KEY": "PROD_STUDY",
        "IMEDNET_TIMEOUT": "99",
        "IMEDNET_STRICT_MODE": "false",
        "IMEDNET_SIMULATION_MODE": "true",
        "IMEDNET_RESULT_RESOLUTION_POLICY": "always",
        "IMEDNET_OIDC_ISSUER": "https://prod.idp.example",
        "IMEDNET_OIDC_AUDIENCE": "imednet-prod",
    }

    with dotenv_fallback_context(prod_dotenv):
        # Tier 4 (named profile) + Tier 5 (profile vault) beat Tier 6 (.env)
        uat_cfg = load_config(profile="uat")
        assert uat_cfg.profile == "uat"
        assert uat_cfg.api_key == "uat-vault-api"  # pragma: allowlist secret
        assert uat_cfg.security_key == "uat-vault-sec"  # pragma: allowlist secret
        assert uat_cfg.base_url == "https://edc.uat.imednetapi.com"
        assert uat_cfg.default_study_key == "UAT_STUDY"
        assert uat_cfg.timeout == 15.0
        assert uat_cfg.strict_mode is True
        assert uat_cfg.simulation_mode is False
        assert uat_cfg.result_resolution_policy is ResultResolutionPolicy.NEVER
        assert uat_cfg.oidc_verification is None

        # Named profile with no credentials/base_url NEVER inherits .env credentials, base_url, or OIDC
        with pytest.raises(ConfigurationError, match="API key and security key are required"):
            load_config(profile="isolated-empty")
        iso_no_creds = load_config(profile="isolated-empty", require_credentials=False)
        assert iso_no_creds.profile == "isolated-empty"
        assert iso_no_creds.api_key is None
        assert iso_no_creds.security_key is None
        assert iso_no_creds.base_url is None
        assert iso_no_creds.simulation_mode is False
        assert iso_no_creds.oidc_verification is None

        # Tier 3 (shell env) beats Tier 4 (profile)
        monkeypatch.setenv("IMEDNET_TIMEOUT", "60")
        uat_shell_timeout = load_config(profile="uat")
        assert uat_shell_timeout.timeout == 60.0
        monkeypatch.delenv("IMEDNET_TIMEOUT", raising=False)

        # Tier 2 (credential_source) beats Tier 3 (shell env) and Tier 4 (profile)
        monkeypatch.setenv("IMEDNET_API_KEY", "shell-api")
        monkeypatch.setenv("IMEDNET_SECURITY_KEY", "shell-sec")
        source_cfg = load_config(
            profile="uat",
            credential_source=MemoryCredentialStore(
                Credentials(
                    api_key="source-api",  # pragma: allowlist secret
                    security_key="source-sec",  # pragma: allowlist secret
                )
            ),
        )
        assert source_cfg.api_key == "source-api"  # pragma: allowlist secret
        assert source_cfg.security_key == "source-sec"  # pragma: allowlist secret

        # Tier 1 (explicit args) beats Tier 2 (credential_source)
        arg_cfg = load_config(
            api_key="arg-api",  # pragma: allowlist secret
            security_key="arg-sec",  # pragma: allowlist secret
            credential_source=MemoryCredentialStore(
                Credentials(
                    api_key="source-api",  # pragma: allowlist secret
                    security_key="source-sec",  # pragma: allowlist secret
                )
            ),
        )
        assert arg_cfg.api_key == "arg-api"  # pragma: allowlist secret
        assert arg_cfg.security_key == "arg-sec"  # pragma: allowlist secret
        monkeypatch.delenv("IMEDNET_API_KEY", raising=False)
        monkeypatch.delenv("IMEDNET_SECURITY_KEY", raising=False)

        # Tier 5 (unprofiled persistent CredentialStore) beats Tier 6 (.env)
        store_cfg = load_config()
        assert store_cfg.api_key == "default-vault-api"  # pragma: allowlist secret
        assert store_cfg.security_key == "default-vault-sec"  # pragma: allowlist secret
        assert store_cfg.simulation_mode is False

        # Tier 6 (.env) applies when no profile, shell env, or persistent store is configured
        monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "none")
        dotenv_cfg = load_config()
        assert dotenv_cfg.api_key == "prod-dotenv-api"  # pragma: allowlist secret
        assert dotenv_cfg.security_key == "prod-dotenv-sec"  # pragma: allowlist secret
        assert dotenv_cfg.base_url == "https://edc.prod.imednetapi.com"
        assert dotenv_cfg.default_study_key == "PROD_STUDY"
        assert dotenv_cfg.timeout == 99.0
        assert dotenv_cfg.simulation_mode is True
        assert dotenv_cfg.result_resolution_policy is ResultResolutionPolicy.ALWAYS
        assert dotenv_cfg.oidc_verification == OIDCVerificationConfig(
            issuer="https://prod.idp.example",
            audience="imednet-prod",
        )

        # Shell OIDC setting takes precedence over .env OIDC without mixing fields
        monkeypatch.setenv("IMEDNET_OIDC_ISSUER", "https://shell.idp.example")
        shell_oidc = OIDCVerificationConfig.from_env()
        assert shell_oidc == OIDCVerificationConfig(issuer="https://shell.idp.example")
        assert shell_oidc.audience is None


def test_load_config_empty_named_profile_ignores_dotenv_study_key_and_preserves_unprofiled(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Empty named profiles never inherit .env IMEDNET_STUDY_KEY; unprofiled loads still do."""
    from imednet.config import dotenv_fallback_context
    from imednet.profiles import (
        CONFIG_FILE_ENV,
        PROFILE_ENV,
        ProfileConfig,
        set_active_study,
        upsert_profile,
    )

    for var in (
        "IMEDNET_API_KEY",
        "IMEDNET_SECURITY_KEY",
        "IMEDNET_OIDC_TOKEN",
        "IMEDNET_BASE_URL",
        "IMEDNET_STUDY_KEY",
        PROFILE_ENV,
        CONFIG_FILE_ENV,
    ):
        monkeypatch.delenv(var, raising=False)

    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "none")

    upsert_profile(
        ProfileConfig(
            name="prod",
            base_url="https://edc.prod.imednetapi.com",
            simulation_mode=True,
        ),
        activate=False,
        path=cfg_path,
    )

    dotenv_values = {
        "IMEDNET_STUDY_KEY": "DEV-DOTENV-STUDY",
        "IMEDNET_SIMULATION_MODE": "true",
    }

    with dotenv_fallback_context(dotenv_values):
        # Named profile without study_key leaves default_study_key=None
        prod_cfg = load_config(profile="prod")
        assert prod_cfg.profile == "prod"
        assert prod_cfg.default_study_key is None

        # Explicit shell IMEDNET_STUDY_KEY still applies
        monkeypatch.setenv("IMEDNET_STUDY_KEY", "SHELL-PROD-STUDY")
        prod_shell_cfg = load_config(profile="prod")
        assert prod_shell_cfg.default_study_key == "SHELL-PROD-STUDY"
        monkeypatch.delenv("IMEDNET_STUDY_KEY", raising=False)

        # Unprofiled mode preserves .env fallback
        unprofiled_dotenv = load_config()
        assert unprofiled_dotenv.profile is None
        assert unprofiled_dotenv.default_study_key == "DEV-DOTENV-STUDY"

        # Unprofiled mode preserves top-level active_study over .env
        set_active_study("TOP-LEVEL-STUDY", path=cfg_path)
        unprofiled_active = load_config()
        assert unprofiled_active.default_study_key == "TOP-LEVEL-STUDY"

        # Named profile still ignores both top-level active_study and .env
        prod_isolated = load_config(profile="prod")
        assert prod_isolated.default_study_key is None


def test_load_config_profile_env_file_custom_env_vars_and_auth_modes(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """load_config resolves env_file, custom *_env, auth_mode, base_url, and OIDC without mutating os.environ."""
    import os

    from cryptography.fernet import Fernet

    from imednet.auth.credentials import Credentials
    from imednet.auth.stores import EncryptedFileCredentialStore
    from imednet.config import OIDCVerificationConfig, dotenv_fallback_context
    from imednet.errors import ConfigurationError
    from imednet.profiles import CONFIG_FILE_ENV, PROFILE_ENV, ProfileConfig, upsert_profile

    for var in (
        "IMEDNET_API_KEY",
        "IMEDNET_SECURITY_KEY",
        "IMEDNET_OIDC_TOKEN",
        "IMEDNET_BASE_URL",
        "IMEDNET_SIMULATION_MODE",
        "IMEDNET_CREDENTIAL_BACKEND",
        "CUSTOM_UAT_API",
        "CUSTOM_UAT_SEC",
        "CUSTOM_OIDC_TOK",
        "CUSTOM_OIDC_PUBKEY",
        PROFILE_ENV,
    ):
        monkeypatch.delenv(var, raising=False)

    cfg_path = tmp_path / "config.toml"
    vault_path = tmp_path / "vault.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(vault_path))
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)

    uat_env = tmp_path / "uat.env"
    uat_env.write_text(
        "\n".join(
            [
                "CUSTOM_UAT_API=envfile-api-val",  # pragma: allowlist secret
                "CUSTOM_UAT_SEC=envfile-sec-val",  # pragma: allowlist secret
                "IMEDNET_OIDC_TOKEN=envfile-oidc-val",  # pragma: allowlist secret
                "IMEDNET_BASE_URL=https://edc.uat-envfile.imednetapi.com",
                "IMEDNET_OIDC_ISSUER=https://idp.uat.example",
                "IMEDNET_OIDC_AUDIENCE=imednet-uat",
                "IMEDNET_OIDC_ALGORITHMS=RS256,ES256",
                "IMEDNET_OIDC_LEEWAY=15.5",
                "IMEDNET_OIDC_PUBLIC_KEY=envfile-pubkey-pem",  # pragma: allowlist secret
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    upsert_profile(
        ProfileConfig(
            name="uat-api-mode",
            env_file=str(uat_env),
            api_key_env="CUSTOM_UAT_API",  # pragma: allowlist secret
            security_key_env="CUSTOM_UAT_SEC",  # pragma: allowlist secret
            auth_mode="api-key",
        ),
        path=cfg_path,
    )
    upsert_profile(
        ProfileConfig(
            name="uat-oidc-mode",
            env_file=str(uat_env),
            auth_mode="oidc",
        ),
        path=cfg_path,
    )
    upsert_profile(
        ProfileConfig(
            name="sim-profile",
            auth_mode="sim",
            base_url="https://edc.sim.imednetapi.com",
        ),
        path=cfg_path,
    )
    upsert_profile(
        ProfileConfig(
            name="custom-shell-only",
            api_key_env="CUSTOM_UAT_API",  # pragma: allowlist secret
            security_key_env="CUSTOM_UAT_SEC",  # pragma: allowlist secret
        ),
        path=cfg_path,
    )
    upsert_profile(
        ProfileConfig(
            name="vault-filtered-oidc",
            auth_mode="oidc",
        ),
        path=cfg_path,
    )
    EncryptedFileCredentialStore(
        path=vault_path, key=fernet_key, profile="vault-filtered-oidc"
    ).set_credentials(
        Credentials(
            api_key="vault-api-ignored",  # pragma: allowlist secret
            security_key="vault-sec-ignored",  # pragma: allowlist secret
        )
    )

    # 1. api-key mode: reads custom *_env and base_url from env_file, drops OIDC token and OIDC verification
    with dotenv_fallback_context(
        {
            "IMEDNET_API_KEY": "cwd-dotenv-api",  # pragma: allowlist secret
            "IMEDNET_SECURITY_KEY": "cwd-dotenv-sec",  # pragma: allowlist secret
            "IMEDNET_BASE_URL": "https://cwd-dotenv.example",
        }
    ):
        cfg_api = load_config(profile="uat-api-mode")
        assert cfg_api.api_key == "envfile-api-val"  # pragma: allowlist secret
        assert cfg_api.security_key == "envfile-sec-val"  # pragma: allowlist secret
        assert cfg_api.oidc_token is None
        assert cfg_api.base_url == "https://edc.uat-envfile.imednetapi.com"
        assert cfg_api.oidc_verification is None
        assert cfg_api.simulation_mode is False
        assert "CUSTOM_UAT_API" not in os.environ
        assert "IMEDNET_OIDC_TOKEN" not in os.environ

    # 2. oidc mode: reads OIDC token, base_url, and OIDC verification (including leeway) from env_file
    cfg_oidc = load_config(profile="uat-oidc-mode")
    assert cfg_oidc.api_key is None
    assert cfg_oidc.security_key is None
    assert cfg_oidc.oidc_token == "envfile-oidc-val"  # pragma: allowlist secret
    assert cfg_oidc.base_url == "https://edc.uat-envfile.imednetapi.com"
    assert cfg_oidc.oidc_verification == OIDCVerificationConfig(
        issuer="https://idp.uat.example",
        audience="imednet-uat",
        algorithms=("RS256", "ES256"),
        public_key="envfile-pubkey-pem",  # pragma: allowlist secret
        leeway=15.5,
    )
    assert "IMEDNET_OIDC_ISSUER" not in os.environ

    # 3. auth_mode = "sim" maps to simulation_mode = True
    cfg_sim = load_config(profile="sim-profile")
    assert cfg_sim.simulation_mode is True
    assert cfg_sim.api_key == "simulated_api_key"  # pragma: allowlist secret
    assert cfg_sim.security_key == "simulated_security_key"  # pragma: allowlist secret
    assert cfg_sim.base_url == "https://edc.sim.imednetapi.com"

    # 4. auth_mode = "oidc" filters out API keys in persistent store and raises clear ConfigurationError
    with pytest.raises(ConfigurationError, match="OIDC token is required"):
        load_config(profile="vault-filtered-oidc")

    # 5. Custom *_env resolved from os.environ when env_file is not set
    monkeypatch.setenv("CUSTOM_UAT_API", "shell-custom-api")
    monkeypatch.setenv("CUSTOM_UAT_SEC", "shell-custom-sec")
    cfg_custom_shell = load_config(profile="custom-shell-only")
    assert cfg_custom_shell.api_key == "shell-custom-api"  # pragma: allowlist secret
    assert cfg_custom_shell.security_key == "shell-custom-sec"  # pragma: allowlist secret

    # 6. Shell IMEDNET_OIDC_TOKEN is ignored when profile auth_mode="api-key", allowing env_file fallback
    monkeypatch.setenv("IMEDNET_OIDC_TOKEN", "shell-oidc-filtered-out")
    cfg_api_under_shell_oidc = load_config(profile="uat-api-mode")
    assert cfg_api_under_shell_oidc.api_key == "envfile-api-val"  # pragma: allowlist secret
    assert cfg_api_under_shell_oidc.security_key == "envfile-sec-val"  # pragma: allowlist secret
    assert cfg_api_under_shell_oidc.oidc_token is None


def test_load_config_profile_env_file_errors_and_no_partial_tier_mixing(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """load_config raises ConfigurationError on missing/unreadable env_file and never mixes partial tiers."""
    from unittest.mock import patch

    from imednet.errors import ConfigurationError
    from imednet.profiles import CONFIG_FILE_ENV, ProfileConfig, upsert_profile

    for var in (
        "IMEDNET_API_KEY",
        "IMEDNET_SECURITY_KEY",
        "IMEDNET_OIDC_TOKEN",
        "PARTIAL_API_KEY",
        "PARTIAL_SEC_KEY",
    ):
        monkeypatch.delenv(var, raising=False)

    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "none")

    missing_env = tmp_path / "does-not-exist.env"
    upsert_profile(
        ProfileConfig(name="missing-env", env_file=str(missing_env)),
        path=cfg_path,
    )
    with pytest.raises(ConfigurationError, match="env_file does not exist"):
        load_config(profile="missing-env")

    # Directory path passed as env_file raises ConfigurationError
    env_dir = tmp_path / "dir-as-env"
    env_dir.mkdir()
    upsert_profile(
        ProfileConfig(name="dir-env", env_file=str(env_dir)),
        path=cfg_path,
    )
    with pytest.raises(ConfigurationError, match="not a regular file"):
        load_config(profile="dir-env")

    # Unreadable env_file raises ConfigurationError without leaking contents
    unreadable_env = tmp_path / "secret.env"
    secret_val = "never-leak-this-secret-value"  # pragma: allowlist secret
    unreadable_env.write_text(f"IMEDNET_API_KEY={secret_val}\n", encoding="utf-8")
    upsert_profile(
        ProfileConfig(name="unreadable-env", env_file=str(unreadable_env)),
        path=cfg_path,
    )
    with patch("dotenv.dotenv_values", side_effect=PermissionError(secret_val)):
        with pytest.raises(ConfigurationError, match="Failed to read profile env_file") as exc_info:
            load_config(profile="unreadable-env")
        assert secret_val not in str(exc_info.value)

    # Partial credentials in env_file NEVER mix with os.environ
    partial_env = tmp_path / "partial.env"
    partial_env.write_text(
        "PARTIAL_API_KEY=only-api-in-file\n",  # pragma: allowlist secret
        encoding="utf-8",
    )
    monkeypatch.setenv("PARTIAL_SEC_KEY", "sec-in-shell-must-not-mix")
    upsert_profile(
        ProfileConfig(
            name="partial-file",
            env_file=str(partial_env),
            api_key_env="PARTIAL_API_KEY",  # pragma: allowlist secret
            security_key_env="PARTIAL_SEC_KEY",  # pragma: allowlist secret
        ),
        path=cfg_path,
    )
    with pytest.raises(ConfigurationError, match="Security key is required"):
        load_config(profile="partial-file")
