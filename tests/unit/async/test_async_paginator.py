"""Unit tests for async paginator."""

import pytest

from imednet.core.paginator import AsyncPaginator


class DummyAsyncClient:
    """Test suite for DummyAsyncClient."""

    def __init__(self, responses):
        """Initialize the test object."""
        self.responses = responses
        self.calls = []

    async def get(self, path, params=None):
        """Helper function to get."""
        self.calls.append({"path": path, "params": params})
        data = self.responses.pop(0)
        return type("Resp", (), {"json": lambda self, d=data: d})()


@pytest.mark.asyncio
async def test_iterates_pages():
    """Test that iterates pages asynchronously."""
    client = DummyAsyncClient(
        [
            {"data": [1], "pagination": {"totalPages": 2}},
            {"data": [2], "pagination": {"totalPages": 2}},
        ]
    )
    paginator = AsyncPaginator(client, "/items", page_size=10)

    items = []
    async for item in paginator:
        items.append(item)

    assert items == [1, 2]
    assert client.calls[0]["params"] == {"page": 0, "size": 10}
    assert client.calls[1]["params"] == {"page": 1, "size": 10}


@pytest.mark.asyncio
async def test_async_paginator_bounds_and_tracks_has_more() -> None:
    """AsyncPaginator enforces 1 <= size <= 500 and tracks has_more across page boundaries."""
    client = DummyAsyncClient(
        [
            {"data": [10, 20], "pagination": {"page": 0, "size": 500, "totalPages": 3}},
            {"data": [30], "pagination": {"page": 1, "size": 500, "totalPages": 2}},
        ]
    )
    paginator = AsyncPaginator(
        client,
        "/items",
        params={"size": 500},
        page_size=100,
        max_concurrency=1,
    )
    assert paginator.page_size == 500
    assert paginator.cursor is None
    assert paginator.has_more is True

    with pytest.raises(ValueError, match="between 1 and 500"):
        AsyncPaginator(client, "/items", page_size=0)
    with pytest.raises(ValueError, match="between 1 and 500"):
        AsyncPaginator(client, "/items", params={"size": 1200})

    ait = paginator.__aiter__()
    first = await ait.__anext__()
    assert first == 10
    # Mid-page: second item of page 0 is still buffered AND cursor points to page 1
    assert paginator.has_more is True
    assert len(client.calls) == 1
    assert client.calls[0]["params"] == {"page": 0, "size": 500}

    second = await ait.__anext__()
    assert second == 20
    # End of page 0, before fetching page 1: cursor is 1 so has_more remains True without 2nd call
    assert paginator.has_more is True
    assert len(client.calls) == 1

    third = await ait.__anext__()
    assert third == 30
    assert paginator.has_more is False
    with pytest.raises(StopAsyncIteration):
        await ait.__anext__()
    assert paginator.has_more is False
    assert len(client.calls) == 2


@pytest.mark.asyncio
async def test_async_sdk_list_forwards_params_and_supports_bounded_consumption() -> None:
    """AsyncImednetSDK endpoints forward filter/sort/size/recordDataFilter and track has_more."""
    import httpx
    import respx

    from imednet import AsyncImednetSDK
    from imednet.errors.validation import ConfigurationError

    with respx.mock(assert_all_called=False) as router:
        records_route = router.get("https://api.test/api/v1/edc/studies/S1/records").mock(
            side_effect=lambda req: httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "recordId": int(req.url.params["page"]) * 2 + idx + 1,
                            "studyKey": "S1",
                            "subjectKey": f"SUB-{idx + 1}",
                            "formKey": "AE",
                        }
                        for idx in range(2)
                    ],
                    "pagination": {
                        "page": int(req.url.params["page"]),
                        "size": int(req.url.params["size"]),
                        "totalPages": 3,
                        "totalItems": 6,
                    },
                },
            )
        )
        users_route = router.get("https://api.test/api/v1/edc/studies/S1/users").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": [{"userId": "u-1", "login": "clinician"}],
                    "pagination": {"page": 0, "size": 500, "totalPages": 1, "totalItems": 1},
                },
            )
        )

        async with AsyncImednetSDK(
            api_key="test-key",  # pragma: allowlist secret
            security_key="test-secret",  # pragma: allowlist secret
            base_url="https://api.test",
        ) as sdk:
            record_iter = sdk.records.list(
                "S1",
                filter="formKey==AE;recordId>=1",
                record_data_filter="AESER==Serious;AGE>=18",
                sort="dateCreated,desc",
                size=2,
            )
            bounded = [await record_iter.__anext__(), await record_iter.__anext__()]
            assert [r.record_id for r in bounded] == [1, 2]
            assert record_iter.has_more is True
            assert records_route.call_count == 1

            sent_params = dict(records_route.calls[0].request.url.params)
            assert sent_params["page"] == "0"
            assert sent_params["size"] == "2"
            assert sent_params["sort"] == "dateCreated,desc"
            assert sent_params["recordDataFilter"] == "AESER==Serious;AGE>=18"
            assert "formKey==AE" in sent_params["filter"]
            assert "recordId>=1" in sent_params["filter"]

            users = [
                u
                async for u in sdk.users.list(
                    "S1",
                    include_inactive=True,
                    sort="login,asc",
                    size=900,
                )
            ]
            assert len(users) == 1
            assert dict(users_route.calls[0].request.url.params) == {
                "includeInactive": "true",
                "sort": "login,asc",
                "size": "500",
                "page": "0",
            }

            with pytest.raises(ConfigurationError, match="does not support query filtering"):
                sdk.users.list("S1", login="clinician")


def test_bulk_endpoints_and_workflow_expose_page_size_500() -> None:
    """All five bulk endpoints and data extraction workflow default to 500 while studies stays 100."""
    from imednet.constants import DEFAULT_PAGE_SIZE, LARGE_PAGE_SIZE
    from imednet.endpoints.codings import AsyncCodingsEndpoint, CodingsEndpoint
    from imednet.endpoints.record_revisions import (
        AsyncRecordRevisionsEndpoint,
        RecordRevisionsEndpoint,
    )
    from imednet.endpoints.records import AsyncRecordsEndpoint, RecordsEndpoint
    from imednet.endpoints.studies import AsyncStudiesEndpoint, StudiesEndpoint
    from imednet.endpoints.subjects import AsyncSubjectsEndpoint, SubjectsEndpoint
    from imednet.endpoints.visits import AsyncVisitsEndpoint, VisitsEndpoint
    from imednet_workflows import data_extraction

    assert DEFAULT_PAGE_SIZE == 100
    assert LARGE_PAGE_SIZE == 500
    assert StudiesEndpoint.PAGE_SIZE == 100
    assert AsyncStudiesEndpoint.PAGE_SIZE == 100
    assert data_extraction._DEFAULT_RECORD_PAGE_SIZE == 500

    for endpoint_cls in (
        RecordsEndpoint,
        AsyncRecordsEndpoint,
        RecordRevisionsEndpoint,
        AsyncRecordRevisionsEndpoint,
        SubjectsEndpoint,
        AsyncSubjectsEndpoint,
        VisitsEndpoint,
        AsyncVisitsEndpoint,
        CodingsEndpoint,
        AsyncCodingsEndpoint,
    ):
        assert endpoint_cls.PAGE_SIZE == 500


@pytest.mark.parametrize("bad_concurrency", [0, -1, True, False, 1.5, "abc"])
def test_async_paginator_and_list_operation_reject_invalid_max_concurrency(
    bad_concurrency: object,
) -> None:
    """AsyncPaginator and ListOperation validate max_concurrency >= 1 integer."""
    from imednet.core.endpoint.operations.list import ListOperation

    client = DummyAsyncClient([])
    with pytest.raises(ValueError, match="max_concurrency"):
        AsyncPaginator(client, "/items", max_concurrency=bad_concurrency)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="max_concurrency"):
        ListOperation(
            path="/items",
            params={},
            page_size=100,
            parse_func=lambda x: x,
            max_concurrency=bad_concurrency,  # type: ignore[arg-type]
        )


@pytest.mark.asyncio
async def test_async_paginator_bounded_prefetch_preserves_order_and_respects_cap() -> None:
    """AsyncPaginator overlaps pages 1..N-1 within max_concurrency and yields items in ascending page order."""
    import asyncio

    active = 0
    peak_active = 0
    requested_pages: list[int] = []

    class DelayedAsyncClient:
        async def get(self, path: str, params: dict[str, int] | None = None):
            nonlocal active, peak_active
            page = int((params or {})["page"])
            requested_pages.append(page)
            active += 1
            peak_active = max(peak_active, active)
            try:
                # Reverse latency so later pages resolve before earlier pages.
                await asyncio.sleep(0.005 * (8 - page))
            finally:
                active -= 1
            payload = {
                "data": [page * 10 + 1, page * 10 + 2],
                "pagination": {"page": page, "size": 2, "totalPages": 7},
            }
            return type("Resp", (), {"json": lambda self, d=payload: d})()

    paginator = AsyncPaginator(
        DelayedAsyncClient(),  # type: ignore[arg-type]
        "/items",
        page_size=2,
        max_concurrency=3,
    )
    items = [item async for item in paginator]

    assert requested_pages[0] == 0
    assert sorted(requested_pages) == [0, 1, 2, 3, 4, 5, 6]
    assert peak_active == 3
    assert items == [page * 10 + offset for page in range(7) for offset in (1, 2)]
    assert paginator.cursor is None
    assert paginator.has_more is False


@pytest.mark.asyncio
async def test_async_paginator_sequential_fallback_when_max_concurrency_is_one() -> None:
    """AsyncPaginator falls back to sequential fetching when max_concurrency == 1."""
    import asyncio

    active = 0
    peak_active = 0

    class SequentialCheckClient:
        async def get(self, path: str, params: dict[str, int] | None = None):
            nonlocal active, peak_active
            page = int((params or {})["page"])
            active += 1
            peak_active = max(peak_active, active)
            try:
                await asyncio.sleep(0.005)
            finally:
                active -= 1
            payload = {
                "data": [page],
                "pagination": {"page": page, "size": 1, "totalPages": 4},
            }
            return type("Resp", (), {"json": lambda self, d=payload: d})()

    paginator = AsyncPaginator(
        SequentialCheckClient(),  # type: ignore[arg-type]
        "/items",
        page_size=1,
        max_concurrency=1,
    )
    assert [item async for item in paginator] == [0, 1, 2, 3]
    assert peak_active == 1


@pytest.mark.asyncio
async def test_async_paginator_limit_caps_prefetched_pages() -> None:
    """AsyncPaginator does not prefetch pages beyond those needed to satisfy explicit limit."""
    import asyncio

    requested_pages: list[int] = []

    class LimitedClient:
        async def get(self, path: str, params: dict[str, int] | None = None):
            page = int((params or {})["page"])
            requested_pages.append(page)
            await asyncio.sleep(0.002)
            payload = {
                "data": [page * 10 + i for i in range(10)],
                "pagination": {"page": page, "size": 10, "totalPages": 10},
            }
            return type("Resp", (), {"json": lambda self, d=payload: d})()

    paginator = AsyncPaginator(
        LimitedClient(),  # type: ignore[arg-type]
        "/items",
        params={"size": 10, "limit": 25},
        page_size=500,
        max_concurrency=4,
    )
    items = [item async for item in paginator]
    assert len(items) == 25
    assert items == list(range(25))
    # Only pages 0, 1, 2 are needed for 25 items at size=10; pages 3..9 must not be requested.
    assert sorted(requested_pages) == [0, 1, 2]
    assert paginator.has_more is False
    assert paginator.cursor is None


@pytest.mark.asyncio
async def test_async_paginator_aclose_cancels_pending_prefetch_tasks() -> None:
    """Calling aclose() or breaking after page 1 cancels all pending prefetch tasks cleanly."""
    import asyncio
    import warnings

    from imednet.core.endpoint.operations.list import ListOperation

    cancelled_pages: list[int] = []
    started_pages: list[int] = []
    gate = asyncio.Event()

    class BlockingClient:
        async def get(self, path: str, params: dict[str, int] | None = None):
            page = int((params or {})["page"])
            started_pages.append(page)
            if page >= 2:
                try:
                    await gate.wait()
                except asyncio.CancelledError:
                    cancelled_pages.append(page)
                    raise
            payload = {
                "data": [page * 10 + 1, page * 10 + 2],
                "pagination": {"page": page, "size": 2, "totalPages": 6},
            }
            return type("Resp", (), {"json": lambda self, d=payload: d})()

    op = ListOperation(
        path="/items",
        params={},
        page_size=2,
        parse_func=lambda x: x,
        max_concurrency=3,
    )
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        ait = op.execute_async(BlockingClient(), AsyncPaginator)  # type: ignore[arg-type]
        collected: list[int] = []
        async for item in ait:
            collected.append(item)
            if len(collected) == 3:
                break
        await ait.aclose()  # type: ignore[attr-defined]

    assert collected == [1, 2, 11]
    assert set(cancelled_pages) >= {2, 3}
    runtime_warnings = [w for w in caught if issubclass(w.category, RuntimeWarning)]
    assert runtime_warnings == []


@pytest.mark.asyncio
async def test_async_paginator_error_on_page_k_cancels_remaining_and_propagates() -> None:
    """An error or PaginationError on page k cancels remaining prefetches and propagates at page k."""
    import asyncio

    from imednet.errors.client import PaginationError

    cancelled_pages: list[int] = []
    gate = asyncio.Event()

    class FailingClient:
        def __init__(self, *, mode: str) -> None:
            self.mode = mode

        async def get(self, path: str, params: dict[str, int] | None = None):
            page = int((params or {})["page"])
            if page == 2:
                await asyncio.sleep(0.002)
                if self.mode == "http":
                    raise RuntimeError("page 2 failed")
                payload = {
                    "data": [21, 22],
                    "pagination": {"page": 2, "size": 2, "totalPages": "bad"},
                }
                return type("Resp", (), {"json": lambda self, d=payload: d})()
            if page >= 3:
                try:
                    await gate.wait()
                except asyncio.CancelledError:
                    cancelled_pages.append(page)
                    raise
            payload = {
                "data": [page * 10 + 1, page * 10 + 2],
                "pagination": {"page": page, "size": 2, "totalPages": 6},
            }
            return type("Resp", (), {"json": lambda self, d=payload: d})()

    seen: list[int] = []
    paginator = AsyncPaginator(
        FailingClient(mode="http"),  # type: ignore[arg-type]
        "/items",
        page_size=2,
        max_concurrency=4,
    )
    with pytest.raises(RuntimeError, match="page 2 failed"):
        async for item in paginator:
            seen.append(item)
    assert seen == [1, 2, 11, 12]
    assert set(cancelled_pages) >= {3, 4}

    cancelled_pages.clear()
    seen_pag: list[int] = []
    paginator_bad = AsyncPaginator(
        FailingClient(mode="pagination"),  # type: ignore[arg-type]
        "/items",
        page_size=2,
        max_concurrency=4,
    )
    with pytest.raises(PaginationError, match="totalPages"):
        async for item in paginator_bad:
            seen_pag.append(item)
    assert seen_pag == [1, 2, 11, 12]
    assert set(cancelled_pages) >= {3, 4}
