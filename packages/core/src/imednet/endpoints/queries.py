"""Endpoint for managing queries (dialogue/questions) in a study."""

from __future__ import annotations

import builtins
from typing import Any

from imednet.core.endpoint.dispatch import execute_list
from imednet.core.endpoint.edc_mixin import EdcAsyncListEndpoint, EdcSyncListEndpoint
from imednet.core.endpoint.operations.list import ListOperation
from imednet.models.queries import Query
from imednet.utils.filters import (
    QUERY_STATUS_ATTRIBUTES,
    is_always_empty_query_status_predicates,
    matches_query_status_bounds,
    split_query_status_filters,
)
from imednet.utils.post_filter import PostFilterListOperation, extract_post_filter_slice
from imednet.utils.typing import FilterValue


class QueriesOperationDef:
    """Definition for Query operations."""

    PATH = "queries"
    MODEL = Query
    PAGE_SIZE = 500
    LOCAL_FILTER_ATTRIBUTES = QUERY_STATUS_ATTRIBUTES
    FILTER_ATTRIBUTES = frozenset(
        {
            "annotationId",
            "subjectId",
            "subjectOid",
            "annotationType",
            "type",
            "description",
            "recordId",
            "variable",
            "subjectKey",
            "dateCreated",
            "dateModified",
            "lastUpdated",
        }
    )

    def _build_query_list_operation(
        self,
        study_key: str | None,
        raw_filters: dict[str, Any],
    ) -> ListOperation[Query]:
        """Build a standard or locally status-filtered query list operation."""
        upstream_filters, local_predicates = split_query_status_filters(raw_filters)
        if not local_predicates:
            state = self._prepare_list_request(study_key, None, upstream_filters)  # type: ignore[attr-defined]
            return ListOperation[Query](
                path=state.path,
                params=state.params,
                page_size=self.PAGE_SIZE,
                parse_func=self._resolve_parse_func(),  # type: ignore[attr-defined]
                always_empty=state.always_empty,
            )

        slice_plan = extract_post_filter_slice(
            upstream_filters,
            default_page_size=self.PAGE_SIZE,
        )
        state = self._prepare_list_request(study_key, None, upstream_filters)  # type: ignore[attr-defined]
        effective_page_size = (
            slice_plan.upstream_page_size
            if slice_plan.upstream_page_size is not None
            else self.PAGE_SIZE
        )
        predicates = tuple(local_predicates)
        always_empty = state.always_empty or is_always_empty_query_status_predicates(predicates)
        return PostFilterListOperation[Query](
            path=state.path,
            params=state.params,
            page_size=effective_page_size,
            parse_func=self._resolve_parse_func(),  # type: ignore[attr-defined]
            predicate=lambda item: matches_query_status_bounds(item, predicates),
            slice_plan=slice_plan,
            always_empty=always_empty,
        )

    @execute_list  # type: ignore[arg-type]
    def list(
        self,
        study_key: str | None = None,
        **filters: FilterValue,
    ) -> ListOperation[Query]:
        """List queries matching upstream filters while evaluating status locally."""
        return self._build_query_list_operation(study_key, dict(filters))

    def _list_sync(self, *a: Any, **k: Any) -> builtins.list[Query]:
        study_key = k.pop("study_key", None)
        op = self._build_query_list_operation(study_key, k)
        return builtins.list(
            op.execute_sync(
                self._require_sync_client(),  # type: ignore[attr-defined]
                self.PAGINATOR_CLS,  # type: ignore[attr-defined]
            )
        )

    async def _list_async(self, *a: Any, **k: Any) -> builtins.list[Query]:
        study_key = k.pop("study_key", None)
        op = self._build_query_list_operation(study_key, k)
        return [
            item
            async for item in op.execute_async(
                self._require_async_client(),  # type: ignore[attr-defined]
                self.ASYNC_PAGINATOR_CLS,  # type: ignore[attr-defined]
            )
        ]


class QueriesEndpoint(QueriesOperationDef, EdcSyncListEndpoint[Query]):  # type: ignore[misc]
    """Synchronous endpoint for managing Queries."""


class AsyncQueriesEndpoint(QueriesOperationDef, EdcAsyncListEndpoint[Query]):  # type: ignore[misc]
    """Asynchronous endpoint for managing Queries."""
