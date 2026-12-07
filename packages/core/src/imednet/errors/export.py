"""Export-sink error types."""

from collections.abc import Sequence
from typing import Any

from .base import ImednetError


class ExportError(ImednetError):
    """Raised when an export sink cannot write a batch or finalize a destination."""


class ExportConfigurationError(ExportError, ValueError):
    """Raised when a sink is misconfigured (missing credentials, invalid parameters)."""


class ExportBatchError(ExportError):
    """Raised when a single batch write fails after all retries are exhausted."""

    def __init__(self, message: str, *, batch_id: str) -> None:
        """Initialize an export batch error.

        Args:
            message: The error message.
            batch_id: The ID of the failed batch.
        """
        super().__init__(message)
        self.batch_id = batch_id


class StandardsValidationError(ExportError):
    """Raised when study records fail pre-write CDISC standards readiness validation."""

    def __init__(
        self,
        message: str,
        *,
        score: float | None = None,
        min_standards_score: float | None = None,
        profile: str | None = None,
        violations: Sequence[Any] = (),
        report: Any | None = None,
    ) -> None:
        """Initialize a standards validation error.

        Args:
            message: Masked human-readable failure diagnostic.
            score: Evaluated CDISC standards readiness score across the study stream.
            min_standards_score: Configured minimum standards readiness threshold, if set.
            profile: Name of the evaluated standards profile.
            violations: Tuple of validation violations observed across the study stream.
            report: Optional evaluated StandardsReadinessReport snapshot.
        """
        super().__init__(message)
        self.score = score
        self.min_standards_score = min_standards_score
        self.profile = profile
        self.violations = tuple(violations)
        self.report = report
