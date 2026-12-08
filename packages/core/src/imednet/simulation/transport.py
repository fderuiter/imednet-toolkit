"""In-memory HTTP transport for offline simulation mode."""

from __future__ import annotations

import json
import re
import urllib.parse
from collections.abc import Collection, Mapping
from datetime import UTC, datetime
from typing import Any

import httpx
from pydantic import ValidationError

from imednet.models.records import BaseRecordRequest
from imednet.simulation._routes import MAX_SIMULATION_PAGE_SIZE, RouteContract, match_route
from imednet.simulation.state import SimulationState, get_default_simulation_state
from imednet.utils.record_filter_eval import compile_filter_group, try_utc_datetime

_SNAKE_CASE_RECORD_WIRE_KEY_RE = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)+$")
_STRICT_INT_RE = re.compile(r"^[+-]?\d+$")


class _QueryParamError(ValueError):
    """Internal error raised when a simulation query parameter violates API contracts."""

    def __init__(self, message: str, *, attribute: str = "filter", value: str = "") -> None:
        super().__init__(message)
        self.attribute = attribute
        self.value = value


def _has_valid_auth(request: httpx.Request) -> bool:
    """Return True when request carries API+security keys or a Bearer Authorization header."""
    api_key = request.headers.get("x-api-key", "").strip()
    security_key = request.headers.get("x-imn-security-key", "").strip()
    if api_key and security_key:
        return True
    auth_header = request.headers.get("authorization", "").strip()
    if auth_header:
        parts = auth_header.split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
            return True
    return False


def _parse_strict_int(raw: str, *, attribute: str) -> int:
    """Parse an integer query parameter strictly, raising _QueryParamError on invalid input."""
    stripped = raw.strip()
    if not _STRICT_INT_RE.fullmatch(stripped):
        raise _QueryParamError(
            f"Invalid integer value '{raw}' for parameter '{attribute}'.",
            attribute=attribute,
            value=raw,
        )
    return int(stripped)


def _parse_strict_bool(raw: str, *, attribute: str) -> bool:
    """Parse a boolean query parameter strictly ('true' or 'false')."""
    lowered = raw.strip().lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    raise _QueryParamError(
        f"Invalid boolean value '{raw}' for parameter '{attribute}'; expected 'true' or 'false'.",
        attribute=attribute,
        value=raw,
    )


def _parse_sort_specs(
    raw_sorts: list[str],
    *,
    allowed_sort_attributes: Collection[str] | None = None,
    allow_record_data_sort: bool = False,
) -> list[dict[str, str]]:
    """Parse repeated `sort` query values into `{'property': ..., 'direction': ...}` specs."""
    specs: list[dict[str, str]] = []
    for raw in raw_sorts:
        if not raw or not raw.strip():
            raise _QueryParamError("Sort parameter cannot be empty", attribute="sort", value=raw)
        part = raw.strip()
        if ";" in part:
            raise _QueryParamError(
                "Multiple sort clauses must be sent as repeated 'sort' query parameters",
                attribute="sort",
                value=raw,
            )
        pieces = part.split(",")
        if len(pieces) != 2:
            raise _QueryParamError(
                f"Invalid sort syntax '{raw}'. Expected '<property>,<asc|desc>'.",
                attribute="sort",
                value=raw,
            )
        prop_raw, dir_raw = pieces
        prop = prop_raw.strip()
        direction = dir_raw.strip().upper()
        if not prop or any(ch.isspace() for ch in prop):
            raise _QueryParamError(
                "Sort property cannot be empty or contain whitespace",
                attribute="sort",
                value=raw,
            )
        if direction not in ("ASC", "DESC"):
            raise _QueryParamError(
                f"Invalid sort direction '{dir_raw}'. Expected ASC or DESC.",
                attribute="sort",
                value=raw,
            )
        is_record_data_prop = (
            allow_record_data_sort
            and prop.startswith("recordData.")
            and len(prop) > len("recordData.")
        )
        if (
            allowed_sort_attributes is not None
            and prop not in allowed_sort_attributes
            and not is_record_data_prop
        ):
            raise _QueryParamError(
                f"Unsupported sort property '{prop}'.",
                attribute="sort",
                value=raw,
            )
        specs.append({"property": prop, "direction": direction})
    return specs


def _normalize_sort_value(val: Any) -> tuple[int, float, str]:
    """Produce a mutually comparable tuple for heterogeneous non-None values."""
    if isinstance(val, bool):
        return (0, float(int(val)), "")
    if isinstance(val, (int, float)):
        return (1, float(val), "")
    if isinstance(val, str):
        dt = try_utc_datetime(val)
        if dt is not None:
            return (2, dt.timestamp(), val)
        return (3, 0.0, val)
    return (4, 0.0, str(val))


def _apply_sort(
    items: list[dict[str, Any]], sort_specs: list[dict[str, str]]
) -> list[dict[str, Any]]:
    """Stably sort items across all sort specifications, placing missing/None values last."""
    result = list(items)
    for spec in reversed(sort_specs):
        prop = spec["property"]
        reverse = spec["direction"] == "DESC"
        present: list[tuple[tuple[int, float, str], int, dict[str, Any]]] = []
        missing: list[dict[str, Any]] = []
        for idx, item in enumerate(result):
            if prop.startswith("recordData."):
                var_name = prop[len("recordData.") :]
                record_data = item.get("recordData")
                if not isinstance(record_data, Mapping) or var_name not in record_data:
                    missing.append(item)
                    continue
                val = record_data.get(var_name)
                if val is None:
                    missing.append(item)
                else:
                    present.append((_normalize_sort_value(val), idx, item))
                continue
            val = item.get(prop)
            if prop not in item or val is None:
                missing.append(item)
            else:
                present.append((_normalize_sort_value(val), idx, item))

        present.sort(key=lambda entry: entry[0], reverse=reverse)
        result = [entry[2] for entry in present] + missing
    return result


class SimulationTransport(httpx.BaseTransport, httpx.AsyncBaseTransport):
    """In-memory HTTP transport implementing offline clinical REST simulation."""

    def __init__(self, state: SimulationState | None = None) -> None:
        """Initialize the transport with an in-memory state store."""
        self.state = state or get_default_simulation_state()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        """Handle synchronous HTTP request offline without network sockets."""
        request.read()
        return self._dispatch(request)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Handle asynchronous HTTP request offline without network sockets."""
        await request.aread()
        return self._dispatch(request)

    def _dispatch(self, request: httpx.Request) -> httpx.Response:
        """Dispatch HTTP request against the REST contract route table."""
        if not _has_valid_auth(request):
            return self._error_response(
                request,
                401,
                "UNAUTHORIZED",
                "Missing authentication credentials. Provide x-api-key and x-imn-security-key "
                "headers or an Authorization: Bearer token.",
            )

        method = request.method.upper()
        raw_path = request.url.path
        segments = [urllib.parse.unquote(s) for s in raw_path.strip("/").split("/") if s]

        # Strip optional /api/v1 and /edc prefixes
        if len(segments) >= 2 and segments[0].lower() == "api" and segments[1].lower() == "v1":
            segments = segments[2:]
        if len(segments) >= 1 and segments[0].lower() == "edc":
            segments = segments[1:]

        matched = match_route(method, segments)
        if matched is None:
            return self._not_found_response(request, f"Route {method} {raw_path} not found")

        route, path_params = matched
        params = dict(request.url.params)

        # Enforce per-route query parameter allowlist
        for param_key in request.url.params:
            if param_key not in route.allowed_query_params:
                return self._error_response(
                    request,
                    400,
                    "BAD_REQUEST",
                    f"Unsupported query parameter '{param_key}' for {route.method} "
                    f"/{'/'.join(route.path_segments)}.",
                    field={"attribute": param_key, "value": params.get(param_key, "")},
                )

        if route.resource == "records" and method == "POST":
            return self._handle_create_records(request, path_params["studyKey"])

        if route.resource == "job_results":
            study_key = path_params["studyKey"]
            batch_id = path_params["batchId"]
            job_results = self.state.get_job_results(study_key, batch_id)
            if job_results is None:
                return self._not_found_response(request, f"Job {batch_id} not found")
            return httpx.Response(200, json=job_results, request=request)

        if route.resource == "jobs":
            study_key = path_params["studyKey"]
            batch_id = path_params["batchId"]
            job_status = self.state.get_job(study_key, batch_id)
            if job_status is None:
                return self._not_found_response(request, f"Job {batch_id} not found")
            status_body = {k: v for k, v in job_status.items() if k != "results"}
            return httpx.Response(200, json=status_body, request=request)

        items = self._load_collection_items(route.resource, path_params.get("studyKey"))
        if route.resource == "users":
            try:
                include_inactive = (
                    _parse_strict_bool(params["includeInactive"], attribute="includeInactive")
                    if "includeInactive" in params
                    else False
                )
            except _QueryParamError as exc:
                return self._bad_request_response(request, exc)
            if not include_inactive:
                items = [u for u in items if u.get("userActiveInStudy", True) is not False]

        return self._filter_and_paginate(request, items, params, route=route)

    def _load_collection_items(self, resource: str, study_key: str | None) -> list[dict[str, Any]]:
        """Load in-memory fixture items for a backed collection resource."""
        if resource == "studies":
            return self.state.get_studies()
        if resource == "sites":
            return self.state.get_sites(study_key)
        if resource == "subjects":
            return self.state.get_subjects(study_key)
        if resource == "forms":
            return self.state.get_forms(study_key)
        if resource == "visits":
            return self.state.get_visits(study_key)
        if resource == "records":
            return self.state.get_records(study_key)
        if resource == "recordRevisions":
            return self.state.get_record_revisions(study_key)
        if resource == "codings":
            return self.state.get_codings(study_key)
        if resource == "queries":
            return self.state.get_queries(study_key)
        if resource == "intervals":
            return self.state.get_intervals(study_key)
        if resource == "variables":
            return self.state.get_variables(study_key)
        if resource == "users":
            return self.state.get_users(study_key)
        return []

    def _handle_create_records(self, request: httpx.Request, study_key: str) -> httpx.Response:
        """Validate Content-Type and BaseRecordRequest JSON array on POST /records."""
        content_type = request.headers.get("content-type", "")
        media_type = content_type.split(";", 1)[0].strip().lower()
        if media_type != "application/json":
            return self._error_response(
                request,
                400,
                "BAD_REQUEST",
                "POST /records requires Content-Type: application/json.",
                field={"attribute": "Content-Type", "value": content_type},
            )

        if not request.content:
            return self._error_response(
                request,
                400,
                "BAD_REQUEST",
                "POST /records request body must be a non-empty JSON array.",
            )

        try:
            parsed = json.loads(request.content)
        except (ValueError, UnicodeDecodeError) as exc:
            return self._error_response(
                request,
                400,
                "BAD_REQUEST",
                f"Malformed JSON payload in POST /records: {exc}",
            )

        if not isinstance(parsed, list) or len(parsed) == 0:
            return self._error_response(
                request,
                400,
                "BAD_REQUEST",
                "POST /records request body must be a non-empty JSON array of record objects.",
            )

        for idx, rec_item in enumerate(parsed):
            if not isinstance(rec_item, dict):
                return self._error_response(
                    request,
                    400,
                    "BAD_REQUEST",
                    f"POST /records item at index {idx} must be a JSON object.",
                    field={"attribute": f"[{idx}]", "value": str(rec_item)},
                )
            for raw_key, raw_val in rec_item.items():
                if isinstance(raw_key, str) and _SNAKE_CASE_RECORD_WIRE_KEY_RE.match(raw_key):
                    return self._error_response(
                        request,
                        400,
                        "BAD_REQUEST",
                        f"Invalid snake_case attribute '{raw_key}' in POST "
                        "records payload; expected camelCase.",
                        field={"attribute": raw_key, "value": str(raw_val)},
                    )
            try:
                BaseRecordRequest.model_validate(rec_item)
            except ValidationError as exc:
                return self._error_response(
                    request,
                    400,
                    "BAD_REQUEST",
                    f"Invalid POST /records item at index {idx}: {exc}",
                    field={"attribute": f"[{idx}]", "value": ""},
                )

        job_res = self.state.create_records(study_key, parsed)
        return httpx.Response(
            202,
            json=job_res,
            headers={"content-type": "application/json"},
            request=request,
        )

    def _error_response(
        self,
        request: httpx.Request,
        status_code: int,
        status_text: str,
        message: str,
        *,
        field: dict[str, str] | None = None,
    ) -> httpx.Response:
        """Build a contract-compliant HTTP error envelope."""
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        error_body: dict[str, Any] = {
            "code": str(status_code),
            "description": message,
            "message": message,
        }
        if field is not None:
            error_body["field"] = field
        payload = {
            "metadata": {
                "status": status_text,
                "method": request.method.upper(),
                "path": request.url.path,
                "timestamp": now_iso,
                "error": error_body,
            }
        }
        return httpx.Response(
            status_code,
            json=payload,
            headers={"content-type": "application/json"},
            request=request,
        )

    def _not_found_response(self, request: httpx.Request, message: str) -> httpx.Response:
        """Build a contract-compliant HTTP 404 Not Found error envelope."""
        return self._error_response(request, 404, "NOT_FOUND", message)

    def _bad_request_response(
        self, request: httpx.Request, exc: _QueryParamError
    ) -> httpx.Response:
        """Build a contract-compliant HTTP 400 error envelope."""
        return self._error_response(
            request,
            400,
            "BAD_REQUEST",
            str(exc),
            field={"attribute": exc.attribute, "value": exc.value},
        )

    def _filter_and_paginate(
        self,
        request: httpx.Request,
        items: list[dict[str, Any]],
        params: dict[str, str],
        *,
        route: RouteContract,
    ) -> httpx.Response:
        """Apply filter, recordDataFilter, sort, and strict pagination."""
        try:
            filter_str = params.get("filter")
            if filter_str:
                try:
                    filter_group = compile_filter_group(
                        filter_str,
                        allow_regex=False,
                        allowed_attributes=route.filter_attributes,
                        forbid_dotted_keys=True,
                    )
                except ValueError as exc:
                    raise _QueryParamError(str(exc), attribute="filter", value=filter_str) from exc
                if filter_group.clauses:
                    items = [item for item in items if filter_group.matches_mapping(item)]

            rec_filter_str = params.get("recordDataFilter")
            project_none_record_data = False
            if rec_filter_str is not None and rec_filter_str.strip():
                if rec_filter_str.strip().lower() == "none":
                    project_none_record_data = True
                else:
                    try:
                        rec_group = compile_filter_group(
                            rec_filter_str,
                            allow_regex=True,
                        )
                    except ValueError as exc:
                        raise _QueryParamError(
                            str(exc), attribute="recordDataFilter", value=rec_filter_str
                        ) from exc
                    if rec_group.clauses:
                        items = [
                            item
                            for item in items
                            if rec_group.matches_mapping(
                                item["recordData"]
                                if isinstance(item.get("recordData"), Mapping)
                                else {}
                            )
                        ]

            raw_sorts = list(request.url.params.get_list("sort"))
            if not raw_sorts and "sort" in params:
                raw_sorts = [params["sort"]]
            sort_specs = _parse_sort_specs(
                raw_sorts,
                allowed_sort_attributes=route.sort_attributes,
                allow_record_data_sort=(
                    route.allow_record_data_sort and not project_none_record_data
                ),
            )
            if sort_specs:
                items = _apply_sort(items, sort_specs)

            page = _parse_strict_int(params["page"], attribute="page") if "page" in params else 0
            if page < 0:
                raise _QueryParamError(
                    f"Parameter 'page' must be >= 0, got {page}.",
                    attribute="page",
                    value=params["page"],
                )

            size = _parse_strict_int(params["size"], attribute="size") if "size" in params else 25
            if size < 1 or size > MAX_SIMULATION_PAGE_SIZE:
                raise _QueryParamError(
                    f"Parameter 'size' must be between 1 and {MAX_SIMULATION_PAGE_SIZE}, got {size}.",
                    attribute="size",
                    value=params["size"],
                )

            if project_none_record_data:
                items = [
                    {**item, "recordData": None} if "recordData" in item else item for item in items
                ]
        except _QueryParamError as exc:
            return self._bad_request_response(request, exc)

        return self._paginate_response(request, items, page=page, size=size, sort_specs=sort_specs)

    def _paginate_response(
        self,
        request: httpx.Request,
        items: list[dict[str, Any]],
        *,
        page: int,
        size: int,
        sort_specs: list[dict[str, str]] | None = None,
    ) -> httpx.Response:
        """Format items into standard iMedNet ApiResponse JSON envelope."""
        total_elements = len(items)
        if total_elements == 0:
            total_pages = 0
            page_items: list[dict[str, Any]] = []
        else:
            total_pages = max(1, (total_elements + size - 1) // size)
            start_idx = page * size
            end_idx = start_idx + size
            page_items = items[start_idx:end_idx]

        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        payload = {
            "metadata": {
                "status": "OK",
                "method": request.method.upper(),
                "path": request.url.path,
                "timestamp": now_iso,
                "error": {},
            },
            "pagination": {
                "currentPage": page,
                "size": size,
                "totalPages": total_pages,
                "totalElements": total_elements,
                "sort": sort_specs or [],
            },
            "data": page_items,
        }
        return httpx.Response(
            200,
            json=payload,
            headers={"content-type": "application/json"},
            request=request,
        )


def create_simulation_transport(state: SimulationState | None = None) -> SimulationTransport:
    """Create a new SimulationTransport instance."""
    return SimulationTransport(state=state)
