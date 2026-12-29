"""Multi-study orchestration engine for iMednet SDK.

Provides :class:`MultiStudyOrchestrator` for executing pipeline functions
concurrently across multiple iMednet study boundaries with fault isolation,
telemetry context propagation, and normalized result reporting.

Quick start
-----------

.. code-block:: python

    from typing import Any
    from imednet import ImednetSDK, MultiStudyOrchestrator

    def my_pipeline(
        study_key: str,
        sdk_client: Any,
        logger: Any,
        *args: Any,
        **kwargs: Any,
    ) -> dict[str, int]:
        logger.info("Processing study")
        subjects = sdk_client.subjects.list(study_key=study_key)
        return {"subject_count": len(list(subjects))}

    with ImednetSDK() as sdk:
        orchestrator = MultiStudyOrchestrator(sdk, max_workers=4)
        results = orchestrator.execute_pipeline(my_pipeline)

    for study_key, result in results.items():
        if result["status"] == "SUCCESS":
            print(f"{study_key}: {result['data']}")
        else:
            print(f"{study_key}: FAILED — {result['error']}")

Public API
----------

- :class:`MultiStudyOrchestrator` — main orchestration engine
- :class:`StudyContextLogAdapter` — per-study log adapter
- :func:`make_study_logger` — factory for study-bound loggers
- :data:`OrchestratorResult` — per-study result schema (TypedDict)
- :data:`StudyWorkerCallable` — protocol for pipeline callables

Errors
------

- :exc:`~imednet.errors.OrchestratorError` — base orchestration error
- :exc:`~imednet.errors.FilterConflictError` — raised when both whitelist
  and blacklist are provided simultaneously
- :exc:`~imednet.errors.OriginMismatchError` — raised when a target's
  ``base_url`` disagrees with the resolved SDK origin
"""

from __future__ import annotations

from imednet.orchestration.logging import StudyContextLogAdapter, make_study_logger
from imednet.orchestration.orchestrator import (
    AsyncMultiStudyOrchestrator,
    MultiStudyOrchestrator,
)
from imednet.orchestration.types import (
    AsyncStudyWorkerCallable,
    OrchestratorResult,
    StudyTarget,
    StudyWorkerCallable,
    T_Output,
)

__all__ = [
    "AsyncMultiStudyOrchestrator",
    "AsyncStudyWorkerCallable",
    "MultiStudyOrchestrator",
    "OrchestratorResult",
    "StudyContextLogAdapter",
    "StudyTarget",
    "StudyWorkerCallable",
    "T_Output",
    "make_study_logger",
]
