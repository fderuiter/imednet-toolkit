"""Endpoint for managing records (form instances) in a study."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, overload
from unittest.mock import NonCallableMock

from imednet.constants import LARGE_PAGE_SIZE
from imednet.core.context import (
    _UNSET_ARG,
    require_bound_argument,
    resolve_study_key,
    sdk_governance_context,
)
from imednet.core.endpoint.dispatch import execute_operation
from imednet.core.endpoint.edc_mixin import EdcAsyncListGetEndpoint, EdcSyncListGetEndpoint
from imednet.core.endpoint.operations.record_create import RecordCreateOperation
from imednet.core.endpoint.strategies import MappingParamProcessor
from imednet.endpoints.forms import AsyncFormsEndpoint, FormsEndpoint
from imednet.endpoints.jobs import AsyncJobsEndpoint, JobsEndpoint
from imednet.endpoints.variables import AsyncVariablesEndpoint, VariablesEndpoint
from imednet.models.jobs import Job
from imednet.models.records import Record
from imednet.utils.batch_coordinator import (
    DEFAULT_BATCH_CHUNK_SIZE,
    BatchSubmissionSummary,
    _accepts_kwarg,
    _submit_records_batch_async,
    _submit_records_batch_sync,
)
from imednet.utils.job_poller import JobProgressHandler
from imednet.utils.record_filter_eval import RECORDS_FILTER_ATTRIBUTES
from imednet.utils.tabular import normalize_records_input
from imednet.utils.typing import RecordsInput
from imednet.validation.cache import ValidationSchemaProtocol

if TYPE_CHECKING:
    import pandas as pd


@dataclass(frozen=True)
class _EndpointSchemaAdapter:
    """Lightweight forms/variables adapter for schema-aware dry-run in create_batch."""

    forms: Any
    variables: Any


def _build_sync_schema_adapter(client: Any) -> _EndpointSchemaAdapter | None:
    if client is None or isinstance(client, NonCallableMock):
        return None
    return _EndpointSchemaAdapter(
        forms=FormsEndpoint(client=client),
        variables=VariablesEndpoint(client=client),
    )


def _build_async_schema_adapter(async_client: Any) -> _EndpointSchemaAdapter | None:
    if async_client is None or isinstance(async_client, NonCallableMock):
        return None
    return _EndpointSchemaAdapter(
        forms=AsyncFormsEndpoint(async_client=async_client),
        variables=AsyncVariablesEndpoint(async_client=async_client),
    )


class RecordsOperationDef:
    """Definition for Record operations."""

    PATH = "records"
    MODEL = Record
    PAGE_SIZE = LARGE_PAGE_SIZE
    _id_param = "recordId"
    _lookup_key_hint = "recordOid"
    PARAM_PROCESSOR = MappingParamProcessor(
        {
            "record_data_filter": "recordDataFilter",
            "recordDataFilter": "recordDataFilter",
        }
    )
    FILTER_ATTRIBUTES = RECORDS_FILTER_ATTRIBUTES
    ALLOW_RECORD_DATA_SORT = True

    @execute_operation
    def create(
        self,
        study_key: str | None = None,
        records_data: RecordsInput = _UNSET_ARG,
        email_notify: bool | str | None = None,
        *,
        schema: ValidationSchemaProtocol | None = None,
        skip_validation: bool = False,
    ) -> RecordCreateOperation[Job]:
        """Create one or more records in a study.

        Args:
            study_key: The study key, or ``None`` / omitted to resolve from active ``study_context``.
            records_data: Record dicts, a pandas DataFrame, or a CSV file path.
            email_notify: Whether to send email notifications.
            schema: Optional validation schema (SchemaCache or DataDictionary).
            skip_validation: Whether to skip schema validation if already validated.

        Returns:
            The background job for the creation operation.
        """
        from imednet.core.context import (
            extract_sequence_keywords,
            get_simulated_record_keywords_context,
            simulated_record_keywords_context,
        )

        bound_records_data = require_bound_argument(
            records_data, name="records_data", method="create"
        )
        resolved_study_key = resolve_study_key(
            study_key,
            requires_study_key=True,
            default_study_key=getattr(self, "_default_study_key", None),
            profile=getattr(self, "_profile", None),
        )
        self._validate_study_key(resolved_study_key)  # type: ignore
        sim_kw = (
            extract_sequence_keywords(bound_records_data) or get_simulated_record_keywords_context()
        )
        normalized = normalize_records_input(
            bound_records_data,
            schema=schema,
            study_key=resolved_study_key,
            skip_validation=skip_validation,
        )
        path = self._get_endpoint_path(resolved_study_key)  # type: ignore
        with simulated_record_keywords_context(sim_kw):
            return RecordCreateOperation[Job](
                path=path,
                records_data=normalized,
                email_notify=email_notify,
                schema=schema,
                study_key=resolved_study_key,
                skip_validation=skip_validation,
            )


class RecordsEndpoint(RecordsOperationDef, EdcSyncListGetEndpoint[Record]):  # type: ignore[misc]
    """API endpoint for interacting with records (form instances)."""

    if TYPE_CHECKING:

        @overload  # type: ignore[override]
        def create(
            self,
            study_key: str | None,
            records_data: RecordsInput,
            email_notify: bool | str | None = None,
            *,
            schema: ValidationSchemaProtocol | None = None,
            skip_validation: bool = False,
        ) -> Job: ...

        @overload
        def create(
            self,
            *,
            records_data: RecordsInput,
            email_notify: bool | str | None = None,
            schema: ValidationSchemaProtocol | None = None,
            skip_validation: bool = False,
        ) -> Job: ...

        def create(
            self,
            study_key: str | None = None,
            records_data: RecordsInput = ...,
            email_notify: bool | str | None = None,
            *,
            schema: ValidationSchemaProtocol | None = None,
            skip_validation: bool = False,
        ) -> Job:
            """Create or update records in a study."""
            ...

    @overload
    def create_batch(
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
    def create_batch(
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

    def create_batch(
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
        """Validate once, submit records in bounded chunks, and optionally poll jobs."""
        bound_records_data = require_bound_argument(
            records_data, name="records_data", method="create_batch"
        )
        inherited_policy = getattr(self, "_result_resolution_policy", None)

        def _poll_one(sk: str, bid: str, **kw: Any) -> Any:
            ep = JobsEndpoint(client=self._require_sync_client())
            if inherited_policy is not None:
                ep._result_resolution_policy = inherited_policy  # type: ignore[attr-defined]
            if not _accepts_kwarg(ep.poll, "resolve_results"):
                kw.pop("resolve_results", None)
            return ep.poll(sk, bid, **kw)

        def _poll_many(sk: str, bids: list[str], **kw: Any) -> Any:
            ep = JobsEndpoint(client=self._require_sync_client())
            if inherited_policy is not None:
                ep._result_resolution_policy = inherited_policy  # type: ignore[attr-defined]
            if not _accepts_kwarg(ep.poll_many, "resolve_results"):
                kw.pop("resolve_results", None)
            return ep.poll_many(sk, bids, **kw)

        with sdk_governance_context(self):
            return _submit_records_batch_sync(
                study_key,
                bound_records_data,
                email_notify,
                validate_study_key_fn=self._validate_study_key,
                create_records_fn=self.create,
                poll_single_fn=_poll_one,
                poll_many_fn=_poll_many,
                sdk=_build_sync_schema_adapter(getattr(self, "_client", None)),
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

    def to_dataframe(
        self,
        study_key: str | None = None,
        *,
        flatten: bool = False,
        mask_phi: bool = True,
        **filters: Any,
    ) -> pd.DataFrame:
        """Export queried records directly to a pandas DataFrame.

        Args:
            study_key: Optional study key override.
            flatten: Whether to flatten record_data dictionary into columns.
            mask_phi: Whether to mask sensitive PHI fields by default.
            **filters: Resource filters passed to :meth:`list`.

        Returns:
            A pandas DataFrame containing the queried records.

        Raises:
            ImportError: If pandas is not installed.
        """
        from imednet.utils.pandas import check_pandas, records_to_dataframe

        check_pandas("records_to_dataframe")
        with sdk_governance_context(self):
            resolved_study_key = resolve_study_key(
                study_key if study_key is not None else filters.get("studyKey"),
                requires_study_key=self.requires_study_key,
                allow_missing=True,
                validate=False,
                default_study_key=getattr(self, "_default_study_key", None),
                profile=getattr(self, "_profile", None),
            )
            records = list(self.list(study_key=study_key, **filters))
            return records_to_dataframe(
                records,
                flatten=flatten,
                mask_phi=mask_phi,
                study_key=resolved_study_key,
            )


class AsyncRecordsEndpoint(RecordsOperationDef, EdcAsyncListGetEndpoint[Record]):  # type: ignore[misc]
    """Async API endpoint for interacting with records (form instances)."""

    if TYPE_CHECKING:

        @overload  # type: ignore[override]
        async def create(
            self,
            study_key: str | None,
            records_data: RecordsInput,
            email_notify: bool | str | None = None,
            *,
            schema: ValidationSchemaProtocol | None = None,
            skip_validation: bool = False,
        ) -> Job: ...

        @overload
        async def create(
            self,
            *,
            records_data: RecordsInput,
            email_notify: bool | str | None = None,
            schema: ValidationSchemaProtocol | None = None,
            skip_validation: bool = False,
        ) -> Job: ...

        async def create(
            self,
            study_key: str | None = None,
            records_data: RecordsInput = ...,
            email_notify: bool | str | None = None,
            *,
            schema: ValidationSchemaProtocol | None = None,
            skip_validation: bool = False,
        ) -> Job:
            """Asynchronously create or update records in a study."""
            ...

    @overload
    async def create_batch(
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
    async def create_batch(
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

    async def create_batch(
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
        """Validate once, asynchronously submit records in bounded chunks, and optionally poll."""
        bound_records_data = require_bound_argument(
            records_data, name="records_data", method="create_batch"
        )
        inherited_policy = getattr(self, "_result_resolution_policy", None)

        def _poll_one(sk: str, bid: str, **kw: Any) -> Any:
            ep = AsyncJobsEndpoint(async_client=self._require_async_client())
            if inherited_policy is not None:
                ep._result_resolution_policy = inherited_policy  # type: ignore[attr-defined]
            if not _accepts_kwarg(ep.poll, "resolve_results"):
                kw.pop("resolve_results", None)
            return ep.poll(sk, bid, **kw)

        def _poll_many(sk: str, bids: list[str], **kw: Any) -> Any:
            ep = AsyncJobsEndpoint(async_client=self._require_async_client())
            if inherited_policy is not None:
                ep._result_resolution_policy = inherited_policy  # type: ignore[attr-defined]
            if not _accepts_kwarg(ep.poll_many, "resolve_results"):
                kw.pop("resolve_results", None)
            return ep.poll_many(sk, bids, **kw)

        with sdk_governance_context(self):
            return await _submit_records_batch_async(
                study_key,
                bound_records_data,
                email_notify,
                validate_study_key_fn=self._validate_study_key,
                create_records_fn=self.create,
                poll_single_fn=_poll_one,
                poll_many_fn=_poll_many,
                sdk=_build_async_schema_adapter(getattr(self, "_async_client", None)),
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

    async def to_dataframe(
        self,
        study_key: str | None = None,
        *,
        flatten: bool = False,
        mask_phi: bool = True,
        **filters: Any,
    ) -> pd.DataFrame:
        """Export queried records asynchronously directly to a pandas DataFrame.

        Args:
            study_key: Optional study key override.
            flatten: Whether to flatten record_data dictionary into columns.
            mask_phi: Whether to mask sensitive PHI fields by default.
            **filters: Resource filters passed to :meth:`list`.

        Returns:
            A pandas DataFrame containing the queried records.

        Raises:
            ImportError: If pandas is not installed.
        """
        from imednet.utils.pandas import check_pandas, records_to_dataframe

        check_pandas("records_to_dataframe")
        with sdk_governance_context(self):
            resolved_study_key = resolve_study_key(
                study_key if study_key is not None else filters.get("studyKey"),
                requires_study_key=self.requires_study_key,
                allow_missing=True,
                validate=False,
                default_study_key=getattr(self, "_default_study_key", None),
                profile=getattr(self, "_profile", None),
            )
            records = [record async for record in self.list(study_key=study_key, **filters)]
            return records_to_dataframe(
                records,
                flatten=flatten,
                mask_phi=mask_phi,
                study_key=resolved_study_key,
            )
