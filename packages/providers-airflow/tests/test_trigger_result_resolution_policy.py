"""Unit tests verifying ImednetJobTrigger honors AsyncImednetSDK.result_resolution_policy."""

from __future__ import annotations

import httpx
import pytest
import respx

from apache_airflow_providers_imednet.hooks import ImednetHook
from apache_airflow_providers_imednet.triggers import ImednetJobTrigger
from imednet import AsyncImednetSDK, ResultResolutionPolicy

BASE_URL = "https://mock.imednet.test"
STUDY_KEY = "STUDY1"
BATCH_ID = "BATCH-AF-1"
RESULT_URL = f"{BASE_URL}/api/v1/edc/studies/{STUDY_KEY}/jobs/{BATCH_ID}/result"


@pytest.mark.asyncio
async def test_imednet_job_trigger_skips_result_url_under_never_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ImednetJobTrigger.run issues zero /result requests under ResultResolutionPolicy.NEVER."""
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{BASE_URL}/api/v1/edc/studies/{STUDY_KEY}/jobs/{BATCH_ID}").mock(
            return_value=httpx.Response(
                200,
                json={
                    "jobId": "JOB-AF-1",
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

        async def _get_never_sdk(self: ImednetHook) -> AsyncImednetSDK:
            return AsyncImednetSDK(
                api_key="k",  # pragma: allowlist secret
                security_key="s",  # pragma: allowlist secret
                base_url=BASE_URL,
                result_resolution_policy=ResultResolutionPolicy.NEVER,
            )

        monkeypatch.setattr(ImednetHook, "get_async_conn", _get_never_sdk)
        trigger = ImednetJobTrigger(
            study_key=STUDY_KEY,
            batch_id=BATCH_ID,
            poke_interval=0.01,
            timeout=5.0,
        )
        events = [event async for event in trigger.run()]
        assert len(events) == 1
        assert events[0].payload["status"] == "success"
        assert result_route.call_count == 0


@pytest.mark.asyncio
async def test_imednet_job_trigger_fetches_result_url_under_default_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ImednetJobTrigger.run fetches /result under default ResultResolutionPolicy.IF_RESULT_URL."""
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{BASE_URL}/api/v1/edc/studies/{STUDY_KEY}/jobs/{BATCH_ID}").mock(
            return_value=httpx.Response(
                200,
                json={
                    "jobId": "JOB-AF-1",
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

        async def _get_default_sdk(self: ImednetHook) -> AsyncImednetSDK:
            return AsyncImednetSDK(
                api_key="k",  # pragma: allowlist secret
                security_key="s",  # pragma: allowlist secret
                base_url=BASE_URL,
            )

        monkeypatch.setattr(ImednetHook, "get_async_conn", _get_default_sdk)
        trigger = ImednetJobTrigger(
            study_key=STUDY_KEY,
            batch_id=BATCH_ID,
            poke_interval=0.01,
            timeout=5.0,
        )
        events = [event async for event in trigger.run()]
        assert len(events) == 1
        assert events[0].payload["status"] == "success"
        assert result_route.call_count == 1
