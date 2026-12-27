"""Unit tests for profile-isolated checkpoint and SDTM lineage resolution across SDK exports."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from imednet.core.context import get_profile_context, profile_context
from imednet.errors import PathTraversalValidationError
from imednet.integrations import dispatcher as dispatcher_mod
from imednet.integrations.export import (
    async_export_to_duckdb_by_form,
    async_export_to_sql_by_form,
    export_to_duckdb_by_form,
    export_to_sql_by_form,
)
from imednet.integrations.parquet import (
    async_export_to_hive_parquet,
    export_to_hive_parquet,
)
from imednet.integrations.sink_base import (
    AsyncExportSink,
    ExportSink,
    SinkConfig,
    _resolve_lineage_target,
    async_run_streaming_export,
    get_state_provider,
    run_streaming_export,
)
from imednet.models.forms import Form
from imednet.models.records import Record
from imednet.models.variables import Variable
from imednet.sdk import AsyncImednetSDK, ImednetSDK
from imednet_workflows.state_ledger import (
    DEFAULT_LEDGER_PATH,
    AirflowStateProvider,
    FileStateProvider,
)


def _write_profiles_toml(home_dir: Path) -> Path:
    """Create a minimal ~/.imednet/profiles.toml defining staging and prod profiles."""
    imednet_dir = home_dir / ".imednet"
    imednet_dir.mkdir(parents=True, exist_ok=True)
    profiles_file = imednet_dir / "profiles.toml"
    profiles_file.write_text(
        '[profiles.staging]\n'
        'base_url = "https://staging.example.invalid/api/v1/edc"\n\n'
        '[profiles.prod]\n'
        'base_url = "https://prod.example.invalid/api/v1/edc"\n',
        encoding="utf-8",
    )
    return profiles_file


def _configure_isolated_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point HOME/USERPROFILE and IMEDNET_CONFIG_PATH to tmp_path and isolate ledger paths."""
    home_dir = tmp_path / "home"
    home_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("USERPROFILE", str(home_dir))
    for var in (
        "IMEDNET_PROFILE",
        "AIRFLOW_CTX_TASK_ID",
        "USE_AIRFLOW_STATE_PROVIDER",
    ):
        monkeypatch.delenv(var, raising=False)
    profiles_file = _write_profiles_toml(home_dir)
    monkeypatch.setenv("IMEDNET_CONFIG_FILE", str(profiles_file))
    monkeypatch.setenv(
        "IMEDNET_WORKFLOW_LEDGER_PATH",
        str(home_dir / ".imednet" / "pipeline_ledger.json"),
    )
    return home_dir


def _make_record(
    record_id: int,
    *,
    date_modified: str,
    form_id: int = 10,
    form_key: str = "AE",
    subject_key: str = "SUBJ-001",
    study_key: str = "STUDY1",
) -> Record:
    return Record.model_validate(
        {
            "studyKey": study_key,
            "formId": form_id,
            "formKey": form_key,
            "recordId": record_id,
            "recordOid": f"REC-{record_id}",
            "subjectKey": subject_key,
            "subjectOid": f"SUBJ-OID-{subject_key}",
            "siteName": "SITE01",
            "dateCreated": date_modified,
            "dateModified": date_modified,
            "deleted": False,
            "recordData": {
                "AETERM": f"Headache {record_id}",
                "AESTDTC": "2026-01-15",
            },
        }
    )


def _make_form(form_id: int = 10, form_key: str = "AE") -> Form:
    return Form.model_validate(
        {
            "formId": form_id,
            "formKey": form_key,
            "formName": "Adverse Events",
            "studyKey": "STUDY1",
        }
    )


def _make_variables(form_id: int = 10) -> list[Variable]:
    return [
        Variable.model_validate(
            {
                "variableId": 1,
                "variableName": "AETERM",
                "variableType": "text",
                "label": "Reported Term for the Adverse Event",
                "formId": form_id,
                "studyKey": "STUDY1",
            }
        ),
        Variable.model_validate(
            {
                "variableId": 2,
                "variableName": "AESTDTC",
                "variableType": "date",
                "label": "Start Date/Time of Adverse Event",
                "formId": form_id,
                "studyKey": "STUDY1",
            }
        ),
    ]


class _MemorySyncSink(ExportSink):
    """Minimal synchronous ExportSink recording written records."""

    def __init__(self, config: SinkConfig) -> None:
        super().__init__(config)
        self.written: list[Any] = []
        self.flushed = False

    def write_batch(self, records: Any, *, batch_id: str) -> int:
        _ = batch_id
        batch = list(records)
        self.written.extend(batch)
        return len(batch)

    def flush(self) -> None:
        self.flushed = True

    def close(self) -> None:
        return None


class _MemoryAsyncSink(AsyncExportSink):
    """Minimal asynchronous AsyncExportSink recording written records."""

    def __init__(self, config: SinkConfig) -> None:
        super().__init__(config)
        self.written: list[Any] = []
        self.flushed = False

    async def write_batch(self, records: Any, *, batch_id: str) -> int:
        _ = batch_id
        batch = list(records)
        self.written.extend(batch)
        return len(batch)

    async def flush(self) -> None:
        self.flushed = True

    async def close(self) -> None:
        return None


def _make_stub_ep(name: str, factory: Any) -> Any:
    class _StubEP:
        def __init__(self) -> None:
            self.name = name

        @staticmethod
        def load() -> Any:
            return factory

    return _StubEP()


def _attach_sync_study_data(
    sdk: ImednetSDK,
    *,
    forms: list[Form],
    variables: list[Variable],
    records: list[Record],
) -> None:
    """Attach deterministic in-memory endpoints to a profile-bound sync SDK."""
    forms_ep = MagicMock()
    forms_ep.list.return_value = list(forms)
    vars_ep = MagicMock()
    vars_ep.list.return_value = list(variables)
    recs_ep = MagicMock()
    recs_ep.list.side_effect = lambda **_kwargs: list(records)
    recs_ep.iter_pages.side_effect = lambda **_kwargs: iter([list(records)])

    sdk.__dict__["forms"] = forms_ep
    sdk.__dict__["variables"] = vars_ep
    sdk.__dict__["records"] = recs_ep
    sdk.__dict__["get_forms"] = lambda *_a, **_kw: list(forms)
    sdk.__dict__["get_variables"] = lambda *_a, **_kw: list(variables)
    sdk.__dict__["get_records"] = lambda *_a, **_kw: list(records)


def _attach_async_study_data(
    sdk: AsyncImednetSDK,
    *,
    forms: list[Form],
    variables: list[Variable],
    records: list[Record],
) -> None:
    """Attach deterministic in-memory endpoints to a profile-bound async SDK."""
    forms_ep = MagicMock()

    async def _list_forms(**_kwargs: Any) -> list[Form]:
        return list(forms)

    forms_ep.list = _list_forms

    vars_ep = MagicMock()

    async def _list_vars(**_kwargs: Any) -> list[Variable]:
        return list(variables)

    vars_ep.list = _list_vars

    recs_ep = MagicMock()

    async def _list_records(**_kwargs: Any) -> list[Record]:
        return list(records)

    async def _iter_pages(**_kwargs: Any) -> AsyncIterator[list[Record]]:
        yield list(records)

    recs_ep.list = _list_records
    recs_ep.iter_pages = _iter_pages

    sdk.__dict__["forms"] = forms_ep
    sdk.__dict__["variables"] = vars_ep
    sdk.__dict__["records"] = recs_ep
    sdk.__dict__["get_forms"] = _list_forms
    sdk.__dict__["get_variables"] = _list_vars
    sdk.__dict__["get_records"] = _list_records


# ---------------------------------------------------------------------------
# 1. Direct get_state_provider(profile=...) forwarding & signature inspection
# ---------------------------------------------------------------------------


def test_get_state_provider_forwards_profile_to_builtin_entry_points(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """get_state_provider forwards profile to default, file, and airflow entry points."""
    home_dir = _configure_isolated_home(monkeypatch, tmp_path)

    default_prov = get_state_provider(profile="staging")
    assert isinstance(default_prov, FileStateProvider)
    assert default_prov.profile == "staging"
    assert default_prov.ledger_path == (
        home_dir / ".imednet" / "profiles" / "staging" / "pipeline_ledger.json"
    )

    file_prov = get_state_provider(provider_name="file", profile="prod")
    assert isinstance(file_prov, FileStateProvider)
    assert file_prov.profile == "prod"
    assert file_prov.ledger_path == (
        home_dir / ".imednet" / "profiles" / "prod" / "pipeline_ledger.json"
    )

    custom_ledger = tmp_path / "custom" / "ledger.json"
    file_custom = get_state_provider(
        ledger_path=custom_ledger, provider_name="file", profile="staging"
    )
    assert isinstance(file_custom, FileStateProvider)
    assert file_custom.profile == "staging"
    assert file_custom.ledger_path == tmp_path / "custom" / "profiles" / "staging" / "ledger.json"

    airflow_prov = get_state_provider(provider_name="airflow", profile="staging")
    assert isinstance(airflow_prov, AirflowStateProvider)
    assert airflow_prov.profile == "staging"

    # Unprofiled call preserves IMEDNET_WORKFLOW_LEDGER_PATH (and DEFAULT_LEDGER_PATH when unset)
    unprofiled = get_state_provider()
    assert isinstance(unprofiled, FileStateProvider)
    assert unprofiled.profile is None
    assert unprofiled.ledger_path == home_dir / ".imednet" / "pipeline_ledger.json"

    monkeypatch.delenv("IMEDNET_WORKFLOW_LEDGER_PATH", raising=False)
    unprofiled_default = get_state_provider()
    assert isinstance(unprofiled_default, FileStateProvider)
    assert unprofiled_default.profile is None
    assert unprofiled_default.ledger_path == Path(DEFAULT_LEDGER_PATH)

    # Path traversal validation in FileStateProvider / resolve_effective_profile is respected
    with pytest.raises(PathTraversalValidationError):
        get_state_provider(profile="../escape")


def test_get_state_provider_signature_inspection_for_custom_factories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """get_state_provider forwards profile only when custom factory accepts it or **kwargs."""
    calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def _no_profile_zero_arg() -> Any:
        calls.append(("zero", (), {}))
        return SimpleNamespace(kind="zero")

    def _no_profile_ledger_only(ledger_path: str | Path | None = None) -> Any:
        calls.append(("ledger_only", (ledger_path,), {}))
        return SimpleNamespace(kind="ledger_only", ledger_path=ledger_path)

    def _with_profile(ledger_path: str | Path | None = None, *, profile: str | None = None) -> Any:
        calls.append(("with_profile", (ledger_path,), {"profile": profile}))
        return SimpleNamespace(kind="with_profile", ledger_path=ledger_path, profile=profile)

    def _with_kwargs(*args: Any, **kwargs: Any) -> Any:
        calls.append(("with_kwargs", args, kwargs))
        return SimpleNamespace(kind="with_kwargs", args=args, kwargs=kwargs)

    def _positional_only_profile(profile: str | None = None, /) -> Any:
        calls.append(("pos_only", (profile,), {}))
        return SimpleNamespace(kind="pos_only", profile=profile)

    stub_eps = [
        _make_stub_ep("zero", _no_profile_zero_arg),
        _make_stub_ep("ledger_only", _no_profile_ledger_only),
        _make_stub_ep("with_profile", _with_profile),
        _make_stub_ep("with_kwargs", _with_kwargs),
        _make_stub_ep("pos_only", _positional_only_profile),
    ]
    monkeypatch.setattr("importlib.metadata.entry_points", lambda **_kw: stub_eps)

    # Factories without a keyword-accepting profile parameter do not raise TypeError
    res_zero = get_state_provider(provider_name="zero", profile="staging")
    assert getattr(res_zero, "kind", None) == "zero"

    custom_path = tmp_path / "custom.json"
    res_ledger = get_state_provider(
        ledger_path=custom_path, provider_name="ledger_only", profile="staging"
    )
    assert getattr(res_ledger, "ledger_path", None) == custom_path

    res_pos_only = get_state_provider(provider_name="pos_only", profile="staging")
    assert getattr(res_pos_only, "profile", None) is None

    # Factories accepting profile or **kwargs receive profile="staging"
    res_profile = get_state_provider(
        ledger_path=custom_path, provider_name="with_profile", profile="staging"
    )
    assert getattr(res_profile, "profile", None) == "staging"

    res_kwargs = get_state_provider(provider_name="with_kwargs", profile="prod")
    assert getattr(res_kwargs, "kwargs", None) == {"profile": "prod"}

    # Omitting profile preserves backward-compatible zero-kwarg invocation
    res_no_prof_arg = get_state_provider(provider_name="with_kwargs")
    assert getattr(res_no_prof_arg, "kwargs", None) == {}


# ---------------------------------------------------------------------------
# 2. run_streaming_export & async_run_streaming_export profile isolation
# ---------------------------------------------------------------------------


def test_run_streaming_export_isolates_checkpoints_per_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run_streaming_export isolates checkpoints by SDK profile and honors explicit overrides."""
    home_dir = _configure_isolated_home(monkeypatch, tmp_path)

    staging_sdk = ImednetSDK.from_profile(
        "staging",
        api_key="staging_api_key",  # pragma: allowlist secret
        security_key="staging_sec_key",  # pragma: allowlist secret
    )
    prod_sdk = ImednetSDK.from_profile(
        "prod",
        api_key="prod_api_key",  # pragma: allowlist secret
        security_key="prod_sec_key",  # pragma: allowlist secret
    )
    unprofiled_sdk = ImednetSDK(
        api_key="raw_api_key",  # pragma: allowlist secret
        security_key="raw_sec_key",  # pragma: allowlist secret
        base_url="https://raw.example.invalid/api/v1/edc",
    )

    def _source_for(ts: str, rec_id: int) -> Any:
        def _src(_watermark: datetime | None, _exclude_deleted: bool) -> Iterator[Record]:
            yield _make_record(rec_id, date_modified=ts)

        return _src

    cfg = SinkConfig(study_key="STUDY1", incremental=True, stream_name="stream_ae")

    staging_sink = _MemorySyncSink(cfg)
    assert (
        run_streaming_export(
            staging_sdk,
            "STUDY1",
            staging_sink,
            cfg,
            records_source=_source_for("2026-02-01T10:00:00Z", 101),
        )
        == 1
    )

    prod_sink = _MemorySyncSink(cfg)
    assert (
        run_streaming_export(
            prod_sdk,
            "STUDY1",
            prod_sink,
            cfg,
            records_source=_source_for("2026-03-01T12:00:00Z", 202),
        )
        == 1
    )

    staging_ledger = home_dir / ".imednet" / "profiles" / "staging" / "pipeline_ledger.json"
    prod_ledger = home_dir / ".imednet" / "profiles" / "prod" / "pipeline_ledger.json"
    global_ledger = home_dir / ".imednet" / "pipeline_ledger.json"

    assert staging_ledger.exists()
    assert prod_ledger.exists()
    assert not global_ledger.exists()

    staging_ts = FileStateProvider(staging_ledger).get_last_timestamp("STUDY1", "stream_ae")
    prod_ts = FileStateProvider(prod_ledger).get_last_timestamp("STUDY1", "stream_ae")
    assert staging_ts == datetime(2026, 2, 1, 10, 0, tzinfo=UTC)
    assert prod_ts == datetime(2026, 3, 1, 12, 0, tzinfo=UTC)

    # Unprofiled SDK still writes to ~/.imednet/pipeline_ledger.json
    unprofiled_sink = _MemorySyncSink(cfg)
    assert (
        run_streaming_export(
            unprofiled_sdk,
            "STUDY1",
            unprofiled_sink,
            cfg,
            records_source=_source_for("2026-04-01T08:00:00Z", 303),
        )
        == 1
    )
    assert global_ledger.exists()
    assert FileStateProvider(global_ledger).get_last_timestamp("STUDY1", "stream_ae") == datetime(
        2026, 4, 1, 8, 0, tzinfo=UTC
    )

    # Explicit config.state_provider is never overridden by SDK profile
    explicit_path = tmp_path / "explicit_override.json"
    explicit_provider = FileStateProvider(explicit_path)
    explicit_cfg = SinkConfig(
        study_key="STUDY1",
        incremental=True,
        stream_name="stream_ae",
        state_provider=explicit_provider,
    )
    explicit_sink = _MemorySyncSink(explicit_cfg)
    assert (
        run_streaming_export(
            staging_sdk,
            "STUDY1",
            explicit_sink,
            explicit_cfg,
            records_source=_source_for("2026-05-01T09:00:00Z", 404),
        )
        == 1
    )
    assert explicit_path.exists()
    assert explicit_provider.get_last_timestamp("STUDY1", "stream_ae") == datetime(
        2026, 5, 1, 9, 0, tzinfo=UTC
    )
    # Staging ledger remains untouched at its earlier timestamp
    assert FileStateProvider(staging_ledger).get_last_timestamp("STUDY1", "stream_ae") == datetime(
        2026, 2, 1, 10, 0, tzinfo=UTC
    )


@pytest.mark.asyncio
async def test_async_run_streaming_export_isolates_checkpoints_per_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """async_run_streaming_export binds sdk_governance_context before get_state_provider."""
    home_dir = _configure_isolated_home(monkeypatch, tmp_path)

    staging_sdk = AsyncImednetSDK.from_profile(
        "staging",
        api_key="staging_api_key",  # pragma: allowlist secret
        security_key="staging_sec_key",  # pragma: allowlist secret
    )
    prod_sdk = AsyncImednetSDK.from_profile(
        "prod",
        api_key="prod_api_key",  # pragma: allowlist secret
        security_key="prod_sec_key",  # pragma: allowlist secret
    )

    def _async_source(ts: str, rec_id: int) -> Any:
        async def _src(
            _watermark: datetime | None, _exclude_deleted: bool
        ) -> AsyncIterator[Record]:
            yield _make_record(rec_id, date_modified=ts)

        return _src

    cfg = SinkConfig(study_key="STUDY1", incremental=True, stream_name="async_ae")

    staging_sink = _MemoryAsyncSink(cfg)
    assert (
        await async_run_streaming_export(
            staging_sdk,
            "STUDY1",
            staging_sink,
            cfg,
            records_source=_async_source("2026-02-02T10:00:00Z", 111),
        )
        == 1
    )

    prod_sink = _MemoryAsyncSink(cfg)
    assert (
        await async_run_streaming_export(
            prod_sdk,
            "STUDY1",
            prod_sink,
            cfg,
            records_source=_async_source("2026-03-02T12:00:00Z", 222),
        )
        == 1
    )

    staging_ledger = home_dir / ".imednet" / "profiles" / "staging" / "pipeline_ledger.json"
    prod_ledger = home_dir / ".imednet" / "profiles" / "prod" / "pipeline_ledger.json"
    global_ledger = home_dir / ".imednet" / "pipeline_ledger.json"

    assert staging_ledger.exists()
    assert prod_ledger.exists()
    assert not global_ledger.exists()
    assert FileStateProvider(staging_ledger).get_last_timestamp("STUDY1", "async_ae") == datetime(
        2026, 2, 2, 10, 0, tzinfo=UTC
    )
    assert FileStateProvider(prod_ledger).get_last_timestamp("STUDY1", "async_ae") == datetime(
        2026, 3, 2, 12, 0, tzinfo=UTC
    )


# ---------------------------------------------------------------------------
# 3. Multi-form exports (DuckDB, SQL, Hive Parquet — sync & async)
# ---------------------------------------------------------------------------


def test_multiform_sync_exports_isolate_checkpoints_and_sdtm_lineage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sync DuckDB, SQL, and Hive Parquet by-form exports isolate checkpoints & SDTM lineage."""
    home_dir = _configure_isolated_home(monkeypatch, tmp_path)
    forms = [_make_form()]
    variables = _make_variables()

    staging_sdk = ImednetSDK.from_profile(
        "staging",
        api_key="staging_api_key",  # pragma: allowlist secret
        security_key="staging_sec_key",  # pragma: allowlist secret
    )
    _attach_sync_study_data(
        staging_sdk,
        forms=forms,
        variables=variables,
        records=[_make_record(1001, date_modified="2026-02-10T10:00:00Z")],
    )

    prod_sdk = ImednetSDK.from_profile(
        "prod",
        api_key="prod_api_key",  # pragma: allowlist secret
        security_key="prod_sec_key",  # pragma: allowlist secret
    )
    _attach_sync_study_data(
        prod_sdk,
        forms=forms,
        variables=variables,
        records=[_make_record(2002, date_modified="2026-03-10T10:00:00Z")],
    )

    # 1. DuckDB by form (incremental + as_sdtm)
    export_to_duckdb_by_form(
        staging_sdk,
        "STUDY1",
        str(tmp_path / "staging.duckdb"),
        incremental=True,
        as_sdtm=True,
        mask_phi=False,
    )
    export_to_duckdb_by_form(
        prod_sdk,
        "STUDY1",
        str(tmp_path / "prod.duckdb"),
        incremental=True,
        as_sdtm=True,
        mask_phi=False,
    )

    # 2. SQL by form (incremental + as_sdtm)
    export_to_sql_by_form(
        staging_sdk,
        "STUDY1",
        f"sqlite:///{tmp_path / 'staging.db'}",
        incremental=True,
        as_sdtm=True,
        mask_phi=False,
    )
    export_to_sql_by_form(
        prod_sdk,
        "STUDY1",
        f"sqlite:///{tmp_path / 'prod.db'}",
        incremental=True,
        as_sdtm=True,
        mask_phi=False,
    )

    # 3. Hive Parquet (incremental + as_sdtm)
    export_to_hive_parquet(
        staging_sdk,
        "STUDY1",
        str(tmp_path / "hive_staging"),
        incremental=True,
        as_sdtm=True,
        mask_phi=False,
    )
    export_to_hive_parquet(
        prod_sdk,
        "STUDY1",
        str(tmp_path / "hive_prod"),
        incremental=True,
        as_sdtm=True,
        mask_phi=False,
    )

    staging_ledger = home_dir / ".imednet" / "profiles" / "staging" / "pipeline_ledger.json"
    prod_ledger = home_dir / ".imednet" / "profiles" / "prod" / "pipeline_ledger.json"
    global_ledger = home_dir / ".imednet" / "pipeline_ledger.json"

    assert staging_ledger.exists()
    assert prod_ledger.exists()
    assert not global_ledger.exists()

    staging_prov = FileStateProvider(staging_ledger)
    prod_prov = FileStateProvider(prod_ledger)
    for stream in ("duckdb_AE", "sql_AE", "hive_parquet_AE"):
        assert staging_prov.get_last_timestamp("STUDY1", stream) == datetime(
            2026, 2, 10, 10, 0, tzinfo=UTC
        )
        assert prod_prov.get_last_timestamp("STUDY1", stream) == datetime(
            2026, 3, 10, 10, 0, tzinfo=UTC
        )
        assert "1001" in staging_prov.get_sdtm_lineage("STUDY1", stream)["sdtm_lineage"]
        assert "2002" not in staging_prov.get_sdtm_lineage("STUDY1", stream)["sdtm_lineage"]
        assert "2002" in prod_prov.get_sdtm_lineage("STUDY1", stream)["sdtm_lineage"]
        assert "1001" not in prod_prov.get_sdtm_lineage("STUDY1", stream)["sdtm_lineage"]

    # 4. Non-incremental SDTM export with explicit ledger_path also isolates lineage per profile
    custom_sdtm_ledger = tmp_path / "sdtm_only" / "lineage.json"
    export_to_duckdb_by_form(
        staging_sdk,
        "STUDY1",
        str(tmp_path / "staging_sdtm_only.duckdb"),
        incremental=False,
        as_sdtm=True,
        mask_phi=False,
        ledger_path=custom_sdtm_ledger,
    )
    export_to_duckdb_by_form(
        prod_sdk,
        "STUDY1",
        str(tmp_path / "prod_sdtm_only.duckdb"),
        incremental=False,
        as_sdtm=True,
        mask_phi=False,
        ledger_path=custom_sdtm_ledger,
    )
    staging_sdtm_file = tmp_path / "sdtm_only" / "profiles" / "staging" / "lineage.json"
    prod_sdtm_file = tmp_path / "sdtm_only" / "profiles" / "prod" / "lineage.json"
    assert staging_sdtm_file.exists()
    assert prod_sdtm_file.exists()
    assert not custom_sdtm_ledger.exists()
    assert (
        "1001"
        in FileStateProvider(staging_sdtm_file).get_sdtm_lineage("STUDY1", "domain:AE")[
            "sdtm_lineage"
        ]
    )
    assert (
        "2002"
        not in FileStateProvider(staging_sdtm_file).get_sdtm_lineage("STUDY1", "domain:AE")[
            "sdtm_lineage"
        ]
    )
    assert (
        "2002"
        in FileStateProvider(prod_sdtm_file).get_sdtm_lineage("STUDY1", "domain:AE")["sdtm_lineage"]
    )
    assert (
        "1001"
        not in FileStateProvider(prod_sdtm_file).get_sdtm_lineage("STUDY1", "domain:AE")[
            "sdtm_lineage"
        ]
    )


@pytest.mark.asyncio
async def test_multiform_async_exports_isolate_checkpoints_and_sdtm_lineage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Async DuckDB, SQL, and Hive Parquet by-form exports isolate checkpoints & SDTM lineage."""
    home_dir = _configure_isolated_home(monkeypatch, tmp_path)
    forms = [_make_form()]
    variables = _make_variables()

    staging_sdk = AsyncImednetSDK.from_profile(
        "staging",
        api_key="staging_api_key",  # pragma: allowlist secret
        security_key="staging_sec_key",  # pragma: allowlist secret
    )
    _attach_async_study_data(
        staging_sdk,
        forms=forms,
        variables=variables,
        records=[_make_record(3001, date_modified="2026-02-15T10:00:00Z")],
    )

    prod_sdk = AsyncImednetSDK.from_profile(
        "prod",
        api_key="prod_api_key",  # pragma: allowlist secret
        security_key="prod_sec_key",  # pragma: allowlist secret
    )
    _attach_async_study_data(
        prod_sdk,
        forms=forms,
        variables=variables,
        records=[_make_record(4002, date_modified="2026-03-15T10:00:00Z")],
    )

    await async_export_to_duckdb_by_form(
        staging_sdk,
        "STUDY1",
        str(tmp_path / "async_staging.duckdb"),
        incremental=True,
        as_sdtm=True,
        mask_phi=False,
    )
    await async_export_to_duckdb_by_form(
        prod_sdk,
        "STUDY1",
        str(tmp_path / "async_prod.duckdb"),
        incremental=True,
        as_sdtm=True,
        mask_phi=False,
    )

    await async_export_to_sql_by_form(
        staging_sdk,
        "STUDY1",
        f"sqlite:///{tmp_path / 'async_staging.db'}",
        incremental=True,
        as_sdtm=True,
        mask_phi=False,
    )
    await async_export_to_sql_by_form(
        prod_sdk,
        "STUDY1",
        f"sqlite:///{tmp_path / 'async_prod.db'}",
        incremental=True,
        as_sdtm=True,
        mask_phi=False,
    )

    await async_export_to_hive_parquet(
        staging_sdk,
        "STUDY1",
        str(tmp_path / "async_hive_staging"),
        incremental=True,
        as_sdtm=True,
        mask_phi=False,
    )
    await async_export_to_hive_parquet(
        prod_sdk,
        "STUDY1",
        str(tmp_path / "async_hive_prod"),
        incremental=True,
        as_sdtm=True,
        mask_phi=False,
    )

    staging_ledger = home_dir / ".imednet" / "profiles" / "staging" / "pipeline_ledger.json"
    prod_ledger = home_dir / ".imednet" / "profiles" / "prod" / "pipeline_ledger.json"
    global_ledger = home_dir / ".imednet" / "pipeline_ledger.json"

    assert staging_ledger.exists()
    assert prod_ledger.exists()
    assert not global_ledger.exists()

    staging_prov = FileStateProvider(staging_ledger)
    prod_prov = FileStateProvider(prod_ledger)
    for stream in ("duckdb_AE", "sql_AE", "hive_parquet_AE"):
        assert staging_prov.get_last_timestamp("STUDY1", stream) == datetime(
            2026, 2, 15, 10, 0, tzinfo=UTC
        )
        assert prod_prov.get_last_timestamp("STUDY1", stream) == datetime(
            2026, 3, 15, 10, 0, tzinfo=UTC
        )
        assert "3001" in staging_prov.get_sdtm_lineage("STUDY1", stream)["sdtm_lineage"]
        assert "4002" in prod_prov.get_sdtm_lineage("STUDY1", stream)["sdtm_lineage"]


# ---------------------------------------------------------------------------
# 4. _run_tabular_via_async_prefetch profile watermark resolution
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_tabular_via_async_prefetch_reads_profile_ledger_watermark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_run_tabular_via_async_prefetch binds governance context and reads profile watermarks."""
    home_dir = _configure_isolated_home(monkeypatch, tmp_path)

    global_ts = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    staging_ts = datetime(2026, 2, 20, 12, 0, tzinfo=UTC)
    prod_ts = datetime(2026, 3, 25, 18, 0, tzinfo=UTC)

    FileStateProvider(home_dir / ".imednet" / "pipeline_ledger.json").set_last_timestamp(
        "STUDY1", "csv", global_ts
    )
    FileStateProvider(profile="staging").set_last_timestamp("STUDY1", "csv", staging_ts)
    FileStateProvider(profile="prod").set_last_timestamp("STUDY1", "csv", prod_ts)

    observed_watermarks: list[datetime | None] = []
    observed_profiles_in_tabular: list[str | None] = []

    async def _fake_prefetch_records(
        sdk: Any,
        study_key: str,
        *,
        watermark: datetime | None,
        record_filter: Any,
        record_data_filter: Any,
        exclude_deleted_upstream: bool,
    ) -> list[Any]:
        _ = (sdk, study_key, record_filter, record_data_filter, exclude_deleted_upstream)
        observed_watermarks.append(watermark)
        return []

    monkeypatch.setattr(dispatcher_mod, "_prefetch_filtered_records", _fake_prefetch_records)

    def _dummy_tabular(
        prefetched_sdk: Any, study_key: str, **kwargs: Any
    ) -> tuple[str, str | None]:
        _ = (prefetched_sdk, kwargs)
        observed_profiles_in_tabular.append(get_profile_context())
        return study_key, get_profile_context()

    staging_sdk = AsyncImednetSDK.from_profile(
        "staging",
        api_key="staging_api_key",  # pragma: allowlist secret
        security_key="staging_sec_key",  # pragma: allowlist secret
    )
    _attach_async_study_data(staging_sdk, forms=[], variables=[], records=[])
    prod_sdk = AsyncImednetSDK.from_profile(
        "prod",
        api_key="prod_api_key",  # pragma: allowlist secret
        security_key="prod_sec_key",  # pragma: allowlist secret
    )
    _attach_async_study_data(prod_sdk, forms=[], variables=[], records=[])

    res_staging = await dispatcher_mod._run_tabular_via_async_prefetch(
        _dummy_tabular,
        staging_sdk,
        "STUDY1",
        config=None,
        kwargs={"incremental": True},
        target="csv",
    )
    res_prod = await dispatcher_mod._run_tabular_via_async_prefetch(
        _dummy_tabular,
        prod_sdk,
        "STUDY1",
        config=None,
        kwargs={"incremental": True},
        target="csv",
    )

    assert res_staging == ("STUDY1", "staging")
    assert res_prod == ("STUDY1", "prod")
    assert observed_watermarks == [staging_ts, prod_ts]
    assert observed_profiles_in_tabular == ["staging", "prod"]

    # Explicit state_provider override is preserved
    explicit_path = tmp_path / "prefetch_explicit.json"
    explicit_ts = datetime(2026, 4, 10, 6, 0, tzinfo=UTC)
    explicit_prov = FileStateProvider(explicit_path)
    explicit_prov.set_last_timestamp("STUDY1", "csv", explicit_ts)

    await dispatcher_mod._run_tabular_via_async_prefetch(
        _dummy_tabular,
        staging_sdk,
        "STUDY1",
        config=None,
        kwargs={"incremental": True, "state_provider": explicit_prov},
        target="csv",
    )
    assert observed_watermarks[-1] == explicit_ts


# ---------------------------------------------------------------------------
# 5. _resolve_lineage_target profile forwarding & cache key isolation
# ---------------------------------------------------------------------------


def test_resolve_lineage_target_isolates_cached_provider_across_profiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reusing a sink across active profiles never returns a stale cached ledger provider."""
    _configure_isolated_home(monkeypatch, tmp_path)
    base_ledger = tmp_path / "lineage_cache" / "pipeline_ledger.json"
    cfg = SinkConfig(
        study_key="STUDY1",
        stream_name="ae_stream",
        ledger_path=base_ledger,
        as_sdtm=True,
    )
    sink = _MemorySyncSink(cfg)

    with profile_context("staging"):
        prov_staging_1, *_ = _resolve_lineage_target(sink)
        prov_staging_2, *_ = _resolve_lineage_target(sink)

    assert isinstance(prov_staging_1, FileStateProvider)
    assert prov_staging_1 is prov_staging_2
    assert prov_staging_1.profile == "staging"
    assert prov_staging_1.ledger_path == (
        tmp_path / "lineage_cache" / "profiles" / "staging" / "pipeline_ledger.json"
    )
    assert getattr(sink, "_cached_ledger_provider") == (
        (str(base_ledger), "staging"),
        prov_staging_1,
    )

    with profile_context("prod"):
        prov_prod, *_ = _resolve_lineage_target(sink)

    assert isinstance(prov_prod, FileStateProvider)
    assert prov_prod is not prov_staging_1
    assert prov_prod.profile == "prod"
    assert prov_prod.ledger_path == (
        tmp_path / "lineage_cache" / "profiles" / "prod" / "pipeline_ledger.json"
    )
    assert getattr(sink, "_cached_ledger_provider") == (
        (str(base_ledger), "prod"),
        prov_prod,
    )

    with profile_context(None):
        prov_none, *_ = _resolve_lineage_target(sink)

    assert isinstance(prov_none, FileStateProvider)
    assert prov_none is not prov_prod
    assert prov_none.profile is None
    assert prov_none.ledger_path == base_ledger
    assert getattr(sink, "_cached_ledger_provider") == (
        (str(base_ledger), None),
        prov_none,
    )

    # Confirm persisted ledger files stay isolated when writing lineage
    prov_staging_1.record_sdtm_lineage("STUDY1", "ae_stream", {"1": {"seq_val": 1}}, {"AE": 1})
    prov_prod.record_sdtm_lineage("STUDY1", "ae_stream", {"2": {"seq_val": 1}}, {"AE": 1})
    staging_reloaded = FileStateProvider(prov_staging_1.ledger_path).get_sdtm_lineage(
        "STUDY1", "ae_stream"
    )
    prod_reloaded = FileStateProvider(prov_prod.ledger_path).get_sdtm_lineage("STUDY1", "ae_stream")
    assert "1" in staging_reloaded["sdtm_lineage"]
    assert "2" not in staging_reloaded["sdtm_lineage"]
    assert "2" in prod_reloaded["sdtm_lineage"]
    assert "1" not in prod_reloaded["sdtm_lineage"]


# ---------------------------------------------------------------------------
# 6. Explicit state_profile override & extract_sdk_profile fallback
# ---------------------------------------------------------------------------


def test_run_streaming_export_state_profile_override_and_sdk_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run_streaming_export forwards explicit state_profile and falls back to SDK profile."""
    home_dir = _configure_isolated_home(monkeypatch, tmp_path)

    staging_sdk = ImednetSDK.from_profile(
        "staging",
        api_key="staging_api_key",  # pragma: allowlist secret
        security_key="staging_sec_key",  # pragma: allowlist secret
    )
    unprofiled_sdk = ImednetSDK(
        api_key="raw_api_key",  # pragma: allowlist secret
        security_key="raw_sec_key",  # pragma: allowlist secret
        base_url="https://raw.example.invalid/api/v1/edc",
    )

    def _source_for(ts: str, rec_id: int) -> Any:
        def _src(_watermark: datetime | None, _exclude_deleted: bool) -> Iterator[Record]:
            yield _make_record(rec_id, date_modified=ts)

        return _src

    cfg = SinkConfig(study_key="STUDY1", incremental=True, stream_name="override_stream")

    # 1. Explicit state_profile overrides a profile-bound SDK
    assert (
        run_streaming_export(
            staging_sdk,
            "STUDY1",
            _MemorySyncSink(cfg),
            cfg,
            state_profile="imednet_uat",
            records_source=_source_for("2026-06-01T10:00:00Z", 501),
        )
        == 1
    )
    uat_ledger = home_dir / ".imednet" / "profiles" / "imednet_uat" / "pipeline_ledger.json"
    staging_ledger = home_dir / ".imednet" / "profiles" / "staging" / "pipeline_ledger.json"
    assert uat_ledger.exists()
    assert not staging_ledger.exists()
    assert FileStateProvider(uat_ledger).get_last_timestamp(
        "STUDY1", "override_stream"
    ) == datetime(2026, 6, 1, 10, 0, tzinfo=UTC)

    # 2. state_profile=None falls back to extract_sdk_profile(gov_sdk)
    assert (
        run_streaming_export(
            staging_sdk,
            "STUDY1",
            _MemorySyncSink(cfg),
            cfg,
            state_profile=None,
            records_source=_source_for("2026-06-02T11:00:00Z", 502),
        )
        == 1
    )
    assert staging_ledger.exists()
    assert FileStateProvider(staging_ledger).get_last_timestamp(
        "STUDY1", "override_stream"
    ) == datetime(2026, 6, 2, 11, 0, tzinfo=UTC)

    # 3. Explicit state_profile forwards to airflow provider factory
    captured_profiles: list[str | None] = []
    real_get_state_provider = get_state_provider

    def _spy_get_state_provider(
        ledger_path: str | Path | None = None,
        *,
        provider_name: str | None = None,
        profile: str | None = None,
    ) -> Any:
        captured_profiles.append(profile)
        return real_get_state_provider(
            ledger_path=tmp_path / f"airflow_spy_{len(captured_profiles)}.json",
            provider_name="file",
            profile=profile,
        )

    monkeypatch.setattr(
        "imednet.integrations.sink_base.get_state_provider", _spy_get_state_provider
    )
    assert (
        run_streaming_export(
            unprofiled_sdk,
            "STUDY1",
            _MemorySyncSink(cfg),
            cfg,
            default_provider_name="airflow",
            state_profile="imednet_uat",
            records_source=_source_for("2026-06-03T12:00:00Z", 503),
        )
        == 1
    )
    assert captured_profiles == ["imednet_uat"]


@pytest.mark.asyncio
async def test_async_run_streaming_export_state_profile_override_and_sdk_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """async_run_streaming_export honors explicit state_profile and falls back to SDK profile."""
    home_dir = _configure_isolated_home(monkeypatch, tmp_path)

    staging_sdk = AsyncImednetSDK.from_profile(
        "staging",
        api_key="staging_api_key",  # pragma: allowlist secret
        security_key="staging_sec_key",  # pragma: allowlist secret
    )

    def _async_source(ts: str, rec_id: int) -> Any:
        async def _src(
            _watermark: datetime | None, _exclude_deleted: bool
        ) -> AsyncIterator[Record]:
            yield _make_record(rec_id, date_modified=ts)

        return _src

    cfg = SinkConfig(study_key="STUDY1", incremental=True, stream_name="async_override_stream")

    # Explicit state_profile takes precedence over SDK profile
    assert (
        await async_run_streaming_export(
            staging_sdk,
            "STUDY1",
            _MemoryAsyncSink(cfg),
            cfg,
            state_profile="imednet_uat",
            records_source=_async_source("2026-06-04T10:00:00Z", 601),
        )
        == 1
    )
    uat_ledger = home_dir / ".imednet" / "profiles" / "imednet_uat" / "pipeline_ledger.json"
    staging_ledger = home_dir / ".imednet" / "profiles" / "staging" / "pipeline_ledger.json"
    assert uat_ledger.exists()
    assert not staging_ledger.exists()
    assert FileStateProvider(uat_ledger).get_last_timestamp(
        "STUDY1", "async_override_stream"
    ) == datetime(2026, 6, 4, 10, 0, tzinfo=UTC)

    # Omitting state_profile (or None) preserves extract_sdk_profile(gov_sdk) fallback
    assert (
        await async_run_streaming_export(
            staging_sdk,
            "STUDY1",
            _MemoryAsyncSink(cfg),
            cfg,
            state_profile=None,
            records_source=_async_source("2026-06-05T11:00:00Z", 602),
        )
        == 1
    )
    assert staging_ledger.exists()
    assert FileStateProvider(staging_ledger).get_last_timestamp(
        "STUDY1", "async_override_stream"
    ) == datetime(2026, 6, 5, 11, 0, tzinfo=UTC)
