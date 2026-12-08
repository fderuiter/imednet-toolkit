"""Unit tests for queries endpoint."""

from unittest.mock import MagicMock

import pytest

from imednet.core.context import set_study_context
from imednet.endpoints import queries
from imednet.errors.validation import ConfigurationError
from imednet.models.queries import Query


def test_list_builds_path_and_filters(dummy_client, paginator_factory, patch_build_filter):
    """Test that list builds path, uses PAGE_SIZE=500, and omits studyKey from filter."""
    set_study_context("S1")
    ep = queries.QueriesEndpoint(dummy_client)
    capture = paginator_factory(queries, [{"annotationId": 1}])
    patch = patch_build_filter(queries)

    result = ep.list(variable="AETERM")

    assert queries.QueriesOperationDef.PAGE_SIZE == 500
    assert queries.QueriesEndpoint.PAGE_SIZE == 500
    assert queries.AsyncQueriesEndpoint.PAGE_SIZE == 500
    assert capture["path"] == "/api/v1/edc/studies/S1/queries"
    assert capture["page_size"] == 500
    assert capture["params"] == {"filter": "FILTERED"}
    assert patch["filters"] == {"variable": "AETERM"}
    assert isinstance(result[0], Query)


def test_list_preserves_explicit_size_override(dummy_client):
    """Test that QueriesEndpoint defaults to size=500 and preserves explicit size overrides."""
    requested_params: list[dict[str, object]] = []

    def fake_get(path, params=None):
        assert path == "/api/v1/edc/studies/S1/queries"
        requested_params.append(dict(params or {}))
        return type(
            "Resp",
            (),
            {
                "json": lambda self: {
                    "data": [{"annotationId": 1, "status": "OPEN"}],
                    "pagination": {"totalPages": 1},
                }
            },
        )()

    dummy_client.get = fake_get
    ep = queries.QueriesEndpoint(dummy_client)

    default_items = list(ep.list("S1"))
    override_items = list(ep.list("S1", size=50))

    assert len(default_items) == 1
    assert len(override_items) == 1
    assert requested_params[0]["size"] == 500
    assert requested_params[1]["size"] == 50


def test_queries_endpoint_is_list_only_and_rejects_undocumented_filters(
    dummy_client, paginator_factory
):
    """Test QueriesEndpoint has no get method, keeps status out of FILTER_ATTRIBUTES, and rejects unknown attributes."""
    ep = queries.QueriesEndpoint(dummy_client)
    async_ep = queries.AsyncQueriesEndpoint(dummy_client)

    assert not hasattr(ep, "get")
    assert not hasattr(async_ep, "get")
    assert not hasattr(queries.QueriesOperationDef, "_id_param")
    assert "status" not in queries.QueriesEndpoint.FILTER_ATTRIBUTES
    assert queries.QueriesEndpoint.LOCAL_FILTER_ATTRIBUTES == frozenset({"status"})

    capture = paginator_factory(queries, [{"annotationId": 701, "status": "OPEN"}])
    assert len(ep.list("S1", annotationId=701)) == 1
    assert capture["params"]["filter"] == "annotationId==701"
    assert len(ep.list("S1", annotation_id=701)) == 1
    assert capture["params"]["filter"] == "annotationId==701"

    with pytest.raises(ConfigurationError, match="unknownAttr"):
        ep.list("S1", unknownAttr="OPEN")


def test_list_splits_local_status_from_upstream_filters_and_applies_before_limit(
    dummy_client, paginator_factory
):
    """Test sync status filtering never forwards status upstream and evaluates before limit."""
    ep = queries.QueriesEndpoint(dummy_client)
    raw_items = [
        {
            "annotationId": 1,
            "subjectKey": "SUBJ-001",
            "queryComments": [{"sequence": 1, "closed": True, "annotationStatus": "Closed"}],
        },
        {
            "annotationId": 2,
            "subjectKey": "SUBJ-001",
            "queryComments": [{"sequence": 1, "closed": False, "annotationStatus": "Answered"}],
        },
        {
            "annotationId": 3,
            "subjectKey": "SUBJ-001",
            "queryComments": [{"sequence": 1, "closed": False, "annotationStatus": "Open"}],
        },
        {
            "annotationId": 4,
            "subjectKey": "SUBJ-001",
            "status": "OPEN",
        },
    ]
    capture = paginator_factory(queries, raw_items)

    open_only = ep.list("S1", status="open")
    assert [q.annotation_id for q in open_only] == [3, 4]
    assert "filter" not in capture["params"]

    compound = ep.list("S1", filter="subjectKey==SUBJ-001;status==OPEN", limit=1)
    assert [q.annotation_id for q in compound] == [3]
    assert capture["params"] == {"filter": "subjectKey==SUBJ-001"}
    assert "limit" not in capture["params"]

    or_statuses = ep.list("S1", filter="status==ANSWERED,status==CLOSED")
    assert [q.annotation_id for q in or_statuses] == [1, 2]
    assert "filter" not in capture["params"]

    with pytest.raises(ValueError, match="Invalid status"):
        ep.list("S1", status="BOGUS")

    with pytest.raises(ValueError, match="Unsupported operator"):
        ep.list("S1", filter="status>OPEN")

    with pytest.raises(ValueError, match="Cannot combine client-side 'status'"):
        ep.list("S1", filter="subjectKey==SUBJ-001,status==OPEN")


@pytest.mark.asyncio
async def test_async_list_splits_local_status_and_applies_before_limit(
    dummy_client, async_paginator_factory
):
    """Test async QueriesEndpoint evaluates compound status filters locally before limit."""
    ep = queries.AsyncQueriesEndpoint(dummy_client)
    raw_items = [
        {"annotationId": 10, "subjectKey": "SUBJ-001", "status": "CLOSED"},
        {"annotationId": 11, "subjectKey": "SUBJ-001", "status": "CANCELLED"},
        {"annotationId": 12, "subjectKey": "SUBJ-001", "status": "OPEN"},
        {"annotationId": 13, "subjectKey": "SUBJ-001", "status": "OPEN"},
    ]
    capture = async_paginator_factory(queries, raw_items)

    result = [q async for q in ep.list("S1", subjectKey="SUBJ-001", status="OPEN", limit=1)]
    assert [q.annotation_id for q in result] == [12]
    assert capture["params"] == {"filter": "subjectKey==SUBJ-001"}
    assert "status" not in capture["params"].get("filter", "")

    df = await ep.to_dataframe("S1", subjectKey="SUBJ-001", status="OPEN", limit=1)
    assert list(df["annotation_id"]) == [12]
    assert capture["params"] == {"filter": "subjectKey==SUBJ-001"}


def test_to_dataframe_success(dummy_client, paginator_factory):
    """Test that to_dataframe exports queried queries to a pandas DataFrame."""
    ep = queries.QueriesEndpoint(dummy_client)
    paginator_factory(queries, [{"annotationId": 1, "status": "OPEN"}])

    df = ep.to_dataframe("S1")

    assert len(df) == 1
    assert df.loc[0, "status"] == "OPEN"


def test_to_dataframe_parameter_forwarding(dummy_client, paginator_factory, patch_build_filter):
    """Test that to_dataframe forwards filters and study key to list."""
    ep = queries.QueriesEndpoint(dummy_client)
    captured = paginator_factory(queries, [{"annotationId": 1}])
    filter_capture = patch_build_filter(queries)

    df = ep.to_dataframe(
        study_key="S1",
        variable="AETERM",
    )

    assert captured["path"] == "/api/v1/edc/studies/S1/queries"
    assert captured["params"] == {"filter": "FILTERED"}
    assert filter_capture["filters"] == {"variable": "AETERM"}
    assert len(df) == 1


def test_to_dataframe_empty_results(dummy_client, paginator_factory):
    """Test that to_dataframe handles empty query results."""
    ep = queries.QueriesEndpoint(dummy_client)
    paginator_factory(queries, [])

    df = ep.to_dataframe("S1")

    assert df.empty


def test_to_dataframe_missing_dependency(monkeypatch, dummy_client, paginator_factory):
    """Test that to_dataframe raises ImportError when pandas is not installed."""
    ep = queries.QueriesEndpoint(dummy_client)
    captured = paginator_factory(queries, [{"annotationId": 1}])
    monkeypatch.setattr("imednet.utils.pandas.pd", None)
    mock_list = MagicMock()
    monkeypatch.setattr(ep, "list", mock_list)

    with pytest.raises(ImportError, match="pandas is required for queries_to_dataframe"):
        ep.to_dataframe("S1")

    mock_list.assert_not_called()
    assert captured["count"] == 0


@pytest.mark.asyncio
async def test_async_to_dataframe_success(dummy_client, async_paginator_factory):
    """Test that async to_dataframe exports queried queries to a pandas DataFrame."""
    ep = queries.AsyncQueriesEndpoint(dummy_client)
    async_paginator_factory(queries, [{"annotationId": 1, "status": "OPEN"}])

    df = await ep.to_dataframe("S1")

    assert len(df) == 1
    assert df.loc[0, "status"] == "OPEN"


@pytest.mark.asyncio
async def test_async_to_dataframe_parameter_forwarding(
    dummy_client, async_paginator_factory, patch_build_filter
):
    """Test that async to_dataframe forwards filters and study key to list."""
    ep = queries.AsyncQueriesEndpoint(dummy_client)
    captured = async_paginator_factory(queries, [{"annotationId": 1}])
    filter_capture = patch_build_filter(queries)

    df = await ep.to_dataframe(
        study_key="S1",
        variable="AETERM",
    )

    assert captured["path"] == "/api/v1/edc/studies/S1/queries"
    assert captured["params"] == {"filter": "FILTERED"}
    assert filter_capture["filters"] == {"variable": "AETERM"}
    assert len(df) == 1


@pytest.mark.asyncio
async def test_async_to_dataframe_empty_results(dummy_client, async_paginator_factory):
    """Test that async to_dataframe handles empty query results."""
    ep = queries.AsyncQueriesEndpoint(dummy_client)
    async_paginator_factory(queries, [])

    df = await ep.to_dataframe("S1")

    assert df.empty


@pytest.mark.asyncio
async def test_async_to_dataframe_missing_dependency(
    monkeypatch, dummy_client, async_paginator_factory
):
    """Test that async to_dataframe raises ImportError when pandas is not installed."""
    ep = queries.AsyncQueriesEndpoint(dummy_client)
    captured = async_paginator_factory(queries, [{"annotationId": 1}])
    monkeypatch.setattr("imednet.utils.pandas.pd", None)
    mock_list = MagicMock()
    monkeypatch.setattr(ep, "list", mock_list)

    with pytest.raises(ImportError, match="pandas is required for queries_to_dataframe"):
        await ep.to_dataframe("S1")

    mock_list.assert_not_called()
    assert captured["count"] == 0


def test_queries_post_filter_page_size_and_chunk_size_semantics() -> None:
    """Acceptance Criteria 1, 2, 3 & Req 4: post-filter page/size slicing, explicit size chunking, and .cursor/.has_more."""
    import httpx
    import respx

    from imednet.core import Client

    # Items 1..10 are CLOSED, items 11..15 are OPEN
    raw_items = [
        {"annotationId": idx, "status": "CLOSED" if idx <= 10 else "OPEN"} for idx in range(1, 16)
    ]

    with respx.mock:
        client = Client(api_key="k", security_key="s", base_url="https://api.test")
        ep = queries.QueriesEndpoint(client)

        route = respx.get("https://api.test/api/v1/edc/studies/STUDY/queries").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": raw_items,
                    "pagination": {
                        "currentPage": 0,
                        "size": 500,
                        "totalPages": 1,
                        "totalElements": 15,
                    },
                },
            )
        )

        # Criterion 1: page=0, size=10 with status="OPEN" skips closed 1..10 and returns [11..15]
        page0_iter = ep.list("STUDY", status="OPEN", page=0, size=10)
        assert page0_iter.cursor is None
        assert page0_iter.has_more is True
        page0_items = list(page0_iter)
        assert [q.annotation_id for q in page0_items] == [11, 12, 13, 14, 15]
        assert page0_iter.has_more is False
        assert page0_iter.cursor is None
        sent_params = dict(route.calls[-1].request.url.params)
        assert sent_params["page"] == "0"
        assert sent_params["size"] == "500"
        assert "filter" not in sent_params

        # Criterion 2: page=1, size=10 returns [] when fewer than 11 items match
        page1_items = list(ep.list("STUDY", status="OPEN", page=1, size=10))
        assert page1_items == []

        # Req 4: explicit size without page and limit stays as HTTP chunk size and scans until exhaustion
        chunk_pages = [
            raw_items[0:5],
            raw_items[5:10],
            raw_items[10:14],
            raw_items[14:15],
        ]
        chunk_route = respx.get("https://api.test/api/v1/edc/studies/STUDY/queries").mock(
            side_effect=[
                httpx.Response(
                    200,
                    json={
                        "data": chunk,
                        "pagination": {
                            "currentPage": page_idx,
                            "size": 5,
                            "totalPages": 4,
                            "totalElements": 15,
                        },
                    },
                )
                for page_idx, chunk in enumerate(chunk_pages)
            ]
        )
        chunk_route.calls.clear()

        stream = ep.list("STUDY", status="OPEN", size=5)
        first_open = next(stream)
        assert first_open.annotation_id == 11
        assert stream.cursor == 3
        assert stream.has_more is True
        remaining_open = list(stream)
        assert [q.annotation_id for q in remaining_open] == [12, 13, 14, 15]
        assert stream.has_more is False
        assert stream.cursor is None
        assert chunk_route.call_count == 4
        for idx, call in enumerate(chunk_route.calls):
            assert call.request.url.params["size"] == "5"
            assert call.request.url.params["page"] == str(idx)


@pytest.mark.asyncio
async def test_async_queries_post_filter_page_size_and_iterator_parity() -> None:
    """Acceptance Criteria 1, 2, 3: AsyncQueriesEndpoint.list post-filter page/size and .cursor/.has_more."""
    import httpx
    import respx

    from imednet.core import AsyncClient

    raw_items = [
        {"annotationId": idx, "status": "CLOSED" if idx <= 10 else "OPEN"} for idx in range(1, 16)
    ]

    with respx.mock:
        client = AsyncClient(api_key="k", security_key="s", base_url="https://api.test")
        ep = queries.AsyncQueriesEndpoint(client)

        respx.get("https://api.test/api/v1/edc/studies/STUDY/queries").mock(
            side_effect=[
                httpx.Response(
                    200,
                    json={
                        "data": raw_items[:8],
                        "pagination": {
                            "currentPage": 0,
                            "size": 500,
                            "totalPages": 2,
                            "totalElements": 15,
                        },
                    },
                ),
                httpx.Response(
                    200,
                    json={
                        "data": raw_items[8:],
                        "pagination": {
                            "currentPage": 1,
                            "size": 500,
                            "totalPages": 2,
                            "totalElements": 15,
                        },
                    },
                ),
                httpx.Response(
                    200,
                    json={
                        "data": raw_items,
                        "pagination": {
                            "currentPage": 0,
                            "size": 500,
                            "totalPages": 1,
                            "totalElements": 15,
                        },
                    },
                ),
            ]
        )

        aiter = ep.list("STUDY", status="OPEN", page=0, size=10)
        assert aiter.cursor is None
        assert aiter.has_more is True
        matched = [q async for q in aiter]
        assert [q.annotation_id for q in matched] == [11, 12, 13, 14, 15]
        assert aiter.has_more is False
        assert aiter.cursor is None

        empty_page1 = [q async for q in ep.list("STUDY", status="OPEN", page=1, size=10)]
        assert empty_page1 == []
        await client.aclose()
