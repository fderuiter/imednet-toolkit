"""Unit tests for sdk context."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from imednet.core.async_client import AsyncClient
from imednet.core.client import Client
from imednet.core.context import (
    get_base_url_context,
    get_current_study,
    get_security_key_context,
    get_study_context,
    is_strict_mode,
    reset_base_url_context,
    reset_security_key_context,
    reset_strict_mode_context,
    reset_study_context,
    set_base_url_context,
    set_security_key_context,
    set_strict_mode_context,
    set_study_context,
)
from imednet.errors.validation import ConfigurationError
from imednet.sdk import AsyncImednetSDK, ImednetSDK


# Mock environment variables to avoid API key requirement issues
@pytest.fixture(autouse=True)
def mock_env(monkeypatch):
    """Helper function to mock env."""
    monkeypatch.setenv("IMEDNET_API_KEY", "test_api_key")
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "test_sec_key")


def test_sync_context_manager():
    """Test that sync context manager."""
    client_mock = MagicMock(spec=Client)

    with ImednetSDK(client=client_mock) as sdk:
        assert isinstance(sdk, ImednetSDK)

    client_mock.close.assert_called_once()


@pytest.mark.asyncio
async def test_async_context_manager():
    """Test that async context manager asynchronously."""
    async_client_mock = MagicMock(spec=AsyncClient)
    async_client_mock.aclose = AsyncMock()

    with patch("imednet.sdk.ClientFactory.create_async_client", return_value=async_client_mock):
        async with AsyncImednetSDK() as sdk:
            assert isinstance(sdk, AsyncImednetSDK)

    async_client_mock.aclose.assert_awaited_once()


def test_close_without_async_client():
    """Test that close without async client."""
    client_mock = MagicMock(spec=Client)
    sdk = ImednetSDK(client=client_mock)
    sdk.close()
    client_mock.close.assert_called_once()


def test_sync_sdk_does_not_create_async_client():
    """Test that sync sdk does not create async client."""
    client_mock = MagicMock(spec=Client)
    sdk = ImednetSDK(client=client_mock)
    assert not hasattr(sdk, "_async_client")


def test_async_sdk_close_raises_type_error():
    """AsyncImednetSDK.close() raises TypeError — sync close is forbidden."""
    with patch("imednet.sdk.load_config"):
        with patch("imednet.sdk.ClientFactory.create_client", return_value=MagicMock(spec=Client)):
            with patch(
                "imednet.sdk.ClientFactory.create_async_client",
                return_value=MagicMock(spec=AsyncClient),
            ):
                sdk = AsyncImednetSDK()
                with pytest.raises(TypeError, match="await sdk.aclose"):
                    sdk.close()


def test_async_sdk_sync_context_manager_raises_type_error():
    """Test that async sdk sync context manager raises type error."""
    with patch("imednet.sdk.load_config"):
        with patch("imednet.sdk.ClientFactory.create_client", return_value=MagicMock(spec=Client)):
            with patch(
                "imednet.sdk.ClientFactory.create_async_client",
                return_value=MagicMock(spec=AsyncClient),
            ):
                sdk = AsyncImednetSDK()
                with pytest.raises(TypeError, match="async with AsyncImednetSDK"):
                    with sdk:
                        pass  # pragma: no cover


def test_async_sdk_exit_raises_type_error():
    """__exit__ on AsyncImednetSDK raises TypeError when called directly."""
    with patch("imednet.sdk.load_config"):
        with patch("imednet.sdk.ClientFactory.create_client", return_value=MagicMock(spec=Client)):
            with patch(
                "imednet.sdk.ClientFactory.create_async_client",
                return_value=MagicMock(spec=AsyncClient),
            ):
                sdk = AsyncImednetSDK()
                with pytest.raises(TypeError, match="async with AsyncImednetSDK"):
                    sdk.__exit__(None, None, None)


@pytest.mark.asyncio
async def test_aclose():
    """Test that aclose asynchronously."""
    async_client_mock = MagicMock(spec=AsyncClient)
    async_client_mock.aclose = AsyncMock()

    sdk = AsyncImednetSDK(async_client=async_client_mock)

    await sdk.aclose()

    async_client_mock.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_aclose_without_async_client():
    """Test that aclose without async client asynchronously."""
    client_mock = MagicMock(spec=Client)

    sdk = ImednetSDK(client=client_mock)

    with pytest.raises(TypeError, match="synchronous client"):
        await sdk.aclose()

    client_mock.close.assert_not_called()


def test_study_context_manager_sets_and_resets_context():
    """Test that study context manager sets and resets context."""
    client_mock = MagicMock(spec=Client)
    sdk = ImednetSDK(client=client_mock)

    with sdk.study_context("study-key-123"):
        assert get_current_study() == "study-key-123"

    with pytest.raises(ConfigurationError):
        get_current_study()


def test_study_context_manager_resets_on_exception():
    """Test that study context manager resets on exception."""
    client_mock = MagicMock(spec=Client)
    sdk = ImednetSDK(client=client_mock)

    with pytest.raises(ValueError), sdk.study_context("study-key-123"):
        raise ValueError("boom")

    with pytest.raises(ConfigurationError):
        get_current_study()


def test_default_study_mutation_methods_removed():
    """Test that default study mutation methods removed."""
    client_mock = MagicMock(spec=Client)
    sdk = ImednetSDK(client=client_mock)
    assert not hasattr(sdk, "set_default_study")
    assert not hasattr(sdk, "clear_default_study")


def test_retry_policy_property():
    """Test that retry policy property."""
    async_client_mock = MagicMock(spec=AsyncClient)

    sdk = AsyncImednetSDK(async_client=async_client_mock)

    policy = MagicMock()

    # Test setter
    sdk.retry_policy = policy
    assert async_client_mock.retry_policy == policy

    # Test getter
    async_client_mock.retry_policy = policy
    assert sdk.retry_policy == policy


def test_retry_policy_property_without_async_client():
    """Test that retry policy property without async client."""
    client_mock = MagicMock(spec=Client)
    sdk = ImednetSDK(client=client_mock)

    policy = MagicMock()

    # Test setter when async_client is None
    sdk.retry_policy = policy
    assert client_mock.retry_policy == policy


@pytest.mark.asyncio
async def test_study_context_isolation_on_shared_sdk_instance():
    """Test that study context isolation on shared sdk instance asynchronously."""
    shared_sdk = ImednetSDK(client=MagicMock(spec=Client))

    async def worker(study_key: str, delay: float) -> str:
        """Helper function to worker."""
        with shared_sdk.study_context(study_key):
            await asyncio.sleep(delay)
            return get_current_study()

    results = await asyncio.gather(
        worker("STUDY_A", 0.2),
        worker("STUDY_B", 0.1),
        worker("STUDY_C", 0.3),
    )
    assert results == ["STUDY_A", "STUDY_B", "STUDY_C"]
    assert get_study_context() is None


@pytest.mark.asyncio
async def test_async_sdk_aenter_aexit():
    """Test that async sdk aenter aexit asynchronously."""
    async_client_mock = MagicMock(spec=AsyncClient)
    async_client_mock.aclose = AsyncMock()

    with patch("imednet.sdk.load_config"):
        with patch("imednet.sdk.ClientFactory.create_async_client", return_value=async_client_mock):
            async with AsyncImednetSDK() as sdk:
                assert isinstance(sdk, AsyncImednetSDK)

            async_client_mock.aclose.assert_awaited_once()


def test_async_sdk_sync_init():
    """Test that async sdk sync init."""
    async_client_mock = MagicMock(spec=AsyncClient)

    with patch("imednet.sdk.load_config"):
        with patch("imednet.sdk.ClientFactory.create_async_client", return_value=async_client_mock):
            sdk = AsyncImednetSDK()
            assert sdk._async_client == async_client_mock


@pytest.mark.asyncio
async def test_sync_sdk_rejects_async_context():
    """ImednetSDK.__aenter__ raises TypeError — async with is forbidden."""
    client_mock = MagicMock(spec=Client)
    sdk = ImednetSDK(client=client_mock)
    with pytest.raises(TypeError, match="synchronous client"):
        await sdk.__aenter__()


@pytest.mark.asyncio
async def test_sync_sdk_rejects_async_aexit():
    """ImednetSDK.__aexit__ raises TypeError when called directly."""
    client_mock = MagicMock(spec=Client)
    sdk = ImednetSDK(client=client_mock)
    with pytest.raises(TypeError, match="synchronous client"):
        await sdk.__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_sync_sdk_rejects_async_context_via_async_with():
    """'async with ImednetSDK(...)' raises TypeError before entering the block."""
    client_mock = MagicMock(spec=Client)
    sdk = ImednetSDK(client=client_mock)
    with pytest.raises(TypeError, match="synchronous client"):
        async with sdk:
            pass  # pragma: no cover


@pytest.mark.asyncio
async def test_async_sdk_study_context_async_with_sets_and_resets_context():
    """AsyncImednetSDK.study_context supports async with and restores prior contextvars."""
    prior_study = set_study_context("PRIOR-STUDY")
    prior_base = set_base_url_context("https://prior.example.com")
    prior_sec = set_security_key_context("prior-secret")
    prior_strict = set_strict_mode_context(False)
    try:
        async_client_mock = MagicMock(spec=AsyncClient)
        sdk = AsyncImednetSDK(
            async_client=async_client_mock,
            base_url="https://demo.example.com",
            security_key="demo-secret",
            strict_mode=True,
        )

        async with sdk.study_context("DEMO-STUDY") as scoped:
            assert scoped is sdk
            assert get_study_context() == "DEMO-STUDY"
            assert get_current_study() == "DEMO-STUDY"
            assert get_base_url_context() == "https://demo.example.com"
            assert get_security_key_context() == "demo-secret"
            assert is_strict_mode() is True

        assert get_study_context() == "PRIOR-STUDY"
        assert get_base_url_context() == "https://prior.example.com"
        assert get_security_key_context() == "prior-secret"
        assert is_strict_mode() is False
    finally:
        reset_strict_mode_context(prior_strict)
        reset_security_key_context(prior_sec)
        reset_base_url_context(prior_base)
        reset_study_context(prior_study)


@pytest.mark.asyncio
async def test_async_sdk_study_context_async_with_resets_on_exception():
    """AsyncImednetSDK.study_context restores prior contextvars when an exception is raised."""
    prior_study = set_study_context("OUTER-STUDY")
    prior_strict = set_strict_mode_context(False)
    try:
        async_client_mock = MagicMock(spec=AsyncClient)
        sdk = AsyncImednetSDK(
            async_client=async_client_mock,
            base_url="https://err.example.com",
            security_key="err-secret",
            strict_mode=True,
        )

        with pytest.raises(RuntimeError, match="boom"):
            async with sdk.study_context("FAIL-STUDY"):
                assert get_study_context() == "FAIL-STUDY"
                assert is_strict_mode() is True
                raise RuntimeError("boom")

        assert get_study_context() == "OUTER-STUDY"
        assert get_base_url_context() is None
        assert get_security_key_context() is None
        assert is_strict_mode() is False
    finally:
        reset_strict_mode_context(prior_strict)
        reset_study_context(prior_study)


@pytest.mark.asyncio
async def test_async_sdk_study_context_sync_with_backwards_compatible():
    """Synchronous with sdk.study_context(...) on AsyncImednetSDK remains supported."""
    async_client_mock = MagicMock(spec=AsyncClient)
    sdk = AsyncImednetSDK(
        async_client=async_client_mock,
        base_url="https://sync-compat.example.com",
        security_key="sync-compat-secret",
        strict_mode=True,
    )

    with sdk.study_context("SYNC-COMPAT-STUDY") as scoped:
        assert scoped is sdk
        assert get_study_context() == "SYNC-COMPAT-STUDY"
        assert get_base_url_context() == "https://sync-compat.example.com"
        assert get_security_key_context() == "sync-compat-secret"
        assert is_strict_mode() is True

    assert get_study_context() is None
    assert get_base_url_context() is None
    assert get_security_key_context() is None

    with pytest.raises(ValueError, match="sync-err"), sdk.study_context("SYNC-ERR-STUDY"):
        assert get_study_context() == "SYNC-ERR-STUDY"
        raise ValueError("sync-err")

    assert get_study_context() is None


@pytest.mark.asyncio
async def test_async_sdk_study_context_simulation_mode_and_isolation():
    """AsyncImednetSDK(simulation_mode=True).study_context works under async with and isolates tasks."""
    sdk = AsyncImednetSDK(simulation_mode=True, strict_mode=True)
    try:
        async with sdk.study_context("DEMO-STUDY") as scoped:
            assert scoped is sdk
            assert get_study_context() == "DEMO-STUDY"
            assert is_strict_mode() is True

        assert get_study_context() is None

        async def worker(study_key: str, delay: float) -> str:
            async with sdk.study_context(study_key):
                await asyncio.sleep(delay)
                return get_current_study()

        results = await asyncio.gather(
            worker("DEMO-STUDY", 0.05),
            worker("STUDY", 0.01),
            worker("MY_STUDY", 0.03),
        )
        assert results == ["DEMO-STUDY", "STUDY", "MY_STUDY"]
        assert get_study_context() is None
    finally:
        await sdk.aclose()


def test_sdk_context_manager_reentrant_nesting_restores_governance_and_profile():
    """Re-entrant and nested SDK context entries unwind in LIFO order, including on error."""
    from imednet.config import Config
    from imednet.core.context import get_profile_context

    outer_client = MagicMock(spec=Client)
    inner_client = MagicMock(spec=Client)
    outer_sdk = ImednetSDK(
        client=outer_client,
        config=Config(
            api_key="outer-api",  # pragma: allowlist secret
            security_key="outer-sec",  # pragma: allowlist secret
            base_url="https://outer.example.com",
            strict_mode=True,
            profile="prod",
        ),
    )
    inner_sdk = ImednetSDK(
        client=inner_client,
        config=Config(
            api_key="inner-api",  # pragma: allowlist secret
            security_key="inner-sec",  # pragma: allowlist secret
            base_url="https://inner.example.com",
            strict_mode=False,
            profile=None,
        ),
    )

    assert get_profile_context() is None
    with outer_sdk:
        assert get_profile_context() == "prod"
        assert get_base_url_context() == "https://outer.example.com"
        assert get_security_key_context() == "outer-sec"
        assert is_strict_mode() is True

        # Re-entrant entry on the same SDK instance
        with outer_sdk:
            assert get_profile_context() == "prod"
            with pytest.raises(RuntimeError, match="inner-boom"), inner_sdk:
                assert get_profile_context() is None
                assert get_base_url_context() == "https://inner.example.com"
                assert get_security_key_context() == "inner-sec"
                assert is_strict_mode() is False
                raise RuntimeError("inner-boom")

            assert get_profile_context() == "prod"
            assert get_base_url_context() == "https://outer.example.com"
            assert get_security_key_context() == "outer-sec"
            assert is_strict_mode() is True

        assert get_profile_context() == "prod"

    assert get_profile_context() is None
    assert get_base_url_context() is None
    assert get_security_key_context() is None


def test_sdk_enter_strict_mode_partial_failure_cleans_up_governance_context():
    """If _enter_strict_mode fails after sdk_governance_context enters, all ContextVars unwind."""
    from imednet.config import Config
    from imednet.core.context import get_profile_context, profile_context

    client_mock = MagicMock(spec=Client)
    sdk = ImednetSDK(
        client=client_mock,
        config=Config(
            api_key="fail-api",  # pragma: allowlist secret
            security_key="fail-sec",  # pragma: allowlist secret
            base_url="https://fail.example.com",
            strict_mode=True,
            profile="uat-fail",
        ),
    )

    with profile_context("outer-prod"):
        with patch("imednet.sdk.strict_mode_context", side_effect=RuntimeError("strict boom")):
            with pytest.raises(RuntimeError, match="strict boom"):
                sdk._enter_strict_mode()

        assert get_profile_context() == "outer-prod"
        assert get_base_url_context() is None
        assert get_security_key_context() is None
        assert sdk._context_stacks == []


@pytest.mark.asyncio
async def test_sdk_governance_context_preserves_outer_profile_for_endpoints_and_bare_clients():
    """Endpoint instances and bare transport clients do not clear an active outer profile."""
    from imednet.core.context import get_profile_context, profile_context, sdk_governance_context
    from imednet.core.endpoint.edc_mixin import EdcAsyncListEndpoint, EdcSyncListEndpoint
    from imednet.endpoints.jobs import JobsEndpoint
    from imednet.endpoints.records import RecordsEndpoint
    from imednet.endpoints.users import UsersEndpoint
    from imednet.models.studies import Study

    sync_client = Client(simulation_mode=True)
    async_client = AsyncClient(simulation_mode=True)

    class _DummyEdcSyncListEndpoint(EdcSyncListEndpoint[Study]):
        PATH = "dummy"
        MODEL = Study

    class _DummyEdcAsyncListEndpoint(EdcAsyncListEndpoint[Study]):
        PATH = "dummy"
        MODEL = Study

    targets = (
        RecordsEndpoint(sync_client),
        JobsEndpoint(sync_client),
        UsersEndpoint(sync_client),
        _DummyEdcSyncListEndpoint(sync_client),
        _DummyEdcAsyncListEndpoint(async_client),
        sync_client,
        async_client,
    )

    try:
        with profile_context("prod"):
            for target in targets:
                with sdk_governance_context(target):
                    assert get_profile_context() == "prod"
            assert get_profile_context() == "prod"
    finally:
        sync_client.close()
        await async_client.aclose()


def test_sdk_governance_context_mock_safety_and_cyclic_sync_sdk():
    """Unconfigured mocks do not spawn child mocks or reset _active_profile; cycles are safe."""
    from types import SimpleNamespace
    from unittest.mock import NonCallableMock

    from imednet.core.context import get_profile_context, profile_context, sdk_governance_context

    plain_mock = MagicMock()
    non_callable = NonCallableMock()
    spec_mock = MagicMock(spec=ImednetSDK)

    with profile_context("prod"):
        for mock_obj in (plain_mock, non_callable, spec_mock):
            with sdk_governance_context(mock_obj):
                assert get_profile_context() == "prod"
            mock_dict = object.__getattribute__(mock_obj, "__dict__")
            mock_children = mock_dict.get("_mock_children") or {}
            assert "profile" not in mock_dict
            assert "profile" not in mock_children
            assert "config" not in mock_dict
            assert "config" not in mock_children

        # Self-referential and cyclic _sync_sdk references must not recurse infinitely
        from imednet.core.context import _has_sdk_profile_surface

        self_ref = SimpleNamespace()
        self_ref._sync_sdk = self_ref
        with sdk_governance_context(self_ref):
            assert get_profile_context() == "prod"

        node_a = SimpleNamespace()
        node_b = SimpleNamespace(_sync_sdk=node_a)
        node_a._sync_sdk = node_b
        assert _has_sdk_profile_surface(node_a) is False
