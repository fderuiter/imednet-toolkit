"""Unit tests for list get."""

import pytest

from imednet.endpoints import (
    codings,
    forms,
    intervals,
    queries,
    record_revisions,
    records,
    sites,
    studies,
    subjects,
    users,
    variables,
    visits,
)
from imednet.errors.validation import ConfigurationError
from imednet.models.codings import Coding
from imednet.models.forms import Form
from imednet.models.intervals import Interval
from imednet.models.queries import Query
from imednet.models.record_revisions import RecordRevision
from imednet.models.records import Record
from imednet.models.sites import Site
from imednet.models.studies import Study
from imednet.models.subjects import Subject
from imednet.models.users import User
from imednet.models.variables import Variable
from imednet.models.visits import Visit

CASES = [
    (forms.FormsEndpoint, forms, Form, 1),
    (intervals.IntervalsEndpoint, intervals, Interval, 1),
    (record_revisions.RecordRevisionsEndpoint, record_revisions, RecordRevision, 1),
    (records.RecordsEndpoint, records, Record, 1),
    (sites.SitesEndpoint, sites, Site, 1),
    (studies.StudiesEndpoint, studies, Study, "S1"),
    (subjects.SubjectsEndpoint, subjects, Subject, 100),
    (variables.VariablesEndpoint, variables, Variable, 1),
]

ASYNC_CASES = [
    (forms.AsyncFormsEndpoint, forms, Form, 1),
    (intervals.AsyncIntervalsEndpoint, intervals, Interval, 1),
    (record_revisions.AsyncRecordRevisionsEndpoint, record_revisions, RecordRevision, 1),
    (records.AsyncRecordsEndpoint, records, Record, 1),
    (sites.AsyncSitesEndpoint, sites, Site, 1),
    (studies.AsyncStudiesEndpoint, studies, Study, "S1"),
    (subjects.AsyncSubjectsEndpoint, subjects, Subject, 100),
    (variables.AsyncVariablesEndpoint, variables, Variable, 1),
]

LIST_ONLY_CASES = [
    (codings.CodingsEndpoint, codings, Coding, {"codingId": "C1"}),
    (queries.QueriesEndpoint, queries, Query, {"annotationId": 1}),
    (users.UsersEndpoint, users, User, {"userId": 1}),
    (visits.VisitsEndpoint, visits, Visit, {"visitId": 1}),
]

ASYNC_LIST_ONLY_CASES = [
    (codings.AsyncCodingsEndpoint, codings, Coding, {"codingId": "C1"}),
    (queries.AsyncQueriesEndpoint, queries, Query, {"annotationId": 1}),
    (users.AsyncUsersEndpoint, users, User, {"userId": 1}),
    (visits.AsyncVisitsEndpoint, visits, Visit, {"visitId": 1}),
]

ALL_COLLECTION_SYNC = [
    (studies.StudiesEndpoint, studies, False, "studyName"),
    (sites.SitesEndpoint, sites, True, "siteName"),
    (forms.FormsEndpoint, forms, True, "formKey"),
    (intervals.IntervalsEndpoint, intervals, True, None),
    (variables.VariablesEndpoint, variables, True, "variableName"),
    (subjects.SubjectsEndpoint, subjects, True, "subjectKey"),
    (records.RecordsEndpoint, records, True, "formKey"),
    (record_revisions.RecordRevisionsEndpoint, record_revisions, True, "formKey"),
    (visits.VisitsEndpoint, visits, True, "subjectKey"),
    (codings.CodingsEndpoint, codings, True, "variable"),
    (queries.QueriesEndpoint, queries, True, "variable"),
    (users.UsersEndpoint, users, True, None),
]


@pytest.mark.parametrize(("cls", "module", "model", "item_id"), CASES)
def test_list_and_get(dummy_client, paginator_factory, cls, module, model, item_id):
    """Test that list and get."""
    ep = cls(dummy_client)
    capture = paginator_factory(module, [{cls._id_param: item_id}])

    list_kwargs = {"study_key": "S1"} if getattr(ep, "requires_study_key", True) else {}
    result = list(ep.list(**list_kwargs))

    expected_path = "/api/v1/edc/studies"
    if getattr(ep, "requires_study_key", True):
        expected_path += f"/S1/{cls.PATH}"
    elif cls.PATH:
        expected_path += f"/{cls.PATH}"
    assert capture["path"] == expected_path
    assert isinstance(result[0], model)

    get_args = ("S1", item_id) if getattr(ep, "requires_study_key", True) else (None, item_id)
    got = ep.get(*get_args)
    assert isinstance(got, model)


@pytest.mark.asyncio
@pytest.mark.parametrize(("cls", "module", "model", "item_id"), ASYNC_CASES)
async def test_async_list_and_get(
    dummy_client,
    async_paginator_factory,
    cls,
    module,
    model,
    item_id,
):
    """Test that async list and get asynchronously."""
    ep = cls(dummy_client)
    capture = async_paginator_factory(module, [{cls._id_param: item_id}])

    list_kwargs = {"study_key": "S1"} if getattr(ep, "requires_study_key", True) else {}
    result = [item async for item in ep.list(**list_kwargs)]

    expected_path = "/api/v1/edc/studies"
    if getattr(ep, "requires_study_key", True):
        expected_path += f"/S1/{cls.PATH}"
    elif cls.PATH:
        expected_path += f"/{cls.PATH}"
    assert capture["path"] == expected_path
    assert isinstance(result[0], model)

    get_args = ("S1", item_id) if getattr(ep, "requires_study_key", True) else (None, item_id)
    got = await ep.get(*get_args)
    assert isinstance(got, model)


@pytest.mark.parametrize(("cls", "module", "model", "payload"), LIST_ONLY_CASES)
def test_list_only_endpoints(dummy_client, paginator_factory, cls, module, model, payload):
    """Test list-only endpoints list items and do not expose get."""
    ep = cls(dummy_client)
    assert not hasattr(ep, "get")
    capture = paginator_factory(module, [payload])
    result = list(ep.list(study_key="S1"))
    assert capture["path"] == f"/api/v1/edc/studies/S1/{cls.PATH}"
    assert isinstance(result[0], model)


@pytest.mark.asyncio
@pytest.mark.parametrize(("cls", "module", "model", "payload"), ASYNC_LIST_ONLY_CASES)
async def test_async_list_only_endpoints(
    dummy_client, async_paginator_factory, cls, module, model, payload
):
    """Test async list-only endpoints list items and do not expose get."""
    ep = cls(dummy_client)
    assert not hasattr(ep, "get")
    capture = async_paginator_factory(module, [payload])
    result = [item async for item in ep.list(study_key="S1")]
    assert capture["path"] == f"/api/v1/edc/studies/S1/{cls.PATH}"
    assert isinstance(result[0], model)


@pytest.mark.parametrize(("cls", "module", "needs_study", "valid_attr"), ALL_COLLECTION_SYNC)
def test_all_12_endpoints_extract_top_level_query_params_and_enforce_allowlists(
    dummy_client, paginator_factory, cls, module, needs_study, valid_attr
):
    """Test all 12 collection endpoints extract page/size/sort/filter and enforce allowlists."""
    ep = cls(dummy_client)
    assert isinstance(ep.SORT_ATTRIBUTES, frozenset)
    assert len(ep.SORT_ATTRIBUTES) > 0
    capture = paginator_factory(module, [{}])
    base_kwargs = {"study_key": "S1"} if needs_study else {}

    if valid_attr is None:
        valid_sort = "intervalName" if "intervalName" in ep.SORT_ATTRIBUTES else "lastName"
        list(ep.list(**base_kwargs, page=2, size=25, sort=f"{valid_sort},asc"))
        assert capture["params"]["page"] == 2
        assert capture["params"]["size"] == 25
        assert capture["params"]["sort"] == f"{valid_sort},asc"
        with pytest.raises(ConfigurationError, match="filter"):
            list(ep.list(**base_kwargs, filter="login==admin"))
    else:
        list(
            ep.list(
                **base_kwargs,
                page=1,
                size=50,
                sort=f"{valid_attr},asc",
                filter=f"{valid_attr}==val",
            )
        )
        assert capture["params"]["page"] == 1
        assert capture["params"]["size"] == 50
        assert capture["params"]["sort"] == f"{valid_attr},asc"
        assert capture["params"]["filter"] == f"{valid_attr}==val"

        with pytest.raises(ConfigurationError, match="undocumentedAttr"):
            list(ep.list(**base_kwargs, filter="undocumentedAttr==val"))

        if needs_study:
            with pytest.raises(ConfigurationError, match="studyKey"):
                list(ep.list(**base_kwargs, studyKey="S1"))
            with pytest.raises(ConfigurationError, match="studyKey"):
                list(ep.list(**base_kwargs, filter="studyKey==S1"))

    with pytest.raises((ConfigurationError, ValueError)):
        list(ep.list(**base_kwargs, filter="recordId"))
    with pytest.raises(ConfigurationError):
        list(ep.list(**base_kwargs, sort="nonExistentField,sideways"))
    with pytest.raises(ConfigurationError):
        list(ep.list(**base_kwargs, sort="nonExistentField,asc"))
    with pytest.raises(ConfigurationError, match="undocumented_attr"):
        list(ep.list(**base_kwargs, undocumented_attr="val"))


ALL_COLLECTION_ASYNC = [
    (studies.AsyncStudiesEndpoint, studies, False, "studyName"),
    (sites.AsyncSitesEndpoint, sites, True, "siteName"),
    (forms.AsyncFormsEndpoint, forms, True, "formKey"),
    (intervals.AsyncIntervalsEndpoint, intervals, True, None),
    (variables.AsyncVariablesEndpoint, variables, True, "variableName"),
    (subjects.AsyncSubjectsEndpoint, subjects, True, "subjectKey"),
    (records.AsyncRecordsEndpoint, records, True, "formKey"),
    (record_revisions.AsyncRecordRevisionsEndpoint, record_revisions, True, "formKey"),
    (visits.AsyncVisitsEndpoint, visits, True, "subjectKey"),
    (codings.AsyncCodingsEndpoint, codings, True, "variable"),
    (queries.AsyncQueriesEndpoint, queries, True, "variable"),
    (users.AsyncUsersEndpoint, users, True, None),
]


class _CountingSyncRequester:
    """Minimal sync requester recording HTTP GET calls and returning multi-page metadata."""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def get(self, path: str, params: dict[str, object] | None = None) -> object:
        self.calls.append({"path": path, "params": dict(params or {})})
        payload = {"data": [{}], "pagination": {"totalPages": 5}}
        return type("Resp", (), {"json": lambda _self: payload})()


class _CountingAsyncRequester:
    """Minimal async requester recording HTTP GET calls and returning multi-page metadata."""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def get(self, path: str, params: dict[str, object] | None = None) -> object:
        self.calls.append({"path": path, "params": dict(params or {})})
        payload = {"data": [{}], "pagination": {"totalPages": 5}}
        return type("Resp", (), {"json": lambda _self: payload})()


@pytest.mark.parametrize(("cls", "_module", "needs_study", "valid_attr"), ALL_COLLECTION_SYNC)
def test_all_12_sync_endpoints_single_page_and_limit_http_execution(
    cls, _module, needs_study, valid_attr
):
    """Test sync collection endpoints bound explicit page to 1 call and advance pages up to limit."""
    base_kwargs = {"study_key": "S1"} if needs_study else {}

    page_client = _CountingSyncRequester()
    ep = cls(page_client)
    sort_prop = (
        valid_attr
        if valid_attr is not None
        else ("intervalName" if "intervalName" in ep.SORT_ATTRIBUTES else "lastName")
    )
    items = list(ep.list(**base_kwargs, page=1, size=25, sort=f"{sort_prop},desc"))
    assert len(items) == 1
    assert len(page_client.calls) == 1
    sent_params = page_client.calls[0]["params"]
    assert isinstance(sent_params, dict)
    assert sent_params["page"] == 1
    assert sent_params["size"] == 25
    assert sent_params["sort"] == f"{sort_prop},desc"
    assert "filter" not in sent_params

    limit_client = _CountingSyncRequester()
    ep_limit = cls(limit_client)
    limit_items = list(ep_limit.list(**base_kwargs, limit=2))
    assert len(limit_items) == 2
    assert len(limit_client.calls) == 2
    limit_params = limit_client.calls[0]["params"]
    assert isinstance(limit_params, dict)
    assert limit_params["page"] == 0
    assert limit_params["size"] == 2
    assert "limit" not in limit_params
    assert "filter" not in limit_params
    assert limit_client.calls[1]["params"]["page"] == 1  # type: ignore[index]


@pytest.mark.asyncio
@pytest.mark.parametrize(("cls", "_module", "needs_study", "valid_attr"), ALL_COLLECTION_ASYNC)
async def test_all_12_async_endpoints_single_page_and_limit_http_execution(
    cls, _module, needs_study, valid_attr
):
    """Test async collection endpoints bound explicit page to 1 call and advance pages up to limit."""
    base_kwargs = {"study_key": "S1"} if needs_study else {}

    page_client = _CountingAsyncRequester()
    ep = cls(page_client)
    assert isinstance(ep.SORT_ATTRIBUTES, frozenset)
    assert len(ep.SORT_ATTRIBUTES) > 0
    sort_prop = (
        valid_attr
        if valid_attr is not None
        else ("intervalName" if "intervalName" in ep.SORT_ATTRIBUTES else "lastName")
    )
    items = [
        item async for item in ep.list(**base_kwargs, page=1, size=25, sort=f"{sort_prop},desc")
    ]
    assert len(items) == 1
    assert len(page_client.calls) == 1
    sent_params = page_client.calls[0]["params"]
    assert isinstance(sent_params, dict)
    assert sent_params["page"] == 1
    assert sent_params["size"] == 25
    assert sent_params["sort"] == f"{sort_prop},desc"
    assert "filter" not in sent_params

    with pytest.raises((ConfigurationError, ValueError)):
        _ = [item async for item in ep.list(**base_kwargs, filter="recordId")]
    with pytest.raises(ConfigurationError):
        _ = [item async for item in ep.list(**base_kwargs, sort="nonExistentField,sideways")]
    assert len(page_client.calls) == 1

    limit_client = _CountingAsyncRequester()
    ep_limit = cls(limit_client)
    limit_items = [item async for item in ep_limit.list(**base_kwargs, limit=2)]
    assert len(limit_items) == 2
    assert len(limit_client.calls) == 2
    limit_params = limit_client.calls[0]["params"]
    assert isinstance(limit_params, dict)
    assert limit_params["page"] == 0
    assert limit_params["size"] == 2
    assert "limit" not in limit_params
    assert "filter" not in limit_params
    assert limit_client.calls[1]["params"]["page"] == 1  # type: ignore[index]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sync_cls", "async_cls", "needs_study", "attr"),
    [
        (s[0], a[0], s[2], s[3])
        for s, a in zip(ALL_COLLECTION_SYNC, ALL_COLLECTION_ASYNC, strict=True)
        if s[3] is not None
    ],
)
async def test_all_filterable_endpoints_or_lists_sync_async_and_dataframe(
    sync_cls, async_cls, needs_study, attr
):
    """Test multi-value OR filters across sync, async, and to_dataframe workflows."""
    base_kwargs = {"study_key": "S1"} if needs_study else {}
    expected_filter = f"{attr}==A,{attr}==B"

    sync_client = _CountingSyncRequester()
    sync_ep = sync_cls(sync_client)
    list(sync_ep.list(**base_kwargs, **{attr: ["A", "B"]}))
    assert len(sync_client.calls) == 5
    assert sync_client.calls[0]["params"]["filter"] == expected_filter  # type: ignore[index]

    df_sync = sync_ep.to_dataframe(**base_kwargs, **{attr: ["A", "B"]})
    assert len(df_sync) == 5
    assert len(sync_client.calls) == 10
    assert sync_client.calls[5]["params"]["filter"] == expected_filter  # type: ignore[index]

    async_client = _CountingAsyncRequester()
    async_ep = async_cls(async_client)
    _ = [item async for item in async_ep.list(**base_kwargs, **{attr: ["A", "B"]})]
    assert len(async_client.calls) == 5
    assert async_client.calls[0]["params"]["filter"] == expected_filter  # type: ignore[index]

    df_async = await async_ep.to_dataframe(**base_kwargs, **{attr: ["A", "B"]})
    assert len(df_async) == 5
    assert len(async_client.calls) == 10
    assert async_client.calls[5]["params"]["filter"] == expected_filter  # type: ignore[index]


@pytest.mark.parametrize(
    ("cls", "module", "attr"),
    [
        (subjects.SubjectsEndpoint, subjects, "subjectKey"),
        (records.RecordsEndpoint, records, "subjectKey"),
        (record_revisions.RecordRevisionsEndpoint, record_revisions, "subjectKey"),
        (queries.QueriesEndpoint, queries, "subjectKey"),
        (visits.VisitsEndpoint, visits, "subjectKey"),
    ],
)
def test_study_subresource_or_list_filters_omit_study_key(
    dummy_client, paginator_factory, cls, module, attr
):
    """Test OR-list filters on sub-resource endpoints succeed and omit studyKey from filter."""
    ep = cls(dummy_client)
    capture = paginator_factory(module, [{}])
    list(ep.list(study_key="S1", **{attr: ["SUB1", "SUB2"]}))
    assert capture["params"] == {"filter": f"{attr}==SUB1,{attr}==SUB2"}


INTEGER_GET_KEY_HINTS = [
    (forms.FormsEndpoint, forms.AsyncFormsEndpoint, "formId", "formKey"),
    (intervals.IntervalsEndpoint, intervals.AsyncIntervalsEndpoint, "intervalId", "intervalName"),
    (records.RecordsEndpoint, records.AsyncRecordsEndpoint, "recordId", "recordOid"),
    (
        record_revisions.RecordRevisionsEndpoint,
        record_revisions.AsyncRecordRevisionsEndpoint,
        "recordRevisionId",
        "recordOid",
    ),
    (sites.SitesEndpoint, sites.AsyncSitesEndpoint, "siteId", "siteName"),
    (subjects.SubjectsEndpoint, subjects.AsyncSubjectsEndpoint, "subjectId", "subjectKey"),
    (variables.VariablesEndpoint, variables.AsyncVariablesEndpoint, "variableId", "variableName"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sync_cls", "async_cls", "id_param", "hint_key"),
    INTEGER_GET_KEY_HINTS,
)
@pytest.mark.parametrize("invalid_id", ["F_DM", True, False, -1, 1.5])
async def test_all_7_integer_id_get_endpoints_reject_invalid_ids_with_key_hint(
    dummy_client, sync_cls, async_cls, id_param, hint_key, invalid_id
):
    """All 7 integer-ID get() endpoints reject bools, negatives, floats, and strings with hint."""
    sync_ep = sync_cls(dummy_client)
    with pytest.raises(ValueError) as sync_exc:
        sync_ep.get("S1", invalid_id)
    msg = str(sync_exc.value)
    assert id_param in msg
    assert f"list(study_key, {hint_key}=...)" in msg

    async_ep = async_cls(dummy_client)
    with pytest.raises(ValueError) as async_exc:
        await async_ep.get("S1", invalid_id)
    async_msg = str(async_exc.value)
    assert id_param in async_msg
    assert f"list(study_key, {hint_key}=...)" in async_msg


def test_sdk_query_compilation_acceptance_criteria() -> None:
    """Verify AC 3, 4, 5 and recordData.<Variable> sort compilation without network round-trips."""
    from datetime import UTC, date, datetime

    import httpx

    from imednet import ImednetSDK
    from imednet.simulation import SimulationState, create_simulation_transport

    seen_urls: list[httpx.URL] = []
    base_transport = create_simulation_transport(SimulationState())
    orig_handle = base_transport.handle_request

    def _spy(request: httpx.Request) -> httpx.Response:
        seen_urls.append(request.url)
        return orig_handle(request)

    base_transport.handle_request = _spy  # type: ignore[method-assign]
    sdk = ImednetSDK(transport=base_transport, simulation_mode=True)

    # AC 3: record_data_filter="none" sends recordDataFilter=none, while filter="none"/"" omits filter
    seen_urls.clear()
    _ = list(sdk.records.list("STUDY", record_data_filter="none", filter="none"))
    assert len(seen_urls) == 1
    assert seen_urls[0].params.get("recordDataFilter") == "none"
    assert "filter" not in seen_urls[0].params

    seen_urls.clear()
    _ = list(sdk.records.list("STUDY", filter="   "))
    assert len(seen_urls) == 1
    assert "filter" not in seen_urls[0].params

    # AC 4: date_created / last_updated emit UTC timestamps, and filter="dateCreated>2018" raises ValueError
    seen_urls.clear()
    _ = list(
        sdk.records.list(
            "STUDY",
            date_created=date(2026, 1, 10),
            last_updated=("<=", date(2026, 1, 15)),
            sort="subject_key,asc;record_data.V_AGE,desc",
        )
    )
    assert len(seen_urls) == 1
    assert (
        seen_urls[0].params.get("filter")
        == "dateCreated==2026-01-10T00:00:00Z;lastUpdated<=2026-01-15T23:59:59Z"
    )
    assert seen_urls[0].params.get_list("sort") == ["subjectKey,asc", "recordData.V_AGE,desc"]

    seen_urls.clear()
    with pytest.raises(ValueError, match="Partial-year"):
        list(sdk.records.list("STUDY", filter="dateCreated>2018"))
    assert seen_urls == []

    # AC 5: Visit start_date midnight datetime emits YYYY-MM-DD, and non-midnight raises ValueError
    seen_urls.clear()
    _ = list(sdk.visits.list("STUDY", start_date=datetime(2026, 1, 10, 0, 0, tzinfo=UTC)))
    assert len(seen_urls) == 1
    assert seen_urls[0].params.get("filter") == "startDate==2026-01-10"

    seen_urls.clear()
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        list(sdk.visits.list("STUDY", start_date=datetime(2026, 1, 10, 8, 15, tzinfo=UTC)))
    assert seen_urls == []


@pytest.mark.asyncio
async def test_variables_and_queries_exclude_sdk_only_sort_attributes(dummy_client) -> None:
    """VariablesEndpoint and QueriesEndpoint exclude SDK-only fields from SORT_ATTRIBUTES."""
    from imednet.cli.utils.args import resolve_endpoint_sort_metadata

    assert "required" not in variables.VariablesEndpoint.SORT_ATTRIBUTES
    assert "required" not in variables.AsyncVariablesEndpoint.SORT_ATTRIBUTES
    assert "status" not in queries.QueriesEndpoint.SORT_ATTRIBUTES
    assert "status" not in queries.AsyncQueriesEndpoint.SORT_ATTRIBUTES

    # Models preserve SDK-only fields for deserialization and client-side workflows
    var = Variable.model_validate({"variableId": 1, "required": True})
    assert var.required is True

    sync_vars = variables.VariablesEndpoint(dummy_client)
    async_vars = variables.AsyncVariablesEndpoint(dummy_client)
    with pytest.raises(ConfigurationError, match="required"):
        list(sync_vars.list(study_key="S1", sort="required,asc"))
    with pytest.raises(ConfigurationError, match="required"):
        _ = [item async for item in async_vars.list(study_key="S1", sort="required,asc")]

    sync_queries = queries.QueriesEndpoint(dummy_client)
    async_queries = queries.AsyncQueriesEndpoint(dummy_client)
    with pytest.raises(ConfigurationError, match="status"):
        list(sync_queries.list(study_key="S1", sort="status,asc"))
    with pytest.raises(ConfigurationError, match="status"):
        _ = [item async for item in async_queries.list(study_key="S1", sort="status,asc")]

    # CLI sort metadata resolution reflects declarative SDK-only exclusions
    var_sort_attrs, _ = resolve_endpoint_sort_metadata(Variable)
    query_sort_attrs, _ = resolve_endpoint_sort_metadata(Query)
    assert var_sort_attrs is not None and "required" not in var_sort_attrs
    assert query_sort_attrs is not None and "status" not in query_sort_attrs


NON_RECORD_ENDPOINTS = [
    (cls, needs_study)
    for cls, _mod, needs_study, _attr in (*ALL_COLLECTION_SYNC, *ALL_COLLECTION_ASYNC)
    if cls not in (records.RecordsEndpoint, records.AsyncRecordsEndpoint)
]


@pytest.mark.parametrize(("endpoint_cls", "needs_study"), NON_RECORD_ENDPOINTS)
@pytest.mark.parametrize(
    "bad_extra",
    [
        {"recordDataFilter": "age>10"},
        {"record_data_filter": "age>10"},
        {"unsupportedQueryParam": "value"},
    ],
)
def test_non_record_endpoints_reject_unsupported_extra_params(
    dummy_client, endpoint_cls, needs_study, bad_extra
) -> None:
    """All non-record sync and async list endpoints reject recordDataFilter and unknown extra_params."""
    ep = endpoint_cls(dummy_client)
    study_key = "S1" if needs_study else None
    with pytest.raises(ConfigurationError):
        ep._resolve_params(study_key, extra_params=bad_extra, filters={})


@pytest.mark.parametrize(
    "endpoint_cls",
    [records.RecordsEndpoint, records.AsyncRecordsEndpoint],
)
def test_records_endpoints_accept_record_data_filter_and_reject_conflicts(
    dummy_client, endpoint_cls
) -> None:
    """RecordsEndpoint and AsyncRecordsEndpoint accept recordDataFilter/record_data_filter and reject conflicts."""
    ep = endpoint_cls(dummy_client)

    assert "recordDataFilter" in ep.SUPPORTED_QUERY_PARAMS

    state_camel = ep._resolve_params(
        "S1",
        extra_params={"recordDataFilter": "age>10"},
        filters={},
    )
    assert state_camel.params == {"recordDataFilter": "age>10"}

    state_snake = ep._resolve_params(
        "S1",
        extra_params={"record_data_filter": "age>10"},
        filters={},
    )
    assert state_snake.params == {"recordDataFilter": "age>10"}

    state_matching = ep._resolve_params(
        "S1",
        extra_params={"recordDataFilter": "age>10", "record_data_filter": "age>10"},
        filters={},
    )
    assert state_matching.params == {"recordDataFilter": "age>10"}

    with pytest.raises(ConfigurationError, match="Conflicting values"):
        ep._resolve_params(
            "S1",
            extra_params={"recordDataFilter": "age>10", "record_data_filter": "age>20"},
            filters={},
        )

    with pytest.raises(ConfigurationError, match="Conflicting values"):
        ep._resolve_params(
            "S1",
            extra_params={"recordDataFilter": "age>10"},
            filters={"record_data_filter": "age>20"},
        )

    with pytest.raises(ConfigurationError, match="Conflicting values"):
        ep._resolve_params(
            "S1",
            extra_params=None,
            filters={"recordDataFilter": "age>10", "record_data_filter": "age>20"},
        )

    with pytest.raises(ConfigurationError, match="unsupportedParam"):
        ep._resolve_params(
            "S1",
            extra_params={"unsupportedParam": "1"},
            filters={},
        )
