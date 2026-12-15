"""Per-study logging adapter for the MultiStudyOrchestrator engine.

This module provides :class:`StudyContextLogAdapter`, which enriches every log
record emitted by a worker thread with ``study_key`` and ``studyKey`` fields.
When combined
with a JSON formatter (e.g. :func:`~imednet.utils.json_logging.configure_json_logging`),
each log line carries structured metadata that can be indexed by log
aggregation systems such as Splunk, Datadog, or CloudWatch Logs.

Example JSON output
-------------------

With JSON logging enabled the adapter produces records like::

    {
        "timestamp": "2024-01-15T10:23:45.123456Z",
        "level": "INFO",
        "logger": "imednet.orchestration",
        "message": "Starting data extraction",
        "study_key": "PROT-01",
        "studyKey": "PROT-01"
    }

Usage::

    from imednet.orchestration.logging import make_study_logger

    study_logger = make_study_logger("PROT-01")
    study_logger.info("Starting data extraction")
    # → emits a record with extra={"study_key": "PROT-01", "studyKey": "PROT-01"}
"""

from __future__ import annotations

import logging
from collections.abc import MutableMapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    _Base = logging.LoggerAdapter[logging.Logger]
else:
    _Base = logging.LoggerAdapter


class StudyContextLogAdapter(_Base):
    """A logger adapter that enriches records with study, profile, and origin metadata."""

    def __init__(
        self,
        logger: logging.Logger,
        study_key: str,
        *,
        profile: str | None = None,
        base_url: str | None = None,
    ) -> None:
        """Initialize the study context log adapter.

        Args:
            logger: The underlying logger to wrap.
            study_key: The study identifier to inject into every log record.
            profile: Optional profile name to inject when present.
            base_url: Optional EDC base URL to inject when present.
        """
        extra: dict[str, Any] = {"study_key": study_key}
        if profile is not None:
            extra["profile"] = profile
        if base_url is not None:
            extra["base_url"] = base_url
        super().__init__(logger, extra=extra)
        self._study_key = study_key
        self._profile = profile
        self._base_url = base_url

    @property
    def study_key(self) -> str:
        """The study identifier bound to this adapter."""
        return self._study_key

    @property
    def profile(self) -> str | None:
        """The optional profile identifier bound to this adapter."""
        return self._profile

    @property
    def base_url(self) -> str | None:
        """The optional base URL bound to this adapter."""
        return self._base_url

    def process(
        self, msg: Any, kwargs: MutableMapping[str, Any]
    ) -> tuple[Any, MutableMapping[str, Any]]:
        """Inject ``study_key``, ``studyKey``, and optional ``profile`` / ``base_url`` into ``extra``."""
        kwargs = dict(kwargs)
        extra = dict(kwargs.get("extra", {}))
        extra["study_key"] = self._study_key
        extra["studyKey"] = self._study_key
        if self._profile is not None:
            extra["profile"] = self._profile
        if self._base_url is not None:
            extra["base_url"] = self._base_url
        kwargs["extra"] = extra
        return msg, kwargs


def make_study_logger(
    study_key: str,
    *,
    profile: str | None = None,
    base_url: str | None = None,
) -> StudyContextLogAdapter:
    """Create a :class:`StudyContextLogAdapter` for a study key and optional profile/origin.

    Args:
        study_key: The study identifier to bind to log records.
        profile: Optional profile name to bind to log records.
        base_url: Optional EDC origin URL to bind to log records.

    Returns:
        A logger adapter that enriches records with study and optional profile/origin metadata.
    """
    return StudyContextLogAdapter(
        logging.getLogger("imednet.orchestration"),
        study_key,
        profile=profile,
        base_url=base_url,
    )


__all__ = ["StudyContextLogAdapter", "make_study_logger"]
