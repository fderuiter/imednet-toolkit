"""Base errors."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from imednet.utils.job_poller import BatchRecoveryContext, JobPollSummary


@dataclass(frozen=True)
class DiagnosticContext:
    """Immutable HTTP and transport diagnostic metadata attached to SDK errors."""

    method: str | None = None
    url: str | None = None
    retry_after: float | None = None
    attempt_count: int | None = None
    cause_type: str | None = None

    def __post_init__(self) -> None:
        """Normalize HTTP method and sanitize any request URL."""
        if self.method is not None:
            normalized_method = str(self.method).strip().upper() or None
            object.__setattr__(self, "method", normalized_method)
        if self.url is not None:
            raw_url = str(self.url).strip()
            if raw_url:
                from imednet.utils.url import redact_sensitive_text, redact_url_query

                sanitized_url = redact_url_query(redact_sensitive_text(raw_url))
                object.__setattr__(self, "url", sanitized_url)
            else:
                object.__setattr__(self, "url", None)


class ImednetError(Exception):
    """Base exception for all iMednet SDK errors."""

    default_hint: str | None = None

    def __init__(
        self,
        message: str = "",
        status_code: int | None = None,
        code: int | None = None,
        status: Any = None,
        *,
        diagnostic_context: DiagnosticContext | None = None,
        hint: str | None = None,
    ) -> None:
        """Initialize the error."""
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.status: Any = status
        self.diagnostic_context: DiagnosticContext = (
            diagnostic_context if diagnostic_context is not None else DiagnosticContext()
        )
        resolved_hint = hint if hint is not None else self.default_hint
        self.hint: str | None = (
            resolved_hint.strip()
            if isinstance(resolved_hint, str) and resolved_hint.strip()
            else None
        )
        self.recovery: BatchRecoveryContext | None = None
        self._poll_summary: JobPollSummary | None = None
        self._partial_summary: Any | None = None
        self._batch_id: str | None = None

    def attach_recovery(self, recovery: BatchRecoveryContext) -> None:
        """Attach an immutable :class:`BatchRecoveryContext` to this exception."""
        self.recovery = recovery
        if recovery.partial_summary is not None:
            self._partial_summary = recovery.partial_summary
        if recovery.poll_summary is not None:
            self._poll_summary = recovery.poll_summary
        if not self._batch_id and recovery.batch_ids:
            self._batch_id = recovery.batch_ids[0]

    @property
    def partial_summary(self) -> Any | None:
        """Return the attached partial batch summary, if present."""
        if self._partial_summary is not None:
            return self._partial_summary
        return self.recovery.partial_summary if self.recovery is not None else None

    @partial_summary.setter
    def partial_summary(self, value: Any | None) -> None:
        self._partial_summary = value

    @property
    def batch_summary(self) -> Any | None:
        """Alias for :attr:`partial_summary`."""
        return self.partial_summary

    @batch_summary.setter
    def batch_summary(self, value: Any | None) -> None:
        self._partial_summary = value

    @property
    def poll_summary(self) -> JobPollSummary | None:
        """Return the attached :class:`JobPollSummary`, if present."""
        if self._poll_summary is not None:
            return self._poll_summary
        return self.recovery.poll_summary if self.recovery is not None else None

    @poll_summary.setter
    def poll_summary(self, value: JobPollSummary | None) -> None:
        self._poll_summary = value

    @property
    def batch_id(self) -> str | None:
        """Return the first committed or failing batch ID, if present."""
        if self._batch_id:
            return self._batch_id
        if self.recovery is not None and self.recovery.batch_ids:
            return self.recovery.batch_ids[0]
        return None

    @batch_id.setter
    def batch_id(self, value: str | None) -> None:
        self._batch_id = value

    @property
    def submitted_jobs(self) -> list[Any]:
        """Return committed chunk Job objects from :attr:`recovery`."""
        return list(self.recovery.submitted_jobs) if self.recovery is not None else []

    @property
    def jobs(self) -> list[Any]:
        """Alias for :attr:`submitted_jobs`."""
        return self.submitted_jobs

    @property
    def committed_jobs(self) -> list[Any]:
        """Alias for :attr:`submitted_jobs`."""
        return self.submitted_jobs

    @property
    def batch_ids(self) -> list[str]:
        """Return committed batch IDs from :attr:`recovery`."""
        return list(self.recovery.batch_ids) if self.recovery is not None else []

    @property
    def committed_batch_ids(self) -> list[str]:
        """Alias for :attr:`batch_ids`."""
        return self.batch_ids

    @property
    def chunk_sizes(self) -> list[int]:
        """Return committed chunk sizes from :attr:`recovery`."""
        return list(self.recovery.chunk_sizes) if self.recovery is not None else []

    @property
    def unsubmitted_chunks(self) -> list[list[dict[str, Any]]]:
        """Return unsubmitted record chunks from :attr:`recovery`."""
        if self.recovery is None:
            return []
        return [list(chunk) for chunk in self.recovery.unsubmitted_chunks]

    @property
    def unsubmitted_records(self) -> list[dict[str, Any]]:
        """Return flattened unsubmitted records from :attr:`recovery`."""
        return list(self.recovery.unsubmitted_records) if self.recovery is not None else []

    @property
    def method(self) -> str | None:
        """Return the HTTP method from ``diagnostic_context``, if present."""
        return self.diagnostic_context.method

    @property
    def url(self) -> str | None:
        """Return the sanitized request URL from ``diagnostic_context``, if present."""
        return self.diagnostic_context.url

    @property
    def retry_after(self) -> float | None:
        """Return the parsed ``Retry-After`` delay in seconds, if present."""
        return self.diagnostic_context.retry_after

    @property
    def attempt_count(self) -> int | None:
        """Return the number of attempts executed before failure, if present."""
        return self.diagnostic_context.attempt_count

    @property
    def cause_type(self) -> str | None:
        """Return the underlying exception class name, if present."""
        return self.diagnostic_context.cause_type
