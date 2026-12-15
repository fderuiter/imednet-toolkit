"""Unit tests for named profile resolution, credential safety, and atomic session state."""

from __future__ import annotations

import argparse
import os
import stat
from pathlib import Path

import pytest

from imednet.auth.credentials import Credentials, MemoryCredentialStore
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
    build_profile_sdk,
    infer_auth_mode,
    infer_environment_tier,
    load_profile_registry,
    resolve_profile_config,
)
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
    """Profile resolver reads CredentialSource first, then env vars, then profile env_file."""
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

    # 2. Environment variable overrides env_file
    monkeypatch.setenv("UAT_OIDC_TOKEN", "from-env-token")
    cfg_env = resolve_profile_config(profile)
    assert cfg_env.oidc_token == "from-env-token"  # noqa: S105

    # 3. CredentialSource overrides environment variable
    store = MemoryCredentialStore(Credentials(oidc_token="from-source-token"))
    cfg_source = resolve_profile_config(profile, credential_source=store)
    assert cfg_source.oidc_token == "from-source-token"  # noqa: S105

    # 4. build_profile_sdk constructs a working simulation SDK when simulation_override=True
    with build_profile_sdk(profile, simulation_override=True) as sim_sdk:
        assert sim_sdk.config.simulation_mode is True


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
