"""Tests for unified batch outcome model, ResultResolutionPolicy, and CLI diagnostics."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from imednet import AsyncImednetSDK, ImednetSDK, ResultResolutionPolicy, cli
from imednet.config import (
    Config,
    load_config,
    parse_result_resolution_policy,
    should_resolve_results,
)
from imednet.errors import ConfigurationError, ServerError, ValidationError
from imednet.models.jobs import Job, JobStatus
from imednet.utils.job_poller import (
    BatchPartialFailureError,
    BatchRecoveryContext,
    JobFailedError,
)
from imednet.validation.cache import BatchValidationReport, RecordValidationIssue


def _make_partial_result_transport(
    *,
    study_key: str = "STUDY1",
    batch_id: str = "BATCH-1",
) -> tuple[httpx.MockTransport, dict[str, int]]:
    """Build a MockTransport returning a COMPLETED job whose resultUrl has 1 rejected record."""
    counts = {"status": 0, "result": 0, "post": 0}
    result_url = f"https://mock.imednet.test/api/v1/edc/studies/{study_key}/jobs/{batch_id}/results"

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.endswith("/records"):
            counts["post"] += 1
            return httpx.Response(
                200,
                json={"jobId": "JOB-1", "batchId": batch_id, "state": "QUEUED"},
            )
        if request.method == "GET" and path.endswith(f"/jobs/{batch_id}"):
            counts["status"] += 1
            return httpx.Response(
                200,
                json={
                    "jobId": "JOB-1",
                    "batchId": batch_id,
                    "state": "COMPLETED",
                    "progress": 100,
                    "resultUrl": result_url,
                },
            )
        if request.method == "GET" and path.endswith(f"/jobs/{batch_id}/results"):
            counts["result"] += 1
            return httpx.Response(
                200,
                json=[
                    {"recordId": 101, "subjectKey": "SUBJ-01", "status": "COMPLETED"},
                    {
                        "subjectKey": "SUBJ-02",
                        "formKey": "F_DM",
                        "status": "REJECTED",
                        "error": "Age out of range for ssn=123-45-6789",
                    },
                ],
            )
        return httpx.Response(404, json={"error": "Not found"})

    return httpx.MockTransport(handler), counts


def test_result_resolution_policy_config_parsing_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """ResultResolutionPolicy parses case-insensitively and loads from IMEDNET_RESULT_RESOLUTION_POLICY."""
    assert Config().result_resolution_policy is ResultResolutionPolicy.IF_RESULT_URL
    assert parse_result_resolution_policy(None) is ResultResolutionPolicy.IF_RESULT_URL
    assert parse_result_resolution_policy("ALWAYS") is ResultResolutionPolicy.ALWAYS
    assert parse_result_resolution_policy("if-result-url") is ResultResolutionPolicy.IF_RESULT_URL
    assert parse_result_resolution_policy("never") is ResultResolutionPolicy.NEVER

    assert should_resolve_results(ResultResolutionPolicy.ALWAYS) is True
    assert should_resolve_results(ResultResolutionPolicy.IF_RESULT_URL) is True
    assert should_resolve_results(ResultResolutionPolicy.NEVER) is False
    assert should_resolve_results(ResultResolutionPolicy.NEVER, True) is True
    assert should_resolve_results(ResultResolutionPolicy.ALWAYS, False) is False
    assert should_resolve_results(ResultResolutionPolicy.IF_RESULT_URL, False) is False

    with pytest.raises(ConfigurationError, match="Invalid result_resolution_policy"):
        parse_result_resolution_policy("sometimes")

    monkeypatch.setenv("IMEDNET_API_KEY", "test-api-key")  # pragma: allowlist secret
    monkeypatch.setenv("IMEDNET_SECURITY_KEY", "test-sec-key")  # pragma: allowlist secret
    monkeypatch.setenv("IMEDNET_RESULT_RESOLUTION_POLICY", "never")
    cfg = load_config()
    assert cfg.result_resolution_policy is ResultResolutionPolicy.NEVER
    assert "ResultResolutionPolicy.NEVER" in repr(cfg)


def test_sync_sdk_default_policy_verifies_result_url_and_honors_overrides() -> None:
    """Default ImednetSDK (IF_RESULT_URL) verifies resultUrl on poll/poll_many/poll_job/poll_jobs."""
    transport, counts = _make_partial_result_transport()
    sdk = ImednetSDK(
        api_key="k",  # pragma: allowlist secret
        security_key="s",  # pragma: allowlist secret
        base_url="https://mock.imednet.test",
        transport=transport,
    )
    try:
        assert sdk.result_resolution_policy is ResultResolutionPolicy.IF_RESULT_URL

        # 1. Default poll_job automatically resolves resultUrl and raises JobFailedError
        with pytest.raises(JobFailedError) as exc_info:
            sdk.poll_job("STUDY1", "BATCH-1", interval=0)
        assert counts["result"] == 1
        assert len(exc_info.value.record_errors) == 1

        # 2. Explicit resolve_results=False overrides default policy and skips resultUrl
        status = sdk.poll_job("STUDY1", "BATCH-1", interval=0, resolve_results=False)
        assert status.state == "COMPLETED"
        assert status.results is None
        assert counts["result"] == 1

        # 3. Default poll_jobs automatically resolves resultUrl and surfaces failure in summary
        summary = sdk.poll_jobs("STUDY1", ["BATCH-1"], interval=0)
        assert counts["result"] == 2
        assert summary.all_successful is False
        assert "BATCH-1" in summary.failures
    finally:
        sdk.close()

    # 4. NEVER policy skips resultUrl unless explicitly overridden with resolve_results=True
    transport_never, counts_never = _make_partial_result_transport()
    sdk_never = ImednetSDK(
        api_key="k",  # pragma: allowlist secret
        security_key="s",  # pragma: allowlist secret
        base_url="https://mock.imednet.test",
        result_resolution_policy=ResultResolutionPolicy.NEVER,
        transport=transport_never,
    )
    try:
        assert sdk_never.result_resolution_policy is ResultResolutionPolicy.NEVER
        status = sdk_never.jobs.poll("STUDY1", "BATCH-1", interval=0)
        assert status.state == "COMPLETED"
        assert status.results is None
        assert counts_never["result"] == 0

        with pytest.raises(JobFailedError):
            sdk_never.jobs.poll("STUDY1", "BATCH-1", interval=0, resolve_results=True)
        assert counts_never["result"] == 1
    finally:
        sdk_never.close()


@pytest.mark.asyncio
async def test_async_sdk_default_policy_verifies_result_url_and_honors_overrides() -> None:
    """Default AsyncImednetSDK (IF_RESULT_URL) verifies resultUrl and honors NEVER/explicit overrides."""
    transport, counts = _make_partial_result_transport()
    async with AsyncImednetSDK(
        api_key="k",  # pragma: allowlist secret
        security_key="s",  # pragma: allowlist secret
        base_url="https://mock.imednet.test",
        transport=transport,
    ) as sdk:
        assert sdk.result_resolution_policy is ResultResolutionPolicy.IF_RESULT_URL

        with pytest.raises(JobFailedError):
            await sdk.poll_job("STUDY1", "BATCH-1", interval=0)
        assert counts["result"] == 1

        status = await sdk.poll_job("STUDY1", "BATCH-1", interval=0, resolve_results=False)
        assert status.state == "COMPLETED"
        assert status.results is None
        assert counts["result"] == 1

        poll_summary = await sdk.poll_jobs("STUDY1", ["BATCH-1"], interval=0)
        assert counts["result"] == 2
        assert poll_summary.all_successful is False

    transport_never, counts_never = _make_partial_result_transport()
    async with AsyncImednetSDK(
        api_key="k",  # pragma: allowlist secret
        security_key="s",  # pragma: allowlist secret
        base_url="https://mock.imednet.test",
        result_resolution_policy="never",
        transport=transport_never,
    ) as sdk_never:
        assert sdk_never.result_resolution_policy is ResultResolutionPolicy.NEVER
        status = await sdk_never.jobs.poll("STUDY1", "BATCH-1", interval=0)
        assert status.results is None
        assert counts_never["result"] == 0

        with pytest.raises(JobFailedError):
            await sdk_never.jobs.poll("STUDY1", "BATCH-1", interval=0, resolve_results=True)
        assert counts_never["result"] == 1


def test_batch_partial_failure_error_and_frozen_recovery_context() -> None:
    """Batch failures raise BatchPartialFailureError / attach typed frozen BatchRecoveryContext."""
    # 1. Partial record failure during create_records_batch(wait_for_completion=True)
    transport, _ = _make_partial_result_transport()
    sdk = ImednetSDK(
        api_key="k",  # pragma: allowlist secret
        security_key="s",  # pragma: allowlist secret
        base_url="https://mock.imednet.test",
        transport=transport,
    )
    try:
        with pytest.raises(BatchPartialFailureError) as exc_info:
            sdk.create_records_batch(
                "STUDY1",
                [
                    {"formKey": "F_DM", "subjectKey": "SUBJ-01", "data": {"AGE": 30}},
                    {"formKey": "F_DM", "subjectKey": "SUBJ-02", "data": {"AGE": 999}},
                ],
                skip_validation=True,
                wait_for_completion=True,
                interval=0,
            )
        err = exc_info.value
        assert isinstance(err, JobFailedError)
        assert isinstance(err.recovery, BatchRecoveryContext)
        assert err.recovery.partial_summary is not None
        assert err.recovery.batch_ids == ("BATCH-1",)
        assert len(err.recovery.record_errors) == 1
        assert err.partial_summary is err.recovery.partial_summary
        assert err.submitted_jobs == list(err.recovery.submitted_jobs)

        # Frozen dataclass immutability
        with pytest.raises(AttributeError):
            err.recovery.partial_summary = None  # type: ignore[misc]
    finally:
        sdk.close()

    # 2. Mid-batch server error attaches typed BatchRecoveryContext without dynamic attr mutation
    post_calls = 0

    def mid_batch_handler(request: httpx.Request) -> httpx.Response:
        nonlocal post_calls
        if request.method == "POST" and request.url.path.endswith("/records"):
            post_calls += 1
            if post_calls == 1:
                return httpx.Response(
                    200,
                    json={"jobId": "JOB-1", "batchId": "BATCH-1", "state": "QUEUED"},
                )
            return httpx.Response(503, json={"error": "Service unavailable"})
        return httpx.Response(404)

    sdk_mid = ImednetSDK(
        api_key="k",  # pragma: allowlist secret
        security_key="s",  # pragma: allowlist secret
        base_url="https://mock.imednet.test",
        transport=httpx.MockTransport(mid_batch_handler),
    )
    try:
        with pytest.raises(ServerError) as mid_exc:
            sdk_mid.create_records_batch(
                "STUDY1",
                [
                    {"formKey": "F_DM", "subjectKey": "SUBJ-01", "data": {"AGE": 30}},
                    {"formKey": "F_DM", "subjectKey": "SUBJ-02", "data": {"AGE": 31}},
                ],
                chunk_size=1,
                skip_validation=True,
            )
        rec = mid_exc.value.recovery
        assert isinstance(rec, BatchRecoveryContext)
        assert rec.batch_ids == ("BATCH-1",)
        assert len(rec.unsubmitted_chunks) == 1
        assert len(rec.unsubmitted_records) == 1
        assert mid_exc.value.batch_ids == ["BATCH-1"]
    finally:
        sdk_mid.close()

    # 3. Verify zero `# type: ignore[attr-defined]` suppressions remain in batch_coordinator.py
    coordinator_src = Path("packages/core/src/imednet/utils/batch_coordinator.py").read_text(
        encoding="utf-8"
    )
    assert "type: ignore[attr-defined]" not in coordinator_src


def test_batch_validation_report_uses_1_based_rows_in_summary_and_0_based_in_json() -> None:
    """BatchValidationReport.format_summary renders 1-based Row numbers while to_dict keeps 0-based."""
    report = BatchValidationReport(
        total_records=2,
        valid_records=0,
        invalid_records=2,
        errors=[
            RecordValidationIssue(
                record_index=0,
                severity="error",
                form_key="F_DM",
                variable_name="V_AGE",
                message="Expected integer",
                rule_id="V001",
            ),
            RecordValidationIssue(
                record_index=1,
                severity="error",
                form_key="F_DM",
                variable_name="V_SEX",
                message="Invalid code",
                rule_id="V002",
            ),
        ],
        warnings=[
            RecordValidationIssue(
                record_index=0,
                severity="warning",
                form_key="F_DM",
                variable_name="V_NOTE",
                message="Optional note missing",
                rule_id="W001",
            ),
        ],
    )
    summary_text = report.format_summary()
    assert "Row 1" in summary_text
    assert "Row 2" in summary_text
    assert "Row 0" not in summary_text

    payload = report.to_dict()
    assert payload["errors"][0]["recordIndex"] == 0
    assert payload["errors"][1]["recordIndex"] == 1
    assert payload["warnings"][0]["recordIndex"] == 0


def test_cli_dry_run_and_jobs_wait_route_diagnostics_to_stderr_and_inherit_policy(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """CLI routes validation warnings and job errors to stderr with zero stdout leakage."""
    # 1. Failed dry-run import with both errors and warnings emits 1-based rows + warnings on stderr, empty stdout
    csv_file = tmp_path / "bad.csv"
    csv_file.write_text("formKey,subjectKey,V_AGE\nF_DM,SUBJ-01,not_an_int\n", encoding="utf-8")

    report = BatchValidationReport(
        total_records=1,
        valid_records=0,
        invalid_records=1,
        errors=[
            RecordValidationIssue(
                record_index=0,
                severity="error",
                form_key="F_DM",
                variable_name="V_AGE",
                message="Expected integer",
                rule_id="V001",
            ),
        ],
        warnings=[
            RecordValidationIssue(
                record_index=0,
                severity="warning",
                form_key="F_DM",
                variable_name="V_NOTE",
                message="Optional note missing for ssn=123-45-6789",
                rule_id="W001",
            ),
        ],
    )

    from imednet.utils.batch_coordinator import BatchSubmissionSummary

    sdk_dry = ImednetSDK(
        api_key="k",  # pragma: allowlist secret
        security_key="s",  # pragma: allowlist secret
        base_url="https://mock.imednet.test",
    )
    monkeypatch.setattr(sdk_dry, "close", lambda: None)
    monkeypatch.setattr(sdk_dry.forms, "list", lambda *_a, **_kw: [])
    monkeypatch.setattr(sdk_dry.variables, "list", lambda *_a, **_kw: [])
    monkeypatch.setattr(
        sdk_dry.records,
        "create_batch",
        lambda *_a, **_kw: BatchSubmissionSummary(
            study_key="STUDY1",
            jobs=[],
            chunk_sizes=[],
            total_records=1,
            dry_run=True,
            validation_report=report,
        ),
    )
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", lambda **_kw: sdk_dry)

    with pytest.raises(SystemExit) as exc_dry:
        cli.app(
            [
                "records",
                "import",
                "STUDY1",
                str(csv_file),
                "--dry-run",
                "--no-interactive",
            ]
        )
    assert exc_dry.value.code == 1
    captured_dry = capsys.readouterr()
    assert captured_dry.out == ""
    assert "Row 1" in captured_dry.err
    assert "Row 0" not in captured_dry.err
    assert "Warning [W001]:" in captured_dry.err
    assert "123-45-6789" not in captured_dry.err

    # 2. imednet jobs wait inherits default IF_RESULT_URL policy and emits sanitized record errors to stderr
    transport, counts = _make_partial_result_transport()
    sdk_wait = ImednetSDK(
        api_key="k",  # pragma: allowlist secret
        security_key="s",  # pragma: allowlist secret
        base_url="https://mock.imednet.test",
        transport=transport,
    )
    monkeypatch.setattr(sdk_wait, "close", lambda: None)
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", lambda **_kw: sdk_wait)

    with pytest.raises(SystemExit) as exc_wait:
        cli.app(
            [
                "jobs",
                "wait",
                "STUDY1",
                "BATCH-1",
                "--interval",
                "0",
                "--no-interactive",
            ]
        )
    assert exc_wait.value.code == 1
    assert counts["result"] == 1
    captured_wait = capsys.readouterr()
    assert "BATCH-1" in captured_wait.out
    assert "Total Records" in captured_wait.out
    assert "Failed Records" in captured_wait.out
    assert "123-45-6789" not in captured_wait.out
    assert "Job Error:" in captured_wait.err
    assert "SUBJ-02" in captured_wait.err
    assert "123-45-6789" not in captured_wait.err

    # 3. imednet jobs wait --no-resolve-results skips resultUrl and succeeds
    transport_skip, counts_skip = _make_partial_result_transport()
    sdk_skip = ImednetSDK(
        api_key="k",  # pragma: allowlist secret
        security_key="s",  # pragma: allowlist secret
        base_url="https://mock.imednet.test",
        transport=transport_skip,
    )
    monkeypatch.setattr(sdk_skip, "close", lambda: None)
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", lambda **_kw: sdk_skip)

    cli.app(
        [
            "jobs",
            "wait",
            "STUDY1",
            "BATCH-1",
            "--interval",
            "0",
            "--no-resolve-results",
            "--format",
            "json",
            "--no-interactive",
        ]
    )
    assert counts_skip["result"] == 0
    captured_skip = capsys.readouterr()
    payload: dict[str, Any] = json.loads(captured_skip.out)
    assert payload["status"] == "complete"
    assert payload["items"][0]["batchId"] == "BATCH-1"
    assert "totalRecords" in payload["items"][0]
    assert "successfulRecords" in payload["items"][0]
    assert "failedRecords" in payload["items"][0]

    # Keep Job/JobStatus imported for typing completeness
    assert Job(jobId="J", batchId="B", state="QUEUED").batch_id == "B"
    assert JobStatus(jobId="J", batchId="B", state="COMPLETED").state == "COMPLETED"
    assert ValidationError("bad").recovery is None


def test_cli_jobs_wait_real_sdk_policy_modes_json_and_table(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Real ImednetSDK honors IF_RESULT_URL, NEVER, --resolve-results, and --no-resolve-results in JSON and table modes."""
    # 1. Default IF_RESULT_URL in JSON mode emits status="failed" envelope with resolved counts
    transport_json_fail, counts_json_fail = _make_partial_result_transport()
    sdk_json_fail = ImednetSDK(
        api_key="k",  # pragma: allowlist secret
        security_key="s",  # pragma: allowlist secret
        base_url="https://mock.imednet.test",
        transport=transport_json_fail,
    )
    monkeypatch.setattr(sdk_json_fail, "close", lambda: None)
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", lambda **_kw: sdk_json_fail)

    with pytest.raises(SystemExit) as exc_json_fail:
        cli.app(
            [
                "jobs",
                "wait",
                "STUDY1",
                "BATCH-1",
                "--interval",
                "0",
                "--format",
                "json",
                "--no-interactive",
            ]
        )
    assert exc_json_fail.value.code == 1
    assert counts_json_fail["result"] == 1
    captured_json_fail = capsys.readouterr()
    failed_payload: dict[str, Any] = json.loads(captured_json_fail.out)
    assert failed_payload["status"] == "failed"
    assert failed_payload["items"][0]["totalRecords"] == 2
    assert failed_payload["items"][0]["successfulRecords"] == 1
    assert failed_payload["items"][0]["failedRecords"] == 1
    assert "123-45-6789" not in captured_json_fail.out
    assert "123-45-6789" not in captured_json_fail.err

    # 2. ResultResolutionPolicy.NEVER in table mode skips resultUrl and keeps 6 base columns
    transport_never, counts_never = _make_partial_result_transport()
    sdk_never = ImednetSDK(
        api_key="k",  # pragma: allowlist secret
        security_key="s",  # pragma: allowlist secret
        base_url="https://mock.imednet.test",
        transport=transport_never,
        result_resolution_policy=ResultResolutionPolicy.NEVER,
    )
    monkeypatch.setattr(sdk_never, "close", lambda: None)
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", lambda **_kw: sdk_never)

    cli.app(
        [
            "jobs",
            "wait",
            "STUDY1",
            "BATCH-1",
            "--interval",
            "0",
            "--no-interactive",
        ]
    )
    assert counts_never["result"] == 0
    captured_never = capsys.readouterr()
    assert "Batch ID" in captured_never.out
    assert "Date Finished" in captured_never.out
    assert "Total Records" not in captured_never.out
    assert "Failed Records" not in captured_never.out

    # 3. ResultResolutionPolicy.NEVER + --resolve-results fetches resultUrl and renders failed summary table
    transport_override, counts_override = _make_partial_result_transport()
    sdk_override = ImednetSDK(
        api_key="k",  # pragma: allowlist secret
        security_key="s",  # pragma: allowlist secret
        base_url="https://mock.imednet.test",
        transport=transport_override,
        result_resolution_policy=ResultResolutionPolicy.NEVER,
    )
    monkeypatch.setattr(sdk_override, "close", lambda: None)
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", lambda **_kw: sdk_override)

    with pytest.raises(SystemExit) as exc_override:
        cli.app(
            [
                "jobs",
                "wait",
                "STUDY1",
                "BATCH-1",
                "--interval",
                "0",
                "--resolve-results",
                "--no-interactive",
            ]
        )
    assert exc_override.value.code == 1
    assert counts_override["result"] == 1
    captured_override = capsys.readouterr()
    assert "Total Records" in captured_override.out
    assert "Failed Records" in captured_override.out
    assert "Job Error:" in captured_override.err

    # 4. Default IF_RESULT_URL + --no-resolve-results in table mode keeps 6 base columns
    transport_no_res, counts_no_res = _make_partial_result_transport()
    sdk_no_res = ImednetSDK(
        api_key="k",  # pragma: allowlist secret
        security_key="s",  # pragma: allowlist secret
        base_url="https://mock.imednet.test",
        transport=transport_no_res,
    )
    monkeypatch.setattr(sdk_no_res, "close", lambda: None)
    monkeypatch.setattr("imednet.cli.utils.context.get_sdk", lambda **_kw: sdk_no_res)

    cli.app(
        [
            "jobs",
            "wait",
            "STUDY1",
            "BATCH-1",
            "--interval",
            "0",
            "--no-resolve-results",
            "--no-interactive",
        ]
    )
    assert counts_no_res["result"] == 0
    captured_no_res = capsys.readouterr()
    assert "Batch ID" in captured_no_res.out
    assert "Date Finished" in captured_no_res.out
    assert "Total Records" not in captured_no_res.out
    assert "Failed Records" not in captured_no_res.out


def test_resolve_sdk_result_fetcher_honors_policy_and_overrides() -> None:
    """resolve_sdk_result_fetcher and resolve_async_sdk_result_fetcher respect SDK policy and overrides."""
    from unittest.mock import MagicMock

    from imednet.utils.job_poller import (
        resolve_async_sdk_result_fetcher,
        resolve_sdk_result_fetcher,
    )

    sdk_never = ImednetSDK(
        api_key="k",  # pragma: allowlist secret
        security_key="s",  # pragma: allowlist secret
        base_url="https://mock.imednet.test",
        result_resolution_policy=ResultResolutionPolicy.NEVER,
    )
    sdk_default = ImednetSDK(
        api_key="k",  # pragma: allowlist secret
        security_key="s",  # pragma: allowlist secret
        base_url="https://mock.imednet.test",
    )
    try:
        assert resolve_sdk_result_fetcher(sdk_never) is None
        assert (
            resolve_sdk_result_fetcher(sdk_never, resolve_results=True)
            == sdk_never.jobs.fetch_result
        )
        assert resolve_sdk_result_fetcher(sdk_default) == sdk_default.jobs.fetch_result
        assert resolve_sdk_result_fetcher(sdk_default, resolve_results=False) is None
    finally:
        sdk_never.close()
        sdk_default.close()

    async_never = AsyncImednetSDK(
        api_key="k",  # pragma: allowlist secret
        security_key="s",  # pragma: allowlist secret
        base_url="https://mock.imednet.test",
        result_resolution_policy=ResultResolutionPolicy.NEVER,
    )
    async_default = AsyncImednetSDK(
        api_key="k",  # pragma: allowlist secret
        security_key="s",  # pragma: allowlist secret
        base_url="https://mock.imednet.test",
    )
    assert resolve_async_sdk_result_fetcher(async_never) is None
    assert (
        resolve_async_sdk_result_fetcher(async_never, resolve_results=True)
        == async_never.jobs.fetch_result
    )
    assert resolve_async_sdk_result_fetcher(async_default) == async_default.jobs.fetch_result
    assert resolve_async_sdk_result_fetcher(async_default, resolve_results=False) is None

    # Mock with explicit NEVER policy returns None without spawning child mocks
    mock_sdk = MagicMock()
    mock_sdk.result_resolution_policy = ResultResolutionPolicy.NEVER
    mock_sdk.jobs.fetch_result = lambda url: url
    assert resolve_sdk_result_fetcher(mock_sdk) is None
    assert resolve_sdk_result_fetcher(mock_sdk, resolve_results=True) is mock_sdk.jobs.fetch_result


def test_import_records_csv_inherits_never_policy_and_honors_override(tmp_path: Path) -> None:
    """import_records_csv skips /result under NEVER policy and fetches /result with resolve_results=True."""
    import respx

    from imednet.utils.pandas import import_records_csv

    csv_file = tmp_path / "records.csv"
    csv_file.write_text("formKey,subjectKey,V_AGE\nF_DM,SUBJ-01,42\n", encoding="utf-8")

    base_url = "https://mock.imednet.test"
    result_url = f"{base_url}/api/v1/edc/studies/STUDY1/jobs/BATCH-CSV/result"

    with respx.mock(assert_all_called=False) as router:
        router.post(f"{base_url}/api/v1/edc/studies/STUDY1/records").mock(
            return_value=httpx.Response(
                200,
                json={"jobId": "JOB-CSV", "batchId": "BATCH-CSV", "state": "QUEUED"},
            )
        )
        router.get(f"{base_url}/api/v1/edc/studies/STUDY1/jobs/BATCH-CSV").mock(
            return_value=httpx.Response(
                200,
                json={
                    "jobId": "JOB-CSV",
                    "batchId": "BATCH-CSV",
                    "state": "COMPLETED",
                    "progress": 100,
                    "resultUrl": result_url,
                },
            )
        )
        result_route = router.get(result_url).mock(
            return_value=httpx.Response(
                200,
                json=[{"recordId": 10, "subjectKey": "SUBJ-01", "status": "COMPLETED"}],
            )
        )

        # 1. ResultResolutionPolicy.NEVER -> zero /result requests
        sdk_never = ImednetSDK(
            api_key="k",  # pragma: allowlist secret
            security_key="s",  # pragma: allowlist secret
            base_url=base_url,
            result_resolution_policy=ResultResolutionPolicy.NEVER,
        )
        try:
            summary = import_records_csv(
                sdk_never,
                "STUDY1",
                csv_file,
                skip_validation=True,
                wait_for_completion=True,
                interval=0,
            )
            assert result_route.call_count == 0
            assert summary.poll_summary is not None
            assert summary.poll_summary.results["BATCH-CSV"].results is None

            # 2. Explicit resolve_results=True under NEVER -> fetches /result
            summary_override = import_records_csv(
                sdk_never,
                "STUDY1",
                csv_file,
                skip_validation=True,
                wait_for_completion=True,
                interval=0,
                resolve_results=True,
            )
            assert result_route.call_count == 1
            assert summary_override.poll_summary is not None
            assert summary_override.poll_summary.results["BATCH-CSV"].results is not None
        finally:
            sdk_never.close()

        # 3. Default IF_RESULT_URL -> fetches /result
        sdk_default = ImednetSDK(
            api_key="k",  # pragma: allowlist secret
            security_key="s",  # pragma: allowlist secret
            base_url=base_url,
        )
        try:
            summary_default = import_records_csv(
                sdk_default,
                "STUDY1",
                csv_file,
                skip_validation=True,
                wait_for_completion=True,
                interval=0,
            )
            assert result_route.call_count == 2
            assert summary_default.poll_summary is not None
            assert summary_default.poll_summary.results["BATCH-CSV"].results is not None
        finally:
            sdk_default.close()
