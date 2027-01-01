"""Unit tests for StudyTarget, multi-profile orchestration, and profile directory isolation."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
import sys
import threading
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


def test_base_url_context_and_ambient_profile_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify base_url_context, resolve_ambient_profile_config, and full store path precedence."""
    from imednet.core.context import base_url_context as core_base_url_context
    from imednet.core.context import get_base_url_context
    from imednet.profiles import (
        CONFIG_FILE_ENV,
        PROFILE_ENV,
        ProfileConfig,
        set_active_profile,
        upsert_profile,
    )
    from imednet.spi.utils import base_url_context as spi_base_url_context
    from imednet.spi.utils import resolve_ambient_profile_config
    from imednet_workflows._store_paths import resolve_effective_profile, resolve_store_origin

    assert spi_base_url_context is core_base_url_context

    # base_url_context binds and always resets even on exception
    assert get_base_url_context() is None
    with spi_base_url_context("https://ctx.example.test/api/v1"):
        assert get_base_url_context() == "https://ctx.example.test/api/v1"
    assert get_base_url_context() is None
    with (
        pytest.raises(RuntimeError, match="boom"),
        spi_base_url_context("https://err.example.test"),
    ):
        assert get_base_url_context() == "https://err.example.test"
        raise RuntimeError("boom")
    assert get_base_url_context() is None

    # Isolate config.toml to a nonexistent path and verify read-only (None, None) without dir creation
    missing_cfg = tmp_path / "nonexistent_dir" / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(missing_cfg))
    monkeypatch.delenv(PROFILE_ENV, raising=False)
    monkeypatch.delenv("IMEDNET_BASE_URL", raising=False)
    monkeypatch.delenv("IMEDNET_SIMULATION_MODE", raising=False)

    assert resolve_ambient_profile_config() == (None, None)
    assert not missing_cfg.parent.exists()
    assert resolve_effective_profile(None) is None
    assert (
        resolve_store_origin(explicit_db_path=True, base_url=None, sdk=None, profile=None) is None
    )

    # IMEDNET_PROFILE works even when config.toml does not exist
    monkeypatch.setenv(PROFILE_ENV, "env_only")
    assert resolve_ambient_profile_config() == ("env_only", None)
    assert resolve_effective_profile(None) == "env_only"
    assert not missing_cfg.parent.exists()

    # Path traversal in IMEDNET_PROFILE is rejected
    monkeypatch.setenv(PROFILE_ENV, "../escape")
    with pytest.raises(PathTraversalValidationError):
        resolve_effective_profile(None)
    monkeypatch.delenv(PROFILE_ENV, raising=False)

    # Configure sponsor_a (active) and sponsor_b in config.toml
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    upsert_profile(
        ProfileConfig(name="sponsor_a", base_url="https://alpha.edc.example.test/api/v1/edc")
    )
    upsert_profile(
        ProfileConfig(name="sponsor_b", base_url="https://beta.edc.example.test/api/v1/edc")
    )
    set_active_profile("sponsor_a")

    # 1. config.toml active_profile fallback
    assert resolve_ambient_profile_config() == (
        "sponsor_a",
        "https://alpha.edc.example.test/api/v1/edc",
    )
    assert resolve_effective_profile(None) == "sponsor_a"
    assert (
        resolve_store_origin(explicit_db_path=False, base_url=None, sdk=None, profile="sponsor_a")
        == "https://alpha.edc.example.test/api/v1/edc"
    )

    # 2. IMEDNET_PROFILE / IMEDNET_BASE_URL override config.toml active_profile
    monkeypatch.setenv(PROFILE_ENV, "sponsor_b")
    assert resolve_ambient_profile_config() == (
        "sponsor_b",
        "https://beta.edc.example.test/api/v1/edc",
    )
    assert resolve_effective_profile(None) == "sponsor_b"
    assert (
        resolve_store_origin(explicit_db_path=False, base_url=None, sdk=None, profile="sponsor_b")
        == "https://beta.edc.example.test/api/v1/edc"
    )

    monkeypatch.setenv("IMEDNET_BASE_URL", "https://env.edc.example.test/api/v1/edc")
    assert (
        resolve_store_origin(explicit_db_path=False, base_url=None, sdk=None, profile="sponsor_b")
        == "https://env.edc.example.test/api/v1/edc"
    )

    # 3. Ambient profile_context / base_url_context override env vars
    with (
        profile_context("ctx_p"),
        spi_base_url_context("https://ctx.edc.example.test/api/v1/edc"),
    ):
        assert resolve_effective_profile(None) == "ctx_p"
        assert (
            resolve_store_origin(explicit_db_path=False, base_url=None, sdk=None, profile="ctx_p")
            == "https://ctx.edc.example.test/api/v1/edc"
        )

        # 4. SDK overrides ambient context
        sdk_p = _make_sync_sdk(
            studies=["STUDY-001"],
            base_url="https://sdk.edc.example.test/api/v1/edc",
        )
        sdk_p.profile = "sdk_p"
        assert resolve_effective_profile(None, sdk=sdk_p) == "sdk_p"
        assert (
            resolve_store_origin(explicit_db_path=False, base_url=None, sdk=sdk_p, profile="sdk_p")
            == "https://sdk.edc.example.test"
        )

        # 5. Explicit argument overrides SDK
        assert resolve_effective_profile("explicit_p", sdk=sdk_p) == "explicit_p"
        assert (
            resolve_store_origin(
                explicit_db_path=False,
                base_url="https://explicit.edc.example.test/api/v1/edc",
                sdk=sdk_p,
                profile="explicit_p",
            )
            == "https://explicit.edc.example.test/api/v1/edc"
        )


def test_cli_local_workflow_commands_bind_active_profile_and_origin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """All ten local workflow commands honor --profile, IMEDNET_PROFILE, and active_profile."""
    import json

    from imednet import cli
    from imednet.core.context import get_base_url_context
    from imednet.profiles import (
        CONFIG_FILE_ENV,
        PROFILE_ENV,
        ProfileConfig,
        set_active_profile,
        upsert_profile,
    )

    home_dir = tmp_path / "home"
    home_dir.mkdir()
    cfg_path = tmp_path / "config.toml"

    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv(CONFIG_FILE_ENV, str(cfg_path))
    monkeypatch.delenv(PROFILE_ENV, raising=False)
    monkeypatch.delenv("IMEDNET_BASE_URL", raising=False)
    monkeypatch.delenv("IMEDNET_SIMULATION_MODE", raising=False)
    monkeypatch.delenv("IMEDNET_WORKFLOW_LEDGER_PATH", raising=False)
    monkeypatch.delenv("IMEDNET_TRIAGE_DB_PATH", raising=False)
    monkeypatch.delenv("IMEDNET_CONFIG_DB_PATH", raising=False)
    monkeypatch.delenv("IMEDNET_CONFIG_ENCRYPTION_KEY", raising=False)
    monkeypatch.delenv("IMEDNET_ENCRYPTION_KEY", raising=False)

    upsert_profile(
        ProfileConfig(name="sponsor_a", base_url="https://alpha.edc.example.test/api/v1/edc")
    )
    upsert_profile(
        ProfileConfig(name="sponsor_b", base_url="https://beta.edc.example.test/api/v1/edc")
    )

    def _run(argv: list[str]) -> str:
        cli.app(argv)
        assert get_profile_context() is None
        assert get_base_url_context() is None
        return capsys.readouterr().out

    # 1. Undefined --profile exits 1 with ConfigurationError and does not leak ContextVar state
    with pytest.raises(SystemExit) as exc_info:
        cli.app(["--profile", "unknown", "workflows", "state", "show"])
    assert exc_info.value.code == 1
    err_out = capsys.readouterr().err
    assert "Configuration Error" in err_out
    assert "unknown" in err_out
    assert get_profile_context() is None
    assert get_base_url_context() is None

    # Profile-management command still succeeds with --profile unknown
    prof_list_out = _run(["--profile", "unknown", "profile", "list", "--format", "json"])
    assert "sponsor_a" in prof_list_out

    # 2. workflows state set / show / reset (3 commands) across --profile, IMEDNET_PROFILE, active_profile
    _run(
        [
            "--profile",
            "sponsor_a",
            "workflows",
            "state",
            "set",
            "STUDY-A",
            "--stream",
            "records",
            "--timestamp",
            "2026-01-15T10:00:00Z",
            "--records-processed",
            "42",
        ]
    )
    ledger_a = home_dir / ".imednet" / "profiles" / "sponsor_a" / "pipeline_ledger.json"
    unprofiled_ledger = home_dir / ".imednet" / "pipeline_ledger.json"
    assert ledger_a.is_file()
    assert not unprofiled_ledger.exists()

    monkeypatch.setenv(PROFILE_ENV, "sponsor_a")
    show_payload = json.loads(_run(["workflows", "state", "show", "STUDY-A", "--format", "json"]))
    assert any(
        item.get("studyKey") == "STUDY-A" and item.get("streamName") == "records"
        for item in show_payload["items"]
    )
    monkeypatch.delenv(PROFILE_ENV, raising=False)

    set_active_profile("sponsor_a")
    _run(["workflows", "state", "reset", "STUDY-A", "--stream", "records", "--force"])
    ledger_after_reset = json.loads(ledger_a.read_text(encoding="utf-8"))
    assert ledger_after_reset["studies"]["STUDY-A"]["streams"] == {}
    assert not unprofiled_ledger.exists()
    set_active_profile("sponsor_b")

    # 3. workflows triage list / counts / assign / annotate / resolve / history (6 commands)
    from imednet.models.triage import TriageItem, TriageStatus

    seeded_store = TriageStore(
        profile="sponsor_a",
        base_url="https://alpha.edc.example.test/api/v1/edc",
    )
    seeded_item_id = "STUDY-A:101"
    seeded_store.upsert_item(
        TriageItem(
            itemId=seeded_item_id,
            studyKey="STUDY-A",
            queryId=101,
            subjectKey="SUBJ-01",
            severity="HIGH",
            description="Verify labs",
            status=TriageStatus.NEW,
        )
    )
    triage_a_db = (
        home_dir
        / ".imednet"
        / "profiles"
        / "sponsor_a"
        / "alpha.edc.example.test"
        / "triage.sqlite3"
    )
    assert seeded_store.db_path == triage_a_db
    unprofiled_triage_dir = home_dir / ".imednet" / "alpha.edc.example.test"

    # list (--profile)
    list_payload = json.loads(
        _run(
            [
                "--profile",
                "sponsor_a",
                "workflows",
                "triage",
                "list",
                "STUDY-A",
                "--format",
                "json",
            ]
        )
    )
    assert len(list_payload["items"]) == 1
    item_id = list_payload["items"][0]["itemId"]
    assert item_id == seeded_item_id

    # counts (IMEDNET_PROFILE)
    monkeypatch.setenv(PROFILE_ENV, "sponsor_a")
    counts_payload = json.loads(
        _run(["workflows", "triage", "counts", "STUDY-A", "--format", "json"])
    )
    assert counts_payload["items"][0]["NEW"] == 1
    monkeypatch.delenv(PROFILE_ENV, raising=False)

    # assign (active_profile)
    set_active_profile("sponsor_a")
    assign_payload = json.loads(
        _run(
            [
                "workflows",
                "triage",
                "assign",
                item_id,
                "cra_lead",
                "--format",
                "json",
            ]
        )
    )
    assert assign_payload["items"][0]["assignee"] == "cra_lead"
    set_active_profile("sponsor_b")

    # annotate (--profile)
    annotate_payload = json.loads(
        _run(
            [
                "--profile",
                "sponsor_a",
                "workflows",
                "triage",
                "annotate",
                item_id,
                "--comment",
                "Checked source",
                "--user",
                "dm_user",
                "--format",
                "json",
            ]
        )
    )
    assert any(
        "Checked source" in ann["comment"] for ann in annotate_payload["items"][0]["annotations"]
    )

    # resolve (IMEDNET_PROFILE)
    monkeypatch.setenv(PROFILE_ENV, "sponsor_a")
    resolve_payload = json.loads(
        _run(
            [
                "workflows",
                "triage",
                "resolve",
                item_id,
                "--user",
                "dm_user",
                "--comment",
                "Confirmed",
                "--format",
                "json",
            ]
        )
    )
    assert resolve_payload["items"][0]["status"] == TriageStatus.RESOLVED.value
    monkeypatch.delenv(PROFILE_ENV, raising=False)

    # history (active_profile)
    set_active_profile("sponsor_a")
    history_payload = json.loads(
        _run(["workflows", "triage", "history", item_id, "--format", "json"])
    )
    assert len(history_payload["items"]) >= 1
    assert not unprofiled_triage_dir.exists()
    set_active_profile("sponsor_b")

    # 4. workflows config rotate-key (10th command) across --profile, IMEDNET_PROFILE, active_profile
    rot_a1 = json.loads(
        _run(["--profile", "sponsor_a", "workflows", "config", "rotate-key", "--format", "json"])
    )
    keyring_a = home_dir / ".imednet" / "profiles" / "sponsor_a" / ".config_keyring"
    keyring_b = home_dir / ".imednet" / "profiles" / "sponsor_b" / ".config_keyring"
    unprofiled_keyring = home_dir / ".imednet" / ".config_keyring"
    assert rot_a1["items"][0]["keyringPath"] == str(keyring_a)
    assert rot_a1["items"][0]["keyCount"] == 1
    assert keyring_a.is_file()
    assert not unprofiled_keyring.exists()

    monkeypatch.setenv(PROFILE_ENV, "sponsor_a")
    rot_a2 = json.loads(_run(["workflows", "config", "rotate-key", "--format", "json"]))
    assert rot_a2["items"][0]["keyringPath"] == str(keyring_a)
    assert rot_a2["items"][0]["keyCount"] == 2
    monkeypatch.delenv(PROFILE_ENV, raising=False)

    set_active_profile("sponsor_b")
    rot_b1 = json.loads(_run(["workflows", "config", "rotate-key", "--format", "json"]))
    assert rot_b1["items"][0]["keyringPath"] == str(keyring_b)
    assert rot_b1["items"][0]["keyCount"] == 1
    assert keyring_b.is_file()
    assert not unprofiled_keyring.exists()


@pytest.mark.asyncio
async def test_single_sdk_orchestrator_preserves_sdk_profile_and_outer_profile_context() -> None:
    """Single-SDK runs preserve SDK profile and outer profile_context without breaking legacy keys."""
    # 1. Sync single-SDK with SDK profile
    sync_profiled = _make_sync_sdk(studies=["STUDY-001", "STUDY-002"], base_url=DEFAULT_BASE_URL)
    sync_profiled.profile = "sponsor_a"

    def _sync_worker(
        study_key: str,
        worker_sdk: Any,
        study_logger: StudyContextLogAdapter,
    ) -> tuple[str | None, str | None]:
        assert worker_sdk is sync_profiled
        return (get_profile_context(), study_logger.profile)

    sync_orch = MultiStudyOrchestrator(sync_profiled, max_workers=2)
    sync_results = sync_orch.execute_pipeline(_sync_worker)
    assert set(sync_results) == {"STUDY-001", "STUDY-002"}
    for key in ("STUDY-001", "STUDY-002"):
        assert sync_results[key]["status"] == "SUCCESS"
        assert sync_results[key]["data"] == ("sponsor_a", "sponsor_a")
        assert "profile" not in sync_results[key]
        assert "base_url" not in sync_results[key]
    assert get_profile_context() is None

    # 2. Async single-SDK with SDK profile
    async_profiled = _make_async_sdk(studies=["STUDY-001"], base_url=DEFAULT_BASE_URL)
    async_profiled.profile = "sponsor_b"

    async def _async_worker(
        study_key: str,
        worker_sdk: Any,
        study_logger: StudyContextLogAdapter,
    ) -> tuple[str | None, str | None]:
        return (get_profile_context(), study_logger.profile)

    async_orch = AsyncMultiStudyOrchestrator(async_profiled, max_workers=2)
    async_results = await async_orch.execute_pipeline(_async_worker)
    assert set(async_results) == {"STUDY-001"}
    assert async_results["STUDY-001"]["data"] == ("sponsor_b", "sponsor_b")
    assert "profile" not in async_results["STUDY-001"]
    assert "base_url" not in async_results["STUDY-001"]
    assert get_profile_context() is None

    # 3. Single-SDK unprofiled inside outer profile_context (both sync and async)
    sync_unprofiled = _make_sync_sdk(studies=["STUDY-001"], base_url=DEFAULT_BASE_URL)
    async_unprofiled = _make_async_sdk(studies=["STUDY-001"], base_url=DEFAULT_BASE_URL)

    with profile_context("outer_profile"):
        outer_sync = MultiStudyOrchestrator(sync_unprofiled).execute_pipeline(
            lambda study_key, worker_sdk, study_logger: (
                get_profile_context(),
                study_logger.profile,
            )
        )
        outer_async = await AsyncMultiStudyOrchestrator(async_unprofiled).execute_pipeline(
            _async_worker
        )
        assert get_profile_context() == "outer_profile"

    assert outer_sync["STUDY-001"]["data"] == ("outer_profile", "outer_profile")
    assert outer_async["STUDY-001"]["data"] == ("outer_profile", "outer_profile")
    assert "profile" not in outer_sync["STUDY-001"]
    assert "base_url" not in outer_sync["STUDY-001"]
    assert get_profile_context() is None

    # 4. Single-SDK unprofiled without outer profile_context keeps legacy behavior
    legacy_results = await AsyncMultiStudyOrchestrator(async_unprofiled).execute_pipeline(
        _async_worker
    )
    assert set(legacy_results) == {"STUDY-001"}
    assert legacy_results["STUDY-001"]["data"] == (None, None)
    assert "profile" not in legacy_results["STUDY-001"]
    assert "base_url" not in legacy_results["STUDY-001"]


@pytest.mark.asyncio
async def test_resolver_mode_caches_per_run_and_closes_sync_and_async_sdks() -> None:
    """Resolver mode caches SDKs per profile per run, closes them on exit, and never closes caller SDKs."""
    # 1. Sync resolver caching + automatic close + per-run scope
    sync_created: list[tuple[str, MagicMock]] = []

    def _sync_resolver(profile: str) -> MagicMock:
        sdk = _make_sync_sdk(studies=["STUDY-001", "STUDY-002"], base_url=DEFAULT_BASE_URL)
        sync_created.append((profile, sdk))
        return sdk

    targets = [
        StudyTarget(study_key="STUDY-001", profile="sponsor_a"),
        StudyTarget(study_key="STUDY-002", profile="sponsor_a"),
        StudyTarget(study_key="STUDY-001", profile="sponsor_b"),
    ]
    sync_orch = MultiStudyOrchestrator(profile_resolver=_sync_resolver, max_workers=3)
    seen_sdks: dict[str, Any] = {}

    def _sync_worker(
        study_key: str,
        worker_sdk: Any,
        study_logger: StudyContextLogAdapter,
    ) -> str:
        profile = get_profile_context()
        assert profile is not None
        seen_sdks[f"{profile}:{study_key}"] = worker_sdk
        return f"{profile}:{study_key}"

    run1 = sync_orch.execute_pipeline(_sync_worker, targets=targets)
    assert set(run1) == {"sponsor_a:STUDY-001", "sponsor_a:STUDY-002", "sponsor_b:STUDY-001"}
    assert len(sync_created) == 2
    assert seen_sdks["sponsor_a:STUDY-001"] is seen_sdks["sponsor_a:STUDY-002"]
    for _, sdk in sync_created:
        sdk.close.assert_called_once_with()

    # Second run resolves fresh clients (per-run cache, not cross-run)
    run2 = sync_orch.execute_pipeline(_sync_worker, targets=targets)
    assert set(run2) == {"sponsor_a:STUDY-001", "sponsor_a:STUDY-002", "sponsor_b:STUDY-001"}
    assert len(sync_created) == 4
    for _, sdk in sync_created[2:]:
        sdk.close.assert_called_once_with()

    # 2. Async resolver caching + automatic aclose + caller-owned sdks are never closed
    caller_sdk = _make_async_sdk(studies=["STUDY-001"], base_url=DEFAULT_BASE_URL)
    caller_sdk.aclose = AsyncMock()
    caller_sdk.close = MagicMock()
    async_created: list[tuple[str, MagicMock]] = []

    def _async_resolver(profile: str) -> MagicMock:
        sdk = _make_async_sdk(studies=["STUDY-001", "STUDY-002"], base_url=DEFAULT_BASE_URL)
        sdk.aclose = AsyncMock()
        async_created.append((profile, sdk))
        return sdk

    async_orch = AsyncMultiStudyOrchestrator(
        sdks={"caller_owned": caller_sdk},
        profile_resolver=_async_resolver,
        max_workers=3,
    )
    mixed_targets = [
        StudyTarget(study_key="STUDY-001", profile="caller_owned"),
        StudyTarget(study_key="STUDY-001", profile="sponsor_a"),
        StudyTarget(study_key="STUDY-002", profile="sponsor_a"),
    ]
    seen_async_sdks: dict[str, Any] = {}

    async def _async_worker(
        study_key: str,
        worker_sdk: Any,
        study_logger: StudyContextLogAdapter,
    ) -> str:
        profile = get_profile_context()
        assert profile is not None
        seen_async_sdks[f"{profile}:{study_key}"] = worker_sdk
        return f"{profile}:{study_key}"

    async_results = await async_orch.execute_pipeline(_async_worker, targets=mixed_targets)
    assert set(async_results) == {
        "caller_owned:STUDY-001",
        "sponsor_a:STUDY-001",
        "sponsor_a:STUDY-002",
    }
    assert len(async_created) == 1
    assert seen_async_sdks["sponsor_a:STUDY-001"] is seen_async_sdks["sponsor_a:STUDY-002"]
    assert seen_async_sdks["caller_owned:STUDY-001"] is caller_sdk
    async_created[0][1].aclose.assert_awaited_once_with()
    caller_sdk.aclose.assert_not_awaited()
    caller_sdk.close.assert_not_called()

    # 3. Single caller-owned SDK is never closed
    single_caller = _make_sync_sdk(studies=["STUDY-001"], base_url=DEFAULT_BASE_URL)
    MultiStudyOrchestrator(single_caller).execute_pipeline(lambda s, sdk, log: s)
    single_caller.close.assert_not_called()


@pytest.mark.asyncio
async def test_resolver_mode_closes_sdks_on_worker_failure_timeout_and_logs_cleanup_errors(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Resolver-created SDKs are closed on worker failure, timeout, and cleanup errors do not mask results."""
    import asyncio

    # 1. Worker failure (sync and async)
    sync_fail_sdk = _make_sync_sdk(studies=["STUDY-001"], base_url=DEFAULT_BASE_URL)
    sync_orch = MultiStudyOrchestrator(profile_resolver=lambda _p: sync_fail_sdk)

    def _failing_sync_worker(
        study_key: str,
        worker_sdk: Any,
        study_logger: StudyContextLogAdapter,
    ) -> None:
        raise RuntimeError("worker boom")

    fail_sync_res = sync_orch.execute_pipeline(
        _failing_sync_worker,
        targets=[StudyTarget(study_key="STUDY-001", profile="sponsor_a")],
    )
    assert fail_sync_res["sponsor_a:STUDY-001"]["status"] == "FAILED"
    sync_fail_sdk.close.assert_called_once_with()

    async_fail_sdk = _make_async_sdk(studies=["STUDY-001"], base_url=DEFAULT_BASE_URL)
    async_fail_sdk.aclose = AsyncMock()
    async_orch = AsyncMultiStudyOrchestrator(profile_resolver=lambda _p: async_fail_sdk)

    async def _failing_async_worker(
        study_key: str,
        worker_sdk: Any,
        study_logger: StudyContextLogAdapter,
    ) -> None:
        raise RuntimeError("async worker boom")

    fail_async_res = await async_orch.execute_pipeline(
        _failing_async_worker,
        targets=[StudyTarget(study_key="STUDY-001", profile="sponsor_a")],
    )
    assert fail_async_res["sponsor_a:STUDY-001"]["status"] == "FAILED"
    async_fail_sdk.aclose.assert_awaited_once_with()

    # 2. Global timeout
    timeout_sdk = _make_async_sdk(studies=["STUDY-001"], base_url=DEFAULT_BASE_URL)
    timeout_sdk.aclose = AsyncMock()
    timeout_orch = AsyncMultiStudyOrchestrator(profile_resolver=lambda _p: timeout_sdk)

    async def _hanging_worker(
        study_key: str,
        worker_sdk: Any,
        study_logger: StudyContextLogAdapter,
    ) -> str:
        await asyncio.sleep(60)
        return "unreachable"

    async def _fake_wait(
        tasks: Any,
        *,
        timeout: float | None = None,
    ) -> tuple[set[asyncio.Task[Any]], set[asyncio.Task[Any]]]:
        _ = timeout
        return set(), set(tasks)

    monkeypatch.setattr("imednet.orchestration.orchestrator.asyncio.wait", _fake_wait)
    timeout_res = await timeout_orch.execute_pipeline(
        _hanging_worker,
        targets=[StudyTarget(study_key="STUDY-001", profile="sponsor_a")],
    )
    assert timeout_res["sponsor_a:STUDY-001"]["status"] == "FAILED"
    assert "TimeoutError" in str(timeout_res["sponsor_a:STUDY-001"]["error"])
    timeout_sdk.aclose.assert_awaited_once_with()
    monkeypatch.undo()

    # 3. Cleanup error is logged and does not mask pipeline results
    bad_close_sdk = _make_async_sdk(studies=["STUDY-001"], base_url=DEFAULT_BASE_URL)
    bad_close_sdk.aclose = AsyncMock(side_effect=RuntimeError("aclose exploded"))
    bad_close_orch = AsyncMultiStudyOrchestrator(profile_resolver=lambda _p: bad_close_sdk)

    async def _ok_worker(
        study_key: str,
        worker_sdk: Any,
        study_logger: StudyContextLogAdapter,
    ) -> str:
        return "ok"

    with caplog.at_level(logging.WARNING, logger="imednet.orchestration.orchestrator"):
        ok_res = await bad_close_orch.execute_pipeline(
            _ok_worker,
            targets=[StudyTarget(study_key="STUDY-001", profile="sponsor_a")],
        )

    assert ok_res["sponsor_a:STUDY-001"]["status"] == "SUCCESS"
    assert ok_res["sponsor_a:STUDY-001"]["data"] == "ok"
    bad_close_sdk.aclose.assert_awaited_once_with()
    assert any("Failed to close resolver-created SDK" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_resolver_mode_close_resolved_sdks_false_reuses_and_skips_close() -> None:
    """close_resolved_sdks=False reuses cached clients within a run and never closes them."""
    sync_sdk = _make_sync_sdk(studies=["STUDY-001", "STUDY-002"], base_url=DEFAULT_BASE_URL)
    sync_calls = 0

    def _sync_resolver(profile: str) -> MagicMock:
        nonlocal sync_calls
        sync_calls += 1
        return sync_sdk

    sync_orch = MultiStudyOrchestrator(
        profile_resolver=_sync_resolver,
        close_resolved_sdks=False,
    )
    targets = [
        StudyTarget(study_key="STUDY-001", profile="sponsor_a"),
        StudyTarget(study_key="STUDY-002", profile="sponsor_a"),
    ]
    sync_res = sync_orch.execute_pipeline(lambda s, sdk, log: s, targets=targets)
    assert set(sync_res) == {"sponsor_a:STUDY-001", "sponsor_a:STUDY-002"}
    assert sync_calls == 1
    sync_sdk.close.assert_not_called()

    async_sdk = _make_async_sdk(studies=["STUDY-001", "STUDY-002"], base_url=DEFAULT_BASE_URL)
    async_sdk.aclose = AsyncMock()
    async_calls = 0

    def _async_resolver(profile: str) -> MagicMock:
        nonlocal async_calls
        async_calls += 1
        return async_sdk

    async_orch = AsyncMultiStudyOrchestrator(
        profile_resolver=_async_resolver,
        close_resolved_sdks=False,
    )

    async def _async_worker(
        study_key: str,
        worker_sdk: Any,
        study_logger: StudyContextLogAdapter,
    ) -> str:
        return study_key

    async_res = await async_orch.execute_pipeline(_async_worker, targets=targets)
    assert set(async_res) == {"sponsor_a:STUDY-001", "sponsor_a:STUDY-002"}
    assert async_calls == 1
    async_sdk.aclose.assert_not_awaited()


@pytest.mark.asyncio
async def test_orchestrator_origin_mismatch_fails_fast_and_allows_equivalent_origins() -> None:
    """Mismatched target base_url raises OriginMismatchError before workers run; equivalent origins pass."""
    from imednet.errors import OrchestratorError, OriginMismatchError

    # 1. Fail-fast before any worker task runs (even when first target is valid)
    sdk_a = _make_async_sdk(studies=["STUDY-001"], base_url="https://a.imednetapi.com")
    sdk_a.aclose = AsyncMock()
    sdk_b = _make_async_sdk(studies=["STUDY-002"], base_url="https://b.imednetapi.com")
    sdk_b.aclose = AsyncMock()
    sdk_map = {"sponsor_a": sdk_a, "sponsor_b": sdk_b}

    worker_invocations: list[str] = []

    async def _tracking_worker(
        study_key: str,
        worker_sdk: Any,
        study_logger: StudyContextLogAdapter,
    ) -> str:
        worker_invocations.append(study_key)
        return study_key

    async_orch = AsyncMultiStudyOrchestrator(profile_resolver=sdk_map.__getitem__)
    with pytest.raises(OriginMismatchError) as exc_info:
        await async_orch.execute_pipeline(
            _tracking_worker,
            targets=[
                StudyTarget(
                    study_key="STUDY-001",
                    profile="sponsor_a",
                    base_url="https://a.imednetapi.com",
                ),
                StudyTarget(
                    study_key="STUDY-002",
                    profile="sponsor_b",
                    base_url="https://wrong.example.com",
                ),
            ],
        )

    assert isinstance(exc_info.value, OrchestratorError)
    assert exc_info.value.study_key == "STUDY-002"
    assert exc_info.value.profile == "sponsor_b"
    assert exc_info.value.target_base_url == "https://wrong.example.com"
    assert exc_info.value.sdk_base_url == "https://b.imednetapi.com"
    assert worker_invocations == []
    # SDKs already resolved during fail-fast validation are still closed
    sdk_a.aclose.assert_awaited_once_with()
    sdk_b.aclose.assert_awaited_once_with()

    # 2. Equivalent normalized origins pass validation (trailing slash, /api/v1, /api/v1/edc, default port)
    sync_sdk = _make_sync_sdk(
        studies=["STUDY-001", "STUDY-002"],
        base_url="https://a.imednetapi.com/api/v1",
    )
    sync_orch = MultiStudyOrchestrator(profile_resolver=lambda _p: sync_sdk)
    equiv_results = sync_orch.execute_pipeline(
        lambda s, sdk, log: s,
        targets=[
            StudyTarget(
                study_key="STUDY-001",
                profile="sponsor_a",
                base_url="https://a.imednetapi.com/",
            ),
            StudyTarget(
                study_key="STUDY-002",
                profile="sponsor_a",
                base_url="https://A.IMEDNETAPI.COM:443/api/v1/edc",
            ),
        ],
    )
    assert set(equiv_results) == {"sponsor_a:STUDY-001", "sponsor_a:STUDY-002"}
    assert equiv_results["sponsor_a:STUDY-001"]["status"] == "SUCCESS"
    assert equiv_results["sponsor_a:STUDY-002"]["status"] == "SUCCESS"
    sync_sdk.close.assert_called_once_with()


@pytest.mark.asyncio
async def test_async_orchestrator_parallel_profile_discovery_bounds_order_and_duplicates() -> None:
    """AsyncMultiStudyOrchestrator discovers profiles concurrently within max_workers and preserves order."""
    max_workers = 2
    active = 0
    peak_active = 0
    two_concurrent = asyncio.Event()
    release_first_wave = asyncio.Event()

    def _make_delayed_async_sdk(
        *,
        profile: str,
        studies: list[str],
        base_url: str,
        wait_for_release: bool = False,
    ) -> MagicMock:
        sdk = _make_async_sdk(studies=studies, base_url=base_url)

        async def _list() -> list[Study]:
            nonlocal active, peak_active
            active += 1
            peak_active = max(peak_active, active)
            if active >= max_workers:
                two_concurrent.set()
            try:
                if wait_for_release:
                    await asyncio.wait_for(two_concurrent.wait(), timeout=5.0)
                    await asyncio.wait_for(release_first_wave.wait(), timeout=5.0)
                else:
                    await asyncio.sleep(0)
                return [Study(study_key=s) for s in studies]
            finally:
                active -= 1

        sdk.studies.list = _list
        return sdk

    # sponsor_a waits until sponsor_b is also in flight, proving concurrent overlap;
    # sponsor_b finishes before sponsor_a, proving deterministic insertion ordering.
    sdk_a = _make_delayed_async_sdk(
        profile="sponsor_a",
        studies=["STUDY-001", "STUDY-A"],
        base_url="https://a.imednetapi.com",
        wait_for_release=True,
    )
    sdk_b = _make_delayed_async_sdk(
        profile="sponsor_b",
        studies=["STUDY-001", "STUDY-B"],
        base_url="https://b.imednetapi.com",
        wait_for_release=False,
    )
    sdk_c = _make_delayed_async_sdk(
        profile="sponsor_c",
        studies=["STUDY-001", "STUDY-C"],
        base_url="https://c.imednetapi.com",
        wait_for_release=False,
    )

    orchestrator = AsyncMultiStudyOrchestrator(
        sdks={"sponsor_a": sdk_a, "sponsor_b": sdk_b, "sponsor_c": sdk_c},
        max_workers=max_workers,
    )

    async def _release_when_concurrent() -> None:
        await asyncio.wait_for(two_concurrent.wait(), timeout=5.0)
        # Allow a loop turn so any unguarded third task would have entered if not bounded.
        await asyncio.sleep(0.02)
        release_first_wave.set()

    releaser = asyncio.create_task(_release_when_concurrent())
    try:
        targets = await orchestrator.resolve_study_targets()
    finally:
        await releaser

    assert peak_active == max_workers
    assert [(t.profile, t.study_key, t.base_url) for t in targets] == [
        ("sponsor_a", "STUDY-001", "https://a.imednetapi.com"),
        ("sponsor_a", "STUDY-A", "https://a.imednetapi.com"),
        ("sponsor_b", "STUDY-001", "https://b.imednetapi.com"),
        ("sponsor_b", "STUDY-B", "https://b.imednetapi.com"),
        ("sponsor_c", "STUDY-001", "https://c.imednetapi.com"),
        ("sponsor_c", "STUDY-C", "https://c.imednetapi.com"),
    ]

    # Verify whitelist/blacklist filtering preserves profile order and duplicate study_keys.
    active = 0
    peak_active = 0
    two_concurrent.clear()
    release_first_wave.set()
    filtered = await orchestrator.resolve_study_targets(
        whitelist={"STUDY-001", "sponsor_c:STUDY-C"}
    )
    assert [(t.profile, t.study_key) for t in filtered] == [
        ("sponsor_a", "STUDY-001"),
        ("sponsor_b", "STUDY-001"),
        ("sponsor_c", "STUDY-001"),
        ("sponsor_c", "STUDY-C"),
    ]


@pytest.mark.asyncio
async def test_async_orchestrator_parallel_profile_discovery_propagates_exceptions() -> None:
    """AsyncMultiStudyOrchestrator propagates discovery exceptions immediately."""
    sdk_ok = _make_async_sdk(studies=["STUDY-001"], base_url="https://a.imednetapi.com")
    sdk_fail = _make_async_sdk(studies=[], base_url="https://b.imednetapi.com")
    sdk_fail.studies.list = AsyncMock(side_effect=RuntimeError("profile b discovery failed"))

    orchestrator = AsyncMultiStudyOrchestrator(
        sdks={"sponsor_a": sdk_ok, "sponsor_b": sdk_fail},
        max_workers=2,
    )

    with pytest.raises(RuntimeError, match="profile b discovery failed"):
        await orchestrator.resolve_study_targets()


def test_sync_orchestrator_parallel_profile_discovery_bounds_order_and_exceptions() -> None:
    """MultiStudyOrchestrator offloads multi-profile discovery concurrently and respects max_workers."""
    max_workers = 2
    lock = threading.Lock()
    active = 0
    peak_active = 0
    concurrent_barrier = threading.Barrier(max_workers, timeout=5.0)

    def _make_blocking_sync_sdk(
        *,
        studies: list[str],
        base_url: str,
        use_barrier: bool,
    ) -> MagicMock:
        sdk = _make_sync_sdk(studies=studies, base_url=base_url)

        def _list() -> list[Study]:
            nonlocal active, peak_active
            with lock:
                active += 1
                peak_active = max(peak_active, active)
            try:
                if use_barrier:
                    concurrent_barrier.wait()
                return [Study(study_key=s) for s in studies]
            finally:
                with lock:
                    active -= 1

        sdk.studies.list.side_effect = _list
        return sdk

    # sponsor_a and sponsor_b both wait on a 2-party Barrier; this can only succeed
    # if MultiStudyOrchestrator offloads their blocking studies.list() calls concurrently.
    sdk_a = _make_blocking_sync_sdk(
        studies=["STUDY-001", "STUDY-A"],
        base_url="https://a.imednetapi.com",
        use_barrier=True,
    )
    sdk_b = _make_blocking_sync_sdk(
        studies=["STUDY-001", "STUDY-B"],
        base_url="https://b.imednetapi.com",
        use_barrier=True,
    )
    sdk_c = _make_blocking_sync_sdk(
        studies=["STUDY-001", "STUDY-C"],
        base_url="https://c.imednetapi.com",
        use_barrier=False,
    )

    orchestrator = MultiStudyOrchestrator(
        sdks={"sponsor_a": sdk_a, "sponsor_b": sdk_b, "sponsor_c": sdk_c},
        max_workers=max_workers,
    )
    targets = orchestrator.resolve_study_targets()

    assert peak_active == max_workers
    assert [(t.profile, t.study_key, t.base_url) for t in targets] == [
        ("sponsor_a", "STUDY-001", "https://a.imednetapi.com"),
        ("sponsor_a", "STUDY-A", "https://a.imednetapi.com"),
        ("sponsor_b", "STUDY-001", "https://b.imednetapi.com"),
        ("sponsor_b", "STUDY-B", "https://b.imednetapi.com"),
        ("sponsor_c", "STUDY-001", "https://c.imednetapi.com"),
        ("sponsor_c", "STUDY-C", "https://c.imednetapi.com"),
    ]

    # Single-SDK and single-profile orchestrators keep offload_threads=False.
    single_sdk_orch = MultiStudyOrchestrator(_make_sync_sdk(studies=["STUDY-001"]))
    assert single_sdk_orch._adapter is not None
    assert single_sdk_orch._adapter._offload_threads is False

    single_profile_orch = MultiStudyOrchestrator(
        sdks={"only_profile": _make_sync_sdk(studies=["STUDY-001"])}
    )
    adapted_only = single_profile_orch._async_orchestrator.profile_sdks["only_profile"]
    assert getattr(adapted_only, "_offload_threads", None) is False

    # Discovery exception in any sync profile propagates immediately.
    sdk_ok = _make_sync_sdk(studies=["STUDY-001"], base_url="https://a.imednetapi.com")
    sdk_fail = _make_sync_sdk(studies=[], base_url="https://b.imednetapi.com")
    sdk_fail.studies.list.side_effect = RuntimeError("sync profile b discovery failed")
    failing_orch = MultiStudyOrchestrator(
        sdks={"sponsor_a": sdk_ok, "sponsor_b": sdk_fail},
        max_workers=2,
    )
    with pytest.raises(RuntimeError, match="sync profile b discovery failed"):
        failing_orch.resolve_study_targets()
