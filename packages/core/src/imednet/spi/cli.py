"""Service Provider Interface (SPI) for CLI extensions."""

from typing import TYPE_CHECKING, Any

from imednet.cli.decorators import (
    cli_execution_guard,
    cli_secret_context,
    redact_cli_secrets,
    validate_cli_path_segment,
    with_sdk,
)
from imednet.cli.utils import (
    NO_COLOR_ENV,
    NON_INTERACTIVE_ENV,
    OUTPUT_FORMAT_ENV,
    SIMULATION_MODE_ENV,
    STUDY_KEY_ARG,
    Console,
    Status,
    UniqueStoreAction,
    add_high_contrast,
    add_mask_phi_arg,
    add_no_interactive,
    add_output_format,
    add_record_data_filter_arg,
    add_simulation_arg,
    add_study_key_args,
    clear_line,
    console,
    display_list,
    emit_json,
    fetching_status,
    flush_stdout,
    format_job_progress,
    is_dumb_terminal,
    is_json_output_mode,
    is_non_interactive,
    is_tty,
    load_offline_schema,
    parse_email_notify,
    parse_filter_args,
    parse_record_data_filter,
    positive_int,
    print_error,
    resolve_cli_schema,
    resolve_endpoint_filter_attributes,
    resolve_hybrid_study_and_key,
    resolve_output_format,
    resolve_study_key,
    simulation_mode_context,
    supports_ansi_color,
    supports_fullscreen_ui,
    supports_interactive_stdin,
    supports_live_status,
    warn_deprecated_output_format_token,
    write_stdout,
)

if TYPE_CHECKING:
    from imednet.auth.credentials import Credentials, CredentialSource
    from imednet.auth.stores import (
        CredentialStoreStatus,
        VaultLockedError,
        VaultUnlockSession,
        default_vault_path,
        inspect_credential_store,
        read_vault_kdf,
    )
    from imednet.cli.utils import is_interactive_terminal
    from imednet.cli.utils.args import collect_list_items_with_remainder, prepare_list_query
    from imednet.cli.utils.export import (
        export_list_to_file,
        mask_cli_models,
        mask_cli_records,
        mask_odm_archive,
        resolve_cli_phi_fields,
        resolve_cli_sensitivity_registry,
        resolve_records_export_target,
        sanitize_cli_diagnostic_text,
        sanitize_cli_job,
    )
    from imednet.cli.utils.profiles import (
        AUTH_MODE_API_KEY,
        AUTH_MODE_OIDC,
        AUTH_MODE_SIM,
        DEFAULT_PROFILE_NAME,
        PROFILE_ENV,
        PROFILES_FILE_ENV,
        SESSION_FILE_ENV,
        AuthMode,
        EnvironmentTier,
        ProfileRegistry,
        ProfileSpec,
        SessionState,
        SessionStateStore,
        build_profile_sdk,
        default_profiles_path,
        default_session_path,
        infer_auth_mode,
        infer_environment_tier,
        load_profile_registry,
        load_session_state,
        resolve_profile_config,
    )

__all__ = [
    "AUTH_MODE_API_KEY",
    "AUTH_MODE_OIDC",
    "AUTH_MODE_SIM",
    "DEFAULT_PROFILE_NAME",
    "NON_INTERACTIVE_ENV",
    "NO_COLOR_ENV",
    "OUTPUT_FORMAT_ENV",
    "PROFILES_FILE_ENV",
    "PROFILE_ENV",
    "SESSION_FILE_ENV",
    "SIMULATION_MODE_ENV",
    "STUDY_KEY_ARG",
    "AuthMode",
    "Console",
    "CredentialSource",
    "CredentialStoreStatus",
    "Credentials",
    "EnvironmentTier",
    "ProfileRegistry",
    "ProfileSpec",
    "SessionState",
    "SessionStateStore",
    "Status",
    "UniqueStoreAction",
    "VaultLockedError",
    "VaultUnlockSession",
    "add_high_contrast",
    "add_mask_phi_arg",
    "add_no_interactive",
    "add_output_format",
    "add_record_data_filter_arg",
    "add_simulation_arg",
    "add_study_key_args",
    "build_profile_sdk",
    "clear_line",
    "cli_execution_guard",
    "cli_secret_context",
    "collect_list_items_with_remainder",
    "console",
    "default_profiles_path",
    "default_session_path",
    "default_vault_path",
    "display_list",
    "emit_json",
    "export_list_to_file",
    "fetching_status",
    "flush_stdout",
    "format_job_progress",
    "infer_auth_mode",
    "infer_environment_tier",
    "inspect_credential_store",
    "is_dumb_terminal",
    "is_interactive_terminal",
    "is_json_output_mode",
    "is_non_interactive",
    "is_tty",
    "load_offline_schema",
    "load_profile_registry",
    "load_session_state",
    "mask_cli_models",
    "mask_cli_records",
    "mask_odm_archive",
    "parse_email_notify",
    "parse_filter_args",
    "parse_record_data_filter",
    "positive_int",
    "prepare_list_query",
    "print_error",
    "read_vault_kdf",
    "redact_cli_secrets",
    "resolve_cli_phi_fields",
    "resolve_cli_schema",
    "resolve_cli_sensitivity_registry",
    "resolve_endpoint_filter_attributes",
    "resolve_hybrid_study_and_key",
    "resolve_output_format",
    "resolve_profile_config",
    "resolve_records_export_target",
    "resolve_study_key",
    "sanitize_cli_diagnostic_text",
    "sanitize_cli_job",
    "simulation_mode_context",
    "supports_ansi_color",
    "supports_fullscreen_ui",
    "supports_interactive_stdin",
    "supports_live_status",
    "validate_cli_path_segment",
    "warn_deprecated_output_format_token",
    "with_sdk",
    "write_stdout",
]

_LAZY_EXPORT_NAMES = frozenset(
    {
        "export_list_to_file",
        "mask_cli_models",
        "mask_cli_records",
        "mask_odm_archive",
        "resolve_cli_phi_fields",
        "resolve_cli_sensitivity_registry",
        "resolve_records_export_target",
        "sanitize_cli_diagnostic_text",
        "sanitize_cli_job",
    }
)
_LAZY_ARGS_NAMES = frozenset(
    {
        "collect_list_items_with_remainder",
        "prepare_list_query",
    }
)
_LAZY_PROFILE_CONSTANTS = frozenset(
    {
        "AUTH_MODE_API_KEY",
        "AUTH_MODE_OIDC",
        "AUTH_MODE_SIM",
        "DEFAULT_PROFILE_NAME",
        "PROFILES_FILE_ENV",
        "PROFILE_ENV",
        "SESSION_FILE_ENV",
    }
)
_LAZY_PROFILE_TYPES = frozenset(
    {
        "AuthMode",
        "EnvironmentTier",
        "ProfileRegistry",
        "ProfileSpec",
        "SessionState",
        "SessionStateStore",
    }
)
_LAZY_PROFILE_FUNCTIONS = frozenset(
    {
        "build_profile_sdk",
        "default_profiles_path",
        "default_session_path",
        "infer_auth_mode",
        "infer_environment_tier",
        "load_profile_registry",
        "load_session_state",
        "resolve_profile_config",
    }
)
_LAZY_CREDENTIAL_NAMES = frozenset({"CredentialSource", "Credentials"})
_LAZY_STORE_NAMES = frozenset(
    {
        "CredentialStoreStatus",
        "VaultLockedError",
        "VaultUnlockSession",
        "default_vault_path",
        "inspect_credential_store",
        "read_vault_kdf",
    }
)


def __getattr__(name: str) -> Any:
    """Lazily resolve interactive terminal, pagination, profile, and PHI helpers from ``imednet.cli.utils``."""
    if name == "is_interactive_terminal":
        from imednet.cli.utils import is_interactive_terminal

        return is_interactive_terminal
    if name in _LAZY_EXPORT_NAMES:
        from imednet.cli.utils import export as _cli_export

        return getattr(_cli_export, name)
    if name in _LAZY_ARGS_NAMES:
        from imednet.cli.utils import args as _cli_args

        return getattr(_cli_args, name)
    if (
        name in _LAZY_PROFILE_CONSTANTS
        or name in _LAZY_PROFILE_TYPES
        or name in _LAZY_PROFILE_FUNCTIONS
    ):
        from imednet.cli.utils import profiles as _cli_profiles

        return getattr(_cli_profiles, name)
    if name in _LAZY_CREDENTIAL_NAMES:
        from imednet.auth import credentials as _auth_credentials

        return getattr(_auth_credentials, name)
    if name in _LAZY_STORE_NAMES:
        from imednet.auth import stores as _auth_stores

        return getattr(_auth_stores, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    """Return exported module attributes including lazy SPI helpers."""
    return sorted(set(globals()) | set(__all__))
