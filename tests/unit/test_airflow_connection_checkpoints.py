"""Unit tests for connection-scoped Airflow Variable profiles and default stream names."""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from tests.utils.airflow_mocks import setup_dummy_airflow

from imednet.integrations.sink_base import ExportSink, SinkConfig
from imednet.models.records import Record
from imednet.spi.utils import validate_partition_key
from imednet_workflows._store_paths import validate_profile_name
from imednet_workflows.state_ledger import AirflowStateProvider


@pytest.fixture(autouse=True, scope="module")
def _isolate_provider_modules():
    """Prevent dummy Airflow subclasses from leaking into or out of this module."""
    for mod in list(sys.modules):
        if mod.startswith(("apache_airflow_providers_imednet", "airflow.providers.imednet")):
            sys.modules.pop(mod, None)
    yield
    for mod in list(sys.modules):
        if mod.startswith(("apache_airflow_providers_imednet", "airflow.providers.imednet")):
            sys.modules.pop(mod, None)


@pytest.fixture(autouse=True)
def _setup_airflow(monkeypatch: pytest.MonkeyPatch) -> None:
    """Install lightweight dummy Airflow modules for unit testing."""
    setup_dummy_airflow(monkeypatch)


def _make_record(record_id: int, *, date_modified: str, study_key: str = "STUDY1") -> Record:
    return Record.model_validate(
        {
            "studyKey": study_key,
            "formId": 10,
            "formKey": "AE",
            "recordId": record_id,
            "recordOid": f"REC-{record_id}",
            "subjectKey": "SUBJ-001",
            "subjectOid": "SUBJ-OID-001",
            "siteName": "SITE01",
            "dateCreated": date_modified,
            "dateModified": date_modified,
            "deleted": False,
            "recordData": {"AETERM": f"Event {record_id}"},
        }
    )


class _RecordingSyncSink(ExportSink):
    """Minimal synchronous sink for testing Airflow sink streaming export isolation."""

    def __init__(self, config: SinkConfig) -> None:
        super().__init__(config)
        self.written: list[Any] = []

    def write_batch(self, records: Any, *, batch_id: str) -> int:
        _ = batch_id
        batch = list(records)
        self.written.extend(batch)
        return len(batch)

    def flush(self) -> None:
        return None

    def close(self) -> None:
        return None


def test_resolve_connection_profile_defaults_sanitization_and_collision_resistance() -> None:
    """resolve_connection_profile preserves default conn_id and avoids sanitization collisions."""
    from apache_airflow_providers_imednet.operators import _stream_naming

    # Default / blank / unset return None for zero-migration backward compatibility
    for raw_conn in (None, "", "   ", "imednet_default", "  imednet_default  "):
        op = SimpleNamespace(imednet_conn_id=raw_conn)
        assert _stream_naming.resolve_connection_profile(op) is None
    assert _stream_naming.resolve_connection_profile(SimpleNamespace()) is None

    # Clean non-default identifiers stay human-readable and pass partition/profile validation
    uat_profile = _stream_naming.resolve_connection_profile(
        SimpleNamespace(imednet_conn_id="imednet_uat")
    )
    assert uat_profile == "imednet_uat"
    validate_partition_key(uat_profile)
    validate_profile_name(uat_profile)

    # Special characters & punctuation collisions produce distinct, deterministic, safe profiles
    collision_inputs = [
        "sponsor/uat.1",
        "sponsor_uat_1",
        "a/b",
        "a_b",
        "a.b",
        "a__b",
        "../escape",
        "..",
        ".",
        "///",
        "C:\\secret",
        "uat\x00prod",
        "x" * 70 + "1",
        "x" * 70 + "2",
    ]
    derived: dict[str, str] = {}
    for conn_id in collision_inputs:
        prof = _stream_naming.resolve_connection_profile(SimpleNamespace(imednet_conn_id=conn_id))
        assert prof is not None
        assert prof == _stream_naming.resolve_connection_profile(
            SimpleNamespace(imednet_conn_id=conn_id)
        )
        assert len(prof) <= 64
        validate_partition_key(prof)
        validate_profile_name(prof)
        derived[conn_id] = prof

    # Every distinct input must produce a distinct profile
    assert len(set(derived.values())) == len(collision_inputs)
    assert derived["sponsor_uat_1"] == "sponsor_uat_1"
    assert derived["sponsor/uat.1"].startswith("sponsor_uat_1_")
    assert derived["a_b"] == "a_b"
    assert derived["a/b"].startswith("a_b_")

    # Secrets and URI credentials must never appear in derived profile
    secret_uri_conn = "https://alice:topsecretpw@edc.example.invalid/v1"  # pragma: allowlist secret
    secret_profile = _stream_naming.resolve_connection_profile(
        SimpleNamespace(imednet_conn_id=secret_uri_conn)
    )
    assert secret_profile is not None
    assert "topsecretpw" not in secret_profile
    assert "alice" not in secret_profile
    validate_partition_key(secret_profile)


def test_build_default_airflow_stream_name_scopes_non_default_connections() -> None:
    """Default stream names stay unchanged for imednet_default and isolate non-default conn_ids."""
    from apache_airflow_providers_imednet.operators import _stream_naming

    def _make_op(conn_id: str | None = None, **extra: Any) -> Any:
        attrs: dict[str, Any] = {
            "task_id": "export_records",
            "dag_id": "clinical_dag",
            "output_path": "/tmp/records.csv",
            "_get_runtime_export_kwargs": dict,
            "_resolve_destination_connection": lambda _dest: {},
        }
        if conn_id is not None:
            attrs["imednet_conn_id"] = conn_id
        attrs.update(extra)
        return SimpleNamespace(**attrs)

    legacy_no_attr = _stream_naming.build_default_airflow_stream_name(_make_op(), "csv")
    default_conn = _stream_naming.build_default_airflow_stream_name(
        _make_op("imednet_default"), "csv"
    )
    assert default_conn == legacy_no_attr
    assert "conn_" not in default_conn

    uat_stream = _stream_naming.build_default_airflow_stream_name(_make_op("imednet_uat"), "csv")
    prod_stream = _stream_naming.build_default_airflow_stream_name(_make_op("imednet_prod"), "csv")
    assert uat_stream != default_conn
    assert prod_stream != default_conn
    assert uat_stream != prod_stream
    assert uat_stream == _stream_naming.build_default_airflow_stream_name(
        _make_op("imednet_uat"), "csv"
    )

    # Sink prefix and punctuation collision pairs remain distinct
    slash_sink = _stream_naming.build_default_airflow_stream_name(
        _make_op("sponsor/uat.1"), "snowflake", sink_prefix=True
    )
    underscore_sink = _stream_naming.build_default_airflow_stream_name(
        _make_op("sponsor_uat_1"), "snowflake", sink_prefix=True
    )
    assert slash_sink.startswith("airflow_snowflake_conn_")
    assert underscore_sink.startswith("airflow_snowflake_conn_")
    assert slash_sink != underscore_sink

    # Shard discriminator remains trailing suffix for non-default connections
    sharded = _stream_naming.build_default_airflow_stream_name(
        _make_op("imednet_uat"),
        "csv",
        runtime_kwargs={"form_key": "AE"},
    )
    assert "_conn_imednet_uat_" in sharded
    assert "_shard_" in sharded
    assert sharded.rsplit("_shard_", 1)[1]


def test_tabular_export_scopes_airflow_state_provider_and_variable_keys(tmp_path: Path) -> None:
    """_build_tabular_kwargs isolates AirflowStateProvider profiles per non-default connection."""
    from apache_airflow_providers_imednet.operators.export import ImednetExportOperator

    op_default = ImednetExportOperator(
        task_id="export_ae",
        study_key="STUDY1",
        destination="csv",
        output_path=str(tmp_path / "ae.csv"),
        incremental=True,
    )
    op_uat = ImednetExportOperator(
        task_id="export_ae",
        study_key="STUDY1",
        destination="csv",
        output_path=str(tmp_path / "ae.csv"),
        incremental=True,
        imednet_conn_id="imednet_uat",
    )
    op_special = ImednetExportOperator(
        task_id="export_ae",
        study_key="STUDY1",
        destination="csv",
        output_path=str(tmp_path / "ae.csv"),
        incremental=True,
        imednet_conn_id="sponsor/uat.1",
    )

    default_kw = op_default._build_tabular_kwargs({}, dest="csv")
    uat_kw = op_uat._build_tabular_kwargs({}, dest="csv")
    special_kw = op_special._build_tabular_kwargs({}, dest="csv")

    default_prov = default_kw["state_provider"]
    uat_prov = uat_kw["state_provider"]
    special_prov = special_kw["state_provider"]

    assert isinstance(default_prov, AirflowStateProvider)
    assert isinstance(uat_prov, AirflowStateProvider)
    assert isinstance(special_prov, AirflowStateProvider)

    # Backward-compatible default key vs profile-partitioned non-default keys
    assert default_prov.profile is None
    assert default_prov._get_study_variable_key("STUDY1") == "imednet_state:STUDY1"

    assert uat_prov.profile == "imednet_uat"
    assert uat_prov._get_study_variable_key("STUDY1") == "imednet_state:imednet_uat:STUDY1"

    assert special_prov.profile is not None
    assert special_prov.profile.startswith("sponsor_uat_1_")
    assert special_prov._get_study_variable_key("STUDY1") == (
        f"imednet_state:{special_prov.profile}:STUDY1"
    )

    # Stream names are also distinct across connections
    assert len({default_kw["stream_name"], uat_kw["stream_name"], special_kw["stream_name"]}) == 3

    # Explicit state_provider is preserved untouched, while default stream_name is still scoped
    explicit_prov = MagicMock()
    op_explicit = ImednetExportOperator(
        task_id="export_ae",
        study_key="STUDY1",
        destination="csv",
        output_path=str(tmp_path / "ae.csv"),
        incremental=True,
        imednet_conn_id="imednet_uat",
        state_provider=explicit_prov,
    )
    explicit_kw = op_explicit._build_tabular_kwargs({}, dest="csv")
    assert explicit_kw["state_provider"] is explicit_prov
    assert "_conn_imednet_uat_" in explicit_kw["stream_name"]


def test_sink_streaming_export_isolates_airflow_variable_profiles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sink execute path forwards connection profile to run_streaming_export and AirflowStateProvider."""
    # In-memory Airflow SDK Variable store backing real AirflowStateProvider transactions
    import json
    from types import ModuleType

    from apache_airflow_providers_imednet.operators import export as export_ops
    from apache_airflow_providers_imednet.operators.export import ImednetExportOperator

    var_store: dict[str, str] = {}

    class _FakeSdkVariable:
        @staticmethod
        def get(key: str, default: Any = None, deserialize_json: bool = False) -> Any:
            if key not in var_store:
                return default
            raw = var_store[key]
            return json.loads(raw) if deserialize_json else raw

        @staticmethod
        def set(
            key: str,
            value: Any,
            description: str | None = None,
            serialize_json: bool = False,
        ) -> None:
            _ = description
            var_store[key] = json.dumps(value) if serialize_json else str(value)

        @staticmethod
        def delete(key: str) -> None:
            var_store.pop(key, None)

    sdk_mod = ModuleType("airflow.sdk")
    sdk_mod.Variable = _FakeSdkVariable  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "airflow.sdk", sdk_mod)
    monkeypatch.setattr(AirflowStateProvider, "_airflow_available", staticmethod(lambda: True))
    monkeypatch.setattr(
        AirflowStateProvider, "_has_active_task_sdk_comms", staticmethod(lambda: True)
    )
    monkeypatch.setattr(
        AirflowStateProvider,
        "_list_variable_keys",
        lambda _self, prefix: [k for k in var_store if k.startswith(prefix)],
    )

    def _run_sink_for(
        conn_id: str,
        *,
        record_id: int,
        ts: str,
        stream_name: str | None = None,
    ) -> tuple[str, list[str]]:
        rec = _make_record(record_id, date_modified=ts)
        sdk = MagicMock()
        sdk.records.list.side_effect = lambda **_kw: [rec]
        sdk.records.iter_pages.side_effect = lambda **_kw: iter([[rec]])
        sdk.get_records.side_effect = lambda *_a, **_kw: [rec]
        hook_inst = MagicMock(
            get_sdk_client=MagicMock(return_value=sdk),
            get_base_url=MagicMock(return_value="https://edc.example.invalid"),
        )
        monkeypatch.setattr(export_ops, "ImednetHook", MagicMock(return_value=hook_inst))

        captured_streams: list[str] = []
        op = ImednetExportOperator(
            task_id="export_sf",
            study_key="STUDY1",
            destination="snowflake",
            incremental=True,
            stream_name=stream_name,
            imednet_conn_id=conn_id,
        )
        monkeypatch.setattr(
            op,
            "_resolve_sink",
            lambda cfg, sdk=None: _RecordingSyncSink(cfg),
        )
        before_keys = set(var_store)
        op.execute({"dag_id": "clin_dag"})
        new_keys = sorted(set(var_store) - before_keys)
        captured_streams.append(
            op._default_airflow_stream_name(
                "snowflake", sink_prefix=True, context={"dag_id": "clin_dag"}
            )
        )
        return captured_streams[0], new_keys

    default_stream, default_keys = _run_sink_for(
        "imednet_default", record_id=1, ts="2026-02-01T10:00:00Z"
    )
    uat_stream, uat_keys = _run_sink_for("imednet_uat", record_id=2, ts="2026-03-01T10:00:00Z")
    special_stream, special_keys = _run_sink_for(
        "sponsor/uat.1", record_id=3, ts="2026-04-01T10:00:00Z"
    )

    assert default_keys == ["imednet_state:STUDY1"]
    assert uat_keys == ["imednet_state:imednet_uat:STUDY1"]
    assert len(special_keys) == 1
    assert special_keys[0].startswith("imednet_state:sponsor_uat_1_")
    assert special_keys[0].endswith(":STUDY1")
    assert len({default_stream, uat_stream, special_stream}) == 3

    # Verify each connection's AirflowStateProvider reads back its own independent watermark
    assert AirflowStateProvider().get_last_timestamp("STUDY1", default_stream) == datetime(
        2026, 2, 1, 10, 0, tzinfo=UTC
    )
    assert AirflowStateProvider(profile="imednet_uat").get_last_timestamp(
        "STUDY1", uat_stream
    ) == datetime(2026, 3, 1, 10, 0, tzinfo=UTC)

    # Explicit shared stream_name across two non-default connections still isolates Variables
    _, explicit_prod_keys = _run_sink_for(
        "imednet_prod",
        record_id=4,
        ts="2026-05-01T10:00:00Z",
        stream_name="daily_records",
    )
    assert explicit_prod_keys == ["imednet_state:imednet_prod:STUDY1"]
    assert AirflowStateProvider(profile="imednet_prod").get_last_timestamp(
        "STUDY1", "daily_records"
    ) == datetime(2026, 5, 1, 10, 0, tzinfo=UTC)
    assert (
        AirflowStateProvider(profile="imednet_uat").get_last_timestamp("STUDY1", "daily_records")
        is None
    )


def test_seed_pre_upgrade_watermark_isolates_non_default_connections() -> None:
    """seed_pre_upgrade_watermark migrates imednet_default but never leaks to non-default conn_ids."""
    from apache_airflow_providers_imednet.operators import _stream_naming

    legacy_ts = datetime(2026, 1, 15, 8, 30, tzinfo=UTC)

    def _make_provider(streams: dict[str, dict[str, Any]]) -> MagicMock:
        prov = MagicMock()
        prov._load_study_state.return_value = (None, dict(streams))
        return prov

    # 1. Default connection still migrates legacy single-stream checkpoint
    default_op = SimpleNamespace(
        task_id="export_ae",
        dag_id="clin_dag",
        study_key="STUDY1",
        imednet_conn_id="imednet_default",
    )
    assert _stream_naming.pre_upgrade_candidate_streams(default_op, "csv") == [
        "csv_export_ae",
        "airflow_csv_export_ae",
    ]
    default_prov = _make_provider({"csv_export_ae": {"last_timestamp": legacy_ts}})
    seeded_default = _stream_naming.seed_pre_upgrade_watermark(
        default_op,
        dest="csv",
        scoped_stream="csv_clin_dag_export_ae_tmp_ae_csv",
        state_provider=default_prov,
        ledger_path=None,
        default_provider_name="airflow",
    )
    assert seeded_default == legacy_ts
    default_prov.set_last_timestamp.assert_called_once_with(
        "STUDY1",
        "csv_clin_dag_export_ae_tmp_ae_csv",
        legacy_ts,
        status="success",
    )

    # 2. Non-default connection skips legacy unscoped seeding even on a shared state_provider
    uat_op = SimpleNamespace(
        task_id="export_ae",
        dag_id="clin_dag",
        study_key="STUDY1",
        imednet_conn_id="imednet_uat",
    )
    assert _stream_naming.pre_upgrade_candidate_streams(uat_op, "csv") == []
    shared_prov = _make_provider({"csv_export_ae": {"last_timestamp": legacy_ts}})
    seeded_uat = _stream_naming.seed_pre_upgrade_watermark(
        uat_op,
        dest="csv",
        scoped_stream="csv_conn_imednet_uat_clin_dag_export_ae_tmp_ae_csv",
        state_provider=shared_prov,
        ledger_path=None,
        default_provider_name="airflow",
    )
    assert seeded_uat is None
    shared_prov._load_study_state.assert_not_called()
    shared_prov.set_last_timestamp.assert_not_called()

    # 3. Non-default connection also skips legacy by-form prefix seeding
    by_form_prov = _make_provider({"sql_by_form_export_ae_AE": {"last_timestamp": legacy_ts}})
    seeded_by_form = _stream_naming.seed_pre_upgrade_watermark(
        uat_op,
        dest="sql_by_form",
        scoped_stream="sql_by_form_conn_imednet_uat_clin_dag_export_ae_db",
        state_provider=by_form_prov,
        ledger_path=None,
        default_provider_name="airflow",
    )
    assert seeded_by_form is None
    by_form_prov.set_last_timestamp.assert_not_called()


def test_hook_sdk_profile_isolates_resolve_effective_profile_from_ambient_config_toml(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Hook-built SDKs isolate resolve_effective_profile from ambient config.toml active_profile."""
    import asyncio

    import airflow.sdk.bases.hook as hooks_base

    from apache_airflow_providers_imednet._connection_profile import derive_connection_profile
    from apache_airflow_providers_imednet.hooks import ImednetHook
    from imednet.spi.utils import extract_sdk_profile
    from imednet_workflows._store_paths import resolve_effective_profile

    config_path = tmp_path / "config.toml"
    config_path.write_text(
        'active_profile = "ambient_prod"\n\n'
        "[profiles.ambient_prod]\n"
        'base_url = "https://ambient.example.invalid"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("IMEDNET_CONFIG_FILE", str(config_path))
    monkeypatch.delenv("IMEDNET_PROFILE", raising=False)

    # Confirm ambient config.toml is active when no SDK profile is supplied
    assert resolve_effective_profile(None) == "ambient_prod"

    conn = SimpleNamespace(
        login="CONN_KEY",
        password="CONN_SEC",  # pragma: allowlist secret
        extra_dejson={"base_url": "https://uat.example.invalid"},
    )
    monkeypatch.setattr(hooks_base.BaseHook, "get_connection", classmethod(lambda cls, cid: conn))

    async def _aget_conn(cls: Any, cid: str) -> Any:
        _ = (cls, cid)
        return conn

    monkeypatch.setattr(
        hooks_base.BaseHook,
        "aget_connection",
        classmethod(_aget_conn),
        raising=False,
    )

    # Default connection preserves profile=None
    default_sdk = ImednetHook("imednet_default").get_conn()
    try:
        assert default_sdk.config.profile is None
        assert extract_sdk_profile(default_sdk) is None
    finally:
        default_sdk.close()

    # Non-default connection isolates resolve_effective_profile from ambient config.toml
    uat_sdk = ImednetHook("imednet_uat").get_conn()
    try:
        assert uat_sdk.config.profile == "imednet_uat"
        assert extract_sdk_profile(uat_sdk) == "imednet_uat"
        assert resolve_effective_profile(None, sdk=uat_sdk) == "imednet_uat"
    finally:
        uat_sdk.close()

    # Special-character non-default connection isolates both sync and async SDKs identically
    expected_special = derive_connection_profile("sponsor/uat.1")
    assert expected_special is not None
    assert expected_special.startswith("sponsor_uat_1_")

    special_hook = ImednetHook("sponsor/uat.1")
    special_sdk = special_hook.get_conn()
    try:
        assert special_sdk.config.profile == expected_special
        assert resolve_effective_profile(None, sdk=special_sdk) == expected_special
    finally:
        special_sdk.close()

    async def _check_async() -> None:
        async_sdk = await special_hook.get_async_conn()
        try:
            assert async_sdk.config.profile == expected_special
            assert extract_sdk_profile(async_sdk) == expected_special
            assert resolve_effective_profile(None, sdk=async_sdk) == expected_special
        finally:
            await async_sdk.aclose()

    asyncio.run(_check_async())


def test_export_operator_execute_prefers_sdk_profile_and_falls_back_for_mocked_sdk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ImednetExportOperator.execute prefers extract_sdk_profile(sdk) and falls back when omitted."""
    from apache_airflow_providers_imednet.operators import export as export_ops
    from apache_airflow_providers_imednet.operators.export import ImednetExportOperator
    from imednet.spi import sink_base

    captured_profiles: list[str | None] = []

    def _fake_run_streaming_export(
        sdk: Any,
        study_key: str,
        sink: Any,
        config: Any,
        **kwargs: Any,
    ) -> None:
        _ = (sdk, study_key, sink, config)
        captured_profiles.append(kwargs.get("state_profile"))

    monkeypatch.setattr(sink_base, "run_streaming_export", _fake_run_streaming_export)

    def _run_with_sdk(sdk: Any, *, conn_id: str) -> str | None:
        captured_profiles.clear()
        hook_inst = MagicMock(
            get_sdk_client=MagicMock(return_value=sdk),
            get_base_url=MagicMock(return_value="https://edc.example.invalid"),
        )
        monkeypatch.setattr(export_ops, "ImednetHook", MagicMock(return_value=hook_inst))
        op = ImednetExportOperator(
            task_id="export_sf",
            study_key="STUDY1",
            destination="snowflake",
            incremental=True,
            imednet_conn_id=conn_id,
        )
        monkeypatch.setattr(op, "_resolve_sink", lambda cfg, sdk=None: _RecordingSyncSink(cfg))
        op.execute({"dag_id": "clin_dag"})
        assert len(captured_profiles) == 1
        return captured_profiles[0]

    # 1. SDK carrying an explicit profile is preferred over connection-derived profile
    sdk_with_profile = SimpleNamespace(profile="sdk_owned_profile", close=lambda: None)
    assert _run_with_sdk(sdk_with_profile, conn_id="imednet_uat") == "sdk_owned_profile"

    # 2. Mocked SDK without profile falls back to _connection_checkpoint_profile()
    mocked_sdk = MagicMock()
    assert _run_with_sdk(mocked_sdk, conn_id="imednet_uat") == "imednet_uat"
    assert _run_with_sdk(mocked_sdk, conn_id="imednet_default") is None
