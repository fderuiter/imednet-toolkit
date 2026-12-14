"""Unit tests for short-circuiting empty-list filters across list endpoints."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
import respx

from imednet.core import AsyncClient, Client
from imednet.core.endpoint.operations.list import ListOperation
from imednet.core.endpoint.structs import ListRequestState, ParamState
from imednet.core.paginator import AsyncPaginator, Paginator
from imednet.endpoints.queries import AsyncQueriesEndpoint, QueriesEndpoint
from imednet.endpoints.record_revisions import (
    AsyncRecordRevisionsEndpoint,
    RecordRevisionsEndpoint,
)
from imednet.endpoints.records import AsyncRecordsEndpoint, RecordsEndpoint
from imednet.endpoints.studies import AsyncStudiesEndpoint, StudiesEndpoint
from imednet.endpoints.subjects import AsyncSubjectsEndpoint, SubjectsEndpoint
from imednet.errors.validation import ConfigurationError, PathTraversalValidationError
from imednet.sdk import AsyncImednetSDK, ImednetSDK
from imednet.utils.filters import (
    build_filter_string,
    is_always_empty_query_status_predicates,
    matches_query_status_bounds,
    split_query_status_filters,
)
from imednet.utils.post_filter import PostFilterListOperation, PostFilterSlicePlan
from imednet.utils.record_filter_eval import compile_record_predicate

BASE_URL = "https://api.imednet.example/api/v1/edc"
TEST_API_KEY = "test-key"  # pragma: allowlist secret
TEST_SECURITY_KEY = "test-sec"  # pragma: allowlist secret


def _make_sync_client() -> Client:
    return Client(api_key=TEST_API_KEY, security_key=TEST_SECURITY_KEY, base_url=BASE_URL)


def _make_async_client() -> AsyncClient:
    return AsyncClient(api_key=TEST_API_KEY, security_key=TEST_SECURITY_KEY, base_url=BASE_URL)


def _make_sync_sdk() -> ImednetSDK:
    return ImednetSDK(api_key=TEST_API_KEY, security_key=TEST_SECURITY_KEY, base_url=BASE_URL)


def _make_async_sdk() -> AsyncImednetSDK:
    return AsyncImednetSDK(api_key=TEST_API_KEY, security_key=TEST_SECURITY_KEY, base_url=BASE_URL)


def test_state_dataclasses_default_always_empty_false() -> None:
    """ParamState and ListRequestState default always_empty to False for backward compatibility."""
    param_state = ParamState(study="STUDY1", params={}, other_filters={})
    request_state: ListRequestState[Any] = ListRequestState(
        path="/studies/STUDY1/records",
        params={},
        study="STUDY1",
    )
    assert param_state.always_empty is False
    assert request_state.always_empty is False


def test_build_filter_string_raises_on_empty_list() -> None:
    """Direct build_filter_string calls fail fast with ValueError naming the key."""
    with pytest.raises(ValueError, match="form_key"):
        build_filter_string({"form_key": []})

    with pytest.raises(ValueError, match="subject_key"):
        build_filter_string({"site_id": 1, "subject_key": []})

    # Empty filter mapping remains valid
    assert build_filter_string({}) == ""


def test_list_operation_always_empty_sync_iterator_contract() -> None:
    """ListOperation(always_empty=True) returns an exhausted sync iterator with zero HTTP calls."""
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{BASE_URL}/studies/STUDY1/records").mock(
            return_value=httpx.Response(500, json={"error": "should not be called"})
        )
        client = _make_sync_client()
        try:
            op: ListOperation[dict[str, Any]] = ListOperation(
                path="/studies/STUDY1/records",
                params={},
                page_size=100,
                parse_func=lambda x: x,
                always_empty=True,
            )
            iterator = op.execute_sync(client, Paginator)
            assert getattr(iterator, "cursor") is None
            assert getattr(iterator, "has_more") is False
            assert list(iterator) == []
            getattr(iterator, "close")()
            assert getattr(iterator, "cursor") is None
            assert getattr(iterator, "has_more") is False
            assert len(router.calls) == 0
        finally:
            client.close()


@pytest.mark.asyncio
async def test_list_operation_always_empty_async_iterator_contract() -> None:
    """ListOperation(always_empty=True) returns an exhausted async iterator with zero HTTP calls."""
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{BASE_URL}/studies/STUDY1/records").mock(
            return_value=httpx.Response(500, json={"error": "should not be called"})
        )
        client = _make_async_client()
        try:
            op: ListOperation[dict[str, Any]] = ListOperation(
                path="/studies/STUDY1/records",
                params={},
                page_size=100,
                parse_func=lambda x: x,
                always_empty=True,
            )
            iterator = op.execute_async(client, AsyncPaginator)
            assert getattr(iterator, "cursor") is None
            assert getattr(iterator, "has_more") is False
            items = [item async for item in iterator]
            assert items == []
            await getattr(iterator, "aclose")()
            assert getattr(iterator, "cursor") is None
            assert getattr(iterator, "has_more") is False
            assert len(router.calls) == 0
        finally:
            await client.aclose()


def test_post_filter_list_operation_always_empty_sync_and_async_contract() -> None:
    """PostFilterListOperation(always_empty=True) returns an already-exhausted iterator."""
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{BASE_URL}/studies/STUDY1/queries").mock(
            return_value=httpx.Response(500, json={"error": "should not be called"})
        )
        client = _make_sync_client()
        try:
            op: PostFilterListOperation[dict[str, Any]] = PostFilterListOperation(
                path="/studies/STUDY1/queries",
                params={},
                page_size=100,
                parse_func=lambda x: x,
                predicate=lambda _item: True,
                slice_plan=PostFilterSlicePlan(),
                always_empty=True,
            )
            iterator = op.execute_sync(client, Paginator)
            assert getattr(iterator, "cursor") is None
            assert getattr(iterator, "has_more") is False
            assert list(iterator) == []
            getattr(iterator, "close")()
            assert len(router.calls) == 0
        finally:
            client.close()


@pytest.mark.asyncio
async def test_post_filter_list_operation_always_empty_async_contract() -> None:
    """Async PostFilterListOperation(always_empty=True) returns an exhausted iterator with 0 calls."""
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{BASE_URL}/studies/STUDY1/queries").mock(
            return_value=httpx.Response(500, json={"error": "should not be called"})
        )
        client = _make_async_client()
        try:
            op: PostFilterListOperation[dict[str, Any]] = PostFilterListOperation(
                path="/studies/STUDY1/queries",
                params={},
                page_size=100,
                parse_func=lambda x: x,
                predicate=lambda _item: True,
                slice_plan=PostFilterSlicePlan(),
                always_empty=True,
            )
            iterator = op.execute_async(client, AsyncPaginator)
            assert getattr(iterator, "cursor") is None
            assert getattr(iterator, "has_more") is False
            assert [item async for item in iterator] == []
            await getattr(iterator, "aclose")()
            assert len(router.calls) == 0
        finally:
            await client.aclose()


def test_sync_endpoints_empty_list_filter_zero_http_requests() -> None:
    """Sync list endpoints and SDK get_* methods return zero items with zero HTTP requests."""
    with respx.mock(assert_all_called=False) as router:
        router.get(url__regex=rf"^{BASE_URL}/.*").mock(
            return_value=httpx.Response(500, json={"error": "should not be called"})
        )
        client = _make_sync_client()
        sdk = _make_sync_sdk()
        try:
            records_ep = RecordsEndpoint(client)
            subjects_ep = SubjectsEndpoint(client)

            it = records_ep.list("STUDY1", form_key=[])
            assert getattr(it, "cursor") is None
            assert getattr(it, "has_more") is False
            assert list(it) == []
            getattr(it, "close")()

            # Combined raw filter + empty list kwarg: no trailing-separator syntax error
            assert list(records_ep.list("STUDY1", filter="siteId==1", form_key=[])) == []

            # Combined structured non-empty filter + empty list kwarg
            assert list(records_ep.list("STUDY1", site_id=1, form_key=[])) == []

            # Another standard list endpoint
            assert list(subjects_ep.list("STUDY1", subject_key=[])) == []

            # SDK convenience get_* methods
            assert sdk.get_records("STUDY1", form_key=[]) == []
            assert sdk.get_subjects("STUDY1", subject_key=[]) == []
            assert len(router.calls) == 0
        finally:
            client.close()
            sdk.close()


@pytest.mark.asyncio
async def test_async_endpoints_empty_list_filter_zero_http_requests() -> None:
    """Async list endpoints and SDK async_get_* / get_* methods return zero items with zero calls."""
    with respx.mock(assert_all_called=False) as router:
        router.get(url__regex=rf"^{BASE_URL}/.*").mock(
            return_value=httpx.Response(500, json={"error": "should not be called"})
        )
        client = _make_async_client()
        async_sdk = _make_async_sdk()
        try:
            records_ep = AsyncRecordsEndpoint(client)
            subjects_ep = AsyncSubjectsEndpoint(client)

            ait = records_ep.list("STUDY1", form_key=[])
            assert getattr(ait, "cursor") is None
            assert getattr(ait, "has_more") is False
            assert [item async for item in ait] == []
            await getattr(ait, "aclose")()

            assert [
                item async for item in records_ep.list("STUDY1", filter="siteId==1", form_key=[])
            ] == []
            assert [item async for item in records_ep.list("STUDY1", site_id=1, form_key=[])] == []
            assert [item async for item in subjects_ep.list("STUDY1", subject_key=[])] == []

            assert await async_sdk.get_records("STUDY1", form_key=[]) == []
            assert await async_sdk.get_subjects("STUDY1", subject_key=[]) == []
            with pytest.warns(DeprecationWarning, match="async_get_records"):
                assert await async_sdk.async_get_records("STUDY1", form_key=[]) == []
            assert len(router.calls) == 0
        finally:
            await client.aclose()
            await async_sdk.aclose()


def test_validation_runs_before_empty_list_short_circuit() -> None:
    """Allowlist, raw filter syntax, size, sort, and recordDataFilter validation still fail fast."""
    with respx.mock(assert_all_called=False) as router:
        router.get(url__regex=rf"^{BASE_URL}/.*").mock(
            return_value=httpx.Response(500, json={"error": "should not be called"})
        )
        client = _make_sync_client()
        try:
            records_ep = RecordsEndpoint(client)

            with pytest.raises(ConfigurationError, match="unknown_attr"):
                list(records_ep.list("STUDY1", unknown_attr=[]))

            with pytest.raises(ValueError):
                list(records_ep.list("STUDY1", filter="siteId", form_key=[]))

            with pytest.raises(ConfigurationError, match="badAttr"):
                list(records_ep.list("STUDY1", filter="badAttr==1", form_key=[]))

            with pytest.raises(ValueError, match="size must be a positive integer"):
                list(records_ep.list("STUDY1", size=0, form_key=[]))

            with pytest.raises(ConfigurationError, match="Unsupported sort attribute"):
                list(records_ep.list("STUDY1", sort="nonexistent,asc", form_key=[]))

            with pytest.raises(ValueError):
                list(records_ep.list("STUDY1", record_data_filter="BAD FILTER", form_key=[]))

            with pytest.raises(ValueError, match="Invalid filter operator"):
                list(records_ep.list("STUDY1", site_id=("=~", 1), form_key=[]))

            assert len(router.calls) == 0
        finally:
            client.close()


def test_queries_endpoint_empty_list_and_status_empty_list_sync() -> None:
    """QueriesEndpoint short-circuits status=[] and empty upstream list filters with zero calls."""
    upstream, preds = split_query_status_filters({"status": []})
    assert upstream == {}
    assert preds == [("==", ())]
    assert is_always_empty_query_status_predicates(preds) is True
    assert matches_query_status_bounds({"status": "Open"}, preds) is False

    with respx.mock(assert_all_called=False) as router:
        router.get(url__regex=rf"^{BASE_URL}/.*").mock(
            return_value=httpx.Response(500, json={"error": "should not be called"})
        )
        client = _make_sync_client()
        sdk = _make_sync_sdk()
        try:
            ep = QueriesEndpoint(client)

            it = ep.list("STUDY1", status=[])
            assert getattr(it, "cursor") is None
            assert getattr(it, "has_more") is False
            assert list(it) == []
            getattr(it, "close")()

            assert list(ep.list("STUDY1", status=[], filter="subjectKey==SUBJ-1")) == []
            assert list(ep.list("STUDY1", status="Open", subject_key=[])) == []
            assert list(ep.list("STUDY1", subject_key=[])) == []
            assert sdk.get_queries("STUDY1", status=[]) == []
            assert sdk.get_queries("STUDY1", subject_key=[]) == []

            # Validation still runs with status=[]
            with pytest.raises(ConfigurationError, match="unknown_attr"):
                list(ep.list("STUDY1", status=[], unknown_attr=1))
            with pytest.raises(ValueError, match="Invalid status"):
                list(ep.list("STUDY1", status=[], filter="status==NOT_A_STATUS"))

            assert len(router.calls) == 0
        finally:
            client.close()
            sdk.close()


@pytest.mark.asyncio
async def test_queries_endpoint_empty_list_and_status_empty_list_async() -> None:
    """AsyncQueriesEndpoint short-circuits status=[] and empty upstream filters with zero calls."""
    with respx.mock(assert_all_called=False) as router:
        router.get(url__regex=rf"^{BASE_URL}/.*").mock(
            return_value=httpx.Response(500, json={"error": "should not be called"})
        )
        client = _make_async_client()
        async_sdk = _make_async_sdk()
        try:
            ep = AsyncQueriesEndpoint(client)

            ait = ep.list("STUDY1", status=[])
            assert getattr(ait, "cursor") is None
            assert getattr(ait, "has_more") is False
            assert [item async for item in ait] == []
            await getattr(ait, "aclose")()

            assert [item async for item in ep.list("STUDY1", status="Open", subject_key=[])] == []
            assert [item async for item in ep.list("STUDY1", subject_key=[])] == []
            assert await async_sdk.get_queries("STUDY1", status=[]) == []
            assert len(router.calls) == 0
        finally:
            await client.aclose()
            await async_sdk.aclose()


def test_record_revisions_endpoint_empty_list_sync() -> None:
    """RecordRevisionsEndpoint short-circuits empty list filters in both standard and post-filter paths."""
    with respx.mock(assert_all_called=False) as router:
        router.get(url__regex=rf"^{BASE_URL}/.*").mock(
            return_value=httpx.Response(500, json={"error": "should not be called"})
        )
        client = _make_sync_client()
        sdk = _make_sync_sdk()
        try:
            ep = RecordRevisionsEndpoint(client)

            # Standard ListOperation path
            assert list(ep.list("STUDY1", form_key=[])) == []
            assert list(ep.list("STUDY1", date_created=[])) == []

            # PostFilterListOperation path (secondary date bounds)
            it = ep.list(
                "STUDY1",
                form_key=[],
                start_date="2026-01-01",
                end_date="2026-01-31",
            )
            assert getattr(it, "cursor") is None
            assert getattr(it, "has_more") is False
            assert list(it) == []
            getattr(it, "close")()

            # date_created=[] combined with raw filter or start_date
            assert list(ep.list("STUDY1", date_created=[], filter="formKey==DM")) == []
            assert list(ep.list("STUDY1", date_created=[], start_date="2026-01-01")) == []

            assert sdk.get_record_revisions("STUDY1", form_key=[]) == []

            with pytest.raises(ConfigurationError, match="unknown_attr"):
                list(ep.list("STUDY1", date_created=[], unknown_attr=1))

            assert len(router.calls) == 0
        finally:
            client.close()
            sdk.close()


@pytest.mark.asyncio
async def test_record_revisions_endpoint_empty_list_async() -> None:
    """AsyncRecordRevisionsEndpoint short-circuits empty list filters with zero HTTP requests."""
    with respx.mock(assert_all_called=False) as router:
        router.get(url__regex=rf"^{BASE_URL}/.*").mock(
            return_value=httpx.Response(500, json={"error": "should not be called"})
        )
        client = _make_async_client()
        async_sdk = _make_async_sdk()
        try:
            ep = AsyncRecordRevisionsEndpoint(client)

            assert [item async for item in ep.list("STUDY1", form_key=[])] == []
            ait = ep.list(
                "STUDY1",
                form_key=[],
                start_date="2026-01-01",
                end_date="2026-01-31",
            )
            assert getattr(ait, "cursor") is None
            assert getattr(ait, "has_more") is False
            assert [item async for item in ait] == []
            await getattr(ait, "aclose")()

            assert await async_sdk.get_record_revisions("STUDY1", form_key=[]) == []
            assert len(router.calls) == 0
        finally:
            await client.aclose()
            await async_sdk.aclose()


def test_studies_endpoint_empty_study_key_list_sync() -> None:
    """StudiesEndpoint.list and sdk.get_studies short-circuit empty study_key lists with zero calls."""
    with respx.mock(assert_all_called=False) as router:
        router.get(url__regex=rf"^{BASE_URL}/.*").mock(
            return_value=httpx.Response(500, json={"error": "should not be called"})
        )
        client = _make_sync_client()
        sdk = _make_sync_sdk()
        try:
            ep = StudiesEndpoint(client)

            it = ep.list(study_key=[])
            assert getattr(it, "cursor") is None
            assert getattr(it, "has_more") is False
            assert list(it) == []
            getattr(it, "close")()

            assert list(ep.list(studyKey=[])) == []
            assert sdk.get_studies(study_key=[]) == []
            assert sdk.get_studies(studyKey=[]) == []

            with pytest.raises(ConfigurationError, match="unknown_attr"):
                list(ep.list(study_key=[], unknown_attr=1))

            with pytest.raises(PathTraversalValidationError):
                list(ep.list(study_key=[""]))

            assert len(router.calls) == 0
        finally:
            client.close()
            sdk.close()


@pytest.mark.asyncio
async def test_studies_endpoint_empty_study_key_list_async() -> None:
    """AsyncStudiesEndpoint.list and async_sdk.get_studies short-circuit empty study_key lists."""
    with respx.mock(assert_all_called=False) as router:
        router.get(url__regex=rf"^{BASE_URL}/.*").mock(
            return_value=httpx.Response(500, json={"error": "should not be called"})
        )
        client = _make_async_client()
        async_sdk = _make_async_sdk()
        try:
            ep = AsyncStudiesEndpoint(client)

            ait = ep.list(study_key=[])
            assert getattr(ait, "cursor") is None
            assert getattr(ait, "has_more") is False
            assert [item async for item in ait] == []
            await getattr(ait, "aclose")()

            assert [item async for item in ep.list(studyKey=[])] == []
            assert await async_sdk.get_studies(study_key=[]) == []
            assert await async_sdk.get_studies(studyKey=[]) == []

            assert len(router.calls) == 0
        finally:
            await client.aclose()
            await async_sdk.aclose()


def test_compile_record_predicate_behavior_preserved() -> None:
    """compile_record_predicate still short-circuits empty lists and validates attributes."""
    pred = compile_record_predicate(extra_filters={"form_key": []})
    assert pred.always_empty is True

    with pytest.raises(ConfigurationError, match="unknown_attr"):
        compile_record_predicate(extra_filters={"unknown_attr": []})
