"""Provides workflows for managing queries within iMednet studies."""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from importlib.metadata import entry_points
from pathlib import Path
from typing import TYPE_CHECKING, Any

from imednet.spi.cdisc import OdmAnnotation, map_queries_to_annotations
from imednet.spi.models import (
    Query,
    QueryStatus,
    TriageAnnotation,
    TriageItem,
    TriageStatus,
    derive_query_status,
)
from imednet.spi.utils import (
    PostFilterSlicePlan,
    SensitivityRegistry,
    SyncToAsyncFacadeAdapter,
    build_study_sensitivity_registry,
    call_async_facade_method,
    collect_post_filtered_async,
    extract_post_filter_slice,
    extract_sdk_base_url,
    filter_supported_fallback_kwargs,
    is_async_facade,
    matches_query_status_bounds,
    maybe_to_thread,
    normalize_iso_date,
    parse_iso_datetime,
    reset_base_url_context,
    resolve_endpoint_list_callable,
    resolve_enrichment_pipeline,
    resolve_sdk_base_url,
    resolve_study_configuration,
    run_sync_over_async,
    sanitize_diagnostic_text,
    sdk_governance_context,
    set_base_url_context,
    split_query_status_filters,
)

from ._filter_bounds import (
    _can_push_down_single_subject,
    matches_query_subject_keys,
    plan_site_subject_query_filters,
)
from ._workflow_helpers import ensure_sync_workflow_mode
from .triage_store import TriageStore

if TYPE_CHECKING:
    from imednet.spi.facade import AsyncImednetFacade, ImednetFacade, TriageStoreProtocol


class QueryStateCounts(dict[str, int]):
    """State counts dictionary supporting case-insensitive and enum key access."""

    def __getitem__(self, key: Any) -> int:
        """Retrieve state count supporting case-insensitive and enum keys."""
        if isinstance(key, str) and key not in self:
            for k, v in self.items():
                if k.lower() == key.lower():
                    return v
        if hasattr(key, "value") and key.value in self:
            return self[key.value]
        return super().__getitem__(key)

    def get(self, key: Any, default: Any = 0) -> Any:
        """Get state count with fallback default on missing keys."""
        try:
            return self[key]
        except KeyError:
            return default


class _QueryManagementBase:
    """Shared discrepancy lifecycle classification and triage mapping helpers."""

    @staticmethod
    def _resolve_query_status(query: Any) -> QueryStatus:
        """Resolve a query's lifecycle status from explicit attribute or comments."""
        return derive_query_status(query)

    @classmethod
    def _is_query_open(cls, query: Query, *, include_answered: bool = False) -> bool:
        """Determines if a query is open (or unresolved when include_answered is True)."""
        resolved = cls._resolve_query_status(query)
        if include_answered:
            return resolved in (QueryStatus.OPEN, QueryStatus.ANSWERED)
        return resolved == QueryStatus.OPEN

    @contextmanager
    def _governance_context(self) -> Iterator[None]:
        """Bind active SDK ``base_url`` and ``security_key`` governance context."""
        raw_sdk = getattr(self, "_sdk", None)
        if isinstance(raw_sdk, SyncToAsyncFacadeAdapter):
            raw_sdk = raw_sdk.sync_sdk
        if raw_sdk is None:
            yield
            return
        with sdk_governance_context(raw_sdk):
            token_norm = (
                set_base_url_context(resolve_sdk_base_url(raw_sdk))
                if extract_sdk_base_url(raw_sdk) is not None
                else None
            )
            try:
                yield
            finally:
                if token_norm is not None:
                    reset_base_url_context(token_norm)

    @staticmethod
    def _resolve_study_sensitivity_registry(study_key: str) -> SensitivityRegistry:
        """Resolve a study-aware ``SensitivityRegistry`` from committed ``StudyConfiguration``."""
        study_cfg = resolve_study_configuration(study_key)
        phi_fields = study_cfg.phi_fields if study_cfg is not None else None
        return build_study_sensitivity_registry(phi_fields)

    def _resolve_triage_store(
        self,
        store: TriageStoreProtocol | str | Path | None,
    ) -> TriageStoreProtocol:
        """Resolve a TriageStore instance bound to the active SDK governance context."""
        if store is not None and not isinstance(store, (str, Path)):
            return store
        raw_sdk = getattr(self, "_sdk", None)
        if isinstance(raw_sdk, SyncToAsyncFacadeAdapter):
            raw_sdk = raw_sdk.sync_sdk
        with self._governance_context():
            eps = list(entry_points(group="imednet.stores", name="TriageStore"))
            store_cls: Any = eps[0].load() if eps else TriageStore
            if store is None:
                if raw_sdk is not None:
                    try:
                        return store_cls(sdk=raw_sdk)  # type: ignore[no-any-return]
                    except TypeError:
                        return store_cls()  # type: ignore[no-any-return]
                return store_cls()  # type: ignore[no-any-return]
            return store_cls(store)  # type: ignore[no-any-return]

    @staticmethod
    def _parse_comment_timestamp(raw_date: Any) -> datetime:
        """Parse a query comment timestamp into a timezone-aware UTC datetime."""
        if isinstance(raw_date, datetime):
            return raw_date if raw_date.tzinfo is not None else raw_date.replace(tzinfo=UTC)
        if isinstance(raw_date, str) and raw_date.strip():
            normalized = normalize_iso_date(raw_date.strip())
            candidate = normalized if isinstance(normalized, str) else raw_date.strip()
            if len(candidate) == 10 and candidate[4:5] == "-" and candidate[7:8] == "-":
                candidate = f"{candidate}T00:00:00Z"
            try:
                dt = parse_iso_datetime(candidate)
                return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
            except ValueError:
                pass
        return datetime.now(UTC)

    @staticmethod
    def _build_triage_item_id(query: Any, study_key: str, index: int) -> str:
        """Construct a deterministic triage item identifier for a clinical query."""
        if isinstance(query, Mapping):
            ann_id = (
                query.get("annotation_id")
                if query.get("annotation_id") is not None
                else query.get("annotationId")
            )
            subj_key = (
                query.get("subject_key")
                if query.get("subject_key") is not None
                else query.get("subjectKey")
            )
            rec_id = (
                query.get("record_id")
                if query.get("record_id") is not None
                else query.get("recordId")
            )
            var_name = query.get("variable")
        else:
            ann_id = getattr(query, "annotation_id", None)
            if ann_id is None:
                ann_id = getattr(query, "annotationId", None)
            subj_key = getattr(query, "subject_key", None)
            if subj_key is None:
                subj_key = getattr(query, "subjectKey", None)
            rec_id = getattr(query, "record_id", None)
            if rec_id is None:
                rec_id = getattr(query, "recordId", None)
            var_name = getattr(query, "variable", None)

        if ann_id is not None and not isinstance(ann_id, bool) and str(ann_id).strip():
            return f"{study_key}:{str(ann_id).strip()}"
        subj_part = (
            subj_key.strip() if isinstance(subj_key, str) and subj_key.strip() else "unkeyed"
        )
        rec_part = (
            str(rec_id).strip()
            if rec_id is not None and not isinstance(rec_id, bool) and str(rec_id).strip()
            else str(index)
        )
        var_part = (
            var_name.strip() if isinstance(var_name, str) and var_name.strip() else f"q{index}"
        )
        return f"{study_key}/{subj_part}/{rec_part}/{var_part}"

    @classmethod
    def _query_to_triage_item(
        cls,
        query: Any,
        *,
        study_key: str,
        index: int,
        existing: TriageItem | None = None,
        default_severity: str = "medium",
        registry: SensitivityRegistry | None = None,
    ) -> TriageItem:
        """Map a clinical Query model into a TriageItem with scrubbed comments."""
        active_registry = (
            registry if registry is not None else cls._resolve_study_sensitivity_registry(study_key)
        )
        item_id = cls._build_triage_item_id(query, study_key, index)
        query_status = cls._resolve_query_status(query)
        if query_status == QueryStatus.ANSWERED:
            target_status = TriageStatus.UNDER_REVIEW
        elif query_status in (QueryStatus.CLOSED, QueryStatus.CANCELLED):
            target_status = TriageStatus.RESOLVED
        elif existing is not None and existing.status in (
            TriageStatus.UNDER_REVIEW,
            TriageStatus.RESOLVED,
        ):
            target_status = TriageStatus.UNDER_REVIEW
        else:
            target_status = TriageStatus.NEW

        if isinstance(query, Mapping):
            raw_subj = (
                query.get("subject_key")
                if query.get("subject_key") is not None
                else query.get("subjectKey")
            )
            raw_rec = (
                query.get("record_id")
                if query.get("record_id") is not None
                else query.get("recordId")
            )
            raw_var = query.get("variable")
            raw_qtype = (
                query.get("type")
                if query.get("type") is not None
                else (
                    query.get("annotation_type")
                    if query.get("annotation_type") is not None
                    else query.get("annotationType")
                )
            )
            raw_desc = query.get("description")
            comments = (
                query.get("query_comments")
                if query.get("query_comments") is not None
                else query.get("queryComments")
            )
        else:
            raw_subj = getattr(query, "subject_key", None)
            if raw_subj is None:
                raw_subj = getattr(query, "subjectKey", None)
            raw_rec = getattr(query, "record_id", None)
            if raw_rec is None:
                raw_rec = getattr(query, "recordId", None)
            raw_var = getattr(query, "variable", None)
            raw_qtype = getattr(query, "type", None)
            if raw_qtype is None:
                raw_qtype = getattr(query, "annotation_type", None)
            if raw_qtype is None:
                raw_qtype = getattr(query, "annotationType", None)
            raw_desc = getattr(query, "description", None)
            comments = getattr(query, "query_comments", None)
            if comments is None:
                comments = getattr(query, "queryComments", None)

        subject_key = (
            raw_subj.strip()
            if isinstance(raw_subj, str) and raw_subj.strip()
            else (existing.subject_key if existing is not None else None)
        )
        record_id: int | None = None
        if raw_rec is not None and not isinstance(raw_rec, bool):
            try:
                record_id = int(raw_rec)
            except (TypeError, ValueError):
                record_id = None
        if record_id is None and existing is not None:
            record_id = existing.record_id
        variable = (
            raw_var.strip()
            if isinstance(raw_var, str) and raw_var.strip()
            else (existing.variable if existing is not None else None)
        )
        query_type = (
            raw_qtype.strip()
            if isinstance(raw_qtype, str) and raw_qtype.strip()
            else (existing.query_type if existing is not None else None)
        )
        scrubbed_desc: str | None = (
            sanitize_diagnostic_text(raw_desc.strip(), registry=active_registry)
            if isinstance(raw_desc, str) and raw_desc.strip()
            else (existing.description if existing is not None else None)
        )

        annotations: list[TriageAnnotation] = []
        seen_ids: set[str] = set()
        for c_idx, comment_obj in enumerate(comments or [], start=1):
            if isinstance(comment_obj, Mapping):
                seq = comment_obj.get("sequence")
                raw_user = comment_obj.get("user")
                raw_text = comment_obj.get("comment")
                raw_ann_status = comment_obj.get("annotation_status") or comment_obj.get(
                    "annotationStatus"
                )
                raw_date = comment_obj.get("date")
            else:
                seq = getattr(comment_obj, "sequence", None)
                raw_user = getattr(comment_obj, "user", None)
                raw_text = getattr(comment_obj, "comment", None)
                raw_ann_status = getattr(comment_obj, "annotation_status", None) or getattr(
                    comment_obj, "annotationStatus", None
                )
                raw_date = getattr(comment_obj, "date", None)

            text = (
                raw_text.strip()
                if isinstance(raw_text, str) and raw_text.strip()
                else (
                    raw_ann_status.strip()
                    if isinstance(raw_ann_status, str) and raw_ann_status.strip()
                    else ""
                )
            )
            if not text:
                continue

            base_id = f"comment-{seq}" if seq is not None else f"comment-idx-{c_idx}"
            ann_id_str = base_id if base_id not in seen_ids else f"{base_id}-{c_idx}"
            seen_ids.add(ann_id_str)

            user_id = (
                raw_user.strip() if isinstance(raw_user, str) and raw_user.strip() else "system"
            )
            scrubbed_text = sanitize_diagnostic_text(text, registry=active_registry)
            annotations.append(
                TriageAnnotation(
                    annotation_id=ann_id_str,
                    user_id=user_id,
                    comment=scrubbed_text,
                    timestamp=cls._parse_comment_timestamp(raw_date),
                )
            )

        if not annotations and isinstance(raw_desc, str) and raw_desc.strip():
            desc_comment = sanitize_diagnostic_text(
                raw_desc.strip(),
                registry=active_registry,
            )
            raw_created = (
                (
                    query.get("date_created")
                    if query.get("date_created") is not None
                    else query.get("dateCreated")
                )
                if isinstance(query, Mapping)
                else (
                    getattr(query, "date_created", None)
                    if getattr(query, "date_created", None) is not None
                    else getattr(query, "dateCreated", None)
                )
            )
            annotations.append(
                TriageAnnotation(
                    annotation_id="description",
                    user_id="system",
                    comment=desc_comment,
                    timestamp=cls._parse_comment_timestamp(raw_created),
                )
            )

        return TriageItem(
            item_id=item_id,
            study_key=study_key,
            status=target_status,
            assignee=existing.assignee if existing is not None else None,
            severity=existing.severity if existing is not None else default_severity,
            subject_key=subject_key,
            record_id=record_id,
            variable=variable,
            query_type=query_type,
            description=scrubbed_desc,
            annotations=annotations,
        )

    def _persist_triage_queries_sync(
        self,
        study_key: str,
        queries: Iterable[Query],
        store: TriageStoreProtocol | str | Path | None,
        *,
        default_severity: str,
    ) -> list[TriageItem]:
        """Persist fetched queries into the resolved TriageStore synchronously."""
        with self._governance_context():
            target_store = self._resolve_triage_store(store)
            query_list = list(queries)
            if not query_list:
                return target_store.get_queue(study_key)

            registry = self._resolve_study_sensitivity_registry(study_key)
            get_triage_items = getattr(target_store, "get_triage_items", None)
            upsert_items = getattr(target_store, "upsert_items", None)

            if callable(get_triage_items) and callable(upsert_items):
                indexed_queries = [
                    (idx, query, self._build_triage_item_id(query, study_key, idx))
                    for idx, query in enumerate(query_list, start=1)
                ]
                existing_by_id: dict[str, TriageItem] = dict(
                    get_triage_items([item_id for _, _, item_id in indexed_queries])
                )
                items_to_upsert: list[TriageItem] = []
                for idx, query, item_id in indexed_queries:
                    existing = existing_by_id.get(item_id)
                    triage_item = self._query_to_triage_item(
                        query,
                        study_key=study_key,
                        index=idx,
                        existing=existing,
                        default_severity=default_severity,
                        registry=registry,
                    )
                    items_to_upsert.append(triage_item)
                    existing_by_id[item_id] = triage_item
                upsert_items(items_to_upsert)
                return target_store.get_queue(study_key)

            for idx, query in enumerate(query_list, start=1):
                item_id = self._build_triage_item_id(query, study_key, idx)
                existing = target_store.get_triage_item(item_id)
                triage_item = self._query_to_triage_item(
                    query,
                    study_key=study_key,
                    index=idx,
                    existing=existing,
                    default_severity=default_severity,
                    registry=registry,
                )
                target_store.upsert_item(triage_item)
            return target_store.get_queue(study_key)

    @staticmethod
    def _resolve_odm_phi_keys(
        study_key: str,
        *,
        mask_phi: bool,
        phi_keys: Collection[str] | None,
    ) -> set[str]:
        """Resolve combined explicit and study-enrichment PHI keys for ODM masking."""
        resolved_phi: set[str] = set(phi_keys) if phi_keys is not None else set()
        if mask_phi:
            pipeline = resolve_enrichment_pipeline(study_key)
            if pipeline is not None and getattr(pipeline, "phi_keys", None):
                resolved_phi.update(pipeline.phi_keys)
        return resolved_phi

    @staticmethod
    def _has_queried_variables(queries: Iterable[Query]) -> bool:
        """Return True when at least one query specifies a non-empty variable name."""
        for query in queries:
            raw_var = getattr(query, "variable", None)
            if isinstance(raw_var, str) and raw_var.strip():
                return True
        return False

    @classmethod
    def _build_variable_labels(
        cls,
        study_key: str,
        variables: Iterable[Any],
        *,
        phi_keys: Collection[str] | None = None,
    ) -> dict[str, str | None]:
        """Build a variable_name -> label map with conservative PHI collision precedence."""
        resolved_phi = cls._resolve_odm_phi_keys(
            study_key,
            mask_phi=True,
            phi_keys=phi_keys,
        )
        reg = build_study_sensitivity_registry(resolved_phi or None)

        def _is_label_sensitive(label: str | None) -> bool:
            return bool(label and label.strip() and reg.is_sensitive(label))

        variable_labels: dict[str, str | None] = {}
        for var in variables:
            if isinstance(var, Mapping):
                raw_name = var.get("variable_name") or var.get("variableName")
                raw_label = var.get("label")
            else:
                raw_name = getattr(var, "variable_name", None)
                if raw_name is None:
                    raw_name = getattr(var, "variableName", None)
                raw_label = getattr(var, "label", None)
            if not isinstance(raw_name, str) or not raw_name.strip():
                continue
            v_name = raw_name.strip()
            v_label = raw_label if isinstance(raw_label, str) else None
            if v_name not in variable_labels:
                variable_labels[v_name] = v_label
            else:
                existing_label = variable_labels[v_name]
                if (not _is_label_sensitive(existing_label) and _is_label_sensitive(v_label)) or (
                    existing_label is None and v_label is not None
                ):
                    variable_labels[v_name] = v_label
        return variable_labels

    @classmethod
    async def _fetch_study_variable_labels(
        cls,
        sdk: Any,
        study_key: str,
        queries: Iterable[Query],
        *,
        mask_phi: bool,
        phi_keys: Collection[str] | None = None,
    ) -> dict[str, str | None]:
        """Fetch study variables and build label map when PHI masking needs variable labels."""
        if not mask_phi or not cls._has_queried_variables(queries):
            return {}

        list_fn = resolve_endpoint_list_callable(sdk, "variables", "get_variables")
        variables: list[Any]
        if list_fn is not None:
            raw_variables = list_fn(study_key=study_key)
            variables = await collect_post_filtered_async(raw_variables, None)
        else:
            try:
                raw_variables = await call_async_facade_method(
                    sdk,
                    "get_variables",
                    study_key,
                )
            except AttributeError:
                return {}
            if raw_variables is None:
                return {}
            variables = await collect_post_filtered_async(raw_variables, None)

        return cls._build_variable_labels(
            study_key,
            variables,
            phi_keys=phi_keys,
        )

    @classmethod
    def _queries_to_odm_annotations(
        cls,
        study_key: str,
        queries: Iterable[Query],
        *,
        mask_phi: bool,
        phi_keys: Collection[str] | None,
        variable_labels: Mapping[str, str | None] | None = None,
    ) -> list[OdmAnnotation]:
        """Map fetched study Query records to deterministically ordered ODM 1.3.2 annotations."""
        resolved_phi = cls._resolve_odm_phi_keys(
            study_key,
            mask_phi=mask_phi,
            phi_keys=phi_keys,
        )

        by_rec_var, by_rec, by_subj, unattached = map_queries_to_annotations(
            queries,
            mask_phi=mask_phi,
            custom_phi_keys=resolved_phi or None,
            variable_labels=variable_labels or None,
        )
        ordered: list[OdmAnnotation] = []
        for _key, anns in sorted(by_rec_var.items()):
            ordered.extend(anns)
        for _rid, anns in sorted(by_rec.items()):
            ordered.extend(anns)
        for _sk, anns in sorted(by_subj.items()):
            ordered.extend(anns)
        ordered.extend(unattached)
        ordered.sort(key=lambda ann: ann.seq_num)
        return ordered


class AsyncQueryManagementWorkflow(_QueryManagementBase):
    """Canonical asynchronous workflow for clinical discrepancy management."""

    supports_async = True
    _QUERY_PAGE_SIZE = 500

    def __init__(self, sdk: AsyncImednetFacade) -> None:
        """Initialize the asynchronous query management workflow."""
        self._sdk = sdk

    async def _fetch_filtered_queries(
        self,
        study_key: str,
        raw_filters: Mapping[str, Any],
        *,
        predicate: Callable[[Query], bool] | None = None,
    ) -> list[Query]:
        """Stream or fetch queries, evaluating local status/site predicates before page/size/limit."""
        upstream_filters, local_status_preds = split_query_status_filters(dict(raw_filters))
        active_predicate: Callable[[Query], bool] | None
        if local_status_preds and predicate is not None:
            status_bounds = tuple(local_status_preds)
            active_predicate = lambda q: (  # noqa: E731
                matches_query_status_bounds(q, status_bounds) and predicate(q)
            )
        elif local_status_preds:
            status_bounds = tuple(local_status_preds)
            active_predicate = lambda q: matches_query_status_bounds(q, status_bounds)  # noqa: E731
        else:
            active_predicate = predicate

        if active_predicate is not None:
            slice_plan = extract_post_filter_slice(
                upstream_filters,
                default_page_size=self._QUERY_PAGE_SIZE,
            )
            if slice_plan.upstream_page_size is not None:
                upstream_filters["size"] = slice_plan.upstream_page_size
        else:
            slice_plan = PostFilterSlicePlan()

        list_fn = resolve_endpoint_list_callable(self._sdk, "queries", "get_queries")
        if list_fn is not None:
            raw_stream = list_fn(study_key=study_key, **upstream_filters)
            return await collect_post_filtered_async(
                raw_stream,
                active_predicate,
                slice_plan=slice_plan,
            )

        fallback_kwargs = filter_supported_fallback_kwargs(
            getattr(self._sdk, "get_queries", None),
            upstream_filters,
        )
        raw_queries = await call_async_facade_method(
            self._sdk,
            "get_queries",
            study_key,
            **fallback_kwargs,
        )
        return await collect_post_filtered_async(
            raw_queries,
            active_predicate,
            slice_plan=slice_plan,
        )

    async def _fetch_site_queries(
        self,
        study_key: str,
        site_key: str,
        additional_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None = None,
        *,
        extra_predicate: Callable[[Query], bool] | None = None,
        **kwargs: Any,
    ) -> list[Query]:
        """Retrieve site queries applying multi-subject site and extra predicates before slicing."""
        merged_preview: dict[str, Any] = dict(additional_filter) if additional_filter else {}
        merged_preview.update(kwargs)
        if any(key in merged_preview for key in ("page", "size", "limit")):
            extract_post_filter_slice(
                dict(merged_preview),
                default_page_size=self._QUERY_PAGE_SIZE,
            )

        subjects = await call_async_facade_method(
            self._sdk, "get_subjects", study_key, site_name=site_key
        )
        subject_keys, final_filter_dict, filter_locally = plan_site_subject_query_filters(
            subjects,
            additional_filter,
            kwargs,
        )
        if not subject_keys:
            return []

        merged = dict(final_filter_dict)
        merged.update(kwargs)

        site_predicate: Callable[[Query], bool] | None
        if filter_locally:
            allowed = set(subject_keys)
            if extra_predicate is not None:
                site_predicate = lambda q: (  # noqa: E731
                    matches_query_subject_keys(q, allowed) and extra_predicate(q)
                )
            else:
                site_predicate = lambda q: matches_query_subject_keys(q, allowed)  # noqa: E731
        else:
            site_predicate = extra_predicate

        return await self._fetch_filtered_queries(
            study_key,
            merged,
            predicate=site_predicate,
        )

    async def list_queries(
        self,
        study_key: str,
        *,
        status: QueryStatus | str | None = None,
        unresolved_only: bool = False,
        subject_key: str | None = None,
        site_key: str | None = None,
        additional_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None = None,
        **kwargs: Any,
    ) -> list[Query]:
        """Asynchronously list queries filtered by status, unresolved state, subject, or site."""
        target_status = (
            status
            if isinstance(status, QueryStatus)
            else (QueryStatus(status) if status is not None else None)
        )

        if site_key is None and subject_key is None:
            if unresolved_only and target_status is None:
                return await self.get_unresolved_queries(
                    study_key,
                    additional_filter=additional_filter,
                    **kwargs,
                )
            if target_status == QueryStatus.OPEN and not unresolved_only:
                return await self.get_open_queries(
                    study_key,
                    additional_filter=additional_filter,
                    include_answered=False,
                    **kwargs,
                )

        if (
            site_key is not None
            and subject_key is None
            and not unresolved_only
            and target_status is None
        ):
            return await self.get_queries_by_site(
                study_key,
                site_key,
                additional_filter=additional_filter,
                **kwargs,
            )
        if (
            subject_key is not None
            and site_key is None
            and not unresolved_only
            and target_status is None
        ):
            return await self.get_queries_for_subject(
                study_key,
                subject_key,
                additional_filter=additional_filter,
                **kwargs,
            )

        status_predicate: Callable[[Query], bool] | None = None
        if unresolved_only or target_status is not None:

            def _matches_status(q: Query) -> bool:
                if unresolved_only and not self._is_query_open(q, include_answered=True):
                    return False
                return target_status is None or self._resolve_query_status(q) == target_status

            status_predicate = _matches_status

        if site_key is not None:
            site_extra_pred = status_predicate
            if subject_key is not None:
                target_subject = subject_key.strip()
                allowed_subjects = {target_subject if target_subject else subject_key}
                if status_predicate is not None:
                    base_pred = status_predicate
                    site_extra_pred = lambda q: (  # noqa: E731
                        matches_query_subject_keys(q, allowed_subjects) and base_pred(q)
                    )
                else:
                    site_extra_pred = lambda q: matches_query_subject_keys(q, allowed_subjects)  # noqa: E731
            return await self._fetch_site_queries(
                study_key,
                site_key,
                additional_filter=additional_filter,
                extra_predicate=site_extra_pred,
                **kwargs,
            )

        merged: dict[str, Any] = dict(additional_filter) if additional_filter else {}
        combined_predicate = status_predicate
        if subject_key is not None:
            if _can_push_down_single_subject(subject_key, merged, kwargs):
                merged.pop("subjectKey", None)
                merged["subject_key"] = subject_key
            else:
                target_subject = subject_key.strip()
                allowed_subjects = {target_subject if target_subject else subject_key}
                if combined_predicate is not None:
                    base_pred = combined_predicate
                    combined_predicate = lambda q: (  # noqa: E731
                        matches_query_subject_keys(q, allowed_subjects) and base_pred(q)
                    )
                else:
                    combined_predicate = lambda q: matches_query_subject_keys(q, allowed_subjects)  # noqa: E731
        merged.update(kwargs)
        return await self._fetch_filtered_queries(
            study_key,
            merged,
            predicate=combined_predicate,
        )

    async def get_open_queries(
        self,
        study_key: str,
        additional_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None = None,
        include_answered: bool = False,
        **kwargs: Any,
    ) -> list[Query]:
        """Asynchronously retrieve open queries (and optionally answered queries)."""
        merged: dict[str, Any] = dict(additional_filter) if additional_filter else {}
        merged.update(kwargs)
        return await self._fetch_filtered_queries(
            study_key,
            merged,
            predicate=lambda query: self._is_query_open(query, include_answered=include_answered),
        )

    async def get_unresolved_queries(
        self,
        study_key: str,
        additional_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None = None,
        **kwargs: Any,
    ) -> list[Query]:
        """Asynchronously retrieve all unresolved (OPEN and ANSWERED) queries."""
        return await self.get_open_queries(
            study_key,
            additional_filter=additional_filter,
            include_answered=True,
            **kwargs,
        )

    async def get_queries_for_subject(
        self,
        study_key: str,
        subject_key: str,
        additional_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None = None,
        **kwargs: Any,
    ) -> list[Query]:
        """Asynchronously retrieve all queries for a specific subject within a study."""
        final_filter_dict: dict[str, Any] = dict(additional_filter) if additional_filter else {}
        if _can_push_down_single_subject(subject_key, final_filter_dict, kwargs):
            final_filter_dict.pop("subjectKey", None)
            final_filter_dict["subject_key"] = subject_key
            final_filter_dict.update(kwargs)
            return await self._fetch_filtered_queries(study_key, final_filter_dict)
        final_filter_dict.update(kwargs)
        target_subject = subject_key.strip()
        allowed_subjects = {target_subject if target_subject else subject_key}
        return await self._fetch_filtered_queries(
            study_key,
            final_filter_dict,
            predicate=lambda q: matches_query_subject_keys(q, allowed_subjects),
        )

    async def get_queries_by_site(
        self,
        study_key: str,
        site_key: str,
        additional_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None = None,
        **kwargs: Any,
    ) -> list[Query]:
        """Asynchronously retrieve all queries for active, keyed subjects at a site."""
        return await self._fetch_site_queries(
            study_key,
            site_key,
            additional_filter=additional_filter,
            **kwargs,
        )

    async def get_query_state_counts(self, study_key: str, **kwargs: Any) -> dict[str, int]:
        """Asynchronously count queries grouped by their current QueryStatus values."""
        all_queries = await self._fetch_filtered_queries(study_key, kwargs)
        state_counts = QueryStateCounts({s.value: 0 for s in QueryStatus})
        for query in all_queries:
            status_key = self._resolve_query_status(query).value
            state_counts[status_key] += 1
        return state_counts

    async def sync_queries_to_triage(
        self,
        study_key: str,
        store: TriageStoreProtocol | str | Path | None = None,
        *,
        additional_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None = None,
        unresolved_only: bool = False,
        default_severity: str = "medium",
        **kwargs: Any,
    ) -> list[TriageItem]:
        """Asynchronously synchronize clinical queries into a local TriageStore queue."""
        with self._governance_context():
            if unresolved_only:
                queries = await self.get_unresolved_queries(
                    study_key,
                    additional_filter=additional_filter,
                    **kwargs,
                )
            else:
                merged: dict[str, Any] = dict(additional_filter) if additional_filter else {}
                merged.update(kwargs)
                queries = await self._fetch_filtered_queries(study_key, merged)
            return await maybe_to_thread(
                self._persist_triage_queries_sync,
                study_key,
                queries,
                store,
                default_severity=default_severity,
            )

    async def extract_odm_annotations(
        self,
        study_key: str,
        additional_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None = None,
        *,
        open_only: bool = False,
        include_answered: bool = False,
        mask_phi: bool = True,
        phi_keys: Collection[str] | None = None,
        **kwargs: Any,
    ) -> list[OdmAnnotation]:
        """Asynchronously extract study Query histories mapped to ODM 1.3.2 ``<Annotation>`` models."""
        if open_only:
            queries = await self.get_open_queries(
                study_key,
                additional_filter=additional_filter,
                include_answered=include_answered,
                **kwargs,
            )
        else:
            merged: dict[str, Any] = dict(additional_filter) if additional_filter else {}
            merged.update(kwargs)
            queries = await self._fetch_filtered_queries(study_key, merged)
        with sdk_governance_context(self._sdk):
            variable_labels = await self._fetch_study_variable_labels(
                self._sdk,
                study_key,
                queries,
                mask_phi=mask_phi,
                phi_keys=phi_keys,
            )
            return self._queries_to_odm_annotations(
                study_key,
                queries,
                mask_phi=mask_phi,
                phi_keys=phi_keys,
                variable_labels=variable_labels,
            )


class QueryManagementWorkflow(_QueryManagementBase):
    """Provides methods for common query management tasks.

    Args:
        sdk: An instance of the synchronous ImednetSDK.
    """

    def __init__(self, sdk: ImednetFacade) -> None:
        """Initialize the query management workflow."""
        self._sdk = sdk
        self._async_sdk = SyncToAsyncFacadeAdapter(sdk)
        self._async_core = AsyncQueryManagementWorkflow(self._async_sdk)

    def list_queries(
        self,
        study_key: str,
        *,
        status: QueryStatus | str | None = None,
        unresolved_only: bool = False,
        subject_key: str | None = None,
        site_key: str | None = None,
        additional_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None = None,
        **kwargs: Any,
    ) -> list[Query]:
        """List queries filtered by status, unresolved state, subject, or site."""
        ensure_sync_workflow_mode(
            is_async_facade(self._sdk),
            "QueryManagementWorkflow",
            "list_queries",
            "list_queries",
        )
        return run_sync_over_async(
            lambda: self._async_core.list_queries(
                study_key,
                status=status,
                unresolved_only=unresolved_only,
                subject_key=subject_key,
                site_key=site_key,
                additional_filter=additional_filter,
                **kwargs,
            )
        )

    def get_open_queries(
        self,
        study_key: str,
        additional_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None = None,
        include_answered: bool = False,
        **kwargs: Any,
    ) -> list[Query]:
        """Retrieves open queries for a given study, optionally including answered queries."""
        ensure_sync_workflow_mode(
            is_async_facade(self._sdk),
            "QueryManagementWorkflow",
            "get_open_queries",
            "get_open_queries",
        )
        return run_sync_over_async(
            lambda: self._async_core.get_open_queries(
                study_key,
                additional_filter=additional_filter,
                include_answered=include_answered,
                **kwargs,
            )
        )

    def get_unresolved_queries(
        self,
        study_key: str,
        additional_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None = None,
        **kwargs: Any,
    ) -> list[Query]:
        """Retrieves all unresolved (``OPEN`` and ``ANSWERED``) queries for a given study."""
        ensure_sync_workflow_mode(
            is_async_facade(self._sdk),
            "QueryManagementWorkflow",
            "get_unresolved_queries",
            "get_unresolved_queries",
        )
        return self.get_open_queries(
            study_key,
            additional_filter=additional_filter,
            include_answered=True,
            **kwargs,
        )

    def get_queries_for_subject(
        self,
        study_key: str,
        subject_key: str,
        additional_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None = None,
        **kwargs: Any,
    ) -> list[Query]:
        """Retrieves all queries for a specific subject within a study."""
        ensure_sync_workflow_mode(
            is_async_facade(self._sdk),
            "QueryManagementWorkflow",
            "get_queries_for_subject",
            "get_queries_for_subject",
        )
        return run_sync_over_async(
            lambda: self._async_core.get_queries_for_subject(
                study_key,
                subject_key,
                additional_filter=additional_filter,
                **kwargs,
            )
        )

    def get_queries_by_site(
        self,
        study_key: str,
        site_key: str,
        additional_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None = None,
        **kwargs: Any,
    ) -> list[Query]:
        """Retrieves all queries for active, keyed subjects at a specific site within a study."""
        ensure_sync_workflow_mode(
            is_async_facade(self._sdk),
            "QueryManagementWorkflow",
            "get_queries_by_site",
            "get_queries_by_site",
        )
        return run_sync_over_async(
            lambda: self._async_core.get_queries_by_site(
                study_key,
                site_key,
                additional_filter=additional_filter,
                **kwargs,
            )
        )

    def get_query_state_counts(self, study_key: str, **kwargs: Any) -> dict[str, int]:
        """Counts queries grouped by their current QueryStatus values."""
        ensure_sync_workflow_mode(
            is_async_facade(self._sdk),
            "QueryManagementWorkflow",
            "get_query_state_counts",
            "get_query_state_counts",
        )
        return run_sync_over_async(
            lambda: self._async_core.get_query_state_counts(study_key, **kwargs)
        )

    def sync_queries_to_triage(
        self,
        study_key: str,
        store: TriageStoreProtocol | str | Path | None = None,
        *,
        additional_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None = None,
        unresolved_only: bool = False,
        default_severity: str = "medium",
        **kwargs: Any,
    ) -> list[TriageItem]:
        """Synchronize clinical queries for a study into a local TriageStore queue."""
        ensure_sync_workflow_mode(
            is_async_facade(self._sdk),
            "QueryManagementWorkflow",
            "sync_queries_to_triage",
            "sync_queries_to_triage",
        )
        with self._governance_context():
            if unresolved_only and "get_unresolved_queries" in vars(self):
                queries = self.get_unresolved_queries(
                    study_key,
                    additional_filter=additional_filter,
                    **kwargs,
                )
                return self._persist_triage_queries_sync(
                    study_key,
                    queries,
                    store,
                    default_severity=default_severity,
                )
            return run_sync_over_async(
                lambda: self._async_core.sync_queries_to_triage(
                    study_key,
                    store=store,
                    additional_filter=additional_filter,
                    unresolved_only=unresolved_only,
                    default_severity=default_severity,
                    **kwargs,
                )
            )

    def extract_odm_annotations(
        self,
        study_key: str,
        additional_filter: dict[str, Any | tuple[str, Any] | list[Any]] | None = None,
        *,
        open_only: bool = False,
        include_answered: bool = False,
        mask_phi: bool = True,
        phi_keys: Collection[str] | None = None,
        **kwargs: Any,
    ) -> list[OdmAnnotation]:
        """Extract study Query and QueryComment histories mapped to ODM 1.3.2 ``<Annotation>`` models."""
        ensure_sync_workflow_mode(
            is_async_facade(self._sdk),
            "QueryManagementWorkflow",
            "extract_odm_annotations",
            "extract_odm_annotations",
        )
        if open_only and "get_open_queries" in vars(self):
            queries = self.get_open_queries(
                study_key,
                additional_filter=additional_filter,
                include_answered=include_answered,
                **kwargs,
            )
            with sdk_governance_context(self._sdk):
                variable_labels: dict[str, str | None] = {}
                if mask_phi and self._has_queried_variables(queries):
                    variable_labels = run_sync_over_async(
                        lambda: self._fetch_study_variable_labels(
                            self._async_sdk,
                            study_key,
                            queries,
                            mask_phi=mask_phi,
                            phi_keys=phi_keys,
                        )
                    )
                return self._queries_to_odm_annotations(
                    study_key,
                    queries,
                    mask_phi=mask_phi,
                    phi_keys=phi_keys,
                    variable_labels=variable_labels,
                )
        with sdk_governance_context(self._sdk):
            return run_sync_over_async(
                lambda: self._async_core.extract_odm_annotations(
                    study_key,
                    additional_filter=additional_filter,
                    open_only=open_only,
                    include_answered=include_answered,
                    mask_phi=mask_phi,
                    phi_keys=phi_keys,
                    **kwargs,
                )
            )


# Integration:
# - Accessed via the main SDK instance
#       (e.g., `sdk.workflows.query_management.get_open_queries(...)`).
# - Provides convenient ways to access query information without manually constructing
#   complex filters.
