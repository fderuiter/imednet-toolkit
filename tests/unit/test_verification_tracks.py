"""Unit tests for shared VerificationReporter, baselines, drift collection, and CI workflows."""

from __future__ import annotations

import importlib.util
import json
import os
import signal
import subprocess
import sys
import threading
import time
import warnings
from pathlib import Path
from unittest.mock import MagicMock

import pyarrow as pa
import pytest
import yaml
from tests.core import test_fuzz, test_performance
from tests.live.test_drift_postman import test_postman_collection_drift as run_drift_check
from tests.utils.verification_reporter import VerificationReporter

import imednet.models.engine as engine_module
from imednet.models.contract import ContractBuilder
from imednet.models.verification import VerificationReport

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
HAS_ATHERIS = importlib.util.find_spec("atheris") is not None
_ORIG_RUN_FUZZER = test_fuzz.run_fuzzer


def _crashing_target(data: bytes) -> None:
    if len(data) > 0:
        raise RuntimeError("simulated fuzz crash")


def _crashing_run_fuzzer(
    runs: int,
    corpus_dir: str,
    seed_dir: str,
    artifact_dir: str,
    max_total_time: int = 0,
    unit_timeout: int = 10,
    reproducer_path: str | None = None,
) -> None:
    _ORIG_RUN_FUZZER(
        runs,
        corpus_dir,
        seed_dir,
        artifact_dir,
        max_total_time,
        unit_timeout,
        reproducer_path,
        custom_target=_crashing_target,
        instrument=False,
    )


def _hanging_target(_data: bytes) -> None:
    time.sleep(5.0)


def _hanging_run_fuzzer(
    runs: int,
    corpus_dir: str,
    seed_dir: str,
    artifact_dir: str,
    max_total_time: int = 0,
    unit_timeout: int = 1,
    reproducer_path: str | None = None,
) -> None:
    _ORIG_RUN_FUZZER(
        runs,
        corpus_dir,
        seed_dir,
        artifact_dir,
        max_total_time,
        unit_timeout,
        reproducer_path,
        custom_target=_hanging_target,
        instrument=False,
    )


def test_verification_reporter_emits_report_even_on_assertion_failure(tmp_path: Path) -> None:
    with pytest.raises(AssertionError, match="boom"):
        with VerificationReporter("validation", report_dir=tmp_path) as reporter:
            reporter.add_metric("items_checked", 42.0, unit="count")
            assert False, "boom"

    report_path = tmp_path / "validation_report.json"
    assert report_path.exists()
    parsed = VerificationReport.model_validate_json(report_path.read_text(encoding="utf-8"))
    assert parsed.status == "failed"
    assert parsed.track == "validation"
    assert len(parsed.violations) == 1
    assert parsed.violations[0].violation_type == "AssertionError"
    assert "boom" in parsed.violations[0].message
    assert parsed.metrics[0].name == "items_checked"


@pytest.mark.parametrize("slow_metric", test_performance.BENCHMARK_METRICS)
def test_performance_suite_fails_and_writes_failed_report_on_2x_slowdown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    slow_metric: str,
) -> None:
    baseline_path = tmp_path / "performance_baseline.json"
    baseline_payload = {
        "version": "1.0",
        "record_count": 50,
        "calibration_iterations": 100,
        "median_runs": 3,
        "max_regression_tolerance": 0.45,
        "reference_calibration_seconds": 0.05,
        "metrics": {
            "record_generation_latency": {"static_ceiling_seconds": 4.5, "normalized_ratio": 2.0},
            "mongo_conversion_latency": {"static_ceiling_seconds": 0.35, "normalized_ratio": 1.0},
            "snowflake_arrow_conversion_latency": {
                "static_ceiling_seconds": 1.25,
                "normalized_ratio": 1.5,
            },
            "neo4j_conversion_latency": {"static_ceiling_seconds": 0.2, "normalized_ratio": 0.5},
        },
    }
    baseline_path.write_text(json.dumps(baseline_payload), encoding="utf-8")

    monkeypatch.setattr(test_performance, "calibrate_runner_cpu", lambda **_: 0.05)

    def fake_run_benchmarks(_record_count: int = 50) -> dict[str, float]:
        sample = {
            "record_generation_latency": 0.10,
            "mongo_conversion_latency": 0.05,
            "snowflake_arrow_conversion_latency": 0.075,
            "neo4j_conversion_latency": 0.025,
        }
        sample[slow_metric] *= 2.0
        return sample

    monkeypatch.setattr(test_performance, "run_benchmarks", fake_run_benchmarks)

    report_dir = tmp_path / "reports"
    with pytest.raises(AssertionError, match=slow_metric):
        test_performance.evaluate_performance_suite(
            baseline_path=baseline_path,
            update_baseline=False,
            report_dir=report_dir,
        )

    report_file = report_dir / "performance_report.json"
    assert report_file.exists()
    report = VerificationReport.model_validate_json(report_file.read_text(encoding="utf-8"))
    assert report.status == "failed"
    assert any(slow_metric in v.message for v in report.violations)


def test_performance_suite_update_baseline_rewrites_committed_ratios(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    baseline_path = tmp_path / "performance_baseline.json"
    baseline_payload = {
        "version": "1.0",
        "record_count": 50,
        "calibration_iterations": 100,
        "median_runs": 3,
        "max_regression_tolerance": 0.45,
        "reference_calibration_seconds": 0.01,
        "metrics": {
            m: {"static_ceiling_seconds": 5.0, "normalized_ratio": 999.0}
            for m in test_performance.BENCHMARK_METRICS
        },
    }
    baseline_path.write_text(json.dumps(baseline_payload), encoding="utf-8")

    monkeypatch.setattr(test_performance, "calibrate_runner_cpu", lambda **_: 0.10)
    monkeypatch.setattr(
        test_performance,
        "run_benchmarks",
        lambda _rc=50: {
            "record_generation_latency": 0.40,
            "mongo_conversion_latency": 0.05,
            "snowflake_arrow_conversion_latency": 0.30,
            "neo4j_conversion_latency": 0.02,
        },
    )

    report_dir = tmp_path / "reports"
    test_performance.evaluate_performance_suite(
        baseline_path=baseline_path,
        update_baseline=True,
        report_dir=report_dir,
    )

    updated = json.loads(baseline_path.read_text(encoding="utf-8"))
    assert updated["metrics"]["record_generation_latency"]["normalized_ratio"] == pytest.approx(4.0)
    assert updated["metrics"]["mongo_conversion_latency"]["normalized_ratio"] == pytest.approx(0.5)
    assert updated["metrics"]["snowflake_arrow_conversion_latency"][
        "normalized_ratio"
    ] == pytest.approx(3.0)
    assert updated["metrics"]["neo4j_conversion_latency"]["normalized_ratio"] == pytest.approx(0.2)

    report = VerificationReport.model_validate_json(
        (report_dir / "performance_report.json").read_text(encoding="utf-8")
    )
    assert report.status == "passed"


def test_performance_benchmarks_isolate_gc_between_timed_phases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gc_calls = 0

    def fake_collect() -> int:
        nonlocal gc_calls
        gc_calls += 1
        return 0

    monkeypatch.setattr(test_performance.gc, "collect", fake_collect)

    test_performance.calibrate_runner_cpu(runs=2, iterations=10)
    assert gc_calls == 2

    gc_calls = 0
    results = test_performance.run_benchmarks(record_count=10)
    assert set(results) == set(test_performance.BENCHMARK_METRICS)
    assert gc_calls == len(test_performance.BENCHMARK_METRICS)

    assert test_performance.gc.isenabled()
    with pytest.raises(RuntimeError, match="boom"):
        with test_performance._gc_isolated():
            assert not test_performance.gc.isenabled()
            raise RuntimeError("boom")
    assert test_performance.gc.isenabled()


def test_postman_drift_checks_all_endpoints_and_records_every_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IMEDNET_VERIFICATION_REPORT_DIR", str(tmp_path))

    called_paths: list[str] = []

    class DummyEndpoint:
        def __init__(self, endpoint_name: str) -> None:
            self._endpoint_name = endpoint_name

        def _get_endpoint_path(self, sk: str | None) -> str:
            return f"/api/v1/{self._endpoint_name}/{sk or 'root'}"

    class DummySDK:
        def __init__(self) -> None:
            self._client = MagicMock()

        def __getattr__(self, name: str) -> DummyEndpoint:
            return DummyEndpoint(name)

    sdk = DummySDK()

    def fake_client_get(path: str):
        called_paths.append(path)
        resp = MagicMock()
        if "/studies/" in path or "/codings/" in path:
            resp.json.return_value = {"data": [{"unexpectedDriftField": True}]}
        else:
            resp.json.return_value = {"data": []}
        return resp

    sdk._client.get.side_effect = fake_client_get

    with pytest.raises(AssertionError, match="Postman schema drift detected"):
        run_drift_check(sdk, "STUDY1", monkeypatch)  # type: ignore[arg-type]

    # All discovered endpoints were checked rather than aborting on the first mismatch
    assert len(called_paths) > 2
    drift_report_path = tmp_path / "drift_report.json"
    assert drift_report_path.exists()
    drift_report = VerificationReport.model_validate_json(
        drift_report_path.read_text(encoding="utf-8")
    )
    assert drift_report.status == "failed"
    assert drift_report.track == "drift"
    violation_msgs = "\n".join(v.message for v in drift_report.violations)
    assert "studies" in violation_msgs
    assert "codings" in violation_msgs
    assert len(drift_report.violations) >= 2


def test_verification_workflows_enforce_reports_caching_and_deep_fuzzing() -> None:
    ci_raw = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
    assurance_raw = (WORKFLOWS / "main-assurance.yml").read_text(encoding="utf-8")
    assert not (WORKFLOWS / "performance.yml").exists()
    assert not (WORKFLOWS / "fuzzing-deep.yml").exists()

    ci_wf = yaml.safe_load(ci_raw)
    assurance_wf = yaml.safe_load(assurance_raw)

    for wf_label, wf in (("ci.yml", ci_wf), ("main-assurance.yml", assurance_wf)):
        fast_steps = wf["jobs"]["fast-checks"]["steps"]
        perf_run = next(
            s
            for s in fast_steps
            if "pytest tests/core/test_performance.py -m performance" in s.get("run", "")
        )
        assert perf_run.get("id") == "run-performance", wf_label
        expected_perf_guard = (
            "always() && !cancelled() && "
            "(steps.run-performance.outcome == 'success' || "
            "steps.run-performance.outcome == 'failure')"
        )
        perf_agg = next(
            s
            for s in fast_steps
            if "aggregate_verification.py --report-dir reports/verification --expect-track performance"
            in s.get("run", "")
        )
        assert " ".join(str(perf_agg["if"]).split()) == expected_perf_guard, wf_label
        perf_upload = next(
            s for s in fast_steps if s.get("name") == "Save Performance Verification Artifact"
        )
        assert " ".join(str(perf_upload["if"]).split()) == expected_perf_guard, wf_label
        assert perf_upload["with"]["path"] == "reports/verification/performance_report.json"
        assert perf_upload["with"]["if-no-files-found"] == "error"

    expected_restore_key = (
        "fuzz-corpus-${{ runner.os }}-sha256-restore-${{ github.run_id }}-${{ github.run_attempt }}"
    )
    expected_restore_prefixes = [
        "fuzz-corpus-${{ runner.os }}-sha256-",
        "fuzz-corpus-${{ runner.os }}-",
    ]
    expected_save_key = (
        "fuzz-corpus-${{ runner.os }}-sha256-${{ hashFiles('.cache/verification/fuzz_corpus/**') }}"
    )
    expected_non_empty_digest = "hashFiles('.cache/verification/fuzz_corpus/**') != ''"
    expected_matched_key_guard = (
        "steps.restore-fuzz-corpus.outputs.cache-matched-key != "
        "format('fuzz-corpus-{0}-sha256-{1}', runner.os, "
        "hashFiles('.cache/verification/fuzz_corpus/**'))"
    )
    legacy_static_key = "fuzz-corpus-${{ runner.os }}-${{ github.sha }}"

    assert legacy_static_key not in ci_raw
    assert legacy_static_key not in assurance_raw

    ci_fast_job = ci_wf["jobs"]["fast-checks"]
    assert ci_fast_job["needs"] == ["plan"]
    assert ci_fast_job["permissions"] == {"contents": "read"}
    ci_fast_steps = ci_fast_job["steps"]
    ci_fast_runs = [s.get("run", "") for s in ci_fast_steps if "run" in s]
    assert not any("pip install" in r for r in ci_fast_runs)
    assert any(s.get("uses") == "./.github/actions/setup-workspace" for s in ci_fast_steps)
    assert any("25,000 iterations" in s.get("name", "") for s in ci_fast_steps)

    assurance_triggers = assurance_wf.get("on") or assurance_wf.get(True)
    assert "schedule" in assurance_triggers and "workflow_dispatch" in assurance_triggers
    deep_job = assurance_wf["jobs"]["deep-fuzzing"]
    assert deep_job["permissions"] == {"contents": "read"}
    deep_steps = deep_job["steps"]
    assert any(s.get("uses") == "./.github/actions/setup-workspace" for s in deep_steps)

    action = yaml.safe_load(
        (ROOT / ".github/actions/setup-workspace/action.yml").read_text(encoding="utf-8")
    )
    action_steps = action["runs"]["steps"]
    action_setup_uv = next(
        s for s in action_steps if str(s.get("uses", "")).startswith("astral-sh/setup-uv@")
    )
    assert len(action_setup_uv["uses"].split("@", 1)[1]) == 40
    assert action_setup_uv["with"]["enable-cache"] == "false"

    assurance_fast_steps = assurance_wf["jobs"]["fast-checks"]["steps"]
    for steps, expect_save, expected_fuzz_id in (
        (ci_fast_steps, False, "run-fuzzing"),
        (assurance_fast_steps, True, "run-fuzzing"),
        (deep_steps, True, "run-deep-fuzzing"),
    ):
        for step in steps:
            if "uses" in step and not str(step["uses"]).startswith("./.github/actions/"):
                assert len(step["uses"].split("@", 1)[1]) == 40

        fuzz_run = next(
            s for s in steps if "pytest tests/core/test_fuzz.py -m fuzzing" in s.get("run", "")
        )
        assert fuzz_run.get("id") == expected_fuzz_id
        expected_fuzz_guard = (
            "always() && !cancelled() && "
            f"(steps.{expected_fuzz_id}.outcome == 'success' || "
            f"steps.{expected_fuzz_id}.outcome == 'failure')"
        )

        aggregate_step = next(
            s
            for s in steps
            if "aggregate_verification.py --report-dir reports/verification --expect-track fuzzing"
            in s.get("run", "")
        )
        assert " ".join(str(aggregate_step["if"]).split()) == expected_fuzz_guard

        upload_step = next(
            s
            for s in steps
            if s.get("with", {}).get("path") == "reports/verification/fuzzing_report.json"
        )
        assert " ".join(str(upload_step["if"]).split()) == expected_fuzz_guard
        assert upload_step["with"]["if-no-files-found"] == "error"

        crash_upload = next(s for s in steps if s.get("name") == "Upload Fuzzing Crash Artifacts")
        assert crash_upload["uses"].startswith("actions/upload-artifact@")
        assert (
            crash_upload["if"]
            == "always() && hashFiles('.cache/verification/fuzz_artifacts/**') != ''"
        )
        assert crash_upload["with"]["path"] == ".cache/verification/fuzz_artifacts/"
        assert crash_upload["with"]["if-no-files-found"] == "error"
        assert crash_upload["with"]["retention-days"] == 14

        restore_corpus = next(s for s in steps if s.get("id") == "restore-fuzz-corpus")
        assert restore_corpus["uses"].startswith("actions/cache/restore@")
        assert restore_corpus["with"]["path"] == ".cache/verification/fuzz_corpus/"
        assert restore_corpus["with"]["key"] == expected_restore_key
        restore_prefixes = [
            line.strip()
            for line in restore_corpus["with"]["restore-keys"].splitlines()
            if line.strip()
        ]
        assert restore_prefixes == expected_restore_prefixes

        if expect_save:
            save_corpus = next(s for s in steps if s.get("name") == "Save Fuzzing Corpus Cache")
            assert save_corpus["uses"].startswith("actions/cache/save@")
            assert save_corpus["with"]["path"] == ".cache/verification/fuzz_corpus/"
            assert save_corpus["with"]["key"] == expected_save_key
            save_cond = " ".join(str(save_corpus["if"]).split())
            assert save_cond.startswith("always() &&")
            assert expected_non_empty_digest in save_cond
            assert expected_matched_key_guard in save_cond
            assert "cache-hit" not in save_cond

    ci_fuzz_run = next(s for s in ci_fast_steps if "25,000 iterations" in s.get("name", ""))
    assert ci_fuzz_run["env"]["IMEDNET_FUZZ_RUNS"] == "25000"
    assert ci_fuzz_run["env"]["IMEDNET_FUZZ_MAX_TOTAL_TIME"] == "600"
    assert ci_fuzz_run["env"]["IMEDNET_FUZZ_UNIT_TIMEOUT"] == "10"

    assurance_save_cond = " ".join(
        str(
            next(s for s in assurance_fast_steps if s.get("name") == "Save Fuzzing Corpus Cache")[
                "if"
            ]
        ).split()
    )
    assert "github.event_name == 'push'" in assurance_save_cond
    assert "github.ref == 'refs/heads/main'" in assurance_save_cond

    deep_fuzz_run = next(s for s in deep_steps if "1,000,000 iterations" in s.get("name", ""))
    assert deep_fuzz_run["env"]["IMEDNET_FUZZ_RUNS"] == "1000000"
    assert deep_fuzz_run["env"]["IMEDNET_FUZZ_MAX_TOTAL_TIME"] == "2100"
    assert deep_fuzz_run["env"]["IMEDNET_FUZZ_UNIT_TIMEOUT"] == "10"
    deep_save_cond = " ".join(
        str(
            next(s for s in deep_steps if s.get("name") == "Save Fuzzing Corpus Cache")["if"]
        ).split()
    )
    assert "refs/heads/main" not in deep_save_cond
    assert "github.event_name" not in deep_save_cond

    deep_upload = next(s for s in deep_steps if s.get("name") == "Save Verification Artifact")
    assert deep_upload["with"]["name"] == "deep-fuzzing-report"
    assert deep_upload["with"]["path"] == "reports/verification/fuzzing_report.json"
    assert deep_upload["with"]["if-no-files-found"] == "error"

    deep_crash_upload = next(
        s for s in deep_steps if s.get("name") == "Upload Fuzzing Crash Artifacts"
    )
    assert deep_crash_upload["with"]["name"] == "deep-fuzzing-crash-artifacts"

    live_wf = yaml.safe_load((WORKFLOWS / "live-tests.yml").read_text(encoding="utf-8"))
    live_steps = live_wf["jobs"]["live-validation"]["steps"]
    live_run = next(s for s in live_steps if s.get("id") == "live_tests")
    assert live_run.get("continue-on-error") is True
    live_upload = next(s for s in live_steps if s.get("name") == "Save Verification Artifact")
    assert (
        " ".join(str(live_upload["if"]).split()) == "always() && !cancelled() && "
        "(steps.live_tests.outcome == 'success' || steps.live_tests.outcome == 'failure')"
    )
    assert live_upload["with"]["path"] == "reports/verification/drift_report.json"
    assert live_upload["with"]["if-no-files-found"] == "error"


def test_verification_reporter_flushes_on_sigint_and_sigterm_and_skips_only_skipped(
    tmp_path: Path,
) -> None:
    sigint_dir = tmp_path / "sigint"
    with pytest.raises(KeyboardInterrupt):
        with VerificationReporter("fuzzing", report_dir=sigint_dir) as reporter:
            reporter.add_metric("fuzz_iterations", 10.0, unit="runs")
            raise KeyboardInterrupt("user interrupt")

    sigint_report = VerificationReport.model_validate_json(
        (sigint_dir / "fuzzing_report.json").read_text(encoding="utf-8")
    )
    assert sigint_report.status == "failed"
    assert sigint_report.violations[0].violation_type == "KeyboardInterrupt"
    assert "user interrupt" in sigint_report.violations[0].message

    sigterm_dir = tmp_path / "sigterm"
    prev_handler = signal.getsignal(signal.SIGTERM)
    with pytest.raises(SystemExit) as exc_info:
        with VerificationReporter("fuzzing", report_dir=sigterm_dir):
            os.kill(os.getpid(), signal.SIGTERM)
    assert exc_info.value.code == 128 + signal.SIGTERM
    assert signal.getsignal(signal.SIGTERM) == prev_handler

    sigterm_report = VerificationReport.model_validate_json(
        (sigterm_dir / "fuzzing_report.json").read_text(encoding="utf-8")
    )
    assert sigterm_report.status == "failed"
    assert sigterm_report.violations[0].violation_type == "SIGTERM"

    skipped_dir = tmp_path / "skipped"
    with pytest.raises(pytest.skip.Exception):
        with VerificationReporter("fuzzing", report_dir=skipped_dir):
            pytest.skip("optional dependency unavailable")
    assert not (skipped_dir / "fuzzing_report.json").exists()


def test_contract_builder_ingest_postman_data_and_zero_disk_dynamic_model(
    tmp_path: Path,
) -> None:
    seed_path = ROOT / "tests" / "core" / "corpora" / "fuzz_seeds" / "postman_contract.json"
    raw_bytes = seed_path.read_bytes()

    from_file = ContractBuilder()
    from_file.ingest_postman(str(seed_path))

    from_memory = ContractBuilder()
    from_memory.ingest_postman_data(json.loads(raw_bytes))

    assert from_memory.contract.model_dump() == from_file.contract.model_dump()
    assert {"Study", "Record", "Coding"} <= set(from_memory.contract.models)

    non_dict = ContractBuilder()
    non_dict.ingest_postman_data(["not", "a", "dict"])
    assert non_dict.contract.models == {}

    prev_cache = engine_module._CONTRACT_CACHE
    try:
        test_fuzz._ingest_dynamic_model_bytes(raw_bytes, ContractBuilder, engine_module)
        assert engine_module._CONTRACT_CACHE is not None
        assert "Study" in engine_module._CONTRACT_CACHE.models
        assert not (tmp_path / "fuzz_postman.json").exists()
    finally:
        engine_module._CONTRACT_CACHE = prev_cache


def test_fuzz_env_resolvers_and_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("IMEDNET_FUZZ_MAX_TOTAL_TIME", raising=False)
    monkeypatch.delenv("IMEDNET_FUZZ_UNIT_TIMEOUT", raising=False)
    monkeypatch.delenv("IMEDNET_FUZZ_REPRODUCER", raising=False)
    assert test_fuzz._resolve_fuzz_max_total_time() == 0
    assert test_fuzz._resolve_fuzz_unit_timeout() == 10
    assert test_fuzz._resolve_fuzz_reproducer() is None

    monkeypatch.setenv("IMEDNET_FUZZ_MAX_TOTAL_TIME", "600")
    monkeypatch.setenv("IMEDNET_FUZZ_UNIT_TIMEOUT", "15")
    repro_file = tmp_path / "crash-sample"
    repro_file.write_bytes(b"{}")
    monkeypatch.setenv("IMEDNET_FUZZ_REPRODUCER", str(repro_file))
    assert test_fuzz._resolve_fuzz_max_total_time() == 600
    assert test_fuzz._resolve_fuzz_unit_timeout() == 15
    assert test_fuzz._resolve_fuzz_reproducer() == repro_file

    monkeypatch.setenv("IMEDNET_FUZZ_MAX_TOTAL_TIME", "-1")
    with pytest.raises(ValueError, match="IMEDNET_FUZZ_MAX_TOTAL_TIME"):
        test_fuzz._resolve_fuzz_max_total_time()

    monkeypatch.setenv("IMEDNET_FUZZ_UNIT_TIMEOUT", "0")
    with pytest.raises(ValueError, match="IMEDNET_FUZZ_UNIT_TIMEOUT"):
        test_fuzz._resolve_fuzz_unit_timeout()

    monkeypatch.setenv("IMEDNET_FUZZ_REPRODUCER", str(tmp_path / "missing-crash"))
    with pytest.raises(FileNotFoundError, match="IMEDNET_FUZZ_REPRODUCER"):
        test_fuzz._resolve_fuzz_reproducer()


@pytest.mark.skipif(not HAS_ATHERIS, reason="atheris requires Python >= 3.12 on POSIX")
def test_fuzzing_crash_and_timeout_write_artifacts_with_sizes_and_replay_reproducer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    crash_cache = tmp_path / "crash_cache"
    crash_reports = tmp_path / "crash_reports"
    monkeypatch.setenv("IMEDNET_VERIFICATION_CACHE_DIR", str(crash_cache))
    monkeypatch.setenv("IMEDNET_VERIFICATION_REPORT_DIR", str(crash_reports))
    monkeypatch.setenv("IMEDNET_FUZZ_RUNS", "5")
    monkeypatch.setenv("IMEDNET_FUZZ_MAX_TOTAL_TIME", "10")
    monkeypatch.setenv("IMEDNET_FUZZ_UNIT_TIMEOUT", "2")
    monkeypatch.delenv("IMEDNET_FUZZ_REPRODUCER", raising=False)
    monkeypatch.setattr(test_fuzz, "run_fuzzer", _crashing_run_fuzzer)

    # Ensure native pyarrow threads and a background thread are active in the parent process
    pa.Table.from_pylist([{"id": 1}])
    stop_bg_thread = threading.Event()
    bg_thread = threading.Thread(target=stop_bg_thread.wait, daemon=True)
    bg_thread.start()
    try:
        with warnings.catch_warnings(record=True) as caught_warnings:
            warnings.simplefilter("always", DeprecationWarning)

            with pytest.raises(AssertionError, match="Fuzzer process exited with code"):
                test_fuzz.test_fuzzing()

            crash_artifacts = list((crash_cache / "fuzz_artifacts").glob("crash-*"))
            assert len(crash_artifacts) == 1
            crash_file = crash_artifacts[0]
            crash_size = crash_file.stat().st_size
            assert crash_size > 0
            assert not (crash_cache / "fuzz_postman.json").exists()

            crash_report = VerificationReport.model_validate_json(
                (crash_reports / "fuzzing_report.json").read_text(encoding="utf-8")
            )
            assert crash_report.status == "failed"
            assert any(
                f"{crash_file.name} ({crash_size} bytes)" in v.message
                for v in crash_report.violations
            )

            # Replay the captured crash artifact locally via IMEDNET_FUZZ_REPRODUCER
            replay_reports = tmp_path / "replay_reports"
            monkeypatch.setenv("IMEDNET_VERIFICATION_REPORT_DIR", str(replay_reports))
            monkeypatch.setenv("IMEDNET_FUZZ_REPRODUCER", str(crash_file))
            with pytest.raises(AssertionError, match="Fuzzer process exited with code"):
                test_fuzz.test_fuzzing()
            replay_report = VerificationReport.model_validate_json(
                (replay_reports / "fuzzing_report.json").read_text(encoding="utf-8")
            )
            assert replay_report.status == "failed"
            assert crash_file.name in replay_report.summary

            # Simulate a per-unit timeout (-timeout=1) and verify timeout-* artifact retention
            timeout_cache = tmp_path / "timeout_cache"
            timeout_reports = tmp_path / "timeout_reports"
            monkeypatch.delenv("IMEDNET_FUZZ_REPRODUCER", raising=False)
            monkeypatch.setenv("IMEDNET_VERIFICATION_CACHE_DIR", str(timeout_cache))
            monkeypatch.setenv("IMEDNET_VERIFICATION_REPORT_DIR", str(timeout_reports))
            monkeypatch.setenv("IMEDNET_FUZZ_UNIT_TIMEOUT", "1")
            monkeypatch.setattr(test_fuzz, "run_fuzzer", _hanging_run_fuzzer)

            with pytest.raises(AssertionError, match="Fuzzer process exited with code"):
                test_fuzz.test_fuzzing()

            timeout_artifacts = list((timeout_cache / "fuzz_artifacts").glob("timeout-*"))
            assert len(timeout_artifacts) == 1
            timeout_file = timeout_artifacts[0]
            timeout_size = timeout_file.stat().st_size
            timeout_report = VerificationReport.model_validate_json(
                (timeout_reports / "fuzzing_report.json").read_text(encoding="utf-8")
            )
            assert timeout_report.status == "failed"
            assert any(
                f"{timeout_file.name} ({timeout_size} bytes)" in v.message
                for v in timeout_report.violations
            )
    finally:
        stop_bg_thread.set()
        bg_thread.join(timeout=1.0)

    deprecation_warnings = [
        w for w in caught_warnings if issubclass(w.category, DeprecationWarning)
    ]
    assert deprecation_warnings == [], (
        "Expected zero DeprecationWarning alerts during fuzzing runs, got: "
        f"{[str(w.message) for w in deprecation_warnings]}"
    )


@pytest.mark.skipif(not HAS_ATHERIS, reason="atheris requires Python >= 3.12 on POSIX")
@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_pytest_fuzzing_signal_terminates_child_and_writes_aggregatable_report(
    tmp_path: Path,
    sig: signal.Signals,
) -> None:
    cache_dir = tmp_path / "cache"
    report_dir = tmp_path / "reports"
    base_env = {k: v for k, v in os.environ.items() if not k.startswith("COV_CORE_")}
    env = {
        **base_env,
        "IMEDNET_VERIFICATION_CACHE_DIR": str(cache_dir),
        "IMEDNET_VERIFICATION_REPORT_DIR": str(report_dir),
        "IMEDNET_FUZZ_RUNS": "100000",
        "IMEDNET_FUZZ_MAX_TOTAL_TIME": "60",
    }
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "pytest",
            "tests/core/test_fuzz.py",
            "-m",
            "fuzzing",
            "-o",
            "addopts=",
            "-o",
            "log_cli=false",
        ],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 20.0
        while not (cache_dir / "fuzz_artifacts").is_dir():
            assert proc.poll() is None, "pytest exited before entering VerificationReporter"
            assert time.monotonic() < deadline, "Timed out waiting for fuzzer startup"
            time.sleep(0.05)
        time.sleep(0.2)
        proc.send_signal(sig)
        stdout, stderr = proc.communicate(timeout=30.0)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)

    assert proc.returncode != 0, f"Expected non-zero exit on {sig.name}: {stdout}\n{stderr}"
    report_path = report_dir / "fuzzing_report.json"
    assert report_path.is_file(), f"Missing fuzzing_report.json on {sig.name}: {stdout}\n{stderr}"
    parsed = VerificationReport.model_validate_json(report_path.read_text(encoding="utf-8"))
    assert parsed.status == "failed"
    assert parsed.track == "fuzzing"
    assert any(sig.name in v.message or v.violation_type == sig.name for v in parsed.violations)

    agg = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "aggregate_verification.py"),
            "--report-dir",
            str(report_dir),
            "--expect-track",
            "fuzzing",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert agg.returncode == 1
    assert "Detected 1 verification violations." in agg.stdout
    assert "in track `fuzzing`:" in agg.stdout
    assert "Missing expected verification track" not in agg.stdout
    assert "malformed" not in agg.stdout


def test_disable_inherited_coverage_in_worker_stops_active_cov(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import types

    stopped = False

    class _DummyCov:
        _auto_save = True

        def _atexit(self) -> None:
            return None

        def stop(self) -> None:
            nonlocal stopped
            stopped = True

    fake_embed = types.ModuleType("pytest_cov.embed")
    fake_embed._active_cov = _DummyCov()  # type: ignore[attr-defined]
    monkeypatch.setenv("COV_CORE_SOURCE", "imednet")
    monkeypatch.setenv("COV_CORE_DATAFILE", ".coverage")
    monkeypatch.setitem(sys.modules, "pytest_cov.embed", fake_embed)

    with test_fuzz._without_cov_core_env():
        assert "COV_CORE_SOURCE" not in os.environ
        assert "COV_CORE_DATAFILE" not in os.environ
    assert os.environ["COV_CORE_SOURCE"] == "imednet"
    assert os.environ["COV_CORE_DATAFILE"] == ".coverage"

    test_fuzz._disable_inherited_coverage_in_worker()

    assert "COV_CORE_SOURCE" not in os.environ
    assert "COV_CORE_DATAFILE" not in os.environ
    assert stopped is True
    assert fake_embed._active_cov is None  # type: ignore[attr-defined]


def test_resolve_fuzz_rss_limit_mb_accounts_for_inherited_ru_maxrss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import types

    class _FakeRUsage:
        def __init__(self, ru_maxrss: int) -> None:
            self.ru_maxrss = ru_maxrss

    fake_resource = types.ModuleType("resource")
    fake_resource.RUSAGE_SELF = 0  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "resource", fake_resource)

    monkeypatch.setattr(sys, "platform", "linux")
    fake_resource.getrusage = lambda _who: _FakeRUsage(160 * 1024)  # type: ignore[attr-defined]
    assert test_fuzz._resolve_fuzz_rss_limit_mb() == 2048

    fake_resource.getrusage = lambda _who: _FakeRUsage(2120 * 1024)  # type: ignore[attr-defined]
    assert test_fuzz._resolve_fuzz_rss_limit_mb() == 2120 + 1024

    monkeypatch.setattr(sys, "platform", "darwin")
    fake_resource.getrusage = lambda _who: _FakeRUsage(2200 * 1024 * 1024)  # type: ignore[attr-defined]
    assert test_fuzz._resolve_fuzz_rss_limit_mb() == 2200 + 1024
