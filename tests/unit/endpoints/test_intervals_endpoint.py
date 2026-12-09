"""Unit tests for intervals endpoint."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from imednet.core.context import set_study_context
from imednet.core.paginator import AsyncPaginator
from imednet.endpoints import intervals
from imednet.errors import NotFoundError
from imednet.errors.validation import ConfigurationError
from imednet.models.intervals import Interval


def test_list_uses_default_study_and_page_size_and_rejects_filters(dummy_client, paginator_factory):
    """Test that list uses default study and page size and rejects unbacked filter attributes."""
    set_study_context("S1")
    ep = intervals.IntervalsEndpoint(dummy_client)
    captured = paginator_factory(intervals, [{"intervalId": 1}])

    result = list(ep.list(sort="intervalId,asc"))

    assert captured["path"] == "/api/v1/edc/studies/S1/intervals"
    assert captured["page_size"] == 500
    assert captured["params"] == {"sort": "intervalId,asc"}
    assert isinstance(result[0], Interval)

    with pytest.raises(ConfigurationError, match="Allowed filter attributes: none"):
        list(ep.list(interval_name="Baseline"))

    with pytest.raises(ConfigurationError, match="Allowed filter attributes: none"):
        list(ep.list(filter="intervalName==Baseline"))


def test_get_not_found(dummy_client, paginator_factory):
    """Test that get raises NotFoundError when no matching interval is yielded."""
    ep = intervals.IntervalsEndpoint(dummy_client)
    paginator_factory(intervals, [])

    with pytest.raises(NotFoundError):
        ep.get("S1", 1)


def test_get_streams_multipage_early_exit_sync(dummy_client, response_factory):
    """Test unfiltered sync get() stops fetching pages once the target interval is found."""
    ep = intervals.IntervalsEndpoint(dummy_client)
    requested_pages: list[int] = []

    def fake_get(path, params=None):
        page = params["page"]
        requested_pages.append(page)
        pages = {
            0: {
                "data": [{"intervalId": 1, "intervalName": "Screening"}],
                "pagination": {"totalPages": 3},
            },
            1: {
                "data": [
                    {"intervalId": 2, "intervalName": "Baseline"},
                    {"intervalId": 3, "intervalName": "Week 1"},
                ],
                "pagination": {"totalPages": 3},
            },
            2: {
                "data": [{"intervalId": 4, "intervalName": "Week 2"}],
                "pagination": {"totalPages": 3},
            },
        }
        return response_factory(pages[page])

    dummy_client.get.side_effect = fake_get

    result = ep.get("S1", 2)

    assert isinstance(result, Interval)
    assert result.interval_id == 2
    assert result.interval_name == "Baseline"
    assert requested_pages == [0, 1]


def test_get_streams_multipage_not_found_sync(dummy_client, response_factory):
    """Test unfiltered sync get() raises NotFoundError after scanning all pages."""
    ep = intervals.IntervalsEndpoint(dummy_client)
    requested_pages: list[int] = []

    def fake_get(path, params=None):
        page = params["page"]
        requested_pages.append(page)
        pages = {
            0: {
                "data": [{"intervalId": 1, "intervalName": "Screening"}],
                "pagination": {"totalPages": 2},
            },
            1: {
                "data": [{"intervalId": 2, "intervalName": "Baseline"}],
                "pagination": {"totalPages": 2},
            },
        }
        return response_factory(pages[page])

    dummy_client.get.side_effect = fake_get

    with pytest.raises(NotFoundError):
        ep.get("S1", 999)

    assert requested_pages == [0, 1]


@pytest.mark.asyncio
async def test_async_get_streams_multipage_early_exit_and_cancels_prefetch(
    monkeypatch, dummy_client, response_factory
):
    """Test unfiltered async get() exits early and cancels in-flight prefetch tasks via aclose()."""

    class PrefetchAsyncPaginator(AsyncPaginator):
        def __init__(self, *args, **kwargs):
            kwargs.setdefault("max_concurrency", 2)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(
        intervals.AsyncIntervalsEndpoint, "ASYNC_PAGINATOR_CLS", PrefetchAsyncPaginator
    )
    ep = intervals.AsyncIntervalsEndpoint(dummy_client)

    requested_pages: list[int] = []
    prefetch_started = asyncio.Event()
    cancelled_pages: set[int] = set()

    async def fake_get(path, params=None):
        page = params["page"]
        requested_pages.append(page)
        if page == 0:
            return response_factory(
                {
                    "data": [{"intervalId": 1, "intervalName": "Screening"}],
                    "pagination": {"totalPages": 5},
                }
            )
        if page == 1:
            await prefetch_started.wait()
            return response_factory(
                {
                    "data": [{"intervalId": 2, "intervalName": "Baseline"}],
                    "pagination": {"totalPages": 5},
                }
            )
        prefetch_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled_pages.add(page)
            raise

    dummy_client.get = AsyncMock(side_effect=fake_get)

    result = await ep.get("S1", 2)

    assert isinstance(result, Interval)
    assert result.interval_id == 2
    assert result.interval_name == "Baseline"
    assert 2 in cancelled_pages
    assert 4 not in requested_pages


@pytest.mark.asyncio
async def test_async_get_streams_multipage_not_found(dummy_client, response_factory):
    """Test unfiltered async get() raises NotFoundError when target interval is absent."""
    ep = intervals.AsyncIntervalsEndpoint(dummy_client)
    requested_pages: list[int] = []

    async def fake_get(path, params=None):
        page = params["page"]
        requested_pages.append(page)
        pages = {
            0: {
                "data": [{"intervalId": 1, "intervalName": "Screening"}],
                "pagination": {"totalPages": 2},
            },
            1: {
                "data": [{"intervalId": 2, "intervalName": "Baseline"}],
                "pagination": {"totalPages": 2},
            },
        }
        return response_factory(pages[page])

    dummy_client.get = AsyncMock(side_effect=fake_get)

    with pytest.raises(NotFoundError):
        await ep.get("S1", 999)

    assert requested_pages == [0, 1]


def test_list_makes_request_per_call(dummy_client, paginator_factory):
    """Test that list makes request per call."""
    ep = intervals.IntervalsEndpoint(dummy_client)
    capture = paginator_factory(intervals, [{"intervalId": 1}])

    ep.list(study_key="S1")
    ep.list(study_key="S1")

    assert capture["count"] == 2


def test_list_different_study_keys_make_separate_requests(dummy_client, paginator_factory):
    """Test that list different study keys make separate requests."""
    ep = intervals.IntervalsEndpoint(dummy_client)
    capture = paginator_factory(intervals, [{"intervalId": 1}])

    ep.list(study_key="S1")
    ep.list(study_key="S2")

    assert capture["count"] == 2


def test_to_dataframe_success(dummy_client, paginator_factory):
    """Test that to_dataframe exports queried intervals to a pandas DataFrame."""
    ep = intervals.IntervalsEndpoint(dummy_client)
    paginator_factory(
        intervals,
        [
            {
                "intervalId": 1,
                "intervalName": "Baseline",
                "forms": [{"formId": 10, "formKey": "F1", "formName": "Form 1"}],
            }
        ],
    )

    df = ep.to_dataframe("S1")

    assert len(df) == 1
    assert df.loc[0, "interval_id"] == 1
    assert df.loc[0, "interval_name"] == "Baseline"
    forms_list = df.loc[0, "forms"]
    assert isinstance(forms_list, list)
    assert len(forms_list) == 1
    assert forms_list[0]["form_id"] == 10


def test_to_dataframe_parameter_forwarding(dummy_client, paginator_factory):
    """Test that to_dataframe forwards sort/pagination and rejects filters."""
    ep = intervals.IntervalsEndpoint(dummy_client)
    captured = paginator_factory(intervals, [{"intervalId": 1}])

    df = ep.to_dataframe(
        study_key="S1",
        sort="intervalId,asc",
    )

    assert captured["path"] == "/api/v1/edc/studies/S1/intervals"
    assert captured["params"] == {"sort": "intervalId,asc"}
    assert len(df) == 1

    with pytest.raises(ConfigurationError, match="Allowed filter attributes: none"):
        ep.to_dataframe(study_key="S1", interval_name="Baseline")


def test_to_dataframe_empty_results(dummy_client, paginator_factory):
    """Test that to_dataframe handles empty query results."""
    ep = intervals.IntervalsEndpoint(dummy_client)
    paginator_factory(intervals, [])

    df = ep.to_dataframe("S1")

    assert df.empty


def test_to_dataframe_missing_dependency(monkeypatch, dummy_client, paginator_factory):
    """Test that to_dataframe raises ImportError when pandas is not installed."""
    ep = intervals.IntervalsEndpoint(dummy_client)
    captured = paginator_factory(intervals, [{"intervalId": 1}])
    monkeypatch.setattr("imednet.utils.pandas.pd", None)
    mock_list = MagicMock()
    monkeypatch.setattr(ep, "list", mock_list)

    with pytest.raises(ImportError, match="pandas is required for intervals_to_dataframe"):
        ep.to_dataframe("S1")

    mock_list.assert_not_called()
    assert captured["count"] == 0


@pytest.mark.asyncio
async def test_async_to_dataframe_success(dummy_client, async_paginator_factory):
    """Test that async to_dataframe exports queried intervals to a pandas DataFrame."""
    ep = intervals.AsyncIntervalsEndpoint(dummy_client)
    async_paginator_factory(
        intervals,
        [
            {
                "intervalId": 1,
                "intervalName": "Baseline",
                "forms": [{"formId": 10, "formKey": "F1", "formName": "Form 1"}],
            }
        ],
    )

    df = await ep.to_dataframe("S1")

    assert len(df) == 1
    assert df.loc[0, "interval_id"] == 1
    assert df.loc[0, "interval_name"] == "Baseline"
    forms_list = df.loc[0, "forms"]
    assert isinstance(forms_list, list)
    assert len(forms_list) == 1
    assert forms_list[0]["form_id"] == 10


@pytest.mark.asyncio
async def test_async_to_dataframe_parameter_forwarding(dummy_client, async_paginator_factory):
    """Test that async to_dataframe forwards sort/pagination and rejects filters."""
    ep = intervals.AsyncIntervalsEndpoint(dummy_client)
    captured = async_paginator_factory(intervals, [{"intervalId": 1}])

    df = await ep.to_dataframe(
        study_key="S1",
        sort="intervalId,asc",
    )

    assert captured["path"] == "/api/v1/edc/studies/S1/intervals"
    assert captured["params"] == {"sort": "intervalId,asc"}
    assert len(df) == 1

    with pytest.raises(ConfigurationError, match="Allowed filter attributes: none"):
        await ep.to_dataframe(study_key="S1", interval_name="Baseline")


@pytest.mark.asyncio
async def test_async_to_dataframe_empty_results(dummy_client, async_paginator_factory):
    """Test that async to_dataframe handles empty query results."""
    ep = intervals.AsyncIntervalsEndpoint(dummy_client)
    async_paginator_factory(intervals, [])

    df = await ep.to_dataframe("S1")

    assert df.empty


@pytest.mark.asyncio
async def test_async_to_dataframe_missing_dependency(
    monkeypatch, dummy_client, async_paginator_factory
):
    """Test that async to_dataframe raises ImportError when pandas is not installed."""
    ep = intervals.AsyncIntervalsEndpoint(dummy_client)
    captured = async_paginator_factory(intervals, [{"intervalId": 1}])
    monkeypatch.setattr("imednet.utils.pandas.pd", None)
    mock_list = MagicMock()
    monkeypatch.setattr(ep, "list", mock_list)

    with pytest.raises(ImportError, match="pandas is required for intervals_to_dataframe"):
        await ep.to_dataframe("S1")

    mock_list.assert_not_called()
    assert captured["count"] == 0
