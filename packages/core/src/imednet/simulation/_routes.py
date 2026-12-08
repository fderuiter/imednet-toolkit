"""Contract-driven route and parameter table for offline simulation transport."""

from __future__ import annotations

import functools
import importlib.resources
import os
from dataclasses import dataclass

from imednet.endpoints.registry import ENDPOINT_REGISTRY
from imednet.models.contract import ContractBuilder, OperationDefinition
from imednet.models.engine import _iter_local_postman_candidates, get_contract

MAX_SIMULATION_PAGE_SIZE = 500


@dataclass(frozen=True, slots=True)
class RouteContract:
    """Normalized REST route contract derived from Postman operations and ENDPOINT_REGISTRY."""

    method: str
    path_segments: tuple[str, ...]
    resource: str
    allowed_query_params: frozenset[str]
    filter_attributes: frozenset[str] = frozenset()
    sort_attributes: frozenset[str] = frozenset()
    allow_record_data_sort: bool = False
    is_synthetic: bool = False


def _load_postman_operations() -> list[OperationDefinition]:
    """Load Postman operations from the unified contract, falling back to bundled Postman JSON."""
    contract = get_contract()
    if contract.operations:
        return list(contract.operations)

    builder = ContractBuilder()
    postman_path = os.environ.get("IMEDNET_POSTMAN_PATH")
    if postman_path and os.path.exists(postman_path):
        builder.ingest_postman(postman_path)
    else:
        try:
            resource = importlib.resources.files("imednet.resources").joinpath(
                "imednet.postman_collection.json"
            )
        except Exception:
            resource = importlib.resources.files("imednet").joinpath(
                "resources", "imednet.postman_collection.json"
            )
        if resource.is_file():
            with importlib.resources.as_file(resource) as bundled_path:
                builder.ingest_postman(str(bundled_path))
        else:
            for candidate in _iter_local_postman_candidates(__file__):
                if os.path.exists(candidate):
                    builder.ingest_postman(candidate)
                    break
    return list(builder.contract.operations)


def _endpoint_path_index() -> dict[str, str]:
    """Map endpoint wire resource segment to ENDPOINT_REGISTRY key."""
    index: dict[str, str] = {}
    for reg_name in ENDPOINT_REGISTRY:
        ep_cls = ENDPOINT_REGISTRY[reg_name]
        raw_path = getattr(ep_cls, "PATH", "")
        wire_resource = "studies" if raw_path == "" else str(raw_path)
        index[wire_resource] = reg_name
    return index


def _resolve_route_resource(path_segments: tuple[str, ...]) -> str:
    """Resolve canonical resource name for a normalized Postman path template."""
    if path_segments == ("studies",):
        return "studies"
    if len(path_segments) >= 3 and path_segments[0] == "studies":
        return path_segments[2]
    return path_segments[-1] if path_segments else ""


@functools.lru_cache(maxsize=1)
def build_simulation_route_table() -> tuple[RouteContract, ...]:
    """Build immutable simulation route table from ContractBuilder and ENDPOINT_REGISTRY."""
    operations = _load_postman_operations()
    ep_index = _endpoint_path_index()
    routes: list[RouteContract] = []
    seen: set[tuple[str, tuple[str, ...]]] = set()

    for op in operations:
        key = (op.method.upper(), op.path_segments)
        if key in seen:
            continue
        seen.add(key)

        resource = _resolve_route_resource(op.path_segments)
        reg_name = ep_index.get(resource)
        filter_attrs: frozenset[str] = frozenset()
        sort_attrs: frozenset[str] = frozenset()
        allow_record_data_sort = False
        if reg_name is not None:
            ep_cls = ENDPOINT_REGISTRY[reg_name]
            raw_filter = getattr(ep_cls, "FILTER_ATTRIBUTES", None)
            if raw_filter is not None:
                filter_attrs = frozenset(raw_filter)
            raw_sort = getattr(ep_cls, "SORT_ATTRIBUTES", None)
            if raw_sort is not None:
                sort_attrs = frozenset(raw_sort)
            allow_record_data_sort = bool(getattr(ep_cls, "ALLOW_RECORD_DATA_SORT", False))

        routes.append(
            RouteContract(
                method=op.method.upper(),
                path_segments=op.path_segments,
                resource=resource,
                allowed_query_params=frozenset(op.query_params),
                filter_attributes=filter_attrs,
                sort_attributes=sort_attrs,
                allow_record_data_sort=allow_record_data_sort,
            )
        )

    # Synthetic route retained so JobsEndpoint._fetch_result_url resolves simulation resultUrl.
    routes.append(
        RouteContract(
            method="GET",
            path_segments=("studies", "{studyKey}", "jobs", "{batchId}", "results"),
            resource="job_results",
            allowed_query_params=frozenset(),
            is_synthetic=True,
        )
    )
    return tuple(routes)


def match_route(method: str, segments: list[str]) -> tuple[RouteContract, dict[str, str]] | None:
    """Match an HTTP method and normalized path segments against the simulation route table."""
    upper_method = method.upper()
    for route in build_simulation_route_table():
        if route.method != upper_method or len(route.path_segments) != len(segments):
            continue
        path_params: dict[str, str] = {}
        matched = True
        for template_seg, actual_seg in zip(route.path_segments, segments, strict=True):
            if template_seg.startswith("{") and template_seg.endswith("}"):
                param_name = template_seg[1:-1]
                if not actual_seg:
                    matched = False
                    break
                path_params[param_name] = actual_seg
            elif template_seg != actual_seg:
                matched = False
                break
        if matched:
            return route, path_params
    return None
