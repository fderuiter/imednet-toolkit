"""Unit tests for airflow integration."""

import importlib.util
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock

import pytest
from tests.utils.airflow_mocks import setup_dummy_airflow

import imednet.sdk as sdk_mod


def _setup_airflow(monkeypatch):
    """Helper function to setup airflow."""
    setup_dummy_airflow(monkeypatch)


def test_imednet_hook_returns_sdk(monkeypatch):
    """Test that imednet hook returns sdk."""
    _setup_airflow(monkeypatch)

    conn = MagicMock()
    conn.login = "KEY"
    conn.password = "SEC"  # pragma: allowlist secret
    conn.extra_dejson = {"base_url": "https://example.com"}

    import airflow.sdk.bases.hook as hooks_base

    monkeypatch.setattr(
        hooks_base.BaseHook,
        "get_connection",
        classmethod(lambda cls, cid: conn),
    )

    import apache_airflow_providers_imednet as airflow_mod

    hook = airflow_mod.ImednetHook()
    sdk = hook.get_sdk_client()

    assert isinstance(sdk, sdk_mod.ImednetSDK)
    assert sdk.auth.get_headers() == {"x-api-key": "KEY", "x-imn-security-key": "SEC"}
    assert "x-api-key" not in sdk._client._client.headers
    assert sdk._client.base_url == "https://example.com"


def test_export_operator_calls_helper(monkeypatch):
    """Test that export operator calls helper."""
    _setup_airflow(monkeypatch)

    conn = MagicMock()
    import airflow.sdk.bases.hook as hooks_base

    monkeypatch.setattr(
        hooks_base.BaseHook,
        "get_connection",
        classmethod(lambda cls, cid: conn),
    )

    sdk = MagicMock()
    hook_inst = MagicMock(get_sdk_client=MagicMock(return_value=sdk))

    import apache_airflow_providers_imednet as airflow_mod
    import apache_airflow_providers_imednet.operators.export as export_ops

    monkeypatch.setattr(export_ops, "ImednetHook", MagicMock(return_value=hook_inst))
    export_mock = MagicMock()
    monkeypatch.setattr(airflow_mod.export, "export_to_csv", export_mock)

    with pytest.warns(DeprecationWarning, match="export_func"):
        op = airflow_mod.ImednetExportOperator(
            task_id="t",
            study_key="S",
            output_path="/tmp/out.csv",
            export_func="export_to_csv",
        )

    result = op.execute({})

    export_mock.assert_called_once_with(sdk, "S", "/tmp/out.csv", quality_gate_enabled=False)
    assert result == "/tmp/out.csv"


def test_export_operator_exposes_mapped_runtime_fields(monkeypatch):
    """Test that export operator exposes mapped runtime fields."""
    _setup_airflow(monkeypatch)

    from apache_airflow_providers_imednet import ImednetExportOperator

    assert ImednetExportOperator.mapped_runtime_fields == (
        "study_key",
        "output_path",
        "export_kwargs",
    )
    assert "study_key" in ImednetExportOperator.template_fields
    assert ImednetExportOperator.template_fields_renderers == {"export_kwargs": "json"}


def test_export_operator_copies_runtime_kwargs_and_resolves_sdk_at_execute(monkeypatch):
    """Test that export operator copies runtime kwargs and resolves sdk at execute."""
    _setup_airflow(monkeypatch)

    conn = MagicMock()
    import airflow.sdk.bases.hook as hooks_base

    monkeypatch.setattr(
        hooks_base.BaseHook,
        "get_connection",
        classmethod(lambda cls, cid: conn),
    )

    sdk = MagicMock()
    hook_inst = MagicMock(get_sdk_client=MagicMock(return_value=sdk))

    import apache_airflow_providers_imednet as airflow_mod
    import apache_airflow_providers_imednet.operators.export as export_ops

    hook_cls = MagicMock(return_value=hook_inst)
    monkeypatch.setattr(export_ops, "ImednetHook", hook_cls)
    export_mock = MagicMock()
    monkeypatch.setattr(airflow_mod.export, "export_to_json", export_mock)

    export_kwargs = {"orient": "records"}
    with pytest.warns(DeprecationWarning, match="export_func"):
        op = airflow_mod.ImednetExportOperator(
            task_id="t",
            study_key="S",
            output_path="/tmp/out.json",
            export_func="export_to_json",
            export_kwargs=export_kwargs,
        )

    export_kwargs["orient"] = "split"
    result = op.execute({})

    hook_cls.assert_called_once_with("imednet_default")
    hook_inst.get_sdk_client.assert_called_once_with()
    export_mock.assert_called_once_with(
        sdk, "S", "/tmp/out.json", orient="records", quality_gate_enabled=False
    )
    assert result == "/tmp/out.json"


def test_export_operator_rejects_unknown_export_callable(monkeypatch):
    """Test that export operator rejects unknown export callable."""
    _setup_airflow(monkeypatch)

    conn = MagicMock()
    import airflow.sdk.bases.hook as hooks_base

    monkeypatch.setattr(
        hooks_base.BaseHook,
        "get_connection",
        classmethod(lambda cls, cid: conn),
    )

    from apache_airflow_providers_imednet import ImednetExportOperator
    from apache_airflow_providers_imednet._airflow_compat import AirflowException

    with pytest.warns(DeprecationWarning, match="export_func"):
        op = ImednetExportOperator(
            task_id="t",
            study_key="S",
            output_path="/tmp/out.csv",
            export_func="does_not_exist",
        )

    get_sdk_spy = MagicMock(side_effect=AssertionError("_get_sdk must not run"))
    monkeypatch.setattr(op, "_get_sdk", get_sdk_spy)

    with pytest.raises(AirflowException, match="Unsupported export_func"):
        op.execute({})
    get_sdk_spy.assert_not_called()


def test_imednet_hook_non_dict_extras(monkeypatch):
    """Test that imednet hook rejects non-dict and malformed extras."""
    _setup_airflow(monkeypatch)

    conn = MagicMock()
    conn.login = "KEY"
    conn.password = "SEC"  # pragma: allowlist secret
    conn.extra_dejson = "not-a-dict"

    import airflow.sdk.bases.hook as hooks_base

    monkeypatch.setattr(
        hooks_base.BaseHook,
        "get_connection",
        classmethod(lambda cls, cid: conn),
    )

    from apache_airflow_providers_imednet._airflow_compat import AirflowException
    from apache_airflow_providers_imednet.hooks import ImednetHook

    hook = ImednetHook()
    with pytest.raises(AirflowException, match="Malformed Airflow connection extra JSON"):
        hook.get_sdk_client()

    conn.extra_dejson = ["not", "a", "dict"]
    with pytest.raises(AirflowException, match="expected a JSON object, got list"):
        hook.get_sdk_client()


def test_imednet_hook_get_extra_json_fallback(monkeypatch):
    """Test that imednet hook get extra json fallback."""
    _setup_airflow(monkeypatch)

    conn = MagicMock()
    conn.login = None
    conn.password = None
    conn.extra_dejson = None
    conn.get_extra = MagicMock(
        return_value=(
            '{"api_key":"GET_EXTRA_KEY","security_key":"GET_EXTRA_SEC","base_url":"https://get-extra"}'  # pragma: allowlist secret
        )
    )

    import airflow.sdk.bases.hook as hooks_base

    monkeypatch.setattr(
        hooks_base.BaseHook,
        "get_connection",
        classmethod(lambda cls, cid: conn),
    )

    from apache_airflow_providers_imednet.hooks import ImednetHook

    hook = ImednetHook()
    sdk = hook.get_sdk_client()

    assert sdk.auth.get_headers() == {
        "x-api-key": "GET_EXTRA_KEY",
        "x-imn-security-key": "GET_EXTRA_SEC",
    }
    assert sdk._client.base_url == "https://get-extra"
    conn.get_extra.assert_called_once_with()


def test_imednet_hook_extra_json_string_fallback(monkeypatch):
    """Test that imednet hook falls back to conn.extra when get_extra is empty and fails on invalid JSON."""
    _setup_airflow(monkeypatch)

    conn = MagicMock()
    conn.login = None
    conn.password = None
    conn.extra_dejson = None
    conn.get_extra = MagicMock(return_value="   ")
    conn.extra = '{"api_key":"EXTRA_FIELD_KEY","security_key":"EXTRA_FIELD_SEC","base_url":"https://extra"}'  # pragma: allowlist secret

    import airflow.sdk.bases.hook as hooks_base

    monkeypatch.setattr(
        hooks_base.BaseHook,
        "get_connection",
        classmethod(lambda cls, cid: conn),
    )

    from apache_airflow_providers_imednet._airflow_compat import AirflowException
    from apache_airflow_providers_imednet.hooks import ImednetHook

    hook = ImednetHook()
    sdk = hook.get_sdk_client()

    assert sdk.auth.get_headers() == {
        "x-api-key": "EXTRA_FIELD_KEY",
        "x-imn-security-key": "EXTRA_FIELD_SEC",
    }
    assert sdk._client.base_url == "https://extra"
    conn.get_extra.assert_called_once_with()

    conn.get_extra = MagicMock(return_value="not-json")
    with pytest.raises(AirflowException, match="Malformed Airflow connection extra JSON"):
        hook.get_sdk_client()
    conn.get_extra.assert_called_once_with()


@pytest.mark.parametrize("source", ["extra", "get_extra", "extra_with_empty_dejson"])
def test_imednet_hook_malformed_extra_json_fails_fast_without_leaking_secrets(monkeypatch, source):
    """Test that trailing-comma extra JSON fails fast and never leaks raw secret payloads."""
    _setup_airflow(monkeypatch)

    secret_val = "super-secret-inline-key-98765"  # pragma: allowlist secret
    malformed = f'{{"base_url": "https://staging.example.com", "api_key": "{secret_val}",}}'

    conn = MagicMock()
    conn.login = "LOGIN_KEY"
    conn.password = "LOGIN_SEC"  # pragma: allowlist secret
    conn.extra_dejson = {} if source == "extra_with_empty_dejson" else None
    if source == "get_extra":
        conn.get_extra = MagicMock(return_value=malformed)
        conn.extra = None
    else:
        conn.get_extra = MagicMock(return_value=None)
        conn.extra = malformed

    import airflow.sdk.bases.hook as hooks_base

    monkeypatch.setattr(
        hooks_base.BaseHook,
        "get_connection",
        classmethod(lambda cls, cid: conn),
    )

    from apache_airflow_providers_imednet._airflow_compat import AirflowException
    from apache_airflow_providers_imednet.hooks import ImednetHook

    hook = ImednetHook()
    with pytest.raises(AirflowException) as exc_info:
        hook.get_sdk_client()

    msg = str(exc_info.value)
    assert "Malformed Airflow connection extra JSON" in msg
    assert "line 1" in msg
    assert "column" in msg
    assert secret_val not in msg
    assert "staging.example.com" not in msg


@pytest.mark.parametrize(
    ("raw_json", "expected_type"),
    [
        ('["a", "b"]', "list"),
        ('"just-a-string"', "str"),
        ("123", "int"),
        ("true", "bool"),
    ],
)
def test_imednet_hook_non_object_extra_json_fails_fast(monkeypatch, raw_json, expected_type):
    """Test that valid JSON decoding to non-object types raises AirflowException."""
    _setup_airflow(monkeypatch)

    conn = MagicMock()
    conn.login = "KEY"
    conn.password = "SEC"  # pragma: allowlist secret
    conn.extra_dejson = {}
    conn.get_extra = MagicMock(return_value=None)
    conn.extra = raw_json

    import airflow.sdk.bases.hook as hooks_base

    monkeypatch.setattr(
        hooks_base.BaseHook,
        "get_connection",
        classmethod(lambda cls, cid: conn),
    )

    from apache_airflow_providers_imednet._airflow_compat import AirflowException
    from apache_airflow_providers_imednet.hooks import ImednetHook

    hook = ImednetHook()
    with pytest.raises(
        AirflowException,
        match=f"expected a JSON object, got {expected_type}",
    ):
        hook.get_sdk_client()


@pytest.mark.parametrize("empty_value", [None, "", "   \n\t  "])
def test_imednet_hook_empty_and_whitespace_extras_allowed(monkeypatch, empty_value):
    """Test that None, empty, and whitespace-only extra strings are treated as empty extras."""
    _setup_airflow(monkeypatch)

    conn = MagicMock()
    conn.login = "KEY"
    conn.password = "SEC"  # pragma: allowlist secret
    conn.host = "edc-staging.example.com"
    conn.port = None
    conn.schema = None
    conn.conn_type = "imednet"
    conn.extra_dejson = {}
    conn.get_extra = MagicMock(return_value=empty_value)
    conn.extra = empty_value

    import airflow.sdk.bases.hook as hooks_base

    monkeypatch.setattr(
        hooks_base.BaseHook,
        "get_connection",
        classmethod(lambda cls, cid: conn),
    )

    from apache_airflow_providers_imednet.hooks import ImednetHook

    hook = ImednetHook()
    sdk = hook.get_sdk_client()
    assert sdk.auth.get_headers() == {"x-api-key": "KEY", "x-imn-security-key": "SEC"}
    assert sdk._client.base_url == "https://edc-staging.example.com"


def test_imednet_hook_get_base_url_propagates_malformed_extra_json(monkeypatch):
    """Test that get_base_url propagates malformed extra JSON instead of falling back to prod."""
    _setup_airflow(monkeypatch)

    conn = MagicMock()
    conn.host = None
    conn.extra_dejson = {}
    conn.get_extra = MagicMock(return_value=None)
    conn.extra = '{"base_url": "https://staging.example.com",}'

    import airflow.sdk.bases.hook as hooks_base

    monkeypatch.setattr(
        hooks_base.BaseHook,
        "get_connection",
        classmethod(lambda cls, cid: conn),
    )

    from apache_airflow_providers_imednet._airflow_compat import AirflowException
    from apache_airflow_providers_imednet.hooks import ImednetHook

    hook = ImednetHook()
    with pytest.raises(AirflowException, match="Malformed Airflow connection extra JSON"):
        hook.get_base_url()


def test_imednet_hook_test_connection_fails_fast_on_malformed_extra_json(monkeypatch):
    """Test that test_connection returns failure without hitting prod or leaking secrets."""
    _setup_airflow(monkeypatch)

    secret_val = "secret-in-broken-json-12345"  # pragma: allowlist secret
    conn = MagicMock()
    conn.login = "KEY"
    conn.password = "SEC"  # pragma: allowlist secret
    conn.extra_dejson = {}
    conn.get_extra = MagicMock(return_value=None)
    conn.extra = f'{{"base_url": "https://staging.example.com", "api_key": "{secret_val}",}}'

    import airflow.sdk.bases.hook as hooks_base

    monkeypatch.setattr(
        hooks_base.BaseHook,
        "get_connection",
        classmethod(lambda cls, cid: conn),
    )

    import apache_airflow_providers_imednet.hooks as hooks_mod

    sdk_spy = MagicMock(side_effect=AssertionError("ImednetSDK must not be instantiated"))
    monkeypatch.setattr(hooks_mod, "ImednetSDK", sdk_spy)

    hook = hooks_mod.ImednetHook()
    ok, message = hook.test_connection()

    assert ok is False
    assert "Malformed Airflow connection extra JSON" in message
    assert secret_val not in message
    sdk_spy.assert_not_called()


def test_resolve_destination_connection_fails_fast_on_malformed_neo4j_extra_json(monkeypatch):
    """Test that malformed Neo4j extra JSON fails fast instead of silently downgrading TLS."""
    _setup_airflow(monkeypatch)

    conn = MagicMock()
    conn.host = "neo4j.internal"
    conn.port = 7687
    conn.conn_type = "generic"
    conn.login = "neo4j"
    conn.password = "neo4j-pass"  # pragma: allowlist secret
    conn.schema = None
    conn.extra_dejson = {}
    conn.get_extra = MagicMock(return_value=None)
    conn.extra = '{"encrypted": true, "database": "clinical",}'

    import airflow.sdk.bases.hook as hooks_base

    monkeypatch.setattr(
        hooks_base.BaseHook,
        "get_connection",
        classmethod(lambda cls, cid: conn),
    )

    from apache_airflow_providers_imednet._airflow_compat import AirflowException
    from apache_airflow_providers_imednet.hooks import ImednetHook

    with pytest.raises(AirflowException, match="Malformed Airflow connection extra JSON"):
        ImednetHook.resolve_destination_connection("neo4j_conn", "neo4j")


def test_imednet_hook_non_string_login(monkeypatch):
    """Test that imednet hook non string login."""
    _setup_airflow(monkeypatch)

    conn = MagicMock()
    conn.login = 123
    conn.password = "SEC"  # pragma: allowlist secret
    conn.extra_dejson = {
        "base_url": "https://example.com",
        "api_key": "FALLBACK_KEY",  # pragma: allowlist secret
    }

    import airflow.sdk.bases.hook as hooks_base

    monkeypatch.setattr(
        hooks_base.BaseHook,
        "get_connection",
        classmethod(lambda cls, cid: conn),
    )

    from apache_airflow_providers_imednet.hooks import ImednetHook

    hook = ImednetHook()
    sdk = hook.get_sdk_client()
    assert sdk.auth.get_headers() == {"x-api-key": "FALLBACK_KEY", "x-imn-security-key": "SEC"}


def test_imednet_hook_non_string_password(monkeypatch):
    """Test that imednet hook non string password."""
    _setup_airflow(monkeypatch)

    conn = MagicMock()
    conn.login = "KEY"
    conn.password = 123
    conn.extra_dejson = {
        "base_url": "https://example.com",
        "security_key": "FALLBACK_SEC",
    }

    import airflow.sdk.bases.hook as hooks_base

    monkeypatch.setattr(
        hooks_base.BaseHook,
        "get_connection",
        classmethod(lambda cls, cid: conn),
    )

    from apache_airflow_providers_imednet.hooks import ImednetHook

    hook = ImednetHook()
    sdk = hook.get_sdk_client()
    assert sdk.auth.get_headers() == {"x-api-key": "KEY", "x-imn-security-key": "FALLBACK_SEC"}


def test_imednet_hook_environment_fallback(monkeypatch):
    """Test that imednet hook environment fallback."""
    _setup_airflow(monkeypatch)
    monkeypatch.setenv("IMEDNET_API_KEY", "ENV_KEY")
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "ENV_SEC")

    conn = MagicMock()
    conn.login = None
    conn.password = None
    # Intentionally invalid non-string extras to verify env fallback normalization.
    conn.extra_dejson = {"api_key": 123, "security_key": object(), "base_url": 456}

    import airflow.sdk.bases.hook as hooks_base

    monkeypatch.setattr(
        hooks_base.BaseHook,
        "get_connection",
        classmethod(lambda cls, cid: conn),
    )

    from apache_airflow_providers_imednet.hooks import ImednetHook

    hook = ImednetHook()
    sdk = hook.get_sdk_client()
    assert sdk.auth.get_headers() == {"x-api-key": "ENV_KEY", "x-imn-security-key": "ENV_SEC"}
    assert sdk._client.base_url != "456"


def test_imednet_hook_describe_connection_redacts_credentials(monkeypatch):
    """Test that imednet hook describe connection redacts credentials."""
    _setup_airflow(monkeypatch)

    conn = MagicMock()
    conn.login = "KEY"
    conn.password = "SEC"  # pragma: allowlist secret
    conn.extra_dejson = {
        "base_url": "https://example.com",
        "api_key": "EXTRA_KEY",  # pragma: allowlist secret
    }

    import airflow.sdk.bases.hook as hooks_base

    monkeypatch.setattr(
        hooks_base.BaseHook,
        "get_connection",
        classmethod(lambda cls, cid: conn),
    )

    from apache_airflow_providers_imednet.hooks import ImednetHook

    hook = ImednetHook("imednet_custom")
    metadata = hook.describe_connection()

    assert metadata == {
        "imednet_conn_id": "imednet_custom",
        "base_url": "https://example.com",
        "api_key": "***",
        "security_key": "***",
        "oidc_token": "***",
        "api_key_configured": True,
        "security_key_configured": True,
        "oidc_token_configured": False,
    }


def test_imednet_hook_prefers_extras_over_environment(monkeypatch):
    """Test that imednet hook prefers extras over environment."""
    _setup_airflow(monkeypatch)
    monkeypatch.setenv("IMEDNET_API_KEY", "ENV_KEY")
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "ENV_SEC")

    conn = MagicMock()
    conn.login = "LOGIN_KEY"
    conn.password = "LOGIN_SEC"  # pragma: allowlist secret
    conn.extra_dejson = {
        "api_key": "EXTRA_KEY",  # pragma: allowlist secret
        "security_key": "EXTRA_SEC",
    }

    import airflow.sdk.bases.hook as hooks_base

    monkeypatch.setattr(
        hooks_base.BaseHook,
        "get_connection",
        classmethod(lambda cls, cid: conn),
    )

    from apache_airflow_providers_imednet.hooks import ImednetHook

    hook = ImednetHook()
    sdk = hook.get_sdk_client()
    assert sdk.auth.get_headers() == {"x-api-key": "EXTRA_KEY", "x-imn-security-key": "EXTRA_SEC"}


def test_imednet_hook_study_discovery_serialization_safe(monkeypatch):
    """Test that imednet hook study discovery serialization safe."""
    _setup_airflow(monkeypatch)

    from apache_airflow_providers_imednet.hooks import ImednetHook

    class _StudyModel:
        """Test suite for  StudyModel."""

        def model_dump(self, mode="json", by_alias=True):
            """Helper function to model dump."""
            assert mode == "json"
            assert by_alias is True
            return {
                "studyKey": "S-001",
                "dateModified": datetime(2025, 1, 1, tzinfo=timezone.utc),
                "api_key": "SECRET",  # pragma: allowlist secret
                "flags": ("a", "b"),
            }

    sdk = MagicMock()
    sdk.studies.list.return_value = [_StudyModel()]

    hook = ImednetHook()
    monkeypatch.setattr(hook, "get_sdk_client", MagicMock(return_value=sdk))

    metadata = hook.list_studies_metadata()
    keys = hook.list_study_keys()

    assert metadata == [
        {
            "studyKey": "S-001",
            "dateModified": "2025-01-01T00:00:00+00:00",
            "api_key": "***",
            "flags": ["a", "b"],
        }
    ]
    assert keys == ["S-001"]


# Anchored at repo root so the path stays valid regardless of test-runner CWD.
_EXAMPLES_AIRFLOW_DIR = Path(__file__).parent.parent.parent / "examples" / "airflow"


def _setup_airflow_for_dag(monkeypatch):
    """Extended Airflow mock that supports DAG context managers and task decorators.

    Used to load example DAG modules (e.g. multi_study_pipeline.py) without a
    live Airflow installation.
    """
    _setup_airflow(monkeypatch)

    airflow_mod = sys.modules["airflow"]

    class _DummyDAG:
        """Test suite for  DummyDAG."""

        def __init__(self, *args, **kwargs):
            """Initialize the test object."""

        def __enter__(self):
            """Helper function to   enter  ."""
            return self

        def __exit__(self, *args):
            """Helper function to   exit  ."""

    class _DummyTaskDecorator:
        """Thin shim for ``@task`` and ``@task(...)``."""

        def __call__(self, *args, **kwargs):
            """Helper function to   call  ."""
            if len(args) == 1 and callable(args[0]):
                # bare @task usage
                return args[0]

            # @task(...) — return a no-op decorator
            def _decorator(fn):
                """Helper function to  decorator."""
                return fn

            return _decorator

    decorators_mod = ModuleType("airflow.decorators")
    decorators_mod.task = _DummyTaskDecorator()
    airflow_mod.DAG = _DummyDAG
    airflow_mod.decorators = decorators_mod
    airflow_mod.sdk.DAG = _DummyDAG
    airflow_mod.sdk.task = _DummyTaskDecorator()
    monkeypatch.setitem(sys.modules, "airflow.decorators", decorators_mod)

    class _DummyOperator:
        """Test suite for  DummyOperator."""

        template_fields = ()
        # Mirrors ImednetExportOperator.mapped_runtime_fields: these are the fields
        # that Airflow sets at runtime (via template rendering / expand_kwargs) and
        # that the operator must read from self at execute time, not from __init__.
        mapped_runtime_fields = ("study_key", "output_path", "export_kwargs")

        def __init__(self, **kwargs):
            """Initialize the test object."""

        @classmethod
        def partial(cls, **kwargs):
            """Helper function to partial."""

            class _PartialOp:
                """Test suite for  PartialOp."""

                def expand_kwargs(self, targets):
                    """Helper function to expand kwargs."""

            return _PartialOp()

    class _DummyHook:
        """Test suite for  DummyHook."""

        def __init__(self, conn_id: str = "imednet_default") -> None:
            """Initialize the test object."""

        def list_study_keys(self):
            """Helper function to list study keys."""
            return []

    provider_mod = ModuleType("apache_airflow_providers_imednet")
    provider_mod.ImednetExportOperator = _DummyOperator  # type: ignore[attr-defined]
    provider_mod.ImednetHook = _DummyHook  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "apache_airflow_providers_imednet", provider_mod)


def test_to_primitive_unknown_object_type_falls_back_to_str(monkeypatch):
    """_to_primitive produces a string for objects that don't match any known type."""
    _setup_airflow(monkeypatch)
    from apache_airflow_providers_imednet.hooks import ImednetHook

    class _Opaque:
        """Test suite for  Opaque."""

        def __str__(self):
            """Helper function to   str  ."""
            return "opaque-repr"

    result = ImednetHook._to_primitive(_Opaque())
    assert result == "opaque-repr"


def test_to_primitive_nested_sensitive_keys_are_redacted(monkeypatch):
    """Deeply nested sensitive keys inside _to_primitive output are masked."""
    _setup_airflow(monkeypatch)
    from apache_airflow_providers_imednet.hooks import ImednetHook

    data = {
        "studyKey": "S-001",
        "meta": {
            "api_key": "SECRET",  # pragma: allowlist secret
            "security_key": "ALSO_SECRET",
            "description": "public info",
        },
        "tags": ["clinical", "phase2"],
    }
    result = ImednetHook._to_primitive(data)
    assert isinstance(result, dict)
    assert result["studyKey"] == "S-001"
    assert result["meta"]["api_key"] == "***"  # type: ignore[index]
    assert result["meta"]["security_key"] == "***"  # type: ignore[index]
    assert result["meta"]["description"] == "public info"  # type: ignore[index]
    assert result["tags"] == ["clinical", "phase2"]


def test_export_operator_template_field_rendering_simulation(monkeypatch):
    """Template-field mutations (simulating Jinja rendering) are reflected at execute time.

    Airflow resolves ``template_fields`` by rendering Jinja and then *setting* the
    rendered value back onto the operator instance.  This test verifies that all
    mapped runtime fields (``study_key``, ``output_path``, ``export_kwargs``) are
    picked up from the instance at execute time rather than captured at construction.
    """
    _setup_airflow(monkeypatch)

    import apache_airflow_providers_imednet as airflow_mod
    import apache_airflow_providers_imednet.operators.export as export_ops

    sdk = MagicMock()
    hook_inst = MagicMock(get_sdk_client=MagicMock(return_value=sdk))
    monkeypatch.setattr(export_ops, "ImednetHook", MagicMock(return_value=hook_inst))
    export_mock = MagicMock()
    monkeypatch.setattr(airflow_mod.export, "export_to_csv", export_mock)

    # Operator is built with template-placeholder strings (as from .partial().expand_kwargs())
    op = airflow_mod.ImednetExportOperator(
        task_id="export_records",
        study_key="{{ ti.xcom_pull('discover_studies')[0]['study_key'] }}",
        output_path="{{ ti.xcom_pull('discover_studies')[0]['output_path'] }}",
        destination="csv",
        export_kwargs={"index": "{{ params.use_index }}"},
    )

    # Simulate Airflow template rendering: Airflow sets the rendered values back
    op.study_key = "RENDERED-STUDY-001"
    op.output_path = "/data/RENDERED-STUDY-001.csv"
    op.export_kwargs = {"index": False}

    result = op.execute({})

    export_mock.assert_called_once_with(
        sdk,
        "RENDERED-STUDY-001",
        "/data/RENDERED-STUDY-001.csv",
        index=False,
        quality_gate_enabled=False,
    )
    assert result == "/data/RENDERED-STUDY-001.csv"


def test_list_study_keys_with_snake_case_study_key_field(monkeypatch):
    """list_study_keys returns keys from metadata using ``study_key`` (snake_case)."""
    _setup_airflow(monkeypatch)
    from apache_airflow_providers_imednet.hooks import ImednetHook

    hook = ImednetHook()
    monkeypatch.setattr(
        hook,
        "list_studies_metadata",
        MagicMock(return_value=[{"study_key": "S-SNAKE"}]),
    )
    assert hook.list_study_keys() == ["S-SNAKE"]


def test_list_studies_metadata_returns_empty_for_no_studies(monkeypatch):
    """list_studies_metadata returns an empty list when the SDK reports zero studies."""
    _setup_airflow(monkeypatch)
    from apache_airflow_providers_imednet.hooks import ImednetHook

    sdk = MagicMock()
    sdk.studies.list.return_value = []

    hook = ImednetHook()
    monkeypatch.setattr(hook, "get_sdk_client", MagicMock(return_value=sdk))

    assert hook.list_studies_metadata() == []


def test_list_study_keys_skips_entries_without_recognized_key(monkeypatch):
    """list_study_keys omits entries with no ``studyKey``/``study_key`` or an empty value."""
    _setup_airflow(monkeypatch)
    from apache_airflow_providers_imednet.hooks import ImednetHook

    hook = ImednetHook()
    monkeypatch.setattr(
        hook,
        "list_studies_metadata",
        MagicMock(
            return_value=[
                {"studyKey": "S-001"},
                {"no_key_here": "value"},  # neither field present
                {"studyKey": ""},  # empty string — skipped
                {"study_key": "S-003"},
            ]
        ),
    )
    assert hook.list_study_keys() == ["S-001", "S-003"]


def test_export_operator_resolves_snowflake_sink(monkeypatch):
    """Test that export operator resolves snowflake sink."""
    _setup_airflow(monkeypatch)
    conn = MagicMock()
    import airflow.sdk.bases.hook as hooks_base

    monkeypatch.setattr(hooks_base.BaseHook, "get_connection", classmethod(lambda cls, cid: conn))

    # Mock SDK sinks namespace
    mock_snowflake_sink_cls = MagicMock()
    mock_snowflake_sink_cls.return_value = MagicMock()
    sinks_mock = MagicMock(SnowflakeExportSink=mock_snowflake_sink_cls)

    import apache_airflow_providers_imednet as airflow_mod
    import apache_airflow_providers_imednet.operators.export as export_ops

    sdk = MagicMock(sinks=sinks_mock)
    # Mock records.list to return a single dummy record
    sdk.records.list.return_value = [{"record_id": "test"}]
    hook_inst = MagicMock(get_sdk_client=MagicMock(return_value=sdk))
    monkeypatch.setattr(export_ops, "ImednetHook", MagicMock(return_value=hook_inst))

    op = airflow_mod.ImednetExportOperator(
        task_id="t",
        study_key="S",
        destination="snowflake",
    )

    op.execute({})

    mock_snowflake_sink_cls.assert_called()
    sink_instance = mock_snowflake_sink_cls.return_value
    sink_instance.__enter__.assert_called_once()
    sink_instance.write_batch.assert_called()


def test_reference_dag_safe_study_path_fragment(monkeypatch):
    """``_safe_study_path_fragment`` in airflow_multi_study_pipeline generates filesystem-safe tokens.

    The function is imported from the production reference DAG to provide true
    regression coverage (not an inline copy).  A minimal mock is applied so the
    DAG module loads without a live Airflow environment.
    """
    _setup_airflow_for_dag(monkeypatch)

    dag_path = _EXAMPLES_AIRFLOW_DIR / "airflow_multi_study_pipeline.py"
    spec = importlib.util.spec_from_file_location("_test_multi_study_pipeline", dag_path)
    assert spec is not None and spec.loader is not None, (
        "Could not locate airflow_multi_study_pipeline.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[union-attr]

    fn = module._safe_study_path_fragment

    assert fn("STUDY-001") == "STUDY-001"
    assert fn("PROT-01") == "PROT-01"
    assert fn("study key!@#$") == "study_key"
    assert fn("---") == "study"
    assert fn("") == "study"
    assert fn("__leading__trailing__") == "leading__trailing"


def test_imednet_hook_oidc_config_redaction_and_single_load_config(monkeypatch):
    """ImednetHook isolates named connections by default and supports explicit allow_env_fallback."""
    import os
    from unittest.mock import patch

    import httpx

    import imednet.config as config_mod
    from imednet.auth.oidc import OIDCAuth

    _setup_airflow(monkeypatch)
    monkeypatch.delenv("IMEDNET_API_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_SECURITY_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_STRICT_MODE", raising=False)
    monkeypatch.setenv("IMEDNET_TIMEOUT", "47.5")

    conn = MagicMock()
    conn.login = None
    conn.password = None
    conn.extra_dejson = {
        "oidc_token": "airflow-oidc-jwt",  # pragma: allowlist secret
        "base_url": "https://airflow.imednet.example",
        "strict_mode": "true",
        "simulation_mode": False,
    }

    import airflow.sdk.bases.hook as hooks_base

    monkeypatch.setattr(
        hooks_base.BaseHook,
        "get_connection",
        classmethod(lambda cls, cid: conn),
    )

    from apache_airflow_providers_imednet.hooks import ImednetHook

    call_count = 0
    real_load = config_mod.load_config

    def spy_load(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        return real_load(*args, **kwargs)

    hook = ImednetHook("imednet_oidc")
    with (
        patch("apache_airflow_providers_imednet.hooks.load_config", side_effect=spy_load),
        patch("imednet.sdk.load_config", side_effect=spy_load),
        patch("imednet.core.base_client.load_config", side_effect=spy_load),
    ):
        sdk = hook.get_conn()
        try:
            assert call_count == 0
            assert isinstance(sdk.auth, OIDCAuth)
            assert sdk.config.oidc_token == "airflow-oidc-jwt"
            assert sdk.config.base_url == "https://airflow.imednet.example"
            assert sdk.config.timeout == 30.0
            assert sdk.config.strict_mode is True
            assert sdk._client.timeout == httpx.Timeout(30.0)
            assert "IMEDNET_STRICT_MODE" not in os.environ
        finally:
            sdk.close()

        hook_with_env = ImednetHook("imednet_oidc", allow_env_fallback=True)
        sdk_env = hook_with_env.get_conn()
        try:
            assert call_count == 1
            assert isinstance(sdk_env.auth, OIDCAuth)
            assert sdk_env.config.oidc_token == "airflow-oidc-jwt"
            assert sdk_env.config.base_url == "https://airflow.imednet.example"
            assert sdk_env.config.timeout == 47.5
            assert sdk_env.config.strict_mode is True
            assert sdk_env._client.timeout == httpx.Timeout(47.5)
        finally:
            sdk_env.close()

    # Check explicit numeric/string timeout & simulation_mode in extras without API keys or OIDC
    conn.extra_dejson = {"simulation_mode": "true", "timeout": "19.0", "strict_mode": 1}
    sim_sdk = hook.get_conn()
    try:
        assert sim_sdk.config.simulation_mode is True
        assert sim_sdk.config.timeout == 19.0
        assert sim_sdk.config.strict_mode is True
    finally:
        sim_sdk.close()

    # Check oidc_token redaction in _to_primitive and describe_connection
    conn.extra_dejson = {"oidc_token": "raw-oidc-secret"}  # pragma: allowlist secret
    desc = hook.describe_connection()
    assert desc["oidc_token"] == "***"
    assert desc["oidc_token_configured"] is True
    assert "raw-oidc-secret" not in str(desc)

    redacted = ImednetHook._to_primitive(
        {
            "oidc_token": "raw-oidc-secret",  # pragma: allowlist secret
            "nested": {"OIDC_TOKEN": "raw-nested-oidc"},  # pragma: allowlist secret
        }
    )
    assert redacted == {"oidc_token": "***", "nested": {"OIDC_TOKEN": "***"}}


def test_airflow_sensor_operator_and_hook_close_sdk_on_completion_and_error(monkeypatch, tmp_path):
    """Sensor poke, ExportOperator execute, and Hook list_studies_metadata close SDK transports."""
    import httpx

    from imednet.sdk import ImednetSDK

    _setup_airflow(monkeypatch)
    import apache_airflow_providers_imednet as airflow_mod
    import apache_airflow_providers_imednet.operators.export as export_ops
    from apache_airflow_providers_imednet._airflow_compat import AirflowException
    from apache_airflow_providers_imednet.hooks import ImednetHook

    def _make_sdk(handler) -> ImednetSDK:
        return ImednetSDK(
            api_key="test_key",  # pragma: allowlist secret
            security_key="test_sec",  # pragma: allowlist secret
            retries=0,
            transport=httpx.MockTransport(handler),
        )

    # 1. ImednetJobSensor.poke: normal completion and error
    sdk_poke_ok = _make_sdk(
        lambda _req: httpx.Response(
            200,
            json={"batchId": "B1", "jobId": "J1", "state": "COMPLETED"},
        )
    )
    sensor_ok = airflow_mod.ImednetJobSensor(task_id="s1", study_key="STUDY1", batch_id="B1")
    monkeypatch.setattr(sensor_ok, "_get_sdk", lambda: sdk_poke_ok)
    poke_res = sensor_ok.poke({})
    assert bool(poke_res) is True
    assert isinstance(poke_res, airflow_mod._airflow_compat.PokeReturnValue)
    assert "results" not in poke_res.xcom_value
    assert sdk_poke_ok._client._client.is_closed

    sdk_poke_err = _make_sdk(
        lambda _req: httpx.Response(
            200,
            json={"batchId": "B2", "jobId": "J2", "state": "FAILED"},
        )
    )
    sensor_err = airflow_mod.ImednetJobSensor(task_id="s2", study_key="STUDY1", batch_id="B2")
    monkeypatch.setattr(sensor_err, "_get_sdk", lambda: sdk_poke_err)
    with pytest.raises(AirflowException):
        sensor_err.poke({})
    assert sdk_poke_err._client._client.is_closed

    # 2. ImednetExportOperator.execute: normal completion, error, and oidc_token secret guard
    with pytest.raises(AirflowException, match="oidc_token"):
        airflow_mod.ImednetExportOperator(
            task_id="bad_oidc",
            study_key="STUDY1",
            export_kwargs={"oidc_token": "raw-jwt"},  # pragma: allowlist secret
        )

    sdk_exp_ok = _make_sdk(lambda _req: httpx.Response(200, json={"data": []}))
    monkeypatch.setattr(export_ops.export, "export_to_csv", lambda *_a, **_k: None)
    op_ok = airflow_mod.ImednetExportOperator(
        task_id="exp_ok",
        study_key="STUDY1",
        destination="csv",
        output_path=str(tmp_path / "out.csv"),
    )
    monkeypatch.setattr(op_ok, "_get_sdk", lambda: sdk_exp_ok)
    assert op_ok.execute({}) == str(tmp_path / "out.csv")
    assert sdk_exp_ok._client._client.is_closed

    sdk_exp_err = _make_sdk(lambda _req: httpx.Response(200, json={"data": []}))

    def _fail_export(*_a, **_k):
        raise RuntimeError("export failed")

    monkeypatch.setattr(export_ops.export, "export_to_csv", _fail_export)
    op_err = airflow_mod.ImednetExportOperator(
        task_id="exp_err",
        study_key="STUDY1",
        destination="csv",
        output_path=str(tmp_path / "err.csv"),
    )
    monkeypatch.setattr(op_err, "_get_sdk", lambda: sdk_exp_err)
    with pytest.raises(RuntimeError, match="export failed"):
        op_err.execute({})
    assert sdk_exp_err._client._client.is_closed

    # 3. ImednetHook.list_studies_metadata: normal completion and error
    sdk_list_ok = _make_sdk(
        lambda _req: httpx.Response(
            200,
            json={
                "data": [{"studyKey": "S-1", "studyName": "Study One"}],
                "pagination": {"currentPage": 0, "size": 100, "totalPages": 1, "totalElements": 1},
            },
        )
    )
    hook = ImednetHook()
    monkeypatch.setattr(hook, "get_sdk_client", lambda: sdk_list_ok)
    studies_meta = hook.list_studies_metadata()
    assert len(studies_meta) == 1
    assert studies_meta[0]["studyKey"] == "S-1"
    assert sdk_list_ok._client._client.is_closed

    def _raise_connect_error(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("upstream down")

    sdk_list_err = _make_sdk(_raise_connect_error)
    monkeypatch.setattr(hook, "get_sdk_client", lambda: sdk_list_err)
    with pytest.raises(Exception, match="Network request failed"):
        hook.list_studies_metadata()
    assert sdk_list_err._client._client.is_closed


@pytest.fixture(autouse=True, scope="module")
def _cleanup_mocked_airflow_provider_modules():
    """Evict provider modules bound to dummy Airflow stubs on module setup and teardown."""
    for mod in list(sys.modules):
        if mod.startswith(("apache_airflow_providers_imednet", "airflow.providers.imednet")):
            sys.modules.pop(mod, None)
    yield
    for mod in list(sys.modules):
        if mod.startswith(("apache_airflow_providers_imednet", "airflow.providers.imednet")):
            sys.modules.pop(mod, None)
    providers_pkg = sys.modules.get("airflow.providers")
    if providers_pkg is not None:
        providers_pkg.__dict__.pop("imednet", None)


def test_export_operator_full_template_fields_contract(monkeypatch):
    """Verify full template_fields tuple includes mapped runtime, watermark, and filter fields."""
    monkeypatch.delitem(sys.modules, "apache_airflow_providers_imednet", raising=False)
    monkeypatch.delitem(sys.modules, "airflow.providers.imednet", raising=False)

    _setup_airflow(monkeypatch)
    from apache_airflow_providers_imednet import ImednetExportOperator

    assert ImednetExportOperator.template_fields == (
        "study_key",
        "output_path",
        "export_kwargs",
        "modified_since",
        "record_filter",
        "record_data_filter",
        "stream_name",
        "imednet_conn_id",
        "destination_conn_id",
    )


def test_export_operator_rejects_secrets_in_templated_filter_fields(monkeypatch):
    """Templated filter and stream fields reject secret keys and credentialed URIs."""
    monkeypatch.delitem(sys.modules, "apache_airflow_providers_imednet", raising=False)
    monkeypatch.delitem(sys.modules, "airflow.providers.imednet", raising=False)

    _setup_airflow(monkeypatch)
    from apache_airflow_providers_imednet import ImednetExportOperator
    from apache_airflow_providers_imednet._airflow_compat import AirflowException

    # Mapping keys in record_filter represent clinical/record attributes (e.g. secret='no'),
    # while embedded credential assignments or credentialed URIs in values are rejected.
    allowed_filter_op = ImednetExportOperator(
        task_id="allowed_secret_attr_filter",
        study_key="STUDY-1",
        record_filter={"secret": "no"},
    )
    assert allowed_filter_op.record_filter == {"secret": "no"}

    with pytest.raises(AirflowException, match="record_filter"):
        ImednetExportOperator(
            task_id="bad_filter",
            study_key="STUDY-1",
            record_filter={"filter": "password=leaked"},  # pragma: allowlist secret
        )

    op = ImednetExportOperator(task_id="ok", study_key="STUDY-1")
    with pytest.raises(AirflowException, match="stream_name"):
        op.stream_name = "postgresql://user:pass@db.example/prod"  # pragma: allowlist secret


def test_hook_conn_schema_subpath_regex_filters_and_mapped_study_shard_streams(monkeypatch):
    """ImednetHook preserves conn.schema subpaths, ExportOperator accepts TOKEN=~pos, and Study shards get distinct stream_name values."""
    from types import SimpleNamespace

    monkeypatch.delitem(sys.modules, "apache_airflow_providers_imednet", raising=False)
    monkeypatch.delitem(sys.modules, "airflow.providers.imednet", raising=False)

    _setup_airflow(monkeypatch)
    from apache_airflow_providers_imednet import ImednetExportOperator
    from apache_airflow_providers_imednet.hooks import ImednetHook

    # 1. conn.schema reverse-proxy subpath preservation before sanitize_base_url
    proxy_conn = SimpleNamespace(
        conn_type="imednet",
        host="edc.corp.example.org",
        schema="subpath/api/v1/edc",
        port=None,
        login="k",
        password="s",
        extra_dejson={},
    )
    assert (
        ImednetHook._resolve_connection_base_url(proxy_conn, {})
        == "https://edc.corp.example.org/subpath"
    )

    # 2. TOKEN=~pos and TOKEN==1 clinical Variable filters are accepted without raising
    regex_op_a = ImednetExportOperator(
        task_id="sharded_export",
        study_key="STUDY-SHARD",
        destination="snowflake",
        incremental=True,
        record_data_filter="TOKEN=~pos",
        export_kwargs={"database": "CLIN", "schema": "RAW", "table": "RECORDS"},
    )
    regex_op_b = ImednetExportOperator(
        task_id="sharded_export",
        study_key="STUDY-SHARD",
        destination="snowflake",
        incremental=True,
        record_data_filter="TOKEN==1",
        export_kwargs={"database": "CLIN", "schema": "RAW", "table": "RECORDS"},
    )
    assert regex_op_a.record_data_filter == "TOKEN=~pos"
    assert regex_op_b.record_data_filter == "TOKEN==1"

    # 3. Mapped shards targeting different slices of the same Study receive distinct stream_name values
    ctx = {"dag_id": "clinical_sync"}
    stream_a = regex_op_a._default_airflow_stream_name(
        "snowflake",
        sink_prefix=True,
        context=ctx,
        conn_settings={},
    )
    stream_b = regex_op_b._default_airflow_stream_name(
        "snowflake",
        sink_prefix=True,
        context=ctx,
        conn_settings={},
    )
    assert stream_a != stream_b

    # Also verify export_kwargs-mapped shards (e.g. record_filter or domain) isolate stream_name
    shard_kw_1 = ImednetExportOperator(
        task_id="mapped_domain_export",
        study_key="STUDY-SHARD",
        destination="duckdb",
        output_path="/tmp/study.duckdb",
        incremental=True,
        export_kwargs={"record_filter": {"formKey": "AE"}},
    )
    shard_kw_2 = ImednetExportOperator(
        task_id="mapped_domain_export",
        study_key="STUDY-SHARD",
        destination="duckdb",
        output_path="/tmp/study.duckdb",
        incremental=True,
        export_kwargs={"record_filter": {"formKey": "CM"}},
    )
    assert shard_kw_1._default_airflow_stream_name(
        "duckdb", context=ctx, conn_settings={}
    ) != shard_kw_2._default_airflow_stream_name("duckdb", context=ctx, conn_settings={})


def test_imednet_hook_isolates_resolved_connections_from_ambient_env(monkeypatch):
    """Ambient IMEDNET_* env vars do not bleed into get_conn(), get_async_conn(), or get_base_url()."""
    import asyncio
    from types import SimpleNamespace

    from imednet.auth.oidc import OIDCAuth
    from imednet.config import ResultResolutionPolicy

    _setup_airflow(monkeypatch)
    monkeypatch.setenv("IMEDNET_OIDC_TOKEN", "ambient-oidc-token")  # pragma: allowlist secret
    monkeypatch.setenv("IMEDNET_API_KEY", "ambient-api-key")  # pragma: allowlist secret
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "ambient-sec-key")  # pragma: allowlist secret
    monkeypatch.setenv("IMEDNET_BASE_URL", "https://ambient.invalid")
    monkeypatch.setenv("IMEDNET_TIMEOUT", "99.0")
    monkeypatch.setenv("IMEDNET_STRICT_MODE", "true")
    monkeypatch.setenv("IMEDNET_SIMULATION_MODE", "true")
    monkeypatch.setenv("IMEDNET_RESULT_RESOLUTION_POLICY", "never")

    import airflow.sdk.bases.hook as hooks_base

    from apache_airflow_providers_imednet.hooks import ImednetHook

    # 1. Named connection with API keys only: no ambient OIDC, base_url, timeout, flags, or policy
    api_key_conn = SimpleNamespace(
        login="conn-api-key",  # pragma: allowlist secret
        password="conn-sec-key",  # pragma: allowlist secret
        extra_dejson={},
    )
    monkeypatch.setattr(
        hooks_base.BaseHook,
        "get_connection",
        classmethod(lambda cls, cid: api_key_conn),
    )

    hook = ImednetHook("imednet_study_a")
    sdk = hook.get_conn()
    try:
        assert sdk.config.api_key == "conn-api-key"  # pragma: allowlist secret
        assert sdk.config.security_key == "conn-sec-key"
        assert sdk.config.oidc_token is None
        assert sdk.config.base_url is None
        assert sdk.config.timeout == 30.0
        assert sdk.config.strict_mode is False
        assert sdk.config.simulation_mode is False
        assert sdk.config.result_resolution_policy is ResultResolutionPolicy.IF_RESULT_URL
        assert sdk.auth.get_headers() == {
            "x-api-key": "conn-api-key",
            "x-imn-security-key": "conn-sec-key",
        }
    finally:
        sdk.close()

    async def _check_async_api_key() -> None:
        async with await hook.get_async_conn() as async_sdk:
            assert async_sdk.config.api_key == "conn-api-key"  # pragma: allowlist secret
            assert async_sdk.config.security_key == "conn-sec-key"
            assert async_sdk.config.oidc_token is None
            assert async_sdk.config.base_url is None
            assert async_sdk.config.timeout == 30.0
            assert async_sdk.config.simulation_mode is False
            assert async_sdk.config.result_resolution_policy is ResultResolutionPolicy.IF_RESULT_URL

    asyncio.run(_check_async_api_key())
    assert hook.get_base_url() == "https://edc.prod.imednetapi.com"
    assert ImednetHook("imednet_study_a", allow_env_fallback=True).get_base_url() == (
        "https://ambient.invalid"
    )

    # 2. Named connection with OIDC token only: no ambient API/security keys
    oidc_conn = SimpleNamespace(
        login=None,
        password=None,
        extra_dejson={"oidc_token": "conn-oidc-jwt"},  # pragma: allowlist secret
    )
    monkeypatch.setattr(
        hooks_base.BaseHook,
        "get_connection",
        classmethod(lambda cls, cid: oidc_conn),
    )
    oidc_hook = ImednetHook("imednet_study_oidc")
    oidc_sdk = oidc_hook.get_conn()
    try:
        assert isinstance(oidc_sdk.auth, OIDCAuth)
        assert oidc_sdk.config.oidc_token == "conn-oidc-jwt"
        assert oidc_sdk.config.api_key is None
        assert oidc_sdk.config.security_key is None
        assert oidc_sdk.config.simulation_mode is False
    finally:
        oidc_sdk.close()

    # 3. Named connection with simulation_mode=true only: succeeds without credentials or env bleed
    sim_conn = SimpleNamespace(
        login=None,
        password=None,
        extra_dejson={"simulation_mode": True},
    )
    monkeypatch.setattr(
        hooks_base.BaseHook,
        "get_connection",
        classmethod(lambda cls, cid: sim_conn),
    )
    sim_hook = ImednetHook("imednet_sim")
    sim_sdk = sim_hook.get_conn()
    try:
        assert sim_sdk.config.simulation_mode is True
        assert sim_sdk.config.api_key == "simulated_api_key"  # pragma: allowlist secret
        assert sim_sdk.config.security_key == "simulated_security_key"
        assert sim_sdk.config.oidc_token is None
        assert sim_sdk.config.base_url is None
    finally:
        sim_sdk.close()

    # 4. get_base_url() uses IMEDNET_BASE_URL when imednet_default lookup fails, not named lookup
    monkeypatch.setattr(
        hooks_base.BaseHook,
        "get_connection",
        classmethod(lambda cls, cid: (_ for _ in ()).throw(RuntimeError("not found"))),
    )
    assert ImednetHook().get_base_url() == "https://ambient.invalid"
    assert ImednetHook("missing_named_conn").get_base_url() == "https://edc.prod.imednetapi.com"
    assert ImednetHook("missing_named_conn", allow_env_fallback=True).get_base_url() == (
        "https://ambient.invalid"
    )


def test_imednet_hook_study_key_and_result_resolution_policy_extras(monkeypatch):
    """ImednetHook exposes get_default_study_key() and passes result_resolution_policy to Config."""
    import asyncio
    from types import SimpleNamespace

    from imednet.config import ResultResolutionPolicy

    _setup_airflow(monkeypatch)
    import airflow.sdk.bases.hook as hooks_base

    from apache_airflow_providers_imednet.hooks import ImednetHook

    # Unprefixed extras
    conn_direct = SimpleNamespace(
        login="KEY",
        password="SEC",  # pragma: allowlist secret
        extra_dejson={
            "study_key": "  STUDY-DIRECT  ",
            "result_resolution_policy": "always",
        },
    )
    monkeypatch.setattr(
        hooks_base.BaseHook,
        "get_connection",
        classmethod(lambda cls, cid: conn_direct),
    )
    hook = ImednetHook("imednet_direct")
    assert hook.get_default_study_key() == "STUDY-DIRECT"
    sdk = hook.get_conn()
    try:
        assert sdk.config.result_resolution_policy is ResultResolutionPolicy.ALWAYS
    finally:
        sdk.close()

    # Airflow UI-prefixed extras
    conn_prefixed = SimpleNamespace(
        login="KEY",
        password="SEC",  # pragma: allowlist secret
        extra_dejson={
            "extra__imednet__study_key": "STUDY-PREFIXED",
            "extra__imednet__result_resolution_policy": "never",
        },
    )
    monkeypatch.setattr(
        hooks_base.BaseHook,
        "get_connection",
        classmethod(lambda cls, cid: conn_prefixed),
    )
    hook_prefixed = ImednetHook("imednet_prefixed")
    assert hook_prefixed.get_default_study_key() == "STUDY-PREFIXED"

    async def _check_async_policy() -> None:
        async with await hook_prefixed.get_async_conn() as async_sdk:
            assert async_sdk.config.result_resolution_policy is ResultResolutionPolicy.NEVER

    asyncio.run(_check_async_policy())

    # Blank / missing study_key normalizes to None
    conn_blank = SimpleNamespace(
        login="KEY",
        password="SEC",  # pragma: allowlist secret
        extra_dejson={"study_key": "   "},
    )
    monkeypatch.setattr(
        hooks_base.BaseHook,
        "get_connection",
        classmethod(lambda cls, cid: conn_blank),
    )
    assert ImednetHook("imednet_blank").get_default_study_key() is None


def test_export_operator_jinja_renders_connection_ids(monkeypatch):
    """ImednetExportOperator renders Jinja templates for imednet_conn_id and destination_conn_id."""
    import jinja2

    from apache_airflow_providers_imednet.operators.export import ImednetExportOperator

    op = ImednetExportOperator(
        task_id="render_conn_ids",
        study_key="{{ params.study_key }}",
        destination="snowflake",
        imednet_conn_id="{{ params.imednet_conn_id }}",
        destination_conn_id="{{ params.destination_conn_id }}",
    )
    jinja_env = jinja2.Environment(autoescape=False)
    op.render_template_fields(
        {
            "params": {
                "study_key": "STUDY-42",
                "imednet_conn_id": "imednet_tenant_b",
                "destination_conn_id": "snowflake_tenant_b",
            }
        },
        jinja_env=jinja_env,
    )
    assert op.study_key == "STUDY-42"
    assert op.imednet_conn_id == "imednet_tenant_b"
    assert op.destination_conn_id == "snowflake_tenant_b"
