"""Unit tests for injected client adoption in _BaseSDK, ImednetSDK, and AsyncImednetSDK."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from imednet.config import Config
from imednet.constants import DEFAULT_BASE_URL
from imednet.core.async_client import AsyncClient
from imednet.core.client import Client
from imednet.core.context import (
    extract_sdk_base_url,
    get_base_url_context,
    is_strict_mode,
)
from imednet.sdk import AsyncImednetSDK, ImednetSDK
from imednet.utils.url import resolve_sdk_base_url
from imednet_workflows.config_version_control import ConfigVersionStore
from imednet_workflows.query_management import QueryManagementWorkflow

TENANT_RAW_URL = "https://eu-tenant.imednet.example/api/v1/edc/"
TENANT_SANITIZED_URL = "https://eu-tenant.imednet.example"
OVERRIDE_URL = "https://override-tenant.imednet.example"
_TEST_API_KEY = "test-api-key"  # pragma: allowlist secret
_TEST_SECURITY_KEY = "test-sec-key"  # pragma: allowlist secret

STUDY_PAYLOAD_WITH_EXTRA = {
    "studyKey": "STUDY-01",
    "studyName": "Oncology Phase II",
    "unexpectedDriftField": "should-fail-in-strict-mode",
}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure ambient IMEDNET_* env vars do not leak into injected-client tests."""
    for key in (
        "IMEDNET_API_KEY",
        "IMEDNET_SECURITY_KEY",
        "IMEDNET_BASE_URL",
        "IMEDNET_STRICT_MODE",
        "IMEDNET_SIMULATION_MODE",
    ):
        monkeypatch.delenv(key, raising=False)


def test_sync_injected_client_adopts_tenant_url_strict_mode_and_governance(
    tmp_path: Path,
) -> None:
    """ImednetSDK adopts base_url and strict_mode from an injected Client across all surfaces."""
    client = Client(
        api_key=_TEST_API_KEY,
        security_key=_TEST_SECURITY_KEY,
        base_url=TENANT_RAW_URL,
        strict_mode=True,
    )
    sdk = ImednetSDK(client=client)
    try:
        assert sdk.config.base_url == TENANT_SANITIZED_URL
        assert sdk._base_url == TENANT_SANITIZED_URL
        assert sdk.config.strict_mode is True
        assert sdk._endpoint_strict_mode is True
        assert extract_sdk_base_url(sdk) == TENANT_SANITIZED_URL
        assert resolve_sdk_base_url(sdk) == TENANT_SANITIZED_URL

        # Lazy endpoint parsing enforces strict mode even outside `with sdk:`
        with pytest.raises(ValidationError):
            sdk.studies._parse_item(STUDY_PAYLOAD_WITH_EXTRA)

        # study_context propagates tenant URL and strict mode
        with sdk.study_context("STUDY-01"):
            assert get_base_url_context() == TENANT_SANITIZED_URL
            assert is_strict_mode() is True

        # Governance helpers bind to the injected tenant origin instead of DEFAULT_BASE_URL
        store = ConfigVersionStore(tmp_path / "versions.db", sdk=sdk)
        assert store._pinned_base_url == TENANT_SANITIZED_URL

        workflow = QueryManagementWorkflow(sdk)
        with workflow._governance_context():
            assert get_base_url_context() == TENANT_SANITIZED_URL

        # Context manager pushes strict_mode and tenant base_url, then closes client
        with sdk:
            assert get_base_url_context() == TENANT_SANITIZED_URL
            assert is_strict_mode() is True
            with pytest.raises(ValidationError):
                sdk.studies._parse_item(STUDY_PAYLOAD_WITH_EXTRA)

        assert get_base_url_context() is None
        assert is_strict_mode() is False
    finally:
        client.close()


@pytest.mark.asyncio
async def test_async_injected_client_adopts_tenant_url_and_strict_mode() -> None:
    """AsyncImednetSDK adopts base_url and strict_mode from an injected AsyncClient."""
    async_client = AsyncClient(
        api_key=_TEST_API_KEY,
        security_key=_TEST_SECURITY_KEY,
        base_url=TENANT_RAW_URL,
        strict_mode=True,
    )
    sdk = AsyncImednetSDK(async_client=async_client)

    assert sdk.config.base_url == TENANT_SANITIZED_URL
    assert sdk._base_url == TENANT_SANITIZED_URL
    assert sdk.config.strict_mode is True
    assert sdk._endpoint_strict_mode is True
    assert extract_sdk_base_url(sdk) == TENANT_SANITIZED_URL
    assert resolve_sdk_base_url(sdk) == TENANT_SANITIZED_URL

    with pytest.raises(ValidationError):
        sdk.studies._parse_item(STUDY_PAYLOAD_WITH_EXTRA)

    async with sdk.study_context("STUDY-01"):
        assert get_base_url_context() == TENANT_SANITIZED_URL
        assert is_strict_mode() is True

    async with sdk:
        assert get_base_url_context() == TENANT_SANITIZED_URL
        assert is_strict_mode() is True
        with pytest.raises(ValidationError):
            sdk.studies._parse_item(STUDY_PAYLOAD_WITH_EXTRA)

    assert get_base_url_context() is None
    assert is_strict_mode() is False


def test_sync_explicit_overrides_take_precedence_over_injected_client() -> None:
    """Explicit SDK kwargs override injected Client base_url and strict_mode."""
    client = Client(
        api_key=_TEST_API_KEY,
        security_key=_TEST_SECURITY_KEY,
        base_url=TENANT_RAW_URL,
        strict_mode=True,
    )
    sdk = ImednetSDK(
        client=client,
        base_url=OVERRIDE_URL,
        strict_mode=False,
    )
    try:
        assert sdk.config.base_url == OVERRIDE_URL
        assert sdk._base_url == OVERRIDE_URL
        assert sdk.config.strict_mode is False
        assert sdk._endpoint_strict_mode is False
        assert extract_sdk_base_url(sdk) == OVERRIDE_URL
        assert resolve_sdk_base_url(sdk) == OVERRIDE_URL

        parsed = sdk.studies._parse_item(STUDY_PAYLOAD_WITH_EXTRA)
        assert parsed.study_key == "STUDY-01"
    finally:
        sdk.close()


@pytest.mark.asyncio
async def test_async_explicit_overrides_take_precedence_over_injected_client() -> None:
    """Explicit AsyncImednetSDK kwargs override injected AsyncClient attributes."""
    async_client = AsyncClient(
        api_key=_TEST_API_KEY,
        security_key=_TEST_SECURITY_KEY,
        base_url=TENANT_RAW_URL,
        strict_mode=True,
    )
    sdk = AsyncImednetSDK(
        async_client=async_client,
        base_url=OVERRIDE_URL,
        strict_mode=False,
    )
    try:
        assert sdk.config.base_url == OVERRIDE_URL
        assert sdk._base_url == OVERRIDE_URL
        assert sdk.config.strict_mode is False
        assert sdk._endpoint_strict_mode is False
        assert extract_sdk_base_url(sdk) == OVERRIDE_URL
        assert resolve_sdk_base_url(sdk) == OVERRIDE_URL

        parsed = sdk.studies._parse_item(STUDY_PAYLOAD_WITH_EXTRA)
        assert parsed.study_key == "STUDY-01"
    finally:
        await sdk.aclose()


def test_explicit_config_takes_precedence_over_injected_client() -> None:
    """Explicit Config overrides strict_mode and non-empty base_url from injected client."""
    client = Client(
        api_key=_TEST_API_KEY,
        security_key=_TEST_SECURITY_KEY,
        base_url=TENANT_RAW_URL,
        strict_mode=True,
    )
    try:
        cfg_full = Config(base_url=OVERRIDE_URL, strict_mode=False)
        sdk_full = ImednetSDK(client=client, config=cfg_full)
        assert sdk_full.config.base_url == OVERRIDE_URL
        assert sdk_full._base_url == OVERRIDE_URL
        assert sdk_full.config.strict_mode is False
        assert sdk_full._endpoint_strict_mode is False

        # Config without base_url adopts injected base_url while preserving config.strict_mode
        cfg_no_url = Config(base_url=None, strict_mode=False)
        sdk_no_url = ImednetSDK(client=client, config=cfg_no_url)
        assert sdk_no_url.config.base_url == TENANT_SANITIZED_URL
        assert sdk_no_url._base_url == TENANT_SANITIZED_URL
        assert sdk_no_url.config.strict_mode is False
        assert sdk_no_url._endpoint_strict_mode is False
    finally:
        client.close()


def test_env_strict_mode_takes_precedence_over_injected_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """IMEDNET_STRICT_MODE environment variable overrides injected client strict_mode."""
    client_strict = Client(
        api_key=_TEST_API_KEY,
        security_key=_TEST_SECURITY_KEY,
        base_url=TENANT_RAW_URL,
        strict_mode=True,
    )
    client_lenient = Client(
        api_key=_TEST_API_KEY,
        security_key=_TEST_SECURITY_KEY,
        base_url=TENANT_RAW_URL,
        strict_mode=False,
    )
    try:
        monkeypatch.setenv("IMEDNET_STRICT_MODE", "false")
        sdk_disabled = ImednetSDK(client=client_strict)
        assert sdk_disabled.config.strict_mode is False
        assert sdk_disabled._endpoint_strict_mode is False
        assert sdk_disabled._base_url == TENANT_SANITIZED_URL

        monkeypatch.setenv("IMEDNET_STRICT_MODE", "true")
        sdk_enabled = ImednetSDK(client=client_lenient)
        assert sdk_enabled.config.strict_mode is True
        assert sdk_enabled._endpoint_strict_mode is True
        assert sdk_enabled._base_url == TENANT_SANITIZED_URL
    finally:
        client_strict.close()
        client_lenient.close()


def test_injected_client_adopts_simulation_mode() -> None:
    """Injected sync and async clients with simulation_mode=True propagate simulation_mode."""
    sync_client = Client(simulation_mode=True, base_url=TENANT_RAW_URL)
    async_client = AsyncClient(simulation_mode=True, base_url=TENANT_RAW_URL)
    try:
        sync_sdk = ImednetSDK(client=sync_client)
        assert sync_sdk.config.simulation_mode is True
        assert sync_sdk._base_url == TENANT_SANITIZED_URL

        async_sdk = AsyncImednetSDK(async_client=async_client)
        assert async_sdk.config.simulation_mode is True
        assert async_sdk._base_url == TENANT_SANITIZED_URL
    finally:
        sync_client.close()


@pytest.mark.asyncio
async def test_mock_injected_clients_fall_back_safely_without_spawning_children() -> None:
    """MagicMock(spec=Client/AsyncClient) falls back to defaults without spawning mock children."""
    sync_mock = MagicMock(spec=Client)
    sync_sdk = ImednetSDK(client=sync_mock)
    assert sync_sdk.config.base_url is None
    assert sync_sdk._base_url == DEFAULT_BASE_URL
    assert sync_sdk.config.strict_mode is False
    assert sync_sdk.config.simulation_mode is False
    assert "base_url" not in sync_mock._mock_children
    assert "strict_mode" not in sync_mock._mock_children
    assert "simulation_mode" not in sync_mock._mock_children

    async_mock = MagicMock(spec=AsyncClient)
    async_mock.aclose = AsyncMock()
    async_sdk = AsyncImednetSDK(async_client=async_mock)
    assert async_sdk.config.base_url is None
    assert async_sdk._base_url == DEFAULT_BASE_URL
    assert async_sdk.config.strict_mode is False
    assert async_sdk.config.simulation_mode is False
    assert "base_url" not in async_mock._mock_children
    assert "strict_mode" not in async_mock._mock_children
    assert "simulation_mode" not in async_mock._mock_children


def test_injected_client_type_guards_reject_non_str_url_and_non_bool_strict_mode() -> None:
    """Non-string base_url and non-bool strict_mode on custom client objects are ignored."""
    weird_client = SimpleNamespace(
        base_url=12345,
        strict_mode="true",
        simulation_mode=1,
    )
    sdk = ImednetSDK(client=weird_client)  # type: ignore[arg-type]
    assert sdk.config.base_url is None
    assert sdk._base_url == DEFAULT_BASE_URL
    assert sdk.config.strict_mode is False
    assert sdk.config.simulation_mode is False

    raw_url_client = SimpleNamespace(
        base_url=f"  {TENANT_RAW_URL}  ",
        strict_mode=True,
        simulation_mode=False,
    )
    sdk_sanitized = ImednetSDK(client=raw_url_client)  # type: ignore[arg-type]
    assert sdk_sanitized.config.base_url == TENANT_SANITIZED_URL
    assert sdk_sanitized._base_url == TENANT_SANITIZED_URL
    assert sdk_sanitized.config.strict_mode is True
