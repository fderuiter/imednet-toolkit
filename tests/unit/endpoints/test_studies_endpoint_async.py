"""Unit tests for studies endpoint async."""

from unittest.mock import AsyncMock

import pytest

from imednet.endpoints import studies
from imednet.errors import NotFoundError
from imednet.models.studies import Study


@pytest.mark.asyncio
async def test_async_list_builds_path_and_filters(
    monkeypatch,
    dummy_client,
    async_paginator_factory,
    patch_build_filter,
):
    """Test that async list builds path and filters asynchronously."""
    ep = studies.AsyncStudiesEndpoint(dummy_client)
    captured = async_paginator_factory(studies, [{"studyKey": "S1"}])
    filter_capture = patch_build_filter(studies)

    result = await ep.list(study_type="LIVE")

    assert captured["path"] == "/api/v1/edc/studies"
    assert captured["params"] == {"filter": "FILTERED"}
    assert filter_capture["filters"] == {"study_type": "LIVE"}
    assert isinstance(result[0], Study)


@pytest.mark.asyncio
async def test_async_get_single_arg_success(dummy_client, async_paginator_factory):
    """Test async single-argument study retrieval queries /api/v1/edc/studies?filter=studyKey==S1."""
    ep = studies.AsyncStudiesEndpoint(dummy_client)
    captured = async_paginator_factory(
        studies,
        [{"studyKey": "S1", "studyName": "Demo Trial", "lastUpdated": "2026-01-15T00:00:00Z"}],
    )

    res = await ep.get("S1")

    assert captured["path"] == "/api/v1/edc/studies"
    assert captured["params"] == {"filter": "studyKey==S1", "limit": 1}
    assert isinstance(res, Study)
    assert res.study_key == "S1"
    assert res.study_name == "Demo Trial"
    assert res.last_updated == "2026-01-15T00:00:00Z"


@pytest.mark.asyncio
async def test_async_get_legacy_two_arg_success(dummy_client, async_paginator_factory):
    """Test async legacy two-argument study retrieval uses studyKey filter."""
    ep = studies.AsyncStudiesEndpoint(dummy_client)
    captured = async_paginator_factory(studies, [{"studyKey": "S1"}])

    res = await ep.get(None, "S1")

    assert captured["path"] == "/api/v1/edc/studies"
    assert captured["params"] == {"filter": "studyKey==S1", "limit": 1}
    assert isinstance(res, Study)
    assert res.study_key == "S1"


@pytest.mark.asyncio
async def test_async_get_keyword_arguments_success(dummy_client, async_paginator_factory):
    """Test async keyword argument forms for backward compatibility."""
    ep = studies.AsyncStudiesEndpoint(dummy_client)
    async_paginator_factory(studies, [{"studyKey": "S1"}])

    res1 = await ep.get(study_key="S1")
    assert res1.study_key == "S1"

    res2 = await ep.get(study_key=None, item_id="S1")
    assert res2.study_key == "S1"

    res3 = await ep.get(study_key="S1", item_id="S1")
    assert res3.study_key == "S1"

    res4 = await ep.get(item_id="S1")
    assert res4.study_key == "S1"

    res5 = await ep.get("S1", item_id="S1")
    assert res5.study_key == "S1"


@pytest.mark.asyncio
async def test_async_get_not_found(dummy_client, async_paginator_factory):
    """Test async get raises NotFoundError on empty list response."""
    ep = studies.AsyncStudiesEndpoint(dummy_client)
    async_paginator_factory(studies, [])

    with pytest.raises(NotFoundError):
        await ep.get("missing")


@pytest.mark.asyncio
async def test_async_get_no_args_raises_type_error():
    """Test calling async get without arguments raises TypeError."""
    async_client = AsyncMock()
    ep = studies.AsyncStudiesEndpoint(async_client)
    with pytest.raises(TypeError):
        await ep.get()


@pytest.mark.asyncio
async def test_async_studies_list_or_filter_inside_study_context_ignores_ambient_context():
    """Test AsyncImednetSDK studies.list with OR filter inside study_context succeeds."""
    from imednet import AsyncImednetSDK
    from imednet.simulation import SimulationState, SimulationTransport

    transport = SimulationTransport(state=SimulationState())
    async with AsyncImednetSDK(simulation_mode=True, transport=transport) as sdk:
        with sdk.study_context("STUDY"):
            matched = [
                s async for s in sdk.studies.list(studyType=["Interventional", "Observational"])
            ]
            assert {s.study_key for s in matched} == {"DEMO-STUDY", "MY_STUDY", "STUDY"}

            by_keys = await sdk.get_studies(studyKey=["DEMO-STUDY", "STUDY"])
            assert {s.study_key for s in by_keys} == {"DEMO-STUDY", "STUDY"}

            df = await sdk.studies.to_dataframe(studyKey=["MY_STUDY", "STUDY"])
            assert set(df["study_key"]) == {"MY_STUDY", "STUDY"}
