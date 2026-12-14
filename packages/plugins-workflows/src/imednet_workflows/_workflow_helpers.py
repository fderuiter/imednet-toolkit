"""Internal helpers shared across synchronous and asynchronous write workflows."""

from __future__ import annotations

import functools
import inspect
import os
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, TypeVar, Union
from unittest.mock import NonCallableMock

from imednet.spi.models import Job
from imednet.spi.utils import (
    AsyncBatchCoordinator,
    BatchCoordinator,
    BatchSubmissionSummary,
    JobProgressHandler,
    extract_single_submitted_job,
    parse_bool,
    poll_facade_many_async,
    poll_facade_many_sync,
    poll_facade_single_async,
    poll_facade_single_sync,
    validate_single_job_preflight,
)
from imednet.spi.validation import ValidationSchemaProtocol

if TYPE_CHECKING:
    from imednet.spi.facade import AsyncImednetFacade, ImednetFacade
    from imednet.spi.models import RecordStatus

FacadeLike = Union["ImednetFacade", "AsyncImednetFacade"]
_ResultT = TypeVar("_ResultT")

_SUBJECT_ID_FIELDS = {"key": "subjectKey", "id": "subjectId", "oid": "subjectOid"}
_SITE_ID_FIELDS = {"name": "siteName", "id": "siteId"}
_INTERVAL_ID_FIELDS = {"name": "intervalName", "id": "intervalId"}
SIMULATION_ORIGIN_SEGMENT = "simulation"


def _safe_optional_attr(obj: Any, attr: str) -> Any:
    """Read an attribute without spawning child mocks on ``NonCallableMock`` instances."""
    if obj is None:
        return None
    if isinstance(obj, NonCallableMock):
        obj_vars = vars(obj)
        mock_children = getattr(obj, "_mock_children", {})
        if attr not in obj_vars and attr not in mock_children:
            return None
    return getattr(obj, attr, None)


def is_simulation_mode_active(sdk: Any = None) -> bool:
    """Return True when offline simulation mode is enabled via *sdk* or environment."""
    if sdk is not None:
        if _safe_optional_attr(sdk, "simulation_mode") is True:
            return True
        for child_name in ("config", "_client", "_async_client", "sync_sdk", "_sync_sdk"):
            child = _safe_optional_attr(sdk, child_name)
            if child is not None and child is not sdk and is_simulation_mode_active(child):
                return True
    env_sim = os.environ.get("IMEDNET_SIMULATION_MODE")
    if env_sim is not None and env_sim.strip():
        return parse_bool(env_sim, strict=False)
    return False


@dataclass(frozen=True, slots=True)
class WorkflowBatchSpec:
    """Shared parameters for synchronous and asynchronous batch coordinator submission."""

    study_key: str
    records_data: list[dict[str, Any]]
    chunk_size: int
    wait_for_completion: bool
    timeout: int
    poll_interval: int
    require_batch_id: bool
    schema: ValidationSchemaProtocol | None = None
    skipped_count: int = 0
    on_progress: JobProgressHandler | None = None
    dry_run: bool = False
    collect_errors: bool = False
    resolve_results: bool | None = None


_WORKFLOW_NAMESPACE_ATTRS: dict[str, str] = {
    "DataExtractionWorkflow": "data_extraction",
    "DuckDBIngestionWorkflow": "duckdb_centralizer",
    "QueryManagementWorkflow": "query_management",
    "RecordMapper": "record_mapper",
    "RecordUpdateWorkflow": "record_update",
    "RegisterSubjectsWorkflow": "register_subjects",
    "StudySchemaInspector": "uat_inspector",
    "SubjectDataWorkflow": "subject_data",
    "UATWorkflow": "uat",
}


def ensure_sync_workflow_mode(
    is_async: bool, workflow_name: str, method_name: str, async_counterpart: str
) -> None:
    """Raise ``TypeError`` when a synchronous workflow method is called on an async SDK."""
    if is_async:
        if async_counterpart.startswith("_"):
            target = f"workflow.{async_counterpart}"
        else:
            ns_attr = _WORKFLOW_NAMESPACE_ATTRS.get(workflow_name, workflow_name)
            target = f"sdk.workflows.{ns_attr}.{async_counterpart}"
        raise TypeError(
            f"{workflow_name}.{method_name}() requires a synchronous ImednetSDK "
            f"(ImednetFacade). With AsyncImednetSDK, await "
            f"{target}(...) instead."
        )


def enforce_single_job_records(
    records_data: list[dict[str, Any]],
    chunk_size: int,
    dry_run: bool,
    pair: tuple[str, str] | None,
) -> None:
    """Validate record counts and ``dry_run`` mode for single-Job workflow methods."""
    if pair is not None:
        validate_single_job_preflight(
            records_data,
            chunk_size=chunk_size,
            dry_run=dry_run,
            method_name=pair[0],
            batch_method_name=pair[1],
        )


def prepare_batch_preflight(
    chunk_size: int | None,
    default_batch_size: int,
    dry_run: bool,
    pair: tuple[str, str] | None,
) -> int:
    """Resolve effective chunk size and reject single-Job ``dry_run=True`` calls before I/O."""
    effective = chunk_size or default_batch_size
    if dry_run:
        enforce_single_job_records([], effective, True, pair)
    return effective


def unwrap_single_submitted_job(summary: BatchSubmissionSummary, pair: tuple[str, str]) -> Job:
    """Extract the terminal or submitted ``Job`` from a single-chunk batch summary."""
    return extract_single_submitted_job(summary, method_name=pair[0], batch_method_name=pair[1])


def bind_facade_pollers(
    sdk: Any,
    study_key: str,
    is_async: bool,
    timeout: int,
    poll_interval: int,
    *,
    resolve_results: bool | None = None,
) -> tuple[Callable[..., Any], Callable[..., Any]]:
    """Bind synchronous or asynchronous SPI facade pollers for a study."""
    single_fn: Callable[..., Any] = (
        poll_facade_single_async if is_async else poll_facade_single_sync
    )
    many_fn: Callable[..., Any] = poll_facade_many_async if is_async else poll_facade_many_sync
    return (
        functools.partial(
            single_fn,
            sdk,
            study_key,
            timeout=timeout,
            poll_interval=poll_interval,
            resolve_results=resolve_results,
        ),
        functools.partial(
            many_fn,
            sdk,
            study_key,
            timeout=timeout,
            poll_interval=poll_interval,
            resolve_results=resolve_results,
        ),
    )


def build_positional_record_chunk_submitter(
    create_record_fn: Callable[..., _ResultT],
    study_key: str,
    *,
    schema: ValidationSchemaProtocol,
    email_notify: bool | str | None,
) -> Callable[[list[dict[str, Any]]], _ResultT]:
    """Bind positional ``create_record`` / ``async_create_record`` calls for record updates."""
    extra_kwargs: dict[str, Any] = {"schema": schema}
    if email_notify is not None:
        extra_kwargs["email_notify"] = email_notify
    return lambda chunk: create_record_fn(study_key, chunk, **extra_kwargs)


def build_keyword_record_chunk_submitter(
    create_record_fn: Callable[..., _ResultT],
    study_key: str,
    *,
    email_notify: str | None,
    schema: ValidationSchemaProtocol | None,
) -> Callable[[list[dict[str, Any]]], _ResultT]:
    """Bind keyword ``create_record`` / ``async_create_record`` calls for subject enrollment."""
    extra: dict[str, Any] = {"schema": schema} if schema is not None else {}
    return lambda chunk: create_record_fn(
        study_key=study_key, records_data=chunk, email_notify=email_notify, **extra
    )


def build_record_payload(
    form_id: str | int | None,
    form_type: Literal["key", "id"] = "key",
    data: dict[str, Any] | None = None,
    *,
    subject_id: str | int | None = None,
    subject_type: Literal["key", "id", "oid"] = "key",
    subject_key: str | None = None,
    subject_oid: str | None = None,
    site_id: str | int | None = None,
    site_type: Literal["name", "id"] = "name",
    interval_id: str | int | None = None,
    interval_type: Literal["name", "id"] = "name",
    record_id: int | None = None,
    record_oid: str | None = None,
    visit_id: int | None = None,
    record_status: RecordStatus | str | None = None,
    reason_for_change: str | None = None,
) -> dict[str, Any]:
    """Build a single record payload dictionary from form, subject, site, visit, and audit refs."""
    record: dict[str, Any] = {}
    if form_id is not None:
        record["formKey" if form_type == "key" else "formId"] = form_id
    record["data"] = data if data is not None else {}
    if subject_id is not None:
        record[_SUBJECT_ID_FIELDS[subject_type]] = subject_id
    if subject_key is not None:
        record["subjectKey"] = subject_key
    if subject_oid is not None:
        record["subjectOid"] = subject_oid
    if site_id is not None:
        record[_SITE_ID_FIELDS[site_type]] = site_id
    if interval_id is not None:
        record[_INTERVAL_ID_FIELDS[interval_type]] = interval_id
    if record_id is not None:
        record["recordId"] = record_id
    if record_oid is not None:
        record["recordOid"] = record_oid
    if visit_id is not None:
        record["visitId"] = visit_id
    if record_status is not None:
        raw_status = getattr(record_status, "value", record_status)
        record["recordStatus"] = raw_status
    if reason_for_change is not None:
        record["reasonForChange"] = reason_for_change
    return record


def build_single_record_call_kwargs(
    study_key: str,
    record: dict[str, Any],
    wait_for_completion: bool,
    timeout: int,
    poll_interval: int,
    email_notify: bool | str | None,
    schema: ValidationSchemaProtocol | None,
    resolve_results: bool | None = None,
) -> dict[str, Any]:
    """Assemble keyword arguments for delegating one record to ``create_or_update_records``."""
    call_kwargs: dict[str, Any] = {
        "study_key": study_key,
        "records_data": [record],
        "wait_for_completion": wait_for_completion,
        "timeout": timeout,
        "poll_interval": poll_interval,
    }
    if schema is not None:
        call_kwargs["schema"] = schema
    if email_notify is not None:
        call_kwargs["email_notify"] = email_notify
    if resolve_results is not None:
        call_kwargs["resolve_results"] = resolve_results
    return call_kwargs


def _coordinator_submit_kwargs(
    sdk: Any,
    spec: WorkflowBatchSpec,
    *,
    is_async: bool,
    validate_batch_fn: Callable[..., Any] | None,
) -> dict[str, Any]:
    """Assemble common ``BatchCoordinator.submit`` / ``AsyncBatchCoordinator.submit`` kwargs."""
    poll_single, poll_many = bind_facade_pollers(
        sdk,
        spec.study_key,
        is_async,
        spec.timeout,
        spec.poll_interval,
        resolve_results=spec.resolve_results,
    )
    return {
        "schema": spec.schema,
        "validate_batch_fn": validate_batch_fn,
        "skipped_count": spec.skipped_count,
        "wait_for_completion": spec.wait_for_completion,
        "poll_single": poll_single,
        "poll_many": poll_many,
        "on_progress": spec.on_progress,
        "require_batch_id": spec.require_batch_id,
        "dry_run": spec.dry_run,
        "collect_errors": spec.collect_errors,
    }


def submit_workflow_batch_sync(
    sdk: ImednetFacade,
    spec: WorkflowBatchSpec,
    submit_chunk: Callable[[list[dict[str, Any]]], Job],
    *,
    validate_batch_fn: Callable[..., Any] | None = None,
) -> BatchSubmissionSummary:
    """Submit a prepared record batch synchronously through :class:`BatchCoordinator`."""
    kwargs = _coordinator_submit_kwargs(
        sdk, spec, is_async=False, validate_batch_fn=validate_batch_fn
    )
    return BatchCoordinator(chunk_size=spec.chunk_size, sdk=sdk).submit(
        spec.study_key, spec.records_data, submit_chunk, **kwargs
    )


async def submit_workflow_batch_async(
    sdk: AsyncImednetFacade,
    spec: WorkflowBatchSpec,
    submit_chunk: Callable[[list[dict[str, Any]]], Awaitable[Job]],
    *,
    validate_batch_fn: Callable[..., Awaitable[Any]] | None = None,
) -> BatchSubmissionSummary:
    """Submit a prepared record batch asynchronously through :class:`AsyncBatchCoordinator`."""
    kwargs = _coordinator_submit_kwargs(
        sdk, spec, is_async=True, validate_batch_fn=validate_batch_fn
    )
    return await AsyncBatchCoordinator(chunk_size=spec.chunk_size, sdk=sdk).submit(
        spec.study_key, spec.records_data, submit_chunk, **kwargs
    )


def filter_deprecated_dir(obj: object, names: Iterable[str]) -> list[str]:
    """Return sorted attribute names excluding those carrying PEP 702 ``__deprecated__``."""
    result: list[str] = []
    for name in sorted(set(names)):
        attr = inspect.getattr_static(obj, name, None)
        if attr is not None and isinstance(
            inspect.getattr_static(attr, "__deprecated__", None), str
        ):
            continue
        result.append(name)
    return result
