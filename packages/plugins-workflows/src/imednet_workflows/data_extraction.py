"""Provides workflows for extracting specific datasets from iMednet studies."""

import asyncio
import inspect
from collections.abc import Callable, Collection, Iterable, Iterator
from typing import TYPE_CHECKING, Any

from imednet.spi.cdisc import OdmAuditRecord, map_revisions_to_audit_records
from imednet.spi.constants import LARGE_PAGE_SIZE
from imednet.spi.models import Record, RecordRevision
from imednet.spi.sink_base import is_record_deleted
from imednet.spi.utils import (
    AsyncPostFilterSliceIterator,
    PostFilterSliceIterator,
    PostFilterSlicePlan,
    SyncToAsyncFacadeAdapter,
    call_async_facade_method,
    collect_post_filtered_async,
    extract_post_filter_slice,
    filter_supported_fallback_kwargs,
    is_async_facade,
    matches_revision_date_bound,
    matches_revision_date_bounds,
    parse_revision_timestamp_utc,
    resolve_endpoint_list_callable,
    resolve_enrichment_pipeline,
    run_sync_over_async,
    sdk_governance_context,
    split_revision_date_bounds,
)

from ._filter_bounds import plan_record_criteria_pushdown
from ._workflow_helpers import ensure_sync_workflow_mode

if TYPE_CHECKING:
    from imednet.spi.facade import AsyncImednetFacade, ImednetFacade

_parse_date_created_utc = parse_revision_timestamp_utc
_matches_local_date_bound = matches_revision_date_bound


def _prepare_record_criteria_filters(
    record_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None,
    record_data_filter: str | None,
    other_filters: dict[str, Any],
) -> tuple[dict[str, Any], str | None]:
    """Merge record filter kwargs and deduplicate ``record_data_filter`` / ``recordDataFilter``."""
    final_record_filter_dict: dict[str, Any] = dict(record_filter) if record_filter else {}
    final_record_filter_dict.update(other_filters)
    popped_snake = final_record_filter_dict.pop("record_data_filter", None)
    popped_camel = final_record_filter_dict.pop("recordDataFilter", None)
    effective_rdf = (
        record_data_filter
        if record_data_filter is not None
        else (popped_snake if popped_snake is not None else popped_camel)
    )
    return final_record_filter_dict, effective_rdf


_DEFAULT_RECORD_PAGE_SIZE = LARGE_PAGE_SIZE


def _prepare_criteria_slice_plan(
    record_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None,
    record_data_filter: str | None,
    other_filters: dict[str, Any],
    *,
    include_deleted: bool,
    has_subject_filter: bool,
    has_visit_filter: bool,
) -> tuple[dict[str, Any], str | None, bool, PostFilterSlicePlan]:
    """Merge filters and compute the post-filter slice plan for criteria queries."""
    final_record_filter_dict, effective_rdf = _prepare_record_criteria_filters(
        record_filter,
        record_data_filter,
        other_filters,
    )
    has_local_checks = (not include_deleted) or has_subject_filter or has_visit_filter
    if has_local_checks:
        slice_plan = extract_post_filter_slice(
            final_record_filter_dict,
            default_page_size=_DEFAULT_RECORD_PAGE_SIZE,
        )
        if slice_plan.upstream_page_size is not None:
            final_record_filter_dict["size"] = slice_plan.upstream_page_size
    else:
        slice_plan = PostFilterSlicePlan()
    return final_record_filter_dict, effective_rdf, has_local_checks, slice_plan


def _collect_matching_subject_keys(
    subjects: Iterable[Any],
    on_progress: Callable[[str], None] | None,
) -> set[str]:
    """Extract subject keys from queried subjects and emit progress callbacks."""
    matching_subject_keys = {s.subject_key for s in subjects if s.subject_key is not None}
    if on_progress:
        on_progress(f"Retrieved {len(matching_subject_keys)} matching subjects.")
    if not matching_subject_keys and on_progress:
        on_progress("No subjects matched criteria; returning 0 records.")
    return matching_subject_keys


def _collect_matching_visit_ids(
    visits: Iterable[Any],
    matching_subject_keys: set[str] | None,
    on_progress: Callable[[str], None] | None,
) -> set[int]:
    """Filter visits by matched subjects, extract visit IDs, and emit progress callbacks."""
    filtered_visits = (
        [v for v in visits if v.subject_key in matching_subject_keys]
        if matching_subject_keys is not None
        else list(visits)
    )
    matching_visit_ids = {v.visit_id for v in filtered_visits if v.visit_id is not None}
    if on_progress:
        on_progress(f"Retrieved {len(matching_visit_ids)} matching visits.")
    if not matching_visit_ids and on_progress:
        on_progress("No visits matched criteria; returning 0 records.")
    return matching_visit_ids


def _build_records_query_kwargs(
    final_record_filter_dict: dict[str, Any],
    effective_rdf: str | None,
    *,
    matching_subject_keys: set[str] | None,
    matching_visit_ids: set[int] | None,
    study_key: str,
    on_progress: Callable[[str], None] | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Plan upstream pushdown filters, emit query progress, and build list kwargs."""
    upstream_record_filters = plan_record_criteria_pushdown(
        final_record_filter_dict,
        matching_subject_keys=matching_subject_keys,
        matching_visit_ids=matching_visit_ids,
    )
    if on_progress:
        on_progress(f"Querying records for study '{study_key}'...")
    list_kwargs = dict(upstream_record_filters)
    if effective_rdf is not None:
        list_kwargs["record_data_filter"] = effective_rdf
    return upstream_record_filters, list_kwargs


def _notify_record_filter_progress(
    matching_subject_keys: set[str] | None,
    matching_visit_ids: set[int] | None,
    on_progress: Callable[[str], None] | None,
) -> None:
    """Emit local subject-key and visit-ID filtering progress notifications."""
    if on_progress is None:
        return
    if matching_subject_keys:
        on_progress("Filtering records by matched subject keys...")
    if matching_visit_ids:
        on_progress("Filtering records by matched visit IDs...")


def _build_record_criteria_predicate(
    *,
    include_deleted: bool,
    matching_subject_keys: set[str] | None,
    matching_visit_ids: set[int] | None,
    has_local_checks: bool,
) -> Callable[[Record], bool]:
    """Build the local record predicate for post-filter criteria streaming."""
    if not has_local_checks:
        return lambda _: True

    def _matches_record(rec: Record) -> bool:
        if not include_deleted and is_record_deleted(rec):
            return False
        if matching_subject_keys is not None and rec.subject_key not in matching_subject_keys:
            return False
        return not (matching_visit_ids is not None and rec.visit_id not in matching_visit_ids)

    return _matches_record


def _build_completion_notifier(
    on_progress: Callable[[str], None] | None,
) -> Callable[[int], None] | None:
    """Build an ``on_complete`` callback reporting matched record counts."""
    if on_progress is None:
        return None

    def _notify_complete(count: int) -> None:
        on_progress(f"Extraction complete: found {count} matching records.")

    return _notify_complete


class AsyncDataExtractionWorkflow:
    """Canonical asynchronous workflow for multi-endpoint clinical data extraction."""

    supports_async = True

    def __init__(self, sdk: "AsyncImednetFacade") -> None:
        """Initialize the asynchronous data extraction workflow."""
        self._sdk = sdk

    async def _resolve_criteria_matches(
        self,
        study_key: str,
        subject_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None,
        visit_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None,
        on_progress: Callable[[str], None] | None,
    ) -> tuple[bool, set[str] | None, set[int] | None]:
        """Resolve subject and visit filters asynchronously, short-circuiting on empty matches."""
        matching_subject_keys: set[str] | None = None
        matching_visit_ids: set[int] | None = None

        if subject_filter and visit_filter and not isinstance(self._sdk, SyncToAsyncFacadeAdapter):
            if on_progress:
                on_progress("Querying subjects matching filter criteria...")
                on_progress("Querying visits matching filter criteria...")
            subjects, visits_raw = await asyncio.gather(
                call_async_facade_method(self._sdk, "get_subjects", study_key, **subject_filter),
                call_async_facade_method(self._sdk, "get_visits", study_key, **visit_filter),
            )
            matching_subject_keys = _collect_matching_subject_keys(subjects, on_progress)
            if not matching_subject_keys:
                return False, matching_subject_keys, None
            matching_visit_ids = _collect_matching_visit_ids(
                visits_raw,
                matching_subject_keys,
                on_progress,
            )
            if not matching_visit_ids:
                return False, matching_subject_keys, matching_visit_ids
            return True, matching_subject_keys, matching_visit_ids

        if subject_filter:
            if on_progress:
                on_progress("Querying subjects matching filter criteria...")
            subjects = await call_async_facade_method(
                self._sdk, "get_subjects", study_key, **subject_filter
            )
            matching_subject_keys = _collect_matching_subject_keys(subjects, on_progress)
            if not matching_subject_keys:
                return False, matching_subject_keys, None

        if visit_filter:
            if on_progress:
                on_progress("Querying visits matching filter criteria...")
            visits = await call_async_facade_method(
                self._sdk, "get_visits", study_key, **visit_filter
            )
            matching_visit_ids = _collect_matching_visit_ids(
                visits,
                matching_subject_keys,
                on_progress,
            )
            if not matching_visit_ids:
                return False, matching_subject_keys, matching_visit_ids

        return True, matching_subject_keys, matching_visit_ids

    async def iter_records_by_criteria(
        self,
        study_key: str,
        record_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None = None,
        subject_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None = None,
        visit_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None = None,
        on_progress: Callable[[str], None] | None = None,
        *,
        include_deleted: bool = False,
        record_data_filter: str | None = None,
        **other_filters: Any,
    ) -> AsyncPostFilterSliceIterator[Record]:
        """Lazily yield records asynchronously matching combined subject, visit, and record filters."""
        final_record_filter_dict, effective_rdf, has_local_checks, slice_plan = (
            _prepare_criteria_slice_plan(
                record_filter,
                record_data_filter,
                other_filters,
                include_deleted=include_deleted,
                has_subject_filter=bool(subject_filter),
                has_visit_filter=bool(visit_filter),
            )
        )

        matched, matching_subject_keys, matching_visit_ids = await self._resolve_criteria_matches(
            study_key,
            subject_filter,
            visit_filter,
            on_progress,
        )
        if not matched:
            return AsyncPostFilterSliceIterator(
                (),
                lambda _: True,
                take=0,
                explicit_page=slice_plan.page,
            )

        upstream_record_filters, list_kwargs = _build_records_query_kwargs(
            final_record_filter_dict,
            effective_rdf,
            matching_subject_keys=matching_subject_keys,
            matching_visit_ids=matching_visit_ids,
            study_key=study_key,
            on_progress=on_progress,
        )

        records_list_fn = resolve_endpoint_list_callable(self._sdk, "records", "get_records")
        if records_list_fn is not None:
            raw_source: Any = records_list_fn(study_key=study_key, **list_kwargs)
            if inspect.isawaitable(raw_source):
                raw_source = await raw_source
        else:
            fallback_kwargs = filter_supported_fallback_kwargs(
                getattr(self._sdk, "get_records", None),
                upstream_record_filters,
            )
            raw_source = await call_async_facade_method(
                self._sdk,
                "get_records",
                study_key=study_key,
                record_data_filter=effective_rdf,
                **fallback_kwargs,
            )

        _notify_record_filter_progress(matching_subject_keys, matching_visit_ids, on_progress)
        predicate = _build_record_criteria_predicate(
            include_deleted=include_deleted,
            matching_subject_keys=matching_subject_keys,
            matching_visit_ids=matching_visit_ids,
            has_local_checks=has_local_checks,
        )
        return AsyncPostFilterSliceIterator(
            raw_source,
            predicate,
            skip=slice_plan.skip,
            take=slice_plan.take,
            explicit_page=slice_plan.page,
            on_complete=_build_completion_notifier(on_progress),
        )

    async def extract_records_by_criteria(
        self,
        study_key: str,
        record_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None = None,
        subject_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None = None,
        visit_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None = None,
        on_progress: Callable[[str], None] | None = None,
        *,
        include_deleted: bool = False,
        record_data_filter: str | None = None,
        **other_filters: Any,
    ) -> list[Record]:
        """Asynchronously extract records matching combined subject, visit, and record filters."""
        stream = await self.iter_records_by_criteria(
            study_key,
            record_filter=record_filter,
            subject_filter=subject_filter,
            visit_filter=visit_filter,
            on_progress=on_progress,
            include_deleted=include_deleted,
            record_data_filter=record_data_filter,
            **other_filters,
        )
        try:
            return [record async for record in stream]
        finally:
            await stream.aclose()

    async def extract_audit_trail(
        self,
        study_key: str,
        start_date: str | None = None,
        end_date: str | None = None,
        user_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None = None,
        **filters: Any,
    ) -> list[RecordRevision]:
        """Asynchronously extract the audit trail (record revisions) based on filters."""
        final_filter_dict: dict[str, Any] = dict(user_filter) if user_filter else {}
        final_filter_dict.update(filters)

        upstream_filters, local_date_bounds = split_revision_date_bounds(
            final_filter_dict,
            start_date=start_date,
            end_date=end_date,
        )

        rev_predicate: Callable[[RecordRevision], bool] | None = None
        if local_date_bounds:
            slice_plan = extract_post_filter_slice(
                upstream_filters,
                default_page_size=_DEFAULT_RECORD_PAGE_SIZE,
            )
            if slice_plan.upstream_page_size is not None:
                upstream_filters["size"] = slice_plan.upstream_page_size
            bounds = tuple(local_date_bounds)
            rev_predicate = lambda rev: matches_revision_date_bounds(rev, bounds)  # noqa: E731
        else:
            slice_plan = PostFilterSlicePlan()

        revisions_list_fn = resolve_endpoint_list_callable(
            self._sdk,
            "record_revisions",
            "get_record_revisions",
        )
        if revisions_list_fn is not None:
            raw_revisions: Any = revisions_list_fn(study_key=study_key, **upstream_filters)
        else:
            fallback_kwargs = filter_supported_fallback_kwargs(
                getattr(self._sdk, "get_record_revisions", None),
                upstream_filters,
            )
            raw_revisions = await call_async_facade_method(
                self._sdk,
                "get_record_revisions",
                study_key,
                **fallback_kwargs,
            )

        return await collect_post_filtered_async(
            raw_revisions,
            rev_predicate,
            slice_plan=slice_plan,
        )

    async def extract_odm_audit_records(
        self,
        study_key: str,
        start_date: str | None = None,
        end_date: str | None = None,
        user_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None = None,
        *,
        default_location_oid: str | None = None,
        mask_phi: bool = True,
        phi_keys: Collection[str] | None = None,
        **filters: Any,
    ) -> list[OdmAuditRecord]:
        """Asynchronously extract study RecordRevision audit history mapped to ODM 1.3.2 ``<AuditRecord>`` models."""
        revisions = await self.extract_audit_trail(
            study_key=study_key,
            start_date=start_date,
            end_date=end_date,
            user_filter=user_filter,
            **filters,
        )
        with sdk_governance_context(self._sdk):
            resolved_phi: set[str] = set(phi_keys) if phi_keys is not None else set()
            if mask_phi:
                pipeline = resolve_enrichment_pipeline(study_key)
                if pipeline is not None and getattr(pipeline, "phi_keys", None):
                    resolved_phi.update(pipeline.phi_keys)
            _by_rec, all_ordered = map_revisions_to_audit_records(
                revisions,
                default_location_oid=default_location_oid,
                mask_phi=mask_phi,
                custom_phi_keys=resolved_phi or None,
            )
            return all_ordered


class DataExtractionWorkflow:
    """Provides methods for complex data extraction tasks involving multiple iMednet endpoints.

    Args:
        sdk: An instance of the synchronous ImednetSDK.
    """

    def __init__(self, sdk: "ImednetFacade") -> None:
        """Initialize the data extraction workflow.

        Args:
            sdk: An instance of the synchronous iMednet SDK facade.
        """
        self._sdk = sdk
        self._async_core = AsyncDataExtractionWorkflow(SyncToAsyncFacadeAdapter(sdk))

    def extract_records_by_criteria(
        self,
        study_key: str,
        record_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None = None,
        subject_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None = None,
        visit_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None = None,
        on_progress: Callable[[str], None] | None = None,
        *,
        include_deleted: bool = False,
        record_data_filter: str | None = None,
        **other_filters: Any,
    ) -> list[Record]:
        """Extracts records based on criteria spanning subjects, visits, and records."""
        ensure_sync_workflow_mode(
            is_async_facade(self._sdk),
            "DataExtractionWorkflow",
            "extract_records_by_criteria",
            "extract_records_by_criteria",
        )
        stream = self.iter_records_by_criteria(
            study_key,
            record_filter=record_filter,
            subject_filter=subject_filter,
            visit_filter=visit_filter,
            on_progress=on_progress,
            include_deleted=include_deleted,
            record_data_filter=record_data_filter,
            **other_filters,
        )
        try:
            return list(stream)
        finally:
            close_fn = getattr(stream, "close", None)
            if callable(close_fn):
                close_fn()

    def _resolve_criteria_matches(
        self,
        study_key: str,
        subject_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None,
        visit_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None,
        on_progress: Callable[[str], None] | None,
    ) -> tuple[bool, set[str] | None, set[int] | None]:
        """Resolve subject and visit filters synchronously, short-circuiting on empty matches."""
        matching_subject_keys: set[str] | None = None
        if subject_filter:
            if on_progress:
                on_progress("Querying subjects matching filter criteria...")
            subjects = self._sdk.get_subjects(study_key, **subject_filter)
            matching_subject_keys = _collect_matching_subject_keys(subjects, on_progress)
            if not matching_subject_keys:
                return False, matching_subject_keys, None

        matching_visit_ids: set[int] | None = None
        if visit_filter:
            if on_progress:
                on_progress("Querying visits matching filter criteria...")
            visits = self._sdk.get_visits(study_key, **visit_filter)
            matching_visit_ids = _collect_matching_visit_ids(
                visits,
                matching_subject_keys,
                on_progress,
            )
            if not matching_visit_ids:
                return False, matching_subject_keys, matching_visit_ids

        return True, matching_subject_keys, matching_visit_ids

    def iter_records_by_criteria(
        self,
        study_key: str,
        record_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None = None,
        subject_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None = None,
        visit_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None = None,
        on_progress: Callable[[str], None] | None = None,
        *,
        include_deleted: bool = False,
        record_data_filter: str | None = None,
        **other_filters: Any,
    ) -> Iterator[Record]:
        """Lazily yield records matching combined subject, visit, and record filters."""
        ensure_sync_workflow_mode(
            is_async_facade(self._sdk),
            "DataExtractionWorkflow",
            "iter_records_by_criteria",
            "iter_records_by_criteria",
        )

        final_record_filter_dict, effective_rdf, has_local_checks, slice_plan = (
            _prepare_criteria_slice_plan(
                record_filter,
                record_data_filter,
                other_filters,
                include_deleted=include_deleted,
                has_subject_filter=bool(subject_filter),
                has_visit_filter=bool(visit_filter),
            )
        )

        matched, matching_subject_keys, matching_visit_ids = self._resolve_criteria_matches(
            study_key,
            subject_filter,
            visit_filter,
            on_progress,
        )
        if not matched:
            return PostFilterSliceIterator(
                (),
                lambda _: True,
                take=0,
                explicit_page=slice_plan.page,
            )

        upstream_record_filters, list_kwargs = _build_records_query_kwargs(
            final_record_filter_dict,
            effective_rdf,
            matching_subject_keys=matching_subject_keys,
            matching_visit_ids=matching_visit_ids,
            study_key=study_key,
            on_progress=on_progress,
        )

        records_list_fn = resolve_endpoint_list_callable(self._sdk, "records", "get_records")
        if records_list_fn is not None:
            raw_source: Iterable[Record] = records_list_fn(study_key=study_key, **list_kwargs)
        else:
            fallback_kwargs = filter_supported_fallback_kwargs(
                getattr(self._sdk, "get_records", None),
                upstream_record_filters,
            )
            raw_source = self._sdk.get_records(
                study_key=study_key,
                record_data_filter=effective_rdf,
                **fallback_kwargs,
            )

        _notify_record_filter_progress(matching_subject_keys, matching_visit_ids, on_progress)
        predicate = _build_record_criteria_predicate(
            include_deleted=include_deleted,
            matching_subject_keys=matching_subject_keys,
            matching_visit_ids=matching_visit_ids,
            has_local_checks=has_local_checks,
        )
        return PostFilterSliceIterator(
            raw_source,
            predicate,
            skip=slice_plan.skip,
            take=slice_plan.take,
            explicit_page=slice_plan.page,
            on_complete=_build_completion_notifier(on_progress),
        )

    def extract_audit_trail(
        self,
        study_key: str,
        start_date: str | None = None,
        end_date: str | None = None,
        user_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None = None,
        **filters: Any,
    ) -> list[RecordRevision]:
        """Extracts the audit trail (record revisions) based on specified filters."""
        ensure_sync_workflow_mode(
            is_async_facade(self._sdk),
            "DataExtractionWorkflow",
            "extract_audit_trail",
            "extract_audit_trail",
        )
        return run_sync_over_async(
            lambda: self._async_core.extract_audit_trail(
                study_key,
                start_date=start_date,
                end_date=end_date,
                user_filter=user_filter,
                **filters,
            )
        )

    def extract_odm_audit_records(
        self,
        study_key: str,
        start_date: str | None = None,
        end_date: str | None = None,
        user_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None = None,
        *,
        default_location_oid: str | None = None,
        mask_phi: bool = True,
        phi_keys: Collection[str] | None = None,
        **filters: Any,
    ) -> list[OdmAuditRecord]:
        """Extract study RecordRevision audit history mapped to ODM 1.3.2 ``<AuditRecord>`` models."""
        ensure_sync_workflow_mode(
            is_async_facade(self._sdk),
            "DataExtractionWorkflow",
            "extract_odm_audit_records",
            "extract_odm_audit_records",
        )
        if "extract_audit_trail" in vars(self):
            revisions = self.extract_audit_trail(
                study_key=study_key,
                start_date=start_date,
                end_date=end_date,
                user_filter=user_filter,
                **filters,
            )
            with sdk_governance_context(self._sdk):
                resolved_phi: set[str] = set(phi_keys) if phi_keys is not None else set()
                if mask_phi:
                    pipeline = resolve_enrichment_pipeline(study_key)
                    if pipeline is not None and getattr(pipeline, "phi_keys", None):
                        resolved_phi.update(pipeline.phi_keys)
                _by_rec, all_ordered = map_revisions_to_audit_records(
                    revisions,
                    default_location_oid=default_location_oid,
                    mask_phi=mask_phi,
                    custom_phi_keys=resolved_phi or None,
                )
                return all_ordered
        with sdk_governance_context(self._sdk):
            return run_sync_over_async(
                lambda: self._async_core.extract_odm_audit_records(
                    study_key,
                    start_date=start_date,
                    end_date=end_date,
                    user_filter=user_filter,
                    default_location_oid=default_location_oid,
                    mask_phi=mask_phi,
                    phi_keys=phi_keys,
                    **filters,
                )
            )


# Integration:
# - Accessed via the main SDK instance
#       (e.g., `sdk.workflows.data_extraction.extract_records_by_criteria(...)`).
# - Offers powerful data retrieval capabilities beyond single endpoint calls.
