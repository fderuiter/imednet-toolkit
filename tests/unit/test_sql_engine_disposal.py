"""Unit tests for SQLAlchemy engine lifecycle and disposal across SQL exporters and CLI."""

from __future__ import annotations

import importlib
import importlib.util
import sys
from collections.abc import AsyncIterator, Iterator, Sequence
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from tests.utils.import_specs import fake_spec

from imednet import cli
from imednet.integrations.export import (
    TabularSinkConfig,
    TabularSQLSink,
    _async_managed_sql_engine,
    _dispose_sql_engine,
    _LongSQLSink,
    _managed_sql_engine,
    async_export_to_long_sql,
    async_export_to_sql,
    async_export_to_sql_by_form,
    export_to_long_sql,
    export_to_sql,
    export_to_sql_by_form,
)
from imednet.models.forms import Form
from imednet.models.records import Record
from imednet.models.variables import Variable


class _SyncEndpoint:
    def __init__(self, items: Sequence[Any], *, error: Exception | None = None) -> None:
        self._items = list(items)
        self._error = error

    def list(self, study_key: str | None = None, **kwargs: Any) -> list[Any]:
        if self._error is not None:
            raise self._error
        return list(self._items)

    def iter_all(self, study_key: str | None = None, **kwargs: Any) -> Iterator[Any]:
        if self._error is not None:
            raise self._error
        yield from self._items


class _AsyncEndpoint:
    def __init__(self, items: Sequence[Any], *, error: Exception | None = None) -> None:
        self._items = list(items)
        self._error = error

    async def list(self, study_key: str | None = None, **kwargs: Any) -> list[Any]:
        if self._error is not None:
            raise self._error
        return list(self._items)

    async def iter_pages(
        self, study_key: str | None = None, **kwargs: Any
    ) -> AsyncIterator[Sequence[Any]]:
        if self._error is not None:
            raise self._error
        if self._items:
            yield list(self._items)


def _sample_fixtures() -> tuple[list[Form], list[Variable], list[Record]]:
    now = "2026-01-01T00:00:00Z"
    forms = [Form(formId=1, formKey="DM", formName="Demographics")]
    variables = [
        Variable(
            variableId=101,
            variableName="SUBJID",
            variableType="text",
            label="Subject ID",
            formId=1,
            formKey="DM",
        )
    ]
    records = [
        Record(
            studyKey="STUDY",
            recordId=1,
            recordOid="REC-1",
            subjectKey="SUBJ-1",
            formId=1,
            formKey="DM",
            recordData={"SUBJID": "001"},
            dateCreated=now,
            dateModified=now,
        )
    ]
    return forms, variables, records


class _FakeSyncSDK:
    def __init__(self, *, record_error: Exception | None = None) -> None:
        forms, variables, records = _sample_fixtures()
        self.forms = _SyncEndpoint(forms)
        self.variables = _SyncEndpoint(variables)
        self.records = _SyncEndpoint(records, error=record_error)
        self.intervals = _SyncEndpoint([])
        self.sites = _SyncEndpoint([])
        self.subjects = _SyncEndpoint([])
        self.visits = _SyncEndpoint([])

    def get_variables(self, study_key: str | None = None, **kwargs: Any) -> list[Any]:
        return self.variables.list(study_key=study_key, **kwargs)


class _FakeAsyncSDK:
    def __init__(self, *, record_error: Exception | None = None) -> None:
        forms, variables, records = _sample_fixtures()
        self.forms = _AsyncEndpoint(forms)
        self.variables = _AsyncEndpoint(variables)
        self.records = _AsyncEndpoint(records, error=record_error)
        self.intervals = _AsyncEndpoint([])
        self.sites = _AsyncEndpoint([])
        self.subjects = _AsyncEndpoint([])
        self.visits = _AsyncEndpoint([])


def _track_engine_dispose(monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    disposed_databases: list[str | None] = []
    orig_dispose = Engine.dispose

    def _spy_dispose(self: Engine, *args: Any, **kwargs: Any) -> Any:
        disposed_databases.append(self.url.database)
        return orig_dispose(self, *args, **kwargs)

    monkeypatch.setattr(Engine, "dispose", _spy_dispose)
    return disposed_databases


def test_dispose_sql_engine_skips_none_mocks_and_in_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_dispose_sql_engine skips None, mocks, and in-memory engines, and disposes file engines."""
    disposed = _track_engine_dispose(monkeypatch)

    _dispose_sql_engine(None)

    mock_engine = MagicMock()
    mock_engine.url.database = str(tmp_path / "mock.db")
    _dispose_sql_engine(mock_engine)
    mock_engine.dispose.assert_not_called()

    mem_engine = create_engine("sqlite:///:memory:")
    bare_mem_engine = create_engine("sqlite://")
    try:
        _dispose_sql_engine(mem_engine)
        _dispose_sql_engine(bare_mem_engine)
        assert disposed == []
    finally:
        mem_engine.dispose()
        bare_mem_engine.dispose()

    disposed.clear()
    db_file = tmp_path / "file_backed.db"
    file_engine = create_engine(f"sqlite:///{db_file}")
    _dispose_sql_engine(file_engine)
    assert disposed == [str(db_file)]


@pytest.mark.asyncio
async def test_managed_sql_engine_helpers_skip_in_memory_engines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sync and async managed engine context managers do not dispose in-memory SQLite engines."""
    disposed = _track_engine_dispose(monkeypatch)

    with _managed_sql_engine("sqlite:///:memory:") as sync_mem:
        assert sync_mem.url.database == ":memory:"
    with _managed_sql_engine("sqlite://") as sync_bare:
        assert sync_bare.url.database is None
    async with _async_managed_sql_engine("sqlite:///:memory:") as async_mem:
        assert async_mem.url.database == ":memory:"

    assert disposed == []

    # Clean up test engines explicitly after verifying context managers skipped them.
    sync_mem.dispose()
    sync_bare.dispose()
    async_mem.dispose()


def test_tabular_sql_sink_close_keeps_caller_owned_engine_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TabularSQLSink.close() remains a no-op so caller-owned engines are never disposed."""
    disposed = _track_engine_dispose(monkeypatch)
    engine = create_engine(f"sqlite:///{tmp_path / 'caller_owned.db'}")
    try:
        sink = TabularSQLSink("records", engine, TabularSinkConfig(study_key="STUDY"))
        sink.close()
        assert disposed == []
    finally:
        engine.dispose()


def test_direct_long_sql_sink_close_disposes_file_backed_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Direct _LongSQLSink usage continues to dispose file-backed engines once on close."""
    disposed = _track_engine_dispose(monkeypatch)
    db_file = tmp_path / "direct_long_sink.db"
    engine = create_engine(f"sqlite:///{db_file}")
    sink = _LongSQLSink(
        "long_records",
        engine,
        TabularSinkConfig(study_key="STUDY"),
        chunk_size=100,
        pipeline=None,
    )
    sink.close()
    assert disposed == [str(db_file)]


@pytest.mark.parametrize(
    ("exporter_name", "as_sdtm"),
    [
        ("export_to_sql", False),
        ("export_to_sql_by_form", False),
        ("export_to_long_sql", True),
        ("export_to_long_sql", False),
    ],
)
def test_sync_sql_exporters_dispose_engine_once_on_success_and_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exporter_name: str,
    as_sdtm: bool,
) -> None:
    """All sync procedural SQL exporters dispose file-backed engines once on success and error."""
    disposed = _track_engine_dispose(monkeypatch)

    for should_fail in (False, True):
        disposed.clear()
        suffix = "fail" if should_fail else "ok"
        db_file = tmp_path / f"{exporter_name}_sdtm_{as_sdtm}_{suffix}.db"
        conn_str = f"sqlite:///{db_file}"
        sdk = _FakeSyncSDK(record_error=RuntimeError("boom") if should_fail else None)

        def _invoke(
            _sdk: Any = sdk,
            _conn_str: str = conn_str,
        ) -> None:
            if exporter_name == "export_to_sql":
                export_to_sql(_sdk, "STUDY", "records", _conn_str)
            elif exporter_name == "export_to_sql_by_form":
                export_to_sql_by_form(_sdk, "STUDY", _conn_str)
            else:
                export_to_long_sql(_sdk, "STUDY", "long_records", _conn_str, as_sdtm=as_sdtm)

        if should_fail:
            with pytest.raises(RuntimeError, match="boom"):
                _invoke()
        else:
            _invoke()

        assert disposed == [str(db_file)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exporter_name", "as_sdtm"),
    [
        ("async_export_to_sql", False),
        ("async_export_to_sql_by_form", False),
        ("async_export_to_long_sql", True),
        ("async_export_to_long_sql", False),
    ],
)
async def test_async_sql_exporters_dispose_engine_once_on_success_and_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exporter_name: str,
    as_sdtm: bool,
) -> None:
    """All async procedural SQL exporters dispose file-backed engines once on success and error."""
    disposed = _track_engine_dispose(monkeypatch)

    for should_fail in (False, True):
        disposed.clear()
        suffix = "fail" if should_fail else "ok"
        db_file = tmp_path / f"{exporter_name}_sdtm_{as_sdtm}_{suffix}.db"
        conn_str = f"sqlite:///{db_file}"
        sdk = _FakeAsyncSDK(record_error=RuntimeError("boom") if should_fail else None)

        async def _invoke(
            _sdk: Any = sdk,
            _conn_str: str = conn_str,
        ) -> None:
            if exporter_name == "async_export_to_sql":
                await async_export_to_sql(_sdk, "STUDY", "records", _conn_str)
            elif exporter_name == "async_export_to_sql_by_form":
                await async_export_to_sql_by_form(_sdk, "STUDY", _conn_str)
            else:
                await async_export_to_long_sql(
                    _sdk, "STUDY", "long_records", _conn_str, as_sdtm=as_sdtm
                )

        if should_fail:
            with pytest.raises(RuntimeError, match="boom"):
                await _invoke()
        else:
            await _invoke()

        assert disposed == [str(db_file)]


@pytest.mark.parametrize("flag", ["--long-format", "--single-table"])
def test_cli_export_sql_skips_dialect_probe_engine_when_unneeded(
    monkeypatch: pytest.MonkeyPatch,
    flag: str,
) -> None:
    """CLI export sql avoids creating a dialect-probe engine for --long-format/--single-table."""
    sdk = MagicMock()
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", MagicMock(return_value=sdk))
    export_mod = importlib.import_module("imednet.integrations.export")

    long_func = MagicMock()
    sql_func = MagicMock()
    form_func = MagicMock()
    monkeypatch.setattr(export_mod, "export_to_long_sql", long_func)
    monkeypatch.setattr(export_mod, "export_to_sql", sql_func)
    monkeypatch.setattr(export_mod, "export_to_sql_by_form", form_func)
    monkeypatch.setattr(cli, "export_to_long_sql", long_func)
    monkeypatch.setattr(cli, "export_to_sql", sql_func)
    monkeypatch.setattr(cli, "export_to_sql_by_form", form_func)
    monkeypatch.setattr(importlib.util, "find_spec", fake_spec)

    sa_module = ModuleType("sqlalchemy")
    create_engine_mock = MagicMock()
    sa_module.create_engine = create_engine_mock  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sqlalchemy", sa_module)

    cli.app(["export", "sql", "STUDY", "records", "sqlite:///ignored.db", flag])
    create_engine_mock.assert_not_called()


def test_cli_export_sql_disposes_dialect_probe_engine_on_success_and_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CLI export sql disposes its temporary dialect-probe engine on normal and error exits."""
    sdk = MagicMock()
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", MagicMock(return_value=sdk))
    export_mod = importlib.import_module("imednet.integrations.export")

    form_func = MagicMock()
    sql_func = MagicMock()
    monkeypatch.setattr(export_mod, "export_to_sql_by_form", form_func)
    monkeypatch.setattr(export_mod, "export_to_sql", sql_func)
    monkeypatch.setattr(cli, "export_to_sql_by_form", form_func)
    monkeypatch.setattr(cli, "export_to_sql", sql_func)

    # 1. Real file-backed SQLite URL disposes the temporary probe engine.
    disposed = _track_engine_dispose(monkeypatch)
    db_file = tmp_path / "cli_probe.db"
    cli.app(["export", "sql", "STUDY", "records", f"sqlite:///{db_file}"])
    form_func.assert_called_once()
    assert disposed == [str(db_file)]

    # 2. Mocked sqlalchemy module still disposes even if dialect inspection raises.
    monkeypatch.setattr(importlib.util, "find_spec", fake_spec)

    class _ExplodingDialectEngine:
        def __init__(self) -> None:
            self.dispose_calls = 0

        @property
        def dialect(self) -> Any:
            raise RuntimeError("dialect probe failed")

        def dispose(self) -> None:
            self.dispose_calls += 1

    exploding_engine = _ExplodingDialectEngine()
    sa_module = ModuleType("sqlalchemy")
    sa_module.create_engine = MagicMock(return_value=exploding_engine)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sqlalchemy", sa_module)

    with pytest.raises(SystemExit) as exc_info:
        cli.app(["export", "sql", "STUDY", "records", "postgresql://example/db"])
    assert exc_info.value.code == 1
    assert exploding_engine.dispose_calls == 1
