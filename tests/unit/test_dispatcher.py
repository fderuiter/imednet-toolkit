"""Unit tests for the export dispatcher and registry."""

import asyncio
import dataclasses
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, NonCallableMock, patch

import pytest

from imednet.integrations import dispatcher as export_dispatcher
from imednet.integrations.dispatcher import (
    _build_sink_config_for_target,
    _run_tabular_via_async_prefetch,
    async_export,
    export,
    register_async_sink_target,
    register_config_target,
    register_sink_target,
    register_tabular_target,
)
from imednet.integrations.sink_base import AsyncExportSink, ExportSink, SinkConfig


@pytest.fixture(autouse=True)
def _restore_export_registry():
    """Snapshot and restore the global ExportRegistry so tests never leak custom targets."""
    registry = export_dispatcher._registry
    with registry._lock:
        tabular = dict(registry._tabular_targets)
        async_tabular = dict(registry._async_tabular_targets)
        sinks = dict(registry._sink_targets)
        async_sinks = dict(registry._async_sink_targets)
        configs = dict(registry._config_targets)
    try:
        yield
    finally:
        with registry._lock:
            registry._tabular_targets.clear()
            registry._tabular_targets.update(tabular)
            registry._async_tabular_targets.clear()
            registry._async_tabular_targets.update(async_tabular)
            registry._sink_targets.clear()
            registry._sink_targets.update(sinks)
            registry._async_sink_targets.clear()
            registry._async_sink_targets.update(async_sinks)
            registry._config_targets.clear()
            registry._config_targets.update(configs)


class DummySink(ExportSink):
    """A dummy sink for testing routing and lifecycle management."""

    def __init__(self, config=None, **kwargs):
        """Initialize the dummy sink."""
        super().__init__(config)
        self.kwargs = kwargs
        self.written_batches = 0
        self.flushed = False
        self.closed = False

    def write_batch(self, records, *, batch_id):
        """Mock write_batch."""
        self.written_batches += len(records)
        return len(records)

    def flush(self):
        """Mock flush."""
        self.flushed = True

    def close(self):
        """Mock close."""
        self.closed = True


def dummy_tabular(sdk, study_key, **kwargs):
    """A dummy tabular function for testing."""
    return {"tabular": True, "sdk": sdk, "study_key": study_key, "kwargs": kwargs}


def test_export_tabular_routing():
    """Test that export correctly routes to a registered tabular function."""
    register_tabular_target("dummy_tab", dummy_tabular)

    sdk_mock = MagicMock()
    result = export("dummy_tab", sdk_mock, "STUDY1", my_arg="value")

    assert result["tabular"] is True
    assert result["sdk"] is sdk_mock
    assert result["study_key"] == "STUDY1"
    assert result["kwargs"] == {"my_arg": "value"}


@patch("imednet.integrations.dispatcher.iter_batches")
@patch("imednet.integrations.dispatcher.apply_quality_gate")
def test_export_sink_routing(mock_quality_gate, mock_iter_batches):
    """Test that export correctly routes to a registered sink class and handles lifecycle."""
    register_sink_target("dummy_sink", DummySink)

    sdk_mock = MagicMock()
    # Mock records return
    sdk_mock.records.list.return_value = [{"id": 1}, {"id": 2}]
    mock_quality_gate.return_value = [{"id": 1}, {"id": 2}]
    mock_iter_batches.return_value = [[{"id": 1}], [{"id": 2}]]

    total = export("dummy_sink", sdk_mock, "STUDY2", batch_size=10)

    assert total == 2
    mock_quality_gate.assert_called_once()
    mock_iter_batches.assert_called_once()


def test_export_unsupported_target():
    """Test that an unknown target raises a ValueError."""
    sdk_mock = MagicMock()
    with pytest.raises(ValueError, match="Unsupported export target: 'unknown_target'"):
        export("unknown_target", sdk_mock, "STUDY3")


class MockEntryPoint:
    """Mock EntryPoint for testing dynamic discovery."""

    def __init__(self, name, load_func):
        self.name = name
        self.value = f"mock.{name}"
        self.load = load_func


def test_get_sink_dynamic_discovery_success(monkeypatch):
    from imednet.integrations.dispatcher import ExportRegistry

    registry = ExportRegistry()

    class DummyClass:
        pass

    ep = MockEntryPoint("dummy_target", lambda: DummyClass)
    monkeypatch.setattr(
        "imednet.integrations.dispatcher.entry_points",
        lambda *, group: [ep] if group == "imednet.sinks" else [],
    )

    sink = registry.get_sink("dummy_target")
    assert sink is DummyClass
    assert registry._sink_targets["dummy_target"] is DummyClass


def test_get_sink_dynamic_discovery_import_error(monkeypatch):
    from imednet.integrations.dispatcher import ExportRegistry

    registry = ExportRegistry()

    def raise_import():
        raise ImportError("Optional dep missing")

    ep = MockEntryPoint("dummy_target", raise_import)
    monkeypatch.setattr(
        "imednet.integrations.dispatcher.entry_points",
        lambda *, group: [ep] if group == "imednet.sinks" else [],
    )

    sink = registry.get_sink("dummy_target")
    assert sink is None


def test_get_sink_dynamic_discovery_attribute_error(monkeypatch):
    from imednet.integrations.dispatcher import ExportRegistry

    registry = ExportRegistry()

    def raise_attr():
        raise AttributeError("Symbol not found")

    ep = MockEntryPoint("dummy_target", raise_attr)
    monkeypatch.setattr(
        "imednet.integrations.dispatcher.entry_points",
        lambda *, group: [ep] if group == "imednet.sinks" else [],
    )

    sink = registry.get_sink("dummy_target")
    assert sink is None


def test_get_config_class_dynamic_discovery_success(monkeypatch):
    from imednet.integrations.dispatcher import ExportRegistry

    registry = ExportRegistry()

    class DummyConfigClass:
        pass

    ep = MockEntryPoint("dummy_target", lambda: DummyConfigClass)
    monkeypatch.setattr(
        "imednet.integrations.dispatcher.entry_points",
        lambda *, group: [ep] if group == "imednet.sink_configs" else [],
    )

    config = registry.get_config_class("dummy_target")
    assert config is DummyConfigClass
    assert registry._config_targets["dummy_target"] is DummyConfigClass


def test_get_config_class_dynamic_discovery_import_error(monkeypatch):
    from imednet.integrations.dispatcher import ExportRegistry, SinkConfig

    registry = ExportRegistry()

    def raise_import():
        raise ImportError("Optional dep missing")

    ep = MockEntryPoint("dummy_target", raise_import)
    monkeypatch.setattr(
        "imednet.integrations.dispatcher.entry_points",
        lambda *, group: [ep] if group == "imednet.sink_configs" else [],
    )

    config = registry.get_config_class("dummy_target")
    assert config is SinkConfig


def test_get_config_class_dynamic_discovery_attribute_error(monkeypatch):
    from imednet.integrations.dispatcher import ExportRegistry, SinkConfig

    registry = ExportRegistry()

    def raise_attr():
        raise AttributeError("Symbol not found")

    ep = MockEntryPoint("dummy_target", raise_attr)
    monkeypatch.setattr(
        "imednet.integrations.dispatcher.entry_points",
        lambda *, group: [ep] if group == "imednet.sink_configs" else [],
    )

    config = registry.get_config_class("dummy_target")
    assert config is SinkConfig


@patch("imednet.integrations.dispatcher.iter_batches")
@patch("imednet.integrations.dispatcher.apply_quality_gate")
def test_export_sink_routing_with_explicit_config(mock_quality_gate, mock_iter_batches):
    from imednet.integrations.dispatcher import SinkConfig, export, register_sink_target

    register_sink_target("dummy_sink", DummySink)

    sdk_mock = MagicMock()
    sdk_mock.records.list.return_value = [{"id": 1}]
    mock_quality_gate.return_value = [{"id": 1}]
    mock_iter_batches.return_value = [[{"id": 1}]]

    cfg = SinkConfig(study_key="STUDY_CFG")
    total = export("dummy_sink", sdk_mock, "STUDY_CFG", config=cfg)

    assert total == 1


class DummyAsyncSink(AsyncExportSink):
    """A dummy async sink for testing async routing and config validation."""

    def __init__(self, config=None, **kwargs):
        """Initialize the dummy async sink."""
        super().__init__(config)
        self.kwargs = kwargs

    async def write_batch(self, records, *, batch_id):
        """Mock async write_batch."""
        _ = batch_id
        return len(list(records))

    async def flush(self):
        """Mock async flush."""

    async def close(self):
        """Mock async close."""


def test_export_sink_rejects_unknown_kwargs():
    """Test that export raises TypeError for unrecognized sink keyword arguments."""
    register_sink_target("dummy_sink_strict", DummySink)
    sdk_mock = MagicMock()

    with pytest.raises(
        TypeError,
        match=r"dummy_sink_strict.*SinkConfig.*'alpha', 'zebra'",
    ):
        export("dummy_sink_strict", sdk_mock, "STUDY1", zebra=1, alpha=2)


@pytest.mark.asyncio
async def test_async_export_sink_rejects_unknown_kwargs():
    """Test that async_export raises TypeError for unrecognized sink keyword arguments."""
    register_async_sink_target("dummy_async_sink_strict", DummyAsyncSink)
    sdk_mock = MagicMock()

    with pytest.raises(
        TypeError,
        match=r"dummy_async_sink_strict.*SinkConfig.*'bad_opt', 'other_opt'",
    ):
        await async_export(
            "dummy_async_sink_strict",
            sdk_mock,
            "STUDY1",
            other_opt="x",
            bad_opt="y",
        )


def test_export_sink_rejects_extra_kwargs_with_explicit_config():
    """Test that export raises TypeError when extra kwargs are passed with explicit config."""
    register_sink_target("dummy_sink_cfg_strict", DummySink)
    sdk_mock = MagicMock()
    cfg = SinkConfig(study_key="STUDY_CFG")

    with pytest.raises(
        TypeError,
        match=r"dummy_sink_cfg_strict.*'batch_size', 'mask_phi'",
    ):
        export(
            "dummy_sink_cfg_strict", sdk_mock, "STUDY_CFG", config=cfg, mask_phi=False, batch_size=5
        )


@pytest.mark.asyncio
async def test_async_export_sink_rejects_extra_kwargs_with_explicit_config():
    """Test that async_export raises TypeError when extra kwargs are passed with explicit config."""
    register_async_sink_target("dummy_async_sink_cfg_strict", DummyAsyncSink)
    sdk_mock = MagicMock()
    cfg = SinkConfig(study_key="STUDY_CFG")

    with pytest.raises(
        TypeError,
        match=r"dummy_async_sink_cfg_strict.*'batch_size'",
    ):
        await async_export(
            "dummy_async_sink_cfg_strict",
            sdk_mock,
            "STUDY_CFG",
            config=cfg,
            batch_size=5,
        )


@patch("imednet.integrations.dispatcher.iter_batches")
@patch("imednet.integrations.dispatcher.apply_quality_gate")
def test_export_sink_accepts_valid_subclass_options_and_rejects_init_false(
    mock_quality_gate, mock_iter_batches
):
    """Test that registered SinkConfig subclass options are validated strictly."""

    @dataclasses.dataclass
    class CustomSinkConfig(SinkConfig):
        endpoint_url: str = "https://example.invalid"
        derived_tag: str = dataclasses.field(default="internal", init=False)

    captured_configs: list[SinkConfig] = []

    class CapturingSink(DummySink):
        def __init__(self, config=None, **kwargs):
            super().__init__(config=config, **kwargs)
            assert config is not None
            captured_configs.append(config)

    register_sink_target("custom_subclass_sink", CapturingSink)
    register_config_target("custom_subclass_sink", CustomSinkConfig)

    sdk_mock = MagicMock()
    sdk_mock.records.list.return_value = [{"id": 1}]
    mock_quality_gate.return_value = [{"id": 1}]
    mock_iter_batches.return_value = [[{"id": 1}]]

    total = export(
        "custom_subclass_sink",
        sdk_mock,
        "STUDY_SUB",
        batch_size=25,
        endpoint_url="https://sink.example.com",
    )
    assert total == 1
    assert len(captured_configs) == 1
    assert isinstance(captured_configs[0], CustomSinkConfig)
    assert captured_configs[0].batch_size == 25
    assert captured_configs[0].endpoint_url == "https://sink.example.com"

    with pytest.raises(
        TypeError,
        match=r"custom_subclass_sink.*CustomSinkConfig.*'derived_tag'",
    ):
        export("custom_subclass_sink", sdk_mock, "STUDY_SUB", derived_tag="override")

    with pytest.raises(
        TypeError,
        match=r"custom_subclass_sink.*CustomSinkConfig.*'unknown_opt'",
    ):
        export("custom_subclass_sink", sdk_mock, "STUDY_SUB", unknown_opt=True)


def test_build_sink_config_rejects_duplicate_study_key_in_kwargs():
    """Test that passing study_key in kwargs to _build_sink_config_for_target raises TypeError."""
    with pytest.raises(
        TypeError,
        match=r"dummy_direct.*SinkConfig.*'study_key'",
    ):
        _build_sink_config_for_target(
            "dummy_direct",
            "STUDY1",
            None,
            {"study_key": "STUDY2"},
        )


@pytest.mark.asyncio
async def test_async_export_sink_with_explicit_config_succeeds():
    """Test that async_export succeeds when explicit config is passed with no extra kwargs."""
    register_async_sink_target("dummy_async_sink_explicit_ok", DummyAsyncSink)
    sdk_mock = MagicMock()
    sdk_mock.records.list = AsyncMock(return_value=[])
    cfg = SinkConfig(study_key="STUDY_ASYNC_CFG")

    with patch(
        "imednet.integrations.dispatcher.async_run_streaming_export",
        new=AsyncMock(return_value=3),
    ) as mock_run:
        total = await async_export(
            "dummy_async_sink_explicit_ok", sdk_mock, "STUDY_ASYNC_CFG", config=cfg
        )

    assert total == 3
    assert mock_run.await_count == 1
    assert mock_run.await_args is not None
    assert mock_run.await_args.args[3] is cfg


@pytest.mark.asyncio
async def test_async_export_tabular_prefetch_runs_single_form_fetches_concurrently():
    """Single-form sync-only tabular targets gather forms, variables, and records concurrently."""
    started: set[str] = set()
    all_started = asyncio.Event()

    async def _barrier(name: str, payload: list[dict[str, object]]) -> list[dict[str, object]]:
        started.add(name)
        if len(started) == 3:
            all_started.set()
        await asyncio.wait_for(all_started.wait(), timeout=2.0)
        return payload

    class _BarrierEndpoint:
        def __init__(self, name: str, payload: list[dict[str, object]]) -> None:
            self._name = name
            self._payload = payload

        async def list(self, **_kwargs: object) -> list[dict[str, object]]:
            return await _barrier(self._name, self._payload)

    class _ConcurrentSingleFormSDK:
        def __init__(self) -> None:
            self.forms = _BarrierEndpoint("forms", [{"formId": 1, "formKey": "DM"}])
            self.records = _BarrierEndpoint("records", [{"recordId": 101, "formId": 1}])

        async def get_variables(self, study_key: str, **_kwargs: object) -> list[dict[str, object]]:
            _ = study_key
            return await _barrier("variables", [{"variableName": "AGE"}])

    def capture_sync_tabular(sdk, study_key, **_kwargs):
        return {
            "study_key": study_key,
            "forms": sdk.get_forms(study_key),
            "variables": sdk.get_variables(study_key),
            "records": sdk.get_records(study_key),
        }

    register_tabular_target("concurrent_single_tab", capture_sync_tabular)
    result = await async_export("concurrent_single_tab", _ConcurrentSingleFormSDK(), "STUDY_CONC")

    assert started == {"forms", "variables", "records"}
    assert result["study_key"] == "STUDY_CONC"
    assert result["forms"] == [{"formId": 1, "formKey": "DM"}]
    assert result["variables"] == [{"variableName": "AGE"}]
    assert result["records"] == [{"recordId": 101, "formId": 1}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("include_audit_trail", "include_annotations", "expected_endpoints"),
    [
        (
            True,
            True,
            {
                "forms",
                "variables",
                "records",
                "visits",
                "intervals",
                "sites",
                "users",
                "subjects",
                "record_revisions",
                "queries",
            },
        ),
        (
            False,
            False,
            {
                "forms",
                "variables",
                "records",
                "visits",
                "intervals",
                "sites",
                "users",
                "subjects",
            },
        ),
    ],
)
async def test_async_export_odm_fallback_gathers_endpoints_concurrently_and_respects_flags(
    include_audit_trail: bool,
    include_annotations: bool,
    expected_endpoints: set[str],
):
    """ODM async prefetch overlaps all enabled endpoints and skips disabled ODM endpoints."""
    started: set[str] = set()
    all_started = asyncio.Event()

    async def _barrier(name: str) -> list[dict[str, str]]:
        started.add(name)
        if len(started) == len(expected_endpoints):
            all_started.set()
        await asyncio.wait_for(all_started.wait(), timeout=2.0)
        return [{"endpoint": name}]

    class _BarrierEndpoint:
        def __init__(self, name: str) -> None:
            self._name = name

        async def list(self, **_kwargs: object) -> list[dict[str, str]]:
            return await _barrier(self._name)

    class _ConcurrentOdmSDK:
        def __init__(self) -> None:
            self.forms = _BarrierEndpoint("forms")
            self.records = _BarrierEndpoint("records")

        async def get_variables(self, study_key: str, **_kwargs: object) -> list[dict[str, str]]:
            _ = study_key
            return await _barrier("variables")

        async def get_visits(self, study_key: str, **_kwargs: object) -> list[dict[str, str]]:
            _ = study_key
            return await _barrier("visits")

        async def get_intervals(self, study_key: str, **_kwargs: object) -> list[dict[str, str]]:
            _ = study_key
            return await _barrier("intervals")

        async def get_sites(self, study_key: str, **_kwargs: object) -> list[dict[str, str]]:
            _ = study_key
            return await _barrier("sites")

        async def get_users(self, study_key: str, **_kwargs: object) -> list[dict[str, str]]:
            _ = study_key
            return await _barrier("users")

        async def get_subjects(self, study_key: str, **_kwargs: object) -> list[dict[str, str]]:
            _ = study_key
            return await _barrier("subjects")

        async def get_record_revisions(
            self, study_key: str, **_kwargs: object
        ) -> list[dict[str, str]]:
            _ = study_key
            return await _barrier("record_revisions")

        async def get_queries(self, study_key: str, **_kwargs: object) -> list[dict[str, str]]:
            _ = study_key
            return await _barrier("queries")

    def export_to_odm(sdk, study_key, **_kwargs):
        return {
            "forms": sdk.get_forms(study_key),
            "variables": sdk.get_variables(study_key),
            "records": sdk.get_records(study_key),
            "visits": sdk.get_visits(study_key),
            "intervals": sdk.get_intervals(study_key),
            "sites": sdk.get_sites(study_key),
            "users": sdk.get_users(study_key),
            "subjects": sdk.get_subjects(study_key),
            "record_revisions": sdk.get_record_revisions(study_key),
            "queries": sdk.get_queries(study_key),
        }

    target_name = f"odm_fallback_test_{include_audit_trail}_{include_annotations}"
    register_tabular_target(target_name, export_to_odm)
    result = await async_export(
        target_name,
        _ConcurrentOdmSDK(),
        "STUDY_ODM",
        include_audit_trail=include_audit_trail,
        include_annotations=include_annotations,
    )

    assert started == expected_endpoints
    for ep in expected_endpoints:
        assert result[ep] == [{"endpoint": ep}]
    if not include_audit_trail:
        assert result["record_revisions"] == []
    if not include_annotations:
        assert result["queries"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("target", "prefix"),
    [
        ("sql_by_form", "sql"),
        ("duckdb_by_form", "duckdb"),
        ("hive_parquet", "hive_parquet"),
    ],
)
async def test_async_tabular_prefetch_multi_form_preserves_forms_before_records_order(
    target: str,
    prefix: str,
):
    """Multi-form targets await forms before streaming records while overlapping variables."""
    events: list[str] = []
    forms_and_vars_started: set[str] = set()
    overlap_ready = asyncio.Event()
    recorded_record_kwargs: list[dict[str, object]] = []

    wm_dm = datetime(2026, 2, 1, 12, 0, 0, tzinfo=UTC)
    wm_ae = datetime(2026, 1, 15, 8, 30, 0, tzinfo=UTC)

    class _Provider:
        def get_last_timestamp(self, study_key: str, stream_name: str) -> datetime | None:
            _ = study_key
            return {
                f"{prefix}_DM": wm_dm,
                f"{prefix}_AE": wm_ae,
            }.get(stream_name)

    class _FormsEndpoint:
        async def list(self, **_kwargs: object) -> list[dict[str, object]]:
            events.append("forms:start")
            forms_and_vars_started.add("forms")
            if len(forms_and_vars_started) == 2:
                overlap_ready.set()
            await asyncio.wait_for(overlap_ready.wait(), timeout=2.0)
            events.append("forms:end")
            return [
                {"formId": 1, "formKey": "DM"},
                {"formId": 2, "formKey": "AE"},
            ]

    class _RecordsEndpoint:
        async def list(self, **kwargs: object) -> list[dict[str, object]]:
            events.append("records:start")
            recorded_record_kwargs.append(dict(kwargs))
            events.append("records:end")
            return [{"recordId": 7, "formId": 2}]

    class _MultiFormSDK:
        def __init__(self) -> None:
            self.forms = _FormsEndpoint()
            self.records = _RecordsEndpoint()

        async def get_variables(self, study_key: str, **_kwargs: object) -> list[dict[str, str]]:
            _ = study_key
            events.append("variables:start")
            forms_and_vars_started.add("variables")
            if len(forms_and_vars_started) == 2:
                overlap_ready.set()
            await asyncio.wait_for(overlap_ready.wait(), timeout=2.0)
            events.append("variables:end")
            return [{"variableName": "AETERM"}]

    def dummy_multi_form(sdk, study_key, **_kwargs):
        return {
            "forms": sdk.get_forms(study_key),
            "variables": sdk.get_variables(study_key),
            "records": sdk.get_records(study_key),
        }

    result = await _run_tabular_via_async_prefetch(
        dummy_multi_form,
        _MultiFormSDK(),
        "STUDY_MULTI",
        config=None,
        kwargs={"incremental": True, "state_provider": _Provider()},
        target=target,
    )

    assert forms_and_vars_started == {"forms", "variables"}
    assert events.index("forms:end") < events.index("records:start")
    assert len(recorded_record_kwargs) == 1
    assert recorded_record_kwargs[0]["dateModified"] == (">=", "2026-01-15T08:30:00Z")
    assert len(result["forms"]) == 2
    assert result["variables"] == [{"variableName": "AETERM"}]
    assert result["records"] == [{"recordId": 7, "formId": 2}]


@pytest.mark.asyncio
async def test_async_tabular_prefetch_suppresses_best_effort_errors_and_propagates_records_errors():
    """Best-effort metadata errors and NonCallableMock returns are suppressed; records errors propagate."""

    class _FailingMetadataSDK:
        class _FailingEndpoint:
            async def list(self, **_kwargs: object) -> list[object]:
                raise RuntimeError("metadata unavailable")

        class _RecordsEndpoint:
            async def list(self, **_kwargs: object) -> list[dict[str, int]]:
                return [{"recordId": 42}]

        def __init__(self) -> None:
            self.forms = self._FailingEndpoint()
            self.records = self._RecordsEndpoint()

        async def get_variables(self, study_key: str, **_kwargs: object) -> object:
            _ = study_key
            return NonCallableMock()

        async def get_visits(self, study_key: str, **_kwargs: object) -> list[object]:
            _ = study_key
            raise RuntimeError("visits failed")

        async def get_intervals(self, study_key: str, **_kwargs: object) -> object:
            _ = study_key
            return NonCallableMock()

        async def get_sites(self, study_key: str, **_kwargs: object) -> list[object]:
            _ = study_key
            raise RuntimeError("sites failed")

        async def get_users(self, study_key: str, **_kwargs: object) -> list[object]:
            _ = study_key
            raise RuntimeError("users failed")

        async def get_subjects(self, study_key: str, **_kwargs: object) -> list[object]:
            _ = study_key
            raise RuntimeError("subjects failed")

        async def get_record_revisions(self, study_key: str, **_kwargs: object) -> list[object]:
            _ = study_key
            raise RuntimeError("revisions failed")

        async def get_queries(self, study_key: str, **_kwargs: object) -> list[object]:
            _ = study_key
            raise RuntimeError("queries failed")

    def export_to_odm(sdk, study_key, **_kwargs):
        return {
            "forms": sdk.get_forms(study_key),
            "variables": sdk.get_variables(study_key),
            "records": sdk.get_records(study_key),
            "visits": sdk.get_visits(study_key),
            "intervals": sdk.get_intervals(study_key),
            "sites": sdk.get_sites(study_key),
            "users": sdk.get_users(study_key),
            "subjects": sdk.get_subjects(study_key),
            "record_revisions": sdk.get_record_revisions(study_key),
            "queries": sdk.get_queries(study_key),
        }

    result = await _run_tabular_via_async_prefetch(
        export_to_odm,
        _FailingMetadataSDK(),
        "STUDY_ERR",
        config=None,
        kwargs={},
        target="odm",
    )

    assert result["records"] == [{"recordId": 42}]
    for key in (
        "forms",
        "variables",
        "visits",
        "intervals",
        "sites",
        "users",
        "subjects",
        "record_revisions",
        "queries",
    ):
        assert result[key] == []

    class _FailingRecordsSDK:
        class _FormsEndpoint:
            async def list(self, **_kwargs: object) -> list[object]:
                return []

        class _RecordsEndpoint:
            async def list(self, **_kwargs: object) -> list[object]:
                raise RuntimeError("records stream failed")

        def __init__(self) -> None:
            self.forms = self._FormsEndpoint()
            self.records = self._RecordsEndpoint()

        async def get_variables(self, study_key: str, **_kwargs: object) -> list[object]:
            _ = study_key
            return []

    with pytest.raises(RuntimeError, match="records stream failed"):
        await _run_tabular_via_async_prefetch(
            dummy_tabular,
            _FailingRecordsSDK(),
            "STUDY_ERR",
            config=None,
            kwargs={},
            target="csv",
        )
