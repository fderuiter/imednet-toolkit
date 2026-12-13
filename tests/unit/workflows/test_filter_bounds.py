"""Regression tests for workflow filter-bound planning and local multi-item filtering."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
import respx

from imednet.models.queries import Query
from imednet.models.records import Record
from imednet.models.subjects import Subject
from imednet.sdk import ImednetSDK
from imednet.utils.filters import (
    build_filter_string,
    validate_connector_exclusivity,
    validate_filter_syntax,
)
from imednet_workflows._filter_bounds import (
    plan_missing_record_id_batches,
    plan_record_criteria_pushdown,
)
from imednet_workflows.cached_loader import CachedRecordsLoader
from imednet_workflows.query_management import QueryManagementWorkflow
from imednet_workflows.record_mapper import RecordMapper


def test_delta_and_missing_record_queries_emit_whole_second_utc_and_single_attribute_bounds(
    tmp_path: Path,
) -> None:
    """_fetch_delta_records emits whole-second UTC and _fetch_missing_records uses == or >= with local filtering."""
    with respx.mock(assert_all_called=True) as router:
        seen_filters: list[str] = []

        def _records_responder(request: httpx.Request) -> httpx.Response:
            flt = request.url.params.get("filter", "")
            seen_filters.append(flt)
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "studyKey": "STUDY",
                            "recordId": 3,
                            "formId": 10,
                            "formKey": "FORM",
                            "subjectKey": "S1",
                            "dateModified": "2026-02-01T12:30:45Z",
                            "recordData": {"v": 3},
                        },
                        {
                            "studyKey": "STUDY",
                            "recordId": 5,
                            "formId": 10,
                            "formKey": "FORM",
                            "subjectKey": "S1",
                            "dateModified": "2026-02-01T12:30:45Z",
                            "recordData": {"v": 5},
                        },
                        {
                            "studyKey": "STUDY",
                            "recordId": 8,
                            "formId": 10,
                            "formKey": "FORM",
                            "subjectKey": "S1",
                            "dateModified": "2026-02-01T12:30:45Z",
                            "recordData": {"v": 8},
                        },
                    ]
                },
            )

        router.get("https://api.test/api/v1/edc/studies/STUDY/records").mock(
            side_effect=_records_responder
        )

        with ImednetSDK(api_key="k", security_key="s", base_url="https://api.test") as sdk:
            loader = CachedRecordsLoader(sdk, cache_dir=tmp_path / "http-contract-cache")

            blank_hwm_delta = loader._fetch_delta_records("STUDY", "   ")
            assert len(blank_hwm_delta) == 3
            assert seen_filters[-1] == "deleted==false"

            delta = loader._fetch_delta_records("STUDY", "2026-02-01T14:30:45.999999+02:00")
            assert len(delta) == 3
            assert seen_filters[-1] == "dateModified>=2026-02-01T12:30:45Z"

            assert loader._fetch_missing_records("STUDY", set()) == []
            assert len(seen_filters) == 2

            single_missing = loader._fetch_missing_records("STUDY", {5})
            assert [r.record_id for r in single_missing] == [5]
            assert seen_filters[-1] == "recordId==5"

            multi_missing = loader._fetch_missing_records("STUDY", {3, 8})
            assert [r.record_id for r in multi_missing] == [3, 8]
            assert seen_filters[-1] == "recordId==3,recordId==8"


def test_sync_records_preflight_and_multi_missing_backfill_uses_single_ge_bound(
    tmp_path: Path,
) -> None:
    """Count-preflight reconciliation with multiple missing draft IDs emits recordId>=min_id once."""
    active_records: dict[int, dict[str, Any]] = {
        1: Record(
            study_key="STUDY",
            record_id=1,
            form_id=10,
            form_key="FORM",
            subject_key="S1",
            date_modified="2024-01-01 00:00:00+00:00",
            record_data={"v": 1},
        ).model_dump(mode="json", by_alias=True),
    }
    observed_filters: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        filt = params.get("filter", "")
        rdf = params.get("recordDataFilter")
        size = int(params.get("size", "100"))
        items = [active_records[k] for k in sorted(active_records)]
        if filt:
            observed_filters.append(filt)

        if "dateModified>=" in filt:
            return httpx.Response(
                200,
                json={
                    "data": [],
                    "pagination": {
                        "currentPage": 0,
                        "size": size,
                        "totalPages": 0,
                        "totalElements": 0,
                    },
                },
            )
        if filt.startswith("recordId>="):
            floor_id = int(filt.removeprefix("recordId>="))
            matched = [r for r in items if int(r["recordId"]) >= floor_id]
            return httpx.Response(
                200,
                json={
                    "data": matched,
                    "pagination": {
                        "currentPage": 0,
                        "size": size,
                        "totalPages": 1,
                        "totalElements": len(matched),
                    },
                },
            )
        if filt.startswith("recordId=="):
            wanted_ids = {
                int(part.removeprefix("recordId=="))
                for part in filt.split(",")
                if part.startswith("recordId==")
            }
            matched = [r for r in items if int(r["recordId"]) in wanted_ids]
            return httpx.Response(
                200,
                json={
                    "data": matched,
                    "pagination": {
                        "currentPage": 0,
                        "size": size,
                        "totalPages": 1,
                        "totalElements": len(matched),
                    },
                },
            )
        if rdf == "none" and size == 1:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"studyKey": "STUDY", "recordId": items[0]["recordId"], "formKey": "FORM"}
                    ],
                    "pagination": {
                        "currentPage": 0,
                        "size": 1,
                        "totalPages": len(items),
                        "totalElements": len(items),
                    },
                },
            )
        if rdf == "none":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"studyKey": "STUDY", "recordId": r["recordId"], "formKey": r["formKey"]}
                        for r in items
                    ],
                    "pagination": {
                        "currentPage": 0,
                        "size": size,
                        "totalPages": 1,
                        "totalElements": len(items),
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "data": items,
                "pagination": {
                    "currentPage": 0,
                    "size": size,
                    "totalPages": 1,
                    "totalElements": len(items),
                },
            },
        )

    with respx.mock(assert_all_called=True) as router:
        router.get("https://api.test/api/v1/edc/studies/STUDY/records").mock(side_effect=_handler)
        with ImednetSDK(api_key="k", security_key="s", base_url="https://api.test") as sdk:
            loader = CachedRecordsLoader(sdk, cache_dir=tmp_path / "preflight-multi-missing")
            loader.sync_records("STUDY", reconcile=True)
            assert [r.record_id for r in loader.get_cached_records("STUDY")] == [1]

            observed_filters.clear()
            for draft_id in (4, 9):
                active_records[draft_id] = Record(
                    study_key="STUDY",
                    record_id=draft_id,
                    form_id=10,
                    form_key="FORM",
                    subject_key=f"S{draft_id}",
                    date_modified=None,
                    record_data={"v": draft_id},
                ).model_dump(mode="json", by_alias=True)
            loader.sync_records("STUDY", reconcile=True)
            assert [r.record_id for r in loader.get_cached_records("STUDY")] == [1, 4, 9]
            assert "dateModified>=2024-01-01T00:00:00Z" in observed_filters
            assert "recordId==4,recordId==9" in observed_filters


def test_workflow_site_query_and_variable_metadata_single_vs_multi_item_edge_cases() -> None:
    """Verify single-Subject caller-filter collision avoidance and variable whitelist deduplication."""
    sdk = MagicMock()
    sdk.get_subjects.return_value = [Subject(subject_key="S1")]
    sdk.get_queries.return_value = [
        Query(annotation_id=1, subject_key=" S1 "),
        Query(annotation_id=2, subject_key="OTHER"),
        Query(annotation_id=3, subject_key=None),
    ]
    wf = QueryManagementWorkflow(sdk)

    # Caller already supplied an inline subjectKey filter on a single-Subject Site -> filter locally
    matched = wf.get_queries_by_site(
        "STUDY",
        "Site 1",
        additional_filter={"filter": "subjectKey==OTHER"},
    )
    sdk.get_queries.assert_called_once_with("STUDY", filter="subjectKey==OTHER")
    assert [q.annotation_id for q in matched] == [1]

    # Single-Subject Site with caller OR filter avoids mixing ';' and ',' upstream
    sdk.get_queries.reset_mock()
    or_matched = wf.get_queries_by_site(
        "STUDY",
        "Site 1",
        additional_filter={"annotation_type": ["subject", "record"]},
    )
    sdk.get_queries.assert_called_once_with("STUDY", annotation_type=["subject", "record"])
    assert [q.annotation_id for q in or_matched] == [1]

    sdk.get_queries.reset_mock()
    raw_or_matched = wf.get_queries_by_site(
        "STUDY",
        "Site 1",
        additional_filter={"filter": "annotationType==subject,annotationType==record"},
    )
    sdk.get_queries.assert_called_once_with(
        "STUDY",
        filter="annotationType==subject,annotationType==record",
    )
    assert [q.annotation_id for q in raw_or_matched] == [1]

    with respx.mock(assert_all_called=True) as router:
        var_route = router.get("https://api.test/api/v1/edc/studies/STUDY/variables").respond(
            200,
            json={
                "data": [
                    {"variableName": "AGE", "label": "Age", "formId": 10},
                    {"variableName": "WT", "label": "Weight", "formId": 20},
                ]
            },
        )
        with ImednetSDK(api_key="k", security_key="s", base_url="https://api.test") as real_sdk:
            mapper = RecordMapper(real_sdk)

            # Deduplicated single-item whitelists still push down scalar filters
            mapper._fetch_variable_metadata(
                "STUDY",
                variable_whitelist=["AGE", "AGE"],
                form_whitelist=[10, 10],
            )
            assert (
                var_route.calls.last.request.url.params["filter"] == "formId==10;variableName==AGE"
            )

            # Single variable with multi-form pushes down only variableName
            var_route.calls.clear()
            mapper._fetch_variable_metadata(
                "STUDY",
                variable_whitelist=["AGE"],
                form_whitelist=[10, 20],
            )
            assert var_route.calls.last.request.url.params["filter"] == "variableName==AGE"

            # Multi-variable without form omits server filter and filters in memory
            var_route.calls.clear()
            var_keys, _ = mapper._fetch_variable_metadata(
                "STUDY",
                variable_whitelist=["AGE", "WT"],
                form_whitelist=None,
            )
            assert "filter" not in var_route.calls.last.request.url.params
            assert var_keys == ["AGE", "WT"]


def test_plan_missing_record_id_batches_caps_and_fallback() -> None:
    """plan_missing_record_id_batches splits sorted IDs within clause, length, and batch caps."""
    assert plan_missing_record_id_batches(set()) == []
    assert plan_missing_record_id_batches({5}) == [[5]]
    assert plan_missing_record_id_batches({50000, 10}) == [[10, 50000]]

    # Clause count cap
    assert plan_missing_record_id_batches({5, 1, 4, 2, 3}, max_clauses=2, max_batches=5) == [
        [1, 2],
        [3, 4],
        [5],
    ]

    # Filter-string length cap: "recordId==10,recordId==20" is 25 chars
    assert plan_missing_record_id_batches(
        {10, 20, 30},
        max_clauses=10,
        max_filter_length=25,
        max_batches=5,
    ) == [[10, 20], [30]]

    # Single clause larger than max_filter_length triggers fallback (None)
    assert plan_missing_record_id_batches({100000}, max_filter_length=10) is None

    # Exceeding max_batches triggers fallback (None)
    assert plan_missing_record_id_batches({1, 2, 3, 4, 5}, max_clauses=2, max_batches=2) is None
    assert plan_missing_record_id_batches({1, 2}, max_batches=0) is None

    with pytest.raises(ValueError, match="max_clauses"):
        plan_missing_record_id_batches({1}, max_clauses=0)
    with pytest.raises(ValueError, match="max_filter_length"):
        plan_missing_record_id_batches({1}, max_filter_length=0)


def test_cached_loader_fetch_missing_records_sparse_or_batches_dedup_and_fallback(
    tmp_path: Path,
) -> None:
    """_fetch_missing_records uses exact OR batches for sparse IDs, deduplicates, and falls back."""
    seen_filters: list[str] = []
    downloaded_count = 0

    def _responder(request: httpx.Request) -> httpx.Response:
        nonlocal downloaded_count
        flt = request.url.params.get("filter", "")
        seen_filters.append(flt)
        validate_connector_exclusivity(flt)
        validate_filter_syntax(flt)

        if flt.startswith("recordId=="):
            wanted = [
                int(part.removeprefix("recordId=="))
                for part in flt.split(",")
                if part.startswith("recordId==")
            ]
            # Simulate duplicate row returned by upstream to verify deduplication
            rows = [
                {
                    "studyKey": "STUDY",
                    "recordId": rid,
                    "formId": 10,
                    "formKey": "FORM",
                    "subjectKey": "S1",
                    "recordData": {"v": rid},
                }
                for rid in wanted
            ]
            if wanted == [10, 50000]:
                downloaded_count += len(rows)
                return httpx.Response(200, json={"data": rows})
            # Include a duplicate on multi-batch calls to exercise deduplication
            if rows:
                rows.append(dict(rows[0]))
            return httpx.Response(200, json={"data": rows})

        assert flt == "recordId>=1"
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "studyKey": "STUDY",
                        "recordId": 1,
                        "formId": 10,
                        "formKey": "FORM",
                        "subjectKey": "S1",
                        "recordData": {"v": 1},
                    },
                    {
                        "studyKey": "STUDY",
                        "recordId": 501,
                        "formId": 10,
                        "formKey": "FORM",
                        "subjectKey": "S1",
                        "recordData": {"v": 501},
                    },
                ]
            },
        )

    with respx.mock(assert_all_called=True) as router:
        router.get("https://api.test/api/v1/edc/studies/STUDY/records").mock(side_effect=_responder)
        with ImednetSDK(api_key="k", security_key="s", base_url="https://api.test") as sdk:
            loader = CachedRecordsLoader(sdk, cache_dir=tmp_path / "sparse-or-cache")

            # 1. Sparse {10, 50000} emits exact OR query and downloads only 2 records
            sparse = loader._fetch_missing_records("STUDY", {10, 50000})
            assert [r.record_id for r in sparse] == [10, 50000]
            assert downloaded_count == 2
            assert seen_filters == ["recordId==10,recordId==50000"]

            # 2. 60 IDs split into 2 OR batches (50 + 10) and deduplicated
            seen_filters.clear()
            batch_ids = set(range(1, 61))
            batched = loader._fetch_missing_records("STUDY", batch_ids)
            assert len(seen_filters) == 2
            assert len(batched) == 60
            assert {r.record_id for r in batched} == batch_ids

            # 3. Exceeding batch budget (501 IDs > 10 * 50) falls back to recordId>=1
            seen_filters.clear()
            overflow_ids = set(range(1, 502))
            fallback = loader._fetch_missing_records("STUDY", overflow_ids)
            assert seen_filters == ["recordId>=1"]
            assert [r.record_id for r in fallback] == [1, 501]


def test_plan_record_criteria_pushdown_rules_and_conflicts() -> None:
    """plan_record_criteria_pushdown obeys single-value, OR-cap, and connector-exclusivity rules."""
    # Single subject and single visit combine with existing AND filter
    planned = plan_record_criteria_pushdown(
        {"form_key": "AE", "size": 50},
        matching_subject_keys={"S1"},
        matching_visit_ids={10},
    )
    assert planned == {"form_key": "AE", "size": 50, "subject_key": "S1", "visit_id": 10}
    flt = build_filter_string({k: v for k, v in planned.items() if k != "size"})
    validate_filter_syntax(flt)

    # Single subject + multi visit pushes only subject_key (no mixed ';' and ',')
    planned_mixed = plan_record_criteria_pushdown(
        {},
        matching_subject_keys={"S1"},
        matching_visit_ids={10, 20},
    )
    assert planned_mixed == {"subject_key": "S1"}

    # Multi visit + multi subject with only non-filter params prefers visit_id OR list
    planned_or = plan_record_criteria_pushdown(
        {"size": 50, "sort": "recordId"},
        matching_subject_keys={"S2", "S1"},
        matching_visit_ids={20, 10},
    )
    assert planned_or == {"size": 50, "sort": "recordId", "visit_id": [10, 20]}

    # When visit_id exceeds cap, falls back to subject_key OR list
    planned_subj_fallback = plan_record_criteria_pushdown(
        {},
        matching_subject_keys={"S2", "S1"},
        matching_visit_ids={1, 2, 3, 4},
        max_or_items=2,
    )
    assert planned_subj_fallback == {"subject_key": ["S1", "S2"]}

    # Combined record_filter + multi-subject avoids mixing ';' and ','
    assert plan_record_criteria_pushdown(
        {"form_key": "AE"},
        matching_subject_keys={"S1", "S2"},
    ) == {"form_key": "AE"}

    # Caller OR list blocks single-subject pushdown
    assert plan_record_criteria_pushdown(
        {"form_key": ["AE", "CM"]},
        matching_subject_keys={"S1"},
    ) == {"form_key": ["AE", "CM"]}

    # Caller raw OR filter or duplicate attribute in raw filter blocks pushdown
    assert plan_record_criteria_pushdown(
        {"filter": "formKey==AE,formKey==CM"},
        matching_subject_keys={"S1"},
    ) == {"filter": "formKey==AE,formKey==CM"}
    assert plan_record_criteria_pushdown(
        {"filter": "subjectKey==OTHER"},
        matching_subject_keys={"S1"},
        matching_visit_ids={10},
    ) == {"filter": "subjectKey==OTHER", "visit_id": 10}
    assert plan_record_criteria_pushdown(
        {"extra_params": {"filter": "formKey==AE"}},
        matching_subject_keys={"S1", "S2"},
    ) == {"extra_params": {"filter": "formKey==AE"}}
    assert plan_record_criteria_pushdown(
        {"filter": 123},
        matching_subject_keys={"S1"},
    ) == {"filter": 123}


def test_build_delta_watermark_filter_stays_inclusive_and_unlocks_boundary_echo_preflight(
    tmp_path: Path,
) -> None:
    """build_delta_watermark_filter keeps dateModified>= and boundary echoes still trigger count preflight."""
    from imednet_workflows._filter_bounds import build_delta_watermark_filter

    assert (
        build_delta_watermark_filter("2026-02-01T14:30:45.999999+02:00")
        == "dateModified>=2026-02-01T12:30:45Z"
    )

    boundary_record = Record(
        study_key="STUDY",
        record_id=1,
        form_id=10,
        form_key="FORM",
        subject_key="S1",
        date_modified="2024-01-01 00:00:00+00:00",
        record_data={"v": 1},
    ).model_dump(mode="json", by_alias=True)
    observed_params: list[dict[str, str]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        observed_params.append(params)
        filt = params.get("filter", "")
        rdf = params.get("recordDataFilter")
        size = int(params.get("size", "100"))
        if "dateModified>=" in filt:
            return httpx.Response(
                200,
                json={
                    "data": [boundary_record],
                    "pagination": {
                        "currentPage": 0,
                        "size": size,
                        "totalPages": 1,
                        "totalElements": 1,
                    },
                },
            )
        if rdf == "none" and size == 1:
            return httpx.Response(
                200,
                json={
                    "data": [{"studyKey": "STUDY", "recordId": 1, "formKey": "FORM"}],
                    "pagination": {
                        "currentPage": 0,
                        "size": 1,
                        "totalPages": 1,
                        "totalElements": 1,
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "data": [boundary_record],
                "pagination": {
                    "currentPage": 0,
                    "size": size,
                    "totalPages": 1,
                    "totalElements": 1,
                },
            },
        )

    with respx.mock(assert_all_called=True) as router:
        router.get("https://api.test/api/v1/edc/studies/STUDY/records").mock(side_effect=_handler)
        with ImednetSDK(api_key="k", security_key="s", base_url="https://api.test") as sdk:
            loader = CachedRecordsLoader(sdk, cache_dir=tmp_path / "boundary-echo-preflight")
            loader.sync_records("STUDY", reconcile=True)
            assert len(observed_params) == 1

            observed_params.clear()
            loader.sync_records("STUDY", reconcile=True)
            assert len(observed_params) == 2
            assert observed_params[0]["filter"] == "dateModified>=2024-01-01T00:00:00Z"
            assert observed_params[1]["recordDataFilter"] == "none"
            assert observed_params[1]["size"] == "1"
            assert loader.get_study_sync_state("STUDY").sync_epoch == 1
