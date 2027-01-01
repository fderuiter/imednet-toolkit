"""Unit tests for the unified TOML profile registry, config precedence, and SDK factories."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from imednet.auth.credentials import Credentials, MemoryCredentialStore
from imednet.config import Config, ResultResolutionPolicy, load_config, merge_config_overrides
from imednet.core.context import resolve_study_key, study_context
from imednet.errors.validation import ConfigurationError
from imednet.profiles import (
    CONFIG_FILE_ENV,
    PROFILE_ENV,
    ProfileConfig,
    default_config_path,
    load_config_registry,
    remove_profile,
    set_active_profile,
    set_active_study,
    upsert_profile,
)
from imednet.sdk import AsyncImednetSDK, ImednetSDK
from imednet.simulation import create_simulation_transport


def _clear_imednet_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "IMEDNET_API_KEY",
        "IMEDNET_SECURITY_KEY",
        "IMEDNET_OIDC_TOKEN",
        "IMEDNET_BASE_URL",
        "IMEDNET_TIMEOUT",
        "IMEDNET_STRICT_MODE",
        "IMEDNET_SIMULATION_MODE",
        "IMEDNET_RESULT_RESOLUTION_POLICY",
        "IMEDNET_STUDY_KEY",
        PROFILE_ENV,
        CONFIG_FILE_ENV,
        "XDG_CONFIG_HOME",
    ):
        monkeypatch.delenv(key, raising=False)


def test_default_config_path_precedence(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """IMEDNET_CONFIG_FILE > XDG_CONFIG_HOME/imednet/config.toml > ~/.imednet/config.toml."""
    _clear_imednet_env(monkeypatch)
    assert default_config_path() == Path.home() / ".imednet" / "config.toml"

    xdg = tmp_path / "xdg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    assert default_config_path() == xdg / "imednet" / "config.toml"

    explicit = tmp_path / "custom.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(explicit))
    assert default_config_path() == explicit


def test_profile_registry_round_trip_permissions_and_redaction(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Profiles persist atomically with 0600 POSIX mode and mask secrets in repr/dict."""
    _clear_imednet_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))

    prof = ProfileConfig(
        name="uat",
        base_url="https://edc.uat.imednetapi.com",
        api_key="uat-secret-api",  # pragma: allowlist secret
        security_key="uat-secret-sec",  # pragma: allowlist secret
        study_key="STUDY_UAT",
        timeout=45.0,
        strict_mode=True,
        simulation_mode=False,
        result_resolution_policy="always",
    )
    upsert_profile(prof, activate=True)

    assert cfg_path.exists()
    if os.name != "nt":
        assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600

    # Plaintext secrets are never serialized to config.toml
    raw_toml = cfg_path.read_text(encoding="utf-8")
    assert "uat-secret-api" not in raw_toml
    assert "uat-secret-sec" not in raw_toml
    assert "api_key" not in raw_toml
    assert "security_key" not in raw_toml

    loaded = load_config_registry()
    assert loaded.active_profile == "uat"
    loaded_uat = loaded.get("uat")
    assert loaded_uat is not None
    assert loaded_uat.base_url == prof.base_url
    assert loaded_uat.study_key == prof.study_key
    assert loaded_uat.timeout == prof.timeout
    assert loaded_uat.strict_mode is True
    assert loaded_uat.simulation_mode is False
    assert loaded_uat.result_resolution_policy == "always"
    assert loaded_uat.api_key is None
    assert loaded_uat.security_key is None
    assert loaded_uat.oidc_token is None

    # Secrets must be masked in repr and redacted dict
    rendered = repr(prof)
    assert "uat-secret-api" not in rendered
    assert "uat-secret-sec" not in rendered
    assert "********" in rendered
    redacted = prof.to_redacted_dict(active=True)
    assert redacted["api_key"] == "********"  # pragma: allowlist secret
    assert redacted["security_key"] == "********"  # pragma: allowlist secret
    assert redacted["oidc_token"] is None
    assert redacted["active"] is True

    # Switching and removing profiles updates active_profile cleanly
    upsert_profile(ProfileConfig(name="prod", base_url="https://edc.prod.imednetapi.com"))
    set_active_profile("prod")
    assert load_config_registry().active_profile == "prod"

    remove_profile("prod")
    reg_after = load_config_registry()
    assert reg_after.active_profile is None
    assert reg_after.get("prod") is None


def test_config_repr_masks_secrets_and_includes_profile_and_study() -> None:
    """Config.__repr__ masks all secrets while showing profile and default_study_key."""
    cfg = Config(
        api_key="raw-api-value",  # pragma: allowlist secret
        security_key="raw-sec-value",  # pragma: allowlist secret
        oidc_token="raw-oidc-value",  # pragma: allowlist secret
        profile="uat",
        default_study_key="STUDY_001",
    )
    text = repr(cfg)
    assert "raw-api-value" not in text
    assert "raw-sec-value" not in text
    assert "raw-oidc-value" not in text
    assert "profile='uat'" in text
    assert "default_study_key='STUDY_001'" in text


def test_load_config_five_tier_precedence(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """load_config applies explicit > credential_source > env > TOML profile > defaults."""
    _clear_imednet_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))

    # Write a legacy config.toml with plaintext credentials to verify read-only precedence + warning
    cfg_path.write_text(
        """
active_profile = "uat"

[profiles.uat]
base_url = "https://profile.uat.example"
api_key = "profile-api"  # pragma: allowlist secret
security_key = "profile-sec"
study_key = "PROFILE_STUDY"
timeout = 60.0
strict_mode = true
simulation_mode = false
result_resolution_policy = "always"
""",
        encoding="utf-8",
    )

    # Tier 4 (legacy TOML active profile) beats Tier 5 (defaults) and emits deprecation warning
    with pytest.warns(DeprecationWarning, match="deprecated plaintext credentials") as warn_info:
        cfg_profile = load_config()
    assert all("profile-api" not in str(w.message) for w in warn_info)
    assert all("profile-sec" not in str(w.message) for w in warn_info)
    assert cfg_profile.profile == "uat"
    assert cfg_profile.api_key == "profile-api"  # pragma: allowlist secret
    assert cfg_profile.security_key == "profile-sec"  # pragma: allowlist secret
    assert cfg_profile.base_url == "https://profile.uat.example"
    assert cfg_profile.default_study_key == "PROFILE_STUDY"
    assert cfg_profile.timeout == 60.0
    assert cfg_profile.strict_mode is True
    assert cfg_profile.result_resolution_policy is ResultResolutionPolicy.ALWAYS

    # Tier 3 (env vars) beats Tier 4 (TOML profile) without mixing partial keys
    monkeypatch.setenv("IMEDNET_API_KEY", "env-api")
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "env-sec")
    monkeypatch.setenv("IMEDNET_STUDY_KEY", "ENV_STUDY")
    monkeypatch.setenv("IMEDNET_TIMEOUT", "15.5")
    with pytest.warns(DeprecationWarning):
        cfg_env = load_config()
    assert cfg_env.api_key == "env-api"  # pragma: allowlist secret
    assert cfg_env.security_key == "env-sec"  # pragma: allowlist secret
    assert cfg_env.default_study_key == "ENV_STUDY"
    assert cfg_env.timeout == 15.5

    # Tier 2 (credential_source) beats Tier 3 (env vars)
    store = MemoryCredentialStore(
        Credentials(
            api_key="source-api",  # pragma: allowlist secret
            security_key="source-sec",  # pragma: allowlist secret
        )
    )
    with pytest.warns(DeprecationWarning):
        cfg_source = load_config(credential_source=store)
    assert cfg_source.api_key == "source-api"  # pragma: allowlist secret
    assert cfg_source.security_key == "source-sec"  # pragma: allowlist secret

    # Tier 1 (explicit args) beats Tier 2 (credential_source) and Tier 3 (env)
    with pytest.warns(DeprecationWarning):
        cfg_explicit = load_config(
            api_key="arg-api",  # pragma: allowlist secret
            security_key="arg-sec",  # pragma: allowlist secret
            default_study_key="ARG_STUDY",
            timeout=9.0,
            credential_source=store,
        )
    assert cfg_explicit.api_key == "arg-api"  # pragma: allowlist secret
    assert cfg_explicit.security_key == "arg-sec"  # pragma: allowlist secret
    assert cfg_explicit.default_study_key == "ARG_STUDY"
    assert cfg_explicit.timeout == 9.0


def test_load_config_missing_requested_profile_raises(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Requesting an undefined profile via argument or IMEDNET_PROFILE raises ConfigurationError."""
    _clear_imednet_env(monkeypatch)
    monkeypatch.setenv(CONFIG_FILE_ENV, str(tmp_path / "config.toml"))

    with pytest.raises(ConfigurationError, match="not defined"):
        load_config(profile="does-not-exist")

    monkeypatch.setenv(PROFILE_ENV, "also-missing")
    with pytest.raises(ConfigurationError, match="not defined"):
        load_config()


def test_sdk_from_profile_isolation_and_default_study_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """ImednetSDK.from_profile loads isolated settings and applies default_study_key."""
    _clear_imednet_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))

    upsert_profile(
        ProfileConfig(
            name="sponsor-a",
            base_url="https://a.imednet.example",
            simulation_mode=True,
            study_key="DEMO",
        )
    )
    upsert_profile(
        ProfileConfig(
            name="sponsor-b",
            base_url="https://b.imednet.example",
            simulation_mode=True,
            study_key="STUDY-B",
        )
    )

    with (
        ImednetSDK.from_profile("sponsor-a", transport=create_simulation_transport()) as sdk_a,
        ImednetSDK.from_profile("sponsor-b", transport=create_simulation_transport()) as sdk_b,
    ):
        assert sdk_a.profile == "sponsor-a"
        assert sdk_a.default_study_key == "DEMO"
        assert sdk_b.profile == "sponsor-b"
        assert sdk_b.default_study_key == "STUDY-B"

        # Endpoint calls omit study_key and resolve from each SDK's profile default_study_key
        assert sdk_a.subjects._validate_study_key(None) == "DEMO"
        assert sdk_b.subjects._validate_study_key(None) == "STUDY-B"

        # study_context overrides SDK default_study_key
        with sdk_a.study_context("CTX_OVERRIDE"):
            assert sdk_a.subjects._validate_study_key(None) == "CTX_OVERRIDE"
            # Explicit study_key overrides study_context
            assert sdk_a.subjects._validate_study_key("EXPLICIT_STUDY") == "EXPLICIT_STUDY"


@pytest.mark.asyncio
async def test_async_sdk_from_profile_and_env_study_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """AsyncImednetSDK.from_profile and IMEDNET_STUDY_KEY work without study_context."""
    _clear_imednet_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))

    upsert_profile(
        ProfileConfig(
            name="uat",
            base_url="https://uat.imednet.example",
            simulation_mode=True,
            study_key="DEMO",
        )
    )

    async with AsyncImednetSDK.from_profile("uat") as async_sdk:
        assert async_sdk.profile == "uat"
        assert async_sdk.default_study_key == "DEMO"
        assert async_sdk.subjects._validate_study_key(None) == "DEMO"
        subjects = [item async for item in async_sdk.subjects.list()]
        assert isinstance(subjects, list)

    # Setting IMEDNET_STUDY_KEY works identically in SDK without study_context
    monkeypatch.setenv("IMEDNET_STUDY_KEY", "DEMO")
    monkeypatch.setenv("IMEDNET_SIMULATION_MODE", "true")
    monkeypatch.setenv(CONFIG_FILE_ENV, str(tmp_path / "empty.toml"))
    with ImednetSDK() as env_sdk:
        assert env_sdk.default_study_key == "DEMO"
        assert env_sdk.subjects._validate_study_key(None) == "DEMO"
        assert resolve_study_key(None) == "DEMO"
        with study_context("CTX_STUDY"):
            assert resolve_study_key(None) == "CTX_STUDY"


def test_set_active_study_updates_profile_or_top_level(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """set_active_study updates active profile when present, or top-level active_study."""
    _clear_imednet_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))

    # Without an active profile, saves top-level active_study
    reg, target = set_active_study("STUDY_TOP")
    assert target is None
    assert reg.active_study == "STUDY_TOP"
    assert load_config_registry().resolve_study_key() == "STUDY_TOP"

    # With an active profile, saves to that profile's study_key
    upsert_profile(ProfileConfig(name="uat", simulation_mode=True), activate=True)
    reg2, target2 = set_active_study("STUDY_UAT_2")
    assert target2 == "uat"
    assert reg2.profiles["uat"].study_key == "STUDY_UAT_2"
    assert load_config().default_study_key == "STUDY_UAT_2"


def test_named_profile_without_study_key_does_not_inherit_top_level_active_study(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Named profiles without study_key return None instead of falling back to top-level active_study."""
    _clear_imednet_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))

    # Persist a top-level active_study in unprofiled mode
    reg, target = set_active_study("PROD-STUDY-01")
    assert target is None
    assert reg.active_study == "PROD-STUDY-01"

    # Unprofiled resolution returns top-level active_study
    assert load_config_registry().resolve_study_key() == "PROD-STUDY-01"
    assert load_config(simulation_mode=True).default_study_key == "PROD-STUDY-01"

    # Add a named profile without a study_key (inactive first)
    upsert_profile(
        ProfileConfig(
            name="uat",
            base_url="https://uat.imednet.example",
            simulation_mode=True,
        ),
        activate=False,
    )

    loaded_inactive = load_config_registry()
    assert loaded_inactive.active_study == "PROD-STUDY-01"
    assert loaded_inactive.resolve_study_key() == "PROD-STUDY-01"
    assert loaded_inactive.resolve_study_key("uat") is None
    assert loaded_inactive.resolve_study_key("unknown-profile") is None
    assert load_config(profile="uat").default_study_key is None

    with ImednetSDK.from_profile("uat", transport=create_simulation_transport()) as sdk_uat:
        assert sdk_uat.profile == "uat"
        assert sdk_uat.default_study_key is None
        with pytest.raises(ConfigurationError):
            sdk_uat.subjects._validate_study_key(None)
        # Higher-precedence overrides still work
        with sdk_uat.study_context("CTX-UAT"):
            assert sdk_uat.subjects._validate_study_key(None) == "CTX-UAT"
        assert sdk_uat.subjects._validate_study_key("EXPLICIT-UAT") == "EXPLICIT-UAT"

    # Activate 'uat' (still without study_key) and verify top-level active_study is preserved but not inherited
    set_active_profile("uat")
    loaded_active = load_config_registry()
    assert loaded_active.active_profile == "uat"
    assert loaded_active.active_study == "PROD-STUDY-01"
    assert loaded_active.resolve_study_key() is None
    assert loaded_active.resolve_study_key("uat") is None
    assert load_config().default_study_key is None

    # Explicit default_study_key and IMEDNET_STUDY_KEY still take precedence over profile absence
    assert load_config(default_study_key="EXPLICIT-STUDY").default_study_key == "EXPLICIT-STUDY"
    monkeypatch.setenv("IMEDNET_STUDY_KEY", "ENV-STUDY")
    assert load_config().default_study_key == "ENV-STUDY"
    monkeypatch.delenv("IMEDNET_STUDY_KEY", raising=False)

    # Removing the active profile restores unprofiled resolution from top-level active_study
    remove_profile("uat")
    loaded_unprofiled = load_config_registry()
    assert loaded_unprofiled.active_profile is None
    assert loaded_unprofiled.active_study == "PROD-STUDY-01"
    assert loaded_unprofiled.resolve_study_key() == "PROD-STUDY-01"


def test_airflow_hook_config_from_connection_overrides_local_profile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """ImednetHook._config_from_connection overrides any local active profile on the worker host."""
    from apache_airflow_providers_imednet.hooks import ImednetHook

    _clear_imednet_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))

    # Local worker host has an active profile using OIDC token
    upsert_profile(
        ProfileConfig(
            name="local-dev",
            base_url="https://local.imednet.example",
            oidc_token="local-oidc-token",  # pragma: allowlist secret
            study_key="LOCAL_STUDY",
            timeout=99.0,
        ),
        activate=True,
    )

    conn = SimpleNamespace(
        conn_id="imednet_prod",
        host="https://airflow-conn.imednet.example",
        schema=None,
        port=None,
        login="airflow-api-key",  # pragma: allowlist secret
        password="airflow-sec-key",  # pragma: allowlist secret
        extra_dejson={"timeout": 12.0},
    )

    # Default (env fallback disabled): isolated via merge_config_overrides with connection-scoped profile
    hook = ImednetHook(imednet_conn_id="imednet_prod")
    cfg = hook._config_from_connection(conn)
    assert cfg.api_key == "airflow-api-key"  # pragma: allowlist secret
    assert cfg.security_key == "airflow-sec-key"  # pragma: allowlist secret
    assert cfg.oidc_token is None
    assert cfg.base_url == "https://airflow-conn.imednet.example"
    assert cfg.timeout == 12.0
    assert cfg.profile == "imednet_prod"

    # Even with allow_env_fallback=True, explicit Airflow connection credentials override local profile
    hook_fallback = ImednetHook(imednet_conn_id="imednet_prod", allow_env_fallback=True)
    cfg_fallback = hook_fallback._config_from_connection(conn)
    assert cfg_fallback.api_key == "airflow-api-key"  # pragma: allowlist secret
    assert cfg_fallback.security_key == "airflow-sec-key"  # pragma: allowlist secret
    assert cfg_fallback.oidc_token is None
    assert cfg_fallback.base_url == "https://airflow-conn.imednet.example"
    assert cfg_fallback.timeout == 12.0

    # Verify merge_config_overrides preserves profile and default_study_key when not overridden
    base = Config(
        api_key="k",  # pragma: allowlist secret
        security_key="s",  # pragma: allowlist secret
        profile="uat",
        default_study_key="STUDY_1",
    )
    merged = merge_config_overrides(base, timeout=20.0)
    assert merged.profile == "uat"
    assert merged.default_study_key == "STUDY_1"
    assert merged.timeout == 20.0


def test_toml_profile_and_persistent_credential_store_precedence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Tier 4 TOML profiles override Tier 5 persistent stores and compose with metadata-only profiles."""
    from cryptography.fernet import Fernet

    from imednet.auth.stores import EncryptedFileCredentialStore

    _clear_imednet_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    vault_path = tmp_path / "vault.enc"
    fernet_key = Fernet.generate_key().decode("ascii")

    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("IMEDNET_CREDENTIAL_BACKEND", "vault")
    monkeypatch.setenv("IMEDNET_VAULT_PATH", str(vault_path))
    monkeypatch.setenv("IMEDNET_VAULT_KEY", fernet_key)

    # Store profile-scoped credentials for uat-meta in the encrypted vault
    vault_meta = EncryptedFileCredentialStore(path=vault_path, key=fernet_key, profile="uat-meta")
    vault_meta.set_credentials(
        Credentials(
            api_key="vault-api-key",  # pragma: allowlist secret
            security_key="vault-sec-key",  # pragma: allowlist secret
        )
    )

    # Metadata-only profile composes with Tier 5 profile-scoped persistent vault credentials
    upsert_profile(
        ProfileConfig(
            name="uat-meta",
            base_url="https://edc.uat.imednetapi.com",
            study_key="STUDY_UAT",
        ),
        activate=True,
    )
    cfg_composed = load_config()
    assert cfg_composed.profile == "uat-meta"
    assert cfg_composed.base_url == "https://edc.uat.imednetapi.com"
    assert cfg_composed.default_study_key == "STUDY_UAT"
    assert cfg_composed.api_key == "vault-api-key"  # pragma: allowlist secret
    assert cfg_composed.security_key == "vault-sec-key"  # pragma: allowlist secret

    # Legacy profile with explicit credentials (Tier 4) overrides Tier 5 persistent vault
    EncryptedFileCredentialStore(
        path=vault_path, key=fernet_key, profile="uat-creds"
    ).set_credentials(
        Credentials(
            api_key="vault-other-api",  # pragma: allowlist secret
            security_key="vault-other-sec",  # pragma: allowlist secret
        )
    )
    cfg_path.write_text(
        """
active_profile = "uat-creds"

[profiles.uat-creds]
base_url = "https://edc.uat.imednetapi.com"
api_key = "profile-api-key"  # pragma: allowlist secret
security_key = "profile-sec-key"
study_key = "STUDY_UAT"

[profiles.uat-oidc]
oidc_token = "profile-oidc-token"
""",
        encoding="utf-8",
    )
    with pytest.warns(DeprecationWarning):
        cfg_profile = load_config()
    assert cfg_profile.profile == "uat-creds"
    assert cfg_profile.api_key == "profile-api-key"  # pragma: allowlist secret
    assert cfg_profile.security_key == "profile-sec-key"  # pragma: allowlist secret

    # Legacy profile with OIDC token (Tier 4) does not pull API keys from Tier 5 vault
    with pytest.warns(DeprecationWarning):
        cfg_oidc = load_config(profile="uat-oidc")
    assert cfg_oidc.profile == "uat-oidc"
    assert cfg_oidc.oidc_token == "profile-oidc-token"  # pragma: allowlist secret
    assert cfg_oidc.api_key is None
    assert cfg_oidc.security_key is None


@pytest.mark.parametrize("bad_name", [".", "..", "../escape", "a/b", "a\\b", "bad\x00name"])
def test_profile_registry_rejects_path_traversal_names(tmp_path: Path, bad_name: str) -> None:
    """Profile registry enforces the same path-traversal safety as profile_context and StudyTarget."""
    cfg_path = tmp_path / "config.toml"

    with pytest.raises(ConfigurationError, match="Invalid profile name"):
        upsert_profile(ProfileConfig(name=bad_name, simulation_mode=True), path=cfg_path)

    with pytest.raises(ConfigurationError, match="Invalid profile name"):
        set_active_profile(bad_name, path=cfg_path)

    with pytest.raises(ConfigurationError, match="Invalid profile name"):
        remove_profile(bad_name, path=cfg_path)

    escaped = bad_name.replace("\\", "\\\\").replace('"', '\\"').replace("\x00", "\\u0000")
    cfg_path.write_text(
        f'[profiles."{escaped}"]\nsimulation_mode = true\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigurationError, match="Invalid profile name"):
        load_config_registry(cfg_path)


def test_sdk_study_context_propagates_profile_context_for_workflow_isolation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """ImednetSDK.from_profile binds profile_context inside study_context and resets on exit."""
    from imednet.core.context import get_profile_context

    for key in (
        "IMEDNET_PROFILE",
        "IMEDNET_STUDY_KEY",
        "IMEDNET_API_KEY",
        "IMEDNET_SECURITY_KEY",
        "IMEDNET_OIDC_TOKEN",
    ):
        monkeypatch.delenv(key, raising=False)
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    upsert_profile(
        ProfileConfig(
            name="uat-isolated",
            simulation_mode=True,
            study_key="STUDY_UAT",
        ),
        activate=True,
        path=cfg_path,
    )

    sdk = ImednetSDK.from_profile("uat-isolated")
    assert get_profile_context() is None
    with sdk.study_context("STUDY_UAT"):
        assert get_profile_context() == "uat-isolated"
    assert get_profile_context() is None


def test_profile_config_tui_metadata_round_trip_and_aliases(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """ProfileConfig persists TUI metadata fields in config.toml and accepts legacy aliases."""
    _clear_imednet_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))

    prof = ProfileConfig(
        name="uat-oidc",
        base_url="https://edc.uat.imednetapi.com",
        study_key="STUDY_UAT",
        environment="UAT",
        auth_mode="oidc",
        env_file="~/.imednet/uat.env",
        api_key_env="UAT_API_KEY",  # pragma: allowlist secret
        security_key_env="UAT_SECURITY_KEY",
        oidc_token_env="UAT_OIDC_TOKEN",
        oidc_issuer="https://idp.example.org",
        oidc_audience="imednet-api",
        oidc_jwks_url="https://idp.example.org/.well-known/jwks.json",
        oidc_algorithms=("RS256", "ES256"),
        oidc_public_key_env="UAT_OIDC_PUBKEY",
    )
    upsert_profile(prof, activate=True, path=cfg_path)

    loaded = load_config_registry(cfg_path)
    assert loaded.get("uat-oidc") == prof
    redacted = prof.to_redacted_dict(active=True)
    assert redacted["environment"] == "UAT"
    assert redacted["auth_mode"] == "oidc"
    assert redacted["oidc_algorithms"] == ["RS256", "ES256"]

    alias_path = tmp_path / "alias_config.toml"
    alias_path.write_text(
        """
[profiles.sim_alias]
tier = "SIM"
simulation = true
default_study = "ALIAS-STUDY"
oidc_algorithms = "RS256, PS256"
""",
        encoding="utf-8",
    )
    alias_reg = load_config_registry(alias_path)
    alias_prof = alias_reg.get("sim_alias")
    assert alias_prof is not None
    assert alias_prof.environment == "SIM"
    assert alias_prof.simulation_mode is True
    assert alias_prof.study_key == "ALIAS-STUDY"
    assert alias_prof.oidc_algorithms == ("RS256", "PS256")


def test_profile_oidc_leeway_validation_and_round_trip(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """ProfileConfig.oidc_leeway validates non-negative finite numbers and round-trips in TOML."""
    _clear_imednet_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))

    prof = ProfileConfig(
        name="prod-oidc",
        base_url="https://edc.prod.imednetapi.com",
        oidc_token="secret-token-value",  # pragma: allowlist secret  # noqa: S106
        oidc_issuer="https://prod.idp.example",
        oidc_audience="imednet-prod",
        oidc_jwks_url="https://prod.idp.example/.well-known/jwks.json",
        oidc_algorithms=("RS256", "ES256"),
        oidc_public_key_env="PROD_OIDC_PUBKEY",
        oidc_leeway=12.5,
    )
    upsert_profile(prof, path=cfg_path)
    loaded = load_config_registry(cfg_path).get("prod-oidc")
    assert loaded is not None
    assert loaded.oidc_leeway == 12.5
    assert loaded.oidc_issuer == "https://prod.idp.example"
    assert loaded.oidc_public_key_env == "PROD_OIDC_PUBKEY"

    # repr and to_redacted_dict include oidc_leeway while masking secrets
    rendered = repr(prof)
    assert "secret-token-value" not in rendered
    assert "oidc_leeway=12.5" in rendered
    redacted = prof.to_redacted_dict()
    assert redacted["oidc_token"] == "********"  # pragma: allowlist secret
    assert redacted["oidc_leeway"] == 12.5

    # Zero leeway is accepted and round-trips as 0.0
    zero_prof = ProfileConfig(name="zero-leeway", oidc_leeway=0.0)
    upsert_profile(zero_prof, path=cfg_path)
    loaded_zero = load_config_registry(cfg_path).get("zero-leeway")
    assert loaded_zero is not None
    assert loaded_zero.oidc_leeway == 0.0

    # TOML parser rejects negative, NaN, inf, -inf, boolean, and string values
    bad_cases = (
        ("oidc_leeway = -0.1", "non-negative"),
        ("oidc_leeway = nan", "finite"),
        ("oidc_leeway = inf", "finite"),
        ("oidc_leeway = -inf", "finite"),
        ("oidc_leeway = true", "must be a number"),
        ('oidc_leeway = "10"', "must be a number"),
    )
    for idx, (raw_line, expected_msg) in enumerate(bad_cases):
        bad_path = tmp_path / f"bad_leeway_{idx}.toml"
        bad_path.write_text(f"[profiles.bad]\n{raw_line}\n", encoding="utf-8")
        with pytest.raises(ConfigurationError, match=expected_msg):
            load_config_registry(bad_path)

    # Programmatic upsert_profile rejects invalid oidc_leeway values
    for invalid_val in (-1.0, float("nan"), float("inf"), float("-inf"), True):
        bad_prof = ProfileConfig(name="bad-prog", oidc_leeway=invalid_val)  # type: ignore[arg-type]
        with pytest.raises(ConfigurationError):
            upsert_profile(bad_prof, path=cfg_path)


def test_sync_sdk_context_manager_binds_and_resets_profile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """with ImednetSDK.from_profile(...) binds get_profile_context() and resets it on exit."""
    from imednet.core.context import get_profile_context, profile_context

    _clear_imednet_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    upsert_profile(
        ProfileConfig(
            name="uat-isolated",
            simulation_mode=True,
            study_key="STUDY_UAT",
        ),
        activate=True,
        path=cfg_path,
    )

    assert get_profile_context() is None
    with ImednetSDK.from_profile("uat-isolated") as sdk:
        assert sdk.config.profile == "uat-isolated"
        assert get_profile_context() == "uat-isolated"
    assert get_profile_context() is None

    with profile_context("prod"):
        assert get_profile_context() == "prod"
        with ImednetSDK.from_profile("uat-isolated"):
            assert get_profile_context() == "uat-isolated"
        assert get_profile_context() == "prod"
    assert get_profile_context() is None


@pytest.mark.asyncio
async def test_async_sdk_context_manager_binds_and_resets_profile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """async with AsyncImednetSDK.from_profile(...) binds get_profile_context() and resets on exit."""
    from imednet.core.context import get_profile_context, profile_context

    _clear_imednet_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    upsert_profile(
        ProfileConfig(
            name="uat-isolated",
            simulation_mode=True,
            study_key="STUDY_UAT",
        ),
        activate=True,
        path=cfg_path,
    )

    assert get_profile_context() is None
    async with AsyncImednetSDK.from_profile("uat-isolated") as sdk:
        assert sdk.config.profile == "uat-isolated"
        assert get_profile_context() == "uat-isolated"
    assert get_profile_context() is None

    with profile_context("prod"):
        async with AsyncImednetSDK.from_profile("uat-isolated"):
            assert get_profile_context() == "uat-isolated"
        assert get_profile_context() == "prod"
    assert get_profile_context() is None


@pytest.mark.asyncio
async def test_nested_unprofiled_sdk_shadows_outer_profile_and_restores_on_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nested unprofiled SDKs, study_context, and sdk_governance_context shadow an outer profile."""
    from imednet.core.context import (
        get_profile_context,
        profile_context,
        sdk_governance_context,
    )

    _clear_imednet_env(monkeypatch)
    unprofiled_sync = ImednetSDK(simulation_mode=True)
    unprofiled_async = AsyncImednetSDK(simulation_mode=True)
    assert unprofiled_sync.config.profile is None
    assert unprofiled_async.config.profile is None

    with profile_context("prod"):
        assert get_profile_context() == "prod"

        with unprofiled_sync:
            assert get_profile_context() is None
        assert get_profile_context() == "prod"

        async with unprofiled_async:
            assert get_profile_context() is None
        assert get_profile_context() == "prod"

        with unprofiled_sync.study_context("STUDY_UNPROFILED"):
            assert get_profile_context() is None
        assert get_profile_context() == "prod"

        with sdk_governance_context(unprofiled_sync):
            assert get_profile_context() is None
        assert get_profile_context() == "prod"

        wrapped = SimpleNamespace(_sync_sdk=unprofiled_sync)
        with sdk_governance_context(wrapped):
            assert get_profile_context() is None
        assert get_profile_context() == "prod"

    assert get_profile_context() is None


@pytest.mark.asyncio
async def test_sdk_named_profile_and_profile_context_ignore_dotenv_study_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """ImednetSDK/AsyncImednetSDK(profile=...) and profile_context never read .env IMEDNET_STUDY_KEY."""
    from imednet.config import dotenv_fallback_context
    from imednet.core.context import profile_context, resolve_study_key, study_context

    _clear_imednet_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    upsert_profile(
        ProfileConfig(
            name="prod",
            base_url="https://edc.prod.imednetapi.com",
            simulation_mode=True,
        ),
        activate=False,
        path=cfg_path,
    )

    with dotenv_fallback_context({"IMEDNET_STUDY_KEY": "DEV-DOTENV-STUDY"}):
        # 1. Direct sync SDK endpoint call with named profile raises ConfigurationError
        sync_sdk = ImednetSDK(profile="prod")
        try:
            assert sync_sdk.config.profile == "prod"
            assert sync_sdk.config.default_study_key is None
            assert getattr(sync_sdk.subjects, "_profile", None) == "prod"
            with pytest.raises(ConfigurationError, match="No study key provided"):
                sync_sdk.subjects.list()

            # Explicit study_key, study_context, and shell env still work
            assert isinstance(list(sync_sdk.subjects.list(study_key="EXPLICIT-STUDY")), list)
            with study_context("CTX-STUDY"):
                assert isinstance(list(sync_sdk.subjects.list()), list)
            monkeypatch.setenv("IMEDNET_STUDY_KEY", "SHELL-STUDY")
            assert isinstance(list(sync_sdk.subjects.list()), list)
            monkeypatch.delenv("IMEDNET_STUDY_KEY", raising=False)
        finally:
            sync_sdk.close()

        # 2. Direct async SDK endpoint call with named profile raises ConfigurationError
        async_sdk = AsyncImednetSDK(profile="prod")
        try:
            assert async_sdk.config.profile == "prod"
            assert async_sdk.config.default_study_key is None
            assert getattr(async_sdk.subjects, "_profile", None) == "prod"
            with pytest.raises(ConfigurationError, match="No study key provided"):
                await async_sdk.subjects.list()
        finally:
            await async_sdk.aclose()

        # 3. Direct core.context.resolve_study_key inside profile_context raises ConfigurationError
        with profile_context("prod"):
            with pytest.raises(ConfigurationError, match="No study key provided"):
                resolve_study_key(None, requires_study_key=True)
            with study_context("CTX-STUDY"):
                assert resolve_study_key(None, requires_study_key=True) == "CTX-STUDY"

        # 4. Unprofiled mode preserves .env IMEDNET_STUDY_KEY fallback
        assert resolve_study_key(None, requires_study_key=True) == "DEV-DOTENV-STUDY"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("prod", "PROD"),
        ("PROD", "PROD"),
        ("  Production  ", "PROD"),
        ("live", "PROD"),
        ("uat", "UAT"),
        ("validation", "UAT"),
        ("VAL", "UAT"),
        ("staging", "STAGING"),
        ("stage", "STAGING"),
        ("qa", "STAGING"),
        ("dev", "STAGING"),
        ("development", "STAGING"),
        ("sandbox", "STAGING"),
        ("test", "STAGING"),
        ("sim", "SIM"),
        ("simulation", "SIM"),
        ("offline", "SIM"),
    ],
)
def test_normalize_environment_tier_aliases(raw: str, expected: str) -> None:
    """normalize_environment_tier maps all supported aliases to canonical uppercase tiers."""
    from imednet.profiles import normalize_environment_tier

    assert normalize_environment_tier(raw) == expected


def test_normalize_environment_tier_none_blank_and_invalid() -> None:
    """normalize_environment_tier returns None for empty input and rejects unrecognized tiers."""
    from imednet.profiles import normalize_environment_tier

    assert normalize_environment_tier(None) is None
    assert normalize_environment_tier("") is None
    assert normalize_environment_tier("   ") is None

    for invalid in ("production-eu", "unknown", "canary", 123):
        with pytest.raises(ConfigurationError) as exc_info:
            normalize_environment_tier(invalid)  # type: ignore[arg-type]
        message = str(exc_info.value)
        for tier in ("PROD", "UAT", "STAGING", "SIM"):
            assert tier in message


def test_profile_registry_environment_validation_normalization_and_omission(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """load_config_registry and upsert_profile validate/normalize tiers and omit None in TOML."""
    _clear_imednet_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))

    # 1. upsert_profile normalizes aliases and writes canonical uppercase to config.toml
    upsert_profile(
        ProfileConfig(
            name="prod-custom",
            base_url="https://test-gateway.internal",
            environment="production",
        ),
        path=cfg_path,
    )
    assert 'environment = "PROD"' in cfg_path.read_text(encoding="utf-8")
    loaded = load_config_registry(cfg_path).get("prod-custom")
    assert loaded is not None
    assert loaded.environment == "PROD"

    # 2. Omitting environment keeps it None and omits the key in serialized config.toml
    upsert_profile(
        ProfileConfig(
            name="legacy-none",
            base_url="https://edc.uat.imednetapi.com",
            environment=None,
        ),
        path=cfg_path,
    )
    loaded_none = load_config_registry(cfg_path).get("legacy-none")
    assert loaded_none is not None
    assert loaded_none.environment is None
    raw_sections = cfg_path.read_text(encoding="utf-8").split("[profiles.legacy-none]")
    assert len(raw_sections) == 2
    assert "environment =" not in raw_sections[1].split("[profiles.")[0]

    # 3. upsert_profile rejects invalid tier without modifying disk
    before_bytes = cfg_path.read_bytes()
    with pytest.raises(ConfigurationError) as exc_info:
        upsert_profile(
            ProfileConfig(name="bad-env", environment="production-eu"),
            path=cfg_path,
        )
    for tier in ("PROD", "UAT", "STAGING", "SIM"):
        assert tier in str(exc_info.value)
    assert cfg_path.read_bytes() == before_bytes

    # 4. TOML parsing normalizes both `environment` and legacy `tier` aliases
    alias_toml = tmp_path / "aliases.toml"
    alias_toml.write_text(
        """
[profiles.from-env]
environment = "live"

[profiles.from-tier]
tier = "val"

[profiles.legacy-omitted]
base_url = "https://edc.prod.imednetapi.com"
""",
        encoding="utf-8",
    )
    alias_reg = load_config_registry(alias_toml)
    assert alias_reg.profiles["from-env"].environment == "PROD"
    assert alias_reg.profiles["from-tier"].environment == "UAT"
    assert alias_reg.profiles["legacy-omitted"].environment is None

    # 5. TOML parsing rejects invalid `environment` and `tier` keys with allowed tier list
    for field_name in ("environment", "tier"):
        bad_toml = tmp_path / f"bad_{field_name}.toml"
        bad_toml.write_text(
            f'[profiles.broken]\n{field_name} = "production-eu"\n',
            encoding="utf-8",
        )
        with pytest.raises(ConfigurationError) as parse_exc:
            load_config_registry(bad_toml)
        for tier in ("PROD", "UAT", "STAGING", "SIM"):
            assert tier in str(parse_exc.value)


def test_clear_active_profile_preserves_profiles_and_is_idempotent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """clear_active_profile unsets active_profile atomically, keeps profiles, and is idempotent."""
    import os
    import stat

    from imednet.profiles import clear_active_profile

    _clear_imednet_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))

    # Idempotent no-op when config.toml does not exist
    reg_empty, prev_empty = clear_active_profile()
    assert prev_empty is None
    assert reg_empty.active_profile is None
    assert not cfg_path.exists()

    # Persist top-level active_study and an active profile with its own study_key
    set_active_study("TOP-STUDY")
    upsert_profile(
        ProfileConfig(
            name="uat",
            base_url="https://edc.uat.imednetapi.com",
            study_key="UAT-STUDY",
            simulation_mode=True,
        ),
        activate=True,
    )
    assert load_config_registry().active_profile == "uat"

    # Clearing active_profile removes active_profile while preserving [profiles.uat] and active_study
    reg_cleared, prev = clear_active_profile()
    assert prev == "uat"
    assert reg_cleared.active_profile is None
    assert "uat" in reg_cleared.profiles
    assert reg_cleared.profiles["uat"].study_key == "UAT-STUDY"
    assert reg_cleared.active_study == "TOP-STUDY"

    reloaded = load_config_registry()
    assert reloaded.active_profile is None
    assert reloaded.profiles["uat"].base_url == "https://edc.uat.imednetapi.com"
    assert reloaded.profiles["uat"].study_key == "UAT-STUDY"
    assert reloaded.resolve_study_key() == "TOP-STUDY"
    if os.name != "nt":
        assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600

    # Second clear is a safe idempotent no-op
    reg_again, prev_again = clear_active_profile()
    assert prev_again is None
    assert reg_again.active_profile is None


def test_clear_active_study_handles_unprofiled_profiled_env_missing_and_idempotent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """clear_active_study mirrors set_active_study target rules and is idempotent."""
    from imednet.profiles import clear_active_study

    _clear_imednet_env(monkeypatch)
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))

    # 1. Idempotent no-op when no study or config exists
    reg_none, target_none, prev_none = clear_active_study()
    assert target_none is None
    assert prev_none is None
    assert reg_none.active_study is None
    assert not cfg_path.exists()

    # 2. Unprofiled top-level active_study
    set_active_study("TOP-1")
    reg_top, target_top, prev_top = clear_active_study()
    assert target_top is None
    assert prev_top == "TOP-1"
    assert reg_top.active_study is None
    assert load_config_registry().active_study is None

    # Idempotent second clear on top-level
    _, target_top2, prev_top2 = clear_active_study()
    assert target_top2 is None
    assert prev_top2 is None

    # 3. Profiled active_profile clears only that profile's study_key and keeps top-level untouched
    set_active_study("TOP-PRESERVED")
    upsert_profile(
        ProfileConfig(
            name="uat",
            base_url="https://edc.uat.imednetapi.com",
            study_key="UAT-1",
            simulation_mode=True,
        ),
        activate=True,
    )
    upsert_profile(
        ProfileConfig(
            name="prod",
            base_url="https://edc.prod.imednetapi.com",
            study_key="PROD-1",
        ),
        activate=False,
    )

    reg_uat, target_uat, prev_uat = clear_active_study()
    assert target_uat == "uat"
    assert prev_uat == "UAT-1"
    assert reg_uat.profiles["uat"].study_key is None
    assert reg_uat.profiles["uat"].base_url == "https://edc.uat.imednetapi.com"
    assert reg_uat.profiles["prod"].study_key == "PROD-1"
    assert reg_uat.active_study == "TOP-PRESERVED"
    # Strict profile isolation preserved: uat does not inherit TOP-PRESERVED
    assert load_config_registry().resolve_study_key() is None

    # Idempotent clear on already unset profile study_key
    _, target_uat2, prev_uat2 = clear_active_study()
    assert target_uat2 == "uat"
    assert prev_uat2 is None

    # 4. Explicit profile argument overrides active_profile
    reg_prod, target_prod, prev_prod = clear_active_study(profile="prod")
    assert target_prod == "prod"
    assert prev_prod == "PROD-1"
    assert reg_prod.profiles["prod"].study_key is None

    # 5. IMEDNET_PROFILE env var selects target profile
    set_active_study("PROD-2", profile="prod")
    monkeypatch.setenv("IMEDNET_PROFILE", "prod")
    reg_env, target_env, prev_env = clear_active_study()
    assert target_env == "prod"
    assert prev_env == "PROD-2"
    assert reg_env.profiles["prod"].study_key is None
    monkeypatch.delenv("IMEDNET_PROFILE", raising=False)

    # 6. Missing explicit profile raises ConfigurationError
    with pytest.raises(ConfigurationError, match="not defined"):
        clear_active_study(profile="does-not-exist")


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory permissions only")
def test_save_config_registry_preserves_preexisting_shared_dir_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Saving to a pre-existing custom 0755 directory preserves 0755 and enforces 0600 on file."""
    from imednet.profiles import ConfigRegistry, save_config_registry

    _clear_imednet_env(monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    shared_dir = tmp_path / "shared_custom"
    shared_dir.mkdir(mode=0o755)
    os.chmod(shared_dir, 0o755)
    cfg_path = shared_dir / "config.toml"

    save_config_registry(ConfigRegistry(active_study="STUDY-1"), path=cfg_path)

    assert stat.S_IMODE(shared_dir.stat().st_mode) == 0o755
    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory permissions only")
def test_save_config_registry_hardens_newly_created_nested_dirs_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Newly created nested dirs get 0700 while pre-existing shared ancestor preserves 0755."""
    from imednet.profiles import ConfigRegistry, save_config_registry

    _clear_imednet_env(monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    shared_base = tmp_path / "shared_base"
    shared_base.mkdir(mode=0o755)
    os.chmod(shared_base, 0o755)

    nested_mid = shared_base / "new_mid"
    nested_leaf = nested_mid / "new_leaf"
    cfg_path = nested_leaf / "config.toml"

    save_config_registry(ConfigRegistry(active_study="STUDY-2"), path=cfg_path)

    assert stat.S_IMODE(shared_base.stat().st_mode) == 0o755
    assert stat.S_IMODE(nested_mid.stat().st_mode) == 0o700
    assert stat.S_IMODE(nested_leaf.stat().st_mode) == 0o700
    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory permissions only")
def test_save_config_registry_hardens_dedicated_default_dirs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Dedicated default config dirs (~/.imednet and $XDG_CONFIG_HOME/imednet) get 0700."""
    from imednet.profiles import ConfigRegistry, save_config_registry

    _clear_imednet_env(monkeypatch)
    fake_home = tmp_path / "home"
    home_imednet = fake_home / ".imednet"
    home_imednet.mkdir(parents=True)
    os.chmod(home_imednet, 0o755)
    monkeypatch.setenv("HOME", str(fake_home))

    cfg_home = home_imednet / "config.toml"
    save_config_registry(ConfigRegistry(active_study="STUDY-HOME"), path=cfg_home)
    assert stat.S_IMODE(home_imednet.stat().st_mode) == 0o700
    assert stat.S_IMODE(cfg_home.stat().st_mode) == 0o600

    xdg_base = tmp_path / "xdg_config"
    xdg_imednet = xdg_base / "imednet"
    xdg_imednet.mkdir(parents=True)
    os.chmod(xdg_base, 0o755)
    os.chmod(xdg_imednet, 0o755)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_base))

    cfg_xdg = xdg_imednet / "config.toml"
    save_config_registry(ConfigRegistry(active_study="STUDY-XDG"), path=cfg_xdg)
    assert stat.S_IMODE(xdg_base.stat().st_mode) == 0o755
    assert stat.S_IMODE(xdg_imednet.stat().st_mode) == 0o700
    assert stat.S_IMODE(cfg_xdg.stat().st_mode) == 0o600


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory permissions only")
def test_save_config_registry_resolve_oserror_falls_back_safely(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """OSError during default-dir path resolution does not raise and preserves custom dir mode."""
    from imednet.profiles import ConfigRegistry, save_config_registry

    _clear_imednet_env(monkeypatch)
    shared_dir = tmp_path / "shared_err"
    shared_dir.mkdir(mode=0o755)
    os.chmod(shared_dir, 0o755)
    cfg_path = shared_dir / "config.toml"

    def _raise_oserror(self: Path, strict: bool = False) -> Path:
        raise OSError("simulated resolve failure")

    monkeypatch.setattr(Path, "resolve", _raise_oserror)

    save_config_registry(ConfigRegistry(active_study="STUDY-ERR"), path=cfg_path)
    assert stat.S_IMODE(shared_dir.stat().st_mode) == 0o755
    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600
