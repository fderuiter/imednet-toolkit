"""Unit tests for lazy CredentialSource OIDC token refresh and SDK config_file support."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from imednet.auth.credentials import Credentials, MemoryCredentialStore
from imednet.auth.oidc import OIDCAuth, _ApiKeyOIDCAuth, build_oidc_auth
from imednet.config import Config, OIDCVerificationConfig, load_config, merge_config_overrides
from imednet.core.client import Client
from imednet.core.factory import ClientFactory
from imednet.errors import ConfigurationError, UnauthorizedError
from imednet.sdk import AsyncImednetSDK, ImednetSDK

_TEST_SECRET = "unit-test-hmac-secret-key"  # pragma: allowlist secret
_TEST_ISSUER = "https://idp.example.test"
_TEST_AUDIENCE = "imednet-api"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _make_hs256_jwt(
    claims: dict[str, Any],
    *,
    secret: str = _TEST_SECRET,
    header: dict[str, Any] | None = None,
) -> str:
    hdr = header if header is not None else {"alg": "HS256", "typ": "JWT"}
    signing_input = (
        f"{_b64url(json.dumps(hdr, separators=(',', ':')).encode('utf-8'))}."
        f"{_b64url(json.dumps(claims, separators=(',', ':')).encode('utf-8'))}"
    )
    signature = hmac.new(
        secret.encode("utf-8"),
        signing_input.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return f"{signing_input}.{_b64url(signature)}"


def _make_verification() -> OIDCVerificationConfig:
    return OIDCVerificationConfig(
        issuer=_TEST_ISSUER,
        audience=_TEST_AUDIENCE,
        public_key=_TEST_SECRET,
        algorithms=("HS256",),
    )


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "IMEDNET_API_KEY",
        "IMEDNET_SECURITY_KEY",
        "IMEDNET_OIDC_TOKEN",
        "IMEDNET_OIDC_PUBLIC_KEY",
        "IMEDNET_OIDC_JWKS_URL",
        "IMEDNET_OIDC_AUDIENCE",
        "IMEDNET_OIDC_ALGORITHMS",
        "IMEDNET_OIDC_ISSUER",
        "IMEDNET_PROFILE",
        "IMEDNET_CONFIG_FILE",
        "IMEDNET_SIMULATION_MODE",
    ):
        monkeypatch.delenv(key, raising=False)


class _LeakyReprSource:
    """Custom CredentialSource whose __repr__ deliberately contains secret-like text."""

    def __init__(self, secret_marker: str, credentials: Credentials | None = None) -> None:
        self._secret_marker = secret_marker
        self._credentials = credentials

    def get_credentials(self) -> Credentials | None:
        return self._credentials

    def __repr__(self) -> str:
        return f"_LeakyReprSource(secret={self._secret_marker!r})"


def test_config_retains_credential_source_and_redacts_repr() -> None:
    """load_config and merge_config_overrides retain credential_source without leaking repr."""
    now = int(time.time())
    token = _make_hs256_jwt(
        {"sub": "user-1", "iss": _TEST_ISSUER, "aud": _TEST_AUDIENCE, "exp": now + 600}
    )
    marker = "super-leaky-vault-credential-marker"  # pragma: allowlist secret
    source = _LeakyReprSource(marker, Credentials(oidc_token=token))

    loaded = load_config(credential_source=source, oidc_verification=_make_verification())
    assert loaded.credential_source is source
    assert marker not in repr(loaded)
    assert token not in repr(loaded)
    assert "credential_source='********'" in repr(loaded)

    merged_same = merge_config_overrides(loaded, timeout=45.0)
    assert merged_same.credential_source is source
    assert merged_same.timeout == 45.0

    other_source = MemoryCredentialStore(Credentials(oidc_token=token))
    merged_replaced = merge_config_overrides(loaded, credential_source=other_source)
    assert merged_replaced.credential_source is other_source
    assert merged_replaced is not loaded

    plain_cfg = Config(oidc_token="opaque-token")  # noqa: S106
    assert "credential_source=None" in repr(plain_cfg)


def test_oidc_proactive_refresh_before_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    """OIDCAuth proactively refreshes tokens within refresh_margin_seconds across all accessors."""
    fake_now = [1_700_000_000.0]
    monkeypatch.setattr("imednet.auth.oidc.time.time", lambda: fake_now[0])

    token_v1 = _make_hs256_jwt(
        {
            "sub": "user-v1",
            "roles": ["viewer"],
            "iss": _TEST_ISSUER,
            "aud": _TEST_AUDIENCE,
            "exp": int(fake_now[0] + 60),
        }
    )
    token_v2 = _make_hs256_jwt(
        {
            "sub": "user-v2",
            "roles": ["admin"],
            "iss": _TEST_ISSUER,
            "aud": _TEST_AUDIENCE,
            "exp": int(fake_now[0] + 600),
        }
    )

    calls = 0

    class _RotatingSource:
        def get_credentials(self) -> Credentials:
            nonlocal calls
            calls += 1
            return Credentials(oidc_token=token_v2)

    auth = OIDCAuth(
        token_v1,
        public_key=_TEST_SECRET,
        issuer=_TEST_ISSUER,
        audience=_TEST_AUDIENCE,
        algorithms=["HS256"],
        allow_env_fallback=False,
        credential_source=_RotatingSource(),
        refresh_margin_seconds=30.0,
    )

    # Before refresh margin (35s remaining > 30s margin): no refresh
    fake_now[0] += 25.0
    assert auth.get_headers() == {"Authorization": f"Bearer {token_v1}"}
    assert auth.get_user_id() == "user-v1"
    assert auth.get_user_roles() == ["viewer"]
    assert calls == 0

    # Inside refresh margin (20s remaining <= 30s margin): proactive refresh triggers
    fake_now[0] += 15.0
    assert auth.get_headers() == {"Authorization": f"Bearer {token_v2}"}
    assert auth.claims["sub"] == "user-v2"
    assert auth.get_user_id() == "user-v2"
    assert auth.get_user_roles() == ["admin"]
    assert calls == 1


@pytest.mark.parametrize("accessor", ["get_headers", "claims", "get_user_id", "get_user_roles"])
def test_oidc_refresh_after_expiry_via_all_accessors(
    monkeypatch: pytest.MonkeyPatch,
    accessor: str,
) -> None:
    """get_headers, claims, get_user_id, and get_user_roles all trigger lazy refresh on expiry."""
    fake_now = [1_700_000_000.0]
    monkeypatch.setattr("imednet.auth.oidc.time.time", lambda: fake_now[0])

    token_v1 = _make_hs256_jwt(
        {
            "sub": "user-v1",
            "roles": ["viewer"],
            "iss": _TEST_ISSUER,
            "aud": _TEST_AUDIENCE,
            "exp": int(fake_now[0] + 30),
        }
    )
    token_v2 = _make_hs256_jwt(
        {
            "sub": "user-v2",
            "roles": ["manager"],
            "iss": _TEST_ISSUER,
            "aud": _TEST_AUDIENCE,
            "exp": int(fake_now[0] + 600),
        }
    )
    store = MemoryCredentialStore(Credentials(oidc_token=token_v1))
    auth = OIDCAuth(
        token_v1,
        public_key=_TEST_SECRET,
        issuer=_TEST_ISSUER,
        audience=_TEST_AUDIENCE,
        algorithms=["HS256"],
        allow_env_fallback=False,
        credential_source=store,
    )

    # Expire token_v1 and rotate store to token_v2
    fake_now[0] += 45.0
    store.set_credentials(Credentials(oidc_token=token_v2))

    if accessor == "get_headers":
        assert auth.get_headers() == {"Authorization": f"Bearer {token_v2}"}
    elif accessor == "claims":
        assert auth.claims["sub"] == "user-v2"
    elif accessor == "get_user_id":
        assert auth.get_user_id() == "user-v2"
    else:
        assert auth.get_user_roles() == ["manager"]

    assert auth.get_headers() == {"Authorization": f"Bearer {token_v2}"}


def test_oidc_refresh_from_initially_expired_token_and_token_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An initially expired token refreshes cleanly on first use via token_provider."""
    fake_now = [1_700_000_000.0]
    monkeypatch.setattr("imednet.auth.oidc.time.time", lambda: fake_now[0])

    expired_token = _make_hs256_jwt(
        {"sub": "old", "iss": _TEST_ISSUER, "aud": _TEST_AUDIENCE, "exp": int(fake_now[0] - 10)}
    )
    fresh_token = _make_hs256_jwt(
        {"sub": "fresh", "iss": _TEST_ISSUER, "aud": _TEST_AUDIENCE, "exp": int(fake_now[0] + 300)}
    )

    auth = OIDCAuth(
        expired_token,
        public_key=_TEST_SECRET,
        issuer=_TEST_ISSUER,
        audience=_TEST_AUDIENCE,
        algorithms=["HS256"],
        allow_env_fallback=False,
        token_provider=lambda: fresh_token,
    )

    assert auth.get_headers() == {"Authorization": f"Bearer {fresh_token}"}
    assert auth.get_user_id() == "fresh"


def test_oidc_thread_safe_concurrent_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    """Concurrent get_headers calls during expiry refresh once and emit consistent state."""
    fake_now = [1_700_000_000.0]
    monkeypatch.setattr("imednet.auth.oidc.time.time", lambda: fake_now[0])

    token_v1 = _make_hs256_jwt(
        {"sub": "user-v1", "iss": _TEST_ISSUER, "aud": _TEST_AUDIENCE, "exp": int(fake_now[0] + 10)}
    )
    token_v2 = _make_hs256_jwt(
        {
            "sub": "user-v2",
            "iss": _TEST_ISSUER,
            "aud": _TEST_AUDIENCE,
            "exp": int(fake_now[0] + 600),
        }
    )

    refresh_calls = 0
    counter_lock = threading.Lock()

    class _SlowRotatingSource:
        def get_credentials(self) -> Credentials:
            nonlocal refresh_calls
            time.sleep(0.02)
            with counter_lock:
                refresh_calls += 1
            return Credentials(oidc_token=token_v2)

    auth = OIDCAuth(
        token_v1,
        public_key=_TEST_SECRET,
        issuer=_TEST_ISSUER,
        audience=_TEST_AUDIENCE,
        algorithms=["HS256"],
        allow_env_fallback=False,
        credential_source=_SlowRotatingSource(),
    )

    fake_now[0] += 20.0

    num_threads = 8
    barrier = threading.Barrier(num_threads)
    results: list[tuple[dict[str, str], str | None]] = []
    errors: list[BaseException] = []
    results_lock = threading.Lock()

    def _worker() -> None:
        try:
            barrier.wait()
            headers = auth.get_headers()
            uid = auth.get_user_id()
            with results_lock:
                results.append((headers, uid))
        except BaseException as exc:  # pragma: no cover - defensive test capture
            with results_lock:
                errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(num_threads)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert refresh_calls == 1
    assert len(results) == num_threads
    for headers, uid in results:
        assert headers == {"Authorization": f"Bearer {token_v2}"}
        assert uid == "user-v2"


@pytest.mark.parametrize(
    ("bad_kind", "expected_exc"),
    [
        ("none_snapshot", UnauthorizedError),
        ("none_token", UnauthorizedError),
        ("blank_token", UnauthorizedError),
        ("same_expired", UnauthorizedError),
        ("invalid_snapshot", UnauthorizedError),
        ("source_exception", UnauthorizedError),
        ("bad_signature", UnauthorizedError),
        ("wrong_issuer", UnauthorizedError),
        ("wrong_audience", UnauthorizedError),
        ("alg_none_3part", UnauthorizedError),
        ("alg_none_2part", UnauthorizedError),
        ("control_chars", ConfigurationError),
    ],
)
def test_oidc_refresh_failure_modes_clear_stale_claims_and_redact_secrets(
    monkeypatch: pytest.MonkeyPatch,
    bad_kind: str,
    expected_exc: type[Exception],
) -> None:
    """Invalid or missing refreshed tokens raise without leaking secrets or leaving stale claims."""
    fake_now = [1_700_000_000.0]
    monkeypatch.setattr("imednet.auth.oidc.time.time", lambda: fake_now[0])

    token_v1 = _make_hs256_jwt(
        {
            "sub": "user-v1",
            "roles": ["admin"],
            "iss": _TEST_ISSUER,
            "aud": _TEST_AUDIENCE,
            "exp": int(fake_now[0] + 60),
        }
    )
    leaked_secret = "never-leak-this-secret-value"  # pragma: allowlist secret

    payload_b64 = _b64url(
        json.dumps(
            {
                "sub": "attacker",
                "roles": ["admin"],
                "iss": _TEST_ISSUER,
                "aud": _TEST_AUDIENCE,
                "exp": int(fake_now[0] + 600),
            }
        ).encode("utf-8")
    )
    alg_none_hdr = _b64url(json.dumps({"alg": "none", "typ": "JWT"}).encode("utf-8"))

    bad_tokens: dict[str, Any] = {
        "none_snapshot": None,
        "none_token": Credentials(oidc_token=None),
        "blank_token": Credentials(oidc_token="   "),
        "same_expired": Credentials(oidc_token=token_v1),
        "invalid_snapshot": "not-a-credentials-object",
        "bad_signature": Credentials(
            oidc_token=_make_hs256_jwt(
                {
                    "sub": "user-v2",
                    "iss": _TEST_ISSUER,
                    "aud": _TEST_AUDIENCE,
                    "exp": int(fake_now[0] + 600),
                },
                secret="wrong-signing-secret",  # pragma: allowlist secret
            )
        ),
        "wrong_issuer": Credentials(
            oidc_token=_make_hs256_jwt(
                {
                    "sub": "user-v2",
                    "iss": "https://evil.idp.example",
                    "aud": _TEST_AUDIENCE,
                    "exp": int(fake_now[0] + 600),
                }
            )
        ),
        "wrong_audience": Credentials(
            oidc_token=_make_hs256_jwt(
                {
                    "sub": "user-v2",
                    "iss": _TEST_ISSUER,
                    "aud": "wrong-audience",
                    "exp": int(fake_now[0] + 600),
                }
            )
        ),
        "alg_none_3part": Credentials(oidc_token=f"{alg_none_hdr}.{payload_b64}.sig"),
        "alg_none_2part": Credentials(oidc_token=f"{alg_none_hdr}.{payload_b64}"),
        "control_chars": Credentials(oidc_token=f"{token_v1}\r\nX-Injected: {leaked_secret}"),
    }

    class _FailingSource:
        def get_credentials(self) -> Any:
            if bad_kind == "source_exception":
                raise RuntimeError(f"vault failure: {leaked_secret}")
            return bad_tokens[bad_kind]

    auth = OIDCAuth(
        token_v1,
        public_key=_TEST_SECRET,
        issuer=_TEST_ISSUER,
        audience=_TEST_AUDIENCE,
        algorithms=["HS256"],
        allow_env_fallback=False,
        credential_source=_FailingSource(),
        refresh_margin_seconds=30.0,
    )
    assert auth.get_user_id() == "user-v1"

    # Advance past expiry (for same_expired) or into refresh margin (also expired)
    fake_now[0] += 70.0

    with pytest.raises(expected_exc) as exc_info:
        auth.get_headers()

    assert leaked_secret not in str(exc_info.value)
    assert token_v1 not in str(exc_info.value)
    # Stale verified claims must not remain active after failed refresh
    assert auth._token_verified is False
    assert auth._decoded_claims == {}


def test_composite_api_key_oidc_auth_refresh_and_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_ApiKeyOIDCAuth refreshes OIDC bearer token while preserving static API key headers."""
    fake_now = [1_700_000_000.0]
    monkeypatch.setattr("imednet.auth.oidc.time.time", lambda: fake_now[0])

    token_v1 = _make_hs256_jwt(
        {"sub": "user-1", "iss": _TEST_ISSUER, "aud": _TEST_AUDIENCE, "exp": int(fake_now[0] + 30)}
    )
    token_v2 = _make_hs256_jwt(
        {"sub": "user-2", "iss": _TEST_ISSUER, "aud": _TEST_AUDIENCE, "exp": int(fake_now[0] + 600)}
    )
    store = MemoryCredentialStore(Credentials(oidc_token=token_v1))

    auth = build_oidc_auth(
        token_v1,
        api_key="my-api-key",  # pragma: allowlist secret
        security_key="my-security-key",  # pragma: allowlist secret
        verification=_make_verification(),
        allow_env_fallback=False,
        credential_source=store,
        refresh_margin_seconds=10.0,
    )
    assert isinstance(auth, _ApiKeyOIDCAuth)
    assert auth.get_headers() == {
        "x-api-key": "my-api-key",
        "x-imn-security-key": "my-security-key",
        "Authorization": f"Bearer {token_v1}",
    }

    fake_now[0] += 25.0
    store.set_credentials(Credentials(oidc_token=token_v2))

    assert auth.get_headers() == {
        "x-api-key": "my-api-key",
        "x-imn-security-key": "my-security-key",
        "Authorization": f"Bearer {token_v2}",
    }
    assert auth.get_user_id() == "user-2"

    auth_repr = repr(auth)
    assert "my-api-key" not in auth_repr
    assert "my-security-key" not in auth_repr
    assert token_v2 not in auth_repr


def test_oidc_auth_invalid_refresh_configuration() -> None:
    """Reject negative/invalid refresh_margin_seconds and specifying both refresh sources."""
    with pytest.raises(ConfigurationError, match="refresh_margin_seconds"):
        OIDCAuth("opaque-token", refresh_margin_seconds=-1.0)

    with pytest.raises(ConfigurationError, match="refresh_margin_seconds"):
        OIDCAuth("opaque-token", refresh_margin_seconds=True)

    with pytest.raises(ConfigurationError, match="not both"):
        OIDCAuth(
            "opaque-token",
            credential_source=MemoryCredentialStore(),
            token_provider=lambda: "opaque-token",
        )


def test_sync_and_async_sdk_and_client_rotate_expiring_jwt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Long-running sync SDK, async SDK, Client, and ClientFactory rotate expiring JWTs."""
    fake_now = [1_700_000_000.0]
    monkeypatch.setattr("imednet.auth.oidc.time.time", lambda: fake_now[0])

    token_v1 = _make_hs256_jwt(
        {"sub": "job-1", "iss": _TEST_ISSUER, "aud": _TEST_AUDIENCE, "exp": int(fake_now[0] + 20)}
    )
    token_v2 = _make_hs256_jwt(
        {"sub": "job-2", "iss": _TEST_ISSUER, "aud": _TEST_AUDIENCE, "exp": int(fake_now[0] + 600)}
    )
    store = MemoryCredentialStore(Credentials(oidc_token=token_v1))
    seen_auth_headers: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_auth_headers.append(request.headers.get("Authorization", ""))
        return httpx.Response(200, json={"data": [], "pagination": {"totalPages": 0}})

    # Sync ImednetSDK
    with ImednetSDK(
        credential_source=store,
        oidc_verification=_make_verification(),
        transport=httpx.MockTransport(_handler),
    ) as sdk:
        assert list(sdk.studies.list()) == []
        fake_now[0] += 30.0
        store.set_credentials(Credentials(oidc_token=token_v2))
        assert list(sdk.studies.list()) == []

    assert seen_auth_headers == [f"Bearer {token_v1}", f"Bearer {token_v2}"]

    # Direct BaseClient / Client path
    seen_auth_headers.clear()
    fake_now[0] = 1_700_000_000.0
    store.set_credentials(Credentials(oidc_token=token_v1))
    with Client(
        credential_source=store,
        oidc_verification=_make_verification(),
        transport=httpx.MockTransport(_handler),
    ) as client:
        client.get("/studies")
        fake_now[0] += 30.0
        store.set_credentials(Credentials(oidc_token=token_v2))
        client.get("/studies")

    assert seen_auth_headers == [f"Bearer {token_v1}", f"Bearer {token_v2}"]

    # ClientFactory path with pre-loaded Config
    seen_auth_headers.clear()
    fake_now[0] = 1_700_000_000.0
    store.set_credentials(Credentials(oidc_token=token_v1))
    cfg = load_config(credential_source=store, oidc_verification=_make_verification())
    with ClientFactory.create_client(cfg, transport=httpx.MockTransport(_handler)) as f_client:
        f_client.get("/studies")
        fake_now[0] += 30.0
        store.set_credentials(Credentials(oidc_token=token_v2))
        f_client.get("/studies")

    assert seen_auth_headers == [f"Bearer {token_v1}", f"Bearer {token_v2}"]


@pytest.mark.asyncio
async def test_async_sdk_rotates_expiring_jwt(monkeypatch: pytest.MonkeyPatch) -> None:
    """AsyncImednetSDK rotates expiring JWTs via retained CredentialSource."""
    fake_now = [1_700_000_000.0]
    monkeypatch.setattr("imednet.auth.oidc.time.time", lambda: fake_now[0])

    token_v1 = _make_hs256_jwt(
        {"sub": "async-1", "iss": _TEST_ISSUER, "aud": _TEST_AUDIENCE, "exp": int(fake_now[0] + 20)}
    )
    token_v2 = _make_hs256_jwt(
        {
            "sub": "async-2",
            "iss": _TEST_ISSUER,
            "aud": _TEST_AUDIENCE,
            "exp": int(fake_now[0] + 600),
        }
    )
    store = MemoryCredentialStore(Credentials(oidc_token=token_v1))
    seen_auth_headers: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_auth_headers.append(request.headers.get("Authorization", ""))
        return httpx.Response(200, json={"data": [], "pagination": {"totalPages": 0}})

    async with AsyncImednetSDK(
        credential_source=store,
        oidc_verification=_make_verification(),
        transport=httpx.MockTransport(_handler),
    ) as async_sdk:
        assert [s async for s in async_sdk.studies.list()] == []
        fake_now[0] += 30.0
        store.set_credentials(Credentials(oidc_token=token_v2))
        assert [s async for s in async_sdk.studies.list()] == []

    assert seen_auth_headers == [f"Bearer {token_v1}", f"Bearer {token_v2}"]


@pytest.mark.asyncio
async def test_sdk_from_profile_and_init_accept_config_file(tmp_path: Path) -> None:
    """ImednetSDK and AsyncImednetSDK accept config_file in __init__ and from_profile."""
    profiles_toml = tmp_path / "isolated_profiles.toml"
    profiles_toml.write_text(
        """
[profiles.prod]
base_url = "https://prod.isolated.example/api/v1/edc"
default_study = "PROD_STUDY"
timeout = 42.0
""".lstrip(),
        encoding="utf-8",
    )

    transport = httpx.MockTransport(
        lambda _req: httpx.Response(200, json={"data": [], "pagination": {"totalPages": 0}})
    )

    with ImednetSDK.from_profile(
        "prod",
        config_file=profiles_toml,
        api_key="test-key",  # pragma: allowlist secret
        security_key="test-sec",  # pragma: allowlist secret
        transport=transport,
    ) as sync_sdk:
        assert sync_sdk.profile == "prod"
        assert sync_sdk.default_study_key == "PROD_STUDY"
        assert sync_sdk.config.base_url == "https://prod.isolated.example/api/v1/edc"
        assert sync_sdk.config.timeout == 42.0

    async with AsyncImednetSDK.from_profile(
        "prod",
        config_file=str(profiles_toml),
        api_key="test-key",  # pragma: allowlist secret
        security_key="test-sec",  # pragma: allowlist secret
        transport=transport,
    ) as async_sdk:
        assert async_sdk.profile == "prod"
        assert async_sdk.default_study_key == "PROD_STUDY"
        assert async_sdk.config.base_url == "https://prod.isolated.example/api/v1/edc"
        assert async_sdk.config.timeout == 42.0

    with ImednetSDK(
        profile="prod",
        config_file=profiles_toml,
        api_key="test-key",  # pragma: allowlist secret
        security_key="test-sec",  # pragma: allowlist secret
        transport=transport,
    ) as direct_sync:
        assert direct_sync.profile == "prod"
        assert direct_sync.default_study_key == "PROD_STUDY"

    async with AsyncImednetSDK(
        profile="prod",
        config_file=profiles_toml,
        api_key="test-key",  # pragma: allowlist secret
        security_key="test-sec",  # pragma: allowlist secret
        transport=transport,
    ) as direct_async:
        assert direct_async.profile == "prod"
        assert direct_async.default_study_key == "PROD_STUDY"
