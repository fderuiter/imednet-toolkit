"""Decorators for CLI command functions."""

from __future__ import annotations

import inspect
import os
import sys
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from contextvars import ContextVar
from functools import wraps
from typing import TYPE_CHECKING, Any, Concatenate, ParamSpec, TypeVar

from imednet.errors import (
    ApiError,
    AuthenticationError,
    AuthorizationError,
    CircuitBreakerError,
    ClientError,
    ConfigurationError,
    ExportConfigurationError,
    ExportError,
    ForbiddenError,
    NotFoundError,
    PathTraversalValidationError,
    RateLimitError,
    RequestError,
    UnauthorizedError,
    ValidationError,
    resolve_recovery_hint,
)
from imednet.utils.security import sanitize_diagnostic_text

if TYPE_CHECKING:
    from ..sdk import ImednetSDK

P = ParamSpec("P")
R = TypeVar("R")


_CLI_SECRET_ENV_VARS: tuple[str, ...] = (
    "IMEDNET_API_KEY",
    "IMEDNET_SECURITY_KEY",
    "IMEDNET_OIDC_TOKEN",
    "IMEDNET_OIDC_PUBLIC_KEY",
    "IMEDNET_CONFIG_ENCRYPTION_KEY",
    "IMEDNET_ENCRYPTION_KEY",
    "IMEDNET_VAULT_KEY",
    "IMEDNET_VAULT_PASSPHRASE",
    "IMEDNET_NEO4J_PASSWORD",
    "IMEDNET_SNOWFLAKE_PASSWORD",
)
_SIMULATION_PLACEHOLDER_SECRETS: frozenset[str] = frozenset(
    {"simulated_api_key", "simulated_security_key"}
)
_CLI_RUNTIME_SECRETS: ContextVar[tuple[str, ...]] = ContextVar("_CLI_RUNTIME_SECRETS", default=())
_CLI_ACTIVE_PROFILE_SECRETS: ContextVar[tuple[str, ...]] = ContextVar(
    "_CLI_ACTIVE_PROFILE_SECRETS", default=()
)
_CLI_DYNAMIC_SECRET_ENV_VARS: set[str] = set()


def register_cli_secret_env_vars(*var_names: str | None) -> None:
    """Register custom profile secret environment variable names for dynamic CLI redaction."""
    for name in var_names:
        if isinstance(name, str):
            cleaned = name.strip()
            if cleaned:
                _CLI_DYNAMIC_SECRET_ENV_VARS.add(cleaned)


def set_active_profile_secrets(*secrets: str | None) -> None:
    """Record active resolved profile credential values for dynamic CLI/TUI error redaction."""
    cleaned = tuple(
        s
        for s in secrets
        if isinstance(s, str) and s.strip() and s.strip() not in _SIMULATION_PLACEHOLDER_SECRETS
    )
    _CLI_ACTIVE_PROFILE_SECRETS.set(cleaned)


@contextmanager
def cli_secret_context(*secrets: str | None) -> Iterator[None]:
    """Register transient CLI secret values so error/log redaction scrubs them."""
    additions = tuple(s for s in secrets if isinstance(s, str) and s)
    if not additions:
        yield
        return
    current = _CLI_RUNTIME_SECRETS.get()
    token = _CLI_RUNTIME_SECRETS.set(current + additions)
    try:
        yield
    finally:
        _CLI_RUNTIME_SECRETS.reset(token)


def _collect_profile_secret_env_vars() -> set[str]:
    """Collect custom ``*_env`` secret variable names from registered and configured profiles."""
    env_vars: set[str] = set(_CLI_DYNAMIC_SECRET_ENV_VARS)
    with suppress(Exception):
        from .utils.profiles import load_profile_registry

        registry = load_profile_registry()
        for profile in registry.profiles.values():
            for var_name in (
                profile.api_key_env,
                profile.security_key_env,
                profile.oidc_token_env,
            ):
                if isinstance(var_name, str) and var_name.strip():
                    env_vars.add(var_name.strip())
    return env_vars


def _extract_sdk_config_secrets(sdk: Any) -> list[str]:
    """Extract active non-placeholder credential strings from ``sdk.config`` if present."""
    if sdk is None:
        return []
    cfg = getattr(sdk, "config", None)
    if cfg is None:
        return []
    is_sim = getattr(cfg, "simulation_mode", False) is True
    secrets: list[str] = []
    for attr in ("api_key", "security_key", "oidc_token"):
        val = getattr(cfg, attr, None)
        if not isinstance(val, str) or not val.strip():
            continue
        if is_sim and val.strip() in _SIMULATION_PLACEHOLDER_SECRETS:
            continue
        secrets.append(val)
    return secrets


def _collect_cli_secret_values(*, sdk: Any = None) -> list[str]:
    """Return active CLI secret values from environment, profile, SDK config, and runtime context."""
    secret_values: list[str] = []
    env_vars: list[str] = list(_CLI_SECRET_ENV_VARS)
    for dynamic_var in sorted(_collect_profile_secret_env_vars()):
        if dynamic_var not in env_vars:
            env_vars.append(dynamic_var)
    for env_var in env_vars:
        val = os.environ.get(env_var)
        if val:
            secret_values.append(val)
    secret_values.extend(_CLI_RUNTIME_SECRETS.get())
    secret_values.extend(_CLI_ACTIVE_PROFILE_SECRETS.get())
    secret_values.extend(_extract_sdk_config_secrets(sdk))
    return sorted(set(secret_values), key=len, reverse=True)


def _redact_env_and_runtime_secrets(msg: str, *, sdk: Any = None) -> str:
    """Replace active environment, profile, SDK config, and runtime CLI secrets with ``********``."""
    redacted = msg
    for val in _collect_cli_secret_values(sdk=sdk):
        if val in redacted:
            redacted = redacted.replace(val, "********")
        stripped = val.strip()
        if stripped and stripped in redacted:
            redacted = redacted.replace(stripped, "********")
    return redacted


def redact_cli_secrets(msg: str, *, sdk: Any = None) -> str:
    """Redact environment secrets, credentials, and inline clinical PHI from CLI messages."""
    from imednet.core.context import resolve_active_study_sensitivity_registry

    redacted = _redact_env_and_runtime_secrets(msg, sdk=sdk)
    registry = resolve_active_study_sensitivity_registry(sdk=sdk)
    return sanitize_diagnostic_text(redacted, registry=registry)


_redact_secrets = redact_cli_secrets


@contextmanager
def cli_execution_guard() -> Iterator[None]:
    """Guard top-level CLI execution for clean SIGINT (130) and broken-pipe (0) exits."""
    from .utils.output import (
        _is_broken_pipe_error,
        _silence_broken_pipe,
        clear_line,
        flush_stdout,
        print_error,
    )

    try:
        yield
    except SystemExit:
        flush_stdout()
        raise
    except KeyboardInterrupt:
        clear_line()
        print_error("\nAborted by user.")
        sys.exit(130)
    except BaseException as exc:
        if _is_broken_pipe_error(exc):
            _silence_broken_pipe(sys.stdout)
            return
        raise
    else:
        flush_stdout()


def validate_cli_path_segment(value: Any, name: str = "segment") -> None:
    """Validate a CLI dynamic URL segment, printing a clean stderr error and exiting 1 on failure."""
    from imednet.utils.url import validate_path_segment

    from .utils.output import print_error

    try:
        validate_path_segment(value, name=name)
    except PathTraversalValidationError as exc:
        print_error(f"Error: {_redact_secrets(str(exc))}")
        sys.exit(1)


def _print_cli_error(
    prefix: str,
    exc: BaseException,
    *,
    sdk: Any = None,
    include_hint: bool = True,
) -> None:
    """Print a secret-redacted CLI error line and optional recovery hint line."""
    from .utils.output import print_error

    msg = _redact_secrets(str(exc), sdk=sdk)
    print_error(f"{prefix}: {msg}")
    if include_hint:
        hint = resolve_recovery_hint(exc)
        if hint:
            redacted_hint = _redact_secrets(hint, sdk=sdk)
            print_error(f"Hint: {redacted_hint}")


def with_sdk(func: Callable[Concatenate[ImednetSDK, P], R]) -> Callable[P, R]:
    """Initialize the SDK and pass it to the wrapped command function."""
    sig = inspect.signature(func)
    wrapper_params = list(sig.parameters.values())[1:]
    wrapper_sig = sig.replace(parameters=wrapper_params)

    @wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        """Initialize the SDK, execute the command, and handle common API errors."""
        from .utils import context as _context_mod
        from .utils.output import (
            _is_broken_pipe_error,
            _silence_broken_pipe,
            clear_line,
            print_error,
        )

        bound = wrapper_sig.bind_partial(*args, **kwargs)
        is_interactive = bool(bound.arguments.get("interactive", False))
        for seg_param in ("study_key", "batch_id", "item_id"):
            if seg_param in bound.arguments:
                seg_val = bound.arguments[seg_param]
                if seg_val is not None and not (
                    seg_param == "study_key" and is_interactive and seg_val == ""
                ):
                    validate_cli_path_segment(seg_val, name=seg_param)

        is_offline_dry_run = False
        for arg_val in bound.arguments.values():
            if hasattr(arg_val, "dry_run") and hasattr(arg_val, "schema_source"):
                is_offline_dry_run = _context_mod.is_offline_schema_dry_run(
                    dry_run=bool(getattr(arg_val, "dry_run", False)),
                    schema_source=getattr(arg_val, "schema_source", None),
                )
                break
        if not is_offline_dry_run and "dry_run" in bound.arguments:
            raw_schema_src = bound.arguments.get("schema_source") or bound.arguments.get(
                "data_dictionary_path"
            )
            is_offline_dry_run = _context_mod.is_offline_schema_dry_run(
                dry_run=bool(bound.arguments.get("dry_run", False)),
                schema_source=raw_schema_src if isinstance(raw_schema_src, str) else None,
            )

        mod_get_sdk = func.__globals__.get("get_sdk")
        raw_study_arg = bound.arguments.get("study_key")
        if isinstance(raw_study_arg, str) and raw_study_arg.strip():
            from imednet.core.context import study_context

            cli_study_ctx: Any = study_context(raw_study_arg)
        else:
            cli_study_ctx = nullcontext()
        from imednet.utils.job_poller import JobFailedError, JobTimeoutError

        sdk: Any = None
        with cli_study_ctx, ExitStack() as secret_stack:
            try:
                with _context_mod.offline_dry_run_context(is_offline_dry_run):
                    if (
                        callable(mod_get_sdk)
                        and getattr(mod_get_sdk, "__module__", None) != "imednet.cli.utils.context"
                    ):
                        sdk = mod_get_sdk()
                    else:
                        sdk = _context_mod.get_sdk()
                sdk_secrets = _extract_sdk_config_secrets(sdk)
                if sdk_secrets:
                    secret_stack.enter_context(cli_secret_context(*sdk_secrets))
                return func(sdk, *args, **kwargs)
            except SystemExit:
                raise
            except PathTraversalValidationError as exc:
                msg = _redact_secrets(str(exc), sdk=sdk)
                print_error(f"Error: {msg}")
                sys.exit(1)
            except (AuthenticationError, UnauthorizedError) as exc:
                _print_cli_error("Authentication Failed", exc, sdk=sdk)
                sys.exit(1)
            except (AuthorizationError, ForbiddenError) as exc:
                _print_cli_error("Permission Denied", exc, sdk=sdk)
                sys.exit(1)
            except RateLimitError as exc:
                _print_cli_error("Rate Limit Exceeded", exc, sdk=sdk)
                sys.exit(1)
            except NotFoundError as exc:
                _print_cli_error("Not Found", exc, sdk=sdk)
                sys.exit(1)
            except (RequestError, CircuitBreakerError) as exc:
                _print_cli_error("Network Error", exc, sdk=sdk)
                sys.exit(1)
            except ConfigurationError as exc:
                msg = _redact_secrets(str(exc), sdk=sdk)
                print_error(f"Configuration Error: {msg}")
                sys.exit(1)
            except ClientError as exc:
                msg = _redact_secrets(str(exc), sdk=sdk)
                if isinstance(exc, ApiError) and exc.status_code is not None:
                    _print_cli_error("API Error", exc, sdk=sdk)
                elif isinstance(exc, ValidationError):
                    print_error(f"Validation Error: {msg}")
                else:
                    print_error(f"Error: {msg}")
                sys.exit(1)
            except ApiError as exc:
                _print_cli_error("API Error", exc, sdk=sdk)
                sys.exit(1)
            except (JobFailedError, JobTimeoutError, TimeoutError) as exc:
                msg = _redact_secrets(str(exc), sdk=sdk)
                print_error(f"Job Error: {msg}")
                sys.exit(1)
            except ExportConfigurationError as exc:
                msg = _redact_secrets(str(exc), sdk=sdk)
                print_error(f"Export Configuration Error: {msg}")
                sys.exit(1)
            except ExportError as exc:
                msg = _redact_secrets(str(exc), sdk=sdk)
                if exc.__cause__ is not None:
                    cause_msg = _redact_secrets(str(exc.__cause__), sdk=sdk)
                    if cause_msg:
                        msg = f"{msg} ({cause_msg})"
                print_error(f"Export Error: {msg}")
                sys.exit(1)
            except KeyboardInterrupt:
                clear_line()
                print_error("\nAborted by user.")
                sys.exit(130)
            except Exception as exc:  # pragma: no cover - defensive
                if _is_broken_pipe_error(exc):
                    _silence_broken_pipe(sys.stdout)
                    return None  # type: ignore[return-value]
                msg = _redact_secrets(str(exc), sdk=sdk)
                print_error(f"Unexpected error: {msg}")
                sys.exit(1)
            finally:
                close = getattr(sdk, "close", None)
                if callable(close):
                    close()

    wrapper.__signature__ = wrapper_sig  # type: ignore[attr-defined]

    return wrapper
