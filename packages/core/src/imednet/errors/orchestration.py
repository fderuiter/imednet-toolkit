"""Exceptions raised by the MultiStudyOrchestrator engine."""

from __future__ import annotations

from imednet.errors.base import ImednetError


class OrchestratorError(ImednetError):
    """Base exception for all orchestration-layer failures.

    Raised when the :class:`~imednet.orchestration.MultiStudyOrchestrator`
    encounters a structural or configuration error that prevents pipeline
    execution from starting.

    Individual per-study runtime failures are NOT raised as exceptions —
    they are captured in the :class:`~imednet.orchestration.OrchestratorResult`
    result matrix with ``status="FAILED"``.
    """


class FilterConflictError(OrchestratorError):
    """Raised when both whitelist and blacklist are non-empty simultaneously.

    The whitelist and blacklist filters are mutually exclusive operations.
    Providing both simultaneously creates ambiguous behavior and is rejected
    at validation time before any study resolution occurs.

    Example::

        # This raises FilterConflictError — a study key cannot be in both:
        orchestrator.execute_pipeline(
            my_func,
            whitelist={"STUDY-A", "STUDY-B"},
            blacklist={"STUDY-C"},
        )
    """

    def __init__(self, whitelist: set[str], blacklist: set[str]) -> None:
        """Initialize a filter conflict error.

        Args:
            whitelist: The provided study key whitelist.
            blacklist: The provided study key blacklist.
        """
        super().__init__(
            "Whitelist and blacklist are mutually exclusive. "
            f"Received whitelist={whitelist!r} and blacklist={blacklist!r}. "
            "Provide only one filter type per invocation."
        )
        self.whitelist = whitelist
        self.blacklist = blacklist


class OriginMismatchError(OrchestratorError):
    """Raised when a StudyTarget base_url disagrees with the resolved SDK origin.

    Before dispatching worker tasks, the orchestrator compares the normalized
    origin of ``StudyTarget.base_url`` against the normalized origin of the
    resolved SDK. If they differ, execution fails fast to prevent split-origin
    writes across local workflow stores.
    """

    def __init__(
        self,
        *,
        study_key: str,
        target_base_url: str,
        sdk_base_url: str,
        profile: str | None = None,
    ) -> None:
        """Initialize an origin mismatch error.

        Args:
            study_key: The target study key.
            target_base_url: The base URL specified on the :class:`StudyTarget`.
            sdk_base_url: The base URL extracted from the resolved SDK.
            profile: Optional profile name associated with the target.
        """
        target_label = f"{profile}:{study_key}" if profile is not None else study_key
        super().__init__(
            f"Origin mismatch for study target {target_label!r}: "
            f"target base_url {target_base_url!r} does not match resolved SDK "
            f"base_url {sdk_base_url!r}."
        )
        self.study_key = study_key
        self.profile = profile
        self.target_base_url = target_base_url
        self.sdk_base_url = sdk_base_url
