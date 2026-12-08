"""Canonical batch ``resultUrl`` and ``JobStatus.results`` payload normalizer."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

_PRIMARY_COLLECTION_KEYS: tuple[str, ...] = (
    "records",
    "data",
    "items",
    "results",
    "subjects",
    "subjectKeys",
    "subject_keys",
)

_IDENTIFIER_KEYS: tuple[str, ...] = (
    "recordId",
    "record_id",
    "recordOid",
    "record_oid",
    "subjectKey",
    "subject_key",
    "subjectId",
    "subject_id",
    "subjectOid",
    "subject_oid",
)

_TOP_ERROR_COLLECTION_KEYS: tuple[str, ...] = (
    "errors",
    "variableErrors",
    "variable_errors",
    "fieldErrors",
    "field_errors",
    "validationErrors",
    "validation_errors",
)

_ITEM_ERROR_KEYS: tuple[str, ...] = ("error", *_TOP_ERROR_COLLECTION_KEYS)

_FAILED_STATUS_TOKENS: frozenset[str] = frozenset(
    {"FAIL", "FAILED", "ERROR", "INVALID", "REJECTED"}
)

_SUCCESS_STATUS_TOKENS: frozenset[str] = frozenset(
    {
        "PASS",
        "SUCCESS",
        "COMPLETED",
        "COMPLETE",
        "CREATED",
        "UPDATED",
        "OK",
        "RECORD COMPLETE",
        "RECORD INCOMPLETE",
        "DATA COMPLETE",
        "INCOMPLETE",
        "PARTIAL",
        "LOCKED",
        "FROZEN",
        "SIGNED",
        "VERIFIED",
        "APPROVED",
    }
)

_INACTIVE_OR_ABORTED_STATUS_TOKENS: frozenset[str] = frozenset(
    {
        "CANCELLED",
        "CANCELED",
        "ABORTED",
        "SKIPPED",
        "DELETED",
        "PENDING",
        "OPEN",
        "PROCESSING",
        "QUEUED",
    }
)

_FALSE_FLAG_TOKENS: frozenset[str] = frozenset({"false", "no", "f"})
_TRUE_FLAG_TOKENS: frozenset[str] = frozenset({"true", "yes", "t"})


def parse_nonneg_counter(value: Any) -> int | None:
    """Parse a non-negative integer counter, rejecting booleans, containers, and non-numeric strings."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        return int(value) if value >= 0 and value.is_integer() else None
    if isinstance(value, str):
        stripped = value.strip()
        if stripped and stripped.isdigit():
            return int(stripped)
    return None


def _parse_explicit_bool_flag(value: Any) -> bool | None:
    """Parse an explicit boolean flag (bool or ``'true'``/``'false'`` string), ignoring integers."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in _FALSE_FLAG_TOKENS:
            return False
        if lowered in _TRUE_FLAG_TOKENS:
            return True
    return None


def _coerce_mapping(value: Any) -> dict[str, Any] | None:
    """Convert a ``BaseModel`` or ``Mapping`` into a shallow ``dict`` without mutating inputs."""
    if isinstance(value, BaseModel):
        dumped = value.model_dump(by_alias=True, exclude_none=True)
        return dumped if isinstance(dumped, dict) else None
    if isinstance(value, Mapping):
        return dict(value)
    return None


def _is_nonempty_error_mapping(mapping: Mapping[str, Any]) -> bool:
    """Return True when an error mapping carries at least one non-empty diagnostic attribute."""
    for text_key in ("code", "description", "message", "error", "detail", "reason"):
        raw = mapping.get(text_key)
        if raw not in (None, "") and (not isinstance(raw, str) or bool(raw.strip())):
            return True
    details = mapping.get("details")
    if isinstance(details, (Mapping, list)) and len(details) > 0:
        return True
    field_val = _coerce_mapping(mapping.get("field"))
    if field_val is not None:
        for fk in ("attribute", "variable", "value"):
            fv = field_val.get(fk)
            if fv not in (None, "") and (not isinstance(fv, str) or bool(fv.strip())):
                return True
    return any(bool(mapping.get(err_col)) for err_col in _TOP_ERROR_COLLECTION_KEYS)


def _is_nonempty_error_value(value: Any) -> bool:
    """Return True when an ``error`` field value carries meaningful error content."""
    if value is None or value is False:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    coerced = _coerce_mapping(value)
    if coerced is not None:
        return _is_nonempty_error_mapping(coerced)
    if isinstance(value, (list, tuple, set)):
        return any(_is_nonempty_error_value(v) for v in value)
    return bool(value)


def batch_item_has_error(item: Mapping[str, Any]) -> bool:
    """Return True when a batch result entry reports record-level or variable-level errors."""
    status_upper = str(item.get("status") or "").strip().upper()
    if status_upper in _FAILED_STATUS_TOKENS:
        return True
    if _parse_explicit_bool_flag(item.get("success")) is False:
        return True
    for err_key in _ITEM_ERROR_KEYS:
        val = item.get(err_key)
        if not val:
            continue
        if err_key == "error":
            if _is_nonempty_error_value(val):
                return True
            continue
        return True
    return False


def batch_item_has_identifier(item: Any) -> bool:
    """Return True when *item* carries a non-empty record or subject identifier."""
    if isinstance(item, str):
        return bool(item.strip())
    if isinstance(item, Mapping):
        return any(
            item.get(id_key) not in (None, "")
            and (not isinstance(item.get(id_key), str) or bool(str(item.get(id_key)).strip()))
            for id_key in _IDENTIFIER_KEYS
        )
    return False


def batch_item_is_successful(item: Mapping[str, Any], *, job_failed: bool = False) -> bool:
    """Return True when a mapping result entry succeeded without errors."""
    if batch_item_has_error(item):
        return False
    if _parse_explicit_bool_flag(item.get("success")) is True:
        return True
    status_upper = str(item.get("status") or "").strip().upper()
    if status_upper in _SUCCESS_STATUS_TOKENS:
        return True
    if status_upper in _INACTIVE_OR_ABORTED_STATUS_TOKENS:
        return False
    if job_failed:
        return False
    return batch_item_has_identifier(item)


def _normalize_error_collection(collection: Any) -> list[dict[str, Any]]:
    """Normalize a list, mapping, or scalar error collection into error dictionaries."""
    out: list[dict[str, Any]] = []
    if isinstance(collection, list):
        for elem in collection:
            coerced = _coerce_mapping(elem)
            if coerced is not None:
                if _is_nonempty_error_mapping(coerced) or coerced:
                    out.append(coerced)
            elif elem is not None and (not isinstance(elem, str) or elem.strip()):
                out.append({"error": str(elem)})
    else:
        coerced_map = _coerce_mapping(collection)
        if coerced_map is not None:
            for var_name, err_detail in coerced_map.items():
                out.append({"variable": str(var_name), "error": err_detail})
        elif collection is not None and (not isinstance(collection, str) or collection.strip()):
            out.append({"error": str(collection)})
    return out


def _extract_metadata_errors(metadata: Any) -> list[dict[str, Any]]:
    """Extract non-empty ``metadata.error`` entries from an API envelope."""
    meta_map = _coerce_mapping(metadata)
    if meta_map is None:
        return []
    extracted: list[dict[str, Any]] = []
    raw_err = meta_map.get("error")
    if isinstance(raw_err, list):
        for elem in raw_err:
            coerced = _coerce_mapping(elem)
            if coerced is not None:
                if _is_nonempty_error_mapping(coerced):
                    extracted.append(coerced)
            elif isinstance(elem, str) and elem.strip():
                extracted.append({"error": elem.strip()})
            elif elem is not None and not isinstance(elem, (str, Mapping, BaseModel)):
                extracted.append({"error": str(elem)})
    else:
        coerced_single = _coerce_mapping(raw_err)
        if coerced_single is not None:
            if _is_nonempty_error_mapping(coerced_single):
                extracted.append(coerced_single)
        elif isinstance(raw_err, str) and raw_err.strip():
            extracted.append({"error": raw_err.strip()})

    if not extracted:
        meta_status = str(meta_map.get("status") or "").strip().upper()
        if meta_status in _FAILED_STATUS_TOKENS:
            extracted.append({"error": f"Metadata status: {meta_map.get('status')}"})
    return extracted


@dataclass(frozen=True)
class _TaggedEntry:
    """Internal unwrapped item paired with its container provenance."""

    value: Any
    source: str


@dataclass(frozen=True)
class NormalizedBatchResult:
    """Immutable, single-pass normalization of a batch ``resultUrl`` or ``JobStatus.results`` payload."""

    raw: Any
    kind: str
    items: tuple[Any, ...]
    non_failed_entries: tuple[Any, ...]
    failed_items: tuple[Any, ...]
    error_entries: tuple[dict[str, Any], ...]
    has_collection: bool
    is_single_item: bool
    explicit_total: int | None
    explicit_success: int | None
    explicit_failed: int | None
    explicit_success_flag: bool | None
    dict_failure_count: int
    failed_item_count: int
    _tagged_entries: tuple[_TaggedEntry, ...]

    @classmethod
    def from_payload(cls, payload: Any) -> NormalizedBatchResult:
        """Normalize *payload* once without mutating caller lists or dictionaries."""
        if payload is None:
            return cls(
                raw=None,
                kind="none",
                items=(),
                non_failed_entries=(),
                failed_items=(),
                error_entries=(),
                has_collection=False,
                is_single_item=False,
                explicit_total=None,
                explicit_success=None,
                explicit_failed=None,
                explicit_success_flag=None,
                dict_failure_count=0,
                failed_item_count=0,
                _tagged_entries=(),
            )

        if isinstance(payload, (list, tuple)):
            seq = list(payload)
            tagged = tuple(_TaggedEntry(v, "list") for v in seq)
            non_failed: list[Any] = []
            failed_items: list[Any] = []
            error_entries: list[dict[str, Any]] = []
            for elem in seq:
                if isinstance(elem, Mapping) and batch_item_has_error(elem):
                    failed_items.append(elem)
                    error_entries.append(dict(elem))
                else:
                    non_failed.append(elem)
            return cls(
                raw=payload,
                kind="list",
                items=tuple(seq),
                non_failed_entries=tuple(non_failed),
                failed_items=tuple(failed_items),
                error_entries=tuple(error_entries),
                has_collection=True,
                is_single_item=False,
                explicit_total=None,
                explicit_success=None,
                explicit_failed=None,
                explicit_success_flag=None,
                dict_failure_count=len(failed_items),
                failed_item_count=len(failed_items),
                _tagged_entries=tagged,
            )

        if isinstance(payload, Mapping):
            return cls._from_mapping(payload)

        return cls(
            raw=payload,
            kind="scalar",
            items=(),
            non_failed_entries=(),
            failed_items=(),
            error_entries=(),
            has_collection=False,
            is_single_item=False,
            explicit_total=None,
            explicit_success=None,
            explicit_failed=None,
            explicit_success_flag=None,
            dict_failure_count=0,
            failed_item_count=0,
            _tagged_entries=(),
        )

    @classmethod
    def from_status(cls, status: Any) -> NormalizedBatchResult:
        """Normalize the ``results`` payload attached to a ``JobStatus`` or raw payload."""
        if isinstance(status, NormalizedBatchResult):
            return status
        if isinstance(status, (list, tuple)):
            return cls.from_payload(status)
        if (
            isinstance(status, Mapping)
            and "results" in status
            and isinstance(status.get("results"), list)
            and not any(k in status for k in ("batchId", "batch_id", "jobId", "job_id", "state"))
        ):
            # Mapping is itself a results dict containing a "results" array wrapper!
            return cls.from_payload(status)
        if isinstance(status, Mapping) and "results" in status:
            return cls.from_payload(status.get("results"))
        if hasattr(status, "results"):
            return cls.from_payload(getattr(status, "results", None))
        if isinstance(status, Mapping):
            return cls.from_payload(status)
        return cls.from_payload(None)

    @classmethod
    def _from_mapping(cls, payload: Mapping[str, Any]) -> NormalizedBatchResult:
        explicit_total = parse_nonneg_counter(payload.get("total"))
        if explicit_total is None:
            explicit_total = parse_nonneg_counter(payload.get("totalRecords"))
        raw_success = payload.get("success")
        explicit_success = parse_nonneg_counter(raw_success)
        raw_succeeded = payload.get("succeeded")
        if explicit_success is None and not isinstance(raw_succeeded, list):
            explicit_success = parse_nonneg_counter(raw_succeeded)
        if explicit_success is None:
            explicit_success = parse_nonneg_counter(payload.get("successfulRecords"))
        explicit_success_flag = _parse_explicit_bool_flag(raw_success)

        raw_failed = payload.get("failed")
        explicit_failed = None if isinstance(raw_failed, list) else parse_nonneg_counter(raw_failed)
        if explicit_failed is None:
            explicit_failed = parse_nonneg_counter(payload.get("failedRecords"))

        tagged_list: list[_TaggedEntry] = []
        seen_obj_ids: set[int] = set()
        has_collection = False

        for key in _PRIMARY_COLLECTION_KEYS:
            nested = payload.get(key)
            if isinstance(nested, list):
                has_collection = True
                for elem in nested:
                    if isinstance(elem, (Mapping, list)):
                        obj_id = id(elem)
                        if obj_id in seen_obj_ids:
                            continue
                        seen_obj_ids.add(obj_id)
                    tagged_list.append(_TaggedEntry(elem, key))

        if isinstance(raw_succeeded, list):
            has_collection = True
            for elem in raw_succeeded:
                if isinstance(elem, (Mapping, list)):
                    obj_id = id(elem)
                    if obj_id in seen_obj_ids:
                        continue
                    seen_obj_ids.add(obj_id)
                tagged_list.append(_TaggedEntry(elem, "succeeded"))

        if isinstance(raw_failed, list):
            has_collection = True
            for elem in raw_failed:
                if isinstance(elem, (Mapping, list)):
                    obj_id = id(elem)
                    if obj_id in seen_obj_ids:
                        continue
                    seen_obj_ids.add(obj_id)
                tagged_list.append(_TaggedEntry(elem, "failed"))

        is_single_item = not has_collection and batch_item_has_identifier(payload)
        if is_single_item:
            tagged_list.append(_TaggedEntry(dict(payload), "single"))

        non_failed: list[Any] = []
        failed_items: list[Any] = []
        error_entries: list[dict[str, Any]] = []

        for entry in tagged_list:
            elem = entry.value
            if entry.source == "failed":
                failed_items.append(elem)
                coerced = _coerce_mapping(elem)
                if coerced is not None:
                    error_entries.append(coerced)
                elif elem is not None:
                    error_entries.append({"error": str(elem)})
            elif isinstance(elem, Mapping):
                if batch_item_has_error(elem):
                    failed_items.append(elem)
                    error_entries.append(dict(elem))
                else:
                    non_failed.append(elem)
            else:
                non_failed.append(elem)

        top_col_err_max = 0
        for top_err_key in _TOP_ERROR_COLLECTION_KEYS:
            top_val = payload.get(top_err_key)
            if not top_val:
                continue
            if isinstance(top_val, (list, Mapping)):
                top_col_err_max = max(top_col_err_max, len(top_val))
            else:
                top_col_err_max = max(top_col_err_max, 1)
            if not is_single_item:
                error_entries.extend(_normalize_error_collection(top_val))

        meta_errors = _extract_metadata_errors(payload.get("metadata"))
        error_entries.extend(meta_errors)

        top_has_direct_error = _is_nonempty_error_value(
            payload.get("error")
        ) or batch_item_has_error(payload)
        if not error_entries and top_has_direct_error:
            error_entries.append(dict(payload))

        dict_failure_count = max(
            top_col_err_max,
            len(meta_errors),
            len(failed_items),
            1 if (top_col_err_max == 0 and len(meta_errors) == 0 and top_has_direct_error) else 0,
        )

        return cls(
            raw=payload,
            kind="dict",
            items=tuple(t.value for t in tagged_list),
            non_failed_entries=tuple(non_failed),
            failed_items=tuple(failed_items),
            error_entries=tuple(error_entries),
            has_collection=has_collection,
            is_single_item=is_single_item,
            explicit_total=explicit_total,
            explicit_success=explicit_success,
            explicit_failed=explicit_failed,
            explicit_success_flag=explicit_success_flag,
            dict_failure_count=dict_failure_count,
            failed_item_count=len(failed_items),
            _tagged_entries=tuple(tagged_list),
        )

    def successful_dict_items(self, *, job_failed: bool = False) -> list[dict[str, Any]]:
        """Return non-mutated shallow copies of unwrapped dict items that succeeded."""
        succeeded: list[dict[str, Any]] = []
        for tagged in self._tagged_entries:
            if tagged.source == "failed":
                continue
            val = tagged.value
            if not isinstance(val, Mapping):
                continue
            if batch_item_has_error(val):
                continue
            if (tagged.source == "succeeded" and not job_failed) or batch_item_is_successful(
                val, job_failed=job_failed
            ):
                succeeded.append(dict(val))
        return succeeded

    def count_successful_items(self, *, job_failed: bool = False) -> int:
        """Count unwrapped items (dict or identifier strings in subject/succeeded lists) that succeeded."""
        count = 0
        for tagged in self._tagged_entries:
            if tagged.source == "failed":
                continue
            val = tagged.value
            if isinstance(val, Mapping):
                if batch_item_has_error(val):
                    continue
                if (tagged.source == "succeeded" and not job_failed) or batch_item_is_successful(
                    val, job_failed=job_failed
                ):
                    count += 1
            elif (
                not job_failed
                and isinstance(val, str)
                and val.strip()
                and tagged.source in {"succeeded", "subjects", "subjectKeys", "subject_keys"}
            ):
                count += 1
        return count

    def compute_counts(
        self,
        *,
        fallback_total: int | None = None,
        fallback_succeeded: int | None = None,
        fallback_failed: int | None = None,
        job_failed: bool = False,
        job_successful: bool = False,
    ) -> tuple[int | None, int | None, int | None]:
        """Compute ``(total_records, successful_records, failed_records)`` consistently."""
        if self.kind == "none":
            return fallback_total, fallback_succeeded, fallback_failed

        if self.kind == "list":
            n_items = len(self.items)
            if n_items == 0:
                if fallback_total is not None:
                    tot: int | None = fallback_total
                elif fallback_succeeded is not None or fallback_failed is not None:
                    tot = (fallback_succeeded or 0) + (fallback_failed or 0)
                else:
                    tot = 0
                succ: int | None = fallback_succeeded if fallback_succeeded is not None else 0
                fail: int | None = fallback_failed if fallback_failed is not None else 0
                return tot, succ, fail

            tot = max(n_items, fallback_total) if fallback_total is not None else n_items
            succ = self.count_successful_items(job_failed=job_failed)
            fail = (
                max(self.failed_item_count, fallback_failed)
                if fallback_failed is not None
                else self.failed_item_count
            )
            return tot, succ, fail

        if self.kind == "dict":
            return self._compute_dict_counts(
                fallback_total=fallback_total,
                fallback_succeeded=fallback_succeeded,
                fallback_failed=fallback_failed,
                job_failed=job_failed,
            )

        # Scalar non-None fallback (e.g., results="ok" or results="error")
        has_truthy = bool(self.raw)
        tot = fallback_total if fallback_total is not None else (1 if has_truthy else None)
        succ = (
            fallback_succeeded
            if fallback_succeeded is not None
            else ((1 if job_successful else 0) if has_truthy else None)
        )
        fail = (
            fallback_failed
            if fallback_failed is not None
            else ((1 if job_failed else 0) if has_truthy else None)
        )
        return tot, succ, fail

    def _compute_dict_counts(
        self,
        *,
        fallback_total: int | None,
        fallback_succeeded: int | None,
        fallback_failed: int | None,
        job_failed: bool,
    ) -> tuple[int | None, int | None, int | None]:
        err_count = self.dict_failure_count
        n_items = len(self.items)

        # 1. Total records
        if self.explicit_total is not None:
            tot: int | None = (
                max(self.explicit_total, n_items, err_count, fallback_total or 0)
                if n_items > 0
                else max(self.explicit_total, fallback_total or 0)
            )
        elif n_items > 0:
            tot = max(n_items, fallback_total or 0, err_count)
        elif self.has_collection:
            if fallback_total is not None:
                tot = max(fallback_total, err_count)
            elif fallback_succeeded is not None or fallback_failed is not None:
                tot = max((fallback_succeeded or 0) + (fallback_failed or 0), err_count)
            else:
                tot = err_count
        elif fallback_total is not None:
            tot = max(fallback_total, err_count)
        elif self.explicit_success is not None or self.explicit_failed is not None or err_count > 0:
            tot = (self.explicit_success or 0) + max(self.explicit_failed or 0, err_count)
        else:
            tot = None

        # 2. Successful records
        if self.explicit_success is not None:
            succ: int | None = self.explicit_success
        elif n_items > 0:
            succ = self.count_successful_items(job_failed=job_failed)
        elif self.has_collection:
            succ = fallback_succeeded if fallback_succeeded is not None else 0
        elif fallback_succeeded is not None:
            succ = fallback_succeeded
        elif err_count > 0:
            succ = 0
        else:
            succ = None

        # 3. Failed records
        if self.explicit_failed is not None:
            fail: int | None = max(self.explicit_failed, err_count, fallback_failed or 0)
        elif err_count > 0:
            fail = max(err_count, fallback_failed or 0)
        elif fallback_failed is not None:
            fail = fallback_failed
        elif self.has_collection or self.is_single_item or self.explicit_success is not None:
            fail = 0
        else:
            fail = None

        return tot, succ, fail


__all__ = [
    "NormalizedBatchResult",
    "batch_item_has_error",
    "batch_item_has_identifier",
    "batch_item_is_successful",
    "parse_nonneg_counter",
]
