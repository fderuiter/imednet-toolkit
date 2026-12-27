"""Unit tests for OIDCVerificationConfig and multi-environment OIDC isolation."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any

import httpx
import pytest

from imednet import AsyncImednetSDK, Config, ImednetSDK, OIDCVerificationConfig, load_config
from imednet.auth.oidc import OIDCAuth, _ApiKeyOIDCAuth, build_oidc_auth
from imednet.auth.strategy import AuthStrategy
from imednet.cli.utils.profiles import (
    AUTH_MODE_OIDC,
    ProfileSpec,
    build_profile_sdk,
    load_profile_registry,
    resolve_profile_config,
)
from imednet.config import merge_config_overrides
from imednet.core.base_client import BaseClient
from imednet.core.factory import ClientFactory
from imednet.errors import ConfigurationError, UnauthorizedError


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _make_hs256_jwt(claims: dict[str, Any], secret: str) -> str:
    header = {"alg": "HS256", "typ": "JWT"}
    signing_input = (
        f"{_b64url(json.dumps(header, separators=(',', ':')).encode('utf-8'))}."
        f"{_b64url(json.dumps(claims, separators=(',', ':')).encode('utf-8'))}"
    )
    signature = hmac.new(
        secret.encode("utf-8"),
        signing_input.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return f"{signing_input}.{_b64url(signature)}"


class _DummyBaseClient(BaseClient):
    def _create_client(self, auth: AuthStrategy) -> httpx.Client:
        return httpx.Client(headers=auth.get_headers())


def test_oidc_verification_config_frozen_normalization_and_repr_masking() -> None:
    """OIDCVerificationConfig is immutable, normalizes sequences, and masks public_key."""
    secret_key = "super-sensitive-hmac-signing-key"  # pragma: allowlist secret
    verification = OIDCVerificationConfig(
        issuer=" https://uat.idp.example ",
        audience=["aud-one", " aud-two "],
        jwks_url=" https://uat.idp.example/.well-known/jwks.json ",
        public_key=secret_key,
        algorithms=["HS256", " HS384 "],
        leeway=15,
    )

    assert verification.issuer == "https://uat.idp.example"
    assert verification.audience == ("aud-one", "aud-two")
    assert verification.jwks_url == "https://uat.idp.example/.well-known/jwks.json"
    assert verification.public_key == secret_key
    assert verification.algorithms == ("HS256", "HS384")
    assert verification.leeway == 15.0

    with pytest.raises(FrozenInstanceError):
        verification.issuer = "https://other.idp.example"  # type: ignore[misc]

    verification_repr = repr(verification)
    assert secret_key not in verification_repr
    assert verification_repr == (
        "OIDCVerificationConfig("
        "issuer='https://uat.idp.example', "
        "audience=('aud-one', 'aud-two'), "
        "jwks_url='https://uat.idp.example/.well-known/jwks.json', "
        "public_key='********', "
        "algorithms=('HS256', 'HS384'), "
        "leeway=15.0)"
    )

    cfg = Config(
        oidc_token="sensitive-oidc-bearer-token",  # pragma: allowlist secret  # noqa: S106
        oidc_verification=verification,
    )
    cfg_repr = repr(cfg)
    assert secret_key not in cfg_repr
    assert "sensitive-oidc-bearer-token" not in cfg_repr
    assert "public_key='********'" in cfg_repr

    empty_verification = OIDCVerificationConfig()
    assert "public_key=None" in repr(empty_verification)


def test_oidc_verification_config_from_env_and_load_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """from_env returns None when unset and parses all IMEDNET_OIDC_* variables once when set."""
    for key in (
        "IMEDNET_OIDC_ISSUER",
        "IMEDNET_OIDC_AUDIENCE",
        "IMEDNET_OIDC_JWKS_URL",
        "IMEDNET_OIDC_PUBLIC_KEY",
        "IMEDNET_OIDC_ALGORITHMS",
        "IMEDNET_OIDC_TOKEN",
    ):
        monkeypatch.delenv(key, raising=False)

    assert OIDCVerificationConfig.from_env() is None

    monkeypatch.setenv("IMEDNET_OIDC_ISSUER", "https://prod.idp.example")
    monkeypatch.setenv("IMEDNET_OIDC_AUDIENCE", "imednet-prod")
    monkeypatch.setenv("IMEDNET_OIDC_JWKS_URL", "https://prod.idp.example/jwks.json")
    monkeypatch.setenv("IMEDNET_OIDC_PUBLIC_KEY", "prod-hmac-secret")  # pragma: allowlist secret
    monkeypatch.setenv("IMEDNET_OIDC_ALGORITHMS", "HS256, HS384")
    monkeypatch.setenv("IMEDNET_OIDC_TOKEN", "opaque-prod-token")

    from_env = OIDCVerificationConfig.from_env()
    assert from_env == OIDCVerificationConfig(
        issuer="https://prod.idp.example",
        audience="imednet-prod",
        jwks_url="https://prod.idp.example/jwks.json",
        public_key="prod-hmac-secret",  # pragma: allowlist secret
        algorithms=("HS256", "HS384"),
    )

    loaded = load_config()
    assert loaded.oidc_verification == from_env

    # merge_config_overrides preserves explicit oidc_verification without reading os.environ
    uat_verification = OIDCVerificationConfig(
        issuer="https://uat.idp.example",
        audience="imednet-uat",
        public_key="uat-hmac-secret",  # pragma: allowlist secret
        algorithms=("HS256",),
    )
    isolated = merge_config_overrides(
        Config(oidc_token="opaque-uat-token"),  # noqa: S106
        oidc_verification=uat_verification,
    )
    assert isolated.oidc_verification == uat_verification
    assert merge_config_overrides(isolated) is isolated


def test_oidc_auth_and_build_oidc_auth_allow_env_fallback_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """allow_env_fallback=False skips global IMEDNET_OIDC_* env reads while True preserves them."""
    now = int(time.time())
    prod_secret = "prod-signing-secret"  # pragma: allowlist secret
    uat_secret = "uat-signing-secret"  # pragma: allowlist secret

    monkeypatch.setenv("IMEDNET_OIDC_ISSUER", "https://prod.idp.example")
    monkeypatch.setenv("IMEDNET_OIDC_AUDIENCE", "imednet-prod")
    monkeypatch.setenv("IMEDNET_OIDC_PUBLIC_KEY", prod_secret)
    monkeypatch.setenv("IMEDNET_OIDC_ALGORITHMS", "HS256")

    prod_token = _make_hs256_jwt(
        {
            "sub": "prod-user",
            "iss": "https://prod.idp.example",
            "aud": "imednet-prod",
            "exp": now + 600,
        },
        prod_secret,
    )
    uat_token = _make_hs256_jwt(
        {
            "sub": "uat-user",
            "iss": "https://uat.idp.example",
            "aud": "imednet-uat",
            "exp": now + 600,
        },
        uat_secret,
    )

    # Backward-compatible default: allow_env_fallback=True reads ambient env vars
    direct_prod = OIDCAuth(prod_token)
    assert direct_prod.get_user_id() == "prod-user"

    # allow_env_fallback=False ignores ambient env vars completely
    isolated_uat = OIDCAuth(
        uat_token,
        public_key=uat_secret,
        issuer="https://uat.idp.example",
        algorithms=["HS256"],
        allow_env_fallback=False,
    )
    assert isolated_uat.audience is None
    assert isolated_uat.get_headers() == {"Authorization": f"Bearer {uat_token}"}
    assert isolated_uat.get_user_id() == "uat-user"

    # build_oidc_auth forwards verification fields to both OIDCAuth and _ApiKeyOIDCAuth
    uat_verification = OIDCVerificationConfig(
        issuer="https://uat.idp.example",
        audience=("imednet-uat", "imednet-uat-alt"),
        public_key=uat_secret,
        algorithms=("HS256",),
        leeway=30.0,
    )
    built_oidc = build_oidc_auth(
        uat_token,
        verification=uat_verification,
        allow_env_fallback=False,
    )
    assert built_oidc.get_user_id() == "uat-user"
    assert built_oidc.leeway == 30.0

    built_composed = build_oidc_auth(
        uat_token,
        api_key="uat-api-key",  # pragma: allowlist secret
        security_key="uat-sec-key",  # pragma: allowlist secret
        verification=uat_verification,
        allow_env_fallback=False,
    )
    assert isinstance(built_composed, _ApiKeyOIDCAuth)
    headers = built_composed.get_headers()
    assert headers["Authorization"] == f"Bearer {uat_token}"
    assert headers["x-api-key"] == "uat-api-key"
    assert headers["x-imn-security-key"] == "uat-sec-key"


@pytest.mark.asyncio
async def test_multi_idp_sdk_async_sdk_base_client_and_factory_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two isolated sync/async SDK clients validate distinct IdP tokens despite conflicting env."""
    now = int(time.time())
    ambient_secret = "ambient-global-secret"  # pragma: allowlist secret
    prod_secret = "prod-tenant-secret"  # pragma: allowlist secret
    uat_secret = "uat-tenant-secret"  # pragma: allowlist secret

    monkeypatch.setenv("IMEDNET_OIDC_ISSUER", "https://ambient.idp.example")
    monkeypatch.setenv("IMEDNET_OIDC_AUDIENCE", "ambient-aud")
    monkeypatch.setenv("IMEDNET_OIDC_PUBLIC_KEY", ambient_secret)
    monkeypatch.setenv("IMEDNET_OIDC_ALGORITHMS", "HS256")

    prod_token = _make_hs256_jwt(
        {"sub": "prod-sub", "iss": "https://prod.idp.example", "aud": "prod-aud", "exp": now + 600},
        prod_secret,
    )
    uat_token = _make_hs256_jwt(
        {"sub": "uat-sub", "iss": "https://uat.idp.example", "aud": "uat-aud", "exp": now + 600},
        uat_secret,
    )

    prod_cfg = Config(
        base_url="https://prod.imednet.example",
        oidc_token=prod_token,
        oidc_verification=OIDCVerificationConfig(
            issuer="https://prod.idp.example",
            audience="prod-aud",
            public_key=prod_secret,
            algorithms=("HS256",),
        ),
    )
    uat_cfg = Config(
        base_url="https://uat.imednet.example",
        oidc_token=uat_token,
        oidc_verification=OIDCVerificationConfig(
            issuer="https://uat.idp.example",
            audience="uat-aud",
            public_key=uat_secret,
            algorithms=("HS256",),
        ),
    )

    # 1. Concurrent sync ImednetSDK instances
    with ImednetSDK(config=prod_cfg) as prod_sdk, ImednetSDK(config=uat_cfg) as uat_sdk:
        assert prod_sdk.auth.get_headers() == {"Authorization": f"Bearer {prod_token}"}
        assert uat_sdk.auth.get_headers() == {"Authorization": f"Bearer {uat_token}"}
        assert isinstance(prod_sdk.auth, OIDCAuth)
        assert isinstance(uat_sdk.auth, OIDCAuth)
        assert prod_sdk.auth.get_user_id() == "prod-sub"
        assert uat_sdk.auth.get_user_id() == "uat-sub"

    # 2. Concurrent AsyncImednetSDK instances
    async with (
        AsyncImednetSDK(config=prod_cfg) as async_prod,
        AsyncImednetSDK(config=uat_cfg) as async_uat,
    ):
        assert async_prod.auth.get_headers() == {"Authorization": f"Bearer {prod_token}"}
        assert async_uat.auth.get_headers() == {"Authorization": f"Bearer {uat_token}"}

    # 3. BaseClient directly
    base_uat = _DummyBaseClient(config=uat_cfg)
    try:
        assert base_uat._client.headers["Authorization"] == f"Bearer {uat_token}"
    finally:
        base_uat._client.close()

    # 4. ClientFactory directly
    factory_client = ClientFactory.create_client(uat_cfg)
    try:
        assert factory_client.auth.get_headers() == {"Authorization": f"Bearer {uat_token}"}
    finally:
        factory_client.close()

    # 5. Mismatched issuer still raises 401 UnauthorizedError
    wrong_cfg = Config(
        base_url="https://uat.imednet.example",
        oidc_token=uat_token,
        oidc_verification=OIDCVerificationConfig(
            issuer="https://wrong.idp.example",
            audience="uat-aud",
            public_key=uat_secret,
            algorithms=("HS256",),
        ),
    )
    with ImednetSDK(config=wrong_cfg) as wrong_sdk:
        with pytest.raises(UnauthorizedError):
            wrong_sdk.auth.get_headers()


def test_profile_spec_and_build_profile_sdk_isolate_oidc_verification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Named profiles forbid plaintext oidc_public_key and isolate UAT OIDC from ambient Prod env."""
    now = int(time.time())
    prod_secret = "prod-env-hmac-secret"  # pragma: allowlist secret
    uat_secret = "uat-profile-hmac-secret"  # pragma: allowlist secret

    # Ambient process environment targets Production
    monkeypatch.setenv("IMEDNET_OIDC_ISSUER", "https://prod.idp.example")
    monkeypatch.setenv("IMEDNET_OIDC_AUDIENCE", "prod-aud")
    monkeypatch.setenv("IMEDNET_OIDC_PUBLIC_KEY", prod_secret)
    monkeypatch.setenv("IMEDNET_OIDC_ALGORITHMS", "HS256")
    monkeypatch.setenv("IMEDNET_OIDC_TOKEN", "ambient-prod-token")

    uat_token = _make_hs256_jwt(
        {
            "sub": "uat-operator",
            "iss": "https://uat.idp.example",
            "aud": "uat-aud",
            "exp": now + 600,
        },
        uat_secret,
    )

    # 1. Plaintext oidc_public_key in profiles.toml is rejected
    bad_toml = tmp_path / "bad_profiles.toml"
    bad_toml.write_text(
        '[profiles.bad]\nbase_url = "https://uat.imednetapi.com"\noidc_public_key = "plaintext"\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigurationError, match="must not store plaintext secret"):
        load_profile_registry(bad_toml)

    # 2. Valid profiles.toml with env_file and OIDC verification metadata
    uat_env_file = tmp_path / "uat.env"
    uat_env_file.write_text(
        f"IMEDNET_OIDC_TOKEN={uat_token}\n"
        f"UAT_OIDC_PUBKEY={uat_secret}\n"
        "IMEDNET_OIDC_ISSUER=https://envfile-overridden.idp.example\n"
        "IMEDNET_OIDC_AUDIENCE=uat-aud\n"
        "IMEDNET_OIDC_ALGORITHMS=HS256\n",
        encoding="utf-8",
    )
    good_toml = tmp_path / "profiles.toml"
    good_toml.write_text(
        f"""
default_profile = "uat"

[profiles.uat]
base_url = "https://uat.imednetapi.com"
environment = "UAT"
auth_mode = "oidc"
env_file = "{uat_env_file.as_posix()}"
oidc_issuer = "https://uat.idp.example"
oidc_public_key_env = "UAT_OIDC_PUBKEY"
oidc_algorithms = ["HS256"]
""",
        encoding="utf-8",
    )

    env_snapshot_before = dict(os.environ)
    registry = load_profile_registry(good_toml)
    uat_profile = registry.get("uat")
    assert uat_profile is not None
    assert uat_profile.oidc_issuer == "https://uat.idp.example"
    assert uat_profile.oidc_algorithms == ("HS256",)
    assert uat_profile.oidc_public_key_env == "UAT_OIDC_PUBKEY"

    cfg = resolve_profile_config(uat_profile)
    assert cfg.oidc_token == uat_token
    assert cfg.oidc_verification is not None
    assert cfg.oidc_verification.issuer == "https://uat.idp.example"
    assert cfg.oidc_verification.audience == "uat-aud"
    assert cfg.oidc_verification.public_key == uat_secret
    assert cfg.oidc_verification.algorithms == ("HS256",)

    with build_profile_sdk(uat_profile) as uat_sdk:
        assert isinstance(uat_sdk.auth, OIDCAuth)
        assert uat_sdk.auth.get_headers() == {"Authorization": f"Bearer {uat_token}"}
        assert uat_sdk.auth.get_user_id() == "uat-operator"

    # Verify os.environ was never mutated during profile resolution or SDK creation
    assert dict(os.environ) == env_snapshot_before

    # 3. Profile with env_file omitting IMEDNET_OIDC_AUDIENCE does NOT inherit ambient prod audience
    uat_no_aud_env = tmp_path / "uat_no_aud.env"
    uat_no_aud_env.write_text(
        f"IMEDNET_OIDC_TOKEN={uat_token}\n"
        f"IMEDNET_OIDC_PUBLIC_KEY={uat_secret}\n"
        "IMEDNET_OIDC_ISSUER=https://uat.idp.example\n"
        "IMEDNET_OIDC_ALGORITHMS=HS256\n",
        encoding="utf-8",
    )
    uat_no_aud_profile = ProfileSpec(
        name="uat-no-aud",
        base_url="https://uat.imednetapi.com",
        auth_mode=AUTH_MODE_OIDC,
        env_file=str(uat_no_aud_env),
    )
    with build_profile_sdk(uat_no_aud_profile) as sdk_no_aud:
        assert sdk_no_aud.config.oidc_verification is not None
        assert sdk_no_aud.config.oidc_verification.audience is None
        assert sdk_no_aud.auth.get_headers() == {"Authorization": f"Bearer {uat_token}"}


def test_profile_oidc_public_key_dynamic_cli_redaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ProfileSpec.secret_env_vars and CLI redaction scrub custom and env_file OIDC public keys."""
    from imednet.cli._redaction import (
        _extract_config_secrets,
        redact_cli_secrets,
        set_active_profile_secrets,
    )

    custom_env_secret = "custom-oidc-env-hmac-secret-999"  # pragma: allowlist secret
    env_file_secret = "env-file-only-oidc-hmac-secret-888"  # pragma: allowlist secret
    uat_token = _make_hs256_jwt(
        {"sub": "uat-user", "iss": "https://uat.idp.example", "exp": int(time.time()) + 600},
        env_file_secret,
    )

    monkeypatch.setenv("CUSTOM_UAT_OIDC_PUBKEY", custom_env_secret)

    profile_custom = ProfileSpec(
        name="uat-custom-key",
        base_url="https://uat.imednetapi.com",
        auth_mode=AUTH_MODE_OIDC,
        oidc_token_env="CUSTOM_UAT_OIDC_TOKEN",
        oidc_public_key_env="CUSTOM_UAT_OIDC_PUBKEY",
    )
    assert profile_custom.secret_env_vars == (
        "CUSTOM_UAT_OIDC_TOKEN",
        "CUSTOM_UAT_OIDC_PUBKEY",
    )

    env_file = tmp_path / "uat_redact.env"
    env_file.write_text(
        f"IMEDNET_OIDC_TOKEN={uat_token}\n"
        f"IMEDNET_OIDC_PUBLIC_KEY={env_file_secret}\n"
        "IMEDNET_OIDC_ISSUER=https://uat.idp.example\n"
        "IMEDNET_OIDC_ALGORITHMS=HS256\n",
        encoding="utf-8",
    )
    profile_env_file = ProfileSpec(
        name="uat-env-file",
        base_url="https://uat.imednetapi.com",
        auth_mode=AUTH_MODE_OIDC,
        env_file=str(env_file),
        oidc_public_key_env="CUSTOM_UAT_OIDC_PUBKEY",
    )

    try:
        cfg = resolve_profile_config(profile_env_file)
        assert cfg.oidc_verification is not None
        assert cfg.oidc_verification.public_key == custom_env_secret
        assert custom_env_secret in _extract_config_secrets(cfg)

        redacted_custom = redact_cli_secrets(f"Failed verifying with {custom_env_secret}")
        assert custom_env_secret not in redacted_custom
        assert "********" in redacted_custom

        # Profile reading IMEDNET_OIDC_PUBLIC_KEY solely from env_file (not in os.environ)
        profile_only_file = ProfileSpec(
            name="uat-only-file",
            base_url="https://uat.imednetapi.com",
            auth_mode=AUTH_MODE_OIDC,
            env_file=str(env_file),
        )
        cfg_file = resolve_profile_config(profile_only_file)
        assert cfg_file.oidc_verification is not None
        assert cfg_file.oidc_verification.public_key == env_file_secret
        assert env_file_secret in _extract_config_secrets(cfg_file)

        redacted_file = redact_cli_secrets(f"Failed verifying with {env_file_secret}")
        assert env_file_secret not in redacted_file
        assert "********" in redacted_file
    finally:
        set_active_profile_secrets()


def test_load_config_named_profile_oidc_isolation_and_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """load_config isolates named-profile OIDC verification from ambient IMEDNET_OIDC_* env vars."""
    from imednet.profiles import CONFIG_FILE_ENV, PROFILE_ENV, ProfileConfig, upsert_profile

    for key in (
        "IMEDNET_API_KEY",
        "IMEDNET_SECURITY_KEY",
        "IMEDNET_OIDC_TOKEN",
        "IMEDNET_OIDC_ISSUER",
        "IMEDNET_OIDC_AUDIENCE",
        "IMEDNET_OIDC_JWKS_URL",
        "IMEDNET_OIDC_ALGORITHMS",
        "IMEDNET_OIDC_PUBLIC_KEY",
        "PROD_OIDC_PUBKEY",
        PROFILE_ENV,
        CONFIG_FILE_ENV,
    ):
        monkeypatch.delenv(key, raising=False)

    # Ambient staging OIDC variables that must NOT leak into named profiles
    monkeypatch.setenv("IMEDNET_OIDC_ISSUER", "https://staging.idp.example")
    monkeypatch.setenv("IMEDNET_OIDC_AUDIENCE", "staging-aud")
    monkeypatch.setenv("IMEDNET_OIDC_JWKS_URL", "https://staging.idp.example/jwks.json")
    monkeypatch.setenv("IMEDNET_OIDC_ALGORITHMS", "RS256")
    monkeypatch.setenv(
        "IMEDNET_OIDC_PUBLIC_KEY",
        "ambient-staging-key",  # pragma: allowlist secret
    )

    prod_key = "prod-profile-hmac-key"  # pragma: allowlist secret
    monkeypatch.setenv("PROD_OIDC_PUBKEY", prod_key)

    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    upsert_profile(
        ProfileConfig(
            name="prod",
            base_url="https://edc.prod.imednetapi.com",
            oidc_issuer="https://prod.idp.example",
            oidc_audience="prod-aud",
            oidc_jwks_url="https://prod.idp.example/jwks.json",
            oidc_algorithms=("HS256", "HS384"),
            oidc_public_key_env="PROD_OIDC_PUBKEY",
            oidc_leeway=25.5,
        ),
        path=cfg_path,
    )
    upsert_profile(
        ProfileConfig(
            name="minimal",
            base_url="https://edc.minimal.imednetapi.com",
        ),
        path=cfg_path,
    )
    upsert_profile(
        ProfileConfig(
            name="partial",
            base_url="https://edc.partial.imednetapi.com",
            oidc_issuer="https://partial.idp.example",
        ),
        path=cfg_path,
    )

    # 1. Named profile builds OIDCVerificationConfig strictly from profile fields + oidc_public_key_env
    prod_cfg = load_config(
        profile="prod",
        oidc_token="prod-token",  # noqa: S106
        config_file=cfg_path,
    )
    assert prod_cfg.oidc_verification == OIDCVerificationConfig(
        issuer="https://prod.idp.example",
        audience="prod-aud",
        jwks_url="https://prod.idp.example/jwks.json",
        public_key=prod_key,
        algorithms=("HS256", "HS384"),
        leeway=25.5,
    )

    # 2. Named profile with NO OIDC fields resolves to None (does not inherit ambient env)
    minimal_cfg = load_config(
        profile="minimal",
        oidc_token="minimal-token",  # noqa: S106
        config_file=cfg_path,
    )
    assert minimal_cfg.oidc_verification is None

    # 3. Partial named profile does not mix ambient audience/public_key/algorithms
    partial_cfg = load_config(
        profile="partial",
        oidc_token="partial-token",  # noqa: S106
        config_file=cfg_path,
    )
    assert partial_cfg.oidc_verification == OIDCVerificationConfig(
        issuer="https://partial.idp.example",
        audience=None,
        jwks_url=None,
        public_key=None,
        algorithms=None,
        leeway=0.0,
    )

    # 4. Explicit oidc_verification takes highest precedence over named profile and ambient env
    explicit_verification = OIDCVerificationConfig(
        issuer="https://explicit.idp.example",
        audience="explicit-aud",
        algorithms=("ES256",),
        leeway=5.0,
    )
    explicit_cfg = load_config(
        profile="prod",
        oidc_token="prod-token",  # noqa: S106
        oidc_verification=explicit_verification,
        config_file=cfg_path,
    )
    assert explicit_cfg.oidc_verification == explicit_verification

    # 5. Unprofiled load retains OIDCVerificationConfig.from_env() fallback
    unprofiled_cfg = load_config(
        oidc_token="ambient-token",  # noqa: S106
        config_file=cfg_path,
    )
    assert unprofiled_cfg.profile is None
    assert unprofiled_cfg.oidc_verification == OIDCVerificationConfig(
        issuer="https://staging.idp.example",
        audience="staging-aud",
        jwks_url="https://staging.idp.example/jwks.json",
        public_key="ambient-staging-key",  # pragma: allowlist secret
        algorithms=("RS256",),
        leeway=0.0,
    )


@pytest.mark.asyncio
async def test_sdk_async_sdk_and_clients_propagate_oidc_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ImednetSDK, AsyncImednetSDK, BaseClient, Client, and AsyncClient propagate oidc_verification."""
    from imednet.core.async_client import AsyncClient
    from imednet.core.client import Client

    now = int(time.time())
    ambient_secret = "ambient-global-secret"  # pragma: allowlist secret
    custom_secret = "custom-constructor-secret"  # pragma: allowlist secret
    override_secret = "override-constructor-secret"  # pragma: allowlist secret

    monkeypatch.setenv("IMEDNET_OIDC_ISSUER", "https://ambient.idp.example")
    monkeypatch.setenv("IMEDNET_OIDC_AUDIENCE", "ambient-aud")
    monkeypatch.setenv("IMEDNET_OIDC_PUBLIC_KEY", ambient_secret)
    monkeypatch.setenv("IMEDNET_OIDC_ALGORITHMS", "HS256")

    custom_token = _make_hs256_jwt(
        {
            "sub": "custom-sub",
            "iss": "https://custom.idp.example",
            "aud": "custom-aud",
            "exp": now + 600,
        },
        custom_secret,
    )
    override_token = _make_hs256_jwt(
        {
            "sub": "override-sub",
            "iss": "https://override.idp.example",
            "aud": "override-aud",
            "exp": now + 600,
        },
        override_secret,
    )

    custom_verification = OIDCVerificationConfig(
        issuer="https://custom.idp.example",
        audience="custom-aud",
        public_key=custom_secret,
        algorithms=("HS256",),
        leeway=12.0,
    )
    override_verification = OIDCVerificationConfig(
        issuer="https://override.idp.example",
        audience="override-aud",
        public_key=override_secret,
        algorithms=("HS256",),
        leeway=20.0,
    )
    base_cfg = Config(
        base_url="https://edc.example",
        oidc_token=override_token,
        oidc_verification=custom_verification,
    )

    # 1. ImednetSDK direct and config-override paths
    with ImednetSDK(
        base_url="https://edc.example",
        oidc_token=custom_token,
        oidc_verification=custom_verification,
    ) as sdk:
        assert sdk.config.oidc_verification == custom_verification
        assert isinstance(sdk.auth, OIDCAuth)
        assert sdk.auth.get_user_id() == "custom-sub"
        assert sdk.auth.leeway == 12.0

    with ImednetSDK(config=base_cfg, oidc_verification=override_verification) as sdk_override:
        assert sdk_override.config.oidc_verification == override_verification
        assert isinstance(sdk_override.auth, OIDCAuth)
        assert sdk_override.auth.get_user_id() == "override-sub"
        assert sdk_override.auth.leeway == 20.0

    # 2. AsyncImednetSDK direct and config-override paths
    async with AsyncImednetSDK(
        base_url="https://edc.example",
        oidc_token=custom_token,
        oidc_verification=custom_verification,
    ) as async_sdk:
        assert async_sdk.config.oidc_verification == custom_verification
        assert isinstance(async_sdk.auth, OIDCAuth)
        assert async_sdk.auth.get_user_id() == "custom-sub"

    async with AsyncImednetSDK(
        config=base_cfg, oidc_verification=override_verification
    ) as async_override:
        assert async_override.config.oidc_verification == override_verification
        assert isinstance(async_override.auth, OIDCAuth)
        assert async_override.auth.get_user_id() == "override-sub"

    # 3. BaseClient, Client, and AsyncClient direct and config-override paths
    base_client = _DummyBaseClient(
        base_url="https://edc.example",
        oidc_token=custom_token,
        oidc_verification=custom_verification,
    )
    try:
        assert base_client.config.oidc_verification == custom_verification
        assert isinstance(base_client.auth, OIDCAuth)
        assert base_client.auth.get_user_id() == "custom-sub"
    finally:
        base_client._client.close()

    base_override = _DummyBaseClient(config=base_cfg, oidc_verification=override_verification)
    try:
        assert base_override.config.oidc_verification == override_verification
        assert isinstance(base_override.auth, OIDCAuth)
        assert base_override.auth.get_user_id() == "override-sub"
    finally:
        base_override._client.close()

    with Client(
        base_url="https://edc.example",
        oidc_token=custom_token,
        oidc_verification=custom_verification,
    ) as sync_client:
        assert sync_client.config.oidc_verification == custom_verification

    async with AsyncClient(
        base_url="https://edc.example",
        oidc_token=custom_token,
        oidc_verification=custom_verification,
    ) as async_client:
        assert async_client.config.oidc_verification == custom_verification


def test_resolve_profile_config_propagates_oidc_leeway_and_isolates_cwd_dotenv_public_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """resolve_profile_config preserves oidc_leeway across sources and isolates CWD .env pubkeys."""
    from imednet.profiles import CONFIG_FILE_ENV, ProfileConfig, upsert_profile

    now = int(time.time())
    prod_secret = "prod-leeway-hmac-secret"  # pragma: allowlist secret
    expired_within_leeway_token = _make_hs256_jwt(
        {
            "sub": "leeway-user",
            "iss": "https://prod.idp.example",
            "aud": "prod-aud",
            "exp": now - 20,
        },
        prod_secret,
    )

    (tmp_path / ".env").write_text(
        "PROD_OIDC_PUBKEY=cwd-leaked-secret\n"  # pragma: allowlist secret
        "IMEDNET_OIDC_TOKEN=cwd-leaked-token\n",  # pragma: allowlist secret
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.setenv("IMEDNET_PROFILES_FILE", str(tmp_path / "missing-profiles.toml"))
    for var in (
        "IMEDNET_API_KEY",
        "IMEDNET_SECURITY_KEY",
        "IMEDNET_OIDC_TOKEN",
        "PROD_OIDC_PUBKEY",
    ):
        monkeypatch.delenv(var, raising=False)

    upsert_profile(
        ProfileConfig(
            name="prod",
            base_url="https://edc.prod.imednetapi.com",
            auth_mode="oidc",
            oidc_issuer="https://prod.idp.example",
            oidc_audience="prod-aud",
            oidc_algorithms=("HS256",),
            oidc_public_key_env="PROD_OIDC_PUBKEY",
            oidc_leeway=45.0,
        ),
        path=cfg_path,
    )

    # 1. Named profile ignores PROD_OIDC_PUBKEY in CWD .env while preserving oidc_leeway=45.0
    prod_spec = load_profile_registry().get("prod")
    assert prod_spec is not None
    assert prod_spec.oidc_leeway == 45.0

    monkeypatch.setenv("IMEDNET_OIDC_TOKEN", expired_within_leeway_token)
    cfg_no_env_key = resolve_profile_config(prod_spec)
    assert cfg_no_env_key.oidc_verification is not None
    assert cfg_no_env_key.oidc_verification.leeway == 45.0
    assert cfg_no_env_key.oidc_verification.public_key is None

    # 2. With PROD_OIDC_PUBKEY in os.environ, build_profile_sdk verifies JWT with 45.0s leeway
    monkeypatch.setenv("PROD_OIDC_PUBKEY", prod_secret)
    with build_profile_sdk(prod_spec) as prod_sdk:
        assert prod_sdk.config.oidc_verification is not None
        assert prod_sdk.config.oidc_verification.leeway == 45.0
        assert isinstance(prod_sdk.auth, OIDCAuth)
        assert prod_sdk.auth.leeway == 45.0
        assert prod_sdk.auth.get_user_id() == "leeway-user"

    # 3. Legacy profiles.toml propagates oidc_leeway
    legacy_toml = tmp_path / "legacy_profiles.toml"
    legacy_toml.write_text(
        """
[profiles.legacy-oidc]
base_url = "https://uat.imednetapi.com"
auth_mode = "oidc"
oidc_issuer = "https://prod.idp.example"
oidc_leeway = 30.0
""",
        encoding="utf-8",
    )
    legacy_spec = load_profile_registry(legacy_toml).get("legacy-oidc")
    assert legacy_spec is not None
    legacy_cfg = resolve_profile_config(legacy_spec)
    assert legacy_cfg.oidc_verification is not None
    assert legacy_cfg.oidc_verification.leeway == 30.0

    # 4. Explicit profile env_file falls back to IMEDNET_OIDC_LEEWAY when profile.oidc_leeway is None
    env_file = tmp_path / "uat.env"
    env_file.write_text(
        f"IMEDNET_OIDC_TOKEN={expired_within_leeway_token}\n"
        f"IMEDNET_OIDC_PUBLIC_KEY={prod_secret}\n"
        "IMEDNET_OIDC_ISSUER=https://prod.idp.example\n"
        "IMEDNET_OIDC_AUDIENCE=prod-aud\n"
        "IMEDNET_OIDC_ALGORITHMS=HS256\n"
        "IMEDNET_OIDC_LEEWAY=35.5\n",
        encoding="utf-8",
    )
    env_file_spec = ProfileSpec(
        name="uat-env-leeway",
        base_url="https://uat.imednetapi.com",
        auth_mode=AUTH_MODE_OIDC,
        env_file=str(env_file),
    )
    env_file_cfg = resolve_profile_config(env_file_spec)
    assert env_file_cfg.oidc_verification is not None
    assert env_file_cfg.oidc_verification.leeway == 35.5

    # 5. Explicit profile.oidc_leeway=0.0 overrides env_file IMEDNET_OIDC_LEEWAY
    zero_leeway_spec = ProfileSpec(
        name="uat-zero-leeway",
        base_url="https://uat.imednetapi.com",
        auth_mode=AUTH_MODE_OIDC,
        env_file=str(env_file),
        oidc_leeway=0.0,
    )
    zero_cfg = resolve_profile_config(zero_leeway_spec)
    assert zero_cfg.oidc_verification is not None
    assert zero_cfg.oidc_verification.leeway == 0.0

    # 6. Invalid IMEDNET_OIDC_LEEWAY in env_file raises ConfigurationError
    for bad_val, match in (
        ("-5", "non-negative"),
        ("not-a-float", "must be a number"),
        ("inf", "finite"),
    ):
        bad_env = tmp_path / "bad_leeway.env"
        bad_env.write_text(
            f"IMEDNET_OIDC_TOKEN={expired_within_leeway_token}\nIMEDNET_OIDC_LEEWAY={bad_val}\n",
            encoding="utf-8",
        )
        bad_spec = ProfileSpec(
            name="uat-bad-leeway",
            base_url="https://uat.imednetapi.com",
            auth_mode=AUTH_MODE_OIDC,
            env_file=str(bad_env),
        )
        with pytest.raises(ConfigurationError, match=match):
            resolve_profile_config(bad_spec)
