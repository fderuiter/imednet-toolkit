"""Parametrized SDK mismatch validation tests for all 24 public export entry points."""

from __future__ import annotations

import gc
import inspect
import warnings
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, NonCallableMock

import pytest

import imednet.integrations.cdisc_export as cdisc_export_mod
import imednet.integrations.export as export_mod
import imednet.integrations.parquet as parquet_mod
from imednet import integrations
from imednet.integrations._export_contracts import (
    is_async_sdk_client,
    is_sync_sdk_client,
    validate_async_sdk,
    validate_sync_sdk,
)
from imednet.sdk import AsyncImednetSDK, ImednetSDK
from imednet.utils.async_bridge import SyncToAsyncFacadeAdapter

STUDY_KEY = "STUDY1"


def _make_args(name: str, tmp_path: Path) -> tuple[Any, ...]:
    """Return minimal positional arguments after ``sdk`` for each public exporter."""
    base = name.removeprefix("async_")
    if base == "export_to_parquet":
        return (STUDY_KEY, tmp_path / "out.parquet")
    if base == "export_to_csv":
        return (STUDY_KEY, tmp_path / "out.csv")
    if base == "export_to_excel":
        return (STUDY_KEY, tmp_path / "out.xlsx")
    if base == "export_to_json":
        return (STUDY_KEY, tmp_path / "out.json")
    if base == "export_to_sql":
        return (STUDY_KEY, "records_tbl", f"sqlite:///{tmp_path / 'out.db'}")
    if base == "export_to_duckdb":
        return (STUDY_KEY, tmp_path / "out.duckdb", "records_tbl")
    if base == "export_to_duckdb_by_form":
        return (STUDY_KEY, tmp_path / "by_form.duckdb")
    if base == "export_to_sql_by_form":
        return (STUDY_KEY, f"sqlite:///{tmp_path / 'by_form.db'}")
    if base == "export_to_long_sql":
        return (STUDY_KEY, "long_tbl", f"sqlite:///{tmp_path / 'long.db'}")
    if base == "export_to_hive_parquet":
        return (STUDY_KEY, str(tmp_path / "hive"))
    if base == "export_to_odm":
        return (STUDY_KEY, tmp_path / "study.xml")
    if base == "export_to_dataset_json":
        return (STUDY_KEY, tmp_path / "dataset_json_dir")
    raise AssertionError(f"Unhandled exporter name: {name}")


SYNC_EXPORTERS: list[tuple[str, Callable[..., Any]]] = [
    ("export_to_parquet", integrations.export_to_parquet),
    ("export_to_csv", integrations.export_to_csv),
    ("export_to_excel", integrations.export_to_excel),
    ("export_to_json", integrations.export_to_json),
    ("export_to_sql", integrations.export_to_sql),
    ("export_to_duckdb", integrations.export_to_duckdb),
    ("export_to_duckdb_by_form", integrations.export_to_duckdb_by_form),
    ("export_to_sql_by_form", integrations.export_to_sql_by_form),
    ("export_to_long_sql", integrations.export_to_long_sql),
    ("export_to_hive_parquet", integrations.export_to_hive_parquet),
    ("export_to_odm", integrations.export_to_odm),
    ("export_to_dataset_json", integrations.export_to_dataset_json),
]

ASYNC_EXPORTERS: list[tuple[str, Callable[..., Any]]] = [
    ("async_export_to_parquet", integrations.async_export_to_parquet),
    ("async_export_to_csv", integrations.async_export_to_csv),
    ("async_export_to_excel", integrations.async_export_to_excel),
    ("async_export_to_json", integrations.async_export_to_json),
    ("async_export_to_sql", integrations.async_export_to_sql),
    ("async_export_to_duckdb", integrations.async_export_to_duckdb),
    ("async_export_to_duckdb_by_form", integrations.async_export_to_duckdb_by_form),
    ("async_export_to_sql_by_form", integrations.async_export_to_sql_by_form),
    ("async_export_to_long_sql", integrations.async_export_to_long_sql),
    ("async_export_to_hive_parquet", integrations.async_export_to_hive_parquet),
    ("async_export_to_odm", integrations.async_export_to_odm),
    ("async_export_to_dataset_json", integrations.async_export_to_dataset_json),
]


@pytest.mark.parametrize(("func_name", "func"), SYNC_EXPORTERS, ids=[n for n, _ in SYNC_EXPORTERS])
def test_sync_exporters_reject_async_sdk(
    func_name: str,
    func: Callable[..., Any],
    tmp_path: Path,
) -> None:
    """All 12 sync exporters reject AsyncImednetSDK with exact counterpart and zero warnings."""
    async_sdk = AsyncImednetSDK(simulation_mode=True)
    args = _make_args(func_name, tmp_path)
    expected_counterpart = f"async_{func_name}"

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)
        with pytest.raises(TypeError) as exc_info:
            func(async_sdk, *args)
        gc.collect()

    msg = str(exc_info.value)
    assert f"{func_name}() does not accept AsyncImednetSDK" in msg
    assert f"await {expected_counterpart}(...)" in msg
    assert "run_streaming_export" not in msg
    assert "async_run_streaming_export" not in msg

    runtime_warnings = [w for w in caught if issubclass(w.category, RuntimeWarning)]
    assert runtime_warnings == [], f"Unexpected RuntimeWarnings: {runtime_warnings}"
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("func_name", "func"), ASYNC_EXPORTERS, ids=[n for n, _ in ASYNC_EXPORTERS]
)
async def test_async_exporters_reject_sync_sdk(
    func_name: str,
    func: Callable[..., Any],
    tmp_path: Path,
) -> None:
    """All 12 async exporters reject ImednetSDK with exact counterpart and no internal leakage."""
    sync_sdk = ImednetSDK(simulation_mode=True)
    args = _make_args(func_name, tmp_path)
    expected_counterpart = func_name.removeprefix("async_")

    with pytest.raises(TypeError) as exc_info:
        await func(sync_sdk, *args)

    msg = str(exc_info.value)
    assert f"{func_name}() requires an AsyncImednetFacade or AsyncImednetSDK" in msg
    assert f"use {expected_counterpart}() for synchronous SDK instances." in msg
    assert "run_streaming_export" not in msg
    assert "async_run_streaming_export" not in msg
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("func_name", "func"),
    [
        ("export_to_hive_parquet", parquet_mod.export_to_hive_parquet),
        ("export_to_hive_parquet", export_mod.export_to_hive_parquet),
        ("export_to_odm", cdisc_export_mod.export_to_odm),
        ("export_to_odm", export_mod.export_to_odm),
        ("export_to_dataset_json", cdisc_export_mod.export_to_dataset_json),
        ("export_to_dataset_json", export_mod.export_to_dataset_json),
    ],
)
def test_direct_submodule_sync_imports_enforce_contract(
    func_name: str,
    func: Callable[..., Any],
    tmp_path: Path,
) -> None:
    """Direct imports from parquet, cdisc_export, and export modules enforce sync validation."""
    async_sdk = AsyncImednetSDK(simulation_mode=True)
    args = _make_args(func_name, tmp_path)

    with pytest.raises(TypeError) as exc_info:
        func(async_sdk, *args)

    msg = str(exc_info.value)
    assert f"{func_name}()" in msg
    assert f"await async_{func_name}(...)" in msg
    assert "run_streaming_export" not in msg


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("func_name", "func"),
    [
        ("async_export_to_hive_parquet", parquet_mod.async_export_to_hive_parquet),
        ("async_export_to_hive_parquet", export_mod.async_export_to_hive_parquet),
        ("async_export_to_odm", cdisc_export_mod.async_export_to_odm),
        ("async_export_to_odm", export_mod.async_export_to_odm),
        ("async_export_to_dataset_json", cdisc_export_mod.async_export_to_dataset_json),
        ("async_export_to_dataset_json", export_mod.async_export_to_dataset_json),
    ],
)
async def test_direct_submodule_async_imports_enforce_contract(
    func_name: str,
    func: Callable[..., Any],
    tmp_path: Path,
) -> None:
    """Direct imports from parquet, cdisc_export, and export modules enforce async validation."""
    sync_sdk = ImednetSDK(simulation_mode=True)
    args = _make_args(func_name, tmp_path)
    expected_counterpart = func_name.removeprefix("async_")

    with pytest.raises(TypeError) as exc_info:
        await func(sync_sdk, *args)

    msg = str(exc_info.value)
    assert f"{func_name}()" in msg
    assert f"use {expected_counterpart}() for synchronous SDK instances." in msg
    assert "run_streaming_export" not in msg


@pytest.mark.asyncio
async def test_keyword_sdk_argument_is_validated(tmp_path: Path) -> None:
    """Passing sdk as a keyword argument still triggers fail-fast SDK validation."""
    async_sdk = AsyncImednetSDK(simulation_mode=True)
    sync_sdk = ImednetSDK(simulation_mode=True)

    with pytest.raises(TypeError, match=r"export_to_csv\(\) does not accept AsyncImednetSDK"):
        integrations.export_to_csv(sdk=async_sdk, study_key=STUDY_KEY, path=tmp_path / "a.csv")

    with pytest.raises(
        TypeError,
        match=r"async_export_to_csv\(\) requires an AsyncImednetFacade or AsyncImednetSDK",
    ):
        await integrations.async_export_to_csv(
            sdk=sync_sdk, study_key=STUDY_KEY, path=tmp_path / "b.csv"
        )


def test_decorators_preserve_metadata_signatures_and_unpatched_bindings() -> None:
    """functools.wraps preserves names, docstrings, signatures, coroutine flags, and _UNPATCHED_EXPORTS."""
    for name, func in SYNC_EXPORTERS:
        assert func.__name__ == name
        assert func.__doc__
        assert not inspect.iscoroutinefunction(func)
        params = list(inspect.signature(func).parameters)
        assert params[0] == "sdk"
        assert name in export_mod._UNPATCHED_EXPORTS

    for name, func in ASYNC_EXPORTERS:
        assert func.__name__ == name
        assert func.__doc__
        assert inspect.iscoroutinefunction(func)
        params = list(inspect.signature(func).parameters)
        assert params[0] == "sdk"


def test_predicates_allow_mocks_and_sync_to_async_adapter() -> None:
    """NonCallableMock, MagicMock, and SyncToAsyncFacadeAdapter pass both validation predicates."""
    sync_sdk = ImednetSDK(simulation_mode=True)
    adapter = SyncToAsyncFacadeAdapter(sync_sdk)

    for double in (NonCallableMock(), MagicMock(), adapter):
        assert not is_async_sdk_client(double)
        assert not is_sync_sdk_client(double)
        validate_sync_sdk(double, func_name="export_to_csv")
        validate_async_sdk(double, func_name="async_export_to_csv")


def test_validation_runs_before_optional_dependency_import(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """SDK mismatch raises TypeError even when optional dependency imports would fail."""
    import builtins

    real_import = builtins.__import__

    def _blocked_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name in {"duckdb", "sqlalchemy", "pyarrow"}:
            raise ImportError(f"Blocked optional dependency {name}")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _blocked_import)
    async_sdk = AsyncImednetSDK(simulation_mode=True)

    with pytest.raises(TypeError, match=r"export_to_duckdb\(\) does not accept AsyncImednetSDK"):
        integrations.export_to_duckdb(async_sdk, STUDY_KEY, tmp_path / "x.duckdb", "tbl")

    with pytest.raises(TypeError, match=r"export_to_sql\(\) does not accept AsyncImednetSDK"):
        integrations.export_to_sql(async_sdk, STUDY_KEY, "tbl", f"sqlite:///{tmp_path / 'x.db'}")
