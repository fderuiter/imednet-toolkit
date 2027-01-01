"""Unit tests for named profile resolution, credential safety, and atomic session state."""

from __future__ import annotations

import argparse
import os
import stat
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from imednet.auth.credentials import Credentials, MemoryCredentialStore
from imednet.cli.decorators import redact_cli_secrets
from imednet.cli.utils.args import add_study_key_args, resolve_study_key
from imednet.cli.utils.profiles import (
    AUTH_MODE_API_KEY,
    AUTH_MODE_OIDC,
    AUTH_MODE_SIM,
    PROFILES_FILE_ENV,
    SESSION_FILE_ENV,
    ProfileSpec,
    SessionState,
    SessionStateStore,
    _read_dotenv_file,
    build_profile_sdk,
    infer_auth_mode,
    infer_environment_tier,
    load_profile_registry,
    resolve_profile_config,
)
from imednet.config import Config
from imednet.errors import ConfigurationError


def test_load_profile_registry_missing_file_returns_empty(tmp_path: Path) -> None:
    """Missing profiles.toml is opt-in and returns an empty registry."""
    missing = tmp_path / "profiles.toml"
    reg = load_profile_registry(missing)
    assert reg.profiles == {}
    assert reg.default_profile is None
    assert reg.source_path == missing


def test_load_profile_registry_parses_metadata(tmp_path: Path) -> None:
    """Valid profiles.toml parses base_url, tier, auth_mode, default_study, and env refs."""
    cfg_file = tmp_path / "profiles.toml"
    cfg_file.write_text(
        """
default_profile = "uat"

[profiles.uat]
base_url = "https://uat.imednetapi.com"
environment = "UAT"
auth_mode = "oidc"
default_study = "STUDY-UAT-01"
oidc_token_env = "UAT_TOKEN"

[profiles.prod]
base_url = "https://api.imednet.com"
auth_mode = "api_key"
api_key_env = "PROD_API_KEY"  # pragma: allowlist secret
security_key_env = "PROD_SEC_KEY"

[profiles.sim]
simulation = true
""",
        encoding="utf-8",
    )
    reg = load_profile_registry(cfg_file)
    assert reg.default_profile == "uat"
    assert reg.names() == ("uat", "prod", "sim")

    uat = reg.get("uat")
    assert uat is not None
    assert uat.resolved_tier == "UAT"
    assert uat.resolved_auth_mode == AUTH_MODE_OIDC
    assert uat.default_study == "STUDY-UAT-01"

    prod = reg.get("prod")
    assert prod is not None
    assert prod.resolved_tier == "PROD"
    assert prod.resolved_auth_mode == AUTH_MODE_API_KEY

    sim = reg.get("sim")
    assert sim is not None
    assert sim.resolved_tier == "SIM"
    assert sim.resolved_auth_mode == AUTH_MODE_SIM


@pytest.mark.parametrize(
    "forbidden_key",
    ["api_key", "security_key", "oidc_token", "password", "token", "secret"],
)
def test_load_profile_registry_rejects_plaintext_secrets(
    tmp_path: Path,
    forbidden_key: str,
) -> None:
    """Plaintext secret keys in profiles.toml must raise ConfigurationError."""
    cfg_file = tmp_path / "profiles.toml"
    cfg_file.write_text(
        f"""
[profiles.bad]
base_url = "https://uat.imednetapi.com"
{forbidden_key} = "not-allowed"
""",
        encoding="utf-8",
    )
    with pytest.raises(ConfigurationError, match="must not store plaintext secret"):
        load_profile_registry(cfg_file)


def test_resolve_profile_config_uses_credential_source_env_and_dotenv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Profile resolver reads CredentialSource first, then profile env_file, then os.environ."""
    env_file = tmp_path / "uat.env"
    env_file.write_text(
        "UAT_OIDC_TOKEN=from-dotenv-token\n",  # pragma: allowlist secret
        encoding="utf-8",
    )
    monkeypatch.delenv("UAT_OIDC_TOKEN", raising=False)
    monkeypatch.delenv("IMEDNET_OIDC_TOKEN", raising=False)
    monkeypatch.delenv("IMEDNET_API_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_SECURITY_KEY", raising=False)

    profile = ProfileSpec(
        name="uat",
        base_url="https://uat.imednetapi.com",
        environment="UAT",
        auth_mode=AUTH_MODE_OIDC,
        env_file=str(env_file),
        oidc_token_env="UAT_OIDC_TOKEN",
    )

    # 1. Reads from profile env_file when CredentialSource and env var absent
    cfg_dotenv = resolve_profile_config(profile)
    assert cfg_dotenv.oidc_token == "from-dotenv-token"  # noqa: S105
    assert cfg_dotenv.base_url == "https://uat.imednetapi.com"
    assert "UAT_OIDC_TOKEN" not in os.environ

    # 2. Profile env_file takes precedence over ambient os.environ
    monkeypatch.setenv("UAT_OIDC_TOKEN", "from-env-token")
    cfg_env_file_wins = resolve_profile_config(profile)
    assert cfg_env_file_wins.oidc_token == "from-dotenv-token"  # noqa: S105

    # 3. Profile without env_file falls back to os.environ
    env_only_profile = ProfileSpec(
        name="uat-env-only",
        base_url="https://uat.imednetapi.com",
        environment="UAT",
        auth_mode=AUTH_MODE_OIDC,
        oidc_token_env="UAT_OIDC_TOKEN",
    )
    cfg_env = resolve_profile_config(env_only_profile)
    assert cfg_env.oidc_token == "from-env-token"  # noqa: S105

    # 4. CredentialSource overrides both env_file and environment variable
    store = MemoryCredentialStore(Credentials(oidc_token="from-source-token"))
    cfg_source = resolve_profile_config(profile, credential_source=store)
    assert cfg_source.oidc_token == "from-source-token"  # noqa: S105

    # 5. build_profile_sdk constructs a working simulation SDK when simulation_override=True
    with build_profile_sdk(profile, simulation_override=True) as sim_sdk:
        assert sim_sdk.config.simulation_mode is True


def test_resolve_profile_config_uat_api_key_isolates_ambient_prod_vars(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """UAT API-key profile with env_file ignores ambient prod credentials and clears oidc_token."""
    uat_env = tmp_path / "uat.env"
    uat_env.write_text(
        "IMEDNET_API_KEY=uat-api-key-val\n"  # pragma: allowlist secret
        "IMEDNET_SECURITY_KEY=uat-sec-key-val\n",  # pragma: allowlist secret
        encoding="utf-8",
    )
    monkeypatch.setenv("IMEDNET_API_KEY", "prod-api-key-val")  # pragma: allowlist secret
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "prod-sec-key-val")  # pragma: allowlist secret
    monkeypatch.setenv("IMEDNET_OIDC_TOKEN", "prod-oidc-token-val")  # pragma: allowlist secret
    monkeypatch.setenv("IMEDNET_BASE_URL", "https://prod.imednet.com")

    profile = ProfileSpec(
        name="uat",
        base_url="https://uat.imednetapi.com",
        environment="UAT",
        auth_mode=AUTH_MODE_API_KEY,
        env_file=str(uat_env),
    )

    cfg = resolve_profile_config(profile)
    assert cfg.api_key == "uat-api-key-val"  # pragma: allowlist secret
    assert cfg.security_key == "uat-sec-key-val"
    assert cfg.oidc_token is None
    assert cfg.base_url == "https://uat.imednetapi.com"
    assert os.environ["IMEDNET_API_KEY"] == "prod-api-key-val"  # pragma: allowlist secret
    assert os.environ["IMEDNET_SECURITY_KEY"] == "prod-sec-key-val"
    assert os.environ["IMEDNET_OIDC_TOKEN"] == "prod-oidc-token-val"


def test_resolve_profile_config_unset_custom_api_key_env_raises_under_ambient_vars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unset custom api_key_env raises ConfigurationError instead of falling back to IMEDNET_API_KEY."""
    monkeypatch.setenv("IMEDNET_API_KEY", "prod-api-key-val")  # pragma: allowlist secret
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "prod-sec-key-val")  # pragma: allowlist secret
    monkeypatch.delenv("UAT_CUSTOM_API_KEY", raising=False)
    monkeypatch.setenv("UAT_CUSTOM_SEC_KEY", "uat-custom-sec-val")  # pragma: allowlist secret

    profile = ProfileSpec(
        name="uat",
        base_url="https://uat.imednetapi.com",
        environment="UAT",
        auth_mode=AUTH_MODE_API_KEY,
        api_key_env="UAT_CUSTOM_API_KEY",  # pragma: allowlist secret
        security_key_env="UAT_CUSTOM_SEC_KEY",
    )

    with pytest.raises(ConfigurationError, match="API key is required"):
        resolve_profile_config(profile)


def test_resolve_profile_config_oidc_mode_clears_ambient_api_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AUTH_MODE_OIDC profile keeps api_key and security_key as None under ambient IMEDNET_* vars."""
    monkeypatch.setenv("IMEDNET_API_KEY", "prod-api-key-val")  # pragma: allowlist secret
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "prod-sec-key-val")  # pragma: allowlist secret
    monkeypatch.setenv("UAT_OIDC_TOKEN", "uat-oidc-only-token")  # pragma: allowlist secret

    profile = ProfileSpec(
        name="uat-oidc",
        base_url="https://uat.imednetapi.com",
        environment="UAT",
        auth_mode=AUTH_MODE_OIDC,
        oidc_token_env="UAT_OIDC_TOKEN",
    )

    cfg = resolve_profile_config(profile)
    assert cfg.oidc_token == "uat-oidc-only-token"  # noqa: S105
    assert cfg.api_key is None
    assert cfg.security_key is None


def test_resolve_profile_config_explicit_env_file_ignores_cwd_dotenv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Profiles with an explicit env_file must not inherit keys from a CWD .env file."""
    cwd_dotenv = tmp_path / ".env"
    cwd_dotenv.write_text(
        "IMEDNET_API_KEY=cwd-api-key\n"  # pragma: allowlist secret
        "IMEDNET_SECURITY_KEY=cwd-sec-key\n"  # pragma: allowlist secret
        "IMEDNET_BASE_URL=https://cwd.imednet.com\n",
        encoding="utf-8",
    )
    uat_env = tmp_path / "uat.env"
    uat_env.write_text(
        "IMEDNET_API_KEY=uat-only-api-key\n",  # pragma: allowlist secret
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("IMEDNET_API_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_SECURITY_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_OIDC_TOKEN", raising=False)
    monkeypatch.delenv("IMEDNET_BASE_URL", raising=False)

    profile = ProfileSpec(
        name="uat",
        base_url="https://uat.imednetapi.com",
        environment="UAT",
        auth_mode=AUTH_MODE_API_KEY,
        env_file=str(uat_env),
    )

    with pytest.raises(ConfigurationError, match="Security key is required"):
        resolve_profile_config(profile)


def test_resolve_profile_config_simulation_ignores_ambient_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Simulation profile resolution does not inherit ambient IMEDNET_* credentials or base URL."""
    monkeypatch.setenv("IMEDNET_API_KEY", "prod-api-key-val")  # pragma: allowlist secret
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "prod-sec-key-val")  # pragma: allowlist secret
    monkeypatch.setenv("IMEDNET_OIDC_TOKEN", "prod-oidc-token-val")  # pragma: allowlist secret
    monkeypatch.setenv("IMEDNET_BASE_URL", "https://prod.imednet.com")

    profile = ProfileSpec(name="sim", simulation=True)
    cfg = resolve_profile_config(profile)
    assert cfg.simulation_mode is True
    assert cfg.api_key == "simulated_api_key"  # pragma: allowlist secret
    assert cfg.security_key == "simulated_security_key"
    assert cfg.oidc_token is None
    assert cfg.base_url is None


def test_read_dotenv_file_explicit_path_raises_when_missing_dotenv_or_unreadable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit env_file raises ConfigurationError when python-dotenv is missing or parsing fails."""
    env_file = tmp_path / "uat.env"
    env_file.write_text("UAT_API_KEY=val\n", encoding="utf-8")

    # 1. Missing python-dotenv raises ConfigurationError for explicit path, {} for None
    monkeypatch.setitem(sys.modules, "dotenv", None)
    with pytest.raises(ConfigurationError, match="python-dotenv is not available"):
        _read_dotenv_file(env_file)
    assert _read_dotenv_file(None) == {}

    # 2. Unreadable/parse error raises ConfigurationError for explicit path, {} for None
    monkeypatch.undo()
    with patch("dotenv.dotenv_values", side_effect=PermissionError("denied")):
        with pytest.raises(ConfigurationError, match="Failed to read profile env_file"):
            _read_dotenv_file(env_file)
        assert _read_dotenv_file(None) == {}


def test_redact_cli_secrets_masks_custom_profile_env_vars_and_sdk_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """redact_cli_secrets dynamically masks custom *_env profile values and active sdk.config."""
    profiles_file = tmp_path / "profiles.toml"
    profiles_file.write_text(
        """
[profiles.uat]
base_url = "https://uat.imednetapi.com"
auth_mode = "api_key"
api_key_env = "CUSTOM_UAT_API_KEY"  # pragma: allowlist secret
security_key_env = "CUSTOM_UAT_SEC_KEY"

[profiles.staging]
base_url = "https://staging.imednetapi.com"
auth_mode = "oidc"
oidc_token_env = "CUSTOM_STAGING_OIDC"
""",
        encoding="utf-8",
    )
    monkeypatch.setenv(PROFILES_FILE_ENV, str(profiles_file))
    monkeypatch.setenv("CUSTOM_UAT_API_KEY", "secret-uat-api-999")  # pragma: allowlist secret
    monkeypatch.setenv("CUSTOM_UAT_SEC_KEY", "secret-uat-sec-888")  # pragma: allowlist secret
    monkeypatch.setenv("CUSTOM_STAGING_OIDC", "secret-staging-oidc-777")  # pragma: allowlist secret

    raw = (
        "Failed auth with secret-uat-api-999 / secret-uat-sec-888 and oidc secret-staging-oidc-777"
    )
    redacted = redact_cli_secrets(raw)
    assert "secret-uat-api-999" not in redacted
    assert "secret-uat-sec-888" not in redacted
    assert "secret-staging-oidc-777" not in redacted
    assert redacted.count("********") >= 3

    class _DummySDK:
        config = Config(
            api_key="sdk-config-api-secret",  # pragma: allowlist secret
            security_key="sdk-config-sec-secret",  # pragma: allowlist secret
            oidc_token="sdk-config-oidc-secret",  # pragma: allowlist secret
            base_url="https://uat.imednetapi.com",
        )

    sdk_msg = redact_cli_secrets(
        "SDK error sdk-config-api-secret sdk-config-sec-secret sdk-config-oidc-secret",
        sdk=_DummySDK(),
    )
    assert "sdk-config-api-secret" not in sdk_msg
    assert "sdk-config-sec-secret" not in sdk_msg
    assert "sdk-config-oidc-secret" not in sdk_msg
    assert sdk_msg.count("********") >= 3


def test_build_profile_sdk_registers_env_file_secrets_for_error_redaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Initialization errors in build_profile_sdk never expose env_file credentials via redact_cli_secrets."""
    uat_env = tmp_path / "uat.env"
    uat_env.write_text(
        "UAT_FILE_API=envfile-secret-alpha\n"  # pragma: allowlist secret
        "UAT_FILE_SEC=envfile-secret-beta\n",  # pragma: allowlist secret
        encoding="utf-8",
    )
    monkeypatch.delenv("UAT_FILE_API", raising=False)
    monkeypatch.delenv("UAT_FILE_SEC", raising=False)

    profile = ProfileSpec(
        name="uat",
        base_url="https://uat.imednetapi.com",
        environment="UAT",
        auth_mode=AUTH_MODE_API_KEY,
        env_file=str(uat_env),
        api_key_env="UAT_FILE_API",  # pragma: allowlist secret
        security_key_env="UAT_FILE_SEC",
    )

    with patch(
        "imednet.sdk.ImednetSDK",
        side_effect=RuntimeError("boom envfile-secret-alpha envfile-secret-beta"),
    ):
        with pytest.raises(RuntimeError) as exc_info:
            build_profile_sdk(profile)
        sanitized = redact_cli_secrets(str(exc_info.value))
        assert "envfile-secret-alpha" not in sanitized
        assert "envfile-secret-beta" not in sanitized
        assert "********" in sanitized


def test_infer_environment_tier_and_auth_mode() -> None:
    """Verify tier classification and auth mode inference across endpoints."""
    assert infer_environment_tier("https://uat.imednetapi.com") == "UAT"
    assert infer_environment_tier("https://staging.imednetapi.com") == "STAGING"
    assert infer_environment_tier("https://developer.imednet.com") == "PROD"
    assert infer_environment_tier("https://api.imednet.com", simulation=True) == "SIM"
    assert infer_auth_mode(simulation=True) == AUTH_MODE_SIM
    assert infer_auth_mode(oidc_token="tok") == AUTH_MODE_OIDC
    assert infer_auth_mode(api_key="k", security_key="s") == AUTH_MODE_API_KEY


def test_session_state_store_atomic_0600_and_no_phi_or_secrets(tmp_path: Path) -> None:
    """SessionStateStore writes atomically with 0600 permissions and validates tokens."""
    state_path = tmp_path / "state" / "session.json"
    store = SessionStateStore(state_path)

    store.record_active_study("uat", "STUDY-UAT-01")
    store.record_batches("uat", "STUDY-UAT-01", ["BATCH-1", "../bad", "BATCH-2"])
    store.record_active_study("prod", "STUDY-PROD-99")

    assert state_path.exists()
    if os.name != "nt":
        mode = stat.S_IMODE(state_path.stat().st_mode)
        assert mode == 0o600

    loaded = store.load()
    assert loaded.active_profile == "prod"
    assert loaded.study_for("uat") == "STUDY-UAT-01"
    assert loaded.study_for("prod") == "STUDY-PROD-99"
    assert loaded.batches_for("uat", "STUDY-UAT-01") == ["BATCH-1", "BATCH-2"]

    raw_json = state_path.read_text(encoding="utf-8")
    assert "api_key" not in raw_json
    assert "security_key" not in raw_json
    assert "oidc_token" not in raw_json
    assert "../bad" not in raw_json

    # Overwriting state cleanly updates without leaving temp files
    store.save(SessionState(active_profile="uat", study_by_profile={"uat": "STUDY-UAT-02"}))
    assert store.resolve_study_key("uat") == "STUDY-UAT-02"
    tmp_leftovers = list(state_path.parent.glob(".session-*.tmp"))
    assert tmp_leftovers == []


def test_session_state_store_clear_and_remove_noop_when_missing(tmp_path: Path) -> None:
    """Clear and remove helpers are no-ops and do not create session.json when absent."""
    state_path = tmp_path / "missing" / "session.json"
    store = SessionStateStore(state_path)

    assert store.clear_active_profile() is None
    assert store.clear_active_study() is None
    assert store.clear_active_study("uat") is None
    assert store.remove_profile("uat") is False
    assert store.remove_profile("   ") is False
    assert not state_path.exists()
    assert not state_path.parent.exists()


def test_session_state_store_clear_and_remove_atomic_0600_and_isolation(tmp_path: Path) -> None:
    """clear_active_study, clear_active_profile, and remove_profile isolate profiles with 0600."""
    state_path = tmp_path / "state" / "session.json"
    store = SessionStateStore(state_path)

    store.record_active_study("default", "STUDY-DEF-01")
    store.record_active_study("prod", "STUDY-PROD-01")
    store.record_batches("prod", "STUDY-PROD-01", ["B-PROD-1"])
    store.record_active_study("uat", "STUDY-UAT-01")
    store.record_batches("uat", "STUDY-UAT-01", ["B-UAT-1"])

    # 1. Clear single profile study without touching other profiles, batches, or active_profile
    assert store.clear_active_study("uat") == "STUDY-UAT-01"
    assert store.clear_active_study("uat") is None
    loaded = store.load()
    assert loaded.active_profile == "uat"
    assert loaded.study_for("uat") is None
    assert loaded.study_for("prod") == "STUDY-PROD-01"
    assert loaded.study_for("default") == "STUDY-DEF-01"
    assert loaded.batches_for("uat", "STUDY-UAT-01") == ["B-UAT-1"]
    assert loaded.batches_for("prod", "STUDY-PROD-01") == ["B-PROD-1"]
    if os.name != "nt":
        assert stat.S_IMODE(state_path.stat().st_mode) == 0o600
    assert list(state_path.parent.glob(".session-*.tmp")) == []

    # 2. Clear unprofiled (default) study without touching named profiles
    assert store.clear_active_study(None) == "STUDY-DEF-01"
    assert store.clear_active_study(None) is None
    assert store.load().study_for("default") is None
    assert store.load().study_for("prod") == "STUDY-PROD-01"

    # 3. Clear active_profile without deleting saved studies or batches
    assert store.clear_active_profile() == "uat"
    assert store.clear_active_profile() is None
    loaded_after_clear = store.load()
    assert loaded_after_clear.active_profile is None
    assert loaded_after_clear.study_for("prod") == "STUDY-PROD-01"
    assert loaded_after_clear.batches_for("uat", "STUDY-UAT-01") == ["B-UAT-1"]
    if os.name != "nt":
        assert stat.S_IMODE(state_path.stat().st_mode) == 0o600

    # 4. Remove inactive profile removes its batches while leaving prod active/intact
    store.record_active_profile("prod")
    assert store.remove_profile("uat") is True
    assert store.remove_profile("uat") is False
    assert store.remove_profile("   ") is False
    loaded_after_rm_uat = store.load()
    assert loaded_after_rm_uat.active_profile == "prod"
    assert "uat" not in loaded_after_rm_uat.batches_by_profile
    assert loaded_after_rm_uat.study_for("prod") == "STUDY-PROD-01"
    assert loaded_after_rm_uat.batches_for("prod", "STUDY-PROD-01") == ["B-PROD-1"]

    # 5. Remove active profile clears active_profile, study_by_profile, and batches_by_profile
    assert store.remove_profile("prod") is True
    assert store.remove_profile("prod") is False
    loaded_final = store.load()
    assert loaded_final.active_profile is None
    assert loaded_final.study_by_profile == {}
    assert loaded_final.batches_by_profile == {}
    if os.name != "nt":
        assert stat.S_IMODE(state_path.stat().st_mode) == 0o600
    assert list(state_path.parent.glob(".session-*.tmp")) == []


def test_resolve_study_key_precedence_with_session_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CLI flags > IMEDNET_STUDY_KEY > persisted session state."""
    session_path = tmp_path / "session.json"
    monkeypatch.setenv(SESSION_FILE_ENV, str(session_path))
    monkeypatch.delenv("IMEDNET_STUDY_KEY", raising=False)
    monkeypatch.delenv(PROFILES_FILE_ENV, raising=False)

    SessionStateStore(session_path).record_active_study("default", "STUDY-SESSION")

    parser = argparse.ArgumentParser()
    add_study_key_args(parser)

    # 1. Falls back to persisted session state when CLI flag and env var omitted
    args_session = parser.parse_args([])
    assert resolve_study_key(parser, args_session, required=False) == "STUDY-SESSION"

    # 2. IMEDNET_STUDY_KEY overrides persisted session state
    monkeypatch.setenv("IMEDNET_STUDY_KEY", "STUDY-ENV")
    args_env = parser.parse_args([])
    assert resolve_study_key(parser, args_env, required=False) == "STUDY-ENV"

    # 3. Explicit --study-key overrides both IMEDNET_STUDY_KEY and session state
    args_flag = parser.parse_args(["--study-key", "STUDY-CLI"])
    assert resolve_study_key(parser, args_flag, required=False) == "STUDY-CLI"


def test_resolve_profile_config_isolated_from_persistent_vault_unless_passed_explicitly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Named profile resolution ignores ambient persistent CredentialStore unless passed as credential_source."""
    from cryptography.fernet import Fernet

    from imednet.auth.stores import EncryptedFileCredentialStore

    vault_path = tmp_path / "prod_vault.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    store = EncryptedFileCredentialStore(path=vault_path, key=fernet_key)
    store.set_credentials(
        Credentials(
            api_key="prod-vault-api-secret",  # pragma: allowlist secret
            security_key="prod-vault-sec-secret",  # pragma: allowlist secret
        )
    )
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(vault_path))
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)
    monkeypatch.delenv("UAT_ISOLATED_API", raising=False)
    monkeypatch.delenv("UAT_ISOLATED_SEC", raising=False)

    profile = ProfileSpec(
        name="uat",
        base_url="https://uat.imednetapi.com",
        environment="UAT",
        auth_mode=AUTH_MODE_API_KEY,
        api_key_env="UAT_ISOLATED_API",  # pragma: allowlist secret
        security_key_env="UAT_ISOLATED_SEC",
    )

    with pytest.raises(ConfigurationError):
        resolve_profile_config(profile)

    explicit_cfg = resolve_profile_config(profile, credential_source=store)
    assert explicit_cfg.api_key == "prod-vault-api-secret"  # pragma: allowlist secret
    assert explicit_cfg.security_key == "prod-vault-sec-secret"  # pragma: allowlist secret


def test_sanitize_cli_arg_error_masks_vault_and_custom_profile_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_sanitize_cli_arg_error scrubs both main vault env vars and dynamic profile *_env vars."""
    from imednet.cli._redaction import register_cli_secret_env_vars
    from imednet.cli.utils.args import _sanitize_cli_arg_error

    register_cli_secret_env_vars("CUSTOM_ARG_API_KEY")
    monkeypatch.setenv("IMEDNET_VAULT_PASSPHRASE", "vault-pass-987654")
    monkeypatch.setenv("CUSTOM_ARG_API_KEY", "custom-arg-secret-123456")

    sanitized = _sanitize_cli_arg_error(
        "Invalid filter using vault-pass-987654 and custom-arg-secret-123456"
    )
    assert "vault-pass-987654" not in sanitized
    assert "custom-arg-secret-123456" not in sanitized
    assert sanitized.count("********") >= 2


def test_extract_config_secrets_skips_simulation_placeholders() -> None:
    """_extract_config_secrets skips simulation placeholder credentials when simulation_mode is True."""
    from imednet.cli._redaction import _extract_config_secrets
    from imednet.config import Config

    sim_cfg = Config(
        api_key="simulated_api_key",  # pragma: allowlist secret
        security_key="simulated_security_key",  # pragma: allowlist secret
        simulation_mode=True,
    )
    assert _extract_config_secrets(sim_cfg) == []

    live_cfg = Config(
        api_key="live-api-secret",  # pragma: allowlist secret
        security_key="live-sec-secret",  # pragma: allowlist secret
        simulation_mode=False,
    )
    assert _extract_config_secrets(live_cfg) == ["live-api-secret", "live-sec-secret"]


def test_load_profile_registry_reads_canonical_config_toml_and_adapts_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """load_profile_registry() reads config.toml canonically with zero deprecation warnings."""
    from imednet.profiles import CONFIG_FILE_ENV, ProfileConfig, upsert_profile

    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv(PROFILES_FILE_ENV, str(tmp_path / "missing-profiles.toml"))

    upsert_profile(
        ProfileConfig(
            name="demo",
            simulation_mode=True,
            study_key="DEMO-STUDY",
        ),
        activate=True,
        path=cfg_path,
    )
    upsert_profile(
        ProfileConfig(
            name="uat",
            base_url="https://edc.uat.imednetapi.com",
            environment="UAT",
            auth_mode="oidc",
            study_key="UAT-STUDY",
            oidc_token_env="UAT_OIDC_TOKEN",
            oidc_issuer="https://idp.example.org",
            oidc_algorithms=("RS256",),
        ),
        path=cfg_path,
    )

    reg = load_profile_registry()
    _, err = capsys.readouterr()
    assert err == ""
    assert reg.source_path == cfg_path
    assert reg.default_profile == "demo"
    assert set(reg.names()) == {"demo", "uat"}

    demo = reg.get("demo")
    assert demo is not None
    assert demo.simulation is True
    assert demo.resolved_tier == "SIM"
    assert demo.resolved_auth_mode == AUTH_MODE_SIM
    assert demo.default_study == "DEMO-STUDY"
    assert demo.config_source_path == cfg_path

    uat = reg.get("uat")
    assert uat is not None
    assert uat.resolved_tier == "UAT"
    assert uat.resolved_auth_mode == AUTH_MODE_OIDC
    assert uat.oidc_token_env == "UAT_OIDC_TOKEN"  # noqa: S105
    assert uat.oidc_issuer == "https://idp.example.org"
    assert uat.oidc_algorithms == ("RS256",)


def test_load_profile_registry_legacy_fallback_warns_and_config_toml_takes_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Legacy profiles.toml falls back with deprecation notice while config.toml takes precedence."""
    from imednet.profiles import CONFIG_FILE_ENV, ProfileConfig, upsert_profile

    cfg_path = tmp_path / "config.toml"
    legacy_path = tmp_path / "profiles.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv(PROFILES_FILE_ENV, str(legacy_path))

    upsert_profile(
        ProfileConfig(
            name="shared",
            base_url="https://canonical.uat.imednetapi.com",
            study_key="CANONICAL-STUDY",
        ),
        activate=True,
        path=cfg_path,
    )
    legacy_path.write_text(
        """
default_profile = "legacy-only"

[profiles.shared]
base_url = "https://legacy.uat.imednetapi.com"
default_study = "LEGACY-STUDY"

[profiles.legacy-only]
base_url = "https://staging.imednetapi.com"
environment = "STAGING"
""",
        encoding="utf-8",
    )

    with pytest.warns(DeprecationWarning, match="deprecated"):
        reg = load_profile_registry()
    _, err = capsys.readouterr()
    assert "deprecated" in err.lower()
    assert "imednet profile add" in err

    assert reg.default_profile == "shared"
    shared = reg.get("shared")
    assert shared is not None
    assert shared.base_url == "https://canonical.uat.imednetapi.com"
    assert shared.default_study == "CANONICAL-STUDY"

    legacy_only = reg.get("legacy-only")
    assert legacy_only is not None
    assert legacy_only.resolved_tier == "STAGING"
    assert legacy_only.config_source_path is None


def test_resolve_profile_config_uses_config_toml_credentials_and_redacts_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Legacy config.toml plaintext credentials resolve with deprecation warning and are masked."""
    from imednet.profiles import CONFIG_FILE_ENV

    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv(PROFILES_FILE_ENV, str(tmp_path / "missing-profiles.toml"))
    monkeypatch.delenv("IMEDNET_API_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_SECURITY_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_OIDC_TOKEN", raising=False)

    cfg_path.write_text(
        """
[profiles.uat-keys]
base_url = "https://edc.uat.imednetapi.com"
api_key = "cfg-secret-api-111"  # pragma: allowlist secret
security_key = "cfg-secret-sec-222"
study_key = "UAT-STUDY"
timeout = 45.0
strict_mode = true
result_resolution_policy = "always"
""",
        encoding="utf-8",
    )

    with pytest.warns(DeprecationWarning, match="deprecated plaintext credentials"):
        reg = load_profile_registry()
    spec = reg.get("uat-keys")
    assert spec is not None
    assert "cfg-secret-api-111" not in repr(spec)
    assert "cfg-secret-sec-222" not in repr(spec)

    with pytest.warns(DeprecationWarning, match="deprecated plaintext credentials"):
        cfg = resolve_profile_config(spec)
    assert cfg.api_key == "cfg-secret-api-111"  # pragma: allowlist secret
    assert cfg.security_key == "cfg-secret-sec-222"  # pragma: allowlist secret
    assert cfg.timeout == 45.0
    assert cfg.strict_mode is True
    assert cfg.result_resolution_policy.value == "always"
    assert cfg.default_study_key == "UAT-STUDY"

    with pytest.warns(DeprecationWarning, match="deprecated plaintext credentials"):
        redacted = redact_cli_secrets("Error with cfg-secret-api-111 and cfg-secret-sec-222")
    assert "cfg-secret-api-111" not in redacted
    assert "cfg-secret-sec-222" not in redacted
    assert redacted.count("********") >= 2


def test_resolve_profile_config_falls_back_to_v2_vault_with_strict_profile_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """resolve_profile_config resolves profile-scoped v2 vault creds without leaking default/other profiles."""
    from cryptography.fernet import Fernet

    from imednet.auth.stores import EncryptedFileCredentialStore
    from imednet.profiles import CONFIG_FILE_ENV, ProfileConfig, upsert_profile

    cfg_path = tmp_path / "config.toml"
    vault_path = tmp_path / "multi_profile_vault.enc"
    fernet_key = Fernet.generate_key().decode("ascii")

    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv(PROFILES_FILE_ENV, str(tmp_path / "missing-profiles.toml"))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(vault_path))
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)
    for var in ("IMEDNET_API_KEY", "IMEDNET_SECURITY_KEY", "IMEDNET_OIDC_TOKEN"):
        monkeypatch.delenv(var, raising=False)

    # Populate default slot, uat slot (API key), prod slot (OIDC), and nothing for staging
    EncryptedFileCredentialStore(path=vault_path, key=fernet_key).set_credentials(
        Credentials(
            api_key="vault-default-api",  # pragma: allowlist secret
            security_key="vault-default-sec",  # pragma: allowlist secret
        )
    )
    EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="uat").set_credentials(
        Credentials(
            api_key="vault-uat-api-secret",  # pragma: allowlist secret
            security_key="vault-uat-sec-secret",  # pragma: allowlist secret
        )
    )
    EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="prod").set_credentials(
        Credentials(oidc_token="vault-prod-oidc-secret")  # pragma: allowlist secret
    )

    upsert_profile(
        ProfileConfig(
            name="uat",
            base_url="https://edc.uat.imednetapi.com",
            study_key="STUDY-UAT-VAULT",
        ),
        path=cfg_path,
    )
    upsert_profile(
        ProfileConfig(
            name="prod",
            base_url="https://edc.prod.imednetapi.com",
            auth_mode="oidc",
            study_key="STUDY-PROD-VAULT",
        ),
        path=cfg_path,
    )
    upsert_profile(
        ProfileConfig(
            name="staging",
            base_url="https://edc.staging.imednetapi.com",
            study_key="STUDY-STAGING",
        ),
        path=cfg_path,
    )

    registry = load_profile_registry()
    uat_spec = registry.get("uat")
    prod_spec = registry.get("prod")
    staging_spec = registry.get("staging")
    assert uat_spec is not None and prod_spec is not None and staging_spec is not None

    # 1. Named profile 'uat' resolves its own v2 vault slot and preserves metadata
    uat_cfg = resolve_profile_config(uat_spec)
    assert uat_cfg.api_key == "vault-uat-api-secret"  # pragma: allowlist secret
    assert uat_cfg.security_key == "vault-uat-sec-secret"  # pragma: allowlist secret
    assert uat_cfg.oidc_token is None
    assert uat_cfg.profile == "uat"
    assert uat_cfg.default_study_key == "STUDY-UAT-VAULT"

    # Vault secrets loaded into active profile are redacted from CLI error output
    redacted = redact_cli_secrets("Vault leak vault-uat-api-secret and vault-uat-sec-secret")
    assert "vault-uat-api-secret" not in redacted
    assert "vault-uat-sec-secret" not in redacted
    assert redacted.count("********") >= 2

    # 2. Named profile 'prod' resolves its own OIDC slot
    prod_cfg = resolve_profile_config(prod_spec)
    assert prod_cfg.oidc_token == "vault-prod-oidc-secret"  # noqa: S105
    assert prod_cfg.api_key is None
    assert prod_cfg.security_key is None
    assert prod_cfg.profile == "prod"
    assert prod_cfg.default_study_key == "STUDY-PROD-VAULT"

    # 3. Named profile 'staging' with no stored credentials raises instead of leaking default/prod/uat
    with pytest.raises(ConfigurationError, match="API key and security key are required"):
        resolve_profile_config(staging_spec)

    # 4. Synthetic unscoped 'default' profile without config.toml resolves the unscoped default slot
    default_cfg = resolve_profile_config(
        ProfileSpec(name="default", base_url="https://api.imednet.com", default_study="DEF-STUDY")
    )
    assert default_cfg.api_key == "vault-default-api"  # pragma: allowlist secret
    assert default_cfg.security_key == "vault-default-sec"  # pragma: allowlist secret
    assert default_cfg.profile == "default"
    assert default_cfg.default_study_key == "DEF-STUDY"

    # 5. Explicit [profiles.default] in config.toml is strictly isolated from the unscoped default slot
    upsert_profile(ProfileConfig(name="default", base_url="https://api.imednet.com"), path=cfg_path)
    named_default_spec = load_profile_registry().get("default")
    assert named_default_spec is not None
    with pytest.raises(ConfigurationError, match="API key and security key are required"):
        resolve_profile_config(named_default_spec)


def test_resolve_profile_config_falls_back_to_profile_scoped_keyring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """resolve_profile_config resolves profile-scoped OS keyring credentials and isolates profiles."""
    from imednet.auth.stores import KeyringCredentialStore

    class _InMemoryKeyring:
        def __init__(self) -> None:
            self._data: dict[tuple[str, str], str] = {}

        def get_password(self, service: str, account: str) -> str | None:
            return self._data.get((service, account))

        def set_password(self, service: str, account: str, value: str) -> None:
            self._data[(service, account)] = value

        def delete_password(self, service: str, account: str) -> None:
            self._data.pop((service, account), None)

    backend = _InMemoryKeyring()
    KeyringCredentialStore(backend=backend).set_credentials(
        Credentials(
            api_key="kr-default-api",  # pragma: allowlist secret
            security_key="kr-default-sec",  # pragma: allowlist secret
        )
    )
    KeyringCredentialStore(profile="uat", backend=backend).set_credentials(
        Credentials(
            api_key="kr-uat-api-secret",  # pragma: allowlist secret
            security_key="kr-uat-sec-secret",  # pragma: allowlist secret
        )
    )

    for var in ("IMEDNET_API_KEY", "IMEDNET_SECURITY_KEY", "IMEDNET_OIDC_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(
        "imednet.config._resolve_persistent_store",
        lambda profile=None: KeyringCredentialStore(profile=profile, backend=backend),
    )

    uat_spec = ProfileSpec(
        name="uat",
        base_url="https://uat.imednetapi.com",
        default_study="KR-STUDY",
    )
    cfg = resolve_profile_config(uat_spec)
    assert cfg.api_key == "kr-uat-api-secret"  # pragma: allowlist secret
    assert cfg.security_key == "kr-uat-sec-secret"  # pragma: allowlist secret
    assert cfg.profile == "uat"
    assert cfg.default_study_key == "KR-STUDY"

    # Unconfigured named profile 'staging' never leaks the default keyring account
    with pytest.raises(ConfigurationError, match="API key and security key are required"):
        resolve_profile_config(ProfileSpec(name="staging", base_url="https://staging.imednet.com"))


def test_resolve_profile_config_never_mixes_partial_credentials_across_tiers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Partial api_key/security_key from any higher tier never combines with lower tiers or vault."""
    from cryptography.fernet import Fernet

    from imednet.auth.stores import EncryptedFileCredentialStore
    from imednet.profiles import CONFIG_FILE_ENV

    vault_path = tmp_path / "partial_tier_vault.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="uat").set_credentials(
        Credentials(
            api_key="vault-uat-api",  # pragma: allowlist secret
            security_key="vault-uat-sec",  # pragma: allowlist secret
        )
    )
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(vault_path))
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)
    for var in ("IMEDNET_API_KEY", "IMEDNET_SECURITY_KEY", "IMEDNET_OIDC_TOKEN"):
        monkeypatch.delenv(var, raising=False)

    uat_profile = ProfileSpec(
        name="uat",
        base_url="https://uat.imednetapi.com",
        auth_mode=AUTH_MODE_API_KEY,
        default_study="UAT-STUDY",
    )

    # 1. Partial credential_source (api_key only) never mixes with vault security_key
    partial_source = MemoryCredentialStore(
        Credentials(api_key="source-only-api")  # pragma: allowlist secret
    )
    with pytest.raises(ConfigurationError, match="Security key is required"):
        resolve_profile_config(uat_profile, credential_source=partial_source)

    # 2. Partial env_file (api_key only) never mixes with os.environ or vault security_key
    partial_env = tmp_path / "partial.env"
    partial_env.write_text(
        "IMEDNET_API_KEY=envfile-only-api\n",  # pragma: allowlist secret
        encoding="utf-8",
    )
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "env-sec-must-not-mix")
    envfile_profile = ProfileSpec(
        name="uat",
        base_url="https://uat.imednetapi.com",
        auth_mode=AUTH_MODE_API_KEY,
        env_file=str(partial_env),
    )
    with pytest.raises(ConfigurationError, match="Security key is required"):
        resolve_profile_config(envfile_profile)
    monkeypatch.delenv("IMEDNET_SECURITY_KEY", raising=False)

    # 3. Partial os.environ (api_key only) never mixes with vault security_key
    monkeypatch.setenv("IMEDNET_API_KEY", "env-only-api")
    with pytest.raises(ConfigurationError, match="Security key is required"):
        resolve_profile_config(uat_profile)
    monkeypatch.delenv("IMEDNET_API_KEY", raising=False)

    # 4. Partial config.toml (api_key only) never mixes with vault security_key
    cfg_path = tmp_path / "partial_config.toml"
    cfg_path.write_text(
        '[profiles.uat]\nbase_url = "https://uat.imednetapi.com"\n'
        'api_key = "toml-only-api"\n',  # pragma: allowlist secret
        encoding="utf-8",
    )
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv(PROFILES_FILE_ENV, str(tmp_path / "missing-profiles.toml"))
    with pytest.warns(DeprecationWarning, match="deprecated plaintext credentials"):
        toml_spec = load_profile_registry().get("uat")
    assert toml_spec is not None
    with (
        pytest.warns(DeprecationWarning, match="deprecated plaintext credentials"),
        pytest.raises(ConfigurationError, match="Security key is required"),
    ):
        resolve_profile_config(toml_spec)


def test_resolve_profile_config_populates_profile_and_default_study_in_live_and_sim_modes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both live and simulation branches populate Config.profile and Config.default_study_key."""
    monkeypatch.setenv("IMEDNET_API_KEY", "live-api-key")
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "live-sec-key")

    spec = ProfileSpec(
        name="uat",
        base_url="https://uat.imednetapi.com",
        default_study="STUDY-META-01",
    )

    live_cfg = resolve_profile_config(spec, simulation_override=False)
    assert live_cfg.simulation_mode is False
    assert live_cfg.profile == "uat"
    assert live_cfg.default_study_key == "STUDY-META-01"

    sim_cfg = resolve_profile_config(spec, simulation_override=True)
    assert sim_cfg.simulation_mode is True
    assert sim_cfg.profile == "uat"
    assert sim_cfg.default_study_key == "STUDY-META-01"


def test_resolve_profile_config_named_profile_matches_load_config_and_ignores_cwd_dotenv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Vault-backed named profile ignores CWD .env credentials/base_url and matches load_config."""
    from cryptography.fernet import Fernet

    from imednet.auth.stores import EncryptedFileCredentialStore
    from imednet.config import dotenv_fallback_context, load_config
    from imednet.profiles import CONFIG_FILE_ENV, ProfileConfig, upsert_profile

    cwd_dotenv = tmp_path / ".env"
    cwd_dotenv.write_text(
        "IMEDNET_API_KEY=cwd-api-key\n"  # pragma: allowlist secret
        "IMEDNET_SECURITY_KEY=cwd-sec-key\n"  # pragma: allowlist secret
        "IMEDNET_OIDC_TOKEN=cwd-oidc-token\n"  # pragma: allowlist secret
        "IMEDNET_BASE_URL=https://cwd.example.com\n"
        "PROD_OIDC_PUBKEY=cwd-leaked-pubkey\n",  # pragma: allowlist secret
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    cfg_path = tmp_path / "config.toml"
    vault_path = tmp_path / "prod_vault.enc"
    fernet_key = Fernet.generate_key().decode("ascii")

    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv(PROFILES_FILE_ENV, str(tmp_path / "missing-profiles.toml"))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(vault_path))
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)
    for var in (
        "IMEDNET_API_KEY",
        "IMEDNET_SECURITY_KEY",
        "IMEDNET_OIDC_TOKEN",
        "IMEDNET_BASE_URL",
        "PROD_OIDC_PUBKEY",
    ):
        monkeypatch.delenv(var, raising=False)

    EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="prod").set_credentials(
        Credentials(
            api_key="vault-prod-api",  # pragma: allowlist secret
            security_key="vault-prod-sec",  # pragma: allowlist secret
        )
    )
    upsert_profile(
        ProfileConfig(
            name="prod",
            oidc_public_key_env="PROD_OIDC_PUBKEY",
            oidc_leeway=45.0,
        ),
        path=cfg_path,
    )

    env_before = dict(os.environ)
    prod_spec = load_profile_registry().get("prod")
    assert prod_spec is not None
    assert prod_spec.oidc_leeway == 45.0

    resolved = resolve_profile_config(prod_spec)
    with dotenv_fallback_context(
        {
            "IMEDNET_API_KEY": "cwd-api-key",  # pragma: allowlist secret
            "IMEDNET_SECURITY_KEY": "cwd-sec-key",  # pragma: allowlist secret
            "IMEDNET_BASE_URL": "https://cwd.example.com",
        }
    ):
        loaded = load_config(profile="prod", config_file=cfg_path)

    assert resolved.api_key == "vault-prod-api"  # pragma: allowlist secret
    assert resolved.security_key == "vault-prod-sec"  # pragma: allowlist secret
    assert resolved.base_url is None
    assert resolved.oidc_verification is not None
    assert resolved.oidc_verification.leeway == 45.0
    assert resolved.oidc_verification.public_key is None

    assert resolved.api_key == loaded.api_key
    assert resolved.security_key == loaded.security_key
    assert resolved.base_url == loaded.base_url
    assert resolved.oidc_verification == loaded.oidc_verification
    assert dict(os.environ) == env_before


def test_resolve_profile_config_explicit_default_profile_isolated_from_cwd_dotenv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit [profiles.default] in config.toml or profiles.toml never inherits CWD .env."""
    from imednet.profiles import CONFIG_FILE_ENV, ProfileConfig, upsert_profile

    (tmp_path / ".env").write_text(
        "IMEDNET_API_KEY=cwd-api-key\n"  # pragma: allowlist secret
        "IMEDNET_SECURITY_KEY=cwd-sec-key\n"  # pragma: allowlist secret
        "IMEDNET_BASE_URL=https://cwd.example.com\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    for var in (
        "IMEDNET_API_KEY",
        "IMEDNET_SECURITY_KEY",
        "IMEDNET_OIDC_TOKEN",
        "IMEDNET_BASE_URL",
    ):
        monkeypatch.delenv(var, raising=False)

    # 1. Explicit [profiles.default] in config.toml
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv(PROFILES_FILE_ENV, str(tmp_path / "missing-profiles.toml"))
    upsert_profile(ProfileConfig(name="default"), path=cfg_path)
    toml_default = load_profile_registry().get("default")
    assert toml_default is not None
    with pytest.raises(ConfigurationError, match="API key and security key are required"):
        resolve_profile_config(toml_default)

    # 2. Explicit [profiles.default] in legacy profiles.toml
    legacy_path = tmp_path / "profiles.toml"
    legacy_path.write_text(
        '[profiles.default]\nauth_mode = "api_key"\n',
        encoding="utf-8",
    )
    legacy_default = load_profile_registry(legacy_path).get("default")
    assert legacy_default is not None
    assert legacy_default.config_source_path is None
    with pytest.raises(ConfigurationError, match="API key and security key are required"):
        resolve_profile_config(legacy_default)


def test_resolve_profile_config_unscoped_default_tier_precedence_with_cwd_dotenv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Synthetic unscoped default profile resolves CredentialSource > env > vault > CWD .env."""
    from cryptography.fernet import Fernet

    from imednet.auth.stores import EncryptedFileCredentialStore

    (tmp_path / ".env").write_text(
        "IMEDNET_API_KEY=cwd-default-api\n"  # pragma: allowlist secret
        "IMEDNET_SECURITY_KEY=cwd-default-sec\n"  # pragma: allowlist secret
        "IMEDNET_BASE_URL=https://cwd-default.example.com\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    vault_path = tmp_path / "unscoped_vault.enc"
    fernet_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(vault_path))
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)
    for var in (
        "IMEDNET_API_KEY",
        "IMEDNET_SECURITY_KEY",
        "IMEDNET_OIDC_TOKEN",
        "IMEDNET_BASE_URL",
    ):
        monkeypatch.delenv(var, raising=False)

    synthetic_default = ProfileSpec(name="default")

    # 1. Empty vault + empty env -> falls back to Tier 5 CWD .env
    cfg_dotenv = resolve_profile_config(synthetic_default)
    assert cfg_dotenv.api_key == "cwd-default-api"  # pragma: allowlist secret
    assert cfg_dotenv.security_key == "cwd-default-sec"  # pragma: allowlist secret
    assert cfg_dotenv.base_url == "https://cwd-default.example.com"

    # 2. Tier 4 persistent CredentialStore overrides Tier 5 CWD .env
    vault_store = EncryptedFileCredentialStore(path=vault_path, key=fernet_key)
    vault_store.set_credentials(
        Credentials(
            api_key="vault-default-api",  # pragma: allowlist secret
            security_key="vault-default-sec",  # pragma: allowlist secret
        )
    )
    cfg_vault = resolve_profile_config(synthetic_default)
    assert cfg_vault.api_key == "vault-default-api"  # pragma: allowlist secret
    assert cfg_vault.security_key == "vault-default-sec"  # pragma: allowlist secret

    # 3. Tier 2 os.environ overrides Tier 4 vault and Tier 5 CWD .env
    monkeypatch.setenv("IMEDNET_API_KEY", "env-default-api")
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "env-default-sec")
    cfg_env = resolve_profile_config(synthetic_default)
    assert cfg_env.api_key == "env-default-api"  # pragma: allowlist secret
    assert cfg_env.security_key == "env-default-sec"  # pragma: allowlist secret

    # 4. Tier 1 explicit CredentialSource overrides all lower tiers
    explicit_source = MemoryCredentialStore(
        Credentials(
            api_key="source-default-api",  # pragma: allowlist secret
            security_key="source-default-sec",  # pragma: allowlist secret
        )
    )
    cfg_source = resolve_profile_config(synthetic_default, credential_source=explicit_source)
    assert cfg_source.api_key == "source-default-api"  # pragma: allowlist secret
    assert cfg_source.security_key == "source-default-sec"  # pragma: allowlist secret


def test_load_profile_registry_legacy_parses_and_validates_oidc_leeway(tmp_path: Path) -> None:
    """Legacy profiles.toml parses valid oidc_leeway values and rejects invalid ones."""
    valid_file = tmp_path / "valid_profiles.toml"
    valid_file.write_text(
        """
[profiles.prod]
base_url = "https://api.imednet.com"
oidc_leeway = 45.5

[profiles.zero]
base_url = "https://uat.imednetapi.com"
oidc_leeway = 0
""",
        encoding="utf-8",
    )
    registry = load_profile_registry(valid_file)
    prod = registry.get("prod")
    zero = registry.get("zero")
    assert prod is not None and prod.oidc_leeway == 45.5
    assert zero is not None and zero.oidc_leeway == 0.0

    for bad_line, match in (
        ("oidc_leeway = -1.0", "non-negative"),
        ("oidc_leeway = nan", "finite"),
        ("oidc_leeway = inf", "finite"),
        ("oidc_leeway = true", "must be a number"),
        ('oidc_leeway = "10"', "must be a number"),
    ):
        bad_file = tmp_path / "bad_profiles.toml"
        bad_file.write_text(f"[profiles.bad]\n{bad_line}\n", encoding="utf-8")
        with pytest.raises(ConfigurationError, match=match):
            load_profile_registry(bad_file)


def test_load_config_and_resolve_profile_config_parity_for_env_file_custom_env_and_auth_modes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """load_config and resolve_profile_config resolve identical credentials, base_url, OIDC, and sim mode."""
    from imednet.config import load_config
    from imednet.profiles import CONFIG_FILE_ENV, ProfileConfig, upsert_profile

    for var in (
        "IMEDNET_API_KEY",
        "IMEDNET_SECURITY_KEY",
        "IMEDNET_OIDC_TOKEN",
        "IMEDNET_BASE_URL",
        "IMEDNET_SIMULATION_MODE",
        "PARITY_API_KEY",
        "PARITY_SEC_KEY",
        "PARITY_OIDC_TOKEN",
    ):
        monkeypatch.delenv(var, raising=False)

    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "none")

    env_file = tmp_path / "parity.env"
    env_file.write_text(
        "\n".join(
            [
                "PARITY_API_KEY=parity-api-secret",  # pragma: allowlist secret
                "PARITY_SEC_KEY=parity-sec-secret",  # pragma: allowlist secret
                "PARITY_OIDC_TOKEN=parity-oidc-secret",  # pragma: allowlist secret
                "IMEDNET_BASE_URL=https://edc.parity.imednetapi.com",
                "IMEDNET_OIDC_ISSUER=https://idp.parity.example",
                "IMEDNET_OIDC_LEEWAY=30",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    for prof in (
        ProfileConfig(
            name="parity-api",
            env_file=str(env_file),
            api_key_env="PARITY_API_KEY",  # pragma: allowlist secret
            security_key_env="PARITY_SEC_KEY",  # pragma: allowlist secret
            auth_mode="api-key",
        ),
        ProfileConfig(
            name="parity-oidc",
            env_file=str(env_file),
            oidc_token_env="PARITY_OIDC_TOKEN",  # pragma: allowlist secret
            auth_mode="oidc",
        ),
        ProfileConfig(
            name="parity-sim",
            auth_mode="sim",
            base_url="https://edc.sim.imednetapi.com",
        ),
    ):
        upsert_profile(prof, path=cfg_path)

    registry = load_profile_registry()
    for name in ("parity-api", "parity-oidc", "parity-sim"):
        spec = registry.get(name)
        assert spec is not None
        core_cfg = load_config(profile=name)
        tui_cfg = resolve_profile_config(spec)
        assert core_cfg == tui_cfg
        assert "PARITY_API_KEY" not in os.environ
        assert "PARITY_OIDC_TOKEN" not in os.environ


def test_infer_environment_tier_shared_normalizer_and_cli_to_tui_resolution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """infer_environment_tier reuses core normalization and CLI --environment drives TUI resolved_tier."""
    from imednet import cli
    from imednet.profiles import CONFIG_FILE_ENV

    assert infer_environment_tier("https://test-gateway.internal", explicit="production") == "PROD"
    assert infer_environment_tier("https://api.imednet.com", explicit="val") == "UAT"
    assert infer_environment_tier("https://api.imednet.com", explicit="sandbox") == "STAGING"
    assert infer_environment_tier("https://api.imednet.com", explicit="offline") == "SIM"

    with pytest.raises(ConfigurationError) as exc_info:
        infer_environment_tier("https://api.imednet.com", explicit="production-eu")
    for tier in ("PROD", "UAT", "STAGING", "SIM"):
        assert tier in str(exc_info.value)

    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv(PROFILES_FILE_ENV, str(tmp_path / "missing-profiles.toml"))

    cli.app(
        [
            "profile",
            "add",
            "prod-custom",
            "--base-url",
            "https://test-gateway.internal",
            "--environment",
            "PROD",
        ]
    )
    reg = load_profile_registry()
    spec = reg.get("prod-custom")
    assert spec is not None
    assert spec.resolved_tier == "PROD"

    # Clearing the explicit environment reverts resolved_tier to URL-based inference (STAGING)
    cli.app(["profile", "add", "prod-custom", "--clear-environment"])
    reg_cleared = load_profile_registry()
    spec_cleared = reg_cleared.get("prod-custom")
    assert spec_cleared is not None
    assert spec_cleared.resolved_tier == "STAGING"


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory permissions only")
def test_session_state_store_save_preserves_preexisting_shared_dir_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Saving session state to a pre-existing custom 0755 dir preserves 0755 and sets file 0600."""
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    monkeypatch.delenv(SESSION_FILE_ENV, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    shared_dir = tmp_path / "shared_session_dir"
    shared_dir.mkdir(mode=0o755)
    os.chmod(shared_dir, 0o755)
    session_path = shared_dir / "session.json"

    store = SessionStateStore(session_path)
    store.save(SessionState(active_profile="uat"))

    assert stat.S_IMODE(shared_dir.stat().st_mode) == 0o755
    assert stat.S_IMODE(session_path.stat().st_mode) == 0o600


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory permissions only")
def test_session_state_store_save_hardens_newly_created_nested_dirs_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Newly created nested session dirs get 0700 while pre-existing base dir stays 0755."""
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    monkeypatch.delenv(SESSION_FILE_ENV, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    shared_base = tmp_path / "shared_base"
    shared_base.mkdir(mode=0o755)
    os.chmod(shared_base, 0o755)

    nested_mid = shared_base / "mid"
    nested_leaf = nested_mid / "leaf"
    session_path = nested_leaf / "session.json"

    store = SessionStateStore(session_path)
    store.save(SessionState(active_profile="prod"))

    assert stat.S_IMODE(shared_base.stat().st_mode) == 0o755
    assert stat.S_IMODE(nested_mid.stat().st_mode) == 0o700
    assert stat.S_IMODE(nested_leaf.stat().st_mode) == 0o700
    assert stat.S_IMODE(session_path.stat().st_mode) == 0o600


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory permissions only")
def test_session_state_store_save_hardens_dedicated_default_dirs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Dedicated default session dirs (~/.local/state/imednet and $XDG_STATE_HOME/imednet) get 0700."""
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    monkeypatch.delenv(SESSION_FILE_ENV, raising=False)

    fake_home = tmp_path / "home"
    local_state_base = fake_home / ".local" / "state"
    default_state_dir = local_state_base / "imednet"
    default_state_dir.mkdir(parents=True)
    os.chmod(local_state_base, 0o755)
    os.chmod(default_state_dir, 0o755)
    monkeypatch.setenv("HOME", str(fake_home))

    session_home = default_state_dir / "session.json"
    SessionStateStore(session_home).save(SessionState(active_profile="uat"))
    assert stat.S_IMODE(local_state_base.stat().st_mode) == 0o755
    assert stat.S_IMODE(default_state_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(session_home.stat().st_mode) == 0o600

    xdg_state_base = tmp_path / "xdg_state"
    xdg_state_imednet = xdg_state_base / "imednet"
    xdg_state_imednet.mkdir(parents=True)
    os.chmod(xdg_state_base, 0o755)
    os.chmod(xdg_state_imednet, 0o755)
    monkeypatch.setenv("XDG_STATE_HOME", str(xdg_state_base))

    session_xdg = xdg_state_imednet / "session.json"
    SessionStateStore(session_xdg).save(SessionState(active_profile="prod"))
    assert stat.S_IMODE(xdg_state_base.stat().st_mode) == 0o755
    assert stat.S_IMODE(xdg_state_imednet.stat().st_mode) == 0o700
    assert stat.S_IMODE(session_xdg.stat().st_mode) == 0o600


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory permissions only")
def test_session_state_store_save_resolve_oserror_falls_back_safely(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """OSError during default-dir path resolution does not raise and preserves custom dir mode."""
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    monkeypatch.delenv(SESSION_FILE_ENV, raising=False)

    shared_dir = tmp_path / "shared_err"
    shared_dir.mkdir(mode=0o755)
    os.chmod(shared_dir, 0o755)
    session_path = shared_dir / "session.json"

    def _raise_oserror(self: Path, strict: bool = False) -> Path:
        raise OSError("simulated resolve failure")

    monkeypatch.setattr(Path, "resolve", _raise_oserror)

    SessionStateStore(session_path).save(SessionState(active_profile="sim"))
    assert stat.S_IMODE(shared_dir.stat().st_mode) == 0o755
    assert stat.S_IMODE(session_path.stat().st_mode) == 0o600
