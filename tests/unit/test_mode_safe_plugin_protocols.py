"""Unit tests for mode-safe plugin protocols, bound sink helpers, and PEP 561 markers."""

from __future__ import annotations

import tomllib
import warnings
from importlib.metadata import EntryPoint
from importlib.metadata import entry_points as real_entry_points
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

import imednet
import imednet_workflows
from imednet import (
    AsyncImednetSDK,
    AsyncSinksNamespaceProtocol,
    AsyncWorkflowsNamespaceProtocol,
    ImednetSDK,
    SinksNamespaceProtocol,
    SyncWorkflowsNamespaceProtocol,
)
from imednet.auth.api_key import ApiKeyAuth
from imednet.core.client import Client
from imednet.models.jobs import Job
from imednet.plugins import PluginProtocol, SinksPluginProtocol
from imednet.simulation import reset_default_simulation_state
from imednet.spi.validation import DataDictionary
from imednet.utils.batch_coordinator import BatchCoordinator
from imednet_sinks.document import AsyncMongoDbExportSink, MongoDbExportSink, MongoDbSinkConfig
from imednet_sinks.graph import AsyncNeo4jExportSink, Neo4jExportSink, Neo4jSinkConfig
from imednet_sinks.plugin import AsyncSinksNamespace, SinksNamespace, create_sinks
from imednet_sinks.warehouse import (
    AsyncSnowflakeExportSink,
    SnowflakeExportSink,
    SnowflakeSinkConfig,
)
from imednet_workflows import (
    AsyncDataExtractionWorkflow,
    AsyncDuckDBIngestionWorkflow,
    AsyncQueryManagementWorkflow,
    AsyncRecordMapper,
    AsyncRecordUpdateWorkflow,
    AsyncRegisterSubjectsWorkflow,
    AsyncStudySchemaInspector,
    AsyncSubjectDataWorkflow,
    AsyncUATWorkflow,
    AsyncWorkflows,
    DataExtractionWorkflow,
    RecordUpdateWorkflow,
    RegisterSubjectsWorkflow,
    StudySchemaInspector,
    UATWorkflow,
    Workflows,
)

ALL_WORKFLOWS = (
    "data_extraction",
    "duckdb_centralizer",
    "query_management",
    "record_mapper",
    "record_update",
    "register_subjects",
    "subject_data",
    "uat",
    "uat_inspector",
)


@pytest.fixture(autouse=True)
def _reset_sim_state() -> Any:
    reset_default_simulation_state()
    yield
    reset_default_simulation_state()


def test_sync_sdk_workflows_and_sinks_satisfy_protocols() -> None:
    sdk = ImednetSDK(simulation_mode=True)
    try:
        assert isinstance(sdk.workflows, SyncWorkflowsNamespaceProtocol)
        assert not isinstance(sdk.workflows, AsyncWorkflowsNamespaceProtocol)
        for wf_name in ALL_WORKFLOWS:
            wf = getattr(sdk.workflows, wf_name)
            assert wf is getattr(sdk.workflows, wf_name)

        ns = Workflows(sdk)
        assert isinstance(ns, SyncWorkflowsNamespaceProtocol)
        assert isinstance(Workflows, PluginProtocol)
        assert isinstance(create_sinks, SinksPluginProtocol)
        assert sdk.sinks is not None
        assert isinstance(sdk.sinks, SinksNamespaceProtocol)
    finally:
        sdk.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("workflow_name", ALL_WORKFLOWS)
async def test_async_sdk_rejects_sync_only_fallback_workflows_before_instantiation(
    workflow_name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_sync_eps = [
        ep for ep in real_entry_points(group="imednet.workflows") if ep.name == workflow_name
    ]
    assert len(real_sync_eps) == 1
    real_cls = real_sync_eps[0].load()
    instantiated = False
    orig_init = real_cls.__init__

    def _guarded_init(self: Any, *args: Any, **kwargs: Any) -> None:
        nonlocal instantiated
        instantiated = True
        orig_init(self, *args, **kwargs)

    monkeypatch.setattr(real_cls, "__init__", _guarded_init)

    def _patched_eps(*, group: str, name: str | None = None) -> Any:
        if group == "imednet.async_workflows":
            return []
        return (
            real_entry_points(group=group, name=name)
            if name is not None
            else real_entry_points(group=group)
        )

    monkeypatch.setattr("imednet.sdk.entry_points", _patched_eps)

    async with AsyncImednetSDK(simulation_mode=True) as async_sdk:
        with pytest.raises(
            TypeError, match=rf"Workflow '{workflow_name}' is synchronous-only"
        ) as exc_info:
            getattr(async_sdk.workflows, workflow_name)
        assert not instantiated
        err_msg = str(exc_info.value)
        assert "imednet.async_workflows" in err_msg
        assert "'record_update', 'register_subjects', or 'uat_inspector'" not in err_msg


@pytest.mark.asyncio
async def test_async_sdk_loads_all_nine_symmetric_async_workflows_and_caches_them() -> None:
    expected_types = {
        "data_extraction": AsyncDataExtractionWorkflow,
        "duckdb_centralizer": AsyncDuckDBIngestionWorkflow,
        "query_management": AsyncQueryManagementWorkflow,
        "record_mapper": AsyncRecordMapper,
        "record_update": AsyncRecordUpdateWorkflow,
        "register_subjects": AsyncRegisterSubjectsWorkflow,
        "subject_data": AsyncSubjectDataWorkflow,
        "uat": AsyncUATWorkflow,
        "uat_inspector": AsyncStudySchemaInspector,
    }
    async with AsyncImednetSDK(simulation_mode=True) as async_sdk:
        assert isinstance(async_sdk.workflows, AsyncWorkflowsNamespaceProtocol)
        assert not isinstance(async_sdk.workflows, SyncWorkflowsNamespaceProtocol)
        async_ns = AsyncWorkflows(async_sdk)
        assert isinstance(async_ns, AsyncWorkflowsNamespaceProtocol)
        for wf_name, expected_cls in expected_types.items():
            first = getattr(async_sdk.workflows, wf_name)
            second = getattr(async_sdk.workflows, wf_name)
            assert first is second
            assert isinstance(first, expected_cls)


@pytest.mark.asyncio
async def test_async_sdk_custom_workflow_requires_supports_async_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instantiated_sync_cls = False
    instantiated_async_method_cls = False
    called_sync_fn = False

    class _CustomSyncWorkflow:
        def __init__(self, _sdk: object) -> None:
            nonlocal instantiated_sync_cls
            instantiated_sync_cls = True

    class _CustomUnmarkedWithAsyncMethod:
        def __init__(self, _sdk: object) -> None:
            nonlocal instantiated_async_method_cls
            instantiated_async_method_cls = True

        async def async_execute(self) -> None:
            return None

    def _sync_factory(_sdk: object) -> object:
        nonlocal called_sync_fn
        called_sync_fn = True
        return object()

    class _AsyncCustomWorkflow:
        supports_async = True

        def __init__(self, sdk: object) -> None:
            self.sdk = sdk

    def _async_factory(sdk: object) -> dict[str, object]:
        return {"sdk": sdk}

    _async_factory.supports_async = True  # type: ignore[attr-defined]

    def _fake_eps(*, group: str, name: str | None = None) -> Any:
        if group != "imednet.workflows":
            return (
                real_entry_points(group=group, name=name)
                if name is not None
                else real_entry_points(group=group)
            )
        ep_sync_cls = MagicMock(spec=EntryPoint)
        ep_sync_cls.name = "custom_sync_cls"
        ep_sync_cls.load.return_value = _CustomSyncWorkflow
        ep_unmarked_async = MagicMock(spec=EntryPoint)
        ep_unmarked_async.name = "custom_unmarked_async"
        ep_unmarked_async.load.return_value = _CustomUnmarkedWithAsyncMethod
        ep_sync_fn = MagicMock(spec=EntryPoint)
        ep_sync_fn.name = "custom_sync_fn"
        ep_sync_fn.load.return_value = _sync_factory
        ep_async = MagicMock(spec=EntryPoint)
        ep_async.name = "custom_async"
        ep_async.load.return_value = _AsyncCustomWorkflow
        ep_async_fn = MagicMock(spec=EntryPoint)
        ep_async_fn.name = "custom_async_fn"
        ep_async_fn.load.return_value = _async_factory
        all_eps = [ep_sync_cls, ep_unmarked_async, ep_sync_fn, ep_async, ep_async_fn]
        return [ep for ep in all_eps if name is None or ep.name == name]

    monkeypatch.setattr("imednet.sdk.entry_points", _fake_eps)

    async with AsyncImednetSDK(simulation_mode=True) as async_sdk:
        with pytest.raises(TypeError, match="custom_sync_cls"):
            _ = async_sdk.workflows.custom_sync_cls
        assert not instantiated_sync_cls

        with pytest.raises(TypeError, match="custom_unmarked_async"):
            _ = async_sdk.workflows.custom_unmarked_async
        assert not instantiated_async_method_cls

        with pytest.raises(TypeError, match="custom_sync_fn"):
            _ = async_sdk.workflows.custom_sync_fn
        assert not called_sync_fn

        loaded = async_sdk.workflows.custom_async
        assert isinstance(loaded, _AsyncCustomWorkflow)
        assert loaded.sdk is async_sdk

        loaded_fn = async_sdk.workflows.custom_async_fn
        assert loaded_fn == {"sdk": async_sdk}


def test_sync_register_subjects_protocol_reports_mypy_deprecated_diagnostics(
    tmp_path: Path,
) -> None:
    from mypy import api as mypy_api

    from imednet.plugins import (
        AsyncRegisterSubjectsWorkflowProtocol,
        RegisterSubjectsWorkflowProtocol,
        SyncRegisterSubjectsWorkflowProtocol,
    )

    assert RegisterSubjectsWorkflowProtocol is SyncRegisterSubjectsWorkflowProtocol
    assert getattr(
        SyncRegisterSubjectsWorkflowProtocol.async_register_subjects, "__deprecated__", ""
    )
    assert getattr(
        SyncRegisterSubjectsWorkflowProtocol.async_register_subjects_batch, "__deprecated__", ""
    )
    assert getattr(
        AsyncRegisterSubjectsWorkflowProtocol.async_register_subjects, "__deprecated__", ""
    )
    assert getattr(
        AsyncRegisterSubjectsWorkflowProtocol.async_register_subjects_batch, "__deprecated__", ""
    )

    probe = tmp_path / "deprecated_probe.py"
    probe.write_text(
        "from imednet import AsyncImednetSDK, ImednetSDK\n\n"
        "async def check(sync_sdk: ImednetSDK, async_sdk: AsyncImednetSDK) -> None:\n"
        "    await sync_sdk.workflows.register_subjects.async_register_subjects('S', [])\n"
        "    await sync_sdk.workflows.register_subjects.async_register_subjects_batch('S', [])\n"
        "    await async_sdk.workflows.register_subjects.async_register_subjects('S', [])\n"
        "    await async_sdk.workflows.register_subjects.async_register_subjects_batch('S', [])\n",
        encoding="utf-8",
    )
    repo_root = Path(__file__).resolve().parents[2]
    stdout, stderr, exit_code = mypy_api.run(
        [
            "--config-file",
            str(repo_root / "pyproject.toml"),
            "--enable-error-code",
            "deprecated",
            str(probe),
        ]
    )
    assert exit_code != 0, (
        f"Expected mypy [deprecated] errors, got stdout={stdout!r} stderr={stderr!r}"
    )
    assert "SyncRegisterSubjectsWorkflowProtocol.async_register_subjects is deprecated" in stdout
    assert (
        "SyncRegisterSubjectsWorkflowProtocol.async_register_subjects_batch is deprecated" in stdout
    )
    assert "AsyncRegisterSubjectsWorkflowProtocol.async_register_subjects is deprecated" in stdout
    assert (
        "AsyncRegisterSubjectsWorkflowProtocol.async_register_subjects_batch is deprecated"
        in stdout
    )


@pytest.mark.asyncio
async def test_register_subjects_sync_class_raises_type_error_and_async_workflow_has_symmetric_coroutines() -> (
    None
):
    async with AsyncImednetSDK(simulation_mode=True) as async_sdk:
        sync_wf = RegisterSubjectsWorkflow(async_sdk)  # type: ignore[arg-type]
        with pytest.raises(
            TypeError, match=r"sdk\.workflows\.register_subjects\.register_subjects_batch"
        ):
            sync_wf.register_subjects_batch(
                "STUDY", [{"formKey": "F_DM", "siteName": "SITE", "data": {}}]
            )
        with pytest.raises(
            TypeError, match=r"sdk\.workflows\.register_subjects\.register_subjects"
        ):
            sync_wf.register_subjects(
                "STUDY", [{"formKey": "F_DM", "siteName": "SITE", "data": {}}]
            )

        with warnings.catch_warnings(record=True) as reg_warns:
            warnings.simplefilter("always", DeprecationWarning)
            sync_legacy_job = await sync_wf.async_register_subjects(
                "STUDY",
                [{"formKey": "F_DM", "siteName": "SITE", "subjectKey": "SUBJ-NEW-0", "data": {}}],
                wait_for_completion=True,
                poll_interval=1,
            )
        assert isinstance(sync_legacy_job, Job)
        assert len([w for w in reg_warns if issubclass(w.category, DeprecationWarning)]) == 1

        wf = async_sdk.workflows.register_subjects
        summary = await wf.register_subjects_batch(
            "STUDY",
            [{"formKey": "F_DM", "siteName": "SITE", "subjectKey": "SUBJ-NEW", "data": {}}],
            wait_for_completion=True,
            poll_interval=1,
        )
        assert summary.all_successful is True

        job = await wf.register_subjects(
            "STUDY",
            [{"formKey": "F_DM", "siteName": "SITE", "subjectKey": "SUBJ-NEW-2", "data": {}}],
            wait_for_completion=True,
            poll_interval=1,
        )
        assert isinstance(job, Job)

        with pytest.deprecated_call():
            legacy_job = await wf.async_register_subjects(
                "STUDY",
                [{"formKey": "F_DM", "siteName": "SITE", "subjectKey": "SUBJ-NEW-3", "data": {}}],
                wait_for_completion=True,
                poll_interval=1,
            )
        assert isinstance(legacy_job, Job)


@pytest.mark.asyncio
async def test_record_update_sync_class_raises_type_error_without_runtime_warning() -> None:
    async with AsyncImednetSDK(simulation_mode=True) as async_sdk:
        sync_wf = RecordUpdateWorkflow(async_sdk)
        with warnings.catch_warnings():
            warnings.simplefilter("error", RuntimeWarning)
            with pytest.raises(TypeError, match="_async_validate_form_key"):
                sync_wf._validate_form_key(
                    "STUDY", [{"formKey": "F_VS", "data": {"V_WEIGHT": 70.0}}]
                )
            with pytest.raises(
                TypeError, match=r"sdk\.workflows\.record_update\.create_or_update_records_batch"
            ):
                sync_wf.create_or_update_records_batch(
                    "STUDY", [{"formKey": "F_VS", "data": {"V_WEIGHT": 70.0}}]
                )
            with pytest.raises(
                TypeError, match=r"sdk\.workflows\.record_update\.create_or_update_records"
            ):
                sync_wf.create_or_update_records(
                    "STUDY", [{"formKey": "F_VS", "data": {"V_WEIGHT": 70.0}}]
                )
            with pytest.raises(TypeError, match=r"sdk\.workflows\.record_update\.register_subject"):
                sync_wf.register_subject("STUDY", "F_DM", "SITE", {"V_AGE": 30})
            with pytest.raises(
                TypeError, match=r"sdk\.workflows\.record_update\.update_scheduled_record"
            ):
                sync_wf.update_scheduled_record(
                    "STUDY", "F_VS", "SUBJ-001", "Baseline", {"V_WEIGHT": 70}
                )
            with pytest.raises(
                TypeError, match=r"sdk\.workflows\.record_update\.create_new_record"
            ):
                sync_wf.create_new_record("STUDY", "F_VS", "SUBJ-001", {"V_WEIGHT": 70})
            with pytest.raises(TypeError, match=r"sdk\.workflows\.record_update\.update_record"):
                sync_wf.update_record("STUDY", {"V_WEIGHT": 70}, record_id=601)


@pytest.mark.asyncio
async def test_record_update_async_single_record_helpers_execute_and_poll() -> None:
    async with AsyncImednetSDK(simulation_mode=True) as async_sdk:
        wf = async_sdk.workflows.record_update

        reg_job = await wf.register_subject(
            study_key="STUDY",
            form_identifier="F_DM",
            site_identifier="SITE",
            data={"V_AGE": 42, "V_GENDER": "F"},
            wait_for_completion=True,
            poll_interval=1,
        )
        assert isinstance(reg_job, Job)
        assert reg_job.batch_id

        sched_job = await wf.update_scheduled_record(
            study_key="STUDY",
            form_identifier="F_VS",
            subject_identifier="SUBJ-001",
            interval_identifier="Baseline",
            data={"V_WEIGHT": 71.2},
            wait_for_completion=True,
            poll_interval=1,
        )
        assert isinstance(sched_job, Job)
        assert sched_job.batch_id

        unsched_job = await wf.create_new_record(
            study_key="STUDY",
            form_identifier="F_VS",
            subject_identifier="SUBJ-001",
            data={"V_WEIGHT": 72.4},
            wait_for_completion=True,
            poll_interval=1,
        )
        assert isinstance(unsched_job, Job)
        assert unsched_job.batch_id


@pytest.mark.asyncio
async def test_record_update_single_record_helpers_forward_explicit_schema() -> None:
    dd = DataDictionary(forms=[])

    sdk = ImednetSDK(simulation_mode=True)
    try:
        wf_sync = sdk.workflows.record_update
        spy_sync = MagicMock(return_value=Job(batch_id="B-SYNC", state="COMPLETED"))
        wf_sync.create_or_update_records = spy_sync  # type: ignore[method-assign]
        wf_sync.register_subject("STUDY", "F_DM", "SITE", {"V_AGE": 30}, schema=dd)
        assert spy_sync.call_args.kwargs["schema"] is dd
    finally:
        sdk.close()

    async with AsyncImednetSDK(simulation_mode=True) as async_sdk:
        wf_async = async_sdk.workflows.record_update
        captured: dict[str, Any] = {}

        async def _fake_async_submit(**kwargs: Any) -> Job:
            captured.update(kwargs)
            return Job(batch_id="B-ASYNC", state="COMPLETED")

        wf_async.create_or_update_records = _fake_async_submit  # type: ignore[method-assign]
        res = await wf_async.create_new_record(
            "STUDY", "F_VS", "SUBJ-001", {"V_WEIGHT": 75.0}, schema=dd
        )
        assert res.batch_id == "B-ASYNC"
        assert captured["schema"] is dd


@pytest.mark.parametrize(
    "submit_kwargs",
    [
        {},
        {"collect_errors": True},
        {"dry_run": True},
        {"skip_validation": True},
    ],
)
def test_batch_coordinator_rejects_async_validate_batch_fn_across_all_branches(
    submit_kwargs: dict[str, Any],
) -> None:
    async def _async_validate(_study_key: str, _records: list[dict[str, Any]]) -> None:
        return None

    def _wrapped_coro_factory(study_key: str, records: list[dict[str, Any]]) -> Any:
        return _async_validate(study_key, records)

    coordinator = BatchCoordinator(chunk_size=10)
    records = [{"formKey": "F_VS", "data": {"V_WEIGHT": 70.0}}]
    submit_chunk = MagicMock(return_value=Job(batch_id="B1", state="COMPLETED"))

    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        with pytest.raises(TypeError, match="AsyncBatchCoordinator"):
            coordinator.submit(
                "STUDY",
                records,
                submit_chunk,
                validate_batch_fn=_async_validate,  # type: ignore[arg-type]
                **submit_kwargs,
            )
        if not submit_kwargs.get("skip_validation"):
            with pytest.raises(TypeError, match="AsyncBatchCoordinator"):
                coordinator.submit(
                    "STUDY",
                    records,
                    submit_chunk,
                    validate_batch_fn=_wrapped_coro_factory,
                    **submit_kwargs,
                )
    submit_chunk.assert_not_called()


@pytest.mark.asyncio
async def test_study_schema_inspector_inspect_rejects_async_sdk_even_when_cache_warm() -> None:
    async with AsyncImednetSDK(simulation_mode=True) as async_sdk:
        inspector = async_sdk.workflows.uat_inspector
        snap = await inspector.inspect("STUDY")
        assert snap.study_key == "STUDY"
        with pytest.deprecated_call():
            legacy_snap = await inspector.async_inspect("STUDY")
        assert legacy_snap is snap

        sync_inspector = StudySchemaInspector(async_sdk)
        with pytest.deprecated_call():
            warm_snap = await sync_inspector.async_inspect("STUDY")
        assert warm_snap.study_key == "STUDY"
        with pytest.raises(TypeError, match="uat_inspector.inspect"):
            sync_inspector.inspect("STUDY")

    async_mock = MagicMock(spec=["async_get_forms"])
    with pytest.raises(TypeError, match="uat_inspector.inspect"):
        StudySchemaInspector(async_mock).inspect("STUDY")


def test_sinks_namespace_bound_exports_deprecation_shims_and_invalid_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sdk = ImednetSDK(simulation_mode=True)
    other_sdk = ImednetSDK(simulation_mode=True)
    try:
        sinks = SinksNamespace(sdk)
        assert sinks.MongoDbSinkConfig is MongoDbSinkConfig
        assert sinks.MongoDbExportSink is MongoDbExportSink
        assert sinks.Neo4jSinkConfig is Neo4jSinkConfig
        assert sinks.Neo4jExportSink is Neo4jExportSink
        assert sinks.SnowflakeSinkConfig is SnowflakeSinkConfig
        assert sinks.SnowflakeExportSink is SnowflakeExportSink

        mongo_spy = MagicMock(return_value=3)
        neo_spy = MagicMock(return_value=4)
        sf_spy = MagicMock(return_value=5)
        monkeypatch.setattr("imednet_sinks.document.export_to_mongodb", mongo_spy)
        monkeypatch.setattr("imednet_sinks.graph.export_to_neo4j", neo_spy)
        monkeypatch.setattr("imednet_sinks.warehouse.export_to_snowflake", sf_spy)

        mongo_cfg = MongoDbSinkConfig(
            study_key="STUDY",
            uri="mongodb://localhost:27017",
            database="db",
            collection="records",
        )
        neo_cfg = Neo4jSinkConfig(
            study_key="STUDY",
            uri="bolt://localhost:7687",
            auth=("neo4j", "pass"),
        )
        sf_cfg = SnowflakeSinkConfig(
            study_key="STUDY",
            account="acct",
            user="u",
            password="p",
            database="DB",
            schema="PUBLIC",
            warehouse="WH",
            stage="STG",
            table="TBL",
        )

        with warnings.catch_warnings(record=True) as caught_clean:
            warnings.simplefilter("always")
            assert sinks.export_to_mongodb("STUDY", config=mongo_cfg) == 3
            assert sinks.export_to_mongodb(study_key="STUDY", config=mongo_cfg) == 3
            assert (
                sinks.export_to_mongodb("STUDY", "mongodb://localhost:27017", "db", "records") == 3
            )
            assert sinks.export_to_neo4j("STUDY", config=neo_cfg) == 4
            assert sinks.export_to_snowflake("STUDY", config=sf_cfg) == 5
        assert not [w for w in caught_clean if issubclass(w.category, DeprecationWarning)]

        assert mongo_spy.call_args_list[0].args == (sdk, "STUDY")
        assert neo_spy.call_args.args == (sdk, "STUDY")
        assert sf_spy.call_args.args == (sdk, "STUDY")

        with pytest.deprecated_call(match="Passing 'sdk' to sdk.sinks.export_to_mongodb") as rec:
            assert sinks.export_to_mongodb(other_sdk, "STUDY", config=mongo_cfg) == 3
        assert Path(rec[0].filename).resolve() == Path(__file__).resolve()
        assert mongo_spy.call_args.args == (other_sdk, "STUDY")

        with pytest.deprecated_call(match="Passing 'sdk' to sdk.sinks.export_to_neo4j"):
            assert sinks.export_to_neo4j(sdk=other_sdk, study_key="STUDY", config=neo_cfg) == 4
        assert neo_spy.call_args.args == (other_sdk,)
        assert neo_spy.call_args.kwargs["study_key"] == "STUDY"

        with pytest.deprecated_call(match="Passing 'sdk' to sdk.sinks.export_to_snowflake"):
            assert sinks.export_to_snowflake(other_sdk, "STUDY", config=sf_cfg) == 5
        assert sf_spy.call_args.args == (other_sdk, "STUDY")

        with pytest.raises(TypeError, match="missing 1 required positional argument"):
            sinks.export_to_mongodb()  # type: ignore[call-overload]
        with pytest.raises(TypeError, match="'study_key' must be a str"):
            sinks.export_to_mongodb(123)  # type: ignore[call-overload]
        with pytest.deprecated_call():
            with pytest.raises(TypeError, match="'study_key' must be a str"):
                sinks.export_to_mongodb(other_sdk, 123)  # type: ignore[call-overload]
        with pytest.raises(TypeError, match="'study_key' must be a str"):
            sinks.export_to_mongodb(study_key=123)  # type: ignore[call-overload]
        with pytest.raises(TypeError):
            sinks.export_to_mongodb("STUDY", study_key="STUDY", config=mongo_cfg)  # type: ignore[call-overload]
    finally:
        sdk.close()
        other_sdk.close()


@pytest.mark.asyncio
async def test_async_sdk_sinks_bind_native_async_exports_and_expose_classes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    async with AsyncImednetSDK(simulation_mode=True) as async_sdk:
        assert async_sdk.sinks is not None
        assert isinstance(async_sdk.sinks, AsyncSinksNamespace)
        assert isinstance(async_sdk.sinks, AsyncSinksNamespaceProtocol)
        assert async_sdk.sinks.MongoDbSinkConfig is MongoDbSinkConfig
        assert async_sdk.sinks.MongoDbExportSink is MongoDbExportSink
        assert async_sdk.sinks.AsyncMongoDbExportSink is AsyncMongoDbExportSink
        assert async_sdk.sinks.Neo4jSinkConfig is Neo4jSinkConfig
        assert async_sdk.sinks.Neo4jExportSink is Neo4jExportSink
        assert async_sdk.sinks.AsyncNeo4jExportSink is AsyncNeo4jExportSink
        assert async_sdk.sinks.SnowflakeSinkConfig is SnowflakeSinkConfig
        assert async_sdk.sinks.SnowflakeExportSink is SnowflakeExportSink
        assert async_sdk.sinks.AsyncSnowflakeExportSink is AsyncSnowflakeExportSink

        mongo_spy = AsyncMock(return_value=7)
        neo_spy = AsyncMock(return_value=8)
        sf_spy = AsyncMock(return_value=9)
        monkeypatch.setattr("imednet_sinks.document.async_export_to_mongodb", mongo_spy)
        monkeypatch.setattr("imednet_sinks.graph.async_export_to_neo4j", neo_spy)
        monkeypatch.setattr("imednet_sinks.warehouse.async_export_to_snowflake", sf_spy)

        sf_cfg = async_sdk.sinks.SnowflakeSinkConfig(
            study_key="STUDY",
            account="acct",
            user="u",
            password="p",
            database="DB",
            schema="PUBLIC",
            warehouse="WH",
            stage="STG",
            table="TBL",
        )
        assert (
            await async_sdk.sinks.export_to_mongodb("STUDY", "mongodb://localhost", "db", "c") == 7
        )
        assert await async_sdk.sinks.export_to_neo4j("STUDY", "bolt://localhost:7687") == 8
        assert await async_sdk.sinks.export_to_snowflake("STUDY", config=sf_cfg) == 9
        assert mongo_spy.await_args.args[:2] == (async_sdk, "STUDY")
        assert neo_spy.await_args.args[:2] == (async_sdk, "STUDY")
        assert sf_spy.await_args.args[:2] == (async_sdk, "STUDY")


def test_workflows_top_level_exports_and_sdk_auth_and_study_context_self() -> None:
    for symbol in ("DataExtractionWorkflow", "StudySchemaInspector", "UATWorkflow", "Workflows"):
        assert symbol in imednet_workflows.__all__
        assert getattr(imednet_workflows, symbol) is not None
    assert DataExtractionWorkflow is not None
    assert UATWorkflow is not None

    for proto_symbol in (
        "AsyncSinksNamespaceProtocol",
        "AsyncWorkflowsNamespaceProtocol",
        "SinksNamespaceProtocol",
        "SyncWorkflowsNamespaceProtocol",
    ):
        assert proto_symbol in imednet.__all__

    class _SubSyncSDK(ImednetSDK):
        pass

    sub_sdk = _SubSyncSDK(api_key="k", security_key="s", base_url="https://api.test")
    try:
        assert isinstance(sub_sdk.auth, ApiKeyAuth)
        with sub_sdk.study_context("STUDY") as ctx_sdk:
            assert ctx_sdk is sub_sdk
            assert isinstance(ctx_sdk, _SubSyncSDK)
    finally:
        sub_sdk.close()

    sim_sdk = ImednetSDK(simulation_mode=True)
    try:
        assert isinstance(sim_sdk.auth, ApiKeyAuth)
    finally:
        sim_sdk.close()

    from imednet.simulation import create_simulation_transport

    unauthed_client = Client(transport=create_simulation_transport(), auth=None)
    unauthed_client.auth = None
    injected_sdk = ImednetSDK(client=unauthed_client)
    try:
        assert injected_sdk.auth is None
    finally:
        injected_sdk.close()


def test_all_five_packages_ship_pep561_py_typed_and_typed_classifier() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    expected_packages = [
        ("core", "imednet"),
        ("plugins-workflows", "imednet_workflows"),
        ("plugins-sinks", "imednet_sinks"),
        ("plugins-tui", "imednet_tui"),
        ("providers-airflow", "apache_airflow_providers_imednet"),
    ]
    for dist_dir, pkg_name in expected_packages:
        pkg_root = repo_root / "packages" / dist_dir
        py_typed = pkg_root / "src" / pkg_name / "py.typed"
        assert py_typed.is_file(), f"Missing PEP 561 marker: {py_typed}"
        pyproject_data = tomllib.loads((pkg_root / "pyproject.toml").read_text(encoding="utf-8"))
        classifiers = pyproject_data["project"].get("classifiers", [])
        assert "Typing :: Typed" in classifiers, f"Missing Typing :: Typed in {dist_dir}"


def test_sink_config_factories_expose_max_buffered_records() -> None:
    sync_sdk = ImednetSDK(simulation_mode=True)
    try:
        mongo_cfg = sync_sdk.sinks.MongoDbSinkConfig(
            "STUDY_1",
            uri="mongodb://localhost:27017",
            database="imednet",
            collection="records",
            max_buffered_records=2500,
        )
        neo4j_cfg = sync_sdk.sinks.Neo4jSinkConfig(
            "STUDY_1",
            uri="bolt://localhost:7687",
            auth=("neo4j", "secret"),  # pragma: allowlist secret
            max_buffered_records=2500,
        )
        sf_cfg = sync_sdk.sinks.SnowflakeSinkConfig(
            "STUDY_1",
            max_buffered_records=2500,
        )
        assert mongo_cfg.max_buffered_records == 2500
        assert neo4j_cfg.max_buffered_records == 2500
        assert sf_cfg.max_buffered_records == 2500
    finally:
        sync_sdk.close()


@pytest.mark.asyncio
async def test_async_workflows_and_async_export_support_cdisc_odm_and_dataset_json(
    tmp_path: Path,
) -> None:
    from imednet.datadict import load_dataset_json, load_odm_archive
    from imednet.integrations import async_export
    from imednet_workflows import QueryManagementWorkflow

    async with AsyncImednetSDK(simulation_mode=True) as async_sdk:
        sync_de = DataExtractionWorkflow(async_sdk)  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="extract_odm_audit_records"):
            sync_de.extract_odm_audit_records("STUDY")

        sync_qm = QueryManagementWorkflow(async_sdk)  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="extract_odm_annotations"):
            sync_qm.extract_odm_annotations("STUDY")

        audit_records = await async_sdk.workflows.data_extraction.extract_odm_audit_records("STUDY")
        assert isinstance(audit_records, list)

        annotations = await async_sdk.workflows.query_management.extract_odm_annotations("STUDY")
        open_annotations = await async_sdk.workflows.query_management.extract_odm_annotations(
            "STUDY", open_only=True
        )
        assert isinstance(annotations, list)
        assert isinstance(open_annotations, list)

        cdash_bundle = await async_sdk.workflows.record_mapper.to_dataset_json_bundle("STUDY")
        assert cdash_bundle.study_oid == "STUDY"
        assert len(cdash_bundle.datasets) >= 1

        first_env = next(iter(cdash_bundle.datasets.values()))
        if len(cdash_bundle.datasets) > 1:
            with pytest.raises(ValueError, match="datasets"):
                await async_sdk.workflows.record_mapper.to_dataset_json("STUDY")
        cdash_env = await async_sdk.workflows.record_mapper.to_dataset_json(
            "STUDY",
            form_key=first_env.name,
        )
        assert cdash_env.dataset_json_version == "1.1.0"
        assert cdash_env.item_group_oid.startswith("IG.")

        sdtm_env = await async_sdk.workflows.record_mapper.sdtm_dataset_json("STUDY", "DM")
        assert sdtm_env.dataset_json_version == "1.1.0"

        odm_path = tmp_path / "study.odm.xml"
        dsj_dir = tmp_path / "study_dataset_json"
        await async_export("odm", async_sdk, "STUDY", path=odm_path)
        await async_export("dataset-json", async_sdk, "STUDY", path=dsj_dir)

        archive = load_odm_archive(odm_path)
        assert archive.data_dictionary.metadata.studyKey == "STUDY"
        dsj_files = sorted(dsj_dir.glob("*.json"))
        assert len(dsj_files) == len(cdash_bundle.datasets)
        loaded_dsj = load_dataset_json(dsj_files[0])
        assert loaded_dsj.dataset_json_version == "1.1.0"
