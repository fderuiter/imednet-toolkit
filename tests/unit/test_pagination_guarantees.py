"""Unit tests for pagination guarantees."""

import itertools
from contextlib import nullcontext

import httpx
import pytest
import respx

from imednet import ImednetSDK
from imednet.core.paginator import Paginator
from imednet.core.retry import RetryConfig
from imednet.errors import PaginationError


@respx.mock
def test_empty_result_set_stops_immediately() -> None:
    """Test that empty result set stops immediately."""
    respx.get("https://api.test/items").mock(
        return_value=httpx.Response(200, json={"data": [], "pagination": {"totalPages": 0}})
    )
    with httpx.Client(base_url="https://api.test") as client:
        paginator = Paginator(client, "/items")
        assert list(paginator) == []
        assert paginator.cursor is None


@respx.mock
def test_single_page_iteration() -> None:
    """Test that single page iteration."""
    respx.get("https://api.test/items").mock(
        return_value=httpx.Response(200, json={"data": [1, 2], "pagination": {"totalPages": 1}})
    )
    with httpx.Client(base_url="https://api.test") as client:
        paginator = Paginator(client, "/items", page_size=50)
        assert paginator.page_size == 50
        assert paginator.cursor is None
        assert list(paginator) == [1, 2]
        assert paginator.cursor is None


@respx.mock
def test_last_page_partial_results() -> None:
    """Test that last page partial results."""
    calls: list[int] = []

    def responder(request: httpx.Request) -> httpx.Response:
        """Helper function to responder."""
        page = int(request.url.params["page"])
        calls.append(page)
        if page == 0:
            return httpx.Response(200, json={"data": [1, 2], "pagination": {"totalPages": 2}})
        return httpx.Response(200, json={"data": [3], "pagination": {"totalPages": 2}})

    respx.get("https://api.test/items").mock(side_effect=responder)
    with httpx.Client(base_url="https://api.test") as client:
        paginator = Paginator(client, "/items", page_size=2)
        assert list(paginator) == [1, 2, 3]
        assert calls == [0, 1]


@respx.mock
def test_missing_cursor_raises_typed_error() -> None:
    """Test that missing cursor raises typed error."""
    respx.get("https://api.test/items").mock(
        return_value=httpx.Response(200, json={"data": [1, 2], "pagination": {}})
    )
    with httpx.Client(base_url="https://api.test") as client:
        paginator = Paginator(client, "/items", page_size=2)
        with pytest.raises(PaginationError, match="missing required 'totalPages'"):
            list(paginator)


@respx.mock
def test_malformed_cursor_raises_typed_error() -> None:
    """Test that malformed cursor raises typed error."""
    respx.get("https://api.test/items").mock(
        return_value=httpx.Response(
            200, json={"data": [1], "pagination": {"totalPages": "not-an-integer"}}
        )
    )
    with httpx.Client(base_url="https://api.test") as client:
        paginator = Paginator(client, "/items")
        with pytest.raises(PaginationError, match="must be an integer"):
            list(paginator)


@respx.mock
def test_large_result_set_iteration_is_lazy_and_bounded() -> None:
    """Test that large result set iteration is lazy and bounded."""
    calls: list[int] = []
    total_pages = 100_000

    def responder(request: httpx.Request) -> httpx.Response:
        """Helper function to responder."""
        page = int(request.url.params["page"])
        calls.append(page)
        return httpx.Response(
            200,
            json={"data": [page], "pagination": {"totalPages": total_pages}},
        )

    respx.get("https://api.test/items").mock(side_effect=responder)
    with httpx.Client(base_url="https://api.test") as client:
        paginator = Paginator(client, "/items", page_size=1)
        first_three = list(itertools.islice(paginator, 3))
        assert first_three == [0, 1, 2]
        assert calls == [0, 1, 2]


@respx.mock
def test_iteration_can_be_interrupted_and_resumed() -> None:
    """Test that iteration can be interrupted and resumed."""
    calls: list[int] = []

    def responder(request: httpx.Request) -> httpx.Response:
        """Helper function to responder."""
        page = int(request.url.params["page"])
        calls.append(page)
        if page == 0:
            return httpx.Response(200, json={"data": [1, 2], "pagination": {"totalPages": 2}})
        return httpx.Response(200, json={"data": [3], "pagination": {"totalPages": 2}})

    respx.get("https://api.test/items").mock(side_effect=responder)
    with httpx.Client(base_url="https://api.test") as client:
        paginator = Paginator(client, "/items", page_size=2)
        iterator = iter(paginator)
        assert next(iterator) == 1
        assert list(iterator) == [2, 3]
        assert calls == [0, 1]


@pytest.mark.parametrize(
    (
        "final_keys",
        "final_pagination",
        "timeout_once",
        "expected_requests",
        "expected_keys",
        "expect_error",
    ),
    [
        pytest.param(
            ["C", "D"],
            {"totalPages": 2},
            True,
            [0, 1, 1],
            ["A", "B", "C", "D"],
            False,
            id="read-timeout-retries-the-same-page",
        ),
        pytest.param(
            ["C", "D"],
            {},
            False,
            [0, 1],
            ["A", "B"],
            True,
            id="full-page-without-cursor-raises",
        ),
        pytest.param(
            ["C"],
            {},
            False,
            [0, 1],
            ["A", "B", "C"],
            False,
            id="short-page-without-cursor-exhausts",
        ),
        pytest.param(
            [],
            {"totalPages": 0},
            False,
            [0],
            [],
            False,
            id="empty-result-exhausts",
        ),
    ],
)
def test_study_pagination_with_transient_timeout_and_missing_cursor(
    respx_mock: respx.MockRouter,
    final_keys: list[str],
    final_pagination: dict[str, int],
    timeout_once: bool,
    expected_requests: list[int],
    expected_keys: list[str],
    expect_error: bool,
) -> None:
    """Verify page requests and the rows visible to a streaming SDK caller."""
    requests: list[int] = []
    empty_result = final_pagination.get("totalPages") == 0

    def responder(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        requests.append(page)
        if page == 1 and timeout_once and requests.count(page) == 1:
            raise httpx.ReadTimeout("synthetic read timeout", request=request)

        if page == 0 and not empty_result:
            keys, pagination = ["A", "B"], {"totalPages": 2}
        else:
            keys, pagination = final_keys, final_pagination

        return httpx.Response(
            200,
            json={
                "metadata": {"status": "OK"},
                "pagination": {"totalElements": 0 if empty_result else 4, **pagination},
                "data": [{"studyKey": key, "studyName": key} for key in keys],
            },
        )

    base_url = "https://api.test"
    respx_mock.get(f"{base_url}/api/v1/edc/studies").mock(side_effect=responder)
    with ImednetSDK(
        base_url=base_url,
        api_key="A",
        security_key="B",
        simulation_mode=False,
        retry_config=RetryConfig(retries=1, backoff_factor=0.01),
    ) as sdk:
        keys: list[str] = []
        studies = sdk.studies.list(size=2)
        outcome = (
            pytest.raises(PaginationError, match="missing required 'totalPages'")
            if expect_error
            else nullcontext()
        )
        with outcome:
            keys.extend(study.study_key for study in studies)

    assert requests == expected_requests
    assert keys == expected_keys
