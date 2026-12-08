"""Unit tests for PostFilterSliceIterator, AsyncPostFilterSliceIterator, and slice helpers."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
import respx

from imednet.core import AsyncClient, Client
from imednet.core.endpoint.operations.list import _AsyncPaginatedIterator, _PaginatedIterator
from imednet.core.paginator import AsyncPaginator, Paginator
from imednet.spi import utils as spi_utils
from imednet.utils.async_bridge import _SyncEndpointAsyncAdapter
from imednet.utils.post_filter import (
    AsyncPostFilterSliceIterator,
    PostFilterSliceIterator,
    PostFilterSlicePlan,
    extract_post_filter_slice,
)


def test_spi_utils_lazily_exports_post_filter_primitives() -> None:
    """Verify imednet.spi.utils lazily exposes all post-filter iterators and helpers."""
    expected_exports = {
        "AsyncPostFilterSliceIterator",
        "PostFilterSliceIterator",
        "PostFilterSlicePlan",
        "collect_post_filtered_async",
        "extract_post_filter_slice",
        "filter_supported_fallback_kwargs",
        "matches_query_status_bounds",
        "resolve_endpoint_list_callable",
        "split_query_status_filters",
    }
    assert expected_exports.issubset(set(spi_utils.__all__))
    assert spi_utils.PostFilterSliceIterator is PostFilterSliceIterator
    assert spi_utils.AsyncPostFilterSliceIterator is AsyncPostFilterSliceIterator
    assert spi_utils.PostFilterSlicePlan is PostFilterSlicePlan


def test_extract_post_filter_slice_semantics_and_validation() -> None:
    """Verify 0-based page/size/limit extraction, chunk size preservation, and error checks."""
    # Default: no page, size, or limit
    params: dict[str, Any] = {"filter": "variable==AETERM"}
    plan = extract_post_filter_slice(params, default_page_size=500)
    assert plan == PostFilterSlicePlan(
        skip=0,
        take=None,
        upstream_page_size=None,
        page=None,
        slice_size=None,
    )
    assert params == {"filter": "variable==AETERM"}

    # Explicit size ONLY (no page, no limit): stays as upstream HTTP chunk size, scans to exhaustion
    params = {"size": 25, "filter": "variable==AETERM"}
    plan = extract_post_filter_slice(params, default_page_size=500)
    assert plan == PostFilterSlicePlan(
        skip=0,
        take=None,
        upstream_page_size=25,
        page=None,
        slice_size=None,
    )
    assert "size" not in params

    # Explicit size > MAX_PAGE_SIZE without page/limit clamps upstream_page_size to 500
    params = {"size": 1000}
    plan = extract_post_filter_slice(params, default_page_size=100)
    assert plan.upstream_page_size == 500
    assert plan.take is None

    # 0-based page + size
    params = {"page": 2, "size": 10}
    plan = extract_post_filter_slice(params, default_page_size=500)
    assert plan == PostFilterSlicePlan(
        skip=20,
        take=10,
        upstream_page_size=None,
        page=2,
        slice_size=10,
    )
    assert params == {}

    # page without size uses default_page_size as slice size
    params = {"page": 1}
    plan = extract_post_filter_slice(params, default_page_size=100)
    assert plan == PostFilterSlicePlan(
        skip=100,
        take=100,
        upstream_page_size=None,
        page=1,
        slice_size=100,
    )

    # page + size + limit caps take to min(slice_size, limit)
    params = {"page": 1, "size": 10, "limit": 4}
    plan = extract_post_filter_slice(params, default_page_size=500)
    assert plan == PostFilterSlicePlan(
        skip=10,
        take=4,
        upstream_page_size=None,
        page=1,
        slice_size=10,
    )
    assert params == {}

    # Validation checks
    for bad_params in (
        {"page": -1},
        {"page": True},
        {"page": 1.5},
        {"page": "abc"},
        {"size": 0},
        {"size": -5},
        {"size": False},
        {"limit": 0},
        {"limit": -2},
        {"limit": True},
    ):
        with pytest.raises(ValueError):
            extract_post_filter_slice(dict(bad_params), default_page_size=100)


@respx.mock
def test_sync_post_filter_iterator_cursor_has_more_and_bounded_pages() -> None:
    """Verify PostFilterSliceIterator matches _PaginatedIterator .cursor/.has_more and stops lazily."""
    client = Client(api_key="k", security_key="s", base_url="https://api.test")

    # Page 0: 2 closed, 2 open; Page 1: 2 closed (no open!); Page 2: should NEVER be fetched when limit=2
    pages = [
        {
            "data": [
                {"id": 1, "open": False},
                {"id": 2, "open": True},
                {"id": 3, "open": False},
                {"id": 4, "open": True},
            ],
            "pagination": {"currentPage": 0, "size": 4, "totalPages": 3, "totalElements": 12},
        },
        {
            "data": [
                {"id": 5, "open": False},
                {"id": 6, "open": False},
                {"id": 7, "open": False},
                {"id": 8, "open": False},
            ],
            "pagination": {"currentPage": 1, "size": 4, "totalPages": 3, "totalElements": 12},
        },
        {
            "data": [
                {"id": 9, "open": False},
                {"id": 10, "open": False},
            ],
            "pagination": {"currentPage": 2, "size": 4, "totalPages": 3, "totalElements": 12},
        },
    ]

    route = respx.get("https://api.test/items").mock(
        side_effect=[httpx.Response(200, json=p) for p in pages]
    )

    completed_counts: list[int] = []

    def _on_complete(count: int) -> None:
        completed_counts.append(count)

    paginator = Paginator(client, "/items", page_size=4)
    base_iter = _PaginatedIterator(paginator, lambda row: row)
    it = PostFilterSliceIterator(
        base_iter,
        lambda row: bool(row["open"]),
        skip=0,
        take=2,
        on_complete=_on_complete,
    )

    # Before start: matches _PaginatedIterator contract
    assert it.cursor is None
    assert it.has_more is True
    assert route.call_count == 0

    first = next(it)
    assert first["id"] == 2
    assert it.cursor is not None
    # Lazy 1-item lookahead finds id=4 in Page 0 without fetching Page 1
    assert it.has_more is True
    assert it.has_more is True  # Idempotent repeated check
    assert route.call_count == 1

    second = next(it)
    assert second["id"] == 4
    # Reached take=2 -> exhausted immediately without fetching Page 1 or Page 2!
    assert it.has_more is False
    assert it.cursor is None
    assert route.call_count == 1

    with pytest.raises(StopIteration):
        next(it)
    assert completed_counts == [2]

    # Also test trailing non-matching pages when take is unbounded:
    route.reset()
    route.side_effect = [httpx.Response(200, json=p) for p in pages]
    paginator2 = Paginator(client, "/items", page_size=4)
    it2 = PostFilterSliceIterator(
        _PaginatedIterator(paginator2, lambda row: row),
        lambda row: bool(row["open"]),
    )
    assert next(it2)["id"] == 2
    assert next(it2)["id"] == 4
    # Checking has_more scans remaining non-matching pages and transitions cleanly to False
    assert it2.has_more is False
    assert it2.cursor is None
    with pytest.raises(StopIteration):
        next(it2)


@pytest.mark.asyncio
@respx.mock
async def test_async_post_filter_iterator_cursor_has_more_and_aclose() -> None:
    """Verify AsyncPostFilterSliceIterator exposes .cursor, .has_more, and bounded page fetches."""
    client = AsyncClient(api_key="k", security_key="s", base_url="https://api.test")
    pages = [
        {
            "data": [
                {"id": 1, "open": False},
                {"id": 2, "open": True},
                {"id": 3, "open": False},
                {"id": 4, "open": False},
            ],
            "pagination": {"currentPage": 0, "size": 4, "totalPages": 1, "totalElements": 4},
        }
    ]
    respx.get("https://api.test/async-items").mock(
        side_effect=[httpx.Response(200, json=p) for p in pages]
    )

    paginator = AsyncPaginator(client, "/async-items", page_size=4)
    base_iter = _AsyncPaginatedIterator(paginator, lambda row: row)
    ait = AsyncPostFilterSliceIterator(
        base_iter,
        lambda row: bool(row["open"]),
    )

    assert ait.cursor is None
    assert ait.has_more is True

    first = await ait.__anext__()
    assert first["id"] == 2
    # Remaining items in the single page (id=3, id=4) fail predicate, so in-page lookahead marks exhausted!
    assert ait.has_more is False
    assert ait.cursor is None

    with pytest.raises(StopAsyncIteration):
        await ait.__anext__()

    await ait.aclose()
    await client.aclose()


@pytest.mark.asyncio
async def test_sync_endpoint_async_adapter_offload_threads_streams_without_full_materialization() -> (
    None
):
    """Verify _SyncEndpointAsyncAdapter(offload_threads=True).list streams lazily and closes iterator."""
    yielded_upstream = 0
    closed = False

    class _StreamingIter:
        def __iter__(self) -> _StreamingIter:
            return self

        def __next__(self) -> int:
            nonlocal yielded_upstream
            if yielded_upstream >= 100:
                raise StopIteration
            yielded_upstream += 1
            return yielded_upstream

        def close(self) -> None:
            nonlocal closed
            closed = True

    class _SyncEp:
        def list(self, study_key: str) -> _StreamingIter:
            return _StreamingIter()

    adapter = _SyncEndpointAsyncAdapter(_SyncEp(), offload_threads=True)
    got: list[int] = []
    gen = adapter.list("STUDY")
    async for val in gen:
        got.append(val)
        if len(got) == 3:
            break
    await gen.aclose()

    assert got == [1, 2, 3]
    # Did NOT materialize all 100 items via list(list_fn(...))!
    assert yielded_upstream == 3
    assert closed is True


def test_resolve_endpoint_list_callable_supports_keyword_only_and_positional_stubs() -> None:
    """Verify resolve_endpoint_list_callable handles keyword-only mock lambdas and positional stubs."""
    from unittest.mock import MagicMock

    from imednet.utils.async_bridge import SyncToAsyncFacadeAdapter
    from imednet.utils.post_filter import resolve_endpoint_list_callable

    # 1. Keyword-only mock side_effect (e.g. lambda **_kw: iter(...))
    kw_sdk = MagicMock()
    kw_sdk.records.list.side_effect = lambda **_kw: iter([_kw["study_key"]])
    fn_direct = resolve_endpoint_list_callable(kw_sdk, "records", "get_records")
    assert fn_direct is not None
    assert list(fn_direct(study_key="S1")) == ["S1"]

    adapted_kw_sdk = SyncToAsyncFacadeAdapter(kw_sdk)
    fn_adapted = resolve_endpoint_list_callable(adapted_kw_sdk, "records", "get_records")
    assert fn_adapted is not None

    # 2. Positional-parameter stub without 'study_key' parameter name
    pos_sdk = MagicMock()
    pos_sdk.records.list.side_effect = lambda sk: iter([f"pos:{sk}"])
    fn_pos = resolve_endpoint_list_callable(pos_sdk, "records", "get_records")
    assert fn_pos is not None
    assert list(fn_pos(study_key="S2", size=50)) == ["pos:S2"]
