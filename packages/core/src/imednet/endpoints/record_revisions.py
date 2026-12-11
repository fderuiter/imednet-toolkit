"""Endpoint for retrieving record revision history in a study."""

from __future__ import annotations

import builtins
from typing import Any

from imednet.constants import LARGE_PAGE_SIZE
from imednet.core.endpoint.dispatch import execute_list
from imednet.core.endpoint.edc_mixin import EdcAsyncListGetEndpoint, EdcSyncListGetEndpoint
from imednet.core.endpoint.operations.list import ListOperation
from imednet.models.record_revisions import RecordRevision
from imednet.utils.filters import matches_revision_date_bounds, split_revision_date_bounds
from imednet.utils.post_filter import PostFilterListOperation, extract_post_filter_slice
from imednet.utils.typing import FilterValue


class RecordRevisionsOperationDef:
    """Definition for Record Revision operations."""

    PATH = "recordRevisions"
    MODEL = RecordRevision
    PAGE_SIZE = LARGE_PAGE_SIZE
    _id_param = "recordRevisionId"
    _lookup_key_hint = "recordOid"
    FILTER_ATTRIBUTES = frozenset(
        {
            "recordRevisionId",
            "recordId",
            "recordOid",
            "recordRevision",
            "dataRevision",
            "recordStatus",
            "subjectId",
            "subjectOid",
            "subjectKey",
            "siteId",
            "formKey",
            "intervalId",
            "role",
            "user",
            "reasonForChange",
            "deleted",
            "dateCreated",
            "lastUpdated",
        }
    )

    def _build_revision_list_operation(
        self,
        study_key: str | None,
        raw_filters: dict[str, Any],
    ) -> ListOperation[RecordRevision]:
        """Build a standard or locally bounded revision list operation."""
        upstream_filters, local_bounds = split_revision_date_bounds(raw_filters)
        default_page_size: int = self.PAGE_SIZE
        if not local_bounds:
            state = self._prepare_list_request(study_key, None, upstream_filters)  # type: ignore[attr-defined]
            return ListOperation[RecordRevision](
                path=state.path,
                params=state.params,
                page_size=default_page_size,
                parse_func=self._resolve_parse_func(),  # type: ignore[attr-defined]
                always_empty=state.always_empty,
            )

        slice_plan = extract_post_filter_slice(
            upstream_filters,
            default_page_size=default_page_size,
        )
        state = self._prepare_list_request(study_key, None, upstream_filters)  # type: ignore[attr-defined]
        effective_page_size = (
            slice_plan.upstream_page_size
            if slice_plan.upstream_page_size is not None
            else default_page_size
        )
        bounds = tuple(local_bounds)
        return PostFilterListOperation[RecordRevision](
            path=state.path,
            params=state.params,
            page_size=effective_page_size,
            parse_func=self._resolve_parse_func(),  # type: ignore[attr-defined]
            predicate=lambda item: matches_revision_date_bounds(item, bounds),
            slice_plan=slice_plan,
            always_empty=state.always_empty,
        )

    @execute_list  # type: ignore[arg-type]
    def list(
        self,
        study_key: str | None = None,
        **filters: FilterValue,
    ) -> ListOperation[RecordRevision]:
        """List record revisions matching filters, splitting secondary date bounds locally."""
        return self._build_revision_list_operation(study_key, dict(filters))

    def _list_sync(self, *a: Any, **k: Any) -> builtins.list[RecordRevision]:
        study_key = k.pop("study_key", None)
        op = self._build_revision_list_operation(study_key, k)
        return builtins.list(
            op.execute_sync(
                self._require_sync_client(),  # type: ignore[attr-defined]
                self.PAGINATOR_CLS,  # type: ignore[attr-defined]
            )
        )

    async def _list_async(self, *a: Any, **k: Any) -> builtins.list[RecordRevision]:
        study_key = k.pop("study_key", None)
        op = self._build_revision_list_operation(study_key, k)
        return [
            item
            async for item in op.execute_async(
                self._require_async_client(),  # type: ignore[attr-defined]
                self.ASYNC_PAGINATOR_CLS,  # type: ignore[attr-defined]
            )
        ]


class RecordRevisionsEndpoint(RecordRevisionsOperationDef, EdcSyncListGetEndpoint[RecordRevision]):  # type: ignore[misc]
    """Synchronous endpoint for managing Record Revisions."""


class AsyncRecordRevisionsEndpoint(  # type: ignore[misc]
    RecordRevisionsOperationDef, EdcAsyncListGetEndpoint[RecordRevision]
):
    """Asynchronous endpoint for managing Record Revisions."""
