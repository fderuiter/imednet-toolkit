"""Unit tests for curated __dir__() autocomplete filtering on async SDK and workflow classes."""

from __future__ import annotations

import warnings
from unittest.mock import AsyncMock

import pytest

from imednet.datadict.loaders import api as datadict_api
from imednet.integrations import dispatcher
from imednet.sdk import AsyncImednetSDK, ImednetSDK
from imednet_workflows.record_update import AsyncRecordUpdateWorkflow, RecordUpdateWorkflow
from imednet_workflows.register_subjects import (
    AsyncRegisterSubjectsWorkflow,
    RegisterSubjectsWorkflow,
)
from imednet_workflows.uat.inspector import AsyncStudySchemaInspector, StudySchemaInspector

SDK_DEPRECATED_ASYNC_SHIMS: tuple[str, ...] = (
    "async_create_record",
    "async_create_records_batch",
    "async_get_codings",
    "async_get_forms",
    "async_get_intervals",
    "async_get_job",
    "async_get_queries",
    "async_get_record_revisions",
    "async_get_records",
    "async_get_sites",
    "async_get_studies",
    "async_get_subjects",
    "async_get_users",
    "async_get_variables",
    "async_get_visits",
    "async_poll_job",
    "async_poll_jobs",
)

RECORD_UPDATE_DEPRECATED_SHIMS: tuple[str, ...] = (
    "async_create_new_record",
    "async_create_or_update_records",
    "async_create_or_update_records_batch",
    "async_register_subject",
    "async_update_record",
    "async_update_scheduled_record",
)

REGISTER_SUBJECTS_DEPRECATED_SHIMS: tuple[str, ...] = (
    "async_register_subjects",
    "async_register_subjects_batch",
)

INSPECTOR_DEPRECATED_SHIMS: tuple[str, ...] = ("async_inspect",)


def test_async_sdk_dir_matches_sync_sdk_and_excludes_deprecated_shims() -> None:
    """AsyncImednetSDK.__dir__() exposes 42 public attributes matching ImednetSDK."""
    sync_sdk = ImednetSDK(api_key="mock", security_key="mock", simulation_mode=True)
    async_sdk = AsyncImednetSDK(api_key="mock", security_key="mock", simulation_mode=True)

    sync_public = [a for a in dir(sync_sdk) if not a.startswith("_")]
    async_public = [a for a in dir(async_sdk) if not a.startswith("_")]

    assert len(async_public) == 42
    assert "result_resolution_policy" in async_public
    assert "profile" in async_public
    assert "default_study_key" in async_public
    assert "from_profile" in async_public
    assert async_public == sync_public
    for shim in SDK_DEPRECATED_ASYNC_SHIMS:
        assert shim not in async_public
        assert hasattr(async_sdk, shim)


@pytest.mark.asyncio
async def test_async_sdk_deprecated_shims_remain_callable_with_warning() -> None:
    """Direct calls to deprecated async_* shims on AsyncImednetSDK still work and warn."""
    async with AsyncImednetSDK(simulation_mode=True) as async_sdk:
        with pytest.warns(DeprecationWarning, match="get_studies"):
            studies = await async_sdk.async_get_studies()
        assert len(studies) >= 1

        async_sdk.jobs.poll = AsyncMock(return_value="polled")  # type: ignore[method-assign]
        with pytest.warns(DeprecationWarning, match="poll_job"):
            result = await async_sdk.async_poll_job("STUDY", "BATCH-1")
        assert result == "polled"


def test_workflow_dir_omits_all_18_deprecated_async_shims() -> None:
    """Sync and async workflow classes omit all 18 deprecated async_* shims from dir()."""
    sync_sdk = ImednetSDK(api_key="mock", security_key="mock", simulation_mode=True)
    async_sdk = AsyncImednetSDK(api_key="mock", security_key="mock", simulation_mode=True)

    cases: list[tuple[object, tuple[str, ...]]] = [
        (RecordUpdateWorkflow(sync_sdk), RECORD_UPDATE_DEPRECATED_SHIMS),
        (AsyncRecordUpdateWorkflow(async_sdk), RECORD_UPDATE_DEPRECATED_SHIMS),
        (RegisterSubjectsWorkflow(sync_sdk), REGISTER_SUBJECTS_DEPRECATED_SHIMS),
        (AsyncRegisterSubjectsWorkflow(async_sdk), REGISTER_SUBJECTS_DEPRECATED_SHIMS),
        (StudySchemaInspector(sync_sdk), INSPECTOR_DEPRECATED_SHIMS),
        (AsyncStudySchemaInspector(async_sdk), INSPECTOR_DEPRECATED_SHIMS),
    ]

    total_hidden = 0
    for instance, expected_hidden in cases:
        visible = set(dir(instance))
        for shim in expected_hidden:
            assert shim not in visible
            assert hasattr(instance, shim)
            total_hidden += 1

    assert total_hidden == 18


@pytest.mark.asyncio
async def test_workflow_deprecated_shims_emit_deprecation_warning() -> None:
    """Direct runtime calls to deprecated workflow async_* shims emit DeprecationWarning."""
    sync_sdk = ImednetSDK(api_key="mock", security_key="mock", simulation_mode=True)
    async_sdk = AsyncImednetSDK(api_key="mock", security_key="mock", simulation_mode=True)

    # StudySchemaInspector & AsyncStudySchemaInspector
    sync_inspector = StudySchemaInspector(sync_sdk)
    async_inspector = AsyncStudySchemaInspector(async_sdk)
    with pytest.warns(DeprecationWarning, match="inspect"):
        snap_sync = await sync_inspector.async_inspect("STUDY")
    assert snap_sync.study_key == "STUDY"
    with pytest.warns(DeprecationWarning, match="inspect"):
        snap_async = await async_inspector.async_inspect("STUDY")
    assert snap_async.study_key == "STUDY"

    # RecordUpdateWorkflow & AsyncRecordUpdateWorkflow
    sync_ru = RecordUpdateWorkflow(sync_sdk)
    async_ru = AsyncRecordUpdateWorkflow(async_sdk)
    with pytest.warns(DeprecationWarning, match="create_or_update_records_batch"):
        ru_sync_summary = await sync_ru.async_create_or_update_records_batch("STUDY", [])
    assert ru_sync_summary.study_key == "STUDY"
    assert ru_sync_summary.total_records == 0
    with pytest.warns(DeprecationWarning, match="create_or_update_records_batch"):
        ru_async_summary = await async_ru.async_create_or_update_records_batch("STUDY", [])
    assert ru_async_summary.study_key == "STUDY"
    assert ru_async_summary.total_records == 0

    # RegisterSubjectsWorkflow & AsyncRegisterSubjectsWorkflow
    sync_rs = RegisterSubjectsWorkflow(sync_sdk)
    async_rs = AsyncRegisterSubjectsWorkflow(async_sdk)
    with pytest.warns(DeprecationWarning, match="register_subjects_batch"):
        rs_sync_summary = await sync_rs.async_register_subjects_batch("STUDY", [])
    assert rs_sync_summary.study_key == "STUDY"
    assert rs_sync_summary.total_records == 0
    with pytest.warns(DeprecationWarning, match="register_subjects_batch"):
        rs_async_summary = await async_rs.async_register_subjects_batch("STUDY", [])
    assert rs_async_summary.study_key == "STUDY"
    assert rs_async_summary.total_records == 0

    await async_sdk.aclose()
    sync_sdk.close()


def test_canonical_async_symbols_remain_visible_in_dir() -> None:
    """Canonical async_* module symbols remain visible in dir()."""
    assert "async_export" in dir(dispatcher)
    assert "async_load_from_api" in dir(datadict_api)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert callable(dispatcher.async_export)
        assert callable(datadict_api.async_load_from_api)
    assert not caught


def test_airflow_example_dags_use_destination_csv() -> None:
    """Runnable Airflow examples configure ImednetExportOperator with destination='csv'."""
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[2]
    dag_files = [
        repo_root / "examples" / "airflow" / "imednet_export_operator_dag.py",
        repo_root / "examples" / "airflow" / "airflow_multi_study_pipeline.py",
    ]
    for dag_file in dag_files:
        text = dag_file.read_text(encoding="utf-8")
        assert 'destination="csv"' in text
        assert "export_func" not in text
