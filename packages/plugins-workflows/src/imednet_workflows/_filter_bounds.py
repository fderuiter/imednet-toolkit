"""Stateless filter-bound and local set-filtering helpers for read workflows."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from imednet.spi.models import Query
from imednet.spi.utils import (
    build_filter_string,
    normalize_utc_timestamp_bound,
    parse_filter_expressions,
)

DEFAULT_MAX_PUSHDOWN_OR_ITEMS = 50
DEFAULT_MAX_PUSHDOWN_FILTER_LENGTH = 1500
DEFAULT_MAX_BACKFILL_OR_CLAUSES = 50
DEFAULT_MAX_BACKFILL_FILTER_LENGTH = 1500
DEFAULT_MAX_BACKFILL_OR_BATCHES = 10

_NON_FILTER_RECORD_PARAMS: frozenset[str] = frozenset(
    {
        "page",
        "size",
        "sort",
        "limit",
        "refresh",
        "filter",
        "extra_params",
        "record_data_filter",
        "recordDataFilter",
    }
)


def build_delta_watermark_filter(high_water_mark: str) -> str:
    """Build a whole-second UTC ``dateModified>=...`` filter string for incremental sync."""
    normalized_hwm = normalize_utc_timestamp_bound(high_water_mark, is_end=False)
    return build_filter_string({"date_modified": (">=", normalized_hwm)})


def plan_missing_record_id_bound(missing_ids: set[int]) -> int | tuple[str, int]:
    """Plan a single-attribute ``recordId`` filter (exact ``==`` or ``>= min``) for backfill."""
    if len(missing_ids) == 1:
        return next(iter(missing_ids))
    return (">=", min(missing_ids))


def plan_missing_record_id_batches(
    missing_ids: set[int],
    *,
    max_clauses: int = DEFAULT_MAX_BACKFILL_OR_CLAUSES,
    max_filter_length: int = DEFAULT_MAX_BACKFILL_FILTER_LENGTH,
    max_batches: int | None = DEFAULT_MAX_BACKFILL_OR_BATCHES,
) -> list[list[int]] | None:
    """Split sorted *missing_ids* into bounded ``recordId==...`` OR batches.

    Returns ``[]`` for an empty set, a list of ascending ID batches when all IDs
    fit within ``max_clauses``, ``max_filter_length``, and ``max_batches``, or
    ``None`` when the caller should fall back to ``plan_missing_record_id_bound``.
    """
    if max_clauses < 1:
        raise ValueError(f"max_clauses must be >= 1, got {max_clauses}")
    if max_filter_length < 1:
        raise ValueError(f"max_filter_length must be >= 1, got {max_filter_length}")
    if not missing_ids:
        return []
    if max_batches is not None and max_batches < 1:
        return None

    sorted_ids = sorted(missing_ids)
    batches: list[list[int]] = []
    current_batch: list[int] = []
    current_len = 0

    for record_id in sorted_ids:
        clause_len = len(f"recordId=={record_id}")
        if clause_len > max_filter_length:
            return None
        if not current_batch:
            current_batch = [record_id]
            current_len = clause_len
            continue
        next_len = current_len + 1 + clause_len
        if len(current_batch) + 1 <= max_clauses and next_len <= max_filter_length:
            current_batch.append(record_id)
            current_len = next_len
            continue
        batches.append(current_batch)
        if max_batches is not None and len(batches) >= max_batches:
            return None
        current_batch = [record_id]
        current_len = clause_len

    if current_batch:
        batches.append(current_batch)
        if max_batches is not None and len(batches) > max_batches:
            return None

    return batches


def _collect_raw_filters(*mappings: Mapping[str, Any]) -> tuple[list[str], bool]:
    """Collect active raw ``filter`` strings and report if any non-string ``filter`` exists."""
    raw_filters: list[str] = []
    has_invalid_raw = False
    for mapping in mappings:
        candidates: list[Any] = []
        if "filter" in mapping:
            candidates.append(mapping.get("filter"))
        nested_extra = mapping.get("extra_params")
        if isinstance(nested_extra, Mapping) and "filter" in nested_extra:
            candidates.append(nested_extra.get("filter"))
        for raw_flt in candidates:
            if raw_flt is None:
                continue
            if not isinstance(raw_flt, str):
                has_invalid_raw = True
                continue
            stripped = raw_flt.strip()
            if stripped and stripped.lower() != "none":
                raw_filters.append(stripped)
    return raw_filters, has_invalid_raw


def _can_push_down_single_attribute(
    attr_snake: str,
    attr_camel: str,
    value: Any,
    final_filter_dict: Mapping[str, Any],
    extra_kwargs: Mapping[str, Any] | None = None,
) -> bool:
    """Return True when a single equality predicate can be pushed upstream safely."""
    extra = extra_kwargs or {}
    combined_items = (*final_filter_dict.items(), *extra.items())
    for key, val in combined_items:
        if key in (attr_snake, attr_camel):
            return False
        if (
            key not in _NON_FILTER_RECORD_PARAMS
            and isinstance(val, (list, set))
            and len(val) > 1
            and not any(isinstance(item, tuple) for item in val)
        ):
            return False

    try:
        attr_clause = build_filter_string({attr_snake: value})
    except ValueError:
        return False

    raw_filters, has_invalid_raw = _collect_raw_filters(final_filter_dict, extra)
    if has_invalid_raw:
        return False
    for raw_flt in raw_filters:
        try:
            parse_filter_expressions([raw_flt, attr_clause])
        except ValueError:
            return False
    return True


def _can_push_down_single_subject(
    subject_key: str,
    final_filter_dict: Mapping[str, Any],
    extra_kwargs: Mapping[str, Any],
) -> bool:
    """Return True when ``subject_key`` can be added upstream without connector/key conflicts."""
    return _can_push_down_single_attribute(
        "subject_key",
        "subjectKey",
        subject_key,
        final_filter_dict,
        extra_kwargs,
    )


def _has_upstream_record_filters(record_filters: Mapping[str, Any]) -> bool:
    """Return True when *record_filters* contains any upstream record filter or raw ``filter``."""
    raw_filters, has_invalid_raw = _collect_raw_filters(record_filters)
    if raw_filters or has_invalid_raw:
        return True
    return any(
        key not in _NON_FILTER_RECORD_PARAMS and val is not None
        for key, val in record_filters.items()
    )


def plan_record_criteria_pushdown(
    record_filters: Mapping[str, Any],
    *,
    matching_subject_keys: set[str] | None = None,
    matching_visit_ids: set[int] | None = None,
    max_or_items: int = DEFAULT_MAX_PUSHDOWN_OR_ITEMS,
    max_filter_length: int = DEFAULT_MAX_PUSHDOWN_FILTER_LENGTH,
) -> dict[str, Any]:
    """Plan constraint-aware ``subject_key`` / ``visit_id`` pushdown for record criteria queries.

    Single-item ``subject_key`` and ``visit_id`` sets are pushed down as AND equality
    predicates whenever no attribute collision or OR-connector conflict exists.
    When no other upstream record filter attribute or raw ``filter`` string exists,
    a multi-item ``visit_id`` (preferred) or ``subject_key`` set is pushed as a
    bounded comma-separated OR list within ``max_or_items`` and ``max_filter_length``.
    """
    planned: dict[str, Any] = dict(record_filters)

    if matching_subject_keys is not None and len(matching_subject_keys) == 1:
        only_subject = next(iter(matching_subject_keys))
        if _can_push_down_single_attribute("subject_key", "subjectKey", only_subject, planned):
            planned["subject_key"] = only_subject

    if matching_visit_ids is not None and len(matching_visit_ids) == 1:
        only_visit = next(iter(matching_visit_ids))
        if _can_push_down_single_attribute("visit_id", "visitId", only_visit, planned):
            planned["visit_id"] = only_visit

    if _has_upstream_record_filters(planned):
        return planned

    candidates: list[tuple[str, list[Any]]] = []
    if matching_visit_ids is not None and len(matching_visit_ids) > 1:
        candidates.append(("visit_id", sorted(matching_visit_ids)))
    if matching_subject_keys is not None and len(matching_subject_keys) > 1:
        candidates.append(("subject_key", sorted(matching_subject_keys)))

    for attr_snake, sorted_values in candidates:
        if len(sorted_values) > max_or_items:
            continue
        try:
            built_filter = build_filter_string({attr_snake: sorted_values})
        except ValueError:
            continue
        if len(built_filter) <= max_filter_length:
            planned[attr_snake] = sorted_values
            return planned

    return planned


def plan_site_subject_query_filters(
    subjects: Iterable[Any],
    additional_filter: Mapping[str, Any] | None,
    extra_kwargs: Mapping[str, Any],
) -> tuple[list[str], dict[str, Any], bool]:
    """Plan upstream query filters and whether ``subjectKey`` must be filtered locally."""
    subject_keys = list(
        dict.fromkeys(
            key
            for s in subjects
            if getattr(s, "is_deleted", False) is not True
            and isinstance(s.subject_key, str)
            and (key := s.subject_key.strip())
        )
    )
    final_filter_dict: dict[str, Any] = dict(additional_filter) if additional_filter else {}
    if not subject_keys:
        return [], final_filter_dict, False

    if len(subject_keys) == 1 and _can_push_down_single_subject(
        subject_keys[0],
        final_filter_dict,
        extra_kwargs,
    ):
        final_filter_dict["subject_key"] = subject_keys[0]
        return subject_keys, final_filter_dict, False

    return subject_keys, final_filter_dict, True


def matches_query_subject_keys(
    query: Query,
    allowed_subject_keys: set[str],
) -> bool:
    """Return True when *query* belongs to one of *allowed_subject_keys* (trimmed)."""
    q_sub = getattr(query, "subject_key", None)
    return isinstance(q_sub, str) and q_sub.strip() in allowed_subject_keys


def filter_queries_by_subject_keys(
    queries: Iterable[Query],
    subject_keys: Iterable[str],
) -> list[Query]:
    """Filter ``queries`` in memory to those matching trimmed ``subject_keys``."""
    allowed = set(subject_keys)
    return [q for q in queries if matches_query_subject_keys(q, allowed)]


def build_single_item_variable_filters(
    form_whitelist: Sequence[int] | None,
    variable_whitelist: Sequence[str] | None,
) -> dict[str, Any]:
    """Emit scalar ``formId`` / ``variableName`` filters only for single-item whitelists."""
    filters: dict[str, Any] = {}
    if form_whitelist is not None:
        unique_forms = list(dict.fromkeys(form_whitelist))
        if len(unique_forms) == 1:
            filters["formId"] = unique_forms[0]
    if variable_whitelist is not None:
        unique_vars = list(dict.fromkeys(variable_whitelist))
        if len(unique_vars) == 1:
            filters["variableName"] = unique_vars[0]
    return filters
