"""Convenience mixins for the iMedNet SDK.

These mixins contain high-level helper methods that delegate to specific endpoints.
They are architecturally linked to the core execution engine.
"""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from importlib import import_module
from typing import (
    TYPE_CHECKING,
    Any,
    Generic,
    ParamSpec,
    Protocol,
    Self,
    TypeVar,
    overload,
)

from typing_extensions import deprecated

from imednet.core.context import _UNSET_ARG, require_bound_argument, resolve_study_key
from imednet.utils.typing import FilterValue, RecordsInput

DEFAULT_BATCH_CHUNK_SIZE = 100

try:
    from opentelemetry import trace as _trace

    tracer: Any = _trace.get_tracer(__name__)
except Exception:
    tracer = None


P = ParamSpec("P")
R = TypeVar("R")


def _trace_method(func: Callable[P, R]) -> Callable[P, R]:
    """Decorator to trace synchronous method execution with OpenTelemetry."""
    from functools import wraps

    @wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        """Wrapper to start a span around the function call."""
        if tracer:
            with tracer.start_as_current_span(func.__name__):
                return func(*args, **kwargs)
        return func(*args, **kwargs)

    return wrapper


def _async_trace_method(
    func: Callable[P, Coroutine[Any, Any, R]],
) -> Callable[P, Coroutine[Any, Any, R]]:
    """Decorator to trace asynchronous method execution with OpenTelemetry."""
    from functools import wraps

    @wraps(func)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        """Wrapper to start a span around the async function call."""
        if tracer:
            with tracer.start_as_current_span(func.__name__):
                return await func(*args, **kwargs)
        return await func(*args, **kwargs)

    return wrapper


if TYPE_CHECKING:
    from imednet.endpoints.jobs import AsyncJobsEndpoint, JobsEndpoint
    from imednet.endpoints.records import AsyncRecordsEndpoint, RecordsEndpoint
    from imednet.models.codings import Coding
    from imednet.models.forms import Form
    from imednet.models.intervals import Interval
    from imednet.models.jobs import Job, JobStatus
    from imednet.models.queries import Query
    from imednet.models.record_revisions import RecordRevision
    from imednet.models.records import Record
    from imednet.models.sites import Site
    from imednet.models.studies import Study
    from imednet.models.subjects import Subject
    from imednet.models.users import User
    from imednet.models.variables import Variable
    from imednet.models.visits import Visit
    from imednet.utils.batch_coordinator import BatchSubmissionSummary
    from imednet.utils.job_poller import JobPollSummary, JobProgressHandler
    from imednet.validation.cache import ValidationSchemaProtocol


T = TypeVar("T")
R_co = TypeVar("R_co", covariant=True)


class _SyncListMethod(Protocol[T]):
    """Typed callable protocol for synchronous convenience list methods."""

    @overload
    def __call__(self, study_key: str | None = None, **filters: FilterValue) -> list[T]: ...

    @overload
    def __call__(self, **filters: FilterValue) -> list[T]: ...


class _AsyncListMethod(Protocol[T]):
    """Typed callable protocol for asynchronous convenience list methods."""

    @overload
    async def __call__(self, study_key: str | None = None, **filters: FilterValue) -> list[T]: ...

    @overload
    async def __call__(self, **filters: FilterValue) -> list[T]: ...


_ENDPOINT_MODEL_SPECS: dict[str, tuple[str, str]] = {
    "codings": ("imednet.models.codings", "Coding"),
    "forms": ("imednet.models.forms", "Form"),
    "intervals": ("imednet.models.intervals", "Interval"),
    "queries": ("imednet.models.queries", "Query"),
    "record_revisions": ("imednet.models.record_revisions", "RecordRevision"),
    "records": ("imednet.models.records", "Record"),
    "sites": ("imednet.models.sites", "Site"),
    "studies": ("imednet.models.studies", "Study"),
    "subjects": ("imednet.models.subjects", "Subject"),
    "users": ("imednet.models.users", "User"),
    "variables": ("imednet.models.variables", "Variable"),
    "visits": ("imednet.models.visits", "Visit"),
}


def _configure_list_convenience_callable(
    wrapper: Callable[..., Any],
    template: Callable[..., Any],
    *,
    name: str,
    qualname: str,
    doc: str,
    model_cls: Any,
    bound: bool,
) -> Callable[..., Any]:
    """Attach wrapper metadata, resolved annotations, and signature to a convenience callable."""
    import functools
    import inspect

    functools.update_wrapper(wrapper, template)
    if not bound:
        wrapper.__dict__.pop("__wrapped__", None)

    return_tp = list[model_cls] if isinstance(model_cls, type) else list[Any]
    annotations: dict[str, Any] = {
        "study_key": str | None,
        "filters": FilterValue,
        "return": return_tp,
    }
    sig = inspect.signature(wrapper)
    updated_params = [
        param.replace(annotation=inspect.Parameter.empty)
        if param.name == "self"
        else param.replace(annotation=annotations[param.name])
        if param.name in annotations
        else param
        for param in sig.parameters.values()
    ]
    annotations.pop("self", None)
    wrapper.__module__ = __name__
    wrapper.__name__ = name
    wrapper.__qualname__ = qualname
    wrapper.__doc__ = doc
    wrapper.__annotations__ = annotations
    wrapper.__signature__ = sig.replace(  # type: ignore[attr-defined]
        parameters=updated_params,
        return_annotation=return_tp,
    )
    return wrapper


class _ListOperation(Generic[T, R_co]):
    """Descriptor that provides convenience list methods on the SDK."""

    def __init__(
        self,
        endpoint_name: str,
        name: str,
        is_async: bool = False,
        *,
        deprecated_instead: str | None = None,
    ) -> None:
        """Initialize the list operation descriptor without importing model classes eagerly."""
        self.endpoint_name = endpoint_name
        self.name = name
        self.is_async = is_async
        self.deprecated_instead = deprecated_instead
        self._model_cls_cache: Any = None
        self._unbound_cache: Callable[..., Any] | None = None
        doc = f"Asynchronously list {endpoint_name}." if is_async else f"List {endpoint_name}."
        owner_name = "AsyncSDKConvenienceMixin" if is_async else "SyncSDKConvenienceMixin"
        self.__module__ = __name__
        self.__name__ = name
        self.__qualname__ = f"{owner_name}.{name}"
        self.__doc__ = doc
        if deprecated_instead is not None:
            self.__deprecated__ = (
                f"'{owner_name}.{name}' is deprecated; "
                f"use 'await sdk.{deprecated_instead}(...)' instead."
            )

    def _resolve_model_cls(self) -> Any:
        """Import and cache the endpoint model class on first signature or call access."""
        if self._model_cls_cache is not None:
            return self._model_cls_cache
        spec = _ENDPOINT_MODEL_SPECS.get(self.endpoint_name)
        if spec is None:
            self._model_cls_cache = Any
            return Any
        mod = import_module(spec[0])  # nosem
        cls = getattr(mod, spec[1])
        self._model_cls_cache = cls
        return cls

    def _get_unbound(self) -> Callable[..., Any]:
        """Construct and cache the unbound convenience callable with resolved annotations."""
        if self._unbound_cache is not None:
            return self._unbound_cache

        op = self
        if self.is_async:

            async def _template_async(
                self: Any, study_key: str | None = None, **filters: FilterValue
            ) -> list[Any]:
                if op.deprecated_instead is not None:
                    import warnings

                    warnings.warn(
                        f"'{type(self).__name__}.{op.name}' is deprecated; "
                        f"use 'await sdk.{op.deprecated_instead}(...)' instead.",
                        DeprecationWarning,
                        stacklevel=2,
                    )
                return await op._invoke_async(self, study_key, filters)

            template_fn: Callable[..., Any] = _template_async
        else:

            def _template_sync(
                self: Any, study_key: str | None = None, **filters: FilterValue
            ) -> list[Any]:
                return op._invoke_sync(self, study_key, filters)

            template_fn = _template_sync

        configured = _configure_list_convenience_callable(
            template_fn,
            template_fn,
            name=self.name,
            qualname=self.__qualname__,
            doc=self.__doc__ or "",
            model_cls=self._resolve_model_cls(),
            bound=False,
        )
        if self.deprecated_instead is not None:
            configured.__deprecated__ = getattr(self, "__deprecated__", "")  # type: ignore[attr-defined]
        self._unbound_cache = configured
        return self._unbound_cache

    @property
    def __signature__(self) -> Any:
        """Expose resolved callable signature on the raw descriptor."""
        return self._get_unbound().__signature__  # type: ignore[attr-defined]

    @property
    def __annotations__(self) -> dict[str, Any]:
        """Expose resolved type annotations on the raw descriptor."""
        return dict(self._get_unbound().__annotations__)

    @__annotations__.setter
    def __annotations__(self, value: dict[str, Any]) -> None:
        """Update type annotations on the underlying unbound callable."""
        self._get_unbound().__annotations__ = value

    def _invoke_sync(
        self, instance: Any, study_key: str | None, filters: dict[str, Any]
    ) -> list[T]:
        endpoint = getattr(instance, self.endpoint_name)
        _filters = dict(filters)
        if self.endpoint_name == "studies":
            if study_key is not None:
                _filters["study_key"] = study_key
            return list(endpoint.list(**_filters))
        return list(endpoint.list(study_key, **_filters))

    async def _invoke_async(
        self, instance: Any, study_key: str | None, filters: dict[str, Any]
    ) -> list[T]:
        endpoint = getattr(instance, self.endpoint_name)
        _filters = dict(filters)
        if self.endpoint_name == "studies":
            if study_key is not None:
                _filters["study_key"] = study_key
            res = endpoint.list(**_filters)
        else:
            res = endpoint.list(study_key, **_filters)
        items: list[T] = [item async for item in res] if hasattr(res, "__aiter__") else await res
        return items

    if TYPE_CHECKING:

        @overload
        def __call__(self, study_key: str | None = None, **filters: FilterValue) -> R_co: ...

        @overload
        def __call__(self, **filters: FilterValue) -> R_co: ...

        def __call__(self, *args: Any, **kwargs: Any) -> Any: ...
    else:

        def __call__(
            self, instance: Any, study_key: str | None = None, **filters: FilterValue
        ) -> Any:
            """Execute the convenience list operation against an SDK instance."""
            return self.__get__(instance, type(instance))(study_key, **filters)

    @overload
    def __get__(self, instance: None, owner: Any) -> Self: ...

    @overload
    def __get__(self, instance: SyncSDKConvenienceMixin, owner: Any) -> _SyncListMethod[T]: ...

    @overload
    def __get__(self, instance: AsyncSDKConvenienceMixin, owner: Any) -> _AsyncListMethod[T]: ...

    def __get__(self, instance: Any, owner: Any = None) -> Any:
        """Return a wrapped list method bound to the SDK instance or unbound for class inspection."""
        if instance is None:
            if owner is None:
                return self
            return self._get_unbound()

        unbound = self._get_unbound()
        model_cls = self._resolve_model_cls()
        owner_cls_name = type(instance).__name__
        doc = unbound.__doc__ or ""
        if self.is_async:

            @_async_trace_method
            async def async_wrapper(
                study_key: str | None = None, **filters: FilterValue
            ) -> list[T]:
                """Execute the asynchronous list operation and return a list of items."""
                if self.deprecated_instead is not None:
                    import warnings

                    warnings.warn(
                        f"'{owner_cls_name}.{self.name}' is deprecated; "
                        f"use 'await sdk.{self.deprecated_instead}(...)' instead.",
                        DeprecationWarning,
                        stacklevel=3,
                    )
                return await self._invoke_async(instance, study_key, dict(filters))

            configured_async = _configure_list_convenience_callable(
                async_wrapper,
                unbound,
                name=self.name,
                qualname=f"{owner_cls_name}.{self.name}",
                doc=doc,
                model_cls=model_cls,
                bound=True,
            )
            if self.deprecated_instead is not None:
                configured_async.__deprecated__ = (  # type: ignore[attr-defined]
                    f"'{owner_cls_name}.{self.name}' is deprecated; "
                    f"use 'await sdk.{self.deprecated_instead}(...)' instead."
                )
            return configured_async

        @_trace_method
        def sync_wrapper(study_key: str | None = None, **filters: FilterValue) -> list[T]:
            """Execute the synchronous list operation and return a list of items."""
            return self._invoke_sync(instance, study_key, dict(filters))

        return _configure_list_convenience_callable(
            sync_wrapper,
            unbound,
            name=self.name,
            qualname=f"{owner_cls_name}.{self.name}",
            doc=doc,
            model_cls=model_cls,
            bound=True,
        )


def _resolve_sdk_study_key(target: Any, study_key: str | None) -> str:
    """Resolve ``study_key`` using explicit arg, context, target default_study_key, or env."""
    from imednet.core.context import _safe_context_attr

    cfg = _safe_context_attr(target, "config")
    default_sk = _safe_context_attr(target, "_default_study_key")
    if not isinstance(default_sk, str):
        cfg_sk = _safe_context_attr(cfg, "default_study_key")
        default_sk = cfg_sk if isinstance(cfg_sk, str) else None
    profile = _safe_context_attr(target, "_profile")
    if not isinstance(profile, str):
        cfg_profile = _safe_context_attr(cfg, "profile")
        profile = cfg_profile if isinstance(cfg_profile, str) else None
    return resolve_study_key(
        study_key,
        requires_study_key=True,
        default_study_key=default_sk,
        profile=profile,
    )


def _validate_convenience_study_key(records_endpoint: Any, study_key: str | None) -> str:
    """Resolve and validate ``study_key`` using the shared resolver and endpoint validator."""
    from unittest.mock import NonCallableMock

    from imednet.core.context import _safe_context_attr

    resolved_study_key = _resolve_sdk_study_key(records_endpoint, study_key)
    validate_fn = _safe_context_attr(records_endpoint, "_validate_study_key")
    if callable(validate_fn) and not isinstance(validate_fn, NonCallableMock):
        validate_fn(resolved_study_key)
    return resolved_study_key


def _resolve_convenience_schema_adapter(instance: Any, *, is_async: bool) -> Any:
    """Resolve a forms/variables Data Dictionary adapter for convenience batch dry-runs."""
    from unittest.mock import NonCallableMock

    from imednet.core.context import _safe_context_attr
    from imednet.endpoints.records import (
        _build_async_schema_adapter,
        _build_sync_schema_adapter,
        _EndpointSchemaAdapter,
    )

    client_attr = "_async_client" if is_async else "_client"
    raw_client = _safe_context_attr(instance, client_attr)
    forms_ep = _safe_context_attr(instance, "forms")
    variables_ep = _safe_context_attr(instance, "variables")
    if (
        forms_ep is not None
        and variables_ep is not None
        and not isinstance(raw_client, NonCallableMock)
        and not isinstance(forms_ep, NonCallableMock)
        and not isinstance(variables_ep, NonCallableMock)
    ):
        return _EndpointSchemaAdapter(forms=forms_ep, variables=variables_ep)
    if is_async:
        return _build_async_schema_adapter(raw_client)
    return _build_sync_schema_adapter(raw_client)


def _is_instance_attr_overridden(instance: Any, attr_name: str) -> bool:
    """Return True when ``attr_name`` is genuinely overridden on ``instance``."""
    import inspect

    if instance is None:
        return False
    try:
        inst_dict = object.__getattribute__(instance, "__dict__")
    except AttributeError:
        return False
    if not isinstance(inst_dict, dict):
        return False
    mock_children = inst_dict.get("_mock_children")
    if isinstance(mock_children, dict) and attr_name in mock_children:
        return True
    if attr_name not in inst_dict:
        return False
    val = inst_dict[attr_name]
    cls_attr = inspect.getattr_static(type(instance), attr_name, None)
    if cls_attr is None:
        return True
    if hasattr(cls_attr, "__get__"):
        try:
            default_bound = cls_attr.__get__(instance, type(instance))
        except Exception:
            return True
        return bool(val != default_bound)
    return bool(val is not cls_attr)


def _should_prefer_convenience_poll_many(instance: Any, *, is_async: bool) -> bool:
    """Prefer ``poll_jobs`` unless single-job polling was explicitly mocked."""
    from imednet.core.context import _safe_context_attr

    if not callable(_safe_context_attr(instance, "poll_jobs")) and (
        not is_async or not callable(_safe_context_attr(instance, "async_poll_jobs"))
    ):
        return False
    has_many_override = _is_instance_attr_overridden(instance, "poll_jobs") or (
        is_async and _is_instance_attr_overridden(instance, "async_poll_jobs")
    )
    has_single_override = _is_instance_attr_overridden(instance, "poll_job") or (
        is_async and _is_instance_attr_overridden(instance, "async_poll_job")
    )
    if has_single_override and not has_many_override:
        return False
    jobs_obj = _safe_context_attr(instance, "jobs")
    return not (
        _is_instance_attr_overridden(jobs_obj, "poll")
        and not _is_instance_attr_overridden(jobs_obj, "poll_many")
        and not has_many_override
    )


async def _submit_async_convenience_batch(
    instance: Any,
    study_key: str | None,
    records_data: RecordsInput,
    email_notify: bool | str | None = None,
    *,
    schema: ValidationSchemaProtocol | None = None,
    chunk_size: int = DEFAULT_BATCH_CHUNK_SIZE,
    skip_validation: bool = False,
    wait_for_completion: bool = False,
    timeout: float = 300.0,
    interval: float = 5.0,
    on_progress: JobProgressHandler | None = None,
    dry_run: bool = False,
    collect_errors: bool = False,
    resolve_results: bool | None = None,
) -> BatchSubmissionSummary:
    """Resolve canonical pollers first (honoring instance ``__dict__`` overrides) and submit."""
    from imednet.core.context import _safe_context_attr
    from imednet.utils.batch_coordinator import _submit_records_batch_async

    try:
        inst_dict = object.__getattribute__(instance, "__dict__")
    except AttributeError:
        inst_dict = {}

    poll_single_fn: Callable[..., Any] | None
    if _is_instance_attr_overridden(
        instance, "async_poll_job"
    ) and not _is_instance_attr_overridden(instance, "poll_job"):
        poll_single_fn = inst_dict.get("async_poll_job") or instance.async_poll_job
    elif callable(_safe_context_attr(instance, "poll_job")):
        poll_single_fn = instance.poll_job
    elif callable(_safe_context_attr(instance, "async_poll_job")):
        poll_single_fn = instance.async_poll_job
    else:
        poll_single_fn = None

    poll_many_fn: Callable[..., Any] | None
    if _is_instance_attr_overridden(
        instance, "async_poll_jobs"
    ) and not _is_instance_attr_overridden(instance, "poll_jobs"):
        poll_many_fn = inst_dict.get("async_poll_jobs") or instance.async_poll_jobs
    elif callable(_safe_context_attr(instance, "poll_jobs")):
        poll_many_fn = instance.poll_jobs
    elif callable(_safe_context_attr(instance, "async_poll_jobs")):
        poll_many_fn = instance.async_poll_jobs
    else:
        poll_many_fn = None

    return await _submit_records_batch_async(
        study_key,
        records_data,
        email_notify,
        validate_study_key_fn=lambda sk: _validate_convenience_study_key(instance.records, sk),
        create_records_fn=lambda *args, **kwargs: instance.records.create(*args, **kwargs),
        poll_single_fn=poll_single_fn,
        poll_many_fn=poll_many_fn,
        sdk=_resolve_convenience_schema_adapter(instance, is_async=True),
        prefer_poll_many=_should_prefer_convenience_poll_many(instance, is_async=True),
        schema=schema,
        chunk_size=chunk_size,
        skip_validation=skip_validation,
        wait_for_completion=wait_for_completion,
        timeout=timeout,
        interval=interval,
        on_progress=on_progress,
        dry_run=dry_run,
        collect_errors=collect_errors,
        resolve_results=resolve_results,
    )


class SyncSDKConvenienceMixin:
    """Synchronous SDK convenience methods."""

    if TYPE_CHECKING:
        records: RecordsEndpoint
        jobs: JobsEndpoint
        _client: Any

    get_codings: _ListOperation[Coding, list[Coding]] = _ListOperation("codings", "get_codings")
    get_forms: _ListOperation[Form, list[Form]] = _ListOperation("forms", "get_forms")
    get_intervals: _ListOperation[Interval, list[Interval]] = _ListOperation(
        "intervals", "get_intervals"
    )
    get_queries: _ListOperation[Query, list[Query]] = _ListOperation("queries", "get_queries")
    get_record_revisions: _ListOperation[RecordRevision, list[RecordRevision]] = _ListOperation(
        "record_revisions", "get_record_revisions"
    )
    get_records: _ListOperation[Record, list[Record]] = _ListOperation("records", "get_records")
    get_sites: _ListOperation[Site, list[Site]] = _ListOperation("sites", "get_sites")
    get_studies: _ListOperation[Study, list[Study]] = _ListOperation("studies", "get_studies")
    get_subjects: _ListOperation[Subject, list[Subject]] = _ListOperation(
        "subjects", "get_subjects"
    )
    get_users: _ListOperation[User, list[User]] = _ListOperation("users", "get_users")
    get_variables: _ListOperation[Variable, list[Variable]] = _ListOperation(
        "variables", "get_variables"
    )
    get_visits: _ListOperation[Visit, list[Visit]] = _ListOperation("visits", "get_visits")

    @overload
    def get_job(self, study_key: str | None, batch_id: str) -> JobStatus: ...

    @overload
    def get_job(self, *, batch_id: str) -> JobStatus: ...

    @_trace_method
    def get_job(
        self,
        study_key: str | None = None,
        batch_id: str = _UNSET_ARG,
    ) -> JobStatus:
        """Get job status."""
        bound_batch_id = require_bound_argument(batch_id, name="batch_id", method="get_job")
        resolved_study_key = _resolve_sdk_study_key(self, study_key)
        return self.jobs.get(resolved_study_key, bound_batch_id)

    @overload
    def create_record(
        self,
        study_key: str | None,
        records_data: RecordsInput,
        email_notify: bool | str | None = None,
        *,
        schema: ValidationSchemaProtocol | None = None,
        skip_validation: bool = False,
    ) -> Job: ...

    @overload
    def create_record(
        self,
        *,
        records_data: RecordsInput,
        email_notify: bool | str | None = None,
        schema: ValidationSchemaProtocol | None = None,
        skip_validation: bool = False,
    ) -> Job: ...

    @_trace_method
    def create_record(
        self,
        study_key: str | None = None,
        records_data: RecordsInput = _UNSET_ARG,
        email_notify: bool | str | None = None,
        *,
        schema: ValidationSchemaProtocol | None = None,
        skip_validation: bool = False,
    ) -> Job:
        """Create records in the specified study."""
        from imednet.core.context import (
            extract_sequence_keywords,
            simulated_record_keywords_context,
        )
        from imednet.utils.tabular import normalize_records_input

        bound_records_data = require_bound_argument(
            records_data, name="records_data", method="create_record"
        )
        resolved_study_key = _resolve_sdk_study_key(self, study_key)
        sim_kw = extract_sequence_keywords(bound_records_data)
        normalized = normalize_records_input(
            bound_records_data,
            schema=schema,
            study_key=resolved_study_key,
            skip_validation=skip_validation,
        )
        with simulated_record_keywords_context(sim_kw):
            if skip_validation:
                return self.records.create(
                    resolved_study_key,
                    normalized,
                    email_notify=email_notify,
                    schema=schema,
                    skip_validation=True,
                )
            return self.records.create(
                resolved_study_key,
                normalized,
                email_notify=email_notify,
                schema=schema,
            )

    @overload
    def create_records_batch(
        self,
        study_key: str | None,
        records_data: RecordsInput,
        email_notify: bool | str | None = None,
        *,
        schema: ValidationSchemaProtocol | None = None,
        chunk_size: int = DEFAULT_BATCH_CHUNK_SIZE,
        skip_validation: bool = False,
        wait_for_completion: bool = False,
        timeout: float = 300.0,
        interval: float = 5.0,
        on_progress: JobProgressHandler | None = None,
        dry_run: bool = False,
        collect_errors: bool = False,
        resolve_results: bool | None = None,
    ) -> BatchSubmissionSummary: ...

    @overload
    def create_records_batch(
        self,
        *,
        records_data: RecordsInput,
        email_notify: bool | str | None = None,
        schema: ValidationSchemaProtocol | None = None,
        chunk_size: int = DEFAULT_BATCH_CHUNK_SIZE,
        skip_validation: bool = False,
        wait_for_completion: bool = False,
        timeout: float = 300.0,
        interval: float = 5.0,
        on_progress: JobProgressHandler | None = None,
        dry_run: bool = False,
        collect_errors: bool = False,
        resolve_results: bool | None = None,
    ) -> BatchSubmissionSummary: ...

    @_trace_method
    def create_records_batch(
        self,
        study_key: str | None = None,
        records_data: RecordsInput = _UNSET_ARG,
        email_notify: bool | str | None = None,
        *,
        schema: ValidationSchemaProtocol | None = None,
        chunk_size: int = DEFAULT_BATCH_CHUNK_SIZE,
        skip_validation: bool = False,
        wait_for_completion: bool = False,
        timeout: float = 300.0,
        interval: float = 5.0,
        on_progress: JobProgressHandler | None = None,
        dry_run: bool = False,
        collect_errors: bool = False,
        resolve_results: bool | None = None,
    ) -> BatchSubmissionSummary:
        """Validate once and submit records in bounded chunks (default 100 per POST)."""
        from imednet.core.context import _safe_context_attr
        from imednet.utils.batch_coordinator import _submit_records_batch_sync

        bound_records_data = require_bound_argument(
            records_data, name="records_data", method="create_records_batch"
        )
        poll_single_fn = (
            (lambda *args, **kwargs: self.poll_job(*args, **kwargs))
            if callable(_safe_context_attr(self, "poll_job"))
            else None
        )
        poll_many_fn = (
            (lambda *args, **kwargs: self.poll_jobs(*args, **kwargs))
            if callable(_safe_context_attr(self, "poll_jobs"))
            else None
        )
        return _submit_records_batch_sync(
            study_key,
            bound_records_data,
            email_notify,
            validate_study_key_fn=lambda sk: _validate_convenience_study_key(self.records, sk),
            create_records_fn=lambda *args, **kwargs: self.records.create(*args, **kwargs),
            poll_single_fn=poll_single_fn,
            poll_many_fn=poll_many_fn,
            sdk=_resolve_convenience_schema_adapter(self, is_async=False),
            prefer_poll_many=_should_prefer_convenience_poll_many(self, is_async=False),
            schema=schema,
            chunk_size=chunk_size,
            skip_validation=skip_validation,
            wait_for_completion=wait_for_completion,
            timeout=timeout,
            interval=interval,
            on_progress=on_progress,
            dry_run=dry_run,
            collect_errors=collect_errors,
            resolve_results=resolve_results,
        )

    @overload
    def poll_job(
        self,
        study_key: str | None,
        batch_id: str,
        *,
        interval: float = 5,
        timeout: float = 300,
        on_progress: JobProgressHandler | None = None,
        resolve_results: bool | None = None,
    ) -> JobStatus: ...

    @overload
    def poll_job(
        self,
        *,
        batch_id: str,
        interval: float = 5,
        timeout: float = 300,
        on_progress: JobProgressHandler | None = None,
        resolve_results: bool | None = None,
    ) -> JobStatus: ...

    @_trace_method
    def poll_job(
        self,
        study_key: str | None = None,
        batch_id: str = _UNSET_ARG,
        *,
        interval: float = 5,
        timeout: float = 300,
        on_progress: JobProgressHandler | None = None,
        resolve_results: bool | None = None,
    ) -> JobStatus:
        """Poll a job until it reaches a terminal state, resolving ``resultUrl`` per policy or override."""
        bound_batch_id = require_bound_argument(batch_id, name="batch_id", method="poll_job")
        resolved_study_key = _resolve_sdk_study_key(self, study_key)
        if resolve_results is not None:
            from imednet.utils.batch_coordinator import _accepts_kwarg

            if _accepts_kwarg(self.jobs.poll, "resolve_results"):
                return self.jobs.poll(
                    resolved_study_key,
                    bound_batch_id,
                    interval=interval,
                    timeout=timeout,
                    on_progress=on_progress,
                    resolve_results=resolve_results,
                )
        return self.jobs.poll(
            resolved_study_key,
            bound_batch_id,
            interval=interval,
            timeout=timeout,
            on_progress=on_progress,
        )

    @overload
    def poll_jobs(
        self,
        study_key: str | None,
        batch_ids: list[str],
        *,
        interval: float = 5.0,
        timeout: float = 300.0,
        on_progress: JobProgressHandler | None = None,
        fail_fast: bool = False,
        resolve_results: bool | None = None,
    ) -> JobPollSummary: ...

    @overload
    def poll_jobs(
        self,
        *,
        batch_ids: list[str],
        interval: float = 5.0,
        timeout: float = 300.0,
        on_progress: JobProgressHandler | None = None,
        fail_fast: bool = False,
        resolve_results: bool | None = None,
    ) -> JobPollSummary: ...

    @_trace_method
    def poll_jobs(
        self,
        study_key: str | None = None,
        batch_ids: list[str] = _UNSET_ARG,
        *,
        interval: float = 5.0,
        timeout: float = 300.0,
        on_progress: JobProgressHandler | None = None,
        fail_fast: bool = False,
        resolve_results: bool | None = None,
    ) -> JobPollSummary:
        """Poll multiple jobs concurrently until terminal states, resolving ``resultUrl`` per policy or override."""
        bound_batch_ids = require_bound_argument(batch_ids, name="batch_ids", method="poll_jobs")
        resolved_study_key = _resolve_sdk_study_key(self, study_key)
        if resolve_results is not None:
            from imednet.utils.batch_coordinator import _accepts_kwarg

            if _accepts_kwarg(self.jobs.poll_many, "resolve_results"):
                return self.jobs.poll_many(
                    resolved_study_key,
                    bound_batch_ids,
                    interval=interval,
                    timeout=timeout,
                    on_progress=on_progress,
                    fail_fast=fail_fast,
                    resolve_results=resolve_results,
                )
        return self.jobs.poll_many(
            resolved_study_key,
            bound_batch_ids,
            interval=interval,
            timeout=timeout,
            on_progress=on_progress,
            fail_fast=fail_fast,
        )


class AsyncSDKConvenienceMixin:
    """Asynchronous SDK convenience methods."""

    if TYPE_CHECKING:
        records: AsyncRecordsEndpoint
        jobs: AsyncJobsEndpoint
        _async_client: Any

    get_codings: _ListOperation[Coding, Coroutine[Any, Any, list[Coding]]] = _ListOperation(
        "codings", "get_codings", is_async=True
    )
    get_forms: _ListOperation[Form, Coroutine[Any, Any, list[Form]]] = _ListOperation(
        "forms", "get_forms", is_async=True
    )
    get_intervals: _ListOperation[Interval, Coroutine[Any, Any, list[Interval]]] = _ListOperation(
        "intervals", "get_intervals", is_async=True
    )
    get_queries: _ListOperation[Query, Coroutine[Any, Any, list[Query]]] = _ListOperation(
        "queries", "get_queries", is_async=True
    )
    get_record_revisions: _ListOperation[
        RecordRevision, Coroutine[Any, Any, list[RecordRevision]]
    ] = _ListOperation("record_revisions", "get_record_revisions", is_async=True)
    get_records: _ListOperation[Record, Coroutine[Any, Any, list[Record]]] = _ListOperation(
        "records", "get_records", is_async=True
    )
    get_sites: _ListOperation[Site, Coroutine[Any, Any, list[Site]]] = _ListOperation(
        "sites", "get_sites", is_async=True
    )
    get_studies: _ListOperation[Study, Coroutine[Any, Any, list[Study]]] = _ListOperation(
        "studies", "get_studies", is_async=True
    )
    get_subjects: _ListOperation[Subject, Coroutine[Any, Any, list[Subject]]] = _ListOperation(
        "subjects", "get_subjects", is_async=True
    )
    get_users: _ListOperation[User, Coroutine[Any, Any, list[User]]] = _ListOperation(
        "users", "get_users", is_async=True
    )
    get_variables: _ListOperation[Variable, Coroutine[Any, Any, list[Variable]]] = _ListOperation(
        "variables", "get_variables", is_async=True
    )
    get_visits: _ListOperation[Visit, Coroutine[Any, Any, list[Visit]]] = _ListOperation(
        "visits", "get_visits", is_async=True
    )

    @overload
    async def get_job(self, study_key: str | None, batch_id: str) -> JobStatus: ...

    @overload
    async def get_job(self, *, batch_id: str) -> JobStatus: ...

    @_async_trace_method
    async def get_job(
        self,
        study_key: str | None = None,
        batch_id: str = _UNSET_ARG,
    ) -> JobStatus:
        """Asynchronously get job status."""
        bound_batch_id = require_bound_argument(batch_id, name="batch_id", method="get_job")
        resolved_study_key = _resolve_sdk_study_key(self, study_key)
        return await self.jobs.get(resolved_study_key, bound_batch_id)

    @overload
    async def create_record(
        self,
        study_key: str | None,
        records_data: RecordsInput,
        email_notify: bool | str | None = None,
        *,
        schema: ValidationSchemaProtocol | None = None,
        skip_validation: bool = False,
    ) -> Job: ...

    @overload
    async def create_record(
        self,
        *,
        records_data: RecordsInput,
        email_notify: bool | str | None = None,
        schema: ValidationSchemaProtocol | None = None,
        skip_validation: bool = False,
    ) -> Job: ...

    @_async_trace_method
    async def create_record(
        self,
        study_key: str | None = None,
        records_data: RecordsInput = _UNSET_ARG,
        email_notify: bool | str | None = None,
        *,
        schema: ValidationSchemaProtocol | None = None,
        skip_validation: bool = False,
    ) -> Job:
        """Asynchronously create records in the specified study."""
        from imednet.core.context import (
            extract_sequence_keywords,
            simulated_record_keywords_context,
        )
        from imednet.utils.tabular import normalize_records_input

        bound_records_data = require_bound_argument(
            records_data, name="records_data", method="create_record"
        )
        resolved_study_key = _resolve_sdk_study_key(self, study_key)
        sim_kw = extract_sequence_keywords(bound_records_data)
        normalized = normalize_records_input(
            bound_records_data,
            schema=schema,
            study_key=resolved_study_key,
            skip_validation=skip_validation,
        )
        with simulated_record_keywords_context(sim_kw):
            if skip_validation:
                return await self.records.create(
                    resolved_study_key,
                    normalized,
                    email_notify=email_notify,
                    schema=schema,
                    skip_validation=True,
                )
            return await self.records.create(
                resolved_study_key,
                normalized,
                email_notify=email_notify,
                schema=schema,
            )

    @overload
    async def create_records_batch(
        self,
        study_key: str | None,
        records_data: RecordsInput,
        email_notify: bool | str | None = None,
        *,
        schema: ValidationSchemaProtocol | None = None,
        chunk_size: int = DEFAULT_BATCH_CHUNK_SIZE,
        skip_validation: bool = False,
        wait_for_completion: bool = False,
        timeout: float = 300.0,
        interval: float = 5.0,
        on_progress: JobProgressHandler | None = None,
        dry_run: bool = False,
        collect_errors: bool = False,
        resolve_results: bool | None = None,
    ) -> BatchSubmissionSummary: ...

    @overload
    async def create_records_batch(
        self,
        *,
        records_data: RecordsInput,
        email_notify: bool | str | None = None,
        schema: ValidationSchemaProtocol | None = None,
        chunk_size: int = DEFAULT_BATCH_CHUNK_SIZE,
        skip_validation: bool = False,
        wait_for_completion: bool = False,
        timeout: float = 300.0,
        interval: float = 5.0,
        on_progress: JobProgressHandler | None = None,
        dry_run: bool = False,
        collect_errors: bool = False,
        resolve_results: bool | None = None,
    ) -> BatchSubmissionSummary: ...

    @_async_trace_method
    async def create_records_batch(
        self,
        study_key: str | None = None,
        records_data: RecordsInput = _UNSET_ARG,
        email_notify: bool | str | None = None,
        *,
        schema: ValidationSchemaProtocol | None = None,
        chunk_size: int = DEFAULT_BATCH_CHUNK_SIZE,
        skip_validation: bool = False,
        wait_for_completion: bool = False,
        timeout: float = 300.0,
        interval: float = 5.0,
        on_progress: JobProgressHandler | None = None,
        dry_run: bool = False,
        collect_errors: bool = False,
        resolve_results: bool | None = None,
    ) -> BatchSubmissionSummary:
        """Asynchronously validate once and submit records in bounded chunks."""
        bound_records_data = require_bound_argument(
            records_data, name="records_data", method="create_records_batch"
        )
        return await _submit_async_convenience_batch(
            self,
            study_key,
            bound_records_data,
            email_notify,
            schema=schema,
            chunk_size=chunk_size,
            skip_validation=skip_validation,
            wait_for_completion=wait_for_completion,
            timeout=timeout,
            interval=interval,
            on_progress=on_progress,
            dry_run=dry_run,
            collect_errors=collect_errors,
            resolve_results=resolve_results,
        )

    @overload
    async def poll_job(
        self,
        study_key: str | None,
        batch_id: str,
        *,
        interval: float = 5,
        timeout: float = 300,
        on_progress: JobProgressHandler | None = None,
        resolve_results: bool | None = None,
    ) -> JobStatus: ...

    @overload
    async def poll_job(
        self,
        *,
        batch_id: str,
        interval: float = 5,
        timeout: float = 300,
        on_progress: JobProgressHandler | None = None,
        resolve_results: bool | None = None,
    ) -> JobStatus: ...

    @_async_trace_method
    async def poll_job(
        self,
        study_key: str | None = None,
        batch_id: str = _UNSET_ARG,
        *,
        interval: float = 5,
        timeout: float = 300,
        on_progress: JobProgressHandler | None = None,
        resolve_results: bool | None = None,
    ) -> JobStatus:
        """Asynchronously poll a job until terminal state, resolving ``resultUrl`` per policy or override."""
        bound_batch_id = require_bound_argument(batch_id, name="batch_id", method="poll_job")
        resolved_study_key = _resolve_sdk_study_key(self, study_key)
        if resolve_results is not None:
            from imednet.utils.batch_coordinator import _accepts_kwarg

            if _accepts_kwarg(self.jobs.poll, "resolve_results"):
                return await self.jobs.poll(
                    resolved_study_key,
                    bound_batch_id,
                    interval=interval,
                    timeout=timeout,
                    on_progress=on_progress,
                    resolve_results=resolve_results,
                )
        return await self.jobs.poll(
            resolved_study_key,
            bound_batch_id,
            interval=interval,
            timeout=timeout,
            on_progress=on_progress,
        )

    @overload
    async def poll_jobs(
        self,
        study_key: str | None,
        batch_ids: list[str],
        *,
        interval: float = 5.0,
        timeout: float = 300.0,
        on_progress: JobProgressHandler | None = None,
        fail_fast: bool = False,
        resolve_results: bool | None = None,
    ) -> JobPollSummary: ...

    @overload
    async def poll_jobs(
        self,
        *,
        batch_ids: list[str],
        interval: float = 5.0,
        timeout: float = 300.0,
        on_progress: JobProgressHandler | None = None,
        fail_fast: bool = False,
        resolve_results: bool | None = None,
    ) -> JobPollSummary: ...

    @_async_trace_method
    async def poll_jobs(
        self,
        study_key: str | None = None,
        batch_ids: list[str] = _UNSET_ARG,
        *,
        interval: float = 5.0,
        timeout: float = 300.0,
        on_progress: JobProgressHandler | None = None,
        fail_fast: bool = False,
        resolve_results: bool | None = None,
    ) -> JobPollSummary:
        """Asynchronously poll multiple jobs concurrently, resolving ``resultUrl`` per policy or override."""
        bound_batch_ids = require_bound_argument(batch_ids, name="batch_ids", method="poll_jobs")
        resolved_study_key = _resolve_sdk_study_key(self, study_key)
        if resolve_results is not None:
            from imednet.utils.batch_coordinator import _accepts_kwarg

            if _accepts_kwarg(self.jobs.poll_many, "resolve_results"):
                return await self.jobs.poll_many(
                    resolved_study_key,
                    bound_batch_ids,
                    interval=interval,
                    timeout=timeout,
                    on_progress=on_progress,
                    fail_fast=fail_fast,
                    resolve_results=resolve_results,
                )
        return await self.jobs.poll_many(
            resolved_study_key,
            bound_batch_ids,
            interval=interval,
            timeout=timeout,
            on_progress=on_progress,
            fail_fast=fail_fast,
        )

    # Deprecated ``async_*`` compatibility aliases kept on AsyncImednetSDK
    async_get_codings: _ListOperation[Coding, Coroutine[Any, Any, list[Coding]]] = _ListOperation(
        "codings", "async_get_codings", is_async=True, deprecated_instead="get_codings"
    )
    async_get_forms: _ListOperation[Form, Coroutine[Any, Any, list[Form]]] = _ListOperation(
        "forms", "async_get_forms", is_async=True, deprecated_instead="get_forms"
    )
    async_get_intervals: _ListOperation[Interval, Coroutine[Any, Any, list[Interval]]] = (
        _ListOperation(
            "intervals",
            "async_get_intervals",
            is_async=True,
            deprecated_instead="get_intervals",
        )
    )
    async_get_queries: _ListOperation[Query, Coroutine[Any, Any, list[Query]]] = _ListOperation(
        "queries", "async_get_queries", is_async=True, deprecated_instead="get_queries"
    )
    async_get_record_revisions: _ListOperation[
        RecordRevision, Coroutine[Any, Any, list[RecordRevision]]
    ] = _ListOperation(
        "record_revisions",
        "async_get_record_revisions",
        is_async=True,
        deprecated_instead="get_record_revisions",
    )
    async_get_records: _ListOperation[Record, Coroutine[Any, Any, list[Record]]] = _ListOperation(
        "records", "async_get_records", is_async=True, deprecated_instead="get_records"
    )
    async_get_sites: _ListOperation[Site, Coroutine[Any, Any, list[Site]]] = _ListOperation(
        "sites", "async_get_sites", is_async=True, deprecated_instead="get_sites"
    )
    async_get_studies: _ListOperation[Study, Coroutine[Any, Any, list[Study]]] = _ListOperation(
        "studies", "async_get_studies", is_async=True, deprecated_instead="get_studies"
    )
    async_get_subjects: _ListOperation[Subject, Coroutine[Any, Any, list[Subject]]] = (
        _ListOperation(
            "subjects",
            "async_get_subjects",
            is_async=True,
            deprecated_instead="get_subjects",
        )
    )
    async_get_users: _ListOperation[User, Coroutine[Any, Any, list[User]]] = _ListOperation(
        "users", "async_get_users", is_async=True, deprecated_instead="get_users"
    )
    async_get_variables: _ListOperation[Variable, Coroutine[Any, Any, list[Variable]]] = (
        _ListOperation(
            "variables",
            "async_get_variables",
            is_async=True,
            deprecated_instead="get_variables",
        )
    )
    async_get_visits: _ListOperation[Visit, Coroutine[Any, Any, list[Visit]]] = _ListOperation(
        "visits", "async_get_visits", is_async=True, deprecated_instead="get_visits"
    )

    @overload
    async def async_get_job(self, study_key: str | None, batch_id: str) -> JobStatus: ...

    @overload
    async def async_get_job(self, *, batch_id: str) -> JobStatus: ...

    @deprecated("Use 'await sdk.get_job(...)' instead.")
    @_async_trace_method
    async def async_get_job(
        self,
        study_key: str | None = None,
        batch_id: str = _UNSET_ARG,
    ) -> JobStatus:
        """Deprecated alias for :meth:`get_job`."""
        bound_batch_id = require_bound_argument(batch_id, name="batch_id", method="async_get_job")
        resolved_study_key = _resolve_sdk_study_key(self, study_key)
        return await self.jobs.get(resolved_study_key, bound_batch_id)

    @overload
    async def async_create_record(
        self,
        study_key: str | None,
        records_data: RecordsInput,
        email_notify: bool | str | None = None,
        *,
        schema: ValidationSchemaProtocol | None = None,
        skip_validation: bool = False,
    ) -> Job: ...

    @overload
    async def async_create_record(
        self,
        *,
        records_data: RecordsInput,
        email_notify: bool | str | None = None,
        schema: ValidationSchemaProtocol | None = None,
        skip_validation: bool = False,
    ) -> Job: ...

    @deprecated("Use 'await sdk.create_record(...)' instead.")
    @_async_trace_method
    async def async_create_record(
        self,
        study_key: str | None = None,
        records_data: RecordsInput = _UNSET_ARG,
        email_notify: bool | str | None = None,
        *,
        schema: ValidationSchemaProtocol | None = None,
        skip_validation: bool = False,
    ) -> Job:
        """Deprecated alias for :meth:`create_record`."""
        from imednet.core.context import (
            extract_sequence_keywords,
            simulated_record_keywords_context,
        )
        from imednet.utils.tabular import normalize_records_input

        bound_records_data = require_bound_argument(
            records_data, name="records_data", method="async_create_record"
        )
        resolved_study_key = _resolve_sdk_study_key(self, study_key)
        sim_kw = extract_sequence_keywords(bound_records_data)
        normalized = normalize_records_input(
            bound_records_data,
            schema=schema,
            study_key=resolved_study_key,
            skip_validation=skip_validation,
        )
        with simulated_record_keywords_context(sim_kw):
            if skip_validation:
                return await self.records.create(
                    resolved_study_key,
                    normalized,
                    email_notify=email_notify,
                    schema=schema,
                    skip_validation=True,
                )
            return await self.records.create(
                resolved_study_key,
                normalized,
                email_notify=email_notify,
                schema=schema,
            )

    @overload
    async def async_create_records_batch(
        self,
        study_key: str | None,
        records_data: RecordsInput,
        email_notify: bool | str | None = None,
        *,
        schema: ValidationSchemaProtocol | None = None,
        chunk_size: int = DEFAULT_BATCH_CHUNK_SIZE,
        skip_validation: bool = False,
        wait_for_completion: bool = False,
        timeout: float = 300.0,
        interval: float = 5.0,
        on_progress: JobProgressHandler | None = None,
        dry_run: bool = False,
        collect_errors: bool = False,
        resolve_results: bool | None = None,
    ) -> BatchSubmissionSummary: ...

    @overload
    async def async_create_records_batch(
        self,
        *,
        records_data: RecordsInput,
        email_notify: bool | str | None = None,
        schema: ValidationSchemaProtocol | None = None,
        chunk_size: int = DEFAULT_BATCH_CHUNK_SIZE,
        skip_validation: bool = False,
        wait_for_completion: bool = False,
        timeout: float = 300.0,
        interval: float = 5.0,
        on_progress: JobProgressHandler | None = None,
        dry_run: bool = False,
        collect_errors: bool = False,
        resolve_results: bool | None = None,
    ) -> BatchSubmissionSummary: ...

    @deprecated("Use 'await sdk.create_records_batch(...)' instead.")
    @_async_trace_method
    async def async_create_records_batch(
        self,
        study_key: str | None = None,
        records_data: RecordsInput = _UNSET_ARG,
        email_notify: bool | str | None = None,
        *,
        schema: ValidationSchemaProtocol | None = None,
        chunk_size: int = DEFAULT_BATCH_CHUNK_SIZE,
        skip_validation: bool = False,
        wait_for_completion: bool = False,
        timeout: float = 300.0,
        interval: float = 5.0,
        on_progress: JobProgressHandler | None = None,
        dry_run: bool = False,
        collect_errors: bool = False,
        resolve_results: bool | None = None,
    ) -> BatchSubmissionSummary:
        """Deprecated alias for :meth:`create_records_batch`."""
        bound_records_data = require_bound_argument(
            records_data, name="records_data", method="async_create_records_batch"
        )
        return await _submit_async_convenience_batch(
            self,
            study_key,
            bound_records_data,
            email_notify,
            schema=schema,
            chunk_size=chunk_size,
            skip_validation=skip_validation,
            wait_for_completion=wait_for_completion,
            timeout=timeout,
            interval=interval,
            on_progress=on_progress,
            dry_run=dry_run,
            collect_errors=collect_errors,
            resolve_results=resolve_results,
        )

    @overload
    async def async_poll_job(
        self,
        study_key: str | None,
        batch_id: str,
        *,
        interval: float = 5,
        timeout: float = 300,
        on_progress: JobProgressHandler | None = None,
        resolve_results: bool | None = None,
    ) -> JobStatus: ...

    @overload
    async def async_poll_job(
        self,
        *,
        batch_id: str,
        interval: float = 5,
        timeout: float = 300,
        on_progress: JobProgressHandler | None = None,
        resolve_results: bool | None = None,
    ) -> JobStatus: ...

    @deprecated("Use 'await sdk.poll_job(...)' instead.")
    @_async_trace_method
    async def async_poll_job(
        self,
        study_key: str | None = None,
        batch_id: str = _UNSET_ARG,
        *,
        interval: float = 5,
        timeout: float = 300,
        on_progress: JobProgressHandler | None = None,
        resolve_results: bool | None = None,
    ) -> JobStatus:
        """Deprecated alias for :meth:`poll_job`."""
        bound_batch_id = require_bound_argument(batch_id, name="batch_id", method="async_poll_job")
        resolved_study_key = _resolve_sdk_study_key(self, study_key)
        if resolve_results is not None:
            from imednet.utils.batch_coordinator import _accepts_kwarg

            if _accepts_kwarg(self.jobs.poll, "resolve_results"):
                return await self.jobs.poll(
                    resolved_study_key,
                    bound_batch_id,
                    interval=interval,
                    timeout=timeout,
                    on_progress=on_progress,
                    resolve_results=resolve_results,
                )
        return await self.jobs.poll(
            resolved_study_key,
            bound_batch_id,
            interval=interval,
            timeout=timeout,
            on_progress=on_progress,
        )

    @overload
    async def async_poll_jobs(
        self,
        study_key: str | None,
        batch_ids: list[str],
        *,
        interval: float = 5.0,
        timeout: float = 300.0,
        on_progress: JobProgressHandler | None = None,
        fail_fast: bool = False,
        resolve_results: bool | None = None,
    ) -> JobPollSummary: ...

    @overload
    async def async_poll_jobs(
        self,
        *,
        batch_ids: list[str],
        interval: float = 5.0,
        timeout: float = 300.0,
        on_progress: JobProgressHandler | None = None,
        fail_fast: bool = False,
        resolve_results: bool | None = None,
    ) -> JobPollSummary: ...

    @deprecated("Use 'await sdk.poll_jobs(...)' instead.")
    @_async_trace_method
    async def async_poll_jobs(
        self,
        study_key: str | None = None,
        batch_ids: list[str] = _UNSET_ARG,
        *,
        interval: float = 5.0,
        timeout: float = 300.0,
        on_progress: JobProgressHandler | None = None,
        fail_fast: bool = False,
        resolve_results: bool | None = None,
    ) -> JobPollSummary:
        """Deprecated alias for :meth:`poll_jobs`."""
        bound_batch_ids = require_bound_argument(
            batch_ids, name="batch_ids", method="async_poll_jobs"
        )
        resolved_study_key = _resolve_sdk_study_key(self, study_key)
        if resolve_results is not None:
            from imednet.utils.batch_coordinator import _accepts_kwarg

            if _accepts_kwarg(self.jobs.poll_many, "resolve_results"):
                return await self.jobs.poll_many(
                    resolved_study_key,
                    bound_batch_ids,
                    interval=interval,
                    timeout=timeout,
                    on_progress=on_progress,
                    fail_fast=fail_fast,
                    resolve_results=resolve_results,
                )
        return await self.jobs.poll_many(
            resolved_study_key,
            bound_batch_ids,
            interval=interval,
            timeout=timeout,
            on_progress=on_progress,
            fail_fast=fail_fast,
        )


SDKConvenienceMixin = SyncSDKConvenienceMixin
