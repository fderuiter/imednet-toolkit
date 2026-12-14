"""Unit tests verifying TUI JobMonitor honors SDK ResultResolutionPolicy."""

from __future__ import annotations

import asyncio

import httpx
import pytest
import respx

from imednet import AsyncImednetSDK, ResultResolutionPolicy
from imednet_tui.app import JobMonitor

BASE_URL = "https://mock.imednet.test"
STUDY_KEY = "STUDY1"
BATCH_ID = "BATCH-TUI-1"
RESULT_URL = f"{BASE_URL}/api/v1/edc/studies/{STUDY_KEY}/jobs/{BATCH_ID}/result"


@pytest.mark.asyncio
async def test_tui_job_monitor_respects_never_policy_and_explicit_override() -> None:
    """JobMonitor skips /result under NEVER policy and fetches /result with resolve_results=True."""
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{BASE_URL}/api/v1/edc/studies/{STUDY_KEY}/jobs/{BATCH_ID}").mock(
            return_value=httpx.Response(
                200,
                json={
                    "jobId": "JOB-TUI-1",
                    "batchId": BATCH_ID,
                    "state": "COMPLETED",
                    "progress": 100,
                    "resultUrl": RESULT_URL,
                },
            )
        )
        result_route = router.get(RESULT_URL).mock(
            return_value=httpx.Response(
                200,
                json=[{"recordId": 1, "subjectKey": "SUBJ-01", "status": "COMPLETED"}],
            )
        )

        # 1. Under NEVER policy, opening job detail or calling resolve_job_result issues 0 /result calls
        async with AsyncImednetSDK(
            api_key="k",  # pragma: allowlist secret
            security_key="s",  # pragma: allowlist secret
            base_url=BASE_URL,
            result_resolution_policy=ResultResolutionPolicy.NEVER,
        ) as sdk_never:
            monitor = JobMonitor(sdk_never)
            monitor.current_study_key = STUDY_KEY
            monitor.track_jobs([BATCH_ID], refresh=False)
            await monitor.refresh_jobs()

            assert monitor.toggle_job_detail(BATCH_ID) is True
            if monitor._detail_tasks:
                await asyncio.gather(*list(monitor._detail_tasks))
            assert result_route.call_count == 0

            # Direct resolve_job_result without override also respects NEVER
            assert await monitor.resolve_job_result(BATCH_ID) is False
            assert result_route.call_count == 0

            # Explicit resolve_results=True override fetches /result
            assert await monitor.resolve_job_result(BATCH_ID, resolve_results=True) is True
            assert result_route.call_count == 1
            entry = monitor._entries_for_study(STUDY_KEY)[BATCH_ID]
            assert entry.last_job is not None
            assert getattr(entry.last_job, "results", None) is not None

        # 2. Under default IF_RESULT_URL policy, toggle_job_detail fetches /result
        async with AsyncImednetSDK(
            api_key="k",  # pragma: allowlist secret
            security_key="s",  # pragma: allowlist secret
            base_url=BASE_URL,
        ) as sdk_default:
            monitor_default = JobMonitor(sdk_default)
            monitor_default.current_study_key = STUDY_KEY
            monitor_default.track_jobs([BATCH_ID], refresh=False)
            await monitor_default.refresh_jobs()

            assert monitor_default.toggle_job_detail(BATCH_ID) is True
            if monitor_default._detail_tasks:
                await asyncio.gather(*list(monitor_default._detail_tasks))
            assert result_route.call_count == 2
            entry_default = monitor_default._entries_for_study(STUDY_KEY)[BATCH_ID]
            assert entry_default.last_job is not None
            assert getattr(entry_default.last_job, "results", None) is not None
