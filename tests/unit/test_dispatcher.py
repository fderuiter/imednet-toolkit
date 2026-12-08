"""Unit tests for the export dispatcher and registry."""

import dataclasses
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from imednet.integrations.dispatcher import (
    _build_sink_config_for_target,
    async_export,
    export,
    register_async_sink_target,
    register_config_target,
    register_sink_target,
    register_tabular_target,
)
from imednet.integrations.sink_base import AsyncExportSink, ExportSink, SinkConfig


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
