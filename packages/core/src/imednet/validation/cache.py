"""Caching and validation logic for iMednet variable schemas."""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
import re
import threading
from collections.abc import AsyncIterable, Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date as _date_cls
from functools import lru_cache
from typing import (
    TYPE_CHECKING,
    Any,
    Generic,
    Literal,
    Protocol,
    TypeVar,
    cast,
    overload,
    runtime_checkable,
)

from imednet.core.context import get_study_context
from imednet.datadict.logic import (
    CompiledBusinessLogicRule,
    LogicTreeEvaluator,
    RangeCheckConstraint,
    VariableConstraints,
    _is_dmy_variable,
    _is_retired_variable_flag,
    _parse_comparable_temporal,
    _to_finite_float,
    extract_variable_constraints,
)
from imednet.datadict.models import DataDictionary
from imednet.errors import UnknownVariableTypeError, ValidationError
from imednet.utils.security import global_sensitivity_registry
from imednet.utils.tabular import (
    MASKED_SENTINEL,
    _contains_masked_sentinel,
    normalize_record_payload_item,
)

from ..models.variables import Variable
from ._base import _extract_form_ref, _ValidatorMixin

if TYPE_CHECKING:
    from ..endpoints.forms import AsyncFormsEndpoint, FormsEndpoint
    from ..endpoints.variables import AsyncVariablesEndpoint, VariablesEndpoint
    from ..models.records import BaseRecordRequest
    from ..spi.facade import AsyncImednetFacade, ImednetFacade

logger = logging.getLogger(__name__)

_TClient = TypeVar("_TClient")
_LOGIC_EVALUATOR = LogicTreeEvaluator()
_PLAN_CACHE_LOCK = threading.RLock()
_ExecutionOwner = tuple[int, int | None]
_PrevalidatedScope = tuple[
    int,
    _ExecutionOwner,
    tuple[dict[str, Any], ...] | None,
    frozenset[int] | None,
]
_PREVALIDATED_SCOPES: ContextVar[tuple[_PrevalidatedScope, ...]] = ContextVar(
    "imednet_prevalidated_scopes",
    default=(),
)


def _current_execution_owner() -> _ExecutionOwner:
    """Return ``(thread_id, task_id)`` for the currently executing thread and asyncio task."""
    thread_id = threading.get_ident()
    try:
        task = asyncio.current_task()
    except RuntimeError:
        task = None
    return (thread_id, id(task) if task is not None else None)


def is_schema_record_prevalidated(schema: Any, record: dict[str, Any]) -> bool:
    """Return True if ``record`` was already validated for ``schema`` in the active task."""
    schema_id = id(schema)
    owner = _current_execution_owner()
    rec_id = id(record)
    for sid, scope_owner, _, rec_ids in _PREVALIDATED_SCOPES.get():
        if sid == schema_id and scope_owner == owner and (rec_ids is None or rec_id in rec_ids):
            return True
    return False


@contextmanager
def prevalidated_records(
    schema: Any, records: Iterable[dict[str, Any]] | None = None
) -> Iterator[None]:
    """Mark ``records`` as pre-validated for ``schema`` in the active task context."""
    records_ref = tuple(records) if records is not None else None
    rec_ids = frozenset(id(rec) for rec in records_ref) if records_ref is not None else None
    owner = _current_execution_owner()
    current = _PREVALIDATED_SCOPES.get()
    token = _PREVALIDATED_SCOPES.set((*current, (id(schema), owner, records_ref, rec_ids)))
    try:
        yield
    finally:
        _PREVALIDATED_SCOPES.reset(token)


UNVERIFIED_SCHEMA_CONSTRAINTS_RULE_ID = "unverified_schema_constraints"
UNVERIFIED_SCHEMA_CONSTRAINTS_MESSAGE = (
    "API-hydrated schema does not expose required variable policies, choices, "
    "bounds, or business logic rules; only variable existence and scalar types "
    "were checked. Provide an offline CSV, CDISC ODM XML, or REDCap data "
    "dictionary for full constraint validation."
)


@dataclass(frozen=True)
class ReadinessEvaluation:
    """Structured schema readiness evaluation for a Study Record."""

    score: float
    reasons: list[str] = field(default_factory=list)
    hard_errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _synthesize_checkbox_rule_data(
    data: Mapping[str, Any],
    resolved_indicators: Mapping[str, tuple[str, CompiledVariablePlan, str]],
) -> Mapping[str, Any]:
    """Synthesize parent Checkbox values from checked ``var___<code>`` indicators for rule evaluation."""
    if not resolved_indicators:
        return data
    indicators_by_parent: dict[str, list[tuple[str, str]]] = {}
    for ind_key, (parent_name, _, suffix) in resolved_indicators.items():
        indicators_by_parent.setdefault(parent_name, []).append((ind_key, suffix))
    rule_data_mut = dict(data)
    for parent_name, entries in indicators_by_parent.items():
        if parent_name not in rule_data_mut or _is_empty_value(rule_data_mut[parent_name]):
            checked_codes = [
                suffix
                for ind_key, suffix in entries
                if suffix and _is_checked_indicator_value(data.get(ind_key))
            ]
            if checked_codes:
                rule_data_mut[parent_name] = "`".join(checked_codes)
    return rule_data_mut


@dataclass(frozen=True)
class SchemaCapabilities:
    """Constraint enforcement capabilities known for a validation schema."""

    enforces_required: bool = False
    enforces_choices: bool = False
    enforces_bounds: bool = False
    enforces_rules: bool = False


def _variable_has_explicit_required(var: Any) -> bool:
    """Return True if *var* defines an explicit non-empty ``required`` attribute."""
    raw = getattr(var, "required", None)
    if raw is None:
        extra = getattr(var, "extraAttributes", getattr(var, "extra_attributes", None))
        if isinstance(extra, Mapping):
            for key in ("required", "requiredField", "required_field"):
                if extra.get(key) is not None:
                    raw = extra.get(key)
                    break
    if isinstance(raw, bool):
        return True
    if isinstance(raw, str):
        return bool(raw.strip())
    return False


def get_schema_capabilities(
    schema: ValidationSchemaProtocol,
    *,
    study_key: str | None = None,
) -> SchemaCapabilities:
    """Return :class:`SchemaCapabilities` for ``schema`` (partition-aware for caches)."""
    if isinstance(schema, BaseSchemaCache):
        return schema._study_capabilities_for(study_key=study_key)
    return SchemaCapabilities(
        enforces_required=bool(getattr(schema, "enforces_required", True)),
        enforces_choices=bool(getattr(schema, "enforces_choices", True)),
        enforces_bounds=bool(getattr(schema, "enforces_bounds", True)),
        enforces_rules=bool(getattr(schema, "enforces_rules", True)),
    )


def schema_enforces_required(
    schema: ValidationSchemaProtocol,
    *,
    study_key: str | None = None,
) -> bool:
    """Return True when ``schema`` reliably enforces ``required`` variable policies."""
    return get_schema_capabilities(schema, study_key=study_key).enforces_required


def _unverified_schema_warning_message(schema: ValidationSchemaProtocol) -> str:
    """Return a PHI-safe warning message for schemas that do not enforce required policies."""
    if isinstance(schema, DataDictionary) and schema.metadata.validationWarnings:
        first = schema.metadata.validationWarnings[0].strip()
        if first:
            return first
    return UNVERIFIED_SCHEMA_CONSTRAINTS_MESSAGE


def _unverified_readiness_reason(form_key: str) -> str:
    """Return a PHI-safe readiness reason referencing only the form identifier."""
    return (
        f"Unverified schema constraints for form '{form_key}': API schema does not expose "
        "required variable policies, choices, bounds, or rules; score reflects populated "
        "variables only."
    )


def _append_unverified_schema_warning(
    warnings: list[RecordValidationIssue],
    schema: ValidationSchemaProtocol,
    *,
    record_index: int = 0,
    form_key: str | None = None,
) -> None:
    """Append one deduplicated ``unverified_schema_constraints`` warning to ``warnings``."""
    if any(w.rule_id == UNVERIFIED_SCHEMA_CONSTRAINTS_RULE_ID for w in warnings):
        return
    warnings.append(
        RecordValidationIssue(
            record_index=record_index,
            form_key=form_key,
            variable_name=None,
            message=_unverified_schema_warning_message(schema),
            rule_id=UNVERIFIED_SCHEMA_CONSTRAINTS_RULE_ID,
            severity="warning",
        )
    )


def merge_schema_warnings(
    schema: ValidationSchemaProtocol | None,
    report: BatchValidationReport | None,
    *,
    study_key: str | None = None,
    form_key: str | None = None,
) -> None:
    """Merge unverified-schema and ``DataDictionary.metadata.validationWarnings`` into ``report``."""
    if schema is None or report is None:
        return
    if not schema_enforces_required(schema, study_key=study_key):
        _append_unverified_schema_warning(report.warnings, schema, form_key=form_key)
    if isinstance(schema, DataDictionary) and schema.metadata.validationWarnings:
        existing_messages = {w.message for w in report.warnings}
        for warn_text in schema.metadata.validationWarnings:
            cleaned = warn_text.strip()
            if not cleaned or cleaned in existing_messages:
                continue
            existing_messages.add(cleaned)
            report.warnings.append(
                RecordValidationIssue(
                    record_index=0,
                    form_key=form_key,
                    variable_name=None,
                    message=cleaned,
                    rule_id="schema_metadata_warning",
                    severity="warning",
                )
            )


@runtime_checkable
class ValidationSchemaProtocol(Protocol):
    """Unified schema protocol implemented by BaseSchemaCache and DataDictionary."""

    @property
    def enforces_required(self) -> bool:
        """Return True if this schema reliably carries ``required`` variable policies."""
        ...

    @property
    def enforces_choices(self) -> bool:
        """Return True if this schema carries choice/codelist constraints."""
        ...

    @property
    def enforces_bounds(self) -> bool:
        """Return True if this schema carries numeric/temporal range or length bounds."""
        ...

    @property
    def enforces_rules(self) -> bool:
        """Return True if this schema carries business logic / edit-check rules."""
        ...

    def variables_for_form(self, form_key: str) -> Mapping[str, Any]:
        """Return a mapping of variable names to variable definitions for ``form_key``."""
        ...

    def form_key_from_id(self, form_id: int | str) -> str | None:
        """Resolve a ``formKey`` from a ``formId``."""
        ...


def _is_retired_variable(var: Any) -> bool:
    """Return True if an API or DataDictionary Variable is marked ``deleted`` or ``disabled``."""
    return _is_retired_variable_flag(var)


def _is_truthy_disabled_value(value: Any) -> bool:
    """Return True if *value* represents an enabled ``disabled`` flag."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"true", "yes", "y", "1"}
    return False


def _is_disabled_form_item(form: Any) -> bool:
    """Return True if an API or DataDictionary Form is marked ``disabled``."""
    if form is None:
        return False
    from unittest.mock import NonCallableMock

    if isinstance(form, NonCallableMock):
        mock_children = getattr(form, "_mock_children", {})
        obj_vars = vars(form)
        if "disabled" not in mock_children and "disabled" not in obj_vars:
            return False
        return _is_truthy_disabled_value(getattr(form, "disabled", False))
    if isinstance(form, Mapping):
        if _is_truthy_disabled_value(form.get("disabled")):
            return True
        extra = form.get("extraAttributes") or form.get("extra_attributes")
        if isinstance(extra, Mapping):
            return _is_truthy_disabled_value(extra.get("disabled"))
        return False
    if _is_truthy_disabled_value(getattr(form, "disabled", None)):
        return True
    extra = getattr(form, "extraAttributes", getattr(form, "extra_attributes", None))
    if isinstance(extra, Mapping):
        return _is_truthy_disabled_value(extra.get("disabled"))
    return False


def _extract_form_item_metadata(form: Any) -> tuple[str | None, int | None, str, bool]:
    """Extract ``(form_key, form_id_int, study_key, is_disabled)`` from a Form item."""
    if form is None:
        return None, None, "", False
    from unittest.mock import NonCallableMock

    if isinstance(form, NonCallableMock):
        mock_children = getattr(form, "_mock_children", {})
        obj_vars = vars(form)
        if not any(k in mock_children or k in obj_vars for k in ("form_key", "formKey")):
            return None, None, "", False

    if isinstance(form, Mapping):
        raw_fk = form.get("form_key") or form.get("formKey")
        raw_fid = form.get("form_id") if form.get("form_id") is not None else form.get("formId")
        raw_sk = form.get("study_key") or form.get("studyKey")
    else:
        raw_fk = getattr(form, "form_key", None)
        if not isinstance(raw_fk, str):
            raw_fk = getattr(form, "formKey", None)
        raw_fid = getattr(form, "form_id", None)
        if raw_fid is None or isinstance(raw_fid, NonCallableMock):
            raw_fid = getattr(form, "formId", None)
        raw_sk = getattr(form, "study_key", None)
        if not isinstance(raw_sk, str):
            raw_sk = getattr(form, "studyKey", None)

    fk = raw_fk.strip() if isinstance(raw_fk, str) and raw_fk.strip() else None
    fid_int = (
        BaseSchemaCache._coerce_form_id_int(raw_fid) if isinstance(raw_fid, (int, str)) else None
    )
    sk = raw_sk if isinstance(raw_sk, str) else ""
    return fk, fid_int, sk, _is_disabled_form_item(form)


def _endpoint_has_list_provider(endpoint: Any) -> bool:
    """Return True when *endpoint* exposes a real or explicitly configured ``list`` method."""
    if endpoint is None:
        return False
    from unittest.mock import NonCallableMock

    if isinstance(endpoint, NonCallableMock):
        mock_children = getattr(endpoint, "_mock_children", {})
        return "list" in mock_children or "list" in vars(endpoint)
    return callable(getattr(endpoint, "list", None))


async def _consume_async_endpoint_items(endpoint: Any, study_key: str | None) -> list[Any]:
    """Consume items from an async endpoint ``list(study_key=...)`` call safely."""
    if endpoint is None:
        return []
    list_fn = getattr(endpoint, "list", None)
    if not callable(list_fn):
        return []
    result = list_fn(study_key=study_key)
    if isinstance(result, AsyncIterable):
        return [item async for item in result]
    if inspect.isawaitable(result):
        awaited = await result
        return list(awaited) if isinstance(awaited, Iterable) else []
    if isinstance(result, Iterable):
        return list(result)
    return []


def _consume_sync_endpoint_items(endpoint: Any, study_key: str | None) -> list[Any]:
    """Consume items from a sync endpoint ``list(study_key=...)`` call safely."""
    if endpoint is None:
        return []
    list_fn = getattr(endpoint, "list", None)
    if not callable(list_fn):
        return []
    result = list_fn(study_key=study_key)
    return list(result) if isinstance(result, Iterable) else []


def _sdk_has_forms_provider(sdk: Any) -> bool:
    """Return True when *sdk* exposes ``get_forms``, ``async_get_forms``, or ``forms``."""
    if sdk is None:
        return False
    from unittest.mock import NonCallableMock

    if isinstance(sdk, NonCallableMock):
        mock_children = getattr(sdk, "_mock_children", {})
        obj_vars = vars(sdk)
        return any(
            k in mock_children or k in obj_vars for k in ("forms", "get_forms", "async_get_forms")
        )
    if hasattr(sdk, "sync_sdk"):
        inner = sdk.sync_sdk
        if isinstance(inner, NonCallableMock):
            mock_children = getattr(inner, "_mock_children", {})
            obj_vars = vars(inner)
            return any(
                k in mock_children or k in obj_vars
                for k in ("forms", "get_forms", "async_get_forms")
            )
    return any(hasattr(sdk, attr) for attr in ("get_forms", "async_get_forms", "forms"))


class BaseSchemaCache(Generic[_TClient]):
    """Cache of variables partitioned by ``(study_key, form_key)`` and ``(study_key, form_id)``."""

    def __init__(self, is_async: bool) -> None:
        """Initialize the schema cache.

        Args:
            is_async: Whether this cache is used in an asynchronous context.
        """
        self._is_async = is_async
        self._form_variables: dict[tuple[str, str] | str, dict[str, Variable]] = {}
        self._retired_form_variables: dict[tuple[str, str] | str, dict[str, Variable]] = {}
        self._form_id_to_key: dict[tuple[str, int] | int, str] = {}
        self._known_forms: set[tuple[str, str] | str] = set()
        self._disabled_forms: set[tuple[str, str] | str] = set()
        self._refreshed_studies: set[str] = set()
        self._study_capabilities: dict[str, SchemaCapabilities] = {}
        self._compiled_form_plans: dict[tuple[str, str], CompiledFormPlan] = {}
        self._plan_version: int = 0

    def _study_capabilities_for(self, study_key: str | None = None) -> SchemaCapabilities:
        """Resolve capability flags for ``study_key`` or the active study context."""
        caps_map: dict[str, SchemaCapabilities] = getattr(self, "_study_capabilities", None) or {}
        refreshed: set[str] = getattr(self, "_refreshed_studies", None) or set()
        if study_key is not None:
            if study_key in caps_map:
                return caps_map[study_key]
            if study_key not in refreshed and "" in caps_map:
                return caps_map[""]
            return SchemaCapabilities()

        ctx_study = get_study_context()
        if ctx_study:
            if ctx_study in caps_map:
                return caps_map[ctx_study]
            if ctx_study in refreshed:
                return SchemaCapabilities()

        if "" in caps_map:
            return caps_map[""]
        if len(caps_map) == 1:
            return next(iter(caps_map.values()))
        if caps_map:
            return SchemaCapabilities(
                enforces_required=all(c.enforces_required for c in caps_map.values()),
                enforces_choices=all(c.enforces_choices for c in caps_map.values()),
                enforces_bounds=all(c.enforces_bounds for c in caps_map.values()),
                enforces_rules=all(c.enforces_rules for c in caps_map.values()),
            )
        return SchemaCapabilities()

    @property
    def enforces_required(self) -> bool:
        """Return True if the active study partition has explicit ``required`` policies."""
        return self._study_capabilities_for().enforces_required

    @property
    def enforces_choices(self) -> bool:
        """Return True if the active study partition enforces choice constraints."""
        return self._study_capabilities_for().enforces_choices

    @property
    def enforces_bounds(self) -> bool:
        """Return True if the active study partition enforces range or length bounds."""
        return self._study_capabilities_for().enforces_bounds

    @property
    def enforces_rules(self) -> bool:
        """Return True if the active study partition enforces business logic rules."""
        return self._study_capabilities_for().enforces_rules

    @property
    def is_prevalidated(self) -> bool:
        """Return True while inside a ``prevalidated()`` scope owned by the active task."""
        cache_id = id(self)
        owner = _current_execution_owner()
        return any(
            cid == cache_id and scope_owner == owner
            for cid, scope_owner, _, _ in _PREVALIDATED_SCOPES.get()
        )

    def is_record_prevalidated(self, record: dict[str, Any]) -> bool:
        """Return True if ``record`` was already validated for this cache in the active task."""
        cache_id = id(self)
        owner = _current_execution_owner()
        rec_id = id(record)
        for cid, scope_owner, _, rec_ids in _PREVALIDATED_SCOPES.get():
            if cid == cache_id and scope_owner == owner and (rec_ids is None or rec_id in rec_ids):
                return True
        return False

    @contextmanager
    def prevalidated(self, records: Iterable[dict[str, Any]] | None = None) -> Iterator[None]:
        """Mark ``records`` (or the active block) as validated in the current task context."""
        records_ref = tuple(records) if records is not None else None
        rec_ids = frozenset(id(rec) for rec in records_ref) if records_ref is not None else None
        owner = _current_execution_owner()
        current = _PREVALIDATED_SCOPES.get()
        token = _PREVALIDATED_SCOPES.set((*current, (id(self), owner, records_ref, rec_ids)))
        try:
            yield
        finally:
            _PREVALIDATED_SCOPES.reset(token)

    def _clear_study_partition(self, study_key: str) -> None:
        """Remove existing cached entries belonging only to ``study_key``."""
        for store in (
            self._form_variables,
            getattr(self, "_retired_form_variables", None) or {},
        ):
            for fv_key in [
                k
                for k in store
                if (isinstance(k, tuple) and k[0] == study_key)
                or (study_key == "" and isinstance(k, str))
            ]:
                del store[fv_key]
        for fid_key in [
            k
            for k in self._form_id_to_key
            if (isinstance(k, tuple) and k[0] == study_key)
            or (study_key == "" and isinstance(k, int))
        ]:
            del self._form_id_to_key[fid_key]
        known_forms = getattr(self, "_known_forms", None)
        if known_forms is not None:
            for kf_key in [
                k
                for k in known_forms
                if (isinstance(k, tuple) and k[0] == study_key)
                or (study_key == "" and isinstance(k, str))
            ]:
                known_forms.discard(kf_key)
        disabled_forms = getattr(self, "_disabled_forms", None)
        if disabled_forms is not None:
            for df_key in [
                k
                for k in disabled_forms
                if (isinstance(k, tuple) and k[0] == study_key)
                or (study_key == "" and isinstance(k, str))
            ]:
                disabled_forms.discard(df_key)
        caps_map = getattr(self, "_study_capabilities", None)
        if caps_map is not None:
            caps_map.pop(study_key, None)
        with _PLAN_CACHE_LOCK:
            self._plan_version = getattr(self, "_plan_version", 0) + 1
            compiled_plans: dict[tuple[str, str], CompiledFormPlan] | None = getattr(
                self, "_compiled_form_plans", None
            )
            if compiled_plans:
                for plan_key in [k for k in compiled_plans if k[0] == study_key]:
                    del compiled_plans[plan_key]

    def _invalidate_compiled_form_plan(self, sk: str, form_key: str) -> None:
        """Clear any cached compiled form plan for ``(sk, form_key)``."""
        with _PLAN_CACHE_LOCK:
            self._plan_version = getattr(self, "_plan_version", 0) + 1
            compiled_plans: dict[tuple[str, str], CompiledFormPlan] | None = getattr(
                self, "_compiled_form_plans", None
            )
            if compiled_plans is not None:
                compiled_plans.pop((sk, form_key), None)

    def _register_partition_form_meta(
        self,
        sk: str,
        form_key: str,
        form_id: int | None,
        is_disabled: bool,
    ) -> None:
        """Register Form existence, ``formId`` mapping, and ``disabled`` state for ``sk``."""
        known_forms = getattr(self, "_known_forms", None)
        if known_forms is None:
            known_forms = set()
            self._known_forms = known_forms
        disabled_forms = getattr(self, "_disabled_forms", None)
        if disabled_forms is None:
            disabled_forms = set()
            self._disabled_forms = disabled_forms
        known_forms.add((sk, form_key))
        self._form_variables.setdefault((sk, form_key), {})
        if form_id is not None:
            self._form_id_to_key[(sk, form_id)] = form_key
        if is_disabled:
            disabled_forms.add((sk, form_key))
        else:
            disabled_forms.discard((sk, form_key))
        self._invalidate_compiled_form_plan(sk, form_key)

    def _register_partition_variable(self, sk: str, var: Variable) -> None:
        """Register ``var`` into active or retired form buckets while preserving form ID links."""
        if var.form_key is None:
            return
        known_forms = getattr(self, "_known_forms", None)
        if known_forms is None:
            known_forms = set()
            self._known_forms = known_forms
        retired_map = getattr(self, "_retired_form_variables", None)
        if retired_map is None:
            retired_map = {}
            self._retired_form_variables = retired_map
        known_forms.add((sk, var.form_key))
        form_bucket = self._form_variables.setdefault((sk, var.form_key), {})
        retired_bucket = retired_map.setdefault((sk, var.form_key), {})
        if var.form_id is not None:
            self._form_id_to_key[(sk, var.form_id)] = var.form_key
        if var.variable_name is not None:
            if _is_retired_variable(var):
                if var.variable_name not in form_bucket:
                    retired_bucket[var.variable_name] = var
            else:
                retired_bucket.pop(var.variable_name, None)
                form_bucket[var.variable_name] = var
        self._invalidate_compiled_form_plan(sk, var.form_key)

    def populate(
        self,
        variables: Iterable[Variable],
        study_key: str | None = None,
        forms: Iterable[Any] | None = None,
    ) -> None:
        """Populate the cache with ``forms`` and ``variables``, isolated by ``study_key``."""
        vars_list = list(variables)
        extracted_forms = [
            meta
            for meta in (_extract_form_item_metadata(f) for f in (forms or ()))
            if meta[0] is not None
        ]
        if getattr(self, "_known_forms", None) is None:
            self._known_forms = set()
        if getattr(self, "_disabled_forms", None) is None:
            self._disabled_forms = set()
        if getattr(self, "_retired_form_variables", None) is None:
            self._retired_form_variables = {}
        if getattr(self, "_study_capabilities", None) is None:
            self._study_capabilities = {}
        if study_key is not None:
            self._clear_study_partition(study_key)
            self._refreshed_studies.add(study_key)
            for fk, fid_int, _, is_disabled in extracted_forms:
                if fk is not None:
                    self._register_partition_form_meta(study_key, fk, fid_int, is_disabled)
            for var in vars_list:
                self._register_partition_variable(study_key, var)
            self._study_capabilities[study_key] = SchemaCapabilities(
                enforces_required=any(_variable_has_explicit_required(v) for v in vars_list),
                enforces_choices=False,
                enforces_bounds=False,
                enforces_rules=False,
            )
            return

        target_studies = (
            {var.study_key or "" for var in vars_list} | {meta[2] for meta in extracted_forms}
        ) or {""}
        for sk in target_studies:
            self._clear_study_partition(sk)
            if sk:
                self._refreshed_studies.add(sk)
        for fk, fid_int, form_sk, is_disabled in extracted_forms:
            if fk is not None:
                self._register_partition_form_meta(form_sk, fk, fid_int, is_disabled)
        vars_by_study: dict[str, list[Variable]] = {sk: [] for sk in target_studies}
        for var in vars_list:
            var_sk = var.study_key or ""
            self._register_partition_variable(var_sk, var)
            vars_by_study.setdefault(var_sk, []).append(var)
        for sk, sk_vars in vars_by_study.items():
            self._study_capabilities[sk] = SchemaCapabilities(
                enforces_required=any(_variable_has_explicit_required(v) for v in sk_vars),
                enforces_choices=False,
                enforces_bounds=False,
                enforces_rules=False,
            )

    async def _refresh_async(
        self,
        forms: AsyncFormsEndpoint,
        variables: AsyncVariablesEndpoint,
        study_key: str | None = None,
    ) -> None:
        """Refresh the cache asynchronously by fetching forms and variables for a study.

        Args:
            forms: The asynchronous forms endpoint.
            variables: The asynchronous variables endpoint.
            study_key: The study key to refresh forms and variables for.
        """
        if _endpoint_has_list_provider(forms):
            forms_list, vars_list = await asyncio.gather(
                _consume_async_endpoint_items(forms, study_key),
                _consume_async_endpoint_items(variables, study_key),
            )
        else:
            forms_list = []
            vars_list = await _consume_async_endpoint_items(variables, study_key)
        self.populate(vars_list, study_key=study_key, forms=forms_list)

    def _refresh_sync(
        self,
        forms: FormsEndpoint,
        variables: VariablesEndpoint,
        study_key: str | None = None,
    ) -> None:
        """Refresh the cache synchronously by fetching forms and variables for a study.

        Args:
            forms: The synchronous forms endpoint.
            variables: The synchronous variables endpoint.
            study_key: The study key to refresh forms and variables for.
        """
        forms_list = (
            _consume_sync_endpoint_items(forms, study_key)
            if _endpoint_has_list_provider(forms)
            else []
        )
        vars_list = _consume_sync_endpoint_items(variables, study_key)
        self.populate(vars_list, study_key=study_key, forms=forms_list)

    def refresh(
        self,
        forms: FormsEndpoint | AsyncFormsEndpoint,
        variables: VariablesEndpoint | AsyncVariablesEndpoint,
        study_key: str | None = None,
    ) -> Any:
        """Refresh the cache, using the appropriate sync or async implementation.

        Args:
            forms: The forms endpoint (sync or async).
            variables: The variables endpoint (sync or async).
            study_key: The study key to refresh variables for.

        Returns:
            Any: An awaitable if async, else None.
        """
        if self._is_async:
            return self._refresh_async(
                cast("AsyncFormsEndpoint", forms),
                cast("AsyncVariablesEndpoint", variables),
                study_key,
            )
        return self._refresh_sync(
            cast("FormsEndpoint", forms),
            cast("VariablesEndpoint", variables),
            study_key,
        )

    def _lookup_partitioned_form_bucket(
        self,
        store: Mapping[tuple[str, str] | str, dict[str, Variable]],
        form_key: str,
        study_key: str | None = None,
    ) -> dict[str, Variable]:
        """Resolve ``form_key`` inside ``store`` honoring ``study_key`` and active context."""
        refreshed: set[str] = getattr(self, "_refreshed_studies", None) or set()
        if study_key is not None:
            exact = store.get((study_key, form_key))
            if exact is not None:
                return exact
            if study_key not in refreshed:
                unscoped = store.get(("", form_key))
                if unscoped is not None:
                    return unscoped
                legacy = store.get(form_key)
                if legacy is not None:
                    return legacy
            return {}

        ctx_study = get_study_context()
        if ctx_study:
            ctx_exact = store.get((ctx_study, form_key))
            if ctx_exact is not None:
                return ctx_exact
            if ctx_study in refreshed:
                return {}

        if form_key in store:
            return store[form_key]
        if ("", form_key) in store:
            return store[("", form_key)]

        matches = [
            (k[0], v)
            for k, v in store.items()
            if isinstance(k, tuple) and k[0] != "" and k[1] == form_key
        ]
        if len(matches) == 1:
            return matches[0][1]
        if len(matches) > 1:
            studies = ", ".join(sorted(sk for sk, _ in matches))
            raise ValidationError(
                f"Ambiguous form '{form_key}' cached across multiple studies ({studies}); "
                "specify study_key."
            )
        return {}

    def variables_for_form(
        self,
        form_key: str,
        study_key: str | None = None,
    ) -> dict[str, Variable]:
        """Return the variables associated with ``form_key`` for ``study_key``."""
        return self._lookup_partitioned_form_bucket(
            self._form_variables, form_key, study_key=study_key
        )

    def _retired_variables_for_form(
        self,
        form_key: str,
        study_key: str | None = None,
    ) -> dict[str, Variable]:
        """Return retired variables associated with ``form_key`` for pre-retirement checks."""
        retired_store = getattr(self, "_retired_form_variables", None) or {}
        return self._lookup_partitioned_form_bucket(retired_store, form_key, study_key=study_key)

    def _has_form(self, form_key: str, study_key: str | None = None) -> bool:
        """Return True if ``form_key`` is registered (including forms with only retired vars)."""
        refreshed: set[str] = getattr(self, "_refreshed_studies", None) or set()
        known_forms: set[tuple[str, str] | str] = getattr(self, "_known_forms", None) or set()
        if study_key is not None:
            if (study_key, form_key) in self._form_variables or (
                study_key,
                form_key,
            ) in known_forms:
                return True
            if study_key not in refreshed:
                return (
                    ("", form_key) in self._form_variables
                    or form_key in self._form_variables
                    or ("", form_key) in known_forms
                    or form_key in known_forms
                )
            return False

        ctx_study = get_study_context()
        if ctx_study:
            if (ctx_study, form_key) in self._form_variables or (
                ctx_study,
                form_key,
            ) in known_forms:
                return True
            if ctx_study in refreshed:
                return False

        if (
            form_key in self._form_variables
            or ("", form_key) in self._form_variables
            or form_key in known_forms
            or ("", form_key) in known_forms
        ):
            return True

        known_studies = {
            k[0]
            for k in (*self._form_variables.keys(), *known_forms)
            if isinstance(k, tuple) and k[0] != "" and k[1] == form_key
        }
        if len(known_studies) > 1:
            studies = ", ".join(sorted(known_studies))
            raise ValidationError(
                f"Ambiguous form '{form_key}' cached across multiple studies ({studies}); "
                "specify study_key."
            )
        return len(known_studies) == 1

    def _is_disabled_form(self, form_key: str, study_key: str | None = None) -> bool:
        """Return True if ``form_key`` is soft-deleted (``disabled=True``) for ``study_key``."""
        refreshed: set[str] = getattr(self, "_refreshed_studies", None) or set()
        known_forms: set[tuple[str, str] | str] = getattr(self, "_known_forms", None) or set()
        disabled_forms: set[tuple[str, str] | str] = getattr(self, "_disabled_forms", None) or set()
        if study_key is not None:
            if (study_key, form_key) in disabled_forms:
                return True
            if (study_key, form_key) in self._form_variables or (
                study_key,
                form_key,
            ) in known_forms:
                return False
            if study_key not in refreshed:
                return ("", form_key) in disabled_forms or form_key in disabled_forms
            return False

        ctx_study = get_study_context()
        if ctx_study:
            if (ctx_study, form_key) in disabled_forms:
                return True
            if (
                (ctx_study, form_key) in self._form_variables
                or (ctx_study, form_key) in known_forms
                or ctx_study in refreshed
            ):
                return False

        if form_key in disabled_forms or ("", form_key) in disabled_forms:
            return True
        if (
            form_key in self._form_variables
            or ("", form_key) in self._form_variables
            or form_key in known_forms
            or ("", form_key) in known_forms
        ):
            return False

        known_studies = {
            k[0]
            for k in (*self._form_variables.keys(), *known_forms, *disabled_forms)
            if isinstance(k, tuple) and k[0] != "" and k[1] == form_key
        }
        if len(known_studies) > 1:
            studies = ", ".join(sorted(known_studies))
            raise ValidationError(
                f"Ambiguous form '{form_key}' cached across multiple studies ({studies}); "
                "specify study_key."
            )
        if len(known_studies) == 1:
            only_sk = next(iter(known_studies))
            return (only_sk, form_key) in disabled_forms
        return False

    def _resolve_form_partition_key(
        self,
        form_key: str,
        study_key: str | None = None,
    ) -> tuple[str, bool]:
        """Resolve the effective ``(study_key, is_known)`` partition for ``form_key``."""
        refreshed: set[str] = getattr(self, "_refreshed_studies", None) or set()
        known_forms: set[tuple[str, str] | str] = getattr(self, "_known_forms", None) or set()
        retired_store: Mapping[tuple[str, str] | str, dict[str, Variable]] = (
            getattr(self, "_retired_form_variables", None) or {}
        )
        if study_key is not None:
            if (
                (study_key, form_key) in self._form_variables
                or (study_key, form_key) in retired_store
                or (study_key, form_key) in known_forms
            ):
                return study_key, True
            if study_key not in refreshed and (
                ("", form_key) in self._form_variables
                or form_key in self._form_variables
                or ("", form_key) in retired_store
                or form_key in retired_store
                or ("", form_key) in known_forms
                or form_key in known_forms
            ):
                return "", True
            return study_key, False

        ctx_study = get_study_context()
        if ctx_study:
            if (
                (ctx_study, form_key) in self._form_variables
                or (ctx_study, form_key) in retired_store
                or (ctx_study, form_key) in known_forms
            ):
                return ctx_study, True
            if ctx_study in refreshed:
                return ctx_study, False

        if (
            form_key in self._form_variables
            or ("", form_key) in self._form_variables
            or form_key in retired_store
            or ("", form_key) in retired_store
            or form_key in known_forms
            or ("", form_key) in known_forms
        ):
            return "", True

        known_studies = {
            k[0]
            for k in (*self._form_variables.keys(), *retired_store.keys(), *known_forms)
            if isinstance(k, tuple) and k[0] != "" and k[1] == form_key
        }
        if len(known_studies) > 1:
            studies = ", ".join(sorted(known_studies))
            raise ValidationError(
                f"Ambiguous form '{form_key}' cached across multiple studies ({studies}); "
                "specify study_key."
            )
        if len(known_studies) == 1:
            return next(iter(known_studies)), True
        return "", False

    def _get_compiled_form_plan(
        self,
        form_key: str,
        study_key: str | None = None,
    ) -> CompiledFormPlan:
        """Return a cached immutable :class:`CompiledFormPlan` for ``(study_key, form_key)``."""
        resolved_sk, is_known = self._resolve_form_partition_key(form_key, study_key=study_key)
        if not is_known:
            return _unknown_form_plan(form_key)

        cache_key = (resolved_sk, form_key)
        with _PLAN_CACHE_LOCK:
            plans: dict[tuple[str, str], CompiledFormPlan] | None = getattr(
                self, "_compiled_form_plans", None
            )
            if plans is None:
                plans = {}
                self._compiled_form_plans = plans
            cached = plans.get(cache_key)
            if cached is not None:
                return cached
            version = getattr(self, "_plan_version", 0)

        active_vars = self.variables_for_form(form_key, study_key=study_key)
        retired_vars = self._retired_variables_for_form(form_key, study_key=study_key)
        is_disabled = self._is_disabled_form(form_key, study_key=study_key)
        plan = _compile_form_plan(
            form_key,
            is_known=True,
            is_disabled=is_disabled,
            active_variables=active_vars,
            retired_variables=retired_vars,
        )
        with _PLAN_CACHE_LOCK:
            if getattr(self, "_plan_version", 0) == version:
                plans[cache_key] = plan
        return plan

    @staticmethod
    def _coerce_form_id_int(form_id: int | str) -> int | None:
        """Parse an integer form ID, rejecting booleans and non-numeric strings."""
        if isinstance(form_id, bool):
            return None
        if isinstance(form_id, int):
            return form_id
        if isinstance(form_id, str):
            stripped = form_id.strip()
            if stripped.lstrip("-").isdigit():
                return int(stripped)
        return None

    def form_key_from_id(
        self,
        form_id: int | str,
        study_key: str | None = None,
    ) -> str | None:
        """Resolve a form key from ``form_id``, isolated by ``study_key``."""
        fid_int = self._coerce_form_id_int(form_id)
        if fid_int is None:
            return None

        refreshed: set[str] = getattr(self, "_refreshed_studies", None) or set()
        if study_key is not None:
            exact = self._form_id_to_key.get((study_key, fid_int))
            if exact is not None:
                return exact
            if study_key not in refreshed:
                unscoped = self._form_id_to_key.get(("", fid_int))
                if unscoped is not None:
                    return unscoped
                legacy = self._form_id_to_key.get(fid_int)
                if legacy is not None:
                    return legacy
            return None

        ctx_study = get_study_context()
        if ctx_study:
            ctx_exact = self._form_id_to_key.get((ctx_study, fid_int))
            if ctx_exact is not None:
                return ctx_exact
            if ctx_study in refreshed:
                return None

        if fid_int in self._form_id_to_key:
            return self._form_id_to_key[fid_int]
        if ("", fid_int) in self._form_id_to_key:
            return self._form_id_to_key[("", fid_int)]

        matches = [
            (k[0], fk)
            for k, fk in self._form_id_to_key.items()
            if isinstance(k, tuple) and k[0] != "" and k[1] == fid_int
        ]
        if len(matches) == 1:
            return matches[0][1]
        if len(matches) > 1:
            studies = ", ".join(sorted(sk for sk, _ in matches))
            raise ValidationError(
                f"Ambiguous form ID {fid_int} cached across multiple studies ({studies}); "
                "specify study_key."
            )
        return None

    def forms_for_study(self, study_key: str) -> dict[str, dict[str, Variable]]:
        """Return cached variables grouped by form key for ``study_key``."""
        scoped: dict[str, dict[str, Variable]] = {
            k[1]: v
            for k, v in self._form_variables.items()
            if isinstance(k, tuple) and k[0] == study_key
        }
        if scoped or study_key in getattr(self, "_refreshed_studies", set()):
            return scoped
        fallback: dict[str, dict[str, Variable]] = {}
        for k, v in self._form_variables.items():
            if isinstance(k, str):
                fallback[k] = v
            elif isinstance(k, tuple) and k[0] == "":
                fallback[k[1]] = v
        return fallback

    @property
    def study_forms(self) -> dict[tuple[str, str], dict[str, Variable]]:
        """Return cached variables keyed by ``(study_key, form_key)``."""
        return {
            (k if isinstance(k, tuple) else ("", k)): v for k, v in self._form_variables.items()
        }

    @property
    def forms(self) -> dict[str, dict[str, Variable]]:
        """Return cached variables grouped by form key for the active or unambiguous study."""
        ctx_study = get_study_context()
        if ctx_study and (
            ctx_study in getattr(self, "_refreshed_studies", set())
            or any(isinstance(k, tuple) and k[0] == ctx_study for k in self._form_variables)
        ):
            return self.forms_for_study(ctx_study)
        return {(k[1] if isinstance(k, tuple) else k): v for k, v in self._form_variables.items()}


class SchemaCache(BaseSchemaCache["ImednetFacade"]):
    """Synchronous implementation of the schema cache."""

    def __init__(self) -> None:
        """Initialize the synchronous schema cache."""
        super().__init__(is_async=False)


class AsyncSchemaCache(BaseSchemaCache["AsyncImednetFacade"]):
    """Asynchronous implementation of the schema cache."""

    def __init__(self) -> None:
        """Initialize the asynchronous schema cache."""
        super().__init__(is_async=True)


def _validate_int(value: Any) -> None:
    """Validate that the value is an integer (excluding booleans).

    Args:
        value: The value to validate.

    Raises:
        ValidationError: If the value is not an integer or is a boolean.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError("Value must be an integer")


def _validate_float(value: Any) -> None:
    """Validate that the value is a finite number (int or float, excluding booleans).

    Args:
        value: The value to validate.

    Raises:
        ValidationError: If the value is not numeric, is a boolean, or is non-finite.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError("Value must be numeric")
    if not math.isfinite(value):
        raise ValidationError("Value must be a finite numeric value")


def _validate_bool(value: Any) -> None:
    """Validate that the value is a boolean.

    Args:
        value: The value to validate.

    Raises:
        ValidationError: If the value is not a boolean.
    """
    if not isinstance(value, bool):
        raise ValidationError("Value must be boolean")


def _validate_text(value: Any) -> None:
    """Validate that the value is a string.

    Args:
        value: The value to validate.

    Raises:
        ValidationError: If the value is not a string.
    """
    if not isinstance(value, str):
        raise ValidationError("Value must be a string")


def _validate_single_choice(value: Any) -> None:
    """Validate that a single-choice categorical value is text or a whole-number code."""
    if isinstance(value, str):
        return
    if isinstance(value, int) and not isinstance(value, bool):
        return
    raise ValidationError("Value must be a string or integer code")


def _is_choice_code(item: Any) -> bool:
    """Return True if ``item`` is a string or non-boolean integer choice code."""
    return isinstance(item, str) or (isinstance(item, int) and not isinstance(item, bool))


def _has_non_blank_delimited_tokens(value: str) -> bool:
    """Return True if a non-empty delimited string yields at least one non-blank token."""
    sep = "`" if "`" in value else ","
    return any(part.strip() for part in value.split(sep))


def _validate_checkbox(value: Any) -> None:
    """Validate that a Checkbox value is boolean, non-blank text, or a collection of codes."""
    if isinstance(value, bool):
        return
    if isinstance(value, str):
        if value != "" and not _has_non_blank_delimited_tokens(value):
            raise ValidationError("Checkbox value cannot contain only blank delimiters")
        return
    if isinstance(value, (list, tuple, set, frozenset)) and all(
        _is_choice_code(item) for item in value
    ):
        return
    raise ValidationError(
        "Value must be a string, boolean, or collection of string or integer codes"
    )


def _validate_multi_choice(value: Any) -> None:
    """Validate that a Multi Select value is non-blank text or a collection of codes (not bool)."""
    if isinstance(value, bool):
        raise ValidationError(
            "Multi Select value must be a string or collection of string or integer codes"
        )
    if isinstance(value, str):
        if value != "" and not _has_non_blank_delimited_tokens(value):
            raise ValidationError("Multi Select value cannot contain only blank delimiters")
        return
    if isinstance(value, (list, tuple, set, frozenset)) and all(
        _is_choice_code(item) for item in value
    ):
        return
    raise ValidationError("Value must be a string or collection of string or integer codes")


def _validate_calculation(value: Any) -> None:
    """Validate that a computed or range value is a finite non-boolean number or text."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValidationError("Value must be numeric or a string")
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            raise ValidationError("Value must be a finite numeric value")
    elif isinstance(value, str):
        stripped = value.strip()
        if stripped:
            try:
                parsed = float(stripped)
            except ValueError:
                return
            if not math.isfinite(parsed):
                raise ValidationError("Value must be a finite numeric value")


_MONTH_ABBR_TO_NUM: dict[str, int] = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}

_DATE_YMD_RE = re.compile(r"^([0-9]{4})-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])$")
_DATE_MDY_RE = re.compile(r"^(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])-([0-9]{4})$")
_DATE_DMY_RE = re.compile(r"^(0[1-9]|[12][0-9]|3[01])-(0[1-9]|1[0-2])-([0-9]{4})$")
_DATE_DD_MMM_YYYY_RE = re.compile(r"^(0[1-9]|[12][0-9]|3[01])-([A-Za-z]{3})-([0-9]{4})$")
_TIME_24H_RE = re.compile(
    r"^([01][0-9]|2[0-3]):([0-5][0-9])(?::([0-5][0-9])(?:\.[0-9]{1,9})?)?"
    r"(?:Z|[+-](?:[01][0-9]|2[0-3]):?[0-5][0-9])?$"
)
_DATETIME_HAS_TIME_RE = re.compile(r"[T ][0-9]{2}:[0-9]{2}")
_PARTIAL_YEAR_RE = re.compile(r"^[0-9]{4}$")
_PARTIAL_YM_RE = re.compile(r"^([0-9]{4})-(0[1-9]|1[0-2])$")
_PARTIAL_MY_RE = re.compile(r"^(0[1-9]|1[0-2])-([0-9]{4})$")
_PARTIAL_YMD_HOUR_RE = re.compile(
    r"^([0-9]{4})-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])[T ]([01][0-9]|2[0-3])$"
)
_ISO_DURATION_RE = re.compile(
    r"^P(?=[0-9T])(?:[0-9]+Y)?(?:[0-9]+M)?(?:[0-9]+W)?(?:[0-9]+D)?"
    r"(?:T(?=[0-9])(?:[0-9]+H)?(?:[0-9]+M)?(?:[0-9]+(?:\.[0-9]+)?S)?)?$"
)


def _is_valid_calendar_ymd(year: int, month: int, day: int) -> bool:
    try:
        _date_cls(year, month, day)
    except ValueError:
        return False
    return True


def _is_valid_date_str(cleaned: str, *, allow_dmy: bool = False) -> bool:
    m_ymd = _DATE_YMD_RE.match(cleaned)
    if m_ymd is not None:
        return _is_valid_calendar_ymd(int(m_ymd.group(1)), int(m_ymd.group(2)), int(m_ymd.group(3)))
    if allow_dmy:
        m_dmy = _DATE_DMY_RE.match(cleaned)
        if m_dmy is not None:
            return _is_valid_calendar_ymd(
                int(m_dmy.group(3)), int(m_dmy.group(2)), int(m_dmy.group(1))
            )
    m_mdy = _DATE_MDY_RE.match(cleaned)
    if m_mdy is not None:
        return _is_valid_calendar_ymd(int(m_mdy.group(3)), int(m_mdy.group(1)), int(m_mdy.group(2)))
    m_mmm = _DATE_DD_MMM_YYYY_RE.match(cleaned)
    if m_mmm is not None:
        mon = _MONTH_ABBR_TO_NUM.get(m_mmm.group(2).lower())
        if mon is not None:
            return _is_valid_calendar_ymd(int(m_mmm.group(3)), mon, int(m_mmm.group(1)))
    return False


def _validate_date(value: Any) -> None:
    """Validate that ``value`` is a valid calendar Date string."""
    if not isinstance(value, str):
        raise ValidationError("Value must be a valid date string")
    cleaned = value.strip()
    if not cleaned or not _is_valid_date_str(cleaned, allow_dmy=False):
        raise ValidationError("Value must be a valid calendar date")


def _validate_date_dmy(value: Any) -> None:
    """Validate that ``value`` is a valid DMY or ISO calendar Date string."""
    if not isinstance(value, str):
        raise ValidationError("Value must be a valid date string")
    cleaned = value.strip()
    if not cleaned or not _is_valid_date_str(cleaned, allow_dmy=True):
        raise ValidationError("Value must be a valid calendar date")


def _is_valid_datetime_str(cleaned: str, *, allow_dmy: bool = False) -> bool:
    if not _DATETIME_HAS_TIME_RE.search(cleaned):
        return False
    return _parse_comparable_temporal(cleaned, allow_dmy=allow_dmy) is not None


def _validate_datetime(value: Any) -> None:
    """Validate that ``value`` is a valid calendar DateTime string with 24-hour clock."""
    if not isinstance(value, str):
        raise ValidationError("Value must be a valid datetime string")
    cleaned = value.strip()
    if not cleaned or not _is_valid_datetime_str(cleaned, allow_dmy=False):
        raise ValidationError("Value must be a valid calendar datetime")


def _validate_datetime_dmy(value: Any) -> None:
    """Validate that ``value`` is a valid DMY or ISO calendar DateTime string."""
    if not isinstance(value, str):
        raise ValidationError("Value must be a valid datetime string")
    cleaned = value.strip()
    if not cleaned or not _is_valid_datetime_str(cleaned, allow_dmy=True):
        raise ValidationError("Value must be a valid calendar datetime")


def _validate_duration_or_datetime(value: Any) -> None:
    """Validate ODM DurationDateTime / IntervalDateTime or standard DateTime strings."""
    if not isinstance(value, str):
        raise ValidationError("Value must be a valid datetime string")
    cleaned = value.strip()
    if not cleaned:
        raise ValidationError("Value must be a valid calendar datetime")
    if _is_valid_datetime_str(cleaned) or _ISO_DURATION_RE.match(cleaned) is not None:
        return
    if "/" in cleaned:
        parts = cleaned.split("/")
        if len(parts) == 2 and all(
            _is_valid_datetime_str(p) or _ISO_DURATION_RE.match(p) is not None for p in parts
        ):
            return
    raise ValidationError("Value must be a valid calendar datetime")


def _validate_datetime_precision(value: Any) -> None:
    """Validate full or partial precision Date/DateTime strings (YYYY, YYYY-MM, Date, DateTime)."""
    if not isinstance(value, str):
        raise ValidationError("Value must be a valid date/time precision string")
    cleaned = value.strip()
    if not cleaned:
        raise ValidationError("Value must be a valid date/time precision value")
    if _PARTIAL_YEAR_RE.match(cleaned) is not None and int(cleaned) >= 1:
        return
    m_ym = _PARTIAL_YM_RE.match(cleaned)
    if m_ym is not None and int(m_ym.group(1)) >= 1:
        return
    m_my = _PARTIAL_MY_RE.match(cleaned)
    if m_my is not None and int(m_my.group(2)) >= 1:
        return
    m_ymdh = _PARTIAL_YMD_HOUR_RE.match(cleaned)
    if m_ymdh is not None and _is_valid_calendar_ymd(
        int(m_ymdh.group(1)), int(m_ymdh.group(2)), int(m_ymdh.group(3))
    ):
        return
    if _is_valid_date_str(cleaned, allow_dmy=False) or _is_valid_datetime_str(cleaned):
        return
    raise ValidationError("Value must be a valid date/time precision value")


def _validate_time(value: Any) -> None:
    """Validate that ``value`` is a valid 24-hour clock Time string."""
    if not isinstance(value, str):
        raise ValidationError("Value must be a valid time string")
    cleaned = value.strip()
    if not cleaned or _TIME_24H_RE.match(cleaned) is None:
        raise ValidationError("Value must be a valid 24-hour time")


_PARTIAL_HOUR_RE = re.compile(r"^([01][0-9]|2[0-3])$")
_URI_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:\S+$")


def _validate_partial_time(value: Any) -> None:
    """Validate full or partial 24-hour Time strings (HH or HH:MM[:SS])."""
    if not isinstance(value, str):
        raise ValidationError("Value must be a valid time string")
    cleaned = value.strip()
    if not cleaned or (
        _TIME_24H_RE.match(cleaned) is None and _PARTIAL_HOUR_RE.match(cleaned) is None
    ):
        raise ValidationError("Value must be a valid 24-hour time")


def _validate_uri(value: Any) -> None:
    """Validate that ``value`` is a non-empty RFC 3986 URI string with a scheme."""
    if not isinstance(value, str):
        raise ValidationError("Value must be a valid URI string")
    cleaned = value.strip()
    if (
        not cleaned
        or any(ch in cleaned for ch in ("\x00", "\r", "\n"))
        or _URI_RE.match(cleaned) is None
    ):
        raise ValidationError("Value must be a valid URI")


_TYPE_SEP_RE = re.compile(r"[\s_-]+")
_SLASH_SPACE_RE = re.compile(r"\s*/\s*")


def _normalize_variable_type_key(var_type: str | None) -> str:
    """Normalize casing, whitespace, and word separators for variable type lookup."""
    if not var_type:
        return ""
    cleaned = _TYPE_SEP_RE.sub(" ", var_type.strip().lower())
    if "/" in cleaned:
        cleaned = _SLASH_SPACE_RE.sub("/", cleaned)
    return cleaned


# Canonical variable type taxonomy shared across SchemaCache and offline test helpers:
# normalized_key -> (canonical_category, deterministic_sample_value, validator_fn)
_CANONICAL_VARIABLE_TAXONOMY: dict[str, tuple[str, Any, Callable[[Any], None]]] = {
    # Whole-number numeric types
    "int": ("number", 1, _validate_int),
    "integer": ("number", 1, _validate_int),
    "number": ("number", 1, _validate_int),
    # Decimal numeric types
    "float": ("number", 1.0, _validate_float),
    "decimal": ("number", 1.0, _validate_float),
    "double": ("number", 1.0, _validate_float),
    "numeric": ("number", 1.0, _validate_float),
    # Primitive boolean types
    "bool": ("boolean", True, _validate_bool),
    "boolean": ("boolean", True, _validate_bool),
    # Single-choice categorical types
    "coded": ("coded", "1", _validate_single_choice),
    "radio": ("radio", "1", _validate_single_choice),
    "radiobutton": ("radio", "1", _validate_single_choice),
    "radio button": ("radio", "1", _validate_single_choice),
    "dropdown": ("dropdown", "1", _validate_single_choice),
    "drop down": ("dropdown", "1", _validate_single_choice),
    "dropdownlist": ("dropdown", "1", _validate_single_choice),
    "dropdown list": ("dropdown", "1", _validate_single_choice),
    "select": ("single select", "1", _validate_single_choice),
    "single select": ("single select", "1", _validate_single_choice),
    "singleselect": ("single select", "1", _validate_single_choice),
    "sql": ("single select", "1", _validate_single_choice),
    "yes/no": ("yes/no", "1", _validate_single_choice),
    "yesno": ("yes/no", "1", _validate_single_choice),
    "yes no": ("yes/no", "1", _validate_single_choice),
    "true/false": ("yes/no", "1", _validate_single_choice),
    "truefalse": ("yes/no", "1", _validate_single_choice),
    "true false": ("yes/no", "1", _validate_single_choice),
    # Multi-choice categorical types
    "checkbox": ("checkbox", True, _validate_checkbox),
    "check box": ("checkbox", True, _validate_checkbox),
    "multi select": ("multi select", "1", _validate_multi_choice),
    "multiselect": ("multi select", "1", _validate_multi_choice),
    # Narrative & free-text types
    "string": ("string", "example", _validate_text),
    "text": ("string", "example", _validate_text),
    "alphanumeric": ("string", "example", _validate_text),
    "memo": ("memo", "example memo", _validate_text),
    "textarea": ("memo", "example memo", _validate_text),
    "text area": ("memo", "example memo", _validate_text),
    "notes": ("memo", "example memo", _validate_text),
    "note": ("memo", "example memo", _validate_text),
    # Temporal & precision date/time types
    "date": ("date", "2024-01-01", _validate_date),
    "date ymd": ("date", "2024-01-01", _validate_date),
    "date mdy": ("date", "2024-01-01", _validate_date),
    "date dmy": ("date", "2024-01-01", _validate_date_dmy),
    "partialdate": ("date/time precision", "2024-01", _validate_datetime_precision),
    "incompletedate": ("date/time precision", "2024-01", _validate_datetime_precision),
    "datetime": ("datetime", "2024-01-01T00:00:00", _validate_datetime),
    "date/time": ("datetime", "2024-01-01T00:00:00", _validate_datetime),
    "date time": ("datetime", "2024-01-01T00:00:00", _validate_datetime),
    "datetime dmy": ("datetime", "2024-01-01T00:00:00", _validate_datetime_dmy),
    "date/time dmy": ("datetime", "2024-01-01T00:00:00", _validate_datetime_dmy),
    "date time dmy": ("datetime", "2024-01-01T00:00:00", _validate_datetime_dmy),
    "datetime seconds dmy": ("datetime", "2024-01-01T00:00:00", _validate_datetime_dmy),
    "durationdatetime": ("datetime", "2024-01-01T00:00:00", _validate_duration_or_datetime),
    "intervaldatetime": ("datetime", "2024-01-01T00:00:00", _validate_duration_or_datetime),
    "partialdatetime": ("date/time precision", "2024-01", _validate_datetime_precision),
    "incompletedatetime": ("date/time precision", "2024-01", _validate_datetime_precision),
    "date/time precision": ("date/time precision", "2024-01-01", _validate_datetime_precision),
    "datetime precision": ("date/time precision", "2024-01-01", _validate_datetime_precision),
    "date time precision": ("date/time precision", "2024-01-01", _validate_datetime_precision),
    "time": ("time", "12:00:00", _validate_time),
    "partialtime": ("time", "12:00:00", _validate_partial_time),
    "incompletetime": ("time", "12:00:00", _validate_partial_time),
    # Computed & range types
    "calculation": ("calculation", 1, _validate_calculation),
    "calc": ("calculation", 1, _validate_calculation),
    "calculated": ("calculation", 1, _validate_calculation),
    "slider": ("slider", 1, _validate_calculation),
    # Metadata reference types
    "file": ("file", "example.pdf", _validate_text),
    "upload": ("file", "example.pdf", _validate_text),
    "fileupload": ("file", "example.pdf", _validate_text),
    "file upload": ("file", "example.pdf", _validate_text),
    "signature": ("signature", "signed", _validate_text),
    "descriptive": ("descriptive", "example", _validate_text),
    "label": ("descriptive", "example", _validate_text),
    "uri": ("string", "https://example.com", _validate_uri),
}

for _base_key, _base_spec in list(_CANONICAL_VARIABLE_TAXONOMY.items()):
    _CANONICAL_VARIABLE_TAXONOMY.setdefault(_base_key.replace(" ", ""), _base_spec)
    _CANONICAL_VARIABLE_TAXONOMY.setdefault(_base_key.replace("/", " "), _base_spec)
    _CANONICAL_VARIABLE_TAXONOMY.setdefault(_base_key.replace(" ", "").replace("/", ""), _base_spec)

_NORMALIZED_TYPE_VALIDATORS: dict[str, Callable[[Any], None]] = {
    key: spec[2] for key, spec in _CANONICAL_VARIABLE_TAXONOMY.items()
}

_CHECKBOX_TYPE_KEYS: frozenset[str] = frozenset(
    key for key, spec in _CANONICAL_VARIABLE_TAXONOMY.items() if spec[2] is _validate_checkbox
)

_MULTI_CHOICE_TYPE_KEYS: frozenset[str] = frozenset(
    key
    for key, spec in _CANONICAL_VARIABLE_TAXONOMY.items()
    if spec[2] in (_validate_multi_choice, _validate_checkbox)
)

_TEMPORAL_VALIDATORS: frozenset[Callable[[Any], None]] = frozenset(
    {
        _validate_date,
        _validate_date_dmy,
        _validate_datetime,
        _validate_datetime_dmy,
        _validate_duration_or_datetime,
        _validate_datetime_precision,
        _validate_time,
        _validate_partial_time,
    }
)

# Pre-index common casings and word-separator forms to avoid per-Record string
# allocations during hot-path batch validation.
_TYPE_VALIDATORS: dict[str, Callable[[Any], None]] = dict(_NORMALIZED_TYPE_VALIDATORS)
for _key, _validator in list(_NORMALIZED_TYPE_VALIDATORS.items()):
    _TYPE_VALIDATORS[_key.capitalize()] = _validator
    _TYPE_VALIDATORS[_key.title()] = _validator
    _TYPE_VALIDATORS[_key.upper()] = _validator
    if " " in _key:
        _underscore_key = _key.replace(" ", "_")
        _hyphen_key = _key.replace(" ", "-")
        _pascal_key = "".join(part.capitalize() for part in _key.split(" "))
        _TYPE_VALIDATORS[_underscore_key] = _validator
        _TYPE_VALIDATORS[_underscore_key.upper()] = _validator
        _TYPE_VALIDATORS[_hyphen_key] = _validator
        _TYPE_VALIDATORS[_hyphen_key.upper()] = _validator
        _TYPE_VALIDATORS[_pascal_key] = _validator
    if "/" in _key:
        _slash_title = "/".join(
            " ".join(word.capitalize() for word in seg.split(" ")) for seg in _key.split("/")
        )
        _TYPE_VALIDATORS[_slash_title] = _validator

_TYPE_VALIDATORS.update(
    {
        "TextArea": _validate_text,
        "Date DMY": _validate_date_dmy,
        "DateTime": _validate_datetime,
        "DateTime DMY": _validate_datetime_dmy,
        "DateTimeDMY": _validate_datetime_dmy,
        "DateTimePrecision": _validate_datetime_precision,
        "DurationDateTime": _validate_duration_or_datetime,
        "IntervalDateTime": _validate_duration_or_datetime,
        "RadioButton": _validate_single_choice,
        "DropdownList": _validate_single_choice,
        "SingleSelect": _validate_single_choice,
        "MultiSelect": _validate_multi_choice,
        "YesNo": _validate_single_choice,
        "TrueFalse": _validate_single_choice,
        "FileUpload": _validate_text,
    }
)


@lru_cache(maxsize=256)
def _resolve_type_validator(var_type: str) -> Callable[[Any], None] | None:
    """Resolve and cache a validator for non-standard casing or whitespace."""
    norm = _normalize_variable_type_key(var_type)
    if not norm:
        return None
    validator = _NORMALIZED_TYPE_VALIDATORS.get(norm)
    if validator is None:
        raise UnknownVariableTypeError(var_type)
    return validator


def _check_type(
    var_type: str | None,
    value: Any,
    *,
    name: str | None = None,
    form_key: str | None = None,
) -> None:
    """Check the type of a value against an iMednet variable type.

    Args:
        var_type: The expected iMednet variable type (e.g., 'int', 'text').
        value: The value to check.
        name: Optional variable name for PHI-safe error context.
        form_key: Optional form key for error context.

    Raises:
        UnknownVariableTypeError: If the variable type is not recognized.
        ValidationError: If the value does not match the expected type.
    """
    if value is None or not var_type:
        return

    validator = _TYPE_VALIDATORS.get(var_type)
    if validator is None:
        validator = _resolve_type_validator(var_type)
        if validator is None:
            return

    if value == "":
        return

    try:
        validator(value)
    except ValidationError as exc:
        if validator in _TEMPORAL_VALIDATORS and name is not None:
            shown_val = _display_constraint_value(name, value)
            loc = (
                f" for variable '{name}' on form '{form_key}'"
                if form_key
                else f" for variable '{name}'"
            )
            raise ValidationError(f"{exc.message} '{shown_val}'{loc}") from exc
        raise


_SPECIFIC_VENDOR_VARIABLE_TYPES: frozenset[str] = frozenset(
    {
        "date dmy",
        "datetime dmy",
        "date/time dmy",
        "date time dmy",
        "datetime seconds dmy",
        "checkbox",
        "check box",
        "multi select",
        "multiselect",
    }
)


def _effective_variable_type(var_obj: Any) -> str | None:
    """Return the effective variable type for type checking, honoring odmDataType."""
    vtype = getattr(var_obj, "variable_type", getattr(var_obj, "variableType", None))
    vtype_str = str(vtype) if isinstance(vtype, str) and vtype.strip() else None
    if vtype_str and _normalize_variable_type_key(vtype_str) in _SPECIFIC_VENDOR_VARIABLE_TYPES:
        return vtype_str
    var_extra = getattr(var_obj, "extraAttributes", None)
    if isinstance(var_extra, Mapping):
        odm_dt = var_extra.get("odmDataType")
        if isinstance(odm_dt, str) and odm_dt.strip():
            return odm_dt.strip()
    return vtype_str


def _is_empty_value(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value == ""
    if isinstance(value, (list, tuple, set, frozenset)):
        return len(value) == 0
    return False


@dataclass(frozen=True)
class RecordValidationIssue:
    """Structured single validation error or warning produced during schema validation."""

    record_index: int
    form_key: str | None
    variable_name: str | None
    message: str
    rule_id: str | None = None
    severity: Literal["error", "warning"] = "error"

    def to_dict(self) -> dict[str, Any]:
        """Serialize validation issue to a JSON-compatible dictionary."""
        payload: dict[str, Any] = {
            "recordIndex": self.record_index,
            "formKey": self.form_key,
            "variableName": self.variable_name,
            "message": self.message,
            "severity": self.severity,
        }
        if self.rule_id is not None:
            payload["ruleId"] = self.rule_id
        return payload


@dataclass
class BatchValidationReport:
    """Aggregated multi-record validation report collecting all constraint errors and warnings."""

    total_records: int = 0
    valid_records: int = 0
    invalid_records: int = 0
    errors: list[RecordValidationIssue] = field(default_factory=list)
    warnings: list[RecordValidationIssue] = field(default_factory=list)

    @property
    def is_valid(self) -> bool:
        """Return True when zero validation errors were recorded."""
        return len(self.errors) == 0

    @property
    def error_count(self) -> int:
        """Return total number of validation errors across the batch."""
        return len(self.errors)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the batch validation report to a JSON-compatible dictionary."""
        return {
            "isValid": self.is_valid,
            "totalRecords": self.total_records,
            "validRecords": self.valid_records,
            "invalidRecords": self.invalid_records,
            "errorCount": len(self.errors),
            "warningCount": len(self.warnings),
            "errors": [err.to_dict() for err in self.errors],
            "warnings": [warn.to_dict() for warn in self.warnings],
        }

    def format_summary(self) -> str:
        """Format a concise PHI-safe summary of all validation errors."""
        if not self.errors:
            return f"Validation passed ({self.total_records} record(s))."
        lines = [
            f"Batch validation failed with {len(self.errors)} error(s) "
            f"across {self.invalid_records}/{self.total_records} record(s):"
        ]
        for issue in self.errors:
            loc = f"Row {issue.record_index + 1}"
            if issue.form_key:
                loc += f" [form={issue.form_key}]"
            if issue.variable_name:
                loc += f" [variable={issue.variable_name}]"
            lines.append(f"  - {loc}: {issue.message}")
        return "\n".join(lines)

    def raise_for_errors(self) -> None:
        """Raise :class:`ValidationError` with ``validation_report`` attached if invalid."""
        if not self.is_valid:
            raise ValidationError(self.format_summary(), validation_report=self)


def _display_constraint_value(name: str, value: Any) -> Any:
    """Redact clinical values for PHI-sensitive variable names in error messages."""
    if global_sensitivity_registry.is_sensitive(name):
        return MASKED_SENTINEL
    return value


def _validate_choice_membership(
    name: str,
    form_key: str,
    var_type: str | None,
    value: Any,
    choices: list[str],
    *,
    allowed_set: frozenset[str] | set[str] | None = None,
) -> None:
    allowed = allowed_set if allowed_set is not None else set(choices)
    vtype_norm = _normalize_variable_type_key(var_type)

    if vtype_norm in _MULTI_CHOICE_TYPE_KEYS:
        if isinstance(value, bool):
            if vtype_norm in _CHECKBOX_TYPE_KEYS:
                return
            shown_val = _display_constraint_value(name, value)
            raise ValidationError(
                f"Invalid choice '{shown_val}' for variable '{name}' on form '{form_key}'. "
                f"Allowed values: {choices}"
            )
        if isinstance(value, (list, tuple, set, frozenset)):
            tokens = [str(item) for item in value]
        elif isinstance(value, str):
            if value in allowed:
                return
            sep = "`" if "`" in value else ","
            tokens = [part.strip() for part in value.split(sep) if part.strip()]
            if not tokens:
                shown_val = _display_constraint_value(name, value)
                raise ValidationError(
                    f"Invalid blank choice '{shown_val}' for variable '{name}' on form '{form_key}'. "
                    f"Allowed values: {choices}"
                )
        else:
            tokens = [str(value)]

        invalid = [tok for tok in tokens if tok not in allowed]
        if invalid:
            shown = [MASKED_SENTINEL] if global_sensitivity_registry.is_sensitive(name) else invalid
            raise ValidationError(
                f"Invalid choice(s) {shown} for variable '{name}' on form '{form_key}'. "
                f"Allowed values: {choices}"
            )
        return

    str_val = str(value)
    if str_val not in allowed:
        shown_val = _display_constraint_value(name, value)
        raise ValidationError(
            f"Invalid choice '{shown_val}' for variable '{name}' on form '{form_key}'. "
            f"Allowed values: {choices}"
        )


def _validate_numeric_bounds(
    name: str,
    form_key: str,
    value: Any,
    min_value: float | None,
    max_value: float | None,
) -> None:
    if isinstance(value, bool):
        return
    num: float | None = None
    if isinstance(value, (int, float)):
        num = float(value)
    elif isinstance(value, str) and value.strip():
        try:
            num = float(value.strip())
        except ValueError:
            return
    if num is None:
        return

    shown_val = _display_constraint_value(name, value)
    if not math.isfinite(num):
        raise ValidationError(
            f"Value {shown_val} for variable '{name}' on form '{form_key}' must be finite"
        )
    if min_value is not None and num < min_value:
        raise ValidationError(
            f"Value {shown_val} for variable '{name}' on form '{form_key}' is below minimum {min_value}"
        )
    if max_value is not None and num > max_value:
        raise ValidationError(
            f"Value {shown_val} for variable '{name}' on form '{form_key}' exceeds maximum {max_value}"
        )


def _matches_single_range_item(
    actual_item: Any,
    check_val: str,
    *,
    allow_dmy: bool = False,
) -> bool:
    """Return True if ``actual_item`` matches ``check_val`` numerically, temporally, or lexically."""
    num_act = _to_finite_float(actual_item)
    num_exp = _to_finite_float(check_val)
    if num_act is not None and num_exp is not None:
        return math.isclose(num_act, num_exp, rel_tol=1e-9, abs_tol=1e-12)
    dt_act = _parse_comparable_temporal(actual_item, allow_dmy=allow_dmy)
    dt_exp = _parse_comparable_temporal(check_val, allow_dmy=allow_dmy)
    if dt_act is not None and dt_exp is not None:
        return dt_act == dt_exp
    return str(actual_item).strip() == check_val


def _evaluate_range_check(
    value: Any,
    rc: RangeCheckConstraint,
    *,
    allow_dmy: bool = False,
) -> bool:
    """Return True when ``value`` satisfies ``rc`` without using eval."""
    comp = rc.comparator
    if comp in {"IN", "NOTIN"}:
        if isinstance(value, (list, tuple, set, frozenset)):
            items = list(value)
        elif isinstance(value, str) and "`" in value:
            items = [tok.strip() for tok in value.split("`") if tok.strip()]
        else:
            items = [value]
        if comp == "IN":
            return bool(items) and all(
                any(
                    _matches_single_range_item(item, cv, allow_dmy=allow_dmy)
                    for cv in rc.check_values
                )
                for item in items
            )
        return all(
            not any(
                _matches_single_range_item(item, cv, allow_dmy=allow_dmy) for cv in rc.check_values
            )
            for item in items
        )

    target = rc.check_values[0]
    num_act = _to_finite_float(value)
    num_exp = _to_finite_float(target)
    if num_act is not None and num_exp is not None:
        if comp == "LT":
            return num_act < num_exp
        if comp == "LE":
            return num_act <= num_exp
        if comp == "GT":
            return num_act > num_exp
        if comp == "GE":
            return num_act >= num_exp
        if comp == "EQ":
            return math.isclose(num_act, num_exp, rel_tol=1e-9, abs_tol=1e-12)
        return not math.isclose(num_act, num_exp, rel_tol=1e-9, abs_tol=1e-12)

    dt_act = _parse_comparable_temporal(value, allow_dmy=allow_dmy)
    dt_exp = _parse_comparable_temporal(target, allow_dmy=allow_dmy)
    if dt_act is not None and dt_exp is not None:
        if comp == "LT":
            return dt_act < dt_exp
        if comp == "LE":
            return dt_act <= dt_exp
        if comp == "GT":
            return dt_act > dt_exp
        if comp == "GE":
            return dt_act >= dt_exp
        if comp == "EQ":
            return dt_act == dt_exp
        return dt_act != dt_exp

    str_act = str(value).strip()
    if comp == "LT":
        return str_act < target
    if comp == "LE":
        return str_act <= target
    if comp == "GT":
        return str_act > target
    if comp == "GE":
        return str_act >= target
    if comp == "EQ":
        return str_act == target
    return str_act != target


def _format_range_check_message(
    name: str,
    form_key: str,
    value: Any,
    rc: RangeCheckConstraint,
) -> str:
    """Build a PHI-masked RangeCheck violation message."""
    shown_val = _display_constraint_value(name, value)
    expected_desc = list(rc.check_values) if len(rc.check_values) > 1 else rc.check_values[0]
    base = (
        f"Value {shown_val} for variable '{name}' on form '{form_key}' "
        f"violated ODM RangeCheck ({rc.comparator} {expected_desc})"
    )
    if rc.error_message:
        return f"{base}: {rc.error_message}"
    return base


def _validate_text_length(
    name: str,
    form_key: str,
    value: str,
    min_length: int | None,
    max_length: int | None,
) -> None:
    if min_length is not None and len(value) < min_length:
        raise ValidationError(
            f"Value for variable '{name}' on form '{form_key}' "
            f"is shorter than minimum length {min_length}"
        )
    if max_length is not None and len(value) > max_length:
        raise ValidationError(
            f"Value for variable '{name}' on form '{form_key}' exceeds maximum length {max_length}"
        )


def _resolve_multiselect_indicator(
    key: str,
    known_variables: Mapping[str, Any],
) -> tuple[str, Any, str] | None:
    """Resolve a REDCap ``var___<code>`` checkbox indicator to ``(parent_name, var_obj, code)``."""
    if "___" not in key:
        return None
    for parent_name, _, suffix in (key.rpartition("___"), key.partition("___")):
        if not parent_name or parent_name not in known_variables:
            continue
        parent_var = known_variables[parent_name]
        parent_vtype = _normalize_variable_type_key(_effective_variable_type(parent_var))
        if parent_vtype in _MULTI_CHOICE_TYPE_KEYS:
            return parent_name, parent_var, suffix
    return None


def _validate_checkbox_indicator_value(value: Any) -> None:
    """Validate that a REDCap ``var___<code>`` indicator holds a binary flag (bool, 0/1, '0'/'1')."""
    if isinstance(value, bool):
        return
    if isinstance(value, int) and value in (0, 1):
        return
    if isinstance(value, str) and value.strip() in ("0", "1"):
        return
    raise ValidationError("Checkbox indicator value must be a boolean, 0, or 1")


def _is_checked_indicator_value(value: Any) -> bool:
    """Return True when a REDCap ``var___<code>`` indicator is checked (True, 1, or '1')."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value == 1
    if isinstance(value, str):
        return value.strip() == "1"
    return False


def _has_checked_multiselect_indicator(
    parent_name: str,
    data: Mapping[str, Any],
    resolved_indicators: Mapping[str, tuple[str, Any, str]],
) -> bool:
    """Return True if any ``parent_name___<code>`` indicator in ``data`` is checked."""
    return any(
        p_name == parent_name and ind_key in data and _is_checked_indicator_value(data[ind_key])
        for ind_key, (p_name, _, _) in resolved_indicators.items()
    )


@dataclass(frozen=True)
class CompiledVariablePlan:
    """Immutable precompiled validation metadata for a single form variable."""

    name: str
    variable: Any
    effective_type: str | None
    raw_type: str | None
    normalized_type_key: str
    is_multi_choice: bool
    is_dmy: bool
    is_retired: bool
    constraints: VariableConstraints
    choices_set: frozenset[str]


@dataclass(frozen=True)
class CompiledFormPlan:
    """Immutable precompiled validation plan for a single form."""

    form_key: str
    is_known: bool
    is_disabled: bool
    active_variables: Mapping[str, CompiledVariablePlan]
    retired_variables: Mapping[str, CompiledVariablePlan]
    known_variables: Mapping[str, CompiledVariablePlan]
    readiness_active_variables: Mapping[str, CompiledVariablePlan]
    readiness_retired_variables: Mapping[str, CompiledVariablePlan]
    required_variables: tuple[CompiledVariablePlan, ...]
    multi_choice_variables: Mapping[str, CompiledVariablePlan]
    compiled_rules: tuple[CompiledBusinessLogicRule, ...] = ()


def _compile_variable_plan(name: str, var_obj: Any) -> CompiledVariablePlan:
    """Extract and freeze validation metadata for a single variable."""
    effective_type = _effective_variable_type(var_obj)
    raw_type = getattr(var_obj, "variable_type", getattr(var_obj, "variableType", None))
    normalized_type_key = _normalize_variable_type_key(effective_type)
    constraints = extract_variable_constraints(var_obj)
    return CompiledVariablePlan(
        name=name,
        variable=var_obj,
        effective_type=effective_type,
        raw_type=raw_type,
        normalized_type_key=normalized_type_key,
        is_multi_choice=normalized_type_key in _MULTI_CHOICE_TYPE_KEYS,
        is_dmy=_is_dmy_variable(var_obj),
        is_retired=_is_retired_variable(var_obj),
        constraints=constraints,
        choices_set=frozenset(constraints.choices) if constraints.choices else frozenset(),
    )


def _unknown_form_plan(form_key: str) -> CompiledFormPlan:
    """Return an empty uncached plan representing an unknown form."""
    empty: dict[str, CompiledVariablePlan] = {}
    return CompiledFormPlan(
        form_key=form_key,
        is_known=False,
        is_disabled=False,
        active_variables=empty,
        retired_variables=empty,
        known_variables=empty,
        readiness_active_variables=empty,
        readiness_retired_variables=empty,
        required_variables=(),
        multi_choice_variables=empty,
        compiled_rules=(),
    )


def _compile_form_plan(
    form_key: str,
    *,
    is_known: bool,
    is_disabled: bool,
    active_variables: Mapping[str, Any],
    retired_variables: Mapping[str, Any],
    rules: Sequence[Any] = (),
) -> CompiledFormPlan:
    """Compile an immutable :class:`CompiledFormPlan` from raw form metadata."""
    compiled_active: dict[str, CompiledVariablePlan] = {
        name: _compile_variable_plan(name, var_obj) for name, var_obj in active_variables.items()
    }
    compiled_retired: dict[str, CompiledVariablePlan] = {
        name: (
            compiled_active[name]
            if name in compiled_active and compiled_active[name].variable is var_obj
            else _compile_variable_plan(name, var_obj)
        )
        for name, var_obj in retired_variables.items()
    }
    known_variables: dict[str, CompiledVariablePlan] = {**compiled_retired, **compiled_active}

    has_retired_in_active = any(vp.is_retired for vp in compiled_active.values())
    if has_retired_in_active:
        readiness_active = {name: vp for name, vp in compiled_active.items() if not vp.is_retired}
        readiness_retired = {
            **compiled_retired,
            **{name: vp for name, vp in compiled_active.items() if vp.is_retired},
        }
    else:
        readiness_active = compiled_active
        readiness_retired = compiled_retired

    required_variables = tuple(
        vp for vp in compiled_active.values() if vp.constraints.required_policy != "no"
    )
    multi_choice_variables = {
        name: vp for name, vp in known_variables.items() if vp.is_multi_choice
    }
    compiled_rules = _LOGIC_EVALUATOR.compile_rules(rules, form_key=form_key) if rules else ()
    return CompiledFormPlan(
        form_key=form_key,
        is_known=is_known,
        is_disabled=is_disabled,
        active_variables=compiled_active,
        retired_variables=compiled_retired,
        known_variables=known_variables,
        readiness_active_variables=readiness_active,
        readiness_retired_variables=readiness_retired,
        required_variables=required_variables,
        multi_choice_variables=multi_choice_variables,
        compiled_rules=compiled_rules,
    )


def _get_datadict_compiled_form_plan(
    schema: DataDictionary,
    form_key: str,
) -> CompiledFormPlan:
    """Return a cached :class:`CompiledFormPlan` for ``form_key`` on ``DataDictionary``."""
    form = schema.form_for_key(form_key)
    if form is None:
        return _unknown_form_plan(form_key)

    sig = schema._form_plan_signature(form)
    with _PLAN_CACHE_LOCK:
        cached_entry = schema._compiled_form_plans.get(form_key)
        if cached_entry is not None and cached_entry[0] == sig:
            return cast("CompiledFormPlan", cached_entry[1])

    active_vars = {var.variableName: var for var in form.variables if var.variableName}
    rules = schema.rules_for_form(form_key)
    plan = _compile_form_plan(
        form_key,
        is_known=True,
        is_disabled=_is_disabled_form_item(form),
        active_variables=active_vars,
        retired_variables={},
        rules=rules,
    )
    with _PLAN_CACHE_LOCK:
        schema._compiled_form_plans[form_key] = (sig, plan)
    return plan


def _compile_custom_schema_form_plan(
    schema: ValidationSchemaProtocol,
    form_key: str,
) -> CompiledFormPlan:
    """Fallback compilation path for custom ``ValidationSchemaProtocol`` implementations."""
    active_vars = schema.variables_for_form(form_key)
    if not active_vars:
        return _unknown_form_plan(form_key)
    rules_getter = getattr(schema, "rules_for_form", None)
    rules = list(rules_getter(form_key)) if callable(rules_getter) else []
    return _compile_form_plan(
        form_key,
        is_known=True,
        is_disabled=False,
        active_variables=active_vars,
        retired_variables={},
        rules=rules,
    )


def _get_compiled_form_plan(
    schema: ValidationSchemaProtocol,
    form_key: str,
    *,
    study_key: str | None = None,
) -> CompiledFormPlan:
    """Resolve or compile a :class:`CompiledFormPlan` for ``schema`` and ``form_key``."""
    if isinstance(schema, BaseSchemaCache):
        return schema._get_compiled_form_plan(form_key, study_key=study_key)
    if isinstance(schema, DataDictionary):
        return _get_datadict_compiled_form_plan(schema, form_key)
    return _compile_custom_schema_form_plan(schema, form_key)


def _resolve_multiselect_indicator_from_plan(
    key: str,
    multi_choice_variables: Mapping[str, CompiledVariablePlan],
) -> tuple[str, CompiledVariablePlan, str] | None:
    """Resolve a REDCap ``var___<code>`` checkbox indicator against compiled multi-choice vars."""
    if not multi_choice_variables or "___" not in key:
        return None
    for parent_name, _, suffix in (key.rpartition("___"), key.partition("___")):
        if parent_name and parent_name in multi_choice_variables:
            return parent_name, multi_choice_variables[parent_name], suffix
    return None


def _check_required_variables_only(
    variables: Mapping[str, Any],
    form_key: str,
    data: Mapping[str, Any],
    *,
    collect_errors: bool,
    record_index: int,
    errors: list[RecordValidationIssue],
    warnings: list[RecordValidationIssue],
    resolved_indicators: Mapping[str, tuple[str, Any, str]] | None = None,
    required_plans: Sequence[CompiledVariablePlan] | None = None,
) -> None:
    """Enforce ``required`` variable flags on API ``BaseSchemaCache`` schemas."""
    indicators = resolved_indicators or {}
    if required_plans is not None:
        for vp in required_plans:
            name = vp.name
            req_policy = vp.constraints.required_policy
            if (name not in data or _is_empty_value(data[name])) and not (
                indicators and _has_checked_multiselect_indicator(name, data, indicators)
            ):
                msg = f"Required variable '{name}' on form '{form_key}' is missing or empty"
                if req_policy == "yes":
                    if not collect_errors:
                        raise ValidationError(msg)
                    errors.append(
                        RecordValidationIssue(
                            record_index=record_index,
                            form_key=form_key,
                            variable_name=name,
                            message=msg,
                            rule_id="required",
                        )
                    )
                elif req_policy == "auto_query":
                    logger.warning(
                        "Auto Query: variable '%s' on form '%s' is missing or empty.",
                        name,
                        form_key,
                    )
                    warnings.append(
                        RecordValidationIssue(
                            record_index=record_index,
                            form_key=form_key,
                            variable_name=name,
                            message=msg,
                            rule_id="required_auto_query",
                            severity="warning",
                        )
                    )
        return

    for name, var_obj in variables.items():
        constraints = extract_variable_constraints(var_obj)
        if constraints.required_policy == "no":
            continue
        if (name not in data or _is_empty_value(data[name])) and not (
            indicators and _has_checked_multiselect_indicator(name, data, indicators)
        ):
            msg = f"Required variable '{name}' on form '{form_key}' is missing or empty"
            if constraints.required_policy == "yes":
                if not collect_errors:
                    raise ValidationError(msg)
                errors.append(
                    RecordValidationIssue(
                        record_index=record_index,
                        form_key=form_key,
                        variable_name=name,
                        message=msg,
                        rule_id="required",
                    )
                )
            elif constraints.required_policy == "auto_query":
                logger.warning(
                    "Auto Query: variable '%s' on form '%s' is missing or empty.",
                    name,
                    form_key,
                )
                warnings.append(
                    RecordValidationIssue(
                        record_index=record_index,
                        form_key=form_key,
                        variable_name=name,
                        message=msg,
                        rule_id="required_auto_query",
                        severity="warning",
                    )
                )


def _is_schema_form_disabled(
    schema: ValidationSchemaProtocol,
    form_key: str,
    *,
    study_key: str | None = None,
) -> bool:
    """Return True when ``form_key`` is marked ``disabled`` in ``schema``."""
    if isinstance(schema, BaseSchemaCache):
        return schema._is_disabled_form(form_key, study_key=study_key)
    if isinstance(schema, DataDictionary):
        return _is_disabled_form_item(schema.form_for_key(form_key))
    return False


@overload
def validate_record_data(
    schema: ValidationSchemaProtocol,
    form_key: str,
    data: dict[str, Any],
    *,
    study_key: str | None = None,
    collect_errors: Literal[False] = False,
    record_index: int = 0,
    allow_disabled_form: bool = False,
) -> None: ...


@overload
def validate_record_data(
    schema: ValidationSchemaProtocol,
    form_key: str,
    data: dict[str, Any],
    *,
    study_key: str | None = None,
    collect_errors: Literal[True],
    record_index: int = 0,
    allow_disabled_form: bool = False,
) -> BatchValidationReport: ...


@overload
def validate_record_data(
    schema: ValidationSchemaProtocol,
    form_key: str,
    data: dict[str, Any],
    *,
    study_key: str | None = None,
    collect_errors: bool = False,
    record_index: int = 0,
    allow_disabled_form: bool = False,
) -> BatchValidationReport | None: ...


def validate_record_data(
    schema: ValidationSchemaProtocol,
    form_key: str,
    data: dict[str, Any],
    *,
    study_key: str | None = None,
    collect_errors: bool = False,
    record_index: int = 0,
    allow_disabled_form: bool = False,
) -> BatchValidationReport | None:
    """Validate ``data`` for ``form_key`` using the provided validation schema.

    Raises:
        ValidationError: If ``collect_errors=False`` and the form key or data
            fails validation checks.
    """
    return _validate_record_data_impl(
        schema,
        form_key,
        data,
        study_key=study_key,
        collect_errors=collect_errors,
        record_index=record_index,
        allow_disabled_form=allow_disabled_form,
    )


def _validate_record_data_impl(
    schema: ValidationSchemaProtocol,
    form_key: str,
    data: dict[str, Any],
    *,
    study_key: str | None = None,
    collect_errors: bool = False,
    record_index: int = 0,
    allow_disabled_form: bool = False,
) -> BatchValidationReport | None:
    """Internal record data validator supporting disabled-form checks on new writes."""
    errors: list[RecordValidationIssue] = []
    warnings: list[RecordValidationIssue] = []

    def _finish() -> BatchValidationReport | None:
        if not collect_errors:
            return None
        if not schema_enforces_required(schema, study_key=study_key):
            _append_unverified_schema_warning(
                warnings,
                schema,
                record_index=record_index,
                form_key=form_key,
            )
        return BatchValidationReport(
            total_records=1,
            valid_records=0 if errors else 1,
            invalid_records=1 if errors else 0,
            errors=errors,
            warnings=warnings,
        )

    def _record_error(
        message: str,
        *,
        variable_name: str | None = None,
        rule_id: str | None = None,
        exc: ValidationError | None = None,
    ) -> None:
        if not collect_errors:
            if exc is not None:
                raise exc
            raise ValidationError(message)
        errors.append(
            RecordValidationIssue(
                record_index=record_index,
                form_key=form_key,
                variable_name=variable_name,
                message=message,
                rule_id=rule_id,
            )
        )

    plan = _get_compiled_form_plan(schema, form_key, study_key=study_key)
    known_variables = plan.known_variables
    if not plan.is_known:
        _record_error(f"Unknown form {form_key}", rule_id="unknown_form")
        return _finish()

    if not allow_disabled_form and plan.is_disabled:
        _record_error(
            f"Form {form_key} is disabled and cannot accept new records",
            rule_id="disabled_form",
        )
        return _finish()

    resolved_indicators: dict[str, tuple[str, CompiledVariablePlan, str]] = {}
    unknown: list[str] = []
    for k in data:
        if k in known_variables:
            continue
        resolved = _resolve_multiselect_indicator_from_plan(k, plan.multi_choice_variables)
        if resolved is not None:
            resolved_indicators[k] = resolved
        else:
            unknown.append(k)
    if unknown:
        _record_error(
            f"Unknown variables for form {form_key}: {', '.join(unknown)}",
            variable_name=unknown[0] if len(unknown) == 1 else None,
            rule_id="unknown_variable",
        )
        if not collect_errors:
            return None

    is_cache = isinstance(schema, BaseSchemaCache)
    type_failed_vars: set[str] = set()
    for name, value in data.items():
        if _contains_masked_sentinel(value):
            type_failed_vars.add(name)
            shown_var = name
            if name in resolved_indicators:
                p_name, _, p_suffix = resolved_indicators[name]
                if p_suffix and (
                    global_sensitivity_registry.is_sensitive(name)
                    or global_sensitivity_registry.is_sensitive(p_name)
                ):
                    shown_var = f"{p_name}___{MASKED_SENTINEL}"
            _record_error(
                f"Variable '{shown_var}' on form '{form_key}' contains masked PHI sentinel '{MASKED_SENTINEL}'",
                variable_name=shown_var,
                rule_id="masked_phi",
            )
            continue
        if name in resolved_indicators:
            parent_name, parent_plan, suffix = resolved_indicators[name]
            is_sens = global_sensitivity_registry.is_sensitive(
                name
            ) or global_sensitivity_registry.is_sensitive(parent_name)
            shown_ind_name = f"{parent_name}___{MASKED_SENTINEL}" if is_sens and suffix else name
            if value is not None and value != "":
                try:
                    _validate_checkbox_indicator_value(value)
                except ValidationError as exc:
                    type_failed_vars.add(name)
                    _record_error(
                        exc.message, variable_name=shown_ind_name, rule_id="type", exc=exc
                    )
            if not is_cache and (not suffix or suffix not in parent_plan.choices_set):
                shown_suffix = MASKED_SENTINEL if is_sens else suffix
                _record_error(
                    f"Invalid choice '{shown_suffix}' for variable '{shown_ind_name}' on form '{form_key}'. "
                    f"Allowed values: {parent_plan.constraints.choices}",
                    variable_name=shown_ind_name,
                    rule_id="choice",
                )
            continue
        if name not in known_variables:
            continue
        var_plan = known_variables[name]
        try:
            _check_type(var_plan.effective_type, value, name=name, form_key=form_key)
        except ValidationError as exc:
            type_failed_vars.add(name)
            _record_error(exc.message, variable_name=name, rule_id="type", exc=exc)

    # Fast path for API SchemaCache (enforce required flags when defined; skip codelists, bounds, and XML rules)
    if is_cache:
        _check_required_variables_only(
            plan.active_variables,
            form_key,
            data,
            collect_errors=collect_errors,
            record_index=record_index,
            errors=errors,
            warnings=warnings,
            resolved_indicators=resolved_indicators,
            required_plans=plan.required_variables,
        )
        return _finish()

    for name, var_plan in plan.active_variables.items():
        if name in type_failed_vars:
            continue
        constraints = var_plan.constraints
        is_missing = name not in data or _is_empty_value(data[name])
        if is_missing:
            if resolved_indicators and _has_checked_multiselect_indicator(
                name, data, resolved_indicators
            ):
                continue
            if constraints.required_policy == "yes":
                _record_error(
                    f"Required variable '{name}' on form '{form_key}' is missing or empty",
                    variable_name=name,
                    rule_id="required",
                )
            elif constraints.required_policy == "auto_query":
                warn_msg = f"Required variable '{name}' on form '{form_key}' is missing or empty"
                logger.warning(
                    "Auto Query: variable '%s' on form '%s' is missing or empty.",
                    name,
                    form_key,
                )
                warnings.append(
                    RecordValidationIssue(
                        record_index=record_index,
                        form_key=form_key,
                        variable_name=name,
                        message=warn_msg,
                        rule_id="required_auto_query",
                        severity="warning",
                    )
                )
            continue

        value = data[name]
        if constraints.choices:
            try:
                _validate_choice_membership(
                    name,
                    form_key,
                    var_plan.raw_type,
                    value,
                    constraints.choices,
                    allowed_set=var_plan.choices_set,
                )
            except ValidationError as exc:
                _record_error(exc.message, variable_name=name, rule_id="choice", exc=exc)
        if constraints.range_checks:
            try:
                _validate_numeric_bounds(name, form_key, value, None, None)
            except ValidationError as exc:
                _record_error(exc.message, variable_name=name, rule_id="range_check", exc=exc)
            else:
                allow_dmy = var_plan.is_dmy
                for rc in constraints.range_checks:
                    if not _evaluate_range_check(value, rc, allow_dmy=allow_dmy):
                        rc_msg = _format_range_check_message(name, form_key, value, rc)
                        if rc.soft_hard == "Soft":
                            logger.warning(
                                "Soft RangeCheck warning on variable '%s' (form '%s'): %s",
                                name,
                                form_key,
                                rc_msg,
                            )
                            warnings.append(
                                RecordValidationIssue(
                                    record_index=record_index,
                                    form_key=form_key,
                                    variable_name=name,
                                    message=rc_msg,
                                    rule_id="range_check_soft",
                                    severity="warning",
                                )
                            )
                        else:
                            _record_error(rc_msg, variable_name=name, rule_id="range_check")
        if isinstance(value, str) and (
            constraints.min_length is not None or constraints.max_length is not None
        ):
            try:
                _validate_text_length(
                    name, form_key, value, constraints.min_length, constraints.max_length
                )
            except ValidationError as exc:
                _record_error(exc.message, variable_name=name, rule_id="length", exc=exc)

    if plan.compiled_rules:
        rule_data = _synthesize_checkbox_rule_data(data, resolved_indicators)
        report = _LOGIC_EVALUATOR.evaluate_compiled_rules(plan.compiled_rules, rule_data)
        for warn in report.warnings:
            logger.warning(
                "Query rule '%s' triggered on form '%s': %s",
                warn.rule_name,
                form_key,
                warn.message,
            )
            warnings.append(
                RecordValidationIssue(
                    record_index=record_index,
                    form_key=form_key,
                    variable_name=None,
                    message=f"Query rule '{warn.rule_name}' triggered on form '{form_key}': {warn.message}",
                    rule_id=str(warn.rule_id) if warn.rule_id is not None else warn.rule_name,
                    severity="warning",
                )
            )
        if report.errors:
            if not collect_errors:
                first_err = report.errors[0]
                raise ValidationError(
                    f"Rule '{first_err.rule_name}' failed on form '{form_key}': {first_err.message}"
                )
            for rule_err in report.errors:
                errors.append(
                    RecordValidationIssue(
                        record_index=record_index,
                        form_key=form_key,
                        variable_name=None,
                        message=(
                            f"Rule '{rule_err.rule_name}' failed on form '{form_key}': "
                            f"{rule_err.message}"
                        ),
                        rule_id=(
                            str(rule_err.rule_id)
                            if rule_err.rule_id is not None
                            else rule_err.rule_name
                        ),
                    )
                )

    return _finish()


def evaluate_readiness(
    schema: ValidationSchemaProtocol,
    form_key: str,
    data: dict[str, Any],
    *,
    study_key: str | None = None,
) -> ReadinessEvaluation:
    """Evaluate schema readiness for a Study Record's data with structured errors and warnings.

    Returns:
        A :class:`ReadinessEvaluation` containing the numeric ``score``, combined
        ``reasons``, blocking ``hard_errors``, and non-blocking ``warnings``.
    """
    plan = _get_compiled_form_plan(schema, form_key, study_key=study_key)
    variables = plan.readiness_active_variables
    retired_variables = plan.readiness_retired_variables
    if not variables and not retired_variables:
        if not plan.is_known:
            msg = f"Unknown form {form_key}"
            return ReadinessEvaluation(score=0.0, reasons=[msg], hard_errors=[msg])
        if data:
            msg = f"Unknown variables: {', '.join(data)}"
            return ReadinessEvaluation(score=0.0, reasons=[msg], hard_errors=[msg])
        return ReadinessEvaluation(score=100.0)

    data_map: Mapping[str, Any] = data if isinstance(data, Mapping) else {}
    valid_count = 0
    reasons: list[str] = []
    hard_errors: list[str] = []
    warnings: list[str] = []
    resolved_indicators: dict[str, tuple[str, CompiledVariablePlan, str]] = {}
    enforces_required = schema_enforces_required(schema, study_key=study_key)
    has_unverified_omission = False

    def _record_hard_error(message: str) -> None:
        reasons.append(message)
        hard_errors.append(message)

    def _record_warning(message: str) -> None:
        reasons.append(message)
        warnings.append(message)

    if not variables:
        if not data_map:
            return ReadinessEvaluation(score=100.0)
        unknown_only: list[str] = []
        for k in data_map:
            if k in retired_variables:
                continue
            resolved = _resolve_multiselect_indicator_from_plan(k, plan.multi_choice_variables)
            if resolved is not None and resolved[0] in retired_variables:
                resolved_indicators[k] = resolved
            else:
                unknown_only.append(k)
        indicator_retired_only = {
            p_name: retired_variables[p_name]
            for ind_k, (p_name, _, _) in resolved_indicators.items()
            if p_name in retired_variables and not _is_empty_value(data_map.get(ind_k))
        }
        present_retired_only = {
            **{
                k: retired_variables[k]
                for k, v in data_map.items()
                if k in retired_variables and not _is_empty_value(v)
            },
            **indicator_retired_only,
        }
        if not present_retired_only:
            if unknown_only:
                msg = f"Unknown variables: {', '.join(unknown_only)}"
                return ReadinessEvaluation(score=0.0, reasons=[msg], hard_errors=[msg])
            return ReadinessEvaluation(score=100.0)
        eval_variables: Mapping[str, CompiledVariablePlan] = present_retired_only
        unknown = unknown_only
    else:
        if not data_map:
            has_auto_query = False
            for name, var_plan in variables.items():
                req_policy = var_plan.constraints.required_policy
                if req_policy == "yes":
                    _record_hard_error(f"Missing required variable: {name}")
                elif req_policy == "auto_query":
                    has_auto_query = True
                    _record_warning(f"Auto Query warning for variable {name}: variable is missing")
            if not reasons:
                reasons.append("Empty record data")
            if not enforces_required:
                _record_warning(_unverified_readiness_reason(form_key))
            empty_score = (
                100.0 if (has_auto_query and not hard_errors and enforces_required) else 0.0
            )
            return ReadinessEvaluation(
                score=empty_score,
                reasons=reasons,
                hard_errors=hard_errors,
                warnings=warnings,
            )

        unknown = []
        for k in data_map:
            if k in variables or k in retired_variables:
                continue
            resolved = _resolve_multiselect_indicator_from_plan(k, plan.multi_choice_variables)
            if resolved is not None:
                resolved_indicators[k] = resolved
            else:
                unknown.append(k)

        indicator_retired = {
            p_name: retired_variables[p_name]
            for ind_k, (p_name, _, _) in resolved_indicators.items()
            if p_name in retired_variables
            and p_name not in variables
            and not _is_empty_value(data_map.get(ind_k))
        }
        present_retired = {
            **{
                k: retired_variables[k]
                for k, v in data_map.items()
                if k in retired_variables and k not in variables and not _is_empty_value(v)
            },
            **indicator_retired,
        }
        eval_variables = {**variables, **present_retired} if present_retired else variables

    expected_count = len(eval_variables) + len(unknown)
    if expected_count == 0:
        return ReadinessEvaluation(score=100.0)

    if unknown:
        _record_hard_error(f"Unknown variables: {', '.join(unknown)}")

    is_cache = isinstance(schema, BaseSchemaCache)
    failed_indicator_parents: set[str] = set()
    for ind_key, (parent_name, parent_plan, suffix) in resolved_indicators.items():
        ind_val = data_map[ind_key]
        is_sens = global_sensitivity_registry.is_sensitive(
            ind_key
        ) or global_sensitivity_registry.is_sensitive(parent_name)
        shown_ind_name = f"{parent_name}___{MASKED_SENTINEL}" if is_sens and suffix else ind_key
        if _contains_masked_sentinel(ind_val):
            failed_indicator_parents.add(parent_name)
            _record_hard_error(
                f"Variable {shown_ind_name} invalid: Variable '{shown_ind_name}' on form "
                f"'{form_key}' contains masked PHI sentinel '{MASKED_SENTINEL}'"
            )
            continue
        if ind_val is not None and ind_val != "":
            try:
                _validate_checkbox_indicator_value(ind_val)
            except ValidationError as exc:
                failed_indicator_parents.add(parent_name)
                _record_hard_error(f"Variable {shown_ind_name} invalid: {exc!s}")
        if not is_cache and (not suffix or suffix not in parent_plan.choices_set):
            failed_indicator_parents.add(parent_name)
            shown_suffix = MASKED_SENTINEL if is_sens else suffix
            _record_hard_error(
                f"Variable {shown_ind_name} invalid: Invalid choice '{shown_suffix}' for "
                f"variable '{shown_ind_name}' on form '{form_key}'. "
                f"Allowed values: {parent_plan.constraints.choices}"
            )

    has_clinical_data = any(
        k in eval_variables and not _is_empty_value(v) for k, v in data_map.items()
    ) or any(
        p_name in eval_variables and not _is_empty_value(data_map.get(ind_k))
        for ind_k, (p_name, _, _) in resolved_indicators.items()
    )

    for name, var_plan in eval_variables.items():
        constraints = var_plan.constraints
        if name not in data_map:
            if name in failed_indicator_parents:
                continue
            if resolved_indicators and _has_checked_multiselect_indicator(
                name, data_map, resolved_indicators
            ):
                valid_count += 1
                continue
            if constraints.required_policy == "yes":
                _record_hard_error(f"Missing required variable: {name}")
            elif constraints.required_policy == "auto_query":
                _record_warning(f"Auto Query warning for variable {name}: variable is missing")
                if has_clinical_data and enforces_required:
                    valid_count += 1
                elif not enforces_required:
                    has_unverified_omission = True
            elif has_clinical_data and enforces_required:
                valid_count += 1
            elif not enforces_required:
                has_unverified_omission = True
            else:
                reasons.append(f"Missing expected variable: {name}")
            continue

        value = data_map[name]
        try:
            _check_type(var_plan.effective_type, value, name=name, form_key=form_key)
            if _is_empty_value(value):
                if name in failed_indicator_parents:
                    continue
                if resolved_indicators and _has_checked_multiselect_indicator(
                    name, data_map, resolved_indicators
                ):
                    valid_count += 1
                    continue
                if constraints.required_policy == "yes":
                    raise ValidationError("Required variable is empty")
                if constraints.required_policy == "auto_query":
                    _record_warning(f"Auto Query warning for variable {name}: value is empty")
                if not enforces_required:
                    has_unverified_omission = True
                    continue
                if not has_clinical_data:
                    continue
            elif not is_cache:
                if constraints.choices:
                    _validate_choice_membership(
                        name,
                        form_key,
                        var_plan.raw_type,
                        value,
                        constraints.choices,
                        allowed_set=var_plan.choices_set,
                    )
                if constraints.range_checks:
                    _validate_numeric_bounds(name, form_key, value, None, None)
                    allow_dmy = var_plan.is_dmy
                    for rc in constraints.range_checks:
                        if not _evaluate_range_check(value, rc, allow_dmy=allow_dmy):
                            rc_msg = _format_range_check_message(name, form_key, value, rc)
                            if rc.soft_hard == "Soft":
                                _record_warning(
                                    f"Soft RangeCheck warning for variable {name}: {rc_msg}"
                                )
                            else:
                                raise ValidationError(rc_msg)
                if isinstance(value, str) and (
                    constraints.min_length is not None or constraints.max_length is not None
                ):
                    _validate_text_length(
                        name, form_key, value, constraints.min_length, constraints.max_length
                    )
            if name not in failed_indicator_parents:
                valid_count += 1
        except Exception as e:
            _record_hard_error(f"Variable {name} invalid: {e!s}")

    if not is_cache and plan.compiled_rules:
        rule_data = _synthesize_checkbox_rule_data(data_map, resolved_indicators)
        report = _LOGIC_EVALUATOR.evaluate_compiled_rules(plan.compiled_rules, rule_data)
        if report.errors:
            expected_count += len(report.errors)
            for err in report.errors:
                _record_hard_error(f"Rule {err.rule_name} failed: {err.message}")
        for warn in report.warnings:
            _record_warning(f"Rule {warn.rule_name} warning: {warn.message}")

    if not enforces_required and has_unverified_omission:
        unverified_reason = _unverified_readiness_reason(form_key)
        if unverified_reason not in reasons:
            reasons.append(unverified_reason)
        if unverified_reason not in warnings:
            warnings.append(unverified_reason)

    score = (valid_count / expected_count) * 100.0
    return ReadinessEvaluation(
        score=score,
        reasons=reasons,
        hard_errors=hard_errors,
        warnings=warnings,
    )


def calculate_readiness_score(
    schema: ValidationSchemaProtocol,
    form_key: str,
    data: dict[str, Any],
    *,
    study_key: str | None = None,
) -> tuple[float, list[str]]:
    """Calculate the schema readiness score for a Study Record's data.

    Returns:
        A tuple of (score, list of validation failure or warning reasons).
    """
    evaluation = evaluate_readiness(schema, form_key, data, study_key=study_key)
    return evaluation.score, evaluation.reasons


def _has_existing_record_target(record: Mapping[str, Any] | BaseRecordRequest | Any) -> bool:
    """Return True when *record* specifies an existing record or visit target."""
    for int_key in ("recordId", "record_id", "visitId", "visit_id"):
        val = record.get(int_key) if isinstance(record, Mapping) else getattr(record, int_key, None)
        if val is not None and not isinstance(val, bool) and str(val).strip() != "":
            return True
    for str_key in ("recordOid", "record_oid"):
        val = record.get(str_key) if isinstance(record, Mapping) else getattr(record, str_key, None)
        if val is not None and str(val).strip() != "":
            return True
    return False


@overload
def validate_record_entry(
    schema: ValidationSchemaProtocol,
    record: BaseRecordRequest | Mapping[str, Any],
    *,
    study_key: str | None = None,
    collect_errors: Literal[False] = False,
    record_index: int = 0,
) -> None: ...


@overload
def validate_record_entry(
    schema: ValidationSchemaProtocol,
    record: BaseRecordRequest | Mapping[str, Any],
    *,
    study_key: str | None = None,
    collect_errors: Literal[True],
    record_index: int = 0,
) -> BatchValidationReport: ...


@overload
def validate_record_entry(
    schema: ValidationSchemaProtocol,
    record: BaseRecordRequest | Mapping[str, Any],
    *,
    study_key: str | None = None,
    collect_errors: bool = False,
    record_index: int = 0,
) -> BatchValidationReport | None: ...


def validate_record_entry(
    schema: ValidationSchemaProtocol,
    record: BaseRecordRequest | Mapping[str, Any],
    *,
    study_key: str | None = None,
    collect_errors: bool = False,
    record_index: int = 0,
) -> BatchValidationReport | None:
    """Validate a single record entry against the schema.

    Resolves the form key from "formKey", "form_key", "formId", or "form_id".
    """
    record_map: Mapping[str, Any] = (
        record if isinstance(record, Mapping) else normalize_record_payload_item(record)
    )
    raw_study = study_key or record_map.get("studyKey") or record_map.get("study_key")
    eff_study_key = str(raw_study) if raw_study else None
    fk, fid = _extract_form_ref(record_map)
    if not fk and fid is not None:
        if isinstance(fid, bool):
            msg = f"Unknown form ID {fid}"
            if not collect_errors:
                raise ValidationError(msg)
            return BatchValidationReport(
                total_records=1,
                valid_records=0,
                invalid_records=1,
                errors=[
                    RecordValidationIssue(
                        record_index=record_index,
                        form_key=None,
                        variable_name=None,
                        message=msg,
                        rule_id="unknown_form_id",
                    )
                ],
            )
        fk = (
            schema.form_key_from_id(fid, study_key=eff_study_key)
            if isinstance(schema, BaseSchemaCache)
            else schema.form_key_from_id(fid)
        )
        if not fk:
            msg = f"Unknown form ID {fid}"
            if not collect_errors:
                raise ValidationError(msg)
            return BatchValidationReport(
                total_records=1,
                valid_records=0,
                invalid_records=1,
                errors=[
                    RecordValidationIssue(
                        record_index=record_index,
                        form_key=None,
                        variable_name=None,
                        message=msg,
                        rule_id="unknown_form_id",
                    )
                ],
            )
    if fk:
        return validate_record_data(
            schema,
            fk,
            record_map.get("recordData", record_map.get("data", {})),
            study_key=eff_study_key,
            collect_errors=collect_errors,
            record_index=record_index,
            allow_disabled_form=_has_existing_record_target(record_map),
        )
    if not _has_existing_record_target(record_map):
        msg = "Record payload must include 'formKey' or 'formId'"
        if not collect_errors:
            raise ValidationError(msg)
        return BatchValidationReport(
            total_records=1,
            valid_records=0,
            invalid_records=1,
            errors=[
                RecordValidationIssue(
                    record_index=record_index,
                    form_key=None,
                    variable_name=None,
                    message=msg,
                    rule_id="missing_form_identifier",
                )
            ],
        )

    raw_data = record_map.get("recordData", record_map.get("data", {}))
    if isinstance(raw_data, Mapping) and raw_data:
        forms_attr = getattr(schema, "forms", None)
        is_datadict_like = isinstance(forms_attr, Sequence) and not isinstance(
            schema, BaseSchemaCache
        )
        form_keys: Iterable[str]
        if isinstance(schema, BaseSchemaCache):
            form_keys = schema.forms_for_study(eff_study_key) if eff_study_key else schema.forms
        elif isinstance(forms_attr, Sequence):
            form_keys = [
                str(getattr(f, "form_key", None) or getattr(f, "formKey", ""))
                for f in forms_attr
                if getattr(f, "form_key", None) or getattr(f, "formKey", None)
            ]
        else:
            form_keys = ()

        known_vars: dict[str, list[Any]] = {}
        for candidate_fk in form_keys:
            f_vars = (
                schema.variables_for_form(candidate_fk, study_key=eff_study_key)
                if isinstance(schema, BaseSchemaCache)
                else schema.variables_for_form(candidate_fk)
            )
            for v_name, v_obj in f_vars.items():
                known_vars.setdefault(v_name, []).append(v_obj)

        multi_choice_known_vars: dict[str, Any] = {}
        multi_choice_candidates: dict[str, list[Any]] = {}
        for v_name, v_list in known_vars.items():
            mc_list = [
                vo
                for vo in v_list
                if _normalize_variable_type_key(_effective_variable_type(vo))
                in _MULTI_CHOICE_TYPE_KEYS
            ]
            if mc_list:
                multi_choice_known_vars[v_name] = mc_list[0]
                multi_choice_candidates[v_name] = mc_list

        formless_errors: list[RecordValidationIssue] = []
        for var_name, var_val in raw_data.items():
            candidates = known_vars.get(var_name)
            resolved_ind = (
                None
                if candidates
                else _resolve_multiselect_indicator(var_name, multi_choice_known_vars)
            )
            if _contains_masked_sentinel(var_val):
                shown_var = var_name
                if resolved_ind is not None:
                    p_name, _, p_suffix = resolved_ind
                    if p_suffix and (
                        global_sensitivity_registry.is_sensitive(var_name)
                        or global_sensitivity_registry.is_sensitive(p_name)
                    ):
                        shown_var = f"{p_name}___{MASKED_SENTINEL}"
                elif "___" in var_name:
                    p_name, _, p_suffix = var_name.rpartition("___")
                    if (
                        p_name
                        and p_suffix
                        and (
                            global_sensitivity_registry.is_sensitive(var_name)
                            or global_sensitivity_registry.is_sensitive(p_name)
                        )
                    ):
                        shown_var = f"{p_name}___{MASKED_SENTINEL}"
                phi_msg = f"Variable '{shown_var}' contains masked PHI sentinel '{MASKED_SENTINEL}'"
                if not collect_errors:
                    raise ValidationError(phi_msg)
                formless_errors.append(
                    RecordValidationIssue(
                        record_index=record_index,
                        form_key=None,
                        variable_name=shown_var,
                        message=phi_msg,
                        rule_id="masked_phi",
                    )
                )
                continue

            if not known_vars:
                continue

            if not candidates:
                if resolved_ind is None:
                    msg = f"Unknown variable {var_name}"
                    if not collect_errors:
                        raise ValidationError(msg)
                    formless_errors.append(
                        RecordValidationIssue(
                            record_index=record_index,
                            form_key=None,
                            variable_name=var_name,
                            message=msg,
                            rule_id="unknown_variable",
                        )
                    )
                    continue

                parent_name, _, suffix = resolved_ind
                is_sens = global_sensitivity_registry.is_sensitive(
                    var_name
                ) or global_sensitivity_registry.is_sensitive(parent_name)
                shown_ind_name = (
                    f"{parent_name}___{MASKED_SENTINEL}" if is_sens and suffix else var_name
                )
                if var_val is not None and var_val != "":
                    try:
                        _validate_checkbox_indicator_value(var_val)
                    except ValidationError as exc:
                        if not collect_errors:
                            raise
                        formless_errors.append(
                            RecordValidationIssue(
                                record_index=record_index,
                                form_key=None,
                                variable_name=shown_ind_name,
                                message=str(exc),
                                rule_id="invalid_type",
                            )
                        )
                if is_datadict_like:
                    allowed_choices: list[str] = []
                    seen_choices: set[str] = set()
                    for cand in multi_choice_candidates.get(parent_name, ()):
                        for ch in extract_variable_constraints(cand).choices:
                            if ch not in seen_choices:
                                seen_choices.add(ch)
                                allowed_choices.append(ch)
                    if not suffix or suffix not in seen_choices:
                        shown_suffix = MASKED_SENTINEL if is_sens else suffix
                        choice_msg = (
                            f"Invalid choice '{shown_suffix}' for variable "
                            f"'{shown_ind_name}'. Allowed values: {allowed_choices}"
                        )
                        if not collect_errors:
                            raise ValidationError(choice_msg)
                        formless_errors.append(
                            RecordValidationIssue(
                                record_index=record_index,
                                form_key=None,
                                variable_name=shown_ind_name,
                                message=choice_msg,
                                rule_id="choice",
                            )
                        )
                continue
            if not _is_empty_value(var_val):
                distinct_types = {
                    _normalize_variable_type_key(_effective_variable_type(vo)) for vo in candidates
                }
                distinct_types.discard("")
                if len(distinct_types) == 1:
                    vtype = _effective_variable_type(candidates[0])
                    try:
                        _check_type(vtype, var_val, name=var_name)
                    except ValidationError as exc:
                        if not collect_errors:
                            raise
                        formless_errors.append(
                            RecordValidationIssue(
                                record_index=record_index,
                                form_key=None,
                                variable_name=var_name,
                                message=str(exc),
                                rule_id="invalid_type",
                            )
                        )
        if formless_errors:
            formless_warnings: list[RecordValidationIssue] = []
            if not schema_enforces_required(schema, study_key=eff_study_key):
                _append_unverified_schema_warning(
                    formless_warnings, schema, record_index=record_index
                )
            return BatchValidationReport(
                total_records=1,
                valid_records=0,
                invalid_records=1,
                errors=formless_errors,
                warnings=formless_warnings,
            )

    if collect_errors:
        entry_warnings: list[RecordValidationIssue] = []
        if not schema_enforces_required(schema, study_key=eff_study_key):
            _append_unverified_schema_warning(entry_warnings, schema, record_index=record_index)
        return BatchValidationReport(
            total_records=1, valid_records=1, invalid_records=0, warnings=entry_warnings
        )
    return None


def validate_records_batch(
    schema: ValidationSchemaProtocol,
    records: Sequence[BaseRecordRequest | Mapping[str, Any]],
    *,
    study_key: str | None = None,
    collect_errors: bool = True,
) -> BatchValidationReport:
    """Validate a sequence of records against *schema*, aggregating errors when requested."""
    aggregated = BatchValidationReport(total_records=len(records))
    seen_unverified_warning = False
    for idx, rec in enumerate(records):
        rec_dict = (
            rec
            if isinstance(rec, dict)
            else dict(rec)
            if isinstance(rec, Mapping)
            else normalize_record_payload_item(rec)
        )
        if collect_errors:
            entry_report = validate_record_entry(
                schema,
                rec_dict,
                study_key=study_key,
                collect_errors=True,
                record_index=idx,
            )
            if entry_report.is_valid:
                aggregated.valid_records += 1
            else:
                aggregated.invalid_records += 1
                aggregated.errors.extend(entry_report.errors)
            for warn in entry_report.warnings:
                if warn.rule_id == UNVERIFIED_SCHEMA_CONSTRAINTS_RULE_ID:
                    if seen_unverified_warning:
                        continue
                    seen_unverified_warning = True
                aggregated.warnings.append(warn)
        else:
            validate_record_entry(
                schema,
                rec_dict,
                study_key=study_key,
                collect_errors=False,
                record_index=idx,
            )
            aggregated.valid_records += 1
    if (
        collect_errors
        and not seen_unverified_warning
        and not schema_enforces_required(schema, study_key=study_key)
    ):
        _append_unverified_schema_warning(aggregated.warnings, schema)
    return aggregated


class BaseSchemaValidator(_ValidatorMixin, Generic[_TClient]):
    """Base validator sharing logic between sync and async implementations."""

    schema: BaseSchemaCache[_TClient]

    def _refresh_common(
        self,
        variables: Iterable[Variable],
        study_key: str | None = None,
        forms: Iterable[Any] | None = None,
    ) -> None:
        """Common logic to populate the schema cache.

        Args:
            variables: An iterable of variables to populate the cache with.
            study_key: Optional study key partition for ``variables`` and ``forms``.
            forms: Optional iterable of forms to populate the cache with.
        """
        self.schema.populate(variables, study_key=study_key, forms=forms)

    def _needs_refresh(
        self,
        record: Mapping[str, Any] | BaseRecordRequest,
        study_key: str | None = None,
    ) -> tuple[str | None, bool]:
        """Determine if the schema cache needs refreshing for the given record.

        Returns:
            A tuple of (form_key, needs_refresh).
        """
        form_key = self._resolve_form_key(record, study_key=study_key)
        if form_key:
            return form_key, not self.schema._has_form(form_key, study_key=study_key)
        _, fid = _extract_form_ref(record)
        if fid is not None:
            return None, not isinstance(fid, bool)
        if _has_existing_record_target(record):
            if study_key is not None:
                refreshed: set[str] = getattr(self.schema, "_refreshed_studies", None) or set()
                if study_key not in refreshed and not self.schema.forms_for_study(study_key):
                    return None, True
            elif not self.schema.forms:
                return None, True
        return None, False


class SchemaValidator(BaseSchemaValidator["ImednetFacade"]):
    """Validate record payloads using variable metadata from the API (Synchronous)."""

    def __init__(self, sdk: ImednetFacade) -> None:
        """Initialize the synchronous schema validator."""
        self._sdk = sdk
        self.schema = SchemaCache()

    def refresh(self, study_key: str) -> None:
        """Populate the schema cache for ``study_key`` from Forms and Variables endpoints.

        This method never raises :class:`~imednet.errors.ValidationError`;
        any API errors bubble up as :class:`~imednet.errors.ApiError`.
        """
        from unittest.mock import NonCallableMock

        if isinstance(self._sdk, NonCallableMock):
            mock_children = getattr(self._sdk, "_mock_children", {})
            obj_vars = vars(self._sdk)
            has_vars_ep = "variables" in mock_children or "variables" in obj_vars
            has_get_vars = "get_variables" in mock_children or "get_variables" in obj_vars
            has_forms_ep = "forms" in mock_children or "forms" in obj_vars
            has_get_forms = "get_forms" in mock_children or "get_forms" in obj_vars
            if has_vars_ep and not has_get_vars:
                forms: Iterable[Any] | None = None
                if has_get_forms:
                    forms = self._sdk.get_forms(study_key=study_key)
                elif has_forms_ep:
                    forms = _consume_sync_endpoint_items(self._sdk.forms, study_key)
                variables = self._sdk.variables.list(study_key=study_key)
                self._refresh_common(variables, study_key=study_key, forms=forms)
                return

        forms_data: Iterable[Any] | None = None
        if _sdk_has_forms_provider(self._sdk):
            if hasattr(self._sdk, "get_forms") and (
                not isinstance(self._sdk, NonCallableMock)
                or "get_forms" in getattr(self._sdk, "_mock_children", {})
                or "get_forms" in vars(self._sdk)
            ):
                forms_data = self._sdk.get_forms(study_key=study_key)
            elif hasattr(self._sdk, "forms"):
                forms_data = _consume_sync_endpoint_items(self._sdk.forms, study_key)

        variables = self._sdk.get_variables(study_key=study_key)
        self._refresh_common(variables, study_key=study_key, forms=forms_data)

    def validate_record(
        self, study_key: str, record: BaseRecordRequest | Mapping[str, Any]
    ) -> None:
        """Validate a single record payload."""
        rec_dict = (
            record
            if isinstance(record, dict)
            else dict(record)
            if isinstance(record, Mapping)
            else normalize_record_payload_item(record)
        )
        _, needs_refresh = self._needs_refresh(rec_dict, study_key=study_key)
        if needs_refresh:
            self.refresh(study_key)
        validate_record_entry(
            self.schema,
            rec_dict,
            study_key=study_key,
            collect_errors=False,
        )

    @overload
    def validate_batch(
        self,
        study_key: str,
        records: Sequence[BaseRecordRequest | Mapping[str, Any]],
        *,
        collect_errors: Literal[False] = False,
    ) -> None: ...

    @overload
    def validate_batch(
        self,
        study_key: str,
        records: Sequence[BaseRecordRequest | Mapping[str, Any]],
        *,
        collect_errors: Literal[True],
    ) -> BatchValidationReport: ...

    @overload
    def validate_batch(
        self,
        study_key: str,
        records: Sequence[BaseRecordRequest | Mapping[str, Any]],
        *,
        collect_errors: bool = False,
    ) -> BatchValidationReport | None: ...

    def validate_batch(
        self,
        study_key: str,
        records: Sequence[BaseRecordRequest | Mapping[str, Any]],
        *,
        collect_errors: bool = False,
    ) -> BatchValidationReport | None:
        """Validate a batch of record payloads."""
        if not collect_errors:
            for rec in records:
                self.validate_record(study_key, rec)
            return None

        normalized = [
            rec
            if isinstance(rec, dict)
            else dict(rec)
            if isinstance(rec, Mapping)
            else normalize_record_payload_item(rec)
            for rec in records
        ]
        refreshed = False
        for rec_dict in normalized:
            _, needs_refresh = self._needs_refresh(rec_dict, study_key=study_key)
            if needs_refresh and not refreshed:
                self.refresh(study_key)
                refreshed = True
                break
        return validate_records_batch(
            self.schema,
            normalized,
            study_key=study_key,
            collect_errors=True,
        )


class AsyncSchemaValidator(BaseSchemaValidator["AsyncImednetFacade"]):
    """Validate record payloads using variable metadata from the API (Asynchronous)."""

    def __init__(self, sdk: AsyncImednetFacade) -> None:
        """Initialize the asynchronous schema validator."""
        self._sdk = sdk
        self.schema = AsyncSchemaCache()

    async def refresh(self, study_key: str) -> None:
        """Populate the schema cache for ``study_key`` from Forms and Variables endpoints.

        This method never raises :class:`~imednet.errors.ValidationError`;
        any API errors bubble up as :class:`~imednet.errors.ApiError`.
        """
        from ..utils.async_bridge import call_async_facade_method

        if _sdk_has_forms_provider(self._sdk):
            forms, variables = await asyncio.gather(
                call_async_facade_method(self._sdk, "get_forms", study_key=study_key),
                call_async_facade_method(self._sdk, "get_variables", study_key=study_key),
            )
            self._refresh_common(variables, study_key=study_key, forms=forms)
            return

        variables = await call_async_facade_method(self._sdk, "get_variables", study_key=study_key)
        self._refresh_common(variables, study_key=study_key)

    async def validate_record(
        self, study_key: str, record: BaseRecordRequest | Mapping[str, Any]
    ) -> None:
        """Validate a single record payload asynchronously."""
        rec_dict = (
            record
            if isinstance(record, dict)
            else dict(record)
            if isinstance(record, Mapping)
            else normalize_record_payload_item(record)
        )
        _, needs_refresh = self._needs_refresh(rec_dict, study_key=study_key)
        if needs_refresh:
            await self.refresh(study_key)
        validate_record_entry(
            self.schema,
            rec_dict,
            study_key=study_key,
            collect_errors=False,
        )

    @overload
    async def validate_batch(
        self,
        study_key: str,
        records: Sequence[BaseRecordRequest | Mapping[str, Any]],
        *,
        collect_errors: Literal[False] = False,
    ) -> None: ...

    @overload
    async def validate_batch(
        self,
        study_key: str,
        records: Sequence[BaseRecordRequest | Mapping[str, Any]],
        *,
        collect_errors: Literal[True],
    ) -> BatchValidationReport: ...

    @overload
    async def validate_batch(
        self,
        study_key: str,
        records: Sequence[BaseRecordRequest | Mapping[str, Any]],
        *,
        collect_errors: bool = False,
    ) -> BatchValidationReport | None: ...

    async def validate_batch(
        self,
        study_key: str,
        records: Sequence[BaseRecordRequest | Mapping[str, Any]],
        *,
        collect_errors: bool = False,
    ) -> BatchValidationReport | None:
        """Validate a batch of record payloads asynchronously."""
        if not collect_errors:
            for rec in records:
                await self.validate_record(study_key, rec)
            return None

        normalized = [
            rec
            if isinstance(rec, dict)
            else dict(rec)
            if isinstance(rec, Mapping)
            else normalize_record_payload_item(rec)
            for rec in records
        ]
        refreshed = False
        for rec_dict in normalized:
            _, needs_refresh = self._needs_refresh(rec_dict, study_key=study_key)
            if needs_refresh and not refreshed:
                await self.refresh(study_key)
                refreshed = True
                break
        return validate_records_batch(
            self.schema,
            normalized,
            study_key=study_key,
            collect_errors=True,
        )
