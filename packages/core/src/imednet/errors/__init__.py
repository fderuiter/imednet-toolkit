"""Exception hierarchy."""

from .api import (
    ApiError,
    AuthenticationError,
    AuthorizationError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    RateLimitError,
    ServerError,
    UnauthorizedError,
)
from .base import DiagnosticContext, ImednetError
from .client import ClientError, PaginationError
from .export import (
    ExportBatchError,
    ExportConfigurationError,
    ExportError,
    StandardsValidationError,
)
from .hints import resolve_recovery_hint
from .network import CircuitBreakerError, RequestError
from .orchestration import FilterConflictError, OrchestratorError, OriginMismatchError
from .plugin import PluginLoadError
from .registry import get_error_class
from .validation import (
    BadRequestError,
    ConfigurationError,
    EvaluationError,
    PathTraversalValidationError,
    RestrictedEvaluationError,
    UnknownVariableTypeError,
    ValidationError,
)

__all__ = [
    "ApiError",
    "AuthenticationError",
    "AuthorizationError",
    "BadRequestError",
    "CircuitBreakerError",
    "ClientError",
    "ConfigurationError",
    "ConflictError",
    "DiagnosticContext",
    "EvaluationError",
    "ExportBatchError",
    "ExportConfigurationError",
    "ExportError",
    "FilterConflictError",
    "ForbiddenError",
    "ImednetError",
    "NotFoundError",
    "OrchestratorError",
    "OriginMismatchError",
    "PaginationError",
    "PathTraversalValidationError",
    "PluginLoadError",
    "RateLimitError",
    "RequestError",
    "RestrictedEvaluationError",
    "ServerError",
    "StandardsValidationError",
    "UnauthorizedError",
    "UnknownVariableTypeError",
    "ValidationError",
    "get_error_class",
    "resolve_recovery_hint",
]
