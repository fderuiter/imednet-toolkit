"""Operation for creating records.

Encapsulates validation, header construction, and execution logic for record creation.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, TypeVar

from imednet.constants import HEADER_EMAIL_NOTIFY
from imednet.core.context import (
    extract_sequence_keywords,
    get_simulated_record_keywords_context,
    simulated_record_keywords_context,
)
from imednet.core.endpoint.dispatch import Operation
from imednet.core.protocols import AsyncRequesterProtocol, RequesterProtocol
from imednet.errors import ValidationError
from imednet.utils.security import validate_header_value
from imednet.utils.tabular import normalize_record_sequence
from imednet.validation.cache import (
    ValidationSchemaProtocol,
    is_schema_record_prevalidated,
    validate_record_entry,
)

if TYPE_CHECKING:
    from imednet.models.records import BaseRecordRequest

T = TypeVar("T")
_STUDY_PATH_RE = re.compile(r"/studies/([^/]+)/records(?:/|$)")


def _infer_study_key_from_path(path: str) -> str | None:
    """Extract the study key segment from a ``/studies/<study_key>/records`` path."""
    match = _STUDY_PATH_RE.search(path)
    return match.group(1) if match else None


class RecordCreateOperation(Operation[T]):
    """Operation for creating records.

    Handles validation against schema and security checks for headers
    before executing the creation request.
    """

    def __init__(
        self,
        path: str,
        records_data: Sequence[BaseRecordRequest | Mapping[str, Any]],
        email_notify: bool | str | None = None,
        schema: ValidationSchemaProtocol | None = None,
        *,
        study_key: str | None = None,
        skip_validation: bool = False,
    ) -> None:
        """Initialize the record creation operation.

        Args:
            path: The full API path for the request.
            records_data: Sequence of record request models or mappings to create/update.
            email_notify: Email notification setting.
            schema: Optional validation schema (BaseSchemaCache or DataDictionary).
            study_key: Optional study key used for study-partitioned schema lookup.
            skip_validation: If True, skip per-record schema validation because
                the caller has already validated the batch.

        Raises:
            ValidationError: If record data is invalid against the schema or contains
                masked PHI sentinels.
            ClientError: If email_notify contains invalid characters.
        """
        self.path = path
        raw_items = list(records_data)
        if not raw_items:
            raise ValidationError("records_data must contain at least one record.")
        self._simulated_keywords = (
            extract_sequence_keywords(raw_items) or get_simulated_record_keywords_context()
        )
        self.records_data: list[dict[str, Any]] = normalize_record_sequence(
            raw_items,
            convert_record_data_alias=True,
            skip_validation=skip_validation,
        )
        self.email_notify = email_notify
        self.schema = schema
        self.study_key = study_key if study_key is not None else _infer_study_key_from_path(path)
        self.skip_validation = skip_validation

        self._validate(raw_items)
        self.headers = self._build_headers()

    def _validate(self, raw_items: Sequence[Any] | None = None) -> None:
        """Validate records against schema if provided and not already validated."""
        if self.skip_validation or self.schema is None:
            return
        source_items = raw_items if raw_items is not None else self.records_data
        is_rec_prevalidated = getattr(self.schema, "is_record_prevalidated", None)
        if callable(is_rec_prevalidated):
            for raw_rec, rec in zip(source_items, self.records_data, strict=False):
                if (
                    is_rec_prevalidated(rec) is not True
                    and is_rec_prevalidated(raw_rec) is not True
                ):
                    validate_record_entry(self.schema, rec, study_key=self.study_key)
            return
        if getattr(self.schema, "is_prevalidated", False) is True:
            return
        for raw_rec, rec in zip(source_items, self.records_data, strict=False):
            if not (
                is_schema_record_prevalidated(self.schema, rec)
                or (
                    isinstance(raw_rec, dict)
                    and is_schema_record_prevalidated(self.schema, raw_rec)
                )
            ):
                validate_record_entry(self.schema, rec, study_key=self.study_key)

    def _build_headers(self) -> dict[str, str]:
        """Build headers for record creation request.

        Returns:
            Dictionary of headers.

        Raises:
            ClientError: If email_notify contains newlines.
        """
        headers: dict[str, str] = {}
        if self.email_notify is not None:
            if isinstance(self.email_notify, str):
                validate_header_value(self.email_notify)
                headers[HEADER_EMAIL_NOTIFY] = self.email_notify
            else:
                headers[HEADER_EMAIL_NOTIFY] = str(self.email_notify).lower()
        return headers

    def _process_response(
        self,
        response: Any,
        parse_func: Callable[[Any], T] | None = None,
        *,
        client: Any = None,
    ) -> T:
        """Process the raw HTTP response."""
        from imednet.core.context import strict_mode_context
        from imednet.models.jobs import Job

        parser = parse_func or Job.from_json
        payload = response.json()
        client_strict = getattr(client, "strict_mode", None)
        if isinstance(client_strict, bool):
            with strict_mode_context(client_strict):
                return parser(payload)  # type: ignore
        return parser(payload)  # type: ignore

    def execute_sync(
        self,
        client: RequesterProtocol,
        parse_func: Callable[[Any], T] | None = None,
    ) -> T:
        """Execute synchronous creation request.

        Args:
            client: The synchronous HTTP client.
            parse_func: Function to parse the response.

        Returns:
            The parsed response object.
        """
        with simulated_record_keywords_context(self._simulated_keywords):
            response = client.post(
                self.path,
                json=self.records_data,
                headers=self.headers,
            )
        return self._process_response(response, parse_func, client=client)

    async def execute_async(
        self,
        client: AsyncRequesterProtocol,
        parse_func: Callable[[Any], T] | None = None,
    ) -> T:
        """Execute asynchronous creation request.

        Args:
            client: The asynchronous HTTP client.
            parse_func: Function to parse the response.

        Returns:
            The parsed response object.
        """
        with simulated_record_keywords_context(self._simulated_keywords):
            response = await client.post(
                self.path,
                json=self.records_data,
                headers=self.headers,
            )
        return self._process_response(response, parse_func, client=client)
