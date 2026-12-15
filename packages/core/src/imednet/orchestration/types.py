"""Type protocols and result schemas for the MultiStudyOrchestrator engine.

This module exports:

- :class:`StudyWorkerCallable` — a :class:`typing.Protocol` that pipeline
  functions must conform to in order to be accepted by
  :meth:`~imednet.orchestration.MultiStudyOrchestrator.execute_pipeline`.
- :class:`OrchestratorResult` — a :class:`typing.TypedDict` that
  describes the per-study result entry returned by ``execute_pipeline``.
- ``T_Output`` — a covariant :class:`~typing.TypeVar` used to parameterize
  :class:`StudyWorkerCallable`.

StudyWorkerCallable protocol
-----------------------------

Any callable passed to ``execute_pipeline`` must accept at minimum::

    def my_pipeline(
        study_key: str,           # the study identifier for this worker
        sdk_client: ImednetSDK,   # shared (read-only) SDK instance
        logger: Any,              # StudyContextLogAdapter bound to study_key
        *args: Any,
        **kwargs: Any,
    ) -> Any: ...

Example::

    from imednet.orchestration import StudyWorkerCallable

    def count_subjects(study_key, sdk_client, logger, **kwargs):
        subjects = sdk_client.subjects.list(study_key=study_key)
        return len(list(subjects))

    # Runtime check via @runtime_checkable:
    assert isinstance(count_subjects, StudyWorkerCallable)

OrchestratorResult schema
--------------------------

Each entry in the dict returned by ``execute_pipeline`` is an
:class:`OrchestratorResult` TypedDict with the following fields:

``status``
    ``"SUCCESS"`` or ``"FAILED"``.

``data``
    The value returned by the pipeline callable on success, or ``None``
    on failure.

``error``
    ``repr()`` of the exception on failure, or ``None`` on success.

``duration_seconds``
    Wall-clock time (seconds, rounded to 4 decimal places) for this study.

Example::

    results = orchestrator.execute_pipeline(count_subjects)
    for study_key, r in results.items():
        if r["status"] == "SUCCESS":
            print(f"{study_key}: {r['data']} subjects ({r['duration_seconds']:.2f}s)")
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, TypedDict, TypeVar, runtime_checkable

from imednet.errors.validation import PathTraversalValidationError
from imednet.utils.security import validate_partition_key

if TYPE_CHECKING:
    from imednet.orchestration.logging import StudyContextLogAdapter
    from imednet.spi.facade import AsyncImednetFacade, ImednetFacade

T_Output = TypeVar("T_Output", covariant=True)


@runtime_checkable
class StudyWorkerCallable(Protocol[T_Output]):
    """Defines the explicit signature required for injected synchronous pipeline tasks.

    Pipeline callables injected into ``MultiStudyOrchestrator.execute_pipeline``
    must conform to this protocol.
    """

    def __call__(
        self,
        study_key: str,
        sdk_client: ImednetFacade,
        logger: StudyContextLogAdapter,
        *args: Any,
        **kwargs: Any,
    ) -> T_Output:
        """Invoke the pipeline task for a specific study context.

        Args:
            study_key: The identifier of the study being processed.
            sdk_client: A shared (read-only) synchronous SDK facade instance.
            logger: A study-specific logger instance.
            *args: Variable positional arguments passed to the pipeline.
            **kwargs: Variable keyword arguments passed to the pipeline.

        Returns:
            The output of the pipeline task of type T_Output.
        """
        ...


@runtime_checkable
class AsyncStudyWorkerCallable(Protocol[T_Output]):
    """Defines the explicit signature required for injected asynchronous pipeline tasks.

    Pipeline callables injected into ``AsyncMultiStudyOrchestrator.execute_pipeline``
    must conform to this protocol.
    """

    async def __call__(
        self,
        study_key: str,
        sdk_client: AsyncImednetFacade,
        logger: StudyContextLogAdapter,
        *args: Any,
        **kwargs: Any,
    ) -> T_Output:
        """Asynchronously invoke the pipeline task for a specific study context.

        Args:
            study_key: The identifier of the study being processed.
            sdk_client: A shared (read-only) asynchronous SDK facade instance.
            logger: A study-specific logger instance.
            *args: Variable positional arguments passed to the pipeline.
            **kwargs: Variable keyword arguments passed to the pipeline.

        Returns:
            The output of the pipeline task of type T_Output.
        """
        ...


@dataclass(frozen=True, slots=True)
class StudyTarget:
    """Immutable descriptor binding a study execution to an optional profile and origin."""

    study_key: str
    profile: str | None = None
    base_url: str | None = None

    def __post_init__(self) -> None:
        """Validate study_key, optional profile partition key, and optional base_url."""
        if not isinstance(self.study_key, str) or not self.study_key.strip():
            raise ValueError("study_key must be a non-empty string.")
        if self.profile is not None:
            if not isinstance(self.profile, str) or not self.profile.strip():
                raise ValueError("profile must be a non-empty string when provided.")
            if self.profile in {".", ".."}:
                raise PathTraversalValidationError(
                    f"Partition key must not contain relative directory references: {self.profile!r}"
                )
            validate_partition_key(self.profile)
        if self.base_url is not None and (
            not isinstance(self.base_url, str) or not self.base_url.strip()
        ):
            raise ValueError("base_url must be a non-empty string when provided.")

    @property
    def result_key(self) -> str:
        """Return the result dictionary key for this target."""
        if self.profile is not None:
            return f"{self.profile}:{self.study_key}"
        return self.study_key


class OrchestratorResult(TypedDict, total=False):
    """Normalized result entry returned per study by ``execute_pipeline``."""

    status: str
    data: Any | None
    error: str | None
    duration_seconds: float
    profile: str | None
    base_url: str | None


__all__ = [
    "AsyncStudyWorkerCallable",
    "OrchestratorResult",
    "StudyTarget",
    "StudyWorkerCallable",
    "T_Output",
]
