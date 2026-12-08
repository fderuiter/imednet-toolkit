"""Unit tests for record revisions endpoint."""

import pytest

from imednet.core.context import set_study_context
from imednet.endpoints import record_revisions
from imednet.errors import NotFoundError
from imednet.models.record_revisions import RecordRevision


def test_list_uses_filters(dummy_client, paginator_factory, patch_build_filter):
    """Test that list uses documented filters and omits studyKey from filter."""
    set_study_context("S1")
    ep = record_revisions.RecordRevisionsEndpoint(dummy_client)
    capture = paginator_factory(record_revisions, [{"recordRevisionId": 1}])
    patch = patch_build_filter(record_revisions)

    result = ep.list(record_status="Closed")

    assert capture["path"] == "/api/v1/edc/studies/S1/recordRevisions"
    assert capture["params"] == {"filter": "FILTERED"}
    assert patch["filters"] == {"record_status": "Closed"}
    assert isinstance(result[0], RecordRevision)


def test_get_not_found(monkeypatch, dummy_client):
    """Test that get not found."""
    ep = record_revisions.RecordRevisionsEndpoint(dummy_client)

    def fake_impl(self, client, paginator, *, study_key=None, refresh=False, **filters):
        """Helper function to fake impl."""
        return []

    monkeypatch.setattr(record_revisions.RecordRevisionsEndpoint, "_list_sync", fake_impl)

    with pytest.raises(NotFoundError):
        ep.get("S1", 1)


def _sample_revision_payloads() -> list[dict[str, object]]:
    return [
        {
            "studyKey": "S1",
            "recordRevisionId": 101,
            "recordId": 10,
            "recordOid": "REC-10",
            "recordRevision": 1,
            "dataRevision": 1,
            "recordStatus": "Record Incomplete",
            "user": "alice",
            "deleted": False,
            "dateCreated": "2026-01-05T10:00:00Z",
            "lastUpdated": "2026-01-05T10:00:00Z",
        },
        {
            "studyKey": "S1",
            "recordRevisionId": 102,
            "recordId": 10,
            "recordOid": "REC-10",
            "recordRevision": 2,
            "dataRevision": 2,
            "recordStatus": "Record Complete",
            "user": "alice",
            "deleted": False,
            "dateCreated": "2026-01-15T18:00:00-06:00",  # 2026-01-16T00:00:00Z
            "lastUpdated": "2026-01-20T12:00:00Z",
        },
        {
            "studyKey": "S1",
            "recordRevisionId": 103,
            "recordId": 10,
            "recordOid": "REC-10",
            "recordRevision": 3,
            "dataRevision": 2,
            "recordStatus": "Verified",
            "user": "alice",
            "deleted": False,
            "dateCreated": "2026-02-02T09:00:00Z",
            "lastUpdated": "2026-02-02T09:30:00Z",
        },
    ]


def test_sync_list_and_to_dataframe_bounded_dates_single_upstream_clause(dummy_client, monkeypatch):
    """Sync list and to_dataframe send <=1 dateCreated and <=1 lastUpdated upstream and filter secondary bounds locally."""
    pytest.importorskip("pandas")
    ep = record_revisions.RecordRevisionsEndpoint(dummy_client)
    captured_params: list[dict[str, object]] = []
    payloads = _sample_revision_payloads()

    class FakeSyncPaginator:
        has_more = False

        def __init__(self, client, path, params=None, **kwargs):
            captured_params.append(dict(params or {}))

        def __iter__(self):
            return iter(payloads)

    monkeypatch.setattr(ep, "PAGINATOR_CLS", FakeSyncPaginator)

    # 1. start_date + end_date + lastUpdated tuple bounds + post-filter limit
    items = list(
        ep.list(
            "S1",
            start_date="2026-01-10",
            end_date="2026-01-31",
            last_updated=[(">=", "2026-01-18T00:00:00Z"), ("<=", "2026-01-25T23:59:59Z")],
            limit=1,
        )
    )
    assert [rev.record_revision_id for rev in items] == [102]
    upstream_filter = str(captured_params[-1]["filter"])
    assert upstream_filter.count("dateCreated") == 1
    assert upstream_filter.count("lastUpdated") == 1

    # 2. Semicolon-joined raw filter string with dual dateCreated bounds in to_dataframe
    df = ep.to_dataframe(
        "S1",
        filter=("dateCreated>=2026-01-10T00:00:00Z;dateCreated<=2026-01-31T23:59:59Z;user==alice"),
    )
    assert list(df["record_revision_id"]) == [102]
    raw_upstream_filter = str(captured_params[-1]["filter"])
    assert raw_upstream_filter.count("dateCreated") == 1
    assert "user==alice" in raw_upstream_filter

    # 3. Non-date duplicate AND attribute still raises ValueError
    with pytest.raises(ValueError, match="Duplicate filter attribute 'recordId' in AND clause"):
        list(ep.list("S1", filter="recordId==10;recordId==20"))


@pytest.mark.asyncio
async def test_async_list_and_to_dataframe_bounded_dates_single_upstream_clause(
    dummy_client, monkeypatch
):
    """Async list and to_dataframe send <=1 dateCreated and <=1 lastUpdated upstream and filter secondary bounds locally."""
    pytest.importorskip("pandas")
    ep = record_revisions.AsyncRecordRevisionsEndpoint(dummy_client)
    captured_params: list[dict[str, object]] = []
    payloads = _sample_revision_payloads()

    class FakeAsyncPaginator:
        def __init__(self, client, path, params=None, **kwargs):
            captured_params.append(dict(params or {}))

        def __aiter__(self):
            async def _gen():
                for row in payloads:
                    yield row

            return _gen()

    monkeypatch.setattr(ep, "ASYNC_PAGINATOR_CLS", FakeAsyncPaginator)

    items = [
        rev
        async for rev in ep.list(
            "S1",
            dateCreated=[(">=", "2026-01-01T00:00:00Z"), ("<=", "2026-01-31T23:59:59Z")],
            lastUpdated=[(">=", "2026-01-15T00:00:00Z"), ("<=", "2026-01-25T23:59:59Z")],
        )
    ]
    assert [rev.record_revision_id for rev in items] == [102]
    upstream_filter = str(captured_params[-1]["filter"])
    assert upstream_filter.count("dateCreated") == 1
    assert upstream_filter.count("lastUpdated") == 1

    df = await ep.to_dataframe(
        "S1",
        start_date="2026-01-10",
        end_date="2026-01-31",
    )
    assert list(df["record_revision_id"]) == [102]
    df_upstream_filter = str(captured_params[-1]["filter"])
    assert df_upstream_filter.count("dateCreated") == 1


@pytest.mark.asyncio
async def test_record_revisions_post_filter_page_size_chunk_and_iterator_parity() -> None:
    """Acceptance Criteria 2, 3 & Req 4: RecordRevisionsEndpoint post-filter page/size, explicit size chunking, and .cursor/.has_more."""
    import httpx
    import respx

    from imednet.core import AsyncClient, Client

    # Items 1..10 are after end_date (2026-02-10), items 11..15 are inside [2026-01-10, 2026-01-31]
    raw_items = [
        {
            "studyKey": "STUDY",
            "recordRevisionId": idx,
            "recordId": idx,
            "recordRevision": 1,
            "dateCreated": ("2026-02-10T10:00:00Z" if idx <= 10 else "2026-01-20T10:00:00Z"),
        }
        for idx in range(1, 16)
    ]

    with respx.mock:
        sync_client = Client(api_key="k", security_key="s", base_url="https://api.test")
        sync_ep = record_revisions.RecordRevisionsEndpoint(sync_client)

        route = respx.get("https://api.test/api/v1/edc/studies/STUDY/recordRevisions").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": raw_items,
                    "pagination": {
                        "currentPage": 0,
                        "size": 100,
                        "totalPages": 1,
                        "totalElements": 15,
                    },
                },
            )
        )

        # page=0, size=10 skips out-of-window 1..10 and returns [11..15]
        p0_iter = sync_ep.list(
            "STUDY",
            start_date="2026-01-10",
            end_date="2026-01-31",
            page=0,
            size=10,
        )
        assert p0_iter.cursor is None
        assert p0_iter.has_more is True
        p0_items = list(p0_iter)
        assert [r.record_revision_id for r in p0_items] == [11, 12, 13, 14, 15]
        assert p0_iter.has_more is False
        assert p0_iter.cursor is None
        sent = dict(route.calls[-1].request.url.params)
        assert sent["size"] == "100"
        assert sent["page"] == "0"
        assert sent["filter"] == "dateCreated>=2026-01-10T00:00:00Z"

        # Criterion 2: page=1, size=10 returns [] when fewer than 11 items match
        p1_items = list(
            sync_ep.list(
                "STUDY",
                start_date="2026-01-10",
                end_date="2026-01-31",
                page=1,
                size=10,
            )
        )
        assert p1_items == []

        # Req 4: explicit size without page or limit stays as HTTP chunk size and scans all pages
        chunk_slices = [raw_items[0:5], raw_items[5:10], raw_items[10:14], raw_items[14:15]]
        chunk_route = respx.get("https://api.test/api/v1/edc/studies/STUDY/recordRevisions").mock(
            side_effect=[
                httpx.Response(
                    200,
                    json={
                        "data": chunk,
                        "pagination": {
                            "currentPage": idx,
                            "size": 5,
                            "totalPages": 4,
                            "totalElements": 15,
                        },
                    },
                )
                for idx, chunk in enumerate(chunk_slices)
            ]
        )
        chunk_route.calls.clear()
        stream = sync_ep.list(
            "STUDY",
            start_date="2026-01-10",
            end_date="2026-01-31",
            size=5,
        )
        first = next(stream)
        assert first.record_revision_id == 11
        assert stream.cursor == 3
        assert stream.has_more is True
        rest = list(stream)
        assert [r.record_revision_id for r in rest] == [12, 13, 14, 15]
        assert stream.has_more is False
        assert chunk_route.call_count == 4
        assert all(c.request.url.params["size"] == "5" for c in chunk_route.calls)

        # Async parity for page=1, size=10 -> [] and .cursor/.has_more
        async_client = AsyncClient(api_key="k", security_key="s", base_url="https://api.test")
        async_ep = record_revisions.AsyncRecordRevisionsEndpoint(async_client)
        respx.get("https://api.test/api/v1/edc/studies/STUDY/recordRevisions").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": raw_items,
                    "pagination": {
                        "currentPage": 0,
                        "size": 100,
                        "totalPages": 1,
                        "totalElements": 15,
                    },
                },
            )
        )
        async_p1 = [
            r
            async for r in async_ep.list(
                "STUDY",
                start_date="2026-01-10",
                end_date="2026-01-31",
                page=1,
                size=10,
            )
        ]
        assert async_p1 == []

        async_lim = async_ep.list(
            "STUDY",
            start_date="2026-01-10",
            end_date="2026-01-31",
            limit=2,
        )
        assert async_lim.cursor is None
        assert async_lim.has_more is True
        got_async = [r async for r in async_lim]
        assert [r.record_revision_id for r in got_async] == [11, 12]
        assert async_lim.has_more is False
        assert async_lim.cursor is None
        await async_client.aclose()
