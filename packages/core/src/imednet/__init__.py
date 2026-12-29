# pylint: disable=duplicate-code
"""iMednet SDK - A Python client for the iMednet EDC REST API."""

from __future__ import annotations

import logging
from importlib import import_module
from importlib import metadata as _metadata
from typing import TYPE_CHECKING, Any

_pkg_logger = logging.getLogger("imednet")
if not any(isinstance(handler, logging.NullHandler) for handler in _pkg_logger.handlers):
    _pkg_logger.addHandler(logging.NullHandler())

if TYPE_CHECKING:
    from .config import Config, OIDCVerificationConfig, ResultResolutionPolicy, load_config
    from .core.base_client import BaseClient
    from .core.retry import DefaultRetryPolicy, RetryPolicy, RetryState
    from .errors import ApiError, ImednetError, NotFoundError, PluginLoadError
    from .errors.orchestration import (
        FilterConflictError,
        OrchestratorError,
        OriginMismatchError,
    )
    from .orchestration import (
        AsyncMultiStudyOrchestrator,
        AsyncStudyWorkerCallable,
        MultiStudyOrchestrator,
        OrchestratorResult,
        StudyTarget,
        StudyWorkerCallable,
    )
    from .plugins import (
        AsyncSinksNamespaceProtocol,
        AsyncWorkflowsNamespaceProtocol,
        PluginProtocol,
        SinksNamespaceProtocol,
        SyncWorkflowsNamespaceProtocol,
        WorkflowsNamespaceProtocol,
    )
    from .sdk import AsyncImednetSDK, ImednetSDK
    from .simulation import (
        SimulationState,
        SimulationTransport,
        create_simulation_transport,
    )
    from .utils.typing import (
        DataFrameLike,
        FilterScalar,
        FilterValue,
        ItemId,
        JsonDict,
        RecordsInput,
    )

    ImednetClient = ImednetSDK

_LAZY_ATTRS: dict[str, tuple[str, str]] = {
    "ApiError": ("imednet.errors", "ApiError"),
    "AsyncImednetSDK": ("imednet.sdk", "AsyncImednetSDK"),
    "AsyncMultiStudyOrchestrator": ("imednet.orchestration", "AsyncMultiStudyOrchestrator"),
    "AsyncSinksNamespaceProtocol": ("imednet.plugins", "AsyncSinksNamespaceProtocol"),
    "AsyncStudyWorkerCallable": ("imednet.orchestration", "AsyncStudyWorkerCallable"),
    "AsyncWorkflowsNamespaceProtocol": ("imednet.plugins", "AsyncWorkflowsNamespaceProtocol"),
    "BaseClient": ("imednet.core.base_client", "BaseClient"),
    "Config": ("imednet.config", "Config"),
    "DataFrameLike": ("imednet.utils.typing", "DataFrameLike"),
    "DefaultRetryPolicy": ("imednet.core.retry", "DefaultRetryPolicy"),
    "FilterConflictError": ("imednet.errors.orchestration", "FilterConflictError"),
    "FilterScalar": ("imednet.utils.typing", "FilterScalar"),
    "FilterValue": ("imednet.utils.typing", "FilterValue"),
    "ImednetClient": ("imednet.sdk", "ImednetSDK"),
    "ImednetError": ("imednet.errors", "ImednetError"),
    "ImednetSDK": ("imednet.sdk", "ImednetSDK"),
    "ItemId": ("imednet.utils.typing", "ItemId"),
    "JsonDict": ("imednet.utils.typing", "JsonDict"),
    "MultiStudyOrchestrator": ("imednet.orchestration", "MultiStudyOrchestrator"),
    "NotFoundError": ("imednet.errors", "NotFoundError"),
    "OIDCVerificationConfig": ("imednet.config", "OIDCVerificationConfig"),
    "OrchestratorError": ("imednet.errors.orchestration", "OrchestratorError"),
    "OrchestratorResult": ("imednet.orchestration", "OrchestratorResult"),
    "OriginMismatchError": ("imednet.errors.orchestration", "OriginMismatchError"),
    "PluginLoadError": ("imednet.errors", "PluginLoadError"),
    "PluginProtocol": ("imednet.plugins", "PluginProtocol"),
    "RecordsInput": ("imednet.utils.typing", "RecordsInput"),
    "ResultResolutionPolicy": ("imednet.config", "ResultResolutionPolicy"),
    "RetryPolicy": ("imednet.core.retry", "RetryPolicy"),
    "RetryState": ("imednet.core.retry", "RetryState"),
    "SimulationState": ("imednet.simulation", "SimulationState"),
    "SimulationTransport": ("imednet.simulation", "SimulationTransport"),
    "SinksNamespaceProtocol": ("imednet.plugins", "SinksNamespaceProtocol"),
    "StudyTarget": ("imednet.orchestration", "StudyTarget"),
    "StudyWorkerCallable": ("imednet.orchestration", "StudyWorkerCallable"),
    "SyncWorkflowsNamespaceProtocol": ("imednet.plugins", "SyncWorkflowsNamespaceProtocol"),
    "WorkflowsNamespaceProtocol": ("imednet.plugins", "WorkflowsNamespaceProtocol"),
    "create_simulation_transport": ("imednet.simulation", "create_simulation_transport"),
    "load_config": ("imednet.config", "load_config"),
}


if not TYPE_CHECKING:

    def __getattr__(name: str) -> Any:
        """Lazily resolve top-level SDK exports on demand."""
        try:
            module_path, obj_name = _LAZY_ATTRS[name]
        except KeyError:
            raise AttributeError(name) from None
        mod = import_module(module_path)  # nosem
        obj = getattr(mod, obj_name)
        globals()[name] = obj
        return obj


def __dir__() -> list[str]:
    """Return module attributes including lazy exports."""
    return sorted(set(globals()) | set(__all__))


__all__ = [
    "ApiError",
    "AsyncImednetSDK",
    "AsyncMultiStudyOrchestrator",
    "AsyncSinksNamespaceProtocol",
    "AsyncStudyWorkerCallable",
    "AsyncWorkflowsNamespaceProtocol",
    "BaseClient",
    "Config",
    "DataFrameLike",
    "DefaultRetryPolicy",
    "FilterConflictError",
    "FilterScalar",
    "FilterValue",
    "ImednetClient",
    "ImednetError",
    "ImednetSDK",
    "ItemId",
    "JsonDict",
    "MultiStudyOrchestrator",
    "NotFoundError",
    "OIDCVerificationConfig",
    "OrchestratorError",
    "OrchestratorResult",
    "OriginMismatchError",
    "PluginLoadError",
    "PluginProtocol",
    "RecordsInput",
    "ResultResolutionPolicy",
    "RetryPolicy",
    "RetryState",
    "SimulationState",
    "SimulationTransport",
    "SinksNamespaceProtocol",
    "StudyTarget",
    "StudyWorkerCallable",
    "SyncWorkflowsNamespaceProtocol",
    "WorkflowsNamespaceProtocol",
    "__version__",
    "create_simulation_transport",
    "load_config",
]

try:
    __version__: str = _metadata.version("imednet")
except _metadata.PackageNotFoundError:  # local editable install
    __version__ = "2.2.0"  # x-release-please-version
