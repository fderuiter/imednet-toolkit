"""Unit tests for StudyTarget, multi-profile orchestration, and profile directory isolation."""

from __future__ import annotations

import json
import logging
import os
import stat
import sys
import types
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from imednet import StudyTarget as TopLevelStudyTarget
from imednet.constants import DEFAULT_BASE_URL
from imednet.core.context import (
    get_base_url_context,
    get_profile_context,
    get_security_key_context,
    get_study_context,
    profile_context,
)
from imednet.errors.validation import PathTraversalValidationError
from imednet.models.records import Record
from imednet.models.studies import Study
from imednet.models.study_config import StudyConfiguration
from imednet.models.triage import TriageItem
from imednet.orchestration import (
    AsyncMultiStudyOrchestrator,
    MultiStudyOrchestrator,
    StudyContextLogAdapter,
    StudyTarget,
    make_study_logger,
)
from imednet.utils.json_logging import _StdlibJsonFormatter
from imednet_workflows.cached_loader import CachedRecordsLoader
from imednet_workflows.config_version_control import ConfigVersionStore
from imednet_workflows.state_ledger import (
    AirflowStateProvider,
    FileStateProvider,
    StreamExecutionStatus,
)
from imednet_workflows.triage_store import TriageStore


def _make_sync_sdk(
    *,
    studies: list[str],
    base_url: str = DEFAULT_BASE_URL,
    security_key: str = "sec-key",  # pragma: allowlist secret
) -> MagicMock:
    """Create a mock synchronous SDK facade with explicit origin and study registry."""
    sdk = MagicMock()
    sdk._base_url = base_url
    sdk.base_url = base_url
    sdk._security_key = security_key
    sdk.config = MagicMock(base_url=base_url, security_key=security_key, simulation_mode=False)
    sdk.studies.list.return_value = [Study(study_key=s) for s in studies]
    return sdk


def _make_async_sdk(
    *,
    studies: list[str],
    base_url: str = DEFAULT_BASE_URL,
    security_key: str = "async-sec-key",  # pragma: allowlist secret
) -> MagicMock:
    """Create a mock asynchronous SDK facade with explicit origin and study registry."""
    sdk = MagicMock()
    sdk._base_url = base_url
    sdk.base_url = base_url
    sdk._security_key = security_key
    sdk.config = MagicMock(base_url=base_url, security_key=security_key, simulation_mode=False)
    sdk.studies.list = AsyncMock(return_value=[Study(study_key=s) for s in studies])
    return sdk


def test_study_target_immutable_validation_and_exports() -> None:
    """StudyTarget is immutable, re-exported at top level, and validates partition keys."""
    assert TopLevelStudyTarget is StudyTarget

    unprofiled = StudyTarget(study_key="STUDY-001")
    assert unprofiled.result_key == "STUDY-001"
    assert unprofiled.profile is None
    assert unprofiled.base_url is None

    profiled = StudyTarget(
        study_key="STUDY-001",
        profile="sponsor_a",
        base_url=DEFAULT_BASE_URL,
    )
    assert profiled.result_key == "sponsor_a:STUDY-001"

    with pytest.raises(FrozenInstanceError):
        profiled.profile = "sponsor_b"  # type: ignore[misc]

    for bad_profile in ("../escape", "..", ".", "a/b", "a\\b", "bad\x00name"):
        with pytest.raises(PathTraversalValidationError):
            StudyTarget(study_key="STUDY-001", profile=bad_profile)

    with pytest.raises(ValueError, match="study_key"):
        StudyTarget(study_key="   ")
    with pytest.raises(ValueError, match="profile"):
        StudyTarget(study_key="STUDY-001", profile="   ")
    with pytest.raises(ValueError, match="base_url"):
        StudyTarget(study_key="STUDY-001", profile="sponsor_a", base_url="   ")


def test_profile_context_nesting_and_validation() -> None:
    """profile_context isolates nested profile values and blocks path traversal."""
    assert get_profile_context() is None
    with profile_context("sponsor_a"):
        assert get_profile_context() == "sponsor_a"
        with profile_context("sponsor_b"):
            assert get_profile_context() == "sponsor_b"
        assert get_profile_context() == "sponsor_a"
    assert get_profile_context() is None

    with pytest.raises(PathTraversalValidationError):
        with profile_context("../escape"):
            pass


def test_sync_orchestrator_multi_profile_dispatch_and_context_isolation() -> None:
    """MultiStudyOrchestrator dispatches overlapping STUDY-001 across two profiles with isolated SDKs."""
    sdk_a = _make_sync_sdk(
        studies=["STUDY-001"],
        base_url=DEFAULT_BASE_URL,
        security_key="sponsor-a-secret",  # pragma: allowlist secret
    )
    sdk_b = _make_sync_sdk(
        studies=["STUDY-001"],
        base_url=DEFAULT_BASE_URL,
        security_key="sponsor-b-secret",  # pragma: allowlist secret
    )

    orchestrator = MultiStudyOrchestrator({"sponsor_a": sdk_a, "sponsor_b": sdk_b}, max_workers=2)
    observed: dict[str, dict[str, Any]] = {}

    def _worker(
        study_key: str,
        worker_sdk: Any,
        study_logger: StudyContextLogAdapter,
    ) -> dict[str, Any]:
        active_profile = get_profile_context()
        assert active_profile is not None
        assert get_study_context() == study_key
        assert study_logger.profile == active_profile
        assert study_logger.base_url == DEFAULT_BASE_URL
        observed[active_profile] = {
            "sdk": worker_sdk,
            "study_key": study_key,
            "base_url": get_base_url_context(),
            "security_key": get_security_key_context(),
        }
        return {"profile": active_profile, "study_key": study_key}

    results = orchestrator.execute_pipeline(_worker)

    assert set(results) == {"sponsor_a:STUDY-001", "sponsor_b:STUDY-001"}
    assert results["sponsor_a:STUDY-001"]["status"] == "SUCCESS"
    assert results["sponsor_a:STUDY-001"]["profile"] == "sponsor_a"
    assert results["sponsor_a:STUDY-001"]["base_url"] == DEFAULT_BASE_URL
    assert results["sponsor_b:STUDY-001"]["status"] == "SUCCESS"
    assert results["sponsor_b:STUDY-001"]["profile"] == "sponsor_b"
    assert results["sponsor_b:STUDY-001"]["base_url"] == DEFAULT_BASE_URL
    assert observed["sponsor_a"]["sdk"] is sdk_a
    assert observed["sponsor_b"]["sdk"] is sdk_b
    assert observed["sponsor_a"]["security_key"] == "sponsor-a-secret"  # pragma: allowlist secret
    assert observed["sponsor_b"]["security_key"] == "sponsor-b-secret"  # pragma: allowlist secret
    assert get_profile_context() is None


def test_sync_orchestrator_profile_resolver_with_explicit_targets() -> None:
    """MultiStudyOrchestrator supports lazy profile_resolver with explicit StudyTarget descriptors."""
    sdk_map = {
        "sponsor_a": _make_sync_sdk(studies=["STUDY-001"], base_url="https://a.imednetapi.com"),
        "sponsor_b": _make_sync_sdk(studies=["STUDY-001"], base_url="https://b.imednetapi.com"),
    }
    orchestrator = MultiStudyOrchestrator(profile_resolver=sdk_map.__getitem__, max_workers=2)
    targets = [
        StudyTarget(study_key="STUDY-001", profile="sponsor_a"),
        StudyTarget(study_key="STUDY-001", profile="sponsor_b"),
    ]

    def _worker(
        study_key: str,
        worker_sdk: Any,
        study_logger: StudyContextLogAdapter,
    ) -> str:
        profile = get_profile_context()
        assert profile is not None
        assert worker_sdk is sdk_map[profile]
        assert study_logger.profile == profile
        return f"{profile}:{study_key}"

    results = orchestrator.execute_pipeline(_worker, targets=targets)
    assert set(results) == {"sponsor_a:STUDY-001", "sponsor_b:STUDY-001"}
    assert results["sponsor_a:STUDY-001"]["base_url"] == "https://a.imednetapi.com"
    assert results["sponsor_b:STUDY-001"]["base_url"] == "https://b.imednetapi.com"


@pytest.mark.asyncio
async def test_async_orchestrator_multi_profile_dispatch_and_legacy_compat() -> None:
    """AsyncMultiStudyOrchestrator isolates multi-profile runs and preserves single-SDK result keys."""
    sdk_a = _make_async_sdk(studies=["STUDY-001"], base_url=DEFAULT_BASE_URL)
    sdk_b = _make_async_sdk(studies=["STUDY-001"], base_url=DEFAULT_BASE_URL)

    multi = AsyncMultiStudyOrchestrator(sdks={"sponsor_a": sdk_a, "sponsor_b": sdk_b})

    async def _async_worker(
        study_key: str,
        worker_sdk: Any,
        study_logger: StudyContextLogAdapter,
    ) -> tuple[str | None, Any]:
        return (get_profile_context(), worker_sdk is sdk_a, study_logger.base_url)

    multi_results = await multi.execute_pipeline(_async_worker)
    assert set(multi_results) == {"sponsor_a:STUDY-001", "sponsor_b:STUDY-001"}
    assert multi_results["sponsor_a:STUDY-001"]["data"] == ("sponsor_a", True, DEFAULT_BASE_URL)
    assert multi_results["sponsor_b:STUDY-001"]["data"] == ("sponsor_b", False, DEFAULT_BASE_URL)
    assert multi_results["sponsor_a:STUDY-001"]["profile"] == "sponsor_a"
    assert multi_results["sponsor_b:STUDY-001"]["profile"] == "sponsor_b"

    # Legacy single-SDK mode preserves study_key keys and omits profile/base_url metadata
    single = AsyncMultiStudyOrchestrator(sdk_a)
    single_results = await single.execute_pipeline(_async_worker)
    assert set(single_results) == {"STUDY-001"}
    assert "profile" not in single_results["STUDY-001"]
    assert "base_url" not in single_results["STUDY-001"]
    assert single_results["STUDY-001"]["data"] == (None, True, None)


def test_study_context_log_adapter_emits_profile_and_base_url_in_json_logs() -> None:
    """StudyContextLogAdapter injects profile and base_url when present and omits them when unset."""
    records: list[logging.LogRecord] = []

    class _CaptureHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    base_logger = logging.getLogger("tests.profile_json_logging")
    base_logger.handlers = [_CaptureHandler()]
    base_logger.setLevel(logging.INFO)
    base_logger.propagate = False

    profiled_adapter = StudyContextLogAdapter(
        base_logger,
        "STUDY-001",
        profile="sponsor_a",
        base_url=DEFAULT_BASE_URL,
    )
    legacy_adapter = StudyContextLogAdapter(base_logger, "STUDY-001")

    profiled_adapter.info("multi-profile message")
    legacy_adapter.info("legacy message")

    formatter = _StdlibJsonFormatter()
    profiled_payload = json.loads(formatter.format(records[0]))
    legacy_payload = json.loads(formatter.format(records[1]))

    assert profiled_payload["study_key"] == "STUDY-001"
    assert profiled_payload["profile"] == "sponsor_a"
    assert profiled_payload["base_url"] == DEFAULT_BASE_URL

    assert legacy_payload["study_key"] == "STUDY-001"
    assert "profile" not in legacy_payload
    assert "base_url" not in legacy_payload

    factory_adapter = make_study_logger("STUDY-001", profile="sponsor_b", base_url=DEFAULT_BASE_URL)
    assert factory_adapter.profile == "sponsor_b"
    assert factory_adapter.base_url == DEFAULT_BASE_URL


def test_file_state_provider_profile_isolation_and_permissions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FileStateProvider isolates watermarks, leases, and SDTM counters per profile with 0700 dirs."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("IMEDNET_WORKFLOW_LEDGER_PATH", raising=False)

    provider_a = FileStateProvider(profile="sponsor_a")
    provider_b = FileStateProvider(profile="sponsor_b")
    legacy_provider = FileStateProvider(tmp_path / ".imednet" / "pipeline_ledger.json")

    assert provider_a.ledger_path == (
        tmp_path / ".imednet" / "profiles" / "sponsor_a" / "pipeline_ledger.json"
    )
    assert provider_b.ledger_path == (
        tmp_path / ".imednet" / "profiles" / "sponsor_b" / "pipeline_ledger.json"
    )
    assert provider_a._lock_path != provider_b._lock_path

    ts_a = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
    ts_b = datetime(2026, 2, 20, 15, 30, tzinfo=UTC)
    ts_legacy = datetime(2025, 12, 1, 0, 0, tzinfo=UTC)

    provider_a.set_last_timestamp(
        "STUDY-001",
        "records",
        ts_a,
        metadata={"sdtm_seq_counters": {"AE": 10}},
    )
    provider_b.set_last_timestamp(
        "STUDY-001",
        "records",
        ts_b,
        metadata={"sdtm_seq_counters": {"AE": 99}},
    )
    legacy_provider.set_last_timestamp("STUDY-001", "records", ts_legacy)

    assert provider_a.get_last_timestamp("STUDY-001", "records") == ts_a
    assert provider_b.get_last_timestamp("STUDY-001", "records") == ts_b
    assert legacy_provider.get_last_timestamp("STUDY-001", "records") == ts_legacy
    assert provider_a.read_state().studies["STUDY-001"].streams["records"].metadata[
        "sdtm_seq_counters"
    ] == {"AE": 10}
    assert provider_b.read_state().studies["STUDY-001"].streams["records"].metadata[
        "sdtm_seq_counters"
    ] == {"AE": 99}

    # RUNNING lease in sponsor_a does not block sponsor_b
    with provider_a.transaction("STUDY-001", "subjects"):
        assert provider_a.get_last_status("STUDY-001", "subjects") == StreamExecutionStatus.RUNNING
        assert provider_b.get_last_status("STUDY-001", "subjects") is None
        with provider_b.transaction("STUDY-001", "subjects"):
            assert (
                provider_b.get_last_status("STUDY-001", "subjects") == StreamExecutionStatus.RUNNING
            )

    if os.name == "posix":
        mode = stat.S_IMODE(provider_a.ledger_path.parent.stat().st_mode)
        assert mode == 0o700

    # Ambient profile_context resolution
    with profile_context("sponsor_a"):
        ambient_provider = FileStateProvider()
        assert ambient_provider.ledger_path == provider_a.ledger_path

    with pytest.raises(PathTraversalValidationError):
        FileStateProvider(profile="../escape")


def test_airflow_state_provider_profile_key_partitioning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AirflowStateProvider partitions keys by profile and keeps legacy keys isolated."""
    store: dict[str, str] = {}

    class _FakeSdkVariable:
        @staticmethod
        def get(key: str, default: Any = None, deserialize_json: bool = False) -> Any:
            if key not in store:
                return default
            raw = store[key]
            return json.loads(raw) if deserialize_json else raw

        @staticmethod
        def set(
            key: str,
            value: Any,
            description: str | None = None,
            serialize_json: bool = False,
        ) -> None:
            _ = (description, serialize_json)
            store[key] = value if isinstance(value, str) else json.dumps(value)

        @staticmethod
        def delete(key: str) -> None:
            store.pop(key, None)

        @staticmethod
        def keys(prefix: str | None = None) -> list[str]:
            if not prefix:
                return sorted(store)
            return sorted(k for k in store if k.startswith(prefix))

    fake_airflow = types.ModuleType("airflow")
    fake_sdk = types.ModuleType("airflow.sdk")
    fake_sdk.Variable = _FakeSdkVariable  # type: ignore[attr-defined]
    fake_exec = types.ModuleType("airflow.sdk.execution_time")
    fake_runner = types.ModuleType("airflow.sdk.execution_time.task_runner")
    fake_runner.SUPERVISOR_COMMS = object()  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "airflow", fake_airflow)
    monkeypatch.setitem(sys.modules, "airflow.sdk", fake_sdk)
    monkeypatch.setitem(sys.modules, "airflow.sdk.execution_time", fake_exec)
    monkeypatch.setitem(sys.modules, "airflow.sdk.execution_time.task_runner", fake_runner)

    prov_a = AirflowStateProvider(profile="sponsor_a")
    prov_b = AirflowStateProvider(profile="sponsor_b")
    prov_legacy = AirflowStateProvider()

    assert prov_a._get_study_variable_key("STUDY-001") == "imednet_state:sponsor_a:STUDY-001"
    assert prov_b._get_study_variable_key("STUDY-001") == "imednet_state:sponsor_b:STUDY-001"
    assert prov_legacy._get_study_variable_key("STUDY-001") == "imednet_state:STUDY-001"

    ts_a = datetime(2026, 3, 1, 0, 0, tzinfo=UTC)
    ts_b = datetime(2026, 4, 1, 0, 0, tzinfo=UTC)
    ts_legacy = datetime(2025, 1, 1, 0, 0, tzinfo=UTC)

    prov_a.set_last_timestamp(
        "STUDY-001", "records", ts_a, metadata={"sdtm_seq_counters": {"DM": 1}}
    )
    prov_b.set_last_timestamp(
        "STUDY-001", "records", ts_b, metadata={"sdtm_seq_counters": {"DM": 2}}
    )
    prov_legacy.set_last_timestamp("STUDY-001", "records", ts_legacy)

    assert prov_a.get_last_timestamp("STUDY-001", "records") == ts_a
    assert prov_b.get_last_timestamp("STUDY-001", "records") == ts_b
    assert prov_legacy.get_last_timestamp("STUDY-001", "records") == ts_legacy

    # Legacy read_state() must not misinterpret profiled consolidated variables
    legacy_state = prov_legacy.read_state()
    assert set(legacy_state.studies) == {"STUDY-001"}
    assert legacy_state.studies["STUDY-001"].streams["records"].last_timestamp == ts_legacy

    state_a = prov_a.read_state()
    assert set(state_a.studies) == {"STUDY-001"}
    assert state_a.studies["STUDY-001"].streams["records"].metadata["sdtm_seq_counters"] == {
        "DM": 1
    }

    with pytest.raises(PathTraversalValidationError):
        AirflowStateProvider(profile="../escape")


def test_triage_store_profile_isolation_and_explicit_db_path_origin_scoping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TriageStore isolates profiles on the shared SaaS host and preserves origin scoping with db_path."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("IMEDNET_TRIAGE_DB_PATH", raising=False)
    monkeypatch.delenv("IMEDNET_BASE_URL", raising=False)

    store_a = TriageStore(profile="sponsor_a", base_url=DEFAULT_BASE_URL)
    store_b = TriageStore(profile="sponsor_b", base_url=DEFAULT_BASE_URL)

    assert store_a.db_path == (
        tmp_path
        / ".imednet"
        / "profiles"
        / "sponsor_a"
        / "edc.prod.imednetapi.com"
        / "triage.sqlite3"
    )
    assert store_b.db_path == (
        tmp_path
        / ".imednet"
        / "profiles"
        / "sponsor_b"
        / "edc.prod.imednetapi.com"
        / "triage.sqlite3"
    )

    if os.name == "posix":
        assert stat.S_IMODE(store_a.db_path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(store_a.db_path.parent.parent.stat().st_mode) == 0o700

    item_a = TriageItem(
        item_id="ITEM-1",
        study_key="STUDY-001",
        severity="HIGH",
        description="Sponsor A discrepancy",
    )
    item_b = TriageItem(
        item_id="ITEM-1",
        study_key="STUDY-001",
        severity="LOW",
        description="Sponsor B discrepancy",
    )
    store_a.upsert_item(item_a)
    store_b.upsert_item(item_b)

    fetched_a = store_a.get_triage_item("ITEM-1")
    fetched_b = store_b.get_triage_item("ITEM-1")
    assert fetched_a is not None and fetched_a.description == "Sponsor A discrepancy"
    assert fetched_b is not None and fetched_b.description == "Sponsor B discrepancy"

    # Explicit db_path combined with profile preserves origin scoping
    explicit_path = tmp_path / "custom" / "triage.sqlite3"
    explicit_profiled = TriageStore(db_path=explicit_path, profile="sponsor_a")
    assert explicit_profiled.db_path == (
        tmp_path
        / "custom"
        / "profiles"
        / "sponsor_a"
        / "edc.prod.imednetapi.com"
        / "triage.sqlite3"
    )

    with pytest.raises(PathTraversalValidationError):
        TriageStore(profile="../escape")


def test_cached_records_loader_profile_isolation_and_locks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CachedRecordsLoader isolates SQLite cache files and locks per profile on the shared host."""
    monkeypatch.setenv("HOME", str(tmp_path))

    sdk_a = _make_sync_sdk(studies=["STUDY-001"], base_url=DEFAULT_BASE_URL)
    sdk_b = _make_sync_sdk(studies=["STUDY-001"], base_url=DEFAULT_BASE_URL)
    rec_a = Record(
        record_id=1,
        study_key="STUDY-001",
        form_id=1,
        form_key="DM",
        subject_key="S1",
        date_modified=datetime(2026, 1, 1, tzinfo=UTC),
        record_data={"SITE": "A"},
    )
    rec_b = Record(
        record_id=1,
        study_key="STUDY-001",
        form_id=1,
        form_key="DM",
        subject_key="S1",
        date_modified=datetime(2026, 1, 1, tzinfo=UTC),
        record_data={"SITE": "B"},
    )
    sdk_a.get_records.return_value = [rec_a]
    sdk_b.get_records.return_value = [rec_b]

    with (
        CachedRecordsLoader(sdk_a, profile="sponsor_a") as loader_a,
        CachedRecordsLoader(sdk_b, profile="sponsor_b") as loader_b,
    ):
        assert loader_a.db_path == (
            tmp_path / ".imednet" / "profiles" / "sponsor_a" / "cache" / "records_cache.sqlite3"
        )
        assert loader_b.db_path == (
            tmp_path / ".imednet" / "profiles" / "sponsor_b" / "cache" / "records_cache.sqlite3"
        )
        assert loader_a.lock.lock_file != loader_b.lock.lock_file
        assert loader_a.lock.lock_file == f"{loader_a.db_path}.lock"
        assert loader_b.lock.lock_file == f"{loader_b.db_path}.lock"

        if os.name == "posix":
            assert stat.S_IMODE(loader_a.db_path.parent.stat().st_mode) == 0o700
            assert stat.S_IMODE(loader_a.db_path.parent.parent.stat().st_mode) == 0o700

        records_a = loader_a.load_records("STUDY-001")
        records_b = loader_b.load_records("STUDY-001")
        assert records_a[0].record_data["SITE"] == "A"
        assert records_b[0].record_data["SITE"] == "B"

    with pytest.raises(PathTraversalValidationError):
        CachedRecordsLoader(sdk_a, profile="../escape")


def test_config_version_store_profile_isolation_and_no_cross_origin_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ConfigVersionStore isolates profiles and never leaks commits from sibling hosts by default."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("IMEDNET_CONFIG_DB_PATH", raising=False)
    monkeypatch.delenv("IMEDNET_BASE_URL", raising=False)
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "test-cvc-profile-key")  # pragma: allowlist secret

    admin_sdk = MagicMock()
    admin_sdk.auth = MagicMock(
        roles=["admin"],
        user_id="tester",
        api_key="test-api-key",  # pragma: allowlist secret
    )
    admin_sdk.auth.get_user_roles.return_value = ["admin"]
    admin_sdk.auth.get_user_id.return_value = "tester"

    # 1. Cross-origin isolation: UAT commit on disk must NOT be returned for default prod lookup
    uat_store = ConfigVersionStore(base_url="https://edc.uat.imednetapi.com")
    uat_cfg = StudyConfiguration(study_key="STUDY-001", version="2.0.0", phi_fields=["UAT_PHI"])
    uat_store.commit_config("STUDY-001", uat_cfg, desc="UAT commit", sdk=admin_sdk)

    # Without explicit fallback flag, prod lookup returns None instead of leaking UAT commit
    assert ConfigVersionStore.resolve_committed_config("STUDY-001") is None

    # With explicit legacy fallback flag enabled, sibling origin can still be resolved
    legacy_fallback = ConfigVersionStore.resolve_committed_config(
        "STUDY-001",
        allow_multi_origin_fallback=True,
    )
    assert legacy_fallback is not None
    assert legacy_fallback.phi_fields == ["UAT_PHI"]

    # 2. Profile isolation on the shared production host
    store_a = ConfigVersionStore(profile="sponsor_a", base_url=DEFAULT_BASE_URL)
    store_b = ConfigVersionStore(profile="sponsor_b", base_url=DEFAULT_BASE_URL)

    assert store_a.db_path == (
        tmp_path
        / ".imednet"
        / "profiles"
        / "sponsor_a"
        / "edc.prod.imednetapi.com"
        / "config_versions.sqlite3"
    )
    assert store_b.db_path == (
        tmp_path
        / ".imednet"
        / "profiles"
        / "sponsor_b"
        / "edc.prod.imednetapi.com"
        / "config_versions.sqlite3"
    )

    if os.name == "posix":
        assert stat.S_IMODE(store_a.db_path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(store_a.db_path.parent.parent.stat().st_mode) == 0o700

    store_a.commit_config(
        "STUDY-001",
        StudyConfiguration(study_key="STUDY-001", phi_fields=["PHI_A"]),
        desc="Sponsor A config",
        sdk=admin_sdk,
    )
    store_b.commit_config(
        "STUDY-001",
        StudyConfiguration(study_key="STUDY-001", phi_fields=["PHI_B"]),
        desc="Sponsor B config",
        sdk=admin_sdk,
    )

    with profile_context("sponsor_a"):
        resolved_a = ConfigVersionStore.resolve_committed_config("STUDY-001")
    with profile_context("sponsor_b"):
        resolved_b = ConfigVersionStore.resolve_committed_config("STUDY-001")
    with profile_context("sponsor_c"):
        resolved_c = ConfigVersionStore.resolve_committed_config("STUDY-001")

    assert resolved_a is not None and resolved_a.phi_fields == ["PHI_A"]
    assert resolved_b is not None and resolved_b.phi_fields == ["PHI_B"]
    assert resolved_c is None
    # Unprofiled prod lookup also does not leak sponsor_a or sponsor_b commits
    assert ConfigVersionStore.resolve_committed_config("STUDY-001") is None

    with pytest.raises(PathTraversalValidationError):
        ConfigVersionStore(profile="../escape")


def test_spi_extract_sdk_profile_export_and_precedence_rules() -> None:
    """imednet.spi.utils exports extract_sdk_profile and resolve_effective_profile enforces precedence."""
    from imednet.core.context import extract_sdk_profile as core_extract_sdk_profile
    from imednet.spi.utils import extract_sdk_profile as spi_extract_sdk_profile
    from imednet_workflows._store_paths import (
        is_within_imednet_store_dir,
        resolve_effective_profile,
    )

    assert spi_extract_sdk_profile is core_extract_sdk_profile

    sdk_direct = types.SimpleNamespace(profile="sponsor_sdk")
    sdk_nested = types.SimpleNamespace(config=types.SimpleNamespace(profile="sponsor_cfg"))
    sdk_wrapped = types.SimpleNamespace(_sync_sdk=types.SimpleNamespace(profile="sponsor_sync"))
    sdk_none = _make_sync_sdk(studies=["STUDY-001"])

    assert spi_extract_sdk_profile(sdk_direct) == "sponsor_sdk"
    assert spi_extract_sdk_profile(sdk_nested) == "sponsor_cfg"
    assert spi_extract_sdk_profile(sdk_wrapped) == "sponsor_sync"
    assert spi_extract_sdk_profile(sdk_none) is None
    assert spi_extract_sdk_profile(None) is None

    # Precedence: explicit profile > sdk.profile > ambient profile_context
    assert get_profile_context() is None
    assert resolve_effective_profile(None, sdk=sdk_direct) == "sponsor_sdk"
    assert get_profile_context() is None

    with profile_context("sponsor_ctx"):
        assert resolve_effective_profile(None, sdk=sdk_none) == "sponsor_ctx"
        assert resolve_effective_profile(None, sdk=sdk_direct) == "sponsor_sdk"
        assert resolve_effective_profile("sponsor_explicit", sdk=sdk_direct) == "sponsor_explicit"
        # Resolving from sdk or explicit argument must never mutate ambient ContextVar
        assert get_profile_context() == "sponsor_ctx"
    assert get_profile_context() is None

    # Traversal and empty profile validation
    bad_sdk = types.SimpleNamespace(profile="../escape")
    with pytest.raises(PathTraversalValidationError):
        resolve_effective_profile(None, sdk=bad_sdk)
    for bad in ("../escape", "..", ".", "a/b"):
        with pytest.raises(PathTraversalValidationError):
            resolve_effective_profile(bad, sdk=sdk_direct)
    with pytest.raises(ValueError, match="non-empty"):
        resolve_effective_profile("   ", sdk=sdk_direct)

    # Managed .imednet store directory detection
    assert is_within_imednet_store_dir(Path("/tmp/home/.imednet")) is True
    assert is_within_imednet_store_dir(Path("/tmp/home/.imednet/edc.prod.imednetapi.com")) is True
    assert (
        is_within_imednet_store_dir(
            Path("/tmp/home/.imednet/profiles/sponsor_a/edc.prod.imednetapi.com")
        )
        is True
    )
    assert is_within_imednet_store_dir(Path("/tmp/home/custom/nested")) is False


def test_workflow_stores_propagate_sdk_profile_side_by_side_without_context_mutation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Workflow stores resolve sdk.profile outside @with_sdk and honor explicit profile overrides."""
    from imednet_workflows.schema_profiler import SchemaProfiler

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("IMEDNET_TRIAGE_DB_PATH", raising=False)
    monkeypatch.delenv("IMEDNET_CONFIG_DB_PATH", raising=False)
    monkeypatch.delenv("IMEDNET_BASE_URL", raising=False)
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "test-multi-profile-key")  # pragma: allowlist secret

    sdk_a = _make_sync_sdk(
        studies=["STUDY-001"],
        base_url=DEFAULT_BASE_URL,
        security_key="sponsor-a-key",  # pragma: allowlist secret
    )
    sdk_a.profile = "sponsor_a"
    sdk_b = _make_sync_sdk(
        studies=["STUDY-001"],
        base_url=DEFAULT_BASE_URL,
        security_key="sponsor-b-key",  # pragma: allowlist secret
    )
    sdk_b.profile = "sponsor_b"

    assert get_profile_context() is None

    # 1. CachedRecordsLoader
    with (
        CachedRecordsLoader(sdk_a) as loader_a,
        CachedRecordsLoader(sdk_b) as loader_b,
        CachedRecordsLoader(sdk_a, profile="override_p") as loader_override,
    ):
        assert loader_a.db_path == (
            tmp_path / ".imednet" / "profiles" / "sponsor_a" / "cache" / "records_cache.sqlite3"
        )
        assert loader_b.db_path == (
            tmp_path / ".imednet" / "profiles" / "sponsor_b" / "cache" / "records_cache.sqlite3"
        )
        assert loader_override.db_path == (
            tmp_path / ".imednet" / "profiles" / "override_p" / "cache" / "records_cache.sqlite3"
        )
    assert get_profile_context() is None

    # 2. TriageStore
    triage_a = TriageStore(sdk=sdk_a)
    triage_b = TriageStore(sdk=sdk_b)
    with profile_context("ambient_p"):
        triage_override = TriageStore(sdk=sdk_a, profile="override_p")
        triage_sdk_over_ctx = TriageStore(sdk=sdk_b)
        assert get_profile_context() == "ambient_p"

    assert triage_a.profile == "sponsor_a"
    assert triage_a.db_path == (
        tmp_path
        / ".imednet"
        / "profiles"
        / "sponsor_a"
        / "edc.prod.imednetapi.com"
        / "triage.sqlite3"
    )
    assert triage_b.profile == "sponsor_b"
    assert triage_b.db_path == (
        tmp_path
        / ".imednet"
        / "profiles"
        / "sponsor_b"
        / "edc.prod.imednetapi.com"
        / "triage.sqlite3"
    )
    assert triage_override.profile == "override_p"
    assert triage_override.db_path == (
        tmp_path
        / ".imednet"
        / "profiles"
        / "override_p"
        / "edc.prod.imednetapi.com"
        / "triage.sqlite3"
    )
    assert triage_sdk_over_ctx.profile == "sponsor_b"
    assert get_profile_context() is None

    # 3. ConfigVersionStore
    cfg_a = ConfigVersionStore(sdk=sdk_a)
    cfg_b = ConfigVersionStore(sdk=sdk_b)
    with profile_context("ambient_p"):
        cfg_override = ConfigVersionStore(sdk=sdk_a, profile="override_p")
        cfg_sdk_over_ctx = ConfigVersionStore(sdk=sdk_b)
        assert get_profile_context() == "ambient_p"

    assert cfg_a.profile == "sponsor_a"
    assert cfg_a.db_path == (
        tmp_path
        / ".imednet"
        / "profiles"
        / "sponsor_a"
        / "edc.prod.imednetapi.com"
        / "config_versions.sqlite3"
    )
    assert cfg_b.profile == "sponsor_b"
    assert cfg_b.db_path == (
        tmp_path
        / ".imednet"
        / "profiles"
        / "sponsor_b"
        / "edc.prod.imednetapi.com"
        / "config_versions.sqlite3"
    )
    assert cfg_override.profile == "override_p"
    assert cfg_sdk_over_ctx.profile == "sponsor_b"
    assert get_profile_context() is None

    # 4. SchemaProfiler
    profiler_a = SchemaProfiler(sdk_a)
    profiler_b = SchemaProfiler(sdk_b)
    with profile_context("ambient_p"):
        profiler_override = SchemaProfiler(sdk_a, profile="override_p")
        assert get_profile_context() == "ambient_p"

    assert profiler_a.profile == "sponsor_a"
    assert profiler_b.profile == "sponsor_b"
    assert profiler_override.profile == "override_p"
    assert get_profile_context() is None

    with pytest.raises(PathTraversalValidationError):
        SchemaProfiler(sdk_a, profile="../escape")


def test_resolve_audit_lakehouse_db_path_profile_scoping_and_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """resolve_audit_lakehouse_db_path scopes default paths by profile while preserving overrides."""
    from imednet_workflows._store_paths import resolve_audit_lakehouse_db_path

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("IMEDNET_AUDIT_LAKEHOUSE_DB_PATH", raising=False)
    monkeypatch.delenv("IMEDNET_BASE_URL", raising=False)
    monkeypatch.delenv("IMEDNET_SIMULATION_MODE", raising=False)

    sdk_a = _make_sync_sdk(studies=["STUDY-001"], base_url="https://alpha.edc.example.test/api/v1")
    sdk_a.profile = "sponsor_a"
    sdk_unprofiled = _make_sync_sdk(
        studies=["STUDY-001"], base_url="https://alpha.edc.example.test/api/v1"
    )

    # Profiled SDK outside @with_sdk
    expected_a = (
        tmp_path
        / ".imednet"
        / "profiles"
        / "sponsor_a"
        / "alpha.edc.example.test"
        / "audit_lakehouse.duckdb"
    )
    assert resolve_audit_lakehouse_db_path(sdk=sdk_a) == str(expected_a)

    # Ambient profile_context for unprofiled SDK, and precedence checks
    with profile_context("ambient_p"):
        assert resolve_audit_lakehouse_db_path(sdk=sdk_unprofiled) == str(
            tmp_path
            / ".imednet"
            / "profiles"
            / "ambient_p"
            / "alpha.edc.example.test"
            / "audit_lakehouse.duckdb"
        )
        assert resolve_audit_lakehouse_db_path(sdk=sdk_a) == str(expected_a)
        assert resolve_audit_lakehouse_db_path(sdk=sdk_a, profile="override_p") == str(
            tmp_path
            / ".imednet"
            / "profiles"
            / "override_p"
            / "alpha.edc.example.test"
            / "audit_lakehouse.duckdb"
        )

    # Explicit db_path, :memory:, and env override are not rewritten
    explicit_file = tmp_path / "explicit" / "lake.duckdb"
    assert resolve_audit_lakehouse_db_path(explicit_file, sdk=sdk_a, profile="override_p") == str(
        explicit_file
    )
    assert (
        resolve_audit_lakehouse_db_path(":memory:", sdk=sdk_a, profile="override_p") == ":memory:"
    )

    env_file = tmp_path / "env" / "lake.duckdb"
    monkeypatch.setenv("IMEDNET_AUDIT_LAKEHOUSE_DB_PATH", str(env_file))
    assert resolve_audit_lakehouse_db_path(sdk=sdk_a, profile="override_p") == str(env_file)
    monkeypatch.delenv("IMEDNET_AUDIT_LAKEHOUSE_DB_PATH", raising=False)

    # Path traversal rejected
    with pytest.raises(PathTraversalValidationError):
        resolve_audit_lakehouse_db_path(sdk=sdk_a, profile="../escape")
    bad_sdk = _make_sync_sdk(studies=["STUDY-001"], base_url="https://alpha.edc.example.test")
    bad_sdk.profile = "../escape"
    with pytest.raises(PathTraversalValidationError):
        resolve_audit_lakehouse_db_path(sdk=bad_sdk)
