"""Unit tests for workflows data extraction."""

from unittest.mock import MagicMock

from imednet.models.record_revisions import RecordRevision
from imednet.models.records import Record
from imednet.models.subjects import Subject
from imednet.models.visits import Visit
from imednet_workflows.data_extraction import DataExtractionWorkflow


def test_extract_records_by_criteria_filters_subject_and_visit() -> None:
    """Test that extract records by criteria filters subject and visit."""
    sdk = MagicMock()
    sdk.get_subjects.return_value = [Subject(subject_key="S1"), Subject(subject_key="S2")]
    sdk.get_visits.return_value = [
        Visit(visit_id=1, subject_key="S1"),
        Visit(visit_id=2, subject_key="S2"),
    ]
    records = [
        Record(record_id=1, subject_key="S1", visit_id=1),
        Record(record_id=2, subject_key="S2", visit_id=2),
        Record(record_id=3, subject_key="S1", visit_id=99),
    ]
    sdk.get_records.return_value = records

    wf = DataExtractionWorkflow(sdk)
    result = wf.extract_records_by_criteria(
        "STUDY",
        subject_filter={"status": "active"},
        visit_filter={"visit_id": 1},
    )

    sdk.get_subjects.assert_called_once_with("STUDY", status="active")
    assert sdk.get_subjects.call_args.kwargs == {"status": "active"}
    sdk.get_visits.assert_called_once_with("STUDY", visit_id=1)
    assert sdk.get_visits.call_args.kwargs == {"visit_id": 1}
    sdk.get_records.assert_called_once_with(
        study_key="STUDY",
        record_data_filter=None,
        visit_id=[1, 2],
    )
    assert sdk.get_records.call_args.kwargs == {
        "study_key": "STUDY",
        "record_data_filter": None,
        "visit_id": [1, 2],
    }

    assert [r.record_id for r in result] == [1, 2]


def test_extract_records_by_criteria_empty_subjects() -> None:
    """Test early return of empty list when subject filter returns no subjects."""
    sdk = MagicMock()
    sdk.get_subjects.return_value = []

    wf = DataExtractionWorkflow(sdk)
    result = wf.extract_records_by_criteria("STUDY", subject_filter={"site": "SITE01"})

    assert result == []
    sdk.get_subjects.assert_called_once_with("STUDY", site="SITE01")
    sdk.get_visits.assert_not_called()
    sdk.get_records.assert_not_called()


def test_extract_records_by_criteria_empty_visits() -> None:
    """Test early return of empty list when visit filter returns no visits."""
    sdk = MagicMock()
    sdk.get_subjects.return_value = [Subject(subject_key="S1")]
    sdk.get_visits.return_value = []

    wf = DataExtractionWorkflow(sdk)
    result = wf.extract_records_by_criteria(
        "STUDY",
        subject_filter={"site": "SITE01"},
        visit_filter={"name": "V1"},
    )

    assert result == []
    sdk.get_subjects.assert_called_once_with("STUDY", site="SITE01")
    sdk.get_visits.assert_called_once_with("STUDY", name="V1")
    sdk.get_records.assert_not_called()


def test_extract_records_by_criteria_no_visits_match_subjects() -> None:
    """Test early return when queried visits belong to different subjects."""
    sdk = MagicMock()
    sdk.get_subjects.return_value = [Subject(subject_key="S1")]
    sdk.get_visits.return_value = [Visit(visit_id=10, subject_key="S99")]

    wf = DataExtractionWorkflow(sdk)
    result = wf.extract_records_by_criteria(
        "STUDY",
        subject_filter={"site": "SITE01"},
        visit_filter={"name": "V1"},
    )

    assert result == []
    sdk.get_records.assert_not_called()


def test_extract_records_by_criteria_subject_filter_only() -> None:
    """Test filtering by subject criteria only when visit filter is None."""
    sdk = MagicMock()
    sdk.get_subjects.return_value = [Subject(subject_key="S1")]
    sdk.get_records.return_value = [
        Record(record_id=1, subject_key="S1", visit_id=10),
        Record(record_id=2, subject_key="S2", visit_id=20),
    ]

    wf = DataExtractionWorkflow(sdk)
    result = wf.extract_records_by_criteria("STUDY", subject_filter={"site": "SITE01"})

    assert [r.record_id for r in result] == [1]
    sdk.get_visits.assert_not_called()


def test_extract_records_by_criteria_visit_filter_only() -> None:
    """Test filtering by visit criteria only when subject filter is None."""
    sdk = MagicMock()
    sdk.get_visits.return_value = [Visit(visit_id=10, subject_key="S1")]
    sdk.get_records.return_value = [
        Record(record_id=1, subject_key="S1", visit_id=10),
        Record(record_id=2, subject_key="S1", visit_id=20),
    ]

    wf = DataExtractionWorkflow(sdk)
    result = wf.extract_records_by_criteria("STUDY", visit_filter={"name": "V1"})

    assert [r.record_id for r in result] == [1]
    sdk.get_subjects.assert_not_called()


def test_extract_records_by_criteria_no_filters() -> None:
    """Test extract records when no subject or visit filters are provided."""
    sdk = MagicMock()
    records = [
        Record(record_id=1, subject_key="S1", visit_id=10),
        Record(record_id=2, subject_key="S2", visit_id=20),
    ]
    sdk.get_records.return_value = records

    wf = DataExtractionWorkflow(sdk)
    result = wf.extract_records_by_criteria("STUDY")

    assert [r.record_id for r in result] == [1, 2]
    sdk.get_subjects.assert_not_called()
    sdk.get_visits.assert_not_called()


def test_extract_records_by_criteria_scaling_benchmark() -> None:
    """Benchmark constant-time set lookups with 1,000 subjects, 2,000 visits, and 10,000 records."""
    import time

    sdk = MagicMock()
    subjects = [Subject(subject_key=f"SUBJ_{i}") for i in range(1000)]
    visits = [Visit(visit_id=i, subject_key=f"SUBJ_{i % 1000}") for i in range(2000)]
    records = [
        Record(record_id=i, subject_key=f"SUBJ_{i % 1200}", visit_id=i % 2500) for i in range(10000)
    ]

    sdk.get_subjects.return_value = subjects
    sdk.get_visits.return_value = visits
    sdk.get_records.return_value = records

    wf = DataExtractionWorkflow(sdk)
    start = time.perf_counter()
    result = wf.extract_records_by_criteria(
        "STUDY",
        subject_filter={"site": "SITE01"},
        visit_filter={"type": "scheduled"},
    )
    elapsed = time.perf_counter() - start

    assert isinstance(result, list)
    expected_subjects = {s.subject_key for s in subjects}
    expected_visits = {v.visit_id for v in visits}
    for record in result:
        assert record.subject_key in expected_subjects
        assert record.visit_id in expected_visits

    # Expected count:
    # subject_key SUBJ_{i % 1200} in expected_subjects when (i % 1200) < 1000
    # visit_id (i % 2500) in expected_visits when (i % 2500) < 2000
    expected_count = sum(1 for i in range(10000) if (i % 1200) < 1000 and (i % 2500) < 2000)
    assert len(result) == expected_count

    # Set lookups execute membership filtering in sub-0.1s (typically ~0.01s),
    # eliminating the 0.31s+ quadratic linear scan latency.
    assert elapsed < 0.15


def test_extract_audit_trail_builds_filters_and_dates() -> None:
    """Test extract_audit_trail sends one dateCreated bound upstream and filters end_date locally."""
    sdk = MagicMock()
    in_window = RecordRevision(
        record_revision_id=1,
        date_created="2026-01-15T12:00:00Z",
    )
    after_window = RecordRevision(
        record_revision_id=2,
        date_created="2026-02-05T00:00:00Z",
    )
    sdk.get_record_revisions.return_value = [in_window, after_window]

    wf = DataExtractionWorkflow(sdk)
    result = wf.extract_audit_trail(
        "STUDY",
        start_date="2026-01-01",
        end_date="2026-02-01",
        user_filter={"role": "data"},
        status="open",
    )

    sdk.get_record_revisions.assert_called_once_with(
        "STUDY",
        role="data",
        status="open",
        dateCreated=(">=", "2026-01-01T00:00:00Z"),
    )
    assert result == [in_window]


def test_extract_audit_trail_emits_single_date_created_http_filter_and_filters_locally() -> None:
    """Test extract_audit_trail sends a valid single-bound filter over HTTP and filters end_date locally."""
    import respx

    from imednet.sdk import ImednetSDK
    from imednet.utils.filters import validate_filter_syntax

    with respx.mock(assert_all_called=True) as router:
        route = router.get("https://api.test/api/v1/edc/studies/STUDY/recordRevisions").respond(
            200,
            json={
                "data": [
                    {
                        "recordRevisionId": 5,
                        "recordId": 10,
                        "recordRevision": 1,
                        "dateCreated": "2026-01-20 09:30:00",
                    },
                    {
                        "recordRevisionId": 6,
                        "recordId": 10,
                        "recordRevision": 2,
                        "dateCreated": "2026-02-03 10:00:00",
                    },
                ]
            },
        )
        sdk = ImednetSDK(api_key="k", security_key="s", base_url="https://api.test")
        wf = DataExtractionWorkflow(sdk)

        revisions = wf.extract_audit_trail(
            "STUDY",
            start_date="2026-01-01",
            end_date="2026-02-01",
        )

        sent_filter = route.calls.last.request.url.params["filter"]
        validate_filter_syntax(sent_filter)
        assert sent_filter == "dateCreated>=2026-01-01T00:00:00Z"
        assert "studyKey" not in sent_filter
        assert "startDate" not in sent_filter
        assert "endDate" not in sent_filter
        assert [r.record_revision_id for r in revisions] == [5]


def test_data_extraction_date_helpers_and_progress_callbacks() -> None:
    """Test date parsing/comparison helpers, progress callbacks, and compound date bounds."""
    from datetime import UTC, date, datetime

    import pytest

    from imednet_workflows.data_extraction import (
        _matches_local_date_bound,
        _parse_date_created_utc,
    )

    assert _parse_date_created_utc(None) is None
    assert _parse_date_created_utc(datetime(2026, 1, 2, 3, 4)) == datetime(
        2026, 1, 2, 3, 4, tzinfo=UTC
    )
    assert _parse_date_created_utc(date(2026, 1, 2)) == datetime(2026, 1, 2, tzinfo=UTC)
    assert _parse_date_created_utc("   ") is None
    assert _parse_date_created_utc("not-a-date") is None
    assert _parse_date_created_utc(12345) is None

    rev_dt = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
    assert _matches_local_date_bound(None, "==", rev_dt) is False
    assert _matches_local_date_bound(rev_dt, "==", datetime(2026, 1, 15, 12, 0)) is True
    assert _matches_local_date_bound(rev_dt, "!=", date(2026, 1, 16)) is True
    assert _matches_local_date_bound(rev_dt, "<", "2026-01-16") is True
    assert _matches_local_date_bound(rev_dt, ">", "2026-01-14") is True
    assert _matches_local_date_bound(rev_dt, ">=", "2026-01-15T12:00:00Z") is True
    assert _matches_local_date_bound(rev_dt, "<=", "bad-bound") is False
    assert _matches_local_date_bound(rev_dt, "==", object()) is False
    with pytest.raises(ValueError, match="Unsupported dateCreated filter operator"):
        _matches_local_date_bound(rev_dt, "~=", rev_dt)

    progress_events: list[str] = []
    sdk = MagicMock()
    sdk.get_subjects.return_value = []
    wf = DataExtractionWorkflow(sdk)
    assert (
        wf.extract_records_by_criteria(
            "STUDY",
            subject_filter={"status": "active"},
            on_progress=progress_events.append,
        )
        == []
    )
    assert any("No subjects matched" in msg for msg in progress_events)

    progress_events.clear()
    sdk.get_subjects.return_value = [Subject(subject_key="S1")]
    sdk.get_visits.return_value = []
    assert (
        wf.extract_records_by_criteria(
            "STUDY",
            subject_filter={"status": "active"},
            visit_filter={"name": "V1"},
            on_progress=progress_events.append,
        )
        == []
    )
    assert any("No visits matched" in msg for msg in progress_events)

    progress_events.clear()
    sdk.get_visits.return_value = [Visit(visit_id=10, subject_key="S1")]
    sdk.get_records.return_value = [Record(record_id=1, subject_key="S1", visit_id=10)]
    matched = wf.extract_records_by_criteria(
        "STUDY",
        subject_filter={"status": "active"},
        visit_filter={"name": "V1"},
        on_progress=progress_events.append,
    )
    assert [r.record_id for r in matched] == [1]
    assert any("Extraction complete" in msg for msg in progress_events)

    sdk.get_record_revisions.return_value = [
        RecordRevision(record_revision_id=1, date_created="2026-01-15T12:00:00Z")
    ]
    revs = wf.extract_audit_trail(
        "STUDY",
        user_filter={"date_created": [(">=", "2026-01-01T00:00:00Z"), "2026-01-15T12:00:00Z"]},
        dateCreated=("<=", "2026-02-01T00:00:00Z"),
    )
    assert [r.record_revision_id for r in revs] == [1]


async def test_data_extraction_workflow_post_filter_limit_page_size_and_iterator_parity() -> None:
    """Acceptance Criteria 3 & 6 & Req 8: DataExtractionWorkflow methods evaluate page/size/limit after revision, Subject, Visit, and deletion checks."""
    import httpx
    import respx

    from imednet.sdk import AsyncImednetSDK, ImednetSDK
    from imednet_workflows.data_extraction import AsyncDataExtractionWorkflow

    # Records Page 0:
    # 1..2 deleted=True on S1/V10
    # 3..4 wrong subject S_OTHER
    # 5..6 wrong visit V99
    # 7..10 valid S1/V10 records!
    # Page 1: should NOT be fetched when limit=2 is satisfied on Page 0!
    page0_records = [
        {"recordId": 1, "subjectKey": "S1", "visitId": 10, "deleted": True},
        {"recordId": 2, "subjectKey": "S1", "visitId": 10, "deleted": True},
        {"recordId": 3, "subjectKey": "S_OTHER", "visitId": 10, "deleted": False},
        {"recordId": 4, "subjectKey": "S_OTHER", "visitId": 10, "deleted": False},
        {"recordId": 5, "subjectKey": "S1", "visitId": 99, "deleted": False},
        {"recordId": 6, "subjectKey": "S1", "visitId": 99, "deleted": False},
        {"recordId": 7, "subjectKey": "S1", "visitId": 10, "deleted": False},
        {"recordId": 8, "subjectKey": "S2", "visitId": 20, "deleted": False},
        {"recordId": 9, "subjectKey": "S1", "visitId": 10, "deleted": False},
        {"recordId": 10, "subjectKey": "S2", "visitId": 20, "deleted": False},
    ]
    page1_records = [
        {"recordId": 11, "subjectKey": "S1", "visitId": 10, "deleted": False},
    ]

    # Revisions Page 0:
    # 1..5 outside end_date (2026-02-20), 6..9 inside [2026-01-10, 2026-01-31]
    page0_revisions = [
        {
            "studyKey": "STUDY",
            "recordRevisionId": idx,
            "recordId": idx,
            "recordOid": f"OID-{idx}",
            "recordRevision": 1,
            "user": "alice",
            "dateCreated": ("2026-02-20T10:00:00Z" if idx <= 5 else "2026-01-20T10:00:00Z"),
        }
        for idx in range(1, 10)
    ]

    with respx.mock:
        respx.get("https://api.test/api/v1/edc/studies/STUDY/subjects").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": [
                        {"subjectId": 1, "subjectKey": "S1"},
                        {"subjectId": 2, "subjectKey": "S2"},
                    ],
                    "pagination": {"currentPage": 0, "size": 100, "totalPages": 1},
                },
            )
        )
        respx.get("https://api.test/api/v1/edc/studies/STUDY/visits").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": [
                        {"visitId": 10, "subjectKey": "S1"},
                        {"visitId": 20, "subjectKey": "S2"},
                    ],
                    "pagination": {"currentPage": 0, "size": 100, "totalPages": 1},
                },
            )
        )

        def _respond_records(request: httpx.Request) -> httpx.Response:
            page_num = int(request.url.params.get("page", "0"))
            rows = page0_records if page_num == 0 else page1_records
            return httpx.Response(
                200,
                json={
                    "data": rows,
                    "pagination": {
                        "currentPage": page_num,
                        "size": 100,
                        "totalPages": 2,
                        "totalElements": 11,
                    },
                },
            )

        rec_route = respx.get("https://api.test/api/v1/edc/studies/STUDY/records").mock(
            side_effect=_respond_records
        )
        rev_route = respx.get("https://api.test/api/v1/edc/studies/STUDY/recordRevisions").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": page0_revisions,
                    "pagination": {
                        "currentPage": 0,
                        "size": 100,
                        "totalPages": 2,
                        "totalElements": 20,
                    },
                },
            )
        )

        sdk = ImednetSDK(api_key="k", security_key="s", base_url="https://api.test")
        wf = DataExtractionWorkflow(sdk)

        # 1. iter_records_by_criteria exposes .cursor and .has_more and returns limit=2 matched items lazily
        rec_route.calls.clear()
        it = wf.iter_records_by_criteria(
            "STUDY",
            subject_filter={"site_name": "North"},
            visit_filter={"interval_name": "Screening"},
            limit=2,
        )
        assert it.cursor is None
        assert it.has_more is True
        first = next(it)
        assert first.record_id == 7
        assert it.cursor is not None
        assert it.has_more is True
        second = next(it)
        assert second.record_id == 8
        assert it.has_more is False
        assert it.cursor is None
        assert list(it) == []
        assert rec_route.call_count == 1  # Page 1 never fetched!

        # 2. extract_records_by_criteria with page=1, size=2 returns [9, 10]
        rec_route.calls.clear()
        sliced_records = wf.extract_records_by_criteria(
            "STUDY",
            subject_filter={"site_name": "North"},
            visit_filter={"interval_name": "Screening"},
            page=1,
            size=2,
        )
        assert [r.record_id for r in sliced_records] == [9, 10]
        assert rec_route.call_count == 1

        # 3. extract_audit_trail & extract_odm_audit_records return limit=2 matched items after end_date check
        rev_route.calls.clear()
        audit_2 = wf.extract_audit_trail(
            "STUDY",
            start_date="2026-01-10",
            end_date="2026-01-31",
            limit=2,
        )
        assert [r.record_revision_id for r in audit_2] == [6, 7]
        assert rev_route.call_count == 1

        rev_route.calls.clear()
        odm_audit_2 = wf.extract_odm_audit_records(
            "STUDY",
            start_date="2026-01-10",
            end_date="2026-01-31",
            limit=2,
        )
        assert len(odm_audit_2) == 2
        assert rev_route.call_count == 1

        # 4. Async parity on AsyncDataExtractionWorkflow
        async with AsyncImednetSDK(
            api_key="k",
            security_key="s",
            base_url="https://api.test",
        ) as async_sdk:
            async_wf = AsyncDataExtractionWorkflow(async_sdk)
            rec_route.calls.clear()
            async_recs = await async_wf.extract_records_by_criteria(
                "STUDY",
                subject_filter={"site_name": "North"},
                visit_filter={"interval_name": "Screening"},
                limit=2,
            )
            assert [r.record_id for r in async_recs] == [7, 8]
            assert rec_route.call_count == 1

            rev_route.calls.clear()
            async_audit = await async_wf.extract_audit_trail(
                "STUDY",
                start_date="2026-01-10",
                end_date="2026-01-31",
                limit=2,
            )
            assert [r.record_revision_id for r in async_audit] == [6, 7]
            assert rev_route.call_count == 1

        # 5. Early empty-match iterator on iter_records_by_criteria still exposes .cursor and .has_more
        respx.get("https://api.test/api/v1/edc/studies/STUDY/subjects").mock(
            return_value=httpx.Response(
                200,
                json={"data": [], "pagination": {"currentPage": 0, "size": 100, "totalPages": 0}},
            )
        )
        empty_it = wf.iter_records_by_criteria("STUDY", subject_filter={"site_name": "Empty"})
        assert empty_it.cursor is None
        assert empty_it.has_more is False
        assert list(empty_it) == []


def test_data_extraction_workflow_supports_keyword_only_endpoint_list_mocks() -> None:
    """Regression test: MagicMock SDKs with keyword-only .list.side_effect = lambda **_kw work cleanly."""
    active_rec = Record(record_id=1, subject_key="S1", deleted=False)
    voided_rec = Record(record_id=2, subject_key="S1", deleted=True)
    in_rev = RecordRevision(record_revision_id=10, date_created="2026-01-15T12:00:00Z")
    out_rev = RecordRevision(record_revision_id=11, date_created="2026-03-01T00:00:00Z")

    sdk = MagicMock()
    sdk.records.list.side_effect = lambda **_kw: iter([active_rec, voided_rec])
    sdk.get_records.side_effect = lambda *_a, **_kw: [active_rec, voided_rec]
    sdk.record_revisions.list.side_effect = lambda **_kw: iter([in_rev, out_rev])

    wf = DataExtractionWorkflow(sdk)
    assert [r.record_id for r in wf.extract_records_by_criteria("S1")] == [1]
    assert [r.record_id for r in wf.extract_records_by_criteria("S1", include_deleted=True)] == [
        1,
        2,
    ]
    assert [r.record_id for r in wf.iter_records_by_criteria("S1")] == [1]
    assert [
        rev.record_revision_id
        for rev in wf.extract_audit_trail("S1", start_date="2026-01-01", end_date="2026-02-01")
    ] == [10]


async def test_extract_and_iter_records_by_criteria_pushdown_http_contract() -> None:
    """Single-value and bounded OR pushdown emit valid iMednet filters in async extract and sync iter."""
    import httpx
    import respx

    from imednet.sdk import AsyncImednetSDK, ImednetSDK
    from imednet.utils.filters import validate_connector_exclusivity, validate_filter_syntax
    from imednet_workflows.data_extraction import AsyncDataExtractionWorkflow

    subjects_payload: list[dict[str, object]] = []
    visits_payload: list[dict[str, object]] = []
    all_records = [
        {"recordId": 1, "subjectKey": "S1", "visitId": 10, "formKey": "AE", "deleted": False},
        {"recordId": 2, "subjectKey": "S2", "visitId": 20, "formKey": "AE", "deleted": False},
        {"recordId": 3, "subjectKey": "S3", "visitId": 30, "formKey": "CM", "deleted": False},
    ]
    seen_record_filters: list[str | None] = []

    def _records_responder(request: httpx.Request) -> httpx.Response:
        flt = request.url.params.get("filter")
        seen_record_filters.append(flt)
        if flt is not None:
            validate_connector_exclusivity(flt)
            validate_filter_syntax(flt)
        return httpx.Response(
            200,
            json={
                "data": all_records,
                "pagination": {"currentPage": 0, "size": 100, "totalPages": 1},
            },
        )

    with respx.mock:
        respx.get("https://api.test/api/v1/edc/studies/STUDY/subjects").mock(
            side_effect=lambda _req: httpx.Response(
                200,
                json={
                    "data": subjects_payload,
                    "pagination": {"currentPage": 0, "size": 100, "totalPages": 1},
                },
            )
        )
        respx.get("https://api.test/api/v1/edc/studies/STUDY/visits").mock(
            side_effect=lambda _req: httpx.Response(
                200,
                json={
                    "data": visits_payload,
                    "pagination": {"currentPage": 0, "size": 100, "totalPages": 1},
                },
            )
        )
        respx.get("https://api.test/api/v1/edc/studies/STUDY/records").mock(
            side_effect=_records_responder
        )

        with ImednetSDK(api_key="k", security_key="s", base_url="https://api.test") as sync_sdk:
            sync_wf = DataExtractionWorkflow(sync_sdk)
            async with AsyncImednetSDK(
                api_key="k",
                security_key="s",
                base_url="https://api.test",
            ) as async_sdk:
                async_wf = AsyncDataExtractionWorkflow(async_sdk)

                # 1. Single subject + single visit -> subjectKey==S1;visitId==10
                subjects_payload[:] = [{"subjectId": 1, "subjectKey": "S1"}]
                visits_payload[:] = [{"visitId": 10, "subjectKey": "S1"}]
                seen_record_filters.clear()
                async_res = await async_wf.extract_records_by_criteria(
                    "STUDY",
                    subject_filter={"site_name": "Site1"},
                    visit_filter={"interval_name": "V1"},
                )
                iter_res = list(
                    sync_wf.iter_records_by_criteria(
                        "STUDY",
                        subject_filter={"site_name": "Site1"},
                        visit_filter={"interval_name": "V1"},
                    )
                )
                assert [r.record_id for r in async_res] == [1]
                assert [r.record_id for r in iter_res] == [1]
                assert seen_record_filters == [
                    "subjectKey==S1;visitId==10",
                    "subjectKey==S1;visitId==10",
                ]

                # 2. Multi-subject without conflicting record_filter -> OR list
                subjects_payload[:] = [
                    {"subjectId": 1, "subjectKey": "S1"},
                    {"subjectId": 2, "subjectKey": "S2"},
                ]
                seen_record_filters.clear()
                async_multi_subj = await async_wf.extract_records_by_criteria(
                    "STUDY",
                    subject_filter={"site_name": "Site1"},
                )
                iter_multi_subj = list(
                    sync_wf.iter_records_by_criteria(
                        "STUDY",
                        subject_filter={"site_name": "Site1"},
                    )
                )
                assert [r.record_id for r in async_multi_subj] == [1, 2]
                assert [r.record_id for r in iter_multi_subj] == [1, 2]
                assert seen_record_filters == [
                    "subjectKey==S1,subjectKey==S2",
                    "subjectKey==S1,subjectKey==S2",
                ]

                # 3. Combined record_filter + multi-subject -> never mixes ';' and ','
                seen_record_filters.clear()
                async_combined = await async_wf.extract_records_by_criteria(
                    "STUDY",
                    record_filter={"form_key": "AE"},
                    subject_filter={"site_name": "Site1"},
                )
                iter_combined = list(
                    sync_wf.iter_records_by_criteria(
                        "STUDY",
                        record_filter={"form_key": "AE"},
                        subject_filter={"site_name": "Site1"},
                    )
                )
                assert [r.record_id for r in async_combined] == [1, 2]
                assert [r.record_id for r in iter_combined] == [1, 2]
                assert seen_record_filters == ["formKey==AE", "formKey==AE"]


async def test_async_extract_records_by_criteria_runs_subject_and_visit_lookups_concurrently() -> (
    None
):
    """AsyncDataExtractionWorkflow awaits get_subjects and get_visits concurrently via asyncio.gather."""
    import asyncio

    from imednet_workflows.data_extraction import AsyncDataExtractionWorkflow

    subjects_started = asyncio.Event()
    visits_started = asyncio.Event()

    class _ConcurrentAsyncSDK:
        async def get_subjects(self, study_key: str, **_kwargs: object) -> list[Subject]:
            subjects_started.set()
            await asyncio.wait_for(visits_started.wait(), timeout=2.0)
            return [Subject(subject_key="S1")]

        async def get_visits(self, study_key: str, **_kwargs: object) -> list[Visit]:
            visits_started.set()
            await asyncio.wait_for(subjects_started.wait(), timeout=2.0)
            return [Visit(visit_id=10, subject_key="S1")]

        async def get_records(self, **_kwargs: object) -> list[Record]:
            return [Record(record_id=1, subject_key="S1", visit_id=10)]

    progress: list[str] = []
    wf = AsyncDataExtractionWorkflow(_ConcurrentAsyncSDK())  # type: ignore[arg-type]
    records = await wf.extract_records_by_criteria(
        "STUDY",
        subject_filter={"site_name": "North"},
        visit_filter={"interval_name": "V1"},
        on_progress=progress.append,
    )
    assert [r.record_id for r in records] == [1]
    assert any("Querying subjects" in msg for msg in progress)
    assert any("Querying visits" in msg for msg in progress)

    # Empty subjects and empty visits on concurrent async path return [] cleanly
    class _EmptyConcurrentAsyncSDK:
        def __init__(self, subjects: list[Subject], visits: list[Visit]) -> None:
            self._subjects = subjects
            self._visits = visits

        async def get_subjects(self, study_key: str, **_kwargs: object) -> list[Subject]:
            return self._subjects

        async def get_visits(self, study_key: str, **_kwargs: object) -> list[Visit]:
            return self._visits

        async def get_records(self, **_kwargs: object) -> list[Record]:
            raise AssertionError("get_records should not be called when metadata is empty")

    empty_subj_progress: list[str] = []
    empty_subj_wf = AsyncDataExtractionWorkflow(_EmptyConcurrentAsyncSDK([], []))  # type: ignore[arg-type]
    assert (
        await empty_subj_wf.extract_records_by_criteria(
            "STUDY",
            subject_filter={"site_name": "Empty"},
            visit_filter={"interval_name": "V1"},
            on_progress=empty_subj_progress.append,
        )
        == []
    )
    assert any("No subjects matched" in msg for msg in empty_subj_progress)

    empty_visit_progress: list[str] = []
    empty_visit_wf = AsyncDataExtractionWorkflow(
        _EmptyConcurrentAsyncSDK([Subject(subject_key="S1")], [])  # type: ignore[arg-type]
    )
    assert (
        await empty_visit_wf.extract_records_by_criteria(
            "STUDY",
            subject_filter={"site_name": "North"},
            visit_filter={"interval_name": "Empty"},
            on_progress=empty_visit_progress.append,
        )
        == []
    )
    assert any("No visits matched" in msg for msg in empty_visit_progress)


async def test_async_iter_records_by_criteria_lazy_streaming_cursor_slicing_and_aclose() -> None:
    """AsyncDataExtractionWorkflow.iter_records_by_criteria streams lazily with cursor, has_more, slicing, and aclose."""
    import httpx
    import respx

    from imednet.sdk import AsyncImednetSDK
    from imednet.spi.utils import AsyncPostFilterSliceIterator
    from imednet_workflows.data_extraction import AsyncDataExtractionWorkflow

    page0_records = [
        {"recordId": 1, "subjectKey": "S1", "visitId": 10, "deleted": True},
        {"recordId": 2, "subjectKey": "S_OTHER", "visitId": 10, "deleted": False},
        {"recordId": 3, "subjectKey": "S1", "visitId": 99, "deleted": False},
        {"recordId": 4, "subjectKey": "S1", "visitId": 10, "deleted": False},
        {"recordId": 5, "subjectKey": "S2", "visitId": 20, "deleted": False},
        {"recordId": 6, "subjectKey": "S1", "visitId": 10, "deleted": False},
        {"recordId": 7, "subjectKey": "S2", "visitId": 20, "deleted": False},
    ]
    page1_records = [
        {"recordId": 8, "subjectKey": "S1", "visitId": 10, "deleted": False},
    ]

    with respx.mock:
        respx.get("https://api.test/api/v1/edc/studies/STUDY/subjects").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": [
                        {"subjectId": 1, "subjectKey": "S1"},
                        {"subjectId": 2, "subjectKey": "S2"},
                    ],
                    "pagination": {"currentPage": 0, "size": 100, "totalPages": 1},
                },
            )
        )
        respx.get("https://api.test/api/v1/edc/studies/STUDY/visits").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": [
                        {"visitId": 10, "subjectKey": "S1"},
                        {"visitId": 20, "subjectKey": "S2"},
                    ],
                    "pagination": {"currentPage": 0, "size": 100, "totalPages": 1},
                },
            )
        )

        def _respond_records(request: httpx.Request) -> httpx.Response:
            page_num = int(request.url.params.get("page", "0"))
            rows = page0_records if page_num == 0 else page1_records
            return httpx.Response(
                200,
                json={
                    "data": rows,
                    "pagination": {
                        "currentPage": page_num,
                        "size": 100,
                        "totalPages": 2,
                        "totalElements": 8,
                    },
                },
            )

        rec_route = respx.get("https://api.test/api/v1/edc/studies/STUDY/records").mock(
            side_effect=_respond_records
        )

        async with AsyncImednetSDK(
            api_key="k",
            security_key="s",
            base_url="https://api.test",
        ) as async_sdk:
            async_wf = AsyncDataExtractionWorkflow(async_sdk)

            # 1. Lazy limit=2 streaming with cursor and has_more; Page 1 never fetched
            rec_route.calls.clear()
            progress: list[str] = []
            stream = await async_wf.iter_records_by_criteria(
                "STUDY",
                subject_filter={"site_name": "North"},
                visit_filter={"interval_name": "Screening"},
                on_progress=progress.append,
                limit=2,
            )
            assert isinstance(stream, AsyncPostFilterSliceIterator)
            assert stream.cursor is None
            assert stream.has_more is True

            first = await stream.__anext__()
            assert first.record_id == 4
            assert stream.cursor is not None
            assert stream.has_more is True

            second = await stream.__anext__()
            assert second.record_id == 5
            assert stream.has_more is False
            assert stream.cursor is None
            assert [r async for r in stream] == []
            assert rec_route.call_count == 1
            assert any("Extraction complete: found 2 matching records." in msg for msg in progress)

            # 2. page=1, size=2 slicing returns [6, 7] lazily
            rec_route.calls.clear()
            paged_stream = await async_wf.iter_records_by_criteria(
                "STUDY",
                subject_filter={"site_name": "North"},
                visit_filter={"interval_name": "Screening"},
                page=1,
                size=2,
            )
            paged_records = [r async for r in paged_stream]
            assert [r.record_id for r in paged_records] == [6, 7]
            assert paged_stream.cursor is None
            assert paged_stream.has_more is False
            assert rec_route.call_count == 1

            # 3. Early stop + aclose() marks iterator exhausted without firing on_complete
            rec_route.calls.clear()
            early_progress: list[str] = []
            early_stream = await async_wf.iter_records_by_criteria(
                "STUDY",
                subject_filter={"site_name": "North"},
                visit_filter={"interval_name": "Screening"},
                on_progress=early_progress.append,
            )
            first_early = await early_stream.__anext__()
            assert first_early.record_id == 4
            await early_stream.aclose()
            assert early_stream.has_more is False
            assert early_stream.cursor is None
            assert [r async for r in early_stream] == []
            assert not any("Extraction complete" in msg for msg in early_progress)
            assert rec_route.call_count == 1


async def test_async_iter_records_by_criteria_concurrent_lookups_empty_short_circuit_and_adapter() -> (
    None
):
    """Test concurrent lookups, empty-match exhausted iterators, and SyncToAsyncFacadeAdapter sequential behavior."""
    import asyncio

    from imednet.spi.utils import AsyncPostFilterSliceIterator, SyncToAsyncFacadeAdapter
    from imednet_workflows.data_extraction import AsyncDataExtractionWorkflow

    subjects_started = asyncio.Event()
    visits_started = asyncio.Event()

    class _ConcurrentAsyncSDK:
        async def get_subjects(self, study_key: str, **_kwargs: object) -> list[Subject]:
            subjects_started.set()
            await asyncio.wait_for(visits_started.wait(), timeout=2.0)
            return [Subject(subject_key="S1")]

        async def get_visits(self, study_key: str, **_kwargs: object) -> list[Visit]:
            visits_started.set()
            await asyncio.wait_for(subjects_started.wait(), timeout=2.0)
            return [Visit(visit_id=10, subject_key="S1")]

        async def get_records(self, **_kwargs: object) -> list[Record]:
            return [Record(record_id=1, subject_key="S1", visit_id=10)]

    wf = AsyncDataExtractionWorkflow(_ConcurrentAsyncSDK())  # type: ignore[arg-type]
    stream = await wf.iter_records_by_criteria(
        "STUDY",
        subject_filter={"site_name": "North"},
        visit_filter={"interval_name": "V1"},
    )
    assert [r.record_id async for r in stream] == [1]

    # Empty subjects and empty visits return exhausted iterator without calling records or on_complete
    class _EmptyAsyncSDK:
        def __init__(self, subjects: list[Subject], visits: list[Visit]) -> None:
            self._subjects = subjects
            self._visits = visits

        async def get_subjects(self, study_key: str, **_kwargs: object) -> list[Subject]:
            return self._subjects

        async def get_visits(self, study_key: str, **_kwargs: object) -> list[Visit]:
            return self._visits

        async def get_records(self, **_kwargs: object) -> list[Record]:
            raise AssertionError("get_records must not be called on empty match")

    for subjects, visits, expected_msg in [
        ([], [Visit(visit_id=10, subject_key="S1")], "No subjects matched"),
        ([Subject(subject_key="S1")], [], "No visits matched"),
        ([Subject(subject_key="S1")], [Visit(visit_id=10, subject_key="S99")], "No visits matched"),
    ]:
        progress: list[str] = []
        empty_wf = AsyncDataExtractionWorkflow(_EmptyAsyncSDK(subjects, visits))  # type: ignore[arg-type]
        empty_stream = await empty_wf.iter_records_by_criteria(
            "STUDY",
            subject_filter={"site_name": "North"},
            visit_filter={"interval_name": "V1"},
            on_progress=progress.append,
        )
        assert isinstance(empty_stream, AsyncPostFilterSliceIterator)
        assert empty_stream.cursor is None
        assert empty_stream.has_more is False
        assert [r async for r in empty_stream] == []
        await empty_stream.aclose()
        assert any(expected_msg in msg for msg in progress)
        assert not any("Extraction complete" in msg for msg in progress)

    # SyncToAsyncFacadeAdapter must remain sequential (skipping get_visits when get_subjects is empty)
    sync_sdk = MagicMock()
    sync_sdk.get_subjects.return_value = []
    adapter_wf = AsyncDataExtractionWorkflow(SyncToAsyncFacadeAdapter(sync_sdk))  # type: ignore[arg-type]
    adapter_stream = await adapter_wf.iter_records_by_criteria(
        "STUDY",
        subject_filter={"site_name": "Empty"},
        visit_filter={"interval_name": "V1"},
    )
    assert adapter_stream.has_more is False
    assert adapter_stream.cursor is None
    assert [r async for r in adapter_stream] == []
    sync_sdk.get_subjects.assert_called_once_with("STUDY", site_name="Empty")
    sync_sdk.get_visits.assert_not_called()
    sync_sdk.get_records.assert_not_called()


async def test_async_iter_records_by_criteria_awaitable_and_fallback_sources_and_aclose_on_error() -> (
    None
):
    """Test awaitable records.list mocks, fallback get_records mocks, and aclose() on extraction error."""
    import pytest

    from imednet_workflows.data_extraction import AsyncDataExtractionWorkflow

    # 1. Awaitable records.list mock returning a list[Record]
    class _AwaitableListEndpoint:
        async def list(self, **_kwargs: object) -> list[Record]:
            return [
                Record(record_id=1, subject_key="S1", visit_id=10, deleted=False),
                Record(record_id=2, subject_key="S1", visit_id=10, deleted=True),
            ]

    class _AwaitableListSDK:
        records = _AwaitableListEndpoint()

    wf_list = AsyncDataExtractionWorkflow(_AwaitableListSDK())  # type: ignore[arg-type]
    stream = await wf_list.iter_records_by_criteria("STUDY")
    assert [r.record_id async for r in stream] == [1]

    # 2. Fallback get_records mock (no records endpoint)
    class _FallbackSDK:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        async def get_records(
            self,
            *,
            study_key: str,
            record_data_filter: str | None = None,
            **kwargs: object,
        ) -> list[Record]:
            self.calls.append(
                {
                    "study_key": study_key,
                    "record_data_filter": record_data_filter,
                    **kwargs,
                }
            )
            return [
                Record(record_id=10, subject_key="S1", visit_id=1, deleted=False),
                Record(record_id=11, subject_key="S1", visit_id=1, deleted=True),
            ]

    fallback_sdk = _FallbackSDK()
    wf_fallback = AsyncDataExtractionWorkflow(fallback_sdk)  # type: ignore[arg-type]
    fallback_stream = await wf_fallback.iter_records_by_criteria(
        "STUDY",
        record_data_filter="A==1",
        include_deleted=True,
    )
    assert [r.record_id async for r in fallback_stream] == [10, 11]
    assert fallback_sdk.calls == [{"study_key": "STUDY", "record_data_filter": "A==1"}]

    # 3. extract_records_by_criteria calls aclose() in finally even when iteration raises
    closed = False

    class _FailingAsyncSource:
        def __init__(self) -> None:
            self._emitted = False

        def __aiter__(self) -> "_FailingAsyncSource":
            return self

        async def __anext__(self) -> Record:
            if not self._emitted:
                self._emitted = True
                return Record(record_id=1, subject_key="S1", visit_id=1, deleted=False)
            raise RuntimeError("boom mid-stream")

        async def aclose(self) -> None:
            nonlocal closed
            closed = True

    class _FailingListEndpoint:
        def list(self, **_kwargs: object) -> _FailingAsyncSource:
            return _FailingAsyncSource()

    class _FailingSDK:
        records = _FailingListEndpoint()

    wf_fail = AsyncDataExtractionWorkflow(_FailingSDK())  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="boom mid-stream"):
        await wf_fail.extract_records_by_criteria("STUDY")
    assert closed is True


async def test_sync_and_async_iter_records_by_criteria_progress_and_redirect_parity() -> None:
    """Sync and async iter_records_by_criteria emit aligned on_progress callbacks and sync redirects async SDKs."""
    import httpx
    import pytest
    import respx

    from imednet.sdk import AsyncImednetSDK, ImednetSDK
    from imednet_workflows.data_extraction import AsyncDataExtractionWorkflow

    with respx.mock:
        respx.get("https://api.test/api/v1/edc/studies/STUDY/subjects").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": [{"subjectId": 1, "subjectKey": "S1"}],
                    "pagination": {"currentPage": 0, "size": 100, "totalPages": 1},
                },
            )
        )
        respx.get("https://api.test/api/v1/edc/studies/STUDY/visits").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": [{"visitId": 10, "subjectKey": "S1"}],
                    "pagination": {"currentPage": 0, "size": 100, "totalPages": 1},
                },
            )
        )
        respx.get("https://api.test/api/v1/edc/studies/STUDY/records").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": [
                        {"recordId": 1, "subjectKey": "S1", "visitId": 10, "deleted": False},
                        {"recordId": 2, "subjectKey": "S2", "visitId": 20, "deleted": False},
                    ],
                    "pagination": {"currentPage": 0, "size": 100, "totalPages": 1},
                },
            )
        )

        sync_progress: list[str] = []
        with ImednetSDK(api_key="k", security_key="s", base_url="https://api.test") as sync_sdk:
            sync_wf = DataExtractionWorkflow(sync_sdk)
            sync_records = list(
                sync_wf.iter_records_by_criteria(
                    "STUDY",
                    subject_filter={"site_name": "North"},
                    visit_filter={"interval_name": "V1"},
                    on_progress=sync_progress.append,
                )
            )

        async_progress: list[str] = []
        async with AsyncImednetSDK(
            api_key="k",
            security_key="s",
            base_url="https://api.test",
        ) as async_sdk:
            async_wf = AsyncDataExtractionWorkflow(async_sdk)
            async_stream = await async_wf.iter_records_by_criteria(
                "STUDY",
                subject_filter={"site_name": "North"},
                visit_filter={"interval_name": "V1"},
                on_progress=async_progress.append,
            )
            async_records = [r async for r in async_stream]

            # Sync wrapper rejects async SDK and redirects to iter_records_by_criteria
            wrong_wf = DataExtractionWorkflow(async_sdk)  # type: ignore[arg-type]
            with pytest.raises(
                TypeError,
                match=r"sdk\.workflows\.data_extraction\.iter_records_by_criteria",
            ):
                wrong_wf.iter_records_by_criteria("STUDY")

        assert [r.record_id for r in sync_records] == [1]
        assert [r.record_id for r in async_records] == [1]
        assert "Filtering records by matched subject keys..." in sync_progress
        assert "Filtering records by matched visit IDs..." in sync_progress
        assert "Extraction complete: found 1 matching records." in sync_progress
        assert set(sync_progress) == set(async_progress)


def test_sync_extract_records_by_criteria_closes_stream_on_error() -> None:
    """DataExtractionWorkflow.extract_records_by_criteria closes the sync stream on mid-stream failure."""
    import pytest

    closed = False

    class _FailingSyncSource:
        def __init__(self) -> None:
            self._emitted = False

        def __iter__(self) -> "_FailingSyncSource":
            return self

        def __next__(self) -> Record:
            if not self._emitted:
                self._emitted = True
                return Record(record_id=1, subject_key="S1", visit_id=1, deleted=False)
            raise RuntimeError("boom sync mid-stream")

        def close(self) -> None:
            nonlocal closed
            closed = True

    class _FailingSyncEndpoint:
        def list(self, **_kwargs: object) -> _FailingSyncSource:
            return _FailingSyncSource()

    class _FailingSyncSDK:
        records = _FailingSyncEndpoint()

    wf = DataExtractionWorkflow(_FailingSyncSDK())  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="boom sync mid-stream"):
        wf.extract_records_by_criteria("STUDY")
    assert closed is True
